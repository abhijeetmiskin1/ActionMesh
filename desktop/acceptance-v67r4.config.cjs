'use strict';

const fs = require('node:fs');
const path = require('node:path');
const base = require('./acceptance-v67r4.config.json');
const integrity = require('./scripts/bundle_integrity');
const repoRoot = path.resolve(__dirname, '..');
const stagingRoot = path.join(__dirname, 'runtime');

module.exports = {
  ...base,
  afterPack: async (context) => {
    const appName = `${context.packager.appInfo.productFilename}.app`;
    const appPath = path.basename(context.appOutDir).endsWith('.app')
      ? context.appOutDir
      : path.join(context.appOutDir, appName);
    if (!fs.existsSync(appPath)) throw new Error(`packaged app bundle not found at ${appPath}`);
    const manifest = JSON.parse(fs.readFileSync(path.join(stagingRoot, 'build-manifest.json'), 'utf8'));
    integrity.verifyPackage(repoRoot, appPath, stagingRoot, manifest);
  },
};
