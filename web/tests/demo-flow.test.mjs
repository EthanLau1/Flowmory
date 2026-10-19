import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const require = createRequire(new URL('../package.json', import.meta.url));
const translationBuild = await build({ entryPoints: [fileURLToPath(new URL('../src/i18n.ts', import.meta.url))], bundle: true, write: false, platform: 'node', format: 'cjs' });
const translationContext = { module: { exports: {} } };
vm.runInNewContext(translationBuild.outputFiles[0].text, translationContext);
const en = text => translationContext.module.exports.translate(text, 'en');
const runtime = () => ({ instance_id: 'demo-instance', owner_id: 'demo-owner', data_root_id: 'demo-root', demo: true,
  project: { id: 'demo-project', name: 'calculator', path: '/tmp/demo/calculator' },
  capabilities: { collect: true, review: true, publish: true, context_preview: true } });
const snapshot = () => ({ available: false, owner_id: 'demo-owner', release_id: null, generated_at: null,
  coverage: { published_sources: [], captured_sources: [], unmerged_sources: [] },
  workflow: { id: 'workflow', steps: [], rules: [], rule_count: 0, ambiguous_loop: false },
  memory: { id: 'memory', total_count: null, items: [], offset: 0, page_size: 20, scope_counts: { global: 0, project: 0, unknown: 0 }, conflict_count: 0 } });
const discovery = () => ({ tools: [{ tool_id: 'codex', display_name: 'Codex', discovered: true }, { tool_id: 'claude-code', display_name: 'Claude Code', discovered: true }],
  manual_inputs: [], automation: { status: 'healthy' }, capabilities: { manual_registration: true } });
const plan = () => ({ plan_hash: 'server-owned-hash', tool_id: 'claude-code', project_path: '/tmp/demo/calculator', files_to_write: ['/tmp/demo/calculator/CLAUDE.md'],
  changes: [{ path: '/tmp/demo/calculator/CLAUDE.md', action: 'create', before: '', after: 'managed demo context' }] });

// Exercise the actual App callbacks with React hook state, without adding DOM dependencies.
async function appHarness(respond = () => undefined, wallet = undefined) {
  const slots = [], effects = [], calls = [];
  let cursor = 0;
  const hooks = {
    ...React,
    useState(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = typeof initial === 'function' ? initial() : initial;
      return [slots[index], value => { slots[index] = typeof value === 'function' ? value(slots[index]) : value; }];
    },
    useRef(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = { current: initial };
      return slots[index];
    },
    useEffect(callback, dependencies) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || dependencies?.some((value, i) => value !== previous[i])) effects.push(callback);
      slots[index] = dependencies;
    },
  };
  const defaults = path => {
    if (path === '/api/runtime/status') return runtime();
    if (path === '/api/tools/discover') return discovery();
    if (path === '/api/workflow/status') return { recent_results: [] };
    if (path === '/api/unified/status' || path.startsWith('/api/unified/status?')) return snapshot();
    if (path === '/api/workflow/candidates') return { items: [] };
    if (path === '/api/restore/jobs') return { jobs: [] };
    if (path === '/api/vault/status') return { initialized: false, unlocked: false };
    if (path === '/api/tools/resolve') return { input: '/tmp/demo/calculator', resolved_path: '/tmp/demo/calculator', kind: 'project', can_write_config: true, matched_tools: [] };
    if (path === '/api/tools/register') return { input: '/tmp/demo/calculator', resolved_path: '/tmp/demo/calculator', matched_tools: [], management_status: 'registered', detail: 'Local location registered; an adapter is still required.' };
    if (path === '/api/tools/plan') return plan();
    if (path === '/api/tools/apply') return { status: 'configured_unverified', verification_scope: 'configuration_files_only' };
    if (path === '/api/workflow/context-preview') return { status: 'prepared', markdown: 'pending generator test', release_id: 'release-demo' };
    return { status: 'collected', published: false };
  };
  const result = await build({ entryPoints: [fileURLToPath(new URL('../src/App.tsx', import.meta.url))], bundle: true, write: false,
    platform: 'node', format: 'cjs', external: ['react'], define: { 'import.meta.env': '{}' } });
  const context = { module: { exports: {} }, require: name => name === 'react' ? hooks : require(name),
    console, setTimeout, clearTimeout, AbortController, TextEncoder, Uint8Array, document: { documentElement: { lang: '' } }, window: { solana: wallet, addEventListener() {}, removeEventListener() {} },
    fetch: async (path, options) => {
      calls.push({ path, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : undefined });
      const response = await respond(path, options, calls);
      if (response instanceof Error) throw response;
      return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true, data: response ?? defaults(path) }) };
    },
  };
  vm.runInNewContext(result.outputFiles[0].text, context);
  const App = context.module.exports.default;
  const render = () => { cursor = 0; const tree = App(); for (const effect of effects.splice(0)) effect(); return tree; };
  const nodes = (tree, predicate) => {
    const matches = [];
    const walk = node => {
      if (!node || typeof node !== 'object') return;
      if (predicate(node)) matches.push(node);
      React.Children.forEach(node.props?.children, walk);
    };
    walk(tree); return matches;
  };
  const flush = async () => { await new Promise(setImmediate); await new Promise(setImmediate); return render(); };
  const text = node => typeof node === 'string' || typeof node === 'number' ? String(node) :
    React.Children.toArray(node?.props?.children).map(text).join('');
  const button = (tree, label) => nodes(tree, node => node.type === 'button' && text(node).includes(en(label)))[0];
  render(); let tree = await flush();
  return { calls, render, flush, nodes, text, button, get tree() { return tree; }, async click(label) { const selected = button(render(), label); assert.ok(selected, label); assert.equal(selected.props.disabled, false, label); selected.props.onClick(); tree = await flush(); return tree; } };
}

