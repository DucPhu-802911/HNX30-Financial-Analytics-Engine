"""VN Market Risk Platform API — multi-exchange VN100 (HOSE + HNX) margin risk service.

Exposes `/api/bundle`, live `/api/stress-test` (all 5,000 synthetic margin accounts, exchange-aware floor
bands: HOSE +/-7%, HNX +/-10%), `/api/health`, and the data-grounded, numeric-guarded `POST /api/ai/chat`
(Gemini key stays server-side).

When `web/dist` exists (e.g. after `npm run build`), the same process also serves the Koyfin SPA:
hashed `/assets/*`, `/data/*`, root-level static files, and an `index.html` fallback for client routes.
"""
from __future__ import annotations

from datetime import date
from email.parser import BytesParser
from email.policy import default as email_default_policy
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:  # `uvicorn api.main:app` from any CWD
    sys.path.insert(0, str(PROJECT_ROOT))

from local_env import load_local_env  # noqa: E402

load_local_env()  # local dev: GEMINI_API_KEY etc. from gitignored .env (real env vars always win)

from api.desk_routes import desk_router  # noqa: E402
from brief.llm_summary import (  # noqa: E402
    extract_numeric_tokens,
    gemini_generate,
    get_gemini_api_key,
    verify_numeric_grounding,
)
from ingestion.update_ohlcv_incremental import is_data_stale, last_completed_session_date  # noqa: E402
from risk.book_analyzer import (  # noqa: E402
    MAX_BOOK_BYTES,
    BookValidationError,
    analyze_loan_book_csv,
)
from risk.config import load_risk_config  # noqa: E402
from risk.loan_book import generate_synthetic_loan_book  # noqa: E402
from risk.stress_test import run_custom_stress_test  # noqa: E402

BUNDLE_PATH = PROJECT_ROOT / "web" / "public" / "data" / "dashboard_bundle.json"
WEB_DIST_DIR = PROJECT_ROOT / "web" / "dist"

app = FastAPI(
    title="VN Market Risk Platform API",
    version="2.0.0",
    description=(
        "Quantitative Margin Risk Monitor, Stress Test Simulator and Morning Brief API for the multi-exchange "
        "VN100 (HOSE + HNX) universe: point-in-time risk scores from real OHLCV (`ohlcv_live`) and live margin "
        "stress tests over a 5,000-account synthetic loan book with exchange-aware floor-limit bands."
    ),
)
UNIVERSE_LABEL = "VN100 (HOSE + HNX)"

_cors_origins = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "*").split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    # Wildcard origins + credentials is invalid per the CORS spec; the API is cookie-less anyway.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class StressTestRequest(BaseModel):
    shock_pct: float = Field(-15.0, ge=-80.0, le=0.0, description="Equity collateral shock in percent (negative).")
    floor_lock_days: int = Field(0, ge=0, le=10, description="Consecutive floor-lock sessions.")
    target_sector: str = Field("ALL", description="'ALL' or comma-separated ICB sectors.")
    call_ltv: float = Field(0.70, gt=0.10, lt=1.0, description="Margin call LTV threshold (0.0-1.0).")
    force_sell_ltv: float = Field(0.85, gt=0.20, le=1.0, description="Force-sell LTV threshold (0.0-1.0).")
    ticker_shocks_pct: Optional[Dict[str, float]] = Field(
        None,
        description="Optional per-ticker shock overrides in percent (e.g. the 2022 crash replay); "
        "tickers not listed fall back to shock_pct.",
    )

    @field_validator("ticker_shocks_pct")
    @classmethod
    def _shocks_in_range(cls, v: Optional[Dict[str, float]]) -> Optional[Dict[str, float]]:
        if v is None:
            return v
        if len(v) > 500:
            raise ValueError("ticker_shocks_pct supports at most 500 tickers.")
        for tk, shock in v.items():
            if not -80.0 <= float(shock) <= 0.0:
                raise ValueError(f"ticker_shocks_pct[{tk}] must be within [-80, 0].")
        return v


@lru_cache(maxsize=1)
def _load_bundle() -> Dict[str, Any]:
    if not BUNDLE_PATH.exists():
        raise FileNotFoundError(
            f"Dashboard bundle not found at {BUNDLE_PATH}. Run `python scripts/build_dashboard_data.py` first."
        )
    return json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _load_full_loan_book() -> List[Dict[str, Any]]:
    bundle = _load_bundle()
    risk_cfg = load_risk_config()
    loan_book = generate_synthetic_loan_book(bundle["scorecard"], risk_cfg=risk_cfg)
    return loan_book["accounts"]


