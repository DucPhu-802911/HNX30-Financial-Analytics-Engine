"""Phase 4 Task 3 tests: grounded Vietnamese daily risk memo context, guard, and fallback."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
from typing import Any

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from rag.index import load_index
from rag.retriever import HybridRetriever
from risk.desk.contracts import (
    CallDataQuality,
    CallRow,
    CallStatus,
    MemoSection,
    MemoSourceKind,
)
from risk.desk.memo import (
    FIXED_MEMO_SECTIONS,
    InsufficientRegulatoryEvidence,
    MemoDraft,
    build_deterministic_memo,
    build_memo_context as _build_memo_context_strict,
    build_memo_llm_prompt,
    collect_memo_allowed_numbers,
    generate_daily_memo,
    validate_memo_output,
)
from risk.desk.proposals import load_desk_workflow_config


def build_memo_context(as_of, **kwargs):
    """Fixture wrapper: the sample call snapshots belong to the target session and the previous weekday.

    ``CallRow`` carries no date, so production callers must pass the snapshot dates; tests that
    exercise that validation call ``_build_memo_context_strict`` or pass the dates explicitly.
    """
    from risk.desk.memo import _previous_weekday, _to_date

    d = _to_date(as_of)
    kwargs.setdefault("call_rows_as_of", d)
    if kwargs.get("prev_call_rows") is not None:
        kwargs.setdefault("prev_call_rows_as_of", kwargs.get("prev_session_date") or _previous_weekday(d))
    return _build_memo_context_strict(as_of, **kwargs)


def _offline_retriever() -> HybridRetriever:
    """Committed RAG index in strict offline BM25 mode (no embedder, no network)."""
    return HybridRetriever(load_index(), embed_query=None)


def _sample_call_rows(count: int = 10) -> list[CallRow]:
    """Synthetic ACC_0001..ACC_0010 call rows with mixed OK, MARGIN_CALL, FORCE_SELL, DATA_MISSING."""
    rows: list[CallRow] = []
    for idx in range(1, count + 1):
        acc_id = f"ACC_{idx:04d}"
        if idx <= 2:
            rows.append(
                CallRow(
                    account_id=acc_id,
                    loan_vnd=5_000_000_000,
                    market_collateral_now_vnd=7_000_000_000,
                    approved_collateral_now_vnd=5_200_000_000,
                    approved_collateral_stress_vnd=4_600_000_000,
                    ltv_now=0.9615,
                    ltv_stress=1.0870,
                    market_ltv_now=0.7143,
                    market_ltv_stress=0.7692,
                    status_now=CallStatus.FORCE_SELL,
                    status_stress=CallStatus.FORCE_SELL,
                    shortfall_vnd=1_500_000_000,
                    newly_crossing=False,
                    zero_capacity=False,
                    data_quality=CallDataQuality.OK,
                )
            )
        elif idx <= 5:
            rows.append(
                CallRow(
                    account_id=acc_id,
                    loan_vnd=3_000_000_000,
                    market_collateral_now_vnd=6_000_000_000,
                    approved_collateral_now_vnd=4_500_000_000,
                    approved_collateral_stress_vnd=3_900_000_000,
                    ltv_now=0.6667,
                    ltv_stress=0.7692,
                    market_ltv_now=0.5000,
                    market_ltv_stress=0.5400,
                    status_now=CallStatus.OK,
                    status_stress=CallStatus.MARGIN_CALL,
                    shortfall_vnd=500_000_000,
                    newly_crossing=True,
                    zero_capacity=False,
                    data_quality=CallDataQuality.OK,
                )
            )
        elif idx == 6:
            rows.append(
                CallRow(
                    account_id=acc_id,
                    loan_vnd=1_000_000_000,
                    market_collateral_now_vnd=0,
                    approved_collateral_now_vnd=0,
                    approved_collateral_stress_vnd=0,
                    ltv_now=None,
                    ltv_stress=None,
                    market_ltv_now=None,
                    market_ltv_stress=None,
                    status_now=CallStatus.DATA_MISSING,
                    status_stress=CallStatus.DATA_MISSING,
                    shortfall_vnd=0,
                    newly_crossing=False,
                    zero_capacity=True,
                    data_quality=CallDataQuality.DATA_MISSING,
                    missing_tickers=["ZZZ"],
                )
            )
        else:
            rows.append(
                CallRow(
                    account_id=acc_id,
                    loan_vnd=2_000_000_000,
                    market_collateral_now_vnd=8_000_000_000,
                    approved_collateral_now_vnd=6_000_000_000,
                    approved_collateral_stress_vnd=5_500_000_000,
                    ltv_now=0.3333,
                    ltv_stress=0.3636,
                    market_ltv_now=0.2500,
                    market_ltv_stress=0.2700,
                    status_now=CallStatus.OK,
                    status_stress=CallStatus.OK,
                    shortfall_vnd=0,
                    newly_crossing=False,
                    zero_capacity=False,
                    data_quality=CallDataQuality.OK,
                )
            )
    return rows


def _sample_prev_call_rows() -> list[dict[str, Any]]:
    """Yesterday's snapshot with higher shortfall (7.0 bn VND vs today's 4.5 bn VND -> delta -2.5 bn VND)."""
    return [
        {
            "account_id": "ACC_0001",
            "status_now": "FORCE_SELL",
            "status_stress": "FORCE_SELL",
            "shortfall_vnd": 4_000_000_000,
            "newly_crossing": False,
            "zero_capacity": False,
            "data_quality": "OK",
        },
        {
            "account_id": "ACC_0002",
            "status_now": "MARGIN_CALL",
            "status_stress": "MARGIN_CALL",
            "shortfall_vnd": 3_000_000_000,
            "newly_crossing": True,
            "zero_capacity": False,
            "data_quality": "OK",
        },
        # Same unpriced account as today (ACC_0006): valuation coverage unchanged, so the delta is comparable.
        {
            "account_id": "ACC_0006",
            "status_now": "DATA_MISSING",
            "status_stress": "DATA_MISSING",
            "shortfall_vnd": 0,
            "newly_crossing": False,
            "zero_capacity": True,
            "data_quality": "DATA_MISSING",
        },
    ]


def _sample_proposals() -> list[dict[str, Any]]:
    return [
        {
            "ticker": "HBS",
            "exchange": "HNX",
            "as_of": "2026-12-11",
            "action": "remove",
            "status": "proposed",
            "current_ratio_pct": Decimal("30"),
            "proposed_ratio_pct": Decimal("0"),
            "p_ineligible_next": Decimal("0.91"),
            "reasons": [
                {
                    "code": "regulatory",
                    "category": "regulatory",
                    "detail": "Thuộc danh sách không đủ điều kiện giao dịch ký quỹ HNX",
                }
            ],
        },
        {
            "ticker": "AAA",
            "exchange": "HOSE",
            "as_of": "2026-12-11",
            "action": "cut_ratio",
            "status": "decided",
            "current_ratio_pct": Decimal("40"),
            "proposed_ratio_pct": Decimal("20"),
            "p_ineligible_next": Decimal("0.68"),
            "reasons": [{"code": "model_probability_cap", "detail": "Xác suất mô hình 0.68 >= 0.60"}],
        },
        {
            "ticker": "FPT",
            "exchange": "HOSE",
            "as_of": "2026-12-11",
            "action": "no_change",
            "status": "proposed",
            "current_ratio_pct": Decimal("50"),
            "proposed_ratio_pct": Decimal("50"),
            "p_ineligible_next": Decimal("0.04"),
            "reasons": [],
        },
    ]


def _sample_prev_proposals() -> list[dict[str, Any]]:
    return [
        {
            "ticker": "AAA",
            "exchange": "HOSE",
            "as_of": "2026-12-10",
            "action": "cut_ratio",
            "status": "proposed",
            "current_ratio_pct": Decimal("40"),
            "proposed_ratio_pct": Decimal("20"),
            "p_ineligible_next": Decimal("0.65"),
            "reasons": [],
        }
    ]


def _sample_decisions() -> list[dict[str, Any]]:
    return [
        {
            "action": "approve",
            "as_of": "2026-12-11",
            "ratio_pct": Decimal("20"),
            "reason": "Đồng ý hạ tỷ lệ theo mô hình",
        },
        {
            "action": "override",
            "as_of": "2026-12-11",
            "ratio_pct": Decimal("10"),
            "reason": "Siết chặt thêm do thanh khoản yếu",
        },
    ]


def _sample_disclosures() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "event_date": "2026-12-11",
                "ticker": "HBS",
                "exchange": "HNX",
                "event_type": "warning",
                "detail": "HBS: Chứng khoán bị đưa vào diện cảnh báo",
                "source_url": "https://hnx.vn/news/1",
                "fetched_at": "2026-12-11T08:00:00Z",
            },
            {
                "event_date": "2026-12-09",
                "ticker": "AAA",
                "exchange": "HOSE",
                "event_type": "late_filing",
                "detail": "AAA: Nhắc nhở chậm công bố thông tin BCTC",
                "source_url": "https://api.hsx.vn/n/api/v1/1/news/2",
                "fetched_at": "2026-12-09T08:00:00Z",
            },
        ]
    )


def _sample_official_lists() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "announce_date": "2026-10-05",
                "effective_date": "2026-10-05",
                "exchange": "HOSE",
                "ticker": "OLD1",
                "list_type": "full_list",
                "reason_code": "warning",
                "reason_text": "Chứng khoán thuộc diện bị cảnh báo",
                "source_url": "https://hsx.vn/list/q4",
                "fetched_at": "2026-12-11T08:00:00Z",
                "parse_method": "pdf_text",
            },
            {
                "announce_date": "2026-12-11",
                "effective_date": "2026-12-11",
                "exchange": "HNX",
                "ticker": "HBS",
                "list_type": "addition",
                "reason_code": "tax_violation",
                "reason_text": "Tổ chức niêm yết vi phạm pháp luật về thuế theo 1205/QĐ-UBCK",
                "source_url": "https://hnx.vn/list/adhoc",
                "fetched_at": "2026-12-11T08:00:00Z",
                "parse_method": "xlsx",
            },
        ]
    )


def test_memo_config_present_in_desk_workflow_yml() -> None:
    cfg = load_desk_workflow_config()
    assert "memo" in cfg
    memo_cfg = cfg["memo"]
    assert memo_cfg["language"] == "vi"
    assert memo_cfg["max_proposals_in_prompt"] == 15
    assert memo_cfg["max_disclosures_in_prompt"] == 15
    assert memo_cfg["max_reg_passages"] == 6
    assert memo_cfg["rag_mode"] == "hybrid"
    assert float(memo_cfg["llm_temperature"]) == pytest.approx(0.1)
    assert int(memo_cfg["llm_max_output_tokens"]) == 1800
    assert float(memo_cfg["llm_timeout_seconds"]) == pytest.approx(15.0)
    assert float(memo_cfg["llm_total_budget_seconds"]) == pytest.approx(35.0)
    assert memo_cfg["fixed_section_ids"] == [sec_id for sec_id, _ in FIXED_MEMO_SECTIONS]


def test_memo_prompt_never_contains_account_ids() -> None:
    """Review Focus 1: ACC_0001..ACC_0010 exist in call_rows yet never enter prompt_facts or LLM prompt."""
    call_rows = _sample_call_rows(10)
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=call_rows,
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    calls_summary = ctx.prompt_facts["early_warning"]
    assert calls_summary["total_accounts"] == 10
    assert calls_summary["force_sell_count"] == 2
    assert calls_summary["margin_call_count"] == 3
    assert calls_summary["data_missing_count"] == 1
    assert calls_summary["newly_crossing_count"] == 3
    assert calls_summary["total_shortfall_bn_vnd"] == pytest.approx(4.5)
    assert calls_summary["delta_shortfall_bn_vnd"] == pytest.approx(-2.5)

    serialized_facts = json.dumps(ctx.prompt_facts, ensure_ascii=False)
    serialized_prompt = build_memo_llm_prompt(ctx)

    for payload in (serialized_facts, serialized_prompt):
        assert "account_id" not in payload.lower()
        assert re.search(r"ACC_\d+", payload, flags=re.IGNORECASE) is None
        for idx in range(1, 11):
            assert f"ACC_{idx:04d}" not in payload

    captured_prompts: list[str] = []

    def _capture_gen(prompt: str, **kwargs: Any) -> dict[str, Any]:
        captured_prompts.append(prompt)
        return {"text": None, "model": "mock", "status": 503, "latency_ms": 1.0, "error": "unavailable"}

    draft = generate_daily_memo(ctx, use_llm=True, generator_fn=_capture_gen)
    assert len(captured_prompts) == 1
    assert "account_id" not in captured_prompts[0].lower()
    assert re.search(r"ACC_\d+", captured_prompts[0], flags=re.IGNORECASE) is None
    assert "ACC_" not in draft.rendered_markdown
    assert draft.guard_meta.source == "deterministic_fallback_llm_unavailable"
    assert draft.guard_meta.guard_passed is True


@pytest.mark.parametrize(
    "case_name,bad_sections,expected_error_bucket",
    [
        (
            "hallucinated_number",
            {
                "market_overview": "Phiên 2026-12-11 ghi nhận tỷ lệ biến động 99.99% và 3 đề xuất.",
                "proposals_and_decisions": "Có 1 mã loại bỏ HBS và 1 mã hạ tỷ lệ AAA từ 40% xuống 20%.",
                "early_warning_calls": "Tổng 10 tài khoản, gồm 3 gọi ký quỹ và 2 giải chấp, thiếu hụt 4.50 tỷ VND.",
                "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
                "regulatory_basis": "Căn cứ Quyết định 87/QĐ-UBCK về giao dịch ký quỹ [1].",
            },
            "rejected_numbers",
        ),
        (
            "directional_sign_flip",
            {
                "market_overview": "Phiên 2026-12-11 thiếu hụt ký quỹ tăng 2.5% so với phiên trước.",
                "proposals_and_decisions": "Có 1 mã loại bỏ HBS và 1 mã hạ tỷ lệ AAA từ 40% xuống 20%.",
                "early_warning_calls": "Tổng 10 tài khoản, gồm 3 gọi ký quỹ và 2 giải chấp, thiếu hụt 4.50 tỷ VND.",
                "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
                "regulatory_basis": "Căn cứ Quyết định 87/QĐ-UBCK về giao dịch ký quỹ [1].",
            },
            "rejected_numbers",
        ),
        (
            "uncited_regulatory_claim",
            {
                "market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất ký quỹ.",
                "proposals_and_decisions": "Theo Quyết định 87/QĐ-UBCK tỷ lệ tối thiểu 50%.",
                "early_warning_calls": "Tổng 10 tài khoản, gồm 3 gọi ký quỹ và 2 giải chấp, thiếu hụt 4.50 tỷ VND.",
                "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
                "regulatory_basis": "Căn cứ Quyết định 87/QĐ-UBCK về giao dịch ký quỹ [1].",
            },
            "citation_errors",
        ),
        (
            "fabricated_citation_ref",
            {
                "market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất ký quỹ.",
                "proposals_and_decisions": "Có 1 mã loại bỏ HBS và 1 mã hạ tỷ lệ AAA từ 40% xuống 20%.",
                "early_warning_calls": "Tổng 10 tài khoản, gồm 3 gọi ký quỹ và 2 giải chấp, thiếu hụt 4.50 tỷ VND.",
                "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
                "regulatory_basis": "Căn cứ Quyết định 87/QĐ-UBCK về giao dịch ký quỹ [99].",
            },
            "citation_errors",
        ),
        (
            "missing_regulatory_basis_section",
            {
                "market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất ký quỹ.",
                "proposals_and_decisions": "Có 1 mã loại bỏ HBS và 1 mã hạ tỷ lệ AAA từ 40% xuống 20%.",
                "early_warning_calls": "Tổng 10 tài khoản, gồm 3 gọi ký quỹ và 2 giải chấp, thiếu hụt 4.50 tỷ VND.",
                "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
            },
            "missing_sections",
        ),
    ],
)
def test_memo_guard_rejects_ungrounded_numbers_and_uncited_regulations(
    case_name: str,
    bad_sections: dict[str, str],
    expected_error_bucket: str,
) -> None:
    """Review Focus 2: invalid LLM drafts get 1 repair attempt and then fall back to deterministic template."""
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(10),
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    call_count = 0
    seen_prompts: list[str] = []

    def _failing_generator(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        seen_prompts.append(prompt)
        return {
            "text": json.dumps(bad_sections, ensure_ascii=False),
            "model": "gemini-mock",
            "status": 200,
            "latency_ms": 12.0,
            "error": None,
        }

    draft = generate_daily_memo(ctx, use_llm=True, generator_fn=_failing_generator)

    # Exactly 1 initial attempt + 1 repair attempt (never infinite loops).
    assert call_count == 2, f"{case_name}: expected 1 initial + 1 repair call, got {call_count}"
    assert draft.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    assert draft.guard_meta.source == "deterministic_fallback_guard_rejected"
    assert draft.guard_meta.guard_passed is True
    assert draft.guard_meta.repaired is False
    assert draft.pre_fallback_guard_passed is False
    assert len(getattr(draft.guard_meta, expected_error_bucket)) > 0

    # Final fallback output must itself pass validate_memo_output cleanly.
    final_check = validate_memo_output(draft.sections, draft.allowed_numbers, draft.citations)
    assert final_check.passed is True
    assert final_check.rejected_numbers == []
    assert final_check.citation_errors == []
    assert final_check.missing_sections == []


def test_memo_guard_accepts_repaired_llm_output() -> None:
    """When the 1 repair turn fixes the issue, generate_daily_memo keeps the repaired Gemini draft."""
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(10),
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    good_sections = {
        "market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất và thiếu hụt ký quỹ giảm 2.50 tỷ VND so với phiên trước.",
        "proposals_and_decisions": "Đề xuất loại bỏ 1 mã HBS và hạ tỷ lệ 1 mã AAA từ 40% xuống 20%; bàn rủi ro ghi nhận 1 phê duyệt và 1 ghi đè.",
        "early_warning_calls": "Tổng hợp 10 tài khoản: 3 gọi ký quỹ, 2 giải chấp, 1 thiếu dữ liệu; tổng thiếu hụt 4.50 tỷ VND.",
        "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin trong cửa sổ giám sát, nổi bật là HBS và AAA.",
        "regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo tài liệu trích dẫn [1].",
    }
    bad_sections = {**good_sections, "market_overview": "Phiên 2026-12-11 biến động 88.88%."}

    attempts = 0

    def _repairing_generator(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        payload = bad_sections if attempts == 1 else good_sections
        return {
            "text": json.dumps(payload, ensure_ascii=False),
            "model": "gemini-mock",
            "status": 200,
            "latency_ms": 10.0,
            "error": None,
        }

    draft = generate_daily_memo(ctx, use_llm=True, generator_fn=_repairing_generator)
    assert attempts == 2
    assert draft.source_kind == MemoSourceKind.GEMINI
    assert draft.guard_meta.source == "gemini"
    assert draft.guard_meta.guard_passed is True
    assert draft.guard_meta.repaired is True
    assert draft.pre_fallback_guard_passed is True


def test_memo_works_without_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review Focus 4: GEMINI_API_KEY='' produces 5 Vietnamese sections, valid [n] citations, bm25 mode."""
    monkeypatch.setenv("GEMINI_API_KEY", "")
    # Prevent reading any local .env file on developer machines.
    monkeypatch.setattr("risk.desk.memo.get_gemini_api_key", lambda: "")

    retriever = HybridRetriever(load_index(), embed_query=None)
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(10),
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=retriever,
    )

    assert ctx.mode_used.startswith("bm25")
    assert len(ctx.citations) >= 1

    draft = generate_daily_memo(ctx, use_llm=True)
    assert draft.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    assert draft.guard_meta.source == "deterministic_template"
    assert draft.guard_meta.guard_passed is True
    assert draft.guard_meta.mode_used.startswith("bm25")
    assert [s.id for s in draft.sections] == [sec_id for sec_id, _ in FIXED_MEMO_SECTIONS]
    assert all(s.body.strip() for s in draft.sections)

    validation = validate_memo_output(draft.sections, draft.allowed_numbers, draft.citations)
    assert validation.passed is True
    assert len(validation.cited_refs) >= 1
    assert all(1 <= ref <= len(draft.citations) for ref in validation.cited_refs)


