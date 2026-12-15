"""Core snapshots drive real ingest and retrieval plugins with in-memory ports."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from nats.errors import Error as NATSError
from pydantic import ValidationError

from core.adapters.index_versions import IndexVersions
from core.adapters.jetstream import JetStreamEngine
from core.events.ingestion import CoreSpaceIngestion, CoreWebsiteBatchIngestion
from plugins.expert.plugin import ExpertPlugin
from plugins.guidance.plugin import DEFAULT_COLLECTIONS, GuidancePlugin
from plugins.ingest_space.plugin import IngestSpacePlugin
from plugins.ingest_website.plugin import IngestWebsitePlugin
from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort, MockLLMPort, make_input
from tests.core.test_index_versions import MemoryKV, chroma


def ingestion_command(kind):
    agent, invocation = str(uuid4()), str(uuid4())
    return SimpleNamespace(
        data=json.dumps({'v': 1, 'kind': f'ai.ingest.{kind}', 'aggregate_id': agent,
                         'payload': {'agent_id': agent, 'invocation_id': invocation}}).encode(),
        ack_sync=AsyncMock(), nak=AsyncMock(), term=AsyncMock(), in_progress=AsyncMock(),
        metadata=SimpleNamespace(stream='ALKEMIO', sequence=SimpleNamespace(stream=1), num_delivered=1),
    )


def snapshot(kind='space', **overrides):
    data = {'personaId': str(uuid4()), 'purpose': 'knowledge', 'type': kind}
    if kind == 'website':
        data['baseUrls'] = ['https://alkem.io', 'https://welcome.alkem.io', 'https://www.alkemio.org']
    else:
        data.update(bodyOfKnowledgeId=str(uuid4()), documents=[{
            'id': 'doc-1', 'title': 'Schedule', 'content': 'The launch is Tuesday.',
            'source': 'https://alkem.io/schedule', 'type': 'post',
        }])
    if kind == 'space':
        data['knowledgeRevision'] = 'a' * 64
    return {**data, **overrides}


async def deliver(worker, command, data, handler, status=200):
    command.ack_sync.reset_mock()
    command.metadata.num_delivered += 1
    envelope = json.loads(command.data)

    def input_for(request):
        assert request.url.path == f'/internal/ai/ingestions/{envelope["payload"]["invocation_id"]}'
        assert request.url.params['agent_id'] == envelope['payload']['agent_id']
        return httpx.Response(status, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(input_for)) as client:
        await worker.deliver(client, command, handler)


def worker_for(kind, command):
    worker = JetStreamEngine('nats://test', 'http://core', 5, f'ingest-{kind}')
    worker.connection = Mock(flush=AsyncMock())

    async def publish(subject, data):
        command.ack_sync.assert_not_awaited()
        assert subject == 'alkemio.ai.ingest.completion'
        envelope = json.loads(command.data)
        assert set(json.loads(data)) == {'v', 'invocation_id', 'agent_id', 'failed'}
        assert json.loads(data)['agent_id'] == envelope['payload']['agent_id']

    worker.connection.jetstream.return_value.publish = AsyncMock(side_effect=publish)
    return worker


@pytest.mark.parametrize('source_type', ['space', 'knowledge_base'])
async def test_space_snapshot_ingestion_retry_update_removal_and_expert_retrieval(source_type):
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    store, rows = chroma()
    versions = IndexVersions(MemoryKV())
    plugin = IngestSpacePlugin(llm, embeddings, store, summarize_enabled=False)
    data, command = snapshot(source_type), ingestion_command('space')
    worker = worker_for('space', command)
    worker.index_versions = versions
    await deliver(worker, command, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is False
    command.ack_sync.assert_awaited_once()
    collection = f'{data["bodyOfKnowledgeId"]}-knowledge'
    assert len(rows) == 1 and all(name.startswith('vcv1-') for name in rows)
    original_calls = len(embeddings.calls)
    await deliver(worker, command, data, plugin.handle)
    assert len(embeddings.calls) == original_calls * 2
    assert len(rows) == 2
    expert = ExpertPlugin(llm=llm, knowledge_store=store)
    async with versions.read_scope([collection], 5, data.get('knowledgeRevision')):
        await expert.handle(make_input(engine='expert', bodyOfKnowledgeID=data['bodyOfKnowledgeId'], message='When is launch?'))
    assert 'The launch is Tuesday.' in str(llm.calls[-1])
    data['documents'][0]['content'] = 'The launch is Wednesday.'
    await deliver(worker, command, data, plugin.handle)
    async with versions.read_scope([collection], 5, data.get('knowledgeRevision')):
        await expert.handle(make_input(engine='expert', bodyOfKnowledgeID=data['bodyOfKnowledgeId'], message='When is launch?'))
    assert 'Wednesday' in str(llm.calls[-1])
    assert 'Tuesday' not in str(llm.calls[-1])
    # Another source collection must survive this source's removal.
    other = snapshot(source_type)
    await deliver(worker, command, other, plugin.handle)
    other_collection = f'{other["bodyOfKnowledgeId"]}-knowledge'
    data['documents'] = []
    await deliver(worker, command, data, plugin.handle)
    async with versions.read_scope([collection], 5, data.get('knowledgeRevision')):
        assert not (await store.get(collection)).ids
    async with versions.read_scope([other_collection], 5, other.get('knowledgeRevision')):
        assert (await store.get(other_collection)).ids
    assert collection not in rows and other_collection not in rows


async def test_web_snapshot_real_crawler_pipeline_and_guidance(monkeypatch):
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    store, rows = chroma()
    versions = IndexVersions(MemoryKV())
    html = '<html><title>Schedule</title><body><p>The public launch is Tuesday.</p></body></html>'
    monkeypatch.setattr('plugins.ingest_website.crawler.check_destination', AsyncMock(return_value=SimpleNamespace(allowed=True)))
    fetch = AsyncMock(side_effect=lambda url, **kw: SimpleNamespace(body=html.encode(), url=url))
    monkeypatch.setattr('plugins.ingest_website.crawler.guarded_fetch', fetch)
    plugin = IngestWebsitePlugin(llm, embeddings, store, summarize_enabled=False)
    data, command = snapshot('website'), ingestion_command('website')
    worker = worker_for('website', command)
    worker.index_versions = versions
    await deliver(worker, command, data, plugin.handle)
    assert len(rows) == 3 and all(name.startswith('vcv1-') for name in rows)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is False
    first_calls = len(embeddings.calls)
    await deliver(worker, command, data, plugin.handle)
    assert len(embeddings.calls) == first_calls * 2
    assert len(rows) == 6
    async with versions.read_scope(DEFAULT_COLLECTIONS, 5):
        await GuidancePlugin(llm=llm, knowledge_store=store).handle(make_input(engine='guidance', message='When is launch?'))
    assert 'The public launch is Tuesday.' in str(llm.calls[-1])
    html = html.replace('Tuesday', 'Thursday')
    await deliver(worker, command, data, plugin.handle)
    async with versions.read_scope(DEFAULT_COLLECTIONS, 5):
        await GuidancePlugin(llm=llm, knowledge_store=store).handle(make_input(engine='guidance', message='When is launch?'))
    assert 'Thursday' in str(llm.calls[-1]) and 'Tuesday' not in str(llm.calls[-1])
    html = '<html><body></body></html>'
    await deliver(worker, command, data, plugin.handle)
    async with versions.read_scope(DEFAULT_COLLECTIONS, 5):
        for collection in DEFAULT_COLLECTIONS:
            assert not (await store.get(collection)).ids
    assert set(DEFAULT_COLLECTIONS).isdisjoint(rows)


@pytest.mark.parametrize('kind,status', [('space', 404), ('website', 404), ('space', 503), ('website', 503)])
async def test_stale_and_transient_input(kind, status):
    command, handler = ingestion_command(kind), AsyncMock()
    worker = worker_for(kind, command)
    await deliver(worker, command, {}, handler, status)
    handler.assert_not_awaited()
    worker.connection.jetstream.return_value.publish.assert_not_awaited()
    if status == 404:
        command.ack_sync.assert_awaited_once()
    else:
        assert command.metadata.num_delivered == 2
        command.nak.assert_awaited_once_with(delay=4)


@pytest.mark.parametrize('case', ['missing-documents', 'partial', 'bad-document', 'duplicate', 'bad-source', 'bad-persona', 'wrong-type', 'arbitrary-url', 'obsolete-singular-url'])
async def test_invalid_snapshots_fail_without_plugin_or_pruning(case):
    kind = 'website' if case in {'arbitrary-url', 'obsolete-singular-url'} else 'space'
    data = snapshot(kind)
    if case == 'missing-documents':
        del data['documents']
    elif case == 'partial':
        data['truncated'] = True
    elif case == 'bad-document':
        data['documents'][0]['content'] = 5
    elif case == 'duplicate':
        data['documents'].append(data['documents'][0])
    elif case == 'bad-source':
        data['bodyOfKnowledgeId'] = 'invalid'
    elif case == 'bad-persona':
        data['personaId'] = 'invalid'
    elif case == 'wrong-type':
        data['type'] = 'website'
    elif case == 'arbitrary-url':
        data['baseUrls'][0] = 'https://public.example'
        with pytest.raises(ValidationError) as refused:
            CoreWebsiteBatchIngestion.model_validate(data)
        assert refused.value.errors()[0]['loc'] == ('baseUrls',)
        assert 'complete canonical site list' in refused.value.errors()[0]['msg']
    else:
        data['baseUrl'] = 'https://alkem.io'
        with pytest.raises(ValidationError) as refused:
            CoreWebsiteBatchIngestion.model_validate(data)
        assert refused.value.errors()[0]['loc'] == ('baseUrl',)
        assert refused.value.errors()[0]['type'] == 'extra_forbidden'
    command, handler = ingestion_command(kind), AsyncMock()
    worker = worker_for(kind, command)
    await deliver(worker, command, data, handler)
    handler.assert_not_awaited()
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    command.ack_sync.assert_awaited_once()


@pytest.mark.parametrize('kind', ['space', 'website'])
async def test_ingest_publish_failure_retries_without_ack(kind):
    command = ingestion_command(kind)
    worker = worker_for(kind, command)
    worker.connection.jetstream.return_value.publish.side_effect = NATSError()
    await deliver(worker, command, snapshot(kind), AsyncMock(return_value=SimpleNamespace(result='success')))
    command.nak.assert_awaited_once_with(delay=2)
    command.ack_sync.assert_not_awaited()


async def test_failed_real_pipeline_reports_failure_and_preserves_old_content():
    store, embeddings = MockKnowledgeStorePort(), MockEmbeddingsPort()
    data, command = snapshot(), ingestion_command('space')
    plugin = IngestSpacePlugin(MockLLMPort(), embeddings, store, summarize_enabled=False)
    worker = worker_for('space', command)
    await deliver(worker, command, data, plugin.handle)
    collection = f'{data["bodyOfKnowledgeId"]}-knowledge'
    original = list(store.collections[collection])
    embeddings.embed = AsyncMock(side_effect=RuntimeError('embedding unavailable'))
    data['documents'] = [dict(data['documents'][0], id='replacement', content='New launch date.')]
    await deliver(worker, command, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    assert store.collections[collection] == original


async def test_snapshot_body_is_bounded(monkeypatch):
    monkeypatch.setattr('core.adapters.jetstream.MAX_INGESTION_BYTES', 10)
    command, handler = ingestion_command('space'), AsyncMock()
    worker = worker_for('space', command)
    await deliver(worker, command, snapshot(), handler)
    handler.assert_not_awaited()
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True


def test_website_roots_are_not_caller_selected():
    with pytest.raises(ValueError):
        CoreWebsiteBatchIngestion.model_validate(snapshot('website', baseUrls=[
            'http://alkem.io', 'https://welcome.alkem.io', 'https://www.alkemio.org',
        ]))
    with pytest.raises(ValueError):
        CoreSpaceIngestion.model_validate(snapshot(purpose='private'))


@pytest.mark.parametrize('kind', ['space', 'website'])
@pytest.mark.parametrize('field', ['invocation_id', 'agent_id', 'aggregate_id', 'kind', 'v'])
async def test_malformed_ingestion_command_is_terminated_before_admission(kind, field):
    command, handler = ingestion_command(kind), AsyncMock()
    envelope = json.loads(command.data)
    if field in {'invocation_id', 'agent_id'}:
        envelope['payload'][field] = 123
    elif field == 'aggregate_id':
        envelope[field] = str(uuid4())
    elif field == 'kind':
        envelope[field] = 'ai.ingest.other'
    else:
        envelope[field] = 2
    command.data = json.dumps(envelope).encode()
    worker = worker_for(kind, command)
    client = AsyncMock()
    await worker.deliver(client, command, handler)
    command.term.assert_awaited_once()
    client.get.assert_not_awaited()
    client.stream.assert_not_called()
    handler.assert_not_awaited()
    worker.connection.jetstream.return_value.publish.assert_not_awaited()


@pytest.mark.parametrize('kind', ['space', 'website'])
async def test_ingestion_consumer_uses_distinct_subject_and_durable(monkeypatch, kind):
    import asyncio

    from core.config import BaseConfig

    config = BaseConfig(plugin_type=f'ingest-{kind}', messaging_transport='jetstream',
        nats_url='nats://test', core_internal_url='http://core.test', llm_api_key='test')
    connection = Mock(close=AsyncMock())
    consumer = Mock(fetch=AsyncMock(side_effect=asyncio.CancelledError))
    connection.jetstream.return_value.pull_subscribe = AsyncMock(return_value=consumer)
    monkeypatch.setattr('core.adapters.jetstream.nats.connect', AsyncMock(return_value=connection))
    worker = JetStreamEngine(config.nats_url, config.core_internal_url, 5, config.plugin_type)
    await worker.start(AsyncMock())
    call = connection.jetstream.return_value.pull_subscribe.call_args
    assert call.args == (f'alkemio.ai.ingest.{kind}.*',)
    assert call.kwargs['durable'] == f'vc-engine-ingest-{kind}'
    await worker.close()


async def test_malformed_snapshot_json_reports_failed_completion():
    command, handler = ingestion_command('space'), AsyncMock()
    worker = worker_for('space', command)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'{"documents":['))) as client:
        await worker.deliver(client, command, handler)
    handler.assert_not_awaited()
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    command.ack_sync.assert_awaited_once()


async def test_failed_website_read_preserves_index_and_reports_failure(monkeypatch):
    from plugins.ingest_website.crawler import CrawlError

    llm, store = MockLLMPort(), MockKnowledgeStorePort()
    original = [{'id': 'existing', 'document': 'Old public content', 'metadata': {'embeddingType': 'chunk'}}]
    store.collections['alkem.io-knowledge'] = original.copy()
    monkeypatch.setattr('plugins.ingest_website.plugin.crawl', AsyncMock(side_effect=CrawlError('Incomplete site')))
    plugin = IngestWebsitePlugin(llm, MockEmbeddingsPort(), store, summarize_enabled=False)
    command = ingestion_command('website')
    worker = worker_for('website', command)
    await deliver(worker, command, snapshot('website'), plugin.handle)
    assert store.collections['alkem.io-knowledge'] == original
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    command.ack_sync.assert_awaited_once()


@pytest.mark.parametrize('cleared_content', ['', ' \t\n '])
@pytest.mark.parametrize('keep_other_document', [False, True])
async def test_cleared_snapshot_document_removes_passages_and_summary(cleared_content, keep_other_document):
    llm, store = MockLLMPort(), MockKnowledgeStorePort()
    plugin = IngestSpacePlugin(llm, MockEmbeddingsPort(), store, chunk_threshold=1)
    data, command = snapshot(), ingestion_command('space')
    if keep_other_document:
        data['documents'].append(dict(data['documents'][0], id='doc-2', content='Keep this published page.'))
    worker = worker_for('space', command)
    collection = f'{data["bodyOfKnowledgeId"]}-knowledge'
    await deliver(worker, command, data, plugin.handle)
    assert any(item['metadata']['documentId'] == 'doc-1-summary' for item in store.collections[collection])

    data['documents'][0]['content'] = cleared_content
    for _ in range(2):
        await deliver(worker, command, data, plugin.handle)
        assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is False
        remaining = store.collections[collection]
        assert not any(item['metadata']['documentId'] in {'doc-1', 'doc-1-summary'} for item in remaining)
        if keep_other_document:
            assert any(item['metadata']['documentId'] == 'doc-2' for item in remaining)


@pytest.mark.parametrize('outcome', ['success', 'stale', 'http-error', 'invalid', 'publish-failure', 'cancel'])
async def test_delivery_renews_during_admission_through_settlement_and_stops(monkeypatch, outcome):
    import asyncio

    real_sleep = asyncio.sleep
    renewed = asyncio.Event()
    renewal_tasks = set()
    stage = ''
    seen = []

    async def tick(seconds):
        assert seconds == 10
        renewal_tasks.add(asyncio.current_task())
        await real_sleep(0)

    async def renew():
        seen.append(stage)
        renewed.set()

    async def renew_during(name):
        nonlocal stage
        stage = name
        renewed.clear()
        await asyncio.wait_for(renewed.wait(), timeout=0.2)

    monkeypatch.setattr('core.adapters.jetstream.asyncio.sleep', tick)
    command = ingestion_command('space')
    command.in_progress.side_effect = renew
    worker = worker_for('space', command)
    data = snapshot()

    class SnapshotStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{'
            await renew_during('body')
            if outcome == 'cancel':
                raise asyncio.CancelledError
            body = json.dumps(data).encode() if outcome != 'invalid' else b'{invalid'
            yield body[1:]

    async def input_for(request):
        await renew_during('admission')
        status = {'stale': 404, 'http-error': 503}.get(outcome, 200)
        return httpx.Response(status, stream=SnapshotStream())

    async def handle(event):
        assert isinstance(event, CoreSpaceIngestion)
        await renew_during('plugin')
        return SimpleNamespace(result='success')

    async def publish(subject, body):
        await renew_during('publish')
        assert json.loads(body)['failed'] is (outcome == 'invalid')
        if outcome == 'publish-failure':
            raise NATSError()

    async def settle(*args, **kwargs):
        await renew_during('settle')

    command.ack_sync.side_effect = command.nak.side_effect = settle
    worker.connection.jetstream.return_value.publish.side_effect = publish
    async with httpx.AsyncClient(transport=httpx.MockTransport(input_for)) as client:
        if outcome == 'cancel':
            with pytest.raises(asyncio.CancelledError):
                await worker.deliver(client, command, handle)
        else:
            await worker.deliver(client, command, handle)

    assert 'admission' in seen
    if outcome not in {'stale', 'http-error'}:
        assert 'body' in seen
    if outcome in {'success', 'publish-failure'}:
        assert 'plugin' in seen
    if outcome in {'success', 'invalid', 'publish-failure'}:
        assert 'publish' in seen
    if outcome != 'cancel':
        assert 'settle' in seen
    assert renewal_tasks and all(task.done() for task in renewal_tasks)
    renewals = command.in_progress.await_count
    await real_sleep(0)
    assert command.in_progress.await_count == renewals


@pytest.mark.parametrize('kind', ['space', 'website'])
@pytest.mark.parametrize('empty_shape', ['empty', 'blank', 'summary-only'])
@pytest.mark.parametrize('summarize_refresh', [True, False])
async def test_empty_refresh_removes_all_derived_entries(monkeypatch, kind, empty_shape, summarize_refresh):
    store = MockKnowledgeStorePort()
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    if kind == 'space':
        plugin = IngestSpacePlugin(llm, embeddings, store, chunk_threshold=1)
    else:
        plugin = IngestWebsitePlugin(llm, embeddings, store, chunk_threshold=1)
        crawler = AsyncMock(return_value=[{
            'url': 'https://alkem.io/schedule',
            'html': '<html><body>The launch is Tuesday.</body></html>',
        }])
        monkeypatch.setattr('plugins.ingest_website.plugin.crawl', crawler)
    data, command = snapshot(kind), ingestion_command(kind)
    worker = worker_for(kind, command)
    collection = f'{data["bodyOfKnowledgeId"]}-knowledge' if kind == 'space' else 'alkem.io-knowledge'
    await deliver(worker, command, data, plugin.handle)
    assert any(item['id'] == 'body-of-knowledge-summary-0' for item in store.collections[collection])
    assert any(item['metadata']['documentId'].endswith('-summary') and
               item['metadata']['documentId'] != 'body-of-knowledge-summary'
               for item in store.collections[collection])
    store.collections['other-knowledge'] = list(store.collections[collection])
    other = list(store.collections['other-knowledge'])
    if empty_shape == 'summary-only':
        store.collections[collection] = [item for item in store.collections[collection]
                                         if item['id'] == 'body-of-knowledge-summary-0']
    plugin._summarize_enabled = summarize_refresh
    if kind == 'space':
        data['documents'] = ([dict(data['documents'][0], content=' \t\n ')]
                             if empty_shape == 'blank' else [])
    else:
        crawler.return_value = ([{'url': 'https://alkem.io/schedule', 'html': '<body> </body>'}]
                                if empty_shape == 'blank' else [])
    for _ in range(2):
        await deliver(worker, command, data, plugin.handle)
        assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is False
        command.ack_sync.assert_awaited_once()
        assert store.collections[collection] == []
        assert store.collections['other-knowledge'] == other


@pytest.mark.parametrize('kind', ['space', 'website'])
async def test_empty_refresh_read_failure_preserves_all_entries(monkeypatch, kind):
    store = MockKnowledgeStorePort()
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    if kind == 'space':
        plugin = IngestSpacePlugin(llm, embeddings, store)
    else:
        plugin = IngestWebsitePlugin(llm, embeddings, store)
        monkeypatch.setattr('plugins.ingest_website.plugin.crawl', AsyncMock(return_value=[]))
    data, command = snapshot(kind), ingestion_command(kind)
    if kind == 'space':
        data['documents'] = []
    collection = f'{data["bodyOfKnowledgeId"]}-knowledge' if kind == 'space' else 'alkem.io-knowledge'
    original = [{'id': 'body-of-knowledge-summary-0', 'document': 'Old summary',
                 'metadata': {'documentId': 'body-of-knowledge-summary', 'embeddingType': 'summary'}}]
    store.collections[collection] = original.copy()
    store.get = AsyncMock(side_effect=RuntimeError('store unavailable'))
    worker = worker_for(kind, command)
    await deliver(worker, command, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    command.ack_sync.assert_awaited_once()
    assert store.collections[collection] == original


@pytest.mark.parametrize('operation', ['upsert', 'delete'])
@pytest.mark.parametrize('mutation_fails', [False, True])
async def test_ingestion_deadline_drains_chroma_before_completion_and_next_refresh(monkeypatch, operation, mutation_fails):
    import asyncio
    import threading

    from core.adapters.chromadb import ChromaDBAdapter

    rows = {}
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    block_next = False
    blocked_calls = 0

    def mutate(name):
        nonlocal block_next, blocked_calls
        if block_next and name == operation:
            block_next = False
            blocked_calls += 1
            loop.call_soon_threadsafe(started.set)
            if not release.wait(30):
                raise RuntimeError('test did not release mutation')
            if mutation_fails:
                raise RuntimeError('mutation failed after deadline')

    def upsert(documents, metadatas, ids, embeddings):
        mutate('upsert')
        for doc, meta, item_id, embedding in zip(documents, metadatas, ids, embeddings):
            rows[item_id] = {'document': doc, 'metadata': meta, 'embedding': embedding}

    def matches(item_id, row, ids=None, where=None):
        return (ids is None or item_id in ids) and (where is None or all(
            row['metadata'].get(key) == value for key, value in where.items()
        ))

    def get(ids=None, where=None, include=None):
        items = [(item_id, row) for item_id, row in rows.items() if matches(item_id, row, ids, where)]
        return {'ids': [item_id for item_id, _ in items],
                'metadatas': [row['metadata'] for _, row in items],
                'documents': [row['document'] for _, row in items],
                'embeddings': [row['embedding'] for _, row in items]}

    def delete(ids=None, where=None):
        mutate('delete')
        for item_id, row in list(rows.items()):
            if matches(item_id, row, ids, where):
                del rows[item_id]

    store = ChromaDBAdapter.__new__(ChromaDBAdapter)
    store._distance_fn = 'cosine'
    store._client = Mock()
    store._client.get_or_create_collection.return_value = Mock(upsert=upsert, get=get, delete=delete)
    plugin = IngestSpacePlugin(MockLLMPort(), MockEmbeddingsPort(), store, summarize_enabled=False)
    data, command = snapshot(), ingestion_command('space')
    worker = worker_for('space', command)
    await deliver(worker, command, data, plugin.handle)
    assert [row['document'] for row in rows.values()] == ['The launch is Tuesday.']
    worker.connection.jetstream.return_value.publish.reset_mock()
    draining = asyncio.Event()
    real_wait, real_wait_for = asyncio.wait, asyncio.wait_for

    async def expire_after_mutation_starts(awaitable, timeout):
        if timeout != 0:
            return await real_wait_for(awaitable, timeout)
        handler = asyncio.ensure_future(awaitable)
        await real_wait_for(started.wait(), timeout=5)
        return await real_wait_for(handler, timeout=0)

    async def wait_for_mutation(tasks, **kwargs):
        if started.is_set():
            draining.set()
        return await real_wait(tasks, **kwargs)

    monkeypatch.setattr('core.adapters.jetstream.asyncio.wait_for', expire_after_mutation_starts)
    monkeypatch.setattr('core.adapters.chromadb.asyncio.wait', wait_for_mutation)
    worker.timeout = 0
    block_next = True
    data['documents'][0]['content'] = 'The launch is Wednesday.'
    delivery = asyncio.create_task(deliver(worker, command, data, plugin.handle))
    try:
        await real_wait_for(draining.wait(), timeout=5)
        assert not delivery.done()
        worker.connection.jetstream.return_value.publish.assert_not_awaited()
        command.ack_sync.assert_not_awaited()
    finally:
        release.set()
        await delivery
    assert blocked_calls == 1
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    command.ack_sync.assert_awaited_once()

    worker.timeout = 5
    data['documents'][0]['content'] = 'The launch is Thursday.'
    await deliver(worker, command, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is False
    assert [row['document'] for row in rows.values()] == ['The launch is Thursday.']


@pytest.mark.parametrize('operation', ['upsert', 'delete'])
async def test_shutdown_keeps_delivery_and_connection_until_chroma_settles(monkeypatch, operation):
    import asyncio
    import threading

    from core.adapters.chromadb import ChromaDBAdapter

    started, renew, renewed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    real_sleep = asyncio.sleep

    async def sleep(delay):
        if delay == 10:
            await renew.wait()
            renew.clear()
        else:
            await real_sleep(delay)

    def mutate(**kwargs):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(30):
            raise RuntimeError('test did not release mutation')

    store = ChromaDBAdapter.__new__(ChromaDBAdapter)
    store._distance_fn = 'cosine'
    store._client = Mock()
    store._client.get_or_create_collection.return_value = Mock(upsert=mutate, delete=mutate)
    command = ingestion_command('space')
    command.in_progress.side_effect = renewed.set
    worker = worker_for('space', command)
    worker.connection.close = AsyncMock()
    worker.delivering = True
    monkeypatch.setattr('core.adapters.jetstream.SHUTDOWN_GRACE_SECONDS', 0)
    monkeypatch.setattr('core.adapters.jetstream.asyncio.sleep', sleep)

    async def handle(event):
        collection = f'{event.body_of_knowledge_id}-knowledge'
        if operation == 'upsert':
            await store.ingest(collection, ['text'], [{}], ['id'], [[0.1]])
        else:
            await store.delete(collection, ids=['id'])
        return SimpleNamespace(result='success')

    worker.worker = asyncio.create_task(deliver(worker, command, snapshot(), handle))
    closing = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        closing = asyncio.create_task(worker.close())
        # Cross the former five-second shutdown cutoff with the mutation held.
        await asyncio.wait({closing}, timeout=5.1)
        assert not closing.done()
        worker.connection.close.assert_not_awaited()
        renew.set()
        await asyncio.wait_for(renewed.wait(), timeout=5)
        worker.connection.jetstream.return_value.publish.assert_not_awaited()
        command.ack_sync.assert_not_awaited()
    finally:
        release.set()
        if closing is not None:
            await closing
        await asyncio.gather(worker.worker, return_exceptions=True)
    assert worker.worker.done()
    worker.connection.close.assert_awaited_once_with()


async def test_chroma_write_timeout_reports_failure_without_orphan_cleanup(monkeypatch):
    from core.adapters.chromadb import ChromaDBAdapter

    monkeypatch.setattr('core.adapters.chromadb.BASE_DELAY', 0)
    store = ChromaDBAdapter.__new__(ChromaDBAdapter)
    collection = Mock()
    collection.get.return_value = {'ids': [], 'metadatas': [], 'documents': []}
    collection.upsert.side_effect = httpx.ReadTimeout('write response never arrived')
    store._client = Mock()
    store._client.get_or_create_collection.return_value = collection
    store._distance_fn = 'cosine'
    data, command = snapshot(), ingestion_command('space')
    plugin = IngestSpacePlugin(MockLLMPort(), MockEmbeddingsPort(), store, summarize_enabled=False)
    worker = worker_for('space', command)
    await deliver(worker, command, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed'] is True
    assert collection.upsert.call_count == 3
    collection.delete.assert_not_called()
    store._client.delete_collection.assert_not_called()
    command.ack_sync.assert_awaited_once()


async def test_new_immutable_collection_reads_once_across_batches():
    store, rows = chroma()
    store.get = AsyncMock(wraps=store.get)
    embeddings = MockEmbeddingsPort()
    plugin = IngestSpacePlugin(MockLLMPort(), embeddings, store, summarize_enabled=False,
                               ingest_batch_size=3)
    data, command = snapshot(), ingestion_command('space')
    data['documents'] = [dict(data['documents'][0], id=f'doc-{i}', content=f'Content {i}')
                         for i in range(12)]
    worker = worker_for('space', command)
    worker.index_versions = IndexVersions(MemoryKV())

    for _ in range(2):
        store.get.reset_mock()
        store._client.get_or_create_collection.reset_mock()
        embeddings.calls.clear()
        await deliver(worker, command, data, plugin.handle)
        assert store.get.await_count == 1
        assert not json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']
        assert store.get.call_args.kwargs == {
            'collection': f'{data["bodyOfKnowledgeId"]}-knowledge', 'include': ['metadatas'],
        }
        # One metadata scan plus four writes, each through the synchronous adapter.
        assert store._client.get_or_create_collection.call_count == 5
        assert len(embeddings.calls) == 4
    assert len(rows) == 2
    assert all(name.startswith('vcv1-') and len(values) == 12 for name, values in rows.items())


@pytest.mark.parametrize('kind', ['space', 'website'])
async def test_legacy_refresh_reuses_embeddings_updates_and_removes(monkeypatch, kind):
    from core.adapters.chromadb import LegacyChromaDBAdapter
    from core.domain.ingest_pipeline import Document, DocumentMetadata
    from core.events.ingest_space import IngestBodyOfKnowledge
    from core.events.ingest_website import IngestWebsite

    boundary, rows = chroma()
    monkeypatch.setattr('core.adapters.chromadb.chromadb.HttpClient', lambda **_kwargs: boundary._client)
    store = LegacyChromaDBAdapter(host='chroma.test')
    store.get = AsyncMock(wraps=store.get)
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    content = 'The launch is Tuesday.'

    if kind == 'space':
        data = snapshot()
        event = IngestBodyOfKnowledge.model_validate({
            k: v for k, v in data.items() if k not in {'documents', 'knowledgeRevision'}
        })
        collection = f'{event.body_of_knowledge_id}-knowledge'

        async def read(*_args):
            return [Document(content=content, metadata=DocumentMetadata(
                document_id='doc-1', title='Schedule', source='https://alkem.io/schedule', type='post',
            ))] if content else []

        monkeypatch.setattr('plugins.ingest_space.space_reader.read_body_of_knowledge', read)
        plugin = IngestSpacePlugin(llm, embeddings, store, graphql_client=Mock(), summarize_enabled=False)
    else:
        event = IngestWebsite.model_validate({
            **{k: v for k, v in snapshot('website').items() if k != 'baseUrls'},
            'baseUrl': 'https://alkem.io',
        })
        collection = DEFAULT_COLLECTIONS[0]

        async def crawl(url, **kwargs):
            assert not kwargs['require_complete']
            return [{'url': url, 'html': f'<html><title>Schedule</title><body>{content}</body></html>'}] if content else []

        monkeypatch.setattr('plugins.ingest_website.plugin.crawl', crawl)
        plugin = IngestWebsitePlugin(llm, embeddings, store, summarize_enabled=False)

    assert (await plugin.handle(event)).result == 'success'
    assert store.get.await_count == 1
    assert set(rows) == {collection}
    first_calls = len(embeddings.calls)
    store.get.reset_mock()
    assert (await plugin.handle(event)).result == 'success'
    assert len(embeddings.calls) == first_calls
    assert store.get.await_count == 2
    assert store.get.call_args.kwargs['where'] == {
        'documentId': 'doc-1' if kind == 'space' else 'https://alkem.io',
    }
    content = 'The launch is Wednesday.'
    assert (await plugin.handle(event)).result == 'success'
    assert len(embeddings.calls) == first_calls + 1
    assert 'Wednesday' in str(rows[collection]) and 'Tuesday' not in str(rows[collection])
    await store.ingest('other-knowledge', ['Keep me'], [{}], ['other'], [[.1]])
    content = ''
    assert (await plugin.handle(event)).result == 'success'
    assert not rows[collection]
    assert rows['other-knowledge']


@pytest.mark.parametrize('kind', ['space', 'website'])
@pytest.mark.parametrize('publication_fault', [False, True])
async def test_distinct_obsolete_admitted_refresh_completes_before_ack(kind, publication_fault):
    from core.adapters.index_versions import GUIDANCE_GROUP
    message = ingestion_command(kind)
    worker = worker_for(kind, message)
    worker.index_versions = IndexVersions(MemoryKV())
    data = snapshot(kind)
    logical = GUIDANCE_GROUP if kind == 'website' else f'{data["bodyOfKnowledgeId"]}-knowledge'
    await worker.index_versions.claim(logical, (2, 1), 30)
    publish = worker.connection.jetstream.return_value.publish
    if publication_fault:
        publish.side_effect = NATSError
    handle = AsyncMock()
    await deliver(worker, message, data, handle)
    handle.assert_not_awaited()
    publish.assert_awaited_once()
    completion = json.loads(publish.call_args.args[1])
    assert completion == {'v': 1, **json.loads(message.data)['payload'], 'failed': True}
    if publication_fault:
        message.ack_sync.assert_not_awaited()
        message.nak.assert_awaited_once_with(delay=2)
    else:
        message.ack_sync.assert_awaited_once()
