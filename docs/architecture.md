# System Architecture — `vn-market-risk-platform`

## 1. End-to-End Medallion & Serving Architecture

```mermaid
flowchart LR
    subgraph Sources["Vietnam EOD Market Feeds & Regulatory Sources"]
        CF["CafeF PriceHistory & Events API
(OHLCV + Corporate Actions)"]
        VD["VNDirect dchart API
(Cross-check, gap fill, OHLC repair)"]
        EX["HOSE (api.hsx.vn) & HNX (hnx.vn)
(Margin Lists, Disclosures, Universe)"]
        BRK["SSI iBoard & Vietcap IQ
(Trading Status + PIT Financials)"]
    end

    subgraph Ingest["Ingestion & Orchestration (GitHub Actions)"]
        CRAWL["crawl_expanded_universe.py
full backfill, 103 symbols"]
        INC["daily_ingest.yml (16:23 & 19:37 ICT)
update_ohlcv_incremental.py (103) +
non-fatal Phase 1 fast daily steps:
margin_lists, disclosures, corp_actions"]
        HEAVY["daily_phase1_heavy.yml (20:17 ICT)
full_market --daily (711 tickers, ~35m) +
weekly sweeps (universe, Vietcap, CA)"]
        GZ["data/vn_market_ohlcv.csv.gz
(+ audit JSON, quarantine CSV)"]
        P1["Phase 1 PIT Datasets (data/)
margin_ineligible_lists.csv
full_market/year=YYYY/month=MM.parquet
disclosure_events.csv · financials_pit.csv
status_snapshots/ · corporate_actions.csv"]
        TRIG["trigger_databricks_job.py
POST jobs/run-now (after commit)"]
    end

    subgraph Medallion["Databricks Serverless Medallion (Git source) or local runner"]
        BR["Bronze
bronze.raw_ohlcv"]
        SI["Silver
fact_ohlcv_daily
dim_stock / calendar
index_membership"]
        DQ["Silver DQ
silver.dq_quarantine
(envelope, band audit)"]
        GO["Gold
margin_risk_daily
risk_alerts / pipeline_runs"]
    end

    subgraph Serving["Serving & Delivery"]
        JSON["dashboard_bundle.json (0.58 MB)
+ data/tickers/*.json (lazy)"]
        API["FastAPI (api/main.py)
/api/stress-test (5,000 accts)
/api/ai/chat · /agent · /committee"]
        WEB["Koyfin-Style React Workspace
(web/src/)"]
        BRF["Morning Brief (brief/)
Jinja2 HTML + Numeric Guard"]
        SB["Supabase Postgres
(daily upsert, RLS on)
-> Power BI"]
    end

    CF --> CRAWL
    VD --> CRAWL
    CF --> INC
    VD --> INC
    EX --> INC
    BRK --> INC
    CF --> HEAVY
    VD --> HEAVY
    EX --> HEAVY
    BRK --> HEAVY
    CRAWL --> GZ
    INC --> GZ
    INC --> P1
    HEAVY --> P1
    GZ -->|"Git checkout"| BR
    TRIG --> Medallion
    BR --> SI
    BR --> DQ
    SI --> GO
    GZ -->|"build_dashboard_data.py"| JSON --> WEB
    JSON --> API --> WEB
    JSON --> BRF
    GO --> SB
```

Gold and the web bundle are produced by the same pandas core (`databricks/ohlcv_medallion.py` → `risk.metrics` / `risk.scoring`), and `tests/test_ohlcv_medallion.py` asserts that the Gold scorecard equals the bundle scorecard row for row.

## 2. Key Architectural Decisions
1. **Strict Separation of Configuration and Code**:
   - `config/risk_weights.yml`, `config/universe.yml`, `config/alerts.yml`, and `config/data_sources.yml` govern all quantitative parameters, exchange price bands (`HOSE 7% / HNX 10% / UPCoM 15%`), margin tier cutoffs, alert thresholds, margin-list classification overlap (`0.60`), and corporate-action adjustment tolerances (`0.75%`).
