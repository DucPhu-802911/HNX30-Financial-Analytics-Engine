"""Task 6 tests: unattended daily publishing, approval refresh queue, dispatch/rate limits, and CI/Actions wiring."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping
import uuid

from fastapi.testclient import TestClient
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.contracts import (
    DeskActor,
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    PolicyVersion,
)
from risk.desk.proposals import load_desk_workflow_config
from risk.desk.repository import ALLOWED_RPCS, DeskRepositoryError
from tests.desk.conftest import SCHEMA_SQL_PATH, desk_migration_paths

LIFECYCLE_MIGRATION_PATH = REPO_ROOT / "supabase" / "migrations" / "20261216_desk_lifecycle.sql"
DESK_REFRESH_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "desk_refresh.yml"
DESK_RESET_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "desk_sandbox_reset.yml"
DAILY_PHASE1_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "daily_phase1_heavy.yml"
DAILY_INGEST_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "daily_ingest.yml"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


# ---------------------------------------------------------------------------
# Deterministic minimal fixtures for fast pure-Python pipeline tests
# ---------------------------------------------------------------------------
def _make_minimal_market_inputs(last_session: date) -> dict[str, Any]:
    dates = pd.bdate_range(end=pd.Timestamp(last_session), periods=35)
    ohlcv_rows = []
    for d in dates:
        for tk, ex, px in (("HBS", "HNX", 10.0), ("AAA", "HOSE", 20.0), ("BBB", "HOSE", 30.0)):
            ohlcv_rows.append(
                {
                    "date": d,
                    "ticker": tk,
                    "exchange": ex,
                    "open": px,
                    "high": px * 1.01,
                    "low": px * 0.99,
                    "close": px,
                    "adj_close": px,
                    "volume": 500_000,
                    "value_vnd": px * 1000.0 * 500_000,
                }
            )
    ohlcv = pd.DataFrame(ohlcv_rows)

    universe_history = pd.DataFrame(
        [
            {"exchange": "HNX", "ticker": "HBS", "valid_from": "2020-01-01", "valid_to": ""},
            {"exchange": "HOSE", "ticker": "AAA", "valid_from": "2020-01-01", "valid_to": ""},
            {"exchange": "HOSE", "ticker": "BBB", "valid_from": "2020-01-01", "valid_to": ""},
        ]
    )
    lists = pd.DataFrame(
        [
            {
                "announce_date": "2026-12-01",
                "effective_date": "2026-12-01",
                "exchange": "HNX",
                "ticker": "HBS",
                "list_type": "full_list",
                "reason_code": "loss_after_tax",
                "reason_text": "HNX official non-marginable",
                "source_url": "https://hnx.vn/non-marginable-2026-12-01",
                "fetched_at": "2026-12-01T10:00:00Z",
                "parse_method": "xlsx",
            },
            {
                "announce_date": "2026-12-01",
                "effective_date": "2026-12-01",
                "exchange": "HOSE",
                "ticker": "ZZZ",
                "list_type": "full_list",
                "reason_code": "warning",
                "reason_text": "HOSE official baseline",
                "source_url": "https://hsx.vn/non-marginable-2026-12-01",
                "fetched_at": "2026-12-01T10:00:00Z",
                "parse_method": "pdf",
            },
        ]
    )
    scores = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "p_ineligible_next": 0.65, "top_reasons": [{"feature": "vol_20d", "contribution": 0.2}]},
            {"ticker": "BBB", "exchange": "HOSE", "p_ineligible_next": 0.12, "top_reasons": [{"feature": "vol_20d", "contribution": -0.1}]},
        ]
    )
    return {
        "ohlcv": ohlcv,
        "delisted_ohlcv": pd.DataFrame(),
        "benchmark_ohlcv": pd.DataFrame(),
        "events": pd.DataFrame(),
        "financials": pd.DataFrame(),
        "lists": lists,
        "universe_history": universe_history,
        "scores": scores,
        "model_version": "test-model-v1",
        "num_accounts": 10,
    }



def _last_publish_run_payload(repo: Any) -> dict[str, Any]:
    """Payload of the latest desk_publish_run call (the daily memo step publishes after it)."""
    return next(params["p_payload"] for name, params in reversed(repo.rpc_calls) if name == "desk_publish_run")


class _InMemoryLifecycleRepo:
    """In-memory stand-in implementing Task 6 publish/claim/complete/rate-limit RPCs."""

    supports_rate_limits = True

    def __init__(self) -> None:
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.runs: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._run_seq: int = 0
        self.run_proposal_hashes: dict[str, str] = {}
        self.policies: dict[str, dict[str, Any]] = {}
        self.policy_items: dict[str, list[dict[str, Any]]] = {}
        self.proposals: list[dict[str, Any]] = []
        self.books: dict[str, dict[str, Any]] = {}
        self.call_snapshots: dict[str, dict[str, Any]] = {}
        self.export_artifacts: dict[str, dict[str, Any]] = {}
        self.exports: dict[tuple[str, str], dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.rate_limits: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.fail_next_publish: bool = False
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []

    def add_workspace(self, ws_id: uuid.UUID, kind: str, generation: int = 1) -> None:
        self.workspaces[str(ws_id)] = {
            "id": str(ws_id),
            "kind": kind,
            "created_at": "2026-12-10T00:00:00Z",
            "retired_at": None,
            "generation": generation,
            "current_policy_id": None,
            "source_run_id": None,
        }

    def get_system_workspace(self) -> dict[str, Any] | None:
        for ws in self.workspaces.values():
            if ws["kind"] == "system":
                return dict(ws)
        return None

    def get_active_demo_workspace(self) -> dict[str, Any] | None:
        for ws in self.workspaces.values():
            if ws["kind"] == "demo" and ws["retired_at"] is None:
                return dict(ws)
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
            rows = [dict(self.workspaces[ws_str])] if ws_str in self.workspaces else []
        elif table == "policy_versions":
            rows = [dict(p) for p in self.policies.values() if p["workspace_id"] == ws_str]
        elif table == "policy_items":
            rows = [
                dict(it)
                for pid, items in self.policy_items.items()
                for it in items
                if it["workspace_id"] == ws_str
            ]
        elif table == "loan_books":
            rows = [dict(b) for b in self.books.values() if b["workspace_id"] == ws_str]
        elif table == "desk_runs":
            rows = [dict(r) for r in self.runs.values() if r["workspace_id"] == ws_str]
        elif table == "call_snapshots":
            rows = [dict(s) for s in self.call_snapshots.values() if s["workspace_id"] == ws_str]
        elif table == "desk_jobs":
            rows = [dict(j) for j in self.jobs.values() if j["workspace_id"] == ws_str]
        else:
            rows = []

        if filters:
            for k, v in filters.items():
                rows = [r for r in rows if str(r.get(k)) == str(v)]
        return {"items": rows[:limit], "next_cursor": None, "limit": limit, "workspace_id": ws_str}

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        self.rpc_calls.append((name, dict(params)))
        if name == "desk_publish_run":
            if self.fail_next_publish:
                self.fail_next_publish = False
                raise DeskRepositoryError("Simulated failure before commit", status_code=500)
            ws_id = str(params["p_workspace_id"])
            expected_pol = str(params["p_expected_policy_id"]) if params.get("p_expected_policy_id") else None
            expected_source_run = (
                str(params["p_expected_source_run_id"]) if params.get("p_expected_source_run_id") else None
            )
            ws = self.workspaces[ws_id]
            if ws["current_policy_id"] != expected_pol:
                raise DeskRepositoryError("[DESK_CONFLICT] Policy changed concurrently", status_code=400, code="55000")
            if ws["source_run_id"] != expected_source_run:
                raise DeskRepositoryError(
                    "[DESK_CONFLICT] Evidence revision changed concurrently", status_code=400, code="55000"
                )

            payload = params["p_payload"]
            run_in = payload["run"]
            cs_in = payload.get("call_snapshot")
            is_historical_publish = bool(
                ws["current_policy_id"] is not None
                and isinstance(cs_in, Mapping)
                and cs_in.get("policy_id")
                and str(cs_in["policy_id"]) != str(ws["current_policy_id"])
            )
            target_pol_row: dict[str, Any] | None = None
            if is_historical_publish:
                if payload.get("proposals") is not None or payload.get("bootstrap_policy") is not None:
                    raise DeskRepositoryError(
                        "[DESK_CONFLICT] Historical policy publish cannot include proposals or bootstrap_policy",
                        status_code=400,
                        code="55000",
                    )
                target_pol_row = self.policies.get(str(cs_in["policy_id"]))
                cs_as_of_check = cs_in.get("as_of") or run_in["as_of"]
                if (
                    target_pol_row is None
                    or target_pol_row.get("workspace_id") != ws_id
                    or target_pol_row.get("source_kind") != "approved_batch"
                    or not target_pol_row.get("batch_id")
                    or target_pol_row.get("as_of") != cs_as_of_check
                ):
                    raise DeskRepositoryError(
                        "[DESK_CONFLICT] call_snapshot policy_id is not a valid historical approved_batch policy",
                        status_code=400,
                        code="55000",
                    )

            run_key = (ws_id, run_in["as_of"], run_in["input_hash"])
            run_created = run_key not in self.runs
            cur_source_run = next(
                (r for r in self.runs.values() if r["workspace_id"] == ws_id and r["id"] == ws["source_run_id"]),
                None,
            )
            if run_created:
                self._run_seq += 1
                run_id = run_in.get("id") or str(uuid.uuid4())
                self.runs[run_key] = {"workspace_id": ws_id, "id": run_id, "_seq": self._run_seq, **run_in}
                if not is_historical_publish and (
                    cur_source_run is None or run_in["as_of"] >= cur_source_run["as_of"]
                ):
                    ws["source_run_id"] = run_id
            else:
                existing_run = self.runs[run_key]
                run_id = existing_run["id"]
                if (
                    not is_historical_publish
                    and cur_source_run is not None
                    and run_id != cur_source_run["id"]
                    and existing_run["as_of"] == cur_source_run["as_of"]
                    and existing_run["_seq"] < cur_source_run["_seq"]
                ):
                    raise DeskRepositoryError(
                        f"[DESK_CONFLICT] Stale desk_run {run_id} cannot publish operational snapshot behind current source_run_id {cur_source_run['id']}",
                        status_code=400,
                        code="55000",
                    )
                if not is_historical_publish and (
                    cur_source_run is None
                    or existing_run["as_of"] > cur_source_run["as_of"]
                    or (
                        existing_run["as_of"] == cur_source_run["as_of"]
                        and existing_run["_seq"] > cur_source_run["_seq"]
                    )
                ):
                    ws["source_run_id"] = run_id

            if ws["current_policy_id"] is None:
                bp = payload["bootstrap_policy"]
                pol_id = bp.get("id") or str(uuid.uuid4())
                self.policies[pol_id] = {
                    "workspace_id": ws_id,
                    "id": pol_id,
                    "version": 1,
                    "parent_id": None,
                    "batch_id": None,
                    "as_of": bp["as_of"],
                    "approved_by": None,
                    "approved_at": "2026-12-11T00:00:00Z",
                    "source_kind": "bootstrap",
                }
                self.policy_items[pol_id] = [
                    {"workspace_id": ws_id, "policy_id": pol_id, **it} for it in bp["items"]
                ]
                ws["current_policy_id"] = pol_id
            pol_id = ws["current_policy_id"]

            book_id = None
            if payload.get("loan_book"):
                lb = payload["loan_book"]
                book_id = lb.get("id") or str(uuid.uuid4())
                self.books.setdefault(book_id, {"workspace_id": ws_id, "id": book_id, **lb})

            created_props = 0
            if payload.get("proposals") is not None:
                prop_hash = json.dumps(payload["proposals"], sort_keys=True, separators=(",", ":"))
                prev_prop_hash = self.run_proposal_hashes.get(run_id)
                if prev_prop_hash is not None and prev_prop_hash != prop_hash:
                    raise DeskRepositoryError(
                        f"Previously applied desk_run {run_id} has a different proposal payload",
                        status_code=400,
                        code="22023",
                    )
                if prev_prop_hash is None:
                    self.run_proposal_hashes[run_id] = prop_hash
                    for p in payload["proposals"]:
                        self.proposals.append({"workspace_id": ws_id, "run_id": run_id, **p})
                        created_props += 1

            snap_id = None
            snap_created = False
            if payload.get("call_snapshot"):
                cs = payload["call_snapshot"]
                cs_as_of = cs.get("as_of") or run_in["as_of"]
                snap_pol_id = cs.get("policy_id") or pol_id
                existing_snap = next(
                    (
                        s
                        for s in self.call_snapshots.values()
                        if s["workspace_id"] == ws_id
                        and s.get("as_of") == cs_as_of
                        and s.get("policy_id") == snap_pol_id
                        and s.get("book_id") == book_id
                        and s.get("run_id") == run_id
                    ),
                    None,
                )
                if existing_snap is not None:
                    snap_id = existing_snap["id"]
                else:
                    snap_id = cs.get("id") or str(uuid.uuid4())
                    self.call_snapshots[snap_id] = {
                        "workspace_id": ws_id,
                        "id": snap_id,
                        "policy_id": snap_pol_id,
                        "book_id": book_id,
                        "run_id": run_id,
                        **cs,
                    }
                    snap_created = True

            art_ids = []
            for art in payload.get("export_artifacts") or []:
                art_kind = art.get("package_kind")
                art_batch = art.get("batch_id")
                art_pol = art.get("policy_id") or (str(cs_in["policy_id"]) if is_historical_publish else pol_id)
                art_snap = art.get("call_snapshot_id") or snap_id
                art_schema = art.get("schema_version") or "desk-export/1"
                art_hist = bool((art.get("manifest") or {}).get("historical_policy", False))
                if is_historical_publish:
                    assert target_pol_row is not None
                    if (
                        art_kind != "approved_batch"
                        or str(art_pol) != str(target_pol_row["id"])
                        or str(art_batch) != str(target_pol_row["batch_id"])
                        or not art_hist
                    ):
                        raise DeskRepositoryError(
                            "[DESK_CONFLICT] Historical policy publish only permits historical_policy=true approved_batch artifacts",
                            status_code=400,
                            code="55000",
                        )
                existing_art = next(
                    (
                        a
                        for a in self.export_artifacts.values()
                        if a["workspace_id"] == ws_id
                        and a.get("package_kind") == art_kind
                        and a.get("batch_id") == art_batch
                        and a.get("policy_id") == art_pol
                        and a.get("call_snapshot_id") == art_snap
                        and a.get("schema_version") == art_schema
                        and bool((a.get("manifest") or {}).get("historical_policy", False)) is art_hist
                    ),
                    None,
                )
                if existing_art is not None:
                    aid = existing_art["id"]
                else:
                    aid = art.get("id") or str(uuid.uuid4())
                    self.export_artifacts[aid] = {"workspace_id": ws_id, "id": aid, **art}
                art_ids.append(aid)

            pub_job_id = payload.get("job_id")
            effective_pol_id = str(cs_in["policy_id"]) if is_historical_publish else pol_id
            if pub_job_id and str(pub_job_id) in self.jobs:
                job_row = self.jobs[str(pub_job_id)]
                job_row["status"] = "succeeded"
                job_row["last_error"] = None
                snap_as_of_val = (cs_in.get("as_of") or run_in["as_of"]) if isinstance(cs_in, Mapping) else None
                for other_id, other in self.jobs.items():
                    if (
                        other_id != str(pub_job_id)
                        and other["workspace_id"] == ws_id
                        and other.get("kind") == job_row.get("kind")
                        and other.get("status") == "queued"
                        and (other.get("payload") or {}).get("policy_id") == effective_pol_id
                        and snap_as_of_val is not None
                        and (other.get("payload") or {}).get("as_of") == snap_as_of_val
                    ):
                        other["status"] = "succeeded"
                        other["last_error"] = None

            return {
                "workspace_id": ws_id,
                "run_id": run_id,
                "run_created": run_created,
                "policy_id": effective_pol_id,
                "current_policy_id": pol_id,
                "book_id": book_id,
                "call_snapshot_id": snap_id,
                "call_snapshot_created": snap_created,
                "artifact_ids": art_ids,
                "proposal_refresh": {"created": created_props},
                "job_id": str(pub_job_id) if pub_job_id else None,
                "replayed": not run_created and not snap_created,
            }

        if name == "desk_claim_job":
            req_job_id = str(params["p_job_id"]) if params.get("p_job_id") else None
            if req_job_id is not None:
                job_row = self.jobs.get(req_job_id)
                if job_row is None:
                    return {"claimed": False, "reason": "not_found_or_locked", "job_id": req_job_id}
            else:
                candidates = [
                    j for j in self.jobs.values()
                    if j.get("status") == "queued"
                    and int(j.get("attempts", 0)) < 3
                    and self.workspaces[j["workspace_id"]].get("retired_at") is None
                ]
                candidates.sort(key=lambda j: (j.get("created_at", ""), j["id"]))
                if not candidates:
                    return {"claimed": False, "reason": "no_pending_jobs", "job_id": None}
                job_row = candidates[0]

            ws = self.workspaces[job_row["workspace_id"]]
            if ws.get("retired_at") is not None:
                active = self.get_active_demo_workspace()
                hint = f"active_workspace_id={active['id']}" if active else ""
                raise DeskRepositoryError(
                    f"[DESK_CONFLICT] Workspace {ws['id']} is retired and read-only; cannot claim desk_job {job_row['id']}",
                    status_code=400,
                    code="55000",
                    hint=hint,
                )
            if job_row.get("status") != "queued":
                return {"claimed": False, "reason": "not_queued", "job": dict(job_row)}
            job_row["status"] = "running"
            job_row["attempts"] = int(job_row.get("attempts", 0)) + 1
            cur_pol = self.policies.get(ws["current_policy_id"]) if ws.get("current_policy_id") else None
            return {
                "claimed": True,
                "reason": None,
                "job": dict(job_row),
                "workspace": dict(ws),
                "policy_version": dict(cur_pol) if cur_pol else None,
            }

        if name == "desk_complete_job":
            req_job_id = str(params["p_job_id"])
            status = str(params["p_status"])
            err = params.get("p_error")
            job_row = self.jobs[req_job_id]
            ws = self.workspaces[job_row["workspace_id"]]
            if ws.get("retired_at") is not None:
                active = self.get_active_demo_workspace()
                hint = f"active_workspace_id={active['id']}" if active else ""
                raise DeskRepositoryError(
                    f"[DESK_CONFLICT] Workspace {ws['id']} is retired and read-only",
                    status_code=400,
                    code="55000",
                    hint=hint,
                )
            if status == "failed" and int(job_row.get("attempts", 0)) < 3:
                job_row["status"] = "queued"
            else:
                job_row["status"] = status
            job_row["last_error"] = err
            return dict(job_row)

        if name == "desk_check_rate_limit":
            ws_id = str(params["p_workspace_id"])
            kind = str(params["p_kind"])
            limit = int(params["p_limit"])
            min_iv = int(params.get("p_min_interval_seconds") or 0)
            now_raw = params.get("p_now")
            now_dt = (
                datetime.fromisoformat(str(now_raw).replace("Z", "+00:00"))
                if now_raw
                else datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
            )
            if kind == "user_mutation_minute":
                subj = str(params["p_actor_id"])
                win = now_dt.replace(second=0, microsecond=0).isoformat()
                key = (ws_id, kind, subj, win)
                cur = self.rate_limits.get(key, {"count": 0, "last_event_at": now_dt})
                if cur["count"] >= limit:
                    return {"allowed": False, "reason": "mutation_rate_limit_exceeded", "count": cur["count"], "limit": limit, "retry_after_seconds": 60}
                cur = {"count": cur["count"] + 1, "last_event_at": now_dt}
                self.rate_limits[key] = cur
                return {"allowed": True, "count": cur["count"], "limit": limit, "retry_after_seconds": 0}
            if kind == "workspace_dispatch":
                cd_key = (ws_id, "workspace_dispatch_cooldown", "workspace", "1970-01-01T00:00:00+00:00")
                prev_cd = self.rate_limits.get(cd_key)
                if prev_cd and (now_dt - prev_cd["last_event_at"]).total_seconds() < min_iv:
                    rem = int(min_iv - (now_dt - prev_cd["last_event_at"]).total_seconds())
                    return {"allowed": False, "reason": "dispatch_cooldown_active", "retry_after_seconds": max(rem, 1)}
                day_win = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
                day_key = (ws_id, "workspace_dispatch_day", "workspace", day_win)
                day_cur = self.rate_limits.get(day_key, {"count": 0, "last_event_at": now_dt})
                if day_cur["count"] >= limit:
                    return {"allowed": False, "reason": "dispatch_daily_limit_exceeded", "count": day_cur["count"], "limit": limit, "retry_after_seconds": 3600}
                self.rate_limits[cd_key] = {"count": (prev_cd["count"] if prev_cd else 0) + 1, "last_event_at": now_dt}
                self.rate_limits[day_key] = {"count": day_cur["count"] + 1, "last_event_at": now_dt}
                return {"allowed": True, "count": day_cur["count"] + 1, "limit": limit, "retry_after_seconds": 0}

        if name == "desk_register_export":
            ws_id = str(params["p_workspace_id"])
            batch_id = str(params["p_batch_id"]) if params.get("p_batch_id") else None
            snap_id = str(params["p_call_snapshot_id"])
            idem_key = str(params["p_idempotency_key"])
            ws = self.workspaces[ws_id]
            snap = self.call_snapshots[snap_id]
            historical = (ws["current_policy_id"] != snap["policy_id"]) if batch_id is not None else False
            expected_kind = "approved_batch" if batch_id is not None else "call_only"
            match = next(
                (
                    art
                    for art in self.export_artifacts.values()
                    if art["workspace_id"] == ws_id
                    and art["package_kind"] == expected_kind
                    and art.get("batch_id") == batch_id
                    and art["policy_id"] == snap["policy_id"]
                    and art["call_snapshot_id"] == snap_id
                    and bool(art["manifest"].get("historical_policy", False)) is historical
                ),
                None,
            )
            if match is None:
                raise DeskRepositoryError(
                    f"[DESK_CONFLICT] Historical export artifact (historical_policy={historical}) is not yet available",
                    status_code=409,
                    code="55000",
                )
            existing_exp = self.exports.get((ws_id, idem_key))
            if existing_exp is not None:
                return {**existing_exp, "replayed": True, "status_code": 200}
            actor_id = str(params.get("p_actor_id") or "00000000-0000-0000-0000-000000000002")
            actor_role = "visitor" if actor_id == "00000000-0000-0000-0000-000000000002" else "maker"
            exp_id = str(uuid.uuid4())
            rec = {
                "export_id": exp_id,
                "artifact_id": match["id"],
                "workspace_id": ws_id,
                "package_kind": expected_kind,
                "batch_id": batch_id,
                "policy_id": snap["policy_id"],
                "call_snapshot_id": snap_id,
                "historical_policy": historical,
                "actor_id": actor_id,
                "actor_role": actor_role,
                "idempotency_key": idem_key,
                "replayed": False,
                "status_code": 201,
                "files": sorted(match["files"].keys()),
                "manifest": match["manifest"],
                "created_at": "2026-12-11T10:05:00Z",
            }
            self.exports[(ws_id, idem_key)] = rec
            return rec

        raise AssertionError(f"Unexpected RPC: {name}")


# ---------------------------------------------------------------------------
# 1. Pure-Python config, workflow, migration, builder, and dispatch tests
# ---------------------------------------------------------------------------
def test_config_and_workflows_satisfy_task6_invariants() -> None:
    cfg = load_desk_workflow_config()
    lifecycle = cfg.get("lifecycle")
    assert isinstance(lifecycle, dict), "config/desk_workflow.yml must define 'lifecycle' section"
    assert lifecycle["mutation_per_user_per_minute"] == 30
    assert lifecycle["dispatch_min_interval_seconds"] == 600
    assert lifecycle["max_dispatches_per_workspace_per_day"] == 12
    assert lifecycle["max_job_attempts"] == 3
    assert lifecycle["demo_retention_days"] == 7

    # Repository allowlist includes publish/claim/complete/rate-limit, never maintenance rotate/purge.
    assert {"desk_publish_run", "desk_claim_job", "desk_complete_job", "desk_check_rate_limit"}.issubset(ALLOWED_RPCS)
    assert "desk_rotate_demo" not in ALLOWED_RPCS
    assert "desk_purge_retired_demo" not in ALLOWED_RPCS

    # New additive migration exists and is verbatim in supabase/schema.sql.
    assert LIFECYCLE_MIGRATION_PATH.is_file(), f"Missing {LIFECYCLE_MIGRATION_PATH}"
    mig_text = LIFECYCLE_MIGRATION_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    schema_text = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert mig_text in schema_text, "supabase/schema.sql must embed 20261216_desk_lifecycle.sql verbatim"
    lower = re.sub(r"\s+", " ", mig_text.lower())
    for fn in (
        "create or replace function public.desk_publish_run(",
        "create or replace function public.desk_claim_job(",
        "create or replace function public.desk_complete_job(",
        "create or replace function public.desk_check_rate_limit(",
        "create or replace function public.desk_rotate_demo(",
        "create or replace function public.desk_purge_retired_demo(",
    ):
        assert fn in lower, fn
    assert "disable trigger" not in lower
    assert "current_setting(" not in lower
    assert "session_replication_role" not in lower

    # Workflows: desk_refresh.yml
    assert DESK_REFRESH_WORKFLOW_PATH.is_file()
    refresh_wf = yaml.safe_load(DESK_REFRESH_WORKFLOW_PATH.read_text(encoding="utf-8"))
    refresh_on = refresh_wf.get("on") or refresh_wf.get(True)
    assert "workflow_dispatch" in refresh_on
    crons = [entry["cron"] for entry in refresh_on.get("schedule", [])]
    assert "23 * * * *" in crons
    refresh_raw = DESK_REFRESH_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "train_marginability" not in refresh_raw, "No model training in refresh jobs"
    assert "git push" not in refresh_raw, "Never commit/push account or workflow state to Git"
    assert "--check-pending" in refresh_raw, "Must cheaply check for pending jobs before installing heavy deps"
    # Verify cheap check job does not install requirements.txt
    jobs = refresh_wf["jobs"]
    check_job = next(j for name, j in jobs.items() if "check" in name.lower())
    check_runs = "\n".join(str(s.get("run", "")) for s in check_job.get("steps", []))
    assert "requirements.txt" not in check_runs

    # Workflows: desk_sandbox_reset.yml
    assert DESK_RESET_WORKFLOW_PATH.is_file()
    reset_wf = yaml.safe_load(DESK_RESET_WORKFLOW_PATH.read_text(encoding="utf-8"))
    reset_on = reset_wf.get("on") or reset_wf.get(True)
    reset_crons = [entry["cron"] for entry in reset_on.get("schedule", [])]
    assert "17 17 * * *" in reset_crons, "Reset cron must be 17 17 * * * (00:17 ICT)"
    reset_raw = DESK_RESET_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "DESK_MAINTENANCE_DATABASE_URL" in reset_raw
    assert "SUPABASE_SERVICE_ROLE_KEY" not in reset_raw, "Maintenance reset must never use Render/service key"

    # Workflows: daily_phase1_heavy.yml publishes AFTER full-market refresh, NOT daily_ingest.yml
    heavy_raw = DAILY_PHASE1_WORKFLOW_PATH.read_text(encoding="utf-8")
    ingest_raw = DAILY_INGEST_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "build_desk_state.py" not in ingest_raw, "Desk publish belongs in daily_phase1_heavy.yml, not daily_ingest.yml"
    assert "build_desk_state.py" in heavy_raw
    assert heavy_raw.index("ingestion.full_market --daily") < heavy_raw.index("build_desk_state.py")
    assert "refs/heads/main" in heavy_raw
    assert "DATABRICKS" not in heavy_raw, "Desk publish must work independently of Databricks"

    # CI checks dry-run CLI
    ci_raw = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "scripts/build_desk_state.py" in ci_raw
    assert "scripts/reset_desk_sandbox.py" in ci_raw


def test_build_desk_state_dry_run_stale_session_and_idempotent_publish() -> None:
    from scripts.build_desk_state import build_desk_state

    ws_id = uuid.uuid4()
    inputs = _make_minimal_market_inputs(last_session=date(2026, 12, 11))

    # Stale session (requested Dec 14 when market data ends Dec 11) is reported, NOT stamped Dec 14.
    stale_dry = build_desk_state(
        date(2026, 12, 14),
        workspace_id=ws_id,
        dry_run=True,
        inputs=inputs,
    )
    assert stale_dry["dry_run"] is True
    assert stale_dry["requested_as_of"] == "2026-12-14"
    assert stale_dry["effective_as_of"] == "2026-12-11"
    assert stale_dry["latest_market_session"] == "2026-12-11"
    assert stale_dry["is_stale_session"] is True
    assert stale_dry["session_lag_days"] == 3
    assert stale_dry["counts"]["proposals"] == 3
    assert stale_dry["counts"]["call_rows"] == 10
    assert len(stale_dry["hashes"]["input_hash"]) == 64

    # Same inputs published twice to repository -> one run, no duplicated proposals; failure preserves prior state.
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "system")

    first = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    assert first["published"]["run_created"] is True
    assert first["is_stale_session"] is False
    assert len(repo.runs) == 1
    assert len(repo.proposals) == 3

    second = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    assert second["published"]["run_created"] is False
    assert len(repo.runs) == 1
    assert len(repo.proposals) == 3

    # Failure before commit preserves prior state cleanly.
    repo.fail_next_publish = True
    with pytest.raises(DeskRepositoryError):
        build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    assert len(repo.runs) == 1
    assert len(repo.proposals) == 3


def test_dispatch_desk_refresh_sends_only_job_id_and_enforces_quotas(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.desk_routes as desk_routes

    ws_id = uuid.uuid4()
    job_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")

    recorded_posts: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            self.text = ""

    class _FakeHttp:
        def __init__(self, codes: list[int]) -> None:
            self._codes = list(codes)

        def post(self, url: str, **kwargs: Any) -> _FakeResp:
            recorded_posts.append({"url": url, **kwargs})
            code = self._codes.pop(0) if self._codes else 204
            return _FakeResp(code)

    monkeypatch.setenv("DESK_GITHUB_DISPATCH_TOKEN", "gh_dispatch_test_token_only")
    monkeypatch.setenv("DESK_GITHUB_REPOSITORY", "owner/vn-market-risk-platform")
    monkeypatch.setenv("DESK_GITHUB_REF", "main")

    t0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    ok = desk_routes.dispatch_desk_refresh(
        job_id,
        workspace_id=ws_id,
        repo=repo,
        session=_FakeHttp([204]),
        now=t0,
    )
    assert ok is True
    assert len(recorded_posts) == 1
    assert recorded_posts[0]["url"] == (
        "https://api.github.com/repos/owner/vn-market-risk-platform/actions/workflows/desk_refresh.yml/dispatches"
    )
    assert recorded_posts[0]["json"] == {"ref": "main", "inputs": {"job_id": str(job_id)}}

    # Second dispatch inside 600s cooldown is suppressed (returns False; job stays queued).
    suppressed = desk_routes.dispatch_desk_refresh(
        uuid.uuid4(),
        workspace_id=ws_id,
        repo=repo,
        session=_FakeHttp([204]),
        now=t0 + timedelta(seconds=300),
    )
    assert suppressed is False
    assert len(recorded_posts) == 1

    # Dispatch after 600s succeeds up to 12/day, then 13th is suppressed until next day.
    for i in range(1, 12):
        assert (
            desk_routes.dispatch_desk_refresh(
                uuid.uuid4(),
                workspace_id=ws_id,
                repo=repo,
                session=_FakeHttp([204]),
                now=t0 + timedelta(seconds=601 * i),
            )
            is True
        )
    assert (
        desk_routes.dispatch_desk_refresh(
            uuid.uuid4(),
            workspace_id=ws_id,
            repo=repo,
            session=_FakeHttp([204]),
            now=t0 + timedelta(seconds=601 * 12),
        )
        is False
    )

    # GitHub HTTP failure returns False cleanly without raising.
    failed = desk_routes.dispatch_desk_refresh(
        uuid.uuid4(),
        workspace_id=ws_id,
        repo=repo,
        session=_FakeHttp([503]),
        now=t0 + timedelta(days=1),
    )
    assert failed is False


def test_api_mutation_rate_limit_and_jobs_queue_status(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.desk_routes as desk_routes
    import api.main as api_main

    ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    prop_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    repo.jobs[str(uuid.uuid4())] = {
        "workspace_id": str(ws_id),
        "id": str(uuid.uuid4()),
        "kind": "recompute_calls",
        "input_hash": "h1",
        "status": "paused",
        "attempts": 0,
        "payload": {"policy_id": str(uuid.uuid4())},
        "last_error": "Actions free-tier budget paused",
        "created_at": "2026-12-11T10:00:00Z",
    }

    # Pre-exhaust the 30/min counter in Postgres stand-in.
    now_dt = datetime.now(timezone.utc)
    for _ in range(30):
        res = repo.rpc(
            "desk_check_rate_limit",
            {
                "p_workspace_id": ws_id,
                "p_actor_id": maker_id,
                "p_kind": "user_mutation_minute",
                "p_limit": 30,
                "p_min_interval_seconds": 0,
                "p_now": now_dt,
            },
        )
        assert res["allowed"] is True

    monkeypatch.setattr(desk_routes, "get_desk_repository", lambda: repo)
    monkeypatch.setattr(
        desk_routes,
        "resolve_actor",
        lambda auth, wid, **_kw: DeskActor(
            user_id=maker_id,
            email="maker@demo.local",
            role="maker",
            workspace_id=wid,
            authenticated=True,
        ),
    )
    monkeypatch.setattr(desk_routes, "_utc_now", lambda: now_dt)

    client = TestClient(api_main.app)

    # Queue status endpoint exposes paused jobs with Cache-Control: no-store.
    jobs_resp = client.get(f"/api/desk/workspaces/{ws_id}/jobs")
    assert jobs_resp.status_code == 200
    assert jobs_resp.headers["cache-control"] == "no-store"
    assert jobs_resp.json()["items"][0]["status"] == "paused"

    # 31st mutation in the same minute returns HTTP 429 with Cache-Control: no-store.
    limited = client.post(
        f"/api/desk/workspaces/{ws_id}/proposals/{prop_id}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 1},
    )
    assert limited.status_code == 429
    assert limited.headers["cache-control"] == "no-store"


def test_call_export_registration_enforces_persistent_rate_limit_for_auth_and_visitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 3: POST /calls/{snapshot_id}/exports must enforce persistent rate limit for authenticated users and visitors."""
    import api.desk_routes as desk_routes
    import api.main as api_main
    from scripts.build_desk_state import build_desk_state

    desk_routes._load_lifecycle_config.cache_clear()
    ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    pub = build_desk_state(
        date(2026, 12, 11),
        workspace_id=ws_id,
        repo=repo,
        inputs=_make_minimal_market_inputs(date(2026, 12, 11)),
    )
    snap_id = pub["published"]["call_snapshot_id"]

    now_dt = datetime(2026, 12, 11, 10, 5, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(desk_routes, "get_desk_repository", lambda: repo)
    monkeypatch.setattr(desk_routes, "_utc_now", lambda: now_dt)

    def _resolve_actor(auth: str | None, wid: uuid.UUID, **_kw: Any) -> DeskActor:
        if auth == "Bearer maker-token":
            return DeskActor(
                user_id=maker_id,
                email="maker@demo.local",
                role="maker",
                workspace_id=wid,
                authenticated=True,
            )
        return DeskActor(
            user_id=None,
            email=None,
            role="visitor",
            workspace_id=wid,
            authenticated=False,
        )

    monkeypatch.setattr(desk_routes, "resolve_actor", _resolve_actor)
    client = TestClient(api_main.app)

    # 1. Authenticated user can register at most 30 call exports per minute (shared mutation bucket).
    for i in range(30):
        resp = client.post(
            f"/api/desk/workspaces/{ws_id}/calls/{snap_id}/exports",
            headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
            json={},
        )
        assert resp.status_code == 201, f"auth call export {i+1} failed: {resp.status_code} {resp.text}"
        assert resp.headers["cache-control"] == "no-store"

    exports_before_auth_limit = len(repo.exports)
    auth_blocked = client.post(
        f"/api/desk/workspaces/{ws_id}/calls/{snap_id}/exports",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={},
    )
    assert auth_blocked.status_code == 429
    assert auth_blocked.headers["cache-control"] == "no-store"
    assert int(auth_blocked.headers["retry-after"]) >= 1
    assert len(repo.exports) == exports_before_auth_limit

    # 2. Anonymous visitor uses an isolated, bounded persistent rate limit (config visitor_export_per_minute).
    cfg = desk_routes._load_lifecycle_config()
    visitor_limit = int(cfg.get("visitor_export_per_minute", 10))
    assert 1 <= visitor_limit <= 30

    for i in range(visitor_limit):
        resp = client.post(
            f"/api/desk/workspaces/{ws_id}/calls/{snap_id}/exports",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={},
        )
        assert resp.status_code == 201, f"visitor call export {i+1} failed: {resp.status_code} {resp.text}"
        assert resp.headers["cache-control"] == "no-store"

    exports_before_visitor_limit = len(repo.exports)
    visitor_blocked = client.post(
        f"/api/desk/workspaces/{ws_id}/calls/{snap_id}/exports",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={},
    )
    assert visitor_blocked.status_code == 429
    assert visitor_blocked.headers["cache-control"] == "no-store"
    assert int(visitor_blocked.headers["retry-after"]) >= 1
    assert len(repo.exports) == exports_before_visitor_limit


# ---------------------------------------------------------------------------
# 2. PostgreSQL-backed pipeline, CAS publish, job claim & retry tests (CI)
# ---------------------------------------------------------------------------
def test_publish_reuses_cloned_run_and_snapshot_ids() -> None:
    from scripts.build_desk_state import build_desk_state

    repo = _InMemoryLifecycleRepo()
    ws_id = uuid.uuid4()
    repo.add_workspace(ws_id, "demo")
    inputs = _make_minimal_market_inputs(date(2026, 12, 11))
    build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    # Rotation deliberately replaces system IDs with random workspace-local IDs.
    cloned_run_id, cloned_snapshot_id = str(uuid.uuid4()), str(uuid.uuid4())
    for run in repo.runs.values():
        run["id"] = cloned_run_id
    for snap in repo.call_snapshots.values():
        snap.update(id=cloned_snapshot_id, run_id=cloned_run_id,
                    book_id=next(iter(repo.books)), created_at="2026-12-11T01:00:00Z")
    build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    payload = _last_publish_run_payload(repo)
    assert payload["run"]["id"] == cloned_run_id
    assert payload["call_snapshot"]["id"] == cloned_snapshot_id
    assert payload["export_artifacts"][0]["manifest"]["snapshot_id"] == cloned_snapshot_id


def test_run_hash_includes_causal_disclosures_and_model_reasons() -> None:
    from scripts.build_desk_state import build_desk_state

    ws_id = uuid.uuid4()
    inputs = _make_minimal_market_inputs(date(2026, 12, 11))
    def digest() -> str:
        return build_desk_state(date(2026, 12, 11), workspace_id=ws_id,
                                dry_run=True, inputs=inputs)["hashes"]["input_hash"]
    original = digest()
    inputs["events"] = pd.DataFrame([{
        "ticker": "AAA", "event_date": "2026-12-11", "event_type": "warning",
        "detail": "Fixture warning", "source_url": "https://example.com/notice",
    }])
    with_notice = digest()
    assert with_notice != original
    inputs["events"].loc[0, "event_date"] = "2026-12-14"
    assert digest() == original
    inputs["scores"].at[0, "top_reasons"] = [{"feature": "vol_20d", "contribution": 0.3}]
    assert digest() != original


def test_run_hash_changes_on_1pct_volume_value_correction() -> None:
    from scripts.build_desk_state import build_desk_state

    ws_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    inputs = _make_minimal_market_inputs(date(2026, 12, 11))

    first = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    first_props = {p["ticker"]: p for p in _last_publish_run_payload(repo)["proposals"]}
    first_rf = next(r for r in first_props["AAA"]["reasons"] if r.get("code") == "risk_factors")

    # Apply a 1% volume/value correction to AAA that preserves close, tier, and suggested ratio
    # while changing ADTV and days_to_liquidate in the proposal risk_factors evidence.
    corrected = dict(inputs)
    ohlcv_corr = inputs["ohlcv"].copy()
    aaa_mask = ohlcv_corr["ticker"] == "AAA"
    ohlcv_corr.loc[aaa_mask, "volume"] = (ohlcv_corr.loc[aaa_mask, "volume"] * 1.01).round().astype(int)
    ohlcv_corr.loc[aaa_mask, "value_vnd"] = ohlcv_corr.loc[aaa_mask, "value_vnd"] * 1.01
    corrected["ohlcv"] = ohlcv_corr

    second = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=corrected)
    second_props = {p["ticker"]: p for p in _last_publish_run_payload(repo)["proposals"]}
    second_rf = next(r for r in second_props["AAA"]["reasons"] if r.get("code") == "risk_factors")

    assert second_rf["metrics"]["adtv_20d_bn_vnd"] != first_rf["metrics"]["adtv_20d_bn_vnd"]
    assert second_rf["metrics"]["days_to_liquidate"] != first_rf["metrics"]["days_to_liquidate"]
    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first["published"]["run_id"]


