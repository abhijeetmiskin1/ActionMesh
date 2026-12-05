'use strict';
/**
 * Wrap a verified .app in a disk image that carries a VALID signature.
 *
 * Why this exists: the first shippable image of 6.8.0 r14 was produced by letting
 * electron-builder copy the app into the DMG. The copy lost
 * Contents/_CodeSignature/CodeResources, so `codesign --verify --deep --strict`
 * on the mounted app failed with "code has no resources but signature indicates
 * they must be present". Launching it was fine, but any Gatekeeper/notarization
 * step would refuse it.
 *
 * The rule this script enforces: the app that goes into the image is the exact
 * .app the build gate verified, re-signed from its own source tree so the
 * signature is regenerated from present files, and it must pass strict
 * verification BOTH in place and again after mounting the finished image.
 *
 * Usage: node scripts/package_dmg.js --app <ActionMesh.app> --out <file.dmg>
 * Exit: 0 the image is valid and carries a strict-verified app, 1 refused.
 */

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

function option(name) {
  const index = process.argv.indexOf(name);
  if (index < 0 || !process.argv[index + 1]) throw new Error(`required option missing: ${name}`);
  return process.argv[index + 1];
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { encoding: 'utf8', ...options });
  if (result.error) throw result.error;
  return result;
}

function mustRun(command, args, options = {}) {
  const result = run(command, args, options);
  if (result.status !== 0) {
    throw new Error(`${path.basename(command)} exited with ${result.status}: ${(result.stderr || result.stdout || '').trim()}`);
  }
  return result;
}

function main() {
  const appPath = fs.realpathSync(path.resolve(option('--app')));
  const outPath = path.resolve(option('--out'));
  if (!appPath.endsWith('.app') || !fs.statSync(appPath).isDirectory()) {
    throw new Error(`not an application bundle: ${appPath}`);
  }
  if (fs.existsSync(outPath)) throw new Error(`refusing to overwrite existing image: ${outPath}`);

  // 1. The build gate already verified this bundle; refuse to package one it did not.
  mustRun('/usr/bin/codesign', ['--verify', '--deep', '--strict', appPath]);

  // 2. Stage a copy by hand, preserving every entry, then sign the COPY.
  const stage = fs.mkdtempSync(path.join(os.tmpdir(), 'am-dmg-stage-'));
  try {
    const stagedApp = path.join(stage, path.basename(appPath));
    mustRun('/bin/cp', ['-R', '-p', appPath, stagedApp]);
    if (!fs.existsSync(path.join(stagedApp, 'Contents', '_CodeSignature', 'CodeResources'))) {
      throw new Error('the copied bundle lost its signature resources before signing');
    }
    // Ad-hoc signature over the real tree: this is what regenerates CodeResources
    // from files that are actually present, which the electron-builder copy did not.
    mustRun('/usr/bin/codesign', ['--force', '--deep', '--sign', '-', stagedApp]);
    mustRun('/usr/bin/codesign', ['--verify', '--deep', '--strict', stagedApp]);
    fs.symlinkSync('/Applications', path.join(stage, 'Applications'));

    // 3. Build the image from the staging directory.
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    mustRun('/usr/bin/hdiutil', [
      'create', '-volname', 'ActionMesh', '-srcfolder', stage,
      '-ov', '-format', 'UDZO', '-fs', 'HFS+', outPath,
    ]);

    // 4. The image itself must verify, and the app INSIDE it must still be strict.
    mustRun('/usr/bin/hdiutil', ['verify', outPath]);
    const mount = fs.mkdtempSync(path.join(os.tmpdir(), 'am-dmg-mount-'));
    try {
      mustRun('/usr/bin/hdiutil', ['attach', '-readonly', '-nobrowse', '-mountpoint', mount, outPath]);
      const mountedApp = path.join(mount, path.basename(appPath));
      if (!fs.existsSync(path.join(mountedApp, 'Contents', '_CodeSignature', 'CodeResources'))) {
        throw new Error('the mounted image lost the app signature resources');
      }
      mustRun('/usr/bin/codesign', ['--verify', '--deep', '--strict', mountedApp]);
    } finally {
      run('/usr/bin/hdiutil', ['detach', mount, '-force']);
    }
    process.stdout.write(`Valid image: ${outPath}\n`);
  } finally {
    try { fs.rmSync(stage, { recursive: true, force: true }); } catch { /* best effort */ }
  }
}

try { main(); } catch (error) {
  process.stderr.write(`dmg packaging refused: ${error.message}\n`);
  process.exitCode = 1;
}
