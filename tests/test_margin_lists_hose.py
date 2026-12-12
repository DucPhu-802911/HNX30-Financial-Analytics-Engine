"""Offline tests for Task 3: HOSE non-marginable lists OCR seed + daily JSON (no network)."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ingestion.margin_lists.hose import (
    HSX_MARGIN_TRADE_URL,
    HSX_MEDIA_URL_TEMPLATE,
    HSX_NEWS_CATE_URL,
    fetch_hose_notices,
    parse_adhoc_notice_title,
    parse_ocr_text,
    run_daily,
    run_seed_ocr,
    snapshot_margin_trade,
    verify_quarter_counts,
)
from ingestion.margin_lists.store import MARGIN_LIST_COLUMNS, load_lists, save_lists

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "phase1"
MARGIN_TRADE_JSON = FIXTURES_DIR / "hose_margin_trade.json"
NOTICE_INDEX_JSON = FIXTURES_DIR / "hose_notice_index.json"
OCR_PAGE_TXT = FIXTURES_DIR / "hose_ocr_page.txt"


def _mock_response(
    status_code: int = 200,
    *,
    json_data: Any = None,
    text: str = "",
    content: bytes = b"",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text if text else (json.dumps(json_data) if json_data is not None else "")
    resp.content = content if content else resp.text.encode("utf-8")
    resp.json.return_value = json_data
    return resp


def test_parse_ocr_text_fixture_accepts_known_and_rejects_unknown() -> None:
    """Real HOSE OCR page fixture yields all known tickers and rejects unknown tokens (Review Focus 1)."""
    assert OCR_PAGE_TXT.exists(), f"Missing fixture: {OCR_PAGE_TXT}"
    text = OCR_PAGE_TXT.read_text(encoding="utf-8")

    # Known tickers on page 1 of official HOSE 2022Q1 PDF, plus real HOSE tickers
    # that appear inside headers/reasons (NAV, HCM, VND) to ensure no false positives.
    expected_page1 = [
        "AAM",
        "AST",
        "BAF",
        "CHP",
        "CIG",
        "DAG",
        "DAH",
        "DHM",
        "DLG",
        "DXS",
        "DXV",
        "FTM",
        "FUCTVGF3",
    ]
    universe = set(expected_page1) | {"NAV", "HCM", "VND", "FPT", "VNM"}

    accepted, rejected = parse_ocr_text(text, universe)

    assert set(accepted) == set(expected_page1)
    assert len(accepted) == len(expected_page1)
    # Decoy tickers in headers/company names must not be falsely accepted
    assert "HCM" not in accepted
    assert "NAV" not in accepted
    assert "VND" not in accepted
    # Non-universe ticker-like tokens in the OCR page (e.g. COMA18) must not be accepted
    assert set(accepted).issubset(universe)
    assert len(rejected) >= 1


def test_parse_ocr_text_rejects_ocr_misreads_zero_vs_o() -> None:
    """OCR misreads such as 0GC (0 vs O) or H0T are rejected and never accepted (Review Focus 1)."""
    ocr_text = "\n".join(
        [
            "STT | Mã chứng khoán | Tên Tổ chức niêm yết | Lý do",
            "1. AAM Công ty Cổ phần Thủy sản Mekong Chứng khoán thuộc diện cảnh báo",
            "2. 0GC Công ty Cổ phần Tập đoàn Đại Dương Chứng khoán thuộc diện kiểm soát",
            "3. H0T Công ty Cổ phần Du lịch Dịch vụ Hội An Chứng khoán thuộc diện cảnh báo",
            "4. FUEKIV30 Quỹ ETF KIM Growth VN30 Giá trị tài sản ròng (NAV) nhỏ hơn mệnh giá",
            "5. CII Công ty Cổ phần Đầu tư Hạ tầng Kỹ thuật TP.HCM Lợi nhuận sau thuế là số âm",
        ]
    )
    universe = {"AAM", "OGC", "HOT", "FUEKIV30", "CII", "NAV", "HCM"}

    accepted, rejected = parse_ocr_text(ocr_text, universe)

    assert accepted == ["AAM", "FUEKIV30", "CII"]
    assert "0GC" in rejected
    assert "H0T" in rejected
    assert "0GC" not in accepted
    assert "H0T" not in accepted
    assert "NAV" not in accepted
    assert "HCM" not in accepted


def test_parse_ocr_text_handles_table_grid_pipes_and_row_anchored_ambiguous_tickers() -> None:
    """Tesseract table border pipes '|' still allow row-anchored NAV/HCM acceptance and ZUC rejection."""
    piped_ocr = "\n".join(
        [
            "| STT | Mã chứng khoán | Tên Tổ chức niêm yết | Lý do |",
            "| 1. | NAV | Công ty Cổ phần Nam Việt | Chứng khoán thuộc diện cảnh báo |",
            "| 2. | ZUC | Công ty Cổ phần Quốc tế Hoàng Gia | Chứng khoán thuộc diện kiểm soát |",
            "| 3. | FUEKIV30 | Quỹ ETF KIM Growth VN30 | Giá trị tài sản ròng (NAV) nhỏ hơn mệnh giá |",
        ]
    )
    universe = {"NAV", "RIC", "FUEKIV30", "HCM"}

    accepted, rejected = parse_ocr_text(piped_ocr, universe)

    assert accepted == ["NAV", "FUEKIV30"]
    assert "ZUC" in rejected
    assert "ZUC" not in accepted


def test_snapshot_margin_trade_fixture_parses_73_tickers() -> None:
    """Real hose_margin_trade.json fixture parses all 73 live HOSE tickers into Task 1 schema."""
    assert MARGIN_TRADE_JSON.exists(), f"Missing fixture: {MARGIN_TRADE_JSON}"
    payload = json.loads(MARGIN_TRADE_JSON.read_text(encoding="utf-8"))

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            assert url == HSX_MARGIN_TRADE_URL
            return _mock_response(200, json_data=payload)

    df = snapshot_margin_trade(
        as_of=date(2026, 12, 12),
        session=MockSession(),
        sleep=lambda _: None,
    )

    assert list(df.columns) == MARGIN_LIST_COLUMNS
    assert len(df) == 73
    assert (df["exchange"] == "HOSE").all()
    assert (df["parse_method"] == "json").all()
    assert (df["list_type"] == "full_list").all()
    assert (df["announce_date"] == "2026-12-12").all()
    assert df["effective_date"].str.match(r"^\d{4}-\d{2}-\d{2}$").all()
    assert (df["source_url"] == HSX_MARGIN_TRADE_URL).all()
    assert (df["fetched_at"] != "").all()
    assert (df["reason_text"] != "").all()
    assert not df["reason_text"].str.contains("<p>", regex=False).any()
    assert (df["reason_code"] != "").all()
    assert {"FUEVCDIV", "TDW", "AMY", "BMJ", "SGN", "FUCTVGF4"}.issubset(set(df["ticker"]))


def test_verify_quarter_counts_against_coverage_fixture(tmp_path: Path) -> None:
    """OCR ticker counts per quarter match Phase 0 n_tickers or are reported as ocr_mismatch."""
    cov_csv = tmp_path / "margin_lists_coverage.csv"
    cov_csv.write_text(
        "\n".join(
            [
                "exchange,quarter,found,list_type,n_tickers,format,source_url,unmatched_tickers",
                "HOSE,2021Q4,True,full_list,63,image,https://vietstock.vn/example,",
                "HOSE,2025Q4,True,full_list,63,pdf_scan,https://staticfile.hsx.vn/q4_2025.pdf,",
                "HOSE,2026Q1,True,full_list,70,pdf_scan,https://staticfile.hsx.vn/q1_2026.pdf,",
                "HOSE,2026Q4,True,full_list,65,pdf_scan,https://staticfile.hsx.vn/q4_2026.pdf,",
                "HNX,2026Q4,True,full_list,67,xlsx,https://owa.hnx.vn/q4_2026.xlsx,",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    ok_result = verify_quarter_counts({"2025Q4": 63, "2026Q1": 70, "2026Q4": 65}, coverage_csv=cov_csv)
    assert ok_result["all_matched"] is True
    assert ok_result["checked_quarters"] == 3
    assert ok_result["matched_quarters"] == ["2025Q4", "2026Q1", "2026Q4"]
    assert ok_result["ocr_mismatch"] == []

    bad_result = verify_quarter_counts({"2025Q4": 63, "2026Q1": 69, "2026Q4": 65}, coverage_csv=cov_csv)
    assert bad_result["all_matched"] is False
    assert bad_result["matched_quarters"] == ["2025Q4", "2026Q4"]
    assert bad_result["ocr_mismatch"] == [
        {"quarter": "2026Q1", "expected_n_tickers": 70, "observed_n_tickers": 69}
    ]


def test_fetch_hose_notices_fixture_parses_adhoc_additions_removals_and_combined(
    tmp_path: Path,
) -> None:
    """Real hose_notice_index.json parses ad-hoc additions, removals, hyphenated and combined notices."""
    assert NOTICE_INDEX_JSON.exists(), f"Missing fixture: {NOTICE_INDEX_JSON}"
    payload = json.loads(NOTICE_INDEX_JSON.read_text(encoding="utf-8"))

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            assert url == HSX_NEWS_CATE_URL
            return _mock_response(200, json_data=payload)

    df = fetch_hose_notices(
        since=date(2026, 8, 1),
        until=date(2026, 12, 31),
        include_full_lists=False,
        bronze_dir=tmp_path / "bronze",
        session=MockSession(),
        sleep=lambda _: None,
    )

    assert list(df.columns) == MARGIN_LIST_COLUMNS
    assert not df.empty
    assert (df["exchange"] == "HOSE").all()
    assert (df["parse_method"] == "json").all()

    by_key = {(r["announce_date"], r["ticker"]): r["list_type"] for _, r in df.iterrows()}
    # Pure removal: AAN, ITD on 2026-12-02
    assert by_key[("2026-12-02", "AAN")] == "removal"
    assert by_key[("2026-12-02", "ITD")] == "removal"
    # Pure addition: FUEVCDIV on 2026-12-01; comma-no-space GDA,SGN on 2026-11-16
    assert by_key[("2026-12-01", "FUEVCDIV")] == "addition"
    assert by_key[("2026-11-16", "GDA")] == "addition"
    assert by_key[("2026-11-16", "SGN")] == "addition"
    # Combined notice 2496267: "FUEPHVNS, ra GDT"
    assert by_key[("2026-09-11", "FUEPHVNS")] == "addition"
    assert by_key[("2026-09-11", "GDT")] == "removal"
    # Combined notice 2487750: "FUCVREIT - FUEABVND - FUETPVND - Ra GEL - TSA"
    assert by_key[("2026-08-11", "FUCVREIT")] == "addition"
    assert by_key[("2026-08-11", "FUEABVND")] == "addition"
    assert by_key[("2026-08-11", "FUETPVND")] == "addition"
    assert by_key[("2026-08-11", "GEL")] == "removal"
    assert by_key[("2026-08-11", "TSA")] == "removal"


def test_mislabelled_bo_sung_quarterly_pdf_classified_as_full_list_and_quarantines_unknown(
    tmp_path: Path,
) -> None:
    """Mislabelled 'bổ sung' quarterly PDF is classified as full_list (RF2) and unknown OCR tokens quarantined (RF1)."""
    # Use 20 synthetic-date/real-format notices: Q1 full list and Q2 mislabelled "bổ sung" full list
    notices_payload = {
        "data": {
            "list": [
                {
                    "id": 2450020,
                    "title": "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ quý 2/2026",
                    "publishFrom": 1775088000,  # 2026-04-02
                    "postedDate": 1775174400,  # 2026-04-03
                },
                {
                    "id": 2429005,
                    "title": "HOSE: Thông báo danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ quý 1/2026",
                    "publishFrom": 1767657600,  # 2026-01-06
                    "postedDate": 1767744000,  # 2026-01-07
                },
            ],
            "paging": {"pageIndex": 1, "pageSize": 50, "totalCount": 2, "totalPages": 1},
        },
        "success": True,
    }
    pdf_url_q1 = "https://staticfile.hsx.vn/Uploads/UploadDocuments/2429005/q1.pdf"
    pdf_url_q2 = "https://staticfile.hsx.vn/Uploads/UploadDocuments/2450020/q2.pdf"

    tickers_22 = [f"TK{i:02d}" for i in range(1, 23)]
    universe = set(tickers_22)
    ocr_lines_q1 = "\n".join(
        f"{i}. {tk} Công ty Cổ phần {tk} Chứng khoán thuộc diện cảnh báo"
        for i, tk in enumerate(tickers_22, 1)
    )
    ocr_lines_q2 = (
        ocr_lines_q1
        + "\n23. 0GC Công ty Cổ phần Đại Dương Chứng khoán thuộc diện kiểm soát"
    )

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            if url == HSX_NEWS_CATE_URL:
                return _mock_response(200, json_data=notices_payload)
            if url == HSX_MEDIA_URL_TEMPLATE.format(news_id=2429005):
                return _mock_response(
                    200,
                    json_data={
                        "data": {
                            "list": [
                                {
                                    "fileName": "q1.pdf",
                                    "fileType": ".pdf",
                                    "filePath": "~/Uploads/UploadDocuments/2429005/q1.pdf",
                                }
                            ]
                        }
                    },
                )
            if url == HSX_MEDIA_URL_TEMPLATE.format(news_id=2450020):
                return _mock_response(
                    200,
                    json_data={
                        "data": {
                            "list": [
                                {
                                    "fileName": "q2.pdf",
                                    "fileType": ".pdf",
                                    "filePath": "~/Uploads/UploadDocuments/2450020/q2.pdf",
                                }
                            ]
                        }
                    },
                )
            if url in (pdf_url_q1, pdf_url_q2):
                return _mock_response(200, content=b"%PDF-1.4 dummy")
            raise AssertionError(f"Unexpected GET URL: {url}")

    def fake_ocr(pdf_path: Path) -> str:
        return ocr_lines_q2 if "2450020" in pdf_path.name else ocr_lines_q1

    quarantine: list[dict[str, Any]] = []
    df = fetch_hose_notices(
        since=date(2026, 1, 1),
        until=date(2026, 6, 30),
        include_full_lists=True,
        universe=universe,
        ocr_fn=fake_ocr,
        bronze_dir=tmp_path / "bronze",
        session=MockSession(),
        quarantine_out=quarantine,
        sleep=lambda _: None,
    )

    q2_rows = df.loc[df["announce_date"] == "2026-04-03"]
    assert len(q2_rows) == 22
    assert (q2_rows["list_type"] == "full_list").all()
    assert "0GC" not in set(df["ticker"])
    assert any(q["token"] == "0GC" and q["reason"] == "unknown_ticker" for q in quarantine)


def test_daily_preserves_hnx_rows_updates_hose_audit_key_and_is_idempotent(
    tmp_path: Path,
) -> None:
    """--daily appends new HOSE notices + reconciles live JSON without touching HNX rows or HNX audit."""
    margin_payload = json.loads(MARGIN_TRADE_JSON.read_text(encoding="utf-8"))
    notice_payload = json.loads(NOTICE_INDEX_JSON.read_text(encoding="utf-8"))

    csv_path = tmp_path / "margin_ineligible_lists.csv"
    audit_path = tmp_path / "margin_lists_audit.json"

    seed_rows = pd.DataFrame(
        [
            {
                "announce_date": "2026-10-08",
                "effective_date": "2026-10-09",
                "exchange": "HNX",
                "ticker": "HBS",
                "list_type": "full_list",
                "reason_code": "restriction",
                "reason_text": "Chứng khoán thuộc diện bị hạn chế giao dịch",
                "source_url": "https://owa.hnx.vn/q4.xlsx",
                "fetched_at": "2026-12-12T04:26:30Z",
                "parse_method": "xlsx",
            },
            {
                "announce_date": "2026-11-20",
                "effective_date": "2026-11-20",
                "exchange": "HOSE",
                "ticker": "AMY",
                "list_type": "addition",
                "reason_code": "listing_lt_6m",
                "reason_text": "Thời gian niêm yết dưới 06 tháng.",
                "source_url": "https://api.hsx.vn/n/api/v1/1/news/2515660",
                "fetched_at": "2026-12-12T04:26:30Z",
                "parse_method": "json",
            },
        ]
    )
    save_lists(seed_rows, csv_path)
    audit_path.write_text(
        json.dumps({"exchange": "HNX", "total_rows": 2883, "full_list_quarters_count": 34}),
        encoding="utf-8",
    )

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            if url == HSX_MARGIN_TRADE_URL:
                return _mock_response(200, json_data=margin_payload)
            if url == HSX_NEWS_CATE_URL:
                return _mock_response(200, json_data=notice_payload)
            raise AssertionError(f"Unexpected GET URL: {url}")

    summary1 = run_daily(
        output_path=csv_path,
        audit_path=audit_path,
        bronze_dir=tmp_path / "bronze",
        as_of=date(2026, 12, 12),
        session=MockSession(),
        sleep=lambda _: None,
    )

    out_df = load_lists(csv_path)
    # HNX row untouched
    hnx_out = out_df.loc[out_df["exchange"] == "HNX"]
    assert len(hnx_out) == 1
    assert hnx_out.iloc[0]["ticker"] == "HBS"
    assert hnx_out.iloc[0]["source_url"] == "https://owa.hnx.vn/q4.xlsx"

    # New HOSE notices after 2026-11-20 appended (TDW 2026-11-23, FUEVCDIV 2026-12-01, AAN+ITD 2026-12-02)
    hose_out = out_df.loc[out_df["exchange"] == "HOSE"]
    notice_keys = {(r["announce_date"], r["ticker"], r["list_type"]) for _, r in hose_out.iterrows()}
    assert ("2026-11-23", "TDW", "addition") in notice_keys
    assert ("2026-12-01", "FUEVCDIV", "addition") in notice_keys
    assert ("2026-12-02", "AAN", "removal") in notice_keys
    assert ("2026-12-02", "ITD", "removal") in notice_keys

    # Audit JSON preserves HNX keys and adds "hose" key
    audit_data = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit_data["exchange"] == "HNX"
    assert audit_data["total_rows"] == 2883
    assert "hose" in audit_data
    assert audit_data["hose"]["mode"] == "daily"
    assert audit_data["hose"]["live_snapshot_count"] == 73
    assert summary1["live_snapshot_count"] == 73

    # Idempotency: re-running same day yields identical row count and content (excluding fetched_at)
    run_daily(
        output_path=csv_path,
        audit_path=audit_path,
        bronze_dir=tmp_path / "bronze",
        as_of=date(2026, 12, 12),
        session=MockSession(),
        sleep=lambda _: None,
    )
    out_df_2 = load_lists(csv_path)
    assert len(out_df_2) == len(out_df)
    compare_cols = [c for c in MARGIN_LIST_COLUMNS if c != "fetched_at"]
    pd.testing.assert_frame_equal(out_df[compare_cols], out_df_2[compare_cols])


def test_parse_adhoc_notice_title_handles_dashless_and_mixed_cues() -> None:
    """Handles historical 2022-2026 HOSE ad-hoc titles without dashes and with inline 'ra'/'hủy' cues."""
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ EVF & GMH"
    ) == [("EVF", "addition"), ("GMH", "addition")]
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ (vào GAB, ra CTR)"
    ) == [("GAB", "addition"), ("CTR", "removal")]
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ - ANT - Hủy BBC"
    ) == [("ANT", "addition"), ("BBC", "removal")]
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ - CRV (ra ORS)"
    ) == [("CRV", "addition"), ("ORS", "removal")]
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo đưa chứng khoán ra khỏi danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ (EVG) - Hủy (AGM, LEC,RDP)"
    ) == [("EVG", "removal"), ("AGM", "removal"), ("LEC", "removal"), ("RDP", "removal")]
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ (APG)- Hủy FLC"
    ) == [("APG", "addition"), ("FLC", "removal")]
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ - Đưa vào VCA - Đưa ra TCM"
    ) == [("VCA", "addition"), ("TCM", "removal")]
    # Quarterly mislabelled "bổ sung" notice must still return [] (handled via PDF attachment + classify_notice)
    assert parse_adhoc_notice_title(
        "HOSE: Thông báo danh sách bổ sung chứng khoán không đủ điều kiện giao dịch ký quỹ quý 2/2026"
    ) == []


def test_seed_ocr_appends_hose_preserves_hnx_and_writes_hose_audit_key(tmp_path: Path) -> None:
    """run_seed_ocr appends HOSE rows without touching HNX rows and writes audit under 'hose' key."""
    margin_payload = json.loads(MARGIN_TRADE_JSON.read_text(encoding="utf-8"))
    csv_path = tmp_path / "margin_ineligible_lists.csv"
    audit_path = tmp_path / "margin_lists_audit.json"
    cov_csv = tmp_path / "coverage.csv"

    # Seed existing HNX row and HNX audit
    save_lists(
        pd.DataFrame(
            [
                {
                    "announce_date": "2026-10-08",
                    "effective_date": "2026-10-09",
                    "exchange": "HNX",
                    "ticker": "HBS",
                    "list_type": "full_list",
                    "reason_code": "restriction",
                    "reason_text": "Chứng khoán thuộc diện bị hạn chế giao dịch",
                    "source_url": "https://owa.hnx.vn/q4.xlsx",
                    "fetched_at": "2026-12-12T04:26:30Z",
                    "parse_method": "xlsx",
                }
            ]
        ),
        csv_path,
    )
    audit_path.write_text(
        json.dumps({"exchange": "HNX", "total_rows": 2883, "full_list_quarters_count": 34}),
        encoding="utf-8",
    )
    cov_csv.write_text(
        "\n".join(
            [
                "exchange,quarter,found,list_type,n_tickers,format,source_url,unmatched_tickers",
                "HOSE,2022Q1,True,full_list,21,pdf_text,https://staticfile.hsx.vn/2022Q1.pdf,",
                "HOSE,2022Q2,True,full_list,66,pdf_scan,https://staticfile.hsx.vn/2022Q2.pdf,",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    extra_rows = "\n".join(
        [
            "14. FUEIP100 Quỹ ETF IPAAM VN100 Thời gian niêm yết dưới 06 tháng",
            "15. HAG Công ty Cổ phần Hoàng Anh Gia Lai Chứng khoán thuộc diện kiểm soát",
            "16. HAS Công ty Cổ phần HACISCO Chứng khoán thuộc diện cảnh báo",
            "17. HNG Công ty Cổ phần Nông nghiệp Quốc tế Hoàng Anh Gia Lai Chứng khoán thuộc diện cảnh báo",
            "18. HVN Tổng Công ty Hàng không Việt Nam Chứng khoán thuộc diện kiểm soát",
            "19. ITD Công ty Cổ phần Công Nghệ Tiên Phong Lợi nhuận sau thuế là số âm",
            "20. JVC Công ty Cổ phần Đầu tư và Phát triển Y tế Việt Nhật Chứng khoán thuộc diện kiểm soát",
            "21. KHG Công ty Cổ phần Bất động sản Khải Hoàn Land Thời gian niêm yết dưới 06 tháng",
        ]
    )
    ocr_page_text = OCR_PAGE_TXT.read_text(encoding="utf-8") + "\n" + extra_rows
    seed_universe = {
        "AAM", "AST", "BAF", "CHP", "CIG", "DAG", "DAH",
        "DHM", "DLG", "DXS", "DXV", "FTM", "FUCTVGF3",
        "FUEIP100", "HAG", "HAS", "HNG", "HVN", "ITD", "JVC", "KHG",
    }

    notices_payload = {
        "data": {
            "list": [
                {
                    "id": 1623820,
                    "title": "HOSE: Thông báo danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ quý 1/2022",
                    "publishFrom": 1641340800,
                    "postedDate": 1641340800,
                }
            ],
            "paging": {"pageIndex": 1, "pageSize": 50, "totalCount": 1, "totalPages": 1},
        }
    }
    pdf_url = "https://staticfile.hsx.vn/Uploads/News/16f3cc/q1_2022.pdf"

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            if url == HSX_MARGIN_TRADE_URL:
                return _mock_response(200, json_data=margin_payload)
            if url == HSX_NEWS_CATE_URL:
                return _mock_response(200, json_data=notices_payload)
            if url == HSX_MEDIA_URL_TEMPLATE.format(news_id=1623820):
                return _mock_response(
                    200,
                    json_data={"data": {"list": [{"fileType": ".pdf", "filePath": "~/Uploads/News/16f3cc/q1_2022.pdf"}]}},
                )
            if url == pdf_url:
                return _mock_response(200, content=b"%PDF-1.4 dummy")
            raise AssertionError(f"Unexpected GET URL: {url}")

    hose_audit = run_seed_ocr(
        since=date(2022, 1, 1),
        until=date(2022, 6, 30),
        output_path=csv_path,
        audit_path=audit_path,
        bronze_dir=tmp_path / "bronze",
        coverage_csv=cov_csv,
        session=MockSession(),
        universe=seed_universe,
        ocr_fn=lambda _: (ocr_page_text, "ocr"),
        sleep=lambda _: None,
    )

    out_df = load_lists(csv_path)
    # HNX row untouched
    hnx_rows = out_df.loc[out_df["exchange"] == "HNX"]
    assert len(hnx_rows) == 1
    assert hnx_rows.iloc[0]["ticker"] == "HBS"

    # HOSE rows written
    hose_rows = out_df.loc[out_df["exchange"] == "HOSE"]
    assert len(hose_rows) == 21
    assert set(hose_rows["ticker"]) == seed_universe

    # Audit JSON preserves HNX top-level keys and writes HOSE under "hose"
    audit_all = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit_all["exchange"] == "HNX"
    assert audit_all["total_rows"] == 2883
    assert audit_all["hose"]["mode"] == "seed_ocr"
    assert audit_all["hose"]["rows_per_quarter"] == {"2022Q1": 21}
    assert audit_all["hose"]["matched_quarters"] == ["2022Q1"]
    assert audit_all["hose"]["ocr_mismatch"] == [
        {"quarter": "2022Q2", "expected_n_tickers": 66, "observed_n_tickers": 0}
    ]
    assert hose_audit["live_snapshot_count"] == 73


def _make_synthetic_hose_table_image(
    rows_count: int = 5,
    *,
    include_header: bool = True,
    tilt_deg: float = 0.4,
    include_red_stamp: bool = True,
    include_footer_rule: bool = True,
) -> Any:
    """Create a synthetic 4-column bordered HOSE scan image (PIL RGB) for offline grid tests."""
    from PIL import Image, ImageDraw

    w, h = 1650, 2340
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    # 5 vertical borders matching HOSE layout: STT | Ma CK | Ten | Ly do
    xs = [180, 280, 420, 960, 1480]
    y_start = 620 if include_header else 180
    total_rows = rows_count + (1 if include_header else 0)
    row_h = 115
    ys = [y_start + i * row_h for i in range(total_rows + 1)]

    # Draw crisp black table grid lines
    for y in ys:
        draw.line([(xs[0], y), (xs[-1], y)], fill=(20, 20, 20), width=2)
    for x in xs:
        draw.line([(x, ys[0]), (x, ys[-1])], fill=(20, 20, 20), width=2)

    # Draw fake dark ink blobs inside cells (simulating text)
    for r_idx in range(total_rows):
        ym = (ys[r_idx] + ys[r_idx + 1]) // 2
        draw.rectangle([xs[0] + 25, ym - 12, xs[1] - 25, ym + 12], fill=(25, 25, 25))
        draw.rectangle([xs[1] + 35, ym - 14, xs[2] - 35, ym + 14], fill=(25, 25, 25))
        draw.rectangle([xs[2] + 30, ym - 16, xs[3] - 40, ym + 16], fill=(25, 25, 25))
        draw.rectangle([xs[3] + 30, ym - 16, xs[4] - 40, ym + 16], fill=(25, 25, 25))

    # Red official stamp overlapping right edge (must be suppressed by Red channel)
    if include_red_stamp:
        draw.ellipse([1420, ys[0] + 40, 1620, ys[0] + 240], outline=(220, 20, 30), width=8)

    # Bottom footer rule (must NOT be mistaken for a table row)
    if include_footer_rule:
        draw.line([(180, 2180), (1480, 2180)], fill=(20, 20, 20), width=2)

    if tilt_deg:
        img = img.rotate(tilt_deg, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
    return img


def test_detect_hose_table_grid_recovers_rows_and_5_column_borders() -> None:
    """Table grid detector deskews scanned page, ignores red stamp/footer rule, and finds exact rows & 5 columns."""
    from ingestion.margin_lists.hose import detect_hose_table_grid

    page_img = _make_synthetic_hose_table_image(
        rows_count=5,
        include_header=True,
        tilt_deg=0.4,
        include_red_stamp=True,
        include_footer_rule=True,
    )
    red = page_img.convert("RGB").split()[0]
    _deskewed, row_ranges, col_bounds = detect_hose_table_grid(red)

    assert len(col_bounds) == 5
    # 1 header row + 5 data rows = 6 table rows; footer rule excluded
    assert len(row_ranges) == 6
    # Column 1 (Ma CK) lies cleanly between col_bounds[1] and col_bounds[2]
    assert col_bounds[1][1] < col_bounds[2][0]


def test_ocr_pdf_default_uses_eng_whitelist_for_ticker_column_and_caches_per_page_raw_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_ocr_pdf_default runs 300 DPI table-cell OCR with eng + A-Z0-9 whitelist and caches per-page raw text."""
    import types
    from ingestion.margin_lists.hose import _ocr_pdf_default

    page1 = _make_synthetic_hose_table_image(rows_count=3, include_header=True, tilt_deg=0.0)
    page2 = _make_synthetic_hose_table_image(rows_count=2, include_header=False, tilt_deg=0.0)

    recorded_dpi: list[int] = []
    recorded_calls: list[tuple[str, str]] = []

    # Ticker responses in sequence for page 1 (3 data rows) and page 2 (2 data rows)
    ticker_answers = iter(["AAM", "FUCT\nVGF3", "FTM", "FUCV\nREIT", "OGC"])
    reason_answers = iter(
        [
            "Chứng khoán thuộc diện cảnh báo",
            "Thời gian niêm yết dưới 06 tháng",
            "Chứng khoán thuộc diện kiểm soát",
            "Giá trị tài sản ròng (NAV) nhỏ hơn mệnh giá",
            "Chứng khoán thuộc diện kiểm soát - VNX",
        ]
    )

    def fake_convert_from_path(path: str, dpi: int = 200, **kwargs: Any) -> list[Any]:
        recorded_dpi.append(dpi)
        return [page1, page2]

    def fake_image_to_string(img: Any, lang: str = "eng", config: str = "", **kwargs: Any) -> str:
        recorded_calls.append((lang, config))
        if "tessedit_char_whitelist=0123456789" in config:
            return "STT"
        if "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" in config:
            return next(ticker_answers, "")
        return next(reason_answers, "")

    fake_pdf2image = types.SimpleNamespace(convert_from_path=fake_convert_from_path)
    fake_pytesseract = types.SimpleNamespace(image_to_string=fake_image_to_string)
    monkeypatch.setitem(sys.modules, "pdf2image", fake_pdf2image)
    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)

    pdf_path = tmp_path / "2022Q1_1623820.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    raw_dir = tmp_path / "raw_pages"

    text, method = _ocr_pdf_default(pdf_path, raw_pages_dir=raw_dir)

    assert method == "ocr"
    assert recorded_dpi == [300]

    # Ticker column MUST be OCR'd with lang="eng", --psm 6, and A-Z0-9 whitelist
    ticker_calls = [
        (lang, cfg)
        for lang, cfg in recorded_calls
        if "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" in cfg
    ]
    assert len(ticker_calls) == 5
    assert all(lang == "eng" and "--psm 6" in cfg for lang, cfg in ticker_calls)

    # Per-page raw OCR text cached in bronze directory for audit
    p1_cache = raw_dir / "2022Q1_1623820_page_01.ocr.txt"
    p2_cache = raw_dir / "2022Q1_1623820_page_02.ocr.txt"
    assert p1_cache.exists()
    assert p2_cache.exists()
    assert "AAM" in p1_cache.read_text(encoding="utf-8")
    assert "FUCTVGF3" in p1_cache.read_text(encoding="utf-8")
    assert "FUCVREIT" in p2_cache.read_text(encoding="utf-8")

    # Structured parse recovers all 5 tickers (including wrapped 2-line ETFs) and ignores VNX/NAV decoys
    universe = {"AAM", "FUCTVGF3", "FTM", "FUCVREIT", "OGC", "VNX", "NAV", "HCM"}
    accepted, rejected = parse_ocr_text(text, universe)
    assert accepted == ["AAM", "FUCTVGF3", "FTM", "FUCVREIT", "OGC"]
    assert rejected == []


