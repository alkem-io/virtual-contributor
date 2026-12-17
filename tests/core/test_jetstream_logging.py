"""Exercise the process sinks with synthetic content and no external services."""

import asyncio
import json
import logging
import sys
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

import main
from core.adapters.index_versions import IndexVersions
from core.adapters.jetstream import JetStreamEngine
from core.config import BaseConfig
from core.domain.pipeline.engine import IngestEngine
from core.failure_reason import FAILURE_REASONS
from core.logging import setup_logging
from core.ports.embeddings import EmbeddingsPort
from core.ports.knowledge_store import KnowledgeStorePort
from core.ports.llm import LLMPort
from tests.conftest import MockKnowledgeStorePort
from tests.core.test_index_versions import MemoryKV
from tests.core.test_ingestion_workers import ingestion_command, snapshot


MARKERS = (
    'synthetic-source-text', 'synthetic-provider-diagnostic', 'synthetic-history',
    'synthetic-title', 'synthetic-remote-detail', 'synthetic-endpoint',
    'synthetic-logger-name', 'SyntheticProviderException',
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


class SyntheticProviderException(Exception):
    pass


def nested_failure():
    nested = logging.getLogger('provider.synthetic-logger-name')
    nested.info('synthetic-history')
    nested.warning('nested source=%s title=%s', MARKERS[0], MARKERS[3])
    logging.LoggerAdapter(nested, {'correlation_id': {'private': MARKERS[4]}}).error(
        'remote: %s', MARKERS[4], stack_info=True,
    )
    try:
        raise ValueError(MARKERS[1])
    except ValueError as cause:
        raise SyntheticProviderException(MARKERS[0]) from cause


def output_events(capsys):
    captured = capsys.readouterr()
    assert captured.err == ''
    assert not any(marker in captured.out for marker in MARKERS)
    assert 'Traceback' not in captured.out
    assert 'exception' not in captured.out.lower()
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert events
    assert all(
        set(event) <= {'timestamp', 'level', 'event', 'plugin_type', 'correlation_id', 'reason'}
        for event in events
    )
    assert all(event.get('reason', 'internal') in FAILURE_REASONS for event in events)
    return events


def config_for(role):
    return BaseConfig(
        plugin_type=role, messaging_transport='jetstream', nats_url='nats://test',
        core_internal_url='http://core.test', llm_base_url='http://synthetic-endpoint',
        log_level='DEBUG',
    )


@pytest.mark.parametrize('failure', ['pipeline', 'query', 'startup'])
def test_real_main_contains_nested_and_chained_failures(monkeypatch, capsys, failure):
    config = config_for('generic' if failure == 'query' else 'ingest-space')
    monkeypatch.setattr(main, '_load_config', lambda: config)

    class Step:
        name = MARKERS[0]

        async def execute(self, context):
            nested_failure()

    async def run(_config):
        if failure == 'pipeline':
            result = await IngestEngine(steps=[Step()]).run([], MARKERS[4])
            assert not result.success and MARKERS[0] in result.errors[0]
        else:
            nested_failure()

    monkeypatch.setattr(main, '_run', run)
    if failure == 'startup':
        monkeypatch.setattr('core.tracing.configure_tracing', lambda _: nested_failure())
    if failure == 'pipeline':
        main.main()
    else:
        with pytest.raises(SystemExit) as stopped:
            main.main()
        assert stopped.value.code == 1
    events = output_events(capsys)
    categories = {event['event'] for event in events}
    assert {'diagnostic_warning', 'diagnostic_failure'} <= categories
    assert ('pipeline_step_failed' if failure == 'pipeline' else 'worker_failed') in categories


@pytest.mark.parametrize('role', ['generic', 'ingest-space'])
def test_real_bootstrap_delivery_failure_and_shutdown(monkeypatch, capsys, role):
    config = config_for(role)
    monkeypatch.setattr(main, '_load_config', lambda: config)

    class FailingProvider:
        async def invoke(self, messages, **kwargs):
            nested_failure()

        async def embed(self, texts):
            nested_failure()

    def adapters(_config, container, *_args):
        container.register(LLMPort, FailingProvider())
        container.register(EmbeddingsPort, FailingProvider())
        container.register(KnowledgeStorePort, MockKnowledgeStorePort())

    monkeypatch.setattr(main, '_create_adapters', adapters)
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(main.HealthServer, 'stop', AsyncMock())
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(main.asyncio, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(loop, 'add_signal_handler', lambda _signal, stop: stop())
    completions = []

    async def start(worker, handle):
        worker.connection = Mock(is_connected=True, close=AsyncMock())
        worker.connection.jetstream.return_value.publish = AsyncMock(
            side_effect=lambda _subject, body: completions.append(json.loads(body)),
        )
        worker.index_versions = IndexVersions(MemoryKV())
        if role == 'ingest-space':
            command = ingestion_command('space')
            data = snapshot('knowledge_base', documents=[{
                'id': 'doc', 'title': MARKERS[3], 'content': MARKERS[0],
                'source': MARKERS[4], 'type': 'post',
            }])
        else:
            invocation, message, room = (str(uuid4()) for _ in range(3))
            command = SimpleNamespace(
                data=json.dumps({'v': 1, 'kind': 'ai.invoke.generic', 'aggregate_id': room,
                                 'payload': {'invocation_id': invocation, 'message_id': message, 'room_id': room}}).encode(),
                ack_sync=AsyncMock(), nak=AsyncMock(), term=AsyncMock(),
            )
            data = {'engine': 'generic', 'userID': str(uuid4()), 'message': MARKERS[0],
                    'history': [{'role': 'human', 'content': MARKERS[2]}]}
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data))) as client:
            await worker.deliver(client, command, handle)
        command.ack_sync.assert_awaited_once()
        command.nak.assert_not_awaited()

    monkeypatch.setattr(JetStreamEngine, 'start', start)
    main.main()
    assert len(completions) == 1 and completions[0]['failed'] is True
    events = output_events(capsys)
    categories = {event['event'] for event in events}
    assert {'worker_starting', 'worker_ready', 'worker_stopping', 'worker_stopped'} <= categories
    failed = [event for event in events if event['event'] == 'invocation_failed']
    assert failed and failed[-1]['reason'] == (
        'knowledge_unavailable' if role == 'ingest-space' else 'internal'
    )


