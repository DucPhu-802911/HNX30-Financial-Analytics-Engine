# Phase 4: AI Daily Risk Memo & MLST Workspace Implementation Plan

> Steps use checkboxes for implementation tracking. This document is planning only.
> Commit steps below are for the later Phase 4 implementation run; only this plan file is committed now.

**Goal:** Deliver the Vietnamese AI daily risk memo workflow (retrieval-grounded drafting, numeric anti-hallucination guard, regulation citations, maker/checker edit & approval lifecycle, immutable audit trail, deterministic no-key fallback, and evaluation harness) plus the `MLST` model-validation panel in the Koyfin workspace.

**Architecture:** Reuses the existing `rag/` corpus/chunker/hybrid retriever (`rag/corpus.py`, `rag/index.py`, `rag/retriever.py`), the morning-brief Gemini client and numeric guard (`brief/llm_summary.py`), and the Phase 3 workspace/auth/audit/repository backbone (`risk/desk/`, `api/desk_auth.py`, `api/desk_routes.py`, `supabase/migrations/`). GitHub Actions (`daily_phase1_heavy.yml` via `scripts/build_desk_state.py`) publishes a causal deterministic daily memo alongside proposals and call snapshots. FastAPI exposes bounded `/api/desk/workspaces/{workspace_id}/memos*` endpoints backed by transactional PostgreSQL RPCs (`desk_publish_memo`, `desk_memo_transition`) and append-only `audit_log`. React adds `MEMO` and `MLST` panels to `DeskWorkspaceView` (`web/src/components/desk/`), with `MLST` consuming existing Phase 2 validation artifacts (`dashboard_bundle.json` `marginability` + `data/marginability_eval.json`).

**Tech Stack:** Python 3.12, existing `rag/` (BM25 + Qdrant/numpy dense vectors, `HybridRetriever`), `brief/llm_summary.py`, `risk/desk/`, YAML, FastAPI/Pydantic, Supabase Postgres/PostgREST/Auth, `psycopg[binary]`, `pytest`, React 18, TypeScript, Vite, `react-grid-layout`, `cmdk`, Playwright, and GitHub Actions.

**Spec path:** `docs/superpowers/specs/2026-12-12-risk-desk-workflow-design.md`, sections G6, 6.5, 6.6, 7 (Phase 4) and 7a; engineering invariants in `CLAUDE.md`.

## Global Constraints

- **Free tiers & zero-LLM-key operation:** Everything must run on free tiers (Supabase free, Render free **512 MB RAM**, GitHub Actions) and work end-to-end with **no `GEMINI_API_KEY`**: `HybridRetriever` automatically degrades to BM25 (`rag/retriever.py`), and memo generation falls back to a deterministic Vietnamese template with computed data and retrieved citations (mirroring `brief/llm_summary.py::generate_guarded_summary`).
- **Reuse existing code (no duplicate guards, retrievers, or auth):**
  - Numeric guard & Gemini REST client: `brief/llm_summary.py` (`verify_numeric_grounding`, `extract_numeric_tokens`, `gemini_generate`, `get_gemini_api_key`).
  - RAG corpus, chunking, index, and retrieval: `rag/corpus.py` (`SourceDoc`, `REGULATIONS`, `extract_source`, `write_sources_json`), `rag/chunking.py` (`chunk_document`), `rag/index.py` (`load_index`, `build_chunks`, `corpus_hash`, `save_index`), `rag/retriever.py` (`HybridRetriever`, `Hit`), `rag/agent.py` (`_numbers_from`).
  - Desk persistence, auth, and rate limits: `risk/desk/contracts.py`, `risk/desk/repository.py` (`DeskRepository`, `ALLOWED_TABLES`, `ALLOWED_RPCS`), `risk/desk/workflow.py` (`DeskWorkflow`, `map_repository_error`), `api/desk_auth.py` (`resolve_actor`), `api/desk_routes.py` (`DeskRoute`, `_require_mutation_context`, `_load_accessible_workspace`, `_enforce_mutation_rate_limit`).
  - Causal data helpers: `ingestion/margin_lists/store.py` (`load_lists`, `ineligible_at`), `ingestion/disclosures.py` (`load_events`, `events_known_at`).
- **Zero account IDs in prompts:** Early-warning stats passed into memo prompt construction must be strictly aggregated (counts, exchange/sector breakdowns, total shortfall bn VND). Never pass `account_id` strings to `gemini_generate` or store them inside prompt context payloads.
- **Strict grounding & citations:** Output is Vietnamese with 5 fixed sections. Every standalone number must pass `verify_numeric_grounding`; every regulatory claim must cite a retrieved `[n]` passage ID (`chunk_id` / `doc_number` / article); on any guard failure, missing section, invalid/uncited regulatory claim, or LLM error, discard the LLM draft and fall back to the deterministic template.
- **Maker/checker & append-only audit in Postgres:** New SQL belongs **only** in a new migration file (`supabase/migrations/20261217_desk_memos.sql`) plus matching idempotent DDL in `supabase/schema.sql`. Reuse `desk_owner`, RLS, `desk_reject_mutation()`, `desk_append_audit()`, `desk_transition_idempotency`, no self-check (`checker_id <> maker_id`), visitor read-only (403), retired workspace 409, and system workspace 403. Nightly `desk_rotate_demo` and 7-day `desk_purge_retired_demo` must include the new memo tables cleanly.
- **Render 512 MB RAM budget:** Never load `models/marginability.joblib` or full-market OHLCV parquets in HTTP memo routes; lazy-load only the committed RAG index (`_rag_retriever()` in `api/main.py`) and read bounded desk rows via `DeskRepository`.
- **Honest evaluation numbers:** All metrics in `docs/rag_eval_report.md` and `MLST` must come strictly from real runs (`scripts/eval_memo.py`, `scripts/eval_rag.py`, `data/marginability_eval.json`, `web/public/data/dashboard_bundle.json`). Never invent numbers or edit existing Phase 2 metrics.
- **Koyfin visual discipline:** Neutral chrome (`#131722`, `#eef0f4`, white `1px solid #d8dde6` panels + dark mode), colour only on numbers/tier pills/chart lines, `tabular-nums`, `GridPanel` maximize/Escape, drag/resize persistence, `/` command bar (`cmdk`).
- **Windows PowerShell 5.1:** All commands run from repo root in PowerShell 5.1; web commands return with `Set-Location ..`; never use shell `&&`.

