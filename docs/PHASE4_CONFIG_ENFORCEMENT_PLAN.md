# Phase 4: Configuration Enforcement (Agent Task Plan)

**Audience:** coding agent. Execute top to bottom. Touch only the files named here.
**Source:** Feedback Auto-Approval Root Cause Analysis, "Phase 4" (items 4.1 and 4.2), "Critical Vulnerabilities #6" and "Configuration Analysis".
**Priority:** Critical.

---

## 1. Goal

Make the existing safety settings actually bind the auto-approval path.

Today these settings are on but have no effect on auto-approval:

```python
repair_auto_approve_enabled: bool = True     # master switch ON
repair_confidence_threshold: float = 0.95    # met easily
repair_require_human_approval: bool = True   # ignored by auto-approval
repair_require_four_eyes: bool = True        # only enforced in /api/governance/approve
```

The manual endpoint rejects a proposer approving their own correction. The auto path (`apply_auto_approval_to_patch`, actor `"hands_free_auto_repair"`) never checks it, so a feedback submitter's correction can go live with no independent review.

Two deliverables:
1. **4.1** Enforce four-eyes policy inside `apply_auto_approval_to_patch`.
2. **4.2** Add startup config validation so unsafe setting combinations cannot boot.

## 2. Scope

**In scope**
- `backend/app/api/routes/governance.py`: `apply_auto_approval_to_patch` (~line 241)
- `backend/app/config.py`: `Settings` validator (~line 273) and default values
- Caller handling in `backend/app/services/repair_integration.py` (~lines 500-520)
- Logging, metrics, tests, env/config fixtures

**Out of scope**
- Building the feedback validator that produces `feedback_validation_status` (Phase 2.1)
- Changing `is_auto_approve_eligible` (Phase 1.2) or the confidence auditor (Phase 3)
- Changing the manual `/api/governance/approve` behavior. It must remain exactly as is.

## 3. Prerequisites: verify before coding

Record findings in the PR description. Do not assume.

- [ ] Read `apply_auto_approval_to_patch` in full. Note its return shape and every caller.
- [ ] Read the manual approve handler's four-eyes check (`governance.py`, ~lines 782-875) and reuse its comparison logic and username normalization, rather than writing a different one.
- [ ] Confirm where `proposer_username` is written into `patch.provenance`, and whether it can be missing (anonymous or system feedback).
- [ ] Confirm whether `feedback_validation_status` is written anywhere yet (Phase 2.1). If not, see section 8.
- [ ] Check the type of `patch.provenance`: dict, JSON string, or object.
- [ ] Open `config.py`: check how `Settings` is built (pydantic v2 `model_validator` is assumed), where the existing validator lives, and whether one already exists.
- [ ] Search the whole repo for every place these four settings are set or overridden: `.env*`, docker-compose, CI config, Helm/Terraform, test fixtures, `conftest.py`, scripts. List them. You will need this for 4.2.
- [ ] Find the existing logger and metrics conventions; follow them.

## 4. Task 4.1: Enforce four-eyes in `apply_auto_approval_to_patch`

### 4.1.1 Required behavior

When `settings.repair_require_four_eyes` is true, before any state transition:

1. **Self-approval block.** If the patch has a known proposer and the approving identity matches the proposer, return blocked with reason `four_eyes_policy_violation`.
2. **Independent validation required.** If `provenance["feedback_validation_status"] != "VALIDATED"`, return blocked with reason `missing_independent_validation`.

Blocked return shape (keep consistent with the existing return dict):

```python
{"approved": False, "activated": False, "reason": "<reason code>"}
```

A blocked patch must stay `PENDING` so it appears in the human review queue. Do not mark it rejected.

When `repair_require_four_eyes` is false, behavior is unchanged.

### 4.1.2 Reference implementation

Place at the top of the function, before the existing logic:

```python
from app.config import get_settings
settings = get_settings()

if getattr(settings, "repair_require_four_eyes", False):
    prov = patch.provenance if isinstance(patch.provenance, dict) else {}
    proposer = prov.get("proposer_username")

    if proposer and actor == proposer:
        logger.warning(
            "FOUR_EYES_AUTO_APPROVAL_BLOCKED: patch=%s proposer=%s", patch.patch_id, proposer
        )
        return {"approved": False, "activated": False, "reason": "four_eyes_policy_violation"}

    if prov.get("feedback_validation_status") != "VALIDATED":
        logger.warning(
            "AUTO_APPROVAL_BLOCKED: patch=%s reason=missing_independent_validation", patch.patch_id
        )
        return {"approved": False, "activated": False, "reason": "missing_independent_validation"}

# ...existing auto-approval logic continues
```

