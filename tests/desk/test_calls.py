"""Task 3 tests: approved-policy account early-warning calls, stress extraction, and book stability."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
import logging
import math
from pathlib import Path
import sys
from typing import Any
import uuid

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.config import load_risk_config
from risk.desk.calls import (
    VND_PER_MILLION,
    VND_PER_QUOTED_CLOSE,
    _detect_call_data_mode,
    build_call_list,
    freeze_synthetic_loan_book,
)
from risk.desk.contracts import (
    CallDataQuality,
    CallRow,
    CallSnapshot,
    CallStatus,
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    PolicyVersion,
)
from risk.desk.proposals import load_desk_workflow_config
from risk.loan_book import generate_synthetic_loan_book
from risk.stress_test import run_custom_stress_test, stress_account_positions


def _make_policy(
    items: list[tuple[str, str, Decimal]],
    *,
    as_of: date = date(2026, 12, 11),
    approved_at: datetime | None = None,
    version_num: int = 1,
    source_kind: PolicySourceKind = PolicySourceKind.BOOTSTRAP,
    ws_id: uuid.UUID | None = None,
    policy_id: uuid.UUID | None = None,
) -> PolicySnapshot:
    ws = ws_id or uuid.uuid4()
    pol = policy_id or uuid.uuid4()
    batch_id = uuid.uuid4() if source_kind == PolicySourceKind.APPROVED_BATCH else None
    approved_by = uuid.uuid4() if source_kind == PolicySourceKind.APPROVED_BATCH else None
    resolved_approved_at = (
        approved_at
        if approved_at is not None
        else datetime(as_of.year, as_of.month, as_of.day, 10, 0, 0, tzinfo=timezone.utc)
    )
    version = PolicyVersion(
        workspace_id=ws,
        id=pol,
        version=version_num,
        batch_id=batch_id,
        as_of=as_of,
        approved_by=approved_by,
        approved_at=resolved_approved_at,
        source_kind=source_kind,
    )
    policy_items = tuple(
        PolicyItem(
            workspace_id=ws,
            policy_id=pol,
            exchange=ex,  # type: ignore[arg-type]
            ticker=tk,
            ratio_pct=ratio,
        )
        for ex, tk, ratio in items
    )
    return PolicySnapshot(version=version, items=policy_items)


def _prices_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def test_market_value_positions_require_freezing_before_price_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_date = date(2026, 12, 10)
    next_date = date(2026, 12, 11)
    policy = _make_policy([("HNX", "SHS", Decimal("50"))], as_of=base_date)
    accounts = [{
        "account_id": "ACC-PRICE-CHANGE",
        "loan_mn_vnd": 340.0,
        "positions": [{"ticker": "SHS", "exchange": "HNX", "market_value_mn_vnd": 1000.0}],
    }]
    prices = _prices_df([
        {"date": base_date, "ticker": "SHS", "exchange": "HNX", "close": 20.0},
        {"date": next_date, "ticker": "SHS", "exchange": "HNX", "close": 10.0},
    ])
    before = json.dumps(accounts, sort_keys=True)
    # A market value alone cannot define a holding across changes in price.
    for as_of in (base_date, next_date):
        with pytest.raises(ValueError, match="requires.*quantity"):
            build_call_list(as_of, accounts, prices, policy, None, None)

    monkeypatch.setattr(
        "risk.desk.calls.generate_synthetic_loan_book",
        lambda *args, **kwargs: {"accounts": accounts, "book_summary": {"seed": 42}},
    )
    book = freeze_synthetic_loan_book([], base_as_of=base_date, base_prices=prices)
    assert book.accounts[0]["positions"][0]["quantity"] == 50_000
    frozen_before = json.dumps(book.accounts, sort_keys=True)
    base = build_call_list(base_date, book.accounts, prices, policy, None, None).rows[0]
    later = build_call_list(next_date, book.accounts, prices, policy, None, None).rows[0]
    assert base.market_collateral_now_vnd == 1_000_000_000
    assert base.status_now == CallStatus.OK
    assert later.market_collateral_now_vnd == 500_000_000
    assert later.approved_collateral_now_vnd == 250_000_000
    assert later.approved_collateral_stress_vnd == 225_000_000
    assert later.loan_vnd == base.loan_vnd == 340_000_000
    assert later.status_now == later.status_stress == CallStatus.FORCE_SELL
    assert later.shortfall_vnd == 182_500_000
    assert json.dumps(accounts, sort_keys=True) == before
    assert json.dumps(book.accounts, sort_keys=True) == frozen_before


def test_calls_reject_undated_prices() -> None:
    policy = _make_policy([("HNX", "SHS", Decimal("50"))])
    accounts = [{
        "account_id": "ACC-UNDATED",
        "loan_vnd": 340_000_000,
        "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
    }]
    prices = _prices_df([{"ticker": "SHS", "exchange": "HNX", "close": 20.0}])
    with pytest.raises(ValueError, match="date"):
        build_call_list(date(2026, 12, 11), accounts, prices, policy, None, None)


@pytest.mark.parametrize("provenance", ["book_id", "run_id"])
@pytest.mark.parametrize("explicit_ids", [False, True])
def test_snapshot_identity_includes_resolved_provenance(
    provenance: str, explicit_ids: bool,
) -> None:
    as_of = date(2026, 12, 11)
    policy = _make_policy([("HNX", "SHS", Decimal("50"))])
    accounts = [{
        "account_id": "ACC-PROVENANCE",
        "loan_vnd": 340_000_000,
        "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
    }]
    prices = _prices_df([{"date": as_of, "ticker": "SHS", "exchange": "HNX", "close": 20.0}])
    ids = {"book_id": uuid.uuid4(), "run_id": uuid.uuid4()} if explicit_ids else {}
    original = build_call_list(as_of, accounts, prices, policy, None, None, **ids)
    retry = build_call_list(as_of, accounts, prices, policy, None, None, **ids)
    resolved_ids = {"book_id": original.book_id, "run_id": original.run_id}
    explicit_retry = build_call_list(as_of, accounts, prices, policy, None, None, **resolved_ids)
    changed_ids = {**resolved_ids, provenance: uuid.uuid4()}
    changed = build_call_list(as_of, accounts, prices, policy, None, None, **changed_ids)
    changed_retry = build_call_list(as_of, accounts, prices, policy, None, None, **changed_ids)
    assert original.id == retry.id == explicit_retry.id
    assert changed.id == changed_retry.id
    assert original.rows == changed.rows
    assert original.id != changed.id


# ---------------------------------------------------------------------------
# 1. Review Focus #3: Approved policy + exchange band + pending ratio ignored
# ---------------------------------------------------------------------------
def test_calls_use_approved_policy_and_exchange_band() -> None:
    """HNX & HOSE VND 1,000,000,000 collateral, VND 340,000,000 debt, approved 50% vs pending 20%.

    Pinned expected numbers:
    - HNX (10% band): approved now 500M, stressed 450M, LTV 0.68 -> 0.75555556 (tol 1e-8),
      status OK -> MARGIN_CALL, shortfall 25,000,000.
    - HOSE (7% band): approved now 500M, stressed 465M, LTV 0.68 -> 0.73118280 (tol 1e-8),
      status OK -> MARGIN_CALL, shortfall 14,500,000.
    - Changing pending/draft ratio leaves all results identical; HNX sorts before HOSE.
    """
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    assert desk_cfg["calls"]["ltv_basis"] == "approved_collateral"
    assert desk_cfg["calls"]["stress_sessions"] == 1

    approved_v1 = _make_policy(
        [
            ("HNX", "SHS", Decimal("50")),
            ("HOSE", "HPG", Decimal("50")),
        ],
        as_of=as_of,
        version_num=1,
    )

    prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0, "volume": 500_000},
            {"date": "2026-12-11", "ticker": "HPG", "exchange": "HOSE", "close": 25.0, "volume": 1_000_000},
        ]
    )

    def _accounts_with_pending_ratio(pending_ratio_pct: int) -> list[dict[str, Any]]:
        # Deliberately put HOSE account before HNX in input order to prove sorting puts HNX first.
        # Include stray pending/draft ratio fields to confirm build_call_list strictly ignores them.
        return [
            {
                "account_id": "ACC-HOSE",
                "loan_vnd": 340_000_000,
                "cash_vnd": 0,
                "positions": [
                    {
                        "ticker": "HPG",
                        "exchange": "HOSE",
                        "quantity": 40_000,  # 40,000 * 25,000 = 1,000,000,000 VND
                        "pending_ratio_pct": pending_ratio_pct,
                        "draft_ratio_pct": pending_ratio_pct,
                    }
                ],
            },
            {
                "account_id": "ACC-HNX",
                "loan_vnd": 340_000_000,
                "cash_vnd": 0,
                "positions": [
                    {
                        "ticker": "SHS",
                        "exchange": "HNX",
                        "quantity": 50_000,  # 50,000 * 20,000 = 1,000,000,000 VND
                        "pending_ratio_pct": pending_ratio_pct,
                        "draft_ratio_pct": pending_ratio_pct,
                    }
                ],
            },
        ]

    snap_draft20 = build_call_list(
        as_of,
        _accounts_with_pending_ratio(20),
        prices,
        approved_v1,
        risk_cfg,
        desk_cfg,
    )
    snap_draft0 = build_call_list(
        as_of,
        _accounts_with_pending_ratio(0),
        prices,
        approved_v1,
        risk_cfg,
        desk_cfg,
    )

    assert isinstance(snap_draft20, CallSnapshot)
    assert snap_draft20.policy_id == approved_v1.version.id
    assert snap_draft20.workspace_id == approved_v1.version.workspace_id
    assert snap_draft20.as_of == as_of
    assert snap_draft20.data_mode == "full_market_live"

    # Pending ratio changes must produce byte-for-byte identical rows and hash.
    assert snap_draft20.rows == snap_draft0.rows
    assert snap_draft20.content_hash == snap_draft0.content_hash

    # Rows sort HNX (shortfall 25M) before HOSE (shortfall 14.5M).
    assert [r.account_id for r in snap_draft20.rows] == ["ACC-HNX", "ACC-HOSE"]

    hnx_row, hose_row = snap_draft20.rows

    # HNX pinned values
    assert hnx_row.loan_vnd == 340_000_000
    assert hnx_row.market_collateral_now_vnd == 1_000_000_000
    assert hnx_row.approved_collateral_now_vnd == 500_000_000
    assert hnx_row.approved_collateral_stress_vnd == 450_000_000
    assert hnx_row.ltv_now == pytest.approx(0.68, abs=1e-8)
    assert hnx_row.ltv_stress == pytest.approx(0.75555556, abs=1e-8)
    assert hnx_row.market_ltv_now == pytest.approx(0.34, abs=1e-8)
    assert hnx_row.market_ltv_stress == pytest.approx(0.37777778, abs=1e-8)
    assert hnx_row.status_now == CallStatus.OK
    assert hnx_row.status_stress == CallStatus.MARGIN_CALL
    assert hnx_row.shortfall_vnd == 25_000_000
    assert hnx_row.newly_crossing is True
    assert hnx_row.zero_capacity is False
    assert hnx_row.data_quality == CallDataQuality.OK
    assert hnx_row.missing_tickers == []

    # HOSE pinned values
    assert hose_row.loan_vnd == 340_000_000
    assert hose_row.market_collateral_now_vnd == 1_000_000_000
    assert hose_row.approved_collateral_now_vnd == 500_000_000
    assert hose_row.approved_collateral_stress_vnd == 465_000_000
    assert hose_row.ltv_now == pytest.approx(0.68, abs=1e-8)
    assert hose_row.ltv_stress == pytest.approx(0.73118280, abs=1e-8)
    assert hose_row.market_ltv_now == pytest.approx(0.34, abs=1e-8)
    assert hose_row.market_ltv_stress == pytest.approx(340_000_000 / 930_000_000, abs=1e-8)
    assert hose_row.status_now == CallStatus.OK
    assert hose_row.status_stress == CallStatus.MARGIN_CALL
    assert hose_row.shortfall_vnd == 14_500_000
    assert hose_row.newly_crossing is True
    assert hose_row.zero_capacity is False
    assert hose_row.data_quality == CallDataQuality.OK
    assert hose_row.missing_tickers == []


# ---------------------------------------------------------------------------
# 2. Exact call/force-sell boundaries, zero capacity, zero debt, VND units
# ---------------------------------------------------------------------------
def test_call_boundaries_zero_capacity_and_units() -> None:
    """Test exact 0.70 / 0.85 boundaries, 0% capacity with positive & zero debt, and VND scaling."""
    assert VND_PER_MILLION == 1_000_000
    assert VND_PER_QUOTED_CLOSE == 1_000

    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()

    policy = _make_policy(
        [
            ("HNX", "SHS", Decimal("50")),
            ("HNX", "HBS", Decimal("0")),
        ],
        as_of=as_of,
    )
    prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {"date": "2026-12-11", "ticker": "HBS", "exchange": "HNX", "close": 10.0},
        ]
    )

    accounts = [
        # Exact call boundary now: 350M / 500M == 0.70 -> MARGIN_CALL now (and under stress)
        {
            "account_id": "ACC-CALL-EXACT",
            "loan_mn_vnd": 350.0,  # engine million -> 350,000,000 VND
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        },
        # Exact force-sell boundary now: 425M / 500M == 0.85 -> FORCE_SELL now (and under stress)
        {
            "account_id": "ACC-FORCE-EXACT",
            "loan_vnd": 425_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        },
        # 0% approved ratio with positive debt -> ltv null, zero_capacity=True, FORCE_SELL
        {
            "account_id": "ACC-ZERO-CAP-DEBT",
            "loan_vnd": 200_000_000,
            "positions": [{"ticker": "HBS", "exchange": "HNX", "quantity": 50_000}],
        },
        # 0% approved ratio with zero debt -> status OK, no Infinity/NaN
        {
            "account_id": "ACC-ZERO-CAP-NODEBT",
            "loan_vnd": 0,
            "positions": [{"ticker": "HBS", "exchange": "HNX", "quantity": 50_000}],
        },
        # Cash-only account at exact 0.70 boundary -> unshocked cash stays 0.70, shortfall 0
        {
            "account_id": "ACC-CASH-ONLY",
            "loan_vnd": 350_000_000,
            "cash_vnd": 500_000_000,
            "positions": [],
        },
    ]

    snap = build_call_list(as_of, accounts, prices, policy, risk_cfg, desk_cfg)
    assert snap.data_mode == "eod_close_proxy"  # no volume/value_vnd columns in prices
    by_id = {r.account_id: r for r in snap.rows}

    call_row = by_id["ACC-CALL-EXACT"]
    assert call_row.loan_vnd == 350_000_000
    assert call_row.market_collateral_now_vnd == 1_000_000_000
    assert call_row.approved_collateral_now_vnd == 500_000_000
    assert call_row.approved_collateral_stress_vnd == 450_000_000
    assert call_row.ltv_now == pytest.approx(0.70, abs=1e-12)
    assert call_row.status_now == CallStatus.MARGIN_CALL
    assert call_row.status_stress == CallStatus.MARGIN_CALL
    assert call_row.newly_crossing is False  # already breached now
    assert call_row.shortfall_vnd == 35_000_000

    force_row = by_id["ACC-FORCE-EXACT"]
    assert force_row.approved_collateral_now_vnd == 500_000_000
    assert force_row.ltv_now == pytest.approx(0.85, abs=1e-12)
    assert force_row.status_now == CallStatus.FORCE_SELL
    assert force_row.status_stress == CallStatus.FORCE_SELL
    assert force_row.newly_crossing is False
    assert force_row.shortfall_vnd == 110_000_000

    zc_debt = by_id["ACC-ZERO-CAP-DEBT"]
    assert zc_debt.market_collateral_now_vnd == 500_000_000
    assert zc_debt.approved_collateral_now_vnd == 0
    assert zc_debt.approved_collateral_stress_vnd == 0
    assert zc_debt.ltv_now is None
    assert zc_debt.ltv_stress is None
    assert zc_debt.market_ltv_now == pytest.approx(0.40, abs=1e-8)
    assert zc_debt.zero_capacity is True
    assert zc_debt.status_now == CallStatus.FORCE_SELL
    assert zc_debt.status_stress == CallStatus.FORCE_SELL
    assert zc_debt.shortfall_vnd == 200_000_000

    zc_nodebt = by_id["ACC-ZERO-CAP-NODEBT"]
    assert zc_nodebt.loan_vnd == 0
    assert zc_nodebt.approved_collateral_now_vnd == 0
    assert zc_nodebt.approved_collateral_stress_vnd == 0
    assert zc_nodebt.status_now == CallStatus.OK
    assert zc_nodebt.status_stress == CallStatus.OK
    assert zc_nodebt.shortfall_vnd == 0
    for metric in (zc_nodebt.ltv_now, zc_nodebt.ltv_stress, zc_nodebt.market_ltv_now, zc_nodebt.market_ltv_stress):
        assert metric is None or math.isfinite(metric)

    cash_row = by_id["ACC-CASH-ONLY"]
    assert cash_row.approved_collateral_now_vnd == 500_000_000
    assert cash_row.approved_collateral_stress_vnd == 500_000_000  # cash unshocked
    assert cash_row.status_now == CallStatus.MARGIN_CALL
    assert cash_row.status_stress == CallStatus.MARGIN_CALL
    assert cash_row.shortfall_vnd == 0

    # Verify JSON serialization contains zero NaN/Infinity tokens.
    dumped = json.dumps(snap.model_dump(mode="json"), allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped


# ---------------------------------------------------------------------------
# 3. Book stability (5,000 accounts, seed 42) & unpriced holdings flagged
# ---------------------------------------------------------------------------
def test_book_is_stable_and_unpriced_holdings_are_flagged() -> None:
    """Seed 42 generates all 5,000 accounts; approvals never regenerate loans; missing prices -> DATA_MISSING."""
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    base_as_of = date(2026, 12, 10)
    next_as_of = date(2026, 12, 11)

    scorecard = [
        {"ticker": "HPG", "sector": "Materials", "exchange": "HOSE", "risk_tier": "A", "adtv_20d_bn_vnd": 400.0, "suggested_margin_ratio": 50, "close": 25.0},
        {"ticker": "FPT", "sector": "Technology", "exchange": "HOSE", "risk_tier": "A", "adtv_20d_bn_vnd": 350.0, "suggested_margin_ratio": 50, "close": 120.0},
        {"ticker": "SSI", "sector": "Financials", "exchange": "HOSE", "risk_tier": "B", "adtv_20d_bn_vnd": 300.0, "suggested_margin_ratio": 40, "close": 30.0},
        {"ticker": "SHS", "sector": "Financials", "exchange": "HNX", "risk_tier": "B", "adtv_20d_bn_vnd": 220.0, "suggested_margin_ratio": 40, "close": 15.0},
        {"ticker": "PVS", "sector": "Energy", "exchange": "HNX", "risk_tier": "B", "adtv_20d_bn_vnd": 180.0, "suggested_margin_ratio": 40, "close": 40.0},
        {"ticker": "HBS", "sector": "Financials", "exchange": "HNX", "risk_tier": "C", "adtv_20d_bn_vnd": 40.0, "suggested_margin_ratio": 30, "close": 10.0},
    ]

    base_prices = _prices_df(
        [
            {"date": "2026-12-10", "ticker": r["ticker"], "exchange": r["exchange"], "close": r["close"], "volume": 100_000}
            for r in scorecard
        ]
    )

    ws_id = uuid.uuid4()
    frozen_book = freeze_synthetic_loan_book(
        scorecard,
        base_as_of=base_as_of,
        base_prices=base_prices,
        workspace_id=ws_id,
        risk_cfg=risk_cfg,
    )
    assert frozen_book.seed == 42
    assert len(frozen_book.accounts) == 5_000

    # Verify full 5,000 accounts (NOT 400 sample) match generate_synthetic_loan_book loans exactly.
    raw_book = generate_synthetic_loan_book(scorecard, risk_cfg=risk_cfg)
    assert len(raw_book["accounts"]) == 5_000
    assert frozen_book.accounts[0]["loan_vnd"] == int(round(raw_book["accounts"][0]["loan_mn_vnd"] * 1_000_000))
    assert frozen_book.accounts[-1]["account_id"] == "ACC-5000"

    # Evaluate frozen book under policy v1, then approve policy v2 cutting HBS 30% -> 0%:
    # Loans and market collateral must stay IDENTICAL; only approved collateral / warnings change.
    policy_v1 = _make_policy(
        [(r["exchange"], r["ticker"], Decimal(str(r["suggested_margin_ratio"]))) for r in scorecard],
        as_of=base_as_of,
        version_num=1,
        ws_id=ws_id,
    )
    policy_v2 = _make_policy(
        [
            (r["exchange"], r["ticker"], Decimal("0") if r["ticker"] == "HBS" else Decimal(str(r["suggested_margin_ratio"])))
            for r in scorecard
        ],
        as_of=next_as_of,
        version_num=2,
        source_kind=PolicySourceKind.APPROVED_BATCH,
        ws_id=ws_id,
    )

    # Snapshot accounts before & after calls to confirm immutability (no regeneration).
    before_json = json.dumps(frozen_book.accounts, sort_keys=True)
    snap_v1 = build_call_list(base_as_of, frozen_book.accounts, base_prices, policy_v1, risk_cfg, desk_cfg)
    snap_v2 = build_call_list(next_as_of, frozen_book.accounts, base_prices, policy_v2, risk_cfg, desk_cfg)
    after_json = json.dumps(frozen_book.accounts, sort_keys=True)
    assert before_json == after_json

    assert len(snap_v1.rows) == 5_000
    assert len(snap_v2.rows) == 5_000
    v1_map = {r.account_id: r for r in snap_v1.rows}
    v2_map = {r.account_id: r for r in snap_v2.rows}
    for acc_id in v1_map:
        assert v1_map[acc_id].loan_vnd == v2_map[acc_id].loan_vnd
        assert v1_map[acc_id].market_collateral_now_vnd == v2_map[acc_id].market_collateral_now_vnd
        assert v2_map[acc_id].approved_collateral_now_vnd <= v1_map[acc_id].approved_collateral_now_vnd

    # Missing price test: omit HBS from next_as_of prices (or only give a future date > as_of).
    # Unpriced accounts MUST go to DATA_MISSING with missing_tickers=["HBS"], never OK!
    missing_prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": r["ticker"], "exchange": r["exchange"], "close": r["close"], "volume": 100_000}
            for r in scorecard
            if r["ticker"] != "HBS"
        ]
        + [
            # Future price AFTER as_of must be ignored (zero look-ahead)
            {"date": "2026-12-14", "ticker": "HBS", "exchange": "HNX", "close": 10.0, "volume": 100_000},
        ]
    )
    small_accounts = [
        {
            "account_id": "ACC-UNPRICED-LOW-DEBT",
            "loan_vnd": 10_000_000,  # tiny debt — must NOT appear as safe OK!
            "positions": [{"ticker": "HBS", "exchange": "HNX", "quantity": 50_000}],
        },
        {
            "account_id": "ACC-UNPRICED-ZERO-DEBT",
            "loan_vnd": 0,
            "positions": [{"ticker": "HBS", "exchange": "HNX", "quantity": 50_000}],
        },
        {
            "account_id": "ACC-PRICED-SAFE",
            "loan_vnd": 100_000_000,
            "positions": [{"ticker": "HPG", "exchange": "HOSE", "quantity": 40_000}],
        },
        {
            "account_id": "ACC-PRICED-CALL",
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 66_666.666667}],
        },
    ]
    snap_missing = build_call_list(next_as_of, small_accounts, missing_prices, policy_v1, risk_cfg, desk_cfg)
    # Warnings first, then separate DATA_MISSING group, then OK.
    ordered_ids = [r.account_id for r in snap_missing.rows]
    assert ordered_ids == [
        "ACC-PRICED-CALL",
        "ACC-UNPRICED-LOW-DEBT",
        "ACC-UNPRICED-ZERO-DEBT",
        "ACC-PRICED-SAFE",
    ]
    for acc_id in ("ACC-UNPRICED-LOW-DEBT", "ACC-UNPRICED-ZERO-DEBT"):
        row = next(r for r in snap_missing.rows if r.account_id == acc_id)
        assert row.data_quality == CallDataQuality.DATA_MISSING
        assert row.status_now == CallStatus.DATA_MISSING
        assert row.status_stress == CallStatus.DATA_MISSING
        assert row.missing_tickers == ["HBS"]
        assert row.ltv_now is None and row.ltv_stress is None
        assert row.market_ltv_now is None and row.market_ltv_stress is None


# ---------------------------------------------------------------------------
# 4. Sorting tie-breakers, zero look-ahead prices, and raw close vs adj_close
# ---------------------------------------------------------------------------
def test_sorting_tie_breakers_and_zero_lookahead_raw_close() -> None:
    """Warnings sort by shortfall desc, FORCE_SELL before MARGIN_CALL, account_id asc; raw close only."""
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()

    policy = _make_policy(
        [
            ("HOSE", "HPG", Decimal("50")),
            ("HNX", "SHS", Decimal("50")),
            ("HNX", "HBS", Decimal("0")),
        ],
        as_of=as_of,
    )
    prices = _prices_df(
        [
            # Raw close is 20.0; adj_close is 10.0 (must use raw close = 20.0, NOT adj_close).
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0, "adj_close": 10.0},
            # Future date 2026-12-14 has a crash price 5.0 (must be ignored at as_of=2026-12-11).
            {"date": "2026-12-14", "ticker": "SHS", "exchange": "HNX", "close": 5.0, "adj_close": 5.0},
            {"date": "2026-12-11", "ticker": "HBS", "exchange": "HNX", "close": 10.0, "adj_close": 10.0},
        ]
    )

    # Craft equal-shortfall tie (25,000,000):
    # - ACC-CALL-B & ACC-CALL-A: MARGIN_CALL with 25M shortfall
    # - ACC-FORCE-TIE: 0% ratio HBS with 25M debt -> FORCE_SELL with 25M shortfall (must sort BEFORE CALL!)
    accounts = [
        {
            "account_id": "ACC-CALL-B",
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        },
        {
            "account_id": "ACC-CALL-A",
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        },
        {
            "account_id": "ACC-FORCE-TIE",
            "loan_vnd": 25_000_000,
            "positions": [{"ticker": "HBS", "exchange": "HNX", "quantity": 50_000}],
        },
    ]

    snap = build_call_list(as_of, accounts, prices, policy, risk_cfg, desk_cfg)
    assert [r.account_id for r in snap.rows] == ["ACC-FORCE-TIE", "ACC-CALL-A", "ACC-CALL-B"]
    assert all(r.shortfall_vnd == 25_000_000 for r in snap.rows)
    assert snap.rows[0].status_stress == CallStatus.FORCE_SELL
    assert snap.rows[1].status_stress == CallStatus.MARGIN_CALL
    assert snap.rows[1].market_collateral_now_vnd == 1_000_000_000  # raw close 20.0, not adj_close 10.0 or future 5.0


# ---------------------------------------------------------------------------
# 5. Extracted stress_account_positions mechanics & BOOK privacy contract
# ---------------------------------------------------------------------------
def test_stress_account_positions_matches_custom_stress_and_never_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Extracted stress_account_positions preserves exact run_custom_stress_test mechanics and logs no IDs."""
    risk_cfg = load_risk_config()
    bands = {k: float(v) for k, v in risk_cfg["price_bands"].items()}
    account = {
        "account_id": "SECRET-ACC-9999",
        "cash_mn_vnd": 100.0,
        "loan_mn_vnd": 600.0,
        "collateral_mn_vnd": 1100.0,
        "positions": [
            {"ticker": "SHS", "sector": "Financials", "exchange": "HNX", "market_value_mn_vnd": 500.0},
            {"ticker": "HPG", "sector": "Materials", "exchange": "HOSE", "market_value_mn_vnd": 500.0},
        ],
    }

    with caplog.at_level(logging.DEBUG):
        stressed = stress_account_positions(
            account,
            ticker_shocks_pct={"SHS": -10.0, "HPG": -7.0},
            price_bands=bands,
            floor_lock_days=1,
            risk_cfg=risk_cfg,
        )
    assert "SECRET-ACC-9999" not in caplog.text

    # HNX -10% -> 450M, HOSE -7% -> 465M, cash unshocked -> 100M, total = 1015M
    assert stressed["stressed_equity_mn_vnd"] == pytest.approx(915.0, abs=1e-9)
    assert stressed["cash_mn_vnd"] == pytest.approx(100.0, abs=1e-9)
    assert stressed["stressed_collateral_mn_vnd"] == pytest.approx(1015.0, abs=1e-9)
    assert stressed["locked_collateral_mn_vnd"] == pytest.approx(915.0, abs=1e-9)
    assert stressed["stressed_ltv"] == pytest.approx(600.0 / 1015.0, abs=1e-9)

    agg = run_custom_stress_test(
        [account],
        shock_pct=0.0,
        floor_lock_days=1,
        ticker_shocks_pct={"SHS": -10.0, "HPG": -7.0},
        price_bands=bands,
        risk_cfg=risk_cfg,
    )
    assert agg["stressed_avg_ltv_pct"] == pytest.approx(round(600.0 / 1015.0 * 100.0, 2), abs=1e-9)