def test_memo_context_respects_as_of_lookahead() -> None:
    """Appending future disclosures and official lists dated > as_of must not change context or memo."""
    as_of = date(2026, 12, 11)
    base_disclosures = _sample_disclosures()
    base_lists = _sample_official_lists()
    retriever = _offline_retriever()

    ctx_base = build_memo_context(
        as_of,
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(10),
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=base_disclosures,
        official_lists=base_lists,
        retriever=retriever,
    )
    draft_base = build_deterministic_memo(ctx_base)

    future_disclosures = pd.concat(
        [
            base_disclosures,
            pd.DataFrame(
                [
                    {
                        "event_date": "2026-12-12",
                        "ticker": "FUT1",
                        "exchange": "HOSE",
                        "event_type": "suspension",
                        "detail": "FUT1: Đình chỉ giao dịch (tương lai)",
                        "source_url": "https://hsx.vn/news/future",
                        "fetched_at": "2026-12-12T08:00:00Z",
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    future_lists = pd.concat(
        [
            base_lists,
            pd.DataFrame(
                [
                    {
                        "announce_date": "2026-12-12",
                        "effective_date": "2026-12-12",
                        "exchange": "HOSE",
                        "ticker": "FUT2",
                        "list_type": "addition",
                        "reason_code": "suspension",
                        "reason_text": "Chứng khoán bị đình chỉ giao dịch (tương lai)",
                        "source_url": "https://hsx.vn/list/future",
                        "fetched_at": "2026-12-12T08:00:00Z",
                        "parse_method": "pdf_text",
                    }
                ]
            ),
        ],
        ignore_index=True,
    )

    ctx_future = build_memo_context(
        as_of,
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(10),
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=future_disclosures,
        official_lists=future_lists,
        retriever=retriever,
    )
    draft_future = build_deterministic_memo(ctx_future)

    assert ctx_future.prompt_facts == ctx_base.prompt_facts
    assert ctx_future.prompt_hash == ctx_base.prompt_hash
    assert [c.chunk_id for c in ctx_future.citations] == [c.chunk_id for c in ctx_base.citations]
    assert draft_future.rendered_markdown == draft_base.rendered_markdown
    assert "FUT1" not in draft_future.rendered_markdown
    assert "FUT2" not in draft_future.rendered_markdown


def test_memo_defensive_pii_assertion_and_llm_pii_rejection() -> None:
    """Defensive PII assertion raises ValueError on leaked account_id/ACC_ in prompt, and LLM PII output falls back."""
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(10),
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    # Injecting an account_id key into a copy of prompt_facts must raise ValueError before building prompt.
    tampered_ctx = type(ctx)(
        as_of=ctx.as_of,
        prompt_facts={**ctx.prompt_facts, "early_warning": {**ctx.prompt_facts["early_warning"], "account_id": "ACC_0001"}},
        citations=ctx.citations,
        mode_used=ctx.mode_used,
        prompt_hash=ctx.prompt_hash,
        memo_cfg=ctx.memo_cfg,
        retrieval_queries=ctx.retrieval_queries,
    )
    with pytest.raises(ValueError, match="account_id|PII"):
        build_memo_llm_prompt(tampered_ctx)

    # If an LLM hallucinates ACC_0001 in its response, guard rejects it and falls back cleanly.
    pii_sections = {
        "market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất và thiếu hụt ký quỹ giảm 2.50 tỷ VND.",
        "proposals_and_decisions": "Đề xuất loại bỏ 1 mã HBS và hạ tỷ lệ 1 mã AAA từ 40% xuống 20%.",
        "early_warning_calls": "Tài khoản ACC_0001 đang ở mức giải chấp, tổng 10 tài khoản thiếu hụt 4.50 tỷ VND.",
        "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
        "regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo [1].",
    }

    def _pii_generator(prompt: str, **kwargs: Any) -> dict[str, Any]:
        assert "ACC_0001" not in prompt
        return {"text": json.dumps(pii_sections, ensure_ascii=False), "model": "mock", "status": 200}

    draft = generate_daily_memo(ctx, use_llm=True, generator_fn=_pii_generator)
    assert draft.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    assert draft.guard_meta.source == "deterministic_fallback_guard_rejected"
    assert "ACC_0001" not in draft.rendered_markdown
    assert draft.guard_meta.guard_passed is True


def test_memo_deterministic_handles_empty_day_and_real_committed_datasets() -> None:
    """Deterministic memo passes grounding guard on both an empty day and real committed CSV datasets."""
    from ingestion.disclosures import DEFAULT_EVENTS_PATH, normalize_events_df
    from ingestion.margin_lists.store import load_lists

    retriever = _offline_retriever()

    # Empty day
    empty_ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=[],
        decisions=[],
        call_rows=[],
        retriever=retriever,
    )
    empty_draft = generate_daily_memo(empty_ctx, use_llm=False)
    assert empty_draft.guard_meta.guard_passed is True
    assert validate_memo_output(empty_draft.sections, empty_draft.allowed_numbers, empty_draft.citations).passed

    # Real committed datasets + negative proposal delta + per-exchange calls
    lists_df = load_lists()
    events_df = normalize_events_df(pd.read_csv(DEFAULT_EVENTS_PATH, dtype=str).fillna(""))
    prev_day_proposals = [{**p, "as_of": "2026-12-10"} for p in _sample_proposals()]
    real_ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=[
            *prev_day_proposals,
            {
                "ticker": "XYZ",
                "exchange": "HNX",
                "as_of": "2026-12-10",
                "action": "remove",
                "status": "proposed",
                "current_ratio_pct": Decimal("30"),
                "proposed_ratio_pct": Decimal("0"),
                "p_ineligible_next": Decimal("0.92"),
                "reasons": [],
            },
        ],
        call_rows=[
            {
                "account_id": "ACC_0099",
                "exchange": "HOSE",
                "status_now": "MARGIN_CALL",
                "status_stress": "FORCE_SELL",
                "shortfall_vnd": 250_000_000,
                "newly_crossing": True,
                "zero_capacity": False,
                "data_quality": "OK",
            }
        ],
        prev_call_rows=_sample_prev_call_rows(),
        disclosures=events_df,
        official_lists=lists_df,
        retriever=retriever,
    )
    real_draft = build_deterministic_memo(real_ctx)
    assert isinstance(real_draft, MemoDraft)
    assert real_draft.guard_meta.guard_passed is True
    assert "ACC_0099" not in real_draft.rendered_markdown
    assert validate_memo_output(real_draft.sections, real_draft.allowed_numbers, real_draft.citations).passed


# ---------------------------------------------------------------------------
# Regression tests for cross-review HIGH & MEDIUM findings
# ---------------------------------------------------------------------------
class _StubRetriever:
    """Minimal HybridRetriever-compatible stub returning scripted hits per query."""

    def __init__(self, hits_fn, sources: dict[str, dict[str, str]] | None = None) -> None:
        self._hits_fn = hits_fn
        self.index = type("Idx", (), {"sources": sources or {}})()

    def search(self, query: str, k: int = 5, mode: str = "hybrid", **kwargs: Any) -> dict[str, Any]:
        return {"query": query, "mode": mode, "mode_used": "bm25", "hits": list(self._hits_fn(query, k))}


def test_empty_retrieval_returns_insufficient_regulatory_evidence_on_both_paths() -> None:
    """HIGH #1: Empty retrieval must never return a MemoDraft on either no-key or LLM fallback path."""
    empty_retriever = _StubRetriever(lambda q, k: [])
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=empty_retriever,  # type: ignore[arg-type]
    )
    assert ctx.citations == []

    # Direct deterministic path
    det_res = build_deterministic_memo(ctx)
    assert isinstance(det_res, InsufficientRegulatoryEvidence)
    assert not isinstance(det_res, MemoDraft)
    assert det_res.reason == "insufficient_regulatory_evidence"
    assert det_res.guard_meta.guard_passed is False

    # No-key path
    nokey_res = generate_daily_memo(ctx, use_llm=False)
    assert isinstance(nokey_res, InsufficientRegulatoryEvidence)
    assert not isinstance(nokey_res, MemoDraft)

    # LLM fallback path (unavailable and rejected responses)
    llm_unavail = generate_daily_memo(
        ctx,
        use_llm=True,
        generator_fn=lambda prompt, **kw: {"text": None, "status": 503, "error": "down"},
    )
    assert isinstance(llm_unavail, InsufficientRegulatoryEvidence)
    assert not isinstance(llm_unavail, MemoDraft)

    llm_bad = generate_daily_memo(
        ctx,
        use_llm=True,
        generator_fn=lambda prompt, **kw: {
            "text": json.dumps(
                {sec_id: "Nội dung mẫu [1]." for sec_id, _ in FIXED_MEMO_SECTIONS},
                ensure_ascii=False,
            ),
            "status": 200,
        },
    )
    assert isinstance(llm_bad, InsufficientRegulatoryEvidence)
    assert not isinstance(llm_bad, MemoDraft)


def test_non_acc_short_and_numeric_account_ids_redacted_without_corrupting_metrics() -> None:
    """HIGH #2: Short and numeric non-ACC_ account IDs are redacted from free text without harming metrics."""
    call_rows = [
        {
            "account_id": "C1",
            "status_now": "MARGIN_CALL",
            "status_stress": "MARGIN_CALL",
            "shortfall_vnd": 1_000_000_000,
            "newly_crossing": True,
            "zero_capacity": False,
            "data_quality": "OK",
        },
        {
            "account_id": "904321",
            "status_now": "FORCE_SELL",
            "status_stress": "FORCE_SELL",
            "shortfall_vnd": 2_000_000_000,
            "newly_crossing": False,
            "zero_capacity": False,
            "data_quality": "OK",
        },
        {
            "account_id": "42",
            "status_now": "OK",
            "status_stress": "OK",
            "shortfall_vnd": 0,
            "newly_crossing": False,
            "zero_capacity": False,
            "data_quality": "OK",
        },
        {
            "account_id": "CUST-7788",
            "status_now": "OK",
            "status_stress": "OK",
            "shortfall_vnd": 0,
            "newly_crossing": False,
            "zero_capacity": False,
            "data_quality": "OK",
        },
    ]
    disclosures = pd.DataFrame(
        [
            {
                "event_date": "2026-12-11",
                "ticker": "HBS",
                "exchange": "HNX",
                "event_type": "warning",
                "detail": "HBS: Cảnh báo tài khoản 42 và mã C1, 904321, CUST-7788; lỗ sau thuế 42 tỷ VND.",
                "source_url": "https://hnx.vn/news/10",
                "fetched_at": "2026-12-11T08:00:00Z",
            }
        ]
    )

    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=call_rows,
        disclosures=disclosures,
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    detail_out = ctx.prompt_facts["disclosures"]["recent"][0]["detail"]
    prompt_out = build_memo_llm_prompt(ctx)

    for forbidden in ("C1", "904321", "CUST-7788"):
        assert forbidden not in detail_out
        assert forbidden not in prompt_out
    assert "tài khoản 42" not in detail_out.lower()
    assert "tài khoản 42" not in prompt_out.lower()
    # Unrelated numeric metrics must remain intact.
    assert "42 tỷ VND" in detail_out
    assert ctx.prompt_facts["early_warning"]["total_accounts"] == 4


def test_llm_decoded_unicode_escaped_pii_rejected_on_initial_and_repair() -> None:
    """HIGH #3: JSON unicode-escaped account IDs hidden from raw regex are caught after decoding."""
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=[
            {
                "account_id": "CUST-7788",
                "status_now": "FORCE_SELL",
                "status_stress": "FORCE_SELL",
                "shortfall_vnd": 1_500_000_000,
                "newly_crossing": False,
                "zero_capacity": False,
                "data_quality": "OK",
            },
            *_sample_call_rows(2),
        ],
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    # Raw JSON uses \u0041CC_0001 on attempt 1 and \u0043UST-7788 on attempt 2 (neither matches raw text regex).
    escaped_attempt_1 = (
        '{"market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất.", '
        '"proposals_and_decisions": "Đề xuất loại bỏ 1 mã HBS và hạ tỷ lệ 1 mã AAA từ 40% xuống 20%.", '
        '"early_warning_calls": "Ghi nhận \\u0041CC_0001 ở nhóm giải chấp trong tổng 3 tài khoản.", '
        '"disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.", '
        '"regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo [1]."}'
    )
    escaped_attempt_2 = (
        '{"market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất.", '
        '"proposals_and_decisions": "Đề xuất loại bỏ 1 mã HBS và hạ tỷ lệ 1 mã AAA từ 40% xuống 20%.", '
        '"early_warning_calls": "Ghi nhận \\u0043UST-7788 ở nhóm giải chấp trong tổng 3 tài khoản.", '
        '"disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.", '
        '"regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo [1]."}'
    )

    calls = 0

    def _escaped_gen(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        assert "ACC_0001" not in prompt
        assert "CUST-7788" not in prompt
        return {"text": escaped_attempt_1 if calls == 1 else escaped_attempt_2, "status": 200}

    draft = generate_daily_memo(ctx, use_llm=True, generator_fn=_escaped_gen)
    assert isinstance(draft, MemoDraft)
    assert calls == 2
    assert draft.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    assert draft.guard_meta.source == "deterministic_fallback_guard_rejected"
    assert "ACC_0001" not in draft.rendered_markdown
    assert "CUST-7788" not in draft.rendered_markdown


def test_decisions_scoped_to_as_of_cutoff_and_session() -> None:
    """HIGH #4: Appending a next-day decision (or later ICT day) leaves historical memo unchanged."""
    as_of = date(2026, 12, 11)
    prop_id_1 = "11111111-1111-1111-1111-111111111111"
    prop_id_2 = "22222222-2222-2222-2222-222222222222"
    proposals = [
        {**_sample_proposals()[0], "id": prop_id_1},
        {**_sample_proposals()[1], "id": prop_id_2},
    ]
    base_decisions = [
        {
            "proposal_id": prop_id_1,
            "action": "approve",
            "ratio_pct": Decimal("0"),
            "created_at": "2026-12-11T09:00:00+07:00",
        }
    ]
    later_decisions = [
        *base_decisions,
        {
            # Recorded the following day
            "proposal_id": prop_id_2,
            "action": "override",
            "ratio_pct": Decimal("10"),
            "reason": "Quyết định ngày hôm sau",
            "created_at": "2026-12-12T08:30:00+07:00",
        },
        {
            # UTC late evening 2026-12-11T18:00:00Z == 2026-12-12 01:00 ICT -> strictly after as_of
            "proposal_id": prop_id_2,
            "action": "approve",
            "ratio_pct": Decimal("20"),
            "created_at": "2026-12-11T18:00:00Z",
        },
        {
            # Different proposal from another session
            "proposal_id": "99999999-9999-9999-9999-999999999999",
            "action": "override",
            "ratio_pct": Decimal("15"),
            "created_at": "2026-12-10T10:00:00+07:00",
        },
    ]

    retriever = _offline_retriever()
    ctx_base = build_memo_context(
        as_of,
        proposals=proposals,
        decisions=base_decisions,
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=retriever,
    )
    ctx_later = build_memo_context(
        as_of,
        proposals=proposals,
        decisions=later_decisions,
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=retriever,
    )

    assert ctx_base.prompt_facts["decisions"] == {
        "total_decisions": 1,
        "approve_count": 1,
        "override_count": 0,
        "unattributed_decision_count": 0,
    }
    assert ctx_later.prompt_facts == ctx_base.prompt_facts
    assert ctx_later.prompt_hash == ctx_base.prompt_hash
    draft_base = build_deterministic_memo(ctx_base)
    draft_later = build_deterministic_memo(ctx_later)
    assert isinstance(draft_base, MemoDraft)
    assert isinstance(draft_later, MemoDraft)
    assert draft_later.rendered_markdown == draft_base.rendered_markdown


def test_incomplete_call_rows_classified_as_data_missing_not_healthy() -> None:
    """HIGH #5: Incomplete call-row mappings increment data_missing_count, never ok_count."""
    incomplete_rows = [
        {"account_id": "ACC_1001"},  # missing data_quality, status_now, status_stress, shortfall_vnd
        {"account_id": "ACC_1002", "data_quality": "OK", "status_now": "OK", "status_stress": "OK"},  # missing shortfall
        {
            "account_id": "ACC_1003",
            "data_quality": "OK",
            "status_now": "INVALID_STATUS",
            "status_stress": "OK",
            "shortfall_vnd": 0,
        },
        {
            "account_id": "ACC_1004",
            "data_quality": "OK",
            "status_now": "OK",
            "status_stress": "OK",
            "shortfall_vnd": 0,
            "newly_crossing": False,
            "zero_capacity": False,
        },
    ]
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=incomplete_rows,
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    ew = ctx.prompt_facts["early_warning"]
    assert ew["total_accounts"] == 4
    assert ew["ok_count"] == 1
    assert ew["data_missing_count"] == 3
    assert ew["warning_count"] == 0


def test_unavailable_feeds_distinguished_from_verified_empty_observations() -> None:
    """HIGH #6: None disclosures/official_lists surface explicit data gaps vs verified empty DataFrames."""
    from ingestion.disclosures import DISCLOSURE_EVENT_COLUMNS
    from ingestion.margin_lists.store import MARGIN_LIST_COLUMNS

    retriever = _offline_retriever()
    ctx_unavailable = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(2),
        disclosures=None,
        official_lists=None,
        retriever=retriever,
    )
    assert ctx_unavailable.prompt_facts["disclosures"]["available"] is False
    assert ctx_unavailable.prompt_facts["disclosures"]["data_status"] == "unavailable"
    assert ctx_unavailable.prompt_facts["disclosures"]["total_disclosures_in_window"] is None
    assert ctx_unavailable.prompt_facts["official_ineligible"]["available"] is False
    assert ctx_unavailable.prompt_facts["official_ineligible"]["data_status"] == "unavailable"
    assert ctx_unavailable.prompt_facts["official_ineligible"]["official_ineligible_count"] is None

    draft_unavail = build_deterministic_memo(ctx_unavailable)
    assert isinstance(draft_unavail, MemoDraft)
    assert draft_unavail.guard_meta.guard_passed is True
    sec4_unavail = next(s.body for s in draft_unavail.sections if s.id == "disclosures_and_watch")
    sec1_unavail = next(s.body for s in draft_unavail.sections if s.id == "market_overview")
    assert "chưa được cung cấp" in sec4_unavail.lower()
    assert "không ghi nhận sự kiện công bố thông tin bất thường" not in sec4_unavail.lower()
    assert "chưa được cung cấp" in sec1_unavail.lower()

    ctx_empty = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(2),
        disclosures=pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS),
        official_lists=pd.DataFrame(columns=MARGIN_LIST_COLUMNS),
        retriever=retriever,
    )
    assert ctx_empty.prompt_facts["disclosures"]["available"] is True
    assert ctx_empty.prompt_facts["disclosures"]["total_disclosures_in_window"] == 0
    assert ctx_empty.prompt_facts["official_ineligible"]["available"] is True
    assert ctx_empty.prompt_facts["official_ineligible"]["official_ineligible_count"] == 0

    draft_empty = build_deterministic_memo(ctx_empty)
    assert isinstance(draft_empty, MemoDraft)
    sec4_empty = next(s.body for s in draft_empty.sections if s.id == "disclosures_and_watch")
    assert "không ghi nhận sự kiện công bố thông tin bất thường" in sec4_empty.lower()


