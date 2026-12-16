"""Absolute Chroma deadlines include continuously progressing responses."""

import asyncio
import socket
import threading
import time
from contextlib import contextmanager
from unittest.mock import Mock

import httpx
import pytest

from core.adapters import chroma_http, chromadb
from core.adapters.chromadb import ChromaDBAdapter


_HANG_WATCHDOG = 5


@contextmanager
def _deadline_after_entry(monkeypatch, entered, *, timeout=0):
    operation = chroma_http.Operation()
    submit = chromadb.submit_sync

    def submit_after_entry(fn):
        future = submit(fn)
        assert entered.wait(_HANG_WATCHDOG), 'operation never reached the expected admission point'
        if timeout is not None:
            operation.deadline = time.monotonic() + timeout
        return future

    with monkeypatch.context() as scoped:
        scoped.setattr(chromadb, 'Operation', lambda: operation)
        scoped.setattr(chromadb, 'submit_sync', submit_after_entry)
        yield operation


@pytest.mark.parametrize('cancel', [False, True])
async def test_incomplete_dribbling_body_has_absolute_deadline_and_recovers(monkeypatch, cancel):
    monkeypatch.setattr(chroma_http, '_HTTP_TIMEOUT', httpx.Timeout(.5))
    listener = socket.socket()
    try:
        listener.bind(('127.0.0.1', 0))
    except PermissionError:
        listener.close()
        pytest.skip('sandbox forbids listening sockets; run this test on the host')
    listener.listen()
    listener.settimeout(_HANG_WATCHDOG)
    entered, stop, disconnected = threading.Event(), threading.Event(), threading.Event()
    chunks = []

    def peer():
        try:
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n')
                while not stop.wait(.01):
                    try:
                        connection.sendall(b'x')
                        chunks.append(time.monotonic())
                        entered.set()
                    except OSError:
                        disconnected.set()
                        break
            if not stop.is_set():
                connection, _ = listener.accept()
                with connection:
                    connection.recv(65536)
                    connection.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
        finally:
            listener.close()

    thread = threading.Thread(target=peer)
    thread.start()
    session = chroma_http._BoundedSession(trust_env=False)
    url = f'http://127.0.0.1:{listener.getsockname()[1]}/upsert'
    try:
        with _deadline_after_entry(monkeypatch, entered, timeout=None if cancel else .15) as operation:
            task = asyncio.create_task(ChromaDBAdapter._retry(lambda: session.post(url), drain_on_cancel=True))
            assert await asyncio.to_thread(entered.wait, _HANG_WATCHDOG), 'peer never sent partial response bytes'
            if cancel:
                for _ in range(3):
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done(), 'admitted mutations must drain until the deadline'
                operation.deadline = 0
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=_HANG_WATCHDOG)
            assert task in done, 'continuous bytes bypassed the absolute operation deadline'
            with pytest.raises(asyncio.CancelledError if cancel else httpx.TimeoutException):
                await task
            assert chunks, 'the peer must send data within the inactivity timeout'
            assert not session.is_healthy()
            assert await asyncio.to_thread(disconnected.wait, _HANG_WATCHDOG), 'expired socket was abandoned'
        response = await ChromaDBAdapter._retry(lambda: session.get(url))
        assert response.json() == {}
        assert session.is_healthy()
    finally:
        stop.set()
        session.close()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(thread.join, _HANG_WATCHDOG)
        assert not thread.is_alive()


@pytest.mark.parametrize('cancel', [False, True])
async def test_stuck_custom_mutation_wait_is_bounded_without_retry(monkeypatch, cancel):
    entered = threading.Event()
    release, settled = threading.Event(), threading.Event()
    calls = Mock()

    def stuck():
        calls()
        entered.set()
        try:
            assert release.wait(_HANG_WATCHDOG), 'test did not release the admitted worker'
        finally:
            settled.set()

    try:
        with _deadline_after_entry(monkeypatch, entered, timeout=None if cancel else .08) as operation:
            task = asyncio.create_task(ChromaDBAdapter._retry(stuck, drain_on_cancel=True))
            assert await asyncio.to_thread(entered.wait, _HANG_WATCHDOG), 'custom mutation never entered'
            if cancel:
                for _ in range(3):
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done(), 'admitted mutations must drain until the deadline'
                operation.deadline = 0
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=_HANG_WATCHDOG)
            assert task in done, 'mutation drain exceeded the hard deadline'
            with pytest.raises(asyncio.CancelledError if cancel else httpx.TimeoutException):
                await task
            calls.assert_called_once()
            assert not release.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, _HANG_WATCHDOG)


