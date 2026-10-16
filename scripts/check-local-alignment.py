#!/usr/bin/env python3
"""Compare two local Flowmory-family source trees and run shared regressions."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path


def _node_packages(root: Path) -> list[tuple[str, str]]:
    lock = json.loads((root / "web/package-lock.json").read_text(encoding="utf-8"))
    return sorted(
        (path, value["version"])
        for path, value in lock.get("packages", {}).items()
        if path and isinstance(value, dict) and value.get("version")
    )


def _python_packages(root: Path) -> list[tuple[str, str]]:
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    project_name = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
    return sorted(
        (item["name"], str(item["version"]))
        for item in lock.get("package", [])
        if item.get("name") != project_name
    )


def _endpoint_contract(root: Path) -> str:
    source = (root / "web/src/api/endpoints.ts").read_text(encoding="utf-8")
    match = re.search(r"export const ENDPOINTS = \{([\s\S]*?)\} as const;", source)
    if not match:
        raise ValueError(f"ENDPOINTS contract not found in {root}")
    return match.group(1).strip()


def compare_source_contracts(left: Path, right: Path) -> list[str]:
    issues: list[str] = []
    for field in ("dependencies", "devDependencies", "scripts"):
        values = [json.loads((root / "web/package.json").read_text(encoding="utf-8")).get(field, {}) for root in (left, right)]
        if values[0] != values[1]:
            issues.append(f"web/package.json {field} differs")
    projects = [tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"] for root in (left, right)]
    for field in ("requires-python", "dependencies", "optional-dependencies"):
        if projects[0].get(field) != projects[1].get(field):
            issues.append(f"pyproject.toml {field} differs")
    if _node_packages(left) != _node_packages(right):
        issues.append("resolved Node package versions differ")
    if _python_packages(left) != _python_packages(right):
        issues.append("resolved Python package versions differ")
    if _endpoint_contract(left) != _endpoint_contract(right):
        issues.append("frontend API endpoint contracts differ")
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer-root", type=Path, required=True, help="Path to the other local project")
    args = parser.parse_args()
    roots = [Path(__file__).resolve().parents[1], args.peer_root.expanduser().resolve()]
    for root in roots:
        if not root.is_dir():
            parser.error(f"Project directory does not exist: {root}")
    issues = compare_source_contracts(*roots)
    if issues:
        for issue in issues:
            print(f"FAIL: {issue}")
        return 1
    print("Source contracts match: Python support/dependencies, Node dependencies/locks, and API routes.")

    backend_tests = ("tests/test_recall_gateway.py", "tests/test_restore_activation.py")
    frontend_tests = ("tests/recall-search.test.mjs",)
    for root in roots:
        python = root / ".venv/bin/python"
        if not python.is_file():
            print(f"FAIL: missing project Python environment: {python}")
            return 1
        missing = [name for name in backend_tests if not (root / name).is_file()]
        missing.extend(name for name in frontend_tests if not (root / "web" / name).is_file())
        if missing:
            print(f"FAIL: {root} is missing shared regressions: {', '.join(missing)}")
            return 1
        print(f"\n== {root.name}: shared backend regressions ==")
        cache = Path("/private/tmp") / f"{root.name}-alignment-pytest-cache"
        result = subprocess.run(
            [str(python), "-m", "pytest", "-q", "-o", f"cache_dir={cache}", *backend_tests],
            cwd=root,
            check=False,
        )
        if result.returncode:
            return result.returncode
        print(f"\n== {root.name}: shared frontend regression ==")
        result = subprocess.run(["node", "--test", *frontend_tests], cwd=root / "web", check=False)
        if result.returncode:
            return result.returncode
    print("\nBoth local projects passed the same backend and frontend regression entry points.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