2. **Dual-Mode Execution (Databricks Free Edition + Zero-Cost Offline Local Build)**:
   - `databricks/*.py` supports both `--mode spark` (Unity Catalog Delta tables via `databricks/job.yml`) and `--mode local` (pandas).
   - `scripts/build_dashboard_data.py` compiles a deterministic `web/public/data/dashboard_bundle.json` (0.58 MB; 0.09 MB gzip) plus one lazily loaded `web/public/data/tickers/{TICKER}.json` per stock (price history, 250 OHLCV bars, risk history), matching `docs/data_contract.md`, enabling instant static deployment of the React workspace alongside optional live FastAPI `/api/stress-test`.
3. **Causal Point-in-Time Computation**:
   - All rolling windows (`20D`, `60D`, `120D`, `250D`), cross-sectional percentile ranks (`PctRank_t`), and monthly walk-forward portfolio selections strictly filter to observations `<= t`.
   - In `ohlcv_live` mode, ADTV and Amihud use real order-matched traded value; floor/ceiling detection uses the raw close against each stock's exchange band; beta is measured against VN-Index (HOSE) or HNX-Index (HNX).
   - In the legacy `eod_close_proxy` fallback, causal turnover proxies depend only on the ticker's baseline tier and trailing `<= t` price dynamics.
4. **LLM Anti-Hallucination Numeric Guard**:
   - `brief/llm_summary.py` extracts every numeric token from generated prose and verifies membership against computed summary tables before accepting any summary; ungrounded numbers trigger deterministic template fallback.

## 3. AI Agent & Regulation RAG (`rag/`)

```mermaid
flowchart LR
    RAW["Regulation PDFs / HTML<br/>(sources.json: URL + access date)"] --> PARSE["corpus.py<br/>pypdf / BeautifulSoup"]
    PARSE --> CHUNK["chunking.py<br/>Điều / khoản + citations"]
    CHUNK --> EMB["embeddings.py<br/>gemini-embedding-001 768d"]
    EMB --> IDX[("data/rag/index<br/>chunks.jsonl + vectors.npy")]
    IDX --> QD[("Qdrant<br/>:memory: or QDRANT_URL")]
    IDX --> BM["bm25.py<br/>uni+bigram, diacritic folding"]
    QD & BM --> RET["retriever.py<br/>vector | bm25 | RRF hybrid"]
    RET --> TOOLS["tools.py<br/>5 tools"]
    TOOLS --> AGENT["agent.py (Custom ReAct)<br/>langchain_agent.py (LangGraph)<br/>autogen_committee.py (3-Agent)"]
    AGENT --> API["/api/ai/agent · /api/ai/committee · /api/rag/search"]
    TOOLS --> MCP["mcp_server.py"]
```

- **Agent Runtimes:** All three runtimes share the same 5 `ToolBox` tools, Qdrant retriever, and value-level `verify_numeric_grounding` guard (with 1 repair turn + deterministic fallback). LangChain/LangGraph wraps the tools as Pydantic `StructuredTool`s in an explicit `StateGraph` ReAct loop (`ToolNode` + `tools_condition`; `create_react_agent` is deprecated since LangGraph 1.0); AutoGen orchestrates `Quant_Risk_Analyst` → `Compliance_Officer` → `Risk_Committee_Chair` in `RoundRobinGroupChat` against Gemini's OpenAI-compatible endpoint (`reflect_on_tool_use=False`).
- **Evaluation:** `scripts/eval_rag.py` runs offline with cached query vectors, inside CI through `tests/test_rag.py`. `scripts/eval_agent_live.py` measures the live agent. Results are in `docs/rag_eval_report.md`.
- **Budgets & Memory:** Custom ReAct is capped at 6 steps, 38 s and 12k estimated context tokens; the LangGraph loop at 6 steps and 32 s; the AutoGen committee at 9 messages and 45 s (past the budget, each falls back to a deterministic summary of the tool calls already made). Each search packs passages into 2,500 tokens. LangChain/AutoGen modules are imported lazily; full-process RSS with all libraries loaded is ~160 MB.
- **Logs:** one JSON object per line (`event`, `request_id`, tool, latency, tokens). API keys and raw prompts are never logged.
