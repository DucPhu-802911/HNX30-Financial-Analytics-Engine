# Phase 3: Risk Desk Workflow Implementation Plan

> Steps use checkboxes for implementation tracking. This document is planning only.
> Commit steps below are for a later implementation run; do not commit while writing this plan.

**Goal:** Turn daily ticker proposals and synthetic account warnings into a reviewable,
maker/checker workflow with versioned policies, immutable audit history and reproducible exports.

**Architecture:** GitHub Actions computes full-market proposals and account snapshots after EOD.
The existing free Supabase project stores workspace-scoped workflow state; transactional SQL
functions enforce transitions and write audit events together. The existing Render FastAPI service
authenticates callers and serves bounded `/api/desk/*` requests. React adds DESK, CALL and AUDIT
to the existing Koyfin workspace. No model loading or whole-book analysis in desk HTTP requests.

**Tech Stack:** Python 3.12, pandas, existing risk/model modules, YAML, FastAPI/Pydantic,
Supabase Postgres/PostgREST/Auth, requests/httpx, pytest, PostgreSQL integration tests,
React 18, TypeScript, Vite, react-grid-layout, cmdk, Playwright and GitHub Actions.

**Spec path:** `docs/superpowers/specs/2026-12-12-risk-desk-workflow-design.md`, sections
6.3, 6.4, 6.6, 7 Phase 3 and 7a; engineering invariants in `CLAUDE.md`.

## Global Constraints

- Free tiers only: existing Supabase VN project, existing Render free API with **512 MB RAM**,
  existing keep-alive, GitHub Actions and optional Databricks Free. Jobs must work when Databricks
  triggers are unavailable. No new paid service or always-on worker.
- Two authenticated demo roles: analyst = **maker**, head of risk = **checker**. Supabase Auth
  email login; demo credentials displayed on the login page. Unauthenticated visitor is read-only.
  A maker cannot check their own batch; an override requires a non-whitespace reason.
- State sequence: `proposed -> decided (approve|override) -> submitted -> approved|rejected ->
  exported`. Only approved policy changes can be exported. Section 7a.3 takes precedence over
  the general export wording: the operational call list needs **no checker approval** and always
  identifies the last approved policy it uses.
- Append-only audit, enforced in Postgres, with **no UPDATE/DELETE** permitted on audit rows,
  including through the API's server role. Every transition and export registration is audited
  atomically. RLS enabled; browsers never read/write tables directly. The server key stays server-side.
- Public demo writes stay in the active demo workspace. Recreate it **nightly** from the system's
  own state; delete old demo workspaces **after 7 days**. System workspace is never browser-writable.
  Audit immutability holds within a retained workspace; whole-workspace retention is a separate,
  maintenance-only operation, not an audit-row deletion exception.
- Export is **our own documented CSV/JSON schema plus SHA-256 manifest** in
  `docs/data_contract.md`. No vendor format or core-system compatibility claim.
- Official ineligibility is a hard rule at **0%**: automatic `remove (regulatory)`, cited list,
  no positive override. Policy v1 uses today's tier-rule ratios with official exclusions set to 0%.
- Full HOSE/HNX listed common-stock universe for proposals, not dashboard top 50 scores or the
  100-name dashboard universe. Keep dashboard headline calculations unchanged.
- Zero look-ahead: prices/events/financials/announcements visible only at `as_of`; reuse
  `ineligible_at`'s announce-date semantics. Preserve actual `data_mode`; use
  `eod_close_proxy` wherever value/volume is proxied. Synthetic accounts are explicitly labelled.
- Risk weights and tier rules remain in `config/risk_weights.yml`; proposal thresholds go in
  `config/desk_workflow.yml`. New threshold values below are demo design choices, not claims of
  model calibration or regulatory requirements. Report only computed results.
- Preserve Koyfin chrome: `#131722`, `#eef0f4`, white panels with `1px solid #d8dde6` borders;
  colour only numbers (`#0d9452`/`#d9383a`), tier pills and chart comparison lines. Keep dark mode,
  tabular numerals, compact panel headers, maximize, drag/resize and layout persistence.
- All commands below run in Windows PowerShell 5.1 from the repository root unless stated.
  Web commands return with `Set-Location ..`; do not use shell `&&`.

## Review Focus

1. **A prohibited ticker survives as lendable because the scorer excluded it.** Task 2 owns
   `test_official_exclusion_survives_missing_model_score`: HBS at 40% becomes 0% with a source URL,
   although absent from `score_today`; Task 4 tests positive override rejection at the DB boundary.
2. **A refresh loses pending work or lets a checker approve obsolete evidence.** Task 4 owns
   `test_refresh_and_concurrent_approval_are_atomic`: changed evidence invalidates the old decision,
   stale revision returns 409, two concurrent approvals produce exactly one policy version.
3. **The desk calls the wrong accounts using a draft ratio, wrong exchange band or wrong units.**
   Task 3 owns `test_calls_use_approved_policy_and_exchange_band`: approved 50%, draft 20%,
   VND 1,000,000,000 collateral and VND 340,000,000 debt give the pinned results in Task 3.
