"""Build a source-bound release manifest and SBOM for the ActionMesh desktop DMG.

Run from the repo root AFTER source freeze, when all reviewed changes are committed and
the working tree is clean:

    .venv/bin/python scripts/release/manifest.py --dmg desktop/release/ActionMesh-<v>-arm64.dmg

It refuses to write a manifest if the tree is dirty or if the DMG is older than HEAD --
a manifest that names a commit the artifact was not built from is worse than none. The
output binds the exact commit + tree, the artifact's byte size and full SHA-256, the
versions and schema numbers, and a real dependency inventory (pip freeze + the npm
lockfile). Signing status is read from codesign where available and reported as found,
never assumed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def sh(args: list[str], *, cwd: Path = REPO) -> str:
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, timeout=120).stdout.strip()


def git(*args: str) -> str:
    return sh(["git", *args])


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def signing_status(app_bundle: Path) -> dict[str, str]:
    """The actual codesign state of the packaged app, as the tool reports it."""
    if not app_bundle.exists():
        return {"status": "app bundle not found"}
    out = sh(["codesign", "-dv", "--verbose=2", str(app_bundle)], cwd=app_bundle.parent)
    # codesign writes to stderr; re-run capturing it.
    proc = subprocess.run(
        ["codesign", "-dv", "--verbose=2", str(app_bundle)],
        capture_output=True, text=True, timeout=60,
    )
    text = (proc.stderr or proc.stdout or out)
    return {"status": "signed" if "Authority=" in text else "unsigned/ad-hoc", "detail": text.strip()[-400:]}


def pip_inventory() -> list[str]:
    return [line for line in sh([sys.executable, "-m", "pip", "freeze"]).splitlines() if line]


def npm_inventory(lock: Path) -> dict[str, str]:
    try:
        data = json.loads(lock.read_text(encoding="utf-8"))
    except Exception:
        return {}
    packages = data.get("packages") or {}
    out: dict[str, str] = {}
    for name, meta in packages.items():
        if not name or not isinstance(meta, dict):
            continue
        version = str(meta.get("version") or "")
        if version:
            key = name.removeprefix("node_modules/")
            out[key or name] = version
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dmg", required=True, help="path to the built DMG")
    args = parser.parse_args()
    dmg = Path(args.dmg).resolve()

    if not dmg.exists():
        print(f"FAIL no such artifact: {dmg}")
        return 2
    dirty = git("status", "--porcelain").strip()
    if dirty:
        print("FAIL working tree is not clean; a manifest must name a frozen commit. Uncommitted:\n"
              + dirty[:800])
        return 1
    head = git("rev-parse", "HEAD")
    tree = git("rev-parse", "HEAD^{tree}")
    head_epoch = int(git("show", "-s", "--format=%ct", "HEAD") or "0")
    dmg_epoch = int(os.path.getmtime(dmg))
    if dmg_epoch < head_epoch:
        print(f"FAIL artifact ({dmg_epoch}) predates HEAD ({head_epoch}); rebuild from the frozen commit")
        return 1

    app_bundle = dmg.parent / "mac-arm64" / "ActionMesh.app"
    manifest = {
        "product": "ActionMesh",
        "app_version": json.loads((REPO / "desktop" / "package.json").read_text())["version"],
        "backend_version": _backend_version(),
        "api_contract": 1,
        "schema": {"core": 5, "mission": 4, "project_goal": 13, "skill": 1},
        "git_head": head,
        "git_tree": tree,
        "working_tree": "clean",
        "arch": "arm64",
        "electron": _electron_version(),
        "python": sh([sys.executable, "--version"]),
        "build_time_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "artifact": dmg.name,
        "bytes": dmg.stat().st_size,
        "sha256": sha256_of(dmg),
        "signing": signing_status(app_bundle),
        "notarization": "none",
        "verification_scope": "static inspection + unit/integration/live source acceptance; "
                              "packaged runtime acceptance NOT run (launch not authorized)",
        "sbom": {
            "python": pip_inventory(),
            "node": npm_inventory(REPO / "desktop" / "package-lock.json"),
        },
        "known_limitations": [
            "unsigned (no Developer ID on the build machine)",
            "packaged runtime acceptance pending owner authorization",
            "physical MeshLink / microphone / Accessibility / live Vantage / AI Studio external",
        ],
    }
    out = dmg.with_suffix(".manifest.json")
    out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"OK wrote {out}")
    print(f"   head={head[:12]} sha256={manifest['sha256']} bytes={manifest['bytes']}")
    return 0


def _backend_version() -> str:
    try:
        import actionmesh
        return str(getattr(actionmesh, "__version__", "unknown"))
    except Exception:
        return "unknown"


def _electron_version() -> str:
    pkg = REPO / "desktop" / "node_modules" / "electron" / "package.json"
    try:
        return str(json.loads(pkg.read_text())["version"])
    except Exception:
        return "unknown"


if __name__ == "__main__":
    sys.exit(main())
