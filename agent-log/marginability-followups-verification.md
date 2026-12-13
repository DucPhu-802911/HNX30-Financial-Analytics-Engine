# Marginability follow-up verification

## Review-gate follow-up (2026-12-13)

The previous implementation was retained and its artifacts rebuilt again. The collection
failure is fixed by `agent-log/conftest.py`, which excludes only `pytest-*` scratch
trees before traversal. `agent-log/.gitignore` excludes generated scratch directories
from Git status; no directories were deleted or permissions changed. Both verification
runners now use hidden scratch directories, which pytest does not discover by default.

`tests/test_agent_log_collection.py` reproduces the review runner's denied directory
access by replacing `os.scandir` in a child process, without changing filesystem ACLs.
It also verifies that a normal test file in the same directory remains collectable.
The regression failed before the collection rule and passed afterward. No repository
tests were weakened, skipped, or deleted.

Commands below were run in this follow-up. Python commands used
`$env:PYTHONDONTWRITEBYTECODE='1'; $env:OMP_NUM_THREADS='1'`.

| Exact command | Observed result |
|---|---|
| `python -m pytest tests/test_agent_log_collection.py -q -p no:cacheprovider` | Initial readable-directory probe: 1 passed; after adding simulated denial: 1 passed, 1 failed |
| `python -m pytest --collect-only -q -p no:cacheprovider agent-log` | No tests collected, exit 5; scratch directories were readable in this process |
| `python -m pytest tests/test_agent_log_collection.py -q -p no:cacheprovider --basetemp=agent-log/.pytest-tmp/collection-red` | 2 setup errors because the basetemp parent did not exist; 0 tests passed |
| `python -m pytest tests/test_agent_log_collection.py -q -p no:cacheprovider --basetemp=agent-log/.pytest-red` | Before fix: 1 passed, 1 failed with simulated PermissionError |
| `python -m pytest tests/test_agent_log_collection.py -q -p no:cacheprovider --basetemp=agent-log/.pytest-green` | After fix: 2 passed, 0 failed |
| `python agent-log/check_marginability_before_fix.py` | 0 passed, 3 expected failures against merged HEAD sources |
| `python -m pytest tests/test_marginability_train.py tests/test_marginability_score.py tests/test_marginability_features.py -q -p no:cacheprovider --basetemp=agent-log/.pytest-model` | 22 passed, 0 failed |
| `python agent-log/run_pytest.py` | Full root discovery: 398 passed, 0 failed, 0 collection errors, 80.89 seconds |
| `python scripts/secret_scan.py` | Passed before and after rebuilding: 0 findings in 478 tracked files |
| `git diff --check` | Passed |

The full-suite runner still disables automatic loading of the repository environment
file and isolates temporary Git discovery; it does not restrict collection to `tests/`.
Its complete pytest arguments are `-q -p no:cacheprovider --basetemp=agent-log/.pytest-full`.

The following real rebuild commands all exited 0:
`python -m risk.marginability.features`, `python scripts/train_marginability.py`, and
`python scripts/build_dashboard_data.py --marginability-only`.
The feature rebuild produced 13,758 rows and 61 features; its Parquet remains byte-for-byte
unchanged relative to HEAD. Logistic regression won on 31 included folds with macro PR-AUC
0.313585 versus HGB 0.284023, exceeding the 0.01 tie band by a total model gap of 0.029562.
P@20 was 0.217742 versus 0.214516; Brier after training-only LR prior-odds correction was
0.029258 versus 0.027914. Model size is 4,508 bytes. Only the dashboard's `marginability`
section differs from HEAD; its 50 scores use as_of 2026-12-11, after the model's latest
matured-label announcement of 2026-10-08.

The web build was attempted again with the existing env-read/output guard:
`$env:NODE_OPTIONS='--require "'+(Resolve-Path agent-log/build_guard.cjs).Path+'"'; Set-Location web; npm run build -- --outDir ../agent-log/web-dist --configLoader runner`.
PowerShell rejected `npm.ps1` with `PSSecurityException` before npm ran (exit 1).
No alternate launcher or policy change was attempted. Frontend compilation remains unverified.

## Previous run record

The checkout already contained partial implementation and regression tests when this run began.
The merged-source regression runner executes the relevant HEAD modules in memory without
replacing working-tree files. Its three failures confirm the original model-selection and
percentile-universe regressions. No commit, push, branch switch, dependency installation,
production API write, or production database write was performed.

