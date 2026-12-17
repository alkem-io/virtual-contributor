"""Unit tests for IngestWebsitePlugin."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from core.domain.ingest_pipeline import Chunk
from core.events.ingest_website import IngestWebsiteResult
from plugins import url_guard
from plugins.ingest_website.crawler import CrawlError, _is_same_domain, _normalize_url, _should_skip_url, crawl
from plugins.ingest_website.html_parser import extract_text, extract_title, remove_cross_page_boilerplate
from plugins.ingest_website.plugin import IngestWebsitePlugin
from tests.conftest import (
    MockEmbeddingsPort,
    MockKnowledgeStorePort,
    MockLLMPort,
    make_ingest_website,
)


@pytest.fixture(autouse=True)
def _resolve_crawler_test_hosts(monkeypatch: pytest.MonkeyPatch):
    """Keep MockTransport crawler tests independent of the system resolver."""
    original_resolver = url_guard.resolve_host

    async def resolve_host(host: str) -> list[str]:
        if host in {
            "example.com",
            "www.example.com",
            "example.org",
            "www.example.org",
            "docs.example.org",
            "example.net",
        }:
            return ["93.184.216.34"]
        return await original_resolver(host)

    monkeypatch.setattr(url_guard, "resolve_host", resolve_host)


class TestCrawler:
    def test_domain_boundary(self):
        assert _is_same_domain("https://example.com", "https://example.com/page")
        assert not _is_same_domain("https://example.com", "https://other.com/page")

    def test_site_boundary_treats_www_as_its_apex(self):
        assert _is_same_domain("https://www.example.org", "https://example.org/page")
        assert _is_same_domain("https://example.org", "https://www.example.org/page")
        assert not _is_same_domain("https://www.example.org", "https://docs.example.org/")
        assert not _is_same_domain("https://www.example.org", "https://example.net/")
        assert not _is_same_domain("https://www.example.org", "https://user:pass@example.org/")

    def test_url_normalization(self):
        assert _normalize_url("https://example.com/page#section") == "https://example.com/page"
        assert _normalize_url("https://example.com/page/") == "https://example.com/page"

    def test_skip_file_urls(self):
        assert _should_skip_url("https://example.com/file.pdf")
        assert _should_skip_url("https://example.com/image.jpg")
        assert not _should_skip_url("https://example.com/page")


def _html_page(title: str, body: str, links: list[str] | None = None) -> str:
    link_html = "".join(f'<a href="{u}">{u}</a>' for u in (links or []))
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><p>{body}</p>{link_html}</body></html>"
    )


def _mock_response(html: str, status: int = 200, content_type: str = "text/html") -> httpx.Response:
    return httpx.Response(status, headers={"content-type": content_type}, text=html)


def _logical_url(request: httpx.Request) -> str:
    """Rebuild the authority a pinned request presents to virtual hosting."""
    return f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"


class TestCrawlFunction:
    """Tests for the crawl() async function with mocked HTTP transport."""

    @staticmethod
    def _patch_transport(handler):
        """Patch httpx.AsyncClient to use a mock transport handler."""
        transport = httpx.MockTransport(handler)
        client_class = httpx.AsyncClient
        return patch(
            "plugins.url_guard.httpx.AsyncClient",
            side_effect=lambda **kwargs: client_class(transport=transport, **kwargs),
        )

    async def test_single_page(self):
        html = _html_page("Home", "Welcome to the site.")
        with self._patch_transport(lambda req: _mock_response(html)):
            results = await crawl("https://example.com", page_limit=5)
        assert len(results) == 1
        assert results[0]["url"] == "https://example.com/"

    async def test_follows_internal_links(self):
        pages = {
            "https://example.com/": _html_page("Home", "Home page", ["https://example.com/about"]),
            "https://example.com/about": _html_page("About", "About us"),
        }

        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            return _mock_response(pages.get(url, "<html></html>"))

        with self._patch_transport(handler):
            results = await crawl("https://example.com", page_limit=10)
        urls = {r["url"] for r in results}
        assert len(results) == 2
        assert "https://example.com/about" in urls

    async def test_respects_page_limit(self):
        html = _html_page("Page", "Content", [
            "https://example.com/a", "https://example.com/b", "https://example.com/c",
        ])
        with self._patch_transport(lambda req: _mock_response(html)):
            results = await crawl("https://example.com", page_limit=2)
        assert len(results) <= 2

    async def test_skips_external_links(self):
        html = _html_page("Home", "Content", ["https://other-domain.com/page"])
        with self._patch_transport(lambda req: _mock_response(html)):
            results = await crawl("https://example.com", page_limit=10)
        assert all("example.com" in r["url"] for r in results)

    async def test_skips_non_html_content(self):
        with self._patch_transport(
            lambda req: httpx.Response(200, headers={"content-type": "application/json"}, text="{}")
        ):
            results = await crawl("https://example.com", page_limit=5)
        assert len(results) == 0

    async def test_handles_request_error(self):
        """Base URL request failure raises CrawlError instead of returning []."""
        def error_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused")

        with self._patch_transport(error_handler):
            with pytest.raises(CrawlError, match="Failed to reach base URL"):
                await crawl("https://example.com", page_limit=5)

    async def test_subsequent_page_error_continues(self):
        """Errors on pages after the first are logged and skipped."""
        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            url = str(request.url)
            if "about" in url:
                raise httpx.ConnectError("Connection refused")
            return _mock_response(
                _html_page("Home", "Content", ["https://example.com/about"])
            )

        with self._patch_transport(handler):
            results = await crawl("https://example.com", page_limit=5)
        # Only the first page succeeds; the second fails but is skipped
        assert len(results) == 1

    async def test_deduplicates_visited_urls(self):
        html = _html_page("Home", "Content", [
            "https://example.com/", "https://example.com/#top", "https://example.com",
        ])
        with self._patch_transport(lambda req: _mock_response(html)):
            results = await crawl("https://example.com", page_limit=10)
        assert len(results) == 1

    async def test_skips_file_links(self):
        html = _html_page("Home", "Content", [
            "https://example.com/doc.pdf", "https://example.com/img.jpg",
        ])
        with self._patch_transport(lambda req: _mock_response(html)):
            results = await crawl("https://example.com", page_limit=10)
        assert len(results) == 1  # Only the root page

    async def test_relative_links_resolve_against_the_post_redirect_url(self):
        """A redirected page's relative hrefs must resolve against its final URL, not its pre-redirect URL."""
        pages = {
            "https://example.com/": _html_page("Home", "Home page", ["https://example.com/docs"]),
            "https://example.com/docs/en/": _html_page("Docs", "Docs page", ["intro"]),
            "https://example.com/docs/en/intro": _html_page("Intro", "Intro page"),
        }

        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://example.com/docs":
                return httpx.Response(301, headers={"location": "https://example.com/docs/en/"})
            return _mock_response(pages.get(url, "<html></html>"))

        with self._patch_transport(handler):
            results = await crawl("https://example.com", page_limit=10)

        urls = {r["url"] for r in results}
        assert "https://example.com/docs/en/intro" in urls
        assert "https://example.com/intro" not in urls

    async def test_redirected_page_visited_directly_is_not_crawled_twice(self):
        """A link that points straight at a redirect's final URL must not duplicate the redirected page."""
        pages = {
            "https://example.com/": _html_page(
                "Home", "Home page", ["https://example.com/docs", "https://example.com/docs/en/"]
            ),
            "https://example.com/docs/en/": _html_page("Docs", "Docs page"),
        }

        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://example.com/docs":
                return httpx.Response(301, headers={"location": "https://example.com/docs/en/"})
            return _mock_response(pages.get(url, "<html></html>"))

        with self._patch_transport(handler):
            results = await crawl("https://example.com", page_limit=10)

        # Results carry the normalized URL, which has no trailing slash.
        docs_urls = [r["url"] for r in results if r["url"] == "https://example.com/docs/en"]
        assert len(docs_urls) == 1

    async def test_strict_crawl_follows_www_base_redirect_to_apex(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://www.example.org/":
                return httpx.Response(301, headers={"location": "https://example.org/"})
            assert url == "https://example.org/"
            return _mock_response(_html_page("Home", "Welcome"))

        with self._patch_transport(handler):
            results = await crawl("https://www.example.org", page_limit=5, require_complete=True)

        assert [page["url"] for page in results] == ["https://example.org/"]

    async def test_strict_crawl_follows_apex_base_redirect_to_www(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://example.org/":
                return httpx.Response(301, headers={"location": "https://www.example.org/"})
            assert url == "https://www.example.org/"
            return _mock_response(_html_page("Home", "Welcome"))

        with self._patch_transport(handler):
            results = await crawl("https://example.org", page_limit=5, require_complete=True)

        assert [page["url"] for page in results] == ["https://www.example.org/"]

    @pytest.mark.parametrize(
        "location",
        ["https://docs.example.org/", "https://example.net/"],
    )
    async def test_strict_crawl_rejects_redirect_to_another_site(self, location: str):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": location})

        with self._patch_transport(handler):
            with pytest.raises(CrawlError, match="unread page"):
                await crawl("https://www.example.org", page_limit=5, require_complete=True)

    async def test_links_between_www_and_apex_forms_are_followed_once(self):
        pages = {
            "https://www.example.org/": _html_page(
                "Home", "Home page", ["https://example.org/about", "https://www.example.org/"]
            ),
            "https://example.org/about": _html_page(
                "About",
                "About page",
                ["https://www.example.org/contact", "https://example.org/contact"],
            ),
            "https://www.example.org/contact": _html_page(
                "Contact", "Contact page", ["https://example.org/"]
            ),
        }
        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            requested.append(url)
            assert url in pages
            return _mock_response(pages[url])

        with self._patch_transport(handler):
            results = await crawl("https://www.example.org", page_limit=10, require_complete=True)

        assert [page["url"] for page in results] == [
            "https://www.example.org/",
            "https://example.org/about",
            "https://www.example.org/contact",
        ]
        assert requested == [
            "https://www.example.org/",
            "https://example.org/about",
            "https://www.example.org/contact",
        ]

    @pytest.mark.parametrize("status", [404, 410])
    async def test_strict_crawl_skips_a_linked_page_that_is_missing(
        self,
        status: int,
        caplog: pytest.LogCaptureFixture,
    ):
        pages = {
            "https://example.com/": _html_page(
                "Home", "Home page", ["https://example.com/missing", "https://example.com/about"]
            ),
            "https://example.com/about": _html_page("About", "About page"),
        }

        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://example.com/missing":
                return httpx.Response(
                    status,
                    headers={"content-type": "text/html"},
                    text="<html><body>missing-page-body-marker</body></html>",
                )
            return _mock_response(pages.get(url, "<html></html>"))

        with caplog.at_level(logging.WARNING, logger="plugins.ingest_website.crawler"):
            with self._patch_transport(handler):
                results = await crawl("https://example.com", page_limit=10, require_complete=True)

        assert [page["url"] for page in results] == [
            "https://example.com/",
            "https://example.com/about",
        ]
        assert any(
            record.levelno == logging.WARNING and "https://example.com/missing" in record.getMessage()
            for record in caplog.records
        )
        assert "missing-page-body-marker" not in caplog.text

    async def test_strict_crawl_raises_when_the_base_url_answers_404(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404,
                headers={"content-type": "text/html"},
                text="<html><body>Not found</body></html>",
            )

        with self._patch_transport(handler):
            with pytest.raises(CrawlError, match="unread page"):
                await crawl("https://example.com", page_limit=5, require_complete=True)

    @pytest.mark.parametrize("status", [403, 500])
    async def test_strict_crawl_raises_when_a_linked_page_answers_an_error(self, status: int):
        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://example.com/":
                return _mock_response(
                    _html_page("Home", "Home page", ["https://example.com/failing"])
                )
            return httpx.Response(
                status,
                headers={"content-type": "text/html"},
                text="<html><body>Error</body></html>",
            )

        with self._patch_transport(handler):
            with pytest.raises(CrawlError, match="unread page"):
                await crawl("https://example.com", page_limit=5, require_complete=True)

    async def test_strict_crawl_raises_when_a_linked_page_has_a_transport_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = _logical_url(request)
            if url == "https://example.com/":
                return _mock_response(
                    _html_page("Home", "Home page", ["https://example.com/unreachable"])
                )
            raise httpx.ConnectError("Connection refused")

        with self._patch_transport(handler):
            with pytest.raises(CrawlError, match="unread page"):
                await crawl("https://example.com", page_limit=5, require_complete=True)

    async def test_redirect_to_private_address_is_refused_before_the_crawler_requests_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        async def resolve_host(host: str) -> list[str]:
            assert host == "public.example"
            return ["93.184.216.34"]

        monkeypatch.setattr(url_guard, "resolve_host", resolve_host)
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(302, headers={"location": "http://169.254.42.42/metadata"})

        with self._patch_transport(handler):
            results = await crawl("https://public.example", page_limit=5)

        assert results == []
        assert len(requests) == 1
        assert requests[0].url.host == "93.184.216.34"
        assert requests[0].headers["host"] == "public.example"


class TestHTMLParser:
    def test_extract_text(self):
        html = "<html><body><p>Hello world this is content.</p><p>More content here for testing.</p></body></html>"
        text = extract_text(html)
        assert "Hello world" in text

    def test_extract_title(self):
        html = "<html><head><title>My Page</title></head><body></body></html>"
        assert extract_title(html) == "My Page"

    def test_extract_title_fallback_h1(self):
        html = "<html><body><h1>Heading</h1></body></html>"
        assert extract_title(html) == "Heading"

    def test_strips_scripts(self):
        html = "<html><body><script>alert('x')</script><p>Actual content for extraction.</p></body></html>"
        text = extract_text(html)
        assert "alert" not in text

    # -- Spec 021 T017: strip aside, form, dialog, noscript --

    def test_strips_aside(self):
        html = "<html><body><aside>Sidebar content here.</aside><p>Main content for the page.</p><p>More main content here.</p><p>Third paragraph of content.</p></body></html>"
        text = extract_text(html)
        assert "Sidebar" not in text
        assert "Main content" in text

    def test_strips_form(self):
        html = "<html><body><form><input type='text'/><button>Submit</button></form><p>Actual page content here.</p><p>Second paragraph content here.</p><p>Third paragraph of content.</p></body></html>"
        text = extract_text(html)
        assert "Submit" not in text
        assert "Actual page" in text

    def test_strips_dialog(self):
        html = "<html><body><dialog open>Sign in to continue</dialog><p>Real page content here.</p><p>Another paragraph of content.</p><p>Third paragraph of content.</p></body></html>"
        text = extract_text(html)
        assert "Sign in" not in text
        assert "Real page" in text

    def test_strips_noscript(self):
        html = "<html><body><noscript>Please enable JavaScript</noscript><p>Content visible always.</p><p>More visible content here.</p><p>Third paragraph of content.</p></body></html>"
        text = extract_text(html)
        assert "enable JavaScript" not in text
        assert "Content visible" in text

    # -- Spec 021 T018: cookie/consent/banner class/ID patterns --

    def test_strips_cookie_banner_by_class(self):
        html = (
            '<html><body>'
            '<div class="cookie-banner">We use cookies</div>'
            '<p>Important page content here.</p>'
            '<p>Second paragraph of content.</p>'
            '<p>Third paragraph of content.</p>'
            '</body></html>'
        )
        text = extract_text(html)
        assert "cookies" not in text
        assert "Important" in text

    def test_strips_consent_by_id(self):
        html = (
            '<html><body>'
            '<div id="gdpr-consent-modal">Accept our privacy policy</div>'
            '<p>Main article content here.</p>'
            '<p>Second paragraph of content.</p>'
            '<p>Third paragraph of content.</p>'
            '</body></html>'
        )
        text = extract_text(html)
        assert "privacy policy" not in text
        assert "Main article" in text

    def test_strips_newsletter_popup(self):
        html = (
            '<html><body>'
            '<div class="newsletter-popup">Subscribe to our newsletter</div>'
            '<p>Valuable content for users.</p>'
            '<p>More valuable content here.</p>'
            '<p>Third valuable paragraph here.</p>'
            '</body></html>'
        )
        text = extract_text(html)
        assert "Subscribe" not in text
        assert "Valuable content" in text

    # -- Spec 021 T023: semantic extraction unaffected by boilerplate removal --

    def test_semantic_extraction_preserved_after_boilerplate_removal(self):
        """Semantic tags (p, section, article, h1-h6) extracted normally after boilerplate strip."""
        html = (
            '<html><body>'
            '<nav>Navigation links here</nav>'
            '<div class="cookie-consent">Accept cookies</div>'
            '<h1>Article Title Here Now</h1>'
            '<section><p>First paragraph of the article content.</p></section>'
            '<article><p>Second paragraph in article tag content.</p></article>'
            '<p>Third standalone paragraph with content.</p>'
            '<footer>Footer content here</footer>'
            '</body></html>'
        )
        text = extract_text(html)
        assert "Article Title" in text
        assert "First paragraph" in text
        assert "Second paragraph" in text
        assert "Third standalone" in text
        assert "Navigation" not in text
        assert "cookies" not in text
        assert "Footer" not in text

    # -- Spec 021 T024: fallback extraction after boilerplate strip --

    def test_fallback_extraction_works_after_boilerplate_strip(self):
        """When semantic tags yield <3 parts, fallback to full text still works."""
        html = (
            '<html><body>'
            '<div class="cookie-banner">Cookie stuff here</div>'
            '<div>This is content without semantic tags but has enough text.</div>'
            '</body></html>'
        )
        text = extract_text(html)
        # Fallback path: full text extraction
        assert "content without semantic tags" in text
        assert "Cookie stuff" not in text


# ---------------------------------------------------------------------------
# Spec 021 T019-T020: cross-page paragraph deduplication
# ---------------------------------------------------------------------------

class TestCrossPageBoilerplate:
    """Tests for remove_cross_page_boilerplate()."""

    def test_removes_paragraphs_above_threshold(self):
        """Paragraphs appearing on >50% of pages are removed."""
        boilerplate = "This is our cookie policy notice that appears everywhere."
        unique = [f"Unique content for page {i} with enough length." for i in range(6)]
        texts = [f"{u}\n\n{boilerplate}" for u in unique]

        cleaned = remove_cross_page_boilerplate(texts, threshold=0.5, min_pages=4)

        for text in cleaned:
            assert "cookie policy" not in text
        for i, text in enumerate(cleaned):
            assert f"page {i}" in text

    def test_skips_when_below_min_pages(self):
        """When fewer than min_pages texts, returns unchanged."""
        boilerplate = "Repeated paragraph on every single page."
        texts = [f"Page {i} content.\n\n{boilerplate}" for i in range(3)]

        cleaned = remove_cross_page_boilerplate(texts, threshold=0.5, min_pages=4)

        # Should be unchanged — not enough pages to activate
        assert cleaned == texts

    def test_keeps_unique_paragraphs(self):
        """Paragraphs on fewer than threshold pages are kept."""
        texts = [
            "Unique A content with enough characters.\n\nShared across most pages content.",
            "Unique B content with enough characters.\n\nShared across most pages content.",
            "Unique C content with enough characters.\n\nShared across most pages content.",
            "Unique D content with enough characters.\n\nShared across most pages content.",
            "Unique E content with enough characters.\n\nOnly on this page special content.",
        ]

        cleaned = remove_cross_page_boilerplate(texts, threshold=0.5, min_pages=4)

        # "Only on this page" appears on 1/5 pages — below threshold, should stay
        assert "Only on this page" in cleaned[4]
        # "Shared across most" appears on 4/5 pages — above threshold, should go
        assert "Shared across most" not in cleaned[0]

    def test_short_paragraphs_ignored(self):
        """Paragraphs under 20 chars are not counted or removed."""
        texts = [f"Short\n\nActual content that is unique for page {i}." for i in range(5)]

        cleaned = remove_cross_page_boilerplate(texts, threshold=0.5, min_pages=4)

        # "Short" is under 20 chars — should survive even though it's on every page
        for text in cleaned:
            assert "Short" in text


# ---------------------------------------------------------------------------
# Spec 021 T021: empty documents filtered after cross-page dedup
# ---------------------------------------------------------------------------

class TestEmptyDocFilterAfterDedup:
    """Verify the plugin filters empty documents after cross-page dedup."""

    async def test_empty_docs_filtered_after_dedup(self):
        """Documents emptied by cross-page dedup are excluded from the pipeline."""
        # Build pages where one page is entirely boilerplate
        boilerplate = "This cookie policy applies to all visitors of our site."
        pages = []
        for i in range(5):
            if i == 0:
                # This page has only boilerplate — will be empty after dedup
                pages.append({
                    "url": f"https://example.com/page{i}",
                    "html": f"<p>{boilerplate}</p>",
                })
            else:
                pages.append({
                    "url": f"https://example.com/page{i}",
                    "html": f"<p>Unique content for page number {i} here.</p><p>More content for page {i}.</p><p>Even more for page {i}.</p>\n\n<p>{boilerplate}</p>",
                })

        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=MockKnowledgeStorePort(),
        )
        event = make_ingest_website()

        with patch("plugins.ingest_website.plugin.crawl", return_value=pages), \
             patch("plugins.ingest_website.plugin.IngestEngine") as mock_engine:
            mock_engine.return_value.run = AsyncMock(
                return_value=MagicMock(success=True, errors=[])
            )
            await plugin.handle(event)

        # Verify documents passed to engine.run exclude empty docs
        assert mock_engine.called
        run_args, _ = mock_engine.return_value.run.await_args
        docs = run_args[0]
        assert len(docs) == 4
        assert all(d.content.strip() for d in docs)


# ---------------------------------------------------------------------------
# Spec 021 T022: crawler records final URL after redirect
# ---------------------------------------------------------------------------

class TestCrawlerRedirectURL:
    """Verify crawler uses response.url (post-redirect) not request URL."""

    @staticmethod
    def _patch_transport(handler):
        transport = httpx.MockTransport(handler)
        client_class = httpx.AsyncClient
        return patch(
            "plugins.url_guard.httpx.AsyncClient",
            side_effect=lambda **kwargs: client_class(transport=transport, **kwargs),
        )

    async def test_records_redirect_url(self):
        """When a page redirects, the final URL (post-redirect) is recorded."""
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/old-page" in url:
                # Simulate redirect: /old-page -> 302 -> /new-page
                return httpx.Response(
                    302,
                    headers={"location": "https://example.com/new-page"},
                    request=request,
                )
            if "/new-page" in url:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html"},
                    text=_html_page("Redirected", "Content after redirect."),
                    request=request,
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=_html_page("Home", "Home content.", ["https://example.com/old-page"]),
                request=request,
            )

        with self._patch_transport(handler):
            results = await crawl("https://example.com", page_limit=10)

        urls = [r["url"] for r in results]
        # The redirected page should be recorded under its final URL
        assert "https://example.com/new-page" in urls
        # The original /old-page should NOT appear as a recorded URL
        assert "https://example.com/old-page" not in urls


