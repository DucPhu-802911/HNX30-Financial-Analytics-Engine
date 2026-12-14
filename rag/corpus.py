"""Document parsing for the regulation corpus: PDF (pypdf) and HTML (BeautifulSoup) -> clean text.

Only the build step (`scripts/build_rag_corpus.py`) needs pypdf / beautifulsoup4; the API and the tests
read the committed `data/rag/text/*.txt` files, so runtime dependencies stay small.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import unicodedata
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
RAG_DIR = REPO_ROOT / "data" / "rag"
TEXT_DIR = RAG_DIR / "text"
SOURCES_JSON = RAG_DIR / "sources.json"

_ARTICLE_LINE = re.compile(r"(?m)^\s*Điều\s+\d+[a-zđ]?\s*\.")
_EDITORIAL_BADGE_LINE = re.compile(r"(?m)^\s*(?:Bổ sung|Sửa đổi|Bãi bỏ|Hết hiệu lực|Thay thế)\s*$")
_EDITORIAL_AMENDMENT_NOTE = re.compile(
    r"(?im)^(?:Điều|Khoản|Điểm|Phụ lục)\b[^\n]*?\bđược\s+"
    r"(?:sửa đổi|bổ sung|thay thế|bãi bỏ)(?:\s*,\s*(?:sửa đổi|bổ sung|thay thế|bãi bỏ))?"
    r"\s+(?:lần\s+\d+\s+)?bởi\b[^\n]*$"
)


@dataclass
class SourceDoc:
    """One corpus document with everything a citation needs."""

    doc_id: str
    title: str
    doc_number: str
    issuer: str
    issued: str
    url: str
    accessed: str
    kind: str                      # "regulation" | "internal"
    raw_file: Optional[str] = None  # file name inside the raw download dir (regulations only)
    path: Optional[str] = None      # repo-relative path (internal markdown docs)
    status_note: str = ""
    extra: Dict[str, str] = field(default_factory=dict)


# Regulation sources downloaded on 2026-12-06. Texts are the ORIGINAL promulgated versions, not
# consolidated with later amendments; `status_note` says so and the agent repeats it when citing.
REGULATIONS: List[SourceDoc] = [
    SourceDoc(
        "luat_ck_2019", "Luật Chứng khoán", "54/2019/QH14", "Quốc hội", "2019-11-26",
        "https://luatminhkhue.vn/van-ban/luat-chung-khoan-nam-2019.aspx", "2026-12-06", "regulation",
        raw_file="luat_ck_2019_luatminhkhue.html",
        status_note="Hiệu lực từ 01/01/2021; đã được sửa đổi, bổ sung (Luật 56/2024/QH15, 142/2025/QH15). Bản gốc, chưa hợp nhất.",
    ),
    SourceDoc(
        "tt120_2020", "Thông tư quy định giao dịch cổ phiếu niêm yết, đăng ký giao dịch và chứng chỉ quỹ, trái phiếu doanh nghiệp, chứng quyền có bảo đảm niêm yết",
        "120/2020/TT-BTC", "Bộ Tài chính", "2020-12-31",
        "https://luatminhkhue.vn/van-ban/thong-tu-120-2020-tt-btc.aspx", "2026-12-06", "regulation",
        raw_file="tt120_luatminhkhue.html",
        status_note="Hiệu lực từ 15/02/2021; được sửa đổi bởi 68/2024/TT-BTC, 18/2025/TT-BTC, 08/2026/TT-BTC. Bản gốc, chưa hợp nhất.",
    ),
    SourceDoc(
        "tt121_2020", "Thông tư quy định về hoạt động của công ty chứng khoán", "121/2020/TT-BTC", "Bộ Tài chính",
        "2020-12-31", "https://luatminhkhue.vn/van-ban/thong-tu-121-2020-tt-btc.aspx", "2026-12-06", "regulation",
        raw_file="tt121_luatminhkhue.html",
        status_note="Hiệu lực từ 15/02/2021; có thể đã được sửa đổi, bổ sung. Bản gốc, chưa hợp nhất.",
    ),
    SourceDoc(
        "qd87_2017_ubck", "Quy chế hướng dẫn giao dịch ký quỹ chứng khoán", "87/QĐ-UBCK",
        "Ủy ban Chứng khoán Nhà nước", "2017-01-25",
        "https://mbs.com.vn/files/uploads/2025/04/qd-87_2017_ubck-vv-ban-hanh-quy-che-huong-dan-giao-dich-ky-quy-ck.pdf",
        "2026-12-06", "regulation", raw_file="qd87_2017_ubck_margin.pdf",
        status_note="Hiệu lực từ 01/04/2017; khoản 5 Điều 3 được sửa bởi Quyết định 1205/QĐ-UBCK (27/12/2017). Bản gốc do MBS đăng lại.",
    ),
    SourceDoc(
        "qd352_2021_hose", "Quy chế giao dịch chứng khoán tại Sở Giao dịch Chứng khoán TP.HCM", "352/QĐ-SGDHCM",
        "Sở Giao dịch Chứng khoán TP.HCM (HOSE)", "2021-06-30",
        "https://mbs.com.vn/files/uploads/2025/04/352_qd-sgdhcm_quy-che-giao-dich-ck-tai-hsx.pdf",
        "2026-12-06", "regulation", raw_file="qd352_hose_quy_che_gd.pdf",
        status_note="Quy chế giao dịch HOSE 2021; có thể đã được thay thế bởi quy chế mới của Sở Giao dịch Chứng khoán Việt Nam.",
    ),
    SourceDoc(
        "hose_quy_dinh_gd_2025", "Quy định giao dịch đăng website HOSE (kèm tờ trình 51/TTr-HTGD)", "51/TTr-HTGD",
        "Sở Giao dịch Chứng khoán TP.HCM (HOSE)", "2025-04-26",
        "https://static2.vietstock.vn/vietstock/2025/4/29/20250429_20250429___hose___quy_dinh_giao_dich_dang_website_hose.pdf",
        "2026-12-06", "regulation", raw_file="hose_quy_dinh_gd_2025.pdf",
        status_note="Tài liệu tóm tắt quy định giao dịch HOSE (04/2025), do Vietstock đăng lại.",
    ),
    SourceDoc(
        "hnx_quy_dinh_gd_2025", "Quy định giao dịch chứng khoán tại sàn HNX", "—",
        "Tổng hợp bởi Công ty Chứng khoán ASEAN (nguồn thứ cấp)", "2025-05",
        "https://www.aseansc.com.vn/wp-content/uploads/2025/05/Quy-dinh-giao-dich-chung-khoan-tai-san-HNX.pdf",
        "2026-12-06", "regulation", raw_file="hnx_quy_dinh_gd_2025_asean.pdf",
        status_note="Tài liệu tóm tắt của công ty chứng khoán (nguồn thứ cấp), không phải văn bản pháp quy gốc.",
    ),
    SourceDoc(
        "qd1205_2017_ubck", "Quyết định về việc sửa đổi Quy chế hướng dẫn giao dịch ký quỹ chứng khoán", "1205/QĐ-UBCK",
        "Ủy ban Chứng khoán Nhà nước", "2017-12-27",
        "https://luatvietnam.vn/chung-khoan/quyet-dinh-1205-qd-ubck-uy-ban-chung-khoan-nha-nuoc-119297-d1.html",
        "2026-12-15", "regulation", raw_file="qd1205_2017_ubck_luatvietnam.html",
        status_note="Hiệu lực từ 02/01/2018; sửa đổi khoản 5 Điều 3 Quy chế hướng dẫn giao dịch ký quỹ chứng khoán ban hành kèm theo Quyết định 87/QĐ-UBCK (trốn thuế, gian lận thuế, cưỡng chế thuế, khởi tố bị can). Bản gốc.",
    ),
    SourceDoc(
        "tt96_2020", "Thông tư hướng dẫn công bố thông tin trên thị trường chứng khoán", "96/2020/TT-BTC",
        "Bộ Tài chính", "2020-11-16",
        "https://luatvietnam.vn/tai-chinh/thong-tu-96-2020-tt-btc-huong-dan-cong-bo-thong-tin-tren-thi-truong-chung-khoan-195028-d1.html",
        "2026-12-15", "regulation", raw_file="tt96_luatvn.html",
        status_note="Hiệu lực từ 01/01/2021 (thay thế 155/2015/TT-BTC); được sửa đổi, bổ sung bởi 68/2024/TT-BTC. Bản gốc, chưa hợp nhất.",
    ),
    SourceDoc(
        "tt68_2024", "Thông tư sửa đổi, bổ sung một số điều của các Thông tư quy định về giao dịch chứng khoán trên hệ thống giao dịch chứng khoán; bù trừ và thanh toán giao dịch chứng khoán; hoạt động của công ty chứng khoán và công bố thông tin trên thị trường chứng khoán",
        "68/2024/TT-BTC", "Bộ Tài chính", "2024-09-18",
        "https://luatminhkhue.vn/van-ban/thong-tu-68-2024-tt-btc.aspx",
        "2026-12-15", "regulation", raw_file="tt68_2024_luatminhkhue.html",
        status_note="Hiệu lực từ 02/11/2024; sửa đổi, bổ sung 120/2020/TT-BTC, 119/2020/TT-BTC, 121/2020/TT-BTC và 96/2020/TT-BTC. Bản gốc.",
    ),
]

INTERNAL_DOCS: List[SourceDoc] = [
    SourceDoc("internal_validation_report", "Walk-Forward Validation Report", "docs/validation_report.md",
              "VN Market Risk Platform", "", "docs/validation_report.md", "", "internal", path="docs/validation_report.md",
              status_note="Tài liệu nội bộ, tạo tự động từ dữ liệu; bản chụp tại thời điểm dựng index (số liệu mới nhất lấy qua tool)."),
    SourceDoc("internal_data_dictionary", "Data Dictionary", "docs/data_dictionary.md", "VN Market Risk Platform", "",
              "docs/data_dictionary.md", "", "internal", path="docs/data_dictionary.md", status_note="Tài liệu nội bộ của dự án."),
    SourceDoc("internal_brd", "Business Requirements Document", "docs/brd.md", "VN Market Risk Platform", "",
              "docs/brd.md", "", "internal", path="docs/brd.md", status_note="Tài liệu nội bộ của dự án."),
    SourceDoc("internal_data_sources", "Data Sources & DQ Governance", "docs/data_sources.md", "VN Market Risk Platform",
              "", "docs/data_sources.md", "", "internal", path="docs/data_sources.md", status_note="Tài liệu nội bộ của dự án."),
]


def normalize_text(text: str) -> str:
    """NFC-normalise, drop control chars, fix PDF line artefacts, collapse blank runs."""
    text = unicodedata.normalize("NFC", text).replace(" ", " ").replace("\r", "")
    text = re.sub(r"[​‌‍﻿]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"(?m)^ +| +$", "", text)
    text = re.sub(r"(?m)^\s*(?:Trang\s+)?\d{1,3}\s*$\n?", "", text)  # bare page numbers
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return normalize_text("\n".join((page.extract_text() or "") for page in reader.pages))


def strip_editorial_notes(text: str) -> str:
    """Remove aggregator-injected post-promulgation amendment tooltips/badges from original legal snapshots."""
    text = _EDITORIAL_BADGE_LINE.sub("", text)
    text = _EDITORIAL_AMENDMENT_NOTE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_html(path: Path) -> str:
    """Pick the DOM block that contains the most `Điều N.` lines (the legal body), not the site chrome."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(path.read_bytes(), "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript", "iframe", "button"]):
        tag.decompose()
    for ui in soup.select(".bg-theo-doi"):
        ui.decompose()
    for inline in soup.find_all(["span", "a", "b", "strong", "i", "em", "u", "font", "sup", "sub"]):
        inline.unwrap()
    soup.smooth()
    best, best_n, best_len = None, -1, 0
    for el in soup.find_all(["div", "article", "section", "td"]):
        txt = el.get_text("\n")
        n = len(_ARTICLE_LINE.findall(txt))
        if n > best_n or (n == best_n and len(txt) < best_len):
            best, best_n, best_len = el, n, len(txt)
    if best is None or best_n <= 0:
        raise ValueError(f"No legal body (Điều N.) found in {path.name}")
    return strip_editorial_notes(normalize_text(best.get_text("\n")))


