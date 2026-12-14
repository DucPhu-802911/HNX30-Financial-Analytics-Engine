"""Repository collection must not descend into generated pytest scratch trees."""
from pathlib import Path
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("scratch_name", ["pytest-task4-full", "task4-pytest"])
def test_generated_scratch_is_excluded_from_collection(tmp_path, scratch_name):
    root = Path(__file__).resolve().parents[2]
    logs = tmp_path / "agent-log"
    scratch = logs / scratch_name
    scratch.mkdir(parents=True)
    (logs / "conftest.py").write_text(
        (root / "agent-log/conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (scratch / "test_fixture.py").write_text(
        "raise RuntimeError('generated fixture must not be collected')\n",
        encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_source.py").write_text("def test_source(): pass\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q",
         "-p", "no:cacheprovider", f"--confcutdir={tmp_path}"],
        cwd=tmp_path,
        # The nested run lives under the outer basetemp; an inherited --basetemp would be its parent.
        env={k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "tests/test_source.py::test_source" in result.stdout.replace("\\", "/")
    assert "1 test collected" in result.stdout
