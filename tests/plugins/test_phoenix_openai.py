"""Responses uses saved instructions and local turns without remote threads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.adapters.openai_assistant import OpenAIAssistantAdapter
from plugins.openai_assistant.plugin import OpenAIAssistantPlugin
from tests.conftest import make_input


@pytest.mark.parametrize(('model', 'expected_model'), [
    (None, 'gpt-6-luna'),
    ('gpt-5.4-mini', 'gpt-5.4-mini'),
    ('gpt-6.2-sol', 'gpt-6.2-sol'),
])
async def test_responses_instructions_model_history_and_client_cleanup(monkeypatch, model, expected_model):
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(return_value=SimpleNamespace(output_text='Saved persona answer'))
    adapter = OpenAIAssistantAdapter()
    create_client = Mock(return_value=client)
    monkeypatch.setattr('core.adapters.openai_assistant.AsyncOpenAI', create_client)
    plugin = OpenAIAssistantPlugin(openai_assistant=adapter, responses_api=True)
    response = await plugin.handle(make_input(
        engine='openai-assistant', prompt=['Saved instructions', 'Extra instructions'],
        externalConfig={'apiKey': 'own-key', 'model': model},
        externalMetadata={'threadId': 'obsolete-remote-thread'}, message='Follow-up',
        history=[{'role': 'human', 'content': 'Question'}, {'role': 'assistant', 'content': 'Answer'}],
    ))
    assert response.result == 'Saved persona answer'
    assert response.thread_id is None
    create_client.assert_called_once_with(api_key='own-key', timeout=300, max_retries=0)
    client.responses.create.assert_awaited_once_with(
        model=expected_model, instructions='Saved instructions\n\nExtra instructions',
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
    factory = Mock()
    monkeypatch.setattr("core.adapters.openai_assistant.AsyncOpenAI", factory)
    plugin = OpenAIAssistantPlugin(openai_assistant=adapter, responses_api=True)
    with pytest.raises(ValueError):
        await plugin.handle(make_input(externalConfig=config, prompt=['Persona']))
    factory.assert_not_called()


async def test_responses_closes_client_on_provider_error(monkeypatch):
    adapter = OpenAIAssistantAdapter()
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(side_effect=RuntimeError('provider failed'))
    monkeypatch.setattr('core.adapters.openai_assistant.AsyncOpenAI', Mock(return_value=client))
    plugin = OpenAIAssistantPlugin(openai_assistant=adapter, responses_api=True)
    with pytest.raises(RuntimeError):
        await plugin.handle(make_input(externalConfig={'apiKey': 'own-key'}))
    client.close.assert_awaited_once()


async def test_responses_uses_configured_provider_timeout_without_sdk_retries(monkeypatch):
    import main
    from core.config import BaseConfig
    from core.container import Container

    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(return_value=SimpleNamespace(output_text='Answer'))
    factory = Mock(return_value=client)
    monkeypatch.setattr('core.adapters.openai_assistant.AsyncOpenAI', factory)
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', lambda _config: Mock())
    container = Container()
    main._create_adapters(BaseConfig(plugin_type='openai-assistant', messaging_transport='jetstream',
                                    llm_api_key='platform', llm_timeout=7,
                                    nats_url='nats://test', core_internal_url='http://core.test'), container)
    adapter = container.resolve(OpenAIAssistantAdapter)
    assert await adapter.respond(make_input(externalConfig={'apiKey': 'own-key'})) == 'Answer'
    factory.assert_called_once_with(api_key='own-key', timeout=7, max_retries=0)
    client.close.assert_awaited_once()
