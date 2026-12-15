"""Phoenix query routes share admission and confirmed completion semantics."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from nats.errors import Error as NATSError

from core.adapters.jetstream import JetStreamEngine
from core.config import BaseConfig
from core.events.response import Response
from plugins.generic.plugin import GenericPlugin
from tests.conftest import MockLLMPort, make_input

QUERY_ENGINES = ['generic', 'expert', 'guidance', 'openai-assistant', 'libra-flow']


def command_for(engine):
    room, source, invocation = (str(uuid4()) for _ in range(3))
    return SimpleNamespace(
        data=json.dumps({'v': 1, 'kind': f'ai.invoke.{engine.replace("-assistant", "_assistant")}',
                         'aggregate_id': room, 'payload': {'invocation_id': invocation,
                         'room_id': room, 'message_id': source}}).encode(),
        ack_sync=AsyncMock(), nak=AsyncMock(), term=AsyncMock(), in_progress=AsyncMock(),
    )


@pytest.mark.parametrize('engine_name', QUERY_ENGINES)
async def test_each_query_route_preserves_history_thread_and_confirmation(engine_name):
    config = BaseConfig(plugin_type=engine_name, messaging_transport='jetstream',
                        nats_url='nats://test', core_internal_url='http://core', llm_api_key='test')
    worker = JetStreamEngine(config.nats_url, config.core_internal_url, 5, engine_name)
    worker.connection = Mock()
    message = command_for(engine_name)
    history = [{'role': 'human', 'content': 'Question'}, {'role': 'assistant', 'content': 'Answer'}]

    async def publish(subject, data):
        message.ack_sync.assert_not_awaited()
        completion = json.loads(data)
        assert subject == 'alkemio.ai.engine.completion'
        assert completion['external_ref'] == 'thread'
        assert completion['failed'] is False

    worker.connection.jetstream.return_value.publish = AsyncMock(side_effect=publish)
    handler = AsyncMock(return_value=Response(result='Follow-up', thread_id='thread'))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
        'engine': engine_name, 'userID': str(uuid4()), 'message': 'Next', 'history': history,
    }))) as client:
        await worker.deliver(client, message, handler)
    assert [h.model_dump() for h in handler.call_args.args[0].history] == history
    message.ack_sync.assert_awaited_once()


@pytest.mark.parametrize('engine_name', QUERY_ENGINES)
async def test_each_query_consumer_has_its_own_durable(monkeypatch, engine_name):
    connection = Mock(close=AsyncMock())
    consumer = Mock(fetch=AsyncMock(side_effect=asyncio.CancelledError))
    connection.jetstream.return_value.pull_subscribe = AsyncMock(return_value=consumer)
    monkeypatch.setattr('core.adapters.jetstream.nats.connect', AsyncMock(return_value=connection))
    worker = JetStreamEngine('nats://test', 'http://core', 5, engine_name)
    await worker.start(AsyncMock())
    options = connection.jetstream.return_value.pull_subscribe.call_args
    suffix = engine_name.replace('-assistant', '_assistant')
    assert options.args == (f'alkemio.ai.invoke.{suffix}.*',)
    assert options.kwargs['durable'] == f'vc-engine-{engine_name}'
    await worker.close()


@pytest.mark.parametrize('case', ['wrong-engine', 'too-much-history', 'ingest-operation'])
async def test_query_admission_must_match_worker(case):
    worker = JetStreamEngine('nats://test', 'http://core', 5)
    message, handler = command_for('generic'), AsyncMock()
    data = {'engine': 'generic', 'userID': 'user', 'message': 'Question'}
    if case == 'wrong-engine':
        data['engine'] = 'expert'
    elif case == 'ingest-operation':
        data['operation'] = 'ingest'
    else:
        data['history'] = [{'role': 'human', 'content': str(n)} for n in range(21)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data))) as client:
        await worker.deliver(client, message, handler)
    handler.assert_not_awaited()
    message.term.assert_awaited_once()


@pytest.mark.parametrize('engine_name', QUERY_ENGINES)
@pytest.mark.parametrize('failure', ['handler', 'empty', 'timeout', 'publish'])
async def test_failure_and_retry(failure, engine_name):
    worker = JetStreamEngine('nats://test', 'http://core', 0 if failure == 'timeout' else 5, engine_name)
    worker.connection = Mock()
    publisher = AsyncMock(side_effect=NATSError() if failure == 'publish' else None)
    worker.connection.jetstream.return_value.publish = publisher
    message = command_for(engine_name)
    handler = AsyncMock(return_value=Response(result='' if failure == 'empty' else 'ok', thread_id=None),
                        side_effect=RuntimeError() if failure == 'handler' else None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
        'engine': engine_name, 'userID': 'user', 'message': 'Question',
    }))) as client:
        await worker.deliver(client, message, handler)
    if failure == 'publish':
        message.ack_sync.assert_not_awaited()
        message.nak.assert_awaited_once_with(delay=2)
    else:
        assert json.loads(publisher.call_args.args[1])['failed'] is True
        message.ack_sync.assert_awaited_once()


async def test_generic_phoenix_followup_sends_the_full_local_conversation():
    llm = MockLLMPort(response='Answer')
    event = make_input(message='And then?', prompt=['Instructions'], history=[
        {'role': 'human', 'content': 'First question'},
        {'role': 'assistant', 'content': 'First answer'},
    ])
    await GenericPlugin(llm=llm, local_history=True).handle(event)
    assert llm.calls == [[
        {'role': 'system', 'content': 'Instructions'},
        {'role': 'human', 'content': 'First question'},
        {'role': 'assistant', 'content': 'First answer'},
        {'role': 'human', 'content': 'And then?'},
    ]]


async def test_generic_preserves_all_twenty_admitted_turns_without_character_truncation():
    history = [{'role': 'human' if n % 2 == 0 else 'assistant', 'content': f'{n}: ' + 'x' * 1000}
               for n in range(20)]
    llm = MockLLMPort(response='Answer')
    await GenericPlugin(llm=llm, local_history=True).handle(make_input(message='Latest', history=history))
    assert llm.calls == [history + [{'role': 'human', 'content': 'Latest'}]]