## Commands and results

Python checks used PowerShell settings `$env:OMP_NUM_THREADS='1'` and
`$env:PYTHONDONTWRITEBYTECODE='1'`. Test scratch directories stayed under `agent-log`.

| Exact command | Result |
|---|---|
| `python agent-log/check_marginability_before_fix.py` | 0 passed, 3 expected failures against HEAD: selector missing, pipeline selection missing, serving percentile mismatch |
| `python -m pytest tests/test_marginability_train.py tests/test_marginability_score.py tests/test_marginability_features.py -q -p no:cacheprovider --basetemp=agent-log/pytest-marginability` | 20 passed, 0 failed |
| `python -m pytest tests/test_marginability_score.py::test_refresh_marginability_preserves_other_dashboard_sections -q -p no:cacheprovider --basetemp=agent-log/pytest-refresh-red` | 0 passed, 1 expected failure before adding the refresh function |
| `python -m pytest tests/test_marginability_train.py tests/test_marginability_score.py tests/test_marginability_features.py -q -p no:cacheprovider --basetemp=agent-log/pytest-marginability-green` | 21 passed, 0 failed |
| `python -m pytest tests/test_marginability_train.py::test_shipped_model_eval_and_dashboard_agree_on_selection -q -p no:cacheprovider --basetemp=agent-log/pytest-artifacts-red` | 0 passed, 1 expected failure before rebuilding artifacts |
| `python agent-log/run_pytest.py` (initial run) | 395 passed, 1 failed: the non-Git temporary-directory test discovered the enclosing checkout |
| `python agent-log/run_pytest.py` (after scratch Git isolation) | 396 passed, 0 failed, 57.39 seconds |
| `python scripts/secret_scan.py` | 0 findings across 478 tracked files; run before and after artifact rebuilding |
| `git diff --check` | Passed |

`run_pytest.py` disables automatic loading of the user's repository environment file.
Explicit synthetic env-loader tests remain intact. It sets `GIT_CEILING_DIRECTORIES`
to `agent-log`, so scratch directories behave like pytest's usual temporary directories
outside a Git repository. No existing test was weakened, skipped, or deleted.

## Real artifact rebuilds

All three commands completed successfully using local data:

```powershell
python -m risk.marginability.features
python scripts/train_marginability.py
python scripts/build_dashboard_data.py --marginability-only
```

The feature rebuild produced 13,758 rows and 61 features, dropping 2,135 rows for missing
price history. The regenerated Parquet is unchanged relative to HEAD; its audit timestamp
was refreshed. Training evaluated 38 primary folds, included 31 in macro averages, and
excluded 7 sparse folds. Logistic regression won with macro PR-AUC 0.313585 against HGB
0.284023, a 0.029562 gap exceeding the configured 0.01 tie band. Their P@20 values are
0.217742 and 0.214516; pooled Brier scores are 0.029258 and 0.027914 after the training-only
LR prior-odds correction. That correction assumes a prior shift; it does not guarantee
out-of-sample empirical calibration. HGB tuning remains inside matured training windows.

The saved model is 4,508 bytes and trained on 11,510 rows with 367 positives. The latest
training label announcement is 2026-10-08. Dashboard scoring remains at 2026-12-11 with
50 top scores. A JSON comparison against HEAD confirmed that `marginability` was the
only changed top-level dashboard section. Artifact selection, configuration hash,
calibration metadata, and the training cutoff are checked by the full suite.

## Blocked web build

Attempted from the repository root:

```powershell
$env:NODE_OPTIONS='--require "'+(Resolve-Path agent-log/build_guard.cjs).Path+'"'
Set-Location web
npm run build -- --outDir ../agent-log/web-dist --configLoader runner
```

The guard would prevent local env-file reads and redirect TypeScript build state into
`agent-log`; the Vite flags likewise keep output inside the allowed paths. PowerShell
rejected `npm.ps1` before npm ran: `PSSecurityException`, script execution disabled.
Neither TypeScript nor Vite completed. No alternate shell, execution-policy change,
or alternate npm launcher was used to bypass the denial.

## Retained scratch outputs

The attempt to remove generated pytest scratch directories and raw command logs under
`agent-log` was rejected by tool policy before execution (`blocked by policy`). Those
files remain in the working tree. No alternate deletion method was attempted.
