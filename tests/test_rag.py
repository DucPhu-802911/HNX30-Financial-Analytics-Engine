"""RAG + ReAct agent: chunking, BM25, committed index, offline retrieval quality, agent grounding, API."""
from __future__ import annotations

import json
import re
from pathlib import Path
import sys
from typing import Any, Dict, List

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from rag.bm25 import BM25, fold, tokenize  # noqa: E402
from rag.chunking import MAX_CHARS, chunk_legal  # noqa: E402
from rag.corpus import REGULATIONS, extract_html, load_sources, load_text  # noqa: E402
from rag.evaluation import QUERY_VECTORS_FILE, evaluate, is_relevant, load_questions  # noqa: E402
from rag.index import RagIndex, build_chunks, corpus_hash, load_index  # noqa: E402
from rag.retriever import HybridRetriever  # noqa: E402
from rag.tokens import estimate_tokens, pack_by_budget  # noqa: E402
from rag.tools import ToolBox  # noqa: E402

LEGAL = """QUYẾT ĐỊNH
Điều 1. Ban hành kèm theo Quyết định này Quy chế hướng dẫn.
Điều 2. Quyết định này có hiệu lực từ ngày 01/4/2017.
Điều 3. Các đơn vị chịu trách nhiệm thi hành.
QUY CHẾ HƯỚNG DẪN GIAO DỊCH KÝ QUỸ
Chương I
QUY ĐỊNH CHUNG
Điều 1. Phạm vi điều chỉnh
Quy chế này hướng dẫn giao dịch ký quỹ.
Điều 2. Hạn mức cho vay
1. Tổng dư nợ cho vay không vượt quá 200% vốn chủ sở hữu, theo quy định tại
Điều 9. của Luật (dòng dẫn chiếu, không phải tiêu đề).
2. Dư nợ cho một khách hàng không vượt quá 3% vốn chủ sở hữu.
"""


# --------------------------------------------------------------------------- chunking
def test_legal_chunking_parts_restart_and_references() -> None:
    chunks = chunk_legal("demo", "87/QĐ-UBCK", LEGAL, "87/QĐ-UBCK")
    cites = [c.citation for c in chunks]
    assert "87/QĐ-UBCK, Quyết định, Điều 1" in cites
    assert "87/QĐ-UBCK, Quy chế, Điều 1" in cites
    assert "87/QĐ-UBCK, Quy chế, Điều 2" in cites
    assert not any("Điều 9" in c for c in cites), "an in-text reference must not open a fake article"
    art2 = next(c for c in chunks if c.citation == "87/QĐ-UBCK, Quy chế, Điều 2")
    assert art2.text.startswith("87/QĐ-UBCK — Quy chế, Điều 2. Hạn mức cho vay")  # self-contained header
    assert "200%" in art2.text and "3%" in art2.text


def test_corpus_chunks_are_unique_bounded_and_cited() -> None:
    chunks = build_chunks()
    ids = [c.chunk_id for c in chunks]
    assert len(ids) == len(set(ids)) and len(chunks) > 300
    assert max(len(c.text) for c in chunks) <= MAX_CHARS + 200
    assert all(c.citation for c in chunks)
    docs = {c.doc_id for c in chunks}
    assert {"luat_ck_2019", "tt120_2020", "qd87_2017_ubck", "qd352_2021_hose", "hnx_quy_dinh_gd_2025"} <= docs
    by_id = {c.chunk_id: c for c in chunks}
    assert by_id["qd87_2017_ubck:p1:Điều 9"].citation == "87/QĐ-UBCK, Quy chế, Điều 9"
    assert by_id["qd87_2017_ubck:p1:Điều 9"].article_title == "Hạn mức cho vay giao dịch ký quỹ"


def test_sources_carry_url_access_date_and_status() -> None:
    sources = json.loads((REPO_ROOT / "data" / "rag" / "sources.json").read_text(encoding="utf-8"))
    regs = [s for s in sources if s["kind"] == "regulation"]
    assert len(regs) >= 7
    for s in regs:
        assert s["url"].startswith("https://") and s["accessed"] and s["status_note"]