# ---------------------------------------------------------------------------
# 6. CallRow contract invariants reject unsafe DATA_MISSING rows
# ---------------------------------------------------------------------------
def test_call_row_contract_rejects_unpriced_as_ok() -> None:
    with pytest.raises(ValueError):
        CallRow(
            account_id="ACC-BAD",
            loan_vnd=10_000_000,
            market_collateral_now_vnd=0,
            approved_collateral_now_vnd=0,
            approved_collateral_stress_vnd=0,
            ltv_now=None,
            ltv_stress=None,
            market_ltv_now=None,
            market_ltv_stress=None,
            status_now="OK",
            status_stress="OK",
            shortfall_vnd=0,
            newly_crossing=False,
            zero_capacity=False,
            data_quality="DATA_MISSING",
            missing_tickers=["HBS"],
        )

    with pytest.raises(ValueError):
        CallRow(
            account_id="ACC-BAD2",
            loan_vnd=10_000_000,
            market_collateral_now_vnd=100_000_000,
            approved_collateral_now_vnd=50_000_000,
            approved_collateral_stress_vnd=45_000_000,
            ltv_now=0.20,
            ltv_stress=0.22222222,
            market_ltv_now=0.10,
            market_ltv_stress=0.11111111,
            status_now="OK",
            status_stress="OK",
            shortfall_vnd=0,
            newly_crossing=False,
            zero_capacity=False,
            data_quality="OK",
            missing_tickers=["HBS"],
        )


