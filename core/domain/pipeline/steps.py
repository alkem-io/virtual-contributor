"""Concrete pipeline step implementations."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, replace

from langchain_text_splitters import RecursiveCharacterTextSplitter

from core.domain.ingest_pipeline import Chunk, DocumentMetadata
from core.domain.pipeline.chunk_strategy import (
    EMBEDDING_TYPE_CHUNK,
    ChunkStrategy,
    is_content,
    resolve_strategy,
)
from core.domain.pipeline.engine import PipelineContext, StoreDeadlineExceeded
from core.failure_reason import KnowledgeUnavailableError
from core.domain.pipeline.prompts import (
    BOK_MAP_TEMPLATE,
    BOK_OVERVIEW_SYSTEM,
    BOK_REDUCE_SYSTEM,
    BOK_REDUCE_TEMPLATE,
    DOCUMENT_MAP_TEMPLATE,
    DOCUMENT_REDUCE_SYSTEM,
    DOCUMENT_REDUCE_TEMPLATE,
    DOCUMENT_REFINE_SYSTEM,
)
from core.ports.embeddings import EmbeddingsPort
from core.ports.knowledge_store import KnowledgeStorePort
from core.ports.llm import LLMPort

logger = logging.getLogger(__name__)

#: Document id of the whole-corpus overview, written by
#: ``BodyOfKnowledgeSummaryStep``.
_BOK_SUMMARY_DOCUMENT_ID = "body-of-knowledge-summary"

#: Suffix ``DocumentSummaryStep`` appends when deriving a per-document summary.
_SUMMARY_DOCUMENT_ID_SUFFIX = "-summary"


def _is_derived_document_id(document_id: str | None) -> bool:
    """Whether an id belongs to a generated summary rather than real content.

    Summaries are identified by their label, but a legacy entry written before
    that label existed carries no label at all — only its synthetic id gives it
    away. Both conventions are checked here so the two summarisation steps and
    this classification cannot drift apart.
    """
    if not document_id:
        return False
    return (
        document_id == _BOK_SUMMARY_DOCUMENT_ID
        or document_id.endswith(_SUMMARY_DOCUMENT_ID_SUFFIX)
    )


# ---------------------------------------------------------------------------
# Hierarchy metadata
# ---------------------------------------------------------------------------

#: snake_case attribute -> stored camelCase key, for the five optional
#: identity/name fields. ``depth`` is handled separately: it is an int that is
#: always written.
_HIERARCHY_STRING_KEYS: tuple[tuple[str, str], ...] = (
    ("space_id", "spaceId"),
    ("space_name", "spaceName"),
    ("subspace_id", "subspaceId"),
    ("subspace_name", "subspaceName"),
    ("callout_id", "calloutId"),
)


def has_position(metadata: DocumentMetadata) -> bool:
    """Whether this content sits anywhere in a space tree.

    Position is **all-or-nothing**: content with no tree position (website
    ingestion) stores no position fields at all and is excluded from the
    fingerprint's position segments. The two must agree — if the fingerprint
    ignored position while the metadata still wrote ``depth``, an unchanged
    entry would keep its old id, the store would skip the write, and the
    ``depth`` would be silently discarded. That is precisely the failure this
    feature exists to fix, so the same predicate governs both.
    """
    return bool(
        metadata.space_id
        or metadata.subspace_id
        or metadata.callout_id
        or metadata.depth
    )


def hierarchy_metadata(metadata: DocumentMetadata) -> dict:
    """Render a document's tree position as storable metadata.

    The store accepts only scalar values and rejects ``None``, failing the
    whole batch it belongs to — so an unknown field is **omitted** rather than
    written as ``None`` or a blank sentinel.

    ``depth`` is written whenever the content has a position at all, including
    its falsy ``0`` (a root space, a root-level callout) — guarding it with a
    truthiness test would drop it from exactly those entries. Content with no
    position whatsoever stores no position fields, matching what the
    fingerprint sees, so nothing can be silently discarded.

    Every path that writes to the knowledge store goes through here, so a new
    field cannot be added to one writer and forgotten in another.
    """
    if not has_position(metadata):
        return {}
    rendered: dict = {}
    for attr, key in _HIERARCHY_STRING_KEYS:
        value = getattr(metadata, attr, None)
        if not value:
            continue
        # Enforce the whole scalar contract, not just the None half: a nested
        # value would be rejected by the store and take its entire batch with
        # it, so drop it here and say so rather than lose up to 50 chunks.
        if not isinstance(value, (str, int, float, bool)):
            logger.warning(
                "Dropping non-scalar %s on document %s: %r",
                key, getattr(metadata, "document_id", "?"), type(value).__name__,
            )
            continue
        rendered[key] = value
    # depth is never dropped: a positioned entry missing it would be invisible
    # to a depth filter, which is the silent gap the contract exists to
    # prevent — and it would go missing precisely when something upstream is
    # already wrong. Anything unusable is coerced to the root tier, loudly.
    # bool is excluded deliberately: it is a subclass of int, and storing True
    # would fail a `{"depth": 1}` equality filter.
    depth = getattr(metadata, "depth", None)
    if isinstance(depth, int) and not isinstance(depth, bool):
        rendered["depth"] = depth
    elif isinstance(depth, float):
        rendered["depth"] = int(depth)
    else:
        logger.warning(
            "Unusable depth on document %s (%s); storing 0",
            getattr(metadata, "document_id", "?"), type(depth).__name__,
        )
        rendered["depth"] = 0
    return rendered


def _root_position(context: PipelineContext) -> tuple[str | None, str | None]:
    """Identify the ingest root from the documents already collected.

    Every document in one ingestion shares the same root, so any document
    carrying it answers the question. Prefer a depth-0 entry, which is the
    root's own description, and otherwise take the first document that names
    a space at all — content-only ingestions (a space with no description)
    still resolve correctly. Returns ``(None, None)`` when there is no tree
    position anywhere, which is the website case.
    """
    fallback: tuple[str | None, str | None] = (None, None)
    for source in (context.documents, context.chunks):
        for item in source:
            meta = item.metadata
            space_id = getattr(meta, "space_id", None)
            if not space_id:
                continue
            name = getattr(meta, "space_name", None)
            if getattr(meta, "depth", None) == 0:
                return space_id, name
            if fallback == (None, None):
                fallback = (space_id, name)
    return fallback


# ---------------------------------------------------------------------------
# Shared refine helper
# ---------------------------------------------------------------------------

async def _map_reduce_summarize(
    chunks: list[str],
    *,
    map_invoke,
    reduce_invoke,
    max_length: int,
    map_system: str,
    map_template: str,
    reduce_system: str,
    reduce_template: str,
    concurrency: int = 5,
    reduce_fanin: int = 6,
) -> str:
    """Parallel map + tree-reduce summarisation.

    The small ``map_invoke`` summarises each chunk in parallel (bounded
    by ``concurrency``); the larger ``reduce_invoke`` merges the mini
    summaries in batches of ``reduce_fanin`` until one remains.  Using
    different models lets each phase play to its strengths — fast
    per-chunk work vs. high-quality synthesis.

    Failures in any single map call are logged and skipped — a partial
    result is strictly better than none.  Reduce failures fall back to
    concatenation so we never return empty when we have data.
    """
    if not chunks:
        return ""
    if reduce_fanin < 2:
        raise ValueError("reduce_fanin must be >= 2")
    if len(chunks) == 1:
        try:
            return await map_invoke([
                {"role": "system", "content": map_system},
                {"role": "human", "content": map_template.format(
                    text=chunks[0], budget=max_length,
                )},
            ])
        except Exception as exc:
            logger.warning("Single-chunk summary failed: %s", exc)
            return ""

    # Map: per-chunk budget scales down so each mini stays small and
    # the reduce step gets manageable input.  Floor at 500 so short
    # summaries still carry meaningful facts.
    per_chunk_budget = max(500, max_length // max(2, len(chunks)))
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _map_one(idx: int, chunk: str) -> tuple[int, str | None]:
        async with sem:
            logger.debug(
                "Map chunk %d/%d start (%d chars)",
                idx + 1, len(chunks), len(chunk),
            )
            try:
                mini = await map_invoke([
                    {"role": "system", "content": map_system},
                    {"role": "human", "content": map_template.format(
                        text=chunk, budget=per_chunk_budget,
                    )},
                ])
                logger.debug(
                    "Map chunk %d/%d done (%d chars in → %d chars out)",
                    idx + 1, len(chunks), len(chunk), len(mini),
                )
                return idx, mini
            except Exception as exc:
                logger.warning(
                    "Map chunk %d/%d failed: %s", idx + 1, len(chunks), exc,
                )
                return idx, None

    mapped = await asyncio.gather(
        *[_map_one(i, c) for i, c in enumerate(chunks)]
    )
    minis = [m for _, m in sorted(mapped) if m]
    logger.info(
        "Map-reduce: %d/%d partial summaries produced",
        len(minis), len(chunks),
    )
    if not minis:
        return ""

    # Reduce: merge in fanin-sized batches until one summary remains.
    level = 0
    while len(minis) > 1:
        level += 1
        next_level: list[str] = []
        for i in range(0, len(minis), reduce_fanin):
            batch = minis[i : i + reduce_fanin]
            if len(batch) == 1:
                next_level.append(batch[0])
                continue
            try:
                merged = await reduce_invoke([
                    {"role": "system", "content": reduce_system},
                    {"role": "human", "content": reduce_template.format(
                        summaries="\n\n---\n\n".join(batch),
                        budget=max_length,
                    )},
                ])
                next_level.append(merged)
            except Exception as exc:
                logger.warning(
                    "Reduce level %d batch %d failed (%d inputs): %s; "
                    "falling back to concatenation",
                    level, i // reduce_fanin, len(batch), exc,
                )
                next_level.append("\n\n---\n\n".join(batch))
        logger.info(
            "Map-reduce: level %d reduced %d → %d",
            level, len(minis), len(next_level),
        )
        minis = next_level

    return minis[0]


async def _refine_summarize(
    chunks: list[str],
    llm_invoke,
    max_length: int,
    system_prompt: str,
    initial_template: str,
    subsequent_template: str,
) -> str:
    """Refine-pattern summarization with progressive length budgeting.

    If a refinement round fails after a partial summary has been built,
    the last successful summary is returned instead of raising.  A
    partial summary covering rounds 1..N-1 is strictly better than no
    summary at all.
    """
    if not chunks:
        return ""

    summary = ""
    for i, chunk in enumerate(chunks):
        progress = 1.0 if len(chunks) == 1 else i / (len(chunks) - 1)
        budget = int(max_length * (0.4 + 0.6 * progress))

        if i == 0:
            human = initial_template.format(budget=budget, text=chunk)
        else:
            human = subsequent_template.format(
                summary=summary, text=chunk, budget=budget,
            )

        try:
            summary = await llm_invoke([
                {"role": "system", "content": system_prompt},
                {"role": "human", "content": human},
            ])
            logger.debug(
                "Refine round %d/%d complete (%d chars)",
                i + 1, len(chunks), len(summary),
            )
        except Exception:
            if summary:
                logger.warning(
                    "Refine round %d/%d failed; returning partial summary "
                    "from %d completed round(s)",
                    i + 1, len(chunks), i,
                )
                return summary
            raise

    return summary


# ---------------------------------------------------------------------------
# ChunkStep
# ---------------------------------------------------------------------------

class ChunkStep:
    """Split documents, sizing and labelling each by what kind of content it is.

    A space description is a broad, self-contained statement of what a space is
    for; cut in half, neither half answers anything. A long post is the
    opposite — it holds many specifics that retrieve better separately. So the
    splitter is chosen per document kind rather than once for the corpus.

    The per-kind sizes are *overrides*: a kind with no size of its own uses
    whatever this step was constructed with, so retuning the global default
    still takes effect everywhere it should.
    """

    def __init__(
        self,
        chunk_size: int = 2000,
        chunk_overlap: int = 400,
    ) -> None:
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap

    @property
    def name(self) -> str:
        return "chunk"

    def _splitter_for(
        self, strategy: ChunkStrategy,
    ) -> RecursiveCharacterTextSplitter:
        size = (
            strategy.chunk_size
            if strategy.chunk_size is not None
            else self._chunk_size
        )
        overlap = (
            strategy.chunk_overlap
            if strategy.chunk_overlap is not None
            else self._chunk_overlap
        )
        # An overlap at or above the size is a misconfiguration the splitter
        # rejects outright. Clamp to zero — the neutral value, since the
        # configured one is meaningless — but say so loudly: silently running
        # at some invented overlap would multiply passages, and every extra
        # passage is an extra embedding paid for indefinitely.
        if overlap >= size:
            logger.warning(
                "Chunk overlap %d is not below chunk size %d; using 0. "
                "Check the configured chunk sizing.",
                overlap, size,
            )
            overlap = 0
        return RecursiveCharacterTextSplitter(
            chunk_size=size, chunk_overlap=overlap,
        )

    async def execute(self, context: PipelineContext) -> None:
        splitters: dict[tuple[int | None, int | None], RecursiveCharacterTextSplitter] = {}

        for doc in context.documents:
            try:
                strategy = resolve_strategy(doc.metadata.type)
                key = (strategy.chunk_size, strategy.chunk_overlap)
                splitter = splitters.get(key)
                if splitter is None:
                    splitter = self._splitter_for(strategy)
                    splitters[key] = splitter

                text_chunks = splitter.split_text(doc.content)
                if not text_chunks:
                    continue
                for i, text in enumerate(text_chunks):
                    # A document above its ceiling is still split, and every
                    # resulting passage keeps its kind's label — an overview
                    # never silently downgrades to a detail passage.
                    meta = replace(
                        doc.metadata, embedding_type=strategy.embedding_type,
                    )
                    context.chunks.append(
                        Chunk(content=text, metadata=meta, chunk_index=i)
                    )
            except Exception as exc:
                context.errors.append(
                    f"ChunkStep: chunking failed for {doc.metadata.document_id}: {exc}"
                )
                context.record_failure(exc)


# ---------------------------------------------------------------------------
# ContentHashStep
# ---------------------------------------------------------------------------


class ContentHashStep:
    """Compute SHA-256 content fingerprint for each content chunk."""

    @property
    def name(self) -> str:
        return "content_hash"

    async def execute(self, context: PipelineContext) -> None:
        for chunk in context.chunks:
            if not is_content(chunk.metadata.embedding_type):
                continue
            # Both the tree position and the passage label participate in the
            # fingerprint, and the fingerprint is the storage id. Either one
            # omitted means an entry already in the corpus keeps its old value
            # forever: the text is unchanged, so the id is unchanged, so the
            # write is skipped and the new value is computed and discarded.
            #
            # Display names are deliberately excluded — a rename would otherwise
            # re-embed an entire space for a label change. Names are
            # display-only; scoped retrieval filters on identities.
            #
            # Position is all-or-nothing. Content with no tree position at all
            # — website ingestion — stores no position fields and so keeps the
            # fingerprint it had before: there is nothing new to land, so
            # skipping the rewrite discards nothing.
            #
            # A plain chunk appends no label, keeping its current fingerprint,
            # so only passages whose label actually changes are rewritten
            # rather than the whole corpus. An absent label is the pre-label
            # spelling of "chunk" and is treated the same way.
            meta = chunk.metadata
            segments = [
                chunk.content,
                meta.title,
                meta.source,
                meta.type,
                meta.document_id,
            ]
            if has_position(meta):
                segments += [
                    meta.space_id or "",
                    meta.subspace_id or "",
                    meta.callout_id or "",
                    str(meta.depth),
                ]
            label = meta.embedding_type or EMBEDDING_TYPE_CHUNK
            if label != EMBEDDING_TYPE_CHUNK:
                segments.append(label)
            canonical = "\0".join(segments)
            chunk.content_hash = hashlib.sha256(
                canonical.encode("utf-8")
            ).hexdigest()


# ---------------------------------------------------------------------------
# ChangeDetectionStep
# ---------------------------------------------------------------------------


class ChangeDetectionStep:
    """Query store for existing chunks, mark unchanged, identify orphans."""

    def __init__(self, knowledge_store_port: KnowledgeStorePort) -> None:
        self._store = knowledge_store_port

    @property
    def name(self) -> str:
        return "change_detection"

    async def execute(self, context: PipelineContext) -> None:
        try:
            await self._detect(context)
        except StoreDeadlineExceeded:
            raise
        except Exception as exc:
            logger.warning(
                "Change detection failed, treating all chunks as new: %s", exc
            )
            context.errors.append(
                f"ChangeDetectionStep: store read failed: {exc}"
            )
            context.record_failure(KnowledgeUnavailableError(*exc.args))
            context.unchanged_chunk_hashes.clear()
            context.orphan_ids.clear()
            context.removed_document_ids.clear()
            context.changed_document_ids.clear()
            context.chunks_skipped = 0
            for chunk in context.chunks:
                if is_content(chunk.metadata.embedding_type):
                    chunk.embedding = None

    async def _detect(self, context: PipelineContext) -> None:
        # Collect current document IDs from content chunks
        current_doc_ids: set[str] = set()
        chunks_by_doc: dict[str, list] = {}
        for chunk in context.chunks:
            if not is_content(chunk.metadata.embedding_type):
                continue
            doc_id = chunk.metadata.document_id
            current_doc_ids.add(doc_id)
            chunks_by_doc.setdefault(doc_id, []).append(chunk)

        if not context.collection_scan_attempted:
            # A failed scan also counts: the engine retains its error and
            # suppresses cleanup while later batches still check their documents.
            context.collection_scan_attempted = True
            # Get all existing document IDs from store (content chunks only)
            all_existing = await self._store.get(
                collection=context.collection_name,
                include=["metadatas"],
            )
            # Absence is proven only by an empty collection or complete identity metadata.
            if not all_existing.ids:
                context.existing_store_document_ids = set()
            elif (
                all_existing.metadatas is not None
                and len(all_existing.metadatas) == len(all_existing.ids)
                and all(
                    isinstance(meta.get("documentId"), str) and meta["documentId"]
                    for meta in all_existing.metadatas
                )
            ):
                context.existing_store_document_ids = {
                    meta["documentId"] for meta in all_existing.metadatas
                }
            existing_doc_ids: set[str] = set()
            if all_existing.metadatas:
                for meta in all_existing.metadatas:
                    doc_id_val = meta.get("documentId")
                    label = meta.get("embeddingType")
                    # These ids feed the removed-document set, and anything landing
                    # there is deleted outright. An unlabelled entry is treated as
                    # content, which is the safe default in general — but it cannot
                    # distinguish a passage from a summary, and deleting a summary
                    # is effectively permanent (one is regenerated only when its
                    # source document changes). So where, and only where, the label
                    # is missing, fall back to the synthetic id conventions.
                    #
                    # Scoped to the unlabelled case deliberately: document ids on
                    # the website path are page URLs, so a page whose slug happens
                    # to end in "-summary" would otherwise never be swept.
                    if label is None and _is_derived_document_id(doc_id_val):
                        continue
                    if not is_content(label):
                        continue
                    if doc_id_val:
                        existing_doc_ids.add(doc_id_val)

            # Detect removed documents
            all_ids = context.all_document_ids if context.all_document_ids else current_doc_ids
            if not all_ids:
                # An empty complete snapshot invalidates derived entries too,
                # even if no source passages remain in the collection.
                context.orphan_ids.update(all_existing.ids)
                context.removed_document_ids.clear()
            else:
                context.removed_document_ids = existing_doc_ids - all_ids

        # Per-document change detection
        for doc_id, doc_chunks in chunks_by_doc.items():
            if (
                context.existing_store_document_ids is not None
                and doc_id not in context.existing_store_document_ids
            ):
                context.changed_document_ids.add(doc_id)
                continue
            existing = await self._store.get(
                collection=context.collection_name,
                where={"documentId": doc_id},
                include=["metadatas", "embeddings"],
            )

            existing_ids = set(existing.ids)
            existing_embeddings: dict[str, list[float]] = {}
            if existing.embeddings is not None and len(existing.embeddings) > 0:
                for eid, emb in zip(existing.ids, existing.embeddings):
                    existing_embeddings[eid] = emb

            new_hashes: set[str] = set()
            for chunk in doc_chunks:
                h = chunk.content_hash
                if h is None:
                    continue
                new_hashes.add(h)
                if h in existing_ids:
                    # Unchanged — pre-load embedding so EmbedStep skips it
                    if h in existing_embeddings:
                        chunk.embedding = existing_embeddings[h]
                    context.unchanged_chunk_hashes.add(h)
                    context.chunks_skipped += 1
                else:
                    context.changed_document_ids.add(doc_id)

            # Orphan detection for this document
            orphans = existing_ids - new_hashes
            if orphans:
                context.changed_document_ids.add(doc_id)
            context.orphan_ids.update(orphans)

        context.change_detection_ran = True
        logger.info(
            "Change detection: %d skipped, %d changed docs, %d orphans, %d removed docs",
            context.chunks_skipped,
            len(context.changed_document_ids),
            len(context.orphan_ids),
            len(context.removed_document_ids),
        )


# ---------------------------------------------------------------------------
# DocumentSummaryStep
# ---------------------------------------------------------------------------


@dataclass
class _SummaryResult:
    """Outcome of a single document summarization task."""

    doc_id: str
    summary: str | None = None
    chunk: Chunk | None = None
    doc_chunks: list[Chunk] | None = None
    error: str | None = None


class DocumentSummaryStep:
    """Generate per-document summaries for docs with >= chunk_threshold chunks.

    Summarizations run concurrently, bounded by ``concurrency`` via
    ``asyncio.Semaphore``.  All shared-state mutations on
    ``PipelineContext`` happen *after* ``asyncio.gather`` completes
    (collect-and-apply pattern) to avoid race conditions.

    When ``embeddings_port`` is provided, each document's content chunks and
    its summary chunk are embedded as a background task after summarization
    completes, overlapping LLM-bound summarization I/O with GPU-bound
    embedding I/O.
    """

    def __init__(
        self,
        llm_port: LLMPort,
        summary_length: int = 2500,
        concurrency: int = 8,
        chunk_threshold: int = 4,
        embeddings_port: EmbeddingsPort | None = None,
        embed_batch_size: int = 50,
        reduce_llm_port: LLMPort | None = None,
    ) -> None:
        if chunk_threshold < 1:
            raise ValueError("chunk_threshold must be >= 1")
        if embed_batch_size < 1:
            raise ValueError("embed_batch_size must be >= 1")
        self._llm = llm_port
        # Use the larger BoK model for the reduce phase when provided —
        # it does the cross-chunk synthesis work and benefits from
        # bigger context + better merge quality.  Falls back to the
        # summarize LLM so existing deployments keep working.
        self._reduce_llm = reduce_llm_port or llm_port
        self._summary_length = summary_length
        self._concurrency = concurrency
        self._chunk_threshold = chunk_threshold
        self._embeddings = embeddings_port
        self._embed_batch_size = embed_batch_size
        self._model_name = getattr(
            getattr(llm_port, "_llm", None), "model", "unknown"
        )

    @property
    def name(self) -> str:
        return "document_summary"

    async def _embed_document_chunks(
        self,
        chunks: list[Chunk],
        context: PipelineContext,
        doc_id: str,
    ) -> None:
        """Embed a document's chunks inline using the embeddings port.

        Skips chunks that already have embeddings (e.g. from change detection).
        Errors are captured in context.errors without raising.
        """
        assert self._embeddings is not None

        to_embed = [c for c in chunks if c.embedding is None]
        if not to_embed:
            return

        for i in range(0, len(to_embed), self._embed_batch_size):
            batch = to_embed[i : i + self._embed_batch_size]
            texts = [c.content for c in batch]
            try:
                embeddings = await self._embeddings.embed(texts)
                for chunk, embedding in zip(batch, embeddings):
                    chunk.embedding = embedding
            except Exception as exc:
                context.errors.append(
                    f"DocumentSummaryStep: inline embedding failed for "
                    f"{doc_id} batch {i // self._embed_batch_size}: {exc}"
                )
                context.record_failure(KnowledgeUnavailableError(*exc.args))

    async def execute(self, context: PipelineContext) -> None:
        # Group chunks by document_id
        chunks_by_doc: dict[str, list[Chunk]] = {}
        for chunk in context.chunks:
            chunks_by_doc.setdefault(chunk.metadata.document_id, []).append(chunk)

        docs_to_summarize = [
            (doc_id, doc_chunks)
            for doc_id, doc_chunks in chunks_by_doc.items()
            if len(doc_chunks) >= self._chunk_threshold
            and (
                not context.change_detection_ran
                or doc_id in context.changed_document_ids
            )
        ]

        # Mark stale summaries for cleanup: changed documents that dropped
        # below the chunk threshold no longer qualify for summarization,
        # so their existing summary entry must be removed.
        if context.change_detection_ran:
            for doc_id, doc_chunks in chunks_by_doc.items():
                if (
                    doc_id in context.changed_document_ids
                    and len(doc_chunks) < self._chunk_threshold
                ):
                    orphan_id = f"{doc_id}-summary-0"
                    context.orphan_ids.add(orphan_id)
                    logger.info(
                        "Stale summary marked for cleanup: %s "
                        "(%d chunks < threshold %d)",
                        orphan_id, len(doc_chunks), self._chunk_threshold,
                    )

        if not docs_to_summarize:
            return

        sem = asyncio.Semaphore(self._concurrency)
        embed_semaphore = asyncio.Semaphore(self._concurrency)
        embed_tasks: list[asyncio.Task] = []

        async def _summarize_one(
            doc_id: str, doc_chunks: list[Chunk],
        ) -> _SummaryResult:
            async with sem:
                try:
                    logger.info(
                        "Summarizing document %s (%d chunks) [model=%s]",
                        doc_id, len(doc_chunks), self._model_name,
                    )
                    summary = await _map_reduce_summarize(
                        [c.content for c in doc_chunks],
                        map_invoke=self._llm.invoke,
                        reduce_invoke=self._reduce_llm.invoke,
                        max_length=self._summary_length,
                        map_system=DOCUMENT_REFINE_SYSTEM,
                        map_template=DOCUMENT_MAP_TEMPLATE,
                        reduce_system=DOCUMENT_REDUCE_SYSTEM,
                        reduce_template=DOCUMENT_REDUCE_TEMPLATE,
                        concurrency=self._concurrency,
                        reduce_fanin=10,
                    )
                    if not summary or not summary.strip():
                        return _SummaryResult(
                            doc_id=doc_id,
                            error=(
                                f"DocumentSummaryStep: summarization produced "
                                f"no content for {doc_id}"
                            ),
                        )
                    source_meta = doc_chunks[0].metadata
                    # A summary must report the same tree position as the
                    # document it summarises, so retrieval scoped to a space
                    # or subspace finds the summary alongside its content.
                    # NB: this is a field-by-field rebuild, so every field
                    # must be copied deliberately — `uri` is knowingly not
                    # carried here, matching existing behaviour.
                    summary_meta = DocumentMetadata(
                        document_id=f"{doc_id}{_SUMMARY_DOCUMENT_ID_SUFFIX}",
                        source=source_meta.source,
                        type=source_meta.type,
                        title=source_meta.title,
                        embedding_type="summary",
                        space_id=source_meta.space_id,
                        space_name=source_meta.space_name,
                        subspace_id=source_meta.subspace_id,
                        subspace_name=source_meta.subspace_name,
                        callout_id=source_meta.callout_id,
                        depth=source_meta.depth,
                    )
                    summary_chunk = Chunk(
                        content=summary, metadata=summary_meta, chunk_index=0,
                    )
                    logger.info("Summarized document %s", doc_id)
                    return _SummaryResult(
                        doc_id=doc_id, summary=summary, chunk=summary_chunk,
                        doc_chunks=doc_chunks,
                    )
                except Exception as exc:
                    logger.warning(
                        "Summarization failed for %s: %s", doc_id, exc,
                    )
                    return _SummaryResult(
                        doc_id=doc_id,
                        error=(
                            f"DocumentSummaryStep: summarization failed "
                            f"for {doc_id}: {exc}"
                        ),
                    )

        # Fan out concurrent summarizations
        results: list[_SummaryResult] = await asyncio.gather(
            *[_summarize_one(d, c) for d, c in docs_to_summarize],
        )

        # Apply results to context in deterministic (input) order
        # and fire background embedding tasks for successful results.
        # Wrapped in try/finally to guarantee background tasks are always
        # awaited — without this, an exception between task creation and
        # the await loop orphans running tasks (silent resource leak).
        try:
            for result in results:
                if result.error is not None:
                    context.errors.append(result.error)
                elif result.summary is None or result.chunk is None:
                    context.errors.append(
                        f"DocumentSummaryStep: unexpected None summary/chunk "
                        f"for {result.doc_id}"
                    )
                else:
                    context.document_summaries[result.doc_id] = result.summary
                    context.chunks.append(result.chunk)

                    # Incremental embedding: fire off embedding as a background
                    # task while remaining results are applied.
                    if self._embeddings is not None and result.doc_chunks is not None:
                        embed_targets = result.doc_chunks + [result.chunk]
                        task = asyncio.create_task(
                            self._embed_document_background(
                                embed_targets, context, result.doc_id,
                                embed_semaphore,
                            )
                        )
                        embed_tasks.append(task)
        finally:
            # Always await background tasks to prevent orphaned coroutines
            # and ensure thread pool slots are freed.
            if embed_tasks:
                await asyncio.gather(*embed_tasks, return_exceptions=True)

    async def _embed_document_background(
        self,
        chunks: list[Chunk],
        context: PipelineContext,
        doc_id: str,
        semaphore: asyncio.Semaphore,
    ) -> None:
        """Embed a document's chunks in the background, bounded by semaphore."""
        async with semaphore:
            await self._embed_document_chunks(chunks, context, doc_id)
            embedded_count = sum(
                1 for c in chunks if c.embedding is not None
            )
            logger.info(
                "Inline-embedded %d/%d chunks for document %s",
                embedded_count, len(chunks), doc_id,
            )


