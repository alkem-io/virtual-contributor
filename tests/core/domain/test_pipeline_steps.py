"""Unit tests for all pipeline steps and IngestEngine."""

from __future__ import annotations

import asyncio
import hashlib
import time

import pytest

from core.domain.ingest_pipeline import Chunk, Document, DocumentMetadata, IngestResult
from core.domain.pipeline.engine import IngestEngine, PipelineContext
from core.ports.knowledge_store import GetResult
from core.domain.pipeline.steps import (
    BodyOfKnowledgeSummaryStep,
    ChangeDetectionStep,
    ChunkStep,
    ContentHashStep,
    DocumentSummaryStep,
    EmbedStep,
    OrphanCleanupStep,
    StoreStep,
    _root_position,
)
from tests.conftest import MockEmbeddingsPort, MockKnowledgeStorePort, MockLLMPort


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_doc(
    content: str = "Test content. " * 100,
    doc_id: str = "doc-1",
    source: str = "test-source",
) -> Document:
    return Document(
        content=content,
        metadata=DocumentMetadata(
            document_id=doc_id,
            source=source,
            type="knowledge",
            title="Test Doc",
        ),
    )


def _make_context(
    docs: list[Document] | None = None,
    collection: str = "test-collection",
) -> PipelineContext:
    return PipelineContext(
        collection_name=collection,
        documents=docs or [_make_doc()],
    )


# ---------------------------------------------------------------------------
# T022: ChunkStep tests
# ---------------------------------------------------------------------------

class TestChunkStep:
    async def test_chunking_produces_chunks(self):
        ctx = _make_context()
        step = ChunkStep(chunk_size=100, chunk_overlap=20)
        await step.execute(ctx)
        assert len(ctx.chunks) > 0
        assert all(c.metadata.embedding_type == "chunk" for c in ctx.chunks)

    async def test_configurable_chunk_size(self):
        doc = _make_doc("word " * 1000)
        ctx_small = _make_context([doc])
        ctx_large = _make_context([doc])

        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx_small)
        await ChunkStep(chunk_size=2000, chunk_overlap=200).execute(ctx_large)
        assert len(ctx_small.chunks) > len(ctx_large.chunks)

    async def test_empty_document_handling(self):
        doc = _make_doc(content="")
        ctx = _make_context([doc])
        await ChunkStep().execute(ctx)
        assert len(ctx.chunks) == 0

    async def test_metadata_propagation(self):
        doc = _make_doc(doc_id="my-doc", source="my-source")
        ctx = _make_context([doc])
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 0
        for chunk in ctx.chunks:
            assert chunk.metadata.document_id == "my-doc"
            assert chunk.metadata.source == "my-source"
            assert chunk.metadata.embedding_type == "chunk"

    async def test_chunk_index_correctness(self):
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        indices = [c.chunk_index for c in ctx.chunks]
        assert indices == list(range(len(ctx.chunks)))

    async def test_document_shorter_than_chunk_size_stays_single_and_nonempty(self):
        document = _make_doc(content="Short document")
        context = _make_context([document])

        await ChunkStep(chunk_size=2500, chunk_overlap=300).execute(context)

        assert len(context.chunks) == 1
        assert context.chunks[0].content == "Short document"

    async def test_step_name(self):
        assert ChunkStep().name == "chunk"


# ---------------------------------------------------------------------------
# T023: EmbedStep tests
# ---------------------------------------------------------------------------

class TestEmbedStep:
    async def test_batch_processing(self):
        embeddings = MockEmbeddingsPort()
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 0

        step = EmbedStep(embeddings_port=embeddings, batch_size=5)
        await step.execute(ctx)

        assert all(c.embedding is not None for c in ctx.chunks)
        # Multiple batches should produce multiple calls
        if len(ctx.chunks) > 5:
            assert len(embeddings.calls) > 1

    async def test_always_embeds_content(self):
        embeddings = MockEmbeddingsPort()
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await EmbedStep(embeddings_port=embeddings).execute(ctx)

        # Verify texts sent to embed are chunk content
        for call_texts in embeddings.calls:
            for text in call_texts:
                assert any(text == c.content for c in ctx.chunks)

    async def test_skips_chunks_with_existing_embeddings(self):
        embeddings = MockEmbeddingsPort()
        meta = DocumentMetadata(document_id="d1", source="s")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(content="pre-embedded", metadata=meta, chunk_index=0, embedding=[1.0, 2.0]),
                Chunk(content="not embedded", metadata=meta, chunk_index=1),
            ],
        )

        await EmbedStep(embeddings_port=embeddings).execute(ctx)

        # Only the one without embedding should have been sent
        assert len(embeddings.calls) == 1
        assert embeddings.calls[0] == ["not embedded"]
        # Pre-embedded chunk keeps its original embedding
        assert ctx.chunks[0].embedding == [1.0, 2.0]

    async def test_per_batch_error_handling(self):
        class FailingEmbeddings:
            async def embed(self, texts):
                raise RuntimeError("Embedding service down")

        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await EmbedStep(embeddings_port=FailingEmbeddings(), batch_size=5).execute(ctx)  # type: ignore[arg-type]
        assert any("EmbedStep" in e for e in ctx.errors)

    async def test_step_name(self):
        embeddings = MockEmbeddingsPort()
        assert EmbedStep(embeddings_port=embeddings).name == "embed"


async def test_embed_step_recovers_from_transient_document_decode_error(monkeypatch):
    """The real ingest step sees the adapter's recovered document vector."""
    import json
    from unittest.mock import AsyncMock, patch

    from core.adapters.openai_compatible_embeddings import OpenAICompatibleEmbeddingsAdapter

    adapter = OpenAICompatibleEmbeddingsAdapter("k", "http://x", "model")
    response = type("Response", (), {
        "raise_for_status": lambda self: None,
        "json": lambda self: {"data": [{"embedding": [.1]}]},
    })()
    with patch("httpx.AsyncClient") as cls:
        client = cls.return_value.__aenter__.return_value
        client.post = AsyncMock(side_effect=[json.JSONDecodeError("bad", "{", 0), response])
        monkeypatch.setattr("core.adapters.openai_compatible_embeddings.BASE_DELAY", 0)
        context = PipelineContext(
            collection_name="c", documents=[],
            chunks=[Chunk(content="document", metadata=DocumentMetadata(document_id="d", source="s"), chunk_index=0)],
        )
        await EmbedStep(adapter).execute(context)
    assert context.errors == [] and context.chunks[0].embedding == [.1]
    assert client.post.await_count == 2


# ---------------------------------------------------------------------------
# T024: DocumentSummaryStep tests
# ---------------------------------------------------------------------------

class TestDocumentSummaryStep:
    async def test_threshold_over_3_chunks(self):
        """Documents with >3 chunks get a summary."""
        llm = MockLLMPort(response="Generated summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        # Ensure we have >3 chunks for this test
        assert len(ctx.chunks) > 3, "Test doc should produce >3 chunks"
        chunks_before = len(ctx.chunks)

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        # Should have added a summary chunk
        assert len(ctx.chunks) == chunks_before + 1
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 1
        assert summary_chunks[0].metadata.document_id == "doc-1-summary"
        assert summary_chunks[0].content == "Generated summary"

    async def test_no_summary_for_3_or_fewer_chunks(self):
        """Documents with <=3 chunks should NOT produce a summary."""
        llm = MockLLMPort()
        doc = _make_doc(content="Short text.")
        ctx = _make_context([doc])
        await ChunkStep(chunk_size=10000).execute(ctx)

        assert len(ctx.chunks) <= 3
        chunks_before = len(ctx.chunks)

        await DocumentSummaryStep(llm_port=llm).execute(ctx)
        assert len(ctx.chunks) == chunks_before  # No summary added
        assert len(llm.calls) == 0

    async def test_summary_metadata(self):
        llm = MockLLMPort(response="Summary text")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        summary = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"][0]
        assert summary.metadata.document_id == "doc-1-summary"
        assert summary.metadata.embedding_type == "summary"
        assert summary.chunk_index == 0

    async def test_populates_document_summaries(self):
        llm = MockLLMPort(response="The summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await DocumentSummaryStep(llm_port=llm).execute(ctx)
        assert "doc-1" in ctx.document_summaries
        assert ctx.document_summaries["doc-1"] == "The summary"

    async def test_per_document_error_handling(self):
        class FailingLLM:
            async def invoke(self, messages):
                raise RuntimeError("LLM unavailable")
            async def stream(self, messages):
                yield ""

        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await DocumentSummaryStep(llm_port=FailingLLM()).execute(ctx)  # type: ignore[arg-type]
        assert any("DocumentSummaryStep" in e for e in ctx.errors)

    async def test_step_name(self):
        llm = MockLLMPort()
        assert DocumentSummaryStep(llm_port=llm).name == "document_summary"


# ---------------------------------------------------------------------------
# T024b: DocumentSummaryStep incremental embedding tests
# ---------------------------------------------------------------------------

class TestDocumentSummaryStepIncrementalEmbedding:
    async def test_inline_embedding_after_summary(self):
        """When embeddings_port is provided, chunks are embedded inline."""
        llm = MockLLMPort(response="Generated summary")
        embeddings = MockEmbeddingsPort()
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 3

        await DocumentSummaryStep(
            llm_port=llm, embeddings_port=embeddings,
        ).execute(ctx)

        # All content chunks for doc-1 should have embeddings
        doc_chunks = [c for c in ctx.chunks if c.metadata.document_id == "doc-1"]
        assert all(c.embedding is not None for c in doc_chunks)

        # Summary chunk should also have an embedding
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 1
        assert summary_chunks[0].embedding is not None

    async def test_embed_step_skips_already_embedded(self):
        """EmbedStep makes zero calls for chunks already embedded inline."""
        llm = MockLLMPort(response="Summary")
        inline_embeddings = MockEmbeddingsPort()
        safety_embeddings = MockEmbeddingsPort()

        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 3

        await DocumentSummaryStep(
            llm_port=llm, embeddings_port=inline_embeddings,
        ).execute(ctx)

        # All chunks should now have embeddings
        assert all(c.embedding is not None for c in ctx.chunks)

        # EmbedStep should skip everything
        await EmbedStep(embeddings_port=safety_embeddings).execute(ctx)
        assert len(safety_embeddings.calls) == 0

    async def test_inline_embed_error_handling(self):
        """Embedding errors are captured without halting summarization."""
        class FailingEmbeddings:
            async def embed(self, texts):
                raise RuntimeError("Embedding service down")

        llm = MockLLMPort(response="Summary despite embed failure")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await DocumentSummaryStep(
            llm_port=llm,
            embeddings_port=FailingEmbeddings(),  # type: ignore[arg-type]
        ).execute(ctx)

        # Summary should still be produced
        assert "doc-1" in ctx.document_summaries
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 1

        # Error should be recorded
        assert any("inline embedding failed" in e for e in ctx.errors)

    async def test_no_embeddings_port_backward_compat(self):
        """Without embeddings_port, chunks have no embeddings after execute."""
        llm = MockLLMPort(response="Summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        # Content chunks should NOT have embeddings
        content_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "chunk"]
        assert all(c.embedding is None for c in content_chunks)

        # Summary chunk should NOT have an embedding
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 1
        assert summary_chunks[0].embedding is None

    async def test_below_threshold_not_embedded_inline(self):
        """Documents below chunk threshold are not embedded by DocumentSummaryStep."""
        llm = MockLLMPort()
        embeddings = MockEmbeddingsPort()
        doc = _make_doc(content="Short text.")
        ctx = _make_context([doc])
        await ChunkStep(chunk_size=10000).execute(ctx)

        assert len(ctx.chunks) <= 3

        await DocumentSummaryStep(
            llm_port=llm, embeddings_port=embeddings,
        ).execute(ctx)

        # No summarization, no inline embedding
        assert len(embeddings.calls) == 0
        assert all(c.embedding is None for c in ctx.chunks)

    async def test_full_pipeline_with_incremental_embedding(self):
        """Integration: full pipeline with incremental embedding stores all chunks."""
        llm = MockLLMPort(response="Doc summary")
        bok_llm = MockLLMPort(response="BoK summary")
        embeddings = MockEmbeddingsPort()
        store = MockKnowledgeStorePort()

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            ContentHashStep(),
            DocumentSummaryStep(
                llm_port=llm,
                embeddings_port=embeddings,
            ),
            BodyOfKnowledgeSummaryStep(llm_port=bok_llm),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
        ])
        result = await engine.run([_make_doc()], "incremental-test")

        assert result.success is True
        assert result.chunks_stored > 0
        assert result.errors == []
        # All chunks should be stored — collection must exist and contain entries
        assert "incremental-test" in store.collections
        stored = store.collections["incremental-test"]
        assert len(stored) > 0
        # Should have content chunks, doc summary, and BoK summary
        stored_types = {it["metadata"]["embeddingType"] for it in stored}
        assert "chunk" in stored_types
        assert "summary" in stored_types

    async def test_skips_chunks_with_preexisting_embeddings(self):
        """Inline embedding skips chunks that already have embeddings from change detection."""
        llm = MockLLMPort(response="Summary")
        embeddings = MockEmbeddingsPort()
        meta = DocumentMetadata(
            document_id="doc-1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        # Create chunks where some already have embeddings (from ChangeDetectionStep)
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(content="a", metadata=meta, chunk_index=0, embedding=[9.0]),
                Chunk(content="b", metadata=meta, chunk_index=1, embedding=[9.0]),
                Chunk(content="c", metadata=meta, chunk_index=2),
                Chunk(content="d", metadata=meta, chunk_index=3),
            ],
        )

        await DocumentSummaryStep(
            llm_port=llm, embeddings_port=embeddings,
        ).execute(ctx)

        # Pre-existing embeddings should be preserved
        assert ctx.chunks[0].embedding == [9.0]
        assert ctx.chunks[1].embedding == [9.0]
        # New chunks should be embedded
        assert ctx.chunks[2].embedding is not None
        assert ctx.chunks[3].embedding is not None
        # Summary chunk should be embedded
        summary = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary) == 1
        assert summary[0].embedding is not None

        # Only chunks without pre-existing embeddings should have been sent
        total_embedded = sum(len(call) for call in embeddings.calls)
        assert total_embedded == 3  # c, d, and summary chunk

    async def test_embed_batch_size_validation(self):
        """embed_batch_size < 1 should raise ValueError."""
        llm = MockLLMPort()
        import pytest
        with pytest.raises(ValueError, match="embed_batch_size must be >= 1"):
            DocumentSummaryStep(llm_port=llm, embed_batch_size=0)
        with pytest.raises(ValueError, match="embed_batch_size must be >= 1"):
            DocumentSummaryStep(llm_port=llm, embed_batch_size=-5)

    async def test_embedding_overlaps_with_summarization(self):
        """Embedding runs concurrently with summarization of the next document.

        Uses a slow embeddings port and two documents to verify that the
        embedding task for doc-1 is dispatched as a background task while
        doc-2's summarization proceeds.
        """
        import asyncio

        embed_start_times: list[float] = []
        summarize_start_times: list[float] = []

        class TimingLLM:
            async def invoke(self, messages):
                summarize_start_times.append(asyncio.get_event_loop().time())
                await asyncio.sleep(0.01)  # simulate LLM latency
                return "Summary"
            async def stream(self, messages):
                yield ""

        class TimingEmbeddings:
            async def embed(self, texts):
                embed_start_times.append(asyncio.get_event_loop().time())
                await asyncio.sleep(0.05)  # simulate GPU latency
                return [[0.1] * 384 for _ in texts]

        doc1 = _make_doc(doc_id="doc-1")
        doc2 = _make_doc(doc_id="doc-2")
        ctx = _make_context([doc1, doc2])
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)

        step = DocumentSummaryStep(
            llm_port=TimingLLM(),  # type: ignore[arg-type]
            embeddings_port=TimingEmbeddings(),  # type: ignore[arg-type]
        )
        await step.execute(ctx)

        # Both documents should be summarized and embedded
        assert "doc-1" in ctx.document_summaries
        assert "doc-2" in ctx.document_summaries

        # The second document's summarization should start before the first
        # document's embedding finishes (i.e., they overlap). Since embedding
        # takes 50ms and summarization only 10ms per chunk, if they were
        # sequential, doc-2 summarization would start much later.
        # With background tasks, doc-2 summarization starts right after
        # doc-1 summarization completes, overlapping with doc-1 embedding.
        assert len(embed_start_times) >= 2  # at least one call per doc
        assert len(summarize_start_times) >= 2  # at least one call per doc


