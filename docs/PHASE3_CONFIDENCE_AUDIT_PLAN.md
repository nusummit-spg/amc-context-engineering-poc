# Phase 3 — Confidence Score Transparency (Agent Task Plan)

**Audience:** coding agent. Execute top to bottom. Do not touch Phase 1, 2 or 4 code except where this plan names an integration point.
**Source:** Feedback Auto-Approval Root Cause Analysis, section "Phase 3" (item 3.1) and "Missing Validation Layers #3".
**Priority:** Low, but must not weaken any Phase 1 or 4 gate.

---

## 1. Goal

Make every confidence score used by the repair pipeline **traceable and checkable**, and make an **unreliable** score block auto-approval instead of silently passing the `> 0.95` gate.

Today (`repair_integration.py`, ~lines 450-550):

```python
conf = float(claim.get("confidence") or record.adjudication_confidence or 0.0)
```

There is no record of where the number came from, and no check that it reflects factual correctness rather than syntactic or semantic similarity.

## 2. Scope

**In scope**
1. New module `backend/app/validation/confidence_auditor.py` exposing `audit_confidence_score(...)`.
2. Call it in `backend/app/services/repair_integration.py` where `conf` is computed.
3. Persist the audit result in patch provenance.
4. Make the auto-approval gate honor the audit result (see 5.3).
5. Logging, metrics, tests.

**Out of scope**
- Feedback validator (Phase 2.1), ground-truth validator (Phase 2.2), four-eyes and config validation (Phase 4).
- Changing how confidence is *computed* upstream (NLI, LLM judge, etc.). This phase only audits and labels it.

## 3. Prerequisites: check before coding

Run these first and record findings in the PR description. Do not assume.

- [ ] Locate the exact `conf = float(...)` line(s) in `repair_integration.py`. There may be more than one call site.
- [ ] Confirm which fields exist on `UnifiedEvaluationRecord`: `adjudication_confidence`, `root_cause`, `response_id`, `repair`, and any field naming the adjudicator or judge model.
- [ ] Confirm which keys claims can carry: `confidence`, `attribute`, `asserted_value`, `entity_id`, `source`.
- [ ] Find where `is_auto_approve_eligible` is called and what it receives (`provenance` param exists only if Phase 1.2 is merged).
- [ ] Check whether `backend/app/validation/` exists and whether Phase 1/2 modules are already merged. If Phase 1.2 is **not** merged, implement 5.3 against the current signature and leave a `TODO(phase1.2)`.
- [ ] Find the existing test layout and logging/metrics conventions; follow them.

## 4. Design: `confidence_auditor.py`

Pure, deterministic, synchronous, no network or LLM calls. It must be cheap and safe to call inside the repair path.

### 4.1 Signature

```python
def audit_confidence_score(
    confidence: float,
    claim: Dict[str, Any],
    record: "UnifiedEvaluationRecord",
) -> Dict[str, Any]: ...
```

### 4.2 Return contract

```python
{
    "confidence": float,                  # input value, unmodified
    "confidence_source": str,             # see 4.3
    "contributing_factors": list[dict],   # only signals actually available; may be empty
    "confidence_reliable": bool,
    "requires_human_review": bool,        # always == (not confidence_reliable)
    "reasons": list[str],                 # machine-readable codes, empty if reliable
    "audited_at": str,                    # ISO-8601 UTC
}
```

### 4.3 `confidence_source` values

Derive from where the number came from, in this order:

| Condition | Value |
|---|---|
| `claim` has its own `confidence` | `"claim"` |
| else `record.adjudication_confidence` used | `"adjudication"` |
| neither present (fell to `0.0`) | `"missing"` |

If the claim or record exposes an upstream method (NLI, LLM judge, heuristic), append it, e.g. `"adjudication:llm_judge"`. If it is not exposed, use `"unknown"` for that part. **Do not guess.**

### 4.4 Reliability rules

