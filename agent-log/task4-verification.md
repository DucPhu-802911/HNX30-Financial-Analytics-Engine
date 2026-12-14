# Task 4 verification

Work was limited to Task 4 and left uncommitted in the working tree. The checkout
already contained a Task 4 draft when this run started. The plan and cited spec
were read; `CLAUDE.md` was absent. No live Supabase or Render requests were made.
The earlier migration and schema bootstrap were restored to their merged content
after moving the draft SQL additions into `20261214_desk_transitions.sql`.

The existing `agent-log/run_pytest.py` wrapper disables automatic local environment
file loading and pytest caching. Every invocation below overrides its temporary
directory to remain inside the checkout. No tests were removed or weakened.

## Exact pytest invocations and observed results

1. `python -B agent-log/run_pytest.py tests/desk/test_auth.py tests/desk/test_workflow.py tests/desk/test_api.py --basetemp=agent-log/task4-pytest -ra`
   Initial draft: **9 passed, 3 skipped**. After regression tests, before fixes:
   **8 failed, 9 passed, 3 skipped**. Failures covered legacy service JWT exposure,
   admin error sanitization, secret-key headers, Auth pagination, the additive
   migration, no-store validation errors, transport failures and bounded CALL reads.
2. `python -B agent-log/run_pytest.py tests/desk/test_workflow.py --basetemp=agent-log/task4-pytest -ra`
   Before migration relocation: **1 failed, 2 passed, 9 skipped**. After relocation
   and further database test additions: **3 passed, 13 skipped**.
3. `python -B agent-log/run_pytest.py tests/desk/test_auth.py tests/desk/test_workflow.py tests/desk/test_api.py tests/test_api_dual_mode.py --basetemp=agent-log/task4-pytest -ra`
   First run: **23 passed, 13 skipped**. After membership/bootstrap additions:
   **24 passed, 14 skipped**.
4. `python -B agent-log/run_pytest.py tests/desk/test_auth.py::test_demo_setup_requires_membership_configuration_before_auth_writes tests/desk/test_workflow.py::test_bootstrap_is_audited_as_system_not_human_approval --basetemp=agent-log/task4-pytest -ra`
   Before setup fix: **1 failed, 1 skipped**.
5. `python -B agent-log/run_pytest.py --basetemp=agent-log/pytest-task4-full --ignore=agent-log/task4-pytest -ra`
   **1 failed, 504 passed, 23 skipped**. The telemetry test's intended non-Git
   scratch directory inherited this checkout's Git root because temporary files
   must stay inside the checkout. No application or test change was made for this.
6. `python -B agent-log/run_pytest.py tests/test_honest_telemetry.py::test_resolve_build_run_id_uses_github_env_or_git_or_unknown --basetemp=agent-log/task4-pytest -ra`
   With the Git discovery ceiling below: **1 passed**.
7. `python -B agent-log/run_pytest.py tests/desk/test_api.py::test_policy_snapshot_never_silently_truncates --basetemp=agent-log/task4-pytest`
   Before the bounded-read fix: **1 failed**.
8. `python -B agent-log/run_pytest.py --basetemp=agent-log/pytest-task4-final --ignore=agent-log/task4-pytest -ra`
   Final full suite: **507 passed, 24 skipped, 0 failed** in **75.34 seconds**.
   Raw final output: `agent-log/task4-full-final.txt`.

For invocations 6 and 8, the process environment was temporarily set as follows
and restored afterward. This prevents scratch directories from discovering their
parent Git checkout while retaining normal Git detection at the repository root:

```powershell
$task4GitCeiling = $env:GIT_CEILING_DIRECTORIES
$env:GIT_CEILING_DIRECTORIES = Join-Path (Get-Location) 'agent-log'
# Run the listed pytest command.
$env:GIT_CEILING_DIRECTORIES = $task4GitCeiling
```

All database tests skipped explicitly because `DESK_TEST_DATABASE_URL` was unset.
SQL behavior, race outcomes, rollback and permissions have **not** been verified
locally. Those regression tests were written before their fixes, but a database
red/green run was unavailable. CI already runs `pytest tests/desk -v` using its
PostgreSQL service; its fixture now applies both migrations.

## Other checks and limitations

- `Set-Location web; npm run build; Set-Location ..` was attempted with the existing
  `agent-log/build_guard.cjs` preloaded through `NODE_OPTIONS` to prevent local env
  reads and keep TypeScript scratch output in `agent-log`. PowerShell rejected
  `npm.ps1` under its execution policy. The build did not run; no policy change or
  alternate launcher was used after the denial.
- `python -B scripts/secret_scan.py`: **0 findings in 514 tracked files**.
- `python -B scripts/secret_scan.py --paths api/desk_auth.py api/desk_routes.py docs/desk_workflow.md risk/desk/workflow.py scripts/setup_desk_demo_auth.py supabase/migrations/20261214_desk_transitions.sql tests/desk/test_api.py tests/desk/test_auth.py tests/desk/test_workflow.py`:
  **0 findings in 9 new source files**.
- `git diff --check`: passed.
- No dependency additions, commits, pushes, branch switches, live migrations or
  live Auth provisioning were performed. `render.yaml` is outside the allowed
  globs and was not edited; deployment configuration is documented instead.
