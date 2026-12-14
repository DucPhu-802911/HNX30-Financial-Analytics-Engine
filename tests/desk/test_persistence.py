"""Task 1 tests: desk contracts, repository guardrails, SQL parity, and Postgres security/FKs."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
from typing import Any
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.contracts import (
    AuditActorRole,
    AuditEvent,
    Batch,
    BatchStatus,
    CallRow,
    Decision,
    DecisionAction,
    DeskRole,
    ExportArtifact,
    ExportPackageKind,
    LoanBook,
    LoanBookSourceKind,
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    PolicyVersion,
    Proposal,
    ProposalAction,
    ProposalStatus,
    Workspace,
    WorkspaceKind,
    can_export_batch,
    can_transition_batch,
    can_transition_proposal,
    ensure_utc,
    today_vn,
)
from risk.desk.repository import (
    ALLOWED_RPCS,
    ALLOWED_TABLES,
    DeskRepository,
    DeskRepositoryError,
    decode_cursor,
)
from tests.desk.conftest import (
    MIGRATION_SQL_PATH,
    SCHEMA_SQL_PATH,
    create_disposable_database,
    desk_migration_paths,
    drop_disposable_database,
)

DESK_TABLES = (
    "workspaces",
    "workspace_members",
    "desk_runs",
    "policy_versions",
    "policy_items",
    "proposals",
    "decisions",
    "batches",
    "batch_items",
    "loan_books",
    "call_snapshots",
    "export_artifacts",
    "exports",
    "desk_jobs",
    "audit_log",
    "memos",
    "memo_revisions",
)

IMMUTABLE_TABLES = (
    "desk_runs",
    "policy_versions",
    "policy_items",
    "decisions",
    "batch_items",
    "loan_books",
    "call_snapshots",
    "export_artifacts",
    "exports",
    "memo_revisions",
)


# ---------------------------------------------------------------------------
# Fake HTTP session for pure-Python DeskRepository tests
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("No JSON body")
        return self._payload


class _RecordingSession:
    def __init__(self, responses: list[_FakeResponse] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def _next(self) -> _FakeResponse:
        return self._responses.pop(0) if self._responses else _FakeResponse(200, [])

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self._next()

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._next()


# ---------------------------------------------------------------------------
# 1. Pure-Python contract & state machine tests (always run locally)
# ---------------------------------------------------------------------------
def test_contracts_timestamps_business_dates_ratios_and_money() -> None:
    # UTC timestamps required; naive datetimes rejected.
    with pytest.raises(ValueError, match="timezone"):
        ensure_utc(datetime(2026, 12, 13, 10, 0, 0))

    ict = timezone(timedelta(hours=7))
    converted = ensure_utc(datetime(2026, 12, 14, 0, 17, 0, tzinfo=ict))
    assert converted == datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)

    # Business date is Asia/Ho_Chi_Minh (17:17 UTC on Dec 13 == Dec 14 in ICT).
    assert today_vn(datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)) == date(2026, 12, 14)
    assert today_vn(datetime(2026, 12, 13, 16, 59, 0, tzinfo=timezone.utc)) == date(2026, 12, 13)

    ws_id = uuid.uuid4()
    policy_id = uuid.uuid4()

    # Ratios are Decimal percentage points in [0, 50].
    item = PolicyItem(
        workspace_id=ws_id,
        policy_id=policy_id,
        exchange="HNX",
        ticker=" hbs ",
        ratio_pct=Decimal("40"),
    )
    assert item.ticker == "HBS"
    assert item.ratio_pct == Decimal("40")

    for bad_ratio in (Decimal("-0.01"), Decimal("50.01"), float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            PolicyItem(
                workspace_id=ws_id,
                policy_id=policy_id,
                exchange="HNX",
                ticker="HBS",
                ratio_pct=bad_ratio,  # type: ignore[arg-type]
            )

    # Money is integer VND (floats and booleans rejected).
    row = CallRow(
        account_id="ACC-0001",
        loan_vnd=340_000_000,
        market_collateral_now_vnd=1_000_000_000,
        approved_collateral_now_vnd=500_000_000,
        approved_collateral_stress_vnd=450_000_000,
        ltv_now=0.68,
        ltv_stress=0.75555556,
        market_ltv_now=0.34,
        market_ltv_stress=0.37777778,
        status_now="OK",
        status_stress="MARGIN_CALL",
        shortfall_vnd=25_000_000,
        newly_crossing=True,
        zero_capacity=False,
        data_quality="OK",
        missing_tickers=[],
    )
    assert row.shortfall_vnd == 25_000_000

    with pytest.raises(ValueError):
        CallRow(
            account_id="ACC-0001",
            loan_vnd=340_000_000.5,  # type: ignore[arg-type]
            market_collateral_now_vnd=1_000_000_000,
            approved_collateral_now_vnd=500_000_000,
            approved_collateral_stress_vnd=450_000_000,
            ltv_now=0.68,
            ltv_stress=0.75,
            market_ltv_now=0.34,
            market_ltv_stress=0.37,
            status_now="OK",
            status_stress="MARGIN_CALL",
            shortfall_vnd=25_000_000,
            newly_crossing=True,
            zero_capacity=False,
            data_quality="OK",
            missing_tickers=[],
        )

    with pytest.raises(ValueError):
        CallRow(
            account_id="ACC-0001",
            loan_vnd=340_000_000,
            market_collateral_now_vnd=1_000_000_000,
            approved_collateral_now_vnd=500_000_000,
            approved_collateral_stress_vnd=450_000_000,
            ltv_now=float("inf"),
            ltv_stress=None,
            market_ltv_now=0.34,
            market_ltv_stress=0.37,
            status_now="OK",
            status_stress="FORCE_SELL",
            shortfall_vnd=25_000_000,
            newly_crossing=True,
            zero_capacity=True,
            data_quality="OK",
            missing_tickers=[],
        )


def test_contracts_domain_invariants_and_state_rules() -> None:
    now = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
    ws_id = uuid.uuid4()
    other_ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    policy_id = uuid.uuid4()
    run_id = uuid.uuid4()
    proposal_id = uuid.uuid4()

    # System workspace cannot be retired.
    with pytest.raises(ValueError, match="system"):
        Workspace(id=ws_id, kind=WorkspaceKind.SYSTEM, created_at=now, retired_at=now, generation=1)

    # Override decision requires non-whitespace reason.
    with pytest.raises(ValueError, match="reason"):
        Decision(
            workspace_id=ws_id,
            id=uuid.uuid4(),
            proposal_id=proposal_id,
            proposal_revision=1,
            maker_id=maker_id,
            action=DecisionAction.OVERRIDE,
            ratio_pct=Decimal("30"),
            reason="   ",
            created_at=now,
        )

    valid_override = Decision(
        workspace_id=ws_id,
        id=uuid.uuid4(),
        proposal_id=proposal_id,
        proposal_revision=1,
        maker_id=maker_id,
        action=DecisionAction.OVERRIDE,
        ratio_pct=Decimal("30"),
        reason="liquidity cut",
        created_at=now,
    )
    assert valid_override.reason == "liquidity cut"

    # Maker cannot check their own batch.
    with pytest.raises(ValueError, match="checker_id"):
        Batch(
            workspace_id=ws_id,
            id=uuid.uuid4(),
            maker_id=maker_id,
            base_policy_id=policy_id,
            run_id=run_id,
            revision=1,
            status=BatchStatus.APPROVED,
            checker_id=maker_id,
            checker_reason="self",
            created_at=now,
        )

    ok_batch = Batch(
        workspace_id=ws_id,
        id=uuid.uuid4(),
        maker_id=maker_id,
        base_policy_id=policy_id,
        run_id=run_id,
        revision=1,
        status=BatchStatus.APPROVED,
        checker_id=checker_id,
        checker_reason="approved",
        created_at=now,
    )
    assert ok_batch.checker_id == checker_id

    # PolicySnapshot enforces workspace_id and policy_id match on every item.
    version = PolicyVersion(
        workspace_id=ws_id,
        id=policy_id,
        version=1,
        as_of=date(2026, 12, 11),
        approved_by=None,
        approved_at=now,
        source_kind=PolicySourceKind.BOOTSTRAP,
    )
    with pytest.raises(ValueError, match="workspace_id"):
        PolicySnapshot(
            version=version,
            items=(
                PolicyItem(
                    workspace_id=other_ws_id,
                    policy_id=policy_id,
                    exchange="HNX",
                    ticker="HBS",
                    ratio_pct=Decimal("0"),
                ),
            ),
        )

    # LoanBook only accepts synthetic in Phase 3.
    with pytest.raises(ValueError):
        LoanBook(
            workspace_id=ws_id,
            id=uuid.uuid4(),
            as_of=date(2026, 12, 11),
            source_kind="uploaded",  # type: ignore[arg-type]
            seed=42,
            accounts=[],
            content_hash="abc123",
        )

    # ExportArtifact package_kind / batch_id consistency.
    with pytest.raises(ValueError):
        ExportArtifact(
            workspace_id=ws_id,
            id=uuid.uuid4(),
            package_kind=ExportPackageKind.APPROVED_BATCH,
            batch_id=None,
            policy_id=policy_id,
            call_snapshot_id=uuid.uuid4(),
            schema_version="desk-export/1",
            files={"manifest.json": b"{}"},
            manifest={},
            created_at=now,
        )

    # State transitions.
    assert can_transition_proposal(ProposalStatus.PROPOSED, ProposalStatus.DECIDED)
    assert can_transition_proposal(ProposalStatus.DECIDED, ProposalStatus.SUBMITTED)
    assert can_transition_proposal(ProposalStatus.SUBMITTED, ProposalStatus.APPROVED)
    assert can_transition_proposal(ProposalStatus.SUBMITTED, ProposalStatus.REJECTED)
    assert can_transition_proposal(ProposalStatus.APPROVED, ProposalStatus.EXPORTED)
    assert can_transition_proposal(ProposalStatus.PROPOSED, ProposalStatus.SUPERSEDED)
    assert not can_transition_proposal(ProposalStatus.PROPOSED, ProposalStatus.APPROVED)
    assert not can_transition_proposal(ProposalStatus.SUPERSEDED, ProposalStatus.DECIDED)

    assert can_transition_batch(BatchStatus.DRAFT, BatchStatus.SUBMITTED)
    assert can_transition_batch(BatchStatus.SUBMITTED, BatchStatus.APPROVED)
    assert can_transition_batch(BatchStatus.SUBMITTED, BatchStatus.REJECTED)
    assert can_transition_batch(BatchStatus.APPROVED, BatchStatus.EXPORTED)
    assert not can_transition_batch(BatchStatus.DRAFT, BatchStatus.APPROVED)
    assert not can_transition_batch(BatchStatus.REJECTED, BatchStatus.EXPORTED)

    assert can_export_batch(BatchStatus.APPROVED, PolicySourceKind.APPROVED_BATCH)
    assert not can_export_batch(BatchStatus.SUBMITTED, PolicySourceKind.APPROVED_BATCH)
    assert not can_export_batch(BatchStatus.APPROVED, PolicySourceKind.BOOTSTRAP)

    # AuditEvent accepts valid actor roles and rejects naive timestamps.
    ev = AuditEvent(
        workspace_id=ws_id,
        event_id=uuid.uuid4(),
        entity_type="proposal",
        entity_id=proposal_id,
        action="decision_override",
        actor_id=maker_id,
        actor_role=AuditActorRole.MAKER,
        before_state={"ratio_pct": "40"},
        after_state={"ratio_pct": "30"},
        reason="liquidity cut",
        request_id=uuid.uuid4(),
        created_at=now,
    )
    assert ev.actor_role == AuditActorRole.MAKER
    assert DeskRole.MAKER.value == "maker"
    assert LoanBookSourceKind.SYNTHETIC.value == "synthetic"
    assert ProposalAction.REMOVE.value == "remove"

    prop = Proposal(
        workspace_id=ws_id,
        id=proposal_id,
        ticker="HBS",
        exchange="HNX",
        as_of=date(2026, 12, 11),
        revision=1,
        base_policy_id=policy_id,
        run_id=run_id,
        action=ProposalAction.REMOVE,
        current_ratio_pct=Decimal("40"),
        proposed_ratio_pct=Decimal("0"),
        p_ineligible_next=None,
        reasons=[{"code": "regulatory"}],
        status=ProposalStatus.PROPOSED,
    )
    assert prop.p_ineligible_next is None


# ---------------------------------------------------------------------------
# 2. Pure-Python DeskRepository tests (allowlists, headers, pagination, no DML)
# ---------------------------------------------------------------------------
def test_repository_allowlists_headers_and_pagination() -> None:
    assert set(DESK_TABLES) == set(ALLOWED_TABLES)
    assert "desk_append_audit" not in ALLOWED_RPCS
    assert "desk_purge_retired_demo" not in ALLOWED_RPCS
    assert "desk_rotate_demo" not in ALLOWED_RPCS

    ws_id = uuid.uuid4()
    row1 = {"workspace_id": str(ws_id), "event_id": str(uuid.uuid4()), "created_at": "2026-12-13T10:02:00Z"}
    row2 = {"workspace_id": str(ws_id), "event_id": str(uuid.uuid4()), "created_at": "2026-12-13T10:01:00Z"}
    row3 = {"workspace_id": str(ws_id), "event_id": str(uuid.uuid4()), "created_at": "2026-12-13T10:00:00Z"}

    # New-style sb_secret_ key goes in apikey only (no Authorization header) and strips Prefer upsert header.
    sess = _RecordingSession(
        [
            _FakeResponse(200, {"status": "ok"}),
            _FakeResponse(200, [row1, row2, row3]),
            _FakeResponse(200, [row3]),
        ]
    )
    repo = DeskRepository(
        supabase_url="https://example.supabase.co",
        service_key="sb_secret_example",
        session=sess,
    )

    # No direct REST write helpers exist on DeskRepository.
    for forbidden_method in ("insert", "upsert", "update", "delete", "patch"):
        assert not hasattr(repo, forbidden_method)

    # Allowlisted RPC succeeds and serializes UUID/Decimal safely.
    res = repo.rpc("desk_transition", {"p_workspace_id": ws_id, "ratio_pct": Decimal("30.00")})
    assert res == {"status": "ok"}
    rpc_call = sess.calls[0]
    assert rpc_call["method"] == "POST"
    assert rpc_call["url"] == "https://example.supabase.co/rest/v1/rpc/desk_transition"
    assert rpc_call["headers"]["apikey"] == "sb_secret_example"
    assert "Authorization" not in rpc_call["headers"]
    assert "Prefer" not in rpc_call["headers"]
    assert rpc_call["json"] == {"p_workspace_id": str(ws_id), "ratio_pct": "30.00"}

    # Disallowed RPCs are rejected before any network call.
    for bad_rpc in ("desk_append_audit", "desk_purge_retired_demo", "pg_sleep", "../rest"):
        with pytest.raises(ValueError, match="allowlisted"):
            repo.rpc(bad_rpc, {})

    # Pagination scopes by workspace_id, requests limit+1, and emits opaque cursor.
    page1 = repo.page("audit_log", ws_id, cursor=None, limit=2)
    assert len(page1["items"]) == 2
    assert page1["items"] == [row1, row2]
    assert page1["next_cursor"] is not None
    assert page1["workspace_id"] == str(ws_id)
    assert decode_cursor(page1["next_cursor"]) == {
        "created_at": row2["created_at"],
        "event_id": row2["event_id"],
    }
    p1_call = sess.calls[1]
    assert p1_call["method"] == "GET"
    assert p1_call["url"] == "https://example.supabase.co/rest/v1/audit_log"
    assert p1_call["params"]["workspace_id"] == f"eq.{ws_id}"
    assert p1_call["params"]["limit"] == "3"

    # Second page uses cursor keyset filter.
    page2 = repo.page("audit_log", ws_id, cursor=page1["next_cursor"], limit=2)
    assert page2["items"] == [row3]
    assert page2["next_cursor"] is None
    assert "or" in sess.calls[2]["params"]

    # Disallowed tables, audit partition names, and out-of-range limits fail fast.
    for bad_table in ("margin_risk_scorecard", f"audit_log_ws_{ws_id.hex}", "pg_roles", "proposals;drop"):
        with pytest.raises(ValueError, match="allowlisted"):
            repo.page(bad_table, ws_id, cursor=None, limit=10)
    with pytest.raises(ValueError, match="limit"):
        repo.page("proposals", ws_id, cursor=None, limit=0)
    with pytest.raises(ValueError, match="limit"):
        repo.page("proposals", ws_id, cursor=None, limit=201)

    # Legacy JWT key includes Authorization Bearer header and errors never leak secrets.
    err_sess = _RecordingSession([_FakeResponse(403, {"code": "42501", "message": "permission denied"})])
    legacy_repo = DeskRepository(
        supabase_url="https://example.supabase.co",
        service_key="eyJhbGciOiJIUzI1NiJ9.legacy.test",
        session=err_sess,
    )
    with pytest.raises(DeskRepositoryError) as exc_info:
        legacy_repo.page("proposals", ws_id, cursor=None, limit=10)
    assert exc_info.value.status_code == 403
    assert "eyJhbGciOiJIUzI1NiJ9" not in str(exc_info.value)
    assert err_sess.calls[0]["headers"]["Authorization"] == "Bearer eyJhbGciOiJIUzI1NiJ9.legacy.test"


# ---------------------------------------------------------------------------
# 3. Pure-Python migration / schema bootstrap parity & CI wiring tests
# ---------------------------------------------------------------------------
def test_migration_file_matches_schema_bootstrap_and_has_no_bypass() -> None:
    assert MIGRATION_SQL_PATH.is_file(), f"Missing {MIGRATION_SQL_PATH}"
    migration_paths = desk_migration_paths()
    schema = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Exact DDL parity: every idempotent migration must be embedded verbatim in supabase/schema.sql.
    combined_migrations: list[str] = []
    for path in migration_paths:
        migration = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
        assert migration in schema, f"supabase/schema.sql must contain exact DDL from {path.name}"
        combined_migrations.append(migration)

    lower = re.sub(r"\s+", " ", "\n".join(combined_migrations).lower())
    for table in DESK_TABLES:
        assert f"create table if not exists public.{table}" in lower, table
        assert f"alter table public.{table} enable row level security" in lower, table
        assert f"alter table public.{table} owner to desk_owner" in lower, table

    assert "desk_reject_mutation()" in lower
    assert "desk_append_audit(" in lower
    assert "errcode = '55000'" in lower
    assert "partition by list (workspace_id)" in lower
    assert "set search_path = pg_catalog, public" in lower
    assert "current_setting(" not in lower, "Triggers must never support a session bypass flag"
    assert "session_replication_role" not in lower


def test_disposable_db_guard_rejects_supabase_hosts() -> None:
    from tests.desk.conftest import _assert_disposable_postgres_url

    with pytest.raises(RuntimeError, match="Supabase"):
        _assert_disposable_postgres_url("postgresql://postgres@db.exampleproject.supabase.co:5432/postgres")
    with pytest.raises(RuntimeError, match="Supabase"):
        _assert_disposable_postgres_url("postgresql://postgres@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres")
    assert (
        _assert_disposable_postgres_url("postgresql://postgres@127.0.0.1:5432/postgres")
        == "postgresql://postgres@127.0.0.1:5432/postgres"
    )


def test_ci_workflow_has_postgres_desk_job() -> None:
    import yaml

    ci_path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
    wf = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    pg_jobs = [
        job
        for job in (wf.get("jobs") or {}).values()
        if any(
            str(svc.get("image", "")).startswith("postgres:16")
            for svc in (job.get("services") or {}).values()
        )
    ]
    assert pg_jobs, "CI must include a postgres:16 service job running tests/desk"
    runs = "\n".join(str(step.get("run", "")) for step in pg_jobs[0].get("steps", []))
    assert "DESK_TEST_DATABASE_URL" in runs
    assert "tests/desk" in runs


# ---------------------------------------------------------------------------
# 4. PostgreSQL-backed security, immutability, FK, uniqueness & parity tests
# ---------------------------------------------------------------------------
def _seed_workspace_and_audit(conn) -> tuple[uuid.UUID, uuid.UUID, str]:
    ws_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    entity_id = uuid.uuid4()
    req_id = uuid.uuid4()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.workspaces (id, kind, generation)
            VALUES (%s, 'demo', 1)
            """,
            (ws_id,),
        )
        cur.execute(
            """
            SELECT public.desk_append_audit(
                %s,
                jsonb_build_object(
                    'entity_type', 'proposal',
                    'entity_id', %s::text,
                    'action', 'decision_override',
                    'actor_id', %s::text,
                    'actor_role', 'maker',
                    'before_state', jsonb_build_object('ratio_pct', 40),
                    'after_state', jsonb_build_object('ratio_pct', 30),
                    'reason', 'liquidity cut',
                    'request_id', %s::text
                )
            )
            """,
            (ws_id, str(entity_id), str(actor_id), str(req_id)),
        )
        event_id = cur.fetchone()[0]
    partition_name = f"audit_log_ws_{ws_id.hex}"
    return ws_id, event_id, partition_name