Mark `confidence_reliable = False` (and add the reason code) if **any** of these hold:

| Reason code | Condition |
|---|---|
| `confidence_missing` | source is `missing` |
| `out_of_range` | not `0.0 <= confidence <= 1.0`, or NaN/inf |
| `synthetic_claim` | `claim.get("source") == "unified_repair_synthesizer"` |
| `inherited_confidence` | source is `adjudication` **and** the claim has no structured `asserted_value` (confidence was not computed for this claim) |
| `unknown_method` | upstream method cannot be determined |
| `no_factual_signal` | no factual-alignment signal is available for this claim (see 4.5) |
| `factual_alignment_low` | a factual-alignment signal exists and is below `CONFIDENCE_MIN_FACTUAL_ALIGNMENT` (default `0.70`) |

Reliable only when **none** apply. Be conservative: this phase exists to stop unverified high confidence from auto-approving.

### 4.5 Contributing factors: no invented numbers

The RCA example shows weights such as `syntactic_clarity: 0.4`. Those were illustrative. **Do not hardcode fabricated weights or scores.** Populate `contributing_factors` only from values already present on the claim or record, each as:

```python
{"factor": "<name>", "score": <float>, "weight": <float | None>}
```

Use `weight=None` when the real weight is unknown. A `factual_alignment` factor counts only if a real value exists (for example `alignment_score` from the Phase 1.3 cross-reference result stored on the claim). If Phase 1.3 is not merged, the factor is absent and `no_factual_signal` applies, which routes to human review. That is the intended safe default.

### 4.6 Config knobs

Add to `backend/app/config.py` with safe defaults. Do not touch any existing setting.

```python
confidence_audit_enabled: bool = True
confidence_min_factual_alignment: float = 0.70
confidence_unreliable_cap: float = 0.85   # matches the "manual review threshold" in the RCA
```

## 5. Integration

### 5.1 Call site (`repair_integration.py`)

Immediately after `conf` is computed:

```python
conf = float(claim.get("confidence") or record.adjudication_confidence or 0.0)

if settings.confidence_audit_enabled:
    audit = audit_confidence_score(conf, claim, record)
    claim["confidence_audit"] = audit

    logger.info(
        "CONFIDENCE_AUDIT: response_id=%s confidence=%.3f source=%s reliable=%s reasons=%s",
        record.response_id, conf, audit["confidence_source"],
        audit["confidence_reliable"], ",".join(audit["reasons"]) or "-",
    )

    if not audit["confidence_reliable"]:
        claim["requires_human_review"] = True
        claim["confidence"] = min(conf, settings.confidence_unreliable_cap)
        conf = claim["confidence"]
```

Rules:
- The audit must **never raise** into the repair path. Wrap in `try/except`; on failure log `CONFIDENCE_AUDIT_ERROR` and treat as **unreliable** (fail closed).
- The cap only ever lowers confidence. Never raise it.
- If `claim["requires_human_review"]` is already `True` from Phase 1.3, leave it `True`.

### 5.2 Persist in provenance

When the `CorrectionPatch` is registered, copy `claim["confidence_audit"]` into `patch.provenance["confidence_audit"]` (JSON-serializable only). This is the audit trail. Find the existing provenance construction rather than adding a new mechanism.

### 5.3 Make the flag actually block auto-approval

`claim["requires_human_review"]` is currently set by the RCA but **nothing in the RCA's gate reads it**. Without this step, Phase 3 changes a number but not the outcome.

In `is_auto_approve_eligible` (`governance.py`, ~line 109), add a rejection reason when the patch provenance carries an unreliable audit:

```python
audit = (provenance or {}).get("confidence_audit")
if audit is not None and not audit.get("confidence_reliable", False):
    rejection_reasons.append("confidence_unreliable")
```

Also reject if `provenance` has `requires_human_review` true. Keep the function's current return contract. If Phase 1.2 has already changed it to a 3-tuple, extend `rejection_reasons`; otherwise do the minimal change and do not alter the return type in this PR.

