"""Run pytest without local-env auto-loading, using the system temporary directory."""
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import local_env
import pytest

# Keep explicit synthetic env-loader tests intact; never load the user's environment file.
local_env.DEFAULT_ENV_PATH = ROOT / "agent-log" / "absent-local-env"
raise SystemExit(pytest.main([
    "-q", "-p", "no:cacheprovider",
    f"--basetemp={Path(tempfile.gettempdir()) / 'vn-p2-nested-full'}", *sys.argv[1:],
]))
