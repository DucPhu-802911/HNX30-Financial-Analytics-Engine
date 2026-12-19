"""Phase 4 Task 5: offline/live evaluation of the daily risk memo on real historical trading days.

Every number reported here is measured: memo inputs come from the same EOD pipeline the desk uses
(``scripts/build_desk_state.build_desk_state(dry_run=True, memo_capture=...)``: real full-market data,
official lists, disclosures, synthetic 5,000-account loan book), and ``expected_facts`` are computed
independently from the committed CSVs at each ``as_of`` (zero look-ahead).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import statistics
import time
from typing import Any

import pandas as pd

from ingestion.disclosures import events_known_at
from risk.desk.memo import (
    FIXED_MEMO_SECTION_IDS,
    InsufficientRegulatoryEvidence,
    MemoContext,
    MemoDraft,
    _ACC_TOKEN_RE,
    _ACCOUNT_KEY_RE,
    _contains_account_pii,
    _previous_weekday,
    _scrub_diagnostics,
    _strip_valid_citation_markers,
    build_memo_context,
    collect_bound_measure_values,
    generate_daily_memo,
    load_memo_config,
    validate_memo_output,
)
from risk.desk.proposals import official_ineligibility_details_at

REPO_ROOT = Path(__file__).resolve().parents[2]
MEMO_EVAL_DAYS_FILE = REPO_ROOT / "data" / "rag" / "eval" / "memo_eval_days.jsonl"
MEMO_EVAL_REPORT_FILE = REPO_ROOT / "data" / "rag" / "eval" / "memo_eval_report.json"
REPORT_MD = REPO_ROOT / "docs" / "rag_eval_report.md"
MEMO_SECTION_HEADING = "## Daily Risk Memo Evaluation"
_LIVE_SECTION_HEADING = "## Live agent evaluation"

# Facts recall checks; each must be present in the memo facts AND stated in the rendered memo.
FACT_KEYS: tuple[str, ...] = (
    "official_ineligible_count",
    "newly_added_tickers",
    "disclosure_events_in_window",
    "call_warning_count",
    "force_sell_count",
)


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------
def load_memo_eval_days(path: Path = MEMO_EVAL_DAYS_FILE) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        for key in ("id", "as_of", "prev_as_of", "description", "expected_reg_doc_ids", "expected_facts"):
            if key not in row:
                raise ValueError(f"memo eval case {row.get('id')!r} is missing {key!r}")
    return rows


def compute_list_and_disclosure_facts(
    as_of: date,
    prev_as_of: date,
    *,
    lists: pd.DataFrame,
    events: pd.DataFrame,
    lookback_days: int,
) -> dict[str, Any]:
    """Facts from the official-list and disclosure CSVs, using only rows visible at ``as_of``."""
    cur = official_ineligibility_details_at(lists.reset_index(drop=True), as_of)
    prev = official_ineligibility_details_at(lists.reset_index(drop=True), prev_as_of)
    cur_t = {tk for _, tk in cur}
    prev_t = {tk for _, tk in prev}
    known = events_known_at(events.reset_index(drop=True), as_of, lookback_days=lookback_days)
    return {
        "official_ineligible_count": len(cur_t),
        "newly_added_tickers": sorted(cur_t - prev_t),
        "disclosure_events_in_window": int(len(known)),
    }


def compute_call_facts(call_rows: Sequence[Any]) -> dict[str, Any]:
    """Warning counts of the synthetic book, computed directly from the call rows' statuses."""
    warn = force = 0
    for raw in call_rows:
        row = raw if isinstance(raw, Mapping) else raw.model_dump(mode="python")
        dq = str(getattr(row.get("data_quality"), "value", row.get("data_quality")) or "").upper()
        now = str(getattr(row.get("status_now"), "value", row.get("status_now")) or "").upper()
        stress = str(getattr(row.get("status_stress"), "value", row.get("status_stress")) or "").upper()
        if dq != "OK" or "DATA_MISSING" in (now, stress):
            continue
        if "FORCE_SELL" in (now, stress):
            force += 1
            warn += 1
        elif "MARGIN_CALL" in (now, stress):
            warn += 1
    return {"call_warning_count": warn, "force_sell_count": force}


