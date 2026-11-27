#!/usr/bin/env python3
"""Build the macOS process-identity helper into actionmesh/agent/_native/.

The helper is how the agent asks the kernel "is this pid still the process I
started?" without `ctypes` (banned package-wide) or a second spawn path. See
``native/actionmesh_procident.c`` for why the evidence has to come from libproc.

Building is deliberately explicit and separate from running:

* The source is reviewed and committed; the binary is **not**. A compiled blob in
  a source tree is unreviewable and platform-specific, and a stale one would
  silently answer with an old struct layout.
* ``actionmesh/agent/_native/`` is git-ignored for the same reason; a release
  build stages the freshly built binary into ``resources/runtime`` instead.

Exit codes: 0 built, 1 no toolchain or compile failure, 2 wrong platform.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
SOURCE = REPO / "native" / "actionmesh_procident.c"
OUTPUT_DIR = REPO / "actionmesh" / "agent" / "_native"
OUTPUT = OUTPUT_DIR / "actionmesh-procident"


def main() -> int:
    if sys.platform != "darwin":
        print("the process-identity helper is macOS-only", file=sys.stderr)
        return 2
    if not SOURCE.is_file():
        print(f"missing source: {SOURCE}", file=sys.stderr)
        return 1
    compiler = shutil.which("clang") or shutil.which("cc")
    if compiler is None:
        print(
            "no C compiler found; install the Xcode Command Line Tools "
            "(xcode-select --install)",
            file=sys.stderr,
        )
        return 1
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    argv = [
        compiler,
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        # Ad-hoc signature: macOS refuses to execute an unsigned arm64 binary, and
        # this keeps the helper runnable from a developer checkout without any
        # entitlement that would broaden what it can do. It reads one record.
        "-o",
        str(OUTPUT),
        str(SOURCE),
    ]
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stderr.strip() or "compile failed", file=sys.stderr)
        return 1
    os.chmod(OUTPUT, 0o755)
    print(f"built {OUTPUT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
