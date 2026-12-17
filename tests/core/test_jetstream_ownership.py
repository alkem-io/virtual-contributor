"""Delivery loss must stop admission and stale work before another write."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from nats.errors import Error as NATSError

from core.adapters.jetstream import JetStreamEngine
from core.events.response import Response


def command(plugin='generic'):
    source, room = str(uuid4()), str(uuid4())
    ingestion = plugin == 'ingest-space'
    return SimpleNamespace(
        data=json.dumps({
            'v': 1, 'kind': 'ai.ingest.space' if ingestion else f"ai.invoke.{plugin.replace('openai-assistant', 'openai_assistant')}",
            'aggregate_id': source if ingestion else room,
            'payload': {'invocation_id': str(uuid4()),
                        **({'agent_id': source} if ingestion else {'message_id': source, 'room_id': room})},
        }).encode(),
        in_progress=AsyncMock(), ack_sync=AsyncMock(), nak=AsyncMock(), term=AsyncMock(),
        metadata=SimpleNamespace(stream='ALKEMIO', sequence=SimpleNamespace(stream=1), num_delivered=1),
    )


def admitted(plugin):
    if plugin == 'ingest-space':
        return {'personaId': str(uuid4()), 'purpose': 'knowledge', 'type': 'space',
                'bodyOfKnowledgeId': str(uuid4()), 'documents': [], 'knowledgeRevision': 'a' * 64}
    return {'engine': plugin, 'userID': str(uuid4()), 'message': 'Question'}


@asynccontextmanager
async def running_worker(monkeypatch, handle, plugin='generic', transport=None, timeout=5):
    queue = asyncio.Queue()
    async def fetch(*_args, **_kwargs):
        return await queue.get()

    consumer = Mock(fetch=AsyncMock(side_effect=fetch))
    connection = Mock(is_connected=True, close=AsyncMock(), flush=AsyncMock())
    connection.jetstream.return_value.pull_subscribe = AsyncMock(return_value=consumer)
    connection.jetstream.return_value.publish = AsyncMock()
    callbacks = {}

    async def connect(*_args, **kwargs):
        callbacks.update(kwargs)
        return connection

    monkeypatch.setattr('core.adapters.jetstream.nats.connect', connect)
    monkeypatch.setattr('core.adapters.jetstream.DELIVERY_RENEW_SECONDS', 0.01, raising=False)
    monkeypatch.setattr('core.adapters.jetstream.DELIVERY_CONFIRM_SECONDS', 0.02, raising=False)
    if transport is not None:
        client_class = httpx.AsyncClient
        monkeypatch.setattr('core.adapters.jetstream.httpx.AsyncClient',
                            lambda **_kwargs: client_class(transport=transport))
    engine = JetStreamEngine('nats://test', 'http://core.test', timeout, plugin)
    await engine.start(handle)
    try:
        yield engine, connection, queue, callbacks
    finally:
        await engine.close()


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize('phase', ['input-query', 'input-query-body', 'input-stream', 'handler'])
@pytest.mark.parametrize('loss', ['disconnect', 'renewal-error', 'buffered-renewal'])
async def test_loss_cancels_admission_or_handler_without_settling(monkeypatch, phase, loss):
    plugin = 'ingest-space' if phase == 'input-stream' else 'generic'
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    mutated = Mock()

    async def pause():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            await pause()
            yield json.dumps(admitted(plugin)).encode()

    async def read(_request):
        if phase == 'input-query':
            await pause()
        if phase in {'input-stream', 'input-query-body'}:
            return httpx.Response(200, stream=Body())
        return httpx.Response(200, json=admitted(plugin))

    async def handle(_event):
        if phase == 'handler':
            await pause()
        mutated()
        return Response(result='answer')

    async with running_worker(monkeypatch, handle, plugin, httpx.MockTransport(read)) as (engine, nc, queue, callbacks):
        message = command(plugin)
        if loss == 'renewal-error':
            message.in_progress.side_effect = NATSError('renewal failed')
        if loss == 'buffered-renewal':
            async def buffered(**_kwargs):
                await asyncio.Event().wait()

            nc.flush.side_effect = buffered
        await queue.put([message])
        await asyncio.wait_for(entered.wait(), 1)
        try:
            if loss == 'disconnect':
                nc.is_connected = False
                assert 'disconnected_cb' in callbacks
                await callbacks['disconnected_cb']()
                nc.is_connected = True  # A reconnect must never restore the obsolete delivery.
            await asyncio.wait_for(cancelled.wait(), 0.3)
        finally:
            release.set()
        await until(lambda: not engine.delivering)
        mutated.assert_not_called()
        nc.jetstream.return_value.publish.assert_not_awaited()
        for settle in (message.ack_sync, message.nak, message.term):
            settle.assert_not_awaited()
        assert engine.is_connected()


async def test_confirmed_renewals_retry_and_worker_survive_disconnect(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def handle(_event):
        entered.set()
        await release.wait()
        return Response(result='answer', thread_id='thread')

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=admitted('generic')))
    async with running_worker(monkeypatch, handle, transport=transport) as (engine, nc, queue, callbacks):
        first = command()
        await queue.put([first])
        await asyncio.wait_for(entered.wait(), 1)
        await until(lambda: nc.flush.await_count >= 2)
        assert engine.delivering
        first.ack_sync.assert_not_awaited()
        nc.is_connected = False
        await callbacks['disconnected_cb']()
        await until(lambda: not engine.delivering)
        first.nak.assert_not_awaited()
        nc.is_connected = True
        release.set()
        second = command()
        second.data = first.data
        await queue.put([second])
        await until(lambda: second.ack_sync.await_count == 1)
        assert json.loads(nc.jetstream.return_value.publish.call_args.args[1]) == {
            'v': 1, **{k: v for k, v in json.loads(first.data)['payload'].items() if k != 'room_id'},
            'body': 'answer', 'external_ref': 'thread', 'failed': False,
        }
        first.ack_sync.assert_not_awaited()
        assert engine.is_connected()


@pytest.mark.parametrize('reason', ['close', 'timeout', 'disconnect'])
async def test_started_mutation_drains_and_loss_never_reports_completion(monkeypatch, reason):
    entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished = Mock()

    async def handle(_event):
        # Model the existing Chroma mutation contract: cancellation drains the
        # started operation, then propagates instead of starting another write.
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise
        finally:
            finished()
        return Response(result='answer')

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=admitted('generic')))
    async with running_worker(monkeypatch, handle, transport=transport, timeout=0.03 if reason == 'timeout' else 5) as (engine, nc, queue, callbacks):
        message = command()
        await queue.put([message])
        await asyncio.wait_for(entered.wait(), 1)
        closing = None
        if reason == 'disconnect':
            nc.is_connected = False
            await callbacks['disconnected_cb']()
        elif reason == 'close':
            closing = asyncio.create_task(engine.close())
            await asyncio.sleep(0)
        if reason != 'close':
            await asyncio.wait_for(cancelled.wait(), 1)
        assert engine.delivering
        finished.assert_not_called()
        nc.close.assert_not_awaited()
        release.set()
        if closing:
            await closing
        await until(lambda: not engine.delivering)
        finished.assert_called_once()
        if reason == 'disconnect':
            nc.jetstream.return_value.publish.assert_not_awaited()
            message.ack_sync.assert_not_awaited()
        else:
            completion = json.loads(nc.jetstream.return_value.publish.call_args.args[1])
            assert completion['failed'] is (reason == 'timeout')
            message.ack_sync.assert_awaited_once()


async def test_two_workers_redelivery_keeps_newer_snapshot_after_old_handler_resumes(monkeypatch):
    from plugins.ingest_space.plugin import IngestSpacePlugin
    from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort, MockLLMPort

    store = MockKnowledgeStorePort()
    plugin = IngestSpacePlugin(MockLLMPort(), MockEmbeddingsPort(), store, summarize_enabled=False)
    entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    snapshot = admitted('ingest-space')
    snapshot['documents'] = [{'id': 'doc', 'title': 'Schedule', 'content': 'Old X',
                              'source': 'alkemio://owned/doc', 'type': 'post'}]

    async def old_handler(event):
        assert event.documents[0].content == 'Old X'
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return await plugin.handle(event)

    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=snapshot))
    async with running_worker(monkeypatch, old_handler, 'ingest-space', transport) as (old, old_nc, old_queue, callbacks):
        first = command('ingest-space')
        await old_queue.put([first])
        await asyncio.wait_for(entered.wait(), 1)
        try:
            old_nc.is_connected = False
            await callbacks['disconnected_cb']()
            await asyncio.wait_for(cancelled.wait(), 1)
            snapshot['documents'][0]['content'] = 'New Y'
            async with running_worker(monkeypatch, plugin.handle, 'ingest-space') as (_new, new_nc, new_queue, _cb):
                redelivery = command('ingest-space')
                redelivery.data = first.data
                redelivery.metadata.num_delivered = 2
                await new_queue.put([redelivery])
                await until(lambda: redelivery.ack_sync.await_count == 1)
                assert json.loads(new_nc.jetstream.return_value.publish.call_args.args[1])['failed'] is False
        finally:
            release.set()
        await until(lambda: not old.delivering)
        collection = store.collections[f'{snapshot["bodyOfKnowledgeId"]}-knowledge']
        assert [item['document'] for item in collection] == ['New Y']
        old_nc.jetstream.return_value.publish.assert_not_awaited()
        first.ack_sync.assert_not_awaited()
        first.nak.assert_not_awaited()
        assert old._delivery_task is old._delivery_lost is None


@pytest.mark.parametrize('outcome', ['success', 'failure'])
async def test_disconnect_during_publish_cannot_settle_obsolete_delivery(monkeypatch, outcome):
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=admitted('generic')))
    async with running_worker(monkeypatch, AsyncMock(return_value=Response(result='answer')), transport=transport) as (engine, nc, queue, callbacks):
        async def publish(*_args):
            nc.is_connected = False
            await callbacks['disconnected_cb']()
            # A completed socket operation may return or raise while its task
            # is being cancelled. Neither result authorizes settling delivery.
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                pass
            if outcome == 'failure':
                raise NATSError('unconfirmed publication')

        nc.jetstream.return_value.publish.side_effect = publish
        message = command()
        await queue.put([message])
        await until(lambda: nc.jetstream.return_value.publish.await_count == 1 and not engine.delivering)
        message.ack_sync.assert_not_awaited()
        message.nak.assert_not_awaited()
        assert not engine.worker.done()


async def test_fast_delivery_does_not_wait_for_a_renewal_round_trip():
    engine = JetStreamEngine('nats://test', 'http://core.test', 5)
    engine.connection = Mock(is_connected=True, flush=AsyncMock())
    engine.connection.jetstream.return_value.publish = AsyncMock()
    message = command()
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=admitted('generic')))
    async with httpx.AsyncClient(transport=transport) as client:
        async with asyncio.timeout(1):
            await engine.deliver(client, message, AsyncMock(return_value=Response(result='answer')))
    message.in_progress.assert_not_awaited()
    engine.connection.flush.assert_not_awaited()
    message.ack_sync.assert_awaited_once()
    assert engine._delivery_task is engine._delivery_lost is None
