"""Version fences exercise the real adapter and delivery handler without services."""

import asyncio
import json
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nats.js.errors import KeyNotFoundError, KeyWrongLastSequenceError

from core.adapters.chromadb import ChromaDBAdapter
from core.adapters.index_versions import IndexVersions, VersionScope, Superseded, source_key
from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort
from tests.plugins.test_workshop_payload import (
    _reset_scripted_model as _reset_scripted_model,
)


class MemoryKV:
    def __init__(self):
        self.entries = {}
        self.revision = 0
        self.after_update = None

    async def get(self, key):
        if key not in self.entries:
            raise KeyNotFoundError
        return self.entries[key]

    async def create(self, key, value):
        return await self.update(key, value, last=0)

    async def update(self, key, value, last):
        old = self.entries.get(key)
        if (old.revision if old else 0) != last:
            raise KeyWrongLastSequenceError
        self.revision += 1
        self.entries[key] = SimpleNamespace(value=value, revision=self.revision)
        if self.after_update:
            await self.after_update(key, value)
        return self.revision


def chroma():
    """The synchronous Chroma boundary, partitioned by physical name."""
    collections = {}
    query_calls = []

    def collection(name, **_kwargs):
        rows = collections.setdefault(name, {})
        def upsert(documents, metadatas, ids, embeddings):
            rows.update({i: (d, m, e) for i, d, m, e in zip(ids, documents, metadatas, embeddings)})
        def get(ids=None, where=None, **_kwargs):
            selected = {i: r for i, r in rows.items() if (ids is None or i in ids) and
                        (where is None or MockKnowledgeStorePort._matches_where(r[1], {
                            k: v if k.startswith('$') or isinstance(v, dict) else {'$eq': v}
                            for k, v in where.items()
                        }))}
            return dict(ids=list(selected), documents=[r[0] for r in selected.values()],
                        metadatas=[r[1] for r in selected.values()], embeddings=[r[2] for r in selected.values()])
        def delete(ids=None, **_kwargs):
            for i in ids or list(rows):
                rows.pop(i, None)
        def query(**kwargs):
            query_calls.append((name, kwargs))
            result = get(where=kwargs.get('where'))
            return {k: [v] for k, v in result.items() if k != 'embeddings'} | {'distances': [[0.1] * len(result['ids'])]}
        return SimpleNamespace(upsert=upsert, get=get, delete=delete, query=query)

    def list_collections(*, limit, offset):
        return [SimpleNamespace(name=n) for n in list(collections)[offset:offset + limit]]

    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._distance_fn = 'cosine'
    adapter._query_embedding_cache = ContextVar('test_query_cache', default=None)
    adapter._query_calls = query_calls
    adapter._embeddings = MockEmbeddingsPort()
    adapter._client = Mock(get_or_create_collection=Mock(side_effect=collection),
                           list_collections=Mock(side_effect=list_collections),
                           delete_collection=Mock(side_effect=lambda n: collections.pop(n, None)))
    return adapter, collections


