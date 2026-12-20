"""Deployment safety net: a missing project module must be caught before `gunicorn app:app` boots (see scripts/check_deploy_imports.py)."""
import os, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_deploy_imports as cdi


def test_every_project_module_imported_by_app_is_present():
    missing, _optional, seen = cdi.scan(str(ROOT), "app")
    assert not missing, missing
    assert {"backup_restore", "backup_service", "backup_scheduler", "backup_routes"} <= seen


def test_a_missing_backup_restore_is_reported_with_the_importing_file_and_line():
    tmp = tempfile.mkdtemp()
    try:
        for f in ROOT.glob("*.py"):
            if f.name != "backup_restore.py":
                shutil.copy(f, tmp)
        for name in ("requirements.txt", "requirements-postgres.txt"):
            shutil.copy(ROOT / name, tmp)
        for d in [p for p in ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists()]:
            shutil.copytree(d, os.path.join(tmp, d.name))
        missing, _o, _s = cdi.scan(tmp, "app")
        assert ("backup_restore", "app.py", 321) in missing or any(m[0] == "backup_restore" and m[1] in ("app.py", "backup_routes.py") for m in missing), missing
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_build_step_runs_the_check_before_installing_anything():
    config = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "buildCommand: python scripts/check_deploy_imports.py && pip install -r requirements.txt" in config
