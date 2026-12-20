#!/usr/bin/env python3
"""Pre-deploy check: every project module that app.py (transitively) imports must exist in the deployed files.

Why: a ZIP/git upload that silently omits one file (for example backup_restore.py) makes `gunicorn app:app` crash at boot with
``ModuleNotFoundError``.  Running this in the Render *build* step turns that into a clear build failure that names the missing file
and the module that needs it, before anything is started.  It is pure standard library (no dependencies, never imports the app,
never touches the database), so it can run before ``pip install``.

Usage:  python scripts/check_deploy_imports.py [entry_module]     (default: app)      exit 0 = ok, 1 = missing module(s)
"""
from __future__ import annotations

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _local_names(root: str) -> set[str]:
    names = {f[:-3] for f in os.listdir(root) if f.endswith(".py")}
    names |= {d for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, "__init__.py"))}
    return names


def _guarded(tree: ast.AST) -> set[int]:
    """ids of nodes inside a try/except that catches ImportError (or broader): optional imports, reported as warnings only."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            catches = False
            for h in node.handlers:
                t = h.type
                names = [t] if not isinstance(t, ast.Tuple) else list(t.elts)
                if t is None or any(getattr(n, "id", "") in ("ImportError", "ModuleNotFoundError", "Exception", "BaseException") for n in names):
                    catches = True
            if catches:
                for stmt in node.body:
                    for sub in ast.walk(stmt):
                        out.add(id(sub))
    return out


def scan(root: str = ROOT, entry: str = "app"):
    """Return (missing, optional_missing, reachable). missing items are (module, importer_file, line)."""
    stdlib = set(sys.stdlib_module_names)
    present = _local_names(root)
    # names that exist as .py files OR packages; a name we cannot find is only "missing" if the project clearly owns it:
    # it is imported from project code and is neither stdlib nor installed/declared third-party.
    declared = _declared_third_party(root)
    seen: set[str] = set()
    todo = [entry]
    missing, optional = [], []
    while todo:
        mod = todo.pop()
        if mod in seen:
            continue
        seen.add(mod)
        path = os.path.join(root, mod + ".py")
        if not os.path.exists(path):
            path = os.path.join(root, mod, "__init__.py")
        if not os.path.exists(path):
            continue
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
        guarded = _guarded(tree)
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                found = [(a.name.split(".")[0], n.lineno) for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                found = [(n.module.split(".")[0], n.lineno)]
            else:
                continue
            for name, line in found:
                if name in stdlib or name in declared:
                    continue
                if name in present:
                    todo.append(name)
                    continue
                if not _installed(name, root):
                    (optional if id(n) in guarded else missing).append((name, os.path.relpath(path, root), line))
    return missing, optional, seen


def _installed(name: str, root: str = ROOT) -> bool:
    """True if `name` is an installed third-party package. Only a package living in site-packages/dist-packages counts. A hit
    anywhere else (the project's own folder, or the real project when a copy is being checked) is never a substitute for a file missing from the deploy."""
    import importlib.util
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return False
    if spec is None:
        return False
    origin = getattr(spec, "origin", None) or ""
    if origin in ("built-in", "frozen"):
        return True
    places = [origin] + list(getattr(spec, "submodule_search_locations", None) or [])
    return any(("site-packages" in p or "dist-packages" in p) for p in places if p)


def _declared_third_party(root: str) -> set[str]:
    """Import names of packages listed in requirements*.txt (installed by the build step, so not 'missing' before pip runs)."""
    alias = {"pillow": "PIL", "pyyaml": "yaml", "python-dotenv": "dotenv", "psycopg-pool": "psycopg_pool", "psycopg": "psycopg", "beautifulsoup4": "bs4"}
    out = {"markupsafe", "jinja2", "itsdangerous", "click", "botocore"}          # always installed with Flask / boto3
    for fn in os.listdir(root):
        if fn.startswith("requirements") and fn.endswith(".txt"):
            for line in open(os.path.join(root, fn), encoding="utf-8"):
                line = line.split("#")[0].strip()
                if not line or line.startswith("-"):
                    continue
                pkg = line.replace("[", " ").replace(">", " ").replace("<", " ").replace("=", " ").replace("~", " ").replace(";", " ").split()[0].lower()
                out.add(alias.get(pkg, pkg.replace("-", "_")))
                out.add(pkg)
                out.add(pkg.replace("-", "_"))
    return out


def main(argv=None) -> int:
    entry = (argv or sys.argv[1:] or ["app"])[0]
    missing, optional, seen = scan(ROOT, entry)
    for name, src, line in optional:
        print(f"warning: optional import '{name}' (guarded by try/except) in {src}:{line} is not available")
    if missing:
        print("DEPLOYMENT FILES ARE INCOMPLETE - these modules are imported by the application but are not in the deployed files:")
        for name, src, line in sorted(set(missing)):
            print(f"  - {name}.py   (needed by {src}, line {line})")
        print("Add the missing file(s) to the repository / upload, commit, and deploy again. Nothing was started.")
        return 1
    print(f"deploy import check OK: {len(seen) - 1} project modules reachable from {entry}.py, none missing")
    return 0


if __name__ == "__main__":
    sys.exit(main())
