# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Stage 0 prerequisite verification for synthetic repair-pipeline fixtures."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from docx import Document as DocxFile
from feedback_loop.services.router import _extract_numeric

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from app.feedback.correction_extractor import CorrectionExtractor
from app.feedback.fund_name_matcher import FundNameMatcher
from app.ingestion.chunker import chunk_document
from app.ingestion.parsers.docx import DocxParser
from app.ingestion.parsers.email import EmlParser
from app.ingestion.parsers.pdf import PdfParser
from app.ingestion.parsers.pptx import PptxParser
from app.ingestion.parsers.text import MarkdownParser, PlainTextParser
from app.ingestion.pii import PiiScrubber
from app.models.documents import DocumentType
from tests.fixtures.fixture_common import DOCS_DIR, ENTITY_NAME, ISIN, MANIFEST_PATH
from tests.fixtures.seed_repair_test_prereqs import load_nusummit_fund_master


def _assert_no_pii_redaction(chunks) -> None:
    scrubber = PiiScrubber()
    for ch in chunks:
        scrubbed, modified = scrubber.scrub(ch.text)
        assert modified is False, f"Unexpected PII scrub in chunk: {ch.text!r} -> {scrubbed!r}"
        if ISIN in ch.text:
            assert ISIN in scrubbed


def test_fixtures_manifest_integrity() -> None:
    assert MANIFEST_PATH.exists(), f"Missing manifest at {MANIFEST_PATH}"
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    expected_sections = (
        "pdf_fixtures",
        "docx_fixtures",
        "pptx_fixtures",
        "eml_fixtures",
        "txt_fixtures",
        "md_fixtures",
    )
    for sec in expected_sections:
        assert sec in data and len(data[sec]) == 2, f"Expected 2 entries in {sec}"
        for entry in data[sec]:
            assert entry["entity_name"] == ENTITY_NAME
            assert entry["isin"] == ISIN
            assert (DOCS_DIR / entry["filename"]).exists(), f"Missing fixture file {entry['filename']}"


def test_pdf_fixtures_parsing_chunking_and_numeric_isolation() -> None:
    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.pdf"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.pdf"

    parser = PdfParser()
    doc_v2 = parser.parse(v2_path)
    doc_v1 = parser.parse(v1_path)

    assert doc_v2.doc_type == DocumentType.PDF
    assert doc_v1.doc_type == DocumentType.PDF

    chunks_v2 = chunk_document(doc_v2, max_tokens=400)
    chunks_v1 = chunk_document(doc_v1, max_tokens=400)

    assert len(chunks_v2) == 7
    assert len(chunks_v1) == 2

    full_v2_text = "\n".join(c.text for c in chunks_v2)
    for expected in (ENTITY_NAME, f"(ISIN: {ISIN})", "₹142.50", "₹4500 Cr", "₹5000"):
        assert expected in full_v2_text
    assert "\ufffd" not in full_v2_text
    assert "\xa0" not in full_v2_text

    # Metric chunks (skipping index 0 metadata chunk) must extract exact target numbers first.
    extracted_v2 = [_extract_numeric(c.text) for c in chunks_v2[1:]]
    assert extracted_v2 == [0.85, 142.5, 4500.0, 1.0, 5000.0, 65.0]
    assert _extract_numeric(chunks_v1[1].text) == 1.05

    _assert_no_pii_redaction(chunks_v2 + chunks_v1)

    # Verify PDF Info dictionary metadata and PdfParser temporal extraction.
    with fitz.open(v2_path) as raw_v2, fitz.open(v1_path) as raw_v1:
        assert "v2" in (raw_v2.metadata.get("subject") or "")
        assert "v1" in (raw_v1.metadata.get("subject") or "")
    assert doc_v2.metadata.get("source_version") == "v2"
    assert doc_v2.metadata.get("source_age_days") == 1
    assert doc_v1.metadata.get("source_version") == "v1"
    assert doc_v1.metadata.get("source_age_days") == 45
    assert chunks_v2[1].metadata.get("source_version") == "v2"
    assert chunks_v1[1].metadata.get("source_age_days") == 45


def test_docx_fixtures_parsing_chunking_and_core_properties() -> None:
    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.docx"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.docx"

    raw_v2 = DocxFile(str(v2_path))
    raw_v1 = DocxFile(str(v1_path))
    assert raw_v2.core_properties.version == "v2"
    assert raw_v1.core_properties.version == "v1"
    age_days = (raw_v2.core_properties.modified - raw_v1.core_properties.modified).days
    assert 44 <= age_days <= 46

    parser = DocxParser()
    chunks_v2 = chunk_document(parser.parse(v2_path), max_tokens=400)
    chunks_v1 = chunk_document(parser.parse(v1_path), max_tokens=400)

    assert len(chunks_v2) == 7
    assert len(chunks_v1) == 2

    extracted_v2 = [_extract_numeric(c.text) for c in chunks_v2[1:]]
    assert extracted_v2 == [0.85, 142.5, 4500.0, 1.0, 5000.0, 65.0]
    assert _extract_numeric(chunks_v1[1].text) == 1.05

    full_v2_text = "\n".join(c.text for c in chunks_v2)
    for expected in ("₹142.50", "₹4500 Cr", "₹5000"):
        assert expected in full_v2_text

    _assert_no_pii_redaction(chunks_v2 + chunks_v1)


