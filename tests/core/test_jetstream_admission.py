"""Core admission must release a delivery even when HTTP keeps making progress."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from nats.aio.msg import Msg
from nats.errors import Error as NATSError

from core.adapters.jetstream import MAX_INGESTION_BYTES, JetStreamEngine
from core.events.response import Response
from tests.core.test_ingestion_workers import ingestion_command, snapshot
from tests.core.test_jetstream_ownership import admitted, command, running_worker, until


@pytest.mark.parametrize('plugin', ['ingest-space', 'generic'])
@pytest.mark.parametrize('phase', ['headers', 'body'])
async def test_core_deadline_retries_then_consumes_a_healthy_delivery(monkeypatch, plugin, phase, caplog):
    monkeypatch.setattr('core.adapters.jetstream.CORE_ADMISSION_SECONDS', 0.1, raising=False)
    entered, released, renewed, retried, completed = (asyncio.Event() for _ in range(5))
    renewal_tasks = set()
    chunks = 0
    responses = []
    read_calls = 0

    class ProgressingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal chunks
            entered.set()
            await renewed.wait()
            while not released.is_set():
                chunks += 1
                yield b' '
                next_chunk = asyncio.Event()
                asyncio.get_running_loop().call_soon(next_chunk.set)
                await next_chunk.wait()

        async def aclose(self):
            released.set()

    async def read(_request):
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            if phase == 'headers':
                entered.set()
                await released.wait()
            response = httpx.Response(200, stream=ProgressingBody())
        else:
            response = httpx.Response(200, json=admitted(plugin))
        responses.append(response)
        return response

    async def renew():
        renewal_tasks.add(asyncio.current_task())
        renewed.set()

    handler = AsyncMock(return_value=Response(result='success' if plugin == 'ingest-space' else 'answer'))
    async with running_worker(monkeypatch, handler, plugin, httpx.MockTransport(read), timeout=0.01) as (engine, nc, queue, _callbacks):
        claim = AsyncMock(wraps=engine.index_versions.claim)
        monkeypatch.setattr(engine.index_versions, 'claim', claim)
        first = admission_message(plugin, 1)
        first.in_progress.side_effect = renew
        first.nak.side_effect = lambda **_kwargs: retried.set()
        await queue.put([first])
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(retried.wait(), 1)
            first.nak.assert_awaited_once_with(delay=2)
            first.ack_sync.assert_not_awaited()
            first.term.assert_not_awaited()
            handler.assert_not_awaited()
            claim.assert_not_awaited()
            nc.jetstream.return_value.publish.assert_not_awaited()
            if phase == 'body':
                assert chunks > 1
                assert responses[0].is_closed
            assert 'VC worker input unavailable' in caplog.text
            assert 'http://core.test' not in caplog.text
            second = admission_message(plugin, 2, first.data)
            second.ack_sync.side_effect = completed.set
            await queue.put([second])
            await asyncio.wait_for(completed.wait(), 1)
            handler.assert_awaited_once()
            nc.jetstream.return_value.publish.assert_awaited_once()
            second.nak.assert_not_awaited()
            assert engine.is_connected()
        finally:
            released.set()
    assert renewal_tasks and all(task.done() for task in renewal_tasks)
    assert engine._delivery_task is engine._delivery_lost is None


@pytest.mark.parametrize('plugin', ['ingest-space', 'generic'])
@pytest.mark.parametrize('phase', ['headers', 'body'])
async def test_caller_cancellation_during_core_admission_is_not_a_retry(plugin, phase):
    entered, closed = asyncio.Event(), asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b' '

        async def aclose(self):
            closed.set()

    async def read(_request):
        if phase == 'headers':
            entered.set()
            await asyncio.Event().wait()
        return httpx.Response(200, stream=Body())

    engine = JetStreamEngine('nats://test', 'http://core.test', 5, plugin)
    engine.connection = Mock(is_connected=True)
    engine.connection.jetstream.return_value.publish = AsyncMock()
    message, handle = admission_message(plugin, 5), AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(read)) as client:
        delivery = asyncio.create_task(engine.deliver(client, message, handle))
        await asyncio.wait_for(entered.wait(), 1)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(delivery, 1)
    if phase == 'body':
        assert closed.is_set()
    for settle in (message.nak, message.ack_sync, message.term):
        settle.assert_not_awaited()
    handle.assert_not_awaited()
    engine.connection.jetstream.return_value.publish.assert_not_awaited()
    assert engine._delivery_task is engine._delivery_lost is None


async def test_full_size_snapshot_has_an_admission_budget_separate_from_the_handler(monkeypatch):
    snapshot = admitted('ingest-space')
    content = json.dumps(snapshot).encode()
    content += b' ' * (MAX_INGESTION_BYTES - len(content))
    entered, release = asyncio.Event(), asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await release.wait()
            for offset in range(0, len(content), 64 * 1024):
                yield content[offset:offset + 64 * 1024]

    loop = asyncio.get_running_loop()
    monotonic = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, 'time', lambda: monotonic() + elapsed)
    engine = JetStreamEngine('nats://test', 'http://core.test', 10, 'ingest-space')
    engine.connection = Mock(is_connected=True, flush=AsyncMock())
    engine.connection.jetstream.return_value.publish = AsyncMock()
    message = command('ingest-space')
    handle = AsyncMock(return_value=Response(result='success'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, stream=Body()),
    )) as client:
        delivery = asyncio.create_task(engine.deliver(client, message, handle))
        await asyncio.wait_for(entered.wait(), 5)
        # Move past the handler budget, inside the separate admission budget.
        # Let any wrongly shared deadline fire before releasing the payload.
        elapsed += engine.timeout * 2
        await asyncio.sleep(0)
        loop.call_soon(release.set)
        await asyncio.wait_for(delivery, 5)
    handle.assert_awaited_once()
    assert handle.call_args.args[0].body_of_knowledge_id == snapshot['bodyOfKnowledgeId']
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    completion = json.loads(engine.connection.jetstream.return_value.publish.call_args.args[1])
    assert completion['failed'] is False


def admission_message(plugin, attempt, data=None):
    if data is None:
        data = (ingestion_command(plugin.removeprefix('ingest-')) if plugin.startswith('ingest-') else command(plugin)).data
    envelope = json.loads(data)
    message = Msg(
        _client=Mock(), subject=f"alkemio.{envelope['kind']}.{envelope['aggregate_id']}", data=data,
        reply=f'$JS.ACK.ALKEMIO.vc-engine-{plugin}.{attempt}.42.{100 + attempt}.1700000000000000000.0',
    )
    for method in ('in_progress', 'ack_sync', 'nak', 'term'):
        setattr(message, method, AsyncMock())
    assert message.metadata.num_delivered == attempt
    return message


@pytest.mark.parametrize('plugin', ['generic', 'ingest-space', 'ingest-website'])
@pytest.mark.parametrize('failure', ['status', 'transport', 'headers', 'body'])
@pytest.mark.parametrize(('attempt', 'delay'), [(1, 2), (2, 4), (3, 8), (4, 16), (5, None), (9, None)])
async def test_failed_core_admission_uses_real_delivery_attempts(monkeypatch, caplog, plugin, failure, attempt, delay):
    monkeypatch.setattr('core.adapters.jetstream.CORE_ADMISSION_SECONDS', 0.01)
    secret = 'private-person@example.test customer document prompt api-key'
    closed = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield secret.encode()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    async def read(_request):
        if failure == 'headers':
            await asyncio.Event().wait()
        if failure == 'transport':
            raise httpx.ReadTimeout(secret)
        if failure == 'body':
            return httpx.Response(200, stream=Body())
        return httpx.Response(503, text=secret)

    engine = JetStreamEngine('nats://test', 'http://core.test', 5, plugin)
    engine.connection = Mock(is_connected=True)
    publish = engine.connection.jetstream.return_value.publish = AsyncMock()
    engine.index_versions = Mock()
    message, handle = admission_message(plugin, attempt), AsyncMock()
    payload = json.loads(message.data)['payload']
    async with httpx.AsyncClient(transport=httpx.MockTransport(read)) as client:
        await engine.deliver(client, message, handle)
    if failure == 'body':
        assert closed.is_set()
    handle.assert_not_awaited()
    assert not engine.index_versions.mock_calls
    message.term.assert_not_awaited()
    if attempt < 5:
        message.nak.assert_awaited_once_with(delay=delay)
        message.ack_sync.assert_not_awaited()
        publish.assert_not_awaited()
    else:
        source_key = 'agent_id' if engine.ingestion else 'message_id'
        subject = 'alkemio.ai.ingest.completion' if engine.ingestion else 'alkemio.ai.engine.completion'
        publish.assert_awaited_once_with(subject, json.dumps({
            'v': 1, 'invocation_id': payload['invocation_id'], source_key: payload[source_key], 'failed': True,
        }).encode())
        message.ack_sync.assert_awaited_once()
        message.nak.assert_not_awaited()
        assert 'VC worker input retries exhausted' in caplog.messages
    assert secret not in caplog.text
    assert 'private-person' not in caplog.text
    assert 'http://core.test' not in caplog.text
    assert all(value not in caplog.text for value in payload.values())


@pytest.mark.parametrize('plugin', ['generic', 'ingest-space', 'ingest-website'])
@pytest.mark.parametrize('end', ['confirmed', 'stale'])
async def test_unconfirmed_exhaustion_retries_until_published_or_stale(plugin, end):
    engine = JetStreamEngine('nats://test', 'http://core.test', 5, plugin)
    engine.connection = Mock(is_connected=True)
    publish = engine.connection.jetstream.return_value.publish = AsyncMock(side_effect=NATSError('unconfirmed'))
    first, handle = admission_message(plugin, 5), AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(503))) as client:
        await engine.deliver(client, first, handle)
    publish.assert_awaited_once()
    assert json.loads(publish.call_args.args[1])['failed'] is True
    first.nak.assert_awaited_once_with(delay=2)
    first.ack_sync.assert_not_awaited()
    first.term.assert_not_awaited()

    entered, confirmed = asyncio.Event(), asyncio.Event()
    second = admission_message(plugin, 6, first.data)

    async def confirm(*_args):
        entered.set()
        await confirmed.wait()

    publish.side_effect = confirm
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _r: httpx.Response(404 if end == 'stale' else 503),
    )) as client:
        delivery = asyncio.create_task(engine.deliver(client, second, handle))
        try:
            if end == 'confirmed':
                await asyncio.wait_for(entered.wait(), 1)
                second.ack_sync.assert_not_awaited()
                second.nak.assert_not_awaited()
        finally:
            confirmed.set()
            await asyncio.wait_for(delivery, 1)
    second.ack_sync.assert_awaited_once()
    second.nak.assert_not_awaited()
    second.term.assert_not_awaited()
    handle.assert_not_awaited()
    assert publish.await_count == (2 if end == 'confirmed' else 1)
    if end == 'confirmed':
        assert publish.call_args_list[0] == publish.call_args_list[1]


@pytest.mark.parametrize('plugin', ['generic', 'ingest-space', 'ingest-website'])
@pytest.mark.parametrize('phase', ['admission', 'publish'])
async def test_exhausted_admission_cannot_settle_after_losing_ownership(monkeypatch, plugin, phase):
    async def read(_request):
        if phase == 'admission':
            nc.is_connected = False
        return httpx.Response(503)

    async with running_worker(monkeypatch, AsyncMock(), plugin, httpx.MockTransport(read)) as (engine, nc, queue, _callbacks):
        message = admission_message(plugin, 5)

        async def publish(*_args):
            nc.is_connected = False

        nc.jetstream.return_value.publish.side_effect = publish
        await queue.put([message])
        await until(lambda: nc.jetstream.return_value.publish.await_count or not nc.is_connected)
        await until(lambda: not engine.delivering)
        assert nc.jetstream.return_value.publish.await_count == (1 if phase == 'publish' else 0)
        for settle in (message.ack_sync, message.nak, message.term):
            settle.assert_not_awaited()


@pytest.mark.parametrize('plugin', ['generic', 'ingest-space', 'ingest-website'])
async def test_healthy_fifth_admission_runs_with_renewals_after_four_failures(monkeypatch, plugin):
    entered, release = asyncio.Event(), asyncio.Event()
    data = admitted(plugin) if plugin == 'generic' else snapshot(plugin.removeprefix('ingest-'))
    status = 503

    async def handle(_event):
        entered.set()
        await release.wait()
        return Response(result='success' if plugin.startswith('ingest-') else 'answer')

    handler = AsyncMock(side_effect=handle)
    async with running_worker(monkeypatch, handler, plugin, httpx.MockTransport(
        lambda _r: httpx.Response(status, json=data),
    )) as (engine, nc, queue, _callbacks):
        original = admission_message(plugin, 1)
        for attempt, delay in enumerate([2, 4, 8, 16], start=1):
            message = admission_message(plugin, attempt, original.data)
            await queue.put([message])
            await until(lambda: message.nak.await_count == 1)
            message.nak.assert_awaited_once_with(delay=delay)
            message.ack_sync.assert_not_awaited()
            handler.assert_not_awaited()
            nc.jetstream.return_value.publish.assert_not_awaited()
        status = 200
        healthy = admission_message(plugin, 5, original.data)
        await queue.put([healthy])
        try:
            await asyncio.wait_for(entered.wait(), 1)
            # Admission retries must not cap a healthy handler's lease renewals.
            await until(lambda: healthy.in_progress.await_count >= 6)
            assert nc.flush.await_count >= 6
            healthy.ack_sync.assert_not_awaited()
            nc.jetstream.return_value.publish.assert_not_awaited()
        finally:
            release.set()
        await until(lambda: healthy.ack_sync.await_count == 1)
        if plugin == 'ingest-website':
            assert [call.args[0].base_url for call in handler.await_args_list] == [
                'https://alkem.io', 'https://welcome.alkem.io', 'https://www.alkemio.org',
            ]
        else:
            handler.assert_awaited_once()
        healthy.nak.assert_not_awaited()
        assert json.loads(nc.jetstream.return_value.publish.call_args.args[1])['failed'] is False
        assert engine.is_connected()
