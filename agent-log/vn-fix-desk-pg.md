# Desk PostgreSQL CI Failure Analysis (`vn-fix-desk-pg`)

Root-cause classification and fix record for the 5 PostgreSQL-backed desk test failures in CI job `test-desk-postgres` (first seen on `main` at `vn-p3-t4` on 2026-12-14 because `DESK_TEST_DATABASE_URL` was unset locally).

## Failure 1: `tests/desk/test_workflow.py::test_roles_override_reason_and_regulatory_lock`
- **Error:** `psycopg.errors.InsufficientPrivilege: permission denied for table workspace_members`
- **Verdict:** **TEST bug** (production SQL grants are correct and must not be weakened).
- **Evidence:**
  - `supabase/migrations/20261213_desk_workflow.sql` (commit `c01213e`, `vn-p3-t1`, lines 1192–1227) revokes all privileges on `public.workspace_members` and `public.desk_runs` from `public, anon, authenticated, service_role` and grants `SELECT` only to `service_role`.
  - Commit `25dc011` (`vn-p3-t4`) added `_seed_demo_workspace` and `_call_transition` in `tests/desk/test_workflow.py` on an `autocommit=False` connection. `_seed_demo_workspace` ended with an uncommitted `SELECT` on `public.proposals` (leaving `conn` in `INTRANS`). When `_call_transition` subsequently entered `with conn.transaction():`, psycopg3 opened a `SAVEPOINT` inside that outer transaction; `SET LOCAL ROLE service_role` persisted past `RELEASE SAVEPOINT` onto the outer transaction, causing later owner fixture DML (`UPDATE public.workspace_members ...`) to execute as `service_role`.
- **Fix:** Commit at the end of `_seed_demo_workspace` when `not conn.autocommit`; in `_call_transition`, commit any open `TransactionStatus.INTRANS` before entering `with conn.transaction():` so each RPC runs in a top-level transaction, and explicitly execute `RESET ROLE` before returning. No production grants changed.

## Failure 2: `tests/desk/test_workflow.py::test_refresh_and_concurrent_approval_are_atomic`
- **Error:** `psycopg.errors.InsufficientPrivilege: permission denied for table desk_runs`
- **Verdict:** **TEST bug** (production SQL grants are correct).
- **Evidence:** Same root cause as Failure 1 — `20261213_desk_workflow.sql` (commit `c01213e`) intentionally restricts `service_role` to `SELECT` on `public.desk_runs`. Commit `25dc011` (`vn-p3-t4`) left the outer transaction open after `_seed_demo_workspace` and subsequent `SELECT` checks, causing `_call_transition`'s `SET LOCAL ROLE service_role` to leak out of its `SAVEPOINT` into the later owner fixture `INSERT INTO public.desk_runs`.
- **Fix:** Resolved by the same `_seed_demo_workspace` / `_call_transition` transaction-boundary fix in `tests/desk/test_workflow.py`.

## Failure 3: `tests/desk/test_workflow.py::test_reject_resubmit_and_idempotency`
- **Error:** `psycopg.errors.InsufficientPrivilege: permission denied for table desk_runs`
- **Verdict:** **TEST bug** (production SQL grants are correct).
- **Evidence:** Same root cause as Failures 1 & 2 — `20261213_desk_workflow.sql` (commit `c01213e`) intentionally restricts `service_role` to `SELECT` on `public.desk_runs`. Commit `25dc011` (`vn-p3-t4`) ran uncommitted `SELECT` queries between `_call_transition` calls (e.g. checking `decisions` and `workspaces`), causing `_call_transition` to run inside a `SAVEPOINT` and leak `SET LOCAL ROLE service_role` into the later fixture `INSERT INTO public.desk_runs`.
- **Fix:** Resolved by the same `_seed_demo_workspace` / `_call_transition` transaction-boundary fix in `tests/desk/test_workflow.py`.

