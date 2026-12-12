"""Point-in-time label builder for the Phase 2 marginability forecasting model.

Strict invariants:
  - Eligibility at decision date `t` is computed via `ingestion.margin_lists.store.ineligible_at`
    using strictly `announce_date <= t` (zero look-ahead; Review Focus 1).
  - Tickers delisted or exiting the exchange between `t` and the next full list are excluded
    with `exclusion_reason = "delisted_before_next_list"` and `NA` labels (never 0; Review Focus 3).
  - Transitions spanning a missing full-list quarter (e.g. HNX 2023Q1, 2024Q2) are skipped
    for that exchange; only strictly adjacent quarterly full lists form transitions (Review Focus 4).
  - All thresholds (`min_listing_days`, `max_quarter_gap`, `etf_prefixes`, etc.) are loaded
    from `config/marginability_model.yml`.

CLI (rerunnable):
  python -m risk.marginability.labels
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ingestion.full_market import (  # noqa: E402
    DEFAULT_UNIVERSE_HISTORY_PATH,
    load_universe_history,
)
from ingestion.margin_lists.store import (  # noqa: E402
    DEFAULT_LISTS_PATH,
    ineligible_at,
    load_lists,
)
from risk.marginability import load_marginability_config  # noqa: E402

DEFAULT_DELISTED_PATH = _REPO_ROOT / "data" / "delisted_ohlcv.csv.gz"
DEFAULT_LABELS_PATH = _REPO_ROOT / "data" / "marginability_labels.csv"
DEFAULT_AUDIT_PATH = _REPO_ROOT / "data" / "marginability_audit.json"

LABEL_COLUMNS: list[str] = [
    "as_of",
    "exchange",
    "ticker",
    "eligible",
    "newly_added_next",
    "removed_next",
    "next_list_announce_date",
    "exclusion_reason",
]

EXCLUSION_DELISTED = "delisted_before_next_list"
EXCLUSION_LISTING_LT_6M = "listing_lt_6m"
EXCLUSION_NON_COMMON = "non_common_stock"


def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _parse_optional_date(value: Any) -> date | None:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    if not text or text.lower() == "nan":
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        parsed = pd.to_datetime(text, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.date()


def _quarter_index(d: date) -> int:
    return d.year * 4 + (d.month - 1) // 3


def _quarter_label(d: date) -> str:
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def _is_common_stock(ticker: str, label_cfg: Mapping[str, Any]) -> bool:
    tk = ticker.strip().upper()
    if not tk:
        return False
    prefixes = tuple(str(p).upper() for p in (label_cfg.get("etf_prefixes") or ()))
    if prefixes and tk.startswith(prefixes):
        return False
    req_len = int(label_cfg.get("common_stock_ticker_length", 0) or 0)
    if req_len > 0 and len(tk) != req_len:
        return False
    return True


def decision_dates(lists: pd.DataFrame, exchange: str) -> list[date]:
    """Return announce dates of official `full_list` releases for `exchange`, in ascending order."""
    if lists is None or lists.empty:
        return []
    target_ex = str(exchange).strip().upper()
    ex_col = lists["exchange"].astype(str).str.strip().str.upper()
    lt_col = lists["list_type"].astype(str).str.strip().str.lower()
    sub = lists.loc[(ex_col == target_ex) & (lt_col == "full_list")]
    if sub.empty:
        return []
    parsed = pd.to_datetime(sub["announce_date"], errors="coerce").dropna()
    return sorted({ts.date() for ts in parsed})


def _adjacent_transitions(
    full_dates: Sequence[date],
    *,
    max_quarter_gap: int,
) -> tuple[dict[date, date], list[date], list[date]]:
    """Map each full-list announce date to its strictly adjacent next full-list announce date.

    Returns `(next_map, skipped_quarter_gap, skipped_no_next_list)`.
    """
    ordered = sorted(set(full_dates))
    next_map: dict[date, date] = {}
    skipped_gap: list[date] = []
    skipped_last: list[date] = []
    for idx, curr in enumerate(ordered):
        if idx + 1 >= len(ordered):
            skipped_last.append(curr)
            continue
        nxt = ordered[idx + 1]
        q_diff = _quarter_index(nxt) - _quarter_index(curr)
        if 1 <= q_diff <= max_quarter_gap:
            next_map[curr] = nxt
        else:
            skipped_gap.append(curr)
    return next_map, skipped_gap, skipped_last


def _prepare_delisted_map(
    delisted: pd.DataFrame | None,
) -> dict[tuple[str, str], dict[str, date | None]]:
    """Extract per `(exchange, ticker)` metadata (`valid_from`, `delisting_date`) from `delisted`."""
    if delisted is None or delisted.empty:
        return {}
    df = delisted.copy()
    if "ticker" not in df.columns:
        return {}
    df["_ticker"] = df["ticker"].astype(str).str.strip().str.upper()
    df = df.loc[df["_ticker"] != ""].copy()
    if df.empty:
        return {}

    if "exchange" in df.columns:
        df["_exchange"] = df["exchange"].fillna("").astype(str).str.strip().str.upper()
    else:
        df["_exchange"] = ""

    has_delist_col = "delisting_date" in df.columns
    has_date_col = "date" in df.columns
    has_vf_col = "valid_from" in df.columns
    has_ftd_col = "first_trade_date" in df.columns

    out: dict[tuple[str, str], dict[str, date | None]] = {}
    for (ex, tk), grp in df.groupby(["_exchange", "_ticker"], sort=False):
        dl_date: date | None = None
        if has_delist_col:
            vals = [d for d in (_parse_optional_date(v) for v in grp["delisting_date"]) if d is not None]
            if vals:
                dl_date = max(vals)
        if dl_date is None and has_date_col:
            vals = [d for d in (_parse_optional_date(v) for v in grp["date"]) if d is not None]
            if vals:
                dl_date = max(vals)

        vf_date: date | None = None
        if has_vf_col:
            vals = [d for d in (_parse_optional_date(v) for v in grp["valid_from"]) if d is not None]
            if vals:
                vf_date = min(vals)
        elif has_ftd_col:
            vals = [d for d in (_parse_optional_date(v) for v in grp["first_trade_date"]) if d is not None]
            if vals:
                vf_date = min(vals)

        out[(str(ex), str(tk))] = {
            "valid_from": vf_date,
            "delisting_date": dl_date,
        }
    return out


def _prepare_universe_records(
    universe_history: pd.DataFrame | None,
) -> list[tuple[str, str, date | None, date | None]]:
    """Parse `universe_history` into `(exchange, ticker, valid_from, valid_to)` tuples."""
    if universe_history is None or universe_history.empty:
        return []
    recs: list[tuple[str, str, date | None, date | None]] = []
    for _, row in universe_history.iterrows():
        tk = str(row.get("ticker", "")).strip().upper()
        ex = str(row.get("exchange", "")).strip().upper()
        if not tk or not ex:
            continue
        vf = _parse_optional_date(row.get("valid_from"))
        vt = _parse_optional_date(row.get("valid_to"))
        recs.append((ex, tk, vf, vt))
    return recs


def _full_list_tickers_by_date(lists: pd.DataFrame) -> dict[tuple[str, date], set[str]]:
    """Index `full_list` ticker sets by `(exchange, announce_date)`."""
    if lists is None or lists.empty:
        return {}
    df = lists.copy()
    df["_ex"] = df["exchange"].astype(str).str.strip().str.upper()
    df["_lt"] = df["list_type"].astype(str).str.strip().str.lower()
    df["_tk"] = df["ticker"].astype(str).str.strip().str.upper()
    df = df.loc[(df["_lt"] == "full_list") & (df["_tk"] != "")].copy()
    if df.empty:
        return {}
    parsed = pd.to_datetime(df["announce_date"], errors="coerce")
    df = df.loc[parsed.notna()].copy()
    df["_dt"] = parsed.loc[df.index].dt.date
    mapping: dict[tuple[str, date], set[str]] = {}
    for (ex, dt), grp in df.groupby(["_ex", "_dt"], sort=False):
        mapping[(str(ex), dt)] = set(grp["_tk"].tolist())
    return mapping


def _empty_labels_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "as_of": pd.Series(dtype="object"),
            "exchange": pd.Series(dtype="object"),
            "ticker": pd.Series(dtype="object"),
            "eligible": pd.Series(dtype="bool"),
            "newly_added_next": pd.Series(dtype="Int64"),
            "removed_next": pd.Series(dtype="Int64"),
            "next_list_announce_date": pd.Series(dtype="object"),
            "exclusion_reason": pd.Series(dtype="object"),
        }
    )[LABEL_COLUMNS]


def build_labels(
    lists: pd.DataFrame,
    universe_history: pd.DataFrame,
    delisted: pd.DataFrame | None,
    as_of_dates: Sequence[date] | Mapping[str, Sequence[date]] | None,
    *,
    cfg: Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Build strictly point-in-time primary (`newly_added_next`) and secondary (`removed_next`) labels.

    Parameters
    ----------
    lists:
        Normalized `data/margin_ineligible_lists.csv` DataFrame.
    universe_history:
        Normalized `data/full_market/universe_history.csv` DataFrame.
    delisted:
        `data/delisted_ohlcv.csv.gz` (or delisted metadata frame with `ticker, exchange, delisting_date`).
    as_of_dates:
        Either a mapping `{exchange: [date, ...]}`, a flat sequence of decision dates (matched per
        exchange against its `full_list` announce dates), or `None` (all configured exchanges'
        `decision_dates`).
    cfg:
        Optional parsed `config/marginability_model.yml` mapping.
    """
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    label_cfg = model_cfg.get("labels") or {}
    min_listing_days = int(label_cfg["min_listing_days"])
    max_quarter_gap = int(label_cfg["max_quarter_gap"])
    configured_exchanges = [str(e).strip().upper() for e in (label_cfg.get("exchanges") or ("HOSE", "HNX"))]

    if lists is None or lists.empty:
        return _empty_labels_frame()

    if isinstance(as_of_dates, Mapping):
        exchanges = [str(e).strip().upper() for e in as_of_dates.keys()]
        requested_by_ex: dict[str, set[date]] = {
            str(e).strip().upper(): {_to_date(d) for d in dts}
            for e, dts in as_of_dates.items()
        }
    else:
        exchanges_in_lists = [
            e for e in configured_exchanges if decision_dates(lists, e)
        ]
        exchanges = exchanges_in_lists or configured_exchanges
        req_flat = {_to_date(d) for d in as_of_dates} if as_of_dates is not None else None
        requested_by_ex = {}
        for ex in exchanges:
            ex_dts = set(decision_dates(lists, ex))
            requested_by_ex[ex] = ex_dts if req_flat is None else (ex_dts & req_flat)

    uni_records = _prepare_universe_records(universe_history)
    delisted_map = _prepare_delisted_map(delisted)
    full_tickers_map = _full_list_tickers_by_date(lists)

    rows: list[dict[str, Any]] = []

    for ex in exchanges:
        ex_full_dates = decision_dates(lists, ex)
        if not ex_full_dates:
            continue
        next_map, _, _ = _adjacent_transitions(ex_full_dates, max_quarter_gap=max_quarter_gap)
        eval_dates = sorted(d for d in requested_by_ex.get(ex, set()) if d in next_map)
        if not eval_dates:
            continue

        for t in eval_dates:
            t_next = next_map[t]
            # Point-in-time ineligible set strictly from announce_date <= t (Review Focus 1)
            on_list_t = ineligible_at(lists, as_of=t, exchange=ex)
            on_next_full = full_tickers_map.get((ex, t_next), set())

            # Active candidate tickers on `ex` at `t`: union of universe_history + delisted
            candidates: dict[str, dict[str, date | None]] = {}
            for rec_ex, tk, vf, vt in uni_records:
                if rec_ex != ex:
                    continue
                if vf is not None and vf > t:
                    continue
                if vt is not None and vt < t:
                    continue
                prev = candidates.get(tk)
                if prev is None or (vf is not None and (prev["valid_from"] is None or vf > prev["valid_from"])):
                    candidates[tk] = {"valid_from": vf, "exit_date": vt}

            for (dl_ex, tk), info in delisted_map.items():
                if dl_ex and dl_ex != ex:
                    continue
                dl_date = info["delisting_date"]
                dl_vf = info["valid_from"]
                if dl_vf is not None and dl_vf > t:
                    continue
                if dl_date is not None and dl_date < t:
                    continue
                if tk in candidates:
                    existing_exit = candidates[tk]["exit_date"]
                    if dl_date is not None and (existing_exit is None or dl_date < existing_exit):
                        candidates[tk]["exit_date"] = dl_date
                else:
                    candidates[tk] = {"valid_from": dl_vf, "exit_date": dl_date}

            for tk in sorted(candidates):
                meta = candidates[tk]
                vf = meta["valid_from"]
                exit_date = meta["exit_date"]
                in_t = tk in on_list_t
                in_next = tk in on_next_full

                if not _is_common_stock(tk, label_cfg):
                    rows.append(
                        {
                            "as_of": t,
                            "exchange": ex,
                            "ticker": tk,
                            "eligible": False,
                            "newly_added_next": pd.NA,
                            "removed_next": pd.NA,
                            "next_list_announce_date": t_next,
                            "exclusion_reason": EXCLUSION_NON_COMMON,
                        }
                    )
                    continue

                if vf is not None and (t - vf).days < min_listing_days:
                    rows.append(
                        {
                            "as_of": t,
                            "exchange": ex,
                            "ticker": tk,
                            "eligible": False,
                            "newly_added_next": pd.NA,
                            "removed_next": pd.NA,
                            "next_list_announce_date": t_next,
                            "exclusion_reason": EXCLUSION_LISTING_LT_6M,
                        }
                    )
                    continue

                # Review Focus 3: delisted/exited between t and t_next -> excluded, never labelled 0
                if exit_date is not None and t <= exit_date <= t_next:
                    rows.append(
                        {
                            "as_of": t,
                            "exchange": ex,
                            "ticker": tk,
                            "eligible": bool(not in_t),
                            "newly_added_next": pd.NA,
                            "removed_next": pd.NA,
                            "next_list_announce_date": t_next,
                            "exclusion_reason": EXCLUSION_DELISTED,
                        }
                    )
                    continue

                if not in_t:
                    rows.append(
                        {
                            "as_of": t,
                            "exchange": ex,
                            "ticker": tk,
                            "eligible": True,
                            "newly_added_next": 1 if in_next else 0,
                            "removed_next": pd.NA,
                            "next_list_announce_date": t_next,
                            "exclusion_reason": "",
                        }
                    )
                else:
                    rows.append(
                        {
                            "as_of": t,
                            "exchange": ex,
                            "ticker": tk,
                            "eligible": False,
                            "newly_added_next": pd.NA,
                            "removed_next": 1 if (not in_next) else 0,
                            "next_list_announce_date": t_next,
                            "exclusion_reason": "",
                        }
                    )

    if not rows:
        return _empty_labels_frame()

    out = pd.DataFrame(rows, columns=LABEL_COLUMNS)
    out["eligible"] = out["eligible"].astype(bool)
    out["newly_added_next"] = out["newly_added_next"].astype("Int64")
    out["removed_next"] = out["removed_next"].astype("Int64")
    out["exclusion_reason"] = out["exclusion_reason"].astype(str)
    out = out.sort_values(["as_of", "exchange", "ticker"], kind="mergesort").reset_index(drop=True)
    return out


