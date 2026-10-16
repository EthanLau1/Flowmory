"""The checked-in OpenCode plugin must use the shared bridge contract."""

from pathlib import Path


PLUGIN = Path(__file__).parents[1] / "integrations" / "opencode" / "flowmory.ts"
LEGACY_SHELL_ADAPTER = Path(__file__).parents[1] / "adapters" / "flowmory-shell-context.sh"


def test_opencode_plugin_uses_bridge_for_context_and_lifecycle() -> None:
    text = PLUGIN.read_text(encoding="utf-8")

    assert "hub bridge" in text
    assert 'phase: "context"' in text
    assert 'phase,' in text
    assert 'integration: "opencode-plugin"' in text
    assert "FLOWMORY_HOST_BRIDGE=1" in text
    assert "process.env.FLOWMORY_ROOT" in text
    assert "process.env.FLOWMORY_BIN" in text
    assert "Mobile Documents" not in text
    assert "/Users/example/" not in text
    assert "hub context" not in text
    assert "hub lifecycle" not in text


def test_generated_opencode_plugin_does_not_embed_installer_checkout(tmp_path: Path) -> None:
    from flowmory.hooks_gen import _opencode_plugin

    text = _opencode_plugin(tmp_path / "source checkout")

    assert str(tmp_path) not in text
    assert "process.env.FLOWMORY_ROOT" in text
    assert "process.env.FLOWMORY_BIN" in text
    assert "node:os" in text
    assert "FLOWMORY_HOST_BRIDGE=1" in text


def test_generated_opencode_plugin_delivers_context_and_captures_bounded_activity(
    tmp_path: Path,
) -> None:
    from flowmory.hooks_gen import _opencode_plugin

    text = _opencode_plugin(tmp_path / "source checkout")

    assert '"experimental.chat.system.transform"' in text
    assert '"chat.message"' in text
    assert '"tool.execute.after"' in text
    assert '"experimental.text.complete"' in text
    assert "turn.finalized" in text
    assert "finalizedSessions" not in text
    assert "parts" in text