4. **Shared demo credentials can alter system state or erase the audit trail during reset.**
   Task 1 owns `test_audit_dml_and_browser_table_access_denied`; Task 6 owns
   `test_rotation_retains_seven_days_and_never_purges_system`, including direct partition access.
5. **An exported file is unapproved, mismatched to its policy, or changes on retry.** Task 5 owns
   `test_export_gate_snapshot_and_manifest`: proposed/submitted/rejected batches return 409,
   approved artifacts have matching version IDs and exact byte hashes, retries are byte-identical.

---

### Task 1: Workspace schema, immutable audit and transactional repository

**Files:** Create `risk/desk/__init__.py`, `risk/desk/contracts.py`, `risk/desk/repository.py`,
`supabase/migrations/20261213_desk_workflow.sql`, `tests/desk/conftest.py`,
`tests/desk/test_persistence.py`; modify `supabase/schema.sql`, `requirements.txt`,
`.github/workflows/ci.yml`. Test fixtures create disposable PostgreSQL databases, never wipe the
existing Supabase project. Add `psycopg[binary]` for DB tests/maintenance.

**Interfaces:** Define shared typed contracts in `contracts.py`; IDs are UUIDs, timestamps UTC,
business dates Asia/Ho_Chi_Minh, ratios decimal percentage points in `[0, 50]`, money integer VND.
All child keys/FKs include `workspace_id`; never join child records on ID alone.

- Tables: `workspaces(id, kind, created_at, retired_at, generation, current_policy_id, source_run_id)`
  and `workspace_members(workspace_id, user_id, role)`; roles `maker|checker`, kinds `system|demo`.
  One system and one active public demo workspace; immutable retired generations are readable only.
- `desk_runs(workspace_id, id, as_of, input_hash, evidence, data_mode, model_version, config_hash)`;
  evidence contains official membership, source URLs/dates, tier ratios and scores, all as-of bounded.
- `policy_versions(workspace_id, id, version, parent_id, batch_id, as_of, approved_by, approved_at,
  source_kind)` and `policy_items(workspace_id, policy_id, exchange, ticker, ratio_pct)`.
  Unique workspace/version and workspace/batch. Versions/items are immutable snapshots.
- `proposals(workspace_id, id, ticker, exchange, as_of, revision, supersedes_id, base_policy_id,
  run_id, action, current_ratio_pct, proposed_ratio_pct, p_ineligible_next, reasons, status)`;
  actions `cut_ratio|remove|restore|no_change`; partial unique workspace/ticker for active
  `proposed|decided|submitted` rows. Superseded rows retain evidence, decisions and timestamps.
- `decisions(workspace_id, id, proposal_id, proposal_revision, maker_id, action, ratio_pct,
  reason, created_at)`; append-only decisions, actions `approve|override`.
  `batches(workspace_id, id, maker_id, base_policy_id, run_id, revision, status, checker_id,
  checker_reason, created_at)` and `batch_items(workspace_id, batch_id, proposal_id, decision_id)`.
- `loan_books(workspace_id, id, as_of, source_kind, seed, accounts, content_hash)`;
  Phase 3 accepts `source_kind=synthetic` only. `call_snapshots(workspace_id, id, as_of,
  policy_id, book_id, run_id, data_mode, rows, content_hash)` holds all computed account rows.
- `export_artifacts(workspace_id, id, batch_id, policy_id, call_snapshot_id, schema_version,
  files, manifest, created_at)` stores immutable exact bytes, not regenerable URLs; unique
  workspace/package-kind/batch/policy/snapshot/schema key. `exports(workspace_id, id, artifact_id,
  actor_id, idempotency_key, created_at)` records registrations, unique workspace/idempotency_key.
  `desk_jobs(workspace_id, id, kind, input_hash, status, attempts, created_at)` is a durable outbox.
- `audit_log(workspace_id, event_id, entity_type, entity_id, action, actor_id, actor_role,
  before_state, after_state, reason, request_id, created_at)` partitioned by workspace;
  unique workspace/event. Events reference immutable IDs; do not copy full loan books into audit.
- Repository: `DeskRepository.rpc(name: str, params: dict[str, Any]) -> Any` and
  `DeskRepository.page(table: str, workspace_id: UUID, *, cursor: str | None, limit: int) -> dict`.
  Allowlisted tables/RPCs only; reuse `resolve_credentials`/`supabase_headers` from
  `databricks/sync_to_supabase.py`, including support for `sb_secret_` keys.
- SQL infrastructure: `desk_reject_mutation() RETURNS trigger`,
  `desk_append_audit(p_workspace_id uuid, p_event jsonb) RETURNS uuid`.
  Workflow RPC bodies arrive in Task 4; the repository never emulates transactions with REST upserts.

