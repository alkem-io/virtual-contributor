"""Responses uses saved instructions and local turns without remote threads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.adapters.openai_assistant import OpenAIAssistantAdapter
from plugins.openai_assistant.plugin import OpenAIAssistantPlugin
from tests.conftest import make_input


@pytest.mark.parametrize('model', [None, 'gpt-5.4-mini', 'gpt-5.4'])
async def test_responses_instructions_model_history_and_client_cleanup(monkeypatch, model):
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(return_value=SimpleNamespace(output_text='Saved persona answer'))
    adapter = OpenAIAssistantAdapter()
    create_client = Mock(return_value=client)
    monkeypatch.setattr(adapter, 'create_client', create_client)
    plugin = OpenAIAssistantPlugin(openai_assistant=adapter, responses_api=True)
    response = await plugin.handle(make_input(
        engine='openai-assistant', prompt=['Saved instructions', 'Extra instructions'],
        externalConfig={'apiKey': 'own-key', 'model': model},
        externalMetadata={'threadId': 'obsolete-remote-thread'}, message='Follow-up',
        history=[{'role': 'human', 'content': 'Question'}, {'role': 'assistant', 'content': 'Answer'}],
    ))
    assert response.result == 'Saved persona answer'
    assert response.thread_id is None
    create_client.assert_called_once_with('own-key')
    client.responses.create.assert_awaited_once_with(
        model=model or 'gpt-5.4-mini', instructions='Saved instructions\n\nExtra instructions',
        input=[{'role': 'user', 'content': 'Question'}, {'role': 'assistant', 'content': 'Answer'},
               {'role': 'user', 'content': 'Follow-up'}], store=False,
    )
    client.close.assert_awaited_once()
    client.beta.threads.create.assert_not_called()


@pytest.mark.parametrize('config', [
    {'apiKey': 'own-key', 'assistantId': 'asst_retired'},
    {'apiKey': 'own-key', 'model': 'GPT_4O'},
    {'apiKey': 'own-key', 'model': 'gpt_4o'},
    {},
])
async def test_phoenix_rejects_unmigrated_or_unusable_configuration_without_provider_call(config, monkeypatch):
    adapter = OpenAIAssistantAdapter()
    monkeypatch.setattr(adapter, "create_client", Mock())
    plugin = OpenAIAssistantPlugin(openai_assistant=adapter, responses_api=True)
    with pytest.raises(ValueError):
        await plugin.handle(make_input(externalConfig=config, prompt=['Persona']))
    adapter.create_client.assert_not_called()


async def test_responses_closes_client_on_provider_error(monkeypatch):
    adapter = OpenAIAssistantAdapter()
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(side_effect=RuntimeError('provider failed'))
    monkeypatch.setattr(adapter, 'create_client', Mock(return_value=client))
    plugin = OpenAIAssistantPlugin(openai_assistant=adapter, responses_api=True)
    with pytest.raises(RuntimeError):
        await plugin.handle(make_input(externalConfig={'apiKey': 'own-key'}))
    client.close.assert_awaited_once()
