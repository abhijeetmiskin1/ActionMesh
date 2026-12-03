'use strict';
/**
 * The one sanctioned way to build the release DMG.
 *
 * A direct `electron-builder` call packaged a STALE `runtime/` this project once shipped,
 * because the runtime copy in `desktop/runtime` is only refreshed from source by
 * `bundle_runtime.py`. This script enforces the whole order and FAILS if anything is
 * stale, so the artifact can never again disagree with the source it claims:
 *
 *   1. clean, frozen source at HEAD
 *   2. sync runtime/ from source (bundle_runtime.py)
 *   3. verify staged == source  -> fails "stale staged runtime source"
 *   4. write build-manifest.json (source fingerprint embedded)
 *   5. electron-builder (reusing the package.json build config)
 *   6. verify packaged == source AND every staged .py parses
 *   7. write the source-bound release manifest (commit+tree+sbom+checksum)
 *
 * Run: node scripts/release/build_release.js [--allow-dirty]
 * It refuses a dirty tree unless --allow-dirty is passed (a release must name a commit).
 */
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const desktopRoot = path.resolve(__dirname, '..', '..');
const repoRoot = path.resolve(desktopRoot, '..');
const runtimeRoot = path.join(desktopRoot, 'runtime');
const pkg = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'));
const integrity = require(path.join(desktopRoot, 'scripts', 'bundle_integrity.js'));