@pytest.mark.parametrize('phase', ['preparation', 'preflight'])
async def test_preparation_and_internal_preflight_share_deadline_and_cannot_upsert(monkeypatch, phase):
    from chromadb.api.fastapi import FastAPI
    from chromadb.api.models.Collection import Collection
    from chromadb.config import Settings, System
    from chromadb.types import Collection as CollectionModel
    from uuid import UUID

    submitted, operations = [], []
    entered = threading.Event()
    blocked = asyncio.Event()

    async def handle(_transport, request):
        submitted.append(request.url.path)
        operations.append(chroma_http._operation_cancelled.get())
        if request.url.path.endswith('/pre-flight-checks'):
            entered.set()
            await blocked.wait()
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
    release, settled = threading.Event(), threading.Event()

    def prepare(*_a, **_kw):
        session.get('http://localhost:8765/prepare')
        if phase == 'preparation':
            entered.set()
            try:
                assert release.wait(_HANG_WATCHDOG), 'test did not release the admitted worker'
            finally:
                settled.set()
        return collection

    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._client = Mock(get_or_create_collection=prepare)
    adapter._distance_fn = 'cosine'
    try:
        with _deadline_after_entry(monkeypatch, entered):
            task = asyncio.create_task(adapter.ingest('knowledge', ['text'], [{'source': 'synthetic'}], ['id'], [[.1]]))
            done, _ = await asyncio.wait({task}, timeout=_HANG_WATCHDOG)
            assert task in done, f'{phase} did not respect operation expiry'
            with pytest.raises(httpx.TimeoutException):
                await task
            assert not session.is_healthy()
            assert operations and all(operation is operations[0] for operation in operations)
    finally:
        release.set()
        if phase == 'preparation':
            assert await asyncio.to_thread(settled.wait, _HANG_WATCHDOG)
        # Ensure the synchronous invocation has consumed the expired prepare result.
        await asyncio.gather(task, return_exceptions=True)
        session.close()
        system.stop()
    assert submitted == (['/prepare'] if phase == 'preparation'
                         else ['/prepare', '/api/v2/pre-flight-checks'])


async def test_resolver_deadline_bounds_abandoned_workers_and_shutdown(monkeypatch):
    monkeypatch.setattr(chroma_http, '_DNS_SLOTS', threading.BoundedSemaphore(1))
    entered, release, settled = threading.Event(), threading.Event(), threading.Event()
    calls = Mock()

    def resolve(*_a, **_kw):
        calls()
        entered.set()
        try:
            assert release.wait(_HANG_WATCHDOG), 'test did not release the admitted worker'
            return []
        finally:
            settled.set()

    monkeypatch.setattr(chroma_http.socket, 'getaddrinfo', resolve)
    session = chroma_http._BoundedSession(trust_env=False)
    transport = session._transport
    try:
        with _deadline_after_entry(monkeypatch, entered):
            with pytest.raises(chroma_http.OperationTimeout):
                await asyncio.wait_for(ChromaDBAdapter._retry(
                    lambda: session.get('http://synthetic.test/'), max_retries=1,
                ), _HANG_WATCHDOG)
        assert entered.is_set()
        assert not release.is_set()
        for _ in range(3):
            with pytest.raises(httpx.PoolTimeout):
                await ChromaDBAdapter._retry(lambda: session.get('http://synthetic.test/'), max_retries=1)
        calls.assert_called_once()
        session.close()
        assert not transport._thread.is_alive()
        assert transport._loop.is_closed()
        assert not release.is_set(), 'shutdown waited for libc resolution'
    finally:
        release.set()
        assert await asyncio.to_thread(settled.wait, _HANG_WATCHDOG)
        session.close()


