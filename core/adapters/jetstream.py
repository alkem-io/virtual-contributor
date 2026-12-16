"""Admit worker input through Core and confirm JetStream completions before ack."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from html import unescape
from collections.abc import Awaitable, Callable
from typing import Any
from contextlib import suppress
from uuid import UUID

import httpx
import nats
from nats.aio.client import Client as NATSClient
from nats.aio.msg import Msg
from nats.errors import Error as NATSError
from nats.errors import TimeoutError as NATSTimeout
from nats.js.api import ConsumerConfig

from core.adapters.index_versions import (
    CLEANUP_INTERVAL, GUIDANCE_GROUP, IndexVersions, ObsoleteCommand, Superseded, VersionScope,
    event_sources, generation_names,
)
from core.events.input import Input
from core.events.ingestion import CoreSpaceIngestion, CoreWebsiteBatchIngestion, CoreWebsiteIngestion
from core.events.response import Response, Source
from core.failure_reason import (
    CoreUnavailableError, FAILURE_REASONS, IncompleteResponseError, classify_failure_reason,
)

logger = logging.getLogger(__name__)
MAX_INGESTION_BYTES = 16 * 1024 * 1024
CORE_ADMISSION_SECONDS = 30
COMPLETION_SUBJECT = "alkemio.ai.engine.completion"
SHUTDOWN_GRACE_SECONDS = 30
DELIVERY_RENEW_SECONDS = 10
DELIVERY_CONFIRM_SECONDS = 5
REFERENCE_ORIGIN = r"https://(?:alkem\.io|welcome\.alkem\.io|www\.alkemio\.org)"


def _envelope_uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise ValueError("invocation envelope UUID must be a string")
    return UUID(value)


def _reference_identity(value: str | None) -> str:
    return unicodedata.normalize("NFC", " ".join(unescape(value or "").split())).casefold()


def _plain_reference_title(source: Source, *, attached: bool) -> str:
    title = unescape(source.title or "")
    identifiers = {_reference_identity(value) for value in (source.document_id, source.uri, source.source)}
    if _reference_identity(title) in identifiers:
        return ""
    # Preserve comparisons and numeric labels as visible punctuation without
    # passing literal tag delimiters through either chat renderer.
    title = re.sub(r"<(?=[0-9 ])", "‹", title).replace(">", "›")
    # Check the whole title before truncation so a hidden suffix cannot
    # turn a private path or markup into an apparently safe display label.
    if any(
        unicodedata.category(char)[0] not in "LMNPS" and unicodedata.category(char) != "Zs"
        or char in "<>{}\\*`~"
        for char in title
    ):
        return ""
    title = " ".join(title.split())
    if (
        _has_path_slashes(title, attached=attached)
        or re.search(r"\b(?:api[ _-]?key|token|password|secret|authorization)\s*=", title, re.IGNORECASE)
        or re.fullmatch(r"[=| :_-]+", title)
        or re.search(r"(?<! )@|@(?! )", title)
        or title.startswith(("- ", "+ "))
        or (title.startswith("#") and not re.match(r"#[0-9]+\b", title))
        or re.search(r"\b_|_\b|__", title)
        or re.fullmatch(r"\w+_id", title, re.IGNORECASE)
        or re.search(r"://|\b(?:www\.|(?:urn|mailto|file|data):)", title, re.IGNORECASE)
        or re.search(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", title, re.IGNORECASE)
    ):
        return ""
    if _reference_identity(title) in identifiers:
        return ""
    title = re.sub(r"(?<= )\[([^\[\]]+)\](?!\s*[\[(:])", r"(\1)", title)
    if "[" in title or "]" in title or _reference_identity(title) in identifiers:
        return ""
    return title[:159] + "…" if len(title) > 160 else title


def _has_path_slashes(title: str, *, attached: bool) -> bool:
    if attached:
        # A separate document or approved page establishes that this is a
        # display title. Reject path structure rather than guessing spellings.
        for word in title.replace(" / ", " ").split():
            if "/" in word and (
                word.lstrip("([").startswith(("/", "~/"))
                or any(
                    part.startswith(".") or part.rstrip(".,;:!?").casefold() in {"internal", "private"}
                    for part in re.split(r"[/()\[\]]", word)
                )
            ):
                return True
        return False
    without_display_slashes = re.sub(r"(?<![\w./])[0-9]{4}/[0-9]{2,4}(?![\w./])", "", title).replace(" / ", " ")
    # A display pair can be a pair of words, or two quarter, acronym or
    # numeric labels within a phrase. Reject actual paths and extensions.
    if re.fullmatch(r"[A-Z][a-z]+/[A-Z][a-z]+", title):
        return False
    without_pairs = re.sub(
        r"(?<![\w./])(?:[A-Z]+[0-9]*/[A-Z]+[0-9]*|[0-9]+/[0-9]+)(?![\w./])", "", without_display_slashes,
    )
    # A bare acronym or number pair remains ambiguous with a relative path.
    if re.search(r"\w", without_pairs):
        without_display_slashes = without_pairs
    return "/" in without_display_slashes


def _query_body(response: Response, plugin_type: str) -> str | None:
    answer = response.result
    if plugin_type not in {"expert", "guidance"} or not answer or not answer.strip():
        return answer

    references: list[str] = []
    seen: set[tuple[str, str]] = set()
    labels: set[str] = set()
    sources = response._citation_sources if response._citation_sources is not None else response.sources
    for source in sources:
        locator = next((candidate for candidate in (source.uri, source.source) if candidate and re.fullmatch(
            REFERENCE_ORIGIN + r"(?:[/?#][^\s]*)?", candidate,
        )), "")
        title = _plain_reference_title(source, attached=bool(_reference_identity(source.document_id) or locator))

        url = ""
        if plugin_type == "guidance":
            for candidate in (source.uri, source.source):
                if candidate and len(candidate) <= 512 and re.fullmatch(
                    REFERENCE_ORIGIN + r"(?:/[A-Za-z0-9._/-]*)?",
                    candidate,
                ) and not any(
                    part.startswith(".") or part.casefold() in {"internal", "private"}
                    for part in candidate.split("/")[3:]
                ):
                    url = candidate
                    break
        reference = f"{title} — {url}" if title and url else title or url
        label_key = ("label", url or title.casefold())
        key = label_key
        if plugin_type == "expert" and source.document_id:
            key = ("document", source.document_id)
        elif plugin_type == "guidance" and not url:
            # Two approved pages may have the same title but different query
            # strings. Use the URL only for identity and keep the query private.
            if locator:
                key = ("page", locator)
        if not reference or key in seen:
            continue
        seen.update((key, label_key))
        if not url:
            number = 2
            while reference.casefold() in labels:
                suffix = f" ({number})"
                reference = title[:160 - len(suffix)] + suffix
                number += 1
            labels.add(reference.casefold())
        references.append(reference)
        if len(references) == 10:
            break
    return answer + "\n\nSources:\n" + "\n".join(references) if references else answer


class JetStreamEngine:
    def __init__(self, nats_url: str, core_url: str, timeout: int, plugin_type: str = "generic") -> None:
        self.plugin_type = plugin_type
        suffix = "openai_assistant" if plugin_type == "openai-assistant" else plugin_type
        self.ingestion = plugin_type in {"ingest-space", "ingest-website"}
        self.command = f"ai.ingest.{plugin_type.removeprefix('ingest-')}" if self.ingestion else f"ai.invoke.{suffix}"
        self.nats_url = nats_url
        self.core_url = core_url.rstrip("/")
        self.timeout = timeout
        self.connection: NATSClient | None = None
        self.worker: asyncio.Task[None] | None = None
        self.stopping = False
        self.delivering = False
        self._delivery_task: asyncio.Task[None] | None = None
        self._delivery_lost: asyncio.Event | None = None
        self.index_versions: IndexVersions | None = None
        self._cleanup_task: asyncio.Task[None] | None = None

    def _lose_delivery(self) -> None:
        if self._delivery_lost is None or self._delivery_lost.is_set():
            return
        self._delivery_lost.set()
        if self._delivery_task is not None and not self._delivery_task.done():
            self._delivery_task.cancel()

    async def start(self, handle: Callable[[Any], Awaitable[Any]]) -> None:
        async def disconnected() -> None:
            self._lose_delivery()

        self.connection = await nats.connect(
            self.nats_url, max_reconnect_attempts=-1, disconnected_cb=disconnected,
        )
        try:
            self.index_versions = await IndexVersions.open(self.connection.jetstream())
            consumer = await self.connection.jetstream().pull_subscribe(
                f"alkemio.{self.command}.*", stream="ALKEMIO", durable=f"vc-engine-{self.plugin_type}",
                config=ConsumerConfig(ack_wait=30, max_ack_pending=1),
            )
        except Exception:
            await self.connection.close()
            raise

        async def pull() -> None:
            while not self.stopping:
                try:
                    messages = await consumer.fetch(1, timeout=1)
                    for message in messages:
                        self.delivering = True
                        try:
                            # A cancelled h2c stream can keep its peer running on
                            # a pooled connection. One admission owns one session.
                            async with httpx.AsyncClient(http1=False, http2=True, timeout=10, trust_env=False) as client:
                                await self.deliver(client, message, handle)
                        finally:
                            self.delivering = False
                except NATSTimeout:
                    continue
                except NATSError:
                    logger.warning("VC JetStream delivery interrupted")
                    await asyncio.sleep(1)

        async def cleanup() -> None:
            while not self.stopping:
                assert self.index_versions is not None
                await self.index_versions.sweep()
                await asyncio.sleep(CLEANUP_INTERVAL)

        if self.plugin_type == "ingest-space":
            self._cleanup_task = asyncio.create_task(cleanup())
        self.worker = asyncio.create_task(pull())

    def is_connected(self) -> bool:
        return bool(self.connection and self.connection.is_connected and self.worker and not self.worker.done())

    async def close(self) -> None:
        self.stopping = True
        try:
            worker = self.worker
            if worker is not None:
                if self.delivering:
                    await asyncio.wait({worker}, timeout=SHUTDOWN_GRACE_SECONDS)
                if not worker.done():
                    worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
        finally:
            if self._cleanup_task is not None:
                self._cleanup_task.cancel()
                await asyncio.gather(self._cleanup_task, return_exceptions=True)
            if self.connection is not None:
                await self.connection.close()

    async def _handle_versioned(
        self, event: Input | CoreSpaceIngestion | CoreWebsiteBatchIngestion, message: Msg,
        handle: Callable[[Any], Awaitable[Any]], require_ownership: Callable[[], None],
    ) -> Any:
        assert self.connection is not None
        if self.index_versions is None:
            self.index_versions = await IndexVersions.open(self.connection.jetstream())
        versions = self.index_versions
        logicals = event_sources(event)
        if isinstance(event, Input):
            async with versions.read_scope(logicals, self.timeout, event.knowledge_revision):
                return await asyncio.wait_for(handle(event), timeout=self.timeout)

        metadata = message.metadata
        if metadata.stream != "ALKEMIO":
            raise ValueError("unexpected ingestion stream")
        order = (metadata.sequence.stream, metadata.num_delivered)
        logical = GUIDANCE_GROUP if isinstance(event, CoreWebsiteBatchIngestion) else logicals[0]
        claim = await versions.claim(logical, order, self.timeout)
        require_ownership()
        try:
            async with VersionScope(versions, generation_names(logicals, claim.generation), writable=True):
                if isinstance(event, CoreWebsiteBatchIngestion):
                    async with asyncio.timeout(self.timeout):
                        for url in event.base_urls:
                            child = CoreWebsiteIngestion.model_validate({
                                "personaId": event.persona_id, "purpose": event.purpose,
                                "type": event.type, "baseUrl": url,
                            })
                            result = await handle(child)
                            if result.result != "success":
                                break
                else:
                    result = await asyncio.wait_for(handle(event), timeout=self.timeout)
        except Exception:
            await versions.abandon(claim)
            raise
        require_ownership()
        if result.result != "success":
            await versions.abandon(claim)
        else:
            # Publication is the commit point. A timed-out CAS is indeterminate:
            # leave its generation alone for authoritative cleanup to resolve.
            await versions.activate(
                claim, event.knowledge_revision if isinstance(event, CoreSpaceIngestion) else None,
            )
        require_ownership()
        return result

    async def deliver(
        self, client: httpx.AsyncClient, message: Msg, handle: Callable[[Any], Awaitable[Any]],
    ) -> None:
        lost = asyncio.Event()
        self._delivery_lost = lost

        def require_ownership() -> None:
            if lost.is_set() or (self.connection is not None and not self.connection.is_connected):
                self._lose_delivery()
                raise asyncio.CancelledError

        async def keep_delivery_active() -> None:
            try:
                while True:
                    await asyncio.sleep(DELIVERY_RENEW_SECONDS)
                    require_ownership()
                    # Publishing +WPI can merely buffer in the client. A bounded
                    # PING/PONG confirms that the renewal reached the server.
                    async with asyncio.timeout(DELIVERY_CONFIRM_SECONDS):
                        await message.in_progress()
                        assert self.connection is not None
                        await self.connection.flush(timeout=DELIVERY_CONFIRM_SECONDS)
            except Exception as exc:
                logger.warning("VC delivery renewal unconfirmed: %s", type(exc).__name__)
                self._lose_delivery()

        work = asyncio.create_task(self._deliver(client, message, handle, require_ownership))
        self._delivery_task = work
        progress = asyncio.create_task(keep_delivery_active())
        try:
            await work
        except asyncio.CancelledError:
            if not lost.is_set():
                raise
        finally:
            progress.cancel()
            await asyncio.gather(progress, return_exceptions=True)
            self._delivery_task = None
            self._delivery_lost = None

    async def _deliver(
        self, client: httpx.AsyncClient, message: Msg, handle: Callable[[Any], Awaitable[Any]],
        require_ownership: Callable[[], None],
    ) -> None:
        require_ownership()
        try:
            envelope = json.loads(message.data)
            payload = envelope["payload"]
            invocation = _envelope_uuid(payload["invocation_id"])
            source_key = "agent_id" if self.ingestion else "message_id"
            source = _envelope_uuid(payload[source_key])
            aggregate = source if self.ingestion else _envelope_uuid(payload["room_id"])
            if envelope["v"] != 1 or envelope["kind"] != self.command or _envelope_uuid(envelope["aggregate_id"]) != aggregate:
                raise ValueError("unexpected invocation envelope")
        except (KeyError, TypeError, ValueError):
            logger.warning("Invalid VC invocation envelope")
            require_ownership()
            await message.term()
            return

        event: Input | CoreSpaceIngestion | CoreWebsiteBatchIngestion | None = None
        try:
            endpoint = "ingestions" if self.ingestion else "invocations"
            async with asyncio.timeout(CORE_ADMISSION_SECONDS):
                async with client.stream(
                    "GET", f"{self.core_url}/internal/ai/{endpoint}/{invocation}",
                    params={source_key: str(source)},
                ) as admitted:
                    if admitted.status_code != 404:
                        admitted.raise_for_status()
                        content = bytearray()
                        if self.ingestion:
                            async for chunk in admitted.aiter_bytes():
                                if len(content) + len(chunk) > MAX_INGESTION_BYTES:
                                    raise ValueError("ingestion snapshot exceeds byte limit")
                                content.extend(chunk)
                        else:
                            content.extend(await admitted.aread())
            if admitted.status_code == 404:
                require_ownership()
                await message.ack_sync()
                return
            if self.ingestion:
                model = CoreSpaceIngestion if self.plugin_type == "ingest-space" else CoreWebsiteBatchIngestion
                event = model.model_validate_json(content)
            else:
                event = Input.model_validate_json(content)
                if event.engine != self.plugin_type or event.operation != "query" or len(event.history) > 20:
                    raise ValueError("input does not match query worker")
        except (httpx.HTTPError, TimeoutError):
            require_ownership()
            attempt = message.metadata.num_delivered
            reason = classify_failure_reason(CoreUnavailableError())
            if attempt < 5:
                logger.warning("VC worker input unavailable", extra={"reason": reason})
                await message.nak(delay=2 ** attempt)
                return
            logger.warning("VC worker input retries exhausted", extra={"reason": reason})
        except ValueError:
            logger.warning("Invalid VC worker input")
            if not self.ingestion:
                require_ownership()
                await message.term()
                return

        completion = {"v": 1, "invocation_id": str(invocation), source_key: str(source)}
        failure_reason = classify_failure_reason(None)
        try:
            if event is None:
                completion["failed"] = True
                failure_reason = classify_failure_reason(CoreUnavailableError())
            else:
                require_ownership()
                result = await self._handle_versioned(event, message, handle, require_ownership)
                if self.ingestion:
                    failed = result.result != "success"
                    completion["failed"] = failed
                    if failed:
                        stored = getattr(result, "_failure_reason", None)
                        failure_reason = (
                            stored if type(stored) is str and stored in FAILURE_REASONS
                            else classify_failure_reason(None)
                        )
                else:
                    failed = not (result.result or "").strip()
                    completion.update(
                        body=_query_body(result, self.plugin_type), external_ref=result.thread_id,
                        failed=failed,
                    )
                    if failed:
                        failure_reason = classify_failure_reason(IncompleteResponseError())
                if completion.get("failed"):
                    logger.warning("VC engine result failed", extra={
                        "correlation_id": str(invocation), "reason": failure_reason,
                    })
        except ObsoleteCommand as exc:
            # Core admitted this job, even though a later job fenced its source.
            completion["failed"] = True
            logger.warning("VC engine result failed", extra={
                "correlation_id": str(invocation),
                "reason": classify_failure_reason(exc),
            })
        except Superseded:
            # A newer attempt of this same message owns its acknowledgement.
            logger.warning("VC index delivery superseded")
            return
        except NATSError:
            logger.warning("VC index ownership unavailable")
            require_ownership()
            await message.nak(delay=2)
            return
        except Exception as exc:
            logger.warning(
                "VC engine invocation failed: %s", type(exc).__name__,
                extra={"reason": classify_failure_reason(exc)},
            )
            completion["failed"] = True

        assert self.connection is not None
        try:
            require_ownership()
            await self.connection.jetstream().publish(
                "alkemio.ai.ingest.completion" if self.ingestion else COMPLETION_SUBJECT,
                json.dumps(completion).encode(),
            )
        except NATSError:
            logger.warning("VC completion could not be confirmed by JetStream")
            require_ownership()
            await message.nak(delay=2)
            return
        require_ownership()
        await message.ack_sync()