def extract_source(src: SourceDoc, raw_dir: Optional[Path]) -> str:
    if src.kind == "internal":
        return normalize_text((REPO_ROOT / str(src.path)).read_text(encoding="utf-8"))
    if raw_dir is None:
        raise ValueError("raw_dir is required to extract regulation documents")
    raw = raw_dir / str(src.raw_file)
    return extract_pdf(raw) if raw.suffix.lower() == ".pdf" else extract_html(raw)


def all_sources() -> List[SourceDoc]:
    return [*REGULATIONS, *INTERNAL_DOCS]


def write_sources_json(path: Path = SOURCES_JSON) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [{k: v for k, v in asdict(s).items() if k not in ("raw_file", "extra")} for s in all_sources()]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def load_sources(path: Path = SOURCES_JSON) -> Dict[str, Dict[str, str]]:
    return {d["doc_id"]: d for d in json.loads(path.read_text(encoding="utf-8"))}


def load_text(doc_id: str) -> str:
    """Committed text snapshot of a document.

    Internal docs are snapshotted too (validation_report.md is regenerated daily): the index is built from
    the snapshot, so its corpus hash stays stable and citations say which snapshot they come from. Live
    numbers reach the agent through tools, never through these documents.
    """
    return (TEXT_DIR / f"{doc_id}.txt").read_text(encoding="utf-8")
