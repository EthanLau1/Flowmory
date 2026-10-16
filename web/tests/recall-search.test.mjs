import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const require = createRequire(new URL('../package.json', import.meta.url));
const root = new URL('../src/', import.meta.url);

async function compile(entry, globals = {}) {
  const result = await build({
    entryPoints: [fileURLToPath(new URL(entry, root))],
    bundle: true,
    write: false,
    platform: 'node',
    format: 'cjs',
    external: ['react'],
    define: { 'import.meta.env': '{}' },
  });
  const context = { module: { exports: {} }, require, console, setTimeout, clearTimeout, AbortController: globalThis.AbortController, ...globals };
  vm.runInNewContext(result.outputFiles[0].text, context);
  return context.module.exports;
}

test('the workspace exposes deterministic local recall with the shared API route', async () => {
  const app = await compile('App.tsx');
  const html = renderToStaticMarkup(React.createElement(app.default));
  assert.match(html, /data-recall-search="true"/);
  assert.match(html, /aria-label="Search local memory"/);
  assert.match(html, /No model calls/);

  const endpoints = await compile('api/endpoints.ts');
  assert.equal(endpoints.ENDPOINTS.recall, '/api/memory/recall');
});

test('recallMemory sends the question, project scope, and session to the local gateway', async () => {
  const calls = [];
  const api = await compile('api/recall.ts', {
    fetch: async (url, init) => {
      calls.push({ url, init });
      return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true, data: { scope: 'project' } }) };
    },
  });

  const result = await api.recallMemory({
    question: '  why was this verified?  ',
    projectPath: '/synthetic/project',
    token: 'synthetic-session',
    mode: 'deep',
  });

  assert.deepEqual(JSON.parse(JSON.stringify(result)), { scope: 'project' });
  assert.equal(calls[0].url, '/api/memory/recall');
  assert.equal(calls[0].init.method, 'POST');
  assert.equal(calls[0].init.headers.Authorization, 'Bearer synthetic-session');
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    question: 'why was this verified?', project_path: '/synthetic/project', limit: 6, mode: 'deep',
  });
});