test('manual registration resolves read-only and records the input; configuration requires tool selection and hash-only confirmation', async () => {
  const app = await appHarness();
  const input = app.nodes(app.render(), node => node.props?.id === 'tool-input')[0];
  input.props.onChange({ target: { value: '/tmp/demo/calculator' } });
  const form = app.nodes(app.render(), node => node.type === 'form')[0];
  form.props.onSubmit({ preventDefault() {} }); await app.flush();
  assert.deepEqual(app.calls.filter(call => call.method === 'POST').map(call => call.path), ['/api/tools/resolve', '/api/tools/register']);
  assert.deepEqual(app.calls.find(call => call.path === '/api/tools/register').body, { input: '/tmp/demo/calculator' });
  assert.equal(app.calls.filter(call => ['/api/tools/apply', '/api/tools/bind'].includes(call.path)).length, 0);
  const select = app.nodes(app.render(), node => node.props?.id === 'manual-tool')[0];
  assert.equal(select.props.value, '', 'project basename must not choose an adapter');
  select.props.onChange({ target: { value: 'claude-code' } });
  const manualPreview = app.nodes(app.render(), node => node.type === 'button' && app.text(node) === en('预览接入计划')).at(-1);
  manualPreview.props.onClick(); await app.flush();
  assert.ok(app.text(app.render()).includes(en('确认前不会修改工具配置。仅写入所选项目的管理区块，配置成功后仍等待原生读写证据。')));
  assert.equal(app.calls.filter(call => call.path === '/api/tools/apply').length, 0);
  await app.click('确认接入');
  assert.deepEqual(app.calls.find(call => call.path === '/api/tools/apply').body, { plan_hash: 'server-owned-hash' });
  assert.equal(app.calls.filter(call => call.path === '/api/tools/bind').length, 0);
  assert.equal(app.calls.filter(call => call.path === '/api/tools/register').length, 1);
});

test('changing gateway identity aborts application and clears stale health and plan', async () => {
  let changed = false;
  const app = await appHarness(path => path === '/api/runtime/status' && changed ? { ...runtime(), data_root_id: 'other-root' } : undefined);
  await app.click('预览接入计划');
  changed = true;
  const tree = await app.click('确认接入');
  assert.equal(app.calls.filter(call => call.path === '/api/tools/apply').length, 0);
  assert.ok(app.text(tree).includes(en('无法连接本地管理服务')));
  assert.ok(!app.text(tree).includes('Automation: Healthy'));
  assert.ok(!app.button(tree, '确认接入'));
  assert.equal(app.button(tree, '整理本轮结果').props.disabled, true);
});

test('disconnected refresh clears tool success and blocks all demo writes', async () => {
  let disconnected = false;
  const app = await appHarness(() => disconnected ? new Error('network unavailable') : undefined);
  assert.ok(app.text(app.render()).includes('Automation: Healthy'));
  disconnected = true;
  await app.click('Scan local tools');
  const tree = app.render();
  assert.ok(!app.text(tree).includes('Automation: Healthy'));
  assert.equal(app.button(tree, '整理本轮结果').props.disabled, true);
  assert.equal(app.button(tree, '发布已准入内容').props.disabled, true);
});

test('collection, human review and publishing stay distinct; context preview never supplies host proof', async () => {
  const candidate = { id: 'analysis:pending-1', kind: 'analysis', state: 'pending', statement: 'example project fact', evidence_ids: ['event-a'], project_ids: ['demo-project'], can_review: true };
  const handoffMarkdown = '# Flowmory Context\n\n## Active Handoff\n- continuation_ref: task://task-1/resume\n- decisions:\n  - keep the existing interface';
  const app = await appHarness(path => path === '/api/workflow/candidates' ? { items: [candidate] } :
    path === '/api/workflow/context-preview' ? { status: 'prepared', markdown: handoffMarkdown, release_id: 'release-handoff' } : undefined);
  await app.click('整理本轮结果');
  assert.equal(app.calls.filter(call => call.path === '/api/unified/publish').length, 0);
  await app.click('接受候选');
  assert.deepEqual(app.calls.find(call => call.path.includes('/review')).body, { decision: 'accept' });
  await app.click('发布已准入内容');
  assert.equal(app.calls.filter(call => call.path === '/api/unified/publish').length, 1);
  const tree = await app.click('预览续接上下文');
  assert.ok(app.text(tree).includes('task://task-1/resume'));
  assert.ok(app.text(tree).includes('keep the existing interface'));
  assert.ok(app.text(tree).includes(en('接续状态：') + en('已准备')));
  assert.ok(app.text(tree).includes('release-handoff'));
  assert.ok(app.text(tree).includes(en('预览不会启动原生会话，也不代表已读回或已使用。')));
  assert.equal(app.calls.filter(call => call.path.includes('host-proof')).length, 0);
});

