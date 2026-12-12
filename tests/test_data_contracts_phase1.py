"""Phase 1 data contracts, artifact change-detection, workflow wiring, and incremental CLI tests.

All tests run offline without network access.
"""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import re
import sys
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ingestion.corporate_actions import (  # noqa: E402
    CORPORATE_ACTION_COLUMNS,
    VALID_ACTION_TYPES,
)
from ingestion.disclosures import (  # noqa: E402
    DISCLOSURE_EVENT_COLUMNS,
    FINANCIALS_PIT_COLUMNS,
    VALID_EVENT_TYPES,
)
from ingestion.full_market import (  # noqa: E402
    PARQUET_COLUMNS,
    PARQUET_SCHEMA,
    UNIVERSE_HISTORY_COLUMNS,
)
from ingestion.margin_lists.store import (  # noqa: E402
    MARGIN_LIST_COLUMNS,
    VALID_LIST_TYPES,
    VALID_PARSE_METHODS,
)
from scripts import detect_artifact_changes  # noqa: E402

DATA_DIR = REPO_ROOT / "data"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "phase1"

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_HTTP_URL_RE = re.compile(r"^https?://\S+$")
_PERIOD_RE = re.compile(r"^\d{4}(?:Q[1-4])?$")


# ---------------------------------------------------------------------------
# 1. Phase 1 committed dataset schema, provenance, and primary-key contracts
# ---------------------------------------------------------------------------
def test_contract_margin_ineligible_lists() -> None:
    path = DATA_DIR / "margin_ineligible_lists.csv"
    assert path.exists(), f"Missing dataset: {path}"
    df = pd.read_csv(path, dtype=str)
    assert list(df.columns) == MARGIN_LIST_COLUMNS
    assert len(df) > 0

    for col in ("announce_date", "effective_date", "exchange", "ticker", "list_type", "reason_code", "source_url", "fetched_at", "parse_method"):
        assert df[col].notna().all() and (df[col].str.strip() != "").all(), f"Null/empty values in {col}"

    assert df["announce_date"].str.match(_ISO_DATE_RE).all()
    assert df["effective_date"].str.match(_ISO_DATE_RE).all()
    assert set(df["exchange"].unique()).issubset({"HNX", "HOSE"})
    assert set(df["list_type"].unique()).issubset(set(VALID_LIST_TYPES))
    assert set(df["parse_method"].unique()).issubset(set(VALID_PARSE_METHODS))
    assert df["source_url"].str.match(_HTTP_URL_RE).all()
    assert df["fetched_at"].str.match(_ISO_UTC_RE).all()

    pk = ["announce_date", "exchange", "ticker", "list_type"]
    assert int(df.duplicated(subset=pk).sum()) == 0, f"Duplicate primary keys on {pk}"


def test_contract_full_market_universe_history() -> None:
    path = DATA_DIR / "full_market" / "universe_history.csv"
    assert path.exists(), f"Missing dataset: {path}"
    df = pd.read_csv(path, dtype=str)
    assert list(df.columns) == UNIVERSE_HISTORY_COLUMNS
    assert len(df) >= 700

    for col in ("ticker", "exchange", "source"):
        assert df[col].notna().all() and (df[col].str.strip() != "").all(), f"Null/empty values in {col}"

    assert set(df["exchange"].unique()).issubset({"HOSE", "HNX", "UPCOM"})
    assert df["source"].str.match(_HTTP_URL_RE).all()

    vf_non_empty = df["valid_from"].dropna()
    vf_non_empty = vf_non_empty[vf_non_empty.str.strip() != ""]
    assert vf_non_empty.str.match(_ISO_DATE_RE).all()

    vt_non_empty = df["valid_to"].dropna()
    vt_non_empty = vt_non_empty[vt_non_empty.str.strip() != ""]
    assert vt_non_empty.str.match(_ISO_DATE_RE).all()

    pk = ["ticker", "exchange", "valid_from"]
    assert int(df.fillna("").duplicated(subset=pk).sum()) == 0, f"Duplicate primary keys on {pk}"