def test_run_hash_includes_frozen_book_holdings_outside_active_universe() -> None:
    """HIGH regression: price correction for a held ticker outside active universe must persist new calls & exports."""
    from risk.desk.contracts import LoanBook, LoanBookSourceKind
    from risk.desk.export import decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state

    as_of = date(2026, 12, 11)
    ws_id = uuid.uuid4()
    pol_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    inputs = _make_minimal_market_inputs(as_of)

    # Add OHLCV bars for OLD (held in frozen loan book, NOT present in universe_history / active tiers).
    old_dates = pd.bdate_range(end=pd.Timestamp(as_of), periods=35)
    old_rows = [
        {
            "date": d,
            "ticker": "OLD",
            "exchange": "HOSE",
            "open": 20.0,
            "high": 20.2,
            "low": 19.8,
            "close": 20.0,
            "adj_close": 20.0,
            "volume": 200_000,
            "value_vnd": 20.0 * 1000.0 * 200_000,
        }
        for d in old_dates
    ]
    inputs["ohlcv"] = pd.concat([inputs["ohlcv"], pd.DataFrame(old_rows)], ignore_index=True)

    # Existing workspace policy includes OLD (from before OLD left the active universe).
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    repo.policies[str(pol_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_id),
        "version": 1,
        "parent_id": None,
        "batch_id": None,
        "as_of": as_of.isoformat(),
        "approved_by": None,
        "approved_at": "2026-12-11T00:00:00Z",
        "source_kind": "bootstrap",
    }
    repo.policy_items[str(pol_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "40.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "OLD", "ratio_pct": "50.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_id)

    frozen_book = LoanBook(
        workspace_id=ws_id,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-OUTSIDE-1",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 1_200_000_000,
                "cash_vnd": 0,
                "positions": [{"ticker": "OLD", "exchange": "HOSE", "quantity": 100_000}],
            }
        ],
        content_hash="b" * 64,
    )

    first = build_desk_state(as_of, workspace_id=ws_id, repo=repo, existing_book=frozen_book, inputs=inputs)
    assert first["counts"]["tiers"] == 3  # OLD is outside active universe
    first_snap_id = first["published"]["call_snapshot_id"]
    first_shortfall = repo.call_snapshots[first_snap_id]["rows"][0]["shortfall_vnd"]
    assert first_shortfall > 0

    # Correct OLD's causal close on as_of from 20.0 -> 15.0 (active universe tiers & proposals stay identical).
    corrected = dict(inputs)
    ohlcv_corr = inputs["ohlcv"].copy()
    old_latest = (ohlcv_corr["ticker"] == "OLD") & (pd.to_datetime(ohlcv_corr["date"]).dt.date == as_of)
    assert int(old_latest.sum()) == 1
    ohlcv_corr.loc[old_latest, "close"] = 15.0
    ohlcv_corr.loc[old_latest, "adj_close"] = 15.0
    corrected["ohlcv"] = ohlcv_corr

    second = build_desk_state(as_of, workspace_id=ws_id, repo=repo, existing_book=frozen_book, inputs=corrected)
    second_snap_id = second["published"]["call_snapshot_id"]
    second_shortfall = repo.call_snapshots[second_snap_id]["rows"][0]["shortfall_vnd"]

    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first["published"]["run_id"]
    assert second_snap_id != first_snap_id
    assert second_shortfall > first_shortfall

    # Newly persisted call_only export reflects the corrected shortfall.
    exp = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": actor_id,
            "p_batch_id": None,
            "p_call_snapshot_id": second_snap_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    art = repo.export_artifacts[exp["artifact_id"]]
    raw_calls, _ = decode_and_verify_artifact_file(art["files"], art["manifest"], "calls.json")
    calls_doc = json.loads(raw_calls)
    assert calls_doc["records"][0]["shortfall_vnd"] == second_shortfall

    # Zero look-ahead: adding a future bar (> as_of) for OLD must NOT change as_of's input_hash.
    future_inputs = dict(corrected)
    future_bar = pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2026-12-14"),
                "ticker": "OLD",
                "exchange": "HOSE",
                "open": 5.0,
                "high": 5.0,
                "low": 5.0,
                "close": 5.0,
                "adj_close": 5.0,
                "volume": 200_000,
                "value_vnd": 1_000_000_000.0,
            }
        ]
    )
    future_inputs["ohlcv"] = pd.concat([corrected["ohlcv"], future_bar], ignore_index=True)
    future_dry = build_desk_state(as_of, workspace_id=ws_id, dry_run=True, repo=repo, existing_book=frozen_book, inputs=future_inputs)
    assert future_dry["hashes"]["input_hash"] == second["hashes"]["input_hash"]