# ---------------------------------------------------------------------------
# 7. Mixed HOSE+HNX+cash+0% account, unapproved ticker default 0%, config guard
# ---------------------------------------------------------------------------
def test_mixed_positions_cash_unshocked_and_config_validation() -> None:
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()

    # Note: UNLISTED is intentionally absent from policy.items -> must default to 0% approved ratio.
    policy = _make_policy(
        [
            ("HOSE", "HPG", Decimal("50")),
            ("HNX", "SHS", Decimal("40")),
        ],
        as_of=as_of,
    )
    prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "HPG", "exchange": "HOSE", "close": 20.0, "volume": 100_000},
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 10.0, "volume": 100_000},
            {"date": "2026-12-11", "ticker": "UNLISTED", "exchange": "HNX", "close": 10.0, "volume": 50_000},
        ]
    )

    accounts = [
        {
            "account_id": "ACC-MIXED",
            "loan_vnd": 350_000_000,
            "cash_vnd": 50_000_000,
            "positions": [
                # HPG HOSE: 20,000 * 20,000 = 400M market, 50% -> 200M now, *0.93 -> 186M stress
                {"ticker": "HPG", "exchange": "HOSE", "quantity": 20_000},
                # SHS HNX: 50,000 * 10,000 = 500M market, 40% -> 200M now, *0.90 -> 180M stress
                {"ticker": "SHS", "exchange": "HNX", "quantity": 50_000},
                # UNLISTED HNX: 10,000 * 10,000 = 100M market, absent from policy -> 0% now & stress
                {"ticker": "UNLISTED", "exchange": "HNX", "quantity": 10_000},
            ],
        },
        {
            "account_id": "ACC-UNAPPROVED-ONLY",
            "loan_vnd": 50_000_000,
            "cash_vnd": 0,
            "positions": [{"ticker": "UNLISTED", "exchange": "HNX", "quantity": 10_000}],
        },
    ]

    explicit_book_id = uuid.uuid4()
    explicit_run_id = uuid.uuid4()
    snap = build_call_list(
        as_of,
        accounts,
        prices,
        policy,
        risk_cfg,
        desk_cfg,
        book_id=explicit_book_id,
        run_id=explicit_run_id,
    )
    assert snap.book_id == explicit_book_id
    assert snap.run_id == explicit_run_id
    assert len(snap.warning_rows) == 2
    assert len(snap.data_missing_rows) == 0
    assert len(snap.ok_rows) == 0

    by_id = {r.account_id: r for r in snap.rows}
    mixed = by_id["ACC-MIXED"]
    # Market now = 50M cash + 400M + 500M + 100M = 1,050M
    assert mixed.market_collateral_now_vnd == 1_050_000_000
    # Approved now = 50M cash + 200M + 200M + 0 = 450M
    assert mixed.approved_collateral_now_vnd == 450_000_000
    # Approved stress = 50M cash (unshocked) + 186M + 180M + 0 = 416M
    assert mixed.approved_collateral_stress_vnd == 416_000_000
    # Shortfall = max(0, 350M - 0.70 * 416M) = 350M - 291.2M = 58.8M
    assert mixed.shortfall_vnd == 58_800_000
    assert mixed.status_now == CallStatus.MARGIN_CALL
    assert mixed.status_stress == CallStatus.MARGIN_CALL

    unapp = by_id["ACC-UNAPPROVED-ONLY"]
    assert unapp.approved_collateral_now_vnd == 0
    assert unapp.approved_collateral_stress_vnd == 0
    assert unapp.zero_capacity is True
    assert unapp.ltv_now is None and unapp.ltv_stress is None
    assert unapp.status_now == CallStatus.FORCE_SELL
    assert unapp.status_stress == CallStatus.FORCE_SELL
    assert unapp.shortfall_vnd == 50_000_000

    # Invalid ltv_basis or stress_sessions must raise ValueError.
    with pytest.raises(ValueError, match="ltv_basis"):
        build_call_list(as_of, accounts, prices, policy, risk_cfg, {"calls": {"ltv_basis": "market_gross", "stress_sessions": 1}})
    with pytest.raises(ValueError, match="stress_sessions"):
        build_call_list(as_of, accounts, prices, policy, risk_cfg, {"calls": {"ltv_basis": "approved_collateral", "stress_sessions": 0}})