async def test_stuck_custom_workers_do_not_accumulate_and_capacity_recovers(monkeypatch):
    monkeypatch.setattr(chroma_http, '_OPERATION_TIMEOUT', 5)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(chroma_http, '_SYNC_SLOTS', slots)
    entered, release = threading.Event(), threading.Event()
    operation = chroma_http.Operation()
    submit = chromadb.submit_sync

    def stuck():
        entered.set()
        assert release.wait(5)

    def submit_after_entry(fn):
        future = submit(fn)
        assert entered.wait(5), 'worker never entered before the hang watchdog'
        operation.deadline = time.monotonic() + .05
        return future

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(chromadb, 'Operation', lambda: operation)
            scoped.setattr(chromadb, 'submit_sync', submit_after_entry)
            with pytest.raises(chroma_http.OperationTimeout):
                await asyncio.wait_for(ChromaDBAdapter._retry(
                    stuck, max_retries=1, drain_on_cancel=True,
                ), 5)
        assert entered.is_set()
        for _ in range(3):
            with pytest.raises(httpx.PoolTimeout):
                await ChromaDBAdapter._retry(lambda: pytest.fail('must not queue another worker'), max_retries=1)
    finally:
        release.set()
    assert await asyncio.to_thread(slots.acquire, True, 5)
    slots.release()
    assert await ChromaDBAdapter._retry(lambda: 'recovered') == 'recovered'


def test_failed_thread_launch_returns_its_worker_slot(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    with monkeypatch.context() as scoped:
        scoped.setattr(chroma_http.threading.Thread, 'start',
                       Mock(side_effect=RuntimeError("can't start new thread")))
        for _ in range(3):
            with pytest.raises(RuntimeError, match='new thread'):
                chroma_http.submit_sync(lambda: pytest.fail('worker must not run'), slots)
    assert chroma_http.submit_sync(lambda: 'recovered', slots).result(5) == 'recovered'


async def test_expiry_before_worker_entry_never_calls_mutation(monkeypatch):
    operation = chroma_http.Operation()
    submit = chromadb.submit_sync
    workers = []
    mutation = Mock()

    def submit_after_expiry(fn):
        operation.deadline = time.monotonic() - 1
        future = submit(fn)
        workers.append(future)
        return future

    monkeypatch.setattr(chromadb, 'Operation', lambda: operation)
    monkeypatch.setattr(chromadb, 'submit_sync', submit_after_expiry)
    with pytest.raises(chroma_http.OperationTimeout):
        await ChromaDBAdapter._retry(mutation, max_retries=1, drain_on_cancel=True)
    with pytest.raises(chroma_http.OperationTimeout):
        await asyncio.wait_for(asyncio.wrap_future(workers[0]), 5)
    mutation.assert_not_called()


async def test_retry_backoff_cannot_extend_deadline_or_retry_expired_work(monkeypatch):
    entered = threading.Event()
    call = Mock(side_effect=RuntimeError('synthetic transient failure'))

    def fail():
        entered.set()
        call()

    with _deadline_after_entry(monkeypatch, entered, timeout=.05):
        with pytest.raises(chroma_http.OperationTimeout):
            await asyncio.wait_for(ChromaDBAdapter._retry(fail, drain_on_cancel=True), _HANG_WATCHDOG)
    call.assert_called_once()


@pytest.mark.parametrize('phase', ['identity', 'tenant', 'database'])
async def test_client_validation_has_one_deadline_and_closes_on_failure(monkeypatch, phase):
    from chromadb.config import Settings

    operation = chroma_http.Operation()
    monkeypatch.setattr(chroma_http, 'Operation', lambda: operation)
    entered = threading.Event()
    sessions, operations = [], []
    bind = chroma_http._bound_session
    blocked = asyncio.Event()

    def observe(server):
        session = bind(server)
        sessions.append(session)
        return session

    async def handle(_transport, request):
        operations.append(chroma_http._operation_cancelled.get())
        path = request.url.path
        current = ('identity' if path.endswith('/auth/identity') else
                   'database' if '/databases/' in path else 'tenant')
        if current == phase:
            entered.set()
            await blocked.wait()
        body = ({'user_id': '', 'tenant': 'default_tenant', 'databases': ['default_database']}
                if current == 'identity' else {'name': 'default_tenant'})
        return httpx.Response(200, json=body)

    monkeypatch.setattr(chroma_http, '_bound_session', observe)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    task = asyncio.create_task(asyncio.to_thread(chroma_http.create_http_client, 'localhost', 8765, Settings()))
    try:
        assert await asyncio.to_thread(entered.wait, _HANG_WATCHDOG), f'{phase} validation never entered'
        operation.deadline = 0
        operation.interrupt()
        # The pinned client wraps tenant/database errors in ValueError.
        with pytest.raises((httpx.TimeoutException, ValueError)):
            await asyncio.wait_for(task, _HANG_WATCHDOG)
    finally:
        operation.deadline = 0
        operation.interrupt()
        await asyncio.gather(task, return_exceptions=True)
    assert operations and all(observed is operation for observed in operations)
    assert sessions
    for session in sessions:
        assert session.is_closed
        assert not session._transport._thread.is_alive()
        assert session._transport._loop.is_closed()


async def test_close_interrupts_live_http_and_joins_loop(monkeypatch):
    entered, stopped = threading.Event(), threading.Event()
    blocked = asyncio.Event()

    async def handle(_transport, request):
        entered.set()
        try:
            await blocked.wait()
        finally:
            stopped.set()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    session = chroma_http._BoundedSession(trust_env=False)
    transport = session._transport
    task = asyncio.create_task(ChromaDBAdapter._retry(lambda: session.get('http://synthetic.test/')))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        session.close()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, .3)
        assert stopped.is_set()
        assert not transport._thread.is_alive()
        assert transport._loop.is_closed()
        assert not session.is_healthy()
        session.close()
    finally:
        session.close()
        await asyncio.gather(task, return_exceptions=True)


