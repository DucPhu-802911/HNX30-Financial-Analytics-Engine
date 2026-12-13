"""Regression cases from the Task 2 cross-vendor review."""
from datetime import date
from decimal import Decimal
import json
import re
import uuid

import numpy as np
import pandas as pd
import pytest

from risk.config import load_risk_config
from risk.desk.contracts import ProposalAction
from risk.desk.proposals import build_initial_policy, build_proposals, build_tier_snapshot, load_desk_workflow_config
from risk.metrics import compute_point_in_time_metrics
from tests.desk.conftest import MIGRATION_SQL_PATH, SCHEMA_SQL_PATH
from tests.desk.test_proposals import _list_row, _make_policy_snapshot, _synthetic_ohlcv


@pytest.mark.parametrize("coverage", ["empty", "other_exchange", "future", "delta_only", "uncited", "verified"])
@pytest.mark.parametrize("initial", [False, True])
def test_positive_allocation_requires_exchange_list_coverage(coverage: str, initial: bool) -> None:
    as_of = date(2026, 12, 11)
    tiers = pd.DataFrame([{
        "as_of": as_of, "exchange": "HOSE", "ticker": "AAA", "risk_tier": "B",
        "suggested_margin_ratio": 40, "tier_data_available": True,
    }])
    rows = [] if coverage == "empty" else [_list_row(
        "2026-12-14" if coverage == "future" else "2026-12-10",
        "HNX" if coverage == "other_exchange" else "HOSE", "ZZZ",
        list_type="addition" if coverage == "delta_only" else "full_list",
        source_url="" if coverage == "uncited" else "https://hsx.vn/list",
    )]
    lists = pd.DataFrame(rows)
    if initial:
        item = build_initial_policy(as_of, tiers, lists)[0]
        ratio, reasons = item.ratio_pct, item.reasons
    else:
        scores = pd.DataFrame([{"exchange": "HOSE", "ticker": "AAA", "p_ineligible_next": 0.10}])
        policy = _make_policy_snapshot([("HOSE", "AAA", Decimal("0"))])
        draft = build_proposals(as_of, tiers, scores, lists, pd.DataFrame(), policy, load_desk_workflow_config())[0]
        ratio, reasons = draft.proposed_ratio_pct, draft.reasons
        assert draft.action == (ProposalAction.RESTORE if coverage == "verified" else ProposalAction.NO_CHANGE)
    assert ratio == (Decimal("40") if coverage == "verified" else Decimal("0"))
    assert any(r["code"] == "missing_official_list_coverage" for r in reasons) == (coverage != "verified")


def _proxy_snapshot(prices: pd.DataFrame, universe_cfg: dict | None = None) -> pd.DataFrame:
    universe = pd.DataFrame([
        {"ticker": tk, "exchange": ex, "valid_from": "2020-01-02", "valid_to": "", "source": "test"}
        for tk, ex in [("XYZ", "HOSE"), ("ABC", "HNX"), ("NOP", "HOSE")]
    ])
    return build_tier_snapshot(
        prices["date"].max().date(),
        inputs={"ohlcv": prices, "universe_history": universe, "lists": pd.DataFrame(),
                "universe_cfg": universe_cfg or {"hnx30": []}},
        risk_cfg=load_risk_config(),
    ).set_index("ticker")


