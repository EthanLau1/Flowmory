"""Legacy generated chat helpers must not bypass model-free organization."""

import subprocess

from flowmory.hooks_gen import MINIMAX_SHELL_HOOK


def test_generated_legacy_chat_helper_refuses_before_any_command(tmp_path):
    script = tmp_path / "legacy-model-hook.zsh"
    script.write_text(MINIMAX_SHELL_HOOK + "\nflowmory-minimax-chat synthetic-prompt\n")
    result = subprocess.run(["zsh", "-f", str(script)], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "MINIMAX_API_KEY": "synthetic-key",
                                 "MINIMAX_API_ENDPOINT": "http://127.0.0.1:1", "MINIMAX_MODEL": "synthetic"})
    assert result.returncode == 2
    assert "disabled_by_policy" in result.stderr
    assert "curl" not in MINIMAX_SHELL_HOOK