### 4.1.3 Known weakness in the reference code: handle it

`actor` here is the fixed string `"hands_free_auto_repair"`. A human proposer's username will essentially never equal it, so check 1 as written is close to a no-op. The check that actually protects the policy is check 2 (independent validation).

Do this:
- Keep check 1 for correctness (it costs nothing and covers a future human-actor caller).
- Additionally compare the proposer against any validator identity recorded in provenance, **if** Phase 2.1 writes one (for example a `feedback_validated_by` key). Block with `four_eyes_policy_violation` when they match. If no such key exists, skip this comparison and leave a `TODO(phase2.1)`.
- When `proposer_username` is absent, do not silently pass. Follow the spec (proceed to check 2), but emit a `FOUR_EYES_PROPOSER_UNKNOWN` warning log and increment a counter so the gap is visible. Mention this in the PR as an open question for the maintainers.

### 4.1.4 Caller handling (`repair_integration.py`)

- [ ] The caller must treat `approved: False` as a normal outcome, not an error. No exception, no retry loop, no marking the patch failed.
- [ ] Log the `reason` and leave the patch `PENDING` for human review.
- [ ] Check any code that assumes `approved` is always true after an eligible result, and fix it.
- [ ] Ensure no activation or serving-mode side effects happen on a blocked result.

## 5. Task 4.2: Configuration validation

### 5.1 Required rules

Add to the `Settings` model validator (`mode="after"`), appended to the existing `errors` list. Keep every existing validation. When `repair_auto_approve_enabled` is true:

| Rule | Error message |
|---|---|
| `repair_require_human_approval` must be true | `repair_require_human_approval must be True when auto-approval is enabled (ensures fallback to human review for edge cases)` |
| `repair_require_four_eyes` must be true | `repair_require_four_eyes must be True when auto-approval is enabled (ensures independent review even for automated approvals)` |
| `repair_confidence_threshold` must be `>= 0.98` | `repair_confidence_threshold must be >= 0.98 for auto-approval (current implementation lacks feedback correctness validation)` |

Raise a single `ValueError` with all errors joined, in the repo's existing format:

```python
if errors:
    raise ValueError(
        "Configuration validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
    )
```

When `repair_auto_approve_enabled` is false, none of these rules apply.

### 5.2 Critical: the current defaults violate rule 3

`repair_confidence_threshold` currently defaults to `0.95`, and `repair_auto_approve_enabled` defaults to `True`. Adding the validator as specified would make the app **fail to start with default settings**.

You must resolve this deliberately, not by loosening the validator. Required change:

- Raise the default `repair_confidence_threshold` to `0.98`.
- Update every override found in the prerequisite search (`.env*`, compose, CI, Helm, fixtures, `conftest.py`) that sets a threshold below `0.98` while auto-approval is on, or that sets either `require_*` flag to false while auto-approval is on. For each, either fix the value or explicitly set `repair_auto_approve_enabled=False` where the test or environment does not need auto-approval.
- List every file changed for this reason in the PR description.

Do not change the `repair_auto_approve_enabled` default in this phase unless the maintainers ask. Mention in the PR that turning it off by default is the safer alternative.

### 5.3 Interaction with Phase 1.2

`is_auto_approve_eligible` already takes `max(0.95, threshold, floor)`. With the new default of `0.98`, the floor becomes `0.98` automatically. Do not edit Phase 1.2 code. Add a test confirming the effective threshold is `0.98` under default settings.

## 6. Observability

Use the repo's existing logging and metrics libraries. Do not add new ones.

**Logs**
- `FOUR_EYES_AUTO_APPROVAL_BLOCKED` (patch id, proposer)
- `AUTO_APPROVAL_BLOCKED` (patch id, reason)
- `FOUR_EYES_PROPOSER_UNKNOWN` (patch id)
- Do not log feedback text or claim text. IDs and reason codes only.

**Counters**
- `auto_approval_blocked_total{reason="four_eyes_policy_violation|missing_independent_validation"}`
- `four_eyes_violation_total` (every attempted self-approval)
- `four_eyes_proposer_unknown_total`

