"""Level 1 native hook installers for IDEs with verified hook contracts.

Only integrations with a verified public contract may write a native hook.
Other tools receive an instruction/fallback status and are collected by their
existing session or file observer. Most modern AI IDEs expose at least one of:

* a settings file with a ``hooks`` array (Claude Code)
* a global instructions directory with ``templates``
* a steering directory (Kiro)

Kiro and Trae remain instruction/observer fallbacks here. Codex and Gemini
CLI use their verified native lifecycle-hook schemas without changing host
trust or approval state.

For each we generate a small shim that pipes an event JSON to
``flowmory hub record`` via stdin. The shim uses only the public CLI so the
truth source for the schema stays in one place.

Generation is *idempotent* and respects ``--dry-run`` from the caller.
The CLI surface is ``flowmory hub install-ide-hooks``.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from pathlib import Path

from flowmory.adapters import (
    _write_antigravity_hooks,
    _write_codex_hooks,
    _write_cursor_hooks,
    _write_gemini_cli_hooks,
)
from flowmory.harvest import canonical_data_root


@dataclass(frozen=True)
class HookInstall:
    tool: str
    config_path: Path
    detail: str


def _claude_hook_template(root: Path, *, home: Path) -> dict:
    runtime_python = home / "Library" / "Application Support" / "flowmory-runtime" / "app" / "venv" / "bin" / "python"
    prefix = f"FLOWMORY_ROOT={shlex.quote(str(root))} {shlex.quote(str(runtime_python))} -I -m"
    prefix = f'[ "${{FLOWMORY_ANALYSIS_JOB:-0}}" = 1 ] || {prefix}'
    return {
        "SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": f"{prefix} adapters.hooks.claude_code_session_start", "timeout": 15}]}],
        "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": f"{prefix} adapters.hooks.claude_code_stop", "timeout": 15}]}],
    }


KIRO_STEERING = """---
title: Flowmory inbound hook
type: steering
---

Kiro has no verified public session-lifecycle hook contract in this package.
The steering file is an instruction pointer; the session and steering
observers collect bounded metadata without reading chat content.