A patch with **no** `confidence_audit` while auditing is enabled should be treated as not eligible (`confidence_audit_missing`). Manual approval via `/api/governance/approve` must be unaffected.

## 6. Observability

- Log lines: `CONFIDENCE_AUDIT`, `CONFIDENCE_AUDIT_ERROR` (format in 5.1).
- Counters, using whatever metrics lib the repo already uses (do not add a new one):
  - `confidence_audit_total{reliable="true|false"}`
  - `confidence_audit_unreliable_total{reason="<code>"}`
  - `auto_approval_blocked_total{reason="confidence_unreliable"}`
- Do not log claim text or feedback text in these lines; IDs and codes only.

## 7. Tests

Place beside existing tests, matching their style.

**Unit: `confidence_auditor`**
- [ ] reliable: claim confidence present, structured value, method known, factual alignment >= 0.70
- [ ] each reason code in 4.4 triggers independently and yields `confidence_reliable=False`
- [ ] boundary: alignment exactly `0.70` is reliable; `0.699` is not
- [ ] NaN, negative, and `> 1.0` inputs
- [ ] `contributing_factors` contains no entries when no signals exist (no fabricated weights)
- [ ] output is JSON-serializable

**Unit: integration in `repair_integration`**
- [ ] unreliable audit sets `requires_human_review=True` and caps confidence at `0.85`
- [ ] cap never raises a lower confidence
- [ ] auditor exception fails closed (unreliable) and does not propagate
- [ ] audit disabled by config skips the call and leaves behavior unchanged

**Unit: gate**
- [ ] confidence `0.99`, risk LOW, audit unreliable → **not** eligible, reason `confidence_unreliable`
- [ ] same patch with reliable audit → eligible (assuming other gates pass)
- [ ] patch with no audit and auditing enabled → not eligible
- [ ] manual approval path unchanged

**Integration**
- [ ] feedback "The expense ratio seems wrong" (synthetic claim, inherited confidence 0.97) → patch created, **not** auto-approved, provenance contains `confidence_audit` with `synthetic_claim` and `inherited_confidence`

Run the full existing suite; no pre-existing test may regress. If one fails because it relied on auto-approval of an unaudited patch, update the fixture to supply a reliable audit and note it in the PR.

## 8. Acceptance criteria

1. Every patch created from feedback has `provenance["confidence_audit"]` when auditing is enabled.
2. A synthetic or inherited-confidence claim can never auto-approve.
3. An unreliable audit blocks auto-approval even at confidence `> 0.95` and risk `LOW`.
4. Audit failure fails closed.
5. No fabricated weights or scores appear anywhere in output.
6. All tests in section 7 pass; no regressions.
7. Auditing can be switched off via `confidence_audit_enabled` without code changes, and with it off, behavior matches pre-Phase-3.

## 9. Suggested commit order

1. Config settings (4.6)
2. `confidence_auditor.py` + its unit tests
3. Integration at the call site + provenance persistence (5.1, 5.2) + tests
4. Gate change (5.3) + tests
5. Metrics and logging polish
6. Integration test and PR description (include prerequisite findings from section 3)

## 10. Notes and risks for the agent

- **Fail closed everywhere.** Unknown means unreliable means human review.
- **Don't rely on `claim["confidence"]` alone downstream.** Always read the capped value after the audit.
- **Phase dependency:** a meaningful `factual_alignment` signal only exists once Phase 1.3 lands. Until then most claims will be flagged `no_factual_signal`. That is expected; call it out in the PR so reviewers are not surprised by a spike in human-review volume. If volume is a concern, raise it rather than loosening the rules.
- **Unrelated issue spotted in the RCA (do not fix here, but flag it in the PR):** the Phase 2.2 sample builds a Cypher query with an f-string containing `attribute`, which is a Cypher-injection risk. Use an allow-list of attribute names or parameterized access when that phase is implemented.
