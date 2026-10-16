import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const require = createRequire(new URL('../package.json', import.meta.url));
const compiled = await build({ entryPoints: [fileURLToPath(new URL('../src/UnifiedOverview.tsx', import.meta.url))], bundle: true, write: false, platform: 'node', format: 'cjs', external: ['react'] });
const context = { module: { exports: {} }, require };
vm.runInNewContext(compiled.outputFiles[0].text, context);
const Overview = context.module.exports.default;
const record = {
  id: 'observed-a', state: 'observed', project_id: 'synthetic-project', tool: 'claude-code', task: 'Inspect a synthetic change', task_id: 'task-a', session_ids: ['session-a'], evidence_ids: ['event-a'],
  steps: ['Inspect source', 'Run checks'], step_variants: [{ steps: ['Inspect source', 'Run checks'], evidence_ids: ['event-a'] }],
  decisions: ['Keep the public API'], changes: ['Update one handler'], verification: ['Source reports a unit check'], risks: ['Host readback pending'], open_questions: ['Does the host load this release?'],
};
const snapshot = records => ({ available: true, release_id: 'release-synthetic', generated_at: null,
  coverage: { published_sources: ['claude-code'], captured_sources: ['claude-code'], unmerged_sources: [] },
  workflow: { id: 'workflow', basis: 'fused_evidence', steps: [], loop_source: null, ambiguous_loop: false, rule_count: 0, rules: [], records },
  memory: { id: 'memory', total_count: 0, scope_counts: { global: 0, project: 0, unknown: 0 }, conflict_count: 0, offset: 0, page_size: 20, items: [] } });
const render = (records, props = {}) => renderToStaticMarkup(React.createElement(Overview, { snapshot: snapshot(records), loading: false, ...props }));

test('observed records are visible inside the existing workflow with categories and provenance', () => {
  const html = render([record], { language: 'en' });
  for (const value of ['Automatically organized records', 'Observed', 'synthetic-project', 'Claude Code', 'task-a', 'session-a', 'event-a', record.task, ...record.steps, ...record.decisions, ...record.changes, ...record.verification, ...record.risks, ...record.open_questions]) assert.ok(html.includes(value), value);
  for (const label of ['Decisions', 'Changes', 'Verification records', 'Risks', 'Open questions', 'Explicit source steps', 'Source event IDs']) assert.ok(html.includes(label), label);
  assert.equal((html.match(/data-unified-object="workflow"/g) ?? []).length, 1);
  assert.match(html, /<strong>1<\/strong><small>OBSERVED RECORDS/);
  assert.match(html, /aria-label="1 observed records"/);
  assert.doesNotMatch(html, /No explicit step chain found; original rules are retained/);
  assert.doesNotMatch(html, /The current publication has no active workflow content|Verified execution|Awaiting approval/);
  assert.ok(html.indexOf(record.task) > html.indexOf('<details'));
});

test('explicit global steps and published processes keep their existing count priority', () => {
  const data = snapshot([record]);
  data.workflow.workflows = [{ id: 'published-process', steps: ['Published process step'] }];
  let html = render([record], { language: 'en', snapshot: data });
  assert.match(html, /<strong>1<\/strong><small>PUBLISHED PROCESSES/);
  data.workflow.steps = ['Explicit global step', 'Verify global step'];
  html = render([record], { language: 'en', snapshot: data });
  assert.match(html, /<strong>2<\/strong><small>WORKFLOW STEPS/);
});

test('source order disagreements retain each variant and its source without inventing a shared chain', () => {
  const html = render([{ ...record, steps: [], step_variants: [record.step_variants[0], { steps: ['Run checks', 'Inspect source'], evidence_ids: ['event-b'] }] }]);
  assert.match(html, /来源顺序不同，保留各自记录/);
  assert.match(html, /event-a/);
  assert.match(html, /event-b/);
  assert.match(html, /Inspect source<\/li><li>Run checks/);
  assert.match(html, /Run checks<\/li><li>Inspect source/);
});

test('unordered records do not become ordered steps, and read errors hide stale records', () => {
  const unordered = { ...record, steps: [], step_variants: [] };
  const html = render([unordered], { language: 'en' });
  assert.doesNotMatch(html, /Explicit source steps|<ol>/);
  assert.match(html, /Source reports a unit check/);
  assert.doesNotMatch(render([record], { error: 'Read failed' }), /Inspect a synthetic change|event-a|Automatically organized records/);
  assert.match(render(undefined), /当前发布尚无有效工作流内容/);
});
