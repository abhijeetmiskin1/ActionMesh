"""`ExecutionResult.all_verified` must never claim verification it lacks.

Found in the Campaign F audit: the previous form returned True when NO node carried a
verification at all (`all()` over an empty generator), so an execution that verified
nothing looked fully verified. A positive claim needs positive evidence.
"""

from __future__ import annotations

import unittest

from actionmesh.core.executor.engine import ExecutionResult, NodeOutcome
from actionmesh.protocol.models import ActionState


def _node(node_id: str, verified: bool | None) -> NodeOutcome:
    return NodeOutcome(node_id=node_id, node_type="action",
                       state=ActionState.SUCCESS, verified=verified)


class TestAllVerifiedNeedsEvidence(unittest.TestCase):
    def test_an_execution_with_no_nodes_is_not_all_verified(self) -> None:
        result = ExecutionResult(execution_id="g", state=ActionState.SUCCESS)
        self.assertFalse(result.all_verified)

    def test_an_execution_with_no_verification_flags_is_not_all_verified(self) -> None:
        result = ExecutionResult(execution_id="g", state=ActionState.SUCCESS,
                                 nodes={"a": _node("a", None), "b": _node("b", None)})
        self.assertFalse(result.all_verified)

    def test_one_unverified_node_makes_it_false(self) -> None:
        result = ExecutionResult(execution_id="g", state=ActionState.SUCCESS,
                                 nodes={"a": _node("a", True), "b": _node("b", False)})
        self.assertFalse(result.all_verified)

    def test_all_verified_nodes_is_true(self) -> None:
        result = ExecutionResult(execution_id="g", state=ActionState.SUCCESS,
                                 nodes={"a": _node("a", True), "b": _node("b", True)})
        self.assertTrue(result.all_verified)

    def test_a_verified_node_beside_a_no_claim_node_is_still_true(self) -> None:
        # An end node carries verified=None (not a verification claim); one real
        # verified action node is positive evidence.
        result = ExecutionResult(execution_id="g", state=ActionState.SUCCESS,
                                 nodes={"a": _node("a", True), "end": _node("end", None)})
        self.assertTrue(result.all_verified)
