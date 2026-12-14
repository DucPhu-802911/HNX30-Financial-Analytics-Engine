-- =============================================================================
-- vn-market-risk-platform — Supabase serving layer for the Power BI kit
-- Run ONCE in Supabase Dashboard -> SQL Editor -> New query -> paste -> Run.
-- Idempotent: safe to re-run (adds missing columns, never drops data).
--
-- Written daily by databricks/sync_to_supabase.py (task `sync_to_supabase` of the Databricks job)
-- with the project's SECRET key, which bypasses Row Level Security. RLS is enabled with NO policies
-- for anon/authenticated, so the publishable (public) key can neither read nor write these tables.
-- Power BI reads through the optional `powerbi_reader` role at the bottom.
-- =============================================================================

create table if not exists public.margin_risk_scorecard (
  as_of_date             date        not null,
  ticker                 text        not null,
  company_name           text,
  exchange               text,
  index_group            text,
  sector                 text,
  close                  numeric,
  change_1d_pct          numeric,
  change_5d_pct          numeric,
  change_1m_pct          numeric,
  vol_20d                numeric,
  vol_60d                numeric,
  beta_120d              numeric,
  adtv_20d_bn_vnd        numeric,
  amihud_20d             numeric,
  days_to_liquidate      numeric,
  max_drawdown_250d      numeric,
  floor_streak           integer,
  floor_days_60d         integer,
  is_floor_close         boolean,
  is_ceiling_close       boolean,
  vol_ratio_20d          numeric,
  high_52w_pct           numeric,
  is_52w_high            boolean,
  is_52w_low             boolean,
  risk_score             numeric,
  prev_risk_score_5d     numeric,
  score_change_5d        numeric,
  risk_tier              text,
  prev_tier_5d           text,
  suggested_margin_ratio numeric,
  synced_at              timestamptz not null default now(),
  primary key (as_of_date, ticker)
);

-- Upgrades for tables created from the older powerbi/README.md DDL.
alter table public.margin_risk_scorecard add column if not exists index_group   text;
alter table public.margin_risk_scorecard add column if not exists vol_ratio_20d numeric;
alter table public.margin_risk_scorecard add column if not exists high_52w_pct  numeric;
alter table public.margin_risk_scorecard add column if not exists is_52w_high   boolean;
alter table public.margin_risk_scorecard add column if not exists is_52w_low    boolean;
alter table public.margin_risk_scorecard add column if not exists synced_at     timestamptz not null default now();

create table if not exists public.margin_risk_alerts (
  id           text primary key,
  date         date not null,
  ticker       text not null,
  sector       text,
  alert_type   text not null,   -- TIER_DOWNGRADE | HIGH_RISK_ENTRY | SCORE_SPIKE_5D | VOLUME_SPIKE | FLOOR_STREAK
  severity     text not null,   -- CRITICAL | HIGH | MEDIUM | LOW
  title        text,
  value        numeric,
  threshold    numeric,
  metric_label text,
  synced_at    timestamptz not null default now()
);
alter table public.margin_risk_alerts add column if not exists synced_at timestamptz not null default now();

create index if not exists ix_scorecard_ticker on public.margin_risk_scorecard (ticker, as_of_date);
create index if not exists ix_alerts_date      on public.margin_risk_alerts (date, alert_type);

-- Security: lock both tables away from the public Data API keys.
alter table public.margin_risk_scorecard enable row level security;
alter table public.margin_risk_alerts    enable row level security;
revoke all on public.margin_risk_scorecard from anon, authenticated;
revoke all on public.margin_risk_alerts    from anon, authenticated;
-- Newer Supabase projects no longer auto-grant table privileges to the Data API roles, so the secret key
-- (role service_role) needs explicit rights for the daily upsert. No DELETE: the sync never removes rows.
grant usage on schema public to service_role;
grant select, insert, update on public.margin_risk_scorecard to service_role;
grant select, insert, update on public.margin_risk_alerts    to service_role;

-- -----------------------------------------------------------------------------
-- OPTIONAL (only when you connect Power BI): read-only login for the report.
-- Replace the password, run these lines separately, and never reuse the postgres password.
-- -----------------------------------------------------------------------------
-- create role powerbi_reader with login password '<generate-a-strong-password>';
-- grant usage on schema public to powerbi_reader;
-- grant select on public.margin_risk_scorecard, public.margin_risk_alerts to powerbi_reader;
-- create policy powerbi_read on public.margin_risk_scorecard for select to powerbi_reader using (true);
-- create policy powerbi_read on public.margin_risk_alerts    for select to powerbi_reader using (true);

-- =============================================================================
-- vn-market-risk-platform — Phase 3 Risk Desk Workflow Schema & Immutable Audit
-- Migration: 20261213_desk_workflow.sql
--
-- Idempotent DDL: safe to run on a fresh database or re-run against an existing
-- database. Shipped as a migration file only; never connect to live Supabase
-- from unit tests.
--
-- Security model:
--   - RLS enabled on every desk table and every workspace audit_log partition.
--   - PUBLIC, anon, and authenticated have zero table/partition/RPC privileges.
--   - service_role gets bounded SELECT on desk tables (never direct audit
--     partitions) and will receive EXECUTE only on allowlisted workflow RPCs;
--     no direct workflow DML is granted to service_role.
--   - All SECURITY DEFINER helpers are owned by non-login role `desk_owner`
--     with `search_path = pg_catalog, public`.
--   - `audit_log` is partitioned by LIST (workspace_id) with NO default
--     partition. Triggers unconditionally reject UPDATE, DELETE, and TRUNCATE
--     with SQLSTATE 55000 (no bypass flag).
-- =============================================================================

do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'anon') then
    create role anon nologin;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'authenticated') then
    create role authenticated nologin;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    create role service_role nologin;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'desk_owner') then
    create role desk_owner nologin;
  end if;
  if current_user <> 'desk_owner' then
    execute format('grant desk_owner to %I', current_user);
  end if;
end
$$;

grant usage, create on schema public to desk_owner;
grant usage on schema public to service_role;

-- -----------------------------------------------------------------------------
-- 1. Immutability trigger function (no bypass flag; raises SQLSTATE 55000)
-- -----------------------------------------------------------------------------
create or replace function public.desk_reject_mutation()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  raise exception 'Immutable desk record: % on %.% is prohibited',
    tg_op, tg_table_schema, tg_table_name
    using errcode = '55000';
end;
$$;

-- -----------------------------------------------------------------------------
-- 2. Workspace & workflow tables (every child PK/FK carries workspace_id)
-- -----------------------------------------------------------------------------
create table if not exists public.workspaces (
  id                uuid        primary key default pg_catalog.gen_random_uuid(),
  kind              text        not null check (kind in ('system', 'demo')),
  created_at        timestamptz not null default now(),
  retired_at        timestamptz,
  generation        integer     not null check (generation >= 1),
  current_policy_id uuid,
  source_run_id     uuid,
  constraint chk_workspaces_system_never_retired check (kind <> 'system' or retired_at is null)
);

create unique index if not exists uq_workspaces_single_system
  on public.workspaces (kind)
  where kind = 'system';

create unique index if not exists uq_workspaces_active_demo
  on public.workspaces (kind)
  where kind = 'demo' and retired_at is null;

create unique index if not exists uq_workspaces_kind_generation
  on public.workspaces (kind, generation);

create table if not exists public.workspace_members (
  workspace_id uuid        not null references public.workspaces (id),
  user_id      uuid        not null,
  role         text        not null check (role in ('maker', 'checker')),
  created_at   timestamptz not null default now(),
  primary key (workspace_id, user_id)
);

create table if not exists public.desk_runs (
  workspace_id  uuid        not null references public.workspaces (id),
  id            uuid        not null default pg_catalog.gen_random_uuid(),
  as_of         date        not null,
  input_hash    text        not null check (length(btrim(input_hash)) > 0),
  evidence      jsonb       not null default '{}'::jsonb,
  data_mode     text        not null check (length(btrim(data_mode)) > 0),
  model_version text        not null,
  config_hash   text        not null check (length(btrim(config_hash)) > 0),
  created_at    timestamptz not null default now(),
  primary key (workspace_id, id),
  unique (workspace_id, as_of, input_hash)
);

create table if not exists public.policy_versions (
  workspace_id uuid        not null references public.workspaces (id),
  id           uuid        not null default pg_catalog.gen_random_uuid(),
  version      integer     not null check (version >= 1),
  parent_id    uuid,
  batch_id     uuid,
  as_of        date        not null,
  approved_by  uuid,
  approved_at  timestamptz not null default now(),
  source_kind  text        not null check (source_kind in ('bootstrap', 'approved_batch', 'cloned_system')),
  primary key (workspace_id, id),
  unique (workspace_id, version),
  unique (workspace_id, batch_id),
  foreign key (workspace_id, parent_id) references public.policy_versions (workspace_id, id),
  constraint chk_policy_versions_approved_batch_lineage
    check (source_kind <> 'approved_batch' or (batch_id is not null and approved_by is not null))
);

create table if not exists public.policy_items (
  workspace_id uuid          not null,
  policy_id    uuid          not null,
  exchange     text          not null check (exchange in ('HOSE', 'HNX', 'UPCoM')),
  ticker       text          not null check (ticker = upper(btrim(ticker)) and length(ticker) > 0),
  ratio_pct    numeric(5, 2) not null check (ratio_pct >= 0 and ratio_pct <= 50),
  primary key (workspace_id, policy_id, ticker),
  foreign key (workspace_id, policy_id) references public.policy_versions (workspace_id, id)
);

create table if not exists public.proposals (
  workspace_id       uuid           not null references public.workspaces (id),
  id                 uuid           not null default pg_catalog.gen_random_uuid(),
  ticker             text           not null check (ticker = upper(btrim(ticker)) and length(ticker) > 0),
  exchange           text           not null check (exchange in ('HOSE', 'HNX', 'UPCoM')),
  as_of              date           not null,
  revision           integer        not null default 1 check (revision >= 1),
  supersedes_id      uuid,
  base_policy_id     uuid           not null,
  run_id             uuid           not null,
  action             text           not null check (action in ('cut_ratio', 'remove', 'restore', 'no_change')),
  current_ratio_pct  numeric(5, 2)  not null check (current_ratio_pct >= 0 and current_ratio_pct <= 50),
  proposed_ratio_pct numeric(5, 2)  not null check (proposed_ratio_pct >= 0 and proposed_ratio_pct <= 50),
  p_ineligible_next  numeric(10, 8) check (p_ineligible_next is null or (p_ineligible_next >= 0 and p_ineligible_next <= 1)),
  reasons            jsonb          not null default '[]'::jsonb,
  status             text           not null check (status in ('proposed', 'decided', 'submitted', 'approved', 'rejected', 'exported', 'superseded')),
  created_at         timestamptz    not null default now(),
  updated_at         timestamptz    not null default now(),
  superseded_at      timestamptz,
  primary key (workspace_id, id),
  foreign key (workspace_id, supersedes_id) references public.proposals (workspace_id, id),
  foreign key (workspace_id, base_policy_id) references public.policy_versions (workspace_id, id),
  foreign key (workspace_id, run_id) references public.desk_runs (workspace_id, id)
);

create unique index if not exists uq_proposals_active_workspace_ticker
  on public.proposals (workspace_id, ticker)
  where status in ('proposed', 'decided', 'submitted');

create index if not exists ix_proposals_workspace_as_of_id
  on public.proposals (workspace_id, as_of desc, id asc);

create table if not exists public.decisions (
  workspace_id      uuid          not null references public.workspaces (id),
  id                uuid          not null default pg_catalog.gen_random_uuid(),
  proposal_id       uuid          not null,
  proposal_revision integer       not null check (proposal_revision >= 1),
  maker_id          uuid          not null,
  action            text          not null check (action in ('approve', 'override')),
  ratio_pct         numeric(5, 2) not null check (ratio_pct >= 0 and ratio_pct <= 50),
  reason            text,
  created_at        timestamptz   not null default now(),
  primary key (workspace_id, id),
  foreign key (workspace_id, proposal_id) references public.proposals (workspace_id, id),
  constraint chk_decisions_override_requires_reason
    check (action <> 'override' or (reason is not null and length(btrim(reason)) > 0))
);

create index if not exists ix_decisions_workspace_proposal
  on public.decisions (workspace_id, proposal_id, created_at desc);

create table if not exists public.batches (
  workspace_id   uuid        not null references public.workspaces (id),
  id             uuid        not null default pg_catalog.gen_random_uuid(),
  maker_id       uuid        not null,
  base_policy_id uuid        not null,
  run_id         uuid        not null,
  revision       integer     not null default 1 check (revision >= 1),
  status         text        not null check (status in ('draft', 'submitted', 'approved', 'rejected', 'invalidated', 'exported')),
  checker_id     uuid,
  checker_reason text,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now(),
  submitted_at   timestamptz,
  reviewed_at    timestamptz,
  exported_at    timestamptz,
  primary key (workspace_id, id),
  foreign key (workspace_id, base_policy_id) references public.policy_versions (workspace_id, id),
  foreign key (workspace_id, run_id) references public.desk_runs (workspace_id, id),
  constraint chk_batches_no_self_check check (checker_id is null or checker_id <> maker_id)
);

create index if not exists ix_batches_workspace_created
  on public.batches (workspace_id, created_at desc, id asc);

create table if not exists public.batch_items (
  workspace_id uuid not null,
  batch_id     uuid not null,
  proposal_id  uuid not null,
  decision_id  uuid not null,
  primary key (workspace_id, batch_id, proposal_id),
  unique (workspace_id, batch_id, decision_id),
  foreign key (workspace_id, batch_id) references public.batches (workspace_id, id),
  foreign key (workspace_id, proposal_id) references public.proposals (workspace_id, id),
  foreign key (workspace_id, decision_id) references public.decisions (workspace_id, id)
);

create table if not exists public.loan_books (
  workspace_id uuid        not null references public.workspaces (id),
  id           uuid        not null default pg_catalog.gen_random_uuid(),
  as_of        date        not null,
  source_kind  text        not null check (source_kind = 'synthetic'),
  seed         integer     not null,
  accounts     jsonb       not null,
  content_hash text        not null check (length(btrim(content_hash)) > 0),
  created_at   timestamptz not null default now(),
  primary key (workspace_id, id),
  unique (workspace_id, as_of, source_kind, content_hash)
);

