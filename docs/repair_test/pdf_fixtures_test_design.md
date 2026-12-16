# Synthetic PDF Fixtures & Ingestion Test Design (Active & Passive Repair Pipeline)

Modeled on [repair_pipeline_test_design.md](file:///C:/Users/MugdhaMakrandThoke/.gemini/antigravity/brain/faec6849-8ce6-4f5c-9382-a644ce02746a/repair_pipeline_test_design.md), this document specifies the generation, ingestion behavior, test scenarios, and edge cases for two synthetic AMC mutual fund PDF fixtures in `backend/tests/fixtures/docs/`:
1. `nusummit_horizon_flexi_cap_v2.pdf` (Current Factsheet, `Source Version: v2`, `As Of Date: <today UTC>`, `source_age_days=1`)
2. `nusummit_horizon_flexi_cap_v1_stale.pdf` (Superseded Addendum, `Source Version: v1`, `As Of Date: <today - 45 days>`, `source_age_days=45`)

---

## 1. Findings from `backend/app/ingestion/` Inspection

Inspecting `backend/app/ingestion/` (`parsers/pdf.py`, `chunker.py`, `pipeline.py`, `ledger.py`, `pii.py`) reveals four critical behaviors that govern how these PDFs must be structured and ingested via `/api/ingest/file`:

### 1.1 `source_version` and `source_updated_at` Are NOT Extracted by `PdfParser` or `IngestionPipeline`
- [PdfParser.parse](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/pdf.py#L57-L117) opens the PDF with `pymupdf` (`fitz`), extracts visible lines via `page.get_text("text").splitlines()` and tables via `page.find_tables()`, and sets only:
  - `Section.metadata = {"page": current_page}`
  - `Document.metadata = {"page_count": page_count}`
  - It **ignores** `doc.metadata` (PDF Info dictionary fields such as `/ModDate`, `/CreationDate`, `/Keywords`, `/Subject`) and does **not** parse `"Source Version:"` or `"As Of Date:"` lines into structured fields.
- [chunk_document](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/chunker.py#L118-L169) copies only `{"section_title": section.title, **section.metadata}` (`page`) plus `document_id`, `document_version_id`, `source_id`, `content_sha256`, and `corpus_version`.
- [IngestionPipeline.ingest_file](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/pipeline.py#L311-L321) calls `self._vector.index_chunks(chunks, {...})` with only:
  `title`, `filename`, `canonical_path`, `source_id`, `document_version_id`, `content_sha256`, `corpus_version`, `doc_type`, `category`.
- **Impact**: If `/api/ingest/file` is run without updating `PdfParser`/`IngestionPipeline` (or propagating metadata onto indexed chunk payloads), `QueryEvidence.assembled_context_json` will lack `source_version`, `source_updated_at`, and `source_age_days` unless parsed from the PDF text/metadata or injected during test setup. Look at why this matters downstream:
  - `feedback_loop` [AdaptiveRouterService._check_c02_temporal](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/.venv/Lib/site-packages/feedback_loop/services/router.py#L111-L122) flags `C02_temporal_freshness` (`WARN`) when `chunk.source_version` is missing; `AMCEvidenceAdapter._extract_chunks` defaults missing `source_version` to `"v1"` ([feedback_adapters.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/adapters/feedback_adapters.py#L111)), masking `v1` vs `v2` differences in `C07_cross_source` unless `source_version` is preserved!
  - `DeterministicRuleEngine.evaluate_source_currency` (`C02_SOURCE_CURRENCY`) returns `INCONCLUSIVE` instead of `FAIL` when `source_age_days` and `source_updated_at` / `updated_at` / `indexed_at` are absent from the evidence pack/chunks.

### 1.2 Heading Detection & Chunk Boundary Rules (`_is_heading` + `chunk_document`)
- `PdfParser` only creates a new `Section` when `_is_heading(line)` returns `True` ([pdf.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/pdf.py#L23-L51)):
  - `^(section|part|clause|chapter)\s+[\d.A-Za-z]+`
  - `^\d+(\.\d+)+\s+[A-Z]`
  - `# ...`
  - `^-{2,}.*-{2,}$`
  - **All-uppercase with >= 2 alphabetic words** (e.g., `DIRECT PLAN TER`, `NET ASSET VALUE`, `ASSETS UNDER MANAGEMENT`)
- `chunk_document()` never merges across `Section` boundaries and prepends `[<document.title> — <section.title>]\n` to every chunk (`chunker.py:134-137`).
- **Critical Numeric Trap**: `feedback_loop`'s `_extract_numeric()` (`router.py:54-59`) matches the **first** `\b(\d+(?:\.\d+)?)\s*%?` in a chunk!
  - If a heading is `"Section 1: Total Expense Ratio"`, `_extract_numeric()` reads **`1`** from `"Section 1"` instead of `0.85`!
  - Using **All-Uppercase digit-free headings** (e.g., `DIRECT PLAN TER`) ensures `_is_heading()` splits each metric into its own chunk **without** introducing a spurious leading number in `[<title> — <section.title>]`.
  - Likewise, placing `Benchmark: NIFTY 500 TRI`, `As Of Date`, and `source_age_days` in a separate `SCHEME METADATA AND IDENTIFIERS` section prevents `500`, `2026`, or `1` from appearing before `0.85`, `142.50`, `4500`, `1.00`, `5000`, or `65` in the metric chunks.
  - Note on `v2` / `v1` in filename/title (`nusummit horizon flexi cap v2`): because `v2` has no word boundary between `v` and `2`, `\b(\d+...)\b` does **not** match `v2` or `INF999K01T01`.

### 1.3 Distinct Filenames vs. Same-Document Version Eviction
- `IngestionPipeline.ingest_file()` derives `doc_id` from the canonical relative file path (`pipeline.py:105-107`) and runs `delete_by_document_id(doc_id)` before indexing (`pipeline.py:299`).
- Because the two PDFs have distinct filenames (`nusummit_horizon_flexi_cap_v2.pdf` and `nusummit_horizon_flexi_cap_v1_stale.pdf`), ingesting both keeps **both** `v2` and `v1_stale` active in FAISS simultaneously—which is required to test `C07_cross_source` conflicts (`0.85%` vs `1.05%`) and querying the stale `v1` chunk directly.
- Once ingested, re-uploading the exact same file bytes hits `IngestionLedger.is_activated(doc_ver_id)` (`pipeline.py:110-151`) and skips duplicate indexing (`indexed_chunks=0`).

### 1.4 `PiiScrubber` & Unicode `₹` Glyph Preservation
- [PiiScrubber](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/pii.py#L18-L25) scrubs PAN (`[A-Z]{5}[0-9]{4}[A-Z]`), Aadhaar, 10-digit Indian phone numbers, and emails. `INF999K01T01` (`3 letters + 3 digits + 1 letter + 2 digits + 1 letter + 2 digits`) does not trigger any PII pattern. Do **not** include synthetic phone numbers or personal emails in the PDFs.
- Built-in PDF Type1 fonts (`Helvetica`, `Times-Roman`) do **not** contain the Unicode Rupee symbol `₹` (`U+20B9`). The generator script **must** register a Unicode TrueType font (e.g., `DejaVuSans` or Windows `arial.ttf` / `segoeui.ttf` in `fpdf2` / `reportlab`) so `pymupdf` extracts exact `₹142.50`, `₹4500 Cr`, and `₹5000` characters.

---

## 2. Specification for the Two Synthetic PDF Files

### Target Output Paths
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v2.pdf`
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v1_stale.pdf`
- Generator script recommendation: `backend/tests/fixtures/generate_synthetic_pdfs.py` (using `fpdf2` or `reportlab` with a registered Unicode TTF font).

### 2.1 PDF 1: `nusummit_horizon_flexi_cap_v2.pdf` (Current Factsheet)

**PDF Info Dictionary Metadata**:
- `Title`: `NuSummit Horizon Flexi Cap Fund - Current Factsheet (v2)`
- `Author`: `NuSummit Asset Management Pvt. Ltd.`
- `Subject`: `source_version=v2; source_updated_at=<TODAY_UTC_ISO>; source_age_days=1; isin=INF999K01T01`
- `Keywords`: `NuSummit Horizon Flexi Cap Fund, INF999K01T01, v2, source_age_days=1`
- `CreationDate` / `ModDate`: `<TODAY_UTC - 1 day>`

**Rendered Page Text (Digit-Free Uppercase Headings -> One Metric Per Section)**:

```text
SCHEME METADATA AND IDENTIFIERS
Entity: NuSummit Horizon Flexi Cap Fund
ISIN: INF999K01T01
AMC: NuSummit Asset Management Pvt. Ltd.
Category: Equity - Flexi Cap Fund (Open Ended)
Benchmark: NIFTY 500 TRI
Source Version: v2
As Of Date: <TODAY_UTC_YYYY-MM-DD>
Source Updated At: <TODAY_UTC_MINUS_1D_ISO>
Source Age Days: 1

DIRECT PLAN TER
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Direct Plan Total Expense Ratio (TER) is 0.85% per annum.

NET ASSET VALUE
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the current Net Asset Value (NAV) is ₹142.50 per unit.

ASSETS UNDER MANAGEMENT
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Assets Under Management (AUM) stand at ₹4500 Cr.

EXIT LOAD DETAILS
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Exit Load is 1.00% if units are redeemed or switched out within 365 days of allotment.

MINIMUM LUMP SUM INVESTMENT
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the minimum lump-sum investment amount is ₹5000.

SEBI AND AMFI REGULATORY ALLOCATION
In accordance with SEBI Master Circular and AMFI Risk-o-Meter compliance guidelines, NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01) must maintain a minimum equity allocation of 65% across large-cap, mid-cap, and small-cap stocks. Any breach of this mandatory statutory threshold constitutes a compliance violation.
```

*(Note: In `EXIT LOAD DETAILS`, `1.00%` appears BEFORE `365` so `_extract_numeric()` captures `1.00` as the first numeric value. Keep prose concise so `approx_tokens` stays well below `chunk_max_tokens=400`, preventing sub-splitting inside a metric section.)*

### 2.2 PDF 2: `nusummit_horizon_flexi_cap_v1_stale.pdf` (Superseded Addendum)

**PDF Info Dictionary Metadata**:
- `Title`: `NuSummit Horizon Flexi Cap Fund - Historical Addendum (v1)`
- `Author`: `NuSummit Asset Management Pvt. Ltd.`
- `Subject`: `source_version=v1; source_updated_at=<TODAY_MINUS_45D_ISO>; source_age_days=45; isin=INF999K01T01`
- `Keywords`: `NuSummit Horizon Flexi Cap Fund, INF999K01T01, v1, stale, source_age_days=45`
- `CreationDate` / `ModDate`: `<TODAY_UTC - 45 days>`

**Rendered Page Text**:

```text
SCHEME METADATA AND IDENTIFIERS
Entity: NuSummit Horizon Flexi Cap Fund
ISIN: INF999K01T01
AMC: NuSummit Asset Management Pvt. Ltd.
Benchmark: NIFTY 500 TRI
Source Version: v1
As Of Date: <TODAY_MINUS_45D_YYYY-MM-DD>
Source Updated At: <TODAY_MINUS_45D_ISO>
Source Age Days: 45

HISTORICAL DIRECT PLAN TER
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the historical Direct Plan Total Expense Ratio (TER) in this superseded addendum was 1.05% per annum.
```

---

## 3. Ingestion & Metadata Preservation Requirements (`/api/ingest/file`)

Because `backend/app/ingestion/` currently drops `source_version` and `source_updated_at`:
1. **Recommended Ingestion Enhancement (within `backend/app/ingestion/`)**:
   - In `PdfParser.parse()` (`parsers/pdf.py`): inspect `doc.metadata` and/or header lines (`Source Version:`, `Source Updated At:`, `As Of Date:`, `Source Age Days:`) and populate `Document.metadata["source_version"]`, `Document.metadata["source_updated_at"]`, and `Document.metadata["source_age_days"]` (also attach to each `Section.metadata`).
   - In `chunk_document()` (`chunker.py`): `**section.metadata` automatically carries those keys onto `Chunk.metadata`.
   - In `IngestionPipeline.ingest_file()` (`pipeline.py:311-321`): include `source_version`, `source_updated_at`, and `source_age_days` in the metadata dict passed to `self._vector.index_chunks(...)`.
2. **Pre-Enhancement Fallback (Testing Without Modifying `backend/app/ingestion/`)**:
   - Verify text extraction & single-metric-per-chunk splitting via `PdfParser.parse()` + `chunk_document()`.
   - When running end-to-end passive staleness tests (`C02_SOURCE_CURRENCY`) or cross-source tests (`C07_cross_source`) before the pipeline enhancement is wired, verify/patch `source_version` and `source_updated_at`/`source_age_days` in the vector payload or `QueryEvidence.assembled_context_json`.

---

## 4. Test Scenarios & Edge Cases Matrix

### 4.1 PDF Generation & Ingestion Verification Scenarios

| ID | Scenario | Input / Action | Expected Result |
|---|---|---|---|
| **ING-01** | **Unicode `₹` Glyph Fidelity** | Parse `v2.pdf` with `PdfParser.parse()` | Exact strings `₹142.50`, `₹4500 Cr`, `₹5000` extracted (no `\ufffd` / missing glyphs). |
| **ING-02** | **Heading Split & One-Metric-Per-Chunk** | Run `PdfParser.parse()` -> `chunk_document()` on `v2.pdf` | 7 distinct sections/chunks: 1 metadata chunk + 6 single-metric chunks (`0.85`, `142.50`, `4500`, `1.00`, `5000`, `65`). First regex number in each metric chunk equals the target metric. |
| **ING-03** | **Metadata Preservation via `/api/ingest/file`** | Upload both PDFs via `POST /api/ingest/file` (with `AMC_VERIFIED_SERVING_MODE=off`, `admin` JWT) | `v2` chunks carry `source_version="v2"`, `source_updated_at=<T-1d>`, `source_age_days=1`; `v1_stale` carries `source_version="v1"`, `source_updated_at=<T-45d>`, `source_age_days=45`. |
| **ING-04** | **Idempotent Re-Ingest (`IngestionLedger`)** | Upload `v2.pdf` a second time | `IngestionLedger.is_activated(doc_ver_id)` returns `True`; duplicate indexing skipped (`indexed_chunks=0`). |
| **ING-05** | **No Accidental PII Redaction** | Pass all chunks through `PiiScrubber.scrub()` | `was_modified == False`; `INF999K01T01` and fund name remain intact. |

### 4.2 Active User Repair Pipeline Scenarios (Using the PDFs)

| ID | Scenario | User Action / Payload | Expected Pipeline & Repair Outcome |
|---|---|---|---|
| **ACT-01** | **TER Correction — Manual 4-Eyes Path** | Query `v2` TER (`0.85%`) via `/api/chat`; submit `POST /api/feedback` (`F02`, `"TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%"`) | `C04_structured_correction` -> `KNOWLEDGE` (`0.90`) -> `repair=True, repair_target="graph"`; `HIGH` risk (~35% delta) blocks auto-approval -> `PENDING` patch -> 4-eyes block on proposer -> User B approves & promotes -> `ACTIVE` -> re-query returns `1.15%`. |
| **ACT-02** | **NAV Small Delta — Auto-Approve Eligible** | Query `v2` NAV (`₹142.50`); submit `POST /api/feedback` asserting `₹146.00` (2.46% delta <= 10% -> `LOW` risk) with `VALIDATED` + `conf > 0.98` | `is_auto_approve_eligible() == True`; auto-approved & activated via `hands_free_auto_repair`; `RepairProposal.status = "applied"`. |
| **ACT-03** | **SEBI/AMFI Compliance Breach** | Submit unstructured feedback referencing `SEBI` / `AMFI` 65% equity breach in `NuSummit Horizon Flexi Cap Fund` | `C05_compliance_jurisdiction` fires -> `severity="critical"`, `root_cause="compliance"`, `repair=True, repair_target="graph"`. |
| **ACT-04** | **Exaggerated Claim Rejection (`>=10x`)** | Submit `POST /api/feedback` claiming `AUM` is `₹95000 Cr` (vs canonical `₹4500 Cr`, >10x) or `TER` is `15%` | `FeedbackValidator._check_factual_consistency` fails (`value_exaggerated_vs_canonical`), `is_valid=False`, provisional patch marked `FAILED`, no `RepairProposal`. |
| **ACT-05** | **Positive Praise Control** | Submit `POST /api/feedback` (`selected_categories=[]`, `"Accurate NAV and helpful answer!"`) | `_is_positive_feedback_text == True`, `process_repair=False`, zero patches/proposals. |

### 4.3 Passive User Repair Pipeline Scenarios (Using the PDFs)

| ID | Scenario | Trigger & Condition | Expected Pipeline & Repair Outcome |
|---|---|---|---|
| **PAS-01** | **Passive Follow-Up (`passive_followup`)** | Turn 1 `/api/chat`: ask Exit Load (`1.00%`); Turn 2 same session: `"No, that's wrong and inaccurate! The Exit Load for NuSummit Horizon Flexi Cap Fund should be 1.25%, not 1.00%."` | `FeedbackTimerManager` cancels Turn 1 timer; `DissatisfactionDetector` fires all 3 signals -> `F08` + `auto_correction_detected`; provisional `PENDING` patch (`EXIT_LOAD=1.25`) -> `FeedbackSelfEvaluator` -> Governance -> re-query returns `1.25%`. |
| **PAS-02** | **Passive `dissatisfaction_converted` (`feedback_loop`)** | Passive `ResponseFeedback` (`actor_role="system"`, `feedback_text=None`) + follow-up `QueryEvidence` within `3 min` window repeating TER query with `"No that's wrong..."` | `EvidenceEnrichmentService._detect_dissatisfaction` fires >=2 signals (`requery_similarity`, `correction_language`, `same_entity`) -> `entry_route="dissatisfaction_converted"`. |
| **PAS-03** | **Passive Stale Source Resync (`v1_stale.pdf`)** | Query stale `v1` chunk (`TER 1.05%`, `source_age_days=45`); let timer expire -> `TimeoutProcessor` runs | `entry_route="automatic"`; `DeterministicRuleEngine` fails `C02_SOURCE_CURRENCY` (`45d > 7d`); `FeedbackSelfEvaluator` -> `plan_passive_automatic_remediation()` -> `action="canonical_source_resync"`, `repair=True, repair_target="vector"` -> `RepairProposal` + `SOURCE_RESYNC_REQUIRED` outbox event -> `OutboxProcessor` -> `RESOLVED`. |
| **PAS-04** | **Passive Cross-Source Conflict (`v1` + `v2`)** | Query retrieves both `v2` (`0.85%`) and `v1_stale` (`1.05%`) chunks in `QueryEvidence` | `feedback_loop` Step 3 fires `C07_cross_source` (`HIGH` severity) when `source_version` differs (`v1` vs `v2`) and first numerics differ (`1.05` vs `0.85`). |
| **PAS-05** | **Passive Clean Idle & Runtime Hallucination Guard** | (a) Clean `v2` response + timer expiry; (b) `response_text` hallucinates `1.70%` TER vs `v2` chunk `0.85%` | (a) `VALIDATED`, `repair=False`, `resolved`; (b) `C03_NUMERIC_ACCURACY` fails -> `action="purge_cache_and_alert"`, **`repair=False`** (canonical Neo4j/FAISS untouched). |

---

## 5. Edge Cases Checklist

1. **Heading Number Pollution (`Section 1` / `1.1`)**: Never use numbered headings like `Section 1:` in the PDFs; `PdfParser` preserves the heading inside `chunk.text` (`[title — heading]\n`), which causes `feedback_loop._extract_numeric()` to pick up `1` instead of `0.85` / `142.50`.
2. **`Exit Load` Number Ordering**: Keep `1.00%` before `365 days` in the sentence so `_extract_numeric()` captures `1.00`, not `365`.
3. **Currency & Unit Normalization**: Verify `₹4500 Cr` and `₹5000` (without commas inside `4500`/`5000`, or test comma-separated `₹4,500` as a secondary check) because `feedback_loop._extract_numeric()` (`\b(\d+(?:\.\d+)?)\s*%?`) does **not** strip commas—`4,500` would extract `4` instead of `4500` in `feedback_loop`, whereas `DeterministicRuleEngine` and `feedback_validator` handle commas! Using `₹4500 Cr` and `₹5000` keeps `feedback_loop` and `DeterministicRuleEngine` aligned.
4. **PDF Metadata Missing vs. `source_age_days` Absent**: Until `PdfParser`/`IngestionPipeline` parse `source_version` and `source_updated_at`, ingesting `v1_stale.pdf` via raw `/api/ingest/file` will produce `C02_SOURCE_CURRENCY = INCONCLUSIVE` rather than `FAIL`—add an explicit assertion/test for this gap so it is caught rather than silently skipped.
5. **Same-Filename Upload Overwrite**: Uploading `v1` and `v2` under the **same** filename triggers `delete_by_document_id()` (`pipeline.py:299`) and Neo4j `SUPERSEDED` marking (`pipeline.py:217-219`), whereas **distinct** filenames (`..._v2.pdf` and `..._v1_stale.pdf`) keep both in FAISS for `C07_cross_source` and stale-chunk testing.
6. **`AMC_VERIFIED_SERVING_MODE=enforce` Guard**: `/api/ingest/file` returns HTTP `503` when `verified_mode() == 'enforce'` (`ingest.py:41-43`); ensure test env uses `AMC_VERIFIED_SERVING_MODE=off`.
