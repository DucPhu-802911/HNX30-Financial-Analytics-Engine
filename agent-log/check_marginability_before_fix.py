"""Run regression tests against merged Python sources without changing the working tree."""
from pathlib import Path
import subprocess
import sys
import types

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import risk.marginability
import pytest

for name in ("features", "train", "score"):
    relative = f"risk/marginability/{name}.py"
    source = subprocess.check_output(["git", "show", f"HEAD:{relative}"], cwd=ROOT)
    module_name = f"risk.marginability.{name}"
    module = types.ModuleType(module_name)
    module.__file__ = str(ROOT / relative)
    module.__package__ = "risk.marginability"
    sys.modules[module_name] = module
    setattr(risk.marginability, name, module)
    exec(compile(source, module.__file__, "exec"), module.__dict__)

raise SystemExit(pytest.main([
    "-q", "-p", "no:cacheprovider", "--basetemp=agent-log/.pytest-before",
    "tests/test_marginability_train.py::test_select_winning_model_config_driven_rule_and_tie_band",
    "tests/test_marginability_train.py::test_run_training_pipeline_ships_selected_winner_and_renders_selection_paragraph",
    "tests/test_marginability_score.py::test_score_today_percentile_features_identical_to_training_same_as_of",
]))