## Review Focus

1. **Account PII (`account_id`) leaks into an LLM prompt or stored prompt context.** Task 3 owns `test_memo_prompt_never_contains_account_ids`: accounts `ACC_0001`..`ACC_0010` exist in `call_snapshots`, yet neither `prompt_context` nor the serialized Gemini prompt contains any `account_id`.
2. **Hallucinated number, sign flip, missing section, or uncited regulatory claim survives into a draft memo.** Task 3 owns `test_memo_guard_rejects_ungrounded_numbers_and_uncited_regulations`: ungrounded numbers, directional sign flips (`tăng 2.5%` when `-2.5%`), missing fixed sections, fabricated `[99]` refs, or uncited legal sentences trigger 1 repair turn and then fall back cleanly to the deterministic Vietnamese template.
3. **Maker self-approves a memo, visitor edits, or `memos` breaks append-only audit / nightly rotation / 7-day purge.** Task 2 owns `test_memo_roles_revisions_audit_and_purge`: visitor write 403, maker review 403, self-check 403, `memo_revisions` rejects `UPDATE`/`DELETE` with SQLSTATE `55000`, `audit_log` records every transition, `desk_rotate_demo` clones the system memo, and `desk_purge_retired_demo` deletes expired workspace memos without FK errors.
4. **No `GEMINI_API_KEY` breaks memo retrieval, API drafting, EOD publish, or CI evaluation.** Tasks 1, 3, 4, and 5 test `GEMINI_API_KEY=""` end-to-end (BM25 retrieval + deterministic Vietnamese memo + offline eval harness).
5. **`MLST` fabricates metrics instead of using Phase 2 artifacts, or `MEMO` loses unsaved edits on maximize / 409 rotation.** Task 6 owns Playwright `memo_lifecycle_and_mlst_validation`: `MLST` renders exact `bundle.marginability` numbers from Phase 2, and `MEMO` preserves unsaved draft text across `GridPanel` maximize/Escape while handling `409` workspace rotation.

---

### Task 1: Margin-lending regulation RAG corpus completion & index verification

**Files:**
- Modify: `rag/corpus.py`, `data/rag/sources.json`, `data/rag/eval/questions.jsonl`, `tests/test_rag.py`
- Create: `data/rag/text/qd1205_2017_ubck.txt`, `data/rag/text/tt96_2020.txt`, `data/rag/text/tt68_2024.txt` (extracted via `scripts/build_rag_corpus.py` from free public sources)
- Modify (via build scripts): `data/rag/index/chunks.jsonl`, `data/rag/index/vectors.npy`, `data/rag/index/manifest.json`, `data/rag/eval/query_vectors.npy`

**Interfaces:**
- Existing `rag/corpus.py` already holds 7 regulation `SourceDoc` entries (`luat_ck_2019`, `tt120_2020`, `tt121_2020`, `qd87_2017_ubck`, `qd352_2021_hose`, `hose_quy_dinh_gd_2025`, `hnx_quy_dinh_gd_2025`). Add the missing margin-lending amendment and disclosure circulars directly referenced by `status_note`s and `data/margin_ineligible_lists.csv`:
  - `qd1205_2017_ubck` (`1205/QĐ-UBCK`, 2017-12-27, amending Clause 5 Article 3 of `87/QĐ-UBCK` on tax-violation ineligibility — directly cited in `data/margin_ineligible_lists.csv`).
  - `tt96_2020` (`96/2020/TT-BTC`, 2020-11-16, Ministry of Finance circular on securities-market information disclosure — audited/reviewed FS deadlines, late filings, warning/control disclosure triggers).
  - `tt68_2024` (`68/2024/TT-BTC`, 2024-09-18, Ministry of Finance circular amending `120/2020/TT-BTC`, `96/2020/TT-BTC`, `121/2020/TT-BTC`).
- Reuse `SourceDoc`, `REGULATIONS`, `extract_source`, `write_sources_json` in `rag/corpus.py`; `chunk_document` in `rag/chunking.py`; `build_chunks`, `corpus_hash`, `save_index` in `rag/index.py`; `scripts/build_rag_corpus.py`; `scripts/build_rag_index.py`.