def test_margin_regulation_amendments_and_disclosure_chunks() -> None:
    expected_numbers = {
        "qd1205_2017_ubck": "1205/QĐ-UBCK",
        "tt96_2020": "96/2020/TT-BTC",
        "tt68_2024": "68/2024/TT-BTC",
    }
    expected = set(expected_numbers)
    reg_by_id = {s.doc_id: s for s in REGULATIONS}
    assert expected <= set(reg_by_id)
    for doc_id, doc_number in expected_numbers.items():
        src = reg_by_id[doc_id]
        assert src.doc_number == doc_number
        assert src.url.startswith("https://") and src.accessed and src.status_note

    sources = load_sources()
    assert expected <= set(sources)
    for doc_id, doc_number in expected_numbers.items():
        meta = sources[doc_id]
        assert meta["kind"] == "regulation"
        assert meta["doc_number"] == doc_number
        assert meta["url"].startswith("https://") and meta["accessed"] and meta["status_note"]

    chunks = build_chunks()
    chunk_ids = [c.chunk_id for c in chunks]
    docs_present = {c.doc_id for c in chunks}
    assert expected <= docs_present
    for doc_id in expected:
        assert any(c.doc_id == doc_id for c in chunks)

    bm25_retriever = HybridRetriever(RagIndex([c.to_dict() for c in chunks], None, {}, sources))
    tax_hits = bm25_retriever.search("vi phạm pháp luật về thuế 1205/QĐ-UBCK", k=5, mode="bm25")["hits"]
    assert any(h.chunk["doc_id"] == "qd1205_2017_ubck" for h in tax_hits)

    disc_hits = bm25_retriever.search("chậm công bố thông tin báo cáo tài chính", k=5, mode="bm25")["hits"]
    assert any(h.chunk["doc_id"] == "tt96_2020" for h in disc_hits)

    prefund_hits = bm25_retriever.search(
        "không yêu cầu có đủ tiền khi đặt lệnh 68/2024/TT-BTC", k=5, mode="bm25"
    )["hits"]
    assert any(h.chunk["doc_id"] == "tt68_2024" for h in prefund_hits)

    questions = load_questions()
    covered_docs = {
        ref.split(":", 1)[0]
        for q in questions
        for ref in q["relevant"]  # type: ignore[union-attr]
    }
    assert expected <= covered_docs
    for q in questions:
        for ref in q["relevant"]:  # type: ignore[union-attr]
            if ref.split(":", 1)[0] in expected:
                assert any(is_relevant(cid, [ref]) for cid in chunk_ids), f"unmatched eval label {ref}"

    bm25_report = evaluate(bm25_retriever, questions, None)
    assert bm25_report["modes"]["bm25"]["hit@5"] >= 0.60


def test_extract_html_strips_ui_noise_and_unwraps_inline(tmp_path: Path) -> None:
    html = """<html><body>
    <div class="doc-body">
      <div class="bg-theo-doi">Theo dõi văn bản</div>
      <button>Tải về</button>
      <p><b>Điều 1.</b> Sửa đổi <span>khoản 5</span> Điều 3.</p>
      <p><strong>Điều 2.</strong> Hiệu lực thi hành.</p>
    </div></body></html>"""
    p = tmp_path / "sample.html"
    p.write_text(html, encoding="utf-8")
    extracted = extract_html(p)
    assert "Điều 1. Sửa đổi khoản 5 Điều 3." in extracted
    assert "Điều 2. Hiệu lực thi hành." in extracted
    assert "Theo dõi văn bản" not in extracted
    assert "Tải về" not in extracted


