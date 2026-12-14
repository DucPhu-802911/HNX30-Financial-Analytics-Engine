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