def test_pptx_fixtures_parsing_chunking_and_slide_isolation() -> None:
    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.pptx"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.pptx"

    parser = PptxParser()
    doc_v2 = parser.parse(v2_path)
    doc_v1 = parser.parse(v1_path)

    assert doc_v2.doc_type == DocumentType.PPTX
    assert len(doc_v2.sections) == 6
    assert len(doc_v1.sections) == 2
    assert all(not (s.title or "").startswith("Slide ") for s in doc_v2.sections + doc_v1.sections)

    chunks_v2 = chunk_document(doc_v2, max_tokens=400)
    chunks_v1 = chunk_document(doc_v1, max_tokens=400)
    assert len(chunks_v2) == 6
    assert len(chunks_v1) == 2

    for ch in chunks_v2 + chunks_v1:
        assert ENTITY_NAME in ch.text
        assert ISIN in ch.text

    assert [_extract_numeric(c.text) for c in chunks_v2] == [0.85, 142.5, 4500.0, 1.0, 5000.0, 65.0]
    assert [_extract_numeric(c.text) for c in chunks_v1] == [1.05, 65.0]

    _assert_no_pii_redaction(chunks_v2 + chunks_v1)


def test_eml_fixtures_parsing_thread_split_and_known_header_trap() -> None:
    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.eml"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.eml"

    parser = EmlParser()
    doc_v2 = parser.parse(v2_path)
    doc_v1 = parser.parse(v1_path)

    assert doc_v2.doc_type == DocumentType.EMAIL
    assert doc_v2.metadata.get("date")
    assert doc_v1.metadata.get("date")
    assert len(doc_v2.sections) == 6
    assert len(doc_v1.sections) == 2

    chunks_v2 = chunk_document(doc_v2, max_tokens=400)
    chunks_v1 = chunk_document(doc_v1, max_tokens=400)
    assert len(chunks_v2) == 6
    assert len(chunks_v1) == 2

    # Thread Part 0 uses digit-free Subject as section title -> clean first numeric.
    assert _extract_numeric(chunks_v2[0].text) == 0.85
    assert _extract_numeric(chunks_v1[0].text) == 1.05
    # Known EmlParser + feedback_loop interaction: i>=1 sections get "Message {i+1}" prefix.
    assert _extract_numeric(chunks_v2[1].text) == 2.0

    _assert_no_pii_redaction(chunks_v2 + chunks_v1)


def test_txt_and_md_fixtures_parsing_chunking_and_numeric_isolation() -> None:
    v2_txt = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.txt"
    v1_txt = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.txt"
    v2_md = DOCS_DIR / "nusummit_horizon_flexi_cap_factsheet.md"
    v1_md = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.md"

    raw_v2_txt = v2_txt.read_text(encoding="utf-8")
    assert "#" not in raw_v2_txt and "**" not in raw_v2_txt
    assert "\r\n" not in v2_txt.read_bytes().decode("utf-8")

    txt_parser = PlainTextParser()
    txt_chunks_v2 = chunk_document(txt_parser.parse(v2_txt), max_tokens=400)
    txt_chunks_v1 = chunk_document(txt_parser.parse(v1_txt), max_tokens=400)
    assert len(txt_chunks_v2) == 7
    assert len(txt_chunks_v1) == 3
    assert [_extract_numeric(c.text) for c in txt_chunks_v2[1:]] == [0.85, 142.5, 4500.0, 1.0, 5000.0, 65.0]
    assert [_extract_numeric(c.text) for c in txt_chunks_v1[1:]] == [1.05, 65.0]

    md_parser = MarkdownParser()
    md_chunks_v2 = chunk_document(md_parser.parse(v2_md), max_tokens=400)
    md_chunks_v1 = chunk_document(md_parser.parse(v1_md), max_tokens=400)
    assert len(md_chunks_v2) == 7
    assert len(md_chunks_v1) == 2
    assert [_extract_numeric(c.text) for c in md_chunks_v2[1:]] == [0.85, 142.5, 4500.0, 1.0, 5000.0, 65.0]
    assert _extract_numeric(md_chunks_v1[1].text) == 1.05

    _assert_no_pii_redaction(txt_chunks_v2 + txt_chunks_v1 + md_chunks_v2 + md_chunks_v1)


def test_correction_extractor_and_fund_master_prerequisite() -> None:
    extractor = CorrectionExtractor()
    claim = extractor.extract_claim(
        "The TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%."
    )
    assert claim is not None
    assert claim.entity_id == ISIN
    assert claim.entity_name == ENTITY_NAME
    assert claim.attribute == "TER"
    assert claim.asserted_value == "1.15"
    assert claim.rejected_value == "0.85"
    assert claim.confidence == 1.0

    matcher = FundNameMatcher(fund_master_data=load_nusummit_fund_master())
    resolved = matcher.resolve(ENTITY_NAME)
    assert resolved is not None
    assert resolved["isin"] == ISIN
    assert resolved["confidence"] == 1.0


