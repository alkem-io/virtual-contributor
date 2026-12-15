"""OpenAI Responses on Phoenix and Assistants on legacy RabbitMQ."""

from __future__ import annotations

import logging

from core.adapters.openai_assistant import OpenAIAssistantAdapter
from core.events.input import Input
from core.events.response import Response
from plugins.openai_assistant.utils import strip_citations

logger = logging.getLogger(__name__)


class OpenAIAssistantPlugin:
    """Use local Responses history or the existing remote-thread transport."""

    name = "openai-assistant"
    event_type = Input

    def __init__(self, openai_assistant: OpenAIAssistantAdapter, *, responses_api: bool = False) -> None:
        self._assistant = openai_assistant
        self._responses_api = responses_api

    async def startup(self) -> None:
        logger.info("OpenAIAssistantPlugin started")

    async def shutdown(self) -> None:
        logger.info("OpenAIAssistantPlugin stopped")

    async def handle(self, event: Input, **ports) -> Response:
        if self._responses_api:
            return Response(result=await self._assistant.respond(event))
        if not event.external_config or not event.external_config.api_key:
            return Response(result="Error: Missing API key in externalConfig")
        if not event.external_config.assistant_id:
            return Response(result="Error: Missing assistantId in externalConfig")

        api_key = event.external_config.api_key
        assistant_id = event.external_config.assistant_id
        client = self._assistant.create_client(api_key)

        # Resume or create thread
        thread_id = None
        if event.external_metadata and event.external_metadata.thread_id:
            thread_id = event.external_metadata.thread_id
            await self._assistant.add_message(client, thread_id, event.message)
        else:
            thread = await self._assistant.create_thread(client, event.message)
            thread_id = thread.id

        # Run and poll
        answer = await self._assistant.run_and_poll(
            client=client,
            thread_id=thread_id,
            assistant_id=assistant_id,
        )

        return Response(
            result=strip_citations(answer),
            thread_id=thread_id,
        )
