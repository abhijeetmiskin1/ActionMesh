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
const path = require('node:path');

function ensurePrivateSocketDir(dir, { getuid = process.getuid } = {}) {
  let stat;
  try {
    stat = fs.lstatSync(dir);
  } catch (error) {
    if (!error || error.code !== 'ENOENT') throw error;
    // Ensure the PARENT exists (a trusted system temp root), then create the leaf
    // atomically and exclusively. The leaf is not `recursive` on purpose: that is what
    // makes EEXIST meaningful (another process won the race) rather than silently
    // adopting whatever is already there.
    fs.mkdirSync(path.dirname(dir), { recursive: true, mode: 0o700 });
    // Create atomically with 0700. `mkdir` is exclusive: if another process races us
    // and creates the dir first, it throws EEXIST and we fall through to validating
    // *their* directory below rather than silently adopting a symlink or a widened dir.
    try {
      fs.mkdirSync(dir, { mode: 0o700 });
    } catch (mkdirError) {
      if (!mkdirError || mkdirError.code !== 'EEXIST') throw mkdirError;
    }
    stat = fs.lstatSync(dir);
  }
  // Re-read immediately before use, and validate on the same lstat we bind against.
  // A directory swapped for a symlink between create and this stat is caught here; the
  // residual window is the stat→listen gap, which the socket-library bind would then
  // fail on (EADDRINUSE/ENOTDIR) rather than place a socket where an attacker chose.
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