def test_contract_full_market_monthly_parquets() -> None:
    root = DATA_DIR / "full_market"
    partitions = sorted(root.glob("year=*/month=*.parquet"))
    assert len(partitions) > 0, "Expected at least one monthly parquet partition under data/full_market/"

    expected_types = {f.name: f.type for f in PARQUET_SCHEMA}
    frames: list[pd.DataFrame] = []

    for part in partitions:
        m_yr = re.fullmatch(r"year=(\d{4})", part.parent.name)
        m_mo = re.fullmatch(r"month=(\d{2})\.parquet", part.name)
        assert m_yr and m_mo, f"Unexpected partition layout: {part}"
        expected_ym = f"{m_yr.group(1)}-{m_mo.group(1)}"

        table = pq.read_table(part)
        assert table.column_names == PARQUET_COLUMNS, f"Columns mismatch in {part}"
        for field in table.schema:
            assert field.type == expected_types[field.name], (
                f"Type mismatch in {part} col {field.name}: {field.type} != {expected_types[field.name]}"
            )

        pdf = table.to_pandas()
        assert len(pdf) > 0, f"Empty partition: {part}"
        assert pdf["date"].str.startswith(expected_ym).all(), f"Dates outside {expected_ym} in {part}"
        frames.append(pdf)

    full = pd.concat(frames, ignore_index=True)
    assert full["source_url"].notna().all() and full["source_url"].str.match(_HTTP_URL_RE).all()
    assert full["fetched_at"].notna().all() and full["fetched_at"].str.match(_ISO_UTC_RE).all()
    assert set(full["exchange"].unique()).issubset({"HOSE", "HNX", "UPCOM"})

    for price_col in ("open", "high", "low", "close", "adj_close"):
        assert full[price_col].notna().all() and (full[price_col] > 0).all(), f"Non-positive {price_col}"
    assert (full["volume"] >= 0).all()
    assert (full["value_vnd"] >= 0).all()
    assert (full["low"] <= full[["open", "close"]].min(axis=1) + 1e-6).all()
    assert (full[["open", "close"]].max(axis=1) <= full["high"] + 1e-6).all()

    pk = ["ticker", "date"]
    assert int(full.duplicated(subset=pk).sum()) == 0, f"Duplicate primary keys on {pk}"


def test_contract_disclosure_events() -> None:
    path = DATA_DIR / "disclosure_events.csv"
    assert path.exists(), f"Missing dataset: {path}"
    df = pd.read_csv(path, dtype=str)
    assert list(df.columns) == DISCLOSURE_EVENT_COLUMNS
    assert len(df) > 0

    for col in DISCLOSURE_EVENT_COLUMNS:
        assert df[col].notna().all() and (df[col].str.strip() != "").all(), f"Null/empty values in {col}"

    assert df["event_date"].str.match(_ISO_DATE_RE).all()
    assert set(df["exchange"].unique()).issubset({"HOSE", "HNX", "UPCOM"})
    assert set(df["event_type"].unique()).issubset(set(VALID_EVENT_TYPES))
    assert df["source_url"].str.match(_HTTP_URL_RE).all()
    assert df["fetched_at"].str.match(_ISO_UTC_RE).all()

    pk = ["event_date", "ticker", "exchange", "event_type", "source_url", "detail"]
    assert int(df.duplicated(subset=pk).sum()) == 0, f"Duplicate primary keys on {pk}"


def test_contract_financials_pit() -> None:
    path = DATA_DIR / "financials_pit.csv"
    assert path.exists(), f"Missing dataset: {path}"
    df = pd.read_csv(
        path,
        dtype={"ticker": str, "period": str, "public_date": str, "source_url": str, "fetched_at": str},
    )
    assert list(df.columns) == FINANCIALS_PIT_COLUMNS
    assert len(df) > 0

    for col in ("ticker", "period", "public_date", "source_url", "fetched_at"):
        assert df[col].notna().all() and (df[col].str.strip() != "").all(), f"Null/empty values in {col}"

    assert df["period"].str.match(_PERIOD_RE).all()
    assert df["public_date"].str.match(_ISO_DATE_RE).all()
    assert df["source_url"].str.match(_HTTP_URL_RE).all()
    assert df["fetched_at"].str.match(_ISO_UTC_RE).all()

    for num_col in ("revenue", "net_income", "net_income_parent"):
        assert pd.api.types.is_numeric_dtype(df[num_col]), f"{num_col} must be numeric"

    pk = ["ticker", "period"]
    assert int(df.duplicated(subset=pk).sum()) == 0, f"Duplicate primary keys on {pk}"


