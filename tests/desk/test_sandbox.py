"""Task 6 tests: nightly demo sandbox rotation, 7-day retention boundary, and Review Focus #4 security."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. Pure-Python UTC/ICT mapping & maintenance boundary tests (always run)
# ---------------------------------------------------------------------------
def test_reset_sandbox_utc_ict_mapping_and_dry_run() -> None:
    from scripts.reset_desk_sandbox import rotate_demo_workspace

    # 2026-12-13T17:17:00Z == 2026-12-14T00:17:00+07:00 (Asia/Ho_Chi_Minh).
    t_rot = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)
    res = rotate_demo_workspace(t_rot, dry_run=True)
    assert res["dry_run"] is True
    assert res["now_utc"] == "2026-12-13T17:17:00+00:00"
    assert res["ict_date"] == "2026-12-14"
    assert res["retention_cutoff_utc"] == "2026-12-06T17:17:00+00:00"

    # Naive datetime is rejected.
    with pytest.raises(ValueError, match="timezone"):
        rotate_demo_workspace(datetime(2026, 12, 13, 17, 17, 0), dry_run=True)

    # Non-dry-run refuses to proceed without dedicated maintenance DB URL.
    with pytest.raises(ValueError, match="DESK_MAINTENANCE_DATABASE_URL"):
        rotate_demo_workspace(t_rot, database_url="", dry_run=False)


# ---------------------------------------------------------------------------
# 2. PostgreSQL-backed Review Focus #4 rotation & 7-day retention test (CI)
# ---------------------------------------------------------------------------
def test_rotation_retains_seven_days_and_never_purges_system(desk_pg_db: str) -> None:
    """Review Focus #4: nightly rotation, strict >7-day purge, system untouched, service_role blocked."""
    import psycopg
    from psycopg import errors, sql

    from scripts.reset_desk_sandbox import rotate_demo_workspace

    rot_time = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)  # Dec 14 00:17 ICT
    sys_ws = uuid.uuid4()
    demo_expired = uuid.uuid4()   # retired 2026-12-06T17:16:00Z -> strictly older than 7 days -> PURGED
    demo_boundary = uuid.uuid4()  # retired 2026-12-06T17:17:00Z -> exact 7-day mark -> RETAINED
    demo_recent = uuid.uuid4()    # retired 2026-12-07T17:17:00Z -> 6 days old -> RETAINED
    demo_active = uuid.uuid4()    # currently active -> retired at rot_time, replaced by new gen

    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()

    def _seed_workspace_state(conn, ws_id: uuid.UUID, *, as_of: str, with_demo_decision: bool = False) -> dict[str, uuid.UUID]:
        run_id = uuid.uuid4()
        pol_id = uuid.uuid4()
        book_id = uuid.uuid4()
        snap_id = uuid.uuid4()
        prop_id = uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES (%s, %s, %s, %s, %s::jsonb, 'full_market_live', 'v1', 'cfg-1')
                """,
                (ws_id, run_id, as_of, f"hash-{ws_id.hex[:8]}", json.dumps({"official_ineligible": ["HBS"]})),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, as_of, approved_at, source_kind)
                VALUES (%s, %s, 1, %s, (%s || 'T00:00:00Z')::timestamptz, 'bootstrap')
                """,
                (ws_id, pol_id, as_of, as_of),
            )
            cur.execute(
                """
                INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
                VALUES (%s, %s, 'HNX', 'HBS', 0.00), (%s, %s, 'HOSE', 'AAA', 40.00)
                """,
                (ws_id, pol_id, ws_id, pol_id),
            )
            cur.execute(
                "UPDATE public.workspaces SET current_policy_id = %s, source_run_id = %s WHERE id = %s",
                (pol_id, run_id, ws_id),
            )
            cur.execute(
                """
                INSERT INTO public.proposals
                    (workspace_id, id, ticker, exchange, as_of, revision, base_policy_id, run_id,
                     action, current_ratio_pct, proposed_ratio_pct, reasons, status)
                VALUES
                    (%s, %s, 'AAA', 'HOSE', %s, 1, %s, %s,
                     'cut_ratio', 40.00, 20.00, '[{"code":"model_cut_cap"}]'::jsonb, 'proposed')
                """,
                (ws_id, prop_id, as_of, pol_id, run_id),
            )
            cur.execute(
                """
                INSERT INTO public.loan_books
                    (workspace_id, id, as_of, source_kind, seed, accounts, content_hash)
                VALUES (%s, %s, %s, 'synthetic', 42, '[{"account_id":"ACC-0001","loan_vnd":340000000,"positions":[]}]'::jsonb, 'book-h1')
                """,
                (ws_id, book_id, as_of),
            )
            cur.execute(
                """
                INSERT INTO public.call_snapshots
                    (workspace_id, id, as_of, policy_id, book_id, run_id, data_mode, rows, content_hash)
                VALUES (%s, %s, %s, %s, %s, %s, 'full_market_live', '[{"account_id":"ACC-0001","loan_vnd":340000000,"market_collateral_now_vnd":1000000000,"approved_collateral_now_vnd":500000000,"approved_collateral_stress_vnd":450000000,"ltv_now":0.68,"ltv_stress":0.75555556,"market_ltv_now":0.34,"market_ltv_stress":0.37777778,"status_now":"OK","status_stress":"MARGIN_CALL","shortfall_vnd":25000000,"newly_crossing":true,"zero_capacity":false,"data_quality":"OK","missing_tickers":[]}]'::jsonb, 'snap-h1')
                """,
                (ws_id, snap_id, as_of, pol_id, book_id, run_id),
            )
            if with_demo_decision:
                cur.execute(
                    "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker'), (%s, %s, 'checker')",
                    (ws_id, maker_id, ws_id, checker_id),
                )
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        ws_id,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "decide_proposal",
                                "entity_id": str(prop_id),
                                "expected_revision": 1,
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {"action": "override", "ratio_pct": "30.00", "reason": "demo override"},
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
                dec_id = cur.fetchone()[0]["entity_id"]
                cur.execute(
                    "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                    (
                        ws_id,
                        maker_id,
                        json.dumps(
                            {
                                "kind": "create_batch",
                                "idempotency_key": str(uuid.uuid4()),
                                "payload": {
                                    "decision_ids": [dec_id],
                                    "base_policy_id": str(pol_id),
                                    "run_id": str(run_id),
                                },
                            }
                        ),
                        uuid.uuid4(),
                    ),
                )
        return {"run_id": run_id, "pol_id": pol_id, "book_id": book_id, "snap_id": snap_id, "prop_id": prop_id}

    def _system_fingerprint(conn) -> dict[str, str]:
        out: dict[str, str] = {}
        with conn.cursor() as cur:
            for tbl in ("desk_runs", "policy_versions", "policy_items", "proposals", "loan_books", "call_snapshots", "audit_log"):
                cur.execute(
                    sql.SQL("SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text), '[]'::jsonb)::text FROM public.{} t WHERE workspace_id = %s").format(
                        sql.Identifier(tbl)
                    ),
                    (sys_ws,),
                )
                raw = cur.fetchone()[0]
                out[tbl] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return out

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            # System workspace + 3 historical retired demo workspaces + 1 active demo workspace.
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (sys_ws,))
            # Seed demo_expired while briefly active so desk_transition writes real idempotency + audit rows, then retire at Dec 6 17:16Z.
            cur.execute(
                "INSERT INTO public.workspaces (id, kind, generation, created_at) VALUES (%s, 'demo', 1, %s)",
                (demo_expired, datetime(2026, 12, 5, 17, 17, 0, tzinfo=timezone.utc)),
            )
        _seed_workspace_state(conn, demo_expired, as_of="2026-12-05", with_demo_decision=True)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.workspaces SET retired_at = %s WHERE id = %s",
                (datetime(2026, 12, 6, 17, 16, 0, tzinfo=timezone.utc), demo_expired),
            )
            cur.execute(
                "INSERT INTO public.workspaces (id, kind, generation, created_at, retired_at) VALUES (%s, 'demo', 2, %s, %s)",
                (
                    demo_boundary,
                    datetime(2026, 12, 6, 17, 17, 0, tzinfo=timezone.utc) - timedelta(days=1),
                    datetime(2026, 12, 6, 17, 17, 0, tzinfo=timezone.utc),
                ),
            )
            cur.execute(
                "INSERT INTO public.workspaces (id, kind, generation, created_at, retired_at) VALUES (%s, 'demo', 3, %s, %s)",
                (
                    demo_recent,
                    datetime(2026, 12, 7, 17, 17, 0, tzinfo=timezone.utc) - timedelta(days=1),
                    datetime(2026, 12, 7, 17, 17, 0, tzinfo=timezone.utc),
                ),
            )
            cur.execute(
                "INSERT INTO public.workspaces (id, kind, generation, created_at) VALUES (%s, 'demo', 4, %s)",
                (demo_active, datetime(2026, 12, 12, 17, 17, 0, tzinfo=timezone.utc)),
            )
        _seed_workspace_state(conn, sys_ws, as_of="2026-12-11")
        _seed_workspace_state(conn, demo_boundary, as_of="2026-12-06")
        _seed_workspace_state(conn, demo_recent, as_of="2026-12-07")
        active_seeded = _seed_workspace_state(conn, demo_active, as_of="2026-12-11", with_demo_decision=True)
        sys_fp_before = _system_fingerprint(conn)
        conn.commit()

    # 1. Partial clone failure (missing system state in a rolled-back savepoint) leaves old demo active.
    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("UPDATE public.workspaces SET current_policy_id = NULL WHERE id = %s", (sys_ws,))
                    with pytest.raises(errors.ObjectNotInPrerequisiteState):
                        with conn.transaction():
                            cur.execute("SELECT public.desk_rotate_demo(%s)", (rot_time,))
                    cur.execute("SELECT retired_at FROM public.workspaces WHERE id = %s", (demo_active,))
                    assert cur.fetchone()[0] is None
                raise ValueError("abort_outer_test_tx")
        except ValueError:
            pass

    # 2. Execute nightly rotation + retention purge via rotate_demo_workspace(rot_time).
    result = rotate_demo_workspace(rot_time, database_url=desk_pg_db, prebuild_call_export=True)
    new_ws_id = uuid.UUID(result["active_workspace_id"])
    assert new_ws_id != demo_active
    assert result["generation"] == 5
    assert result["purged_count"] == 1

    # 3. Retry at the exact same timestamp creates NO second generation and purges 0 additional workspaces.
    retry = rotate_demo_workspace(rot_time, database_url=desk_pg_db, prebuild_call_export=True)
    assert retry["active_workspace_id"] == str(new_ws_id)
    assert retry["generation"] == 5
    assert retry["purged_count"] == 0

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        # System row counts & hashes are 100% unchanged!
        assert _system_fingerprint(conn) == sys_fp_before

        with conn.cursor() as cur:
            # Expired Dec 6 17:16 workspace AND its audit partition are purged.
            cur.execute("SELECT count(*) FROM public.workspaces WHERE id = %s", (demo_expired,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT to_regclass(%s)", (f"public.audit_log_ws_{demo_expired.hex}",))
            assert cur.fetchone()[0] is None

            # Boundary Dec 6 17:17, recent Dec 7 17:17, newly retired demo_active, new_ws_id, and sys_ws are ALL retained.
            cur.execute("SELECT id, kind, retired_at FROM public.workspaces ORDER BY kind, generation")
            remaining = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert sys_ws in remaining and remaining[sys_ws] == ("system", None)
            assert demo_boundary in remaining and remaining[demo_boundary][1] is not None
            assert demo_recent in remaining and remaining[demo_recent][1] is not None
            assert demo_active in remaining and remaining[demo_active][1] == rot_time
            assert new_ws_id in remaining and remaining[new_ws_id] == ("demo", None)

            # New demo workspace has fresh IDs, memberships carried over, 0 falsified decisions, and NO checker impersonation in audit!
            cur.execute("SELECT count(*) FROM public.decisions WHERE workspace_id = %s", (new_ws_id,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM public.batches WHERE workspace_id = %s", (new_ws_id,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT user_id, role FROM public.workspace_members WHERE workspace_id = %s ORDER BY role", (new_ws_id,))
            assert cur.fetchall() == [(checker_id, "checker"), (maker_id, "maker")]
            cur.execute(
                "SELECT count(*) FROM public.audit_log WHERE workspace_id = %s AND actor_role IN ('checker', 'maker')",
                (new_ws_id,),
            )
            assert cur.fetchone()[0] == 0
            cur.execute(
                "SELECT action, actor_role FROM public.audit_log WHERE workspace_id = %s ORDER BY created_at ASC",
                (new_ws_id,),
            )
            audit_actions = cur.fetchall()
            assert any(act == "workspace_rotated_from_system" and role == "maintenance" for act, role in audit_actions)

            # New demo workspace's call_only export artifact was prebuilt with new workspace_id,
            # and cloned policy preserves system approved_at (not rot_time) for causal call checks.
            cur.execute(
                "SELECT approved_at FROM public.policy_versions WHERE workspace_id = %s AND version = 1",
                (sys_ws,),
            )
            sys_approved_at = cur.fetchone()[0]
            cur.execute(
                "SELECT approved_at FROM public.policy_versions WHERE workspace_id = %s AND version = 1",
                (new_ws_id,),
            )
            assert cur.fetchone()[0] == sys_approved_at
            cur.execute(
                "SELECT manifest->>'workspace_id' FROM public.export_artifacts WHERE workspace_id = %s AND package_kind = 'call_only'",
                (new_ws_id,),
            )
            assert cur.fetchone() == (str(new_ws_id),)

        # 4. Security boundary: service_role CANNOT call purge/rotate, CANNOT delete/truncate audit or direct partitions.
        new_part = f"audit_log_ws_{new_ws_id.hex}"
        forbidden_for_service = (
            sql.SQL("SELECT public.desk_purge_retired_demo({}::timestamptz)").format(sql.Literal(rot_time.isoformat())),
            sql.SQL("SELECT public.desk_rotate_demo({}::timestamptz)").format(sql.Literal(rot_time.isoformat())),
            sql.SQL("SELECT public.desk_maintenance_read_export_inputs({}::uuid)").format(sql.Literal(str(new_ws_id))),
            sql.SQL("DELETE FROM public.audit_log WHERE workspace_id = {}").format(sql.Literal(str(new_ws_id))),
            sql.SQL("TRUNCATE public.audit_log"),
            sql.SQL("SELECT 1 FROM public.{} LIMIT 1").format(sql.Identifier(new_part)),
            sql.SQL("DELETE FROM public.{}").format(sql.Identifier(new_part)),
            sql.SQL("TRUNCATE public.{}").format(sql.Identifier(new_part)),
            sql.SQL("DROP TABLE public.{}").format(sql.Identifier(new_part)),
        )
        for stmt in forbidden_for_service:
            with pytest.raises((errors.InsufficientPrivilege, errors.InsufficientPrivilege)):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL ROLE service_role")
                        cur.execute(stmt)

        # 4b. Dedicated desk_maintenance role CAN invoke maintenance RPCs, yet has ZERO direct audit_log access.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE desk_maintenance")
                cur.execute("SELECT public.desk_rotate_demo(%s)", (rot_time,))
                assert cur.fetchone()[0] == new_ws_id
                cur.execute("SELECT public.desk_purge_retired_demo(%s)", (rot_time,))
                assert cur.fetchone()[0] == 0
                cur.execute("SELECT public.desk_maintenance_read_export_inputs(%s)", (new_ws_id,))
                assert cur.fetchone()[0]["generation"] == 5
        with pytest.raises(errors.InsufficientPrivilege):
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE desk_maintenance")
                    cur.execute("SELECT 1 FROM public.audit_log LIMIT 1")

        # 5. Writing to the retired demo workspace via service_role returns SQLSTATE 55000 (409) with active_workspace_id=<new_ws_id>.
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as ret_exc:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_transition(%s, %s, %s::jsonb, %s)",
                        (
                            demo_active,
                            maker_id,
                            json.dumps(
                                {
                                    "kind": "decide_proposal",
                                    "entity_id": str(active_seeded["prop_id"]),
                                    "expected_revision": 1,
                                    "idempotency_key": str(uuid.uuid4()),
                                    "payload": {"action": "approve"},
                                }
                            ),
                            uuid.uuid4(),
                        ),
                    )
        assert ret_exc.value.sqlstate == "55000"
        assert f"active_workspace_id={new_ws_id}" in (ret_exc.value.diag.message_hint or "")
        conn.commit()


def test_rotation_completion_race_rejects_retired_workspace_writes(desk_pg_db: str) -> None:
    """Finding 2 PG regression: worker calling desk_complete_job after rotation cannot mutate retired workspace."""
    import psycopg
    from psycopg import errors

    rot_time = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)
    sys_ws = uuid.uuid4()
    demo_ws = uuid.uuid4()
    sys_run_id, demo_run_id = uuid.uuid4(), uuid.uuid4()
    sys_pol_id, demo_pol_id = uuid.uuid4(), uuid.uuid4()
    job_id = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (sys_ws,))
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (demo_ws,))
            for ws_id, run_id, pol_id in ((sys_ws, sys_run_id, sys_pol_id), (demo_ws, demo_run_id, demo_pol_id)):
                cur.execute(
                    """
                    INSERT INTO public.desk_runs
                        (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                    VALUES (%s, %s, '2026-12-11', %s, '{}'::jsonb, 'full_market_live', 'v1', 'cfg-1')
                    """,
                    (ws_id, run_id, f"hash-{ws_id.hex[:8]}"),
                )
                cur.execute(
                    """
                    INSERT INTO public.policy_versions
                        (workspace_id, id, version, as_of, approved_at, source_kind)
                    VALUES (%s, %s, 1, '2026-12-11', '2026-12-11T00:00:00Z'::timestamptz, 'bootstrap')
                    """,
                    (ws_id, pol_id),
                )
                cur.execute(
                    "INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct) "
                    "VALUES (%s, %s, 'HOSE', 'AAA', 40.00)",
                    (ws_id, pol_id),
                )
                cur.execute(
                    "UPDATE public.workspaces SET current_policy_id = %s, source_run_id = %s WHERE id = %s",
                    (pol_id, run_id, ws_id),
                )
            cur.execute(
                """
                INSERT INTO public.desk_jobs
                    (workspace_id, id, kind, input_hash, status, attempts, payload)
                VALUES (%s, %s, 'recompute_calls', 'job-race-1', 'queued', 0, %s::jsonb)
                """,
                (demo_ws, job_id, json.dumps({"policy_id": str(demo_pol_id), "as_of": "2026-12-11"})),
            )
        conn.commit()

        # 1. Worker claims the job on active demo_ws (attempts=1, status='running').
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute("SELECT public.desk_claim_job(%s)", (job_id,))
                claim = cur.fetchone()[0]
                assert claim["claimed"] is True
                assert claim["job"]["status"] == "running"
                assert claim["job"]["attempts"] == 1

        # 2. Nightly sandbox rotation runs while worker is in flight -> retires demo_ws and fails its open job.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT public.desk_rotate_demo(%s)", (rot_time,))
                new_ws_id = cur.fetchone()[0]
                assert new_ws_id != demo_ws

        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (demo_ws, job_id),
            )
            before_job = cur.fetchone()
            assert before_job[0] == "failed"
            assert "retired" in (before_job[1] or "").lower()
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (demo_ws,))
            audit_count_before = cur.fetchone()[0]

        # 3. Late worker finishes and calls desk_complete_job (failed/succeeded/queued) -> MUST be rejected with 55000!
        for target_status, err_msg in (
            ("failed", "RuntimeError: desk refresh failed"),
            ("succeeded", None),
            ("queued", "retry"),
        ):
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_info:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL ROLE service_role")
                        cur.execute(
                            "SELECT public.desk_complete_job(%s, %s, %s)",
                            (job_id, target_status, err_msg),
                        )
            assert exc_info.value.sqlstate == "55000"
            assert f"active_workspace_id={new_ws_id}" in (exc_info.value.diag.message_hint or "")

        # 4. Retired workspace remains strictly read-only: job stays failed and zero audit events were appended.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (demo_ws, job_id),
            )
            assert cur.fetchone() == before_job
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (demo_ws,))
            assert cur.fetchone()[0] == audit_count_before
        conn.commit()


