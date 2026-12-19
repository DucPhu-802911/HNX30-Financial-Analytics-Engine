"""Run the offline retrieval evaluation and write docs/rag_eval_report.md (+ JSON).

Usage:
    python scripts/eval_rag.py            # uses cached query vectors (no network)
    python scripts/eval_rag.py --embed    # refresh data/rag/eval/query_vectors.npy (needs GEMINI_API_KEY)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy as np

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from rag.evaluation import EVAL_DIR, QUERY_VECTORS_FILE, evaluate, load_questions, render_markdown  # noqa: E402
from rag.index import load_index  # noqa: E402
from rag.retriever import HybridRetriever  # noqa: E402

REPORT_MD = _REPO / "docs" / "rag_eval_report.md"
REPORT_JSON = EVAL_DIR / "retrieval_report.json"
_PRESERVED_SECTION_MARKERS = (
    "\n## Live agent evaluation",
    "\n## Daily Risk Memo Evaluation",
)


def write_report_markdown(report_md: Path, retrieval_md: str) -> None:
    """Write the retrieval evaluation section while preserving any appended live-agent / memo sections."""
    tail = ""
    if report_md.exists():
        existing = report_md.read_text(encoding="utf-8")
        positions = [existing.find(marker) for marker in _PRESERVED_SECTION_MARKERS if marker in existing]
        if positions:
            tail = existing[min(positions):].lstrip("\n")
    content = retrieval_md.rstrip() + "\n"
    if tail:
        content += "\n" + tail.rstrip() + "\n"
    report_md.write_text(content, encoding="utf-8", newline="\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embed", action="store_true")
    args = parser.parse_args()
    questions = load_questions()
    if args.embed:
        from brief.llm_summary import get_gemini_api_key
        from rag.embeddings import GeminiEmbedder

        vecs = GeminiEmbedder(get_gemini_api_key()).embed_queries([str(q["question"]) for q in questions])
        np.save(QUERY_VECTORS_FILE, vecs.astype(np.float16))
    qv = np.load(QUERY_VECTORS_FILE).astype(np.float32) if QUERY_VECTORS_FILE.exists() else None
    if qv is not None and len(qv) != len(questions):
        raise SystemExit("query_vectors.npy is out of date with questions.jsonl: run with --embed")
    index = load_index()
    report = evaluate(HybridRetriever(index), questions, qv)
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    write_report_markdown(REPORT_MD, render_markdown(report, index.manifest))
    for mode, m in report["modes"].items():  # type: ignore[union-attr]
        print(f"{mode:7s} hit@1={m['hit@1']:.3f} hit@3={m['hit@3']:.3f} hit@5={m['hit@5']:.3f} mrr={m['mrr@10']:.3f}")


if __name__ == "__main__":
    main()