def test_load_hose_universe_unions_all_historical_sources_including_delisted_and_reference(
    tmp_path: Path,
) -> None:
    """Historical universe unions full_market, delisted_ohlcv, HNX margin lists, status/notices, and reference CSV."""
    from ingestion.margin_lists.hose import DEFAULT_SYMBOLS_HISTORY_CSV, load_hose_universe

    assert DEFAULT_SYMBOLS_HISTORY_CSV.exists(), f"Missing cached reference: {DEFAULT_SYMBOLS_HISTORY_CSV}"
    ref_df = pd.read_csv(DEFAULT_SYMBOLS_HISTORY_CSV, dtype=str)
    assert "ticker" in ref_df.columns
    assert "source_url" in ref_df.columns
    assert (ref_df["source_url"].fillna("") != "").all()

    # Create a margin list CSV containing both a real HNX ticker and a polluted HOSE token
    dirty_lists_csv = tmp_path / "margin_ineligible_lists.csv"
    save_lists(
        pd.DataFrame(
            [
                {
                    "announce_date": "2022-01-08",
                    "effective_date": "2022-01-09",
                    "exchange": "HNX",
                    "ticker": "HNXHIST",
                    "list_type": "full_list",
                    "reason_code": "warning",
                    "reason_text": "Cảnh báo",
                    "source_url": "https://owa.hnx.vn/q1.xlsx",
                    "fetched_at": "2026-12-12T00:00:00Z",
                    "parse_method": "xlsx",
                },
                {
                    "announce_date": "2022-01-05",
                    "effective_date": "2022-01-05",
                    "exchange": "HOSE",
                    "ticker": "BADOCR99",
                    "list_type": "full_list",
                    "reason_code": "other",
                    "reason_text": "Bad OCR",
                    "source_url": "https://staticfile.hsx.vn/q1.pdf",
                    "fetched_at": "2026-12-12T00:00:00Z",
                    "parse_method": "ocr",
                },
            ]
        ),
        dirty_lists_csv,
    )

    universe = load_hose_universe(
        include_live=False,
        margin_lists_csv=dirty_lists_csv,
    )

    # Historical/delisted HOSE tickers & ETFs/IFCs must ALL be present offline
    must_have = {
        "FTM",
        "GTN",
        "FLC",
        "ROS",
        "AMD",
        "GAB",
        "HAI",
        "HOT",
        "RIC",
        "SII",
        "VIS",
        "RDP",
        "BCG",
        "TCD",
        "VAF",
        "VNE",
        "FUCVREIT",
        "FUCTVGF3",
        "FUEVN50G",
        "FUEPHVNS",
        "HNXHIST",
    }
    assert must_have.issubset(universe), f"Missing historical tickers: {sorted(must_have - universe)}"
    # Polluted HOSE rows from margin_ineligible_lists.csv must NOT leak into the universe
    assert "BADOCR99" not in universe
    # Genuine OCR misreads must NOT be in the universe
    assert "0GC" not in universe
    assert "H0T" not in universe


