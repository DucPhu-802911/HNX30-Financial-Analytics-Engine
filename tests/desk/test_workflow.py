"""Task 4 tests: maker/checker state machine, regulatory DB lock, races, atomicity, and idempotency."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
import threading
from typing import Any
import uuid

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.contracts import (
    DeskActor,
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    PolicyVersion,
    ProposalAction,
    TransitionCommand,
    TransitionKind,
)
from risk.desk.proposals import build_proposals, load_desk_workflow_config
from risk.desk.repository import DeskRepositoryError
from risk.desk.workflow import (
    DeskConflictError,
    DeskForbiddenError,
    DeskNotFoundError,
    DeskServiceUnavailableError,
    DeskValidationError,
    DeskWorkflow,
)
from tests.desk.conftest import (
    MIGRATION_SQL_PATH,
    SCHEMA_SQL_PATH,
    TRANSITIONS_MIGRATION_SQL_PATH,
    create_disposable_database,
    desk_migration_paths,
    drop_disposable_database,
)


def test_task4_has_an_additive_migration():
    path = REPO_ROOT / "supabase/migrations/20261214_desk_transitions.sql"
    assert path.is_file(), "Task 4 must ship separately from the merged Task 1/2 migration"
    assert "create or replace function public.desk_transition(" in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Pure-Python workflow contract, guardrails & SQL parity tests (always run)
# ---------------------------------------------------------------------------
class _StubRpcRepo:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        self.calls.append((name, params))
        return self._handler(name, params)


def test_workflow_local_role_validation_and_error_mapping() -> None:
    ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    prop_id = uuid.uuid4()
    batch_id = uuid.uuid4()

    visitor = DeskActor(user_id=None, role="visitor", workspace_id=ws_id, authenticated=False)
    maker = DeskActor(user_id=maker_id, role="maker", workspace_id=ws_id, authenticated=True)
    checker = DeskActor(user_id=checker_id, role="checker", workspace_id=ws_id, authenticated=True)

    repo = _StubRpcRepo(lambda _name, _params: {})
    wf = DeskWorkflow(repo)

    # Visitor cannot write.
    with pytest.raises(DeskForbiddenError) as exc_v:
        wf.transition(
            visitor,
            TransitionCommand(
                kind=TransitionKind.DECIDE_PROPOSAL,
                entity_id=prop_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
                payload={"action": "approve"},
            ),
        )
    assert exc_v.value.status_code == 403
    assert not repo.calls

    # Maker cannot execute checker action.
    with pytest.raises(DeskForbiddenError) as exc_mc:
        wf.transition(
            maker,
            TransitionCommand(
                kind=TransitionKind.REVIEW_BATCH,
                entity_id=batch_id,
                expected_revision=2,
                idempotency_key=uuid.uuid4(),
                payload={"action": "approve"},
            ),
        )
    assert exc_mc.value.status_code == 403
    assert not repo.calls

    # Checker cannot execute maker action.
    with pytest.raises(DeskForbiddenError) as exc_cm:
        wf.transition(
            checker,
            TransitionCommand(
                kind=TransitionKind.DECIDE_PROPOSAL,
                entity_id=prop_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
                payload={"action": "approve"},
            ),
        )
    assert exc_cm.value.status_code == 403
    assert not repo.calls

    # Whitespace-only override reason is rejected with 422 before hitting DB.
    with pytest.raises(DeskValidationError) as exc_reason:
        wf.transition(
            maker,
            TransitionCommand(
                kind=TransitionKind.DECIDE_PROPOSAL,
                entity_id=prop_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
                payload={"action": "override", "ratio_pct": Decimal("30"), "reason": "   "},
            ),
        )
    assert exc_reason.value.status_code == 422
    assert not repo.calls

    # Error mapping from PostgREST SQLSTATEs.
    active_ws = uuid.uuid4()
    cases = [
        (DeskRepositoryError("[DESK_FORBIDDEN] denied", status_code=400, code="42501"), DeskForbiddenError, 403),
        (DeskRepositoryError("[DESK_NOT_FOUND] missing", status_code=400, code="P0002"), DeskNotFoundError, 404),
        (
            DeskRepositoryError(
                "[DESK_CONFLICT] retired",
                status_code=400,
                code="55000",
                hint=f"active_workspace_id={active_ws}",
            ),
            DeskConflictError,
            409,
        ),
        (DeskRepositoryError("[DESK_VALIDATION] regulatory", status_code=400, code="22023"), DeskValidationError, 422),
        (DeskRepositoryError("upstream timeout", status_code=503, code=None), DeskServiceUnavailableError, 503),
    ]
    for err, expected_cls, expected_status in cases:
        def _raise(_name: str, _params: dict[str, Any], _e=err) -> Any:
            raise _e

        wf_err = DeskWorkflow(_StubRpcRepo(_raise))
        with pytest.raises(expected_cls) as exc_map:
            wf_err.transition(
                maker,
                TransitionCommand(
                    kind=TransitionKind.DECIDE_PROPOSAL,
                    entity_id=prop_id,
                    expected_revision=1,
                    idempotency_key=uuid.uuid4(),
                    payload={"action": "approve"},
                ),
            )
        assert exc_map.value.status_code == expected_status
        if expected_cls is DeskConflictError:
            assert exc_map.value.active_workspace_id == str(active_ws)


def test_desk_transition_sql_parity_and_security() -> None:
    schema = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    migration_paths = desk_migration_paths()
    assert TRANSITIONS_MIGRATION_SQL_PATH in migration_paths
    for path in migration_paths:
        migration_text = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
        assert migration_text in schema, f"supabase/schema.sql is missing verbatim DDL from {path.name}"

    transition_sql = TRANSITIONS_MIGRATION_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    for label, sql_text in (("20261214_desk_transitions.sql", transition_sql), ("schema.sql", schema)):
        lower = re.sub(r"\s+", " ", sql_text.lower())
        assert "create table if not exists public.desk_transition_idempotency" in lower, label
        assert "alter table public.desk_transition_idempotency owner to desk_owner" in lower, label
        assert "alter table public.desk_transition_idempotency enable row level security" in lower, label
        assert "revoke all on table public.desk_transition_idempotency from public, anon, authenticated, service_role" in lower, label
        assert "create trigger trg_desk_immutable_update before update or delete on public.desk_transition_idempotency" in lower, label
        assert "create or replace function public.desk_has_complete_evidence(" in lower, label
        assert "alter function public.desk_has_complete_evidence(numeric, jsonb) owner to desk_owner" in lower, label
        assert "revoke all on function public.desk_has_complete_evidence(numeric, jsonb) from public, anon, authenticated, service_role" in lower, label
        assert "not public.desk_has_complete_evidence(" in lower, label
        assert "create or replace function public.desk_transition(" in lower, label
        assert "alter function public.desk_transition(uuid, uuid, jsonb, uuid) owner to desk_owner" in lower, label
        assert "revoke all on function public.desk_transition(uuid, uuid, jsonb, uuid) from public, anon, authenticated" in lower, label
        assert "grant execute on function public.desk_transition(uuid, uuid, jsonb, uuid) to service_role" in lower, label
        assert "create or replace function public.desk_is_regulatory_ineligible(" in lower, label
        assert "alter function public.desk_is_regulatory_ineligible(uuid, text, jsonb, uuid) owner to desk_owner" in lower, label
        assert "create or replace function public.desk_read_calls(" in lower, label
        assert "alter function public.desk_read_calls(uuid, date, jsonb, integer) owner to desk_owner" in lower, label
        assert "revoke all on function public.desk_read_calls(uuid, date, jsonb, integer) from public, anon, authenticated" in lower, label
        assert "grant execute on function public.desk_read_calls(uuid, date, jsonb, integer) to service_role" in lower, label
        assert "create or replace function public.desk_audit_bootstrap()" in lower, label
        assert "alter function public.desk_audit_bootstrap() owner to desk_owner" in lower, label
        assert "revoke all on function public.desk_audit_bootstrap() from public, anon, authenticated, service_role" in lower, label
        assert "create trigger trg_desk_audit_bootstrap after insert on public.policy_versions" in lower, label
        assert "current_setting(" not in lower, label
        assert "session_replication_role" not in lower


def _build_evidence_regression_drafts(ws_id: uuid.UUID, pol_id: uuid.UUID):
    as_of = date(2026, 12, 10)
    tiers = pd.DataFrame(
        [
            {
                "as_of": as_of,
                "exchange": "HNX",
                "ticker": "MRE",
                "risk_score": np.nan,
                "adtv_20d_bn_vnd": np.nan,
                "risk_tier": None,
                "suggested_margin_ratio": np.nan,
                "tier_data_available": False,
            },
            {
                "as_of": as_of,
                "exchange": "HOSE",
                "ticker": "NOL",
                "risk_score": 45.0,
                "adtv_20d_bn_vnd": 20.0,
                "risk_tier": "B",
                "suggested_margin_ratio": 40,
                "tier_data_available": True,
            },
            {
                "as_of": as_of,
                "exchange": "HNX",
                "ticker": "NMS",
                "risk_score": 68.0,
                "adtv_20d_bn_vnd": 20.0,
                "risk_tier": "C",
                "suggested_margin_ratio": 30,
                "tier_data_available": True,
            },
            {
                "as_of": as_of,
                "exchange": "HNX",
                "ticker": "OKT",
                "risk_score": 45.0,
                "adtv_20d_bn_vnd": 20.0,
                "risk_tier": "B",
                "suggested_margin_ratio": 40,
                "tier_data_available": True,
            },
        ]
    )
    scores = pd.DataFrame(
        [
            {"ticker": "MRE", "exchange": "HNX", "p_ineligible_next": 0.65, "top_reasons": []},
            {"ticker": "NOL", "exchange": "HOSE", "p_ineligible_next": 0.65, "top_reasons": []},
            {"ticker": "OKT", "exchange": "HNX", "p_ineligible_next": 0.65, "top_reasons": []},
        ]
    )
    # Only HNX has verified full-list coverage; HOSE lacks full-list coverage.
    lists = pd.DataFrame(
        [
            {
                "announce_date": "2026-12-10",
                "effective_date": "2026-12-10",
                "exchange": "HNX",
                "ticker": "ZZZ",
                "list_type": "full_list",
                "reason_code": "loss_after_tax",
                "reason_text": "fixture",
                "source_url": "https://hnx.vn/list",
                "fetched_at": "2026-12-10T09:00:00Z",
                "parse_method": "xlsx",
            }
        ]
    )
    version = PolicyVersion(
        workspace_id=ws_id,
        id=pol_id,
        version=1,
        as_of=as_of,
        approved_by=None,
        approved_at=datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc),
        source_kind=PolicySourceKind.BOOTSTRAP,
    )
    policy = PolicySnapshot(
        version=version,
        items=(
            PolicyItem(workspace_id=ws_id, policy_id=pol_id, exchange="HNX", ticker="MRE", ratio_pct=Decimal("40")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_id, exchange="HOSE", ticker="NOL", ratio_pct=Decimal("40")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_id, exchange="HNX", ticker="NMS", ratio_pct=Decimal("40")),
            PolicyItem(workspace_id=ws_id, policy_id=pol_id, exchange="HNX", ticker="OKT", ratio_pct=Decimal("40")),
        ),
    )
    drafts = build_proposals(as_of, tiers, scores, lists, pd.DataFrame(), policy, load_desk_workflow_config())
    return {d.ticker: d for d in drafts}


def test_proposal_builder_emits_explicit_evidence_completeness() -> None:
    """Actual proposals with missing tier/list/model data must mark incomplete evidence explicitly."""
    by_tk = _build_evidence_regression_drafts(uuid.uuid4(), uuid.uuid4())

    # Exact review scenario: unavailable tier data, current ratio 40%, p=0.65 -> cut to 20%, incomplete evidence.
    mre = by_tk["MRE"]
    assert mre.action == ProposalAction.CUT_RATIO
    assert mre.current_ratio_pct == Decimal("40")
    assert mre.proposed_ratio_pct == Decimal("20")
    assert mre.p_ineligible_next == Decimal("0.65")
    mre_codes = {r.get("code") for r in mre.reasons}
    assert "model_cut_cap" in mre_codes
    assert "missing_tier_coverage" in mre_codes
    mre_cov = [r for r in mre.reasons if r.get("code") == "evidence_coverage"]
    assert mre_cov == [
        {
            "code": "evidence_coverage",
            "model_score": True,
            "tier_data": False,
            "official_list": True,
            "complete": False,
        }
    ]

    # Missing official list coverage on current ratio 40%, p=0.65.
    nol = by_tk["NOL"]
    assert any(r.get("code") == "missing_official_list_coverage" for r in nol.reasons)
    assert [r for r in nol.reasons if r.get("code") == "evidence_coverage"] == [
        {
            "code": "evidence_coverage",
            "model_score": True,
            "tier_data": True,
            "official_list": False,
            "complete": False,
        }
    ]

    # Missing model score on current ratio 40%, tier 30%.
    nms = by_tk["NMS"]
    assert nms.p_ineligible_next is None
    assert any(r.get("code") == "missing_model_score" for r in nms.reasons)
    assert [r for r in nms.reasons if r.get("code") == "evidence_coverage"] == [
        {
            "code": "evidence_coverage",
            "model_score": False,
            "tier_data": True,
            "official_list": True,
            "complete": False,
        }
    ]

    # Complete evidence explicitly marked complete=True with no missing_* codes.
    okt = by_tk["OKT"]
    assert not any(str(r.get("code", "")).startswith("missing_") for r in okt.reasons)
    assert [r for r in okt.reasons if r.get("code") == "evidence_coverage"] == [
        {
            "code": "evidence_coverage",
            "model_score": True,
            "tier_data": True,
            "official_list": True,
            "complete": True,
        }
    ]


# ---------------------------------------------------------------------------
# 2. PostgreSQL-backed helpers & transactional tests (CI with postgres:16)
# ---------------------------------------------------------------------------
def _seed_demo_workspace(conn, *, hbs_ratio=0) -> dict[str, Any]:
    """Seed one active demo workspace with maker, two checkers, bootstrap v1 policy, and Dec 10 run/proposals."""
    ws_id = uuid.uuid4()
    pol_v1 = uuid.uuid4()
    run_dec10 = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker1_id = uuid.uuid4()
    checker2_id = uuid.uuid4()

    dec10_rows = [
        {
            "ticker": "HBS",
            "exchange": "HNX",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_v1),
            "action": "remove",
            "current_ratio_pct": str(hbs_ratio),
            "proposed_ratio_pct": "0.00",
            "p_ineligible_next": None,
            "reasons": [
                {
                    "code": "regulatory",
                    "category": "regulatory",
                    "exchange": "HNX",
                    "announce_date": "2026-12-10",
                    "source_url": "https://hnx.vn/news/hbs-ineligible",
                }
            ],
        },
        {
            "ticker": "AAA",
            "exchange": "HOSE",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_v1),
            "action": "cut_ratio",
            "current_ratio_pct": "40.00",
            "proposed_ratio_pct": "20.00",
            "p_ineligible_next": "0.65000000",
            "reasons": [{"code": "model_cut_cap", "p_ineligible_next": "0.65"}],
        },
        {
            "ticker": "BBB",
            "exchange": "HOSE",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_v1),
            "action": "cut_ratio",
            "current_ratio_pct": "50.00",
            "proposed_ratio_pct": "30.00",
            "p_ineligible_next": "0.40000000",
            "reasons": [{"code": "tier_cut", "risk_tier": "C"}],
        },
    ]

    with conn.cursor() as cur:
        cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (ws_id,))
        cur.execute(
            """
            INSERT INTO public.workspace_members (workspace_id, user_id, role)
            VALUES (%s, %s, 'maker'), (%s, %s, 'checker'), (%s, %s, 'checker')
            """,
            (ws_id, maker_id, ws_id, checker1_id, ws_id, checker2_id),
        )
        cur.execute(
            """
            INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind)
            VALUES (%s, %s, 1, '2026-12-10', 'bootstrap')
            """,
            (ws_id, pol_v1),
        )
        cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (pol_v1, ws_id))
        cur.execute(
            """
            INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
            VALUES
                (%s, %s, 'HNX',  'HBS', %s),
                (%s, %s, 'HOSE', 'AAA', 40.00),
                (%s, %s, 'HOSE', 'BBB', 50.00)
            """,
            (ws_id, pol_v1, hbs_ratio, ws_id, pol_v1, ws_id, pol_v1),
        )
        cur.execute(
            """
            INSERT INTO public.desk_runs
                (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
            VALUES
                (%s, %s, '2026-12-10', 'hash-dec10', %s::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
            """,
            (ws_id, run_dec10, json.dumps({"official_ineligible": ["HBS"]})),
        )
    conn.commit()

    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                (ws_id, run_dec10, json.dumps(dec10_rows)),
            )

    with conn.cursor() as cur:
        cur.execute(
            "SELECT ticker, id, revision FROM public.proposals WHERE workspace_id = %s AND status = 'proposed'",
            (ws_id,),
        )
        proposals = {row[0]: {"id": row[1], "revision": row[2]} for row in cur.fetchall()}
    if not conn.autocommit:
        conn.commit()

    return {
        "ws_id": ws_id,
        "pol_v1": pol_v1,
        "run_dec10": run_dec10,
        "maker_id": maker_id,
        "checker1_id": checker1_id,
        "checker2_id": checker2_id,
        "proposals": proposals,
    }


def _call_transition(conn, ws_id: uuid.UUID, actor_id: uuid.UUID, command: dict[str, Any]) -> dict[str, Any]:
    from psycopg.pq import TransactionStatus

    # Ensure each RPC runs in a top-level transaction rather than a SAVEPOINT
    # inside an uncommitted read transaction (where SET LOCAL ROLE service_role
    # would persist after RELEASE SAVEPOINT and break subsequent owner fixtures).
    if not conn.autocommit and conn.info.transaction_status == TransactionStatus.INTRANS:
        conn.commit()
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (ws_id, actor_id, json.dumps(command), uuid.uuid4()),
            )
            result = cur.fetchone()[0]
            cur.execute("RESET ROLE")
            return result


def test_roles_override_reason_and_regulatory_lock(desk_pg_db: str) -> None:
    """Review Focus #1 + Task 4: DB boundary enforces roles, self-check, blank reason, and HBS regulatory lock."""
    import psycopg
    from psycopg import errors

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        env = _seed_demo_workspace(conn, hbs_ratio=40)
        ws_id = env["ws_id"]
        maker_id = env["maker_id"]
        checker1_id = env["checker1_id"]
        outsider_id = uuid.uuid4()
        hbs_id = env["proposals"]["HBS"]["id"]
        aaa_id = env["proposals"]["AAA"]["id"]

        # Browser roles cannot execute desk_transition or touch desk_transition_idempotency.
        for role in ("anon", "authenticated"):
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL ROLE {role}")
                        cur.execute(
                            "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                            (ws_id, maker_id, json.dumps({"kind": "decide_proposal"}), uuid.uuid4()),
                        )

        with pytest.raises(errors.InsufficientPrivilege):
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute("SELECT 1 FROM public.desk_transition_idempotency LIMIT 1")

        # Non-member / visitor write rejected with 42501.
        with pytest.raises(errors.InsufficientPrivilege):
            _call_transition(
                conn,
                ws_id,
                outsider_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(aaa_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Checker attempting maker action rejected with 42501.
        with pytest.raises(errors.InsufficientPrivilege):
            _call_transition(
                conn,
                ws_id,
                checker1_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(aaa_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Whitespace-only override reason rejected with 22023.
        with pytest.raises(errors.InvalidParameterValue):
            _call_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(aaa_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "override", "ratio_pct": "30.00", "reason": "  "},
                },
            )

        # Review Focus #1: HBS regulatory override to 20% rejected at direct RPC boundary with 22023.
        with pytest.raises(errors.InvalidParameterValue):
            _call_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(hbs_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "override", "ratio_pct": "20.00", "reason": "desk exception"},
                },
            )

        # Valid maker override 40% -> 30% with 'liquidity cut' succeeds and records actor/reason + audit.
        dec_res = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "decide_proposal",
                "entity_id": str(aaa_id),
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "override", "ratio_pct": "30.00", "reason": "liquidity cut"},
            },
        )
        assert dec_res["status_code"] == 201
        assert dec_res["entity"]["maker_id"] == str(maker_id)
        assert dec_res["entity"]["reason"] == "liquidity cut"
        assert Decimal(str(dec_res["entity"]["ratio_pct"])) == Decimal("30.00")

        # Create & submit batch.
        batch_res = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "create_batch",
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "decision_ids": [dec_res["entity"]["id"]],
                    "base_policy_id": str(env["pol_v1"]),
                    "run_id": str(env["run_dec10"]),
                },
            },
        )
        batch_id = batch_res["entity"]["id"]
        sub_res = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_batch",
                "entity_id": batch_id,
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        assert sub_res["entity"]["status"] == "submitted"
        assert sub_res["entity"]["revision"] == 2

        # Maker attempting checker review action rejected with 42501.
        with pytest.raises(errors.InsufficientPrivilege):
            _call_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "review_batch",
                    "entity_id": batch_id,
                    "expected_revision": 2,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Even if maker's workspace role were flipped to checker, self-check is STILL blocked (42501).
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.workspace_members SET role = 'checker' WHERE workspace_id = %s AND user_id = %s",
                (ws_id, maker_id),
            )
        conn.commit()
        with pytest.raises(errors.InsufficientPrivilege):
            _call_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "review_batch",
                    "entity_id": batch_id,
                    "expected_revision": 2,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Late-arriving regulatory evidence on AAA in a newer desk_run blocks approval with 22023.
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, '2026-12-11', 'hash-late-reg', %s::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_id, uuid.uuid4(), json.dumps({"official_ineligible": ["HBS", "AAA"]})),
            )
        conn.commit()
        with pytest.raises(errors.InvalidParameterValue):
            _call_transition(
                conn,
                ws_id,
                checker1_id,
                {
                    "kind": "review_batch",
                    "entity_id": batch_id,
                    "expected_revision": 2,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # System workspace write is always forbidden.
        sys_ws = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (sys_ws,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker')",
                (sys_ws, maker_id),
            )
        conn.commit()
        with pytest.raises(errors.InsufficientPrivilege):
            _call_transition(
                conn,
                sys_ws,
                maker_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(uuid.uuid4()),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )


def test_refresh_and_concurrent_approval_are_atomic(desk_pg_db: str) -> None:
    """Review Focus #2:
    - Dec 11 revision 2 supersedes Dec 10 revision 1; old maker/submit/check requests return conflict (55000).
    - Two concurrent checkers racing on revision 2 produce exactly one policy v2, one conflict, one approval event.
    - Injected audit-write failure rolls back all state changes atomically.
    - Two submitted batches based on v1 cannot both become children of v1 without refresh/review.
    """
    import psycopg
    from psycopg import errors

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        env = _seed_demo_workspace(conn)
        ws_id = env["ws_id"]
        pol_v1 = env["pol_v1"]
        run_dec10 = env["run_dec10"]
        maker_id = env["maker_id"]
        checker1_id = env["checker1_id"]
        checker2_id = env["checker2_id"]
        aaa_rev1_id = env["proposals"]["AAA"]["id"]
        bbb_rev1_id = env["proposals"]["BBB"]["id"]

        # Maker decides AAA rev 1 and submits batch_dec10.
        dec_aaa_r1 = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "decide_proposal",
                "entity_id": str(aaa_rev1_id),
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "override", "ratio_pct": "30.00", "reason": "initial cut"},
            },
        )
        batch_dec10 = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "create_batch",
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "decision_ids": [dec_aaa_r1["entity"]["id"]],
                    "base_policy_id": str(pol_v1),
                    "run_id": str(run_dec10),
                },
            },
        )
        batch_dec10_sub = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_batch",
                "entity_id": batch_dec10["entity"]["id"],
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        assert batch_dec10_sub["entity"]["revision"] == 2

        # Dec 11 refresh changes AAA evidence -> supersedes rev 1 -> creates rev 2, invalidates batch_dec10.
        run_dec11 = uuid.uuid4()
        dec11_rows = [
            {
                "ticker": "AAA",
                "exchange": "HOSE",
                "as_of": "2026-12-11",
                "base_policy_id": str(pol_v1),
                "action": "remove",
                "current_ratio_pct": "40.00",
                "proposed_ratio_pct": "0.00",
                "p_ineligible_next": "0.85000000",
                "reasons": [{"code": "model_remove", "p_ineligible_next": "0.85"}],
            },
            {
                "ticker": "BBB",
                "exchange": "HOSE",
                "as_of": "2026-12-11",
                "base_policy_id": str(pol_v1),
                "action": "cut_ratio",
                "current_ratio_pct": "50.00",
                "proposed_ratio_pct": "30.00",
                "p_ineligible_next": "0.40000000",
                "reasons": [{"code": "tier_cut", "risk_tier": "C"}],
            },
        ]
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, '2026-12-11', 'hash-dec11', %s::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_id, run_dec11, json.dumps({"official_ineligible": ["HBS"]})),
            )
        conn.commit()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                    (ws_id, run_dec11, json.dumps(dec11_rows)),
                )

        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, revision FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA' AND status = 'proposed'",
                (ws_id,),
            )
            aaa_rev2_id, aaa_rev2_num = cur.fetchone()
        assert aaa_rev2_num == 2

        # Old maker decision on superseded rev 1 -> conflict (55000).
        with pytest.raises(errors.ObjectNotInPrerequisiteState):
            _call_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(aaa_rev1_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Stale expected_revision=1 on rev 2 -> conflict (55000).
        with pytest.raises(errors.ObjectNotInPrerequisiteState):
            _call_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "decide_proposal",
                    "entity_id": str(aaa_rev2_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Old checker review on invalidated batch_dec10 -> conflict (55000).
        with pytest.raises(errors.ObjectNotInPrerequisiteState):
            _call_transition(
                conn,
                ws_id,
                checker1_id,
                {
                    "kind": "review_batch",
                    "entity_id": batch_dec10["entity"]["id"],
                    "expected_revision": 2,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Create TWO submitted batches on Dec 11 both based on v1:
        # batch_race (AAA rev 2) and batch_second_v1 (BBB rev 1 carried over to run_dec11).
        dec_aaa_r2 = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "decide_proposal",
                "entity_id": str(aaa_rev2_id),
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve"},
            },
        )
        batch_race = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "create_batch",
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "decision_ids": [dec_aaa_r2["entity"]["id"]],
                    "base_policy_id": str(pol_v1),
                    "run_id": str(run_dec11),
                },
            },
        )
        batch_race_sub = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_batch",
                "entity_id": batch_race["entity"]["id"],
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )

        dec_bbb = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "decide_proposal",
                "entity_id": str(bbb_rev1_id),
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve"},
            },
        )
        batch_second = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "create_batch",
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "decision_ids": [dec_bbb["entity"]["id"]],
                    "base_policy_id": str(pol_v1),
                    "run_id": str(run_dec11),
                },
            },
        )
        batch_second_sub = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_batch",
                "entity_id": batch_second["entity"]["id"],
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )

        # Inject audit-write failure BEFORE approval: verify zero state changes on rollback.
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE OR REPLACE FUNCTION public._test_fail_audit() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                  RAISE EXCEPTION 'injected audit write failure';
                END;
                $$;
                CREATE TRIGGER trg_test_fail_audit
                  BEFORE INSERT ON public.audit_log
                  FOR EACH ROW EXECUTE FUNCTION public._test_fail_audit();
                """
            )
        conn.commit()
        try:
            with pytest.raises(psycopg.Error, match="injected audit write failure"):
                _call_transition(
                    conn,
                    ws_id,
                    checker1_id,
                    {
                        "kind": "review_batch",
                        "entity_id": batch_race["entity"]["id"],
                        "expected_revision": batch_race_sub["entity"]["revision"],
                        "idempotency_key": str(uuid.uuid4()),
                        "payload": {"action": "approve"},
                    },
                )
        finally:
            with conn.cursor() as cur:
                cur.execute("DROP TRIGGER IF EXISTS trg_test_fail_audit ON public.audit_log")
                cur.execute("DROP FUNCTION IF EXISTS public._test_fail_audit()")
            conn.commit()

        with conn.cursor() as cur:
            cur.execute("SELECT status, revision FROM public.batches WHERE workspace_id = %s AND id = %s", (ws_id, batch_race["entity"]["id"]))
            assert cur.fetchone() == ("submitted", 2)
            cur.execute("SELECT count(*) FROM public.policy_versions WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT current_policy_id FROM public.workspaces WHERE id = %s", (ws_id,))
            assert cur.fetchone()[0] == pol_v1
            cur.execute("SELECT count(*) FROM public.desk_jobs WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == 0

        # Race TWO checkers concurrently on batch_race (revision 2).
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, Any]] = []
        lock = threading.Lock()

        def _worker(actor_uuid: uuid.UUID) -> None:
            with psycopg.connect(desk_pg_db, autocommit=False) as wconn:
                barrier.wait(timeout=10)
                try:
                    res = _call_transition(
                        wconn,
                        ws_id,
                        actor_uuid,
                        {
                            "kind": "review_batch",
                            "entity_id": batch_race["entity"]["id"],
                            "expected_revision": 2,
                            "idempotency_key": str(uuid.uuid4()),
                            "payload": {"action": "approve", "reason": "approved by checker"},
                        },
                    )
                    with lock:
                        outcomes.append(("ok", res))
                except errors.ObjectNotInPrerequisiteState as exc:
                    with lock:
                        outcomes.append(("conflict", exc.sqlstate))

        t1 = threading.Thread(target=_worker, args=(checker1_id,))
        t2 = threading.Thread(target=_worker, args=(checker2_id,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert sorted(k for k, _ in outcomes) == ["conflict", "ok"]
        ok_res = next(v for k, v in outcomes if k == "ok")
        assert ok_res["policy_version"]["version"] == 2
        assert ok_res["job_id"] is not None

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.policy_versions WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == 2
            cur.execute(
                "SELECT count(*) FROM public.audit_log WHERE workspace_id = %s AND action = 'batch_approved'",
                (ws_id,),
            )
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM public.desk_jobs WHERE workspace_id = %s AND kind = 'recompute_calls'", (ws_id,))
            assert cur.fetchone()[0] == 1

        # Second batch based on v1 CANNOT also become a child of v1 without refresh/review.
        with pytest.raises(errors.ObjectNotInPrerequisiteState):
            _call_transition(
                conn,
                ws_id,
                checker2_id,
                {
                    "kind": "review_batch",
                    "entity_id": batch_second["entity"]["id"],
                    "expected_revision": batch_second_sub["entity"]["revision"],
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )


def test_reject_resubmit_and_idempotency(desk_pg_db: str) -> None:
    """Rejection preserves v1/decisions; corrected work uses new proposal/batch; idempotency replays or 409s."""
    import psycopg
    from psycopg import errors

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        env = _seed_demo_workspace(conn)
        ws_id = env["ws_id"]
        pol_v1 = env["pol_v1"]
        run_dec10 = env["run_dec10"]
        maker_id = env["maker_id"]
        checker1_id = env["checker1_id"]
        aaa_id = env["proposals"]["AAA"]["id"]

        # Exact idempotency replay returns same result with zero extra rows/audit events.
        idem_key = str(uuid.uuid4())
        dec_cmd = {
            "kind": "decide_proposal",
            "entity_id": str(aaa_id),
            "expected_revision": 1,
            "idempotency_key": idem_key,
            "payload": {"action": "override", "ratio_pct": "30.00", "reason": "liquidity cut"},
        }
        first = _call_transition(conn, ws_id, maker_id, dec_cmd)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.decisions WHERE workspace_id = %s", (ws_id,))
            dec_count_before = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (ws_id,))
            audit_count_before = cur.fetchone()[0]

        replay = _call_transition(conn, ws_id, maker_id, dec_cmd)
        assert replay["replayed"] is True
        assert replay["status_code"] == 200
        assert replay["entity"]["id"] == first["entity"]["id"]
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.decisions WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == dec_count_before
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == audit_count_before

        # Same idempotency key with DIFFERENT payload raises conflict (55000).
        diff_cmd = {
            **dec_cmd,
            "payload": {"action": "override", "ratio_pct": "20.00", "reason": "different reason"},
        }
        with pytest.raises(errors.ObjectNotInPrerequisiteState):
            _call_transition(conn, ws_id, maker_id, diff_cmd)

        # Batch submit + checker rejection preserves v1 and original decision.
        b1 = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "create_batch",
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "decision_ids": [first["entity"]["id"]],
                    "base_policy_id": str(pol_v1),
                    "run_id": str(run_dec10),
                },
            },
        )
        _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_batch",
                "entity_id": b1["entity"]["id"],
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        rej = _call_transition(
            conn,
            ws_id,
            checker1_id,
            {
                "kind": "review_batch",
                "entity_id": b1["entity"]["id"],
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "reject", "reason": "need tighter haircut"},
            },
        )
        assert rej["entity"]["status"] == "rejected"
        with conn.cursor() as cur:
            cur.execute("SELECT current_policy_id FROM public.workspaces WHERE id = %s", (ws_id,))
            assert cur.fetchone()[0] == pol_v1
            cur.execute("SELECT count(*) FROM public.decisions WHERE workspace_id = %s AND id = %s", (ws_id, first["entity"]["id"]))
            assert cur.fetchone()[0] == 1

        # Next refresh returns AAA via a new linked proposed revision -> decide -> batch -> approve -> v2.
        run_dec11 = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES (%s, %s, '2026-12-11', 'hash-dec11', '{}'::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_id, run_dec11),
            )
        conn.commit()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                    (
                        ws_id,
                        run_dec11,
                        json.dumps(
                            [
                                {
                                    "ticker": "AAA",
                                    "exchange": "HOSE",
                                    "as_of": "2026-12-11",
                                    "base_policy_id": str(pol_v1),
                                    "action": "cut_ratio",
                                    "current_ratio_pct": "40.00",
                                    "proposed_ratio_pct": "20.00",
                                    "p_ineligible_next": "0.65000000",
                                    "reasons": [{"code": "model_cut_cap"}],
                                }
                            ]
                        ),
                    ),
                )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, revision, supersedes_id FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA' AND status = 'proposed'",
                (ws_id,),
            )
            aaa_r2_id, aaa_r2_rev, aaa_r2_sup = cur.fetchone()
        assert aaa_r2_rev == 2
        assert aaa_r2_sup == aaa_id

        dec2 = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "decide_proposal",
                "entity_id": str(aaa_r2_id),
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve"},
            },
        )
        b2 = _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "create_batch",
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "decision_ids": [dec2["entity"]["id"]],
                    "base_policy_id": str(pol_v1),
                    "run_id": str(run_dec11),
                },
            },
        )
        _call_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_batch",
                "entity_id": b2["entity"]["id"],
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        app2 = _call_transition(
            conn,
            ws_id,
            checker1_id,
            {
                "kind": "review_batch",
                "entity_id": b2["entity"]["id"],
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve", "reason": "haircut approved"},
            },
        )
        assert app2["entity"]["status"] == "approved"
        assert app2["policy_version"]["version"] == 2
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ratio_pct FROM public.policy_items WHERE workspace_id = %s AND policy_id = %s AND ticker = 'AAA'",
                (ws_id, app2["policy_version"]["id"]),
            )
            assert cur.fetchone()[0] == Decimal("20.00")


def _command(kind, *, entity_id=None, revision=None, **payload):
    return {"kind": kind, "entity_id": str(entity_id) if entity_id else None,
            "expected_revision": revision, "idempotency_key": str(uuid.uuid4()), "payload": payload}


def _draft_aaa(conn, env):
    dec = _call_transition(conn, env["ws_id"], env["maker_id"], _command(
        "decide_proposal", entity_id=env["proposals"]["AAA"]["id"], revision=1, action="approve"))
    return _call_transition(conn, env["ws_id"], env["maker_id"], _command(
        "create_batch", decision_ids=[dec["entity"]["id"]],
        base_policy_id=str(env["pol_v1"]), run_id=str(env["run_dec10"])))


@pytest.mark.parametrize("submitted", [False, True])
def test_unchanged_refresh_keeps_batch_reviewable(desk_pg_db, submitted):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        batch = _draft_aaa(conn, env)["entity"]["id"]
        if submitted:
            _call_transition(conn, env["ws_id"], env["maker_id"], _command(
                "submit_batch", entity_id=batch, revision=1))
        row = conn.execute("SELECT to_jsonb(p) FROM proposals p WHERE workspace_id=%s AND ticker='AAA'",
                           (env["ws_id"],)).fetchone()[0]
        run_id = uuid.uuid4()
        conn.execute("""INSERT INTO desk_runs (workspace_id,id,as_of,input_hash,evidence,data_mode,model_version,config_hash)
                        VALUES (%s,%s,'2026-12-11','unchanged','{}','eod_close_proxy','model','config')""",
                     (env["ws_id"], run_id))
        row["as_of"] = "2026-12-11"
        with conn.transaction():
            conn.execute("SET LOCAL ROLE service_role")
            conn.execute("SELECT desk_refresh_proposals(%s,%s,%s::jsonb)",
                         (env["ws_id"], run_id, json.dumps([row])))
        if not submitted:
            _call_transition(conn, env["ws_id"], env["maker_id"], _command(
                "submit_batch", entity_id=batch, revision=1))
        approved = _call_transition(conn, env["ws_id"], env["checker1_id"], _command(
            "review_batch", entity_id=batch, revision=2, action="approve"))
        assert approved["policy_version"]["version"] == 2


def test_approval_cannot_carry_regulatory_positive_from_base(desk_pg_db):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn, hbs_ratio=40)
        batch = _draft_aaa(conn, env)["entity"]["id"]
        _call_transition(conn, env["ws_id"], env["maker_id"], _command(
            "submit_batch", entity_id=batch, revision=1))
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _call_transition(conn, env["ws_id"], env["checker1_id"], _command(
                "review_batch", entity_id=batch, revision=2, action="approve"))
        assert conn.execute("SELECT count(*) FROM policy_versions WHERE workspace_id=%s",
                            (env["ws_id"],)).fetchone()[0] == 1


def test_missing_evidence_cannot_be_overridden_to_increase_risk(desk_pg_db):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        conn.execute("UPDATE proposals SET p_ineligible_next=NULL, reasons=%s::jsonb "
                     "WHERE workspace_id=%s AND ticker='AAA'", (json.dumps([{"code": "missing_model_score"}]), env["ws_id"]))
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _call_transition(conn, env["ws_id"], env["maker_id"], _command(
                "decide_proposal", entity_id=env["proposals"]["AAA"]["id"], revision=1,
                action="override", ratio_pct="50", reason="increase despite missing coverage"))


@pytest.mark.parametrize("stage", ["submit", "approve"])
def test_latest_regulatory_evidence_is_checked_again(desk_pg_db, stage):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        batch = _draft_aaa(conn, env)["entity"]["id"]
        if stage == "approve":
            _call_transition(conn, env["ws_id"], env["maker_id"], _command(
                "submit_batch", entity_id=batch, revision=1))
        conn.execute("""INSERT INTO desk_runs (workspace_id,id,as_of,input_hash,evidence,data_mode,model_version,config_hash)
                        VALUES (%s,%s,'2026-12-11','regulatory',%s::jsonb,'eod_close_proxy','model','config')""",
                     (env["ws_id"], uuid.uuid4(), json.dumps({"official_ineligible": ["AAA"]})))
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _call_transition(conn, env["ws_id"], env["maker_id"] if stage == "submit" else env["checker1_id"],
                             _command("submit_batch" if stage == "submit" else "review_batch",
                                      entity_id=batch, revision=1 if stage == "submit" else 2, action="approve"))


@pytest.mark.parametrize("reason", ["\t\n", "   "])
def test_direct_rpc_rejects_all_whitespace_override_reason(desk_pg_db, reason):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _call_transition(conn, env["ws_id"], env["maker_id"], _command(
                "decide_proposal", entity_id=env["proposals"]["AAA"]["id"], revision=1,
                action="override", ratio_pct="30", reason=reason))


def test_call_read_rpc_is_bounded_and_pins_snapshot(desk_pg_db):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        book_id, snapshot_id = uuid.uuid4(), uuid.uuid4()
        conn.execute("""INSERT INTO loan_books (workspace_id,id,as_of,source_kind,seed,accounts,content_hash)
                        VALUES (%s,%s,'2026-12-10','synthetic',42,'[]','book')""", (env["ws_id"], book_id))
        conn.execute("""INSERT INTO call_snapshots
                        (workspace_id,id,as_of,policy_id,book_id,run_id,data_mode,rows,content_hash)
                        VALUES (%s,%s,'2026-12-10',%s,%s,%s,'eod_close_proxy',%s::jsonb,'calls')""",
                     (env["ws_id"], snapshot_id, env["pol_v1"], book_id, env["run_dec10"],
                      json.dumps([{"account_id": str(i)} for i in range(3)])))
        with conn.transaction():
            conn.execute("SET LOCAL ROLE service_role")
            first = conn.execute("SELECT desk_read_calls(%s,NULL,NULL,2)", (env["ws_id"],)).fetchone()[0]
            assert len(first["items"]) == 2
            second = conn.execute("SELECT desk_read_calls(%s,NULL,%s::jsonb,2)",
                                  (env["ws_id"], json.dumps(first["next_cursor"]))).fetchone()[0]
            assert second["items"] == [{"account_id": "2"}]
            assert second["next_cursor"] is None
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            conn.execute("SELECT desk_read_calls(%s,NULL,%s::jsonb,2)",
                         (env["ws_id"], json.dumps({"snapshot_id": str(uuid.uuid4()), "offset": 2})))


def test_transition_migration_reapply_is_idempotent(desk_pg_db):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        batch = _draft_aaa(conn, env)
        conn.execute((MIGRATION_SQL_PATH.parent / "20261214_desk_transitions.sql").read_text(encoding="utf-8"))
        assert conn.execute("SELECT count(*) FROM batches WHERE workspace_id=%s AND id=%s",
                            (env["ws_id"], batch["entity"]["id"])).fetchone()[0] == 1
        for role in ("anon", "authenticated", "service_role"):
            assert not conn.execute("SELECT has_table_privilege(%s,'desk_transition_idempotency','INSERT')",
                                    (role,)).fetchone()[0]


def test_bootstrap_is_audited_as_system_not_human_approval(desk_pg_db):
    import psycopg
    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        env = _seed_demo_workspace(conn)
        row = conn.execute("SELECT actor_role, after_state FROM audit_log WHERE workspace_id=%s "
                           "AND entity_id=%s AND action='policy_bootstrapped'",
                           (env["ws_id"], env["pol_v1"])).fetchone()
        assert row is not None
        assert row[0] == "system"
        assert row[1]["source_kind"] == "bootstrap"


def test_builder_to_rpc_missing_evidence_blocks_risk_increase(desk_pg_db: str) -> None:
    """Builder-to-RPC regression: missing tier/list/legacy evidence fails closed on risk increases."""
    import psycopg
    from psycopg import errors

    ws_id = uuid.uuid4()
    pol_v1 = uuid.uuid4()
    run_id = uuid.uuid4()
    maker_id = uuid.uuid4()

    by_tk = _build_evidence_regression_drafts(ws_id, pol_v1)
    rpc_rows = [draft.to_rpc_row() for draft in by_tk.values()]
    # Also seed a raw/legacy proposal row containing only model_cut_cap + model_factors (no evidence_coverage).
    rpc_rows.append(
        {
            "ticker": "LEG",
            "exchange": "HNX",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_v1),
            "action": "cut_ratio",
            "current_ratio_pct": "40.00",
            "proposed_ratio_pct": "20.00",
            "p_ineligible_next": "0.65000000",
            "reasons": [
                {"code": "model_cut_cap", "p_ineligible_next": "0.65"},
                {"code": "model_factors", "p_ineligible_next": "0.65", "top_reasons": []},
            ],
        }
    )

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (ws_id,))
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker')",
                (ws_id, maker_id),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind)
                VALUES (%s, %s, 1, '2026-12-10', 'bootstrap')
                """,
                (ws_id, pol_v1),
            )
            cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (pol_v1, ws_id))
            cur.execute(
                """
                INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
                VALUES
                    (%s, %s, 'HNX',  'MRE', 40.00),
                    (%s, %s, 'HOSE', 'NOL', 40.00),
                    (%s, %s, 'HNX',  'NMS', 40.00),
                    (%s, %s, 'HNX',  'OKT', 40.00),
                    (%s, %s, 'HNX',  'LEG', 40.00)
                """,
                (ws_id, pol_v1, ws_id, pol_v1, ws_id, pol_v1, ws_id, pol_v1, ws_id, pol_v1),
            )
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, '2026-12-10', 'hash-builder-rpc', '{}'::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_id, run_id),
            )
        conn.commit()

        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                    (ws_id, run_id, json.dumps(rpc_rows)),
                )

        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticker, id, revision FROM public.proposals WHERE workspace_id = %s AND status = 'proposed'",
                (ws_id,),
            )
            props = {row[0]: {"id": row[1], "revision": row[2]} for row in cur.fetchall()}

        # Risk increases (40% -> 50%) MUST fail closed for missing tier (MRE), missing list (NOL),
        # missing model score (NMS), and legacy rows omitting explicit evidence_coverage (LEG).
        for blocked_ticker in ("MRE", "NOL", "NMS", "LEG"):
            with pytest.raises(errors.InvalidParameterValue):
                _call_transition(
                    conn,
                    ws_id,
                    maker_id,
                    _command(
                        "decide_proposal",
                        entity_id=props[blocked_ticker]["id"],
                        revision=props[blocked_ticker]["revision"],
                        action="override",
                        ratio_pct="50.00",
                        reason="attempt increase without complete evidence",
                    ),
                )

        # Risk-decreasing override on MRE (40% -> 30%) remains allowed despite missing tier coverage.
        cut_res = _call_transition(
            conn,
            ws_id,
            maker_id,
            _command(
                "decide_proposal",
                entity_id=props["MRE"]["id"],
                revision=props["MRE"]["revision"],
                action="override",
                ratio_pct="30.00",
                reason="conservative partial cut",
            ),
        )
        assert cut_res["status_code"] == 201
        assert Decimal(str(cut_res["entity"]["ratio_pct"])) == Decimal("30.00")

        # Complete evidence (OKT) allows a documented risk-increasing override (40% -> 50%).
        ok_res = _call_transition(
            conn,
            ws_id,
            maker_id,
            _command(
                "decide_proposal",
                entity_id=props["OKT"]["id"],
                revision=props["OKT"]["revision"],
                action="override",
                ratio_pct="50.00",
                reason="complete evidence supports desk increase",
            ),
        )
        assert ok_res["status_code"] == 201
        assert Decimal(str(ok_res["entity"]["ratio_pct"])) == Decimal("50.00")