async def reached(hook: asyncio.Event, task: asyncio.Task) -> None:
    """Fail, rather than hang, when a task ends or stalls before its hook."""
    waiting = asyncio.ensure_future(hook.wait())
    await asyncio.wait({waiting, task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if not hook.is_set():
        task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
        pytest.fail(f'task did not reach its hook: {outcome!r}')


async def write(versions, adapter, logical, order, text):
    claim = await versions.claim(logical, order, 30)
    async with VersionScope(versions, {logical: claim.generation}, writable=True):
        await adapter.ingest(logical, [text], [{}], ['doc'], [[0.1]])
    await versions.activate(claim)
    return claim


async def test_late_accepted_write_and_delete_cannot_change_replacement():
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    logical = 'source-knowledge'
    old = await versions.claim(logical, (10, 1), 30)
    # Capture the operation the server accepted, then delay its execution.
    async with VersionScope(versions, {logical: old.generation}, writable=True):
        await adapter.ingest(logical, ['old'], [{}], ['doc'], [[0.1]])
    def late_upsert():
        rows[old.generation].update({'doc': ('old', {}, [0.1])})
    def late_delete():
        rows[old.generation].clear()
    new = await write(versions, adapter, logical, (10, 2), 'current')
    late_upsert()
    late_delete()
    with pytest.raises(Superseded):
        await versions.activate(old)
    async with versions.read_scope([logical], 30):
        assert (await adapter.get(logical)).documents == ['current']
    assert rows[new.generation]['doc'][0] == 'current'
    assert logical not in rows


async def test_concurrent_claims_redelivery_order_and_independent_sources():
    versions = IndexVersions(MemoryKV())
    claims = await asyncio.gather(*(versions.claim('a', (4, 1), 30) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(c, Superseded) for c in claims) == 1
    old = next(c for c in claims if not isinstance(c, BaseException))
    newer = await versions.claim('a', (5, 1), 30)
    with pytest.raises(Superseded):
        await versions.claim('a', (4, 99), 30)
    with pytest.raises(Superseded):
        await versions.activate(old)
    other = await versions.claim('b', (1, 1), 30)
    await versions.activate(other)
    await versions.activate(newer)


async def test_reader_pin_cleanup_failed_empty_and_uninitialized():
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    logical = 'source'
    rows[logical] = {'stale': ('legacy secret', {}, [])}
    async with versions.read_scope([logical], 30):
        assert (await adapter.get(logical)).documents == []
        assert (await adapter.query(logical, ['q'])).documents == [[]]
        assert (await adapter.query_lexical(logical, ['q'])).documents == [[]]
    first = await write(versions, adapter, logical, (1, 1), 'current')
    async with versions.read_scope([logical], 30):
        failed = await versions.claim(logical, (2, 1), 30)
        await versions.abandon(failed)
        assert (await adapter.get(logical)).documents == ['current']
        empty = await versions.claim(logical, (3, 1), 30)
        await versions.activate(empty)
        await versions.cleanup(adapter)
        assert first.generation in rows
        assert (await adapter.get(logical)).documents == ['current']
    await versions.cleanup(adapter)
    assert first.generation not in rows
    async with versions.read_scope([logical], 30):
        assert (await adapter.get(logical)).documents == []
    assert rows[logical]['stale'][0] == 'legacy secret'


async def test_lookup_failure_invalid_metadata_and_graph_names_fail_closed():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, _ = chroma()
    async with versions.read_scope(['source'], 30):
        for name in ['other', 'vcv1-staging', 'default-knowledge']:
            with pytest.raises(ValueError):
                await adapter.get(name)
        with pytest.raises(ValueError):
            await adapter.delete('source')
    kv.entries[source_key('source')] = SimpleNamespace(value=b'{"active":"other"}', revision=1)
    with pytest.raises(ValueError):
        async with versions.read_scope(['source'], 30):
            pytest.fail('invalid registry must not run a handler')
    kv.get = AsyncMock(side_effect=RuntimeError('store unavailable'))
    with pytest.raises(RuntimeError):
        async with versions.read_scope(['source'], 30):
            pytest.fail('lookup failure must not run a handler')


async def test_indeterminate_activation_is_retained_and_expired_owner_is_fenced(monkeypatch):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    first = await versions.claim('source', (1, 1), 30)
    async with VersionScope(versions, {'source': first.generation}, writable=True):
        await adapter.ingest('source', ['new'], [{}], ['doc'], [[0.1]])
    async def lost_ack(_key, _value):
        raise TimeoutError('accepted CAS lost acknowledgement')
    kv.after_update = lost_ack
    with pytest.raises(TimeoutError):
        await versions.activate(first)
    kv.after_update = None
    await versions.cleanup(adapter)
    assert first.generation in rows
    second = await versions.claim('source', (2, 1), 30)
    async with VersionScope(versions, {'source': second.generation}, writable=True):
        await adapter.ingest('source', ['abandoned'], [{}], ['doc'], [[0.1]])
    monkeypatch.setattr('core.adapters.index_versions.time.time', lambda: 10**12)
    await versions.cleanup(adapter)
    assert second.generation not in rows
    assert first.generation in rows
    with pytest.raises(Superseded):
        await versions.activate(second)



async def test_real_start_lost_write_redelivery_and_complete_handler_pin(monkeypatch):
    import httpx
    from nats.aio.msg import Msg
    from plugins.ingest_space.plugin import IngestSpacePlugin
    from tests.conftest import MockLLMPort
    from tests.core.test_ingestion_workers import snapshot, ingestion_command
    from tests.core.test_jetstream_ownership import running_worker, until

    monkeypatch.setattr('core.adapters.chromadb.BASE_DELAY', 0)
    kv = MemoryKV()
    adapter, rows = chroma()
    plugin = IngestSpacePlugin(MockLLMPort(), MockEmbeddingsPort(), adapter, summarize_enabled=False)
    data = snapshot()
    logical = f'{data["bodyOfKnowledgeId"]}-knowledge'
    data['documents'].append(dict(data['documents'][0], id='removed', content='Remove this document'))
    submitted, release = asyncio.Event(), asyncio.Event()
    server_operations = []
    original = adapter._client.get_or_create_collection.side_effect
    def collection(name, **kwargs):
        col = original(name, **kwargs)
        if not server_operations:
            upsert = col.upsert
            # The server owns this mutation already. The adapter sees a lost
            # response; cancelling the client cannot retract server_operations.
            def delayed(**values):
                server_operations.append(lambda: upsert(**values))
                raise httpx.ReadTimeout('lost response after submission')
            col.upsert = delayed
        return col
    adapter._client.get_or_create_collection.side_effect = collection

    async def old_handle(event):
        result = await plugin.handle(event)
        submitted.set()
        await release.wait()
        return result

    # The helper uses real start; only the network endpoints are replaced.
    original_open = IndexVersions.open.__func__
    async def open_fake(cls, js):
        js.key_value = AsyncMock(return_value=kv)
        return await original_open(cls, js)
    monkeypatch.setattr(IndexVersions, 'open', classmethod(open_fake))
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=data))
    def real_message(command, delivery):
        return Msg(_client=Mock(), subject='alkemio.ai.ingest.space.test',
                   reply=f'$JS.ACK.ALKEMIO.vc-engine-ingest-space.{delivery}.10.{delivery}.1700000000000000000.0',
                   data=command.data)
    async with running_worker(monkeypatch, old_handle, 'ingest-space', transport) as (old, nc, queue, callbacks):
        command = ingestion_command('space')
        first = real_message(command, 1)
        first.ack_sync, first.nak, first.in_progress = AsyncMock(), AsyncMock(), AsyncMock()
        await queue.put([first])
        await asyncio.wait_for(submitted.wait(), 2)
        nc.is_connected = False
        await callbacks['disconnected_cb']()
        await until(lambda: not old.delivering)
        data['documents'] = [dict(data['documents'][0], content='Replacement content')]
        async with running_worker(monkeypatch, plugin.handle, 'ingest-space') as (new, new_nc, new_queue, _cb):
            second = real_message(command, 2)
            second.ack_sync, second.nak, second.in_progress = AsyncMock(), AsyncMock(), AsyncMock()
            await new_queue.put([second])
            await until(lambda: second.ack_sync.await_count == 1)
            assert not json.loads(new_nc.jetstream.return_value.publish.call_args.args[1])['failed']
            async with new.index_versions.read_scope([logical], 30, data['knowledgeRevision']):
                assert (await adapter.get(logical)).documents == ['Replacement content']
                # Deliver the previously accepted server operation AFTER success.
                server_operations[0]()
                assert (await adapter.get(logical)).documents == ['Replacement content']
                assert (await adapter.query(logical, ['q'])).documents == [['Replacement content']]
                assert (await adapter.query_lexical(logical, ['Replacement'])).documents == [['Replacement content']]
            await new.index_versions.cleanup(adapter)
            assert len(rows) == 1
        first.ack_sync.assert_not_awaited()
        nc.jetstream.return_value.publish.assert_not_awaited()


async def test_bucket_startup_race_and_broker_error():
    from nats.js.api import StorageType
    from nats.js.errors import APIError, BucketNotFoundError
    kv = MemoryKV()
    js = SimpleNamespace(key_value=AsyncMock(side_effect=[BucketNotFoundError(), kv]),
                         create_key_value=AsyncMock(side_effect=APIError(code=400)))
    versions = await IndexVersions.open(js)
    assert versions.kv is kv
    config = js.create_key_value.call_args.args[0]
    assert config.storage == StorageType.FILE and config.replicas == 1 and config.history == 1
    js.key_value = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await IndexVersions.open(js)


async def test_cleanup_retries_late_recreation_and_does_not_delete_newer():
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    old = await write(versions, adapter, 'a', (1, 1), 'old')
    current = await write(versions, adapter, 'a', (2, 1), 'new')
    newer = await versions.claim('a', (3, 1), 30)
    async with VersionScope(versions, {'a': newer.generation}, writable=True):
        await adapter.ingest('a', ['staging'], [{}], ['doc'], [[0.1]])
    await versions.cleanup(adapter)
    assert set(rows) == {current.generation, newer.generation}
    rows[old.generation] = {'late': ('late old', {}, [])}
    await versions.cleanup(adapter)
    assert set(rows) == {current.generation, newer.generation}


async def test_handler_pins_all_read_arms_while_successor_activates():
    import httpx
    from core.adapters.jetstream import JetStreamEngine
    from core.events.response import Response
    from tests.core.test_jetstream_ownership import command, admitted

    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, _rows = chroma()
    logical = 'selected-knowledge'
    old = await write(versions, adapter, logical, (1, 1), 'pinned')
    engine = JetStreamEngine('nats://test', 'http://core.test', 5, 'expert')
    engine.connection = Mock(is_connected=True)
    engine.connection.jetstream.return_value.key_value = AsyncMock(return_value=kv)
    engine.connection.jetstream.return_value.publish = AsyncMock()
    async def handler(_event):
        assert (await adapter.query(logical, ['question'])).documents == [['pinned']]
        # Construct the successor in a separate context as another delivery does.
        async def replacement():
            await write(versions, adapter, logical, (2, 1), 'replacement')
        await asyncio.create_task(replacement())
        await versions.cleanup(adapter)
        assert (await adapter.get(logical)).documents == ['pinned']
        assert (await adapter.query_lexical(logical, ['pinned'])).documents == [['pinned']]
        with pytest.raises(ValueError):
            await adapter.query(old.generation, ['question'])
        return Response(result='Pinned answer')
    body = admitted('expert') | {'bodyOfKnowledgeID': 'selected'}
    message = command('expert')
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=body))) as client:
        await engine.deliver(client, message, handler)
    message.ack_sync.assert_awaited_once()
    completion = json.loads(engine.connection.jetstream.return_value.publish.call_args.args[1])
    assert completion['body'] == 'Pinned answer'
    assert 'vcv1-' not in json.dumps(completion)
    async with versions.read_scope([logical], 30):
        assert (await adapter.get(logical)).documents == ['replacement']


