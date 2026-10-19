import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const require = createRequire(new URL('../package.json', import.meta.url));
async function bundle(path, globals = {}) {
  const result = await build({ entryPoints: [fileURLToPath(new URL(path, import.meta.url))], bundle: true, write: false, platform: 'node', format: 'cjs', external: ['react'], define: { 'import.meta.env': '{}' } });
  const context = { module: { exports: {} }, require, console, setTimeout, clearTimeout, ...globals };
  vm.runInNewContext(result.outputFiles[0].text, context);
  return context.module.exports;
}

test('the default English interface renders all five steps with the Chinese toggle at the top right', async () => {
  const { default: App } = await bundle('../src/App.tsx', { localStorage: { getItem: () => 'en' } });
  const html = renderToStaticMarkup(React.createElement(App));
  for (const text of ['Local tools &amp; automation', 'Add a tool', 'Workflow &amp; memory', 'My workflow', 'My memory', 'Local encrypted backup', 'Restore backup', 'Restore to a new workspace']) assert.ok(html.includes(text), text);
  assert.equal((html.match(/data-step=/g) || []).length, 5);
  assert.match(html, /id="language-toggle"/);
  assert.match(html, /切换为中文/);
  assert.doesNotMatch(html.replace(/<button id="language-toggle"[\s\S]*?<\/button>/, ''), /[\u3400-\u9fff]/);
});

test('language preference persists independently of sessions and survives unavailable storage', async () => {
  const saved = new Map();
  const document = { documentElement: { lang: '' } };
  const localStorage = { getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value) };
  const i18n = await bundle('../src/i18n.ts', { localStorage, document });
  assert.equal(i18n.readLanguage(), 'zh');
  i18n.saveLanguage('en');
  assert.equal(document.documentElement.lang, 'en');
  assert.equal(i18n.readLanguage(), 'en');
  i18n.saveLanguage('zh');
  assert.equal(document.documentElement.lang, 'zh-CN');
  assert.equal(saved.size, 1);
  const blocked = await bundle('../src/i18n.ts', { localStorage: { getItem() { throw Error('blocked'); }, setItem() { throw Error('blocked'); } }, document });
  assert.equal(blocked.readLanguage(), 'zh');
  assert.doesNotThrow(() => blocked.saveLanguage('en'));
});

test('every Chinese interface literal has an English translation', async () => {
  const { translate } = await bundle('../src/i18n.ts');
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8');
  for (const match of app.matchAll(/\bt\("([^"\n]*)"\)/g)) {
    if (/[\u3400-\u9fff]/.test(match[1])) assert.notEqual(translate(match[1], 'en'), match[1], match[1]);
  }
});

test('retained messages and coded errors can be rendered in either language after switching', async () => {
  const { displayMessage, errorMessage } = await bundle('../src/i18n.ts');
  const saved = { zh: '已保存 3 个文件', en: 'Saved 3 files' };
  for (const language of ['en', 'zh', 'en', 'zh']) assert.equal(displayMessage(saved, language), saved[language]);
  for (const code of ['E_NETWORK', 'E_NONCE', 'E_SIGNATURE', 'E_NO_SESSION', 'E_UNIFIED_RELEASE', 'E_SCHEMA']) {
    const error = { code, status: 503, message: '后台返回原文' };
    assert.match(displayMessage(errorMessage(error), 'zh'), /[\u3400-\u9fff]/);
    assert.doesNotMatch(displayMessage(errorMessage(error), 'en'), /[\u3400-\u9fff]/);
  }
});

test('backend system descriptions and progress stages follow the selected language', async () => {
  const { systemText, stageLabel } = await bundle('../src/i18n.ts');
  assert.equal(systemText('已实际绑定适配器并写入配置至 3 处位置；真实接入回执已生成。', 'en'), 'Adapter bound and configuration written to 3 locations; integration receipts created.');
  assert.match(systemText('已登记本地位置；此工具尚无适配器，待适配。', 'en'), /adapter/);
  assert.equal(stageLabel('queued', 'zh'), '等待处理');
  assert.equal(stageLabel('queued', 'en'), 'Queued');
});

