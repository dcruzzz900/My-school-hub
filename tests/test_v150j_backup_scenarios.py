"""Runs the real-app backup/restore scenarios (access control, manual backup, download, restore, rollback, lockout) in a separate process."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_backup_and_restore_through_the_real_app():
    proc = subprocess.run([sys.executable, str(ROOT / "tests" / "v150j_backup_scenarios.py")], capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
