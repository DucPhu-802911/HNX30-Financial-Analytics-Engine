"""Maker/checker state machine client over the transactional ``desk_transition`` RPC (Phase 3 Task 4).

Design invariants:
- No ML/model imports or whole-book computation inside workflow request paths.
- Local fast-fail validation mirrors DB constraints, while PostgreSQL ``desk_transition``
  remains the authoritative transactional boundary (enforcing roles, revisions,
  regulatory locks, self-check prohibition, idempotency, and atomic audit insertion).
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import re
from typing import Any, Protocol
from uuid import UUID, uuid4

from risk.desk.contracts import (
    DeskActor,
    MemoGuardMeta,
    MemoSection,
    TransitionCommand,
    TransitionKind,
    TransitionResult,
    validate_ratio_pct,
)
from risk.desk.repository import DeskRepositoryError

_ACTIVE_WS_HINT_RE = re.compile(r"active_workspace_id=([0-9a-fA-F-]{36})")


class DeskWorkflowError(RuntimeError):
    """Structured workflow error mapped cleanly to HTTP responses without leaking internals."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int,
        code: str | None = None,
        active_workspace_id: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = int(status_code)
        self.code = code
        self.active_workspace_id = active_workspace_id


class DeskAuthError(DeskWorkflowError):
    def __init__(self, detail: str, *, code: str | None = "auth_error") -> None:
        super().__init__(detail, status_code=401, code=code)


class DeskForbiddenError(DeskWorkflowError):
    def __init__(self, detail: str, *, code: str | None = "42501") -> None:
        super().__init__(detail, status_code=403, code=code)


class DeskNotFoundError(DeskWorkflowError):
    def __init__(self, detail: str, *, code: str | None = "P0002") -> None:
        super().__init__(detail, status_code=404, code=code)


class DeskConflictError(DeskWorkflowError):
    def __init__(
        self,
        detail: str,
        *,
        code: str | None = "55000",
        active_workspace_id: str | None = None,
    ) -> None:
        super().__init__(detail, status_code=409, code=code, active_workspace_id=active_workspace_id)


class DeskValidationError(DeskWorkflowError):
    def __init__(self, detail: str, *, code: str | None = "22023") -> None:
        super().__init__(detail, status_code=422, code=code)


class DeskServiceUnavailableError(DeskWorkflowError):
    def __init__(self, detail: str, *, code: str | None = "service_unavailable") -> None:
        super().__init__(detail, status_code=503, code=code)


class DeskRpcRepository(Protocol):
    """Minimal protocol satisfied by ``DeskRepository`` and test doubles."""

    def rpc(self, name: str, params: dict[str, Any]) -> Any: ...


def _extract_active_workspace_id(hint: str | None, message: str) -> str | None:
    for text in (hint or "", message or ""):
        m = _ACTIVE_WS_HINT_RE.search(text)
        if m:
            return m.group(1)
    return None


def _clean_db_message(message: str) -> str:
    cleaned = re.sub(r"^.*\[DESK_[A-Z_]+\]\s*", "", message or "").strip()
    return cleaned or "Desk workflow request failed"


def map_repository_error(exc: DeskRepositoryError) -> DeskWorkflowError:
    """Translate a PostgREST/PostgreSQL ``DeskRepositoryError`` to a typed workflow error."""
    msg = str(exc)
    code = (exc.code or "").strip()
    hint = exc.hint
    detail = _clean_db_message(msg)
    active_ws = _extract_active_workspace_id(hint, msg)

    if code == "42501" or "[DESK_FORBIDDEN]" in msg or exc.status_code == 403:
        return DeskForbiddenError(detail, code=code or "42501")
    if code == "P0002" or "[DESK_NOT_FOUND]" in msg or exc.status_code == 404:
        return DeskNotFoundError(detail, code=code or "P0002")
    if code in {"55000", "40001", "23505"} or "[DESK_CONFLICT]" in msg or exc.status_code == 409:
        return DeskConflictError(detail, code=code or "55000", active_workspace_id=active_ws)
    if code in {"22023", "23514", "22P02"} or "[DESK_VALIDATION]" in msg or exc.status_code == 422:
        return DeskValidationError(detail, code=code or "22023")
    if exc.status_code >= 500:
        return DeskServiceUnavailableError("Desk persistence service unavailable", code=code or "503")
    return DeskValidationError(detail, code=code or str(exc.status_code))