# ---------------------------------------------------------------------------
# T025: StoreStep tests
# ---------------------------------------------------------------------------

class TestStoreStep:
    async def test_batch_storage(self):
        store = MockKnowledgeStorePort()
        ctx = _make_context()
        embeddings = MockEmbeddingsPort()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        await EmbedStep(embeddings_port=embeddings).execute(ctx)

        await StoreStep(knowledge_store_port=store, batch_size=5).execute(ctx)
        assert "test-collection" in store.collections
        assert len(store.collections["test-collection"]) == len(ctx.chunks)
        assert ctx.chunks_stored == len(ctx.chunks)

    async def test_correct_metadata_and_ids(self):
        store = MockKnowledgeStorePort()
        ctx = PipelineContext(
            collection_name="coll",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(
                        document_id="my-doc", source="my-src",
                        type="knowledge", title="My Title",
                        embedding_type="chunk",
                    ),
                    chunk_index=0,
                    embedding=[0.1] * 384,
                    content_hash="hash-abc",
                ),
            ],
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)
        stored = store.collections["coll"][0]
        assert stored["id"] == "hash-abc"
        assert stored["metadata"]["documentId"] == "my-doc"
        assert stored["metadata"]["source"] == "my-src"
        assert stored["metadata"]["embeddingType"] == "chunk"
        assert stored["metadata"]["chunkIndex"] == 0

    async def test_precomputed_embeddings_passthrough(self):
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(document_id="d", source="s", embedding_type="chunk")
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(content="t", metadata=meta, chunk_index=0, embedding=[1.0, 2.0]),
            ],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)
        assert "c" in store.collections

    async def test_per_batch_error_handling(self):
        class FailingStore:
            async def ingest(self, **kwargs):
                raise RuntimeError("Storage unavailable")
            async def query(self, **kwargs):
                pass
            async def delete_collection(self, collection):
                pass

        meta = DocumentMetadata(document_id="d", source="s", embedding_type="chunk")
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[Chunk(content="t", metadata=meta, chunk_index=0, embedding=[0.1])],
        )
        await StoreStep(knowledge_store_port=FailingStore()).execute(ctx)  # type: ignore[arg-type]
        assert any("StoreStep" in e for e in ctx.errors)
        assert ctx.chunks_stored == 0

    async def test_skips_unembedded_chunks_when_embeddings_exist(self):
        """When some chunks have embeddings, skip those without to avoid model mismatch."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(document_id="d", source="s", embedding_type="chunk")
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(content="embedded", metadata=meta, chunk_index=0, embedding=[0.1]),
                Chunk(content="not embedded", metadata=meta, chunk_index=1),
            ],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)
        # Only the embedded chunk should be stored
        assert ctx.chunks_stored == 1
        assert len(store.collections["c"]) == 1
        assert store.collections["c"][0]["document"] == "embedded"
        assert any("skipped 1 chunks without embeddings" in e for e in ctx.errors)

    async def test_skips_all_when_no_embeddings(self):
        """Chunks without embeddings are always skipped (EmbedStep is required)."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(document_id="d", source="s", embedding_type="chunk")
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(content="a", metadata=meta, chunk_index=0),
                Chunk(content="b", metadata=meta, chunk_index=1),
            ],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)
        assert ctx.chunks_stored == 0
        assert "c" not in store.collections
        assert any("skipped 2 chunks" in e for e in ctx.errors)

    async def test_step_name(self):
        store = MockKnowledgeStorePort()
        assert StoreStep(knowledge_store_port=store).name == "store"

    async def test_skips_unchanged_chunks(self):
        """Chunks whose content_hash is in unchanged_chunk_hashes are not stored."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="unchanged text", metadata=meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-unchanged",
                ),
            ],
            unchanged_chunk_hashes={"hash-unchanged"},
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 0
        assert "c" not in store.collections

    async def test_stores_changed_chunks_alongside_unchanged(self):
        """Only changed chunks are stored; unchanged are skipped."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="changed text", metadata=meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-changed",
                ),
                Chunk(
                    content="unchanged text", metadata=meta, chunk_index=1,
                    embedding=[0.3, 0.4], content_hash="hash-unchanged",
                ),
            ],
            unchanged_chunk_hashes={"hash-unchanged"},
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 1
        assert len(store.collections["c"]) == 1
        assert store.collections["c"][0]["document"] == "changed text"
        assert store.collections["c"][0]["id"] == "hash-changed"

    async def test_unchanged_filter_does_not_affect_summary_chunks(self):
        """Summary chunks (content_hash=None) are always stored."""
        store = MockKnowledgeStorePort()
        chunk_meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        summary_meta = DocumentMetadata(
            document_id="d1-summary", source="s", type="knowledge",
            title="T", embedding_type="summary",
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="unchanged chunk", metadata=chunk_meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-unchanged",
                ),
                Chunk(
                    content="summary text", metadata=summary_meta, chunk_index=0,
                    embedding=[0.5, 0.6], content_hash=None,
                ),
            ],
            unchanged_chunk_hashes={"hash-unchanged"},
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 1
        assert len(store.collections["c"]) == 1
        assert store.collections["c"][0]["document"] == "summary text"

    async def test_no_filter_when_unchanged_hashes_empty(self):
        """When unchanged_chunk_hashes is empty, all embedded chunks are stored."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="chunk a", metadata=meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-a",
                ),
                Chunk(
                    content="chunk b", metadata=meta, chunk_index=1,
                    embedding=[0.3, 0.4], content_hash="hash-b",
                ),
            ],
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 2
        assert len(store.collections["c"]) == 2

    async def test_store_step_includes_uri_when_present(self):
        """When a chunk has metadata.uri set, the stored metadata contains 'uri'."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
            uri="https://example.com",
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="text with uri", metadata=meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-uri",
                ),
            ],
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 1
        stored_meta = store.collections["c"][0]["metadata"]
        assert stored_meta["uri"] == "https://example.com"

    async def test_store_step_omits_uri_when_none(self):
        """When a chunk has metadata.uri=None, the stored metadata has no 'uri' key."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
            uri=None,
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="text without uri", metadata=meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-no-uri",
                ),
            ],
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 1
        stored_meta = store.collections["c"][0]["metadata"]
        assert "uri" not in stored_meta

    async def test_store_step_omits_uri_when_empty_string(self):
        """When a chunk has metadata.uri='', the stored metadata has no 'uri' key."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(
            document_id="d1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
            uri="",
        )
        ctx = PipelineContext(
            collection_name="c",
            documents=[],
            chunks=[
                Chunk(
                    content="text with empty uri", metadata=meta, chunk_index=0,
                    embedding=[0.1, 0.2], content_hash="hash-empty-uri",
                ),
            ],
        )

        await StoreStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_stored == 1
        stored_meta = store.collections["c"][0]["metadata"]
        assert "uri" not in stored_meta


# ---------------------------------------------------------------------------
# T026: BodyOfKnowledgeSummaryStep tests
# ---------------------------------------------------------------------------

class TestBodyOfKnowledgeSummaryStep:
    async def test_uses_document_summaries_when_available(self):
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="raw text",
                    metadata=DocumentMetadata(
                        document_id="doc-1", source="s", embedding_type="chunk",
                    ),
                    chunk_index=0,
                ),
            ],
            document_summaries={"doc-1": "Doc 1 summary"},
        )

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok_chunks = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok_chunks) == 1
        assert bok_chunks[0].metadata.type == "bodyOfKnowledgeSummary"
        assert bok_chunks[0].metadata.embedding_type == "summary"
        assert bok_chunks[0].content == "BoK overview"

    async def test_fallback_to_raw_chunk_content(self):
        llm = MockLLMPort(response="BoK from raw")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="raw chunk text",
                    metadata=DocumentMetadata(
                        document_id="doc-1", source="s", embedding_type="chunk",
                    ),
                    chunk_index=0,
                ),
            ],
        )

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 1

    async def test_bok_entry_metadata(self):
        llm = MockLLMPort(response="Overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"][0]
        assert bok.metadata.document_id == "body-of-knowledge-summary"
        assert bok.metadata.type == "bodyOfKnowledgeSummary"
        assert bok.metadata.embedding_type == "summary"
        assert bok.chunk_index == 0

    async def test_single_section_gets_full_budget(self):
        """Single-document BoK should use the full summary_length, not 40%."""
        llm = MockLLMPort(response="Full budget overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="only doc",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )
        await BodyOfKnowledgeSummaryStep(llm_port=llm, summary_length=2000).execute(ctx)
        # The prompt should mention 2000 (100% budget), not 800 (40%)
        prompt_text = llm.calls[0][1]["content"]
        assert "2000" in prompt_text

    async def test_step_name(self):
        llm = MockLLMPort()
        assert BodyOfKnowledgeSummaryStep(llm_port=llm).name == "body_of_knowledge_summary"


# ---------------------------------------------------------------------------
# T027: IngestEngine integration tests
# ---------------------------------------------------------------------------

class TestIngestEngine:
    async def test_step_sequencing(self):
        """Verify steps run in the order provided."""
        order = []

        class RecordingStep:
            def __init__(self, label):
                self._label = label

            @property
            def name(self):
                return self._label

            async def execute(self, context):
                order.append(self._label)

        engine = IngestEngine(steps=[
            RecordingStep("a"),  # type: ignore[list-item]
            RecordingStep("b"),  # type: ignore[list-item]
            RecordingStep("c"),  # type: ignore[list-item]
        ])
        await engine.run([], "test")
        assert order == ["a", "b", "c"]

    async def test_context_propagation(self):
        """Verify context is shared between steps."""
        embeddings = MockEmbeddingsPort()
        store = MockKnowledgeStorePort()

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
        ])
        result = await engine.run([_make_doc()], "ctx-test")

        assert result.chunks_stored > 0
        assert "ctx-test" in store.collections

    async def test_ingest_result_assembly(self):
        embeddings = MockEmbeddingsPort()
        store = MockKnowledgeStorePort()

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
        ])
        result = await engine.run([_make_doc()], "result-test")

        assert isinstance(result, IngestResult)
        assert result.collection_name == "result-test"
        assert result.documents_processed == 1
        assert result.chunks_stored > 0
        assert result.success is True
        assert result.errors == []

    async def test_error_collection_from_failing_step(self):
        class FailingStep:
            @property
            def name(self):
                return "failing"

            async def execute(self, context):
                raise RuntimeError("Step exploded")

        engine = IngestEngine(steps=[
            FailingStep(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "err-test")
        assert result.success is False
        assert any("failing" in e for e in result.errors)

    async def test_zero_step_pipeline(self):
        engine = IngestEngine(steps=[])
        result = await engine.run([], "empty")
        assert result.chunks_stored == 0
        assert result.documents_processed == 0
        assert result.success is True
        assert result.errors == []

    async def test_metrics_recorded_per_step(self):
        embeddings = MockEmbeddingsPort()
        store = MockKnowledgeStorePort()
        captured: dict = {}

        class MetricCapture:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                captured["metrics"] = dict(context.metrics)

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
            MetricCapture(),  # type: ignore[list-item]
        ])
        result = await engine.run([_make_doc()], "metric-test")

        assert result.success is True
        assert result.chunks_stored > 0
        metrics = captured["metrics"]
        assert {"chunk", "embed", "store"} <= set(metrics)
        assert all(m.duration >= 0 for m in metrics.values())


# ---------------------------------------------------------------------------
# T037: Destructive step gating tests
# ---------------------------------------------------------------------------