def test_claim_dispatched_job_after_retirement_rejects_without_mutation(desk_pg_db: str) -> None:
    """MEDIUM PG regression: claiming an explicitly dispatched job on a retired workspace (including previously succeeded jobs) rejects with 55000 + active_workspace_id without mutating job or audit."""
    import psycopg
    from psycopg import errors

    rot_time = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)
    sys_ws = uuid.uuid4()
    demo_ws = uuid.uuid4()
    sys_run_id, demo_run_id = uuid.uuid4(), uuid.uuid4()
    sys_pol_id, demo_pol_id = uuid.uuid4(), uuid.uuid4()
    rotated_job_id = uuid.uuid4()
    succeeded_job_id = uuid.uuid4()
    retired_queued_job_id = uuid.uuid4()
    retired_ws = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (sys_ws,))
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 2)", (demo_ws,))
            cur.execute(
                "INSERT INTO public.workspaces (id, kind, generation, retired_at) VALUES (%s, 'demo', 1, %s)",
                (retired_ws, rot_time - timedelta(days=1)),
            )
            for ws_id, run_id, pol_id in ((sys_ws, sys_run_id, sys_pol_id), (demo_ws, demo_run_id, demo_pol_id)):
                cur.execute(
                    """
                    INSERT INTO public.desk_runs
                        (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                    VALUES (%s, %s, '2026-12-11', %s, '{}'::jsonb, 'full_market_live', 'v1', 'cfg-1')
                    """,
                    (ws_id, run_id, f"hash-{ws_id.hex[:8]}"),
                )
                cur.execute(
                    """
                    INSERT INTO public.policy_versions
                        (workspace_id, id, version, as_of, approved_at, source_kind)
                    VALUES (%s, %s, 1, '2026-12-11', '2026-12-11T00:00:00Z'::timestamptz, 'bootstrap')
                    """,
                    (ws_id, pol_id),
                )
                cur.execute(
                    "INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct) "
                    "VALUES (%s, %s, 'HOSE', 'AAA', 40.00)",
                    (ws_id, pol_id),
                )
                cur.execute(
                    "UPDATE public.workspaces SET current_policy_id = %s, source_run_id = %s WHERE id = %s",
                    (pol_id, run_id, ws_id),
                )
            cur.execute(
                """
                INSERT INTO public.desk_jobs
                    (workspace_id, id, kind, input_hash, status, attempts, payload)
                VALUES (%s, %s, 'recompute_calls', 'job-claim-ret-1', 'queued', 0, %s::jsonb)
                """,
                (demo_ws, rotated_job_id, json.dumps({"policy_id": str(demo_pol_id), "as_of": "2026-12-11"})),
            )
            cur.execute(
                """
                INSERT INTO public.desk_jobs
                    (workspace_id, id, kind, input_hash, status, attempts, payload, updated_at)
                VALUES (%s, %s, 'recompute_calls', 'job-claim-ret-succeeded', 'succeeded', 1, %s::jsonb, %s)
                """,
                (
                    demo_ws,
                    succeeded_job_id,
                    json.dumps({"policy_id": str(demo_pol_id), "as_of": "2026-12-11"}),
                    rot_time - timedelta(hours=2),
                ),
            )
            cur.execute(
                """
                INSERT INTO public.desk_jobs
                    (workspace_id, id, kind, input_hash, status, attempts, payload, updated_at)
                VALUES (%s, %s, 'recompute_calls', 'job-claim-ret-2', 'queued', 0, %s::jsonb, %s)
                """,
                (
                    retired_ws,
                    retired_queued_job_id,
                    json.dumps({"as_of": "2026-12-10"}),
                    rot_time - timedelta(days=1),
                ),
            )
        conn.commit()

        # 1. Nightly demo rotation retires demo_ws and activates new_ws_id.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT public.desk_rotate_demo(%s)", (rot_time,))
                new_ws_id = cur.fetchone()[0]
                assert new_ws_id != demo_ws

        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (demo_ws, rotated_job_id),
            )
            before_rotated_job = cur.fetchone()
            assert before_rotated_job[0] == "failed"
            assert "nightly demo rotation" in (before_rotated_job[1] or "").lower()

            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (demo_ws, succeeded_job_id),
            )
            before_succeeded_job = cur.fetchone()
            assert before_succeeded_job[0] == "succeeded"
            assert before_succeeded_job[1] is None

            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (retired_ws, retired_queued_job_id),
            )
            before_queued_job = cur.fetchone()
            assert before_queued_job[0] == "queued"
            assert before_queued_job[1] is None

            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (demo_ws,))
            demo_audit_before = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (retired_ws,))
            retired_audit_before = cur.fetchone()[0]

        # 2. Explicitly claiming any retired-workspace job (failed, succeeded, or queued) as service_role
        #    MUST fail with 55000 + active_workspace_id!
        for target_job_id in (rotated_job_id, succeeded_job_id, retired_queued_job_id):
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_info:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL ROLE service_role")
                        cur.execute("SELECT public.desk_claim_job(%s)", (target_job_id,))
            assert exc_info.value.sqlstate == "55000"
            assert f"active_workspace_id={new_ws_id}" in (exc_info.value.diag.message_hint or "")

        # 3. Retired workspaces remain strictly read-only: job rows and audit logs are completely unchanged.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (demo_ws, rotated_job_id),
            )
            assert cur.fetchone() == before_rotated_job

            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (demo_ws, succeeded_job_id),
            )
            assert cur.fetchone() == before_succeeded_job

            cur.execute(
                "SELECT status, last_error, attempts, updated_at FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                (retired_ws, retired_queued_job_id),
            )
            assert cur.fetchone() == before_queued_job

            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (demo_ws,))
            assert cur.fetchone()[0] == demo_audit_before
            cur.execute("SELECT count(*) FROM public.audit_log WHERE workspace_id = %s", (retired_ws,))
            assert cur.fetchone()[0] == retired_audit_before
        conn.commit()


