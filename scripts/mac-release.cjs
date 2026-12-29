// Shared by the Mac builder and the Windows job that assembles the public release.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { versionName, REPOSITORY, MAX_INSTALLER, parsePublicKey, verifySignedBytes } = require('./windows-update-feed.cjs');
const ARCHIVE = 'Oats-arm64.app.tar.gz';
const FEED = 'mac-latest.json';
const sha = bytes => createHash('sha256').update(bytes).digest('hex');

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

function verify(dir, commit, expected, phase = 'unsigned') {
  assert.match(commit, /^[0-9a-f]{40}$/);
  const names = ['MAC-SHA256SUMS.txt', 'MAC-SOURCE-COMMIT.txt', 'Oats-arm64.dmg', ARCHIVE];
  if (phase === 'signed' || phase === 'final') names.push(ARCHIVE + '.sig');
  if (phase === 'final') names.push(FEED);
  assert.deepEqual(fs.readdirSync(dir).sort(), [...names].sort(), 'Unexpected Mac assets');
  const files = names.map(name => path.join(dir, name));
  for (const file of files) assert.ok(fs.lstatSync(file).isFile(), 'Expected regular release files');
  const [checksums, source, image, archive] = files;
  assert.equal(fs.readFileSync(source, 'utf8').trim(), commit, 'Wrong Mac source commit');
  assert.ok(fs.statSync(image).size > 0, 'Empty disk image');
  assert.ok(fs.statSync(archive).size <= MAX_INSTALLER, 'Mac update exceeds the client download limit');
  const tar = fs.readFileSync(archive);
  assert.ok(tar.subarray(0, 3).equals(Buffer.from([31, 139, 8])), 'Expected gzip app archive');
  const sums = sha(fs.readFileSync(image)) + '  Oats-arm64.dmg\n' + sha(tar) + '  ' + ARCHIVE + '\n';
  assert.equal(fs.readFileSync(checksums, 'utf8'), sums, 'Wrong Mac package checksum');
  const digest = sha(sums);
  if (expected !== undefined) assert.equal(digest, expected, 'Package differs from the Mac job');
  return digest;
}

function macFeed(dir, version, publicKey, notes, pub_date) {
  versionName(version);
  assert.ok(notes.trim() && notes.length <= 20000);
  assert.equal(new Date(pub_date).toISOString(), pub_date);
  const archive = path.join(dir, ARCHIVE);
  const signature = fs.readFileSync(archive + '.sig', 'utf8').trim();
  const comment = verifySignedBytes(fs.readFileSync(archive), signature, publicKey, version);
  assert.deepEqual(comment.split('\t').filter(field => field.startsWith('file:')), ['file:' + ARCHIVE]);
  const url = `https://github.com/${REPOSITORY}/releases/download/v${version}/${ARCHIVE}`;
  return { version, notes, pub_date, platforms: { 'darwin-aarch64': { url, signature } } };
}

module.exports = { checkVersion, verify, macFeed, ARCHIVE };
if (require.main === module) {
  const [, , command, dir] = process.argv;
  const env = process.env;
  const version = checkVersion(path.resolve(__dirname, '..'), env.GITHUB_EVENT_NAME, env.GITHUB_REF);
  if (command === 'version') {
    const key = env.OATS_UPDATER_PUBLIC_KEY.trim();
    parsePublicKey(key);
    fs.appendFileSync(env.GITHUB_ENV, 'OATS_UPDATER_PUBLIC_KEY=' + key + '\n');
    fs.appendFileSync(env.GITHUB_ENV, 'OATS_EXPECTED_MAC_VERSION=' + version + '\n');
  } else if (command === 'verify') {
    console.log(verify(dir, env.GITHUB_SHA));
  } else if (['receive', 'create', 'final'].includes(command)) {
    assert.match(env.OATS_MAC_DIGEST, /^[0-9a-f]{64}$/);
    verify(dir, env.GITHUB_SHA, env.OATS_MAC_DIGEST, command === 'create' ? 'signed' : command);
    if (command !== 'receive') {
      const key = fs.readFileSync(env.OATS_RELEASE_KEY_PATH, 'utf8');
      const notes = fs.readFileSync(env.OATS_RELEASE_NOTES, 'utf8');
      const file = path.join(dir, FEED);
      if (command === 'create') {
        const manifest = macFeed(dir, version, key, notes, new Date().toISOString());
        fs.writeFileSync(file, JSON.stringify(manifest, null, 2) + '\n', { flag: 'wx' });
      } else {
        const manifest = JSON.parse(fs.readFileSync(file, 'utf8'));
        assert.deepEqual(manifest, macFeed(dir, version, key, notes, manifest.pub_date));
      }
    }
    console.log('Verified Mac ' + version + ' ' + command);
  } else throw new Error('Unknown Mac release check');
}
