"""Compatibility boundary for the pinned Chroma synchronous HTTP client."""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import concurrent.futures
import socket
import time
import threading
from typing import Any, cast

import httpx
from chromadb.api.client import AdminClient, Client
from chromadb.api.fastapi import FastAPI
from chromadb.config import Settings

from core.domain.pipeline.engine import StoreDeadlineExceeded

_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0)
_OPERATION_TIMEOUT = 60.0
_SYNC_SLOTS = threading.BoundedSemaphore(32)
_DNS_SLOTS = threading.BoundedSemaphore(4)


class OperationTimeout(httpx.TimeoutException, StoreDeadlineExceeded):
    """The complete synchronous operation exhausted its elapsed-time budget."""


def submit_sync(fn, slots: threading.BoundedSemaphore | None = None) -> concurrent.futures.Future:
    # Daemon workers cannot hold process shutdown hostage to a custom callable
    # or the platform resolver. Admission is bounded; there is no waiting queue.
    if slots is None:
        slots = _SYNC_SLOTS
    if not slots.acquire(blocking=False):
        raise httpx.PoolTimeout('Chroma synchronous worker capacity exhausted')
    future: concurrent.futures.Future = concurrent.futures.Future()
    context = contextvars.copy_context()

    def run():
        try:
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(context.run(fn))
                except BaseException as exc:
                    future.set_exception(exc)
        finally:
            slots.release()

    try:
        threading.Thread(target=run, daemon=True, name='chroma-sync').start()
    except BaseException:
        # The worker never ran, so its release never will.
        slots.release()
        raise
    return future


class Operation(threading.Event):
    def __init__(self) -> None:
        super().__init__()
        self.deadline = time.monotonic() + _OPERATION_TIMEOUT
        self.pending: set[concurrent.futures.Future] = set()
        self.lock = threading.Lock()

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            self.interrupt()
            raise OperationTimeout('Chroma operation deadline exceeded')
        return remaining

    def interrupt(self) -> None:
        self.set()
        with self.lock:
            for future in self.pending:
                future.cancel()


_operation_cancelled: contextvars.ContextVar[Operation | None] = contextvars.ContextVar(
    'chroma_operation_cancelled', default=None,
)


def check_operation_cancelled() -> None:
    operation = _operation_cancelled.get()
    if operation is not None:
        operation.remaining()
        if operation.is_set():
            raise asyncio.CancelledError


class _TransportLoop(asyncio.SelectorEventLoop):
    async def getaddrinfo(self, host, port, **kwargs):
        # libc resolution is not interruptible. Bound its workers independently
        # of callers, and allow cancellation without waiting for libc to return.
        return await asyncio.wrap_future(submit_sync(
            lambda: socket.getaddrinfo(host, port, **kwargs), _DNS_SLOTS,
        ))


class _InterruptibleTransport(httpx.BaseTransport):
    def __init__(self, **kwargs: Any) -> None:
        self._transport = httpx.AsyncClient(**kwargs)
        self._loop = _TransportLoop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name='chroma-http')
        self._thread.start()
        self._closed = False
        self._state_lock = threading.Lock()
        atexit.register(self.close)

    async def _send(self, request: httpx.Request, operation: Operation) -> httpx.Response:
        try:
            check_operation_cancelled()
            async with asyncio.timeout(operation.remaining()):
                response = await self._transport.send(request, stream=True)
                try:
                    await response.aread()
                    # Transfer an already decoded, fully buffered response to
                    # the sync client without decoding compressed content twice.
                    response.stream = httpx.ByteStream(response.content)
                    return response
                finally:
                    await response.aclose()
        except TimeoutError as exc:
            raise OperationTimeout('Chroma operation deadline exceeded') from exc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        check_operation_cancelled()
        operation = _operation_cancelled.get()
        assert operation is not None
        remaining = operation.remaining()
        # Chroma serializes request bodies before transport submission.
        request = httpx.Request(request.method, request.url, headers=request.headers,
                                content=request.read(), extensions=request.extensions)
        with self._state_lock, operation.lock:
            if self._closed:
                raise RuntimeError('Chroma HTTP transport is closed')
            future = asyncio.run_coroutine_threadsafe(self._send(request, operation), self._loop)
            operation.pending.add(future)
        try:
            return future.result(timeout=remaining)
        except concurrent.futures.TimeoutError as exc:
            operation.interrupt()
            raise OperationTimeout('Chroma operation deadline exceeded') from exc
        except concurrent.futures.CancelledError as exc:
            operation.remaining()
            raise asyncio.CancelledError from exc
        finally:
            with operation.lock:
                operation.pending.discard(future)

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        atexit.unregister(self.close)

        async def shutdown():
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._transport.aclose()

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(timeout=5)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
            if not self._thread.is_alive():
                self._loop.close()