class TestIngestWebsitePlugin:
    @pytest.fixture
    def plugin(self):
        return IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=MockKnowledgeStorePort(),
        )

    @pytest.mark.parametrize(("transport", "expected"), [("rabbitmq", 20), ("jetstream", 1)])
    def test_configured_page_limit_reaches_only_the_phoenix_crawl(self, transport, expected):
        """A shorter legacy crawl would prune the pages it stopped returning."""
        from core.config import IngestWebsiteConfig
        from main import _inject_plugin_config

        config = IngestWebsiteConfig(
            plugin_type="ingest-website", llm_api_key="key", process_pages_limit=1,
            messaging_transport=transport,
            nats_url="nats://test", core_internal_url="http://core.test",
        )
        deps: dict = {
            "llm": MockLLMPort(), "embeddings": MockEmbeddingsPort(),
            "knowledge_store": MockKnowledgeStorePort(),
        }
        _inject_plugin_config(deps, IngestWebsitePlugin, config, None, None)
        assert IngestWebsitePlugin(**deps)._page_limit == expected

    async def test_pipeline_composition(self, plugin):
        """Verify IngestEngine is used with incremental dedup (no delete_collection)."""
        event = make_ingest_website()
        mock_pages = [{"url": "https://example.com", "html": "<p>Content for ingestion test.</p>"}]

        with patch("plugins.ingest_website.plugin.crawl", return_value=mock_pages) as mock_crawl:
            result = await plugin.handle(event)
        mock_crawl.assert_awaited_once_with(event.base_url, page_limit=20, require_complete=False)
        assert isinstance(result, IngestWebsiteResult)
        # delete_collection is no longer called — incremental dedup replaces it
        assert plugin._knowledge_store.deleted == []
        assert "example.com-knowledge" in plugin._knowledge_store.collections
        # Identification fields must be propagated from the request event
        # so the alkemio-server result handler can correlate the result
        # back to the persona.
        assert result.persona_id == event.persona_id
        assert result.type == event.type
        assert result.purpose == event.purpose
        # bodyOfKnowledgeId defaults to "" for the website plugin
        # (websites are URL-identified, not UUID-keyed) — lock in the contract.
        assert result.body_of_knowledge_id == ""

    async def test_chunking_unchanged_and_summary_length_is_shared(self, plugin):
        """Website CHUNKING is untouched at 2,000/400 (this feature is
        space-scoped for chunk sizing), while SUMMARY_LENGTH is a shared
        setting: story #12's rationale — a summary is embedded as one passage,
        so an oversized one is maximally diluted — applies to every ingest
        path, so website summaries follow the new 2,500 default too."""
        mock_pages = [
            {
                "url": "https://example.com",
                "html": "<p>Content for ingestion test.</p>",
            },
        ]

        with (
            patch("plugins.ingest_website.plugin.crawl", return_value=mock_pages),
            patch("plugins.ingest_website.plugin.IngestEngine") as mock_engine,
        ):
            mock_engine.return_value.run = AsyncMock(
                return_value=MagicMock(success=True, errors=[]),
            )
            await plugin.handle(make_ingest_website())

        batch_steps = mock_engine.call_args.kwargs["batch_steps"]
        chunk_step = batch_steps[0]
        assert chunk_step._chunk_size == 2000
        assert chunk_step._chunk_overlap == 400
        # Shared summary sizing: deliberate, and enforced rather than incidental.
        summary_steps = [
            step for step in batch_steps if hasattr(step, "_summary_length")
        ]
        assert summary_steps, "expected a summary step in the website pipeline"
        assert all(step._summary_length == 2500 for step in summary_steps)

    async def test_empty_crawl_runs_cleanup(self):
        """When crawl returns [], cleanup deletes pre-existing chunks."""
        store = MockKnowledgeStorePort()
        collection = "example.com-knowledge"
        await store.ingest(
            collection=collection,
            documents=["old website content"],
            metadatas=[{"documentId": "https://example.com/old", "embeddingType": "chunk", "source": "s", "type": "t", "title": "T", "chunkIndex": 0}],
            ids=["old-hash-1"],
            embeddings=[[0.1] * 384],
        )
        assert len(store.collections[collection]) == 1

        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=store,
        )

        event = make_ingest_website()
        with patch("plugins.ingest_website.plugin.crawl", return_value=[]):
            result = await plugin.handle(event)

        assert isinstance(result, IngestWebsiteResult)
        assert result.result == "success"
        # All pre-existing chunks should have been deleted
        assert len(store.collections.get(collection, [])) == 0
        # Cleanup-only path must still propagate identification fields.
        assert result.persona_id == event.persona_id
        assert result.type == event.type
        assert result.purpose == event.purpose
        # bodyOfKnowledgeId defaults to "" — covers the cleanup-only path too.
        assert result.body_of_knowledge_id == ""

    async def test_empty_extract_runs_cleanup(self):
        """When crawl returns pages but extraction yields nothing, cleanup runs."""
        store = MockKnowledgeStorePort()
        collection = "example.com-knowledge"
        await store.ingest(
            collection=collection,
            documents=["stale content"],
            metadatas=[{"documentId": "https://example.com/stale", "embeddingType": "chunk", "source": "s", "type": "t", "title": "T", "chunkIndex": 0}],
            ids=["stale-hash"],
            embeddings=[[0.1] * 384],
        )

        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=store,
        )

        event = make_ingest_website()
        # Crawl returns pages, but all pages have empty/whitespace text
        empty_pages = [{"url": "https://example.com/empty", "html": "<html><body>   </body></html>"}]
        with patch("plugins.ingest_website.plugin.crawl", return_value=empty_pages):
            result = await plugin.handle(event)

        assert result.result == "success"
        assert len(store.collections.get(collection, [])) == 0

    async def test_empty_crawl_returns_success(self, plugin):
        """Empty-but-successful crawl returns IngestionResult.SUCCESS."""
        event = make_ingest_website()
        with patch("plugins.ingest_website.plugin.crawl", return_value=[]):
            result = await plugin.handle(event)
        assert result.result == "success"

    async def test_crawl_failure_no_cleanup(self):
        """When crawl raises CrawlError, return failure without running cleanup."""
        store = MockKnowledgeStorePort()
        collection = "example.com-knowledge"
        await store.ingest(
            collection=collection,
            documents=["preserved content"],
            metadatas=[{"documentId": "https://example.com/page", "embeddingType": "chunk", "source": "s", "type": "t", "title": "T", "chunkIndex": 0}],
            ids=["hash-1"],
            embeddings=[[0.1] * 384],
        )

        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=store,
        )

        event = make_ingest_website()
        with patch(
            "plugins.ingest_website.plugin.crawl",
            side_effect=CrawlError("Failed to reach base URL https://example.com/: Connection refused"),
        ):
            result = await plugin.handle(event)

        assert result.result == "failure"
        assert "Failed to reach base URL" in result.error
        # Store should be untouched — no cleanup ran
        assert len(store.collections[collection]) == 1

    async def test_startup_shutdown(self, plugin):
        await plugin.startup()
        await plugin.shutdown()


