"""Offline tests for Task 4: full-market universe history and monthly-partitioned OHLCV."""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from ingestion.crawl_expanded_universe import OUTPUT_COLUMNS, Symbol
from ingestion.full_market import (
    PARQUET_COLUMNS,
    UNIVERSE_HISTORY_COLUMNS,
    PerHostRateLimiter,
    apply_universe_validity,
    assign_shards,
    load_full_market,
    load_universe_history,
    merge_shard_outputs,
    parse_hnx_listed_payload,
    parse_hsx_listed_payload,
    reconcile_universe_history,
    run_backfill,
    save_universe_history,
    tickers_for_shard,
    update_full_market_daily,
    write_monthly_partitions,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "phase1"
PHASE0_UNIVERSE_CSV = REPO_ROOT / "docs" / "phase0" / "full_market_universe.csv"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "backfill_full_market.yml"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_cap_fixtures() -> tuple[pd.DataFrame, pd.DataFrame]:
    cafef = pd.read_csv(FIXTURES_DIR / "full_market_cap_cafef.csv", parse_dates=["date"])
    vnd = pd.read_csv(FIXTURES_DIR / "full_market_cap_vndirect.csv", parse_dates=["date"])
    return cafef, vnd


def _synthetic_cafef_vnd(
    ticker: str,
    dates: pd.DatetimeIndex,
    close: np.ndarray,
    factor: float = 1.0,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    raw = np.asarray(close, dtype=float)
    adj = raw * factor
    k = adj / raw
    cafef = pd.DataFrame(
        {
            "date": dates,
            "ticker": ticker,
            "open": raw * k,
            "high": raw * 1.01 * k,
            "low": raw * 0.99 * k,
            "close": adj,
            "raw_close": raw,
            "volume": 500_000.0,
            "value_vnd": raw * 500_000.0 * 1000.0,
            "source": "cafef",
        }
    )
    vnd = pd.DataFrame(
        {
            "date": dates,
            "ticker": ticker,
            "open": adj,
            "high": adj * 1.01,
            "low": adj * 0.99,
            "close": adj,
            "raw_close": adj,
            "volume": 500_000.0,
            "value_vnd": adj * 500_000.0 * 1000.0,
            "source": "vndirect_fallback",
        }
    )
    return cafef, vnd


# ---------------------------------------------------------------------------
# 1. Deterministic shard assignment (711 tickers -> 3 shards, exact coverage)
# ---------------------------------------------------------------------------
def test_shard_assignment_is_deterministic_and_covers_every_ticker_once() -> None:
    uni = pd.read_csv(PHASE0_UNIVERSE_CSV)
    tickers = uni["ticker"].astype(str).tolist()
    assert len(tickers) == 711

    shards_a = assign_shards(tickers, shard_count=3)
    shuffled = list(tickers)
    random.Random(12345).shuffle(shuffled)
    shards_b = assign_shards(shuffled, shard_count=3)

    assert shards_a == shards_b
    assert set(shards_a.keys()) == {0, 1, 2}

    # Pairwise disjoint and covers every ticker exactly once
    all_assigned = [tk for idx in range(3) for tk in shards_a[idx]]
    assert len(all_assigned) == len(set(all_assigned)) == 711
    assert set(all_assigned) == {t.upper() for t in tickers}

    # Balanced across 3 shards (711 / 3 = 237 each)
    assert [len(shards_a[i]) for i in range(3)] == [237, 237, 237]

    # tickers_for_shard helper agrees with assign_shards
    for i in range(3):
        assert tickers_for_shard(shuffled, shard_index=i, shard_count=3) == shards_a[i]


# ---------------------------------------------------------------------------
# 2. Review Focus 5: re-running a day produces byte-identical partitions
# ---------------------------------------------------------------------------
def test_rerunning_same_day_produces_byte_identical_partitions(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    audit_path = tmp_path / "full_market_audit.json"
    quar_path = tmp_path / "full_market_quarantine.csv"

    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": "CAP",
                    "exchange": "HNX",
                    "valid_from": "2008-01-09",
                    "valid_to": "",
                    "source": "https://hnx.vn/ModuleIssuer/List/ListSearch_Datas",
                }
            ]
        ),
        uni_path,
    )

    cap_c, cap_v = _load_cap_fixtures()

    def fake_fetch(sym: Symbol, start: datetime, end: datetime) -> tuple[pd.DataFrame, pd.DataFrame]:
        c = cap_c.loc[(cap_c["date"] >= pd.Timestamp(start)) & (cap_c["date"] <= pd.Timestamp(end))].copy()
        v = cap_v.loc[(cap_v["date"] >= pd.Timestamp(start)) & (cap_v["date"] <= pd.Timestamp(end))].copy()
        return c, v

    # Initial backfill through 2026-12-10
    run_backfill(
        start=date(2026, 10, 1),
        end=date(2026, 12, 10),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        bronze_dir=tmp_path / "bronze",
        clock=lambda: datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),  # 17:00 ICT
        fetch_fn=fake_fetch,
    )

    oct_p = data_dir / "year=2026" / "month=10.parquet"
    nov_p = data_dir / "year=2026" / "month=11.parquet"
    dec_p = data_dir / "year=2026" / "month=12.parquet"
    assert oct_p.exists() and nov_p.exists() and dec_p.exists()

    oct_before = _sha256(oct_p)
    nov_before = _sha256(nov_p)
    oct_mtime_before = oct_p.stat().st_mtime_ns
    nov_mtime_before = nov_p.stat().st_mtime_ns

    # First daily run on 2026-12-11 (after 15:30 ICT cutoff) appends 2026-12-11 to Dec ONLY
    res1 = update_full_market_daily(
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        clock=lambda: datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc),  # 16:00 ICT
        fetch_fn=fake_fetch,
    )
    assert res1["CAP"]["status"] == "appended"
    assert res1["CAP"]["sessions_added"] == 1
    # Earlier months were NOT rewritten
    assert _sha256(oct_p) == oct_before and oct_p.stat().st_mtime_ns == oct_mtime_before
    assert _sha256(nov_p) == nov_before and nov_p.stat().st_mtime_ns == nov_mtime_before

    hashes_after_run1 = {p.relative_to(data_dir).as_posix(): _sha256(p) for p in sorted(data_dir.rglob("*.parquet"))}

    # Second daily run on the SAME day (later wall-clock time: 19:37 ICT = 12:37 UTC)
    res2 = update_full_market_daily(
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        clock=lambda: datetime(2026, 12, 11, 12, 37, tzinfo=timezone.utc),  # 19:37 ICT
        fetch_fn=fake_fetch,
    )
    assert res2["CAP"]["status"] == "unchanged"
    hashes_after_run2 = {p.relative_to(data_dir).as_posix(): _sha256(p) for p in sorted(data_dir.rglob("*.parquet"))}
    assert hashes_after_run1 == hashes_after_run2


