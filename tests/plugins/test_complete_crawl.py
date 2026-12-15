"""Phoenix refresh cannot prune an index from a partial crawl."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.ingest_website.crawler import CrawlError, crawl
from plugins.url_guard import RefusalCategory


@pytest.mark.parametrize('case', ['refused-root', 'failed-page', 'truncated'])
async def test_complete_crawl_rejects_partial_results(monkeypatch, case):
    monkeypatch.setattr('plugins.ingest_website.crawler.check_destination', AsyncMock(return_value=SimpleNamespace(
        allowed=case != 'refused-root', reason=RefusalCategory.DESTINATION, host='alkem.io',
    )))

    async def fetch(url, **kw):
        if url.endswith('/next'):
            return SimpleNamespace(body=None, reason=RefusalCategory.TRANSPORT, status_code=503)
        return SimpleNamespace(body=b'<a href="/next">Next page</a>', url=url)

    monkeypatch.setattr('plugins.ingest_website.crawler.guarded_fetch', fetch)
    with pytest.raises(CrawlError):
        await crawl('https://alkem.io', page_limit=1 if case == 'truncated' else 20, require_complete=True)


async def test_complete_crawl_at_limit_ignores_already_visited_links(monkeypatch):
    monkeypatch.setattr('plugins.ingest_website.crawler.check_destination', AsyncMock(return_value=SimpleNamespace(allowed=True)))
    fetch = AsyncMock(side_effect=lambda url, **kwargs: SimpleNamespace(
        body=b'<a href="/next">Next</a><a href="/next">Next again</a>', url=url,
    ))
    monkeypatch.setattr('plugins.ingest_website.crawler.guarded_fetch', fetch)
    pages = await crawl('https://alkem.io', page_limit=2, require_complete=True)
    assert [page['url'] for page in pages] == ['https://alkem.io/', 'https://alkem.io/next']
    assert fetch.await_count == 2