def test_run_hash_includes_delisted_holding_last_bar_price_correction() -> None:
    """HIGH regression: price correction on the final pre-delisting bar of a delisted holding changes run & snapshot."""
    from risk.desk.contracts import LoanBook, LoanBookSourceKind
    from scripts.build_desk_state import build_desk_state

    as_of = date(2026, 12, 11)
    delist_date = date(2026, 12, 1)
    ws_id = uuid.uuid4()
    pol_id = uuid.uuid4()
    inputs = _make_minimal_market_inputs(as_of)

    # Mark DEL as explicitly delisted in universe_history before as_of, with OHLCV ending on delist_date.
    inputs["universe_history"] = pd.concat(
        [
            inputs["universe_history"],
            pd.DataFrame(
                [{"exchange": "HOSE", "ticker": "DEL", "valid_from": "2020-01-01", "valid_to": delist_date.isoformat()}]
            ),
        ],
        ignore_index=True,
    )
    del_dates = pd.bdate_range(end=pd.Timestamp(delist_date), periods=20)
    del_rows = [
        {
            "date": d,
            "ticker": "DEL",
            "exchange": "HOSE",
            "open": 18.0,
            "high": 18.2,
            "low": 17.8,
            "close": 18.0,
            "adj_close": 18.0,
            "volume": 100_000,
            "value_vnd": 18.0 * 1000.0 * 100_000,
        }
        for d in del_dates
    ]
    inputs["ohlcv"] = pd.concat([inputs["ohlcv"], pd.DataFrame(del_rows)], ignore_index=True)

    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    repo.policies[str(pol_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_id),
        "version": 1,
        "parent_id": None,
        "batch_id": None,
        "as_of": as_of.isoformat(),
        "approved_by": None,
        "approved_at": "2026-12-11T00:00:00Z",
        "source_kind": "bootstrap",
    }
    repo.policy_items[str(pol_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "40.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "DEL", "ratio_pct": "50.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_id)

    frozen_book = LoanBook(
        workspace_id=ws_id,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-DELISTED-1",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 1_000_000_000,
                "cash_vnd": 0,
                "positions": [{"ticker": "DEL", "exchange": "HOSE", "quantity": 100_000}],
            }
        ],
        content_hash="d" * 64,
    )

    first = build_desk_state(as_of, workspace_id=ws_id, repo=repo, existing_book=frozen_book, inputs=inputs)
    assert first["counts"]["tiers"] == 3  # DEL is delisted before as_of and excluded from active tiers
    first_snap_id = first["published"]["call_snapshot_id"]
    first_shortfall = repo.call_snapshots[first_snap_id]["rows"][0]["shortfall_vnd"]

    # Correct DEL's last pre-delisting close on 2026-12-01 (18.0 -> 12.0).
    corrected = dict(inputs)
    ohlcv_corr = inputs["ohlcv"].copy()
    del_last = (ohlcv_corr["ticker"] == "DEL") & (pd.to_datetime(ohlcv_corr["date"]).dt.date == delist_date)
    assert int(del_last.sum()) == 1
    ohlcv_corr.loc[del_last, "close"] = 12.0
    ohlcv_corr.loc[del_last, "adj_close"] = 12.0
    corrected["ohlcv"] = ohlcv_corr

    second = build_desk_state(as_of, workspace_id=ws_id, repo=repo, existing_book=frozen_book, inputs=corrected)
    second_snap_id = second["published"]["call_snapshot_id"]
    second_shortfall = repo.call_snapshots[second_snap_id]["rows"][0]["shortfall_vnd"]

    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first["published"]["run_id"]
    assert second_snap_id != first_snap_id
    assert second_shortfall > first_shortfall


def test_stale_publish_is_blocked_before_repository_mutation() -> None:
    from scripts.build_desk_state import build_desk_state

    repo = _InMemoryLifecycleRepo()
    ws_id = uuid.uuid4()
    repo.add_workspace(ws_id, "system")
    with pytest.raises(ValueError, match="Stale full-market session"):
        build_desk_state(date(2026, 12, 14), workspace_id=ws_id, repo=repo,
                         inputs=_make_minimal_market_inputs(date(2026, 12, 11)))
    assert repo.rpc_calls == []


def test_worker_records_safe_failure_without_exception_details(monkeypatch: pytest.MonkeyPatch) -> None:
    import scripts.build_desk_state as builder

    job_id, ws_id = uuid.uuid4(), uuid.uuid4()
    recorded = []
    class Repo:
        def rpc(self, name, params):
            recorded.append((name, params))
            if name == "desk_claim_job":
                return {"claimed": True, "job": {"id": str(job_id), "workspace_id": str(ws_id),
                        "payload": {"as_of": "2026-12-11"}}}
            return {}
    def fail(*args, **kwargs):
        raise RuntimeError("private connection detail must not reach jobs API")
    monkeypatch.setattr(builder, "build_desk_state", fail)
    with pytest.raises(RuntimeError):
        builder.process_queued_job(job_id, repo=Repo())
    assert recorded[-1][1]["p_error"] == "RuntimeError: desk refresh failed"


def test_lifecycle_sql_recovery_and_retention_guards() -> None:
    # Structural checks complement the disposable-Postgres behavior tests below.
    sql = LIFECYCLE_MIGRATION_PATH.read_text(encoding="utf-8")
    purge = sql.split("create or replace function public.desk_purge_retired_demo(")[1]
    assert purge.index("delete from public.batches") < purge.index("delete from public.policy_versions")
    claim = sql.split("create or replace function public.desk_claim_job(")[1].split(
        "create or replace function public.desk_complete_job(")[0]
    assert "interval '30 minutes'" in claim
    assert "pg_advisory_xact_lock" in sql
    assert "to desk_maintenance" in sql


def test_desk_complete_job_locks_and_rejects_retired_workspace() -> None:
    sql = LIFECYCLE_MIGRATION_PATH.read_text(encoding="utf-8")
    complete = sql.split("create or replace function public.desk_complete_job(")[1].split(
        "create or replace function public.desk_check_rate_limit(")[0].lower()
    assert "from public.workspaces" in complete, "desk_complete_job must lock and validate the workspace"
    assert "retired_at is not null" in complete, "desk_complete_job must reject retired workspaces"
    assert "active_workspace_id=" in complete, "desk_complete_job must include active_workspace_id hint"
    # Workspace lock + retirement check must happen BEFORE locking/updating desk_jobs or appending audit events.
    ws_lock_pos = complete.index("from public.workspaces")
    retire_pos = complete.index("retired_at is not null")
    update_pos = complete.index("update public.desk_jobs")
    audit_pos = complete.index("desk_append_audit")
    assert ws_lock_pos < retire_pos < update_pos < audit_pos


def test_desk_claim_job_rejects_retired_workspace_without_mutation() -> None:
    """MEDIUM regression: desk_claim_job must reject retired-workspace claims without mutating jobs or audit."""
    from scripts.build_desk_state import process_queued_job

    for label, path in (("lifecycle migration", LIFECYCLE_MIGRATION_PATH), ("schema.sql", SCHEMA_SQL_PATH)):
        sql = path.read_text(encoding="utf-8")
        claim = sql.split("create or replace function public.desk_claim_job(")[1].split(
            "create or replace function public.desk_complete_job("
        )[0].lower()
        assert "workspace retired before job execution" not in claim, (
            f"{label}: desk_claim_job must not mutate desk_jobs on a retired workspace"
        )
        assert "v_ws.retired_at is not null" in claim
        assert "[desk_conflict]" in claim
        assert "55000" in claim
        assert "active_workspace_id=" in claim

        # Explicit claim branch must raise conflict with active_workspace_id without mutating desk_jobs.
        explicit_branch, recovery_branch = claim.split("if p_job_id is not null then", 1)[1].split("\n  else\n", 1)
        explicit_retired = explicit_branch.split("if not found or v_ws.retired_at is not null then", 1)[1].split("end if;", 1)[0]
        assert "update public.desk_jobs" not in explicit_retired
        assert "raise exception" in explicit_retired
        assert "active_workspace_id=" in explicit_retired

        # Recovery branch must never mutate desk_jobs when a workspace is retired (skips via continue).
        assert "if not found or v_ws.retired_at is not null then" in recovery_branch
        for retired_chunk in recovery_branch.split("if not found or v_ws.retired_at is not null then")[1:]:
            retired_section = retired_chunk.split("end if;", 1)[0]
            assert "update public.desk_jobs" not in retired_section

    # End-to-end worker invocation against retired workspace (including previously succeeded jobs)
    # raises 55000 with active_workspace_id and leaves job intact.
    old_ws = uuid.uuid4()
    new_ws = uuid.uuid4()
    failed_job_id = uuid.uuid4()
    succeeded_job_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(old_ws, "demo", generation=1)
    repo.workspaces[str(old_ws)]["retired_at"] = "2026-12-13T17:17:00Z"
    repo.add_workspace(new_ws, "demo", generation=2)
    before_failed_job = {
        "workspace_id": str(old_ws),
        "id": str(failed_job_id),
        "kind": "recompute_calls",
        "input_hash": "retired-job-hash-failed",
        "status": "failed",
        "attempts": 0,
        "payload": {"as_of": "2026-12-11"},
        "last_error": "workspace retired during nightly demo rotation",
        "created_at": "2026-12-13T17:00:00Z",
        "updated_at": "2026-12-13T17:17:00Z",
    }
    before_succeeded_job = {
        "workspace_id": str(old_ws),
        "id": str(succeeded_job_id),
        "kind": "recompute_calls",
        "input_hash": "retired-job-hash-succeeded",
        "status": "succeeded",
        "attempts": 1,
        "payload": {"as_of": "2026-12-11"},
        "last_error": None,
        "created_at": "2026-12-13T16:00:00Z",
        "updated_at": "2026-12-13T16:05:00Z",
    }
    repo.jobs[str(failed_job_id)] = dict(before_failed_job)
    repo.jobs[str(succeeded_job_id)] = dict(before_succeeded_job)

    for target_id, expected_before in ((failed_job_id, before_failed_job), (succeeded_job_id, before_succeeded_job)):
        with pytest.raises(DeskRepositoryError) as exc_info:
            process_queued_job(target_id, repo=repo)
        assert exc_info.value.code == "55000"
        assert f"active_workspace_id={new_ws}" in (exc_info.value.hint or "")
        assert repo.jobs[str(target_id)] == expected_before


def test_desk_claim_job_uses_consistent_workspace_before_job_locking() -> None:
    """MEDIUM regression: explicit and recovery claims must both lock workspaces before desk_jobs to prevent rotation deadlocks."""
    for label, path in (("lifecycle migration", LIFECYCLE_MIGRATION_PATH), ("schema.sql", SCHEMA_SQL_PATH)):
        sql = path.read_text(encoding="utf-8")
        claim = sql.split("create or replace function public.desk_claim_job(")[1].split(
            "create or replace function public.desk_complete_job("
        )[0].lower()

        explicit_branch, recovery_branch = claim.split("if p_job_id is not null then", 1)[1].split("\n  else\n", 1)
        recovery_body = recovery_branch.split("\n  end if;\n", 1)[0]

        # 1. Explicit claim branch locks workspaces (FOR SHARE) strictly before locking desk_jobs (FOR UPDATE SKIP LOCKED).
        exp_ws_lock = explicit_branch.index("for share")
        exp_job_lock = explicit_branch.index("for update skip locked")
        assert exp_ws_lock < exp_job_lock, f"{label}: explicit claim must lock workspaces before desk_jobs"

        # 2. Recovery branch must NOT lock desk_jobs before workspaces in either stale-timeout cleanup or job claim.
        assert "for update of j skip locked" not in recovery_body, (
            f"{label}: recovery claim must not lock desk_jobs before locking workspaces"
        )
        assert "from public.workspaces w\n    where" not in recovery_body, (
            f"{label}: recovery stale-job cleanup must lock workspaces FOR SHARE before updating desk_jobs"
        )

        # Every desk_jobs lock/update in recovery_body must be preceded by a workspaces FOR SHARE lock.
        ws_lock_positions = [m.start() for m in re.finditer(r"from public\.workspaces\b[\s\S]*?for share;", recovery_body)]
        job_lock_positions = [m.start() for m in re.finditer(r"for update skip locked", recovery_body)]
        job_update_positions = [m.start() for m in re.finditer(r"update public\.desk_jobs", recovery_body)]
        assert len(ws_lock_positions) >= 2, f"{label}: recovery must lock workspaces FOR SHARE in both cleanup and claim loops"
        assert len(job_lock_positions) >= 2, f"{label}: recovery must lock desk_jobs FOR UPDATE SKIP LOCKED after workspace lock"
        assert len(job_update_positions) >= 1
        assert ws_lock_positions[0] < job_lock_positions[0] < job_update_positions[0], (
            f"{label}: stale-job cleanup must lock workspace before locking/updating desk_jobs"
        )
        assert ws_lock_positions[1] < job_lock_positions[1], (
            f"{label}: pending-job claim must lock workspace before locking desk_jobs"
        )


