"use strict";

const cp = require("child_process");
const crypto = require("crypto");
const os = require("os");
const path = require("path");
const fs = require("fs").promises;
const { setInterval, clearInterval, setTimeout, clearTimeout } = require("timers");
const vscode = require("vscode");

let activeSession = null;
let stopPromise = null;

function configuration() {
  return vscode.workspace.getConfiguration("flowmory");
}

function workspacePath() {
  const folders = vscode.workspace.workspaceFolders || [];
  return folders.length ? folders[0].uri.fsPath : null;
}

function dataRoot() {
  return (
    configuration().get("root") ||
    process.env.FLOWMORY_ROOT ||
    path.join(os.homedir(), "Library", "Application Support", "flowmory-runtime", "flowmory")
  );
}

function flowmoryBinary() {
  return configuration().get("binary") || process.env.FLOWMORY_BIN ||
    path.join(os.homedir(), "Library", "Application Support", "flowmory-runtime", "app", "venv", "bin", "flowmory");
}

function sessionId() {
  return `ide-${crypto.randomUUID()}`;
}

function bridge(phase, deliveryOptions = {}) {
  if (process.env.FLOWMORY_ANALYSIS_JOB === "1" || vscode.workspace.isTrusted === false) {
    return Promise.resolve({ status: "skipped", reason: "analysis_or_untrusted" });
  }
  const projectPath = workspacePath();
  if (!projectPath) {
    return Promise.resolve({ status: "skipped", reason: "no_workspace" });
  }

  if ((phase === "start" || phase === "context") && !activeSession) {
    activeSession = sessionId();
    stopPromise = null;
  }
  const currentSession = activeSession || sessionId();
  const tool = configuration().get("toolId") || "vscode";
  const integration = configuration().get("integration") || "vscode-extension";
  const request = {
    ...deliveryOptions,
    phase,
    tool,
    project_path: projectPath,
    session_id: currentSession,
    source: phase === "context" ? "cli-context" : "ide-extension",
    ...(phase === "context" ? {} : { host_proof: {
      integration,
      event: phase,
      session_id: currentSession
    } })
  };

  return new Promise((resolve) => {
    let child;
    let settled = false;
    const stdout = [];
    const stderr = [];
    let bytes = 0;
    const finish = (response) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      // Kill our entire group even if the bridge parent has already exited.
      if (child?.pid) {
        try {
          if (process.platform === "win32") {
            const killer = cp.spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], { stdio: "ignore" });
            killer.on("error", () => {});
            killer.unref();
          } else process.kill(-child.pid, "SIGKILL");
        } catch (_) { /* The process group may already have exited. */ }
      }
      child?.stdin.destroy();
      child?.stdout.destroy();
      child?.stderr.destroy();
      resolve(response);
    };
    // Do not depend on close: descendants can keep the output pipes open.
    const timer = setTimeout(() => finish({ status: "unavailable", error: "bridge timeout" }), 2500);
    try {
      child = cp.spawn(
        flowmoryBinary(),
        ["hub", "bridge", "--root", dataRoot(), "--output", "json"],
        {
          cwd: projectPath,
          // Mark only this adapter's child as trusted; user shells stay untrusted.
          env: { ...process.env, FLOWMORY_ROOT: dataRoot(), FLOWMORY_HOST_BRIDGE: "1" },
          detached: process.platform !== "win32",
          stdio: ["pipe", "pipe", "pipe"]
        }
      );
      const collect = (chunk, output) => {
        if (settled) return;
        bytes += chunk.length;
        if (bytes > 1024 * 1024) {
          finish({ status: "unavailable", error: "bridge output limit" });
          return;
        }
        if (output) stdout.push(chunk);
        else stderr.push(chunk);
      };
      child.stdout.on("data", (chunk) => collect(chunk, true));
      child.stderr.on("data", (chunk) => collect(chunk, false));
      child.stdin.on("error", (error) => finish({ status: "unavailable", error: error.message }));
      child.on("error", (error) => finish({ status: "unavailable", error: error.message }));
      child.on("close", (code) => {
        if (code !== 0) {
          finish({ status: "unavailable", code, error: Buffer.concat(stderr).toString("utf8").trim() });
          return;
        }
        try { finish(JSON.parse(Buffer.concat(stdout).toString("utf8"))); }
        catch (_) { finish({ status: "unavailable", error: "invalid bridge response" }); }
      });
      child.stdin.end(JSON.stringify(request));
    } catch (error) { finish({ status: "unavailable", error: error.message }); }
  });
}

