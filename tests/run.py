"""Run focused or release checks against a disposable copy of the working tree."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTEST = [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
QUICK = """
contracts reminder_service autonomy_experience plan_service storage_selection
delivery::test_only_normal_model_response_acknowledges_one_time_reminder
self_check_dispatch::test_two_rounds_bind_the_same_bot_and_only_allow_plain_text
"""
MODULES = {
    "quick": QUICK,
    "access": "adapter_identity identity_permissions confirmation message_sources tool_policy_audit",
    "autonomy": """autonomous_action_consistency autonomy autonomy_consistency
        autonomy_data_validation autonomy_experience followup_summary intent_update_validation
        self_check_creation self_check_dispatch""",
    "config": "config_migration_safety contracts prompt_context prompt_sources",
    "delivery": "delivery action_turns delivery_information reliability list_overdue scheduler",
    "plans": """plan_preview plan_service plan_view plan_scheduling plan_tool_sources
        plan_tools web_plans sqlite_integration""",
    "reminders": """reminder_service recurring_time list_overdue random_limits random_minutes
        job_consistency scheduler web_management""",
    "storage": """storage_fail_closed storage_migration storage_selection automatic_migration offline_store
        sqlite_backup reminder_backup sqlite_store sqlite_ownership sqlite_capacity sqlite_integration""",
    "core": QUICK
    + """confirmation identity_permissions message_sources reliability
        delivery action_turns job_consistency self_check_dispatch plan_scheduling plan_tools
        sqlite_integration sqlite_ownership automatic_migration storage_fail_closed independent_review""",
}


def commands(level):
    if level in MODULES:
        names = MODULES[level].split()
        # Whole modules subsume any quick checks from the same file.
        targets = []
        for name in names:
            file, separator, test = name.partition("::")
            if not separator or file not in names:
                targets.append(f"tests/test_{file}.py{separator}{test}")
        yield level, [*PYTEST, *targets]
    if level in ("python", "full"):
        # Passing a directory beside an explicit probe can silently omit the probe.
        files = sorted(p.name for p in (ROOT / "tests").glob("test_*.py"))
        yield (
            "python",
            [*PYTEST, *("tests/" + f for f in files), "tests/audit_probes.py"],
        )
    if level in ("web", "full"):
        files = sorted(p.name for p in (ROOT / "tests").glob("test_*.js"))
        if not files:
            raise SystemExit("No tests/test_*.js found")
        yield (
            "web",
            [
                "node",
                "--test",
                "--test-isolation=none",
                "--test-reporter=tap",
                *("tests/" + f for f in files),
            ],
        )
        yield "assets", ["node", "web/version-assets.cjs", "--check"]
    if level in ("host", "full"):
        yield "host", [sys.executable, "tests/host_smoke.py"]
    if level in ("browser", "full"):
        yield "browser", [*PYTEST, "tests/browser_plans.py"]


def stage(target):
    # Include uncommitted source edits, never the host's runtime directory.
    target.mkdir()
    for pattern in (
        "*.py",
        "manifest.json",
        "schema.json",
        "requirements.txt",
        "icon.png",
        "docs/PROMPT_CHANGE_PROPOSAL.md",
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
    parser.add_argument(
        "level",
        nargs="?",
        default="quick",
        choices=[*MODULES, "python", "web", "host", "browser", "full"],
    )
    parser.add_argument(
        "--verbose", action="store_true", help="Show full logs and slow tests"
    )
    parser.add_argument(
        "--list", action="store_true", help="Show the selected commands only"
    )
    args = parser.parse_args()
    steps = list(commands(args.level))
    if args.list:
        for _, cmd in steps:
            print(" ".join(cmd))
        return 0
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
        for name, cmd in steps:
            if args.verbose and cmd[:3] == PYTEST[:3]:
                cmd.append("--durations=5")
            start = time.monotonic()
            try:
                result = subprocess.run(
                    cmd,
                    cwd=target,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf8",
                    errors="replace",
                )
            except OSError as error:
                print(f"{name} FAILED  {error}", file=sys.stderr)
                return 1
            output = result.stdout.strip()
            if args.verbose:
                print(output)
            if result.returncode:
                if not args.verbose:
                    print("\n".join(output.splitlines()[-18:])[-2000:])
                print(f"{name} FAILED  rerun with --verbose", file=sys.stderr)
                return result.returncode
            summary = re.search(r"(?m)^\d+ passed[^\n]*|^# pass \d+", output)
            info = summary[0].partition(" in ")[0] if summary else "OK"
            if info.startswith("# pass "):
                info = f"{info.split()[-1]} passed"
            print(f"{name}  {info}  ({time.monotonic() - start:.1f}s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
