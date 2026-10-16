import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';
import { webcrypto } from 'node:crypto';
import { gzipSync, gunzipSync } from 'node:zlib';
import vm from 'node:vm';
import test from 'node:test';

const root = fileURLToPath(new URL('../../', import.meta.url));
const python = process.env.FLOWMORY_PYTHON || (existsSync(`${root}/.venv/bin/python`) ? `${root}/.venv/bin/python` : 'python3');
// Real production Python creates every encrypted fixture; all contents are synthetic.
const fixtures = JSON.parse(execFileSync(python, ['-c', `
import base64, hashlib, io, json, tarfile, tempfile
from pathlib import Path
from flowmory.backup import create_backup_bundle, encrypt_format3
import flowmory.backup as backup_module
from flowmory.key_store import encode_recovery_code
key = bytes(range(32))
out = {'code': encode_recovery_code(key), 'wrongCode': encode_recovery_code(bytes(reversed(range(32))))}
def package(data, product=None):
    own_product = backup_module.PRODUCT
    try:
        if product: backup_module.PRODUCT = product
        encrypted, _ = encrypt_format3(data, key, vault_id='synthetic-vault', snapshot_id='synthetic-backup')
    finally:
        backup_module.PRODUCT = own_product
    return {'format': 'flowmory-format3-v1', 'backup_id': 'synthetic-backup', 'sha256': hashlib.sha256(encrypted).hexdigest(), 'byte_size': len(encrypted), 'encrypted_payload_b64': base64.b64encode(encrypted).decode()}
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    (root / 'wiki').mkdir()
    (root / 'wiki' / 'hello.md').write_text('Synthetic memory only.\\n')
    (root / 'wiki' / ('中文记忆' * 12 + '.md')).write_text('仅供测试的合成记忆。\\n')
    bundle = create_backup_bundle(root)
    archive = bundle['tar_bytes']
    out['valid'] = package(archive)
    out['foreignHeader'] = package(archive, 'other-product')
    out['archive'] = base64.b64encode(archive).decode()
    out['names'] = sorted(bundle['manifest']['file_hashes'])
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
        original = [(member, tar.extractfile(member).read()) for member in tar.getmembers()]
    for kind in ['missing', 'extra', 'hash', 'traversal', 'symlink', 'hardlink', 'duplicate', 'paxTraversal', 'paxLink', 'collision', 'caseCollision', 'type']:
        bio = io.BytesIO()
        with tarfile.open(fileobj=bio, mode='w:gz') as tar:
            for index, (member, content) in enumerate(original):
                if kind == 'missing' and index == 1: continue
                if kind == 'hash' and index == 1: content = b'changed'; member = tarfile.TarInfo(member.name); member.size = len(content)
                tar.addfile(member, io.BytesIO(content))
            if kind not in ['missing', 'hash']:
                name = {'traversal':'../outside.md', 'duplicate':'wiki/hello.md', 'collision':'wiki/hello.md/child', 'caseCollision':'wiki/HELLO.md', 'paxTraversal':'wiki/safe.md'}.get(kind, 'wiki/extra.md')
                member = tarfile.TarInfo(name)
                if kind == 'symlink': member.type = tarfile.SYMTYPE; member.linkname = '../../outside'
                if kind == 'hardlink': member.type = tarfile.LNKTYPE; member.linkname = 'wiki/hello.md'
                if kind == 'type': member.type = tarfile.CHRTYPE
                if kind == 'paxTraversal': member.pax_headers = {'path':'../outside.md'}
                if kind == 'paxLink': member.pax_headers = {'linkpath':'../../outside'}
                tar.addfile(member, io.BytesIO(b''))
        out[kind] = package(bio.getvalue())
print(json.dumps(out))
`], { cwd: root, encoding: 'utf8' }));

const pagePath = new URL('../public/Flowmory-Recovery.html', import.meta.url);
const html = existsSync(pagePath) ? readFileSync(pagePath, 'utf8') : '';
const context = vm.createContext({ crypto: webcrypto, TextEncoder, TextDecoder, Uint8Array, DataView, Blob, DecompressionStream, atob, btoa });
for (const script of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) vm.runInContext(script[1], context);
const api = context.FlowmoryRecovery;
const input = value => new TextEncoder().encode(JSON.stringify(value));