def test_contract_status_snapshots() -> None:
    snap_dir = DATA_DIR / "status_snapshots"
    assert snap_dir.is_dir(), f"Missing directory: {snap_dir}"
    snaps = sorted(snap_dir.glob("*.json"))
    assert len(snaps) > 0, "Expected at least one SSI status snapshot JSON"

    for snap_path in snaps:
        assert _ISO_DATE_RE.match(snap_path.stem), f"Snapshot filename must be YYYY-MM-DD.json: {snap_path.name}"
        payload = json.loads(snap_path.read_text(encoding="utf-8"))
        assert payload["snapshot_date"] == snap_path.stem
        assert _ISO_UTC_RE.match(str(payload["fetched_at"]))
        statuses = payload["statuses"]
        assert isinstance(statuses, dict) and len(statuses) > 0
        assert payload["ticker_count"] == len(statuses)
        sample = next(iter(statuses.values()))
        assert {"exchange", "adminStatus", "tradingStatus", "stockType"}.issubset(set(sample.keys()))


def test_contract_corporate_actions() -> None:
    path = DATA_DIR / "corporate_actions.csv"
    assert path.exists(), f"Missing dataset: {path}"
    df = pd.read_csv(path, dtype=str)
    assert list(df.columns) == CORPORATE_ACTION_COLUMNS
    assert len(df) > 0

    for col in CORPORATE_ACTION_COLUMNS:
        assert df[col].notna().all() and (df[col].str.strip() != "").all(), f"Null/empty values in {col}"

    assert df["ex_date"].str.match(_ISO_DATE_RE).all()
    assert set(df["action_type"].unique()).issubset(set(VALID_ACTION_TYPES))
    assert df["source_url"].str.match(_HTTP_URL_RE).all()
    assert df["fetched_at"].str.match(_ISO_UTC_RE).all()

    pk = ["ex_date", "ticker", "action_type", "ratio_or_amount"]
    assert int(df.duplicated(subset=pk).sum()) == 0, f"Duplicate primary keys on {pk}"