class TestIngestWebsiteSummarizationBehavior:
    """Verify summarization step inclusion based on summarize_enabled and concurrency."""

    _MOCK_PAGES = [{"url": "https://example.com", "html": "<p>Content for ingestion test.</p>"}]

    async def test_summarize_enabled_with_concurrency(self):
        """When summarize_enabled=True and concurrency>0, summary steps are included."""
        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=MockKnowledgeStorePort(),
            summarize_enabled=True,
            summarize_concurrency=8,
        )
        event = make_ingest_website()

        with patch("plugins.ingest_website.plugin.crawl", return_value=self._MOCK_PAGES), \
             patch("plugins.ingest_website.plugin.IngestEngine") as mock_engine:
            mock_engine.return_value.run = AsyncMock(
                return_value=MagicMock(success=True, errors=[])
            )
            await plugin.handle(event)

        # Inspect the steps passed to IngestEngine
        call_kwargs = mock_engine.call_args
        batch_steps = call_kwargs.kwargs["batch_steps"]
        finalize_steps = call_kwargs.kwargs["finalize_steps"]
        batch_names = [type(s).__name__ for s in batch_steps]
        finalize_names = [type(s).__name__ for s in finalize_steps]
        assert "DocumentSummaryStep" in batch_names
        assert "BodyOfKnowledgeSummaryStep" in finalize_names

    async def test_summarize_enabled_with_zero_concurrency(self):
        """When summarize_enabled=True and concurrency=0, summary steps included with concurrency=1."""
        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=MockKnowledgeStorePort(),
            summarize_enabled=True,
            summarize_concurrency=0,
        )
        assert plugin._summarize_concurrency == 1  # 0 maps to 1

        event = make_ingest_website()

        with patch("plugins.ingest_website.plugin.crawl", return_value=self._MOCK_PAGES), \
             patch("plugins.ingest_website.plugin.IngestEngine") as mock_engine:
            mock_engine.return_value.run = AsyncMock(
                return_value=MagicMock(success=True, errors=[])
            )
            await plugin.handle(event)

        call_kwargs = mock_engine.call_args
        batch_names = [type(s).__name__ for s in call_kwargs.kwargs["batch_steps"]]
        finalize_names = [type(s).__name__ for s in call_kwargs.kwargs["finalize_steps"]]
        assert "DocumentSummaryStep" in batch_names
        assert "BodyOfKnowledgeSummaryStep" in finalize_names

    async def test_summarize_disabled(self):
        """When summarize_enabled=False, no summary steps are included."""
        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=MockKnowledgeStorePort(),
            summarize_enabled=False,
            summarize_concurrency=8,
        )
        event = make_ingest_website()

        with patch("plugins.ingest_website.plugin.crawl", return_value=self._MOCK_PAGES), \
             patch("plugins.ingest_website.plugin.IngestEngine") as mock_engine:
            mock_engine.return_value.run = AsyncMock(
                return_value=MagicMock(success=True, errors=[])
            )
            await plugin.handle(event)

        call_kwargs = mock_engine.call_args
        batch_names = [type(s).__name__ for s in call_kwargs.kwargs["batch_steps"]]
        finalize_names = [type(s).__name__ for s in call_kwargs.kwargs["finalize_steps"]]
        assert "DocumentSummaryStep" not in batch_names
        assert "BodyOfKnowledgeSummaryStep" not in finalize_names