def test_pg_concurrent_claim_and_rotation_no_deadlock(desk_pg_db: str) -> None:
    """MEDIUM PG concurrency regression: explicit and recovery claims lock workspaces before desk_jobs and never deadlock with nightly rotation."""
    import threading
    import time
    import psycopg
    from psycopg import errors

    base_rot_time = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)
    sys_ws = uuid.uuid4()
    sys_run_id = uuid.uuid4()
    sys_pol_id = uuid.uuid4()

    def _seed_workspace(conn, ws_id: uuid.UUID, kind: str, generation: int) -> tuple[uuid.UUID, uuid.UUID]:
        run_id = sys_run_id if kind == "system" else uuid.uuid4()
        pol_id = sys_pol_id if kind == "system" else uuid.uuid4()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, %s, %s)",
                (ws_id, kind, generation),
            )
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES (%s, %s, '2026-12-11', %s, '{}'::jsonb, 'full_market_live', 'v1', 'cfg-1')
                """,
                (ws_id, run_id, f"hash-{ws_id.hex[:8]}"),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, as_of, approved_at, source_kind)
                VALUES (%s, %s, 1, '2026-12-11', '2026-12-11T00:00:00Z'::timestamptz, 'bootstrap')
                """,
                (ws_id, pol_id),
            )
            cur.execute(
                "INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct) "
                "VALUES (%s, %s, 'HOSE', 'AAA', 40.00)",
                (ws_id, pol_id),
            )
            cur.execute(
                "UPDATE public.workspaces SET current_policy_id = %s, source_run_id = %s WHERE id = %s",
                (pol_id, run_id, ws_id),
            )
        return run_id, pol_id

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        _seed_workspace(conn, sys_ws, "system", 1)
        conn.commit()

    # 1. Deterministic AB/BA deadlock barrier across 3 scenarios:
    #    (a) recovery claim desk_claim_job(NULL) with a queued job,
    #    (b) recovery claim desk_claim_job(NULL) with a stale 3rd-attempt running job,
    #    (c) explicit claim desk_claim_job(job_id) with a queued job.
    #    Hold FOR UPDATE on workspaces(demo_ws) first (matching desk_rotate_demo), launch claim in another
    #    session, verify claim blocks on workspaces WITHOUT holding any row/write lock on desk_jobs,
    #    then update workspaces.retired_at + desk_jobs in the holder and commit -> zero deadlocks.
    generation = 1
    for scenario_idx, (mode, job_status, job_attempts) in enumerate(
        (
            ("recovery_queued", "queued", 0),
            ("recovery_stale_3", "running", 3),
            ("explicit_queued", "queued", 0),
        )
    ):
        demo_ws = uuid.uuid4()
        replacement_ws = uuid.uuid4()
        job_id = uuid.uuid4()
        retire_ts = base_rot_time + timedelta(days=scenario_idx)

        with psycopg.connect(desk_pg_db, autocommit=False) as conn:
            _, demo_pol_id = _seed_workspace(conn, demo_ws, "demo", generation)
            generation += 1
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.desk_jobs
                        (workspace_id, id, kind, input_hash, status, attempts, payload, updated_at)
                    VALUES (%s, %s, 'recompute_calls', %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        demo_ws,
                        job_id,
                        f"conc-barrier-{mode}",
                        job_status,
                        job_attempts,
                        json.dumps({"policy_id": str(demo_pol_id), "as_of": "2026-12-11"}),
                        datetime.now(timezone.utc) - timedelta(minutes=45)
                        if job_status == "running"
                        else datetime.now(timezone.utc),
                    ),
                )
            conn.commit()

        claim_pid: list[int] = []
        claim_pid_ready = threading.Event()
        claim_result: dict[str, object] = {}

        def _run_claim(target_arg: uuid.UUID | None) -> None:
            try:
                with psycopg.connect(desk_pg_db, autocommit=False) as c_claim:
                    with c_claim.cursor() as cur:
                        cur.execute("SELECT pg_backend_pid()")
                        claim_pid.append(int(cur.fetchone()[0]))
                        claim_pid_ready.set()
                        cur.execute("SET LOCAL lock_timeout = '5s'")
                        cur.execute("SET LOCAL statement_timeout = '10s'")
                        cur.execute("SET LOCAL ROLE service_role")
                        cur.execute("SELECT public.desk_claim_job(%s)", (target_arg,))
                        claim_result["value"] = cur.fetchone()[0]
                    c_claim.commit()
            except Exception as exc:  # noqa: BLE001
                claim_result["error"] = exc
                claim_pid_ready.set()

        with psycopg.connect(desk_pg_db, autocommit=False) as c_hold, psycopg.connect(
            desk_pg_db, autocommit=True
        ) as c_obs:
            with c_hold.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute("SET LOCAL statement_timeout = '10s'")
                cur.execute("SELECT id FROM public.workspaces WHERE id = %s FOR UPDATE", (demo_ws,))
                assert cur.fetchone() == (demo_ws,)

            arg = job_id if mode == "explicit_queued" else None
            t_claim = threading.Thread(target=_run_claim, args=(arg,), daemon=True)
            t_claim.start()
            assert claim_pid_ready.wait(timeout=5.0), f"{mode}: claim worker did not report PID"
            assert claim_pid, f"{mode}: claim worker failed before starting: {claim_result}"

            # Wait until claim worker is actively blocked waiting on c_hold's workspaces lock.
            blocked = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with c_obs.cursor() as cur:
                    cur.execute(
                        "SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted",
                        (claim_pid[0],),
                    )
                    if cur.fetchone()[0] > 0:
                        blocked = True
                        break
                if not t_claim.is_alive():
                    break
                time.sleep(0.02)
            assert blocked, f"{mode}: claim worker should block on workspaces lock held by rotation; got {claim_result}"

            # Crucial lock-order invariant: while blocked on workspaces, claim worker holds ZERO row/write locks on desk_jobs.
            with c_obs.cursor() as cur:
                cur.execute(
                    """
                    SELECT count(*)
                    FROM pg_locks
                    WHERE pid = %s
                      AND relation = 'public.desk_jobs'::regclass
                      AND (
                        locktype = 'tuple'
                        OR mode IN (
                          'RowShareLock',
                          'RowExclusiveLock',
                          'ShareUpdateExclusiveLock',
                          'ShareLock',
                          'ShareRowExclusiveLock',
                          'ExclusiveLock',
                          'AccessExclusiveLock'
                        )
                      )
                      AND granted
                    """,
                    (claim_pid[0],),
                )
                assert cur.fetchone()[0] == 0, f"{mode}: claim acquired desk_jobs lock before workspaces lock!"

            # Holder now retires demo_ws, updates its desk_jobs (exact desk_rotate_demo sequence), activates replacement, and commits.
            with c_hold.cursor() as cur:
                cur.execute(
                    "UPDATE public.workspaces SET retired_at = %s WHERE id = %s",
                    (retire_ts, demo_ws),
                )
                cur.execute(
                    """
                    UPDATE public.desk_jobs
                    SET status = 'failed',
                        last_error = 'workspace retired during nightly demo rotation',
                        updated_at = %s
                    WHERE workspace_id = %s
                      AND status IN ('queued', 'running')
                    """,
                    (retire_ts, demo_ws),
                )
                if mode == "explicit_queued":
                    cur.execute(
                        "INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', %s)",
                        (replacement_ws, generation),
                    )
                    generation += 1
            c_hold.commit()

            t_claim.join(timeout=5.0)
            assert not t_claim.is_alive(), f"{mode}: claim thread hung after holder committed"

        err = claim_result.get("error")
        assert not isinstance(err, errors.DeadlockDetected), f"{mode}: unexpected deadlock: {err}"
        if mode == "explicit_queued":
            assert isinstance(err, errors.ObjectNotInPrerequisiteState), f"Expected 55000 conflict, got {claim_result}"
            assert err.sqlstate == "55000"
            assert f"active_workspace_id={replacement_ws}" in (err.diag.message_hint or "")
        else:
            assert err is None, f"{mode}: recovery claim raised unexpected error: {err}"
            val = claim_result.get("value")
            assert isinstance(val, dict) and val.get("claimed") is False and val.get("reason") == "no_pending_jobs"

        # Clean up replacement_ws if created so next round / live rotation has a known active demo workspace.
        if mode == "explicit_queued":
            with psycopg.connect(desk_pg_db, autocommit=False) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE public.workspaces SET retired_at = %s WHERE id = %s",
                        (retire_ts, replacement_ws),
                    )
                conn.commit()

    # 2. Live concurrent execution of public.desk_rotate_demo(...) against public.desk_claim_job(NULL)
    #    and public.desk_claim_job(job_id) in parallel threads across multiple days.
    for round_idx, explicit_claim in enumerate((False, True, False, True)):
        rot_ts = base_rot_time + timedelta(days=10 + round_idx)
        with psycopg.connect(desk_pg_db, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM public.workspaces WHERE kind = 'demo' AND retired_at IS NULL LIMIT 1")
                row = cur.fetchone()
                if row is None:
                    active_demo = uuid.uuid4()
                    _, demo_pol = _seed_workspace(conn, active_demo, "demo", generation)
                    generation += 1
                else:
                    active_demo = row[0]
                    cur.execute("SELECT current_policy_id FROM public.workspaces WHERE id = %s", (active_demo,))
                    demo_pol = cur.fetchone()[0]
                queued_job_id = uuid.uuid4()
                cur.execute(
                    """
                    INSERT INTO public.desk_jobs
                        (workspace_id, id, kind, input_hash, status, attempts, payload)
                    VALUES (%s, %s, 'recompute_calls', %s, 'queued', 0, %s::jsonb)
                    """,
                    (
                        active_demo,
                        queued_job_id,
                        f"live-conc-{round_idx}",
                        json.dumps({"policy_id": str(demo_pol), "as_of": "2026-12-11"}),
                    ),
                )
            conn.commit()

        barrier = threading.Barrier(2)
        rot_out: dict[str, object] = {}
        claim_out: dict[str, object] = {}

        def _rot_worker() -> None:
            try:
                with psycopg.connect(desk_pg_db, autocommit=False) as c_rot:
                    with c_rot.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout = '5s'")
                        cur.execute("SET LOCAL statement_timeout = '10s'")
                        cur.execute("SET LOCAL ROLE desk_maintenance")
                        barrier.wait(timeout=5.0)
                        cur.execute("SELECT public.desk_rotate_demo(%s)", (rot_ts,))
                        rot_out["new_ws_id"] = cur.fetchone()[0]
                    c_rot.commit()
            except Exception as exc:  # noqa: BLE001
                rot_out["error"] = exc

        def _claim_worker() -> None:
            try:
                with psycopg.connect(desk_pg_db, autocommit=False) as c_cl:
                    with c_cl.cursor() as cur:
                        cur.execute("SET LOCAL lock_timeout = '5s'")
                        cur.execute("SET LOCAL statement_timeout = '10s'")
                        cur.execute("SET LOCAL ROLE service_role")
                        barrier.wait(timeout=5.0)
                        cur.execute("SELECT public.desk_claim_job(%s)", (queued_job_id if explicit_claim else None,))
                        claim_out["value"] = cur.fetchone()[0]
                    c_cl.commit()
            except Exception as exc:  # noqa: BLE001
                claim_out["error"] = exc

        t1 = threading.Thread(target=_rot_worker, daemon=True)
        t2 = threading.Thread(target=_claim_worker, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        assert not t1.is_alive() and not t2.is_alive()

        assert "error" not in rot_out, f"round {round_idx}: desk_rotate_demo failed: {rot_out}"
        new_ws_id = rot_out["new_ws_id"]
        assert new_ws_id != active_demo

        c_err = claim_out.get("error")
        assert not isinstance(c_err, errors.DeadlockDetected), f"round {round_idx}: deadlock in claim: {c_err}"
        if c_err is not None:
            assert explicit_claim, f"round {round_idx}: recovery claim should not raise: {c_err}"
            assert isinstance(c_err, errors.ObjectNotInPrerequisiteState)
            assert c_err.sqlstate == "55000"
            assert f"active_workspace_id={new_ws_id}" in (c_err.diag.message_hint or "")

        with psycopg.connect(desk_pg_db, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT retired_at FROM public.workspaces WHERE id = %s", (active_demo,))
                assert cur.fetchone()[0] == rot_ts
                cur.execute(
                    "SELECT status, last_error FROM public.desk_jobs WHERE workspace_id = %s AND id = %s",
                    (active_demo, queued_job_id),
                )
                st, err_txt = cur.fetchone()
                assert st == "failed"
                assert "nightly demo rotation" in (err_txt or "").lower()
            conn.commit()


def test_rotation_recomputes_cloned_snapshot_hash_and_preserves_source_provenance() -> None:
    """MEDIUM regression: rotation must recompute cloned call_snapshot content_hash and retain source_content_hash."""
    from datetime import date
    from decimal import Decimal
    import pandas as pd
    from risk.desk.calls import (
        build_call_list,
        compute_call_snapshot_content_hash,
        verify_call_snapshot_content_hash,
    )
    from risk.desk.contracts import (
        CallSnapshot,
        LtvBasis,
        PolicyItem,
        PolicySnapshot,
        PolicySourceKind,
        PolicyVersion,
    )
    from tests.desk.conftest import SCHEMA_SQL_PATH

    lifecycle_path = REPO_ROOT / "supabase" / "migrations" / "20261216_desk_lifecycle.sql"

    # 1. Both lifecycle migration and schema.sql must persist call calculation params + provenance
    #    and recompute content_hash in desk_rotate_demo instead of blindly copying v_sys_snap.content_hash.
    for label, path in (("lifecycle migration", lifecycle_path), ("schema.sql", SCHEMA_SQL_PATH)):
        sql_text = path.read_text(encoding="utf-8")
        rotate_fn = sql_text.split("create or replace function public.desk_rotate_demo(")[1].split(
            "create or replace function public.desk_purge_retired_demo("
        )[0].lower()
        assert "desk_call_snapshot_content_hash(" in rotate_fn, (
            f"{label}: desk_rotate_demo must recompute cloned call_snapshots.content_hash"
        )
        assert "source_content_hash" in rotate_fn, (
            f"{label}: desk_rotate_demo must retain v_sys_snap.content_hash separately as source_content_hash"
        )
        assert "v_sys_snap.ltv_basis" in rotate_fn and "v_sys_snap.stress_sessions" in rotate_fn, (
            f"{label}: desk_rotate_demo must pass original ltv_basis and stress_sessions into hash recomputation"
        )
        assert "source_call_snapshot_hash" in rotate_fn and "cloned_call_snapshot_hash" in rotate_fn, (
            f"{label}: workspace_rotated_from_system audit event must record source and cloned snapshot hashes"
        )

    # 2. Pure-Python verification: copying system content_hash onto a cloned workspace/policy fails verification,
    #    while recomputing with cloned identifiers + original calculation parameters matches build_call_list!
    as_of = date(2026, 12, 11)
    sys_ws_id = uuid.uuid4()
    sys_pol_id = uuid.uuid4()
    demo_ws_id = uuid.uuid4()
    demo_pol_id = uuid.uuid4()
    book_id = uuid.uuid4()
    run_id = uuid.uuid4()
    approved_at = datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc)

    prices = pd.DataFrame(
        [
            {"date": "2026-12-11", "ticker": "AAA", "exchange": "HOSE", "close": 20.0, "volume": 500_000, "value_vnd": 10_000_000_000.0},
            {"date": "2026-12-11", "ticker": "BBB", "exchange": "HOSE", "close": 10.0, "volume": 500_000, "value_vnd": 5_000_000_000.0},
        ]
    )
    accounts = [
        # Normal breached account
        {
            "account_id": "ACC-CLONE-1",
            "base_as_of": "2026-12-11",
            "loan_vnd": 340_000_000,
            "cash_vnd": 0,
            "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 50_000}],
        },
        # Very small LTV (< 1e-4 -> scientific notation in Python json.dumps)
        {
            "account_id": "ACC-CLONE-TINY",
            "base_as_of": "2026-12-11",
            "loan_vnd": 10_000,
            "cash_vnd": 200_000_000,
            "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 0}],
        },
        # Zero-loan account (0.0 LTV)
        {
            "account_id": "ACC-CLONE-ZERO",
            "base_as_of": "2026-12-11",
            "loan_vnd": 0,
            "cash_vnd": 100_000_000,
            "positions": [{"ticker": "BBB", "exchange": "HOSE", "quantity": 10_000}],
        },
        # DATA_MISSING account (null LTVs + missing_tickers)
        {
            "account_id": "ACC-CLONE-MISS",
            "base_as_of": "2026-12-11",
            "loan_vnd": 50_000_000,
            "cash_vnd": 0,
            "positions": [{"ticker": "ZZZ", "exchange": "HNX", "quantity": 1_000}],
        },
    ]

    risk_cfg = {
        "stress_test": {"call_ltv": 0.70, "force_sell_ltv": 0.85},
        "price_bands": {"HOSE": 0.07, "HNX": 0.10, "UPCoM": 0.15},
    }
    # Custom non-default calculation parameter: stress_sessions=2.
    desk_cfg = {"calls": {"ltv_basis": "approved_collateral", "stress_sessions": 2}}

    sys_policy = PolicySnapshot(
        version=PolicyVersion(
            workspace_id=sys_ws_id,
            id=sys_pol_id,
            version=2,
            parent_id=None,
            batch_id=uuid.uuid4(),
            as_of=as_of,
            approved_by=uuid.uuid4(),
            approved_at=approved_at,
            source_kind=PolicySourceKind.APPROVED_BATCH,
        ),
        items=(
            PolicyItem(workspace_id=sys_ws_id, policy_id=sys_pol_id, exchange="HOSE", ticker="AAA", ratio_pct=Decimal("40.00")),
            PolicyItem(workspace_id=sys_ws_id, policy_id=sys_pol_id, exchange="HOSE", ticker="BBB", ratio_pct=Decimal("50.00")),
        ),
    )
    sys_snap = build_call_list(as_of, accounts, prices, sys_policy, risk_cfg, desk_cfg, book_id=book_id, run_id=run_id)
    assert sys_snap.ltv_basis == LtvBasis.APPROVED_COLLATERAL
    assert sys_snap.stress_sessions == 2
    assert sys_snap.source_content_hash is None
    assert verify_call_snapshot_content_hash(sys_snap, policy_version=2) is True

    # Copying system content_hash onto cloned workspace/policy (version=1) MUST fail verification!
    bad_clone = CallSnapshot(
        workspace_id=demo_ws_id,
        id=uuid.uuid4(),
        as_of=sys_snap.as_of,
        policy_id=demo_pol_id,
        book_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        data_mode=sys_snap.data_mode,
        rows=sys_snap.rows,
        content_hash=sys_snap.content_hash,
        ltv_basis=sys_snap.ltv_basis,
        stress_sessions=sys_snap.stress_sessions,
        source_content_hash=sys_snap.content_hash,
    )
    assert verify_call_snapshot_content_hash(bad_clone, policy_version=1) is False

    # Recomputing hash with cloned identifiers + original calculation parameters matches full build_call_list!
    cloned_policy = PolicySnapshot(
        version=PolicyVersion(
            workspace_id=demo_ws_id,
            id=demo_pol_id,
            version=1,
            parent_id=None,
            batch_id=None,
            as_of=as_of,
            approved_by=None,
            approved_at=approved_at,
            source_kind=PolicySourceKind.CLONED_SYSTEM,
        ),
        items=(
            PolicyItem(workspace_id=demo_ws_id, policy_id=demo_pol_id, exchange="HOSE", ticker="AAA", ratio_pct=Decimal("40.00")),
            PolicyItem(workspace_id=demo_ws_id, policy_id=demo_pol_id, exchange="HOSE", ticker="BBB", ratio_pct=Decimal("50.00")),
        ),
    )
    recomputed = build_call_list(as_of, accounts, prices, cloned_policy, risk_cfg, desk_cfg)
    recomputed_hash = compute_call_snapshot_content_hash(
        workspace_id=demo_ws_id,
        as_of=sys_snap.as_of,
        policy_id=demo_pol_id,
        policy_version=1,
        ltv_basis=sys_snap.ltv_basis,
        stress_sessions=sys_snap.stress_sessions,
        data_mode=sys_snap.data_mode,
        rows=sys_snap.rows,
    )
    assert recomputed_hash == recomputed.content_hash
    assert recomputed_hash != sys_snap.content_hash
    valid_clone = bad_clone.model_copy(update={"content_hash": recomputed_hash})
    assert verify_call_snapshot_content_hash(valid_clone, policy_version=1) is True
    assert valid_clone.source_content_hash == sys_snap.content_hash


def test_pg_rotation_cloned_snapshot_hash_verifies_against_recomputed_call_list(desk_pg_db: str) -> None:
    """MEDIUM PG regression: desk_rotate_demo recomputes cloned call_snapshots.content_hash matching Python build_call_list."""
    from datetime import date
    from decimal import Decimal
    import pandas as pd
    import psycopg
    from psycopg.rows import dict_row
    from risk.desk.calls import build_call_list, verify_call_snapshot_content_hash
    from risk.desk.contracts import (
        CallSnapshot,
        LtvBasis,
        PolicyItem,
        PolicySnapshot,
        PolicySourceKind,
        PolicyVersion,
    )
    from scripts.reset_desk_sandbox import rotate_demo_workspace

    as_of = date(2026, 12, 11)
    rot_time = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)
    sys_ws = uuid.uuid4()
    sys_run_id = uuid.uuid4()
    sys_pol_v1_id = uuid.uuid4()
    sys_pol_v2_id = uuid.uuid4()
    sys_batch_id = uuid.uuid4()
    sys_book_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    approved_at = datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc)

    prices = pd.DataFrame(
        [
            {"date": "2026-12-11", "ticker": "AAA", "exchange": "HOSE", "close": 20.0, "volume": 500_000, "value_vnd": 10_000_000_000.0},
            {"date": "2026-12-11", "ticker": "BBB", "exchange": "HOSE", "close": 10.0, "volume": 500_000, "value_vnd": 5_000_000_000.0},
        ]
    )
    accounts = [
        {
            "account_id": "ACC-PG-CLONE-1",
            "base_as_of": "2026-12-11",
            "loan_vnd": 340_000_000,
            "cash_vnd": 0,
            "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 50_000}],
        },
        {
            "account_id": "ACC-PG-TINY",
            "base_as_of": "2026-12-11",
            "loan_vnd": 10_000,
            "cash_vnd": 200_000_000,
            "positions": [{"ticker": "AAA", "exchange": "HOSE", "quantity": 0}],
        },
        {
            "account_id": "ACC-PG-ZERO",
            "base_as_of": "2026-12-11",
            "loan_vnd": 0,
            "cash_vnd": 100_000_000,
            "positions": [{"ticker": "BBB", "exchange": "HOSE", "quantity": 10_000}],
        },
        {
            "account_id": "ACC-PG-MISS",
            "base_as_of": "2026-12-11",
            "loan_vnd": 50_000_000,
            "cash_vnd": 0,
            "positions": [{"ticker": "ZZZ", "exchange": "HNX", "quantity": 1_000}],
        },
    ]
    risk_cfg = {
        "stress_test": {"call_ltv": 0.70, "force_sell_ltv": 0.85},
        "price_bands": {"HOSE": 0.07, "HNX": 0.10, "UPCoM": 0.15},
    }
    # Use non-default stress_sessions=2 to verify original calculation parameters are retained and hashed!
    desk_cfg = {"calls": {"ltv_basis": "approved_collateral", "stress_sessions": 2}}

    sys_policy = PolicySnapshot(
        version=PolicyVersion(
            workspace_id=sys_ws,
            id=sys_pol_v2_id,
            version=2,
            parent_id=sys_pol_v1_id,
            batch_id=sys_batch_id,
            as_of=as_of,
            approved_by=checker_id,
            approved_at=approved_at,
            source_kind=PolicySourceKind.APPROVED_BATCH,
        ),
        items=(
            PolicyItem(workspace_id=sys_ws, policy_id=sys_pol_v2_id, exchange="HOSE", ticker="AAA", ratio_pct=Decimal("40.00")),
            PolicyItem(workspace_id=sys_ws, policy_id=sys_pol_v2_id, exchange="HOSE", ticker="BBB", ratio_pct=Decimal("50.00")),
        ),
    )
    sys_snap = build_call_list(
        as_of, accounts, prices, sys_policy, risk_cfg, desk_cfg, book_id=sys_book_id, run_id=sys_run_id
    )

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'system', 1)", (sys_ws,))
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES (%s, %s, %s, 'sys-clone-hash-1', '{}'::jsonb, 'full_market_live', 'v1', 'cfg-1')
                """,
                (sys_ws, sys_run_id, as_of),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, as_of, approved_at, source_kind)
                VALUES (%s, %s, 1, %s, %s, 'bootstrap')
                """,
                (sys_ws, sys_pol_v1_id, as_of, approved_at),
            )
            cur.execute(
                """
                INSERT INTO public.batches
                    (workspace_id, id, maker_id, base_policy_id, run_id, revision, status, checker_id)
                VALUES (%s, %s, %s, %s, %s, 2, 'approved', %s)
                """,
                (sys_ws, sys_batch_id, maker_id, sys_pol_v1_id, sys_run_id, checker_id),
            )
            cur.execute(
                """
                INSERT INTO public.policy_versions
                    (workspace_id, id, version, parent_id, batch_id, as_of, approved_by, approved_at, source_kind)
                VALUES (%s, %s, 2, %s, %s, %s, %s, %s, 'approved_batch')
                """,
                (sys_ws, sys_pol_v2_id, sys_pol_v1_id, sys_batch_id, as_of, checker_id, approved_at),
            )
            cur.execute(
                """
                INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
                VALUES (%s, %s, 'HOSE', 'AAA', 40.00), (%s, %s, 'HOSE', 'BBB', 50.00)
                """,
                (sys_ws, sys_pol_v2_id, sys_ws, sys_pol_v2_id),
            )
            cur.execute(
                "UPDATE public.workspaces SET current_policy_id = %s, source_run_id = %s WHERE id = %s",
                (sys_pol_v2_id, sys_run_id, sys_ws),
            )
            cur.execute(
                """
                INSERT INTO public.loan_books
                    (workspace_id, id, as_of, source_kind, seed, accounts, content_hash)
                VALUES (%s, %s, %s, 'synthetic', 42, %s::jsonb, 'book-clone-hash-1')
                """,
                (sys_ws, sys_book_id, as_of, json.dumps(accounts)),
            )
            cur.execute(
                """
                INSERT INTO public.call_snapshots
                    (workspace_id, id, as_of, policy_id, book_id, run_id, data_mode, rows, content_hash, ltv_basis, stress_sessions)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                """,
                (
                    sys_ws,
                    sys_snap.id,
                    as_of,
                    sys_pol_v2_id,
                    sys_book_id,
                    sys_run_id,
                    sys_snap.data_mode,
                    json.dumps([r.model_dump(mode="json") for r in sys_snap.rows]),
                    sys_snap.content_hash,
                    sys_snap.ltv_basis.value,
                    sys_snap.stress_sessions,
                ),
            )
        conn.commit()

    rot_res = rotate_demo_workspace(rot_time, database_url=desk_pg_db, prebuild_call_export=True)
    new_ws_id = uuid.UUID(rot_res["active_workspace_id"])

    with psycopg.connect(desk_pg_db, autocommit=False, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM public.policy_versions WHERE workspace_id = %s", (new_ws_id,))
            cloned_pv = PolicyVersion.model_validate(cur.fetchone())
            cur.execute(
                "SELECT * FROM public.policy_items WHERE workspace_id = %s AND policy_id = %s ORDER BY ticker",
                (new_ws_id, cloned_pv.id),
            )
            cloned_items = tuple(PolicyItem.model_validate(r) for r in cur.fetchall())
            cur.execute("SELECT * FROM public.call_snapshots WHERE workspace_id = %s", (new_ws_id,))
            cloned_snap = CallSnapshot.model_validate(cur.fetchone())
            cur.execute(
                """
                SELECT after_state FROM public.audit_log
                WHERE workspace_id = %s AND action = 'workspace_rotated_from_system'
                """,
                (new_ws_id,),
            )
            rot_audit = cur.fetchone()["after_state"]
        conn.commit()

    assert cloned_pv.version == 1
    assert cloned_pv.source_kind == PolicySourceKind.CLONED_SYSTEM
    assert cloned_snap.workspace_id == new_ws_id
    assert cloned_snap.policy_id == cloned_pv.id
    assert cloned_snap.ltv_basis == LtvBasis.APPROVED_COLLATERAL
    assert cloned_snap.stress_sessions == 2
    assert cloned_snap.content_hash != sys_snap.content_hash
    assert cloned_snap.source_content_hash == sys_snap.content_hash
    assert verify_call_snapshot_content_hash(cloned_snap, policy_version=cloned_pv.version) is True

    # Recompute from scratch using Python build_call_list with the cloned identifiers + original calculation params.
    cloned_policy = PolicySnapshot(version=cloned_pv, items=cloned_items)
    recomputed = build_call_list(
        as_of,
        accounts,
        prices,
        cloned_policy,
        risk_cfg,
        desk_cfg,
        book_id=cloned_snap.book_id,
        run_id=cloned_snap.run_id,
    )
    assert cloned_snap.content_hash == recomputed.content_hash
    assert rot_audit["source_call_snapshot_id"] == str(sys_snap.id)
    assert rot_audit["source_call_snapshot_hash"] == sys_snap.content_hash
    assert rot_audit["cloned_call_snapshot_id"] == str(cloned_snap.id)
    assert rot_audit["cloned_call_snapshot_hash"] == cloned_snap.content_hash