# ---------------------------------------------------------------------------
# 2. Artifact change detection, requirements.txt, and workflow wiring
# ---------------------------------------------------------------------------
def test_detect_artifact_changes_tracks_phase1_datasets_and_parquet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected_phase1 = {
        "data/margin_ineligible_lists.csv",
        "data/margin_lists_audit.json",
        "data/full_market",
        "data/full_market_audit.json",
        "data/full_market_quarantine.csv",
        "data/disclosure_events.csv",
        "data/financials_pit.csv",
        "data/disclosures_audit.json",
        "data/status_snapshots",
        "data/corporate_actions.csv",
        "data/corporate_actions_audit.json",
    }
    assert expected_phase1.issubset(set(detect_artifact_changes.DEFAULT_ARTIFACTS))

    # Nested audit timestamps in hose / last_daily_update must not trigger false diffs
    audit_a = {
        "generated_at_utc": "2026-12-12T00:00:00Z",
        "total_rows": 100,
        "hose": {"generated_at_utc": "2026-12-12T00:00:00Z", "as_of": "2026-12-12", "total_hose_rows": 50},
        "last_daily_update": {"ran_at_utc": "2026-12-12T00:00:00Z", "seconds": 12.3, "status_counts": {"ok": 1}},
    }
    audit_b = {
        "generated_at_utc": "2026-12-13T00:00:00Z",
        "total_rows": 100,
        "hose": {"generated_at_utc": "2026-12-13T00:00:00Z", "as_of": "2026-12-13", "total_hose_rows": 50},
        "last_daily_update": {"ran_at_utc": "2026-12-13T00:00:00Z", "seconds": 19.7, "status_counts": {"ok": 1}},
    }
    assert not detect_artifact_changes.is_meaningful_change(
        "data/margin_lists_audit.json", json.dumps(audit_a), json.dumps(audit_b)
    )
    audit_real = json.loads(json.dumps(audit_a))
    audit_real["hose"]["total_hose_rows"] = 51
    assert detect_artifact_changes.is_meaningful_change(
        "data/margin_lists_audit.json", json.dumps(audit_a), json.dumps(audit_real)
    )

    # Binary .parquet comparison must compare bytes, never decode as UTF-8
    pq_rel = "data/full_market/year=2026/month=12.parquet"
    pq_file = tmp_path / pq_rel
    pq_file.parent.mkdir(parents=True, exist_ok=True)
    tbl = pa.Table.from_pydict({"a": [1, 2, 3]})
    pq.write_table(tbl, pq_file)
    raw_bytes = pq_file.read_bytes()

    monkeypatch.setattr(detect_artifact_changes, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(detect_artifact_changes, "_committed_bytes", lambda rel, ref="HEAD": raw_bytes)
    assert detect_artifact_changes._file_changed(pq_rel, "HEAD") is False

    monkeypatch.setattr(detect_artifact_changes, "_committed_bytes", lambda rel, ref="HEAD": b"different")
    assert detect_artifact_changes._file_changed(pq_rel, "HEAD") is True


def test_requirements_include_phase1_deps_and_exclude_ocr() -> None:
    reqs = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for pkg in ("openpyxl", "xlrd", "pyarrow", "beautifulsoup4"):
        assert pkg in reqs, f"Missing Phase 1 dependency in requirements.txt: {pkg}"
    for ocr_pkg in ("pytesseract", "pdf2image"):
        assert ocr_pkg not in reqs, f"OCR-only dep {ocr_pkg} must stay in seed workflow only"


def test_daily_ingest_and_heavy_workflow_wiring() -> None:
    daily_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "daily_ingest.yml").read_text(encoding="utf-8"))
    steps = daily_wf["jobs"]["eod-ingest"]["steps"]

    def _find_idx(needle: str) -> int:
        for i, s in enumerate(steps):
            if needle in (s.get("run") or "") or s.get("id") == needle:
                return i
        raise AssertionError(f"Step containing {needle!r} not found in daily_ingest.yml")

    # Existing steps preserved in exact original order
    idx_inc = _find_idx("ingestion/update_ohlcv_incremental.py")
    idx_con = _find_idx("ingestion/archive_constituents.py")
    idx_bld = _find_idx("scripts/build_dashboard_data.py")
    idx_pub = _find_idx("publish")
    idx_dbx = _find_idx("ingestion/trigger_databricks_job.py")
    assert idx_inc < idx_con < idx_bld < idx_pub < idx_dbx

    # New Phase 1 daily steps must be non-fatal, warn on failure, and run before publish
    for needle in (
        "ingestion.margin_lists.hnx",
        "ingestion.margin_lists.hose --daily",
        "ingestion.disclosures --daily",
        "ingestion.corporate_actions --incremental",
    ):
        idx = _find_idx(needle)
        step = steps[idx]
        assert idx_bld < idx < idx_pub, f"{needle} must run after build and before publish"
        assert step.get("continue-on-error") is True, f"{needle} must be non-fatal"
        assert "::warning::" in (step.get("run") or ""), f"{needle} must emit ::warning:: on failure"

    # Heavy scheduled workflow exists at off-peak weekday schedule (20:17 ICT = 13:17 UTC)
    heavy_path = REPO_ROOT / ".github" / "workflows" / "daily_phase1_heavy.yml"
    assert heavy_path.exists(), "Expected heavy Phase 1 scheduled workflow at .github/workflows/daily_phase1_heavy.yml"
    heavy_wf = yaml.safe_load(heavy_path.read_text(encoding="utf-8"))
    triggers = heavy_wf.get("on") or heavy_wf.get(True)
    crons = [c["cron"] for c in triggers["schedule"]]
    assert "17 13 * * 1-5" in crons
    assert "workflow_dispatch" in triggers
    assert heavy_wf["permissions"]["contents"] == "write"

    heavy_steps = next(iter(heavy_wf["jobs"].values()))["steps"]
    heavy_runs = "\n".join(s.get("run", "") for s in heavy_steps)
    assert "ingestion.full_market --daily" in heavy_runs
    assert "scripts/detect_artifact_changes.py" in heavy_runs
    for step in heavy_steps:
        run_txt = step.get("run") or ""
        if "python -m ingestion." in run_txt:
            assert step.get("continue-on-error") is True
            assert "::warning::" in run_txt


