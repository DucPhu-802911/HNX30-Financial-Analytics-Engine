"""Transactional PostgREST repository for the Phase 3 Risk Desk workflow.

Design invariants:
- Allowlisted tables and allowlisted transactional RPCs only.
- Reads are always workspace-scoped and keyset-paginated (default 100, max 200).
- All state mutations execute via PostgreSQL ``SECURITY DEFINER`` RPCs; this class
  intentionally provides NO direct REST insert/upsert/update/delete methods.
- Reuses ``resolve_credentials`` and ``supabase_headers`` from
  ``databricks/sync_to_supabase.py`` (supporting both ``sb_secret_`` keys and
  legacy JWT service keys).
"""
from __future__ import annotations

import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Mapping
from uuid import UUID

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
_SYNC_MODULE_PATH = REPO_ROOT / "databricks" / "sync_to_supabase.py"


def _load_supabase_helpers() -> tuple[Callable[..., tuple[str, str]], Callable[[str], dict[str, str]]]:
    """Import ``resolve_credentials`` and ``supabase_headers`` without shadowing ``databricks.sdk``."""
    try:
        from databricks.sync_to_supabase import resolve_credentials, supabase_headers

        return resolve_credentials, supabase_headers
    except ImportError:
        spec = importlib.util.spec_from_file_location("_vn_sync_to_supabase", _SYNC_MODULE_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load Supabase helpers from {_SYNC_MODULE_PATH}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.resolve_credentials, mod.supabase_headers


resolve_credentials, supabase_headers = _load_supabase_helpers()

DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 200
DEFAULT_TIMEOUT_SECONDS = 15.0

# Keyset sort spec: table -> (workspace_column, ((order_col, direction), ...))
_TABLE_SPECS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "workspaces": ("id", (("generation", "desc"), ("id", "asc"))),
    "workspace_members": ("workspace_id", (("user_id", "asc"),)),
    "desk_runs": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
    "policy_versions": ("workspace_id", (("version", "desc"), ("id", "asc"))),
    "policy_items": ("workspace_id", (("exchange", "asc"), ("ticker", "asc"), ("policy_id", "asc"))),
    "proposals": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
    "decisions": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
    "batches": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
    "batch_items": ("workspace_id", (("batch_id", "asc"), ("proposal_id", "asc"))),
    "loan_books": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
    "call_snapshots": ("workspace_id", (("as_of", "desc"), ("id", "asc"))),
    "export_artifacts": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
    "exports": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
    "desk_jobs": ("workspace_id", (("created_at", "desc"), ("id", "asc"))),
    "audit_log": ("workspace_id", (("created_at", "desc"), ("event_id", "desc"))),
    "memos": ("workspace_id", (("as_of", "desc"), ("revision", "desc"), ("id", "asc"))),
    "memo_revisions": ("workspace_id", (("revision", "desc"), ("id", "asc"))),
}

ALLOWED_TABLES: frozenset[str] = frozenset(_TABLE_SPECS.keys())

# Only workflow/publishing RPCs granted to service_role belong here.
# Internal helpers (desk_append_audit, desk_reject_mutation, desk_ensure_audit_partition)
# and owner-only maintenance procedures (desk_rotate_demo, desk_purge_retired_demo) are excluded.
ALLOWED_RPCS: frozenset[str] = frozenset(
    {
        "desk_refresh_proposals",
        "desk_transition",
        "desk_read_calls",
        "desk_register_export",
        "desk_publish_run",
        "desk_claim_job",
        "desk_complete_job",
        "desk_check_rate_limit",
        "desk_publish_memo",
        "desk_memo_transition",
    }
)

_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class DeskRepositoryError(RuntimeError):
    """Structured PostgREST error that never exposes headers or credentials."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.hint = hint


def _serialize_json_value(value: Any) -> Any:
    """Recursively convert typed Python values to strict JSON (no NaN/Inf)."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("Non-finite float cannot be serialized to PostgreSQL RPC payload")
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite Decimal cannot be serialized to PostgreSQL RPC payload")
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _serialize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_json_value(v) for v in value]
    raise TypeError(f"Unsupported RPC parameter type: {type(value).__name__}")


def encode_cursor(values: Mapping[str, Any]) -> str:
    """Encode keyset cursor fields as opaque URL-safe base64 JSON."""
    raw = json.dumps(dict(values), separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> dict[str, Any]:
    """Decode an opaque cursor produced by ``encode_cursor``."""
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("Cursor must be a non-empty string")
    padding = "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode((cursor + padding).encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Malformed pagination cursor") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("Malformed pagination cursor payload")
    return parsed


