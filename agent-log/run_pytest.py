"""Run the full suite with local-env auto-loading disabled and scratch files in agent-log."""
from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import local_env
import pytest

# Keep explicit synthetic env-loader tests intact; never load the user's environment file.
local_env.DEFAULT_ENV_PATH = ROOT / "agent-log" / "absent-local-env"
# Scratch directories must behave like pytest's usual non-repository temp directory.
os.environ["GIT_CEILING_DIRECTORIES"] = str(ROOT / "agent-log")
raise SystemExit(pytest.main([
    "-q", "-p", "no:cacheprovider", "--basetemp=agent-log/.pytest-full", *sys.argv[1:],
]))
