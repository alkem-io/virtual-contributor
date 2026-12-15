"""Internal retirement preserves registry fences and reader leases without services."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nats.js.errors import KeyWrongLastSequenceError

from core.adapters.index_versions import (
    GUIDANCE_GROUP,
    GUIDANCE_SOURCES,
    IndexVersions,
    ObsoleteCommand,
    Reader,
    Superseded,
    VersionScope,
    generation_names,
)
from tests.core.test_index_versions import MemoryKV, chroma

OWNED = '12345678-1234-5678-9abc-123456789abc-knowledge'
SPACE = '87654321-4321-8765-abcd-cba987654321-knowledge'


@pytest.mark.parametrize('logical,digest', [(OWNED, None), (SPACE, 'a' * 64), (GUIDANCE_GROUP, None)])
async def test_retirement_preserves_readers_until_cleanup_and_fences_old_deliveries(logical, digest):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    sources = list(GUIDANCE_SOURCES) if logical == GUIDANCE_GROUP else [logical]
    claim = await versions.claim(logical, (10, 2), 30)
    async with VersionScope(versions, generation_names(sources, claim.generation), writable=True):
        for source in sources:
            await adapter.ingest(source, ['published'], [{}], ['doc'], [[0.1]])
    await versions.activate(claim, digest)
    async with versions.read_scope(sources, 30, digest):
        before, _ = await versions._load(claim.key)
        assert before.owner == before.active == claim.generation
        kv.update = AsyncMock(wraps=kv.update)
        assert await versions.published(logical) == claim.generation
        kv.update.assert_not_awaited()
        await versions.retire(logical, claim.generation, 20)
        kv.update.assert_awaited_once()
        retired, _ = await versions._load(claim.key)
        assert retired.order == [21, 0]
        assert retired.active is retired.knowledge_revision is retired.owner is None
        assert retired.expires == 0
        assert retired.readers == before.readers
        assert await versions.published(logical) is None
        assert set(kv.entries) == {claim.key}
        adapter._client.delete_collection.assert_not_called()
        await versions.cleanup(adapter)
        assert set(rows) == set(generation_names(sources, claim.generation).values())
        for source in sources:
            assert (await adapter.get(source)).documents == ['published']
        # A linked question needs a matching publication; other sources stay empty.
        if digest is not None:
            with pytest.raises(ValueError, match='without published generation'):
                async with versions.read_scope(sources, 30, digest):
                    pytest.fail('unpublished linked source must not run a handler')
        else:
            async with versions.read_scope(sources, 30):
                for source in sources:
                    assert (await adapter.get(source)).documents == []
        for sequence in [1, 10, 19, 20]:
            with pytest.raises(ObsoleteCommand):
                await versions.claim(logical, (sequence, 999), 30)
        with pytest.raises(Superseded):
            await versions.activate(claim, digest)
    await versions.cleanup(adapter)
    assert rows == {}
    assert set(kv.entries) == {claim.key}
    # Independent re-approval is external; a genuinely newer delivery can claim.
    newer = await versions.claim(logical, (21, 1), 30)
    await versions.activate(newer, digest)
    assert await versions.published(logical) == newer.generation


@pytest.mark.parametrize('logical', [
    '', 'arbitrary-collection', 'source-knowledge', 'alkem.io-knowledge',
    'welcome.alkem.io-knowledge', 'www.alkemio.org-knowledge', GUIDANCE_GROUP + '-0',
    OWNED.upper(), OWNED.replace('-', '', 4), '{' + OWNED[:-10] + '}-knowledge',
    ' ' + OWNED, OWNED + '\n', OWNED + '-0', OWNED[:-10],
    'vcv1-' + 'a' * 64 + '-1-1-' + 'b' * 32, None, 123,
])
async def test_maintenance_rejects_noncanonical_or_arbitrary_names_without_lookup(logical):
    kv = MemoryKV()
    kv.get = AsyncMock(side_effect=AssertionError('unexpected lookup'))
    versions = IndexVersions(kv)
    with pytest.raises(ValueError):
        await versions.published(logical)
    with pytest.raises(ValueError):
        await versions.retire(logical, 'generation', 1)
    kv.get.assert_not_awaited()
    assert not kv.entries


@pytest.mark.parametrize('sequence', [0, -1, True, False, 10.0, '10', None, 9])
async def test_retirement_rejects_invalid_or_older_stream_sequence(sequence):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    claim = await versions.claim(OWNED, (10, 99), 30)
    await versions.activate(claim)
    before = dict(kv.entries)
    kv.update = AsyncMock(wraps=kv.update)
    with pytest.raises(ValueError):
        await versions.retire(OWNED, claim.generation, sequence)
    assert kv.entries == before
    kv.update.assert_not_awaited()


@pytest.mark.parametrize('confirmation', ['', None, 'wrong', 'foreign', 'stale'])
async def test_retirement_requires_exact_nonempty_current_generation(confirmation):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    old = await versions.claim(OWNED, (1, 1), 30)
    await versions.activate(old)
    current = await versions.claim(OWNED, (2, 1), 30)
    await versions.activate(current)
    foreign = await versions.claim(SPACE, (3, 1), 30)
    expected = {'foreign': foreign.generation, 'stale': old.generation}.get(confirmation, confirmation)
    before = dict(kv.entries)
    kv.update = AsyncMock(wraps=kv.update)
    with pytest.raises(ValueError):
        await versions.retire(OWNED, expected, 3)
    kv.update.assert_not_awaited()
    assert kv.entries == before


@pytest.mark.parametrize('expired', [False, True])
async def test_retirement_never_discards_a_competing_refresh_even_if_expired(expired):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    active = await versions.claim(OWNED, (1, 1), 30)
    await versions.activate(active)
    writer = await versions.claim(OWNED, (2, 1), -1000 if expired else 30)
    before = dict(kv.entries)
    kv.update = AsyncMock(wraps=kv.update)
    with pytest.raises(ValueError):
        await versions.retire(OWNED, active.generation, 2)
    kv.update.assert_not_awaited()
    assert kv.entries == before
    assert (await versions._load(active.key))[0].owner == writer.generation


async def test_retirement_accepts_abandoned_writer_and_exact_last_sequence():
    versions = IndexVersions(MemoryKV())
    active = await versions.claim(OWNED, (10, 99), 30)
    await versions.activate(active)
    writer = await versions.claim(OWNED, (11, 99), 30)
    await versions.abandon(writer)
    await versions.retire(OWNED, active.generation, 11)
    assert (await versions._load(active.key))[0].order == [12, 0]


@pytest.mark.parametrize('state', [
    'missing', 'incomplete', 'invalid-json', 'foreign-active', 'bad-order',
    'bad-owner', 'bad-reader', 'empty-active', 'revision-without-active', 'no-active',
])
async def test_maintenance_fails_closed_on_missing_corrupt_or_unpublished_state(state):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    claim = await versions.claim(OWNED, (10, 1), 30)
    await versions.activate(claim)
    if state == 'missing':
        kv.entries.clear()
    else:
        record = json.loads(kv.entries[claim.key].value)
        if state == 'incomplete':
            record.pop('knowledge_revision')
        elif state == 'foreign-active':
            other = await versions.claim(SPACE, (1, 1), 30)
            record['active'] = other.generation
        elif state == 'bad-order':
            record['order'] = [-1, 1]
        elif state == 'bad-owner':
            record['owner'] = claim.generation.replace('-10-1-', '-9-1-')
        elif state == 'bad-reader':
            record['readers'] = {'bad': {'generation': 'arbitrary-collection', 'expires': 10**12}}
        elif state == 'empty-active':
            record['active'] = ''
        elif state == 'revision-without-active':
            record['active'] = None
            record['knowledge_revision'] = 'a' * 64
        elif state == 'no-active':
            record['active'] = None
        value = b'{' if state == 'invalid-json' else json.dumps(record).encode()
        kv.entries[claim.key] = SimpleNamespace(value=value, revision=kv.revision)
    before = dict(kv.entries)
    kv.update = AsyncMock(wraps=kv.update)
    if state == 'no-active':
        assert await versions.published(OWNED) is None
    else:
        with pytest.raises(ValueError):
            await versions.published(OWNED)
    with pytest.raises(ValueError):
        await versions.retire(OWNED, claim.generation, 10)
    kv.update.assert_not_awaited()
    assert kv.entries == before


@pytest.mark.parametrize('operation', ['published', 'retire'])
async def test_maintenance_propagates_unavailable_registry(operation):
    kv = MemoryKV()
    kv.get = AsyncMock(side_effect=TimeoutError('unavailable'))
    versions = IndexVersions(kv)
    with pytest.raises(TimeoutError):
        if operation == 'published':
            await versions.published(OWNED)
        else:
            await versions.retire(OWNED, 'confirmation', 10)
    assert not kv.entries


@pytest.mark.parametrize('race', ['reader', 'writer', 'publication', 'cleanup'])
async def test_retirement_cas_race_fails_once_without_retry_or_discarding_changes(race):
    kv = MemoryKV()
    versions = IndexVersions(kv)
    active = await versions.claim(OWNED, (10, 1), 30)
    await versions.activate(active)
    original_update = kv.update
    raced = None

    async def conflicting_update(key, value, last):
        nonlocal raced
        # A concurrent CAS after the maintenance read changes the same record.
        state, revision = await versions._load(key)
        if race == 'reader':
            state.readers['concurrent'] = Reader(generation=active.generation, expires=10**12)
        elif race in ('writer', 'publication'):
            state.order = [11, 1]
            state.owner = active.generation.replace('-10-1-', '-11-1-')
            if race == 'publication':
                state.active = state.owner
        else:
            state.owner = None  # Cleanup expires the published owner's lease.
        await original_update(key, state.model_dump_json().encode(), last=revision)
        raced = kv.entries[key]
        return await original_update(key, value, last=last)

    kv.update = AsyncMock(side_effect=conflicting_update)
    with pytest.raises(KeyWrongLastSequenceError):
        await versions.retire(OWNED, active.generation, 20)
    kv.update.assert_awaited_once()
    assert kv.entries[active.key] is raced
    assert await versions.published(OWNED) is not None


async def test_retirement_lost_cas_ack_propagates_without_retry():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    active = await versions.claim(OWNED, (10, 1), 30)
    await versions.activate(active)

    async def lost_ack(_key, _value):
        raise TimeoutError('accepted update, lost acknowledgement')

    kv.after_update = lost_ack
    kv.update = AsyncMock(wraps=kv.update)
    with pytest.raises(TimeoutError):
        await versions.retire(OWNED, active.generation, 10)
    kv.update.assert_awaited_once()
    assert await versions.published(OWNED) is None
    assert (await versions._load(active.key))[0].order == [11, 0]


async def test_retirement_keeps_readers_of_older_generations_and_expired_readers_until_cleanup():
    kv = MemoryKV()
    versions = IndexVersions(kv)
    adapter, rows = chroma()
    old = await versions.claim(OWNED, (1, 1), 30)
    await versions.activate(old)
    rows[old.generation] = {}
    async with versions.read_scope([OWNED], 30):
        active = await versions.claim(OWNED, (2, 1), 30)
        await versions.activate(active)
        rows[active.generation] = {}
        state, revision = await versions._load(active.key)
        state.readers['expired'] = Reader(generation=active.generation, expires=0.0)
        await versions._save(active.key, state, revision)
        before = dict(state.readers)
        await versions.retire(OWNED, active.generation, 2)
        assert (await versions._load(active.key))[0].readers == before
        await versions.cleanup(adapter)
        assert set(rows) == {old.generation}
        assert 'expired' not in (await versions._load(active.key))[0].readers
    await versions.cleanup(adapter)
    assert rows == {}