create table if not exists public.call_snapshots (
  workspace_id uuid        not null references public.workspaces (id),
  id           uuid        not null default pg_catalog.gen_random_uuid(),
  as_of        date        not null,
  policy_id    uuid        not null,
  book_id      uuid        not null,
  run_id       uuid        not null,
  data_mode    text        not null check (length(btrim(data_mode)) > 0),
  rows         jsonb       not null,
  content_hash text        not null check (length(btrim(content_hash)) > 0),
  created_at   timestamptz not null default now(),
  primary key (workspace_id, id),
  unique (workspace_id, as_of, policy_id, book_id, run_id),
  foreign key (workspace_id, policy_id) references public.policy_versions (workspace_id, id),
  foreign key (workspace_id, book_id) references public.loan_books (workspace_id, id),
  foreign key (workspace_id, run_id) references public.desk_runs (workspace_id, id)
);

create table if not exists public.export_artifacts (
  workspace_id     uuid        not null references public.workspaces (id),
  id               uuid        not null default pg_catalog.gen_random_uuid(),
  package_kind     text        not null check (package_kind in ('approved_batch', 'call_only')),
  batch_id         uuid,
  policy_id        uuid        not null,
  call_snapshot_id uuid        not null,
  schema_version   text        not null check (length(btrim(schema_version)) > 0),
  files            jsonb       not null,
  manifest         jsonb       not null,
  created_at       timestamptz not null default now(),
  primary key (workspace_id, id),
  foreign key (workspace_id, batch_id) references public.batches (workspace_id, id),
  foreign key (workspace_id, policy_id) references public.policy_versions (workspace_id, id),
  foreign key (workspace_id, call_snapshot_id) references public.call_snapshots (workspace_id, id),
  constraint chk_export_artifacts_package_batch
    check (
      (package_kind = 'approved_batch' and batch_id is not null)
      or (package_kind = 'call_only' and batch_id is null)
    )
);

create unique index if not exists uq_export_artifacts_key
  on public.export_artifacts (
    workspace_id,
    package_kind,
    coalesce(batch_id, '00000000-0000-0000-0000-000000000000'::uuid),
    policy_id,
    call_snapshot_id,
    schema_version
  );

create table if not exists public.exports (
  workspace_id    uuid        not null references public.workspaces (id),
  id              uuid        not null default pg_catalog.gen_random_uuid(),
  artifact_id     uuid        not null,
  actor_id        uuid        not null,
  idempotency_key uuid        not null,
  created_at      timestamptz not null default now(),
  primary key (workspace_id, id),
  unique (workspace_id, idempotency_key),
  foreign key (workspace_id, artifact_id) references public.export_artifacts (workspace_id, id)
);

create table if not exists public.desk_jobs (
  workspace_id uuid        not null references public.workspaces (id),
  id           uuid        not null default pg_catalog.gen_random_uuid(),
  kind         text        not null check (length(btrim(kind)) > 0),
  input_hash   text        not null check (length(btrim(input_hash)) > 0),
  status       text        not null default 'queued' check (status in ('queued', 'running', 'succeeded', 'failed', 'paused')),
  attempts     integer     not null default 0 check (attempts >= 0),
  payload      jsonb       not null default '{}'::jsonb,
  last_error   text,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now(),
  primary key (workspace_id, id)
);

create index if not exists ix_desk_jobs_workspace_status_created
  on public.desk_jobs (workspace_id, status, created_at desc);

create table if not exists public.audit_log (
  workspace_id uuid        not null references public.workspaces (id),
  event_id     uuid        not null default pg_catalog.gen_random_uuid(),
  entity_type  text        not null check (length(btrim(entity_type)) > 0),
  entity_id    uuid        not null,
  action       text        not null check (length(btrim(action)) > 0),
  actor_id     uuid        not null,
  actor_role   text        not null check (actor_role in ('maker', 'checker', 'visitor', 'system', 'maintenance')),
  before_state jsonb,
  after_state  jsonb,
  reason       text,
  request_id   uuid        not null,
  created_at   timestamptz not null default now(),
  primary key (workspace_id, event_id)
) partition by list (workspace_id);

create index if not exists ix_audit_log_workspace_created
  on public.audit_log (workspace_id, created_at desc, event_id desc);

-- Deferred circular composite FKs (idempotent)
do $$
begin
  if not exists (
    select 1
    from pg_catalog.pg_constraint
    where conname = 'fk_workspaces_current_policy'
      and conrelid = 'public.workspaces'::regclass
  ) then
    alter table public.workspaces
      add constraint fk_workspaces_current_policy
      foreign key (id, current_policy_id)
      references public.policy_versions (workspace_id, id)
      deferrable initially deferred;
  end if;

  if not exists (
    select 1
    from pg_catalog.pg_constraint
    where conname = 'fk_policy_versions_batch'
      and conrelid = 'public.policy_versions'::regclass
  ) then
    alter table public.policy_versions
      add constraint fk_policy_versions_batch
      foreign key (workspace_id, batch_id)
      references public.batches (workspace_id, id)
      deferrable initially deferred;
  end if;
end
$$;

-- -----------------------------------------------------------------------------
-- 3. Audit partition lifecycle & append-only audit helper
-- -----------------------------------------------------------------------------
create or replace function public.desk_ensure_audit_partition(p_workspace_id uuid)
returns text
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_part_name text;
  v_part_oid  regclass;
begin
  if p_workspace_id is null then
    raise exception 'workspace_id must not be null' using errcode = '22004';
  end if;

  v_part_name := 'audit_log_ws_' || replace(p_workspace_id::text, '-', '');

  if to_regclass(format('public.%I', v_part_name)) is null then
    execute format(
      'create table public.%I partition of public.audit_log for values in (%L)',
      v_part_name,
      p_workspace_id::text
    );
  end if;

  v_part_oid := to_regclass(format('public.%I', v_part_name));
  execute format('alter table public.%I enable row level security', v_part_name);
  execute format(
    'revoke all on table public.%I from public, anon, authenticated, service_role',
    v_part_name
  );

  if not exists (
    select 1
    from pg_catalog.pg_trigger
    where tgrelid = v_part_oid
      and tgname = 'trg_audit_no_truncate'
      and not tgisinternal
  ) then
    execute format(
      'create trigger trg_audit_no_truncate before truncate on public.%I for each statement execute function public.desk_reject_mutation()',
      v_part_name
    );
  end if;

  return v_part_name;
end;
$$;

create or replace function public.desk_create_workspace_audit_partition()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  perform public.desk_ensure_audit_partition(new.id);
  return new;
end;
$$;

