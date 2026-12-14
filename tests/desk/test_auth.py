"""Task 4 tests: Supabase Auth validation, workspace role lookup, and demo auth setup."""
from __future__ import annotations

import json
import base64
from pathlib import Path
import sys
from typing import Any
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from api.desk_auth import (
    DeskAuthError,
    DeskServiceUnavailableError,
    get_demo_login_info,
    resolve_actor,
)
from scripts.setup_desk_demo_auth import setup_demo_accounts


def test_legacy_service_jwt_is_not_public_login_configuration(monkeypatch):
    payload = base64.urlsafe_b64encode(json.dumps({"role": "service_role"}).encode()).decode().rstrip("=")
    monkeypatch.setenv("SUPABASE_ANON_KEY", f"header.{payload}.signature")
    assert get_demo_login_info().supabase_anon_key is None


def test_admin_errors_do_not_echo_response_secrets():
    from scripts.setup_desk_demo_auth import _raise_for_admin_status

    with pytest.raises(RuntimeError) as exc:
        _raise_for_admin_status(_FakeResp(500, {"message": "private-test-value"}), "list_users")
    assert "private-test-value" not in str(exc.value)


def test_admin_secret_key_headers_reuse_shared_helper():
    from scripts.setup_desk_demo_auth import _admin_headers

    assert "Authorization" not in _admin_headers("sb_secret_example")


def test_demo_setup_finds_accounts_after_first_auth_page():
    from scripts.setup_desk_demo_auth import _list_existing_users

    first = [{"id": str(uuid.uuid4()), "email": f"user{i}@demo.local"} for i in range(200)]
    session = _FakeAuthSession([
        _FakeResp(200, {"users": first}),
        _FakeResp(200, {"users": [{"id": str(uuid.uuid4()), "email": "maker@demo.local"}]}),
    ])
    assert "maker@demo.local" in _list_existing_users(session, "https://example.invalid", {}, 1)
    assert session.calls[1]["params"]["page"] == 2


def test_demo_setup_requires_membership_configuration_before_auth_writes(monkeypatch):
    monkeypatch.delenv("DESK_MAINTENANCE_DATABASE_URL", raising=False)
    session = _FakeAuthSession()
    with pytest.raises(ValueError, match="membership"):
        setup_demo_accounts(maker_email="maker@demo.local", checker_email="checker@demo.local",
                            maker_password="test-maker", checker_password="test-checker",
                            supabase_url="https://example.invalid", service_key="sb_secret_example", session=session)
    assert not session.calls


class _FakeResp:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("No JSON body")
        return self._payload


