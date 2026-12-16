# Custom Document & End-to-End Repair Pipeline Test Design (Active & Passive User Flows)

This design provides a **custom synthetic AMC mutual fund document** and a **deterministic end-to-end test flow** covering both **Active User** (`hitl`) and **Passive User** (`passive_followup`, `dissatisfaction_converted`, and `automatic`) repair workflows across:
- `backend/.venv/Lib/site-packages/feedback_loop/` (Steps 1–7 core pipeline, rules `C01`–`C07`, `RepairAnalyzerService`, `EvidenceEnrichmentService`)
- `backend/app/` (Adapters, `/api/chat`, `/api/feedback`, `FeedbackTimerManager`, `TimeoutProcessor`, `DissatisfactionDetector`, `FeedbackSelfEvaluator`, `FeedbackValidator`, `RepairEngineIntegration`, `CorrectionPatchLayer`, `Governance`, `OutboxProcessor`, and `RetrievalOrchestrator`)

---

## 1. Architectural Map & Critical Wiring Notes

Before running tests, keep these codebase behaviors in mind:

1. **Use `/api/chat` (ContextGraph mode), not `/api/query`, to generate `QueryEvidence`**:
   - [query_evidence_recorder.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/retrieval/query_evidence_recorder.py#L20-L24) records `QueryEvidence` only for `/api/chat` in `contextgraph` or `both` mode.
   - [chat.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/api/routes/chat.py#L476-L528) is what triggers `FeedbackTimerManager.on_query_submitted()` and `SessionManager.register_response()` for passive follow-up detection.
2. **Host Adapter vs. `feedback_loop` Standalone SQLite Adapter**:
   - Host execution via [feedback.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/services/feedback.py#L62-L68) wires `start_feedback_loop()` with `AMCDatabaseAdapter` and `AMCEvidenceAdapter` ([feedback_adapters.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/adapters/feedback_adapters.py)), which persist `repair` and `repair_target`.
   - Note: `feedback_loop`'s own [SQLiteDatabaseAdapter._pydantic_to_orm_unified](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/.venv/Lib/site-packages/feedback_loop/adapters/sqlite/db_adapter.py#L218-L241) hardcodes `repair=False, repair_target=None` on write—so standalone tests using `feedback_loop.adapters.sqlite` must inspect the returned/built `UnifiedEvaluationRecord` domain model rather than expecting ORM `repair=True`.
3. **Timing & Feature Flag Overrides for Testing**:
   - `AMC_VERIFIED_SERVING_MODE=off` (default in [pilot_perimeter31.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/api/pilot_perimeter31.py#L64-L69)) enables `/api/ingest/file`, `/api/governance/promote/{patch_id}`, and `OutboxProcessor` local resync.
   - Default timers in [config.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/config.py#L88-L106): `feedback_timer_seconds=300`, `passive_feedback_timeout=180`, `passive_feedback_processor_interval=60`, `repair_auto_approve_enabled=True`, `repair_confidence_threshold=0.98`, `repair_require_four_eyes=True`. Override timer/interval settings (or inject test values into `FeedbackTimerManager` / `TimeoutProcessor`) to avoid waiting 5 minutes in automated runs.

---

## 2. Custom Synthetic Test Document Design

### Why This Exact Structure?
- **Entity Name**: `NuSummit Horizon Flexi Cap Fund` — `"NuSummit"` is explicitly supported by [CorrectionExtractor._FUND_NAME_REGEX](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/feedback/correction_extractor.py#L93-L100), while not colliding with real HDFC/Axis/SBI schemes.
- **ISIN**: `INF999K01T01` — matches `CorrectionExtractor._ISIN_REGEX` (`IN[EF][A-Z0-9]{9}`).
- **Controlled Numeric Ordering**: `feedback_loop`'s [AdaptiveRouterService._check_c03_numeric](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/.venv/Lib/site-packages/feedback_loop/services/router.py#L124-L150) and `_check_c07_cross_source` compare the **first** numeric value extracted from `response_text` and each chunk. Placing one primary metric per section/chunk makes `C03`, `C06`, and `C07` deterministic.
- **Compliance Keywords**: Includes `SEBI` and `AMFI` regulatory keywords to deterministically trigger `C05_compliance_jurisdiction` (`CRITICAL` severity).
- **Fresh vs. Stale Chunk Versions**: Includes a `v2` current factsheet (`source_age_days=1`) and a `v1` stale addendum (`source_age_days=45`) so `C02_SOURCE_CURRENCY` (`> 7` days in [deterministic_rules.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/evaluation/deterministic_rules.py#L96-L186)) can be triggered for passive resync testing.

### Custom Document Content (`nusummit_horizon_flexi_cap_factsheet.md`)

```markdown
# NuSummit Horizon Flexi Cap Fund — Scheme Factsheet & Regulatory Addendum
ISIN: INF999K01T01
AMC: NuSummit Asset Management Pvt. Ltd.
Category: Equity - Flexi Cap Fund (Open Ended)
Benchmark: NIFTY 500 TRI
Source Version: v2
As Of Date: <CURRENT_UTC_DATE>

## Section 1: Total Expense Ratio (TER) — Direct Plan
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the Total Expense Ratio (TER) for the Direct Plan is 0.85% per annum.

## Section 2: Net Asset Value (NAV) & Assets Under Management (AUM)
As of the latest valuation date, the Net Asset Value (NAV) of NuSummit Horizon Flexi Cap Fund (INF999K01T01) is ₹142.50 per unit.
The total Assets Under Management (AUM) stands at ₹4500 Cr.

## Section 3: Exit Load & Minimum Investment
NuSummit Horizon Flexi Cap Fund charges an Exit Load of 1.00% if redeemed or switched out within 365 days from the date of allotment.
The minimum lump-sum investment is ₹5000.

## Section 4: SEBI & AMFI Regulatory Compliance Disclosure
In accordance with SEBI Master Circular and AMFI Risk-o-Meter guidelines, NuSummit Horizon Flexi Cap Fund (INF999K01T01) is classified as "Very High Risk" and must allocate at least 65% of total assets to equity and equity-related instruments across large-cap, mid-cap, and small-cap stocks. Any breach of this mandatory regulatory threshold requires immediate compliance reporting.
```

### Companion Stale Chunk / Historical Version (`nusummit_horizon_flexi_cap_v1_stale.md`)
Used specifically for **Scenario B3 (Passive Automatic `C02_SOURCE_CURRENCY` Resync)** and **Cross-Source Conflict (`C07_cross_source`)**:

```markdown
# NuSummit Horizon Flexi Cap Fund — Historical Addendum (Superseded)
ISIN: INF999K01T01
Source Version: v1
As Of Date: <CURRENT_UTC_DATE_MINUS_45_DAYS>

## Historical TER Schedule
For NuSummit Horizon Flexi Cap Fund (ISIN: INF999K01T01), the historical Total Expense Ratio (TER) for the Direct Plan was 1.05% per annum.
```

### Ingestion & Ground-Truth Seeding Checklist

1. **Document Ingestion** (with `AMC_VERIFIED_SERVING_MODE=off`):
   - Upload `nusummit_horizon_flexi_cap_factsheet.md` via `POST /api/ingest/file` (authenticated as `admin` or `compliance_officer`), then poll `GET /api/ingest/status/{job_id}` until complete.
   - Confirm chunks appear in FAISS (`app/vector/client.py` / `engine/faiss_store.py`) with `document_id` and `source_version="v2"`.
2. **Neo4j Canonical `Scheme` Node Seeding** (required for [FeedbackValidator._check_factual_consistency](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/validation/feedback_validator.py#L707-L838) and [cross_reference_canonical_graph](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/services/repair_integration.py#L273-L280)):
   ```cypher
   MERGE (s:Scheme {entity_id: "INF999K01T01"})
   SET s.isin = "INF999K01T01",
       s.name = "NuSummit Horizon Flexi Cap Fund",
       s.ter = "0.85%",
       s.nav = "142.50",
       s.exit_load = "1.00%",
       s.aum = "4500",
       s.benchmark = "NIFTY 500 TRI",
       s.updated_at = "<CURRENT_UTC_ISO>";
   ```
3. **Fund Master Registration** ([fund_name_matcher.py](file:///c:/Users/MugdhaMakrandThoke/Downloads/amc_new%20(1)/amc-context-engineering-poc/backend/app/feedback/fund_name_matcher.py#L94-L100)):
   - Add `{"fund_name": "NuSummit Horizon Flexi Cap Fund", "isin": "INF999K01T01"}` to test `FundNameMatcher` fixture / `fund_master.json` so name-only feedback (without typing the ISIN) resolves to `INF999K01T01`.

---

## 3. End-to-End Test Flows

```mermaid
flowchart TD
    Q["POST /api/chat (mode=contextgraph)<br/>Writes QueryEvidence + Starts Timer"] --> PathSplit{"User Action"}

    PathSplit -->|"Active: POST /api/feedback"| ActiveFlow["feedback_loop: source=active -> entry_route=hitl<br/>Step 1 (skip if structured) + Step 2-7"]
    ActiveFlow -->|"validate_feedback_correctness + cross_ref"| ActiveGate{"Auto-Approve Gate<br/>conf > 0.98 & LOW risk & VALIDATED?"}
    ActiveGate -->|"No (e.g. >20% delta or review)"| GovManual["PENDING in /api/governance/pending-corrections<br/>4-Eyes Approve -> Promote -> ACTIVE"]
    ActiveGate -->|"Yes"| AutoApprove["Auto-Approved & ACTIVE"]
    GovManual --> Requery["Re-query /api/chat -> Patch Injected"]
    AutoApprove --> Requery

    PathSplit -->|"Passive Follow-up: 2nd /api/chat turn"| FollowupFlow["DissatisfactionDetector (3 signals) -> F08<br/>source=passive_followup -> FeedbackSelfEvaluator"]
    FollowupFlow -->|"Valid correction"| GovManual

    PathSplit -->|"Passive Idle: Timer expires -> TimeoutProcessor"| PassiveAuto["feedback_loop: source=passive"]
    PassiveAuto -->|">=2 signals in window"| DissatConv["entry_route=dissatisfaction_converted"]
    PassiveAuto -->|"No signals"| AutoRoute["entry_route=automatic -> FeedbackSelfEvaluator"]
    AutoRoute -->|"C02_SOURCE_CURRENCY FAIL (>7d)"| Resync["action=canonical_source_resync<br/>repair=True, target=vector -> OutboxProcessor -> RESOLVED"]
    AutoRoute -->|"C03 / NLI / LLM Fail"| Purge["action=purge_cache_and_alert<br/>repair=False (no graph mutation)"]
    AutoRoute -->|"All Pass"| CleanResolve["VALIDATED, repair=False -> RESOLVED"]
```

---

### Part A: Active User Workflow (`source="active"`, `entry_route="hitl"`)

#### Scenario A1 — Explicit Structured Correction (Manual 4-Eyes Governance + Promotion + Re-Query)
*Goal: Test `C04_structured_correction` -> `KNOWLEDGE` -> `repair_target="graph"` -> Governance Approval/Promotion -> Answer Override.*

1. **Step 1 — Initial Query (User A / Reviewer)**:
   - Call `POST /api/chat` with `{"query": "What is the TER of NuSummit Horizon Flexi Cap Fund?", "session_id": "sess_active_a1", "mode": "contextgraph"}`.
   - Assert `QueryEvidence` row is created with `response_id = <resp_a1>` and answer mentions `0.85%`.
2. **Step 2 — Submit Active Feedback (User A)**:
   - Call `POST /api/feedback` as User A (`REVIEWER` or `COMPLIANCE_OFFICER` JWT):
     ```json
     {
       "response_id": "<resp_a1>",
       "session_id": "sess_active_a1",
       "turn_number": 1,
       "query_text": "What is the TER of NuSummit Horizon Flexi Cap Fund?",
       "selected_categories": ["F02"],
       "feedback_text": "The TER for NuSummit Horizon Flexi Cap Fund (INF999K01T01) is actually 1.15%, not 0.85%."
     }
     ```
   - *(Note: `0.85 -> 1.15` is a ~35% delta, which `assess_risk_level()` scores as `HIGH` risk, intentionally blocking auto-approval so manual 4-eyes governance is exercised).*
3. **Step 3 — Trace `feedback_loop` (`RecordBuilder`)**:
   - `AMCDatabaseAdapter.fetch_feedback_record()` extracts `entity_id="INF999K01T01"`, `attribute="TER"`, `asserted_value="1.15"`, `rejected_value="0.85"`.
   - Step 1 (`ClassificationService`): skipped because `row.corrections` is populated.
   - Step 2 (`EvidenceEnrichmentService`): `entry_route = "hitl"`.
   - Step 3 (`AdaptiveRouterService`): `C04_structured_correction` fires -> `severity = "high"`.
   - Step 4 (`AdjudicationService`): `root_cause = "knowledge"`.
   - Step 5 (`DiagnosisService`): `stack_layer = "knowledge"`, `confidence = 0.90`.
   - Step 6 (`RepairAnalyzerService`): `repair = True`, `repair_target = "graph"`.
   - Step 7 (`EvaluationRouter` + `_ensure_tiered_evaluation_for_new_record`): runs deterministic rules (`C02_SOURCE_CURRENCY`, `C03_NUMERIC_ACCURACY`, `F06_CITATION_INTEGRITY`), GNN, NLI, LLM Judge.
4. **Step 4 — Trace Validation, Patch & Proposal**:
   - `trigger_repair_on_feedback()` runs `validate_feedback_correctness()`, `cross_reference_canonical_graph()`, and `audit_confidence_score()`.
   - `is_auto_approve_eligible()` returns `False` (`risk_level_HIGH`, `confidence <= 0.98`).
   - Assert `CorrectionPatch` exists in `correction_patches` with `status = "PENDING"`, `entity_id = "INF999K01T01"`, `attribute = "TER"`, `corrected_value = "1.15"`.
   - Assert `RepairProposal` exists with `status = "pending"`, `proposal_type = "graph"`, and `FeedbackIssue` transitioned to `in_repair`.
5. **Step 5 — Four-Eyes Enforcement & Governance Promotion**:
   - Attempt `POST /api/governance/approve/{patch_id}` as **User A** -> assert HTTP `403` (four-eyes violation).
   - Call `POST /api/governance/approve/{patch_id}` as **User B** (`ADMIN` or `COMPLIANCE_OFFICER`) -> assert `status = "APPROVED"`.
   - Call `POST /api/governance/promote/{patch_id}` as **User B** -> assert state transitions `APPROVED -> STAGED -> VERIFIED -> ACTIVE`, `publication_receipt` populated, `RepairProposal.status = "applied"`, `UnifiedEvaluationRecord.lifecycle_status = "resolved"`, and serving caches cleared.
6. **Step 6 — Post-Repair Re-Query Verification**:
   - Call `POST /api/chat` with `{"query": "What is the TER of NuSummit Horizon Flexi Cap Fund?", "session_id": "sess_active_a1_verify", "mode": "contextgraph"}`.
   - Assert `RetrievalOrchestrator` applies the `ACTIVE` patch (`corrected_value = "1.15"`) and the response reflects `1.15%` instead of `0.85%`.

#### Scenario A2 — Auto-Approval Gate Pass (`LOW` Risk, `conf > 0.98`, `VALIDATED`)
*Goal: Verify `is_auto_approve_eligible()` auto-approves without human intervention.*

- Submit a small, high-confidence correction (e.g., `0.85% -> 0.88%`, delta `3.5% <= 10%` -> `LOW` risk) where Neo4j canonical value (`0.85%`) and FAISS chunks align (`alignment >= 0.70`), with `confidence > 0.98` and `feedback_validation_status = "VALIDATED"`.
- Assert `RepairEngineIntegration` calls `apply_auto_approval_to_patch()`, `RepairProposal.status = "applied"`, `reviewed_by = "hands_free_auto_repair"`, and `FeedbackIssue.status = "resolved"`.

#### Scenario A3 — Unstructured Compliance Feedback (`ClassificationService` + `C05_compliance_jurisdiction`)
*Goal: Exercise `feedback_loop` Step 1 (`ClassificationService`) and `C05`.*

- Call `POST /api/feedback-evaluation` (or invoke `RecordBuilder.build()` with `corrections=None`) with `feedback_text = "Potential SEBI and AMFI regulatory breach in NuSummit Horizon Flexi Cap Fund disclosure; equity allocation rule violated."` and `selected_categories = []`.
- Assert:
  - Step 1 (`ClassificationService`) runs VADER + `_classify_intent` + spaCy NER (`notes` present, `corrections` empty).
  - Step 3 (`AdaptiveRouterService`) fires `C05_compliance_jurisdiction` -> `severity = "critical"`.
  - Step 4 -> `root_cause = "compliance"`, Step 6 -> `repair = True, repair_target = "graph"`.

#### Scenario A4 — Active Control Cases (Positive Praise & Invalid/Exaggerated Claims)
- **Positive Praise**: `POST /api/feedback` with `selected_categories=[]`, `feedback_text="Thank you, this was accurate and very helpful!"` -> `is_positive=True`, `process_repair=False`, zero patches/proposals created.
- **Exaggerated/Invalid Claim**: Assert `TER = 99%` (`>= 10x` canonical `0.85%`) -> `FeedbackValidator._check_factual_consistency` returns `is_consistent=False` (`value_exaggerated_vs_canonical`), `validation_result["is_valid"] = False`, provisional patch marked `FAILED`, `RepairProposal` not created.

---

### Part B: Passive User Workflow (`source="passive"` & `source="passive_followup"`)

#### Scenario B1 — Passive Follow-Up Correction via Multi-Turn Chat (`source="passive_followup"`)
*Goal: Test `FeedbackTimerManager` cancellation, `SessionManager`, `DissatisfactionDetector`, and `FeedbackSelfEvaluator`.*

1. **Turn 1**: `POST /api/chat` (`session_id="sess_passive_b1"`, `mode="contextgraph"`):
   `"What is the Exit Load of NuSummit Horizon Flexi Cap Fund?"` -> returns `1.00%` (`response_id = <resp_b1>`). Timer starts (`FeedbackTimerManager`).
2. **Turn 2** (immediately in the same `session_id`, before timer expires):
   `"No, that's wrong and inaccurate! The Exit Load for NuSummit Horizon Flexi Cap Fund should be 1.25%, not 1.00%."`
   - Note: Phrasing intentionally satisfies all 3 `DissatisfactionDetector` signals (`VADER <= -0.35`, same attribute `EXIT_LOAD` / number `1.00` overlap, and >=2 `CORRECTION_PATTERNS` matches so `intent_confidence >= 0.70`).
3. **Verify**:
   - `FeedbackTimerManager` cancels `<resp_b1>`'s timer and inserts skeleton `ResponseFeedback` (`follow_up_query`).
   - `_trigger_follow_up_detection` -> `run_follow_up_detection_logic()` updates `ResponseFeedback` with `selected_categories=["F08"]`, `automated_category="auto_correction_detected"`, registers provisional `PENDING` patch (`entity_id="INF999K01T01"`, `attribute="EXIT_LOAD"`, `corrected_value="1.25"`).
   - `trigger_feedback_loop(..., source="passive_followup")` runs `FeedbackSelfEvaluator.evaluate_and_update_repair()`.
   - Valid claim sets `repair=True` -> `RepairProposal` created (`pending` for 4-eyes review) -> Governance approval & promotion -> re-query confirms `1.25%`.

#### Scenario B2 — Passive `dissatisfaction_converted` inside `feedback_loop` (`source="passive"`)
*Goal: Directly exercise `feedback_loop` Step 2 (`EvidenceEnrichmentService._detect_dissatisfaction`) when `source="passive"`.*

1. Seed or create a `QueryEvidence` row `<resp_b2>` (`query_text="What is the TER of NuSummit Horizon Flexi Cap Fund?"`, `response_text="The TER is 0.85%."`, `created_at=T0`) and a passive `ResponseFeedback` row (`actor_id=None`, `actor_role="system"`, `feedback_text=None`).
2. Insert a second `QueryEvidence` row in the same `session_id` at `T0 + 60s` (within `FeedbackLoopConfig.passive_window_minutes = 3`) with `query_text="No that's wrong, what is the actual TER of NuSummit Horizon Flexi Cap Fund?"`.
   - Fires >=2 of 3 signals in `EvidenceEnrichmentService._detect_dissatisfaction`: `requery_similarity` (TF cosine >= `0.75`), `correction_language` (`\bno[,.]?\s+that'?s?\s+wrong\b`), and `same_entity` (`NuSummit Horizon Flexi Cap Fund`).
3. Invoke `trigger_feedback_loop(..., source="passive")`.
4. Assert `UnifiedEvaluationRecord.entry_route == "dissatisfaction_converted"` and `dissatisfaction_evidence_json["triggers"]` contains the fired signals.

#### Scenario B3 — Passive Automatic Stale Source Resync (`entry_route="automatic"`, `C02_SOURCE_CURRENCY` FAIL)
*Goal: Test passive timer expiration -> `TimeoutProcessor` -> `C02` staleness -> `canonical_source_resync` -> `OutboxProcessor`.*

1. **Setup**: Ensure `QueryEvidence` for `<resp_b3>` references the stale chunk (`nusummit_horizon_flexi_cap_v1_stale.md` with `source_age_days=45` or `source_updated_at` 45 days ago) and override `feedback_timer_seconds=2` / `passive_feedback_timeout=2` in test config so expiration happens rapidly.
2. **Step 1**: Call `POST /api/chat` (`session_id="sess_passive_b3"`, `mode="contextgraph"`): `"What is the historical TER of NuSummit Horizon Flexi Cap Fund?"`. Wait for timer expiration -> `FeedbackTimerManager` inserts empty `ResponseFeedback` (`actor_id=None`, `feedback_text=None`, `selected_categories=[]`).
3. **Step 2**: Run `TimeoutProcessor.process_timed_out_responses()`:
   - `MetricsEnricher.enrich_response()` enriches the skeleton (`automated_category="auto_high_quality"` or `"implicit_positive"`).
   - Calls `trigger_feedback_loop(..., source="passive")`.
4. **Step 3 — Trace `feedback_loop` + `FeedbackSelfEvaluator` + `OutboxProcessor`**:
   - `feedback_loop`: Step 1 skipped (`source == "passive"`), Step 2 -> `entry_route = "automatic"`.
   - `_ensure_tiered_evaluation_for_new_record()` runs `DeterministicRuleEngine` -> `C02_SOURCE_CURRENCY` returns `FAIL` (`age=45d > 7d`).
   - `FeedbackSelfEvaluator._evaluate_passive_automatic()` calls `plan_passive_automatic_remediation()` -> returns `action="canonical_source_resync"`, `repair=True`, `repair_target="vector"`.
   - `feedback.py` allows repair trigger (explicit exception for `remediation_action == "canonical_source_resync"`).
   - `_handle_canonical_source_resync()` creates deduplicated `RepairProposal` (`proposal_type="vector"`, `attribute="source_currency"`, `corrected_value="canonical_resync"`, `status="approved"` when `verified_mode() == "off"`) + `OutboxEvent` (`event_type="SOURCE_RESYNC_REQUIRED"`).
   - Run `OutboxProcessor().process_pending_events()` -> executes `_execute_source_resync()` -> `RepairProposal.status = "applied"`, `UnifiedEvaluationRecord.lifecycle_status = "resolved"`.

#### Scenario B4 — Passive Automatic Controls (Clean Idle vs. Runtime Hallucination Guard)
- **Clean Idle**: Fresh chunk (`source_age_days=1`), matching numbers (`0.85%`), no follow-up -> timer expires -> `TimeoutProcessor` -> `entry_route="automatic"` -> `FeedbackSelfEvaluator` returns `VALIDATED`, `repair=False`, `lifecycle_status="resolved"`.
- **Runtime Hallucination Guard**: `QueryEvidence` where `response_text` states `1.70%` while fresh chunk (`source_age_days=1`) states `0.85%` -> `C03_NUMERIC_ACCURACY` fails (and/or Tier 2 NLI contradiction) -> `plan_passive_automatic_remediation()` returns `action="purge_cache_and_alert"`, **`repair=False`** -> serving cache is evicted, `UnifiedEvaluationRecord` logs the failure, and **no Neo4j/FAISS mutation or `RepairProposal` is created**.

---

## 4. Database & State Verification Matrix

| Scenario | `response_feedback` | `unified_evaluation_records` | `correction_patches` | `repair_proposals` | `outbox_events` / `feedback_issues` |
|---|---|---|---|---|---|
| **A1 (Active, High Risk)** | `actor_id=userA`, `selected_categories=["F02"]`, `unified_record_ref=<resp_a1>` | `entry_route="hitl"`, `root_cause="knowledge"`, `severity="high"`, `repair=True`, `repair_target="graph"` -> `resolved` | `PENDING` -> `APPROVED` (User B) -> `ACTIVE` (with receipt) | `proposal_type="graph"`, `status="pending"` -> `"applied"` | `feedback_issues.status`: `reported` -> `in_repair` -> `resolved` |
| **A2 (Active, Low Risk Auto)** | `actor_id=userA`, valid claim | `entry_route="hitl"`, `repair=True`, `repair_target="graph"`, `resolved` | `ACTIVE` via `hands_free_auto_repair` | `status="applied"`, `reviewed_by="hands_free_auto_repair"` | `feedback_issues.status`: `resolved` |
| **A3 (Active, Compliance)** | `feedback_text` w/ SEBI/AMFI | `entry_route="hitl"`, `root_cause="compliance"`, `severity="critical"`, `repair=True`, `repair_target="graph"` | `PENDING` | `proposal_type="graph"` | `feedback_issues`: `in_repair` |
| **A4 (Positive / Invalid)** | Praise or exaggerated claim | No repair / `FAILED` | None or `FAILED` | None | None / `reported` |
| **B1 (Passive Follow-Up)** | `selected_categories=["F08"]`, `automated_category="auto_correction_detected"` | `entry_route="automatic"` or `"dissatisfaction_converted"`, `repair=True` (after `FeedbackSelfEvaluator`) | Provisional `PENDING` -> `ACTIVE` after governance | `pending` -> `applied` | Re-query uses `1.25%` |
| **B2 (`feedback_loop` Dissat)** | `actor_role="system"`, `feedback_text=None` | `entry_route="dissatisfaction_converted"`, `dissatisfaction_evidence_json.triggers` populated | Depends on `FeedbackSelfEvaluator` | Created only if valid claim | `dissatisfaction_evidence_json` audit trail |
| **B3 (Passive Stale Resync)** | `actor_id=None`, `feedback_text=None`, `automated_category` set | `entry_route="automatic"`, `repair=True`, `repair_target="vector"` -> `resolved` | None (vector resync, not graph patch) | `proposal_type="vector"`, `attribute="source_currency"`, `status="applied"` | `OutboxEvent` (`SOURCE_RESYNC_REQUIRED` -> `completed`) |
| **B4 (Passive Clean / Runtime Err)** | `actor_id=None`, `feedback_text=None` | `entry_route="automatic"`, `repair=False`, `lifecycle_status="resolved"` | None | None | Cache evicted on runtime error; Neo4j untouched |

---

## 5. Known Codebase Gaps & Edge Cases to Watch During Testing

1. **Standalone `feedback_loop` SQLite Adapter Hardcodes `repair=False`**:
   - In `backend/.venv/Lib/site-packages/feedback_loop/adapters/sqlite/db_adapter.py` (`_pydantic_to_orm_unified`, lines 232–233), `repair=False` and `repair_target=None` are hardcoded regardless of `record.repair`. Always test the integrated pipeline through `AMCDatabaseAdapter` (or `trigger_feedback_loop`), and flag this if standalone `feedback_loop` ingestion is ever used.
2. **`feedback_loop` `ClassificationService` Skips When `AMCDatabaseAdapter` Pre-Populates `corrections`**:
   - `AMCDatabaseAdapter.fetch_feedback_record()` populates `row.corrections` whenever `selected_categories` or `feedback_text` is present (`feedback_adapters.py:226-230`). Consequently, `ClassificationService.should_run()` returns `False` for most active `/api/feedback` submissions. To test Step 1 (`ClassificationService`) directly, invoke `RecordBuilder.build()` with `corrections=None` and non-empty `notes`.
3. **`QueryEvidence.assembled_context_json` Source Age Metadata Propagation**:
   - `C02_SOURCE_CURRENCY` in `DeterministicRuleEngine` only returns `FAIL` (rather than `INCONCLUSIVE`) if `source_age_days` or `source_updated_at`/`updated_at`/`indexed_at` is present inside `assembled_context_json` chunks (`evidence_pack.py:137-147`). Verify during ingestion of the stale test document that chunk payloads preserve `source_updated_at` / `source_age_days` into `QueryEvidence.assembled_context_json`.
4. **Window Mismatch Between `feedback_loop` and `backend/app`**:
   - `FeedbackLoopConfig.passive_window_minutes` defaults to `3` minutes (`180s`), matching `Settings.passive_feedback_timeout=180`, whereas `Settings.feedback_timer_seconds` defaults to `300` seconds. In `TimeoutProcessor`, skeleton rows are only picked up once `created_at <= now - 180s`, so if `FeedbackTimerManager` inserts at `t=300s`, `TimeoutProcessor` must wait another `180s` (`t=480s`) unless `feedback_timer_seconds` and `passive_feedback_timeout` are overridden in test configuration.