@lru_cache(maxsize=8)
def _pkg_available(module_name: str) -> bool:
    """Lightweight package check without importing heavy libraries on /api/health."""
    return importlib.util.find_spec(module_name) is not None


def _last_completed_session() -> date:
    """Request-time lookup of the last completed Vietnam trading session (monkeypatch-friendly)."""
    return last_completed_session_date()


def _evaluate_freshness(as_of_date: Optional[str]) -> tuple[bool, str]:
    expected = _last_completed_session()
    stale = is_data_stale(as_of_date, last_completed=expected)
    return stale, expected.isoformat()


@app.get("/api/health")
def health() -> Dict[str, Any]:
    """Service liveness and data freshness probe (always HTTP 200 so Render keeps the instance up)."""
    try:
        bundle = _load_bundle()
        as_of = bundle.get("meta", {}).get("as_of_date")
        stale, last_session = _evaluate_freshness(as_of)
        has_key = bool(get_gemini_api_key())
        has_rag_index = (PROJECT_ROOT / "data" / "rag" / "index" / "chunks.jsonl").exists()
        return {
            "status": "ok",
            "bundle_ready": True,
            "as_of_date": as_of,
            "is_stale": stale,
            "last_completed_session": last_session,
            "data_mode": bundle.get("meta", {}).get("data_mode"),
            "accounts_loaded": len(_load_full_loan_book()),
            "spa_ready": (WEB_DIST_DIR / "index.html").exists(),
            # [AI] view: POST /api/ai/chat is only offered when a key is configured (boolean only, never the key).
            "ai_chat_ready": has_key,
            # [AI] agent mode: ReAct over tools + regulation RAG (index is committed; loading is lazy).
            "ai_agent_ready": has_key and has_rag_index,
            "ai_langchain_ready": has_key and has_rag_index and _pkg_available("langgraph") and _pkg_available("langchain_google_genai"),
            "ai_autogen_ready": has_key and has_rag_index and _pkg_available("autogen_agentchat"),
        }
    except Exception as exc:  # noqa: BLE001 — missing/corrupt bundle must not crash the probe
        return {
            "status": "degraded",
            "bundle_ready": False,
            "as_of_date": None,
            "is_stale": True,
            "accounts_loaded": 0,
            "spa_ready": (WEB_DIST_DIR / "index.html").exists(),
            "error": str(exc)[:300],
        }


@app.get("/api/bundle")
def get_bundle() -> Dict[str, Any]:
    """Serve the full pre-computed dashboard bundle JSON with request-time `is_stale`."""
    try:
        bundle = _load_bundle()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    meta = dict(bundle.get("meta", {}))
    stale, last_session = _evaluate_freshness(meta.get("as_of_date"))
    meta["is_stale"] = stale
    meta["last_completed_session"] = last_session
    return {**bundle, "meta": meta}


@app.post("/api/stress-test")
def run_stress_test_endpoint(req: StressTestRequest) -> Dict[str, Any]:
    """Run a live parameterized margin stress test over all 5,000 synthetic brokerage accounts."""
    if req.force_sell_ltv <= req.call_ltv:
        raise HTTPException(status_code=422, detail="force_sell_ltv must be strictly greater than call_ltv.")
    try:
        accounts = _load_full_loan_book()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    risk_cfg = load_risk_config()
    bands = {str(k): float(v) for k, v in risk_cfg.get("price_bands", {}).items()}
    hnx_band = float(bands.get("HNX", 0.10))

    return run_custom_stress_test(
        accounts=accounts,
        shock_pct=req.shock_pct,
        floor_lock_days=req.floor_lock_days,
        target_sector=req.target_sector,
        call_ltv=req.call_ltv,
        force_sell_ltv=req.force_sell_ltv,
        ticker_shocks_pct=req.ticker_shocks_pct,
        scenario_id="live_api_custom",
        name=f"Live Shock {req.shock_pct:.1f}% ({req.target_sector})",
        description=(
            f"Live parameterized margin stress simulation executed over all {len(accounts):,} synthetic "
            f"{UNIVERSE_LABEL} accounts (exchange-aware floor-lock bands)."
        ),
        hnx_band=hnx_band,
        price_bands=bands,
        risk_cfg=risk_cfg,
    )


