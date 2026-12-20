"""Runs the Teacher Sign Date scenarios (real app, fresh DB, real HTTP requests) in a separate process."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_teacher_sign_date_is_one_date_for_the_whole_class():
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "v150h_teacher_sign_date_scenarios.py")], capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