def test_missing_or_nonfinite_proposal_ratio_preserved_as_unknown() -> None:
    """MEDIUM #7: Missing or NaN proposed_ratio_pct must not be coerced to 0%."""
    proposals = [
        {
            "ticker": "AAA",
            "exchange": "HOSE",
            "as_of": "2026-12-11",
            "action": "cut_ratio",
            "status": "proposed",
            "current_ratio_pct": Decimal("40"),
            "proposed_ratio_pct": None,
            "p_ineligible_next": Decimal("0.72"),
            "reasons": [],
        },
        {
            "ticker": "BBB",
            "exchange": "HNX",
            "as_of": "2026-12-11",
            "action": "cut_ratio",
            "status": "proposed",
            "current_ratio_pct": float("nan"),
            "proposed_ratio_pct": float("inf"),
            "p_ineligible_next": Decimal("0.65"),
            "reasons": [],
        },
    ]
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=proposals,
        decisions=[],
        call_rows=_sample_call_rows(2),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    top = ctx.prompt_facts["proposals"]["top_actionable"]
    assert top[0]["ticker"] == "AAA"
    assert top[0]["proposed_ratio_pct"] is None
    assert top[1]["ticker"] == "BBB"
    assert top[1]["current_ratio_pct"] is None
    assert top[1]["proposed_ratio_pct"] is None
    assert ctx.prompt_facts["proposals"]["missing_ratio_count"] == 2

    draft = build_deterministic_memo(ctx)
    assert isinstance(draft, MemoDraft)
    sec2 = next(s.body for s in draft.sections if s.id == "proposals_and_decisions")
    assert "chưa xác định" in sec2.lower()
    assert "về 0%" not in sec2
    assert draft.guard_meta.guard_passed is True