function run(command, args, cwd) {
  const result = spawnSync(command, args, { cwd, stdio: 'inherit' });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${path.basename(command)} exited with ${result.status}`);
}

function capture(command, args, cwd) {
  const result = spawnSync(command, args, { cwd, encoding: 'utf8' });
  return `${result.stdout || ''}${result.stderr || ''}`.trim();
}

function sha256File(file) {
  const digest = crypto.createHash('sha256');
  digest.update(fs.readFileSync(file));
  return digest.digest('hex');
}

/**
 * Copy the existing same-version DMG into `release/archive/` under a hash-keyed name
 * before it is overwritten. Returns the archive path, or null if there was nothing to
 * preserve (or the copy already exists). Keyed by the artifact's own content hash so two
 * distinct builds never collide, and the pristine prior build survives a rebuild.
 */
function archivePriorArtifact(releaseDir, productName, version) {
  const priorDmg = path.join(releaseDir, `${productName}-${version}-arm64.dmg`);
  if (!fs.existsSync(priorDmg)) return null;
  const priorSha = sha256File(priorDmg);
  const archiveDir = path.join(releaseDir, 'archive');
  fs.mkdirSync(archiveDir, { recursive: true });
  // The full content hash names the archive, so two distinct builds can never collide
  // under one filename. Keyed by content, so re-running against an unchanged prior DMG
  // is idempotent (the archive already exists and is skipped).
  const keep = path.join(archiveDir, `${productName}-${version}-${priorSha}.dmg`);
  if (fs.existsSync(keep)) return null;
  fs.copyFileSync(priorDmg, keep);
  return keep;
}

/**
 * Locate a COMPLETE Electron distribution already on disk for the locked version and
 * arch, or return null. Completeness is checked, not assumed: the dist must contain
 * `Electron.app/Contents/MacOS/Electron`, a `version` file equal to the locked electron
 * version, and the binary must report the target architecture. A missing or mismatched
 * distribution returns null (the caller then falls back to a fetch), never a partial one.
 */
function resolveLocalElectronDist(repoRoot, desktopRoot, arch) {
  const locked = JSON.parse(
    fs.readFileSync(path.join(desktopRoot, 'node_modules', 'electron', 'package.json'), 'utf8'),
  ).version;
  const roots = [
    path.join(desktopRoot, 'node_modules', 'electron', 'dist'),
    path.join(desktopRoot, 'release', 'mac-arm64'),
    path.join(repoRoot, 'node_modules', 'electron', 'dist'),
  ];
  for (const root of roots) {
    const exec = path.join(root, 'Electron.app', 'Contents', 'MacOS', 'Electron');
    const versionFile = path.join(root, 'version');
    if (!fs.existsSync(exec) || !fs.existsSync(versionFile)) continue;
    const present = fs.readFileSync(versionFile, 'utf8').trim();
    if (present !== locked) {
      process.stderr.write(`refusing electron dist at ${root}: version ${present} != locked ${locked}\n`);
      continue;
    }
    // `file` reports the Mach-O arch; require the requested one (arm64 vs x86_64).
    const described = capture('file', ['-b', exec], repoRoot);
    const want = arch === 'arm64' ? 'arm64' : 'x86_64';
    if (!described.includes(want)) {
      process.stderr.write(`refusing electron dist at ${root}: arch not ${want} (${described})\n`);
      continue;
    }
    return root;
  }
  return null;
}

function main() {
  const allowDirty = process.argv.includes('--allow-dirty');

  // 1. Frozen source: a release must name a commit, not a working tree.
  const dirty = capture('git', ['status', '--porcelain'], repoRoot);
  if (dirty && !allowDirty) {
    throw new Error(`refusing to build from a dirty tree:\n${dirty}`);
  }
  const head = capture('git', ['rev-parse', 'HEAD'], repoRoot);

  // 2. Sync the runtime from source.
  const python = path.join(repoRoot, '.venv', 'bin', 'python');
  run(fs.existsSync(python) ? python : 'python3',
    [path.join(repoRoot, 'scripts', 'bundle_runtime.py'), '--target', 'macos-arm64'], repoRoot);

  // 3. Verify staging == source. verifyStaging throws on any stale file.
  const manifest = integrity.sourceManifest(repoRoot, pkg.version, 'arm64');
  integrity.verifyStaging(repoRoot, runtimeRoot, manifest);

  // 4. Embed the source fingerprint in the staged tree.
  fs.writeFileSync(path.join(runtimeRoot, 'build-manifest.json'),
    `${JSON.stringify(manifest, null, 2)}\n`);

  // 4b. Preserve the PREVIOUS same-version artifact before electron-builder overwrites
  //     it. electron-builder writes to a version-pinned filename, so rebuilding 6.8.0
  //     replaces the earlier 6.8.0 DMG in place; without this, the build you would
  //     actually roll back to silently disappears when a new candidate ships.
  const releaseDir = path.join(desktopRoot, 'release');
  const dmgName = `${pkg.productName}-${pkg.version}-arm64.dmg`;
  const archived = archivePriorArtifact(releaseDir, pkg.productName, pkg.version);
  if (archived) process.stdout.write(`archived previous artifact as ${path.basename(archived)}\n`);

  // 5. Package.
  //    Prefer an ALREADY-PRESENT, verified Electron distribution over a network fetch.
  //    A transient drop while electron-builder re-downloads the dist aborts packaging
  //    with "read ECONNRESET" -- the failure this project hit repeatedly. If the exact
  //    locked version + arch is present locally AND is complete, use it and the build
  //    needs no network for the dist at all. Otherwise fall back to the cache, where
  //    electron-builder still fetches (and may still fail) as before.
  //
  //    This never packages an arbitrary binary: the version and arch are read from the
  //    distribution's own `version` file and its MacOS binary, and must equal the locked
  //    electron version and target arch or the distribution is refused.
  const electronCache = path.join(process.env.HOME || '', 'Library', 'Caches', 'electron');
  const buildEnv = { ...process.env, ELECTRON_CACHE: electronCache };
  const electronDist = resolveLocalElectronDist(repoRoot, desktopRoot, 'arm64');
  const distArgs = electronDist
    ? ['-c.electronDist=' + electronDist]
    : [];
  if (electronDist) {
    process.stdout.write(`using verified local electron distribution: ${electronDist}\n`);
  } else {
    process.stdout.write('no verified local electron distribution; electron-builder will fetch it\n');
  }
  const electronBuilder = require.resolve('electron-builder/cli.js');
  const pack = spawnSync(process.execPath,
    [electronBuilder, '--mac', 'dmg', '--arm64', '--publish', 'never', ...distArgs],
    { cwd: desktopRoot, stdio: 'inherit', env: buildEnv });
  if (pack.error) throw pack.error;
  if (pack.status !== 0) throw new Error(`electron-builder exited with ${pack.status}`);

  // 6. Verify packaged == source, and that every staged .py parses with the runtime.
  const appPath = path.join(desktopRoot, 'release', 'mac-arm64', `${pkg.productName}.app`);
  const verified = integrity.verifyPackage(repoRoot, appPath, runtimeRoot, manifest);
  integrity.verifyPythonParses(path.join(runtimeRoot, 'python', 'bin', 'python3'), runtimeRoot);

  // 7. Source-bound release manifest (commit + tree + checksum + signing as reported).
  const dmg = path.join(desktopRoot, 'release', dmgName);
  if (!fs.existsSync(dmg)) throw new Error(`expected DMG not produced: ${dmg}`);
  const signature = capture('codesign', ['-dv', '--verbose=2', appPath], desktopRoot);
  const releaseManifest = {
    ...verified,
    git_head: head,
    git_tree: capture('git', ['rev-parse', 'HEAD^{tree}'], repoRoot),
    built_at: new Date().toISOString(),
    artifact: path.basename(dmg),
    bytes: fs.statSync(dmg).size,
    sha256: sha256File(dmg),
    signing: {
      classification: /Developer ID Application:/.test(signature)
        ? 'developer-id' : /adhoc/.test(signature) ? 'ad-hoc' : 'unsigned',
      detail: signature.slice(-300),
    },
  };

  // 7a. Write the manifest under two names: the canonical fixed path (always the newest
  //     artifact) and an immutable per-build path keyed by the DMG hash. A stale
  //     same-version manifest that no longer matches this artifact is removed rather
  //     than left on disk describing a build it no longer corresponds to.
  const manifestJson = `${JSON.stringify(releaseManifest, null, 2)}\n`;
  fs.writeFileSync(path.join(releaseDir, 'BUILD-MANIFEST-arm64.json'), manifestJson);
  const perBuild = path.join(releaseDir,
    `${pkg.productName}-${pkg.version}-${releaseManifest.sha256}.manifest.json`);
  fs.writeFileSync(perBuild, manifestJson);
  const staleVersioned = path.join(releaseDir,
    `${pkg.productName}-${pkg.version}-arm64.manifest.json`);
  if (fs.existsSync(staleVersioned)) {
    let staleSha = '';
    try { staleSha = JSON.parse(fs.readFileSync(staleVersioned, 'utf8')).sha256 || ''; }
    catch { /* an unreadable stale manifest is removed too */ }
    if (staleSha !== releaseManifest.sha256) {
      process.stderr.write(`removing stale same-version manifest ${path.basename(staleVersioned)}\n`);
      fs.unlinkSync(staleVersioned);
    }
  }
  process.stdout.write(`OK ${path.basename(dmg)} sha256=${releaseManifest.sha256} head=${head.slice(0, 12)}\n`);
  process.stdout.write(`   manifest: ${path.basename(perBuild)}\n`);
}

if (require.main === module) {
  try {
    main();
  } catch (error) {
    process.stderr.write(`release build gate failed: ${error.message}\n`);
    process.exitCode = 1;
  }
}

module.exports = { resolveLocalElectronDist, archivePriorArtifact, sha256File };