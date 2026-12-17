"""Chroma reads cancel promptly; mutations stay owned until their threads settle."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from core.adapters.chromadb import ChromaDBAdapter


@pytest.mark.parametrize('operation', ['ingest', 'delete', 'delete_collection'])
@pytest.mark.parametrize('mutation_fails', [False, True])
async def test_repeated_cancellation_drains_mutation_without_retry(operation, mutation_fails):
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    def mutate(*args, **kwargs):
        nonlocal calls
        calls += 1
        loop.call_soon_threadsafe(started.set)
        if not release.wait(2):
            raise RuntimeError('test did not release mutation')
        if mutation_fails:
            raise RuntimeError('mutation failed while draining')

    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._client = Mock(delete_collection=mutate)
    adapter._client.get_or_create_collection.return_value = Mock(upsert=mutate, delete=mutate)
    adapter._distance_fn = 'cosine'
    if operation == 'ingest':
        call = adapter.ingest('knowledge', ['text'], [{}], ['id'], [[0.1]])
    elif operation == 'delete':
        call = adapter.delete('knowledge', ids=['id'])
    else:
        call = adapter.delete_collection('knowledge')
    task = asyncio.create_task(call)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls == 1


@pytest.mark.parametrize('operation', ['get', 'query', 'query_lexical'])
@pytest.mark.parametrize('read_fails', [False, True])
async def test_stalled_read_does_not_hold_pipeline_timeout(operation, read_fails):
    started, release, settled = asyncio.Event(), threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    def read(*args, **kwargs):
        nonlocal calls
        calls += 1
        loop.call_soon_threadsafe(started.set)
        try:
            if not release.wait(5):
                raise RuntimeError('test did not release read')
            if read_fails:
                raise RuntimeError('read failed after timeout')
            return {}
        finally:
            settled.set()

    adapter = ChromaDBAdapter.__new__(ChromaDBAdapter)
    adapter._client = Mock()
    adapter._client.get_or_create_collection.return_value = Mock(get=read, query=read)
    adapter._distance_fn = 'cosine'
    adapter._embeddings = Mock()
    adapter._embeddings.embed_query = AsyncMock(return_value=[[0.1]])
    if operation == 'get':
        call = adapter.get('knowledge')
    elif operation == 'query':
        call = adapter.query('knowledge', ['question'])
    else:
        call = adapter.query_lexical('knowledge', ['question'])
    task = asyncio.create_task(call)
    deadline = None
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        deadline = asyncio.create_task(asyncio.wait_for(task, timeout=0.01))
        completed, _ = await asyncio.wait({deadline}, timeout=0.25)
        assert deadline in completed, 'pipeline timeout waited for the stalled Chroma read'
        with pytest.raises(TimeoutError):
            await deadline
        assert not release.is_set()
    finally:
        release.set()
        await asyncio.gather(deadline or task, return_exceptions=True)
        assert await asyncio.to_thread(settled.wait, 1)
    assert calls == 1