@pytest.mark.parametrize('engine,hierarchy', [('expert', False), ('expert', True), ('guidance', False)])
async def test_real_rag_plugins_read_only_active_logical_sources(engine, hierarchy):
    from plugins.expert.plugin import ExpertPlugin
    from plugins.guidance.plugin import GuidancePlugin
    from core.adapters.index_versions import GUIDANCE_GROUP, event_sources, generation_names
    from tests.conftest import MockLLMPort, make_input
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    event = make_input(engine=engine, bodyOfKnowledgeID='selected', message='When does launch happen?')
    sources = event_sources(event)
    group = await versions.claim(GUIDANCE_GROUP, (1, 1), 30) if engine == 'guidance' else None
    for i, logical in enumerate(sources):
        rows[logical] = {'secret': ('Legacy stale secret', {}, [])}
        claim = group or await versions.claim(logical, (i + 1, 1), 30)
        names = generation_names(sources, claim.generation) if group else {logical: claim.generation}
        async with VersionScope(versions, names, writable=True):
            await adapter.ingest(logical, [f'Current launch knowledge {i}'],
                                 [{'title': 'Schedule', 'embeddingType': 'overview', 'source': 'https://alkem.io',
                                   'subspaceId': 'branch'}], ['doc'], [[0.1]])
        if not group:
            await versions.activate(claim)
    if group:
        await versions.activate(group)
    llm = MockLLMPort(response='Launch answer')
    plugin = (ExpertPlugin(llm, adapter, hierarchical_retrieval_enabled=hierarchy) if engine == 'expert'
              else GuidancePlugin(llm, adapter))
    async with versions.read_scope(sources, 30):
        await plugin.handle(event)
    prompts = str(llm.calls)
    assert 'Current launch knowledge' in prompts
    assert 'Legacy stale secret' not in prompts
    assert 'vcv1-' not in prompts
    called = {c.args[0] for c in adapter._client.get_or_create_collection.call_args_list}
    assert called.isdisjoint(sources)
    if hierarchy:
        assert any('subspaceId' in str(kwargs.get('where')) for _, kwargs in adapter._query_calls)


