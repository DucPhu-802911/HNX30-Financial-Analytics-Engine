"""Evaluate the daily risk memo on real historical trading days.

  python scripts/eval_memo.py                  # --offline (default): BM25 + deterministic template, no network
  python scripts/eval_memo.py --live           # Gemini drafting + guard + repair + fallback (needs GEMINI_API_KEY)
  python scripts/eval_memo.py --dry-run        # print metrics, write nothing (CI)
  python scripts/eval_memo.py --build-dataset  # (re)build data/rag/eval/memo_eval_days.jsonl from committed data

Writes data/rag/eval/memo_eval_report.json and the "Daily Risk Memo Evaluation" section of
docs/rag_eval_report.md from the real run only; other report sections are left untouched.
"""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import sys
import time

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from risk.desk.memo_eval import (  # noqa: E402
    MEMO_EVAL_DAYS_FILE,
    MEMO_EVAL_REPORT_FILE,
    build_eval_day_record,
    evaluate_memo_suite,
    load_memo_eval_days,
    pipeline_memo_inputs,
    render_memo_eval_markdown,
    update_report_markdown,
)

# Real trading days 2024-2026: quarterly official-list announcements and high-disclosure sessions.
EVAL_DAYS: tuple[tuple[str, str, str], ...] = (
    ("d1", "2024-01-05", "HNX quarterly non-marginable full list (Q1/2024); HOSE list announced 2024-01-03"),
    ("d2", "2024-04-03", "HOSE quarterly full list (Q2/2024) and 18 disclosure events"),
    ("d3", "2024-09-05", "21 disclosure events, HOSE intra-quarter addition"),
    ("d4", "2025-01-08", "HNX quarterly full list (Q1/2025)"),
    ("d5", "2025-04-03", "HOSE quarterly full list (Q2/2025) and 18 disclosure events"),
    ("d6", "2026-03-31", "27 disclosure events (annual report season)"),
)
# Regulations a margin memo should rest on: margin lending (QĐ 87 and its QĐ 1205 amendment, TT 121),
# listing/trading (TT 120) and disclosure (TT 96).
EXPECTED_REG_DOC_IDS = ("qd87_2017_ubck", "qd1205_2017_ubck", "tt120_2020", "tt121_2020", "tt96_2020")


def _build_dataset(path: Path) -> None:
    records = []
    for case_id, day, description in EVAL_DAYS:
        as_of = date.fromisoformat(day)
        inputs = pipeline_memo_inputs(as_of)
        records.append(build_eval_day_record(
            case_id, as_of, description, EXPECTED_REG_DOC_IDS,
            lists=inputs.lists, events=inputs.events, call_rows=inputs.call_rows,
        ))
        print(f"{day}: {records[-1]['expected_facts']}")
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8", newline="\n")
    print(f"wrote {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="BM25 + deterministic template (default)")
    mode.add_argument("--live", action="store_true", help="Gemini drafting (requires GEMINI_API_KEY)")
    parser.add_argument("--dry-run", action="store_true", help="print metrics without writing files")
    parser.add_argument("--limit", type=int, default=None, help="evaluate only the first N days")
    parser.add_argument("--build-dataset", action="store_true", help="rebuild memo_eval_days.jsonl and exit")
    args = parser.parse_args(argv)

    if args.build_dataset:
        _build_dataset(MEMO_EVAL_DAYS_FILE)
        return 0

    api_key = None
    if args.live:
        from brief.llm_summary import get_gemini_api_key

        api_key = (get_gemini_api_key() or "").strip()
        if not api_key:
            print("--live needs GEMINI_API_KEY; no live numbers were produced.", file=sys.stderr)
            return 2

    cases = load_memo_eval_days()
    if args.limit:
        cases = cases[: args.limit]
    report = evaluate_memo_suite(cases, use_llm=bool(args.live), api_key=api_key)
    report["run_at"] = time.strftime("%Y-%m-%d %H:%M")
    if not args.live:
        report["note"] = (
            "Offline mode only: the Gemini drafting path is off by default (`memo.llm_enabled: false`), so no live "
            "numbers are reported. The committed marginability model was trained on list labels announced up "
            "to 2026-10-08, so its scores are withheld from every evaluated session (proposals are built without "
            "model scores, never with a model that saw later labels). The synthetic book is stressed: most accounts are in "
            "warning on every evaluated day, so the call figures test grounding, not realism."
        )
    summary = {k: v for k, v in report.items() if k != "per_day"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0
    if args.limit:
        print("--limit runs are partial; files not written.", file=sys.stderr)
        return 0
    MEMO_EVAL_REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
                                     newline="\n")
    update_report_markdown(render_memo_eval_markdown(report))
    print(f"wrote {MEMO_EVAL_REPORT_FILE} and the memo section of docs/rag_eval_report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
