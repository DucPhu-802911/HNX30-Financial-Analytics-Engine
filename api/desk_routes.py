"""FastAPI routes for the Phase 3 Risk Desk maker/checker workflow (Task 4).

Design & security invariants:
- No ML model loading or whole-book recomputation inside HTTP requests (Render 512 MB RAM).
- All responses carry ``Cache-Control: no-store``.
- Bearer tokens come exclusively from ``Authorization: Bearer ...`` (never query strings).
- Mutations require ``Idempotency-Key: <UUID>`` and delegate atomically to ``DeskWorkflow``.
- Public demo readers/writers can never address ``system`` workspaces (403) or unknown
  arbitrary workspace IDs (404). Retired demo workspaces are read-only; writes return 409
  with ``active_workspace_id``.
- ``GET /calls`` returns HTTP 202 ``recomputing`` whenever no ``call_snapshots`` row matches
  the workspace's ``current_policy_id`` (never silently serves an older policy as current).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
import requests
import yaml

from api.desk_auth import get_demo_login_info, resolve_actor
from risk.desk.contracts import (
    CallPage,
    DeskActor,
    DeskJobStatus,
    ExportReceipt,
    ProposalStatus,
    TransitionCommand,
    TransitionKind,
    VISITOR_ACTOR_ID,
    validate_ratio_pct,
)
from risk.desk.export import (
    ALLOWED_EXPORT_FILENAMES,
    ExportVerificationError,
    decode_and_verify_artifact_file,
)
from risk.desk.repository import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    DeskRepository,
    DeskRepositoryError,
    decode_cursor,
    encode_cursor,
)
from risk.desk.workflow import (
    DeskConflictError,
    DeskForbiddenError,
    DeskNotFoundError,
    DeskServiceUnavailableError,
    DeskValidationError,
    DeskWorkflow,
    DeskWorkflowError,
    map_repository_error,
)

class DeskRoute(APIRoute):
    """Apply no-store to validation errors too; never expose transport internals."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                response = JSONResponse(status_code=422, content={"detail": [
                    {"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()
                ]})
            except (requests.RequestException, ValidationError):
                response = JSONResponse(status_code=503, content={"detail": "Desk service unavailable"})
            except HTTPException as exc:
                response = JSONResponse(status_code=exc.status_code, content={"detail": exc.detail},
                                        headers=exc.headers)
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


desk_router = APIRouter(prefix="/api/desk", tags=["desk"], route_class=DeskRoute)

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
_FORBIDDEN_TOKEN_QUERY_PARAMS = frozenset({"token", "access_token", "authorization", "jwt", "bearer"})
_MAX_POLICY_ITEM_PAGES = 25  # Bound complete policy reads using MAX_PAGE_LIMIT per request.
_MAX_BATCH_ITEM_PAGES = 5  # CreateBatchRequest caps batches at 500 items (<= 3 pages at MAX_PAGE_LIMIT).
_BATCH_DETAIL_ID_CHUNK = 100
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FIXED_REFRESH_WORKFLOW = "desk_refresh.yml"
_DESK_WORKFLOW_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "desk_workflow.yml"
_DISPATCH_TIMEOUT_SECONDS = 5.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@lru_cache(maxsize=1)
def _load_lifecycle_config() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "mutation_per_user_per_minute": 30,
        "visitor_export_per_minute": 10,
        "dispatch_min_interval_seconds": 600,
        "max_dispatches_per_workspace_per_day": 12,
        "refresh_workflow": _FIXED_REFRESH_WORKFLOW,
    }
    if not _DESK_WORKFLOW_CONFIG_PATH.is_file():
        return defaults
    try:
        raw = yaml.safe_load(_DESK_WORKFLOW_CONFIG_PATH.read_text(encoding="utf-8")) or {}
        section = raw.get("lifecycle") if isinstance(raw, dict) else None
        if isinstance(section, dict):
            merged = dict(defaults)
            merged.update(section)
            return merged
    except Exception:  # noqa: BLE001
        return defaults
    return defaults