# ---------------------------------------------------------------------------
# 8. Zero-lookahead guards on policy dates, frozen books, and duplicate price indices
# ---------------------------------------------------------------------------
def test_calls_reject_future_policy_effective_and_approval_dates() -> None:
    """Historical snapshots must reject policies effective or approved after the VN business-date cutoff."""
    as_of = date(2026, 12, 11)
    future_date = date(2026, 12, 14)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    prices = _prices_df([{"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0}])
    accounts = [
        {
            "account_id": "ACC-HIST",
            "base_as_of": "2026-12-11",
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        }
    ]

    # Effective date after as_of (even if approved_at is on as_of).
    future_effective_policy = _make_policy(
        [("HNX", "SHS", Decimal("20"))],
        as_of=future_date,
        approved_at=datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ValueError, match="effective|policy|as_of"):
        build_call_list(as_of, accounts, prices, future_effective_policy, risk_cfg, desk_cfg)

    # Full future policy (Dec 14 policy applied to Dec 11 snapshot).
    future_policy = _make_policy([("HNX", "SHS", Decimal("20"))], as_of=future_date)
    with pytest.raises(ValueError, match="effective|policy|as_of"):
        build_call_list(as_of, accounts, prices, future_policy, risk_cfg, desk_cfg)

    # Approval timestamp after the Asia/Ho_Chi_Minh business-date cutoff for Dec 11:
    # 2026-12-11T17:00:00Z == 2026-12-12 00:00:00+07:00 (next VN business day).
    next_vn_day_approved = _make_policy(
        [("HNX", "SHS", Decimal("20"))],
        as_of=as_of,
        approved_at=datetime(2026, 12, 11, 17, 0, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ValueError, match="approv"):
        build_call_list(as_of, accounts, prices, next_vn_day_approved, risk_cfg, desk_cfg)

    future_approved_policy = _make_policy(
        [("HNX", "SHS", Decimal("20"))],
        as_of=as_of,
        approved_at=datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(ValueError, match="approv"):
        build_call_list(as_of, accounts, prices, future_approved_policy, risk_cfg, desk_cfg)

    # Boundary acceptance: 2026-12-11T16:59:59Z == 2026-12-11 23:59:59+07:00 is still Dec 11 VN.
    same_vn_day_approved = _make_policy(
        [("HNX", "SHS", Decimal("50"))],
        as_of=as_of,
        approved_at=datetime(2026, 12, 11, 16, 59, 59, tzinfo=timezone.utc),
    )
    snap = build_call_list(as_of, accounts, prices, same_vn_day_approved, risk_cfg, desk_cfg)
    assert snap.as_of == as_of
    assert len(snap.rows) == 1


def test_calls_reject_future_frozen_book_base_as_of(monkeypatch: pytest.MonkeyPatch) -> None:
    """Historical snapshots must reject accounts/frozen books whose base_as_of exceeds as_of."""
    hist_as_of = date(2026, 12, 11)
    future_as_of = date(2026, 12, 14)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    policy = _make_policy([("HNX", "SHS", Decimal("50"))], as_of=hist_as_of)
    prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {"date": "2026-12-14", "ticker": "SHS", "exchange": "HNX", "close": 18.0},
        ]
    )
    raw_accounts = [
        {
            "account_id": "ACC-FUTURE-BOOK",
            "loan_mn_vnd": 340.0,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "market_value_mn_vnd": 1000.0}],
        }
    ]
    monkeypatch.setattr(
        "risk.desk.calls.generate_synthetic_loan_book",
        lambda *args, **kwargs: {"accounts": raw_accounts, "book_summary": {"seed": 42}},
    )
    future_book = freeze_synthetic_loan_book([], base_as_of=future_as_of, base_prices=prices, risk_cfg=risk_cfg)
    assert future_book.accounts[0]["base_as_of"] == "2026-12-14"

    with pytest.raises(ValueError, match="base_as_of"):
        build_call_list(hist_as_of, future_book.accounts, prices, policy, risk_cfg, desk_cfg)

    # Also reject a direct account dict carrying a date object base_as_of > as_of.
    direct_future_accounts = [
        {
            "account_id": "ACC-DIRECT-FUTURE",
            "base_as_of": future_as_of,
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        }
    ]
    with pytest.raises(ValueError, match="base_as_of"):
        build_call_list(hist_as_of, direct_future_accounts, prices, policy, risk_cfg, desk_cfg)


def test_appending_future_prices_with_duplicate_indices_preserves_historical_snapshot() -> None:
    """Concatenating future price frames without resetting index must not fail or alter historical results."""
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    policy = _make_policy(
        [
            ("HNX", "SHS", Decimal("50")),
            ("HOSE", "HPG", Decimal("50")),
        ],
        as_of=as_of,
    )
    accounts = [
        {
            "account_id": "ACC-HNX",
            "base_as_of": "2026-12-11",
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        },
        {
            "account_id": "ACC-HOSE",
            "base_as_of": "2026-12-11",
            "loan_vnd": 340_000_000,
            "positions": [{"ticker": "HPG", "exchange": "HOSE", "quantity": 40_000}],
        },
    ]

    hist_prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {"date": "2026-12-11", "ticker": "HPG", "exchange": "HOSE", "close": 25.0},
        ]
    )
    future_prices = _prices_df(
        [
            {"date": "2026-12-14", "ticker": "SHS", "exchange": "HNX", "close": 5.0, "volume": 999_999},
            {"date": "2026-12-14", "ticker": "HPG", "exchange": "HOSE", "close": 5.0, "volume": 999_999},
            {"date": "not-a-date", "ticker": "SHS", "exchange": "HNX", "close": 1.0, "volume": 999_999},
        ]
    )
    # Ordinary pd.concat preserves overlapping [0, 1] index labels.
    combined_prices = pd.concat([hist_prices, future_prices])
    assert combined_prices.index.has_duplicates

    expected = build_call_list(as_of, accounts, hist_prices, policy, risk_cfg, desk_cfg)
    actual = build_call_list(as_of, accounts, combined_prices, policy, risk_cfg, desk_cfg)

    assert actual.rows == expected.rows
    assert actual.data_mode == expected.data_mode == "eod_close_proxy"
    assert actual.content_hash == expected.content_hash
    assert actual.id == expected.id


