"""Storage deadlines terminate ingestion without publishing partial knowledge."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from core.adapters.chroma_http import OperationTimeout
from core.adapters.index_versions import IndexVersions
from core.domain.ingest_pipeline import Document, DocumentMetadata
from core.domain.pipeline.engine import IngestEngine, PipelineContext, StoreDeadlineExceeded
from core.ports.knowledge_store import GetResult
from core.domain.pipeline.steps import (
    BodyOfKnowledgeSummaryStep,
    ChangeDetectionStep,
    ChunkStep,
    ContentHashStep,
    EmbedStep,
    OrphanCleanupStep,
    StoreStep,
)
from plugins.ingest_space.plugin import IngestSpacePlugin
from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort, MockLLMPort
from tests.core.test_index_versions import MemoryKV, chroma, write
from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for


async def test_inline_summary_deadline_retains_previous_publication_without_retry():
    versions = IndexVersions(MemoryKV())
    store, rows = chroma()
    data, message = snapshot(), ingestion_command('space')
    logical = f'{data["bodyOfKnowledgeId"]}-knowledge'
    previous = await write(versions, store, logical, (1, 1), 'Published knowledge')
    unrelated = await write(versions, store, 'unrelated-knowledge', (1, 1), 'Unrelated knowledge')
    store.delete = AsyncMock(wraps=store.delete)
    store.delete_collection = AsyncMock(wraps=store.delete_collection)
    create_collection = store._client.get_or_create_collection.side_effect
    summary_attempts = []
    content_batches = []

    def collection(name, **kwargs):
        result = create_collection(name, **kwargs)
        upsert = result.upsert

        def fail_once(**values):
            if 'body-of-knowledge-summary-0' in values['ids']:
                summary_attempts.append((name, values))
                if len(summary_attempts) == 1:
                    raise OperationTimeout('operation deadline exceeded')
            else:
                content_batches.append(values)
            upsert(**values)

        def get(ids=None, where=None, **_kwargs):
            selected = {i: row for i, row in rows[name].items()
                        if (ids is None or i in ids) and
                        (where is None or all(row[1].get(k) == v for k, v in where.items()))}
            return dict(ids=list(selected), documents=[r[0] for r in selected.values()],
                        metadatas=[r[1] for r in selected.values()], embeddings=[r[2] for r in selected.values()])

        result.get = get
        result.upsert = fail_once
        return result

    store._client.get_or_create_collection.side_effect = collection
    data['documents'].append(dict(data['documents'][0], id='doc-2', content='Another document'))
    plugin = IngestSpacePlugin(MockLLMPort(response='Corpus overview'), MockEmbeddingsPort(), store,
                               chunk_threshold=1, ingest_batch_size=1)
    worker = worker_for('space', message)
    worker.index_versions = versions

    await deliver(worker, message, data, plugin.handle)

    completion = json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])
    assert completion['failed'] is True
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    assert len(content_batches) == 2
    assert all(any(m['embeddingType'] == 'summary' for m in batch['metadatas']) for batch in content_batches)
    assert len(summary_attempts) == 1
    assert summary_attempts[0][1]['documents'] == ['Corpus overview']
    store.delete.assert_not_awaited()
    store.delete_collection.assert_not_awaited()
    assert rows[previous.generation]['doc'][0] == 'Published knowledge'
    assert rows[unrelated.generation]['doc'][0] == 'Unrelated knowledge'
    async with versions.read_scope([logical], 30):
        published = await store.get(logical)
        assert published.documents == ['Published knowledge']


def document(number):
    return Document(content=f'Content {number}', metadata=DocumentMetadata(
        document_id=f'doc-{number}', source='test', type='post', title='Title',
    ))


class PortDeadline(TimeoutError, StoreDeadlineExceeded):
    """A store without an HTTPX dependency signals the same port deadline."""


@pytest.mark.parametrize('deadline', [OperationTimeout, PortDeadline])
@pytest.mark.parametrize('batched', [False, True])
@pytest.mark.parametrize('phase', ['scan', 'document', 'content', 'summary-lookup', 'summary-store',
                                   'orphan', 'removed-content', 'removed-summary'])
async def test_storage_deadline_stops_later_steps_batches_and_cleanup(batched, phase, deadline):
    store = MockKnowledgeStorePort()
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    store.get = AsyncMock(wraps=store.get)
    store.ingest = AsyncMock(wraps=store.ingest)
    store.delete = AsyncMock(wraps=store.delete)
    timed_out = AsyncMock(side_effect=deadline('absolute deadline'))
    later_step = AsyncMock(name='later_step')
    later_step.name = 'later'
    later_step.destructive = False
    docs = [document(i) for i in range(3)]
    context = PipelineContext(collection_name='test', documents=docs)
    if phase in {'scan', 'document'}:
        if phase == 'scan':
            store.get = timed_out
        else:
            store.get.side_effect = [GetResult(ids=['old'], metadatas=[{'documentId': 'doc-0'}]),
                                         deadline('absolute deadline')]
        steps = [ChunkStep(), ContentHashStep(), ChangeDetectionStep(store)]
    elif phase in {'content', 'summary-store'}:
        store.ingest = timed_out
        steps = [ChunkStep(), ContentHashStep(), EmbedStep(embeddings), StoreStep(store, batch_size=1)]
        if phase == 'summary-store':
            steps = [ChunkStep(), BodyOfKnowledgeSummaryStep(llm, knowledge_store_port=store,
                                                               embeddings_port=embeddings)]
    elif phase == 'summary-lookup':
        store.get = timed_out
        context.change_detection_ran = True
        steps = [BodyOfKnowledgeSummaryStep(llm, knowledge_store_port=store)]
    else:
        if phase == 'orphan':
            context.orphan_ids = {f'orphan-{i:03d}' for i in range(102)}
            context.removed_document_ids = {'removed'}
            store.delete = timed_out
        else:
            context.removed_document_ids = {'removed-first', 'removed-second'}
            if phase == 'removed-content':
                store.delete = timed_out
            else:
                store.delete.side_effect = [None, deadline('absolute deadline')]
        steps = [OrphanCleanupStep(store)]

    if phase in {'summary-lookup', 'orphan', 'removed-content', 'removed-summary'}:
        # These states are produced by change detection before finalization.
        async def populate(ctx):
            ctx.change_detection_ran = context.change_detection_ran
            ctx.orphan_ids = context.orphan_ids
            ctx.removed_document_ids = context.removed_document_ids
        seed = AsyncMock()
        seed.name = 'change_detection'
        seed.destructive = False
        seed.execute.side_effect = populate
        steps.insert(0, seed)

    steps.append(later_step)
    if batched:
        engine = IngestEngine(batch_steps=steps, finalize_steps=[later_step], batch_size=1)
    else:
        engine = IngestEngine(steps=steps)
    result = await engine.run(docs, 'test')

    assert not result.success
    assert len(result.errors) == 1
    assert 'absolute deadline' in result.errors[0]
    later_step.execute.assert_not_awaited()
    if phase in {'scan', 'summary-lookup'}:
        assert store.get.await_count == 1
    elif phase == 'document':
        assert store.get.await_count == 2
    elif phase in {'content', 'summary-store'}:
        assert store.ingest.await_count == 1
    else:
        assert store.delete.await_count == (2 if phase == 'removed-summary' else 1)


@pytest.mark.parametrize('failure', [TimeoutError, httpx.ReadTimeout, httpx.TimeoutException])
async def test_provider_timeout_keeps_inline_embedding_fallback(failure):
    store, embeddings = MockKnowledgeStorePort(), MockEmbeddingsPort()
    embeddings.embed = AsyncMock(side_effect=[failure('provider timeout'), [[.1]]])
    llm = MockLLMPort(response='Overview')
    engine = IngestEngine(
        batch_steps=[ChunkStep(), EmbedStep(MockEmbeddingsPort()), StoreStep(store)],
        finalize_steps=[BodyOfKnowledgeSummaryStep(llm, knowledge_store_port=store, embeddings_port=embeddings),
                        EmbedStep(embeddings), StoreStep(store)],
        batch_size=1,
    )

    result = await engine.run([document(1)], 'test')

    assert result.success
    assert embeddings.embed.await_count == 2
    assert any(row['document'] == 'Overview' for row in store.collections['test'])


@pytest.mark.parametrize('failure', [RuntimeError, TimeoutError, httpx.TimeoutException, httpx.ConnectTimeout,
                                     httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout])
async def test_nonterminal_inline_store_error_keeps_finalize_fallback(failure):
    store = MockKnowledgeStorePort()
    ingest = store.ingest
    calls = []

    async def fail_once(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise failure('store unavailable')
        await ingest(*args, **kwargs)

    store.ingest = fail_once
    embeddings = MockEmbeddingsPort()
    engine = IngestEngine(
        batch_steps=[ChunkStep()],
        finalize_steps=[BodyOfKnowledgeSummaryStep(MockLLMPort(response='Overview'),
                                                 knowledge_store_port=store, embeddings_port=embeddings),
                        EmbedStep(embeddings), StoreStep(store)],
        batch_size=1,
    )

    result = await engine.run([document(1)], 'test')

    assert result.success
    assert len(calls) == 2
    assert store.collections['test'][0]['document'] == 'Overview'


def test_operation_timeout_implements_store_deadline_contract():
    error = OperationTimeout('deadline')
    assert isinstance(error, StoreDeadlineExceeded)
    assert isinstance(error, httpx.TimeoutException)