# ---------------------------------------------------------------------------
# 3. Review Focus 4: ticker moved to UPCoM stops at valid_to; transfer tags exchange
# ---------------------------------------------------------------------------
def test_ticker_moved_to_upcom_stops_at_valid_to(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    audit_path = tmp_path / "full_market_audit.json"
    quar_path = tmp_path / "full_market_quarantine.csv"

    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": "FLC",
                    "exchange": "HOSE",
                    "valid_from": "2020-01-01",
                    "valid_to": "2026-11-16",
                    "source": "https://api.hsx.vn/l/api/v1/1/securities/stock",
                }
            ]
        ),
        uni_path,
    )

    all_dates = pd.bdate_range("2026-10-01", "2026-12-11")
    closes = np.linspace(5.0, 6.5, len(all_dates)).round(2)
    full_c, full_v = _synthetic_cafef_vnd("FLC", all_dates, closes)

    # Deliberately return bars AFTER valid_to (simulating UPCoM post-transfer bars on CafeF)
    def leaky_fetch(sym: Symbol, start: datetime, end: datetime) -> tuple[pd.DataFrame, pd.DataFrame]:
        return full_c.copy(), full_v.copy()

    run_backfill(
        start=date(2026, 10, 1),
        end=date(2026, 12, 11),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        bronze_dir=tmp_path / "bronze",
        clock=lambda: datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        fetch_fn=leaky_fetch,
    )

    loaded = load_full_market(date(2026, 10, 1), date(2026, 12, 31), data_dir=data_dir)
    assert not loaded.empty
    assert loaded["date"].max() == pd.Timestamp("2026-11-16")
    assert not (data_dir / "year=2026" / "month=12.parquet").exists()

    # Subsequent daily update also must NOT append rows after valid_to
    res = update_full_market_daily(
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        clock=lambda: datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc),
        fetch_fn=leaky_fetch,
    )
    assert res["FLC"]["status"] in {"inactive_after_valid_to", "unchanged"}
    loaded2 = load_full_market(date(2026, 10, 1), date(2026, 12, 31), data_dir=data_dir)
    assert loaded2["date"].max() == pd.Timestamp("2026-11-16")