class TestWebsiteHasNoTreePosition:
    """Website ingestion shares the storage path but has no space tree.

    It must complete unchanged: no fabricated position, no errors, and — the
    failure mode that matters — no None values reaching a store that rejects
    them and fails the whole batch.
    """

    async def test_website_entries_carry_no_position_fields_at_all(self):
        store = MockKnowledgeStorePort()
        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=store,
        )
        event = make_ingest_website()
        mock_pages = [
            {"url": "https://example.com",
             "html": "<p>Some substantial page content for ingestion.</p>"},
        ]

        with patch("plugins.ingest_website.plugin.crawl", return_value=mock_pages):
            result = await plugin.handle(event)

        assert isinstance(result, IngestWebsiteResult)
        entries = store.collections["example.com-knowledge"]
        assert entries, "website ingestion stored nothing"
        for entry in entries:
            meta = entry["metadata"]
            assert "spaceId" not in meta
            assert "spaceName" not in meta
            assert "subspaceId" not in meta
            assert "subspaceName" not in meta
            assert "calloutId" not in meta
            # Position is all-or-nothing: no depth either. Writing a depth the
            # fingerprint ignores would mean an unchanged page keeps its old
            # id, the write is skipped, and the depth is silently discarded.
            assert "depth" not in meta

    async def test_website_metadata_has_no_none_values(self):
        store = MockKnowledgeStorePort()
        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=store,
        )
        event = make_ingest_website()
        mock_pages = [
            {"url": "https://example.com",
             "html": "<p>Some substantial page content for ingestion.</p>"},
        ]

        with patch("plugins.ingest_website.plugin.crawl", return_value=mock_pages):
            await plugin.handle(event)

        for entry in store.collections["example.com-knowledge"]:
            for key, value in entry["metadata"].items():
                assert value is not None, key
                assert isinstance(value, (str, int)), key
