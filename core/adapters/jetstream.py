"""Phoenix's generic VC gets invocation data from Core and returns a JetStream completion."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from uuid import UUID

import httpx
import nats
from nats.aio.client import Client as NATSClient
from nats.aio.msg import Msg
from nats.errors import Error as NATSError
from nats.errors import TimeoutError as NATSTimeout
from nats.js.api import ConsumerConfig

from core.events.input import Input
from core.events.response import Response

logger = logging.getLogger(__name__)
COMMAND = "ai.invoke.generic"
COMPLETION_SUBJECT = "alkemio.ai.engine.completion"
SHUTDOWN_GRACE_SECONDS = 30


def _envelope_uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise ValueError("invocation envelope UUID must be a string")
    return UUID(value)


class JetStreamEngine:
    def __init__(self, nats_url: str, core_url: str, timeout: int) -> None:
        self.nats_url = nats_url
        self.core_url = core_url.rstrip("/")
        self.timeout = timeout
        self.connection: NATSClient | None = None
        self.worker: asyncio.Task[None] | None = None
        self.stopping = False
        self.delivering = False

    async def start(self, handle: Callable[[Input], Awaitable[Response]]) -> None:
        self.connection = await nats.connect(self.nats_url, max_reconnect_attempts=-1)
        try:
            consumer = await self.connection.jetstream().pull_subscribe(
                f"alkemio.{COMMAND}.*", stream="ALKEMIO", durable="vc-engine-generic",
                config=ConsumerConfig(ack_wait=30, max_ack_pending=1),
            )
        except Exception:
            await self.connection.close()
            raise

        async def pull() -> None:
            async with httpx.AsyncClient(http1=False, http2=True, timeout=10, trust_env=False) as client:
                while not self.stopping:
                    try:
                        messages = await consumer.fetch(1, timeout=1)
                        for message in messages:
                            self.delivering = True
                            try:
                                await self.deliver(client, message, handle)
                            finally:
                                self.delivering = False
                    except NATSTimeout:
                        continue
                    except NATSError:
                        logger.warning("VC JetStream delivery interrupted")
                        await asyncio.sleep(1)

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
                    await asyncio.wait({worker}, timeout=5)
                with suppress(asyncio.CancelledError):
                    if worker.done():
                        worker.result()
        finally:
            if self.connection is not None:
                await self.connection.close()

    async def deliver(
        self, client: httpx.AsyncClient, message: Msg, handle: Callable[[Input], Awaitable[Response]],
    ) -> None:
        try:
            envelope = json.loads(message.data)
            payload = envelope["payload"]
            invocation = _envelope_uuid(payload["invocation_id"])
            source = _envelope_uuid(payload["message_id"])
            room = _envelope_uuid(payload["room_id"])
            if envelope["v"] != 1 or envelope["kind"] != COMMAND or _envelope_uuid(envelope["aggregate_id"]) != room:
                raise ValueError("unexpected invocation envelope")
        except (KeyError, TypeError, ValueError):
            logger.warning("Invalid VC invocation envelope")
            await message.term()
            return

        try:
            admitted = await client.get(f"{self.core_url}/internal/ai/invocations/{invocation}", params={"message_id": str(source)})
            if admitted.status_code == 404:
                await message.ack_sync()
                return
            admitted.raise_for_status()
            event = Input.model_validate_json(admitted.content)
        except (httpx.HTTPError, ValueError):
            logger.warning("VC invocation input unavailable")
            await message.nak(delay=2)
            return

        async def keep_delivery_active() -> None:
            while True:
                await asyncio.sleep(10)
                await message.in_progress()

        progress = asyncio.create_task(keep_delivery_active())
        try:
            completion = {"v": 1, "invocation_id": str(invocation), "message_id": str(source)}
            try:
                result = await asyncio.wait_for(handle(event), timeout=self.timeout)
                completion.update(body=result.result, external_ref=result.thread_id, failed=not (result.result or "").strip())
            except Exception as exc:
                logger.warning("VC engine invocation failed: %s", type(exc).__name__)
                completion["failed"] = True

            assert self.connection is not None
            try:
                await self.connection.jetstream().publish(COMPLETION_SUBJECT, json.dumps(completion).encode())
            except NATSError:
                logger.warning("VC completion could not be confirmed by JetStream")
                await message.nak(delay=2)
                return
            await message.ack_sync()
        finally:
            progress.cancel()
            with suppress(asyncio.CancelledError, NATSError):
                await progress
