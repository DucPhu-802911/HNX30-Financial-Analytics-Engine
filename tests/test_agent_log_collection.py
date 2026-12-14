"""Verification scratch directories must not become pytest collection targets."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("deny_scratch_access", [False, True])
def test_agent_log_collection_does_not_enter_pytest_scratch(tmp_path: Path, deny_scratch_access: bool) -> None:
    logs = tmp_path / "agent-log"
    logs.mkdir()
    (logs / "pytest-before").mkdir()
    (logs / "test_collectable.py").write_text("def test_still_collected(): pass\n", encoding="utf-8")
    config = REPO_ROOT / "agent-log" / "conftest.py"
    if config.exists():
        (logs / "conftest.py").write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    # Reproduce the review runner's Windows permissions without changing any ACLs.
    code = """
import os
from pathlib import Path
import pytest

original_scandir = os.scandir
log_dir = Path('agent-log').resolve()

def scandir(path):
    target = Path(path).resolve()
    if target.parent == log_dir and target.name.startswith('pytest-'):
        raise PermissionError('Simulated review-runner scratch directory permissions')
    return original_scandir(path)

if DENY_SCRATCH_ACCESS:
    os.scandir = scandir
raise SystemExit(pytest.main(['--collect-only', '-q', '-p', 'no:cacheprovider', 'agent-log']))
""".replace("DENY_SCRATCH_ACCESS", repr(deny_scratch_access))
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        # The nested run lives under the outer basetemp; an inherited --basetemp would be its parent.
        env={k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_collectable.py::test_still_collected" in result.stdout
    assert "1 test collected" in result.stdout
    assert "ERROR" not in result.stdout
