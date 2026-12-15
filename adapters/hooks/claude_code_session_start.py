"""Claude Code ``SessionStart`` hook → emit precompiled read-only context.

Missing identity or unavailable context yields empty JSON without writing.
"""

from __future__ import annotations

import json
import sys

from adapters.hooks._common import first_field, root_hint

ROOT_HINT = root_hint()


def _session_id(payload: dict) -> str | None:
    return first_field(payload, "session_id", "sessionId")


def main() -> int:
    from adapters.hooks.readonly_brief_hook import read_native_stdin

    response = read_native_stdin(ROOT_HINT, "claude-code", "SessionStart")
    # Claude Code consumes this standard SessionStart hook response and
    # appends a nonempty precompiled <= 4 KiB read-only brief to the model context.
    print(json.dumps(response, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
