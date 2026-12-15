"""Exercise the pinned synchronous client with the worker's bounded transport."""

import asyncio
import socket
import threading
import time
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from chromadb.api.fastapi import FastAPI
from chromadb.api.models.Collection import Collection
from chromadb.types import Collection as CollectionModel
from chromadb.config import Settings, System

from core.adapters import chromadb as adapter_module
from core.adapters import chroma_http
from core.adapters.chromadb import ChromaDBAdapter


def test_pinned_transport_has_finite_timeouts_and_preserves_headers(monkeypatch):
    seen = []

    def reply(request):
        seen.append(request)
        path = request.url.path
        if path.endswith('/auth/identity'):
            body = {'user_id': '', 'tenant': 'default_tenant', 'databases': ['default_database']}
        elif path.endswith('/tenants/default_tenant'):
            body = {'name': 'default_tenant'}
        elif path.endswith('/databases/default_database'):
            body = {'id': '00000000-0000-0000-0000-000000000001', 'name': 'default_database', 'tenant': 'default_tenant'}
        else:
            body = {'nanosecond heartbeat': 1}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(chroma_http, '_HTTP_TIMEOUT', httpx.Timeout(.05))
    # Replace only socket I/O: all pinned client construction and routing is real.
    async def handle(_self, request):
        return reply(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    client = chroma_http.create_http_client('localhost', 8765, Settings(
        chroma_client_auth_provider='chromadb.auth.token_authn.TokenAuthClientProvider',
        chroma_client_auth_credentials='test-token',
    ))
    try:
        assert client.heartbeat() == 1
        assert client.is_healthy()
        assert len(seen) == 4
        for request in seen:
            assert request.extensions['timeout'] == dict(connect=.05, read=.05, write=.05, pool=.05)
            assert request.headers['authorization'] == 'Bearer test-token'
            assert request.headers['content-type'] == 'application/json'
        # A regular client elsewhere in the process keeps its original behavior.
        system = System(Settings(chroma_api_impl='chromadb.api.fastapi.FastAPI',
                                 chroma_server_host='localhost', chroma_server_http_port=8765))
        native = system.instance(FastAPI)
        try:
            assert native._session.timeout.read is None
        finally:
            native._session.close()
            system.stop()
    finally:
        client.close()


@pytest.mark.parametrize('bad_transport', [object(), Mock(_session=object())])
def test_unsupported_pinned_transport_fails_clearly(bad_transport):
    with pytest.raises(RuntimeError, match='Cannot bound Chroma HTTP transport'):
        chroma_http._bound_session(bad_transport)


@pytest.mark.parametrize('operation', ['get', 'ingest', 'delete', 'delete_collection'])
@pytest.mark.parametrize('cancel', [False, True])
async def test_nonresponding_local_peer_times_out_without_release(monkeypatch, operation, cancel):
    listener = socket.socket()
    try:
        listener.bind(('127.0.0.1', 0))
    except PermissionError:
        listener.close()
        pytest.skip('sandbox forbids listening sockets; run this test on the host')
    listener.listen()
    listener.settimeout(2)
    accepted = threading.Event()
    received = []
    stop = threading.Event()
    release_read = asyncio.Event()
    if cancel:
        from httpcore._backends.anyio import AnyIOStream

        socket_read = AnyIOStream.read

        async def held_read(stream, max_bytes, timeout=None):
            assert timeout == .05
            await release_read.wait()
            return await socket_read(stream, max_bytes, timeout)

        monkeypatch.setattr(AnyIOStream, 'read', held_read)

    def peer():
        try:
            connection, _ = listener.accept()
            with connection:
                received.append(connection.recv(65536))
                accepted.set()
                stop.wait(3)
        except TimeoutError:
            pass
        finally:
            listener.close()

    thread = threading.Thread(target=peer)
    thread.start()
    monkeypatch.setattr(chroma_http, '_HTTP_TIMEOUT', httpx.Timeout(.05))
    monkeypatch.setattr(adapter_module, 'BASE_DELAY', 0)
    system = System(Settings(chroma_api_impl='chromadb.api.fastapi.FastAPI',
                             chroma_server_host='127.0.0.1', chroma_server_http_port=listener.getsockname()[1]))
    server = system.instance(FastAPI)
    session = chroma_http._bound_session(server)
    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._distance_fn = 'cosine'
    server.pre_flight_checks = {'max_batch_size': 100, 'supports_base64_encoding': False}
    collection = Collection(client=server, embedding_function=None, model=CollectionModel(
        id=UUID('00000000-0000-0000-0000-000000000001'), name='knowledge',
        configuration_json={}, serialized_schema=None, metadata=None, dimension=1,
        tenant='default_tenant', database='default_database',
    ))
    adapter._client = Mock()
    adapter._client.get_or_create_collection.return_value = collection
    adapter._client.delete_collection.side_effect = server.delete_collection
    start = time.monotonic()
    try:
        if operation == 'ingest':
            call = adapter.ingest('knowledge', ['text'], [{'source': 'test'}], ['id'], [[.1]])
        elif operation == 'delete':
            call = adapter.delete('knowledge', ids=['id'])
        elif operation == 'delete_collection':
            call = adapter.delete_collection('knowledge')
        else:
            call = adapter.get('knowledge')
        task = asyncio.create_task(call)
        if cancel:
            assert await asyncio.to_thread(accepted.wait, 1)
            with session._state_lock:
                active, = session._active
            task.cancel()
            assert await asyncio.to_thread(active.wait, 1), 'adapter did not observe cancellation'
            if operation != 'get':
                assert not task.done(), 'submitted mutation must drain the HTTP request'
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, .5)
            assert not release_read.is_set()
            session._transport._loop.call_soon_threadsafe(release_read.set)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, .5)
            async with asyncio.timeout(.5):
                while session._active:
                    await asyncio.sleep(.001)
        else:
            with pytest.raises(httpx.TimeoutException):
                await task
        assert time.monotonic() - start < 1
        assert accepted.is_set()
        assert not stop.is_set(), 'deadline must not depend on releasing the peer'
        assert not session.is_healthy()
        endpoint = {'ingest': 'upsert', 'delete_collection': 'knowledge'}.get(operation, operation)
        assert received and ('/' + endpoint + ' HTTP/1.1').encode() in received[0]
    finally:
        session._transport._loop.call_soon_threadsafe(release_read.set)
        stop.set()
        await asyncio.to_thread(thread.join, 3)
        session.close()
        system.stop()


