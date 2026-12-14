#!/usr/bin/env python3
"""Idempotent setup for the two dedicated Phase 3 Risk Desk demo Auth accounts (Task 4).

Uses the server-only Supabase Auth Admin API (``/auth/v1/admin/users``) to create or
confirm two distinct demo identities (analyst = maker, head of risk = checker) and
optionally synchronize their ``public.workspace_members`` rows.

Security invariants:
- Passwords come strictly from arguments or deployment environment variables
  (``DESK_DEMO_MAKER_PASSWORD``, ``DESK_DEMO_CHECKER_PASSWORD``).
- Never logs, prints, or returns passwords, service keys, or database credentials.
- Never sets roles via mutable ``user_metadata``; roles live in ``workspace_members``.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable
from uuid import UUID

import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.repository import resolve_credentials, supabase_headers

DEFAULT_TIMEOUT_SECONDS = 15.0


def _admin_headers(service_key: str) -> dict[str, str]:
    """Headers for Supabase Auth Admin API (supports both ``sb_secret_`` and legacy JWT keys)."""
    headers = dict(supabase_headers(service_key))
    headers.pop("Prefer", None)
    return headers


def _raise_for_admin_status(resp: Any, action: str) -> None:
    if resp.status_code < 300:
        return
    raise RuntimeError(f"Supabase Auth admin {action} failed (HTTP {resp.status_code})")


def _list_existing_users(
    http: Any,
    supabase_url: str,
    headers: dict[str, str],
    timeout: float,
) -> dict[str, dict[str, Any]]:
    by_email: dict[str, dict[str, Any]] = {}
    for page in range(1, 101):
        resp = http.get(
            f"{supabase_url}/auth/v1/admin/users",
            headers=headers,
            params={"page": page, "per_page": 200},
            timeout=timeout,
        )
        _raise_for_admin_status(resp, "list_users")
        data = resp.json()
        users = data.get("users") if isinstance(data, dict) else data
        if not isinstance(users, list):
            raise RuntimeError("Malformed Auth user listing")
        for user in users:
            if isinstance(user, dict) and user.get("email"):
                by_email[str(user["email"]).strip().lower()] = user
        if len(users) < 200:
            return by_email
    raise RuntimeError("Auth listing exceeds setup page bound; no accounts changed")


def _upsert_auth_user(
    http: Any,
    supabase_url: str,
    headers: dict[str, str],
    *,
    email: str,
    password: str,
    existing: dict[str, Any] | None,
    timeout: float,
) -> tuple[str, str]:
    if existing is None:
        resp = http.post(
            f"{supabase_url}/auth/v1/admin/users",
            headers=headers,
            json={
                "email": email,
                "password": password,
                "email_confirm": True,
                "user_metadata": {"desk_demo": True},
            },
            timeout=timeout,
        )
        _raise_for_admin_status(resp, f"create_user({email})")
        created = resp.json()
        user_id = str(created.get("id") or (created.get("user") or {}).get("id") or "")
        if not user_id:
            raise RuntimeError(f"Supabase Auth create_user({email}) returned no user id")
        return user_id, "created"

    user_id = str(existing["id"])
    resp = http.put(
        f"{supabase_url}/auth/v1/admin/users/{user_id}",
        headers=headers,
        json={
            "email": email,
            "password": password,
            "email_confirm": True,
        },
        timeout=timeout,
    )
    _raise_for_admin_status(resp, f"update_user({email})")
    return user_id, "updated"


def _sync_workspace_memberships(
    database_url: str,
    workspace_id: UUID | None,
    maker_id: UUID,
    checker_id: UUID,
    *,
    connect_fn: Callable[..., Any] | None = None,
) -> UUID:
    if connect_fn is None:
        import psycopg

        connect_fn = psycopg.connect

    with connect_fn(database_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM public.workspaces WHERE kind='demo' AND retired_at IS NULL "
                "AND (%s::uuid IS NULL OR id=%s::uuid) FOR UPDATE",
                (workspace_id, workspace_id),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError("Demo memberships require the active demo workspace")
            workspace_id = UUID(str(row[0]))
            cur.execute(
                """
                INSERT INTO public.workspace_members (workspace_id, user_id, role)
                VALUES (%s, %s, 'maker'), (%s, %s, 'checker')
                ON CONFLICT (workspace_id, user_id)
                DO UPDATE SET role = EXCLUDED.role
                """,
                (workspace_id, maker_id, workspace_id, checker_id),
            )
        conn.commit()
    return workspace_id


def setup_demo_accounts(
    *,
    maker_email: str,
    checker_email: str,
    maker_password: str | None = None,
    checker_password: str | None = None,
    workspace_id: UUID | None = None,
    supabase_url: str | None = None,
    service_key: str | None = None,
    database_url: str | None = None,
    session: Any | None = None,
    connect_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently create/confirm the demo maker and checker Auth accounts and memberships."""
    m_email = (maker_email or "").strip().lower()
    c_email = (checker_email or "").strip().lower()
    if not m_email or "@" not in m_email:
        raise ValueError("maker_email must be a valid email address")
    if not c_email or "@" not in c_email:
        raise ValueError("checker_email must be a valid email address")
    if m_email == c_email:
        raise ValueError("maker_email and checker_email must be distinct identities")

    ws_uuid = (
        workspace_id
        if (workspace_id is None or isinstance(workspace_id, UUID))
        else UUID(str(workspace_id))
    )

    if dry_run:
        return {
            "dry_run": True,
            "workspace_id": str(ws_uuid) if ws_uuid else None,
            "maker": {"email": m_email, "user_id": None, "role": "maker", "status": "dry_run"},
            "checker": {"email": c_email, "user_id": None, "role": "checker", "status": "dry_run"},
            "memberships_synced": False,
        }

    db_url = (database_url or os.getenv("DESK_MAINTENANCE_DATABASE_URL", "")).strip()
    if not db_url:
        raise ValueError("Demo membership setup requires DESK_MAINTENANCE_DATABASE_URL")

    m_pass = (maker_password if maker_password is not None else os.getenv("DESK_DEMO_MAKER_PASSWORD", "")).strip()
    c_pass = (checker_password if checker_password is not None else os.getenv("DESK_DEMO_CHECKER_PASSWORD", "")).strip()
    if not m_pass or not c_pass:
        raise ValueError(
            "Demo passwords must be provided via arguments or DESK_DEMO_MAKER_PASSWORD / DESK_DEMO_CHECKER_PASSWORD"
        )

    if supabase_url is None or service_key is None:
        resolved_url, resolved_key = resolve_credentials(secret_scope=None)
        supabase_url = supabase_url if supabase_url is not None else resolved_url
        service_key = service_key if service_key is not None else resolved_key

    url = (supabase_url or "").strip().rstrip("/")
    key = (service_key or "").strip()
    if not url or not key:
        raise EnvironmentError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required")

    http = session if session is not None else requests.Session()
    headers = _admin_headers(key)
    existing = _list_existing_users(http, url, headers, float(timeout))

    maker_uid_str, maker_status = _upsert_auth_user(
        http,
        url,
        headers,
        email=m_email,
        password=m_pass,
        existing=existing.get(m_email),
        timeout=float(timeout),
    )
    checker_uid_str, checker_status = _upsert_auth_user(
        http,
        url,
        headers,
        email=c_email,
        password=c_pass,
        existing=existing.get(c_email),
        timeout=float(timeout),
    )

    ws_uuid = _sync_workspace_memberships(
        db_url,
        ws_uuid,
        UUID(maker_uid_str),
        UUID(checker_uid_str),
        connect_fn=connect_fn,
    )

    return {
        "dry_run": False,
        "workspace_id": str(ws_uuid) if ws_uuid else None,
        "maker": {"email": m_email, "user_id": maker_uid_str, "role": "maker", "status": maker_status},
        "checker": {"email": c_email, "user_id": checker_uid_str, "role": "checker", "status": checker_status},
        "memberships_synced": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotently provision Phase 3 Risk Desk demo accounts.")
    parser.add_argument("--maker-email", default=os.getenv("DESK_DEMO_MAKER_EMAIL", ""))
    parser.add_argument("--checker-email", default=os.getenv("DESK_DEMO_CHECKER_EMAIL", ""))
    parser.add_argument("--workspace-id", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    result = setup_demo_accounts(
        maker_email=args.maker_email,
        checker_email=args.checker_email,
        workspace_id=UUID(args.workspace_id) if args.workspace_id else None,
        database_url=os.getenv("DESK_MAINTENANCE_DATABASE_URL"),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