## Failure 4: `tests/desk/test_workflow.py::test_complete_migration_chain_and_schema_bootstrap_parity`
- **Error:** `psycopg.ProgrammingError: only '%s', '%b', '%t' are allowed as placeholders, got '%''` inside `_introspect`
- **Verdict:** **TEST bug** (invalid psycopg3 parameter placeholder escaping in introspection SQL).
- **Evidence:** Commit `de74b0e` (`vn-p3-t4`) added `test_complete_migration_chain_and_schema_bootstrap_parity` with two parameterized `cur.execute(sql, params)` queries inside `_introspect` containing unescaped literal `%` characters: `p.proname LIKE 'desk_%'` (with `(list(roles),)`) and `format('public.%I', t.tbl_name)` (with `(list(all_desk_tables), list(roles), list(privs))`). psycopg3 parses `%` whenever `params` is passed.
- **Fix:** Escaped literal `%` to `%%` (`LIKE 'desk_%%'` and `format('public.%%I', t.tbl_name)`) in `tests/desk/test_workflow.py`, preserving the strict full schema/function/grant/trigger parity check between migration chain and `supabase/schema.sql`.

## Failure 5: `tests/desk/test_pipeline.py::test_daily_publish_retries_and_approval_refresh`
- **Error:** `psycopg.errors.InvalidParameterValue: Previously applied desk_run ... has a different proposal payload` raised by `public.desk_refresh_proposals` called from `public.desk_publish_run`.
- **Verdict:** **TEST bug** (outdated payload shape). Production SQL is correct and unchanged.
- **Evidence:**
  - The test bootstrapped Policy v1 with `base_policy_id: null` and no `bootstrap_policy.id`, then retried the same `input_hash` with `base_policy_id` set to the DB-generated policy id. The two requests carry different proposal payloads under one run hash, so `desk_refresh_proposals` correctly rejects the retry with `22023`.
  - The real publisher cannot produce that pair: `scripts/build_desk_state.py` derives the bootstrap id deterministically (`uuid5(NAMESPACE_URL, "desk:bootstrap-policy:{ws}:{as_of}")`, line ~496), sends it as `bootstrap_policy.id` (line ~518), and includes `base_policy_id` and the proposal digest in the run hash (lines ~657-658). A same-hash retry therefore always resends identical proposal rows.
  - A first-round attempt to relax the SQL idempotency hash (canonicalising resolved rows, new migration) was rejected by cross-vendor review: it changed the production contract, broke exact replays across policy changes and legacy bootstrap retries, and made the hash DateStyle-dependent. It was reverted; no migration is added.
- **Attribution (git log -S):** the replay check that raises 22023 came with `faaccf6` (vn-p3-t2, `desk_refresh_proposals` in `20261213_desk_workflow.sql`); the test and its null-`base_policy_id` bootstrap fixture, together with the publisher's deterministic `desk:bootstrap-policy` id, came with `65b61e6` (vn-p3-t6); the proposal digest in the run hash came with `9db19b0` (vn-p3-t6). So Failure 5 started at vn-p3-t6, after Failures 1-4 (vn-p3-t4: `25dc011`, `de74b0e`).
- **Fix:** the test now builds the bootstrap payload like the publisher (deterministic `bootstrap_policy.id`, proposal rows carrying that id) for both the system and demo workspace, and asserts the returned policy id equals the deterministic id. The existing negative case (a genuinely different payload under an existing run) still raises.

## Result
- `pytest tests/desk -q` with `DESK_TEST_DATABASE_URL` set (local PostgreSQL 16): 194 passed, 0 failed, 0 skipped.
- Full suite `pytest -q` (same environment, at `b4833bc`): 596 passed, 0 failed.
- `python scripts/secret_scan.py` at `b4833bc`: `secret-scan: OK - 0 findings in 558 tracked file(s).`
- Final-tree coverage: the tracked-file count changes whenever `main` gains data commits, so the number above is tied to that revision. The fleet merge step re-runs the same gate (`pytest -q`, `scripts/secret_scan.py`, web build) on the final rebased tree before it fast-forwards `main`, and refuses the merge if any check fails.
- No production SQL, grants or schema changed.