create or replace function public.desk_append_audit(
  p_workspace_id uuid,
  p_event jsonb
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_event_id    uuid;
  v_entity_type text;
  v_entity_id   uuid;
  v_action      text;
  v_actor_id    uuid;
  v_actor_role  text;
  v_before      jsonb;
  v_after       jsonb;
  v_reason      text;
  v_request_id  uuid;
  v_created_at  timestamptz;
begin
  if p_workspace_id is null or p_event is null or jsonb_typeof(p_event) <> 'object' then
    raise exception 'desk_append_audit requires workspace_id and a JSON object payload'
      using errcode = '22023';
  end if;

  if octet_length(p_event::text) > 65536 then
    raise exception 'Audit event payload exceeds 64KB limit; reference immutable IDs instead of full books'
      using errcode = '22023';
  end if;

  if not exists (select 1 from public.workspaces where id = p_workspace_id) then
    raise exception 'Unknown workspace_id: %', p_workspace_id
      using errcode = '23503';
  end if;

  v_event_id    := coalesce((p_event->>'event_id')::uuid, pg_catalog.gen_random_uuid());
  v_entity_type := nullif(btrim(coalesce(p_event->>'entity_type', '')), '');
  v_entity_id   := (p_event->>'entity_id')::uuid;
  v_action      := nullif(btrim(coalesce(p_event->>'action', '')), '');
  v_actor_id    := (p_event->>'actor_id')::uuid;
  v_actor_role  := nullif(btrim(coalesce(p_event->>'actor_role', '')), '');
  v_before      := case when p_event ? 'before_state' and p_event->'before_state' <> 'null'::jsonb
                        then p_event->'before_state' else null end;
  v_after       := case when p_event ? 'after_state' and p_event->'after_state' <> 'null'::jsonb
                        then p_event->'after_state' else null end;
  v_reason      := p_event->>'reason';
  v_request_id  := coalesce((p_event->>'request_id')::uuid, pg_catalog.gen_random_uuid());
  v_created_at  := coalesce((p_event->>'created_at')::timestamptz, now());

  if v_entity_type is null or v_entity_id is null or v_action is null
     or v_actor_id is null or v_actor_role is null then
    raise exception 'Audit event missing required fields (entity_type, entity_id, action, actor_id, actor_role)'
      using errcode = '22023';
  end if;

  if (v_before is not null and jsonb_typeof(v_before) = 'object' and (v_before ? 'accounts' or v_before ? 'rows'))
     or (v_after is not null and jsonb_typeof(v_after) = 'object' and (v_after ? 'accounts' or v_after ? 'rows')) then
    raise exception 'Audit events must reference immutable IDs and must not embed loan books or call rows'
      using errcode = '22023';
  end if;

  perform public.desk_ensure_audit_partition(p_workspace_id);

  insert into public.audit_log (
    workspace_id,
    event_id,
    entity_type,
    entity_id,
    action,
    actor_id,
    actor_role,
    before_state,
    after_state,
    reason,
    request_id,
    created_at
  ) values (
    p_workspace_id,
    v_event_id,
    v_entity_type,
    v_entity_id,
    v_action,
    v_actor_id,
    v_actor_role,
    v_before,
    v_after,
    v_reason,
    v_request_id,
    v_created_at
  );

  return v_event_id;
end;
$$;

-- -----------------------------------------------------------------------------
-- 3b. Transactional proposal refresh, carry-over, and batch invalidation (Task 2)
-- -----------------------------------------------------------------------------
create or replace function public.desk_refresh_proposals(
  p_workspace_id uuid,
  p_run_id uuid,
  p_rows jsonb
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_system_actor_id     constant uuid := '00000000-0000-0000-0000-000000000001'::uuid;
  v_request_id          uuid := pg_catalog.gen_random_uuid();
  v_ws                  public.workspaces%rowtype;
  v_run                 public.desk_runs%rowtype;
  v_payload_hash        text;
  v_applied_hash        text;
  v_elem                record;
  v_row                 jsonb;
  v_ticker              text;
  v_exchange            text;
  v_as_of               date;
  v_base_policy_id      uuid;
  v_action              text;
  v_current_ratio       numeric(5, 2);
  v_proposed_ratio      numeric(5, 2);
  v_p_ineligible        numeric(10, 8);
  v_reasons             jsonb;
  v_expected_ratio      numeric(5, 2);
  v_active              public.proposals%rowtype;
  v_latest              public.proposals%rowtype;
  v_has_active          boolean;
  v_has_latest          boolean;
  v_evidence_same       boolean;
  v_new_id              uuid;
  v_new_rev             integer;
  v_supersedes_id       uuid;
  v_batch               record;
  v_sibling             record;
  v_created_count       integer := 0;
  v_carried_over_count  integer := 0;
  v_superseded_count    integer := 0;
  v_unchanged_count     integer := 0;
  v_invalidated_batches integer := 0;
  v_audit_events        integer := 0;
  v_seen_tickers        text[] := array[]::text[];
begin
  if p_workspace_id is null or p_run_id is null or p_rows is null or jsonb_typeof(p_rows) <> 'array' then
    raise exception 'desk_refresh_proposals requires workspace_id, run_id, and a JSON array of rows'
      using errcode = '22023';
  end if;

  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id
  for update;

  if not found then
    raise exception 'Unknown workspace_id: %', p_workspace_id
      using errcode = '23503';
  end if;

  if v_ws.retired_at is not null then
    raise exception 'Cannot refresh proposals in retired workspace %', p_workspace_id
      using errcode = '55000';
  end if;

  select *
  into v_run
  from public.desk_runs
  where workspace_id = p_workspace_id
    and id = p_run_id;

  if not found then
    raise exception 'Unknown desk_run % for workspace %', p_run_id, p_workspace_id
      using errcode = '23503';
  end if;

  -- Completion survives carry-over (which replaces proposals.run_id), terminal
  -- proposals, policy changes, and empty runs. Check replay before freshness.
  v_payload_hash := encode(sha256(convert_to(p_rows::text, 'UTF8')), 'hex');
  select after_state->>'payload_hash'
  into v_applied_hash
  from public.audit_log
  where workspace_id = p_workspace_id
    and entity_type = 'desk_run' and entity_id = p_run_id
    and action = 'proposal_refresh_completed';

  if found then
    if v_applied_hash is distinct from v_payload_hash then
      raise exception 'Previously applied desk_run % has a different proposal payload', p_run_id
        using errcode = '22023';
    end if;
    return jsonb_build_object(
      'workspace_id', p_workspace_id::text, 'run_id', p_run_id::text, 'as_of', v_run.as_of::text,
      'created', 0, 'carried_over', 0, 'superseded', 0,
      'unchanged', jsonb_array_length(p_rows), 'invalidated_batches', 0, 'audit_events', 0
    );
  end if;

  -- Serialized by the workspace lock above. Include proposal history for runs
  -- applied before completion events were introduced.
  if exists (
    select 1
    from public.audit_log a
    join public.desk_runs r on r.workspace_id = a.workspace_id and r.id = a.entity_id
    where a.workspace_id = p_workspace_id
      and a.entity_type = 'desk_run' and a.action = 'proposal_refresh_completed'
      and (r.as_of, r.created_at) > (v_run.as_of, v_run.created_at)
  ) or exists (
    select 1 from public.proposals p
    join public.desk_runs r on r.workspace_id = p.workspace_id and r.id = p.run_id
    where p.workspace_id = p_workspace_id
      and (r.as_of, r.created_at) > (v_run.as_of, v_run.created_at)
  ) then
    raise exception 'Stale desk_run % cannot replace newer proposal evidence', p_run_id
      using errcode = '55000';
  end if;

  for v_elem in
    select elem
    from jsonb_array_elements(p_rows) as t(elem)
    order by upper(btrim(coalesce(elem->>'ticker', '')))
  loop
    v_row := v_elem.elem;
    if jsonb_typeof(v_row) <> 'object' then
      raise exception 'Each proposal row must be a JSON object'
        using errcode = '22023';
    end if;

    v_ticker := upper(btrim(coalesce(v_row->>'ticker', '')));
    v_exchange := btrim(coalesce(v_row->>'exchange', ''));
    v_as_of := coalesce((v_row->>'as_of')::date, v_run.as_of);
    v_base_policy_id := coalesce((v_row->>'base_policy_id')::uuid, v_ws.current_policy_id);
    v_action := btrim(coalesce(v_row->>'action', ''));
    v_current_ratio := (v_row->>'current_ratio_pct')::numeric(5, 2);
    v_proposed_ratio := (v_row->>'proposed_ratio_pct')::numeric(5, 2);
    v_p_ineligible := case
      when v_row ? 'p_ineligible_next' and v_row->'p_ineligible_next' <> 'null'::jsonb
        then nullif(btrim(v_row->>'p_ineligible_next'), '')::numeric(10, 8)
      else null
    end;
    v_reasons := coalesce(v_row->'reasons', '[]'::jsonb);

    if v_ticker = '' or v_exchange = '' or v_base_policy_id is null or v_action = ''
       or v_current_ratio is null or v_proposed_ratio is null then
      raise exception 'Proposal row missing required fields for ticker %', coalesce(v_ticker, '<empty>')
        using errcode = '22023';
    end if;

    if jsonb_typeof(v_reasons) <> 'array' then
      raise exception 'Proposal reasons must be a JSON array for ticker %', v_ticker
        using errcode = '22023';
    end if;

    if v_as_of <> v_run.as_of then
      raise exception 'Proposal as_of % does not match desk_run as_of % for ticker %',
        v_as_of, v_run.as_of, v_ticker
        using errcode = '22023';
    end if;

    if v_ticker = any(v_seen_tickers) then
      raise exception 'Duplicate ticker % in desk_refresh_proposals payload', v_ticker
        using errcode = '22023';
    end if;
    v_seen_tickers := array_append(v_seen_tickers, v_ticker);

    if v_ws.current_policy_id is not null and v_base_policy_id <> v_ws.current_policy_id then
      raise exception 'Proposal base_policy_id % does not match workspace current_policy_id %',
        v_base_policy_id, v_ws.current_policy_id
        using errcode = '55000';
    end if;

    if not exists (
      select 1
      from public.policy_versions
      where workspace_id = p_workspace_id
        and id = v_base_policy_id
    ) then
      raise exception 'Unknown base_policy_id % in workspace %', v_base_policy_id, p_workspace_id
        using errcode = '23503';
    end if;

    select pi.ratio_pct
    into v_expected_ratio
    from public.policy_items pi
    where pi.workspace_id = p_workspace_id
      and pi.policy_id = v_base_policy_id
      and pi.ticker = v_ticker;

    if not found then
      v_expected_ratio := 0.00;
    end if;

    if v_current_ratio <> v_expected_ratio then
      raise exception 'Proposal current_ratio_pct % for % does not match policy_items ratio %',
        v_current_ratio, v_ticker, v_expected_ratio
        using errcode = '22023';
    end if;

    select *
    into v_active
    from public.proposals
    where workspace_id = p_workspace_id
      and ticker = v_ticker
      and status in ('proposed', 'decided', 'submitted')
    for update;
    v_has_active := found;

    select coalesce(max(revision), 0) + 1 into v_new_rev
    from public.proposals
    where workspace_id = p_workspace_id and ticker = v_ticker;

    if v_has_active then
      v_evidence_same := (
        v_active.base_policy_id = v_base_policy_id
        and v_active.exchange = v_exchange
        and v_active.action = v_action
        and v_active.current_ratio_pct = v_current_ratio
        and v_active.proposed_ratio_pct = v_proposed_ratio
        and v_active.p_ineligible_next is not distinct from v_p_ineligible
        and v_active.reasons = v_reasons
      );

      if v_evidence_same and v_active.run_id = p_run_id and v_active.as_of = v_as_of then
        v_unchanged_count := v_unchanged_count + 1;
        continue;
      end if;

      if v_evidence_same then
        update public.proposals
        set as_of = v_as_of,
            run_id = p_run_id,
            updated_at = now()
        where workspace_id = p_workspace_id
          and id = v_active.id;

        perform public.desk_append_audit(
          p_workspace_id,
          jsonb_build_object(
            'entity_type', 'proposal',
            'entity_id', v_active.id::text,
            'action', 'proposal_carried_over',
            'actor_id', v_system_actor_id::text,
            'actor_role', 'system',
            'before_state', jsonb_build_object(
              'as_of', v_active.as_of::text,
              'run_id', v_active.run_id::text,
              'revision', v_active.revision,
              'status', v_active.status
            ),
            'after_state', jsonb_build_object(
              'as_of', v_as_of::text,
              'run_id', p_run_id::text,
              'revision', v_active.revision,
              'status', v_active.status
            ),
            'reason', 'unchanged evidence carried over',
            'request_id', v_request_id::text
          )
        );
        v_carried_over_count := v_carried_over_count + 1;
        v_audit_events := v_audit_events + 1;
        continue;
      end if;

      -- Evidence changed: supersede existing active row, insert linked revision, invalidate affected batches.
      update public.proposals
      set status = 'superseded',
          superseded_at = now(),
          updated_at = now()
      where workspace_id = p_workspace_id
        and id = v_active.id;

      insert into public.proposals (
        workspace_id,
        ticker,
        exchange,
        as_of,
        revision,
        supersedes_id,
        base_policy_id,
        run_id,
        action,
        current_ratio_pct,
        proposed_ratio_pct,
        p_ineligible_next,
        reasons,
        status
      ) values (
        p_workspace_id,
        v_ticker,
        v_exchange,
        v_as_of,
        v_new_rev,
        v_active.id,
        v_base_policy_id,
        p_run_id,
        v_action,
        v_current_ratio,
        v_proposed_ratio,
        v_p_ineligible,
        v_reasons,
        'proposed'
      )
      returning id into v_new_id;

      perform public.desk_append_audit(
        p_workspace_id,
        jsonb_build_object(
          'entity_type', 'proposal',
          'entity_id', v_active.id::text,
          'action', 'proposal_superseded',
          'actor_id', v_system_actor_id::text,
          'actor_role', 'system',
          'before_state', jsonb_build_object(
            'status', v_active.status,
            'revision', v_active.revision,
            'as_of', v_active.as_of::text,
            'run_id', v_active.run_id::text
          ),
          'after_state', jsonb_build_object(
            'status', 'superseded',
            'superseded_by', v_new_id::text,
            'new_revision', v_new_rev,
            'as_of', v_as_of::text,
            'run_id', p_run_id::text
          ),
          'reason', 'evidence changed on refresh',
          'request_id', v_request_id::text
        )
      );
      v_audit_events := v_audit_events + 1;

      for v_batch in
        select b.id, b.status, b.revision
        from public.batches b
        join public.batch_items bi
          on bi.workspace_id = b.workspace_id
         and bi.batch_id = b.id
        where b.workspace_id = p_workspace_id
          and bi.proposal_id = v_active.id
          and b.status in ('draft', 'submitted')
        order by b.id
        for update of b
      loop
        update public.batches
        set status = 'invalidated',
            revision = v_batch.revision + 1,
            updated_at = now()
        where workspace_id = p_workspace_id
          and id = v_batch.id;

        perform public.desk_append_audit(
          p_workspace_id,
          jsonb_build_object(
            'entity_type', 'batch',
            'entity_id', v_batch.id::text,
            'action', 'batch_invalidated',
            'actor_id', v_system_actor_id::text,
            'actor_role', 'system',
            'before_state', jsonb_build_object(
              'status', v_batch.status,
              'revision', v_batch.revision
            ),
            'after_state', jsonb_build_object(
              'status', 'invalidated',
              'revision', v_batch.revision + 1,
              'superseded_proposal_id', v_active.id::text
            ),
            'reason', 'proposal evidence changed during refresh',
            'request_id', v_request_id::text
          )
        );
        v_invalidated_batches := v_invalidated_batches + 1;
        v_audit_events := v_audit_events + 1;

        for v_sibling in
          select p.id, p.revision
          from public.batch_items bi
          join public.proposals p
            on p.workspace_id = bi.workspace_id
           and p.id = bi.proposal_id
          where bi.workspace_id = p_workspace_id
            and bi.batch_id = v_batch.id
            and p.id <> v_active.id
            and p.status = 'submitted'
          order by p.id
          for update of p
        loop
          update public.proposals
          set status = 'decided',
              updated_at = now()
          where workspace_id = p_workspace_id
            and id = v_sibling.id;

          perform public.desk_append_audit(
            p_workspace_id,
            jsonb_build_object(
              'entity_type', 'proposal',
              'entity_id', v_sibling.id::text,
              'action', 'proposal_returned_to_decided',
              'actor_id', v_system_actor_id::text,
              'actor_role', 'system',
              'before_state', jsonb_build_object('status', 'submitted', 'revision', v_sibling.revision),
              'after_state', jsonb_build_object(
                'status', 'decided',
                'revision', v_sibling.revision,
                'invalidated_batch_id', v_batch.id::text
              ),
              'reason', 'containing batch invalidated by sibling evidence change',
              'request_id', v_request_id::text
            )
          );
          v_audit_events := v_audit_events + 1;
        end loop;
      end loop;

      v_superseded_count := v_superseded_count + 1;
      continue;
    end if;

    -- No active proposal exists for (workspace_id, ticker).
    select p.*
    into v_latest
    from public.proposals p
    join public.policy_versions pv on pv.workspace_id = p.workspace_id and pv.id = p.base_policy_id
    where p.workspace_id = p_workspace_id
      and p.ticker = v_ticker
    order by pv.version desc, p.as_of desc, p.created_at desc, p.revision desc, p.id desc
    limit 1
    for update of p;
    v_has_latest := found;

    if v_has_latest and v_latest.status in ('approved', 'exported')
       and v_latest.run_id = p_run_id and v_latest.base_policy_id = v_base_policy_id then
      v_unchanged_count := v_unchanged_count + 1;
      continue;
    end if;

    if v_has_latest and (v_latest.status = 'rejected' or v_latest.base_policy_id = v_base_policy_id) then
      v_supersedes_id := v_latest.id;
    else
      v_supersedes_id := null;
    end if;

    insert into public.proposals (
      workspace_id,
      ticker,
      exchange,
      as_of,
      revision,
      supersedes_id,
      base_policy_id,
      run_id,
      action,
      current_ratio_pct,
      proposed_ratio_pct,
      p_ineligible_next,
      reasons,
      status
    ) values (
      p_workspace_id,
      v_ticker,
      v_exchange,
      v_as_of,
      v_new_rev,
      v_supersedes_id,
      v_base_policy_id,
      p_run_id,
      v_action,
      v_current_ratio,
      v_proposed_ratio,
      v_p_ineligible,
      v_reasons,
      'proposed'
    )
    returning id into v_new_id;

    perform public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'proposal',
        'entity_id', v_new_id::text,
        'action', 'proposal_created',
        'actor_id', v_system_actor_id::text,
        'actor_role', 'system',
        'before_state', case
          when v_supersedes_id is not null then jsonb_build_object(
            'previous_proposal_id', v_supersedes_id::text,
            'previous_status', v_latest.status,
            'previous_revision', v_latest.revision
          )
          else null
        end,
        'after_state', jsonb_build_object(
          'ticker', v_ticker,
          'exchange', v_exchange,
          'as_of', v_as_of::text,
          'revision', v_new_rev,
          'supersedes_id', case when v_supersedes_id is not null then v_supersedes_id::text else null end,
          'base_policy_id', v_base_policy_id::text,
          'run_id', p_run_id::text,
          'action', v_action,
          'current_ratio_pct', v_current_ratio,
          'proposed_ratio_pct', v_proposed_ratio,
          'status', 'proposed'
        ),
        'reason', case
          when v_has_latest and v_latest.status = 'rejected' then 'returned after batch rejection'
          else 'daily proposal refresh'
        end,
        'request_id', v_request_id::text
      )
    );

    v_created_count := v_created_count + 1;
    v_audit_events := v_audit_events + 1;
  end loop;

  perform public.desk_append_audit(
    p_workspace_id,
    jsonb_build_object(
      'entity_type', 'desk_run', 'entity_id', p_run_id::text,
      'action', 'proposal_refresh_completed',
      'actor_id', v_system_actor_id::text, 'actor_role', 'system',
      'after_state', jsonb_build_object('payload_hash', v_payload_hash, 'row_count', jsonb_array_length(p_rows)),
      'reason', 'daily proposal refresh completed', 'request_id', v_request_id::text
    )
  );
  v_audit_events := v_audit_events + 1;

  return jsonb_build_object(
    'workspace_id', p_workspace_id::text,
    'run_id', p_run_id::text,
    'as_of', v_run.as_of::text,
    'created', v_created_count,
    'carried_over', v_carried_over_count,
    'superseded', v_superseded_count,
    'unchanged', v_unchanged_count,
    'invalidated_batches', v_invalidated_batches,
    'audit_events', v_audit_events
  );
end;
$$;

-- -----------------------------------------------------------------------------
-- 4. Triggers (idempotent attachment; never drops immutability triggers)
-- -----------------------------------------------------------------------------
do $$
declare
  v_table text;
begin
  if not exists (
    select 1 from pg_catalog.pg_trigger
    where tgrelid = 'public.workspaces'::regclass
      and tgname = 'trg_workspaces_create_audit_partition'
      and not tgisinternal
  ) then
    create trigger trg_workspaces_create_audit_partition
      after insert on public.workspaces
      for each row
      execute function public.desk_create_workspace_audit_partition();
  end if;

  if not exists (
    select 1 from pg_catalog.pg_trigger
    where tgrelid = 'public.audit_log'::regclass
      and tgname = 'trg_audit_log_no_update_delete'
      and not tgisinternal
  ) then
    create trigger trg_audit_log_no_update_delete
      before update or delete on public.audit_log
      for each row
      execute function public.desk_reject_mutation();
  end if;

  if not exists (
    select 1 from pg_catalog.pg_trigger
    where tgrelid = 'public.audit_log'::regclass
      and tgname = 'trg_audit_log_no_truncate'
      and not tgisinternal
  ) then
    create trigger trg_audit_log_no_truncate
      before truncate on public.audit_log
      for each statement
      execute function public.desk_reject_mutation();
  end if;

  foreach v_table in array array[
    'desk_runs',
    'policy_versions',
    'policy_items',
    'decisions',
    'batch_items',
    'loan_books',
    'call_snapshots',
    'export_artifacts',
    'exports'
  ] loop
    if not exists (
      select 1 from pg_catalog.pg_trigger
      where tgrelid = format('public.%I', v_table)::regclass
        and tgname = 'trg_desk_immutable_update'
        and not tgisinternal
    ) then
      execute format(
        'create trigger trg_desk_immutable_update before update on public.%I for each row execute function public.desk_reject_mutation()',
        v_table
      );
    end if;
  end loop;
end
$$;