def _quote_postgrest_value(value: Any) -> str:
    """Format a scalar cursor value safely for PostgREST ``or=(...)`` filters."""
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_keyset_or_filter(
    order_spec: tuple[tuple[str, str], ...],
    cursor_values: Mapping[str, Any],
) -> tuple[str, str]:
    """Build a lexicographic PostgREST filter using every deterministic sort key."""
    for col, _direction in order_spec:
        if col not in cursor_values:
            raise ValueError(f"Cursor missing expected key {col!r}")
    if len(order_spec) == 1:
        col, direction = order_spec[0]
        op = "lt" if direction == "desc" else "gt"
        return col, f"{op}.{cursor_values[col]}"

    branches = []
    equal_prefix = []
    for col, direction in order_spec:
        op = "lt" if direction == "desc" else "gt"
        value = _quote_postgrest_value(cursor_values[col])
        comparison = f"{col}.{op}.{value}"
        branches.append(
            f"and({','.join([*equal_prefix, comparison])})" if equal_prefix else comparison
        )
        equal_prefix.append(f"{col}.eq.{value}")
    return "or", f"({','.join(branches)})"


class DeskRepository:
    """Bounded read + transactional RPC gateway over Supabase PostgREST."""

    def __init__(
        self,
        *,
        supabase_url: str | None = None,
        service_key: str | None = None,
        secret_scope: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        session: Any | None = None,
    ) -> None:
        if supabase_url is None or service_key is None:
            resolved_url, resolved_key = resolve_credentials(secret_scope=secret_scope)
            supabase_url = supabase_url if supabase_url is not None else resolved_url
            service_key = service_key if service_key is not None else resolved_key
        self._url = (supabase_url or "").strip().rstrip("/")
        self._service_key = (service_key or "").strip()
        if not self._url or not self._service_key:
            raise EnvironmentError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for DeskRepository."
            )
        self._timeout = float(timeout)
        self._session = session if session is not None else requests.Session()

    def _headers(self) -> dict[str, str]:
        """Build PostgREST headers via shared helper (supports both ``sb_secret_`` and JWT keys)."""
        headers = dict(supabase_headers(self._service_key))
        # Strip upsert Prefer header from sync_to_supabase; desk repository only reads or calls RPCs.
        headers.pop("Prefer", None)
        return headers

    def _raise_for_status(self, resp: Any, target: str) -> None:
        if resp.status_code < 300:
            return
        code: str | None = None
        hint: str | None = None
        try:
            body = resp.json()
            if isinstance(body, dict):
                code = body.get("code")
                hint = body.get("hint")
                msg = body.get("message") or str(body)
            else:
                msg = str(body)
        except ValueError:
            msg = (getattr(resp, "text", "") or "")[:300]
        detail = f"{code}: {msg}".strip(": ") if code else msg
        if hint:
            detail = f"{detail} ({hint})"
        raise DeskRepositoryError(
            f"Supabase desk call to {target} failed (HTTP {resp.status_code}) - {detail}",
            status_code=int(resp.status_code),
            code=code,
            hint=hint,
        )

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        """Invoke an allowlisted transactional PostgreSQL RPC."""
        if name not in ALLOWED_RPCS:
            raise ValueError(f"RPC {name!r} is not allowlisted for DeskRepository")
        if not isinstance(params, Mapping):
            raise TypeError("RPC params must be a mapping")
        payload = _serialize_json_value(params)
        url = f"{self._url}/rest/v1/rpc/{name}"
        resp = self._session.post(url, headers=self._headers(), json=payload, timeout=self._timeout)
        self._raise_for_status(resp, f"rpc/{name}")
        if not getattr(resp, "text", ""):
            return None
        return resp.json()

    def page(
        self,
        table: str,
        workspace_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read a bounded, workspace-scoped page from an allowlisted desk table."""
        if table not in ALLOWED_TABLES:
            raise ValueError(f"Table {table!r} is not allowlisted for DeskRepository")
        ws_uuid = workspace_id if isinstance(workspace_id, UUID) else UUID(str(workspace_id))
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_PAGE_LIMIT):
            raise ValueError(f"limit must be an integer between 1 and {MAX_PAGE_LIMIT}, got {limit!r}")

        ws_col, order_spec = _TABLE_SPECS[table]
        params: dict[str, str] = {
            ws_col: f"eq.{ws_uuid}",
            "order": ",".join(f"{col}.{direction}" for col, direction in order_spec),
            "limit": str(limit + 1),
        }

        if filters:
            for key, value in filters.items():
                if not isinstance(key, str) or not _IDENT_RE.match(key):
                    raise ValueError(f"Invalid filter column: {key!r}")
                if key == ws_col or key == "workspace_id":
                    raise ValueError("Cannot override workspace_id scope in filters")
                if isinstance(value, (list, tuple, set, frozenset)):
                    serialized_items = [_serialize_json_value(item) for item in value]
                    if not serialized_items:
                        raise ValueError(f"Empty filter list for column: {key!r}")
                    formatted = ",".join(_quote_postgrest_value(item) for item in serialized_items)
                    params[key] = f"in.({formatted})"
                else:
                    serialized = _serialize_json_value(value)
                    params[key] = "is.null" if serialized is None else f"eq.{serialized}"

        if cursor is not None:
            cursor_values = decode_cursor(cursor)
            param_key, param_val = _build_keyset_or_filter(order_spec, cursor_values)
            params[param_key] = param_val

        url = f"{self._url}/rest/v1/{table}"
        resp = self._session.get(url, headers=self._headers(), params=params, timeout=self._timeout)
        self._raise_for_status(resp, table)
        rows = resp.json()
        if not isinstance(rows, list):
            raise DeskRepositoryError(
                f"Expected JSON list from {table}, got {type(rows).__name__}",
                status_code=int(resp.status_code),
            )

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor: str | None = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_cursor({col: last[col] for col, _ in order_spec})

        return {
            "items": page_rows,
            "next_cursor": next_cursor,
            "limit": limit,
            "workspace_id": str(ws_uuid),
        }

    def get_active_demo_workspace(self) -> dict[str, Any] | None:
        """Read the single active public demo workspace row (never returns system workspaces)."""
        params = {
            "kind": "eq.demo",
            "retired_at": "is.null",
            "order": "generation.desc,id.asc",
            "limit": "1",
        }
        url = f"{self._url}/rest/v1/workspaces"
        resp = self._session.get(url, headers=self._headers(), params=params, timeout=self._timeout)
        self._raise_for_status(resp, "workspaces")
        rows = resp.json()
        if not isinstance(rows, list):
            raise DeskRepositoryError(
                f"Expected JSON list from workspaces, got {type(rows).__name__}",
                status_code=int(resp.status_code),
            )
        return rows[0] if rows else None

    def get_system_workspace(self) -> dict[str, Any] | None:
        """Read the single system workspace row (for trusted pipeline workers only)."""
        params = {
            "kind": "eq.system",
            "order": "generation.desc,id.asc",
            "limit": "1",
        }
        url = f"{self._url}/rest/v1/workspaces"
        resp = self._session.get(url, headers=self._headers(), params=params, timeout=self._timeout)
        self._raise_for_status(resp, "workspaces")
        rows = resp.json()
        if not isinstance(rows, list):
            raise DeskRepositoryError(
                f"Expected JSON list from workspaces, got {type(rows).__name__}",
                status_code=int(resp.status_code),
            )
        return rows[0] if rows else None

    def list_pending_jobs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Read queued (<3 attempts) or stale-running (>30 min, including abandoned 3rd attempts) desk jobs."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_PAGE_LIMIT):
            raise ValueError(f"limit must be an integer between 1 and {MAX_PAGE_LIMIT}, got {limit!r}")
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        params = {
            "or": f"(and(status.eq.queued,attempts.lt.3),and(status.eq.running,updated_at.lt.{stale_cutoff}))",
            "select": "*,workspaces!inner(retired_at)",
            "workspaces.retired_at": "is.null",
            "order": "created_at.asc,id.asc",
            "limit": str(limit),
        }
        url = f"{self._url}/rest/v1/desk_jobs"
        resp = self._session.get(url, headers=self._headers(), params=params, timeout=self._timeout)
        self._raise_for_status(resp, "desk_jobs")
        rows = resp.json()
        if not isinstance(rows, list):
            raise DeskRepositoryError(
                f"Expected JSON list from desk_jobs, got {type(rows).__name__}",
                status_code=int(resp.status_code),
            )
        cleaned: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                item = dict(row)
                item.pop("workspaces", None)
                cleaned.append(item)
            else:
                cleaned.append(row)
        return cleaned
