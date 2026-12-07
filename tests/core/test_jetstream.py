import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

import main
from core.adapters.jetstream import COMPLETION_SUBJECT, JetStreamEngine
from core.config import BaseConfig, LLMProvider
from core.events.input import Input
from core.events.response import Response
from core.provider_factory import DEFAULT_MODELS


@pytest.mark.parametrize("field", ["invocation_id", "message_id", "room_id", "aggregate_id"])
async def test_non_string_uuid_terminates_delivery(field: str) -> None:
    room = str(uuid4())
    payload = {"invocation_id": str(uuid4()), "message_id": str(uuid4()), "room_id": room}
    envelope = {"v": 1, "kind": "ai.invoke.generic", "aggregate_id": room, "payload": payload}
    (envelope if field == "aggregate_id" else payload)[field] = 123
    command = SimpleNamespace(data=json.dumps(envelope).encode(), term=AsyncMock())
    client, handle = AsyncMock(), AsyncMock()

    await JetStreamEngine("nats://test", "http://core.test", 5).deliver(client, command, handle)

    command.term.assert_awaited_once_with()
    client.get.assert_not_awaited()
    handle.assert_not_awaited()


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


@pytest.mark.parametrize(("provider", "deployed_model", "external_model", "expected_model"), [
    (LLMProvider.mistral, "mistral-small-latest", None, DEFAULT_MODELS[LLMProvider.openai]),
    (LLMProvider.mistral, "mistral-small-latest", "gpt-4o-mini", "gpt-4o-mini"),
    (LLMProvider.openai, "gpt-4o-mini", None, "gpt-4o-mini"),
])
async def test_external_key_uses_model_for_selected_provider(
    monkeypatch, provider, deployed_model, external_model, expected_model,
) -> None:
    config = BaseConfig(
        plugin_type="generic", messaging_transport="jetstream", nats_url="nats://test",
        core_internal_url="http://core.test", llm_provider=provider,
        llm_model=deployed_model, llm_api_key="deployment-key",
    )
    model = Mock(invoke=Mock(return_value=SimpleNamespace(content="A reply")))
    construct_model = Mock(return_value=model)
    select_provider = Mock(return_value=construct_model)
    monkeypatch.setattr("core.provider_factory._get_model_class", select_provider)

    async def deliver_invocation(_transport, handle) -> None:
        event = Input.model_validate({
            "engine": "generic", "userID": str(uuid4()), "message": "Question",
            "externalConfig": {"apiKey": "external-key", "model": external_model},
        })
        assert (await handle(event)).result == "A reply"

    monkeypatch.setattr(JetStreamEngine, "start", deliver_invocation)
    monkeypatch.setattr(main.HealthServer, "start", AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda _signum, stop: stop())

    await main._run(config)

    assert select_provider.call_count == construct_model.call_count == 2
    select_provider.assert_called_with(LLMProvider.openai)
    assert construct_model.call_args.kwargs["model"] == expected_model
    assert construct_model.call_args.kwargs["api_key"] == "external-key"
