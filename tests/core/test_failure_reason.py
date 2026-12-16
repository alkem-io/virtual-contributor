"""Failure reasons stay a closed, type-derived vocabulary on JetStream sinks."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import httpx
import openai
import pytest
from pydantic import ValidationError

from core.adapters.index_versions import IndexVersions, resolve_collection
from core.adapters.jetstream import JetStreamEngine
from core.adapters.openai_assistant import OpenAIAssistantAdapter
from core.config import BaseConfig
from core.events.response import Response
from core.failure_reason import (
    FAILURE_REASONS,
    ConfigurationError,
    CoreUnavailableError,
    IncompleteResponseError,
    KnowledgeUnavailableError,
    classify_failure_reason,
)
from core.logging import setup_logging
from core.ports.embeddings import (
    EmbeddingInputError,
    EmbeddingPermanentError,
    EmbeddingTransientError,
)
from core.provider_factory import phoenix_openai_model
from plugins.generic.plugin import GenericPlugin
from plugins.guidance.plugin import GuidancePlugin
from plugins.ingest_space.plugin import IngestSpacePlugin
from plugins.openai_assistant.plugin import OpenAIAssistantPlugin
from tests.conftest import (
    MockEmbeddingsPort,
    MockKnowledgeStorePort,
    MockLLMPort,
    make_input,
)
from tests.core.test_index_versions import MemoryKV
from tests.core.test_ingestion_workers import deliver, ingestion_command, snapshot, worker_for
from tests.core.test_jetstream_ownership import command

SOURCE_MARKER = 'synthetic-source-text-failure-reason'
PROVIDER_MARKER = 'synthetic-provider-diagnostic-failure-reason'
KEY_MARKER = 'sk-synthetic-key-failure-reason'
PROMPT_MARKER = 'synthetic-prompt-failure-reason'
HISTORY_MARKER = 'synthetic-history-failure-reason'
MARKERS = (
    SOURCE_MARKER, PROVIDER_MARKER, KEY_MARKER, PROMPT_MARKER, HISTORY_MARKER,
)


@pytest.fixture(autouse=True)
def restore_logging():
    loggers = [logging.getLogger(), *[
        value for value in logging.Logger.manager.loggerDict.values()
        if isinstance(value, logging.Logger)
    ]]
    states = [(log, log.handlers[:], log.filters[:], log.level, log.propagate) for log in loggers]
    yield
    for log, handlers, filters, level, propagate in states:
        log.handlers[:] = handlers
        log.filters[:] = filters
        log.setLevel(level)
        log.propagate = propagate
    asyncio.set_event_loop(None)


def _events(capsys):
    captured = capsys.readouterr()
    assert captured.err == ''
    for marker in MARKERS:
        assert marker not in captured.out
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert events
    assert all(
        set(event) <= {'timestamp', 'level', 'event', 'plugin_type', 'correlation_id', 'reason'}
        for event in events
    )
    assert all(event.get('reason', 'internal') in FAILURE_REASONS for event in events)
    return events


def _openai_error(cls, status):
    request = httpx.Request('POST', 'https://api.openai.test/v1/responses')
    response = httpx.Response(
        status, request=request, json={'error': {'message': PROVIDER_MARKER}},
    )
    return cls(PROVIDER_MARKER, response=response, body=None)


def test_classifier_provider_auth():
    assert classify_failure_reason(_openai_error(openai.AuthenticationError, 401)) == 'provider_auth'
    request = httpx.Request('POST', 'https://provider.test')
    forbidden = httpx.HTTPStatusError(
        PROVIDER_MARKER, request=request,
        response=httpx.Response(403, request=request, text=PROVIDER_MARKER),
    )
    assert classify_failure_reason(forbidden) == 'provider_auth'


def test_classifier_provider_rate_limit():
    assert classify_failure_reason(_openai_error(openai.RateLimitError, 429)) == 'provider_rate_limit'


@pytest.mark.parametrize('error', [
    _openai_error(openai.InternalServerError, 500),
    _openai_error(openai.BadRequestError, 400),
    httpx.HTTPStatusError(
        PROVIDER_MARKER,
        request=httpx.Request('POST', 'https://provider.test'),
        response=httpx.Response(502, request=httpx.Request('POST', 'https://provider.test')),
    ),
    openai.APIConnectionError(request=httpx.Request('POST', 'https://provider.test')),
    json.JSONDecodeError(PROVIDER_MARKER, '{', 0),
    IncompleteResponseError(PROVIDER_MARKER),
])
def test_classifier_provider_error(error):
    assert classify_failure_reason(error) == 'provider_error'


@pytest.mark.parametrize('error', [
    TimeoutError(PROVIDER_MARKER),
    asyncio.TimeoutError(PROVIDER_MARKER),
    httpx.ReadTimeout(PROVIDER_MARKER),
    openai.APITimeoutError(request=httpx.Request('POST', 'https://provider.test')),
])
def test_classifier_timeout(error):
    assert classify_failure_reason(error) == 'timeout'


async def test_classifier_configuration_missing_key():
    with pytest.raises(ConfigurationError) as caught:
        await OpenAIAssistantAdapter().respond(make_input())
    assert classify_failure_reason(caught.value) == 'configuration'


async def test_classifier_configuration_assistant_migration():
    with pytest.raises(ConfigurationError) as caught:
        await OpenAIAssistantAdapter().respond(make_input(
            externalConfig={'apiKey': KEY_MARKER, 'assistantId': 'asst_retired'},
        ))
    assert classify_failure_reason(caught.value) == 'configuration'


def test_classifier_configuration_rejected_model():
    with pytest.raises(ConfigurationError) as caught:
        phoenix_openai_model('GPT_4O')
    assert classify_failure_reason(caught.value) == 'configuration'


def test_classifier_configuration_missing_required_setting():
    with pytest.raises(ValidationError) as caught:
        BaseConfig(plugin_type='generic', messaging_transport='jetstream', llm_api_key='key')
    assert classify_failure_reason(caught.value) == 'configuration'


@pytest.mark.parametrize('error', [
    EmbeddingInputError(PROVIDER_MARKER),
    EmbeddingPermanentError(PROVIDER_MARKER),
    EmbeddingTransientError(PROVIDER_MARKER),
])
def test_classifier_knowledge_unavailable_embedding_failure(error):
    assert classify_failure_reason(error) == 'knowledge_unavailable'


async def test_classifier_knowledge_unavailable_stale_and_missing_index():
    versions = IndexVersions(MemoryKV())
    claim = await versions.claim('source', (1, 1), 30)
    await versions.activate(claim, 'a' * 64)
    with pytest.raises(ValueError) as stale:
        async with versions.read_scope(['source'], 30, 'b' * 64):
            pytest.fail('stale linked revision must fail')
    assert classify_failure_reason(stale.value) == 'knowledge_unavailable'
    with pytest.raises(ValueError) as missing:
        async with versions.read_scope(['unpublished'], 30, 'a' * 64):
            pytest.fail('missing publication must fail')
    assert classify_failure_reason(missing.value) == 'knowledge_unavailable'
    async with versions.read_scope([], 30):
        with pytest.raises(KnowledgeUnavailableError) as outside:
            resolve_collection(object(), 'outside')
    assert classify_failure_reason(outside.value) == 'knowledge_unavailable'


def test_classifier_core_unavailable():
    assert classify_failure_reason(CoreUnavailableError()) == 'core_unavailable'


@pytest.mark.parametrize('error', [RuntimeError(PROVIDER_MARKER), ValueError('other')])
def test_classifier_internal(error):
    assert classify_failure_reason(error) == 'internal'


async def _deliver_query(role, data, handler, monkeypatch=None):
    engine = JetStreamEngine('nats://test', 'http://core.test', 5, role)
    engine.connection = Mock(is_connected=True, flush=AsyncMock())
    engine.connection.jetstream.return_value.publish = AsyncMock()
    engine.index_versions = IndexVersions(MemoryKV())
    message = command(role)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=data),
    )) as client:
        await engine.deliver(client, message, handler)
    message.ack_sync.assert_awaited_once()
    message.nak.assert_not_awaited()
    payload = json.loads(engine.connection.jetstream.return_value.publish.call_args.args[1])
    assert payload['failed'] is True
    return engine


async def test_generic_worker_logs_provider_rate_limit_reason(capsys):
    setup_logging('INFO', 'generic', messaging_transport='jetstream')

    class RateLimitedLLM:
        async def invoke(self, messages, **kwargs):
            raise _openai_error(openai.RateLimitError, 429)

        async def stream(self, messages):
            raise _openai_error(openai.RateLimitError, 429)

    await _deliver_query(
        'generic',
        {
            'engine': 'generic', 'userID': 'synthetic-user',
            'message': SOURCE_MARKER,
            'externalConfig': {'apiKey': KEY_MARKER},
        },
        GenericPlugin(llm=RateLimitedLLM()).handle,
    )
    events = _events(capsys)
    failed = [event for event in events if event['event'] == 'invocation_failed']
    assert failed and all(event['reason'] == 'provider_rate_limit' for event in failed)


async def test_openai_assistant_worker_logs_provider_auth_reason(monkeypatch, capsys):
    setup_logging('INFO', 'openai-assistant', messaging_transport='jetstream')
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(
        side_effect=_openai_error(openai.AuthenticationError, 401),
    )
    monkeypatch.setattr(
        'core.adapters.openai_assistant.AsyncOpenAI', Mock(return_value=client),
    )
    plugin = OpenAIAssistantPlugin(
        openai_assistant=OpenAIAssistantAdapter(), responses_api=True,
    )
    await _deliver_query(
        'openai-assistant',
        {
            'engine': 'openai-assistant', 'userID': 'synthetic-user',
            'message': SOURCE_MARKER, 'prompt': [PROMPT_MARKER],
            'history': [{'role': 'human', 'content': HISTORY_MARKER}],
            'externalConfig': {'apiKey': KEY_MARKER},
        },
        plugin.handle,
    )
    events = _events(capsys)
    failed = [event for event in events if event['event'] == 'invocation_failed']
    assert failed and all(event['reason'] == 'provider_auth' for event in failed)


class _FailingRetrievalStore:
    async def query(self, *args, **kwargs):
        raise RuntimeError(PROVIDER_MARKER)


async def test_guidance_worker_logs_knowledge_unavailable_reason(capsys):
    setup_logging('INFO', 'guidance', messaging_transport='jetstream')
    plugin = GuidancePlugin(
        MockLLMPort(), _FailingRetrievalStore(), local_history=True,
    )
    await _deliver_query(
        'guidance',
        {'engine': 'guidance', 'userID': 'synthetic-user', 'message': SOURCE_MARKER},
        plugin.handle,
    )
    events = _events(capsys)
    failed = [event for event in events if event['event'] == 'invocation_failed']
    assert failed and all(event['reason'] == 'knowledge_unavailable' for event in failed)


async def test_ingestion_worker_logs_knowledge_unavailable_reason(capsys):
    setup_logging('INFO', 'ingest-space', messaging_transport='jetstream')
    embeddings = MockEmbeddingsPort()
    embeddings.embed = AsyncMock(side_effect=RuntimeError(PROVIDER_MARKER))
    plugin = IngestSpacePlugin(
        MockLLMPort(), embeddings, MockKnowledgeStorePort(), summarize_enabled=False,
    )
    command_for_worker = ingestion_command('space')
    worker = worker_for('space', command_for_worker)
    worker.index_versions = IndexVersions(MemoryKV())
    data = snapshot('knowledge_base', documents=[{
        'id': 'doc-1', 'title': 'Synthetic title', 'content': SOURCE_MARKER,
        'source': 'alkemio://synthetic/source', 'type': 'post',
    }])
    await deliver(worker, command_for_worker, data, plugin.handle)
    completion = json.loads(worker.connection.jetstream.return_value.publish.call_args.args[1])
    assert completion['failed'] is True
    events = _events(capsys)
    failed = [event for event in events if event['event'] == 'invocation_failed']
    assert failed and all(event['reason'] == 'knowledge_unavailable' for event in failed)


@pytest.mark.parametrize('attempt,expected', [
    (1, 'input_retry'),
    (5, 'input_retries_exhausted'),
])
async def test_core_admission_failure_logs_core_unavailable_reason(attempt, expected, capsys):
    setup_logging('INFO', 'generic', messaging_transport='jetstream')
    engine = JetStreamEngine('nats://test', 'http://core.test', 5, 'generic')
    engine.connection = Mock(is_connected=True)
    engine.connection.jetstream.return_value.publish = AsyncMock()
    message = command('generic')
    message.metadata.num_delivered = attempt
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(503, text=PROVIDER_MARKER),
    )) as client:
        await engine.deliver(client, message, AsyncMock(return_value=Response(result='unused')))
    events = _events(capsys)
    observed = [event for event in events if event['event'] == expected]
    assert observed and all(event['reason'] == 'core_unavailable' for event in observed)
    if attempt == 1:
        message.nak.assert_awaited_once_with(delay=2)
        message.ack_sync.assert_not_awaited()
    else:
        message.ack_sync.assert_awaited_once()
        message.nak.assert_not_awaited()
