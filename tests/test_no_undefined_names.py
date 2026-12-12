"""Guard: no undefined names anywhere in the factory (L47).

An edit that replaced a block of pipeline.py removed another change's helper (_tester_extra); every run
then stopped at the Tester with NameError, and no unit test exercised that station. Undefined names are
found statically, without running a single station or spending a token.
"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_no_undefined_names():
    try:
        import pyflakes  # noqa: F401
    except ImportError:
        pytest.skip("pyflakes not installed (uv run --with pyflakes --with pytest pytest)")
    r = subprocess.run([sys.executable, "-m", "pyflakes", "factory", "tools"], cwd=ROOT, capture_output=True, text=True)
    bad = [ln for ln in (r.stdout + r.stderr).splitlines() if "undefined name" in ln or "undefined local" in ln]
    assert not bad, "\n".join(bad)