class TestWebsitePagesAreNotMistakenForSummaries:
    """Website document ids are page URLs, not synthetic ids.

    A page whose slug ends in "-summary" must still be swept when it is
    removed upstream — otherwise it keeps answering queries for a page that no
    longer exists, which is the failure this whole area is about.
    """

    async def test_a_summary_slugged_page_is_still_swept_when_deleted(self):
        from core.domain.ingest_pipeline import DocumentMetadata
        from core.domain.pipeline.engine import PipelineContext
        from core.domain.pipeline.steps import (
            ChangeDetectionStep,
            OrphanCleanupStep,
        )

        store = MockKnowledgeStorePort()
        gone = "https://example.com/2024-annual-summary"
        kept = "https://example.com/home"
        await store.ingest(
            collection="c",
            documents=["old page", "home page"],
            metadatas=[
                {"documentId": gone, "embeddingType": "chunk"},
                {"documentId": kept, "embeddingType": "chunk"},
            ],
            ids=["a", "b"],
            embeddings=[[0.1], [0.2]],
        )

        # Next crawl: only the home page still exists.
        chunk = Chunk(
            content="home page",
            metadata=DocumentMetadata(
                document_id=kept, source=kept, type="knowledge",
                title="Home", embedding_type="chunk",
            ),
            chunk_index=0,
            content_hash="b",
        )
        ctx = PipelineContext(
            collection_name="c", documents=[], chunks=[chunk],
            all_document_ids={kept},
        )
        await ChangeDetectionStep(store).execute(ctx)
        await OrphanCleanupStep(store).execute(ctx)

        assert gone in ctx.removed_document_ids
        remaining = {
            e["metadata"]["documentId"] for e in store.collections["c"]
        }
        assert gone not in remaining
        assert kept in remaining
