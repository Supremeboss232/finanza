"""Pytest session isolation and default test environment configuration."""

import os

_TEST_DB = "/tmp/finanza_pytest_suite.db"
os.environ.setdefault("USE_LOCAL_DB", "true")
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:////{_TEST_DB.lstrip('/')}")
os.environ.setdefault("SECRET_KEY", "test_hardening_secret_key_at_least_32_chars_long")
os.environ.setdefault("ADMIN_PASSWORD", "TestAdminPass123!")


def pytest_configure(config):
    if os.path.exists(_TEST_DB):
        try:
            os.remove(_TEST_DB)
        except OSError:
            pass