def test_exchange_transfer_uses_exchange_valid_at_each_date(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    audit_path = tmp_path / "full_market_audit.json"
    quar_path = tmp_path / "full_market_quarantine.csv"

    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": "ACB",
                    "exchange": "HNX",
                    "valid_from": "2020-01-01",
                    "valid_to": "2026-11-13",
                    "source": "https://hnx.vn/ModuleIssuer/List/ListSearch_Datas",
                },
                {
                    "ticker": "ACB",
                    "exchange": "HOSE",
                    "valid_from": "2026-11-16",
                    "valid_to": "",
                    "source": "https://api.hsx.vn/l/api/v1/1/securities/stock",
                },
            ]
        ),
        uni_path,
    )

    all_dates = pd.bdate_range("2026-11-02", "2026-12-04")
    closes = np.linspace(24.0, 26.0, len(all_dates)).round(2)
    full_c, full_v = _synthetic_cafef_vnd("ACB", all_dates, closes)

    run_backfill(
        start=date(2026, 11, 1),
        end=date(2026, 12, 4),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        bronze_dir=tmp_path / "bronze",
        clock=lambda: datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
        fetch_fn=lambda sym, s, e: (full_c.copy(), full_v.copy()),
    )

    loaded = load_full_market(date(2026, 11, 1), date(2026, 12, 4), data_dir=data_dir)
    hnx_part = loaded.loc[loaded["date"] <= pd.Timestamp("2026-11-13")]
    hose_part = loaded.loc[loaded["date"] >= pd.Timestamp("2026-11-16")]
    assert not hnx_part.empty and (hnx_part["exchange"] == "HNX").all()
    assert not hose_part.empty and (hose_part["exchange"] == "HOSE").all()


def test_reconcile_universe_history_tracks_transfer_and_delisting() -> None:
    existing = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "valid_from": "2016-11-25", "valid_to": "", "source": "https://api.hsx.vn/l/api/v1/1/securities/stock"},
            {"ticker": "SHB", "exchange": "HNX", "valid_from": "2009-04-20", "valid_to": "", "source": "https://hnx.vn/ModuleIssuer/List/ListSearch_Datas"},
            {"ticker": "FLC", "exchange": "HOSE", "valid_from": "2011-10-05", "valid_to": "", "source": "https://api.hsx.vn/l/api/v1/1/securities/stock"},
        ]
    )
    current = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "first_trade_date": "2016-11-25", "source": "https://api.hsx.vn/l/api/v1/1/securities/stock"},
            {"ticker": "SHB", "exchange": "HOSE", "first_trade_date": "2021-10-11", "source": "https://api.hsx.vn/l/api/v1/1/securities/stock"},
            {"ticker": "TSA", "exchange": "HOSE", "first_trade_date": "2026-01-07", "source": "https://api.hsx.vn/l/api/v1/1/securities/stock"},
        ]
    )
    updated = reconcile_universe_history(existing, current, as_of=date(2026, 12, 12))
    assert list(updated.columns) == UNIVERSE_HISTORY_COLUMNS

    # AAA stays open on HOSE
    aaa = updated.loc[updated["ticker"] == "AAA"]
    assert len(aaa) == 1 and aaa.iloc[0]["valid_to"] == ""

    # FLC closed because it disappeared (moved to UPCoM / delisted)
    flc = updated.loc[updated["ticker"] == "FLC"]
    assert len(flc) == 1 and flc.iloc[0]["valid_to"] == "2026-12-11"

    # SHB has closed HNX interval + open HOSE interval
    shb = updated.loc[updated["ticker"] == "SHB"].sort_values("valid_from")
    assert len(shb) == 2
    assert shb.iloc[0]["exchange"] == "HNX" and shb.iloc[0]["valid_to"] == "2021-10-10"
    assert shb.iloc[1]["exchange"] == "HOSE" and shb.iloc[1]["valid_from"] == "2021-10-11" and shb.iloc[1]["valid_to"] == ""

    # TSA added as new open listing
    tsa = updated.loc[updated["ticker"] == "TSA"]
    assert len(tsa) == 1 and tsa.iloc[0]["valid_from"] == "2026-01-07" and tsa.iloc[0]["valid_to"] == ""