def _validate_command_locally(actor: DeskActor, command: TransitionCommand) -> dict[str, Any]:
    """Enforce actor role and command payload invariants before dispatching to Postgres."""
    if not actor.authenticated or actor.user_id is None or actor.role == "visitor":
        raise DeskForbiddenError("Read-only visitor cannot perform workflow mutations")

    if command.kind in {
        TransitionKind.EDIT_MEMO,
        TransitionKind.SUBMIT_MEMO,
        TransitionKind.REVIEW_MEMO,
    }:
        raise DeskValidationError("Use memo_transition() for memo workflow transitions")

    if command.kind in {
        TransitionKind.DECIDE_PROPOSAL,
        TransitionKind.CREATE_BATCH,
        TransitionKind.SUBMIT_BATCH,
    }:
        if actor.role != "maker":
            raise DeskForbiddenError(f"Transition {command.kind.value} requires maker role")
    elif command.kind == TransitionKind.REVIEW_BATCH:
        if actor.role != "checker":
            raise DeskForbiddenError(f"Transition {command.kind.value} requires checker role")

    payload = dict(command.payload or {})

    if command.kind == TransitionKind.DECIDE_PROPOSAL:
        action = str(payload.get("action") or "").strip().lower()
        if action not in {"approve", "override"}:
            raise DeskValidationError("Decision action must be 'approve' or 'override'")
        payload["action"] = action
        reason_raw = payload.get("reason")
        if reason_raw is not None and not isinstance(reason_raw, str):
            raise DeskValidationError("Decision reason must be a string")
        cleaned_reason = reason_raw.strip() if isinstance(reason_raw, str) else None
        if action == "override":
            if not cleaned_reason:
                raise DeskValidationError("Override decisions require a non-whitespace reason")
            if payload.get("ratio_pct") is None:
                raise DeskValidationError("Override decisions require ratio_pct")
            try:
                ratio: Decimal = validate_ratio_pct(payload["ratio_pct"])
            except ValueError as exc:
                raise DeskValidationError(str(exc)) from exc
            payload["ratio_pct"] = f"{ratio:.2f}"
            payload["reason"] = cleaned_reason
        else:
            if payload.get("ratio_pct") is not None:
                try:
                    ratio = validate_ratio_pct(payload["ratio_pct"])
                except ValueError as exc:
                    raise DeskValidationError(str(exc)) from exc
                payload["ratio_pct"] = f"{ratio:.2f}"
            payload["reason"] = cleaned_reason or None

    elif command.kind == TransitionKind.CREATE_BATCH:
        dec_ids_raw = payload.get("decision_ids")
        if not isinstance(dec_ids_raw, (list, tuple)) or not dec_ids_raw:
            raise DeskValidationError("create_batch requires a non-empty list of decision_ids")
        norm_ids: list[str] = []
        seen: set[str] = set()
        for item in dec_ids_raw:
            try:
                uid = str(item if isinstance(item, UUID) else UUID(str(item)))
            except (ValueError, TypeError) as exc:
                raise DeskValidationError(f"Invalid decision_id UUID: {item!r}") from exc
            if uid in seen:
                raise DeskValidationError(f"Duplicate decision_id in create_batch: {uid}")
            seen.add(uid)
            norm_ids.append(uid)
        try:
            base_policy_id = str(
                payload["base_policy_id"]
                if isinstance(payload.get("base_policy_id"), UUID)
                else UUID(str(payload.get("base_policy_id")))
            )
            run_id = str(
                payload["run_id"]
                if isinstance(payload.get("run_id"), UUID)
                else UUID(str(payload.get("run_id")))
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise DeskValidationError("create_batch requires valid base_policy_id and run_id UUIDs") from exc
        payload = {
            "decision_ids": norm_ids,
            "base_policy_id": base_policy_id,
            "run_id": run_id,
        }

    elif command.kind == TransitionKind.SUBMIT_BATCH:
        payload = {}

    elif command.kind == TransitionKind.REVIEW_BATCH:
        action = str(payload.get("action") or "").strip().lower()
        if action not in {"approve", "reject"}:
            raise DeskValidationError("Review action must be 'approve' or 'reject'")
        reason_raw = payload.get("reason")
        if reason_raw is not None and not isinstance(reason_raw, str):
            raise DeskValidationError("Review reason must be a string")
        cleaned_reason = reason_raw.strip() if isinstance(reason_raw, str) else None
        payload = {"action": action, "reason": cleaned_reason or None}

    return payload


_MEMO_TRANSITION_KINDS: frozenset[TransitionKind] = frozenset(
    {
        TransitionKind.EDIT_MEMO,
        TransitionKind.SUBMIT_MEMO,
        TransitionKind.REVIEW_MEMO,
    }
)


def _validate_memo_command_locally(actor: DeskActor, command: TransitionCommand) -> dict[str, Any]:
    """Enforce actor role and memo command payload invariants before dispatching to Postgres."""
    if command.kind not in _MEMO_TRANSITION_KINDS:
        raise DeskValidationError(f"Transition {command.kind.value} is not a memo transition")

    if not actor.authenticated or actor.user_id is None or actor.role == "visitor":
        raise DeskForbiddenError("Read-only visitor cannot perform workflow mutations")

    if command.kind in {TransitionKind.EDIT_MEMO, TransitionKind.SUBMIT_MEMO}:
        if actor.role != "maker":
            raise DeskForbiddenError(f"Transition {command.kind.value} requires maker role")
    elif command.kind == TransitionKind.REVIEW_MEMO:
        if actor.role != "checker":
            raise DeskForbiddenError(f"Transition {command.kind.value} requires checker role")

    payload = dict(command.payload or {})

    if command.kind == TransitionKind.EDIT_MEMO:
        raw_sections = payload.get("sections")
        if not isinstance(raw_sections, (list, tuple)) or not raw_sections:
            raise DeskValidationError("edit_memo requires a non-empty list of sections")
        norm_sections: list[dict[str, str]] = []
        for item in raw_sections:
            try:
                sec = item if isinstance(item, MemoSection) else MemoSection.model_validate(item)
            except Exception as exc:  # noqa: BLE001
                raise DeskValidationError(f"Invalid memo section: {exc}") from exc
            norm_sections.append({"id": sec.id, "title": sec.title, "body": sec.body})

        out: dict[str, Any] = {"sections": norm_sections}

        if "rendered_markdown" in payload and payload["rendered_markdown"] is not None:
            if not isinstance(payload["rendered_markdown"], str) or not payload["rendered_markdown"].strip():
                raise DeskValidationError("rendered_markdown must be non-empty text")
            out["rendered_markdown"] = payload["rendered_markdown"].strip()
        else:
            out["rendered_markdown"] = "\n\n".join(
                f"## {sec['title']}\n\n{sec['body']}" for sec in norm_sections
            )

        if "title" in payload and payload["title"] is not None:
            if not isinstance(payload["title"], str) or not payload["title"].strip():
                raise DeskValidationError("title must be non-empty text")
            out["title"] = payload["title"].strip()

        if "guard_meta" in payload and payload["guard_meta"] is not None:
            try:
                gm = (
                    payload["guard_meta"]
                    if isinstance(payload["guard_meta"], MemoGuardMeta)
                    else MemoGuardMeta.model_validate(payload["guard_meta"])
                )
            except Exception as exc:  # noqa: BLE001
                raise DeskValidationError(f"Invalid guard_meta: {exc}") from exc
            out["guard_meta"] = gm.model_dump(mode="json")

        edit_note = payload.get("edit_note")
        if edit_note is not None:
            if not isinstance(edit_note, str):
                raise DeskValidationError("edit_note must be a string")
            out["edit_note"] = edit_note.strip() or None
        return out

    if command.kind == TransitionKind.SUBMIT_MEMO:
        note = payload.get("edit_note") if "edit_note" in payload else payload.get("note")
        if note is not None and not isinstance(note, str):
            raise DeskValidationError("edit_note must be a string")
        cleaned_note = note.strip() if isinstance(note, str) else None
        return {"edit_note": cleaned_note} if cleaned_note else {}

    # REVIEW_MEMO
    action = str(payload.get("action") or "").strip().lower()
    if action not in {"approve", "reject"}:
        raise DeskValidationError("Review action must be 'approve' or 'reject'")
    reason_raw = payload.get("reason")
    if reason_raw is not None and not isinstance(reason_raw, str):
        raise DeskValidationError("Review reason must be a string")
    cleaned_reason = reason_raw.strip() if isinstance(reason_raw, str) else None
    if action == "reject" and not cleaned_reason:
        raise DeskValidationError("Rejecting a memo requires a non-whitespace reason")
    return {"action": action, "reason": cleaned_reason or None}


class DeskWorkflow:
    """Thin transactional orchestrator delegating workflow mutations to PostgreSQL RPCs."""

    def __init__(self, repository: DeskRpcRepository) -> None:
        self._repo = repository

    def transition(
        self,
        actor: DeskActor,
        command: TransitionCommand,
        *,
        request_id: UUID | None = None,
    ) -> TransitionResult:
        """Execute a single atomic workflow transition via PostgreSQL ``desk_transition``."""
        normalized_payload = _validate_command_locally(actor, command)
        return self._dispatch_transition("desk_transition", actor, command, normalized_payload, request_id=request_id)

    def memo_transition(
        self,
        actor: DeskActor,
        command: TransitionCommand,
        *,
        request_id: UUID | None = None,
    ) -> TransitionResult:
        """Execute a single atomic memo transition via PostgreSQL ``desk_memo_transition``."""
        normalized_payload = _validate_memo_command_locally(actor, command)
        return self._dispatch_transition(
            "desk_memo_transition", actor, command, normalized_payload, request_id=request_id
        )

    def _dispatch_transition(
        self,
        rpc_name: str,
        actor: DeskActor,
        command: TransitionCommand,
        normalized_payload: dict[str, Any],
        *,
        request_id: UUID | None = None,
    ) -> TransitionResult:
        req_id = request_id or uuid4()

        rpc_command: dict[str, Any] = {
            "kind": command.kind.value,
            "entity_id": str(command.entity_id) if command.entity_id is not None else None,
            "expected_revision": command.expected_revision,
            "idempotency_key": str(command.idempotency_key),
            "payload": normalized_payload,
        }

        try:
            raw = self._repo.rpc(
                rpc_name,
                {
                    "p_workspace_id": actor.workspace_id,
                    "p_actor_id": actor.user_id,
                    "p_command": rpc_command,
                    "p_request_id": req_id,
                },
            )
        except DeskRepositoryError as exc:
            raise map_repository_error(exc) from exc
        except DeskWorkflowError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DeskServiceUnavailableError("Desk workflow persistence call failed") from exc

        if not isinstance(raw, Mapping):
            raise DeskServiceUnavailableError(f"Unexpected response payload from {rpc_name} RPC")

        return TransitionResult.model_validate(dict(raw))