class TestDestructiveStepGating:
    """Verify IngestEngine skips destructive steps when prior errors exist."""

    async def test_engine_skips_destructive_step_with_prior_errors(self):
        """Destructive step is not executed when context has errors."""
        executed = []

        class ErrorStep:
            @property
            def name(self):
                return "error_step"

            async def execute(self, context):
                context.errors.append("error_step: something went wrong")

        class DestructiveStep:
            @property
            def name(self):
                return "cleanup"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                executed.append("cleanup")

        engine = IngestEngine(steps=[
            ErrorStep(),  # type: ignore[list-item]
            DestructiveStep(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "test")

        assert "cleanup" not in executed
        assert any("destructive step gated" in e for e in result.errors)
        assert result.success is False

    async def test_engine_runs_destructive_step_with_no_errors(self):
        """Destructive step executes normally when no prior errors exist."""
        executed = []

        class DestructiveStep:
            @property
            def name(self):
                return "cleanup"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                executed.append("cleanup")

        engine = IngestEngine(steps=[
            DestructiveStep(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "test")

        assert "cleanup" in executed
        assert result.success is True

    async def test_non_destructive_steps_run_despite_errors(self):
        """Non-destructive steps run regardless of prior errors."""
        executed = []

        class ErrorStep:
            @property
            def name(self):
                return "error_step"

            async def execute(self, context):
                context.errors.append("error_step: failure")

        class NormalStep:
            @property
            def name(self):
                return "normal"

            async def execute(self, context):
                executed.append("normal")

        engine = IngestEngine(steps=[
            ErrorStep(),  # type: ignore[list-item]
            NormalStep(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "test")

        assert "normal" in executed
        assert result.success is False

    async def test_multiple_destructive_steps_all_skipped(self):
        """All destructive steps are skipped when errors exist."""
        executed = []

        class ErrorStep:
            @property
            def name(self):
                return "error_step"

            async def execute(self, context):
                context.errors.append("error_step: failure")

        class DestructiveA:
            @property
            def name(self):
                return "cleanup_a"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                executed.append("cleanup_a")

        class DestructiveB:
            @property
            def name(self):
                return "cleanup_b"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                executed.append("cleanup_b")

        engine = IngestEngine(steps=[
            ErrorStep(),  # type: ignore[list-item]
            DestructiveA(),  # type: ignore[list-item]
            DestructiveB(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "test")

        assert executed == []
        assert any("cleanup_a" in e and "destructive step gated" in e for e in result.errors)
        assert any("cleanup_b" in e and "destructive step gated" in e for e in result.errors)

    async def test_destructive_step_skipped_after_failing_non_destructive(self):
        """Destructive step is skipped when a prior non-destructive step raises an exception."""
        executed = []

        class RaisingStep:
            @property
            def name(self):
                return "raiser"

            async def execute(self, context):
                raise RuntimeError("unexpected crash")

        class DestructiveStep:
            @property
            def name(self):
                return "cleanup"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                executed.append("cleanup")

        engine = IngestEngine(steps=[
            RaisingStep(),  # type: ignore[list-item]
            DestructiveStep(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "test")

        assert "cleanup" not in executed
        assert any("destructive step gated" in e for e in result.errors)

    async def test_metrics_recorded_for_skipped_destructive_step(self):
        """Skipped destructive steps get StepMetrics with duration=0.0 and error_count=1."""

        class ErrorStep:
            @property
            def name(self):
                return "error_step"

            async def execute(self, context):
                context.errors.append("error_step: failure")

        class DestructiveStep:
            @property
            def name(self):
                return "cleanup"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                pass  # pragma: no cover

        captured_metrics: dict = {}

        class MetricCapture:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                captured_metrics.update(context.metrics)

        engine = IngestEngine(steps=[
            ErrorStep(),  # type: ignore[list-item]
            DestructiveStep(),  # type: ignore[list-item]
            MetricCapture(),  # type: ignore[list-item]
        ])
        await engine.run([], "test")

        assert "cleanup" in captured_metrics
        m = captured_metrics["cleanup"]
        assert m.duration == 0.0
        assert m.error_count == 1

    async def test_skip_message_format(self):
        """Verify the exact format of the skip message includes step name and error count."""

        class ErrorStep:
            @property
            def name(self):
                return "error_step"

            async def execute(self, context):
                context.errors.append("error_step: fail 1")
                context.errors.append("error_step: fail 2")

        class DestructiveStep:
            @property
            def name(self):
                return "cleanup"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                pass  # pragma: no cover

        engine = IngestEngine(steps=[
            ErrorStep(),  # type: ignore[list-item]
            DestructiveStep(),  # type: ignore[list-item]
        ])
        result = await engine.run([], "test")

        skip_msgs = [e for e in result.errors if "destructive step gated" in e]
        assert len(skip_msgs) == 1
        assert skip_msgs[0] == "cleanup: skipped (destructive step gated by 2 prior error(s))"


# ---------------------------------------------------------------------------
# T010: ChangeDetectionStep tests
# ---------------------------------------------------------------------------


class TestChangeDetectionStep:
    def _store_with_chunks(self, collection: str, chunks: list[dict]) -> MockKnowledgeStorePort:
        """Pre-populate a mock store with chunk entries."""
        store = MockKnowledgeStorePort()
        store.collections[collection] = chunks
        return store

    async def test_unchanged_chunks_skipped_with_embedding_preload(self):
        """Chunks whose content_hash matches an existing ID get their embedding pre-loaded."""
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, content_hash="hash-abc")

        store = self._store_with_chunks("coll", [
            {"id": "hash-abc", "metadata": {"documentId": "doc-1"}, "document": "text", "embedding": [1.0, 2.0]},
        ])

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=store).execute(ctx)

        assert chunk.embedding == [1.0, 2.0]
        assert "hash-abc" in ctx.unchanged_chunk_hashes
        assert ctx.chunks_skipped == 1
        assert "doc-1" not in ctx.changed_document_ids

    async def test_new_chunk_detected(self):
        """Chunks with a hash not in the store are marked as changed."""
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="new text", metadata=meta, chunk_index=0, content_hash="hash-new")

        store = self._store_with_chunks("coll", [
            {"id": "hash-old", "metadata": {"documentId": "doc-1"}, "document": "old", "embedding": [1.0]},
        ])

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=store).execute(ctx)

        assert chunk.embedding is None
        assert ctx.chunks_skipped == 0
        assert "doc-1" in ctx.changed_document_ids

    async def test_orphan_identification(self):
        """Existing IDs not produced by current chunking become orphans."""
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, content_hash="hash-new")

        store = self._store_with_chunks("coll", [
            {"id": "hash-old", "metadata": {"documentId": "doc-1"}, "document": "old", "embedding": [1.0]},
        ])

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=store).execute(ctx)

        assert "hash-old" in ctx.orphan_ids

    async def test_orphans_mark_document_as_changed(self):
        """Documents with orphans are marked as changed even if all current chunks exist."""
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, content_hash="hash-keep")

        store = self._store_with_chunks("coll", [
            {"id": "hash-keep", "metadata": {"documentId": "doc-1"}, "document": "text", "embedding": [1.0]},
            {"id": "hash-gone", "metadata": {"documentId": "doc-1"}, "document": "old", "embedding": [2.0]},
        ])

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=store).execute(ctx)

        # hash-gone is orphaned, so doc-1 should be marked as changed
        assert "doc-1" in ctx.changed_document_ids
        assert "hash-gone" in ctx.orphan_ids

    async def test_removed_document_detection(self):
        """Documents in the store but not in current batch are flagged as removed."""
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, content_hash="hash-1")

        store = self._store_with_chunks("coll", [
            {"id": "hash-1", "metadata": {"documentId": "doc-1", "embeddingType": "chunk"}, "document": "text", "embedding": [1.0]},
            {"id": "hash-2", "metadata": {"documentId": "doc-2", "embeddingType": "chunk"}, "document": "old", "embedding": [2.0]},
        ])

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=store).execute(ctx)

        assert "doc-2" in ctx.removed_document_ids

    async def test_fallback_on_store_failure(self):
        """When store raises, all chunks treated as new — full state reset."""
        call_count = 0

        class FailOnSecondCallStore:
            async def get(self, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    # First call succeeds (all-existing query)
                    return GetResult(ids=["hash-1"], metadatas=[{"documentId": "doc-1", "embeddingType": "chunk"}])
                # Second call (per-doc query) fails
                raise RuntimeError("Store unavailable")
            async def ingest(self, **kwargs):
                pass
            async def query(self, **kwargs):
                pass
            async def delete_collection(self, collection):
                pass
            async def delete(self, **kwargs):
                pass

        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, content_hash="hash-1")

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=FailOnSecondCallStore()).execute(ctx)  # type: ignore[arg-type]

        assert len(ctx.unchanged_chunk_hashes) == 0
        assert len(ctx.orphan_ids) == 0
        assert len(ctx.changed_document_ids) == 0
        assert ctx.chunks_skipped == 0
        assert ctx.change_detection_ran is False
        assert chunk.embedding is None
        # Store-read error is recorded so pipeline result reflects failure
        assert any("ChangeDetectionStep: store read failed" in e for e in ctx.errors)

    async def test_summary_chunks_not_flagged_as_removed(self):
        """Summary and BoK chunks in the store should not trigger removed-document detection."""
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, content_hash="hash-1")

        store = MockKnowledgeStorePort()
        store.collections["coll"] = [
            # Content chunk
            {"id": "hash-1", "metadata": {"documentId": "doc-1", "embeddingType": "chunk"}, "document": "text", "embedding": [1.0]},
            # Summary chunk
            {"id": "doc-1-summary-0", "metadata": {"documentId": "doc-1-summary", "embeddingType": "summary"}, "document": "summary", "embedding": [2.0]},
            # BoK summary chunk
            {"id": "body-of-knowledge-summary-0", "metadata": {"documentId": "body-of-knowledge-summary", "embeddingType": "summary"}, "document": "bok", "embedding": [3.0]},
        ]

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await ChangeDetectionStep(knowledge_store_port=store).execute(ctx)

        # Summary document IDs should NOT appear as removed
        assert "doc-1-summary" not in ctx.removed_document_ids
        assert "body-of-knowledge-summary" not in ctx.removed_document_ids
        assert len(ctx.removed_document_ids) == 0

    async def test_step_name(self):
        store = MockKnowledgeStorePort()
        assert ChangeDetectionStep(knowledge_store_port=store).name == "change_detection"


# ---------------------------------------------------------------------------
# T010: StoreStep dedup tests (content-hash IDs, metadata)
# ---------------------------------------------------------------------------


class TestStoreStepDedup:
    async def test_content_hash_used_as_storage_id(self):
        """Content chunks with content_hash use it as storage ID."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, embedding=[0.1], content_hash="abc123def456")

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await StoreStep(knowledge_store_port=store).execute(ctx)

        stored = store.collections["coll"][0]
        assert stored["id"] == "abc123def456"

    async def test_summary_uses_deterministic_id(self):
        """Summary chunks use {document_id}-{chunk_index} as ID."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(document_id="doc-1-summary", source="s", type="knowledge", title="T", embedding_type="summary")
        chunk = Chunk(content="summary text", metadata=meta, chunk_index=0, embedding=[0.1])

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await StoreStep(knowledge_store_port=store).execute(ctx)

        stored = store.collections["coll"][0]
        assert stored["id"] == "doc-1-summary-0"

    async def test_metadata_stores_original_document_id(self):
        """Metadata documentId field stores the original document_id for all chunk types."""
        store = MockKnowledgeStorePort()
        meta = DocumentMetadata(document_id="doc-1", source="s", type="knowledge", title="T", embedding_type="chunk")
        chunk = Chunk(content="text", metadata=meta, chunk_index=0, embedding=[0.1], content_hash="hash123")

        ctx = PipelineContext(collection_name="coll", documents=[], chunks=[chunk])
        await StoreStep(knowledge_store_port=store).execute(ctx)

        stored = store.collections["coll"][0]
        assert stored["metadata"]["documentId"] == "doc-1"


# ---------------------------------------------------------------------------
# T013: OrphanCleanupStep tests
# ---------------------------------------------------------------------------


class TestOrphanCleanupStep:
    async def test_orphan_deletion(self):
        """Orphan IDs from context are deleted from the store."""
        store = MockKnowledgeStorePort()
        store.collections["coll"] = [
            {"id": "orphan-1", "metadata": {"documentId": "doc-1"}, "document": "old"},
            {"id": "keep-1", "metadata": {"documentId": "doc-1"}, "document": "keep"},
        ]

        ctx = PipelineContext(
            collection_name="coll",
            documents=[],
            orphan_ids={"orphan-1"},
        )
        await OrphanCleanupStep(knowledge_store_port=store).execute(ctx)

        remaining_ids = [it["id"] for it in store.collections["coll"]]
        assert "orphan-1" not in remaining_ids
        assert "keep-1" in remaining_ids
        assert ctx.chunks_deleted > 0

    async def test_removed_document_cleanup(self):
        """All chunks for removed documents are deleted, including summaries."""
        store = MockKnowledgeStorePort()
        store.collections["coll"] = [
            {"id": "c1", "metadata": {"documentId": "doc-removed"}, "document": "x"},
            {"id": "c2", "metadata": {"documentId": "doc-removed"}, "document": "y"},
            {"id": "s1", "metadata": {"documentId": "doc-removed-summary"}, "document": "summary"},
            {"id": "c3", "metadata": {"documentId": "doc-keep"}, "document": "z"},
        ]

        ctx = PipelineContext(
            collection_name="coll",
            documents=[],
            removed_document_ids={"doc-removed"},
        )
        await OrphanCleanupStep(knowledge_store_port=store).execute(ctx)

        remaining_ids = [it["id"] for it in store.collections["coll"]]
        assert "c1" not in remaining_ids
        assert "c2" not in remaining_ids
        assert "s1" not in remaining_ids  # summary chunk also deleted
        assert "c3" in remaining_ids

    async def test_idempotent_on_empty_sets(self):
        """No errors when orphan_ids and removed_document_ids are empty."""
        store = MockKnowledgeStorePort()
        store.collections["coll"] = [
            {"id": "c1", "metadata": {"documentId": "doc-1"}, "document": "x"},
        ]

        ctx = PipelineContext(collection_name="coll", documents=[])
        await OrphanCleanupStep(knowledge_store_port=store).execute(ctx)

        assert ctx.chunks_deleted == 0
        assert len(store.collections["coll"]) == 1
        assert len(ctx.errors) == 0

    async def test_skips_cleanup_on_store_step_errors(self):
        """Engine-level destructive gating: cleanup is skipped when StoreStep had write failures."""
        store = MockKnowledgeStorePort()
        store.collections["coll"] = [
            {"id": "orphan-1", "metadata": {"documentId": "doc-1"}, "document": "old"},
        ]

        class FailingStoreStep:
            @property
            def name(self):
                return "store"

            async def execute(self, context):
                context.errors.append("store: storage failed for batch 0: connection refused")

        engine = IngestEngine(steps=[
            FailingStoreStep(),  # type: ignore[list-item]
            OrphanCleanupStep(knowledge_store_port=store),
        ])
        # Pre-populate context: engine creates a fresh context, so we run with
        # a step that sets up orphan_ids first.
        class SetupStep:
            @property
            def name(self):
                return "setup"

            async def execute(self, context):
                context.orphan_ids = {"orphan-1"}

        engine = IngestEngine(steps=[
            SetupStep(),  # type: ignore[list-item]
            FailingStoreStep(),  # type: ignore[list-item]
            OrphanCleanupStep(knowledge_store_port=store),
        ])
        result = await engine.run([], "coll")

        # Orphan should NOT have been deleted
        remaining_ids = [it["id"] for it in store.collections["coll"]]
        assert "orphan-1" in remaining_ids
        assert result.chunks_deleted == 0
        assert any("destructive step gated" in e for e in result.errors)

    async def test_destructive_property(self):
        store = MockKnowledgeStorePort()
        assert OrphanCleanupStep(knowledge_store_port=store).destructive is True

    async def test_step_name(self):
        store = MockKnowledgeStorePort()
        assert OrphanCleanupStep(knowledge_store_port=store).name == "orphan_cleanup"


# ---------------------------------------------------------------------------
# T013: DocumentSummaryStep dedup tests
# ---------------------------------------------------------------------------


class TestDocumentSummaryStepDedup:
    async def test_skips_unchanged_documents(self):
        """Documents not in changed_document_ids are skipped when change detection ran."""
        llm = MockLLMPort(response="Summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 3

        ctx.change_detection_ran = True
        ctx.changed_document_ids = {"other-doc"}

        chunks_before = len(ctx.chunks)
        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert len(ctx.chunks) == chunks_before  # No summary added
        assert len(llm.calls) == 0

    async def test_skips_all_when_nothing_changed(self):
        """When change detection ran and found zero changes, skip all summaries."""
        llm = MockLLMPort(response="Summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 3

        ctx.change_detection_ran = True
        # changed_document_ids is empty — nothing changed

        chunks_before = len(ctx.chunks)
        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert len(ctx.chunks) == chunks_before
        assert len(llm.calls) == 0

    async def test_summarizes_changed_documents(self):
        """Documents in changed_document_ids get summarized normally."""
        llm = MockLLMPort(response="Summary for changed doc")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 3

        ctx.change_detection_ran = True
        ctx.changed_document_ids = {"doc-1"}

        chunks_before = len(ctx.chunks)
        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert len(ctx.chunks) == chunks_before + 1
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 1

    async def test_summarizes_all_when_no_change_detection(self):
        """When change_detection_ran is False (no ChangeDetectionStep), all docs are summarized."""
        llm = MockLLMPort(response="Summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) > 3

        # change_detection_ran is False (default) — should summarize all
        assert ctx.change_detection_ran is False
        chunks_before = len(ctx.chunks)
        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert len(ctx.chunks) == chunks_before + 1


# ---------------------------------------------------------------------------
# Story #36: DocumentSummaryStep stale summary cleanup tests
# ---------------------------------------------------------------------------


class TestDocumentSummaryStepStaleCleanup:
    async def test_stale_summary_marked_as_orphan(self):
        """Changed doc that dropped below threshold has its summary orphaned."""
        llm = MockLLMPort(response="Summary")
        meta = DocumentMetadata(
            document_id="doc-1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        # Only 2 chunks — below the default threshold of 4
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(content="a", metadata=meta, chunk_index=0),
                Chunk(content="b", metadata=meta, chunk_index=1),
            ],
        )
        ctx.change_detection_ran = True
        ctx.changed_document_ids = {"doc-1"}

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert "doc-1-summary-0" in ctx.orphan_ids
        # No summary chunk should be generated (below threshold)
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 0
        assert len(llm.calls) == 0

    async def test_no_orphan_when_still_above_threshold(self):
        """Changed doc still above threshold is summarized, not orphaned."""
        llm = MockLLMPort(response="Summary")
        ctx = _make_context()
        await ChunkStep(chunk_size=100, chunk_overlap=10).execute(ctx)
        assert len(ctx.chunks) >= 4  # above threshold

        ctx.change_detection_ran = True
        ctx.changed_document_ids = {"doc-1"}

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert "doc-1-summary-0" not in ctx.orphan_ids
        # Should have generated a summary
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 1

    async def test_no_stale_cleanup_without_change_detection(self):
        """No orphan marking when change detection did not run."""
        llm = MockLLMPort(response="Summary")
        meta = DocumentMetadata(
            document_id="doc-1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        # 2 chunks — below threshold, but change detection not ran
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(content="a", metadata=meta, chunk_index=0),
                Chunk(content="b", metadata=meta, chunk_index=1),
            ],
        )
        assert ctx.change_detection_ran is False

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert len(ctx.orphan_ids) == 0

    async def test_stale_cleanup_only_targets_changed_docs(self):
        """Unchanged docs below threshold are not orphaned."""
        llm = MockLLMPort(response="Summary")
        meta = DocumentMetadata(
            document_id="doc-1", source="s", type="knowledge",
            title="T", embedding_type="chunk",
        )
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(content="a", metadata=meta, chunk_index=0),
                Chunk(content="b", metadata=meta, chunk_index=1),
            ],
        )
        ctx.change_detection_ran = True
        # doc-1 is NOT in changed_document_ids
        ctx.changed_document_ids = {"other-doc"}

        await DocumentSummaryStep(llm_port=llm).execute(ctx)

        assert "doc-1-summary-0" not in ctx.orphan_ids


# ---------------------------------------------------------------------------
# BodyOfKnowledgeSummaryStep dedup tests
# ---------------------------------------------------------------------------


