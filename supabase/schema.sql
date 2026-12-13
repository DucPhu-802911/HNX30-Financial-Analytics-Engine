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

revoke all on function public.desk_reject_mutation() from public, anon, authenticated, service_role;
revoke all on function public.desk_ensure_audit_partition(uuid) from public, anon, authenticated, service_role;
revoke all on function public.desk_create_workspace_audit_partition() from public, anon, authenticated, service_role;
revoke all on function public.desk_append_audit(uuid, jsonb) from public, anon, authenticated, service_role;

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