# ---------------------------------------------------------------------------
# 3. Incremental CLI safety tests (hnx, disclosures, corporate_actions)
# ---------------------------------------------------------------------------
def test_hnx_incremental_preserves_history_and_hose_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ingestion.margin_lists import hnx as hnx_mod

    lists_csv = tmp_path / "margin_ineligible_lists.csv"
    audit_json = tmp_path / "margin_lists_audit.json"

    existing = pd.DataFrame(
        [
            {
                "announce_date": "2018-01-05",
                "effective_date": "2018-01-05",
                "exchange": "HNX",
                "ticker": "ACM",
                "list_type": "full_list",
                "reason_code": "loss_after_tax",
                "reason_text": "Old HNX row",
                "source_url": "https://owa.hnx.vn/old.xlsx",
                "fetched_at": "2026-12-12T04:26:30Z",
                "parse_method": "xlsx",
            },
            {
                "announce_date": "2026-10-02",
                "effective_date": "2026-10-02",
                "exchange": "HOSE",
                "ticker": "HVN",
                "list_type": "full_list",
                "reason_code": "warning",
                "reason_text": "HOSE row",
                "source_url": "https://api.hsx.vn/l/api/v1/1/securities/margin-trade",
                "fetched_at": "2026-12-12T04:46:55Z",
                "parse_method": "json",
            },
        ]
    )
    existing.to_csv(lists_csv, index=False)
    audit_json.write_text(
        json.dumps({"total_rows": 1, "full_list_quarters_count": 34, "hose": {"total_rows": 1, "exchange": "HOSE"}}),
        encoding="utf-8",
    )

    # Mock fetch_hnx_lists returning empty (e.g. no new notices or HNX unreachable)
    monkeypatch.setattr(hnx_mod, "fetch_hnx_lists", lambda **kw: pd.DataFrame(columns=MARGIN_LIST_COLUMNS))
    rc = hnx_mod.main(
        [
            "--incremental",
            "--output",
            str(lists_csv),
            "--audit",
            str(audit_json),
            "--bronze-dir",
            str(tmp_path / "bronze"),
        ]
    )
    assert rc == 0

    after = pd.read_csv(lists_csv, dtype=str)
    assert len(after) == 2
    assert set(after["ticker"]) == {"ACM", "HVN"}

    after_audit = json.loads(audit_json.read_text(encoding="utf-8"))
    assert after_audit["hose"]["exchange"] == "HOSE"
    assert after_audit["full_list_quarters_count"] == 34