def test_audit_dml_and_browser_table_access_denied(desk_pg_db: str) -> None:
    """Review Focus #4: real DB roles cannot bypass RLS/grants or mutate/truncate audit rows."""
    import psycopg
    from psycopg import errors, sql

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        ws_id, event_id, partition_name = _seed_workspace_and_audit(conn)
        conn.commit()

        # 1. anon and authenticated SELECT / INSERT fail on every desk table and direct audit partition.
        for role in ("anon", "authenticated"):
            for table in DESK_TABLES:
                with pytest.raises(errors.InsufficientPrivilege):
                    with conn.transaction():
                        with conn.cursor() as cur:
                            cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                            cur.execute(sql.SQL("SELECT 1 FROM public.{} LIMIT 1").format(sql.Identifier(table)))
                with pytest.raises(errors.InsufficientPrivilege):
                    with conn.transaction():
                        with conn.cursor() as cur:
                            cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                            cur.execute(
                                sql.SQL("INSERT INTO public.{} DEFAULT VALUES").format(sql.Identifier(table))
                            )
            # Direct audit partition access denied for browser roles.
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                        cur.execute(
                            sql.SQL("SELECT 1 FROM public.{} LIMIT 1").format(sql.Identifier(partition_name))
                        )
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                        cur.execute(
                            sql.SQL("INSERT INTO public.{} DEFAULT VALUES").format(sql.Identifier(partition_name))
                        )

        # 2. service_role can SELECT public.audit_log, but INSERT/UPDATE/DELETE/TRUNCATE fail.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT reason FROM public.audit_log WHERE workspace_id = %s AND event_id = %s",
                    (ws_id, event_id),
                )
                assert cur.fetchone() == ("liquidity cut",)

        audit_dml_statements = (
            sql.SQL(
                "INSERT INTO public.audit_log "
                "(workspace_id, entity_type, entity_id, action, actor_id, actor_role, reason, request_id) "
                "VALUES ({}, 'proposal', gen_random_uuid(), 'forged', gen_random_uuid(), 'checker', 'fake', gen_random_uuid())"
            ).format(sql.Literal(str(ws_id))),
            sql.SQL("UPDATE public.audit_log SET reason = 'tampered' WHERE workspace_id = {}").format(
                sql.Literal(str(ws_id))
            ),
            sql.SQL("DELETE FROM public.audit_log WHERE workspace_id = {}").format(sql.Literal(str(ws_id))),
            sql.SQL("TRUNCATE public.audit_log"),
            # Direct partition access must fail for service_role as well.
            sql.SQL("SELECT 1 FROM public.{} LIMIT 1").format(sql.Identifier(partition_name)),
            sql.SQL("UPDATE public.{} SET reason = 'tampered'").format(sql.Identifier(partition_name)),
            sql.SQL("DELETE FROM public.{}").format(sql.Identifier(partition_name)),
            sql.SQL("TRUNCATE public.{}").format(sql.Identifier(partition_name)),
            # Direct workflow DML is also denied for service_role.
            sql.SQL("INSERT INTO public.workspaces (id, kind, generation) VALUES (gen_random_uuid(), 'demo', 99)"),
            # Direct audit helper execution is denied for service_role (prevents forging checker events).
            sql.SQL("SELECT public.desk_append_audit({}, '{{}}'::jsonb)").format(sql.Literal(str(ws_id))),
        )
        for stmt in audit_dml_statements:
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL ROLE service_role")
                        cur.execute(stmt)

        # 3. Privileged trigger test: UPDATE, DELETE, and TRUNCATE raise SQLSTATE 55000 on parent & partition.
        privileged_statements = (
            sql.SQL("UPDATE public.audit_log SET reason = 'tampered' WHERE workspace_id = {} AND event_id = {}").format(
                sql.Literal(str(ws_id)), sql.Literal(str(event_id))
            ),
            sql.SQL("DELETE FROM public.audit_log WHERE workspace_id = {} AND event_id = {}").format(
                sql.Literal(str(ws_id)), sql.Literal(str(event_id))
            ),
            sql.SQL("TRUNCATE public.audit_log"),
            sql.SQL("UPDATE public.{} SET reason = 'tampered'").format(sql.Identifier(partition_name)),
            sql.SQL("DELETE FROM public.{}").format(sql.Identifier(partition_name)),
            sql.SQL("TRUNCATE public.{}").format(sql.Identifier(partition_name)),
        )
        for stmt in privileged_statements:
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_info:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(stmt)
            assert exc_info.value.sqlstate == "55000"

        # Original audit row remains intact with reason 'liquidity cut'.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT reason FROM public.audit_log WHERE workspace_id = %s AND event_id = %s",
                (ws_id, event_id),
            )
            assert cur.fetchone() == ("liquidity cut",)


