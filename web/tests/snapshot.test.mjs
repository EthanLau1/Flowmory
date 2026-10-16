import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { webcrypto, createHash } from 'node:crypto';
import vm from 'node:vm';
import test from 'node:test';
import { build } from 'esbuild';
const require = createRequire(new URL('../package.json', import.meta.url));
const compiled = await build({ entryPoints: [fileURLToPath(new URL('../src/api/snapshot.ts', import.meta.url))], bundle: true, write: false, platform: 'node', format: 'cjs' });
const context = { module: { exports: {} }, require, Uint8Array, atob, crypto: webcrypto };
vm.runInNewContext(compiled.outputFiles[0].text, context);
const { validateSnapshot } = context.module.exports;
const payload = Buffer.from('LWM3 synthetic encrypted bytes');
const file = { format: 'flowmory-format3-v1', backup_id: 'bk_synthetic', encrypted_payload_b64: payload.toString('base64'), byte_size: payload.length, sha256: createHash('sha256').update(payload).digest('hex') };

test('an intact exported snapshot validates without exposing or requiring a recovery key', async () => {
  assert.equal(await validateSnapshot(file), file);
});
test('tampering, malformed encoding and mismatched sizes cannot be staged', async () => {
  await assert.rejects(validateSnapshot({ ...file, sha256: '0'.repeat(64) }), /integrity/);
  await assert.rejects(validateSnapshot({ ...file, encrypted_payload_b64: '%%%%' }), /encoding/);
  await assert.rejects(validateSnapshot({ ...file, byte_size: file.byte_size + 1 }), /size/);
});
test('path-like IDs, oversized files and illustrative demo snapshots are rejected', async () => {
  await assert.rejects(validateSnapshot({ ...file, backup_id: '../bk_escape' }), /metadata/);
  await assert.rejects(validateSnapshot({ ...file, byte_size: 24 * 1024 * 1024 }), /size/);
  await assert.rejects(validateSnapshot({ format: 'flowmory-browser-demo-v1' }), /different format/);
});


test('a snapshot explicitly marked for another product is rejected', async () => {
  await assert.rejects(validateSnapshot({ ...file, product: 'other-product' }), /product/);
});
test('own product snapshots and own legacy exports remain readable', async () => {
  assert.equal(await validateSnapshot({ ...file, product: 'flowmory' }).then(value => value.product), 'flowmory');
  assert.equal(await validateSnapshot(file), file);
});
