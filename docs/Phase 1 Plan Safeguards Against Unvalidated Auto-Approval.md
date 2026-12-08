# Phase 1 Plan: Safeguards Against Unvalidated Auto-Approval

## Objective

Stop feedback text from flowing into auto-approval on confidence and risk level alone. Phase 1 adds three gates to the existing pipeline, so a patch is auto-approved only if the feedback is validated and consistent with canonical data.

## Scope

| # | Workstream | File |
| --- | --- | --- |
| 1.1 | Feedback correctness gate | `backend/app/services/repair_integration.py` |
| 1.2 | Stricter auto-approval eligibility check | `backend/app/api/routes/governance.py` |
| 1.3 | Ground truth cross-reference | `backend/app/services/repair_integration.py` |

## 1.1 Feedback Correctness Gate

**Where:** `trigger_repair_on_feedback()`, before the repair engine is triggered.

**Changes:**

- Call `validate_feedback_correctness(record, db)` after the `record.repair` check.
- **Validation fails:** log `FEEDBACK_VALIDATION_FAILED` and return `success: False, reason: "feedback_validation_failed"` with the details. No repair is triggered.
- **Validation passes but needs human review:** log `FEEDBACK_REQUIRES_HUMAN_REVIEW`, still create the patch, and return with `auto_approval_blocked = True` and the `review_required_reason`.
- **Validation passes cleanly:** continue the normal flow.

**Note:** In the source snippet, `integration` is used in the human-review branch before `get_repair_integration()` is called. Fetch it once at the top of the function.

**Done when:**

- Invalid feedback never reaches `trigger_repair_engine`.
- Review-required feedback produces a patch that cannot be auto-approved.
- Every rejection and review path is logged with `response_id` and reason.

## 1.2 Stricter Auto-Approval Eligibility

**Where:** `is_auto_approve_eligible()`.

**Changes:**

- Add a `provenance` parameter.
- Return `(eligible, risk, {"rejection_reasons": [...]})` instead of `(eligible, risk)`, so every rejection is explainable.
- Keep the existing checks, now each recording a reason:
  - auto-approval disabled
  - confidence at or below the effective threshold
  - risk level not LOW
  - placeholder proposed value
  - synthetic claim source (`unified_repair_synthesizer`)
- Add new checks on `provenance["feedback_validation_status"]`:
  - `FAILED` → `feedback_validation_failed`
  - `REQUIRES_HUMAN_REVIEW` → `feedback_requires_human_review`
  - anything other than `VALIDATED`, including missing → `feedback_validation_missing`
- A patch is eligible only if there are no rejection reasons, confidence is above the threshold, and risk is LOW.

**Dependencies and risks:**

- The return signature change breaks every existing caller. Find and update all call sites.
- Patches must carry `feedback_validation_status` in their provenance, which means 1.1 has to write it. Without that, the "missing" check blocks all auto-approval, which is the safe default.

**Done when:**

- No patch with a failed, review-required, or missing validation status is auto-approved.
- Each rejected patch has the full list of reasons stored or logged.

## 1.3 Ground Truth Cross-Reference

**Where:** `trigger_repair_engine`, before `add_correction` creates the patch.

**Changes:**

- Call `cross_reference_canonical_graph(entity_id, attribute, proposed_value, db)` for each claim.
- If the result is not consistent:
  - log `GROUND_TRUTH_MISMATCH` with entity, attribute, proposed value, canonical value, and alignment score
  - set `claim["requires_human_review"] = True`
  - set `claim["review_reason"]` to the discrepancy details
  - cap `claim["confidence"]` at 0.85, so it cannot clear the auto-approval threshold

**Dependencies:**

- `app.validation.ground_truth_validator` and the Neo4j lookup it relies on (`get_neo4j_client`) must exist. The source document defines these in Phase 2.2, so Phase 1.3 needs at least a minimal version of this module.
- The validator should return `is_consistent`, `canonical_value`, `alignment_score`, and `discrepancy_details`. An entity missing from the graph counts as not consistent (score 0.0).

**Done when:**

- A claim that contradicts the canonical graph is always routed to human review.
- Its confidence can no longer exceed the cap.

## Cross-Cutting Requirements

**Shared dependency:** 1.1 and 1.3 both import from `app.validation`. Agree the interfaces first:

- `validate_feedback_correctness(record, db)` returns a dict with `is_valid`, `requires_human_review`, `rejection_reason`, `review_reason`, and `validation_details`.
- `cross_reference_canonical_graph(...)` as described in 1.3.

If the full validators are not ready, stubs that default to "requires human review" are enough to keep auto-approval blocked.

**Testing (from the source document's strategy):**

- Unit tests:
  - incorrect feedback is rejected
  - ambiguous feedback is routed to review
  - consistent feedback passes
  - the eligibility check rejects on failed validation, ground truth mismatch, and missing status
- Integration tests:
  - incorrect feedback → rejected before repair
  - ambiguous feedback → human review
  - feedback contradicting Neo4j → flagged and confidence capped
- Regression scenarios from the analysis:
  - incorrect value with high confidence (the ₹50,000 crore AUM case)
  - vague feedback producing a synthetic `Fund.compliance = "wrong"` claim
  - positive feedback misread as a correction
  - an exaggerated NAV value

**Monitoring:**

- Feedback validation failure rate (alert above 10%)
- Auto-approval block rate, by rejection reason
- Ground truth mismatch rate (alert above 5%)

## Exit Criteria for Phase 1

1. No feedback-derived patch is auto-approved without a `VALIDATED` status.
2. Claims that contradict canonical data always go to human review, with confidence capped at 0.85.
3. Every rejection and block has a logged reason.
4. The scenarios above (incorrect, ambiguous, positive-sentiment, and malicious feedback) no longer reach auto-approval.
