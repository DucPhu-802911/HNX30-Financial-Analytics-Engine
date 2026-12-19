"""Phase 4 Task 4 tests: memo API routes (read, draft, edit, submit, review) and the EOD memo step."""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Mapping
import uuid

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import api.desk_routes as desk_routes  # noqa: E402
import api.main as api_main  # noqa: E402
from rag.index import load_index  # noqa: E402
from rag.retriever import HybridRetriever  # noqa: E402
from risk.desk.contracts import DeskActor  # noqa: E402
from risk.desk.repository import DeskRepositoryError  # noqa: E402

_spec = importlib.util.spec_from_file_location("_desk_api_tests", Path(__file__).with_name("test_api.py"))
_desk_api_tests = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_desk_api_tests)
_InMemoryDeskRepo = _desk_api_tests._InMemoryDeskRepo

_NOW = datetime(2026, 12, 11, 3, 0, 0, tzinfo=timezone.utc).isoformat()


class _InMemoryMemoRepo(_InMemoryDeskRepo):
    """Adds memos/memo_revisions plus desk_publish_memo / desk_memo_transition semantics."""

    def __init__(self) -> None:
        super().__init__()
        self.memos: list[dict[str, Any]] = []
        self.memo_revisions: list[dict[str, Any]] = []
        self.rpc_log: list[tuple[str, dict[str, Any]]] = []
        self._memo_idem: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        snap = self.call_snapshots[0]
        snap["run_id"] = str(self.run_id)
        # What the run's proposal refresh recorded (the API checks the proposal set against it).
        self.audit_log.append({
            "workspace_id": str(self.demo_ws_id), "event_id": 900001, "entity_type": "desk_run",
            "entity_id": str(self.run_id), "action": "proposal_refresh_completed",
            "after_state": {"row_count": sum(1 for p in self.proposals if str(p["run_id"]) == str(self.run_id))},
            "created_at": _NOW,
        })

    def page(self, table: str, workspace_id: uuid.UUID, *, cursor: str | None = None, limit: int = 100,
             filters: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if table in {"memos", "memo_revisions"}:
            ws = str(workspace_id)
            rows = [dict(r) for r in getattr(self, table) if r["workspace_id"] == ws]
            for k, v in (filters or {}).items():
                rows = [r for r in rows if str(r.get(k)) == str(v)]
            rows.sort(key=lambda r: (r.get("as_of", ""), r["revision"]), reverse=True)
            return {"items": rows[:limit], "next_cursor": None, "limit": limit, "workspace_id": ws}
        return super().page(table, workspace_id, cursor=cursor, limit=limit, filters=filters)

    # -- helpers mirroring the SQL guards ---------------------------------------------------------
    def _ws_guard(self, ws_id: str) -> dict[str, Any]:
        ws = self.workspaces.get(ws_id)
        if ws is None:
            raise DeskRepositoryError("[DESK_NOT_FOUND] workspace", status_code=400, code="P0002")
        if ws["retired_at"] is not None:
            active = self.get_active_demo_workspace()
            raise DeskRepositoryError("[DESK_CONFLICT] retired", status_code=400, code="55000",
                                      hint=f"active_workspace_id={active['id']}" if active else None)
        return ws

    def _role(self, ws_id: str, actor_id: str) -> str:
        m = next((m for m in self.members if m["workspace_id"] == ws_id and m["user_id"] == actor_id), None)
        if m is None:
            raise DeskRepositoryError("[DESK_FORBIDDEN] not a member", status_code=400, code="42501")
        return m["role"]

    def _memo_idem_check(self, ws_id: str, key: str | None, fp_obj: Any) -> dict[str, Any] | None:
        if key is None:
            return None
        fp = hashlib.sha256(json.dumps(fp_obj, sort_keys=True, default=str).encode()).hexdigest()
        prev = self._memo_idem.get((ws_id, key))
        if prev is None:
            self._memo_idem[(ws_id, key)] = (fp, {})
            return None
        if prev[0] != fp:
            raise DeskRepositoryError("[DESK_CONFLICT] idempotency mismatch", status_code=400, code="55000")
        return {**prev[1], "replayed": True, "status_code": 200}

    def _add_revision(self, memo: dict[str, Any], editor_id: str, editor_role: str, note: str | None) -> None:
        self.memo_revisions.append({
            "workspace_id": memo["workspace_id"], "id": str(uuid.uuid4()), "memo_id": memo["id"],
            "revision": memo["revision"], "editor_id": editor_id, "editor_role": editor_role,
            "source_kind": memo["source_kind"], "sections": memo["sections"],
            "rendered_markdown": memo["rendered_markdown"], "citations": memo["citations"],
            "guard_meta": memo["guard_meta"], "edit_note": note, "created_at": _NOW,
        })

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        self.rpc_log.append((name, params))
        if name == "desk_read_calls":
            res = super().rpc(name, params)
            if res.get("status") == "ready":
                snap = self.call_snapshots[0]
                res.update({"as_of": snap["as_of"], "run_id": snap["run_id"], "snapshot_id": snap["id"]})
            return res
        if name == "desk_publish_memo":
            return self._publish_memo(str(params["p_workspace_id"]), params["p_payload"])
        if name == "desk_memo_transition":
            return self._memo_transition(params)
        return super().rpc(name, params)

    def _publish_memo(self, ws_id: str, p: dict[str, Any]) -> dict[str, Any]:
        ws = self._ws_guard(ws_id)
        role = p.get("actor_role", "system")
        if role in {"maker", "checker"}:
            if ws["kind"] == "system":
                raise DeskRepositoryError("[DESK_FORBIDDEN] system", status_code=400, code="42501")
            if self._role(ws_id, str(p["actor_id"])) != role:
                raise DeskRepositoryError("[DESK_FORBIDDEN] role", status_code=400, code="42501")
        replay = self._memo_idem_check(ws_id, p.get("idempotency_key"), {k: v for k, v in p.items() if k != "request_id"})
        if replay is not None:
            return replay
        protected = next((m for m in self.memos if m["workspace_id"] == ws_id and m["as_of"] == p["as_of"]
                          and m["status"] in {"draft", "rejected"} and m["source_kind"] == "maker_edit"), None)
        if protected is not None and role == "system":
            resp = {"workspace_id": ws_id, "memo_id": protected["id"], "memo": dict(protected), "created": False,
                    "skipped": True, "replayed": True, "status_code": 200, "skip_reason": "existing_demo_memo_protected"}
            return resp
        for m in self.memos:
            if m["workspace_id"] == ws_id and m["as_of"] == p["as_of"] and m["status"] in {"draft", "rejected"}:
                m["status"] = "superseded"
        memo = {
            "workspace_id": ws_id, "id": str(uuid.uuid4()), "as_of": p["as_of"], "run_id": p["run_id"],
            "policy_id": p["policy_id"], "revision": 1, "status": "draft", "source_kind": p["source_kind"],
            "title": p["title"], "sections": p["sections"], "rendered_markdown": p["rendered_markdown"],
            "citations": p["citations"], "allowed_numbers": p["allowed_numbers"], "guard_meta": p["guard_meta"],
            "prompt_hash": p["prompt_hash"], "maker_id": None, "checker_id": None, "checker_reason": None,
            "created_at": _NOW, "updated_at": _NOW, "submitted_at": None, "reviewed_at": None,
        }
        self.memos.append(memo)
        self._add_revision(memo, str(p.get("actor_id") or "00000000-0000-0000-0000-000000000001"), role,
                           p.get("edit_note"))
        resp = {"workspace_id": ws_id, "memo_id": memo["id"], "memo": dict(memo), "created": True,
                "skipped": False, "replayed": False, "status_code": 201, "skip_reason": None}
        if p.get("idempotency_key"):
            fp = self._memo_idem[(ws_id, p["idempotency_key"])][0]
            self._memo_idem[(ws_id, p["idempotency_key"])] = (fp, resp)
        return resp

    def _memo_transition(self, params: dict[str, Any]) -> dict[str, Any]:
        ws_id, actor_id = str(params["p_workspace_id"]), str(params["p_actor_id"])
        cmd = params["p_command"]
        ws = self._ws_guard(ws_id)
        if ws["kind"] == "system":
            raise DeskRepositoryError("[DESK_FORBIDDEN] system", status_code=400, code="42501")
        role = self._role(ws_id, actor_id)
        replay = self._memo_idem_check(ws_id, cmd["idempotency_key"], {"actor": actor_id, **cmd})
        if replay is not None:
            return replay
        memo = next((m for m in self.memos if m["workspace_id"] == ws_id and m["id"] == cmd["entity_id"]), None)
        if memo is None:
            raise DeskRepositoryError("[DESK_NOT_FOUND] memo", status_code=400, code="P0002")
        if memo["revision"] != cmd["expected_revision"]:
            raise DeskRepositoryError("[DESK_CONFLICT] stale memo", status_code=400, code="55000")
        kind, payload = cmd["kind"], cmd.get("payload") or {}
        if kind in {"edit_memo", "submit_memo"}:
            if role != "maker":
                raise DeskRepositoryError("[DESK_FORBIDDEN] maker role required", status_code=400, code="42501")
            if memo["status"] not in {"draft", "rejected"}:
                raise DeskRepositoryError("[DESK_CONFLICT] memo not editable", status_code=400, code="55000")
            if kind == "edit_memo":
                memo.update(sections=payload["sections"], rendered_markdown=payload["rendered_markdown"],
                            source_kind="maker_edit", guard_meta=payload.get("guard_meta") or memo["guard_meta"])
            else:
                memo.update(status="submitted", submitted_at=_NOW)
            memo.update(revision=memo["revision"] + 1, maker_id=actor_id, updated_at=_NOW)
        elif kind == "review_memo":
            if role != "checker":
                raise DeskRepositoryError("[DESK_FORBIDDEN] checker role required", status_code=400, code="42501")
            if memo["status"] != "submitted":
                raise DeskRepositoryError("[DESK_CONFLICT] memo not submitted", status_code=400, code="55000")
            if memo["maker_id"] == actor_id:
                raise DeskRepositoryError("[DESK_FORBIDDEN] self-check prohibited", status_code=400, code="42501")
            approve = payload["action"] == "approve"
            memo.update(status="approved" if approve else "rejected", checker_id=actor_id,
                        checker_reason=None if approve else payload.get("reason"),
                        revision=memo["revision"] + 1, reviewed_at=_NOW, updated_at=_NOW)
        self._add_revision(memo, actor_id, role, payload.get("edit_note"))
        resp = {"workspace_id": ws_id, "kind": kind, "status_code": 200, "replayed": False, "entity_type": "memo",
                "entity_id": memo["id"], "entity": dict(memo), "audit_event_ids": [],
                "request_id": str(params["p_request_id"])}
        fp = self._memo_idem[(ws_id, cmd["idempotency_key"])][0]
        self._memo_idem[(ws_id, cmd["idempotency_key"])] = (fp, resp)
        return resp


@pytest.fixture
def memo_env(monkeypatch: pytest.MonkeyPatch):
    repo = _InMemoryMemoRepo()

    def _fake_resolve(authorization: str | None, workspace_id: uuid.UUID, **_kwargs: Any) -> DeskActor:
        tokens = {
            "Bearer maker-token": (repo.maker_id, "maker"),
            "Bearer checker-token": (repo.checker_id, "checker"),
            "Bearer self-checker-token": (repo.maker_id, "checker"),
        }
        if authorization is None:
            return DeskActor(user_id=None, role="visitor", workspace_id=workspace_id, authenticated=False)
        if authorization not in tokens:
            from api.desk_auth import DeskAuthError

            raise DeskAuthError("Invalid token")
        uid, role = tokens[authorization]
        return DeskActor(user_id=uid, email=f"{role}@demo.local", role=role, workspace_id=workspace_id,
                         authenticated=True)

    monkeypatch.setattr(desk_routes, "get_desk_repository", lambda: repo)
    monkeypatch.setattr(desk_routes, "resolve_actor", _fake_resolve)
    monkeypatch.setattr(desk_routes, "_memo_retriever", lambda: HybridRetriever(load_index(), embed_query=None))
    monkeypatch.setenv("GEMINI_API_KEY", "")
    return TestClient(api_main.app), repo


def _h(token: str, idem: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": idem or str(uuid.uuid4())}


def _draft(client: TestClient, repo: _InMemoryMemoRepo, token: str = "maker-token", idem: str | None = None):
    return client.post(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/draft", json={}, headers=_h(token, idem))


def test_draft_without_key_creates_deterministic_memo_and_replays(memo_env) -> None:
    client, repo = memo_env
    idem = str(uuid.uuid4())
    res = _draft(client, repo, idem=idem)
    assert res.status_code == 201, res.text
    assert res.headers["cache-control"] == "no-store"
    memo = res.json()["memo"]
    assert memo["source_kind"] == "deterministic_template" and memo["as_of"] == "2026-12-11"
    assert [s["id"] for s in memo["sections"]][0] == "market_overview" and len(memo["sections"]) == 5
    payload = next(p for n, p in repo.rpc_log if n == "desk_publish_memo")["p_payload"]
    assert "account_id" not in json.dumps(payload) and "ACC_" not in json.dumps(payload)
    assert payload["actor_role"] == "maker" and payload["run_id"] == str(repo.run_id)
    replay = _draft(client, repo, idem=idem)
    assert replay.status_code == 200 and replay.json()["memo_id"] == res.json()["memo_id"]


def test_list_and_detail(memo_env) -> None:
    client, repo = memo_env
    memo_id = _draft(client, repo).json()["memo_id"]
    lst = client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/memos?as_of=2026-12-11")
    assert lst.status_code == 200 and [m["id"] for m in lst.json()["items"]] == [memo_id]
    det = client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo_id}")
    assert det.status_code == 200
    assert det.json()["memo"]["id"] == memo_id and len(det.json()["revisions"]) == 1
    assert client.get(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{uuid.uuid4()}").status_code == 404


def test_role_and_workspace_rules(memo_env) -> None:
    client, repo = memo_env
    ws = repo.demo_ws_id
    # visitor mutation
    assert client.post(f"/api/desk/workspaces/{ws}/memos/draft", json={},
                       headers={"Idempotency-Key": str(uuid.uuid4())}).status_code == 403
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{ws}/memos/{memo['id']}"
    # checker cannot edit/submit; maker cannot review
    sections = [{"id": s["id"], "body": s["body"]} for s in memo["sections"]]
    assert client.post(f"{base}/edit", json={"sections": sections, "expected_revision": 1},
                       headers=_h("checker-token")).status_code == 403
    assert client.post(f"{base}/submit", json={"expected_revision": 1}, headers=_h("checker-token")).status_code == 403
    assert client.post(f"{base}/review", json={"action": "approve", "expected_revision": 1},
                       headers=_h("maker-token")).status_code == 403
    # retired workspace -> 409 with the active workspace id; system workspace -> 403
    r = client.post(f"/api/desk/workspaces/{repo.retired_ws_id}/memos/draft", json={}, headers=_h("maker-token"))
    assert r.status_code == 409 and r.json()["detail"]["active_workspace_id"] == str(ws)
    assert client.post(f"/api/desk/workspaces/{repo.system_ws_id}/memos/draft", json={},
                       headers=_h("maker-token")).status_code == 403


def test_full_lifecycle_self_check_and_reject_reason(memo_env) -> None:
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}"
    sub = client.post(f"{base}/submit", json={"expected_revision": 1}, headers=_h("maker-token"))
    assert sub.status_code == 200 and sub.json()["status"] == "submitted"
    rev = sub.json()["revision"]
    # self-check: the maker acting as checker is refused
    assert client.post(f"{base}/review", json={"action": "approve", "expected_revision": rev},
                       headers=_h("self-checker-token")).status_code == 403
    # empty reject reason
    assert client.post(f"{base}/review", json={"action": "reject", "reason": "   ", "expected_revision": rev},
                       headers=_h("checker-token")).status_code == 422
    ok = client.post(f"{base}/review", json={"action": "approve", "expected_revision": rev},
                     headers=_h("checker-token"))
    assert ok.status_code == 200 and ok.json()["status"] == "approved"


def test_edit_is_regrounded_against_stored_facts(memo_env) -> None:
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}"
    sections = [{"id": s["id"], "body": s["body"]} for s in memo["sections"]]

    ungrounded = [dict(s) for s in sections]
    ungrounded[0]["body"] += "\n- Dự kiến 987654 tài khoản bị gọi ký quỹ."
    bad = client.post(f"{base}/edit", json={"sections": ungrounded, "expected_revision": 1}, headers=_h("maker-token"))
    assert bad.status_code == 422 and bad.json()["detail"]["rejected_numbers"]

    bad_cite = [dict(s) for s in sections]
    bad_cite[4]["body"] = "Căn cứ quy định tại [99]."
    assert client.post(f"{base}/edit", json={"sections": bad_cite, "expected_revision": 1},
                       headers=_h("maker-token")).status_code == 422

    wrong_ids = sections[:4]
    assert client.post(f"{base}/edit", json={"sections": wrong_ids, "expected_revision": 1},
                       headers=_h("maker-token")).status_code == 422

    good = [dict(s) for s in sections]
    good[3]["body"] += "\n- Ghi chú của bàn rủi ro: theo dõi thêm thanh khoản."
    ok = client.post(f"{base}/edit", json={"sections": good, "edit_note": "bổ sung lưu ý", "expected_revision": 1},
                     headers=_h("maker-token"))
    assert ok.status_code == 200, ok.text
    assert ok.json()["source_kind"] == "maker_edit" and ok.json()["revision"] == 2
    # A later system EOD publish must not overwrite the human-edited draft.
    from scripts.build_desk_state import publish_daily_memo  # noqa: F401  (import check)

    stale = client.post(f"{base}/submit", json={"expected_revision": 1}, headers=_h("maker-token"))
    assert stale.status_code == 409


def test_daily_memo_step_publishes_deterministic_memo_and_respects_edits() -> None:
    from scripts.build_desk_state import publish_daily_memo

    repo = _InMemoryMemoRepo()
    snap = repo.call_snapshots[0]
    kwargs = dict(
        workspace_id=repo.demo_ws_id, as_of=date(2026, 12, 11), run_id=repo.run_id, policy_id=repo.pol_v1_id,
        proposals=repo.proposals, call_rows=snap["rows"], lists=None, events=None,
        retriever=HybridRetriever(load_index(), embed_query=None),
    )
    dry = publish_daily_memo(repo=None, dry_run=True, **kwargs)
    assert dry["status"] == "dry_run" and dry["sections"] == 5 and dry["citations"] > 0
    first = publish_daily_memo(repo=repo, **kwargs)
    assert first["status"] == "published" and first["source_kind"] == "deterministic_template"
    again = publish_daily_memo(repo=repo, **kwargs)
    assert again["status"] == "replayed" and again["memo_id"] == first["memo_id"]
    memo = repo.memos[0]
    memo["source_kind"] = "maker_edit"  # a maker edited today's draft
    other_run = dict(kwargs, run_id=uuid.uuid4())
    protected = publish_daily_memo(repo=repo, **other_run)
    assert protected["status"] == "skipped" and protected["skip_reason"] == "existing_demo_memo_protected"


# -- dot review of PR #5: HIGH regressions -------------------------------------------------------------
def _sections(memo: dict[str, Any]) -> list[dict[str, str]]:
    return [{"id": s["id"], "body": s["body"]} for s in memo["sections"]]


def test_edit_and_review_text_reject_session_account_ids(memo_env) -> None:
    """Prose, edit_note and reject reason are stored and served: none may carry an account id of the book."""
    client, repo = memo_env
    acc = repo.call_snapshots[0]["rows"][0]["account_id"]
    assert not acc.startswith("ACC_")  # the hyphenated fixture id is not caught by the generic ACC_ pattern
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}"

    in_prose = _sections(memo)
    in_prose[3]["body"] += f"\n- Theo dõi riêng {acc}."
    r = client.post(f"{base}/edit", json={"sections": in_prose, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422 and "account identifiers" in r.text

    r = client.post(f"{base}/edit", json={"sections": _sections(memo), "edit_note": f"kiểm tra {acc}",
                                          "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422 and "account identifiers" in r.text
    assert not any(n == "desk_memo_transition" for n, _ in repo.rpc_log)  # refused before any write

    sub = client.post(f"{base}/submit", json={"expected_revision": 1}, headers=_h("maker-token"))
    rev = sub.json()["revision"]
    r = client.post(f"{base}/review", json={"action": "reject", "reason": f"sai số của {acc}", "expected_revision": rev},
                    headers=_h("checker-token"))
    assert r.status_code == 422 and acc not in r.text
    assert repo.memos[0]["status"] == "submitted"


def test_edit_cannot_swap_figures_between_measures(memo_env) -> None:
    """Both figures are grounded numbers; swapping them between margin calls and force sells must fail."""
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}"
    sections = _sections(memo)
    calls = next(s for s in sections if s["id"] == "early_warning_calls")
    original = "1 tài khoản gọi ký quỹ, 0 tài khoản giải chấp"
    assert original in calls["body"]
    calls["body"] = calls["body"].replace(original, "0 tài khoản gọi ký quỹ, 1 tài khoản giải chấp")
    r = client.post(f"{base}/edit", json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422, r.text
    assert any("margin_call_count" in x or "force_sell_count" in x for x in r.json()["detail"]["rejected_numbers"])

    # Rewording while keeping each figure on its own measure is still allowed.
    calls["body"] = calls["body"].replace("0 tài khoản gọi ký quỹ, 1 tài khoản giải chấp",
                                          "có 1 tài khoản gọi ký quỹ và 0 tài khoản giải chấp")
    ok = client.post(f"{base}/edit", json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert ok.status_code == 200, ok.text


def test_whitespace_only_section_is_a_422_not_a_503(memo_env) -> None:
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    sections = _sections(memo)
    sections[2]["body"] = "   \n  "
    r = client.post(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}/edit",
                    json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422


def test_draft_refuses_sessions_it_cannot_reconstruct(memo_env) -> None:
    client, repo = memo_env
    ws = repo.demo_ws_id
    r = client.post(f"/api/desk/workspaces/{ws}/memos/draft", json={"as_of": "2026-12-10"}, headers=_h("maker-token"))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "historical_session_unverifiable"

    repo.proposals[0] = {**repo.proposals[0], "run_id": str(uuid.uuid4())}  # carried over from another run
    r = _draft(client, repo)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "proposal_set_incomplete"
    assert not any(n == "desk_publish_memo" for n, _ in repo.rpc_log)


@pytest.mark.parametrize("field,value", [("approved_at", "2026-12-12T01:00:00+00:00"), ("as_of", "2026-12-12")])
def test_draft_refuses_policy_after_memo_date_before_building(memo_env, monkeypatch, field, value) -> None:
    client, repo = memo_env
    repo.policy_versions[0][field] = value
    built: list[Any] = []
    import risk.desk.memo as memo_mod

    monkeypatch.setattr(memo_mod, "build_memo_context", lambda *a, **k: built.append(1))
    r = _draft(client, repo)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "policy_after_as_of"
    assert built == []


def test_eod_memo_reports_decisions_as_unverified_not_zero() -> None:
    from scripts.build_desk_state import publish_daily_memo

    repo = _InMemoryMemoRepo()
    snap = repo.call_snapshots[0]
    res = publish_daily_memo(
        repo=repo, workspace_id=repo.demo_ws_id, as_of=date(2026, 12, 11), run_id=repo.run_id,
        policy_id=repo.pol_v1_id, proposals=repo.proposals, call_rows=snap["rows"], lists=None, events=None,
        retriever=HybridRetriever(load_index(), embed_query=None),
    )
    assert res["status"] == "published"
    body = next(s["body"] for s in repo.memos[0]["sections"] if s["id"] == "proposals_and_decisions")
    assert "Tiến độ xử lý của bàn rủi ro: chưa xác minh được dữ liệu xử lý của phiên." in body
    assert "0 lượt xử lý" not in body and "trước khi" not in body  # no guessed timing


def test_eod_memo_skips_policy_approved_after_session() -> None:
    from scripts.build_desk_state import publish_daily_memo

    repo = _InMemoryMemoRepo()
    snap = repo.call_snapshots[0]
    res = publish_daily_memo(
        repo=repo, workspace_id=repo.demo_ws_id, as_of=date(2026, 12, 11), run_id=repo.run_id,
        policy_id=repo.pol_v1_id, proposals=repo.proposals, call_rows=snap["rows"], lists=None, events=None,
        retriever=HybridRetriever(load_index(), embed_query=None),
        policy_as_of=date(2026, 12, 11), policy_approved_at="2026-12-11T18:30:00+00:00",  # 01:30 ICT on the 12th
    )
    assert res == {"status": "skipped", "skip_reason": "policy_after_as_of"} and repo.memos == []



# -- dot review of PR #5, round 2: HIGH regressions ----------------------------------------------------
def _rotate_policy_with_new_snapshot(repo: _InMemoryMemoRepo, account_id: str) -> None:
    """A newer same-day snapshot under a new current policy, holding different accounts."""
    new_pol = {**repo.policy_versions[0], "id": str(uuid.uuid4()), "version": 2}
    repo.policy_versions.insert(0, new_pol)
    repo.workspaces[str(repo.demo_ws_id)]["current_policy_id"] = new_pol["id"]
    new_snap = {**repo.call_snapshots[0], "id": str(uuid.uuid4()), "policy_id": new_pol["id"],
                "rows": [{**repo.call_snapshots[0]["rows"][0], "account_id": account_id}]}
    repo.call_snapshots.insert(0, new_snap)


def test_edit_pii_check_uses_the_memos_own_snapshot(memo_env) -> None:
    client, repo = memo_env
    original_acc = repo.call_snapshots[0]["rows"][0]["account_id"]
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}"
    _rotate_policy_with_new_snapshot(repo, "ACC-7777")  # the latest snapshot no longer holds the memo's account
    leak = _sections(memo)
    leak[3]["body"] += f"\n- Theo dõi riêng {original_acc}."
    r = client.post(f"{base}/edit", json={"sections": leak, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422 and "account identifiers" in r.text

    repo.call_snapshots[:] = [s for s in repo.call_snapshots if s["run_id"] != memo["run_id"] or s["policy_id"] != memo["policy_id"]]
    r = client.post(f"{base}/edit", json={"sections": _sections(memo), "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "memo_snapshot_unverifiable"


def test_draft_refuses_when_the_session_changes_while_reading(memo_env) -> None:
    client, repo = memo_env
    original_rpc = repo.rpc

    def rpc(name: str, params: dict[str, Any]) -> Any:
        res = original_rpc(name, params)
        if name == "desk_read_calls" and params.get("p_limit") == 1:
            res = {**res, "run_id": str(uuid.uuid4())}  # next EOD published between the two reads
        return res

    repo.rpc = rpc  # type: ignore[method-assign]
    r = _draft(client, repo)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "session_changed"
    assert not any(n == "desk_publish_memo" for n, _ in repo.rpc_log)


@pytest.mark.parametrize("swapped", [
    "0 tài khoản phải gọi ký quỹ, 1 tài khoản thuộc diện giải chấp",
    "0 tài khoản phải gọi ký quỹ và 1 tài khoản thuộc diện giải chấp",
    "số tài khoản thuộc diện giải chấp là 1; số tài khoản phải gọi ký quỹ là 0",
])
def test_edit_swap_is_caught_whatever_the_phrasing(memo_env, swapped: str) -> None:
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    base = f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}"
    sections = _sections(memo)
    calls = next(s for s in sections if s["id"] == "early_warning_calls")
    calls["body"] = calls["body"].replace("1 tài khoản gọi ký quỹ, 0 tài khoản giải chấp", swapped)
    r = client.post(f"{base}/edit", json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422, r.text

    calls["body"] = calls["body"].replace(swapped, "1 tài khoản phải gọi ký quỹ, 0 tài khoản thuộc diện giải chấp")
    ok = client.post(f"{base}/edit", json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert ok.status_code == 200, ok.text


def test_edit_422_never_echoes_a_numeric_account_id(memo_env) -> None:
    client, repo = memo_env
    repo.call_snapshots[0]["rows"].append({**repo.call_snapshots[0]["rows"][0], "account_id": "908172"})
    memo = _draft(client, repo).json()["memo"]
    sections = _sections(memo)
    sections[0]["body"] += "\n- Dự kiến 908172 tài khoản bị gọi ký quỹ."
    r = client.post(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}/edit",
                    json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422 and "908172" not in r.text


def test_review_checks_the_role_before_reading_anything(memo_env) -> None:
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    reads_before = len(repo.rpc_log)
    r = client.post(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}/review",
                    json={"action": "reject", "reason": "không đạt", "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 403
    assert len(repo.rpc_log) == reads_before



def test_draft_refuses_an_unverifiable_or_incomplete_proposal_set(memo_env) -> None:
    client, repo = memo_env
    repo.proposals.pop()  # one proposal of the run is missing from what the API can read
    r = _draft(client, repo)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "proposal_set_incomplete"
    repo.audit_log.clear()  # no refresh / clone record for the run
    r = _draft(client, repo)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "proposal_completeness_unverifiable"


def test_superseded_revisions_of_an_earlier_run_do_not_block_the_session(memo_env) -> None:
    client, repo = memo_env
    repo.proposals.append({**repo.proposals[0], "id": str(uuid.uuid4()), "run_id": str(uuid.uuid4()),
                           "status": "superseded"})
    assert _draft(client, repo).status_code == 201


@pytest.mark.parametrize("text", [
    "- Dự kiến 90 tài khoản phải gọi ký quỹ.",   # 90 is real (disclosure window), not this measure
    "- 140 tài khoản thuộc diện giải chấp.",       # 140 is real (official list), not this measure
])
def test_edit_rejects_real_figures_from_other_facts_bound_to_a_measure(memo_env, text: str) -> None:
    client, repo = memo_env
    memo = _draft(client, repo).json()["memo"]
    sections = _sections(memo)
    sections[2]["body"] += "\n" + text
    r = client.post(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}/edit",
                    json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422, r.text


def test_zero_padded_marker_is_not_exempt_from_the_account_scan(memo_env) -> None:
    client, repo = memo_env
    repo.call_snapshots[0]["rows"].append({**repo.call_snapshots[0]["rows"][0], "account_id": "01"})
    memo = _draft(client, repo).json()["memo"]
    sections = _sections(memo)
    sections[3]["body"] += "\n- Theo dõi tài khoản [01]."
    r = client.post(f"/api/desk/workspaces/{repo.demo_ws_id}/memos/{memo['id']}/edit",
                    json={"sections": sections, "expected_revision": 1}, headers=_h("maker-token"))
    assert r.status_code == 422


def test_draft_validation_error_does_not_echo_the_offending_value(memo_env, monkeypatch) -> None:
    client, repo = memo_env
    import risk.desk.memo as memo_mod

    def boom(*_a, **_k):
        raise ValueError("Forbidden account identifier token detected: 'ACC-0001'")

    monkeypatch.setattr(memo_mod, "build_memo_context", boom)
    r = _draft(client, repo)
    assert r.status_code == 422 and "ACC-0001" not in r.text