async def _extract_book_csv_bytes(request: Request) -> bytes:
    """Read uploaded CSV strictly in memory with a hard 5 MB cap (never writes to disk, never logs contents)."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_BOOK_BYTES + 65_536:
                raise HTTPException(status_code=413, detail="Upload exceeds 5 MB limit.")
        except ValueError:
            pass

    content_type = (request.headers.get("content-type") or "").strip()
    is_multipart = content_type.lower().startswith("multipart/form-data")
    # Allow a small envelope overhead for multipart headers while enforcing MAX_BOOK_BYTES on the CSV itself.
    stream_cap = MAX_BOOK_BYTES + (65_536 if is_multipart else 0)
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > stream_cap:
            raise HTTPException(status_code=413, detail="Upload exceeds 5 MB limit.")
    raw = bytes(buf)

    if is_multipart:
        header_block = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="ignore")
        msg = BytesParser(policy=email_default_policy).parsebytes(header_block + raw)
        if not msg.is_multipart():
            raise HTTPException(status_code=422, detail={"message": "Malformed multipart upload.", "errors": []})
        fallback_payload: Optional[bytes] = None
        for part in msg.iter_parts():
            disp = part.get_content_disposition()
            if disp != "form-data":
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            if part.get_filename():
                if len(payload) > MAX_BOOK_BYTES:
                    raise HTTPException(status_code=413, detail="Upload exceeds 5 MB limit.")
                return payload
            field_name = str(part.get_param("name", header="content-disposition") or "").strip().lower()
            if fallback_payload is None and field_name in {"file", "csv"}:
                fallback_payload = payload
        if fallback_payload is not None:
            if len(fallback_payload) > MAX_BOOK_BYTES:
                raise HTTPException(status_code=413, detail="Upload exceeds 5 MB limit.")
            return fallback_payload
        raise HTTPException(status_code=422, detail={"message": "No CSV file part found in upload.", "errors": []})

    if content_type.lower().startswith("application/json"):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail={"message": "Invalid JSON body.", "errors": []}) from exc
        if not isinstance(obj, dict) or not isinstance(obj.get("csv_text"), str):
            raise HTTPException(status_code=422, detail={"message": "JSON body must contain 'csv_text'.", "errors": []})
        csv_bytes = obj["csv_text"].encode("utf-8")
        if len(csv_bytes) > MAX_BOOK_BYTES:
            raise HTTPException(status_code=413, detail="Upload exceeds 5 MB limit.")
        return csv_bytes

    if len(raw) > MAX_BOOK_BYTES:
        raise HTTPException(status_code=413, detail="Upload exceeds 5 MB limit.")
    return raw


@app.post("/api/book/analyze")
async def analyze_loan_book_endpoint(request: Request) -> JSONResponse:
    """Analyze an uploaded margin loan book CSV strictly in memory (never written to disk, never logged)."""
    csv_bytes = await _extract_book_csv_bytes(request)
    try:
        bundle = _load_bundle()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    risk_cfg = load_risk_config()
    try:
        result = analyze_loan_book_csv(csv_bytes, bundle=bundle, risk_cfg=risk_cfg)
    except BookValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "message": exc.message,
                "error_count": exc.total_errors,
                "errors": exc.errors,
            },
        ) from exc
    return JSONResponse(content=result, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------------------------
# POST /api/ai/chat — data-grounded Gemini Q&A over the real dashboard bundle
# ---------------------------------------------------------------------------------------------
_TICKER_RE = r"^[A-Za-z0-9]{2,10}$"
_SCORECARD_FIELDS = (
    "ticker", "company_name", "exchange", "sector", "close", "change_1d_pct", "change_5d_pct", "change_1m_pct",
    "vol_20d", "beta_120d", "adtv_20d_bn_vnd", "amihud_20d", "days_to_liquidate", "max_drawdown_250d",
    "floor_streak", "floor_days_60d", "risk_score", "prev_risk_score_5d", "score_change_5d", "risk_tier",
    "prev_tier_5d", "suggested_margin_ratio", "reasons", "pct_ranks",
    "index_group", "vol_ratio_20d", "high_52w_pct", "is_52w_high", "is_52w_low",
)
_COMPACT_ROW_FIELDS = ("ticker", "sector", "risk_score", "risk_tier", "suggested_margin_ratio", "vol_20d",
                       "adtv_20d_bn_vnd", "max_drawdown_250d", "change_1d_pct", "score_change_5d")
_ALERT_FIELDS = ("date", "ticker", "alert_type", "severity", "title", "value", "threshold", "metric_label")
_SEVERITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}

_CHAT_SYSTEM = (
    f"You are the in-house margin-risk analyst of a Vietnamese brokerage, answering questions about the "
    f"{UNIVERSE_LABEL} universe (HOSE and HNX listed equities) using ONLY the JSON FACTS supplied with each "
    "question (point-in-time, computed from real OHLCV data). "
    "Rules: (1) Every number you write must be copied verbatim from FACTS — never compute, sum, average, "
    "annualise or re-round numbers, and never write numbers, dates or list numbering not present in FACTS. "
    "(2) If FACTS do not contain what is asked, say so plainly instead of guessing. (3) Risk score is 0-100 "
    "(higher = riskier), tiers run A (safest) to E, suggested_margin_ratio is the lending ratio in percent. "
    "(4) Answer in at most 6 concise sentences of plain prose or '-' bullets, no markdown headings. "
    "(5) This is risk analytics, not investment advice."
)


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=1000, description="Natural-language question.")
    ticker: Optional[str] = Field(
        None, pattern=_TICKER_RE, description=f"Optional {UNIVERSE_LABEL} ticker to focus on."
    )


class _RateLimiter:
    """Tiny in-process sliding-window limiter so a public deploy can't drain the Gemini quota."""

    def __init__(self, max_calls: int, window_s: float = 60.0) -> None:
        self.max_calls, self.window_s = max_calls, window_s
        self._calls: List[float] = []
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._calls = [t for t in self._calls if now - t < self.window_s]
            if len(self._calls) >= self.max_calls:
                return False
            self._calls.append(now)
            return True