def _repo_supports_rate_limits(repo: Any) -> bool:
    return bool(getattr(repo, "supports_rate_limits", isinstance(repo, DeskRepository)))


def _enforce_mutation_rate_limit(
    repo: Any,
    workspace_id: UUID,
    actor_id: UUID,
    *,
    limit: int | None = None,
) -> None:
    """Enforce per-actor mutation/export rate limit in Postgres (survives API restarts)."""
    if not _repo_supports_rate_limits(repo):
        return
    cfg = _load_lifecycle_config()
    resolved_limit = int(limit if limit is not None else cfg.get("mutation_per_user_per_minute", 30))
    try:
        result = repo.rpc(
            "desk_check_rate_limit",
            {
                "p_workspace_id": workspace_id,
                "p_actor_id": actor_id,
                "p_kind": "user_mutation_minute",
                "p_limit": resolved_limit,
                "p_min_interval_seconds": 0,
                "p_now": _utc_now(),
            },
        )
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
        return  # pragma: no cover

    if isinstance(result, dict) and result.get("allowed") is False:
        retry_after = max(1, int(result.get("retry_after_seconds") or 60))
        raise HTTPException(
            status_code=429,
            detail="Mutation rate limit exceeded; please retry shortly.",
            headers={**_NO_STORE_HEADERS, "Retry-After": str(retry_after)},
        )


def dispatch_desk_refresh(
    job_id: UUID,
    *,
    workspace_id: UUID | None = None,
    repo: Any | None = None,
    session: Any | None = None,
    now: datetime | None = None,
) -> bool:
    """Dispatch ONLY the committed ``job_id`` to the fixed ``desk_refresh.yml`` workflow.

    Returns ``True`` when GitHub Actions accepts the dispatch, or ``False`` when throttled,
    unconfigured, or unreachable. The job is already persisted in ``desk_jobs``, so returning
    ``False`` never loses work; the hourly recovery cron drains queued jobs.
    """
    job_uuid = job_id if isinstance(job_id, UUID) else UUID(str(job_id))
    token = (
        os.getenv("DESK_GITHUB_DISPATCH_TOKEN", "").strip()
        or os.getenv("GITHUB_DISPATCH_TOKEN", "").strip()
    )
    repo_slug = (
        os.getenv("DESK_GITHUB_REPOSITORY", "").strip()
        or os.getenv("GITHUB_REPOSITORY", "").strip()
    )
    ref = os.getenv("DESK_GITHUB_REF", "main").strip() or "main"
    if not token or not repo_slug or not _GITHUB_REPO_RE.fullmatch(repo_slug):
        return False

    cfg = _load_lifecycle_config()
    min_interval = int(cfg.get("dispatch_min_interval_seconds", 600))
    max_per_day = int(cfg.get("max_dispatches_per_workspace_per_day", 12))
    workflow_file = _FIXED_REFRESH_WORKFLOW

    if workspace_id is not None and repo is not None and _repo_supports_rate_limits(repo):
        try:
            quota = repo.rpc(
                "desk_check_rate_limit",
                {
                    "p_workspace_id": workspace_id,
                    "p_actor_id": None,
                    "p_kind": "workspace_dispatch",
                    "p_limit": max_per_day,
                    "p_min_interval_seconds": min_interval,
                    "p_now": now if now is not None else _utc_now(),
                },
            )
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(quota, dict) or quota.get("allowed") is not True:
            return False

    http = session if session is not None else requests.Session()
    url = f"https://api.github.com/repos/{repo_slug}/actions/workflows/{workflow_file}/dispatches"
    try:
        resp = http.post(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": ref, "inputs": {"job_id": str(job_uuid)}},
            timeout=_DISPATCH_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001
        return False
    return 200 <= int(getattr(resp, "status_code", 500)) < 300


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------
class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "override"]
    ratio_pct: Decimal | None = None
    reason: str | None = None
    expected_revision: int = Field(ge=1)

    @field_validator("ratio_pct", mode="before")
    @classmethod
    def _validate_ratio(cls, v: Any) -> Decimal | None:
        if v is None:
            return None
        return validate_ratio_pct(v)


class CreateBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_ids: list[UUID] = Field(min_length=1, max_length=500)
    base_policy_id: UUID
    run_id: UUID


class SubmitBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)


class ReviewBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "reject"]
    reason: str | None = None
    expected_revision: int = Field(ge=1)


class BatchExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_snapshot_id: UUID


class CallExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Repository & guard helpers (monkeypatch-friendly for unit tests)
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _default_repository() -> DeskRepository:
    return DeskRepository()


def get_desk_repository() -> Any:
    """Return the configured ``DeskRepository`` or raise 503 if Supabase is unconfigured."""
    try:
        return _default_repository()
    except EnvironmentError as exc:
        raise HTTPException(
            status_code=503,
            detail="Desk workflow service unavailable: Supabase credentials not configured.",
            headers=_NO_STORE_HEADERS,
        ) from exc


def _reject_query_tokens(request: Request) -> None:
    """Actively reject bearer tokens supplied in query parameters."""
    for key in request.query_params.keys():
        if key.strip().lower() in _FORBIDDEN_TOKEN_QUERY_PARAMS:
            raise HTTPException(
                status_code=401,
                detail="Authentication tokens must be sent in the Authorization header, never query strings.",
                headers=_NO_STORE_HEADERS,
            )


def _parse_idempotency_key(idempotency_key: str | None) -> UUID:
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=422,
            detail="Idempotency-Key header (UUID) is required for desk mutations.",
            headers=_NO_STORE_HEADERS,
        )
    try:
        return UUID(idempotency_key.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="Idempotency-Key header must be a valid UUID.",
            headers=_NO_STORE_HEADERS,
        ) from exc


def _raise_http(exc: DeskWorkflowError) -> None:
    if isinstance(exc, DeskConflictError) and exc.active_workspace_id:
        detail: Any = {
            "message": exc.detail,
            "code": exc.code,
            "active_workspace_id": exc.active_workspace_id,
        }
    else:
        detail = exc.detail
    raise HTTPException(status_code=exc.status_code, detail=detail, headers=_NO_STORE_HEADERS) from exc


def _load_accessible_workspace(repo: Any, workspace_id: UUID, *, for_write: bool = False) -> dict[str, Any]:
    """Validate that ``workspace_id`` exists, is not ``system``, and enforce retired write rules."""
    try:
        ws_page = repo.page("workspaces", workspace_id, cursor=None, limit=1)
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    items = ws_page.get("items") or []
    if not items:
        raise HTTPException(status_code=404, detail="Workspace not found.", headers=_NO_STORE_HEADERS)

    ws = items[0]
    if str(ws.get("kind") or "").lower() == "system":
        raise HTTPException(
            status_code=403,
            detail="System workspace is not accessible through the public desk API.",
            headers=_NO_STORE_HEADERS,
        )

    if for_write and ws.get("retired_at") is not None:
        active = repo.get_active_demo_workspace()
        active_id = str(active["id"]) if active and active.get("id") else None
        raise HTTPException(
            status_code=409,
            detail={
                "message": "This demo workspace generation has been retired and is read-only.",
                "code": "workspace_retired",
                "active_workspace_id": active_id,
            },
            headers=_NO_STORE_HEADERS,
        )
    return ws


def _resolve_actor_or_http(authorization: str | None, workspace_id: UUID, repo: Any) -> DeskActor:
    try:
        return resolve_actor(authorization, workspace_id, repo=repo)
    except DeskWorkflowError as exc:
        _raise_http(exc)
        raise  # pragma: no cover