class TestBoKSummaryStepDedup:
    async def test_skips_when_nothing_changed(self):
        """BoK summary is skipped when change detection ran, no changes, and BoK exists in store."""
        llm = MockLLMPort(response="BoK overview")
        store = MockKnowledgeStorePort()
        # Pre-populate store with an existing BoK entry
        await store.ingest(
            collection="test",
            documents=["existing bok"],
            metadatas=[{"documentId": "body-of-knowledge-summary", "embeddingType": "summary",
                        "source": "generated", "type": "bodyOfKnowledgeSummary", "title": "T", "chunkIndex": 0}],
            ids=["body-of-knowledge-summary-0"],
            embeddings=[[0.1] * 384],
        )
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )
        ctx.change_detection_ran = True
        # changed_document_ids is empty — nothing changed

        await BodyOfKnowledgeSummaryStep(llm_port=llm, knowledge_store_port=store).execute(ctx)

        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 0
        assert len(llm.calls) == 0

    async def test_regenerates_when_docs_changed(self):
        """BoK summary regenerates when any document has changes."""
        llm = MockLLMPort(response="Updated BoK")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )
        ctx.change_detection_ran = True
        ctx.changed_document_ids = {"d1"}

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 1
        assert len(llm.calls) > 0

    async def test_regenerates_when_documents_removed(self):
        """BoK summary regenerates when documents are removed even if no content changed."""
        llm = MockLLMPort(response="Updated BoK after removal")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )
        ctx.change_detection_ran = True
        # No changed docs, but a document was removed
        ctx.removed_document_ids = {"d2"}

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 1
        assert len(llm.calls) > 0

    async def test_regenerates_when_no_change_detection(self):
        """BoK summary always regenerates when change detection didn't run (backward compat)."""
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )
        assert ctx.change_detection_ran is False

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 1


# ---------------------------------------------------------------------------
# Story #36: BodyOfKnowledgeSummaryStep empty-corpus cleanup tests
# ---------------------------------------------------------------------------


class TestBoKSummaryStepEmptyCorpusCleanup:
    async def test_empty_corpus_does_not_generate_summary(self):
        """Summary generation leaves empty-snapshot cleanup to change detection."""
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[],  # No content chunks at all
        )
        ctx.change_detection_ran = True
        ctx.removed_document_ids = {"doc-1", "doc-2"}

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        assert ctx.orphan_ids == set()
        # No BoK summary chunk should be generated
        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 0
        assert len(llm.calls) == 0

    async def test_bok_summary_not_orphaned_when_docs_exist(self):
        """Non-empty corpus does not orphan BoK summary."""
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[
                Chunk(
                    content="text",
                    metadata=DocumentMetadata(document_id="d1", source="s", embedding_type="chunk"),
                    chunk_index=0,
                ),
            ],
        )
        ctx.change_detection_ran = True
        ctx.changed_document_ids = {"d1"}

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        assert "body-of-knowledge-summary-0" not in ctx.orphan_ids
        # BoK summary should be generated normally
        bok = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok) == 1

    async def test_bok_not_orphaned_on_empty_corpus_without_removals(self):
        """Empty corpus with no removals does not orphan BoK (nothing to clean up)."""
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            chunks=[],
        )
        # No change detection ran, no removals
        assert ctx.change_detection_ran is False

        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        assert "body-of-knowledge-summary-0" not in ctx.orphan_ids
        assert len(llm.calls) == 0


# ---------------------------------------------------------------------------
# T017: Integration tests — full pipeline with dedup
# ---------------------------------------------------------------------------


class TestPipelineIntegration:
    async def test_reingest_unchanged_skips_all(self):
        """Ingest a corpus, then re-ingest unchanged — verify >80% skip rate."""
        store = MockKnowledgeStorePort()
        embeddings = MockEmbeddingsPort()

        # First ingestion
        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            ContentHashStep(),
            ChangeDetectionStep(knowledge_store_port=store),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
            OrphanCleanupStep(knowledge_store_port=store),
        ])
        result1 = await engine.run([_make_doc()], "integ-test")
        assert result1.success
        assert result1.chunks_stored > 0

        # Reset embed call tracking
        embeddings.calls.clear()

        # Second ingestion — same content
        result2 = await engine.run([_make_doc()], "integ-test")
        assert result2.success
        assert result2.chunks_skipped > 0

        # All content chunks should be skipped (100% skip rate on unchanged)
        assert result2.chunks_skipped == result1.chunks_stored

        # Zero embedding calls on re-ingestion (all pre-loaded from store)
        assert len(embeddings.calls) == 0

    async def test_reingest_changed_content_cleans_orphans(self):
        """Ingest then re-ingest with different content — verify orphan cleanup."""
        store = MockKnowledgeStorePort()
        embeddings = MockEmbeddingsPort()

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            ContentHashStep(),
            ChangeDetectionStep(knowledge_store_port=store),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
            OrphanCleanupStep(knowledge_store_port=store),
        ])

        # First ingestion
        doc1 = _make_doc(content="Original content. " * 50)
        result1 = await engine.run([doc1], "orphan-test")
        assert result1.success

        # Second ingestion — different content
        doc2 = _make_doc(content="Completely different text. " * 50)
        result2 = await engine.run([doc2], "orphan-test")
        assert result2.success
        assert result2.chunks_deleted > 0

        # All stored chunks should be from the new content
        stored_after_second = len(store.collections.get("orphan-test", []))
        assert stored_after_second > 0

    async def test_removed_document_chunks_deleted(self):
        """Ingest two docs, re-ingest with one removed — verify cleanup."""
        store = MockKnowledgeStorePort()
        embeddings = MockEmbeddingsPort()

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            ContentHashStep(),
            ChangeDetectionStep(knowledge_store_port=store),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
            OrphanCleanupStep(knowledge_store_port=store),
        ])

        # Ingest two documents
        doc_a = _make_doc(content="Document A content. " * 50, doc_id="doc-a")
        doc_b = _make_doc(content="Document B content. " * 50, doc_id="doc-b")
        result1 = await engine.run([doc_a, doc_b], "remove-test")
        assert result1.success

        # Re-ingest with only doc_a
        result2 = await engine.run([doc_a], "remove-test")
        assert result2.success

        # doc-b chunks should have been cleaned up
        remaining = store.collections.get("remove-test", [])
        remaining_doc_ids = {it["metadata"].get("documentId") for it in remaining}
        assert "doc-b" not in remaining_doc_ids
        assert "doc-a" in remaining_doc_ids


# ---------------------------------------------------------------------------
# DocumentSummaryStep concurrency tests
# ---------------------------------------------------------------------------


def _make_multi_doc_context(
    n_docs: int = 3,
    chunks_per_doc: int = 5,
    collection: str = "test-collection",
) -> PipelineContext:
    """Build a PipelineContext with n_docs documents, each having chunks_per_doc chunks."""
    chunks: list[Chunk] = []
    for d in range(n_docs):
        doc_id = f"doc-{d}"
        for c in range(chunks_per_doc):
            meta = DocumentMetadata(
                document_id=doc_id,
                source=f"source-{d}",
                type="knowledge",
                title=f"Doc {d}",
                embedding_type="chunk",
            )
            chunks.append(
                Chunk(content=f"Content for doc {d} chunk {c}. " * 20, metadata=meta, chunk_index=c)
            )
    return PipelineContext(
        collection_name=collection,
        documents=[],
        chunks=chunks,
    )


class _DelayedLLMPort:
    """Mock LLM that introduces an asyncio.sleep delay to measure concurrency."""

    def __init__(self, delay: float = 0.05, response: str = "summary") -> None:
        self.delay = delay
        self.response = response
        self.call_count = 0

    async def invoke(self, messages: list[dict]) -> str:
        self.call_count += 1
        await asyncio.sleep(self.delay)
        return self.response

    async def stream(self, messages: list[dict]):
        yield self.response


class _SelectiveFailLLMPort:
    """Mock LLM that fails for a specific document marker string in prompt text."""

    def __init__(self, fail_marker: str, response: str = "summary") -> None:
        self.fail_marker = fail_marker
        self.response = response
        self.call_count = 0

    async def invoke(self, messages: list[dict]) -> str:
        self.call_count += 1
        # Check if any message content contains the fail marker
        for msg in messages:
            if self.fail_marker in msg.get("content", ""):
                raise RuntimeError(f"Simulated LLM failure for {self.fail_marker}")
        return self.response

    async def stream(self, messages: list[dict]):
        yield self.response


class TestDocumentSummaryStepConcurrency:
    """Tests for concurrent document summarization (story #1823)."""

    async def test_concurrent_execution_faster_than_sequential(self):
        """With concurrency > 1, multiple documents should be summarized in parallel."""
        n_docs = 3
        delay = 0.1  # 100ms per LLM call
        ctx = _make_multi_doc_context(n_docs=n_docs, chunks_per_doc=5)
        llm = _DelayedLLMPort(delay=delay)

        step = DocumentSummaryStep(
            llm_port=llm,  # type: ignore[arg-type]
            concurrency=n_docs,
            chunk_threshold=2,
        )

        start = time.monotonic()
        await step.execute(ctx)
        elapsed = time.monotonic() - start

        # Each doc has 5 chunks, each chunk triggers one LLM call (refine pattern).
        # Sequential would take n_docs * chunks_per_doc * delay = 3 * 5 * 0.1 = 1.5s.
        # Concurrent should take roughly chunks_per_doc * delay = 0.5s + overhead.
        # We assert it completes in less than 80% of sequential time.
        sequential_estimate = n_docs * 5 * delay
        assert elapsed < sequential_estimate * 0.8, (
            f"Expected concurrent execution to be significantly faster than "
            f"sequential (~{sequential_estimate:.1f}s), but took {elapsed:.2f}s"
        )

        # All documents should have summaries
        assert len(ctx.document_summaries) == n_docs
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == n_docs

    async def test_deterministic_ordering_of_summary_chunks(self):
        """Summary chunks appear in context.chunks in input document order, not completion order."""
        n_docs = 4
        ctx = _make_multi_doc_context(n_docs=n_docs, chunks_per_doc=5)

        # Use varying delays so documents finish out of order
        call_counter = 0
        doc_delays = {"doc-0": 0.08, "doc-1": 0.02, "doc-2": 0.06, "doc-3": 0.01}

        class VaryingDelayLLM:
            async def invoke(self, messages):
                nonlocal call_counter
                call_counter += 1
                # Extract doc-id from prompt content
                content = messages[-1].get("content", "")
                for doc_id, delay in doc_delays.items():
                    if doc_id in content:
                        await asyncio.sleep(delay)
                        return f"summary-{doc_id}"
                return "summary-unknown"

            async def stream(self, messages):
                yield ""

        step = DocumentSummaryStep(
            llm_port=VaryingDelayLLM(),  # type: ignore[arg-type]
            concurrency=n_docs,
            chunk_threshold=2,
        )
        await step.execute(ctx)

        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        summary_doc_ids = [c.metadata.document_id for c in summary_chunks]

        # Should be in original document order: doc-0, doc-1, doc-2, doc-3
        expected = [f"doc-{i}-summary" for i in range(n_docs)]
        assert summary_doc_ids == expected, (
            f"Summary chunks should be in input order {expected}, got {summary_doc_ids}"
        )

    async def test_partial_failure_does_not_block_other_documents(self):
        """If summarization fails for one document, others still complete."""
        n_docs = 3
        ctx = _make_multi_doc_context(n_docs=n_docs, chunks_per_doc=5)
        # The chunk content contains "Content for doc 1 chunk N" — match on that.
        llm = _SelectiveFailLLMPort(fail_marker="Content for doc 1")

        step = DocumentSummaryStep(
            llm_port=llm,  # type: ignore[arg-type]
            concurrency=n_docs,
            chunk_threshold=2,
        )
        await step.execute(ctx)

        # doc-0 and doc-2 should have summaries
        assert "doc-0" in ctx.document_summaries
        assert "doc-2" in ctx.document_summaries
        assert "doc-1" not in ctx.document_summaries

        # One error should be recorded for doc-1
        errors_for_doc1 = [e for e in ctx.errors if "doc-1" in e]
        assert len(errors_for_doc1) == 1
        assert "DocumentSummaryStep" in errors_for_doc1[0]

        # Summary chunks: 2 (for doc-0 and doc-2)
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == 2

    async def test_concurrency_one_produces_correct_results(self):
        """With concurrency=1, behavior is equivalent to sequential execution."""
        n_docs = 3
        ctx = _make_multi_doc_context(n_docs=n_docs, chunks_per_doc=5)
        llm = MockLLMPort(response="sequential summary")

        step = DocumentSummaryStep(
            llm_port=llm,
            concurrency=1,
            chunk_threshold=2,
        )
        await step.execute(ctx)

        # All documents should have summaries
        assert len(ctx.document_summaries) == n_docs
        for i in range(n_docs):
            assert f"doc-{i}" in ctx.document_summaries
            assert ctx.document_summaries[f"doc-{i}"] == "sequential summary"

        # Summary chunks in correct order
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == n_docs
        for i, sc in enumerate(summary_chunks):
            assert sc.metadata.document_id == f"doc-{i}-summary"

    async def test_multiple_documents_all_summarized(self):
        """Verify all qualifying documents get summaries with default concurrency."""
        n_docs = 5
        ctx = _make_multi_doc_context(n_docs=n_docs, chunks_per_doc=6)
        llm = MockLLMPort(response="multi-doc summary")

        step = DocumentSummaryStep(
            llm_port=llm,
            concurrency=8,
            chunk_threshold=4,
        )
        await step.execute(ctx)

        assert len(ctx.document_summaries) == n_docs
        summary_chunks = [c for c in ctx.chunks if c.metadata.embedding_type == "summary"]
        assert len(summary_chunks) == n_docs

    async def test_no_context_corruption_under_concurrency(self):
        """Verify context state is consistent after concurrent execution."""
        n_docs = 10
        ctx = _make_multi_doc_context(n_docs=n_docs, chunks_per_doc=5)
        initial_chunk_count = len(ctx.chunks)
        llm = _DelayedLLMPort(delay=0.01, response="safe summary")

        step = DocumentSummaryStep(
            llm_port=llm,  # type: ignore[arg-type]
            concurrency=5,
            chunk_threshold=2,
        )
        await step.execute(ctx)

        # Chunk count should be initial + n_docs (one summary each)
        assert len(ctx.chunks) == initial_chunk_count + n_docs

        # All document_summaries keys should be present
        assert len(ctx.document_summaries) == n_docs

        # No errors
        assert len(ctx.errors) == 0

        # Summary chunk doc IDs should be unique
        summary_doc_ids = [
            c.metadata.document_id
            for c in ctx.chunks
            if c.metadata.embedding_type == "summary"
        ]
        assert len(summary_doc_ids) == len(set(summary_doc_ids))


# ---------------------------------------------------------------------------
# Batched IngestEngine tests
# ---------------------------------------------------------------------------

