# Synthetic Plain-Text (.txt) Scheme Fixtures & Ingestion Test Design (Active & Passive Repair Pipeline)

Modeled on [repair_pipeline_test_design.md](file:///C:/Users/MugdhaMakrandThoke/.gemini/antigravity/brain/faec6849-8ce6-4f5c-9382-a644ce02746a/repair_pipeline_test_design.md), this document covers the workspace `.txt` audit, `PlainTextParser` / ingestion behavior, plain-text `.txt` fixture specifications (`v2` current + `v1_stale` 45 days old, zero Markdown syntax), `fixtures_manifest.json` updates, Active/Passive repair scenarios, and edge cases.

---

## 1. Workspace `.txt` Audit & `PlainTextParser` Inspection Findings

### 1.1 Existing Workspace `.txt` Files (`backend/data/`)
Six `.txt` files were found under `backend/data/`:
- `backend/data/source_docs/text/AMFI_Official_NAV_All_Mutual_Funds_Daily.txt` (1,525,353 bytes) — 18,182-line semicolon-delimited AMFI daily NAV dump (NAV only, no TER/AUM/Exit Load/SEBI threshold, thousands of competing numbers).
- `backend/data/source_docs/text/HDFC_AMC_Corporate_Profile_and_Financial_Performance.txt` (13,292 bytes) — corporate AMC equity profile (`HDFCAMC`, PE Ratio, ROE), not a scheme factsheet.
- `backend/data/source_docs/text/Nippon_Life_India_AMC_Financial_and_Operational_Review.txt` (13,064 bytes) — corporate AMC profile, not a scheme document.
- `backend/data/source_docs/text/UTI_AMC_Corporate_Governance_and_AUM_Performance.txt` (12,462 bytes) — corporate AMC profile, not a scheme document.
- `backend/data/source_docs/text/SEBI_Official_Categorization_and_Rationalization_Circular.txt` (4,817 bytes) — regulatory circular (`October 06, 2017`) across multiple scheme categories without a scheme ISIN, TER, NAV, AUM, or Exit Load.
- `backend/data/uploads/sample_circular.txt` (26 bytes) — single-line placeholder (`SEBI circular test payload`).

**Conclusion**: None of the existing `.txt` files is a clean single-scheme document satisfying isolated single-metric blocks (TER, NAV, AUM, Exit Load, SEBI/AMFI threshold) with an ISIN. Therefore, follow the fallback branch: **create two clean plain-text `.txt` files** (no Markdown syntax) for `NuSummit Horizon Flexi Cap Fund` (`INF999K01T01`), matching `CorrectionExtractor._FUND_NAME_REGEX` and `_ISIN_REGEX`.

### 1.2 `PlainTextParser` & Ingestion Findings (`backend/app/ingestion/parsers/text.py`)
Inspecting [text.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/text.py#L59-L83), `chunker.py`, and `pipeline.py`:

1. **Blank-Line Paragraph Splitting (`re.split(r"\n\s*\n", text)`)**:
   - `PlainTextParser.parse()` splits `.txt` files into `Section` objects strictly on **blank lines** (`\n\s*\n`), leaving `Section.title = None` (`text.py:73-76`).
   - **Critical Design Rule**: Keep each **labeled block contiguous (single `\n` between the block label and its body line)** and separate blocks with **one blank line (`\n\n`)**. If you put a blank line between a label and its sentence, `PlainTextParser` splits the label and the metric into two separate `Section` chunks!
2. **Header Prefix Is Digit-Free (`document.title` only)**:
   - `PlainTextParser` sets `title = path.stem.replace("_", " ")` and leaves `Section.title = None`.
   - `chunk_document()` prepends `[nusummit horizon flexi cap v2]\n` (or `[nusummit horizon flexi cap v1 stale]\n`). Because `v2` / `v1` are alphanumeric tokens without a word boundary before the digit, `feedback_loop._extract_numeric()` does **not** match them.
   - Keep all block labels **digit-free** (e.g., `DIRECT PLAN TER:` instead of `Block 1 - TER:`) so `_extract_numeric()` captures the metric value as the first number in each chunk.
3. **Plain Text Only (No Markdown)**:
   - Do not use `#`, `**`, backticks, or Markdown tables—use clean uppercase/colon plain-text labels (`LABEL:` + single newline + metric sentence).
4. **Metadata Propagation Gap (`source_version`, `As Of Date`)**:
   - `PlainTextParser.parse()` does not populate `Document.metadata` (`{}` by default), and `IngestionPipeline.ingest_file()` (`pipeline.py:311-321`) does not parse `Source Version:` or `As Of Date:` lines onto `source_version`, `source_updated_at`, or `source_age_days` in vector payloads.

---

## 2. Specification for the Two Synthetic `.txt` Fixtures

### Target Output Paths
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v2.txt`
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v1_stale.txt`
- `backend/tests/fixtures/docs/fixtures_manifest.json` *(append `.txt` entries without overwriting existing entries)*

### 2.1 File 1: `nusummit_horizon_flexi_cap_v2.txt` (Current Scheme Document, `v2`)

*(Each block is separated by `\n\n`, with no blank lines inside a block, no Markdown syntax, and one primary metric per metric block.)*

```text
SCHEME METADATA AND IDENTIFIERS:
Entity: NuSummit Horizon Flexi Cap Fund
ISIN: INF999K01T01
AMC: NuSummit Asset Management Pvt. Ltd.
Benchmark: NIFTY 500 TRI
Source Version: v2
As Of Date: <TODAY_UTC_YYYY-MM-DD>

DIRECT PLAN TER:
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Direct Plan Total Expense Ratio (TER) is 0.85% per annum.

NET ASSET VALUE (NAV):
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the current Net Asset Value (NAV) is ₹142.50 per unit.

ASSETS UNDER MANAGEMENT (AUM):
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Assets Under Management (AUM) stand at ₹4500 Cr.

EXIT LOAD DETAILS:
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Exit Load is 1.00% if redeemed or switched out within 365 days from allotment.

MINIMUM INVESTMENT:
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the minimum lump-sum investment is ₹5000.

SEBI AND AMFI REGULATORY THRESHOLD:
In accordance with SEBI Master Circular and AMFI compliance guidelines, NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01) must maintain a minimum statutory equity allocation of 65% across market capitalizations. Any breach of this mandatory regulatory threshold requires compliance reporting.
```

### 2.2 File 2: `nusummit_horizon_flexi_cap_v1_stale.txt` (Superseded Scheme Document, `v1_stale`)

```text
SCHEME METADATA AND IDENTIFIERS:
Entity: NuSummit Horizon Flexi Cap Fund
ISIN: INF999K01T01
AMC: NuSummit Asset Management Pvt. Ltd.
Benchmark: NIFTY 500 TRI
Source Version: v1
As Of Date: <TODAY_MINUS_45D_YYYY-MM-DD>

HISTORICAL DIRECT PLAN TER:
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the historical Direct Plan Total Expense Ratio (TER) was 1.05% per annum.

SEBI AND AMFI REGULATORY THRESHOLD:
Under SEBI and AMFI compliance guidelines, NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01) maintains a minimum statutory equity allocation of 65% of total assets.
```

---

## 3. `backend/tests/fixtures/docs/fixtures_manifest.json` Append Spec

Append a `"txt_fixtures"` array (or add to a unified `"fixtures"` list) without altering existing PDF/DOCX/EML entries:

```json
{
  "txt_fixtures": [
    {
      "filename": "nusummit_horizon_flexi_cap_v2.txt",
      "doc_type": "text",
      "source_version": "v2",
      "source_age_days": 0,
      "as_of_date_offset_days": 0,
      "entity_name": "NuSummit Horizon Flexi Cap Fund",
      "isin": "INF999K01T01",
      "amc": "NuSummit Asset Management Pvt. Ltd.",
      "metrics": {
        "TER": "0.85%",
        "NAV": "₹142.50",
        "AUM": "₹4500 Cr",
        "EXIT_LOAD": "1.00%",
        "MINIMUM_INVESTMENT": "₹5000",
        "EQUITY_ALLOCATION": "65%"
      },
      "compliance_keywords": ["SEBI", "AMFI", "mandatory", "regulatory", "breach"]
    },
    {
      "filename": "nusummit_horizon_flexi_cap_v1_stale.txt",
      "doc_type": "text",
      "source_version": "v1",
      "source_age_days": 45,
      "as_of_date_offset_days": -45,
      "entity_name": "NuSummit Horizon Flexi Cap Fund",
      "isin": "INF999K01T01",
      "amc": "NuSummit Asset Management Pvt. Ltd.",
      "metrics": {
        "TER": "1.05%",
        "EQUITY_ALLOCATION": "65%"
      },
      "compliance_keywords": ["SEBI", "AMFI", "statutory"]
    }
  ]
}
```

---

## 4. Test Scenarios & Edge Cases Matrix

### 4.1 `.txt` Parsing, Chunking & Ingestion Scenarios

| ID | Scenario | Input / Action | Expected Result |
|---|---|---|---|
| **TXT-01** | **Blank-Line Block Isolation (`PlainTextParser`)** | Parse `v2.txt` with `PlainTextParser.parse()` -> `chunk_document()` | `doc_type == DocumentType.TEXT`; 7 sections/chunks produced (1 metadata block + 6 metric blocks); no label split from its metric sentence. |
| **TXT-02** | **First-Number Determinism (`C03`/`C06`/`C07`)** | Run `feedback_loop._extract_numeric()` on each metric chunk of `v2.txt` & `v1_stale.txt` | Extracts exact `0.85`, `142.50`, `4500`, `1.00`, `5000`, `65` (`v2`) and `1.05`, `65` (`v1_stale`). |
| **TXT-03** | **Zero Markdown & UTF-8 `₹` Preservation** | Inspect raw file bytes and parsed chunks | Zero `#`, `**`, or Markdown table syntax; UTF-8 `₹142.50`, `₹4500 Cr`, `₹5000` preserved cleanly. |
| **TXT-04** | **Ingestion & Metadata Gap Check (`/api/ingest/file`)** | Ingest both `.txt` files via `POST /api/ingest/file` (`AMC_VERIFIED_SERVING_MODE=off`) | Confirms `PlainTextParser` + `IngestionPipeline` index all chunks in FAISS; flags whether `Source Version:` and `As Of Date:` are propagated to `source_version` / `source_updated_at` / `source_age_days`. |
| **TXT-05** | **Manifest Append & `PiiScrubber` Check** | Validate `fixtures_manifest.json` and run `PiiScrubber.scrub()` | Both `.txt` entries present alongside prior entries; `INF999K01T01` not masked (`was_modified == False`). |

### 4.2 Active & Passive Repair Pipeline Scenarios

| ID | Scenario | Trigger & Condition | Expected Outcome |
|---|---|---|---|
| **ACT-T1** | **Active TER Correction (`v2.txt` -> 4-Eyes -> Promotion)** | Query `v2.txt` TER (`0.85%`) via `/api/chat`; submit `POST /api/feedback` (`F02`, `"TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%"`) | `C04_structured_correction` -> `KNOWLEDGE` (`0.90`) -> `repair=True, repair_target="graph"` -> 4-eyes approval -> `ACTIVE` -> re-query returns `1.15%`. |
| **ACT-T2** | **Active NAV Small Delta (Auto-Approve Gate)** | Assert `NAV = ₹146.00` (2.46% delta <= 10% -> `LOW` risk) with `VALIDATED` + `conf > 0.98` | `is_auto_approve_eligible() == True`; auto-approved & activated (`hands_free_auto_repair`). |
| **ACT-T3** | **Active SEBI/AMFI Regulatory Breach (`C05`)** | Feedback flagging `SEBI` / `AMFI` 65% equity allocation breach | `C05_compliance_jurisdiction` -> `severity="critical"`, `root_cause="compliance"`, `repair=True, repair_target="graph"`. |
| **PAS-T1** | **Passive Follow-Up (`passive_followup`)** | Turn 1 `/api/chat`: ask Exit Load (`1.00%`); Turn 2 same session: `"No, that's wrong and inaccurate! The Exit Load for NuSummit Horizon Flexi Cap Fund should be 1.25%, not 1.00%."` | Timer cancelled -> `DissatisfactionDetector` -> `F08` + `auto_correction_detected` -> provisional `PENDING` patch -> Governance -> re-query returns `1.25%`. |
| **PAS-T2** | **Passive Stale Resync (`v1_stale.txt`)** | Query `v1_stale.txt` (`As Of Date` = 45 days ago, `TER 1.05%`); timer expires -> `TimeoutProcessor` | `entry_route="automatic"`; `C02_SOURCE_CURRENCY` fails (`45d > 7d`) -> `canonical_source_resync` (`repair=True, repair_target="vector"`) -> `RepairProposal` + `SOURCE_RESYNC_REQUIRED` -> `OutboxProcessor` -> `RESOLVED`. |
| **PAS-T3** | **Passive Cross-Source (`C07`) & Cardinality (`C06`)** | Query retrieves `v2.txt` (`0.85%`) and `v1_stale.txt` (`1.05%`) together | `C07_cross_source` (`HIGH`) fires when `source_version` differs (`v1` vs `v2`); `C06_cardinality` (`MEDIUM`) fires if response states single value while chunks contain `{0.85, 1.05}`. |
| **PAS-T4** | **Passive Clean & Hallucination Guard** | Clean `v2.txt` turn vs. `1.70%` hallucinated response | Clean -> `VALIDATED`, `repair=False`, `resolved`; Hallucinated -> `C03_NUMERIC_ACCURACY` fail -> `purge_cache_and_alert`, `repair=False`. |

---

## 5. `.txt`-Specific Edge Cases Checklist

1. **Blank Line Between Label and Value**: `PlainTextParser` splits on `\n\s*\n`. Never insert an empty line between `DIRECT PLAN TER:` and `For NuSummit Horizon Flexi Cap Fund...`, or the label and value will end up in separate chunks.
2. **CRLF vs. LF Line Endings on Windows**: Ensure `\n\s*\n` splits properly even with `\r\n`, or write `.txt` files with `newline="\n"` (UTF-8) so `re.split(r"\n\s*\n", text)` behaves identically across Windows and Linux containers.
3. **No Commas in `₹4500 Cr` / `₹5000`**: Keeps `feedback_loop._extract_numeric()` aligned with `DeterministicRuleEngine` (avoids `4,500` parsing as `4`).
4. **`1.00%` Before `365 days` in `EXIT LOAD DETAILS`**: Ensures first-number extraction reads `1.00` instead of `365`.
5. **Plain-Text Metadata Not Parsed Automatically**: `PlainTextParser` does not extract `Source Version:` or `As Of Date:` into `Document.metadata` or vector payloads; raw `/api/ingest/file` will leave `C02_SOURCE_CURRENCY = INCONCLUSIVE` until `PlainTextParser`/`IngestionPipeline` parse those fields (or tests inject them).
6. **`SEBI_Official_Categorization_and_Rationalization_Circular.txt` vs. New Fixtures**: While `SEBI_Official_Categorization_and_Rationalization_Circular.txt` is clean regulatory prose, it lacks an AMC fund entity/ISIN and TER/NAV/AUM/Exit Load metrics—making dedicated `nusummit_horizon_flexi_cap_v2.txt` and `nusummit_horizon_flexi_cap_v1_stale.txt` fixtures necessary.
