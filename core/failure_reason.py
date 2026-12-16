"""Closed reason vocabulary for JetStream worker failure diagnostics."""

from __future__ import annotations

import asyncio
import json

from pydantic import ValidationError

from core.ports.embeddings import EmbeddingError

FAILURE_REASONS = frozenset({
    "provider_auth",
    "provider_rate_limit",
    "provider_error",
    "timeout",
    "configuration",
    "knowledge_unavailable",
    "core_unavailable",
    "internal",
})


class ConfigurationError(ValueError):
    """A required setting or configuration value is missing or invalid."""


class KnowledgeUnavailableError(ValueError, RuntimeError):
    """Selected knowledge is missing, stale, or could not be retrieved."""


class CoreUnavailableError(ConnectionError):
    """The admitted input could not be read from Core."""


class IncompleteResponseError(RuntimeError):
    """A provider returned an empty or incomplete response."""


def _http_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if type(status) is int:
        return status
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if type(status) is int else None


def _provider_exception(exc: BaseException) -> tuple[bool, bool]:
    """Return (is_provider_error, is_timeout) from exception types only."""
    try:
        import openai
    except ImportError:  # pragma: no cover - dependency is installed
        openai = None  # type: ignore[assignment]
    if openai is not None and isinstance(exc, openai.APIError):
        return True, isinstance(exc, openai.APITimeoutError)
    try:
        import anthropic
    except ImportError:  # pragma: no cover - dependency is installed
        anthropic = None  # type: ignore[assignment]
    if anthropic is not None and isinstance(exc, anthropic.APIError):
        return True, isinstance(exc, anthropic.APITimeoutError)
    return False, False


def _is_timeout(exc: BaseException) -> bool:
    import httpx

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return True
    try:
        from core.domain.pipeline.engine import StoreDeadlineExceeded
    except ImportError:  # pragma: no cover - module is always importable
        return False
    return isinstance(exc, StoreDeadlineExceeded)


def classify_failure_reason(exc: BaseException | None) -> str:
    """Map an exception to the closed diagnostic reason vocabulary.

    Only exception types and HTTP status codes are inspected; no exception
    message, provider body or request content can influence the result.
    """
    if exc is None:
        return "internal"
    if isinstance(exc, CoreUnavailableError):
        return "core_unavailable"
    if isinstance(exc, (EmbeddingError, KnowledgeUnavailableError)):
        return "knowledge_unavailable"
    if isinstance(exc, (ConfigurationError, ValidationError)):
        return "configuration"
    if isinstance(exc, IncompleteResponseError):
        return "provider_error"

    provider_error, provider_timeout = _provider_exception(exc)
    if provider_timeout or _is_timeout(exc):
        return "timeout"

    try:
        import httpx
    except ImportError:  # pragma: no cover - dependency is installed
        httpx = None  # type: ignore[assignment]

    status = _http_status(exc)
    if status in (401, 403):
        return "provider_auth"
    if status == 429:
        return "provider_rate_limit"
    if status is not None and 400 <= status < 600:
        return "provider_error"

    try:
        import openai
    except ImportError:  # pragma: no cover - dependency is installed
        openai = None  # type: ignore[assignment]
    if openai is not None and isinstance(
        exc, (openai.AuthenticationError, openai.PermissionDeniedError),
    ):
        return "provider_auth"
    if openai is not None and isinstance(exc, openai.RateLimitError):
        return "provider_rate_limit"
    try:
        import anthropic
    except ImportError:  # pragma: no cover - dependency is installed
        anthropic = None  # type: ignore[assignment]
    if anthropic is not None and isinstance(
        exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError),
    ):
        return "provider_auth"
    if anthropic is not None and isinstance(exc, anthropic.RateLimitError):
        return "provider_rate_limit"

    if provider_error:
        return "provider_error"
    if isinstance(exc, (ConnectionError, json.JSONDecodeError)):
        return "provider_error"
    if httpx is not None and isinstance(exc, httpx.RequestError):
        return "provider_error"
    return "internal"


def knowledge_failure(exc: BaseException) -> BaseException:
    """Return the cause to raise for a Phoenix retrieval failure."""
    if isinstance(
        exc,
        (EmbeddingError, KnowledgeUnavailableError, TimeoutError, asyncio.TimeoutError),
    ) or _is_timeout(exc):
        return exc
    return KnowledgeUnavailableError(*exc.args)