def test_proposal_snapshots_reject_current_day_in_previous_and_mixed_dates() -> None:
    """MEDIUM #8: Current-day row in prev_proposals or mixed dates in a snapshot must be rejected."""
    retriever = _offline_retriever()

    # Current-day removal sneaked into prev_proposals must raise ValueError (not cancel out delta).
    with pytest.raises(ValueError, match="strictly before|mixed"):
        build_memo_context(
            date(2026, 12, 11),
            proposals=_sample_proposals(),
            decisions=[],
            prev_proposals=[
                {
                    "ticker": "HBS",
                    "exchange": "HNX",
                    "as_of": "2026-12-11",
                    "action": "remove",
                    "current_ratio_pct": Decimal("30"),
                    "proposed_ratio_pct": Decimal("0"),
                }
            ],
            call_rows=_sample_call_rows(2),
            retriever=retriever,
        )

    # Mixed dates inside proposals must raise ValueError.
    with pytest.raises(ValueError, match="mixed"):
        build_memo_context(
            date(2026, 12, 11),
            proposals=[
                _sample_proposals()[0],
                {**_sample_proposals()[1], "as_of": "2026-12-10"},
            ],
            decisions=[],
            call_rows=_sample_call_rows(2),
            retriever=retriever,
        )


def test_official_list_active_reasons_exclude_removed_and_expired_tax_violations() -> None:
    """MEDIUM #9: Active reasons reflect effective membership only; expired tax violation does not trigger."""
    lists = pd.DataFrame(
        [
            {
                "announce_date": "2026-07-01",
                "effective_date": "2026-07-01",
                "exchange": "HNX",
                "ticker": "OLDTAX",
                "list_type": "addition",
                "reason_code": "tax_violation",
                "reason_text": "Vi phạm pháp luật về thuế",
                "source_url": "https://hnx.vn/oldtax",
                "fetched_at": "2026-12-11T08:00:00Z",
                "parse_method": "xlsx",
            },
            {
                "announce_date": "2026-09-01",
                "effective_date": "2026-09-01",
                "exchange": "HNX",
                "ticker": "OLDTAX",
                "list_type": "removal",
                "reason_code": "other",
                "reason_text": "Đưa ra khỏi danh sách",
                "source_url": "https://hnx.vn/oldtax-rem",
                "fetched_at": "2026-12-11T08:00:00Z",
                "parse_method": "xlsx",
            },
            {
                "announce_date": "2026-10-05",
                "effective_date": "2026-10-05",
                "exchange": "HOSE",
                "ticker": "WARN1",
                "list_type": "full_list",
                "reason_code": "warning",
                "reason_text": "Chứng khoán thuộc diện bị cảnh báo",
                "source_url": "https://hsx.vn/q4",
                "fetched_at": "2026-12-11T08:00:00Z",
                "parse_method": "pdf_text",
            },
        ]
    )
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=[],
        decisions=[],
        call_rows=_sample_call_rows(2),
        disclosures=pd.DataFrame(columns=["event_date", "ticker", "exchange", "event_type", "detail", "source_url", "fetched_at"]),
        official_lists=lists,
        retriever=_offline_retriever(),
    )
    official = ctx.prompt_facts["official_ineligible"]
    assert official["official_ineligible_count"] == 1
    assert official["reason_code_counts"] == {"warning": 1}
    assert "tax_violation" not in official["reason_code_counts"]
    assert all("1205/QĐ-UBCK" not in q for q in ctx.retrieval_queries)


def test_retrieval_interleaving_preserves_trigger_passages_under_six_slot_cap() -> None:
    """MEDIUM #10: Disjoint generic hits must not starve tax-amendment or disclosure trigger passages."""
    from rag.retriever import Hit

    sources = {
        "qd87_2017_ubck": {"doc_id": "qd87_2017_ubck", "kind": "regulation", "issued": "2017-01-25", "title": "Quy chế ký quỹ", "doc_number": "87/QĐ-UBCK"},
        "qd1205_2017_ubck": {"doc_id": "qd1205_2017_ubck", "kind": "regulation", "issued": "2017-11-24", "title": "Sửa đổi 87/QĐ-UBCK", "doc_number": "1205/QĐ-UBCK"},
        "tt96_2020": {"doc_id": "tt96_2020", "kind": "regulation", "issued": "2020-11-16", "title": "Công bố thông tin", "doc_number": "96/2020/TT-BTC"},
        "tt120_2020": {"doc_id": "tt120_2020", "kind": "regulation", "issued": "2020-12-31", "title": "Giao dịch chứng khoán", "doc_number": "120/2020/TT-BTC"},
    }

    def _hit(doc_id: str, cid: str, cit: str, text: str, score: float) -> Hit:
        return Hit(
            chunk={"chunk_id": cid, "doc_id": doc_id, "citation": cit, "text": text},
            score=score,
            bm25_rank=1,
            source=sources[doc_id],
        )

    def _disjoint_hits(query: str, k: int) -> list[Hit]:
        if "1205/QĐ-UBCK" in query:
            return [
                _hit("qd1205_2017_ubck", "tax:1", "1205/QĐ-UBCK, Điều 1", "Sửa đổi khoản 5 Điều 3 về vi phạm thuế.", 9.0),
                _hit("qd1205_2017_ubck", "tax:2", "1205/QĐ-UBCK, Điều 2", "Hiệu lực thi hành 1205/QĐ-UBCK.", 8.0),
                _hit("qd1205_2017_ubck", "tax:3", "1205/QĐ-UBCK, Điều 3", "Tổ chức thực hiện 1205/QĐ-UBCK.", 7.0),
            ]
        if "96/2020/TT-BTC" in query:
            return [
                _hit("tt96_2020", "disc:1", "96/2020/TT-BTC, Điều 10", "Công bố thông tin định kỳ BCTC.", 9.0),
                _hit("tt96_2020", "disc:2", "96/2020/TT-BTC, Điều 11", "Công bố thông tin bất thường.", 8.0),
                _hit("tt96_2020", "disc:3", "96/2020/TT-BTC, Điều 14", "Chậm công bố thông tin.", 7.0),
            ]
        if "tỷ lệ ký quỹ duy trì" in query:
            return [
                _hit("qd87_2017_ubck", "maint:1", "87/QĐ-UBCK, Điều 7", "Tỷ lệ ký quỹ duy trì tối thiểu 30%.", 9.0),
                _hit("qd87_2017_ubck", "maint:2", "87/QĐ-UBCK, Điều 8", "Lệnh gọi ký quỹ bổ sung.", 8.0),
                _hit("qd87_2017_ubck", "maint:3", "87/QĐ-UBCK, Điều 9", "Xử lý tài sản bảo đảm.", 7.0),
            ]
        if "Điều 3 87/QĐ-UBCK" in query:
            return [
                _hit("qd87_2017_ubck", "elig:1", "87/QĐ-UBCK, Điều 3", "Chứng khoán không đủ điều kiện giao dịch ký quỹ.", 9.0),
                _hit("qd87_2017_ubck", "elig:2", "87/QĐ-UBCK, Điều 3#2", "Danh sách chứng khoán không đủ điều kiện.", 8.0),
                _hit("qd87_2017_ubck", "elig:3", "87/QĐ-UBCK, Điều 4", "Công bố danh sách.", 7.0),
            ]
        return [
            _hit("tt120_2020", "gen:1", "120/2020/TT-BTC, Điều 9", "Giao dịch ký quỹ chứng khoán.", 9.0),
            _hit("tt120_2020", "gen:2", "120/2020/TT-BTC, Điều 10", "Nghĩa vụ công ty chứng khoán.", 8.0),
            _hit("tt120_2020", "gen:3", "120/2020/TT-BTC, Điều 11", "Báo cáo giao dịch.", 7.0),
        ]

    stub = _StubRetriever(_disjoint_hits, sources=sources)
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(2),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),  # has today's tax_violation addition
        retriever=stub,  # type: ignore[arg-type]
    )
    chunk_ids = {c.chunk_id for c in ctx.citations}
    assert len(ctx.citations) == 6
    assert "tax:1" in chunk_ids
    assert "disc:1" in chunk_ids
    assert "elig:1" in chunk_ids


