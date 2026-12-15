"""Libra Flow runs the public Core-supplied graph across local conversation turns."""

import json
from unittest.mock import AsyncMock

import pytest

from core.domain.prompt_graph import PromptGraphConfigError
from core.registry import PluginRegistry
from tests.conftest import MockKnowledgeStorePort, make_input
from tests.plugins.test_workshop_payload import (
    PAYLOAD_PATH, ScriptedChatModel, _LLMAdapter,
    _reset_scripted_model as _reset_scripted_model,
)


@pytest.mark.parametrize('design', ['Design: 1-2-4-All', 'Design: 1-2-4-All\n' + 'Detailed agenda.\n' * 1000], ids=['short', 'long'])
async def test_libra_flow_workshop_clarify_generate_and_refine_with_retrieval(design):
    plugin_class = PluginRegistry().discover('libra-flow')
    assert plugin_class.name == 'libra-flow'
    store = MockKnowledgeStorePort()
    marker = 'Use 1-2-4-All for inclusive participation.'
    store.collections['workshop-knowledge'] = [
        {'document': marker, 'metadata': {'embeddingType': 'chunk'}, 'id': '1'},
    ]
    llm = _LLMAdapter(ScriptedChatModel())
    plugin = plugin_class(llm=llm, knowledge_store=store, local_history=True)
    graph = json.loads(PAYLOAD_PATH.read_text())
    ScriptedChatModel.responses = [json.dumps({
        'role': None, 'duration': None, 'workshop_type': None, 'purpose': None,
        'audience_size': None, 'question': 'How long and how many people?', 'complete': False,
    })]
    first = await plugin.handle(make_input(engine='libra-flow', promptGraph=graph,
        bodyOfKnowledgeID='workshop', message='Help me design a workshop.'))
    assert first.result == 'How long and how many people?'
    assert not store.query_calls
    history = [
        {'role': 'human', 'content': 'Help me design a workshop.'},
        {'role': 'assistant', 'content': first.result},
    ]
    slots = {'role': 'facilitator', 'duration': '2 hours', 'workshop_type': 'online',
             'purpose': 'team building', 'audience_size': 20, 'question': '', 'complete': True}
    ScriptedChatModel.responses = [json.dumps(slots), json.dumps({'action': 'generate'}), design]
    second = await plugin.handle(make_input(engine='libra-flow', promptGraph=graph,
        bodyOfKnowledgeID='workshop', message='20 people online for 2 hours of team building.', history=history))
    assert second.result == design
    assert marker in ScriptedChatModel.calls[-1][0].content
    history.extend([
        {'role': 'human', 'content': '20 people online for 2 hours of team building.'},
        {'role': 'assistant', 'content': second.result},
    ])
    ScriptedChatModel.responses = [json.dumps(slots), json.dumps({'action': 'refine'}),
                                  json.dumps({'current': second.result}), 'Revised: shorter 1-2-4-All']
    third_start = len(ScriptedChatModel.calls)
    third = await plugin.handle(make_input(engine='libra-flow', promptGraph=graph,
        bodyOfKnowledgeID='workshop', message='Make it shorter.', history=history))
    conversation = '\n'.join(f"{turn['role']}:\n{turn['content']}" for turn in history)
    conversation += '\nhuman:\nMake it shorter.'
    assert conversation in ScriptedChatModel.calls[third_start][0].content
    assert third.result == 'Revised: shorter 1-2-4-All'
    assert marker in ScriptedChatModel.calls[-1][0].content
    assert 'Design: 1-2-4-All' in ScriptedChatModel.calls[-2][0].content
    assert [call[0] for call in store.query_calls] == ['workshop-knowledge', 'workshop-knowledge']


@pytest.mark.parametrize('graph', [None, {}])
async def test_libra_flow_needs_a_saved_graph(graph):
    plugin_class = PluginRegistry().discover('libra-flow')
    llm = AsyncMock()
    with pytest.raises(PromptGraphConfigError, match='promptGraph'):
        await plugin_class(llm=llm).handle(make_input(engine='libra-flow', promptGraph=graph))
    llm.invoke.assert_not_awaited()