@pytest.mark.asyncio
async def test_four_hop_temporal_metadata_propagation_end_to_end(tmp_path: Path) -> None:
    """Verify parsers -> chunker -> VectorStore -> ContextAssembler -> QueryEvidence -> C02 & C07 inputs."""
    from types import SimpleNamespace

    from app.adapters.feedback_adapters import _extract_chunks
    from app.evaluation.deterministic_rules import DeterministicRuleEngine, RuleVerdict
    from app.evaluation.evidence_pack import build_evidence_pack_from_query_evidence
    from app.models.query import QueryIntent, QueryType, RetrievalResult
    from app.retrieval.context import ContextAssembler
    from app.retrieval.orchestrator import RetrievalOrchestrator
    from app.retrieval.query_evidence_recorder import build_assembled_context_json
    from app.vector.client import VectorStore

    parser = PdfParser()
    doc_v2 = parser.parse(DOCS_DIR / "nusummit_horizon_flexi_cap_v2.pdf")
    doc_v1 = parser.parse(DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.pdf")

    # Verify all other parsers also extract temporal metadata
    for p_cls, v2_name, v1_name in (
        (DocxParser, "nusummit_horizon_flexi_cap_v2.docx", "nusummit_horizon_flexi_cap_v1_stale.docx"),
        (PptxParser, "nusummit_horizon_flexi_cap_v2.pptx", "nusummit_horizon_flexi_cap_v1_stale.pptx"),
        (EmlParser, "nusummit_horizon_flexi_cap_v2.eml", "nusummit_horizon_flexi_cap_v1_stale.eml"),
        (PlainTextParser, "nusummit_horizon_flexi_cap_v2.txt", "nusummit_horizon_flexi_cap_v1_stale.txt"),
        (MarkdownParser, "nusummit_horizon_flexi_cap_factsheet.md", "nusummit_horizon_flexi_cap_v1_stale.md"),
    ):
        inst = p_cls()
        d2 = inst.parse(DOCS_DIR / v2_name)
        d1 = inst.parse(DOCS_DIR / v1_name)
        assert d2.metadata.get("source_version") == "v2", f"{v2_name} missing v2"
        assert d1.metadata.get("source_version") == "v1", f"{v1_name} missing v1"
        assert 44 <= int(d1.metadata.get("source_age_days")) <= 46, f"{v1_name} wrong age"

    chunks_v2 = chunk_document(doc_v2, max_tokens=400)
    chunks_v1 = chunk_document(doc_v1, max_tokens=400)

    store = VectorStore(faiss_dir=str(tmp_path / "faiss"))
    await store.index_chunks(
        chunks_v2,
        {
            "title": doc_v2.title,
            "filename": doc_v2.filename,
            "doc_type": doc_v2.doc_type.value,
            **{k: doc_v2.metadata[k] for k in ("source_version", "source_updated_at", "source_age_days")},
        },
    )
    await store.index_chunks(
        chunks_v1,
        {
            "title": doc_v1.title,
            "filename": doc_v1.filename,
            "doc_type": doc_v1.doc_type.value,
            **{k: doc_v1.metadata[k] for k in ("source_version", "source_updated_at", "source_age_days")},
        },
    )

    hits = await store.search("Total Expense Ratio TER NuSummit Horizon Flexi Cap Fund", top_k=6)
    retrieved = RetrievalOrchestrator._hits_to_chunks(hits)
    versions = {c.source_version for c in retrieved if c.source_version}
    assert {"v1", "v2"}.issubset(versions)

    assembler = ContextAssembler()
    intent = QueryIntent(query_type=QueryType.ENTITY_LOOKUP, original_query="What is TER?")
    assembled_ctx = assembler.assemble(RetrievalResult(intent=intent, chunks=retrieved))
    assembled_json = build_assembled_context_json(
        [s.model_dump() for s in assembled_ctx.sources],
        context_text=assembled_ctx.context_text,
        quality_score=assembled_ctx.quality_score,
        passed_quality_gate=assembled_ctx.passed_quality_gate,
    )

    # Confirm feedback_loop adapter sees both v1 and v2 versions
    fb_chunks = _extract_chunks(assembled_json)
    assert {"v1", "v2"}.issubset({c.source_version for c in fb_chunks})

    # Confirm DeterministicRuleEngine evaluates C02_SOURCE_CURRENCY as FAIL (45d > 7d) when stale chunk is included
    qe_like = SimpleNamespace(
        response_id="resp_test_4hop",
        query_text="What is the historical TER of NuSummit Horizon Flexi Cap Fund?",
        assembled_context_json=assembled_json,
        synthesis_output_json={"answer": "1.05%"},
        graph_highlight_json={},
    )
    pack = build_evidence_pack_from_query_evidence(qe_like)
    c02_result = DeterministicRuleEngine().evaluate_source_currency(pack)
    assert c02_result.verdict == RuleVerdict.FAIL
    assert c02_result.evidence["source_age_days"] == 45
