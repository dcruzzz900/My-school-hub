"""Runs the SQLite-hardening / background-PDF end-to-end scenarios in a separate process (fresh database)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_sqlite_hardening_end_to_end_scenarios():
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "sqlite_hardening_scenarios.py")], capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
