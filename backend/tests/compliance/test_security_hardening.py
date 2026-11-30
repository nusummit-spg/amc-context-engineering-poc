# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
test_security_hardening.py
==========================
Tests sliding window rate limiting, RBAC role enforcement, and encryption.
"""
from types import SimpleNamespace
import pytest
from app.compliance.security import InMemoryRateLimiter, ComplianceDataEncryptor, get_client_role, resolve_user_role
from app.models.compliance_models import Role
from fastapi import HTTPException


def test_rate_limiter_sliding_window():
    limiter = InMemoryRateLimiter()
    client = "192.168.1.100"

    # Allow 3 requests
    assert limiter.is_allowed(client, max_requests=3, window_seconds=10) is True
    assert limiter.is_allowed(client, max_requests=3, window_seconds=10) is True
    assert limiter.is_allowed(client, max_requests=3, window_seconds=10) is True

    # 4th request in window should be blocked
    assert limiter.is_allowed(client, max_requests=3, window_seconds=10) is False

    # Different client should still be allowed
    assert limiter.is_allowed("192.168.1.101", max_requests=3, window_seconds=10) is True


def test_evidence_encryption_decryption():
    encryptor = ComplianceDataEncryptor(secret_key="test_secret_key_123")
    plain = "Confidential Holdings Report: Reliance 18.2% Allocation"

    encrypted = encryptor.encrypt_evidence(plain)
    assert encrypted != plain
    assert len(encrypted) > 10

    decrypted = encryptor.decrypt_evidence(encrypted)
    assert decrypted == plain


def test_rbac_role_parsing():
    with pytest.raises(HTTPException) as exc_info:
        get_client_role("admin")
    assert exc_info.value.status_code == 401

    assert resolve_user_role(SimpleNamespace(role="admin")) == Role.ADMIN
    assert resolve_user_role(SimpleNamespace(role="resolver")) == Role.RESOLVER
    assert resolve_user_role(SimpleNamespace(role="reviewer")) == Role.REVIEWER
    assert resolve_user_role(SimpleNamespace(role="viewer")) == Role.VIEWER
    assert resolve_user_role(SimpleNamespace(role="unauthorized_hacker")) == Role.VIEWER
