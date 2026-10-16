import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const webRoot = fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(new URL('../package.json', import.meta.url));
async function bundle(path) {
  const result = await build({ entryPoints: [webRoot + path], bundle: true, write: false, platform: 'node', format: 'cjs', external: ['react'], define: { 'import.meta.env': '{}' } });
  const context = { module: { exports: {} }, require, TextEncoder, Uint8Array, console, setTimeout, clearTimeout };
  vm.runInNewContext(result.outputFiles[0].text, context);
  return context.module.exports;
}

test('the root presents the five demo-aligned workspace steps with the original tool and wallet functions', async () => {
  const { default: App } = await bundle('src/App.tsx');
  const html = renderToStaticMarkup(React.createElement(App));
  assert.match(html, /Local tools &amp; automation/);
  assert.match(html, /Local encrypted backup/);
  for (const title of ['Auto-discover', 'Add a tool', 'Workflow &amp; memory', 'Local backup', 'Restore backup']) assert.ok(html.includes(title), title);
  assert.match(html, /tool-input/);
  assert.match(html, /App name or local path/);
  assert.equal((html.match(/<section id="step-\d+"/g) ?? []).length, 5);
  assert.match(html, /data-recall-search="true"/);
  assert.doesNotMatch(html, /团队|套餐|新建项目|New project|Subscription plans/);
  assert.doesNotMatch(html, /链上备份<\/button>/);
});

test('workflow tab presents one user workflow and one memory body within the existing entries', async () => {
  const { default: App } = await bundle('src/App.tsx');
  const html = renderToStaticMarkup(React.createElement(App));
  assert.equal((html.match(/data-unified-object="workflow"/g) ?? []).length, 1);
  assert.equal((html.match(/data-unified-object="memory"/g) ?? []).length, 1);
  assert.match(html, /My workflow/);
  assert.match(html, /My memory/);
  assert.match(html, /Loading · Reading the local publication/);
  assert.equal((html.match(/<section id="step-\d+"/g) ?? []).length, 5);
  assert.equal((html.match(/data-step=/g) ?? []).length, 5);
  assert.match(html, /Recent captures/);
});

test('unified overview displays published content and provenance without treating rules as completed tasks', async () => {
  const { default: Overview } = await bundle('src/UnifiedOverview.tsx');
  const item = { id: 'rule-1', text: '示例发布规则', tool: 'codex', source: 'agents', line: 6, scope: 'global', section: [] };
  const snapshot = { available: true, release_id: 'release-example', generated_at: '2026-10-12T10:00:00Z',
    coverage: { published_sources: ['codex'], captured_sources: ['codex', 'shell'], unmerged_sources: ['shell'] },
    workflow: { id: 'workflow', basis: 'published_rules', steps: ['读取证据', '验证结果'], loop_source: item, ambiguous_loop: false, rule_count: 1, rules: [item] },
    memory: { id: 'memory', total_count: 2, scope_counts: { global: 1, project: 1, unknown: 0 }, conflict_count: 1, offset: 0, page_size: 20, items: [item] } };
  const html = renderToStaticMarkup(React.createElement(Overview, { snapshot, loading: false, error: '', onPage: () => {} }));
  assert.match(html, /release-example/);
  assert.match(html, /读取证据/);
  assert.match(html, /验证结果/);
  assert.match(html, /示例发布规则/);
  assert.match(html, /rule-1/);
  assert.match(html, /待融合/);
  assert.doesNotMatch(html, /结构示意|验证通过|任务已完成/);
});

const unifiedSnapshot = () => {
  const source = { id: 'source-a', text: '先核实再执行', tool: 'codex', source: 'agents', line: 6, scope: 'global', section: [],
    provenance: [{ tool: 'codex', source_label: 'agents', event_id: 'evidence-a' }, { tool: 'opencode', source_label: 'patterns', candidate_id: 'evidence-b' }] };
  return { available: true, release_id: 'release-synthetic', generated_at: '2026-10-12T10:00:00Z',
    coverage: { published_sources: ['codex', 'opencode'], captured_sources: ['codex', 'opencode', 'shell'], unmerged_sources: ['shell'] },
    workflow: { id: 'workflow', basis: 'fused_evidence', steps: ['核实', '执行'], loop_source: source, ambiguous_loop: false, rule_count: 1, rules: [source],
      workflows: [{ id: 'process-a', title: '代码变更流程', summary: '合并后的示例流程', scope: ['example-project'], status: 'active', trigger: '修改代码时',
        steps: ['读代码', '运行测试'], exceptions: ['没有变化时跳过修改'], verification: ['保留测试证据'], sources: [source] },
      { id: 'process-b', title: '资料整理流程', scope: 'global', steps: ['整理来源'], sources: [{ ...source, id: 'source-b', tool: 'opencode' }] }] },
    memory: { id: 'memory', total_count: 25, scope_counts: { global: 15, project: 10, unknown: 0 }, conflict_count: 2, offset: 0, page_size: 20,
      items: Array.from({ length: 20 }, (_, i) => ({ ...source, id: `item-${i}`, text: `示例记忆 ${i}`, scope: i < 15 ? 'global' : ['example-project'] })) } };
};