def test_stuck_custom_function_does_not_hold_process_shutdown():
    import subprocess
    import sys

    result = subprocess.run([sys.executable, '-c', '''
import asyncio
import atexit
import threading
from core.adapters import chroma_http
from core.adapters.chromadb import ChromaDBAdapter
chroma_http._OPERATION_TIMEOUT = .03
def verify_closed():
    assert session._transport._loop.is_closed()
    assert not session._transport._thread.is_alive()
    print('transport closed')
atexit.register(verify_closed)
session = chroma_http._BoundedSession(trust_env=False)
async def main():
    try:
        await ChromaDBAdapter._retry(threading.Event().wait, drain_on_cancel=True)
    except chroma_http.OperationTimeout:
        print('deadline enforced')
asyncio.run(main())
'''], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['deadline enforced', 'transport closed']


async def test_read_cancellation_interrupts_transport_before_deadline(monkeypatch):
    entered, stopped = threading.Event(), threading.Event()
    blocked = asyncio.Event()

    async def handle(_transport, request):
        entered.set()
        try:
            await blocked.wait()
        finally:
            stopped.set()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    with chroma_http._BoundedSession(trust_env=False) as session:
        task = asyncio.create_task(ChromaDBAdapter._retry(lambda: session.get('http://synthetic.test/')))
        assert await asyncio.to_thread(entered.wait, _HANG_WATCHDOG)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, _HANG_WATCHDOG)
        assert await asyncio.to_thread(stopped.wait, _HANG_WATCHDOG)
        assert not session.is_healthy()


async def test_deadlines_reuse_one_loop_and_release_all_admitted_requests(monkeypatch):
    active = set()
    finished = []
    blocked = asyncio.Event()
    fail = True

    async def handle(_transport, request):
        if not fail:
            return httpx.Response(200, json={})
        task = asyncio.current_task()
        active.add(task)
        finished.append(done)
        entered.set()
        try:
            await blocked.wait()
        finally:
            active.remove(task)
            done.set()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    session = chroma_http._BoundedSession(trust_env=False)
    transport = session._transport
    try:
        for cycle in range(5):
            entered, done = threading.Event(), threading.Event()
            with _deadline_after_entry(monkeypatch, entered):
                with pytest.raises(chroma_http.OperationTimeout):
                    await asyncio.wait_for(ChromaDBAdapter._retry(
                        lambda: session.get('http://synthetic.test/'), max_retries=1,
                    ), _HANG_WATCHDOG)
            assert await asyncio.to_thread(done.wait, _HANG_WATCHDOG), f'cycle {cycle}: admitted HTTP request leaked'
            assert not active
            assert not session.is_healthy()
        fail = False
        assert (await ChromaDBAdapter._retry(lambda: session.get('http://synthetic.test/'))).json() == {}
        assert session.is_healthy()
        assert session._transport is transport
    finally:
        session.close()
    assert len(finished) == 5
    assert not transport._thread.is_alive()
    assert transport._loop.is_closed()


async def test_progressing_peer_skips_and_closes_when_loopback_is_denied(monkeypatch):
    listener = Mock()
    listener.bind.side_effect = PermissionError('loopback forbidden')
    with monkeypatch.context() as scoped:
        scoped.setattr(socket, 'socket', Mock(return_value=listener))
        with pytest.raises(pytest.skip.Exception):
            await test_incomplete_dribbling_body_has_absolute_deadline_and_recovers(scoped, False)
    listener.close.assert_called_once()