def test_proxy_uses_as_of_exchange_band_and_benchmark() -> None:
    prices = _synthetic_ohlcv([("XYZ", "HOSE"), ("ABC", "HNX")], n_days=160, omit_volume=True)
    xyz = prices.loc[prices["ticker"] == "XYZ"]
    prices.loc[xyz.index[-1], ["close", "adj_close"]] = xyz.iloc[-2]["close"] * 0.93
    snapshot = _proxy_snapshot(prices)
    assert snapshot.loc["XYZ", "floor_streak"] == 1
    assert snapshot.loc["XYZ", "suggested_margin_ratio"] == 0
    # Even conflicting dashboard metadata must yield the same tier and metrics.
    corrected = _proxy_snapshot(prices, {"hnx30": [{"ticker": "XYZ", "exchange": "HOSE"}]})
    pd.testing.assert_series_equal(snapshot.loc["XYZ"], corrected.loc["XYZ"])
    conflicting = _proxy_snapshot(prices, {"hnx30": [{"ticker": "XYZ", "exchange": "HNX"}]})
    pd.testing.assert_series_equal(snapshot.loc["XYZ"], conflicting.loc["XYZ"])
    wide = prices.pivot(index="date", columns="ticker", values="close")
    for tk, exchange, benchmark in [("XYZ", "HOSE", "VNINDEX"), ("ABC", "HNX", "HNXINDEX")]:
        expected, _ = compute_point_in_time_metrics(
            wide[[tk, benchmark]], risk_cfg=load_risk_config(),
            universe_cfg={"hnx30": [{"ticker": tk, "exchange": exchange}]}, benchmark_col=benchmark,
        )
        assert snapshot.loc[tk, "beta_120d"] == pytest.approx(expected.iloc[-1]["beta_120d"])


@pytest.mark.parametrize("gap", ["trailing", "internal"])
def test_proxy_uses_only_observed_ticker_sessions(gap: str) -> None:
    prices = _synthetic_ohlcv([("XYZ", "HOSE"), ("ABC", "HNX")], n_days=160, omit_volume=True)
    xyz = prices.loc[prices["ticker"] == "XYZ"]
    missing = xyz.index[-10:] if gap == "trailing" else xyz.index[-15:-5]
    prices = prices.drop(index=missing)
    snapshot = _proxy_snapshot(prices)
    observed = prices.loc[prices["ticker"] == "XYZ"]
    last = observed.iloc[-1]
    assert snapshot.loc["XYZ", "close"] == last["close"]
    assert snapshot.loc["XYZ", "days_since_last_trade"] == (prices["date"].max() - last["date"]).days
    wide = prices.pivot(index="date", columns="ticker", values="close")
    expected, _ = compute_point_in_time_metrics(
        wide[["XYZ", "VNINDEX"]].dropna(subset=["XYZ"]), risk_cfg=load_risk_config(),
        universe_cfg={"hnx30": [{"ticker": "XYZ", "exchange": "HOSE"}]}, benchmark_col="VNINDEX",
    )
    for metric in ("adtv_20d_bn_vnd", "vol_20d", "amihud_20d"):
        assert snapshot.loc["XYZ", metric] == pytest.approx(expected.iloc[-1][metric])
    assert not snapshot.loc["NOP", "tier_data_available"]
    assert np.isnan(snapshot.loc["NOP", "suggested_margin_ratio"])


def test_refresh_sql_guards_freshness_and_records_applied_runs() -> None:
    for path in (MIGRATION_SQL_PATH, SCHEMA_SQL_PATH):
        sql = re.sub(r"\s+", " ", path.read_text(encoding="utf-8").lower())
        refresh = sql.split("create or replace function public.desk_refresh_proposals(", 1)[1].split("end; $$;", 1)[0]
        assert "proposal_refresh_completed" in refresh
        assert "stale desk_run" in refresh
        assert refresh.index("for update;") < refresh.index("stale desk_run") < refresh.index("for v_elem in")


def test_refresh_sql_selects_latest_policy_lineage() -> None:
    for path in (MIGRATION_SQL_PATH, SCHEMA_SQL_PATH):
        sql = re.sub(r"\s+", " ", path.read_text(encoding="utf-8").lower())
        latest = sql.split("into v_latest from public.proposals", 1)[1].split("limit 1", 1)[0]
        assert "order by" in latest
        assert not latest.split("order by", 1)[1].strip().startswith("revision desc")


