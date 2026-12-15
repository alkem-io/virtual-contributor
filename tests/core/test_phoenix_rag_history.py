"""Core-admitted RAG history survives worker construction and graph seeding."""

import asyncio
from unittest.mock import AsyncMock

import pytest

import main
from core.adapters.jetstream import JetStreamEngine
from core.config import BaseConfig
from core.ports.knowledge_store import KnowledgeStorePort
from core.ports.llm import LLMPort
from plugins.expert.plugin import ExpertPlugin
from plugins.guidance.plugin import GuidancePlugin
from tests.conftest import MockKnowledgeStorePort, MockLLMPort, make_input

FACT = 'The selected space is Borealis.'
HISTORY = [
    {'role': 'human', 'content': FACT},
    {'role': 'assistant', 'content': 'A long answer. ' * 1000},
]


@pytest.mark.parametrize('engine,graph', [('expert', False), ('guidance', False), ('expert', True)])
@pytest.mark.parametrize('own_key', [False, True])
async def test_phoenix_rag_receives_all_admitted_history(monkeypatch, engine, graph, own_key):
    llm, store = MockLLMPort(response='Who leads Borealis?'), MockKnowledgeStorePort()

    def adapters(config, container, *args):
        container.register(LLMPort, llm)
        container.register(KnowledgeStorePort, store)

    async def start(transport, handle):
        definition = {
            'nodes': [{'name': 'answer', 'type': 'echo', 'source': 'conversation'}],
            'edges': [{'from': 'START', 'to': 'answer'}, {'from': 'answer', 'to': 'END'}],
            'state': {'type': 'object', 'properties': {
                'conversation': {'type': 'string'}, 'result': {'type': 'string'},
            }},
        }
        event = make_input(
            engine=engine, message='Who leads that space?', history=HISTORY,
            promptGraph=definition if graph else None,
            externalConfig={'apiKey': 'local-fixture-key'} if own_key else {},
        )
        response = await handle(event)
        rewrite_prompt = llm.calls[0][0]['content']
        assert FACT in rewrite_prompt
        assert HISTORY[1]['content'] in rewrite_prompt
        assert rewrite_prompt.index(FACT) < rewrite_prompt.index(HISTORY[1]['content'])
        if graph:
            assert response.result == (
                f'human:\n{FACT}\nassistant:\n{HISTORY[1]["content"]}\nhuman:\n{event.message}'
            )
        else:
            assert all(call[1] == ['Who leads Borealis?'] for call in store.query_calls)

    monkeypatch.setenv('MESSAGING_TRANSPORT', 'jetstream')
    monkeypatch.setenv('NATS_URL', 'nats://test')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://core.test')
    monkeypatch.setattr(main, '_create_adapters', adapters)
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', lambda config: llm)
    monkeypatch.setattr(JetStreamEngine, 'start', start)
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda signum, stop: stop())
    await main._run(BaseConfig(
        plugin_type=engine, messaging_transport='jetstream',
        nats_url='nats://test', core_internal_url='http://core.test', llm_api_key='platform-fixture-key',
    ))


@pytest.mark.parametrize('plugin', [ExpertPlugin, GuidancePlugin])
async def test_legacy_rag_keeps_its_history_budget(plugin):
    llm = MockLLMPort(response='Who leads Borealis?')
    await plugin(llm=llm, knowledge_store=MockKnowledgeStorePort()).handle(
        make_input(message='Who leads that space?', history=HISTORY)
    )
    assert FACT not in llm.calls[0][0]['content']
    assert HISTORY[1]['content'] in llm.calls[0][0]['content']