def test_approval_recompute_allows_post_session_approved_at_and_uses_policy_as_of() -> None:
    from risk.desk.calls import build_call_list
    from risk.desk.contracts import CallDataQuality
    from risk.desk.proposals import load_desk_workflow_config
    from risk.config import load_risk_config
    from scripts.build_desk_state import build_desk_state, process_queued_job

    ws_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    pol_v2_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    job_id = uuid.uuid4()

    inputs = _make_minimal_market_inputs(date(2026, 12, 11))
    # Checker approves v2 on Saturday 2026-12-12 (10:00 ICT) for Friday's 2026-12-11 EOD run.
    approved_next_day = datetime(2026, 12, 12, 3, 0, 0, tzinfo=timezone.utc)
    v2_policy = PolicySnapshot(
        version=PolicyVersion(
            workspace_id=ws_id,
            id=pol_v2_id,
            version=2,
            parent_id=None,
            batch_id=batch_id,
            as_of=date(2026, 12, 11),
            approved_by=checker_id,
            approved_at=approved_next_day,
            source_kind=PolicySourceKind.APPROVED_BATCH,
        ),
        items=(
            PolicyItem(workspace_id=ws_id, policy_id=pol_v2_id, exchange="HNX", ticker="HBS", ratio_pct=Decimal("0")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_v2_id, exchange="HOSE", ticker="AAA", ratio_pct=Decimal("30")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_v2_id, exchange="HOSE", ticker="BBB", ratio_pct=Decimal("40")),
        ),
    )

    # Strict default in build_call_list MUST still reject future approval date (historical backtest invariant).
    with pytest.raises(ValueError, match="approval business date"):
        build_call_list(
            date(2026, 12, 11),
            [{"account_id": "ACC-1", "loan_vnd": 100_000_000, "cash_vnd": 0, "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 10000}]}],
            inputs["ohlcv"],
            v2_policy,
            load_risk_config(),
            load_desk_workflow_config(),
        )

    # Queued approval recompute job (job_id is not None) MUST succeed for post-session approved_batch.
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v2_id)
    repo.policies[str(pol_v2_id)] = v2_policy.version.model_dump(mode="json")
    repo.policy_items[str(pol_v2_id)] = [it.model_dump(mode="json") for it in v2_policy.items]

    res = build_desk_state(
        date(2026, 12, 11),
        workspace_id=ws_id,
        job_id=job_id,
        repo=repo,
        inputs=inputs,
    )
    assert res["counts"]["export_artifacts"] == 3
    assert res["counts"]["call_rows"] == 10
    assert CallDataQuality.OK.value == "OK"

    # Finding 3: claiming a v2 job (as_of=2026-12-11) after v3 (as_of=2026-12-14, Monday) is approved
    # MUST recompute at v3's as_of (2026-12-14) so v3's approved_batch artifact is built.
    pol_v3_id = uuid.uuid4()
    batch_v3_id = uuid.uuid4()
    inputs_dec14 = _make_minimal_market_inputs(date(2026, 12, 14))
    v3_policy = PolicySnapshot(
        version=PolicyVersion(
            workspace_id=ws_id,
            id=pol_v3_id,
            version=3,
            parent_id=pol_v2_id,
            batch_id=batch_v3_id,
            as_of=date(2026, 12, 14),
            approved_by=checker_id,
            approved_at=datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone.utc),
            source_kind=PolicySourceKind.APPROVED_BATCH,
        ),
        items=(
            PolicyItem(workspace_id=ws_id, policy_id=pol_v3_id, exchange="HNX", ticker="HBS", ratio_pct=Decimal("0")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_v3_id, exchange="HOSE", ticker="AAA", ratio_pct=Decimal("20")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_v3_id, exchange="HOSE", ticker="BBB", ratio_pct=Decimal("40")),
        ),
    )
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v3_id)
    repo.policies[str(pol_v3_id)] = v3_policy.version.model_dump(mode="json")
    repo.policy_items[str(pol_v3_id)] = [it.model_dump(mode="json") for it in v3_policy.items]

    orig_rpc = repo.rpc
    def _rpc_with_claim(name: str, params: dict[str, Any]) -> Any:
        if name == "desk_claim_job":
            return {
                "claimed": True,
                "job": {
                    "id": str(job_id),
                    "workspace_id": str(ws_id),
                    "payload": {"as_of": "2026-12-11", "policy_id": str(pol_v2_id)},
                },
                "policy_version": v3_policy.version.model_dump(mode="json"),
            }
        return orig_rpc(name, params)
    repo.rpc = _rpc_with_claim  # type: ignore[method-assign]

    job_res = process_queued_job(job_id, repo=repo, inputs=inputs_dec14)
    assert job_res["claimed"] is True
    assert job_res["result"]["effective_as_of"] == "2026-12-14"
    assert job_res["result"]["counts"]["export_artifacts"] == 3


