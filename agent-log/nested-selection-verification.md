# Nested family-selection verification

The working tree already contained the nested family-selection implementation and
its outer-fold regression tests at the start of this run. Those changes were
preserved and reviewed. This run added a regression for default production label
maturity, observed its failure, then fixed `train_final` to apply the existing
`as_of < cutoff AND next_list_announce_date <= cutoff` filter with today's date
when no explicit cutoff is supplied. The explicit-cutoff case already passed.
The outer-fold test now checks feature/label alignment and prediction invariance
after changing the held-out labels. The macro-metric test covers the selected
procedure as well as the fixed families and baselines.

Production selection and per-fold family/HGB selection use the same nested
chronological selector. Section 6 leads with selected-procedure metrics and
reports the picked family for each fold and aggregate counts. Removed the
unqualified claim that the resulting estimates are unbiased.

All Python commands below ran from the repository root with:

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; $env:OMP_NUM_THREADS='1'
```

| Exact command | Observed result |
|---|---|
| `python -m pytest tests/test_marginability_train.py::test_production_selector_receives_only_matured_rows -q -p no:cacheprovider --basetemp="$env:TEMP/vn-p2-nested-red"` | Before the maturity fix: 1 failed, 1 passed |
| `python -m pytest tests/test_marginability_train.py -q -p no:cacheprovider --basetemp="$env:TEMP/vn-p2-nested-green"` | After the fix: 15 passed, 0 failed |
| `python agent-log/check_nested_selection_before_fix.py` | Run twice against HEAD sources loaded in memory: 2 expected failures, 0 passed each time |
| `python scripts/train_marginability.py` | Exit 0; rebuilt model, evaluation JSON and Section 6 |
| `python scripts/build_dashboard_data.py --marginability-only` | Exit 0; rebuilt marginability at dashboard date 2026-12-11 |
| `python agent-log/run_pytest.py` | Full root discovery after all trainer/test edits and rebuilds: 402 passed, 0 failed, 61.71 seconds |
| `python scripts/secret_scan.py` | Exit 0; 0 findings across 492 tracked files |
| `git diff --check` | Exit 0 |

The full-suite runner invokes pytest with `-q -p no:cacheprovider` and
`--basetemp` set to `Path(tempfile.gettempdir()) / 'vn-p2-nested-full'`.
It disables automatic loading of the repository environment file; explicit
synthetic environment-loader tests remain intact. It does not restrict test
discovery. The HEAD regression runner uses the same system temporary directory
with basename `vn-p2-nested-head-red`, and does not change working-tree sources.
All pytest temporary files for this run were outside the worktree.

The HEAD checks fail because the nested selector is absent and because
`run_training_pipeline` passes the outer-test summary to `select_winning_model`.
These checks establish the original regression; they do not claim the pre-existing
implementation was written during this run.

The rebuilt JSON reports 38 outer folds, 31 included in macro averages, with
15 LR and 23 HGB picks. Selected-procedure macro PR-AUC is 0.313409, macro
precision at 20 is 0.212903, macro recall at 20 is 0.431852, and pooled Brier
score is 0.029058. The latest matured training-window selection picks HGB.
These values came from the rebuilt `data/marginability_eval.json`.

An additional Python assertion check passed: rendering Section 6 from the saved
evaluation and audit JSON exactly matches the report; all primary and secondary
fold selected-procedure metrics equal their selected family's metrics; family
counts match the folds; maturity bounds hold; and comparison with HEAD shows
only `marginability` changed in the dashboard JSON. It was run as the following
PowerShell here-string piped to `python -`:

```python
from collections import Counter
import json
from pathlib import Path
import subprocess
from risk.marginability.train import render_marginability_validation_section

root = Path.cwd()
payload = json.loads((root / 'data/marginability_eval.json').read_text(encoding='utf-8'))
audit = json.loads((root / 'data/marginability_audit.json').read_text(encoding='utf-8'))
section = render_marginability_validation_section(payload, audit)
report = (root / 'docs/validation_report.md').read_text(encoding='utf-8')
assert section.strip() in report
for target in ('primary', 'secondary'):
    result = payload[target]
    if result is None:
        continue
    folds = result['folds']
    assert dict(Counter(f['selected_family'] for f in folds)) == result['summary']['selected_family_counts']
    included = [f for f in folds if not f['excluded_from_average']]
    assert dict(Counter(f['selected_family'] for f in included)) == result['summary']['selected_family_counts_included']
    for fold in folds:
        assert fold['models']['selected_procedure'] == fold['models'][fold['selected_family']]
        assert fold['train_max_as_of'] < fold['as_of']
        assert fold['train_max_next_announce_date'] <= fold['as_of']
old = json.loads(subprocess.check_output(['git', 'show', 'HEAD:web/public/data/dashboard_bundle.json']))
new = json.loads((root / 'web/public/data/dashboard_bundle.json').read_text(encoding='utf-8'))
changed = [key for key in set(old) | set(new) if old.get(key) != new.get(key)]
assert changed == ['marginability'], changed
print(json.dumps({'artifact_checks': 'passed', 'dashboard_changed_sections': changed, 'headline': payload['primary']['summary']['models']['selected_procedure'], 'fold_picks': payload['primary']['summary']['selected_family_counts'], 'production_family': payload['model_selection']['selected_model']}, indent=2))
```

The web build was attempted with the existing guard to prevent local environment
file reads and keep generated output under the allowed `agent-log` directory:

```powershell
$env:NODE_OPTIONS='--require "'+(Resolve-Path agent-log/build_guard.cjs).Path+'"'; Set-Location web; npm run build -- --outDir ../agent-log/web-dist --configLoader runner
```

PowerShell rejected `npm.ps1` with `PSSecurityException` because script execution
is disabled. Exit 1; neither TypeScript nor Vite ran. No alternate launcher,
shell, or execution-policy change was used. The frontend build remains unverified.

No commit, push, branch switch, new dependency, or production write was performed.