- [ ] Write `test_audit_dml_and_browser_table_access_denied`: with real database roles,
  anon/authenticated SELECT/INSERT fail on every new table; service role can SELECT audit but
  INSERT/UPDATE/DELETE/TRUNCATE fail. Attempt direct audit-partition access too. In a privileged
  trigger test, UPDATE and DELETE raise SQLSTATE `55000`; original reason remains `liquidity cut`.
  `test_workspace_fk_and_open_proposal_unique` rejects a cross-workspace decision and a second
  active HBS proposal; two historical superseded revisions remain readable.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_persistence.py -q` with
  `DESK_TEST_DATABASE_URL` pointing to disposable Postgres: FAIL for absent tables/functions.
  Missing test DB is a setup failure for this command, not a successful skip.
- [ ] Implement the listed schema/contracts/repository. RLS on every table and audit partition,
  revoke PUBLIC/anon/authenticated table and RPC access. Grant service role bounded reads and
  specific RPC execution only, no direct workflow DML. Security-definer functions use a locked
  search_path and non-login owner. Triggers reject audit UPDATE/DELETE and TRUNCATE; no bypass flag.
  Copy the idempotent DDL into the schema bootstrap and test migration/bootstrap parity.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_persistence.py -q`: PASS against Postgres.
  CI supplies a free PostgreSQL service and runs these tests, not merely SQL-text assertions.
- [ ] Commit only Task 1 files: `feat(desk): add workspace persistence and immutable audit`.

### Task 2: Full-universe proposals, initial policy and pending carry-over

**Files:** Create `risk/desk/proposals.py`, `config/desk_workflow.yml`,
`tests/desk/test_proposals.py`; modify `risk/desk/contracts.py`,
`supabase/migrations/20261213_desk_workflow.sql`, `supabase/schema.sql`.

**Interfaces:**
- `build_tier_snapshot(as_of: date, *, inputs: dict[str, Any], risk_cfg: dict) -> pd.DataFrame`:
  reuse full-market loaders, `build_features` and `map_risk_tier`; feature output includes
  risk_score/ADTV but does not currently expose suggested_margin_ratio. Do not read dashboard top 50.
- Consume `score_today(as_of, *, model_bundle=None, model_path=DEFAULT_MODEL_PATH, ohlcv=None,
  delisted_ohlcv=None, benchmark_ohlcv=None, events=None, financials=None, lists=None,
  universe_history=None, cfg=None) -> pd.DataFrame` from `risk/marginability/score.py`.
  Its columns are `ticker, exchange, p_ineligible_next, top_reasons`; officially ineligible and
  insufficient-history names may be absent. Use the full active common-stock universe as the join base.
- `build_initial_policy(as_of: date, tiers: pd.DataFrame, lists: pd.DataFrame) -> list[PolicyItem]`;
  `build_proposals(as_of: date, tiers: pd.DataFrame, scores: pd.DataFrame, lists: pd.DataFrame,
  disclosures: pd.DataFrame, policy: PolicySnapshot, cfg: dict) -> list[ProposalDraft]`.
- SQL `desk_refresh_proposals(p_workspace_id uuid, p_run_id uuid, p_rows jsonb) RETURNS jsonb`:
  consumes `desk_runs`, `policy_versions`, `policy_items`, `proposals`, `decisions`, `batches`;
  produces refreshed `proposals`, invalidated affected batches and `audit_log` events atomically.

- [ ] Write `test_official_exclusion_survives_missing_model_score`: fixture HBS is approved at
  40%, tier suggests 40%, absent from scores, official HNX addition announced `2026-12-11`;
  output `remove`, 0%, reason `regulatory` with fixture source URL and announce date. A notice
  dated `2026-12-14` has no effect on `2026-12-11` output. Policy v1 clamps HBS to 0%.
  `test_config_boundaries_and_missing_scores`: p=0.80 removes; p=0.60 caps at 20%; eligible name
  with current 0%, tier 40%, p=0.19 restores to 40%; p=0.20 does not restore. Missing p stays null,
  never becomes zero or authorizes restoration. Missing tier data for v1 yields 0% plus coverage reason.
  `test_carry_over_is_idempotent_and_keeps_history`: run on Dec 10 then Dec 11 leaves exactly one
  active proposal/ticker, preserved superseded row, original created date, updated evidence date;
  repeat the same run/hash creates no rows or audit events.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_proposals.py -q`: FAIL on missing builders.
- [ ] Implement the listed functions in `risk/desk/proposals.py` and refresh RPC. Pin YAML keys
  `remove_probability: 0.80`, `cut_probability: 0.60`, `cut_cap_ratio_pct: 20`,
  `restore_probability_below: 0.20`; allowed ratios/max derive from risk tier config (50/40/30/20/0).
  Rule precedence: regulatory removal, model removal, min(tier ratio, model cap), restoration,
  no change. A lower tier ratio can cut without a model score; positive-to-higher-positive ratio
  is `no_change` in this phase. A positive ratio becoming zero is `remove`.
  Missing evidence blocks risk-increasing decisions, not known regulatory removals.
  Keep factor contributions, disclosures, model semantics and list citations in reasons.
  Unchanged evidence carries the same decision; changed evidence creates a new proposed revision,
  invalidates any submitted batch containing it, and requires a fresh maker decision. Rejected batch
  members return through new linked proposed revisions. Preserve old decisions and batch items.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_proposals.py tests/test_lookahead.py tests/test_marginability_score.py -q`:
  PASS; appended future prices/disclosures/lists do not change prior-date proposals.