# ---------------------------------------------------------------------------
# 4. Intraday bars rejected (reusing last_completed_session_date)
# ---------------------------------------------------------------------------
def test_intraday_bars_rejected_via_last_completed_session_date(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    audit_path = tmp_path / "full_market_audit.json"
    quar_path = tmp_path / "full_market_quarantine.csv"

    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": "CAP",
                    "exchange": "HNX",
                    "valid_from": "2008-01-09",
                    "valid_to": "",
                    "source": "https://hnx.vn/ModuleIssuer/List/ListSearch_Datas",
                }
            ]
        ),
        uni_path,
    )
    cap_c, cap_v = _load_cap_fixtures()

    # Seed through 2026-12-10
    run_backfill(
        start=date(2026, 10, 1),
        end=date(2026, 12, 10),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        bronze_dir=tmp_path / "bronze",
        clock=lambda: datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        fetch_fn=lambda sym, s, e: (
            cap_c.loc[(cap_c["date"] >= pd.Timestamp(s)) & (cap_c["date"] <= pd.Timestamp(e))].copy(),
            cap_v.loc[(cap_v["date"] >= pd.Timestamp(s)) & (cap_v["date"] <= pd.Timestamp(e))].copy(),
        ),
    )

    # At 09:40 ICT (02:40 UTC) on Fri 2026-12-11, upstream leaks an intraday 2026-12-11 bar
    seen_ends: list[datetime] = []

    def intraday_leaky_fetch(sym: Symbol, s: datetime, e: datetime) -> tuple[pd.DataFrame, pd.DataFrame]:
        seen_ends.append(e)
        return cap_c.copy(), cap_v.copy()  # includes 2026-12-11!

    res = update_full_market_daily(
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        end=date(2026, 12, 11),  # explicit today mid-session -> must be clamped to 2026-12-10
        clock=lambda: datetime(2026, 12, 11, 2, 40, tzinfo=timezone.utc),  # 09:40 ICT
        fetch_fn=intraday_leaky_fetch,
    )
    assert seen_ends == [datetime(2026, 12, 10)]
    assert res["CAP"]["status"] == "unchanged"
    loaded = load_full_market(date(2026, 10, 1), date(2026, 12, 31), data_dir=data_dir)
    assert loaded["date"].max() == pd.Timestamp("2026-12-10")


# ---------------------------------------------------------------------------
# 5. Schema parity with vn_market_ohlcv.csv.gz + provenance + shard merge + resume
# ---------------------------------------------------------------------------
def test_load_full_market_schema_and_provenance(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": "CAP",
                    "exchange": "HNX",
                    "valid_from": "2008-01-09",
                    "valid_to": "",
                    "source": "https://hnx.vn/ModuleIssuer/List/ListSearch_Datas",
                }
            ]
        ),
        uni_path,
    )
    cap_c, cap_v = _load_cap_fixtures()
    run_backfill(
        start=date(2026, 10, 1),
        end=date(2026, 12, 11),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=tmp_path / "audit.json",
        quarantine_path=tmp_path / "quar.csv",
        bronze_dir=tmp_path / "bronze",
        clock=lambda: datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        fetch_fn=lambda sym, s, e: (cap_c.copy(), cap_v.copy()),
    )

    df = load_full_market(date(2026, 11, 1), date(2026, 11, 30), data_dir=data_dir)
    assert list(df.columns) == OUTPUT_COLUMNS
    assert not df.empty
    assert df["date"].min() >= pd.Timestamp("2026-11-01")
    assert df["date"].max() <= pd.Timestamp("2026-11-30")
    assert df["volume"].dtype == np.int64
    assert df["value_vnd"].dtype == np.int64

    # Underlying parquet keeps non-null source_url and fetched_at
    tbl = pq.read_table(data_dir / "year=2026" / "month=11.parquet")
    assert tbl.column_names == PARQUET_COLUMNS
    pdf = tbl.to_pandas()
    assert pdf["source_url"].notna().all() and (pdf["source_url"].str.startswith("https://")).all()
    assert pdf["fetched_at"].notna().all() and (pdf["fetched_at"].str.len() >= 19).all()


