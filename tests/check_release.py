"""Validate the committed release tree with both Git checkout newline policies."""

import argparse
import hashlib
import io
import json
import re
import subprocess
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {
    ".env",
    ".venv",
    "__pycache__",
    "node_modules",
    ".npm-cache",
    "data",
    "config.json",
    "reminders.json",
    "autonomous_state.json",
    "delivery_state.json",
    "sqlite-active.json",
    "sqlite-activating.json",
    "json-only",
    "migration-source.json",
    "followup_pending.json",
    "plans.json",
    "migration-backups",
}


def check_archive(commit, autocrlf):
    raw = subprocess.check_output(
        ["git", "-c", f"core.autocrlf={autocrlf}", "archive", "--format=zip", commit],
        cwd=ROOT,
    )
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if archive.testzip():
            raise ValueError("Corrupt archive")
        files = [p for p in archive.namelist() if not p.endswith("/")]
        for name in files:
            path = PurePosixPath(name.lower())
            if (
                EXCLUDED.intersection(path.parts)
                or any(
                    part.startswith((".sqlite-stage-", "reminders.sqlite3."))
                    or part.endswith(
                        (
                            ".sqlite3-wal",
                            ".sqlite3-shm",
                            ".sqlite3-journal",
                            ".backup.json",
                        )
                    )
                    for part in path.parts
                )
                or path.suffix
                in {
                    ".db",
                    ".sqlite",
                    ".sqlite3",
                    ".bak",
                    ".pyc",
                    ".log",
                    ".pem",
                }
            ):
                raise ValueError(f"Unexpected release file: {name}")
        manifest = json.loads(archive.read("manifest.json"))
        for name in (
            "main.py",
            "action_turns.py",
            "schema.json",
            "requirements.txt",
            "reminder_backup.py",
            "automatic_migration.py",
            "storage_selection.py",
            "sqlite_store.py",
            manifest["icon"],
        ):
            if name not in files:
                raise ValueError(f"Missing {name}")
        version = manifest["version"]
        if f"version-v{version}-" not in archive.read("README.md").decode():
            raise ValueError("README version differs from manifest")
        latest = re.search(
            r"(?m)^## (\d+\.\d+\.\d+)（", archive.read("CHANGELOG.md").decode()
        )
        if not latest or latest[1] != version:
            raise ValueError("CHANGELOG version differs from manifest")
        notes = archive.read(f"docs/RELEASE_NOTES_v{version}.md").decode()
        if not notes.startswith(f"# v{version}｜"):
            raise ValueError("Release notes differ from manifest")
        html = archive.read("web/index.html").decode()
        urls = re.findall(r'(?:src|href)="\./([^"?]+)\?v=([^"]+)"', html)
        if not urls:
            raise ValueError("No versioned dashboard assets found")
        for name, digest in urls:
            actual = hashlib.sha256(archive.read("web/" + name)).hexdigest()[:12]
            if digest != actual:
                raise ValueError(
                    f"core.autocrlf={autocrlf}: stale fingerprint for {name}"
                )
        return version, len(files), len(urls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version", help="Require this manifest version before tagging"
    )
    args = parser.parse_args()
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    first = check_archive(commit, "false")
    if check_archive(commit, "true") != first:
        raise SystemExit("Inconsistent release archives")
    version, files, urls = first
    print(
        f"{commit[:8]} v{version} | {files} files | {urls} asset hashes OK with autocrlf off/on"
    )
    if args.version and args.version != version:
        raise SystemExit(f"Expected {args.version}, found {version}")


if __name__ == "__main__":
    main()
