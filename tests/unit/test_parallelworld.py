from __future__ import annotations

import hashlib

import pytest

from actionmesh.agent.parallelworld import preview, reserve_apply
from actionmesh.agent.paths import Workspace
from actionmesh.providers.base import ProviderError


def test_preview_evaluates_plan_in_shadow_and_leaves_source_unchanged(tmp_path) -> None:
    (tmp_path / "release.txt").write_text("candidate build\n", encoding="utf-8")
    (tmp_path / "candidate.txt").write_text("artifact\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("review\n", encoding="utf-8")
    original = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}

    record, summary = preview(Workspace(str(tmp_path)), [
        {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
        {"op": "copy", "path": "candidate.txt", "to": "candidate-copy.txt"},
    ])

    assert summary["files_modified"] == 1
    assert summary["files_created"] == 1
    assert "-candidate build" in record.diff and "+ready build" in record.diff
    assert (tmp_path / "candidate-copy.txt").exists() is False
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()} == original


def test_stale_preview_rejected_on_hash_change(tmp_path) -> None:
    source = tmp_path / "release.txt"
    source.write_text("candidate\n", encoding="utf-8")
    record, _ = preview(Workspace(str(tmp_path)), [
        {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
    ])
    source.write_text("external update\n", encoding="utf-8")

    with pytest.raises(ProviderError, match="stale preview"):
        reserve_apply(Workspace(str(tmp_path)), record.preview_id)
    assert source.read_text(encoding="utf-8") == "external update\n"


def test_preview_refuses_workspace_escape_and_symlink(tmp_path) -> None:
    (tmp_path / "inside.txt").write_text("safe", encoding="utf-8")
    with pytest.raises(ProviderError):
        preview(Workspace(str(tmp_path)), [
            {"op": "create", "path": "../escape.txt", "content": "no"},
        ])
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        (tmp_path / "link.txt").symlink_to(outside)
        with pytest.raises(ProviderError, match="symlink"):
            preview(Workspace(str(tmp_path)), [
                {"op": "edit", "path": "inside.txt", "find": "safe", "replace": "changed"},
            ])
        assert outside.read_text(encoding="utf-8") == "outside"
    finally:
        outside.unlink(missing_ok=True)


def test_preview_refuses_second_apply_reservation(tmp_path) -> None:
    (tmp_path / "release.txt").write_text("candidate", encoding="utf-8")
    record, _ = preview(Workspace(str(tmp_path)), [
        {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
    ])
    reserved = reserve_apply(Workspace(str(tmp_path)), record.preview_id)
    assert reserved.apply_started
    with pytest.raises(ProviderError, match="already been submitted"):
        reserve_apply(Workspace(str(tmp_path)), record.preview_id)


def test_undisclosed_files_are_skipped_and_reported_not_fatal(tmp_path) -> None:
    """A project holding a credential must not make every preview impossible."""
    (tmp_path / "release.txt").write_text("candidate build\n", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=leak\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("API_KEY=\n", encoding="utf-8")
    (tmp_path / ".npmrc").write_text("//registry/:_authToken=leak\n", encoding="utf-8")

    record, summary = preview(Workspace(str(tmp_path)), [
        {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
    ])

    assert "+ready build" in record.diff
    # Templates are ordinary project files: readable, and so present in the shadow.
    assert ".env.example" in record.before
    # Real credentials are absent from the snapshot, so no plan can read or write
    # them, and the omission is reported rather than hidden.
    assert ".env" not in record.before
    assert ".npmrc" not in record.before
    assert set(summary["skipped"]) == {".env", ".npmrc"}
    assert summary["skipped_count"] == 2
    assert set(record.skipped) == {".env", ".npmrc"}


def test_a_plan_naming_an_undisclosed_file_is_refused(tmp_path) -> None:
    (tmp_path / "release.txt").write_text("candidate\n", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=leak\n", encoding="utf-8")

    with pytest.raises(ProviderError, match="does not expose"):
        preview(Workspace(str(tmp_path)), [
            {"op": "edit", "path": ".env", "find": "API_KEY=leak", "replace": "API_KEY=x"},
        ])


def test_skipped_files_do_not_disturb_freshness_checking(tmp_path) -> None:
    (tmp_path / "release.txt").write_text("candidate\n", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=leak\n", encoding="utf-8")
    workspace = Workspace(str(tmp_path))
    record, _ = preview(workspace, [
        {"op": "edit", "path": "release.txt", "find": "candidate", "replace": "ready"},
    ])

    from actionmesh.agent.parallelworld import check_fresh

    assert check_fresh(workspace, record) is True
    # A credential changing is not a reason to call a preview of other files stale,
    # because the credential was never part of the snapshot.
    (tmp_path / ".env").write_text("API_KEY=rotated\n", encoding="utf-8")
    assert check_fresh(workspace, record) is True
    (tmp_path / "release.txt").write_text("different\n", encoding="utf-8")
    assert check_fresh(workspace, record) is False


def test_scope_limits_the_snapshot_to_the_named_project(tmp_path) -> None:
    """A registered project is previewed on its own, not on the whole workspace."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "release.txt").write_text("candidate build\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "huge.js").write_text("x" * 999, encoding="utf-8")
    workspace = Workspace(str(tmp_path))

    record, _ = preview(
        workspace,
        [{"op": "edit", "path": "docs/release.txt", "find": "candidate", "replace": "ready"}],
        scope="docs",
    )

    assert set(record.before) == {"docs/release.txt"}
    assert "node_modules/huge.js" not in record.before
    assert "+ready build" in record.diff
    assert record.scope == "docs"


def test_a_scoped_preview_stays_fresh_by_scope(tmp_path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "release.txt").write_text("candidate\n", encoding="utf-8")
    (tmp_path / "elsewhere.txt").write_text("unrelated\n", encoding="utf-8")
    workspace = Workspace(str(tmp_path))
    record, _ = preview(
        workspace,
        [{"op": "edit", "path": "docs/release.txt", "find": "candidate", "replace": "ready"}],
        scope="docs",
    )

    from actionmesh.agent.parallelworld import check_fresh

    (tmp_path / "elsewhere.txt").write_text("changed, but outside the scope\n", encoding="utf-8")
    assert check_fresh(workspace, record) is True
    (tmp_path / "docs" / "release.txt").write_text("tampered\n", encoding="utf-8")
    assert check_fresh(workspace, record) is False
