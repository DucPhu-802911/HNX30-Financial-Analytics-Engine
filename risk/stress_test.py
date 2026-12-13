"""Margin Collateral Stress Test Engine (canonical scenarios + custom interactive shocks)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set

import numpy as np
import pandas as pd

from risk.config import load_risk_config


def _parse_target_sectors(target_sector: str | Sequence[str]) -> Optional[Set[str]]:
    """Return a normalized set of target sectors, or None when applying to ALL sectors."""
    if isinstance(target_sector, str):
        cleaned = target_sector.strip()
        if not cleaned or cleaned.upper() == "ALL":
            return None
        return {s.strip().lower() for s in cleaned.split(",") if s.strip()}
    sectors = {str(s).strip().lower() for s in target_sector if str(s).strip()}
    if not sectors or "all" in sectors:
        return None
    return sectors


def _resolve_price_bands(
    *,
    price_bands: Optional[Dict[str, float]] = None,
    hnx_band: Optional[float] = None,
    risk_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    cfg_bands = (risk_cfg or {}).get("price_bands") or {}
    bands: Dict[str, float] = {str(k): float(v) for k, v in cfg_bands.items()}
    if hnx_band is not None:
        bands["HNX"] = float(hnx_band)
    else:
        bands.setdefault("HNX", 0.10)
    if price_bands:
        bands.update({str(k): float(v) for k, v in price_bands.items()})
    return bands


def _floor_drop_for_exchange(
    exchange: str,
    floor_drop_by_exch: Dict[str, float],
    default_floor_drop: float,
) -> float:
    if exchange in floor_drop_by_exch:
        return floor_drop_by_exch[exchange]
    upper = exchange.strip().upper()
    if upper == "UPCOM" and "UPCoM" in floor_drop_by_exch:
        return floor_drop_by_exch["UPCoM"]
    if upper in floor_drop_by_exch:
        return floor_drop_by_exch[upper]
    return default_floor_drop


def stress_account_positions(
    account: Dict[str, Any],
    *,
    ticker_shocks_pct: Optional[Dict[str, float]] = None,
    price_bands: Optional[Dict[str, float]] = None,
    floor_lock_days: int = 0,
    risk_cfg: Optional[Dict[str, Any]] = None,
    shock_pct: float = 0.0,
    target_sector: str | Sequence[str] = "ALL",
    hnx_band: Optional[float] = None,
    _target_set: Optional[Set[str]] = None,
    _floor_drop_by_exch: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Stress a single account's equity positions using exchange price bands and floor-lock rules.

    Pure in-memory computation: never logs account identifiers or writes to disk (BOOK privacy).
    Cash (`cash_mn_vnd`) is never shocked. When `ticker_shocks_pct` is supplied, each ticker uses
    its configured percentage shock (defaulting to `shock_pct` if absent from the map) and is
    marked floor-locked when `floor_lock_days > 0` and the shock is at least as deep as
    `floor_lock_days` consecutive exchange floor sessions.
    """
    n_lock = max(int(floor_lock_days), 0)
    if _floor_drop_by_exch is not None:
        floor_drop_by_exch = _floor_drop_by_exch
    else:
        cfg = risk_cfg if risk_cfg is not None else load_risk_config()
        bands = _resolve_price_bands(price_bands=price_bands, hnx_band=hnx_band, risk_cfg=cfg)
        floor_drop_by_exch = {
            ex: (((1.0 - b) ** n_lock - 1.0) * 100.0 if n_lock > 0 else 0.0) for ex, b in bands.items()
        }
    default_floor_drop = floor_drop_by_exch.get("HNX", 0.0)
    target_set = _target_set if _target_set is not None else _parse_target_sectors(target_sector)

    loan_mn = float(account.get("loan_mn_vnd", 0.0) or 0.0)
    cash_mn = max(0.0, float(account.get("cash_mn_vnd", 0.0) or 0.0))

    orig_equity_mn = 0.0
    stressed_equity_mn = 0.0
    locked_coll_mn = 0.0
    stressed_positions: List[Dict[str, Any]] = []

    for pos in account.get("positions") or ():
        tk = str(pos["ticker"])
        sec = str(pos.get("sector", ""))
        exch = str(pos.get("exchange", "HNX"))
        mv_mn = float(pos["market_value_mn_vnd"])
        floor_drop_pct = _floor_drop_for_exchange(exch, floor_drop_by_exch, default_floor_drop)

        if ticker_shocks_pct is not None:
            eff_shock_pct = float(ticker_shocks_pct.get(tk, shock_pct))
            is_targeted = eff_shock_pct < 0
            is_locked = n_lock > 0 and eff_shock_pct <= floor_drop_pct + 1e-9
        else:
            is_targeted = target_set is None or sec.lower() in target_set
            if is_targeted:
                eff_shock_pct = min(float(shock_pct), floor_drop_pct) if n_lock > 0 else float(shock_pct)
                is_locked = n_lock > 0
            else:
                eff_shock_pct = 0.0
                is_locked = False

        factor = max(0.0, 1.0 + eff_shock_pct / 100.0)
        stressed_mv = mv_mn * factor
        orig_equity_mn += mv_mn
        stressed_equity_mn += stressed_mv
        if is_locked:
            locked_coll_mn += stressed_mv
        stressed_positions.append(
            {
                "ticker": tk,
                "sector": sec,
                "exchange": exch,
                "market_value_mn_vnd": mv_mn,
                "shock_pct": eff_shock_pct,
                "factor": factor,
                "stressed_market_value_mn_vnd": stressed_mv,
                "is_targeted": is_targeted,
                "is_locked": is_locked,
            }
        )

    stressed_coll_mn = stressed_equity_mn + cash_mn
    stressed_ltv = (loan_mn / stressed_coll_mn) if stressed_coll_mn > 1e-6 else (9.99 if loan_mn > 0 else 0.0)

    return {
        "account_id": account.get("account_id"),
        "positions": stressed_positions,
        "cash_mn_vnd": cash_mn,
        "loan_mn_vnd": loan_mn,
        "orig_equity_mn_vnd": orig_equity_mn,
        "stressed_equity_mn_vnd": stressed_equity_mn,
        "locked_collateral_mn_vnd": locked_coll_mn,
        "stressed_collateral_mn_vnd": stressed_coll_mn,
        "stressed_ltv": stressed_ltv,
    }


