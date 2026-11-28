import unittest

from app.core.config import normalize_database_url, resolve_session_settings


class DeploymentConfigTests(unittest.TestCase):
    def test_normalizes_hosted_postgres_urls_for_psycopg(self):
        self.assertEqual(
            normalize_database_url("postgres://user:pass@host/db?sslmode=require"),
            "postgresql+psycopg://user:pass@host/db?sslmode=require",
        )
        self.assertEqual(
            normalize_database_url("postgresql://user:pass@host/db"),
            "postgresql+psycopg://user:pass@host/db",
        )
        self.assertEqual(
            normalize_database_url("sqlite:///./price_tracker.db"),
            "sqlite:///./price_tracker.db",
        )

    def test_production_requires_stable_secret_and_secure_cookie(self):
        with self.assertRaisesRegex(RuntimeError, "SESSION_SECRET"):
            resolve_session_settings("production", None, None)

        with self.assertRaisesRegex(RuntimeError, "SESSION_COOKIE_SECURE"):
            resolve_session_settings("production", "stable-secret", "false")

        self.assertEqual(
            resolve_session_settings("production", "stable-secret", None),
            ("stable-secret", True),
        )

    def test_development_keeps_local_cookie_defaults(self):
        secret, secure_cookie = resolve_session_settings("development", None, None)
        self.assertTrue(secret)
        self.assertFalse(secure_cookie)


if __name__ == "__main__":
    unittest.main()