@pytest.mark.parametrize('engine', ['generic', 'libra-flow'])
async def test_saved_workshop_graph_reads_active_generation(engine):
    from plugins.generic.plugin import GenericPlugin
    from plugins.libra_flow.plugin import LibraFlowPlugin
    from tests.conftest import make_input
    from tests.plugins.test_workshop_payload import PAYLOAD_PATH, ScriptedChatModel, _LLMAdapter

    versions = IndexVersions(MemoryKV())
    adapter, _rows = chroma()
    await write(versions, adapter, 'workshop-knowledge', (1, 1), 'Active facilitation technique')
    llm = ScriptedChatModel()
    ScriptedChatModel.responses = [json.dumps({
        'role': 'facilitator', 'duration': '2 hours', 'workshop_type': 'in-person',
        'purpose': 'team building', 'audience_size': 20, 'question': None, 'complete': True,
    }), json.dumps({'action': 'generate'}), 'Workshop design']
    plugin = (GenericPlugin if engine == 'generic' else LibraFlowPlugin)(_LLMAdapter(llm), knowledge_store=adapter)
    event = make_input(engine=engine, bodyOfKnowledgeID='workshop', promptGraph=json.loads(PAYLOAD_PATH.read_text()))
    async with versions.read_scope(['workshop-knowledge'], 30):
        result = await plugin.handle(event)
    assert result.result == 'Workshop design'
    prompt = str(ScriptedChatModel.calls[-1])
    assert 'Active facilitation technique' in prompt
    assert 'vcv1-' not in prompt


async def test_late_publication_cas_after_cleanup_or_successor(monkeypatch):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    claim = await versions.claim('source', (1, 1), 30)
    async with VersionScope(versions, {'source': claim.generation}, writable=True):
        await adapter.ingest('source', ['old'], [{}], ['doc'], [[0.1]])
    submitted, release = asyncio.Event(), asyncio.Event()
    real_update = kv.update
    async def delayed(key, value, last):
        if json.loads(value)['active'] == claim.generation:
            submitted.set()
            await release.wait()
        return await real_update(key, value, last)
    kv.update = delayed
    publish = asyncio.create_task(versions.activate(claim))
    await reached(submitted, publish)
    monkeypatch.setattr('core.adapters.index_versions.time.time', lambda: 10**12)
    await versions.cleanup(adapter)
    assert claim.generation not in rows
    successor = await write(versions, adapter, 'source', (1, 2), 'new')
    release.set()
    with pytest.raises(Superseded):
        await publish
    async with versions.read_scope(['source'], 30):
        assert (await adapter.get('source')).documents == ['new']
    assert successor.generation in rows


async def test_failed_cleanup_preserves_authority_and_legacy_reads(monkeypatch):
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    old = await write(versions, adapter, 'source', (1, 1), 'old')
    new = await write(versions, adapter, 'source', (2, 1), 'new')
    rows['source'] = {'legacy': ('AMQP content', {}, [])}
    versions.stores.add(adapter)
    monkeypatch.setattr('core.adapters.chromadb.BASE_DELAY', 0)
    real_delete = adapter._client.delete_collection.side_effect
    adapter._client.delete_collection.side_effect = RuntimeError('store unavailable')
    await versions.sweep()
    assert {old.generation, new.generation}.issubset(rows)
    async with versions.read_scope(['source'], 30):
        assert (await adapter.get('source')).documents == ['new']
    adapter._client.delete_collection.side_effect = real_delete
    await versions.sweep()
    assert old.generation not in rows and new.generation in rows
    assert (await adapter.get('source')).documents == ['AMQP content']