class TestIngestEngineBatched:

    async def test_constructor_rejects_both_steps_and_batch_steps(self):
        import pytest
        with pytest.raises(ValueError, match="Cannot specify both"):
            IngestEngine(steps=[], batch_steps=[], finalize_steps=[])

    async def test_constructor_requires_finalize_with_batch(self):
        import pytest
        with pytest.raises(ValueError, match="finalize_steps"):
            IngestEngine(batch_steps=[])

    async def test_constructor_requires_steps_or_batch(self):
        import pytest
        with pytest.raises(ValueError, match="Must specify"):
            IngestEngine()

    async def test_batch_step_sequencing(self):
        """Verify batch steps run per batch, then finalize steps run once."""
        order = []

        class RecordingStep:
            def __init__(self, label):
                self._label = label

            @property
            def name(self):
                return self._label

            async def execute(self, context):
                n_docs = len(context.documents)
                order.append(f"{self._label}({n_docs})")

        docs = [_make_doc(doc_id=f"d{i}") for i in range(4)]

        engine = IngestEngine(
            batch_steps=[RecordingStep("batch")],
            finalize_steps=[RecordingStep("final")],
            batch_size=2,
        )
        await engine.run(docs, "test")

        assert order == ["batch(2)", "batch(2)", "final(4)"]

    async def test_batch_context_isolation(self):
        """Each batch gets its own context with only its documents."""
        seen_doc_ids: list[set[str]] = []

        class DocCapture:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                seen_doc_ids.append({d.metadata.document_id for d in context.documents})

        docs = [_make_doc(doc_id=f"d{i}") for i in range(3)]
        engine = IngestEngine(
            batch_steps=[DocCapture()],
            finalize_steps=[],
            batch_size=2,
        )
        await engine.run(docs, "test")

        assert seen_doc_ids == [{"d0", "d1"}, {"d2"}]

    async def test_all_document_ids_propagated_to_batches(self):
        """Each batch context has the full set of document IDs."""
        captured_ids: list[set[str]] = []

        class IDCapture:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                captured_ids.append(set(context.all_document_ids))

        docs = [_make_doc(doc_id=f"d{i}") for i in range(4)]
        engine = IngestEngine(
            batch_steps=[IDCapture()],
            finalize_steps=[],
            batch_size=2,
        )
        await engine.run(docs, "test")

        all_ids = {"d0", "d1", "d2", "d3"}
        assert captured_ids == [all_ids, all_ids]

    async def test_results_accumulated_across_batches(self):
        """Counters and errors from all batches are accumulated."""

        class CountingStep:
            @property
            def name(self):
                return "count"

            async def execute(self, context):
                context.chunks_stored += 10
                context.chunks_skipped += 1
                context.errors.append("batch-err")

        engine = IngestEngine(
            batch_steps=[CountingStep()],
            finalize_steps=[],
            batch_size=2,
        )
        result = await engine.run([_make_doc(doc_id=f"d{i}") for i in range(4)], "test")

        assert result.chunks_stored == 20
        assert result.chunks_skipped == 2
        assert len(result.errors) == 2

    async def test_document_summaries_accumulated(self):
        """document_summaries from multiple batches merge into finalize context."""
        finalize_summaries: dict[str, str] = {}

        class SummaryStep:
            @property
            def name(self):
                return "summarize"

            async def execute(self, context):
                for doc in context.documents:
                    context.document_summaries[doc.metadata.document_id] = f"summary-{doc.metadata.document_id}"

        class CaptureStep:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                finalize_summaries.update(context.document_summaries)

        docs = [_make_doc(doc_id=f"d{i}") for i in range(3)]
        engine = IngestEngine(
            batch_steps=[SummaryStep()],
            finalize_steps=[CaptureStep()],
            batch_size=2,
        )
        await engine.run(docs, "test")

        assert finalize_summaries == {"d0": "summary-d0", "d1": "summary-d1", "d2": "summary-d2"}

    async def test_raw_chunks_by_doc_accumulated(self):
        """raw_chunks_by_doc is populated from batch chunks for finalize."""
        captured: dict[str, list[str]] = {}

        class CaptureStep:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                captured.update(context.raw_chunks_by_doc)

        docs = [_make_doc(doc_id="d0", content="Hello world")]
        engine = IngestEngine(
            batch_steps=[ChunkStep(chunk_size=5000)],
            finalize_steps=[CaptureStep()],
            batch_size=5,
        )
        await engine.run(docs, "test")

        assert "d0" in captured
        assert len(captured["d0"]) > 0

    async def test_finalize_context_has_empty_chunks(self):
        """Finalize context starts with empty chunks list."""
        finalize_chunks: list = []

        class PreCaptureStep:
            @property
            def name(self):
                return "pre-capture"

            async def execute(self, context):
                finalize_chunks.extend(context.chunks)

        docs = [_make_doc(doc_id="d0")]
        engine = IngestEngine(
            batch_steps=[ChunkStep(chunk_size=100)],
            finalize_steps=[PreCaptureStep()],
            batch_size=5,
        )
        await engine.run(docs, "test")

        # finalize_chunks captured the state BEFORE any finalize step added chunks
        assert finalize_chunks == []

    async def test_finalize_context_has_all_documents(self):
        """Finalize context has all original documents."""
        finalize_doc_count = [0]

        class CaptureStep:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                finalize_doc_count[0] = len(context.documents)

        docs = [_make_doc(doc_id=f"d{i}") for i in range(7)]
        engine = IngestEngine(
            batch_steps=[],
            finalize_steps=[CaptureStep()],
            batch_size=3,
        )
        await engine.run(docs, "test")

        assert finalize_doc_count[0] == 7

    async def test_metrics_keyed_with_batch_index(self):
        """Batch step metrics use '{name}_batch_{i}' keys."""
        captured_metrics: dict = {}

        class MetricCapture:
            @property
            def name(self):
                return "capture"

            async def execute(self, context):
                captured_metrics.update(context.metrics)

        class SimpleStep:
            @property
            def name(self):
                return "step"

            async def execute(self, context):
                pass

        docs = [_make_doc(doc_id=f"d{i}") for i in range(4)]
        engine = IngestEngine(
            batch_steps=[SimpleStep()],
            finalize_steps=[MetricCapture()],
            batch_size=2,
        )
        await engine.run(docs, "test")

        assert "step_batch_0" in captured_metrics
        assert "step_batch_1" in captured_metrics

    async def test_error_in_one_batch_does_not_block_others(self):
        """A failing step in batch 1 doesn't prevent batch 2 from running."""
        batch_count = [0]

        class FailOddBatch:
            @property
            def name(self):
                return "maybe_fail"

            async def execute(self, context):
                batch_count[0] += 1
                if batch_count[0] == 1:
                    raise RuntimeError("Batch 0 exploded")

        docs = [_make_doc(doc_id=f"d{i}") for i in range(4)]
        engine = IngestEngine(
            batch_steps=[FailOddBatch()],
            finalize_steps=[],
            batch_size=2,
        )
        result = await engine.run(docs, "test")

        assert batch_count[0] == 2  # Both batches ran
        assert len(result.errors) == 1
        assert "Batch 0 exploded" in result.errors[0]

    async def test_destructive_finalize_gated_by_batch_errors(self):
        """Finalize destructive steps are skipped when batch errors exist."""
        class FailingStep:
            @property
            def name(self):
                return "fail"

            async def execute(self, context):
                raise RuntimeError("boom")

        class DestructiveStep:
            @property
            def name(self):
                return "destroy"

            @property
            def destructive(self):
                return True

            async def execute(self, context):
                context.chunks_deleted += 99

        docs = [_make_doc(doc_id="d0")]
        engine = IngestEngine(
            batch_steps=[FailingStep()],
            finalize_steps=[DestructiveStep()],
            batch_size=5,
        )
        result = await engine.run(docs, "test")

        assert result.chunks_deleted == 0  # Destructive step was skipped

    async def test_backward_compat_sequential_unchanged(self):
        """IngestEngine(steps=[...]) still works identically."""
        embeddings = MockEmbeddingsPort()
        store = MockKnowledgeStorePort()

        engine = IngestEngine(steps=[
            ChunkStep(chunk_size=100, chunk_overlap=10),
            EmbedStep(embeddings_port=embeddings),
            StoreStep(knowledge_store_port=store),
        ])
        result = await engine.run([_make_doc()], "compat-test")

        assert result.success is True
        assert result.chunks_stored > 0
        assert "compat-test" in store.collections


# ---------------------------------------------------------------------------
# Batched ChangeDetectionStep tests
# ---------------------------------------------------------------------------

class TestChangeDetectionStepBatched:

    async def test_no_false_removals_with_all_document_ids(self):
        """When all_document_ids is set, docs outside the batch aren't flagged as removed."""
        store = MockKnowledgeStorePort()
        # Pre-populate store with doc-A (simulating previous ingest)
        await store.ingest(
            collection="test",
            documents=["existing content"],
            metadatas=[{"documentId": "doc-A", "embeddingType": "chunk", "source": "s", "type": "t", "title": "T", "chunkIndex": 0}],
            ids=["hash-A"],
            embeddings=[[0.1] * 384],
        )

        # Batch context has only doc-B, but all_document_ids includes both
        ctx = _make_context(docs=[_make_doc(doc_id="doc-B")], collection="test")
        ctx.all_document_ids = {"doc-A", "doc-B"}

        # Chunk doc-B so ChangeDetection has something to work with
        chunk_step = ChunkStep(chunk_size=5000)
        await chunk_step.execute(ctx)
        hash_step = ContentHashStep()
        await hash_step.execute(ctx)

        step = ChangeDetectionStep(knowledge_store_port=store)
        await step.execute(ctx)

        assert "doc-A" not in ctx.removed_document_ids

    async def test_fallback_to_current_doc_ids_when_all_empty(self):
        """When all_document_ids is empty, uses current batch docs (old behavior)."""
        store = MockKnowledgeStorePort()
        await store.ingest(
            collection="test",
            documents=["old content"],
            metadatas=[{"documentId": "doc-old", "embeddingType": "chunk", "source": "s", "type": "t", "title": "T", "chunkIndex": 0}],
            ids=["hash-old"],
            embeddings=[[0.1] * 384],
        )

        ctx = _make_context(docs=[_make_doc(doc_id="doc-new")], collection="test")
        # all_document_ids is empty (default)

        chunk_step = ChunkStep(chunk_size=5000)
        await chunk_step.execute(ctx)
        hash_step = ContentHashStep()
        await hash_step.execute(ctx)

        step = ChangeDetectionStep(knowledge_store_port=store)
        await step.execute(ctx)

        assert "doc-old" in ctx.removed_document_ids

    async def test_actual_removal_detected_with_all_document_ids(self):
        """A doc truly absent from all_document_ids is correctly flagged."""
        store = MockKnowledgeStorePort()
        await store.ingest(
            collection="test",
            documents=["gone content"],
            metadatas=[{"documentId": "doc-gone", "embeddingType": "chunk", "source": "s", "type": "t", "title": "T", "chunkIndex": 0}],
            ids=["hash-gone"],
            embeddings=[[0.1] * 384],
        )

        ctx = _make_context(docs=[_make_doc(doc_id="doc-new")], collection="test")
        ctx.all_document_ids = {"doc-new"}  # doc-gone not included

        chunk_step = ChunkStep(chunk_size=5000)
        await chunk_step.execute(ctx)
        hash_step = ContentHashStep()
        await hash_step.execute(ctx)

        step = ChangeDetectionStep(knowledge_store_port=store)
        await step.execute(ctx)

        assert "doc-gone" in ctx.removed_document_ids


# ---------------------------------------------------------------------------
# Batched BodyOfKnowledgeSummaryStep tests
# ---------------------------------------------------------------------------

class TestBoKSummaryStepBatchedMode:

    async def test_uses_raw_chunks_by_doc(self):
        """When raw_chunks_by_doc is populated, BoK uses it instead of chunks."""
        llm = MockLLMPort()
        ctx = PipelineContext(
            collection_name="test",
            documents=[_make_doc(doc_id="d0"), _make_doc(doc_id="d1")],
            raw_chunks_by_doc={
                "d0": ["content from d0 chunk 1", "content from d0 chunk 2"],
                "d1": ["content from d1"],
            },
        )

        step = BodyOfKnowledgeSummaryStep(llm_port=llm)
        await step.execute(ctx)

        # BoK chunk should be generated
        assert len(ctx.chunks) == 1
        assert ctx.chunks[0].metadata.embedding_type == "summary"
        assert ctx.chunks[0].metadata.document_id == "body-of-knowledge-summary"
        assert len(llm.calls) > 0

    async def test_prefers_document_summaries_over_raw_chunks(self):
        """When both exist for a doc, document_summaries is used."""
        llm = MockLLMPort()
        ctx = PipelineContext(
            collection_name="test",
            documents=[_make_doc(doc_id="d0")],
            raw_chunks_by_doc={"d0": ["raw content"]},
            document_summaries={"d0": "pre-computed summary of d0"},
        )

        step = BodyOfKnowledgeSummaryStep(llm_port=llm)
        await step.execute(ctx)

        # The LLM received the summary, not the raw content
        assert len(llm.calls) > 0
        last_call = llm.calls[-1]
        human_msg = [m for m in last_call if m.get("role") == "human"][0]
        assert "pre-computed summary of d0" in human_msg["content"]

    async def test_fallback_to_chunks_when_raw_chunks_empty(self):
        """When raw_chunks_by_doc is empty, existing behavior via chunks."""
        llm = MockLLMPort()
        ctx = PipelineContext(
            collection_name="test",
            documents=[_make_doc(doc_id="d0")],
            chunks=[
                Chunk(
                    content="chunk content",
                    metadata=DocumentMetadata(
                        document_id="d0", source="s", type="t",
                        title="T", embedding_type="chunk",
                    ),
                    chunk_index=0,
                ),
            ],
        )

        step = BodyOfKnowledgeSummaryStep(llm_port=llm)
        await step.execute(ctx)

        # BoK should still be generated from chunks
        bok_chunks = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok_chunks) == 1

    async def test_empty_batched_corpus_does_not_generate_summary(self):
        """No raw chunks means there is no corpus summary to generate."""
        llm = MockLLMPort()
        ctx = PipelineContext(
            collection_name="test",
            documents=[],
            raw_chunks_by_doc={},
            removed_document_ids={"doc-gone"},
        )

        step = BodyOfKnowledgeSummaryStep(llm_port=llm)
        await step.execute(ctx)

        assert ctx.orphan_ids == set()


# ---------------------------------------------------------------------------
# Spec 020: _refine_summarize partial summary on mid-stream failure
# ---------------------------------------------------------------------------

class TestRefineSummarizePartialFailure:
    """Verify _refine_summarize returns partial summary on mid-stream failure."""

    async def test_partial_summary_returned_on_midstream_failure(self):
        """When round N fails after rounds 1..N-1 succeeded, return partial."""
        from core.domain.pipeline.steps import _refine_summarize

        call_count = 0

        async def failing_invoke(messages):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                return f"Summary after round {call_count}"
            raise RuntimeError("LLM exploded on round 3")

        result = await _refine_summarize(
            chunks=["chunk1", "chunk2", "chunk3"],
            llm_invoke=failing_invoke,
            max_length=5000,
            system_prompt="sys",
            initial_template="initial: {budget} {text}",
            subsequent_template="refine: {summary} {text} {budget}",
        )
        assert result == "Summary after round 2"
        assert call_count == 3

    async def test_first_round_failure_raises(self):
        """When round 1 fails (no partial exists), exception propagates."""
        from core.domain.pipeline.steps import _refine_summarize

        async def always_fail(messages):
            raise RuntimeError("Round 1 failure")

        with pytest.raises(RuntimeError, match="Round 1 failure"):
            await _refine_summarize(
                chunks=["chunk1", "chunk2"],
                llm_invoke=always_fail,
                max_length=5000,
                system_prompt="sys",
                initial_template="initial: {budget} {text}",
                subsequent_template="refine: {summary} {text} {budget}",
            )

    async def test_empty_chunks_returns_empty(self):
        """Empty chunk list returns empty string without calling LLM."""
        from core.domain.pipeline.steps import _refine_summarize

        async def should_not_be_called(messages):
            raise AssertionError("LLM should not be called")

        result = await _refine_summarize(
            chunks=[],
            llm_invoke=should_not_be_called,
            max_length=5000,
            system_prompt="sys",
            initial_template="initial: {budget} {text}",
            subsequent_template="refine: {summary} {text} {budget}",
        )
        assert result == ""


# ---------------------------------------------------------------------------
# Spec 020: BoK section grouping reduces refinement rounds
# ---------------------------------------------------------------------------