# ---------------------------------------------------------------------------
# BodyOfKnowledgeSummaryStep
# ---------------------------------------------------------------------------

class BodyOfKnowledgeSummaryStep:
    """Generate a single overview entry for the entire knowledge base."""

    def __init__(
        self,
        llm_port: LLMPort,
        summary_length: int = 2500,
        max_section_chars: int = 30000,
        knowledge_store_port: "KnowledgeStorePort | None" = None,
        embeddings_port: "EmbeddingsPort | None" = None,
        map_llm_port: LLMPort | None = None,
    ) -> None:
        self._llm = llm_port
        # Optional cheap model for the map phase — each call just
        # distils one section, so a fast model is fine and saves the
        # big model for the reduce tree where synthesis quality matters.
        self._map_llm = map_llm_port or llm_port
        self._summary_length = summary_length
        self._max_section_chars = max(1000, max_section_chars)
        self._store = knowledge_store_port
        self._embeddings = embeddings_port
        self._model_name = getattr(
            getattr(llm_port, "_llm", None), "model", "unknown"
        )

    @property
    def name(self) -> str:
        return "body_of_knowledge_summary"

    async def _bok_exists(self, collection: str) -> bool:
        """Check whether a BoK summary already exists in the store."""
        if self._store is None:
            return False
        try:
            result = await self._store.get(
                collection=collection,
                where={"documentId": "body-of-knowledge-summary"},
                include=["metadatas"],
            )
            return len(result.ids) > 0
        except StoreDeadlineExceeded:
            raise
        except Exception:
            return False

    async def execute(self, context: PipelineContext) -> None:
        # Skip if change detection ran and found no changes or removals
        # — but only if a BoK summary already exists in the store.
        if (
            context.change_detection_ran
            and not context.changed_document_ids
            and not context.removed_document_ids
            and await self._bok_exists(context.collection_name)
        ):
            return

        # Collect unique document IDs and chunk content by doc.
        # In batched mode, raw_chunks_by_doc is pre-populated from batch
        # contexts and chunks may be empty; use documents list for ordering.
        if context.raw_chunks_by_doc:
            seen_doc_ids: list[str] = list(dict.fromkeys(
                doc.metadata.document_id
                for doc in context.documents
                if doc.metadata.document_id in context.raw_chunks_by_doc
            ))
            chunks_by_doc = context.raw_chunks_by_doc
        else:
            seen_doc_ids = []
            for chunk in context.chunks:
                doc_id = chunk.metadata.document_id
                if doc_id not in seen_doc_ids and chunk.metadata.embedding_type != "summary":
                    seen_doc_ids.append(doc_id)
            chunks_by_doc = {}
            for chunk in context.chunks:
                if chunk.metadata.embedding_type != "summary":
                    chunks_by_doc.setdefault(chunk.metadata.document_id, []).append(chunk.content)

        if not seen_doc_ids:
            return

        # For each doc: prefer document_summaries, else concatenate raw chunk content
        sections: list[str] = []
        for doc_id in seen_doc_ids:
            if doc_id in context.document_summaries:
                sections.append(context.document_summaries[doc_id])
            elif doc_id in chunks_by_doc:
                sections.append("\n".join(chunks_by_doc[doc_id]))

        if not sections:
            return

        # Group sections by character count to limit refinement rounds.
        # Each round is a sequential LLM call; with slow models (e.g.
        # gemma-26b at ~2 min/call), 20 rounds = ~40 min.  Grouping
        # keeps each group under max_section_chars so the input fits
        # in the model's context window alongside the running summary
        # and prompt overhead.
        if len(sections) > 1:
            grouped: list[str] = []
            current_group: list[str] = []
            current_size = 0
            for section in sections:
                if current_group and current_size + len(section) > self._max_section_chars:
                    grouped.append("\n\n---\n\n".join(current_group))
                    current_group = []
                    current_size = 0
                current_group.append(section)
                current_size += len(section)
            if current_group:
                grouped.append("\n\n---\n\n".join(current_group))
            if len(grouped) < len(sections):
                logger.info(
                    "Grouped %d sections into %d refinement rounds "
                    "(max_section_chars=%d)",
                    len(sections), len(grouped), self._max_section_chars,
                )
                sections = grouped

        try:
            logger.info(
                "Generating body-of-knowledge summary (%d sections) [model=%s]",
                len(sections), self._model_name,
            )
            bok_summary = await _map_reduce_summarize(
                sections,
                map_invoke=self._map_llm.invoke,
                reduce_invoke=self._llm.invoke,
                max_length=self._summary_length,
                map_system=BOK_OVERVIEW_SYSTEM,
                map_template=BOK_MAP_TEMPLATE,
                reduce_system=BOK_REDUCE_SYSTEM,
                reduce_template=BOK_REDUCE_TEMPLATE,
                concurrency=5,
                reduce_fanin=10,
            )
            root_id, root_name = _root_position(context)
            bok_meta = DocumentMetadata(
                document_id=_BOK_SUMMARY_DOCUMENT_ID,
                source="generated",
                type="bodyOfKnowledgeSummary",
                title="Body of Knowledge Overview",
                embedding_type="summary",
                # The overview spans the whole body, so it belongs to the
                # ingest root and to no subspace or callout in particular.
                space_id=root_id,
                space_name=root_name,
                depth=0,
            )
            bok_chunk = Chunk(content=bok_summary, metadata=bok_meta, chunk_index=0)

            stored_inline = False
            # Persist inline when both ports are available — this eliminates
            # the window where BoK is generated but not stored, so a later
            # EmbedStep/StoreStep failure can't discard the LLM work.
            if self._embeddings is not None and self._store is not None:
                try:
                    embeddings = await self._embeddings.embed([bok_summary])
                    bok_chunk.embedding = embeddings[0]
                    await self._store.ingest(
                        collection=context.collection_name,
                        documents=[bok_summary],
                        metadatas=[{
                            "documentId": bok_meta.document_id,
                            "source": bok_meta.source,
                            "type": bok_meta.type,
                            "title": bok_meta.title,
                            "embeddingType": bok_meta.embedding_type,
                            "chunkIndex": 0,
                            # This inline write bypasses StoreStep, so the
                            # position must be rendered here too — through the
                            # same helper, so the two paths cannot diverge.
                            **hierarchy_metadata(bok_meta),
                        }],
                        ids=[f"{bok_meta.document_id}-0"],
                        embeddings=[embeddings[0]],
                    )
                    context.chunks_stored += 1
                    logger.info("BoK summary embedded and stored inline")
                    stored_inline = True
                except StoreDeadlineExceeded:
                    raise
                except Exception as exc:
                    logger.warning(
                        "BoK inline persist failed, deferring to finalize "
                        "EmbedStep/StoreStep: %s", exc,
                    )

            if not stored_inline:
                context.chunks.append(bok_chunk)
        except StoreDeadlineExceeded:
            raise
        except Exception as exc:
            context.errors.append(
                f"BodyOfKnowledgeSummaryStep: overview generation failed: {exc}"
            )
            context.record_failure(exc)