test('system proof descriptions localize without promoting observations into verification', async () => {
  const { systemText, stageLabel } = await bundle('../src/i18n.ts');
  const descriptions = [
    'Real host read and write proof are present within the freshness window.',
    'Only watcher or observer evidence exists; it cannot become host proof.',
    'The app is present, but no qualifying read/write host proof exists yet.',
  ];
  for (const text of descriptions) {
    assert.equal(systemText(text, 'en'), text);
    assert.match(systemText(text, 'zh'), /[\u3400-\u9fff]/);
  }
  for (const stage of ['key_ready', 'snapshot_frozen', 'encrypted', 'local_saved', 'complete', 'failed', 'awaiting_activation']) {
    assert.match(stageLabel(stage, 'zh'), /[\u3400-\u9fff]/);
    assert.doesNotMatch(stageLabel(stage, 'en'), /[\u3400-\u9fff]/);
  }
});

test('original user workflow and memory text is unchanged in both interface languages', async () => {
  const { default: Overview } = await bundle('../src/UnifiedOverview.tsx');
  const original = '用户原文 Original user content 日本語';
  const item = { id: 'original', text: original, source: 'user', tool: 'codex', scope: 'global' };
  const snapshot = { available: true, release_id: 'example', coverage: { published_sources: ['codex'], captured_sources: ['codex'], unmerged_sources: [] },
    workflow: { steps: [original], rules: [item], rule_count: 1 },
    memory: { items: [item], total_count: 1, conflict_count: 0, scope_counts: { global: 1, project: 0, unknown: 0 }, offset: 0, page_size: 20 } };
  for (const language of ['zh', 'en']) {
    const html = renderToStaticMarkup(React.createElement(Overview, { language, snapshot, loading: false }));
    assert.ok(html.includes(`<p>${original}</p>`));
    assert.ok(html.includes(`<div class="steps">${original}</div>`));
    assert.equal(html.split(`<p>${original}</p>`).length - 1, 2, 'workflow rule and memory preserve the same original text');
    assert.ok(!html.includes('Translation') && !html.includes('翻译'));
  }
});


test('demo native callback, prepared-context and verified readback descriptions are bilingual', async () => {
  const { systemText } = await bundle('../src/i18n.ts');
  for (const status of ['verified_callbacks', 'prepared_for_host', 'verified_readback']) {
    const en = systemText(status, 'en'), zh = systemText(status, 'zh');
    assert.notEqual(en, status);
    assert.doesNotMatch(en, /unavailable/);
    assert.doesNotMatch(zh, /暂无/);
    assert.match(zh, /[\u3400-\u9fff]/);
  }
  const actual = 'Native callbacks captured; task completion and context use require separate evidence.';
  assert.equal(systemText(actual, 'en'), actual);
  assert.match(systemText(actual, 'zh'), /分别核验/);
});
test('shared interface vocabulary includes discovery and recovery controls from both products', async () => {
  const { translate } = await bundle('../src/i18n.ts');
  for (const [zh, en] of [
    ['自动发现', 'Auto-discover'],
    ['添加工具', 'Add a tool'],
    ['导入快照文件', 'Import snapshot file'],
    ['使用本地记录', 'Use local records'],
    ['保险库状态读取失败，请刷新后重试。', 'Vault status could not be read. Refresh to retry.'],
    ['请离线保存恢复码，再重新输入以验证恢复访问。', 'Save the recovery code offline, then enter it again to verify recovery access.'],
    ['保险库已创建。请离线保存恢复码，再输入并验证。', 'Vault created. Save the recovery code offline, then enter it to verify.'],
  ]) {
    assert.equal(translate(zh, 'en'), en);
    assert.match(translate(en, 'zh'), /[\u3400-\u9fff]/);
  }
  assert.equal(translate('备份尚未确认完成，请刷新备份记录后核查。', 'en'), 'Backup completion is unconfirmed. Refresh backup records to check.');
});

test('language fallback is caller controlled while a saved choice takes precedence', async () => {
  const empty = await bundle('../src/i18n.ts', { localStorage: { getItem: () => null } });
  assert.equal(empty.readLanguage(), 'zh');
  assert.equal(empty.readLanguage('en'), 'en');
  const saved = await bundle('../src/i18n.ts', { localStorage: { getItem: () => 'zh' } });
  assert.equal(saved.readLanguage('en'), 'zh');
});

