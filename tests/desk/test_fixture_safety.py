"""Connection parsing regressions; these tests never contact PostgreSQL."""
from __future__ import annotations

import pytest
from psycopg.conninfo import conninfo_to_dict

from tests.desk.conftest import _assert_disposable_postgres_url, _replace_db_name


@pytest.fixture(autouse=True)
def clean_libpq_environment(monkeypatch) -> None:
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("url", [
    "postgresql://localhost/postgres?dbname=postgres",
    "postgresql://localhost/original?dbname=first&dbname=postgres",
    "postgresql://localhost/original?dbname=postgres&application_name=desk-test",
    "postgres://localhost/original?%64bname=postgres",
])
def test_disposable_database_overrides_query_dbname(url: str) -> None:
    original = conninfo_to_dict(url)
    rewritten = conninfo_to_dict(_replace_db_name(url, "desk_test_regression"))
    assert rewritten == {**original, "dbname": "desk_test_regression"}


@pytest.mark.parametrize("url", [
    "postgresql://localhost/postgres?host=db.example.supabase.co",
    "postgresql://localhost/postgres?host=aws-0.pooler.supabase.com",
    "postgresql://localhost/postgres?host=EXAMPLE.SUPABASE.NET.",
    "postgresql://localhost/postgres?host=localhost,db.example.supabase.co",
    "postgresql://localhost/postgres?%68ost=db.example.supabase.co",
    "postgresql://localhost/postgres?host=localhost&host=db.example.supabase.co",
])
def test_effective_supabase_host_is_rejected(url: str) -> None:
    with pytest.raises(RuntimeError, match="Supabase"):
        _assert_disposable_postgres_url(url)


def test_query_host_takes_precedence_over_authority() -> None:
    url = "postgresql://db.example.supabase.co/postgres?host=127.0.0.1"
    assert conninfo_to_dict(_assert_disposable_postgres_url(url))["host"] == "127.0.0.1"


@pytest.mark.parametrize("url", [
    "postgresql:///postgres",
    "postgresql://localhost/postgres?host=",
    "postgresql://localhost/postgres?host=localhost,",
    "postgresql://localhost/postgres?hostaddr=127.0.0.1",
    "postgresql://localhost/postgres?service=external",
    "postgresql://localhost/postgres?dbname=host%3Ddb.example.supabase.co",
    "postgresql://localhost/postgres?dbname=postgresql%3A%2F%2Fdb.example.supabase.co%2Fpostgres",
])
def test_indirect_connection_targets_are_rejected(url: str) -> None:
    with pytest.raises((ValueError, RuntimeError)):
        _assert_disposable_postgres_url(url)


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGSERVICE"])
def test_environment_cannot_redirect_validated_host(monkeypatch, name: str) -> None:
    monkeypatch.setenv(name, "external")
    with pytest.raises((ValueError, RuntimeError)):
        _assert_disposable_postgres_url("postgresql://localhost/postgres")


def test_explicit_host_overrides_environment(monkeypatch) -> None:
    monkeypatch.setenv("PGHOST", "db.example.supabase.co")
    url = "postgresql://localhost/postgres"
    assert conninfo_to_dict(_assert_disposable_postgres_url(url))["host"] == "localhost"
