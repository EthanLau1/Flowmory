import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';

const require = createRequire(new URL('../package.json', import.meta.url));
const bundled = await build({
  entryPoints: [fileURLToPath(new URL('../src/api/backup.ts', import.meta.url))],
  bundle: true, write: false, platform: 'node', format: 'cjs',
  define: { 'import.meta.env': '{}' },
});
const context = { module: { exports: {} }, require, setTimeout, clearTimeout };
vm.runInNewContext(bundled.outputFiles[0].text, context);
const { createEncryptedBackup } = context.module.exports;

const receipt = (status = 'complete') => ({
  job_id: 'job-test', status, stage: 'complete', backup_id: 'bk-test',
  snapshot_hash: 'a'.repeat(64), byte_size: 128,
  manifest: { total_files: 3 },
});

test('synchronous complete returns the saved flat receipt without polling', async () => {
  const saved = receipt(), calls = [], stages = [];
  const result = await createEncryptedBackup('test-token', 'vlt-test', 'test-handle',
    stage => stages.push(stage), async (path, options) => {
      calls.push({ path, options });
      return saved;
    }, async () => { assert.fail('a complete receipt must not pause'); });
  assert.equal(result, saved);
  assert.deepEqual(stages, ['complete']);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/backup/create');
  assert.equal(calls[0].options.method, 'POST');
  assert.equal(calls[0].options.headers.Authorization, 'Bearer test-token');
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    mode: 'local', vault_id: 'vlt-test', key_handle: 'test-handle',
  });
});

test('polling accepts succeeded with a flat saved receipt', async () => {
  const saved = receipt('succeeded'), calls = [], stages = [];
  let pauses = 0;
  const result = await createEncryptedBackup('test-token', 'vlt-test', 'test-handle',
    stage => stages.push(stage), async (path, options) => {
      calls.push(path);
      assert.equal(options.headers.Authorization, 'Bearer test-token');
      if (path === '/api/backup/create') return { job_id: 'job-test', status: 'in_progress', stage: 'queued' };
      assert.equal(path, '/api/backup/jobs/job-test');
      return saved;
    }, async () => { pauses++; });
  assert.equal(result, saved);
  assert.deepEqual(calls, ['/api/backup/create', '/api/backup/jobs/job-test']);
  assert.deepEqual(stages, ['queued', 'complete']);
  assert.equal(pauses, 1);
});

test('failed creation or polling rejects with the gateway failure', async t => {
  for (const poll of [false, true]) await t.test(poll ? 'polling failure' : 'immediate failure', async () => {
    let calls = 0;
    await assert.rejects(createEncryptedBackup('test-token', 'vlt-test', 'test-handle',
      () => {}, async () => {
        calls++;
        if (poll && calls === 1) return { job_id: 'job-test', status: 'in_progress' };
        return { status: 'failed', error: 'disk full' };
      }, async () => {}), /disk full/);
    assert.equal(calls, poll ? 2 : 1);
  });
});

test('thirty pending polls reject instead of reporting backup success', async () => {
  let creates = 0, polls = 0, pauses = 0;
  await assert.rejects(createEncryptedBackup('test-token', 'vlt-test', 'test-handle',
    () => {}, async path => {
      if (path === '/api/backup/create') creates++;
      else { assert.equal(path, '/api/backup/jobs/job-test'); polls++; }
      return { job_id: 'job-test', status: 'in_progress', stage: 'queued' };
    }, async () => { pauses++; }), /备份尚未确认完成/);
  assert.equal(creates, 1);
  assert.equal(polls, 30);
  assert.equal(pauses, 30);
});

test('missing vault identity or key handle rejects before sending', async t => {
  for (const [vault, handle] of [['', 'test-handle'], ['vlt-test', ''], ['', '']]) {
    await t.test(`vault=${Boolean(vault)} handle=${Boolean(handle)}`, async () => {
      await assert.rejects(createEncryptedBackup('test-token', vault, handle, () => {},
        async () => { assert.fail('missing encryption credentials must not send'); },
        async () => { assert.fail('missing encryption credentials must not pause'); }), /请先解锁/);
    });
  }
});

test('complete and succeeded require backup identity, hash and positive size', async t => {
  for (const status of ['complete', 'succeeded']) {
    for (const field of ['backup_id', 'snapshot_hash', 'byte_size']) {
      await t.test(`${status} missing ${field}`, async () => {
        const incomplete = receipt(status);
        delete incomplete[field];
        await assert.rejects(createEncryptedBackup('test-token', 'vlt-test', 'test-handle',
          () => {}, async () => incomplete, async () => {}), /备份回执不完整/);
      });
    }
    await t.test(`${status} zero byte size`, async () => {
      await assert.rejects(createEncryptedBackup('test-token', 'vlt-test', 'test-handle',
        () => {}, async () => ({ ...receipt(status), byte_size: 0 }), async () => {}), /备份回执不完整/);
    });
  }
});