def test_disclosures_daily_merges_events_and_skips_vietcap_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ingestion import disclosures as disc_mod

    events_csv = tmp_path / "disclosure_events.csv"
    fin_csv = tmp_path / "financials_pit.csv"
    audit_json = tmp_path / "disclosures_audit.json"
    snaps_dir = tmp_path / "status_snapshots"

    old_ev = pd.DataFrame(
        [
            {
                "event_date": "2022-05-01",
                "ticker": "OLD",
                "exchange": "HOSE",
                "event_type": "late_filing",
                "detail": "Historical violation",
                "source_url": "https://api.hsx.vn/n/api/v1/1/news/100",
                "fetched_at": "2026-12-12T04:51:40Z",
            }
        ]
    )
    old_ev.to_csv(events_csv, index=False)

    old_fin = pd.DataFrame(
        [
            {
                "ticker": "AAA",
                "period": "2026Q3",
                "public_date": "2026-10-30",
                "revenue": 100.0,
                "net_income": 10.0,
                "net_income_parent": 10.0,
                "source_url": "https://iq.vietcap.com.vn/api/iq-insight-service/v1/company/AAA/financial-statement?section=INCOME_STATEMENT",
                "fetched_at": "2026-12-12T04:51:40Z",
            }
        ]
    )
    old_fin.to_csv(fin_csv, index=False)
    audit_json.write_text(
        json.dumps({"financials_coverage": {"tickers_with_statements": 711, "total_statement_rows": 29463}}),
        encoding="utf-8",
    )

    new_ev = pd.DataFrame(
        [
            {
                "event_date": "2026-12-13",
                "ticker": "NEW",
                "exchange": "HOSE",
                "event_type": "warning",
                "detail": "NEW: Dua vao dien canh bao",
                "source_url": "https://api.hsx.vn/n/api/v1/1/news/999",
                "fetched_at": "2026-12-13T09:00:00Z",
            }
        ]
    )

    vietcap_called = False

    def _fail_if_vietcap(*args: Any, **kwargs: Any) -> Any:
        nonlocal vietcap_called
        vietcap_called = True
        raise AssertionError("Vietcap IQ should not run in --daily without --include-financials")

    monkeypatch.setattr(
        disc_mod,
        "fetch_hsx_news",
        lambda *a, **kw: (new_ev, pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS), {}, []),
    )
    monkeypatch.setattr(
        disc_mod,
        "fetch_hsx_stock_status",
        lambda *a, **kw: (pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS), []),
    )
    monkeypatch.setattr(
        disc_mod,
        "fetch_ssi_status",
        lambda *a, **kw: (
            pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS),
            {"AAA": {"exchange": "HOSE", "adminStatus": "N", "tradingStatus": "N", "stockType": "s"}},
            [],
        ),
    )
    monkeypatch.setattr(disc_mod, "fetch_vietcap_financials", _fail_if_vietcap)

    rc = disc_mod.main(
        [
            "--daily",
            "--until",
            "2026-12-13",
            "--events-out",
            str(events_csv),
            "--financials-out",
            str(fin_csv),
            "--snapshots-dir",
            str(snaps_dir),
            "--audit-out",
            str(audit_json),
            "--bronze-dir",
            str(tmp_path / "bronze"),
        ]
    )
    assert rc == 0
    assert vietcap_called is False

    merged_ev = pd.read_csv(events_csv, dtype=str)
    assert set(merged_ev["ticker"]) == {"OLD", "NEW"}
    # Original fetched_at preserved on existing row
    assert merged_ev.loc[merged_ev["ticker"] == "OLD", "fetched_at"].iloc[0] == "2026-12-12T04:51:40Z"

    # Existing financials_pit.csv untouched
    fin_after = pd.read_csv(fin_csv, dtype=str)
    assert len(fin_after) == 1 and fin_after["ticker"].iloc[0] == "AAA"

    # Prior financials_coverage preserved in audit JSON
    audit_after = json.loads(audit_json.read_text(encoding="utf-8"))
    assert audit_after["financials_coverage"]["tickers_with_statements"] == 711


