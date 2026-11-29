"""Applying a previewed file operation set, with rollback that refuses to overwrite.

:mod:`actionmesh.agent.parallelworld` previews a bounded set of file operations;
:mod:`actionmesh.agent.realityfork` classifies each one's reversibility and binds an
approval to a digest. :mod:`actionmesh.core.verification.recovery` decides which declared
undo runs. What was missing is the piece that joins them: turn an *approved* preview into
a graph whose nodes carry their undo, apply it through the one execution engine, and let
the engine's own compensation run when a later operation fails.

Two invariants decide the shape:

* **A compensation restores only if the file is still what this apply wrote.** Every
  forward node carries the digest it produced; every undo node refuses when the file's
  current digest is something else. The provider enforces that precondition at the write
  itself (see ``LaptopProvider``'s ``expected_sha256`` check), so the refusal happens at
  the resource rather than in a journal that could disagree with it. This is the
  "never overwrite newer user changes during compensation" rule, enforced rather than
  described.
* **Rollback never upgrades the result.** The engine already keeps the forward verdict
  and only *adds* compensation outcomes; this module does not reinterpret that.

Nothing here decides whether the apply is allowed. The caller runs the graph through the
ordinary engine, so policy, approval and independent verification are the same ones every
other action goes through.
"""

from __future__ import annotations

from typing import Any

from actionmesh.core.graph.builder import GraphBuilder
from actionmesh.core.verification.recovery import IRREVERSIBLE
from actionmesh.protocol.validate import validate_action

#: Which capability applies each previewed operation.
APPLY_ACTION = {
    "create": "device.files.create",
    "edit": "device.files.edit",
    "copy": "device.files.copy",
    "rename": "device.files.rename",
    "move": "device.files.move",
    "trash": "device.files.trash",
}

class UnsupportedOperation(ValueError):
    """A previewed operation this build cannot apply, or cannot undo safely."""


def _parameters(operation: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in operation.items() if key != "op"}


def undo_for(
    operation: dict[str, Any], before: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """The capability call that undoes one operation, or ``None`` when none is honest.

    * ``create`` is undone by trashing the file, preconditioned on the digest the create
      produced — so a file someone else replaced is left alone.
    * ``edit``/``copy`` are undone by restoring the captured original, again
      preconditioned on what this apply wrote.
    * ``trash``/``rename``/``move`` move a file the agent did not create, and this build
      has no capability that restores from the OS trash or reverses a move without
      risking a different file at the destination. They are reported irreversible
      rather than "undone" by a gesture that is not one.
    """
    kind = str(operation.get("op") or "")
    path = str(operation.get("path") or "")
    if kind == "create":
        if not path:
            return None
        return {"type": "device.files.trash", "parameters": {"path": path}}
    if kind in {"edit", "copy"}:
        target = str(operation.get("path") or operation.get("to") or "")
        captured = before.get(target)
        if captured is None or "content" not in captured:
            return None
        content = captured["content"]
        if isinstance(content, (bytes, bytearray)):
            try:
                text = bytes(content).decode("utf-8")
            except UnicodeDecodeError:
                # The writer can only put back text it can represent. Claiming to
                # restore binary content with a text write would corrupt it.
                return None
        else:
            text = str(content)
        return {
            "type": "device.files.create",
            "parameters": {"path": target, "content": text},
        }
    return None


def build_compensating_graph(
    record: Any,
    *,
    before: dict[str, dict[str, Any]],
    intent: str = "",
) -> tuple[Any, list[dict[str, Any]]]:
    """A graph that applies ``record.operations`` and can undo the reversible ones.

    Returns the graph and one description per operation of what will happen to it on
    rollback, so a caller can show a person which effects would stand before they
    approve. A forward node whose action is irreversible gets no compensation node at
    all — the engine would refuse to run one, and declaring it would be a promise the
    system does not keep.
    """
    builder = GraphBuilder(intent=intent or f"Apply preview {getattr(record, 'preview_id', '')}")
    previous: list[str] = []
    planned: list[dict[str, Any]] = []
    for index, operation in enumerate(record.operations):
        kind = str(operation.get("op") or "")
        action_type = APPLY_ACTION.get(kind)
        if action_type is None:
            raise UnsupportedOperation(f"this build cannot apply a {kind!r} operation")
        parameters = _parameters(operation)
        action = validate_action({
            "type": action_type, "provider": "laptop", "parameters": parameters,
        })
        node = builder.action(action, node_id=f"apply_{index}", depends_on=previous)
        previous = [node.node_id]
        reversible = action_type not in IRREVERSIBLE
        undo = undo_for(operation, before) if reversible else None
        if undo is not None:
            undo_action = validate_action({
                "type": undo["type"], "provider": "laptop", "parameters": undo["parameters"],
            })
            builder.compensate(node.node_id, undo_action, node_id=f"undo_{index}")
        planned.append({
            "index": index,
            "op": kind,
            "path": operation.get("path"),
            "to": operation.get("to"),
            "apply": action_type,
            "undo": undo["type"] if undo else "",
            "reversible": bool(undo),
        })
    builder.end(depends_on=previous)
    return builder.build(), planned


def compensatable_applies(planned: list[dict[str, Any]]) -> int:
    """How many operations could be rolled back. A number a person can weigh."""
    return sum(1 for item in planned if item["reversible"])


def irreversible_applies(planned: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The operations whose effect would stand if a later one failed."""
    return [item for item in planned if not item["reversible"]]


def pin_undo_preconditions(
    graph: Any, *, after_digests: dict[str, str]
) -> int:
    """Give each undo node the digest it must find before restoring.

    Two sources feed an undo's precondition, and the difference matters. During one run
    the provider fills it from what *this* apply wrote, which is exact. After a restart
    that map is gone, so the digest comes from the durable journal's observed after-state.
    If neither knows it, the undo must not run at all: an unconditional restore would
    overwrite whatever is there now.

    Returns the number of undo nodes whose precondition is now stated. A node left without
    one is removed from consideration by the caller, not guessed at.
    """
    pinned = 0
    for node in graph.nodes:
        action = node.action
        if node.node_type.value != "compensation" or action is None:
            continue
        path = str((action.parameters or {}).get("path") or "")
        digest = after_digests.get(path, "")
        if not digest:
            continue
        parameters = dict(action.parameters or {})
        parameters["expected_sha256"] = digest
        node.action = action.model_copy(update={"parameters": parameters})
        if node.compensation is not None:
            node.compensation = node.action
        pinned += 1
    return pinned


__all__ = [
    "APPLY_ACTION",
    "UnsupportedOperation",
    "build_compensating_graph",
    "compensatable_applies",
    "irreversible_applies",
    "pin_undo_preconditions",
    "undo_for",
]