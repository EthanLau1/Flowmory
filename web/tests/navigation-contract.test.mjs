import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
const require = createRequire(new URL('../package.json', import.meta.url));

test('the shared workspace navigation controls five named panels and defaults to English', async () => {
  const result = await build({ entryPoints: [fileURLToPath(new URL('../src/App.tsx', import.meta.url))], bundle: true, write: false, platform: 'node', format: 'cjs', external: ['react'], define: { 'import.meta.env': '{}' } });
  const context = { module: { exports: {} }, require, console, setTimeout, clearTimeout };
  vm.runInNewContext(result.outputFiles[0].text, context);
  const html = renderToStaticMarkup(React.createElement(context.module.exports.default));
  assert.match(html, /data-workspace-shell="connected"/);
  for (let index = 0; index < 5; index++) {
    assert.match(html, new RegExp(`<section id="step-${index}"[^>]*aria-label="[^"]+"`));
    assert.match(html, new RegExp(`<button[^>]*data-step="${index}"[^>]*aria-controls="step-${index}"`));
  }
  assert.equal((html.match(/<section id="step-\d+"/g) || []).length, 5);
  assert.equal((html.match(/aria-current="step"/g) || []).length, 1);
  assert.match(html, /My workflow/);
  assert.match(html, /id="language-toggle"/);
});
