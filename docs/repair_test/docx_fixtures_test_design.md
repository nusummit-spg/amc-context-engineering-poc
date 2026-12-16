# Synthetic Word (.docx) Fixtures & Ingestion Test Design (Active & Passive Repair Pipeline)

Modeled on [repair_pipeline_test_design.md](file:///C:/Users/MugdhaMakrandThoke/.gemini/antigravity/brain/faec6849-8ce6-4f5c-9382-a644ce02746a/repair_pipeline_test_design.md), this document specifies the generation, `DocxParser` / ingestion behavior, test scenarios, and edge cases for two synthetic AMC mutual fund `.docx` fixtures in `backend/tests/fixtures/docs/` using `python-docx`:
1. `nusummit_horizon_flexi_cap_v2.docx` (Current Factsheet, `Source Version: v2`, `As Of Date: <today UTC>`)
2. `nusummit_horizon_flexi_cap_v1_stale.docx` (Superseded Addendum, `Source Version: v1`, `As Of Date: <today - 45 days>`)

---

## 1. `DocxParser` & Ingestion Behavior Findings

Inspecting [docx.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/docx.py#L20-L75) alongside `chunker.py` and `pipeline.py` reveals four DOCX-specific constraints that directly shape how these Word documents must be built:

### 1.1 Heading-Driven Section Splitting Requires `Heading 1` / `Heading 2` Styles
- [DocxParser.parse](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/docx.py#L47-L59) splits `Section` objects **only** when `(para.style.name or "").lower().startswith("heading")` (e.g., `doc.add_heading(..., level=1)`).
- Bold text, `Normal` paragraphs, or all-uppercase paragraphs do **not** split sections in `DocxParser`.
- `chunk_document()` prepends `[{document.title} — {section.title}]\n` to every chunk, and `DocxParser` sets `document.title = docx.core_properties.title or path.stem.replace("_", " ")`.
- **Numeric Determinism Rule**: Keep `core_properties.title` and every `Heading` text **free of standalone numbers** (e.g., use `Direct Plan TER`, **not** `Section 1: Direct Plan TER` or `2026 Factsheet`), so `feedback_loop`'s `_extract_numeric()` (`\b(\d+(?:\.\d+)?)\s*%?`) never extracts a heading or year number instead of the section's metric.

### 1.2 `DocxParser` Appends All Tables to the Final Section (`docx.py:60-65`)
- `DocxParser.parse()` iterates **all `docx.paragraphs` first** and then iterates **all `docx.tables`**, appending `[TABLE]\n...` to `current_lines`—which belongs to **the last heading in the document**!
- It does **not** preserve interleaved paragraph-table order.
- **Impact**: If `v2.docx` places a multi-metric table or mid-document table anywhere, `DocxParser` attaches it to the *last* section (e.g., `SEBI and AMFI Regulatory Allocation`), breaking "one primary metric per section" and injecting competing numbers into the final chunk.
- **Design Rule**: Keep all `v2.docx` metrics as prose paragraphs under their own `Heading 1` sections (with **at most one** single-metric table—or no multi-metric table—only if placed under the final section). In `v1_stale.docx` (single metric `1.05%`), either prose or a 1-metric table under `Historical Direct Plan TER` stays isolated.

### 1.3 `core_properties.version` and `core_properties.modified` Are Not Yet Read by `DocxParser`
- `DocxParser.parse()` (`docx.py:67-75`) reads only `docx.core_properties.author` and `docx.core_properties.title`. It does **not** copy `core_properties.version` or `core_properties.modified` into `Document.metadata`, and `IngestionPipeline.ingest_file()` does not currently pass `source_version` or `source_updated_at` to `vector.index_chunks()`.
- Setting `core_properties.version` (`"v2"` / `"v1"`) and `core_properties.modified` (`<today UTC>` / `<today - 45 days UTC>` as naive UTC `datetime` for `python-docx` XML compatibility) ensures the fixtures are authentic, while testing flags the ingestion metadata propagation gap for `/api/ingest/file`.

### 1.4 Distinct Filenames Prevent Overwrite in FAISS
- Because `IngestionPipeline` keys `document_id` off the canonical filename/path, using distinct filenames (`..._v2.docx` and `..._v1_stale.docx`) ensures both coexist in FAISS simultaneously for cross-source (`C07_cross_source`) and stale-chunk (`C02_SOURCE_CURRENCY`) tests.

---

## 2. Specification for the Two Synthetic Word Documents

### Target Output Paths
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v2.docx`
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v1_stale.docx`
- Generator script recommendation: `backend/tests/fixtures/generate_synthetic_docx.py` (using `python-docx`).

### 2.1 Document 1: `nusummit_horizon_flexi_cap_v2.docx` (Current Factsheet)

**DOCX `core_properties`**:
- `title`: `"NuSummit Horizon Flexi Cap Fund Factsheet"` *(digit-free so chunk header prefix adds no numbers)*
- `author`: `"NuSummit Asset Management Pvt. Ltd."`
- `subject`: `"Current Factsheet (v2) - INF999K01T01"`
- `keywords`: `"NuSummit Horizon Flexi Cap Fund, INF999K01T01, v2, source_age_days=1"`
- `version`: `"v2"`
- `modified`: `datetime.now(timezone.utc).replace(tzinfo=None)` *(today UTC, naive UTC for `python-docx`)*
- `created`: same as `modified` (or `modified - timedelta(days=1)`)

**Heading & Paragraph Structure (`Heading 1` + 1 metric per section, no competing numbers)**:

1. **Heading 1**: `Scheme Metadata and Identifiers`
   - Paragraph: `Entity: NuSummit Horizon Flexi Cap Fund`
   - Paragraph: `ISIN: INF999K01T01`
   - Paragraph: `AMC: NuSummit Asset Management Pvt. Ltd.`
   - Paragraph: `Benchmark: NIFTY 500 TRI`
   - Paragraph: `Source Version: v2`
   - Paragraph: `As Of Date: <TODAY_UTC_YYYY-MM-DD>`
2. **Heading 1**: `Direct Plan TER`
   - Paragraph: `For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Direct Plan Total Expense Ratio (TER) is 0.85% per annum.`
3. **Heading 1**: `Net Asset Value`
   - Paragraph: `For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the current Net Asset Value (NAV) is ₹142.50 per unit.`
4. **Heading 1**: `Assets Under Management`
   - Paragraph: `For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Assets Under Management (AUM) stand at ₹4500 Cr.`
5. **Heading 1**: `Exit Load Details`
   - Paragraph: `For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Exit Load is 1.00% if redeemed or switched out within 365 days of allotment.`
   *(1.00% appears first, before 365 days, so first-number extraction reads `1.00`.)*
6. **Heading 1**: `Minimum Lump Sum Investment`
   - Paragraph: `For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the minimum lump-sum investment is ₹5000.`
7. **Heading 1**: `SEBI and AMFI Regulatory Allocation`
   - Paragraph: `Under SEBI Master Circular and AMFI compliance rules, NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01) must maintain a minimum equity allocation threshold of 65% across market capitalizations. Any breach of this mandatory statutory limit requires compliance escalation.`

*(No multi-metric tables in `v2.docx`—keeps every chunk strictly single-metric and avoids `DocxParser`'s end-of-document table-attachment quirk.)*

### 2.2 Document 2: `nusummit_horizon_flexi_cap_v1_stale.docx` (Superseded Addendum)

**DOCX `core_properties`**:
- `title`: `"NuSummit Horizon Flexi Cap Fund Historical Addendum"` *(digit-free)*
- `author`: `"NuSummit Asset Management Pvt. Ltd."`
- `subject`: `"Superseded Addendum (v1) - INF999K01T01"`
- `keywords`: `"NuSummit Horizon Flexi Cap Fund, INF999K01T01, v1, stale, source_age_days=45"`
- `version`: `"v1"`
- `modified`: `(datetime.now(timezone.utc) - timedelta(days=45)).replace(tzinfo=None)`
- `created`: same as `modified`

**Heading & Paragraph Structure**:

1. **Heading 1**: `Scheme Metadata and Identifiers`
   - Paragraph: `Entity: NuSummit Horizon Flexi Cap Fund`
   - Paragraph: `ISIN: INF999K01T01`
   - Paragraph: `AMC: NuSummit Asset Management Pvt. Ltd.`
   - Paragraph: `Source Version: v1`
   - Paragraph: `As Of Date: <TODAY_MINUS_45D_YYYY-MM-DD>`
2. **Heading 1**: `Historical Direct Plan TER`
   - Paragraph: `For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the historical Direct Plan Total Expense Ratio (TER) was 1.05% per annum.`

---

## 3. Test Scenarios & Edge Cases Matrix

### 3.1 DOCX Parsing, Chunking & Ingestion Scenarios

| ID | Scenario | Input / Action | Expected Result |
|---|---|---|---|
| **DOCX-01** | **`core_properties` Verification** | Open both files with `docx.Document()` | `v2.core_properties.version == "v2"`, `modified` ≈ today UTC; `v1_stale.core_properties.version == "v1"`, `modified` ≈ today - 45 days. |
| **DOCX-02** | **Heading Split & Single-Metric Chunks** | Run `DocxParser.parse()` -> `chunk_document()` on `v2.docx` | 7 chunks total (1 metadata chunk + 6 metric chunks); each metric chunk's first standalone number is `0.85`, `142.50`, `4500`, `1.00`, `5000`, `65`. |
| **DOCX-03** | **Unicode `₹` & No-Comma Numeric Check** | Inspect extracted `Section.text` for NAV, AUM, Min Investment | Exact strings `₹142.50`, `₹4500 Cr`, `₹5000` preserved; no comma-truncation (`4,500` -> `4`) in `feedback_loop._extract_numeric()`. |
| **DOCX-04** | **Metadata Propagation Gap Check (`/api/ingest/file`)** | Ingest via `POST /api/ingest/file` (`AMC_VERIFIED_SERVING_MODE=off`) | Verifies whether `DocxParser` + `IngestionPipeline` preserve `core_properties.version` (`v2`/`v1`) and `core_properties.modified` (`source_updated_at`); surfaces gap if `Document.metadata` / vector payload omits them. |
| **DOCX-05** | **No PII Redaction & Idempotent Ledger** | Run `PiiScrubber.scrub()` and re-upload `v2.docx` | `INF999K01T01` unredacted (`was_modified == False`); second upload hits `IngestionLedger.is_activated()` (`indexed_chunks=0`). |

### 3.2 Active User Repair Pipeline Scenarios

| ID | Scenario | Trigger & Condition | Expected Outcome |
|---|---|---|---|
| **ACT-D1** | **TER Correction (Manual 4-Eyes -> Promotion)** | Query `v2.docx` TER (`0.85%`) via `/api/chat` (`mode="contextgraph"`); submit `POST /api/feedback` (`F02`, `"TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%"`) | `C04_structured_correction` -> `KNOWLEDGE` (`0.90`) -> `repair=True, repair_target="graph"`; `HIGH` risk (~35% delta) -> `PENDING` patch -> 4-eyes enforcement -> User B approves & promotes -> `ACTIVE` -> re-query returns `1.15%`. |
| **ACT-D2** | **NAV Small Delta (Auto-Approve Gate)** | Query `v2.docx` NAV (`₹142.50`); submit `POST /api/feedback` asserting `₹146.00` (2.46% delta <= 10% -> `LOW` risk) with `VALIDATED` + `conf > 0.98` | `is_auto_approve_eligible() == True`; auto-approved & activated (`hands_free_auto_repair`); `RepairProposal.status = "applied"`. |
| **ACT-D3** | **SEBI/AMFI Equity Threshold Breach (`C05`)** | Submit unstructured feedback referencing `SEBI` / `AMFI` 65% equity rule violation on `NuSummit Horizon Flexi Cap Fund` | `C05_compliance_jurisdiction` -> `severity="critical"`, `root_cause="compliance"`, `repair=True, repair_target="graph"`. |
| **ACT-D4** | **Controls: Exaggerated Claim & Praise** | (a) Claim `AUM` is `₹95000 Cr` (>=10x canonical `4500`); (b) Praise `"Accurate NAV and helpful!"` | (a) `FeedbackValidator` rejects (`value_exaggerated_vs_canonical`), patch marked `FAILED`; (b) `process_repair=False`. |

### 3.3 Passive User Repair Pipeline Scenarios

| ID | Scenario | Trigger & Condition | Expected Outcome |
|---|---|---|---|
| **PAS-D1** | **Passive Follow-Up (`passive_followup`)** | Turn 1 `/api/chat`: ask Exit Load (`1.00%`); Turn 2 same session: `"No, that's wrong and inaccurate! The Exit Load for NuSummit Horizon Flexi Cap Fund should be 1.25%, not 1.00%."` | Timer cancelled -> `DissatisfactionDetector` fires 3 signals -> `F08` + `auto_correction_detected`; provisional `PENDING` patch (`EXIT_LOAD=1.25`) -> `FeedbackSelfEvaluator` -> Governance -> re-query returns `1.25%`. |
| **PAS-D2** | **Passive `dissatisfaction_converted` (`feedback_loop`)** | Passive `ResponseFeedback` (`actor_role="system"`, `feedback_text=None`) + follow-up `QueryEvidence` within `3 min` window repeating TER query with `"No that's wrong..."` | `EvidenceEnrichmentService._detect_dissatisfaction` fires >=2 signals -> `entry_route="dissatisfaction_converted"`. |
| **PAS-D3** | **Passive Stale Resync (`v1_stale.docx`)** | Query `v1_stale.docx` chunk (`TER 1.05%`, `source_age_days=45`); timer expires -> `TimeoutProcessor` runs | `entry_route="automatic"`; `C02_SOURCE_CURRENCY` fails (`45d > 7d`) -> `FeedbackSelfEvaluator` -> `action="canonical_source_resync"`, `repair=True, repair_target="vector"` -> `RepairProposal` + `SOURCE_RESYNC_REQUIRED` -> `OutboxProcessor` -> `RESOLVED`. |
| **PAS-D4** | **Passive Cross-Source Conflict (`v1` + `v2`)** | Query retrieves both `v2` (`0.85%`) and `v1_stale` (`1.05%`) chunks | `feedback_loop` Step 3 fires `C07_cross_source` (`HIGH` severity) when `source_version` differs (`v1` vs `v2`) and values differ (`1.05` vs `0.85`). |
| **PAS-D5** | **Passive Clean & Hallucination Guard** | (a) Clean `v2` response + timer expiry; (b) `response_text` states `1.70%` vs `v2` chunk `0.85%` | (a) `VALIDATED`, `repair=False`, `resolved`; (b) `C03_NUMERIC_ACCURACY` fails -> `action="purge_cache_and_alert"`, **`repair=False`** (canonical Neo4j/FAISS untouched). |

---

## 4. DOCX-Specific Edge Cases Checklist

1. **Tables Attached to Wrong Section (`DocxParser` Limitation)**: Because `DocxParser` loops over all paragraphs before looping over all tables (`docx.py:47-65`), any table placed mid-document is silently moved into the *last* `Heading` section. Avoid multi-metric tables in `v2.docx`—use one `Heading 1` + one paragraph per metric.
2. **Heading Style vs. Bold Text**: Normal bold paragraphs do not split chunks in `DocxParser`; always use `doc.add_heading(..., level=1)` (style name `"Heading 1"`).
3. **`Exit Load` Numeric Ordering**: Put `1.00%` before `365 days` in the sentence so `feedback_loop._extract_numeric()` captures `1.00`, not `365`.
4. **Comma-Free Amounts (`₹4500 Cr`, `₹5000`)**: Keep `4500` and `5000` without thousands commas so `feedback_loop._extract_numeric()` (`\b(\d+(?:\.\d+)?)\s*%?`) extracts `4500`/`5000` cleanly rather than truncating at a comma.
5. **Naive UTC `datetime` for `core_properties.modified`**: In `python-docx`, pass `datetime.now(timezone.utc).replace(tzinfo=None)` (naive UTC) to `doc.core_properties.modified` and `doc.core_properties.created` to avoid timezone serialization issues across `python-docx` versions.
6. **`core_properties.version` / `modified` Gap in `DocxParser`**: Until `DocxParser` maps `core_properties.version` -> `source_version` and `core_properties.modified` -> `source_updated_at` (and `IngestionPipeline` forwards them to `index_chunks`), raw `/api/ingest/file` will leave `C02_SOURCE_CURRENCY` as `INCONCLUSIVE` on `v1_stale.docx`. Include an explicit test assertion for this gap.