# ---------------------------------------------------------------------------
# EmbedStep
# ---------------------------------------------------------------------------

class EmbedStep:
    """Embed all chunks via EmbeddingsPort. Always embeds chunk.content."""

    def __init__(
        self,
        embeddings_port: EmbeddingsPort,
        batch_size: int = 50,
    ) -> None:
        self._embeddings = embeddings_port
        self._batch_size = batch_size

    @property
    def name(self) -> str:
        return "embed"

    async def execute(self, context: PipelineContext) -> None:
        # Filter to chunks that don't already have embeddings
        to_embed = [c for c in context.chunks if c.embedding is None]

        for i in range(0, len(to_embed), self._batch_size):
            batch = to_embed[i : i + self._batch_size]
            texts = [c.content for c in batch]
            try:
                embeddings = await self._embeddings.embed(texts)
                for chunk, embedding in zip(batch, embeddings):
                    chunk.embedding = embedding
            except Exception as exc:
                context.errors.append(
                    f"EmbedStep: embedding failed for batch {i // self._batch_size}: {exc}"
                )
                context.record_failure(KnowledgeUnavailableError(*exc.args))


# ---------------------------------------------------------------------------
# StoreStep
# ---------------------------------------------------------------------------

class StoreStep:
    """Persist chunks to ChromaDB via KnowledgeStorePort."""

    def __init__(
        self,
        knowledge_store_port: KnowledgeStorePort,
        batch_size: int = 50,
    ) -> None:
        self._store = knowledge_store_port
        self._batch_size = batch_size

    @property
    def name(self) -> str:
        return "store"

    async def execute(self, context: PipelineContext) -> None:
        storable = [
            c for c in context.chunks
            if c.embedding is not None
            and c.content_hash not in context.unchanged_chunk_hashes
        ]

        no_embedding = sum(1 for c in context.chunks if c.embedding is None)
        if no_embedding > 0:
            context.errors.append(
                f"StoreStep: skipped {no_embedding} chunks without embeddings"
            )

        unchanged_skipped = sum(
            1 for c in context.chunks
            if c.embedding is not None
            and c.content_hash in context.unchanged_chunk_hashes
        )
        if unchanged_skipped > 0:
            logger.info(
                "StoreStep: skipped %d unchanged chunks", unchanged_skipped,
            )

        for i in range(0, len(storable), self._batch_size):
            batch = storable[i : i + self._batch_size]

            documents = [c.content for c in batch]
            metadatas = []
            ids = []
            for c in batch:
                if is_content(c.metadata.embedding_type) and c.content_hash:
                    # Content-addressable: use content hash as storage ID
                    storage_id = c.content_hash
                elif c.metadata.embedding_type == "summary":
                    # Deterministic summary ID
                    storage_id = f"{c.metadata.document_id}-{c.chunk_index}"
                else:
                    # BoK summary or fallback
                    storage_id = f"{c.metadata.document_id}-{c.chunk_index}"
                meta_entry = {
                    "documentId": c.metadata.document_id,
                    "source": c.metadata.source,
                    "type": c.metadata.type,
                    "title": c.metadata.title,
                    "embeddingType": c.metadata.embedding_type,
                    "chunkIndex": c.chunk_index,
                }
                if getattr(c.metadata, "uri", None):
                    meta_entry["uri"] = c.metadata.uri
                meta_entry.update(hierarchy_metadata(c.metadata))
                metadatas.append(meta_entry)
                ids.append(storage_id)
            batch_embeddings = [c.embedding for c in batch]

            # Deduplicate by storage ID — keep the last occurrence
            # (e.g. identical chunks across documents share a content hash).
            seen_ids: dict[str, int] = {}
            for idx, sid in enumerate(ids):
                seen_ids[sid] = idx
            if len(seen_ids) < len(ids):
                unique_indices = sorted(seen_ids.values())
                documents = [documents[j] for j in unique_indices]
                metadatas = [metadatas[j] for j in unique_indices]
                ids = [ids[j] for j in unique_indices]
                batch_embeddings = [batch_embeddings[j] for j in unique_indices]

            try:
                await self._store.ingest(
                    collection=context.collection_name,
                    documents=documents,
                    metadatas=metadatas,
                    ids=ids,
                    embeddings=batch_embeddings,
                )
                context.chunks_stored += len(batch)
            except StoreDeadlineExceeded:
                raise
            except Exception as exc:
                context.errors.append(
                    f"StoreStep: storage failed for batch {i // self._batch_size}: {exc}"
                )
                context.record_failure(KnowledgeUnavailableError(*exc.args))