**Alerting hooks (define the metric; wire alerts only if the repo already has alert config)**
- Alert on any `four_eyes_violation_total` increase (RCA: alert on any attempted self-approval).

## 7. Tests

Place beside existing tests and match their style.

**Unit: `apply_auto_approval_to_patch`**
- [ ] four-eyes on, proposer equals actor → blocked, reason `four_eyes_policy_violation`, patch still `PENDING`
- [ ] four-eyes on, status `VALIDATED`, independent proposer → proceeds to existing logic
- [ ] four-eyes on, status missing, `FAILED`, or `REQUIRES_HUMAN_REVIEW` → blocked, `missing_independent_validation`
- [ ] four-eyes on, proposer unknown → warning logged, counter incremented, outcome decided by validation status
- [ ] validator identity equals proposer (if that key exists) → blocked
- [ ] four-eyes off → behavior identical to before
- [ ] provenance is not a dict (None, string) → fails closed to `missing_independent_validation`, no exception
- [ ] blocked result triggers no activation side effect

**Unit: caller**
- [ ] `approved: False` is handled without exception or retry and the patch stays `PENDING`

**Unit: config validation**
- [ ] auto-approve on + human approval off → error with that message
- [ ] auto-approve on + four-eyes off → error with that message
- [ ] auto-approve on + threshold `0.979` → error; `0.98` → passes (boundary)
- [ ] all three violations at once → one `ValueError` listing all three
- [ ] auto-approve off → no errors regardless of the other values
- [ ] default `Settings()` constructs successfully
- [ ] effective eligibility threshold is `0.98` under defaults

**Regression**
- [ ] manual `/api/governance/approve` four-eyes behavior unchanged
- [ ] full existing suite passes. Where a test relied on auto-approval with the old `0.95` threshold or with `require_*` flags off, update its fixture and note it in the PR.

**Integration**
- [ ] feedback submitted by user A produces a pending patch; auto-approval attempt is blocked and the patch appears in the human review queue
- [ ] same flow with `feedback_validation_status="VALIDATED"` set by an independent validator is auto-approved (only once Phase 2.1 exists; otherwise simulate by setting provenance directly)

## 8. Dependency on Phase 2.1: expected behavior until it lands

Nothing currently writes `feedback_validation_status`. Until Phase 2.1 is merged, check 2 in 4.1 blocks **every** auto-approval when four-eyes is on. This matches the RCA's intent (block auto-approval until the validation framework exists) but it is a visible behavior change. Therefore:

- State this clearly in the PR description.
- Do not add a bypass, a default of `"VALIDATED"`, or a feature flag that skips check 2.
- Do not write `feedback_validation_status` anywhere in this phase.

## 9. Acceptance criteria

1. With `repair_require_four_eyes=True`, no patch is auto-approved without `feedback_validation_status == "VALIDATED"`.
2. A proposer can never be the approving or validating identity of their own patch.
3. Blocked patches remain `PENDING` and reach human review; no exceptions or retries result.
4. The app refuses to start when auto-approval is enabled with `repair_require_human_approval=False`, `repair_require_four_eyes=False`, or `repair_confidence_threshold < 0.98`, with one error message listing all violations.
5. The app starts normally with default settings (default threshold now `0.98`).
6. Every repo location that overrode these settings unsafely has been updated and listed in the PR.
7. Manual approval behavior is unchanged.
8. All tests in section 7 pass with no regressions.

## 10. Suggested commit order

1. Config: default threshold to `0.98`, fixture and env updates (5.2), so the suite stays green
2. Config validator (5.1) + its tests
3. `apply_auto_approval_to_patch` four-eyes enforcement (4.1.1 to 4.1.3) + tests
4. Caller handling (4.1.4) + tests
5. Logging and metrics (section 6)
6. Integration tests and PR description (include prerequisite findings, list of changed overrides, the Phase 2.1 behavior note, and the open question on unknown proposers)

## 11. Notes and risks for the agent

- **Fail closed.** Missing or malformed provenance means blocked, never approved.
- **Do not weaken the validator to make tests pass.** Fix the fixture instead.
- **Silent startup failures are the main deployment risk.** An environment that sets a threshold below `0.98` will now crash at boot. Surface that in the PR so it is checked before release.
- **Unrelated issue in the RCA (flag, do not fix here):** the Phase 2.2 sample builds a Cypher query with an f-string containing `attribute`. That is a Cypher-injection risk. Use an allow-list of attribute names or parameterized queries when that phase is implemented.
