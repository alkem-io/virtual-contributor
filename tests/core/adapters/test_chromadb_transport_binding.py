"""The application transport chooses the built-in Chroma execution policy."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

import main
from core.adapters import chroma_http
from core.adapters.chromadb import ChromaDBAdapter
from core.config import BaseConfig
from core.container import Container
from core.ports.knowledge_store import KnowledgeStorePort
from core.tracing_knowledge_store import TracedKnowledgeStore
from tests.conftest import MockEmbeddingsPort, MockLLMPort


def bind_store(monkeypatch, transport, tracing=False, selector=False, credentials=None):
    client = Mock()
    legacy_client = Mock(return_value=client)
    phoenix_client = Mock(return_value=client)
    monkeypatch.setattr('core.adapters.chromadb.chromadb.HttpClient', legacy_client)
    monkeypatch.setattr('core.adapters.chromadb.create_http_client', phoenix_client)
    store, _ = configured_store(monkeypatch, transport, tracing, selector, credentials)
    return store, client, legacy_client, phoenix_client


def configured_store(monkeypatch, transport, tracing=False, selector=False, credentials=None,
                     host='chroma.test', port=8765):
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', lambda *_a, **_kw: MockLLMPort())
    monkeypatch.setattr('core.adapters.openai_compatible_embeddings.OpenAICompatibleEmbeddingsAdapter',
                        lambda **_kw: MockEmbeddingsPort())
    monkeypatch.setattr('core.tracing.tracing_is_configured', lambda: True)
    config = BaseConfig(plugin_type='expert', messaging_transport=transport,
                        nats_url='nats://test', core_internal_url='http://core.test', llm_api_key='test',
                        vector_db_host=host, vector_db_port=port,
                        vector_db_credentials=credentials, embeddings_api_key='test',
                        embeddings_endpoint='http://embeddings.test', tracing_enabled=tracing)
    selectors = None
    if selector:
        targets = {'llm': lambda _c: MockLLMPort(),
                   'embeddings': lambda **_kw: MockEmbeddingsPort(),
                   'knowledge_store': ChromaDBAdapter}
        selectors = Mock()
        selectors.entry.side_effect = lambda name: SimpleNamespace(target=targets[name])
    container = Container()
    main._create_adapters(config, container, selectors=selectors)
    store = container.resolve(KnowledgeStorePort)
    raw = container.resolve(ChromaDBAdapter)
    assert (store._delegate is raw) if tracing else (store is raw)
    assert isinstance(store, TracedKnowledgeStore) == tracing
    return store, raw


async def test_generic_jetstream_store_defers_unreachable_startup_and_reconnects(monkeypatch):
    from tests.conftest import MockEmbeddingsPort, MockLLMPort

    client = Mock()
    client.get_or_create_collection.return_value.query.return_value = {
        'documents': [['Recovered passage']], 'metadatas': [[{}]],
        'distances': [[0.0]], 'ids': [['1']],
    }
    attempts = []

    def create_client(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise ValueError('Could not connect to a Chroma server. Are you sure it is running?')
        return client

    monkeypatch.setattr(ChromaDBAdapter, '_create_client', create_client)
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', lambda *_a, **_k: MockLLMPort())
    monkeypatch.setattr(
        'core.adapters.openai_compatible_embeddings.OpenAICompatibleEmbeddingsAdapter',
        lambda **_kw: MockEmbeddingsPort(),
    )
    config = BaseConfig(
        plugin_type='generic', messaging_transport='jetstream',
        nats_url='nats://test', core_internal_url='http://core.test', llm_api_key='test',
        vector_db_host='chroma.test', vector_db_port=8765,
        embeddings_api_key='test', embeddings_endpoint='http://embeddings.test',
    )
    container = Container()
    main._create_adapters(config, container)
    store = container.resolve(KnowledgeStorePort)
    assert len(attempts) == 1
    assert not store.is_healthy()

    result = await store.query('knowledge', ['question'])
    assert len(attempts) == 2
    assert result.documents == [['Recovered passage']]
    store.close()


@pytest.mark.parametrize('transport', ['rabbitmq', 'jetstream'])
@pytest.mark.parametrize('tracing', [False, True])
@pytest.mark.parametrize('selector', [False, True])
@pytest.mark.parametrize('credentials', [None, 'test-token'])
def test_builtin_client_configuration_matches_transport(monkeypatch, transport, tracing, selector, credentials):
    _, _, legacy, phoenix = bind_store(monkeypatch, transport, tracing, selector, credentials)
    if transport == 'rabbitmq':
        phoenix.assert_not_called()
        legacy.assert_called_once()
        assert legacy.call_args.args == ()
        assert set(legacy.call_args.kwargs) == {'host', 'port', 'settings'}
        assert legacy.call_args.kwargs['host'] == 'chroma.test'
        assert legacy.call_args.kwargs['port'] == 8765
        settings = legacy.call_args.kwargs['settings']
    else:
        legacy.assert_not_called()
        phoenix.assert_called_once()
        host, port, settings = phoenix.call_args.args
        assert (host, port) == ('chroma.test', 8765)
    import chromadb
    expected = chromadb.config.Settings(**({
        'chroma_client_auth_provider': 'chromadb.auth.token_authn.TokenAuthClientProvider',
        'chroma_client_auth_credentials': credentials,
    } if credentials else {}))
    assert settings == expected


@pytest.mark.parametrize('transport', ['rabbitmq', 'jetstream'])
@pytest.mark.parametrize('tracing', [False, True])
@pytest.mark.parametrize('selector', [False, True])
@pytest.mark.parametrize('mutation', ['ingest', 'delete', 'delete_collection'])
async def test_bound_worker_write_outlives_only_phoenix_budget(monkeypatch, transport, tracing, selector, mutation):
    monkeypatch.setattr(chroma_http, '_OPERATION_TIMEOUT', .03)
    store, client, _, _ = bind_store(monkeypatch, transport, tracing, selector)
    started, release, settled = asyncio.Event(), threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    submitted = Mock()

    def write(*_a, **_kw):
        submitted()
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(2), 'test did not release submitted write'
        finally:
            settled.set()

    client.get_or_create_collection.return_value = Mock(upsert=write, delete=write)
    client.delete_collection = write
    if mutation == 'ingest':
        call = store.ingest('knowledge', ['text'], [{'source': 'test'}], ['id'], [[.1]])
    elif mutation == 'delete':
        call = store.delete('knowledge', ids=['id'])
    else:
        call = store.delete_collection('knowledge')
    task = asyncio.create_task(call)
    try:
        await asyncio.wait_for(started.wait(), 1)
        done, _ = await asyncio.wait({task}, timeout=.12)
        if transport == 'rabbitmq':
            assert not done, 'legacy write was abandoned at the Phoenix deadline'
        else:
            assert task in done, 'Phoenix write exceeded its operation budget'
            with pytest.raises(chroma_http.OperationTimeout):
                await task
        assert not release.is_set()
        submitted.assert_called_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, 1)
    if transport == 'rabbitmq':
        assert task.result() is None


@pytest.mark.parametrize('error', [RuntimeError('transient'), json.JSONDecodeError('truncated', '', 0)])
async def test_legacy_retries_keep_original_backoff_without_phoenix_plumbing(monkeypatch, error):
    store, _, _, _ = bind_store(monkeypatch, 'rabbitmq')
    monkeypatch.setattr('core.adapters.chromadb.Operation', lambda: pytest.fail('legacy allocated a Phoenix budget'))
    monkeypatch.setattr('core.adapters.chromadb.submit_sync', lambda *_a: pytest.fail('legacy used Phoenix workers'))
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr('core.adapters.chromadb.asyncio.sleep', sleep)
    work = Mock(side_effect=[error, error, 'ok'])
    assert await store._retry(work) == 'ok'
    assert work.call_count == 3
    assert delays == [1., 2.]


@pytest.mark.parametrize('redact', [False, True])
async def test_legacy_retry_classification_and_redaction(monkeypatch, caplog, redact):
    store, _, _, _ = bind_store(monkeypatch, 'rabbitmq')
    error = ValueError('private-predicate')
    work = Mock(side_effect=error)
    with pytest.raises(ValueError) as caught:
        await store._retry(work, redact_errors=redact)
    assert caught.value is error
    work.assert_called_once()
    assert 'not retrying' in caplog.text
    assert ('private-predicate' in caplog.text) != redact


async def test_legacy_cancellation_keeps_original_to_thread_behavior(monkeypatch):
    store, client, _, _ = bind_store(monkeypatch, 'rabbitmq')
    started, release, settled = asyncio.Event(), threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def write(**_kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(2)
        finally:
            settled.set()

    client.get_or_create_collection.return_value.upsert = write
    task = asyncio.create_task(store.ingest('knowledge', ['text'], [{'source': 'test'}], ['id'], [[.1]]))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, .2)
        assert not settled.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, 1)


@pytest.mark.parametrize('transport', ['rabbitmq', 'jetstream'])
@pytest.mark.parametrize('tracing', [False, True])
async def test_real_builtin_http_write_respects_transport_boundary(monkeypatch, transport, tracing):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from uuid import UUID

    from chromadb.types import Collection as CollectionModel

    entered, release, settled = threading.Event(), threading.Event(), threading.Event()
    accepted_writes = []
    collection = CollectionModel(
        id=UUID('00000000-0000-0000-0000-000000000001'), name='knowledge',
        configuration_json={}, serialized_schema=None, metadata=None, dimension=1,
        tenant='default_tenant', database='default_database',
    ).model_dump(mode='json')

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.do_POST()

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            if self.path.endswith('/upsert'):
                entered.set()
                try:
                    assert release.wait(3), 'test did not release accepted HTTP write'
                    accepted_writes.append(json.loads(body))
                finally:
                    settled.set()
                response = True
            elif self.path.endswith('/auth/identity'):
                response = {'user_id': '', 'tenant': 'default_tenant', 'databases': ['default_database']}
            elif self.path.endswith('/pre-flight-checks'):
                response = {'max_batch_size': 100, 'supports_base64_encoding': False}
            elif self.path.endswith('/tenants/default_tenant'):
                response = {'name': 'default_tenant'}
            elif self.path.endswith('/collections'):
                response = collection
            else:
                response = {'id': str(collection['id']), 'name': 'default_database', 'tenant': 'default_tenant'}
            payload = json.dumps(response).encode()
            try:
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    try:
        peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    except PermissionError:
        pytest.skip('sandbox forbids listening sockets; run this test on the host')
    serving = threading.Thread(target=peer.serve_forever, kwargs={'poll_interval': .01})
    serving.start()
    # Use the real constructors and sessions, replacing only unrelated providers.
    store = raw = task = None
    try:
        store, raw = configured_store(monkeypatch, transport, tracing,
                                      host='127.0.0.1', port=peer.server_port)
        monkeypatch.setattr(chroma_http, '_OPERATION_TIMEOUT', .15)
        task = asyncio.create_task(store.ingest('knowledge', ['text'], [{'source': 'test'}], ['id'], [[.1]]))
        assert await asyncio.to_thread(entered.wait, 1)
        done, _ = await asyncio.wait({task}, timeout=.35)
        if transport == 'rabbitmq':
            assert not done, 'legacy HTTP write acquired the Phoenix deadline'
            assert raw._client._server._session.timeout.read is None
        else:
            assert task in done
            with pytest.raises(chroma_http.OperationTimeout):
                await task
        assert not release.is_set()
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if raw is not None:
            raw._client.close()
        await asyncio.to_thread(peer.shutdown)
        peer.server_close()
        await asyncio.to_thread(serving.join, 1)
    # Closing the server does not join its daemon request threads.
    assert await asyncio.to_thread(settled.wait, 3), 'peer never finished the accepted write'
    assert len(accepted_writes) == 1, 'client timeout cannot undo a server-accepted write'
    if transport == 'rabbitmq':
        assert task.result() is None


@pytest.mark.parametrize('transport', ['rabbitmq', 'jetstream'])
@pytest.mark.parametrize('failure', [httpx.TimeoutException, httpx.ConnectTimeout, httpx.ReadTimeout,
                                     httpx.WriteTimeout, httpx.PoolTimeout])
async def test_transient_store_timeouts_keep_transport_retries(monkeypatch, transport, failure):
    monkeypatch.setattr('core.adapters.chromadb.BASE_DELAY', 0)
    store, client, _, _ = bind_store(monkeypatch, transport)
    get = client.get_or_create_collection.return_value.get
    get.side_effect = [failure('transient call timeout'), {'ids': ['recovered']}]

    result = await store.get('knowledge')

    assert result.ids == ['recovered']
    assert get.call_count == 2
    assert client.get_or_create_collection.call_count == 2


def test_expert_composition_preserves_explicit_jetstream_settings(monkeypatch):
    from plugins.expert.composition import expert_runtime_config, resolve_expert_composition

    config = BaseConfig(
        plugin_type='expert', messaging_transport='jetstream', health_port=8118, pipeline_timeout=650,
        nats_url='nats://test', core_internal_url='http://core.test', llm_api_key='example',
        vector_db_host='fixture', embeddings_api_key='fixture', embeddings_endpoint='http://embeddings.test',
    )
    wiring = resolve_expert_composition(config)
    monkeypatch.setenv('MESSAGING_TRANSPORT', 'rabbitmq')
    monkeypatch.setenv('HEALTH_PORT', '9123')
    monkeypatch.setenv('PIPELINE_TIMEOUT', '3600')
    monkeypatch.setenv('CORE_INTERNAL_URL', 'http://other.test')
    monkeypatch.setenv('NATS_URL', 'nats://other.test')
    resolved = expert_runtime_config(wiring.authority, wiring.plumbing)
    for field in ('messaging_transport', 'nats_url', 'core_internal_url', 'pipeline_timeout', 'health_port'):
        assert getattr(resolved, field) == getattr(config, field)
        assert field not in dict(wiring.authority.behavior)
    # Exercise the actual composition branch of adapter selection.
    legacy_client, phoenix_client = Mock(), Mock()
    monkeypatch.setattr('core.adapters.chromadb.chromadb.HttpClient', legacy_client)
    monkeypatch.setattr('core.adapters.chromadb.create_http_client', phoenix_client)
    monkeypatch.setattr('core.provider_factory.create_llm_adapter', lambda *_a, **_kw: MockLLMPort())
    monkeypatch.setattr('core.adapters.openai_compatible_embeddings.OpenAICompatibleEmbeddingsAdapter',
                        lambda **_kw: MockEmbeddingsPort())
    main._create_adapters(wiring.authority, Container(), wiring.plumbing)
    phoenix_client.assert_called_once()
    legacy_client.assert_not_called()


async def test_real_http_peer_skips_when_loopback_is_denied(monkeypatch):
    from http.server import ThreadingHTTPServer

    monkeypatch.setattr(ThreadingHTTPServer, 'server_bind', Mock(side_effect=PermissionError('loopback forbidden')))
    with pytest.raises(pytest.skip.Exception):
        await test_real_builtin_http_write_respects_transport_boundary(monkeypatch, 'jetstream', False)
