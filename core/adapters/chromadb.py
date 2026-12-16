from __future__ import annotations

import asyncio
import contextvars
import logging
import json
import re
import threading
from contextlib import asynccontextmanager
from typing import Any, Protocol, cast

import chromadb
import httpx
from chromadb.config import Settings

from core.adapters.chroma_http import (
    Operation, OperationTimeout, _operation_cancelled, check_operation_cancelled,
    create_http_client, submit_sync,
)
from core.adapters.index_versions import resolve_collection
from core.ports.knowledge_store import GetResult, QueryResult

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
BASE_DELAY = 1.0


def _retry_delay(exc: Exception, attempt: int, max_retries: int, redact_errors: bool) -> float | None:
    # Validation is deterministic; a truncated JSON response is retryable.
    detail = type(exc).__name__ if redact_errors else exc
    if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
        logger.warning("ChromaDB rejected the call (not retrying): %s", detail)
        raise exc
    if attempt < max_retries - 1:
        logger.warning("ChromaDB attempt %d failed, retrying: %s", attempt + 1, detail)
        return BASE_DELAY * (2 ** attempt)
    return None


class EmbedFn(Protocol):
    """Minimal protocol for an async embed function."""
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, texts: list[str]) -> list[list[float]]: ...


class ChromaDBAdapter:
    """ChromaDB knowledge store adapter behind KnowledgeStorePort."""

    def __init__(
        self,
        host: str,
        port: int = 8765,
        credentials: str | None = None,
        embeddings: EmbedFn | None = None,
        distance_fn: str = "cosine",
        defer_connect_errors: bool = False,
    ) -> None:
        settings = chromadb.config.Settings()
        if credentials:
            settings = chromadb.config.Settings(
                chroma_client_auth_provider="chromadb.auth.token_authn.TokenAuthClientProvider",
                chroma_client_auth_credentials=credentials,
            )
        self._connect_args: tuple[str, int, Settings] | None = None
        self._connect_lock = threading.Lock()
        try:
            self._client = self._create_client(host, port, settings)
        except (ValueError, OSError, httpx.HTTPError):
            if not defer_connect_errors:
                raise
            self._client = None
            self._connect_args = (host, port, settings)
        self._embeddings = embeddings
        self._distance_fn = distance_fn
        self._query_embedding_cache: contextvars.ContextVar[dict[tuple[str, ...], asyncio.Task[list[list[float]]] | list[list[float]]] | None] = contextvars.ContextVar(
            "chroma_query_embedding_cache", default=None,
        )

    def _ensure_client(self):
        if self._client is not None:
            return self._client
        with self._connect_lock:
            if self._client is not None:
                return self._client
            if self._connect_args is None:
                raise RuntimeError("ChromaDBAdapter client is closed")
            host, port, settings = self._connect_args
            self._client = self._create_client(host, port, settings)
            self._connect_args = None
            return self._client

    @staticmethod
    def _create_client(host: str, port: int, settings: Settings):
        return create_http_client(host, port, settings)

    def close(self) -> None:
        self._connect_args = None
        if self._client is not None:
            self._client.close()

    def is_healthy(self) -> bool:
        return self._client is not None and self._client.is_healthy()

    @asynccontextmanager
    async def query_embedding_scope(self):
        """Reuse successful exact query vectors only inside this task scope."""
        cache: dict[tuple[str, ...], asyncio.Task[list[list[float]]] | list[list[float]]] = {}
        token = self._query_embedding_cache.set(cache)
        try:
            yield
        finally:
            live = [value for value in cache.values() if isinstance(value, asyncio.Task)]
            for task in live:
                if not task.done():
                    task.cancel()
            if live:
                # This also retrieves terminal exceptions, including a task
                # which completed between collection and cancellation.
                await asyncio.gather(*live, return_exceptions=True)
            # A provider task owns cache publication while the scope exists;
            # after every owned task has settled this request owns no state.
            cache.clear()
            self._query_embedding_cache.reset(token)

    async def _embed_query(self, query_texts: list[str]) -> list[list[float]]:
        if self._embeddings is None:
            raise ValueError("ChromaDBAdapter requires an embeddings provider when embedding_function=None")
        key = tuple(query_texts)
        cache_var = getattr(self, "_query_embedding_cache", None)
        cache = cache_var.get() if cache_var is not None else None
        if cache is None:
            return await self._embeddings.embed_query(query_texts)
        existing = cache.get(key)
        if isinstance(existing, list):
            return existing
        if isinstance(existing, asyncio.Task):
            return await asyncio.shield(existing)

        # Installing the task happens without an await, making this a genuine
        # request-local single flight for the concurrently launched hybrid
        # arms. Shielding prevents one cancelled waiter cancelling the shared
        # provider submission.
        task = asyncio.create_task(self._embeddings.embed_query(query_texts))
        cache[key] = task

        def _complete_provider_task(completed: asyncio.Task[list[list[float]]]) -> None:
            """Publish success or evict failure; waiters never own either."""
            if cache.get(key) is task:
                if completed.cancelled():
                    cache.pop(key, None)
                    return
                try:
                    vectors = completed.result()
                except Exception:
                    # Calling result() consumes a terminal exception even when
                    # every waiter was cancelled before it finished.
                    cache.pop(key, None)
                else:
                    cache[key] = vectors

        task.add_done_callback(_complete_provider_task)
        return await asyncio.shield(task)

    async def query(
        self,
        collection: str,
        query_texts: list[str],
        n_results: int = 10,
        where: dict | None = None,
    ) -> QueryResult:
        resolved = resolve_collection(self, collection)
        if resolved is None:
            return QueryResult(documents=[[]], metadatas=[[]], distances=[[]], ids=[[]])
        collection = resolved
        query_embeddings = await self._embed_query(query_texts)

        def _query():
            client = self._ensure_client()
            col = client.get_or_create_collection(
                collection,
                embedding_function=None,
                metadata={"hnsw:space": self._distance_fn},
            )
            kwargs: dict[str, Any] = {
                "query_embeddings": query_embeddings,
                "n_results": n_results,
            }
            if where is not None:
                kwargs["where"] = where
            results = col.query(**kwargs)
            return QueryResult(
                documents=results.get("documents", []),
                metadatas=results.get("metadatas", []),
                distances=results.get("distances") or [],
                ids=results.get("ids", []),
            )

        return await self._retry(_query, redact_errors=where is not None)

    @staticmethod
    def _document_predicate(terms: list[str]) -> dict:
        """Build a case-insensitive literal-match predicate over document text.

        ``$regex`` rather than ``$contains``: the latter is case-sensitive, so
        a member asking about "traefik" would not match a passage saying
        "Traefik" — silently failing at exactly the exact-name matching this
        arm exists to provide.

        Every term is escaped. A member's query is text, not a pattern: left
        raw, punctuation like ``C++`` changes what matches, and an unbalanced
        bracket is rejected by the store outright, so a member's own question
        would error their own search.

        A single term uses the bare form — the store rejects a one-element
        ``$or``.
        """
        predicates = [
            {"$regex": f"(?i){re.escape(term)}"} for term in terms
        ]
        if len(predicates) == 1:
            return predicates[0]
        return {"$or": predicates}

    async def query_lexical(
        self,
        collection: str,
        terms: list[str],
        n_results: int = 10,
        where: dict | None = None,
    ) -> QueryResult:
        resolved = resolve_collection(self, collection)
        if resolved is None:
            return QueryResult(documents=[[]], metadatas=[[]], distances=[[]], ids=[[]])
        collection = resolved
        if not terms:
            # Nothing to match literally — say so without troubling the store.
            return QueryResult(documents=[[]], metadatas=[[]], distances=[[]], ids=[[]])

        # The store has no text-only query: a vector is still required, and the
        # document predicate narrows the candidates it ranks.
        query_embeddings = await self._embed_query([" ".join(terms)])
        where_document = self._document_predicate(terms)

        def _query():
            client = self._ensure_client()
            col = client.get_or_create_collection(
                collection,
                embedding_function=None,
                metadata={"hnsw:space": self._distance_fn},
            )
            kwargs: dict = dict(
                query_embeddings=query_embeddings,
                n_results=n_results,
                where_document=where_document,
            )
            # The metadata filter applies to BOTH arms: without it the
            # lexical arm resurfaces exactly the entries — summaries — that
            # the dense arm's filter excludes, and fusion re-admits them.
            if where is not None:
                kwargs["where"] = where
            results = col.query(**kwargs)
            ids = results.get("ids", []) or [[]]
            # Matching is a yes/no, so there is no lexical distance to report.
            # None rather than 0.0: a fabricated zero would read downstream as
            # a perfect semantic match.
            distances: list[list[float | None]] = [
                [None] * len(row) for row in ids
            ]
            return QueryResult(
                documents=results.get("documents", []) or [[]],
                metadatas=results.get("metadatas", []) or [[]],
                distances=distances,
                ids=ids,
            )

        # Redacted: this call carries the member's own search terms in
        # ``where_document``, and the store echoes the whole filter back in its
        # validation errors. An unredacted retry warning would write those terms
        # to the log, going around the redaction the fusion layer applies when
        # the lexical arm fails.
        return await self._retry(_query, redact_errors=True)

    async def ingest(
        self,
        collection: str,
        documents: list[str],
        metadatas: list[dict],
        ids: list[str],
        embeddings: list[list[float]] | None = None,
    ) -> None:
        collection = cast(str, resolve_collection(self, collection, write=True))
        if embeddings is None:
            raise ValueError(
                "Precomputed embeddings are required when embedding_function=None"
            )

        def _ingest():
            client = self._ensure_client()
            col = client.get_or_create_collection(
                collection,
                embedding_function=None,
                metadata={"hnsw:space": self._distance_fn},
            )
            check_operation_cancelled()
            col.upsert(
                documents=documents,
                metadatas=metadatas,
                ids=ids,
                embeddings=embeddings,
            )

        await self._retry(_ingest, drain_on_cancel=True)

    async def delete_collection(self, collection: str) -> None:
        collection = cast(str, resolve_collection(self, collection, write=True))
        await self._delete_physical_collection(collection)

    async def _delete_physical_collection(self, collection: str) -> None:
        def _delete():
            client = self._ensure_client()
            try:
                client.delete_collection(collection)
            except Exception as exc:
                msg = str(exc).lower()
                if "not found" in msg or "does not exist" in msg:
                    logger.warning("Collection %s not found for deletion, skipping", collection)
                    return
                raise

        await self._retry(_delete, drain_on_cancel=True)

    async def get(
        self,
        collection: str,
        ids: list[str] | None = None,
        where: dict | None = None,
        include: list[str] | None = None,
    ) -> GetResult:
        resolved = resolve_collection(self, collection)
        if resolved is None:
            return GetResult(ids=[], documents=[], metadatas=[])
        collection = resolved

        def _get():
            client = self._ensure_client()
            col = client.get_or_create_collection(
                collection,
                embedding_function=None,
                metadata={"hnsw:space": self._distance_fn},
            )
            kwargs: dict = {}
            if ids is not None:
                kwargs["ids"] = ids
            if where is not None:
                kwargs["where"] = where
            if include is not None:
                kwargs["include"] = include
            result = col.get(**kwargs)
            return GetResult(
                ids=result.get("ids", []),
                metadatas=result.get("metadatas"),
                documents=result.get("documents"),
                embeddings=result.get("embeddings"),
            )

        return await self._retry(_get)

    async def delete(
        self,
        collection: str,
        ids: list[str] | None = None,
        where: dict | None = None,
    ) -> None:
        collection = cast(str, resolve_collection(self, collection, write=True))

        def _delete_items():
            client = self._ensure_client()
            try:
                col = client.get_or_create_collection(
                    collection,
                    embedding_function=None,
                    metadata={"hnsw:space": self._distance_fn},
                )
                kwargs: dict = {}
                if ids is not None:
                    kwargs["ids"] = ids
                if where is not None:
                    kwargs["where"] = where
                check_operation_cancelled()
                col.delete(**kwargs)
            except Exception as exc:
                msg = str(exc).lower()
                if "not found" in msg or "does not exist" in msg:
                    return
                raise

        await self._retry(_delete_items, drain_on_cancel=True)

    @staticmethod
    async def _retry(
        fn, max_retries: int = MAX_RETRIES, *, redact_errors: bool = False,
        drain_on_cancel: bool = False,
    ) -> Any:
        """Retry ``fn`` with exponential backoff.

        Mutations set ``drain_on_cancel`` to keep refreshes serialized until
        the synchronous write settles or its hard deadline expires. Reads
        allow cancellation immediately. The budget includes retries and backoff.

        ``redact_errors`` logs only the exception's type, for operations whose
        arguments are derived from a member's query. The exception itself is
        still raised unchanged — the caller decides what to do with it; only
        what this adapter *writes to the log* is narrowed.
        """
        cancelled = Operation()

        def invoke():
            token = _operation_cancelled.set(cancelled)
            try:
                check_operation_cancelled()
                result = fn()
                check_operation_cancelled()
                return result
            finally:
                _operation_cancelled.reset(token)

        def consume_result(task: asyncio.Future) -> None:
            if not task.cancelled():
                task.exception()

        last_exc: Exception | None = None
        for attempt in range(max_retries):
            try:
                cancelled.remaining()
                operation = asyncio.wrap_future(submit_sync(invoke))
                operation.add_done_callback(consume_result)
                try:
                    done, _ = await asyncio.wait({operation}, timeout=cancelled.remaining())
                    if not done:
                        cancelled.interrupt()
                        raise OperationTimeout("Chroma operation deadline exceeded")
                    cancelled.remaining()
                    return operation.result()
                except asyncio.CancelledError:
                    cancelled.set()
                    if not drain_on_cancel:
                        cancelled.interrupt()
                        raise
                    # Preserve ownership of an admitted mutation through repeated
                    # cancellation, but never beyond its original hard deadline.
                    while not operation.done():
                        try:
                            done, _ = await asyncio.wait({operation}, timeout=cancelled.remaining())
                            if not done:
                                cancelled.interrupt()
                                break
                        except asyncio.CancelledError:
                            continue
                        except OperationTimeout:
                            break
                    raise
            except OperationTimeout:
                raise
            except Exception as exc:
                last_exc = exc
                delay = _retry_delay(exc, attempt, max_retries, redact_errors)
                if delay is not None:
                    remaining = cancelled.remaining()
                    await asyncio.sleep(min(delay, remaining))
                    cancelled.remaining()
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Retry called with max_retries=0")

    @staticmethod
    def combine_query_results(*results: QueryResult) -> QueryResult:
        """Merge multiple query results into one."""
        combined = QueryResult(documents=[], metadatas=[], distances=[], ids=[])
        for r in results:
            combined.documents.extend(r.documents)
            combined.metadatas.extend(r.metadatas)
            combined.distances.extend(r.distances)
            combined.ids.extend(r.ids)
        return combined


class LegacyChromaDBAdapter(ChromaDBAdapter):
    """Built-in RabbitMQ store with the original synchronous client behavior."""

    @staticmethod
    def _create_client(host: str, port: int, settings: Settings):
        return chromadb.HttpClient(host=host, port=port, settings=settings)

    @staticmethod
    async def _retry(
        fn, max_retries: int = MAX_RETRIES, *, redact_errors: bool = False,
        drain_on_cancel: bool = False,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            try:
                return await asyncio.to_thread(fn)
            except Exception as exc:
                last_exc = exc
                delay = _retry_delay(exc, attempt, max_retries, redact_errors)
                if delay is not None:
                    await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Retry called with max_retries=0")
