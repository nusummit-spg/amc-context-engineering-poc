# Phase 2 Plan: Feedback Validation Framework

## Objective

Replace the Phase 1 stubs and minimal checks with a full validation framework. Phase 1 blocks unvalidated feedback from auto-approval. Phase 2 builds the services that decide whether feedback is actually valid, consistent with canonical data, and safe to act on.

## Scope

| # | Workstream | File |
| --- | --- | --- |
| 2.1 | Feedback Validation Service | `backend/app/validation/feedback_validator.py` (new) |
| 2.2 | Ground Truth Validator | `backend/app/validation/ground_truth_validator.py` (new) |

## Prerequisites from Phase 1

- The gates in `trigger_repair_on_feedback()`, `is_auto_approve_eligible()`, and `trigger_repair_engine` are in place and call into `app.validation`.
- Phase 1 interfaces are fixed, so Phase 2 fills in behavior behind them without changing signatures:
  - `validate_feedback_correctness(record, db)` returns `is_valid`, `requires_human_review`, `rejection_reason`, `review_reason`, and `validation_details`.
  - `cross_reference_canonical_graph(entity_id, attribute, proposed_value, db)` returns `is_consistent`, `canonical_value`, `alignment_score`, and `discrepancy_details`.
- Any Phase 1 stubs that default to "requires human review" are replaced by the real implementations below.

## 2.1 Feedback Validation Service

**Where:** new module `backend/app/validation/feedback_validator.py`, class `FeedbackValidator`.

**Entry point:** `validate_feedback_correctness(record, db)` runs four stages in order and returns a result dict.

**Default result:** `is_valid = True`, `requires_human_review = False`, `confidence_in_validation = 1.0`, with `validation_details` filled in at the end.

### Stage 1: Syntactic validation (`_validate_syntax`)

- Reject empty or meaningless feedback.
- Check that a structured claim can be extracted.
- Check that entity, attribute, and value are present.
- **Outcome:** on failure, set `is_valid = False` with the `rejection_reason` and stop. Later stages do not run.

### Stage 2: Semantic validation (`_validate_semantics`)

- Check alignment between the feedback and the original query context.
- Detect ambiguous or contradictory claims.
- Separate sentiment from factual correction, so praise such as "Great answer, the fund performance is excellent" is not treated as a correction.
- **Outcome:** if review is needed, set `requires_human_review = True` with the `review_reason`.

### Stage 3: Factual consistency (`_check_factual_consistency`)

- Confirm the entity exists in Neo4j.
- Confirm the attribute is valid for that entity type.
- Validate value range and format, for example catching an NAV exaggerated by 1000x.
- Check temporal validity (data freshness).
- **Outcome:** if inconsistent and severity is HIGH, set `is_valid = False` with the `rejection_reason`. If severity is lower, set `requires_human_review = True`.

### Stage 4: Canonical cross-reference (`_cross_reference_canonical`)

- Query FAISS for semantically similar documents.
- Compute semantic similarity against the proposed correction.
- **Outcome:** if `alignment_score` is below 0.70, set `requires_human_review = True` with the reason "Low canonical alignment".

### Result assembly

- Attach `validation_details` containing the output of all four stages (`syntactic`, `semantic`, `factual`, `canonical`).
- Write `feedback_validation_status` into the patch provenance as `VALIDATED`, `REQUIRES_HUMAN_REVIEW`, or `FAILED`, so the Phase 1 eligibility check can read it.

**Design notes:**

- Each stage should return a consistent shape. The source implies `passed` and `reason` for stage 1, `requires_review` and `reason` for stage 2, `is_consistent`, `severity`, and `reason` for stage 3, and `alignment_score` for stage 4. Define these as typed result objects rather than loose dicts.
- Decide how stage failures behave when a dependency is unavailable (Neo4j or FAISS down). The safe default is `requires_human_review = True`, never `VALIDATED`.
- The source marks all four stage methods as stubs (`pass`). Each needs a real implementation, not just the orchestration.

**Done when:**

- Empty, ambiguous, positive-sentiment, and out-of-range feedback is rejected or routed to review at the correct stage.
- Only feedback that passes all four stages is marked `VALIDATED`.
- `validation_details` shows which stage produced each outcome.

## 2.2 Ground Truth Validator

**Where:** new module `backend/app/validation/ground_truth_validator.py`, function `cross_reference_canonical_graph`.

**Behavior:**

- Look up the current canonical value for `(entity_id, attribute)` in Neo4j.
- If the entity is not found, return `is_consistent = False`, `canonical_value = None`, `alignment_score = 0.0`, and "Entity not found in canonical graph".
- Otherwise compute `alignment_score` between the canonical and proposed values.
- Treat the correction as consistent when `alignment_score >= 0.85`.
- When inconsistent, include `discrepancy_details` naming the proposed value, canonical value, and score. When consistent, return `None` for details.

**Issues to resolve in the source design:**

- **Query safety:** the source builds the Cypher query with an f-string that interpolates `attribute` directly. Validate `attribute` against a whitelist of known properties for the entity type before using it in the query, and pass `entity_id` as a parameter.
- **Undefined helper:** `compute_value_similarity` is referenced but not specified. Define it per value type: numeric (relative difference), text (normalized comparison), and units or currency (normalize before comparing, for example crore versus lakh).
- **Async and sync mix:** the function is `async` but the Neo4j call shown is synchronous. Use the async driver or run the call in an executor.
- **Threshold consistency:** this validator uses 0.85 for consistency, while stage 4 of the feedback validator uses 0.70 for canonical alignment. Document why they differ, or align them.

**Done when:**

- Corrections that contradict the canonical graph are flagged with a clear discrepancy message.
- Unknown entities and unknown attributes fail safely instead of raising errors.
- The module is used by both the Phase 1 gate (1.3) and stage 3 and 4 of the feedback validator.

## Cross-Cutting Requirements

**Integration:**

- Remove the Phase 1 stubs once these modules are wired in.
- Confirm `feedback_validation_status` reaches patch provenance on every path, including review-required and failed outcomes.

**Testing:**

- Unit tests per stage:
  - stage 1: empty text, no extractable claim, missing entity, attribute, or value
  - stage 2: ambiguous claim, contradictory claim, positive sentiment
  - stage 3: unknown entity, invalid attribute, out-of-range value, stale data
  - stage 4: high and low alignment, with the 0.70 threshold boundary
- Unit tests for the ground truth validator:
  - entity found and consistent
  - entity found and inconsistent
  - entity not found
  - invalid attribute name
  - unit and currency normalization
- Integration tests:
  - feedback contradicting Neo4j is flagged
  - feedback consistent with FAISS is approved after validation
  - dependency outage routes to human review
- Regression scenarios from the original analysis:
  - incorrect AUM stated with high confidence
  - vague feedback such as "the expense ratio seems wrong"
  - positive feedback misread as a correction
  - NAV exaggerated by 1000x

**Monitoring:**

- Feedback validation failure rate by stage (alert above 10%)
- Ground truth mismatch rate (alert above 5%)
- Share of feedback routed to human review, by review reason
- Validator errors and dependency failures (Neo4j, FAISS)

## Exit Criteria for Phase 2

1. Every feedback-derived claim passes through all four validation stages before a patch can be marked `VALIDATED`.
2. The ground truth validator checks every claim against the canonical graph, with safe handling of unknown entities and attributes.
3. No Phase 1 stubs remain in the validation path.
4. Dependency failures never result in a `VALIDATED` status.
5. The regression scenarios (incorrect, ambiguous, positive-sentiment, and exaggerated-value feedback) are rejected or routed to review by the correct stage.