def test_complete_migration_chain_and_schema_bootstrap_parity(desk_pg_admin_url: str) -> None:
    """Compare full migration chain vs fresh schema.sql bootstrap: tables, functions, grants, triggers, and workflow."""
    import psycopg

    all_desk_tables = (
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
        "desk_transition_idempotency",
    )
    roles = ("public", "anon", "authenticated", "service_role")
    privs = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")

    db_mig_name, db_mig_url = create_disposable_database(desk_pg_admin_url)
    db_boot_name, db_boot_url = create_disposable_database(desk_pg_admin_url)

    def _introspect(db_url: str) -> dict[str, Any]:
        with psycopg.connect(db_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT table_name, column_name, data_type, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = ANY(%s)
                    ORDER BY table_name, ordinal_position
                    """,
                    (list(all_desk_tables),),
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
                    (list(all_desk_tables),),
                )
                tables = cur.fetchall()

                cur.execute(
                    """
                    SELECT p.proname, pg_get_function_identity_arguments(p.oid),
                           p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig,
                           pg_get_functiondef(p.oid)
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'public' AND p.proname LIKE 'desk_%'
                    ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)
                    """
                )
                functions = cur.fetchall()

                cur.execute(
                    """
                    SELECT p.proname, pg_get_function_identity_arguments(p.oid), r.role_name,
                           has_function_privilege(r.role_name, p.oid, 'EXECUTE')
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    CROSS JOIN unnest(%s::text[]) AS r(role_name)
                    WHERE n.nspname = 'public' AND p.proname LIKE 'desk_%%'
                    ORDER BY p.proname, pg_get_function_identity_arguments(p.oid), r.role_name
                    """,
                    (list(roles),),
                )
                func_grants = cur.fetchall()

                cur.execute(
                    """
                    SELECT t.tbl_name, r.role_name, pr.priv_name,
                           has_table_privilege(r.role_name, format('public.%%I', t.tbl_name), pr.priv_name)
                    FROM unnest(%s::text[]) AS t(tbl_name)
                    CROSS JOIN unnest(%s::text[]) AS r(role_name)
                    CROSS JOIN unnest(%s::text[]) AS pr(priv_name)
                    ORDER BY t.tbl_name, r.role_name, pr.priv_name
                    """,
                    (list(all_desk_tables), list(roles), list(privs)),
                )
                table_grants = cur.fetchall()

                cur.execute(
                    """
                    SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid)
                    FROM pg_trigger t
                    JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = ANY(%s) AND NOT t.tgisinternal
                    ORDER BY c.relname, t.tgname
                    """,
                    (list(all_desk_tables),),
                )
                triggers = cur.fetchall()
        return {
            "columns": columns,
            "tables": tables,
            "functions": functions,
            "func_grants": func_grants,
            "table_grants": table_grants,
            "triggers": triggers,
        }

    try:
        migration_paths = desk_migration_paths()
        schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")

        with psycopg.connect(db_mig_url, autocommit=True) as c_mig:
            for _ in range(2):
                for path in migration_paths:
                    c_mig.execute(path.read_text(encoding="utf-8"))

        with psycopg.connect(db_boot_url, autocommit=True) as c_boot:
            c_boot.execute(schema_sql)
            c_boot.execute(schema_sql)

        meta_mig = _introspect(db_mig_url)
        meta_boot = _introspect(db_boot_url)
        assert meta_mig == meta_boot

        func_names = {row[0] for row in meta_boot["functions"]}
        assert {
            "desk_transition",
            "desk_is_regulatory_ineligible",
            "desk_has_complete_evidence",
            "desk_read_calls",
            "desk_audit_bootstrap",
            "desk_refresh_proposals",
        }.issubset(func_names)

        trigger_pairs = {(row[0], row[1]) for row in meta_boot["triggers"]}
        assert ("policy_versions", "trg_desk_audit_bootstrap") in trigger_pairs
        assert ("desk_transition_idempotency", "trg_desk_immutable_update") in trigger_pairs

        # Verify service_role execute grants match allowlist; browser/public roles have zero execute grants.
        from risk.desk.repository import ALLOWED_RPCS

        allowed_service_rpcs = set(ALLOWED_RPCS)
        assert not ({"desk_rotate_demo", "desk_purge_retired_demo", "desk_append_audit"} & allowed_service_rpcs)
        for fname, _args, role, can_exec in meta_boot["func_grants"]:
            if role == "service_role":
                assert can_exec == (fname in allowed_service_rpcs), (fname, role, can_exec)
            else:
                assert can_exec is False, (fname, role, can_exec)

        # Fresh bootstrap deployment runs the full Task 4 workflow (bootstrap trigger, transition, idempotency, CALL RPC).
        with psycopg.connect(db_boot_url, autocommit=False) as conn:
            env = _seed_demo_workspace(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT actor_role FROM public.audit_log WHERE workspace_id = %s AND entity_id = %s AND action = 'policy_bootstrapped'",
                    (env["ws_id"], env["pol_v1"]),
                )
                assert cur.fetchone() == ("system",)

            dec_cmd = _command(
                "decide_proposal",
                entity_id=env["proposals"]["AAA"]["id"],
                revision=1,
                action="override",
                ratio_pct="30.00",
                reason="bootstrap parity check",
            )
            dec1 = _call_transition(conn, env["ws_id"], env["maker_id"], dec_cmd)
            dec_replay = _call_transition(conn, env["ws_id"], env["maker_id"], dec_cmd)
            assert dec_replay["replayed"] is True
            assert dec_replay["entity"]["id"] == dec1["entity"]["id"]

            batch = _call_transition(
                conn,
                env["ws_id"],
                env["maker_id"],
                _command(
                    "create_batch",
                    decision_ids=[dec1["entity"]["id"]],
                    base_policy_id=str(env["pol_v1"]),
                    run_id=str(env["run_dec10"]),
                ),
            )
            _call_transition(
                conn,
                env["ws_id"],
                env["maker_id"],
                _command("submit_batch", entity_id=batch["entity"]["id"], revision=1),
            )
            approved = _call_transition(
                conn,
                env["ws_id"],
                env["checker1_id"],
                _command("review_batch", entity_id=batch["entity"]["id"], revision=2, action="approve"),
            )
            assert approved["policy_version"]["version"] == 2

            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute("SELECT public.desk_read_calls(%s, NULL, NULL, 10)", (env["ws_id"],))
                    calls_page = cur.fetchone()[0]
            assert calls_page["status"] == "recomputing"
            assert calls_page["policy_version"] == 2
    finally:
        drop_disposable_database(desk_pg_admin_url, db_mig_name)
        drop_disposable_database(desk_pg_admin_url, db_boot_name)
