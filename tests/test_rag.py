"""RAG + ReAct agent: chunking, BM25, committed index, offline retrieval quality, agent grounding, API."""
from __future__ import annotations

import json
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
from rag.corpus import REGULATIONS, extract_html, load_sources  # noqa: E402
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