# ---------------------------------------------------------------------------
# Per-case scoring
# ---------------------------------------------------------------------------
def _number_in_text(value: Any, text: str) -> bool:
    return re.search(rf"(?<![\d.,]){re.escape(str(value))}(?![\d]|[.,]\d)", text) is not None


def score_memo_case(draft: MemoDraft, ctx: MemoContext, case: Mapping[str, Any]) -> dict[str, Any]:
    """Score one memo against the guard (re-run here, never trusted from the draft) and expected facts."""
    sections = list(draft.sections)
    validation = validate_memo_output(
        sections,
        draft.allowed_numbers,
        draft.citations,
        bound_values=collect_bound_measure_values(ctx.prompt_facts),
    )
    rendered = draft.rendered_markdown

    by_id = {s.id: s for s in sections}
    present = [sid for sid in FIXED_MEMO_SECTION_IDS if sid in by_id and by_id[sid].body.strip()]
    section_completeness = len(present) / len(FIXED_MEMO_SECTION_IDS)

    reg_doc_by_ref = {c.ref: (c.doc_id or "") for c in draft.citations}
    cited = [int(m.group(1)) for s in sections for m in re.finditer(r"\[(\d+)\]", s.body)]
    uncited = any("Uncited regulatory claim" in e for e in validation.citation_errors)
    if uncited or not cited:
        citation_precision = 0.0
    else:
        regulation_ids = set(case.get("_regulation_doc_ids") or reg_doc_by_ref.values())
        good = sum(1 for r in cited if r in reg_doc_by_ref and reg_doc_by_ref[r] in regulation_ids)
        citation_precision = good / len(cited)

    expected_docs = list(case.get("expected_reg_doc_ids") or [])
    cited_docs = {reg_doc_by_ref[r] for r in cited if r in reg_doc_by_ref}
    expected_doc_recall = (
        sum(1 for d in expected_docs if d in cited_docs) / len(expected_docs) if expected_docs else None
    )

    facts = ctx.prompt_facts
    actual = {
        "official_ineligible_count": (facts.get("official_ineligible") or {}).get("official_ineligible_count"),
        "newly_added_tickers": sorted((facts.get("official_ineligible") or {}).get("newly_added_tickers") or []),
        "disclosure_events_in_window": (facts.get("disclosures") or {}).get("total_disclosures_in_window"),
        "call_warning_count": (facts.get("early_warning") or {}).get("warning_count"),
        "force_sell_count": (facts.get("early_warning") or {}).get("force_sell_count"),
    }
    expected = dict(case.get("expected_facts") or {})
    fact_hits: dict[str, bool] = {}
    for key, exp in expected.items():
        if key not in actual:
            fact_hits[key] = False
            continue
        if key == "newly_added_tickers":
            # The memo lists at most 10 tickers; recall is judged on that visible prefix.
            exp_list = sorted(exp)
            fact_hits[key] = actual[key] == exp_list[: len(actual[key])] and len(actual[key]) == min(len(exp_list), 10) \
                and all(tk in rendered for tk in actual[key])
        else:
            fact_hits[key] = actual[key] == exp and (exp == 0 or _number_in_text(exp, rendered))
    fact_recall = sum(fact_hits.values()) / len(fact_hits) if fact_hits else None

    # Only the deterministic template's own bare counts may rely on an account cue; any other source
    # (an LLM draft, a repair) is free text and is checked strictly, minus its valid [n] markers.
    trusted_template = draft.source_kind.value == "deterministic_template"
    pii_text = rendered if trusted_template else _strip_valid_citation_markers(rendered, draft.citations)
    has_pii_leak = bool(
        _ACCOUNT_KEY_RE.search(rendered)
        or _ACC_TOKEN_RE.search(rendered)
        or _contains_account_pii(pii_text, forbidden_ids=ctx.known_account_ids, numeric_requires_cue=trusted_template)
    )
    return {
        "id": case.get("id"),
        "as_of": str(case.get("as_of")),
        "source_kind": draft.source_kind.value,
        "numeric_grounding_passed": not validation.rejected_numbers,
        "pre_fallback_grounding_passed": draft.pre_fallback_guard_passed,
        "citation_precision": round(citation_precision, 4),
        "expected_doc_recall": None if expected_doc_recall is None else round(expected_doc_recall, 4),
        "cited_doc_ids": sorted(cited_docs),
        "section_completeness": round(section_completeness, 4),
        "fact_recall": None if fact_recall is None else round(fact_recall, 4),
        "fact_hits": fact_hits,
        "has_pii_leak": has_pii_leak,
        # Diagnostics are written to the report: drop any entry that carries an account identifier.
        "citation_errors": _scrub_diagnostics(validation.citation_errors, ctx.known_account_ids),
        "rejected_numbers": _scrub_diagnostics(validation.rejected_numbers, ctx.known_account_ids),
    }


