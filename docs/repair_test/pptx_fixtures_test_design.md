# Synthetic PowerPoint (.pptx) Fund Deck Fixtures & Ingestion Test Design (Active & Passive Repair Pipeline)

Modeled on [repair_pipeline_test_design.md](file:///C:/Users/MugdhaMakrandThoke/.gemini/antigravity/brain/faec6849-8ce6-4f5c-9382-a644ce02746a/repair_pipeline_test_design.md), this document covers the workspace `.pptx` audit, `PptxParser` / ingestion behavior, `.pptx` fixture specifications (`v2` 5-slide factsheet + `v1_stale` 2-slide addendum) using `python-pptx`, `fixtures_manifest.json` updates, Active/Passive repair scenarios, and edge cases.

---

## 1. Workspace `.pptx` Audit & `PptxParser` Inspection Findings

### 1.1 Existing Workspace `.pptx` Files (`backend/data/source_docs/pptx/`)
Five `.pptx` files exist in `backend/data/source_docs/pptx/`:
- `Aditya_Birla_Sun_Life_AMC_Quarterly_Presentation.pptx` (38,310 bytes, 3 slides) — corporate AMC quarterly snapshot.
- `HDFC_AMC_Investor_Presentation_Q2.pptx` (43,160 bytes, 5 slides) — corporate AMC shareholder/earnings deck (`INR 643.1 Crores`, `240+ branches`, `85,000+ MFD`).
- `Nippon_Life_India_AMC_Investor_Deck.pptx` (40,694 bytes, 4 slides) — corporate AMC overview (`4.5 lakh` SIPs).
- `SEBI_Mutual_Funds_Regulatory_Architecture_Deck.pptx` (40,795 bytes, 4 slides) — SEBI regulatory framework deck (`10%` single-issuer limit).
- `UTI_AMC_Shareholder_Presentation.pptx` (40,627 bytes, 4 slides) — corporate shareholder presentation (`45 basis points`).

**Conclusion**: All five workspace decks are corporate AMC/regulatory investor presentations—none is a single-scheme factsheet with an ISIN and one isolated metric per slide (`TER`, `NAV`, `AUM`, `Exit Load`, `SEBI/AMFI`). Therefore, follow the generation branch: **generate 2 clean `.pptx` decks** (`v2` 5-slide factsheet + `v1_stale` 2-slide addendum) using `python-pptx` for `NuSummit Horizon Flexi Cap Fund` (`INF999K01T01`), matching `CorrectionExtractor._FUND_NAME_REGEX` and `_ISIN_REGEX`.

### 1.2 `PptxParser` & Ingestion Findings (`backend/app/ingestion/parsers/pptx.py`)
Inspecting [pptx.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/ingestion/parsers/pptx.py#L20-L66), `chunker.py`, and `pipeline.py`:

1. **One `Section` Per Slide (`pptx.py:32-57`)**:
   - `PptxParser.parse()` creates one `Section` per slide (`metadata={"slide": index}`), extracting `slide.shapes.title` as `Section.title` and concatenating all other `shape.has_text_frame` shapes into `body`, plus `[SPEAKER NOTES]` if present.
   - `chunk_document()` prepends `[{document.title} — {section.title}]\n` to each slide chunk.
2. **Table Shapes Are Ignored (`pptx.py:35-37`)**:
   - `PptxParser` executes `if not shape.has_text_frame: continue` and never checks `shape.has_table`! Any PowerPoint table added via `slide.shapes.add_table(...)` is **silently dropped** during ingestion.
   - **Design Rule**: Place all text, ISINs, and metrics inside **text-frame shapes** (title + content/textbox), never in `.pptx` table shapes.
3. **Slide Title Fallback Trap (`Slide {index}`, `pptx.py:53`)**:
   - If `slide.shapes.title` is missing or blank, `PptxParser` sets `title = f"Slide {index}"`, putting `"Slide 1"`, `"Slide 2"`, etc. into the chunk header—which causes `feedback_loop._extract_numeric()` to capture `1`/`2` before the slide metric!
   - **Design Rule**: Every slide **must** have a non-empty, **digit-free** `slide.shapes.title`.
4. **First-Number Ordering on Slides Containing `As Of Date`**:
   - If `As Of Date: 2026-12-15` appears *above* `0.85%` in a slide body, `feedback_loop._extract_numeric()` captures `2026` before `0.85`. Place the slide's primary metric **first** in the body (immediately below `Entity` + `ISIN`), and place `Benchmark: NIFTY 500 TRI`, `Source Version`, and `As Of Date` **below** the metric.
5. **Metadata Gap (`core_properties`)**:
   - `PptxParser.parse()` sets `Document(title=path.stem.replace("_", " "), metadata={"slide_count": len(sections)})`. It does not read `prs.core_properties.version` or `prs.core_properties.modified`, and `IngestionPipeline` does not populate `source_version` / `source_updated_at` / `source_age_days` on vector payloads.

---

## 2. Specification for the Two Synthetic `.pptx` Decks

### Target Output Paths
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v2.pptx` (5 slides)
- `backend/tests/fixtures/docs/nusummit_horizon_flexi_cap_v1_stale.pptx` (2 slides)
- `backend/tests/fixtures/docs/fixtures_manifest.json` *(append `.pptx` entries)*
- Generator script recommendation: `backend/tests/fixtures/generate_synthetic_pptx.py` using `python-pptx`.

### 2.1 Deck 1: `nusummit_horizon_flexi_cap_v2.pptx` (5-Slide Current Factsheet)

**PPTX `core_properties`**:
- `title`: `"NuSummit Horizon Flexi Cap Fund Factsheet"`
- `author`: `"NuSummit Asset Management Pvt. Ltd."`
- `subject`: `"v2 Factsheet - INF999K01T01"`
- `keywords`: `"NuSummit Horizon Flexi Cap Fund, INF999K01T01, v2, source_age_days=1"`
- `version`: `"v2"`
- `modified`: `datetime.now(timezone.utc).replace(tzinfo=None)`

**Slide-by-Slide Layout (Text Frames Only, Digit-Free Titles, Fund Name + ISIN on Every Slide, Primary Metric First)**:

1. **Slide 1 — Title**: `Direct Plan TER and Scheme Overview`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Direct Plan Total Expense Ratio (TER): 0.85% per annum.`
     - `AMC: NuSummit Asset Management Pvt. Ltd. | Benchmark: NIFTY 500 TRI`
     - `Source Version: v2 | As Of Date: <TODAY_UTC_YYYY-MM-DD>`
2. **Slide 2 — Title**: `Net Asset Value`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Current Net Asset Value (NAV): ₹142.50 per unit.`
     - `Source Version: v2`
3. **Slide 3 — Title**: `Assets Under Management`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Assets Under Management (AUM): ₹4500 Cr.`
     - `Source Version: v2`
4. **Slide 4 — Title**: `Exit Load Details`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Exit Load: 1.00% if redeemed or switched out within 365 days from allotment.`
     - `Source Version: v2`
5. **Slide 5 — Title**: `SEBI and AMFI Compliance Disclosure`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Pursuant to SEBI Master Circular and AMFI Risk-o-Meter compliance rules, the scheme must maintain at least 65% equity allocation across market capitalizations. Any breach of this mandatory statutory threshold requires immediate regulatory compliance reporting.`
     - `Source Version: v2`

*(Keep speaker notes empty on all slides so `[SPEAKER NOTES]` does not inject extra numbers.)*

### 2.2 Deck 2: `nusummit_horizon_flexi_cap_v1_stale.pptx` (2-Slide Superseded Addendum)

**PPTX `core_properties`**:
- `title`: `"NuSummit Horizon Flexi Cap Fund Historical Addendum"`
- `author`: `"NuSummit Asset Management Pvt. Ltd."`
- `subject`: `"v1 Superseded Addendum - INF999K01T01"`
- `keywords`: `"NuSummit Horizon Flexi Cap Fund, INF999K01T01, v1, stale, source_age_days=45"`
- `version`: `"v1"`
- `modified`: `(datetime.now(timezone.utc) - timedelta(days=45)).replace(tzinfo=None)`

**Slide-by-Slide Layout**:

1. **Slide 1 — Title**: `Historical Direct Plan TER`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Historical Direct Plan Total Expense Ratio (TER): 1.05% per annum.`
     - `AMC: NuSummit Asset Management Pvt. Ltd. | Source Version: v1`
     - `As Of Date: <TODAY_MINUS_45D_YYYY-MM-DD>`
2. **Slide 2 — Title**: `SEBI and AMFI Regulatory Threshold`
   - Body:
     - `Fund: NuSummit Horizon Flexi Cap Fund | ISIN: INF999K01T01`
     - `Under SEBI and AMFI compliance guidelines, minimum statutory equity allocation is 65% of total assets.`
     - `Source Version: v1 | As Of Date: <TODAY_MINUS_45D_YYYY-MM-DD>`

---

## 3. `backend/tests/fixtures/docs/fixtures_manifest.json` Update Spec

Append `"pptx_fixtures"` to `backend/tests/fixtures/docs/fixtures_manifest.json` without overwriting existing entries:

```json
{
  "pptx_fixtures": [
    {
      "filename": "nusummit_horizon_flexi_cap_v2.pptx",
      "doc_type": "pptx",
      "slide_count": 5,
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
        "EQUITY_ALLOCATION": "65%"
      },
      "compliance_keywords": ["SEBI", "AMFI", "mandatory", "regulatory", "breach"]
    },
    {
      "filename": "nusummit_horizon_flexi_cap_v1_stale.pptx",
      "doc_type": "pptx",
      "slide_count": 2,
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

### 4.1 `.pptx` Parsing, Slide Chunking & Ingestion Scenarios

| ID | Scenario | Input / Action | Expected Result |
|---|---|---|---|
| **PPTX-01** | **Slide-Level Section Split (`PptxParser`)** | Parse `v2.pptx` (5 slides) & `v1_stale.pptx` (2 slides) | `doc_type == DocumentType.PPTX`; `sections` length is 5 and 2; `metadata["slide"]` is `1..5` and `1..2`; zero `Slide {index}` fallback titles. |
| **PPTX-02** | **Per-Slide Entity + ISIN + Single Metric** | Run `chunk_document()` and `feedback_loop._extract_numeric()` on each slide chunk | Every slide chunk contains `NuSummit Horizon Flexi Cap Fund` + `INF999K01T01`; first numeric token per `v2` slide is `0.85`, `142.50`, `4500`, `1.00`, `65`; `v1_stale` Slide 1 yields `1.05`. |
| **PPTX-03** | **Ingestion & `core_properties` Gap (`/api/ingest/file`)** | Upload both decks via `POST /api/ingest/file` (`AMC_VERIFIED_SERVING_MODE=off`) | Chunks indexed in FAISS; flags that `PptxParser` + `IngestionPipeline` do not propagate `core_properties.version`/`modified` to `source_version` / `source_updated_at` yet. |
| **PPTX-04** | **Manifest & `PiiScrubber` Validation** | Validate `fixtures_manifest.json` and scrub chunks | `pptx_fixtures` appended cleanly; `was_modified == False`. |

### 4.2 Active & Passive Repair Pipeline Scenarios

| ID | Scenario | Trigger & Condition | Expected Outcome |
|---|---|---|---|
| **ACT-P1** | **Active TER Correction (`v2.pptx` Slide 1)** | Query `v2.pptx` TER (`0.85%`) via `/api/chat`; submit `POST /api/feedback` (`F02`, `"TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%"`) | `C04_structured_correction` -> `KNOWLEDGE` (`0.90`) -> `repair=True, repair_target="graph"` -> 4-eyes approval -> `ACTIVE` -> re-query returns `1.15%`. |
| **ACT-P2** | **Active NAV Auto-Approval (`v2.pptx` Slide 2)** | Assert `NAV = ₹146.00` (2.46% delta <= 10% -> `LOW` risk) with `VALIDATED` + `conf > 0.98` | `is_auto_approve_eligible() == True`; auto-approved & activated (`hands_free_auto_repair`). |
| **ACT-P3** | **Active SEBI/AMFI Breach (`v2.pptx` Slide 5)** | Feedback referencing `SEBI` / `AMFI` 65% equity rule breach | `C05_compliance_jurisdiction` -> `severity="critical"`, `root_cause="compliance"`, `repair=True, repair_target="graph"`. |
| **PAS-P1** | **Passive Follow-Up (`passive_followup`)** | Turn 1 `/api/chat`: ask Exit Load (`1.00%`); Turn 2 same session: `"No, that's wrong and inaccurate! The Exit Load for NuSummit Horizon Flexi Cap Fund should be 1.25%, not 1.00%."` | Timer cancelled -> `DissatisfactionDetector` -> `F08` + `auto_correction_detected` -> provisional `PENDING` patch -> Governance -> re-query returns `1.25%`. |
| **PAS-P2** | **Passive Stale Resync (`v1_stale.pptx` Slide 1)** | Query `v1_stale.pptx` (`As Of Date` 45d ago, `TER 1.05%`); timer expires -> `TimeoutProcessor` | `entry_route="automatic"`; `C02_SOURCE_CURRENCY` fails (`45d > 7d`) -> `canonical_source_resync` (`repair=True, repair_target="vector"`) -> `RepairProposal` + `SOURCE_RESYNC_REQUIRED` -> `OutboxProcessor` -> `RESOLVED`. |
| **PAS-P3** | **Passive Cross-Source (`C07`) & Guardrail (`C03`)** | (a) Query pulls both `v2.pptx` Slide 1 (`0.85%`) and `v1_stale.pptx` Slide 1 (`1.05%`); (b) Hallucinated `1.70%` vs `0.85%` | (a) `C07_cross_source` (`HIGH`) fires; (b) `C03_NUMERIC_ACCURACY` fails -> `purge_cache_and_alert`, `repair=False`. |

---

## 5. `.pptx`-Specific Edge Cases Checklist

1. **PowerPoint Tables Are Dropped by `PptxParser`**: `PptxParser` skips shapes without `has_text_frame` (`pptx.py:36`). Never store metrics inside `add_table()` shapes—use text-frame shapes only.
2. **Missing Title Falls Back to `Slide {index}`**: Without a populated `slide.shapes.title`, `PptxParser` injects `Slide 1`, `Slide 2`, etc. into the chunk header (`pptx.py:53`), breaking `feedback_loop._extract_numeric()`. Always set a digit-free title on every slide.
3. **Metric Before Date & Benchmark on Slide 1**: Place `0.85%` (and `1.05%` in `v1_stale`) *above* `Benchmark: NIFTY 500 TRI` and `As Of Date: <YYYY-MM-DD>` so `_extract_numeric()` reads `0.85`/`1.05` instead of `500` or `2026`.
4. **Comma-Free `₹4500 Cr`**: Omit thousands commas so `feedback_loop._extract_numeric()` reads `4500`, not `4`.
5. **Empty Speaker Notes**: `PptxParser` appends `[SPEAKER NOTES]` to slide text; keep speaker notes empty so no competing numbers appear.
6. **`core_properties` Not Propagated by `PptxParser`**: `PptxParser` ignores `prs.core_properties.version` and `prs.core_properties.modified`; verify/handle `source_version` and `source_updated_at` explicitly when testing `C02_SOURCE_CURRENCY` and `C07_cross_source`.