def _seed_refresh(cur):
    ws, policy = uuid.uuid4(), uuid.uuid4()
    cur.execute("INSERT INTO public.workspaces (id, kind, generation) VALUES (%s, 'demo', 1)", (ws,))
    cur.execute(
        "INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind) "
        "VALUES (%s, %s, 1, '2026-12-10', 'bootstrap')", (ws, policy),
    )
    cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (policy, ws))
    cur.execute(
        "INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct) "
        "VALUES (%s, %s, 'HOSE', 'AAA', 40)", (ws, policy),
    )
    return ws, policy


def _new_run(cur, ws, day):
    run = uuid.uuid4()
    cur.execute(
        "INSERT INTO public.desk_runs (workspace_id, id, as_of, input_hash, data_mode, model_version, config_hash) "
        "VALUES (%s, %s, %s, %s, 'eod_close_proxy', 'test', 'cfg')", (ws, run, day, str(run)),
    )
    return run


def _refresh_rows(policy, day="2026-12-10", remove=False):
    return [{
        "ticker": "AAA", "exchange": "HOSE", "as_of": day, "base_policy_id": str(policy),
        "action": "remove" if remove else "no_change", "current_ratio_pct": "40.00",
        "proposed_ratio_pct": "0.00" if remove else "40.00", "p_ineligible_next": None,
        "reasons": [{"code": "regulatory", "source_url": "https://hsx.vn/aaa", "announce_date": day}] if remove else [],
    }]


def _refresh(conn, ws, run, rows):
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute("SELECT public.desk_refresh_proposals(%s, %s, %s::jsonb)", (ws, run, json.dumps(rows)))
            return cur.fetchone()[0]


def _workspace_state(cur, ws):
    state = []
    for table in ("proposals", "decisions", "batches", "batch_items", "audit_log"):
        cur.execute(f"SELECT to_jsonb(t) FROM public.{table} t WHERE workspace_id = %s ORDER BY to_jsonb(t)::text", (ws,))
        state.append(cur.fetchall())
    return state


@pytest.mark.parametrize("already_applied", [False, True])
def test_old_refresh_cannot_undo_regulatory_removal_or_submitted_work(desk_pg_db, already_applied):
    import psycopg
    from psycopg import errors

    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        with conn.cursor() as cur:
            ws, policy = _seed_refresh(cur)
            old_run = _new_run(cur, ws, "2026-12-10")
            new_run = _new_run(cur, ws, "2026-12-11")
        old_rows = _refresh_rows(policy)
        if already_applied:
            _refresh(conn, ws, old_run, old_rows)
        _refresh(conn, ws, new_run, _refresh_rows(policy, "2026-12-11", remove=True))
        with conn.cursor() as cur:
            cur.execute("SELECT id, revision FROM public.proposals WHERE workspace_id = %s AND status = 'proposed'", (ws,))
            proposal, revision = cur.fetchone()
            maker, decision, batch = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            cur.execute(
                "INSERT INTO public.decisions (workspace_id, id, proposal_id, proposal_revision, maker_id, action, ratio_pct) "
                "VALUES (%s, %s, %s, %s, %s, 'approve', 0)", (ws, decision, proposal, revision, maker),
            )
            cur.execute(
                "INSERT INTO public.batches (workspace_id, id, maker_id, base_policy_id, run_id, revision, status) "
                "VALUES (%s, %s, %s, %s, %s, 1, 'submitted')", (ws, batch, maker, policy, new_run),
            )
            cur.execute(
                "INSERT INTO public.batch_items (workspace_id, batch_id, proposal_id, decision_id) VALUES (%s, %s, %s, %s)",
                (ws, batch, proposal, decision),
            )
            cur.execute("UPDATE public.proposals SET status = 'submitted' WHERE workspace_id = %s AND id = %s", (ws, proposal))
            before = _workspace_state(cur, ws)
        if already_applied:
            result = _refresh(conn, ws, old_run, old_rows)
            assert result["unchanged"] == 1
            for key in ("created", "carried_over", "superseded", "invalidated_batches", "audit_events"):
                assert result[key] == 0
            with pytest.raises(errors.InvalidParameterValue):
                _refresh(conn, ws, old_run, _refresh_rows(policy, remove=True))
        else:
            with pytest.raises(errors.ObjectNotInPrerequisiteState, match="Stale desk_run"):
                _refresh(conn, ws, old_run, old_rows)
        with conn.cursor() as cur:
            assert _workspace_state(cur, ws) == before


