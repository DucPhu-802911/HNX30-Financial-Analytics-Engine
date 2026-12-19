#!/usr/bin/env python3
"""Unattended Phase 3 Risk Desk state builder, EOD publisher, and refresh worker (Task 6).

Responsibilities:
- Build full-universe daily proposals, frozen synthetic loan book, approved-policy early-warning
  call snapshots, and prebuilt immutable export artifacts (never downloadable until registered).
- Publish atomically via compare-and-swap SQL RPC ``desk_publish_run`` (system workspace first,
  then active demo workspace against its own approved policy without overwriting demo approvals).
- Claim and process queued ``recompute_calls`` jobs from ``desk_jobs`` (cap 3 attempts, coalescing).
- Provide a stdlib-only ``--check-pending`` fast path so ``desk_refresh.yml`` checks for queued
  work BEFORE installing heavy Python dependencies.

Invariants:
- Zero look-ahead; stale full-market sessions are reported explicitly and never stamped today.
- Never trains ML models in refresh jobs; consumes the pre-trained ``models/marginability.joblib``.
- Never commits account or workflow state to Git; never logs or prints secrets/credentials.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from uuid import NAMESPACE_URL, UUID, uuid5

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Stdlib-only precheck (runs in GitHub Actions BEFORE pip install)
# ---------------------------------------------------------------------------
def _stdlib_supabase_headers(service_key: str) -> dict[str, str]:
    headers = {
        "apikey": service_key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if not service_key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {service_key}"
    return headers


def check_pending_jobs_stdlib(
    *,
    supabase_url: str | None = None,
    service_key: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Cheaply check if any queued (<3 attempts) or stale-running (>30 min) desk jobs exist using Python stdlib only."""
    paused = os.getenv("DESK_REFRESH_PAUSED", "").strip().lower() in {"1", "true", "yes"}
    if paused:
        return {"has_pending": False, "pending_count": 0, "paused": True, "configured": True}

    url = (supabase_url or os.getenv("SUPABASE_URL", "")).strip().rstrip("/")
    key = (service_key or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")).strip()
    if not url or not key:
        return {"has_pending": False, "pending_count": 0, "paused": False, "configured": False}

    stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    query = urllib.parse.urlencode(
        {
            "or": f"(and(status.eq.queued,attempts.lt.3),and(status.eq.running,updated_at.lt.{stale_cutoff}))",
            "select": "id,workspace_id,workspaces!inner(retired_at)",
            "workspaces.retired_at": "is.null",
            "limit": "20",
        }
    )
    req = urllib.request.Request(
        f"{url}/rest/v1/desk_jobs?{query}",
        headers=_stdlib_supabase_headers(key),
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if not isinstance(rows, list):
        return {"has_pending": False, "pending_count": 0, "paused": False, "configured": True}
    return {
        "has_pending": len(rows) > 0,
        "pending_count": len(rows),
        "paused": False,
        "configured": True,
    }


# ---------------------------------------------------------------------------
# Helpers (heavy dependencies imported lazily inside functions)
# ---------------------------------------------------------------------------
def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _latest_market_session(ohlcv: Any, as_of: date) -> date | None:
    import pandas as pd
    from risk.metrics import INDEX_TICKERS

    if ohlcv is None or ohlcv.empty or "date" not in ohlcv.columns:
        return None
    df = ohlcv
    if "ticker" in df.columns:
        tks = df["ticker"].astype(str).str.strip().str.upper()
        df = df.loc[~tks.isin(set(INDEX_TICKERS))]
    if df.empty:
        return None
    dates = pd.to_datetime(df["date"], errors="coerce").dt.date
    valid = dates.loc[dates.notna() & (dates <= as_of)]
    if valid.empty:
        return None
    return max(valid.tolist())


def _build_scorecard_from_tiers(tiers: Any, universe_cfg: Mapping[str, Any]) -> list[dict[str, Any]]:
    import math
    from risk.config import get_ticker_metadata_map

    metadata = get_ticker_metadata_map(dict(universe_cfg))
    rows: list[dict[str, Any]] = []
    for _, row in tiers.iterrows():
        if not bool(row.get("tier_data_available", False)):
            continue
        close_val = row.get("close")
        adtv_val = row.get("adtv_20d_bn_vnd")
        ratio_val = row.get("suggested_margin_ratio")
        tier_val = row.get("risk_tier")
        try:
            if close_val is None or not math.isfinite(float(close_val)) or float(close_val) <= 0:
                continue
            adtv_f = float(adtv_val) if adtv_val is not None and math.isfinite(float(adtv_val)) else 0.5
            ratio_f = float(ratio_val) if ratio_val is not None and math.isfinite(float(ratio_val)) else 0.0
        except (TypeError, ValueError):
            continue
        tk = str(row["ticker"]).strip().upper()
        ex = str(row["exchange"]).strip()
        meta = metadata.get(tk) or {}
        rows.append(
            {
                "ticker": tk,
                "exchange": ex,
                "sector": str(meta.get("sector") or "Unknown"),
                "risk_tier": str(tier_val or "E").strip().upper(),
                "adtv_20d_bn_vnd": max(adtv_f, 0.5),
                "suggested_margin_ratio": ratio_f,
            }
        )
    if not rows:
        raise ValueError("Cannot build synthetic loan book: no tickers with valid tier and price data")
    return rows


def _load_policy_snapshot_from_repo(repo: Any, workspace_id: UUID, policy_id: UUID) -> Any:
    from risk.desk.contracts import PolicyItem, PolicySnapshot, PolicyVersion
    from risk.desk.repository import MAX_PAGE_LIMIT

    pv_page = repo.page("policy_versions", workspace_id, cursor=None, limit=1, filters={"id": policy_id})
    pv_items = pv_page.get("items") or []
    if not pv_items:
        raise ValueError(f"Policy version {policy_id} not found in workspace {workspace_id}")
    version = PolicyVersion.model_validate(pv_items[0])

    items: list[PolicyItem] = []
    cursor: str | None = None
    for _ in range(50):
        chunk = repo.page(
            "policy_items",
            workspace_id,
            cursor=cursor,
            limit=MAX_PAGE_LIMIT,
            filters={"policy_id": policy_id},
        )
        for raw_item in chunk.get("items") or []:
            items.append(PolicyItem.model_validate(raw_item))
        cursor = chunk.get("next_cursor")
        if cursor is None:
            break
    if cursor is not None:
        raise RuntimeError(f"Policy {policy_id} exceeded item pagination bound")
    return PolicySnapshot(version=version, items=tuple(items))


def _load_latest_loan_book_from_repo(
    repo: Any,
    workspace_id: UUID,
    *,
    max_as_of: date | None = None,
) -> Any | None:
    from risk.desk.contracts import LoanBook

    page = repo.page("loan_books", workspace_id, cursor=None, limit=20)
    items = page.get("items") or []
    if not items:
        return None
    if max_as_of is not None:
        for raw in items:
            book = LoanBook.model_validate(raw)
            if book.as_of <= max_as_of:
                return book
    return LoanBook.model_validate(items[0])


def _load_or_score_marginability(
    effective_as_of: date,
    *,
    inp: Mapping[str, Any],
    ohlcv: Any,
    delisted_ohlcv: Any,
    benchmark_ohlcv: Any,
    events: Any,
    financials: Any,
    lists: Any,
    universe_history: Any,
    m_cfg: dict[str, Any],
) -> tuple[Any, str]:
    import pandas as pd
    from risk.marginability.score import DEFAULT_MODEL_PATH, SCORE_COLUMNS, load_model_bundle, score_today

    if "scores" in inp and inp["scores"] is not None:
        return inp["scores"], str(inp.get("model_version") or "injected")

    model_bundle = inp.get("model_bundle")
    model_path = Path(inp.get("model_path", DEFAULT_MODEL_PATH))
    if model_bundle is None:
        if not model_path.is_file():
            return pd.DataFrame(columns=SCORE_COLUMNS), "unavailable"
        model_bundle = load_model_bundle(model_path)

    model_version = str(
        model_bundle.get("model_version")
        or model_bundle.get("version")
        or model_bundle.get("trained_at")
        or model_bundle.get("model_name")
        or "marginability-v1"
    )
    scores_df = score_today(
        effective_as_of,
        model_bundle=model_bundle,
        ohlcv=ohlcv,
        delisted_ohlcv=delisted_ohlcv,
        benchmark_ohlcv=benchmark_ohlcv,
        events=events,
        financials=financials,
        lists=lists,
        universe_history=universe_history,
        cfg=m_cfg,
    )
    return scores_df, model_version


_UNSET: Any = object()


# ---------------------------------------------------------------------------
# Core Task 6 interface: build_desk_state
# ---------------------------------------------------------------------------
def build_desk_state(
    as_of: date,
    *,
    workspace_id: UUID,
    job_id: UUID | None = None,
    dry_run: bool = False,
    repo: Any | None = None,
    inputs: Mapping[str, Any] | None = None,
    risk_cfg: Mapping[str, Any] | None = None,
    desk_cfg: Mapping[str, Any] | None = None,
    current_policy: Any | None = None,
    existing_book: Any | None = None,
    now: datetime | None = None,
    expected_policy_id: UUID | None = None,
    expected_source_run_id: UUID | None = _UNSET,
    historical_policy_only: bool = False,
    memo_use_llm: bool = False,
    memo_capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build (and optionally publish) full-universe desk state for ``workspace_id`` at ``as_of``.

    ``memo_capture`` (evaluation only) receives the exact daily-memo inputs this run would use.

    - Reports stale full-market sessions without stamping them as ``as_of``.
    - Computes proposals (when ``job_id is None``), frozen synthetic loan book, approved-policy
      call snapshot, and prebuilt immutable export artifacts (never downloadable until registered).
    - Publishes atomically via compare-and-swap ``desk_publish_run`` unless ``dry_run=True``.
    """
    import pandas as pd

    from ingestion.disclosures import DEFAULT_EVENTS_PATH, DEFAULT_FINANCIALS_PATH
    from ingestion.full_market import (
        DEFAULT_DATA_DIR,
        DEFAULT_UNIVERSE_HISTORY_PATH,
        load_full_market,
        load_universe_history,
    )
    from ingestion.margin_lists.store import DEFAULT_LISTS_PATH, load_lists
    from risk.config import load_risk_config, load_universe_config
    from risk.desk.calls import build_call_list, extract_held_price_observations, freeze_synthetic_loan_book
    from risk.desk.contracts import (
        EXPORT_SCHEMA_VERSION,
        PolicySnapshot,
        PolicySourceKind,
        PolicyVersion,
        UTC,
        ensure_utc,
    )
    from risk.desk.export import build_export, encode_artifact_files
    from risk.desk.proposals import (
        TIER_SNAPSHOT_COLUMNS,
        _index_causal_disclosures,
        _normalize_model_top_reasons,
        _official_list_coverage_at,
        build_initial_policy,
        build_proposals,
        build_tier_snapshot,
        load_desk_workflow_config,
        official_ineligibility_details_at,
    )
    from risk.desk.repository import DeskRepository
    from risk.marginability import load_marginability_config
    from risk.marginability.features import _load_benchmark_ohlcv, _load_delisted_ohlcv
    from risk.marginability.labels import DEFAULT_DELISTED_PATH

    requested_as_of = _to_date(as_of)
    ws_uuid = workspace_id if isinstance(workspace_id, UUID) else UUID(str(workspace_id))
    job_uuid = None if job_id is None else (job_id if isinstance(job_id, UUID) else UUID(str(job_id)))
    is_recompute = (job_uuid is not None) or bool(historical_policy_only)
    ts_now = ensure_utc(now) if now is not None else datetime.now(UTC)

    inp = dict(inputs or {})
    r_cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    d_cfg = dict(desk_cfg) if desk_cfg is not None else load_desk_workflow_config()
    u_cfg = dict(inp["universe_cfg"]) if inp.get("universe_cfg") is not None else load_universe_config()
    m_cfg = dict(inp["marginability_cfg"]) if inp.get("marginability_cfg") is not None else load_marginability_config()

    config_hash = _canonical_sha256({"risk": r_cfg, "desk": d_cfg, "marginability": m_cfg})

    lookback_days = int((m_cfg.get("features") or {}).get("price_lookback_days", 420))
    load_start = requested_as_of - timedelta(days=lookback_days)
    injected_ohlcv = "ohlcv" in inp and inp["ohlcv"] is not None

    ohlcv = inp["ohlcv"] if injected_ohlcv else load_full_market(load_start, requested_as_of, data_dir=DEFAULT_DATA_DIR)
    latest_session = _latest_market_session(ohlcv, requested_as_of)
    if latest_session is None:
        raise ValueError(f"No full-market OHLCV observations available on or before {requested_as_of.isoformat()}")

    effective_as_of = latest_session
    is_stale_session = effective_as_of < requested_as_of
    session_lag_days = (requested_as_of - effective_as_of).days

    if is_stale_session and not dry_run:
        raise ValueError(
            f"Stale full-market session: requested as_of={requested_as_of.isoformat()} "
            f"but latest market session is {effective_as_of.isoformat()} ({session_lag_days} day(s) behind)"
        )

    # Strictly bound OHLCV to effective_as_of (zero look-ahead; never stamp stale session as today).
    ohlcv_cut = ohlcv.copy()
    ohlcv_dates = pd.to_datetime(ohlcv_cut["date"], errors="coerce").dt.date
    ohlcv_cut = ohlcv_cut.loc[ohlcv_dates.notna() & (ohlcv_dates <= effective_as_of)].copy()

    lists = inp["lists"] if ("lists" in inp and inp["lists"] is not None) else load_lists(DEFAULT_LISTS_PATH)
    universe_history = (
        inp["universe_history"]
        if ("universe_history" in inp and inp["universe_history"] is not None)
        else load_universe_history(DEFAULT_UNIVERSE_HISTORY_PATH)
    )
    if "delisted_ohlcv" in inp and inp["delisted_ohlcv"] is not None:
        delisted_ohlcv = inp["delisted_ohlcv"]
    elif injected_ohlcv:
        delisted_ohlcv = pd.DataFrame()
    else:
        delisted_ohlcv = _load_delisted_ohlcv(load_start, effective_as_of, path=DEFAULT_DELISTED_PATH)

    if "benchmark_ohlcv" in inp and inp["benchmark_ohlcv"] is not None:
        benchmark_ohlcv = inp["benchmark_ohlcv"]
    elif injected_ohlcv:
        benchmark_ohlcv = pd.DataFrame()
    else:
        benchmark_ohlcv = _load_benchmark_ohlcv(load_start, effective_as_of)

    if "events" in inp and inp["events"] is not None:
        events = inp["events"]
    elif injected_ohlcv:
        events = pd.DataFrame()
    else:
        events = pd.read_csv(DEFAULT_EVENTS_PATH, dtype=str).fillna("") if DEFAULT_EVENTS_PATH.exists() else pd.DataFrame()

    if "financials" in inp and inp["financials"] is not None:
        financials = inp["financials"]
    elif injected_ohlcv:
        financials = pd.DataFrame()
    else:
        financials = pd.read_csv(DEFAULT_FINANCIALS_PATH) if DEFAULT_FINANCIALS_PATH.exists() else pd.DataFrame()

    tier_inputs = {
        "ohlcv": ohlcv_cut,
        "delisted_ohlcv": delisted_ohlcv,
        "benchmark_ohlcv": benchmark_ohlcv,
        "events": events,
        "financials": financials,
        "lists": lists,
        "universe_history": universe_history,
        "universe_cfg": u_cfg,
        "marginability_cfg": m_cfg,
        "data_mode": inp.get("data_mode"),
    }
    tiers = build_tier_snapshot(effective_as_of, inputs=tier_inputs, risk_cfg=r_cfg)
    data_mode = (
        str(tiers["data_mode"].iloc[0])
        if (not tiers.empty and "data_mode" in tiers.columns and pd.notna(tiers["data_mode"].iloc[0]))
        else "eod_close_proxy"
    )

    scores, model_version = _load_or_score_marginability(
        effective_as_of,
        inp=inp,
        ohlcv=ohlcv_cut,
        delisted_ohlcv=delisted_ohlcv,
        benchmark_ohlcv=benchmark_ohlcv,
        events=events,
        financials=financials,
        lists=lists,
        universe_history=universe_history,
        m_cfg=m_cfg,
    )

    active_repo = repo
    if active_repo is None and not dry_run:
        active_repo = DeskRepository()

    # Resolve target approved policy (never overwrite demo approvals) or bootstrap v1,
    # and capture the workspace's expected evidence revision (source_run_id) for atomic CAS.
    policy_snapshot: PolicySnapshot | None = current_policy
    resolved_expected_policy_id: UUID | None = (
        None
        if expected_policy_id is None
        else (expected_policy_id if isinstance(expected_policy_id, UUID) else UUID(str(expected_policy_id)))
    )
    resolved_expected_source_run_id: UUID | None = None
    explicit_source_run = expected_source_run_id is not _UNSET
    if explicit_source_run:
        resolved_expected_source_run_id = (
            None
            if expected_source_run_id is None
            else (
                expected_source_run_id
                if isinstance(expected_source_run_id, UUID)
                else UUID(str(expected_source_run_id))
            )
        )
    bootstrap_policy_payload: dict[str, Any] | None = None

    ws_row: Mapping[str, Any] | None = None
    if active_repo is not None:
        ws_page = active_repo.page("workspaces", ws_uuid, cursor=None, limit=1)
        ws_items = ws_page.get("items") or []
        if not ws_items:
            raise ValueError(f"Workspace {ws_uuid} not found")
        ws_row = ws_items[0]
        ws_source_run_id = UUID(str(ws_row["source_run_id"])) if ws_row.get("source_run_id") else None
        if not explicit_source_run:
            resolved_expected_source_run_id = ws_source_run_id
        elif resolved_expected_source_run_id != ws_source_run_id:
            raise ValueError(
                f"Workspace evidence revision changed concurrently: expected source_run_id "
                f"{resolved_expected_source_run_id}, actual {ws_source_run_id}"
            )

    if policy_snapshot is not None:
        if resolved_expected_policy_id is None:
            resolved_expected_policy_id = policy_snapshot.version.id
    elif ws_row is not None:
        if ws_row.get("current_policy_id"):
            ws_current_policy_id = UUID(str(ws_row["current_policy_id"]))
            if resolved_expected_policy_id is None:
                resolved_expected_policy_id = ws_current_policy_id
            elif resolved_expected_policy_id != ws_current_policy_id:
                raise ValueError(
                    f"Workspace policy changed concurrently: expected {resolved_expected_policy_id}, "
                    f"actual {ws_current_policy_id}"
                )
            policy_snapshot = _load_policy_snapshot_from_repo(active_repo, ws_uuid, ws_current_policy_id)

    if policy_snapshot is None:
        bootstrap_pol_id = uuid5(NAMESPACE_URL, f"desk:bootstrap-policy:{ws_uuid}:{effective_as_of.isoformat()}")
        v1_items = build_initial_policy(
            effective_as_of,
            tiers,
            lists,
            workspace_id=ws_uuid,
            policy_id=bootstrap_pol_id,
            risk_cfg=r_cfg,
        )
        v1_version = PolicyVersion(
            workspace_id=ws_uuid,
            id=bootstrap_pol_id,
            version=1,
            parent_id=None,
            batch_id=None,
            as_of=effective_as_of,
            approved_by=None,
            approved_at=datetime(effective_as_of.year, effective_as_of.month, effective_as_of.day, 0, 0, 0, tzinfo=UTC),
            source_kind=PolicySourceKind.BOOTSTRAP,
        )
        policy_snapshot = PolicySnapshot(version=v1_version, items=tuple(v1_items))
        bootstrap_policy_payload = {
            "id": str(bootstrap_pol_id),
            "as_of": effective_as_of.isoformat(),
            "items": [
                {"exchange": it.exchange, "ticker": it.ticker, "ratio_pct": f"{it.ratio_pct:.2f}"}
                for it in v1_items
            ],
        }

    # Resolve frozen synthetic loan book (reuse existing workspace book across policy changes).
    loan_book = existing_book
    if loan_book is None and active_repo is not None:
        loan_book = _load_latest_loan_book_from_repo(active_repo, ws_uuid, max_as_of=effective_as_of)
    if loan_book is None:
        scorecard = _build_scorecard_from_tiers(tiers, u_cfg)
        loan_book = freeze_synthetic_loan_book(
            scorecard,
            base_as_of=effective_as_of,
            base_prices=ohlcv_cut,
            workspace_id=ws_uuid,
            risk_cfg=r_cfg,
            num_accounts=inp.get("num_accounts"),
            created_at=ts_now,
        )

    # Canonical input hash & as-of bounded run evidence.
    inelig_details = official_ineligibility_details_at(lists, as_of=effective_as_of)
    inelig_records = [
        {
            "exchange": ex,
            "ticker": tk,
            "announce_date": info["announce_date"],
            "effective_date": info["effective_date"],
            "list_type": info["list_type"],
            "reason_code": info["reason_code"],
            "reason_text": info["reason_text"],
            "source_url": info["source_url"],
        }
        for (ex, tk), info in sorted(inelig_details.items())
    ]
    official_list_coverage = sorted(_official_list_coverage_at(lists, effective_as_of))

    import math
    import numpy as np

    tier_records: list[dict[str, Any]] = []
    if not tiers.empty:
        tier_cols = [c for c in TIER_SNAPSHOT_COLUMNS if c != "as_of" and c in tiers.columns]
        sorted_tiers = tiers.sort_values([c for c in ("exchange", "ticker") if c in tiers.columns], kind="mergesort")
        for _, row in sorted_tiers[tier_cols].iterrows():
            rec: dict[str, Any] = {}
            for col in tier_cols:
                val = row[col]
                if val is None or isinstance(val, (bool, np.bool_)):
                    rec[col] = "" if val is None else bool(val)
                elif isinstance(val, (int, np.integer)):
                    rec[col] = int(val)
                elif isinstance(val, (float, np.floating)):
                    fval = float(val)
                    rec[col] = fval if math.isfinite(fval) else ""
                elif pd.isna(val):
                    rec[col] = ""
                else:
                    rec[col] = val
            tier_records.append(rec)
    tier_digest = _canonical_sha256(tier_records)

    score_records: list[dict[str, Any]] = []
    if scores is not None and not scores.empty and {"exchange", "ticker", "p_ineligible_next"}.issubset(scores.columns):
        sorted_scores = scores.sort_values(["exchange", "ticker"], kind="mergesort")
        has_top_reasons = "top_reasons" in sorted_scores.columns
        for _, row in sorted_scores.iterrows():
            raw_p = row.get("p_ineligible_next")
            p_val: float | None
            if raw_p is None or isinstance(raw_p, bool):
                p_val = None
            else:
                try:
                    pf = float(raw_p)
                    p_val = pf if math.isfinite(pf) else None
                except (TypeError, ValueError):
                    p_val = None
            score_records.append(
                {
                    "exchange": str(row.get("exchange") or "").strip(),
                    "ticker": str(row.get("ticker") or "").strip().upper(),
                    "p_ineligible_next": p_val,
                    "top_reasons": _normalize_model_top_reasons(row.get("top_reasons")) if has_top_reasons else [],
                }
            )
    score_digest = _canonical_sha256(score_records)

    prop_cfg = d_cfg.get("proposals") if isinstance(d_cfg.get("proposals"), Mapping) else d_cfg
    disc_lookback = int((prop_cfg or {}).get("disclosure_lookback_days", 90))
    max_disc = int((prop_cfg or {}).get("max_disclosures_per_ticker", 5))
    causal_disclosures = _index_causal_disclosures(
        events,
        effective_as_of,
        lookback_days=disc_lookback,
        max_per_ticker=max_disc,
    )
    disclosure_digest = _canonical_sha256(causal_disclosures)

    # Build proposals on daily publish; skip proposal refresh on approval call-recompute / historical jobs.
    proposal_drafts = None
    proposal_rows: list[dict[str, Any]] | None = None
    if not is_recompute:
        proposal_drafts = build_proposals(
            effective_as_of,
            tiers,
            scores,
            lists,
            events,
            policy_snapshot,
            d_cfg,
            risk_cfg=r_cfg,
        )
        proposal_rows = [draft.to_rpc_row() for draft in proposal_drafts]

    held_price_records = extract_held_price_observations(
        effective_as_of,
        loan_book.accounts,
        ohlcv_cut,
        policy_snapshot,
    )
    held_price_digest = _canonical_sha256(held_price_records)

    hash_payload: dict[str, Any] = {
        "effective_as_of": effective_as_of.isoformat(),
        "config_hash": config_hash,
        "model_version": model_version,
        "data_mode": data_mode,
        "tier_digest": tier_digest,
        "score_digest": score_digest,
        "disclosure_digest": disclosure_digest,
        "held_price_digest": held_price_digest,
        "official_ineligible": inelig_records,
        "official_list_coverage": official_list_coverage,
    }
    if not is_recompute:
        hash_payload["base_policy_id"] = str(policy_snapshot.version.id)
        hash_payload["proposal_digest"] = _canonical_sha256(proposal_rows)
    else:
        hash_payload["target_policy_id"] = str(policy_snapshot.version.id)
    input_hash = _canonical_sha256(hash_payload)
    run_id = uuid5(NAMESPACE_URL, f"desk:run:{ws_uuid}:{effective_as_of.isoformat()}:{input_hash}")
    if active_repo is not None:
        existing_run_page = active_repo.page(
            "desk_runs",
            ws_uuid,
            cursor=None,
            limit=1,
            filters={"as_of": effective_as_of, "input_hash": input_hash},
        )
        existing_runs = existing_run_page.get("items") or []
        if existing_runs and existing_runs[0].get("id"):
            run_id = UUID(str(existing_runs[0]["id"]))

    # Reuse existing workspace call_snapshot ID/timestamp (e.g., cloned demo snapshot) so
    # prebuilt export manifests always bind to the persisted snapshot ID.
    existing_snapshot_id: UUID | None = None
    snapshot_created_at = ts_now
    if active_repo is not None:
        existing_snap_page = active_repo.page(
            "call_snapshots",
            ws_uuid,
            cursor=None,
            limit=1,
            filters={
                "as_of": effective_as_of,
                "policy_id": policy_snapshot.version.id,
                "book_id": loan_book.id,
                "run_id": run_id,
            },
        )
        existing_snaps = existing_snap_page.get("items") or []
        if existing_snaps and existing_snaps[0].get("id"):
            existing_snap = existing_snaps[0]
            existing_snapshot_id = UUID(str(existing_snap["id"]))
            raw_snap_ts = existing_snap.get("created_at")
            if raw_snap_ts:
                norm_ts = str(raw_snap_ts).strip().replace("Z", "+00:00").replace("z", "+00:00")
                snapshot_created_at = ensure_utc(datetime.fromisoformat(norm_ts))

    # Compute account early-warning snapshot strictly under the approved policy.
    # For queued approval recompute jobs (job_id is not None), allow post-session human
    # approved_at timestamps on approved_batch policies (e.g., daytime or weekend approvals
    # referencing the latest completed EOD session) while keeping strict backtest defaults.
    call_snapshot = build_call_list(
        effective_as_of,
        loan_book.accounts,
        ohlcv_cut,
        policy_snapshot,
        r_cfg,
        d_cfg,
        book_id=loan_book.id,
        run_id=run_id,
        snapshot_id=existing_snapshot_id,
        data_mode=inp.get("data_mode"),
        created_at=snapshot_created_at,
        allow_post_session_approval=(
            is_recompute and policy_snapshot.version.source_kind == PolicySourceKind.APPROVED_BATCH
        ),
    )

    # Prebuild immutable export artifacts (never downloadable until registered in exports).
    export_artifacts_payload: list[dict[str, Any]] = []
    if historical_policy_only:
        if not (
            policy_snapshot.version.source_kind == PolicySourceKind.APPROVED_BATCH
            and policy_snapshot.version.batch_id is not None
            and policy_snapshot.version.as_of == call_snapshot.as_of
        ):
            raise ValueError(
                f"historical_policy_only requires an approved_batch policy matching call snapshot as_of "
                f"({call_snapshot.as_of.isoformat()})"
            )
        hist_artifact = build_export(
            policy_snapshot,
            call_snapshot,
            batch_id=policy_snapshot.version.batch_id,
            schema_version=EXPORT_SCHEMA_VERSION,
            config_hash=config_hash,
            model_version=model_version,
            historical_policy=True,
            created_at=snapshot_created_at,
        )
        export_artifacts_payload.append(
            {
                "id": str(hist_artifact.id),
                "package_kind": hist_artifact.package_kind.value,
                "batch_id": str(hist_artifact.batch_id),
                "policy_id": str(hist_artifact.policy_id),
                "call_snapshot_id": str(hist_artifact.call_snapshot_id),
                "schema_version": hist_artifact.schema_version,
                "files": encode_artifact_files(hist_artifact.files),
                "manifest": hist_artifact.manifest,
            }
        )
    else:
        call_only_artifact = build_export(
            policy_snapshot,
            call_snapshot,
            batch_id=None,
            schema_version=EXPORT_SCHEMA_VERSION,
            config_hash=config_hash,
            model_version=model_version,
            created_at=snapshot_created_at,
        )
        export_artifacts_payload.append(
            {
                "id": str(call_only_artifact.id),
                "package_kind": call_only_artifact.package_kind.value,
                "batch_id": None,
                "policy_id": str(call_only_artifact.policy_id),
                "call_snapshot_id": str(call_only_artifact.call_snapshot_id),
                "schema_version": call_only_artifact.schema_version,
                "files": encode_artifact_files(call_only_artifact.files),
                "manifest": call_only_artifact.manifest,
            }
        )

        if (
            policy_snapshot.version.source_kind == PolicySourceKind.APPROVED_BATCH
            and policy_snapshot.version.batch_id is not None
            and policy_snapshot.version.as_of == call_snapshot.as_of
        ):
            for historical_flag in (False, True):
                batch_artifact = build_export(
                    policy_snapshot,
                    call_snapshot,
                    batch_id=policy_snapshot.version.batch_id,
                    schema_version=EXPORT_SCHEMA_VERSION,
                    config_hash=config_hash,
                    model_version=model_version,
                    historical_policy=historical_flag,
                    created_at=snapshot_created_at,
                )
                export_artifacts_payload.append(
                    {
                        "id": str(batch_artifact.id),
                        "package_kind": batch_artifact.package_kind.value,
                        "batch_id": str(batch_artifact.batch_id),
                        "policy_id": str(batch_artifact.policy_id),
                        "call_snapshot_id": str(batch_artifact.call_snapshot_id),
                        "schema_version": batch_artifact.schema_version,
                        "files": encode_artifact_files(batch_artifact.files),
                        "manifest": batch_artifact.manifest,
                    }
                )

    evidence = {
        "requested_as_of": requested_as_of.isoformat(),
        "effective_as_of": effective_as_of.isoformat(),
        "latest_market_session": latest_session.isoformat(),
        "is_stale_session": is_stale_session,
        "session_lag_days": session_lag_days,
        "official_ineligible": inelig_records,
        "tier_count": int(len(tiers)),
        "scored_count": int(len(scores)) if scores is not None else 0,
    }

    summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "workspace_id": str(ws_uuid),
        "job_id": str(job_uuid) if job_uuid is not None else None,
        "requested_as_of": requested_as_of.isoformat(),
        "effective_as_of": effective_as_of.isoformat(),
        "latest_market_session": latest_session.isoformat(),
        "is_stale_session": is_stale_session,
        "session_lag_days": session_lag_days,
        "data_mode": data_mode,
        "call_data_mode": call_snapshot.data_mode,
        "model_version": model_version,
        "policy_id": str(policy_snapshot.version.id),
        "policy_version": int(policy_snapshot.version.version),
        "counts": {
            "tiers": int(len(tiers)),
            "policy_items": len(policy_snapshot.items),
            "proposals": len(proposal_rows) if proposal_rows is not None else 0,
            "loan_accounts": len(loan_book.accounts),
            "call_rows": len(call_snapshot.rows),
            "call_warnings": len(call_snapshot.warning_rows),
            "call_data_missing": len(call_snapshot.data_missing_rows),
            "export_artifacts": len(export_artifacts_payload),
        },
        "hashes": {
            "config_hash": config_hash,
            "input_hash": input_hash,
            "loan_book_hash": loan_book.content_hash,
            "call_snapshot_hash": call_snapshot.content_hash,
        },
    }

    memo_eligible = job_uuid is None and not historical_policy_only and proposal_rows is not None
    memo_kwargs = dict(
        workspace_id=ws_uuid,
        as_of=call_snapshot.as_of,
        run_id=run_id,
        policy_id=policy_snapshot.version.id,
        policy_as_of=policy_snapshot.version.as_of,
        policy_approved_at=policy_snapshot.version.approved_at,
        proposals=proposal_rows,
        call_rows=call_snapshot.rows,
        lists=lists,
        events=events,
        use_llm=bool(memo_use_llm),
    )

    if memo_capture is not None and memo_eligible:
        memo_capture.update(memo_kwargs)

    if dry_run:
        if memo_capture is not None:
            # Evaluation capture: the caller builds the memo itself (with its own retriever); building it
            # here too would be wasted work and could reach the network through a hybrid retriever.
            summary["memo"] = {"status": "captured" if memo_eligible else "not_eligible"}
        elif memo_eligible:
            summary["memo"] = publish_daily_memo(repo=None, dry_run=True, **memo_kwargs)
        return summary

    assert active_repo is not None
    lifecycle_cfg = d_cfg.get("lifecycle") if isinstance(d_cfg.get("lifecycle"), Mapping) else {}
    max_retained_artifacts = max(1, int((lifecycle_cfg or {}).get("max_retained_artifacts_per_workspace", 50)))
    publish_payload: dict[str, Any] = {
        "run": {
            "id": str(run_id),
            "as_of": effective_as_of.isoformat(),
            "input_hash": input_hash,
            "evidence": evidence,
            "data_mode": data_mode,
            "model_version": model_version,
            "config_hash": config_hash,
        },
        "loan_book": {
            "id": str(loan_book.id),
            "as_of": loan_book.as_of.isoformat(),
            "source_kind": loan_book.source_kind.value,
            "seed": loan_book.seed,
            "accounts": loan_book.accounts,
            "content_hash": loan_book.content_hash,
        },
        "call_snapshot": {
            "id": str(call_snapshot.id),
            "as_of": call_snapshot.as_of.isoformat(),
            "policy_id": str(call_snapshot.policy_id),
            "data_mode": call_snapshot.data_mode,
            "ltv_basis": call_snapshot.ltv_basis.value,
            "stress_sessions": call_snapshot.stress_sessions,
            "rows": [r.model_dump(mode="json") for r in call_snapshot.rows],
            "content_hash": call_snapshot.content_hash,
        },
        "export_artifacts": export_artifacts_payload,
        "max_retained_artifacts": max_retained_artifacts,
    }
    if bootstrap_policy_payload is not None:
        publish_payload["bootstrap_policy"] = bootstrap_policy_payload
    if proposal_rows is not None:
        publish_payload["proposals"] = proposal_rows
    if job_uuid is not None:
        publish_payload["job_id"] = str(job_uuid)

    published = active_repo.rpc(
        "desk_publish_run",
        {
            "p_workspace_id": ws_uuid,
            "p_payload": publish_payload,
            "p_expected_policy_id": resolved_expected_policy_id,
            "p_expected_source_run_id": resolved_expected_source_run_id,
        },
    )
    summary["published"] = published
    if memo_eligible:
        summary["memo"] = publish_daily_memo(repo=active_repo, dry_run=False, **memo_kwargs)
    return summary


# ---------------------------------------------------------------------------
# Daily memo (Phase 4 Task 4): deterministic Vietnamese memo after each EOD run
# ---------------------------------------------------------------------------
def publish_daily_memo(
    *,
    repo: Any | None,
    workspace_id: UUID,
    as_of: date,
    run_id: UUID,
    policy_id: UUID,
    proposals: Any,
    call_rows: Any,
    lists: Any,
    events: Any,
    use_llm: bool = False,
    dry_run: bool = False,
    retriever: Any | None = None,
    policy_as_of: date | None = None,
    policy_approved_at: Any = None,
) -> dict[str, Any]:
    """Build the day's memo from the run's own inputs and publish it via ``desk_publish_memo``.

    Deterministic template by default (``use_llm=False``). The SQL function never overwrites a
    human-edited demo draft. Failures are reported in the result and never undo the published run.
    """
    from risk.desk.memo import (
        InsufficientRegulatoryEvidence,
        _to_vn_business_date,
        build_memo_context,
        generate_daily_memo,
        memo_publish_payload,
    )

    # Point-in-time: a policy that took effect or was approved after the session never feeds its memo.
    approved_on = _to_vn_business_date(policy_approved_at) if policy_approved_at is not None else None
    if (policy_as_of is not None and policy_as_of > as_of) or (approved_on is not None and approved_on > as_of):
        return {"status": "skipped", "skip_reason": "policy_after_as_of"}

    try:
        ctx = build_memo_context(
            as_of,
            proposals=list(proposals or []),
            # The EOD job cannot see the session's human decisions: the memo says so instead of "0".
            decisions=None,
            call_rows=list(call_rows or []),
            call_rows_as_of=as_of,
            disclosures=events if events is not None and len(events) else None,
            official_lists=lists,
            retriever=retriever,
        )
        result = generate_daily_memo(ctx, use_llm=use_llm)
    except Exception as exc:  # noqa: BLE001 - the run is already published; report, do not fail the EOD job
        return {"status": "failed", "error": type(exc).__name__, "message": str(exc)[:300]}

    if isinstance(result, InsufficientRegulatoryEvidence):
        return {"status": "insufficient_regulatory_evidence", "message": result.message,
                "citation_errors": len(result.citation_errors), "rejected_numbers": len(result.rejected_numbers)}

    summary: dict[str, Any] = {
        "status": "dry_run" if dry_run else "built",
        "source_kind": result.source_kind.value,
        "sections": len(result.sections),
        "citations": len(result.citations),
        "guard_passed": bool(result.guard_meta.guard_passed),
    }
    if dry_run:
        return summary

    payload = memo_publish_payload(
        result,
        run_id=run_id,
        policy_id=policy_id,
        actor_role="system",
        # Deterministic key per workspace/session/run: a re-run of the same EOD job replays, never duplicates.
        idempotency_key=uuid5(NAMESPACE_URL, f"desk:daily-memo:{workspace_id}:{as_of.isoformat()}:{run_id}"),
    )
    try:
        published = repo.rpc("desk_publish_memo", {"p_workspace_id": workspace_id, "p_payload": payload})
    except Exception as exc:  # noqa: BLE001
        return {**summary, "status": "failed", "error": type(exc).__name__, "message": str(exc)[:300]}
    published = published if isinstance(published, dict) else {}
    summary.update({
        "status": "skipped" if published.get("skipped") else ("replayed" if published.get("replayed") else "published"),
        "memo_id": published.get("memo_id"),
        "skip_reason": published.get("skip_reason"),
    })
    return summary


# ---------------------------------------------------------------------------
# EOD orchestrator (system first, then active demo) & queued job worker
# ---------------------------------------------------------------------------
def publish_daily_eod(
    as_of: date,
    *,
    repo: Any | None = None,
    dry_run: bool = False,
    inputs: Mapping[str, Any] | None = None,
    memo_use_llm: bool = False,
) -> dict[str, Any]:
    """Complete the ``system`` workspace run first, then refresh the active ``demo`` workspace.

    Each fresh EOD run also publishes that workspace's daily memo (deterministic by default)."""
    from risk.desk.repository import DeskRepository

    active_repo = repo if repo is not None else DeskRepository()
    sys_ws = active_repo.get_system_workspace()
    if sys_ws is None:
        raise RuntimeError("System workspace is not initialized in Supabase; run initial bootstrap first.")

    sys_result = build_desk_state(
        as_of,
        workspace_id=UUID(str(sys_ws["id"])),
        dry_run=dry_run,
        repo=active_repo,
        inputs=inputs,
        memo_use_llm=memo_use_llm,
    )

    demo_result: dict[str, Any] | None = None
    demo_ws = active_repo.get_active_demo_workspace()
    if demo_ws is not None:
        demo_result = build_desk_state(
            as_of,
            workspace_id=UUID(str(demo_ws["id"])),
            dry_run=dry_run,
            repo=active_repo,
            inputs=inputs,
            memo_use_llm=memo_use_llm,
        )

    return {"system": sys_result, "demo": demo_result}


def process_queued_job(
    job_id: UUID | None = None,
    *,
    repo: Any | None = None,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Claim one queued desk job atomically and recompute its call snapshot + export artifacts."""
    from risk.desk.contracts import PolicySourceKind, today_vn
    from risk.desk.repository import DeskRepository

    active_repo = repo if repo is not None else DeskRepository()
    claim = active_repo.rpc("desk_claim_job", {"p_job_id": job_id})
    if not isinstance(claim, Mapping) or not claim.get("claimed"):
        return {"claimed": False, "claim": claim}

    job = claim["job"]
    claimed_job_id = UUID(str(job["id"]))
    ws_id = UUID(str(job["workspace_id"]))
    job_payload = job.get("payload") or {}
    policy_ver = claim.get("policy_version") or {}
    ws_obj = claim.get("workspace") if isinstance(claim.get("workspace"), Mapping) else {}
    policy_as_of_raw = policy_ver.get("as_of") if isinstance(policy_ver, Mapping) else None
    job_as_of_raw = job_payload.get("as_of")
    if policy_as_of_raw and job_as_of_raw:
        target_as_of = max(_to_date(policy_as_of_raw), _to_date(job_as_of_raw))
    elif policy_as_of_raw:
        target_as_of = _to_date(policy_as_of_raw)
    elif job_as_of_raw:
        target_as_of = _to_date(job_as_of_raw)
    else:
        target_as_of = today_vn()

    raw_job_policy_id = job_payload.get("policy_id")
    job_policy_id = UUID(str(raw_job_policy_id)) if raw_job_policy_id else None
    raw_current_policy_id = (
        policy_ver.get("id")
        if isinstance(policy_ver, Mapping) and policy_ver.get("id")
        else ws_obj.get("current_policy_id")
    )
    current_policy_id = UUID(str(raw_current_policy_id)) if raw_current_policy_id else None
    if "source_run_id" in ws_obj:
        raw_current_source_run_id = ws_obj.get("source_run_id")
        current_source_run_id: Any = UUID(str(raw_current_source_run_id)) if raw_current_source_run_id else None
    else:
        current_source_run_id = _UNSET

    try:
        historical_result: dict[str, Any] | None = None
        if job_policy_id is not None and current_policy_id is not None and job_policy_id != current_policy_id:
            job_policy = _load_policy_snapshot_from_repo(active_repo, ws_id, job_policy_id)
            if (
                job_policy.version.source_kind == PolicySourceKind.APPROVED_BATCH
                and job_policy.version.batch_id is not None
            ):
                historical_result = build_desk_state(
                    job_policy.version.as_of,
                    workspace_id=ws_id,
                    job_id=None,
                    dry_run=False,
                    repo=active_repo,
                    inputs=inputs,
                    current_policy=job_policy,
                    expected_policy_id=current_policy_id,
                    expected_source_run_id=current_source_run_id,
                    historical_policy_only=True,
                )

        result = build_desk_state(
            target_as_of,
            workspace_id=ws_id,
            job_id=claimed_job_id,
            dry_run=False,
            repo=active_repo,
            inputs=inputs,
            expected_policy_id=current_policy_id,
            expected_source_run_id=current_source_run_id,
        )
    except Exception as exc:  # noqa: BLE001
        active_repo.rpc(
            "desk_complete_job",
            {
                "p_job_id": claimed_job_id,
                "p_status": "failed",
                "p_error": f"{type(exc).__name__}: desk refresh failed",
            },
        )
        raise
    out: dict[str, Any] = {"claimed": True, "job_id": str(claimed_job_id), "result": result}
    if historical_result is not None:
        out["historical_result"] = historical_result
    return out


def _write_github_output(values: Mapping[str, str]) -> None:
    out_path = os.getenv("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    with Path(out_path).open("a", encoding="utf-8") as fh:
        for k, v in values.items():
            fh.write(f"{k}={v}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and publish Phase 3 Risk Desk state.")
    parser.add_argument("--as-of", default=None, help="Business date YYYY-MM-DD (default: today Asia/Ho_Chi_Minh)")
    parser.add_argument("--workspace-id", default=None, help="Target workspace UUID (omit for daily EOD system+demo)")
    parser.add_argument("--job-id", default=None, help="Specific committed desk_jobs UUID to claim and execute")
    parser.add_argument("--claim-next-job", action="store_true", help="Claim and drain queued jobs (recovery worker)")
    parser.add_argument("--max-jobs", type=int, default=5, help="Maximum queued jobs drained per recovery run")
    parser.add_argument("--check-pending", action="store_true", help="Stdlib-only check for queued jobs before install")
    parser.add_argument("--dry-run", action="store_true", help="Compute counts/hashes without writing to Postgres")
    parser.add_argument(
        "--memo-llm",
        action="store_true",
        help="Draft the daily memo with Gemini (experimental). Default: deterministic Vietnamese template.",
    )
    args = parser.parse_args(argv)

    if args.dry_run and (args.job_id or args.claim_next_job):
        parser.error("--dry-run cannot be combined with --job-id or --claim-next-job")

    if args.check_pending:
        info = check_pending_jobs_stdlib()
        _write_github_output(
            {
                "has_pending": "true" if info["has_pending"] else "false",
                "pending_count": str(info["pending_count"]),
                "paused": "true" if info["paused"] else "false",
            }
        )
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0

    if args.job_id:
        res = process_queued_job(UUID(args.job_id))
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0

    if args.claim_next_job:
        drained = []
        for _ in range(max(1, min(int(args.max_jobs), 50))):
            step = process_queued_job(None)
            if not step.get("claimed"):
                break
            drained.append(step)
        print(json.dumps({"drained_count": len(drained), "jobs": drained}, indent=2, sort_keys=True))
        return 0

    from risk.desk.contracts import today_vn

    as_of_d = _to_date(args.as_of) if args.as_of else today_vn()
    if args.dry_run:
        ws_id = UUID(args.workspace_id) if args.workspace_id else uuid5(NAMESPACE_URL, f"desk:dry-run:{as_of_d.isoformat()}")
        res = build_desk_state(as_of_d, workspace_id=ws_id, dry_run=True, memo_use_llm=args.memo_llm)
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0

    if args.workspace_id:
        res = build_desk_state(as_of_d, workspace_id=UUID(args.workspace_id), dry_run=False,
                               memo_use_llm=args.memo_llm)
    else:
        res = publish_daily_eod(as_of_d, dry_run=False, memo_use_llm=args.memo_llm)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
