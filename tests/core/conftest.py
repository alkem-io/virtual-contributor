"""Synthetic broker connections implement the same KV CAS protocol as NATS."""

from unittest.mock import AsyncMock, Mock

import pytest

from core.adapters.index_versions import IndexVersions
from tests.core.test_index_versions import MemoryKV


@pytest.fixture(autouse=True)
def mock_broker_kv(monkeypatch):
    kv = MemoryKV()
    original_open = IndexVersions.open.__func__

    async def open_with_mock_kv(cls, js):
        if isinstance(js, Mock) and not isinstance(js.key_value, AsyncMock):
            js.key_value = AsyncMock(return_value=kv)
        return await original_open(cls, js)

    monkeypatch.setattr(IndexVersions, 'open', classmethod(open_with_mock_kv))