def test_approved_batch_prebuilds_historical_variant_for_export_after_v3() -> None:
    from risk.desk.export import APPROVED_BATCH_FILENAMES, decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state

    ws_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    batch_v2_id, pol_v2_id, job_v2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    batch_v3_id, pol_v3_id, job_v3_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    inputs = _make_minimal_market_inputs(date(2026, 12, 11))
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")

    def _install_approved_policy(pol_id: uuid.UUID, batch_id: uuid.UUID, version: int, aaa_ratio: str, parent_id: uuid.UUID | None) -> None:
        repo.policies[str(pol_id)] = {
            "workspace_id": str(ws_id),
            "id": str(pol_id),
            "version": version,
            "parent_id": str(parent_id) if parent_id else None,
            "batch_id": str(batch_id),
            "as_of": "2026-12-11",
            "approved_by": str(checker_id),
            "approved_at": "2026-12-11T10:00:00Z",
            "source_kind": "approved_batch",
        }
        repo.policy_items[str(pol_id)] = [
            {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
            {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": aaa_ratio},
            {"workspace_id": str(ws_id), "policy_id": str(pol_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
        ]
        repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_id)

    # 1. Approve v2 and run refresh worker -> prebuilds call_only + approved_batch (current & historical).
    _install_approved_policy(pol_v2_id, batch_v2_id, 2, "30.00", None)
    v2_res = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, job_id=job_v2_id, repo=repo, inputs=inputs)
    snap_v2_id = v2_res["published"]["call_snapshot_id"]

    # Export v2 while v2 is current -> uses historical_policy=False artifact.
    cur_export = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert cur_export["historical_policy"] is False
    assert cur_export["manifest"]["historical_policy"] is False
    cur_art = repo.export_artifacts[cur_export["artifact_id"]]
    for fname in APPROVED_BATCH_FILENAMES:
        decode_and_verify_artifact_file(cur_art["files"], cur_art["manifest"], fname)

    # 2. Approve v3 -> workspace current_policy_id advances to v3.
    _install_approved_policy(pol_v3_id, batch_v3_id, 3, "20.00", pol_v2_id)
    build_desk_state(date(2026, 12, 11), workspace_id=ws_id, job_id=job_v3_id, repo=repo, inputs=inputs)

    # 3. Register a new historical export of v2 AFTER approving v3 -> MUST succeed with historical_policy=True!
    hist_export = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert hist_export["historical_policy"] is True
    assert hist_export["manifest"]["historical_policy"] is True
    assert hist_export["artifact_id"] != cur_export["artifact_id"]
    hist_art = repo.export_artifacts[hist_export["artifact_id"]]
    for fname in APPROVED_BATCH_FILENAMES:
        decode_and_verify_artifact_file(hist_art["files"], hist_art["manifest"], fname)
    # Original current artifact remains immutable and unmodified.
    assert repo.export_artifacts[cur_export["artifact_id"]]["manifest"]["historical_policy"] is False


def test_delayed_v2_job_after_v3_approval_preserves_v2_historical_package() -> None:
    """MEDIUM regression: v3 approved before v2's first worker run must still build v2 historical artifacts + v3 current calls."""
    from risk.desk.export import APPROVED_BATCH_FILENAMES, decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state, process_queued_job

    ws_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    batch_v2_id, pol_v2_id, job_v2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    batch_v3_id, pol_v3_id, job_v3_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    inputs_dec11 = _make_minimal_market_inputs(date(2026, 12, 11))
    inputs_dec14 = _make_minimal_market_inputs(date(2026, 12, 14))
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")

    # 1. Initial v1 publish establishes the frozen loan book.
    v1_pub = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs_dec11)
    pol_v1_id = uuid.UUID(v1_pub["policy_id"])

    # 2. Approve v2 (as_of=2026-12-11) -> enqueue job_v2, but DO NOT run worker yet!
    repo.policies[str(pol_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_v2_id),
        "version": 2,
        "parent_id": str(pol_v1_id),
        "batch_id": str(batch_v2_id),
        "as_of": "2026-12-11",
        "approved_by": str(checker_id),
        "approved_at": "2026-12-12T03:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(pol_v2_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "30.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
    ]
    repo.jobs[str(job_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(job_v2_id),
        "kind": "recompute_calls",
        "input_hash": "job-v2-hash",
        "status": "queued",
        "attempts": 0,
        "payload": {
            "policy_id": str(pol_v2_id),
            "policy_version": 2,
            "batch_id": str(batch_v2_id),
            "as_of": "2026-12-11",
        },
        "last_error": None,
        "created_at": "2026-12-12T03:00:00Z",
    }

    # 3. Approve v3 (as_of=2026-12-14) BEFORE job_v2 has ever executed!
    repo.policies[str(pol_v3_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_v3_id),
        "version": 3,
        "parent_id": str(pol_v2_id),
        "batch_id": str(batch_v3_id),
        "as_of": "2026-12-14",
        "approved_by": str(checker_id),
        "approved_at": "2026-12-14T08:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(pol_v3_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "20.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "30.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v3_id)
    repo.jobs[str(job_v3_id)] = {
        "workspace_id": str(ws_id),
        "id": str(job_v3_id),
        "kind": "recompute_calls",
        "input_hash": "job-v3-hash",
        "status": "queued",
        "attempts": 0,
        "payload": {
            "policy_id": str(pol_v3_id),
            "policy_version": 3,
            "batch_id": str(batch_v3_id),
            "as_of": "2026-12-14",
        },
        "last_error": None,
        "created_at": "2026-12-14T08:00:00Z",
    }

    # Verify v2 has zero call snapshots and zero export artifacts before job_v2 runs.
    assert not any(s["policy_id"] == str(pol_v2_id) for s in repo.call_snapshots.values())
    assert not any(a["policy_id"] == str(pol_v2_id) for a in repo.export_artifacts.values())

    # 4. If historical v2 publish fails, job_v2 MUST NOT be marked succeeded (re-queued for retry).
    repo.fail_next_publish = True
    with pytest.raises(DeskRepositoryError):
        process_queued_job(job_v2_id, repo=repo, inputs=inputs_dec14)
    assert repo.jobs[str(job_v2_id)]["status"] == "queued"
    assert repo.jobs[str(job_v2_id)]["attempts"] == 1
    assert not any(s["policy_id"] == str(pol_v2_id) for s in repo.call_snapshots.values())

    # 5. Retry claims delayed job_v2 -> builds v2 historical artifacts first, then refreshes v3 current calls and completes job_v2.
    job_res = process_queued_job(job_v2_id, repo=repo, inputs=inputs_dec14)
    assert job_res["claimed"] is True
    assert repo.jobs[str(job_v2_id)]["status"] == "succeeded"
    assert repo.workspaces[str(ws_id)]["current_policy_id"] == str(pol_v3_id)

    # 5. v2's historical call snapshot & approved_batch (historical_policy=True) package MUST now be exportable!
    v2_snaps = [s for s in repo.call_snapshots.values() if s["policy_id"] == str(pol_v2_id)]
    assert len(v2_snaps) == 1
    assert v2_snaps[0]["as_of"] == "2026-12-11"
    snap_v2_id = v2_snaps[0]["id"]

    hist_v2_export = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert hist_v2_export["historical_policy"] is True
    assert hist_v2_export["manifest"]["historical_policy"] is True
    hist_v2_art = repo.export_artifacts[hist_v2_export["artifact_id"]]
    for fname in APPROVED_BATCH_FILENAMES:
        decode_and_verify_artifact_file(hist_v2_art["files"], hist_v2_art["manifest"], fname)

    # 6. Current operational calls & exports for v3 MUST ALSO be built and exportable!
    v3_snaps = [s for s in repo.call_snapshots.values() if s["policy_id"] == str(pol_v3_id)]
    assert len(v3_snaps) == 1
    assert v3_snaps[0]["as_of"] == "2026-12-14"
    snap_v3_id = v3_snaps[0]["id"]

    cur_v3_export = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v3_id,
            "p_call_snapshot_id": snap_v3_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert cur_v3_export["historical_policy"] is False
    call_v3_export = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": maker_id,
            "p_batch_id": None,
            "p_call_snapshot_id": snap_v3_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert call_v3_export["package_kind"] == "call_only"

    # 7. Workspace source_run_id must point to the current v3 run (2026-12-14), not the older historical v2 run.
    assert repo.workspaces[str(ws_id)]["source_run_id"] == job_res["result"]["published"]["run_id"]
    assert repo.jobs[str(job_v3_id)]["status"] == "succeeded"  # coalesced only AFTER v2 historical + v3 current succeeded
    assert job_res["historical_result"]["policy_id"] == str(pol_v2_id)
    assert job_res["historical_result"]["effective_as_of"] == "2026-12-11"
    assert job_res["result"]["policy_id"] == str(pol_v3_id)
    assert job_res["result"]["effective_as_of"] == "2026-12-14"


def test_concurrent_v3_approval_after_v2_claim_requeues_and_builds_v2_historical() -> None:
    """HIGH regression: if v3 is approved right after job_v2 is claimed, job_v2 must NOT complete without v2 artifacts."""
    from risk.desk.export import APPROVED_BATCH_FILENAMES, decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state, process_queued_job

    ws_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    batch_v2_id, pol_v2_id, job_v2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    batch_v3_id, pol_v3_id = uuid.uuid4(), uuid.uuid4()
    as_of = date(2026, 12, 11)
    inputs = _make_minimal_market_inputs(as_of)

    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    v1_pub = build_desk_state(as_of, workspace_id=ws_id, repo=repo, inputs=inputs)
    pol_v1_id = uuid.UUID(v1_pub["policy_id"])

    # Approve v2 on as_of -> enqueue job_v2.
    repo.policies[str(pol_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_v2_id),
        "version": 2,
        "parent_id": str(pol_v1_id),
        "batch_id": str(batch_v2_id),
        "as_of": as_of.isoformat(),
        "approved_by": str(checker_id),
        "approved_at": "2026-12-11T10:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(pol_v2_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "30.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v2_id)
    repo.jobs[str(job_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(job_v2_id),
        "kind": "recompute_calls",
        "input_hash": "job-v2-race-hash",
        "status": "queued",
        "attempts": 0,
        "payload": {
            "policy_id": str(pol_v2_id),
            "policy_version": 2,
            "batch_id": str(batch_v2_id),
            "as_of": as_of.isoformat(),
        },
        "last_error": None,
        "created_at": "2026-12-11T10:00:00Z",
    }

    # Simulate checker approving v3 on the SAME as_of immediately AFTER desk_claim_job returns v2 as current.
    orig_rpc = repo.rpc
    injected_v3 = {"done": False}

    def _rpc_with_midflight_v3(name: str, params: dict[str, Any]) -> Any:
        res = orig_rpc(name, params)
        if name == "desk_claim_job" and not injected_v3["done"]:
            injected_v3["done"] = True
            repo.policies[str(pol_v3_id)] = {
                "workspace_id": str(ws_id),
                "id": str(pol_v3_id),
                "version": 3,
                "parent_id": str(pol_v2_id),
                "batch_id": str(batch_v3_id),
                "as_of": as_of.isoformat(),
                "approved_by": str(checker_id),
                "approved_at": "2026-12-11T10:05:00Z",
                "source_kind": "approved_batch",
            }
            repo.policy_items[str(pol_v3_id)] = [
                {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
                {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "20.00"},
                {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "30.00"},
            ]
            repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v3_id)
        return res

    repo.rpc = _rpc_with_midflight_v3  # type: ignore[method-assign]

    # First attempt must fail CAS (re-queueing job_v2) rather than building only v3 and marking job_v2 succeeded!
    with pytest.raises((ValueError, DeskRepositoryError)):
        process_queued_job(job_v2_id, repo=repo, inputs=inputs)
    assert repo.jobs[str(job_v2_id)]["status"] == "queued"
    assert repo.jobs[str(job_v2_id)]["attempts"] == 1

    # Retry sees current_policy_id == v3 != job_policy_id (v2) -> builds v2 historical + v3 current!
    retry_res = process_queued_job(job_v2_id, repo=repo, inputs=inputs)
    assert retry_res["claimed"] is True
    assert repo.jobs[str(job_v2_id)]["status"] == "succeeded"
    assert retry_res["historical_result"]["policy_id"] == str(pol_v2_id)
    assert retry_res["result"]["policy_id"] == str(pol_v3_id)

    snap_v2_id = retry_res["historical_result"]["published"]["call_snapshot_id"]
    hist_v2 = repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": ws_id,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert hist_v2["historical_policy"] is True
    art_v2 = repo.export_artifacts[hist_v2["artifact_id"]]
    for fname in APPROVED_BATCH_FILENAMES:
        decode_and_verify_artifact_file(art_v2["files"], art_v2["manifest"], fname)


def test_daily_publish_same_as_of_after_policy_approval_changes_input_hash() -> None:
    from scripts.build_desk_state import build_desk_state

    ws_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    inputs = _make_minimal_market_inputs(date(2026, 12, 11))

    first = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    v1_id = uuid.UUID(first["policy_id"])
    v2_id = uuid.uuid4()
    v2_batch_id = uuid.uuid4()
    checker_id = uuid.uuid4()

    repo.policies[str(v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(v2_id),
        "version": 2,
        "parent_id": str(v1_id),
        "batch_id": str(v2_batch_id),
        "as_of": "2026-12-11",
        "approved_by": str(checker_id),
        "approved_at": "2026-12-11T10:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(v2_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(v2_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(v2_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "30.00"},
        {"workspace_id": str(ws_id), "policy_id": str(v2_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(v2_id)

    second = build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=inputs)
    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first["published"]["run_id"]


def test_artifact_retention_cap_and_retired_workspace_job_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.request
    from risk.desk.repository import DeskRepository
    from scripts.build_desk_state import build_desk_state, check_pending_jobs_stdlib

    # 1. Publish payload forwards lifecycle.max_retained_artifacts_per_workspace.
    ws_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "system")
    build_desk_state(date(2026, 12, 11), workspace_id=ws_id, repo=repo, inputs=_make_minimal_market_inputs(date(2026, 12, 11)))
    publish_payload = _last_publish_run_payload(repo)
    assert publish_payload["max_retained_artifacts"] == 50

    # 2. check_pending_jobs_stdlib and list_pending_jobs filter out retired workspaces.
    captured_urls: list[str] = []
    class _FakeResp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def _fake_urlopen(req, timeout=10.0):
        captured_urls.append(req.full_url)
        return _FakeResp(b"[]")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    check_pending_jobs_stdlib(supabase_url="https://example.supabase.co", service_key="sb_secret_test")
    assert len(captured_urls) == 1
    assert "workspaces%21inner" in captured_urls[0] or "workspaces!inner" in captured_urls[0]
    assert "workspaces.retired_at=is.null" in captured_urls[0]

    recorded_gets: list[dict[str, Any]] = []
    class _FakeSession:
        def get(self, url: str, **kwargs: Any):
            recorded_gets.append({"url": url, **kwargs})
            class _R:
                status_code = 200
                text = "[]"
                def json(self): return []
            return _R()
    desk_repo = DeskRepository(supabase_url="https://example.supabase.co", service_key="sb_secret_test", session=_FakeSession())
    desk_repo.list_pending_jobs(limit=10)
    assert recorded_gets[0]["params"].get("workspaces.retired_at") == "is.null"
    assert "workspaces!inner(retired_at)" in recorded_gets[0]["params"].get("select", "")

    # 3. Lifecycle SQL enforces rotation approved_at preservation, job coalescing on as_of,
    #    unregistered artifact pruning, and failing open jobs on workspace retirement.
    sql = LIFECYCLE_MIGRATION_PATH.read_text(encoding="utf-8")
    rotate = sql.split("create or replace function public.desk_rotate_demo(")[1].split(
        "create or replace function public.desk_purge_retired_demo(")[0]
    assert "v_sys_policy.approved_at" in rotate
    assert "update public.desk_jobs" in rotate
    publish_sql = sql.split("create or replace function public.desk_publish_run(")[1].split(
        "create or replace function public.desk_claim_job(")[0]
    assert "payload->>'as_of' = v_snap_as_of::text" in publish_sql
    assert "delete from public.export_artifacts" in publish_sql
    assert "not exists (" in publish_sql and "from public.exports" in publish_sql


def test_recovery_precheck_detects_abandoned_third_attempt_job_and_marks_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.parse
    import urllib.request
    from risk.desk.repository import DeskRepository
    from scripts.build_desk_state import check_pending_jobs_stdlib, process_queued_job

    now_utc = datetime.now(timezone.utc)
    stale_ts = (now_utc - timedelta(minutes=45)).isoformat()
    fresh_ts = (now_utc - timedelta(minutes=5)).isoformat()
    ws_id = uuid.uuid4()
    abandoned_job_id = uuid.uuid4()

    jobs_table: list[dict[str, Any]] = [
        {
            "id": str(abandoned_job_id),
            "workspace_id": str(ws_id),
            "status": "running",
            "attempts": 3,
            "updated_at": stale_ts,
            "last_error": None,
            "workspaces": {"retired_at": None},
        }
    ]

    def _matches_postgrest_filter(row: dict[str, Any], params: dict[str, str]) -> bool:
        def _eval_pred(expr: str) -> bool:
            expr = expr.strip()
            if expr.startswith("and(") and expr.endswith(")"):
                inner = expr[4:-1]
                return all(_eval_pred(part) for part in _split_top_level(inner))
            if expr.startswith("or(") and expr.endswith(")"):
                inner = expr[3:-1]
                return any(_eval_pred(part) for part in _split_top_level(inner))
            col, op, val = expr.split(".", 2)
            actual = row.get(col)
            if op == "eq":
                return str(actual) == val
            if op == "lt":
                if col == "attempts":
                    return int(actual) < int(val)
                return datetime.fromisoformat(str(actual).replace("Z", "+00:00")) < datetime.fromisoformat(
                    val.replace("Z", "+00:00")
                )
            raise AssertionError(f"Unsupported predicate: {expr}")

        def _split_top_level(text: str) -> list[str]:
            parts: list[str] = []
            depth = 0
            start = 0
            for idx, ch in enumerate(text):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    parts.append(text[start:idx])
                    start = idx + 1
            parts.append(text[start:])
            return parts

        for k, v in params.items():
            if k in ("select", "limit", "order"):
                continue
            if k == "workspaces.retired_at":
                retired = (row.get("workspaces") or {}).get("retired_at")
                if v == "is.null" and retired is not None:
                    return False
            elif k == "or":
                assert v.startswith("(") and v.endswith(")")
                if not any(_eval_pred(branch) for branch in _split_top_level(v[1:-1])):
                    return False
            elif k == "attempts" and v.startswith("lt."):
                if not (int(row["attempts"]) < int(v[3:])):
                    return False
            else:
                raise AssertionError(f"Unexpected filter param: {k}={v}")
        return True

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=10.0):
        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(req.full_url).query))
        matched = [row for row in jobs_table if _matches_postgrest_filter(row, qs)]
        return _FakeResp(json.dumps(matched).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    # 1. With ONLY an abandoned 3rd-attempt running job (no other queued jobs), precheck MUST detect it!
    precheck = check_pending_jobs_stdlib(supabase_url="https://example.supabase.co", service_key="sb_secret_test")
    assert precheck["has_pending"] is True
    assert precheck["pending_count"] == 1

    # DeskRepository.list_pending_jobs MUST also include the abandoned 3rd-attempt job.
    class _FakeSession:
        def get(self, url: str, **kwargs: Any):
            params = kwargs.get("params") or {}
            matched = [row for row in jobs_table if _matches_postgrest_filter(row, params)]

            class _R:
                status_code = 200
                text = json.dumps(matched)

                def json(self):
                    return matched

            return _R()

    desk_repo = DeskRepository(
        supabase_url="https://example.supabase.co",
        service_key="sb_secret_test",
        session=_FakeSession(),
    )
    pending_rows = desk_repo.list_pending_jobs(limit=10)
    assert [r["id"] for r in pending_rows] == [str(abandoned_job_id)]

    # 2. Recovery sweep runs desk_claim_job(None) -> marks the abandoned 3rd-attempt job failed without another queued job.
    class _CleanupRepo:
        def rpc(self, name: str, params: dict[str, Any]) -> Any:
            assert name == "desk_claim_job" and params == {"p_job_id": None}
            for row in jobs_table:
                if (
                    (row.get("workspaces") or {}).get("retired_at") is None
                    and row["status"] == "running"
                    and int(row["attempts"]) >= 3
                    and datetime.fromisoformat(row["updated_at"]) < now_utc - timedelta(minutes=30)
                ):
                    row["status"] = "failed"
                    row["last_error"] = row["last_error"] or "worker timed out after max attempts (3)"
            return {"claimed": False, "reason": "no_pending_jobs", "job_id": None}

    sweep = process_queued_job(None, repo=_CleanupRepo())
    assert sweep["claimed"] is False
    assert jobs_table[0]["status"] == "failed"
    assert "max attempts (3)" in (jobs_table[0]["last_error"] or "")

    # 3. Subsequent precheck sees no pending work (failed job, active running job, retired workspace job, and attempts=3 queued are excluded).
    jobs_table.extend(
        [
            {
                "id": str(uuid.uuid4()),
                "workspace_id": str(ws_id),
                "status": "running",
                "attempts": 3,
                "updated_at": fresh_ts,
                "last_error": None,
                "workspaces": {"retired_at": None},
            },
            {
                "id": str(uuid.uuid4()),
                "workspace_id": str(uuid.uuid4()),
                "status": "running",
                "attempts": 3,
                "updated_at": stale_ts,
                "last_error": None,
                "workspaces": {"retired_at": stale_ts},
            },
            {
                "id": str(uuid.uuid4()),
                "workspace_id": str(ws_id),
                "status": "queued",
                "attempts": 3,
                "updated_at": stale_ts,
                "last_error": None,
                "workspaces": {"retired_at": None},
            },
        ]
    )
    after = check_pending_jobs_stdlib(supabase_url="https://example.supabase.co", service_key="sb_secret_test")
    assert after["has_pending"] is False
    assert after["pending_count"] == 0

    # Normal queued job (<3 attempts) is still detected cleanly.
    jobs_table.append(
        {
            "id": str(uuid.uuid4()),
            "workspace_id": str(ws_id),
            "status": "queued",
            "attempts": 2,
            "updated_at": fresh_ts,
            "last_error": None,
            "workspaces": {"retired_at": None},
        }
    )
    queued_check = check_pending_jobs_stdlib(supabase_url="https://example.supabase.co", service_key="sb_secret_test")
    assert queued_check["has_pending"] is True
    assert queued_check["pending_count"] == 1


def test_build_desk_state_allows_zero_volume_held_ticker_in_full_market_live() -> None:
    """HIGH regression: zero-volume/suspended held ticker must not crash build_desk_state."""
    from risk.desk.contracts import LoanBook, LoanBookSourceKind
    from scripts.build_desk_state import build_desk_state

    ws_id = uuid.uuid4()
    as_of = date(2026, 12, 11)
    inputs = _make_minimal_market_inputs(as_of)

    # Full-market OHLCV has no data_mode column; simulate AAA having volume=0 and value_vnd=0
    # on its latest bar <= effective_as_of (e.g., suspended or zero-volume session) while
    # other rows in OHLCV still have positive volume/value (so tiers["data_mode"] is full_market_live).
    ohlcv = inputs["ohlcv"].copy()
    assert "data_mode" not in ohlcv.columns
    latest_aaa = (ohlcv["ticker"] == "AAA") & (pd.to_datetime(ohlcv["date"]).dt.date == as_of)
    assert int(latest_aaa.sum()) == 1
    ohlcv.loc[latest_aaa, "volume"] = 0
    ohlcv.loc[latest_aaa, "value_vnd"] = 0.0
    inputs["ohlcv"] = ohlcv

    frozen_book = LoanBook(
        workspace_id=ws_id,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-0001",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 100_000_000,
                "cash_vnd": 0,
                "positions": [
                    {"ticker": "AAA", "exchange": "HOSE", "quantity": 10_000},
                    {"ticker": "BBB", "exchange": "HOSE", "quantity": 5_000},
                ],
            }
        ],
        content_hash="a" * 64,
    )

    # 1. Dry-run succeeds and reports both tier/run data_mode and resolved call_data_mode.
    dry = build_desk_state(
        as_of,
        workspace_id=ws_id,
        dry_run=True,
        existing_book=frozen_book,
        inputs=inputs,
    )
    assert dry["data_mode"] == "full_market_live"
    assert dry["call_data_mode"] == "eod_close_proxy"

    # 2. EOD publish succeeds and preserves call_snapshot.data_mode in payload, summary, and export artifact.
    from risk.desk.export import decode_and_verify_artifact_file

    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "system")
    pub = build_desk_state(
        as_of,
        workspace_id=ws_id,
        dry_run=False,
        repo=repo,
        existing_book=frozen_book,
        inputs=inputs,
    )
    assert pub["data_mode"] == "full_market_live"
    assert pub["call_data_mode"] == "eod_close_proxy"
    eod_payload = _last_publish_run_payload(repo)
    assert eod_payload["run"]["data_mode"] == "full_market_live"
    assert eod_payload["call_snapshot"]["data_mode"] == "eod_close_proxy"
    call_art = eod_payload["export_artifacts"][0]
    raw_calls, _ = decode_and_verify_artifact_file(call_art["files"], call_art["manifest"], "calls.json")
    calls_json = json.loads(raw_calls)
    assert calls_json["data_mode"] == "eod_close_proxy"

    # 3. Queued approval call-recompute job also succeeds without ValueError.
    job_res = build_desk_state(
        as_of,
        workspace_id=ws_id,
        job_id=uuid.uuid4(),
        dry_run=False,
        repo=repo,
        existing_book=frozen_book,
        inputs=inputs,
    )
    assert job_res["data_mode"] == "full_market_live"
    assert job_res["call_data_mode"] == "eod_close_proxy"
    job_payload = _last_publish_run_payload(repo)
    assert job_payload["call_snapshot"]["data_mode"] == "eod_close_proxy"

    # 4. Explicit caller override inputs["data_mode"] = "full_market_live" still raises on contradiction.
    explicit_inputs = dict(inputs)
    explicit_inputs["data_mode"] = "full_market_live"
    with pytest.raises(ValueError, match="contradicts used price observations"):
        build_desk_state(
            as_of,
            workspace_id=ws_id,
            dry_run=True,
            existing_book=frozen_book,
            inputs=explicit_inputs,
        )


def test_desk_publish_run_relies_on_bootstrap_trigger_without_duplicate_audit() -> None:
    """LOW regression: desk_publish_run must not emit a duplicate policy_bootstrapped audit row."""
    transitions_sql = (REPO_ROOT / "supabase" / "migrations" / "20261214_desk_transitions.sql").read_text(encoding="utf-8")
    assert "trg_desk_audit_bootstrap" in transitions_sql
    assert "'policy_bootstrapped'" in transitions_sql

    for label, path in (
        ("lifecycle migration", LIFECYCLE_MIGRATION_PATH),
        ("schema.sql", SCHEMA_SQL_PATH),
    ):
        sql_text = path.read_text(encoding="utf-8")
        publish_fn = sql_text.split("create or replace function public.desk_publish_run(")[1].split(
            "create or replace function public.desk_claim_job("
        )[0]
        assert "'bootstrap'" in publish_fn, f"{label}: desk_publish_run must still insert bootstrap policy_versions"
        assert "policy_bootstrapped" not in publish_fn, (
            f"{label}: desk_publish_run must rely on trg_desk_audit_bootstrap instead of calling "
            "desk_append_audit for policy_bootstrapped a second time"
        )


def test_daily_publish_retries_and_approval_refresh(desk_pg_db: str) -> None:
    """Task 6 PG test: idempotent publish, rollback on failure, v2 approval refresh job & retry, CAS & rate limits."""
    import psycopg
    from psycopg import errors

    sys_ws = uuid.uuid4()
    demo_ws = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()

    def _bootstrap_policy_id(ws: uuid.UUID, as_of: str) -> str:
        # Same derivation as scripts/build_desk_state.py (bootstrap_pol_id).
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"desk:bootstrap-policy:{ws}:{as_of}"))

    def _publish_payload(as_of: str, input_hash: str, *, include_bootstrap: bool, policy_id: str | None = None) -> dict[str, Any]:
        snap_id = str(uuid.uuid4())
        book_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "run": {
                "as_of": as_of,
                "input_hash": input_hash,
                "evidence": {
                    "official_ineligible": ["HBS"],
                    "requested_as_of": as_of,
                    "effective_as_of": as_of,
                    "is_stale_session": False,
                },
                "data_mode": "full_market_live",
                "model_version": "test-v1",
                "config_hash": "cfg-hash-1",
            },
            "loan_book": {
                "id": book_id,
                "as_of": as_of,
                "source_kind": "synthetic",
                "seed": 42,
                "accounts": [
                    {
                        "account_id": "ACC-0001",
                        "base_as_of": as_of,
                        "loan_vnd": 340_000_000,
                        "cash_vnd": 0,
                        "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 50000}],
                    }
                ],
                "content_hash": "book-hash-fixed",
            },
            "proposals": [
                {
                    "ticker": "HBS",
                    "exchange": "HNX",
                    "as_of": as_of,
                    "base_policy_id": policy_id,
                    "action": "remove",
                    "current_ratio_pct": "0.00",
                    "proposed_ratio_pct": "0.00",
                    "p_ineligible_next": None,
                    "reasons": [{"code": "regulatory", "category": "regulatory"}],
                },
                {
                    "ticker": "AAA",
                    "exchange": "HOSE",
                    "as_of": as_of,
                    "base_policy_id": policy_id,
                    "action": "cut_ratio",
                    "current_ratio_pct": "40.00",
                    "proposed_ratio_pct": "20.00",
                    "p_ineligible_next": "0.65000000",
                    "reasons": [
                        {"code": "model_cut_cap"},
                        {
                            "code": "evidence_coverage",
                            "model_score": True,
                            "tier_data": True,
                            "official_list": True,
                            "complete": True,
                        },
                    ],
                },
            ],
            "call_snapshot": {
                "id": snap_id,
                "as_of": as_of,
                "data_mode": "full_market_live",
                "rows": [
                    {
                        "account_id": "ACC-0001",
                        "loan_vnd": 340_000_000,
                        "market_collateral_now_vnd": 1_000_000_000,
                        "approved_collateral_now_vnd": 500_000_000,
                        "approved_collateral_stress_vnd": 465_000_000,
                        "ltv_now": 0.68,
                        "ltv_stress": 0.7311828,
                        "market_ltv_now": 0.34,
                        "market_ltv_stress": 0.3655914,
                        "status_now": "OK",
                        "status_stress": "MARGIN_CALL",
                        "shortfall_vnd": 14_500_000,
                        "newly_crossing": True,
                        "zero_capacity": False,
                        "data_quality": "OK",
                        "missing_tickers": [],
                    }
                ],
                "content_hash": f"snap-{input_hash}",
            },
        }
        if include_bootstrap:
            # Mirror scripts/build_desk_state.py: the bootstrap Policy v1 id is deterministic and the
            # proposal rows already carry it, so a same-input_hash retry sends identical proposals.
            payload["bootstrap_policy"] = {
                "id": policy_id,
                "as_of": as_of,
                "items": [
                    {"exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
                    {"exchange": "HOSE", "ticker": "AAA", "ratio_pct": "40.00"},
                ],
            }
        return payload

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (sys_ws,))
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (demo_ws, maker_id, demo_ws, checker_id),
            )
        conn.commit()

        # 1. Publish same as_of/input_hash twice as service_role -> one run, no duplicated proposals.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_publish_run(%s, %s::jsonb, NULL, NULL)",
                    (sys_ws, json.dumps(_publish_payload("2026-12-11", "hash-dec11", include_bootstrap=True, policy_id=_bootstrap_policy_id(sys_ws, "2026-12-11")))),
                )
                sys_res1 = cur.fetchone()[0]
                assert sys_res1["run_created"] is True
                sys_pol_id = sys_res1["policy_id"]
                assert str(sys_pol_id) == _bootstrap_policy_id(sys_ws, "2026-12-11")
                sys_run_id = sys_res1["run_id"]

                cur.execute(
                    "SELECT public.desk_publish_run(%s, %s::jsonb, %s, %s)",
                    (
                        sys_ws,
                        json.dumps(_publish_payload("2026-12-11", "hash-dec11", include_bootstrap=False, policy_id=sys_pol_id)),
                        sys_pol_id,
                        sys_run_id,
                    ),
                )
                sys_res2 = cur.fetchone()[0]
                assert sys_res2["run_created"] is False
                assert sys_res2["run_id"] == sys_res1["run_id"]

                cur.execute("SELECT count(*) FROM public.desk_runs WHERE workspace_id = %s", (sys_ws,))
                assert cur.fetchone()[0] == 1
                cur.execute("SELECT count(*) FROM public.proposals WHERE workspace_id = %s", (sys_ws,))
                assert cur.fetchone()[0] == 2

        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.audit_log "
                "WHERE workspace_id = %s AND entity_id = %s::uuid AND action = 'policy_bootstrapped'",
                (sys_ws, sys_pol_id),
            )
            assert cur.fetchone()[0] == 1

        # 2. Failure before commit (e.g., invalid proposal ratio mismatch) preserves prior state cleanly.
        bad_payload = _publish_payload("2026-12-12", "hash-dec12-bad", include_bootstrap=False, policy_id=sys_pol_id)
        bad_payload["proposals"][1]["current_ratio_pct"] = "50.00"  # mismatches 40.00 in policy_items
        with pytest.raises(errors.InvalidParameterValue):
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_publish_run(%s, %s::jsonb, %s, %s)",
                        (sys_ws, json.dumps(bad_payload), sys_pol_id, sys_run_id),
                    )
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.desk_runs WHERE workspace_id = %s", (sys_ws,))
            assert cur.fetchone()[0] == 1

        # 3. Seed demo workspace, approve v2 batch -> queues 1 recompute_calls job, CALL returns recomputing (never v1).
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_publish_run(%s, %s::jsonb, NULL, NULL)",
                    (demo_ws, json.dumps(_publish_payload("2026-12-11", "hash-dec11", include_bootstrap=True, policy_id=_bootstrap_policy_id(demo_ws, "2026-12-11")))),
                )
                demo_pub = cur.fetchone()[0]
                demo_pol_v1 = demo_pub["policy_id"]
                demo_run_id = demo_pub["run_id"]
                demo_book_id = demo_pub["book_id"]

                cur.execute(
                    "SELECT id FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA' AND status = 'proposed'",
                    (demo_ws,),
                )
                aaa_prop_id = cur.fetchone()[0]

                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "decide_proposal",
                                "entity_id": str(aaa_prop_id),
                                "expected_revision": 1,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "override", "ratio_pct": "30.00", "reason": "liquidity cut"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                dec_id = cur.fetchone()[0]["entity_id"]

                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "create_batch",
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {
                                    "decision_ids": [dec_id],
                                    "base_policy_id": demo_pol_v1,
                                    "run_id": demo_run_id,
                                },
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                batch_id = cur.fetchone()[0]["entity_id"]

                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "submit_batch",
                                "entity_id": batch_id,
                                "expected_revision": 1,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )

                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        checker_id,
                        json.dumps(
                            {
                                "kind": "review_batch",
                                "entity_id": batch_id,
                                "expected_revision": 2,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "approve", "reason": "approved v2"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                approval = cur.fetchone()[0]
                demo_pol_v2 = approval["policy_version"]["id"]
                job_id = approval["job_id"]
                assert job_id is not None

                # Before worker finishes, desk_read_calls MUST return recomputing, NEVER v1 snapshot!
                cur.execute("SELECT public.desk_read_calls(%s, '2026-12-11', NULL, 50)", (demo_ws,))
                calls_pending = cur.fetchone()[0]
                assert calls_pending["status"] == "recomputing"
                assert calls_pending["policy_id"] == demo_pol_v2
                assert calls_pending["items"] == []
                assert calls_pending["job_id"] == job_id

                # Stale CAS publish targeting v1 policy MUST fail with 55000!
                with pytest.raises(errors.ObjectNotInPrerequisiteState) as cas_exc:
                    with conn.transaction():
                        cur.execute(
                            "SELECT public.desk_publish_run(%s, %s::jsonb, %s, %s)",
                            (
                                demo_ws,
                                json.dumps(_publish_payload("2026-12-11", "hash-stale", include_bootstrap=False, policy_id=demo_pol_v1)),
                                demo_pol_v1,
                                demo_run_id,
                            ),
                        )
                assert cas_exc.value.sqlstate == "55000"

                # Claim job (attempt 1), simulate transient failure -> re-queued; claim (attempt 2) -> publish v2 snapshot!
                cur.execute("SELECT public.desk_claim_job(%s)", (job_id,))
                claim1 = cur.fetchone()[0]
                assert claim1["claimed"] is True
                assert claim1["job"]["attempts"] == 1
                assert claim1["job"]["status"] == "running"

                cur.execute("SELECT public.desk_complete_job(%s, 'failed', 'transient timeout')", (job_id,))
                requeued = cur.fetchone()[0]
                assert requeued["status"] == "queued"
                assert requeued["attempts"] == 1

                cur.execute("SELECT public.desk_claim_job(%s)", (job_id,))
                claim2 = cur.fetchone()[0]
                assert claim2["claimed"] is True
                assert claim2["job"]["attempts"] == 2

                v2_publish = {
                    "run": {
                        "id": demo_run_id,
                        "as_of": "2026-12-11",
                        "input_hash": "hash-dec11",
                        "evidence": {"official_ineligible": ["HBS"]},
                        "data_mode": "full_market_live",
                        "model_version": "test-v1",
                        "config_hash": "cfg-hash-1",
                    },
                    "loan_book": {
                        "id": demo_book_id,
                        "as_of": "2026-12-11",
                        "source_kind": "synthetic",
                        "seed": 42,
                        "accounts": [],
                        "content_hash": "book-hash-fixed",
                    },
                    "call_snapshot": {
                        "as_of": "2026-12-11",
                        "data_mode": "full_market_live",
                        "rows": [
                            {
                                "account_id": "ACC-0001",
                                "loan_vnd": 340_000_000,
                                "market_collateral_now_vnd": 1_000_000_000,
                                "approved_collateral_now_vnd": 300_000_000,
                                "approved_collateral_stress_vnd": 279_000_000,
                                "ltv_now": 1.13333333,
                                "ltv_stress": 1.21863799,
                                "market_ltv_now": 0.34,
                                "market_ltv_stress": 0.3655914,
                                "status_now": "FORCE_SELL",
                                "status_stress": "FORCE_SELL",
                                "shortfall_vnd": 144_700_000,
                                "newly_crossing": False,
                                "zero_capacity": False,
                                "data_quality": "OK",
                                "missing_tickers": [],
                            }
                        ],
                        "content_hash": "snap-v2-hash",
                    },
                    "job_id": job_id,
                }
                cur.execute(
                    "SELECT public.desk_publish_run(%s, %s::jsonb, %s, %s)",
                    (demo_ws, json.dumps(v2_publish), demo_pol_v2, demo_run_id),
                )
                v2_res = cur.fetchone()[0]
                assert v2_res["policy_id"] == demo_pol_v2

                # Now desk_read_calls returns ready with v2 snapshot (shortfall 144,700,000).
                cur.execute("SELECT public.desk_read_calls(%s, '2026-12-11', NULL, 50)", (demo_ws,))
                calls_v2 = cur.fetchone()[0]
                assert calls_v2["status"] == "ready"
                assert calls_v2["policy_id"] == demo_pol_v2
                assert calls_v2["policy_version"] == 2
                assert calls_v2["items"][0]["shortfall_vnd"] == 144_700_000

                # Rate-limit counters persist in Postgres across queries/connections.
                t_rl = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
                cur.execute(
                    "SELECT public.desk_check_rate_limit(%s, NULL, 'workspace_dispatch', 12, 600, %s)",
                    (demo_ws, t_rl),
                )
                assert cur.fetchone()[0]["allowed"] is True
                cur.execute(
                    "SELECT public.desk_check_rate_limit(%s, NULL, 'workspace_dispatch', 12, 600, %s)",
                    (demo_ws, t_rl + timedelta(seconds=300)),
                )
                assert cur.fetchone()[0]["allowed"] is False
        conn.commit()


class _PgServiceRepo:
    """Minimal service_role PostgreSQL adapter matching DeskRepository.page/rpc for PG integration tests."""

    _SPECS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
        "workspaces": ("id", (("generation", "desc"), ("id", "asc"))),
        "desk_runs": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
        "policy_versions": ("workspace_id", (("version", "desc"), ("id", "asc"))),
        "policy_items": ("workspace_id", (("exchange", "asc"), ("ticker", "asc"), ("policy_id", "asc"))),
        "memos": ("workspace_id", (("as_of", "desc"), ("revision", "desc"), ("id", "asc"))),
        "proposals": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
        "loan_books": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
        "call_snapshots": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
        "export_artifacts": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
        "desk_jobs": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
    }

    def __init__(self, db_url: str) -> None:
        self.db_url = db_url

    def page(
        self,
        table: str,
        workspace_id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        import psycopg
        from psycopg import sql

        ws_col, order_spec = self._SPECS[table]
        clauses = [sql.SQL("{} = %s").format(sql.Identifier(ws_col))]
        params: list[Any] = [str(workspace_id)]
        if filters:
            for col, val in filters.items():
                if val is None:
                    clauses.append(sql.SQL("{} IS NULL").format(sql.Identifier(col)))
                else:
                    clauses.append(sql.SQL("{} = %s").format(sql.Identifier(col)))
                    params.append(val.isoformat() if isinstance(val, (date, datetime)) else str(val))
        order_sql = sql.SQL(", ").join(
            sql.SQL("{} {}").format(sql.Identifier(c), sql.SQL("DESC" if d == "desc" else "ASC"))
            for c, d in order_spec
        )
        query = sql.SQL("SELECT to_jsonb(t) FROM public.{} t WHERE {} ORDER BY {} LIMIT %s").format(
            sql.Identifier(table),
            sql.SQL(" AND ").join(clauses),
            order_sql,
        )
        params.append(limit)
        with psycopg.connect(self.db_url, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(query, params)
                rows = [r[0] for r in cur.fetchall()]
            conn.commit()
        return {"items": rows, "next_cursor": None, "limit": limit, "workspace_id": str(workspace_id)}

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        import psycopg

        def _s(v: Any) -> Any:
            return None if v is None else str(v)

        try:
            with psycopg.connect(self.db_url, autocommit=False) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    if name == "desk_publish_run":
                        cur.execute(
                            "SELECT public.desk_publish_run(%s::uuid, %s::jsonb, %s::uuid, %s::uuid)",
                            (
                                _s(params["p_workspace_id"]),
                                json.dumps(params["p_payload"]),
                                _s(params.get("p_expected_policy_id")),
                                _s(params.get("p_expected_source_run_id")),
                            ),
                        )
                    elif name == "desk_claim_job":
                        cur.execute("SELECT public.desk_claim_job(%s::uuid)", (_s(params.get("p_job_id")),))
                    elif name == "desk_complete_job":
                        cur.execute(
                            "SELECT public.desk_complete_job(%s::uuid, %s::text, %s::text)",
                            (_s(params["p_job_id"]), params["p_status"], params.get("p_error")),
                        )
                    elif name == "desk_transition":
                        cur.execute(
                            "SELECT public.desk_transition(%s::uuid, %s::uuid, %s::jsonb, %s::uuid)",
                            (
                                _s(params["p_workspace_id"]),
                                _s(params["p_actor_id"]),
                                json.dumps(params["p_command"]),
                                _s(params.get("p_request_id")),
                            ),
                        )
                    elif name == "desk_register_export":
                        cur.execute(
                            "SELECT public.desk_register_export(%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::uuid)",
                            (
                                _s(params["p_workspace_id"]),
                                _s(params["p_actor_id"]),
                                _s(params.get("p_batch_id")),
                                _s(params["p_call_snapshot_id"]),
                                _s(params["p_idempotency_key"]),
                            ),
                        )
                    elif name == "desk_publish_memo":
                        cur.execute(
                            "SELECT public.desk_publish_memo(%s::uuid, %s::jsonb)",
                            (_s(params["p_workspace_id"]), json.dumps(params["p_payload"])),
                        )
                    else:
                        raise AssertionError(f"Unsupported RPC in _PgServiceRepo: {name}")
                    res = cur.fetchone()[0]
                conn.commit()
                return res
        except psycopg.Error as exc:
            raise DeskRepositoryError(
                str(exc),
                status_code=400,
                code=exc.sqlstate,
                hint=exc.diag.message_hint if exc.diag else None,
            ) from exc


def test_pg_volume_value_correction_replaces_revision_and_invalidates_batch(desk_pg_db: str) -> None:
    """Finding 1 PG regression: 1% volume/value correction changes run hash, replaces proposal rev, invalidates batch."""
    import psycopg
    from psycopg import errors
    from scripts.build_desk_state import build_desk_state

    demo_ws = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    pg_repo = _PgServiceRepo(desk_pg_db)

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (demo_ws, maker_id, demo_ws, checker_id),
            )
        conn.commit()

    inputs = _make_minimal_market_inputs(date(2026, 12, 11))
    first = build_desk_state(date(2026, 12, 11), workspace_id=demo_ws, repo=pg_repo, inputs=inputs)
    # The daily memo step publishes through the real desk_publish_memo SQL (never a silent failure).
    assert first["memo"]["status"] == "published", first["memo"]
    assert first["memo"]["source_kind"] == "deterministic_template"
    memo_rows = pg_repo.page("memos", demo_ws, limit=5, filters={"as_of": date(2026, 12, 11)})["items"]
    assert [m["id"] for m in memo_rows] == [first["memo"]["memo_id"]] and memo_rows[0]["status"] == "draft"
    first_run_id = first["published"]["run_id"]
    pol_v1_id = first["published"]["policy_id"]

    # Maker decides AAA proposal (rev 1), creates batch, and submits it for checker review.
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT id, reasons FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA' AND revision = 1",
                (demo_ws,),
            )
            rev1_id, rev1_reasons = cur.fetchone()
            rev1_rf = next(r for r in rev1_reasons if r.get("code") == "risk_factors")

            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "decide_proposal",
                            "entity_id": str(rev1_id),
                            "expected_revision": 1,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {"action": "override", "ratio_pct": "30.00", "reason": "pre-correction decision"},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            dec_id = cur.fetchone()[0]["entity_id"]

            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "create_batch",
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {
                                "decision_ids": [dec_id],
                                "base_policy_id": pol_v1_id,
                                "run_id": first_run_id,
                            },
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            batch_id = cur.fetchone()[0]["entity_id"]

            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "submit_batch",
                            "entity_id": batch_id,
                            "expected_revision": 1,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
        conn.commit()

    # Apply 1% volume/value correction to AAA; close, tier, and suggested ratio remain unchanged.
    corrected = dict(inputs)
    ohlcv_corr = inputs["ohlcv"].copy()
    aaa_mask = ohlcv_corr["ticker"] == "AAA"
    ohlcv_corr.loc[aaa_mask, "volume"] = (ohlcv_corr.loc[aaa_mask, "volume"] * 1.01).round().astype(int)
    ohlcv_corr.loc[aaa_mask, "value_vnd"] = ohlcv_corr.loc[aaa_mask, "value_vnd"] * 1.01
    corrected["ohlcv"] = ohlcv_corr

    second = build_desk_state(date(2026, 12, 11), workspace_id=demo_ws, repo=pg_repo, inputs=corrected)
    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first_run_id
    assert second["published"]["proposal_refresh"]["superseded"] >= 1
    assert second["published"]["proposal_refresh"]["invalidated_batches"] == 1

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT revision, status, supersedes_id, run_id, reasons FROM public.proposals "
                "WHERE workspace_id = %s AND ticker = 'AAA' ORDER BY revision ASC",
                (demo_ws,),
            )
            rows = cur.fetchall()
            assert len(rows) == 2
            assert rows[0][0] == 1 and rows[0][1] == "superseded"
            assert rows[1][0] == 2 and rows[1][1] == "proposed"
            assert rows[1][2] == rev1_id
            assert str(rows[1][3]) == second["published"]["run_id"]
            rev2_rf = next(r for r in rows[1][4] if r.get("code") == "risk_factors")
            assert rev2_rf["metrics"]["adtv_20d_bn_vnd"] != rev1_rf["metrics"]["adtv_20d_bn_vnd"]
            assert rev2_rf["metrics"]["days_to_liquidate"] != rev1_rf["metrics"]["days_to_liquidate"]

            cur.execute("SELECT status FROM public.batches WHERE workspace_id = %s AND id = %s", (demo_ws, batch_id))
            assert cur.fetchone()[0] == "invalidated"

            # Checker cannot approve the invalidated batch.
            with pytest.raises(errors.ObjectNotInPrerequisiteState):
                with conn.transaction():
                    cur.execute(
                        "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                        (
                            demo_ws,
                            checker_id,
                            json.dumps(
                                {
                                    "kind": "review_batch",
                                    "entity_id": batch_id,
                                    "expected_revision": 2,
                                    "idempotency_key": str(uuid.uuid4()),
                                    "payload": {"action": "approve", "reason": "stale attempt"},
                                }
                            ),
                            uuid.uuid4(),
                        ),
                    )
        conn.commit()