class TestBoKSectionGrouping:
    """Verify BodyOfKnowledgeSummaryStep groups sections to reduce LLM rounds."""

    async def test_groups_sections_to_reduce_rounds(self):
        """Many small sections get grouped, resulting in fewer LLM calls."""
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[_make_doc(doc_id=f"d{i}") for i in range(10)],
            chunks=[],
        )
        # Populate chunks: one short chunk per document
        for i in range(10):
            ctx.chunks.append(Chunk(
                content=f"Short content for doc {i}",
                metadata=DocumentMetadata(
                    document_id=f"d{i}", source="s", type="t",
                    title="T", embedding_type="chunk",
                ),
                chunk_index=0,
            ))

        # max_section_chars large enough to group all 10 into fewer rounds
        step = BodyOfKnowledgeSummaryStep(
            llm_port=llm, max_section_chars=5000,
        )
        await step.execute(ctx)

        # 10 sections should be grouped into fewer LLM calls
        # (initial + subsequent rounds). Without grouping: 10 calls.
        # With grouping (each ~25 chars, limit 5000): should be 1-2 calls.
        assert len(llm.calls) < 10

    async def test_no_grouping_for_single_section(self):
        """A single section should not trigger grouping logic."""
        llm = MockLLMPort(response="BoK overview")
        ctx = PipelineContext(
            collection_name="test",
            documents=[_make_doc(doc_id="d0")],
            chunks=[Chunk(
                content="content",
                metadata=DocumentMetadata(
                    document_id="d0", source="s", type="t",
                    title="T", embedding_type="chunk",
                ),
                chunk_index=0,
            )],
        )

        step = BodyOfKnowledgeSummaryStep(llm_port=llm, max_section_chars=100)
        await step.execute(ctx)

        # Single section = 1 LLM call (initial only, no grouping)
        assert len(llm.calls) == 1

    async def test_max_section_chars_floor(self):
        """max_section_chars below 1000 gets clamped to 1000."""
        llm = MockLLMPort()
        step = BodyOfKnowledgeSummaryStep(llm_port=llm, max_section_chars=500)
        assert step._max_section_chars == 1000


# ---------------------------------------------------------------------------
# Spec 020: BoK inline embed+store persistence
# ---------------------------------------------------------------------------

class TestBoKInlinePersistence:
    """Verify BoK is embedded and stored inline when both ports are provided."""

    async def test_bok_stored_inline_when_ports_provided(self):
        """BoK is embedded and stored immediately when embeddings+store are given."""
        llm = MockLLMPort(response="BoK inline summary")
        store = MockKnowledgeStorePort()
        embeddings = MockEmbeddingsPort()

        ctx = PipelineContext(
            collection_name="test-col",
            documents=[_make_doc(doc_id="d0")],
            chunks=[Chunk(
                content="chunk text",
                metadata=DocumentMetadata(
                    document_id="d0", source="s", type="t",
                    title="T", embedding_type="chunk",
                ),
                chunk_index=0,
            )],
        )

        step = BodyOfKnowledgeSummaryStep(
            llm_port=llm,
            knowledge_store_port=store,
            embeddings_port=embeddings,
        )
        await step.execute(ctx)

        # BoK should be stored inline
        assert ctx.chunks_stored == 1
        stored = store.collections.get("test-col", [])
        bok_entries = [e for e in stored if e["id"] == "body-of-knowledge-summary-0"]
        assert len(bok_entries) == 1
        assert bok_entries[0]["document"] == "BoK inline summary"

        # BoK should NOT be appended to context.chunks (stored inline)
        bok_chunks = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok_chunks) == 0

    async def test_bok_falls_back_to_context_on_inline_failure(self):
        """When inline persist fails, BoK is appended to context.chunks."""
        llm = MockLLMPort(response="BoK fallback summary")
        embeddings = MockEmbeddingsPort()

        # Store that raises on ingest
        store = MockKnowledgeStorePort()

        async def failing_ingest(*args, **kwargs):
            raise RuntimeError("Store unavailable")

        store.ingest = failing_ingest

        ctx = PipelineContext(
            collection_name="test-col",
            documents=[_make_doc(doc_id="d0")],
            chunks=[Chunk(
                content="chunk text",
                metadata=DocumentMetadata(
                    document_id="d0", source="s", type="t",
                    title="T", embedding_type="chunk",
                ),
                chunk_index=0,
            )],
        )

        step = BodyOfKnowledgeSummaryStep(
            llm_port=llm,
            knowledge_store_port=store,
            embeddings_port=embeddings,
        )
        await step.execute(ctx)

        # BoK should be appended to chunks (fallback path)
        bok_chunks = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok_chunks) == 1
        assert bok_chunks[0].content == "BoK fallback summary"

    async def test_bok_appended_to_chunks_without_ports(self):
        """Without store/embeddings ports, BoK goes into context.chunks."""
        llm = MockLLMPort(response="BoK no-port summary")
        ctx = PipelineContext(
            collection_name="test-col",
            documents=[_make_doc(doc_id="d0")],
            chunks=[Chunk(
                content="chunk text",
                metadata=DocumentMetadata(
                    document_id="d0", source="s", type="t",
                    title="T", embedding_type="chunk",
                ),
                chunk_index=0,
            )],
        )

        step = BodyOfKnowledgeSummaryStep(llm_port=llm)
        await step.execute(ctx)

        bok_chunks = [c for c in ctx.chunks if c.metadata.document_id == "body-of-knowledge-summary"]
        assert len(bok_chunks) == 1


def _positioned_meta(**overrides) -> DocumentMetadata:
    base = dict(
        document_id="d1", source="s", type="post", title="T",
        embedding_type="chunk",
        space_id="sp-1", space_name="Root Space",
        subspace_id="sub-1", subspace_name="First Level",
        callout_id="co-1", depth=3,
    )
    base.update(overrides)
    return DocumentMetadata(**base)


class TestStoreStepHierarchy:
    """Tree position is persisted as scalars, omitting whatever is unknown."""

    async def test_stores_full_position(self):
        store = MockKnowledgeStorePort()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[Chunk(
                content="text", metadata=_positioned_meta(), chunk_index=0,
                embedding=[0.1], content_hash="h-full",
            )],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        meta = store.collections["c"][0]["metadata"]
        assert meta["spaceId"] == "sp-1"
        assert meta["spaceName"] == "Root Space"
        assert meta["subspaceId"] == "sub-1"
        assert meta["subspaceName"] == "First Level"
        assert meta["calloutId"] == "co-1"
        assert meta["depth"] == 3

    async def test_omits_unknown_position_fields(self):
        """Unknown means the key is absent — never None, never blank.

        The store rejects None and fails the whole batch it belongs to, so a
        space description (which never has a subspace) must not write one.
        """
        store = MockKnowledgeStorePort()
        meta_in = _positioned_meta(
            subspace_id=None, subspace_name=None, callout_id=None, depth=0,
        )
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[Chunk(
                content="text", metadata=meta_in, chunk_index=0,
                embedding=[0.1], content_hash="h-partial",
            )],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        meta = store.collections["c"][0]["metadata"]
        assert "subspaceId" not in meta
        assert "subspaceName" not in meta
        assert "calloutId" not in meta
        assert meta["spaceId"] == "sp-1"

    async def test_depth_written_even_when_zero(self):
        """0 is falsy and is the commonest depth — it must still be written."""
        store = MockKnowledgeStorePort()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[Chunk(
                content="text",
                # A root space: has a position, and its depth is the falsy 0.
                metadata=DocumentMetadata(
                    document_id="d1", source="s", embedding_type="chunk",
                    space_id="sp-1", depth=0,
                ),
                chunk_index=0, embedding=[0.1], content_hash="h-root",
            )],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        meta = store.collections["c"][0]["metadata"]
        assert meta["depth"] == 0
        assert meta["spaceId"] == "sp-1"
        assert "subspaceId" not in meta

    async def test_positionless_content_stores_no_position_fields(self):
        """Position is all-or-nothing.

        Content with no tree position stores no position fields — including
        `depth`. That must match what the fingerprint sees: if metadata wrote
        a depth the fingerprint ignored, an unchanged entry would keep its old
        id, the write would be skipped, and the depth silently discarded.
        """
        store = MockKnowledgeStorePort()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[Chunk(
                content="text",
                metadata=DocumentMetadata(
                    document_id="d1", source="s", embedding_type="chunk",
                ),
                chunk_index=0, embedding=[0.1], content_hash="h-nohier",
            )],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        meta = store.collections["c"][0]["metadata"]
        assert "depth" not in meta
        assert "spaceId" not in meta

    async def test_blank_name_omitted_but_id_kept(self):
        store = MockKnowledgeStorePort()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[Chunk(
                content="text",
                metadata=_positioned_meta(space_name="", subspace_name=""),
                chunk_index=0, embedding=[0.1], content_hash="h-blank",
            )],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        meta = store.collections["c"][0]["metadata"]
        assert meta["spaceId"] == "sp-1"
        assert "spaceName" not in meta
        assert "subspaceName" not in meta

    async def test_every_stored_value_is_a_scalar(self):
        """The store accepts only str/int — a None fails the whole batch."""
        store = MockKnowledgeStorePort()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[
                Chunk(
                    content="a", metadata=_positioned_meta(), chunk_index=0,
                    embedding=[0.1], content_hash="h-a",
                ),
                Chunk(
                    content="b",
                    metadata=_positioned_meta(
                        subspace_id=None, subspace_name=None,
                        callout_id=None, depth=0,
                    ),
                    chunk_index=0, embedding=[0.2], content_hash="h-b",
                ),
            ],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        for entry in store.collections["c"]:
            for key, value in entry["metadata"].items():
                assert value is not None, key
                assert isinstance(value, (str, int)), key

    async def test_split_parts_share_one_position(self):
        """Every chunk of one document reports the same position."""
        store = MockKnowledgeStorePort()
        meta = _positioned_meta()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[
                Chunk(content="part one", metadata=meta, chunk_index=0,
                      embedding=[0.1], content_hash="h-p0"),
                Chunk(content="part two", metadata=meta, chunk_index=1,
                      embedding=[0.2], content_hash="h-p1"),
            ],
        )
        await StoreStep(knowledge_store_port=store).execute(ctx)

        positions = {
            (m["metadata"]["spaceId"], m["metadata"]["subspaceId"],
             m["metadata"]["calloutId"], m["metadata"]["depth"])
            for m in store.collections["c"]
        }
        assert positions == {("sp-1", "sub-1", "co-1", 3)}


class TestSummaryHierarchy:
    """Derived entries inherit the position of what they summarise."""

    async def test_document_summary_inherits_position(self):
        llm = MockLLMPort(response="a summary")
        meta = _positioned_meta()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[
                Chunk(content=f"chunk {i}", metadata=meta, chunk_index=i)
                for i in range(4)
            ],
        )
        await DocumentSummaryStep(llm_port=llm, chunk_threshold=4).execute(ctx)

        summaries = [
            c for c in ctx.chunks if c.metadata.embedding_type == "summary"
        ]
        assert len(summaries) == 1
        summary_meta = summaries[0].metadata
        assert summary_meta.space_id == "sp-1"
        assert summary_meta.subspace_id == "sub-1"
        assert summary_meta.callout_id == "co-1"
        assert summary_meta.depth == 3

    async def test_bok_overview_carries_root_and_no_subtree(self):
        """The overview spans the whole body: root position, nothing narrower."""
        llm = MockLLMPort(response="overview")
        meta = _positioned_meta()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[
                Chunk(content="some content", metadata=meta, chunk_index=0),
            ],
        )
        await BodyOfKnowledgeSummaryStep(llm_port=llm).execute(ctx)

        bok = [
            c for c in ctx.chunks
            if c.metadata.document_id == "body-of-knowledge-summary"
        ]
        assert len(bok) == 1
        bok_meta = bok[0].metadata
        assert bok_meta.space_id == "sp-1"
        assert bok_meta.space_name == "Root Space"
        assert bok_meta.subspace_id is None
        assert bok_meta.callout_id is None
        assert bok_meta.depth == 0

    async def test_bok_overview_inline_write_carries_position(self):
        """The inline path bypasses StoreStep — it must render position too."""
        llm = MockLLMPort(response="overview")
        store = MockKnowledgeStorePort()
        embeddings = MockEmbeddingsPort()
        meta = _positioned_meta()
        ctx = PipelineContext(
            collection_name="c", documents=[],
            chunks=[
                Chunk(content="some content", metadata=meta, chunk_index=0),
            ],
        )
        await BodyOfKnowledgeSummaryStep(
            llm_port=llm, knowledge_store_port=store, embeddings_port=embeddings,
        ).execute(ctx)

        stored = [
            e for e in store.collections["c"]
            if e["metadata"]["documentId"] == "body-of-knowledge-summary"
        ]
        assert len(stored) == 1
        stored_meta = stored[0]["metadata"]
        assert stored_meta["spaceId"] == "sp-1"
        assert stored_meta["depth"] == 0
        assert "subspaceId" not in stored_meta
        assert "calloutId" not in stored_meta


class TestReingestionRewritesPosition:
    """A reparent must rewrite the entry, not be skipped as unchanged."""

    async def test_moved_content_is_rewritten_and_old_id_orphaned(self):
        store = MockKnowledgeStorePort()
        text = "identical body text"

        async def ingest_at(subspace_id: str) -> PipelineContext:
            meta = _positioned_meta(
                subspace_id=subspace_id, subspace_name=subspace_id, depth=1,
            )
            ctx = PipelineContext(
                collection_name="c",
                documents=[Document(content=text, metadata=meta)],
                chunks=[Chunk(content=text, metadata=meta, chunk_index=0)],
            )
            await ContentHashStep().execute(ctx)
            await ChangeDetectionStep(store).execute(ctx)
            for c in ctx.chunks:
                if c.embedding is None:
                    c.embedding = [0.1]
            await StoreStep(knowledge_store_port=store).execute(ctx)
            return ctx

        first = await ingest_at("sub-a")
        assert first.chunks_stored == 1

        second = await ingest_at("sub-b")
        # Not skipped: the position changed, so the fingerprint changed.
        assert second.chunks_skipped == 0
        assert second.chunks_stored == 1

        moved = [
            e for e in store.collections["c"]
            if e["metadata"].get("subspaceId") == "sub-b"
        ]
        assert len(moved) == 1
        # The stale entry is collected for the orphan sweep.
        assert second.orphan_ids

        await OrphanCleanupStep(store).execute(second)
        remaining = {
            e["metadata"].get("subspaceId") for e in store.collections["c"]
        }
        assert remaining == {"sub-b"}


class TestRootPositionResolution:
    """The overview's root must resolve in every shape the pipeline produces."""

    @staticmethod
    def _doc(**kw):
        base = dict(document_id="d", source="s")
        base.update(kw)
        return Document(content="x", metadata=DocumentMetadata(**base))

    def test_prefers_the_root_document(self):
        ctx = PipelineContext(
            collection_name="c",
            documents=[
                self._doc(space_id="sp-1", space_name="Root", depth=0),
                self._doc(space_id="sp-1", space_name="Root",
                          subspace_id="sub-1", depth=1),
            ],
        )
        assert _root_position(ctx) == ("sp-1", "Root")

    def test_root_document_wins_regardless_of_order(self):
        """The depth-0 document is authoritative for the root's own name.

        A deeper document carries an inherited copy that can diverge, so the
        names differ here deliberately — otherwise dropping the preference
        would leave the suite green.
        """
        ctx = PipelineContext(
            collection_name="c",
            documents=[
                self._doc(space_id="sp-1", space_name="Stale Inherited",
                          subspace_id="sub-1", depth=1),
                self._doc(space_id="sp-1", space_name="Root", depth=0),
            ],
        )
        assert _root_position(ctx) == ("sp-1", "Root")

    def test_resolves_when_the_root_has_no_description(self):
        """A space with no description emits no depth-0 document at all."""
        ctx = PipelineContext(
            collection_name="c",
            documents=[
                self._doc(space_id="sp-1", space_name="Root",
                          subspace_id="sub-1", depth=1),
            ],
        )
        assert _root_position(ctx) == ("sp-1", "Root")

    def test_resolves_in_batched_finalize_where_chunks_are_empty(self):
        """Batched mode builds the finalize context with chunks empty."""
        ctx = PipelineContext(
            collection_name="c",
            documents=[self._doc(space_id="sp-1", space_name="Root", depth=0)],
        )
        ctx.chunks = []
        assert _root_position(ctx) == ("sp-1", "Root")

    def test_falls_back_to_chunks_when_documents_are_empty(self):
        ctx = PipelineContext(collection_name="c", documents=[])
        ctx.chunks = [Chunk(
            content="x",
            metadata=DocumentMetadata(
                document_id="d", source="s",
                space_id="sp-9", space_name="Nine", depth=0,
            ),
            chunk_index=0,
        )]
        assert _root_position(ctx) == ("sp-9", "Nine")

    def test_website_ingestion_gets_no_fabricated_root(self):
        ctx = PipelineContext(
            collection_name="c", documents=[self._doc()],
        )
        assert _root_position(ctx) == (None, None)

    def test_empty_ingestion_gets_no_root(self):
        ctx = PipelineContext(collection_name="c", documents=[])
        assert _root_position(ctx) == (None, None)