async def test_unreadable_record_keeps_its_source_without_stalling_the_page(caplog):
    from nats.errors import TimeoutError as NATSTimeout

    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    damaged = [await write(versions, adapter, 'damaged', order, 'kept') for order in [(1, 1), (2, 1)]]
    old = await write(versions, adapter, 'healthy', (1, 1), 'old')
    new = await write(versions, adapter, 'healthy', (2, 1), 'new')
    # A record in the previous registry format, which every reader refuses.
    entry = kv.entries[source_key('damaged')]
    record = json.loads(entry.value)
    record.pop('knowledge_revision')
    entry.value = json.dumps(record).encode()
    versions.stores.add(adapter)
    await versions.sweep()
    assert {claim.generation for claim in damaged}.issubset(rows)
    assert old.generation not in rows and new.generation in rows
    assert caplog.text.count('Index cleanup deferred') == 1
    # Only an unreadable record is skipped; a broker failure still retries the page.
    kv.get = AsyncMock(side_effect=NATSTimeout)
    with pytest.raises(NATSTimeout):
        await versions.cleanup(adapter)


async def test_real_pipeline_failed_and_empty_publication_never_exposes_partial_or_summary():
    from plugins.ingest_space.plugin import IngestSpacePlugin
    from tests.conftest import MockLLMPort
    from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for

    kv = MemoryKV()
    adapter, rows = chroma()
    embeddings = MockEmbeddingsPort()
    plugin = IngestSpacePlugin(MockLLMPort(), embeddings, adapter, chunk_threshold=1, ingest_batch_size=1)
    data, message = snapshot(), ingestion_command('space')
    worker = worker_for('space', message)
    worker.connection.jetstream.return_value.key_value = AsyncMock(return_value=kv)
    await deliver(worker, message, data, plugin.handle)
    versions = worker.index_versions
    logical = f'{data["bodyOfKnowledgeId"]}-knowledge'
    async with versions.read_scope([logical], 30, data['knowledgeRevision']):
        initial = await adapter.get(logical)
        assert 'body-of-knowledge-summary-0' in initial.ids
    original_embed = embeddings.embed
    calls = 0
    async def fail_second(texts):
        nonlocal calls
        calls += 1
        if calls > 2:
            raise RuntimeError('provider unavailable after a successful batch')
        return await original_embed(texts)
    embeddings.embed = fail_second
    data['documents'] = [dict(data['documents'][0], content='Partial content'),
                         dict(data['documents'][0], id='doc2', content='Failing content')]
    await deliver(worker, message, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']
    async with versions.read_scope([logical], 30, data['knowledgeRevision']):
        assert (await adapter.get(logical)).documents == initial.documents
    await versions.cleanup(adapter)
    assert len(rows) == 1
    embeddings.embed = original_embed
    data['documents'] = []
    await deliver(worker, message, data, plugin.handle)
    assert not json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']
    async with versions.read_scope([logical], 30, data['knowledgeRevision']):
        assert (await adapter.get(logical)).ids == []
    await versions.cleanup(adapter)
    assert len(rows) == 1


async def test_engine_activation_ack_loss_retains_generation_and_retries_safely():
    from nats.errors import TimeoutError as NATSTimeout
    from plugins.ingest_space.plugin import IngestSpacePlugin
    from tests.conftest import MockLLMPort
    from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for

    kv = MemoryKV()
    adapter, rows = chroma()
    plugin = IngestSpacePlugin(MockLLMPort(), MockEmbeddingsPort(), adapter, summarize_enabled=False)
    data, message = snapshot(), ingestion_command('space')
    worker = worker_for('space', message)
    worker.connection.jetstream.return_value.key_value = AsyncMock(return_value=kv)
    async def lose_activation_ack(_key, value):
        record = json.loads(value)
        if record['active'] and record['active'] == record['owner']:
            raise NATSTimeout
    kv.after_update = lose_activation_ack
    await deliver(worker, message, data, plugin.handle)
    message.ack_sync.assert_not_awaited()
    message.nak.assert_awaited_once_with(delay=2)
    worker.connection.jetstream.return_value.publish.assert_not_awaited()
    kv.after_update = None
    await worker.index_versions.cleanup(adapter)
    assert len(rows) == 1
    logical = f'{data["bodyOfKnowledgeId"]}-knowledge'
    async with worker.index_versions.read_scope([logical], 30, data['knowledgeRevision']):
        assert (await adapter.get(logical)).documents == ['The launch is Tuesday.']
    data['documents'][0]['content'] = 'Replacement after unconfirmed activation'
    await deliver(worker, message, data, plugin.handle)
    async with worker.index_versions.read_scope([logical], 30, data['knowledgeRevision']):
        assert (await adapter.get(logical)).documents == ['Replacement after unconfirmed activation']


async def test_superseded_failure_cannot_emit_a_completion_for_successor():
    from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for
    kv = MemoryKV()
    message = ingestion_command('space')
    worker = worker_for('space', message)
    worker.connection.jetstream.return_value.key_value = AsyncMock(return_value=kv)
    async def handler(event):
        await worker.index_versions.claim(f'{event.body_of_knowledge_id}-knowledge', (1, 3), 30)
        return SimpleNamespace(result='failure')
    await deliver(worker, message, snapshot(), handler)
    worker.connection.jetstream.return_value.publish.assert_not_awaited()
    message.ack_sync.assert_not_awaited()


async def test_crashed_reader_lease_expires_and_expired_scope_cannot_read_or_succeed(monkeypatch):
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    old = await write(versions, adapter, 'source', (1, 1), 'old')
    async with versions.read_scope(['source'], 30):
        await write(versions, adapter, 'source', (2, 1), 'new')
        await versions.cleanup(adapter)
        assert old.generation in rows
        monkeypatch.setattr('core.adapters.index_versions.time.time', lambda: 10**12)
        await versions.cleanup(adapter)
        assert old.generation not in rows
    with pytest.raises(TimeoutError):
        async with versions.read_scope(['source'], 0):
            await adapter.get('source')


async def test_pin_cas_racing_activation_retries_before_using_deleted_generation():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    old = await write(versions, adapter, 'source', (1, 1), 'old')
    entered, release = asyncio.Event(), asyncio.Event()
    real_update = kv.update
    async def hold_reader(key, value, last):
        record = json.loads(value)
        if record['readers'] and record['active'] == old.generation:
            entered.set()
            await release.wait()
        return await real_update(key, value, last)
    kv.update = hold_reader
    async def reader():
        async with versions.read_scope(['source'], 30):
            return (await adapter.get('source')).documents
    reading = asyncio.create_task(reader())
    await reached(entered, reading)
    new = await write(versions, adapter, 'source', (2, 1), 'new')
    await versions.cleanup(adapter)
    assert old.generation not in rows
    release.set()
    assert await reading == ['new']
    assert new.generation in rows


async def test_late_cleanup_delete_cannot_remove_a_current_or_newer_collection():
    import threading
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    old = await write(versions, adapter, 'source', (1, 1), 'old')
    pending = await versions.claim('source', (2, 1), 30)
    async with VersionScope(versions, {'source': pending.generation}, writable=True):
        await adapter.ingest('source', ['new'], [{}], ['doc'], [[0.1]])
    await versions.activate(pending)
    submitted, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    real_delete = adapter._client.delete_collection.side_effect
    def delete(name):
        if name == old.generation:
            loop.call_soon_threadsafe(submitted.set)
            if not release.wait(5):
                raise RuntimeError('test did not release cleanup')
        real_delete(name)
    adapter._client.delete_collection.side_effect = delete
    cleaning = asyncio.create_task(versions.cleanup(adapter))
    try:
        await asyncio.wait_for(submitted.wait(), 1)
        latest = await write(versions, adapter, 'source', (3, 1), 'latest')
    finally:
        release.set()
        await cleaning
    assert latest.generation in rows
    async with versions.read_scope(['source'], 30):
        assert (await adapter.get('source')).documents == ['latest']


async def test_missing_or_unavailable_registry_cannot_authorize_cleanup():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    old = await write(versions, adapter, 'source', (1, 1), 'old')
    kv.entries.clear()
    await versions.cleanup(adapter)
    assert old.generation in rows
    kv.get = AsyncMock(side_effect=RuntimeError('broker unavailable'))
    versions.stores.add(adapter)
    await versions.sweep()
    assert old.generation in rows


async def test_cleanup_pages_progress_after_deletions_and_page_fault(monkeypatch):
    from core.adapters import index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_PAGE_SIZE', 2)
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    generations = [await write(versions, adapter, 'source', (i, 1), str(i)) for i in range(1, 8)]
    names = [g.generation for g in generations]
    catalog = adapter._client.list_collections
    calls = []
    fail = False

    def page(*, limit, offset):
        calls.append((limit, offset))
        if fail:
            raise ValueError('catalog unavailable')
        return [SimpleNamespace(name=n) for n in list(rows)[offset:offset + limit]]

    catalog.side_effect = page
    await versions.cleanup(adapter)
    assert calls == [(2, 0)]
    assert set(rows) == set(names[2:])
    # Deleted entries shift the next page back to offset zero.
    fail = True
    with pytest.raises(ValueError, match='catalog unavailable'):
        await versions.cleanup(adapter)
    fail = False
    await versions.cleanup(adapter)
    await versions.cleanup(adapter)
    assert set(rows) == {names[-1]}
    assert calls == [(2, 0)] * 4


async def test_cleanup_pages_skip_protected_missing_newer_and_legacy(monkeypatch):
    from core.adapters import index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_PAGE_SIZE', 2)
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    reader = await write(versions, adapter, 'source', (1, 1), 'reader')
    async with versions.read_scope(['source'], 30):
        active = await write(versions, adapter, 'source', (2, 1), 'active')
        owner = await versions.claim('source', (3, 1), 30)
        rows[owner.generation] = {}
        missing = await write(versions, adapter, 'missing', (1, 1), 'missing')
        del kv.entries[missing.key]
        # A collection from beyond the restored registry order is not authority to delete.
        newer = owner.generation.replace('-3-1-', '-4-1-')
        rows[newer] = {}
        rows['legacy-knowledge'] = {}
        abandoned = []
        for i in range(1, 6):
            claim = await versions.claim('garbage', (i, 1), 30)
            rows[claim.generation] = {}
            await versions.abandon(claim)
            abandoned.append(claim.generation)
        protected = {reader.generation, active.generation, owner.generation,
                     missing.generation, newer, 'legacy-knowledge'}
        calls = []

        def page(*, limit, offset):
            calls.append((limit, offset))
            return [SimpleNamespace(name=n) for n in list(rows)[offset:offset + limit]]

        adapter._client.list_collections.side_effect = page
        for _ in range(7):
            await versions.cleanup(adapter)
            assert protected.issubset(rows)
        assert set(rows) == protected
        assert [offset for _, offset in calls] == [0, 2, 4, 6, 6, 6, 0]
        assert not set(abandoned).intersection(rows)


async def test_cleanup_repeated_full_page_is_bounded(monkeypatch):
    from core.adapters import index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_PAGE_SIZE', 2)
    versions = IndexVersions(MemoryKV())
    adapter, _rows = chroma()
    current = await write(versions, adapter, 'source', (1, 1), 'active')
    adapter._client.list_collections.return_value = [SimpleNamespace(name=current.generation)] * 2
    adapter._client.list_collections.side_effect = None
    await versions.cleanup(adapter)
    adapter._client.list_collections.assert_called_once_with(limit=2, offset=0)


async def test_cleanup_listing_cancellation_interrupts_admitted_read():
    import threading
    from core.adapters.chroma_http import _operation_cancelled

    versions = IndexVersions(MemoryKV())
    adapter, _rows = chroma()
    entered = asyncio.Event()
    release, settled = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    operations = []

    def page(**_kwargs):
        operations.append(_operation_cancelled.get())
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5)
            return []
        finally:
            settled.set()

    adapter._client.list_collections.side_effect = page
    task = asyncio.create_task(versions.cleanup(adapter))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, .3)
        assert operations[0] is not None, 'listing bypassed the adapter operation deadline'
        assert operations[0].is_set()
        adapter._client.delete_collection.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, 1)