- [ ] Commit only Task 2 files: `feat(desk): build causal proposals and retain pending history`.

### Task 3: Account warnings under the approved policy

**Files:** Create `risk/desk/calls.py`, `tests/desk/test_calls.py`; modify
`risk/stress_test.py`, `risk/desk/contracts.py`, `config/desk_workflow.yml`.

**Interfaces:**
- Consume `generate_synthetic_loan_book(scorecard, risk_cfg=None, seed=None, num_accounts=None)
  -> dict` from `risk/loan_book.py`; use **all** `accounts`, not its 400-account sample.
  Current config: seed **42**, **5,000** accounts; positions are `market_value_mn_vnd`, debt
  `loan_mn_vnd`, exchange per position. Freeze the book's base date and recover quantities from
  base raw close (thousand VND); preserve quantities/debt across policy changes.
- Extract `stress_account_positions(account: dict, *, ticker_shocks_pct: dict[str, float],
  price_bands: dict[str, float], floor_lock_days: int, risk_cfg: dict) -> dict` from existing
  `run_custom_stress_test` mechanics; retain existing aggregate behavior and BOOK privacy contract.
- `build_call_list(as_of: date, accounts: list[dict], prices: pd.DataFrame,
  policy: PolicySnapshot, risk_cfg: dict, desk_cfg: dict) -> CallSnapshot`.
  Consumes `loan_books`, `policy_versions`, `policy_items`, `desk_runs`; produces `call_snapshots`
  in Task 6. Each row: account_id, loan_vnd, market_collateral_now_vnd,
  approved_collateral_now_vnd, approved_collateral_stress_vnd, ltv_now, ltv_stress,
  market_ltv_now, market_ltv_stress, status_now, status_stress, shortfall_vnd, newly_crossing,
  zero_capacity, data_quality, missing_tickers.
- Pinned desk convention: approved collateral = cash + sum(quantity * raw_price_vnd *
  approved_ratio_pct / 100). Desk LTV uses that denominator; market LTV remains separately labelled
  for comparison with existing BOOK/STRS gross LTV. This is a documented demo policy assumption,
  not a statutory maintenance formula. YAML `ltv_basis: approved_collateral` names the convention.
  Shortfall = max(0, debt - call_ltv * stressed approved collateral), a cash repayment amount,
  not the stress engine's liquidation-loss estimate.

- [ ] Write `test_calls_use_approved_policy_and_exchange_band`: HNX collateral VND 1,000,000,000,
  debt 340,000,000, approved v1 ratio 50%, pending ratio 20%: approved collateral now 500,000,000,
  stressed 450,000,000; desk LTV 0.68 then 0.75555556 (tolerance 1e-8), status OK -> MARGIN_CALL,
  shortfall 25,000,000. HOSE equivalent: stressed 465,000,000, LTV 0.73118280, shortfall 14,500,000.
  Changing the pending ratio leaves all results unchanged; rows sort HNX before HOSE.
  `test_call_boundaries_zero_capacity_and_units`: debt 350,000,000 / capacity 500,000,000 calls
  at exactly 0.70; 425,000,000 / 500,000,000 force-sells at exactly 0.85. At 0% with positive
  debt, LTV is null with `zero_capacity=true`, status FORCE_SELL; zero debt is OK, no Infinity/NaN.
  VND conversion is 1,000,000 per engine million and 1,000 per quoted close unit.
  `test_book_is_stable_and_unpriced_holdings_are_flagged`: seed42 produces 5,000 accounts;
  approvals do not regenerate loans; missing prices never appear as a safe zero-risk account.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_calls.py -q`: FAIL on missing call builder.
- [ ] Implement the signatures above. Read call **0.70**, force-sell **0.85**, HOSE **0.07**,
  HNX **0.10** from `risk_weights.yml`; pin `stress_sessions: 1` in desk YAML. Apply one exchange
  price-band drop exactly once, cash unshocked, ratio 0% remains zero. Keep unpriced accounts
  in a separate `DATA_MISSING` group with missing-ticker details; do not fabricate a price.
  Include already-breached and newly crossing accounts. Sort warnings by shortfall descending,
  then force-sell before call, then account_id ascending. Store complete results; display pages.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_calls.py tests/test_book_upload.py tests/test_api_dual_mode.py -q`:
  PASS, including unchanged legacy stress aggregates and in-memory upload behavior.
- [ ] Commit only Task 3 files: `feat(desk): compute approved-policy account warnings`.

### Task 4: Demo authentication, maker/checker state machine and API

**Files:** Create `api/desk_auth.py`, `api/desk_routes.py`, `risk/desk/workflow.py`,
`scripts/setup_desk_demo_auth.py`, `tests/desk/test_auth.py`, `tests/desk/test_workflow.py`,
`tests/desk/test_api.py`; modify `api/main.py`, `risk/desk/contracts.py`,
`supabase/migrations/20261213_desk_workflow.sql`, `supabase/schema.sql`, `render.yaml`.