def test_workspace_fk_and_open_proposal_unique(desk_pg_db: str) -> None:
    """Composite workspace FKs reject cross-workspace joins; active proposal uniqueness preserves history."""
    import psycopg
    from psycopg import errors

    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    run_a = uuid.uuid4()
    run_b = uuid.uuid4()
    pol_a = uuid.uuid4()
    pol_b = uuid.uuid4()
    maker_id = uuid.uuid4()
    prop_rev1 = uuid.uuid4()
    prop_rev2 = uuid.uuid4()
    prop_rev3 = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (ws_a,))
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (ws_b,))

            # Only one system workspace and one active demo workspace allowed.
            with pytest.raises(errors.UniqueViolation):
                with conn.transaction():
                    cur.execute(
                        "INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 2)",
                        (uuid.uuid4(),),
                    )
            with pytest.raises(errors.UniqueViolation):
                with conn.transaction():
                    cur.execute(
                        "INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 2)",
                        (uuid.uuid4(),),
                    )

            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, '2026-12-10', 'hash-a', '{}'::jsonb, 'ohlcv_live', 'v1', 'cfg-1'),
                    (%s, %s, '2026-12-10', 'hash-b', '{}'::jsonb, 'ohlcv_live', 'v1', 'cfg-1')
                """,
                (ws_a, run_a, ws_b, run_b),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, as_of, source_kind)
                VALUES
                    (%s, %s, 1, '2026-12-10', 'bootstrap'),
                    (%s, %s, 1, '2026-12-10', 'bootstrap')
                """,
                (ws_a, pol_a, ws_b, pol_b),
            )

            # Insert active HBS proposal rev 1 in ws_a.
            cur.execute(
                """
                INSERT INTO public.proposals
                    (workspace_id, id, ticker, exchange, as_of, revision, base_policy_id, run_id,
                     action, current_ratio_pct, proposed_ratio_pct, reasons, status)
                VALUES
                    (%s, %s, 'HBS', 'HNX', '2026-12-10', 1, %s, %s,
                     'remove', 40, 0, '[{"code":"regulatory"}]'::jsonb, 'proposed')
                """,
                (ws_a, prop_rev1, pol_a, run_a),
            )

            # Cross-workspace decision referencing ws_a's proposal from ws_b MUST fail FK.
            with pytest.raises(errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        """
                        INSERT INTO public.decisions
                            (workspace_id, id, proposal_id, proposal_revision, maker_id, action, ratio_pct, reason)
                        VALUES
                            (%s, %s, %s, 1, %s, 'approve', 0, NULL)
                        """,
                        (ws_b, uuid.uuid4(), prop_rev1, maker_id),
                    )

            # Second active HBS proposal in ws_a MUST fail partial unique index.
            for active_status in ("proposed", "decided", "submitted"):
                with pytest.raises(errors.UniqueViolation):
                    with conn.transaction():
                        cur.execute(
                            """
                            INSERT INTO public.proposals
                                (workspace_id, id, ticker, exchange, as_of, revision, base_policy_id, run_id,
                                 action, current_ratio_pct, proposed_ratio_pct, reasons, status)
                            VALUES
                                (%s, %s, 'HBS', 'HNX', '2026-12-11', 2, %s, %s,
                                 'remove', 40, 0, '[{"code":"regulatory"}]'::jsonb, %s)
                            """,
                            (ws_a, uuid.uuid4(), pol_a, run_a, active_status),
                        )

            # Valid decision on rev 1, then supersede rev 1 -> rev 2 -> rev 3 (active).
            cur.execute(
                """
                INSERT INTO public.decisions
                    (workspace_id, id, proposal_id, proposal_revision, maker_id, action, ratio_pct, reason)
                VALUES
                    (%s, %s, %s, 1, %s, 'override', 30, 'liquidity cut')
                """,
                (ws_a, uuid.uuid4(), prop_rev1, maker_id),
            )
            cur.execute(
                "UPDATE public.proposals SET status = 'superseded', superseded_at = now() "
                "WHERE workspace_id = %s AND id = %s",
                (ws_a, prop_rev1),
            )
            cur.execute(
                """
                INSERT INTO public.proposals
                    (workspace_id, id, ticker, exchange, as_of, revision, supersedes_id, base_policy_id, run_id,
                     action, current_ratio_pct, proposed_ratio_pct, reasons, status, superseded_at)
                VALUES
                    (%s, %s, 'HBS', 'HNX', '2026-12-11', 2, %s, %s, %s,
                     'remove', 40, 0, '[{"code":"regulatory","rev":2}]'::jsonb, 'superseded', now())
                """,
                (ws_a, prop_rev2, prop_rev1, pol_a, run_a),
            )
            cur.execute(
                """
                INSERT INTO public.proposals
                    (workspace_id, id, ticker, exchange, as_of, revision, supersedes_id, base_policy_id, run_id,
                     action, current_ratio_pct, proposed_ratio_pct, reasons, status)
                VALUES
                    (%s, %s, 'HBS', 'HNX', '2026-12-12', 3, %s, %s, %s,
                     'remove', 40, 0, '[{"code":"regulatory","rev":3}]'::jsonb, 'proposed')
                """,
                (ws_a, prop_rev3, prop_rev2, pol_a, run_a),
            )

            # Two historical superseded revisions + 1 active revision remain readable.
            cur.execute(
                """
                SELECT revision, status, supersedes_id
                FROM public.proposals
                WHERE workspace_id = %s AND ticker = 'HBS'
                ORDER BY revision ASC
                """,
                (ws_a,),
            )
            rows = cur.fetchall()
            assert rows == [
                (1, "superseded", None),
                (2, "superseded", prop_rev1),
                (3, "proposed", prop_rev2),
            ]

            # Immutable snapshot tables reject UPDATE with SQLSTATE 55000.
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_info:
                with conn.transaction():
                    cur.execute(
                        "UPDATE public.decisions SET reason = 'edited' WHERE workspace_id = %s",
                        (ws_a,),
                    )
            assert exc_info.value.sqlstate == "55000"

        conn.commit()