def test_corporate_actions_incremental_only_recent_tickers_and_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ingestion import corporate_actions as ca_mod

    ca_csv = tmp_path / "corporate_actions.csv"
    audit_json = tmp_path / "corporate_actions_audit.json"
    uni_csv = tmp_path / "universe.csv"
    pd.DataFrame({"ticker": ["FPT", "HPG", "OLD"]}).to_csv(uni_csv, index=False)

    existing = pd.DataFrame(
        [
            {
                "ex_date": "2026-11-27",
                "ticker": "FPT",
                "action_type": "cash_dividend",
                "ratio_or_amount": "1000 VND/share",
                "source_url": "https://cafef.vn/du-lieu/FPT-1/fpt.chn",
                "fetched_at": "2026-12-12T05:00:00Z",
            },
            {
                "ex_date": "2023-05-10",
                "ticker": "OLD",
                "action_type": "cash_dividend",
                "ratio_or_amount": "500 VND/share",
                "source_url": "https://cafef.vn/du-lieu/OLD-1/old.chn",
                "fetched_at": "2026-12-12T05:00:00Z",
            },
        ]
    )
    existing.to_csv(ca_csv, index=False)

    fpt_html = (FIXTURES_DIR / "corporate_actions_cafef_FPT_p1.html").read_text(encoding="utf-8")
    requested_calls: list[tuple[str, int]] = []

    class FakeSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            tk = str((params or {}).get("symbol", "")).upper()
            pg = int((params or {}).get("PageIndex", 1))
            requested_calls.append((tk, pg))
            resp = MagicMock()
            resp.status_code = 200
            resp.text = fpt_html if tk == "FPT" and pg == 1 else "<ul></ul>"
            resp.raise_for_status = lambda: None
            return resp

    summary = ca_mod.crawl_corporate_actions_incremental(
        as_of=date(2026, 12, 13),
        lookback_days=30,
        universe_path=uni_csv,
        output_path=ca_csv,
        bronze_dir=tmp_path / "bronze",
        audit_path=audit_json,
        ohlcv_path=None,
        disclosure_events_path=None,
        ohlcv_audit_path=None,
        session=FakeSession(),
        sleep=lambda _: None,
    )

    # Only FPT had an event in the last 30 days (OLD's last event was 2023; HPG had none)
    assert [tk for tk, _ in requested_calls] == ["FPT"]
    assert requested_calls == [("FPT", 1)]  # Stopped after page 1 since older items exist on page 1
    assert summary["mode"] == "incremental"
    assert summary["tickers_requested"] == 1

    merged = pd.read_csv(ca_csv, dtype=str)
    # Historical OLD row is preserved intact
    assert "OLD" in set(merged["ticker"])
    assert merged.loc[merged["ticker"] == "OLD", "fetched_at"].iloc[0] == "2026-12-12T05:00:00Z"
    # Existing FPT row keeps its original fetched_at (idempotent)
    fpt_nov = merged.loc[(merged["ticker"] == "FPT") & (merged["ex_date"] == "2026-11-27")]
    assert len(fpt_nov) == 1
    assert fpt_nov["fetched_at"].iloc[0] == "2026-12-12T05:00:00Z"
    # No duplicate primary keys
    assert int(merged.duplicated(subset=["ex_date", "ticker", "action_type", "ratio_or_amount"]).sum()) == 0


# ---------------------------------------------------------------------------
# 4. Documentation coverage contracts
# ---------------------------------------------------------------------------
def test_docs_cover_phase1_contracts_sources_and_architecture() -> None:
    contract_md = (REPO_ROOT / "docs" / "data_contract.md").read_text(encoding="utf-8")
    for token in (
        "data/margin_ineligible_lists.csv",
        "data/full_market/universe_history.csv",
        "data/full_market/year=YYYY/month=MM.parquet",
        "data/disclosure_events.csv",
        "data/financials_pit.csv",
        "data/status_snapshots/YYYY-MM-DD.json",
        "data/corporate_actions.csv",
    ):
        assert token in contract_md, f"docs/data_contract.md missing contract section for {token}"

    sources_md = (REPO_ROOT / "docs" / "data_sources.md").read_text(encoding="utf-8")
    for token in (
        "margin_ineligible_lists.csv",
        "full_market",
        "disclosure_events.csv",
        "financials_pit.csv",
        "corporate_actions.csv",
        "Cadence",
        "Licence",
    ):
        assert token.lower() in sources_md.lower(), f"docs/data_sources.md missing {token}"

    arch_md = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    for token in (
        "margin_ineligible_lists",
        "full_market",
        "disclosure_events",
        "financials_pit",
        "corporate_actions",
        "daily_phase1_heavy",
    ):
        assert token in arch_md, f"docs/architecture.md missing {token}"
