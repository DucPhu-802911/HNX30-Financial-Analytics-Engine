"""Task 4 tests: FastAPI /api/desk/* routes, auth enforcement, workspace isolation, and CALL 202 gate."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Mapping
import uuid
import requests

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import api.desk_routes as desk_routes
import api.main as api_main
from risk.desk.contracts import DeskActor
from risk.desk.repository import DeskRepositoryError, decode_cursor, encode_cursor


def test_validation_responses_are_never_cacheable(desk_api_env):
    client, repo = desk_api_env
    response = client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/proposals?limit=201")
    assert response.status_code == 422
    assert response.headers.get("cache-control") == "no-store"


def test_read_transport_failure_is_sanitized_503(desk_api_env, monkeypatch):
    client, repo = desk_api_env

    def fail(*args, **kwargs):
        raise requests.Timeout("private-test-value")

    monkeypatch.setattr(repo, "page", fail)
    response = client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/proposals")
    assert response.status_code == 503
    assert response.headers.get("cache-control") == "no-store"
    assert "private-test-value" not in response.text


def test_calls_are_sliced_in_postgres_not_downloaded_in_full(desk_api_env, monkeypatch):
    client, repo = desk_api_env
    calls = []

    def rpc(name, params):
        calls.append((name, params))
        return {"status": "ready", "workspace_id": str(repo.demo_ws_id), "items": [],
                "next_cursor": None, "limit": params["p_limit"]}

    monkeypatch.setattr(repo, "rpc", rpc)
    response = client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/calls?limit=1")
    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0][0] == "desk_read_calls"
    assert calls[0][1]["p_limit"] == 1


def test_policy_snapshot_never_silently_truncates(desk_api_env, monkeypatch):
    client, repo = desk_api_env
    original = repo.page

    def page(table, *args, **kwargs):
        result = original(table, *args, **kwargs)
        if table == "policy_items":
            result["next_cursor"] = "more-items"
        return result

    monkeypatch.setattr(repo, "page", page)
    monkeypatch.setattr(desk_routes, "_MAX_POLICY_ITEM_PAGES", 1)
    response = client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/policies/{repo.pol_v1_id}")
    assert response.status_code == 503


# ---------------------------------------------------------------------------
# In-memory transactional repository mirroring PostgreSQL desk_transition
# ---------------------------------------------------------------------------
class _InMemoryDeskRepo:
    """Deterministic in-memory stand-in for DeskRepository for pure-Python FastAPI tests."""

    def __init__(self) -> None:
        now = datetime(2026, 12, 11, 1, 0, 0, tzinfo=timezone.utc).isoformat()
        self.demo_ws_id = uuid.uuid4()
        self.retired_ws_id = uuid.uuid4()
        self.system_ws_id = uuid.uuid4()
        self.maker_id = uuid.uuid4()
        self.checker_id = uuid.uuid4()
        self.pol_v1_id = uuid.uuid4()
        self.run_id = uuid.uuid4()
        self.book_id = uuid.uuid4()
        self.snap_v1_id = uuid.uuid4()
        self.hbs_prop_id = uuid.uuid4()
        self.aaa_prop_id = uuid.uuid4()

        self.workspaces: dict[str, dict[str, Any]] = {
            str(self.demo_ws_id): {
                "id": str(self.demo_ws_id),
                "kind": "demo",
                "created_at": now,
                "retired_at": None,
                "generation": 2,
                "current_policy_id": str(self.pol_v1_id),
                "source_run_id": str(self.run_id),
            },
            str(self.retired_ws_id): {
                "id": str(self.retired_ws_id),
                "kind": "demo",
                "created_at": now,
                "retired_at": now,
                "generation": 1,
                "current_policy_id": None,
                "source_run_id": None,
            },
            str(self.system_ws_id): {
                "id": str(self.system_ws_id),
                "kind": "system",
                "created_at": now,
                "retired_at": None,
                "generation": 1,
                "current_policy_id": None,
                "source_run_id": None,
            },
        }
        self.members: list[dict[str, Any]] = [
            {"workspace_id": str(self.demo_ws_id), "user_id": str(self.maker_id), "role": "maker", "created_at": now},
            {"workspace_id": str(self.demo_ws_id), "user_id": str(self.checker_id), "role": "checker", "created_at": now},
            {"workspace_id": str(self.retired_ws_id), "user_id": str(self.maker_id), "role": "maker", "created_at": now},
        ]
        self.desk_runs: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.run_id),
                "as_of": "2026-12-11",
                "input_hash": "hash-dec11",
                "evidence": {"official_ineligible": ["HBS"]},
                "data_mode": "full_market_live",
                "model_version": "0.1.0",
                "config_hash": "cfg-1",
                "created_at": now,
            }
        ]
        self.policy_versions: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.pol_v1_id),
                "version": 1,
                "parent_id": None,
                "batch_id": None,
                "as_of": "2026-12-11",
                "approved_by": None,
                "approved_at": now,
                "source_kind": "bootstrap",
            }
        ]
        self.policy_items: list[dict[str, Any]] = [
            {"workspace_id": str(self.demo_ws_id), "policy_id": str(self.pol_v1_id), "exchange": "HNX", "ticker": "HBS", "ratio_pct": "40.00"},
            {"workspace_id": str(self.demo_ws_id), "policy_id": str(self.pol_v1_id), "exchange": "HOSE", "ticker": "AAA", "ratio_pct": "40.00"},
        ]
        self.proposals: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.hbs_prop_id),
                "ticker": "HBS",
                "exchange": "HNX",
                "as_of": "2026-12-11",
                "revision": 1,
                "supersedes_id": None,
                "base_policy_id": str(self.pol_v1_id),
                "run_id": str(self.run_id),
                "action": "remove",
                "current_ratio_pct": "40.00",
                "proposed_ratio_pct": "0.00",
                "p_ineligible_next": None,
                "reasons": [{"code": "regulatory", "category": "regulatory", "source_url": "https://hnx.vn/hbs"}],
                "status": "proposed",
                "created_at": now,
                "updated_at": now,
                "superseded_at": None,
            },
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.aaa_prop_id),
                "ticker": "AAA",
                "exchange": "HOSE",
                "as_of": "2026-12-11",
                "revision": 1,
                "supersedes_id": None,
                "base_policy_id": str(self.pol_v1_id),
                "run_id": str(self.run_id),
                "action": "cut_ratio",
                "current_ratio_pct": "40.00",
                "proposed_ratio_pct": "20.00",
                "p_ineligible_next": "0.65000000",
                "reasons": [{"code": "model_cut_cap"}],
                "status": "proposed",
                "created_at": now,
                "updated_at": now,
                "superseded_at": None,
            },
        ]
        self.decisions: list[dict[str, Any]] = []
        self.batches: list[dict[str, Any]] = []
        self.batch_items: list[dict[str, Any]] = []
        self.call_snapshots: list[dict[str, Any]] = [
            {
                "workspace_id": str(self.demo_ws_id),
                "id": str(self.snap_v1_id),
                "as_of": "2026-12-11",
                "policy_id": str(self.pol_v1_id),
                "book_id": str(self.book_id),
                "run_id": str(self.run_id),
                "data_mode": "full_market_live",
                "rows": [
                    {
                        "account_id": "ACC-0001",
                        "loan_vnd": 340_000_000,
                        "market_collateral_now_vnd": 1_000_000_000,
                        "approved_collateral_now_vnd": 500_000_000,
                        "approved_collateral_stress_vnd": 450_000_000,
                        "ltv_now": 0.68,
                        "ltv_stress": 0.75555556,
                        "market_ltv_now": 0.34,
                        "market_ltv_stress": 0.37777778,
                        "status_now": "OK",
                        "status_stress": "MARGIN_CALL",
                        "shortfall_vnd": 25_000_000,
                        "newly_crossing": True,
                        "zero_capacity": False,
                        "data_quality": "OK",
                        "missing_tickers": [],
                    }
                ],
                "content_hash": "snap-v1-hash",
                "created_at": now,
            }
        ]
        self.desk_jobs: list[dict[str, Any]] = []
        self.audit_log: list[dict[str, Any]] = []
        self._idem: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}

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
        else:
            table_map = {
                "workspace_members": self.members,
                "desk_runs": self.desk_runs,
                "policy_versions": self.policy_versions,
                "policy_items": self.policy_items,
                "proposals": self.proposals,
                "decisions": self.decisions,
                "batches": self.batches,
                "batch_items": self.batch_items,
                "call_snapshots": self.call_snapshots,
                "desk_jobs": self.desk_jobs,
                "audit_log": self.audit_log,
            }
            rows = [dict(r) for r in table_map[table] if r["workspace_id"] == ws_str]

        if filters:
            for k, v in filters.items():
                if isinstance(v, (list, tuple, set, frozenset)):
                    targets = {str(item) for item in v}
                    rows = [r for r in rows if str(r.get(k)) in targets]
                else:
                    target = None if v is None else str(v)
                    rows = [r for r in rows if (r.get(k) is None if target is None else str(r.get(k)) == target)]

        start = int(decode_cursor(cursor)["offset"]) if cursor else 0
        slice_rows = rows[start : start + limit]
        next_cursor = encode_cursor({"offset": start + limit}) if start + limit < len(rows) else None
        return {"items": slice_rows, "next_cursor": next_cursor, "limit": limit, "workspace_id": ws_str}

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        if name == "desk_read_calls":
            ws = self.workspaces[str(params["p_workspace_id"])]
            policy = next(p for p in self.policy_versions if p["id"] == ws["current_policy_id"])
            snap = next((s for s in self.call_snapshots if s["policy_id"] == policy["id"]
                         and (params["p_as_of"] is None or s["as_of"] == str(params["p_as_of"]))), None)
            return {"workspace_id": ws["id"], "policy_id": policy["id"], "policy_version": policy["version"],
                    "status": "ready" if snap else "recomputing", "limit": params["p_limit"],
                    "items": snap["rows"][:params["p_limit"]] if snap else [], "next_cursor": None}
        assert name == "desk_transition"
        ws_id = str(params["p_workspace_id"])
        actor_id = str(params["p_actor_id"])
        cmd = params["p_command"]
        req_id = str(params["p_request_id"])

        ws = self.workspaces.get(ws_id)
        if ws is None:
            raise DeskRepositoryError("[DESK_NOT_FOUND] workspace not found", status_code=400, code="P0002")
        if ws["kind"] == "system":
            raise DeskRepositoryError("[DESK_FORBIDDEN] system workspace", status_code=400, code="42501")
        if ws["retired_at"] is not None:
            active = self.get_active_demo_workspace()
            hint = f"active_workspace_id={active['id']}" if active else None
            raise DeskRepositoryError("[DESK_CONFLICT] workspace retired", status_code=400, code="55000", hint=hint)

        member = next((m for m in self.members if m["workspace_id"] == ws_id and m["user_id"] == actor_id), None)
        if member is None:
            raise DeskRepositoryError("[DESK_FORBIDDEN] not a member", status_code=400, code="42501")
        role = member["role"]
        kind = cmd["kind"]
        if kind in {"decide_proposal", "create_batch", "submit_batch"} and role != "maker":
            raise DeskRepositoryError("[DESK_FORBIDDEN] maker role required", status_code=400, code="42501")
        if kind == "review_batch" and role != "checker":
            raise DeskRepositoryError("[DESK_FORBIDDEN] checker role required", status_code=400, code="42501")

        idem_key = str(cmd["idempotency_key"])
        fp_src = json.dumps(
            {
                "kind": kind,
                "actor_id": actor_id,
                "entity_id": cmd.get("entity_id"),
                "expected_revision": cmd.get("expected_revision"),
                "payload": cmd.get("payload", {}),
            },
            sort_keys=True,
        )
        fp = hashlib.sha256(fp_src.encode()).hexdigest()
        if (ws_id, idem_key) in self._idem:
            prev_fp, prev_resp = self._idem[(ws_id, idem_key)]
            if prev_fp != fp:
                raise DeskRepositoryError("[DESK_CONFLICT] idempotency mismatch", status_code=400, code="55000")
            return {**prev_resp, "replayed": True, "status_code": 200}

        now = datetime(2026, 12, 11, 2, 0, 0, tzinfo=timezone.utc).isoformat()
        payload = cmd.get("payload") or {}

        if kind == "decide_proposal":
            prop = next((p for p in self.proposals if p["workspace_id"] == ws_id and p["id"] == cmd["entity_id"]), None)
            if prop is None:
                raise DeskRepositoryError("[DESK_NOT_FOUND] proposal not found", status_code=400, code="P0002")
            if prop["status"] not in ("proposed", "decided") or prop["revision"] != cmd["expected_revision"]:
                raise DeskRepositoryError("[DESK_CONFLICT] stale proposal", status_code=400, code="55000")
            action = payload["action"]
            ratio = Decimal(str(payload["ratio_pct"])) if action == "override" else Decimal(str(prop["proposed_ratio_pct"]))
            reason = payload.get("reason")
            if action == "override" and (not reason or not str(reason).strip()):
                raise DeskRepositoryError("[DESK_VALIDATION] override reason required", status_code=400, code="22023")
            is_reg = any(r.get("code") == "regulatory" for r in prop["reasons"])
            if is_reg and ratio > 0:
                raise DeskRepositoryError("[DESK_VALIDATION] regulatory lock", status_code=400, code="22023")
            dec = {
                "workspace_id": ws_id,
                "id": str(uuid.uuid4()),
                "proposal_id": prop["id"],
                "proposal_revision": prop["revision"],
                "maker_id": actor_id,
                "action": action,
                "ratio_pct": f"{ratio:.2f}",
                "reason": reason,
                "created_at": now,
            }
            self.decisions.append(dec)
            prop["status"] = "decided"
            ev_id = str(uuid.uuid4())
            self.audit_log.append(
                {
                    "workspace_id": ws_id,
                    "event_id": ev_id,
                    "entity_type": "decision",
                    "entity_id": dec["id"],
                    "action": f"decision_{action}",
                    "actor_id": actor_id,
                    "actor_role": "maker",
                    "before_state": {"status": "proposed"},
                    "after_state": {"ratio_pct": dec["ratio_pct"]},
                    "reason": reason,
                    "request_id": req_id,
                    "created_at": now,
                }
            )
            res = {
                "workspace_id": ws_id,
                "kind": kind,
                "status_code": 201,
                "replayed": False,
                "entity_type": "decision",
                "entity_id": dec["id"],
                "entity": dec,
                "audit_event_ids": [ev_id],
                "request_id": req_id,
            }
            self._idem[(ws_id, idem_key)] = (fp, res)
            return res

        if kind == "create_batch":
            batch = {
                "workspace_id": ws_id,
                "id": str(uuid.uuid4()),
                "maker_id": actor_id,
                "base_policy_id": str(payload["base_policy_id"]),
                "run_id": str(payload["run_id"]),
                "revision": 1,
                "status": "draft",
                "checker_id": None,
                "checker_reason": None,
                "created_at": now,
                "updated_at": now,
                "submitted_at": None,
                "reviewed_at": None,
                "exported_at": None,
            }
            self.batches.append(batch)
            for did in payload["decision_ids"]:
                dec = next(d for d in self.decisions if d["id"] == str(did))
                self.batch_items.append(
                    {"workspace_id": ws_id, "batch_id": batch["id"], "proposal_id": dec["proposal_id"], "decision_id": dec["id"]}
                )
            ev_id = str(uuid.uuid4())
            self.audit_log.append(
                {
                    "workspace_id": ws_id,
                    "event_id": ev_id,
                    "entity_type": "batch",
                    "entity_id": batch["id"],
                    "action": "batch_created",
                    "actor_id": actor_id,
                    "actor_role": "maker",
                    "before_state": None,
                    "after_state": {"status": "draft"},
                    "reason": None,
                    "request_id": req_id,
                    "created_at": now,
                }
            )
            res = {
                "workspace_id": ws_id,
                "kind": kind,
                "status_code": 201,
                "replayed": False,
                "entity_type": "batch",
                "entity_id": batch["id"],
                "entity": batch,
                "audit_event_ids": [ev_id],
                "request_id": req_id,
            }
            self._idem[(ws_id, idem_key)] = (fp, res)
            return res

        if kind == "submit_batch":
            batch = next((b for b in self.batches if b["id"] == cmd["entity_id"]), None)
            if batch is None:
                raise DeskRepositoryError("[DESK_NOT_FOUND] batch not found", status_code=400, code="P0002")
            if batch["status"] != "draft" or batch["revision"] != cmd["expected_revision"]:
                raise DeskRepositoryError("[DESK_CONFLICT] stale batch", status_code=400, code="55000")
            batch["status"] = "submitted"
            batch["revision"] += 1
            batch["submitted_at"] = now
            for bi in self.batch_items:
                if bi["batch_id"] == batch["id"]:
                    prop = next(p for p in self.proposals if p["id"] == bi["proposal_id"])
                    prop["status"] = "submitted"
            ev_id = str(uuid.uuid4())
            self.audit_log.append(
                {
                    "workspace_id": ws_id,
                    "event_id": ev_id,
                    "entity_type": "batch",
                    "entity_id": batch["id"],
                    "action": "batch_submitted",
                    "actor_id": actor_id,
                    "actor_role": "maker",
                    "before_state": {"status": "draft"},
                    "after_state": {"status": "submitted"},
                    "reason": None,
                    "request_id": req_id,
                    "created_at": now,
                }
            )
            res = {
                "workspace_id": ws_id,
                "kind": kind,
                "status_code": 200,
                "replayed": False,
                "entity_type": "batch",
                "entity_id": batch["id"],
                "entity": batch,
                "audit_event_ids": [ev_id],
                "request_id": req_id,
            }
            self._idem[(ws_id, idem_key)] = (fp, res)
            return res

        if kind == "review_batch":
            batch = next((b for b in self.batches if b["id"] == cmd["entity_id"]), None)
            if batch is None:
                raise DeskRepositoryError("[DESK_NOT_FOUND] batch not found", status_code=400, code="P0002")
            if batch["maker_id"] == actor_id:
                raise DeskRepositoryError("[DESK_FORBIDDEN] self-check prohibited", status_code=400, code="42501")
            if batch["status"] != "submitted" or batch["revision"] != cmd["expected_revision"]:
                raise DeskRepositoryError("[DESK_CONFLICT] stale batch", status_code=400, code="55000")
            action = payload["action"]
            batch["checker_id"] = actor_id
            batch["checker_reason"] = payload.get("reason")
            batch["revision"] += 1
            batch["reviewed_at"] = now
            new_policy = None
            job_id = None
            if action == "approve":
                batch["status"] = "approved"
                new_pol_id = str(uuid.uuid4())
                new_policy = {
                    "workspace_id": ws_id,
                    "id": new_pol_id,
                    "version": len(self.policy_versions) + 1,
                    "parent_id": batch["base_policy_id"],
                    "batch_id": batch["id"],
                    "as_of": "2026-12-11",
                    "approved_by": actor_id,
                    "approved_at": now,
                    "source_kind": "approved_batch",
                }
                self.policy_versions.insert(0, new_policy)
                ws["current_policy_id"] = new_pol_id
                job_id = str(uuid.uuid4())
                self.desk_jobs.insert(
                    0,
                    {
                        "workspace_id": ws_id,
                        "id": job_id,
                        "kind": "recompute_calls",
                        "input_hash": "recompute-v2",
                        "status": "queued",
                        "attempts": 0,
                        "payload": {"policy_id": new_pol_id},
                        "created_at": now,
                    },
                )
            else:
                batch["status"] = "rejected"
            ev_id = str(uuid.uuid4())
            self.audit_log.append(
                {
                    "workspace_id": ws_id,
                    "event_id": ev_id,
                    "entity_type": "batch",
                    "entity_id": batch["id"],
                    "action": f"batch_{action}d",
                    "actor_id": actor_id,
                    "actor_role": "checker",
                    "before_state": {"status": "submitted"},
                    "after_state": {"status": batch["status"]},
                    "reason": payload.get("reason"),
                    "request_id": req_id,
                    "created_at": now,
                }
            )
            res = {
                "workspace_id": ws_id,
                "kind": kind,
                "status_code": 200,
                "replayed": False,
                "entity_type": "batch",
                "entity_id": batch["id"],
                "entity": batch,
                "policy_version": new_policy,
                "job_id": job_id,
                "audit_event_ids": [ev_id],
                "request_id": req_id,
            }
            self._idem[(ws_id, idem_key)] = (fp, res)
            return res

        raise AssertionError(f"Unexpected kind: {kind}")


@pytest.fixture()
def desk_api_env(monkeypatch: pytest.MonkeyPatch):
    repo = _InMemoryDeskRepo()

    def _fake_resolve(authorization: str | None, workspace_id: uuid.UUID, **_kwargs: Any) -> DeskActor:
        if authorization is None:
            return DeskActor(user_id=None, role="visitor", workspace_id=workspace_id, authenticated=False)
        if authorization == "Bearer expired-token":
            from api.desk_auth import DeskAuthError

            raise DeskAuthError("Token expired")
        if authorization == "Bearer maker-token":
            return DeskActor(user_id=repo.maker_id, email="maker@demo.local", role="maker", workspace_id=workspace_id, authenticated=True)
        if authorization == "Bearer checker-token":
            return DeskActor(user_id=repo.checker_id, email="checker@demo.local", role="checker", workspace_id=workspace_id, authenticated=True)
        if authorization == "Bearer self-checker-token":
            return DeskActor(user_id=repo.maker_id, email="maker@demo.local", role="checker", workspace_id=workspace_id, authenticated=True)
        from api.desk_auth import DeskAuthError

        raise DeskAuthError("Invalid token")

    monkeypatch.setattr(desk_routes, "get_desk_repository", lambda: repo)
    monkeypatch.setattr(desk_routes, "resolve_actor", _fake_resolve)
    return TestClient(api_main.app), repo


def test_api_roles_override_reason_regulatory_lock_and_idempotency(desk_api_env) -> None:
    client, repo = desk_api_env
    ws = repo.demo_ws_id
    aaa = repo.aaa_prop_id
    hbs = repo.hbs_prop_id

    # Session endpoint works for visitor and authenticated roles with Cache-Control: no-store.
    sess_v = client.get("/api/desk/session")
    assert sess_v.status_code == 200
    assert sess_v.headers["cache-control"] == "no-store"
    assert sess_v.json()["role"] == "visitor"
    assert sess_v.json()["workspace_id"] == str(ws)
    assert sess_v.json()["generation"] == 2

    # Expired token returns 401.
    exp = client.get("/api/desk/session", headers={"Authorization": "Bearer expired-token"})
    assert exp.status_code == 401

    # Token passed in query string is rejected (401).
    qs_tok = client.get(f"/api/desk/workspaces/{ws}/proposals?token=maker-token")
    assert qs_tok.status_code == 401

    # Visitor write -> 403.
    vis_write = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 1},
    )
    assert vis_write.status_code == 403

    # Checker doing maker action -> 403.
    chk_write = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Authorization": "Bearer checker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 1},
    )
    assert chk_write.status_code == 403

    # Whitespace override reason -> 422.
    blank = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "override", "ratio_pct": 30, "reason": "  ", "expected_revision": 1},
    )
    assert blank.status_code == 422

    # HBS regulatory override to 20% -> 422.
    reg_override = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{hbs}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "override", "ratio_pct": 20, "reason": "desk exception", "expected_revision": 1},
    )
    assert reg_override.status_code == 422

    # Valid maker override 40% -> 30% with 'liquidity cut' -> 201; exact retry -> 200; diff payload -> 409.
    idem = str(uuid.uuid4())
    dec_body = {"action": "override", "ratio_pct": 30, "reason": "liquidity cut", "expected_revision": 1}
    ok_dec = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": idem},
        json=dec_body,
    )
    assert ok_dec.status_code == 201
    assert ok_dec.headers["cache-control"] == "no-store"
    dec_json = ok_dec.json()
    assert dec_json["reason"] == "liquidity cut"
    assert dec_json["maker_id"] == str(repo.maker_id)

    retry_dec = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": idem},
        json=dec_body,
    )
    assert retry_dec.status_code == 200
    assert retry_dec.json()["id"] == dec_json["id"]

    conflict_dec = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": idem},
        json={"action": "override", "ratio_pct": 20, "reason": "changed", "expected_revision": 1},
    )
    assert conflict_dec.status_code == 409

    # Create batch -> 201, submit -> 200.
    b_resp = client.post(
        f"/api/desk/workspaces/{ws}/batches",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"decision_ids": [dec_json["id"]], "base_policy_id": str(repo.pol_v1_id), "run_id": str(repo.run_id)},
    )
    assert b_resp.status_code == 201
    batch_id = b_resp.json()["id"]

    s_resp = client.post(
        f"/api/desk/workspaces/{ws}/batches/{batch_id}/submit",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"expected_revision": 1},
    )
    assert s_resp.status_code == 200
    assert s_resp.json()["status"] == "submitted"

    # Maker attempting checker review -> 403.
    maker_review = client.post(
        f"/api/desk/workspaces/{ws}/batches/{batch_id}/review",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 2},
    )
    assert maker_review.status_code == 403

    # Self-check -> 403.
    self_review = client.post(
        f"/api/desk/workspaces/{ws}/batches/{batch_id}/review",
        headers={"Authorization": "Bearer self-checker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 2},
    )
    assert self_review.status_code == 403

    # Before approval, CALL returns 200 ready with v1 snapshot.
    calls_v1 = client.get(f"/api/desk/workspaces/{ws}/calls?as_of=2026-12-11")
    assert calls_v1.status_code == 200
    assert calls_v1.json()["status"] == "ready"
    assert calls_v1.json()["policy_id"] == str(repo.pol_v1_id)
    assert calls_v1.json()["items"][0]["shortfall_vnd"] == 25_000_000

    # Checker approves -> 200, policy advances to v2, CALL returns 202 recomputing (never v1 as current!).
    app_resp = client.post(
        f"/api/desk/workspaces/{ws}/batches/{batch_id}/review",
        headers={"Authorization": "Bearer checker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "reason": "approved", "expected_revision": 2},
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "approved"

    calls_recomputing = client.get(f"/api/desk/workspaces/{ws}/calls?as_of=2026-12-11")
    assert calls_recomputing.status_code == 202
    assert calls_recomputing.headers["cache-control"] == "no-store"
    rc_body = calls_recomputing.json()
    assert rc_body["status"] == "recomputing"
    assert rc_body["policy_id"] != str(repo.pol_v1_id)
    assert rc_body["items"] == []

    # Once a v2 call snapshot arrives, CALL immediately transitions back to 200 ready with v2.
    v2_policy_id = app_resp.json()["policy_version"]["id"]
    repo.call_snapshots.insert(
        0,
        {
            **repo.call_snapshots[0],
            "id": str(uuid.uuid4()),
            "policy_id": v2_policy_id,
            "content_hash": "snap-v2-hash",
        },
    )
    calls_v2 = client.get(f"/api/desk/workspaces/{ws}/calls?as_of=2026-12-11")
    assert calls_v2.status_code == 200
    assert calls_v2.json()["status"] == "ready"
    assert calls_v2.json()["policy_id"] == v2_policy_id
    assert calls_v2.json()["policy_version"] == 2


def test_api_workspace_isolation_pagination_and_no_model_imports(desk_api_env) -> None:
    client, repo = desk_api_env
    ws = repo.demo_ws_id

    # System workspace is inaccessible (403).
    sys_read = client.get(f"/api/desk/workspaces/{repo.system_ws_id}/proposals")
    assert sys_read.status_code == 403

    # Arbitrary workspace ID returns 404.
    unk_read = client.get(f"/api/desk/workspaces/{uuid.uuid4()}/proposals")
    assert unk_read.status_code == 404

    # Retired workspace write returns 409 with active_workspace_id.
    ret_write = client.post(
        f"/api/desk/workspaces/{repo.retired_ws_id}/proposals/{repo.aaa_prop_id}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 1},
    )
    assert ret_write.status_code == 409
    assert ret_write.json()["detail"]["active_workspace_id"] == str(repo.demo_ws_id)

    # Read endpoints enforce limit <= 200 and return bounded pages.
    assert client.get(f"/api/desk/workspaces/{ws}/proposals?limit=201").status_code == 422
    assert client.get(f"/api/desk/workspaces/{ws}/proposals?limit=0").status_code == 422
    p_page = client.get(f"/api/desk/workspaces/{ws}/proposals?as_of=2026-12-11&limit=1")
    assert p_page.status_code == 200
    assert len(p_page.json()["items"]) == 1
    assert p_page.json()["next_cursor"] is not None

    pol_list = client.get(f"/api/desk/workspaces/{ws}/policies")
    assert pol_list.status_code == 200
    assert len(pol_list.json()["items"]) == 1

    pol_snap = client.get(f"/api/desk/workspaces/{ws}/policies/{repo.pol_v1_id}")
    assert pol_snap.status_code == 200
    assert pol_snap.json()["version"]["id"] == str(repo.pol_v1_id)
    assert len(pol_snap.json()["items"]) == 2

    batches_page = client.get(f"/api/desk/workspaces/{ws}/batches")
    assert batches_page.status_code == 200
    audit_page = client.get(f"/api/desk/workspaces/{ws}/audit")
    assert audit_page.status_code == 200

    # Desk modules must never import heavy ML/model scoring modules.
    for mod_path in (
        REPO_ROOT / "api" / "desk_auth.py",
        REPO_ROOT / "api" / "desk_routes.py",
        REPO_ROOT / "risk" / "desk" / "workflow.py",
    ):
        src = mod_path.read_text(encoding="utf-8")
        for forbidden in ("sklearn", "lightgbm", "xgboost", "joblib", "risk.marginability.score"):
            assert forbidden not in src, f"{mod_path.name} must not import {forbidden}"


def test_decisions_and_batch_detail_expose_rehydration_and_frozen_members(desk_api_env) -> None:
    client, repo = desk_api_env
    ws = repo.demo_ws_id
    aaa = repo.aaa_prop_id
    hbs = repo.hbs_prop_id

    # Maker overrides AAA and approves HBS.
    dec_aaa = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{aaa}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "override", "ratio_pct": 30, "reason": "liquidity cut", "expected_revision": 1},
    )
    assert dec_aaa.status_code == 201
    dec_aaa_id = dec_aaa.json()["id"]

    dec_hbs = client.post(
        f"/api/desk/workspaces/{ws}/proposals/{hbs}/decisions",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"action": "approve", "expected_revision": 1},
    )
    assert dec_hbs.status_code == 201
    dec_hbs_id = dec_hbs.json()["id"]

    # Persisted decisions can be rehydrated via GET /decisions (workspace-scoped and filterable).
    decs_resp = client.get(f"/api/desk/workspaces/{ws}/decisions")
    assert decs_resp.status_code == 200
    assert decs_resp.headers["cache-control"] == "no-store"
    decs_items = decs_resp.json()["items"]
    assert {d["id"] for d in decs_items} == {dec_aaa_id, dec_hbs_id}

    aaa_decs = client.get(f"/api/desk/workspaces/{ws}/decisions?proposal_id={aaa}")
    assert aaa_decs.status_code == 200
    assert len(aaa_decs.json()["items"]) == 1
    assert aaa_decs.json()["items"][0]["reason"] == "liquidity cut"
    assert aaa_decs.json()["items"][0]["ratio_pct"] == "30.00"

    # Maker creates and submits a batch freezing both decisions.
    batch_resp = client.post(
        f"/api/desk/workspaces/{ws}/batches",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={
            "decision_ids": [dec_aaa_id, dec_hbs_id],
            "base_policy_id": str(repo.pol_v1_id),
            "run_id": str(repo.run_id),
        },
    )
    assert batch_resp.status_code == 201
    batch_id = batch_resp.json()["id"]

    sub_resp = client.post(
        f"/api/desk/workspaces/{ws}/batches/{batch_id}/submit",
        headers={"Authorization": "Bearer maker-token", "Idempotency-Key": str(uuid.uuid4())},
        json={"expected_revision": 1},
    )
    assert sub_resp.status_code == 200

    # Checker (fresh session) loads the batch detail with frozen members, decision ratios, maker reasons, and evidence.
    detail_resp = client.get(
        f"/api/desk/workspaces/{ws}/batches/{batch_id}",
        headers={"Authorization": "Bearer checker-token"},
    )
    assert detail_resp.status_code == 200
    assert detail_resp.headers["cache-control"] == "no-store"
    detail = detail_resp.json()
    assert detail["batch"]["id"] == batch_id
    assert detail["batch"]["status"] == "submitted"
    by_ticker = {item["proposal"]["ticker"]: item for item in detail["items"]}
    assert set(by_ticker.keys()) == {"AAA", "HBS"}
    assert by_ticker["AAA"]["decision_id"] == dec_aaa_id
    assert by_ticker["AAA"]["decision"]["action"] == "override"
    assert by_ticker["AAA"]["decision"]["ratio_pct"] == "30.00"
    assert by_ticker["AAA"]["decision"]["reason"] == "liquidity cut"
    assert by_ticker["AAA"]["proposal"]["proposed_ratio_pct"] == "20.00"
    assert by_ticker["HBS"]["decision_id"] == dec_hbs_id
    assert by_ticker["HBS"]["decision"]["action"] == "approve"
    assert by_ticker["HBS"]["decision"]["ratio_pct"] == "0.00"
    assert by_ticker["HBS"]["proposal"]["reasons"][0]["source_url"] == "https://hnx.vn/hbs"

    # Unknown batch returns 404, system workspace returns 403.
    assert client.get(f"/api/desk/workspaces/{ws}/batches/{uuid.uuid4()}").status_code == 404
    assert client.get(f"/api/desk/workspaces/{repo.system_ws_id}/decisions").status_code == 403
    assert client.get(f"/api/desk/workspaces/{repo.system_ws_id}/batches/{batch_id}").status_code == 403
