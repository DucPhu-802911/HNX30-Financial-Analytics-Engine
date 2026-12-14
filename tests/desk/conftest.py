"""Fixtures for desk workflow persistence and PostgreSQL security tests.

PostgreSQL-backed tests run whenever ``DESK_TEST_DATABASE_URL`` is set (for example
in the GitHub Actions ``test-desk-postgres`` job) and skip with a clear reason on
machines without a local PostgreSQL server.

Fixtures ALWAYS create and drop a unique disposable database per test and refuse
to connect to any Supabase host.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Iterator
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
MIGRATIONS_DIR = REPO_ROOT / "supabase" / "migrations"
MIGRATION_SQL_PATH = MIGRATIONS_DIR / "20261213_desk_workflow.sql"
TRANSITIONS_MIGRATION_SQL_PATH = MIGRATIONS_DIR / "20261214_desk_transitions.sql"
SCHEMA_SQL_PATH = REPO_ROOT / "supabase" / "schema.sql"


def desk_migration_paths() -> list[Path]:
    """Return the complete ordered desk migration chain."""
    return sorted(MIGRATIONS_DIR.glob("*.sql"))

_FORBIDDEN_HOST_SUFFIXES = (
    ".supabase.co",
    ".supabase.com",
    ".supabase.net",
)


def _assert_disposable_postgres_url(url: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    if not url.startswith(("postgres://", "postgresql://")):
        raise ValueError("DESK_TEST_DATABASE_URL must use postgres/postgresql scheme")
    # libpq query parameters override the URI authority/path, including repeated
    # and percent-encoded keys. Validate what psycopg will actually connect to.
    params = conninfo_to_dict(url)
    if any(params.get(key) or os.getenv(env) for key, env in (
        ("service", "PGSERVICE"), ("hostaddr", "PGHOSTADDR"),
    )):
        raise ValueError("Desk DB tests require an explicit host without service/hostaddr indirection")
    hosts = [host.strip().lower().rstrip(".") for host in params.get("host", "").split(",")]
    if not all(hosts):
        raise ValueError("DESK_TEST_DATABASE_URL requires an explicit non-empty host for every target")
    if any(host == s.lstrip(".") or host.endswith(s) for host in hosts for s in _FORBIDDEN_HOST_SUFFIXES):
        raise RuntimeError(
            "Refusing to run disposable desk DB tests against a Supabase host. "
            "Point DESK_TEST_DATABASE_URL at a local or CI PostgreSQL instance."
        )
    dbname = params.get("dbname", "")
    if "=" in dbname or dbname.startswith(("postgres://", "postgresql://")):
        raise ValueError("Desk DB tests do not permit nested connection strings in dbname")
    return url


def _replace_db_name(url: str, dbname: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


def _ensure_supabase_like_roles(conn) -> None:
    """Create anon, authenticated, and service_role (with BYPASSRLS like Supabase) if absent."""
    with conn.cursor() as cur:
        cur.execute(
            """
            DO $$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                CREATE ROLE anon NOLOGIN;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                CREATE ROLE authenticated NOLOGIN;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                CREATE ROLE service_role NOLOGIN BYPASSRLS;
              END IF;
            END
            $$;
            """
        )


def create_disposable_database(admin_url: str) -> tuple[str, str]:
    """Create a fresh disposable Postgres database and return ``(db_name, db_url)``."""
    import psycopg
    from psycopg import sql

    _assert_disposable_postgres_url(admin_url)
    db_name = f"desk_test_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        _ensure_supabase_like_roles(admin_conn)
        with admin_conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    return db_name, _replace_db_name(admin_url, db_name)


def drop_disposable_database(admin_url: str, db_name: str) -> None:
    """Terminate sessions on ``db_name`` and drop it."""
    import psycopg
    from psycopg import sql

    _assert_disposable_postgres_url(admin_url)
    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (db_name,),
            )
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


@pytest.fixture()
def desk_pg_admin_url() -> str:
    url = os.getenv("DESK_TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip(
            "DESK_TEST_DATABASE_URL is not set; skipping PostgreSQL-backed desk tests "
            "(runs automatically in CI with postgres:16)."
        )
    return _assert_disposable_postgres_url(url)


@pytest.fixture()
def desk_pg_db(desk_pg_admin_url: str) -> Iterator[str]:
    """Disposable PostgreSQL database with the desk migration applied."""
    import psycopg

    db_name, db_url = create_disposable_database(desk_pg_admin_url)
    try:
        migration_paths = desk_migration_paths()
        assert migration_paths, f"Missing migration files in: {MIGRATIONS_DIR}"
        with psycopg.connect(db_url, autocommit=True) as conn:
            for path in migration_paths:
                conn.execute(path.read_text(encoding="utf-8"))
        yield db_url
    finally:
        drop_disposable_database(desk_pg_admin_url, db_name)