-- -----------------------------------------------------------------------------
-- 5. Ownership, RLS, and least-privilege grants
-- -----------------------------------------------------------------------------
alter function public.desk_reject_mutation() owner to desk_owner;
alter function public.desk_ensure_audit_partition(uuid) owner to desk_owner;
alter function public.desk_create_workspace_audit_partition() owner to desk_owner;
alter function public.desk_append_audit(uuid, jsonb) owner to desk_owner;
alter function public.desk_refresh_proposals(uuid, uuid, jsonb) owner to desk_owner;

revoke all on function public.desk_reject_mutation() from public, anon, authenticated, service_role;
revoke all on function public.desk_ensure_audit_partition(uuid) from public, anon, authenticated, service_role;
revoke all on function public.desk_create_workspace_audit_partition() from public, anon, authenticated, service_role;
revoke all on function public.desk_append_audit(uuid, jsonb) from public, anon, authenticated, service_role;
revoke all on function public.desk_refresh_proposals(uuid, uuid, jsonb) from public, anon, authenticated;
grant execute on function public.desk_refresh_proposals(uuid, uuid, jsonb) to service_role;

alter table public.workspaces        owner to desk_owner;
alter table public.workspace_members owner to desk_owner;
alter table public.desk_runs         owner to desk_owner;
alter table public.policy_versions   owner to desk_owner;
alter table public.policy_items      owner to desk_owner;
alter table public.proposals         owner to desk_owner;
alter table public.decisions         owner to desk_owner;
alter table public.batches           owner to desk_owner;
alter table public.batch_items       owner to desk_owner;
alter table public.loan_books        owner to desk_owner;
alter table public.call_snapshots    owner to desk_owner;
alter table public.export_artifacts  owner to desk_owner;
alter table public.exports           owner to desk_owner;
alter table public.desk_jobs         owner to desk_owner;
alter table public.audit_log         owner to desk_owner;

alter table public.workspaces        enable row level security;
alter table public.workspace_members enable row level security;
alter table public.desk_runs         enable row level security;
alter table public.policy_versions   enable row level security;
alter table public.policy_items      enable row level security;
alter table public.proposals         enable row level security;
alter table public.decisions         enable row level security;
alter table public.batches           enable row level security;
alter table public.batch_items       enable row level security;
alter table public.loan_books        enable row level security;
alter table public.call_snapshots    enable row level security;
alter table public.export_artifacts  enable row level security;
alter table public.exports           enable row level security;
alter table public.desk_jobs         enable row level security;
alter table public.audit_log         enable row level security;

revoke all on table
  public.workspaces,
  public.workspace_members,
  public.desk_runs,
  public.policy_versions,
  public.policy_items,
  public.proposals,
  public.decisions,
  public.batches,
  public.batch_items,
  public.loan_books,
  public.call_snapshots,
  public.export_artifacts,
  public.exports,
  public.desk_jobs,
  public.audit_log
from public, anon, authenticated, service_role;

-- service_role receives bounded SELECT only; no direct workflow DML or partition access.
grant select on table
  public.workspaces,
  public.workspace_members,
  public.desk_runs,
  public.policy_versions,
  public.policy_items,
  public.proposals,
  public.decisions,
  public.batches,
  public.batch_items,
  public.loan_books,
  public.call_snapshots,
  public.export_artifacts,
  public.exports,
  public.desk_jobs,
  public.audit_log
to service_role;

-- Backfill/re-harden partitions for any existing workspaces on idempotent re-run.
do $$
declare
  v_ws_id uuid;
begin
  for v_ws_id in select id from public.workspaces loop
    perform public.desk_ensure_audit_partition(v_ws_id);
  end loop;
end
$$;

-- Task 4: apply after 20261213_desk_workflow.sql. Idempotent, no live execution.
begin;

create table if not exists public.desk_transition_idempotency (
  workspace_id    uuid        not null references public.workspaces (id),
  idempotency_key uuid        not null,
  command_kind    text        not null check (length(btrim(command_kind)) > 0),
  actor_id        uuid        not null,
  payload_hash    text        not null check (length(btrim(payload_hash)) > 0),
  response        jsonb       not null,
  created_at      timestamptz not null default now(),
  primary key (workspace_id, idempotency_key)
);

create or replace function public.desk_is_regulatory_ineligible(
  p_workspace_id uuid,
  p_ticker text,
  p_proposal_reasons jsonb default '[]'::jsonb,
  p_run_id uuid default null
)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_ticker text;
  v_ev     jsonb;
  v_run    record;
