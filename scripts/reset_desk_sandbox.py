#!/usr/bin/env python3
"""Nightly demo sandbox rotation and 7-day retention purge (Phase 3 Task 6).

Executes owner-only PostgreSQL maintenance procedures:
  - ``public.desk_rotate_demo(p_now timestamptz) RETURNS uuid``
  - ``public.desk_purge_retired_demo(p_now timestamptz) RETURNS integer``

Security invariants:
- Connects ONLY via the dedicated ``DESK_MAINTENANCE_DATABASE_URL`` secret, never via
  ``SUPABASE_SERVICE_ROLE_KEY`` or browser/API keys.
- Never prints or returns database URLs or credentials.
- Never modifies or purges the ``system`` workspace.
- Retains retired demo workspaces for 7 full days; purges only generations strictly older
  than 7 days (``retired_at < now - interval '7 days'``) by dropping their entire expired
  audit partition before removing workspace data.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable
from uuid import UUID

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.contracts import (
    CallSnapshot,
    EXPORT_SCHEMA_VERSION,
    PolicyItem,
    PolicySnapshot,
    PolicyVersion,
    UTC,
    VN_TIMEZONE,
    ensure_utc,
    today_vn,
)
from risk.desk.export import build_export, encode_artifact_files


def _prebuild_cloned_call_only_artifact(
    conn: Any,
    workspace_id: UUID,
    now_utc: datetime,
    *,
    export_inputs: dict[str, Any] | None = None,
) -> str | None:
    """Build and persist the ``call_only`` export artifact via maintenance-only RPCs."""
    with conn.cursor() as cur:
        data = export_inputs
        if data is None:
            cur.execute("SELECT public.desk_maintenance_read_export_inputs(%s)", (workspace_id,))
            row = cur.fetchone()
            data = row[0] if row else None
        if not isinstance(data, dict):
            return None

        if data.get("existing_artifact_id"):
            return str(data["existing_artifact_id"])

        pv_raw = data.get("policy_version")
        snap_raw = data.get("call_snapshot")
        items_raw = data.get("policy_items") or []
        if not pv_raw or not snap_raw:
            return None

        policy = PolicySnapshot(
            version=PolicyVersion.model_validate(pv_raw),
            items=tuple(PolicyItem.model_validate(it) for it in items_raw),
        )
        calls = CallSnapshot.model_validate(snap_raw)

        artifact = build_export(
            policy,
            calls,
            batch_id=None,
            schema_version=EXPORT_SCHEMA_VERSION,
            config_hash=data.get("config_hash"),
            model_version=data.get("model_version"),
            ltv_basis=calls.ltv_basis.value,
            created_at=now_utc,
        )
        artifact_payload = {
            "id": str(artifact.id),
            "package_kind": "call_only",
            "batch_id": None,
            "policy_id": str(artifact.policy_id),
            "call_snapshot_id": str(artifact.call_snapshot_id),
            "schema_version": artifact.schema_version,
            "files": encode_artifact_files(artifact.files),
            "manifest": artifact.manifest,
        }
        cur.execute(
            "SELECT public.desk_maintenance_store_call_artifact(%s, %s::jsonb)",
            (workspace_id, json.dumps(artifact_payload)),
        )
        inserted = cur.fetchone()
        return str(inserted[0]) if inserted and inserted[0] is not None else str(artifact.id)


def rotate_demo_workspace(
    now: datetime | None = None,
    *,
    database_url: str | None = None,
    dry_run: bool = False,
    connect_fn: Callable[..., Any] | None = None,
    prebuild_call_export: bool = True,
) -> dict[str, Any]:
    """Rotate the active demo workspace from system state and purge retired demos > 7 days old."""
    ts_utc = datetime.now(UTC) if now is None else ensure_utc(now)
    ts_ict = ts_utc.astimezone(VN_TIMEZONE)
    cutoff_utc = ts_utc - timedelta(days=7)

    base_summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "now_utc": ts_utc.isoformat(),
        "now_ict": ts_ict.isoformat(),
        "ict_date": today_vn(ts_utc).isoformat(),
        "retention_cutoff_utc": cutoff_utc.isoformat(),
    }

    if dry_run:
        return {
            **base_summary,
            "active_workspace_id": None,
            "generation": None,
            "purged_count": 0,
            "call_export_artifact_id": None,
        }

    db_url = (
        database_url
        if database_url is not None
        else os.getenv("DESK_MAINTENANCE_DATABASE_URL", "")
    ).strip()
    if not db_url:
        raise ValueError(
            "Nightly demo sandbox rotation requires DESK_MAINTENANCE_DATABASE_URL "
            "(dedicated maintenance DB login; never use SUPABASE_SERVICE_ROLE_KEY)."
        )

    if connect_fn is None:
        import psycopg

        connect_fn = psycopg.connect

    with connect_fn(db_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public.desk_rotate_demo(%s)", (ts_utc,))
            new_ws_id = UUID(str(cur.fetchone()[0]))
            cur.execute("SELECT public.desk_purge_retired_demo(%s)", (ts_utc,))
            purged_count = int(cur.fetchone()[0])
            cur.execute("SELECT public.desk_maintenance_read_export_inputs(%s)", (new_ws_id,))
            export_inputs = cur.fetchone()[0]
            generation = int(export_inputs["generation"])
        artifact_id = (
            _prebuild_cloned_call_only_artifact(conn, new_ws_id, ts_utc, export_inputs=export_inputs)
            if prebuild_call_export
            else None
        )
        conn.commit()

    return {
        **base_summary,
        "active_workspace_id": str(new_ws_id),
        "generation": generation,
        "purged_count": purged_count,
        "call_export_artifact_id": artifact_id,
    }


def _parse_utc_iso(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00").replace("z", "+00:00")
    return ensure_utc(datetime.fromisoformat(text))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rotate the Risk Desk public demo sandbox nightly and purge expired generations.")
    parser.add_argument("--now", default=None, help="Explicit timezone-aware UTC ISO timestamp (default: current UTC)")
    parser.add_argument("--dry-run", action="store_true", help="Print UTC/ICT schedule mapping and retention cutoff without DB changes")
    args = parser.parse_args(argv)

    result = rotate_demo_workspace(
        _parse_utc_iso(args.now),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
