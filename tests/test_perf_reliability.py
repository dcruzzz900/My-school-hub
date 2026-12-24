"""Runs the performance / PDF reliability scenarios in a separate process."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_perf_reliability_scenarios():
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "perf_reliability_scenarios.py")], capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-3000:]
