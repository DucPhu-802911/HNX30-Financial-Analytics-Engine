"""Task 5 tests: approved-batch export, operational call-only export, manifest integrity, and SQL gate."""
from __future__ import annotations

import base64
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping
import uuid

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import api.desk_routes as desk_routes
import api.main as api_main
from risk.desk.contracts import (
    CallDataQuality,
    CallRow,
    CallSnapshot,
    CallStatus,
    DeskActor,
    ExportPackageKind,
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    PolicyVersion,
)
from risk.desk.repository import DeskRepositoryError
from tests.desk.conftest import SCHEMA_SQL_PATH

EXPORT_MIGRATION_SQL_PATH = REPO_ROOT / "supabase" / "migrations" / "20261215_desk_exports.sql"
VISITOR_ACTOR_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")

EXPECTED_POLICY_CSV_COLUMNS = [
    "schema_version",
    "workspace_id",
    "batch_id",
    "policy_id",
    "policy_version",
    "as_of",
    "exchange",
    "ticker",
    "ratio_pct",
]

EXPECTED_CALLS_CSV_COLUMNS = [
    "schema_version",
    "workspace_id",
    "snapshot_id",
    "policy_id",
    "as_of",
    "account_id",
    "loan_vnd",
    "approved_collateral_now_vnd",
    "approved_collateral_stress_vnd",
    "ltv_now",
    "ltv_stress",
    "status_now",
    "status_stress",
    "shortfall_vnd",
    "zero_capacity",
    "data_quality",
]


# ---------------------------------------------------------------------------
# Helpers for deterministic test fixtures
# ---------------------------------------------------------------------------
def _make_policy_snapshot(
    *,
    workspace_id: uuid.UUID,
    policy_id: uuid.UUID,
    version: int,
    as_of: date,
    source_kind: PolicySourceKind,
    batch_id: uuid.UUID | None,
    approved_by: uuid.UUID | None,
    items: list[tuple[str, str, Decimal]],
    approved_at: datetime | None = None,
    parent_id: uuid.UUID | None = None,
) -> PolicySnapshot:
    ts = approved_at or datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)
    pv = PolicyVersion(
        workspace_id=workspace_id,
        id=policy_id,
        version=version,
        parent_id=parent_id,
        batch_id=batch_id,
        as_of=as_of,
        approved_by=approved_by,
        approved_at=ts,
        source_kind=source_kind,
    )
    policy_items = tuple(
        PolicyItem(
            workspace_id=workspace_id,
            policy_id=policy_id,
            exchange=ex,  # type: ignore[arg-type]
            ticker=tk,
            ratio_pct=ratio,
        )
        for ex, tk, ratio in items
    )
    return PolicySnapshot(version=pv, items=policy_items)


def _make_call_snapshot(
    *,
    workspace_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    policy_id: uuid.UUID,
    as_of: date,
    rows: list[CallRow],
    book_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    data_mode: str = "full_market_live",
    created_at: datetime | None = None,
) -> CallSnapshot:
    return CallSnapshot(
        workspace_id=workspace_id,
        id=snapshot_id,
        as_of=as_of,
        policy_id=policy_id,
        book_id=book_id or uuid.uuid4(),
        run_id=run_id or uuid.uuid4(),
        data_mode=data_mode,
        rows=rows,
        content_hash="call-snap-hash-01",
        created_at=created_at or datetime(2026, 12, 11, 9, 5, 0, tzinfo=timezone.utc),
    )


def _sample_call_rows() -> list[CallRow]:
    return [
        CallRow(
            account_id="ACC-0002",
            loan_vnd=340_000_000,
            market_collateral_now_vnd=1_000_000_000,
            approved_collateral_now_vnd=500_000_000,
            approved_collateral_stress_vnd=465_000_000,
            ltv_now=0.68,
            ltv_stress=0.7311828,
            market_ltv_now=0.34,
            market_ltv_stress=0.3655914,
            status_now=CallStatus.OK,
            status_stress=CallStatus.MARGIN_CALL,
            shortfall_vnd=14_500_000,
            newly_crossing=True,
            zero_capacity=False,
            data_quality=CallDataQuality.OK,
            missing_tickers=[],
        ),
        CallRow(
            account_id="ACC-0001",
            loan_vnd=340_000_000,
            market_collateral_now_vnd=1_000_000_000,
            approved_collateral_now_vnd=500_000_000,
            approved_collateral_stress_vnd=450_000_000,
            ltv_now=0.68,
            ltv_stress=0.75555556,
            market_ltv_now=0.34,
            market_ltv_stress=0.37777778,
            status_now=CallStatus.OK,
            status_stress=CallStatus.MARGIN_CALL,
            shortfall_vnd=25_000_000,
            newly_crossing=True,
            zero_capacity=False,
            data_quality=CallDataQuality.OK,
            missing_tickers=[],
        ),
        CallRow(
            account_id="ACC-ZERO",
            loan_vnd=100_000_000,
            market_collateral_now_vnd=200_000_000,
            approved_collateral_now_vnd=0,
            approved_collateral_stress_vnd=0,
            ltv_now=None,
            ltv_stress=None,
            market_ltv_now=0.5,
            market_ltv_stress=0.55555556,
            status_now=CallStatus.FORCE_SELL,
            status_stress=CallStatus.FORCE_SELL,
            shortfall_vnd=100_000_000,
            newly_crossing=False,
            zero_capacity=True,
            data_quality=CallDataQuality.OK,
            missing_tickers=[],
        ),
        CallRow(
            account_id="ACC-MISS",
            loan_vnd=50_000_000,
            market_collateral_now_vnd=0,
            approved_collateral_now_vnd=0,
            approved_collateral_stress_vnd=0,
            ltv_now=None,
            ltv_stress=None,
            market_ltv_now=None,
            market_ltv_stress=None,
            status_now=CallStatus.DATA_MISSING,
            status_stress=CallStatus.DATA_MISSING,
            shortfall_vnd=0,
            newly_crossing=False,
            zero_capacity=False,
            data_quality=CallDataQuality.DATA_MISSING,
            missing_tickers=["HBS"],
        ),
    ]


