// Shared by the Mac builder and the Windows job that assembles the public release.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { versionName } = require('./windows-update-feed.cjs');

function checkVersion(root, event, ref) {
  const read = file => fs.readFileSync(path.join(root, 'frontend', file), 'utf8');
  const { version } = JSON.parse(read('package.json'));
  versionName(version);
  assert.equal(JSON.parse(read('src-tauri/tauri.conf.json')).version, version, 'Tauri version mismatch');
  const pkg = read('src-tauri/Cargo.toml').split(/^\[package\]\s*$/m)[1]?.split(/^\[/m)[0];
  assert.equal(pkg?.match(/^version\s*=\s*"([^"]+)"/m)?.[1], version, 'Cargo version mismatch');
  if (event === 'push') {
    assert.equal(ref, 'refs/tags/v' + version, 'Tag must match the app version');
    assert.ok(fs.readFileSync(path.join(root, 'docs/releases', version + '.md'), 'utf8').trim(), 'Missing release notes');
  } else {
    assert.ok(['pull_request', 'workflow_dispatch'].includes(event), 'Unexpected release event');
  }
  return version;
}

function verify(dir, commit, expected) {
  assert.match(commit, /^[0-9a-f]{40}$/);
  const names = ['MAC-SHA256SUMS.txt', 'MAC-SOURCE-COMMIT.txt', 'Oats-arm64.dmg'];
  assert.deepEqual(fs.readdirSync(dir).sort(), names, 'Unexpected Mac assets');
  const files = names.map(name => path.join(dir, name));
  for (const file of files) assert.ok(fs.lstatSync(file).isFile(), 'Expected regular release files');
  const [checksums, source, image] = files;
  assert.equal(fs.readFileSync(source, 'utf8').trim(), commit, 'Wrong Mac source commit');
  assert.ok(fs.statSync(image).size > 0, 'Empty disk image');
  const digest = createHash('sha256').update(fs.readFileSync(image)).digest('hex');
  assert.equal(fs.readFileSync(checksums, 'utf8').trim(), digest + '  Oats-arm64.dmg', 'Wrong disk image checksum');
  if (expected !== undefined) assert.equal(digest, expected, 'Disk image differs from the Mac job');
  return digest;
}

module.exports = { checkVersion, verify };
if (require.main === module) {
  const [, , command, dir] = process.argv;
  const env = process.env;
  const version = checkVersion(path.resolve(__dirname, '..'), env.GITHUB_EVENT_NAME, env.GITHUB_REF);
  if (command === 'version') {
    fs.appendFileSync(env.GITHUB_ENV, 'OATS_EXPECTED_MAC_VERSION=' + version + '\n');
  } else if (command === 'verify') {
    console.log(verify(dir, env.GITHUB_SHA));
  } else if (command === 'receive') {
    assert.match(env.OATS_MAC_DIGEST, /^[0-9a-f]{64}$/);
    console.log(verify(dir, env.GITHUB_SHA, env.OATS_MAC_DIGEST));
  } else throw new Error('Unknown Mac release check');
}