test('ordinary personal runtime cannot apply demo changes', async () => {
  const app = await appHarness(path => path === '/api/runtime/status' ? { ...runtime(), demo: false, capabilities: { collect: false, publish: false, review: false, context_preview: false } } : undefined);
  assert.equal(app.button(app.render(), '预览接入计划').props.disabled, true);
  assert.equal(app.button(app.render(), '整理本轮结果').props.disabled, true);
  assert.equal(app.calls.filter(call => call.method === 'POST').length, 0);
});

test('a double confirmation performs one apply only', async () => {
  let releaseApply;
  const app = await appHarness(path => path === '/api/tools/apply' ? new Promise(resolve => { releaseApply = resolve; }) : undefined);
  await app.click('预览接入计划');
  const confirm = app.button(app.render(), '确认接入');
  confirm.props.onClick(); confirm.props.onClick();
  await app.flush();
  assert.equal(app.calls.filter(call => call.path === '/api/tools/apply').length, 1);
  releaseApply({ status: 'configured_unverified' }); await app.flush();
});

test('publication changes while paging reset the one memory body to the first page', async () => {
  const initial = { ...snapshot(), available: true, release_id: 'release-a' };
  const later = { ...snapshot(), available: true, release_id: 'release-b', memory: { ...snapshot().memory, offset: 20 } };
  const app = await appHarness(path => path === '/api/unified/status' ? initial : path.endsWith('offset=20') ? later : path.endsWith('offset=0') ? { ...later, memory: { ...later.memory, offset: 0 } } : undefined);
  const overview = app.nodes(app.render(), node => typeof node.type === 'function' && typeof node.props?.onPage === 'function')[0];
  overview.props.onPage(20); await app.flush();
  const updated = app.nodes(app.render(), node => typeof node.type === 'function' && typeof node.props?.onPage === 'function')[0];
  assert.equal(updated.props.snapshot.release_id, 'release-b');
  assert.equal(updated.props.snapshot.memory.offset, 0);
  assert.equal(app.calls.filter(call => call.path.endsWith('offset=0')).length, 1);
});


test('actual structured event provenance renders without treating an object as a React child', async () => {
  const source = { kind: 'native-hook', path: 'native/codex-session.jsonl',
    host_proof: { integration: 'codex-hooks', event: 'Stop', session_id: 'native-session-a' },
    delivery: { format: 'markdown', context_sha256: 'context-digest', project_id: 'demo-project', stage: 'prepared' } };
  const app = await appHarness(path => path === '/api/workflow/status' ? { recent_results: [{
    event_id: 'native-event-a', project_id: 'demo-project', session_id: 'native-session-a', task_id: 'native-task-a',
    tool: 'codex', task: 'sum values', verification: ['unittest succeeded per tool report'], verification_status: 'reported',
    evidence_path: 'raw/events/native-event-a.json', source,
  }] } : undefined);
  const html = renderToStaticMarkup(app.render());
  for (const expected of ['native-hook', 'native/codex-session.jsonl', 'codex-hooks', 'context-digest', '宿主与上下文诊断', '工具自述']) assert.ok(html.includes(en(expected)), expected);
  assert.ok(!html.includes(en('验证通过')));
});


test('native callbacks and prepared context do not prove completed tasks or actual context use', async () => {
  const app = await appHarness(path => path === '/api/runtime/status' ? { ...runtime(), native_status: {
    codex: { session_id: 'codex-a', task_completed: false, test_exit_code: null },
    claude_code: { session_id: 'claude-b', release_id: 'prepared-release', task_completed: false, test_exit_code: null, readback_verified: false },
  } } : path === '/api/tools/discover' ? { ...discovery(), tools: [{ tool_id: 'codex', display_name: 'Codex', discovered: true,
    coverage_status: 'verified_callbacks', capture_status: 'verified_callbacks', delivery_status: 'prepared_for_host' }] } : undefined);
  const html = renderToStaticMarkup(app.render());
  for (const expected of ['已验证宿主回调', '上下文已准备，使用待验证', '尚未完成', '本轮上下文使用：', '尚未验证', 'prepared-release']) assert.ok(html.includes(en(expected)), expected);
  for (const claim of ['验证通过', '已验证双向读写']) assert.ok(!html.includes(en(claim)), claim);
});

test('controller verified native completion and test exit codes are separate readable facets', async () => {
  const app = await appHarness(path => path === '/api/runtime/status' ? { ...runtime(), native_status: {
    codex: { session_id: 'codex-a', task_completed: true, test_exit_code: 0 },
    claude_code: { session_id: 'claude-b', release_id: 'actual-release', readback_verified: true, task_completed: true, test_exit_code: 0 },
  } } : undefined);
  const html = renderToStaticMarkup(app.render());
  assert.equal((html.split(en('测试结果：')).length - 1), 2);
  assert.equal((html.split(en('验证通过')).length - 1), 2);
  assert.ok(html.includes(en('本轮上下文使用：') + en('已验证')));
  assert.ok(html.includes('actual-release'));
});

test('Codex App report verification does not claim native context read or callbacks', async () => {
  const app = await appHarness(path => path === '/api/runtime/status' ? { ...runtime(), native_status: {
    codex_app: { host_surface: 'codex-app', session_id: 'actual-app-review', task_completed: true,
      controller_test_exit_code: 0, test_exit_code: 0, app_result_verified: true, app_context_verified: false,
      readback_verified: false, native_callback_verified: false, release_id: 'app-release',
      context_delivery_method: 'explicit-project-context-read' },
    claude_code: { task_completed: true, test_exit_code: 0 },
  } } : undefined);
  const html = renderToStaticMarkup(app.render());
  assert.ok(html.includes('Codex App'));
  assert.ok(html.includes('app-release'));
  assert.ok(html.includes(en('显式接续报告核验：') + en('已验证')));
  assert.ok(html.includes(en('App 自动回调：') + en('尚未验证')));
  assert.ok(!html.includes(en('已验证双向读写')));
});

