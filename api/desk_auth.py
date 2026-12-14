"""Supabase Auth bearer verification and workspace role resolution (Phase 3 Task 4).

Security invariants:
- Bearer tokens are verified server-side against Supabase Auth ``/auth/v1/user``.
- Roles are resolved strictly from ``public.workspace_members``; caller-supplied roles
  and mutable JWT ``user_metadata`` / ``app_metadata`` claims are never trusted.
- Missing Authorization header resolves to a read-only visitor (``authenticated=False``).
- Malformed or expired/revoked bearer tokens raise ``DeskAuthError`` (HTTP 401).
- Never accepts bearer tokens in query parameters and never leaks tokens or service keys.
"""
from __future__ import annotations

import os
import base64
import json
from typing import Any, Protocol
from uuid import UUID

import requests

from risk.desk.contracts import DemoLoginInfo, DeskActor
from risk.desk.repository import DeskRepository, DeskRepositoryError, resolve_credentials
from risk.desk.workflow import DeskAuthError, DeskServiceUnavailableError

AUTH_TIMEOUT_SECONDS = 5.0


class _MemberReader(Protocol):
    def page(
        self,
        table: str,
        workspace_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


def _parse_bearer_token(authorization: str | None) -> str | None:
    """Extract bearer token from Authorization header, or None for anonymous visitor."""
    if authorization is None:
        return None
    raw = authorization.strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise DeskAuthError("Invalid Authorization header; expected 'Bearer <token>'")
    token = parts[1].strip()
    if not token or any(ch.isspace() for ch in token):
        raise DeskAuthError("Invalid Authorization header; empty or malformed bearer token")
    return token


def _resolve_auth_endpoint(
    supabase_url: str | None = None,
    apikey: str | None = None,
) -> tuple[str, str]:
    url = (supabase_url or os.getenv("SUPABASE_URL", "")).strip().rstrip("/")
    key = (
        apikey
        or os.getenv("SUPABASE_ANON_KEY", "").strip()
        or os.getenv("VITE_SUPABASE_ANON_KEY", "").strip()
        or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    )
    if not url or not key:
        resolved_url, resolved_key = resolve_credentials(secret_scope=None)
        url = url or resolved_url
        key = key or resolved_key
    if not url or not key:
        raise DeskServiceUnavailableError("Supabase Auth configuration is unavailable on the server")
    return url, key


def resolve_actor(
    authorization: str | None,
    workspace_id: UUID,
    *,
    repo: _MemberReader | None = None,
    supabase_url: str | None = None,
    apikey: str | None = None,
    session: Any | None = None,
    timeout: float = AUTH_TIMEOUT_SECONDS,
) -> DeskActor:
    """Validate optional bearer token via Supabase Auth and resolve workspace role from DB.

    No bearer header -> read-only visitor.
    Malformed/invalid/expired bearer -> ``DeskAuthError`` (HTTP 401).
    Valid bearer with no row in ``workspace_members`` -> authenticated read-only visitor.
    """
    ws_uuid = workspace_id if isinstance(workspace_id, UUID) else UUID(str(workspace_id))
    token = _parse_bearer_token(authorization)
    if token is None:
        return DeskActor(
            user_id=None,
            email=None,
            role="visitor",
            workspace_id=ws_uuid,
            authenticated=False,
        )

    auth_url, auth_apikey = _resolve_auth_endpoint(supabase_url=supabase_url, apikey=apikey)
    http = session if session is not None else requests.Session()
    try:
        resp = http.get(
            f"{auth_url}/auth/v1/user",
            headers={
                "apikey": auth_apikey,
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            timeout=float(timeout),
        )
    except Exception as exc:  # noqa: BLE001
        raise DeskServiceUnavailableError("Unable to reach Supabase Auth service") from exc

    if resp.status_code in (401, 403):
        raise DeskAuthError("Invalid or expired authentication token")
    if resp.status_code >= 500:
        raise DeskServiceUnavailableError("Authentication service temporarily unavailable")
    if resp.status_code >= 300:
        raise DeskAuthError("Authentication token rejected")

    try:
        user_payload = resp.json()
    except ValueError as exc:
        raise DeskServiceUnavailableError("Malformed response from authentication service") from exc

    if not isinstance(user_payload, dict) or not user_payload.get("id"):
        raise DeskAuthError("Authentication response missing user identity")

    try:
        user_id = UUID(str(user_payload["id"]))
    except ValueError as exc:
        raise DeskAuthError("Authentication response contains invalid user ID") from exc

    email_raw = user_payload.get("email")
    email = str(email_raw).strip() if isinstance(email_raw, str) and email_raw.strip() else None

    # Strictly resolve role from public.workspace_members; ignore user_metadata/app_metadata/JWT role.
    member_repo: _MemberReader = repo if repo is not None else DeskRepository()
    try:
        page = member_repo.page(
            "workspace_members",
            ws_uuid,
            cursor=None,
            limit=1,
            filters={"user_id": user_id},
        )
    except DeskRepositoryError as exc:
        raise DeskServiceUnavailableError("Failed to verify workspace membership") from exc

    items = page.get("items") or []
    role = "visitor"
    if items:
        db_role = str(items[0].get("role") or "").strip().lower()
        if db_role in ("maker", "checker"):
            role = db_role

    return DeskActor(
        user_id=user_id,
        email=email,
        role=role,  # type: ignore[arg-type]
        workspace_id=ws_uuid,
        authenticated=True,
    )


def get_demo_login_info() -> DemoLoginInfo:
    """Return intentionally public demo credentials and public anon key (never secrets)."""
    supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/") or None
    anon_raw = (
        os.getenv("SUPABASE_ANON_KEY", "").strip()
        or os.getenv("VITE_SUPABASE_ANON_KEY", "").strip()
    )
    # Never expose a service/secret key even if misconfigured in SUPABASE_ANON_KEY.
    supabase_anon_key = None
    if anon_raw.startswith("sb_publishable_"):
        supabase_anon_key = anon_raw
    elif anon_raw.count(".") == 2:
        # This only classifies public configuration, never authenticates a user.
        try:
            encoded = anon_raw.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            if isinstance(claims, dict) and claims.get("role") == "anon":
                supabase_anon_key = anon_raw
        except (ValueError, UnicodeError):
            pass

    maker_email = os.getenv("DESK_DEMO_MAKER_EMAIL", "").strip() or None
    maker_password = os.getenv("DESK_DEMO_MAKER_PASSWORD", "").strip() or None
    checker_email = os.getenv("DESK_DEMO_CHECKER_EMAIL", "").strip() or None
    checker_password = os.getenv("DESK_DEMO_CHECKER_PASSWORD", "").strip() or None

    enabled = bool(supabase_url and supabase_anon_key and maker_email and checker_email)
    return DemoLoginInfo(
        enabled=enabled,
        maker_email=maker_email,
        maker_password=maker_password,
        checker_email=checker_email,
        checker_password=checker_password,
        supabase_url=supabase_url,
        supabase_anon_key=supabase_anon_key,
    )
