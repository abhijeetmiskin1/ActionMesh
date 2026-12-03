"""Safety tests for the dry-run-first temp cleanup tool.

These assert the properties that make the tool safe to run: it never deletes without
``--execute``, refuses a bare ``--execute`` with no age bound, never touches a path that
is not one of its known prefixes, refuses symlinks and paths that escape the temp dir,
skips freshly-modified items, and only removes what it reported as eligible.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "dry_run_cleanup", ROOT / "scripts" / "cleanup" / "dry_run_cleanup.py"
)
cleanup = importlib.util.module_from_spec(_spec)
sys.modules["dry_run_cleanup"] = cleanup
_spec.loader.exec_module(cleanup)  # type: ignore[union-attr]


def _age(path: Path, hours: float) -> None:
    past = time.time() - hours * 3600
    os.utime(path, (past, past))


def test_dry_run_deletes_nothing(tmp_path: Path) -> None:
    victim = tmp_path / "am-stage-abc"
    victim.mkdir()
    (victim / "f").write_text("x")
    _age(victim, 48)
    rc = cleanup.main(["--tempdir", str(tmp_path)])
    assert rc == 0
    assert victim.exists(), "a dry run must never delete"


def test_execute_without_age_refuses(tmp_path: Path) -> None:
    victim = tmp_path / "am-stage-abc"
    victim.mkdir()
    _age(victim, 48)
    rc = cleanup.main(["--tempdir", str(tmp_path), "--execute"])
    assert rc == 2
    assert victim.exists(), "a bare --execute must refuse, not delete"


def test_execute_removes_only_old_eligible_items(tmp_path: Path) -> None:
    old = tmp_path / "am-stage-old"
    old.mkdir()
    (old / "f").write_text("payload")
    _age(old, 48)
    fresh = tmp_path / "am-stage-fresh"
    fresh.mkdir()
    _age(fresh, 0)  # now
    unrelated = tmp_path / "not-ours"
    unrelated.mkdir()
    _age(unrelated, 48)
    old_log = tmp_path / "cj-run.log"
    old_log.write_text("log")
    _age(old_log, 48)

    rc = cleanup.main(["--tempdir", str(tmp_path), "--execute", "--older-than-hours", "24"])
    assert rc == 0
    assert not old.exists(), "an old eligible dir is removed"
    assert fresh.exists(), "a fresh item is protected by age"
    assert unrelated.exists(), "a path without a known prefix is never touched"
    assert not old_log.exists(), "an old matching log is removed"


def test_symlink_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "real-target"
    target.mkdir()
    _age(target, 48)
    link = tmp_path / "am-stage-link"
    link.symlink_to(target)
    candidates = cleanup.scan(str(tmp_path), min_age_minutes=0)
    links = [c for c in candidates if c.path == str(link)]
    assert links and not links[0].eligible
    assert "symlink" in links[0].skip_reason


def test_young_items_are_ineligible(tmp_path: Path) -> None:
    young = tmp_path / "am-guard-xyz"
    young.mkdir()
    _age(young, 0)
    candidates = cleanup.scan(str(tmp_path), min_age_minutes=60)
    matched = [c for c in candidates if c.path == str(young)]
    assert matched and not matched[0].eligible
    assert "younger" in matched[0].skip_reason


def test_unknown_prefix_is_not_scanned(tmp_path: Path) -> None:
    other = tmp_path / "something-else"
    other.mkdir()
    candidates = cleanup.scan(str(tmp_path), min_age_minutes=0)
    assert all(c.path != str(other) for c in candidates)