# ---------------------------------------------------------------------------
# 9. Review regressions: VN timezone price cutoff & used-observation data_mode
# ---------------------------------------------------------------------------
def test_aware_timestamps_use_vn_business_date_cutoff_for_prices_and_data_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aware timestamps must convert to Asia/Ho_Chi_Minh before applying date <= as_of."""
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    policy = _make_policy([("HNX", "SHS", Decimal("50"))], as_of=as_of)
    accounts = [
        {
            "account_id": "ACC-TZ",
            "base_as_of": "2026-12-11",
            "loan_vnd": 300_000_000,  # 300M / 500M = 0.60 now (OK), 300M / 450M = 0.6667 stress (OK)
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        }
    ]

    # Case 1: All-aware UTC timestamps (DatetimeTZDtype) where 2026-12-11T18:00:00Z is
    # 2026-12-12 01:00:00+07:00 (next VN business day) and must not turn OK into FORCE_SELL
    # or flip close-only data_mode into full_market_live.
    base_utc_prices = _prices_df(
        [
            {"date": "2026-12-11T08:00:00Z", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
        ]
    )
    appended_next_vn_day = _prices_df(
        [
            {"date": "2026-12-11T08:00:00Z", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {
                "date": "2026-12-11T17:00:00Z",  # 2026-12-12 00:00:00+07:00 (exact VN midnight next day)
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 5.0,
                "volume": 1_000_000,
            },
            {
                "date": "2026-12-11T18:00:00Z",  # 2026-12-12 01:00:00+07:00 (next VN day crash)
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 5.0,
                "volume": 1_000_000,
            },
        ]
    )

    expected = build_call_list(as_of, accounts, base_utc_prices, policy, risk_cfg, desk_cfg)
    actual = build_call_list(as_of, accounts, appended_next_vn_day, policy, risk_cfg, desk_cfg)

    assert expected.rows[0].status_now == CallStatus.OK
    assert expected.rows[0].status_stress == CallStatus.OK
    assert actual.rows == expected.rows
    assert actual.data_mode == expected.data_mode == "eod_close_proxy"
    assert actual.content_hash == expected.content_hash
    assert actual.id == expected.id

    # Case 2: Mixed naive date strings + aware ISO strings (UTC and non-UTC offsets) + pd.Timestamp
    mixed_prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {"date": "2026-12-11T18:00:00Z", "ticker": "SHS", "exchange": "HNX", "close": 5.0, "volume": 900_000},
            {"date": "2026-12-11T13:00:00-05:00", "ticker": "SHS", "exchange": "HNX", "close": 4.0, "volume": 900_000},
            {
                "date": pd.Timestamp("2026-12-11T18:00:00Z"),
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 3.0,
                "volume": 900_000,
            },
        ]
    )
    mixed_snap = build_call_list(as_of, accounts, mixed_prices, policy, risk_cfg, desk_cfg)
    assert mixed_snap.rows == expected.rows
    assert mixed_snap.data_mode == "eod_close_proxy"
    assert mixed_snap.content_hash == expected.content_hash

    # Case 3: Exact same-VN-day boundary 2026-12-11T16:59:59Z (2026-12-11 23:59:59+07:00) IS included.
    same_day_boundary_prices = _prices_df(
        [
            {"date": "2026-12-11T16:59:59Z", "ticker": "SHS", "exchange": "HNX", "close": 20.0, "volume": 500_000},
            {"date": "2026-12-11T17:00:00Z", "ticker": "SHS", "exchange": "HNX", "close": 5.0},
        ]
    )
    boundary_snap = build_call_list(as_of, accounts, same_day_boundary_prices, policy, risk_cfg, desk_cfg)
    assert boundary_snap.rows[0].status_now == CallStatus.OK
    assert boundary_snap.rows[0].status_stress == CallStatus.OK
    assert boundary_snap.data_mode == "full_market_live"

    # Case 4: freeze_synthetic_loan_book also honors the Asia/Ho_Chi_Minh cutoff.
    raw_accounts = [
        {
            "account_id": "ACC-TZ-FREEZE",
            "loan_mn_vnd": 300.0,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "market_value_mn_vnd": 1000.0}],
        }
    ]
    monkeypatch.setattr(
        "risk.desk.calls.generate_synthetic_loan_book",
        lambda *args, **kwargs: {"accounts": raw_accounts, "book_summary": {"seed": 42}},
    )
    frozen = freeze_synthetic_loan_book([], base_as_of=as_of, base_prices=appended_next_vn_day, risk_cfg=risk_cfg)
    assert frozen.accounts[0]["positions"][0]["quantity"] == 50_000

    # Case 5: Direct _detect_call_data_mode honors Asia/Ho_Chi_Minh cutoff for DatetimeTZDtype
    # (including non-UTC tz and NaT) and rejects contradictory overrides.
    tz_series = pd.to_datetime(
        ["2026-12-11T08:00:00Z", "2026-12-11T18:00:00Z", None], utc=True
    ).tz_convert("America/New_York")
    tz_prices = pd.DataFrame(
        {
            "date": tz_series,
            "ticker": ["SHS", "SHS", "SHS"],
            "exchange": ["HNX", "HNX", "HNX"],
            "close": [20.0, 5.0, 1.0],
            "volume": [None, 1_000_000, 999_999],
        }
    )
    assert _detect_call_data_mode(tz_prices, as_of) == "eod_close_proxy"
    with pytest.raises(ValueError, match="data_mode"):
        _detect_call_data_mode(tz_prices, as_of, explicit_mode="full_market_live")


def test_data_mode_resolves_from_used_observations_and_preserves_proxy() -> None:
    """Provenance must reflect only the observations actually used and preserve proxy labels."""
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    policy = _make_policy(
        [
            ("HNX", "SHS", Decimal("50")),
            ("HOSE", "HPG", Decimal("50")),
        ],
        as_of=as_of,
    )
    shs_only_accounts = [
        {
            "account_id": "ACC-SHS",
            "loan_vnd": 300_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        }
    ]
    hpg_only_accounts = [
        {
            "account_id": "ACC-HPG",
            "loan_vnd": 300_000_000,
            "positions": [{"ticker": "HPG", "exchange": "HOSE", "quantity": 40_000}],
        }
    ]
    mixed_accounts = shs_only_accounts + hpg_only_accounts

    # 1. Close-only SHS holding + unrelated HPG volume row -> must remain eod_close_proxy.
    unrelated_volume_prices = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {"date": "2026-12-11", "ticker": "HPG", "exchange": "HOSE", "close": 25.0, "volume": 1_000_000},
        ]
    )
    snap_shs_only = build_call_list(as_of, shs_only_accounts, unrelated_volume_prices, policy, risk_cfg, desk_cfg)
    assert snap_shs_only.data_mode == "eod_close_proxy"

    # Conversely, when only HPG (with live volume) is held, unrelated close-only SHS does not downgrade it.
    snap_hpg_only = build_call_list(as_of, hpg_only_accounts, unrelated_volume_prices, policy, risk_cfg, desk_cfg)
    assert snap_hpg_only.data_mode == "full_market_live"

    # 2. Mixed-source holdings (HPG live + SHS close-only) -> preserve eod_close_proxy.
    snap_mixed_volume = build_call_list(as_of, mixed_accounts, unrelated_volume_prices, policy, risk_cfg, desk_cfg)
    assert snap_mixed_volume.data_mode == "eod_close_proxy"

    # 3. Historical prior-date volume for SHS does not label a close-only as_of observation as live.
    stale_volume_prices = _prices_df(
        [
            {"date": "2026-12-10", "ticker": "SHS", "exchange": "HNX", "close": 19.0, "volume": 500_000},
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0, "volume": None},
        ]
    )
    snap_stale_vol = build_call_list(as_of, shs_only_accounts, stale_volume_prices, policy, risk_cfg, desk_cfg)
    assert snap_stale_vol.data_mode == "eod_close_proxy"

    # 4. Row explicitly labelled eod_close_proxy preserves proxy label even with positive volume
    #    and in a mixed-source book alongside full_market_live HPG.
    explicit_proxy_prices = _prices_df(
        [
            {
                "date": "2026-12-11",
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 20.0,
                "volume": 500_000,
                "data_mode": "eod_close_proxy",
            },
            {
                "date": "2026-12-11",
                "ticker": "HPG",
                "exchange": "HOSE",
                "close": 25.0,
                "volume": 1_000_000,
                "data_mode": "full_market_live",
            },
        ]
    )
    assert build_call_list(as_of, shs_only_accounts, explicit_proxy_prices, policy, risk_cfg, desk_cfg).data_mode == "eod_close_proxy"
    assert build_call_list(as_of, mixed_accounts, explicit_proxy_prices, policy, risk_cfg, desk_cfg).data_mode == "eod_close_proxy"
    assert build_call_list(as_of, hpg_only_accounts, explicit_proxy_prices, policy, risk_cfg, desk_cfg).data_mode == "full_market_live"


def test_conflicting_data_mode_overrides_and_row_labels_are_rejected() -> None:
    """Explicit data_mode overrides and row labels must not silently contradict observed provenance."""
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()
    policy = _make_policy(
        [
            ("HNX", "SHS", Decimal("50")),
            ("HOSE", "HPG", Decimal("50")),
        ],
        as_of=as_of,
    )
    shs_accounts = [
        {
            "account_id": "ACC-SHS",
            "loan_vnd": 300_000_000,
            "positions": [{"ticker": "SHS", "exchange": "HNX", "quantity": 50_000}],
        }
    ]
    mixed_accounts = shs_accounts + [
        {
            "account_id": "ACC-HPG",
            "loan_vnd": 300_000_000,
            "positions": [{"ticker": "HPG", "exchange": "HOSE", "quantity": 40_000}],
        }
    ]

    # 1. Explicit full_market_live override cannot override rows labelled eod_close_proxy.
    proxy_labelled_prices = _prices_df(
        [
            {
                "date": "2026-12-11",
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 20.0,
                "volume": 500_000,
                "data_mode": "eod_close_proxy",
            }
        ]
    )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(
            as_of, shs_accounts, proxy_labelled_prices, policy, risk_cfg, desk_cfg, data_mode="full_market_live"
        )
    # Consistent proxy override succeeds.
    assert (
        build_call_list(
            as_of, shs_accounts, proxy_labelled_prices, policy, risk_cfg, desk_cfg, data_mode="eod_close_proxy"
        ).data_mode
        == "eod_close_proxy"
    )

    # 2. Explicit full_market_live override cannot upgrade close-only holdings (even with unrelated HPG volume).
    close_only_with_unrelated_vol = _prices_df(
        [
            {"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0},
            {"date": "2026-12-11", "ticker": "HPG", "exchange": "HOSE", "close": 25.0, "volume": 1_000_000},
        ]
    )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(
            as_of, shs_accounts, close_only_with_unrelated_vol, policy, risk_cfg, desk_cfg, data_mode="full_market_live"
        )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(
            as_of, mixed_accounts, close_only_with_unrelated_vol, policy, risk_cfg, desk_cfg, data_mode="full_market_live"
        )

    # 3. Explicit override contradicting explicit live row label is rejected.
    live_labelled_prices = _prices_df(
        [
            {
                "date": "2026-12-11",
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 20.0,
                "volume": 500_000,
                "data_mode": "full_market_live",
            }
        ]
    )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(
            as_of, shs_accounts, live_labelled_prices, policy, risk_cfg, desk_cfg, data_mode="ohlcv_live"
        )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(
            as_of, shs_accounts, live_labelled_prices, policy, risk_cfg, desk_cfg, data_mode="eod_close_proxy"
        )
    assert (
        build_call_list(
            as_of, shs_accounts, live_labelled_prices, policy, risk_cfg, desk_cfg, data_mode="full_market_live"
        ).data_mode
        == "full_market_live"
    )

    # 4. Conflicting non-proxy row labels across used holdings are rejected.
    conflicting_live_rows = _prices_df(
        [
            {
                "date": "2026-12-11",
                "ticker": "SHS",
                "exchange": "HNX",
                "close": 20.0,
                "volume": 500_000,
                "data_mode": "ohlcv_live",
            },
            {
                "date": "2026-12-11",
                "ticker": "HPG",
                "exchange": "HOSE",
                "close": 25.0,
                "volume": 1_000_000,
                "data_mode": "full_market_live",
            },
        ]
    )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(as_of, mixed_accounts, conflicting_live_rows, policy, risk_cfg, desk_cfg)

    # 5. Unlabelled live-volume rows accept consistent live or conservative proxy override,
    #    while blank whitespace-only override is rejected.
    unlabelled_live_prices = _prices_df(
        [{"date": "2026-12-11", "ticker": "SHS", "exchange": "HNX", "close": 20.0, "volume": 500_000}]
    )
    assert (
        build_call_list(
            as_of, shs_accounts, unlabelled_live_prices, policy, risk_cfg, desk_cfg, data_mode="ohlcv_live"
        ).data_mode
        == "ohlcv_live"
    )
    assert (
        build_call_list(
            as_of, shs_accounts, unlabelled_live_prices, policy, risk_cfg, desk_cfg, data_mode="eod_close_proxy"
        ).data_mode
        == "eod_close_proxy"
    )
    with pytest.raises(ValueError, match="data_mode"):
        build_call_list(as_of, shs_accounts, unlabelled_live_prices, policy, risk_cfg, desk_cfg, data_mode="   ")