def test_sharded_backfill_resume_and_merge_outputs(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    audit_path = tmp_path / "full_market_audit.json"
    quar_path = tmp_path / "full_market_quarantine.csv"

    tickers = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": tk,
                    "exchange": "HOSE" if i % 2 == 0 else "HNX",
                    "valid_from": "2020-01-01",
                    "valid_to": "",
                    "source": "https://api.hsx.vn/l/api/v1/1/securities/stock",
                }
                for i, tk in enumerate(tickers)
            ]
        ),
        uni_path,
    )

    dates = pd.bdate_range("2026-11-02", "2026-12-11")
    fetched_calls: list[str] = []

    def fake_fetch(sym: Symbol, s: datetime, e: datetime) -> tuple[pd.DataFrame, pd.DataFrame]:
        fetched_calls.append(sym.ticker)
        base = 10.0 + (ord(sym.ticker[0]) - ord("A"))
        return _synthetic_cafef_vnd(sym.ticker, dates, np.linspace(base, base + 2.0, len(dates)).round(2))

    # Pre-commit 2 tickers (AAA, BBB) into data_dir locally (simulating local backfill before workflow)
    run_backfill(
        start=date(2026, 11, 1),
        end=date(2026, 12, 11),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        bronze_dir=tmp_path / "bronze",
        only=["AAA", "BBB"],
        clock=lambda: datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        fetch_fn=fake_fetch,
    )
    assert set(fetched_calls) == {"AAA", "BBB"}
    fetched_calls.clear()

    # Now run 3 shards with resume=True writing to separate shard dirs: AAA & BBB MUST be skipped!
    shard_dirs: list[Path] = []
    for idx in range(3):
        sdir = tmp_path / f"shard_{idx}"
        shard_dirs.append(sdir)
        run_backfill(
            start=date(2026, 11, 1),
            end=date(2026, 12, 11),
            data_dir=data_dir,
            universe_path=uni_path,
            audit_path=audit_path,
            quarantine_path=quar_path,
            bronze_dir=tmp_path / f"bronze_s{idx}",
            shard_index=idx,
            shard_count=3,
            shard_out=sdir,
            resume=True,
            clock=lambda: datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
            fetch_fn=fake_fetch,
        )

    assert set(fetched_calls) == {"CCC", "DDD", "EEE", "FFF"}
    assert "AAA" not in fetched_calls and "BBB" not in fetched_calls

    summary = merge_shard_outputs(
        shard_dirs=shard_dirs,
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
    )
    assert summary["tickers_with_history"] == 6
    assert summary["rows"] == 6 * len(dates)
    assert len(summary["per_ticker"]) == 6
    assert summary["total_parquet_mb"] > 0

    merged_df = load_full_market(date(2026, 11, 1), date(2026, 12, 11), data_dir=data_dir)
    assert set(merged_df["ticker"].unique()) == set(tickers)
    assert len(merged_df) == 6 * len(dates)


def test_parse_real_hsx_and_hnx_universe_fixtures() -> None:
    hsx_payload = json.loads((FIXTURES_DIR / "full_market_hsx_sample.json").read_text(encoding="utf-8"))
    hnx_payload = json.loads((FIXTURES_DIR / "full_market_hnx_sample.json").read_text(encoding="utf-8"))

    hsx_df = parse_hsx_listed_payload(hsx_payload)
    hnx_df = parse_hnx_listed_payload(hnx_payload)

    assert len(hsx_df) == 5 and (hsx_df["exchange"] == "HOSE").all()
    assert "AAA" in set(hsx_df["ticker"])
    assert (hsx_df["first_trade_date"].str.match(r"^\d{4}-\d{2}-\d{2}$")).all()

    assert len(hnx_df) == 5 and (hnx_df["exchange"] == "HNX").all()
    assert "ADC" in set(hnx_df["ticker"])
    assert (hnx_df["first_trade_date"].str.match(r"^\d{4}-\d{2}-\d{2}$")).all()


