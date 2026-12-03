# Cleanup inventory — scratch residue under the OS temp dir

Produced by `scripts/cleanup/dry_run_cleanup.py` (dry run). **Nothing has been deleted.**
Destructive cleanup requires the owner's explicit authorization; this file is the
inventory the owner reviews before deciding.

## Tool

`scripts/cleanup/dry_run_cleanup.py` — dry-run-first, safety-tested
(`tests/unit/test_cleanup_tool.py`, 6 tests). It:

- only matches the known producer prefixes listed in the table below, inside the OS
  temp dir — never a shell glob, never `rm -rf` on a parent;
- refuses symlinks and any path whose realpath escapes the temp dir;
- skips items modified within `--min-age-minutes` (default 10) so in-flight work is safe;
- refuses `--execute` unless `--older-than-hours` is also given;
- is a dry run unless `--execute` is passed.

```bash
# inventory only (safe, default)
.venv/bin/python scripts/cleanup/dry_run_cleanup.py
# reclaim residue older than 24h — ONLY after the owner authorizes it
.venv/bin/python scripts/cleanup/dry_run_cleanup.py --execute --older-than-hours 24
```

## What is there now (dry run, 2026-12-03)

Temp dir: `/var/folders/d5/ntnmmx2d13qfwk5xk4f7bnd40000gn/T`
Matched **451** item(s); **447 deletable**; **≈ 8 GB reclaimable**.

| Prefix | Items | Size | Producer |
|---|---:|---:|---|
| `am-pkg-accept` | 23 | ~8 GB | packaging acceptance (build / unpack trees) |
| `am-rs-live` | 66 | 25 MB | release-candidate live acceptance |
| `am-vantage` | 8 | 4 MB | Vantage interop acceptance |
| `am-dependency` | 19 | 3 MB | dependency-recovery acceptance |
| `cj-` | 5 | 311 KB | Campaign J benchmark logs |
| `am-guard` | 81 | 70 KB | bundle-integrity guard test |
| `am-stage` | 81 | 43 KB | release staging |
| `am-starter` | 4 | 7 KB | starter-policy desktop test |
| `am-edist` | 42 | 1 KB | electron-dist freshness test |
| `am-3p-` | 1 | 203 B | three-product acceptance scratch |
| `am-sockdir` | 50 | 10 B | socket-dir desktop test |
| `am-mprecon` | 18 | 0 | managed-process reconciliation acceptance |
| `am-legacy` | 3 | 0 | legacy-ledger acceptance |
| `am-deid` | 14 | 0 | de-identification acceptance |
| `am-pkg-mnt` | 24 | 0 | packaging acceptance mount scratch |
| `am-ui` | 2 | 0 | UI mission acceptance |
| `jarvis-dev` | 9 | 0 | Vantage isolated dev home |
| `am-dbg-` | 1 | 0 | diagnostic scratch |

## Classification

- **SAFE TO RECLAIM** — everything above. These are disposable scratch trees created by
  acceptance/test runs. The `am-pkg-accept` trees (the 8 GB) are unpacked build trees
  from packaging acceptance; no assembled release artifact lives here (those are under
  `desktop/dist/` and the recorded candidate paths, not the temp dir).
- **NOT TOUCHED BY THE TOOL (by construction)** — anything without a known prefix, the
  Vantage production tree (`~/AppData/Vantage`), AI Studio production
  (`~/AI-Studio`), the ActionMesh checkout, and any path outside the OS temp dir.
- **PRODUCTION** — none of the matched residue is production state. The tool's prefix
  allowlist plus temp-dir confinement makes that structural, not a judgment call.

## Recommended action

Owner authorizes `--execute --older-than-hours 24` when convenient; it reclaims ≈ 8 GB
and removes nothing younger than a day. Until then this remains a dry-run inventory.