# ---------------------------------------------------------------------------
# Suite
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MemoInputs:
    as_of: date
    proposals: list[Any]
    call_rows: list[Any]
    lists: pd.DataFrame | None
    events: pd.DataFrame | None


def _point_in_time_score_inputs(as_of: date, model_path: Path | None = None) -> dict[str, Any]:
    """Withhold the committed model's scores from a session its training labels post-date.

    The model is trained once on labels announced up to ``trained_max_next_announce_date``; scoring an
    earlier session with it would leak later list announcements into that session's proposals. Such a
    session gets no model scores (the pipeline's "model unavailable" path), never the future model.
    """
    import pandas as pd

    from risk.marginability.score import DEFAULT_MODEL_PATH, SCORE_COLUMNS, load_model_bundle

    path = Path(model_path or DEFAULT_MODEL_PATH)
    if not path.is_file():
        return {}
    bundle = load_model_bundle(path)
    # Only the last label ANNOUNCEMENT date proves what the model saw; an observation date
    # (trained_as_of_max) does not. Missing or malformed -> no scores, with the reason recorded.
    raw = bundle.get("trained_max_next_announce_date")
    try:
        label_cutoff = date.fromisoformat(str(raw)[:10]) if raw else None
    except ValueError:
        label_cutoff = None
    if label_cutoff is None:
        return {"scores": pd.DataFrame(columns=SCORE_COLUMNS), "model_version": "withheld:label-cutoff-unknown"}
    if label_cutoff <= as_of:
        return {"model_bundle": bundle}
    return {"scores": pd.DataFrame(columns=SCORE_COLUMNS), "model_version": "withheld:labels-after-as_of"}


def pipeline_memo_inputs(as_of: date) -> MemoInputs:
    """The exact memo inputs the EOD pipeline builds for ``as_of`` (dry run, no database writes)."""
    from uuid import NAMESPACE_URL, uuid5

    from scripts.build_desk_state import build_desk_state

    captured: dict[str, Any] = {}
    summary = build_desk_state(
        as_of,
        workspace_id=uuid5(NAMESPACE_URL, f"desk:memo-eval:{as_of.isoformat()}"),
        dry_run=True,
        memo_capture=captured,
        inputs=_point_in_time_score_inputs(as_of),
    )
    if summary.get("is_stale_session") or not captured:
        raise ValueError(f"{as_of} is not a fresh trading session in the committed market data")
    return MemoInputs(
        as_of=captured["as_of"],
        proposals=list(captured["proposals"] or []),
        call_rows=list(captured["call_rows"] or []),
        lists=captured["lists"],
        events=captured["events"],
    )


def _default_retriever(use_llm: bool) -> Any:
    from rag.index import load_index
    from rag.retriever import HybridRetriever

    embed = None
    if use_llm:
        from brief.llm_summary import get_gemini_api_key

        key = (get_gemini_api_key() or "").strip()
        if key:
            from rag.embeddings import GeminiEmbedder

            embed = GeminiEmbedder(key).embed_query
    return HybridRetriever(load_index(), embed_query=embed)


