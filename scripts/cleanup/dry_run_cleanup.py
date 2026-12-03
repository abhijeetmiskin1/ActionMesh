"""Dry-run-first temp cleanup for ActionMesh acceptance residue.

The repository's acceptance and packaging runs create scratch directories under the OS
temp dir (``am-*`` from the Python/desktop harnesses, ``jarvis-dev-*`` from the Vantage
interop runs, ``cj-*`` logs from Campaign J). Left unmanaged they accumulate — this
session found ~8 GB. This tool inventories them and can reclaim them, but it is built so
that it cannot do the wrong thing by accident:

  * it is a DRY RUN unless ``--execute`` is given; without it, it only lists;
  * it only ever matches the known prefixes below, inside the OS temp dir — never a
    glob like ``am-*`` from a shell, never ``rm -rf`` on a parent;
  * it refuses any candidate that is a symlink, is not a directory, or whose realpath
    escapes the temp dir;
  * an item still "live" (modified within ``--min-age-minutes``, default 10) is skipped,
    so it never removes a scratch dir an in-flight run is using;
  * it needs ``--execute`` *and* (by default) ``--older-than-hours`` so a careless
    ``--execute`` without an age bound refuses rather than deleting fresh work.

Usage:
  scripts/cleanup/dry_run_cleanup.py                 # list everything it would delete
  scripts/cleanup/dry_run_cleanup.py --json          # machine-readable inventory
  scripts/cleanup/dry_run_cleanup.py --execute --older-than-hours 24
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass

#: The only prefixes this tool will ever consider. Each maps to a known producer so a
#: reader can see where the residue comes from. Nothing outside this list is touched.
PREFIXES: dict[str, str] = {
    "am-pkg-accept": "packaging acceptance (build/unpack trees)",
    "am-pkg-mnt": "packaging acceptance mount scratch",
    "am-rs-live": "release-candidate live acceptance",
    "am-stage": "release staging",
    "am-guard": "bundle-integrity guard test",
    "am-edist": "electron-dist freshness test",
    "am-vantage": "Vantage interop acceptance",
    "am-mprecon": "managed-process reconciliation acceptance",
    "am-starter": "starter-policy desktop test",
    "am-sockdir": "socket-dir desktop test",
    "am-deid": "de-identification acceptance",
    "am-legacy": "legacy-ledger acceptance",
    "am-dependency": "dependency-recovery acceptance",
    "am-ui": "UI mission acceptance",
    "jarvis-dev": "Vantage isolated dev home",
    "cj-": "Campaign J benchmark logs",
    "am-e-": "E05 holdout scratch",
    "am-campj-": "Campaign J benchmark scratch",
    "am-3p-": "three-product acceptance scratch",
    "am-dbg-": "diagnostic scratch",
}


@dataclass
class Candidate:
    path: str
    prefix: str
    producer: str
    size_bytes: int
    age_hours: float
    eligible: bool
    skip_reason: str = ""


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def scan(tempdir: str, *, min_age_minutes: float) -> list[Candidate]:
    temp_real = os.path.realpath(tempdir)
    now = time.time()
    out: list[Candidate] = []
    try:
        entries = list(os.scandir(temp_real))
    except OSError:
        return out
    for entry in entries:
        prefix = next((p for p in PREFIXES if entry.name.startswith(p)), None)
        if prefix is None:
            continue
        producer = PREFIXES[prefix]
        # Only directories and logs are ours; skip anything else that happens to match.
        try:
            is_link = entry.is_symlink()
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            continue
        real = os.path.realpath(entry.path)
        age_hours = max(0.0, (now - entry.stat(follow_symlinks=False).st_mtime) / 3600.0)
        size = _dir_size(entry.path) if is_dir else entry.stat(follow_symlinks=False).st_size
        eligible, reason = True, ""
        if is_link:
            eligible, reason = False, "symlink refused"
        elif not is_dir and not entry.name.endswith(".log"):
            eligible, reason = False, "unexpected file type"
        elif os.path.commonpath([temp_real, real]) != temp_real:
            eligible, reason = False, "resolves outside the temp dir"
        elif age_hours * 60 < min_age_minutes:
            eligible, reason = False, f"younger than {min_age_minutes:.0f} min (in use?)"
        out.append(Candidate(
            path=entry.path, prefix=prefix, producer=producer, size_bytes=size,
            age_hours=round(age_hours, 2), eligible=eligible, skip_reason=reason,
        ))
    out.sort(key=lambda c: c.size_bytes, reverse=True)
    return out


def _human(n: int) -> str:
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}P"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dry-run-first temp cleanup for am-* residue.")
    parser.add_argument("--tempdir", default=tempfile.gettempdir(),
                        help="temp dir to scan (default: the OS temp dir)")
    parser.add_argument("--execute", action="store_true", help="actually delete (default: dry run)")
    parser.add_argument("--older-than-hours", type=float, default=None,
                        help="only delete items at least this old (required for --execute)")
    parser.add_argument("--min-age-minutes", type=float, default=10.0,
                        help="never touch items younger than this (default 10)")
    parser.add_argument("--json", action="store_true", help="emit a JSON inventory")
    args = parser.parse_args(argv)

    if args.execute and args.older_than_hours is None:
        print("REFUSED: --execute requires --older-than-hours so fresh work is never "
              "deleted by a bare command. This is deliberate.", file=sys.stderr)
        return 2

    candidates = scan(args.tempdir, min_age_minutes=args.min_age_minutes)

    # Age gating for the actual delete set (distinct from in-use protection).
    def old_enough(c: Candidate) -> bool:
        return args.older_than_hours is None or c.age_hours >= args.older_than_hours

    deletable = [c for c in candidates if c.eligible and old_enough(c)]
    reclaimable = sum(c.size_bytes for c in deletable)

    if args.json:
        print(json.dumps({
            "tempdir": args.tempdir,
            "execute": args.execute,
            "total_matched": len(candidates),
            "deletable_count": len(deletable),
            "reclaimable_bytes": reclaimable,
            "candidates": [asdict(c) for c in candidates],
        }, indent=2))
    else:
        print(f"temp dir: {args.tempdir}")
        print(f"matched {len(candidates)} item(s); "
              f"{len(deletable)} deletable, {_human(reclaimable)} reclaimable\n")
        by_prefix: dict[str, list[Candidate]] = {}
        for c in candidates:
            by_prefix.setdefault(c.prefix, []).append(c)
        for prefix in sorted(by_prefix, key=lambda p: -sum(x.size_bytes for x in by_prefix[p])):
            group = by_prefix[prefix]
            size = sum(x.size_bytes for x in group)
            elig = sum(1 for x in group if x.eligible and old_enough(x))
            print(f"  {prefix:<16} {len(group):>4} item(s) {_human(size):>8}  "
                  f"{elig} deletable  ({PREFIXES[prefix]})")

    if not args.execute:
        print("\nDRY RUN — nothing deleted. Re-run with "
              "--execute --older-than-hours N to reclaim.", file=sys.stderr)
        return 0

    removed, freed, failures = 0, 0, 0
    for c in deletable:
        try:
            if c.path.endswith(".log"):
                os.remove(c.path)
            else:
                shutil.rmtree(c.path)
            removed += 1
            freed += c.size_bytes
        except OSError as exc:
            failures += 1
            print(f"  could not remove {c.path}: {type(exc).__name__}", file=sys.stderr)
    print(f"\nexecuted: removed {removed} item(s), freed {_human(freed)}, "
          f"{failures} failure(s)")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())