**Interfaces:**
- `resolve_actor(authorization: str | None, workspace_id: UUID) -> DeskActor` in `desk_auth.py`:
  validate bearer through Supabase Auth `/auth/v1/user`; resolve role from `workspace_members`,
  never caller-supplied role or mutable user_metadata. No bearer means read-only visitor.
- `DeskWorkflow.transition(actor: DeskActor, command: TransitionCommand) -> TransitionResult`;
  SQL `desk_transition(p_workspace_id uuid, p_actor_id uuid, p_command jsonb,
  p_request_id uuid) RETURNS jsonb`. Command fields: kind, entity_id, expected_revision,
  idempotency_key, payload. SQL checks membership, active generation and role again.
- `setup_demo_accounts(*, maker_email: str, checker_email: str) -> dict` uses server-only Auth
  admin API, idempotently creates/confirms two dedicated demo identities and workspace memberships.
  Passwords come from deployment configuration; only these intentionally public demo credentials
  are displayed, never server/admin/maintenance credentials.
- Under `/api/desk/workspaces/{workspace_id}`:
  `GET /proposals?as_of=YYYY-MM-DD&cursor=&limit=100 -> Page[Proposal]`;
  `POST /proposals/{proposal_id}/decisions` body
  `{action: approve|override, ratio_pct?: number, reason?: string, expected_revision: int}`
  `-> Decision` (201; exact retry 200).
  `POST /batches` body `{decision_ids: UUID[], base_policy_id: UUID, run_id: UUID} -> Batch` (201);
  `POST /batches/{batch_id}/submit` body `{expected_revision: int} -> Batch` (200);
  `POST /batches/{batch_id}/review` body
  `{action: approve|reject, reason?: string, expected_revision: int} -> Batch` (200).
  `GET /batches?cursor=&limit=100 -> Page[Batch]`;
  `GET /calls?as_of=YYYY-MM-DD&cursor=&limit=100 -> CallPage`;
  `GET /policies?cursor=&limit=100 -> Page[PolicyVersion]`;
  `GET /policies/{policy_id} -> PolicySnapshot`;
  `GET /audit?cursor=&limit=100 -> Page[AuditEvent]`.
  Also `GET /api/desk/session -> {actor, role, workspace_id, generation, demo_login}`.
  Mutation headers: `Authorization: Bearer ...`, `Idempotency-Key: UUID`; no token in query strings.
- Tables consumed/produced: Task 1 workflow tables plus `audit_log`, `desk_jobs` and
  `call_snapshots`; no request-time writes to market scorecard tables.

- [ ] Write `test_roles_override_reason_and_regulatory_lock`: visitor write 403, expired token
  401, maker checker-action 403, checker maker-action 403, self-check 403; override reason `"  "`
  422; HBS regulatory override to 20% 422 through API and direct RPC. Valid maker override 40%
  to 30% with `liquidity cut` records actor/reason. Forged role claims do not change permissions.
  `test_refresh_and_concurrent_approval_are_atomic`: Dec 11 revision2 supersedes Dec 10 revision1;
  old maker/submit/check requests return 409. Race two checkers on revision2: one approved version2,
  one conflict, one approval event. Inject audit-write failure: zero state changes. Two batches
  based on v1 cannot both become a child of v1 without refresh/review.
  `test_reject_resubmit_and_idempotency`: rejection preserves v1 and original decisions; corrected
  work uses new proposals/batch. Same key/payload returns same result; same key/different payload409.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_auth.py tests/desk/test_workflow.py tests/desk/test_api.py -q`:
  FAIL for missing authentication, routes and transition RPC.
- [ ] Implement the interfaces in their listed files. Register router before SPA fallback in
  `api/main.py`. Lock workspace and affected rows, compare policy/run/revisions, enforce current
  regulatory membership at decision, submission and approval; atomic audit insertion is mandatory.
  Submission freezes decision IDs and the base policy; any later evidence change requires review
  again. Approval inserts a full new policy snapshot and switches current_policy_id in one transaction.
  Bootstrap v1 has `source_kind=bootstrap` with audited system actor; it is a calculation baseline,
  not evidence of human approval and cannot be exported as an approved batch.
  Approval enqueues call recomputation via `desk_jobs`; CALL returns 202 `recomputing` until a
  snapshot matches the latest approved policy, never silently serves the old version as current.
  Limit pages to 200 rows, default100. Use explicit 404/409/422/503 responses and `Cache-Control:
  no-store`; public demo readers cannot address the system workspace or arbitrary workspace IDs.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_auth.py tests/desk/test_workflow.py tests/desk/test_api.py tests/test_api_dual_mode.py -q`:
  PASS with mocked Auth and real transaction/race tests. No models imported by desk routes.
- [ ] Commit only Task 4 files: `feat(desk): enforce demo maker checker workflow`.

### Task 5: Approved-batch export and independent operational call export

**Files:** Create `risk/desk/export.py`, `tests/desk/test_export.py`; modify
`api/desk_routes.py`, `risk/desk/contracts.py`, `docs/data_contract.md`,
`supabase/migrations/20261213_desk_workflow.sql`, `supabase/schema.sql`.