Do not invent or enable a Kiro hook setting unless a future host probe proves
the exact public schema.
"""


MINIMAX_SHELL_HOOK = """#!/usr/bin/env zsh
# Generated compatibility helper. Flowmory organizes local evidence without models.
flowmory-minimax-chat() {
  printf '%s\\n' "disabled_by_policy: Flowmory does not call models" >&2
  return 2
}
"""


def _opencode_plugin(_root: Path) -> str:
    """Render an OpenCode plugin without embedding a checkout path.

    ``_root`` remains in the signature for installer compatibility. The host
    process chooses the runtime data root through ``FLOWMORY_ROOT``; the fallback
    is the canonical per-user runtime location, not this source checkout.
    """

    return r'''import type { Plugin } from "@opencode-ai/plugin"
import { homedir } from "node:os"
import { createHash } from "node:crypto"
import { mkdirSync, existsSync, writeFileSync, renameSync } from "node:fs"
import { join, resolve } from "node:path"

const ROOT = process.env.FLOWMORY_ROOT ?? `${homedir()}/Library/Application Support/flowmory-runtime/flowmory`
const FLOWMORY = process.env.FLOWMORY_BIN ?? `${homedir()}/Library/Application Support/flowmory-runtime/app/venv/bin/flowmory`
type Turn = { id: string; prompt: string; results: Map<string, string>; reports: Map<string, string>; finalized: boolean }
const bounded = (value: unknown, limit = 240): string => {
  if (typeof value !== "string") return ""
  const text = value.trim()
  if (text.length <= limit) return text
  const marker = ` [truncated: ${text.length} original characters] `
  const budget = Math.max(0, limit - marker.length)
  const head = Math.floor(budget * 2 / 3)
  const tail = budget - head
  return text.slice(0, head) + marker + (tail ? text.slice(-tail) : "")
}
const assistantReport = (value: unknown): string => typeof value === "string" ? value.replace(/<think>[\s\S]*?<\/think>/gi, "").split("<think>")[0].trim() : ""

export const FlowmoryPlugin: Plugin = async ({ directory, $, client }) => {
  if (process.env.FLOWMORY_ANALYSIS_JOB === "1") return {}
  const turns = new Map<string, Turn>()
  const parents = new Map<string, { sessionID: string; parentID: string }>()
  const counts = { messages: 0, parts: 0, matches: 0, sdkMessages: 0 }
  let identity: { project_id: string; project_path: string } | undefined
  const persistResults = (id: string, turn: Turn): boolean => {
    if (!identity || (!turn.results.size && !turn.reports.size)) return false
    const hex = createHash("sha256").update(`opencode:${id}:${turn.id}`).digest("hex")
    const eventId = `${hex.slice(0, 8)}-${hex.slice(8, 12)}-5${hex.slice(13, 16)}-8${hex.slice(17, 20)}-${hex.slice(20, 32)}`
    const timestamp = new Date().toISOString()
    const target = join(ROOT, "raw", "events", "inbox", timestamp.slice(0, 10), `${eventId}.json`)
    const event = { schema_version: 2, event_id: eventId, timestamp, tool: "opencode",
      project_id: identity.project_id, project_path: identity.project_path,
      event_type: turn.results.size ? "verification" : "project_status", importance: "project", privacy: "sanitized",
      task: "Observed OpenCode turn results", task_id: `opencode:${id}:${turn.id}`, session_id: id,
      decisions: [], changes: [], files_touched: [], verification: Array.from(turn.results.values()).slice(-8),
      risks: Array.from(turn.reports.values()).slice(-8), open_questions: ["Task completion and claim support are unknown unless explicitly verified."],
      source: { kind: "native-plugin-outbox", path: "opencode/native-message-results", session_id: id, turn_id: turn.id, capture: counts, output_capture: "marked head/tail excerpts; full output stays in native session" },
      tags: ["opencode", "structured-summary", "native-outbox"] }
    try {
      const body = JSON.stringify(event)
      if (Buffer.byteLength(body) > 16384) return false
      mkdirSync(join(ROOT, "raw", "events", "inbox", timestamp.slice(0, 10)), { recursive: true, mode: 0o700 })
      if (existsSync(target)) return true
      const temporary = `${target}.${process.pid}.tmp`
      writeFileSync(temporary, body, { flag: "wx", mode: 0o600 })
      renameSync(temporary, target)
      return true
    } catch { return false }
  }
  const captureParts = (turn: Turn, parts: any[]) => {
    for (const part of parts) {
      if (part.type === "tool" && (part.state?.status === "completed" || part.state?.status === "error")) {
        const text = part.state.status === "error" ? part.state.error : part.state.output
        turn.results.set(part.callID, bounded(`Observed ${part.tool} output (${part.state.status}): ${text}`, 1000))
      } else if (part.type === "text" && !part.synthetic && !part.ignored) {
        const report = assistantReport(part.text)
        if (report) turn.reports.set(part.id, bounded("Assistant report (unverified): " + report))
      }
    }
  }
  const bridge = async (request: Record<string, unknown>) => {
    try {
      const result = await $`env FLOWMORY_HOST_BRIDGE=1 ${FLOWMORY} hub bridge ${JSON.stringify(request)} --root ${ROOT}`.quiet().nothrow()
      if (result.exitCode === 0) {
        try {
          const response = JSON.parse(result.text())
          if (typeof response.project_id === "string" && /^[a-zA-Z0-9_-]+$/.test(response.project_id) && typeof response.project_path === "string" && (resolve(directory) === resolve(response.project_path) || resolve(directory).startsWith(resolve(response.project_path) + "/"))) identity = response
        } catch {}
      }
      return result
    } catch { return undefined }
  }
  const sessionID = (event: unknown): string => {
    const p = (event as { properties?: Record<string, any> })?.properties ?? {}
    return String(p.sessionID ?? p.sessionId ?? p.info?.sessionID ?? p.info?.id ?? "")
  }
  const lifecycle = async (phase: "start" | "stop", event: unknown, turn?: Turn) => {
    const id = sessionID(event)
    if (!id) return
    const summary = turn && (turn.results.size || turn.reports.size) ? {
      task_id: `opencode:${id}:${turn.id}`,
      continuation_ref: `opencode:${id}:${turn.id}`,
      objective: "Observed OpenCode turn results",
      current_state: Array.from(turn.reports.values()).at(-1) || "Tool outputs observed; completion unknown",
      verifications: Array.from(turn.results.values()).slice(-8),
      risks: Array.from(turn.reports.values()).slice(-8),
      open_questions: ["Task completion and claim support are unknown unless explicitly verified."],
    } : undefined
    return bridge({
      phase, tool: "opencode", project_path: directory, session_id: id,
      task_id: turn ? `opencode:${id}:${turn.id}` : undefined,
      task: phase === "stop" ? `OpenCode turn stopped; completion unknown; capture=${JSON.stringify(counts)}` : undefined,
      handoff: summary, source: "native-hook",
      host_proof: { integration: "opencode-plugin", event: String((event as any)?.type ?? phase), session_id: id },
    })
  }
  const finalize = async (event: unknown) => {
    const id = sessionID(event)
    const turn = turns.get(id)
    if (!turn || turn.finalized) return
    turn.finalized = true
    // Native SDK fallback covers hosts that omit text/tool completion hooks.
    if (!turn.results.size && !turn.reports.size && client?.session?.messages) {
      try {
        let response: any
        try { response = await client.session.messages({ path: { id }, query: { directory, limit: 40 }, signal: AbortSignal.timeout(2500) }) } catch {}
        if (!Array.isArray(response?.data)) response = await (client.session.messages as any)({ sessionID: id, directory, limit: 40 }, { signal: AbortSignal.timeout(2500) })
        for (const message of response.data ?? []) {
          counts.sdkMessages++
          if (message.info.role !== "assistant" || message.info.parentID !== turn.id) continue
          captureParts(turn, message.parts)
        }
      } catch { /* The host must remain usable if local observation fails. */ }
    }
    const persisted = persistResults(id, turn)
    const result = await lifecycle("stop", event, persisted ? { ...turn, results: new Map(), reports: new Map() } : turn)
    // A failed local bridge may retry on the next callback; successful idle,
    // error and deleted callbacks share the same native message identity.
    if (!result || result.exitCode !== 0) turn.finalized = false
  }
  const readContext = async (): Promise<string> => {
    const result = await bridge({ phase: "context", tool: "opencode", project_path: directory, limit: 6 })
    if (!result || result.exitCode !== 0) return ""
    try { return String(JSON.parse(result.text()).context_markdown ?? "").trim() } catch { return "" }
  }
  return {
    event: async ({ event }) => {
      if (event.type === "message.updated" && event.properties.info.role === "assistant") {
        counts.messages++
        const info = event.properties.info
        if (parents.size >= 128 && !parents.has(info.id)) parents.delete(parents.keys().next().value!)
        parents.set(info.id, { sessionID: info.sessionID, parentID: info.parentID })
      }
      if (event.type === "message.part.updated") {
        counts.parts++
        const part = event.properties.part
        const parent = parents.get(part.messageID)
        const turn = parent && turns.get(parent.sessionID)
        if (turn && !turn.finalized && parent.parentID === turn.id) { counts.matches++; captureParts(turn, [part]) }
      }
      if (event.type === "session.created") await lifecycle("start", event)
      if (event.type === "session.idle" || event.type === "session.error" || event.type === "session.deleted") await finalize(event)
      if (event.type === "session.deleted") turns.delete(sessionID(event))
    },
    "chat.message": async (input, output) => {
      const id = input.messageID ?? output.message.id
      const previous = turns.get(input.sessionID)
      if (previous?.id === id) return
      // Flush pending results before a new turn can replace them.
      if (previous && !previous.finalized) await finalize({ type: "session.idle", properties: { sessionID: input.sessionID } })
      const prompt = output.parts.filter((p) => p.type === "text").map((p) => (p as any).text).join(" ").slice(0, 480)
      turns.set(input.sessionID, { id, prompt, results: new Map(), reports: new Map(), finalized: false })
    },
    "tool.execute.after": async (input, output) => {
      const turn = turns.get(input.sessionID)
      if (!turn || turn.finalized) return
      const text = bounded(output.output, 1000)
      if (!text) return
      if (turn.results.size >= 8 && !turn.results.has(input.callID)) turn.results.delete(turn.results.keys().next().value!)
      turn.results.set(input.callID, bounded(`Observed ${input.tool} output (status unknown): ${text}`, 1000))
    },
    "experimental.text.complete": async (input, output) => {
      const turn = turns.get(input.sessionID)
      const report = assistantReport(output.text)
      if (!turn || turn.finalized || !report) return
      if (turn.reports.size >= 8 && !turn.reports.has(input.partID)) turn.reports.delete(turn.reports.keys().next().value!)
      turn.reports.set(input.partID, bounded("Assistant report (unverified): " + report))
    },
    "experimental.chat.system.transform": async (_input, output) => {
      const context = await readContext()
      if (context) output.system.push("Shared Flowmory evidence only. Native instructions, skills and safety remain authoritative:\n" + context)
    },
    "experimental.session.compacting": async (_input, output) => {
      const context = await readContext()
      if (context) output.context.push(context)
    },
  }
}

export default FlowmoryPlugin
'''


def _safe_replace(path: Path, body: str | bytes) -> bool:
    """Write *body* to *path*; return True if anything changed."""

    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_bytes() if path.is_file() else b""
    new_bytes = body.encode("utf-8") if isinstance(body, str) else body
    if existing == new_bytes:
        return False
    path.write_bytes(new_bytes)
    return True


def _write_json(path: Path, body: dict) -> bool:
    return _safe_replace(path, json.dumps(body, ensure_ascii=False, indent=2))


def _load_json_object(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        loaded = {}
    return loaded if isinstance(loaded, dict) else {}


def _local_mcp_server(
    root: Path,
    *,
    home: Path,
    tool: str | None = None,
    integration: str | None = None,
) -> dict[str, object]:
    runtime_python = (
        home
        / "Library"
        / "Application Support"
        / "flowmory-runtime"
        / "app"
        / "venv"
        / "bin"
        / "python"
    )
    env = {"FLOWMORY_ROOT": str(root)}
    if tool and integration:
        env.update(
            {
                "FLOWMORY_MCP_TOOL": tool,
                "FLOWMORY_MCP_INTEGRATION": integration,
            }
        )
    return {
        "command": str(runtime_python),
        "args": ["-I", "-m", "mcp.flowmory_server", str(root)],
        "env": env,
        "enabled": True,
        "configured": True,
        "description": "Local Flowmory context, recall, handoff and retain bridge.",
    }


def _merge_local_mcp_server(
    path: Path,
    root: Path,
    *,
    home: Path,
    tool: str | None = None,
    integration: str | None = None,
) -> bool:
    payload = _load_json_object(path)
    servers = payload.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError(f"refusing to overwrite non-object mcpServers: {path}")
    servers["flowmory"] = _local_mcp_server(
        root,
        home=home,
        tool=tool,
        integration=integration,
    )
    payload["mcpServers"] = servers
    return _write_json(path, payload)


def _is_flowmory_hook(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(isinstance(item, dict) and "claude_code_" in str(item.get("command", "")) for item in hooks)


def install_claude_code(home: Path, *, root: Path | None = None) -> HookInstall:
    """Merge FLOWMORY lifecycle hooks into the real Claude settings file."""

    target = home / ".claude" / "settings.json"
    root = canonical_data_root(root or Path.cwd())
    body = _load_json_object(target)
    hooks = body.get("hooks") if isinstance(body.get("hooks"), dict) else {}
    hooks = dict(hooks)
    for event, entries in _claude_hook_template(
        root, home=home.resolve()
    ).items():
        current = hooks.get(event) if isinstance(hooks.get(event), list) else []
        hooks[event] = [entry for entry in current if not _is_flowmory_hook(entry)] + entries
    body["hooks"] = hooks
    return HookInstall(
        tool="claude-code",
        config_path=target,
        detail=_render_status(_write_json(target, body), "settings hooks"),
    )


def install_codex(home: Path, *, root: Path | None = None) -> HookInstall:
    """Install Codex's public native hook shape without changing trust state."""

    target = home / ".codex" / "hooks.json"
    before = target.read_bytes() if target.is_file() else b""
    _write_codex_hooks(target, canonical_data_root(root or Path.cwd()), home=home.resolve())
    changed = before != target.read_bytes()
    return HookInstall(
        tool="codex",
        config_path=target,
        detail=(
            "native hooks: updated; user approval may be required in Codex /hooks"
            if changed
            else "native hooks: already current; user approval may be required in Codex /hooks"
        ),
    )


