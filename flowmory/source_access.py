"""One file allowlist for captured source links and authenticated previews.

Adapted from LLM-WorkMem (MIT, Copyright (c) 2026 Xuan Guo).
"""
from pathlib import Path
from typing import Any

from flowmory.privacy import sanitize_event

TEXT_SUFFIXES = {'.md', '.mdc', '.txt'}
TEXT_NAMES = {'agents', 'claude', 'gemini', 'memory', 'traerules', '.traerules'}


def allowed_source(root: Path, value: Any) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        root = root.resolve()
        original = Path(value)
        path = (original if original.is_absolute() else root / original).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    # A malformed privacy configuration is an operation error, not a missing
    # source. Do not swallow TOMLDecodeError (a ValueError).
    if sanitize_event({'files_touched': [str(original), str(path)]})[2]:
        return None
    try:
        snapshots = (root / 'raw/tool-snapshots').resolve()
        events = (root / 'raw/events/processed').resolve()
        if snapshots.is_relative_to(root) and path.is_relative_to(snapshots):
            return path if path.suffix.lower() in TEXT_SUFFIXES or path.name.casefold() in TEXT_NAMES else None
        if events.is_relative_to(root) and path.is_relative_to(events) and path.suffix.lower() == '.json':
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None