@pytest.mark.parametrize('role', [
    'generic', 'expert', 'guidance', 'openai-assistant',
    'ingest-space', 'ingest-website', 'synthetic-logger-name',
])
def test_allowlist_ignores_arguments_extra_and_preexisting_library_sink(capsys, role):
    nested = logging.getLogger('provider.synthetic-logger-name')
    nested.handlers = [logging.StreamHandler(sys.stderr)]
    nested.propagate = False
    setup_logging('DEBUG', role, messaging_transport='jetstream')

    class Unprintable:
        def __str__(self):
            raise AssertionError('record arguments must not be evaluated')

    correlation = str(uuid4())
    nested.warning(
        'plain synthetic-source-text',
        extra={'correlation_id': correlation, 'reason': MARKERS[0]},
    )
    nested.error('bad formatting %d %d', Unprintable())
    nested.error(Unprintable(), extra={'plugin_type': MARKERS[0], 'correlation_id': MARKERS[4]})
    nested.log(45, 'synthetic-provider-diagnostic')
    events = output_events(capsys)
    assert events[0]['correlation_id'] == correlation
    expected_role = None if role == 'synthetic-logger-name' else role
    assert all(event.get('plugin_type') == expected_role for event in events)
    assert all('correlation_id' not in event for event in events[1:])
    assert all('reason' not in event for event in events)
    assert [event['event'] for event in events] == ['diagnostic_warning', *['diagnostic_failure'] * 3]


@pytest.mark.parametrize('failing', ['write', 'flush'])
def test_failed_sink_does_not_report_the_raw_record(monkeypatch, capsys, failing):
    class Sink:
        def write(self, _text):
            if failing == 'write':
                raise OSError(MARKERS[4])

        def flush(self):
            if failing == 'flush':
                raise OSError(MARKERS[4])

    # The standard library prints the record only in this, its default, mode.
    monkeypatch.setattr(logging, 'raiseExceptions', True)
    monkeypatch.setattr(sys, 'stdout', Sink())
    setup_logging('INFO', 'generic', messaging_transport='jetstream')
    logging.getLogger('provider.synthetic-logger-name').warning(
        'nested source=%s title=%s', MARKERS[0], MARKERS[3],
    )
    captured = capsys.readouterr()
    assert captured.out == captured.err == ''


def test_rabbitmq_keeps_existing_formatter(capsys):
    setup_logging('INFO', 'generic', messaging_transport='rabbitmq')
    logging.getLogger('legacy').warning('legacy %s', 'detail', extra={'correlation_id': 'legacy-id'})
    event = json.loads(capsys.readouterr().out)
    assert event['message'] == 'legacy detail'
    assert event['logger'] == 'legacy'
    assert event['correlation_id'] == 'legacy-id'


@pytest.mark.parametrize('failure', ['query', 'pipeline', 'configuration'])
def test_process_output_has_no_uncaught_private_traceback(failure):
    script = """
from unittest.mock import patch
import main
from core.domain.pipeline.engine import IngestEngine
from tests.core.test_jetstream_logging import config_for, nested_failure

class Step:
    name = 'synthetic-source-text'
    async def execute(self, context):
        nested_failure()

async def run(config):
    if FAILURE == 'pipeline':
        result = await IngestEngine(steps=[Step()]).run([], 'synthetic-title')
        assert not result.success
    else:
        nested_failure()

with patch.object(main, '_run', run):
    if FAILURE == 'configuration':
        # Exercise full config validation after the transport-only probe.
        main.main()
    else:
        with patch.object(main, '_load_config', return_value=config_for('ingest-space')):
            main.main()
""".replace('FAILURE', repr(failure))
    process = subprocess.run(
        [sys.executable, '-c', script], capture_output=True, text=True, timeout=30,
        env={'MESSAGING_TRANSPORT': 'jetstream', 'PLUGIN_TYPE': 'ingest-space',
             'LLM_BASE_URL': 'http://synthetic-endpoint', 'NATS_URL': 'nats://test',
             'CORE_INTERNAL_URL': 'http://core.test',
             'PIPELINE_TIMEOUT': 'synthetic-provider-diagnostic' if failure == 'configuration' else '3600'},
    )
    assert process.returncode == (0 if failure == 'pipeline' else 1)
    assert process.stderr == ''
    assert not any(marker in process.stdout for marker in MARKERS)
    categories = {json.loads(line)['event'] for line in process.stdout.splitlines()}
    assert {'query': 'worker_failed', 'pipeline': 'pipeline_step_failed',
            'configuration': 'configuration_failed'}[failure] in categories