def install_cursor(home: Path, *, root: Path | None = None) -> HookInstall:
    """Install Cursor's public session lifecycle hooks."""

    target = home / ".cursor" / "hooks.json"
    before = target.read_bytes() if target.is_file() else b""
    runtime_root = canonical_data_root(root or Path.cwd())
    _write_cursor_hooks(target, runtime_root, home=home.resolve())
    changed = before != target.read_bytes()
    return HookInstall(
        tool="cursor",
        config_path=target,
        detail="native hooks: updated" if changed else "native hooks: already current",
    )


def install_gemini_cli(home: Path, *, root: Path | None = None) -> HookInstall:
    """Install Gemini CLI's public SessionStart/SessionEnd hook shape."""

    target = home / ".gemini" / "settings.json"
    before = target.read_bytes() if target.is_file() else b""
    runtime_root = canonical_data_root(root or Path.cwd())
    _write_gemini_cli_hooks(target, runtime_root, home=home.resolve())
    _merge_local_mcp_server(
        target,
        runtime_root,
        home=home.resolve(),
        tool="gemini-cli",
        integration="gemini-cli-mcp",
    )
    changed = before != target.read_bytes()
    return HookInstall(
        "gemini-cli",
        target,
        "native hooks: updated" if changed else "native hooks: already current",
    )