const OWNED = "<!-- FLOWMORY-COMPANION:OWNED -->";
let contextWarningShown = false;
function warnContextUnavailable() {
  if (!contextWarningShown) {
    vscode.window.showWarningMessage('Flowmory: important context is unavailable. Check rule sources and the context token budget before continuing.');
    contextWarningShown = true;
  }
}
const NATIVE_FILES = {
  vscode: [".github/instructions/flowmory.instructions.md", "---\napplyTo: '**'\n---\n"],
  kiro: [".kiro/steering/flowmory.md", "---\ninclusion: always\n---\n"],
  trae: [".trae/rules/flowmory.md", "---\nalwaysApply: true\n---\n"],
};

let deliveryPending = Promise.resolve();
let pendingDeliveryKey = null;
function deliverContext(phase = "context") {
  if (process.env.FLOWMORY_ANALYSIS_JOB === "1" || vscode.workspace.isTrusted === false) {
    return Promise.resolve({ status: "skipped", reason: "analysis_or_untrusted" });
  }
  const key = JSON.stringify([phase, workspacePath(), dataRoot(), configuration().get("toolId"),
    vscode.workspace.isTrusted, process.env.FLOWMORY_ANALYSIS_JOB]);
  if (pendingDeliveryKey === key) return deliveryPending;
  const next = deliveryPending.catch(() => {}).then(() => deliverContextOnce(phase));
  deliveryPending = next;
  pendingDeliveryKey = key;
  const clear = () => { if (deliveryPending === next) pendingDeliveryKey = null; };
  next.then(clear, clear);
  return next;
}

