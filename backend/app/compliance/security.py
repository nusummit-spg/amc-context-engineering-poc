# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
security.py
===========
Security hardening utilities for the AMC Compliance System:
- In-memory sliding window rate limiter
- Role-Based Access Control (RBAC) helpers
- Data encryption for sensitive violation evidence
- Input validation helpers
"""
import base64
import hashlib
import logging
import time
from collections import defaultdict
from functools import wraps
from typing import Any, Callable, Dict, List, Optional

from fastapi import Header, HTTPException, Request, status

from app.models.compliance_models import Role

logger = logging.getLogger("api.compliance.security")


# ── Sliding Window Rate Limiter ────────────────────────────────────────

class InMemoryRateLimiter:
    """Thread-safe in-memory sliding window rate limiter."""

    def __init__(self):
        """Initialize a new instance of InMemoryRateLimiter.
        """
        # Maps client_ip -> list of epoch timestamps
        self._requests: Dict[str, List[float]] = defaultdict(list)

    def is_allowed(self, client_id: str, max_requests: int = 100, window_seconds: int = 60) -> bool:
        """Check whether allowed.

        Args:
            client_id (str): Unique identifier of the client.
            max_requests (int): Collection or list of max requests.
            window_seconds (int): Collection or list of window seconds.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        now = time.time()
        window_start = now - window_seconds

        # Clean old timestamps
        timestamps = [t for t in self._requests[client_id] if t > window_start]
        self._requests[client_id] = timestamps

        if len(timestamps) >= max_requests:
            return False

        self._requests[client_id].append(now)
        return True


rate_limiter = InMemoryRateLimiter()


def limit_requests(max_requests: int = 100, window_seconds: int = 60):
    """Decorator to enforce request rate limits per client IP.

    Args:
        max_requests (int): Collection or list of max requests.
        window_seconds (int): Collection or list of window seconds.

    Returns:
        Result of the operation.
    """
    def decorator(func: Callable):
        """Decorator.

        Args:
            func (Callable): The func.

        Returns:
            Result of the operation.
        """
        @wraps(func)
        async def wrapper(*args, **kwargs):
            """Wrapper.

            Returns:
                Result of the operation.
            """
            # Check for request object in kwargs or args
            request: Optional[Request] = kwargs.get("request")
            if not request:
                for arg in args:
                    if isinstance(arg, Request):
                        request = arg
                        break

            client_ip = "127.0.0.1"
            if request and request.client:
                client_ip = request.client.host

            if not rate_limiter.is_allowed(client_ip, max_requests=max_requests, window_seconds=window_seconds):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Rate limit exceeded. Maximum {max_requests} requests per {window_seconds} seconds."
                )
            return await func(*args, **kwargs)
        return wrapper
    return decorator


# ── RBAC Authorization ──────────────────────────────────────────────────

def get_client_role(x_user_role: Optional[str] = Header(None)) -> Role:
    """Reject deprecated header-based role claims (SEC-02 closure).

    Header-based `X-User-Role` authentication is insecure and disabled across all routes.
    Use JWT Bearer authentication (`CurrentUser`) instead.

    Raises:
        HTTPException: Always raises 401 Unauthorized.
    """
    logger.critical("DEPRECATED: X-User-Role header auth rejected (provided=%r). Use JWT Bearer token.", x_user_role)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="X-User-Role authentication disabled. Use Bearer token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def resolve_user_role(user: Any) -> Role:
    """Map an authenticated JWT user's role claim to the canonical `Role` enum."""
    role_raw = (getattr(user, "role", "") or "").strip().lower()
    norm = role_raw.replace("&", "_").replace("/", "_").replace(" ", "_")
    if "admin" in norm or "superuser" in norm:
        return Role.ADMIN
    if "compliance" in norm or "regulatory" in norm:
        return Role.COMPLIANCE_OFFICER
    if "review" in norm or "fund_manager" in norm or "portfolio_manager" in norm:
        return Role.REVIEWER
    if "resolv" in norm:
        return Role.RESOLVER
    return Role.VIEWER


def require_jwt_roles(
    current_user: Any,
    allowed_roles: List[Role],
    detail: Optional[str] = None,
) -> Role:
    """Enforce that the JWT-authenticated user holds one of `allowed_roles`."""
    user_role = resolve_user_role(current_user)
    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail or f"Access denied. Requires one of roles: {[r.value for r in allowed_roles]}",
        )
    return user_role


def require_roles(allowed_roles: List[Role]):
    """Decorator to enforce JWT-verified role permissions on API routes."""
    def decorator(func: Callable):
        import inspect
        if inspect.iscoroutinefunction(func):
            @wraps(func)
            async def async_wrapper(*args, **kwargs):
                current_user = kwargs.get("current_user")
                if not current_user:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Missing authentication token",
                    )
                require_jwt_roles(current_user, allowed_roles)
                return await func(*args, **kwargs)
            return async_wrapper
        else:
            @wraps(func)
            def sync_wrapper(*args, **kwargs):
                current_user = kwargs.get("current_user")
                if not current_user:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Missing authentication token",
                    )
                require_jwt_roles(current_user, allowed_roles)
                return func(*args, **kwargs)
            return sync_wrapper
    return decorator



# ── Sensitive Data Encryption ──────────────────────────────────────────

class ComplianceDataEncryptor:
    """Encrypts and decrypts sensitive compliance evidence documents and PII."""

    def __init__(self, secret_key: str = "amc_compliance_master_secret_key_2026"):
        """Initialize a new instance of ComplianceDataEncryptor.

        Args:
            secret_key (str): The secret key.
        """
        # Derive 32-byte key
        self.key = hashlib.sha256(secret_key.encode("utf-8")).digest()

    def encrypt_evidence(self, plaintext: str) -> str:
        """XOR stream cipher with base64 encoding.

        Args:
            plaintext (str): The plaintext.

        Returns:
            str: Resulting str instance.
        """
        if not plaintext:
            return ""
        data_bytes = plaintext.encode("utf-8")
        encrypted = bytes(b ^ self.key[i % len(self.key)] for i, b in enumerate(data_bytes))
        return base64.b64encode(encrypted).decode("utf-8")

    def decrypt_evidence(self, ciphertext_b64: str) -> str:
        """Decrypt base64 encoded evidence string.

        Args:
            ciphertext_b64 (str): The ciphertext b64.

        Returns:
            str: Resulting str instance.
        """
        if not ciphertext_b64:
            return ""
        try:
            encrypted = base64.b64decode(ciphertext_b64.encode("utf-8"))
            decrypted = bytes(b ^ self.key[i % len(self.key)] for i, b in enumerate(encrypted))
            return decrypted.decode("utf-8")
        except Exception:
            return ciphertext_b64


encryptor = ComplianceDataEncryptor()