# ---------------------------------------------------------------------------
# OrphanCleanupStep
# ---------------------------------------------------------------------------


class OrphanCleanupStep:
    """Delete orphaned chunks and chunks from removed documents."""

    def __init__(self, knowledge_store_port: KnowledgeStorePort) -> None:
        self._store = knowledge_store_port

    @property
    def name(self) -> str:
        return "orphan_cleanup"

    @property
    def destructive(self) -> bool:
        return True

    async def execute(self, context: PipelineContext) -> None:
        deleted = 0

        # Delete orphan chunk IDs
        orphan_ids = sorted(context.orphan_ids)
        for i in range(0, len(orphan_ids), 50):
            batch = orphan_ids[i : i + 50]
            try:
                await self._store.delete(
                    collection=context.collection_name,
                    ids=batch,
                )
                deleted += len(batch)
            except StoreDeadlineExceeded:
                raise
            except Exception as exc:
                context.errors.append(
                    f"OrphanCleanupStep: failed to delete orphan chunks: {exc}"
                )
                context.record_failure(KnowledgeUnavailableError(*exc.args))

        # Delete all chunks for removed documents (content + summary)
        for doc_id in context.removed_document_ids:
            try:
                await self._store.delete(
                    collection=context.collection_name,
                    where={"documentId": doc_id},
                )
                # Also delete the document's summary chunks
                await self._store.delete(
                    collection=context.collection_name,
                    where={"documentId": f"{doc_id}{_SUMMARY_DOCUMENT_ID_SUFFIX}"},
                )
                deleted += 1
            except StoreDeadlineExceeded:
                raise
            except Exception as exc:
                context.errors.append(
                    f"OrphanCleanupStep: failed to delete chunks for removed document {doc_id}: {exc}"
                )
                context.record_failure(KnowledgeUnavailableError(*exc.args))

        context.chunks_deleted = deleted
        if deleted > 0:
            logger.info(
                "Orphan cleanup: deleted %d orphan chunks, cleaned %d removed documents",
                len(context.orphan_ids),
                len(context.removed_document_ids),
            )
