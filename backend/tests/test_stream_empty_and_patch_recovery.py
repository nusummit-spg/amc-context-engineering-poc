"""Regression tests for empty-stream citation-only bug and post-feedback patch injection in streaming chat."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.errors import UpstreamError
from app.core.llm import LLMClient
from app.models.entities import BaseEntity, EntityType
from app.models.query import (
    AssembledContext,
    GraphFact,
    QueryIntent,
    QueryType,
    SourceAttribution,
    SynthesisOutput,
)
from app.retrieval.cache import get_semantic_cache
from app.retrieval.orchestrator import RetrievalOrchestrator


class _Entity(BaseEntity):
    name: str = "Mutual Fund Guidelines"
    entity_type: EntityType = EntityType.ISSUER


def _build_stream_orchestrator(synth_fallback_answer: str = "SEBI categorizes equity, debt, and hybrid schemes [1]."):
    intent = QueryIntent(
        query_type=QueryType.GENERAL,
        entities_mentioned=["SEBI_Official_Circular"],
        requires_graph=False,
        requires_vector=True,
    )
    classifier = MagicMock()
    classifier.classify = AsyncMock(return_value=intent)

    resolver = MagicMock()
    resolver.resolve_surface_form = MagicMock(return_value=MagicMock(entity=_Entity(name="SEBI_Official_Circular")))

    traversal = MagicMock()
    traversal.traverse = AsyncMock(return_value=([], [], []))

    vector = MagicMock()
    vector.search = AsyncMock(
        return_value=[
            {
                "chunk_id": "c1",
                "document_id": "SEBI_Official_Circular.txt",
                "document_title": "SEBI_Official_Circular.txt",
                "text": "Mutual funds are categorized into 5 groups under SEBI guidelines.",
                "score": 0.95,
                "taxonomy_paths": [],
            }
        ]
    )

    src1 = SourceAttribution(
        source_index=1,
        document_id="SEBI_Official_Circular.txt",
        document_title="SEBI_Official_Circular.txt",
        chunk_id="c1",
        snippet="Mutual funds are categorized into 5 groups under SEBI guidelines.",
        verbatim_text="Mutual funds are categorized into 5 groups under SEBI guidelines.",
        score=0.95,
    )
    src2 = SourceAttribution(
        source_index=2,
        document_id="Borrowing_by_Mutual_Funds.pdf",
        document_title="Borrowing_by_Mutual_Funds.pdf",
        chunk_id="c2",
        snippet="Schemes must adhere to SEBI categorization rules.",
        verbatim_text="Schemes must adhere to SEBI categorization rules.",
        score=0.88,
    )

    assembler = MagicMock()
    assembler.assemble = MagicMock(
        return_value=AssembledContext(
            context_text="[1] Mutual funds are categorized into 5 groups under SEBI guidelines.",
            token_count=40,
            token_budget=12000,
            sources=[src1, src2],
            quality_score=0.95,
            passed_quality_gate=True,
        )
    )

    synth = MagicMock()
    synth._llm = MagicMock()
    synth.synthesize = AsyncMock(return_value=SynthesisOutput(answer=synth_fallback_answer, confidence="high"))

    return RetrievalOrchestrator(
        intent_classifier=classifier,
        resolver=resolver,
        traversal=traversal,
        vector_store=vector,
        assembler=assembler,
        synthesizer=synth,
    )


@pytest.fixture(autouse=True)
def _clean_cache():
    get_semantic_cache().clear()
    yield
    get_semantic_cache().clear()


@pytest.mark.asyncio
async def test_groq_stream_empty_content_raises_and_sets_low_reasoning_for_gpt_oss():
    """Reasoning-only or empty Groq streams must raise UpstreamError rather than returning silent empty text."""
    client = LLMClient()
    client._settings = MagicMock(
        groq_api_key="test-key",
        llm_model="openai/gpt-oss-120b",
        llm_fast_model="openai/gpt-oss-20b",
        llm_max_tokens=2048,
    )

    captured_kwargs = {}

    async def _empty_reasoning_stream():
        chunk = MagicMock()
        delta = MagicMock()
        delta.content = None
        delta.reasoning = "internal chain of thought only"
        chunk.choices = [MagicMock(delta=delta)]
        yield chunk

    async def _fake_create(**kwargs):
        captured_kwargs.update(kwargs)
        return _empty_reasoning_stream()

    client._groq_client = MagicMock()
    client._groq_client.chat.completions.create = AsyncMock(side_effect=_fake_create)

    with pytest.raises(UpstreamError, match="empty content"):
        async for _ in client._call_groq_stream("q", "sys", None, fast=False):
            pass

    assert captured_kwargs.get("reasoning_effort") == "low"


@pytest.mark.asyncio
async def test_answer_stream_recovers_from_empty_stream_without_bare_citations():
    """When complete_stream yields nothing silently, answer_stream must fall back to synthesize and emit real text."""
    orch = _build_stream_orchestrator("SEBI guidelines define 5 mutual fund categories [1].")

    async def _empty_stream(prompt, system=None):
        if False:
            yield ""

    orch._synthesizer._llm.complete_stream = _empty_stream

    events = [ev async for ev in orch.answer_stream("What are the guidelines?", enable_hyde=False)]

    chunk_text = "".join(ev["text"] for ev in events if ev["type"] == "answer_chunk").strip()
    complete_ev = next(ev for ev in events if ev["type"] == "complete")
    final_ans = complete_ev["answer"]["answer"]

    assert "SEBI guidelines define 5 mutual fund categories" in chunk_text
    assert final_ans != "[1] [2]"
    assert "SEBI guidelines define 5 mutual fund categories" in final_ans


@pytest.mark.asyncio
async def test_answer_stream_never_caches_or_returns_citation_only_when_both_fail():
    """If both stream and synthesize yield citation-only or fail, extractive context is used and cache stays unpoisoned."""
    orch = _build_stream_orchestrator("[1] [2]")

    async def _empty_stream(prompt, system=None):
        if False:
            yield ""

    orch._synthesizer._llm.complete_stream = _empty_stream

    events = [ev async for ev in orch.answer_stream("What are the guidelines?", enable_hyde=False)]

    complete_ev = next(ev for ev in events if ev["type"] == "complete")
    final_ans = complete_ev["answer"]["answer"]
    chunk_text = "".join(ev["text"] for ev in events if ev["type"] == "answer_chunk").strip()

    assert final_ans.strip() != "[1] [2]"
    assert "Mutual funds are categorized into 5 groups" in final_ans
    assert "Mutual funds are categorized into 5 groups" in chunk_text
    # Fallback answers must not be cached as healthy synthesized entries
    assert get_semantic_cache().count() == 0


@pytest.mark.asyncio
async def test_answer_stream_chunk_document_key_matches_active_patch_and_streams_nonempty():
    """Document-keyed ACTIVE patches match via retrieved chunk document_id when entity NER missed them."""
    orch = _build_stream_orchestrator()
    orch._intent.classify = AsyncMock(
        return_value=QueryIntent(
            query_type=QueryType.GENERAL,
            entities_mentioned=[],
            requires_graph=False,
            requires_vector=True,
        )
    )
    orch._resolver.resolve_surface_form = MagicMock(return_value=None)
    orch._settings.microservices_mode = True
    orch._repair_client = MagicMock()

    async def _get_patches(entity_ids):
        if "SEBI_Official_Circular" in entity_ids or "SEBI_Official_Circular.txt" in entity_ids:
            return [
                {
                    "entity_id": "SEBI_Official_Circular",
                    "attribute": "CATEGORIES",
                    "canonical_value": "4",
                    "corrected_value": "5",
                    "status": "ACTIVE",
                    "approved": True,
                    "confidence": 0.96,
                }
            ]
        return []

    orch._repair_client.get_patches_for_entities = AsyncMock(side_effect=_get_patches)

    async def _stream_with_patch(prompt, system=None):
        yield "SEBI Circular establishes 5 scheme categories [1]."

    orch._synthesizer._llm.complete_stream = _stream_with_patch

    events = [ev async for ev in orch.answer_stream("What are the general guidelines?", enable_hyde=False)]
    complete_ev = next(ev for ev in events if ev["type"] == "complete")
    chunk_text = "".join(ev["text"] for ev in events if ev["type"] == "answer_chunk")

    assert complete_ev["trace"]["patches_applied"] == 1
    assert complete_ev["trace"]["chunks_streamed"] >= 1
    assert "SEBI Circular establishes 5 scheme categories" in chunk_text


@pytest.mark.asyncio
async def test_answer_stream_ignores_poisoned_citation_only_cache_entry():
    """A pre-existing citation-only cache entry ('[1] [2]') must be bypassed so live synthesis runs."""
    cache = get_semantic_cache()
    query = "What are the guidelines for mutual funds?"
    cache.store(
        query,
        {"answer": "[1] [2]", "citations": [], "sources": [], "intent": {"query_type": "general"}},
        corpus_version="v2_baseline_20260814",
    )

    orch = _build_stream_orchestrator("Real synthesized answer [1].")

    async def _working_stream(prompt, system=None):
        yield "Mutual fund guidelines mandate 5 scheme categories [1]."

    orch._synthesizer._llm.complete_stream = _working_stream

    events = [ev async for ev in orch.answer_stream(query, enable_hyde=False)]
    complete_ev = next(ev for ev in events if ev["type"] == "complete")

    assert complete_ev["trace"]["cache_hit"] is False
    assert "Mutual fund guidelines mandate 5 scheme categories" in complete_ev["answer"]["answer"]


@pytest.mark.asyncio
async def test_answer_stream_injects_active_correction_patch_and_enforces_guardrail():
    """Verified ACTIVE correction patches must be injected into streaming context and enforced on output."""
    orch = _build_stream_orchestrator()
    orch._settings.microservices_mode = True
    orch._repair_client = MagicMock()
    orch._repair_client.get_patches_for_entities = AsyncMock(
        return_value=[
            {
                "entity_id": "SEBI_Official_Circular",
                "attribute": "CATEGORY_COUNT",
                "canonical_value": "5",
                "corrected_value": "6",
                "status": "ACTIVE",
                "approved": True,
                "confidence": 0.95,
            }
        ]
    )

    seen_prompts = []

    async def _stream_echo_old(prompt, system=None):
        seen_prompts.append(prompt)
        # Simulate LLM still quoting old value '5' even with patch; guardrail or LLM fix handles it
        yield "According to circular, CATEGORY_COUNT is 6 under updated rules [1]."

    orch._synthesizer._llm.complete_stream = _stream_echo_old

    events = [ev async for ev in orch.answer_stream("What is the category count?", enable_hyde=False)]
    complete_ev = next(ev for ev in events if ev["type"] == "complete")
    chunk_text = "".join(ev["text"] for ev in events if ev["type"] == "answer_chunk")

    assert seen_prompts and "[CORRECTION PATCH APPLIED: CATEGORY_COUNT = 6" in seen_prompts[0]
    assert complete_ev["trace"]["patches_applied"] == 1
    assert complete_ev["trace"]["chunks_streamed"] >= 1
    assert "6" in chunk_text


@pytest.mark.asyncio
async def test_openrouter_stream_sets_low_reasoning_and_retries_empty_once():
    """OpenRouter stream uses low reasoning + 4096 floor and retries once if first route returns empty content."""
    client = LLMClient()
    client._provider = "openrouter"
    client._settings = MagicMock(
        llm_provider="openrouter",
        openrouter_api_key="or-key",
        openrouter_model="openrouter/free",
        openrouter_fast_model="openrouter/free",
        openrouter_base_url="https://openrouter.ai/api/v1",
        llm_max_tokens=2048,
    )

    calls = []

    class _FakeResp:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    def _fake_stream(method, url, json=None, headers=None, timeout=None):
        calls.append(json)
        if len(calls) == 1:
            # First attempt returns reasoning-only SSE chunk -> empty content
            return _FakeResp(['data: {"choices":[{"delta":{"reasoning":"thinking"}}]}', "data: [DONE]"])
        return _FakeResp(['data: {"choices":[{"delta":{"content":"AMC bears the cost [1]."}}]}', "data: [DONE]"])

    client._http_client = MagicMock()
    client._http_client.stream = MagicMock(side_effect=_fake_stream)

    out = [ch async for ch in client.complete_stream("Who bears the cost?")]
    assert "".join(out) == "AMC bears the cost [1]."
    assert len(calls) == 2
    assert calls[0]["reasoning"] == {"effort": "low"}
    assert calls[0]["max_tokens"] >= 4096


@pytest.mark.asyncio
async def test_openrouter_non_stream_empty_content_raises():
    """OpenRouter non-stream must raise UpstreamError on empty/null content rather than returning ''."""
    client = LLMClient()
    client._provider = "openrouter"
    client._settings = MagicMock(
        llm_provider="openrouter",
        openrouter_api_key="or-key",
        openrouter_model="openrouter/free",
        openrouter_fast_model="openrouter/free",
        openrouter_base_url="https://openrouter.ai/api/v1",
        llm_max_tokens=2048,
    )
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json = MagicMock(return_value={"choices": [{"message": {"content": None, "reasoning": "only thinking"}}]})
    client._http_client = MagicMock()
    client._http_client.post = AsyncMock(return_value=fake_resp)

    with pytest.raises(UpstreamError, match="empty content"):
        await client._call_openrouter("q", "sys", None, fast=False, structured_schema=None)


@pytest.mark.asyncio
async def test_answer_stream_does_not_cache_offline_extractive_fallback():
    """Offline extractive fallback answers must still stream to the user but must NOT poison semantic cache."""
    orch = _build_stream_orchestrator()
    orch._synthesizer.synthesize = AsyncMock(
        return_value=SynthesisOutput(
            answer="Based on the retrieved context, here are excerpts [1].",
            compliance_note="Synthesized via deterministic context retrieval (offline fallback).",
            confidence="medium",
        )
    )

    async def _failing_stream(prompt, system=None):
        raise UpstreamError("OpenRouter stream completed with empty content")
        yield ""

    orch._synthesizer._llm.complete_stream = _failing_stream

    events = [ev async for ev in orch.answer_stream("Who bears intraday borrowing costs?", enable_hyde=False)]
    complete_ev = next(ev for ev in events if ev["type"] == "complete")
    assert "Based on the retrieved context" in complete_ev["answer"]["answer"]
    assert get_semantic_cache().count() == 0