def test_amending_article_chunking_preserves_nested_context_and_clause_citations() -> None:
    chunks = build_chunks()
    tt68 = [c for c in chunks if c.doc_id == "tt68_2024"]
    assert tt68

    # Điều 3 of 68/2024/TT-BTC only has clauses 1..3; inserted clause 10 of Điều 16 TT121 must NOT be cited as Điều 3, khoản 10.
    assert not any(c.citation == "68/2024/TT-BTC, Điều 3, khoản 10" for c in tt68)
    limit_chunks = [c for c in tt68 if "2 lần vốn chủ sở hữu" in c.text]
    assert len(limit_chunks) == 1
    limit_chunk = limit_chunks[0]
    assert limit_chunk.citation == "68/2024/TT-BTC, Điều 3, khoản 2"
    assert "2. Bổ sung khoản 9, khoản 10 vào sau khoản 8 Điều 16 như sau:" in limit_chunk.text
    assert "10. Công ty chứng khoán phải xác định hạn mức" in limit_chunk.text

    # Inserted Điều 9a (Điều 1, khoản 2) continuation chunks must keep the amending clause and Điều 9a header.
    art1_k2 = [c for c in tt68 if c.article == "Điều 1" and c.clauses == "khoản 2"]
    assert len(art1_k2) >= 2
    for c in art1_k2:
        assert "2. Bổ sung Điều 9a vào sau Điều 9 như sau:" in c.text
        assert "Điều 9a." in c.text

    # No fake high clause numbers leaked from quoted articles or annexes in 68/2024/TT-BTC.
    max_clause_by_art = {"Điều 1": 2, "Điều 2": 2, "Điều 3": 3, "Điều 4": 5, "Điều 5": 3}
    for c in tt68:
        if c.article in max_clause_by_art and c.clauses:
            nums = [int(tok) for tok in c.clauses.replace("khoản ", "").split("–") if tok.isdigit()]
            assert all(1 <= n <= max_clause_by_art[c.article] for n in nums), f"bad citation {c.citation}"

    bm25_retriever = HybridRetriever(RagIndex([c.to_dict() for c in chunks], None, {}, load_sources()))
    hits = bm25_retriever.search(
        "hạn mức nhận lệnh mua cổ phiếu không yêu cầu có đủ tiền 2 lần vốn chủ sở hữu",
        k=3,
        mode="bm25",
    )["hits"]
    assert any(h.chunk["citation"] == "68/2024/TT-BTC, Điều 3, khoản 2" for h in hits)
    assert not any(h.chunk["citation"] == "68/2024/TT-BTC, Điều 3, khoản 10" for h in hits)


def test_original_regulation_snapshots_exclude_later_editorial_amendment_notes(tmp_path: Path) -> None:
    html = """<html><body>
    <div class="doc-body">
      <p>Điều 1. Phạm vi điều chỉnh.</p>
      <p>Điều 2. Nghĩa vụ công bố thông tin.</p>
      <p>Bổ sung</p>
      <p>Khoản 8 Điều 25 được bổ sung bởi khoản 2 Điều 4 Thông tư số 68/2024/TT-BTC. Tuy nhiên, khoản 2 Điều 4 bị bãi bỏ bởi điểm a khoản 3 Điều 3 Thông tư số 18/2025/TT-BTC</p>
      <p>Điều 3. Hiệu lực thi hành.</p>
      <p>Phụ lục XVII được bổ sung bởi Phụ lục XVII ban hành kèm theo Thông tư 68/2024/TT-BTC theo quy định tại khoản 5 Điều 4.</p>
    </div></body></html>"""
    p = tmp_path / "tt96_sample.html"
    p.write_text(html, encoding="utf-8")
    extracted = extract_html(p)
    assert "18/2025/TT-BTC" not in extracted
    assert "68/2024/TT-BTC" not in extracted
    assert "\nBổ sung\n" not in f"\n{extracted}\n"
    assert "Điều 2. Nghĩa vụ công bố thông tin." in extracted

    # Committed original snapshot of 96/2020/TT-BTC (2020-11-16) must not carry 2024/2025/2026 editorial commentary.
    tt96_text = load_text("tt96_2020")
    for forbidden in (
        "18/2025/TT-BTC",
        "08/2026/TT-BTC",
        "Phụ lục XVII được bổ sung bởi",
        "Phụ lục XVIII được bổ sung bởi",
        "Khoản 8 Điều 25 được bổ sung bởi",
        "Điểm a Khoản 1 Điều 33 được sửa đổi, bổ sung bởi",
        "Khoản 8 Điều 33 được bổ sung bởi",
    ):
        assert forbidden not in tt96_text, f"editorial note leaked into tt96_2020.txt: {forbidden}"
    assert not any(line.strip() == "Bổ sung" for line in tt96_text.splitlines())


