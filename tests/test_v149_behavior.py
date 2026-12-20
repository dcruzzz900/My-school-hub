"""Runs the V149 end-to-end scenarios (real app, local backend AND the R2 backend with a fake S3 client) in separate processes."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("mode", ["local", "r2"])
def test_v149_end_to_end_scenarios(mode):
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "v149_scenarios.py"), mode], capture_output=True, text=True, timeout=1800)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
