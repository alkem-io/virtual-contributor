import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from core.adapters.jetstream import COMPLETION_SUBJECT, JetStreamEngine
from core.events.response import Response


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 404, 503])
async def test_invocation_settles_after_completion_publish(status: int) -> None:
    invocation, source, room = (str(uuid4()) for _ in range(3))
    command = SimpleNamespace(
        data=json.dumps({
            "v": 1,
            "kind": "ai.invoke.generic",
            "aggregate_id": room,
            "payload": {"invocation_id": invocation, "message_id": source, "room_id": room},
        }).encode(),
        ack_sync=AsyncMock(),
        nak=AsyncMock(),
        term=AsyncMock(),
    )

    async def publish(subject: str, payload: bytes) -> None:
        command.ack_sync.assert_not_awaited()
        assert subject == COMPLETION_SUBJECT
        assert json.loads(payload) == {
            "v": 1, "invocation_id": invocation, "message_id": source,
            "body": "A reply", "external_ref": "thread", "failed": False,
        }

    publisher = AsyncMock(side_effect=publish)
    engine = JetStreamEngine("nats://test", "http://core.test", 5)
    engine.connection = Mock()
    engine.connection.jetstream.return_value.publish = publisher
    handler = AsyncMock(return_value=Response(result="A reply", thread_id="thread"))

    def input_for(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/internal/ai/invocations/{invocation}"
        assert request.url.params["message_id"] == source
        return httpx.Response(status, json={"engine": "generic", "userID": str(uuid4()), "message": "Question"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(input_for)) as client:
        await engine.deliver(client, command, handler)

    if status == 200:
        assert handler.call_args.args[0].message == "Question"
        publisher.assert_awaited_once()
    else:
        handler.assert_not_awaited()
        publisher.assert_not_awaited()
    if status == 503:
        command.nak.assert_awaited_once_with(delay=2)
        command.ack_sync.assert_not_awaited()
    else:
        command.ack_sync.assert_awaited_once()
        command.nak.assert_not_awaited()
