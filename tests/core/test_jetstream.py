import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from nats.aio.msg import Msg

import main
from core.adapters.jetstream import COMPLETION_SUBJECT, JetStreamEngine
from core.config import BaseConfig, LLMProvider
from core.events.input import Input
from core.events.response import Response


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
        metadata=Msg(_client=Mock(), reply='$JS.ACK.ALKEMIO.vc-engine-generic.1.42.100.1700000000000000000.0').metadata,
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


@pytest.mark.parametrize(
    ("provider", "base_url", "api_key", "external_model", "expected"),
    [
        (LLMProvider.mistral, "https://mistral.test", None, "another-model",
         (LLMProvider.mistral, "deployment-key", "https://mistral.test", "deployment-model")),
        (LLMProvider.openai, "https://compatible.test", None, "another-model",
         (LLMProvider.openai, "deployment-key", "https://compatible.test", "deployment-model")),
        (LLMProvider.mistral, None, "external-key", None,
         (LLMProvider.openai, "external-key", None, "gpt-5.4-mini")),
        (LLMProvider.mistral, "https://mistral.test", "external-key", "gpt-4o-mini",
         (LLMProvider.openai, "external-key", None, "gpt-4o-mini")),
        (LLMProvider.mistral, None, "external-key", "ft:gpt-4o-mini:Org:Workshop_V2:AbC123",
         (LLMProvider.openai, "external-key", None, "ft:gpt-4o-mini:Org:Workshop_V2:AbC123")),
        (LLMProvider.mistral, None, "external-key", "gpt_4o_mini", None),
        (LLMProvider.mistral, None, "external-key", "GPT-4O", None),
        (LLMProvider.openai, "https://compatible.test", "external-key", None,
         (LLMProvider.openai, "external-key", None, "gpt-5.4-mini")),
        (LLMProvider.openai, None, "external-key", None,
         (LLMProvider.openai, "external-key", None, "gpt-5.4-mini")),
    ],
)
async def test_external_overrides_keep_the_provider_route_consistent(
    monkeypatch, provider, base_url, api_key, external_model, expected,
) -> None:
    config = BaseConfig(
        plugin_type="generic", messaging_transport="jetstream", nats_url="nats://test",
        core_internal_url="http://core.test", llm_provider=provider,
        llm_model="deployment-model", llm_api_key="deployment-key", llm_base_url=base_url,
    )
    model = Mock(invoke=Mock(return_value=SimpleNamespace(content="A reply")), async_client=None)
    construct_model = Mock(return_value=model)
    select_provider = Mock(return_value=construct_model)
    monkeypatch.setattr("core.provider_factory._get_model_class", select_provider)

    async def deliver_invocation(_transport, handle) -> None:
        event = Input.model_validate({
            "engine": "generic", "userID": str(uuid4()), "message": "Question",
            "externalConfig": {"apiKey": api_key, "model": external_model},
        })
        if expected is None:
            with pytest.raises(ValueError, match="provider API identifier"):
                await handle(event)
        else:
            assert (await handle(event)).result == "A reply"

    monkeypatch.setattr(JetStreamEngine, "start", deliver_invocation)
    monkeypatch.setattr(main.HealthServer, "start", AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda _signum, stop: stop())

    await main._run(config)

    assert select_provider.call_count == construct_model.call_count == (2 if api_key and expected else 1)
    if expected is None:
        return
    options = construct_model.call_args.kwargs
    assert (select_provider.call_args.args[0], options["api_key"], options.get("base_url"), options["model"]) == expected


@pytest.mark.parametrize("state", ["idle", "active", "expired"])
async def test_shutdown_stops_pulling_and_drains_the_active_delivery(monkeypatch, state) -> None:
    entered, finish = asyncio.Event(), asyncio.Event()
    completed = Mock()

    async def fetch(*_args, **_kwargs):
        if state == "idle":
            entered.set()
            await finish.wait()
        return [Mock()]

    async def deliver(*_args) -> None:
        entered.set()
        await finish.wait()
        completed()

    consumer = Mock(fetch=AsyncMock(side_effect=fetch))
    connection = Mock(close=AsyncMock())
    connection.jetstream.return_value.pull_subscribe = AsyncMock(return_value=consumer)
    monkeypatch.setattr("core.adapters.jetstream.nats.connect", AsyncMock(return_value=connection))
    if state == "expired":
        monkeypatch.setattr("core.adapters.jetstream.SHUTDOWN_GRACE_SECONDS", 0)
    engine = JetStreamEngine("nats://test", "http://core.test", 5)
    monkeypatch.setattr(engine, "deliver", deliver)

    await engine.start(AsyncMock())
    await asyncio.wait_for(entered.wait(), timeout=1)
    closing = asyncio.create_task(engine.close())
    if state == "active":
        await asyncio.sleep(0)
        connection.close.assert_not_awaited()
        finish.set()
    await asyncio.wait_for(closing, timeout=1)

    consumer.fetch.assert_awaited_once_with(1, timeout=1)
    connection.close.assert_awaited_once_with()
    if state == "active":
        completed.assert_called_once_with()
    else:
        completed.assert_not_called()