def test_eval_rag_preserves_live_agent_evaluation_section(tmp_path: Path) -> None:
    from scripts.eval_rag import write_report_markdown

    report_path = tmp_path / "rag_eval_report.md"
    live_tail = (
        "## Live agent evaluation (Gemini, free tier)\n\n"
        "10 questions mixing data tools and regulation search.\n\n"
        "| Metric | Value |\n|---|---:|\n"
        "| Numeric-guard pass rate (final answers) | 100% |\n"
    )
    report_path.write_text("# RAG Retrieval Evaluation\n\nOld body\n\n" + live_tail, encoding="utf-8")
    write_report_markdown(report_path, "# RAG Retrieval Evaluation\n\nNew retrieval table\n")
    updated = report_path.read_text(encoding="utf-8")
    assert "New retrieval table" in updated
    assert "Old body" not in updated
    assert "## Live agent evaluation (Gemini, free tier)" in updated
    assert "| Numeric-guard pass rate (final answers) | 100% |" in updated

    committed = (REPO_ROOT / "docs" / "rag_eval_report.md").read_text(encoding="utf-8")
    assert "## Live agent evaluation (Gemini, free tier)" in committed
    assert "Numeric-guard pass rate (final answers)" in committed
    assert "Tool-selection accuracy" in committed
    assert "Citation rate when a regulation was needed" in committed


# --------------------------------------------------------------------------- BM25 / tokens
def test_bm25_folds_diacritics_and_uses_bigrams() -> None:
    assert fold("Ký quỹ Đầu tư") == "ky quy dau tu"
    assert "ky_quy" in tokenize("giao dịch ký quỹ")
    bm = BM25(["Giao dịch ký quỹ chứng khoán", "Biên độ dao động giá", "Thời gian giao dịch"])
    assert bm.top("ky quy", 1)[0][0] == 0
    assert bm.top("biên độ giá", 1)[0][0] == 1


def test_token_estimate_matches_gemini_calibration() -> None:
    sentence = "Giao dịch ký quỹ là giao dịch mua chứng khoán có sử dụng tiền vay của công ty chứng khoán."
    assert 20 <= estimate_tokens(sentence) <= 30  # Gemini countTokens returned 24 for this sentence
    kept, used = pack_by_budget(["a", "b", "c"], ["x" * 400, "y" * 4000, "z" * 400], budget_tokens=250)
    assert kept == ["a", "c"] and used <= 250


# --------------------------------------------------------------------------- committed index + offline eval
def test_committed_index_matches_corpus() -> None:
    index = load_index()
    chunks = build_chunks()
    assert index.manifest["corpus_hash"] == corpus_hash(chunks), "run scripts/build_rag_index.py"
    assert index.has_vectors and index.vectors.shape == (len(chunks), index.manifest["dim"])
    norms = np.linalg.norm(index.vectors, axis=1)
    assert np.allclose(norms, 1.0, atol=1e-2)


@pytest.fixture(scope="module")
def retriever() -> HybridRetriever:
    return HybridRetriever(load_index())


def test_offline_retrieval_quality(retriever: HybridRetriever) -> None:
    questions = load_questions()
    assert len(questions) >= 30
    qv = np.load(QUERY_VECTORS_FILE).astype(np.float32)
    report = evaluate(retriever, questions, qv)
    modes = report["modes"]
    # Guard rails at the measured level minus a margin (docs/rag_eval_report.md: vector 100% hit@5, MRR 0.93).
    assert modes["vector"]["hit@5"] >= 0.90 and modes["vector"]["mrr@10"] >= 0.80
    assert modes["hybrid"]["hit@5"] >= modes["bm25"]["hit@5"]  # fusion never worse than lexical alone
    assert modes["bm25"]["hit@5"] >= 0.60


def test_relevance_matches_whole_article() -> None:
    assert is_relevant("qd87_2017_ubck:p1:Điều 9", ["qd87_2017_ubck:p1:Điều 9"])
    assert is_relevant("tt120_2020:Điều 9:1–3", ["tt120_2020:Điều 9"])
    assert not is_relevant("tt120_2020:Điều 10", ["tt120_2020:Điều 1"])


# --------------------------------------------------------------------------- agent (scripted LLM, no network)
BUNDLE = json.loads((REPO_ROOT / "web" / "public" / "data" / "dashboard_bundle.json").read_text(encoding="utf-8"))


class ScriptedLLM:
    """Plays back model turns; records what the agent sent."""

    def __init__(self, turns: List[List[Dict[str, Any]]]) -> None:
        self.turns, self.calls = list(turns), []

    def generate(self, contents, tools, system, allow_tools=True):
        self.calls.append({"contents": json.loads(json.dumps(contents)), "allow_tools": allow_tools})
        parts = self.turns.pop(0) if self.turns else [{"text": ""}]
        return {"parts": parts, "model": "scripted", "usage": {"totalTokenCount": 10}, "latency_ms": 1.0}