def install_antigravity(home: Path, *, root: Path | None = None) -> HookInstall:
    """Install Antigravity's named native lifecycle hook without replacing user hooks."""

    target = home / ".gemini" / "config" / "hooks.json"
    before = target.read_bytes() if target.is_file() else b""
    _write_antigravity_hooks(
        target, canonical_data_root(root or Path.cwd()), home=home.resolve()
    )
    changed = before != target.read_bytes()
    return HookInstall(
        "antigravity",
        target,
        "native hooks: updated" if changed else "native hooks: already current",
    )


def install_kiro(home: Path) -> HookInstall:
    # Keep the installer, registry discovery, and global adapter on one
    # canonical filename. A different filename would make an install appear
    # successful while `flowmory hub tools probe` still reports Kiro as missing.
    steering_path = home / ".kiro" / "steering" / "flowmory.md"
    # Kiro's documented hooks are tool-use guards, not session lifecycle
    # hooks. Preserve the user's settings and let the local session observer
    # supply evidence rather than writing an invented setting schema.
    detail_settings = "steering: preserved settings; session observer enabled"
    _safe_replace(steering_path, KIRO_STEERING)
    return HookInstall(
        tool="kiro",
        config_path=steering_path,
        detail=detail_settings,
    )


def install_trae(home: Path) -> HookInstall:
    """Report the verified Trae fallback without inventing hook JSON."""

    target = home / ".traerules"
    return HookInstall(
        tool="trae",
        config_path=target,
        detail="no verified native hook; use .traerules plus the Trae session observer",
    )