test('multiple merged processes stay inside one workflow with source gaps and scoped memory', async () => {
  const { default: Overview } = await bundle('src/UnifiedOverview.tsx');
  const html = renderToStaticMarkup(React.createElement(Overview, { snapshot: unifiedSnapshot(), loading: false, onPage: () => {} }));
  assert.equal((html.match(/data-unified-object="workflow"/g) ?? []).length, 1);
  assert.equal((html.match(/data-unified-object="memory"/g) ?? []).length, 1);
  for (const text of ['代码变更流程', '资料整理流程', '修改代码时', '读代码', '运行测试', '保留测试证据', 'example-project', 'OpenCode', 'evidence-a', 'evidence-b', 'patterns', 'Shell', '待融合', '冲突记录', '1–20']) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /结构示意|任务已完成/);
});

test('unavailable and failed unified publications do not show stale success or zero invented memory', async () => {
  const { default: Overview } = await bundle('src/UnifiedOverview.tsx');
  const failed = renderToStaticMarkup(React.createElement(Overview, { snapshot: unifiedSnapshot(), loading: false, error: '本地发布读取失败' }));
  assert.match(failed, /读取失败|本地发布读取失败/);
  assert.doesNotMatch(failed, /release-synthetic|示例记忆|代码变更流程|真实发布/);
  const missing = renderToStaticMarkup(React.createElement(Overview, { loading: false }));
  assert.match(missing, /尚无发布|未找到当前统一发布/);
  assert.doesNotMatch(missing, /结构示意|真实发布|0条有效记忆/);
  const empty = unifiedSnapshot();
  empty.workflow = { ...empty.workflow, steps: [], rules: [], workflows: [], rule_count: 0 };
  empty.memory = { ...empty.memory, total_count: 0, items: [], scope_counts: { global: 0, project: 0, unknown: 0 } };
  const emptyHtml = renderToStaticMarkup(React.createElement(Overview, { snapshot: empty, loading: false }));
  assert.match(emptyHtml, /尚无有效工作流内容/);
  assert.match(emptyHtml, /尚无有效记忆内容/);
});

test('English unified data and paging preserve a single memory body', async () => {
  const { default: Overview } = await bundle('src/UnifiedOverview.tsx');
  const snapshot = unifiedSnapshot();
  snapshot.memory = { ...snapshot.memory, offset: 20, items: snapshot.memory.items.slice(0, 5) };
  const pages = [];
  const props = { language: 'en', snapshot, loading: false, onPage: (offset) => pages.push(offset) };
  const html = renderToStaticMarkup(React.createElement(Overview, props));
  assert.match(html, /My workflow|My memory/);
  assert.match(html, /Captured sources|Not yet merged|Conflict records/);
  assert.match(html, /21–25/);
  const buttons = [];
  const walk = element => {
    if (!element || typeof element !== 'object') return;
    if (element.type === 'button') buttons.push(element);
    React.Children.forEach(element.props?.children, walk);
  };
  walk(Overview(props));
  assert.equal(buttons[0].props.disabled, false);
  assert.equal(buttons[1].props.disabled, true);
  buttons[0].props.onClick();
  assert.deepEqual(pages, [0]);
  const first = Overview({ ...props, snapshot: unifiedSnapshot() });
  buttons.length = 0;
  walk(first);
  assert.equal(buttons[0].props.disabled, true);
  assert.equal(buttons[1].props.disabled, false);
  buttons[1].props.onClick();
  assert.deepEqual(pages, [0, 20]);
});

test('workflow rings use the reference positions for four steps and preserve other step counts', async () => {
  const { default: Overview } = await bundle('src/UnifiedOverview.tsx');
  const snapshot = unifiedSnapshot();
  snapshot.workflow.steps = ['Sync', 'Verify', 'Execute', 'Write back'];
  const four = renderToStaticMarkup(React.createElement(Overview, { language: 'en', snapshot, loading: false }));
  for (let index = 1; index <= 4; index++) assert.ok(four.includes(`<span class="node n${index}">${index}</span>`));
  assert.match(four, /<strong>4<\/strong><small>WORKFLOW STEPS/);
  assert.equal((four.match(/<summary class="expand-toggle"/g) || []).length, 2);
  assert.doesNotMatch(four, /<summary[^>]*(tabindex|aria-expanded)/i, 'native summary owns its keyboard and expanded state');
  snapshot.workflow.steps.push('Archive');
  const five = renderToStaticMarkup(React.createElement(Overview, { language: 'en', snapshot, loading: false }));
  assert.equal((five.match(/class="node" style=/g) || []).length, 5);
  assert.match(five, /<strong>5<\/strong><small>WORKFLOW STEPS/);
  snapshot.workflow.steps = [];
  snapshot.workflow.rule_count = 17;
  const noSteps = renderToStaticMarkup(React.createElement(Overview, { language: 'en', snapshot, loading: false }));
  assert.match(noSteps, /<strong>2<\/strong><small>PUBLISHED PROCESSES/);
  assert.match(noSteps, /aria-label="2 published processes"/);
  assert.match(noSteps, /PUBLISHED PROCESSES/);
  assert.doesNotMatch(noSteps, /aria-label="17 workflow steps"/);
  assert.ok(noSteps.includes('Working rules') && noSteps.includes('(17)'), 'rules remain readable without becoming step counts');
  assert.ok(noSteps.includes('代码变更流程') && noSteps.includes('资料整理流程'), 'merged processes remain readable');
});