async def test_timeout_marks_unready_and_later_request_recovers(monkeypatch):
    fail = True

    def respond(request):
        if fail:
            raise httpx.ReadTimeout('peer stopped responding', request=request)
        return httpx.Response(200, json={'nanosecond heartbeat': 1})

    system = System(Settings(chroma_api_impl='chromadb.api.fastapi.FastAPI',
                             chroma_server_host='localhost', chroma_server_http_port=8765))
    server = system.instance(FastAPI)
    session = chroma_http._bound_session(server)
    async def handle(_self, request):
        return respond(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    try:
        with pytest.raises(httpx.ReadTimeout):
            await asyncio.to_thread(server.heartbeat)
        assert not session.is_healthy()
        fail = False
        assert await asyncio.to_thread(server.heartbeat) == 1
        assert session.is_healthy()
    finally:
        session.close()
        system.stop()


@pytest.mark.parametrize('operation', ['ingest', 'delete'])
async def test_cancellation_during_collection_preparation_prevents_write(operation):
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    collection = Mock()

    def prepare(*_a, **_kw):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        return collection

    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._client = Mock(get_or_create_collection=prepare)
    adapter._distance_fn = 'cosine'
    call = (adapter.ingest('knowledge', ['text'], [{}], ['id'], [[.1]])
            if operation == 'ingest' else adapter.delete('knowledge', ids=['id']))
    task = asyncio.create_task(call)
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(.01)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    collection.upsert.assert_not_called()
    collection.delete.assert_not_called()


@pytest.mark.parametrize('phase', ['connect', 'read', 'write'])
def test_httpcore_waits_receive_and_enforce_finite_deadlines(monkeypatch, phase):
    import httpcore
    from httpcore._backends.anyio import AnyIOBackend

    observed = []

    async def stall(kind, timeout):
        observed.append((kind, timeout))
        assert timeout == .02
        await asyncio.sleep(timeout)
        raise {'connect': httpcore.ConnectTimeout, 'read': httpcore.ReadTimeout,
               'write': httpcore.WriteTimeout}[kind]('nonresponding synthetic network')

    class Stream:
        async def write(self, buffer, timeout=None):
            if phase == 'write':
                await stall('write', timeout)

        async def read(self, max_bytes, timeout=None):
            await stall('read', timeout)

        async def aclose(self):
            pass

        def get_extra_info(self, info):
            return None

    async def connect(_self, host, port, timeout=None, **_kwargs):
        if phase == 'connect':
            await stall('connect', timeout)
        assert timeout == .02
        return Stream()

    monkeypatch.setattr(chroma_http, '_HTTP_TIMEOUT', httpx.Timeout(.02))
    monkeypatch.setattr(AnyIOBackend, 'connect_tcp', connect)
    with chroma_http._BoundedSession(trust_env=False) as session:
        started = time.monotonic()
        with pytest.raises({'connect': httpx.ConnectTimeout, 'read': httpx.ReadTimeout,
                            'write': httpx.WriteTimeout}[phase]):
            session.get('http://synthetic.test/heartbeat')
        assert time.monotonic() - started < .5
        assert observed == [(phase, .02)]
        assert not session.is_healthy()


async def test_real_pool_wait_is_bounded_and_cancelled_read_is_indeterminate(monkeypatch):
    import httpcore
    from httpcore._backends.anyio import AnyIOBackend
    from httpcore._synchronization import AsyncEvent as PoolEvent

    entered = threading.Event()
    cancelled = chroma_http.Operation()
    release = asyncio.Event()
    pool_timeouts = []
    pool_wait = PoolEvent.wait

    async def observed_pool_wait(event, timeout=None):
        pool_timeouts.append(timeout)
        return await pool_wait(event, timeout)

    monkeypatch.setattr(PoolEvent, 'wait', observed_pool_wait)

    class Stream:
        async def write(self, buffer, timeout=None):
            pass

        async def read(self, max_bytes, timeout=None):
            assert timeout == .15
            entered.set()
            await release.wait()
            raise httpcore.ReadTimeout('no response')

        async def aclose(self):
            pass

        def get_extra_info(self, info):
            return None

    async def connect(*_a, **_kw):
        return Stream()

    monkeypatch.setattr(AnyIOBackend, 'connect_tcp', connect)
    monkeypatch.setattr(chroma_http, '_HTTP_TIMEOUT', httpx.Timeout(connect=.02, read=.15, write=.02, pool=.02))
    session = chroma_http._BoundedSession(trust_env=False, limits=httpx.Limits(max_connections=1))
    session._healthy = True

    def first():
        token = chroma_http._operation_cancelled.set(cancelled)
        try:
            with pytest.raises(httpx.ReadTimeout):
                session.get('http://synthetic.test/heartbeat')
        finally:
            chroma_http._operation_cancelled.reset(token)

    task = asyncio.create_task(asyncio.to_thread(first))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        cancelled.set()
        assert not session.is_healthy()
        with pytest.raises(httpx.PoolTimeout):
            await asyncio.wait_for(asyncio.to_thread(session.get, 'http://synthetic.test/heartbeat'), 1)
        assert pool_timeouts == [.02]
        assert not release.is_set()
        assert not task.done(), 'pool timeout must happen while the first connection is occupied'
    finally:
        session._transport._loop.call_soon_threadsafe(release.set)
        await task
        session.close()
    assert not session.is_healthy()


async def test_pinned_preflight_cannot_submit_upsert_after_cancellation(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    submitted = []

    async def handle(_transport, request):
        submitted.append(request.url.path)
        if request.url.path.endswith('/pre-flight-checks'):
            loop.call_soon_threadsafe(entered.set)
            await release.wait()
            return httpx.Response(200, json={'max_batch_size': 100, 'supports_base64_encoding': False})
        return httpx.Response(200, json=True)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    system = System(Settings(chroma_api_impl='chromadb.api.fastapi.FastAPI',
                             chroma_server_host='localhost', chroma_server_http_port=8765))
    server = system.instance(FastAPI)
    session = chroma_http._bound_session(server)
    collection = Collection(client=server, embedding_function=None, model=CollectionModel(
        id=UUID('00000000-0000-0000-0000-000000000001'), name='knowledge',
        configuration_json={}, serialized_schema=None, metadata=None, dimension=1,
        tenant='default_tenant', database='default_database',
    ))
    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._client = Mock()
    adapter._client.get_or_create_collection.return_value = collection
    adapter._distance_fn = 'cosine'
    task = asyncio.create_task(adapter.ingest('knowledge', ['text'], [{'source': 'test'}], ['id'], [[.1]]))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with session._state_lock:
            active, = session._active
        task.cancel()
        assert await asyncio.to_thread(active.wait, 1)
        assert not task.done()
        assert not session.is_healthy()
    finally:
        session._transport._loop.call_soon_threadsafe(release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
        session.close()
        system.stop()
    assert len(submitted) == 1
    assert submitted[0].endswith('/pre-flight-checks')


def test_buffered_compressed_response_is_decoded_once_and_tls_is_preserved(monkeypatch):
    import gzip
    import ssl

    context = ssl.create_default_context()
    observed = []
    initialize = httpx.AsyncClient.__init__

    def initialize_client(client, **kwargs):
        observed.append(kwargs['verify'])
        initialize(client, **kwargs)

    async def handle(_transport, request):
        return httpx.Response(200, headers={'content-encoding': 'gzip'},
                              stream=httpx.ByteStream(gzip.compress(b'{"ok": true}')))

    monkeypatch.setattr(httpx.AsyncClient, '__init__', initialize_client)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    with chroma_http._BoundedSession(trust_env=False, verify=context) as session:
        assert session.get('https://synthetic.test/').json() == {'ok': True}
    assert observed == [context]


@pytest.mark.parametrize('cancel_earlier, later_status', [(True, 200), (False, 503)])
@pytest.mark.parametrize('earlier_finishes_first', [False, True])
async def test_readiness_follows_submission_order_after_concurrent_requests(
    monkeypatch, cancel_earlier, later_status, earlier_finishes_first,
):
    from httpcore._backends.anyio import AnyIOBackend

    entered = {name: threading.Event() for name in ('earlier', 'later')}
    release = {name: asyncio.Event() for name in entered}
    connections = []

    class Stream:
        async def write(self, buffer, timeout=None):
            if buffer:
                self.name = buffer.split(b' ')[1].decode().strip('/')

        async def read(self, max_bytes, timeout=None):
            if self.name in entered:
                entered[self.name].set()
                await release[self.name].wait()
            if self.name == 'earlier' and cancel_earlier:
                raise httpx.ReadTimeout('cancelled synthetic read settled')
            status = later_status if self.name == 'later' else 200
            return (f'HTTP/1.1 {status} Result\r\nContent-Length: 0\r\n'
                    'Connection: close\r\n\r\n').encode()

        async def aclose(self):
            pass

        def get_extra_info(self, info):
            return None

    async def connect(*_args, **_kwargs):
        stream = Stream()
        connections.append(stream)
        return stream

    monkeypatch.setattr(AnyIOBackend, 'connect_tcp', connect)
    session = chroma_http._BoundedSession(trust_env=False, limits=httpx.Limits(max_connections=2))
    earlier_operation, later_operation = chroma_http.Operation(), chroma_http.Operation()

    def send(name, operation):
        token = chroma_http._operation_cancelled.set(operation)
        try:
            request = httpx.Request('GET', f'http://synthetic.test/{name}')
            if name == 'earlier' and cancel_earlier:
                with pytest.raises(httpx.ReadTimeout):
                    session.send(request)
            else:
                return session.send(request)
        finally:
            chroma_http._operation_cancelled.reset(token)

    tasks = []
    try:
        assert (await asyncio.to_thread(send, 'baseline', chroma_http.Operation())).status_code == 200
        assert session.is_healthy()
        earlier = asyncio.create_task(asyncio.to_thread(send, 'earlier', earlier_operation))
        tasks.append(earlier)
        assert await asyncio.to_thread(entered['earlier'].wait, 2)
        assert session.is_healthy()
        if cancel_earlier:
            earlier_operation.set()
            assert not session.is_healthy(), 'active cancellation must immediately mark unready'
        later = asyncio.create_task(asyncio.to_thread(send, 'later', later_operation))
        tasks.append(later)
        assert await asyncio.to_thread(entered['later'].wait, 2)
        assert len(connections) == 3, 'overlapping requests must use separate connections'
        assert not earlier.done() and not later.done()
        first_name, first = ('earlier', earlier) if earlier_finishes_first else ('later', later)
        session._transport._loop.call_soon_threadsafe(release[first_name].set)
        await asyncio.wait_for(asyncio.shield(first), 2)
        assert session.is_healthy() is (earlier_finishes_first and not cancel_earlier)
        if not earlier_finishes_first:
            assert not release['earlier'].is_set()
            assert not earlier.done(), 'readiness must be checked while the earlier read is outstanding'
        last_name, last = ('later', later) if earlier_finishes_first else ('earlier', earlier)
        session._transport._loop.call_soon_threadsafe(release[last_name].set)
        await asyncio.wait_for(asyncio.shield(last), 2)
        assert later.result().status_code == later_status
        if not cancel_earlier:
            assert earlier.result().status_code == 200
        assert session.is_healthy() is (later_status == 200)
    finally:
        for event in release.values():
            session._transport._loop.call_soon_threadsafe(event.set)
        await asyncio.gather(*tasks, return_exceptions=True)
        session.close()


@pytest.mark.parametrize(('method', 'path', 'status', 'healthy'), [
    ('DELETE', '/api/v2/tenants/default_tenant/databases/default_database/collections/missing', 404, True),
    ('GET', '/api/v2/tenants/default_tenant/databases/default_database/collections/missing', 404, False),
    ('DELETE', '/api/v2/tenants/default_tenant/databases/default_database/collections/missing', 503, False),
])
async def test_expected_absent_collection_delete_preserves_readiness(monkeypatch, method, path, status, healthy):
    async def handle(_transport, request):
        return httpx.Response(status)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    with chroma_http._BoundedSession(trust_env=False) as session:
        response = await ChromaDBAdapter._retry(lambda: session.request(method, 'http://synthetic.test' + path))
        assert response.status_code == status
        assert session.is_healthy() is healthy
