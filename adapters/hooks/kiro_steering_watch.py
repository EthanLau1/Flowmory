"""Compatibility entry point; steering instructions are not work evidence."""

from __future__ import annotations

import argparse
from pathlib import Path


def emit(root: Path, path: Path) -> int:
    """Keep legacy callers harmless without reading or recording instructions."""
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="kiro-steering-watch")
    parser.add_argument("--root", required=True)
    parser.add_argument("--steering")
    parser.add_argument("--settle", type=float, default=2.0)
    parser.parse_args()
    print("retired: Kiro steering files are instructions, not work observations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
