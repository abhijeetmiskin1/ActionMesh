'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const integrity = require('./bundle_integrity');

const desktopRoot = path.resolve(__dirname, '..');
const repoRoot = path.resolve(desktopRoot, '..');
const runtimeRoot = path.join(desktopRoot, 'runtime');
const packageInfo = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'));
const outputRoot = path.join(desktopRoot, 'release', 'actionmesh-v6-8-r15');
const appPath = path.join(outputRoot, 'mac-arm64', `${packageInfo.productName}.app`);

function run(command, args, cwd) {
  const result = spawnSync(command, args, { cwd, stdio: 'inherit' });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${path.basename(command)} exited with ${result.status}`);
}

function capture(command, args) {
  const result = spawnSync(command, args, { encoding: 'utf8' });
  return { status: result.status, output: `${result.stdout || ''}${result.stderr || ''}`.trim() };
}

function main() {
  if (fs.existsSync(appPath)) throw new Error(`refusing to overwrite existing package: ${appPath}`);
  const python = path.join(repoRoot, '.venv', 'bin', 'python');
  run(fs.existsSync(python) ? python : 'python3', [
    path.join(repoRoot, 'scripts', 'bundle_runtime.py'), '--target', 'macos-arm64',
  ], repoRoot);
  const manifest = integrity.sourceManifest(repoRoot, packageInfo.version, 'arm64');
  integrity.verifyStaging(repoRoot, runtimeRoot, manifest);
  fs.writeFileSync(path.join(runtimeRoot, 'build-manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
  const electronBuilder = require.resolve('electron-builder/cli.js');
  run(process.execPath, [electronBuilder, '--mac', 'dir', '--arm64', '--config', 'acceptance-v68r15.config.cjs'], desktopRoot);
  run('/usr/bin/codesign', ['--force', '--deep', '--sign', '-', appPath], desktopRoot);
  const packaged = integrity.verifyPackage(repoRoot, appPath, runtimeRoot, manifest);
  const signature = capture('/usr/bin/codesign', ['-dv', '--verbose=2', appPath]);
  const strict = capture('/usr/bin/codesign', ['--verify', '--deep', '--strict', appPath]);
  const signatureText = signature.output;
  const adHoc = /Signature=adhoc|flags=.*adhoc/i.test(signatureText);
  const developerId = /Authority=Developer ID Application:/i.test(signatureText);
  const releaseManifest = {
    ...packaged,
    package_path: path.relative(desktopRoot, appPath),
    build_timestamp: new Date().toISOString(),
    signing: {
      classification: developerId ? 'developer-id' : adHoc ? 'adhoc' : 'unsigned-or-unknown',
      developer_id: developerId,
      notarized: false,
      strict_verification_passed: strict.status === 0,
      strict_verification_output: strict.output,
    },
  };
  fs.writeFileSync(path.join(outputRoot, 'BUILD-MANIFEST-arm64.json'), `${JSON.stringify(releaseManifest, null, 2)}\n`);
  if (strict.status !== 0) throw new Error(`bundle signature verification failed: ${strict.output}`);

  // Package the exact app the gate just verified, through the wrapper that
  // regenerates the signature from present files. electron-builder's own DMG
  // copy lost Contents/_CodeSignature/CodeResources in r14.
  const dmgName = `ActionMesh-${packageInfo.version}-arm64.dmg`;
  const dmgPath = path.join(outputRoot, dmgName);
  // A preserved image at this path is evidence of an earlier accepted build, not
  // output to replace silently. Move it aside before packaging the new one.
  if (fs.existsSync(dmgPath)) {
    const preserved = `${dmgPath}.preserved-${fs.statSync(dmgPath).mtime.toISOString().replace(/[:.]/g, '-')}`;
    fs.renameSync(dmgPath, preserved);
    process.stdout.write(`Preserved existing image at ${preserved}\n`);
  }
  run(process.execPath, [path.join(__dirname, 'package_dmg.js'), '--app', appPath, '--out', dmgPath], desktopRoot);
  const dmgSha256 = crypto.createHash('sha256').update(fs.readFileSync(dmgPath)).digest('hex');
  const dmgBytes = fs.statSync(dmgPath).size;
  const dmgManifest = { name: dmgName, path: path.relative(desktopRoot, dmgPath), bytes: dmgBytes, sha256: dmgSha256, format: 'UDZO', arch: 'arm64' };
  fs.writeFileSync(path.join(outputRoot, 'DMG-MANIFEST-arm64.json'), `${JSON.stringify(dmgManifest, null, 2)}\n`);
  process.stdout.write(`Verified image: ${dmgPath}\n`);
  process.stdout.write(`sha256 ${dmgSha256}  ${dmgBytes} bytes\n`);
  process.stdout.write(`Verified package: ${appPath}\n`);
}

try { main(); } catch (error) {
  process.stderr.write(`V6.8-r15 build gate failed: ${error.message}\n`);
  process.exitCode = 1;
}