test('unknown unstructured errors do not expose arbitrary backend details', async () => {
  const { errorMessage, displayMessage } = await bundle('../src/i18n.ts');
  const message = errorMessage({ message: 'synthetic private machine detail' });
  assert.equal(displayMessage(message, 'en'), 'Operation failed. Please try again.');
  assert.equal(displayMessage(message, 'zh'), '操作失败，请重新尝试。');
});

test('a saved Chinese preference translates every workspace step and its advanced controls', async () => {
  const { default: App } = await bundle('../src/App.tsx', { localStorage: { getItem: () => 'zh' } });
  const html = renderToStaticMarkup(React.createElement(App));
  for (const text of ['自动发现', '添加工具', '工作流与记忆', '本地备份', '恢复备份', '恢复码', '导入快照', '项目与运行状态']) assert.ok(html.includes(text), text);
  assert.match(html, /Switch to English/);
  for (const text of ['Scan local tools', 'Recovery code', 'Import snapshot', 'Project &amp; runtime details']) assert.ok(!html.includes(text), text);
});

test('native Hook guidance separates configuration, host approval, and a real callback in both languages', async () => {
  for (const language of ['zh', 'en']) {
    const { default: App } = await bundle('../src/App.tsx', { localStorage: { getItem: () => language } });
    const html = renderToStaticMarkup(React.createElement(App));
    const expected = language === 'zh'
      ? ['原生 Hook 配置、信任与回调', '检查配置状态', '宿主信任或批准', '检查真实回调', '无法从配置文件推断此状态']
      : ['Native Hook setup, trust, and callbacks', 'Check configuration status', 'Host trust or approval', 'Check for a real callback', 'cannot infer this state from a configuration file'];
    for (const text of expected) assert.ok(html.includes(text), text);
    assert.ok(html.includes('flowmory hub install-ide-hooks'));
    assert.ok(html.includes(language === 'zh' ? '项目绑定状态不能代替原生 Hook 安装检查' : 'Project binding status does not establish native Hook installation'));
  }
});

test('current gateway registration guidance is readable in both languages', async () => {
  const { systemText } = await bundle('../src/i18n.ts');
  for (const text of [
    'Location registered; choose a supported tool and project to preview binding.',
    'Choose an explicit existing project directory; apps and executables are discovery clues only',
    'Cannot write configuration inside application bundle; choose a project directory',
  ]) {
    assert.equal(systemText(text, 'en'), text);
    assert.match(systemText(text, 'zh'), /项目/);
    assert.doesNotMatch(systemText(text, 'zh'), /暂无|尚无/);
  }
});

test('walkthrough chrome is bilingual and narration waits for a user gesture', async () => {
  const { default: Walkthrough } = await bundle('../src/Walkthrough.tsx');
  for (const language of ['en', 'zh']) {
    const html = renderToStaticMarkup(React.createElement(Walkthrough, { language, record: false, onClose() {} }));
    assert.ok(html.includes(language === 'en' ? 'Return to live workspace' : '返回实际工作区'));
    assert.ok(html.includes(language === 'en' ? 'Audio playback needs a click in the demo.' : '请在演示中点击以启用音频播放。'));
    assert.ok(!html.includes('void play();'), 'narration must not attempt autoplay before a gesture');
    assert.ok(html.includes('NARRATION_BASE64'));
  }
});
test('security and interrupted recovery errors give safe bilingual next actions', async () => {
  const i18n = await bundle('../src/i18n.ts');
  for (const code of ['E_KEY_STORAGE', 'E_RESTORE_INTERRUPTED', 'E_RESTORE_COMMIT_UNCERTAIN']) {
    const message = i18n.errorMessage({ code, message: 'synthetic secret must not appear' });
    assert.doesNotMatch(i18n.displayMessage(message, 'en'), /synthetic secret/);
    assert.doesNotMatch(i18n.displayMessage(message, 'zh'), /synthetic secret/);
    assert.doesNotMatch(i18n.displayMessage(message, 'en'), /Operation failed\. Please try again/);
    assert.match(i18n.displayMessage(message, 'zh'), /密钥|恢复/);
  }
});