test('an expired current version retains a readable historical completion', async () => {
  const app = await appHarness(path => path === '/api/runtime/status' ? { ...runtime(), native_status: {
    claude_code: { task_completed: false, test_exit_code: null,
      historical_task_completed: true, historical_test_exit_code: 0, evidence_status: 'stale' },
  } } : undefined);
  const html = renderToStaticMarkup(app.render());
  assert.ok(html.includes(en('历史任务已完成；当前代码或上下文需要重新核验。')));
  assert.ok(html.includes(en('任务完成：') + en('历史已完成')));
});

const backupRecord = { status: 'complete', backup_id: 'bk_example', byte_size: 123, snapshot_hash: 'abcd1234', manifest: { total_files: 2 } };
async function localHarness(respond = () => undefined) {
  let initialized = false;
  let restoreJob = null;
  const app = await appHarness((path, options, calls) => {
    const custom = respond(path, options, calls);
    if (custom !== undefined) {
      if (path === '/api/restore/prepare') restoreJob = {
        restore_job_id: custom.job_id, job_id: custom.job_id, backup_id: 'bk_example', status: 'staged',
        evidence: { manual_report: null, native_readback: { verified: false, evidence: null }, history: { activation_receipt: null, rollback_receipt: null } },
      };
      if (path === '/api/restore/activate' && restoreJob && custom.status === 'awaiting_host_readback') {
        restoreJob = { ...restoreJob, status: custom.status, activated_at: '2026-10-18T00:00:00Z',
          evidence: { ...restoreJob.evidence, history: { activation_receipt: { type: 'historical_activation_receipt', activated_at: '2026-10-18T00:00:00Z', files_restored: custom.files_restored }, rollback_receipt: null } } };
      }
      if (path === '/api/restore/verify-readback' && restoreJob && custom.evidence_type === 'manual_report') {
        restoreJob = { ...restoreJob, evidence: { ...restoreJob.evidence, manual_report: { ...JSON.parse(options.body), reported_at: '2026-10-18T00:01:00Z' } } };
      }
      return custom;
    }
    if (path === '/api/tools/discover') return { ...discovery(), capabilities: { manual_registration: true, wallet_login: false, backup: true, restore: true } };
    if (path === '/api/auth/local') return { token: 'synthetic-token', wallet: 'local:synthetic', kind: 'local' };
    if (path === '/api/auth/me') return { wallet: 'local:synthetic', kind: 'local' };
    if (path === '/api/backup/list') return [backupRecord];
    if (path === '/api/vault/status') return { initialized, unlocked: false, vault_id: initialized ? 'vlt_synthetic' : undefined };
    if (path === '/api/vault/setup') { initialized = true; return { vault_id: 'vlt_synthetic', recovery_code: 'LWM1-synthetic' }; }
    if (path === '/api/vault/unlock') return { vault_id: 'vlt_synthetic', key_handle: 'opaque-key-handle' };
    if (path === '/api/backup/create') return backupRecord;
    if (path === '/api/restore/prepare') {
      restoreJob = { restore_job_id: 'rst_example', job_id: 'rst_example', backup_id: 'bk_example', status: 'staged',
        evidence: { manual_report: null, native_readback: { verified: false, evidence: null }, history: { activation_receipt: null, rollback_receipt: null } } };
      return { job_id: 'rst_example', status: 'staged', files_count: 2, bundle_sha256: 'example-hash' };
    }
    if (path === '/api/restore/jobs') return { jobs: restoreJob ? [{ restore_job_id: restoreJob.restore_job_id, backup_id: restoreJob.backup_id, status: restoreJob.status }] : [] };
    if (path.startsWith('/api/restore/jobs/')) return restoreJob && path.endsWith(restoreJob.restore_job_id) ? restoreJob : new Error('Restore job not found');
    return undefined;
  });
  app.nodes(app.render(), node => node.props?.['data-step'] === 3)[0].props.onClick(); await app.flush();
  await app.click('Enable local access');
  return app;
}

test('local backup access needs no wallet and provides an independent recovery download', async () => {
  const app = await localHarness();
  assert.equal(app.calls.filter(call => call.path === '/api/auth/local').length, 1);
  assert.equal(app.calls.filter(call => call.path.startsWith('/api/auth/wallet/')).length, 0);
  assert.ok(app.text(app.render()).includes('Local access enabled'));
  const link = app.nodes(app.render(), node => node.type === 'a' && node.props.download === 'Flowmory-Recovery.html')[0];
  assert.ok(link, 'offline recovery HTML must be downloadable');
  assert.equal(link.props.href, '/Flowmory-Recovery.html');
  await app.click('Lock local access');
  assert.equal(app.button(app.render(), 'Create encrypted backup').props.disabled, true);
  assert.ok(app.button(app.render(), 'Enable local access'));
});