class _BoundedSession(httpx.Client):
    def __init__(self, **kwargs: Any) -> None:
        transport = _InterruptibleTransport(**{
            key: kwargs[key] for key in ('verify', 'limits', 'trust_env') if key in kwargs
        })
        # Proxy routing and environment TLS configuration belong to the async
        # client too; the outer client must never install synchronous proxies.
        kwargs.pop('trust_env', None)
        super().__init__(timeout=_HTTP_TIMEOUT, transport=transport, trust_env=False, **kwargs)
        self._healthy = False
        self._last_operation: Operation | None = None
        self._active: set[Operation] = set()
        self._request_order = 0
        self._completed_order = 0
        self._state_lock = threading.Lock()

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        operation = _operation_cancelled.get() or Operation()
        token = _operation_cancelled.set(operation)
        healthy = False
        with self._state_lock:
            self._active.add(operation)
            self._request_order += 1
            request_order = self._request_order
        try:
            check_operation_cancelled()
            response = super().send(request, **kwargs)
            operation.remaining()
            healthy = response.is_success or (
                response.status_code == 404 and request.method == 'DELETE'
                and '/collections/' in request.url.path
            )
            return response
        finally:
            _operation_cancelled.reset(token)
            with self._state_lock:
                self._active.remove(operation)
                if request_order > self._completed_order:
                    self._completed_order = request_order
                    self._healthy = healthy and not operation.is_set()
                    self._last_operation = operation
                if not self._active:
                    self._request_order = self._completed_order = 0

    def is_healthy(self) -> bool:
        with self._state_lock:
            return (self._healthy
                    and not (self._last_operation is not None and self._last_operation.is_set())
                    and not any(event.is_set() for event in self._active))


def _bound_session(server: Any) -> _BoundedSession:
    # FastAPI exposes no timeout setting. Check the pinned private boundary
    # before replacing its session, retaining authentication and TLS settings.
    if not isinstance(server, FastAPI) or not isinstance(getattr(server, '_session', None), httpx.Client):
        raise RuntimeError('Cannot bound Chroma HTTP transport: unsupported pinned client layout')
    old = server._session
    if isinstance(old, _BoundedSession):
        return old
    session = _BoundedSession(
        headers=old.headers,
        cookies=old.cookies,
        limits=server.http_limits,
        verify=server._settings.chroma_server_ssl_verify if server._settings.chroma_server_ssl_verify is not None else True,
    )
    server._session = session
    old.close()
    return session


class _Client(Client):
    def __init__(self, settings: Settings) -> None:
        self._bounded_sessions: set[_BoundedSession] = set()
        operation = _operation_cancelled.get() or Operation()
        token = _operation_cancelled.set(operation)
        try:
            super().__init__(settings=settings)
            check_operation_cancelled()
        except BaseException:
            for session in self._bounded_sessions:
                session.close()
            raise
        finally:
            _operation_cancelled.reset(token)

    def close(self) -> None:
        try:
            super().close()
        finally:
            for session in self._bounded_sessions:
                session.close()

    def get_user_identity(self):
        # Client.__init__ calls this before its first network request.
        self._bounded_sessions.add(_bound_session(self._server))
        return super().get_user_identity()

    def _validate_tenant_database(self, tenant: str, database: str) -> None:
        # The pinned HTTP admin client can own a separate System/session.
        self._bounded_sessions.add(_bound_session(cast(AdminClient, self._admin_client)._server))
        super()._validate_tenant_database(tenant, database)

    def is_healthy(self) -> bool:
        return all(session.is_healthy() for session in self._bounded_sessions)


def create_http_client(host: str, port: int, settings: Settings) -> _Client:
    settings.chroma_api_impl = 'chromadb.api.fastapi.FastAPI'
    settings.chroma_server_host = host
    settings.chroma_server_http_port = port
    return _Client(settings)