def install_minimax(home: Path, *, root: Path | None = None) -> HookInstall:
    target = home / ".minimax" / "flowmory-shell.sh"
    changed = _safe_replace(target, MINIMAX_SHELL_HOOK)
    target.chmod(0o755)

    mcp_path = home / ".minimax" / "mcp" / "mcp.json"
    _merge_local_mcp_server(
        mcp_path,
        canonical_data_root(root or Path.cwd()),
        home=home.resolve(),
        tool="minimax",
        integration="minimax-mcp",
    )
    return HookInstall(
        tool="minimax",
        config_path=target,
        detail=_render_status(changed, "shell-wrapper + MCP bridge"),
    )


def install_opencode(home: Path, *, root: Path) -> HookInstall:
    """Install OpenCode's plugin at one canonical user-owned path.

    A previously generated Flowmory plugin may still be registered from a
    source checkout. Migrate that known plugin only; unrelated user plugins
    remain untouched.
    """

    root = canonical_data_root(root)
    config_path = home / ".config" / "opencode" / "opencode.json"
    config = _load_json_object(config_path)
    plugins = config.get("plugin") if isinstance(config.get("plugin"), list) else []
    canonical = home / ".config" / "opencode" / "plugins" / "flowmory.ts"
    config_changed = False

    # The plugin is not the only OpenCode ownership pointer. Older installs
    # may still tell OpenCode to read the checkout through `references`; move
    # only the known WorkMem reference and preserve every unrelated entry.
    references = config.get("references")
    if isinstance(references, dict):
        for reference_name in ("flowmory", "flowmory"):
            reference = references.get(reference_name)
            if not isinstance(reference, dict):
                continue
            reference_path = reference.get("path")
            if not isinstance(reference_path, str):
                continue
            if "flowmory" not in reference_path.lower() and "flowmory" not in reference_path.lower():
                continue
            if reference_path == str(root):
                continue
            updated_reference = dict(reference)
            updated_reference["path"] = str(root)
            updated_references = dict(references)
            updated_references[reference_name] = updated_reference
            config["references"] = updated_references
            config_changed = True
            break

    def resolve_registered(value: str) -> Path:
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else config_path.parent / candidate

    def is_flowmory_plugin(path: Path) -> bool:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return False
        return (
            "FlowmoryPlugin" in text
            and "hub bridge" in text
        )

    def is_flowmory_entry(value: object) -> bool:
        if not isinstance(value, str):
            return False
        lowered = value.lower()
        return "flowmory" in lowered or "flowmory" in lowered

    registered_entry: str | None = next(
        (
            plugin
            for plugin in plugins
            if is_flowmory_entry(plugin)
        ),
        None,
    )
    registered = resolve_registered(registered_entry) if registered_entry else None
    migrate_registered = registered is not None and (
        not registered.is_file() or is_flowmory_plugin(registered)
    )

    if migrate_registered:
        target = canonical
        changed = _safe_replace(target, _opencode_plugin(root))
        replaced = False
        normalized_plugins: list[object] = []
        for plugin in plugins:
            if plugin == registered_entry:
                if not replaced:
                    normalized_plugins.append(str(canonical))
                    replaced = True
                continue
            normalized_plugins.append(plugin)
        if normalized_plugins != plugins:
            config["plugin"] = normalized_plugins
            config_changed = True
    elif registered is not None:
        target = registered
        changed = False
    else:
        target = canonical
        changed = _safe_replace(target, _opencode_plugin(root))
        config["plugin"] = [*plugins, str(canonical)]
        config_changed = True
    if config_changed:
        changed = _write_json(config_path, config) or changed
    return HookInstall("opencode", target, _render_status(changed, "lifecycle-plugin"))