def test_unrelated_maintenance_citation_not_cited_as_eligibility_authority() -> None:
    """MEDIUM #11: A maintenance-ratio passage must not be cited as authority for eligibility claims."""
    from rag.retriever import Hit

    maint_source = {
        "qd87_2017_ubck": {
            "doc_id": "qd87_2017_ubck",
            "kind": "regulation",
            "title": "Quy chế hướng dẫn giao dịch ký quỹ chứng khoán",
            "issued": "2017-01-25",
            "doc_number": "87/QĐ-UBCK",
        }
    }
    maint_hit = Hit(
        chunk={
            "chunk_id": "qd87_2017_ubck:Điều 7",
            "doc_id": "qd87_2017_ubck",
            "citation": "87/QĐ-UBCK, Điều 7",
            "text": "Tỷ lệ ký quỹ duy trì do công ty chứng khoán quy định nhưng không thấp hơn 30%.",
        },
        score=5.0,
        bm25_rank=1,
        source=maint_source["qd87_2017_ubck"],
    )
    stub = _StubRetriever(lambda q, k: [maint_hit], sources=maint_source)
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(2),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=stub,  # type: ignore[arg-type]
    )

    draft = build_deterministic_memo(ctx)
    assert isinstance(draft, MemoDraft)
    assert draft.guard_meta.guard_passed is True
    for sec in draft.sections:
        if sec.id != "regulatory_basis":
            # Maintenance passage [1] must NOT be cited for eligibility claims.
            assert "[1]" not in sec.body


def test_repair_prompt_never_leaks_pii_excerpts_and_falls_back_cleanly() -> None:
    """MEDIUM #12: Uncited legal claim containing an account ID must not abort repair via ValueError."""
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    # First response has BOTH an uncited regulatory claim AND an account ID in the same sentence.
    bad_with_pii = {
        "market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất.",
        "proposals_and_decisions": "Theo Quyết định 87/QĐ-UBCK tài khoản ACC_0001 không đủ điều kiện.",
        "early_warning_calls": "Tổng hợp 4 tài khoản cảnh báo sớm.",
        "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.",
        "regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo [1].",
    }

    seen_prompts: list[str] = []

    def _gen(prompt: str, **kwargs: Any) -> dict[str, Any]:
        seen_prompts.append(prompt)
        return {"text": json.dumps(bad_with_pii, ensure_ascii=False), "status": 200}

    draft = generate_daily_memo(ctx, use_llm=True, generator_fn=_gen)
    assert isinstance(draft, MemoDraft)
    assert draft.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    assert draft.guard_meta.source == "deterministic_fallback_guard_rejected"
    assert draft.guard_meta.guard_passed is True
    assert all("ACC_0001" not in p for p in seen_prompts)
    assert all("ACC_0001" not in err for err in draft.guard_meta.citation_errors)


def test_llm_single_monotonic_deadline_and_skip_repair_when_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MEDIUM #13: Initial + repair share one monotonic deadline; repair is skipped when exhausted."""
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )

    bad_payload = {
        "market_overview": "Phiên 2026-12-11 biến động 99.99%.",
        "proposals_and_decisions": "Có 1 mã loại bỏ HBS và 1 mã hạ tỷ lệ AAA từ 40% xuống 20%.",
        "early_warning_calls": "Tổng hợp 4 tài khoản cảnh báo sớm.",
        "disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin.",
        "regulatory_basis": "Căn cứ Quyết định 87/QĐ-UBCK [1].",
    }

    # Case A: Call 1 consumes 20s of a 35s budget -> repair receives remaining 15s (not full 35s).
    clock_a = [100.0]
    monkeypatch.setattr("risk.desk.memo.time.monotonic", lambda: clock_a[0])
    budgets_a: list[float] = []

    def _slow_then_repair(prompt: str, **kwargs: Any) -> dict[str, Any]:
        budgets_a.append(float(kwargs["total_budget_s"]))
        clock_a[0] += 20.0
        return {"text": json.dumps(bad_payload, ensure_ascii=False), "status": 200}

    draft_a = generate_daily_memo(ctx, use_llm=True, generator_fn=_slow_then_repair)
    assert isinstance(draft_a, MemoDraft)
    assert len(budgets_a) == 2
    assert budgets_a[0] == pytest.approx(35.0)
    assert budgets_a[1] == pytest.approx(15.0)

    # Case B: Call 1 consumes 36s (>= 35s budget) -> repair is skipped completely.
    clock_b = [200.0]
    monkeypatch.setattr("risk.desk.memo.time.monotonic", lambda: clock_b[0])
    call_count_b = 0

    def _exhaust_budget(prompt: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal call_count_b
        call_count_b += 1
        clock_b[0] += 36.0
        return {"text": json.dumps(bad_payload, ensure_ascii=False), "status": 200}

    draft_b = generate_daily_memo(ctx, use_llm=True, generator_fn=_exhaust_budget)
    assert isinstance(draft_b, MemoDraft)
    assert call_count_b == 1
    assert draft_b.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    assert draft_b.guard_meta.source == "deterministic_fallback_guard_rejected"


# ---------------------------------------------------------------------------
# Cross-vendor review round 3 (GPT-6.3 Astra): privacy regressions
# ---------------------------------------------------------------------------
def _ctx_with_accounts(account_ids: list[str]):
    rows = [
        {
            "account_id": acc,
            "status_now": "MARGIN_CALL",
            "status_stress": "MARGIN_CALL",
            "shortfall_vnd": 1_000_000_000,
            "newly_crossing": False,
            "zero_capacity": False,
            "data_quality": "OK",
        }
        for acc in account_ids
    ]
    return build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        prev_proposals=_sample_prev_proposals(),
        call_rows=rows,
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )


def test_one_character_non_numeric_account_id_fails_closed() -> None:
    """A 1-char non-numeric ID cannot be redacted safely, so the memo refuses to build instead of leaking it."""
    with pytest.raises(ValueError, match="Unsupported account identifier"):
        _ctx_with_accounts(["Z"])


def test_numeric_account_id_equal_to_section_number_does_not_block_clean_memo() -> None:
    """An account ID like "1" or "5" collides with heading/citation numbers but must not reject a clean memo."""
    ctx = _ctx_with_accounts(["1", "5", "904321"])
    draft = generate_daily_memo(ctx, use_llm=False)
    assert isinstance(draft, MemoDraft)
    assert "904321" not in draft.rendered_markdown

    clean = (
        '{"market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất.", '
        '"proposals_and_decisions": "Đề xuất loại bỏ 1 mã HBS và hạ tỷ lệ 1 mã AAA từ 40% xuống 20%.", '
        '"early_warning_calls": "Ghi nhận 3 tài khoản cần theo dõi.", '
        '"disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.", '
        '"regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo [1]."}'
    )
    fallback = generate_daily_memo(ctx, use_llm=True, generator_fn=lambda prompt, **kw: {"text": clean, "status": 200})
    assert isinstance(fallback, MemoDraft)
    # Whatever path it takes, no heading collision may raise and no real ID may surface.
    assert "904321" not in fallback.rendered_markdown


def test_rejected_draft_diagnostics_never_carry_account_ids() -> None:
    """A draft rejected for containing a numeric account ID must not return that ID in guard metadata."""
    ctx = _ctx_with_accounts(["904321"])
    leaky = (
        '{"market_overview": "Phiên 2026-12-11 ghi nhận 3 đề xuất.", '
        '"proposals_and_decisions": "Đề xuất loại bỏ 1 mã HBS và hạ tỷ lệ 1 mã AAA từ 40% xuống 20%.", '
        '"early_warning_calls": "Khách hàng 904321 bị gọi ký quỹ.", '
        '"disclosures_and_watch": "Ghi nhận 2 sự kiện công bố thông tin đáng chú ý.", '
        '"regulatory_basis": "Cơ sở đánh giá tuân thủ quy định giao dịch ký quỹ theo [1]."}'
    )
    result = generate_daily_memo(ctx, use_llm=True, generator_fn=lambda prompt, **kw: {"text": leaky, "status": 200})
    meta = result.guard_meta
    blob = json.dumps(
        [meta.rejected_numbers, meta.citation_errors, meta.missing_sections,
         getattr(result, "rejected_numbers", []), getattr(result, "citation_errors", [])],
        ensure_ascii=False,
    )
    assert "904321" not in blob
    if isinstance(result, MemoDraft):
        assert "904321" not in result.rendered_markdown


def test_deterministic_check_still_catches_cued_numeric_account_id() -> None:
    from risk.desk.memo import _contains_account_pii

    assert _contains_account_pii("Tài khoản 904321 bị gọi ký quỹ.", forbidden_ids=["904321"], numeric_requires_cue=True)
    assert not _contains_account_pii("loại bỏ: 1, hạ tỷ lệ: 1", forbidden_ids=["1"], numeric_requires_cue=True)


def test_no_regulation_sources_yields_insufficient_evidence_not_disclosure_citations() -> None:
    from rag.retriever import Hit
    """An index whose documents are all corporate disclosures must not supply the memo's regulatory basis."""
    sources = {"hbs_disclosure_2026": {"kind": "disclosure", "doc_title": "HBS công bố thông tin", "doc_number": "CBTT-1"}}
    disclosure_hit = Hit(
        chunk={
            "chunk_id": "hbs_disclosure_2026:1",
            "doc_id": "hbs_disclosure_2026",
            "citation": "HBS CBTT",
            "text": "HBS công bố lỗ sau thuế; cổ phiếu không đủ điều kiện giao dịch ký quỹ.",
        },
        score=9.0,
        bm25_rank=1,
        source=sources["hbs_disclosure_2026"],
    )
    stub = _StubRetriever(lambda q, k: [disclosure_hit], sources=sources)
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=stub,  # type: ignore[arg-type]
    )
    assert ctx.citations == []
    assert isinstance(generate_daily_memo(ctx, use_llm=False), InsufficientRegulatoryEvidence)


def test_non_regulation_hit_dropped_even_if_retriever_ignores_filter() -> None:
    from rag.retriever import Hit
    sources = {
        "qd87_2017_ubck": {"kind": "regulation", "issued": "2017-01-25", "doc_title": "Quy chế ký quỹ", "doc_number": "87/QĐ-UBCK"},
        "hbs_disclosure_2026": {"kind": "disclosure", "doc_title": "HBS CBTT", "doc_number": "CBTT-1"},
    }
    leak = Hit(
        chunk={"chunk_id": "hbs_disclosure_2026:1", "doc_id": "hbs_disclosure_2026", "citation": "HBS CBTT",
               "text": "HBS không đủ điều kiện ký quỹ."},
        score=9.0, bm25_rank=1, source=sources["hbs_disclosure_2026"],
    )
    stub = _StubRetriever(lambda q, k: [leak], sources=sources)
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=stub,  # type: ignore[arg-type]
    )
    assert all(c.doc_id != "hbs_disclosure_2026" for c in ctx.citations)


def test_swapped_margin_call_and_force_sell_counts_are_rejected() -> None:
    """Both figures are individually grounded, but bound to the wrong measures -> the guard must reject."""
    rows = []
    for i in range(3):
        rows.append({"account_id": f"CUSTMC{i}", "status_now": "MARGIN_CALL", "status_stress": "MARGIN_CALL",
                     "shortfall_vnd": 1_000_000_000, "newly_crossing": False, "zero_capacity": False, "data_quality": "OK"})
    rows.append({"account_id": "CUSTFS0", "status_now": "FORCE_SELL", "status_stress": "FORCE_SELL",
                 "shortfall_vnd": 2_000_000_000, "newly_crossing": False, "zero_capacity": False, "data_quality": "OK"})
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=rows,
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    ew = ctx.prompt_facts["early_warning"]
    assert (ew["margin_call_count"], ew["force_sell_count"]) == (3, 1)
    from risk.desk.memo import collect_bound_measure_values

    def _sections(body: str) -> list[dict[str, str]]:
        return [
            {"id": "market_overview", "body": "Phiên 2026-12-11."},
            {"id": "proposals_and_decisions", "body": "Không có thay đổi."},
            {"id": "early_warning_calls", "body": body},
            {"id": "disclosures_and_watch", "body": "Không có sự kiện."},
            {"id": "regulatory_basis", "body": "Theo [1]."},
        ]

    allowed = collect_memo_allowed_numbers(ctx)
    bound = collect_bound_measure_values(ctx.prompt_facts)
    good = validate_memo_output(_sections("Có 3 tài khoản gọi ký quỹ và 1 tài khoản giải chấp."), allowed, ctx.citations, bound_values=bound)
    swapped = validate_memo_output(_sections("Có 1 tài khoản gọi ký quỹ và 3 tài khoản giải chấp."), allowed, ctx.citations, bound_values=bound)
    assert not any("margin_call_count" in r or "force_sell_count" in r for r in good.rejected_numbers)
    assert "margin_call_count=1" in swapped.rejected_numbers
    assert "force_sell_count=3" in swapped.rejected_numbers
    assert not swapped.passed