class _FakeAuthSession:
    def __init__(self, responses: list[_FakeResp] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def _next(self) -> _FakeResp:
        return self._responses.pop(0) if self._responses else _FakeResp(200, {})

    def get(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self._next()

    def post(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._next()

    def put(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append({"method": "PUT", "url": url, **kwargs})
        return self._next()


class _FakeMemberRepo:
    def __init__(self, members: dict[tuple[uuid.UUID, uuid.UUID], str]) -> None:
        self._members = dict(members)
        self.calls: list[dict[str, Any]] = []

    def page(
        self,
        table: str,
        workspace_id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert table == "workspace_members"
        self.calls.append({"table": table, "workspace_id": workspace_id, "filters": filters, "limit": limit})
        uid_raw = (filters or {}).get("user_id")
        uid = uid_raw if isinstance(uid_raw, uuid.UUID) else uuid.UUID(str(uid_raw))
        role = self._members.get((workspace_id, uid))
        items = [{"workspace_id": str(workspace_id), "user_id": str(uid), "role": role}] if role else []
        return {"items": items, "next_cursor": None, "limit": limit, "workspace_id": str(workspace_id)}


def test_resolve_actor_visitor_when_no_authorization() -> None:
    ws_id = uuid.uuid4()
    session = _FakeAuthSession()
    repo = _FakeMemberRepo({})

    actor = resolve_actor(
        None,
        ws_id,
        repo=repo,
        supabase_url="https://example.supabase.co",
        apikey="anon-key-example",
        session=session,
    )
    assert actor.authenticated is False
    assert actor.role == "visitor"
    assert actor.user_id is None
    assert actor.workspace_id == ws_id
    assert not session.calls
    assert not repo.calls


def test_resolve_actor_rejects_malformed_and_expired_tokens() -> None:
    ws_id = uuid.uuid4()
    repo = _FakeMemberRepo({})

    for bad_header in ("Basic abc123", "Bearer ", "Token xyz", "raw-jwt-without-bearer"):
        with pytest.raises(DeskAuthError) as exc_info:
            resolve_actor(
                bad_header,
                ws_id,
                repo=repo,
                supabase_url="https://example.supabase.co",
                apikey="anon-key-example",
                session=_FakeAuthSession(),
            )
        assert exc_info.value.status_code == 401

    expired_sess = _FakeAuthSession([_FakeResp(401, {"error": "invalid_jwt", "msg": "JWT expired"})])
    with pytest.raises(DeskAuthError) as exc_info:
        resolve_actor(
            "Bearer expired.jwt.token",
            ws_id,
            repo=repo,
            supabase_url="https://example.supabase.co",
            apikey="anon-key-example",
            session=expired_sess,
        )
    assert exc_info.value.status_code == 401
    assert expired_sess.calls[0]["url"] == "https://example.supabase.co/auth/v1/user"
    assert expired_sess.calls[0]["headers"]["Authorization"] == "Bearer expired.jwt.token"
    assert "expired.jwt.token" not in str(exc_info.value)

    outage_sess = _FakeAuthSession([_FakeResp(502, {"message": "bad gateway"})])
    with pytest.raises(DeskServiceUnavailableError) as exc_info2:
        resolve_actor(
            "Bearer valid.jwt.token",
            ws_id,
            repo=repo,
            supabase_url="https://example.supabase.co",
            apikey="anon-key-example",
            session=outage_sess,
        )
    assert exc_info2.value.status_code == 503


def test_resolve_actor_ignores_forged_role_claims_and_uses_workspace_members() -> None:
    ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    outsider_id = uuid.uuid4()
    repo = _FakeMemberRepo({(ws_id, maker_id): "maker"})

    # Supabase user payload carries forged checker claims in role/user_metadata/app_metadata.
    maker_sess = _FakeAuthSession(
        [
            _FakeResp(
                200,
                {
                    "id": str(maker_id),
                    "email": "maker@demo.local",
                    "role": "checker",
                    "user_metadata": {"role": "checker", "is_admin": True},
                    "app_metadata": {"role": "checker"},
                },
            )
        ]
    )
    actor = resolve_actor(
        "Bearer maker.jwt.token",
        ws_id,
        repo=repo,
        supabase_url="https://example.supabase.co",
        apikey="anon-key-example",
        session=maker_sess,
    )
    assert actor.authenticated is True
    assert actor.user_id == maker_id
    assert actor.role == "maker"
    assert actor.email == "maker@demo.local"

    # Authenticated user with forged checker metadata but NO workspace_members row -> read-only visitor.
    outsider_sess = _FakeAuthSession(
        [
            _FakeResp(
                200,
                {
                    "id": str(outsider_id),
                    "email": "outsider@demo.local",
                    "role": "checker",
                    "user_metadata": {"role": "checker"},
                },
            )
        ]
    )
    outsider = resolve_actor(
        "Bearer outsider.jwt.token",
        ws_id,
        repo=repo,
        supabase_url="https://example.supabase.co",
        apikey="anon-key-example",
        session=outsider_sess,
    )
    assert outsider.authenticated is True
    assert outsider.user_id == outsider_id
    assert outsider.role == "visitor"


def test_demo_login_info_never_exposes_service_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "sb_secret_example")
    monkeypatch.setenv("DESK_DEMO_MAKER_EMAIL", "analyst@demo.local")
    monkeypatch.setenv("DESK_DEMO_MAKER_PASSWORD", "demo-maker-pass")
    monkeypatch.setenv("DESK_DEMO_CHECKER_EMAIL", "cro@demo.local")
    monkeypatch.setenv("DESK_DEMO_CHECKER_PASSWORD", "demo-checker-pass")

    info = get_demo_login_info()
    assert info.supabase_anon_key is None
    assert info.maker_email == "analyst@demo.local"
    assert info.checker_email == "cro@demo.local"
    assert "sb_secret_" not in json.dumps(info.model_dump())


def test_setup_demo_accounts_is_idempotent_and_never_leaks_secrets() -> None:
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    ws_id = uuid.uuid4()

    class MembershipConnection:
        def __init__(self):
            self.statements = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def cursor(self):
            return self

        def execute(self, sql, params):
            self.statements.append((sql, params))

        def fetchone(self):
            return (ws_id,)

        def commit(self):
            pass

    connection = MembershipConnection()
    def connect(*args, **kwargs):
        return connection

    # First run: list returns empty -> creates both accounts confirmed.
    sess_create = _FakeAuthSession(
        [
            _FakeResp(200, {"users": []}),
            _FakeResp(200, {"id": str(maker_id), "email": "maker@demo.local"}),
            _FakeResp(200, {"id": str(checker_id), "email": "checker@demo.local"}),
        ]
    )
    res1 = setup_demo_accounts(
        maker_email="maker@demo.local",
        checker_email="checker@demo.local",
        maker_password="test-maker-password-01",
        checker_password="test-checker-password-01",
        workspace_id=ws_id,
        supabase_url="https://example.supabase.co",
        service_key="sb_secret_example",
        session=sess_create,
        database_url="postgresql://example.invalid/postgres",
        connect_fn=connect,
    )
    assert res1["maker"]["user_id"] == str(maker_id)
    assert res1["maker"]["status"] == "created"
    assert res1["checker"]["user_id"] == str(checker_id)
    assert res1["checker"]["status"] == "created"
    assert res1["memberships_synced"] is True
    assert connection.statements[-1][1] == (ws_id, maker_id, ws_id, checker_id)
    dumped = json.dumps(res1)
    assert "test-maker-password-01" not in dumped
    assert "test-checker-password-01" not in dumped
    assert "sb_secret_" not in dumped

    # Second run: list returns both users -> updates/confirms in place (no duplicate creation).
    sess_update = _FakeAuthSession(
        [
            _FakeResp(
                200,
                {
                    "users": [
                        {"id": str(maker_id), "email": "maker@demo.local"},
                        {"id": str(checker_id), "email": "checker@demo.local"},
                    ]
                },
            ),
            _FakeResp(200, {"id": str(maker_id), "email": "maker@demo.local"}),
            _FakeResp(200, {"id": str(checker_id), "email": "checker@demo.local"}),
        ]
    )
    res2 = setup_demo_accounts(
        maker_email="maker@demo.local",
        checker_email="checker@demo.local",
        maker_password="test-maker-password-01",
        checker_password="test-checker-password-01",
        workspace_id=ws_id,
        supabase_url="https://example.supabase.co",
        service_key="sb_secret_example",
        session=sess_update,
        database_url="postgresql://example.invalid/postgres",
        connect_fn=connect,
    )
    assert res2["maker"]["status"] == "updated"
    assert res2["checker"]["status"] == "updated"
    assert [c["method"] for c in sess_update.calls] == ["GET", "PUT", "PUT"]

    # Maker and checker must be distinct emails.
    with pytest.raises(ValueError, match="distinct"):
        setup_demo_accounts(
            maker_email="same@demo.local",
            checker_email="SAME@demo.local",
            maker_password="test-password-01",
            checker_password="test-password-02",
            supabase_url="https://example.supabase.co",
            service_key="sb_secret_example",
            session=_FakeAuthSession(),
        )
