"""The process bootstrap wires each opted-in worker to its actual plugin."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

import main
from core.adapters.jetstream import JetStreamEngine
from core.adapters.openai_assistant import OpenAIAssistantAdapter
from core.events.ingestion import CoreSpaceIngestion, CoreWebsiteIngestion
from core.ports.embeddings import EmbeddingsPort
from core.ports.knowledge_store import KnowledgeStorePort
from core.ports.llm import LLMPort
from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort, MockLLMPort, make_input
from tests.core.test_ingestion_workers import snapshot


@pytest.mark.parametrize('engine', ['generic', 'expert', 'guidance', 'openai-assistant', 'ingest-space', 'ingest-website'])
async def test_bootstrap_invokes_real_plugin_without_external_services(monkeypatch, engine):
    monkeypatch.setenv('PLUGIN_TYPE', engine)
    monkeypatch.setenv('MESSAGING_TRANSPORT', 'jetstream')
    monkeypatch.setenv('NATS_URL', 'nats://test')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://core.test')
    monkeypatch.setenv('LLM_API_KEY', 'test')
    monkeypatch.setenv('PROCESS_PAGES_LIMIT', '73')
    # Even if legacy credentials are present, this transport must never use them.
    monkeypatch.setenv('API_ENDPOINT_PRIVATE_GRAPHQL', 'http://unused/graphql')
    monkeypatch.setenv('AUTH_ADMIN_EMAIL', 'unused@example.test')
    monkeypatch.setenv('AUTH_ADMIN_PASSWORD', 'unused')
    graphql = Mock()
    monkeypatch.setattr('plugins.ingest_space.graphql_client.GraphQLClient', graphql)
    llm, store = MockLLMPort(response='Answer'), MockKnowledgeStorePort()
    assistant = OpenAIAssistantAdapter()
    assistant.respond = AsyncMock(return_value='Answer')
    own_key_llm = Mock(side_effect=AssertionError('Assistant must own its provider setup'))
    if engine == 'openai-assistant':
        monkeypatch.setattr('core.provider_factory.create_llm_adapter', own_key_llm)
    crawler = AsyncMock(return_value=[])
    monkeypatch.setattr('plugins.ingest_website.plugin.crawl', crawler)
    def wire(config, container, *_args):
        container.register(LLMPort, llm)
        container.register(KnowledgeStorePort, store)
        container.register(EmbeddingsPort, MockEmbeddingsPort())
        container.register(OpenAIAssistantAdapter, assistant)

    monkeypatch.setattr(main, '_create_adapters', wire)
    results = []

    async def consume(worker, handle):
        assert worker.plugin_type == engine
        if engine == 'ingest-space':
            event = CoreSpaceIngestion.model_validate(snapshot(documents=[]))
        elif engine == 'ingest-website':
            event = CoreWebsiteIngestion.model_validate({
                k: v for k, v in snapshot('website', baseUrl='https://alkem.io').items() if k != 'baseUrls'
            })
        else:
            event = make_input(engine=engine, bodyOfKnowledgeID='workshop', message='Follow-up', history=[
                {'role': 'human', 'content': 'Question'}, {'role': 'assistant', 'content': 'Prior answer'},
            ], externalConfig={'model': 'gpt-4.1-mini' if engine == 'openai-assistant' else 'GPT_4O', **(
                {'apiKey': 'assistant-fixture-key'} if engine == 'openai-assistant' else {}
            )})
        results.append(await handle(event))

    monkeypatch.setattr(JetStreamEngine, 'start', consume)
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stop())
    await main._run(main._load_config())
    assert results[0].result == ('success' if engine.startswith('ingest-') else 'Answer')
    if engine == 'generic':
        assert llm.calls == [[
            {'role': 'human', 'content': 'Question'}, {'role': 'assistant', 'content': 'Prior answer'},
            {'role': 'human', 'content': 'Follow-up'},
        ]]
    if engine == 'openai-assistant':
        assistant.respond.assert_awaited_once()
        own_key_llm.assert_not_called()
    if engine == 'ingest-website':
        crawler.assert_awaited_once_with('https://alkem.io', page_limit=73, require_complete=True)
    graphql.assert_not_called()


@pytest.mark.parametrize('plugin_type', [
    'generic', 'expert', 'guidance', 'openai-assistant',
    'ingest-space', 'ingest-website', 'libra-flow',
])
async def test_explicit_rabbitmq_bootstrap_starts_legacy_plugins(monkeypatch, plugin_type):
    from core.adapters.rabbitmq import RabbitMQAdapter

    for name in ('NATS_URL', 'CORE_INTERNAL_URL'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('PLUGIN_TYPE', plugin_type)
    monkeypatch.setenv('MESSAGING_TRANSPORT', 'rabbitmq')
    monkeypatch.setenv('LLM_API_KEY', 'test')
    monkeypatch.setenv('RABBITMQ_QUEUE', f'legacy-{plugin_type}')
    consumed = []

    def wire(_config, container, *_args):
        container.register(LLMPort, MockLLMPort())
        container.register(KnowledgeStorePort, MockKnowledgeStorePort())
        container.register(EmbeddingsPort, MockEmbeddingsPort())
        container.register(OpenAIAssistantAdapter, OpenAIAssistantAdapter())

    monkeypatch.setattr(main, '_create_adapters', wire)
    monkeypatch.setattr(RabbitMQAdapter, 'connect', AsyncMock())
    async def consume(self, queue, _callback):
        consumed.append(queue)
    monkeypatch.setattr(RabbitMQAdapter, 'consume_with_message', consume)
    monkeypatch.setattr(RabbitMQAdapter, 'close', AsyncMock())
    monkeypatch.setattr(RabbitMQAdapter, 'is_connected', lambda self: True)
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(main.HealthServer, 'stop', AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stop())

    config = main._load_config()

    assert config.messaging_transport == 'rabbitmq'
    await main._run(config)
    assert consumed == [f'legacy-{plugin_type}']


async def test_generic_starts_and_answers_plain_query_when_configured_store_is_unreachable(monkeypatch):
    from core.adapters.chromadb import ChromaDBAdapter

    monkeypatch.setenv('PLUGIN_TYPE', 'generic')
    monkeypatch.setenv('MESSAGING_TRANSPORT', 'jetstream')
    monkeypatch.setenv('NATS_URL', 'nats://test')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://core.test')
    monkeypatch.setenv('LLM_API_KEY', 'test')
    monkeypatch.setenv('VECTOR_DB_HOST', 'chroma.test')
    monkeypatch.setenv('VECTOR_DB_PORT', '8765')
    monkeypatch.setenv('EMBEDDINGS_API_KEY', 'test')
    monkeypatch.setenv('EMBEDDINGS_ENDPOINT', 'http://embeddings.test')
    attempts = []

    def create_client(*_args):
        attempts.append(_args)
        raise ValueError('Could not connect to a Chroma server. Are you sure it is running?')

    monkeypatch.setattr(ChromaDBAdapter, '_create_client', create_client)
    llm = MockLLMPort(response='Plain answer')
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', lambda *_a, **_k: llm)
    monkeypatch.setattr(
        'core.adapters.openai_compatible_embeddings.OpenAICompatibleEmbeddingsAdapter',
        lambda **_kw: MockEmbeddingsPort(),
    )
    results = []

    async def consume(worker, handle):
        assert worker.plugin_type == 'generic'
        results.append(await handle(make_input(engine='generic', message='Hello', history=[
            {'role': 'human', 'content': 'Earlier question'},
            {'role': 'assistant', 'content': 'Earlier answer'},
        ])))

    monkeypatch.setattr(JetStreamEngine, 'start', consume)
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stop())
    await main._run(main._load_config())
    assert results[0].result == 'Plain answer'
    assert llm.calls == [[
        {'role': 'human', 'content': 'Earlier question'},
        {'role': 'assistant', 'content': 'Earlier answer'},
        {'role': 'human', 'content': 'Hello'},
    ]]
    assert len(attempts) == 1


async def test_bootstrap_readiness_tracks_chroma_even_with_tracing(monkeypatch):
    from core.adapters.chromadb import ChromaDBAdapter
    from core.tracing_knowledge_store import TracedKnowledgeStore

    monkeypatch.setenv('PLUGIN_TYPE', 'generic')
    monkeypatch.setenv('LLM_API_KEY', 'test')
    monkeypatch.setenv('MESSAGING_TRANSPORT', 'jetstream')
    monkeypatch.setenv('NATS_URL', 'nats://test')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://core.test')
    store = ChromaDBAdapter.__new__(ChromaDBAdapter)
    store._client = Mock(is_healthy=Mock(return_value=False))

    def wire(_config, container, *_args):
        container.register(LLMPort, MockLLMPort())
        container.register(KnowledgeStorePort, TracedKnowledgeStore(store))
        container.register(ChromaDBAdapter, store)

    monkeypatch.setattr(main, '_create_adapters', wire)
    monkeypatch.setattr(JetStreamEngine, 'start', AsyncMock())
    checks = {}
    monkeypatch.setattr(main.HealthServer, 'add_check', lambda _self, name, check: checks.update({name: check}))
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stop())
    await main._run(main._load_config())
    assert 'chroma' in checks
    assert not checks['chroma']()
    store._client.is_healthy.return_value = True
    assert checks['chroma']()


@pytest.mark.parametrize('custom_factory', [False, True])
@pytest.mark.parametrize('transport', ['rabbitmq', 'jetstream'])
def test_store_wiring_preserves_factory_and_embedding_api_with_tracing(monkeypatch, custom_factory, transport):
    from types import SimpleNamespace

    from core.adapters.chromadb import ChromaDBAdapter
    from core.config import BaseConfig
    from core.container import Container
    from core.tracing_knowledge_store import TracedKnowledgeStore

    embeddings = MockEmbeddingsPort()
    supplied = []

    def factory(*, host, port, credentials, embeddings, distance_fn):
        supplied.append((host, port, credentials, embeddings, distance_fn))
        return MockKnowledgeStorePort()

    targets = {
        'llm': lambda _config: MockLLMPort(),
        'embeddings': lambda **_kwargs: embeddings,
        'knowledge_store': factory if custom_factory else ChromaDBAdapter,
    }
    selectors = Mock()
    selectors.entry.side_effect = lambda name: SimpleNamespace(target=targets[name])
    monkeypatch.setattr('core.adapters.chromadb.create_http_client', lambda *_args: Mock())
    monkeypatch.setattr('core.adapters.chromadb.chromadb.HttpClient', lambda **_kwargs: Mock())
    monkeypatch.setattr('core.tracing.tracing_is_configured', lambda: True)
    config = BaseConfig(plugin_type='expert', messaging_transport=transport,
                        nats_url='nats://test', core_internal_url='http://core.test',
                        llm_api_key='test', vector_db_host='chroma.test', vector_db_port=8765,
                        vector_db_credentials='test-token', embeddings_api_key='test',
                        embeddings_endpoint='http://embeddings.test', tracing_enabled=True)
    container = Container()
    main._create_adapters(config, container, selectors=selectors)
    wrapped = container.resolve(KnowledgeStorePort)
    assert isinstance(wrapped, TracedKnowledgeStore)
    if custom_factory:
        assert supplied == [('chroma.test', 8765, 'test-token', embeddings, 'cosine')]
        assert isinstance(wrapped._delegate, MockKnowledgeStorePort)
    else:
        raw = container.resolve(ChromaDBAdapter)
        assert wrapped._delegate is raw
        assert raw._embeddings is embeddings


@pytest.mark.parametrize('delayed_cleanup', [False, True])
async def test_production_entrypoint_uses_versioned_storage_with_real_start(monkeypatch, delayed_cleanup):
    import httpx
    from nats.aio.msg import Msg
    from core.adapters.chromadb import ChromaDBAdapter
    from core.adapters.index_versions import GUIDANCE_GROUP, IndexVersions
    from tests.core.test_index_versions import MemoryKV, chroma
    from tests.core.test_ingestion_workers import ingestion_command

    import threading
    kv = MemoryKV()
    store, rows = chroma()
    release_cleanup = threading.Event()
    list_collections = store._client.list_collections.side_effect

    def delayed_list(**kwargs):
        if delayed_cleanup:
            assert release_cleanup.wait(2)
        return list_collections(**kwargs)

    store._client.list_collections.side_effect = delayed_list
    versions = IndexVersions(kv)
    abandoned = await versions.claim(GUIDANCE_GROUP, (1, 1), 30)
    rows[abandoned.generation + '-0'] = {}
    await versions.abandon(abandoned)
    data = snapshot()
    logical = f'{data["bodyOfKnowledgeId"]}-knowledge'
    rows[logical] = {'legacy': ('Old unversioned content', {}, [])}
    envelope = ingestion_command('space')
    message = Msg(_client=Mock(), subject='alkemio.ai.ingest.space.test',
                  reply='$JS.ACK.ALKEMIO.vc-engine-ingest-space.1.10.1.1700000000000000000.0',
                  data=envelope.data)
    acked = asyncio.Event()
    message.ack_sync = AsyncMock(side_effect=acked.set)
    message.in_progress = AsyncMock()
    queue = asyncio.Queue()
    await queue.put([message])
    async def fetch(*_args, **_kwargs):
        return await queue.get()
    connection = Mock(is_connected=True, close=AsyncMock(), flush=AsyncMock())
    js = connection.jetstream.return_value
    js.key_value = AsyncMock(return_value=kv)
    js.pull_subscribe = AsyncMock(return_value=Mock(fetch=AsyncMock(side_effect=fetch)))
    js.publish = AsyncMock()
    monkeypatch.setattr('core.adapters.jetstream.nats.connect', AsyncMock(return_value=connection))
    client_class = httpx.AsyncClient
    monkeypatch.setattr('core.adapters.jetstream.httpx.AsyncClient', lambda **_kwargs: client_class(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=data)),
    ))
    def wire(_config, container, *_args):
        container.register(LLMPort, MockLLMPort())
        container.register(EmbeddingsPort, MockEmbeddingsPort())
        container.register(KnowledgeStorePort, store)
        container.register(ChromaDBAdapter, store)
    monkeypatch.setattr(main, '_create_adapters', wire)
    monkeypatch.setenv('PLUGIN_TYPE', 'ingest-space')
    monkeypatch.setenv('MESSAGING_TRANSPORT', 'jetstream')
    monkeypatch.setenv('NATS_URL', 'nats://test')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://core.test')
    monkeypatch.setenv('LLM_API_KEY', 'test')
    monkeypatch.setenv('SUMMARIZE_ENABLED', 'false')
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    stops = []
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stops.append(stop))
    runner = asyncio.create_task(main._run(main._load_config()))
    try:
        await asyncio.wait_for(acked.wait(), 3)
        assert stops
        release_cleanup.set()
        from tests.core.test_jetstream_ownership import until
        await until(lambda: abandoned.generation + '-0' not in rows)
        stops[-1]()
        await asyncio.wait_for(runner, 3)
    finally:
        release_cleanup.set()
        if not runner.done():
            runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    assert json.loads(js.publish.call_args.args[1])['failed'] is False
    async with IndexVersions(kv).read_scope([logical], 30, data['knowledgeRevision']):
        assert (await store.get(logical)).documents == ['The launch is Tuesday.']
    assert abandoned.generation + '-0' not in rows
    assert rows[logical]['legacy'][0] == 'Old unversioned content'
    connection.close.assert_awaited_once()


@pytest.mark.parametrize('engine', ['generic', 'expert', 'guidance'])
async def test_own_key_requests_freeze_startup_settings_and_isolate_concurrent_scopes(monkeypatch, engine):
    from core.config import BaseConfig, LLMProvider
    from core.events.input import Input
    from core.events.response import Response

    monkeypatch.setenv('MESSAGING_TRANSPORT', 'jetstream')
    monkeypatch.setenv('NATS_URL', 'nats://test')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://core.test')
    prefix = engine.upper().replace('-', '_')
    monkeypatch.setenv(f'{prefix}_LLM_TEMPERATURE', '0.17')
    monkeypatch.setenv(f'{prefix}_LLM_MAX_TOKENS', '77')
    platform = MockLLMPort(response='Platform answer')
    both_entered = asyncio.Event()
    entered = []
    configs = []
    resolved = Mock(wraps=main._resolve_plugin_llm_config)
    monkeypatch.setattr(main, '_resolve_plugin_llm_config', resolved)

    class Plugin:
        name = engine
        event_type = Input
        startup = AsyncMock()
        shutdown = AsyncMock()

        def __init__(self, llm: LLMPort):
            self.llm = llm

        async def handle(self, event):
            return Response(result=await self.llm.invoke([{'role': 'human', 'content': event.message}]))

    def adapters(_config, container, *_args):
        container.register(LLMPort, platform)

    def own_llm(config):
        configs.append(config)
        llm = MockLLMPort()

        async def invoke(messages):
            entered.append((config.llm_api_key, messages[0]['content']))
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), 5)
            return config.llm_api_key

        llm.invoke = invoke
        return llm

    async def consume(_worker, handle):
        startup_resolutions = resolved.call_count
        monkeypatch.setenv(f'{prefix}_LLM_TEMPERATURE', '0.91')
        monkeypatch.setenv(f'{prefix}_LLM_MAX_TOKENS', '999')

        def no_settings_read(*_args, **_kwargs):
            raise AssertionError('Invocation must not reconstruct or dump startup settings')

        monkeypatch.setattr(BaseConfig, '__init__', no_settings_read)
        monkeypatch.setattr(BaseConfig, 'model_dump', no_settings_read)
        first, second, keyless = await asyncio.gather(
            handle(make_input(engine=engine, message='First user', externalConfig={'apiKey': 'first-fixture-key'})),
            handle(make_input(engine=engine, message='Second user', externalConfig={
                'apiKey': 'second-fixture-key', 'model': 'gpt-4.1-mini',
            })),
            handle(make_input(engine=engine, message='Platform user')),
        )
        assert [first.result, second.result, keyless.result] == [
            'first-fixture-key', 'second-fixture-key', 'Platform answer',
        ]
        assert resolved.call_count == startup_resolutions
        assert entered == [('first-fixture-key', 'First user'), ('second-fixture-key', 'Second user')]
        assert len(configs) == 2 and configs[0] is not configs[1]
        assert [(c.llm_api_key, c.llm_model) for c in configs] == [
            ('first-fixture-key', 'gpt-6-luna'), ('second-fixture-key', 'gpt-4.1-mini'),
        ]
        assert all(c.llm_provider == LLMProvider.openai and c.llm_base_url is None for c in configs)
        assert all(c.llm_temperature == .17 and c.llm_max_tokens == 77 for c in configs)
        assert platform.calls == [[{'role': 'human', 'content': 'Platform user'}]]

    monkeypatch.setattr(main.PluginRegistry, 'discover', lambda _self, _name: Plugin)
    monkeypatch.setattr(main, '_create_adapters', adapters)
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', own_llm)
    monkeypatch.setattr(JetStreamEngine, 'start', consume)
    monkeypatch.setattr(main.HealthServer, 'start', AsyncMock())
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stop())
    config = BaseConfig(plugin_type=engine, messaging_transport='jetstream',
                        nats_url='nats://test', core_internal_url='http://core.test',
                        llm_api_key='platform-fixture-key')
    await main._run(config)
    assert config.llm_api_key == 'platform-fixture-key'


@pytest.mark.parametrize('failure_at', ['none', 'plugin', 'transport', 'health'])
async def test_phoenix_closes_owned_chroma_after_plugin_and_intake(monkeypatch, failure_at):
    from core.adapters.chromadb import ChromaDBAdapter
    from core.config import BaseConfig
    from plugins.generic.plugin import GenericPlugin

    order = []
    store = ChromaDBAdapter.__new__(ChromaDBAdapter)
    store._client = Mock(close=Mock(side_effect=lambda: order.append('chroma')))

    def wire(_config, container, *_args):
        container.register(LLMPort, MockLLMPort())
        container.register(ChromaDBAdapter, store)

    async def stage(name):
        if failure_at == name:
            raise RuntimeError('startup failed')

    monkeypatch.setattr(main, '_create_adapters', wire)
    monkeypatch.setattr(GenericPlugin, 'startup', lambda _self: stage('plugin'))
    monkeypatch.setattr(GenericPlugin, 'shutdown', AsyncMock(side_effect=lambda: order.append('plugin')))
    monkeypatch.setattr(JetStreamEngine, 'start', lambda *_args: stage('transport'))
    monkeypatch.setattr(JetStreamEngine, 'close', AsyncMock(side_effect=lambda: order.append('transport')))
    monkeypatch.setattr(main.HealthServer, 'start', lambda *_args: stage('health'))
    monkeypatch.setattr(asyncio.get_running_loop(), 'add_signal_handler', lambda _signum, stop: stop())
    config = BaseConfig(plugin_type='generic', messaging_transport='jetstream', llm_api_key='test',
                        nats_url='nats://test', core_internal_url='http://core.test')
    if failure_at == 'none':
        await main._run(config)
    else:
        with pytest.raises(RuntimeError, match='startup failed'):
            await main._run(config)
    assert order[-1] == 'chroma'
    assert 'plugin' in order
    if failure_at != 'plugin':
        assert order.index('transport') < order.index('plugin')
    store._client.close.assert_called_once()


async def test_phoenix_constructor_yields_loop_and_closes_after_cancelled_startup(monkeypatch):
    import threading
    from core.adapters.chromadb import ChromaDBAdapter
    from core.config import BaseConfig
    from tests.core.test_jetstream_ownership import until

    # The waits are watchdogs. The constructor outlasts them, so cancellation
    # that waited for construction would time out instead of passing.
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    client = Mock()
    constructor_threads = []

    def construct(*_args):
        constructor_threads.append(threading.get_ident())
        entered.set()
        try:
            assert release.wait(30), 'constructor was never released'
            return client
        finally:
            returned.set()

    def wire(_config, container, *_args):
        store = ChromaDBAdapter('chroma.test')
        container.register(ChromaDBAdapter, store)
        container.register(LLMPort, MockLLMPort())

    monkeypatch.setattr(ChromaDBAdapter, '_create_client', construct)
    monkeypatch.setattr(main, '_create_adapters', wire)
    config = BaseConfig(plugin_type='generic', messaging_transport='jetstream', llm_api_key='test',
                        nats_url='nats://test', core_internal_url='http://core.test')
    runner = asyncio.create_task(main._run(config))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assert len(constructor_threads) == 1
        assert constructor_threads[0] != threading.get_ident()
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner, 10)
        assert not returned.is_set()
    finally:
        release.set()
        if not runner.done():
            runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    await until(lambda: client.close.called)
    client.close.assert_called_once()