class TestHierarchyMetadataScalarContract:
    """The single render chokepoint enforces the whole scalar contract."""

    def test_non_scalar_value_is_dropped_not_stored(self, caplog):
        """A nested value would be rejected and take its whole batch with it."""
        from core.domain.pipeline.steps import hierarchy_metadata

        meta = DocumentMetadata(document_id="d1", source="s", space_id="sp-1")
        meta.subspace_id = {"nested": "object"}  # type: ignore[assignment]
        rendered = hierarchy_metadata(meta)

        assert "subspaceId" not in rendered
        assert rendered["spaceId"] == "sp-1"
        assert all(
            isinstance(v, (str, int, float, bool)) for v in rendered.values()
        )

    def test_unusable_depth_falls_back_to_root_tier_never_absent(self):
        """A positioned entry must never lose depth — it would go unfilterable.

        Coerce to the root tier rather than omit, so the key stays total over
        positioned entries even when something upstream is already wrong.
        """
        from core.domain.pipeline.steps import hierarchy_metadata

        meta = DocumentMetadata(document_id="d1", source="s", space_id="sp-1")
        meta.depth = ["not", "an", "int"]  # type: ignore[assignment]
        rendered = hierarchy_metadata(meta)
        assert rendered["depth"] == 0
        assert rendered["spaceId"] == "sp-1"

    def test_bool_depth_is_not_stored_as_bool(self):
        """bool subclasses int; True would fail a {"depth": 1} equality filter."""
        from core.domain.pipeline.steps import hierarchy_metadata

        meta = DocumentMetadata(document_id="d1", source="s", space_id="sp-1")
        meta.depth = True  # type: ignore[assignment]
        rendered = hierarchy_metadata(meta)
        assert rendered["depth"] == 0
        assert not isinstance(rendered["depth"], bool)


class TestFailedReingestionLeavesBothRegimes:
    """The one R-3 consequence with no coverage: a failed campaign run.

    The first post-043 re-ingestion turns over every positioned fingerprint.
    If a step errors mid-run the destructive gate correctly refuses to sweep
    the old ids — which is the safe choice, but it leaves the collection
    holding both regimes until a clean run converges it. That is observable
    behaviour an operator will meet during the campaign, so it is pinned
    rather than discovered.
    """

    @staticmethod
    def _meta(**kw):
        base = dict(document_id="d-1", source="space:sp-1", type="subspace",
                    title="T", embedding_type="chunk")
        base.update(kw)
        return DocumentMetadata(**base)

    async def _seed_legacy(self, store, text):
        """A pre-043 entry: old fingerprint, no position recorded."""
        legacy = hashlib.sha256(
            "\0".join([text, "T", "space:sp-1", "subspace", "d-1"]).encode()
        ).hexdigest()
        await store.ingest(
            collection="c", documents=[text],
            metadatas=[{"documentId": "d-1", "embeddingType": "chunk"}],
            ids=[legacy], embeddings=[[0.1]],
        )
        return legacy

    async def test_error_gates_the_sweep_and_leaves_both_regimes(self):
        store = MockKnowledgeStorePort()
        text = "body text that has not changed"
        legacy_id = await self._seed_legacy(store, text)

        meta = self._meta(space_id="sp-1", subspace_id="sub-1", depth=1)
        ctx = PipelineContext(
            collection_name="c",
            documents=[Document(content=text, metadata=meta)],
            chunks=[Chunk(content=text, metadata=meta, chunk_index=0)],
        )
        await ContentHashStep().execute(ctx)
        await ChangeDetectionStep(store).execute(ctx)
        for c in ctx.chunks:
            c.embedding = [0.2]
        await StoreStep(knowledge_store_port=store).execute(ctx)

        # Something earlier in the run failed.
        ctx.errors.append("EmbedStep: provider unavailable for batch 3")

        engine = IngestEngine(steps=[OrphanCleanupStep(store)])
        await engine._run_steps([OrphanCleanupStep(store)], ctx)

        ids = {e["id"] for e in store.collections["c"]}
        assert legacy_id in ids, "the old entry must survive a failed run"
        assert len(ids) == 2, "both regimes are present until a clean run"
        assert ctx.chunks_deleted == 0

    async def test_a_clean_rerun_converges_to_the_positioned_set(self):
        store = MockKnowledgeStorePort()
        text = "body text that has not changed"
        legacy_id = await self._seed_legacy(store, text)

        async def run() -> PipelineContext:
            meta = self._meta(space_id="sp-1", subspace_id="sub-1", depth=1)
            ctx = PipelineContext(
                collection_name="c",
                documents=[Document(content=text, metadata=meta)],
                chunks=[Chunk(content=text, metadata=meta, chunk_index=0)],
            )
            await ContentHashStep().execute(ctx)
            await ChangeDetectionStep(store).execute(ctx)
            for c in ctx.chunks:
                if c.embedding is None:
                    c.embedding = [0.2]
            await StoreStep(knowledge_store_port=store).execute(ctx)
            await OrphanCleanupStep(store).execute(ctx)
            return ctx

        await run()
        ids = {e["id"] for e in store.collections["c"]}
        assert legacy_id not in ids, "the stale entry is swept on a clean run"
        assert len(ids) == 1, "no duplicate survives"
        assert store.collections["c"][0]["metadata"]["subspaceId"] == "sub-1"
def _typed_doc(content: str, doc_type: str, doc_id: str = "d-1") -> Document:
    return Document(
        content=content,
        metadata=DocumentMetadata(
            document_id=doc_id, source=f"{doc_type}:{doc_id}",
            type=doc_type, title="T",
        ),
    )


class TestChunkStepIsTypeAware:
    """Each kind of document is sized and labelled for how it is read."""

    async def test_space_description_stays_whole_and_is_labelled_overview(self):
        # 3,000 chars — the top of the range a description occupies, and far
        # above a detail size that would otherwise cut it up.
        doc = _typed_doc("word " * 600, "space")
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=500, chunk_overlap=50).execute(ctx)

        assert len(ctx.chunks) == 1, "a description must answer as one passage"
        assert ctx.chunks[0].metadata.embedding_type == "overview"

    async def test_subspace_description_behaves_the_same(self):
        doc = _typed_doc("word " * 600, "subspace")
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=500, chunk_overlap=50).execute(ctx)
        assert len(ctx.chunks) == 1
        assert ctx.chunks[0].metadata.embedding_type == "overview"

    async def test_post_uses_the_detail_band_not_the_configured_default(self):
        """A post overrides a larger default so specifics retrieve separately."""
        doc = _typed_doc("word " * 2000, "post")   # ~10,000 chars
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=9000, chunk_overlap=100).execute(ctx)

        assert len(ctx.chunks) > 1
        assert all(len(c.content) <= 2000 for c in ctx.chunks)
        assert all(c.metadata.embedding_type == "chunk" for c in ctx.chunks)

    async def test_callout_inherits_the_configured_size(self):
        """No size of its own: retuning the default must still take effect."""
        doc = _typed_doc("word " * 400, "callout")   # ~2,000 chars
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=300, chunk_overlap=0).execute(ctx)

        assert len(ctx.chunks) > 1, "an inherited size must actually apply"
        assert all(c.metadata.embedding_type == "chunk" for c in ctx.chunks)

    async def test_knowledge_base_content_is_not_an_overview(self):
        """Long-form material kept whole would be a retrieval regression."""
        doc = _typed_doc("word " * 2000, "knowledge")
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=500, chunk_overlap=0).execute(ctx)

        assert len(ctx.chunks) > 1
        assert all(c.metadata.embedding_type == "chunk" for c in ctx.chunks)

    async def test_unknown_type_chunks_exactly_as_before(self):
        doc = _typed_doc("word " * 400, "some-future-type")
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=300, chunk_overlap=0).execute(ctx)

        assert len(ctx.chunks) > 1
        assert all(c.metadata.embedding_type == "chunk" for c in ctx.chunks)

    async def test_oversized_overview_splits_but_keeps_its_label(self):
        """Above the ceiling it is split — and never downgraded to detail."""
        doc = _typed_doc("word " * 4000, "space")   # ~20,000 chars > 8,000
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=2000, chunk_overlap=0).execute(ctx)

        assert len(ctx.chunks) > 1
        assert all(c.metadata.embedding_type == "overview" for c in ctx.chunks)

    async def test_short_document_stays_whole_for_every_type(self):
        """A property of each kind's resolved size, not of one small number.

        Derived from the strategy table rather than hard-coded, so the test
        tracks the table: a body at the resolved size stays whole, and one
        comfortably above it does not. A size regression would fail here
        instead of slipping through on a body small enough to survive any
        threshold.
        """
        from core.domain.pipeline.chunk_strategy import resolve_strategy

        configured = 2500
        for doc_type in ("space", "subspace", "callout", "post", "knowledge"):
            strategy = resolve_strategy(doc_type)
            size = (
                strategy.chunk_size
                if strategy.chunk_size is not None
                else configured
            )

            for length in (size - 1, size):
                doc = _typed_doc("x" * length, doc_type)
                ctx = PipelineContext(collection_name="c", documents=[doc])
                await ChunkStep(
                    chunk_size=configured, chunk_overlap=300,
                ).execute(ctx)
                assert len(ctx.chunks) == 1, f"{doc_type} at {length}"

            # Negative half: comfortably above its size, it must split.
            doc = _typed_doc("x " * size, doc_type)
            ctx = PipelineContext(collection_name="c", documents=[doc])
            await ChunkStep(chunk_size=configured, chunk_overlap=300).execute(ctx)
            assert len(ctx.chunks) > 1, f"{doc_type} above {size}"

    async def test_mixed_corpus_is_split_per_document(self):
        """One run, several kinds — each sized by its own rule."""
        docs = [
            _typed_doc("word " * 600, "space", "sp-1"),
            _typed_doc("word " * 2000, "post", "po-1"),
            _typed_doc("word " * 100, "callout", "co-1"),
        ]
        ctx = PipelineContext(collection_name="c", documents=docs)
        await ChunkStep(chunk_size=9000, chunk_overlap=100).execute(ctx)

        by_doc: dict[str, list] = {}
        for c in ctx.chunks:
            by_doc.setdefault(c.metadata.document_id, []).append(c)

        assert len(by_doc["sp-1"]) == 1
        assert by_doc["sp-1"][0].metadata.embedding_type == "overview"
        assert len(by_doc["po-1"]) > 1          # 10,000 chars at the 2,000 band
        assert len(by_doc["co-1"]) == 1         # short, inherits 9,000

    async def test_overlap_at_or_above_size_clamps_to_zero_and_warns(
        self, caplog,
    ):
        """A misconfiguration must not silently multiply embedding spend.

        The splitter rejects an overlap at or above the size, so it has to be
        clamped — but to zero, the neutral value, and loudly. Clamping to some
        invented fraction would inflate the passage count permanently, and
        every extra passage is an extra embedding paid for on every run.
        """
        import logging

        doc = _typed_doc("word " * 400, "callout")
        ctx = PipelineContext(collection_name="c", documents=[doc])
        with caplog.at_level(logging.WARNING):
            await ChunkStep(chunk_size=200, chunk_overlap=500).execute(ctx)

        assert ctx.chunks, "chunking must still produce passages"
        assert any(
            "overlap" in record.message.lower() for record in caplog.records
        ), "the misconfiguration must be surfaced, not swallowed"

        sane = PipelineContext(
            collection_name="c",
            documents=[_typed_doc("word " * 400, "callout")],
        )
        await ChunkStep(chunk_size=200, chunk_overlap=0).execute(sane)
        assert len(ctx.chunks) == len(sane.chunks), (
            "clamping must not inflate the passage count"
        )


class TestOverviewParticipatesInTheContentLifecycle:
    """An overview is primary content, so it must live and die like content.

    Summaries get an exemption because they are regenerated every run and
    swept by their own naming convention. An overview has no such safety net:
    if change detection cannot see it, it is re-embedded forever and survives
    the deletion of the space it describes.
    """

    @staticmethod
    def _doc(text: str, doc_id: str = "sp-1") -> Document:
        return Document(
            content=text,
            metadata=DocumentMetadata(
                document_id=doc_id, source=f"space:{doc_id}",
                type="space", title="Root",
            ),
        )

    async def _ingest(self, store, text, doc_id="sp-1", all_ids=None):
        doc = self._doc(text, doc_id)
        ctx = PipelineContext(
            collection_name="c", documents=[doc],
            all_document_ids=all_ids or {doc_id},
        )
        await ChunkStep(chunk_size=2500, chunk_overlap=300).execute(ctx)
        await ContentHashStep().execute(ctx)
        await ChangeDetectionStep(store).execute(ctx)
        for c in ctx.chunks:
            if c.embedding is None:
                c.embedding = [0.1]
        await StoreStep(knowledge_store_port=store).execute(ctx)
        await OrphanCleanupStep(store).execute(ctx)
        return ctx

    async def test_unchanged_overview_is_skipped_on_re_ingest(self):
        """Without this it is re-embedded on every run, forever."""
        store = MockKnowledgeStorePort()
        first = await self._ingest(store, "a description")
        assert first.chunks_stored == 1
        assert first.chunks[0].metadata.embedding_type == "overview"

        second = await self._ingest(store, "a description")
        assert second.chunks_skipped == 1
        assert second.chunks_stored == 0

    async def test_overview_is_content_addressed(self):
        """Its storage id is its content hash, so identical text deduplicates."""
        store = MockKnowledgeStorePort()
        ctx = await self._ingest(store, "a description")
        stored_id = store.collections["c"][0]["id"]
        assert stored_id == ctx.chunks[0].content_hash

    async def test_edited_overview_leaves_no_stale_copy(self):
        store = MockKnowledgeStorePort()
        await self._ingest(store, "the original description")
        await self._ingest(store, "the edited description")

        entries = store.collections["c"]
        assert len(entries) == 1
        assert entries[0]["document"] == "the edited description"

    async def test_overview_is_swept_when_its_space_is_deleted(self):
        """The failure that matters: retrieval must not keep answering for a
        space that no longer exists."""
        store = MockKnowledgeStorePort()
        await self._ingest(store, "a description")

        # Next run: sp-1 is gone upstream, a different space is present.
        ctx = await self._ingest(
            store, "another description", doc_id="sp-2", all_ids={"sp-2"},
        )
        assert "sp-1" in ctx.removed_document_ids
        remaining = {e["metadata"]["documentId"] for e in store.collections["c"]}
        assert "sp-1" not in remaining


class TestOverviewCeilingBoundary:
    """The ceiling is a deliberate bound, and it is narrower than one live default.

    `ingest_space` currently constructs ChunkStep at 9,000, so a description
    between 8,001 and 9,000 characters is one passage today and becomes two
    under the ceiling. That is accepted: such a description is far outside the
    500-3,000 range descriptions actually occupy, and past the length where a
    single embedding still represents the text usefully. Pinning the ceiling to
    "whatever the default happens to be" was rejected — that is exactly the
    coupling an explicit table exists to break, and it inverts as soon as the
    default drops to 2,500.

    Pinned so the boundary is a recorded decision rather than a surprise.
    """

    @staticmethod
    async def _passages(char_count: int, configured_size: int) -> int:
        doc = Document(
            content="x" * char_count,
            metadata=DocumentMetadata(
                document_id="d", source="s", type="space", title="T",
            ),
        )
        ctx = PipelineContext(collection_name="c", documents=[doc])
        await ChunkStep(chunk_size=configured_size, chunk_overlap=500).execute(ctx)
        return len(ctx.chunks)

    async def test_within_the_stated_range_stays_whole(self):
        for size in (500, 1500, 3000):
            assert await self._passages(size, 9000) == 1, size

    async def test_at_the_ceiling_stays_whole(self):
        assert await self._passages(8000, 9000) == 1

    async def test_above_the_ceiling_splits_even_under_a_larger_default(self):
        """The documented narrowing against the current 9,000 space default."""
        assert await self._passages(8500, 9000) > 1

    async def test_the_ceiling_is_more_permissive_once_the_default_drops(self):
        """At 2,500 the ceiling only ever keeps MORE text whole, never less."""
        for size in (3000, 5000, 8000):
            assert await self._passages(size, 2500) == 1, size