**Interfaces:**
- `build_export(policy: PolicySnapshot | None, calls: CallSnapshot, *, batch_id: UUID | None,
  schema_version: str = "desk-export/1") -> ExportArtifact` in `risk/desk/export.py`.
  `ExportArtifact` contains exact `dict[str, bytes]` files and a manifest. Builder runs in Actions.
- SQL `desk_register_export(p_workspace_id uuid, p_actor_id uuid, p_batch_id uuid,
  p_call_snapshot_id uuid, p_idempotency_key uuid) RETURNS jsonb`: atomic validation and audit.
  Consumes `batches`, immutable `policy_versions`/`policy_items`, `call_snapshots`, `desk_runs`,
  `export_artifacts`;
  produces `exports`, `audit_log`, and batch `exported` marker while retaining approval metadata.
- `POST /api/desk/workspaces/{workspace_id}/batches/{batch_id}/exports`
  body `{call_snapshot_id: UUID} -> ExportReceipt` (201; retry200), authenticated maker/checker.
  `POST /api/desk/workspaces/{workspace_id}/calls/{snapshot_id}/exports` body `{}`
  `-> ExportReceipt` (201), also available to visitor without batch approval, server assigns visitor
  audit actor and requires Idempotency-Key. `GET /api/desk/workspaces/{workspace_id}/exports/
  {export_id}/files/{filename} -> bytes` returns one of the manifest's allowlisted filenames.
- Approved batch package: `policy.csv`, `policy.json`, `calls.csv`, `calls.json`, `manifest.json`.
  Call-only package omits policy files. `policy.csv` columns: schema_version, workspace_id,
  batch_id, policy_id, policy_version, as_of, exchange, ticker, ratio_pct.
  `calls.csv`: schema_version, workspace_id, snapshot_id, policy_id, as_of, account_id,
  loan_vnd, approved_collateral_now_vnd, approved_collateral_stress_vnd, ltv_now, ltv_stress,
  status_now, status_stress, shortfall_vnd, zero_capacity, data_quality.
  JSON envelopes carry the same records plus book_id, run_id, data_mode, synthetic flag,
  ltv_basis, config_hash, model_version and fixed snapshot timestamp. Manifest records schema_version,
  workspace/batch/policy/snapshot IDs and each payload's filename, byte_count and SHA-256 hex.

- [ ] Write `test_export_gate_snapshot_and_manifest`: proposed, submitted, rejected and bootstrap
  policy exports return409; approved v2 with call snapshot for v1 returns409; v2/v2 yields the five
  filenames above. A call-only export from v1 succeeds with an unrelated batch still submitted.
  For each payload, recomputed `sha256(bytes).hexdigest()` equals its 64-character manifest digest;
  same export retry is byte-identical and creates one event. Tampering one byte fails verification.
  `test_export_rechecks_regulatory_evidence`: an approved positive HBS ratio followed by an official
  exclusion blocks new policy export409; retained historical artifact bytes are never rewritten.
  `test_export_units_nulls_and_csv_safety`: ratio50 stays50, VND25000000 stays25000000;
  null LTV is empty CSV/null JSON; no NaN/Infinity. Strings `=1+1` and ` @SUM(A1)` are rejected.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_export.py -q`: FAIL on absent export builder/routes.
- [ ] Implement the signatures and contract. UTF-8 without BOM, LF, standard CSV quoting,
  stable exchange/ticker and account ordering; JSON sorted keys with finite numbers only.
  Hash final bytes, exclude the manifest itself from its hash list. Reuse
  `risk.book_analyzer.validate_no_formula_injection` for every string cell. Batch export binds
  its policy and call snapshot with the same policy_id/as_of; if the newest approved version changed,
  offer historical package only when clearly labelled and regulatory validation still passes.
  Call-only export accepts the current operational snapshot under the latest approved policy;
  read-only visitor downloads are permitted but cannot create policy changes. Prebuild payloads
  in Task 6, then register/download on Render without recomputation. Record schema and the lack
  of vendor compatibility claims in `docs/data_contract.md`.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_export.py tests/test_book_upload.py -q`: PASS.
- [ ] Commit only Task 5 files: `feat(desk): export immutable policy and call snapshots`.

### Task 6: Unattended publishing, queued refresh and nightly sandbox lifecycle

**Files:** Create `scripts/build_desk_state.py`, `scripts/reset_desk_sandbox.py`,
`.github/workflows/desk_refresh.yml`, `.github/workflows/desk_sandbox_reset.yml`,
`tests/desk/test_pipeline.py`, `tests/desk/test_sandbox.py`; modify
`.github/workflows/daily_phase1_heavy.yml`, `.github/workflows/ci.yml`, `api/desk_routes.py`,
`risk/desk/repository.py`, `config/desk_workflow.yml`, `render.yaml`, `docs/data_contract.md`,
`supabase/migrations/20261213_desk_workflow.sql`, `supabase/schema.sql`.

