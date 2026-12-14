"""Local regressions for pagination and the PostgreSQL test harness."""
from __future__ import annotations

import ast
from pathlib import Path
import uuid

import pytest
from psycopg import sql

from risk.desk.repository import DeskRepository, decode_cursor, encode_cursor
from tests.desk.test_persistence import _FakeResponse, _RecordingSession


def test_security_test_sql_formats_without_database() -> None:
    """Exercise SQL composition even when PostgreSQL integration tests skip."""
    path = Path(__file__).with_name("test_persistence.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    formatted = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "format" or not isinstance(node.func.value, ast.Call):
            continue
        constructor = node.func.value
        if ast.unparse(constructor.func) != "sql.SQL":
            continue
        template = ast.literal_eval(constructor.args[0])
        sql.SQL(template).format(*(sql.Identifier("test") for _ in node.args)).as_string()
        formatted += 1
    assert formatted > 0


def test_expected_database_errors_escape_transaction_context() -> None:
    """A swallowed error prevents psycopg from rolling back an aborted savepoint."""
    path = Path(__file__).with_name("test_persistence.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        if not any(ast.unparse(item.context_expr) == "conn.transaction()" for item in node.items):
            continue
        for statement in node.body:
            for nested in ast.walk(statement):
                if isinstance(nested, ast.Call) and ast.unparse(nested.func) == "pytest.raises":
                    violations.append(nested.lineno)
    assert not violations, f"pytest.raises must wrap conn.transaction(); lines: {violations}"


@pytest.mark.parametrize("limit", [1, 2])
def test_policy_items_cursor_keeps_versions_with_same_exchange_and_ticker(limit: int) -> None:
    ws_id = uuid.uuid4()
    rows = [
        {"exchange": exchange, "ticker": ticker, "policy_id": str(uuid.UUID(int=version))}
        for exchange, ticker, version in (
            ("HNX", "HBS", 1), ("HNX", "HBS", 2), ("HNX", "HBS", 3),
            ("HNX", "SHS", 1), ("HOSE", "AAA", 1),
        )
    ]
    session = _RecordingSession([
        _FakeResponse(200, rows[start:start + limit + 1])
        for start in range(0, len(rows), limit)
    ])
    repo = DeskRepository(
        supabase_url="https://example.supabase.co", service_key="sb_secret_example", session=session,
    )
    cursor = None
    received = []
    for start in range(0, len(rows), limit):
        page = repo.page("policy_items", ws_id, cursor=cursor, limit=limit)
        params = session.calls[-1]["params"]
        assert params["workspace_id"] == f"eq.{ws_id}"
        assert params["order"] == "exchange.asc,ticker.asc,policy_id.asc"
        if cursor is not None:
            previous = rows[start - 1]
            exchange, ticker, policy_id = (previous[key] for key in ("exchange", "ticker", "policy_id"))
            assert params["or"] == (
                f'(exchange.gt."{exchange}",'
                f'and(exchange.eq."{exchange}",ticker.gt."{ticker}"),'
                f'and(exchange.eq."{exchange}",ticker.eq."{ticker}",policy_id.gt."{policy_id}"))'
            )
        received.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is not None:
            assert decode_cursor(cursor) == page["items"][-1]
    assert received == rows
    assert cursor is None


def test_policy_items_reject_cursor_without_version_tiebreaker() -> None:
    session = _RecordingSession()
    repo = DeskRepository(
        supabase_url="https://example.supabase.co", service_key="sb_secret_example", session=session,
    )
    with pytest.raises(ValueError, match="policy_id"):
        repo.page("policy_items", uuid.uuid4(), cursor=encode_cursor({"exchange": "HNX", "ticker": "HBS"}))
    assert not session.calls


def test_repository_page_supports_in_list_filter_for_batch_detail() -> None:
    ws_id = uuid.uuid4()
    dec_a = str(uuid.uuid4())
    dec_b = str(uuid.uuid4())
    session = _RecordingSession([_FakeResponse(200, [{"id": dec_a}, {"id": dec_b}])])
    repo = DeskRepository(
        supabase_url="https://example.supabase.co", service_key="sb_secret_example", session=session,
    )
    page = repo.page("decisions", ws_id, filters={"id": [dec_a, dec_b]}, limit=10)
    assert len(page["items"]) == 2
    assert session.calls[-1]["params"]["id"] == f'in.("{dec_a}","{dec_b}")'
    with pytest.raises(ValueError, match="Empty filter list"):
        repo.page("decisions", ws_id, filters={"id": []}, limit=10)
