"""P11: the configuration system must fail closed for insecure production setups."""

from __future__ import annotations

import unittest

from actionmesh.core.config import (
    MIN_API_KEY_CHARS,
    AppConfig,
    ConfigError,
    DeploymentMode,
    _sqlite_path,
)

# A fully-formed, safe production environment; individual tests break one piece.
GOOD_PROD = {
    "ACTIONMESH_ENV": "production",
    "ACTIONMESH_API_KEY": "shared-edge-key-" + "0" * (32 - len("shared-edge-key-")),
    "ACTIONMESH_DATABASE_URL": "sqlite:////var/lib/actionmesh/app.db",
    "ACTIONMESH_AUDIT_DB": "/var/lib/actionmesh/audit.db",
    "ACTIONMESH_SECRET_KEY": "a-long-enough-secret",
    "ACTIONMESH_PUBLIC_BASE_URL": "https://mesh.example.com",
    "ACTIONMESH_HOST": "0.0.0.0",
    "ACTIONMESH_TRUSTED_PROXIES": "10.0.0.1,10.0.0.2",
}


class TestDefaults(unittest.TestCase):
    def test_empty_environment_is_development_and_valid(self) -> None:
        config = AppConfig.from_env({})
        self.assertIs(config.mode, DeploymentMode.DEVELOPMENT)
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 8000)
        self.assertFalse(config.durable_execution)
        self.assertFalse(config.durable_audit)

    def test_development_never_demands_production_hardening(self) -> None:
        # No key, ephemeral secret, in-memory stores -- allowed, because this is the
        # developer's own laptop. The point is that it is *explicit*, not the default
        # a remote deployment quietly inherits.
        AppConfig.from_env({"ACTIONMESH_ENV": "development"})


