"""Unit and anti-leakage tests for Task 1: Point-in-time marginability label builder.

Covers:
  - decision_dates() ordering and full_list filtering
  - Exact primary (`newly_added_next`) and secondary (`removed_next`) label definitions
  - Review Focus 1: a list announced after `t` must not leak into `eligible` at `t`
  - Review Focus 3: tickers delisted between `t` and next list are excluded & counted, never labelled 0
  - Review Focus 4: missing full-list quarters (e.g. HNX 2023Q1, 2024Q2) skip transitions across the gap
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
import sys

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.marginability.labels import (  # noqa: E402
    LABEL_COLUMNS,
    build_label_audit,
    build_labels,
    decision_dates,
)


def _list_row(
    announce_date: str,
    exchange: str,
    ticker: str,
    list_type: str = "full_list",
    effective_date: str | None = None,
    reason_code: str = "loss_after_tax",
) -> dict[str, str]:
    return {
        "announce_date": announce_date,
        "effective_date": effective_date or announce_date,
        "exchange": exchange,
        "ticker": ticker,
        "list_type": list_type,
        "reason_code": reason_code,
        "reason_text": reason_code,
        "source_url": "https://example.test/list",
        "fetched_at": "2026-12-12T00:00:00Z",
        "parse_method": "xlsx",
    }


def _universe_row(
    ticker: str,
    exchange: str,
    valid_from: str,
    valid_to: str = "",
) -> dict[str, str]:
    return {
        "ticker": ticker,
        "exchange": exchange,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "source": "https://example.test/universe",
    }


def test_decision_dates_orders_full_lists_only() -> None:
    lists = pd.DataFrame(
        [
            _list_row("2025-04-05", "HOSE", "AAA", "full_list"),
            _list_row("2025-01-05", "HOSE", "AAA", "full_list"),
            _list_row("2025-01-05", "HOSE", "BBB", "full_list"),
            _list_row("2025-02-10", "HOSE", "CCC", "addition"),
            _list_row("2025-03-01", "HOSE", "BBB", "removal"),
            _list_row("2025-01-09", "HNX", "HHH", "full_list"),
        ]
    )
    assert decision_dates(lists, "HOSE") == [date(2025, 1, 5), date(2025, 4, 5)]
    assert decision_dates(lists, "HNX") == [date(2025, 1, 9)]
    assert decision_dates(lists, "UPCOM") == []


def test_label_definition_small_fixture() -> None:
    lists = pd.DataFrame(
        [
            # 2025Q1 full list (t = 2025-01-05): BBB and CCC are ineligible
            _list_row("2025-01-05", "HOSE", "BBB", "full_list"),
            _list_row("2025-01-05", "HOSE", "CCC", "full_list"),
            # 2025Q2 full list (t_next = 2025-04-05): AAA newly added, BBB stays, CCC removed, IPO1 added (<6m)
            _list_row("2025-04-05", "HOSE", "AAA", "full_list"),
            _list_row("2025-04-05", "HOSE", "BBB", "full_list"),
            _list_row("2025-04-05", "HOSE", "IPO", "full_list", reason_code="listing_lt_6m"),
            _list_row("2025-04-05", "HOSE", "FUEVN100", "full_list", reason_code="fund_nav_below_par"),
        ]
    )
    universe = pd.DataFrame(
        [
            _universe_row("AAA", "HOSE", "2020-01-02"),  # eligible at t, added at t_next -> newly_added_next=1
            _universe_row("DDD", "HOSE", "2020-01-02"),  # eligible at t, stays eligible -> newly_added_next=0
            _universe_row("BBB", "HOSE", "2020-01-02"),  # ineligible at t, stays on list -> removed_next=0
            _universe_row("CCC", "HOSE", "2020-01-02"),  # ineligible at t, removed at t_next -> removed_next=1
            _universe_row("IPO", "HOSE", "2024-11-01"),  # listed < 180d at t -> excluded listing_lt_6m
            _universe_row("NEW", "HOSE", "2025-02-01"),  # not yet listed at t -> absent from t
            _universe_row("FUEVN100", "HOSE", "2020-01-02"),  # ETF -> excluded non_common_stock
        ]
    )
    delisted = pd.DataFrame(columns=["ticker", "exchange", "delisting_date"])

    as_of_dates = decision_dates(lists, "HOSE")
    out = build_labels(lists, universe, delisted, as_of_dates)

    assert list(out.columns) == LABEL_COLUMNS
    # Only 2025-01-05 has a next full list; 2025-04-05 has no next list so must not produce rows
    assert set(out["as_of"]) == {date(2025, 1, 5)}
    assert "NEW" not in set(out["ticker"])

    by_tk = out.set_index("ticker")

    # AAA: eligible, newly added on next list
    assert bool(by_tk.loc["AAA", "eligible"]) is True
    assert int(by_tk.loc["AAA", "newly_added_next"]) == 1
    assert pd.isna(by_tk.loc["AAA", "removed_next"])
    assert by_tk.loc["AAA", "next_list_announce_date"] == date(2025, 4, 5)
    assert by_tk.loc["AAA", "exclusion_reason"] == ""

    # DDD: eligible, remains eligible
    assert bool(by_tk.loc["DDD", "eligible"]) is True
    assert int(by_tk.loc["DDD", "newly_added_next"]) == 0
    assert pd.isna(by_tk.loc["DDD", "removed_next"])
    assert by_tk.loc["DDD", "exclusion_reason"] == ""

    # BBB: ineligible at t, remains ineligible
    assert bool(by_tk.loc["BBB", "eligible"]) is False
    assert pd.isna(by_tk.loc["BBB", "newly_added_next"])
    assert int(by_tk.loc["BBB", "removed_next"]) == 0
    assert by_tk.loc["BBB", "exclusion_reason"] == ""

    # CCC: ineligible at t, removed at t_next
    assert bool(by_tk.loc["CCC", "eligible"]) is False
    assert pd.isna(by_tk.loc["CCC", "newly_added_next"])
    assert int(by_tk.loc["CCC", "removed_next"]) == 1
    assert by_tk.loc["CCC", "exclusion_reason"] == ""

    # IPO: listed < 6 months at t -> excluded
    assert bool(by_tk.loc["IPO", "eligible"]) is False
    assert pd.isna(by_tk.loc["IPO", "newly_added_next"])
    assert pd.isna(by_tk.loc["IPO", "removed_next"])
    assert by_tk.loc["IPO", "exclusion_reason"] == "listing_lt_6m"

    # ETF: non-common stock -> excluded
    assert bool(by_tk.loc["FUEVN100", "eligible"]) is False
    assert pd.isna(by_tk.loc["FUEVN100", "newly_added_next"])
    assert pd.isna(by_tk.loc["FUEVN100", "removed_next"])
    assert by_tk.loc["FUEVN100", "exclusion_reason"] == "non_common_stock"


def test_review_focus_1_list_announced_after_t_does_not_leak_into_eligible() -> None:
    """Review Focus 1: a list/addition announced 1 day after `t` (even if effective_date <= t)
    must NOT change `eligible` at `t`."""
    base_lists = pd.DataFrame(
        [
            _list_row("2025-01-05", "HOSE", "BBB", "full_list"),
            _list_row("2025-04-05", "HOSE", "AAA", "full_list"),
            _list_row("2025-04-05", "HOSE", "BBB", "full_list"),
        ]
    )
    # Append an ad-hoc addition announced ONE DAY AFTER t (2025-01-06) with effective_date == t
    # and another addition on 2025-02-01. Neither is visible at t = 2025-01-05.
    lists_with_future = pd.concat(
        [
            base_lists,
            pd.DataFrame(
                [
                    _list_row(
                        "2025-01-06",
                        "HOSE",
                        "AAA",
                        list_type="addition",
                        effective_date="2025-01-05",
                    ),
                    _list_row(
                        "2025-01-06",
                        "HOSE",
                        "BBB",
                        list_type="removal",
                        effective_date="2025-01-05",
                    ),
                ]
            ),
        ],
        ignore_index=True,
    )
    universe = pd.DataFrame(
        [
            _universe_row("AAA", "HOSE", "2019-01-02"),
            _universe_row("BBB", "HOSE", "2019-01-02"),
            _universe_row("CCC", "HOSE", "2019-01-02"),
        ]
    )
    delisted = pd.DataFrame(columns=["ticker", "exchange", "delisting_date"])

    out_base = build_labels(base_lists, universe, delisted, [date(2025, 1, 5)])
    out_future = build_labels(lists_with_future, universe, delisted, [date(2025, 1, 5)])

    pd.testing.assert_frame_equal(out_base, out_future)
    by_tk = out_future.set_index("ticker")
    assert bool(by_tk.loc["AAA", "eligible"]) is True
    assert int(by_tk.loc["AAA", "newly_added_next"]) == 1
    assert bool(by_tk.loc["BBB", "eligible"]) is False
    assert int(by_tk.loc["BBB", "removed_next"]) == 0


def test_review_focus_3_delisted_between_t_and_next_list_excluded_and_counted() -> None:
    """Review Focus 3: a ticker delisted between `t` and `t_next` has undefined label ->
    excluded with `delisted_before_next_list`, never labelled 0 (nor removed_next=1), and counted."""
    lists = pd.DataFrame(
        [
            _list_row("2022-04-05", "HOSE", "DL2", "full_list"),
            _list_row("2022-07-04", "HOSE", "AAA", "full_list"),
        ]
    )
    universe = pd.DataFrame(
        [
            _universe_row("AAA", "HOSE", "2018-01-02"),
            _universe_row("BBB", "HOSE", "2018-01-02"),
            # Also test exit via universe_history.valid_to between t and t_next
            _universe_row("EX1", "HOSE", "2018-01-02", valid_to="2022-06-01"),
        ]
    )
    delisted = pd.DataFrame(
        [
            # DL1 was eligible at t, delisted before t_next -> must NOT be labelled newly_added_next=0
            {"ticker": "DL1", "exchange": "HOSE", "delisting_date": "2022-05-23", "date": "2022-04-01"},
            # DL2 was ineligible at t, delisted before t_next -> must NOT be labelled removed_next=1
            {"ticker": "DL2", "exchange": "HOSE", "delisting_date": "2022-06-10", "date": "2022-04-01"},
            # DL3 was already delisted BEFORE t -> not in universe at t at all
            {"ticker": "DL3", "exchange": "HOSE", "delisting_date": "2022-03-01", "date": "2022-02-28"},
            # DL4 delists AFTER t_next -> still active through t_next, valid label!
            {"ticker": "DL4", "exchange": "HOSE", "delisting_date": "2022-09-05", "date": "2022-04-01"},
        ]
    )

    out = build_labels(lists, universe, delisted, [date(2022, 4, 5)])
    assert "DL3" not in set(out["ticker"])

    by_tk = out.set_index("ticker")
    for tk in ("DL1", "DL2", "EX1"):
        assert by_tk.loc[tk, "exclusion_reason"] == "delisted_before_next_list"
        assert pd.isna(by_tk.loc[tk, "newly_added_next"])
        assert pd.isna(by_tk.loc[tk, "removed_next"])

    # DL1 was eligible at t (point-in-time), DL2 was ineligible at t
    assert bool(by_tk.loc["DL1", "eligible"]) is True
    assert bool(by_tk.loc["DL2", "eligible"]) is False

    # DL4 delisted after t_next -> valid eligible row (not on t_next -> 0)
    assert by_tk.loc["DL4", "exclusion_reason"] == ""
    assert bool(by_tk.loc["DL4", "eligible"]) is True
    assert int(by_tk.loc["DL4", "newly_added_next"]) == 0

    audit = build_label_audit(out, lists)
    assert audit["exclusions"]["delisted_before_next_list"] == 3


def test_review_focus_4_missing_quarter_gap_skipped_for_that_exchange_only() -> None:
    """Review Focus 4: HNX missing 2023Q1 and 2024Q2 skips transitions across the gap
    for HNX while HOSE keeps its valid adjacent transitions."""
    lists = pd.DataFrame(
        [
            # HNX: 2022Q4, (missing 2023Q1!), 2023Q2, 2023Q3, ..., 2024Q1, (missing 2024Q2!), 2024Q3
            _list_row("2022-10-10", "HNX", "H1", "full_list"),
            _list_row("2023-04-06", "HNX", "H1", "full_list"),
            _list_row("2023-04-06", "HNX", "H2", "full_list"),
            _list_row("2023-07-06", "HNX", "H1", "full_list"),
            _list_row("2024-01-05", "HNX", "H1", "full_list"),
            _list_row("2024-07-05", "HNX", "H2", "full_list"),
            # HOSE: consecutive 2022Q4 -> 2023Q1 -> 2023Q2
            _list_row("2022-10-04", "HOSE", "S1", "full_list"),
            _list_row("2023-01-03", "HOSE", "S1", "full_list"),
            _list_row("2023-01-03", "HOSE", "S2", "full_list"),
            _list_row("2023-04-05", "HOSE", "S1", "full_list"),
        ]
    )
    universe = pd.DataFrame(
        [
            _universe_row("H1", "HNX", "2018-01-02"),
            _universe_row("H2", "HNX", "2018-01-02"),
            _universe_row("S1", "HOSE", "2018-01-02"),
            _universe_row("S2", "HOSE", "2018-01-02"),
        ]
    )
    delisted = pd.DataFrame(columns=["ticker", "exchange", "delisting_date"])

    all_dates = sorted(set(decision_dates(lists, "HNX") + decision_dates(lists, "HOSE")))
    out = build_labels(lists, universe, delisted, all_dates)

    hnx_dates = set(out.loc[out["exchange"] == "HNX", "as_of"])
    hose_dates = set(out.loc[out["exchange"] == "HOSE", "as_of"])

    # HNX 2022-10-10 -> 2023-04-06 (missing 2023Q1) MUST be skipped
    # HNX 2023-07-06 -> 2024-01-05 (missing 2023Q4 in this fixture) MUST be skipped
    # HNX 2024-01-05 -> 2024-07-05 (missing 2024Q2) MUST be skipped
    # Only HNX 2023-04-06 -> 2023-07-06 is strictly adjacent!
    assert hnx_dates == {date(2023, 4, 6)}
    assert set(out.loc[out["exchange"] == "HNX", "next_list_announce_date"]) == {date(2023, 7, 6)}

    # HOSE 2022Q4 -> 2023Q1 and 2023Q1 -> 2023Q2 are both adjacent and preserved!
    assert hose_dates == {date(2022, 10, 4), date(2023, 1, 3)}
    audit = build_label_audit(out, lists)
    assert "2022-10-10" in audit["skipped_decision_dates"]["HNX"]["quarter_gap"]
    assert "2024-01-05" in audit["skipped_decision_dates"]["HNX"]["quarter_gap"]


def test_real_data_labels_and_audit_artifacts() -> None:
    """Verify the generated Task 1 artifacts (`data/marginability_labels.csv` and `audit.json`)."""
    import json
    from risk.marginability.labels import DEFAULT_AUDIT_PATH, DEFAULT_LABELS_PATH, load_labels

    assert DEFAULT_LABELS_PATH.exists(), "Missing data/marginability_labels.csv"
    assert DEFAULT_AUDIT_PATH.exists(), "Missing data/marginability_audit.json"

    df = load_labels(DEFAULT_LABELS_PATH)
    assert list(df.columns) == LABEL_COLUMNS
    assert len(df) > 0
    assert int(df.duplicated(subset=["as_of", "exchange", "ticker"]).sum()) == 0

    # HNX gap dates (2022Q4 -> 2023Q2 and 2024Q1 -> 2024Q3) must never appear in HNX labels
    hnx_dates = set(df.loc[df["exchange"] == "HNX", "as_of"])
    assert date(2022, 10, 10) not in hnx_dates
    assert date(2024, 1, 5) not in hnx_dates

    # Excluded rows must never be labelled 0 or 1
    excl = df.loc[df["exclusion_reason"] != ""]
    assert excl["newly_added_next"].isna().all()
    assert excl["removed_next"].isna().all()

    audit = json.loads(DEFAULT_AUDIT_PATH.read_text(encoding="utf-8"))
    lbl_audit = audit["labels"]
    assert lbl_audit["total_rows"] == len(df)
    assert lbl_audit["exclusions"]["delisted_before_next_list"] > 0
    assert "phase0_comparison" in lbl_audit

