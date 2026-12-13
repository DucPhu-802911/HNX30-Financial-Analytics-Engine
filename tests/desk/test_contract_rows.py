"""Full database row shapes must survive repository reads and typed validation."""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

import pytest

from risk.desk.contracts import Batch, CallSnapshot, DeskJob, LoanBook, WorkspaceMember
from risk.desk.repository import DeskRepository
from tests.desk.test_persistence import _FakeResponse, _RecordingSession


def _row(table: str) -> dict:
    row = {"workspace_id": str(uuid.uuid4()), "created_at": "2026-12-14T00:17:00+07:00"}
    if table == "workspace_members":
        return {**row, "user_id": str(uuid.uuid4()), "role": "maker"}
    row["id"] = str(uuid.uuid4())
    if table == "batches":
        return {
            **row, "maker_id": str(uuid.uuid4()), "base_policy_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()), "revision": 1, "status": "draft",
            "checker_id": None, "checker_reason": None, "updated_at": row["created_at"],
            "submitted_at": None, "reviewed_at": None, "exported_at": None,
        }
    if table == "desk_jobs":
        return {
            **row, "kind": "refresh", "input_hash": "fixture-hash", "status": "queued",
            "attempts": 0, "payload": {"policy_id": str(uuid.uuid4())}, "last_error": None,
            "updated_at": row["created_at"],
        }
    row.update(as_of="2026-12-13", content_hash="fixture-hash")
    if table == "loan_books":
        return {**row, "source_kind": "synthetic", "seed": 42, "accounts": []}
    return {
        **row, "policy_id": str(uuid.uuid4()), "book_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()), "data_mode": "eod_close_proxy", "rows": [],
    }


ROW_CONTRACTS = [
    ("workspace_members", WorkspaceMember), ("batches", Batch), ("loan_books", LoanBook),
    ("call_snapshots", CallSnapshot), ("desk_jobs", DeskJob),
]


@pytest.mark.parametrize("table,model", ROW_CONTRACTS)
def test_repository_full_row_validates_as_contract(table, model) -> None:
    row = _row(table)
    session = _RecordingSession([_FakeResponse(200, [row])])
    repo = DeskRepository(
        supabase_url="https://example.supabase.co", service_key="sb_secret_example", session=session,
    )
    page = repo.page(table, uuid.UUID(row["workspace_id"]))
    entity = model.model_validate(page["items"][0])
    assert entity.created_at == datetime(2026, 12, 13, 17, 17, tzinfo=timezone.utc)
    assert entity.created_at.tzinfo == timezone.utc
    assert set(row) <= set(model.model_fields)
    with pytest.raises(ValueError, match="extra_forbidden"):
        model.model_validate({**row, "unexpected_column": True})


@pytest.mark.parametrize("field", ["updated_at", "submitted_at", "reviewed_at", "exported_at"])
def test_batch_lifecycle_timestamps_are_utc(field: str) -> None:
    row = _row("batches")
    row[field] = row["created_at"]
    entity = Batch.model_validate(row)
    assert getattr(entity, field).tzinfo == timezone.utc
    row[field] = "2026-12-14T00:17:00"
    with pytest.raises(ValueError, match="timezone"):
        Batch.model_validate(row)


@pytest.mark.parametrize("table,model", ROW_CONTRACTS)
def test_row_created_at_rejects_naive_timestamps(table, model) -> None:
    row = _row(table)
    row["created_at"] = "2026-12-14T00:17:00"
    with pytest.raises(ValueError, match="timezone"):
        model.model_validate(row)


def test_postgres_returned_rows_validate_as_contracts(desk_pg_db: str) -> None:
    """CI verifies actual RETURNING * columns, including database defaults."""
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    workspace_id, run_id, policy_id, book_id = (uuid.uuid4() for _ in range(4))
    with psycopg.connect(desk_pg_db, row_factory=dict_row) as conn:
        conn.execute(
            "INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)",
            (workspace_id,),
        )
        conn.execute(
            "INSERT INTO public.desk_runs "
            "(workspace_id, id, as_of, input_hash, data_mode, model_version, config_hash) "
            "VALUES (%s, %s, '2026-12-13', 'fixture', 'eod_close_proxy', 'fixture', 'fixture')",
            (workspace_id, run_id),
        )
        conn.execute(
            "INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind) "
            "VALUES (%s, %s, 1, '2026-12-13', 'bootstrap')",
            (workspace_id, policy_id),
        )
        for table, model in ROW_CONTRACTS:
            row = _row(table)
            row["workspace_id"] = workspace_id
            for field, value in (
                ("run_id", run_id), ("base_policy_id", policy_id),
                ("policy_id", policy_id), ("book_id", book_id),
            ):
                if field in row:
                    row[field] = value
            if table == "loan_books":
                row["id"] = book_id
            # Let PostgreSQL supply its timestamp defaults, then validate every column.
            row.pop("created_at")
            row.pop("updated_at", None)
            statement = sql.SQL("INSERT INTO public.{} ({}) VALUES ({}) RETURNING *").format(
                sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, row)),
                sql.SQL(", ").join(sql.Placeholder() for _ in row),
            )
            values = [Jsonb(value) if isinstance(value, (dict, list)) else value for value in row.values()]
            returned = conn.execute(statement, values).fetchone()
            entity = model.model_validate(returned)
            assert entity.workspace_id == workspace_id
            assert entity.created_at.tzinfo == timezone.utc
            assert set(returned) <= set(model.model_fields)
