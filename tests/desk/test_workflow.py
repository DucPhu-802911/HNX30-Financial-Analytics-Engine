"""Task 4 tests: maker/checker state machine, regulatory DB lock, races, atomicity, and idempotency."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import re
import sys
import threading
from typing import Any
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.contracts import (
    DeskActor,
    TransitionCommand,
    TransitionKind,
)
from risk.desk.repository import DeskRepositoryError
from risk.desk.workflow import (
    DeskConflictError,
    DeskForbiddenError,
    DeskNotFoundError,
    DeskServiceUnavailableError,
    DeskValidationError,
    DeskWorkflow,
)
from tests.desk.conftest import MIGRATION_SQL_PATH, SCHEMA_SQL_PATH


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
    migration = MIGRATION_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    schema = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert migration in schema

    transition_sql = (MIGRATION_SQL_PATH.parent / "20261214_desk_transitions.sql").read_text(encoding="utf-8")
    lower = re.sub(r"\s+", " ", transition_sql.lower())
    assert "create table if not exists public.desk_transition_idempotency" in lower
    assert "alter table public.desk_transition_idempotency owner to desk_owner" in lower
    assert "alter table public.desk_transition_idempotency enable row level security" in lower
    assert "create or replace function public.desk_transition(" in lower
    assert "alter function public.desk_transition(uuid, uuid, jsonb, uuid) owner to desk_owner" in lower
    assert "revoke all on function public.desk_transition(uuid, uuid, jsonb, uuid) from public, anon, authenticated" in lower
    assert "grant execute on function public.desk_transition(uuid, uuid, jsonb, uuid) to service_role" in lower
    assert "create or replace function public.desk_is_regulatory_ineligible(" in lower
    assert "alter function public.desk_is_regulatory_ineligible(uuid, text, jsonb, uuid) owner to desk_owner" in lower
    assert "current_setting(" not in lower
    assert "session_replication_role" not in lower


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
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                (ws_id, actor_id, json.dumps(command), uuid.uuid4()),
            )
            return cur.fetchone()[0]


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
