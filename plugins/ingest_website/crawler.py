"""Recursive web crawler with domain boundary enforcement."""

from __future__ import annotations

import logging
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from plugins.url_guard import RefusalCategory, check_destination, guarded_fetch

logger = logging.getLogger(__name__)

# File extensions to skip (65+ extensions)
SKIP_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".rar", ".7z",
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".bmp", ".webp", ".ico",
    ".mp3", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".wav",
    ".exe", ".msi", ".dmg", ".deb", ".rpm",
    ".css", ".js", ".json", ".xml", ".csv",
    ".woff", ".woff2", ".ttf", ".eot",
    ".iso", ".img", ".bin",
    ".odt", ".ods", ".odp", ".rtf", ".txt",
    ".apk", ".ipa",
    ".sql", ".db", ".sqlite",
    ".log", ".bak", ".tmp",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf",
    ".sh", ".bash", ".ps1", ".bat", ".cmd",
    ".py", ".rb", ".java", ".c", ".cpp", ".h", ".go", ".rs",
}


def _normalize_url(url: str) -> str:
    """Normalize URL by removing fragments and trailing slashes."""
    parsed = urlparse(url)
    normalized = parsed._replace(fragment="")
    path = normalized.path.rstrip("/") or "/"
    return normalized._replace(path=path).geturl()


def _site_netloc(netloc: str) -> str:
    """Treat a ``www.`` host as the same site as its apex, preserving userinfo."""
    if "@" in netloc:
        return netloc
    return netloc.removeprefix("www.")


def _is_same_domain(base_url: str, url: str) -> bool:
    """Check if URL belongs to the same site as base."""
    return _site_netloc(urlparse(base_url).netloc) == _site_netloc(urlparse(url).netloc)


def _visit_key(url: str) -> str:
    """Return the normalized URL with the site's ``www.`` alias removed."""
    normalized = _normalize_url(url)
    parsed = urlparse(normalized)
    return parsed._replace(netloc=_site_netloc(parsed.netloc)).geturl()


def _should_skip_url(url: str) -> bool:
    """Check if URL points to a file that should be skipped."""
    path = urlparse(url).path.lower()
    return any(path.endswith(ext) for ext in SKIP_EXTENSIONS)


class CrawlError(Exception):
    """Raised when the crawl fails to reach the target site."""


async def crawl(
    base_url: str,
    page_limit: int = 20,
    *,
    require_complete: bool = False,
) -> list[dict]:
    """Crawl a website recursively within domain boundaries.

    Returns list of {"url": str, "html": str} dicts.

    Raises ``CrawlError`` when the base URL is unreachable (e.g. network
    error, DNS failure) so callers can distinguish a genuine empty site
    from a transient failure.
    """
    decision = await check_destination(base_url, deployment_host=None)
    if not decision.allowed:
        logger.warning(
            "Blocked unsafe base URL: category=%s scheme=%s host=%s",
            decision.reason.value if decision.reason else "",
            urlparse(base_url).scheme.lower(),
            decision.host,
        )
        if require_complete:
            raise CrawlError("Website root was refused")
        return []

    visited: set[str] = set()
    results: list[dict] = []
    queue = [_normalize_url(base_url)]
    is_first_request = True

    while queue and len(results) < page_limit:
        url = queue.pop(0)
        normalized = _normalize_url(url)

        visit_key = _visit_key(normalized)
        if visit_key in visited:
            continue
        if _should_skip_url(normalized):
            continue
        if not _is_same_domain(base_url, normalized):
            continue

        visited.add(visit_key)

        result = await guarded_fetch(
            normalized,
            max_bytes=10 * 1024 * 1024,
            request_headers={"User-Agent": "AlkemioBot/1.0"},
            content_type_policy=lambda content_type, _: "text/html" in content_type,
            redirect_policy=lambda target: _is_same_domain(base_url, target),
        )
        if result.body is None:
            if (
                require_complete
                and not is_first_request
                and result.status_code in (404, 410)
            ):
                logger.warning(
                    "Skipping missing page %s: HTTP %s",
                    normalized,
                    result.status_code,
                )
                continue
            if require_complete:
                raise CrawlError("Website snapshot contains an unread page")
            if is_first_request and result.reason is RefusalCategory.TRANSPORT and result.status_code is None:
                raise CrawlError(
                    f"Failed to reach base URL {normalized}: {result.error_type or 'transport error'}"
                )
            if result.reason is RefusalCategory.TRANSPORT and result.status_code is None:
                logger.warning("Failed to crawl %s: %s", normalized, result.error_type)
            is_first_request = False
            continue

        html = result.body.decode("utf-8", errors="replace")
        # The guarded executor returns the validated final redirect target.
        final_url = _normalize_url(result.url)
        final_key = _visit_key(final_url)
        if final_key != visit_key:
            if final_key in visited:
                continue
            visited.add(final_key)
        results.append({"url": final_url, "html": html})

        # Extract links, resolved against the post-redirect URL so relative
        # hrefs land on the page that actually served them. Join against the
        # RAW url: _normalize_url strips the trailing slash, and urljoin reads
        # a slashless final segment as a file, resolving "intro" against the
        # parent directory instead of the page's own.
        soup = BeautifulSoup(html, "html.parser")
        for link in soup.find_all("a", href=True):
            href = link["href"]
            full_url = urljoin(result.url, href)
            full_normalized = _normalize_url(full_url)
            if (
                _visit_key(full_normalized) not in visited
                and _is_same_domain(base_url, full_normalized)
                and not _should_skip_url(full_normalized)
            ):
                queue.append(full_normalized)

        is_first_request = False

    if require_complete and any(_visit_key(url) not in visited for url in queue):
        raise CrawlError("Website snapshot exceeds page limit")

    logger.info("Crawled %d pages from %s", len(results), base_url)
    return results