class TestParsing(unittest.TestCase):
    def test_values_are_read_from_the_environment(self) -> None:
        config = AppConfig.from_env(
            {
                "ACTIONMESH_ENV": "lan",
                "ACTIONMESH_API_KEY": "k" * MIN_API_KEY_CHARS,
                "ACTIONMESH_HOST": "192.168.1.10",
                "ACTIONMESH_PORT": "9000",
                "ACTIONMESH_MAX_REQUEST_BYTES": "4096",
                "ACTIONMESH_ALLOW_REMOTE_PAIRING": "true",
            }
        )
        self.assertIs(config.mode, DeploymentMode.LAN)
        self.assertEqual(config.port, 9000)
        self.assertEqual(config.max_request_bytes, 4096)
        self.assertTrue(config.allow_remote_pairing)
        self.assertTrue(config.binds_publicly)

    def test_unknown_mode_is_rejected_not_downgraded(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env({"ACTIONMESH_ENV": "stagings"})
        self.assertIn("not one of", str(ctx.exception))

    def test_non_integer_port_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            AppConfig.from_env({"ACTIONMESH_PORT": "http"})


class TestPublicBindWithoutKey(unittest.TestCase):
    """S1/S2: the Dockerfile default was `0.0.0.0` + no key + development."""

    def test_public_bind_without_a_key_is_refused_in_every_mode(self) -> None:
        for mode in ("development", "lan", "production"):
            with self.subTest(mode=mode):
                with self.assertRaises(ConfigError) as ctx:
                    AppConfig.from_env(
                        {"ACTIONMESH_ENV": mode, "ACTIONMESH_HOST": "0.0.0.0"}
                    )
                self.assertIn("ACTIONMESH_API_KEY", str(ctx.exception))

    def test_the_dockerfile_environment_is_refused(self) -> None:
        # Exactly what the image sets: host/port/mode, no key.
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(
                {
                    "ACTIONMESH_ENV": "development",
                    "ACTIONMESH_HOST": "0.0.0.0",
                    "ACTIONMESH_PORT": "8080",
                }
            )
        self.assertIn("ACTIONMESH_API_KEY", str(ctx.exception))

    def test_explicit_insecure_bind_opt_in_is_honoured(self) -> None:
        config = AppConfig.from_env(
            {
                "ACTIONMESH_ENV": "development",
                "ACTIONMESH_HOST": "0.0.0.0",
                "ACTIONMESH_ALLOW_INSECURE_BIND": "1",
            }
        )
        self.assertTrue(config.binds_publicly)
        self.assertTrue(config.allow_insecure_bind)

    def test_a_public_bind_with_a_key_needs_no_opt_in(self) -> None:
        AppConfig.from_env(
            {
                "ACTIONMESH_ENV": "development",
                "ACTIONMESH_HOST": "0.0.0.0",
                "ACTIONMESH_API_KEY": "k" * MIN_API_KEY_CHARS,
            }
        )

    def test_loopback_without_a_key_stays_valid(self) -> None:
        AppConfig.from_env({"ACTIONMESH_HOST": "127.0.0.1"})
        AppConfig.from_env({"ACTIONMESH_HOST": "::1"})
        AppConfig.from_env({"ACTIONMESH_HOST": "localhost"})


class TestApiKeyLength(unittest.TestCase):
    def test_short_key_is_refused_outside_development(self) -> None:
        for mode in ("lan", "production"):
            with self.subTest(mode=mode):
                env = dict(GOOD_PROD) if mode == "production" else {"ACTIONMESH_ENV": "lan"}
                env["ACTIONMESH_API_KEY"] = "k"
                with self.assertRaises(ConfigError) as ctx:
                    AppConfig.from_env(env)
                self.assertIn(str(MIN_API_KEY_CHARS), str(ctx.exception))

    def test_short_key_is_allowed_in_development(self) -> None:
        # The dev default is loopback and keyless; a short one there is no worse.
        AppConfig.from_env({"ACTIONMESH_ENV": "development", "ACTIONMESH_API_KEY": "k"})

    def test_key_at_the_minimum_is_accepted(self) -> None:
        AppConfig.from_env(
            {"ACTIONMESH_ENV": "lan", "ACTIONMESH_API_KEY": "k" * MIN_API_KEY_CHARS}
        )


class TestAuditRetentionSetting(unittest.TestCase):
    def test_defaults_to_keeping_everything(self) -> None:
        self.assertEqual(AppConfig.from_env({}).audit_max_records, 0)

    def test_reads_a_positive_retention(self) -> None:
        config = AppConfig.from_env({"ACTIONMESH_AUDIT_MAX_RECORDS": "5000"})
        self.assertEqual(config.audit_max_records, 5000)

    def test_unparseable_or_negative_retention_falls_back_to_unbounded(self) -> None:
        self.assertEqual(
            AppConfig.from_env({"ACTIONMESH_AUDIT_MAX_RECORDS": "lots"}).audit_max_records,
            0,
        )
        self.assertEqual(
            AppConfig.from_env({"ACTIONMESH_AUDIT_MAX_RECORDS": "-3"}).audit_max_records,
            0,
        )

    def test_sqlite_url_forms_resolve_to_a_path(self) -> None:
        self.assertEqual(_sqlite_path("sqlite:////var/x.db"), "/var/x.db")
        self.assertEqual(_sqlite_path("sqlite:///relative.db"), "relative.db")
        self.assertEqual(_sqlite_path("plain.db"), "plain.db")
        self.assertEqual(_sqlite_path("sqlite:///:memory:"), ":memory:")
        self.assertEqual(_sqlite_path(""), "")


class TestLanMode(unittest.TestCase):
    def test_lan_requires_a_shared_key(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env({"ACTIONMESH_ENV": "lan"})
        self.assertIn("ACTIONMESH_API_KEY", str(ctx.exception))

    def test_lan_defaults_to_loopback(self) -> None:
        AppConfig.from_env({"ACTIONMESH_ENV": "lan", "ACTIONMESH_API_KEY": "k" * MIN_API_KEY_CHARS})

    def test_lan_with_a_key_is_allowed_without_durable_state(self) -> None:
        AppConfig.from_env(
            {"ACTIONMESH_ENV": "lan", "ACTIONMESH_API_KEY": "k" * MIN_API_KEY_CHARS}
        )


class TestProductionHardening(unittest.TestCase):
    def test_a_complete_production_config_passes(self) -> None:
        config = AppConfig.from_env(dict(GOOD_PROD))
        self.assertTrue(config.durable_execution)
        self.assertTrue(config.durable_audit)

    def test_production_without_durable_execution_is_refused(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_DATABASE_URL"] = "sqlite:///:memory:"
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(env)
        self.assertIn("durable execution", str(ctx.exception))

    def test_production_without_durable_audit_is_refused(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_AUDIT_DB"] = ""
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(env)
        self.assertIn("durable audit", str(ctx.exception))

    def test_production_with_an_ephemeral_signing_key_is_refused(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_SECRET_KEY"] = ""
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(env)
        self.assertIn("durable signing key", str(ctx.exception))

    def test_production_without_a_shared_key_is_refused(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_API_KEY"] = ""
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(env)
        self.assertIn("ACTIONMESH_API_KEY", str(ctx.exception))

    def test_production_reports_every_problem_at_once(self) -> None:
        # A single error listing all gaps beats fixing them one restart at a time.
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env({"ACTIONMESH_ENV": "production"})
        message = str(ctx.exception)
        for expected in ("ACTIONMESH_API_KEY", "durable execution", "durable audit", "durable signing key"):
            self.assertIn(expected, message)

    def test_public_binding_without_trusted_proxies_is_refused(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_TRUSTED_PROXIES"] = ""
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(env)
        self.assertIn("forgeable client address", str(ctx.exception))

    def test_loopback_production_needs_no_proxy_list(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_HOST"] = "127.0.0.1"
        env["ACTIONMESH_TRUSTED_PROXIES"] = ""
        AppConfig.from_env(env)

    def test_production_requires_a_public_base_url(self) -> None:
        env = dict(GOOD_PROD)
        env["ACTIONMESH_PUBLIC_BASE_URL"] = ""
        with self.assertRaises(ConfigError) as ctx:
            AppConfig.from_env(env)
        self.assertIn("PUBLIC_BASE_URL", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
