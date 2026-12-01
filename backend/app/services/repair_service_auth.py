"""Service-to-service Bearer authentication helper for Repair Engine microservice requests."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Dict, List, Optional


def build_repair_service_headers(
    scopes: Optional[List[str]] = None,
    *,
    auth_token: Optional[str] = None,
    service_name: str = "amc-context-engine",
    tenant_id: Optional[str] = None,
    ttl_minutes: int = 15,
) -> Dict[str, str]:
    """Build Authorization Bearer headers for Repair Engine HTTP calls.

    Uses least-privilege scoped service tokens (default: `patch_read`, `patch_create`)
    signed with `REPAIR_SERVICE_SECRET` unless an explicit caller `auth_token` is supplied.
    """
    if auth_token:
        return {"Authorization": f"Bearer {auth_token}"}

    target_scopes = scopes or ["patch_read", "patch_create"]
    secret = os.getenv("REPAIR_SERVICE_SECRET", "development-secret-change-in-production")

    try:
        from amc_repair.auth import issue_service_token

        token, _ = issue_service_token(
            service_name=service_name,
            scopes=target_scopes,
            tenant_id=tenant_id,
            secret=secret,
            ttl_minutes=ttl_minutes,
        )
        return {"Authorization": f"Bearer {token}"}
    except Exception:
        now = int(time.time())
        payload = {
            "token_type": "service",
            "service_name": service_name,
            "scopes": target_scopes,
            "tenant_id": tenant_id,
            "iat": now,
            "exp": now + ttl_minutes * 60,
            "iss": os.getenv("REPAIR_TOKEN_ISSUER", "amc-context-engine"),
            "aud": os.getenv("REPAIR_TOKEN_AUDIENCE", "repair-service"),
        }
        payload_b64 = (
            base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            .rstrip(b"=")
            .decode("ascii")
        )
        sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
        return {"Authorization": f"Bearer {payload_b64}.{sig_b64}"}


def build_repair_user_headers(
    username: str,
    roles: Optional[List[str]] = None,
    *,
    tenant_id: Optional[str] = None,
    ttl_minutes: int = 15,
) -> Dict[str, str]:
    """Build a short-lived delegated user Bearer header for Repair Engine governance calls.

    Preserves the server-verified human identity (`sub`/`username`) so the Repair
    Engine enforces four-eyes checks and records accurate approver/promoter audit trails.
    """
    secret = os.getenv("REPAIR_SERVICE_SECRET", "development-secret-change-in-production")
    now = int(time.time())
    payload = {
        "token_type": "delegation",
        "sub": username,
        "username": username,
        "user_id": username,
        "roles": roles or ["reviewer", "admin"],
        "tenant_id": tenant_id,
        "iat": now,
        "exp": now + ttl_minutes * 60,
        "iss": os.getenv("REPAIR_TOKEN_ISSUER", "amc-context-engine"),
        "aud": os.getenv("REPAIR_TOKEN_AUDIENCE", "repair-service"),
    }
    payload_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return {"Authorization": f"Bearer {payload_b64}.{sig_b64}"}
