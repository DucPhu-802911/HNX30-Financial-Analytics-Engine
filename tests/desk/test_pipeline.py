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


class _InMemoryLifecycleRepo:
    """In-memory stand-in implementing Task 6 publish/claim/complete/rate-limit RPCs."""

    supports_rate_limits = True

    def __init__(self) -> None:
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.runs: dict[tuple[str, str, str], dict[str, Any]] = {}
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
            ws = self.workspaces[ws_id]
            if ws["current_policy_id"] != expected_pol:
                raise DeskRepositoryError("[DESK_CONFLICT] Policy changed concurrently", status_code=400, code="55000")

            payload = params["p_payload"]
            run_in = payload["run"]
            run_key = (ws_id, run_in["as_of"], run_in["input_hash"])
            run_created = run_key not in self.runs
            if run_created:
                run_id = run_in.get("id") or str(uuid.uuid4())
                self.runs[run_key] = {"workspace_id": ws_id, "id": run_id, **run_in}
                ws["source_run_id"] = run_id
            else:
                run_id = self.runs[run_key]["id"]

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
            if payload.get("call_snapshot"):
                cs = payload["call_snapshot"]
                snap_id = cs.get("id") or str(uuid.uuid4())
                self.call_snapshots.setdefault(snap_id, {"workspace_id": ws_id, "id": snap_id, "policy_id": pol_id, **cs})

            art_ids = []
            for art in payload.get("export_artifacts") or []:
                aid = art.get("id") or str(uuid.uuid4())
                self.export_artifacts.setdefault(aid, {"workspace_id": ws_id, "id": aid, **art})
                art_ids.append(aid)

            return {
                "workspace_id": ws_id,
                "run_id": run_id,
                "run_created": run_created,
                "policy_id": pol_id,
                "book_id": book_id,
                "call_snapshot_id": snap_id,
                "artifact_ids": art_ids,
                "proposal_refresh": {"created": created_props},
                "replayed": not run_created,
            }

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
                "status_code": 201,
                "manifest": match["manifest"],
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
    payload = repo.rpc_calls[-1][1]["p_payload"]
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
    first_props = {p["ticker"]: p for p in repo.rpc_calls[-1][1]["p_payload"]["proposals"]}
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
    second_props = {p["ticker"]: p for p in repo.rpc_calls[-1][1]["p_payload"]["proposals"]}
    second_rf = next(r for r in second_props["AAA"]["reasons"] if r.get("code") == "risk_factors")

    assert second_rf["metrics"]["adtv_20d_bn_vnd"] != first_rf["metrics"]["adtv_20d_bn_vnd"]
    assert second_rf["metrics"]["days_to_liquidate"] != first_rf["metrics"]["days_to_liquidate"]
    assert second["hashes"]["input_hash"] != first["hashes"]["input_hash"]
    assert second["published"]["run_created"] is True
    assert second["published"]["run_id"] != first["published"]["run_id"]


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
    publish_payload = repo.rpc_calls[-1][1]["p_payload"]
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
    eod_payload = repo.rpc_calls[-1][1]["p_payload"]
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
    job_payload = repo.rpc_calls[-1][1]["p_payload"]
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
            payload["bootstrap_policy"] = {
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
                    "SELECT public.desk_publish_run(%s, %s::jsonb, NULL)",
                    (sys_ws, json.dumps(_publish_payload("2026-12-11", "hash-dec11", include_bootstrap=True))),
                )
                sys_res1 = cur.fetchone()[0]
                assert sys_res1["run_created"] is True
                sys_pol_id = sys_res1["policy_id"]

                cur.execute(
                    "SELECT public.desk_publish_run(%s, %s::jsonb, %s)",
                    (sys_ws, json.dumps(_publish_payload("2026-12-11", "hash-dec11", include_bootstrap=False, policy_id=sys_pol_id)), sys_pol_id),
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
                        "SELECT public.desk_publish_run(%s, %s::jsonb, %s)",
                        (sys_ws, json.dumps(bad_payload), sys_pol_id),
                    )
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.desk_runs WHERE workspace_id = %s", (sys_ws,))
            assert cur.fetchone()[0] == 1

        # 3. Seed demo workspace, approve v2 batch -> queues 1 recompute_calls job, CALL returns recomputing (never v1).
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_publish_run(%s, %s::jsonb, NULL)",
                    (demo_ws, json.dumps(_publish_payload("2026-12-11", "hash-dec11", include_bootstrap=True))),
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
                            "SELECT public.desk_publish_run(%s, %s::jsonb, %s)",
                            (
                                demo_ws,
                                json.dumps(_publish_payload("2026-12-11", "hash-stale", include_bootstrap=False, policy_id=demo_pol_v1)),
                                demo_pol_v1,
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
                    "SELECT public.desk_publish_run(%s, %s::jsonb, %s)",
                    (demo_ws, json.dumps(v2_publish), demo_pol_v2),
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
                            "SELECT public.desk_publish_run(%s::uuid, %s::jsonb, %s::uuid)",
                            (_s(params["p_workspace_id"]), json.dumps(params["p_payload"]), _s(params.get("p_expected_policy_id"))),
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