begin
  v_ticker := upper(btrim(coalesce(p_ticker, '')));
  if p_workspace_id is null or v_ticker = '' then
    return false;
  end if;

  -- 1. Check explicit regulatory citation on the proposal reasons payload.
  if p_proposal_reasons is not null and jsonb_typeof(p_proposal_reasons) = 'array' then
    if exists (
      select 1
      from jsonb_array_elements(p_proposal_reasons) as r(elem)
      where jsonb_typeof(elem) = 'object'
        and (
          lower(coalesce(elem->>'code', '')) = 'regulatory'
          or lower(coalesce(elem->>'category', '')) = 'regulatory'
        )
    ) then
      return true;
    end if;
  end if;

  -- 2. Check any current active proposal for this ticker in the workspace.
  if exists (
    select 1
    from public.proposals p,
         lateral jsonb_array_elements(
           case when jsonb_typeof(p.reasons) = 'array' then p.reasons else '[]'::jsonb end
         ) as r(elem)
    where p.workspace_id = p_workspace_id
      and p.ticker = v_ticker
      and p.status in ('proposed', 'decided', 'submitted')
      and jsonb_typeof(elem) = 'object'
      and (
        lower(coalesce(elem->>'code', '')) = 'regulatory'
        or lower(coalesce(elem->>'category', '')) = 'regulatory'
      )
  ) then
    return true;
  end if;

  -- 3. Check official_ineligible evidence on the target run and the latest workspace run.
  for v_run in
    select evidence
    from (
      (
        select evidence
        from public.desk_runs
        where workspace_id = p_workspace_id
          and p_run_id is not null
          and id = p_run_id
      )
      union all
      (
        select evidence
        from public.desk_runs
        where workspace_id = p_workspace_id
        order by as_of desc, created_at desc
        limit 1
      )
    ) sub
  loop
    v_ev := v_run.evidence;
    if v_ev is null or jsonb_typeof(v_ev) <> 'object' then
      continue;
    end if;

    if v_ev ? 'official_ineligible' then
      if jsonb_typeof(v_ev->'official_ineligible') = 'array' then
        if exists (
          select 1
          from jsonb_array_elements(v_ev->'official_ineligible') as t(elem)
          where (
            jsonb_typeof(elem) = 'string'
            and upper(btrim(elem #>> '{}')) = v_ticker
          ) or (
            jsonb_typeof(elem) = 'object'
            and upper(btrim(coalesce(elem->>'ticker', ''))) = v_ticker
          )
        ) then
          return true;
        end if;
      elsif jsonb_typeof(v_ev->'official_ineligible') = 'object' then
        if exists (
          select 1
          from jsonb_object_keys(v_ev->'official_ineligible') as k(key_name)
          where upper(btrim(key_name)) = v_ticker
             or upper(btrim(split_part(key_name, ':', 2))) = v_ticker
        ) then
          return true;
        end if;
      end if;
    end if;

    if v_ev ? 'official_ineligible_tickers'
       and jsonb_typeof(v_ev->'official_ineligible_tickers') = 'array' then
      if exists (
        select 1
        from jsonb_array_elements(v_ev->'official_ineligible_tickers') as t(elem)
        where jsonb_typeof(elem) = 'string'
          and upper(btrim(elem #>> '{}')) = v_ticker
      ) then
        return true;
      end if;
    end if;
  end loop;

  return false;
end;
$$;

-- Fail-closed evidence completeness check: risk increases require non-null model score,
-- no missing_* coverage reasons, and an explicit complete=true evidence_coverage record.
create or replace function public.desk_has_complete_evidence(
  p_p_ineligible_next numeric,
  p_reasons jsonb
)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  if p_p_ineligible_next is null then
    return false;
  end if;

  if p_reasons is null or jsonb_typeof(p_reasons) <> 'array' then
    return false;
  end if;

  if exists (
    select 1
    from jsonb_array_elements(p_reasons) as r(elem)
    where jsonb_typeof(elem) = 'object'
      and elem->>'code' in (
        'missing_model_score',
        'missing_tier_coverage',
        'missing_official_list_coverage'
      )
  ) then
    return false;
  end if;

  if not exists (
    select 1
    from jsonb_array_elements(p_reasons) as r(elem)
    where jsonb_typeof(elem) = 'object'
      and elem->>'code' = 'evidence_coverage'
      and elem->'model_score' = 'true'::jsonb
      and elem->'tier_data' = 'true'::jsonb
      and elem->'official_list' = 'true'::jsonb
      and elem->'complete' = 'true'::jsonb
  ) then
    return false;
  end if;

  if exists (
    select 1
    from jsonb_array_elements(p_reasons) as r(elem)
    where jsonb_typeof(elem) = 'object'
      and elem->>'code' = 'evidence_coverage'
      and (
        elem->'model_score' is distinct from 'true'::jsonb
        or elem->'tier_data' is distinct from 'true'::jsonb
        or elem->'official_list' is distinct from 'true'::jsonb
        or elem->'complete' is distinct from 'true'::jsonb
      )
  ) then
    return false;
  end if;

  return true;
end;
$$;

create or replace function public.desk_transition(
  p_workspace_id uuid,
  p_actor_id uuid,
  p_command jsonb,
  p_request_id uuid default null
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_request_id        uuid;
  v_ws                public.workspaces%rowtype;
  v_active_demo_id    uuid;
  v_actor_role        text;
  v_kind              text;
  v_entity_id         uuid;
  v_expected_revision integer;
  v_idempotency_key   uuid;
  v_payload           jsonb;
  v_req_fingerprint   jsonb;
  v_payload_hash      text;
  v_idem              public.desk_transition_idempotency%rowtype;
  v_prop              public.proposals%rowtype;
  v_dec               public.decisions%rowtype;
  v_batch             public.batches%rowtype;
  v_new_policy        public.policy_versions%rowtype;
  v_action            text;
  v_reason            text;
  v_ratio_raw         numeric;
  v_ratio_pct         numeric(5, 2);
  v_base_policy_id    uuid;
  v_run_id            uuid;
  v_run_as_of         date;
  v_dec_ids           uuid[] := array[]::uuid[];
  v_seen_props        uuid[] := array[]::uuid[];
  v_dec_id            uuid;
  v_elem              record;
  v_item              record;
  v_item_count        integer := 0;
  v_next_version      integer;
  v_job_id            uuid;
  v_event_id          uuid;
  v_response          jsonb;
  v_old_status        text;
  v_old_revision      integer;
  v_dec_id_texts      text[] := array[]::text[];
begin
  if p_workspace_id is null or p_actor_id is null or p_command is null or jsonb_typeof(p_command) <> 'object' then
    raise exception '[DESK_VALIDATION] desk_transition requires workspace_id, actor_id, and command JSON object'
      using errcode = '22023';
  end if;

  v_request_id := coalesce(p_request_id, pg_catalog.gen_random_uuid());

  -- Serialize all workflow transitions within the workspace on its workspace row.
  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown workspace_id: %', p_workspace_id
      using errcode = 'P0002';
  end if;

  if v_ws.kind = 'system' then
    raise exception '[DESK_FORBIDDEN] System workspace is never browser-writable'
      using errcode = '42501';
  end if;

  if v_ws.retired_at is not null then
    select id
    into v_active_demo_id
    from public.workspaces
    where kind = 'demo'
      and retired_at is null
    order by generation desc, id asc
    limit 1;

    raise exception '[DESK_CONFLICT] Workspace % is retired and read-only', p_workspace_id
      using errcode = '55000',
            hint = case
              when v_active_demo_id is not null then 'active_workspace_id=' || v_active_demo_id::text
              else ''
            end;
  end if;

  -- Parse command envelope.
  v_kind := nullif(btrim(coalesce(p_command->>'kind', '')), '');
  if v_kind is null or v_kind not in ('decide_proposal', 'create_batch', 'submit_batch', 'review_batch') then
    raise exception '[DESK_VALIDATION] Unsupported transition kind: %', coalesce(v_kind, '<null>')
      using errcode = '22023';
  end if;

  v_payload := coalesce(p_command->'payload', '{}'::jsonb);
  if jsonb_typeof(v_payload) <> 'object' then
    raise exception '[DESK_VALIDATION] Transition command payload must be a JSON object'
      using errcode = '22023';
  end if;

  begin
    v_idempotency_key := nullif(btrim(coalesce(p_command->>'idempotency_key', '')), '')::uuid;
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid idempotency_key UUID'
      using errcode = '22023';
  end;
  if v_idempotency_key is null then
    raise exception '[DESK_VALIDATION] idempotency_key is required'
      using errcode = '22023';
  end if;

  begin
    v_entity_id := case
      when p_command ? 'entity_id' and p_command->'entity_id' <> 'null'::jsonb
        then nullif(btrim(p_command->>'entity_id'), '')::uuid
      else null
    end;
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid entity_id UUID'
      using errcode = '22023';
  end;

  begin
    v_expected_revision := case
      when p_command ? 'expected_revision' and p_command->'expected_revision' <> 'null'::jsonb
        then (p_command->>'expected_revision')::integer
      else null
    end;
  exception when invalid_text_representation or numeric_value_out_of_range then
    raise exception '[DESK_VALIDATION] Invalid expected_revision integer'
      using errcode = '22023';
  end;

  -- Enforce workspace membership and role directly in Postgres (never trust caller claims).
  select wm.role
  into v_actor_role
  from public.workspace_members wm
  where wm.workspace_id = p_workspace_id
    and wm.user_id = p_actor_id;

  if not found then
    raise exception '[DESK_FORBIDDEN] Actor % is not a member of workspace %', p_actor_id, p_workspace_id
      using errcode = '42501';
  end if;

  if v_kind in ('decide_proposal', 'create_batch', 'submit_batch') and v_actor_role <> 'maker' then
    raise exception '[DESK_FORBIDDEN] Transition % requires maker role (actor has %)', v_kind, v_actor_role
      using errcode = '42501';
  end if;

  if v_kind = 'review_batch' and v_actor_role <> 'checker' then
    raise exception '[DESK_FORBIDDEN] Transition % requires checker role (actor has %)', v_kind, v_actor_role
      using errcode = '42501';
  end if;

  -- Idempotency check (after locking workspace and validating actor role).
  v_req_fingerprint := jsonb_build_object(
    'kind', v_kind,
    'actor_id', p_actor_id::text,
    'entity_id', case when v_entity_id is not null then v_entity_id::text else null end,
    'expected_revision', v_expected_revision,
    'payload', v_payload
  );
  v_payload_hash := encode(sha256(convert_to(v_req_fingerprint::text, 'UTF8')), 'hex');

  select *
  into v_idem
  from public.desk_transition_idempotency
  where workspace_id = p_workspace_id
    and idempotency_key = v_idempotency_key;

  if found then
    if v_idem.payload_hash <> v_payload_hash then
      raise exception '[DESK_CONFLICT] Idempotency key % was already used with a different payload', v_idempotency_key
        using errcode = '55000';
    end if;
    return v_idem.response || jsonb_build_object('replayed', true, 'status_code', 200);
  end if;

  -- ---------------------------------------------------------------------------
  -- 1. decide_proposal (maker approves or overrides an open proposal)
  -- ---------------------------------------------------------------------------
  if v_kind = 'decide_proposal' then
    if v_entity_id is null or v_expected_revision is null or v_expected_revision < 1 then
      raise exception '[DESK_VALIDATION] decide_proposal requires entity_id and expected_revision >= 1'
        using errcode = '22023';
    end if;

    select *
    into v_prop
    from public.proposals
    where workspace_id = p_workspace_id
      and id = v_entity_id
    for update;

    if not found then
      raise exception '[DESK_NOT_FOUND] Proposal % not found in workspace %', v_entity_id, p_workspace_id
        using errcode = 'P0002';
    end if;

    if v_ws.current_policy_id is not null and v_prop.base_policy_id <> v_ws.current_policy_id then
      raise exception '[DESK_CONFLICT] Proposal % is based on a stale policy version', v_prop.id
        using errcode = '55000';
    end if;

    if v_prop.status = 'superseded' then
      raise exception '[DESK_CONFLICT] Proposal % has been superseded by newer evidence', v_prop.id
        using errcode = '55000';
    end if;

    if v_prop.revision <> v_expected_revision then
      raise exception '[DESK_CONFLICT] Stale proposal revision: expected %, actual %', v_expected_revision, v_prop.revision
        using errcode = '55000';
    end if;

    if v_prop.status not in ('proposed', 'decided') then
      raise exception '[DESK_CONFLICT] Proposal % in status % cannot accept a maker decision', v_prop.id, v_prop.status
        using errcode = '55000';
    end if;

    v_action := nullif(btrim(coalesce(v_payload->>'action', '')), '');
    if v_action is null or v_action not in ('approve', 'override') then
      raise exception '[DESK_VALIDATION] Decision action must be approve or override'
        using errcode = '22023';
    end if;

    v_reason := case
      when v_payload ? 'reason' and v_payload->'reason' <> 'null'::jsonb
        then nullif(btrim(v_payload->>'reason'), '')
      else null
    end;

    if v_action = 'override' then
      if v_reason is null or v_reason ~ '^[[:space:]]*$' then
        raise exception '[DESK_VALIDATION] Override decisions require a non-whitespace reason'
          using errcode = '22023';
      end if;
      if not (v_payload ? 'ratio_pct') or v_payload->'ratio_pct' = 'null'::jsonb then
        raise exception '[DESK_VALIDATION] Override decisions require ratio_pct'
          using errcode = '22023';
      end if;
      begin
        v_ratio_raw := (v_payload->>'ratio_pct')::numeric;
      exception when invalid_text_representation or numeric_value_out_of_range then
        raise exception '[DESK_VALIDATION] Invalid numeric ratio_pct'
          using errcode = '22023';
      end;
      if v_ratio_raw = 'NaN'::numeric
         or v_ratio_raw = 'Infinity'::numeric
         or v_ratio_raw = '-Infinity'::numeric
         or v_ratio_raw < 0
         or v_ratio_raw > 50 then
        raise exception '[DESK_VALIDATION] ratio_pct must be within [0, 50], got %', v_ratio_raw
          using errcode = '22023';
      end if;
      v_ratio_pct := round(v_ratio_raw, 2)::numeric(5, 2);
    else
      if v_payload ? 'ratio_pct' and v_payload->'ratio_pct' <> 'null'::jsonb then
        begin
          v_ratio_raw := (v_payload->>'ratio_pct')::numeric;
        exception when invalid_text_representation or numeric_value_out_of_range then
          raise exception '[DESK_VALIDATION] Invalid numeric ratio_pct'
            using errcode = '22023';
        end;
        if round(v_ratio_raw, 2)::numeric(5, 2) <> v_prop.proposed_ratio_pct then
          raise exception '[DESK_VALIDATION] Approve decision ratio_pct must match proposed_ratio_pct'
            using errcode = '22023';
        end if;
      end if;
      v_ratio_pct := v_prop.proposed_ratio_pct;
    end if;

    if v_ratio_pct > v_prop.current_ratio_pct
       and not public.desk_has_complete_evidence(v_prop.p_ineligible_next, v_prop.reasons) then
      raise exception '[DESK_VALIDATION] Incomplete evidence blocks risk-increasing decisions'
        using errcode = '22023';
    end if;

    -- Hard regulatory lock at DB boundary: officially ineligible tickers cannot receive > 0%.
    if v_ratio_pct > 0
       and public.desk_is_regulatory_ineligible(p_workspace_id, v_prop.ticker, v_prop.reasons, v_prop.run_id) then
      raise exception '[DESK_VALIDATION] Official regulatory exclusion prohibits positive margin ratio for %', v_prop.ticker
        using errcode = '22023';
    end if;

    v_old_status := v_prop.status;

    insert into public.decisions (
      workspace_id,
      proposal_id,
      proposal_revision,
      maker_id,
      action,
      ratio_pct,
      reason
    ) values (
      p_workspace_id,
      v_prop.id,
      v_prop.revision,
      p_actor_id,
      v_action,
      v_ratio_pct,
      v_reason
    )
    returning * into v_dec;

    update public.proposals
    set status = 'decided',
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_prop.id;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'decision',
        'entity_id', v_dec.id::text,
        'action', 'decision_' || v_action,
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'proposal_id', v_prop.id::text,
          'proposal_revision', v_prop.revision,
          'proposal_status', v_old_status,
          'current_ratio_pct', v_prop.current_ratio_pct,
          'proposed_ratio_pct', v_prop.proposed_ratio_pct
        ),
        'after_state', jsonb_build_object(
          'decision_id', v_dec.id::text,
          'proposal_id', v_prop.id::text,
          'proposal_revision', v_prop.revision,
          'proposal_status', 'decided',
          'action', v_action,
          'ratio_pct', v_ratio_pct
        ),
        'reason', v_reason,
        'request_id', v_request_id::text
      )
    );

    v_response := jsonb_build_object(
      'workspace_id', p_workspace_id::text,
      'kind', v_kind,
      'status_code', 201,
      'replayed', false,
      'entity_type', 'decision',
      'entity_id', v_dec.id::text,
      'entity', to_jsonb(v_dec),
      'policy_version', null,
      'job_id', null,
      'audit_event_ids', jsonb_build_array(v_event_id::text),
      'request_id', v_request_id::text
    );

    insert into public.desk_transition_idempotency (
      workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
    ) values (
      p_workspace_id, v_idempotency_key, v_kind, p_actor_id, v_payload_hash, v_response
    );

    return v_response;
  end if;

  -- ---------------------------------------------------------------------------
  -- 2. create_batch (maker bundles decided proposals into a draft batch)
  -- ---------------------------------------------------------------------------
  if v_kind = 'create_batch' then
    begin
      v_base_policy_id := nullif(btrim(coalesce(v_payload->>'base_policy_id', '')), '')::uuid;
      v_run_id := nullif(btrim(coalesce(v_payload->>'run_id', '')), '')::uuid;
    exception when invalid_text_representation then
      raise exception '[DESK_VALIDATION] Invalid base_policy_id or run_id UUID'
        using errcode = '22023';
    end;

    if v_base_policy_id is null or v_run_id is null
       or not (v_payload ? 'decision_ids')
       or jsonb_typeof(v_payload->'decision_ids') <> 'array'
       or jsonb_array_length(v_payload->'decision_ids') = 0 then
      raise exception '[DESK_VALIDATION] create_batch requires non-empty decision_ids, base_policy_id, and run_id'
        using errcode = '22023';
    end if;

    if not exists (
      select 1 from public.policy_versions
      where workspace_id = p_workspace_id and id = v_base_policy_id
    ) then
      raise exception '[DESK_NOT_FOUND] Unknown base_policy_id %', v_base_policy_id
        using errcode = 'P0002';
    end if;

    if v_ws.current_policy_id is not null and v_ws.current_policy_id <> v_base_policy_id then
      raise exception '[DESK_CONFLICT] base_policy_id % does not match workspace current_policy_id %',
        v_base_policy_id, v_ws.current_policy_id
        using errcode = '55000';
    end if;

    if not exists (
      select 1 from public.desk_runs
      where workspace_id = p_workspace_id and id = v_run_id
    ) then
      raise exception '[DESK_NOT_FOUND] Unknown run_id %', v_run_id
        using errcode = 'P0002';
    end if;

    for v_elem in select elem from jsonb_array_elements(v_payload->'decision_ids') as t(elem) loop
      if jsonb_typeof(v_elem.elem) <> 'string' then
        raise exception '[DESK_VALIDATION] Each decision_id must be a UUID string'
          using errcode = '22023';
      end if;
      begin
        v_dec_id := (v_elem.elem #>> '{}')::uuid;
      exception when invalid_text_representation then
        raise exception '[DESK_VALIDATION] Invalid decision_id UUID in decision_ids'
          using errcode = '22023';
      end;
      if v_dec_id = any(v_dec_ids) then
        raise exception '[DESK_VALIDATION] Duplicate decision_id % in create_batch', v_dec_id
          using errcode = '22023';
      end if;
      v_dec_ids := array_append(v_dec_ids, v_dec_id);
      v_dec_id_texts := array_append(v_dec_id_texts, v_dec_id::text);
    end loop;

    v_item_count := 0;
    for v_item in
      select
        d.id as decision_id,
        d.maker_id as decision_maker_id,
        d.proposal_id as proposal_id,
        d.proposal_revision as decision_revision,
        d.ratio_pct as decision_ratio_pct,
        p.ticker as ticker,
        p.revision as proposal_revision,
        p.status as proposal_status,
        p.base_policy_id as proposal_base_policy_id,
        p.run_id as proposal_run_id,
        p.current_ratio_pct as proposal_current_ratio_pct,
        p.p_ineligible_next as proposal_p_ineligible_next,
        p.reasons as proposal_reasons
      from public.decisions d
      join public.proposals p
        on p.workspace_id = d.workspace_id
       and p.id = d.proposal_id
      where d.workspace_id = p_workspace_id
        and d.id = any(v_dec_ids)
      order by p.id
      for update of p
    loop
      v_item_count := v_item_count + 1;
      if v_item.decision_maker_id <> p_actor_id then
        raise exception '[DESK_FORBIDDEN] Maker cannot batch another maker decision %', v_item.decision_id
          using errcode = '42501';
      end if;
      if v_item.proposal_id = any(v_seen_props) then
        raise exception '[DESK_VALIDATION] Multiple decisions for the same proposal % cannot be in one batch', v_item.proposal_id
          using errcode = '22023';
      end if;
      v_seen_props := array_append(v_seen_props, v_item.proposal_id);

      if v_item.proposal_status <> 'decided' then
        raise exception '[DESK_CONFLICT] Proposal % must be decided to enter a batch (status=%)',
          v_item.proposal_id, v_item.proposal_status
          using errcode = '55000';
      end if;
      if v_item.proposal_revision <> v_item.decision_revision then
        raise exception '[DESK_CONFLICT] Decision % references stale revision % (current %)',
          v_item.decision_id, v_item.decision_revision, v_item.proposal_revision
          using errcode = '55000';
      end if;
      if v_item.proposal_base_policy_id <> v_base_policy_id then
        raise exception '[DESK_CONFLICT] Proposal % base_policy_id does not match batch base_policy_id', v_item.proposal_id
          using errcode = '55000';
      end if;
      if v_item.proposal_run_id <> v_run_id then
        raise exception '[DESK_CONFLICT] Proposal % run_id does not match batch run_id', v_item.proposal_id
          using errcode = '55000';
      end if;
      if v_item.decision_ratio_pct > v_item.proposal_current_ratio_pct
         and not public.desk_has_complete_evidence(v_item.proposal_p_ineligible_next, v_item.proposal_reasons) then
        raise exception '[DESK_VALIDATION] Incomplete evidence blocks risk-increasing decisions for %', v_item.ticker
          using errcode = '22023';
      end if;
      if v_item.decision_ratio_pct > 0
         and public.desk_is_regulatory_ineligible(p_workspace_id, v_item.ticker, v_item.proposal_reasons, v_item.proposal_run_id) then
        raise exception '[DESK_VALIDATION] Official regulatory exclusion prohibits positive margin ratio for %', v_item.ticker
          using errcode = '22023';
      end if;
    end loop;

    if v_item_count <> array_length(v_dec_ids, 1) then
      raise exception '[DESK_NOT_FOUND] One or more decision_ids were not found in workspace %', p_workspace_id
        using errcode = 'P0002';
    end if;

    insert into public.batches (
      workspace_id,
      maker_id,
      base_policy_id,
      run_id,
      revision,
      status
    ) values (
      p_workspace_id,
      p_actor_id,
      v_base_policy_id,
      v_run_id,
      1,
      'draft'
    )
    returning * into v_batch;

    insert into public.batch_items (workspace_id, batch_id, proposal_id, decision_id)
    select p_workspace_id, v_batch.id, d.proposal_id, d.id
    from public.decisions d
    where d.workspace_id = p_workspace_id
      and d.id = any(v_dec_ids);

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'batch',
        'entity_id', v_batch.id::text,
        'action', 'batch_created',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', null,
        'after_state', jsonb_build_object(
          'batch_id', v_batch.id::text,
          'status', 'draft',
          'revision', v_batch.revision,
          'base_policy_id', v_base_policy_id::text,
          'run_id', v_run_id::text,
          'item_count', v_item_count,
          'decision_ids', to_jsonb(v_dec_id_texts)
        ),
        'reason', null,
        'request_id', v_request_id::text
      )
    );

    v_response := jsonb_build_object(
      'workspace_id', p_workspace_id::text,
      'kind', v_kind,
      'status_code', 201,
      'replayed', false,
      'entity_type', 'batch',
      'entity_id', v_batch.id::text,
      'entity', to_jsonb(v_batch),
      'policy_version', null,
      'job_id', null,
      'audit_event_ids', jsonb_build_array(v_event_id::text),
      'request_id', v_request_id::text
    );

    insert into public.desk_transition_idempotency (
      workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
    ) values (
      p_workspace_id, v_idempotency_key, v_kind, p_actor_id, v_payload_hash, v_response
    );

    return v_response;
  end if;

  -- ---------------------------------------------------------------------------
  -- 3. submit_batch (maker freezes draft batch for checker review)
  -- ---------------------------------------------------------------------------
  if v_kind = 'submit_batch' then
    if v_entity_id is null or v_expected_revision is null or v_expected_revision < 1 then
      raise exception '[DESK_VALIDATION] submit_batch requires entity_id and expected_revision >= 1'
        using errcode = '22023';
    end if;

    select *
    into v_batch
    from public.batches
    where workspace_id = p_workspace_id
      and id = v_entity_id
    for update;

    if not found then
      raise exception '[DESK_NOT_FOUND] Batch % not found in workspace %', v_entity_id, p_workspace_id
        using errcode = 'P0002';
    end if;

    if v_batch.maker_id <> p_actor_id then
      raise exception '[DESK_FORBIDDEN] Only the batch maker may submit batch %', v_batch.id
        using errcode = '42501';
    end if;

    if v_batch.revision <> v_expected_revision then
      raise exception '[DESK_CONFLICT] Stale batch revision: expected %, actual %', v_expected_revision, v_batch.revision
        using errcode = '55000';
    end if;

    if v_batch.status <> 'draft' then
      raise exception '[DESK_CONFLICT] Only draft batches can be submitted (status=%)', v_batch.status
        using errcode = '55000';
    end if;

    if v_ws.current_policy_id is not null and v_batch.base_policy_id <> v_ws.current_policy_id then
      raise exception '[DESK_CONFLICT] Batch % base_policy_id is stale; workspace policy has advanced', v_batch.id
        using errcode = '55000';
    end if;

    v_item_count := 0;
    for v_item in
      select
        bi.proposal_id,
        bi.decision_id,
        d.proposal_revision as decision_revision,
        d.ratio_pct as decision_ratio_pct,
        d.created_at as decision_created_at,
        p.ticker,
        p.revision as proposal_revision,
        p.status as proposal_status,
        p.base_policy_id as proposal_base_policy_id,
        p.run_id as proposal_run_id,
        p.current_ratio_pct as proposal_current_ratio_pct,
        p.p_ineligible_next as proposal_p_ineligible_next,
        p.reasons as proposal_reasons
      from public.batch_items bi
      join public.decisions d
        on d.workspace_id = bi.workspace_id
       and d.id = bi.decision_id
      join public.proposals p
        on p.workspace_id = bi.workspace_id
       and p.id = bi.proposal_id
      where bi.workspace_id = p_workspace_id
        and bi.batch_id = v_batch.id
      order by p.id
      for update of p
    loop
      v_item_count := v_item_count + 1;
      v_dec_id_texts := array_append(v_dec_id_texts, v_item.decision_id::text);

      if v_item.proposal_status <> 'decided' then
        raise exception '[DESK_CONFLICT] Proposal % is no longer in decided status (status=%)',
          v_item.proposal_id, v_item.proposal_status
          using errcode = '55000';
      end if;
      if v_item.proposal_revision <> v_item.decision_revision then
        raise exception '[DESK_CONFLICT] Proposal % revision changed since decision', v_item.proposal_id
          using errcode = '55000';
      end if;
      if exists (
        select 1
        from public.decisions newer_d
        where newer_d.workspace_id = p_workspace_id
          and newer_d.proposal_id = v_item.proposal_id
          and newer_d.proposal_revision = v_item.proposal_revision
          and (newer_d.created_at, newer_d.id) > (v_item.decision_created_at, v_item.decision_id)
      ) then
        raise exception '[DESK_CONFLICT] Newer maker decision exists for proposal %', v_item.proposal_id
          using errcode = '55000';
      end if;
      -- Task 2 changes run_id on unchanged carry-over, preserving proposal revision.
      -- The frozen batch run remains provenance; changed evidence invalidates the batch.
      if v_item.proposal_base_policy_id <> v_batch.base_policy_id then
        raise exception '[DESK_CONFLICT] Proposal % evidence changed since batch creation', v_item.proposal_id
          using errcode = '55000';
      end if;
      if v_item.decision_ratio_pct > v_item.proposal_current_ratio_pct
         and not public.desk_has_complete_evidence(v_item.proposal_p_ineligible_next, v_item.proposal_reasons) then
        raise exception '[DESK_VALIDATION] Incomplete evidence blocks risk-increasing decisions for %', v_item.ticker
          using errcode = '22023';
      end if;
      if v_item.decision_ratio_pct > 0
         and public.desk_is_regulatory_ineligible(p_workspace_id, v_item.ticker, v_item.proposal_reasons, v_item.proposal_run_id) then
        raise exception '[DESK_VALIDATION] Official regulatory exclusion prohibits positive margin ratio for %', v_item.ticker
          using errcode = '22023';
      end if;
    end loop;

    if v_item_count = 0 then
      raise exception '[DESK_VALIDATION] Cannot submit an empty batch %', v_batch.id
        using errcode = '22023';
    end if;

    v_old_revision := v_batch.revision;

    update public.proposals p
    set status = 'submitted',
        updated_at = now()
    from public.batch_items bi
    where bi.workspace_id = p_workspace_id
      and bi.batch_id = v_batch.id
      and p.workspace_id = bi.workspace_id
      and p.id = bi.proposal_id;

    update public.batches
    set status = 'submitted',
        revision = v_batch.revision + 1,
        submitted_at = now(),
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_batch.id
    returning * into v_batch;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'batch',
        'entity_id', v_batch.id::text,
        'action', 'batch_submitted',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object('status', 'draft', 'revision', v_old_revision),
        'after_state', jsonb_build_object(
          'status', 'submitted',
          'revision', v_batch.revision,
          'base_policy_id', v_batch.base_policy_id::text,
          'run_id', v_batch.run_id::text,
          'decision_ids', to_jsonb(v_dec_id_texts)
        ),
        'reason', null,
        'request_id', v_request_id::text
      )
    );

    v_response := jsonb_build_object(
      'workspace_id', p_workspace_id::text,
      'kind', v_kind,
      'status_code', 200,
      'replayed', false,
      'entity_type', 'batch',
      'entity_id', v_batch.id::text,
      'entity', to_jsonb(v_batch),
      'policy_version', null,
      'job_id', null,
      'audit_event_ids', jsonb_build_array(v_event_id::text),
      'request_id', v_request_id::text
    );

    insert into public.desk_transition_idempotency (
      workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
    ) values (
      p_workspace_id, v_idempotency_key, v_kind, p_actor_id, v_payload_hash, v_response
    );

    return v_response;
  end if;

  -- ---------------------------------------------------------------------------
  -- 4. review_batch (checker approves or rejects a submitted batch atomically)
  -- ---------------------------------------------------------------------------
  if v_kind = 'review_batch' then
    if v_entity_id is null or v_expected_revision is null or v_expected_revision < 1 then
      raise exception '[DESK_VALIDATION] review_batch requires entity_id and expected_revision >= 1'
        using errcode = '22023';
    end if;

    v_action := nullif(btrim(coalesce(v_payload->>'action', '')), '');
    if v_action is null or v_action not in ('approve', 'reject') then
      raise exception '[DESK_VALIDATION] Review action must be approve or reject'
        using errcode = '22023';
    end if;

    v_reason := case
      when v_payload ? 'reason' and v_payload->'reason' <> 'null'::jsonb
        then nullif(btrim(v_payload->>'reason'), '')
      else null
    end;

    select *
    into v_batch
    from public.batches
    where workspace_id = p_workspace_id
      and id = v_entity_id
    for update;

    if not found then
      raise exception '[DESK_NOT_FOUND] Batch % not found in workspace %', v_entity_id, p_workspace_id
        using errcode = 'P0002';
    end if;

    -- Self-check prohibition (enforced even if a maker's role was later promoted to checker).
    if v_batch.maker_id = p_actor_id then
      raise exception '[DESK_FORBIDDEN] Maker cannot check their own batch %', v_batch.id
        using errcode = '42501';
    end if;

    if v_batch.revision <> v_expected_revision then
      raise exception '[DESK_CONFLICT] Stale batch revision: expected %, actual %', v_expected_revision, v_batch.revision
        using errcode = '55000';
    end if;

    if v_batch.status <> 'submitted' then
      raise exception '[DESK_CONFLICT] Only submitted batches can be reviewed (status=%)', v_batch.status
        using errcode = '55000';
    end if;

    if v_action = 'approve' then
      if v_ws.current_policy_id is null or v_batch.base_policy_id <> v_ws.current_policy_id then
        raise exception '[DESK_CONFLICT] Workspace current policy changed; refresh and re-review before approval'
          using errcode = '55000';
      end if;
      if exists (
        select 1
        from public.policy_versions
        where workspace_id = p_workspace_id
          and parent_id = v_batch.base_policy_id
      ) then
        raise exception '[DESK_CONFLICT] Base policy % already has a child policy version; refresh required',
          v_batch.base_policy_id
          using errcode = '55000';
      end if;
    end if;

    v_item_count := 0;
    for v_item in
      select
        bi.proposal_id,
        bi.decision_id,
        d.proposal_revision as decision_revision,
        d.ratio_pct as decision_ratio_pct,
        p.ticker,
        p.revision as proposal_revision,
        p.status as proposal_status,
        p.base_policy_id as proposal_base_policy_id,
        p.run_id as proposal_run_id,
        p.current_ratio_pct as proposal_current_ratio_pct,
        p.p_ineligible_next as proposal_p_ineligible_next,
        p.reasons as proposal_reasons
      from public.batch_items bi
      join public.decisions d
        on d.workspace_id = bi.workspace_id
       and d.id = bi.decision_id
      join public.proposals p
        on p.workspace_id = bi.workspace_id
       and p.id = bi.proposal_id
      where bi.workspace_id = p_workspace_id
        and bi.batch_id = v_batch.id
      order by p.id
      for update of p
    loop
      v_item_count := v_item_count + 1;

      if v_item.proposal_status <> 'submitted' then
        raise exception '[DESK_CONFLICT] Proposal % is no longer submitted (status=%)',
          v_item.proposal_id, v_item.proposal_status
          using errcode = '55000';
      end if;
      if v_item.proposal_revision <> v_item.decision_revision then
        raise exception '[DESK_CONFLICT] Proposal % revision no longer matches decision', v_item.proposal_id
          using errcode = '55000';
      end if;

      if v_action = 'approve' then
        if v_item.proposal_base_policy_id <> v_batch.base_policy_id then
          raise exception '[DESK_CONFLICT] Proposal % evidence changed since submission', v_item.proposal_id
            using errcode = '55000';
        end if;
        if v_item.decision_ratio_pct > v_item.proposal_current_ratio_pct
           and not public.desk_has_complete_evidence(v_item.proposal_p_ineligible_next, v_item.proposal_reasons) then
          raise exception '[DESK_VALIDATION] Incomplete evidence blocks risk-increasing decisions for %', v_item.ticker
            using errcode = '22023';
        end if;
        if v_item.decision_ratio_pct > 0
           and public.desk_is_regulatory_ineligible(p_workspace_id, v_item.ticker, v_item.proposal_reasons, v_item.proposal_run_id) then
          raise exception '[DESK_VALIDATION] Official regulatory exclusion prohibits positive margin ratio for %', v_item.ticker
            using errcode = '22023';
        end if;
      end if;
    end loop;

    if v_item_count = 0 then
      raise exception '[DESK_VALIDATION] Cannot review an empty batch %', v_batch.id
        using errcode = '22023';
    end if;

    v_old_revision := v_batch.revision;

    if v_action = 'reject' then
      update public.proposals p
      set status = 'rejected',
          updated_at = now()
      from public.batch_items bi
      where bi.workspace_id = p_workspace_id
        and bi.batch_id = v_batch.id
        and p.workspace_id = bi.workspace_id
        and p.id = bi.proposal_id;

      update public.batches
      set status = 'rejected',
          revision = v_batch.revision + 1,
          checker_id = p_actor_id,
          checker_reason = v_reason,
          reviewed_at = now(),
          updated_at = now()
      where workspace_id = p_workspace_id
        and id = v_batch.id
      returning * into v_batch;

      v_event_id := public.desk_append_audit(
        p_workspace_id,
        jsonb_build_object(
          'entity_type', 'batch',
          'entity_id', v_batch.id::text,
          'action', 'batch_rejected',
          'actor_id', p_actor_id::text,
          'actor_role', v_actor_role,
          'before_state', jsonb_build_object(
            'status', 'submitted',
            'revision', v_old_revision,
            'current_policy_id', v_ws.current_policy_id::text
          ),
          'after_state', jsonb_build_object(
            'status', 'rejected',
            'revision', v_batch.revision,
            'current_policy_id', v_ws.current_policy_id::text
          ),
          'reason', v_reason,
          'request_id', v_request_id::text
        )
      );

      v_response := jsonb_build_object(
        'workspace_id', p_workspace_id::text,
        'kind', v_kind,
        'status_code', 200,
        'replayed', false,
        'entity_type', 'batch',
        'entity_id', v_batch.id::text,
        'entity', to_jsonb(v_batch),
        'policy_version', null,
        'job_id', null,
        'audit_event_ids', jsonb_build_array(v_event_id::text),
        'request_id', v_request_id::text
      );

      insert into public.desk_transition_idempotency (
        workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
      ) values (
        p_workspace_id, v_idempotency_key, v_kind, p_actor_id, v_payload_hash, v_response
      );

      return v_response;
    end if;

    -- Approve path: insert immutable new policy snapshot, advance current_policy_id, enqueue call job, audit atomically.
    select coalesce(max(version), 0) + 1
    into v_next_version
    from public.policy_versions
    where workspace_id = p_workspace_id;

    select as_of
    into v_run_as_of
    from public.desk_runs
    where workspace_id = p_workspace_id
      and id = v_batch.run_id;

    insert into public.policy_versions (
      workspace_id,
      version,
      parent_id,
      batch_id,
      as_of,
      approved_by,
      source_kind
    ) values (
      p_workspace_id,
      v_next_version,
      v_batch.base_policy_id,
      v_batch.id,
      v_run_as_of,
      p_actor_id,
      'approved_batch'
    )
    returning * into v_new_policy;

    -- Copy full policy snapshot from base policy, applying approved batch decisions.
    insert into public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
    select
      p_workspace_id,
      v_new_policy.id,
      pi.exchange,
      pi.ticker,
      coalesce(bd.ratio_pct, pi.ratio_pct)
    from public.policy_items pi
    left join (
      select p.ticker, d.ratio_pct
      from public.batch_items bi
      join public.proposals p
        on p.workspace_id = bi.workspace_id
       and p.id = bi.proposal_id
      join public.decisions d
        on d.workspace_id = bi.workspace_id
       and d.id = bi.decision_id
      where bi.workspace_id = p_workspace_id
        and bi.batch_id = v_batch.id
    ) bd on bd.ticker = pi.ticker
    where pi.workspace_id = p_workspace_id
      and pi.policy_id = v_batch.base_policy_id;

    -- Insert any newly approved tickers absent from base policy items.
    insert into public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
    select
      p_workspace_id,
      v_new_policy.id,
      p.exchange,
      p.ticker,
      d.ratio_pct
    from public.batch_items bi
    join public.proposals p
      on p.workspace_id = bi.workspace_id
     and p.id = bi.proposal_id
    join public.decisions d
      on d.workspace_id = bi.workspace_id
     and d.id = bi.decision_id
    where bi.workspace_id = p_workspace_id
      and bi.batch_id = v_batch.id
      and not exists (
        select 1
        from public.policy_items existing
        where existing.workspace_id = p_workspace_id
          and existing.policy_id = v_new_policy.id
          and existing.ticker = p.ticker
      );

    -- Check the entire resulting snapshot, including unchanged base-policy holdings.
    if exists (
      select 1 from public.policy_items pi
      where pi.workspace_id = p_workspace_id and pi.policy_id = v_new_policy.id
        and pi.ratio_pct > 0
        and public.desk_is_regulatory_ineligible(p_workspace_id, pi.ticker, '[]'::jsonb, v_batch.run_id)
    ) then
      raise exception '[DESK_VALIDATION] Policy retains a positive regulatory exclusion; include its removal'
        using errcode = '22023';
    end if;

    update public.workspaces
    set current_policy_id = v_new_policy.id
    where id = p_workspace_id;

    update public.proposals p
    set status = 'approved',
        updated_at = now()
    from public.batch_items bi
    where bi.workspace_id = p_workspace_id
      and bi.batch_id = v_batch.id
      and p.workspace_id = bi.workspace_id
      and p.id = bi.proposal_id;

    update public.batches
    set status = 'approved',
        revision = v_batch.revision + 1,
        checker_id = p_actor_id,
        checker_reason = v_reason,
        reviewed_at = now(),
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_batch.id
    returning * into v_batch;

    -- Persist call recomputation job atomically before returning (outbox pattern).
    insert into public.desk_jobs (
      workspace_id,
      kind,
      input_hash,
      status,
      attempts,
      payload
    ) values (
      p_workspace_id,
      'recompute_calls',
      encode(sha256(convert_to(p_workspace_id::text || ':' || v_new_policy.id::text || ':' || v_run_as_of::text, 'UTF8')), 'hex'),
      'queued',
      0,
      jsonb_build_object(
        'policy_id', v_new_policy.id::text,
        'policy_version', v_new_policy.version,
        'batch_id', v_batch.id::text,
        'run_id', v_batch.run_id::text,
        'as_of', v_run_as_of::text
      )
    )
    returning id into v_job_id;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'batch',
        'entity_id', v_batch.id::text,
        'action', 'batch_approved',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'status', 'submitted',
          'revision', v_old_revision,
          'current_policy_id', v_batch.base_policy_id::text
        ),
        'after_state', jsonb_build_object(
          'status', 'approved',
          'revision', v_batch.revision,
          'policy_id', v_new_policy.id::text,
          'policy_version', v_new_policy.version,
          'job_id', v_job_id::text
        ),
        'reason', v_reason,
        'request_id', v_request_id::text
      )
    );

    v_response := jsonb_build_object(
      'workspace_id', p_workspace_id::text,
      'kind', v_kind,
      'status_code', 200,
      'replayed', false,
      'entity_type', 'batch',
      'entity_id', v_batch.id::text,
      'entity', to_jsonb(v_batch),
      'policy_version', to_jsonb(v_new_policy),
      'job_id', v_job_id::text,
      'audit_event_ids', jsonb_build_array(v_event_id::text),
      'request_id', v_request_id::text
    );

    insert into public.desk_transition_idempotency (
      workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
    ) values (
      p_workspace_id, v_idempotency_key, v_kind, p_actor_id, v_payload_hash, v_response
    );

    return v_response;
  end if;

  raise exception '[DESK_VALIDATION] Unhandled transition kind: %', v_kind
    using errcode = '22023';