def _box(retriever: HybridRetriever) -> ToolBox:
    return ToolBox(lambda: BUNDLE, lambda: [], {"HOSE": 0.07, "HNX": 0.10}, retriever)


def test_agent_cites_regulation_and_passes_guard(retriever: HybridRetriever) -> None:
    from rag.agent import run_agent

    llm = ScriptedLLM([
        [{"functionCall": {"name": "search_regulations", "args": {"query": "hạn mức cho vay giao dịch ký quỹ"}}}],
        [{"text": "Theo Quyết định 87/QĐ-UBCK, Quy chế, Điều 9 [1], công ty chứng khoán phải tuân thủ hạn mức cho vay ký quỹ."}],
    ])
    out = run_agent("Hạn mức cho vay ký quỹ là gì?", _box(retriever), llm)
    assert out["source"] == "gemini_agent" and out["guard"]["passed"]
    assert out["steps"][0]["tool"] == "search_regulations" and out["steps"][0]["ok"]
    assert out["citations"] and out["citations"][0]["ref"] == 1
    assert any("87/QĐ-UBCK" in c["citation"] for c in out["citations"])
    # the tool result really went back to the model as a functionResponse
    assert "functionResponse" in json.dumps(llm.calls[1]["contents"], ensure_ascii=False)


def test_agent_uses_data_tool_numbers(retriever: HybridRetriever) -> None:
    from rag.agent import run_agent

    top = sorted(BUNDLE["scorecard"], key=lambda r: -r["risk_score"])[0]
    llm = ScriptedLLM([
        [{"functionCall": {"name": "get_scorecard", "args": {"ticker": top["ticker"]}}}],
        [{"text": f"{top['ticker']} có điểm rủi ro {top['risk_score']}, hạng {top['risk_tier']}."}],
    ])
    out = run_agent(f"Điểm rủi ro của {top['ticker']}?", _box(retriever), llm)
    assert out["guard"]["passed"] and out["source"] == "gemini_agent"


def test_agent_repairs_or_replaces_fabricated_numbers(retriever: HybridRetriever) -> None:
    from rag.agent import run_agent

    top = sorted(BUNDLE["scorecard"], key=lambda r: -r["risk_score"])[0]
    fabricated = [
        [{"functionCall": {"name": "get_scorecard", "args": {"ticker": top["ticker"]}}}],
        [{"text": f"{top['ticker']} có điểm rủi ro 99.99 và sẽ giảm 42.42% tuần tới."}],
    ]
    # 1) repair turn succeeds
    llm = ScriptedLLM(fabricated + [[{"text": f"{top['ticker']} có điểm rủi ro {top['risk_score']}."}]])
    out = run_agent("?", _box(retriever), llm)
    assert out["guard"]["passed"] and out["guard"]["repaired"] and "99.99" not in out["answer"]
    assert llm.calls[-1]["allow_tools"] is False
    # 2) repair still fabricates -> deterministic fallback, never the invented number
    llm = ScriptedLLM(fabricated + [[{"text": "Vẫn là 99.99."}]])
    out = run_agent("?", _box(retriever), llm)
    assert out["source"] == "guard_fallback" and "99.99" not in out["answer"]


def test_agent_stops_tool_use_at_step_limit(retriever: HybridRetriever) -> None:
    from rag.agent import run_agent

    loop = [[{"functionCall": {"name": "top_risk", "args": {"n": 3}}}]] * 10
    llm = ScriptedLLM(loop)
    out = run_agent("loop", _box(retriever), llm, max_steps=3)
    assert len(out["steps"]) == 2 and llm.calls[-1]["allow_tools"] is False


# --------------------------------------------------------------------------- API
def test_api_rag_search_and_agent_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    import api.main as api_main

    monkeypatch.setattr(api_main, "get_gemini_api_key", lambda: "")
    api_main._rag_state.clear()
    client = TestClient(api_main.app)
    r = client.get("/api/rag/search", params={"q": "biên độ dao động giá HNX", "k": 3, "mode": "hybrid"})
    assert r.status_code == 200
    body = r.json()
    assert body["mode_used"].startswith("bm25") and len(body["hits"]) == 3
    assert body["hits"][0]["url"].startswith("https://") and body["hits"][0]["citation"]
    assert client.post("/api/ai/agent", json={"question": "Biên độ HOSE?"}).status_code == 503
    assert client.get("/api/rag/search", params={"q": "x"}).status_code == 422
    api_main._rag_state.clear()