def test_pg_export_v2_after_approving_v3_uses_prebuilt_historical_artifact(desk_pg_db: str) -> None:
    """Finding 3 PG regression: exporting v2 after approving v3 succeeds using prebuilt historical_policy=true artifact."""
    import psycopg
    from risk.desk.contracts import today_vn
    from risk.desk.export import APPROVED_BATCH_FILENAMES, decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state, process_queued_job

    demo_ws = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    pg_repo = _PgServiceRepo(desk_pg_db)

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (demo_ws, maker_id, demo_ws, checker_id),
            )
        conn.commit()

    as_of_d = max(date(2026, 12, 11), today_vn())
    while as_of_d.weekday() >= 5:
        as_of_d += timedelta(days=1)

    inputs = _make_minimal_market_inputs(as_of_d)
    v1_pub = build_desk_state(as_of_d, workspace_id=demo_ws, repo=pg_repo, inputs=inputs)

    def _approve_override(ticker: str, ratio_pct: str, base_pol_id: str, run_id: str) -> tuple[str, str, str]:
        with psycopg.connect(desk_pg_db, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT id, revision FROM public.proposals WHERE workspace_id = %s AND ticker = %s "
                    "AND status IN ('proposed', 'decided') ORDER BY revision DESC LIMIT 1",
                    (demo_ws, ticker),
                )
                prop_id, prop_rev = cur.fetchone()
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "decide_proposal",
                                "entity_id": str(prop_id),
                                "expected_revision": prop_rev,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "override", "ratio_pct": ratio_pct, "reason": f"override {ticker}"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                dec_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "create_batch",
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {
                                    "decision_ids": [dec_id],
                                    "base_policy_id": base_pol_id,
                                    "run_id": run_id,
                                },
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                b_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "submit_batch",
                                "entity_id": b_id,
                                "expected_revision": 1,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        checker_id,
                        json.dumps(
                            {
                                "kind": "review_batch",
                                "entity_id": b_id,
                                "expected_revision": 2,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "approve", "reason": f"approve {ticker}"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                appr = cur.fetchone()[0]
            conn.commit()
        return b_id, appr["policy_version"]["id"], appr["job_id"]

    # 1. Approve v2 and process its call-recompute job (prebuilds current + historical approved_batch artifacts).
    batch_v2_id, pol_v2_id, job_v2_id = _approve_override("AAA", "30.00", v1_pub["published"]["policy_id"], v1_pub["published"]["run_id"])
    v2_job_res = process_queued_job(uuid.UUID(job_v2_id), repo=pg_repo, inputs=inputs)
    assert v2_job_res["claimed"] is True
    snap_v2_id = v2_job_res["result"]["published"]["call_snapshot_id"]

    # 2. Register current export of v2 while v2 is active.
    cur_v2_export = pg_repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": demo_ws,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert cur_v2_export["status_code"] == 201
    assert cur_v2_export["historical_policy"] is False

    # 3. Publish fresh proposals against v2, approve v3, and process v3's recompute job.
    v2_refresh = build_desk_state(as_of_d, workspace_id=demo_ws, repo=pg_repo, inputs=inputs)
    batch_v3_id, pol_v3_id, job_v3_id = _approve_override("BBB", "30.00", pol_v2_id, v2_refresh["published"]["run_id"])
    assert pol_v3_id != pol_v2_id
    v3_job_res = process_queued_job(uuid.UUID(job_v3_id), repo=pg_repo, inputs=inputs)
    assert v3_job_res["claimed"] is True

    # 4. Register a NEW historical export of v2 AFTER v3 is approved -> MUST succeed with historical_policy=True!
    hist_v2_export = pg_repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": demo_ws,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert hist_v2_export["status_code"] == 201
    assert hist_v2_export["historical_policy"] is True
    assert hist_v2_export["manifest"]["historical_policy"] is True
    assert hist_v2_export["artifact_id"] != cur_v2_export["artifact_id"]

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT files, manifest FROM public.export_artifacts WHERE workspace_id = %s AND id = %s",
                (demo_ws, hist_v2_export["artifact_id"]),
            )
            files_json, manifest = cur.fetchone()
            for fname in APPROVED_BATCH_FILENAMES:
                decode_and_verify_artifact_file(files_json, manifest, fname)
        conn.commit()


def test_pg_abandoned_third_attempt_job_becomes_failed_without_other_queued_jobs(desk_pg_db: str) -> None:
    """Finding 4 PG regression: abandoned 3rd-attempt running job transitions to failed via desk_claim_job(NULL)."""
    import psycopg

    demo_ws = uuid.uuid4()
    pol_id = uuid.uuid4()
    job_id = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, as_of, approved_at, source_kind)
                VALUES (%s, %s, 1, '2026-12-11', '2026-12-11T00:00:00Z'::timestamptz, 'bootstrap')
                """,
                (demo_ws, pol_id),
            )
            cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (pol_id, demo_ws))
            cur.execute(
                """
                INSERT INTO public.desk_jobs
                    (workspace_id, id, kind, input_hash, status, attempts, payload)
                VALUES (%s, %s, 'recompute_calls', 'job-timeout-3', 'queued', 0, %s::jsonb)
                """,
                (demo_ws, job_id, json.dumps({"policy_id": str(pol_id), "as_of": "2026-12-11"})),
            )
        conn.commit()

        # Exhaust attempts 1 and 2 via transient failure, then claim attempt 3 and simulate >30m timeout.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                for attempt in (1, 2):
                    cur.execute("SELECT public.desk_claim_job(NULL)")
                    claimed = cur.fetchone()[0]
                    assert claimed["claimed"] is True
                    assert claimed["job"]["attempts"] == attempt
                    cur.execute("SELECT public.desk_complete_job(%s, 'failed', NULL)", (job_id,))
                    assert cur.fetchone()[0]["status"] == "queued"

                cur.execute("SELECT public.desk_claim_job(NULL)")
                claim3 = cur.fetchone()[0]
                assert claim3["claimed"] is True
                assert claim3["job"]["attempts"] == 3
                assert claim3["job"]["status"] == "running"

        # Age attempt 3 past the 30-minute lease with NO other queued jobs in the database.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.desk_jobs SET updated_at = now() - interval '45 minutes' WHERE workspace_id = %s AND id = %s",
                    (demo_ws, job_id),
                )

        # Recovery sweep calls desk_claim_job(NULL) -> marks abandoned 3rd-attempt job visibly failed.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute("SELECT public.desk_claim_job(NULL)")
                res = cur.fetchone()[0]
                assert res["claimed"] is False
                assert res["reason"] == "no_pending_jobs"

                cur.execute(
                    "SELECT status, attempts, last_error FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                    (demo_ws, job_id),
                )
                status, attempts, last_error = cur.fetchone()
                assert status == "failed"
                assert attempts == 3
                assert "max attempts (3)" in (last_error or "")

                cur.execute("SELECT public.desk_read_calls(%s, '2026-12-11', NULL, 50)", (demo_ws,))
                calls_view = cur.fetchone()[0]
                assert calls_view["job_id"] == str(job_id)
                assert calls_view["job_status"] == "failed"
        conn.commit()


def test_pg_held_price_correction_outside_universe_persists_updated_calls_and_exports(desk_pg_db: str) -> None:
    """HIGH PG regression: correcting price of a held ticker outside active universe persists new call snapshot & export."""
    import psycopg
    from risk.desk.contracts import LoanBook, LoanBookSourceKind
    from risk.desk.export import decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state

    as_of = date(2026, 12, 11)
    demo_ws = uuid.uuid4()
    pol_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    pg_repo = _PgServiceRepo(desk_pg_db)

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, as_of, approved_at, source_kind)
                VALUES (%s, %s, 1, %s, (%s || 'T00:00:00Z')::timestamptz, 'bootstrap')
                """,
                (demo_ws, pol_id, as_of, as_of.isoformat()),
            )
            cur.execute(
                """
                INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
                VALUES
                  (%s, %s, 'HNX', 'HBS', 0.00),
                  (%s, %s, 'HOSE', 'AAA', 40.00),
                  (%s, %s, 'HOSE', 'BBB', 40.00),
                  (%s, %s, 'HOSE', 'OLD', 50.00)
                """,
                (demo_ws, pol_id, demo_ws, pol_id, demo_ws, pol_id, demo_ws, pol_id),
            )
            cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (pol_id, demo_ws))
        conn.commit()

    inputs = _make_minimal_market_inputs(as_of)
    old_dates = pd.bdate_range(end=pd.Timestamp(as_of), periods=35)
    old_rows = [
        {
            "date": d,
            "ticker": "OLD",
            "exchange": "HOSE",
            "open": 20.0,
            "high": 20.2,
            "low": 19.8,
            "close": 20.0,
            "adj_close": 20.0,
            "volume": 200_000,
            "value_vnd": 20.0 * 1000.0 * 200_000,
        }
        for d in old_dates
    ]
    inputs["ohlcv"] = pd.concat([inputs["ohlcv"], pd.DataFrame(old_rows)], ignore_index=True)

    frozen_book = LoanBook(
        workspace_id=demo_ws,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-OUTSIDE-PG-1",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 1_200_000_000,
                "cash_vnd": 0,
                "positions": [{"ticker": "OLD", "exchange": "HOSE", "quantity": 100_000}],
            }
        ],
        content_hash="c" * 64,
    )

    first = build_desk_state(as_of, workspace_id=demo_ws, repo=pg_repo, existing_book=frozen_book, inputs=inputs)
    first_snap_id = first["published"]["call_snapshot_id"]

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_read_calls(%s, %s, NULL, 50)", (demo_ws, as_of))
            calls_before = cur.fetchone()[0]
        conn.commit()
    assert calls_before["snapshot_id"] == first_snap_id
    first_shortfall = calls_before["items"][0]["shortfall_vnd"]
    assert first_shortfall > 0

    corrected = dict(inputs)
    ohlcv_corr = inputs["ohlcv"].copy()
    old_latest = (ohlcv_corr["ticker"] == "OLD") & (pd.to_datetime(ohlcv_corr["date"]).dt.date == as_of)
    ohlcv_corr.loc[old_latest, "close"] = 15.0
    ohlcv_corr.loc[old_latest, "adj_close"] = 15.0
    corrected["ohlcv"] = ohlcv_corr

    second = build_desk_state(as_of, workspace_id=demo_ws, repo=pg_repo, existing_book=frozen_book, inputs=corrected)
    second_snap_id = second["published"]["call_snapshot_id"]
    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first["published"]["run_id"]
    assert second_snap_id != first_snap_id

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_read_calls(%s, %s, NULL, 50)", (demo_ws, as_of))
            calls_after = cur.fetchone()[0]
        conn.commit()
    assert calls_after["snapshot_id"] == second_snap_id
    second_shortfall = calls_after["items"][0]["shortfall_vnd"]
    assert second_shortfall > first_shortfall

    exp = pg_repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": demo_ws,
            "p_actor_id": actor_id,
            "p_batch_id": None,
            "p_call_snapshot_id": second_snap_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT files, manifest FROM public.export_artifacts WHERE workspace_id = %s AND id = %s",
                (demo_ws, exp["artifact_id"]),
            )
            files_json, manifest = cur.fetchone()
        conn.commit()
    raw_calls, _ = decode_and_verify_artifact_file(files_json, manifest, "calls.json")
    calls_doc = json.loads(raw_calls)
    assert calls_doc["records"][0]["shortfall_vnd"] == second_shortfall