async function deliverContextOnce(phase = "context") {
  if (process.env.FLOWMORY_ANALYSIS_JOB === "1" || vscode.workspace.isTrusted === false) {
    return { status: "skipped", reason: "analysis_or_untrusted" };
  }
  if ((vscode.workspace.workspaceFolders || []).length !== 1) {
    return { status: "skipped", reason: "single_workspace_required" };
  }
  const tool = configuration().get("toolId") || "vscode";
  const native = NATIVE_FILES[tool];
  if (!native) return { status: "skipped", reason: "unsupported_native_instructions" };
  const project = await fs.realpath(workspacePath());
  const target = path.join(project, native[0]);
  const validateTarget = async () => {
  // Check every existing ancestor: never follow a workspace symlink outside
  // this project or replace a user's similarly named native instruction file.
  for (let dir = path.dirname(target); dir !== project; dir = path.dirname(dir)) {
    try {
      const actual = await fs.realpath(dir);
      if (actual !== project && !actual.startsWith(project + path.sep)) throw new Error("instruction directory outside workspace");
    } catch (error) { if (error.code !== "ENOENT") throw error; }
  }
  try {
    const stat = await fs.lstat(target);
    if (stat.isSymbolicLink() || !(await fs.readFile(target, "utf8")).includes(OWNED)) {
      throw new Error("refusing to replace user-owned instructions");
    }
  } catch (error) { if (error.code !== "ENOENT") throw error; }
  };
  await validateTarget();
  const invalidate = async () => {
    await validateTarget();
    let previous;
    try { previous = await fs.readFile(target, "utf8"); }
    catch (error) { if (error.code === "ENOENT") return; throw error; }
    if (!previous.includes(OWNED)) return;
    const stopped = native[1] + OWNED + "\nSTOP: Required context is unavailable. Previous shared rules are withdrawn until a successful refresh.\n";
    const temporary = target + "." + crypto.randomUUID() + ".tmp";
    await fs.writeFile(temporary, stopped, { flag: "wx", mode: 0o600 });
    await fs.rename(temporary, target);
    const identity = previous.match(/project ID: ([a-zA-Z0-9_-]+)/)?.[1];
    if (identity) {
      const receipt = path.join(dataRoot(), "state", "host-deliveries", `${tool}-${identity}.json`);
      const tempReceipt = receipt + "." + crypto.randomUUID() + ".tmp";
      await fs.mkdir(path.dirname(receipt), { recursive: true });
      await fs.writeFile(tempReceipt, JSON.stringify({ stage: "blocked", project_id: identity,
        evidence_path: target, agent_read: "unverified" }), { flag: "wx", mode: 0o600 });
      await fs.rename(tempReceipt, receipt);
    }
  };
  try {
  let response = await bridge(phase);
  if (response.status === 'skipped') return response;
  if (response.status === 'blocked' || response.status === 'unavailable' || !response.context_markdown || !response.project_id) {
    await invalidate();
    warnContextUnavailable();
    return response;
  }
  if (!/^[a-zA-Z0-9_-]+$/.test(response.project_id)) throw new Error("invalid project identity");
  if (await fs.realpath(workspacePath()) !== project) throw new Error("workspace changed during delivery");
  const renderBody = data => {
    const contextHash = crypto.createHash("sha256").update(data.context_markdown).digest("hex");
    return native[1] + OWNED + "\n# Shared Flowmory Evidence\n" +
    "Native safety, instructions, skills, planning and verification remain authoritative. This file supplies auxiliary evidence only.\n" +
    `Bridge version: ${data.schema_version}; project ID: ${data.project_id}; context SHA256: ${contextHash}\n\n` + data.context_markdown +
    "\n";
  };
  let body = renderBody(response);
  let budget = response.context?.delivery?.token_budget ?? 4096;
  if (Buffer.byteLength(body) > budget && response.context?.delivery) {
    const identity = response.project_id;
    const overhead = Buffer.byteLength(body) - Buffer.byteLength(response.context_markdown);
    response = await bridge('context', { delivery_overhead: overhead, layer: phase === 'start' ? 'rules' : 'project' });
    if (!response.context_markdown || response.status === 'blocked' || response.status === 'unavailable') {
      await invalidate();
      warnContextUnavailable();
      return response;
    }
    if (response.project_id !== identity) throw new Error('project identity changed during context preparation');
    body = renderBody(response);
    budget = response.context?.delivery?.token_budget ?? budget;
  }
  if (Buffer.byteLength(body) > Math.min(65536, budget)) throw new Error("important context exceeds token budget");
  contextWarningShown = false;
  const contextHash = crypto.createHash("sha256").update(response.context_markdown).digest("hex");
  let previous = "";
  try { previous = await fs.readFile(target, "utf8"); } catch (error) { if (error.code !== "ENOENT") throw error; }
  if (previous !== body) {
    await validateTarget();
    await fs.mkdir(path.dirname(target), { recursive: true });
    const temporary = target + "." + crypto.randomUUID() + ".tmp";
    await fs.writeFile(temporary, body, { flag: "wx", mode: 0o600 });
    await fs.rename(temporary, target);
  }
  const delivery = { format: "markdown", context_sha256: contextHash, project_id: response.project_id,
    schema_version: response.schema_version, host_mechanism: native[0], evidence_path: target,
    stage: "native-instruction-file-ready", agent_read: "unverified" };
  const receiptDir = path.join(dataRoot(), "state", "host-deliveries");
  await fs.mkdir(receiptDir, { recursive: true });
  const receipt = path.join(receiptDir, `${tool}-${response.project_id}.json`);
  const receiptTemporary = receipt + "." + crypto.randomUUID() + ".tmp";
  await fs.writeFile(receiptTemporary, JSON.stringify(delivery), { flag: "wx" });
  await fs.rename(receiptTemporary, receipt);
  return { ...response, delivery };
  } catch (error) {
    await invalidate();
    throw error;
  }
}

function activate(context) {
  const start = () => deliverContext("start").catch((error) => {
    warnContextUnavailable();
    return { status: "unavailable", error: error.message };
  });
  const stop = () => {
    if (!activeSession || stopPromise) {
      return stopPromise || Promise.resolve({ status: "skipped", reason: "not_started" });
    }
    stopPromise = bridge("stop");
    activeSession = null;
    return stopPromise;
  };

  context.subscriptions.push(vscode.commands.registerCommand("flowmory.startSession", start));
  context.subscriptions.push(vscode.commands.registerCommand("flowmory.stopSession", stop));
  context.subscriptions.push(vscode.commands.registerCommand("flowmory.deliverContext", () => deliverContext().catch((error) => {
    vscode.window.showWarningMessage(`Flowmory: ${error.message}`);
    return { status: "unavailable", error: error.message };
  })));
  void start();
  const refresh = () => void deliverContext().catch(() => warnContextUnavailable());
  const timer = setInterval(refresh, 300000);
  timer.unref();
  context.subscriptions.push({ dispose: () => clearInterval(timer) });
  if (typeof vscode.window.onDidChangeWindowState === "function") {
    context.subscriptions.push(vscode.window.onDidChangeWindowState((state) => { if (state.focused) refresh(); }));
  }
  context.subscriptions.push({ dispose: () => void stop() });
}

function deactivate() {
  return stopPromise || (activeSession ? bridge("stop") : undefined);
}

module.exports = { activate, deactivate };
