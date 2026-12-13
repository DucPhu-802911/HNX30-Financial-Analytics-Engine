"""Task 2 tests: full-universe tier snapshots, initial policy, causal proposals, and carry-over."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
from typing import Any
import uuid

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.config import load_risk_config
from risk.desk.contracts import (
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    PolicyVersion,
    ProposalAction,
    ProposalDraft,
)
from risk.desk.proposals import (
    build_initial_policy,
    build_proposals,
    build_tier_snapshot,
    load_desk_workflow_config,
)
from tests.desk.conftest import MIGRATION_SQL_PATH, SCHEMA_SQL_PATH


def _make_policy_snapshot(
    items: list[tuple[str, str, Decimal]],
    *,
    as_of: date = date(2026, 12, 10),
    version_num: int = 1,
    ws_id: uuid.UUID | None = None,
    policy_id: uuid.UUID | None = None,
) -> PolicySnapshot:
    ws = ws_id or uuid.uuid4()
    pol = policy_id or uuid.uuid4()
    version = PolicyVersion(
        workspace_id=ws,
        id=pol,
        version=version_num,
        as_of=as_of,
        approved_by=None,
        approved_at=datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc),
        source_kind=PolicySourceKind.BOOTSTRAP,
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


def _list_row(
    announce_date: str,
    exchange: str,
    ticker: str,
    *,
    list_type: str = "addition",
    effective_date: str | None = None,
    reason_code: str = "loss_after_tax",
    reason_text: str = "Loi nhuan sau thue la so am",
    source_url: str = "https://hnx.vn/thong-bao/fixture",
) -> dict[str, str]:
    return {
        "announce_date": announce_date,
        "effective_date": effective_date or announce_date,
        "exchange": exchange,
        "ticker": ticker,
        "list_type": list_type,
        "reason_code": reason_code,
        "reason_text": reason_text,
        "source_url": source_url,
        "fetched_at": "2026-12-11T09:00:00Z",
        "parse_method": "xlsx",
    }


def _synthetic_ohlcv(
    tickers: list[tuple[str, str]],
    *,
    start: date = date(2025, 10, 1),
    n_days: int = 330,
    seed: int = 42,
    omit_volume: bool = False,
) -> pd.DataFrame:
    bdays = pd.bdate_range(start=start, periods=n_days)
    rng = np.random.default_rng(seed)
    rows: list[dict[str, Any]] = []
    for idx_i, (tk, ex) in enumerate(list(tickers) + [("VNINDEX", "HOSE"), ("HNXINDEX", "HNX")]):
        is_index = tk in ("VNINDEX", "HNXINDEX")
        px = 1200.0 if is_index else (20.0 + idx_i * 3.0)
        vol_scale = 0.01 if is_index else (0.012 + (idx_i % 4) * 0.006)
        base_vol = 0 if is_index else (300_000 if idx_i % 3 != 2 else 5_000)
        for dt in bdays:
            ret = float(np.clip(rng.normal(0.0002, vol_scale), -0.06, 0.06))
            px = max(1.0, px * (1.0 + ret))
            row: dict[str, Any] = {
                "date": dt,
                "ticker": tk,
                "exchange": ex,
                "open": round(px * 0.995, 2),
                "high": round(px * 1.01, 2),
                "low": round(px * 0.99, 2),
                "close": round(px, 2),
                "adj_close": round(px, 2),
                "source": "synthetic",
            }
            if omit_volume:
                row["volume"] = np.nan
                row["value_vnd"] = np.nan
            else:
                row["volume"] = base_vol
                row["value_vnd"] = int(round(px * 1000.0 * base_vol))
            rows.append(row)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 1. Review Focus #1: Official exclusion survives missing model score
# ---------------------------------------------------------------------------
def test_official_exclusion_survives_missing_model_score() -> None:
    """HBS at 40% (absent from scores) becomes remove/0% with regulatory URL & announce date;
    future 2026-12-14 notice has zero effect on 2026-12-11; policy v1 clamps HBS to 0%."""
    as_of = date(2026, 12, 11)
    cfg = load_desk_workflow_config()
    hbs_url = "https://hnx.vn/thong-bao/2026-12-11-hbs-khong-du-dieu-kien-ky-quy"
    ftr_url = "https://hsx.vn/thong-bao/2026-12-14-ftr-bo-sung"

    tiers = pd.DataFrame(
        [
            {
                "as_of": as_of,
                "exchange": "HNX",
                "ticker": "HBS",
                "risk_score": 48.0,
                "adtv_20d_bn_vnd": 12.0,
                "risk_tier": "B",
                "suggested_margin_ratio": 40,
                "tier_data_available": True,
            },
            {
                "as_of": as_of,
                "exchange": "HOSE",
                "ticker": "FTR",
                "risk_score": 25.0,
                "adtv_20d_bn_vnd": 80.0,
                "risk_tier": "A",
                "suggested_margin_ratio": 50,
                "tier_data_available": True,
            },
        ]
    )
    # HBS is intentionally ABSENT from model scores (as score_today excludes officially ineligible tickers).
    scores = pd.DataFrame(
        [
            {
                "ticker": "FTR",
                "exchange": "HOSE",
                "p_ineligible_next": 0.05,
                "top_reasons": [{"feature": "vol_20d", "contribution": -0.02}],
            }
        ]
    )
    lists = pd.DataFrame(
        [
            _list_row("2026-12-10", "HOSE", "ZZZ", list_type="full_list", source_url="https://hsx.vn/list"),
            _list_row(
                "2026-12-11",
                "HNX",
                "HBS",
                list_type="addition",
                reason_code="loss_after_tax",
                reason_text="LNST sau thue am",
                source_url=hbs_url,
            ),
            # Future notice dated strictly after 2026-12-11 must have NO effect on 2026-12-11.
            _list_row(
                "2026-12-14",
                "HOSE",
                "FTR",
                list_type="addition",
                reason_code="warning",
                reason_text="Chung khoan dien canh bao",
                source_url=ftr_url,
            ),
        ]
    )
    disclosures = pd.DataFrame(columns=["event_date", "ticker", "exchange", "event_type", "detail", "source_url", "fetched_at"])
    policy = _make_policy_snapshot([("HNX", "HBS", Decimal("40")), ("HOSE", "FTR", Decimal("50"))])

    drafts = build_proposals(as_of, tiers, scores, lists, disclosures, policy, cfg)
    by_ticker = {d.ticker: d for d in drafts}

    assert set(by_ticker.keys()) == {"HBS", "FTR"}

    hbs = by_ticker["HBS"]
    assert isinstance(hbs, ProposalDraft)
    assert hbs.action == ProposalAction.REMOVE
    assert hbs.current_ratio_pct == Decimal("40")
    assert hbs.proposed_ratio_pct == Decimal("0")
    assert hbs.p_ineligible_next is None
    reg_reasons = [r for r in hbs.reasons if r.get("code") == "regulatory"]
    assert len(reg_reasons) == 1
    assert reg_reasons[0]["source_url"] == hbs_url
    assert reg_reasons[0]["announce_date"] == "2026-12-11"
    assert reg_reasons[0]["exchange"] == "HNX"

    # Future 2026-12-14 notice has zero effect on 2026-12-11 output.
    ftr = by_ticker["FTR"]
    assert ftr.action == ProposalAction.NO_CHANGE
    assert ftr.proposed_ratio_pct == Decimal("50")
    assert not any(r.get("code") == "regulatory" for r in ftr.reasons)

    # On 2026-12-14 itself, FTR's notice takes effect.
    drafts_dec14 = build_proposals(date(2026, 12, 14), tiers, scores, lists, disclosures, policy, cfg)
    ftr_dec14 = {d.ticker: d for d in drafts_dec14}["FTR"]
    assert ftr_dec14.action == ProposalAction.REMOVE
    assert ftr_dec14.proposed_ratio_pct == Decimal("0")
    assert any(
        r.get("code") == "regulatory" and r.get("source_url") == ftr_url and r.get("announce_date") == "2026-12-14"
        for r in ftr_dec14.reasons
    )

    # Policy v1 clamps HBS to 0% while leaving FTR at 50% on 2026-12-11.
    v1_items = build_initial_policy(as_of, tiers, lists)
    v1_by_ticker = {it.ticker: it for it in v1_items}
    assert v1_by_ticker["HBS"].ratio_pct == Decimal("0")
    assert any(
        r.get("code") == "regulatory" and r.get("source_url") == hbs_url and r.get("announce_date") == "2026-12-11"
        for r in v1_by_ticker["HBS"].reasons
    )
    assert v1_by_ticker["FTR"].ratio_pct == Decimal("50")


# ---------------------------------------------------------------------------
# 2. Config thresholds, exact boundaries, missing scores, and missing tier coverage
# ---------------------------------------------------------------------------
def test_config_boundaries_and_missing_scores() -> None:
    as_of = date(2026, 12, 11)
    cfg = load_desk_workflow_config()
    p_cfg = cfg["proposals"]
    assert float(p_cfg["remove_probability"]) == pytest.approx(0.80)
    assert float(p_cfg["cut_probability"]) == pytest.approx(0.60)
    assert int(p_cfg["cut_cap_ratio_pct"]) == 20
    assert float(p_cfg["restore_probability_below"]) == pytest.approx(0.20)

    tiers = pd.DataFrame(
        [
            {"as_of": as_of, "exchange": "HOSE", "ticker": "REM", "risk_score": 45.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "B", "suggested_margin_ratio": 40, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "CAP", "risk_score": 45.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "B", "suggested_margin_ratio": 40, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "BEL", "risk_score": 45.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "B", "suggested_margin_ratio": 40, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "R19", "risk_score": 45.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "B", "suggested_margin_ratio": 40, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "R20", "risk_score": 45.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "B", "suggested_margin_ratio": 40, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "NUL", "risk_score": 45.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "B", "suggested_margin_ratio": 40, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "TCU", "risk_score": 68.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "C", "suggested_margin_ratio": 30, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "TZE", "risk_score": 90.0, "adtv_20d_bn_vnd": 1.0, "risk_tier": "E", "suggested_margin_ratio": 0, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "P2H", "risk_score": 20.0, "adtv_20d_bn_vnd": 50.0, "risk_tier": "A", "suggested_margin_ratio": 50, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "MIN", "risk_score": 68.0, "adtv_20d_bn_vnd": 20.0, "risk_tier": "C", "suggested_margin_ratio": 30, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "MI2", "risk_score": 90.0, "adtv_20d_bn_vnd": 1.0, "risk_tier": "E", "suggested_margin_ratio": 0, "tier_data_available": True},
            {"as_of": as_of, "exchange": "HNX", "ticker": "MIS", "risk_score": np.nan, "adtv_20d_bn_vnd": np.nan, "risk_tier": None, "suggested_margin_ratio": np.nan, "tier_data_available": False},
            {"as_of": as_of, "exchange": "HNX", "ticker": "MRE", "risk_score": np.nan, "adtv_20d_bn_vnd": np.nan, "risk_tier": None, "suggested_margin_ratio": np.nan, "tier_data_available": False},
        ]
    )
    scores = pd.DataFrame(
        [
            {"ticker": "REM", "exchange": "HOSE", "p_ineligible_next": 0.80, "top_reasons": [{"feature": "status_warning", "contribution": 0.35}]},
            {"ticker": "CAP", "exchange": "HOSE", "p_ineligible_next": 0.60, "top_reasons": [{"feature": "vol_20d", "contribution": 0.22}]},
            {"ticker": "BEL", "exchange": "HOSE", "p_ineligible_next": 0.5999, "top_reasons": []},
            {"ticker": "R19", "exchange": "HOSE", "p_ineligible_next": 0.19, "top_reasons": [{"feature": "adtv_20d_bn_vnd", "contribution": -0.05}]},
            {"ticker": "R20", "exchange": "HOSE", "p_ineligible_next": 0.20, "top_reasons": []},
            {"ticker": "P2H", "exchange": "HOSE", "p_ineligible_next": 0.05, "top_reasons": []},
            {"ticker": "MIN", "exchange": "HOSE", "p_ineligible_next": 0.65, "top_reasons": []},
            {"ticker": "MI2", "exchange": "HOSE", "p_ineligible_next": 0.65, "top_reasons": []},
            {"ticker": "MIS", "exchange": "HNX", "p_ineligible_next": 0.05, "top_reasons": []},
            {"ticker": "MRE", "exchange": "HNX", "p_ineligible_next": 0.65, "top_reasons": []},
            # NUL, TCU, TZE intentionally absent from scores!
        ]
    )
    covered_lists = pd.DataFrame([
        _list_row("2026-12-10", "HOSE", "ZZZ", list_type="full_list", source_url="https://hsx.vn/list"),
        _list_row("2026-12-10", "HNX", "ZZZ", list_type="full_list"),
    ])
    empty_disc = pd.DataFrame(columns=["event_date", "ticker", "exchange", "event_type", "detail", "source_url", "fetched_at"])

    policy = _make_policy_snapshot(
        [
            ("HOSE", "REM", Decimal("40")),
            ("HOSE", "CAP", Decimal("40")),
            ("HOSE", "BEL", Decimal("40")),
            ("HOSE", "R19", Decimal("0")),
            ("HOSE", "R20", Decimal("0")),
            ("HOSE", "NUL", Decimal("0")),
            ("HOSE", "TCU", Decimal("40")),
            ("HOSE", "TZE", Decimal("30")),
            ("HOSE", "P2H", Decimal("30")),
            ("HOSE", "MIN", Decimal("50")),
            ("HOSE", "MI2", Decimal("50")),
            ("HNX", "MIS", Decimal("0")),
            ("HNX", "MRE", Decimal("40")),
        ]
    )

    drafts = build_proposals(as_of, tiers, scores, covered_lists, empty_disc, policy, cfg)
    by_tk = {d.ticker: d for d in drafts}

    # p=0.80 removes
    assert by_tk["REM"].action == ProposalAction.REMOVE
    assert by_tk["REM"].proposed_ratio_pct == Decimal("0")
    assert by_tk["REM"].p_ineligible_next == Decimal("0.8")

    # p=0.60 caps at 20%
    assert by_tk["CAP"].action == ProposalAction.CUT_RATIO
    assert by_tk["CAP"].proposed_ratio_pct == Decimal("20")

    # p=0.5999 does not cut
    assert by_tk["BEL"].action == ProposalAction.NO_CHANGE
    assert by_tk["BEL"].proposed_ratio_pct == Decimal("40")

    # Eligible curr 0%, tier 40%, p=0.19 restores to 40%
    assert by_tk["R19"].action == ProposalAction.RESTORE
    assert by_tk["R19"].proposed_ratio_pct == Decimal("40")

    # p=0.20 does NOT restore
    assert by_tk["R20"].action == ProposalAction.NO_CHANGE
    assert by_tk["R20"].proposed_ratio_pct == Decimal("0")

    # Missing p stays null, never becomes 0 or authorizes restoration
    assert by_tk["NUL"].p_ineligible_next is None
    assert by_tk["NUL"].action == ProposalAction.NO_CHANGE
    assert by_tk["NUL"].proposed_ratio_pct == Decimal("0")

    # Lower tier ratio can cut without a model score
    assert by_tk["TCU"].p_ineligible_next is None
    assert by_tk["TCU"].action == ProposalAction.CUT_RATIO
    assert by_tk["TCU"].proposed_ratio_pct == Decimal("30")

    # Positive ratio becoming zero is remove
    assert by_tk["TZE"].p_ineligible_next is None
    assert by_tk["TZE"].action == ProposalAction.REMOVE
    assert by_tk["TZE"].proposed_ratio_pct == Decimal("0")

    # Positive-to-higher-positive ratio is no_change in this phase
    assert by_tk["P2H"].action == ProposalAction.NO_CHANGE
    assert by_tk["P2H"].proposed_ratio_pct == Decimal("30")

    # min(tier ratio, model cap) precedence
    assert by_tk["MIN"].action == ProposalAction.CUT_RATIO
    assert by_tk["MIN"].proposed_ratio_pct == Decimal("20")
    assert by_tk["MI2"].action == ProposalAction.REMOVE
    assert by_tk["MI2"].proposed_ratio_pct == Decimal("0")

    # Missing tier blocks restoration even when p=0.05
    assert by_tk["MIS"].action == ProposalAction.NO_CHANGE
    assert by_tk["MIS"].proposed_ratio_pct == Decimal("0")
    assert any(r.get("code") == "missing_tier_coverage" for r in by_tk["MIS"].reasons)

    # Missing tier does not block model cap cut
    assert by_tk["MRE"].action == ProposalAction.CUT_RATIO
    assert by_tk["MRE"].proposed_ratio_pct == Decimal("20")

    # Policy v1: missing tier data yields 0% plus coverage reason
    v1_items = build_initial_policy(as_of, tiers, covered_lists)
    v1_by_tk = {it.ticker: it for it in v1_items}
    assert v1_by_tk["MIS"].ratio_pct == Decimal("0")
    assert any(r.get("code") == "missing_tier_coverage" for r in v1_by_tk["MIS"].reasons)
    assert v1_by_tk["P2H"].ratio_pct == Decimal("50")
    assert v1_by_tk["TZE"].ratio_pct == Decimal("0")


# ---------------------------------------------------------------------------
# 3. Full-universe tier snapshot, data_mode honesty, disclosures, and zero look-ahead
# ---------------------------------------------------------------------------
def test_tier_snapshot_and_proposals_zero_lookahead_and_reasons() -> None:
    as_of = date(2026, 12, 11)
    risk_cfg = load_risk_config()
    desk_cfg = load_desk_workflow_config()

    priced_tickers = [("AAA", "HOSE"), ("BBB", "HOSE"), ("CCC", "HNX"), ("HBS", "HNX")]
    ohlcv_full = _synthetic_ohlcv(priced_tickers, start=date(2025, 10, 1), n_days=340, seed=17)
    ohlcv_le = ohlcv_full.loc[ohlcv_full["date"] <= pd.Timestamp(as_of)].copy()

    universe = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "BBB", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "CCC", "exchange": "HNX", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "HBS", "exchange": "HNX", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            # Active common stock with missing price history -> retained with tier_data_available=False
            {"ticker": "NOP", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            # Non-common ETF -> excluded
            {"ticker": "FUE", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            # Future IPO -> excluded on as_of
            {"ticker": "FUT", "exchange": "HOSE", "valid_from": "2026-12-20", "valid_to": "", "source": "test"},
        ]
    )
    lists_le = pd.DataFrame(
        [_list_row("2026-12-11", "HNX", "HBS", list_type="addition", source_url="https://hnx.vn/hbs")]
    )
    disc_le = pd.DataFrame(
        [
            {
                "event_date": "2026-12-01",
                "ticker": "AAA",
                "exchange": "HOSE",
                "event_type": "warning",
                "detail": "HOSE warning notice",
                "source_url": "https://hsx.vn/news/aaa-warn",
                "fetched_at": "2026-12-11T08:00:00Z",
            }
        ]
    )
    scores = pd.DataFrame(
        [
            {
                "ticker": "AAA",
                "exchange": "HOSE",
                "p_ineligible_next": 0.65,
                "top_reasons": [{"feature": "status_warning", "contribution": 0.28}],
            },
            {
                "ticker": "BBB",
                "exchange": "HOSE",
                "p_ineligible_next": 0.10,
                "top_reasons": [{"feature": "vol_20d", "contribution": -0.04}],
            },
        ]
    )

    tiers_base = build_tier_snapshot(
        as_of,
        inputs={"ohlcv": ohlcv_le, "universe_history": universe, "lists": lists_le, "events": disc_le},
        risk_cfg=risk_cfg,
    )
    assert set(tiers_base["ticker"]) == {"AAA", "BBB", "CCC", "HBS", "NOP"}
    assert "FUE" not in set(tiers_base["ticker"])
    assert "FUT" not in set(tiers_base["ticker"])
    assert (tiers_base["data_mode"] == "full_market_live").all()

    nop_row = tiers_base.loc[tiers_base["ticker"] == "NOP"].iloc[0]
    assert bool(nop_row["tier_data_available"]) is False
    assert pd.isna(nop_row["suggested_margin_ratio"])

    aaa_row = tiers_base.loc[tiers_base["ticker"] == "AAA"].iloc[0]
    assert bool(aaa_row["tier_data_available"]) is True
    assert int(aaa_row["suggested_margin_ratio"]) in {0, 20, 30, 40, 50}

    policy = _make_policy_snapshot(
        [
            ("HOSE", "AAA", Decimal("50")),
            ("HOSE", "BBB", Decimal("50")),
            ("HNX", "CCC", Decimal("40")),
            ("HNX", "HBS", Decimal("40")),
            ("HOSE", "NOP", Decimal("0")),
        ]
    )
    drafts_base = build_proposals(as_of, tiers_base, scores, lists_le, disc_le, policy, desk_cfg, risk_cfg=risk_cfg)

    # Verify reasons carry factor contributions, disclosures, model semantics, and citations.
    aaa_draft = {d.ticker: d for d in drafts_base}["AAA"]
    reason_codes = {r.get("code") for r in aaa_draft.reasons}
    assert "model_cut_cap" in reason_codes
    assert "model_factors" in reason_codes
    assert "risk_factors" in reason_codes
    assert "disclosure" in reason_codes
    assert any(r.get("source_url") == "https://hsx.vn/news/aaa-warn" for r in aaa_draft.reasons)

    # Append future prices (> as_of), future disclosures (> as_of), and future official list (> as_of).
    ohlcv_with_future = ohlcv_full.copy()
    future_mask = ohlcv_with_future["date"] > pd.Timestamp(as_of)
    assert future_mask.any(), "Fixture must contain future sessions strictly after as_of"
    ohlcv_with_future.loc[future_mask, "close"] = ohlcv_with_future.loc[future_mask, "close"] * 3.5
    ohlcv_with_future.loc[future_mask, "adj_close"] = ohlcv_with_future.loc[future_mask, "adj_close"] * 3.5

    disc_with_future = pd.concat(
        [
            disc_le,
            pd.DataFrame(
                [
                    {
                        "event_date": "2026-12-12",
                        "ticker": "AAA",
                        "exchange": "HOSE",
                        "event_type": "suspension",
                        "detail": "Future suspension notice",
                        "source_url": "https://hsx.vn/news/future-suspension",
                        "fetched_at": "2026-12-12T08:00:00Z",
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    lists_with_future = pd.concat(
        [
            lists_le,
            pd.DataFrame([_list_row("2026-12-14", "HOSE", "BBB", list_type="addition", source_url="https://hsx.vn/future-bbb")]),
        ],
        ignore_index=True,
    )

    tiers_future = build_tier_snapshot(
        as_of,
        inputs={"ohlcv": ohlcv_with_future, "universe_history": universe, "lists": lists_with_future, "events": disc_with_future},
        risk_cfg=risk_cfg,
    )
    pd.testing.assert_frame_equal(tiers_base, tiers_future)

    drafts_future = build_proposals(as_of, tiers_future, scores, lists_with_future, disc_with_future, policy, desk_cfg, risk_cfg=risk_cfg)
    assert drafts_base == drafts_future
    assert not any("future-suspension" in str(r) for d in drafts_future for r in d.reasons)

    # Proxied OHLCV (no real volume/value_vnd) must report eod_close_proxy honestly.
    ohlcv_proxy = _synthetic_ohlcv(priced_tickers, start=date(2025, 10, 1), n_days=340, seed=17, omit_volume=True)
    tiers_proxy = build_tier_snapshot(
        as_of,
        inputs={"ohlcv": ohlcv_proxy, "universe_history": universe, "lists": lists_le, "events": disc_le},
        risk_cfg=risk_cfg,
    )
    assert (tiers_proxy["data_mode"] == "eod_close_proxy").all()


# ---------------------------------------------------------------------------
# 4. SQL DDL parity & security metadata check (always runs locally)
# ---------------------------------------------------------------------------
def test_desk_refresh_proposals_sql_parity_and_security() -> None:
    migration = MIGRATION_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    schema = SCHEMA_SQL_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert migration in schema

    lower = re.sub(r"\s+", " ", migration.lower())
    assert "create or replace function public.desk_refresh_proposals(" in lower
    assert "alter function public.desk_refresh_proposals(uuid, uuid, jsonb) owner to desk_owner" in lower
    assert "revoke all on function public.desk_refresh_proposals(uuid, uuid, jsonb) from public, anon, authenticated" in lower
    assert "grant execute on function public.desk_refresh_proposals(uuid, uuid, jsonb) to service_role" in lower
    assert "current_setting(" not in lower
    assert "session_replication_role" not in lower


# ---------------------------------------------------------------------------
# 5. PostgreSQL-backed carry-over, invalidation, rejected return & idempotency
# ---------------------------------------------------------------------------
def test_carry_over_is_idempotent_and_keeps_history(desk_pg_db: str) -> None:
    """Run on Dec 10 then Dec 11:
    - Exactly one active proposal per ticker.
    - Unchanged evidence carries over the same decision, original created_at, updated evidence date.
    - Changed evidence supersedes rev 1 (preserving history/decisions/batch_items), creates rev 2,
      invalidates affected submitted batch, and returns unchanged batch siblings to decided.
    - Rejected batch members return via new linked proposed revision while preserving old rows.
    - Repeating the same run/hash creates zero new rows and zero new audit events.
    """
    import psycopg
    from psycopg import errors

    ws_id = uuid.uuid4()
    pol_id = uuid.uuid4()
    run_dec10 = uuid.uuid4()
    run_dec11 = uuid.uuid4()
    maker_id = uuid.uuid4()
    checker_id = uuid.uuid4()
    batch_submitted_id = uuid.uuid4()
    batch_rejected_id = uuid.uuid4()

    dec10_rows = [
        {
            "ticker": "AAA",
            "exchange": "HOSE",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_id),
            "action": "cut_ratio",
            "current_ratio_pct": "40.00",
            "proposed_ratio_pct": "20.00",
            "p_ineligible_next": "0.65000000",
            "reasons": [{"code": "model_cut_cap", "p_ineligible_next": "0.65"}],
        },
        {
            "ticker": "BBB",
            "exchange": "HNX",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_id),
            "action": "cut_ratio",
            "current_ratio_pct": "40.00",
            "proposed_ratio_pct": "20.00",
            "p_ineligible_next": "0.62000000",
            "reasons": [{"code": "model_cut_cap", "p_ineligible_next": "0.62"}],
        },
        {
            "ticker": "CCC",
            "exchange": "HOSE",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_id),
            "action": "cut_ratio",
            "current_ratio_pct": "50.00",
            "proposed_ratio_pct": "30.00",
            "p_ineligible_next": "0.40000000",
            "reasons": [{"code": "tier_cut", "risk_tier": "C"}],
        },
        {
            "ticker": "DDD",
            "exchange": "HOSE",
            "as_of": "2026-12-10",
            "base_policy_id": str(pol_id),
            "action": "cut_ratio",
            "current_ratio_pct": "50.00",
            "proposed_ratio_pct": "30.00",
            "p_ineligible_next": "0.35000000",
            "reasons": [{"code": "tier_cut", "risk_tier": "C"}],
        },
    ]

    dec11_rows = [
        # AAA: identical evidence on Dec 11 -> carries over in place with updated as_of
        {**dec10_rows[0], "as_of": "2026-12-11"},
        # BBB: evidence CHANGED (now official regulatory removal to 0%) -> rev 2 supersedes rev 1, invalidates batch
        {
            "ticker": "BBB",
            "exchange": "HNX",
            "as_of": "2026-12-11",
            "base_policy_id": str(pol_id),
            "action": "remove",
            "current_ratio_pct": "40.00",
            "proposed_ratio_pct": "0.00",
            "p_ineligible_next": None,
            "reasons": [{"code": "regulatory", "announce_date": "2026-12-11", "source_url": "https://hnx.vn/bbb"}],
        },
        # CCC: was rejected on Dec 10 -> returns via new linked proposed revision
        {**dec10_rows[2], "as_of": "2026-12-11"},
        # DDD: unchanged evidence, was in the same submitted batch as BBB -> batch invalidated, DDD returns to decided
        {**dec10_rows[3], "as_of": "2026-12-11"},
    ]

    with psycopg.connect(desk_pg_db, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (ws_id,))
            cur.execute(
                """
                INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind)
                VALUES (%s, %s, 1, '2026-12-10', 'bootstrap')
                """,
                (ws_id, pol_id),
            )
            cur.execute(
                "UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s",
                (pol_id, ws_id),
            )
            cur.execute(
                """
                INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
                VALUES
                    (%s, %s, 'HOSE', 'AAA', 40.00),
                    (%s, %s, 'HNX',  'BBB', 40.00),
                    (%s, %s, 'HOSE', 'CCC', 50.00),
                    (%s, %s, 'HOSE', 'DDD', 50.00)
                """,
                (ws_id, pol_id, ws_id, pol_id, ws_id, pol_id, ws_id, pol_id),
            )
            cur.execute(
                """
                INSERT INTO public.desk_runs
                    (workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)
                VALUES
                    (%s, %s, '2026-12-10', 'hash-dec10', '{}'::jsonb, 'full_market_live', '0.1.0', 'cfg-1'),
                    (%s, %s, '2026-12-11', 'hash-dec11', '{}'::jsonb, 'full_market_live', '0.1.0', 'cfg-1')
                """,
                (ws_id, run_dec10, ws_id, run_dec11),
            )
        conn.commit()

        # Browser roles cannot execute desk_refresh_proposals.
        for role in ("anon", "authenticated"):
            with pytest.raises(errors.InsufficientPrivilege):
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(f"SET LOCAL ROLE {role}")
                        cur.execute(
                            "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                            (ws_id, run_dec10, json.dumps(dec10_rows)),
                        )

        # 1. Run Dec 10 as service_role.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                    (ws_id, run_dec10, json.dumps(dec10_rows)),
                )
                res_dec10 = cur.fetchone()[0]
        assert res_dec10["created"] == 4
        assert res_dec10["superseded"] == 0
        assert res_dec10["invalidated_batches"] == 0

        # Capture Dec 10 IDs & original created_at timestamps, then simulate maker decisions & batches.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticker, id, created_at FROM public.proposals WHERE workspace_id = %s ORDER BY ticker",
                (ws_id,),
            )
            dec10_meta = {row[0]: {"id": row[1], "created_at": row[2]} for row in cur.fetchall()}

            dec_aaa = uuid.uuid4()
            dec_bbb = uuid.uuid4()
            dec_ccc = uuid.uuid4()
            dec_ddd = uuid.uuid4()
            cur.execute(
                """
                INSERT INTO public.decisions
                    (workspace_id, id, proposal_id, proposal_revision, maker_id, action, ratio_pct, reason)
                VALUES
                    (%s, %s, %s, 1, %s, 'override', 30.00, 'liquidity cut'),
                    (%s, %s, %s, 1, %s, 'approve',  20.00, NULL),
                    (%s, %s, %s, 1, %s, 'approve',  30.00, NULL),
                    (%s, %s, %s, 1, %s, 'approve',  30.00, NULL)
                """,
                (
                    ws_id, dec_aaa, dec10_meta["AAA"]["id"], maker_id,
                    ws_id, dec_bbb, dec10_meta["BBB"]["id"], maker_id,
                    ws_id, dec_ccc, dec10_meta["CCC"]["id"], maker_id,
                    ws_id, dec_ddd, dec10_meta["DDD"]["id"], maker_id,
                ),
            )
            # AAA stays decided; BBB + DDD are submitted in batch_submitted_id; CCC was rejected in batch_rejected_id.
            cur.execute(
                "UPDATE public.proposals SET status = 'decided' WHERE workspace_id = %s AND id = %s",
                (ws_id, dec10_meta["AAA"]["id"]),
            )
            cur.execute(
                "UPDATE public.proposals SET status = 'submitted' WHERE workspace_id = %s AND id = ANY(%s)",
                (ws_id, [dec10_meta["BBB"]["id"], dec10_meta["DDD"]["id"]]),
            )
            cur.execute(
                "UPDATE public.proposals SET status = 'rejected' WHERE workspace_id = %s AND id = %s",
                (ws_id, dec10_meta["CCC"]["id"]),
            )
            cur.execute(
                """
                INSERT INTO public.batches
                    (workspace_id, id, maker_id, base_policy_id, run_id, revision, status, checker_id, checker_reason)
                VALUES
                    (%s, %s, %s, %s, %s, 1, 'submitted', NULL, NULL),
                    (%s, %s, %s, %s, %s, 1, 'rejected',  %s,   'needs review')
                """,
                (
                    ws_id, batch_submitted_id, maker_id, pol_id, run_dec10,
                    ws_id, batch_rejected_id, maker_id, pol_id, run_dec10, checker_id,
                ),
            )
            cur.execute(
                """
                INSERT INTO public.batch_items (workspace_id, batch_id, proposal_id, decision_id)
                VALUES
                    (%s, %s, %s, %s),
                    (%s, %s, %s, %s),
                    (%s, %s, %s, %s)
                """,
                (
                    ws_id, batch_submitted_id, dec10_meta["BBB"]["id"], dec_bbb,
                    ws_id, batch_submitted_id, dec10_meta["DDD"]["id"], dec_ddd,
                    ws_id, batch_rejected_id, dec10_meta["CCC"]["id"], dec_ccc,
                ),
            )
        conn.commit()

        # 2. Run Dec 11 refresh as service_role.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                    (ws_id, run_dec11, json.dumps(dec11_rows)),
                )
                res_dec11 = cur.fetchone()[0]

        assert res_dec11["carried_over"] == 2  # AAA and DDD
        assert res_dec11["superseded"] == 1    # BBB
        assert res_dec11["created"] == 1       # CCC returning from rejected
        assert res_dec11["invalidated_batches"] == 1

        with conn.cursor() as cur:
            # Exactly one active proposal per ticker.
            cur.execute(
                """
                SELECT ticker, COUNT(*)
                FROM public.proposals
                WHERE workspace_id = %s AND status IN ('proposed', 'decided', 'submitted')
                GROUP BY ticker
                ORDER BY ticker
                """,
                (ws_id,),
            )
            assert cur.fetchall() == [("AAA", 1), ("BBB", 1), ("CCC", 1), ("DDD", 1)]

            # AAA carried over: same id, rev 1, status decided, original created_at, updated evidence date Dec 11.
            cur.execute(
                "SELECT id, revision, status, as_of, created_at, run_id FROM public.proposals WHERE workspace_id = %s AND ticker = 'AAA'",
                (ws_id,),
            )
            aaa_rows = cur.fetchall()
            assert len(aaa_rows) == 1
            assert aaa_rows[0][0] == dec10_meta["AAA"]["id"]
            assert aaa_rows[0][1] == 1
            assert aaa_rows[0][2] == "decided"
            assert aaa_rows[0][3] == date(2026, 12, 11)
            assert aaa_rows[0][4] == dec10_meta["AAA"]["created_at"]
            assert aaa_rows[0][5] == run_dec11

            # BBB: rev 1 preserved as superseded (original Dec 10 as_of & created_at), rev 2 active proposed on Dec 11.
            cur.execute(
                """
                SELECT id, revision, status, supersedes_id, as_of, created_at, action, proposed_ratio_pct, p_ineligible_next
                FROM public.proposals
                WHERE workspace_id = %s AND ticker = 'BBB'
                ORDER BY revision ASC
                """,
                (ws_id,),
            )
            bbb_rows = cur.fetchall()
            assert len(bbb_rows) == 2
            assert bbb_rows[0][0] == dec10_meta["BBB"]["id"]
            assert bbb_rows[0][1] == 1
            assert bbb_rows[0][2] == "superseded"
            assert bbb_rows[0][4] == date(2026, 12, 10)
            assert bbb_rows[0][5] == dec10_meta["BBB"]["created_at"]
            assert bbb_rows[1][1] == 2
            assert bbb_rows[1][2] == "proposed"
            assert bbb_rows[1][3] == dec10_meta["BBB"]["id"]
            assert bbb_rows[1][4] == date(2026, 12, 11)
            assert bbb_rows[1][6] == "remove"
            assert bbb_rows[1][7] == Decimal("0.00")
            assert bbb_rows[1][8] is None

            # Submitted batch containing BBB is invalidated; unchanged sibling DDD returns to decided.
            cur.execute(
                "SELECT status, revision FROM public.batches WHERE workspace_id = %s AND id = %s",
                (ws_id, batch_submitted_id),
            )
            assert cur.fetchone() == ("invalidated", 2)

            cur.execute(
                "SELECT id, revision, status, as_of, created_at FROM public.proposals WHERE workspace_id = %s AND ticker = 'DDD'",
                (ws_id,),
            )
            ddd_row = cur.fetchone()
            assert ddd_row == (dec10_meta["DDD"]["id"], 1, "decided", date(2026, 12, 11), dec10_meta["DDD"]["created_at"])

            # CCC returned via linked rev 2 while old rejected rev 1 & decisions/batch_items remain preserved.
            cur.execute(
                "SELECT id, revision, status, supersedes_id, as_of FROM public.proposals WHERE workspace_id = %s AND ticker = 'CCC' ORDER BY revision",
                (ws_id,),
            )
            ccc_rows = cur.fetchall()
            assert len(ccc_rows) == 2
            assert ccc_rows[0][0] == dec10_meta["CCC"]["id"]
            assert ccc_rows[0][2] == "rejected"
            assert ccc_rows[1][1] == 2
            assert ccc_rows[1][2] == "proposed"
            assert ccc_rows[1][3] == dec10_meta["CCC"]["id"]
            assert ccc_rows[1][4] == date(2026, 12, 11)

            # All 4 original decisions and all 3 batch_items are still preserved.
            cur.execute("SELECT COUNT(*) FROM public.decisions WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == 4
            cur.execute("SELECT COUNT(*) FROM public.batch_items WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == 3

            # Count proposals and audit events before exact replay.
            cur.execute("SELECT COUNT(*) FROM public.proposals WHERE workspace_id = %s", (ws_id,))
            prop_count_before = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM public.audit_log WHERE workspace_id = %s", (ws_id,))
            audit_count_before = cur.fetchone()[0]
            assert audit_count_before > 0

        # 3. Repeat exact same Dec 11 run/hash -> ZERO new rows and ZERO new audit events.
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(
                    "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                    (ws_id, run_dec11, json.dumps(dec11_rows)),
                )
                res_replay = cur.fetchone()[0]

        assert res_replay["created"] == 0
        assert res_replay["carried_over"] == 0
        assert res_replay["superseded"] == 0
        assert res_replay["unchanged"] == 4
        assert res_replay["invalidated_batches"] == 0
        assert res_replay["audit_events"] == 0

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM public.proposals WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == prop_count_before
            cur.execute("SELECT COUNT(*) FROM public.audit_log WHERE workspace_id = %s", (ws_id,))
            assert cur.fetchone()[0] == audit_count_before

        # 4. Mismatched current_ratio_pct vs policy_items is rejected atomically.
        bad_rows = [{**dec11_rows[0], "current_ratio_pct": "50.00"}]  # policy_items has AAA=40.00
        with pytest.raises(errors.InvalidParameterValue):
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role")
                    cur.execute(
                        "SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)",
                        (ws_id, run_dec11, json.dumps(bad_rows)),
                    )
