"""One worker can safely move on after a slow input or an obsolete command."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from core.adapters.index_versions import IndexVersions
from core.events.response import Response
from tests.core.test_index_versions import MemoryKV
from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for
from tests.core.test_jetstream_ownership import command, running_worker, until


@pytest.mark.parametrize('newer_sequence,expect_ack', [(11, True), (10, False)])
async def test_obsolete_command_and_displaced_attempt_are_different(newer_sequence, expect_ack):
    message = ingestion_command('space')
    message.metadata.sequence.stream = 10
    worker = worker_for('space', message)
    worker.index_versions = versions = IndexVersions(MemoryKV())
    data = snapshot('knowledge_base')
    logical = data['bodyOfKnowledgeId'] + '-knowledge'
    owner = await versions.claim(logical, (newer_sequence, 3), 5)
    handler = AsyncMock()
    # deliver() simulates the second attempt, after a successor has claimed.
    await deliver(worker, message, data, handler)
    assert message.ack_sync.await_count == int(expect_ack)
    message.nak.assert_not_awaited()
    message.term.assert_not_awaited()
    handler.assert_not_awaited()
    publish = worker.connection.jetstream.return_value.publish
    if expect_ack:
        publish.assert_awaited_once()
        assert json.loads(publish.call_args.args[1])['failed'] is True
    else:
        publish.assert_not_awaited()
    await versions.activate(owner)
    async with versions.read_scope([logical], 5) as scope:
        assert scope.names == {logical: owner.generation}


async def test_core_client_closes_on_timeout_before_next_message(monkeypatch):
    # Closing just a response needn't stop the peer on a shared HTTP/2 session.
    closed = asyncio.Event()

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ReadTimeout('unavailable', request=request)

        async def aclose(self):
            closed.set()

    handler = AsyncMock(return_value=Response(result='unused'))
    async with running_worker(monkeypatch, handler, transport=Transport()) as (worker, _, queue, _):
        first = command('generic')
        await queue.put([first])
        await until(lambda: first.nak.await_count == 1 and not worker.delivering)
        assert closed.is_set()
        handler.assert_not_awaited()