def test_shortfall_delta_withheld_when_valuation_coverage_incomplete() -> None:
    """An account that loses its valuation must not show up as a portfolio shortfall reduction."""
    prev = [{"account_id": "CUSTA1", "status_now": "MARGIN_CALL", "status_stress": "MARGIN_CALL",
             "shortfall_vnd": 5_000_000_000, "newly_crossing": False, "zero_capacity": False, "data_quality": "OK"}]
    cur = [{"account_id": "CUSTA1", "status_now": "DATA_MISSING", "status_stress": "DATA_MISSING",
            "shortfall_vnd": None, "newly_crossing": False, "zero_capacity": False, "data_quality": "DATA_MISSING"}]
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=cur,
        prev_call_rows=prev,
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    ew = ctx.prompt_facts["early_warning"]
    assert ew["delta_shortfall_bn_vnd"] is None
    assert ew["shortfall_delta_comparable"] is False
    assert ew["shortfall_scope"] == "priced_accounts_only"
    draft = generate_daily_memo(ctx, use_llm=False)
    assert isinstance(draft, MemoDraft)
    assert "giảm 5.00" not in draft.rendered_markdown
    assert "chưa so sánh được" in draft.rendered_markdown


def test_serialized_false_flags_do_not_increase_risk_counts() -> None:
    from risk.desk.memo import _aggregate_call_rows

    base = {"status_now": "MARGIN_CALL", "status_stress": "MARGIN_CALL", "shortfall_vnd": 1_000_000, "data_quality": "OK"}
    summary, _ = _aggregate_call_rows([
        {**base, "account_id": "CUSTB1", "newly_crossing": "false", "zero_capacity": "False"},
        {**base, "account_id": "CUSTB2", "newly_crossing": "true", "zero_capacity": 0},
        {**base, "account_id": "CUSTB3", "newly_crossing": "maybe", "zero_capacity": False},
    ])
    assert summary["newly_crossing_count"] == 1
    assert summary["zero_capacity_count"] == 0
    assert summary["data_missing_count"] == 1  # unparseable flag -> flagged as missing, not counted as risk


def test_unknown_proposal_action_not_counted_and_not_listed_as_actionable() -> None:
    props = _sample_proposals()
    odd = dict(props[0])
    odd["ticker"] = "ZZQ"
    odd["action"] = "freeze_forever"
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=[*props, odd],
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    ps = ctx.prompt_facts["proposals"]
    assert ps["invalid_action_count"] == 1
    assert all(item["ticker"] != "ZZQ" for item in ps.get("top_actionable", []))