def test_refresh_links_newer_rejection_after_legacy_revision_reset(desk_pg_db):
    import psycopg

    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        with conn.cursor() as cur:
            ws, old_policy = _seed_refresh(cur)
            old_run = _new_run(cur, ws, "2026-12-10")
            new_run = _new_run(cur, ws, "2026-12-11")
            next_run = _new_run(cur, ws, "2026-12-12")
            new_policy, old_proposal, rejected = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            cur.execute(
                "INSERT INTO public.policy_versions (workspace_id, id, version, as_of, source_kind) "
                "VALUES (%s, %s, 2, '2026-12-11', 'bootstrap')", (ws, new_policy),
            )
            cur.execute("UPDATE public.workspaces SET current_policy_id = %s WHERE id = %s", (new_policy, ws))
            cur.execute(
                "INSERT INTO public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct) "
                "VALUES (%s, %s, 'HOSE', 'AAA', 40)", (ws, new_policy),
            )
            # Persist the review's pre-fix history: old policy rev 3, newer rejected rev 1.
            for proposal, policy, run, day, revision, status in [
                (old_proposal, old_policy, old_run, "2026-12-10", 3, "approved"),
                (rejected, new_policy, new_run, "2026-12-11", 1, "rejected"),
            ]:
                cur.execute(
                    "INSERT INTO public.proposals (workspace_id, id, ticker, exchange, as_of, revision, base_policy_id, "
                    "run_id, action, current_ratio_pct, proposed_ratio_pct, status) "
                    "VALUES (%s, %s, 'AAA', 'HOSE', %s, %s, %s, %s, 'cut_ratio', 40, 20, %s)",
                    (ws, proposal, day, revision, policy, run, status),
                )
        _refresh(conn, ws, next_run, _refresh_rows(new_policy, "2026-12-12"))
        with conn.cursor() as cur:
            cur.execute(
                "SELECT supersedes_id, revision FROM public.proposals WHERE workspace_id = %s AND status = 'proposed'", (ws,),
            )
            assert cur.fetchone() == (rejected, 4)
            cur.execute("SELECT status FROM public.proposals WHERE workspace_id = %s AND id = %s", (ws, rejected))
            assert cur.fetchone()[0] == "rejected"


@pytest.mark.parametrize("empty", [False, True])
def test_applied_refresh_survives_carry_over_and_empty_runs(desk_pg_db, empty):
    import psycopg
    from psycopg import errors

    with psycopg.connect(desk_pg_db, autocommit=True) as conn:
        with conn.cursor() as cur:
            ws, policy = _seed_refresh(cur)
            first = _new_run(cur, ws, "2026-12-10")
            second = _new_run(cur, ws, "2026-12-11")
            stale = _new_run(cur, ws, "2026-12-10")
        rows = [] if empty else _refresh_rows(policy)
        _refresh(conn, ws, first, rows)
        _refresh(conn, ws, second, [] if empty else _refresh_rows(policy, "2026-12-11"))
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM public.proposals WHERE workspace_id = %s AND run_id = %s", (ws, first))
            assert cur.fetchone()[0] == 0
            before = _workspace_state(cur, ws)
        result = _refresh(conn, ws, first, rows)
        assert result["unchanged"] == len(rows)
        assert result["audit_events"] == 0
        with pytest.raises(errors.ObjectNotInPrerequisiteState, match="Stale desk_run"):
            _refresh(conn, ws, stale, rows)
        with conn.cursor() as cur:
            assert _workspace_state(cur, ws) == before