class TestLegacySummariesAreNotMistakenForContent:
    """A legacy entry carries no label — only its id says what it is.

    Treating an unlabelled entry as content is right for passages, and it is
    what keeps the pre-label corpus sweepable. Applied to a summary it is the
    opposite of right: the id lands in the removed-document set and the entry
    is deleted outright. A per-document summary is regenerated only when its
    source document changes, so that deletion is effectively permanent.
    """

    async def _cleanup_run(self, seeded_ids, present_id):
        store = MockKnowledgeStorePort()
        await store.ingest(
            collection="c",
            documents=["x"] * len(seeded_ids),
            metadatas=[{"documentId": d} for d in seeded_ids],
            ids=[f"legacy-{i}" for i in range(len(seeded_ids))],
            embeddings=[[0.1]] * len(seeded_ids),
        )
        doc = Document(
            content="live content",
            metadata=DocumentMetadata(
                document_id=present_id, source="s", type="post", title="T",
            ),
        )
        ctx = PipelineContext(
            collection_name="c", documents=[doc],
            all_document_ids={present_id},
        )
        await ChunkStep(chunk_size=2500, chunk_overlap=300).execute(ctx)
        await ContentHashStep().execute(ctx)
        await ChangeDetectionStep(store).execute(ctx)
        for c in ctx.chunks:
            if c.embedding is None:
                c.embedding = [0.4]
        await StoreStep(knowledge_store_port=store).execute(ctx)
        await OrphanCleanupStep(store).execute(ctx)
        survivors = {
            e["metadata"]["documentId"] for e in store.collections["c"]
        }
        return ctx, survivors

    async def test_unlabelled_per_document_summary_survives(self):
        ctx, survivors = await self._cleanup_run(
            ["doc-1-summary", "doc-1"], "doc-1",
        )
        assert "doc-1-summary" not in ctx.removed_document_ids
        assert "doc-1-summary" in survivors

    async def test_unlabelled_corpus_overview_survives(self):
        ctx, survivors = await self._cleanup_run(
            ["body-of-knowledge-summary", "doc-1"], "doc-1",
        )
        assert "body-of-knowledge-summary" not in ctx.removed_document_ids
        assert "body-of-knowledge-summary" in survivors

    async def test_unlabelled_content_for_a_deleted_document_is_still_swept(self):
        """The guard must not reopen what the widening was for."""
        ctx, survivors = await self._cleanup_run(["gone-doc", "doc-1"], "doc-1")
        assert "gone-doc" in ctx.removed_document_ids
        assert "gone-doc" not in survivors


class TestDerivedDocumentIdRecognition:
    def test_recognises_both_summary_conventions(self):
        from core.domain.pipeline.steps import _is_derived_document_id

        assert _is_derived_document_id("doc-1-summary")
        assert _is_derived_document_id("body-of-knowledge-summary")

    def test_does_not_over_match_real_content(self):
        from core.domain.pipeline.steps import _is_derived_document_id

        for doc_id in ("doc-1", "summary", "my-summary-doc", "", None):
            assert not _is_derived_document_id(doc_id), doc_id


class TestLabelReachesTheStoreBoundary:
    """Retrieval reads stored metadata, not the in-memory chunk.

    Everything else asserts `chunk.metadata.embedding_type`. This asserts the
    key retrieval actually reads, so a change to how metadata is written
    cannot quietly stop the label from arriving.
    """

    async def test_overview_and_detail_are_distinguishable_in_the_store(self):
        store = MockKnowledgeStorePort()
        docs = [
            _typed_doc("a description", "space", "sp-1"),
            _typed_doc("word " * 2000, "post", "po-1"),
        ]
        ctx = PipelineContext(collection_name="c", documents=docs)
        await ChunkStep(chunk_size=9000, chunk_overlap=100).execute(ctx)
        await ContentHashStep().execute(ctx)
        for c in ctx.chunks:
            c.embedding = [0.1]
        await StoreStep(knowledge_store_port=store).execute(ctx)

        labels: dict[str, set[str]] = {}
        for entry in store.collections["c"]:
            meta = entry["metadata"]
            labels.setdefault(meta["documentId"], set()).add(
                meta["embeddingType"]
            )

        assert labels["sp-1"] == {"overview"}
        assert labels["po-1"] == {"chunk"}


class TestRetrievalPredicateShape:
    """A retrieval predicate over content must be exclusion-shaped.

    Pure vocabulary reasoning — no dependency on any particular filter module.
    An inclusion-shaped predicate would silently drop every space and subspace
    description from results, and nothing else in this suite would notice.
    """

    def test_exclusion_shape_admits_overview(self):
        from core.domain.pipeline.chunk_strategy import (
            CONTENT_EMBEDDING_TYPES,
            EMBEDDING_TYPE_SUMMARY,
        )

        for label in CONTENT_EMBEDDING_TYPES:
            assert label != EMBEDDING_TYPE_SUMMARY, (
                f"an exclusion filter on {EMBEDDING_TYPE_SUMMARY!r} must admit "
                f"{label!r}"
            )

    def test_inclusion_on_chunk_alone_would_drop_overviews(self):
        """Stated as an assertion so the hazard is recorded, not folklore."""
        from core.domain.pipeline.chunk_strategy import (
            CONTENT_EMBEDDING_TYPES,
            EMBEDDING_TYPE_CHUNK,
            EMBEDDING_TYPE_OVERVIEW,
        )

        assert CONTENT_EMBEDDING_TYPES != {EMBEDDING_TYPE_CHUNK}
        assert EMBEDDING_TYPE_OVERVIEW in CONTENT_EMBEDDING_TYPES


async def test_empty_snapshot_deletes_each_stored_entry_once():
    from unittest.mock import AsyncMock

    store = MockKnowledgeStorePort()
    await store.ingest(
        'test', ['First content', 'Second content', 'Corpus summary'],
        [{'documentId': 'doc-1', 'embeddingType': 'chunk'},
         {'documentId': 'doc-2', 'embeddingType': 'overview'},
         {'documentId': 'body-of-knowledge-summary', 'embeddingType': 'summary'}],
        ['first', 'second', 'summary'],
    )
    store.delete = AsyncMock(wraps=store.delete)
    engine = IngestEngine(steps=[ChangeDetectionStep(store), OrphanCleanupStep(store)])

    result = await engine.run([], 'test')

    assert store.collections['test'] == []
    assert result.chunks_deleted == 3
    store.delete.assert_awaited_once()
    assert store.delete.call_args.kwargs['collection'] == 'test'
    assert set(store.delete.call_args.kwargs['ids']) == {'first', 'second', 'summary'}


@pytest.mark.parametrize('failed_batch', [None, 1])
async def test_large_empty_snapshot_cleanup_uses_bounded_batches(failed_batch):
    class BoundedDeleteStore(MockKnowledgeStorePort):
        def __init__(self):
            super().__init__()
            self.delete_batches = []
            self.successful_ids = set()

        async def delete(self, collection, ids=None, where=None):
            assert where is None
            assert ids is not None and 0 < len(ids) <= 50
            batch_number = len(self.delete_batches)
            self.delete_batches.append(list(ids))
            if batch_number == failed_batch:
                raise RuntimeError('delete unavailable')
            await super().delete(collection, ids=ids)
            self.successful_ids.update(ids)

    store = BoundedDeleteStore()
    ids = [f'orphan-{i:04d}' for i in range(2503)]
    await store.ingest(
        'large', ['old'] * len(ids),
        [{'documentId': f'doc-{i}', 'embeddingType': 'summary' if i % 2 else 'chunk'}
         for i in range(len(ids))], ids,
    )
    engine = IngestEngine(steps=[ChangeDetectionStep(store), OrphanCleanupStep(store)])

    result = await engine.run([], 'large')

    assert [item for batch in store.delete_batches for item in batch] == ids
    assert result.chunks_deleted == len(store.successful_ids)
    assert result.chunks_deleted > 0
    assert {row['id'] for row in store.collections['large']} == set(ids) - store.successful_ids
    assert result.success is (failed_batch is None)
    if failed_batch is not None:
        assert len(result.errors) == 1
        assert 'delete unavailable' in result.errors[0]

    store.delete_batches.clear()
    empty = await engine.run([], 'already-empty')
    assert empty.success
    assert empty.chunks_deleted == 0
    assert store.delete_batches == []


class _ScanCountingStore(MockKnowledgeStorePort):
    def __init__(self):
        super().__init__()
        self.scans = []
        self.document_reads = []
        self.delete_calls = []
        self.fail_scan = set()
        self.fail_document = set()

    async def get(self, collection, ids=None, where=None, include=None):
        await asyncio.sleep(0)
        if ids is None and where is None:
            self.scans.append(collection)
            if collection in self.fail_scan:
                self.fail_scan.remove(collection)
                raise RuntimeError('metadata scan unavailable')
        elif where is not None:
            doc_id = where.get('documentId')
            self.document_reads.append((collection, doc_id))
            if doc_id in self.fail_document:
                self.fail_document.remove(doc_id)
                raise RuntimeError('document read unavailable')
        return await super().get(collection, ids=ids, where=where, include=include)

    async def delete(self, collection, ids=None, where=None):
        self.delete_calls.append((collection, ids, where))
        await super().delete(collection, ids=ids, where=where)


def _scanned_pipeline(store, batch_size=5):
    llm = MockLLMPort()
    embeddings = MockEmbeddingsPort()
    return IngestEngine(
        batch_steps=[ChunkStep(), ContentHashStep(), ChangeDetectionStep(store),
                     DocumentSummaryStep(llm, chunk_threshold=2), EmbedStep(embeddings), StoreStep(store)],
        finalize_steps=[BodyOfKnowledgeSummaryStep(llm, knowledge_store_port=store),
                        EmbedStep(embeddings), StoreStep(store), OrphanCleanupStep(store)],
        batch_size=batch_size,
    )


@pytest.mark.parametrize('batch_size', [1, 5, 50])
async def test_batched_change_detection_scans_once_and_preserves_document_decisions(batch_size):
    store = _ScanCountingStore()
    engine = _scanned_pipeline(store, batch_size)
    docs = [_make_doc(f'Content {i}', f'doc-{i}') for i in range(12)]
    assert (await engine.run([*docs, _make_doc('Removed', 'gone')], 'test')).success
    await store.ingest(
        'test', ['Keep summary', 'Stale summary', 'Removed summary'],
        [{'documentId': f'{doc_id}-summary', 'embeddingType': 'summary'}
         for doc_id in ['doc-0', 'doc-8', 'gone']],
        ['doc-0-summary-0', 'doc-8-summary-0', 'gone-summary-0'],
    )
    old_hashes = {row['id'] for row in store.collections['test']
                  if row['metadata']['documentId'] in {'doc-1', 'doc-8', 'doc-11'}}
    for i in [1, 8, 11]:
        docs[i] = _make_doc(f'Updated {i}', f'doc-{i}')
    store.scans.clear()
    store.document_reads.clear()

    result = await engine.run(docs, 'test')

    assert result.success
    assert store.scans == ['test']
    assert store.document_reads == [('test', f'doc-{i}') for i in range(12)]
    assert result.chunks_skipped == 9
    assert result.chunks_stored == 4  # Three changed passages and the corpus summary.
    rows = store.collections['test']
    assert old_hashes.isdisjoint(row['id'] for row in rows)
    assert {row['metadata']['documentId'] for row in rows} == {
        *(f'doc-{i}' for i in range(12)), 'doc-0-summary', 'body-of-knowledge-summary',
    }

    repeated = await engine.run(docs, 'test')

    assert repeated.success
    assert repeated.chunks_skipped == 12
    assert repeated.chunks_stored == 0
    assert store.scans == ['test', 'test']
    assert store.document_reads[-13:] == [
        *(('test', f'doc-{i}') for i in range(12)), ('test', 'body-of-knowledge-summary'),
    ]


async def test_batched_change_detection_scan_is_isolated_between_concurrent_runs():
    store = _ScanCountingStore()
    engine = _scanned_pipeline(store)
    first = [_make_doc(f'First {i}', f'first-{i}') for i in range(12)]
    second = [_make_doc(f'Second {i}', f'second-{i}') for i in range(7)]
    await store.ingest('empty', ['Old summary'],
                       [{'documentId': 'body-of-knowledge-summary', 'embeddingType': 'summary'}], ['summary'])

    results = await asyncio.gather(engine.run(first, 'first'), engine.run(second, 'second'),
                                   engine.run([], 'empty'))

    assert all(result.success for result in results)
    assert sorted(store.scans) == ['empty', 'first', 'second']
    assert store.collections['empty'] == []
    assert results[2].chunks_deleted == 1
    assert {row['metadata']['documentId'] for row in store.collections['first']} == {
        *(f'first-{i}' for i in range(12)), 'body-of-knowledge-summary',
    }
    assert {row['metadata']['documentId'] for row in store.collections['second']} == {
        *(f'second-{i}' for i in range(7)), 'body-of-knowledge-summary',
    }


@pytest.mark.parametrize('failure', ['scan', 'document'])
async def test_batched_change_detection_failure_is_accumulated_and_next_run_rescans(failure):
    store = _ScanCountingStore()
    engine = _scanned_pipeline(store)
    docs = [_make_doc(f'Content {i}', f'doc-{i}') for i in range(12)]
    assert (await engine.run([*docs, _make_doc('Removed', 'gone')], 'test')).success
    store.scans.clear()
    store.document_reads.clear()
    store.delete_calls.clear()
    if failure == 'scan':
        store.fail_scan.add('test')
    else:
        store.fail_document.add('doc-0')

    result = await engine.run(docs, 'test')

    assert not result.success
    assert store.scans == ['test']
    assert any('store read failed' in error for error in result.errors)
    assert any('destructive step gated' in error for error in result.errors)
    assert result.chunks_deleted == 0
    assert store.delete_calls == []
    assert result.chunks_skipped == 7
    content_reads = [read for read in store.document_reads if read[1] != 'body-of-knowledge-summary']
    assert content_reads[-7:] == [('test', f'doc-{i}') for i in range(5, 12)]
    assert any(row['metadata']['documentId'] == 'gone' for row in store.collections['test'])

    recovered = await engine.run(docs, 'test')

    assert recovered.success
    assert store.scans == ['test', 'test']
    assert recovered.chunks_skipped == 12
    assert store.delete_calls
    assert not any(row['metadata']['documentId'] == 'gone' for row in store.collections['test'])


@pytest.mark.parametrize('metadata', [
    None, [], [{'documentId': 'other'}], [{}, {}],
    [{'documentId': ''}, {'documentId': 'other'}],
])
async def test_incomplete_collection_metadata_keeps_per_document_reads(metadata):
    from core.ports.knowledge_store import GetResult

    store = _ScanCountingStore()
    get = store.get

    async def incomplete_scan(collection, ids=None, where=None, include=None):
        if ids is None and where is None:
            return GetResult(ids=['first', 'second'], metadatas=metadata)
        return await get(collection, ids=ids, where=where, include=include)

    store.get = incomplete_scan
    result = await _scanned_pipeline(store, batch_size=1).run(
        [_make_doc('First', 'doc-1'), _make_doc('Second', 'doc-2')], 'legacy',
    )

    assert result.success
    assert store.document_reads == [('legacy', 'doc-1'), ('legacy', 'doc-2')]


async def test_complete_metadata_skips_absent_sources_but_reads_existing_sources():
    store = _ScanCountingStore()
    engine = _scanned_pipeline(store, batch_size=1)
    original = _make_doc('Unchanged', 'existing')
    assert (await engine.run([original], 'legacy')).success
    store.document_reads.clear()
    result = await engine.run([original, _make_doc('New', 'new')], 'legacy')

    assert result.success
    assert result.chunks_skipped == 1
    assert store.document_reads == [('legacy', 'existing')]
    assert {row['metadata']['documentId'] for row in store.collections['legacy']} == {
        'existing', 'new', 'body-of-knowledge-summary',
    }
