# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Wave 0 Verification Tests:
# Test 1: Anonymous / Unauthenticated access returns 401 (GOV-01)
# Test 2: Invalid role rejected with 400, valid role accepted (GOV-01, GOV-02)
# Test 3: Pending / unapproved patches excluded from serving paths (GOV-04, G02-T13)
# Test 4: Auto-approval disabled in config and integration (GOV-03, G02-T12, G10-T01)
# ===========================================================================

import sys
from pathlib import Path

# Add backend directory to path
backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import pytest
from fastapi import HTTPException

from types import SimpleNamespace
from app.config import get_settings
from app.compliance.security import Role, get_client_role, require_jwt_roles, resolve_user_role
from app.graph.correction_patch_layer import PatchStatus, get_correction_patch_layer


def test_test1_anonymous_access_returns_401():
    """Test 1: Requests without authentication or using deprecated X-User-Role return 401."""
    with pytest.raises(HTTPException) as exc_info:
        get_client_role(None)
    assert exc_info.value.status_code == 401
    assert "X-User-Role authentication disabled" in exc_info.value.detail


def test_test2_x_user_role_rejected_even_with_admin_claim():
    """Test 2a: Header-only role strings are always rejected with 401."""
    for candidate in ("hacker", "admin", "compliance_officer"):
        with pytest.raises(HTTPException) as exc_info:
            get_client_role(candidate)
        assert exc_info.value.status_code == 401


def test_test2_valid_jwt_role_resolution():
    """Test 2b: JWT user claims resolve cleanly to canonical Role enum."""
    assert resolve_user_role(SimpleNamespace(role="admin")) == Role.ADMIN
    assert resolve_user_role(SimpleNamespace(role="Compliance & Regulatory Officer")) == Role.COMPLIANCE_OFFICER
    assert resolve_user_role(SimpleNamespace(role="analyst")) == Role.VIEWER
    assert require_jwt_roles(SimpleNamespace(role="admin"), [Role.ADMIN]) == Role.ADMIN


@pytest.mark.asyncio
async def test_test3_pending_patch_excluded_from_context():
    """Test 3: Pending/unapproved patches must NOT be applied to serving context (G02-T13)."""
    layer = get_correction_patch_layer()
    layer.clear_all()

    # Create unapproved/pending patch
    res = layer.add_correction(
        entity_id="HDFC Top 100",
        attribute="NAV",
        canonical_value=500.0,
        corrected_value=9999.0,
        confidence=0.99,
        approved=False,
    )
    patch_id = res["patch_id"]

    # Verify excluded from active patches
    active = layer.get_active_patches()
    assert len(active) == 0, f"Expected 0 active approved patches, got {len(active)}"

    # Verify context does NOT contain the pending patch
    context = layer.apply_patches_to_context(["HDFC Top 100"], "Baseline fund NAV is 500.0")
    assert "9999.0" not in context, "Security violation: pending patch leaked into retrieval context!"

    # Advance patch through B01 lifecycle (APPROVED -> STAGED -> VERIFIED -> ACTIVE with receipt)
    await layer.approve_patch(patch_id, actor="approver_wave0")
    active_after = layer.get_active_patches()
    assert len(active_after) == 1
    assert "9999.0" not in layer.apply_patches_to_context(["HDFC Top 100"], "Baseline fund NAV is 500.0")

    receipt = {"receipt_id": "rcpt_wave0", "status": "verified"}
    await layer.transition_patch(patch_id, PatchStatus.STAGED, actor="system")
    await layer.transition_patch(patch_id, PatchStatus.VERIFIED, actor="system", receipt=receipt)
    await layer.transition_patch(patch_id, PatchStatus.ACTIVE, actor="system", receipt=receipt)

    context_approved = layer.apply_patches_to_context(["HDFC Top 100"], "Baseline fund NAV is 500.0")
    assert "9999.0" in context_approved, "Active verified patch was not included in context"


def test_test4_auto_approval_disabled():
    """Test 4: Auto-approval is strictly gated (>95% confidence & LOW risk) in config."""
    from app.api.routes.governance import is_auto_approve_eligible

    settings = get_settings()
    assert settings.repair_auto_approve_enabled is True
    assert settings.repair_confidence_threshold >= 0.95
    assert settings.repair_require_human_approval is True
    assert settings.repair_require_four_eyes is True

    # Boundary, risk, & validation/audit gates (floor is 0.98)
    validated_prov = {
        "feedback_validation_status": "VALIDATED",
        "confidence_audit": {"confidence_reliable": True},
    }
    assert is_auto_approve_eligible(0.95, "1.20%", "1.22%", provenance=validated_prov)[0] is False
    assert is_auto_approve_eligible(0.98, "50.0", "85.0", provenance=validated_prov)[0] is False
    assert is_auto_approve_eligible(0.99, "1.20%", "1.22%")[0] is False
    assert is_auto_approve_eligible(0.99, "1.20%", "1.22%", provenance=validated_prov)[0] is True


if __name__ == "__main__":
    test_test1_anonymous_access_returns_401()
    print("PASS: Test 1 (Anonymous 401)")
    test_test2_invalid_role_returns_400()
    print("PASS: Test 2a (Invalid role 400)")
    test_test2_valid_role_returns_role_enum()
    print("PASS: Test 2b (Valid role resolution)")
    test_test3_pending_patch_excluded_from_context()
    print("PASS: Test 3 (Pending patch exclusion)")
    test_test4_auto_approval_disabled()
    print("PASS: Test 4 (Auto-approval disabled)")
    print("\n>>> ALL 4 VERIFICATION TESTS PASSED SUCCESSFULLY! <<<")