def test_numbers_after_newlines_in_passages_are_allowed() -> None:
    """Regression: '...vượt quá\n200%' inside a tool result must allow 200 (json.dumps turned it into 'n200')."""
    from brief.llm_summary import verify_numeric_grounding
    from rag.agent import _numbers_from

    result = {"passages": [{"text": "không được vượt quá\n200% vốn chủ sở hữu", "ref": 1}], "score": 81.5, "ok": True}
    allowed = _numbers_from(result)
    assert "200" in allowed and "81.5" in allowed
    assert verify_numeric_grounding("Không vượt quá 200% vốn chủ sở hữu [1].", allowed)[0]


def test_llm_client_pins_model_and_waits_out_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the first answer the model is pinned; a mid-run 429 is retried on the SAME model, never switched."""
    import rag.llm as llm_mod

    calls: List[str] = []

    class Resp:
        def __init__(self, code: int, payload: Dict[str, Any]) -> None:
            self.status_code, self._p, self.text = code, payload, json.dumps(payload)

        def json(self) -> Dict[str, Any]:
            return self._p

    script = [
        Resp(200, {"candidates": [{"content": {"parts": [{"text": "a"}]}}]}),
        Resp(429, {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "0.01s"}]}}),
        Resp(200, {"candidates": [{"content": {"parts": [{"text": "b"}]}}]}),
    ]

    def fake_post(url: str, **kw: Any) -> Resp:
        calls.append(url.split("/models/")[1].split(":")[0])
        return script.pop(0)

    monkeypatch.setattr(llm_mod.requests, "post", fake_post)
    model = llm_mod.GeminiChatModel("k", timeout=5.0, total_budget_s=30.0)
    model.start_budget()
    assert model.generate([], None, "s")["parts"][0]["text"] == "a"
    assert model.generate([], None, "s")["parts"][0]["text"] == "b"
    assert len(set(calls)) == 1, f"model switched mid-run: {calls}"


def test_search_regulations_returns_whole_passages_within_budget() -> None:
    """Long passages must not be cut at a fixed character count (filing deadlines sit at the end)."""
    index = load_index()
    longest = max(index.chunks, key=lambda c: len(c["text"]))
    assert len(longest["text"]) > 1400
    retriever = HybridRetriever(index, embed_query=None)
    box = _box(retriever)
    out = box.search_regulations(longest["text"][:200], k=4)
    by_text = {p["text"] for p in out["passages"]}
    chunk_texts = {c["text"] for c in index.chunks}
    assert by_text and by_text <= chunk_texts  # every passage is a complete chunk
    assert out["context_tokens"] <= 2500


def test_annexes_are_cited_as_annexes_not_as_preceding_articles() -> None:
    """TT96 Phụ lục I used to be cited as Điều 41 and TT68 Phụ lục XVIII as Điều 5, khoản 3."""
    chunks = build_chunks()
    get = lambda c, k: c[k] if isinstance(c, dict) else getattr(c, k)  # noqa: E731
    for c in chunks:
        if get(c, "article"):
            body = get(c, "text").split("\n", 1)[-1]
            heading = re.compile(r"^\s*(?:Phụ lục\s+[IVXLCDM\d]+\s*$|Nơi nhận:)")
            assert not any(heading.match(line) for line in body.splitlines()), get(c, "chunk_id")
    annex = [c for c in chunks if ":annex:" in get(c, "chunk_id")]
    cites = {get(c, "citation") for c in annex}
    assert "96/2020/TT-BTC, Phụ lục I" in cites
    assert any(ci.startswith("68/2024/TT-BTC, Phụ lục XVIII") for ci in cites)
    assert all(get(c, "article") is None for c in annex)


def test_q32_requires_the_amending_decision_not_the_superseded_wording() -> None:
    q32 = next(q for q in load_questions() if q["id"] == "q32")
    assert is_relevant("qd1205_2017_ubck:Điều 1", q32["relevant"])
    assert not is_relevant("qd87_2017_ubck:p1:Điều 3", q32["relevant"])


def test_numbered_annexes_and_in_annex_recipients_are_kept() -> None:
    """QĐ87 'Phụ lục số 1/2' were cited as Điều 17; TT68 Phụ lục XVIII lost its recipient/signature block."""
    chunks = build_chunks()
    qd87 = [c for c in chunks if c.doc_id == "qd87_2017_ubck"]
    cites = {c.citation for c in qd87}
    assert {"87/QĐ-UBCK, Phụ lục 1", "87/QĐ-UBCK, Phụ lục 2"} <= cites
    art17 = [c for c in qd87 if c.article and c.article.endswith("Điều 17")]
    assert art17 and all("Mẫu báo cáo" not in c.text for c in art17)
    # The in-text reference "Phụ lục số 01 của Quy chế này." stays inside its article.
    assert any("Phụ lục số 01 của Quy chế này" in c.text and c.article for c in qd87)
    xviii = " ".join(c.text for c in chunks if c.doc_id == "tt68_2024" and "Phụ_lục_XVIII" in c.chunk_id)
    assert "Nơi nhận:" in xviii and "XÁC NHẬN CỦA ĐẠI DIỆN THEO PHÁP LUẬT" in xviii


def test_long_clause_continuations_repeat_the_lead_in() -> None:
    """TT96 Điều 11 khoản 1: every chunk of the event list keeps the 24-hour deadline."""
    parts = [c for c in build_chunks() if c.doc_id == "tt96_2020" and c.article == "Điều 11"
             and (c.clauses or "").startswith("khoản 1")]
    assert len(parts) >= 2
    assert all("trong thời hạn 24 giờ" in c.text for c in parts)


def test_chapter_title_on_next_line_is_not_appended_to_previous_article() -> None:
    chunks = build_chunks()
    luat = [c for c in chunks if c.doc_id == "luat_ck_2019"]
    assert any(c.chapter == "Chương II CHÀO BÁN CHỨNG KHOÁN" for c in luat)
    assert not any(c.text.rstrip().endswith("CHÀO BÁN CHỨNG KHOÁN") for c in luat if c.article)


def test_merged_small_clause_widens_the_cited_range() -> None:
    art2 = [c for c in build_chunks() if c.doc_id == "qd87_2017_ubck" and (c.article or "").endswith("Quy chế, Điều 2")]
    with13 = [c for c in art2 if "13. Sở giao dịch chứng khoán" in c.text]
    assert with13 and all(c.citation.endswith("khoản 1–13") or c.citation.endswith("khoản 13") for c in with13)


def test_bare_clause_numbers_keep_term_and_definition_together() -> None:
    art4 = [c for c in build_chunks() if c.doc_id == "luat_ck_2019" and c.article == "Điều 4"]
    for term in ("30.\nTự doanh chứng khoán\nlà việc", "40.\nQuỹ đóng\nlà quỹ"):
        assert any(term in c.text for c in art4), term


def test_long_chapter_title_and_long_lead_in_are_kept() -> None:
    chunks = build_chunks()
    tt96 = [c for c in chunks if c.doc_id == "tt96_2020"]
    art18 = [c for c in tt96 if c.article == "Điều 18"]
    assert art18 and not any("TỔ CHỨC PHÁT HÀNH TRÁI PHIẾU DOANH NGHIỆP RA CÔNG CHÚNG" in c.text for c in art18)
    assert all((c.chapter or "").startswith("Chương IV CÔNG BỐ THÔNG TIN CỦA TỔ CHỨC PHÁT HÀNH TRÁI PHIẾU")
               for c in tt96 if c.article in ("Điều 19", "Điều 20", "Điều 21"))
    k1 = [c for c in tt96 if c.article == "Điều 33" and (c.clauses or "").startswith("khoản 1")]
    assert len(k1) >= 2 and all("50 triệu" in c.text for c in k1)
    assert max(len(c.text) for c in chunks) <= MAX_CHARS + 200


def test_lettered_item_keeps_its_exception_together() -> None:
    k1 = [c for c in build_chunks() if c.doc_id == "tt96_2020" and c.article == "Điều 33"
          and (c.clauses or "").startswith("khoản 1")]
    with_exc = [c for c in k1 if "ngoại trừ trường hợp" in c.text]
    assert with_exc
    for c in with_exc:
        before = c.text.split("ngoại trừ trường hợp", 1)[0]
        assert "chỉ được đăng ký, thực hiện giao dịch tiếp theo" in before, c.chunk_id


def test_annex_with_restarting_articles_is_cited_as_annex_articles() -> None:
    lines = ["Điều 1. Phạm vi", "Nội dung điều một của quyết định ban hành.",
             "Điều 2. Hiệu lực", "Quyết định có hiệu lực kể từ ngày ký.",
             "PHỤ LỤC I", "Điều 1. Đối tượng áp dụng", "Quy định áp dụng cho công ty chứng khoán thành viên.",
             "Điều 2. Nguyên tắc", "Tuân thủ quy định pháp luật về chứng khoán."]
    chunks = chunk_legal("demo", "1/QĐ-DEMO", "\n".join(lines), "1/QĐ-DEMO")
    cites = [c.citation for c in chunks]
    assert "1/QĐ-DEMO, Phụ lục I, Điều 1" in cites and "1/QĐ-DEMO, Phụ lục I, Điều 2" in cites
    # A form annex without articles stays an annex chunk.
    form = chunk_legal("demo2", "2/QĐ-DEMO", "\n".join(lines[:4] + ["Phụ lục II", "Mẫu báo cáo", "Tên công ty: ..."]),
                       "2/QĐ-DEMO")
    assert any(c.citation == "2/QĐ-DEMO, Phụ lục II" for c in form)


def test_wrapped_chapter_title_lines_join_the_chapter() -> None:
    q = [c for c in build_chunks() if c.doc_id == "qd352_2021_hose"]
    art26 = [c for c in q if (c.article or "").endswith("Điều 26")]
    art27 = [c for c in q if (c.article or "").endswith("Điều 27")]
    assert art26 and not any("YẾT ĐỐI VỚI CÁC CHỨNG KHOÁN NIÊM YẾT" in c.text for c in art26)
    assert art27 and all((c.chapter or "").endswith("HỦY BỎ NIÊM YẾT ĐỐI VỚI CÁC CHỨNG KHOÁN NIÊM YẾT") for c in art27)


def test_wrapped_annex_reference_is_not_an_annex_heading() -> None:
    lines = ["Điều 1. Phạm vi", "Doanh nghiệp lập báo cáo theo mẫu tại",
             "Phụ lục I ban hành kèm theo Thông tư này.",
             "Điều 2. Đối tượng", "Công ty chứng khoán thành viên.", "Điều 3. Hiệu lực", "Thông tư có hiệu lực."]
    cites = [c.citation for c in chunk_legal("w", "9/TT-DEMO", "\n".join(lines), "9/TT-DEMO")]
    assert "9/TT-DEMO, Điều 2" in cites and "9/TT-DEMO, Điều 3" in cites
    assert not any("Phụ lục" in c for c in cites)


def test_consecutive_form_and_article_annexes_get_their_own_labels() -> None:
    lines = ["Điều 1. Phạm vi", "Nội dung quyết định ban hành.", "Điều 2. Hiệu lực", "Có hiệu lực kể từ ngày ký.",
             "Phụ lục I", "Mẫu báo cáo", "Tên công ty: ...",
             "PHỤ LỤC II", "Điều 1. Đối tượng áp dụng", "Công ty chứng khoán thành viên của Sở."]
    cites = [c.citation for c in chunk_legal("d", "3/QĐ-DEMO", "\n".join(lines), "3/QĐ-DEMO")]
    assert "3/QĐ-DEMO, Phụ lục I" in cites
    assert "3/QĐ-DEMO, Phụ lục II, Điều 1" in cites and "3/QĐ-DEMO, Phụ lục I, Điều 1" not in cites


def test_attached_regulation_keeps_its_first_chapter_after_distribution_block() -> None:
    chunks = build_chunks()
    for doc in ("qd87_2017_ubck", "qd352_2021_hose"):
        first = [c for c in chunks if c.doc_id == doc and re.match(rf"{doc}:p1:Điều 1(?::|$)", c.chunk_id)]
        assert first and all((c.chapter or "").startswith("Chương I QUY ĐỊNH CHUNG") for c in first), doc
    tt121 = [c for c in chunks if c.doc_id == "tt121_2020" and c.article == "Điều 26"]
    assert tt121 and tt121[0].chapter.startswith("Chương IV QUY ĐỊNH VỀ TÀI CHÍNH")
