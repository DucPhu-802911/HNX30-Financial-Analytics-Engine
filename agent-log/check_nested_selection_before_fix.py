"""Run nested-selection regressions against HEAD without replacing working-tree files."""
from pathlib import Path
import linecache
import subprocess
import sys
import tempfile
import types

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import risk.marginability
import pytest

relative = "risk/marginability/train.py"
source = subprocess.check_output(["git", "show", f"HEAD:{relative}"], cwd=ROOT)
module = types.ModuleType("risk.marginability.train")
module.__file__ = str(ROOT / relative)
module.__package__ = "risk.marginability"
linecache.cache[module.__file__] = (
    len(source), None, source.decode("utf-8").splitlines(keepends=True), module.__file__,
)
sys.modules[module.__name__] = module
risk.marginability.train = module
exec(compile(source, module.__file__, "exec"), module.__dict__)

raise SystemExit(pytest.main([
    "-q", "-p", "no:cacheprovider",
    f"--basetemp={Path(tempfile.gettempdir()) / 'vn-p2-nested-head-red'}",
    "tests/test_marginability_train.py::test_nested_selection_never_receives_outer_test_rows",
    "tests/test_marginability_train.py::test_production_selection_uses_latest_matured_training_window_not_outer_test_metrics",
]))