def _render_status(changed: bool, kind: str) -> str:
    return f"{kind}: {'updated' if changed else 'already current'}"


def install_ide_hooks(
    home: Path,
    *,
    root: Path | None = None,
    tools: tuple[str, ...] = (
        "claude-code",
        "codex",
        "cursor",
        "kiro",
        "opencode",
        "trae",
        "minimax",
        "gemini-cli",
        "antigravity",
    ),
) -> list[HookInstall]:
    normalized_root = canonical_data_root(root or Path.cwd())
    installers = {
        "claude-code": lambda target_home: install_claude_code(target_home, root=normalized_root),
        "codex": lambda target_home: install_codex(target_home, root=normalized_root),
        "cursor": lambda target_home: install_cursor(target_home, root=normalized_root),
        "kiro": install_kiro,
        "opencode": lambda target_home: install_opencode(target_home, root=normalized_root),
        "trae": install_trae,
        "minimax": lambda target_home: install_minimax(target_home, root=normalized_root),
        "gemini-cli": lambda target_home: install_gemini_cli(
            target_home, root=normalized_root
        ),
        "antigravity": lambda target_home: install_antigravity(
            target_home, root=normalized_root
        ),
    }
    installed: list[HookInstall] = []
    for name in tools:
        installer = installers.get(name)
        if installer is None:
            continue
        installed.append(installer(home))
    return installed


__all__ = [
    "HookInstall",
    "install_claude_code",
    "install_codex",
    "install_cursor",
    "install_antigravity",
    "install_gemini_cli",
    "install_ide_hooks",
    "install_kiro",
    "install_minimax",
    "install_opencode",
    "install_trae",
]