_chat_limiter = _RateLimiter(max(1, int(os.getenv("AI_CHAT_MAX_PER_MIN", "20") or 20)))


def _pick(row: Dict[str, Any], fields: tuple) -> Dict[str, Any]:
    return {k: row[k] for k in fields if k in row}


def _resolve_ticker(req: ChatRequest, scorecard_by_ticker: Dict[str, Dict[str, Any]]) -> Optional[str]:
    if req.ticker:
        tk = req.ticker.upper()
        if tk not in scorecard_by_ticker:
            raise HTTPException(status_code=404, detail=f"Ticker '{tk}' is not in the {UNIVERSE_LABEL} scorecard.")
        return tk
    # Infer a single ticker mentioned in the question (e.g. "Analyze CEO margin risk").
    words = {w.strip(".,;:!?()[]'\"").upper() for w in req.question.split()}
    hits = sorted(w for w in words if w in scorecard_by_ticker)
    return hits[0] if len(hits) == 1 else None


def build_chat_context(bundle: Dict[str, Any], ticker: Optional[str]) -> Dict[str, Any]:
    """Compact, real facts from `dashboard_bundle.json` that ground the model's answer."""
    meta = bundle.get("meta", {})
    overview = bundle.get("market_overview", {})
    scorecard: List[Dict[str, Any]] = bundle.get("scorecard", [])
    alerts: List[Dict[str, Any]] = bundle.get("alerts", [])
    ctx: Dict[str, Any] = {
        "as_of_date": meta.get("as_of_date"),
        "data_mode": meta.get("data_mode"),
        "universe": meta.get("universe_name"),
        "total_tickers": meta.get("total_tickers"),
        "risk_factor_count": len(meta.get("weights", {})),
        "risk_factor_weights": meta.get("weights"),
        "market_overview": {
            "indices": overview.get("indices", []),
            "breadth": overview.get("breadth", {}),
        },
    }
    if ticker:
        row = next(r for r in scorecard if r.get("ticker") == ticker)
        ctx["ticker_scorecard"] = _pick(row, _SCORECARD_FIELDS)
        ctx["ticker_alerts"] = [_pick(a, _ALERT_FIELDS) for a in alerts if a.get("ticker") == ticker]
        ctx["sector_summary"] = next(
            (s for s in bundle.get("sectors", []) if s.get("sector") == row.get("sector")), None
        )
        lb = next(
            (r for r in bundle.get("stress_test", {}).get("loan_book_by_ticker", []) if r.get("ticker") == ticker),
            None,
        )
        if lb:
            ctx["ticker_loan_book_exposure"] = {k: v for k, v in lb.items() if k != "ltv_distribution"}
    else:
        top = sorted(scorecard, key=lambda r: float(r.get("risk_score") or 0.0), reverse=True)[:5]
        ctx["top_risky_tickers"] = [_pick(r, _COMPACT_ROW_FIELDS) for r in top]
        ranked = sorted(alerts, key=lambda a: _SEVERITY_RANK.get(str(a.get("severity", "")).upper(), 9))
        ctx["top_alerts"] = [_pick(a, _ALERT_FIELDS) for a in ranked[:6]]
        ctx["total_alerts"] = len(alerts)
        ctx["sectors"] = [
            _pick(s, ("sector", "ticker_count", "change_1d_pct", "avg_risk_score", "avg_margin_ratio",
                      "top_risk_ticker"))
            for s in bundle.get("sectors", [])
        ]
        st = bundle.get("stress_test", {})
        ctx["stress_test"] = {
            "book_summary": _pick(st.get("book_summary", {}), (
                "total_accounts", "total_collateral_bn_vnd", "total_loan_bn_vnd", "avg_ltv_pct",
                "call_threshold_ltv_pct", "force_sell_threshold_ltv_pct")),
            "scenarios": [
                _pick(s, ("name", "shock_pct", "accounts_called", "accounts_force_sell", "shortfall_bn_vnd",
                          "stressed_avg_ltv_pct"))
                for s in st.get("scenarios", [])
            ],
        }
        ctx["validation_summary"] = bundle.get("validation", {}).get("summary", [])
    return ctx


