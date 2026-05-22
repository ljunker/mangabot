#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = PROJECT_ROOT / "pyproject.toml"
UV_LOCK_PATH = PROJECT_ROOT / "uv.lock"
VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
UV_LOCK_PROJECT_PATTERN = re.compile(
    r'(\[\[package\]\]\nname = "mangabot"\nversion = ")([^"]+)(")',
    re.MULTILINE,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Bump the project version, amend the latest git commit, and create a git tag."
    )
    parser.add_argument(
        "target",
        help="Version bump target: patch, minor, major, or an explicit semantic version like 0.3.0.",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow running even if the git worktree has uncommitted changes.",
    )
    parser.add_argument(
        "--tag-prefix",
        default="v",
        help="Prefix for the created git tag. Defaults to 'v'.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Pass --no-verify to git commit --amend to skip commit hooks.",
    )
    args = parser.parse_args()

    current_version = read_current_version()
    next_version = resolve_next_version(current_version, args.target)
    tag_name = f"{args.tag_prefix}{next_version}"

    if next_version == current_version:
        print(f"Version is already {next_version}. Nothing to do.", file=sys.stderr)
        return 1

    if not args.allow_dirty:
        ensure_clean_worktree()

    ensure_tag_does_not_exist(tag_name)
    update_pyproject(next_version)
    update_uv_lock(next_version)
    git_amend_and_tag(next_version, tag_name, no_verify=args.no_verify)

    print(f"Bumped version {current_version} -> {next_version}")
    print(f"Amended the latest commit and created tag {tag_name}")
    return 0


def read_current_version() -> str:
    with PYPROJECT_PATH.open("rb") as handle:
        payload = tomllib.load(handle)

    try:
        version = str(payload["project"]["version"])
    except KeyError as exc:
        raise RuntimeError("Could not read project.version from pyproject.toml") from exc

    if VERSION_PATTERN.fullmatch(version) is None:
        raise RuntimeError(f"Unsupported version format in pyproject.toml: {version}")
    return version


def resolve_next_version(current_version: str, target: str) -> str:
    match = VERSION_PATTERN.fullmatch(current_version)
    if match is None:
        raise RuntimeError(f"Unsupported current version format: {current_version}")

    major, minor, patch = (int(part) for part in match.groups())
    normalized_target = target.strip().lower()
    if normalized_target == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if normalized_target == "minor":
        return f"{major}.{minor + 1}.0"
    if normalized_target == "major":
        return f"{major + 1}.0.0"
    if VERSION_PATTERN.fullmatch(target.strip()) is not None:
        return target.strip()
    raise RuntimeError(f"Unsupported target '{target}'. Use patch, minor, major, or X.Y.Z.")


def ensure_clean_worktree() -> None:
    result = run_git("status", "--porcelain")
    if result.stdout.strip():
        raise RuntimeError(
            "Git worktree is not clean. Commit or stash your changes first, or use --allow-dirty."
        )


def ensure_tag_does_not_exist(tag_name: str) -> None:
    result = run_git("tag", "--list", tag_name)
    if result.stdout.strip():
        raise RuntimeError(f"Git tag {tag_name} already exists.")


def update_pyproject(next_version: str) -> None:
    original = PYPROJECT_PATH.read_text(encoding="utf-8")
    updated, replacements = re.subn(
        r'(?m)^version = "([^"]+)"$',
        f'version = "{next_version}"',
        original,
        count=1,
    )
    if replacements != 1:
        raise RuntimeError("Failed to update version in pyproject.toml")
    PYPROJECT_PATH.write_text(updated, encoding="utf-8")


def update_uv_lock(next_version: str) -> None:
    if not UV_LOCK_PATH.exists():
        return

    original = UV_LOCK_PATH.read_text(encoding="utf-8")
    updated, replacements = UV_LOCK_PROJECT_PATTERN.subn(
        rf'\g<1>{next_version}\g<3>',
        original,
        count=1,
    )
    if replacements != 1:
        raise RuntimeError("Failed to update mangabot package version in uv.lock")
    UV_LOCK_PATH.write_text(updated, encoding="utf-8")


def git_amend_and_tag(next_version: str, tag_name: str, *, no_verify: bool) -> None:
    commit_message = build_amended_commit_message(next_version)
    run_git("add", str(PYPROJECT_PATH), str(UV_LOCK_PATH))
    commit_args = ["commit", "--amend", "-m", commit_message]
    if no_verify:
        commit_args.append("--no-verify")
    run_git(*commit_args)
    run_git("tag", "-a", tag_name, "-m", f"Release {tag_name}")


def build_amended_commit_message(next_version: str) -> str:
    result = run_git("log", "-1", "--pretty=%B")
    commit_message = result.stdout.strip()
    if not commit_message:
        raise RuntimeError("Could not read the latest commit message to amend it.")

    updated_lines = [
        line
        for line in commit_message.splitlines()
        if not line.startswith("Version bumped to ")
    ]
    updated_message = "\n".join(updated_lines).strip()
    version_line = f"Version bumped to {next_version}."
    if updated_message:
        return f"{updated_message}\n\n{version_line}"
    return version_line


def run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=PROJECT_ROOT,
        check=True,
        text=True,
        capture_output=True,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as exc:
        if exc.stdout:
            print(exc.stdout, file=sys.stderr, end="")
        if exc.stderr:
            print(exc.stderr, file=sys.stderr, end="")
        raise SystemExit(exc.returncode) from exc
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
