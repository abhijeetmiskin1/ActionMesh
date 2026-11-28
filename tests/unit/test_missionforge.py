"""MissionForge — typed templates that compile into the existing mission lifecycle.

The tests here are mostly refusals, because that is what a template layer is for: it
exists so a template *cannot* produce a mission this build would mishandle. A template
that compiled successfully but named a contract nothing observes, or a repair policy the
runtime has no repair for, would create a mission that reads UNKNOWN forever — an
expensive way to look like it is working.
"""

from __future__ import annotations

import unittest

from actionmesh.voiceos.missionforge import (
    OBSERVABLE_CONTRACTS,
    MissionTemplate,
    TemplateError,
    TemplateParameter,
    compile_template,
    describe,
    lower_recovery,
    template,
    templates,
)


class TestAShippedTemplateCompiles(unittest.TestCase):
    def test_every_shipped_template_compiles_with_minimal_parameters(self) -> None:
        for item in templates():
            sample = {}
            for parameter in item.parameters:
                sample[parameter.name] = {
                    "service": "api", "app": "Calculator", "path": "data/x.txt",
                    "checksum": "a" * 64, "text": "a phrase",
                }[parameter.kind]
            with self.subTest(template=item.template_id):
                compiled = compile_template(item, sample)
                self.assertEqual(compiled["template"], item.template_id)
                self.assertEqual(compiled["success_conditions"][0]["kind"], item.contract)
                self.assertTrue(compiled["resources"][0])

    def test_every_shipped_template_uses_a_contract_the_observer_reads(self) -> None:
        # If this fails, a template offers a mission whose every observation is UNKNOWN.
        from actionmesh.voiceos.runtime_observer import _OBSERVERS

        for item in templates():
            with self.subTest(template=item.template_id):
                self.assertIn(item.contract, _OBSERVERS)
                self.assertIn(item.contract, OBSERVABLE_CONTRACTS)

    def test_every_repairing_template_names_a_contract_with_a_repair_path(self) -> None:
        from actionmesh.voiceos.recovery import _RECOVERY_CAPABILITIES

        for item in templates():
            if item.recovery in {"observe_only", "notify_only", "propose_repair"}:
                continue
            with self.subTest(template=item.template_id):
                self.assertIn(item.contract, _RECOVERY_CAPABILITIES)
                self.assertGreaterEqual(item.max_repairs, 1)

    def test_a_file_template_never_offers_to_repair(self) -> None:
        # There is no capability that recreates a file, and inventing one would be a
        # shell with a friendly name.
        for item in templates():
            if item.contract.startswith("file_"):
                with self.subTest(template=item.template_id):
                    self.assertFalse(item.recovery in {"approval_required",
                                                       "preauthorized_bounded_repair"})

    def test_describe_exposes_every_parameter_a_client_must_supply(self) -> None:
        for item in templates():
            with self.subTest(template=item.template_id):
                described = describe(item)
                self.assertEqual(
                    [p["name"] for p in described["parameters"]],
                    [p.name for p in item.parameters],
                )
                self.assertTrue(described["summary"])


class TestATemplateCannotInventAField(unittest.TestCase):
    """A template may produce only the fields a direct request could set."""

    def _template(self, **overrides) -> MissionTemplate:
        base = {
            "template_id": "t", "version": 1, "title": "t", "summary": "s",
            "parameters": (TemplateParameter("service", "svc", "service"),),
            "objective": "Keep {service} up", "contract": "http_service",
            "resource_parameter": "service", "recovery": "approval_required",
            "max_repairs": 1,
        }
        base.update(overrides)
        return MissionTemplate(**base)

    def test_a_template_cannot_set_a_condition_field_the_runtime_ignores(self) -> None:
        bad = self._template(condition_fields={"expected_status": "200"})
        with self.assertRaises(TemplateError) as caught:
            compile_template(bad, {"service": "api"})
        self.assertIn("does not", str(caught.exception))

    def test_a_template_cannot_name_an_unobservable_contract(self) -> None:
        bad = self._template(contract="database_row")
        with self.assertRaises(TemplateError) as caught:
            compile_template(bad, {"service": "api"})
        self.assertIn("cannot observe", str(caught.exception))

    def test_a_template_cannot_repair_something_with_no_repair(self) -> None:
        bad = self._template(contract="file_sha256", recovery="approval_required")
        with self.assertRaises(TemplateError) as caught:
            compile_template(bad, {"service": "api"})
        self.assertIn("no repair", str(caught.exception))

    def test_an_unknown_parameter_is_refused_not_ignored(self) -> None:
        with self.assertRaises(TemplateError) as caught:
            compile_template(template("keep_service_healthy"),
                             {"service": "api", "grants": ["x"]})
        self.assertIn("no parameter", str(caught.exception))

    def test_a_missing_required_parameter_is_refused(self) -> None:
        with self.assertRaises(TemplateError) as caught:
            compile_template(template("keep_service_healthy"), {})
        self.assertIn("required", str(caught.exception))

    def test_the_objective_cannot_reach_into_an_object(self) -> None:
        # A placeholder that is not a plain parameter name is refused; `str.format` would
        # have resolved `{service.__class__}` and handed back a type.
        bad = self._template(objective="Keep {service.__class__} up")
        with self.assertRaises(TemplateError):
            compile_template(bad, {"service": "api"})

    def test_the_objective_cannot_name_an_undeclared_parameter(self) -> None:
        bad = self._template(objective="Keep {other} up")
        with self.assertRaises(TemplateError) as caught:
            compile_template(bad, {"service": "api"})
        self.assertIn("unknown parameter", str(caught.exception))


class TestParametersAreValidatedByKind(unittest.TestCase):
    def test_a_path_cannot_escape_the_workspace(self) -> None:
        for bad in ("/etc/passwd", "../../secrets", "a/../../b"):
            with self.subTest(path=bad), self.assertRaises(TemplateError):
                compile_template(template("watch_file_present"), {"path": bad})

    def test_a_checksum_must_be_a_sha256(self) -> None:
        for bad in ("nothex", "a" * 63, "a" * 65, ""):
            with self.subTest(value=bad), self.assertRaises(TemplateError):
                compile_template(
                    template("protect_file_integrity"), {"path": "x.txt", "sha256": bad}
                )

    def test_a_checksum_is_normalised_to_lowercase(self) -> None:
        compiled = compile_template(
            template("protect_file_integrity"), {"path": "x.txt", "sha256": "A" * 64}
        )
        self.assertEqual(compiled["success_conditions"][0]["expected"], "a" * 64)

    def test_a_multiline_value_is_refused(self) -> None:
        with self.assertRaises(TemplateError):
            compile_template(template("keep_service_healthy"), {"service": "a\nb"})


class TestRecoveryCanOnlyBeLowered(unittest.TestCase):
    def test_a_request_may_ask_for_less_autonomy(self) -> None:
        self.assertEqual(
            lower_recovery("approval_required", "observe_only"), "observe_only"
        )

    def test_a_request_may_not_raise_it(self) -> None:
        with self.assertRaises(TemplateError) as caught:
            lower_recovery("observe_only", "preauthorized_bounded_repair")
        self.assertIn("cannot", str(caught.exception))

    def test_the_same_level_is_allowed(self) -> None:
        self.assertEqual(lower_recovery("notify_only", "notify_only"), "notify_only")

    def test_an_unknown_recovery_is_refused(self) -> None:
        with self.assertRaises(TemplateError):
            lower_recovery("observe_only", "fix_anything")


if __name__ == "__main__":
    unittest.main()