test('navigation preserves five selected states and keeps capture controls hidden by default', async () => {
  const app = await appHarness();
  for (let step = 0; step < 5; step++) {
    app.nodes(app.render(), node => node.props?.['data-step'] === step)[0].props.onClick(); await app.flush();
    assert.equal(app.nodes(app.render(), node => node.props?.['aria-current'] === 'step')[0].props['data-step'], step);
    assert.equal(app.text(app.nodes(app.render(), node => node.props?.id === 'time')[0]), `0${step + 1} / 05`);
  }
  const controls = app.nodes(app.render(), node => node.props?.id === 'operator-panel')[0];
  assert.equal(controls.props['aria-hidden'], true);
});

test('vault setup requires re-entering the saved recovery code before a completed backup can be created', async () => {
  let initialized = false;
  const app = await localHarness(path => {
    if (path === '/api/vault/setup') { initialized = true; return { vault_id: 'vlt_synthetic', recovery_code: 'LWM1-synthetic' }; }
    if (path === '/api/vault/status') return { initialized, unlocked: initialized, vault_id: 'vlt_synthetic' };
  });
  await app.click('Initialize encrypted vault');
  assert.equal(app.button(app.render(), 'Create encrypted backup').props.disabled, true);
  assert.equal(app.calls.filter(call => call.path === '/api/vault/unlock').length, 0);
  app.nodes(app.render(), node => node.props?.id === 'unlock-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Unlock vault');
  assert.deepEqual(app.calls.find(call => call.path === '/api/vault/unlock').body, { vault_id: 'vlt_synthetic', recovery_code: 'LWM1-synthetic' });
  assert.equal(app.calls.filter(call => call.path === '/api/vault/verify-recovery').length, 1);
  assert.ok(!app.text(app.render()).includes('LWM1-synthetic'));
  await app.click('Create encrypted backup');
  assert.deepEqual(app.calls.find(call => call.path === '/api/backup/create').body, { mode: 'local', vault_id: 'vlt_synthetic', key_handle: 'opaque-key-handle' });
  assert.ok(app.text(app.render()).includes('Encrypted runtime snapshot saved'));
  assert.ok(!app.text(app.render()).includes('Full backup saved'));
  app.nodes(app.render(), node => node.props?.id === 'language-toggle')[0].props.onClick(); await app.flush();
  assert.ok(app.text(app.render()).includes('加密运行数据快照已保存'));
  assert.ok(!app.text(app.render()).includes('完整备份成功'));
  assert.equal(app.calls.filter(call => call.path.startsWith('/api/backup/jobs/')).length, 0);
});