# ---------------------------------------------------------------------------
# In-memory repository mirroring desk_register_export for pure-Python API tests
# ---------------------------------------------------------------------------
class _InMemoryExportRepo:
    def __init__(self) -> None:
        from risk.desk.export import build_export, encode_artifact_files

        now = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)
        now_iso = now.isoformat().replace("+00:00", "Z")
        as_of = date(2026, 12, 11)

        self.demo_ws_id = uuid.uuid4()
        self.retired_ws_id = uuid.uuid4()
        self.system_ws_id = uuid.uuid4()
        self.maker_id = uuid.uuid4()
        self.checker_id = uuid.uuid4()
        self.book_id = uuid.uuid4()
        self.run_id = uuid.uuid4()

        self.pol_v1_id = uuid.uuid4()
        self.pol_v2_id = uuid.uuid4()
        self.pol_v3_id = uuid.uuid4()

        self.draft_batch_id = uuid.uuid4()
        self.submitted_batch_id = uuid.uuid4()
        self.rejected_batch_id = uuid.uuid4()
        self.approved_batch_v2_id = uuid.uuid4()
        self.approved_batch_v3_id = uuid.uuid4()

        self.snap_v1_id = uuid.uuid4()
        self.snap_v2_id = uuid.uuid4()
        self.snap_v3_id = uuid.uuid4()

        self.workspaces: dict[str, dict[str, Any]] = {
            str(self.demo_ws_id): {
                "id": str(self.demo_ws_id),
                "kind": "demo",
                "created_at": now_iso,
                "retired_at": None,
                "generation": 2,
                "current_policy_id": str(self.pol_v1_id),
                "source_run_id": str(self.run_id),
            },
            str(self.retired_ws_id): {
                "id": str(self.retired_ws_id),
                "kind": "demo",
                "created_at": now_iso,
                "retired_at": now_iso,
                "generation": 1,
                "current_policy_id": str(self.pol_v1_id),
                "source_run_id": str(self.run_id),
            },
            str(self.system_ws_id): {
                "id": str(self.system_ws_id),
                "kind": "system",
                "created_at": now_iso,
                "retired_at": None,
                "generation": 1,
                "current_policy_id": None,
                "source_run_id": None,
            },
        }
        self.members: list[dict[str, Any]] = [
            {"workspace_id": str(self.demo_ws_id), "user_id": str(self.maker_id), "role": "maker", "created_at": now_iso},
            {"workspace_id": str(self.demo_ws_id), "user_id": str(self.checker_id), "role": "checker", "created_at": now_iso},
            {"workspace_id": str(self.retired_ws_id), "user_id": str(self.maker_id), "role": "maker", "created_at": now_iso},
        ]
        self.desk_runs: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.run_id),
                "as_of": as_of.isoformat(),
                "input_hash": "hash-dec11",
                "evidence": {"official_ineligible": []},
                "data_mode": "full_market_live",
                "model_version": "0.1.0",
                "config_hash": "cfg-1",
                "created_at": now_iso,
            }
        ]

        # Policies: v1 bootstrap, v2 approved batch (HBS 40%, AAA 50%), v3 approved batch (HBS 0%, AAA 40%)
        self.pol_v1 = _make_policy_snapshot(
            workspace_id=self.demo_ws_id,
            policy_id=self.pol_v1_id,
            version=1,
            as_of=as_of,
            source_kind=PolicySourceKind.BOOTSTRAP,
            batch_id=None,
            approved_by=None,
            items=[("HNX", "HBS", Decimal("40")), ("HOSE", "AAA", Decimal("50"))],
            approved_at=now,
        )
        self.pol_v2 = _make_policy_snapshot(
            workspace_id=self.demo_ws_id,
            policy_id=self.pol_v2_id,
            version=2,
            as_of=as_of,
            source_kind=PolicySourceKind.APPROVED_BATCH,
            batch_id=self.approved_batch_v2_id,
            approved_by=self.checker_id,
            parent_id=self.pol_v1_id,
            items=[("HNX", "HBS", Decimal("40")), ("HOSE", "AAA", Decimal("50"))],
            approved_at=now,
        )
        self.pol_v3 = _make_policy_snapshot(
            workspace_id=self.demo_ws_id,
            policy_id=self.pol_v3_id,
            version=3,
            as_of=as_of,
            source_kind=PolicySourceKind.APPROVED_BATCH,
            batch_id=self.approved_batch_v3_id,
            approved_by=self.checker_id,
            parent_id=self.pol_v2_id,
            items=[("HNX", "HBS", Decimal("0")), ("HOSE", "AAA", Decimal("40"))],
            approved_at=now,
        )

        self.policy_versions: list[dict[str, Any]] = [
            p.version.model_dump(mode="json") for p in (self.pol_v1, self.pol_v2)
        ]
        self.policy_items: list[dict[str, Any]] = [
            item.model_dump(mode="json") for p in (self.pol_v1, self.pol_v2) for item in p.items
        ]

        self.batches: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.draft_batch_id),
                "maker_id": str(self.maker_id),
                "base_policy_id": str(self.pol_v1_id),
                "run_id": str(self.run_id),
                "revision": 1,
                "status": "draft",
                "checker_id": None,
                "checker_reason": None,
                "created_at": now_iso,
                "updated_at": now_iso,
                "submitted_at": None,
                "reviewed_at": None,
                "exported_at": None,
            },
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.submitted_batch_id),
                "maker_id": str(self.maker_id),
                "base_policy_id": str(self.pol_v1_id),
                "run_id": str(self.run_id),
                "revision": 2,
                "status": "submitted",
                "checker_id": None,
                "checker_reason": None,
                "created_at": now_iso,
                "updated_at": now_iso,
                "submitted_at": now_iso,
                "reviewed_at": None,
                "exported_at": None,
            },
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.rejected_batch_id),
                "maker_id": str(self.maker_id),
                "base_policy_id": str(self.pol_v1_id),
                "run_id": str(self.run_id),
                "revision": 3,
                "status": "rejected",
                "checker_id": str(self.checker_id),
                "checker_reason": "needs revision",
                "created_at": now_iso,
                "updated_at": now_iso,
                "submitted_at": now_iso,
                "reviewed_at": now_iso,
                "exported_at": None,
            },
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.approved_batch_v2_id),
                "maker_id": str(self.maker_id),
                "base_policy_id": str(self.pol_v1_id),
                "run_id": str(self.run_id),
                "revision": 3,
                "status": "approved",
                "checker_id": str(self.checker_id),
                "checker_reason": "approved v2",
                "created_at": now_iso,
                "updated_at": now_iso,
                "submitted_at": now_iso,
                "reviewed_at": now_iso,
                "exported_at": None,
            },
        ]

        rows = _sample_call_rows()
        self.snap_v1 = _make_call_snapshot(
            workspace_id=self.demo_ws_id,
            snapshot_id=self.snap_v1_id,
            policy_id=self.pol_v1_id,
            as_of=as_of,
            rows=rows,
            book_id=self.book_id,
            run_id=self.run_id,
            created_at=now,
        )
        self.snap_v2 = _make_call_snapshot(
            workspace_id=self.demo_ws_id,
            snapshot_id=self.snap_v2_id,
            policy_id=self.pol_v2_id,
            as_of=as_of,
            rows=rows,
            book_id=self.book_id,
            run_id=self.run_id,
            created_at=now,
        )
        self.call_snapshots: list[dict[str, Any]] = [
            self.snap_v1.model_dump(mode="json"),
            self.snap_v2.model_dump(mode="json"),
        ]

        # Prebuild immutable export artifacts (as Task 6 will do in Actions).
        art_call_v1 = build_export(
            self.pol_v1,
            self.snap_v1,
            batch_id=None,
            config_hash="cfg-1",
            model_version="0.1.0",
            created_at=now,
        )
        art_batch_v2 = build_export(
            self.pol_v2,
            self.snap_v2,
            batch_id=self.approved_batch_v2_id,
            config_hash="cfg-1",
            model_version="0.1.0",
            created_at=now,
        )
        art_call_v2 = build_export(
            self.pol_v2,
            self.snap_v2,
            batch_id=None,
            config_hash="cfg-1",
            model_version="0.1.0",
            created_at=now,
        )

        self.unregistered_artifact_id = art_batch_v2.id
        self.export_artifacts: list[dict[str, Any]] = [
            {
                "workspace_id": str(art.workspace_id),
                "id": str(art.id),
                "package_kind": art.package_kind.value,
                "batch_id": str(art.batch_id) if art.batch_id else None,
                "policy_id": str(art.policy_id),
                "call_snapshot_id": str(art.call_snapshot_id),
                "schema_version": art.schema_version,
                "files": encode_artifact_files(art.files),
                "manifest": art.manifest,
                "created_at": art.created_at.isoformat().replace("+00:00", "Z"),
            }
            for art in (art_call_v1, art_batch_v2, art_call_v2)
        ]

        # Pre-seed one registered export in retired workspace for read-only download test.
        ret_snap_id = uuid.uuid4()
        ret_snap = _make_call_snapshot(
            workspace_id=self.retired_ws_id,
            snapshot_id=ret_snap_id,
            policy_id=self.pol_v1_id,
            as_of=as_of,
            rows=rows[:1],
            book_id=self.book_id,
            run_id=self.run_id,
            created_at=now,
        )
        ret_art = build_export(None, ret_snap, batch_id=None, config_hash="cfg-1", model_version="0.1.0", created_at=now)
        self.retired_export_id = uuid.uuid4()
        self.export_artifacts.append(
            {
                "workspace_id": str(self.retired_ws_id),
                "id": str(ret_art.id),
                "package_kind": ret_art.package_kind.value,
                "batch_id": None,
                "policy_id": str(ret_art.policy_id),
                "call_snapshot_id": str(ret_art.call_snapshot_id),
                "schema_version": ret_art.schema_version,
                "files": encode_artifact_files(ret_art.files),
                "manifest": ret_art.manifest,
                "created_at": ret_art.created_at.isoformat().replace("+00:00", "Z"),
            }
        )
        self.exports: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.retired_ws_id),
                "id": str(self.retired_export_id),
                "artifact_id": str(ret_art.id),
                "actor_id": str(VISITOR_ACTOR_ID),
                "idempotency_key": str(uuid.uuid4()),
                "created_at": now_iso,
            }
        ]
        self.audit_log: list[dict[str, Any]] = []

    def get_active_demo_workspace(self) -> dict[str, Any] | None:
        for ws in self.workspaces.values():
            if ws["kind"] == "demo" and ws["retired_at"] is None:
                return ws
        return None

    def page(
        self,
        table: str,
        workspace_id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ws_str = str(workspace_id)
        if table == "workspaces":
            rows = [self.workspaces[ws_str]] if ws_str in self.workspaces else []
        else:
            src = {
                "workspace_members": self.members,
                "desk_runs": self.desk_runs,
                "policy_versions": self.policy_versions,
                "policy_items": self.policy_items,
                "batches": self.batches,
                "call_snapshots": self.call_snapshots,
                "export_artifacts": self.export_artifacts,
                "exports": self.exports,
                "audit_log": self.audit_log,
            }[table]
            rows = [r for r in src if str(r.get("workspace_id")) == ws_str]
        if filters:
            for k, v in filters.items():
                target = None if v is None else str(v)
                rows = [r for r in rows if (r.get(k) is None if target is None else str(r.get(k)) == target)]
        return {"items": rows[:limit], "next_cursor": None, "limit": limit, "workspace_id": ws_str}

    def _is_regulatory_ineligible(self, ws_str: str, ticker: str) -> bool:
        runs = sorted(
            [r for r in self.desk_runs if r["workspace_id"] == ws_str],
            key=lambda r: (r["as_of"], r["created_at"]),
            reverse=True,
        )
        if not runs:
            return False
        latest = runs[0].get("evidence") or {}
        off = latest.get("official_ineligible") or []
        return ticker.upper() in {str(x).upper() for x in off}

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        if name != "desk_register_export":
            raise AssertionError(f"Unexpected RPC {name}")

        ws_str = str(params["p_workspace_id"])
        actor_id = str(params["p_actor_id"])
        batch_id = None if params.get("p_batch_id") is None else str(params["p_batch_id"])
        snap_id = str(params["p_call_snapshot_id"])
        idem = str(params["p_idempotency_key"])

        ws = self.workspaces.get(ws_str)
        if not ws:
            raise DeskRepositoryError("[DESK_NOT_FOUND] Unknown workspace", status_code=400, code="P0002")
        if ws["kind"] == "system":
            raise DeskRepositoryError("[DESK_FORBIDDEN] System workspace forbidden", status_code=400, code="42501")
        if ws["retired_at"] is not None:
            active = self.get_active_demo_workspace()
            raise DeskRepositoryError(
                "[DESK_CONFLICT] Retired workspace",
                status_code=400,
                code="55000",
                hint=f"active_workspace_id={active['id']}" if active else "",
            )

        member = next((m for m in self.members if m["workspace_id"] == ws_str and m["user_id"] == actor_id), None)
        if batch_id is not None:
            if not member:
                raise DeskRepositoryError("[DESK_FORBIDDEN] Authenticated member required", status_code=400, code="42501")
            actor_role = member["role"]
        else:
            actor_role = member["role"] if member else "visitor"

        # Idempotency check
        existing = next(
            (e for e in self.exports if e["workspace_id"] == ws_str and e["idempotency_key"] == idem),
            None,
        )
        if existing:
            art = next(a for a in self.export_artifacts if a["id"] == existing["artifact_id"])
            expected_kind = "approved_batch" if batch_id is not None else "call_only"
            if (
                art["package_kind"] != expected_kind
                or art["batch_id"] != batch_id
                or art["call_snapshot_id"] != snap_id
                or existing["actor_id"] != actor_id
            ):
                raise DeskRepositoryError(
                    "[DESK_CONFLICT] Idempotency key reused with different export request",
                    status_code=400,
                    code="55000",
                )
            ev = next(
                (a for a in self.audit_log if a["entity_type"] == "export" and a["entity_id"] == existing["id"]),
                None,
            )
            pol = next(p for p in self.policy_versions if p["id"] == art["policy_id"])
            return {
                "export_id": existing["id"],
                "artifact_id": art["id"],
                "workspace_id": ws_str,
                "package_kind": art["package_kind"],
                "batch_id": art["batch_id"],
                "policy_id": art["policy_id"],
                "policy_version": pol["version"],
                "call_snapshot_id": art["call_snapshot_id"],
                "as_of": art["manifest"]["as_of"],
                "schema_version": art["schema_version"],
                "historical_policy": bool((ev or {}).get("after_state", {}).get("historical_policy", False)),
                "current_policy_id": ws["current_policy_id"],
                "actor_id": actor_id,
                "actor_role": (ev or {}).get("actor_role", actor_role),
                "idempotency_key": idem,
                "replayed": True,
                "status_code": 200,
                "files": sorted([f["filename"] for f in art["manifest"]["files"]] + ["manifest.json"]),
                "manifest": art["manifest"],
                "audit_event_ids": [ev["event_id"]] if ev else [],
                "created_at": existing["created_at"],
            }

        snap = next((s for s in self.call_snapshots if s["workspace_id"] == ws_str and s["id"] == snap_id), None)
        if not snap:
            raise DeskRepositoryError("[DESK_NOT_FOUND] Call snapshot not found", status_code=400, code="P0002")

        historical_policy = False
        if batch_id is not None:
            batch = next((b for b in self.batches if b["workspace_id"] == ws_str and b["id"] == batch_id), None)
            if not batch:
                boot = next(
                    (
                        p
                        for p in self.policy_versions
                        if p["workspace_id"] == ws_str and p["id"] == batch_id and p["source_kind"] == "bootstrap"
                    ),
                    None,
                )
                if boot:
                    raise DeskRepositoryError(
                        "[DESK_CONFLICT] Bootstrap policy cannot be exported as approved batch",
                        status_code=400,
                        code="55000",
                    )
                raise DeskRepositoryError("[DESK_NOT_FOUND] Batch not found", status_code=400, code="P0002")
            if batch["status"] not in ("approved", "exported"):
                raise DeskRepositoryError(
                    f"[DESK_CONFLICT] Batch in status {batch['status']} cannot be exported",
                    status_code=400,
                    code="55000",
                )
            pol = next(
                (p for p in self.policy_versions if p["workspace_id"] == ws_str and p["batch_id"] == batch_id),
                None,
            )
            if not pol or pol["source_kind"] != "approved_batch":
                raise DeskRepositoryError("[DESK_CONFLICT] Policy not approved batch", status_code=400, code="55000")
            if snap["policy_id"] != pol["id"] or snap["as_of"] != pol["as_of"]:
                raise DeskRepositoryError(
                    "[DESK_CONFLICT] Call snapshot does not match approved policy_id/as_of",
                    status_code=400,
                    code="55000",
                )
            for item in self.policy_items:
                if (
                    item["workspace_id"] == ws_str
                    and item["policy_id"] == pol["id"]
                    and Decimal(str(item["ratio_pct"])) > 0
                    and self._is_regulatory_ineligible(ws_str, item["ticker"])
                ):
                    raise DeskRepositoryError(
                        f"[DESK_CONFLICT] Official exclusion blocks export for {item['ticker']}",
                        status_code=400,
                        code="55000",
                    )
            historical_policy = ws["current_policy_id"] != pol["id"]
            art = next(
                (
                    a
                    for a in self.export_artifacts
                    if a["workspace_id"] == ws_str
                    and a["package_kind"] == "approved_batch"
                    and a["batch_id"] == batch_id
                    and a["policy_id"] == pol["id"]
                    and a["call_snapshot_id"] == snap_id
                    and (a["manifest"].get("historical_policy") is True) == historical_policy
                ),
                None,
            )
            if not art:
                raise DeskRepositoryError("[DESK_CONFLICT] Prebuilt artifact unavailable", status_code=400, code="55000")
            old_status = batch["status"]
            if old_status == "approved":
                batch["status"] = "exported"
                batch["exported_at"] = datetime(2026, 12, 11, 9, 10, 0, tzinfo=timezone.utc).isoformat()
                batch["revision"] += 1
            action = "batch_exported"
        else:
            if ws["current_policy_id"] != snap["policy_id"]:
                raise DeskRepositoryError(
                    "[DESK_CONFLICT] Call snapshot does not match latest approved policy",
                    status_code=400,
                    code="55000",
                )
            pol = next(p for p in self.policy_versions if p["workspace_id"] == ws_str and p["id"] == snap["policy_id"])
            art = next(
                (
                    a
                    for a in self.export_artifacts
                    if a["workspace_id"] == ws_str
                    and a["package_kind"] == "call_only"
                    and a["batch_id"] is None
                    and a["policy_id"] == pol["id"]
                    and a["call_snapshot_id"] == snap_id
                    and (a["manifest"].get("historical_policy") is True) is False
                ),
                None,
            )
            if not art:
                raise DeskRepositoryError("[DESK_CONFLICT] Prebuilt call artifact unavailable", status_code=400, code="55000")
            action = "calls_exported"

        exp_id = str(uuid.uuid4())
        ev_id = str(uuid.uuid4())
        created_at = datetime(2026, 12, 11, 9, 10, 0, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        self.exports.append(
            {
                "workspace_id": ws_str,
                "id": exp_id,
                "artifact_id": art["id"],
                "actor_id": actor_id,
                "idempotency_key": idem,
                "created_at": created_at,
            }
        )
        self.audit_log.append(
            {
                "workspace_id": ws_str,
                "event_id": ev_id,
                "entity_type": "export",
                "entity_id": exp_id,
                "action": action,
                "actor_id": actor_id,
                "actor_role": actor_role,
                "before_state": None,
                "after_state": {
                    "export_id": exp_id,
                    "artifact_id": art["id"],
                    "package_kind": art["package_kind"],
                    "policy_id": pol["id"],
                    "call_snapshot_id": snap_id,
                    "historical_policy": historical_policy,
                },
                "reason": action,
                "request_id": str(uuid.uuid4()),
                "created_at": created_at,
            }
        )
        return {
            "export_id": exp_id,
            "artifact_id": art["id"],
            "workspace_id": ws_str,
            "package_kind": art["package_kind"],
            "batch_id": art["batch_id"],
            "policy_id": art["policy_id"],
            "policy_version": pol["version"],
            "call_snapshot_id": art["call_snapshot_id"],
            "as_of": art["manifest"]["as_of"],
            "schema_version": art["schema_version"],
            "historical_policy": historical_policy,
            "current_policy_id": ws["current_policy_id"],
            "actor_id": actor_id,
            "actor_role": actor_role,
            "idempotency_key": idem,
            "replayed": False,
            "status_code": 201,
            "files": sorted([f["filename"] for f in art["manifest"]["files"]] + ["manifest.json"]),
            "manifest": art["manifest"],
            "audit_event_ids": [ev_id],
            "created_at": created_at,
        }


@pytest.fixture()
def desk_export_api_env(monkeypatch):
    repo = _InMemoryExportRepo()

    def _fake_resolve_actor(authorization: str | None, workspace_id: uuid.UUID, **_kwargs) -> DeskActor:
        if authorization is None or not authorization.strip():
            return DeskActor(user_id=None, role="visitor", workspace_id=workspace_id, authenticated=False)
        token = authorization.removeprefix("Bearer ").strip()
        if token == "maker-token":
            return DeskActor(
                user_id=repo.maker_id,
                email="maker@demo.local",
                role="maker",
                workspace_id=workspace_id,
                authenticated=True,
            )
        if token == "checker-token":
            return DeskActor(
                user_id=repo.checker_id,
                email="checker@demo.local",
                role="checker",
                workspace_id=workspace_id,
                authenticated=True,
            )
        from risk.desk.workflow import DeskAuthError

        raise DeskAuthError("Invalid or expired authentication token")

    monkeypatch.setattr(desk_routes, "get_desk_repository", lambda: repo)
    monkeypatch.setattr(desk_routes, "resolve_actor", _fake_resolve_actor)
    return TestClient(api_main.app), repo


# ---------------------------------------------------------------------------
# 1. Review Focus #5: Gate, snapshot binding, manifest digests, retry, tamper
# ---------------------------------------------------------------------------
def test_export_gate_snapshot_and_manifest(desk_export_api_env) -> None:
    """Review Focus #5: unapproved/bootstrap/mismatched exports return 409; digests & retries are exact."""
    from risk.desk.export import (
        ExportVerificationError,
        build_export,
        verify_export_artifact,
    )

    client, repo = desk_export_api_env
    ws = repo.demo_ws_id
    maker_headers = lambda: {"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())}

    # Proposed (draft), submitted, rejected, and bootstrap policy exports ALL return 409.
    for blocked_id in (
        repo.draft_batch_id,
        repo.submitted_batch_id,
        repo.rejected_batch_id,
        repo.pol_v1_id,  # bootstrap baseline policy
    ):
        resp = client.post(
            f"/api/desk/workspaces/{ws}/batches/{blocked_id}/exports",
            headers=maker_headers(),
            json={"call_snapshot_id": str(repo.snap_v1_id)},
        )
        assert resp.status_code == 409, f"Expected 409 for {blocked_id}, got {resp.status_code}: {resp.text}"
        assert resp.headers.get("cache-control") == "no-store"

    # Pure builder also rejects bootstrap policy for batch export and policy/snapshot mismatch.
    with pytest.raises(ValueError):
        build_export(repo.pol_v1, repo.snap_v1, batch_id=repo.draft_batch_id)
    with pytest.raises(ValueError):
        build_export(repo.pol_v2, repo.snap_v1, batch_id=repo.approved_batch_v2_id)

    # Call-only export from v1 succeeds as anonymous visitor while an unrelated batch is still submitted.
    visitor_idem = str(uuid.uuid4())
    call_exp = client.post(
        f"/api/desk/workspaces/{ws}/calls/{repo.snap_v1_id}/exports",
        headers={"Idempotency-Key": visitor_idem},
        json={},
    )
    assert call_exp.status_code == 201, call_exp.text
    assert call_exp.headers.get("cache-control") == "no-store"
    call_body = call_exp.json()
    assert call_body["package_kind"] == "call_only"
    assert call_body["policy_id"] == str(repo.pol_v1_id)
    assert call_body["actor_id"] == str(VISITOR_ACTOR_ID)
    assert call_body["actor_role"] == "visitor"
    assert set(call_body["files"]) == {"calls.csv", "calls.json", "manifest.json"}
    assert "policy.csv" not in call_body["files"]
    assert "policy.json" not in call_body["files"]
    # Policy file download on call-only export returns 404.
    assert (
        client.get(f"/api/desk/workspaces/{ws}/exports/{call_body['export_id']}/files/policy.csv").status_code
        == 404
    )

    # Advance active workspace current_policy_id to approved v2.
    repo.workspaces[str(ws)]["current_policy_id"] = str(repo.pol_v2_id)

    # Approved v2 batch with call snapshot for v1 returns 409.
    mismatch = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers=maker_headers(),
        json={"call_snapshot_id": str(repo.snap_v1_id)},
    )
    assert mismatch.status_code == 409

    # Approved v2 batch with matching v2 call snapshot succeeds (201) and yields the exact 5 filenames.
    batch_idem = str(uuid.uuid4())
    ok = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": batch_idem},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert ok.status_code == 201, ok.text
    receipt = ok.json()
    assert receipt["package_kind"] == "approved_batch"
    assert receipt["batch_id"] == str(repo.approved_batch_v2_id)
    assert receipt["policy_id"] == str(repo.pol_v2_id)
    assert receipt["policy_version"] == 2
    assert receipt["call_snapshot_id"] == str(repo.snap_v2_id)
    assert receipt["historical_policy"] is False
    assert set(receipt["files"]) == {"policy.csv", "policy.json", "calls.csv", "calls.json", "manifest.json"}

    # Approval metadata on batch is retained while status transitions to exported.
    b_row = next(b for b in repo.batches if b["id"] == str(repo.approved_batch_v2_id))
    assert b_row["status"] == "exported"
    assert b_row["checker_id"] == str(repo.checker_id)
    assert b_row["checker_reason"] == "approved v2"
    assert b_row["reviewed_at"] is not None
    assert b_row["exported_at"] is not None

    # Download manifest and every payload file; recomputed sha256 equals manifest 64-char hex digest.
    export_id = receipt["export_id"]
    manifest_resp = client.get(f"/api/desk/workspaces/{ws}/exports/{export_id}/files/manifest.json")
    assert manifest_resp.status_code == 200
    assert manifest_resp.headers.get("cache-control") == "no-store"
    manifest = json.loads(manifest_resp.content.decode("utf-8"))
    assert manifest["schema_version"] == "desk-export/1"
    assert manifest["workspace_id"] == str(ws)
    assert manifest["batch_id"] == str(repo.approved_batch_v2_id)
    assert manifest["policy_id"] == str(repo.pol_v2_id)
    assert manifest["call_snapshot_id"] == str(repo.snap_v2_id)

    listed_names = [f["filename"] for f in manifest["files"]]
    assert "manifest.json" not in listed_names
    assert set(listed_names) == {"policy.csv", "policy.json", "calls.csv", "calls.json"}

    downloaded_first: dict[str, bytes] = {"manifest.json": manifest_resp.content}
    for entry in manifest["files"]:
        digest = entry["sha256"]
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"Invalid SHA-256 digest: {digest}"
        r = client.get(f"/api/desk/workspaces/{ws}/exports/{export_id}/files/{entry['filename']}")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-store"
        assert len(r.content) == entry["byte_count"]
        assert hashlib.sha256(r.content).hexdigest() == digest
        downloaded_first[entry["filename"]] = r.content

    # Retry with same Idempotency-Key returns 200, byte-identical payloads, and creates only one event.
    audit_count_before = len(repo.audit_log)
    export_count_before = len(repo.exports)
    retry = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": batch_idem},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert retry.status_code == 200
    assert retry.json()["replayed"] is True
    assert retry.json()["export_id"] == export_id
    assert len(repo.audit_log) == audit_count_before
    assert len(repo.exports) == export_count_before

    for fname, first_bytes in downloaded_first.items():
        r2 = client.get(f"/api/desk/workspaces/{ws}/exports/{export_id}/files/{fname}")
        assert r2.status_code == 200
        assert r2.content == first_bytes

    # Same Idempotency-Key with different snapshot returns 409.
    conflict_idem = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": batch_idem},
        json={"call_snapshot_id": str(repo.snap_v1_id)},
    )
    assert conflict_idem.status_code == 409

    # Tampering one byte fails verification (both in pure verifier and HTTP download).
    tampered = dict(downloaded_first)
    orig = tampered["policy.csv"]
    tampered["policy.csv"] = bytes([orig[0] ^ 0x01]) + orig[1:]
    with pytest.raises(ExportVerificationError):
        verify_export_artifact(tampered, manifest)

    # Mismatched historical_policy label between manifest and policy.json/calls.json also fails verification.
    mismatched_manifest = dict(manifest, historical_policy=True)
    mismatched_files = dict(downloaded_first)
    mismatched_files["manifest.json"] = (
        json.dumps(mismatched_manifest, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    )
    with pytest.raises(ExportVerificationError):
        verify_export_artifact(mismatched_files, mismatched_manifest)

    art_row = next(a for a in repo.export_artifacts if a["id"] == receipt["artifact_id"])
    art_row["files"]["policy.csv"]["data"] = base64.b64encode(tampered["policy.csv"]).decode("ascii")
    tampered_download = client.get(f"/api/desk/workspaces/{ws}/exports/{export_id}/files/policy.csv")
    assert tampered_download.status_code != 200


# ---------------------------------------------------------------------------
# 2. Regulatory evidence re-check & historical artifact immutability
# ---------------------------------------------------------------------------
def test_export_rechecks_regulatory_evidence(desk_export_api_env) -> None:
    """Approved positive HBS followed by official exclusion blocks new export 409; old bytes stay intact."""
    client, repo = desk_export_api_env
    ws = repo.demo_ws_id
    repo.workspaces[str(ws)]["current_policy_id"] = str(repo.pol_v2_id)

    # First export succeeds while HBS is not yet excluded.
    first = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert first.status_code == 201
    first_receipt = first.json()
    art_row = next(a for a in repo.export_artifacts if a["id"] == first_receipt["artifact_id"])
    retained_bytes_before = base64.b64decode(art_row["files"]["policy.csv"]["data"])
    retained_hash_before = hashlib.sha256(retained_bytes_before).hexdigest()

    # Later official exchange notice excludes HBS (newer desk_run).
    repo.desk_runs.append(
        {
            "workspace_id": str(ws),
            "id": str(uuid.uuid4()),
            "as_of": "2026-12-12",
            "input_hash": "hash-dec12-hbs-excluded",
            "evidence": {"official_ineligible": ["HBS"]},
            "data_mode": "full_market_live",
            "model_version": "0.1.0",
            "config_hash": "cfg-1",
            "created_at": "2026-12-12T09:00:00Z",
        }
    )

    # New policy export is blocked 409 because v2 has HBS=40% > 0%.
    blocked = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert blocked.status_code == 409

    # Retained historical artifact bytes are never rewritten.
    retained_bytes_after = base64.b64decode(art_row["files"]["policy.csv"]["data"])
    assert retained_bytes_after == retained_bytes_before
    assert hashlib.sha256(retained_bytes_after).hexdigest() == retained_hash_before


# ---------------------------------------------------------------------------
# 3. Units, nulls, deterministic encoding, JSON envelopes, and CSV safety
# ---------------------------------------------------------------------------
def test_export_units_nulls_and_csv_safety() -> None:
    """Ratio 50 stays 50, VND 25000000 stays 25000000, null LTV is empty/null, formulas rejected."""
    from risk.desk.export import build_export, verify_export_artifact

    ws_id = uuid.uuid4()
    pol_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    book_id = uuid.uuid4()
    run_id = uuid.uuid4()
    as_of = date(2026, 12, 11)
    ts = datetime(2026, 12, 11, 9, 5, 0, tzinfo=timezone.utc)

    # Deliberately unsorted policy items (HOSE before HNX, ZZZ before AAA) to verify stable ordering.
    policy = _make_policy_snapshot(
        workspace_id=ws_id,
        policy_id=pol_id,
        version=2,
        as_of=as_of,
        source_kind=PolicySourceKind.APPROVED_BATCH,
        batch_id=batch_id,
        approved_by=checker_id,
        items=[
            ("HOSE", "ZZZ", Decimal("25.50")),
            ("HOSE", "AAA", Decimal("50.00")),
            ("HNX", "HBS", Decimal("0.00")),
        ],
        approved_at=ts,
    )
    calls = _make_call_snapshot(
        workspace_id=ws_id,
        snapshot_id=snap_id,
        policy_id=pol_id,
        as_of=as_of,
        rows=_sample_call_rows(),
        book_id=book_id,
        run_id=run_id,
        created_at=ts,
    )

    art1 = build_export(
        policy,
        calls,
        batch_id=batch_id,
        config_hash="cfg-hash-1",
        model_version="lgbm-2026-12",
    )
    art2 = build_export(
        policy,
        calls,
        batch_id=batch_id,
        config_hash="cfg-hash-1",
        model_version="lgbm-2026-12",
    )
    # Deterministic byte-identical rebuilds.
    assert art1.files == art2.files
    assert art1.manifest == art2.manifest
    verify_export_artifact(art1)

    # UTF-8 without BOM and LF line endings only on every file.
    for fname, raw in art1.files.items():
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{fname} must not include UTF-8 BOM"
        assert b"\r\n" not in raw, f"{fname} must use LF line endings only"
        assert b"\r" not in raw, f"{fname} must not contain CR bytes"

    # policy.csv checks: columns, ordering (HNX/HBS, HOSE/AAA, HOSE/ZZZ), ratio 50 stays 50.
    p_rows = list(csv.reader(io.StringIO(art1.files["policy.csv"].decode("utf-8"))))
    assert p_rows[0] == EXPECTED_POLICY_CSV_COLUMNS
    assert [(r[6], r[7], r[8]) for r in p_rows[1:]] == [
        ("HNX", "HBS", "0"),
        ("HOSE", "AAA", "50"),
        ("HOSE", "ZZZ", "25.5"),
    ]

    # calls.csv checks: columns, ordering (ACC-ZERO shortfall 100M, ACC-0001 25M, ACC-0002 14.5M, ACC-MISS),
    # exact VND 25000000, empty string for null LTV.
    c_rows = list(csv.reader(io.StringIO(art1.files["calls.csv"].decode("utf-8"))))
    assert c_rows[0] == EXPECTED_CALLS_CSV_COLUMNS
    by_acc = {r[5]: r for r in c_rows[1:]}
    assert [r[5] for r in c_rows[1:]] == ["ACC-ZERO", "ACC-0001", "ACC-0002", "ACC-MISS"]
    assert by_acc["ACC-0001"][13] == "25000000"
    assert by_acc["ACC-0001"][9] == "0.68"
    assert by_acc["ACC-0001"][10] == "0.75555556"
    assert by_acc["ACC-ZERO"][9] == ""
    assert by_acc["ACC-ZERO"][10] == ""
    assert by_acc["ACC-ZERO"][14] == "true"
    assert by_acc["ACC-MISS"][9] == ""
    assert by_acc["ACC-MISS"][10] == ""
    assert by_acc["ACC-MISS"][15] == "DATA_MISSING"

    # policy.json and calls.json envelopes: sorted keys, metadata, native units & nulls, no NaN/Infinity.
    for jname in ("policy.json", "calls.json", "manifest.json"):
        text = art1.files[jname].decode("utf-8")
        assert "NaN" not in text
        assert "Infinity" not in text
        parsed = json.loads(text)
        reserialized = json.dumps(parsed, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        assert text == reserialized, f"{jname} must have sorted canonical JSON keys"

    pol_json = json.loads(art1.files["policy.json"].decode("utf-8"))
    assert pol_json["book_id"] == str(book_id)
    assert pol_json["run_id"] == str(run_id)
    assert pol_json["data_mode"] == "full_market_live"
    assert pol_json["synthetic"] is True
    assert pol_json["ltv_basis"] == "approved_collateral"
    assert pol_json["config_hash"] == "cfg-hash-1"
    assert pol_json["model_version"] == "lgbm-2026-12"
    assert pol_json["snapshot_timestamp"] == "2026-12-11T09:05:00Z"
    aaa_rec = next(r for r in pol_json["records"] if r["ticker"] == "AAA")
    assert aaa_rec["ratio_pct"] == 50

    calls_json = json.loads(art1.files["calls.json"].decode("utf-8"))
    assert calls_json["book_id"] == str(book_id)
    assert calls_json["run_id"] == str(run_id)
    assert calls_json["data_mode"] == "full_market_live"
    assert calls_json["synthetic"] is True
    assert calls_json["ltv_basis"] == "approved_collateral"
    assert calls_json["config_hash"] == "cfg-hash-1"
    assert calls_json["model_version"] == "lgbm-2026-12"
    assert calls_json["snapshot_timestamp"] == "2026-12-11T09:05:00Z"
    acc1_json = next(r for r in calls_json["records"] if r["account_id"] == "ACC-0001")
    assert acc1_json["shortfall_vnd"] == 25_000_000
    acc_zero_json = next(r for r in calls_json["records"] if r["account_id"] == "ACC-ZERO")
    assert acc_zero_json["ltv_now"] is None
    assert acc_zero_json["ltv_stress"] is None

    # CSV formula injection payloads (=1+1 and " @SUM(A1)") MUST be rejected.
    for payload_str in ("=1+1", " @SUM(A1)", "+1+1", "-2+3", "\t=1+1", "\r=1+1"):
        bad_row = CallRow(
            account_id=payload_str,
            loan_vnd=100_000_000,
            market_collateral_now_vnd=200_000_000,
            approved_collateral_now_vnd=100_000_000,
            approved_collateral_stress_vnd=90_000_000,
            ltv_now=1.0,
            ltv_stress=1.11111111,
            market_ltv_now=0.5,
            market_ltv_stress=0.55555556,
            status_now=CallStatus.FORCE_SELL,
            status_stress=CallStatus.FORCE_SELL,
            shortfall_vnd=37_000_000,
            newly_crossing=False,
            zero_capacity=False,
            data_quality=CallDataQuality.OK,
            missing_tickers=[],
        )
        bad_snap = _make_call_snapshot(
            workspace_id=ws_id,
            snapshot_id=uuid.uuid4(),
            policy_id=pol_id,
            as_of=as_of,
            rows=[bad_row],
            created_at=ts,
        )
        with pytest.raises(ValueError, match="Formula-injection"):
            build_export(None, bad_snap, batch_id=None)

    # Also verify leading-whitespace formula payload in string metadata is rejected.
    with pytest.raises(ValueError, match="Formula-injection"):
        build_export(None, calls, batch_id=None, model_version=" @SUM(A1)")


# ---------------------------------------------------------------------------
# 4. API security, historical labelling, migration parity, and no model imports
# ---------------------------------------------------------------------------
def test_export_api_security_and_download_guards(desk_export_api_env) -> None:
    client, repo = desk_export_api_env
    ws = repo.demo_ws_id

    # Visitor cannot register approved-batch export (403).
    v_batch = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert v_batch.status_code == 403

    # Missing Idempotency-Key returns 422 for both batch and call-only exports.
    assert (
        client.post(
            f"/api/desk/workspaces/{ws}/calls/{repo.snap_v1_id}/exports",
            json={},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
            headers={"Authorization": "Bearer maker-token"},
            json={"call_snapshot_id": str(repo.snap_v2_id)},
        ).status_code
        == 422
    )

    # Query-string token rejected with 401.
    assert (
        client.post(
            f"/api/desk/workspaces/{ws}/calls/{repo.snap_v1_id}/exports?token=secret",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={},
        ).status_code
        == 401
    )

    # System workspace rejected 403.
    assert (
        client.post(
            f"/api/desk/workspaces/{repo.system_ws_id}/calls/{repo.snap_v1_id}/exports",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={},
        ).status_code
        == 403
    )

    # Retired workspace blocks new export registration (409 + active_workspace_id),
    # while previously registered exports remain downloadable (200).
    ret_post = client.post(
        f"/api/desk/workspaces/{repo.retired_ws_id}/calls/{repo.snap_v1_id}/exports",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={},
    )
    assert ret_post.status_code == 409
    assert ret_post.json()["detail"]["active_workspace_id"] == str(ws)

    ret_dl = client.get(
        f"/api/desk/workspaces/{repo.retired_ws_id}/exports/{repo.retired_export_id}/files/calls.csv"
    )
    assert ret_dl.status_code == 200
    assert ret_dl.headers.get("cache-control") == "no-store"

    # Unregistered artifact_id is NOT downloadable as an export_id (404).
    unreg = client.get(
        f"/api/desk/workspaces/{ws}/exports/{repo.unregistered_artifact_id}/files/policy.csv"
    )
    assert unreg.status_code == 404

    # Non-allowlisted filename returns 404.
    bad_file = client.get(
        f"/api/desk/workspaces/{repo.retired_ws_id}/exports/{repo.retired_export_id}/files/secret.txt"
    )
    assert bad_file.status_code == 404

    # Historical approved policy export (current policy advanced to v3):
    # 1. Without a distinct historical_policy=True artifact, registering v2 MUST return 409
    #    rather than binding to the old historical_policy=False artifact and mislabelling files.
    # 2. First register v2 while v2 is current so we can prove retained bytes are never rewritten.
    repo.workspaces[str(ws)]["current_policy_id"] = str(repo.pol_v2_id)
    cur_v2 = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert cur_v2.status_code == 201
    cur_v2_id = cur_v2.json()["export_id"]
    cur_v2_art_id = cur_v2.json()["artifact_id"]
    retained_manifest_before = client.get(
        f"/api/desk/workspaces/{ws}/exports/{cur_v2_id}/files/manifest.json"
    ).content
    retained_policy_before = client.get(
        f"/api/desk/workspaces/{ws}/exports/{cur_v2_id}/files/policy.json"
    ).content
    retained_calls_before = client.get(
        f"/api/desk/workspaces/{ws}/exports/{cur_v2_id}/files/calls.json"
    ).content

    # Advance workspace current_policy_id to v3.
    repo.workspaces[str(ws)]["current_policy_id"] = str(repo.pol_v3_id)
    missing_hist = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer checker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert missing_hist.status_code == 409, (
        "Must not mislabel a prebuilt historical_policy=false artifact as historical"
    )

    # Add a distinct immutable historical_policy=True artifact for v2 without touching retained art.
    from risk.desk.export import build_export, encode_artifact_files

    hist_art = build_export(
        repo.pol_v2,
        repo.snap_v2,
        batch_id=repo.approved_batch_v2_id,
        config_hash="cfg-1",
        model_version="0.1.0",
        historical_policy=True,
        created_at=datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc),
    )
    assert str(hist_art.id) != cur_v2_art_id
    repo.export_artifacts.append(
        {
            "workspace_id": str(hist_art.workspace_id),
            "id": str(hist_art.id),
            "package_kind": hist_art.package_kind.value,
            "batch_id": str(hist_art.batch_id),
            "policy_id": str(hist_art.policy_id),
            "call_snapshot_id": str(hist_art.call_snapshot_id),
            "schema_version": hist_art.schema_version,
            "files": encode_artifact_files(hist_art.files),
            "manifest": hist_art.manifest,
            "created_at": hist_art.created_at.isoformat().replace("+00:00", "Z"),
        }
    )

    hist = client.post(
        f"/api/desk/workspaces/{ws}/batches/{repo.approved_batch_v2_id}/exports",
        headers={"Authorization": "Bearer checker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"call_snapshot_id": str(repo.snap_v2_id)},
    )
    assert hist.status_code == 201, hist.text
    hist_body = hist.json()
    assert hist_body["historical_policy"] is True
    assert hist_body["current_policy_id"] == str(repo.pol_v3_id)
    assert hist_body["artifact_id"] == str(hist_art.id)
    assert hist_body["artifact_id"] != cur_v2_art_id

    # Downloaded manifest.json, policy.json, and calls.json ALL declare historical_policy=true
    # and every payload hash matches manifest.json.
    hist_export_id = hist_body["export_id"]
    h_manifest_resp = client.get(f"/api/desk/workspaces/{ws}/exports/{hist_export_id}/files/manifest.json")
    assert h_manifest_resp.status_code == 200
    assert h_manifest_resp.headers.get("x-export-historical-policy") == "true"
    h_manifest = json.loads(h_manifest_resp.content.decode("utf-8"))
    assert h_manifest["historical_policy"] is True

    for entry in h_manifest["files"]:
        dl = client.get(f"/api/desk/workspaces/{ws}/exports/{hist_export_id}/files/{entry['filename']}")
        assert dl.status_code == 200
        assert dl.headers.get("x-export-historical-policy") == "true"
        assert len(dl.content) == entry["byte_count"]
        assert hashlib.sha256(dl.content).hexdigest() == entry["sha256"]
        if entry["filename"] in ("policy.json", "calls.json"):
            doc = json.loads(dl.content.decode("utf-8"))
            assert doc["historical_policy"] is True, f"{entry['filename']} must declare historical_policy=true"

    # Earlier export retained artifact bytes remain 100% untouched (historical_policy=false).
    assert (
        client.get(f"/api/desk/workspaces/{ws}/exports/{cur_v2_id}/files/manifest.json").content
        == retained_manifest_before
    )
    assert (
        client.get(f"/api/desk/workspaces/{ws}/exports/{cur_v2_id}/files/policy.json").content
        == retained_policy_before
    )
    assert (
        client.get(f"/api/desk/workspaces/{ws}/exports/{cur_v2_id}/files/calls.json").content
        == retained_calls_before
    )
    assert json.loads(retained_manifest_before.decode("utf-8"))["historical_policy"] is False
    assert json.loads(retained_policy_before.decode("utf-8"))["historical_policy"] is False
    assert json.loads(retained_calls_before.decode("utf-8"))["historical_policy"] is False

    # Export module must never import ML models.
    export_src = (REPO_ROOT / "risk" / "desk" / "export.py").read_text(encoding="utf-8")
    for forbidden in ("sklearn", "lightgbm", "xgboost", "joblib", "risk.marginability.score"):
        assert forbidden not in export_src


def test_task5_additive_migration_and_schema_parity() -> None:
    assert EXPORT_MIGRATION_SQL_PATH.is_file(), f"Missing {EXPORT_MIGRATION_SQL_PATH}"
    migration = EXPORT_MIGRATION_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    schema = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")

    assert migration in schema, "supabase/schema.sql must embed 20261215_desk_exports.sql verbatim"
    lower = re.sub(r"\s+", " ", migration.lower())
    assert "create or replace function public.desk_register_export(" in lower
    assert "uq_export_artifacts_key" in lower
    assert "historical_policy" in lower
    assert "set search_path = pg_catalog, public" in lower
    assert "owner to desk_owner" in lower
    assert "grant execute on function public.desk_register_export(" in lower
    assert "current_setting(" not in lower

    # Data contract documents desk-export/1 and explicitly disclaims vendor compatibility.
    contract_text = (REPO_ROOT / "docs" / "data_contract.md").read_text(encoding="utf-8")
    assert "desk-export/1" in contract_text
    assert "policy.csv" in contract_text
    assert "calls.csv" in contract_text
    assert "manifest.json" in contract_text
    assert "vendor" in contract_text.lower()


# ---------------------------------------------------------------------------
# 5. PostgreSQL-backed transactional RPC & security tests (runs in CI postgres:16)
# ---------------------------------------------------------------------------
def test_pg_export_gate_snapshot_manifest_and_regulatory_recheck(desk_pg_db: str) -> None:
    """Real PostgreSQL test of desk_register_export: gates, idempotency, roles, and regulatory recheck."""
    import psycopg
    from psycopg import errors

    from risk.desk.export import build_export, encode_artifact_files

    as_of = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)
    ws_demo = uuid.uuid4()
    ws_sys = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    run_id = uuid.uuid4()
    book_id = uuid.uuid4()
    pol_v1_id = uuid.uuid4()
    snap_v1_id = uuid.uuid4()
    prop_aaa_id = uuid.uuid4()
    prop_hbs_id = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Seed system + demo workspaces, members, run, bootstrap v1 (HBS=40, AAA=50), book, snap_v1.
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (ws_sys,))
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (ws_demo,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (ws_demo, maker_id, ws_demo, checker_id),
            )
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, %s, 'run-dec11', '{"official_ineligible":[]}'::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_demo, run_id, as_of),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind)
                VALUES (%s, %s, 1, %s, 'bootstrap')
                """,
                (ws_demo, pol_v1_id, as_of),
            )
            cur.execute(
                """
                INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
                VALUES (%s, %s, 'HNX', 'HBS', 40), (%s, %s, 'HOSE', 'AAA', 50)
                """,
                (ws_demo, pol_v1_id, ws_demo, pol_v1_id),
            )
            cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (pol_v1_id, ws_demo))
            cur.execute(
                """
                INSERT INTO public.loan_books (workspace_id, id, as_of, source_kind, seed, accounts, content_hash)
                VALUES (%s, %s, %s, 'synthetic', 42, '[]'::jsonb, 'book-hash-1')
                """,
                (ws_demo, book_id, as_of),
            )
            rows = _sample_call_rows()
            snap_v1 = _make_call_snapshot(
                workspace_id=ws_demo,
                snapshot_id=snap_v1_id,
                policy_id=pol_v1_id,
                as_of=as_of,
                rows=rows,
                book_id=book_id,
                run_id=run_id,
                created_at=now,
            )
            cur.execute(
                """
                INSERT INTO public.call_snapshots
                    (workspace_id, id, as_of, policy_id, book_id, run_id, data_mode, rows, content_hash)
                VALUES (%s, %s, %s, %s, %s, %s, 'full_market_live', %s::jsonb, 'snap-v1-hash')
                """,
                (ws_demo, snap_v1_id, as_of, pol_v1_id, book_id, run_id, json.dumps([r.model_dump(mode="json") for r in rows])),
            )
            pol_v1 = _make_policy_snapshot(
                workspace_id=ws_demo,
                policy_id=pol_v1_id,
                version=1,
                as_of=as_of,
                source_kind=PolicySourceKind.BOOTSTRAP,
                batch_id=None,
                approved_by=None,
                items=[("HNX", "HBS", Decimal("40")), ("HOSE", "AAA", Decimal("50"))],
                approved_at=now,
            )
            art_call_v1 = build_export(pol_v1, snap_v1, batch_id=None, config_hash="cfg-1", model_version="0.1.0", created_at=now)
            cur.execute(
                """
                INSERT INTO public.export_artifacts
                    (workspace_id, id, package_kind, batch_id, policy_id, call_snapshot_id, schema_version, files, manifest)
                VALUES (%s, %s, 'call_only', NULL, %s, %s, %s, %s::jsonb, %s::jsonb)
                """,
                (
                    ws_demo,
                    art_call_v1.id,
                    pol_v1_id,
                    snap_v1_id,
                    art_call_v1.schema_version,
                    json.dumps(encode_artifact_files(art_call_v1.files)),
                    json.dumps(art_call_v1.manifest),
                ),
            )
            # Create two proposals so we can test draft, submitted, rejected, and approved batches.
            cur.execute(
                """
                INSERT INTO public.proposals
                    (workspace_id, id, ticker, exchange, as_of, revision, base_policy_id, run_id,
                     action, current_ratio_pct, proposed_ratio_pct, p_ineligible_next, reasons, status)
                VALUES
                    (%s, %s, 'AAA', 'HOSE', %s, 1, %s, %s, 'cut_ratio', 50, 40, 0.65, '[{"code":"model_cut"}]'::jsonb, 'proposed'),
                    (%s, %s, 'HBS', 'HNX', %s, 1, %s, %s, 'no_change', 40, 40, 0.10, '[{"code":"ok"}]'::jsonb, 'proposed')
                """,
                (ws_demo, prop_aaa_id, as_of, pol_v1_id, run_id, ws_demo, prop_hbs_id, as_of, pol_v1_id, run_id),
            )
        conn.commit()

        # anon and authenticated cannot execute desk_register_export.
        for role in ("anon", "authenticated"):
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL ROLE {role}")
                        cur.execute(
                            "SELECT public.desk_register_export(%s, %s, NULL, %s, %s)",
                            (ws_demo, VISITOR_ACTOR_ID, snap_v1_id, uuid.uuid4()),
                        )

        # System workspace export is forbidden (42501) even for service_role.
        with pytest.raises(errors.InsufficientPrivilege):
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, NULL, %s, %s)",
                        (ws_sys, VISITOR_ACTOR_ID, snap_v1_id, uuid.uuid4()),
                    )

        # Insert a rejected batch to verify rejected batches return 55000 (409) in Postgres.
        rejected_batch_id = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.batches
                    (workspace_id, id, maker_id, base_policy_id, run_id, revision, status, checker_id, checker_reason)
                VALUES (%s, %s, %s, %s, %s, 2, 'rejected', %s, 'needs fixes')
                """,
                (ws_demo, rejected_batch_id, maker_id, pol_v1_id, run_id, checker_id),
            )
        conn.commit()
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_rej:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                        (ws_demo, maker_id, rejected_batch_id, snap_v1_id, uuid.uuid4()),
                    )
        assert exc_rej.value.sqlstate == "55000"

        # Drive workflow via service_role: decide AAA -> create draft batch -> submit -> reject; then new batch -> approve v2.
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    ws_demo,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "decide_proposal",
                            "entity_id": str(prop_aaa_id),
                            "expected_revision": 1,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {"action": "approve"},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            dec_id = cur.fetchone()[0]["entity_id"]
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    ws_demo,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "create_batch",
                            "entity_id": None,
                            "expected_revision": None,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {
                                "decision_ids": [dec_id],
                                "base_policy_id": str(pol_v1_id),
                                "run_id": str(run_id),
                            },
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            batch_id = uuid.UUID(cur.fetchone()[0]["entity_id"])
        conn.commit()

        # Draft batch export -> 55000 (409). Bootstrap policy_id -> 55000 (409).
        for bad_batch_id in (batch_id, pol_v1_id):
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_info:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL ROLE service_role")
                        cur.execute(
                            "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                            (ws_demo, maker_id, bad_batch_id, snap_v1_id, uuid.uuid4()),
                        )
            assert exc_info.value.sqlstate == "55000"

        # Submit batch -> submitted batch export fails 55000, while call-only v1 export succeeds for visitor!
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    ws_demo,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "submit_batch",
                            "entity_id": str(batch_id),
                            "expected_revision": 1,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
        conn.commit()

        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_sub:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                        (ws_demo, maker_id, batch_id, snap_v1_id, uuid.uuid4()),
                    )
        assert exc_sub.value.sqlstate == "55000"

        # Visitor call-only export succeeds while batch is still submitted!
        visitor_idem = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_register_export(%s, %s, NULL, %s, %s)",
                (ws_demo, VISITOR_ACTOR_ID, snap_v1_id, visitor_idem),
            )
            call_receipt = cur.fetchone()[0]
        conn.commit()
        assert call_receipt["package_kind"] == "call_only"
        assert call_receipt["actor_role"] == "visitor"
        assert call_receipt["policy_id"] == str(pol_v1_id)

        # Checker approves batch -> v2 policy created (HBS=40%, AAA=40%).
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    ws_demo,
                    checker_id,
                    json.dumps(
                        {
                            "kind": "review_batch",
                            "entity_id": str(batch_id),
                            "expected_revision": 2,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {"action": "approve", "reason": "checker approved v2"},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            pol_v2_id = uuid.UUID(cur.fetchone()[0]["policy_version"]["id"])
        conn.commit()

        # Approved v2 batch with v1 snapshot -> 55000 (409).
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_mis:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                        (ws_demo, maker_id, batch_id, snap_v1_id, uuid.uuid4()),
                    )
        assert exc_mis.value.sqlstate == "55000"

        # Insert v2 call snapshot and prebuilt v2 approved_batch artifact.
        snap_v2_id = uuid.uuid4()
        pol_v2 = _make_policy_snapshot(
            workspace_id=ws_demo,
            policy_id=pol_v2_id,
            version=2,
            as_of=as_of,
            source_kind=PolicySourceKind.APPROVED_BATCH,
            batch_id=batch_id,
            approved_by=checker_id,
            parent_id=pol_v1_id,
            items=[("HNX", "HBS", Decimal("40")), ("HOSE", "AAA", Decimal("40"))],
            approved_at=now,
        )
        snap_v2 = _make_call_snapshot(
            workspace_id=ws_demo,
            snapshot_id=snap_v2_id,
            policy_id=pol_v2_id,
            as_of=as_of,
            rows=rows,
            book_id=book_id,
            run_id=run_id,
            created_at=now,
        )
        art_v2 = build_export(pol_v2, snap_v2, batch_id=batch_id, config_hash="cfg-1", model_version="0.1.0", created_at=now)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.call_snapshots
                    (workspace_id, id, as_of, policy_id, book_id, run_id, data_mode, rows, content_hash)
                VALUES (%s, %s, %s, %s, %s, %s, 'full_market_live', %s::jsonb, 'snap-v2-hash')
                """,
                (ws_demo, snap_v2_id, as_of, pol_v2_id, book_id, run_id, json.dumps([r.model_dump(mode="json") for r in rows])),
            )
            cur.execute(
                """
                INSERT INTO public.export_artifacts
                    (workspace_id, id, package_kind, batch_id, policy_id, call_snapshot_id, schema_version, files, manifest)
                VALUES (%s, %s, 'approved_batch', %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                """,
                (
                    ws_demo,
                    art_v2.id,
                    batch_id,
                    pol_v2_id,
                    snap_v2_id,
                    art_v2.schema_version,
                    json.dumps(encode_artifact_files(art_v2.files)),
                    json.dumps(art_v2.manifest),
                ),
            )
        conn.commit()

        # Register approved v2/v2 export via service_role.
        exp_idem = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                (ws_demo, maker_id, batch_id, snap_v2_id, exp_idem),
            )
            exp_receipt = cur.fetchone()[0]
        conn.commit()
        assert exp_receipt["status_code"] == 201
        assert exp_receipt["replayed"] is False
        assert exp_receipt["artifact_id"] == str(art_v2.id)
        assert set(exp_receipt["files"]) == {"policy.csv", "policy.json", "calls.csv", "calls.json", "manifest.json"}

        # Batch retains checker approval metadata and is marked exported.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, checker_id, checker_reason, reviewed_at, exported_at FROM public.batches WHERE workspace_id = %s AND id = %s",
                (ws_demo, batch_id),
            )
            status, chk_id, chk_reason, rev_at, exp_at = cur.fetchone()
            assert status == "exported"
            assert chk_id == checker_id
            assert chk_reason == "checker approved v2"
            assert rev_at is not None and exp_at is not None

        # Exact retry with same idempotency key returns 200 replayed and creates NO duplicate audit event.
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s AND action = 'batch_exported'", (ws_demo,))
            ev_count_before = cur.fetchone()[0]
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                (ws_demo, maker_id, batch_id, snap_v2_id, exp_idem),
            )
            replay = cur.fetchone()[0]
        conn.commit()
        assert replay["replayed"] is True
        assert replay["status_code"] == 200
        assert replay["export_id"] == exp_receipt["export_id"]
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s AND action = 'batch_exported'", (ws_demo,))
            assert cur.fetchone()[0] == ev_count_before == 1

        # Same idempotency key with a different snapshot raises 55000 (409).
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_idem:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                        (ws_demo, maker_id, batch_id, snap_v1_id, exp_idem),
                    )
        assert exc_idem.value.sqlstate == "55000"

        # Advance workspace current_policy_id to v3 and verify historical v2 export labelling:
        # 1) Without a historical_policy=true artifact, registering v2 MUST fail 55000 (409).
        # 2) Inserting a distinct historical_policy=true artifact coexists with retained art_v2.
        # 3) Downloaded/decoded manifest.json, policy.json, calls.json all declare historical_policy=true,
        #    while retained art_v2 bytes remain completely unchanged (historical_policy=false).
        pol_v3_id = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute("SELECT files FROM public.export_artifacts WHERE workspace_id = %s AND id = %s", (ws_demo, art_v2.id))
            retained_v2_files = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.policy_versions (workspace_id, id, version, parent_id, as_of, source_kind)
                VALUES (%s, %s, 3, %s, %s, 'cloned_system')
                """,
                (ws_demo, pol_v3_id, pol_v2_id, as_of),
            )
            cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (pol_v3_id, ws_demo))
        conn.commit()

        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_hist_missing:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                        (ws_demo, maker_id, batch_id, snap_v2_id, uuid.uuid4()),
                    )
        assert exc_hist_missing.value.sqlstate == "55000"

        art_v2_hist = build_export(
            pol_v2,
            snap_v2,
            batch_id=batch_id,
            config_hash="cfg-1",
            model_version="0.1.0",
            historical_policy=True,
            created_at=now,
        )
        assert art_v2_hist.id != art_v2.id
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.export_artifacts
                    (workspace_id, id, package_kind, batch_id, policy_id, call_snapshot_id, schema_version, files, manifest)
                VALUES (%s, %s, 'approved_batch', %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                """,
                (
                    ws_demo,
                    art_v2_hist.id,
                    batch_id,
                    pol_v2_id,
                    snap_v2_id,
                    art_v2_hist.schema_version,
                    json.dumps(encode_artifact_files(art_v2_hist.files)),
                    json.dumps(art_v2_hist.manifest),
                ),
            )
        conn.commit()

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                (ws_demo, maker_id, batch_id, snap_v2_id, uuid.uuid4()),
            )
            hist_receipt = cur.fetchone()[0]
        conn.commit()
        assert hist_receipt["status_code"] == 201
        assert hist_receipt["historical_policy"] is True
        assert hist_receipt["current_policy_id"] == str(pol_v3_id)
        assert hist_receipt["artifact_id"] == str(art_v2_hist.id)

        from risk.desk.export import decode_and_verify_artifact_file

        with conn.cursor() as cur:
            cur.execute(
                "SELECT files, manifest FROM public.export_artifacts WHERE workspace_id = %s AND id = %s",
                (ws_demo, art_v2_hist.id),
            )
            hist_files_db, hist_manifest_db = cur.fetchone()
            for jfname in ("manifest.json", "policy.json", "calls.json"):
                raw_j, _ct = decode_and_verify_artifact_file(hist_files_db, hist_manifest_db, jfname)
                assert json.loads(raw_j.decode("utf-8"))["historical_policy"] is True
            cur.execute("SELECT files FROM public.export_artifacts WHERE workspace_id = %s AND id = %s", (ws_demo, art_v2.id))
            assert cur.fetchone()[0] == retained_v2_files

        # Later official exclusion of HBS blocks any NEW export of v2 (which has HBS=40%) with 55000 (409),
        # while retained artifact bytes remain completely untouched and immutable.
        with conn.cursor() as cur:
            cur.execute("SELECT files FROM public.export_artifacts WHERE workspace_id = %s AND id = %s", (ws_demo, art_v2.id))
            files_before = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, '2026-12-12', 'run-dec12-excl', '{"official_ineligible":["HBS"]}'::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_demo, uuid.uuid4()),
            )
        conn.commit()

        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_reg:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                        (ws_demo, maker_id, batch_id, snap_v2_id, uuid.uuid4()),
                    )
        assert exc_reg.value.sqlstate == "55000"

        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_upd:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE public.export_artifacts SET files = '{}'::jsonb WHERE workspace_id = %s AND id = %s",
                        (ws_demo, art_v2.id),
                    )
        assert exc_upd.value.sqlstate == "55000"

        with conn.cursor() as cur:
            cur.execute("SELECT files FROM public.export_artifacts WHERE workspace_id = %s AND id = %s", (ws_demo, art_v2.id))
            assert cur.fetchone()[0] == files_before
