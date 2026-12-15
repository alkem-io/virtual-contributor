"""Libra Flow executes the saved graph using the unified graph runtime."""

from core.domain.prompt_graph import PromptGraphConfigError
from core.events.input import Input
from core.events.response import Response
from plugins.generic.plugin import GenericPlugin


class LibraFlowPlugin(GenericPlugin):
    name = "libra-flow"

    async def handle(self, event: Input, **ports) -> Response:
        if not event.prompt_graph:
            raise PromptGraphConfigError("libra-flow requires a saved promptGraph")
        return await self._handle_with_graph(event)
