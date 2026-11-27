'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

function resolveProfile(argv, { platform = process.platform, home = os.homedir(), env = process.env } = {}) {
  const args = Array.isArray(argv) ? argv : [];
  const requestedValues = [];
  if (env.ACTIONMESH_PROFILE_DIR) requestedValues.push(env.ACTIONMESH_PROFILE_DIR);
  for (let i = 0; i < args.length; i += 1) {
    if (args[i] === '--actionmesh-profile' || args[i] === '--user-data-dir') {
      requestedValues.push(args[++i] || '');
    } else if (args[i].startsWith('--actionmesh-profile=')) {
      requestedValues.push(args[i].slice('--actionmesh-profile='.length));
    } else if (args[i].startsWith('--user-data-dir=')) {
      requestedValues.push(args[i].slice('--user-data-dir='.length));
    }
  }
  const canonicalRequests = requestedValues.map((value) => {
    if (!value || !path.isAbsolute(value)) throw new Error('profile path must be an absolute, non-empty path');
    const resolved = path.resolve(value);
    let ancestor = resolved;
    while (!fs.existsSync(ancestor) && path.dirname(ancestor) !== ancestor) ancestor = path.dirname(ancestor);
    if (!fs.statSync(ancestor).isDirectory()) throw new Error('profile path must be within a directory');
    const suffix = path.relative(ancestor, resolved);
    return path.resolve(fs.realpathSync(ancestor), suffix);
  });
  if (new Set(canonicalRequests).size > 1) throw new Error('conflicting ActionMesh profile arguments');
  const normal = platform === 'darwin'
    ? path.join(home, 'Library', 'Application Support', 'ActionMesh')
    : path.join(env.XDG_CONFIG_HOME || path.join(home, '.config'), 'ActionMesh');
  const target = path.resolve(canonicalRequests[0] || normal);
  fs.mkdirSync(target, { recursive: true, mode: 0o700 });
  const canonicalPath = fs.realpathSync(target);
  return Object.freeze({
    path: canonicalPath,
    id: crypto.createHash('sha256').update(canonicalPath).digest('hex').slice(0, 24),
  });
}

function hasExplicitProfile(argv, env = process.env) {
  if (typeof env.ACTIONMESH_PROFILE_DIR === 'string' && env.ACTIONMESH_PROFILE_DIR.length > 0) return true;
  return (Array.isArray(argv) ? argv : []).some((arg) => arg === '--actionmesh-profile'
    || arg === '--user-data-dir' || arg.startsWith('--actionmesh-profile=')
    || arg.startsWith('--user-data-dir='));
}

module.exports = { hasExplicitProfile, resolveProfile };