def _require_mutation_context(
    request: Request,
    workspace_id: UUID,
    authorization: str | None,
    idempotency_key: str | None,
) -> tuple[Any, DeskActor, UUID]:
    """Validate token transport, workspace scope, caller authz, retired lock, and Idempotency-Key."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    ws = _load_accessible_workspace(repo, workspace_id, for_write=False)
    actor = _resolve_actor_or_http(authorization, workspace_id, repo)
    if not actor.authenticated or actor.user_id is None or actor.role == "visitor":
        raise HTTPException(
            status_code=403,
            detail="Read-only visitor cannot perform workflow mutations.",
            headers=_NO_STORE_HEADERS,
        )
    if ws.get("retired_at") is not None:
        active = repo.get_active_demo_workspace()
        active_id = str(active["id"]) if active and active.get("id") else None
        raise HTTPException(
            status_code=409,
            detail={
                "message": "This demo workspace generation has been retired and is read-only.",
                "code": "workspace_retired",
                "active_workspace_id": active_id,
            },
            headers=_NO_STORE_HEADERS,
        )
    idem_uuid = _parse_idempotency_key(idempotency_key)
    _enforce_mutation_rate_limit(repo, workspace_id, actor.user_id)
    return repo, actor, idem_uuid


def _json_response(content: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(content=content, status_code=status_code, headers=_NO_STORE_HEADERS)


# ---------------------------------------------------------------------------
# Session endpoint
# ---------------------------------------------------------------------------
@desk_router.get("/session")
def get_desk_session(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Return the active demo workspace metadata, caller role, and public demo login info."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    try:
        active_ws = repo.get_active_demo_workspace()
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    if not active_ws:
        raise HTTPException(
            status_code=503,
            detail="No active demo workspace is initialized.",
            headers=_NO_STORE_HEADERS,
        )

    ws_id = UUID(str(active_ws["id"]))
    actor = _resolve_actor_or_http(authorization, ws_id, repo)
    demo_login = get_demo_login_info()

    return _json_response(
        {
            "actor": {
                "user_id": str(actor.user_id) if actor.user_id else None,
                "email": actor.email,
                "authenticated": actor.authenticated,
            },
            "role": actor.role,
            "workspace_id": str(ws_id),
            "generation": active_ws.get("generation"),
            "current_policy_id": active_ws.get("current_policy_id"),
            "demo_login": demo_login.model_dump(mode="json"),
        }
    )


# ---------------------------------------------------------------------------
# Workspace read endpoints
# ---------------------------------------------------------------------------
@desk_router.get("/workspaces/{workspace_id}/proposals")
def list_proposals(
    request: Request,
    workspace_id: UUID,
    as_of: date | None = Query(default=None),
    status: ProposalStatus | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    filters: dict[str, Any] = {}
    if as_of is not None:
        filters["as_of"] = as_of
    if status is not None:
        filters["status"] = status.value

    try:
        page = repo.page(
            "proposals",
            workspace_id,
            cursor=cursor,
            limit=limit,
            filters=filters or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    return _json_response(page)


@desk_router.get("/workspaces/{workspace_id}/decisions")
def list_decisions(
    request: Request,
    workspace_id: UUID,
    proposal_id: UUID | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Return bounded paginated maker decisions for rehydrating current proposal decisions."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    filters: dict[str, Any] = {}
    if proposal_id is not None:
        filters["proposal_id"] = proposal_id

    try:
        page = repo.page(
            "decisions",
            workspace_id,
            cursor=cursor,
            limit=limit,
            filters=filters or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    return _json_response(page)


@desk_router.get("/workspaces/{workspace_id}/batches")
def list_batches(
    request: Request,
    workspace_id: UUID,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    try:
        page = repo.page("batches", workspace_id, cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    return _json_response(page)


def _load_rows_by_ids(
    repo: Any,
    table: str,
    workspace_id: UUID,
    ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Bounded chunked lookup of rows by primary key ``id`` within a single workspace."""
    unique_ids = list(dict.fromkeys(ids))
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(unique_ids), _BATCH_DETAIL_ID_CHUNK):
        chunk_ids = unique_ids[start : start + _BATCH_DETAIL_ID_CHUNK]
        try:
            page = repo.page(
                table,
                workspace_id,
                cursor=None,
                limit=max(len(chunk_ids), 1),
                filters={"id": chunk_ids},
            )
        except DeskRepositoryError as exc:
            _raise_http(map_repository_error(exc))
        for row in page.get("items") or []:
            row_id = str(row.get("id") or "")
            if row_id:
                found[row_id] = row
    return found


