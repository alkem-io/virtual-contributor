"""Deferred connections are established on the bounded worker path, never the event loop."""

import asyncio
import threading
from unittest.mock import Mock

import pytest

from core.adapters.chromadb import ChromaDBAdapter
from tests.conftest import MockEmbeddingsPort


def make_call(adapter, operation):
    if operation == 'query':
        return adapter.query('knowledge', ['question'])
    if operation == 'query_lexical':
        return adapter.query_lexical('knowledge', ['term'])
    if operation == 'ingest':
        return adapter.ingest('knowledge', ['text'], [{}], ['id'], [[0.1]])
    if operation == 'delete_collection':
        return adapter.delete_collection('knowledge')
    if operation == 'get':
        return adapter.get('knowledge')
    return adapter.delete('knowledge', ids=['id'])


def mock_client():
    client = Mock()
    collection = client.get_or_create_collection.return_value
    collection.query.return_value = {
        'documents': [[]], 'metadatas': [[]], 'distances': [[]], 'ids': [[]],
    }
    collection.get.return_value = {'ids': [], 'documents': [], 'metadatas': []}
    client.is_healthy.return_value = True
    return client


@pytest.mark.parametrize(
    'operation',
    ['query', 'query_lexical', 'ingest', 'delete_collection', 'get', 'delete'],
)
async def test_deferred_connection_does_not_block_event_loop(monkeypatch, operation):
    entered, release = threading.Event(), threading.Event()
    progress_while_connecting = None
    construction_thread = None
    loop_thread = threading.current_thread()
    attempts = 0
    client = mock_client()

    def create_client(*_args):
        nonlocal attempts, construction_thread
        attempts += 1
        if attempts == 1:
            raise ValueError('Could not connect to a Chroma server. Are you sure it is running?')
        construction_thread = threading.current_thread()
        entered.set()
        assert release.wait(10), 'test never released connection establishment'
        return client

    monkeypatch.setattr(ChromaDBAdapter, '_create_client', create_client)
    adapter = ChromaDBAdapter(
        'chroma.test', embeddings=MockEmbeddingsPort(), defer_connect_errors=True,
    )

    async def observe():
        nonlocal progress_while_connecting
        assert await asyncio.to_thread(entered.wait, 10)
        progress_while_connecting = not release.is_set()
        release.set()

    call = asyncio.create_task(make_call(adapter, operation))
    observer = asyncio.create_task(observe())
    try:
        await asyncio.wait_for(asyncio.gather(call, observer), timeout=10)
    finally:
        release.set()
    assert progress_while_connecting is True
    assert construction_thread is not None
    assert construction_thread is not loop_thread
    assert attempts == 2


async def test_failed_deferred_connection_is_retried_on_next_call(monkeypatch):
    attempts = 0
    client = mock_client()
    client.get_or_create_collection.return_value.query.return_value = {
        'documents': [['Recovered']], 'metadatas': [[{}]],
        'distances': [[0.0]], 'ids': [['1']],
    }

    def create_client(*_args):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ValueError('Could not connect to a Chroma server. Are you sure it is running?')
        return client

    monkeypatch.setattr(ChromaDBAdapter, '_create_client', create_client)
    adapter = ChromaDBAdapter(
        'chroma.test', embeddings=MockEmbeddingsPort(), defer_connect_errors=True,
    )
    assert attempts == 1
    assert not adapter.is_healthy()

    with pytest.raises(ValueError, match='Could not connect'):
        await adapter.query('knowledge', ['first'])
    assert attempts == 2
    assert not adapter.is_healthy()

    result = await adapter.query('knowledge', ['second'])
    assert attempts == 3
    assert result.documents == [['Recovered']]
    assert adapter.is_healthy()


async def test_concurrent_first_calls_create_one_client(monkeypatch):
    entered, release, second_created = threading.Event(), threading.Event(), threading.Event()
    attempts = 0
    first_client, second_client = mock_client(), mock_client()

    def create_client(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError('Could not connect to a Chroma server. Are you sure it is running?')
        if attempts == 2:
            entered.set()
            assert release.wait(5), 'test never released connection establishment'
            return first_client
        second_created.set()
        return second_client

    ensure_client = ChromaDBAdapter._ensure_client
    both_resolving = threading.Barrier(2)

    def synchronized_ensure(adapter):
        both_resolving.wait(timeout=2)
        return ensure_client(adapter)

    monkeypatch.setattr(ChromaDBAdapter, '_create_client', create_client)
    monkeypatch.setattr(ChromaDBAdapter, '_ensure_client', synchronized_ensure)
    adapter = ChromaDBAdapter(
        'chroma.test', embeddings=MockEmbeddingsPort(), defer_connect_errors=True,
    )
    assert attempts == 1

    calls = [asyncio.create_task(adapter.get('knowledge')) for _ in range(2)]
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.sleep(0.05)
        assert not second_created.is_set()
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*calls), timeout=2)
    assert attempts == 2
    assert not second_created.is_set()
    assert [result.ids for result in results] == [[], []]
    assert first_client.get_or_create_collection.call_count == 2
    second_client.get_or_create_collection.assert_not_called()