**Interfaces:**
- `build_desk_state(as_of: date, *, workspace_id: UUID, job_id: UUID | None = None) -> dict`;
  CLI `.\.venv\Scripts\python.exe scripts/build_desk_state.py --as-of 2026-12-11 --dry-run`.
  Consumes full-market parquet, lists, disclosures, model artifact, risk config, current policy
  and synthetic book; writes `desk_runs`, `proposals`, `loan_books`, `call_snapshots`, prebuilt
  export payloads in `export_artifacts`, and `desk_jobs`. Artifacts are not downloadable until
  registered in `exports`; bytes are never copied or regenerated during registration.
- `dispatch_desk_refresh(job_id: UUID) -> bool` sends only the committed job ID to the fixed
  `desk_refresh.yml` workflow; API uses a server-only token restricted to workflow dispatch.
  Worker claims queued jobs atomically, reads workspace/policy itself, then invokes the builder.
  Approval transaction persists the job before dispatch, so dispatch failure cannot lose it.
- SQL `desk_publish_run(p_workspace_id uuid, p_payload jsonb, p_expected_policy_id uuid)
  RETURNS jsonb`; `desk_claim_job(p_job_id uuid) RETURNS jsonb`. Publish is compare-and-swap;
  races with approval/reset cannot replace snapshots for a newer policy or workspace generation.
- `rotate_demo_workspace(now: datetime) -> dict` in `reset_desk_sandbox.py`;
  SQL `desk_rotate_demo(p_now timestamptz) RETURNS uuid`,
  `desk_purge_retired_demo(p_now timestamptz) RETURNS integer`. Maintenance functions execute only
  through a dedicated maintenance DB login in GitHub secrets, never the Render server key.
  Tables consumed/produced: all Task 1 tables; system records are copied with new IDs and explicit
  source provenance, including fresh audit genesis and demo memberships, not falsified demo decisions.