@desk_router.get("/workspaces/{workspace_id}/batches/{batch_id}")
def get_batch_detail(
    request: Request,
    workspace_id: UUID,
    batch_id: UUID,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Return a batch with its frozen batch_items, maker decisions, and proposal evidence."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    try:
        batch_page = repo.page(
            "batches",
            workspace_id,
            cursor=None,
            limit=1,
            filters={"id": batch_id},
        )
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))

    batches = batch_page.get("items") or []
    if not batches:
        raise HTTPException(status_code=404, detail="Batch not found.", headers=_NO_STORE_HEADERS)

    batch_items: list[dict[str, Any]] = []
    next_cursor: str | None = None
    for _ in range(_MAX_BATCH_ITEM_PAGES):
        try:
            chunk = repo.page(
                "batch_items",
                workspace_id,
                cursor=next_cursor,
                limit=MAX_PAGE_LIMIT,
                filters={"batch_id": batch_id},
            )
        except DeskRepositoryError as exc:
            _raise_http(map_repository_error(exc))
        batch_items.extend(chunk.get("items") or [])
        next_cursor = chunk.get("next_cursor")
        if next_cursor is None:
            break

    if next_cursor is not None:
        raise HTTPException(
            status_code=503,
            detail="Batch detail exceeds the read bound.",
            headers=_NO_STORE_HEADERS,
        )

    decision_ids = [str(bi["decision_id"]) for bi in batch_items if bi.get("decision_id")]
    proposal_ids = [str(bi["proposal_id"]) for bi in batch_items if bi.get("proposal_id")]
    decisions_by_id = _load_rows_by_ids(repo, "decisions", workspace_id, decision_ids) if decision_ids else {}
    proposals_by_id = _load_rows_by_ids(repo, "proposals", workspace_id, proposal_ids) if proposal_ids else {}

    detailed_items: list[dict[str, Any]] = []
    for bi in batch_items:
        prop_id = str(bi["proposal_id"])
        dec_id = str(bi["decision_id"])
        dec = decisions_by_id.get(dec_id)
        prop = proposals_by_id.get(prop_id)
        if dec is None or prop is None:
            raise HTTPException(
                status_code=503,
                detail="Batch detail references missing frozen decision or proposal record.",
                headers=_NO_STORE_HEADERS,
            )
        detailed_items.append(
            {
                "proposal_id": prop_id,
                "decision_id": dec_id,
                "decision": dec,
                "proposal": prop,
            }
        )

    detailed_items.sort(
        key=lambda item: (
            str(item["proposal"].get("exchange") or ""),
            str(item["proposal"].get("ticker") or ""),
            item["proposal_id"],
        )
    )
    return _json_response({"batch": batches[0], "items": detailed_items})


