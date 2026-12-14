"""Inert compatibility templates and retired native hook/plugin installers.

All installation and low-level native writers reject with E_HOST_WRITE_RETIRED.
Template rendering is a technical preview; it does not prove native delivery,
change host configuration or make hooks part of passive collection.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from pathlib import Path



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
import { spawn, type ChildProcess } from "node:child_process"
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

export const FlowmoryPlugin: Plugin = async ({ directory, client }) => {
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
      const result = await new Promise<{ exitCode: number | null; text: () => string } | undefined>((resolve) => {
        let child: ChildProcess | undefined
        let settled = false
        const stdout: Buffer[] = []
        let bytes = 0
        const finish = (result?: { exitCode: number | null; text: () => string }) => {
          if (settled) return
          settled = true
          clearTimeout(timer)
          // Kill our group even if its parent exited while a child held pipes.
          if (child?.pid) {
            try {
              if (process.platform === "win32") {
                const killer = spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], { stdio: "ignore" })
                killer.on("error", () => {})
                killer.unref()
              } else process.kill(-child.pid, "SIGKILL")
            } catch { /* Our group may already have exited. */ }
          }
          child?.stdin?.destroy()
          child?.stdout?.destroy()
          child?.stderr?.destroy()
          resolve(result)
        }
        const timer = setTimeout(() => finish(), 2500)
        try {
          child = spawn(FLOWMORY, ["hub", "bridge", JSON.stringify(request), "--root", ROOT], {
            cwd: directory, env: { ...process.env, FLOWMORY_HOST_BRIDGE: "1" },
            detached: process.platform !== "win32", stdio: ["ignore", "pipe", "pipe"],
          })
          child.stdout!.on("data", (chunk: Buffer) => {
            if (settled) return
            bytes += chunk.length
            if (bytes > 1024 * 1024) { finish(); return }
            stdout.push(chunk)
          })
          child.stderr!.on("data", (chunk: Buffer) => {
            if (settled) return
            bytes += chunk.length
            if (bytes > 1024 * 1024) finish()
          })
          child.on("error", () => finish())
          child.on("close", (exitCode) => finish({ exitCode, text: () => Buffer.concat(stdout).toString("utf8") }))
        } catch { finish() }
      })
      if (result?.exitCode === 0) {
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
  const contextPrefix = "Shared Flowmory evidence only. Native instructions, skills and safety remain authoritative:\n"
  const contexts = new Map<string, { state: any; blocks: Map<string, string>; epoch: number }>()
  const contextPending = new Map<string, Promise<string>>()
  const readContext = async (sessionID?: string, reset = false): Promise<string> => {
    const key = sessionID || ""
    const previous = contextPending.get(key) ?? Promise.resolve("")
    const next = previous.catch(() => "").then(async () => {
      let saved = sessionID ? contexts.get(sessionID) : undefined
      if (reset) saved = { state: undefined, blocks: new Map(), epoch: (saved?.epoch ?? 0) + 1 }
      const result = await bridge({ phase: "context", tool: "opencode", project_path: directory,
        session_id: sessionID, layer: "rules", limit: 6, context_epoch: String(saved?.epoch ?? 0),
        acknowledged: saved?.state, delivery_overhead: Buffer.byteLength(contextPrefix, "utf8") })
      if (!result || result.exitCode !== 0) return "STOP: Flowmory context could not be refreshed; verify important rules before acting."
      try {
        const response = JSON.parse(result.text()), packet = response.context?.delivery
        if (!packet) {
          const text = String(response.context_markdown ?? "").trim()
          return Buffer.byteLength(text, "utf8") + Buffer.byteLength(contextPrefix, "utf8") <= 4096 ? text : "STOP: legacy Flowmory context exceeds the token budget."
        }
        if (packet.status !== "ok") {
          if (String(packet.reason || "").includes("budget")) {
            return "STOP: Flowmory important rules exceed the context budget; read the full rules or raise the budget."
          }
          return "STOP: Flowmory important rules are unavailable; check source configuration or restore before acting."
        }
        const blocks = packet.mode === "replace" ? new Map<string, string>() : new Map(saved?.blocks ?? [])
        for (const id of packet.removed ?? []) blocks.delete(id)
        for (const block of packet.updates ?? []) blocks.set(block.id, block.text)
        const text = String(packet.header ?? "") + Object.keys(packet.state.blocks).map(id => {
          if (!blocks.has(id)) throw Error("context block missing; do not acknowledge")
          return `\n## ${id}\n${blocks.get(id)}\n`
        }).join("")
        if (Buffer.byteLength(text, "utf8") + Buffer.byteLength(contextPrefix, "utf8") > packet.token_budget) throw Error("context budget exceeded")
        if (sessionID) {
          contexts.delete(sessionID)
          contexts.set(sessionID, { state: packet.state, blocks, epoch: saved?.epoch ?? 0 })
          if (contexts.size > 32) contexts.delete(contexts.keys().next().value!)
        }
        return text
      } catch { return "STOP: Flowmory context was incomplete; verify important rules before acting." }
    })
    contextPending.set(key, next)
    try { return await next } finally { if (contextPending.get(key) === next) contextPending.delete(key) }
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
      if (event.type === "session.deleted") { turns.delete(sessionID(event)); contexts.delete(sessionID(event)) }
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
    "context": async (input: any, output: any) => {
      const context = await readContext(input?.sessionID ?? input?.sessionId)
      if (context && Array.isArray(output?.system)) {
        output.system = output.system.filter((text: string) => !text.startsWith(contextPrefix))
        output.system.push(contextPrefix + context)
      }
    },
    "experimental.chat.system.transform": async (_input, output) => {
      const context = await readContext((_input as any).sessionID)
      const prefix = contextPrefix
      // This host rebuilds its system prompt. Restore the retained snapshot,
      // not just a delta; replace only our own previous system entry.
      if (context) {
        output.system = output.system.filter(text => !text.startsWith(prefix))
        output.system.push(prefix + context)
      }
    },
    "experimental.session.compacting": async (_input, output) => {
      const context = await readContext((_input as any).sessionID, true)
      if (context) output.context.push(context)
    },
  }
}

export default FlowmoryPlugin
'''


def _safe_replace(path: Path, body: str | bytes) -> bool:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def _write_json(path: Path, body: dict) -> bool:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def _load_json_object(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        loaded = {}
    return loaded if isinstance(loaded, dict) else {}






def _is_flowmory_hook(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(isinstance(item, dict) and "claude_code_" in str(item.get("command", "")) for item in hooks)


def install_claude_code(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_codex(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_cursor(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_gemini_cli(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_antigravity(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_kiro(home: Path) -> HookInstall:
    # Keep the installer, registry discovery, and global adapter on one
    # canonical filename. A different filename would make an install appear
    # successful while `flowmory hub tools probe` still reports Kiro as missing.
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_trae(home: Path) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_minimax(home: Path, *, root: Path | None = None) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


def install_opencode(home: Path, *, root: Path) -> HookInstall:
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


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
    """Retired: Flowmory never modifies native host state."""
    raise PermissionError("E_HOST_WRITE_RETIRED")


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
