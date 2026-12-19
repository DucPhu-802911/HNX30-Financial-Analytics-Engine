"""Agent tools: the only way the LLM can read platform data or regulations.

Each tool returns plain JSON. The agent's numeric guard treats every number in these outputs (plus the
user's question) as the allowed set, so a final answer can only quote figures a tool actually returned.
The same functions back the MCP server (`mcp_server.py`).
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from rag.retriever import HybridRetriever
from rag.tokens import estimate_tokens, pack_by_budget

SEARCH_TOKEN_BUDGET = 2500   # per search_regulations call: passages packed into this many tokens
# Retrieval mode for the agent, chosen from docs/rag_eval_report.md: on the 31-question set dense vectors beat
# both BM25 and equal-weight RRF hybrid (paraphrased / English queries defeat lexical matching). Without an
# embedding (no key, quota, network) the retriever falls back to BM25 automatically.
AGENT_SEARCH_MODE = "vector"
# Passages are handed to the model whole: chunking already bounds them (rag/chunking.py MAX_CHARS) and
# pack_by_budget enforces the token budget without cutting mid-passage. A fixed character cut used to drop
# the end of 275/601 chunks (e.g. annual filing deadlines).

_ROW_FIELDS = ("ticker", "company_name", "exchange", "sector", "close", "change_1d_pct", "vol_20d", "beta_120d",
               "adtv_20d_bn_vnd", "amihud_20d", "max_drawdown_250d", "floor_streak", "floor_days_60d", "risk_score",
               "score_change_5d", "risk_tier", "prev_tier_5d", "suggested_margin_ratio", "vol_ratio_20d")
_ALERT_FIELDS = ("date", "ticker", "alert_type", "severity", "title", "value", "threshold")


def _pick(row: Dict[str, Any], fields: tuple) -> Dict[str, Any]:
    return {f: row.get(f) for f in fields if f in row}


TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "name": "get_scorecard",
        "description": "Point-in-time margin-risk scorecard of ONE ticker (risk score 0-100, tier A-E, suggested margin "
                       "ratio, 6 risk factors, top risk drivers). Use for any question about a specific stock.",
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string", "description": "Ticker symbol, e.g. HPG, SHS, PDR."}}, "required": ["ticker"]},
    },
    {
        "name": "top_risk",
        "description": "Highest-risk tickers today, optionally filtered by exchange (HOSE/HNX) or ICB sector.",
        "parameters": {"type": "object", "properties": {
            "n": {"type": "integer", "description": "How many tickers (1-20). Default 5."},
            "exchange": {"type": "string", "description": "ALL, HOSE or HNX. Default ALL."},
            "sector": {"type": "string", "description": "Optional ICB sector, e.g. Real Estate, Financials."}}},
    },
    {
        "name": "run_stress_test",
        "description": "Run a margin stress test over the full 5,000-account synthetic loan book: uniform equity shock "
                       "with optional consecutive floor-limit lock days (exchange-aware bands HOSE 7%, HNX 10%).",
        "parameters": {"type": "object", "properties": {
            "shock_pct": {"type": "number", "description": "Equity shock in percent, negative, e.g. -15."},
            "floor_lock_days": {"type": "integer", "description": "Consecutive floor-limit sessions 0-5. Default 0."},
            "target_sector": {"type": "string", "description": "ALL or comma-separated ICB sectors. Default ALL."},
            "call_ltv": {"type": "number", "description": "Margin-call LTV as a fraction. Default 0.70."},
            "force_sell_ltv": {"type": "number", "description": "Force-sell LTV as a fraction. Default 0.85."}},
            "required": ["shock_pct"]},
    },
    {
        "name": "get_alerts",
        "description": "Active automated risk alerts (tier downgrades, score spikes, volume spikes, high-risk entries).",
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string", "description": "Optional ticker filter."},
            "severity": {"type": "string", "description": "Optional: CRITICAL, HIGH or MEDIUM."},
            "limit": {"type": "integer", "description": "Max alerts (1-20). Default 10."}}},
    },
    {
        "name": "search_regulations",
        "description": "Semantic search over Vietnamese securities regulations (Securities Law 54/2019, "
                       "Circulars 120/2020 and 121/2020, margin-trading rules 87/QĐ-UBCK, HOSE/HNX trading rules) and "
                       "the platform's methodology docs. Returns numbered passages with citations. Use for any rule, "
                       "definition, limit or legal question. Query in Vietnamese works best.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Search query, ideally in Vietnamese."},
            "k": {"type": "integer", "description": "Passages to return (1-6). Default 4."}}, "required": ["query"]},
    },
]


class ToolBox:
    def __init__(self, bundle_loader: Callable[[], Dict[str, Any]], accounts_loader: Callable[[], List[Dict[str, Any]]],
                 price_bands: Dict[str, float], retriever: Optional[HybridRetriever]) -> None:
        self._bundle = bundle_loader
        self._accounts = accounts_loader
        self._bands = price_bands
        self.retriever = retriever
        self.citations: List[Dict[str, Any]] = []   # accumulated across one agent run, numbered [1], [2], ...

    # --- tools -------------------------------------------------------------------------------------
    def get_scorecard(self, ticker: str) -> Dict[str, Any]:
        tk = str(ticker or "").strip().upper()
        bundle = self._bundle()
        row = next((r for r in bundle.get("scorecard", []) if r.get("ticker") == tk), None)
        if row is None:
            return {"error": f"ticker {tk} is not in the {len(bundle.get('scorecard', []))}-stock universe"}
        out = _pick(row, _ROW_FIELDS)
        out["top_risk_drivers"] = list(row.get("reasons", []))[:3]
        out["as_of_date"] = bundle.get("meta", {}).get("as_of_date")
        return out

    def top_risk(self, n: int = 5, exchange: str = "ALL", sector: Optional[str] = None) -> Dict[str, Any]:
        n = max(1, min(int(n or 5), 20))
        ex = str(exchange or "ALL").upper()
        rows = self._bundle().get("scorecard", [])
        if ex in ("HOSE", "HNX"):
            rows = [r for r in rows if r.get("exchange") == ex]
        if sector:
            rows = [r for r in rows if str(r.get("sector", "")).lower() == str(sector).lower()]
        rows = sorted(rows, key=lambda r: -float(r.get("risk_score") or 0))[:n]
        return {"as_of_date": self._bundle().get("meta", {}).get("as_of_date"), "exchange": ex, "sector": sector,
                "tickers": [_pick(r, ("ticker", "exchange", "sector", "risk_score", "risk_tier", "suggested_margin_ratio",
                                      "adtv_20d_bn_vnd", "score_change_5d")) for r in rows]}

    def run_stress_test(self, shock_pct: float, floor_lock_days: int = 0, target_sector: str = "ALL",
                        call_ltv: float = 0.70, force_sell_ltv: float = 0.85) -> Dict[str, Any]:
        from risk.stress_test import run_custom_stress_test

        shock = max(-90.0, min(float(shock_pct), 0.0))
        days = max(0, min(int(floor_lock_days or 0), 5))
        call, force = float(call_ltv or 0.70), float(force_sell_ltv or 0.85)
        if call > 1.5:  # model passed percents
            call, force = call / 100.0, force / 100.0
        if force <= call:
            return {"error": "force_sell_ltv must be greater than call_ltv"}
        accounts = self._accounts()
        res = run_custom_stress_test(accounts=accounts, shock_pct=shock, floor_lock_days=days,
                                     target_sector=target_sector or "ALL", call_ltv=call, force_sell_ltv=force,
                                     price_bands=self._bands, hnx_band=float(self._bands.get("HNX", 0.10)))
        keep = ("shock_pct", "floor_lock_days", "target_sector", "accounts_called", "accounts_force_sell",
                "shortfall_bn_vnd", "locked_collateral_bn_vnd", "stressed_avg_ltv_pct", "floor_drop_pct_by_exchange")
        out = {k: res.get(k) for k in keep}
        out["accounts_in_book"] = len(accounts)
        out["call_ltv_pct"], out["force_sell_ltv_pct"] = round(call * 100, 1), round(force * 100, 1)
        out["top_impacted_tickers"] = res.get("top_impacted_tickers", [])[:5]
        return out

    def get_alerts(self, ticker: Optional[str] = None, severity: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
        alerts = self._bundle().get("alerts", [])
        if ticker:
            alerts = [a for a in alerts if a.get("ticker") == str(ticker).upper()]
        if severity:
            alerts = [a for a in alerts if a.get("severity") == str(severity).upper()]
        limit = max(1, min(int(limit or 10), 20))
        return {"total_matching": len(alerts), "alerts": [_pick(a, _ALERT_FIELDS) for a in alerts[:limit]]}

    def search_regulations(self, query: str, k: int = 4) -> Dict[str, Any]:
        if self.retriever is None:
            return {"error": "regulation index is not loaded"}
        k = max(1, min(int(k or 4), 6))
        res = self.retriever.search(str(query), k=k + 2, mode=AGENT_SEARCH_MODE)
        hits = res["hits"]
        texts = [h.chunk["text"] for h in hits]
        kept, used = pack_by_budget(list(zip(hits, texts)), texts, SEARCH_TOKEN_BUDGET)
        passages = []
        for hit, text in kept[:k]:
            cite = hit.to_citation()
            existing = next((c for c in self.citations if c["chunk_id"] == cite["chunk_id"]), None)
            if existing is None:
                cite["ref"] = len(self.citations) + 1
                self.citations.append(cite)
                existing = cite
            passages.append({"ref": existing["ref"], "citation": cite["citation"], "document": cite["doc_title"],
                             "status_note": cite["status_note"], "text": text})
        return {"query": query, "retrieval_mode": res["mode_used"], "context_tokens": used, "passages": passages}

    # --- dispatch ------------------------------------------------------------------------------------
    def call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        fn = {"get_scorecard": self.get_scorecard, "top_risk": self.top_risk, "run_stress_test": self.run_stress_test,
              "get_alerts": self.get_alerts, "search_regulations": self.search_regulations}.get(name)
        if fn is None:
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**{k: v for k, v in (args or {}).items() if v is not None})
        except TypeError as exc:
            return {"error": f"bad arguments for {name}: {exc}"}


def preview(result: Dict[str, Any], limit: int = 280) -> str:
    """Short human-readable trace line for the UI (never the full payload)."""
    import json

    text = json.dumps(result, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def result_tokens(result: Dict[str, Any]) -> int:
    import json

    return estimate_tokens(json.dumps(result, ensure_ascii=False, default=str))