- [ ] Write failing test `test_margin_regulation_amendments_and_disclosure_chunks` in `tests/test_rag.py`: assert `qd1205_2017_ubck`, `tt96_2020`, and `tt68_2024` exist in `REGULATIONS` and `data/rag/sources.json` with `https://` URLs, `accessed` dates, and `status_note`s; assert `build_chunks()` produces chunks for each and BM25 retrieval returns `qd1205_2017_ubck` for `"vi phạm pháp luật về thuế 1205/QĐ-UBCK"` and `tt96_2020` for `"chậm công bố thông tin báo cáo tài chính"`. Add 3–4 labelled questions for those documents to `data/rag/eval/questions.jsonl`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/test_rag.py -k test_margin_regulation_amendments_and_disclosure_chunks -q`: observe FAIL (documents missing from `REGULATIONS`, `sources.json`, and `data/rag/text/`).
- [ ] Download raw HTML/PDF files from free public Vietnamese legal sources (`luatminhkhue.vn` / `vbpl.vn` / `ssc.gov.vn` / broker reposts, polite <= 1 req/s, cached outside Git in a temporary raw dir), register the 3 `SourceDoc` entries in `rag/corpus.py`, run `.\.venv\Scripts\python.exe scripts/build_rag_corpus.py --raw-dir <dir>` to generate `data/rag/text/*.txt` and `data/rag/sources.json`.
- [ ] Rebuild the committed index and eval query cache when `GEMINI_API_KEY` is configured: run `.\.venv\Scripts\python.exe scripts/build_rag_index.py` and `.\.venv\Scripts\python.exe scripts/eval_rag.py --embed` (if `GEMINI_API_KEY` is unavailable during an offline run, document the blocked dense-embedding rebuild explicitly and verify BM25 tests independently without relaxing `test_committed_index_matches_corpus`).
- [ ] Run `.\.venv\Scripts\python.exe scripts/build_rag_index.py --check` and `.\.venv\Scripts\pytest.exe tests/test_rag.py -q`: observe PASS (`test_committed_index_matches_corpus`, `test_offline_retrieval_quality`, and new corpus tests green).
- [ ] Commit only Task 1 files: `feat(rag): add margin amendment and disclosure regulations to corpus`.

---

### Task 2: Memo schema, maker/checker lifecycle & Postgres persistence

**Files:**
- Create: `supabase/migrations/20261217_desk_memos.sql`, `tests/desk/test_memo_persistence.py`
- Modify: `supabase/schema.sql`, `risk/desk/contracts.py`, `risk/desk/repository.py`, `risk/desk/workflow.py`, `tests/desk/test_persistence.py`

**Interfaces:**
- SQL tables in `supabase/migrations/20261217_desk_memos.sql` (owned by `desk_owner`, RLS enabled, `PUBLIC/anon/authenticated` zero privileges, `service_role` bounded `SELECT` + RPC `EXECUTE` only):
  - `public.memos(workspace_id uuid, id uuid, as_of date, run_id uuid, policy_id uuid, revision integer, status text, source_kind text, title text, sections jsonb, rendered_markdown text, citations jsonb, allowed_numbers jsonb, guard_meta jsonb, prompt_hash text, maker_id uuid, checker_id uuid, checker_reason text, created_at timestamptz, updated_at timestamptz, submitted_at timestamptz, reviewed_at timestamptz)`:
    - `primary key (workspace_id, id)`; FKs `(workspace_id, run_id) -> desk_runs`, `(workspace_id, policy_id) -> policy_versions`.
    - `status in ('draft', 'submitted', 'approved', 'rejected', 'superseded')`; `source_kind in ('deterministic_template', 'gemini', 'maker_edit')`.
    - Partial unique index `uq_memos_active_workspace_as_of` on `(workspace_id, as_of) where status in ('draft', 'submitted', 'approved')` (one active/current memo per business date per workspace; superseded rows preserve history).
    - `constraint chk_memos_no_self_check check (checker_id is null or checker_id <> maker_id)`.
  - `public.memo_revisions(workspace_id uuid, id uuid, memo_id uuid, revision integer, editor_id uuid, editor_role text, source_kind text, sections jsonb, rendered_markdown text, citations jsonb, guard_meta jsonb, edit_note text, created_at timestamptz)`:
    - `primary key (workspace_id, id)`; FK `(workspace_id, memo_id) -> memos`; `unique (workspace_id, memo_id, revision)`.
    - Trigger `trg_memo_revisions_immutable` calling `public.desk_reject_mutation()` on `BEFORE UPDATE OR DELETE OR TRUNCATE` (SQLSTATE `55000`).
- SQL RPCs (all `SECURITY DEFINER`, `desk_owner`, `set search_path = pg_catalog, public`, granted to `service_role` where noted):
  - `desk_publish_memo(p_workspace_id uuid, p_payload jsonb) RETURNS jsonb`: idempotent upsert/publish for `system` or `demo` workspace; skips overwriting if demo workspace already has a `submitted`, `approved`, or `maker_edit` memo for that `as_of`; writes initial `memo_revisions` row and `desk_append_audit` event (`memo_published`).
  - `desk_memo_transition(p_workspace_id uuid, p_actor_id uuid, p_command jsonb, p_request_id uuid default null) RETURNS jsonb`: handles `edit_memo`, `submit_memo`, `review_memo`. Locks workspace row, blocks `system` (403) and retired `demo` (409 with `active_workspace_id` hint), validates `desk_transition_idempotency`, checks `workspace_members` role (`maker` for `edit_memo`/`submit_memo`; `checker` for `review_memo`; `checker <> maker_id` on review; non-whitespace reason required on `reject`), bumps `revision`, appends `memo_revisions`, and calls `desk_append_audit` atomically.
  - Replace/extend `desk_rotate_demo(p_now timestamptz)` to clone the `system` workspace's latest `memos` + `memo_revisions` for `v_sys_run.id` into the new `demo` workspace with `maintenance` provenance + audit event (`memo_cloned_from_system`), and replace/extend `desk_purge_retired_demo(p_now timestamptz)` to delete from `memo_revisions` and `memos` before deleting `workspaces`.
- Python contracts & repository:
  - `risk/desk/contracts.py`: `MemoStatus`, `MemoSourceKind`, `MemoSection`, `MemoCitation`, `MemoGuardMeta`, `Memo`, `MemoRevision`, `MEMO_TRANSITIONS`, `can_transition_memo`, and extend `TransitionKind` (`EDIT_MEMO`, `SUBMIT_MEMO`, `REVIEW_MEMO`).
  - `risk/desk/repository.py`: add `"memos"` (`("workspace_id", (("as_of", "desc"), ("revision", "desc"), ("id", "asc")))`) and `"memo_revisions"` (`("workspace_id", (("revision", "desc"), ("id", "asc")))`) to `_TABLE_SPECS` / `ALLOWED_TABLES`, and add `"desk_publish_memo"`, `"desk_memo_transition"` to `ALLOWED_RPCS`.
  - `risk/desk/workflow.py`: add `DeskWorkflow.memo_transition(actor: DeskActor, command: TransitionCommand, *, request_id: UUID | None = None) -> TransitionResult` routing memo transitions to `desk_memo_transition` with local role/payload fast-fail checks.

- [ ] Write failing tests in `tests/desk/test_memo_persistence.py` (`test_memo_roles_revisions_audit_and_purge`, `test_memo_idempotency_and_concurrency`) and add `"memos"` and `"memo_revisions"` to `DESK_TABLES` / `IMMUTABLE_TABLES` in `tests/desk/test_persistence.py`: test anon/authenticated denied on `memos` and `memo_revisions`, `memo_revisions` UPDATE/DELETE raises SQLSTATE `55000`, maker edit/submit + checker approve/reject + self-check 403 + reject-without-reason 422, idempotency replay vs conflict 409, `desk_rotate_demo` clones system memo, `desk_purge_retired_demo` deletes expired memos without FK errors, and `test_migration_and_schema_bootstrap_postgres_parity` passes.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_persistence.py tests/desk/test_memo_persistence.py -q` (with `DESK_TEST_DATABASE_URL` pointing to disposable Postgres, or pure-Python unit checks locally): observe FAIL on missing migration/tables/contracts.
- [ ] Implement `supabase/migrations/20261217_desk_memos.sql`, copy idempotent DDL into `supabase/schema.sql`, and implement contracts/repository/workflow additions in `risk/desk/contracts.py`, `risk/desk/repository.py`, `risk/desk/workflow.py`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_persistence.py tests/desk/test_memo_persistence.py -q`: observe PASS (and verify in CI `test-desk-postgres` against PostgreSQL 16).
- [ ] Commit only Task 2 files: `feat(desk): add daily memo schema, maker/checker RPCs, and audit`.

---

### Task 3: Grounded Vietnamese memo context builder, LLM synthesizer & deterministic fallback

**Files:**
- Create: `risk/desk/memo.py`, `tests/desk/test_memo_generation.py`
- Modify: `config/desk_workflow.yml`

**Interfaces:**
- Config section `memo:` in `config/desk_workflow.yml`:
  - `language: "vi"`, `max_proposals_in_prompt: 15`, `max_disclosures_in_prompt: 15`, `max_reg_passages: 6`, `rag_mode: "hybrid"`, `llm_temperature: 0.1`, `llm_max_output_tokens: 1800`, `llm_timeout_seconds: 15.0`, `llm_total_budget_seconds: 35.0`, `fixed_section_ids: ["market_overview", "proposals_and_decisions", "early_warning_calls", "disclosures_and_watch", "regulatory_basis"]`.
- `risk/desk/memo.py`:
  - `FIXED_MEMO_SECTIONS: tuple[tuple[str, str], ...]` defining the 5 Vietnamese sections:
    1. `("market_overview", "1. Bối cảnh & Biến động so với phiên trước")`
    2. `("proposals_and_decisions", "2. Đề xuất danh mục ký quỹ & Quyết định bàn rủi ro")`
    3. `("early_warning_calls", "3. Cảnh báo sớm tài khoản (Tổng hợp)")`
    4. `("disclosures_and_watch", "4. Sự kiện công bố thông tin & Lưu ý giám sát")`
    5. `("regulatory_basis", "5. Cơ sở pháp lý & Trích dẫn quy định")`
  - `build_memo_context(as_of: date, *, proposals: Sequence[Mapping[str, Any]], decisions: Sequence[Mapping[str, Any]], prev_proposals: Sequence[Mapping[str, Any]] | None = None, call_rows: Sequence[Mapping[str, Any]], prev_call_rows: Sequence[Mapping[str, Any]] | None = None, disclosures: pd.DataFrame | None = None, official_lists: pd.DataFrame | None = None, retriever: HybridRetriever | None = None, desk_cfg: Mapping[str, Any] | None = None, rag_mode: str | None = None) -> MemoContext`:
    - Strictly enforces `<= as_of` on disclosures (`events_known_at`) and official lists (`ineligible_at`).
    - Computes exact deltas vs yesterday (new removals, ratio cuts, restorations, call/force-sell count deltas, shortfall bn VND delta).
    - Aggregates `call_rows` into summary metrics (`total_accounts`, `margin_call_count`, `force_sell_count`, `data_missing_count`, `newly_crossing_count`, `total_shortfall_bn_vnd`, per-exchange counts) and **explicitly strips/forbids `account_id`** from `MemoContext.prompt_facts` (defensive assertion raises `ValueError` if any `account_id` key or `ACC_` token appears in serialized prompt facts).
    - Queries `HybridRetriever.search(...)` using Vietnamese regulatory queries derived from today's triggers (margin eligibility criteria Art. 3 `87/QĐ-UBCK`, tax violation `1205/QĐ-UBCK`, margin maintenance/call `87/QĐ-UBCK` Art. 5–7, disclosure/late filing `96/2020/TT-BTC`, `120/2020/TT-BTC`) and packs unique `MemoCitation` refs `[1]..[k]`.
  - `collect_memo_allowed_numbers(ctx: MemoContext) -> list[str]`: combines `rag.agent._numbers_from(ctx.prompt_facts)` + `extract_numeric_tokens` over retrieved citation `citation`, `doc_number`, `text`, `ref`, plus `1..len(FIXED_MEMO_SECTIONS)` section indices.
  - `validate_memo_output(sections: Sequence[MemoSection], allowed_numbers: Iterable[str], citations: Sequence[MemoCitation]) -> MemoValidationResult`:
    - Checks all 5 fixed section IDs are present and non-whitespace.
    - Runs `brief.llm_summary.verify_numeric_grounding` across every section body and full rendered markdown.
    - Checks citation validity & precision: every `[n]` token in prose resolves to `1..len(citations)`; `regulatory_basis` and any regulatory claim sentence (matching legal keywords `Điều`, `Khoản`, `Thông tư`, `Quyết định`, `QĐ-UBCK`, `TT-BTC`, `Luật`, `nghị định`, `không đủ điều kiện`) must include at least one valid `[n]` citation.
  - `build_deterministic_memo(ctx: MemoContext) -> MemoDraft`: generates deterministic Vietnamese prose for all 5 sections strictly from `ctx.prompt_facts` and `ctx.citations`, always passing `validate_memo_output`.
  - `generate_daily_memo(ctx: MemoContext, *, use_llm: bool = True, api_key: str | None = None, generator_fn: Callable[..., dict[str, Any]] | None = None) -> MemoDraft`:
    - If `use_llm` and non-empty key (`api_key` or `get_gemini_api_key()`), calls `gemini_generate` (or injected `generator_fn` for offline tests) asking for strict JSON keyed by the 5 fixed section IDs in Vietnamese.
    - Runs `validate_memo_output`; on failure, runs at most **1** repair call naming rejected numbers / uncited claims / missing sections; if still failing (or HTTP error / blocked candidate / no key), falls back to `build_deterministic_memo(ctx)` with `guard_meta` recording `source` (`gemini` | `deterministic_template` | `deterministic_fallback_guard_rejected` | `deterministic_fallback_llm_unavailable`), `repaired`, `rejected_numbers`, `citation_errors`, `missing_sections`, and `mode_used` (`bm25` vs `hybrid`).

- [ ] Write failing tests in `tests/desk/test_memo_generation.py`:
  - `test_memo_prompt_never_contains_account_ids`: pass synthetic `ACC_0001`..`ACC_0010` call rows; assert `prompt_facts` has aggregated counts/shortfall only and serialized prompt string contains zero `ACC_` / `account_id` tokens.
  - `test_memo_guard_rejects_ungrounded_numbers_and_uncited_regulations`: scripted `generator_fn` outputs (a) hallucinated number `99.99%`, (b) directional sign flip `tăng 2.5%` when `-2.5`, (c) uncited regulatory claim `"Theo Quyết định 87/QĐ-UBCK tỷ lệ tối thiểu 50%"` without `[1]`, (d) fabricated `[99]`, and (e) missing `regulatory_basis` section — verify 1 repair attempt and clean fallback to `deterministic_template`, with `guard_passed=True` on final output.
  - `test_memo_works_without_gemini_key`: `GEMINI_API_KEY=""` + `HybridRetriever(load_index(), embed_query=None)` produces all 5 Vietnamese sections, valid `[n]` citations, `mode_used` starting with `"bm25"`, and `guard_passed=True`.
  - `test_memo_context_respects_as_of_lookahead`: appending future disclosures/lists dated after `as_of` does not change `MemoContext` or generated memo text.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_memo_generation.py -q`: observe FAIL (`risk/desk/memo.py` absent).
- [ ] Implement `config/desk_workflow.yml` (`memo:` section) and `risk/desk/memo.py`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_memo_generation.py tests/test_rag.py -q`: observe PASS.
- [ ] Commit only Task 3 files: `feat(desk): implement grounded Vietnamese risk memo generator and guard`.

---

### Task 4: Memo API routes, daily EOD memo publishing & pipeline wiring

**Files:**
- Modify: `api/desk_routes.py`, `scripts/build_desk_state.py`, `.github/workflows/daily_phase1_heavy.yml`, `web/src/types/desk.ts`, `web/src/utils/deskApi.ts`
- Create: `tests/desk/test_memo_api.py`

**Interfaces:**
- New endpoints on `desk_router` in `api/desk_routes.py` (all using `DeskRoute`, `_reject_query_tokens`, `_load_accessible_workspace`, `_resolve_actor_or_http`, `Cache-Control: no-store`, bounded pagination `DEFAULT_PAGE_LIMIT`/`MAX_PAGE_LIMIT`, and no ML/embedding model training or whole-book CSV loading):
  - `GET /api/desk/workspaces/{workspace_id}/memos?as_of=YYYY-MM-DD&cursor=&limit=100 -> DeskPage[Memo]`
  - `GET /api/desk/workspaces/{workspace_id}/memos/{memo_id} -> {memo: Memo, revisions: list[MemoRevision]}`
  - `POST /api/desk/workspaces/{workspace_id}/memos/draft` (`DraftMemoRequest`: `{as_of?: date, use_llm?: bool = True}`) -> authenticated `maker` or `checker` + `Idempotency-Key`; loads bounded workspace `proposals`, `decisions`, latest `desk_runs`, `call_snapshots` summary, causal `data/disclosure_events.csv` + `data/margin_ineligible_lists.csv`, and lazy `_rag_retriever()` from `api/main.py` (using BM25 if no key); calls `generate_daily_memo`; persists atomically via `desk_publish_memo` (`201` created / `200` replayed).
  - `POST /api/desk/workspaces/{workspace_id}/memos/{memo_id}/edit` (`EditMemoRequest`: `{sections: list[MemoSectionInput], edit_note?: str, expected_revision: int}`) -> `maker` only + `Idempotency-Key`; validates fixed section IDs & non-empty prose, re-runs `validate_memo_output` against stored `allowed_numbers` and `citations` (rejecting with `422` if ungrounded numbers or invalid `[n]` citations are introduced, or updating `guard_meta`), and transitions via `DeskWorkflow.memo_transition` (`edit_memo`).
  - `POST /api/desk/workspaces/{workspace_id}/memos/{memo_id}/submit` (`SubmitMemoRequest`: `{expected_revision: int}`) -> `maker` only + `Idempotency-Key`; transitions `draft|rejected -> submitted` via `DeskWorkflow.memo_transition` (`submit_memo`).
  - `POST /api/desk/workspaces/{workspace_id}/memos/{memo_id}/review` (`ReviewMemoRequest`: `{action: Literal["approve", "reject"], reason?: str, expected_revision: int}`) -> `checker` only + `Idempotency-Key`; enforces no self-check and non-whitespace reject reason; transitions `submitted -> approved|rejected` via `DeskWorkflow.memo_transition` (`review_memo`).
- `scripts/build_desk_state.py`:
  - Add `publish_daily_memo(..., repo, workspace_id, as_of, run_id, policy_id, proposals, call_rows, lists, events, use_llm=False)` invoked during `build_desk_state` (when `not dry_run` and `not historical_policy_only` and `job_id is None`) after `desk_publish_run` succeeds, so daily EOD runs in `.github/workflows/daily_phase1_heavy.yml` populate deterministic Vietnamese memos for `system` and active `demo` workspaces (never overwriting human-edited demo drafts). Dry-run mode (`--dry-run`) prints memo section/citation counts without DB writes.
- Frontend API types/client in `web/src/types/desk.ts` and `web/src/utils/deskApi.ts`:
  - `MemoRow`, `MemoRevisionRow`, `MemoDetailResponse`, `MemoCitation`, `MemoSection`, `MemoGuardMeta`; functions `fetchMemos`, `fetchMemoDetail`, `draftMemo`, `editMemo`, `submitMemo`, `reviewMemo` with strict `validateResponse` envelope checks.

- [ ] Write failing tests in `tests/desk/test_memo_api.py`: test `GET /memos`, `GET /memos/{id}`, `POST /memos/draft` with `GEMINI_API_KEY=""` (returns `201` deterministic Vietnamese memo, zero `account_id` in prompt context), visitor mutation `403`, maker `review` `403`, checker `edit/submit` `403`, self-check `403`, empty reject reason `422`, ungrounded edit `422`, retired workspace `409` with `active_workspace_id`, system workspace `403`, idempotency replay `200`, and `scripts/build_desk_state.py --as-of 2026-12-11 --dry-run` reports memo counts.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_memo_api.py -q`: observe FAIL (routes and publish hook absent).
- [ ] Implement routes in `api/desk_routes.py`, memo publish step in `scripts/build_desk_state.py`, `.github/workflows/daily_phase1_heavy.yml` (add optional `--memo-llm` / default deterministic note), and typed client methods in `web/src/types/desk.ts` + `web/src/utils/deskApi.ts`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_memo_api.py tests/desk/test_api.py tests/desk/test_pipeline.py -q` and `.\.venv\Scripts\python.exe scripts/build_desk_state.py --as-of 2026-12-11 --dry-run`: observe PASS.
- [ ] Commit only Task 4 files: `feat(desk): expose memo API routes and daily EOD memo publishing`.

---

### Task 5: Offline & live memo evaluation harness and `docs/rag_eval_report.md` update

**Files:**
- Create: `risk/desk/memo_eval.py`, `scripts/eval_memo.py`, `data/rag/eval/memo_eval_days.jsonl`, `tests/desk/test_memo_eval.py`
- Modify: `docs/rag_eval_report.md`, `.github/workflows/ci.yml`

**Interfaces:**
- Fixed evaluation dataset `data/rag/eval/memo_eval_days.jsonl`: 6 real historical trading days spanning 2024–2026 (including HOSE/HNX quarterly list announcement dates and high-disclosure days from committed `data/margin_ineligible_lists.csv`, `data/disclosure_events.csv`, and `data/full_market/`). Each JSONL record stores `as_of`, `prev_as_of`, `description`, `expected_reg_doc_ids` (e.g. `["qd87_2017_ubck", "qd1205_2017_ubck", "tt96_2020"]`), and `expected_facts` computed strictly from the real data at `as_of` (e.g. `official_ineligible_count`, `newly_added_tickers`, `disclosure_event_count`, `call_warning_count` under synthetic book).
- `risk/desk/memo_eval.py`:
  - `load_memo_eval_days(path: Path = MEMO_EVAL_DAYS_FILE) -> list[dict[str, Any]]`
  - `score_memo_case(draft: MemoDraft, ctx: MemoContext, case: Mapping[str, Any]) -> dict[str, Any]`: computes `numeric_grounding_passed` (`bool`), `pre_fallback_grounding_passed` (`bool | None`), `citation_precision` (cited valid `[n]` refs whose retrieved chunk belongs to regulation corpus / total `[n]` refs cited; `1.0` if expected citations > 0 and all valid, `0.0` if uncited regulatory claims exist), `section_completeness` (present valid non-empty fixed sections / `5`), `fact_recall` (matched `expected_facts` / total `expected_facts`), and `has_pii_leak` (`bool`, checks for any `account_id`).
  - `evaluate_memo_suite(cases: Sequence[Mapping[str, Any]], *, use_llm: bool = False, api_key: str | None = None) -> dict[str, Any]`: runs `build_memo_context` + `generate_daily_memo` across all `cases` (using real committed datasets + `HybridRetriever(load_index())`), aggregates `numeric_grounding_pass_rate`, `citation_precision`, `section_completeness`, `fact_recall`, `fallback_rate`, `pii_leak_count`, `latency_ms`, and per-day breakdown.
  - `render_memo_eval_markdown(report: Mapping[str, Any]) -> str`: renders `## Daily Risk Memo Evaluation` table for `docs/rag_eval_report.md`, preserving the existing `RAG Retrieval Evaluation` and `Live agent evaluation` sections above it (matching `scripts/eval_agent_live.py`'s non-destructive section update pattern).
- `scripts/eval_memo.py`:
  - CLI `--offline` (default, no network, runs BM25 + deterministic template in CI) and `--live` (requires `GEMINI_API_KEY`, runs Gemini synthesis + guard + repair + fallback). Writes `data/rag/eval/memo_eval_report.json` and updates `docs/rag_eval_report.md` from the real run only.
- CI integration in `.github/workflows/ci.yml`: run `python scripts/eval_memo.py --offline --dry-run` (or assert metrics in `pytest` without rewriting tracked docs during CI).

- [ ] Write failing tests in `tests/desk/test_memo_eval.py`: test metric computation on controlled good, ungrounded, uncited, incomplete-section, and PII-leaking `MemoDraft` fixtures; test that `data/rag/eval/memo_eval_days.jsonl` has >= 5 real dates with zero look-ahead (`expected_facts` match real `as_of` slices); test `evaluate_memo_suite(..., use_llm=False)` achieves `100%` numeric grounding, `100%` section completeness, `>= 0.90` citation precision, and `0` PII leaks without `GEMINI_API_KEY`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_memo_eval.py -q`: observe FAIL (`risk/desk/memo_eval.py` and dataset absent).
- [ ] Implement `risk/desk/memo_eval.py`, `scripts/eval_memo.py`, `data/rag/eval/memo_eval_days.jsonl`, and `.github/workflows/ci.yml` offline eval verification step.
- [ ] Run `.\.venv\Scripts\python.exe scripts/eval_memo.py --offline` (and `--live` if `GEMINI_API_KEY` is configured; never invent live numbers if unavailable) to populate real measured metrics in `data/rag/eval/memo_eval_report.json` and `docs/rag_eval_report.md`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_memo_eval.py -q`: observe PASS.
- [ ] Commit only Task 5 files: `feat(desk): add daily risk memo evaluation harness and report`.

---

### Task 6: `MEMO` and `MLST` panels in the Koyfin workspace

**Files:**
- Create: `web/src/components/desk/MemoPanel.tsx`, `web/src/components/desk/MlstPanel.tsx`
- Modify: `web/src/types/market.ts`, `web/src/types/desk.ts`, `web/src/utils/deskApi.ts`, `web/src/views/DeskWorkspaceView.tsx`, `web/src/components/CommandPalette.tsx`, `web/src/components/Sidebar.tsx`, `web/src/components/TopBar.tsx`, `web/src/App.tsx`, `web/src/styles/koyfin.css`, `web/tests/desk-client.test.cjs`, `web/tests/desk-workflow.spec.ts`

**Interfaces:**
- `MemoPanel(props: { workspaceId: string; session: DeskSession | null; refreshToken?: number; onDataChanged?: () => void; onWorkspaceRetired?: (activeWorkspaceId: string | null) => void }): JSX.Element` in `web/src/components/desk/MemoPanel.tsx`:
  - Renders today's / selected `as_of` Vietnamese memo in 5 fixed collapsible/readable sections, clickable `[n]` citation pills (showing `citation`, `doc_title`, `doc_number`, `status_note`, and external `url`), `guard_meta` status badge (`deterministic_template` / `gemini` / `repaired` / `guard_passed`), and revision timeline.
  - Maker actions: "Tạo / Làm mới nháp" (`draftMemo`), inline per-section textarea editor (draft text retained across `GridPanel` maximize/Escape and `409` conflicts), "Lưu chỉnh sửa" (`editMemo`), "Trình duyệt" (`submitMemo`).
  - Checker actions: "Phê duyệt" / "Từ chối" (`reviewMemo`, non-whitespace reason required for reject; blocked on own draft).
  - Visitor: full read-only view with citation inspection; mutation controls hidden/disabled.
  - Offline / error handling: `401/403/409/422/503` banners, explicit stale label on network outage, no simulated offline writes.
- `MlstPanel(props: { marginability: MarginabilityBundle | null | undefined; onSelectTicker?: (ticker: string) => void }): JSX.Element` in `web/src/components/desk/MlstPanel.tsx`:
  - Consumes existing Phase 2 `bundle.marginability` (`MarginabilityBundle` in `web/src/types/market.ts`, produced by `risk/marginability/score.py::build_marginability_bundle_payload` from `models/marginability.joblib` and `data/marginability_eval.json`).
  - Displays:
    1. KPI strip (`Selected Model` + `score_semantics` / `calibration_method`, `Macro PR-AUC`, `Macro P@20` + `Lift@20`, `Walk-Forward Folds` included/evaluated + `base_rate`).
    2. Out-of-sample Model vs Baselines comparison table (`Selected Procedure`, `Tier Rule (D/E)`, `Published-Rule Proxy`, `Logistic Regression`, `HistGradientBoosting`) across `Macro PR-AUC`, `Pooled PR-AUC`, `Macro ROC-AUC`, `Macro P@20`, `Macro R@20`, `Lift@20`, `Pooled Brier`.
    3. Per-exchange (`HOSE` vs `HNX`) breakdown + secondary `removed_next` summary card + model-selection inner-split summary (`model_selection.inner_split`).
    4. Top-50 Predicted Ineligibility Watchlist (`scores_top`: filter by exchange `ALL | HOSE | HNX`, clickable ticker -> `SEC`, `p_ineligible_next` %, top occlusion feature contributions).
  - Strictly `tabular-nums`, neutral Koyfin chrome, colour only on numeric comparison highlights/badges, explicit unavailable state when `marginability` is missing.
- Navigation & workspace integration:
  - Extend `FunctionCode` (`web/src/types/market.ts`) and `DeskFunctionCode` / `DeskPanelId` (`web/src/types/desk.ts`) with `'MEMO' | 'MLST'` and `'memo' | 'mlst'`.
  - Add `MEMO` and `MLST` to `FUNCTIONS` in `web/src/components/CommandPalette.tsx`, `NAV_ITEMS` in `web/src/components/Sidebar.tsx`, `FN_TITLES` and grid-toolbar check in `web/src/components/TopBar.tsx`, and `isDeskView` routing in `web/src/App.tsx` (passing `bundle.marginability` and `onSelectTicker` into `DeskWorkspaceView`).
  - Update `DeskWorkspaceView.tsx` (`DEFAULT_DESK_LAYOUTS`, `DESK_LAYOUT_STORAGE_KEY = 'vn_desk_layout_v2'` with safe fallback if `v1` is present) so all 5 desk panels (`proposals`, `calls`, `memo`, `audit`, `mlst`) mount in `GridPanel` with drag/resize, maximize/Escape, and layout persistence.

- [ ] Write failing client & Playwright tests first:
  - In `web/tests/desk-client.test.cjs`: validate `fetchMemos`, `fetchMemoDetail`, `draftMemo`, `editMemo`, `submitMemo`, `reviewMemo` response envelopes and error mapping.
  - In `web/tests/desk-workflow.spec.ts`:
    - `memo_draft_edit_citations_and_checker_approval`: `/` + `MEMO` focuses the panel; visitor cannot edit/submit/approve; maker drafts & edits a Vietnamese section, clicks `[1]` citation pill to inspect `87/QĐ-UBCK`, submits; checker approves (and maker cannot self-approve); maximize/Escape keeps unsaved edit text; `409` workspace rotation clears old selection cleanly.
    - `mlst_displays_phase2_metrics_and_top_scores`: `/` + `MLST` focuses the panel; renders exact `bundle.marginability` Macro PR-AUC, P@20, HOSE/HNX breakdown, and `scores_top` rows with `tabular-nums`; exchange filter and ticker click work in both classic and dark themes.
- [ ] Run `Set-Location web; npm run test:desk; Set-Location ..`: observe FAIL (MEMO/MLST components and routes absent).
- [ ] Implement `MemoPanel.tsx`, `MlstPanel.tsx`, types, API client helpers, navigation wiring, `DeskWorkspaceView.tsx`, and CSS rules in `koyfin.css`.
- [ ] Run `Set-Location web; node --test tests/web_utils.test.mjs; npm run test:desk; npm run build; Set-Location ..`: observe PASS.
- [ ] Run full verification suite from repo root:
  - `.\.venv\Scripts\pytest.exe -q` (and PostgreSQL-backed `tests/desk` in CI / local Postgres when available)
  - `.\.venv\Scripts\python.exe scripts/secret_scan.py` (0 findings)
  - `.\.venv\Scripts\python.exe scripts/eval_memo.py --offline` (real measured output in `docs/rag_eval_report.md`)
- [ ] Commit only Task 6 files: `feat(web): add MEMO and MLST panels to desk workspace`.

## Spec & Scope Notes

- **Phase 5 (Docs & CV):** README refresh, architecture diagram, BRD update, and CV bullets with measured numbers only remain Phase 5 per `docs/superpowers/specs/2026-12-12-risk-desk-workflow-design.md` Section 7.
- **Offline vs Live API Key runs:** Tasks 1, 3, 4, and 5 execute deterministically in CI with `GEMINI_API_KEY=""` (BM25 retrieval + deterministic Vietnamese template + offline eval). Live Gemini embedding rebuild (`scripts/build_rag_index.py`, `scripts/eval_rag.py --embed`) and live memo LLM eval (`scripts/eval_memo.py --live`) require a valid `GEMINI_API_KEY` at execution time and record only observed run outputs.