@desk_router.get("/workspaces/{workspace_id}/calls")
def get_calls(
    request: Request,
    workspace_id: UUID,
    as_of: date | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Return paginated early-warning call rows for the workspace's latest approved policy.

    Returns HTTP 202 with ``status="recomputing"`` until a ``call_snapshots`` row matching
    ``workspace.current_policy_id`` is available; never silently serves an older policy.
    """
    _reject_query_tokens(request)
    repo = get_desk_repository()
    ws = _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    try:
        cursor_values = decode_cursor(cursor) if cursor is not None else None
        if cursor_values is not None:
            UUID(str(cursor_values["snapshot_id"]))
            offset = cursor_values["offset"]
            if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2147483647:
                raise ValueError("Invalid call cursor offset")
        page = repo.rpc("desk_read_calls", {
            "p_workspace_id": workspace_id,
            "p_as_of": as_of,
            "p_cursor": cursor_values,
            "p_limit": limit,
        })
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Malformed pagination cursor.", headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    if page.get("next_cursor") is not None:
        page["next_cursor"] = encode_cursor(page["next_cursor"])
    payload = CallPage.model_validate(page).model_dump(mode="json")
    return _json_response(payload, status_code=202 if payload["status"] == "recomputing" else 200)


@desk_router.get("/workspaces/{workspace_id}/policies")
def list_policies(
    request: Request,
    workspace_id: UUID,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    try:
        page = repo.page("policy_versions", workspace_id, cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    return _json_response(page)


@desk_router.get("/workspaces/{workspace_id}/policies/{policy_id}")
def get_policy_snapshot(
    request: Request,
    workspace_id: UUID,
    policy_id: UUID,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    try:
        pol_page = repo.page(
            "policy_versions",
            workspace_id,
            cursor=None,
            limit=1,
            filters={"id": policy_id},
        )
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))

    versions = pol_page.get("items") or []
    if not versions:
        raise HTTPException(status_code=404, detail="Policy version not found.", headers=_NO_STORE_HEADERS)

    items: list[dict[str, Any]] = []
    next_cursor: str | None = None
    for _ in range(_MAX_POLICY_ITEM_PAGES):
        try:
            chunk = repo.page(
                "policy_items",
                workspace_id,
                cursor=next_cursor,
                limit=MAX_PAGE_LIMIT,
                filters={"policy_id": policy_id},
            )
        except DeskRepositoryError as exc:
            _raise_http(map_repository_error(exc))
        items.extend(chunk.get("items") or [])
        next_cursor = chunk.get("next_cursor")
        if next_cursor is None:
            break

    if next_cursor is not None:
        raise HTTPException(status_code=503, detail="Policy snapshot exceeds the read bound.", headers=_NO_STORE_HEADERS)
    return _json_response({"version": versions[0], "items": items})


@desk_router.get("/workspaces/{workspace_id}/audit")
def list_audit_events(
    request: Request,
    workspace_id: UUID,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    try:
        page = repo.page("audit_log", workspace_id, cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    return _json_response(page)


@desk_router.get("/workspaces/{workspace_id}/jobs")
def list_desk_jobs(
    request: Request,
    workspace_id: UUID,
    status: DeskJobStatus | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Expose bounded workspace background refresh queue status (queued, running, failed, paused)."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    filters: dict[str, Any] = {}
    if status is not None:
        filters["status"] = status.value

    try:
        page = repo.page("desk_jobs", workspace_id, cursor=cursor, limit=limit, filters=filters or None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=_NO_STORE_HEADERS) from exc
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    return _json_response(page)


# ---------------------------------------------------------------------------
# Workspace mutation endpoints (authenticated maker/checker + Idempotency-Key)
# ---------------------------------------------------------------------------
@desk_router.post("/workspaces/{workspace_id}/proposals/{proposal_id}/decisions")
def decide_proposal(
    request: Request,
    workspace_id: UUID,
    proposal_id: UUID,
    body: DecisionRequest,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    repo, actor, idem_uuid = _require_mutation_context(request, workspace_id, authorization, idempotency_key)

    cmd = TransitionCommand(
        kind=TransitionKind.DECIDE_PROPOSAL,
        entity_id=proposal_id,
        expected_revision=body.expected_revision,
        idempotency_key=idem_uuid,
        payload={
            "action": body.action,
            "ratio_pct": str(body.ratio_pct) if body.ratio_pct is not None else None,
            "reason": body.reason,
        },
    )
    try:
        result = DeskWorkflow(repo).transition(actor, cmd)
    except DeskWorkflowError as exc:
        _raise_http(exc)
    return _json_response(result.entity, status_code=200 if result.replayed else 201)


@desk_router.post("/workspaces/{workspace_id}/batches")
def create_batch(
    request: Request,
    workspace_id: UUID,
    body: CreateBatchRequest,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    repo, actor, idem_uuid = _require_mutation_context(request, workspace_id, authorization, idempotency_key)

    cmd = TransitionCommand(
        kind=TransitionKind.CREATE_BATCH,
        entity_id=None,
        expected_revision=None,
        idempotency_key=idem_uuid,
        payload={
            "decision_ids": [str(did) for did in body.decision_ids],
            "base_policy_id": str(body.base_policy_id),
            "run_id": str(body.run_id),
        },
    )
    try:
        result = DeskWorkflow(repo).transition(actor, cmd)
    except DeskWorkflowError as exc:
        _raise_http(exc)
    return _json_response(result.entity, status_code=200 if result.replayed else 201)


@desk_router.post("/workspaces/{workspace_id}/batches/{batch_id}/submit")
def submit_batch(
    request: Request,
    workspace_id: UUID,
    batch_id: UUID,
    body: SubmitBatchRequest,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    repo, actor, idem_uuid = _require_mutation_context(request, workspace_id, authorization, idempotency_key)

    cmd = TransitionCommand(
        kind=TransitionKind.SUBMIT_BATCH,
        entity_id=batch_id,
        expected_revision=body.expected_revision,
        idempotency_key=idem_uuid,
        payload={},
    )
    try:
        result = DeskWorkflow(repo).transition(actor, cmd)
    except DeskWorkflowError as exc:
        _raise_http(exc)
    return _json_response(result.entity, status_code=200)


@desk_router.post("/workspaces/{workspace_id}/batches/{batch_id}/review")
def review_batch(
    request: Request,
    workspace_id: UUID,
    batch_id: UUID,
    body: ReviewBatchRequest,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    repo, actor, idem_uuid = _require_mutation_context(request, workspace_id, authorization, idempotency_key)

    cmd = TransitionCommand(
        kind=TransitionKind.REVIEW_BATCH,
        entity_id=batch_id,
        expected_revision=body.expected_revision,
        idempotency_key=idem_uuid,
        payload={"action": body.action, "reason": body.reason},
    )
    try:
        result = DeskWorkflow(repo).transition(actor, cmd)
    except DeskWorkflowError as exc:
        _raise_http(exc)

    payload = dict(result.entity)
    if result.policy_version is not None:
        payload["policy_version"] = result.policy_version
    if result.job_id is not None:
        payload["job_id"] = str(result.job_id)
        if not result.replayed:
            dispatched = dispatch_desk_refresh(result.job_id, workspace_id=workspace_id, repo=repo)
            payload["dispatched"] = dispatched
            payload["dispatch_status"] = "dispatched" if dispatched else "queued"
    return _json_response(payload, status_code=200)


# ---------------------------------------------------------------------------
# Export registration & immutable artifact download endpoints (Task 5)
# ---------------------------------------------------------------------------
def _register_export_or_http(
    repo: Any,
    *,
    workspace_id: UUID,
    actor_id: UUID,
    batch_id: UUID | None,
    call_snapshot_id: UUID,
    idempotency_key: UUID,
) -> JSONResponse:
    try:
        raw = repo.rpc(
            "desk_register_export",
            {
                "p_workspace_id": workspace_id,
                "p_actor_id": actor_id,
                "p_batch_id": batch_id,
                "p_call_snapshot_id": call_snapshot_id,
                "p_idempotency_key": idempotency_key,
            },
        )
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    if not isinstance(raw, dict):
        raise HTTPException(
            status_code=503,
            detail="Unexpected response payload from desk_register_export RPC.",
            headers=_NO_STORE_HEADERS,
        )
    receipt = ExportReceipt.model_validate(raw)
    status_code = 200 if receipt.replayed else 201
    return _json_response(receipt.model_dump(mode="json"), status_code=status_code)


@desk_router.post("/workspaces/{workspace_id}/batches/{batch_id}/exports")
def export_approved_batch(
    request: Request,
    workspace_id: UUID,
    batch_id: UUID,
    body: BatchExportRequest,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """Register an approved-batch export (policy + matching calls + manifest); maker/checker only."""
    repo, actor, idem_uuid = _require_mutation_context(request, workspace_id, authorization, idempotency_key)
    assert actor.user_id is not None
    return _register_export_or_http(
        repo,
        workspace_id=workspace_id,
        actor_id=actor.user_id,
        batch_id=batch_id,
        call_snapshot_id=body.call_snapshot_id,
        idempotency_key=idem_uuid,
    )


@desk_router.post("/workspaces/{workspace_id}/calls/{snapshot_id}/exports")
def export_call_snapshot(
    request: Request,
    workspace_id: UUID,
    snapshot_id: UUID,
    _body: CallExportRequest = Body(default_factory=CallExportRequest),
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """Register an operational call-only export under the latest approved policy (visitor allowed)."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    ws = _load_accessible_workspace(repo, workspace_id, for_write=False)
    actor = _resolve_actor_or_http(authorization, workspace_id, repo)
    if ws.get("retired_at") is not None:
        active = repo.get_active_demo_workspace()
        active_id = str(active["id"]) if active and active.get("id") else None
        raise HTTPException(
            status_code=409,
            detail={
                "message": "This demo workspace generation has been retired and is read-only.",
                "code": "workspace_retired",
                "active_workspace_id": active_id,
            },
            headers=_NO_STORE_HEADERS,
        )
    idem_uuid = _parse_idempotency_key(idempotency_key)
    # Server always assigns the audit actor (visitor constant for anonymous downloads).
    audit_actor_id = actor.user_id if actor.user_id is not None else VISITOR_ACTOR_ID
    if actor.authenticated and actor.user_id is not None:
        _enforce_mutation_rate_limit(repo, workspace_id, actor.user_id)
    else:
        visitor_limit = int(_load_lifecycle_config().get("visitor_export_per_minute", 10))
        _enforce_mutation_rate_limit(repo, workspace_id, VISITOR_ACTOR_ID, limit=visitor_limit)
    return _register_export_or_http(
        repo,
        workspace_id=workspace_id,
        actor_id=audit_actor_id,
        batch_id=None,
        call_snapshot_id=snapshot_id,
        idempotency_key=idem_uuid,
    )


@desk_router.get("/workspaces/{workspace_id}/exports/{export_id}/files/{filename}")
def download_export_file(
    request: Request,
    workspace_id: UUID,
    export_id: UUID,
    filename: str,
    authorization: str | None = Header(default=None),
) -> Response:
    """Download one allowlisted immutable file from a registered export without recomputation."""
    _reject_query_tokens(request)
    repo = get_desk_repository()
    _load_accessible_workspace(repo, workspace_id, for_write=False)
    if authorization is not None:
        _resolve_actor_or_http(authorization, workspace_id, repo)

    if filename not in ALLOWED_EXPORT_FILENAMES:
        raise HTTPException(status_code=404, detail="Export file not found.", headers=_NO_STORE_HEADERS)

    try:
        exp_page = repo.page("exports", workspace_id, cursor=None, limit=1, filters={"id": export_id})
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    exp_items = exp_page.get("items") or []
    if not exp_items:
        raise HTTPException(status_code=404, detail="Export registration not found.", headers=_NO_STORE_HEADERS)

    artifact_id = UUID(str(exp_items[0]["artifact_id"]))
    try:
        art_page = repo.page("export_artifacts", workspace_id, cursor=None, limit=1, filters={"id": artifact_id})
    except DeskRepositoryError as exc:
        _raise_http(map_repository_error(exc))
    art_items = art_page.get("items") or []
    if not art_items:
        raise HTTPException(status_code=404, detail="Export artifact not found.", headers=_NO_STORE_HEADERS)

    artifact = art_items[0]
    try:
        raw_bytes, content_type = decode_and_verify_artifact_file(
            artifact.get("files") or {},
            artifact.get("manifest") or {},
            filename,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="File not found in export manifest.", headers=_NO_STORE_HEADERS) from exc
    except ExportVerificationError as exc:
        raise HTTPException(
            status_code=500,
            detail="Export artifact integrity verification failed.",
            headers=_NO_STORE_HEADERS,
        ) from exc

    manifest = artifact.get("manifest") or {}
    historical_flag = "true" if manifest.get("historical_policy") is True else "false"
    return Response(
        content=raw_bytes,
        media_type=content_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "X-Export-Sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "X-Export-Historical-Policy": historical_flag,
        },
    )