async def test_cleanup_resumes_partial_page_after_delete_fault(monkeypatch):
    from core.adapters import index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_PAGE_SIZE', 2)
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    prefix = [await write(versions, adapter, f'protected-{i}', (1, 1), 'active') for i in range(2)]
    garbage = [await write(versions, adapter, 'source', (i, 1), str(i)) for i in range(1, 6)]
    real_delete = adapter._client.delete_collection.side_effect

    def fail_second(name):
        if name == garbage[1].generation:
            raise ValueError('delete unavailable')
        real_delete(name)

    adapter._client.delete_collection.side_effect = fail_second
    await versions.cleanup(adapter)
    with pytest.raises(ValueError, match='delete unavailable'):
        await versions.cleanup(adapter)
    assert garbage[0].generation not in rows
    assert garbage[1].generation in rows
    adapter._client.delete_collection.side_effect = real_delete
    await versions.cleanup(adapter)
    await versions.cleanup(adapter)
    assert set(rows) == {*(g.generation for g in prefix), garbage[-1].generation}
    assert [c.kwargs['offset'] for c in adapter._client.list_collections.call_args_list] == [0, 2, 2, 2]


async def test_cleanup_growth_between_pages_checks_fresh_registry(monkeypatch):
    from core.adapters import index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_PAGE_SIZE', 2)
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    reader = await write(versions, adapter, 'source', (1, 1), 'reader')
    async with versions.read_scope(['source'], 30):
        active = await write(versions, adapter, 'source', (2, 1), 'active')
        await versions.cleanup(adapter)
        # New entries appear before the cursor; old entries move to later pages.
        writer = await versions.claim('source', (3, 1), 30)
        contents = dict(rows)
        rows.clear()
        rows[writer.generation] = {}
        rows.update(contents)
        garbage = []
        for i in range(1, 5):
            claim = await versions.claim('garbage', (i, 1), 30)
            rows[claim.generation] = {}
            await versions.abandon(claim)
            garbage.append(claim.generation)
        for _ in range(6):
            calls = adapter._client.list_collections.call_count
            await versions.cleanup(adapter)
            assert adapter._client.list_collections.call_count == calls + 1
            assert {reader.generation, active.generation, writer.generation}.issubset(rows)
        assert not set(garbage).intersection(rows)