def test_pg_delayed_v2_job_after_v3_approval_preserves_v2_historical_package(desk_pg_db: str) -> None:
    """MEDIUM PG regression: v3 approved before v2's first worker execution still builds v2 historical package + v3 calls."""
    import psycopg
    from risk.desk.contracts import today_vn
    from risk.desk.export import APPROVED_BATCH_FILENAMES, decode_and_verify_artifact_file
    from scripts.build_desk_state import build_desk_state, process_queued_job

    demo_ws = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    pg_repo = _PgServiceRepo(desk_pg_db)

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (demo_ws, maker_id, demo_ws, checker_id),
            )
        conn.commit()

    as_of_d1 = max(date(2026, 12, 11), today_vn())
    while as_of_d1.weekday() >= 5:
        as_of_d1 += timedelta(days=1)
    as_of_d2 = as_of_d1 + timedelta(days=1)
    while as_of_d2.weekday() >= 5:
        as_of_d2 += timedelta(days=1)

    inputs_d1 = _make_minimal_market_inputs(as_of_d1)
    inputs_d2 = _make_minimal_market_inputs(as_of_d2)
    v1_pub = build_desk_state(as_of_d1, workspace_id=demo_ws, repo=pg_repo, inputs=inputs_d1)

    def _approve_override(ticker: str, ratio_pct: str, base_pol_id: str, run_id: str) -> tuple[str, str, str]:
        with psycopg.connect(desk_pg_db, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT id, revision FROM public.proposals WHERE workspace_id = %s AND ticker = %s "
                    "AND status IN ('proposed', 'decided') ORDER BY revision DESC LIMIT 1",
                    (demo_ws, ticker),
                )
                prop_id, prop_rev = cur.fetchone()
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "decide_proposal",
                                "entity_id": str(prop_id),
                                "expected_revision": prop_rev,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "override", "ratio_pct": ratio_pct, "reason": f"override {ticker}"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                dec_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "create_batch",
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {
                                    "decision_ids": [dec_id],
                                    "base_policy_id": base_pol_id,
                                    "run_id": run_id,
                                },
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                b_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "submit_batch",
                                "entity_id": b_id,
                                "expected_revision": 1,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        checker_id,
                        json.dumps(
                            {
                                "kind": "review_batch",
                                "entity_id": b_id,
                                "expected_revision": 2,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "approve", "reason": f"approve {ticker}"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                appr = cur.fetchone()[0]
            conn.commit()
        return b_id, appr["policy_version"]["id"], appr["job_id"]

    # 1. Approve v2 on d1 -> enqueues job_v2, but DO NOT run worker yet!
    batch_v2_id, pol_v2_id, job_v2_id = _approve_override("AAA", "30.00", v1_pub["published"]["policy_id"], v1_pub["published"]["run_id"])

    # 2. Next-day EOD publish on d2 refreshes proposals against v2 (without building d1 approved_batch artifacts),
    #    and checker approves v3 on d2 BEFORE job_v2's first worker execution!
    d2_eod = build_desk_state(as_of_d2, workspace_id=demo_ws, repo=pg_repo, inputs=inputs_d2)
    batch_v3_id, pol_v3_id, job_v3_id = _approve_override("BBB", "30.00", pol_v2_id, d2_eod["published"]["run_id"])
    assert pol_v3_id != pol_v2_id

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT count(*) FROM public.export_artifacts "
                "WHERE workspace_id = %s AND policy_id = %s AND package_kind = 'approved_batch'",
                (demo_ws, pol_v2_id),
            )
            assert cur.fetchone()[0] == 0
        conn.commit()

    # 3. Now process delayed job_v2 -> MUST persist v2's d1 historical snapshot + artifact AND v3's d2 current calls + artifacts!
    res = process_queued_job(uuid.UUID(job_v2_id), repo=pg_repo, inputs=inputs_d2)
    assert res["claimed"] is True
    assert res["historical_result"]["policy_id"] == pol_v2_id
    assert res["historical_result"]["effective_as_of"] == as_of_d1.isoformat()
    assert res["result"]["policy_id"] == pol_v3_id
    assert res["result"]["effective_as_of"] == as_of_d2.isoformat()
    snap_v2_id = res["historical_result"]["published"]["call_snapshot_id"]
    snap_v3_id = res["result"]["published"]["call_snapshot_id"]

    # 4. Register historical export of v2 AFTER v3 is current -> MUST succeed with historical_policy=True!
    hist_v2_export = pg_repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": demo_ws,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v2_id,
            "p_call_snapshot_id": snap_v2_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert hist_v2_export["status_code"] == 201
    assert hist_v2_export["historical_policy"] is True
    assert hist_v2_export["manifest"]["historical_policy"] is True

    # 5. Current operational calls & v3 export are ALSO ready!
    cur_v3_export = pg_repo.rpc(
        "desk_register_export",
        {
            "p_workspace_id": demo_ws,
            "p_actor_id": maker_id,
            "p_batch_id": batch_v3_id,
            "p_call_snapshot_id": snap_v3_id,
            "p_idempotency_key": uuid.uuid4(),
        },
    )
    assert cur_v3_export["status_code"] == 201
    assert cur_v3_export["historical_policy"] is False

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_read_calls(%s, %s, NULL, 50)", (demo_ws, as_of_d2))
            calls_v3 = cur.fetchone()[0]
            assert calls_v3["status"] == "ready"
            assert calls_v3["policy_id"] == pol_v3_id
            assert calls_v3["policy_version"] == 3

            cur.execute("SELECT source_run_id FROM public.workspaces WHERE id = %s", (demo_ws,))
            ws_source_run_id = str(cur.fetchone()[0])
            assert ws_source_run_id != res["historical_result"]["published"]["run_id"]

            cur.execute(
                "SELECT files, manifest FROM public.export_artifacts WHERE workspace_id = %s AND id = %s",
                (demo_ws, hist_v2_export["artifact_id"]),
            )
            files_json, manifest = cur.fetchone()
            for fname in APPROVED_BATCH_FILENAMES:
                decode_and_verify_artifact_file(files_json, manifest, fname)
        conn.commit()


def test_delayed_recompute_worker_rejected_after_corrected_same_date_eod_same_policy() -> None:
    """HIGH regression: delayed recomputation with older prices must not overwrite corrected same-date EOD under same policy."""
    from risk.desk.contracts import LoanBook, LoanBookSourceKind
    from scripts.build_desk_state import build_desk_state, process_queued_job

    # 1. Both lifecycle migration and schema.sql must compare expected evidence revision atomically in desk_publish_run.
    for label, path in (("lifecycle migration", LIFECYCLE_MIGRATION_PATH), ("schema.sql", SCHEMA_SQL_PATH)):
        sql_text = path.read_text(encoding="utf-8")
        publish_fn = sql_text.split("create or replace function public.desk_publish_run(")[1].split(
            "create or replace function public.desk_claim_job("
        )[0].lower()
        assert "p_expected_source_run_id uuid" in publish_fn, (
            f"{label}: desk_publish_run must accept p_expected_source_run_id for evidence-revision CAS"
        )
        assert "v_ws.source_run_id is distinct from p_expected_source_run_id" in publish_fn, (
            f"{label}: desk_publish_run must compare v_ws.source_run_id against p_expected_source_run_id atomically"
        )
        # Evidence CAS must run before mutating desk_runs or call_snapshots.
        cas_pos = publish_fn.index("v_ws.source_run_id is distinct from p_expected_source_run_id")
        run_insert_pos = publish_fn.index("insert into public.desk_runs")
        snap_insert_pos = publish_fn.index("insert into public.call_snapshots")
        assert cas_pos < run_insert_pos < snap_insert_pos, f"{label}: evidence CAS must precede mutations"

    # 2. Simulate the race: worker claims recompute_calls with older prices (AAA=20.0); before it commits,
    #    a corrected same-date EOD publish (AAA=15.0) commits under the SAME policy; older worker must fail CAS.
    as_of = date(2026, 12, 11)
    ws_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")

    old_inputs = _make_minimal_market_inputs(as_of)
    corrected_inputs = dict(old_inputs)
    ohlcv_corr = old_inputs["ohlcv"].copy()
    latest_aaa = (ohlcv_corr["ticker"] == "AAA") & (pd.to_datetime(ohlcv_corr["date"]).dt.date == as_of)
    ohlcv_corr.loc[latest_aaa, "close"] = 15.0
    ohlcv_corr.loc[latest_aaa, "adj_close"] = 15.0
    corrected_inputs["ohlcv"] = ohlcv_corr

    frozen_book = LoanBook(
        workspace_id=ws_id,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-RACE-1",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 600_000_000,
                "cash_vnd": 0,
                "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 100_000}],
            }
        ],
        content_hash="e" * 64,
    )

    # Initial EOD publish with old prices P1 under bootstrap v1.
    v1_pub = build_desk_state(as_of, workspace_id=ws_id, repo=repo, existing_book=frozen_book, inputs=old_inputs)
    pol_v1_id = uuid.UUID(v1_pub["policy_id"])
    run_v1_id = v1_pub["published"]["run_id"]
    assert repo.workspaces[str(ws_id)]["source_run_id"] == run_v1_id

    # Checker approves v2 (AAA ratio cut to 30%) and queues recompute_calls job_1.
    pol_v2_id = uuid.uuid4()
    batch_v2_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    repo.policies[str(pol_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_v2_id),
        "version": 2,
        "parent_id": str(pol_v1_id),
        "batch_id": str(batch_v2_id),
        "as_of": as_of.isoformat(),
        "approved_by": str(checker_id),
        "approved_at": "2026-12-11T10:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(pol_v2_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "30.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v2_id)

    job_id = uuid.uuid4()
    repo.jobs[str(job_id)] = {
        "workspace_id": str(ws_id),
        "id": str(job_id),
        "kind": "recompute_calls",
        "input_hash": "job-race-v2",
        "status": "queued",
        "attempts": 0,
        "payload": {"policy_id": str(pol_v2_id), "as_of": as_of.isoformat()},
        "last_error": None,
        "created_at": "2026-12-11T10:00:01Z",
    }

    # Wrap repo so corrected same-date EOD commits AFTER delayed worker claims & computes with P1,
    # right before the delayed worker attempts desk_publish_run!
    corrected_eod_holder: dict[str, Any] = {}

    class _RacingRepo:
        def __init__(self, inner: _InMemoryLifecycleRepo) -> None:
            self._inner = inner
            self._injected = False

        def page(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return self._inner.page(*args, **kwargs)

        def rpc(self, name: str, params: dict[str, Any]) -> Any:
            if name == "desk_publish_run" and not self._injected:
                self._injected = True
                # Corrected same-date EOD commits under the SAME policy pol_v2 while older worker is in flight!
                corrected_eod_holder["result"] = build_desk_state(
                    as_of,
                    workspace_id=ws_id,
                    repo=self._inner,
                    existing_book=frozen_book,
                    inputs=corrected_inputs,
                )
            return self._inner.rpc(name, params)

    racing_repo = _RacingRepo(repo)
    with pytest.raises(DeskRepositoryError) as exc_info:
        process_queued_job(job_id, repo=racing_repo, inputs=old_inputs)
    assert exc_info.value.code == "55000"

    corrected_pub = corrected_eod_holder["result"]["published"]
    corrected_run_id = corrected_pub["run_id"]
    corrected_snap_id = corrected_pub["call_snapshot_id"]
    assert corrected_run_id != run_v1_id

    # Workspace still points to corrected EOD run and ONLY corrected snapshot exists for pol_v2!
    assert repo.workspaces[str(ws_id)]["source_run_id"] == corrected_run_id
    v2_snaps = [s for s in repo.call_snapshots.values() if s["policy_id"] == str(pol_v2_id)]
    assert len(v2_snaps) == 1
    assert v2_snaps[0]["id"] == corrected_snap_id
    # Corrected AAA=15.0 -> approved_collateral = 100,000 * 15,000 * 30% = 450,000,000 VND (vs stale 600,000,000 VND).
    assert v2_snaps[0]["rows"][0]["approved_collateral_now_vnd"] == 450_000_000
    assert v2_snaps[0]["rows"][0]["shortfall_vnd"] > 250_000_000
    # Failed delayed job was re-queued (attempts=1 < 3) for fresh retry against corrected data.
    assert repo.jobs[str(job_id)]["status"] == "queued"
    assert repo.jobs[str(job_id)]["attempts"] == 1

    # Fresh retry with corrected prices sees updated source_run_id and succeeds cleanly.
    retry_res = process_queued_job(job_id, repo=repo, inputs=corrected_inputs)
    assert retry_res["claimed"] is True
    assert repo.jobs[str(job_id)]["status"] == "succeeded"
    final_snap = repo.call_snapshots[retry_res["result"]["published"]["call_snapshot_id"]]
    assert final_snap["rows"][0]["approved_collateral_now_vnd"] == 450_000_000


def test_pg_delayed_recompute_rejected_after_corrected_same_date_eod_same_policy(desk_pg_db: str) -> None:
    """HIGH PG regression: corrected same-date EOD commits before older recompute worker finishes; CALL stays current."""
    import psycopg
    from risk.desk.contracts import LoanBook, LoanBookSourceKind, today_vn
    from scripts.build_desk_state import build_desk_state, process_queued_job

    demo_ws = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    pg_repo = _PgServiceRepo(desk_pg_db)

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (demo_ws, maker_id, demo_ws, checker_id),
            )
        conn.commit()

    as_of = max(date(2026, 12, 11), today_vn())
    while as_of.weekday() >= 5:
        as_of += timedelta(days=1)

    old_inputs = _make_minimal_market_inputs(as_of)
    corrected_inputs = dict(old_inputs)
    ohlcv_corr = old_inputs["ohlcv"].copy()
    latest_aaa = (ohlcv_corr["ticker"] == "AAA") & (pd.to_datetime(ohlcv_corr["date"]).dt.date == as_of)
    ohlcv_corr.loc[latest_aaa, "close"] = 15.0
    ohlcv_corr.loc[latest_aaa, "adj_close"] = 15.0
    corrected_inputs["ohlcv"] = ohlcv_corr

    frozen_book = LoanBook(
        workspace_id=demo_ws,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-PG-RACE-1",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 600_000_000,
                "cash_vnd": 0,
                "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 100_000}],
            }
        ],
        content_hash="f" * 64,
    )

    # 1. Publish initial EOD with old prices P1 (AAA=20.0).
    v1_pub = build_desk_state(as_of, workspace_id=demo_ws, repo=pg_repo, existing_book=frozen_book, inputs=old_inputs)
    pol_v1_id = v1_pub["published"]["policy_id"]
    run_v1_id = v1_pub["published"]["run_id"]

    # 2. Maker/checker approve v2 (AAA ratio cut to 30%) -> queues recompute_calls job_1.
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT id FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA' AND status = 'proposed'",
                (demo_ws,),
            )
            prop_id = cur.fetchone()[0]
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "decide_proposal",
                            "entity_id": str(prop_id),
                            "expected_revision": 1,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {"action": "override", "ratio_pct": "30.00", "reason": "v2 ratio cut"},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            dec_id = cur.fetchone()[0]["entity_id"]
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "create_batch",
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {
                                "decision_ids": [dec_id],
                                "base_policy_id": pol_v1_id,
                                "run_id": run_v1_id,
                            },
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            batch_id = cur.fetchone()[0]["entity_id"]
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    maker_id,
                    json.dumps(
                        {
                            "kind": "submit_batch",
                            "entity_id": batch_id,
                            "expected_revision": 1,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (
                    demo_ws,
                    checker_id,
                    json.dumps(
                        {
                            "kind": "review_batch",
                            "entity_id": batch_id,
                            "expected_revision": 2,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {"action": "approve", "reason": "approve v2"},
                        }
                    ),
                    uuid.uuid4(),
                ),
            )
            appr = cur.fetchone()[0]
            pol_v2_id = appr["policy_version"]["id"]
            job_id = uuid.UUID(appr["job_id"])
        conn.commit()

    # 3. Race: delayed worker claims job_1 with old prices P1; right before its desk_publish_run executes,
    #    a corrected same-date EOD publish (AAA=15.0) commits under the SAME policy pol_v2!
    corrected_eod_holder: dict[str, Any] = {}

    class _PgRacingRepo:
        def __init__(self, inner: _PgServiceRepo) -> None:
            self._inner = inner
            self._injected = False

        def page(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return self._inner.page(*args, **kwargs)

        def rpc(self, name: str, params: dict[str, Any]) -> Any:
            if name == "desk_publish_run" and not self._injected:
                self._injected = True
                corrected_eod_holder["result"] = build_desk_state(
                    as_of,
                    workspace_id=demo_ws,
                    repo=self._inner,
                    existing_book=frozen_book,
                    inputs=corrected_inputs,
                )
            return self._inner.rpc(name, params)

    with pytest.raises(DeskRepositoryError) as exc_info:
        process_queued_job(job_id, repo=_PgRacingRepo(pg_repo), inputs=old_inputs)
    assert exc_info.value.code == "55000"

    corrected_pub = corrected_eod_holder["result"]["published"]
    corrected_snap_id = corrected_pub["call_snapshot_id"]
    corrected_run_id = corrected_pub["run_id"]

    # 4. CALL endpoint MUST serve the corrected EOD snapshot (approved_collateral=450M), never the stale P1 snapshot!
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_read_calls(%s, %s, NULL, 50)", (demo_ws, as_of))
            calls_after_race = cur.fetchone()[0]
            assert calls_after_race["status"] == "ready"
            assert calls_after_race["policy_id"] == pol_v2_id
            assert calls_after_race["snapshot_id"] == corrected_snap_id
            assert calls_after_race["items"][0]["approved_collateral_now_vnd"] == 450_000_000
            corrected_shortfall = calls_after_race["items"][0]["shortfall_vnd"]
            assert corrected_shortfall > 250_000_000

            cur.execute("SELECT source_run_id FROM public.workspaces WHERE id = %s", (demo_ws,))
            assert str(cur.fetchone()[0]) == corrected_run_id

            cur.execute(
                "SELECT count(*) FROM public.call_snapshots WHERE workspace_id = %s AND policy_id = %s",
                (demo_ws, pol_v2_id),
            )
            assert cur.fetchone()[0] == 1

            cur.execute("SELECT status, attempts FROM public.desk_jobs WHERE workspace_id = %s AND id = %s", (demo_ws, job_id))
            assert cur.fetchone() == ("queued", 1)
        conn.commit()

    # 5. Fresh retry with corrected data succeeds cleanly and keeps CALL showing the corrected collateral/shortfall.
    retry_res = process_queued_job(job_id, repo=pg_repo, inputs=corrected_inputs)
    assert retry_res["claimed"] is True
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_read_calls(%s, %s, NULL, 50)", (demo_ws, as_of))
            calls_after_retry = cur.fetchone()[0]
            assert calls_after_retry["items"][0]["approved_collateral_now_vnd"] == 450_000_000
            assert calls_after_retry["items"][0]["shortfall_vnd"] == corrected_shortfall
            cur.execute("SELECT status FROM public.desk_jobs WHERE workspace_id = %s AND id = %s", (demo_ws, job_id))
            assert cur.fetchone() == ("succeeded",)
        conn.commit()


def test_v3_recompute_after_v2_recompute_and_same_day_eod_unchanged_inputs() -> None:
    """Finding 1: v2 recompute -> same-day EOD -> v3 approval with unchanged market inputs must not reuse v2's run."""
    from scripts.build_desk_state import build_desk_state, process_queued_job

    as_of = date(2026, 12, 11)
    ws_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    repo = _InMemoryLifecycleRepo()
    repo.add_workspace(ws_id, "demo")
    inputs = _make_minimal_market_inputs(as_of)

    # 1. Initial EOD publish (Policy v1).
    v1_pub = build_desk_state(as_of, workspace_id=ws_id, repo=repo, inputs=inputs)
    pol_v1_id = v1_pub["published"]["policy_id"]

    # 2. Approve Policy v2 and execute its recomputation job -> run_recompute_v2.
    pol_v2_id = uuid.uuid4()
    batch_v2_id = uuid.uuid4()
    job_v2_id = uuid.uuid4()
    repo.policies[str(pol_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_v2_id),
        "version": 2,
        "parent_id": pol_v1_id,
        "batch_id": str(batch_v2_id),
        "as_of": as_of.isoformat(),
        "approved_by": str(checker_id),
        "approved_at": "2026-12-11T10:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(pol_v2_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "30.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v2_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v2_id)
    repo.jobs[str(job_v2_id)] = {
        "workspace_id": str(ws_id),
        "id": str(job_v2_id),
        "kind": "recompute_calls",
        "input_hash": "job-v2-recompute",
        "status": "queued",
        "attempts": 0,
        "payload": {"policy_id": str(pol_v2_id), "as_of": as_of.isoformat()},
        "last_error": None,
        "created_at": "2026-12-11T10:00:01Z",
    }
    v2_res = process_queued_job(job_v2_id, repo=repo, inputs=inputs)
    assert v2_res["claimed"] is True
    assert repo.jobs[str(job_v2_id)]["status"] == "succeeded"
    run_v2_recompute = v2_res["result"]["published"]["run_id"]

    # 3. Same-day EOD publish under v2 (unchanged market inputs) advances source_run_id.
    eod_v2 = build_desk_state(as_of, workspace_id=ws_id, repo=repo, inputs=inputs)
    run_v2_eod = eod_v2["published"]["run_id"]
    assert run_v2_eod != run_v2_recompute
    assert repo.workspaces[str(ws_id)]["source_run_id"] == run_v2_eod

    # 4. Approve Policy v3 and run its recomputation job with the exact same market inputs.
    pol_v3_id = uuid.uuid4()
    batch_v3_id = uuid.uuid4()
    job_v3_id = uuid.uuid4()
    repo.policies[str(pol_v3_id)] = {
        "workspace_id": str(ws_id),
        "id": str(pol_v3_id),
        "version": 3,
        "parent_id": str(pol_v2_id),
        "batch_id": str(batch_v3_id),
        "as_of": as_of.isoformat(),
        "approved_by": str(checker_id),
        "approved_at": "2026-12-11T12:00:00Z",
        "source_kind": "approved_batch",
    }
    repo.policy_items[str(pol_v3_id)] = [
        {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "0.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "20.00"},
        {"workspace_id": str(ws_id), "policy_id": str(pol_v3_id), "exchange": "HOSE", "ticker": "BBB", "ratio_pct": "40.00"},
    ]
    repo.workspaces[str(ws_id)]["current_policy_id"] = str(pol_v3_id)
    repo.jobs[str(job_v3_id)] = {
        "workspace_id": str(ws_id),
        "id": str(job_v3_id),
        "kind": "recompute_calls",
        "input_hash": "job-v3-recompute",
        "status": "queued",
        "attempts": 0,
        "payload": {"policy_id": str(pol_v3_id), "as_of": as_of.isoformat()},
        "last_error": None,
        "created_at": "2026-12-11T12:00:01Z",
    }

    v3_res = process_queued_job(job_v3_id, repo=repo, inputs=inputs)
    assert v3_res["claimed"] is True
    assert repo.jobs[str(job_v3_id)]["status"] == "succeeded"
    run_v3_recompute = v3_res["result"]["published"]["run_id"]
    snap_v3_id = v3_res["result"]["published"]["call_snapshot_id"]
    assert run_v3_recompute != run_v2_recompute
    assert run_v3_recompute != run_v2_eod
    assert repo.workspaces[str(ws_id)]["source_run_id"] == run_v3_recompute
    assert repo.call_snapshots[snap_v3_id]["policy_id"] == str(pol_v3_id)
    v3_artifacts = [
        a for a in repo.export_artifacts.values()
        if a["policy_id"] == str(pol_v3_id) and a["call_snapshot_id"] == snap_v3_id
    ]
    assert {a["package_kind"] for a in v3_artifacts} == {"call_only", "approved_batch"}


@pytest.mark.parametrize(
    "argv",
    [
        ["--dry-run", "--job-id", "11111111-1111-4111-8111-111111111111"],
        ["--dry-run", "--claim-next-job"],
        ["--dry-run", "--claim-next-job", "--max-jobs", "2"],
    ],
)
def test_cli_dry_run_rejects_mutating_job_flags_before_repo_access(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding 2: --dry-run combined with --job-id or --claim-next-job must fail before touching repo/worker."""
    import risk.desk.repository as desk_repo_mod
    import scripts.build_desk_state as build_mod

    called: list[str] = []

    def _forbid_worker(*_args: Any, **_kwargs: Any) -> Any:
        called.append("process_queued_job")
        raise AssertionError("process_queued_job must not be called with --dry-run")

    def _forbid_repo(*_args: Any, **_kwargs: Any) -> Any:
        called.append("DeskRepository")
        raise AssertionError("DeskRepository must not be constructed with --dry-run + job flags")

    monkeypatch.setattr(build_mod, "process_queued_job", _forbid_worker)
    monkeypatch.setattr(desk_repo_mod, "DeskRepository", _forbid_repo)

    with pytest.raises(SystemExit) as exc_info:
        build_mod.main(argv)
    assert exc_info.value.code == 2
    assert called == []
    err = capsys.readouterr().err
    assert "--dry-run" in err


def test_pg_v3_recompute_after_v2_recompute_and_same_day_eod_unchanged_inputs(desk_pg_db: str) -> None:
    """Finding 1 PG regression: v2 recompute -> same-day EOD -> v3 approval with unchanged market inputs."""
    import psycopg
    from risk.desk.contracts import LoanBook, LoanBookSourceKind, today_vn
    from scripts.build_desk_state import build_desk_state, process_queued_job

    demo_ws = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    pg_repo = _PgServiceRepo(desk_pg_db)

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                (demo_ws, maker_id, demo_ws, checker_id),
            )
        conn.commit()

    as_of = max(date(2026, 12, 11), today_vn())
    while as_of.weekday() >= 5:
        as_of += timedelta(days=1)

    inputs = _make_minimal_market_inputs(as_of)
    frozen_book = LoanBook(
        workspace_id=demo_ws,
        id=uuid.uuid4(),
        as_of=as_of,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=42,
        accounts=[
            {
                "account_id": "ACC-PG-V3-1",
                "base_as_of": as_of.isoformat(),
                "loan_vnd": 600_000_000,
                "cash_vnd": 0,
                "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 100_000}],
            }
        ],
        content_hash="e" * 64,
    )

    def _approve_aaa_ratio(base_policy_id: str, run_id: str, ratio_str: str, reason: str) -> tuple[str, str, uuid.UUID]:
        with psycopg.connect(desk_pg_db, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT id, revision FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA' AND status = 'proposed'",
                    (demo_ws,),
                )
                prop_id, prop_rev = cur.fetchone()
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "decide_proposal",
                                "entity_id": str(prop_id),
                                "expected_revision": int(prop_rev),
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "override", "ratio_pct": ratio_str, "reason": reason},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                dec_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "create_batch",
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {
                                    "decision_ids": [dec_id],
                                    "base_policy_id": base_policy_id,
                                    "run_id": run_id,
                                },
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                batch_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "submit_batch",
                                "entity_id": batch_id,
                                "expected_revision": 1,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        demo_ws,
                        checker_id,
                        json.dumps(
                            {
                                "kind": "review_batch",
                                "entity_id": batch_id,
                                "expected_revision": 2,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "approve", "reason": f"approve {reason}"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                appr = cur.fetchone()[0]
                new_pol_id = appr["policy_version"]["id"]
                new_job_id = uuid.UUID(appr["job_id"])
            conn.commit()
        return new_pol_id, batch_id, new_job_id

    # 1. Initial EOD publish (Policy v1: AAA=40%).
    v1_pub = build_desk_state(as_of, workspace_id=demo_ws, repo=pg_repo, existing_book=frozen_book, inputs=inputs)
    pol_v1_id = v1_pub["published"]["policy_id"]
    run_v1_id = v1_pub["published"]["run_id"]

    # 2. Approve Policy v2 (AAA=30%) and run v2 recomputation job.
    pol_v2_id, _batch_v2_id, job_v2_id = _approve_aaa_ratio(pol_v1_id, run_v1_id, "30.00", "v2 cut")
    v2_res = process_queued_job(job_v2_id, repo=pg_repo, inputs=inputs)
    assert v2_res["claimed"] is True
    run_v2_recompute = v2_res["result"]["published"]["run_id"]

    # 3. Same-day EOD publish under Policy v2 (unchanged market inputs) generates fresh proposals and advances source_run_id.
    eod_v2 = build_desk_state(as_of, workspace_id=demo_ws, repo=pg_repo, existing_book=frozen_book, inputs=inputs)
    run_v2_eod = eod_v2["published"]["run_id"]
    assert run_v2_eod != run_v2_recompute

    # 4. Approve Policy v3 (AAA=20%) and run v3 recomputation job with unchanged market inputs.
    pol_v3_id, batch_v3_id, job_v3_id = _approve_aaa_ratio(pol_v2_id, run_v2_eod, "20.00", "v3 cut")
    v3_res = process_queued_job(job_v3_id, repo=pg_repo, inputs=inputs)
    assert v3_res["claimed"] is True
    run_v3_recompute = v3_res["result"]["published"]["run_id"]
    snap_v3_id = v3_res["result"]["published"]["call_snapshot_id"]
    assert run_v3_recompute != run_v2_recompute
    assert run_v3_recompute != run_v2_eod

    # 5. Verify PostgreSQL state: job_v3 succeeded, v3 calls ready with AAA=20% collateral (400M), and v3 exports register cleanly.
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT status, attempts FROM public.desk_jobs WHERE workspace_id = %s AND id = %s", (demo_ws, job_v3_id))
            assert cur.fetchone() == ("succeeded", 1)

            cur.execute("SELECT source_run_id FROM public.workspaces WHERE id = %s", (demo_ws,))
            assert str(cur.fetchone()[0]) == run_v3_recompute

            cur.execute("SELECT public.desk_read_calls(%s, %s, NULL, 50)", (demo_ws, as_of))
            calls_v3 = cur.fetchone()[0]
            assert calls_v3["status"] == "ready"
            assert calls_v3["policy_id"] == pol_v3_id
            assert calls_v3["snapshot_id"] == snap_v3_id
            # AAA=20.0 * 1000 * 100,000 * 20% = 400,000,000 VND
            assert calls_v3["items"][0]["approved_collateral_now_vnd"] == 400_000_000

            cur.execute(
                "SELECT public.desk_register_export(%s, %s, %s, %s, %s)",
                (demo_ws, checker_id, uuid.UUID(batch_v3_id), uuid.UUID(snap_v3_id), uuid.uuid4()),
            )
            batch_exp = cur.fetchone()[0]
            assert batch_exp["policy_id"] == pol_v3_id
            assert batch_exp["package_kind"] == "approved_batch"
        conn.commit()