end;
$$;


alter table public.desk_transition_idempotency owner to desk_owner;
alter table public.desk_transition_idempotency enable row level security;
revoke all on table public.desk_transition_idempotency from public, anon, authenticated, service_role;
do $$
begin
  if not exists (select 1 from pg_trigger where tgrelid='public.desk_transition_idempotency'::regclass
                 and tgname='trg_desk_immutable_update' and not tgisinternal) then
    create trigger trg_desk_immutable_update before update or delete on public.desk_transition_idempotency
      for each row execute function public.desk_reject_mutation();
  end if;
end;
$$;
alter function public.desk_is_regulatory_ineligible(uuid, text, jsonb, uuid) owner to desk_owner;
alter function public.desk_has_complete_evidence(numeric, jsonb) owner to desk_owner;
alter function public.desk_transition(uuid, uuid, jsonb, uuid) owner to desk_owner;
revoke all on function public.desk_is_regulatory_ineligible(uuid, text, jsonb, uuid) from public, anon, authenticated, service_role;
revoke all on function public.desk_has_complete_evidence(numeric, jsonb) from public, anon, authenticated, service_role;
revoke all on function public.desk_transition(uuid, uuid, jsonb, uuid) from public, anon, authenticated;
grant execute on function public.desk_transition(uuid, uuid, jsonb, uuid) to service_role;