async def test_cleanup_stuck_listing_has_adapter_deadline_and_recovers(monkeypatch):
    import threading
    from core.adapters import chroma_http

    monkeypatch.setattr(chroma_http, '_OPERATION_TIMEOUT', .08)
    versions = IndexVersions(MemoryKV())
    adapter, _rows = chroma()
    release, settled = threading.Event(), threading.Event()

    def stuck(**_kwargs):
        try:
            assert release.wait(5)
            return []
        finally:
            settled.set()

    adapter._client.list_collections.side_effect = stuck
    try:
        with pytest.raises(chroma_http.OperationTimeout):
            await asyncio.wait_for(versions.cleanup(adapter), .3)
        adapter._client.list_collections.assert_called_once_with(limit=100, offset=0)
        assert not release.is_set()
    finally:
        release.set()
        assert await asyncio.to_thread(settled.wait, 1)
    adapter._client.list_collections.side_effect = None
    adapter._client.list_collections.return_value = []
    await versions.cleanup(adapter)
    assert adapter._client.list_collections.call_count == 2


async def test_cleanup_registry_contention_has_sweep_deadline(monkeypatch):
    from core.adapters import index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_INTERVAL', .05)
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    old = await write(versions, adapter, 'source', (1, 1), 'old')
    await write(versions, adapter, 'source', (2, 1), 'active')
    calls = 0

    async def contended(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(.001)
        raise KeyWrongLastSequenceError

    kv.update = contended
    task = asyncio.create_task(versions.cleanup(adapter))
    try:
        done, _ = await asyncio.wait({task}, timeout=.3)
        assert task in done, 'registry contention bypassed the sweep deadline'
        with pytest.raises(TimeoutError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls > 1
    assert old.generation in rows
    adapter._client.delete_collection.assert_not_called()


async def test_cleanup_uses_pinned_chroma_collection_page_api(monkeypatch):
    import httpx
    from chromadb.api.client import Client
    from chromadb.api.fastapi import FastAPI
    from chromadb.config import Settings, System
    from core.adapters import chroma_http, index_versions

    monkeypatch.setattr(index_versions, 'CLEANUP_PAGE_SIZE', 2)
    versions = IndexVersions(MemoryKV())
    adapter, _rows = chroma()
    current = await write(versions, adapter, 'source', (1, 1), 'active')
    requests, operations = [], []

    async def handle(_transport, request):
        requests.append(request)
        operations.append(chroma_http._operation_cancelled.get())
        return httpx.Response(200, json=[{
            'id': '00000000-0000-0000-0000-000000000001', 'name': current.generation,
            'tenant': 'default_tenant', 'database': 'default_database', 'configuration_json': {},
        }])

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    system = System(Settings(chroma_api_impl='chromadb.api.fastapi.FastAPI',
                             chroma_server_host='localhost', chroma_server_http_port=8765))
    server = system.instance(FastAPI)
    session = chroma_http._bound_session(server)
    client = Client.__new__(Client)
    client._server = server
    client.tenant, client.database = 'default_tenant', 'default_database'
    adapter._client = client
    try:
        await versions.cleanup(adapter)
        assert len(requests) == 1
        assert requests[0].url.path == '/api/v2/tenants/default_tenant/databases/default_database/collections'
        assert dict(requests[0].url.params) == {'limit': '2', 'offset': '0'}
        assert operations[0] is not None
    finally:
        session.close()
        system.stop()


async def test_cleanup_lost_delete_ack_is_idempotent_and_continues_page(monkeypatch):
    from chromadb.errors import NotFoundError
    monkeypatch.setattr('core.adapters.chromadb.BASE_DELAY', 0)
    versions = IndexVersions(MemoryKV())
    adapter, rows = chroma()
    first = await write(versions, adapter, 'source', (1, 1), 'first')
    second = await write(versions, adapter, 'source', (2, 1), 'second')
    current = await write(versions, adapter, 'source', (3, 1), 'current')
    lost_ack = True

    def delete(name):
        nonlocal lost_ack
        if name not in rows:
            raise NotFoundError(f'Collection [{name}] does not exist')
        del rows[name]
        if lost_ack:
            lost_ack = False
            raise TimeoutError('response lost after accepted delete')

    adapter._client.delete_collection.side_effect = delete
    await versions.cleanup(adapter)
    assert first.generation not in rows
    assert second.generation not in rows
    assert list(rows) == [current.generation]
    assert adapter._client.delete_collection.call_count == 3


@pytest.mark.parametrize('state', ['uninitialized', 'retired'])
async def test_linked_digest_without_publication_fails_before_handler(state):
    from uuid import uuid4
    from core.adapters.jetstream import JetStreamEngine
    from tests.core.test_jetstream_ownership import admitted, command
    import httpx

    versions = IndexVersions(MemoryKV())
    logical_id = str(uuid4())
    logical = f'{logical_id}-knowledge'
    if state == 'retired':
        claim = await versions.claim(logical, (1, 1), 30)
        await versions.activate(claim, 'a' * 64)
        await versions.retire(logical, claim.generation, 1)
    worker = JetStreamEngine('nats://test', 'http://core.test', 5, 'expert')
    worker.index_versions = versions
    worker.connection = Mock()
    publish = worker.connection.jetstream.return_value.publish = AsyncMock()
    message = command('expert')
    from core.events.response import Response
    handle = AsyncMock(return_value=Response(result='Answer'))
    data = {**admitted('expert'), 'bodyOfKnowledgeID': logical_id, 'knowledgeRevision': 'a' * 64}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=data))) as client:
        await worker.deliver(client, message, handle)
    handle.assert_not_awaited()
    assert json.loads(publish.call_args.args[1])['failed'] is True
    message.ack_sync.assert_awaited_once()
