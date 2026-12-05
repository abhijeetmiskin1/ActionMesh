'use strict';
// The DMG wrapper must carry a strict-verified app and refuse to overwrite an
// existing image. Regression for the r14 defect: electron-builder's DMG copy
// dropped Contents/_CodeSignature/CodeResources, so the mounted app failed
// `codesign --verify --deep --strict` while still launching fine.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { spawnSync } = require('node:child_process');

const SCRIPT = path.join(__dirname, 'package_dmg.js');

const created = [];
test.after(() => {
  for (const dir of created) {
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* best effort */ }
  }
});
function mkTmp(prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  created.push(dir);
  return dir;
}

function codesign(args) {
  return spawnSync('/usr/bin/codesign', args, { encoding: 'utf8' });
}

/** A minimal .app that strict verification accepts: signed, with its resources. */
function signedTinyApp(root) {
  const app = path.join(root, 'Tiny.app');
  fs.mkdirSync(path.join(app, 'Contents', 'MacOS'), { recursive: true });
  fs.writeFileSync(path.join(app, 'Contents', 'Info.plist'), [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
    '<plist version="1.0"><dict>',
    '<key>CFBundleIdentifier</key><string>com.actionmesh.package-test</string>',
    '<key>CFBundleExecutable</key><string>tiny</string>',
    '<key>CFBundlePackageType</key><string>APPL</string>',
    '</dict></plist>',
  ].join('\n'));
  const binary = path.join(app, 'Contents', 'MacOS', 'tiny');
  fs.writeFileSync(binary, '#!/bin/sh\nexit 0\n', { mode: 0o755 });
  const signed = codesign(['--force', '--sign', '-', app]);
  assert.equal(signed.status, 0, signed.stderr);
  return app;
}

function runScript(args) {
  return spawnSync(process.execPath, [SCRIPT, ...args], { encoding: 'utf8' });
}

test('a verified app becomes an image whose mounted app is strict-verified', () => {
  const root = mkTmp('am-dmg-ok-');
  const app = signedTinyApp(root);
  const out = path.join(root, 'Tiny.dmg');

  const packaged = runScript(['--app', app, '--out', out]);
  assert.equal(packaged.status, 0, packaged.stderr);
  assert.ok(fs.existsSync(out), 'the image must exist');

  const mount = mkTmp('am-dmg-check-');
  const attach = spawnSync('/usr/bin/hdiutil', ['attach', '-readonly', '-nobrowse', '-mountpoint', mount, out], { encoding: 'utf8' });
  assert.equal(attach.status, 0, attach.stderr);
  try {
    const mounted = path.join(mount, 'Tiny.app');
    assert.ok(fs.existsSync(path.join(mounted, 'Contents', '_CodeSignature', 'CodeResources')),
      'the mounted app must keep its signature resources');
    const strict = codesign(['--verify', '--deep', '--strict', mounted]);
    assert.equal(strict.status, 0, strict.stderr);
  } finally {
    spawnSync('/usr/bin/hdiutil', ['detach', mount, '-force'], { encoding: 'utf8' });
  }
});

test('an existing image is never overwritten', () => {
  const root = mkTmp('am-dmg-exists-');
  const app = signedTinyApp(root);
  const out = path.join(root, 'Tiny.dmg');
  fs.writeFileSync(out, 'do not replace me');
  const result = runScript(['--app', app, '--out', out]);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /refusing to overwrite/);
  assert.equal(fs.readFileSync(out, 'utf8'), 'do not replace me');
});

test('an app that fails strict verification is refused', () => {
  const root = mkTmp('am-dmg-unsigned-');
  const app = path.join(root, 'Broken.app');
  fs.mkdirSync(path.join(app, 'Contents', 'MacOS'), { recursive: true });
  fs.writeFileSync(path.join(app, 'Contents', 'Info.plist'), '<plist/>');
  const result = runScript(['--app', app, '--out', path.join(root, 'Broken.dmg')]);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /codesign exited/);
});
