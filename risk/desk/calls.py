"""Account early-warning call list computation under the approved margin policy (Phase 3 Task 3).

Conventions & invariants:
- Approved collateral = ``cash + sum(quantity * raw_price_vnd * approved_ratio_pct / 100)``.
  Desk LTV uses approved collateral as its denominator (``ltv_basis: approved_collateral`` in
  ``config/desk_workflow.yml``). Gross market LTV is computed and reported separately for
  comparison with existing BOOK/STRS metrics.
- Pending/draft ratios never enter call calculations; only the passed approved ``PolicySnapshot``
  determines margin ratios.
- Shortfall = ``max(0, loan_vnd - call_ltv * approved_collateral_stress_vnd)`` (cash repayment
  amount in exact integer VND, distinct from the stress engine's liquidation-loss estimate).
- Daily stress applies ``stress_sessions`` (pinned to 1) exchange price-band drop(s) exactly once
  per holding via ``risk.stress_test.stress_account_positions``; cash is unshocked and 0% ratios
  stay zero.
- Zero look-ahead: prices are filtered strictly to ``date <= as_of`` using raw ``close``
  (thousand VND * 1,000 = VND), policies effective or approved after the ``Asia/Ho_Chi_Minh``
  business-date cutoff ``as_of`` are rejected, and accounts carrying ``base_as_of > as_of`` are
  rejected. Unpriced holdings are never fabricated or marked safe: affected accounts go to the
  separate ``DATA_MISSING`` group with ``missing_tickers`` populated.
- Exact unit conversions: ``1,000,000`` VND per engine million and ``1,000`` VND per quoted close.
- Frozen synthetic loan books consume ALL accounts from ``generate_synthetic_loan_book`` (never the
  400-account sample) and preserve fixed quantities and debt across policy approvals.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import pandas as pd

from risk.config import load_risk_config
from risk.desk.contracts import (
    ALLOWED_EXCHANGES,
    CallDataQuality,
    CallRow,
    CallSnapshot,
    CallStatus,
    LoanBook,
    LoanBookSourceKind,
    LtvBasis,
    PolicySnapshot,
    PolicySourceKind,
    VN_TIMEZONE,
    today_vn,
    validate_ticker,
)
from risk.desk.proposals import load_desk_workflow_config
from risk.loan_book import generate_synthetic_loan_book
from risk.metrics import INDEX_TICKERS
from risk.stress_test import stress_account_positions

VND_PER_MILLION: int = 1_000_000
VND_PER_QUOTED_CLOSE: int = 1_000

_DEC_0 = Decimal("0")
_DEC_1 = Decimal("1")
_DEC_100 = Decimal("100")
_DEC_MILLION = Decimal(VND_PER_MILLION)
_DEC_THOUSAND = Decimal(VND_PER_QUOTED_CLOSE)
_LTV_QUANT = Decimal("0.00000001")  # 8 decimal places


def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if value is pd.NaT:
        raise ValueError("Invalid date value: NaT")
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            raise ValueError("Invalid date value: NaT")
        if value.tzinfo is not None:
            return today_vn(value.to_pydatetime())
        return value.date()
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return today_vn(value)
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        raise ValueError(f"Invalid date value: {value!r}")
    if "T" in raw or "t" in raw or " " in raw or raw.endswith(("Z", "z")):
        try:
            parsed_dt = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            pass
        else:
            return today_vn(parsed_dt) if parsed_dt.tzinfo is not None else parsed_dt.date()
    return date.fromisoformat(raw)


def _parse_vn_date_or_none(value: Any) -> date | None:
    """Convert a single date/timestamp value to its ``Asia/Ho_Chi_Minh`` business date, or ``None``."""
    if value is None or value is pd.NaT or isinstance(value, (bool, int, float)):
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        if value.tzinfo is not None:
            return today_vn(value.to_pydatetime())
        return value.date()
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return today_vn(value)
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            if "T" in raw or "t" in raw or " " in raw or "+" in raw or raw.endswith(("Z", "z")):
                parsed_dt = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
                return today_vn(parsed_dt) if parsed_dt.tzinfo is not None else parsed_dt.date()
            return date.fromisoformat(raw)
        except ValueError:
            pass
        try:
            ts = pd.Timestamp(raw)
        except (ValueError, TypeError):
            return None
        if pd.isna(ts):
            return None
        if ts.tzinfo is not None:
            return today_vn(ts.to_pydatetime())
        return ts.date()
    try:
        ts = pd.Timestamp(value)
    except (ValueError, TypeError):
        return None
    if pd.isna(ts):
        return None
    if ts.tzinfo is not None:
        return today_vn(ts.to_pydatetime())
    return ts.date()


def _series_to_vn_dates(series: pd.Series) -> pd.Series:
    """Convert a Series of dates or timestamps to ``Asia/Ho_Chi_Minh`` business dates (or ``None``)."""
    if isinstance(series.dtype, pd.DatetimeTZDtype):
        converted = series.dt.tz_convert(VN_TIMEZONE)
        return converted.dt.date.where(converted.notna(), None)
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        return series.dt.date.where(series.notna(), None)

    cache: dict[tuple[type, Any], date | None] = {}
    parsed: list[date | None] = []
    for val in series.tolist():
        if val is None or val is pd.NaT or isinstance(val, (bool, int, float)):
            parsed.append(None)
            continue
        cache_key = (type(val), val)
        try:
            hit = cache_key in cache
        except TypeError:
            parsed.append(_parse_vn_date_or_none(val))
            continue
        if hit:
            parsed.append(cache[cache_key])
        else:
            res = _parse_vn_date_or_none(val)
            cache[cache_key] = res
            parsed.append(res)
    return pd.Series(parsed, index=series.index, dtype=object)


@dataclass(frozen=True)
class _PriceObservation:
    close: Decimal
    data_mode: str
    explicit_row_mode: str | None
    obs_date: date | None = None


def _is_positive_finite(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(fval) and fval > 0.0


def _resolve_observation_mode(
    raw_row_mode: Any,
    raw_volume: Any,
    raw_value_vnd: Any,
) -> tuple[str, str | None]:
    """Return ``(resolved_mode, explicit_row_mode)`` for a single market observation row."""
    explicit_row_mode: str | None = None
    if raw_row_mode is not None and not isinstance(raw_row_mode, bool):
        if not (isinstance(raw_row_mode, float) and math.isnan(raw_row_mode)) and not pd.isna(raw_row_mode):
            cleaned = str(raw_row_mode).strip()
            if cleaned:
                explicit_row_mode = cleaned

    if explicit_row_mode is not None:
        return explicit_row_mode, explicit_row_mode
    if _is_positive_finite(raw_value_vnd) or _is_positive_finite(raw_volume):
        return "full_market_live", None
    return "eod_close_proxy", None


def _resolve_call_data_mode(
    observations: Sequence[_PriceObservation],
    *,
    explicit_mode: str | None = None,
) -> str:
    """Resolve snapshot ``data_mode`` from the observations actually used and validate overrides."""
    requested: str | None = None
    if explicit_mode is not None:
        requested = str(explicit_mode).strip()
        if not requested:
            raise ValueError("data_mode must be non-empty when explicitly provided")

    if not observations:
        observed = "eod_close_proxy"
        explicit_row_modes: set[str] = set()
    else:
        row_modes = {obs.data_mode for obs in observations}
        explicit_row_modes = {obs.explicit_row_mode for obs in observations if obs.explicit_row_mode is not None}
        if "eod_close_proxy" in row_modes:
            observed = "eod_close_proxy"
        elif len(row_modes) > 1:
            raise ValueError(
                f"Conflicting data_mode labels across used price observations: {sorted(row_modes)}"
            )
        else:
            observed = next(iter(row_modes))

    if requested is None:
        return observed

    if observed == "eod_close_proxy":
        if requested != "eod_close_proxy":
            raise ValueError(
                f"Explicit data_mode {requested!r} contradicts used price observations "
                "resolved as 'eod_close_proxy'"
            )
        return "eod_close_proxy"

    if explicit_row_modes and requested not in explicit_row_modes:
        raise ValueError(
            f"Explicit data_mode {requested!r} contradicts used observation data_mode "
            f"{sorted(explicit_row_modes)}"
        )
    return requested


def _normalize_exchange(value: Any) -> str:
    raw = str(value or "").strip()
    upper = raw.upper()
    if upper == "UPCOM":
        return "UPCoM"
    if upper in ALLOWED_EXCHANGES:
        return upper
    raise ValueError(f"Unsupported exchange code: {value!r}")


def _to_finite_decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid numeric value for {field_name}: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return dec


def _round_vnd(value: Decimal) -> int:
    return int(value.quantize(_DEC_1, rounding=ROUND_HALF_UP))


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_call_snapshot_content_hash(
    *,
    workspace_id: UUID | str,
    as_of: date | str,
    policy_id: UUID | str,
    policy_version: int,
    ltv_basis: LtvBasis | str,
    stress_sessions: int,
    data_mode: str,
    rows: Sequence[CallRow | Mapping[str, Any]],
) -> str:
    """Compute the canonical SHA-256 content fingerprint of a ``CallSnapshot``."""
    as_of_str = as_of.isoformat() if isinstance(as_of, date) else _to_date(as_of).isoformat()
    basis_str = ltv_basis.value if isinstance(ltv_basis, LtvBasis) else LtvBasis(str(ltv_basis).strip()).value
    if isinstance(policy_version, bool) or not isinstance(policy_version, int) or policy_version < 1:
        raise ValueError(f"policy_version must be an integer >= 1, got {policy_version!r}")
    if isinstance(stress_sessions, bool) or not isinstance(stress_sessions, int) or stress_sessions < 1:
        raise ValueError(f"stress_sessions must be an integer >= 1, got {stress_sessions!r}")
    normalized_rows = [
        (r if isinstance(r, CallRow) else CallRow.model_validate(r)).model_dump(mode="json")
        for r in rows
    ]
    return _canonical_sha256(
        {
            "workspace_id": str(workspace_id),
            "as_of": as_of_str,
            "policy_id": str(policy_id),
            "policy_version": policy_version,
            "ltv_basis": basis_str,
            "stress_sessions": stress_sessions,
            "data_mode": str(data_mode),
            "rows": normalized_rows,
        }
    )


def verify_call_snapshot_content_hash(
    snapshot: CallSnapshot,
    *,
    policy_version: int,
) -> bool:
    """Return True iff ``snapshot.content_hash`` matches recomputing its canonical fingerprint."""
    expected = compute_call_snapshot_content_hash(
        workspace_id=snapshot.workspace_id,
        as_of=snapshot.as_of,
        policy_id=snapshot.policy_id,
        policy_version=policy_version,
        ltv_basis=snapshot.ltv_basis,
        stress_sessions=snapshot.stress_sessions,
        data_mode=snapshot.data_mode,
        rows=snapshot.rows,
    )
    return snapshot.content_hash == expected


def _extract_calls_config(desk_cfg: Mapping[str, Any] | None) -> tuple[LtvBasis, int]:
    cfg = desk_cfg if desk_cfg is not None else load_desk_workflow_config()
    sub = cfg.get("calls") if isinstance(cfg.get("calls"), Mapping) else cfg
    raw_basis = str(sub.get("ltv_basis", LtvBasis.APPROVED_COLLATERAL.value)).strip()
    try:
        ltv_basis = LtvBasis(raw_basis)
    except ValueError as exc:
        raise ValueError(f"Unsupported calls.ltv_basis: {raw_basis!r}") from exc

    raw_sessions = sub.get("stress_sessions", 1)
    if isinstance(raw_sessions, bool) or not isinstance(raw_sessions, int) or raw_sessions < 1:
        raise ValueError(f"calls.stress_sessions must be an integer >= 1, got {raw_sessions!r}")
    return ltv_basis, raw_sessions


def _extract_risk_parameters(
    risk_cfg: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], Decimal, Decimal, dict[str, Decimal], dict[str, float]]:
    cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    st_cfg = cfg.get("stress_test")
    if not isinstance(st_cfg, Mapping):
        raise ValueError("risk_cfg missing 'stress_test' section")
    if "call_ltv" not in st_cfg or "force_sell_ltv" not in st_cfg:
        raise ValueError("risk_cfg['stress_test'] must define 'call_ltv' and 'force_sell_ltv'")

    call_ltv = _to_finite_decimal(st_cfg["call_ltv"], "stress_test.call_ltv")
    force_sell_ltv = _to_finite_decimal(st_cfg["force_sell_ltv"], "stress_test.force_sell_ltv")
    if call_ltv <= _DEC_0 or force_sell_ltv <= _DEC_0 or call_ltv > force_sell_ltv:
        raise ValueError(
            f"Invalid LTV thresholds: call_ltv={call_ltv}, force_sell_ltv={force_sell_ltv}"
        )

    raw_bands = cfg.get("price_bands")
    if not isinstance(raw_bands, Mapping) or not raw_bands:
        raise ValueError("risk_cfg missing 'price_bands' mapping")

    bands_dec: dict[str, Decimal] = {}
    bands_float: dict[str, float] = {}
    for ex_raw, band_val in raw_bands.items():
        ex = _normalize_exchange(ex_raw)
        b_dec = _to_finite_decimal(band_val, f"price_bands.{ex}")
        if b_dec <= _DEC_0 or b_dec >= _DEC_1:
            raise ValueError(f"Exchange price band for {ex} must be in (0, 1), got {b_dec}")
        bands_dec[ex] = b_dec
        bands_float[ex] = float(b_dec)

    return cfg, call_ltv, force_sell_ltv, bands_dec, bands_float


def _detect_call_data_mode(
    prices: pd.DataFrame | None,
    as_of: date,
    explicit_mode: str | None = None,
) -> str:
    """Detect actual market data mode strictly from price rows dated ``<= as_of`` (VN time)."""
    as_of_d = _to_date(as_of)
    if prices is None or prices.empty:
        return _resolve_call_data_mode((), explicit_mode=explicit_mode)

    if "date" not in prices.columns:
        raise ValueError("prices DataFrame must contain a 'date' column")

    work = prices.reset_index(drop=True)
    vn_dates = _series_to_vn_dates(work["date"])
    valid_mask = vn_dates.notna()
    df = work.loc[valid_mask].copy()
    if df.empty:
        return _resolve_call_data_mode((), explicit_mode=explicit_mode)
    df["_parsed_date"] = vn_dates.loc[valid_mask]
    df = df.loc[df["_parsed_date"] <= as_of_d].copy()
    if df.empty:
        return _resolve_call_data_mode((), explicit_mode=explicit_mode)

    if "ticker" in df.columns:
        tickers = df["ticker"].astype(str).str.strip().str.upper()
        df = df.loc[~tickers.isin(set(INDEX_TICKERS))].copy()
    if df.empty:
        return _resolve_call_data_mode((), explicit_mode=explicit_mode)

    if "close" in df.columns:
        close_num = pd.to_numeric(df["close"], errors="coerce")
        df = df.loc[close_num.notna() & (close_num > 0)].copy()
        if df.empty:
            return _resolve_call_data_mode((), explicit_mode=explicit_mode)

    df = df.sort_values("_parsed_date", kind="mergesort")
    has_mode = "data_mode" in df.columns
    has_vol = "volume" in df.columns
    has_val = "value_vnd" in df.columns
    has_ticker = "ticker" in df.columns
    has_exchange = "exchange" in df.columns

    vol_vals = pd.to_numeric(df["volume"], errors="coerce").tolist() if has_vol else [None] * len(df)
    val_vals = pd.to_numeric(df["value_vnd"], errors="coerce").tolist() if has_val else [None] * len(df)
    mode_vals = df["data_mode"].tolist() if has_mode else [None] * len(df)

    if not has_ticker:
        observations = [
            _PriceObservation(close=_DEC_1, data_mode=obs_mode, explicit_row_mode=exp_mode)
            for raw_mode, raw_vol, raw_val in zip(mode_vals, vol_vals, val_vals)
            for obs_mode, exp_mode in [_resolve_observation_mode(raw_mode, raw_vol, raw_val)]
        ]
        return _resolve_call_data_mode(observations, explicit_mode=explicit_mode)

    latest_by_key: dict[tuple[str | None, str], _PriceObservation] = {}
    tickers_iter = df["ticker"].tolist()
    exchanges_iter = df["exchange"].tolist() if has_exchange else [None] * len(df)
    for raw_tk, raw_ex, raw_mode, raw_vol, raw_val in zip(
        tickers_iter, exchanges_iter, mode_vals, vol_vals, val_vals
    ):
        if raw_tk is None or pd.isna(raw_tk):
            continue
        tk = validate_ticker(str(raw_tk))
        ex_key: str | None = None
        if has_exchange and raw_ex is not None and not pd.isna(raw_ex) and str(raw_ex).strip():
            try:
                ex_key = _normalize_exchange(raw_ex)
            except ValueError:
                ex_key = None
        obs_mode, exp_mode = _resolve_observation_mode(raw_mode, raw_vol, raw_val)
        latest_by_key[(ex_key, tk)] = _PriceObservation(
            close=_DEC_1,
            data_mode=obs_mode,
            explicit_row_mode=exp_mode,
        )
    return _resolve_call_data_mode(list(latest_by_key.values()), explicit_mode=explicit_mode)


def _extract_price_observations(
    prices: pd.DataFrame | None,
    as_of: date,
) -> tuple[dict[tuple[str, str], _PriceObservation], dict[str, _PriceObservation], dict[str, str]]:
    """Extract latest causal raw ``close`` and provenance per ticker strictly for VN ``date <= as_of``.

    Requires an explicit ``date`` column for non-empty inputs; undated prices are rejected.
    Aware timestamps are converted to ``Asia/Ho_Chi_Minh`` before applying the business-date cutoff.
    Never reads ``adj_close`` and never looks past ``as_of``. Non-finite or non-positive closes
    are ignored so unpriced tickers remain missing rather than coerced to zero.
    """
    by_exch_ticker: dict[tuple[str, str], _PriceObservation] = {}
    by_ticker: dict[str, _PriceObservation] = {}
    exch_by_ticker: dict[str, str] = {}

    if prices is None or prices.empty:
        return by_exch_ticker, by_ticker, exch_by_ticker

    if not {"date", "ticker", "close"}.issubset(prices.columns):
        raise ValueError("prices DataFrame must contain 'date', 'ticker' and 'close' columns")

    as_of_d = _to_date(as_of)
    cols = ["date", "ticker", "close"]
    has_exchange = "exchange" in prices.columns
    has_mode = "data_mode" in prices.columns
    has_vol = "volume" in prices.columns
    has_val = "value_vnd" in prices.columns
    if has_exchange:
        cols.append("exchange")
    if has_mode:
        cols.append("data_mode")
    if has_vol:
        cols.append("volume")
    if has_val:
        cols.append("value_vnd")

    df = prices[cols].reset_index(drop=True)
    vn_dates = _series_to_vn_dates(df["date"])
    valid_mask = vn_dates.notna()
    df = df.loc[valid_mask].copy()
    if df.empty:
        return by_exch_ticker, by_ticker, exch_by_ticker
    df["_parsed_date"] = vn_dates.loc[valid_mask]
    df = df.loc[df["_parsed_date"] <= as_of_d].copy()
    if df.empty:
        return by_exch_ticker, by_ticker, exch_by_ticker
    df = df.sort_values("_parsed_date", kind="mergesort")

    close_num = pd.to_numeric(df["close"], errors="coerce")
    df = df.assign(close_num=close_num)
    df = df.loc[df["close_num"].notna() & (df["close_num"] > 0)].copy()
    if df.empty:
        return by_exch_ticker, by_ticker, exch_by_ticker

    dates_iter = df["_parsed_date"].tolist()
    tickers_iter = df["ticker"].tolist()
    closes_iter = df["close_num"].tolist()
    exchanges_iter = df["exchange"].tolist() if has_exchange else [None] * len(df)
    modes_iter = df["data_mode"].tolist() if has_mode else [None] * len(df)
    vols_iter = pd.to_numeric(df["volume"], errors="coerce").tolist() if has_vol else [None] * len(df)
    vals_iter = pd.to_numeric(df["value_vnd"], errors="coerce").tolist() if has_val else [None] * len(df)

    for obs_d, raw_tk, raw_close, raw_ex, raw_mode, raw_vol, raw_val in zip(
        dates_iter, tickers_iter, closes_iter, exchanges_iter, modes_iter, vols_iter, vals_iter
    ):
        if raw_tk is None or pd.isna(raw_tk) or not math.isfinite(float(raw_close)) or float(raw_close) <= 0.0:
            continue
        tk = validate_ticker(str(raw_tk))
        close_dec = Decimal(str(float(raw_close)))
        obs_mode, exp_mode = _resolve_observation_mode(raw_mode, raw_vol, raw_val)
        obs = _PriceObservation(
            close=close_dec,
            data_mode=obs_mode,
            explicit_row_mode=exp_mode,
            obs_date=obs_d,
        )
        by_ticker[tk] = obs
        if has_exchange and raw_ex is not None and not pd.isna(raw_ex) and str(raw_ex).strip():
            try:
                ex = _normalize_exchange(raw_ex)
            except ValueError:
                continue
            by_exch_ticker[(ex, tk)] = obs
            exch_by_ticker[tk] = ex

    return by_exch_ticker, by_ticker, exch_by_ticker


def extract_held_price_observations(
    as_of: date,
    accounts: Sequence[Mapping[str, Any]],
    prices: pd.DataFrame | None,
    policy: PolicySnapshot | None = None,
) -> list[dict[str, Any]]:
    """Return canonical sorted causal price observations used by every held position in ``accounts``.

    Matches ``build_call_list`` exchange and price resolution strictly for VN ``date <= as_of``
    so run hashing captures price/mode corrections even for frozen-book holdings outside the active universe.
    """
    as_of_d = _to_date(as_of)
    policy_exch_by_tk: dict[str, str] = {}
    if policy is not None:
        for item in policy.items:
            policy_exch_by_tk[item.ticker] = item.exchange

    obs_by_exch_tk, obs_by_tk, price_exch_by_tk = _extract_price_observations(prices, as_of_d)

    held_keys: set[tuple[str, str]] = set()
    for acc in accounts:
        for pos in acc.get("positions") or ():
            tk = validate_ticker(str(pos["ticker"]))
            raw_ex = pos.get("exchange") or policy_exch_by_tk.get(tk) or price_exch_by_tk.get(tk) or "HNX"
            ex = _normalize_exchange(raw_ex)
            held_keys.add((ex, tk))

    records: list[dict[str, Any]] = []
    for ex, tk in sorted(held_keys):
        obs = obs_by_exch_tk.get((ex, tk)) or obs_by_tk.get(tk)
        records.append(
            {
                "exchange": ex,
                "ticker": tk,
                "obs_date": obs.obs_date.isoformat() if (obs is not None and obs.obs_date is not None) else None,
                "close": str(obs.close) if obs is not None else None,
                "data_mode": obs.data_mode if obs is not None else None,
                "explicit_row_mode": obs.explicit_row_mode if obs is not None else None,
            }
        )
    return records


def _extract_raw_close_prices(
    prices: pd.DataFrame | None,
    as_of: date,
) -> tuple[dict[tuple[str, str], Decimal], dict[str, Decimal], dict[str, str]]:
    """Extract latest causal raw ``close`` (thousand VND) per ticker strictly for VN ``date <= as_of``."""
    obs_by_exch_tk, obs_by_tk, exch_by_ticker = _extract_price_observations(prices, as_of)
    return (
        {k: v.close for k, v in obs_by_exch_tk.items()},
        {k: v.close for k, v in obs_by_tk.items()},
        exch_by_ticker,
    )


def freeze_synthetic_loan_book(
    scorecard: list[dict[str, Any]],
    *,
    base_as_of: date,
    base_prices: pd.DataFrame,
    workspace_id: UUID | None = None,
    book_id: UUID | None = None,
    risk_cfg: Mapping[str, Any] | None = None,
    seed: int | None = None,
    num_accounts: int | None = None,
    created_at: datetime | None = None,
) -> LoanBook:
    """Generate and freeze the full synthetic loan book at ``base_as_of``.

    Consumes ALL accounts from ``risk.loan_book.generate_synthetic_loan_book`` (never the
    400-account display sample), converts engine-million debt/cash to exact integer VND
    (``1,000,000`` VND per million), and recovers share quantities from base raw ``close``
    (``1,000`` VND per quoted close unit). Once frozen, quantities and debt remain fixed across
    subsequent approved policy versions.
    """
    base_date = _to_date(base_as_of)
    cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    raw_book = generate_synthetic_loan_book(
        scorecard,
        risk_cfg=cfg,
        seed=seed,
        num_accounts=num_accounts,
    )
    all_accounts: list[dict[str, Any]] = raw_book["accounts"]
    seed_val = int(raw_book["book_summary"]["seed"])

    price_by_exch_tk, price_by_tk, _ = _extract_raw_close_prices(base_prices, base_date)

    frozen_accounts: list[dict[str, Any]] = []
    for acc in all_accounts:
        loan_vnd = _round_vnd(_to_finite_decimal(acc["loan_mn_vnd"], "loan_mn_vnd") * _DEC_MILLION)
        cash_vnd = _round_vnd(_to_finite_decimal(acc.get("cash_mn_vnd", 0.0) or 0.0, "cash_mn_vnd") * _DEC_MILLION)
        frozen_positions: list[dict[str, Any]] = []
        for pos in acc.get("positions") or ():
            tk = validate_ticker(str(pos["ticker"]))
            ex = _normalize_exchange(pos.get("exchange", "HNX"))
            sec = str(pos.get("sector", ""))
            mv_vnd = _to_finite_decimal(pos["market_value_mn_vnd"], "market_value_mn_vnd") * _DEC_MILLION
            base_close = price_by_exch_tk.get((ex, tk)) or price_by_tk.get(tk)
            if base_close is None:
                frozen_positions.append(
                    {
                        "ticker": tk,
                        "exchange": ex,
                        "sector": sec,
                        "quantity": None,
                        "base_close_thousand_vnd": None,
                        "base_price_missing": True,
                    }
                )
            else:
                base_price_vnd = base_close * _DEC_THOUSAND
                qty_dec = mv_vnd / base_price_vnd
                qty_val: int | float = (
                    int(qty_dec)
                    if qty_dec == qty_dec.to_integral_value()
                    else round(float(qty_dec), 8)
                )
                frozen_positions.append(
                    {
                        "ticker": tk,
                        "exchange": ex,
                        "sector": sec,
                        "quantity": qty_val,
                        "base_close_thousand_vnd": float(base_close),
                    }
                )

        frozen_accounts.append(
            {
                "account_id": str(acc["account_id"]).strip(),
                "base_as_of": base_date.isoformat(),
                "loan_vnd": loan_vnd,
                "cash_vnd": cash_vnd,
                "positions": frozen_positions,
            }
        )

    content_hash = _canonical_sha256(
        {
            "source_kind": LoanBookSourceKind.SYNTHETIC.value,
            "seed": seed_val,
            "base_as_of": base_date.isoformat(),
            "accounts": frozen_accounts,
        }
    )
    ws_id = workspace_id if workspace_id is not None else uuid5(NAMESPACE_URL, f"desk:synthetic-book:{content_hash}:ws")
    resolved_book_id = book_id if book_id is not None else uuid5(NAMESPACE_URL, f"desk:synthetic-book:{ws_id}:{content_hash}")

    return LoanBook(
        workspace_id=ws_id,
        id=resolved_book_id,
        as_of=base_date,
        source_kind=LoanBookSourceKind.SYNTHETIC,
        seed=seed_val,
        accounts=frozen_accounts,
        content_hash=content_hash,
        created_at=created_at,
    )


def _read_account_vnd(account: Mapping[str, Any], vnd_key: str, mn_key: str, *, default_zero: bool = False) -> int:
    if vnd_key in account and account[vnd_key] is not None:
        val = _to_finite_decimal(account[vnd_key], vnd_key)
        if val < _DEC_0:
            raise ValueError(f"{vnd_key} must be non-negative, got {val}")
        return _round_vnd(val)
    if mn_key in account and account[mn_key] is not None:
        val = _to_finite_decimal(account[mn_key], mn_key)
        if val < _DEC_0:
            raise ValueError(f"{mn_key} must be non-negative, got {val}")
        return _round_vnd(val * _DEC_MILLION)
    if default_zero:
        return 0
    raise ValueError(f"Account missing both {vnd_key!r} and {mn_key!r}")


def _classify_status(
    loan_vnd: int,
    approved_coll_vnd: int,
    call_ltv: Decimal,
    force_sell_ltv: Decimal,
) -> CallStatus:
    """Exact Decimal threshold classification (inclusive >= at call_ltv and force_sell_ltv)."""
    if loan_vnd == 0:
        return CallStatus.OK
    if approved_coll_vnd <= 0:
        return CallStatus.FORCE_SELL
    loan_dec = Decimal(loan_vnd)
    coll_dec = Decimal(approved_coll_vnd)
    if loan_dec >= force_sell_ltv * coll_dec:
        return CallStatus.FORCE_SELL
    if loan_dec >= call_ltv * coll_dec:
        return CallStatus.MARGIN_CALL
    return CallStatus.OK


def _compute_ltv(loan_vnd: int, collateral_vnd: int) -> float | None:
    """Compute finite LTV rounded to 8 decimal places, or None when denominator is zero."""
    if collateral_vnd <= 0:
        return None
    ratio = (Decimal(loan_vnd) / Decimal(collateral_vnd)).quantize(_LTV_QUANT, rounding=ROUND_HALF_UP)
    return float(ratio)


def _severity_rank(status: CallStatus) -> int:
    if status == CallStatus.FORCE_SELL:
        return 0
    if status == CallStatus.MARGIN_CALL:
        return 1
    return 2


def _call_row_sort_key(row: CallRow) -> tuple[int, int, int, str]:
    """Deterministic ordering:
    - Group 0 (warnings: already-breached or newly crossing):
        shortfall descending, FORCE_SELL before MARGIN_CALL, account_id ascending.
    - Group 1 (DATA_MISSING): separate contiguous group, account_id ascending.
    - Group 2 (OK): safe priced accounts, account_id ascending.
    """
    if row.data_quality == CallDataQuality.DATA_MISSING:
        return (1, 0, 0, row.account_id)
    is_warning = row.status_stress != CallStatus.OK or row.status_now != CallStatus.OK
    if is_warning:
        worst_rank = min(_severity_rank(row.status_stress), _severity_rank(row.status_now))
        return (0, -row.shortfall_vnd, worst_rank, row.account_id)
    return (2, 0, 0, row.account_id)


def build_call_list(
    as_of: date,
    accounts: list[dict[str, Any]],
    prices: pd.DataFrame,
    policy: PolicySnapshot,
    risk_cfg: Mapping[str, Any] | None,
    desk_cfg: Mapping[str, Any] | None,
    *,
    book_id: UUID | None = None,
    run_id: UUID | None = None,
    snapshot_id: UUID | None = None,
    data_mode: str | None = None,
    created_at: datetime | None = None,
    allow_post_session_approval: bool = False,
) -> CallSnapshot:
    """Compute the full account early-warning snapshot strictly under the approved ``policy``.

    Every account is evaluated without mutating ``accounts``:
    - Requires frozen position quantities. Convert synthetic market values using
      ``freeze_synthetic_loan_book`` with dated base prices before calling this function.
    - Uses ``policy.items`` exclusively for margin ratios (tickers absent from the approved
      policy receive 0%; pending/draft ratios are ignored).
    - Looks up raw ``close`` (thousand VND * 1,000) strictly with ``date <= as_of``.
    - Applies ``stress_sessions`` exchange price-band drop(s) via
      ``risk.stress_test.stress_account_positions``; cash is unshocked and 0% ratios stay 0.
    - Separates unpriced accounts into ``DATA_MISSING`` with ``missing_tickers`` listed;
      never fabricates prices or marks unpriced holdings safe.
    - Stores ALL computed account rows sorted with warnings first (shortfall descending,
      FORCE_SELL before MARGIN_CALL, account_id ascending), followed by ``DATA_MISSING`` and ``OK``.
    """
    as_of_d = _to_date(as_of)
    if not isinstance(policy, PolicySnapshot):
        raise TypeError(f"policy must be a PolicySnapshot, got {type(policy).__name__}")
    if policy.version.as_of > as_of_d:
        raise ValueError(
            f"Policy effective date as_of ({policy.version.as_of.isoformat()}) "
            f"exceeds call snapshot as_of ({as_of_d.isoformat()})"
        )
    approved_business_date = today_vn(policy.version.approved_at)
    if approved_business_date > as_of_d and not (
        allow_post_session_approval and policy.version.source_kind == PolicySourceKind.APPROVED_BATCH
    ):
        raise ValueError(
            f"Policy approval business date ({approved_business_date.isoformat()}) "
            f"exceeds call snapshot as_of ({as_of_d.isoformat()})"
        )

    ltv_basis, stress_sessions = _extract_calls_config(desk_cfg)
    r_cfg, call_ltv, force_sell_ltv, price_bands_dec, price_bands_float = _extract_risk_parameters(risk_cfg)

    # Approved policy lookup (strictly from policy.items).
    policy_ratio_by_exch_tk: dict[tuple[str, str], Decimal] = {}
    policy_ratio_by_tk: dict[str, Decimal] = {}
    policy_exch_by_tk: dict[str, str] = {}
    for item in policy.items:
        policy_ratio_by_exch_tk[(item.exchange, item.ticker)] = item.ratio_pct
        policy_ratio_by_tk[item.ticker] = item.ratio_pct
        policy_exch_by_tk[item.ticker] = item.exchange

    obs_by_exch_tk, obs_by_tk, price_exch_by_tk = _extract_price_observations(prices, as_of_d)

    # Precompute exchange floor-drop shock (%) and floor-drop map once for all accounts.
    shock_pct_by_exch_dec: dict[str, Decimal] = {
        ex: ((_DEC_1 - band) ** stress_sessions - _DEC_1) * _DEC_100
        for ex, band in price_bands_dec.items()
    }
    floor_drop_by_exch_float: dict[str, float] = {
        ex: float(shock_dec) for ex, shock_dec in shock_pct_by_exch_dec.items()
    }

    rows: list[CallRow] = []
    used_observations: list[_PriceObservation] = []
    for acc in accounts:
        account_id = str(acc.get("account_id", "")).strip()
        if not account_id:
            raise ValueError("Account entry is missing a non-empty 'account_id'")

        raw_base_as_of = acc.get("base_as_of")
        if raw_base_as_of is not None:
            account_base_as_of = _to_date(raw_base_as_of)
            if account_base_as_of > as_of_d:
                raise ValueError(
                    f"Account {account_id!r} base_as_of ({account_base_as_of.isoformat()}) "
                    f"exceeds call snapshot as_of ({as_of_d.isoformat()})"
                )

        loan_vnd = _read_account_vnd(acc, "loan_vnd", "loan_mn_vnd")
        cash_vnd = _read_account_vnd(acc, "cash_vnd", "cash_mn_vnd", default_zero=True)

        missing_tickers: list[str] = []
        priced_positions: list[tuple[str, str, str, Decimal, Decimal]] = []

        for pos in acc.get("positions") or ():
            tk = validate_ticker(str(pos["ticker"]))
            raw_ex = pos.get("exchange") or policy_exch_by_tk.get(tk) or price_exch_by_tk.get(tk) or "HNX"
            ex = _normalize_exchange(raw_ex)
            sec = str(pos.get("sector", ""))

            if "quantity" not in pos:
                raise ValueError(
                    f"Position for {tk} requires frozen 'quantity'; "
                    "use freeze_synthetic_loan_book with dated base prices for synthetic books"
                )
            obs = obs_by_exch_tk.get((ex, tk)) or obs_by_tk.get(tk)
            if obs is None or bool(pos.get("base_price_missing")):
                missing_tickers.append(tk)
                continue

            raw_qty = pos["quantity"]
            if raw_qty is None:
                missing_tickers.append(tk)
                continue
            qty_dec = _to_finite_decimal(raw_qty, f"quantity({tk})")
            if qty_dec < _DEC_0:
                raise ValueError(f"Negative quantity for {tk}: {qty_dec}")
            mv_vnd = qty_dec * obs.close * _DEC_THOUSAND

            if ex not in price_bands_dec:
                raise ValueError(f"Exchange {ex!r} for ticker {tk} is not configured in risk_cfg['price_bands']")

            approved_ratio = policy_ratio_by_exch_tk.get((ex, tk), policy_ratio_by_tk.get(tk, _DEC_0))
            priced_positions.append((tk, ex, sec, mv_vnd, approved_ratio))
            used_observations.append(obs)

        if missing_tickers:
            # Never fabricate missing prices or allow an unpriced account to appear OK.
            partial_market_vnd = _round_vnd(
                Decimal(cash_vnd) + sum((mv for _, _, _, mv, _ in priced_positions), _DEC_0)
            )
            partial_approved_vnd = _round_vnd(
                Decimal(cash_vnd)
                + sum((mv * ratio / _DEC_100 for _, _, _, mv, ratio in priced_positions), _DEC_0)
            )
            rows.append(
                CallRow(
                    account_id=account_id,
                    loan_vnd=loan_vnd,
                    market_collateral_now_vnd=partial_market_vnd,
                    approved_collateral_now_vnd=partial_approved_vnd,
                    approved_collateral_stress_vnd=partial_approved_vnd,
                    ltv_now=None,
                    ltv_stress=None,
                    market_ltv_now=None,
                    market_ltv_stress=None,
                    status_now=CallStatus.DATA_MISSING,
                    status_stress=CallStatus.DATA_MISSING,
                    shortfall_vnd=0,
                    newly_crossing=False,
                    zero_capacity=False,
                    data_quality=CallDataQuality.DATA_MISSING,
                    missing_tickers=sorted(set(missing_tickers)),
                )
            )
            continue

        # Reuse extracted stress_account_positions for exchange-band shock mechanics.
        ticker_shocks_pct: dict[str, float] = {}
        engine_positions: list[dict[str, Any]] = []
        for tk, ex, sec, mv_vnd, _ratio in priced_positions:
            ticker_shocks_pct[tk] = float(shock_pct_by_exch_dec[ex])
            engine_positions.append(
                {
                    "ticker": tk,
                    "sector": sec,
                    "exchange": ex,
                    "market_value_mn_vnd": float(mv_vnd / _DEC_MILLION),
                }
            )

        stressed = stress_account_positions(
            {
                "account_id": account_id,
                "cash_mn_vnd": float(Decimal(cash_vnd) / _DEC_MILLION),
                "loan_mn_vnd": float(Decimal(loan_vnd) / _DEC_MILLION),
                "positions": engine_positions,
            },
            ticker_shocks_pct=ticker_shocks_pct,
            price_bands=price_bands_float,
            floor_lock_days=stress_sessions,
            risk_cfg=r_cfg,
            _floor_drop_by_exch=floor_drop_by_exch_float,
        )

        market_equity_now = _DEC_0
        market_equity_stress = _DEC_0
        approved_equity_now = _DEC_0
        approved_equity_stress = _DEC_0

        for (_tk, _ex, _sec, mv_vnd, approved_ratio), st_pos in zip(priced_positions, stressed["positions"]):
            shock_dec = _to_finite_decimal(st_pos["shock_pct"], "shock_pct")
            factor_dec = max(_DEC_0, _DEC_1 + shock_dec / _DEC_100)
            stressed_mv_vnd = mv_vnd * factor_dec

            market_equity_now += mv_vnd
            market_equity_stress += stressed_mv_vnd
            approved_equity_now += mv_vnd * approved_ratio / _DEC_100
            approved_equity_stress += stressed_mv_vnd * approved_ratio / _DEC_100

        cash_dec = Decimal(cash_vnd)
        market_coll_now_vnd = _round_vnd(cash_dec + market_equity_now)
        market_coll_stress_vnd = _round_vnd(cash_dec + market_equity_stress)
        approved_coll_now_vnd = _round_vnd(cash_dec + approved_equity_now)
        approved_coll_stress_vnd = _round_vnd(cash_dec + approved_equity_stress)

        status_now = _classify_status(loan_vnd, approved_coll_now_vnd, call_ltv, force_sell_ltv)
        status_stress = _classify_status(loan_vnd, approved_coll_stress_vnd, call_ltv, force_sell_ltv)

        ltv_now = _compute_ltv(loan_vnd, approved_coll_now_vnd)
        ltv_stress = _compute_ltv(loan_vnd, approved_coll_stress_vnd)
        market_ltv_now = _compute_ltv(loan_vnd, market_coll_now_vnd)
        market_ltv_stress = _compute_ltv(loan_vnd, market_coll_stress_vnd)

        shortfall_raw = Decimal(loan_vnd) - call_ltv * Decimal(approved_coll_stress_vnd)
        shortfall_vnd = _round_vnd(shortfall_raw) if shortfall_raw > _DEC_0 else 0
        zero_capacity = approved_coll_now_vnd == 0 or approved_coll_stress_vnd == 0
        newly_crossing = status_now == CallStatus.OK and status_stress in {
            CallStatus.MARGIN_CALL,
            CallStatus.FORCE_SELL,
        }

        rows.append(
            CallRow(
                account_id=account_id,
                loan_vnd=loan_vnd,
                market_collateral_now_vnd=market_coll_now_vnd,
                approved_collateral_now_vnd=approved_coll_now_vnd,
                approved_collateral_stress_vnd=approved_coll_stress_vnd,
                ltv_now=ltv_now,
                ltv_stress=ltv_stress,
                market_ltv_now=market_ltv_now,
                market_ltv_stress=market_ltv_stress,
                status_now=status_now,
                status_stress=status_stress,
                shortfall_vnd=shortfall_vnd,
                newly_crossing=newly_crossing,
                zero_capacity=zero_capacity,
                data_quality=CallDataQuality.OK,
                missing_tickers=[],
            )
        )

    resolved_data_mode = _resolve_call_data_mode(used_observations, explicit_mode=data_mode)

    rows.sort(key=_call_row_sort_key)

    content_hash = compute_call_snapshot_content_hash(
        workspace_id=policy.version.workspace_id,
        as_of=as_of_d,
        policy_id=policy.version.id,
        policy_version=policy.version.version,
        ltv_basis=ltv_basis,
        stress_sessions=stress_sessions,
        data_mode=resolved_data_mode,
        rows=rows,
    )

    ws_id = policy.version.workspace_id
    if book_id is not None:
        resolved_book_id = book_id
    else:
        book_fingerprint = _canonical_sha256(
            [
                {
                    "account_id": str(a.get("account_id", "")),
                    "loan_vnd": a.get("loan_vnd", a.get("loan_mn_vnd")),
                    "cash_vnd": a.get("cash_vnd", a.get("cash_mn_vnd", 0)),
                    "positions": [
                        {
                            "ticker": str(p.get("ticker", "")),
                            "quantity": p.get("quantity"),
                            "market_value_mn_vnd": p.get("market_value_mn_vnd"),
                        }
                        for p in (a.get("positions") or ())
                    ],
                }
                for a in accounts
            ]
        )
        resolved_book_id = uuid5(NAMESPACE_URL, f"desk:call-book:{ws_id}:{book_fingerprint}")
    resolved_run_id = run_id if run_id is not None else uuid5(NAMESPACE_URL, f"desk:call-run:{ws_id}:{as_of_d.isoformat()}")
    resolved_snap_id = (
        snapshot_id
        if snapshot_id is not None
        else uuid5(
            NAMESPACE_URL,
            f"desk:call-snapshot:{ws_id}:{policy.version.id}:{resolved_book_id}:{resolved_run_id}:{content_hash}",
        )
    )

    return CallSnapshot(
        workspace_id=ws_id,
        id=resolved_snap_id,
        as_of=as_of_d,
        policy_id=policy.version.id,
        book_id=resolved_book_id,
        run_id=resolved_run_id,
        data_mode=resolved_data_mode,
        rows=rows,
        content_hash=content_hash,
        ltv_basis=ltv_basis,
        stress_sessions=stress_sessions,
        source_content_hash=None,
        created_at=created_at,
    )
