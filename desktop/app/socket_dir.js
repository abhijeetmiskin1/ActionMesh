'use strict';
/**
 * Validate or create the private directory a fallback unix socket lives in.
 *
 * A shared temp directory is a hazard: another local user could pre-create it, widen its
 * permissions, or plant a symlink so our socket (which authorises one model conversation)
 * lands somewhere they control. This refuses any directory that is a symlink, not a
 * directory, or owned by another user, and tightens group/other permissions to 0700.
 * A pre-existing directory that fails an ownership/type check is refused, not "fixed":
 * the safe reading of a directory somebody else may have touched is to not use it.
 */
const fs = require('node:fs');

function ensurePrivateSocketDir(dir, { getuid = process.getuid } = {}) {
  let stat;
  try {
    stat = fs.lstatSync(dir);
  } catch (error) {
    if (!error || error.code !== 'ENOENT') throw error;
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    stat = fs.lstatSync(dir);
  }
  if (stat.isSymbolicLink() || !stat.isDirectory()) {
    throw new Error(`refusing to use a non-directory socket path: ${dir}`);
  }
  if (typeof getuid === 'function' && stat.uid !== getuid()) {
    throw new Error(`refusing a socket directory owned by another user: ${dir}`);
  }
  if ((stat.mode & 0o077) !== 0) {
    fs.chmodSync(dir, 0o700);
  }
  return dir;
}

module.exports = { ensurePrivateSocketDir };