- [ ] Write `test_daily_publish_retries_and_approval_refresh`: same as_of/input_hash twice yields
  one published run and no duplicated proposals; failure before commit preserves prior state.
  v2 approval queues one job even if dispatch fails; retry creates a v2 call snapshot, and v1
  snapshot cannot be returned as current. Stale full-market session is reported, not stamped today.
  `test_rotation_retains_seven_days_and_never_purges_system`: at `2026-12-13T17:17:00Z`
  (Dec14 00:17 ICT), one new active demo generation; Dec6 17:16 retired workspace is purged,
  Dec6 17:17 is retained until strictly older than7 days, Dec7 retained. System row counts/hashes
  unchanged. Retry creates no second generation; partial clone failure leaves old demo active.
  Service role cannot call purge, delete/truncate audit or write a retired workspace; retired
  workspace write returns409 and the new workspace ID. New audit cannot impersonate a checker.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_pipeline.py tests/desk/test_sandbox.py -q`:
  FAIL on missing publishers, dispatch hooks and maintenance functions.
- [ ] Implement the listed interfaces. Publish after the actual full-market refresh in
  `daily_phase1_heavy.yml`, not the earlier dashboard build in `daily_ingest.yml`; run only from
  trusted main-branch jobs after input freshness checks. Complete system run first, then refresh
  current demo proposals against its own approved policy. Neither sync overwrites demo approvals.
  v1 bootstrap and demo clone record system provenance. Never commit account/workflow state to Git.
  `desk_refresh.yml` supports workflow_dispatch and recovery cron `23 * * * *`; cheaply check for
  pending jobs before installing heavy dependencies. Deduplicate/coalesce per workspace and policy;
  cap attempts at3, expose failure, retry manually or next EOD. Pin YAML
  `mutation_per_user_per_minute: 30`, `dispatch_min_interval_seconds: 600`,
  `max_dispatches_per_workspace_per_day: 12`; enforce counters in Postgres across API restarts.
  Excess dispatches remain queued for the recovery worker; show queue status. No model training
  in refresh jobs. Check remaining free Actions/storage allowances before release; cap retained
  intermediate artifacts rather than enabling paid overages, and expose paused-job status.
  Reset cron `17 17 * * *` is nightly00:17 ICT; run after completed snapshot clone, atomically swap
  active workspace, mark prior retired, then purge retired generations older than7 days.
  Audit partitions have no public grants. Maintenance drops only an entire expired demo partition
  before deleting its workspace data; it cannot UPDATE/DELETE audit rows, disable triggers, or
  target system/active/unexpired partitions. Keep this narrow retention procedure owner-only.
- [ ] Run `.\.venv\Scripts\pytest.exe tests/desk/test_pipeline.py tests/desk/test_sandbox.py -q`:
  PASS on disposable Postgres; dry-run CLI above prints counts/hashes without mutations. CI tests
  workflow ordering, independent Databricks fallback, dispatch retry and UTC/ICT schedule mapping.
  On the existing free services, verify one EOD publish, authenticated approval refresh and reset;
  measure Render RSS under paginated reads/downloads below512 MB, and record measured results only.
- [ ] Commit only Task 6 files: `feat(desk): publish daily state and rotate demo sandbox`.

### Task 7: DESK, CALL and AUDIT in the Koyfin workspace

**Files:** Create `web/src/types/desk.ts`, `web/src/utils/deskApi.ts`,
`web/src/components/DeskLogin.tsx`, `web/src/views/DeskWorkspaceView.tsx`,
`web/src/components/desk/ProposalsPanel.tsx`, `web/src/components/desk/CallListPanel.tsx`,
`web/src/components/desk/AuditPanel.tsx`, `web/playwright.config.ts`,
`web/tests/desk-workflow.spec.ts`; modify `web/src/App.tsx`, `web/src/types/market.ts`,
`web/src/components/CommandPalette.tsx`, `web/src/components/Sidebar.tsx`,
`web/src/components/TopBar.tsx`, `web/src/styles/koyfin.css`, `web/package.json`,
`web/package-lock.json`, `.github/workflows/ci.yml`.

**Interfaces:**
- `DeskLogin(props: {onSession: (session: DeskSession | null) => void}): JSX.Element`;
  Supabase Auth password login/refresh/logout through `@supabase/supabase-js` with public key only.
  No `.from(...)` table access; authenticated desk calls use the validated bearer token.
- `deskRequest<T>(path: string, init?: RequestInit): Promise<T>` uses existing `API_BASE_URL`
  from `apiEngine.ts`, JSON validation and bounded timeout, retaining Idempotency-Key on retries.
  Consume Task 4/5 endpoints only, no tables. API outages do not become simulated write successes.
- `DeskWorkspaceView(props: {activePanel: 'DESK' | 'CALL' | 'AUDIT'; gridLocked: boolean;
  resetSignal: number; onSelectTicker: (ticker: string) => void}): JSX.Element` renders all three
  panels via Responsive react-grid-layout and existing `GridPanel`; code navigation focuses the
  selected panel. Each panel accepts `{workspaceId: string, session: DeskSession | null}`.
  Use `vn_desk_layout_v1` independently of `vn_risk_layout_v4` and respect grid lock/reset.
- Extend FunctionCode, cmdk FUNCTIONS, Sidebar NAV_ITEMS, TopBar FN_TITLES and App routing with
  `DESK`, `CALL`, `AUDIT`. No MEMO/MLST placeholder masquerading as a completed panel.

- [ ] Write Playwright `desk_roles_versions_and_exports`: anonymous visitor sees all panels but
  cannot decide; maker sees HBS40% ->0% regulatory reason/link, cannot submit empty override reason;
  checker can approve another maker's submitted batch, maker cannot. Show current/proposed ratio,
  p_ineligible (null as unavailable), evidence date, decision reason, batch state and policy version.
  CALL shows synthetic book, approved v1, 0.68 ->0.75555556 and VND25,000,000 fixture shortfall;
  pending v2 does not relabel it. After approval, show recomputing until matching snapshot arrives.
  Call export works while batch pending; policy export activates only after checker approval.
  `desk_refresh_and_layout`: 409 keeps user-entered reason and requests review of new evidence;
  nightly generation switch clears old selections. `/` + DESK/CALL/AUDIT works; drag persists
  after reload, maximize/Escape restores, dark/classic themes retain readable tabular numbers.
- [ ] Add Playwright test runner/config, then run `Set-Location web; npm run test:desk; Set-Location ..`:
  FAIL because DESK/CALL/AUDIT controls are absent. Mock Auth/desk HTTP for deterministic UI tests.
- [ ] Implement the listed components/contracts. DESK has action buttons and batch submit/review;
  CALL has shortfall sorting, missing-price group, last-approved-policy and as-of labels;
  AUDIT has paginated transitions, reasons, policy history/diffs and export links/manifest hashes.
  Display demo credentials from session metadata, visitor option and reset/retention notice.
  Disable controls while requests are pending; handle401/403/409/422/503 visibly; retain the
  last known read snapshot with an explicit stale label when offline, never allow offline writes.
  Avoid mounting a second panel copy on maximize. Test real Auth/API once in the demo sandbox.
- [ ] Run `Set-Location web; npm run test:desk; npm run build; Set-Location ..`: PASS.
  Run `.\.venv\Scripts\pytest.exe -q`: PASS, including actual DB security/concurrency tests.
  Run `.\.venv\Scripts\python.exe scripts/secret_scan.py`: zero findings. CI runs web tests/build
  and PostgreSQL-backed desk tests. Final live check uses the existing Render/Supabase endpoints;
  show measured memory and completed smoke checks without inventing operational results.
- [ ] Commit only Task 7 files: `feat(web): add desk call and audit workspace panels`.

## Spec requirements not placed in a Phase 3 task

- Saved uploaded loan books and selecting them as the active book (6.3/6.4) are deferred: the
  requested phase scope is synthetic-book warnings, and existing BOOK explicitly promises no
  persistence. Do not silently change that promise; a later task needs explicit demo-only storage UX.
- `memos`, AI drafting/edit/approval, citations and MEMO (6.4/6.6) belong to Phase4.
- MLST (6.6) is not included in the requested DESK/CALL/AUDIT scope. The Phase2 plan assigns its UI
  to Phase3, so this remains an explicit follow-up; existing model outputs are consumed here.
- Section 7's review/push/live-check process is not executed by writing this plan. Implementation
  validation and commit checkpoints are assigned above; this planning change is not committed.
- All other requirements in the requested Phase3 scope are assigned to Tasks1-7.