def _grounded_fallback_answer(ctx: Dict[str, Any]) -> str:
    """Deterministic answer built only from FACTS (used when the LLM answer fails the numeric guard)."""
    b = ctx.get("market_overview", {}).get("breadth", {})
    head = (f"As of {ctx.get('as_of_date')}: average {ctx.get('universe') or UNIVERSE_LABEL} risk score "
            f"{b.get('avg_risk_score')}, "
            f"{b.get('high_risk_count')} high-risk tickers.")
    row = ctx.get("ticker_scorecard")
    if row:
        return (f"{head} {row['ticker']} ({row.get('sector')}) has risk score {row.get('risk_score')} "
                f"(tier {row.get('risk_tier')}, suggested margin ratio {row.get('suggested_margin_ratio')}%), "
                f"with {len(ctx.get('ticker_alerts', []))} active alert(s).")
    tops = ", ".join(f"{r['ticker']} {r.get('risk_score')} ({r.get('risk_tier')})"
                     for r in ctx.get("top_risky_tickers", []))
    return f"{head} Highest risk scores: {tops}."


@app.post("/api/ai/chat")
def ai_chat(req: ChatRequest) -> Dict[str, Any]:
    """Data-grounded Gemini Q&A. The key stays server-side; every number in the answer is guard-checked."""
    api_key = get_gemini_api_key()
    if not api_key:
        raise HTTPException(status_code=503, detail="AI chat unavailable: GEMINI_API_KEY is not configured on the server.")
    try:
        bundle = _load_bundle()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    scorecard_by_ticker = {str(r.get("ticker", "")).upper(): r for r in bundle.get("scorecard", [])}
    ticker = _resolve_ticker(req, scorecard_by_ticker)
    if not _chat_limiter.allow():
        raise HTTPException(status_code=429, detail="AI chat rate limit reached; retry in a minute.")

    ctx = build_chat_context(bundle, ticker)
    facts_json = json.dumps(ctx, ensure_ascii=False, separators=(",", ":"), default=str)
    # Allowed numbers = every number in FACTS + any the user typed themselves (e.g. "top 5") + metric window
    # lengths declared by FACTS field names (`beta_120d` -> "120-day beta"; `_\d+d` is never a data value).
    window_lengths = re.findall(r"_(\d{1,3})d\b", facts_json)
    allowed = extract_numeric_tokens(facts_json) + extract_numeric_tokens(req.question) + window_lengths

    prompt = f"FACTS (JSON):\n{facts_json}\n\nQUESTION: {req.question.strip()}"
    # Thinking-capable fallback models count thought tokens against maxOutputTokens; 2048 leaves room for a
    # complete <= 6-sentence answer instead of a mid-sentence cut (the prompt itself bounds the visible length).
    # Bounded: one model gets <= 15 s and the whole fallback chain <= 30 s, so the browser (45 s timeout)
    # always receives an answer or a clean 502 instead of aborting.
    res = gemini_generate(prompt, system_instruction=_CHAT_SYSTEM, api_key=api_key, max_output_tokens=2048,
                          timeout=15.0, total_budget_s=30.0)
    if not res.get("text"):
        status = res.get("status")
        code = 429 if status == 429 else 502
        raise HTTPException(status_code=code, detail=f"Gemini upstream error ({status}): {res.get('error')}")

    passed, checked, rejected = verify_numeric_grounding(res["text"], allowed)
    answer, source = res["text"], "gemini"
    if not passed:
        answer, source = _grounded_fallback_answer(ctx), "grounded_fallback_guard_rejected"
    return {
        "answer": answer,
        "source": source,
        "model": res.get("model"),
        "latency_ms": res.get("latency_ms"),
        "ticker": ticker,
        "as_of_date": ctx.get("as_of_date"),
        "data_mode": ctx.get("data_mode"),
        "guard_passed": passed,
        "checked_numbers": checked,
        "rejected_numbers": rejected,
        "context": ctx,
    }