test('project scopes stay original strings and unknown memory counts remain unknown', async () => {
  const { default: Overview } = await bundle('src/UnifiedOverview.tsx');
  const snapshot = unifiedSnapshot();
  const originalScope = '项目甲 Project-A';
  snapshot.workflow.workflows[0].scope = originalScope;
  snapshot.memory = { ...snapshot.memory, total_count: null, items: [{ ...snapshot.memory.items[0], scope: originalScope }] };
  for (const language of ['en', 'zh']) {
    const html = renderToStaticMarkup(React.createElement(Overview, { language, snapshot, loading: false, onPage: () => {} }));
    assert.ok(html.includes(`<small>${originalScope} ·`), 'memory retains its exact project scope');
    assert.ok(html.includes(`<small>${originalScope} · ${language === 'en' ? 'Active' : '生效'}`), 'workflow retains its exact project scope');
    assert.ok(html.includes(language === 'en' ? 'Global' : '全局'), 'global scopes are still recognized');
    assert.match(html, /<strong>—<\/strong><small>/);
    assert.match(html, /1–1<!-- --> \/ <!-- -->—|1–1 \/ —/);
    assert.ok(!html.includes(language === 'en' ? 'null active memory entries' : 'null 条有效记忆'));
    assert.ok(!html.includes(language === 'en' ? 'The current publication has no active memory entries.' : '当前发布尚无有效记忆内容。'));
    assert.ok(html.includes('evidence-a') && html.includes('evidence-b'), 'count uncertainty does not discard provenance');
  }
});

test('retired product modules are retained outside the active build', () => {
  for (const path of ['views', 'components', 'api/adapters', 'mocks', 'web3']) {
    assert.equal(existsSync(new URL(`../src/${path}`, import.meta.url)), false);
  }
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8');
  assert.doesNotMatch(app, /localStorage|sessionStorage|mock|fakeOrRealSig/);
});

test('wallet login requires signature and server session verification', async () => {
  const { loginWithWallet } = await bundle('src/api/wallet.ts');
  const calls = [];
  const wallet = { connect: async () => ({ publicKey: { toString: () => 'wallet-address' } }), signMessage: async (bytes) => {
    assert.equal(new TextDecoder().decode(bytes), 'domain-bound challenge');
    return { signature: new Uint8Array([0, 15, 255]) };
  } };
  const request = async (path, init) => {
    calls.push({ path, init });
    if (path.endsWith('/nonce')) return { nonce: 'nonce-1', message: 'domain-bound challenge' };
    if (path.endsWith('/verify')) return { token: 'memory-token', wallet: 'wallet-address' };
    return { wallet: 'wallet-address' };
  };
  const session = await loginWithWallet(wallet, request);
  assert.equal(session.wallet, 'wallet-address');
  assert.deepEqual(JSON.parse(calls[1].init.body), { address: 'wallet-address', nonce: 'nonce-1', signature: '000fff' });
  assert.equal(calls[2].init.headers.Authorization, 'Bearer memory-token');
});

test('rejected wallet signing never creates a server session', async () => {
  const { loginWithWallet } = await bundle('src/api/wallet.ts');
  const paths = [];
  const wallet = { connect: async () => ({ publicKey: { toString: () => 'wallet-address' } }), signMessage: async () => { throw new Error('User rejected'); } };
  await assert.rejects(loginWithWallet(wallet, async (path) => { paths.push(path); return { nonce: 'nonce' }; }), /User rejected/);
  assert.deepEqual(paths, ['/api/auth/wallet/nonce']);
});

test('wallet address mismatch cannot become a logged-in session', async () => {
  const { loginWithWallet } = await bundle('src/api/wallet.ts');
  const wallet = { connect: async () => ({ publicKey: { toString: () => 'address-a' } }), signMessage: async () => new Uint8Array([1]) };
  await assert.rejects(loginWithWallet(wallet, async (path) => path.endsWith('/nonce') ? { nonce: 'nonce' } : { token: 'token', wallet: 'address-b' }), /身份验证结果不一致/);
});