def test_migration_and_schema_bootstrap_postgres_parity(desk_pg_admin_url: str) -> None:
    """Apply complete migration chain twice on DB1 and schema.sql twice on DB2; assert identical desk metadata."""
    import psycopg

    all_desk_tables = list(DESK_TABLES) + ["desk_transition_idempotency", "desk_rate_limits"]
    db1_name, db1_url = create_disposable_database(desk_pg_admin_url)
    db2_name, db2_url = create_disposable_database(desk_pg_admin_url)

    def _introspect_desk(db_url: str) -> dict[str, Any]:
        with psycopg.connect(db_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT table_name, column_name, data_type, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = ANY(%s)
                    ORDER BY table_name, ordinal_position
                    """,
                    (all_desk_tables,),
                )
                columns = cur.fetchall()

                cur.execute(
                    """
                    SELECT c.relname, c.relrowsecurity, pg_get_userbyid(c.relowner)
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = ANY(%s)
                    ORDER BY c.relname
                    """,
                    (all_desk_tables,),
                )
                tables = cur.fetchall()

                cur.execute(
                    """
                    SELECT p.proname, pg_get_function_identity_arguments(p.oid),
                           p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'public' AND p.proname LIKE 'desk_%'
                    ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)
                    """
                )
                functions = cur.fetchall()

                cur.execute(
                    """
                    SELECT c.relname, t.tgname
                    FROM pg_trigger t
                    JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = ANY(%s) AND NOT t.tgisinternal
                    ORDER BY c.relname, t.tgname
                    """,
                    (all_desk_tables,),
                )
                triggers = cur.fetchall()
        return {"columns": columns, "tables": tables, "functions": functions, "triggers": triggers}

    try:
        migration_paths = desk_migration_paths()
        schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")

        with psycopg.connect(db1_url, autocommit=True) as c1:
            for _ in range(2):
                for path in migration_paths:
                    c1.execute(path.read_text(encoding="utf-8"))

        with psycopg.connect(db2_url, autocommit=True) as c2:
            c2.execute(schema_sql)
            c2.execute(schema_sql)  # idempotent re-run

        meta1 = _introspect_desk(db1_url)
        meta2 = _introspect_desk(db2_url)
        assert meta1 == meta2

        # Every desk table has RLS enabled and is owned by non-login desk_owner.
        assert len(meta1["tables"]) == len(all_desk_tables)
        for relname, rls_enabled, owner in meta1["tables"]:
            assert rls_enabled is True, f"RLS disabled on {relname}"
            assert owner == "desk_owner", f"Unexpected owner {owner} on {relname}"

        # Every desk_* security-definer function uses locked search_path and desk_owner.
        assert meta1["functions"]
        for proname, _args, prosecdef, owner, proconfig in meta1["functions"]:
            assert prosecdef is True, f"{proname} must be SECURITY DEFINER"
            assert owner == "desk_owner", f"{proname} must be owned by desk_owner"
            assert proconfig and any("search_path=pg_catalog, public" in c for c in proconfig), (
                f"{proname} missing locked search_path: {proconfig}"
            )
    finally:
        drop_disposable_database(desk_pg_admin_url, db1_name)
        drop_disposable_database(desk_pg_admin_url, db2_name)
