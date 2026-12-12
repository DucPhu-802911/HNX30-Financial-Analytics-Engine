"""Unit tests for Task 6: corporate actions crawler and adjusted-price check.

All tests run offline against real downloaded fixtures in `tests/fixtures/phase1/`.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pandas as pd
import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ingestion.corporate_actions import (
    CORPORATE_ACTION_COLUMNS,
    VALID_ACTION_TYPES,
    check_adjustment,
    crawl_corporate_actions,
    evaluate_adjustments,
    load_corporate_actions_config,
    parse_action_from_title,
    parse_cafef_events_html,
)

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "phase1"

PHASE0_MATCHED_CASES: list[tuple[str, str, str]] = [
    ("FPT", "2026-11-27", "cash_dividend"),
    ("VNM", "2026-11-11", "cash_dividend"),
    ("SHS", "2026-10-08", "cash_dividend"),
    ("FPT", "2026-09-21", "bonus"),
    ("HPG", "2026-05-25", "stock_dividend"),
    ("PVS", "2025-11-27", "stock_dividend"),
    ("FPT", "2025-07-21", "bonus"),
    ("HPG", "2025-06-26", "stock_dividend"),
]


def _load_fixture_actions(tickers: tuple[str, ...]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for tk in tickers:
        html = (FIXTURES_DIR / f"corporate_actions_cafef_{tk}_p1.html").read_text(encoding="utf-8")
        df = parse_cafef_events_html(html, ticker=tk, fetched_at="2026-12-12T05:00:00Z")
        frames.append(df)
    out = pd.concat(frames, ignore_index=True)
    return out.drop_duplicates(
        subset=["ex_date", "ticker", "action_type", "ratio_or_amount"]
    ).reset_index(drop=True)


def test_parse_cafef_html_fixtures_schema_and_agm_filtering() -> None:
    df = _load_fixture_actions(("FPT", "VNM", "SHS", "HPG", "PVS", "MBB", "ACB", "IDC"))
    assert list(df.columns) == CORPORATE_ACTION_COLUMNS
    assert len(df) >= 50
    assert df["source_url"].notna().all()
    assert df["source_url"].str.startswith("https://cafef.vn/").all()
    assert df["fetched_at"].eq("2026-12-12T05:00:00Z").all()
    assert set(df["action_type"].unique()).issubset(set(VALID_ACTION_TYPES))
    assert df["ex_date"].str.match(r"^\d{4}-\d{2}-\d{2}$").all()

    # Pure AGM GDKHQ notices (no cash/stock/bonus/rights/split) must be excluded
    assert not ((df["ticker"] == "PVS") & (df["ex_date"] == "2021-03-25")).any()
    assert not ((df["ticker"] == "SHS") & (df["ex_date"] == "2020-05-19")).any()


def test_parse_multi_action_and_edge_case_titles() -> None:
    # 1. ACB: "trả cổ tức cổ phiếu" (omits "bằng")
    rows = parse_action_from_title(
        "ACB",
        "ACB: 23.5.2025, ngày GDKHQ trả cổ tức năm 2024 bằng tiền (1.000 đ/cp), trả cổ tức cổ phiếu (tỷ lệ 100:15)",
        "/du-lieu/ACB-2309304/acb.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    by_type = {r["action_type"]: r["ratio_or_amount"] for r in rows}
    assert by_type == {"cash_dividend": "1000 VND/share", "stock_dividend": "100:15"}

    # 2. ACB: ratio in parentheses without "bằng cổ phiếu" or "tỷ lệ"
    rows2 = parse_action_from_title(
        "ACB",
        "ACB: 2.6.2022, ngày GDKHQ chi trả cổ tức năm 2021 (100:25)",
        "/du-lieu/ACB-2/acb.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in rows2] == [("stock_dividend", "100:25")]

    # 3. FPT: "bằng tiền (1.000 đ/cp) và cổ phiếu (tỷ lệ 5:1)"
    rows3 = parse_action_from_title(
        "FPT",
        "FPT: 13.6.2022, ngày GDKHQ trả cổ tức còn lại năm 2021 bằng tiền (1.000 đ/cp) và cổ phiếu (tỷ lệ 5:1)",
        "/du-lieu/FPT-453965/fpt.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert {r["action_type"]: r["ratio_or_amount"] for r in rows3} == {
        "cash_dividend": "1000 VND/share",
        "stock_dividend": "5:1",
    }

    # 4. IDC: two cash dividend tranches on same ex_date summed cleanly
    rows4 = parse_action_from_title(
        "IDC",
        "IDC: 3.6.2024, ngày GDKHQ tạm ứng cổ tức đợt 1/2024 (2.000 đ/cp) và đợt 3/2023 (500 đ/cp)",
        "/du-lieu/IDC-1998180/idc.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in rows4] == [
        ("cash_dividend", "2500 VND/share")
    ]

    # 5. SHS: rights subscription price (10.000 đ/cp) must NOT be misparsed as cash_dividend
    rows5 = parse_action_from_title(
        "SHS",
        "SHS: 24.4.2025, ngày GDKHQ trả cổ tức năm 2023 bằng cp (tỷ lệ 100:5) & tăng vốn từ nguồn VCSH (tỷ lệ 100:5) & bán ưu đãi 10.000 đ/cp (tỷ lệ 1:1)",
        "/du-lieu/SHS-2176742/shs.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert {r["action_type"]: r["ratio_or_amount"] for r in rows5} == {
        "stock_dividend": "100:5",
        "bonus": "100:5",
        "rights": "1:1 @ 10000 VND",
    }

    # 6. PVS: stock dividend without "tỷ lệ"
    rows6 = parse_action_from_title(
        "PVS",
        "PVS: 14.9.2026, ngày GDKHQ trả cổ tức năm 2025 bằng cp (100:20)",
        "/du-lieu/PVS-1/pvs.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in rows6] == [("stock_dividend", "100:20")]

    # 7. Split phrasing
    rows7 = parse_action_from_title(
        "ABC",
        "ABC: 10.5.2024, ngày GDKHQ tách cổ phiếu (tỷ lệ 1:2)",
        "/du-lieu/ABC-1/abc.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in rows7] == [("split", "1:2")]


def test_parse_vietnamese_thousands_and_decimals_in_amounts_and_ratios() -> None:
    # Bug fix: VND amounts with both '.' thousands and ',' decimal (e.g. 1.055,1 đ/cp)
    r_bvh1 = parse_action_from_title(
        "BVH",
        "BVH: 14.11.2025, ngày GDKHQ thanh toán cổ tức bằng tiền năm 2024 (1.055,1 đ/cp)",
        "/du-lieu/BVH-2337055/bvh.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in r_bvh1] == [
        ("cash_dividend", "1055.1 VND/share")
    ]

    r_bvh2 = parse_action_from_title(
        "BVH",
        "BVH: 19.11.2024, ngày GDKHQ chi trả cổ tức bằng tiền (1.003,7 đ/cp)",
        "/du-lieu/BVH-2084138/bvh.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in r_bvh2] == [
        ("cash_dividend", "1003.7 VND/share")
    ]

    # Bug fix: Vietnamese '.' thousands separator in ratio terms (10.000:218, 1.000:300, 100.000:30.217)
    r_tpb = parse_action_from_title(
        "TPB",
        "TPB: 30.11.2020, ngày GDKHQ trả cổ tức (tỷ lệ 100:20), thưởng cp (tỷ lệ 10.000:218)",
        "/du-lieu/TPB-991426/tpb.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert {r["action_type"]: r["ratio_or_amount"] for r in r_tpb} == {
        "stock_dividend": "100:20",
        "bonus": "10000:218",
    }

    r_vic = parse_action_from_title(
        "VIC",
        "VIC: 17.8.2021, ngày GDKHQ trả cổ tức năm 2020 (tỷ lệ 1.000:124,9999297)",
        "/du-lieu/VIC-1570501/vic.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in r_vic] == [
        ("stock_dividend", "1000:124.9999297")
    ]

    r_vpb = parse_action_from_title(
        "VPB",
        "VPB: 18.6.2018, ngày GDKHQ trả cổ tức năm 2017 bằng cp (tỷ lệ 100.000:30.217), thưởng cp (tỷ lệ 1.000:316)",
        "/du-lieu/VPB-1141996/vpb.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert {r["action_type"]: r["ratio_or_amount"] for r in r_vpb} == {
        "stock_dividend": "100000:30217",
        "bonus": "1000:316",
    }

    # Bug fix: 4-decimal and 3-decimal right-hand ratios on base 100 (must NOT treat '.' as thousands)
    r_bid1 = parse_action_from_title(
        "BID",
        "BID: 17.8.2026, ngày GDKHQ thưởng cp (tỷ lệ 100:6,8433)",
        "/du-lieu/BID-2951186/bid.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in r_bid1] == [("bonus", "100:6.8433")]

    r_bid2 = parse_action_from_title(
        "BID",
        "BID: 8.12.2026, ngày GDKHQ phát hành cổ phiếu để chi trả cổ tức (tỷ lệ 100:17.9636)",
        "/du-lieu/BID-3034250/bid.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in r_bid2] == [
        ("stock_dividend", "100:17.9636")
    ]

    r_dec3 = parse_action_from_title(
        "SSB",
        "SSB: 28.5.2026, ngày GDKHQ trả cổ tức năm 2025 bằng cổ phiếu (tỷ lệ 100:20.520)",
        "/du-lieu/SSB-2895179/ssb.chn",
        fetched_at="2026-12-12T05:00:00Z",
    )
    assert [(r["action_type"], r["ratio_or_amount"]) for r in r_dec3] == [
        ("stock_dividend", "100:20.52")
    ]

    # And evaluate_adjustments must compute 1/(1 + 0.068433) = 0.93595 for 100:6.8433 (not 1/69.43)
    ohlcv_bid = pd.DataFrame(
        [
            {"date": "2026-08-14", "ticker": "BID", "close": 38.25, "adj_close": 30.3485},
            {"date": "2026-08-17", "ticker": "BID", "close": 35.90, "adj_close": 30.4333},
        ]
    )
    eval_bid = evaluate_adjustments(ohlcv_bid, pd.DataFrame(r_bid1), tol_pct=0.75)
    assert len(eval_bid) == 1
    assert eval_bid.iloc[0]["status"] == "MATCH"
    assert eval_bid.iloc[0]["abs_err_pct"] < 0.05


def test_check_adjustment_phase0_eight_matched_cases() -> None:
    ohlcv = pd.read_csv(FIXTURES_DIR / "corporate_actions_ohlcv_slice.csv")
    all_actions = _load_fixture_actions(("FPT", "VNM", "SHS", "HPG", "PVS"))

    # Restrict strictly to the 8 Phase 0 matched (ticker, ex_date) pairs
    keys = {(tk, ex) for tk, ex, _ in PHASE0_MATCHED_CASES}
    mask = all_actions.apply(lambda r: (r["ticker"], r["ex_date"]) in keys, axis=1)
    actions_8 = all_actions.loc[mask].reset_index(drop=True)
    assert len(actions_8) == 8

    evaluated = evaluate_adjustments(ohlcv, actions_8)
    assert len(evaluated) == 8
    assert (evaluated["status"] == "MATCH").all()
    assert evaluated["abs_err_pct"].max() < 0.05

    mismatches = check_adjustment(ohlcv, actions_8)
    assert mismatches.empty


def test_check_adjustment_multi_action_and_unpriced_rights() -> None:
    ohlcv = pd.read_csv(FIXTURES_DIR / "corporate_actions_ohlcv_slice.csv")
    all_actions = _load_fixture_actions(("FPT", "ACB", "IDC", "MBB"))

    multi_keys = {
        ("FPT", "2024-06-12"),
        ("ACB", "2026-06-15"),
        ("ACB", "2025-05-23"),
        ("IDC", "2024-06-03"),
        ("MBB", "2025-08-13"),
        ("MBB", "2026-08-11"),  # stock_dividend + unpriced rights -> must be skipped, not false mismatch
    }
    mask = all_actions.apply(lambda r: (r["ticker"], r["ex_date"]) in multi_keys, axis=1)
    sub_actions = all_actions.loc[mask].reset_index(drop=True)

    evaluated = evaluate_adjustments(ohlcv, sub_actions)
    # 5 computable multi-action dates evaluated and matched; MBB 2026-08-11 skipped due to unpriced rights
    assert len(evaluated) == 5
    assert (evaluated["status"] == "MATCH").all()
    assert check_adjustment(ohlcv, sub_actions).empty


def test_check_adjustment_reports_synthetic_unadjusted_gap() -> None:
    ohlcv = pd.read_csv(FIXTURES_DIR / "corporate_actions_ohlcv_slice.csv").copy()
    actions = pd.DataFrame(
        [
            {
                "ex_date": "2026-11-27",
                "ticker": "FPT",
                "action_type": "cash_dividend",
                "ratio_or_amount": "1000 VND/share",
                "source_url": "https://cafef.vn/du-lieu/FPT-3024825/fpt.chn",
                "fetched_at": "2026-12-12T05:00:00Z",
            },
            {
                "ex_date": "2026-05-25",
                "ticker": "HPG",
                "action_type": "stock_dividend",
                "ratio_or_amount": "10%",
                "source_url": "https://cafef.vn/du-lieu/HPG-2887908/hpg.chn",
                "fetched_at": "2026-12-12T05:00:00Z",
            },
        ]
    )

    # Corrupt HPG's adj_close to equal raw close (unadjusted 10% stock dividend gap)
    hpg_mask = ohlcv["ticker"] == "HPG"
    ohlcv.loc[hpg_mask, "adj_close"] = ohlcv.loc[hpg_mask, "close"]

    mismatches = check_adjustment(ohlcv, actions, tol_pct=0.75)
    assert len(mismatches) == 1
    row = mismatches.iloc[0]
    assert row["ticker"] == "HPG"
    assert row["ex_date"] == "2026-05-25"
    assert row["status"] == "MISMATCH"
    assert pytest.approx(row["observed_k_ratio"], rel=1e-4) == 1.0
    assert pytest.approx(row["theoretical_k_ratio"], rel=1e-4) == 1.0 / 1.10
    assert row["abs_err_pct"] > 9.0


def test_tol_pct_loaded_from_config(tmp_path: Path) -> None:
    cfg = load_corporate_actions_config()
    assert isinstance(cfg["tol_pct"], float)
    assert cfg["tol_pct"] > 0

    ohlcv = pd.read_csv(FIXTURES_DIR / "corporate_actions_ohlcv_slice.csv")
    actions = pd.DataFrame(
        [
            {
                "ex_date": "2026-05-25",
                "ticker": "HPG",
                "action_type": "stock_dividend",
                "ratio_or_amount": "10%",
                "source_url": "https://cafef.vn/du-lieu/HPG-2887908/hpg.chn",
                "fetched_at": "2026-12-12T05:00:00Z",
            }
        ]
    )
    # Real HPG 2026-05-25 error is ~0.019%: ultra-tight 0.005% config flags it, 0.75% passes
    tight_cfg = tmp_path / "data_sources.yml"
    tight_cfg.write_text("corporate_actions:\n  tol_pct: 0.005\n", encoding="utf-8")
    mismatches_tight = check_adjustment(ohlcv, actions, config_path=tight_cfg)
    assert len(mismatches_tight) == 1

    loose_cfg = tmp_path / "data_sources_loose.yml"
    loose_cfg.write_text("corporate_actions:\n  tol_pct: 0.75\n", encoding="utf-8")
    mismatches_loose = check_adjustment(ohlcv, actions, config_path=loose_cfg)
    assert mismatches_loose.empty


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, html_by_ticker: dict[str, str], fail_once_ticker: str | None = None) -> None:
        self.html_by_ticker = html_by_ticker
        self.fail_once_ticker = fail_once_ticker
        self.calls: list[dict[str, Any]] = []
        self._failed = False

    def get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: float = 20.0) -> _FakeResponse:
        params = params or {}
        tk = str(params.get("symbol", "")).upper()
        pg = int(params.get("PageIndex", 1))
        self.calls.append({"url": url, "ticker": tk, "page": pg})
        if self.fail_once_ticker == tk and not self._failed:
            self._failed = True
            raise requests.ConnectionError("transient network error")
        if pg == 1 and tk in self.html_by_ticker:
            return _FakeResponse(self.html_by_ticker[tk], 200)
        return _FakeResponse("<div id='divEvents'><ul class='News_Title_Link'></ul></div>", 200)


def test_crawler_rate_limit_retry_and_resume_cache(tmp_path: Path) -> None:
    html_map = {
        "FPT": (FIXTURES_DIR / "corporate_actions_cafef_FPT_p1.html").read_text(encoding="utf-8"),
        "HPG": (FIXTURES_DIR / "corporate_actions_cafef_HPG_p1.html").read_text(encoding="utf-8"),
    }
    clock = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        clock[0] += dt

    session = _FakeSession(html_map, fail_once_ticker="FPT")
    bronze_dir = tmp_path / "bronze"
    out_csv = tmp_path / "corporate_actions.csv"
    audit_json = tmp_path / "corporate_actions_audit.json"

    summary1 = crawl_corporate_actions(
        tickers=["FPT", "HPG"],
        since="2025-01-01",
        output_path=out_csv,
        bronze_dir=bronze_dir,
        audit_path=audit_json,
        ohlcv_path=FIXTURES_DIR / "corporate_actions_ohlcv_slice.csv",
        max_rps=1.0,
        max_pages=2,
        resume=True,
        session=session,
        monotonic=fake_monotonic,
        sleep=fake_sleep,
    )
    assert out_csv.exists()
    assert audit_json.exists()
    # Retried FPT once, obeyed <= 1 req/s rate limit (sleeps include >= 1.0s pacing + backoff)
    assert len(session.calls) >= 3
    assert any(s >= 1.0 for s in sleeps)
    assert summary1["tickers_requested"] == 2
    assert summary1["total_rows"] >= 6
    assert summary1["adjustment_check"]["mismatches_count"] == 0

    audit_data = json.loads(audit_json.read_text(encoding="utf-8"))
    assert audit_data["by_action_type"]["cash_dividend"] >= 3

    # Second run with resume=True must make ZERO HTTP calls (100% cache hit)
    calls_before = len(session.calls)
    summary2 = crawl_corporate_actions(
        tickers=["FPT", "HPG"],
        since="2025-01-01",
        output_path=out_csv,
        bronze_dir=bronze_dir,
        audit_path=audit_json,
        ohlcv_path=FIXTURES_DIR / "corporate_actions_ohlcv_slice.csv",
        max_rps=1.0,
        max_pages=2,
        resume=True,
        session=session,
        monotonic=fake_monotonic,
        sleep=fake_sleep,
    )
    assert len(session.calls) == calls_before
    assert summary2["total_rows"] == summary1["total_rows"]