def run_custom_stress_test(
    accounts: List[Dict[str, Any]],
    shock_pct: float = -15.0,
    floor_lock_days: int = 0,
    target_sector: str | Sequence[str] = "ALL",
    call_ltv: float = 0.70,
    force_sell_ltv: float = 0.85,
    ticker_shocks_pct: Optional[Dict[str, float]] = None,
    scenario_id: str = "custom",
    name: str = "Custom Stress Scenario",
    description: str = "Parameterized equity shock and floor-lock liquidity stress test.",
    hnx_band: float = 0.10,
    price_bands: Optional[Dict[str, float]] = None,
    liquid_recovery_rate: Optional[float] = None,
    locked_recovery_rate: Optional[float] = None,
    top_impacted_limit: Optional[int] = None,
    risk_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run a deterministic margin stress test across all accounts in `loan_book`.

    Mechanics:
    - For each position in an account (via `stress_account_positions`):
      - If `ticker_shocks_pct` is supplied, uses that ticker's shock (%).
        The position is floor-locked when `floor_lock_days > 0` and the shock is at least as deep as
        `floor_lock_days` consecutive floor sessions on the position's exchange.
      - Else if the position's sector is in `target_sector` (or `ALL`):
        - Base shock = `shock_pct` (%).
        - If `floor_lock_days > 0`, applies at least `((1 - band_exchange)^floor_lock_days - 1) * 100`
          (exchange-aware: HOSE 7% band -> -19.6% over 3 sessions, HNX 10% band -> -27.1%),
          and marks the remaining stressed collateral as **floor-locked** (illiquid during force-sell).
      - Non-targeted sectors experience 0% direct shock (unless `ticker_shocks_pct` is provided).
    - `price_bands` maps exchange -> daily band (fraction). Positions without an `exchange` (legacy
      HNX30 books) use `hnx_band`.
    - Stressed LTV = `loan / stressed_collateral`.
      - `accounts_called`: stressed LTV >= `call_ltv`.
      - `accounts_force_sell`: stressed LTV >= `force_sell_ltv` (or stressed collateral == 0).
      - `shortfall_bn_vnd`: for force-sell accounts, unrecoverable loss when loan exceeds
        liquidatable collateral (`liquid_collateral + 0.50 * locked_collateral` after floor-lock
        liquidation haircut, or `loan - stressed_collateral` when unlocked).
    """
    cfg = risk_cfg if risk_cfg is not None else load_risk_config()
    st_cfg = cfg.get("stress_test", {}) or {}
    liq_rec = float(
        liquid_recovery_rate if liquid_recovery_rate is not None else st_cfg.get("liquid_recovery_rate", 0.97)
    )
    lock_rec = float(
        locked_recovery_rate if locked_recovery_rate is not None else st_cfg.get("locked_recovery_rate", 0.65)
    )
    top_n = int(top_impacted_limit if top_impacted_limit is not None else st_cfg.get("top_impacted_limit", 8))

    target_set = _parse_target_sectors(target_sector)
    bands: Dict[str, float] = {"HNX": float(hnx_band)}
    if price_bands:
        bands.update({str(k): float(v) for k, v in price_bands.items()})
    n_lock = max(int(floor_lock_days), 0)
    floor_drop_by_exch: Dict[str, float] = {
        ex: (((1.0 - b) ** n_lock - 1.0) * 100.0 if n_lock > 0 else 0.0) for ex, b in bands.items()
    }

    accounts_called = 0
    accounts_force_sell = 0
    total_shortfall_mn = 0.0
    total_locked_mn = 0.0
    book_loan_mn = 0.0
    book_stressed_coll_mn = 0.0

    ticker_loan_exp: Dict[str, float] = {}
    ticker_shortfall: Dict[str, float] = {}
    ticker_accounts_hit: Dict[str, int] = {}

    for acc in accounts:
        orig_coll_mn = float(acc["collateral_mn_vnd"])
        cash_mn = max(0.0, float(acc.get("cash_mn_vnd", 0.0) or 0.0))
        if orig_coll_mn <= 0 and cash_mn <= 0:
            continue

        acc_res = stress_account_positions(
            acc,
            ticker_shocks_pct=ticker_shocks_pct,
            price_bands=bands,
            floor_lock_days=n_lock,
            risk_cfg=cfg,
            shock_pct=shock_pct,
            hnx_band=hnx_band,
            _target_set=target_set,
            _floor_drop_by_exch=floor_drop_by_exch,
        )
        loan_mn = acc_res["loan_mn_vnd"]
        stressed_equity_mn = acc_res["stressed_equity_mn_vnd"]
        locked_coll_mn = acc_res["locked_collateral_mn_vnd"]
        stressed_coll_mn = acc_res["stressed_collateral_mn_vnd"]
        stressed_ltv = acc_res["stressed_ltv"]
        pos_list = acc_res["positions"]

        book_loan_mn += loan_mn
        book_stressed_coll_mn += stressed_coll_mn
        is_called = stressed_ltv >= call_ltv
        is_force_sell = stressed_ltv >= force_sell_ltv

        orig_equity_mn = acc_res["orig_equity_mn_vnd"]
        attrib_denom = orig_equity_mn if orig_equity_mn > 1e-9 else orig_coll_mn

        if is_called:
            accounts_called += 1
        if is_force_sell:
            accounts_force_sell += 1
            total_locked_mn += locked_coll_mn
            # Recoverable proceeds under stress (rates configured in config/risk_weights.yml); cash recovers 100%
            liquid_equity = stressed_equity_mn - locked_coll_mn
            recoverable = cash_mn + liq_rec * liquid_equity + lock_rec * locked_coll_mn
            acc_shortfall = max(0.0, loan_mn - recoverable)
            total_shortfall_mn += acc_shortfall

            # Attribute exposure & shortfall across account's equity positions proportionally
            if attrib_denom > 1e-9:
                for pos_out in pos_list:
                    tk = pos_out["ticker"]
                    weight = pos_out["market_value_mn_vnd"] / attrib_denom
                    ticker_loan_exp[tk] = ticker_loan_exp.get(tk, 0.0) + loan_mn * weight
                    ticker_shortfall[tk] = ticker_shortfall.get(tk, 0.0) + acc_shortfall * weight
                    ticker_accounts_hit[tk] = ticker_accounts_hit.get(tk, 0) + 1
        elif is_called and attrib_denom > 1e-9:
            for pos_out in pos_list:
                tk = pos_out["ticker"]
                weight = pos_out["market_value_mn_vnd"] / attrib_denom
                ticker_loan_exp[tk] = ticker_loan_exp.get(tk, 0.0) + loan_mn * weight
                ticker_accounts_hit[tk] = ticker_accounts_hit.get(tk, 0) + 1

    impacted = sorted(
        ticker_accounts_hit.keys(),
        key=lambda t: (ticker_shortfall.get(t, 0.0), ticker_loan_exp.get(t, 0.0)),
        reverse=True,
    )
    top_impacted = [
        {
            "ticker": tk,
            "loan_exposure_bn_vnd": round(ticker_loan_exp.get(tk, 0.0) / 1000.0, 2),
            "shortfall_bn_vnd": round(ticker_shortfall.get(tk, 0.0) / 1000.0, 2),
            "accounts_hit": int(ticker_accounts_hit.get(tk, 0)),
        }
        for tk in impacted[:top_n]
    ]

    target_label = target_sector if isinstance(target_sector, str) else ",".join(target_sector)
    result: Dict[str, Any] = {
        "id": scenario_id,
        "name": name,
        "description": description,
        "shock_pct": round(float(shock_pct), 2),
        "floor_lock_days": int(floor_lock_days),
        "floor_drop_pct_by_exchange": {ex: round(v, 2) for ex, v in sorted(floor_drop_by_exch.items())},
        "target_sector": target_label,
        "accounts_called": int(accounts_called),
        "accounts_force_sell": int(accounts_force_sell),
        "shortfall_bn_vnd": round(total_shortfall_mn / 1000.0, 2),
        "locked_collateral_bn_vnd": round(total_locked_mn / 1000.0, 2),
        "stressed_avg_ltv_pct": (
            round(book_loan_mn / book_stressed_coll_mn * 100.0, 2) if book_stressed_coll_mn > 1e-6 else None
        ),
        "top_impacted_tickers": top_impacted,
    }
    if ticker_shocks_pct is not None:
        # Exposed so the workspace (client engine + POST /api/stress-test) can replay the exact
        # per-ticker scenario instead of approximating it with the average uniform shock.
        result["ticker_shocks_pct"] = {str(k): round(float(v), 2) for k, v in sorted(ticker_shocks_pct.items())}
    return result


def compute_historical_replay_shocks(
    price_df: pd.DataFrame,
    start: str = "2022-01-01",
    end: str = "2023-12-31",
    window_days: int = 20,
    exclude_cols: Sequence[str] = ("HNXINDEX", "VNINDEX", "VN30"),
    min_shock_pct: float = -75.0,
    max_shock_pct: float = -5.0,
    exchange_by_ticker: Optional[Dict[str, str]] = None,
) -> Dict[str, float]:
    """Each ticker's REAL worst `window_days`-session return inside `[start, end]` (wide adj_close frame).

    Tickers without enough history in the window (listed later) receive the median shock of their
    exchange peers (or of the whole universe), never an invented constant.
    """
    sub = price_df.loc[(price_df.index >= start) & (price_df.index <= end)]
    if sub.empty:
        sub = price_df

    shocks: Dict[str, float] = {}
    missing: List[str] = []
    for col in sub.columns:
        if col in exclude_cols:
            continue
        series = pd.to_numeric(sub[col], errors="coerce").dropna()
        rolling_ret = (series / series.shift(window_days) - 1.0).dropna()
        if rolling_ret.empty:
            missing.append(col)
            continue
        shocks[col] = round(float(np.clip(float(rolling_ret.min()) * 100.0, min_shock_pct, max_shock_pct)), 2)

    if missing:
        ex_map = exchange_by_ticker or {}
        all_vals = list(shocks.values()) or [min_shock_pct / 3.0]
        for col in missing:
            ex = ex_map.get(col)
            peers = [v for t, v in shocks.items() if ex and ex_map.get(t) == ex]
            shocks[col] = round(float(np.median(peers or all_vals)), 2)
    return dict(sorted(shocks.items()))


def _compute_2022_crash_shocks(
    price_df: pd.DataFrame,
    benchmark_col: str = "HNXINDEX",
    window_days: int = 20,
) -> Dict[str, float]:
    """Backward-compatible alias: worst 20-session drawdown during calendar 2022."""
    return compute_historical_replay_shocks(
        price_df, start="2022-01-01", end="2022-12-31", window_days=window_days, exclude_cols=(benchmark_col,)
    )


def run_canonical_stress_tests(
    accounts: List[Dict[str, Any]],
    price_df: pd.DataFrame,
    risk_cfg: Optional[Dict[str, Any]] = None,
    exchange_by_ticker: Optional[Dict[str, str]] = None,
    universe_label: str = "HOSE + HNX",
) -> List[Dict[str, Any]]:
    """Run the 3 canonical brokerage risk scenarios required by `docs/data_contract.md`.

    `price_df` is a wide adj_close frame (date x ticker; index columns are ignored).
    """
    risk_cfg = risk_cfg or load_risk_config()
    st_cfg = risk_cfg.get("stress_test", {})
    call_ltv = float(st_cfg.get("call_ltv", 0.70))
    force_sell_ltv = float(st_cfg.get("force_sell_ltv", 0.85))
    bands = {k: float(v) for k, v in risk_cfg.get("price_bands", {}).items()}
    hnx_band = float(bands.get("HNX", 0.10))
    hose_band = float(bands.get("HOSE", 0.07))
    replay_cfg = st_cfg.get("historical_replay", {}) or {}
    n_tickers = len({str(p["ticker"]) for a in accounts for p in a["positions"]})

    # Scenario 1: Broad Market Shock (configured in config/risk_weights.yml)
    broad_shock = float(st_cfg.get("broad_shock_pct", -10.0))
    fl_days = int(st_cfg.get("floor_lock_scenario_days", 3))
    fl_sectors = str(st_cfg.get("floor_lock_target_sectors", "Real Estate,Financials"))
    s1 = run_custom_stress_test(
        accounts=accounts,
        shock_pct=broad_shock,
        floor_lock_days=0,
        target_sector="ALL",
        call_ltv=call_ltv,
        force_sell_ltv=force_sell_ltv,
        scenario_id="market_shock_10",
        name=f"Broad Market {broad_shock:.0f}% (3 Sessions)",
        description=f"Uniform {broad_shock:.0f}% equity drop across all {universe_label} collateral over 3 liquid sessions.",
        hnx_band=hnx_band,
        price_bands=bands,
        risk_cfg=risk_cfg,
    )

    # Scenario 2: Real Estate & Financials Floor Lock (3 Sessions), exchange-aware floor depth
    hose_3d = round(((1.0 - hose_band) ** fl_days - 1.0) * 100.0, 2)
    hnx_3d = round(((1.0 - hnx_band) ** fl_days - 1.0) * 100.0, 2)
    s2 = run_custom_stress_test(
        accounts=accounts,
        # Shallowest band's N-session floor depth; deeper-band exchanges are pushed to their own floor
        # via min(shock, floor_drop_exchange), so HOSE gets -19.6% and HNX -27.1%.
        shock_pct=max(hose_3d, hnx_3d),
        floor_lock_days=fl_days,
        target_sector=fl_sectors,
        call_ltv=call_ltv,
        force_sell_ltv=force_sell_ltv,
        scenario_id="re_fin_floor_lock",
        name=f"Real Estate & Financials Floor Lock ({fl_days} Sessions)",
        description=(
            f"{fl_days} consecutive floor-limit sessions with buyer evaporation on Real Estate & Financials collateral: "
            f"HOSE -{hose_band * 100:.0f}%/day ({hose_3d:.1f}%), HNX -{hnx_band * 100:.0f}%/day ({hnx_3d:.1f}%)."
        ),
        hnx_band=hnx_band,
        price_bands=bands,
        risk_cfg=risk_cfg,
    )

    # Scenario 3: 2022-2023 VN Market Crash Historical Replay (real per-ticker worst 20-session drawdown)
    r_start = str(replay_cfg.get("start", "2022-01-01"))
    r_end = str(replay_cfg.get("end", "2023-12-31"))
    r_window = int(replay_cfg.get("window_days", 20))
    r_lock = int(replay_cfg.get("floor_lock_days", 2))
    shocks = compute_historical_replay_shocks(
        price_df,
        start=r_start,
        end=r_end,
        window_days=r_window,
        min_shock_pct=float(replay_cfg.get("min_shock_pct", -75.0)),
        max_shock_pct=float(replay_cfg.get("max_shock_pct", -5.0)),
        exchange_by_ticker=exchange_by_ticker,
    )
    avg_shock = round(float(np.mean(list(shocks.values()))), 2) if shocks else -28.0
    worst = sorted(shocks.items(), key=lambda kv: kv[1])[:5]
    worst_txt = ", ".join(f"{t} {v:.1f}%" for t, v in worst)
    s3 = run_custom_stress_test(
        accounts=accounts,
        shock_pct=avg_shock,
        floor_lock_days=r_lock,
        target_sector="ALL",
        call_ltv=call_ltv,
        force_sell_ltv=force_sell_ltv,
        ticker_shocks_pct=shocks,
        scenario_id="vn_crash_2022_2023",
        name="2022-2023 VN Market Crash Historical Replay",
        description=(
            f"Historical replay applying each of {len(shocks)} {universe_label} tickers' actual worst "
            f"{r_window}-session adj_close drawdown between {r_start} and {r_end} (universe avg {avg_shock:.1f}%; "
            f"worst: {worst_txt}) with {r_lock}-day exchange floor-lock liquidity haircut."
        ),
        hnx_band=hnx_band,
        price_bands=bands,
        risk_cfg=risk_cfg,
    )
    s3["replay_window"] = {"start": r_start, "end": r_end, "window_days": r_window}
    for sc in (s1, s2, s3):
        sc["tickers_in_book"] = n_tickers
    return [s1, s2, s3]
