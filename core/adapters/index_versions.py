"""Phoenix index publication and request-local collection capabilities."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from nats.js.api import KeyValueConfig, StorageType
from nats.js.errors import APIError, BucketNotFoundError, KeyNotFoundError, KeyWrongLastSequenceError
from pydantic import BaseModel, ConfigDict, Field

from core.events.ingestion import CoreSpaceIngestion, CoreWebsiteBatchIngestion
from core.events.input import Input
from core.failure_reason import KnowledgeUnavailableError

logger = logging.getLogger(__name__)
BUCKET = 'VC_INDEX_VERSIONS'
COLLECTION = re.compile(r'^vcv1-([a-f0-9]{64})-([1-9][0-9]*)-([1-9][0-9]*)-([a-f0-9]{32})$')
GUIDANCE_GROUP = '__phoenix_guidance_websites__'
GUIDANCE_SOURCES = ('alkem.io-knowledge', 'welcome.alkem.io-knowledge', 'www.alkemio.org-knowledge')
CLEANUP_INTERVAL = 60
CLEANUP_PAGE_SIZE = 100
LEASE_GRACE = 60


class Superseded(Exception):
    """The ordered delivery no longer owns publication."""


class ObsoleteCommand(Superseded):
    """A later stream command already owns this source, even on redelivery."""


def source_key(logical: str) -> str:
    return 's.' + hashlib.sha256(logical.encode()).hexdigest()


def _maintenance_key(logical: str) -> str:
    if logical != GUIDANCE_GROUP:
        if not isinstance(logical, str) or not logical.endswith('-knowledge'):
            raise ValueError('invalid maintenance source')
        if logical != f'{UUID(logical[:-10])}-knowledge':
            raise ValueError('noncanonical maintenance source')
    return source_key(logical)


def event_sources(event: Input | CoreSpaceIngestion | CoreWebsiteBatchIngestion) -> list[str]:
    if isinstance(event, CoreWebsiteBatchIngestion):
        return list(GUIDANCE_SOURCES)
    if isinstance(event, CoreSpaceIngestion):
        return [f'{event.body_of_knowledge_id}-knowledge']
    if event.engine == 'guidance':
        return list(GUIDANCE_SOURCES)
    return [f'{event.body_of_knowledge_id}-knowledge'] if event.body_of_knowledge_id else []


def generation_names(logicals: list[str], generation: str | None) -> dict[str, str | None]:
    if logicals == list(GUIDANCE_SOURCES):
        return {logical: f'{generation}-{i}' if generation else None for i, logical in enumerate(logicals)}
    return {logical: generation for logical in logicals}


class Reader(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    generation: str
    expires: float


class SourceState(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    order: list[int] = Field(default_factory=lambda: [0, 0], min_length=2, max_length=2)
    owner: str | None = None
    active: str | None = None
    knowledge_revision: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$', repr=False)
    expires: float = 0.0
    readers: dict[str, Reader] = Field(default_factory=dict)


@dataclass(frozen=True)
class Claim:
    key: str
    generation: str


@dataclass
class VersionScope:
    versions: IndexVersions
    names: dict[str, str | None]
    writable: bool = False
    deadline: float = float('inf')
    stores: set[Any] = field(default_factory=set)
    _token: Token | None = field(init=False, default=None)

    async def __aenter__(self):
        self._token = _scope.set(self)
        return self

    async def __aexit__(self, *_args):
        assert self._token is not None
        self.versions.stores.update(self.stores)
        _scope.reset(self._token)


_scope: ContextVar[VersionScope | None] = ContextVar('phoenix_index_versions', default=None)


def resolve_collection(store: Any, logical: str, *, write: bool = False) -> str | None:
    scope = _scope.get()
    if scope is None:
        return logical
    scope.stores.add(store)
    if time.monotonic() >= scope.deadline:
        raise TimeoutError('knowledge scope expired')
    if logical not in scope.names or (write and not scope.writable):
        raise KnowledgeUnavailableError('knowledge source outside invocation scope')
    return scope.names[logical]


class IndexVersions:
    def __init__(self, kv: Any):
        self.kv = kv
        self.stores: set[Any] = set()
        self._cleanup_offsets: dict[Any, int] = {}

    @classmethod
    async def open(cls, js: Any) -> IndexVersions:
        try:
            kv = await js.key_value(BUCKET)
        except BucketNotFoundError:
            try:
                kv = await js.create_key_value(KeyValueConfig(
                    bucket=BUCKET, storage=StorageType.FILE, replicas=1, history=1,
                    max_bytes=16 * 1024 * 1024,
                ))
            except APIError:
                # Another worker may have created the identical bucket. If the
                # broker is unavailable, the lookup also fails and startup stops.
                kv = await js.key_value(BUCKET)
        return cls(kv)

    async def _load(self, key: str) -> tuple[SourceState, int]:
        try:
            entry = await self.kv.get(key)
        except KeyNotFoundError:
            return SourceState(), 0
        state = SourceState.model_validate_json(entry.value)
        if state.model_fields_set != set(SourceState.model_fields):
            raise KnowledgeUnavailableError('incomplete index metadata')
        if state.active is None and state.knowledge_revision is not None:
            raise KnowledgeUnavailableError('revision without published generation')
        if any(n < 0 for n in state.order):
            raise KnowledgeUnavailableError('invalid index order')
        for generation in [state.owner, state.active, *(r.generation for r in state.readers.values())]:
            if generation is None:
                continue
            match = COLLECTION.fullmatch(generation)
            if match is None or 's.' + match[1] != key or [int(match[2]), int(match[3])] > state.order:
                raise KnowledgeUnavailableError('invalid index generation')
        if state.owner:
            match = COLLECTION.fullmatch(state.owner)
            assert match is not None
            if [int(match[2]), int(match[3])] != state.order:
                raise KnowledgeUnavailableError('invalid index owner')
        return state, entry.revision

    async def _save(self, key: str, state: SourceState, revision: int) -> None:
        data = state.model_dump_json().encode()
        if revision:
            await self.kv.update(key, data, last=revision)
        else:
            await self.kv.create(key, data)

    async def published(self, logical: str) -> str | None:
        """Read an existing maintenance source without acquiring a lease."""
        state, revision = await self._load(_maintenance_key(logical))
        if not revision:
            raise ValueError('missing index metadata')
        return state.active

    async def retire(self, logical: str, expected_generation: str, through_sequence: int) -> None:
        """Retire a confirmed unused publication with one CAS; preserve readers."""
        key = _maintenance_key(logical)
        if type(through_sequence) is not int or through_sequence < 1:
            raise ValueError('invalid retirement sequence')
        state, revision = await self._load(key)
        if not revision:
            raise ValueError('missing index metadata')
        if not expected_generation or state.active != expected_generation:
            raise ValueError('published generation confirmation mismatch')
        if state.owner is not None and state.owner != state.active:
            raise ValueError('competing index writer')
        if through_sequence < state.order[0]:
            raise ValueError('retirement sequence precedes index order')
        # Fence every delivery through the inclusive sequence, but let the next
        # stream command claim with delivery 1 after independent re-approval.
        state.order = [through_sequence + 1, 0]
        state.active = None
        state.knowledge_revision = None
        state.owner = None
        state.expires = 0.0
        await self._save(key, state, revision)

    async def claim(self, logical: str, order: tuple[int, int], timeout: float) -> Claim:
        if any(type(n) is not int or n < 1 for n in order):
            raise ValueError('invalid delivery order')
        key = source_key(logical)
        generation = f'vcv1-{key[2:]}-{order[0]}-{order[1]}-{uuid4().hex}'
        while True:
            state, revision = await self._load(key)
            if order[0] < state.order[0]:
                raise ObsoleteCommand
            if list(order) <= state.order:
                raise Superseded
            state.order = list(order)
            state.owner = generation
            state.expires = time.time() + timeout + LEASE_GRACE
            try:
                await self._save(key, state, revision)
                return Claim(key, generation)
            except KeyWrongLastSequenceError:
                continue

    async def activate(self, claim: Claim, knowledge_revision: str | None = None) -> None:
        while True:
            state, revision = await self._load(claim.key)
            if state.owner != claim.generation or state.expires <= time.time():
                raise Superseded
            state.active = claim.generation
            state.knowledge_revision = knowledge_revision
            try:
                await self._save(claim.key, state, revision)
                return
            except KeyWrongLastSequenceError:
                continue

    async def abandon(self, claim: Claim) -> None:
        while True:
            state, revision = await self._load(claim.key)
            if state.owner != claim.generation:
                raise Superseded
            state.owner = None
            try:
                await self._save(claim.key, state, revision)
                return
            except KeyWrongLastSequenceError:
                continue

    @asynccontextmanager
    async def read_scope(self, logicals: list[str], timeout: float, knowledge_revision: str | None = None):
        reader = uuid4().hex
        names: dict[str, str | None] = {}
        deadline = time.monotonic() + timeout
        keys: list[str] = []
        try:
            groups = [(GUIDANCE_GROUP, logicals)] if logicals == list(GUIDANCE_SOURCES) else [
                (logical, [logical]) for logical in logicals
            ]
            for logical, members in groups:
                key = source_key(logical)
                while True:
                    state, revision = await self._load(key)
                    names.update(generation_names(members, state.active))
                    if state.active is None:
                        if knowledge_revision is not None:
                            raise KnowledgeUnavailableError('knowledge revision without published generation')
                        break
                    if state.knowledge_revision != knowledge_revision:
                        raise KnowledgeUnavailableError('knowledge revision mismatch')
                    state.readers[reader] = Reader(generation=state.active, expires=time.time() + timeout + LEASE_GRACE)
                    try:
                        await self._save(key, state, revision)
                        keys.append(key)
                        break
                    except KeyWrongLastSequenceError:
                        continue
            async with VersionScope(self, names, deadline=deadline) as scope:
                yield scope
                if time.monotonic() >= deadline:
                    raise TimeoutError('knowledge scope expired')
        finally:
            for key in keys:
                try:
                    while True:
                        state, revision = await self._load(key)
                        state.readers.pop(reader, None)
                        try:
                            await self._save(key, state, revision)
                            break
                        except KeyWrongLastSequenceError:
                            continue
                except Exception as exc:
                    # Expiring leases cover crashed readers and failed release.
                    logger.warning('Index reader release failed: %s', type(exc).__name__)

    async def cleanup(self, store: Any) -> None:
        # One page per sweep bounds catalog growth; the timeout also bounds CAS
        # contention. Failed or cancelled pages resume at their original offset.
        async with asyncio.timeout(CLEANUP_INTERVAL):
            offset = self._cleanup_offsets.get(store, 0)
            collections = await store._retry(
                lambda: store._client.list_collections(limit=CLEANUP_PAGE_SIZE, offset=offset),
            )
            deleted = 0
            invalid: set[str] = set()
            for collection in collections:
                name = collection.name
                base = name
                if name.endswith(('-0', '-1', '-2')):
                    candidate = name[:-2]
                    group = COLLECTION.fullmatch(candidate)
                    if group is not None and 's.' + group[1] == source_key(GUIDANCE_GROUP):
                        base = candidate
                match = COLLECTION.fullmatch(base)
                if match is None:
                    continue
                key = 's.' + match[1]
                order = [int(match[2]), int(match[3])]
                while key not in invalid:
                    try:
                        state, revision = await self._load(key)
                    except ValueError as exc:
                        # An unreadable record is not deletion authority either.
                        # Keep this source's collections; broker errors still
                        # propagate and retry the page.
                        logger.warning('Index cleanup deferred: %s', type(exc).__name__)
                        invalid.add(key)
                        break
                    if revision == 0:
                        break  # Missing registry is a restore incident, not deletion authority.
                    now = time.time()
                    before = state.model_dump_json()
                    if state.owner and state.expires <= now:
                        state.owner = None
                    state.readers = {k: r for k, r in state.readers.items() if r.expires > now}
                    protected = {state.active, state.owner, *(r.generation for r in state.readers.values())}
                    retained = base in protected or order > state.order
                    if retained and before == state.model_dump_json():
                        break
                    try:
                        # CAS retires an expired owner and races reader acquisition
                        # on the same record before authorizing an irreversible delete.
                        await self._save(key, state, revision)
                    except KeyWrongLastSequenceError:
                        continue
                    if retained:
                        break
                    await store._delete_physical_collection(name)
                    deleted += 1
                    break
            # Successful deletes shift subsequent entries into this page's range.
            self._cleanup_offsets[store] = (
                offset + len(collections) - deleted if len(collections) == CLEANUP_PAGE_SIZE else 0
            )

    async def sweep(self) -> None:
        for store in tuple(self.stores):
            try:
                await self.cleanup(store)
            except Exception as exc:
                logger.warning('Index cleanup deferred: %s', type(exc).__name__)