def build_label_audit(
    labels: pd.DataFrame,
    lists: pd.DataFrame,
    *,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize label counts per exchange & quarter, exclusions, skipped dates, and Phase 0 comparison."""
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    label_cfg = model_cfg.get("labels") or {}
    max_quarter_gap = int(label_cfg["max_quarter_gap"])
    min_removed = int(label_cfg.get("min_removed_positives_for_secondary", 50))
    exchanges = [str(e).strip().upper() for e in (label_cfg.get("exchanges") or ("HOSE", "HNX"))]

    skipped: dict[str, dict[str, list[str]]] = {}
    for ex in exchanges:
        ex_dates = decision_dates(lists, ex)
        _, skipped_gap, skipped_last = _adjacent_transitions(ex_dates, max_quarter_gap=max_quarter_gap)
        skipped[ex] = {
            "quarter_gap": [d.isoformat() for d in skipped_gap],
            "no_next_list": [d.isoformat() for d in skipped_last],
        }

    if labels.empty:
        return {
            "total_rows": 0,
            "eligible_valid_rows": 0,
            "ineligible_valid_rows": 0,
            "newly_added_positives": 0,
            "removed_positives": 0,
            "secondary_task_viable": False,
            "exclusions": {},
            "skipped_decision_dates": skipped,
            "by_exchange": {},
            "by_exchange_quarter": [],
            "phase0_comparison": {},
        }

    df = labels.copy()
    df["_as_of"] = df["as_of"].map(_to_date)
    df["_next"] = df["next_list_announce_date"].map(_to_date)
    df["_excl"] = df["exclusion_reason"].fillna("").astype(str)

    valid_primary = df.loc[(df["_excl"] == "") & df["eligible"]]
    valid_secondary = df.loc[(df["_excl"] == "") & (~df["eligible"])]

    excl_counts = (
        df.loc[df["_excl"] != "", "_excl"].value_counts().sort_index().to_dict()
    )
    excl_counts = {str(k): int(v) for k, v in excl_counts.items()}

    by_exchange: dict[str, dict[str, Any]] = {}
    for ex, grp in df.groupby("exchange", sort=True):
        vp = grp.loc[(grp["_excl"] == "") & grp["eligible"]]
        vs = grp.loc[(grp["_excl"] == "") & (~grp["eligible"])]
        pos_add = int(vp["newly_added_next"].sum()) if not vp.empty else 0
        pos_rem = int(vs["removed_next"].sum()) if not vs.empty else 0
        by_exchange[str(ex)] = {
            "decision_dates": int(grp["_as_of"].nunique()),
            "total_rows": int(len(grp)),
            "eligible_valid_rows": int(len(vp)),
            "newly_added_positives": pos_add,
            "base_rate": round(pos_add / len(vp), 6) if len(vp) > 0 else 0.0,
            "ineligible_valid_rows": int(len(vs)),
            "removed_positives": pos_rem,
            "delisted_excluded": int((grp["_excl"] == EXCLUSION_DELISTED).sum()),
            "listing_lt_6m_excluded": int((grp["_excl"] == EXCLUSION_LISTING_LT_6M).sum()),
            "non_common_excluded": int((grp["_excl"] == EXCLUSION_NON_COMMON).sum()),
        }

    by_ex_qtr: list[dict[str, Any]] = []
    for (ex, as_of_d), grp in df.groupby(["exchange", "_as_of"], sort=True):
        vp = grp.loc[(grp["_excl"] == "") & grp["eligible"]]
        vs = grp.loc[(grp["_excl"] == "") & (~grp["eligible"])]
        pos_add = int(vp["newly_added_next"].sum()) if not vp.empty else 0
        pos_rem = int(vs["removed_next"].sum()) if not vs.empty else 0
        nxt_d = grp["_next"].iloc[0]
        q_excl = {
            str(k): int(v)
            for k, v in grp.loc[grp["_excl"] != "", "_excl"].value_counts().sort_index().items()
        }
        by_ex_qtr.append(
            {
                "exchange": str(ex),
                "quarter": _quarter_label(as_of_d),
                "next_quarter": _quarter_label(nxt_d),
                "as_of": as_of_d.isoformat(),
                "next_list_announce_date": nxt_d.isoformat(),
                "eligible_valid_rows": int(len(vp)),
                "newly_added_positives": pos_add,
                "base_rate": round(pos_add / len(vp), 6) if len(vp) > 0 else 0.0,
                "ineligible_valid_rows": int(len(vs)),
                "removed_positives": pos_rem,
                "exclusions": q_excl,
            }
        )

    # Phase 0 §5 comparison (measured on the exact windows reported in FEASIBILITY_REPORT.md §5)
    hnx_2020 = valid_primary.loc[
        (valid_primary["exchange"] == "HNX") & (valid_primary["_as_of"] >= date(2020, 1, 1))
    ]
    hose_2020 = valid_primary.loc[
        (valid_primary["exchange"] == "HOSE") & (valid_primary["_as_of"] >= date(2020, 1, 1))
    ]
    hose_recent4 = valid_primary.loc[
        (valid_primary["exchange"] == "HOSE") & (valid_primary["_as_of"] >= date(2025, 10, 1))
    ]
    hnx_2020_sec = valid_secondary.loc[
        (valid_secondary["exchange"] == "HNX") & (valid_secondary["_as_of"] >= date(2020, 1, 1))
    ]
    hose_recent4_sec = valid_secondary.loc[
        (valid_secondary["exchange"] == "HOSE") & (valid_secondary["_as_of"] >= date(2025, 10, 1))
    ]

    phase0_comparison = {
        "phase0_hnx_2020plus_distress_newly_added": 208,
        "phase0_hnx_2020plus_adj_transitions": 21,
        "actual_hnx_2020plus_newly_added": int(hnx_2020["newly_added_next"].sum()) if not hnx_2020.empty else 0,
        "actual_hnx_2020plus_adj_transitions": int(hnx_2020["_as_of"].nunique()) if not hnx_2020.empty else 0,
        "phase0_hose_2025q4_2026q4_distress_newly_added": 30,
        "actual_hose_2025q4_2026q4_newly_added": int(hose_recent4["newly_added_next"].sum()) if not hose_recent4.empty else 0,
        "actual_hose_all_2022q1_2026q4_newly_added": int(hose_2020["newly_added_next"].sum()) if not hose_2020.empty else 0,
        "actual_hose_all_adj_transitions": int(hose_2020["_as_of"].nunique()) if not hose_2020.empty else 0,
        "phase0_hnx_2020plus_distress_removed": 252,
        "actual_hnx_2020plus_removed": int(hnx_2020_sec["removed_next"].sum()) if not hnx_2020_sec.empty else 0,
        "phase0_hose_2025q4_2026q4_distress_removed": 35,
        "actual_hose_2025q4_2026q4_removed": int(hose_recent4_sec["removed_next"].sum()) if not hose_recent4_sec.empty else 0,
        "gap_explanation": (
            "Differences vs Phase 0 §5 arise from three documented Phase 1 upgrades: "
            "(1) Phase 1 added full-history HNX .xls quarters (2019Q1/2019Q3/2020Q4 -> 23 vs 21 adjacent 2020+ HNX transitions) "
            "and OCR'd all 15 earlier HOSE 2022Q1-2025Q3 PDFs (19 vs 4 adjacent HOSE transitions); "
            "(2) universe_history covers the 711 currently-listed common stocks plus 15 delisted_ohlcv tickers, "
            "so historical delisted/UPCoM-transferred tickers outside those two sets are absent from the universe; "
            "(3) strict >=180-day listing-age filtering and Review Focus 3 delisting exclusions remove non-distress IPOs and undefined delistings."
        ),
    }

    total_add = int(valid_primary["newly_added_next"].sum()) if not valid_primary.empty else 0
    total_rem = int(valid_secondary["removed_next"].sum()) if not valid_secondary.empty else 0

    return {
        "total_rows": int(len(df)),
        "eligible_valid_rows": int(len(valid_primary)),
        "ineligible_valid_rows": int(len(valid_secondary)),
        "newly_added_positives": total_add,
        "removed_positives": total_rem,
        "secondary_task_viable": bool(total_rem >= min_removed),
        "exclusions": excl_counts,
        "skipped_decision_dates": skipped,
        "by_exchange": by_exchange,
        "by_exchange_quarter": by_ex_qtr,
        "phase0_comparison": phase0_comparison,
    }


def save_labels(labels: pd.DataFrame, path: Path | str = DEFAULT_LABELS_PATH) -> Path:
    """Write labels DataFrame deterministically to CSV."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    out = labels[LABEL_COLUMNS].copy()
    out["as_of"] = out["as_of"].map(lambda d: _to_date(d).isoformat())
    out["next_list_announce_date"] = out["next_list_announce_date"].map(lambda d: _to_date(d).isoformat())
    out.to_csv(target, index=False)
    return target


def load_labels(path: Path | str = DEFAULT_LABELS_PATH) -> pd.DataFrame:
    """Load `data/marginability_labels.csv` back with exact types."""
    target = Path(path)
    df = pd.read_csv(
        target,
        dtype={
            "as_of": str,
            "exchange": str,
            "ticker": str,
            "next_list_announce_date": str,
            "exclusion_reason": str,
        },
        keep_default_na=True,
    )
    if df.empty:
        return _empty_labels_frame()
    df["as_of"] = df["as_of"].map(_to_date)
    df["next_list_announce_date"] = df["next_list_announce_date"].map(_to_date)
    df["exchange"] = df["exchange"].astype(str).str.strip().str.upper()
    df["ticker"] = df["ticker"].astype(str).str.strip().str.upper()
    df["eligible"] = df["eligible"].astype(bool)
    df["newly_added_next"] = pd.to_numeric(df["newly_added_next"], errors="coerce").astype("Int64")
    df["removed_next"] = pd.to_numeric(df["removed_next"], errors="coerce").astype("Int64")
    df["exclusion_reason"] = df["exclusion_reason"].fillna("").astype(str)
    return df[LABEL_COLUMNS]


def write_audit_section(
    section: str,
    payload: Mapping[str, Any],
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
) -> Path:
    """Merge a top-level section into `data/marginability_audit.json` atomically."""
    target = Path(audit_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (ValueError, OSError):
            existing = {}
    existing["generated_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing[section] = dict(payload)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(existing, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def run_build_labels(
    *,
    lists_path: Path | str = DEFAULT_LISTS_PATH,
    universe_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
    delisted_path: Path | str = DEFAULT_DELISTED_PATH,
    output_path: Path | str = DEFAULT_LABELS_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    config_path: Path | str | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """End-to-end rerunnable Task 1 builder on Phase 1 datasets."""
    cfg = load_marginability_config(config_path)
    lists = load_lists(lists_path)
    universe = load_universe_history(universe_path)
    delisted = pd.read_csv(delisted_path) if Path(delisted_path).exists() else None

    exchanges = [str(e).strip().upper() for e in (cfg.get("labels") or {}).get("exchanges", ("HOSE", "HNX"))]
    as_of_map = {ex: decision_dates(lists, ex) for ex in exchanges}
    labels = build_labels(lists, universe, delisted, as_of_map, cfg=cfg)
    audit = build_label_audit(labels, lists, cfg=cfg)

    save_labels(labels, output_path)
    write_audit_section("labels", audit, audit_path)
    return labels, audit


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build point-in-time marginability labels (Phase 2 Task 1).")
    parser.add_argument("--lists", default=str(DEFAULT_LISTS_PATH), help="Path to margin_ineligible_lists.csv")
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE_HISTORY_PATH), help="Path to universe_history.csv")
    parser.add_argument("--delisted", default=str(DEFAULT_DELISTED_PATH), help="Path to delisted_ohlcv.csv.gz")
    parser.add_argument("--output", default=str(DEFAULT_LABELS_PATH), help="Output labels CSV path")
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT_PATH), help="Output audit JSON path")
    parser.add_argument("--config", default=None, help="Optional path to marginability_model.yml")
    args = parser.parse_args(list(argv) if argv is not None else None)

    labels, audit = run_build_labels(
        lists_path=args.lists,
        universe_path=args.universe,
        delisted_path=args.delisted,
        output_path=args.output,
        audit_path=args.audit,
        config_path=args.config,
    )
    print(
        f"Built {len(labels)} label rows -> {args.output} "
        f"(eligible_valid={audit['eligible_valid_rows']}, newly_added={audit['newly_added_positives']}, "
        f"ineligible_valid={audit['ineligible_valid_rows']}, removed={audit['removed_positives']}, "
        f"exclusions={audit['exclusions']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