# ---------------------------------------------------------------------------------------------
# RAG + ReAct agent: POST /api/ai/agent, GET /api/rag/search
# ---------------------------------------------------------------------------------------------
_rag_lock = threading.Lock()
_rag_state: Dict[str, Any] = {}


def _rag_retriever():
    """Load the committed index into Qdrant once (lazy: health checks and cold starts stay fast)."""
    with _rag_lock:
        if "retriever" not in _rag_state:
            from rag.embeddings import GeminiEmbedder
            from rag.index import load_index
            from rag.retriever import HybridRetriever

            index = load_index()
            key = get_gemini_api_key()
            embed = GeminiEmbedder(key).embed_query if key else None
            _rag_state["retriever"] = HybridRetriever(index, embed_query=embed)
        return _rag_state["retriever"]


def _toolbox():
    from rag.tools import ToolBox

    risk_cfg = load_risk_config()
    bands = {str(k): float(v) for k, v in risk_cfg.get("price_bands", {}).items()}
    return ToolBox(_load_bundle, _load_full_loan_book, bands, _rag_retriever())


class AgentRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=1000, description="Natural-language question.")
    ticker: Optional[str] = Field(None, pattern=_TICKER_RE, description="Optional ticker scope.")
    engine: Literal["custom", "langchain"] = Field(
        "custom",
        description="Agent runtime: 'custom' (native Gemini ReAct loop) or 'langchain' (LangGraph create_react_agent).",
    )


class CommitteeRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=1000, description="Natural-language committee request.")
    ticker: Optional[str] = Field(None, pattern=_TICKER_RE, description="Optional ticker scope.")


@app.post("/api/ai/agent")
def ai_agent(req: AgentRequest) -> Dict[str, Any]:
    """ReAct agent: native Gemini or LangChain/LangGraph over risk tools + hybrid regulation RAG, numeric-guarded."""
    from rag.agent import run_agent
    from rag.llm import GeminiChatModel, LLMError

    api_key = get_gemini_api_key()
    if not api_key:
        raise HTTPException(status_code=503, detail="AI agent unavailable: GEMINI_API_KEY is not configured on the server.")
    if not _chat_limiter.allow():
        raise HTTPException(status_code=429, detail="AI rate limit reached; retry in a minute.")
    try:
        if req.engine == "langchain":
            from rag.langchain_agent import run_langchain_agent

            result = run_langchain_agent(
                req.question,
                _toolbox(),
                api_key,
                model=os.getenv("GEMINI_MODEL") or None,
                ticker=req.ticker,
            )
        else:
            llm = GeminiChatModel(api_key, model=os.getenv("GEMINI_MODEL") or None, timeout=15.0, total_budget_s=38.0)
            result = run_agent(req.question, _toolbox(), llm, ticker=req.ticker)
            result.setdefault("engine", "custom")
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"Gemini upstream error: {str(exc)[:160]}") from exc
    bundle = _load_bundle()
    result["as_of_date"] = bundle.get("meta", {}).get("as_of_date")
    result["data_mode"] = bundle.get("meta", {}).get("data_mode")
    return result


