'use strict';

const { launchVerifiedInstance } = require('../app/acceptance_harness');

function option(name) {
  const index = process.argv.indexOf(name);
  if (index < 0 || !process.argv[index + 1]) throw new Error(`required option missing: ${name}`);
  return process.argv[index + 1];
}

async function run() {
  const owned = await launchVerifiedInstance({
    appBundlePath: option('--app'),
    profilePath: option('--profile'),
    appId: option('--app-id'),
  });
  process.stdout.write(`${JSON.stringify(owned.identity, null, 2)}\n`);
  let closing = false;
  const close = async () => {
    if (closing) return;
    closing = true;
    try { await owned.close(); process.exitCode = 0; }
    catch (error) { process.stderr.write(`${error.message}\n`); process.exitCode = 1; }
  };
  process.once('SIGINT', () => { void close(); });
  process.once('SIGTERM', () => { void close(); });
  owned.child.once('exit', () => { process.exitCode = 0; });
}

run().catch((error) => {
  process.stderr.write(`ActionMesh acceptance launch refused: ${error.message}\n`);
  process.exitCode = 1;
});