def evaluate_memo_suite(
    cases: Sequence[Mapping[str, Any]],
    *,
    use_llm: bool = False,
    api_key: str | None = None,
    inputs_fn: Callable[[date], MemoInputs] = pipeline_memo_inputs,
    retriever: Any | None = None,
) -> dict[str, Any]:
    """Run context build + memo generation for every case and aggregate the metrics."""
    active_retriever = retriever if retriever is not None else _default_retriever(use_llm)
    regulation_ids = sorted(
        d for d, meta in active_retriever.index.sources.items() if str(meta.get("kind") or "").lower() == "regulation"
    )
    per_day: list[dict[str, Any]] = []
    for case in cases:
        as_of = date.fromisoformat(str(case["as_of"]))
        prev_as_of = date.fromisoformat(str(case["prev_as_of"]))
        inputs = inputs_fn(as_of)
        started = time.monotonic()
        ctx = build_memo_context(
            as_of,
            proposals=inputs.proposals,
            decisions=[],
            call_rows=inputs.call_rows,
            call_rows_as_of=inputs.as_of,
            disclosures=inputs.events if inputs.events is not None and len(inputs.events) else None,
            official_lists=inputs.lists,
            retriever=active_retriever,
            prev_session_date=prev_as_of,
        )
        result = generate_daily_memo(ctx, use_llm=use_llm, api_key=api_key)
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        if isinstance(result, InsufficientRegulatoryEvidence):
            per_day.append({
                "id": case.get("id"), "as_of": str(as_of), "source_kind": "insufficient_regulatory_evidence",
                "numeric_grounding_passed": False, "pre_fallback_grounding_passed": result.pre_fallback_guard_passed,
                "citation_precision": 0.0, "expected_doc_recall": 0.0, "cited_doc_ids": [],
                "section_completeness": 0.0, "fact_recall": 0.0, "fact_hits": {}, "has_pii_leak": False,
                "citation_errors": list(result.citation_errors), "rejected_numbers": list(result.rejected_numbers),
                "latency_ms": latency_ms, "fallback": True,
            })
            continue
        scored = score_memo_case(result, ctx, {**case, "_regulation_doc_ids": regulation_ids})
        scored["latency_ms"] = latency_ms
        # A fallback is a requested LLM draft that ended as the deterministic template.
        scored["fallback"] = bool(use_llm and result.source_kind.value == "deterministic_template")
        per_day.append(scored)

    def _mean(key: str) -> float | None:
        vals = [d[key] for d in per_day if d.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    n = len(per_day)
    latencies = [d["latency_ms"] for d in per_day]
    return {
        "mode": "live" if use_llm else "offline",
        "n_days": n,
        "numeric_grounding_pass_rate": round(sum(d["numeric_grounding_passed"] for d in per_day) / n, 4) if n else None,
        "citation_precision": _mean("citation_precision"),
        "expected_doc_recall": _mean("expected_doc_recall"),
        "section_completeness": _mean("section_completeness"),
        "fact_recall": _mean("fact_recall"),
        "fallback_rate": round(sum(d["fallback"] for d in per_day) / n, 4) if n else None,
        "pii_leak_count": sum(1 for d in per_day if d["has_pii_leak"]),
        "latency_ms": {
            "median": round(statistics.median(latencies), 1) if latencies else None,
            "max": max(latencies) if latencies else None,
        },
        "per_day": per_day,
    }


# ---------------------------------------------------------------------------
# Report rendering (non-destructive section update)
# ---------------------------------------------------------------------------
def render_memo_eval_markdown(report: Mapping[str, Any]) -> str:
    pct = lambda v: "—" if v is None else f"{float(v):.0%}"  # noqa: E731
    lines = [
        MEMO_SECTION_HEADING,
        "",
        f"{report['n_days']} real trading days (`data/rag/eval/memo_eval_days.jsonl`), mode **{report['mode']}** "
        f"(`scripts/eval_memo.py`, run {report.get('run_at', '—')}). Inputs come from the EOD pipeline dry run "
        "(committed full-market data, official lists, disclosures, synthetic 5,000-account book); expected facts are "
        "computed independently from the committed CSVs at each date.",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Numeric grounding pass rate | {pct(report['numeric_grounding_pass_rate'])} |",
        f"| Citation precision (cited refs that are regulations) | {pct(report['citation_precision'])} |",
        f"| Expected regulation recall | {pct(report['expected_doc_recall'])} |",
        f"| Section completeness | {pct(report['section_completeness'])} |",
        f"| Fact recall (fact in memo facts and stated in text) | {pct(report['fact_recall'])} |",
        f"| Fallback rate | {pct(report['fallback_rate'])} |",
        f"| PII leaks | {report['pii_leak_count']} |",
        f"| Memo build latency median / max | {report['latency_ms']['median']} ms / {report['latency_ms']['max']} ms |",
        "",
        "| Day | Source | Grounding | Citation precision | Regulation recall | Fact recall | Cited documents |",
        "|---|---|---|---:|---:|---:|---|",
    ]
    for d in report["per_day"]:
        lines.append(
            f"| {d['as_of']} | {d['source_kind']} | {'pass' if d['numeric_grounding_passed'] else 'FAIL'} | "
            f"{pct(d['citation_precision'])} | {pct(d.get('expected_doc_recall'))} | {pct(d.get('fact_recall'))} | "
            f"{', '.join(d.get('cited_doc_ids') or []) or '—'} |"
        )
    note = report.get("note")
    if note:
        lines += ["", note]
    return "\n".join(lines) + "\n"


def update_report_markdown(section_md: str, report_md: Path = REPORT_MD) -> None:
    """Replace (or insert before the live-agent section) the memo section; other sections stay untouched."""
    text = report_md.read_text(encoding="utf-8") if report_md.exists() else ""
    start = text.find("\n" + MEMO_SECTION_HEADING)
    if start >= 0:
        end_candidates = [i for i in (text.find("\n## ", start + 1),) if i >= 0]
        end = min(end_candidates) if end_candidates else len(text)
        text = text[:start].rstrip() + "\n\n" + section_md.rstrip() + "\n" + (("\n" + text[end:].lstrip("\n")) if end < len(text) else "")
    else:
        live = text.find("\n" + _LIVE_SECTION_HEADING)
        if live >= 0:
            text = text[:live].rstrip() + "\n\n" + section_md.rstrip() + "\n\n" + text[live:].lstrip("\n")
        else:
            text = text.rstrip() + "\n\n" + section_md
    report_md.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")


def build_eval_day_record(
    case_id: str,
    as_of: date,
    description: str,
    expected_reg_doc_ids: Sequence[str],
    *,
    lists: pd.DataFrame,
    events: pd.DataFrame,
    call_rows: Sequence[Any],
    prev_as_of: date | None = None,
) -> dict[str, Any]:
    """Dataset record: facts from the committed CSVs at ``as_of`` plus the synthetic-book call counts."""
    _, lookback = load_memo_config()
    prev = prev_as_of or _previous_weekday(as_of)
    facts = compute_list_and_disclosure_facts(as_of, prev, lists=lists, events=events, lookback_days=lookback)
    facts.update(compute_call_facts(call_rows))
    return {
        "id": case_id,
        "as_of": as_of.isoformat(),
        "prev_as_of": prev.isoformat(),
        "description": description,
        "expected_reg_doc_ids": list(expected_reg_doc_ids),
        "expected_facts": facts,
    }


__all__ = [
    "FACT_KEYS",
    "MEMO_EVAL_DAYS_FILE",
    "MEMO_EVAL_REPORT_FILE",
    "MemoInputs",
    "build_eval_day_record",
    "compute_call_facts",
    "compute_list_and_disclosure_facts",
    "evaluate_memo_suite",
    "load_memo_eval_days",
    "pipeline_memo_inputs",
    "render_memo_eval_markdown",
    "score_memo_case",
    "update_report_markdown",
]