@app.post("/api/ai/committee")
async def ai_committee(req: CommitteeRequest) -> Dict[str, Any]:
    """AutoGen 3-agent Margin Risk Committee (Quant -> Compliance -> Chair), numeric-guarded."""
    from rag.autogen_committee import run_autogen_committee
    from rag.llm import LLMError

    api_key = get_gemini_api_key()
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="AI committee unavailable: GEMINI_API_KEY is not configured on the server.",
        )
    if not _chat_limiter.allow():
        raise HTTPException(status_code=429, detail="AI rate limit reached; retry in a minute.")
    try:
        result = await run_autogen_committee(
            req.question,
            _toolbox(),
            api_key,
            model=os.getenv("GEMINI_MODEL") or None,
            ticker=req.ticker,
        )
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"Gemini upstream error: {str(exc)[:160]}") from exc
    bundle = _load_bundle()
    result["as_of_date"] = bundle.get("meta", {}).get("as_of_date")
    result["data_mode"] = bundle.get("meta", {}).get("data_mode")
    return result


@app.get("/api/rag/search")
def rag_search(q: str, k: int = 5, mode: str = "hybrid") -> Dict[str, Any]:
    """Inspect retrieval directly (BM25, vector or hybrid) with citations; used by evaluation and the UI."""
    from rag.retriever import MODES

    if not (2 <= len(q) <= 300):
        raise HTTPException(status_code=422, detail="q must be 2-300 characters")
    if mode not in MODES:
        raise HTTPException(status_code=422, detail=f"mode must be one of {MODES}")
    if not _chat_limiter.allow():
        raise HTTPException(status_code=429, detail="AI rate limit reached; retry in a minute.")
    t0 = time.perf_counter()
    res = _rag_retriever().search(q, k=max(1, min(k, 10)), mode=mode)
    return {"query": q, "mode": mode, "mode_used": res["mode_used"],
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "hits": [{**h.to_citation(), "text": h.chunk["text"]} for h in res["hits"]]}


@app.get("/api-runtime.json", include_in_schema=False)
def api_runtime_manifest() -> JSONResponse:
    """Overrides the static `web/public/api-runtime.json` (same_origin_api=false) when FastAPI hosts the SPA.

    The browser only probes `/api/health` when this says true, so static hosts never log a 404.
    Registered before `_mount_spa`, so it wins over the dist file served by the catch-all route.
    """
    return JSONResponse(
        content={"same_origin_api": True},
        headers={"Cache-Control": "no-store"},
    )


app.include_router(desk_router)


@app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
def api_not_found(rest: str) -> JSONResponse:
    """Unknown API paths return JSON 404 instead of falling through to the SPA's index.html."""
    return JSONResponse(status_code=404, content={"detail": f"Unknown API route: /api/{rest}"})


def _mount_spa(application: FastAPI, dist_dir: Path) -> None:
    """Serve the built SPA: hashed assets, /data bundle, root static files, and index.html fallback."""
    index_html = dist_dir / "index.html"
    if not index_html.exists():
        return
    dist_root = dist_dir.resolve()
    for sub in ("assets", "data"):
        if (dist_dir / sub).is_dir():
            application.mount(f"/{sub}", StaticFiles(directory=str(dist_dir / sub)), name=f"spa-{sub}")

    @application.get("/", include_in_schema=False)
    def serve_spa_root() -> FileResponse:
        return FileResponse(str(index_html), headers={"Cache-Control": "no-cache"})

    @application.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str) -> FileResponse:
        candidate = (dist_dir / full_path).resolve()
        # Real file inside dist (favicon, robots.txt, ...) -> serve it; path traversal is rejected.
        if candidate.is_file() and dist_root in candidate.parents:
            return FileResponse(str(candidate))
        # Missing file with an extension (e.g. stale /assets/old.js) -> genuine 404, not HTML.
        if Path(full_path).suffix:
            raise HTTPException(status_code=404, detail="Not Found")
        # Client-side route (/risk, /scorecard/BVS, ...) -> SPA shell.
        return FileResponse(str(index_html), headers={"Cache-Control": "no-cache"})


_mount_spa(app, WEB_DIST_DIR)