test('an incomplete backup response cannot display backup success', async () => {
  let initialized = false;
  const app = await localHarness(path => {
    if (path === '/api/vault/setup') { initialized = true; return { vault_id: 'vlt_synthetic', recovery_code: 'LWM1-synthetic' }; }
    if (path === '/api/vault/status') return { initialized, unlocked: initialized, vault_id: 'vlt_synthetic' };
    if (path === '/api/backup/create') return { status: 'complete', backup_id: 'bk_incomplete' };
  });
  await app.click('Initialize encrypted vault');
  app.nodes(app.render(), node => node.props?.id === 'unlock-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush(); await app.click('Unlock vault');
  await app.click('Create encrypted backup');
  assert.ok(app.text(app.render()).includes('Backup receipt is incomplete'));
  assert.ok(!app.text(app.render()).includes('Encrypted runtime snapshot saved'));
});

test('activating an imported vault clears the previous vault recovery code', async () => {
  const app = await localHarness(path => path === '/api/restore/activate' ?
    { status: 'awaiting_host_readback', files_restored: 2, tools_rebound: [] } : undefined);
  await app.click('Initialize encrypted vault');
  assert.ok(app.text(app.render()).includes('LWM1-synthetic'));
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-other-vault' } }); await app.flush();
  await app.click('Prepare & verify restore'); await app.click('Confirm & activate');
  assert.ok(!app.text(app.render()).includes('LWM1-synthetic'));
  assert.equal(app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.value, '');
});

test('the backup subtitle scopes encryption to local snapshots in both languages', async () => {
  const app = await appHarness();
  app.nodes(app.render(), node => node.props?.['data-step'] === 3)[0].props.onClick(); await app.flush();
  assert.ok(app.text(app.render()).includes('Free local backup and recovery. No wallet or internet required.'));
  app.nodes(app.render(), node => node.props?.id === 'language-toggle')[0].props.onClick(); await app.flush();
  assert.ok(app.text(app.render()).includes('免费本地备份与恢复，无需钱包或互联网。'));
  assert.ok(!app.text(app.render()).includes('私密内容始终保持加密'));
});

test('restore activation reports only returned rebound tools and preserves pending native readback', async t => {
  for (const tools of [[], ['codex', 'claude-code']]) {
    await t.test(tools.length ? 'listed adapters' : 'no adapters', async () => {
      const app = await localHarness(path => path === '/api/restore/activate' ?
        { status: 'awaiting_host_readback', files_restored: 2, tools_rebound: tools } : undefined);
      app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
      app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
      assert.equal(app.calls.filter(call => call.path === '/api/restore/activate').length, 0);
      await app.click('Prepare & verify restore'); await app.click('Confirm & activate');
      assert.deepEqual(app.calls.find(call => call.path === '/api/restore/activate').body, { job_id: 'rst_example', restore_job_id: 'rst_example', approved: true });
      assert.ok(app.text(app.render()).includes(`tools rebound: ${tools.join(', ') || 'none'}`));
      assert.ok(app.text(app.render()).includes('Native tool readback is pending'));
      assert.ok(!app.text(app.render()).includes('all adapters'));
      app.nodes(app.render(), node => node.props?.id === 'language-toggle')[0].props.onClick(); await app.flush();
      assert.ok(app.text(app.render()).includes(`已重新绑定工具: ${tools.join('、') || '无'}`));
      assert.ok(app.text(app.render()).includes('原生工具读回仍待验证'));
      assert.ok(!app.text(app.render()).includes('全部适配器'));
    });
  }
});

test('changing the recovery code revokes prepared activation; refresh identity changes clear local access', async () => {
  let changed = false;
  const app = await localHarness(path => path === '/api/runtime/status' && changed ? { ...runtime(), data_root_id: 'new-root' } : undefined);
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  const code = () => app.nodes(app.render(), node => node.props?.id === 'restore-code')[0];
  code().props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Prepare & verify restore');
  assert.equal(app.button(app.render(), 'Confirm & activate').props.disabled, false);
  code().props.onChange({ target: { value: 'changed-code' } }); await app.flush();
  assert.equal(app.button(app.render(), 'Confirm & activate').props.disabled, true);
  assert.equal(app.calls.filter(call => call.path === '/api/restore/activate').length, 0);
  changed = true;
  app.nodes(app.render(), node => node.props?.['data-step'] === 0)[0].props.onClick(); await app.flush();
  await app.click('Scan local tools');
  app.nodes(app.render(), node => node.props?.['data-step'] === 3)[0].props.onClick(); await app.flush();
  assert.ok(app.button(app.render(), 'Enable local access'));
  assert.equal(app.button(app.render(), 'Create encrypted backup').props.disabled, true);
});

test('activation followed by a failed refresh cannot recreate a verified restore state', async () => {
  let offline = false;
  const app = await localHarness(path => {
    if (offline && path === '/api/runtime/status') return new Error('network unavailable');
    if (path === '/api/restore/activate') { offline = true; return { status: 'awaiting_host_readback', files_restored: 2, tools_rebound: [] }; }
  });
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Prepare & verify restore');
  const prepare = app.calls.find(call => call.path === '/api/restore/prepare');
  assert.equal(prepare.body.recovery_code, 'LWM1-synthetic');
  assert.equal('key_handle' in prepare.body, false);
  await app.click('Confirm & activate');
  assert.deepEqual(app.calls.find(call => call.path === '/api/restore/activate').body, { job_id: 'rst_example', restore_job_id: 'rst_example', approved: true });
  assert.ok(!app.text(app.render()).includes('Passed · SHA-256'));
  assert.ok(!app.button(app.render(), 'Activated'));
  assert.equal(app.button(app.render(), 'Confirm & activate').props.disabled, true);
});

test('switching language preserves the selected step, input and current runtime without new requests', async () => {
  const app = await appHarness();
  const input = app.nodes(app.render(), node => node.props?.id === 'tool-input')[0];
  input.props.onChange({ target: { value: 'User original 日本語' } });
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  const before = app.calls.length;
  const toggle = () => app.nodes(app.render(), node => node.props?.id === 'language-toggle')[0];
  toggle().props.onClick(); await app.flush();
  assert.equal(toggle().props['aria-label'], 'Switch to English');
  assert.ok(app.text(app.render()).includes('恢复备份'));
  assert.equal(app.nodes(app.render(), node => node.props?.['aria-current'] === 'step')[0].props['data-step'], 4);
  assert.equal(app.nodes(app.render(), node => node.props?.id === 'tool-input')[0].props.value, 'User original 日本語');
  assert.equal(app.calls.length, before);
  toggle().props.onClick(); await app.flush();
  assert.equal(toggle().props['aria-label'], '切换为中文');
  assert.ok(app.text(app.render()).includes('Restore backup'));
  assert.equal(app.calls.length, before);
});

test('runtime changes clear previous registration and published action results', async () => {
  let changed = false;
  const app = await appHarness(path => {
    if (path === '/api/runtime/status' && changed) return { ...runtime(), data_root_id: 'replacement-root', project: { ...runtime().project, path: '/tmp/replacement/project' } };
    if (path === '/api/tools/register') return { input: 'Cursor', matched_tools: ['cursor'], management_status: 'registered', detail: 'Synthetic registration' };
  });
  const form = app.nodes(app.render(), node => node.type === 'form')[0];
  form.props.onSubmit({ preventDefault() {} }); await app.flush();
  const manualResult = () => app.nodes(app.render(), node => node.props?.id === 'manual-result')[0];
  assert.ok(app.text(manualResult()).includes('Registered'));
  await app.click('Collect this round');
  assert.ok(app.nodes(app.render(), node => node.props?.className === 'result-message').length);
  changed = true; await app.click('Scan local tools');
  assert.ok(!app.text(manualResult()).includes('Registered'));
  assert.equal(app.nodes(app.render(), node => node.props?.className === 'result-message').length, 0);
  assert.equal(app.nodes(app.render(), node => node.props?.id === 'binding-project')[0].props.value, '/tmp/replacement/project');
});

test('activation refreshes available backup records instead of retaining nonexistent downloads', async () => {
  let activated = false;
  const app = await localHarness(path => {
    if (path === '/api/restore/activate') { activated = true; return { status: 'awaiting_host_readback', files_restored: 2, tools_rebound: [] }; }
    if (path === '/api/backup/list' && activated) return [];
  });
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Prepare & verify restore'); await app.click('Confirm & activate');
  assert.ok(app.calls.filter(call => call.path === '/api/backup/list').length >= 2);
  assert.equal(app.button(app.render(), 'Download snapshot'), undefined);
  assert.ok(app.button(app.render(), 'Activated'));
});

test('a fresh local session reloads durable restore jobs and keeps manual, native, and transaction evidence separate', async () => {
  const first = { restore_job_id: 'rst_first', backup_id: 'bk_first', status: 'awaiting_host_readback',
    evidence: { manual_report: { tool_id: 'cursor', session_id: 'manual-session', marker: 'human marker', reported_at: '2026-10-18T00:00:00Z' },
      native_readback: { verified: false, evidence: null },
      history: { activation_receipt: { type: 'historical_activation_receipt', activated_at: '2026-10-18T00:00:00Z', files_restored: 2 }, rollback_receipt: null } } };
  const second = { restore_job_id: 'rst_second', backup_id: 'bk_second', status: 'staged',
    evidence: { manual_report: null, native_readback: { verified: false, evidence: null }, history: { activation_receipt: null, rollback_receipt: null } } };
  const app = await localHarness(path => path === '/api/restore/jobs' ? { jobs: [
    { restore_job_id: first.restore_job_id, backup_id: first.backup_id, status: first.status },
    { restore_job_id: second.restore_job_id, backup_id: second.backup_id, status: second.status },
  ] } : path === '/api/restore/jobs/rst_first' ? first : path === '/api/restore/jobs/rst_second' ? second : undefined);
  const panel = () => app.nodes(app.render(), node => node.props?.id === 'restore-jobs')[0];
  assert.ok(app.calls.some(call => call.path === '/api/restore/jobs'), 'sign-in reloads the persisted job index');
  assert.ok(app.calls.some(call => call.path === '/api/restore/jobs/rst_first'), 'the selected job detail is read');
  assert.equal(app.nodes(panel(), node => node.props?.id === 'restore-job-select')[0].props.value, 'rst_first');
  for (const expected of ['human report, not proof of native readback', 'No trusted native readback evidence', 'historical transaction data', 'manual-session']) {
    assert.ok(app.text(panel()).includes(expected), expected);
  }
  assert.ok(!app.text(panel()).includes('Verified with native evidence'));

  app.nodes(panel(), node => node.props?.id === 'restore-job-select')[0].props.onChange({ target: { value: 'rst_second' } });
  await app.flush();
  assert.ok(app.calls.some(call => call.path === '/api/restore/jobs/rst_second'), 'selecting a different job reads its durable detail');
  assert.ok(app.text(panel()).includes('No manual report has been recorded.'));
  assert.ok(app.text(panel()).includes('No activation receipt exists.'));
  assert.ok(!app.text(panel()).includes('manual-session'));
});

test('a fresh local session can resume project binding and report each selected restore job independently', async () => {
  const makeJob = (restore_job_id, sourceId, manual_report = null) => ({
    restore_job_id, backup_id: `bk_${restore_job_id}`, status: 'awaiting_host_readback', files_restored: 2,
    evidence: { manual_report, native_readback: { verified: false, evidence: null },
      history: { activation_receipt: { type: 'historical_activation_receipt', activated_at: '2026-10-18T00:00:00Z', files_restored: 2 }, rollback_receipt: null } },
    sourceId,
  });
  const jobs = new Map([
    ['rst_first', makeJob('rst_first', 'source-project-one')],
    ['rst_second', makeJob('rst_second', 'source-project-two')],
  ]);
  const app = await localHarness((path, options) => {
    if (path === '/api/restore/jobs') return { jobs: [...jobs.values()].map(({ restore_job_id, backup_id, status }) => ({ restore_job_id, backup_id, status })) };
    if (path.startsWith('/api/restore/jobs/')) return jobs.get(path.split('/').pop()) || new Error('Restore job not found');
    if (path.startsWith('/api/restore/projects?restore_job_id=')) {
      const jobId = decodeURIComponent(path.split('=').pop());
      const job = jobs.get(jobId);
      return { restore_job_id: jobId, projects: [{ project_id: job.sourceId, label: job.sourceId }] };
    }
    if (path === '/api/tools/plan') return { ...plan(), restore_job_id: options.body && JSON.parse(options.body).restore_job_id,
      source_project_id: options.body && JSON.parse(options.body).source_project_id };
    if (path === '/api/restore/verify-readback') {
      const report = JSON.parse(options.body);
      const job = jobs.get(report.restore_job_id);
      job.evidence.manual_report = { ...report, reported_at: '2026-10-18T00:01:00Z' };
      return { status: 'awaiting_host_readback', verified: false, evidence_type: 'manual_report' };
    }
    return undefined;
  });

  const binding = () => app.nodes(app.render(), node => node.props?.id === 'restore-binding')[0];
  assert.ok(binding(), 'an activated durable job restores the binding panel after a fresh local login');
  assert.equal(app.nodes(binding(), node => node.props?.id === 'restore-source-project')[0].props.value, 'source-project-one');
  app.nodes(binding(), node => node.props?.id === 'restore-target-tool')[0].props.onChange({ target: { value: 'claude-code' } }); await app.flush();
  const preview = app.nodes(binding(), node => node.props?.id === 'restore-preview')[0];
  assert.equal(preview.props.disabled, false);
  preview.props.onClick(); await app.flush();
  assert.deepEqual(app.calls.find(call => call.path === '/api/tools/plan').body, {
    tool_id: 'claude-code', project_path: '/tmp/demo/calculator',
    restore_job_id: 'rst_first', source_project_id: 'source-project-one',
  });

  const setReportField = async (id, value) => {
    const input = app.nodes(app.render(), node => node.props?.id === id)[0];
    input.props.onChange({ target: { value } });
    await app.flush();
  };
  assert.ok(app.nodes(app.render(), node => node.props?.id === 'readback-form')[0]);
  await setReportField('readback-tool', 'claude-code');
  await setReportField('readback-session', 'session-one');
  await setReportField('readback-marker', 'marker-one');
  app.nodes(app.render(), node => node.props?.id === 'readback-form')[0].props.onSubmit({ preventDefault() {} }); await app.flush();
  assert.ok(!app.nodes(app.render(), node => node.props?.id === 'readback-form').length, 'the saved report belongs to the first job');

  const selector = app.nodes(app.render(), node => node.props?.id === 'restore-job-select')[0];
  selector.props.onChange({ target: { value: 'rst_second' } }); await app.flush();
  assert.ok(binding(), 'the second activated job also restores its binding panel');
  const secondForm = app.nodes(app.render(), node => node.props?.id === 'readback-form')[0];
  assert.ok(secondForm, 'a second unreported job keeps its own report form available');
  assert.equal(app.nodes(secondForm, node => node.props?.id === 'readback-tool')[0].props.disabled, false);
  await setReportField('readback-tool', 'codex');
  await setReportField('readback-session', 'session-two');
  await setReportField('readback-marker', 'marker-two');
  assert.equal(app.nodes(app.render(), node => node.props?.type === 'submit' && app.text(node) === en('登记人工报告'))[0].props.disabled, false);
});


// A successful HTTP envelope must not turn a pending/invalid restore into success.
test('restore preparation requires a staged job before activation is available', async () => {
  const app = await localHarness(path => path === '/api/restore/prepare' ?
    { job_id: 'rst_pending', status: 'pending', files_count: 2, bundle_sha256: 'example-hash' } : undefined);
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Prepare & verify restore');
  assert.equal(app.button(app.render(), 'Confirm & activate').props.disabled, true);
  assert.ok(!app.text(app.render()).includes('Integrity and decryption verified'));
});

test('restore activation requires the awaiting-host-readback state', async () => {
  const app = await localHarness(path => path === '/api/restore/activate' ?
    { status: 'pending', files_restored: 2, tools_rebound: [] } : undefined);
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Prepare & verify restore'); await app.click('Confirm & activate');
  assert.ok(!app.button(app.render(), 'Activated'));
  assert.ok(!app.text(app.render()).includes('Restore activated; native readback pending'));
});

test('a manual readback report preserves the pending native-proof boundary', async () => {
  const app = await localHarness(path => path === '/api/restore/activate' ?
    { status: 'awaiting_host_readback', files_restored: 2, tools_rebound: ['codex'] } :
    path === '/api/restore/verify-readback' ? { status: 'awaiting_host_readback', verified: false, evidence_type: 'manual_report' } : undefined);
  app.nodes(app.render(), node => node.props?.['data-step'] === 4)[0].props.onClick(); await app.flush();
  app.nodes(app.render(), node => node.props?.id === 'restore-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush();
  await app.click('Prepare & verify restore'); await app.click('Confirm & activate');
  const form = app.nodes(app.render(), node => node.props?.id === 'readback-form')[0];
  assert.ok(form, 'activated recovery can record a manual report without promoting it to proof');
  for (const [id, value] of [['readback-tool', 'codex'], ['readback-session', ' native-session '], ['readback-marker', ' fixture marker ']]) {
    app.nodes(app.render(), node => node.props?.id === id)[0].props.onChange({ target: { value } }); await app.flush();
  }
  await app.nodes(app.render(), node => node.props?.id === 'readback-form')[0].props.onSubmit({ preventDefault() {} }); await app.flush();
  assert.deepEqual(app.calls.find(call => call.path === '/api/restore/verify-readback').body,
    { restore_job_id: 'rst_example', tool_id: 'codex', marker: 'fixture marker', session_id: 'native-session' });
  assert.ok(app.text(app.render()).includes('Manual report recorded; native readback is still pending.'));
  assert.ok(!app.text(app.render()).includes('Native readback verified'));
  assert.ok(app.text(app.render()).includes('Recorded; this is a human report, not proof of native readback.'));
});

test('locking access explicitly invalidates the opaque vault handle before revoking the session', async () => {
  const app = await localHarness();
  await app.click('Initialize encrypted vault');
  app.nodes(app.render(), node => node.props?.id === 'unlock-code')[0].props.onChange({ target: { value: 'LWM1-synthetic' } }); await app.flush(); await app.click('Unlock vault');
  await app.click('Lock local access');
  const ending = app.calls.filter(call => call.path === '/api/vault/lock' || call.path === '/api/auth/logout');
  assert.deepEqual(ending.map(call => call.path), ['/api/vault/lock', '/api/auth/logout']);
  assert.deepEqual(ending[0].body, { key_handle: 'opaque-key-handle' });
  assert.equal(app.button(app.render(), 'Create encrypted backup').props.disabled, true);
});
