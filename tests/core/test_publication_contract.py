"""Private publication contracts reject stale knowledge before running handlers."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from core.adapters.index_versions import GUIDANCE_SOURCES, IndexVersions, source_key
from core.adapters.jetstream import JetStreamEngine
from core.events.ingestion import CoreSpaceIngestion
from core.events.input import Input
from core.events.response import Response
from plugins.guidance.plugin import GuidancePlugin
from plugins.ingest_space.plugin import IngestSpacePlugin
from plugins.ingest_website.plugin import IngestWebsitePlugin
from tests.conftest import MockEmbeddingsPort, MockLLMPort
from tests.core.test_index_versions import MemoryKV, chroma
from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for
from tests.core.test_jetstream_ownership import admitted, command, running_worker

URLS = ['https://alkem.io', 'https://welcome.alkem.io', 'https://www.alkemio.org']
REVISION = 'a' * 64
NEXT_REVISION = 'b' * 64


@pytest.mark.parametrize('bad', [None, '', 'A' * 64, 'a' * 63, 'a' * 65, 'g' * 64, 123, True])
def test_revision_wire_is_strict(bad):
    with pytest.raises(ValidationError):
        Input.model_validate(admitted('expert') | {'knowledgeRevision': bad})
    with pytest.raises(ValidationError):
        CoreSpaceIngestion.model_validate(snapshot() | {'knowledgeRevision': bad})


def test_revision_required_only_for_linked_snapshot():
    linked = snapshot() | {'knowledgeRevision': REVISION}
    assert CoreSpaceIngestion.model_validate(linked).knowledge_revision == REVISION
    linked.pop('knowledgeRevision')
    with pytest.raises(ValidationError):
        CoreSpaceIngestion.model_validate(linked)
    owned = snapshot('knowledge_base')
    CoreSpaceIngestion.model_validate(owned)
    with pytest.raises(ValidationError):
        CoreSpaceIngestion.model_validate(owned | {'knowledgeRevision': REVISION})
    event = Input.model_validate(admitted('expert') | {'knowledgeRevision': REVISION})
    assert REVISION not in repr(event)
    assert 'knowledge_revision' not in event.model_dump()
    assert 'knowledgeRevision' not in event.model_dump(by_alias=True)


async def query(versions, body, handler):
    worker = JetStreamEngine('nats://test', 'http://core.test', 5, body['engine'])
    worker.index_versions = versions
    from unittest.mock import Mock
    worker.connection = Mock(is_connected=True)
    worker.connection.jetstream.return_value.publish = AsyncMock()
    message = command(body['engine'])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=body))) as client:
        await worker.deliver(client, message, handler)
    message.ack_sync.assert_awaited_once()
    return json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])


async def test_linked_revision_publication_query_and_refresh(caplog):
    kv = MemoryKV()
    store, rows = chroma()
    llm, embeddings = MockLLMPort(), MockEmbeddingsPort()
    plugin = IngestSpacePlugin(llm, embeddings, store, summarize_enabled=False)
    data = snapshot() | {'knowledgeRevision': REVISION}
    logical = f'{data["bodyOfKnowledgeId"]}-knowledge'
    message = ingestion_command('space')
    worker = worker_for('space', message)
    worker.connection.jetstream.return_value.key_value = AsyncMock(return_value=kv)
    versions = IndexVersions(kv)
    body = admitted('expert') | {'bodyOfKnowledgeID': data['bodyOfKnowledgeId'], 'knowledgeRevision': REVISION}
    handler = AsyncMock(return_value=Response(result='answer'))
    # Linked first use fails before work; a source without a digest stays empty.
    rows[logical] = {'secret': ('legacy', {}, [])}
    async def empty(_event):
        assert (await store.get(logical)).documents == []
        return Response(result='empty')
    assert (await query(versions, body, handler))['failed']
    handler.assert_not_awaited()
    assert not (await query(versions, {k: v for k, v in body.items() if k != 'knowledgeRevision'}, empty))['failed']
    await deliver(worker, message, data, plugin.handle)
    state, _ = await versions._load(source_key(logical))
    assert state.knowledge_revision == REVISION
    initial = state.active
    assert not (await query(versions, body, handler))['failed']
    calls = len(llm.calls), len(embeddings.calls), len(store._query_calls)
    for digest in [NEXT_REVISION, None]:
        stale = dict(body)
        if digest is None:
            stale.pop('knowledgeRevision')
        else:
            stale['knowledgeRevision'] = digest
        handler.reset_mock()
        result = await query(versions, stale, handler)
        assert result['failed'] and 'body' not in result
        handler.assert_not_awaited()
    assert calls == (len(llm.calls), len(embeddings.calls), len(store._query_calls))
    # Failed refresh and outstanding staging must leave the active digest intact.
    data['knowledgeRevision'] = NEXT_REVISION
    await deliver(worker, message, data, AsyncMock(return_value=Response(result='failure')))
    staging = await versions.claim(logical, (2, 1), 30)
    assert (await versions._load(source_key(logical)))[0].active == initial
    assert not (await query(versions, body, handler))['failed']
    await versions.abandon(staging)
    message.metadata.sequence.stream = 3
    await deliver(worker, message, data, plugin.handle)
    assert (await query(versions, body, handler))['failed']
    assert not (await query(versions, body | {'knowledgeRevision': NEXT_REVISION}, handler))['failed']
    assert REVISION not in caplog.text and NEXT_REVISION not in caplog.text
    # A linked digest cannot be used against a generation published without one.
    owned = snapshot('knowledge_base')
    await deliver(worker, message, owned, plugin.handle)
    owned_body = admitted('expert') | {'bodyOfKnowledgeID': owned['bodyOfKnowledgeId']}
    assert not (await query(versions, owned_body, handler))['failed']
    assert (await query(versions, owned_body | {'knowledgeRevision': REVISION}, handler))['failed']
    assert not (await query(versions, admitted('generic'), handler))['failed']
    assert not (await query(versions, admitted('expert'), handler))['failed']


async def test_unprotected_registry_cannot_be_downgraded():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    claim = await versions.claim('source', (1, 1), 30)
    await versions.activate(claim)
    entry = kv.entries[source_key('source')]
    data = json.loads(entry.value)
    data.pop('knowledge_revision', None)
    entry.value = json.dumps(data).encode()
    with pytest.raises(ValueError):
        async with versions.read_scope(['source'], 30):
            pytest.fail('previous registry format must fail closed')


@pytest.mark.parametrize('urls', [URLS[:2], URLS[::-1], URLS + URLS[:1],
    [URLS[0], URLS[0], URLS[2]], [URLS[0] + '/', *URLS[1:]],
    ['https://other.example', *URLS[1:]], None, 'https://alkem.io'])
async def test_website_group_rejects_noncanonical_input_before_work(urls):
    data = snapshot('website')
    data.pop('baseUrl', None)
    data['baseUrls'] = urls
    message = ingestion_command('website')
    worker = worker_for('website', message)
    handler = AsyncMock()
    await deliver(worker, message, data, handler)
    handler.assert_not_awaited()
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']


async def test_guidance_group_is_atomic_distinct_and_reader_protected(monkeypatch):
    kv = MemoryKV()
    store, rows = chroma()
    llm = MockLLMPort(response='Guidance answer')
    plugin = IngestWebsitePlugin(llm, MockEmbeddingsPort(), store, summarize_enabled=False)
    message = ingestion_command('website')
    worker = worker_for('website', message)
    worker.connection.jetstream.return_value.key_value = AsyncMock(return_value=kv)
    data = snapshot('website')
    data.pop('baseUrl', None)
    data['baseUrls'] = URLS
    phase = 'old'
    calls = []
    async def crawl(url, **kwargs):
        assert kwargs['require_complete']
        calls.append(url)
        if phase == 'failed' and url == URLS[1]:
            raise RuntimeError('failed member')
        if phase == 'new' and url == URLS[2]:
            return []
        return [{'url': url, 'html': f'<body>{phase} content for {url}</body>'}]
    monkeypatch.setattr('plugins.ingest_website.plugin.crawl', crawl)
    for logical in GUIDANCE_SOURCES:
        rows[logical] = {'legacy': ('legacy secret', {}, [])}
    await deliver(worker, message, data, plugin.handle)
    assert not json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']
    assert calls == URLS
    versions = worker.index_versions
    assert len(kv.entries) == 1
    entry = next(iter(kv.entries.values()))
    old = json.loads(entry.value)['active']
    physical = {n for n in rows if n.startswith('vcv1-')}
    assert len(physical) == 3 and all(n.startswith(old) for n in physical)
    for index, name in enumerate(sorted(physical)):
        assert URLS[index] in str(rows[name])
    async def read_answer(event):
        return await GuidancePlugin(llm, store).handle(event)
    assert not (await query(versions, admitted('guidance'), read_answer))['failed']
    assert all(f'old content for {url}' in str(llm.calls[-1]) for url in URLS)
    phase = 'failed'
    await deliver(worker, message, data, plugin.handle)
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']
    assert json.loads(next(iter(kv.entries.values())).value)['active'] == old
    answered = len(llm.calls)
    assert not (await query(versions, admitted('guidance'), read_answer))['failed']
    assert len(llm.calls) > answered
    assert 'failed content' not in str(llm.calls[-1])
    assert all(f'old content for {url}' in str(llm.calls[-1]) for url in URLS)
    phase = 'new'
    calls.clear()
    async def overlapping(_event):
        pinned = json.loads(next(iter(kv.entries.values())).value)
        assert len(pinned['readers']) == 1
        await deliver(worker, message, data, plugin.handle)
        assert calls == URLS
        await versions.cleanup(store)
        assert physical.issubset(rows)
        for logical in GUIDANCE_SOURCES:
            assert 'old content' in str((await store.get(logical)).documents)
        return Response(result='old pinned answer')
    # A handler assertion that fails only fails the completion, so check it.
    assert not (await query(versions, admitted('guidance'), overlapping))['failed']
    await versions.cleanup(store)
    assert physical.isdisjoint(rows)
    assert not json.loads(next(iter(kv.entries.values())).value)['readers']
    async def current(_event):
        assert 'new content' in str((await store.get(GUIDANCE_SOURCES[0])).documents)
        assert 'new content' in str((await store.get(GUIDANCE_SOURCES[1])).documents)
        assert (await store.get(GUIDANCE_SOURCES[2])).documents == []
        return Response(result='new answer')
    assert not (await query(versions, admitted('guidance'), current))['failed']
    assert worker.connection.jetstream.return_value.publish.await_count == 3
    # Only the actual group's exact site suffixes authorize group cleanup.
    active = json.loads(next(iter(kv.entries.values())).value)['active']
    rows[old + '-3'] = {}
    rows[old + '-0-extra'] = {}
    from tests.core.test_index_versions import write
    ordinary = await write(versions, store, 'ordinary', (1, 1), 'ordinary')
    rows[ordinary.generation + '-0'] = {}
    await write(versions, store, 'ordinary', (2, 1), 'replacement')
    await versions.cleanup(store)
    assert ordinary.generation not in rows
    assert {old + '-3', old + '-0-extra', ordinary.generation + '-0'}.issubset(rows)
    assert any(n.startswith(active) for n in rows)


@pytest.mark.parametrize('plugin', ['generic', 'expert', 'guidance', 'ingest-website', 'ingest-space'])
async def test_only_ingest_space_schedules_periodic_cleanup(monkeypatch, plugin):
    sweep = AsyncMock()
    monkeypatch.setattr(IndexVersions, 'sweep', sweep)
    async with running_worker(monkeypatch, AsyncMock(), plugin) as (engine, _nc, _queue, _cb):
        await asyncio.sleep(0)
        assert (engine._cleanup_task is not None) == (plugin == 'ingest-space')
        assert sweep.await_count == int(plugin == 'ingest-space')


async def test_linked_reader_cas_rechecks_revision_after_concurrent_publication():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    store, rows = chroma()
    logical = 'selected-knowledge'
    old = await versions.claim(logical, (1, 1), 30)
    rows[old.generation] = {}
    await versions.activate(old, REVISION)
    submitted, release = asyncio.Event(), asyncio.Event()
    update = kv.update

    async def hold_reader(key, value, last):
        data = json.loads(value)
        if data['readers'] and data['active'] == old.generation:
            submitted.set()
            await release.wait()
        return await update(key, value, last)

    kv.update = hold_reader
    handler = AsyncMock(return_value=Response(result='stale answer'))
    body = admitted('expert') | {'bodyOfKnowledgeID': 'selected', 'knowledgeRevision': REVISION}
    reading = asyncio.create_task(query(versions, body, handler))
    try:
        await asyncio.wait_for(submitted.wait(), 1)
        new = await versions.claim(logical, (2, 1), 30)
        await versions.activate(new, NEXT_REVISION)
        await versions.cleanup(store)
        assert old.generation not in rows
    finally:
        release.set()
    assert (await reading)['failed']
    handler.assert_not_awaited()
    assert not (await versions._load(source_key(logical)))[0].readers


async def test_guidance_staging_expiry_and_shared_handler_budget(monkeypatch):
    from core.adapters.index_versions import GUIDANCE_GROUP

    kv = MemoryKV()
    versions = IndexVersions(kv)
    store, rows = chroma()
    message = ingestion_command('website')
    worker = worker_for('website', message)
    worker.index_versions = versions
    worker.timeout = 120
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, 'time', lambda: monotonic() + elapsed)
    data = snapshot('website')
    urls = []
    wait_for_third = asyncio.Event()
    second_entered, second_cancelled = asyncio.Event(), asyncio.Event()

    async def handle(event):
        nonlocal elapsed
        urls.append(event.base_url)
        logical = GUIDANCE_SOURCES[URLS.index(event.base_url)]
        await store.ingest(logical, ['staged'], [{}], ['doc'], [[0.1]])
        if len(urls) == 1:
            elapsed += worker.timeout * .6
        elif len(urls) == 2:
            second_entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                second_cancelled.set()
        else:
            wait_for_third.set()
        return Response(result='success')

    delivery = asyncio.create_task(deliver(worker, message, data, handle))
    try:
        await asyncio.wait_for(second_entered.wait(), worker.timeout * 2)
        # Cross the original group's deadline, but not a fresh per-site deadline.
        elapsed += worker.timeout * .6
        await asyncio.wait_for(delivery, 5)
    finally:
        delivery.cancel()
        await asyncio.gather(delivery, return_exceptions=True)
    assert second_cancelled.is_set()
    assert json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])['failed']
    assert urls == URLS[:2] and not wait_for_third.is_set()
    state, _ = await versions._load(source_key(GUIDANCE_GROUP))
    assert state.active is None and state.owner is None
    await versions.cleanup(store)
    assert not rows
    # A crashed group writer is retained until its lease expires, then reclaimed.
    claim = await versions.claim(GUIDANCE_GROUP, (2, 1), 30)
    for i in range(3):
        rows[f'{claim.generation}-{i}'] = {}
    newer = claim.generation.replace('-2-1-', '-3-1-') + '-0'
    rows[newer] = {}
    await versions.cleanup(store)
    assert len(rows) == 4
    monkeypatch.setattr('core.adapters.index_versions.time.time', lambda: 10**12)
    await versions.cleanup(store)
    assert set(rows) == {newer}
    assert (await versions._load(source_key(GUIDANCE_GROUP)))[0].owner is None
