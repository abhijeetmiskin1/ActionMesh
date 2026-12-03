"""The Vantage wire-contract adapter: envelope + request parsing, no authority."""

from __future__ import annotations

import unittest

from actionmesh.voiceos import vantage_compat


class TestEnvelope(unittest.TestCase):
    def test_envelope_has_exactly_vantage_keys(self) -> None:
        env = vantage_compat.envelope(ok=True, capability="discover",
                                      result={"version": "1.0", "capabilities": ["a"]})
        self.assertEqual(set(env), {"vantage_contract", "ok", "service",
                                    "capability", "result", "error"})
        self.assertEqual(env["vantage_contract"], "1.0")
        self.assertEqual(env["service"], "actionmesh")

    def test_contract_compatible_matches_major_only(self) -> None:
        self.assertTrue(vantage_compat.contract_compatible("1.0"))
        self.assertTrue(vantage_compat.contract_compatible("1.7"))
        self.assertFalse(vantage_compat.contract_compatible("2.0"))
        self.assertFalse(vantage_compat.contract_compatible(""))
        self.assertFalse(vantage_compat.contract_compatible("garbage"))


class TestParseExecuteRequest(unittest.TestCase):
    def test_a_valid_request_parses(self) -> None:
        action, conf, params = vantage_compat.parse_execute_request(
            {"action": "device.files.info", "confirmation_id": "c1",
             "params": {"path": "x"}})
        self.assertEqual(action, "device.files.info")
        self.assertEqual(conf, "c1")
        self.assertEqual(params, {"path": "x"})

    def test_a_missing_confirmation_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            vantage_compat.parse_execute_request({"action": "a"})

    def test_empty_action_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            vantage_compat.parse_execute_request({"action": "  ", "confirmation_id": "c"})

    def test_non_object_params_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            vantage_compat.parse_execute_request(
                {"action": "a", "confirmation_id": "c", "params": [1, 2]})


class TestGraphForAction(unittest.TestCase):
    def test_the_graph_names_only_the_action_and_has_an_end_node(self) -> None:
        graph = vantage_compat.graph_for_action("device.files.info", {"path": "x"})
        nodes = graph["nodes"]
        self.assertEqual([n["node_type"] for n in nodes], ["action", "end"])
        action = nodes[0]["action"]
        self.assertEqual(action["type"], "device.files.info")
        # No authority leaks into the graph a client could use to self-authorize.
        self.assertNotIn("grants", graph)
        self.assertNotIn("policy", graph)
        self.assertNotIn("risk_level", action)