def test_small_shortfall_not_rendered_as_zero() -> None:
    rows = [{"account_id": "CUSTS1", "status_now": "MARGIN_CALL", "status_stress": "MARGIN_CALL",
             "shortfall_vnd": 1_000_000, "newly_crossing": False, "zero_capacity": False, "data_quality": "OK"}]
    ctx = build_memo_context(
        date(2026, 12, 11),
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=rows,
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    assert ctx.prompt_facts["early_warning"]["total_shortfall_bn_vnd"] == pytest.approx(0.001)
    draft = generate_daily_memo(ctx, use_llm=False)
    assert isinstance(draft, MemoDraft)
    assert "0.001 tỷ VND" in draft.rendered_markdown
    assert "0.00 tỷ VND" not in draft.rendered_markdown


def test_default_retriever_uses_query_embeddings_when_key_available(monkeypatch: pytest.MonkeyPatch) -> None:
    import risk.desk.memo as memo_mod

    class _FakeEmbedder:
        def __init__(self, key: str) -> None:
            self.key = key

        def embed_query(self, text: str):
            raise RuntimeError("offline test")

    monkeypatch.setattr(memo_mod, "get_gemini_api_key", lambda: "test-key")
    import rag.embeddings as emb_mod

    monkeypatch.setattr(emb_mod, "GeminiEmbedder", _FakeEmbedder)
    r = memo_mod._default_memo_retriever("hybrid")
    assert r.embed_query is not None
    monkeypatch.setattr(memo_mod, "get_gemini_api_key", lambda: "")
    assert memo_mod._default_memo_retriever("hybrid").embed_query is None
    assert memo_mod._default_memo_retriever("bm25").embed_query is None


def _cit(ref: int, text: str, doc_number: str = "87/QĐ-UBCK", citation: str = "87/QĐ-UBCK, Điều 7"):
    from risk.desk.contracts import MemoCitation

    return MemoCitation(ref=ref, chunk_id=f"c{ref}", doc_id="qd87_2017_ubck", citation=citation,
                        doc_title=None, doc_number=doc_number, issuer=None, url=None, accessed=None,
                        status_note=None, text=text, score=1.0, bm25_rank=1, vector_rank=None)


def test_eligibility_claim_citing_maintenance_passage_is_rejected() -> None:
    maint = _cit(1, "Tỷ lệ ký quỹ duy trì do công ty chứng khoán quy định nhưng không thấp hơn 30%.")
    sections = [
        {"id": "market_overview", "body": "Phiên ổn định."},
        {"id": "proposals_and_decisions", "body": "Mã HBS không đủ điều kiện giao dịch ký quỹ theo [1]."},
        {"id": "early_warning_calls", "body": "Không có cảnh báo."},
        {"id": "disclosures_and_watch", "body": "Không có sự kiện."},
        {"id": "regulatory_basis", "body": "Theo [1]."},
    ]
    res = validate_memo_output(sections, ["30", "1"], [maint])
    assert not res.passed
    assert any("eligibility" in e for e in res.citation_errors)

    elig = _cit(2, "Chứng khoán không đủ điều kiện giao dịch ký quỹ bao gồm chứng khoán bị cảnh báo.",
                citation="1205/QĐ-UBCK, Điều 1", doc_number="1205/QĐ-UBCK")
    sections[1] = {"id": "proposals_and_decisions", "body": "Mã HBS không đủ điều kiện giao dịch ký quỹ theo [2]."}
    ok = validate_memo_output(sections, ["30", "1", "2"], [maint, elig])
    assert not any("eligibility" in e for e in ok.citation_errors)


def test_entry_into_force_article_is_not_eligibility_evidence() -> None:
    from risk.desk.memo import _pick_eligibility_citation_ref

    eif = _cit(1, "Quyết định này có hiệu lực kể từ ngày ký.", doc_number="1205/QĐ-UBCK",
               citation="1205/QĐ-UBCK, Điều 3")
    assert _pick_eligibility_citation_ref([eif]) is None
    sub = _cit(2, "Chứng khoán không đủ điều kiện giao dịch ký quỹ bao gồm chứng khoán bị cảnh báo.",
               doc_number="1205/QĐ-UBCK", citation="1205/QĐ-UBCK, Điều 1")
    assert _pick_eligibility_citation_ref([eif, sub]) == 2


def test_stale_or_undated_previous_snapshot_reports_comparison_unavailable() -> None:
    week_old = [{**r, "as_of": "2026-12-04"} for r in _sample_prev_proposals()]
    undated = [{k: v for k, v in r.items() if k != "as_of"} for r in _sample_prev_proposals()]
    for prev in (week_old, undated):
        ctx = build_memo_context(
            date(2026, 12, 11),
            proposals=_sample_proposals(),
            decisions=_sample_decisions(),
            prev_proposals=prev,
            call_rows=_sample_call_rows(4),
            disclosures=_sample_disclosures(),
            official_lists=_sample_official_lists(),
            retriever=_offline_retriever(),
        )
        ps = ctx.prompt_facts["proposals"]
        assert ps["has_previous_session"] is False
        assert ps["delta_actionable_count"] is None
        assert ps["previous_session_unavailable_reason"]

    with pytest.raises(ValueError, match="without an explicit as_of"):
        build_memo_context(
            date(2026, 12, 11),
            proposals=[{k: v for k, v in _sample_proposals()[0].items() if k != "as_of"}],
            decisions=[],
            call_rows=_sample_call_rows(2),
            retriever=_offline_retriever(),
        )


def test_decisions_need_positive_session_attribution() -> None:
    from risk.desk.memo import _summarize_proposals_and_decisions

    props = [{**r, "id": f"p{i}"} for i, r in enumerate(_sample_proposals())]
    decisions = [
        {"proposal_id": "p0", "action": "approve", "created_at": "2026-12-11T03:00:00Z"},   # linked, current -> counts
        {"proposal_id": "zzz", "action": "approve", "created_at": "2026-12-11T03:00:00Z"},  # linked elsewhere -> no
        {"action": "approve"},                                                               # undated, unlinked -> no
        {"action": "override", "as_of": "2026-12-11"},                                       # unlinked, session-dated -> counts
    ]
    _, dec, _ = _summarize_proposals_and_decisions(props, decisions, None, date(2026, 12, 11), 10)
    assert (dec["approve_count"], dec["override_count"], dec["unattributed_decision_count"]) == (1, 1, 1)

    # Empty current proposal set: a same-day decision linked to some other proposal must not count.
    _, dec2, _ = _summarize_proposals_and_decisions(
        [], [{"proposal_id": "p0", "action": "approve", "created_at": "2026-12-11T03:00:00Z"}], None, date(2026, 12, 11), 10
    )
    assert dec2["total_decisions"] == 0


# ---------------------------------------------------------------------------
# Review round 4 HIGH regressions
# ---------------------------------------------------------------------------
def _ctx_with(**overrides: Any):
    kwargs: dict[str, Any] = dict(
        proposals=_sample_proposals(),
        decisions=_sample_decisions(),
        call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(),
        official_lists=_sample_official_lists(),
        retriever=_offline_retriever(),
    )
    kwargs.update(overrides)
    return build_memo_context(date(2026, 12, 11), **kwargs)


def test_missing_official_coverage_is_not_a_regulatory_removal() -> None:
    props = [
        {
            "ticker": "XYZ", "exchange": "UPCOM", "as_of": "2026-12-11", "action": "remove",
            "current_ratio_pct": 30, "proposed_ratio_pct": 0, "p_ineligible_next": 0.9,
            "reasons": [
                {"code": "model_remove", "message": "model probability above threshold"},
                {"code": "missing_official_list_coverage", "message": "No verified exchange full-list coverage"},
            ],
        }
    ]
    ctx = _ctx_with(proposals=props, decisions=[])
    assert ctx.prompt_facts["proposals"]["remove_count"] == 1
    assert ctx.prompt_facts["proposals"]["regulatory_remove_count"] == 0
    assert ctx.prompt_facts["proposals"]["top_actionable"][0]["is_regulatory"] is False


def test_duplicate_disclosure_index_labels_cannot_admit_future_events() -> None:
    past = _sample_disclosures()
    future = pd.DataFrame(
        [{"event_date": "2026-12-20", "ticker": "FUT", "exchange": "HOSE", "event_type": "suspension",
          "detail": "future", "source_url": "https://x", "fetched_at": "2026-12-20T08:00:00Z"}] * 2
    )
    mixed = pd.concat([past, future])  # index labels 0,1,0,1 overlap
    ctx = _ctx_with(disclosures=mixed)
    discs = ctx.prompt_facts["disclosures"]
    assert discs["total_disclosures_in_window"] == 2
    assert all(ev["ticker"] != "FUT" for ev in discs["recent"])


def test_call_snapshot_session_dates_are_validated() -> None:
    from risk.desk.memo import build_memo_context as strict

    base = dict(
        proposals=_sample_proposals(), decisions=[], call_rows=_sample_call_rows(4),
        disclosures=_sample_disclosures(), official_lists=_sample_official_lists(), retriever=_offline_retriever(),
    )
    with pytest.raises(ValueError, match="session date is unknown"):
        strict(date(2026, 12, 11), **base)
    with pytest.raises(ValueError, match="does not match target"):
        strict(date(2026, 12, 11), call_rows_as_of=date(2026, 12, 12), **base)
    # A week-old previous snapshot is never compared as "the previous session".
    ctx = strict(
        date(2026, 12, 11), call_rows_as_of=date(2026, 12, 11),
        prev_call_rows=_sample_call_rows(2), prev_call_rows_as_of=date(2026, 12, 4), **base,
    )
    ew = ctx.prompt_facts["early_warning"]
    assert ew["has_previous_session"] is False
    assert ew["delta_warning_count"] is None
    assert "2026-12-04" in ew["previous_session_unavailable_reason"]
    with pytest.raises(ValueError, match="strictly before"):
        strict(
            date(2026, 12, 11), call_rows_as_of=date(2026, 12, 11),
            prev_call_rows=_sample_call_rows(2), prev_call_rows_as_of=date(2026, 12, 11), **base,
        )


def test_retrieval_excludes_regulations_issued_after_the_memo_date() -> None:
    from rag.retriever import Hit

    sources = {
        "qd87_2017_ubck": {"doc_id": "qd87_2017_ubck", "kind": "regulation", "issued": "2017-01-25",
                           "accessed": "2026-12-06", "status_note": "Đã được sửa đổi năm 2025"},
        "hose_2025": {"doc_id": "hose_2025", "kind": "regulation", "issued": "2025-04-26"},
        "hnx_2025": {"doc_id": "hnx_2025", "kind": "regulation", "issued": "2025-05"},
    }
    seen_filters: list[list[str]] = []

    def _hits(doc_id: str) -> Hit:
        return Hit(
            chunk={"chunk_id": f"{doc_id}:1", "doc_id": doc_id, "citation": doc_id,
                   "text": "Chứng khoán không đủ điều kiện giao dịch ký quỹ."},
            score=1.0, bm25_rank=1, source=sources[doc_id],
        )

    class _Rec(_StubRetriever):
        def search(self, query: str, k: int = 5, mode: str = "hybrid", **kwargs: Any) -> dict[str, Any]:
            seen_filters.append(list(kwargs.get("doc_ids") or []))
            return {"query": query, "mode_used": "bm25", "hits": [_hits(d) for d in sources]}

    ctx = build_memo_context(
        date(2024, 6, 3), proposals=[], decisions=[], call_rows=[], retriever=_Rec(lambda q, k: [], sources=sources),
    )
    assert seen_filters and all(f == ["qd87_2017_ubck"] for f in seen_filters)
    assert {c.doc_id for c in ctx.citations} == {"qd87_2017_ubck"}
    # The access-date status note (later amendments) is not visible to a 2024 memo.
    assert all(c.status_note is None for c in ctx.citations)


def test_decision_counts_and_signed_deltas_are_bound_to_their_measures() -> None:
    from risk.desk.memo import collect_bound_measure_values

    ctx = _ctx_with(
        decisions=[{"action": "approve"}, {"action": "override"}],  # undated + unlinked -> not counted
        prev_call_rows=_sample_call_rows(6),
    )
    facts = ctx.prompt_facts
    assert facts["decisions"]["total_decisions"] == 0
    bound = collect_bound_measure_values(facts)
    allowed = collect_memo_allowed_numbers(ctx)
    base_sections = {
        "market_overview": "Phiên 2026-12-11.",
        "proposals_and_decisions": "Bàn rủi ro ghi nhận 1 phê duyệt và 1 ghi đè.",
        "early_warning_calls": "Tổng hợp tài khoản cảnh báo sớm.",
        "disclosures_and_watch": "Không có sự kiện mới.",
        "regulatory_basis": "Theo tài liệu [1].",
    }
    res = validate_memo_output(
        [{"id": k, "body": v} for k, v in base_sections.items()], allowed, ctx.citations, bound_values=bound
    )
    assert not res.passed
    assert "approve_count=1" in res.rejected_numbers and "override_count=1" in res.rejected_numbers

    delta = facts["early_warning"]["delta_warning_count"]
    assert delta is not None and delta != 0
    flipped = "tăng" if delta < 0 else "giảm"
    sections = dict(base_sections, proposals_and_decisions="Không có quyết định trong phiên.",
                    early_warning_calls=f"Nhóm cảnh báo sớm {flipped} {abs(delta)} tài khoản.")
    res2 = validate_memo_output(
        [{"id": k, "body": v} for k, v in sections.items()], allowed, ctx.citations, bound_values=bound
    )
    assert any(r.startswith("warning_count:") for r in res2.rejected_numbers)
    # Section numbering (1..5) is not a free-floating allowed number.
    from risk.desk.memo import MemoContext

    bare = MemoContext(as_of=date(2026, 12, 11), prompt_facts={}, citations=[], mode_used="bm25", prompt_hash="x")
    assert not {"1", "3", "4", "5"} & set(collect_memo_allowed_numbers(bare))


def test_regulatory_basis_prose_and_normative_claims_need_supporting_citations() -> None:
    from rag.retriever import Hit

    src = {"qd87_2017_ubck": {"doc_id": "qd87_2017_ubck", "kind": "regulation", "issued": "2017-01-25"}}
    maint = Hit(
        chunk={"chunk_id": "qd87:7", "doc_id": "qd87_2017_ubck", "citation": "87/QĐ-UBCK, Điều 7",
               "text": "Tỷ lệ ký quỹ duy trì không thấp hơn 30%."},
        score=1.0, bm25_rank=1, source=src["qd87_2017_ubck"],
    )
    ctx = _ctx_with(retriever=_StubRetriever(lambda q, k: [maint], sources=src))
    allowed = collect_memo_allowed_numbers(ctx)
    secs = {
        "market_overview": "Tổng quan phiên.",
        "proposals_and_decisions": "Không có thay đổi.",
        "early_warning_calls": "Không có cảnh báo mới.",
        "disclosures_and_watch": "Không có sự kiện.",
        # Eligibility claim supported only by a maintenance-ratio passage, inside regulatory_basis.
        "regulatory_basis": "Mã HBS không đủ điều kiện giao dịch ký quỹ [1].",
    }
    res = validate_memo_output([{"id": k, "body": v} for k, v in secs.items()], allowed, ctx.citations)
    assert any("eligibility" in e and "regulatory_basis" in e for e in res.citation_errors)

    # Maintenance-ratio assertion with no legal keyword still needs a citation.
    secs2 = dict(secs, regulatory_basis="Theo [1].",
                 early_warning_calls="Tỷ lệ ký quỹ duy trì bắt buộc là 30%.")
    res2 = validate_memo_output([{"id": k, "body": v} for k, v in secs2.items()], allowed, ctx.citations)
    assert any("Uncited regulatory claim in section 'early_warning_calls'" in e for e in res2.citation_errors)

    # The deterministic bibliography itself still validates.
    draft = build_deterministic_memo(ctx)
    assert isinstance(draft, MemoDraft) and draft.guard_meta.guard_passed


def test_unicode_equivalent_account_ids_are_redacted() -> None:
    import unicodedata as ud

    from risk.desk.memo import _contains_account_pii, _redact_account_identifiers

    nfd_id = ud.normalize("NFD", "KHÁCH01")
    nfc_text = "Ghi chú về KHÁCH01 trong công bố"
    assert "KHÁCH01" not in _redact_account_identifiers(nfc_text, [nfd_id])
    assert _contains_account_pii(nfc_text, forbidden_ids=[nfd_id])
    # Full-width digits are compatibility-equivalent to the numeric ID.
    assert _contains_account_pii("khách hàng ７７１２３", forbidden_ids=["77123"])


def test_memo_context_never_serializes_account_ids() -> None:
    import copy
    import dataclasses
    import pickle

    ctx = _ctx_with()
    assert len(ctx.known_account_ids) == 4
    dumped = json.dumps(dataclasses.asdict(ctx), ensure_ascii=False, default=str)
    assert "ACC_0001" not in dumped and "ACC_000" not in repr(ctx) and "ACC_000" not in str(ctx.known_account_ids)
    assert copy.deepcopy(ctx.known_account_ids) is ctx.known_account_ids
    with pytest.raises(TypeError):
        pickle.dumps(ctx)


def test_single_margin_call_account_with_numeric_id_one_builds_deterministic_memo() -> None:
    row = {
        "account_id": "1", "status_now": "MARGIN_CALL", "status_stress": "MARGIN_CALL",
        "data_quality": "OK", "shortfall_vnd": 100_000_000, "newly_crossing": False, "zero_capacity": False,
    }
    ctx = _ctx_with(call_rows=[row], decisions=[])
    assert ctx.prompt_facts["early_warning"]["margin_call_count"] == 1
    draft = build_deterministic_memo(ctx)
    assert isinstance(draft, MemoDraft) and draft.guard_meta.guard_passed
    assert "tài khoản: 1" not in draft.rendered_markdown


# ---------------------------------------------------------------------------
# Review round 5 HIGH regressions
# ---------------------------------------------------------------------------
def test_account_ids_in_structured_fields_and_keys_fail_closed() -> None:
    from risk.desk.memo import _assert_no_account_pii

    props = [{**_sample_proposals()[0], "exchange": "KH77"}]
    ctx = _ctx_with(proposals=props, decisions=[],
                    call_rows=[{**_mapping_call_row("KH77"), "status_now": "OK", "status_stress": "OK"}])
    assert ctx.prompt_facts["proposals"]["top_actionable"][0]["exchange"] == "UNKNOWN"
    assert "KH77" not in json.dumps(ctx.prompt_facts, ensure_ascii=False)
    with pytest.raises(ValueError):
        _assert_no_account_pii({"by_exchange": {"KH77": 1}}, forbidden_ids=["KH77"])
    with pytest.raises(ValueError):
        _assert_no_account_pii({"ticker": "KH77"}, forbidden_ids=["KH77"])


def _mapping_call_row(account_id: str, **over: Any) -> dict[str, Any]:
    row = {"account_id": account_id, "status_now": "MARGIN_CALL", "status_stress": "MARGIN_CALL",
           "data_quality": "OK", "shortfall_vnd": 100_000_000, "newly_crossing": False, "zero_capacity": False}
    row.update(over)
    return row


def test_superseded_revisions_and_carried_over_decisions_are_not_counted() -> None:
    from risk.desk.memo import _summarize_proposals_and_decisions

    base = _sample_proposals()[0]
    props = [
        {**base, "id": "old", "revision": 1, "status": "superseded", "action": "remove"},
        {**base, "id": "new", "revision": 2, "status": "proposed", "action": "cut_ratio"},
    ]
    decisions = [
        {"proposal_id": "new", "proposal_revision": 2, "action": "approve", "created_at": "2026-12-11T03:00:00Z"},
        {"proposal_id": "old", "proposal_revision": 1, "action": "override", "created_at": "2026-12-11T02:00:00Z"},
        # Carried-over proposal id, decided in the previous session.
        {"proposal_id": "new", "proposal_revision": 2, "action": "override", "created_at": "2026-12-10T03:00:00Z"},
        # Decision on another revision of the same proposal id.
        {"proposal_id": "new", "proposal_revision": 1, "action": "override", "created_at": "2026-12-11T03:00:00Z"},
    ]
    ps, dec, _ = _summarize_proposals_and_decisions(props, decisions, None, date(2026, 12, 11), 10)
    assert ps["total_proposals"] == 1 and ps["remove_count"] == 0 and ps["cut_ratio_count"] == 1
    assert (dec["approve_count"], dec["override_count"]) == (1, 0)
    assert dec["unattributed_decision_count"] == 1

    conflicting = [{**base, "id": "a", "revision": 2}, {**base, "id": "b", "revision": 2, "action": "restore"}]
    with pytest.raises(ValueError, match="without distinct revisions"):
        _summarize_proposals_and_decisions(conflicting, [], None, date(2026, 12, 11), 10)


def test_partially_dated_call_rows_fail_closed() -> None:
    from risk.desk.memo import build_memo_context as strict

    rows = [_mapping_call_row("A1", as_of="2026-12-11"), _mapping_call_row("A2")]
    with pytest.raises(ValueError, match="mixes dated and undated"):
        strict(date(2026, 12, 11), proposals=[], decisions=[], call_rows=rows, retriever=_offline_retriever())


def test_regulations_apply_from_their_effective_date_not_issuance() -> None:
    from risk.desk.memo import _regulation_doc_ids_at

    sources = {
        "tt120_2020": {"kind": "regulation", "issued": "2020-12-31",
                       "status_note": "Hiệu lực từ 15/02/2021; được sửa đổi bởi 68/2024/TT-BTC."},
        "qd87_2017_ubck": {"kind": "regulation", "issued": "2017-01-25", "status_note": "Hiệu lực từ 01/04/2017."},
    }
    assert _regulation_doc_ids_at(sources, date(2021, 1, 15)) == ["qd87_2017_ubck"]
    assert _regulation_doc_ids_at(sources, date(2021, 2, 15)) == ["qd87_2017_ubck", "tt120_2020"]
    assert _regulation_doc_ids_at(sources, date(2017, 3, 1)) == []


def test_direction_with_adverbs_percent_and_exchange_scope_is_bound() -> None:
    from risk.desk.memo import _bound_measure_violations, collect_bound_measure_values

    facts = {"early_warning": {
        "margin_call_count": 3, "delta_margin_call_count": -1,
        "by_exchange": {"HNX": {"margin_call_count": 1}, "HOSE": {"margin_call_count": 2}},
    }}
    b = collect_bound_measure_values(facts)
    assert _bound_measure_violations("Số tài khoản gọi ký quỹ giảm nhẹ 1 so với phiên trước.", b) == []
    assert _bound_measure_violations("Số tài khoản gọi ký quỹ tăng nhẹ 1.", b)
    assert _bound_measure_violations("Số tài khoản gọi ký quỹ so với phiên trước tăng lên 1.", b)
    assert _bound_measure_violations("Gọi ký quỹ tăng 1%.", b)
    # Portfolio total vs one exchange.
    assert _bound_measure_violations("Toàn danh mục có 1 tài khoản gọi ký quỹ.", b)
    assert _bound_measure_violations("Toàn danh mục có 3 tài khoản gọi ký quỹ.", b) == []
    assert _bound_measure_violations("Phân bổ theo sàn: HNX: 1 gọi ký quỹ; HOSE: 2 gọi ký quỹ.", b) == []
    assert _bound_measure_violations("Phân bổ theo sàn: HNX: 2 gọi ký quỹ.", b)


def test_cited_specifics_must_be_in_the_cited_passage() -> None:
    from rag.retriever import Hit

    src = {"qd87_2017_ubck": {"doc_id": "qd87_2017_ubck", "kind": "regulation", "issued": "2017-01-25",
                              "doc_number": "87/QĐ-UBCK"}}
    maint = Hit(
        chunk={"chunk_id": "qd87:7", "doc_id": "qd87_2017_ubck", "citation": "87/QĐ-UBCK, Điều 7",
               "text": "Tỷ lệ ký quỹ duy trì không thấp hơn 30%."},
        score=1.0, bm25_rank=1, source=src["qd87_2017_ubck"],
    )
    ctx = _ctx_with(retriever=_StubRetriever(lambda q, k: [maint], sources=src))
    allowed = collect_memo_allowed_numbers(ctx) + ["40", "9", "50"]
    base = {
        "market_overview": "Tổng quan phiên.", "proposals_and_decisions": "Không có thay đổi.",
        "early_warning_calls": "Không có cảnh báo mới.", "disclosures_and_watch": "Không có sự kiện.",
        "regulatory_basis": "Theo [1].",
    }

    def _errs(**over: str) -> list[str]:
        secs = dict(base, **over)
        return validate_memo_output([{"id": k, "body": v} for k, v in secs.items()], allowed, ctx.citations).citation_errors

    assert _errs(early_warning_calls="Tỷ lệ ký quỹ duy trì không thấp hơn 30% [1].") == []
    assert any("40%" in e for e in _errs(early_warning_calls="Tỷ lệ ký quỹ duy trì không thấp hơn 40% [1]."))
    assert any("Điều 9" in e for e in _errs(early_warning_calls="Theo Điều 9 của quy chế, tỷ lệ ký quỹ duy trì là 30% [1]."))
    assert any("96/2020/TT-BTC" in e for e in _errs(regulatory_basis="Căn cứ 96/2020/TT-BTC [1]."))
    # Initial-margin rule with no legal keyword still needs a citation.
    assert any("Uncited regulatory claim" in e for e in _errs(early_warning_calls="Tỷ lệ ký quỹ ban đầu tối thiểu là 50%."))


# ---------------------------------------------------------------------------
# Review round 6: LLM path off by default + data HIGH regressions
# ---------------------------------------------------------------------------
def test_memo_defaults_to_deterministic_template_without_touching_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import risk.desk.memo as memo_mod

    def _no_key() -> str:
        raise AssertionError("credential lookup must not run when the LLM path is off")

    def _no_llm(*a: Any, **k: Any) -> dict[str, Any]:
        raise AssertionError("LLM must not be called by default")

    monkeypatch.setattr(memo_mod, "get_gemini_api_key", _no_key)
    ctx = _ctx_with()
    assert ctx.memo_cfg.get("llm_enabled") is False
    res = generate_daily_memo(ctx, generator_fn=_no_llm)
    assert isinstance(res, MemoDraft) and res.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE
    # Explicit opt-in with an injected generator does not resolve credentials either.
    clean = json.dumps({sid: "Tổng quan [1]." for sid in FIXED_MEMO_SECTION_IDS_FOR_TEST}, ensure_ascii=False)
    generate_daily_memo(ctx, use_llm=True, generator_fn=lambda p, **k: {"text": clean, "status": 200})


FIXED_MEMO_SECTION_IDS_FOR_TEST = [sid for sid, _ in FIXED_MEMO_SECTIONS]


def test_row_superseded_today_is_still_yesterdays_effective_revision() -> None:
    from risk.desk.memo import _summarize_proposals_and_decisions

    cur = [{**_sample_proposals()[0], "id": "new", "revision": 2, "action": "cut_ratio",
            "current_ratio_pct": 30, "proposed_ratio_pct": 20}]
    prev = [{**_sample_proposals()[0], "as_of": "2026-12-10", "id": "old", "revision": 1, "action": "remove",
             "status": "superseded", "superseded_at": "2026-12-11T02:00:00Z"}]
    ps, _, _ = _summarize_proposals_and_decisions(cur, [], prev, date(2026, 12, 11), 10)
    assert ps["has_previous_session"] is True
    assert ps["delta_remove_count"] == -1 and ps["delta_cut_ratio_count"] == 1
    # Superseded without a timestamp: yesterday's effective revision is unknown -> no comparison.
    prev2 = [{**prev[0], "superseded_at": None}]
    ps2, _, _ = _summarize_proposals_and_decisions(cur, [], prev2, date(2026, 12, 11), 10)
    assert ps2["has_previous_session"] is False and ps2["previous_session_unavailable_reason"]


def test_citation_evidence_is_checked_for_known_account_ids() -> None:
    from rag.retriever import Hit

    src = {"qd87_2017_ubck": {"doc_id": "qd87_2017_ubck", "kind": "regulation", "issued": "2017-01-25"}}
    leak = Hit(
        chunk={"chunk_id": "qd87:3", "doc_id": "qd87_2017_ubck", "citation": "87/QĐ-UBCK, Điều 3",
               "text": "Chứng khoán không đủ điều kiện giao dịch ký quỹ; ghi chú nội bộ CUST-7788."},
        score=1.0, bm25_rank=1, source=src["qd87_2017_ubck"],
    )
    ctx = _ctx_with(retriever=_StubRetriever(lambda q, k: [leak], sources=src),
                    call_rows=[_mapping_call_row("CUST-7788")], decisions=[])
    assert ctx.citations and all("CUST-7788" not in (c.text or "") for c in ctx.citations)
    assert "CUST-7788" not in build_memo_llm_prompt(ctx)


def test_official_lists_with_duplicate_index_labels_and_future_rows() -> None:
    base = _sample_official_lists()
    future = base.copy()
    future["announce_date"] = "2026-12-20"
    future["effective_date"] = "2026-12-20"
    future["ticker"] = ["FUT1", "FUT2"]
    mixed = pd.concat([base, future])  # index 0,1,0,1
    ctx_a = _ctx_with(official_lists=base)
    ctx_b = _ctx_with(official_lists=mixed)
    assert ctx_a.prompt_facts["official_ineligible"] == ctx_b.prompt_facts["official_ineligible"]


def test_small_shortfall_changes_use_exact_integer_vnd() -> None:
    cur = [_mapping_call_row("A1", shortfall_vnd=51_000)]
    prev = [_mapping_call_row("A1", shortfall_vnd=49_000)]
    ctx = _ctx_with(call_rows=cur, prev_call_rows=prev, decisions=[])
    ew = ctx.prompt_facts["early_warning"]
    assert ew["total_shortfall_vnd"] == 51_000 and ew["delta_shortfall_vnd"] == 2_000
    draft = build_deterministic_memo(ctx)
    assert isinstance(draft, MemoDraft) and draft.guard_meta.guard_passed
    assert "tăng 2000 đồng" in draft.rendered_markdown and "51000 đồng" in draft.rendered_markdown


# ---------------------------------------------------------------------------
# Review round 7 follow-ups (MEDIUM/LOW)
# ---------------------------------------------------------------------------
def test_empty_previous_snapshot_needs_an_explicit_session_date() -> None:
    ctx = _ctx_with(prev_proposals=[])
    ps = ctx.prompt_facts["proposals"]
    assert ps["has_previous_session"] is False and ps["delta_actionable_count"] is None
    assert "So với phiên trước" not in build_deterministic_memo(ctx).rendered_markdown
    ctx2 = _ctx_with(prev_proposals=[], prev_proposals_as_of=date(2026, 12, 10))
    assert ctx2.prompt_facts["proposals"]["has_previous_session"] is True


def test_official_list_coverage_gaps_are_reported() -> None:
    ctx = _ctx_with()
    off = ctx.prompt_facts["official_ineligible"]
    assert off["missing_coverage_exchanges"] == ["HNX"] and off["data_status"] == "partial"
    md = build_deterministic_memo(ctx).rendered_markdown
    assert "Thiếu dữ liệu danh sách đầy đủ của Sở" in md and "sàn HNX do thiếu dữ liệu danh sách gốc" in md
    old = build_memo_context(date(2020, 1, 6), proposals=[], decisions=[], call_rows=[],
                             official_lists=_sample_official_lists(), retriever=_offline_retriever())
    assert old.prompt_facts["official_ineligible"]["missing_coverage_exchanges"] == ["HNX", "HOSE"]


def test_unknown_exchange_bucket_has_its_own_validator_scope() -> None:
    rows = [_mapping_call_row(f"K{i}", exchange=ex) for i, ex in enumerate(["HOSE", "OTC", "HOSE", "HOSE"])]
    rows[1]["status_now"] = rows[1]["status_stress"] = "FORCE_SELL"
    ctx = _ctx_with(call_rows=rows, decisions=[])
    draft = build_deterministic_memo(ctx)
    assert isinstance(draft, MemoDraft) and draft.guard_meta.guard_passed
    assert "UNKNOWN: 0 gọi ký quỹ, 1 giải chấp" in draft.rendered_markdown


def test_llm_flag_strings_fail_closed() -> None:
    def _no_llm(*a: Any, **k: Any) -> dict[str, Any]:
        raise AssertionError("string 'false' must not enable the LLM path")

    cfg = load_desk_workflow_config()
    for raw in ("false", "nonsense"):
        memo_cfg = dict(cfg.get("memo", {}), llm_enabled=raw)
        ctx = _ctx_with(desk_cfg={**cfg, "memo": memo_cfg})
        res = generate_daily_memo(ctx, generator_fn=_no_llm)
        assert isinstance(res, MemoDraft) and res.source_kind == MemoSourceKind.DETERMINISTIC_TEMPLATE


def test_official_list_changes_compare_with_previous_trading_session() -> None:
    lists = _sample_official_lists()
    weekend = lists.iloc[[0]].copy()
    weekend["announce_date"] = weekend["effective_date"] = "2026-12-12"  # Saturday
    weekend["ticker"] = "WKND"
    weekend["list_type"] = "addition"
    monday = build_memo_context(date(2026, 12, 14), proposals=[], decisions=[], call_rows=[],
                                official_lists=pd.concat([lists, weekend], ignore_index=True),
                                retriever=_offline_retriever())
    assert "WKND" in monday.prompt_facts["official_ineligible"]["newly_added_tickers"]


def test_small_per_exchange_shortfall_is_shown_in_dong() -> None:
    ctx = _ctx_with(call_rows=[_mapping_call_row("Z1", exchange="HNX", shortfall_vnd=30_000)], decisions=[])
    md = build_deterministic_memo(ctx).rendered_markdown
    assert "HNX: 1 gọi ký quỹ, 0 giải chấp (30000 đồng)" in md
    assert "(hiện tại hoặc dưới kịch bản căng thẳng)" in md


@pytest.mark.parametrize("field", ["prev_session_date", "prev_proposals_as_of", "prev_call_rows_as_of"])
@pytest.mark.parametrize("offset_days", [0, 3])
def test_previous_session_dates_must_precede_as_of(field: str, offset_days: int) -> None:
    """A same-day or future "previous session" would read list changes / deltas after the cutoff."""
    as_of = date(2026, 12, 11)
    bad = as_of + timedelta(days=offset_days)
    kwargs: dict[str, Any] = {field: bad}
    if field == "prev_proposals_as_of":
        kwargs["prev_proposals"] = []
    with pytest.raises(ValueError, match=f"{field} .* must be strictly before as_of"):
        _build_memo_context_strict(
            as_of,
            proposals=_sample_proposals(),
            decisions=_sample_decisions(),
            call_rows=_sample_call_rows(10),
            call_rows_as_of=as_of,
            prev_call_rows=_sample_prev_call_rows(),
            disclosures=_sample_disclosures(),
            official_lists=_sample_official_lists(),
            retriever=_offline_retriever(),
            **kwargs,
        )
