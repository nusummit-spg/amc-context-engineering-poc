# Synthetic Email (.eml) Circular Fixtures & Ingestion Test Design (Active & Passive Repair Pipeline)

Modeled on [repair_pipeline_test_design.md](file:///C:/Users/MugdhaMakrandThoke/.gemini/antigravity/brain/faec6849-8ce6-4f5c-9382-a644ce02746a/repair_pipeline_test_design.md), this document covers the workspace `.eml` audit, `EmlParser` / ingestion behavior, RFC-5322 `.eml` fixture specifications (`v2` current + `v1_stale` 45 days old), `fixtures_manifest.json` updates, Active/Passive repair scenarios, and edge cases.

---

## 1. Workspace `.eml` Audit & `EmlParser` Inspection Findings

### 1.1 Existing Workspace `.eml` Files (`backend/data/source_docs/emails/`)
Five `.eml` files exist in `backend/data/source_docs/emails/`:
- `EMAIL_PPFAS_Mutual_Fund_Outreach_April_2026.eml` (10,706 bytes)
- `EMAIL_PPFAS_Mutual_Fund_Outreach_May_2026.eml` (11,019 bytes)
- `EMAIL_PPFAS_Mutual_Fund_Outreach_June_2026.eml` (10,447 bytes)
- `EMAIL_PPFAS_Mutual_Fund_Outreach_July_2026.eml` (10,819 bytes)
- `EMAIL_PPFAS_Mutual_Fund_Outreach_September_2026.eml` (10,041 bytes — smallest/cleanest of the five)

**Why existing `.eml` files cannot be used verbatim without cleanup/generation**:
- All five are scraped PPFAS website newsletters containing ~300+ lines of navigation boilerplate (`Skip to main content`, multilingual links), quoted-printable soft line wraps, multiple competing numbers in the same body (`2026`, `14.6 lakh crore`, `15-20%`, SEBI Reg No `MF/069/11/01`), and **no ISIN or structured TER/NAV/Exit Load circular metrics**.
- **Recommended Strategy**: Generate two clean RFC-5322 `.eml` circulars via Python's `email.message.EmailMessage` (either using `NuSummit Horizon Flexi Cap Fund` / `INF999K01T01` for consistency with the PDF/DOCX fixtures and collision-free testing, or deriving a sanitized circular from `EMAIL_PPFAS_Mutual_Fund_Outreach_September_2026.eml` stripped of web boilerplate—noting clearly below how each maps to the constraints).

### 1.2 `EmlParser` & Ingestion Pipeline Findings (`backend/app/ingestion/`)
Inspecting [email.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/email.py#L18-L118), [__init__.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/__init__.py#L20-L32), `chunker.py`, `pipeline.py`, and `pii.py`:

1. **`.eml` Ingestion Is Registered**: `build_registry()` registers `EmlParser()` for `.eml` (`DocType = DocumentType.EMAIL`). `EmlParser.parse()` reads binary RFC-5322 files using `email.message_from_binary_file(..., policy=email.policy.default)` and extracts `From`, `To`, `Subject`, `Date`, plus `get_body(preferencelist=("plain", "html"))`.
2. **Thread-Only Section Splitting (`_THREAD_SPLIT_RE`, `email.py:19-35`)**:
   - `EmlParser` does **not** split sections on `#` markdown headings or uppercase titles!
   - `_split_thread(body)` splits the body into `Section` objects **only** on:
     - `^-{3,}\s*Original Message\s*-{3,}$`
     - `^On .{5,120} wrote:$`
     - `^From:\s.+$`
   - **Critical Design Rule**: To guarantee **one numeric metric per body section** after `EmlParser` + `chunk_document()` (without `chunk_document` merging multiple metrics into one ~400-token chunk), separate each metric section using `--- Original Message ---` thread-reply markers (or keep 1 primary metric per thread message block).
3. **`Date` Header vs. `Chunk` & Vector Payload Metadata Gap**:
   - `EmlParser` captures `Date` into `Document.metadata["date"]` (`email.py:66, 114`), which is better than `PdfParser`/`DocxParser`.
   - **Gap**: `chunk_document()` copies `**section.metadata` (`{"thread_position": i}`)—not `Document.metadata`—onto `Chunk.metadata`, and `IngestionPipeline.ingest_file()` (`pipeline.py:311-321`) does not forward `document.metadata["date"]` as `source_updated_at` / `source_age_days` or `X-Source-Version` as `source_version` to `vector.index_chunks()`.
4. **`PiiScrubber` Email Address Masking (`pii.py:68-85`)**:
   - Any email address inside the *body* text (e.g., `On ... <desk@nusummit.com> wrote:`) will have its local part rewritten to `[EMAIL-REDACTED]@nusummit.com`. Avoid placing personal/unwhitelisted emails inside thread separator lines—use `--- Original Message ---` instead of `On ... <addr> wrote:` so chunks stay clean.
5. **Subject & Body First-Number Determinism**:
   - `chunk_document()` prepends `[{document.title} — {section.title}]\n`, where `document.title = headers.get("subject") or path.stem` and `section.title = headers.get("subject")` (for `i == 0`) or `f"Message {i + 1}"` (for `i > 0`).
   - **Numeric Trap**: For `i == 0`, `section.title` equals `Subject`! If `Subject` contains a year like `2026` or `1`, `feedback_loop._extract_numeric()` will extract `2026` before the metric in Section 1! Keep `Subject` **free of standalone digits** (e.g., `NuSummit Horizon Flexi Cap Fund Regulatory and TER Circular`), and for `i > 0`, note that `"Message 2"` contains standalone `"2"`! So put the primary metric of `v2` in `Message 1` (`i == 0`, `section.title == Subject` without digits) or test/note the `"Message {i + 1}"` prefix effect in `EmlParser`!

---

## 2. Specification for the Two Synthetic `.eml` Fixtures

### Target Output Paths
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v2.eml` *(or sanitized `ppfas_outreach_circular_v2.eml` if strictly mirroring existing PPFAS entity)*
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v1_stale.eml`
- `backend/tests/fixtures/docs/fixtures_manifest.json` *(append `.eml` entries while preserving existing entries)*
- Generator script recommendation: `backend/tests/fixtures/generate_synthetic_emails.py` using Python's `email.message.EmailMessage` and `email.utils.format_datetime`.

### 2.1 `.eml` 1: `nusummit_horizon_flexi_cap_v2.eml` (Current Circular, `v2`)

**RFC-5322 Headers**:
- `Subject`: `NuSummit Horizon Flexi Cap Fund Regulatory and Factsheet Circular` *(digit-free so chunk header has no numbers)*
- `From`: `NuSummit Compliance Desk <compliance@nusummit.com>`
- `To`: `Institutional Unitholders <investors@nusummit.com>`
- `Date`: `format_datetime(datetime.now(timezone.utc))` *(RFC-5322 current UTC)*
- `Message-ID`: `<nusummit-flexicap-circular-v2@amc.nusummit.com>`
- `X-Sender-AMC`: `NuSummit Asset Management Pvt. Ltd.`
- `X-Regulatory-SEBI-Reg-No`: `MF/099/24/01`
- `X-Source-Version`: `v2`
- `Content-Type`: `text/plain; charset="utf-8"`

**Plain-Text Body Structure (Using `--- Original Message ---` for `EmlParser._split_thread`, 1 numeric metric per section, `SEBI`/`AMFI` compliance text)**:
- **Thread Part 0 (Primary TER & Compliance Notice — `section.title` = digit-free Subject)**:
  ```text
  Circular Notice for NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), managed by NuSummit Asset Management Pvt. Ltd.
  For Direct Plan unitholders, the current Total Expense Ratio (TER) is 0.85% per annum.
  ```
- **`--- Original Message ---` (Thread Part 1 — NAV Update)**:
  ```text
  Update on Net Asset Value (NAV) for NuSummit Horizon Flexi Cap Fund (INF999K01T01): the applicable NAV is ₹142.50 per unit.
  ```
- **`--- Original Message ---` (Thread Part 2 — Exit Load Update)**:
  ```text
  Exit Load terms for NuSummit Horizon Flexi Cap Fund (INF999K01T01): an Exit Load of 1.00% applies on redemptions within 365 days of allotment.
  ```
- **`--- Original Message ---` (Thread Part 3 — SEBI & AMFI Regulatory Compliance Clause for `C05`)**:
  ```text
  SEBI and AMFI Regulatory Disclosure for NuSummit Horizon Flexi Cap Fund (INF999K01T01): pursuant to SEBI Master Circular and AMFI categorization norms, the scheme must maintain at least 65% equity allocation across market capitalizations. Any breach of this mandatory statutory threshold requires immediate regulatory compliance reporting.
  ```

*(Note: Keep `Thread Part 0` as the single-metric TER section so `section.title` is the digit-free `Subject`, and document in Edge Cases how `Message 2`/`Message 3` in `EmlParser` line 52 interacts with `_extract_numeric()`.)*

### 2.2 `.eml` 2: `nusummit_horizon_flexi_cap_v1_stale.eml` (Superseded Circular, `v1_stale`)

**RFC-5322 Headers**:
- `Subject`: `NuSummit Horizon Flexi Cap Fund Superseded TER Circular`
- `From`: `NuSummit Compliance Desk <compliance@nusummit.com>`
- `To`: `Institutional Unitholders <investors@nusummit.com>`
- `Date`: `format_datetime(datetime.now(timezone.utc) - timedelta(days=45))` *(RFC-5322 45 days ago)*
- `Message-ID`: `<nusummit-flexicap-circular-v1@amc.nusummit.com>`
- `X-Sender-AMC`: `NuSummit Asset Management Pvt. Ltd.`
- `X-Source-Version`: `v1`
- `Content-Type`: `text/plain; charset="utf-8"`

**Plain-Text Body**:
```text
Superseded Circular Notice for NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), managed by NuSummit Asset Management Pvt. Ltd.
For Direct Plan unitholders, the historical Total Expense Ratio (TER) was 1.05% per annum.

--- Original Message ---
SEBI and AMFI Regulatory Disclosure for NuSummit Horizon Flexi Cap Fund (INF999K01T01): minimum statutory equity allocation under SEBI categorization guidelines is 65%.
```

---

## 3. `backend/tests/fixtures/docs/fixtures_manifest.json` Append Spec

Append (never overwrite existing entries) a `"fixtures"` or format-keyed list entry for each `.eml` file:

```json
{
  "eml_fixtures": [
    {
      "filename": "nusummit_horizon_flexi_cap_v2.eml",
      "doc_type": "email",
      "source_version": "v2",
      "source_age_days": 0,
      "date_header_offset_days": 0,
      "entity_name": "NuSummit Horizon Flexi Cap Fund",
      "isin": "INF999K01T01",
      "amc": "NuSummit Asset Management Pvt. Ltd.",
      "metrics": {
        "TER": "0.85%",
        "NAV": "₹142.50",
        "EXIT_LOAD": "1.00%",
        "EQUITY_ALLOCATION": "65%"
      },
      "compliance_keywords": ["SEBI", "AMFI", "regulatory", "mandatory", "breach"]
    },
    {
      "filename": "nusummit_horizon_flexi_cap_v1_stale.eml",
      "doc_type": "email",
      "source_version": "v1",
      "source_age_days": 45,
      "date_header_offset_days": -45,
      "entity_name": "NuSummit Horizon Flexi Cap Fund",
      "isin": "INF999K01T01",
      "amc": "NuSummit Asset Management Pvt. Ltd.",
      "metrics": {
        "TER": "1.05%",
        "EQUITY_ALLOCATION": "65%"
      },
      "compliance_keywords": ["SEBI", "AMFI", "regulatory", "statutory"]
    }
  ]
}
```

---

## 4. Test Scenarios & Edge Cases Matrix

### 4.1 `.eml` Parsing & Ingestion Scenarios

| ID | Scenario | Input / Action | Expected Result |
|---|---|---|---|
| **EML-01** | **RFC-5322 Header & Thread Unwinding** | Parse both `.eml` files with `EmlParser.parse()` | `doc_type == DocumentType.EMAIL`; `metadata["date"]` matches current UTC (`v2`) and today - 45d (`v1_stale`); `_split_thread` produces 4 sections (`v2`) and 2 sections (`v1_stale`). |
| **EML-02** | **Single-Metric Section Isolation** | Run `EmlParser.parse()` -> `chunk_document()` on `v2.eml` & `v1_stale.eml` | Part 0 of `v2.eml` yields `TER = 0.85%`; Part 0 of `v1_stale.eml` yields `TER = 1.05%` as first numeric token. |
| **EML-03** | **Metadata Propagation Gap (`/api/ingest/file`)** | Ingest both `.eml` files via `POST /api/ingest/file` (`AMC_VERIFIED_SERVING_MODE=off`) | Verifies `EmlParser` populates `Document.metadata["date"]`, and flags whether `IngestionPipeline` forwards `date` -> `source_updated_at` and `X-Source-Version` -> `source_version` to vector payloads. |
| **EML-04** | **`PiiScrubber` Header vs. Body Check** | Scrub `EmlParser` chunks via `PiiScrubber.scrub()` | `INF999K01T01` and `NuSummit Horizon Flexi Cap Fund` remain unredacted; `From`/`To` headers stay intact in `Document.metadata`/`author`. |
| **EML-05** | **Manifest Integrity** | Validate `backend/tests/fixtures/docs/fixtures_manifest.json` | JSON valid; both `.eml` entries appended without clobbering existing PDF/DOCX entries. |

### 4.2 Active & Passive Repair Pipeline Scenarios

| ID | Scenario | Trigger & Condition | Expected Outcome |
|---|---|---|---|
| **ACT-E1** | **Active TER Correction (`v2.eml`)** | Query `v2.eml` TER (`0.85%`) via `/api/chat`; submit `POST /api/feedback` (`F02`, `"TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%"`) | `C04_structured_correction` -> `KNOWLEDGE` (`0.90`) -> `repair=True, repair_target="graph"` -> 4-eyes approval -> `ACTIVE` -> re-query reflects `1.15%`. |
| **ACT-E2** | **Active SEBI/AMFI Compliance Escalation (`C05`)** | Submit feedback referencing the SEBI/AMFI 65% equity allocation clause in Thread Part 3 | `C05_compliance_jurisdiction` fires -> `severity="critical"`, `root_cause="compliance"`, `repair=True, repair_target="graph"`. |
| **PAS-E1** | **Passive Follow-Up (`passive_followup`)** | Turn 1 `/api/chat`: ask TER (`0.85%`); Turn 2 same session: `"No, that's wrong and inaccurate! The TER for NuSummit Horizon Flexi Cap Fund should be 1.10%, not 0.85%."` | Timer cancelled -> `DissatisfactionDetector` -> `F08` + `auto_correction_detected` -> provisional `PENDING` patch -> Governance -> re-query returns `1.10%`. |
| **PAS-E2** | **Passive Stale Resync (`v1_stale.eml`)** | Query `v1_stale.eml` (`Date` = 45 days ago, `TER 1.05%`); timer expires -> `TimeoutProcessor` | `entry_route="automatic"`; `C02_SOURCE_CURRENCY` fails (`45d > 7d`) -> `canonical_source_resync` (`repair=True, repair_target="vector"`) -> `RepairProposal` + `SOURCE_RESYNC_REQUIRED` -> `OutboxProcessor` -> `RESOLVED`. |
| **PAS-E3** | **Passive Cross-Source Conflict (`v1` + `v2`)** | Query pulls both `v2.eml` (`0.85%`) and `v1_stale.eml` (`1.05%`) | `feedback_loop` Step 3 fires `C07_cross_source` (`HIGH` severity) when `source_version` differs (`v1` vs `v2`). |
| **PAS-E4** | **Passive Clean & Runtime Hallucination Guard** | Clean `v2.eml` response vs. `1.70%` hallucinated response | Clean -> `VALIDATED`, `repair=False`, `resolved`; Hallucinated -> `C03_NUMERIC_ACCURACY` fail -> `purge_cache_and_alert`, `repair=False`. |

---

## 5. `.eml`-Specific Edge Cases Checklist

1. **Thread-Separator Trap (`EmlParser._THREAD_SPLIT_RE`)**: Markdown `#` or uppercase headings do **not** split `.eml` sections. Only `--- Original Message ---`, `On ... wrote:`, or `^From:\s` split sections (`email.py:19-35`). Use `--- Original Message ---` cleanly between sections.
2. **`Message {i + 1}` Header Number Trap**: For thread parts `i >= 1`, `EmlParser` sets `section.title = f"Message {i + 1}"` (`email.py:52`). Because `chunk_document()` prepends `[{title} — Message 2]\n`, `feedback_loop._extract_numeric()` will extract **`2`** from `"Message 2"` before any body number in `i >= 1` chunks! Put primary TER (`0.85%` / `1.05%`) in `i == 0` (whose `section.title` is the digit-free `Subject`), and flag `Message {i + 1}` as a known `EmlParser` + `feedback_loop` interaction edge case for `i >= 1` sections.
3. **Body Email Redaction (`PiiScrubber`)**: `PiiScrubber` masks any email address in the email *body* (`[EMAIL-REDACTED]@domain`), though `From`/`To` headers are safe. Never put email addresses inside body quote lines (`On ... <user@domain> wrote:`).
4. **Quoted-Printable Line Wrapping**: Existing `backend/data/source_docs/emails/*.eml` files use `Content-Transfer-Encoding: quoted-printable`, which wraps lines at 76 chars (`=`) and breaks regexes if viewed raw; `EmlParser` decodes via `email.policy.default`, and generating clean `utf-8` 8-bit/plain bodies avoids wrapping artifacts.
5. **RFC-5322 `Date` Header Not Propagated to `Chunk` / FAISS**: Even though `EmlParser` extracts `Date` into `Document.metadata["date"]`, `IngestionPipeline` does not yet pass `source_updated_at` / `source_age_days` to `vector.index_chunks()`, so `C02_SOURCE_CURRENCY` will be `INCONCLUSIVE` on raw `/api/ingest/file` unless `IngestionPipeline` parses `document.metadata["date"]`.