-- Read one precomputed page under the same workspace lock used by approval.
-- JSON account rows never travel to Render in full.
create or replace function public.desk_read_calls(
  p_workspace_id uuid, p_as_of date default null,
  p_cursor jsonb default null, p_limit integer default 100
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_ws public.workspaces%rowtype;
  v_snap public.call_snapshots%rowtype;
  v_policy public.policy_versions%rowtype;
  v_job public.desk_jobs%rowtype;
  v_offset integer := 0;
  v_total integer;
  v_rows jsonb;
  v_meta jsonb;
begin
  if p_limit is null or p_limit < 1 or p_limit > 200 then
    raise exception '[DESK_VALIDATION] Page limit must be within 1..200' using errcode='22023';
  end if;
  select * into v_ws from public.workspaces where id=p_workspace_id for share;
  if not found then
    raise exception '[DESK_NOT_FOUND] Workspace not found' using errcode='P0002';
  end if;
  if v_ws.kind <> 'demo' then
    raise exception '[DESK_FORBIDDEN] Only demo workspace reads are public' using errcode='42501';
  end if;
  select * into v_policy from public.policy_versions
    where workspace_id=p_workspace_id and id=v_ws.current_policy_id;
  v_meta := jsonb_build_object(
    'workspace_id', p_workspace_id, 'policy_id', v_ws.current_policy_id,
    'policy_version', v_policy.version, 'policy_source_kind', v_policy.source_kind,
    'limit', p_limit, 'synthetic', true, 'ltv_basis', 'approved_collateral');
  select * into v_snap from public.call_snapshots
    where workspace_id=p_workspace_id and policy_id=v_ws.current_policy_id
      and (p_as_of is null or as_of=p_as_of)
    order by as_of desc, created_at desc, id asc limit 1;
  if not found then
    if p_cursor is not null then
      raise exception '[DESK_CONFLICT] Call snapshot changed; restart pagination' using errcode='55000';
    end if;
    select * into v_job from public.desk_jobs
      where workspace_id=p_workspace_id and kind='recompute_calls'
        and payload->>'policy_id'=v_ws.current_policy_id::text
      order by created_at desc, id limit 1;
    return v_meta || jsonb_build_object('status','recomputing', 'items','[]'::jsonb,
      'as_of',p_as_of, 'total_rows',0, 'next_cursor',null,
      'job_id',v_job.id, 'job_status',v_job.status);
  end if;
  if p_cursor is not null then
    if jsonb_typeof(p_cursor) <> 'object' or not (p_cursor ? 'snapshot_id' and p_cursor ? 'offset')
       or jsonb_typeof(p_cursor->'offset') <> 'number' or (p_cursor->>'offset') !~ '^[0-9]+$' then
      raise exception '[DESK_VALIDATION] Invalid call cursor' using errcode='22023';
    end if;
    begin
      v_offset := (p_cursor->>'offset')::integer;
    exception when numeric_value_out_of_range then
      raise exception '[DESK_VALIDATION] Invalid call offset' using errcode='22023';
    end;
    if p_cursor->>'snapshot_id' is distinct from v_snap.id::text then
      raise exception '[DESK_CONFLICT] Call snapshot changed; restart pagination' using errcode='55000';
    end if;
  end if;
  v_total := jsonb_array_length(v_snap.rows);
  select coalesce(jsonb_agg(elem order by ord), '[]'::jsonb) into v_rows from (
    select elem, ord from jsonb_array_elements(v_snap.rows) with ordinality as r(elem,ord)
      where ord > v_offset order by ord limit p_limit
  ) page;
  return v_meta || jsonb_build_object('status','ready', 'as_of',v_snap.as_of,
    'snapshot_id',v_snap.id, 'book_id',v_snap.book_id, 'run_id',v_snap.run_id,
    'data_mode',v_snap.data_mode, 'items',v_rows, 'total_rows',v_total,
    'next_cursor',case when v_offset::bigint+p_limit < v_total then
      jsonb_build_object('snapshot_id',v_snap.id, 'offset',v_offset::bigint+p_limit) else null end);
end;
$$;
alter function public.desk_read_calls(uuid, date, jsonb, integer) owner to desk_owner;
revoke all on function public.desk_read_calls(uuid, date, jsonb, integer) from public, anon, authenticated;
grant execute on function public.desk_read_calls(uuid, date, jsonb, integer) to service_role;

-- Baselines are system calculations, never checker approvals.
create or replace function public.desk_audit_bootstrap()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  if new.source_kind = 'bootstrap' then
    if new.approved_by is not null or new.batch_id is not null then
      raise exception '[DESK_VALIDATION] Bootstrap cannot carry human approval' using errcode='22023';
    end if;
    perform public.desk_append_audit(new.workspace_id, jsonb_build_object(
      'entity_type','policy', 'entity_id',new.id, 'action','policy_bootstrapped',
      'actor_id','00000000-0000-0000-0000-000000000001', 'actor_role','system',
      'before_state',null, 'after_state',jsonb_build_object('source_kind','bootstrap',
        'policy_id',new.id, 'version',new.version, 'as_of',new.as_of),
      'reason','Tier-rule calculation baseline; not human approval',
      'request_id',pg_catalog.gen_random_uuid()));
  end if;
  return new;
end;
$$;
alter function public.desk_audit_bootstrap() owner to desk_owner;
revoke all on function public.desk_audit_bootstrap() from public, anon, authenticated, service_role;
do $$
begin
  if not exists (select 1 from pg_trigger where tgrelid='public.policy_versions'::regclass
                 and tgname='trg_desk_audit_bootstrap' and not tgisinternal) then
    create trigger trg_desk_audit_bootstrap after insert on public.policy_versions
      for each row execute function public.desk_audit_bootstrap();
  end if;
end;
$$;

commit;

-- Task 5: apply after 20261214_desk_transitions.sql. Idempotent, no live execution.
begin;

-- Allow an immutable historical-labelled artifact (manifest.historical_policy = true)
-- to coexist with the retained artifact built when the policy was current, without ever
-- rewriting retained export_artifacts bytes.
drop index if exists public.uq_export_artifacts_key;
create unique index uq_export_artifacts_key
  on public.export_artifacts (
    workspace_id,
    package_kind,
    coalesce(batch_id, '00000000-0000-0000-0000-000000000000'::uuid),
    policy_id,
    call_snapshot_id,
    schema_version,
    coalesce((manifest->'historical_policy') = 'true'::jsonb, false)
  );

create or replace function public.desk_register_export(
  p_workspace_id uuid,
  p_actor_id uuid,
  p_batch_id uuid,
  p_call_snapshot_id uuid,
  p_idempotency_key uuid
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_system_actor_id   constant uuid := '00000000-0000-0000-0000-000000000001'::uuid;
  v_schema_version    constant text := 'desk-export/1';
  v_request_id        uuid := pg_catalog.gen_random_uuid();
  v_ws                public.workspaces%rowtype;
  v_active_demo_id    uuid;
  v_actor_role        text;
  v_expected_kind     text;
  v_export            public.exports%rowtype;
  v_artifact          public.export_artifacts%rowtype;
  v_policy            public.policy_versions%rowtype;
  v_snap              public.call_snapshots%rowtype;
  v_batch             public.batches%rowtype;
  v_audit_event_id    uuid := null;
  v_audit_actor_role  text := null;
  v_audit_after_state jsonb := null;
  v_has_audit_ev      boolean := false;
  v_historical_policy boolean := false;
  v_old_batch_status  text;
  v_event_id          uuid;
  v_files_list        jsonb;
begin
  if p_workspace_id is null or p_actor_id is null or p_call_snapshot_id is null or p_idempotency_key is null then
    raise exception '[DESK_VALIDATION] desk_register_export requires workspace_id, actor_id, call_snapshot_id, and idempotency_key'
      using errcode = '22023';
  end if;

  if p_actor_id = v_system_actor_id then
    raise exception '[DESK_FORBIDDEN] System actor cannot be impersonated on export endpoints'
      using errcode = '42501';
  end if;

  -- Serialize export registration with workflow transitions on the workspace row.
  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown workspace_id: %', p_workspace_id
      using errcode = 'P0002';
  end if;

  if v_ws.kind = 'system' then
    raise exception '[DESK_FORBIDDEN] System workspace is not accessible through public desk exports'
      using errcode = '42501';
  end if;

  if v_ws.retired_at is not null then
    select id
    into v_active_demo_id
    from public.workspaces
    where kind = 'demo'
      and retired_at is null
    order by generation desc, id asc
    limit 1;

    raise exception '[DESK_CONFLICT] Workspace % is retired and read-only', p_workspace_id
      using errcode = '55000',
            hint = case
              when v_active_demo_id is not null then 'active_workspace_id=' || v_active_demo_id::text
              else ''
            end;
  end if;

  v_expected_kind := case when p_batch_id is not null then 'approved_batch' else 'call_only' end;

  -- Enforce actor role strictly from workspace_members.
  select wm.role
  into v_actor_role
  from public.workspace_members wm
  where wm.workspace_id = p_workspace_id
    and wm.user_id = p_actor_id;

  if p_batch_id is not null then
    if not found or v_actor_role not in ('maker', 'checker') then
      raise exception '[DESK_FORBIDDEN] Approved batch export requires an authenticated maker or checker'
        using errcode = '42501';
    end if;
  else
    if not found or v_actor_role not in ('maker', 'checker') then
      v_actor_role := 'visitor';
    end if;
  end if;

  -- Idempotency check before mutating state: exact retry returns 200 without duplicating audit rows.
  select *
  into v_export
  from public.exports
  where workspace_id = p_workspace_id
    and idempotency_key = p_idempotency_key;

  if found then
    select *
    into v_artifact
    from public.export_artifacts
    where workspace_id = p_workspace_id
      and id = v_export.artifact_id;

    if not found
       or v_artifact.package_kind <> v_expected_kind
       or v_artifact.batch_id is distinct from p_batch_id
       or v_artifact.call_snapshot_id <> p_call_snapshot_id
       or v_export.actor_id <> p_actor_id then
      raise exception '[DESK_CONFLICT] Idempotency key % was already used for a different export request',
        p_idempotency_key
        using errcode = '55000';
    end if;

    select *
    into v_policy
    from public.policy_versions
    where workspace_id = p_workspace_id
      and id = v_artifact.policy_id;

    select event_id, actor_role, after_state
    into v_audit_event_id, v_audit_actor_role, v_audit_after_state
    from public.audit_log
    where workspace_id = p_workspace_id
      and entity_type = 'export'
      and entity_id = v_export.id
    order by created_at asc, event_id asc
    limit 1;
    v_has_audit_ev := found;

    select coalesce(jsonb_agg(fname order by fname), '[]'::jsonb)
    into v_files_list
    from (
      select elem->>'filename' as fname
      from jsonb_array_elements(coalesce(v_artifact.manifest->'files', '[]'::jsonb)) as t(elem)
      union
      select 'manifest.json' as fname
    ) f;

    return jsonb_build_object(
      'export_id', v_export.id::text,
      'artifact_id', v_artifact.id::text,
      'workspace_id', p_workspace_id::text,
      'package_kind', v_artifact.package_kind,
      'batch_id', case when v_artifact.batch_id is not null then v_artifact.batch_id::text else null end,
      'policy_id', v_artifact.policy_id::text,
      'policy_version', v_policy.version,
      'call_snapshot_id', v_artifact.call_snapshot_id::text,
      'as_of', coalesce(v_artifact.manifest->>'as_of', v_policy.as_of::text),
      'schema_version', v_artifact.schema_version,
      'historical_policy', case
        when v_audit_after_state is not null and v_audit_after_state ? 'historical_policy'
          then coalesce((v_audit_after_state->>'historical_policy')::boolean, false)
        else (v_ws.current_policy_id is distinct from v_artifact.policy_id)
      end,
      'current_policy_id', case when v_ws.current_policy_id is not null then v_ws.current_policy_id::text else null end,
      'actor_id', v_export.actor_id::text,
      'actor_role', coalesce(v_audit_actor_role, v_actor_role),
      'idempotency_key', v_export.idempotency_key::text,
      'replayed', true,
      'status_code', 200,
      'files', v_files_list,
      'manifest', v_artifact.manifest,
      'audit_event_ids', case
        when v_has_audit_ev and v_audit_event_id is not null
          then jsonb_build_array(v_audit_event_id::text)
        else '[]'::jsonb
      end,
      'created_at', v_export.created_at
    );
  end if;

  -- Load target call snapshot.
  select *
  into v_snap
  from public.call_snapshots
  where workspace_id = p_workspace_id
    and id = p_call_snapshot_id;

  if not found then
    raise exception '[DESK_NOT_FOUND] Call snapshot % not found in workspace %', p_call_snapshot_id, p_workspace_id
      using errcode = 'P0002';
  end if;

  -- ---------------------------------------------------------------------------
  -- Branch A: approved_batch export (checker-approved policy + matching calls)
  -- ---------------------------------------------------------------------------
  if p_batch_id is not null then
    select *
    into v_batch
    from public.batches
    where workspace_id = p_workspace_id
      and id = p_batch_id
    for update;

    if not found then
      if exists (
        select 1
        from public.policy_versions
        where workspace_id = p_workspace_id
          and id = p_batch_id
          and source_kind = 'bootstrap'
      ) then
        raise exception '[DESK_CONFLICT] Bootstrap baseline policy % cannot be exported as an approved batch',
          p_batch_id
          using errcode = '55000';
      end if;
      raise exception '[DESK_NOT_FOUND] Batch % not found in workspace %', p_batch_id, p_workspace_id
        using errcode = 'P0002';
    end if;

    if v_batch.status not in ('approved', 'exported') then
      raise exception '[DESK_CONFLICT] Batch % in status % cannot be exported; checker approval is required',
        v_batch.id, v_batch.status
        using errcode = '55000';
    end if;

    if v_batch.checker_id is null or v_batch.checker_id = v_batch.maker_id then
      raise exception '[DESK_CONFLICT] Batch % lacks valid independent checker approval', v_batch.id
        using errcode = '55000';
    end if;

    select *
    into v_policy
    from public.policy_versions
    where workspace_id = p_workspace_id
      and batch_id = v_batch.id;

    if not found or v_policy.source_kind <> 'approved_batch' then
      raise exception '[DESK_CONFLICT] Batch % does not have an approved_batch policy snapshot', v_batch.id
        using errcode = '55000';
    end if;

    if v_snap.policy_id <> v_policy.id then
      raise exception '[DESK_CONFLICT] Call snapshot % belongs to policy %, expected approved policy %',
        v_snap.id, v_snap.policy_id, v_policy.id
        using errcode = '55000';
    end if;

    if v_snap.as_of <> v_policy.as_of then
      raise exception '[DESK_CONFLICT] Call snapshot % as_of (%) does not match policy as_of (%)',
        v_snap.id, v_snap.as_of, v_policy.as_of
        using errcode = '55000';
    end if;

    -- Recheck current regulatory evidence across the full policy snapshot before allowing new export.
    if exists (
      select 1
      from public.policy_items pi
      where pi.workspace_id = p_workspace_id
        and pi.policy_id = v_policy.id
        and pi.ratio_pct > 0
        and (
          public.desk_is_regulatory_ineligible(
            p_workspace_id,
            pi.ticker,
            '[]'::jsonb,
            v_snap.run_id
          )
          or public.desk_is_regulatory_ineligible(
            p_workspace_id,
            pi.ticker,
            '[]'::jsonb,
            v_batch.run_id
          )
        )
    ) then
      raise exception '[DESK_CONFLICT] Official regulatory exclusion blocks new export of policy % because an ineligible ticker carries a positive ratio',
        v_policy.id
        using errcode = '55000';
    end if;

    v_historical_policy := (v_ws.current_policy_id is distinct from v_policy.id);

    select *
    into v_artifact
    from public.export_artifacts
    where workspace_id = p_workspace_id
      and package_kind = 'approved_batch'
      and batch_id = v_batch.id
      and policy_id = v_policy.id
      and call_snapshot_id = v_snap.id
      and schema_version = v_schema_version
      and coalesce((manifest->'historical_policy') = 'true'::jsonb, false) = v_historical_policy;

    if not found then
      if v_historical_policy then
        raise exception '[DESK_CONFLICT] Historical export artifact (historical_policy=true) is not yet available for batch % and call snapshot %',
          v_batch.id, v_snap.id
          using errcode = '55000';
      end if;
      raise exception '[DESK_CONFLICT] Prebuilt export artifact is not yet available for batch % and call snapshot %',
        v_batch.id, v_snap.id
        using errcode = '55000';
    end if;
  else
    -- -------------------------------------------------------------------------
    -- Branch B: call_only operational export (latest approved policy; no batch gate)
    -- -------------------------------------------------------------------------
    if v_ws.current_policy_id is null or v_snap.policy_id <> v_ws.current_policy_id then
      raise exception '[DESK_CONFLICT] Call-only export requires a call snapshot matching workspace current policy %',
        v_ws.current_policy_id
        using errcode = '55000';
    end if;

    select *
    into v_policy
    from public.policy_versions
    where workspace_id = p_workspace_id
      and id = v_snap.policy_id;

    if not found then
      raise exception '[DESK_NOT_FOUND] Policy version % not found in workspace %', v_snap.policy_id, p_workspace_id
        using errcode = 'P0002';
    end if;

    select *
    into v_artifact
    from public.export_artifacts
    where workspace_id = p_workspace_id
      and package_kind = 'call_only'
      and batch_id is null
      and policy_id = v_policy.id
      and call_snapshot_id = v_snap.id
      and schema_version = v_schema_version
      and coalesce((manifest->'historical_policy') = 'true'::jsonb, false) = false;

    if not found then
      raise exception '[DESK_CONFLICT] Prebuilt call-only export artifact is not yet available for snapshot %',
        v_snap.id
        using errcode = '55000';
    end if;
  end if;

  -- Verify immutable artifact manifest structure, ID bindings, and historical_policy label.
  if v_artifact.manifest is null
     or jsonb_typeof(v_artifact.manifest) <> 'object'
     or v_artifact.manifest->>'schema_version' is distinct from v_schema_version
     or v_artifact.manifest->>'package_kind' is distinct from v_expected_kind
     or v_artifact.manifest->>'workspace_id' is distinct from p_workspace_id::text
     or v_artifact.manifest->>'policy_id' is distinct from v_policy.id::text
     or v_artifact.manifest->>'call_snapshot_id' is distinct from v_snap.id::text
     or (v_artifact.manifest->'historical_policy') is distinct from to_jsonb(v_historical_policy)
     or (p_batch_id is not null and v_artifact.manifest->>'batch_id' is distinct from p_batch_id::text)
     or (p_batch_id is null and v_artifact.manifest->>'batch_id' is not null)
     or jsonb_typeof(v_artifact.manifest->'files') <> 'array'
     or jsonb_array_length(v_artifact.manifest->'files') = 0
     or exists (
       select 1
       from jsonb_array_elements(v_artifact.manifest->'files') as mf(elem)
       where jsonb_typeof(elem) <> 'object'
          or coalesce(elem->>'filename', '') = ''
          or elem->>'filename' = 'manifest.json'
          or coalesce(elem->>'sha256', '') !~ '^[0-9a-f]{64}$'
     ) then
    raise exception '[DESK_CONFLICT] Export artifact % manifest is invalid or mismatched', v_artifact.id
      using errcode = '55000';
  end if;

  -- Register immutable export atomically.
  insert into public.exports (
    workspace_id,
    artifact_id,
    actor_id,
    idempotency_key
  ) values (
    p_workspace_id,
    v_artifact.id,
    p_actor_id,
    p_idempotency_key
  )
  returning * into v_export;

  if p_batch_id is not null then
    v_old_batch_status := v_batch.status;
    if v_batch.status = 'approved' then
      -- Mark batch exported while retaining checker_id, checker_reason, reviewed_at, and submitted_at.
      update public.batches
      set status = 'exported',
          revision = v_batch.revision + 1,
          exported_at = coalesce(exported_at, now()),
          updated_at = now()
      where workspace_id = p_workspace_id
        and id = v_batch.id
      returning * into v_batch;

      update public.proposals p
      set status = 'exported',
          updated_at = now()
      from public.batch_items bi
      where bi.workspace_id = p_workspace_id
        and bi.batch_id = v_batch.id
        and p.workspace_id = bi.workspace_id
        and p.id = bi.proposal_id
        and p.status = 'approved';
    end if;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'export',
        'entity_id', v_export.id::text,
        'action', 'batch_exported',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'batch_id', v_batch.id::text,
          'batch_status', v_old_batch_status,
          'policy_id', v_policy.id::text,
          'call_snapshot_id', v_snap.id::text
        ),
        'after_state', jsonb_build_object(
          'export_id', v_export.id::text,
          'artifact_id', v_artifact.id::text,
          'package_kind', 'approved_batch',
          'batch_id', v_batch.id::text,
          'batch_status', v_batch.status,
          'policy_id', v_policy.id::text,
          'policy_version', v_policy.version,
          'call_snapshot_id', v_snap.id::text,
          'schema_version', v_artifact.schema_version,
          'historical_policy', v_historical_policy,
          'idempotency_key', p_idempotency_key::text
        ),
        'reason', case
          when v_historical_policy then 'historical approved batch export'
          else 'approved batch export'
        end,
        'request_id', v_request_id::text
      )
    );
  else
    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'export',
        'entity_id', v_export.id::text,
        'action', 'calls_exported',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', null,
        'after_state', jsonb_build_object(
          'export_id', v_export.id::text,
          'artifact_id', v_artifact.id::text,
          'package_kind', 'call_only',
          'policy_id', v_policy.id::text,
          'policy_version', v_policy.version,
          'policy_source_kind', v_policy.source_kind,
          'call_snapshot_id', v_snap.id::text,
          'schema_version', v_artifact.schema_version,
          'historical_policy', false,
          'idempotency_key', p_idempotency_key::text
        ),
        'reason', 'operational call list export',
        'request_id', v_request_id::text
      )
    );
  end if;

  select coalesce(jsonb_agg(fname order by fname), '[]'::jsonb)
  into v_files_list
  from (
    select elem->>'filename' as fname
    from jsonb_array_elements(coalesce(v_artifact.manifest->'files', '[]'::jsonb)) as t(elem)
    union
    select 'manifest.json' as fname
  ) f;

  return jsonb_build_object(
    'export_id', v_export.id::text,
    'artifact_id', v_artifact.id::text,
    'workspace_id', p_workspace_id::text,
    'package_kind', v_artifact.package_kind,
    'batch_id', case when v_artifact.batch_id is not null then v_artifact.batch_id::text else null end,
    'policy_id', v_policy.id::text,
    'policy_version', v_policy.version,
    'call_snapshot_id', v_snap.id::text,
    'as_of', v_snap.as_of::text,
    'schema_version', v_artifact.schema_version,
    'historical_policy', v_historical_policy,
    'current_policy_id', case when v_ws.current_policy_id is not null then v_ws.current_policy_id::text else null end,
    'actor_id', p_actor_id::text,
    'actor_role', v_actor_role,
    'idempotency_key', p_idempotency_key::text,
    'replayed', false,
    'status_code', 201,
    'files', v_files_list,
    'manifest', v_artifact.manifest,
    'audit_event_ids', jsonb_build_array(v_event_id::text),
    'created_at', v_export.created_at
  );
end;
$$;

alter function public.desk_register_export(uuid, uuid, uuid, uuid, uuid) owner to desk_owner;
revoke all on function public.desk_register_export(uuid, uuid, uuid, uuid, uuid) from public, anon, authenticated;
grant execute on function public.desk_register_export(uuid, uuid, uuid, uuid, uuid) to service_role;

commit;
