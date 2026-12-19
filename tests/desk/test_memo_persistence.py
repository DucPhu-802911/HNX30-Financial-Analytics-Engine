"""Phase 4 Task 2 tests: daily memo schema, maker/checker lifecycle, immutability, rotation, and purge."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import threading
from typing import Any
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.desk.contracts import (
    AuditActorRole,
    DeskActor,
    MEMO_TRANSITIONS,
    Memo,
    MemoCitation,
    MemoGuardMeta,
    MemoRevision,
    MemoSection,
    MemoSourceKind,
    MemoStatus,
    TransitionCommand,
    TransitionKind,
    can_transition_memo,
)
from risk.desk.repository import (
    ALLOWED_RPCS,
    ALLOWED_TABLES,
    DeskRepository,
    DeskRepositoryError,
    decode_cursor,
)
from risk.desk.workflow import (
    DeskConflictError,
    DeskForbiddenError,
    DeskNotFoundError,
    DeskServiceUnavailableError,
    DeskValidationError,
    DeskWorkflow,
)
from tests.desk.conftest import SCHEMA_SQL_PATH, desk_migration_paths

MEMOS_MIGRATION_SQL_PATH = REPO_ROOT / "supabase" / "migrations" / "20261217_desk_memos.sql"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("No JSON body")
        return self._payload


class _RecordingSession:
    def __init__(self, responses: list[_FakeResponse] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def _next(self) -> _FakeResponse:
        return self._responses.pop(0) if self._responses else _FakeResponse(200, [])

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self._next()

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._next()


class _StubRpcRepo:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def rpc(self, name: str, params: dict[str, Any]) -> Any:
        self.calls.append((name, params))
        return self._handler(name, params)


def _sample_sections() -> list[dict[str, str]]:
    return [
        {
            "id": "market_overview",
            "title": "1. Bối cảnh & Biến động so với phiên trước",
            "body": "Phiên 2026-12-11 ghi nhận 1 đề xuất mới và 2 tài khoản cảnh báo sớm.",
        },
        {
            "id": "proposals_and_decisions",
            "title": "2. Đề xuất danh mục ký quỹ & Quyết định bàn rủi ro",
            "body": "Đề xuất giảm tỷ lệ mã AAA từ 40% xuống 20%.",
        },
        {
            "id": "early_warning_calls",
            "title": "3. Cảnh báo sớm tài khoản (Tổng hợp)",
            "body": "Tổng 2 tài khoản chạm ngưỡng gọi ký quỹ, thiếu hụt 0.05 tỷ VND.",
        },
        {
            "id": "disclosures_and_watch",
            "title": "4. Sự kiện công bố thông tin & Lưu ý giám sát",
            "body": "Chưa ghi nhận công bố thông tin bất thường mới sau 2026-12-10.",
        },
        {
            "id": "regulatory_basis",
            "title": "5. Cơ sở pháp lý & Trích dẫn quy định",
            "body": "Theo Điều 3 Quyết định 87/QĐ-UBCK về tiêu chuẩn chứng khoán ký quỹ [1].",
        },
    ]


def _sample_citations() -> list[dict[str, Any]]:
    return [
        {
            "ref": 1,
            "chunk_id": "qd87_2017_ubck:art3:0",
            "doc_id": "qd87_2017_ubck",
            "citation": "87/QĐ-UBCK Điều 3",
            "doc_title": "Quy chế hướng dẫn giao dịch ký quỹ chứng khoán",
            "doc_number": "87/QĐ-UBCK",
            "issuer": "UBCKNN",
            "url": "https://ssc.gov.vn/qd87",
            "accessed": "2026-12-15",
            "status_note": "Sửa đổi bởi 1205/QĐ-UBCK",
            "score": 0.91,
        }
    ]


def _sample_guard_meta(source: str = "deterministic_template") -> dict[str, Any]:
    return {
        "source": source,
        "guard_passed": True,
        "repaired": False,
        "rejected_numbers": [],
        "citation_errors": [],
        "missing_sections": [],
        "mode_used": "bm25",
    }


def _sample_markdown(sections: list[dict[str, str]]) -> str:
    return "\n\n".join(f"## {s['title']}\n\n{s['body']}" for s in sections)


# ---------------------------------------------------------------------------
# 1. Pure-Python contracts, repository, workflow & SQL parity tests
# ---------------------------------------------------------------------------
def test_memo_contracts_and_transitions() -> None:
    now = datetime(2026, 12, 15, 2, 0, 0, tzinfo=timezone.utc)
    ws_id = uuid.uuid4()
    memo_id = uuid.uuid4()
    run_id = uuid.uuid4()
    pol_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()

    sec = MemoSection(**_sample_sections()[0])
    cit = MemoCitation(**_sample_citations()[0])
    gm = MemoGuardMeta(**_sample_guard_meta())
    assert sec.id == "market_overview"
    assert cit.ref == 1
    assert gm.guard_passed is True

    # Valid memo model.
    memo = Memo(
        workspace_id=ws_id,
        id=memo_id,
        as_of=date(2026, 12, 11),
        run_id=run_id,
        policy_id=pol_id,
        revision=1,
        status=MemoStatus.DRAFT,
        source_kind=MemoSourceKind.DETERMINISTIC_TEMPLATE,
        title="Bản tin rủi ro ký quỹ 2026-12-11",
        sections=[MemoSection(**s) for s in _sample_sections()],
        rendered_markdown=_sample_markdown(_sample_sections()),
        citations=[cit],
        allowed_numbers=["2026", "12", "11", "40", "20", "87"],
        guard_meta=gm,
        prompt_hash="abc123def456",
        maker_id=maker_id,
        created_at=now,
        updated_at=now,
    )
    assert memo.status == MemoStatus.DRAFT
    assert memo.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE

    # Self-check rejected in Memo contract.
    with pytest.raises(ValueError, match="checker_id"):
        Memo(
            workspace_id=ws_id,
            id=memo_id,
            as_of=date(2026, 12, 11),
            run_id=run_id,
            policy_id=pol_id,
            revision=2,
            status=MemoStatus.APPROVED,
            source_kind=MemoSourceKind.MAKER_EDIT,
            title="Bản tin rủi ro ký quỹ 2026-12-11",
            sections=[sec],
            rendered_markdown="## 1\n\nBody",
            citations=[cit],
            allowed_numbers=["1"],
            guard_meta=gm,
            prompt_hash="abc123",
            maker_id=maker_id,
            checker_id=maker_id,
        )

    # Rejected memo requires non-whitespace checker_reason.
    with pytest.raises(ValueError, match="checker_reason"):
        Memo(
            workspace_id=ws_id,
            id=memo_id,
            as_of=date(2026, 12, 11),
            run_id=run_id,
            policy_id=pol_id,
            revision=2,
            status=MemoStatus.REJECTED,
            source_kind=MemoSourceKind.MAKER_EDIT,
            title="Bản tin rủi ro ký quỹ 2026-12-11",
            sections=[sec],
            rendered_markdown="## 1\n\nBody",
            citations=[cit],
            allowed_numbers=["1"],
            guard_meta=gm,
            prompt_hash="abc123",
            maker_id=maker_id,
            checker_id=checker_id,
            checker_reason="   ",
        )

    # Naive datetime rejected on MemoRevision.
    with pytest.raises(ValueError, match="timezone"):
        MemoRevision(
            workspace_id=ws_id,
            id=uuid.uuid4(),
            memo_id=memo_id,
            revision=1,
            editor_id=maker_id,
            editor_role=AuditActorRole.MAKER,
            source_kind=MemoSourceKind.MAKER_EDIT,
            sections=[sec],
            rendered_markdown="## 1\n\nBody",
            citations=[cit],
            guard_meta=gm,
            created_at=datetime(2026, 12, 15, 2, 0, 0),
        )

    # Memo state transitions.
    assert set(MEMO_TRANSITIONS.keys()) == set(MemoStatus)
    assert can_transition_memo(MemoStatus.DRAFT, MemoStatus.DRAFT)
    assert can_transition_memo(MemoStatus.DRAFT, MemoStatus.SUBMITTED)
    assert can_transition_memo(MemoStatus.DRAFT, MemoStatus.SUPERSEDED)
    assert can_transition_memo(MemoStatus.SUBMITTED, MemoStatus.APPROVED)
    assert can_transition_memo(MemoStatus.SUBMITTED, MemoStatus.REJECTED)
    assert can_transition_memo(MemoStatus.REJECTED, MemoStatus.DRAFT)
    assert can_transition_memo(MemoStatus.REJECTED, MemoStatus.SUBMITTED)
    assert not can_transition_memo(MemoStatus.DRAFT, MemoStatus.APPROVED)
    assert not can_transition_memo(MemoStatus.APPROVED, MemoStatus.DRAFT)
    assert not can_transition_memo(MemoStatus.SUPERSEDED, MemoStatus.SUBMITTED)

    # TransitionKind includes memo transitions and enforces entity_id + expected_revision.
    assert TransitionKind.EDIT_MEMO.value == "edit_memo"
    assert TransitionKind.SUBMIT_MEMO.value == "submit_memo"
    assert TransitionKind.REVIEW_MEMO.value == "review_memo"
    for kind in (TransitionKind.EDIT_MEMO, TransitionKind.SUBMIT_MEMO, TransitionKind.REVIEW_MEMO):
        with pytest.raises(ValueError, match="entity_id"):
            TransitionCommand(kind=kind, entity_id=None, expected_revision=1, idempotency_key=uuid.uuid4())
        with pytest.raises(ValueError, match="expected_revision"):
            TransitionCommand(kind=kind, entity_id=memo_id, expected_revision=None, idempotency_key=uuid.uuid4())


def test_memo_repository_allowlists_and_pagination() -> None:
    assert "memos" in ALLOWED_TABLES
    assert "memo_revisions" in ALLOWED_TABLES
    assert "desk_publish_memo" in ALLOWED_RPCS
    assert "desk_memo_transition" in ALLOWED_RPCS
    assert "desk_reject_memo_revision_mutation" not in ALLOWED_RPCS

    ws_id = uuid.uuid4()
    memo1 = {"workspace_id": str(ws_id), "id": str(uuid.uuid4()), "as_of": "2026-12-11", "revision": 2}
    memo2 = {"workspace_id": str(ws_id), "id": str(uuid.uuid4()), "as_of": "2026-12-10", "revision": 1}
    rev1 = {"workspace_id": str(ws_id), "id": str(uuid.uuid4()), "revision": 2}
    rev2 = {"workspace_id": str(ws_id), "id": str(uuid.uuid4()), "revision": 1}

    sess = _RecordingSession(
        [
            _FakeResponse(200, [memo1, memo2]),
            _FakeResponse(200, [rev1, rev2]),
            _FakeResponse(200, {"memo_id": memo1["id"], "created": True}),
        ]
    )
    repo = DeskRepository(
        supabase_url="https://example.supabase.co",
        service_key="sb_secret_example",
        session=sess,
    )

    memo_page = repo.page("memos", ws_id, cursor=None, limit=1)
    assert memo_page["items"] == [memo1]
    assert decode_cursor(memo_page["next_cursor"]) == {
        "as_of": "2026-12-11",
        "revision": 2,
        "id": memo1["id"],
    }
    assert sess.calls[0]["params"]["order"] == "as_of.desc,revision.desc,id.asc"

    rev_page = repo.page("memo_revisions", ws_id, cursor=None, limit=1)
    assert rev_page["items"] == [rev1]
    assert decode_cursor(rev_page["next_cursor"]) == {"revision": 2, "id": rev1["id"]}
    assert sess.calls[1]["params"]["order"] == "revision.desc,id.asc"

    pub_res = repo.rpc("desk_publish_memo", {"p_workspace_id": ws_id, "p_payload": {}})
    assert pub_res["created"] is True
    assert sess.calls[2]["url"] == "https://example.supabase.co/rest/v1/rpc/desk_publish_memo"


def test_memo_workflow_local_validation_and_error_mapping() -> None:
    ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    memo_id = uuid.uuid4()

    visitor = DeskActor(user_id=None, role="visitor", workspace_id=ws_id, authenticated=False)
    maker = DeskActor(user_id=maker_id, role="maker", workspace_id=ws_id, authenticated=True)
    checker = DeskActor(user_id=checker_id, role="checker", workspace_id=ws_id, authenticated=True)

    repo = _StubRpcRepo(
        lambda _name, params: {
            "workspace_id": str(ws_id),
            "kind": params["p_command"]["kind"],
            "status_code": 200,
            "replayed": False,
            "entity_type": "memo",
            "entity_id": str(memo_id),
            "entity": {"id": str(memo_id), "revision": 2, "status": "submitted"},
            "policy_version": None,
            "job_id": None,
            "audit_event_ids": [str(uuid.uuid4())],
            "request_id": str(params["p_request_id"]),
        }
    )
    wf = DeskWorkflow(repo)

    # Visitor blocked locally with 403.
    with pytest.raises(DeskForbiddenError) as exc_v:
        wf.memo_transition(
            visitor,
            TransitionCommand(
                kind=TransitionKind.SUBMIT_MEMO,
                entity_id=memo_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
            ),
        )
    assert exc_v.value.status_code == 403
    assert not repo.calls

    # Maker cannot review memo.
    with pytest.raises(DeskForbiddenError) as exc_mr:
        wf.memo_transition(
            maker,
            TransitionCommand(
                kind=TransitionKind.REVIEW_MEMO,
                entity_id=memo_id,
                expected_revision=2,
                idempotency_key=uuid.uuid4(),
                payload={"action": "approve"},
            ),
        )
    assert exc_mr.value.status_code == 403
    assert not repo.calls

    # Checker cannot edit or submit memo.
    for kind, payload in (
        (TransitionKind.EDIT_MEMO, {"sections": _sample_sections()}),
        (TransitionKind.SUBMIT_MEMO, {}),
    ):
        with pytest.raises(DeskForbiddenError) as exc_c:
            wf.memo_transition(
                checker,
                TransitionCommand(
                    kind=kind,
                    entity_id=memo_id,
                    expected_revision=1,
                    idempotency_key=uuid.uuid4(),
                    payload=payload,
                ),
            )
        assert exc_c.value.status_code == 403
    assert not repo.calls

    # Reject without non-whitespace reason fails fast with 422.
    with pytest.raises(DeskValidationError) as exc_rr:
        wf.memo_transition(
            checker,
            TransitionCommand(
                kind=TransitionKind.REVIEW_MEMO,
                entity_id=memo_id,
                expected_revision=2,
                idempotency_key=uuid.uuid4(),
                payload={"action": "reject", "reason": "   "},
            ),
        )
    assert exc_rr.value.status_code == 422
    assert not repo.calls

    # Empty sections in edit_memo fails fast with 422.
    with pytest.raises(DeskValidationError) as exc_es:
        wf.memo_transition(
            maker,
            TransitionCommand(
                kind=TransitionKind.EDIT_MEMO,
                entity_id=memo_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
                payload={"sections": []},
            ),
        )
    assert exc_es.value.status_code == 422
    assert not repo.calls

    # Review finding #4: edit_memo with guard_meta={} (missing required source) or unknown keys fails fast with 422.
    for bad_gm in ({}, {"source": "   "}, {"source": "maker_edit", "unknown_field": True}):
        with pytest.raises(DeskValidationError) as exc_gm:
            wf.memo_transition(
                maker,
                TransitionCommand(
                    kind=TransitionKind.EDIT_MEMO,
                    entity_id=memo_id,
                    expected_revision=1,
                    idempotency_key=uuid.uuid4(),
                    payload={"sections": _sample_sections(), "guard_meta": bad_gm},
                ),
            )
        assert exc_gm.value.status_code == 422
    assert not repo.calls

    # Valid edit_memo with minimal MemoGuardMeta normalizes defaults before dispatch.
    edit_ok = wf.memo_transition(
        maker,
        TransitionCommand(
            kind=TransitionKind.EDIT_MEMO,
            entity_id=memo_id,
            expected_revision=1,
            idempotency_key=uuid.uuid4(),
            payload={"sections": _sample_sections(), "guard_meta": {"source": "maker_edit"}},
        ),
    )
    assert edit_ok.kind == TransitionKind.EDIT_MEMO
    sent_gm = repo.calls[-1][1]["p_command"]["payload"]["guard_meta"]
    assert MemoGuardMeta.model_validate(sent_gm).source == "maker_edit"
    repo.calls.clear()

    # Review finding #2 (impl_6): title edits are rejected locally with 422 to preserve immutable title history.
    with pytest.raises(DeskValidationError) as exc_title:
        wf.memo_transition(
            maker,
            TransitionCommand(
                kind=TransitionKind.EDIT_MEMO,
                entity_id=memo_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
                payload={"sections": _sample_sections(), "title": "Tiêu đề bị thay đổi"},
            ),
        )
    assert exc_title.value.status_code == 422
    assert not repo.calls

    # Non-memo transition kind rejected on memo_transition.
    with pytest.raises(DeskValidationError):
        wf.memo_transition(
            maker,
            TransitionCommand(
                kind=TransitionKind.SUBMIT_BATCH,
                entity_id=memo_id,
                expected_revision=1,
                idempotency_key=uuid.uuid4(),
            ),
        )

    # Valid submit_memo dispatches to desk_memo_transition RPC.
    res = wf.memo_transition(
        maker,
        TransitionCommand(
            kind=TransitionKind.SUBMIT_MEMO,
            entity_id=memo_id,
            expected_revision=1,
            idempotency_key=uuid.uuid4(),
        ),
    )
    assert res.kind == TransitionKind.SUBMIT_MEMO
    assert res.entity_type == "memo"
    assert repo.calls[0][0] == "desk_memo_transition"

    # Error mapping from PostgREST SQLSTATEs.
    active_ws = uuid.uuid4()
    cases = [
        (DeskRepositoryError("[DESK_FORBIDDEN] self-check", status_code=400, code="42501"), DeskForbiddenError, 403),
        (DeskRepositoryError("[DESK_NOT_FOUND] missing", status_code=400, code="P0002"), DeskNotFoundError, 404),
        (
            DeskRepositoryError(
                "[DESK_CONFLICT] retired",
                status_code=400,
                code="55000",
                hint=f"active_workspace_id={active_ws}",
            ),
            DeskConflictError,
            409,
        ),
        (DeskRepositoryError("[DESK_VALIDATION] bad reason", status_code=400, code="22023"), DeskValidationError, 422),
        (DeskRepositoryError("timeout", status_code=503, code=None), DeskServiceUnavailableError, 503),
    ]
    for err, expected_cls, expected_status in cases:
        def _raise(_name: str, _params: dict[str, Any], _e=err) -> Any:
            raise _e

        wf_err = DeskWorkflow(_StubRpcRepo(_raise))
        with pytest.raises(expected_cls) as exc_map:
            wf_err.memo_transition(
                checker,
                TransitionCommand(
                    kind=TransitionKind.REVIEW_MEMO,
                    entity_id=memo_id,
                    expected_revision=2,
                    idempotency_key=uuid.uuid4(),
                    payload={"action": "approve"},
                ),
            )
        assert exc_map.value.status_code == expected_status
        if expected_cls is DeskConflictError:
            assert exc_map.value.active_workspace_id == str(active_ws)


def test_memo_migration_sql_parity_and_security() -> None:
    assert MEMOS_MIGRATION_SQL_PATH.is_file(), f"Missing {MEMOS_MIGRATION_SQL_PATH}"
    assert MEMOS_MIGRATION_SQL_PATH in desk_migration_paths()

    mig_text = MEMOS_MIGRATION_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    schema_text = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert mig_text in schema_text, "supabase/schema.sql must embed 20261217_desk_memos.sql verbatim"

    lower = re.sub(r"\s+", " ", mig_text.lower())
    for needle in (
        "create table if not exists public.memos",
        "create table if not exists public.memo_revisions",
        "uq_memos_active_workspace_as_of",
        "chk_memos_no_self_check",
        "trg_memo_revisions_immutable",
        "trg_memo_revisions_no_truncate",
        "alter table public.memos owner to desk_owner",
        "alter table public.memo_revisions owner to desk_owner",
        "alter table public.memos enable row level security",
        "alter table public.memo_revisions enable row level security",
        "create or replace function public.desk_publish_memo(",
        "create or replace function public.desk_memo_transition(",
        "create or replace function public.desk_rotate_demo(",
        "create or replace function public.desk_purge_retired_demo(",
        "memo_cloned_from_system",
        "delete from public.memo_revisions where workspace_id = v_ws.id",
        "delete from public.memos where workspace_id = v_ws.id",
        "grant execute on function public.desk_publish_memo(uuid, jsonb) to service_role",
        "grant execute on function public.desk_memo_transition(uuid, uuid, jsonb, uuid) to service_role",
    ):
        assert needle in lower, f"Missing expected SQL construct: {needle}"

    assert "current_setting(" not in lower
    assert "session_replication_role" not in lower
    assert "disable trigger" not in lower

    # Review finding #1: publish idempotency fingerprint must cover all persisted content fields.
    publish_fn = lower.split("create or replace function public.desk_publish_memo(")[1].split(
        "create or replace function public.desk_memo_transition("
    )[0]
    fingerprint_block = publish_fn.split("v_req_fingerprint := jsonb_build_object(")[1].split(");")[0]
    for field in (
        "'title'",
        "'sections'",
        "'rendered_markdown'",
        "'citations'",
        "'allowed_numbers'",
        "'guard_meta'",
        "'prompt_hash'",
        "'edit_note'",
        "'actor_role'",
    ):
        assert field in fingerprint_block, f"desk_publish_memo fingerprint missing {field}"

    # Review finding #2: superseding prior draft/rejected memos appends a memo_revisions row and memo_superseded audit event.
    assert "'action', 'memo_superseded'" in publish_fn
    assert "superseded_by_memo_id" in publish_fn
    assert "superseded by republished memo" in publish_fn

    # Review finding #1 (impl_4 + impl_7): review_memo checks immutable memo_revisions authorship,
    # blocking both maker revisions and initial human publishers (revision = 1) regardless of role.
    transition_fn = lower.split("create or replace function public.desk_memo_transition(")[1].split(
        "create or replace function public.desk_rotate_demo("
    )[0]
    review_block = transition_fn.split("if v_kind = 'review_memo' then")[1]
    assert "from public.memo_revisions" in review_block
    assert "mr.editor_id = p_actor_id" in review_block
    assert "mr.editor_role = 'maker'" in review_block
    assert "mr.revision = 1" in review_block
    assert "not in ('system', 'maintenance')" in review_block

    # Review finding #2 (impl_4): desk_publish_memo validates run.as_of and policy effective/approval dates <= memo as_of.
    assert "v_run.as_of > v_as_of" in publish_fn
    assert "v_policy.as_of > v_as_of" in publish_fn
    assert "v_policy_approved_date > v_as_of" in publish_fn

    # Review finding #3 (impl_4): desk_rotate_demo verifies cloned memo policy matches system current policy.
    rotate_fn = lower.split("create or replace function public.desk_rotate_demo(")[1].split(
        "create or replace function public.desk_purge_retired_demo("
    )[0]
    assert "policy_id = v_sys_policy.id" in rotate_fn
    assert "v_sys_memo.policy_id <> v_sys_policy.id" in rotate_fn

    # Review finding #4 (impl_4): SQL helper validates guard_meta compatibly with MemoGuardMeta in both RPCs.
    assert "create or replace function public.desk_validate_memo_guard_meta(" in lower
    assert "public.desk_validate_memo_guard_meta(" in publish_fn
    assert "public.desk_validate_memo_guard_meta(" in transition_fn
    assert "alter function public.desk_validate_memo_guard_meta(jsonb) owner to desk_owner" in lower
    assert "revoke all on function public.desk_validate_memo_guard_meta(jsonb)" in lower

    # Review finding #1 (impl_6): SQL helpers validate sections, citations, and allowed_numbers elements against Python contracts.
    for helper in (
        "desk_validate_memo_sections",
        "desk_validate_memo_citations",
        "desk_validate_memo_allowed_numbers",
    ):
        assert f"create or replace function public.{helper}(" in lower, helper
        assert f"public.{helper}(" in publish_fn, helper
        assert f"alter function public.{helper}(jsonb) owner to desk_owner" in lower, helper
        assert f"revoke all on function public.{helper}(jsonb)" in lower, helper
    assert "public.desk_validate_memo_sections(" in transition_fn

    # Review finding #2 (impl_6): edit_memo rejects title overwrites to preserve original published title.
    edit_block = transition_fn.split("if v_kind = 'edit_memo' then")[1].split(
        "if v_kind = 'submit_memo' then"
    )[0]
    assert "title is immutable" in edit_block
    assert "title = v_title" not in edit_block

    # Review finding (impl_8): whitespace-only (\n, \t, Unicode whitespace) required strings rejected consistently with Python strip().
    assert "create or replace function public.desk_strip_ws(p_text text)" in lower
    assert "alter function public.desk_strip_ws(text) owner to desk_owner" in lower
    assert "revoke all on function public.desk_strip_ws(text)" in lower
    assert "!~ '^[[:space:]]*$'" in lower
    for fn_body in (
        lower.split("create or replace function public.desk_validate_memo_guard_meta(")[1].split(
            "create or replace function public.desk_validate_memo_sections("
        )[0],
        lower.split("create or replace function public.desk_validate_memo_sections(")[1].split(
            "create or replace function public.desk_validate_memo_citations("
        )[0],
        lower.split("create or replace function public.desk_validate_memo_citations(")[1].split(
            "create or replace function public.desk_validate_memo_allowed_numbers("
        )[0],
        publish_fn,
        transition_fn,
    ):
        assert "public.desk_strip_ws(" in fn_body


# ---------------------------------------------------------------------------
# 2. PostgreSQL-backed helpers & lifecycle tests (CI with postgres:16)
# ---------------------------------------------------------------------------
def _seed_ws_for_memo(
    conn,
    ws_id: uuid.UUID,
    *,
    kind: str,
    generation: int,
    as_of: str = "2026-12-11",
    created_at: datetime | None = None,
    retired_at: datetime | None = None,
    maker_id: uuid.UUID | None = None,
    checker1_id: uuid.UUID | None = None,
    checker2_id: uuid.UUID | None = None,
) -> dict[str, uuid.UUID]:
    run_id = uuid.uuid4()
    pol_id = uuid.uuid4()
    created_ts = created_at or datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.workspaces (id, kind, generation, created_at, retired_at)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (ws_id, kind, generation, created_ts, retired_at),
        )
        if maker_id is not None:
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker')",
                (ws_id, maker_id),
            )
        if checker1_id is not None:
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'checker')",
                (ws_id, checker1_id),
            )
        if checker2_id is not None:
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'checker')",
                (ws_id, checker2_id),
            )
        cur.execute(
            """
            INSERT INTO public.desk_runs
                (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
            VALUES (%s, %s, %s, %s, '{}'::jsonb, 'full_market_live', 'v1', 'cfg-1')
            """,
            (ws_id, run_id, as_of, f"hash-{ws_id.hex[:8]}"),
        )
        cur.execute(
            """
            INSERT INTO public.policy_versions
                (workspace_id, id, version, as_of, approved_at, source_kind)
            VALUES (%s, %s, 1, %s, (%s || 'T00:00:00Z')::timestamptz, 'bootstrap')
            """,
            (ws_id, pol_id, as_of, as_of),
        )
        cur.execute(
            """
            INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
            VALUES (%s, %s, 'HOSE', 'AAA', 40.00)
            """,
            (ws_id, pol_id),
        )
        cur.execute(
            "UPDATE public.workspaces SET current_policy_id = %s, source_run_id = %s WHERE id = %s",
            (pol_id, run_id, ws_id),
        )
    return {"ws_id": ws_id, "run_id": run_id, "pol_id": pol_id}


def _publish_memo_payload(
    *,
    as_of: str = "2026-12-11",
    run_id: uuid.UUID,
    policy_id: uuid.UUID,
    source_kind: str = "deterministic_template",
    title: str = "Bản tin rủi ro ký quỹ 2026-12-11",
    prompt_hash: str = "hash-memo-v1",
) -> dict[str, Any]:
    sections = _sample_sections()
    return {
        "as_of": as_of,
        "run_id": str(run_id),
        "policy_id": str(policy_id),
        "source_kind": source_kind,
        "title": title,
        "sections": sections,
        "rendered_markdown": _sample_markdown(sections),
        "citations": _sample_citations(),
        "allowed_numbers": ["2026", "12", "11", "40", "20", "87", "0.05", "1", "2"],
        "guard_meta": _sample_guard_meta(source_kind),
        "prompt_hash": prompt_hash,
    }


def _call_publish_memo(conn, ws_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_publish_memo(%s, %s::jsonb)", (ws_id, json.dumps(payload)))
            return cur.fetchone()[0]


def _call_memo_transition(conn, ws_id: uuid.UUID, actor_id: uuid.UUID, command: dict[str, Any]) -> dict[str, Any]:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                "SELECT public.desk_memo_transition(%s, %s, %s::jsonb, %s)",
                (ws_id, actor_id, json.dumps(command), uuid.uuid4()),
            )
            return cur.fetchone()[0]


def test_memo_roles_revisions_audit_and_purge(desk_pg_db: str) -> None:
    """Review Focus #3: roles, self-check, immutability (55000), audit trail, demo rotation, and 7-day purge."""
    import psycopg
    from psycopg import errors

    rot_time = datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc)
    sys_ws = uuid.uuid4()
    demo_expired = uuid.uuid4()
    demo_active = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    outsider_id = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        sys_env = _seed_ws_for_memo(conn, sys_ws, kind="system", generation=1, as_of="2026-12-11")
        # Seed expired demo while briefly active so it gets a real published memo + revision, then retire >7d ago.
        exp_env = _seed_ws_for_memo(
            conn,
            demo_expired,
            kind="demo",
            generation=1,
            as_of="2026-12-05",
            created_at=datetime(2026, 12, 5, 17, 17, 0, tzinfo=timezone.utc),
            maker_id=maker_id,
            checker1_id=checker_id,
        )
        conn.commit()

        exp_pub = _call_publish_memo(
            conn,
            demo_expired,
            _publish_memo_payload(as_of="2026-12-05", run_id=exp_env["run_id"], policy_id=exp_env["pol_id"]),
        )
        assert exp_pub["created"] is True

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.workspaces SET retired_at = %s WHERE id = %s",
                (datetime(2026, 12, 6, 17, 16, 0, tzinfo=timezone.utc), demo_expired),
            )
        demo_env = _seed_ws_for_memo(
            conn,
            demo_active,
            kind="demo",
            generation=2,
            as_of="2026-12-11",
            created_at=datetime(2026, 12, 12, 17, 17, 0, tzinfo=timezone.utc),
            maker_id=maker_id,
            checker1_id=checker_id,
        )
        conn.commit()

        # 1. Publish deterministic memo to both system and active demo workspaces.
        sys_pub = _call_publish_memo(
            conn,
            sys_ws,
            _publish_memo_payload(run_id=sys_env["run_id"], policy_id=sys_env["pol_id"], prompt_hash="sys-h1"),
        )
        assert sys_pub["created"] is True
        assert sys_pub["status_code"] == 201
        sys_memo_id = uuid.UUID(sys_pub["memo_id"])

        demo_pub = _call_publish_memo(
            conn,
            demo_active,
            _publish_memo_payload(run_id=demo_env["run_id"], policy_id=demo_env["pol_id"], prompt_hash="demo-h1"),
        )
        assert demo_pub["created"] is True
        assert demo_pub["status_code"] == 201
        memo_id = uuid.UUID(demo_pub["memo_id"])

        # Re-publishing exact same payload is an idempotent replay (200).
        demo_pub_replay = _call_publish_memo(
            conn,
            demo_active,
            _publish_memo_payload(run_id=demo_env["run_id"], policy_id=demo_env["pol_id"], prompt_hash="demo-h1"),
        )
        assert demo_pub_replay["replayed"] is True
        assert demo_pub_replay["created"] is False
        assert demo_pub_replay["status_code"] == 200
        assert demo_pub_replay["memo_id"] == str(memo_id)

        # 2. Browser roles (anon/authenticated) denied SELECT/INSERT on memos & memo_revisions and RPC EXECUTE.
        for role in ("anon", "authenticated"):
            for tbl in ("memos", "memo_revisions"):
                with pytest.raises(errors.InsufficientPrivilege):
                    with conn.transaction():
                        with conn.cursor() as cur:
                            cur.execute(f"SET LOCAL ROLE {role}")
                            cur.execute(f"SELECT 1 FROM public.{tbl} LIMIT 1")
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL ROLE {role}")
                        cur.execute("SELECT public.desk_publish_memo(%s, '{}'::jsonb)", (demo_active,))
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL ROLE {role}")
                        cur.execute(
                            "SELECT public.desk_memo_transition(%s, %s, '{}'::jsonb, %s)",
                            (demo_active, maker_id, uuid.uuid4()),
                        )

        # 3. memo_revisions rejects UPDATE, DELETE, and TRUNCATE with SQLSTATE 55000 even for privileged role.
        for stmt in (
            ("UPDATE public.memo_revisions SET edit_note = 'tampered' WHERE workspace_id = %s", (demo_active,)),
            ("DELETE FROM public.memo_revisions WHERE workspace_id = %s", (demo_active,)),
            ("TRUNCATE public.memo_revisions", None),
        ):
            with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_imm:
                with conn.transaction():
                    with conn.cursor() as cur:
                        if stmt[1] is not None:
                            cur.execute(stmt[0], stmt[1])
                        else:
                            cur.execute(stmt[0])
            assert exc_imm.value.sqlstate == "55000"

        # 4. Visitor / non-member, system workspace, and wrong roles blocked with 42501.
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                demo_active,
                outsider_id,
                {
                    "kind": "submit_memo",
                    "entity_id": str(memo_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {},
                },
            )
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                sys_ws,
                maker_id,
                {
                    "kind": "submit_memo",
                    "entity_id": str(sys_memo_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {},
                },
            )
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                demo_active,
                checker_id,
                {
                    "kind": "submit_memo",
                    "entity_id": str(memo_id),
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {},
                },
            )

        # 5. Maker edits memo -> rev 2, source_kind = 'maker_edit'; EOD publish skips overwriting maker_edit demo memo.
        edited_sections = _sample_sections()
        edited_sections[0]["body"] = "Cập nhật bàn rủi ro: phiên 2026-12-11 ghi nhận 1 đề xuất cắt giảm AAA."
        edit_res = _call_memo_transition(
            conn,
            demo_active,
            maker_id,
            {
                "kind": "edit_memo",
                "entity_id": str(memo_id),
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {
                    "sections": edited_sections,
                    "rendered_markdown": _sample_markdown(edited_sections),
                    "edit_note": "bổ sung nhận định bàn rủi ro",
                },
            },
        )
        assert edit_res["status_code"] == 200
        assert edit_res["entity"]["revision"] == 2
        assert edit_res["entity"]["source_kind"] == "maker_edit"
        assert edit_res["entity"]["maker_id"] == str(maker_id)

        # Automated publish does NOT overwrite human-edited demo memo.
        skip_res = _call_publish_memo(
            conn,
            demo_active,
            _publish_memo_payload(run_id=demo_env["run_id"], policy_id=demo_env["pol_id"], prompt_hash="demo-h2"),
        )
        assert skip_res["skipped"] is True
        assert skip_res["memo_id"] == str(memo_id)
        assert skip_res["memo"]["revision"] == 2

        # 6. Maker submits -> rev 3, status = 'submitted'.
        sub_res = _call_memo_transition(
            conn,
            demo_active,
            maker_id,
            {
                "kind": "submit_memo",
                "entity_id": str(memo_id),
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        assert sub_res["entity"]["status"] == "submitted"
        assert sub_res["entity"]["revision"] == 3

        # Maker attempting review_memo is blocked with 42501.
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                demo_active,
                maker_id,
                {
                    "kind": "review_memo",
                    "entity_id": str(memo_id),
                    "expected_revision": 3,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )

        # Even if maker is temporarily promoted to checker, self-check is STILL blocked with 42501.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.workspace_members SET role = 'checker' WHERE workspace_id = %s AND user_id = %s",
                    (demo_active, maker_id),
                )
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                demo_active,
                maker_id,
                {
                    "kind": "review_memo",
                    "entity_id": str(memo_id),
                    "expected_revision": 3,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.workspace_members SET role = 'maker' WHERE workspace_id = %s AND user_id = %s",
                    (demo_active, maker_id),
                )

        # 7. Checker reject without reason fails with 22023; reject with reason succeeds -> rev 4.
        with pytest.raises(errors.InvalidParameterValue):
            _call_memo_transition(
                conn,
                demo_active,
                checker_id,
                {
                    "kind": "review_memo",
                    "entity_id": str(memo_id),
                    "expected_revision": 3,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "reject", "reason": "   "},
                },
            )

        rej_res = _call_memo_transition(
            conn,
            demo_active,
            checker_id,
            {
                "kind": "review_memo",
                "entity_id": str(memo_id),
                "expected_revision": 3,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "reject", "reason": "cần làm rõ số liệu cảnh báo"},
            },
        )
        assert rej_res["entity"]["status"] == "rejected"
        assert rej_res["entity"]["revision"] == 4
        assert rej_res["entity"]["checker_id"] == str(checker_id)
        assert rej_res["entity"]["checker_reason"] == "cần làm rõ số liệu cảnh báo"

        # 8. Maker re-submits rejected memo -> rev 5, checker approves -> rev 6.
        resub_res = _call_memo_transition(
            conn,
            demo_active,
            maker_id,
            {
                "kind": "submit_memo",
                "entity_id": str(memo_id),
                "expected_revision": 4,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        assert resub_res["entity"]["status"] == "submitted"
        assert resub_res["entity"]["revision"] == 5

        app_res = _call_memo_transition(
            conn,
            demo_active,
            checker_id,
            {
                "kind": "review_memo",
                "entity_id": str(memo_id),
                "expected_revision": 5,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve", "reason": "đạt yêu cầu"},
            },
        )
        assert app_res["entity"]["status"] == "approved"
        assert app_res["entity"]["revision"] == 6

        # Verify all 6 immutable revisions and all audit events were recorded.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT revision, editor_role FROM public.memo_revisions WHERE workspace_id = %s AND memo_id = %s ORDER BY revision ASC",
                (demo_active, memo_id),
            )
            assert cur.fetchall() == [
                (1, "system"),
                (2, "maker"),
                (3, "maker"),
                (4, "checker"),
                (5, "maker"),
                (6, "checker"),
            ]
            cur.execute(
                """
                SELECT action
                FROM public.audit_log
                WHERE workspace_id = %s AND entity_type = 'memo' AND entity_id = %s
                ORDER BY (after_state->>'revision')::int ASC, created_at ASC
                """,
                (demo_active, memo_id),
            )
            assert [r[0] for r in cur.fetchall()] == [
                "memo_published",
                "memo_edited",
                "memo_submitted",
                "memo_rejected",
                "memo_submitted",
                "memo_approved",
            ]

        # 9. desk_rotate_demo clones system memo with maintenance provenance + memo_cloned_from_system audit event.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT public.desk_rotate_demo(%s)", (rot_time,))
                new_demo_ws = cur.fetchone()[0]

        with conn.cursor() as cur:
            cur.execute(
                "SELECT as_of, revision, status, source_kind, maker_id, checker_id FROM public.memos WHERE workspace_id = %s",
                (new_demo_ws,),
            )
            cloned_memos = cur.fetchall()
            assert cloned_memos == [(date(2026, 12, 11), 1, "draft", "deterministic_template", None, None)]

            cur.execute(
                "SELECT revision, editor_role FROM public.memo_revisions WHERE workspace_id = %s",
                (new_demo_ws,),
            )
            assert cur.fetchall() == [(1, "maintenance")]

            cur.execute(
                "SELECT action, actor_role FROM public.audit_log WHERE workspace_id = %s AND action = 'memo_cloned_from_system'",
                (new_demo_ws,),
            )
            assert cur.fetchall() == [("memo_cloned_from_system", "maintenance")]

        # Retired demo_active rejects transitions with SQLSTATE 55000 + active_workspace_id hint.
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_ret:
            _call_memo_transition(
                conn,
                demo_active,
                maker_id,
                {
                    "kind": "submit_memo",
                    "entity_id": str(memo_id),
                    "expected_revision": 6,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {},
                },
            )
        assert exc_ret.value.sqlstate == "55000"
        assert f"active_workspace_id={new_demo_ws}" in (exc_ret.value.diag.message_hint or "")

        # 10. desk_purge_retired_demo deletes expired demo_expired memos + memo_revisions without FK errors.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT public.desk_purge_retired_demo(%s)", (rot_time,))
                assert cur.fetchone()[0] == 1

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.workspaces WHERE id = %s", (demo_expired,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM public.memos WHERE workspace_id = %s", (demo_expired,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM public.memo_revisions WHERE workspace_id = %s", (demo_expired,))
            assert cur.fetchone()[0] == 0
            # System and new active demo memos remain intact.
            cur.execute("SELECT count(*) FROM public.memos WHERE workspace_id = %s", (sys_ws,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM public.memos WHERE workspace_id = %s", (new_demo_ws,))
            assert cur.fetchone()[0] == 1


def test_memo_idempotency_and_concurrency(desk_pg_db: str) -> None:
    """Idempotency replay vs payload conflict (55000), stale revision (55000), and concurrent checker race."""
    import psycopg
    from psycopg import errors

    ws_id = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker1_id = uuid.uuid4()
    checker2_id = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        env = _seed_ws_for_memo(
            conn,
            ws_id,
            kind="demo",
            generation=1,
            maker_id=maker_id,
            checker1_id=checker1_id,
            checker2_id=checker2_id,
        )
        conn.commit()

        pub = _call_publish_memo(
            conn,
            ws_id,
            _publish_memo_payload(run_id=env["run_id"], policy_id=env["pol_id"]),
        )
        memo_id = pub["memo_id"]

        # Review finding #1: publish idempotency replay vs changed-content conflict (same prompt_hash, changed sections/citations).
        pub_key = str(uuid.uuid4())
        base_pub_payload = _publish_memo_payload(
            as_of="2026-12-12",
            run_id=env["run_id"],
            policy_id=env["pol_id"],
            prompt_hash="same-prompt-hash",
        )
        base_pub_payload["idempotency_key"] = pub_key
        pub_first = _call_publish_memo(conn, ws_id, base_pub_payload)
        assert pub_first["created"] is True
        assert pub_first["status_code"] == 201

        pub_replay = _call_publish_memo(conn, ws_id, base_pub_payload)
        assert pub_replay["replayed"] is True
        assert pub_replay["status_code"] == 200
        assert pub_replay["memo_id"] == pub_first["memo_id"]

        changed_sections_payload = dict(base_pub_payload)
        changed_sections = _sample_sections()
        changed_sections[0]["body"] = "Nội dung mục 1 đã thay đổi dù prompt_hash giữ nguyên."
        changed_sections_payload["sections"] = changed_sections
        changed_sections_payload["rendered_markdown"] = _sample_markdown(changed_sections)
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_pub_sec:
            _call_publish_memo(conn, ws_id, changed_sections_payload)
        assert exc_pub_sec.value.sqlstate == "55000"

        changed_citations_payload = dict(base_pub_payload)
        changed_citations = _sample_citations()
        changed_citations[0]["citation"] = "1205/QĐ-UBCK Điều 1"
        changed_citations_payload["citations"] = changed_citations
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_pub_cit:
            _call_publish_memo(conn, ws_id, changed_citations_payload)
        assert exc_pub_cit.value.sqlstate == "55000"

        # Review finding #2: republishing after an unedited memo is rejected records a revision and memo_superseded audit event.
        rej_memo_id = pub_first["memo_id"]
        _call_memo_transition(
            conn,
            ws_id,
            maker_id,
            {
                "kind": "submit_memo",
                "entity_id": rej_memo_id,
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        _call_memo_transition(
            conn,
            ws_id,
            checker1_id,
            {
                "kind": "review_memo",
                "entity_id": rej_memo_id,
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "reject", "reason": "cần tạo bản nháp mới"},
            },
        )
        repub_payload = _publish_memo_payload(
            as_of="2026-12-12",
            run_id=env["run_id"],
            policy_id=env["pol_id"],
            prompt_hash="republished-after-reject",
        )
        repub = _call_publish_memo(conn, ws_id, repub_payload)
        assert repub["created"] is True
        assert repub["memo_id"] != rej_memo_id

        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, revision FROM public.memos WHERE workspace_id = %s AND id = %s",
                (ws_id, uuid.UUID(rej_memo_id)),
            )
            assert cur.fetchone() == ("superseded", 4)
            cur.execute(
                """
                SELECT revision, edit_note
                FROM public.memo_revisions
                WHERE workspace_id = %s AND memo_id = %s
                ORDER BY revision DESC
                LIMIT 1
                """,
                (ws_id, uuid.UUID(rej_memo_id)),
            )
            sup_rev_num, sup_rev_note = cur.fetchone()
            assert sup_rev_num == 4
            assert repub["memo_id"] in (sup_rev_note or "")
            cur.execute(
                """
                SELECT action, before_state->>'status', after_state->>'status', after_state->>'superseded_by_memo_id'
                FROM public.audit_log
                WHERE workspace_id = %s AND entity_type = 'memo' AND entity_id = %s AND action = 'memo_superseded'
                """,
                (ws_id, uuid.UUID(rej_memo_id)),
            )
            assert cur.fetchall() == [("memo_superseded", "rejected", "superseded", repub["memo_id"])]
        conn.commit()

        # Submit with fixed idempotency key; replay returns 200 replayed=True without bumping revision again.
        sub_key = str(uuid.uuid4())
        sub_cmd = {
            "kind": "submit_memo",
            "entity_id": memo_id,
            "expected_revision": 1,
            "idempotency_key": sub_key,
            "payload": {},
        }
        first = _call_memo_transition(conn, ws_id, maker_id, sub_cmd)
        assert first["replayed"] is False
        assert first["entity"]["revision"] == 2
        assert first["entity"]["status"] == "submitted"

        replay = _call_memo_transition(conn, ws_id, maker_id, sub_cmd)
        assert replay["replayed"] is True
        assert replay["status_code"] == 200
        assert replay["entity"]["revision"] == 2

        # Reusing the same idempotency key with a different payload raises SQLSTATE 55000.
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_idem:
            _call_memo_transition(
                conn,
                ws_id,
                maker_id,
                {
                    "kind": "submit_memo",
                    "entity_id": memo_id,
                    "expected_revision": 2,
                    "idempotency_key": sub_key,
                    "payload": {},
                },
            )
        assert exc_idem.value.sqlstate == "55000"

        # Stale expected_revision raises SQLSTATE 55000.
        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_stale:
            _call_memo_transition(
                conn,
                ws_id,
                checker1_id,
                {
                    "kind": "review_memo",
                    "entity_id": memo_id,
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )
        assert exc_stale.value.sqlstate == "55000"
        conn.commit()

    # Two concurrent checkers racing on review_memo rev 2 -> exactly 1 succeeds, 1 conflicts (55000).
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, Any]] = []
    lock = threading.Lock()

    def _race_review(checker: uuid.UUID) -> None:
        with psycopg.connect(desk_pg_db, autocommit=False) as c:
            barrier.wait()
            try:
                res = _call_memo_transition(
                    c,
                    ws_id,
                    checker,
                    {
                        "kind": "review_memo",
                        "entity_id": memo_id,
                        "expected_revision": 2,
                        "idempotency_key": str(uuid.uuid4()),
                        "payload": {"action": "approve", "reason": "concurrent approval"},
                    },
                )
                with lock:
                    outcomes.append(("ok", res))
            except errors.ObjectNotInPrerequisiteState as exc:
                with lock:
                    outcomes.append(("conflict", exc.sqlstate))

    t1 = threading.Thread(target=_race_review, args=(checker1_id,))
    t2 = threading.Thread(target=_race_review, args=(checker2_id,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    ok_outcomes = [o for o in outcomes if o[0] == "ok"]
    conflict_outcomes = [o for o in outcomes if o[0] == "conflict"]
    assert len(ok_outcomes) == 1
    assert len(conflict_outcomes) == 1
    assert conflict_outcomes[0][1] == "55000"

    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.audit_log WHERE workspace_id = %s AND entity_id = %s AND action = 'memo_approved'",
                (ws_id, uuid.UUID(memo_id)),
            )
            assert cur.fetchone()[0] == 1


def test_memo_two_maker_authorship_causal_dates_policy_rotation_and_guard_meta(desk_pg_db: str) -> None:
    """Regressions for two-maker self-check, point-in-time dates, policy-mismatched rotation, and guard_meta."""
    import psycopg
    from psycopg import errors

    sys_ws = uuid.uuid4()
    demo_ws = uuid.uuid4()
    maker_a = uuid.uuid4()
    maker_b = uuid.uuid4()
    checker_c = uuid.uuid4()
    checker_d = uuid.uuid4()

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        sys_env = _seed_ws_for_memo(conn, sys_ws, kind="system", generation=1, as_of="2026-12-11")
        demo_env = _seed_ws_for_memo(
            conn,
            demo_ws,
            kind="demo",
            generation=1,
            as_of="2026-12-11",
            maker_id=maker_a,
            checker1_id=checker_c,
            checker2_id=checker_d,
        )
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'maker')",
                (demo_ws, maker_b),
            )
        conn.commit()

        # 1. Invalid guard_meta={}, citations=[{}], allowed_numbers=[40], or unknown section fields rejected with 22023.
        bad_pub = _publish_memo_payload(run_id=demo_env["run_id"], policy_id=demo_env["pol_id"])
        bad_pub["guard_meta"] = {}
        with pytest.raises(errors.InvalidParameterValue):
            _call_publish_memo(conn, demo_ws, bad_pub)

        for field_name, bad_value in (
            ("citations", [{}]),
            ("citations", [{"ref": 0, "chunk_id": "c1", "citation": "87/QĐ-UBCK"}]),
            ("citations", [{"ref": 1, "chunk_id": "c1", "citation": "87/QĐ-UBCK", "unknown_col": "x"}]),
            ("citations", [{"ref": 1, "chunk_id": "\n\t", "citation": "87/QĐ-UBCK"}]),
            ("citations", [{"ref": 1, "chunk_id": "c1", "citation": "\r\n\t"}]),
            ("allowed_numbers", [40]),
            ("allowed_numbers", ["40", None]),
            ("sections", [{"id": "s1", "title": "T1", "body": "B1", "unexpected": True}]),
            ("sections", [{"id": "s1", "title": "T1", "body": "\n\t"}]),
            ("sections", [{"id": "s1", "title": "\t\n", "body": "B1"}]),
            ("sections", [{"id": "\n\t", "title": "T1", "body": "B1"}]),
            ("title", "\n\t"),
            ("rendered_markdown", "\n\t"),
            ("prompt_hash", "\n\t"),
            ("guard_meta", {"source": "\n\t"}),
            ("guard_meta", {"source": "deterministic_template", "mode_used": "\n\t"}),
        ):
            bad_arr_pub = _publish_memo_payload(run_id=demo_env["run_id"], policy_id=demo_env["pol_id"])
            bad_arr_pub[field_name] = bad_value
            with pytest.raises(errors.InvalidParameterValue):
                _call_publish_memo(conn, demo_ws, bad_arr_pub)

        # 2. Future run / future policy effective date / future policy approval date rejected with 22023.
        future_run_id = uuid.uuid4()
        future_pol_eff_id = uuid.uuid4()
        future_pol_app_id = uuid.uuid4()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.desk_runs
                        (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                    VALUES (%s, %s, '2026-12-12', 'hash-future-run', '{}'::jsonb, 'full_market_live', 'v1', 'cfg-1')
                    """,
                    (demo_ws, future_run_id),
                )
                cur.execute(
                    """
                    INSERT INTO public.policy_versions
                        (workspace_id, id, version, as_of, approved_at, source_kind)
                    VALUES
                        (%s, %s, 2, '2026-12-12', '2026-12-12T00:00:00Z'::timestamptz, 'bootstrap'),
                        (%s, %s, 3, '2026-12-11', '2026-12-12T00:00:00Z'::timestamptz, 'bootstrap')
                    """,
                    (demo_ws, future_pol_eff_id, demo_ws, future_pol_app_id),
                )

        with pytest.raises(errors.InvalidParameterValue):
            _call_publish_memo(
                conn,
                demo_ws,
                _publish_memo_payload(as_of="2026-12-11", run_id=future_run_id, policy_id=demo_env["pol_id"]),
            )
        with pytest.raises(errors.InvalidParameterValue):
            _call_publish_memo(
                conn,
                demo_ws,
                _publish_memo_payload(as_of="2026-12-11", run_id=demo_env["run_id"], policy_id=future_pol_eff_id),
            )
        with pytest.raises(errors.InvalidParameterValue):
            _call_publish_memo(
                conn,
                demo_ws,
                _publish_memo_payload(as_of="2026-12-11", run_id=demo_env["run_id"], policy_id=future_pol_app_id),
            )

        # 3. Publish valid memo (without idempotency_key), validate against Memo contract, reject invalid guard_meta and title edit (22023).
        original_title = "Bản tin rủi ro ký quỹ gốc 2026-12-11"
        pub = _call_publish_memo(
            conn,
            demo_ws,
            _publish_memo_payload(
                as_of="2026-12-11",
                run_id=demo_env["run_id"],
                policy_id=demo_env["pol_id"],
                title=original_title,
            ),
        )
        memo_id = pub["memo_id"]
        assert Memo.model_validate(pub["memo"]).title == original_title

        with pytest.raises(errors.InvalidParameterValue):
            _call_memo_transition(
                conn,
                demo_ws,
                maker_a,
                {
                    "kind": "edit_memo",
                    "entity_id": memo_id,
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"sections": _sample_sections(), "guard_meta": {}},
                },
            )

        with pytest.raises(errors.InvalidParameterValue):
            _call_memo_transition(
                conn,
                demo_ws,
                maker_a,
                {
                    "kind": "edit_memo",
                    "entity_id": memo_id,
                    "expected_revision": 1,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"sections": _sample_sections(), "title": "Tiêu đề đã sửa"},
                },
            )

        # Whitespace-only (\n\t) section body or rendered_markdown is rejected at SQL boundary (22023).
        ws_sections = _sample_sections()
        ws_sections[0]["body"] = "\n\t"
        for bad_edit_payload in (
            {"sections": ws_sections},
            {"sections": _sample_sections(), "rendered_markdown": "\n\t"},
        ):
            with pytest.raises(errors.InvalidParameterValue):
                _call_memo_transition(
                    conn,
                    demo_ws,
                    maker_a,
                    {
                        "kind": "edit_memo",
                        "entity_id": memo_id,
                        "expected_revision": 1,
                        "idempotency_key": str(uuid.uuid4()),
                        "payload": bad_edit_payload,
                    },
                )

        with conn.cursor() as cur:
            cur.execute(
                "SELECT title, revision FROM public.memos WHERE workspace_id = %s AND id = %s",
                (demo_ws, uuid.UUID(memo_id)),
            )
            assert cur.fetchone() == (original_title, 1)
        conn.commit()

        # 4. Two-maker self-check regression: Maker A edits rev 2, Maker B submits rev 3, Maker A promoted to checker -> STILL blocked (42501).
        edited = _sample_sections()
        edited[0]["body"] = "Maker A chỉnh sửa nội dung bản tin phiên 2026-12-11."
        _call_memo_transition(
            conn,
            demo_ws,
            maker_a,
            {
                "kind": "edit_memo",
                "entity_id": memo_id,
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"sections": edited, "rendered_markdown": _sample_markdown(edited)},
            },
        )
        _call_memo_transition(
            conn,
            demo_ws,
            maker_b,
            {
                "kind": "submit_memo",
                "entity_id": memo_id,
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.workspace_members SET role = 'checker' WHERE workspace_id = %s AND user_id = %s",
                    (demo_ws, maker_a),
                )
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                demo_ws,
                maker_a,
                {
                    "kind": "review_memo",
                    "entity_id": memo_id,
                    "expected_revision": 3,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )
        # Independent Checker C can still approve cleanly.
        app = _call_memo_transition(
            conn,
            demo_ws,
            checker_c,
            {
                "kind": "review_memo",
                "entity_id": memo_id,
                "expected_revision": 3,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve"},
            },
        )
        assert app["entity"]["status"] == "approved"
        # Resulting guard_meta validates cleanly against MemoGuardMeta.
        assert MemoGuardMeta.model_validate(app["entity"]["guard_meta"]).source == "maker_edit"

        # 4b. Checker-publisher self-review regression (impl_7):
        # Checker C publishes a draft, Maker B submits it -> Checker C is STILL blocked from reviewing (42501),
        # while independent Checker D can reject and subsequently approve after Maker B re-submits.
        checker_pub_payload = _publish_memo_payload(
            as_of="2026-12-12",
            run_id=demo_env["run_id"],
            policy_id=demo_env["pol_id"],
            prompt_hash="checker-published-draft",
        )
        checker_pub_payload["actor_id"] = str(checker_c)
        checker_pub_payload["actor_role"] = "checker"
        checker_pub = _call_publish_memo(conn, demo_ws, checker_pub_payload)
        checker_memo_id = checker_pub["memo_id"]

        _call_memo_transition(
            conn,
            demo_ws,
            maker_b,
            {
                "kind": "submit_memo",
                "entity_id": checker_memo_id,
                "expected_revision": 1,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        with pytest.raises(errors.InsufficientPrivilege):
            _call_memo_transition(
                conn,
                demo_ws,
                checker_c,
                {
                    "kind": "review_memo",
                    "entity_id": checker_memo_id,
                    "expected_revision": 2,
                    "idempotency_key": str(uuid.uuid4()),
                    "payload": {"action": "approve"},
                },
            )
        # Independent Checker D rejects, Maker B re-submits, and Checker D approves on repeat review.
        _call_memo_transition(
            conn,
            demo_ws,
            checker_d,
            {
                "kind": "review_memo",
                "entity_id": checker_memo_id,
                "expected_revision": 2,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "reject", "reason": "cần xác nhận lại số liệu"},
            },
        )
        _call_memo_transition(
            conn,
            demo_ws,
            maker_b,
            {
                "kind": "submit_memo",
                "entity_id": checker_memo_id,
                "expected_revision": 3,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {},
            },
        )
        repeat_app = _call_memo_transition(
            conn,
            demo_ws,
            checker_d,
            {
                "kind": "review_memo",
                "entity_id": checker_memo_id,
                "expected_revision": 4,
                "idempotency_key": str(uuid.uuid4()),
                "payload": {"action": "approve", "reason": "đã xác nhận"},
            },
        )
        assert repeat_app["entity"]["status"] == "approved"
        assert repeat_app["entity"]["checker_id"] == str(checker_d)

        # 5. Rotation policy mismatch regression: system memo tied to P1 while current system policy is P2 -> rotation raises 55000.
        _call_publish_memo(
            conn,
            sys_ws,
            _publish_memo_payload(as_of="2026-12-11", run_id=sys_env["run_id"], policy_id=sys_env["pol_id"]),
        )
        sys_pol_p2 = uuid.uuid4()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.policy_versions
                        (workspace_id, id, version, parent_id, as_of, approved_at, source_kind)
                    VALUES (%s, %s, 2, %s, '2026-12-11', '2026-12-11T00:00:00Z'::timestamptz, 'bootstrap')
                    """,
                    (sys_ws, sys_pol_p2, sys_env["pol_id"]),
                )
                cur.execute(
                    "INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct) VALUES (%s, %s, 'HOSE', 'AAA', 30.00)",
                    (sys_ws, sys_pol_p2),
                )
                cur.execute(
                    "UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s",
                    (sys_pol_p2, sys_ws),
                )

        with pytest.raises(errors.ObjectNotInPrerequisiteState) as exc_rot:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT public.desk_rotate_demo(%s)",
                        (datetime(2026, 12, 13, 17, 17, 0, tzinfo=timezone.utc),),
                    )
        assert exc_rot.value.sqlstate == "55000"