test('offline recovery API exists in a self-contained page', () => {
  assert.equal(typeof api?.recover, 'function', 'standalone recovery implementation is missing');
});

test('Python Format 3 JSON and binary recover the exact archive, including long Unicode PAX paths', async () => {
  for (const bytes of [input(fixtures.valid), new Uint8Array(Buffer.from(fixtures.valid.encrypted_payload_b64, 'base64'))]) {
    const recovered = await api.recover(bytes, fixtures.code.toLowerCase());
    assert.deepEqual(Buffer.from(recovered.archive), Buffer.from(fixtures.archive, 'base64'));
    assert.equal(recovered.fileCount, 2);
    assert.equal(recovered.backupId, 'synthetic-backup');
  }
});

test('wrong recovery code and malformed code never return an archive', async () => {
  for (const code of [fixtures.wrongCode, '', fixtures.code.slice(0, -1) + 'X']) {
    await assert.rejects(api.recover(input(fixtures.valid), code), /CODE|DECRYPT/);
  }
});

test('another product is rejected in export metadata and authenticated package headers', async () => {
  await assert.rejects(api.recover(input({ ...fixtures.valid, product: 'other-product' }), fixtures.code), /PACKAGE/);
  await assert.rejects(api.recover(input(fixtures.foreignHeader), fixtures.code), /PACKAGE/);
});

test('package integrity, export metadata and authenticated header changes are rejected', async () => {
  for (const patch of [{ sha256: '0'.repeat(64) }, { byte_size: 1 }, { format: 'unknown' }, { backup_id: 'other' }]) {
    await assert.rejects(api.recover(input({ ...fixtures.valid, ...patch }), fixtures.code));
  }
  const original = Buffer.from(fixtures.valid.encrypted_payload_b64, 'base64');
  for (const index of [20, original.length - 1]) {
    const changed = Buffer.from(original); changed[index] ^= 1;
    await assert.rejects(api.recover(new Uint8Array(changed), fixtures.code));
  }
  await assert.rejects(api.recover(new Uint8Array(original.subarray(0, 40)), fixtures.code));
});

test('missing, unmanifested, altered, traversal, link, duplicate, collision and special files are rejected at archive validation', async t => {
  for (const [kind, error] of Object.entries({ missing: 'MANIFEST', extra: 'MANIFEST', hash: 'MANIFEST', traversal: 'PATH', symlink: 'ARCHIVE', hardlink: 'ARCHIVE', duplicate: 'PATH', paxTraversal: 'PATH', paxLink: 'ARCHIVE', collision: 'PATH', caseCollision: 'PATH', type: 'ARCHIVE' })) {
    await t.test(kind, () => assert.rejects(api.recover(input(fixtures[kind]), fixtures.code), new RegExp(error)));
  }
});

test('tar checksums, missing termination and nonzero trailing data are rejected', async () => {
  const tar = gunzipSync(Buffer.from(fixtures.archive, 'base64'));
  const changed = Buffer.from(tar); changed[0] ^= 1;
  await assert.rejects(api.validateTar(new Uint8Array(changed)));
  await assert.rejects(api.validateTar(new Uint8Array(tar.subarray(0, 512))));
  const trailing = Buffer.from(tar); trailing[trailing.length - 1] = 1;
  await assert.rejects(api.validateTar(new Uint8Array(trailing)));
});

test('decompression is bounded while streaming, and corrupt gzip is rejected', async () => {
  await assert.rejects(api.decompressBounded(new Uint8Array(gzipSync(Buffer.alloc(8192))), 1024), /LIMIT/);
  await assert.rejects(api.decompressBounded(new Uint8Array([1, 2, 3]), 1024));
  await assert.rejects(api.recover(new Uint8Array(24 * 1024 * 1024 + 1), fixtures.code), /LIMIT/);
});