def test_per_host_rate_limiter_clamps_to_one_rps_per_host() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def fake_mono() -> float:
        return now[0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    limiter = PerHostRateLimiter(max_rps=5.0, monotonic=fake_mono, sleep=fake_sleep)
    assert limiter.min_interval == pytest.approx(1.0)

    def dummy_get(url: str, **kwargs):
        return url

    wrapped = limiter.wrap(dummy_get)
    wrapped("https://cafef.vn/api?p=1")
    wrapped("https://dchart-api.vndirect.com.vn/dchart/history")  # different host -> no wait
    assert sleeps == []
    wrapped("https://cafef.vn/api?p=2")  # same host immediately -> waits ~1.0s
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(1.0)


def test_backfill_workflow_yaml_structure() -> None:
    assert WORKFLOW_PATH.exists(), f"Missing {WORKFLOW_PATH}"
    wf = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    on_block = wf.get("on") or wf.get(True)
    assert "workflow_dispatch" in on_block

    jobs = wf["jobs"]
    shard_jobs = [j for j in jobs.values() if "strategy" in j and "matrix" in j["strategy"]]
    assert len(shard_jobs) == 1
    shard_job = shard_jobs[0]
    assert shard_job["timeout-minutes"] <= 300
    matrix = shard_job["strategy"]["matrix"]
    assert matrix["shard_index"] == [0, 1, 2]

    merge_jobs = [j for j in jobs.values() if "needs" in j]
    assert len(merge_jobs) == 1


def test_daily_update_rescales_historical_months_on_corporate_action(tmp_path: Path) -> None:
    data_dir = tmp_path / "full_market"
    uni_path = data_dir / "universe_history.csv"
    audit_path = tmp_path / "audit.json"
    quar_path = tmp_path / "quar.csv"
    save_universe_history(
        pd.DataFrame(
            [
                {
                    "ticker": "HPG",
                    "exchange": "HOSE",
                    "valid_from": "2010-01-01",
                    "valid_to": "",
                    "source": "https://api.hsx.vn/l/api/v1/1/securities/stock",
                }
            ]
        ),
        uni_path,
    )

    dates_init = pd.bdate_range("2026-08-03", "2026-12-10")
    closes_init = np.linspace(25.0, 28.0, len(dates_init)).round(2)
    c_init, v_init = _synthetic_cafef_vnd("HPG", dates_init, closes_init, factor=1.0)
    run_backfill(
        start=date(2026, 8, 1),
        end=date(2026, 12, 10),
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        bronze_dir=tmp_path / "bronze",
        clock=lambda: datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        fetch_fn=lambda sym, s, e: (c_init.copy(), v_init.copy()),
    )

    # Next day 2026-12-11: source re-adjusted history by 0.9 (10% stock dividend)
    dates_new = pd.bdate_range("2026-10-20", "2026-12-11")
    closes_new = np.append(closes_init[-len(dates_new) + 1 :], 28.2)
    c_new, v_new = _synthetic_cafef_vnd("HPG", dates_new, closes_new, factor=0.9)
    res = update_full_market_daily(
        data_dir=data_dir,
        universe_path=uni_path,
        audit_path=audit_path,
        quarantine_path=quar_path,
        lookback_days=45,
        clock=lambda: datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        fetch_fn=lambda sym, s, e: (c_new.copy(), v_new.copy()),
    )
    assert res["HPG"]["status"] == "rescaled_and_appended"
    full = load_full_market(date(2026, 8, 1), date(2026, 12, 11), data_dir=data_dir)
    assert len(full) == len(dates_init) + 1
    # Even August rows (before lookback window) are rescaled onto the 0.9 basis
    assert np.allclose(full["adj_close"] / full["close"], 0.9, atol=1e-3)