def test_seed_ocr_replaces_existing_hose_rows_and_leaves_hnx_untouched(tmp_path: Path) -> None:
    """Re-running --seed-ocr REPLACES bad commit-9908007 HOSE rows (never appends) while leaving HNX untouched."""
    margin_payload = json.loads(MARGIN_TRADE_JSON.read_text(encoding="utf-8"))
    csv_path = tmp_path / "margin_ineligible_lists.csv"
    audit_path = tmp_path / "margin_lists_audit.json"
    cov_csv = tmp_path / "coverage.csv"

    # Pre-populate CSV with HNX rows + stale/bad HOSE rows (like commit 9908007)
    initial_rows = pd.DataFrame(
        [
            {
                "announce_date": "2026-10-08",
                "effective_date": "2026-10-09",
                "exchange": "HNX",
                "ticker": "HBS",
                "list_type": "full_list",
                "reason_code": "restriction",
                "reason_text": "Chứng khoán thuộc diện bị hạn chế giao dịch",
                "source_url": "https://owa.hnx.vn/q4.xlsx",
                "fetched_at": "2026-12-12T04:26:30Z",
                "parse_method": "xlsx",
            },
            {
                "announce_date": "2022-01-05",
                "effective_date": "2022-01-05",
                "exchange": "HOSE",
                "ticker": "STALEBAD",
                "list_type": "full_list",
                "reason_code": "warning",
                "reason_text": "Bad commit 9908007 row",
                "source_url": "https://staticfile.hsx.vn/old.pdf",
                "fetched_at": "2026-12-12T04:46:55Z",
                "parse_method": "ocr",
            },
            {
                "announce_date": "2022-04-05",
                "effective_date": "2022-04-05",
                "exchange": "HOSE",
                "ticker": "VNX",
                "list_type": "addition",
                "reason_code": "other",
                "reason_text": "Misclassified addition from commit 9908007",
                "source_url": "https://staticfile.hsx.vn/old_q2.pdf",
                "fetched_at": "2026-12-12T04:46:55Z",
                "parse_method": "ocr",
            },
        ]
    )
    save_lists(initial_rows, csv_path)
    hnx_before = load_lists(csv_path)
    hnx_before = hnx_before.loc[hnx_before["exchange"] == "HNX"].reset_index(drop=True)

    tickers_22 = [f"TK{i:02d}" for i in range(1, 23)]
    cov_csv.write_text(
        "\n".join(
            [
                "exchange,quarter,found,list_type,n_tickers,format,source_url,unmatched_tickers",
                "HOSE,2022Q1,True,full_list,22,pdf_text,https://staticfile.hsx.vn/q1.pdf,",
                "HOSE,2022Q2,True,full_list,22,pdf_scan,https://staticfile.hsx.vn/q2.pdf,",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    notices_payload = {
        "data": {
            "list": [
                {
                    "id": 1620365,
                    "title": "HOSE: Thông báo danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ quý 2/2022",
                    "publishFrom": 1649116800,
                    "postedDate": 1649116800,
                },
                {
                    "id": 1623820,
                    "title": "HOSE: Thông báo danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ quý 1/2022",
                    "publishFrom": 1641340800,
                    "postedDate": 1641340800,
                },
            ],
            "paging": {"pageIndex": 1, "pageSize": 50, "totalCount": 2, "totalPages": 1},
        }
    }
    ocr_lines = "\n".join(
        f"ROW|{i}|{tk}|Chứng khoán thuộc diện cảnh báo" for i, tk in enumerate(tickers_22, 1)
    )

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            if url == HSX_MARGIN_TRADE_URL:
                return _mock_response(200, json_data=margin_payload)
            if url == HSX_NEWS_CATE_URL:
                return _mock_response(200, json_data=notices_payload)
            if url == HSX_MEDIA_URL_TEMPLATE.format(news_id=1623820):
                return _mock_response(
                    200,
                    json_data={"data": {"list": [{"fileType": ".pdf", "filePath": "~/Uploads/q1.pdf"}]}},
                )
            if url == HSX_MEDIA_URL_TEMPLATE.format(news_id=1620365):
                return _mock_response(
                    200,
                    json_data={"data": {"list": [{"fileType": ".pdf", "filePath": "~/Uploads/q2.pdf"}]}},
                )
            if url.endswith(".pdf"):
                return _mock_response(200, content=b"%PDF-1.4 dummy")
            raise AssertionError(f"Unexpected GET URL: {url}")

    run_seed_ocr(
        since=date(2022, 1, 1),
        until=date(2022, 6, 30),
        output_path=csv_path,
        audit_path=audit_path,
        bronze_dir=tmp_path / "bronze",
        coverage_csv=cov_csv,
        session=MockSession(),
        universe=set(tickers_22),
        ocr_fn=lambda _: (ocr_lines, "ocr"),
        sleep=lambda _: None,
    )

    out_df = load_lists(csv_path)
    hnx_after = out_df.loc[out_df["exchange"] == "HNX"].reset_index(drop=True)
    pd.testing.assert_frame_equal(hnx_before, hnx_after)

    hose_after = out_df.loc[out_df["exchange"] == "HOSE"]
    assert "STALEBAD" not in set(hose_after["ticker"])
    assert "VNX" not in set(hose_after["ticker"])
    assert len(hose_after) == 44  # 22 for 2022Q1 + 22 for 2022Q2 (replaced, not appended)
    assert (hose_after["list_type"] == "full_list").all()


def test_evaluate_seed_acceptance_checks_quarter_tolerance_and_live_reconciliation(
    tmp_path: Path,
) -> None:
    """Acceptance check enforces +-2 per quarter (<=2 misses allowed) and live snapshot +-3."""
    from ingestion.margin_lists.hose import evaluate_seed_acceptance

    cov_csv = tmp_path / "coverage.csv"
    quarters = [
        ("2022Q1", 66),
        ("2022Q2", 66),
        ("2022Q3", 55),
        ("2022Q4", 62),
        ("2023Q1", 65),
        ("2023Q2", 74),
    ]
    cov_csv.write_text(
        "exchange,quarter,found,list_type,n_tickers,format,source_url,unmatched_tickers\n"
        + "\n".join(
            f"HOSE,{q},True,full_list,{n},pdf_scan,https://staticfile.hsx.vn/{q}.pdf,"
            for q, n in quarters
        )
        + "\n",
        encoding="utf-8",
    )

    # 1. Commit 9908007-like bad audit MUST fail
    bad_audit = {
        "rows_per_quarter": {"2022Q1": 39},
        "live_snapshot_count": 73,
        "history_as_of_count": 212,
    }
    bad_res = evaluate_seed_acceptance(bad_audit, coverage_csv=cov_csv)
    assert bad_res["passed"] is False
    assert bad_res["missed_quarters_count"] == 6
    assert bad_res["live_ok"] is False
    assert bad_res["live_diff"] == 139

    # 2. Good audit: 4 within +-2, 2 miss by 3 (<=2 misses allowed), live diff 2 (<=3) -> PASS
    good_audit = {
        "rows_per_quarter": {
            "2022Q1": 66,
            "2022Q2": 64,  # -2 OK
            "2022Q3": 57,  # +2 OK
            "2022Q4": 62,
            "2023Q1": 62,  # -3 miss #1
            "2023Q2": 71,  # -3 miss #2
        },
        "live_snapshot_count": 73,
        "history_as_of_count": 75,
    }
    good_res = evaluate_seed_acceptance(good_audit, coverage_csv=cov_csv)
    assert good_res["passed"] is True
    assert good_res["missed_quarters_count"] == 2
    assert good_res["live_ok"] is True

    # 3. >2 quarters miss +-2 -> FAIL even if live matches
    too_many_misses = {
        "rows_per_quarter": {
            "2022Q1": 60,  # miss #1
            "2022Q2": 60,  # miss #2
            "2022Q3": 50,  # miss #3
            "2022Q4": 62,
            "2023Q1": 65,
            "2023Q2": 74,
        },
        "live_snapshot_count": 73,
        "history_as_of_count": 73,
    }
    miss_res = evaluate_seed_acceptance(too_many_misses, coverage_csv=cov_csv)
    assert miss_res["passed"] is False
    assert miss_res["missed_quarters_count"] == 3
    assert miss_res["live_ok"] is True

    # 4. All quarters match, but live diff > 3 -> FAIL
    bad_live = {
        "rows_per_quarter": dict(quarters),
        "live_snapshot_count": 73,
        "history_as_of_count": 80,
    }
    live_res = evaluate_seed_acceptance(bad_live, coverage_csv=cov_csv)
    assert live_res["passed"] is False
    assert live_res["missed_quarters_count"] == 0
    assert live_res["live_ok"] is False
    assert live_res["live_diff"] == 7


def test_seed_hose_workflow_enforces_acceptance_gate_before_commit() -> None:
    """seed_hose_margin_lists.yml parses cleanly and enforces evaluate_seed_acceptance before committing."""
    import yaml

    wf_path = REPO_ROOT / ".github" / "workflows" / "seed_hose_margin_lists.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    steps = wf["jobs"]["seed-hose-ocr"]["steps"]

    gate_idx = None
    commit_idx = None
    for idx, step in enumerate(steps):
        run_block = str(step.get("run") or "")
        if "evaluate_seed_acceptance" in run_block and "assert acc['passed']" in run_block:
            gate_idx = idx
        if "git commit" in run_block:
            commit_idx = idx

    assert gate_idx is not None, "Missing acceptance gate step in seed_hose_margin_lists.yml"
    assert commit_idx is not None, "Missing commit step in seed_hose_margin_lists.yml"
    assert gate_idx < commit_idx, "Acceptance gate must run strictly before git commit"


def _load_real_test_font(size: int = 34) -> Any:
    """Load a real TrueType font portably across Windows and Ubuntu CI."""
    from PIL import ImageFont

    candidates = [
        "DejaVuSans.ttf",
        "LiberationSans-Regular.ttf",
        "arial.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _render_synthetic_ticker_cell(
    text: str,
    *,
    noise_std: float = 18.0,
    salt_pepper_prob: float = 0.015,
    seed: int = 42,
    size: tuple[int, int] = (180, 72),
) -> Any:
    """Render a synthetic noisy grayscale ticker cell with Pillow using a real TrueType font."""
    import numpy as np
    from PIL import Image, ImageDraw

    img = Image.new("L", size, 245)
    draw = ImageDraw.Draw(img)
    font = _load_real_test_font(34)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = max(8, (size[0] - tw) // 2 - bbox[0])
    y = max(6, (size[1] - th) // 2 - bbox[1])
    draw.text((x, y), text, fill=25, font=font)

    rng = np.random.default_rng(seed)
    arr = np.asarray(img, dtype=np.float32)
    if noise_std > 0:
        arr = arr + rng.normal(0.0, noise_std, size=arr.shape)
    if salt_pepper_prob > 0:
        sp = rng.random(arr.shape)
        arr[sp < (salt_pepper_prob / 2.0)] = 0.0
        arr[sp > 1.0 - (salt_pepper_prob / 2.0)] = 255.0
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="L")


def _make_synthetic_hose_table_image_with_text(
    tickers: list[str],
    *,
    include_header: bool = True,
    noise_std: float = 14.0,
    seed: int = 7,
) -> Any:
    """Create a synthetic bordered 4-column HOSE page with Pillow-rendered noisy ticker text."""
    import numpy as np
    from PIL import Image, ImageDraw

    w, h = 1650, 2340
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = _load_real_test_font(32)

    xs = [180, 280, 460, 980, 1480]
    y_start = 520 if include_header else 180
    total_rows = len(tickers) + (1 if include_header else 0)
    row_h = 115
    ys = [y_start + i * row_h for i in range(total_rows + 1)]

    for y in ys:
        draw.line([(xs[0], y), (xs[-1], y)], fill=(20, 20, 20), width=2)
    for x in xs:
        draw.line([(x, ys[0]), (x, ys[-1])], fill=(20, 20, 20), width=2)

    row_labels = (["MA CK"] if include_header else []) + list(tickers)
    for r_idx, tk_label in enumerate(row_labels):
        ym = (ys[r_idx] + ys[r_idx + 1]) // 2
        stt_label = "STT" if (include_header and r_idx == 0) else str(r_idx if include_header else r_idx + 1)
        draw.text((xs[0] + 22, ym - 16), stt_label, fill=(20, 20, 20), font=font)
        draw.text((xs[1] + 20, ym - 16), tk_label, fill=(20, 20, 20), font=font)
        draw.rectangle([xs[2] + 30, ym - 14, xs[3] - 40, ym + 14], fill=(25, 25, 25))
        draw.rectangle([xs[3] + 30, ym - 14, xs[4] - 40, ym + 14], fill=(25, 25, 25))

    if noise_std > 0:
        rng = np.random.default_rng(seed)
        arr = np.asarray(img, dtype=np.float32)
        # Add scan noise inside the ticker column band so cell binarization/scaling is exercised
        noise = rng.normal(0.0, noise_std, size=(ys[-1] - ys[0], xs[2] - xs[1], 1))
        arr[ys[0] : ys[-1], xs[1] : xs[2], :] = np.clip(
            arr[ys[0] : ys[-1], xs[1] : xs[2], :] + noise, 0, 255
        )
        img = Image.fromarray(arr.astype(np.uint8), mode="RGB")

    # Bottom footer rule (must be excluded by grid detector)
    draw = ImageDraw.Draw(img)
    draw.line([(180, 2180), (1480, 2180)], fill=(20, 20, 20), width=2)
    return img


def test_retry_ocr_on_rejected_noisy_pillow_cell_tries_scale2x_psm7_psm8_and_binarization() -> None:
    """Rejected ticker cell retries OCR with 2x scale, psm 7 & 8, and binarization until universe match."""
    import numpy as np
    import types
    from ingestion.margin_lists.hose import (
        _ocr_ticker_cell_with_retry,
        hash_cell_image,
    )

    cell = _render_synthetic_ticker_cell("OGC", noise_std=22.0, salt_pepper_prob=0.02, seed=11)
    orig_w, orig_h = cell.size
    universe = {"AAM", "OGC", "HOT", "BCG"}

    seen_attempts: list[tuple[tuple[int, int], bool, str]] = []

    def fake_image_to_string(img: Any, lang: str = "eng", config: str = "", **kwargs: Any) -> str:
        arr = np.asarray(img.convert("L"))
        unique_vals = set(np.unique(arr).tolist())
        is_binary = unique_vals.issubset({0, 255})
        seen_attempts.append((img.size, is_binary, config))
        # Simulate Tesseract succeeding only once the noisy cell is both 2x-scaled and binarized with psm 8
        if img.size == (orig_w * 2, orig_h * 2) and is_binary and "--psm 8" in config:
            return "OGC"
        return "0G"  # rejected noise on earlier passes

    fake_tess = types.SimpleNamespace(image_to_string=fake_image_to_string)
    res = _ocr_ticker_cell_with_retry(fake_tess, cell, universe)

    assert res.ticker == "OGC"
    assert res.status == "accepted_retry"
    assert res.quarantine_reason is None
    assert res.cell_image_hash == hash_cell_image(cell)
    assert len(res.cell_image_hash) == 64

    # Verify alternative settings were actually invoked before accepting
    psms_tried = {cfg for _, _, cfg in seen_attempts}
    assert any("--psm 6" in c for c in psms_tried)
    assert any("--psm 7" in c for c in psms_tried)
    assert any("--psm 8" in c for c in psms_tried)
    assert any(sz == (orig_w * 2, orig_h * 2) for sz, _, _ in seen_attempts)
    assert any(is_bin for _, is_bin, _ in seen_attempts)


def test_constrained_confusion_correction_accepts_unique_and_quarantines_ambiguous_with_hash() -> None:
    """Confusion map (0<->O, 1<->I, 5<->S, 8<->B, 2<->Z) accepts ONLY unique universe match; ambiguous quarantined with cell hash."""
    import types
    from ingestion.margin_lists.hose import (
        _ocr_ticker_cell_with_retry,
        constrained_correct_ticker,
        hash_cell_image,
    )

    universe = {
        "OGC",
        "ITD",
        "SGN",
        "BCG",
        "ZUC",
        "FUEVN50G",
        "E1VFVN30",
        "H11",
        "HII",
        "S55",
        "SSS",
    }

    # Unique bidirectional confusion matches across all 5 pairs (0<->O, 1<->I, 5<->S, 8<->B, 2<->Z)
    assert constrained_correct_ticker("0GC", universe) == ("OGC", ["OGC"])
    assert constrained_correct_ticker("1TD", universe) == ("ITD", ["ITD"])
    assert constrained_correct_ticker("5GN", universe) == ("SGN", ["SGN"])
    assert constrained_correct_ticker("8CG", universe) == ("BCG", ["BCG"])
    assert constrained_correct_ticker("2UC", universe) == ("ZUC", ["ZUC"])
    assert constrained_correct_ticker("FUEVNSOG", universe) == ("FUEVN50G", ["FUEVN50G"])
    assert constrained_correct_ticker("EIVFVN3O", universe) == ("E1VFVN30", ["E1VFVN30"])

    # Ambiguous confusion matches (>1 universe candidate) MUST NOT invent
    assert constrained_correct_ticker("H1I", universe) == (None, ["H11", "HII"])
    assert constrained_correct_ticker("5SS", universe) == (None, ["S55", "SSS"])

    # Unknown (0 universe candidates) MUST NOT invent
    assert constrained_correct_ticker("QXZ", universe) == (None, [])

    # End-to-end cell OCR on synthetic Pillow images:
    # 1) Unique confusion token "8CG" -> accepted as "BCG"
    cell_bcg = _render_synthetic_ticker_cell("BCG", noise_std=20.0, seed=21)
    fake_tess_bcg = types.SimpleNamespace(image_to_string=lambda img, **kw: "8CG")
    res_bcg = _ocr_ticker_cell_with_retry(fake_tess_bcg, cell_bcg, universe)
    assert res_bcg.ticker == "BCG"
    assert res_bcg.status == "accepted_corrected"
    assert res_bcg.quarantine_reason is None

    # 2) Ambiguous token "H1I" -> quarantined with reason="ambiguous_ticker" and deterministic cell_image_hash
    cell_ambig = _render_synthetic_ticker_cell("HII", noise_std=24.0, seed=22)
    fake_tess_ambig = types.SimpleNamespace(image_to_string=lambda img, **kw: "H1I")
    res_ambig = _ocr_ticker_cell_with_retry(fake_tess_ambig, cell_ambig, universe)
    assert res_ambig.ticker is None
    assert res_ambig.status == "quarantined"
    assert res_ambig.quarantine_reason == "ambiguous_ticker"
    assert set(res_ambig.candidates) == {"H11", "HII"}
    assert res_ambig.cell_image_hash == hash_cell_image(cell_ambig)
    assert len(res_ambig.cell_image_hash) == 64

    # 3) Unknown token "QXZ" -> quarantined with reason="unknown_ticker" and cell_image_hash
    cell_unk = _render_synthetic_ticker_cell("QXZ", noise_std=16.0, seed=23)
    fake_tess_unk = types.SimpleNamespace(image_to_string=lambda img, **kw: "QXZ")
    res_unk = _ocr_ticker_cell_with_retry(fake_tess_unk, cell_unk, universe)
    assert res_unk.ticker is None
    assert res_unk.status == "quarantined"
    assert res_unk.quarantine_reason == "unknown_ticker"
    assert res_unk.cell_image_hash == hash_cell_image(cell_unk)
    assert res_unk.cell_image_hash != res_ambig.cell_image_hash


def test_real_ocr_fixture_constrained_correction_never_invents_for_coma18() -> None:
    """Real hose_ocr_page.txt fixture rejects COMA18 and constrained correction produces 0 candidates against full universe."""
    from ingestion.margin_lists.hose import constrained_correct_ticker, load_hose_universe

    universe = load_hose_universe(include_live=False)
    text = OCR_PAGE_TXT.read_text(encoding="utf-8")
    accepted, rejected = parse_ocr_text(text, universe)

    assert len(accepted) == 13
    assert "COMA18" in rejected
    for tok in rejected:
        corrected, cands = constrained_correct_ticker(tok, universe)
        assert corrected is None
        assert cands == []


def test_grid_row_count_sets_expected_count_and_audit_records_detected_accepted_quarantined(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grid row count is the expected count per notice; audit records rows_detected, rows_accepted, rows_quarantined per quarter."""
    import numpy as np
    import types

    margin_payload = json.loads(MARGIN_TRADE_JSON.read_text(encoding="utf-8"))
    csv_path = tmp_path / "margin_ineligible_lists.csv"
    audit_path = tmp_path / "margin_lists_audit.json"
    bronze_dir = tmp_path / "bronze"
    cov_csv = tmp_path / "coverage.csv"
    cov_csv.write_text(
        "exchange,quarter,found,list_type,n_tickers,format,source_url,unmatched_tickers\n"
        "HOSE,2022Q2,True,full_list,5,pdf_scan,https://staticfile.hsx.vn/q2.pdf,\n",
        encoding="utf-8",
    )

    # Synthetic 5-row bordered HOSE scan with real Pillow font + scan noise
    page1 = _make_synthetic_hose_table_image_with_text(
        ["AAM", "OGC", "BCG", "HII", "FTM"],
        include_header=True,
        noise_std=15.0,
        seed=99,
    )
    universe = {"AAM", "OGC", "BCG", "FTM", "H11", "HII"}

    # Row 1: primary exact "AAM"
    # Row 2: primary noise "0G", recovers on 2x + binarized + psm 7 -> "OGC"
    # Row 3: always reads "8CG" -> constrained correction uniquely recovers "BCG"
    # Row 4: always reads "H1I" -> ambiguous {H11, HII} -> quarantined with reason + cell_image_hash
    # Row 5: primary exact "FTM"
    import os

    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    row_state: dict[str, Any] = {"ticker_row_idx": -1, "orig_size": None}

    def fake_convert_from_path(path: str, dpi: int = 200, **kwargs: Any) -> list[Any]:
        return [page1]

    def fake_image_to_string(img: Any, lang: str = "eng", config: str = "", **kwargs: Any) -> str:
        if "tessedit_char_whitelist=0123456789." in config:
            return "STT"
        if "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" in config:
            arr = np.asarray(img.convert("L"))
            is_binary = set(np.unique(arr).tolist()).issubset({0, 255})
            orig_sz = row_state["orig_size"]
            is_scaled = orig_sz is not None and img.size == (orig_sz[0] * 2, orig_sz[1] * 2)
            # Primary call for a new row is always non-binary, non-scaled, --psm 6
            if "--psm 6" in config and not is_binary and not is_scaled:
                row_state["ticker_row_idx"] += 1
                row_state["orig_size"] = img.size
            idx = row_state["ticker_row_idx"]
            if idx == 0:
                return "AAM"
            if idx == 1:
                return "OGC" if (is_binary and is_scaled and "--psm 7" in config) else "0G"
            if idx == 2:
                return "8CG"
            if idx == 3:
                return "H1I"
            if idx == 4:
                return "FTM"
            return ""
        return "Chứng khoán thuộc diện cảnh báo"

    monkeypatch.setitem(sys.modules, "pdf2image", types.SimpleNamespace(convert_from_path=fake_convert_from_path))
    monkeypatch.setitem(sys.modules, "pytesseract", types.SimpleNamespace(image_to_string=fake_image_to_string))

    notices_payload = {
        "data": {
            "list": [
                {
                    "id": 1620365,
                    "title": "HOSE: Thông báo danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ quý 2/2022",
                    "publishFrom": 1649116800,
                    "postedDate": 1649116800,
                }
            ],
            "paging": {"pageIndex": 1, "pageSize": 50, "totalCount": 1, "totalPages": 1},
        }
    }

    class MockSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            if url == HSX_MARGIN_TRADE_URL:
                return _mock_response(200, json_data=margin_payload)
            if url == HSX_NEWS_CATE_URL:
                return _mock_response(200, json_data=notices_payload)
            if url == HSX_MEDIA_URL_TEMPLATE.format(news_id=1620365):
                return _mock_response(
                    200,
                    json_data={"data": {"list": [{"fileType": ".pdf", "filePath": "~/Uploads/q2.pdf"}]}},
                )
            if url.endswith(".pdf"):
                return _mock_response(200, content=b"%PDF-1.4 dummy")
            raise AssertionError(f"Unexpected GET URL: {url}")

    # Override min_full_list_size via config? Instead just test via fetch_hose_notices + run_seed_ocr
    # with 5 rows and a custom config that accepts >=4 rows as full_list
    cfg_path = tmp_path / "data_sources.yml"
    cfg_path.write_text(
        "margin_lists:\n  full_list_overlap_min: 0.5\n  min_full_list_size: 3\n  hose:\n    max_rps: 1.0\n",
        encoding="utf-8",
    )

    hose_audit = run_seed_ocr(
        since=date(2022, 4, 1),
        until=date(2022, 6, 30),
        output_path=csv_path,
        audit_path=audit_path,
        bronze_dir=bronze_dir,
        coverage_csv=cov_csv,
        config_path=cfg_path,
        session=MockSession(),
        universe=universe,
        sleep=lambda _: None,
    )

    out_df = load_lists(csv_path)
    assert set(out_df["ticker"]) == {"AAM", "OGC", "BCG", "FTM"}
    assert "H11" not in set(out_df["ticker"])
    assert "HII" not in set(out_df["ticker"])

    # Per-notice grid expected count and row breakdown
    pdf_notices = [n for n in hose_audit["per_notice"] if n["parse_method"] == "ocr"]
    assert len(pdf_notices) == 1
    assert pdf_notices[0]["expected_rows"] == 5
    assert pdf_notices[0]["rows_detected"] == 5
    assert pdf_notices[0]["rows_accepted"] == 4
    assert pdf_notices[0]["rows_quarantined"] == 1

    # Per-quarter audit records rows_detected, rows_accepted, rows_quarantined
    assert "per_quarter" in hose_audit
    q2_stats = hose_audit["per_quarter"]["2022Q2"]
    assert q2_stats["rows_detected"] == 5
    assert q2_stats["rows_accepted"] == 4
    assert q2_stats["rows_quarantined"] == 1
    assert q2_stats["expected_rows"] == 5

    # Quarantine CSV written with reason and 64-char cell_image_hash
    q_csv = bronze_dir / "quarantine.csv"
    assert q_csv.exists()
    q_df = pd.read_csv(q_csv, dtype=str).fillna("")
    assert len(q_df) == 1
    assert q_df.iloc[0]["token"] == "H1I"
    assert q_df.iloc[0]["reason"] == "ambiguous_ticker"
    assert len(q_df.iloc[0]["cell_image_hash"]) == 64

    # Per-page OCR text cached in bronze/pdfs
    page_txt_file = bronze_dir / "pdfs" / "2022Q2_1620365_page_01.ocr.txt"
    assert page_txt_file.exists()
    page_txt = page_txt_file.read_text(encoding="utf-8")
    assert "ROW_QUARANTINED|" in page_txt
    assert q_df.iloc[0]["cell_image_hash"] in page_txt


def test_seed_hose_workflow_uploads_ocr_text_and_quarantine_csv_on_every_run() -> None:
    """seed_hose_margin_lists.yml uploads per-page OCR text and quarantine CSV via actions/upload-artifact with if: always()."""
    import yaml

    wf_path = REPO_ROOT / ".github" / "workflows" / "seed_hose_margin_lists.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    steps = wf["jobs"]["seed-hose-ocr"]["steps"]

    upload_steps = [
        s for s in steps if str(s.get("uses") or "").startswith("actions/upload-artifact@")
    ]
    assert len(upload_steps) >= 1, "Missing actions/upload-artifact step in seed_hose_margin_lists.yml"

    step = upload_steps[0]
    assert str(step.get("if") or "").strip() == "always()", (
        "Artifact upload step must run on every run (pass or fail) with `if: always()`"
    )
    upload_path = str((step.get("with") or {}).get("path") or "")
    assert ".ocr.txt" in upload_path, "Artifact upload must include per-page OCR text (*.ocr.txt)"
    assert "quarantine.csv" in upload_path, "Artifact upload must include quarantine.csv"


def test_cell_preprocessing_and_empty_cell_quarantine_and_zero_quarantine_csv(
    tmp_path: Path,
) -> None:
    """Binarization + 2x scale work on noisy Pillow cells; empty cell quarantines with hash; 0-quarantine still writes quarantine.csv."""
    import numpy as np
    import types
    from ingestion.margin_lists.hose import (
        QUARANTINE_COLUMNS,
        _binarize_cell_image,
        _ocr_ticker_cell_with_retry,
        _scale_cell_image,
        hash_cell_image,
    )

    noisy = _render_synthetic_ticker_cell("FUEVN50G", noise_std=25.0, salt_pepper_prob=0.02, seed=55)
    scaled = _scale_cell_image(noisy, scale=2)
    assert scaled.size == (noisy.size[0] * 2, noisy.size[1] * 2)

    binarized = _binarize_cell_image(scaled, denoise=True)
    arr = np.asarray(binarized)
    assert set(np.unique(arr).tolist()) == {0, 255}
    assert (arr == 0).sum() > 50  # ink preserved
    assert (arr == 255).sum() > 50  # background preserved

    # Empty OCR across all attempts -> quarantined with reason="empty_ticker_ocr" and cell_image_hash
    fake_empty = types.SimpleNamespace(image_to_string=lambda img, **kw: "   \n")
    res_empty = _ocr_ticker_cell_with_retry(fake_empty, noisy, {"FUEVN50G", "OGC"})
    assert res_empty.ticker is None
    assert res_empty.status == "quarantined"
    assert res_empty.quarantine_reason == "empty_ticker_ocr"
    assert res_empty.cell_image_hash == hash_cell_image(noisy)

    # Zero-quarantine fetch_hose_notices still writes header-only quarantine.csv for artifact upload
    bronze_dir = tmp_path / "bronze"
    empty_payload = {"data": {"list": [], "paging": {"totalPages": 1}}}

    class EmptySession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def get(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> MagicMock:
            return _mock_response(200, json_data=empty_payload)

    fetch_hose_notices(
        since=date(2026, 1, 1),
        until=date(2026, 1, 31),
        include_full_lists=False,
        bronze_dir=bronze_dir,
        session=EmptySession(),
        sleep=lambda _: None,
    )
    q_csv = bronze_dir / "quarantine.csv"
    assert q_csv.exists()
    q_df = pd.read_csv(q_csv, dtype=str)
    assert list(q_df.columns) == QUARANTINE_COLUMNS
    assert len(q_df) == 0
