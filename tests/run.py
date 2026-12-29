"""Run the core suite or a subset against a disposable plugin copy."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELECTIONS = {
    "core": [],
    "full": [],
    "quick": ["-k", "not test_integration"],
    "python": ["-k", "not test_integration"],
    "host": ["tests/test_integration.py", "-k", "host_lifecycle"],
    "browser": ["tests/test_integration.py", "-k", "chromium"],
    "delivery": ["tests/test_action_turns.py", "tests/test_reminders.py"],
    "storage": ["tests/test_storage.py"],
    "plans": ["tests/test_plans.py"],
    "autonomy": ["tests/test_autonomy.py"],
}


def stage(target):
    # Include uncommitted source edits, never the host's runtime directory.
    target.mkdir()
    for pattern in (
        "*.py",
        "manifest.json",
        "schema.json",
        "requirements.txt",
        "icon.png",
    ):
        for path in ROOT.glob(pattern):
            copy = target / path.relative_to(ROOT)
            copy.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, copy)
    for folder in ("tests", "web"):
        shutil.copytree(
            ROOT / folder,
            target / folder,
            ignore=shutil.ignore_patterns("__pycache__", ".npm-cache", "node_modules"),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("level", nargs="?", default="core", choices=SELECTIONS)
    parser.add_argument(
        "--list", action="store_true", help="Collect cases without running them"
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show individual cases and full tracebacks",
    )
    args = parser.parse_args()
    cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    cmd.extend(["-v"] if args.verbose else ["-q", "--tb=short"])
    if args.list:
        cmd.append("--collect-only")
    cmd.extend(SELECTIONS[args.level])
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    paths = [
        str(Path(p).resolve()) for p in env.get("PYTHONPATH", "").split(os.pathsep) if p
    ]
    paths.extend(
        str(root)
        for root in (ROOT.parent.parent.parent, ROOT.parent / "KiraAI")
        if (root / "core/plugin").is_dir()
    )
    env["PYTHONPATH"] = os.pathsep.join(paths)
    with tempfile.TemporaryDirectory(prefix="reminder-tests-") as runtime:
        target = Path(runtime) / "plugin"
        stage(target)
        return subprocess.run(cmd, cwd=target, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