class TestSizingConfigReachesWebsiteIngestion:
    """`main.py` injects by signature, so a parameter this plugin does not
    declare is silently never passed.

    `ingest_space` declared `chunk_size`, `chunk_overlap` and `summary_length`;
    `ingest_website` did not — so its chunking and *both* summary steps used
    constructor defaults no matter what an operator configured. The existing
    test only checked the shared default, which is identical either way.
    """

    @pytest.mark.parametrize(
        "parameter", ["chunk_size", "chunk_overlap", "summary_length"]
    )
    def test_the_plugin_declares_the_sizing_parameter(self, parameter: str) -> None:
        import inspect

        from plugins.ingest_website.plugin import IngestWebsitePlugin

        assert parameter in inspect.signature(IngestWebsitePlugin.__init__).parameters

    def test_both_ingest_plugins_accept_the_same_sizing_knobs(self) -> None:
        """A knob honoured by one ingest path and ignored by the other is worse
        than one honoured by neither — it looks configured and is not."""
        import inspect

        from plugins.ingest_space.plugin import IngestSpacePlugin
        from plugins.ingest_website.plugin import IngestWebsitePlugin

        knobs = {"chunk_size", "chunk_overlap", "summary_length"}
        website = set(inspect.signature(IngestWebsitePlugin.__init__).parameters)
        space = set(inspect.signature(IngestSpacePlugin.__init__).parameters)
        assert knobs <= website
        assert knobs <= space

    def test_a_non_default_summary_length_is_stored(self) -> None:
        from plugins.ingest_website.plugin import IngestWebsitePlugin

        plugin = IngestWebsitePlugin(
            llm=MockLLMPort(response="s"),
            embeddings=MockEmbeddingsPort(),
            knowledge_store=MockKnowledgeStorePort(),
            summary_length=9_999,
            chunk_size=1_234,
            chunk_overlap=56,
        )
        assert plugin._summary_length == 9_999
        assert plugin._chunk_size == 1_234
        assert plugin._chunk_overlap == 56
