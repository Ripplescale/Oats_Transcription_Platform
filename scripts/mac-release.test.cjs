'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { createHash } = require('node:crypto');
const { checkVersion, verify, ARCHIVE } = require('./mac-release.cjs');

function scratch(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'oats-release-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('release tag, shared app versions and notes agree before packaging', t => {
  const root = scratch(t);
  const write = (name, value) => fs.writeFileSync(path.join(root, name), value);
  fs.mkdirSync(path.join(root, 'frontend/src-tauri'), { recursive: true });
  fs.mkdirSync(path.join(root, 'docs/releases'), { recursive: true });
  const app = '{"version":"1.2.3"}';
  write('frontend/package.json', app);
  write('frontend/src-tauri/tauri.conf.json', app);
  write('frontend/src-tauri/Cargo.toml', '[package]\nname = "xx"\nversion = "1.2.3"\n');
  const release = () => checkVersion(root, 'push', 'refs/tags/v1.2.3');
  assert.throws(release, /ENOENT/);
  assert.equal(checkVersion(root, 'pull_request', 'refs/pull/12/merge'), '1.2.3');
  write('docs/releases/1.2.3.md', 'Test release');
  assert.equal(release(), '1.2.3');
  for (const ref of ['refs/tags/v1.2.2', 'refs/tags/v1.2.3-beta', 'refs/heads/main']) {
    assert.throws(() => checkVersion(root, 'push', ref), /Tag must match/);
  }
  write('frontend/src-tauri/tauri.conf.json', '{"version":"1.2.2"}');
  assert.throws(release, /Tauri version/);
  write('frontend/src-tauri/tauri.conf.json', app);
  write('frontend/src-tauri/Cargo.toml', '[package]\nversion = "1.2.2"\n[dependencies.x]\nversion = "1.2.3"\n');
  assert.throws(release, /Cargo version/);
});

test('Windows accepts only the exact image produced by the Mac job', t => {
  const dir = scratch(t);
  const commit = 'a'.repeat(40);
  const write = (name, value) => fs.writeFileSync(path.join(dir, name), value);
  const image = 'Oats-arm64.dmg';
  const checksum = content => createHash('sha256').update(content).digest('hex');
  const archive = Buffer.from([31, 139, 8, 1]);
  const prepare = content => {
    write(image, content);
    write(ARCHIVE, archive);
    write('MAC-SHA256SUMS.txt', checksum(content) + '  ' + image + '\n' + checksum(archive) + '  ' + ARCHIVE + '\n');
  };
  assert.throws(() => verify(dir, commit), /Unexpected Mac assets/);
  write('MAC-SOURCE-COMMIT.txt', commit + '\n');
  prepare('sample image');
  const digest = verify(dir, commit);
  assert.equal(verify(dir, commit, digest), digest);
  write(ARCHIVE, Buffer.from([31, 139, 8, 2]));
  assert.throws(() => verify(dir, commit, digest), /checksum/);
  write(ARCHIVE, archive);
  assert.throws(() => verify(dir, 'b'.repeat(40), digest), /source commit/);
  write(image, 'changed');
  assert.throws(() => verify(dir, commit, digest), /checksum/);
  prepare('changed');
  assert.throws(() => verify(dir, commit, digest), /differs from the Mac job/);
  prepare('');
  assert.throws(() => verify(dir, commit, digest), /Empty disk image/);
  write('latest.json', '{}');
  assert.throws(() => verify(dir, commit, digest), /Unexpected Mac assets/);
});

test('both public downloads follow the latest release', () => {
  const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
  for (const file of ['README.md', 'docs/MACOS.md']) {
    assert.match(read(file), /releases\/latest\/download\/Oats-arm64\.dmg/);
    assert.doesNotMatch(read(file), /releases\/download\/v[\d.]+\/(Oats-arm64\.dmg|MAC-)/);
  }
  assert.match(read('README.md'), /releases\/latest\/download\/Oats-Setup\.exe/);
});
