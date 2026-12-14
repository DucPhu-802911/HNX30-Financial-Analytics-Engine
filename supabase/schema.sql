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

-- Task 6: Unattended publishing, job queue claiming, Postgres rate limits, and nightly demo sandbox lifecycle.
-- Apply after 20261215_desk_exports.sql. Idempotent, no live execution.
begin;

-- Dedicated least-privilege maintenance role for nightly demo rotation and 7-day purge.
-- Created NOLOGIN in migrations; ops binds the dedicated maintenance DB login to this role.
do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'desk_maintenance') then
    create role desk_maintenance nologin;
  end if;
end
$$;

grant usage on schema public to desk_maintenance;

-- -----------------------------------------------------------------------------
-- 1. Postgres-persisted rate-limit & dispatch quota counters (survives restarts)
-- -----------------------------------------------------------------------------
create table if not exists public.desk_rate_limits (
  workspace_id  uuid        not null references public.workspaces (id),
  bucket_kind   text        not null check (bucket_kind in (
    'user_mutation_minute',
    'workspace_dispatch_day',
    'workspace_dispatch_cooldown'
  )),
  subject_id    text        not null check (length(btrim(subject_id)) > 0),
  window_start  timestamptz not null,
  hit_count     integer     not null default 0 check (hit_count >= 0),
  last_event_at timestamptz not null default now(),
  primary key (workspace_id, bucket_kind, subject_id, window_start)
);

alter table public.desk_rate_limits owner to desk_owner;
alter table public.desk_rate_limits enable row level security;
revoke all on table public.desk_rate_limits from public, anon, authenticated, service_role, desk_maintenance;

-- -----------------------------------------------------------------------------
-- 1b. Call snapshot calculation parameters & clone provenance (idempotent)
-- -----------------------------------------------------------------------------
alter table public.call_snapshots
  add column if not exists ltv_basis text not null default 'approved_collateral'
    check (length(btrim(ltv_basis)) > 0),
  add column if not exists stress_sessions integer not null default 1
    check (stress_sessions >= 1),
  add column if not exists source_content_hash text
    check (source_content_hash is null or length(btrim(source_content_hash)) > 0);

-- -----------------------------------------------------------------------------
-- 1c. Canonical JSON & CallSnapshot content_hash helpers (owner-only internal)
-- -----------------------------------------------------------------------------
create or replace function public.desk_canonical_json_text(p_text text)
returns text
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_out  text := '"';
  v_len  integer;
  v_i    integer;
  v_ch   text;
  v_cp   integer;
  v_high integer;
  v_low  integer;
  v_esc  text;
begin
  if p_text is null then
    return 'null';
  end if;
  -- Pure ASCII strings serialize identically in pg_catalog.to_json and Python json.dumps.
  if pg_catalog.octet_length(p_text) = pg_catalog.char_length(p_text) then
    return pg_catalog.to_json(p_text)::text;
  end if;
  -- Non-ASCII strings: escape codepoints > 127 as lowercase \uXXXX (or UTF-16 surrogate pair)
  -- to match Python json.dumps(..., ensure_ascii=True).
  v_len := pg_catalog.char_length(p_text);
  for v_i in 1..v_len loop
    v_ch := pg_catalog.substr(p_text, v_i, 1);
    v_cp := pg_catalog.ascii(v_ch);
    if v_cp <= 127 then
      v_esc := pg_catalog.to_json(v_ch)::text;
      v_out := v_out || pg_catalog.substr(v_esc, 2, pg_catalog.char_length(v_esc) - 2);
    elsif v_cp <= 65535 then
      v_out := v_out || '\u' || pg_catalog.lpad(pg_catalog.to_hex(v_cp), 4, '0');
    else
      v_cp := v_cp - 65536;
      v_high := 55296 + (v_cp >> 10);
      v_low := 56320 + (v_cp & 1023);
      v_out := v_out
        || '\u' || pg_catalog.lpad(pg_catalog.to_hex(v_high), 4, '0')
        || '\u' || pg_catalog.lpad(pg_catalog.to_hex(v_low), 4, '0');
    end if;
  end loop;
  return v_out || '"';
end;
$$;

create or replace function public.desk_canonical_json_float(p_val jsonb)
returns text
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_num       numeric;
  v_neg       boolean := false;
  v_mant      numeric;
  v_scale_div numeric;
  v_exp       integer := 0;
  v_txt       text;
  v_exps      text;
begin
  if p_val is null or jsonb_typeof(p_val) = 'null' then
    return 'null';
  end if;
  v_num := (p_val #>> '{}')::numeric;
  if v_num = 0 then
    return '0.0';
  end if;
  if v_num < 0 then
    v_neg := true;
    v_num := abs(v_num);
  end if;

  if v_num < 0.0001::numeric then
    v_mant := v_num;
    while v_mant < 1::numeric loop
      v_mant := v_mant * 10::numeric;
      v_exp := v_exp + 1;
    end loop;
    v_txt := v_mant::text;
    if strpos(v_txt, '.') > 0 then
      v_txt := rtrim(rtrim(v_txt, '0'), '.');
    end if;
    v_exps := case when v_exp < 10 then '0' || v_exp::text else v_exp::text end;
    v_txt := v_txt || 'e-' || v_exps;
  elsif v_num >= 10000000000000000::numeric then
    v_exp := 16;
    v_scale_div := 10000000000000000::numeric;
    while v_num >= v_scale_div * 10::numeric loop
      v_scale_div := v_scale_div * 10::numeric;
      v_exp := v_exp + 1;
    end loop;
    v_mant := v_num / v_scale_div;
    v_txt := v_mant::text;
    if strpos(v_txt, '.') > 0 then
      v_txt := rtrim(rtrim(v_txt, '0'), '.');
    end if;
    v_exps := case when v_exp < 10 then '0' || v_exp::text else v_exp::text end;
    v_txt := v_txt || 'e+' || v_exps;
  else
    v_txt := v_num::text;
    if strpos(v_txt, '.') > 0 then
      v_txt := rtrim(v_txt, '0');
      if right(v_txt, 1) = '.' then
        v_txt := v_txt || '0';
      end if;
    else
      v_txt := v_txt || '.0';
    end if;
  end if;

  if v_neg then
    return '-' || v_txt;
  end if;
  return v_txt;
end;
$$;

create or replace function public.desk_call_snapshot_content_hash(
  p_workspace_id uuid,
  p_as_of date,
  p_policy_id uuid,
  p_policy_version integer,
  p_ltv_basis text,
  p_stress_sessions integer,
  p_data_mode text,
  p_rows jsonb
)
returns text
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_rows_json text;
  v_payload   text;
begin
  if p_workspace_id is null or p_as_of is null or p_policy_id is null
     or p_policy_version is null or p_policy_version < 1
     or p_ltv_basis is null or length(btrim(p_ltv_basis)) = 0
     or p_stress_sessions is null or p_stress_sessions < 1
     or p_data_mode is null or length(btrim(p_data_mode)) = 0
     or p_rows is null or jsonb_typeof(p_rows) <> 'array' then
    raise exception '[DESK_VALIDATION] Invalid arguments for desk_call_snapshot_content_hash'
      using errcode = '22023';
  end if;

  select coalesce(
    '[' || string_agg(
      '{'
      || '"account_id":' || public.desk_canonical_json_text(elem->>'account_id')
      || ',"approved_collateral_now_vnd":' || ((elem->>'approved_collateral_now_vnd')::bigint)::text
      || ',"approved_collateral_stress_vnd":' || ((elem->>'approved_collateral_stress_vnd')::bigint)::text
      || ',"data_quality":' || public.desk_canonical_json_text(elem->>'data_quality')
      || ',"loan_vnd":' || ((elem->>'loan_vnd')::bigint)::text
      || ',"ltv_now":' || public.desk_canonical_json_float(elem->'ltv_now')
      || ',"ltv_stress":' || public.desk_canonical_json_float(elem->'ltv_stress')
      || ',"market_collateral_now_vnd":' || ((elem->>'market_collateral_now_vnd')::bigint)::text
      || ',"market_ltv_now":' || public.desk_canonical_json_float(elem->'market_ltv_now')
      || ',"market_ltv_stress":' || public.desk_canonical_json_float(elem->'market_ltv_stress')
      || ',"missing_tickers":' || coalesce(
           (
             select '[' || coalesce(
               string_agg(public.desk_canonical_json_text(mt_elem #>> '{}'), ',' order by mt_ord),
               ''
             ) || ']'
             from jsonb_array_elements(
               case
                 when jsonb_typeof(elem->'missing_tickers') = 'array' then elem->'missing_tickers'
                 else '[]'::jsonb
               end
             ) with ordinality as mt(mt_elem, mt_ord)
           ),
           '[]'
         )
      || ',"newly_crossing":' || case when (elem->>'newly_crossing')::boolean then 'true' else 'false' end
      || ',"shortfall_vnd":' || ((elem->>'shortfall_vnd')::bigint)::text
      || ',"status_now":' || public.desk_canonical_json_text(elem->>'status_now')
      || ',"status_stress":' || public.desk_canonical_json_text(elem->>'status_stress')
      || ',"zero_capacity":' || case when (elem->>'zero_capacity')::boolean then 'true' else 'false' end
      || '}',
      ',' order by ord
    ) || ']',
    '[]'
  )
  into v_rows_json
  from jsonb_array_elements(p_rows) with ordinality as t(elem, ord);

  v_payload := '{'
    || '"as_of":' || public.desk_canonical_json_text(p_as_of::text)
    || ',"data_mode":' || public.desk_canonical_json_text(p_data_mode)
    || ',"ltv_basis":' || public.desk_canonical_json_text(p_ltv_basis)
    || ',"policy_id":' || public.desk_canonical_json_text(p_policy_id::text)
    || ',"policy_version":' || p_policy_version::text
    || ',"rows":' || v_rows_json
    || ',"stress_sessions":' || p_stress_sessions::text
    || ',"workspace_id":' || public.desk_canonical_json_text(p_workspace_id::text)
    || '}';

  return encode(sha256(convert_to(v_payload, 'UTF8')), 'hex');
end;
$$;

-- -----------------------------------------------------------------------------
-- 2. Narrow owner-only idempotency cleanup guard (never weakens audit_log)
-- -----------------------------------------------------------------------------
create or replace function public.desk_reject_idempotency_mutation()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  if tg_op = 'UPDATE' then
    raise exception 'Immutable desk record: % on %.% is prohibited',
      tg_op, tg_table_schema, tg_table_name
      using errcode = '55000';
  end if;

  -- Whole-workspace retention purge of an expired retired demo workspace may delete
  -- its idempotency rows ONLY as desk_owner AFTER the workspace's audit partition is dropped.
  if tg_op = 'DELETE' then
    if current_user = 'desk_owner'
       and exists (
         select 1
         from public.workspaces w
         where w.id = old.workspace_id
           and w.kind = 'demo'
           and w.retired_at is not null
       )
       and to_regclass(format('public.%I', 'audit_log_ws_' || replace(old.workspace_id::text, '-', ''))) is null then
      return old;
    end if;
    raise exception 'Immutable desk record: % on %.% is prohibited',
      tg_op, tg_table_schema, tg_table_name
      using errcode = '55000';
  end if;

  return old;
end;
$$;

alter function public.desk_reject_idempotency_mutation() owner to desk_owner;
revoke all on function public.desk_reject_idempotency_mutation() from public, anon, authenticated, service_role;

drop trigger if exists trg_desk_immutable_update on public.desk_transition_idempotency;
create trigger trg_desk_immutable_update
  before update or delete on public.desk_transition_idempotency
  for each row execute function public.desk_reject_idempotency_mutation();

-- -----------------------------------------------------------------------------
-- 3. Compare-and-swap transactional run/snapshot/artifact publisher
-- -----------------------------------------------------------------------------
drop function if exists public.desk_publish_run(uuid, jsonb, uuid);

create or replace function public.desk_publish_run(
  p_workspace_id uuid,
  p_payload jsonb,
  p_expected_policy_id uuid default null,
  p_expected_source_run_id uuid default null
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
  v_active_demo_id      uuid;
  v_cur_source_run      public.desk_runs%rowtype;
  v_has_source_run      boolean := false;
  v_existing_run        public.desk_runs%rowtype;
  v_run_obj             jsonb;
  v_run_as_of           date;
  v_run_input_hash      text;
  v_run_evidence        jsonb;
  v_run_data_mode       text;
  v_run_model_version   text;
  v_run_config_hash     text;
  v_run_id              uuid;
  v_run_created         boolean := false;
  v_policy_id           uuid;
  v_policy_created      boolean := false;
  v_target_policy       public.policy_versions%rowtype;
  v_is_historical_pub   boolean := false;
  v_effective_policy_id uuid;
  v_bp                  jsonb;
  v_bp_item             record;
  v_lb                  jsonb;
  v_book_id             uuid := null;
  v_book_as_of          date;
  v_book_source_kind    text;
  v_book_seed           integer;
  v_book_accounts       jsonb;
  v_book_hash           text;
  v_prop_refresh        jsonb := null;
  v_cs                  jsonb;
  v_snap_id             uuid := null;
  v_snap_created        boolean := false;
  v_snap_as_of          date;
  v_snap_policy_id      uuid;
  v_snap_data_mode      text;
  v_snap_ltv_basis      text;
  v_snap_stress_sess    integer;
  v_snap_rows           jsonb;
  v_snap_hash           text;
  v_art                 record;
  v_art_obj             jsonb;
  v_art_id              uuid;
  v_art_kind            text;
  v_art_batch_id        uuid;
  v_art_policy_id       uuid;
  v_art_snap_id         uuid;
  v_art_schema          text;
  v_art_files           jsonb;
  v_art_manifest        jsonb;
  v_art_hist            boolean;
  v_artifact_ids        text[] := array[]::text[];
  v_max_artifacts       integer := 50;
  v_pruned_artifacts    integer := 0;
  v_job_id              uuid := null;
  v_job                 public.desk_jobs%rowtype;
begin
  if p_workspace_id is null or p_payload is null or jsonb_typeof(p_payload) <> 'object' then
    raise exception '[DESK_VALIDATION] desk_publish_run requires workspace_id and a JSON object payload'
      using errcode = '22023';
  end if;

  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown workspace_id: %', p_workspace_id
      using errcode = 'P0002';
  end if;

  if v_ws.retired_at is not null then
    select id
    into v_active_demo_id
    from public.workspaces
    where kind = 'demo'
      and retired_at is null
    order by generation desc, id asc
    limit 1;

    raise exception '[DESK_CONFLICT] Workspace % is retired and cannot accept published state', p_workspace_id
      using errcode = '55000',
            hint = case
              when v_active_demo_id is not null then 'active_workspace_id=' || v_active_demo_id::text
              else ''
            end;
  end if;

  -- Compare-and-swap on current_policy_id and source_run_id prevents races with checker approvals,
  -- corrected same-date EOD publishes under the same policy, or sandbox resets.
  if v_ws.current_policy_id is distinct from p_expected_policy_id then
    raise exception '[DESK_CONFLICT] Policy version changed concurrently: expected %, actual %',
      coalesce(p_expected_policy_id::text, '<null>'),
      coalesce(v_ws.current_policy_id::text, '<null>')
      using errcode = '55000';
  end if;

  if v_ws.source_run_id is distinct from p_expected_source_run_id then
    raise exception '[DESK_CONFLICT] Evidence revision changed concurrently: expected source_run_id %, actual %',
      coalesce(p_expected_source_run_id::text, '<null>'),
      coalesce(v_ws.source_run_id::text, '<null>')
      using errcode = '55000';
  end if;

  if v_ws.source_run_id is not null then
    select *
    into v_cur_source_run
    from public.desk_runs
    where workspace_id = p_workspace_id
      and id = v_ws.source_run_id;
    v_has_source_run := found;
  end if;

  -- Detect and validate historical approved_batch backfill publishes before mutating runs/workspace pointers.
  if p_payload ? 'call_snapshot' and p_payload->'call_snapshot' <> 'null'::jsonb then
    v_cs := p_payload->'call_snapshot';
    if jsonb_typeof(v_cs) <> 'object' then
      raise exception '[DESK_VALIDATION] call_snapshot must be a JSON object' using errcode = '22023';
    end if;
    v_snap_policy_id := nullif(btrim(coalesce(v_cs->>'policy_id', '')), '')::uuid;
    if v_ws.current_policy_id is not null
       and v_snap_policy_id is not null
       and v_snap_policy_id <> v_ws.current_policy_id then
      if (p_payload ? 'proposals' and p_payload->'proposals' <> 'null'::jsonb)
         or (p_payload ? 'bootstrap_policy' and p_payload->'bootstrap_policy' <> 'null'::jsonb) then
        raise exception '[DESK_CONFLICT] Historical policy publish cannot include proposals or bootstrap_policy'
          using errcode = '55000';
      end if;

      v_snap_as_of := coalesce((v_cs->>'as_of')::date, (p_payload->'run'->>'as_of')::date);
      select *
      into v_target_policy
      from public.policy_versions
      where workspace_id = p_workspace_id
        and id = v_snap_policy_id;

      if not found
         or v_target_policy.source_kind <> 'approved_batch'
         or v_target_policy.batch_id is null
         or v_snap_as_of is null
         or v_target_policy.as_of <> v_snap_as_of then
        raise exception '[DESK_CONFLICT] call_snapshot policy_id % does not match current policy % and is not a valid historical approved_batch policy',
          v_snap_policy_id, v_ws.current_policy_id
          using errcode = '55000';
      end if;
      v_is_historical_pub := true;
    end if;
  end if;

  -- 1. Idempotent desk_runs insert/reuse by (workspace_id, as_of, input_hash).
  v_run_obj := p_payload->'run';
  if v_run_obj is null or jsonb_typeof(v_run_obj) <> 'object' then
    raise exception '[DESK_VALIDATION] desk_publish_run payload requires a run JSON object'
      using errcode = '22023';
  end if;

  v_run_as_of := (v_run_obj->>'as_of')::date;
  v_run_input_hash := nullif(btrim(coalesce(v_run_obj->>'input_hash', '')), '');
  v_run_evidence := coalesce(v_run_obj->'evidence', '{}'::jsonb);
  v_run_data_mode := nullif(btrim(coalesce(v_run_obj->>'data_mode', '')), '');
  v_run_model_version := coalesce(v_run_obj->>'model_version', '');
  v_run_config_hash := nullif(btrim(coalesce(v_run_obj->>'config_hash', '')), '');

  if v_run_as_of is null or v_run_input_hash is null or v_run_data_mode is null or v_run_config_hash is null then
    raise exception '[DESK_VALIDATION] run payload missing required fields (as_of, input_hash, data_mode, config_hash)'
      using errcode = '22023';
  end if;

  select *
  into v_existing_run
  from public.desk_runs
  where workspace_id = p_workspace_id
    and as_of = v_run_as_of
    and input_hash = v_run_input_hash;

  if found then
    v_run_id := v_existing_run.id;
    if not v_is_historical_pub
       and v_has_source_run
       and v_existing_run.id <> v_cur_source_run.id
       and v_existing_run.as_of = v_cur_source_run.as_of
       and v_existing_run.created_at < v_cur_source_run.created_at then
      raise exception '[DESK_CONFLICT] Stale desk_run % cannot publish operational snapshot behind current source_run_id %',
        v_existing_run.id, v_cur_source_run.id
        using errcode = '55000';
    end if;

    if not v_is_historical_pub
       and (
         not v_has_source_run
         or v_existing_run.as_of > v_cur_source_run.as_of
         or (
           v_existing_run.as_of = v_cur_source_run.as_of
           and v_existing_run.created_at > v_cur_source_run.created_at
         )
       ) then
      update public.workspaces
      set source_run_id = v_run_id
      where id = p_workspace_id;
    end if;
  else
    insert into public.desk_runs (
      workspace_id,
      id,
      as_of,
      input_hash,
      evidence,
      data_mode,
      model_version,
      config_hash
    ) values (
      p_workspace_id,
      coalesce(nullif(btrim(coalesce(v_run_obj->>'id', '')), '')::uuid, pg_catalog.gen_random_uuid()),
      v_run_as_of,
      v_run_input_hash,
      v_run_evidence,
      v_run_data_mode,
      v_run_model_version,
      v_run_config_hash
    )
    returning id into v_run_id;
    v_run_created := true;

    if not v_is_historical_pub
       and (not v_has_source_run or v_run_as_of >= v_cur_source_run.as_of) then
      update public.workspaces
      set source_run_id = v_run_id
      where id = p_workspace_id;
    end if;

    perform public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'desk_run',
        'entity_id', v_run_id::text,
        'action', 'desk_run_published',
        'actor_id', v_system_actor_id::text,
        'actor_role', 'system',
        'before_state', null,
        'after_state', jsonb_build_object(
          'run_id', v_run_id::text,
          'as_of', v_run_as_of::text,
          'input_hash', v_run_input_hash,
          'data_mode', v_run_data_mode,
          'model_version', v_run_model_version,
          'config_hash', v_run_config_hash
        ),
        'reason', 'unattended desk run published',
        'request_id', v_request_id::text
      )
    );
  end if;

  -- 2. Bootstrap Policy v1 ONLY when workspace has no current policy yet.
  v_policy_id := v_ws.current_policy_id;
  if v_policy_id is null then
    v_bp := p_payload->'bootstrap_policy';
    if v_bp is null or jsonb_typeof(v_bp) <> 'object'
       or jsonb_typeof(v_bp->'items') <> 'array'
       or jsonb_array_length(v_bp->'items') = 0 then
      raise exception '[DESK_VALIDATION] Initial workspace publish requires bootstrap_policy with non-empty items'
        using errcode = '22023';
    end if;

    insert into public.policy_versions (
      workspace_id,
      id,
      version,
      parent_id,
      batch_id,
      as_of,
      approved_by,
      approved_at,
      source_kind
    ) values (
      p_workspace_id,
      coalesce(nullif(btrim(coalesce(v_bp->>'id', '')), '')::uuid, pg_catalog.gen_random_uuid()),
      1,
      null,
      null,
      coalesce((v_bp->>'as_of')::date, v_run_as_of),
      null,
      (coalesce((v_bp->>'as_of')::date, v_run_as_of)::text || 'T00:00:00Z')::timestamptz,
      'bootstrap'
    )
    returning id into v_policy_id;

    for v_bp_item in
      select elem from jsonb_array_elements(v_bp->'items') as t(elem)
    loop
      insert into public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
      values (
        p_workspace_id,
        v_policy_id,
        btrim(v_bp_item.elem->>'exchange'),
        upper(btrim(v_bp_item.elem->>'ticker')),
        (v_bp_item.elem->>'ratio_pct')::numeric(5, 2)
      );
    end loop;

    update public.workspaces
    set current_policy_id = v_policy_id
    where id = p_workspace_id;

    -- Bootstrap audit event is emitted by trg_desk_audit_bootstrap on public.policy_versions.
    v_policy_created := true;
  end if;

  -- 3. Loan book persistence (reuse existing frozen book if matching id or hash).
  if p_payload ? 'loan_book' and p_payload->'loan_book' <> 'null'::jsonb then
    v_lb := p_payload->'loan_book';
    if jsonb_typeof(v_lb) <> 'object' then
      raise exception '[DESK_VALIDATION] loan_book must be a JSON object' using errcode = '22023';
    end if;
    v_book_as_of := coalesce((v_lb->>'as_of')::date, v_run_as_of);
    v_book_source_kind := coalesce(nullif(btrim(coalesce(v_lb->>'source_kind', '')), ''), 'synthetic');
    v_book_seed := coalesce((v_lb->>'seed')::integer, 42);
    v_book_accounts := coalesce(v_lb->'accounts', '[]'::jsonb);
    v_book_hash := nullif(btrim(coalesce(v_lb->>'content_hash', '')), '');

    if v_lb ? 'id' and nullif(btrim(coalesce(v_lb->>'id', '')), '') is not null then
      select id
      into v_book_id
      from public.loan_books
      where workspace_id = p_workspace_id
        and id = (v_lb->>'id')::uuid;
    end if;

    if v_book_id is null and v_book_hash is not null then
      select id
      into v_book_id
      from public.loan_books
      where workspace_id = p_workspace_id
        and as_of = v_book_as_of
        and source_kind = v_book_source_kind
        and content_hash = v_book_hash;
    end if;

    if v_book_id is null then
      if v_book_hash is null then
        raise exception '[DESK_VALIDATION] loan_book requires content_hash' using errcode = '22023';
      end if;
      insert into public.loan_books (
        workspace_id,
        id,
        as_of,
        source_kind,
        seed,
        accounts,
        content_hash
      ) values (
        p_workspace_id,
        coalesce(nullif(btrim(coalesce(v_lb->>'id', '')), '')::uuid, pg_catalog.gen_random_uuid()),
        v_book_as_of,
        v_book_source_kind,
        v_book_seed,
        v_book_accounts,
        v_book_hash
      )
      returning id into v_book_id;
    end if;
  else
    select id
    into v_book_id
    from public.loan_books
    where workspace_id = p_workspace_id
    order by as_of desc, created_at desc, id asc
    limit 1;
  end if;

  -- 4. Refresh proposals atomically when supplied (idempotent via desk_refresh_proposals).
  if p_payload ? 'proposals' and p_payload->'proposals' <> 'null'::jsonb then
    if jsonb_typeof(p_payload->'proposals') <> 'array' then
      raise exception '[DESK_VALIDATION] proposals payload must be a JSON array' using errcode = '22023';
    end if;
    v_prop_refresh := public.desk_refresh_proposals(p_workspace_id, v_run_id, p_payload->'proposals');
  end if;

  -- 5. Persist call_snapshots idempotently under the current approved policy (or validated historical approved_batch policy).
  if p_payload ? 'call_snapshot' and p_payload->'call_snapshot' <> 'null'::jsonb then
    v_cs := p_payload->'call_snapshot';
    if jsonb_typeof(v_cs) <> 'object' then
      raise exception '[DESK_VALIDATION] call_snapshot must be a JSON object' using errcode = '22023';
    end if;
    if v_book_id is null then
      raise exception '[DESK_VALIDATION] call_snapshot requires a persisted loan_book' using errcode = '22023';
    end if;

    v_snap_as_of := coalesce((v_cs->>'as_of')::date, v_run_as_of);
    v_snap_policy_id := coalesce(nullif(btrim(coalesce(v_cs->>'policy_id', '')), '')::uuid, v_policy_id);
    if v_snap_policy_id <> v_policy_id and not v_is_historical_pub then
      raise exception '[DESK_CONFLICT] call_snapshot policy_id % does not match current policy %',
        v_snap_policy_id, v_policy_id
        using errcode = '55000';
    end if;

    v_snap_data_mode := coalesce(nullif(btrim(coalesce(v_cs->>'data_mode', '')), ''), v_run_data_mode);
    v_snap_ltv_basis := coalesce(nullif(btrim(coalesce(v_cs->>'ltv_basis', '')), ''), 'approved_collateral');
    v_snap_stress_sess := coalesce(nullif(btrim(coalesce(v_cs->>'stress_sessions', '')), '')::integer, 1);
    if v_snap_stress_sess < 1 then
      raise exception '[DESK_VALIDATION] call_snapshot stress_sessions must be >= 1' using errcode = '22023';
    end if;
    v_snap_rows := coalesce(v_cs->'rows', '[]'::jsonb);
    v_snap_hash := nullif(btrim(coalesce(v_cs->>'content_hash', '')), '');
    if v_snap_hash is null or jsonb_typeof(v_snap_rows) <> 'array' then
      raise exception '[DESK_VALIDATION] call_snapshot requires rows array and content_hash' using errcode = '22023';
    end if;

    select id
    into v_snap_id
    from public.call_snapshots
    where workspace_id = p_workspace_id
      and as_of = v_snap_as_of
      and policy_id = v_snap_policy_id
      and book_id = v_book_id
      and run_id = v_run_id;

    if not found then
      insert into public.call_snapshots (
        workspace_id,
        id,
        as_of,
        policy_id,
        book_id,
        run_id,
        data_mode,
        rows,
        content_hash,
        ltv_basis,
        stress_sessions,
        source_content_hash
      ) values (
        p_workspace_id,
        coalesce(nullif(btrim(coalesce(v_cs->>'id', '')), '')::uuid, pg_catalog.gen_random_uuid()),
        v_snap_as_of,
        v_snap_policy_id,
        v_book_id,
        v_run_id,
        v_snap_data_mode,
        v_snap_rows,
        v_snap_hash,
        v_snap_ltv_basis,
        v_snap_stress_sess,
        null
      )
      returning id into v_snap_id;
      v_snap_created := true;

      perform public.desk_append_audit(
        p_workspace_id,
        jsonb_build_object(
          'entity_type', 'call_snapshot',
          'entity_id', v_snap_id::text,
          'action', 'call_snapshot_published',
          'actor_id', v_system_actor_id::text,
          'actor_role', 'system',
          'before_state', null,
          'after_state', jsonb_build_object(
            'snapshot_id', v_snap_id::text,
            'as_of', v_snap_as_of::text,
            'policy_id', v_snap_policy_id::text,
            'book_id', v_book_id::text,
            'run_id', v_run_id::text,
            'data_mode', v_snap_data_mode,
            'row_count', jsonb_array_length(v_snap_rows),
            'content_hash', v_snap_hash
          ),
          'reason', 'call snapshot computed under approved policy',
          'request_id', v_request_id::text
        )
      );
    end if;
  end if;

  v_effective_policy_id := coalesce(v_snap_policy_id, v_policy_id);

  -- 6. Prebuild immutable export_artifacts (not downloadable until registered in exports).
  if p_payload ? 'export_artifacts' and p_payload->'export_artifacts' <> 'null'::jsonb then
    if jsonb_typeof(p_payload->'export_artifacts') <> 'array' then
      raise exception '[DESK_VALIDATION] export_artifacts must be a JSON array' using errcode = '22023';
    end if;
    for v_art in select elem from jsonb_array_elements(p_payload->'export_artifacts') as t(elem) loop
      v_art_obj := v_art.elem;
      v_art_kind := nullif(btrim(coalesce(v_art_obj->>'package_kind', '')), '');
      v_art_batch_id := nullif(btrim(coalesce(v_art_obj->>'batch_id', '')), '')::uuid;
      v_art_policy_id := coalesce(nullif(btrim(coalesce(v_art_obj->>'policy_id', '')), '')::uuid, v_effective_policy_id);
      v_art_snap_id := coalesce(nullif(btrim(coalesce(v_art_obj->>'call_snapshot_id', '')), '')::uuid, v_snap_id);
      v_art_schema := coalesce(nullif(btrim(coalesce(v_art_obj->>'schema_version', '')), ''), 'desk-export/1');
      v_art_files := v_art_obj->'files';
      v_art_manifest := v_art_obj->'manifest';
      v_art_hist := coalesce((v_art_manifest->'historical_policy') = 'true'::jsonb, false);

      if v_art_kind is null or v_art_policy_id is null or v_art_snap_id is null
         or v_art_files is null or v_art_manifest is null then
        raise exception '[DESK_VALIDATION] export_artifact missing required fields' using errcode = '22023';
      end if;

      if v_is_historical_pub then
        if v_art_kind <> 'approved_batch'
           or v_art_policy_id <> v_target_policy.id
           or v_art_batch_id is distinct from v_target_policy.batch_id
           or not v_art_hist then
          raise exception '[DESK_CONFLICT] Historical policy publish only permits historical_policy=true approved_batch artifacts for policy %',
            v_target_policy.id
            using errcode = '55000';
        end if;
      elsif v_art_policy_id <> v_policy_id then
        raise exception '[DESK_CONFLICT] export_artifact policy_id % does not match current policy %',
          v_art_policy_id, v_policy_id
          using errcode = '55000';
      end if;

      if v_snap_id is not null and v_art_snap_id <> v_snap_id then
        raise exception '[DESK_CONFLICT] export_artifact call_snapshot_id % does not match persisted snapshot %',
          v_art_snap_id, v_snap_id
          using errcode = '55000';
      end if;

      if v_art_manifest ? 'snapshot_id'
         and v_art_manifest->>'snapshot_id' is distinct from v_art_snap_id::text then
        raise exception '[DESK_CONFLICT] export_artifact manifest snapshot_id % does not match call_snapshot_id %',
          v_art_manifest->>'snapshot_id', v_art_snap_id
          using errcode = '55000';
      end if;

      select id
      into v_art_id
      from public.export_artifacts
      where workspace_id = p_workspace_id
        and package_kind = v_art_kind
        and coalesce(batch_id, '00000000-0000-0000-0000-000000000000'::uuid)
            = coalesce(v_art_batch_id, '00000000-0000-0000-0000-000000000000'::uuid)
        and policy_id = v_art_policy_id
        and call_snapshot_id = v_art_snap_id
        and schema_version = v_art_schema
        and coalesce((manifest->'historical_policy') = 'true'::jsonb, false) = v_art_hist;

      if not found then
        insert into public.export_artifacts (
          workspace_id,
          id,
          package_kind,
          batch_id,
          policy_id,
          call_snapshot_id,
          schema_version,
          files,
          manifest
        ) values (
          p_workspace_id,
          coalesce(nullif(btrim(coalesce(v_art_obj->>'id', '')), '')::uuid, pg_catalog.gen_random_uuid()),
          v_art_kind,
          v_art_batch_id,
          v_art_policy_id,
          v_art_snap_id,
          v_art_schema,
          v_art_files,
          v_art_manifest
        )
        returning id into v_art_id;
      end if;
      v_artifact_ids := array_append(v_artifact_ids, v_art_id::text);
    end loop;

    -- 6b. Enforce per-workspace intermediate artifact retention cap (never delete registered exports).
    v_max_artifacts := greatest(
      1,
      coalesce(nullif(btrim(coalesce(p_payload->>'max_retained_artifacts', '')), '')::integer, 50)
    );
    with ranked_unregistered as (
      select
        ea.id,
        row_number() over (order by ea.created_at desc, ea.id desc) as rn
      from public.export_artifacts ea
      where ea.workspace_id = p_workspace_id
        and not exists (
          select 1
          from public.exports e
          where e.workspace_id = ea.workspace_id
            and e.artifact_id = ea.id
        )
    )
    delete from public.export_artifacts ea
    using ranked_unregistered ru
    where ea.workspace_id = p_workspace_id
      and ea.id = ru.id
      and ru.rn > v_max_artifacts
      and not (ea.id::text = any(v_artifact_ids));
    get diagnostics v_pruned_artifacts = row_count;
  end if;

  -- 7. Mark claimed job succeeded and coalesce duplicate queued jobs for the same (policy, as_of).
  if p_payload ? 'job_id' and nullif(btrim(coalesce(p_payload->>'job_id', '')), '') is not null then
    v_job_id := (p_payload->>'job_id')::uuid;
    select *
    into v_job
    from public.desk_jobs
    where workspace_id = p_workspace_id
      and id = v_job_id
    for update;

    if found then
      update public.desk_jobs
      set status = 'succeeded',
          last_error = null,
          updated_at = now()
      where workspace_id = p_workspace_id
        and id = v_job_id;

      -- Coalesce any duplicate queued jobs for the same (workspace, kind, policy_id, as_of).
      update public.desk_jobs
      set status = 'succeeded',
          last_error = null,
          updated_at = now()
      where workspace_id = p_workspace_id
        and id <> v_job_id
        and kind = v_job.kind
        and status = 'queued'
        and payload->>'policy_id' = v_effective_policy_id::text
        and v_snap_as_of is not null
        and payload->>'as_of' = v_snap_as_of::text;

      perform public.desk_append_audit(
        p_workspace_id,
        jsonb_build_object(
          'entity_type', 'desk_job',
          'entity_id', v_job_id::text,
          'action', 'desk_job_succeeded',
          'actor_id', v_system_actor_id::text,
          'actor_role', 'system',
          'before_state', jsonb_build_object('status', v_job.status, 'attempts', v_job.attempts),
          'after_state', jsonb_build_object(
            'status', 'succeeded',
            'policy_id', v_effective_policy_id::text,
            'call_snapshot_id', case when v_snap_id is not null then v_snap_id::text else null end
          ),
          'reason', 'queued desk refresh completed',
          'request_id', v_request_id::text
        )
      );
    end if;
  end if;

  return jsonb_build_object(
    'workspace_id', p_workspace_id::text,
    'run_id', v_run_id::text,
    'run_created', v_run_created,
    'policy_id', v_effective_policy_id::text,
    'current_policy_id', v_policy_id::text,
    'policy_created', v_policy_created,
    'book_id', case when v_book_id is not null then v_book_id::text else null end,
    'call_snapshot_id', case when v_snap_id is not null then v_snap_id::text else null end,
    'call_snapshot_created', v_snap_created,
    'artifact_ids', to_jsonb(v_artifact_ids),
    'pruned_artifacts', v_pruned_artifacts,
    'proposal_refresh', v_prop_refresh,
    'job_id', case when v_job_id is not null then v_job_id::text else null end,
    'replayed', (not v_run_created and not v_snap_created and not v_policy_created)
  );
end;
$$;

-- -----------------------------------------------------------------------------
-- 4. Atomic job claiming and status completion (max 3 attempts, coalescing)
-- -----------------------------------------------------------------------------
create or replace function public.desk_claim_job(
  p_job_id uuid default null
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_max_attempts   constant integer := 3;
  v_stale_after    constant interval := interval '30 minutes';
  v_workspace_id   uuid;
  v_active_demo_id uuid;
  v_cand           record;
  v_stale_job      record;
  v_found_job      boolean := false;
  v_job            public.desk_jobs%rowtype;
  v_ws             public.workspaces%rowtype;
  v_policy         public.policy_versions%rowtype;
  v_has_policy     boolean := false;
begin
  if p_job_id is not null then
    select workspace_id
    into v_workspace_id
    from public.desk_jobs
    where id = p_job_id
    limit 1;

    if not found then
      return jsonb_build_object('claimed', false, 'reason', 'not_found_or_locked', 'job_id', p_job_id::text);
    end if;

    -- Lock the workspace before desk_jobs to serialize with desk_rotate_demo and enforce retired read-only invariant.
    select *
    into v_ws
    from public.workspaces
    where id = v_workspace_id
    for share;

    if not found or v_ws.retired_at is not null then
      select id
      into v_active_demo_id
      from public.workspaces
      where kind = 'demo'
        and retired_at is null
      order by generation desc, id asc
      limit 1;

      raise exception '[DESK_CONFLICT] Workspace % is retired and read-only; cannot claim desk_job %',
        v_workspace_id, p_job_id
        using errcode = '55000',
              hint = case
                when v_active_demo_id is not null then 'active_workspace_id=' || v_active_demo_id::text
                else ''
              end;
    end if;

    select *
    into v_job
    from public.desk_jobs
    where workspace_id = v_ws.id
      and id = p_job_id
    for update skip locked;

    if not found then
      return jsonb_build_object('claimed', false, 'reason', 'not_found_or_locked', 'job_id', p_job_id::text);
    end if;
  else
    -- Fail any abandoned running jobs that already exhausted max attempts past the 30-minute lease,
    -- locking each workspace FOR SHARE before locking/updating its desk_jobs rows to avoid deadlocks with desk_rotate_demo.
    for v_cand in
      select distinct j.workspace_id
      from public.desk_jobs j
      join public.workspaces w on w.id = j.workspace_id
      where w.retired_at is null
        and j.status = 'running'
        and j.updated_at < now() - v_stale_after
        and j.attempts >= v_max_attempts
      order by j.workspace_id asc
    loop
      select *
      into v_ws
      from public.workspaces
      where id = v_cand.workspace_id
      for share;

      if not found or v_ws.retired_at is not null then
        continue;
      end if;

      for v_stale_job in
        select j.id
        from public.desk_jobs j
        where j.workspace_id = v_ws.id
          and j.status = 'running'
          and j.updated_at < now() - v_stale_after
          and j.attempts >= v_max_attempts
        order by j.created_at asc, j.id asc
        for update skip locked
      loop
        update public.desk_jobs
        set status = 'failed',
            last_error = coalesce(last_error, 'worker timed out after max attempts (3)'),
            updated_at = now()
        where workspace_id = v_ws.id
          and id = v_stale_job.id;
      end loop;
    end loop;

    -- Claim the oldest pending job in an active workspace using consistent workspace-before-job locking.
    for v_cand in
      select j.id, j.workspace_id
      from public.desk_jobs j
      join public.workspaces w on w.id = j.workspace_id
      where (
          j.status = 'queued'
          or (j.status = 'running' and j.updated_at < now() - v_stale_after)
        )
        and j.attempts < v_max_attempts
        and w.retired_at is null
      order by j.created_at asc, j.id asc
    loop
      select *
      into v_ws
      from public.workspaces
      where id = v_cand.workspace_id
      for share;

      if not found or v_ws.retired_at is not null then
        continue;
      end if;

      select *
      into v_job
      from public.desk_jobs
      where workspace_id = v_ws.id
        and id = v_cand.id
        and (
          status = 'queued'
          or (status = 'running' and updated_at < now() - v_stale_after)
        )
        and attempts < v_max_attempts
      for update skip locked;

      if found then
        v_found_job := true;
        exit;
      end if;
    end loop;

    if not v_found_job then
      return jsonb_build_object('claimed', false, 'reason', 'no_pending_jobs', 'job_id', null);
    end if;
  end if;

  if v_job.status not in ('queued', 'running') then
    return jsonb_build_object('claimed', false, 'reason', 'not_queued', 'job', to_jsonb(v_job));
  end if;

  if v_job.status = 'running' and v_job.updated_at >= now() - v_stale_after then
    return jsonb_build_object('claimed', false, 'reason', 'already_running', 'job', to_jsonb(v_job));
  end if;

  if v_job.attempts >= v_max_attempts then
    if v_job.status <> 'failed' then
      update public.desk_jobs
      set status = 'failed',
          last_error = coalesce(last_error, 'max attempts (3) exceeded'),
          updated_at = now()
      where workspace_id = v_job.workspace_id
        and id = v_job.id
      returning * into v_job;
    end if;
    return jsonb_build_object('claimed', false, 'reason', 'max_attempts_exceeded', 'job', to_jsonb(v_job));
  end if;

  update public.desk_jobs
  set status = 'running',
      attempts = v_job.attempts + 1,
      updated_at = now()
  where workspace_id = v_job.workspace_id
    and id = v_job.id
  returning * into v_job;

  if v_ws.current_policy_id is not null then
    select *
    into v_policy
    from public.policy_versions
    where workspace_id = v_ws.id
      and id = v_ws.current_policy_id;
    v_has_policy := found;
  end if;

  return jsonb_build_object(
    'claimed', true,
    'reason', null,
    'job', to_jsonb(v_job),
    'workspace', to_jsonb(v_ws),
    'policy_version', case when v_has_policy then to_jsonb(v_policy) else null end
  );
end;
$$;

create or replace function public.desk_complete_job(
  p_job_id uuid,
  p_status text,
  p_error text default null
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_system_actor_id constant uuid := '00000000-0000-0000-0000-000000000001'::uuid;
  v_max_attempts    constant integer := 3;
  v_workspace_id    uuid;
  v_ws              public.workspaces%rowtype;
  v_active_demo_id  uuid;
  v_job             public.desk_jobs%rowtype;
  v_target_status   text;
  v_err             text;
  v_old_status      text;
begin
  if p_job_id is null or p_status is null or p_status not in ('queued', 'succeeded', 'failed', 'paused') then
    raise exception '[DESK_VALIDATION] desk_complete_job requires valid job_id and status (queued|succeeded|failed|paused)'
      using errcode = '22023';
  end if;

  select workspace_id
  into v_workspace_id
  from public.desk_jobs
  where id = p_job_id
  limit 1;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown desk_job: %', p_job_id
      using errcode = 'P0002';
  end if;

  -- Lock the workspace before desk_jobs to serialize with desk_rotate_demo and enforce retired read-only invariant.
  select *
  into v_ws
  from public.workspaces
  where id = v_workspace_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown workspace_id: %', v_workspace_id
      using errcode = 'P0002';
  end if;

  if v_ws.retired_at is not null then
    select id
    into v_active_demo_id
    from public.workspaces
    where kind = 'demo'
      and retired_at is null
    order by generation desc, id asc
    limit 1;

    raise exception '[DESK_CONFLICT] Workspace % is retired and read-only; cannot update desk_job %',
      v_ws.id, p_job_id
      using errcode = '55000',
            hint = case
              when v_active_demo_id is not null then 'active_workspace_id=' || v_active_demo_id::text
              else ''
            end;
  end if;

  select *
  into v_job
  from public.desk_jobs
  where workspace_id = v_ws.id
    and id = p_job_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown desk_job: %', p_job_id
      using errcode = 'P0002';
  end if;

  v_old_status := v_job.status;
  v_err := nullif(left(btrim(coalesce(p_error, '')), 1000), '');

  if p_status = 'failed' and v_job.attempts < v_max_attempts then
    -- Transient failure under cap -> re-queue for automatic recovery worker retry.
    v_target_status := 'queued';
  elsif p_status = 'failed' then
    v_target_status := 'failed';
    v_err := coalesce(v_err, 'max attempts (3) exceeded');
  elsif p_status = 'succeeded' then
    v_target_status := 'succeeded';
    v_err := null;
  else
    v_target_status := p_status;
  end if;

  update public.desk_jobs
  set status = v_target_status,
      last_error = v_err,
      updated_at = now()
  where workspace_id = v_job.workspace_id
    and id = v_job.id
  returning * into v_job;

  perform public.desk_append_audit(
    v_job.workspace_id,
    jsonb_build_object(
      'entity_type', 'desk_job',
      'entity_id', v_job.id::text,
      'action', 'desk_job_' || v_target_status,
      'actor_id', v_system_actor_id::text,
      'actor_role', 'system',
      'before_state', jsonb_build_object('status', v_old_status, 'attempts', v_job.attempts),
      'after_state', jsonb_build_object('status', v_target_status, 'attempts', v_job.attempts),
      'reason', v_err,
      'request_id', pg_catalog.gen_random_uuid()::text
    )
  );

  return to_jsonb(v_job);
end;
$$;

-- -----------------------------------------------------------------------------
-- 5. Postgres-backed mutation rate limit & dispatch quota guard
-- -----------------------------------------------------------------------------
create or replace function public.desk_check_rate_limit(
  p_workspace_id uuid,
  p_actor_id uuid,
  p_kind text,
  p_limit integer,
  p_min_interval_seconds integer default 0,
  p_now timestamptz default null
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_now         timestamptz := coalesce(p_now, now());
  v_window      timestamptz;
  v_epoch       constant timestamptz := '1970-01-01T00:00:00Z'::timestamptz;
  v_subject     text;
  v_cur         public.desk_rate_limits%rowtype;
  v_cd          public.desk_rate_limits%rowtype;
  v_elapsed     double precision;
  v_retry_after integer;
begin
  if p_workspace_id is null or p_kind is null or p_limit is null or p_limit < 1 then
    raise exception '[DESK_VALIDATION] desk_check_rate_limit requires workspace_id, kind, and positive limit'
      using errcode = '22023';
  end if;

  perform 1
  from public.workspaces
  where id = p_workspace_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown workspace_id: %', p_workspace_id
      using errcode = 'P0002';
  end if;

  if p_kind = 'user_mutation_minute' then
    if p_actor_id is null then
      raise exception '[DESK_VALIDATION] user_mutation_minute requires actor_id' using errcode = '22023';
    end if;
    v_window := date_trunc('minute', v_now);
    v_subject := p_actor_id::text;

    select *
    into v_cur
    from public.desk_rate_limits
    where workspace_id = p_workspace_id
      and bucket_kind = 'user_mutation_minute'
      and subject_id = v_subject
      and window_start = v_window
    for update;

    if found and v_cur.hit_count >= p_limit then
      v_retry_after := greatest(1, ceil(extract(epoch from ((v_window + interval '1 minute') - v_now)))::integer);
      return jsonb_build_object(
        'allowed', false,
        'reason', 'mutation_rate_limit_exceeded',
        'count', v_cur.hit_count,
        'limit', p_limit,
        'retry_after_seconds', v_retry_after
      );
    end if;

    insert into public.desk_rate_limits (workspace_id, bucket_kind, subject_id, window_start, hit_count, last_event_at)
    values (p_workspace_id, 'user_mutation_minute', v_subject, v_window, 1, v_now)
    on conflict (workspace_id, bucket_kind, subject_id, window_start)
    do update set hit_count = public.desk_rate_limits.hit_count + 1, last_event_at = excluded.last_event_at
    returning * into v_cur;

    return jsonb_build_object(
      'allowed', true,
      'reason', null,
      'count', v_cur.hit_count,
      'limit', p_limit,
      'retry_after_seconds', 0
    );
  end if;

  if p_kind = 'workspace_dispatch' then
    -- 1) Check dispatch cooldown (dispatch_min_interval_seconds).
    if coalesce(p_min_interval_seconds, 0) > 0 then
      select *
      into v_cd
      from public.desk_rate_limits
      where workspace_id = p_workspace_id
        and bucket_kind = 'workspace_dispatch_cooldown'
        and subject_id = 'workspace'
        and window_start = v_epoch
      for update;

      if found then
        v_elapsed := extract(epoch from (v_now - v_cd.last_event_at));
        if v_elapsed < p_min_interval_seconds then
          v_retry_after := greatest(1, ceil(p_min_interval_seconds - v_elapsed)::integer);
          return jsonb_build_object(
            'allowed', false,
            'reason', 'dispatch_cooldown_active',
            'retry_after_seconds', v_retry_after,
            'min_interval_seconds', p_min_interval_seconds
          );
        end if;
      end if;
    end if;

    -- 2) Check per-workspace daily dispatch cap (max_dispatches_per_workspace_per_day).
    v_window := (date_trunc('day', v_now at time zone 'UTC') at time zone 'UTC');
    select *
    into v_cur
    from public.desk_rate_limits
    where workspace_id = p_workspace_id
      and bucket_kind = 'workspace_dispatch_day'
      and subject_id = 'workspace'
      and window_start = v_window
    for update;

    if found and v_cur.hit_count >= p_limit then
      v_retry_after := greatest(1, ceil(extract(epoch from ((v_window + interval '1 day') - v_now)))::integer);
      return jsonb_build_object(
        'allowed', false,
        'reason', 'dispatch_daily_limit_exceeded',
        'count', v_cur.hit_count,
        'limit', p_limit,
        'retry_after_seconds', v_retry_after
      );
    end if;

    insert into public.desk_rate_limits (workspace_id, bucket_kind, subject_id, window_start, hit_count, last_event_at)
    values (p_workspace_id, 'workspace_dispatch_cooldown', 'workspace', v_epoch, 1, v_now)
    on conflict (workspace_id, bucket_kind, subject_id, window_start)
    do update set hit_count = public.desk_rate_limits.hit_count + 1, last_event_at = excluded.last_event_at;

    insert into public.desk_rate_limits (workspace_id, bucket_kind, subject_id, window_start, hit_count, last_event_at)
    values (p_workspace_id, 'workspace_dispatch_day', 'workspace', v_window, 1, v_now)
    on conflict (workspace_id, bucket_kind, subject_id, window_start)
    do update set hit_count = public.desk_rate_limits.hit_count + 1, last_event_at = excluded.last_event_at
    returning * into v_cur;

    return jsonb_build_object(
      'allowed', true,
      'reason', null,
      'count', v_cur.hit_count,
      'limit', p_limit,
      'retry_after_seconds', 0
    );
  end if;

  raise exception '[DESK_VALIDATION] Unsupported rate limit kind: %', p_kind using errcode = '22023';
end;
$$;

-- -----------------------------------------------------------------------------
-- 6. Maintenance-only nightly demo sandbox rotation & 7-day retention purge
--    Owned by desk_owner; NEVER granted to service_role, anon, or authenticated.
-- -----------------------------------------------------------------------------
create or replace function public.desk_rotate_demo(
  p_now timestamptz default null
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_maint_actor_id     constant uuid := '00000000-0000-0000-0000-000000000001'::uuid;
  v_now                timestamptz := coalesce(p_now, now());
  v_ict_date           date := (v_now at time zone 'Asia/Ho_Chi_Minh')::date;
  v_request_id         uuid := pg_catalog.gen_random_uuid();
  v_sys_ws             public.workspaces%rowtype;
  v_sys_run            public.desk_runs%rowtype;
  v_sys_policy         public.policy_versions%rowtype;
  v_sys_book           public.loan_books%rowtype;
  v_sys_snap           public.call_snapshots%rowtype;
  v_has_sys_book       boolean := false;
  v_has_sys_snap       boolean := false;
  v_old_demo           public.workspaces%rowtype;
  v_has_old_demo       boolean := false;
  v_member_source_ws   uuid := null;
  v_next_gen           integer;
  v_new_ws_id          uuid;
  v_new_run_id         uuid;
  v_new_policy_id      uuid;
  v_new_book_id        uuid := null;
  v_new_snap_id        uuid := null;
  v_new_snap_hash      text := null;
  v_cloned_props       integer := 0;
begin
  -- Serialize concurrent demo rotations and retention purges across transactions.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('desk_demo_lifecycle'));

  -- Lock the single system workspace to read a consistent snapshot.
  select *
  into v_sys_ws
  from public.workspaces
  where kind = 'system'
  for share;

  if not found then
    raise exception '[DESK_CONFLICT] System workspace is not initialized; cannot rotate demo sandbox'
      using errcode = '55000';
  end if;

  if v_sys_ws.current_policy_id is null then
    raise exception '[DESK_CONFLICT] System workspace has no current_policy_id; cannot rotate demo sandbox'
      using errcode = '55000';
  end if;

  select *
  into v_sys_policy
  from public.policy_versions
  where workspace_id = v_sys_ws.id
    and id = v_sys_ws.current_policy_id;

  if not found then
    raise exception '[DESK_CONFLICT] System current policy % not found; cannot rotate demo sandbox',
      v_sys_ws.current_policy_id
      using errcode = '55000';
  end if;

  if v_sys_ws.source_run_id is not null then
    select *
    into v_sys_run
    from public.desk_runs
    where workspace_id = v_sys_ws.id
      and id = v_sys_ws.source_run_id;
  end if;
  if v_sys_run.id is null then
    select *
    into v_sys_run
    from public.desk_runs
    where workspace_id = v_sys_ws.id
    order by as_of desc, created_at desc, id asc
    limit 1;
  end if;
  if v_sys_run.id is null then
    raise exception '[DESK_CONFLICT] System workspace has no desk_runs; cannot rotate demo sandbox'
      using errcode = '55000';
  end if;

  -- Lock current active demo workspace (if any) and check idempotency for this ICT rotation date.
  select *
  into v_old_demo
  from public.workspaces
  where kind = 'demo'
    and retired_at is null
  for update;
  v_has_old_demo := found;

  if v_has_old_demo then
    if exists (
      select 1
      from public.audit_log
      where workspace_id = v_old_demo.id
        and entity_type = 'workspace'
        and entity_id = v_old_demo.id
        and action = 'workspace_rotated_from_system'
        and after_state->>'rotation_date_ict' = v_ict_date::text
    ) then
      -- Idempotent retry on the same ICT day: return existing active demo workspace without creating a 2nd generation.
      return v_old_demo.id;
    end if;
    v_member_source_ws := v_old_demo.id;
  else
    select id
    into v_member_source_ws
    from public.workspaces
    where kind = 'demo'
    order by generation desc, created_at desc, id asc
    limit 1;
  end if;

  select coalesce(max(generation), 0) + 1
  into v_next_gen
  from public.workspaces
  where kind = 'demo';

  -- Insert new demo workspace temporarily retired while cloning so uq_workspaces_active_demo holds
  -- and any mid-clone failure rolls back completely leaving the old demo workspace active.
  insert into public.workspaces (kind, created_at, retired_at, generation)
  values ('demo', v_now, v_now, v_next_gen)
  returning id into v_new_ws_id;

  -- Carry forward demo workspace_members (maker/checker) without falsifying decisions or approvals.
  if v_member_source_ws is not null then
    insert into public.workspace_members (workspace_id, user_id, role, created_at)
    select v_new_ws_id, wm.user_id, wm.role, v_now
    from public.workspace_members wm
    where wm.workspace_id = v_member_source_ws;
  end if;

  -- Clone latest system desk_run with new UUID and explicit provenance.
  insert into public.desk_runs (
    workspace_id,
    as_of,
    input_hash,
    evidence,
    data_mode,
    model_version,
    config_hash,
    created_at
  ) values (
    v_new_ws_id,
    v_sys_run.as_of,
    v_sys_run.input_hash,
    coalesce(v_sys_run.evidence, '{}'::jsonb) || jsonb_build_object(
      'source_workspace_id', v_sys_ws.id::text,
      'source_run_id', v_sys_run.id::text,
      'cloned_at', v_now
    ),
    v_sys_run.data_mode,
    v_sys_run.model_version,
    v_sys_run.config_hash,
    v_now
  )
  returning id into v_new_run_id;

  -- Clone system current policy as version 1 with source_kind = 'cloned_system' (never impersonates checker).
  -- Preserve v_sys_policy.approved_at so call-list causal checks for v_sys_policy.as_of stay valid after rotation.
  insert into public.policy_versions (
    workspace_id,
    version,
    parent_id,
    batch_id,
    as_of,
    approved_by,
    approved_at,
    source_kind
  ) values (
    v_new_ws_id,
    1,
    null,
    null,
    v_sys_policy.as_of,
    null,
    v_sys_policy.approved_at,
    'cloned_system'
  )
  returning id into v_new_policy_id;

  insert into public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
  select v_new_ws_id, v_new_policy_id, pi.exchange, pi.ticker, pi.ratio_pct
  from public.policy_items pi
  where pi.workspace_id = v_sys_ws.id
    and pi.policy_id = v_sys_policy.id;

  -- Clone active system proposals as fresh 'proposed' revision 1 rows (no falsified demo decisions).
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
    status,
    created_at,
    updated_at
  )
  select
    v_new_ws_id,
    p.ticker,
    p.exchange,
    p.as_of,
    1,
    null,
    v_new_policy_id,
    v_new_run_id,
    p.action,
    p.current_ratio_pct,
    p.proposed_ratio_pct,
    p.p_ineligible_next,
    p.reasons,
    'proposed',
    v_now,
    v_now
  from public.proposals p
  where p.workspace_id = v_sys_ws.id
    and p.status in ('proposed', 'decided', 'submitted');
  get diagnostics v_cloned_props = row_count;

  -- Clone system call snapshot + matching frozen synthetic loan book (if present).
  select *
  into v_sys_snap
  from public.call_snapshots
  where workspace_id = v_sys_ws.id
    and policy_id = v_sys_policy.id
  order by as_of desc, created_at desc, id asc
  limit 1;
  v_has_sys_snap := found;

  if v_has_sys_snap then
    select *
    into v_sys_book
    from public.loan_books
    where workspace_id = v_sys_ws.id
      and id = v_sys_snap.book_id;
    v_has_sys_book := found;
  else
    select *
    into v_sys_book
    from public.loan_books
    where workspace_id = v_sys_ws.id
    order by as_of desc, created_at desc, id asc
    limit 1;
    v_has_sys_book := found;
  end if;

  if v_has_sys_book then
    insert into public.loan_books (
      workspace_id,
      as_of,
      source_kind,
      seed,
      accounts,
      content_hash,
      created_at
    ) values (
      v_new_ws_id,
      v_sys_book.as_of,
      v_sys_book.source_kind,
      v_sys_book.seed,
      v_sys_book.accounts,
      v_sys_book.content_hash,
      v_now
    )
    returning id into v_new_book_id;
  end if;

  if v_has_sys_snap and v_new_book_id is not null then
    v_new_snap_hash := public.desk_call_snapshot_content_hash(
      v_new_ws_id,
      v_sys_snap.as_of,
      v_new_policy_id,
      1,
      v_sys_snap.ltv_basis,
      v_sys_snap.stress_sessions,
      v_sys_snap.data_mode,
      v_sys_snap.rows
    );

    insert into public.call_snapshots (
      workspace_id,
      as_of,
      policy_id,
      book_id,
      run_id,
      data_mode,
      rows,
      content_hash,
      ltv_basis,
      stress_sessions,
      source_content_hash,
      created_at
    ) values (
      v_new_ws_id,
      v_sys_snap.as_of,
      v_new_policy_id,
      v_new_book_id,
      v_new_run_id,
      v_sys_snap.data_mode,
      v_sys_snap.rows,
      v_new_snap_hash,
      v_sys_snap.ltv_basis,
      v_sys_snap.stress_sessions,
      v_sys_snap.content_hash,
      v_now
    )
    returning id into v_new_snap_id;
  end if;

  -- Atomic active workspace swap: retire old demo workspace and activate new generation.
  if v_has_old_demo then
    update public.workspaces
    set retired_at = v_now
    where id = v_old_demo.id;

    -- Fail any open background jobs on the retiring demo workspace so recovery cron never wakes on them.
    update public.desk_jobs
    set status = 'failed',
        last_error = 'workspace retired during nightly demo rotation',
        updated_at = v_now
    where workspace_id = v_old_demo.id
      and status in ('queued', 'running');

    perform public.desk_append_audit(
      v_old_demo.id,
      jsonb_build_object(
        'entity_type', 'workspace',
        'entity_id', v_old_demo.id::text,
        'action', 'workspace_retired',
        'actor_id', v_maint_actor_id::text,
        'actor_role', 'maintenance',
        'before_state', jsonb_build_object('retired_at', null, 'generation', v_old_demo.generation),
        'after_state', jsonb_build_object(
          'retired_at', v_now,
          'generation', v_old_demo.generation,
          'replacement_workspace_id', v_new_ws_id::text,
          'replacement_generation', v_next_gen
        ),
        'reason', 'nightly demo sandbox rotation',
        'request_id', v_request_id::text,
        'created_at', v_now
      )
    );
  end if;

  update public.workspaces
  set retired_at = null,
      current_policy_id = v_new_policy_id,
      source_run_id = v_new_run_id
  where id = v_new_ws_id;

  -- Fresh audit genesis in new demo workspace (maintenance provenance; never impersonates checker/maker).
  perform public.desk_append_audit(
    v_new_ws_id,
    jsonb_build_object(
      'entity_type', 'workspace',
      'entity_id', v_new_ws_id::text,
      'action', 'workspace_rotated_from_system',
      'actor_id', v_maint_actor_id::text,
      'actor_role', 'maintenance',
      'before_state', null,
      'after_state', jsonb_build_object(
        'workspace_id', v_new_ws_id::text,
        'generation', v_next_gen,
        'rotation_date_ict', v_ict_date::text,
        'rotation_at', v_now,
        'source_workspace_id', v_sys_ws.id::text,
        'source_policy_id', v_sys_policy.id::text,
        'source_run_id', v_sys_run.id::text,
        'source_call_snapshot_id', case when v_has_sys_snap then v_sys_snap.id::text else null end,
        'source_call_snapshot_hash', case when v_has_sys_snap then v_sys_snap.content_hash else null end,
        'cloned_policy_id', v_new_policy_id::text,
        'cloned_run_id', v_new_run_id::text,
        'cloned_book_id', case when v_new_book_id is not null then v_new_book_id::text else null end,
        'cloned_call_snapshot_id', case when v_new_snap_id is not null then v_new_snap_id::text else null end,
        'cloned_call_snapshot_hash', v_new_snap_hash,
        'cloned_proposal_count', v_cloned_props,
        'previous_demo_workspace_id', case when v_has_old_demo then v_old_demo.id::text else null end
      ),
      'reason', 'nightly demo sandbox rotation from system state',
      'request_id', v_request_id::text,
      'created_at', v_now
    )
  );

  perform public.desk_append_audit(
    v_new_ws_id,
    jsonb_build_object(
      'entity_type', 'policy',
      'entity_id', v_new_policy_id::text,
      'action', 'policy_cloned_from_system',
      'actor_id', v_maint_actor_id::text,
      'actor_role', 'maintenance',
      'before_state', null,
      'after_state', jsonb_build_object(
        'policy_id', v_new_policy_id::text,
        'version', 1,
        'source_kind', 'cloned_system',
        'source_workspace_id', v_sys_ws.id::text,
        'source_policy_id', v_sys_policy.id::text
      ),
      'reason', 'cloned baseline policy from system workspace; not human approval',
      'request_id', v_request_id::text,
      'created_at', v_now
    )
  );

  return v_new_ws_id;
end;
$$;

create or replace function public.desk_purge_retired_demo(
  p_now timestamptz default null
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_now       timestamptz := coalesce(p_now, now());
  v_cutoff    timestamptz := v_now - interval '7 days';
  v_ws        record;
  v_part_name text;
  v_purged    integer := 0;
begin
  -- Serialize concurrent demo rotations and retention purges across transactions.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('desk_demo_lifecycle'));

  for v_ws in
    select id, kind, retired_at, generation
    from public.workspaces
    where kind = 'demo'
      and retired_at is not null
      and retired_at < v_cutoff
    order by retired_at asc, id asc
    for update
  loop
    -- Defensive check: never target system, active demo, or unexpired (< 7 days) workspaces.
    if v_ws.kind <> 'demo' or v_ws.retired_at is null or v_ws.retired_at >= v_cutoff then
      raise exception '[DESK_FORBIDDEN] Refusing to purge non-expired or non-demo workspace %', v_ws.id
        using errcode = '42501';
    end if;

    -- Whole-workspace retention: detach and drop ONLY the entire expired demo audit partition.
    -- Never executes UPDATE/DELETE on audit_log rows and never disables immutability triggers.
    v_part_name := 'audit_log_ws_' || replace(v_ws.id::text, '-', '');
    if exists (
      select 1
      from pg_catalog.pg_inherits i
      join pg_catalog.pg_class c on c.oid = i.inhrelid
      join pg_catalog.pg_namespace n on n.oid = c.relnamespace
      where i.inhparent = 'public.audit_log'::regclass
        and n.nspname = 'public'
        and c.relname = v_part_name
    ) then
      execute format('alter table public.audit_log detach partition public.%I', v_part_name);
      execute format('drop table public.%I', v_part_name);
    end if;

    update public.workspaces
    set current_policy_id = null,
        source_run_id = null
    where id = v_ws.id;

    delete from public.exports where workspace_id = v_ws.id;
    delete from public.export_artifacts where workspace_id = v_ws.id;
    delete from public.call_snapshots where workspace_id = v_ws.id;
    delete from public.loan_books where workspace_id = v_ws.id;
    delete from public.batch_items where workspace_id = v_ws.id;
    delete from public.decisions where workspace_id = v_ws.id;
    delete from public.proposals where workspace_id = v_ws.id;
    delete from public.batches where workspace_id = v_ws.id;
    delete from public.policy_items where workspace_id = v_ws.id;
    delete from public.policy_versions where workspace_id = v_ws.id;
    delete from public.desk_runs where workspace_id = v_ws.id;
    delete from public.desk_jobs where workspace_id = v_ws.id;
    delete from public.desk_rate_limits where workspace_id = v_ws.id;
    delete from public.desk_transition_idempotency where workspace_id = v_ws.id;
    delete from public.workspace_members where workspace_id = v_ws.id;
    delete from public.workspaces where id = v_ws.id;

    v_purged := v_purged + 1;
  end loop;

  return v_purged;
end;
$$;

-- Narrow maintenance-only helpers so a least-privilege desk_maintenance login
-- can prebuild the cloned active demo call_only export without table DML grants.
create or replace function public.desk_maintenance_read_export_inputs(
  p_workspace_id uuid
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_ws           public.workspaces%rowtype;
  v_policy       public.policy_versions%rowtype;
  v_items        jsonb := '[]'::jsonb;
  v_snap         public.call_snapshots%rowtype;
  v_has_snap     boolean := false;
  v_existing_art uuid := null;
  v_config_hash  text := null;
  v_model_ver    text := null;
begin
  if p_workspace_id is null then
    raise exception '[DESK_VALIDATION] workspace_id is required' using errcode = '22023';
  end if;

  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id;

  if not found or v_ws.kind <> 'demo' or v_ws.retired_at is not null then
    raise exception '[DESK_FORBIDDEN] Maintenance export read targets only an active demo workspace'
      using errcode = '42501';
  end if;

  if v_ws.current_policy_id is null then
    return jsonb_build_object(
      'generation', v_ws.generation,
      'policy_version', null,
      'policy_items', '[]'::jsonb,
      'call_snapshot', null,
      'existing_artifact_id', null,
      'config_hash', null,
      'model_version', null
    );
  end if;

  select *
  into v_policy
  from public.policy_versions
  where workspace_id = p_workspace_id
    and id = v_ws.current_policy_id;

  if not found then
    return jsonb_build_object(
      'generation', v_ws.generation,
      'policy_version', null,
      'policy_items', '[]'::jsonb,
      'call_snapshot', null,
      'existing_artifact_id', null,
      'config_hash', null,
      'model_version', null
    );
  end if;

  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'workspace_id', pi.workspace_id::text,
        'policy_id', pi.policy_id::text,
        'exchange', pi.exchange,
        'ticker', pi.ticker,
        'ratio_pct', pi.ratio_pct::text
      )
      order by pi.exchange asc, pi.ticker asc
    ),
    '[]'::jsonb
  )
  into v_items
  from public.policy_items pi
  where pi.workspace_id = p_workspace_id
    and pi.policy_id = v_policy.id;

  select *
  into v_snap
  from public.call_snapshots
  where workspace_id = p_workspace_id
    and policy_id = v_policy.id
  order by as_of desc, created_at desc, id asc
  limit 1;
  v_has_snap := found;

  if v_has_snap then
    select id
    into v_existing_art
    from public.export_artifacts
    where workspace_id = p_workspace_id
      and package_kind = 'call_only'
      and batch_id is null
      and policy_id = v_policy.id
      and call_snapshot_id = v_snap.id
      and schema_version = 'desk-export/1'
      and coalesce((manifest->'historical_policy') = 'true'::jsonb, false) = false
    limit 1;

    select config_hash, model_version
    into v_config_hash, v_model_ver
    from public.desk_runs
    where workspace_id = p_workspace_id
      and id = v_snap.run_id;
  end if;

  return jsonb_build_object(
    'generation', v_ws.generation,
    'policy_version', to_jsonb(v_policy),
    'policy_items', v_items,
    'call_snapshot', case when v_has_snap then to_jsonb(v_snap) else null end,
    'existing_artifact_id', case when v_existing_art is not null then v_existing_art::text else null end,
    'config_hash', v_config_hash,
    'model_version', v_model_ver
  );
end;
$$;

create or replace function public.desk_maintenance_store_call_artifact(
  p_workspace_id uuid,
  p_artifact jsonb
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_ws          public.workspaces%rowtype;
  v_art_id      uuid;
  v_policy_id   uuid;
  v_snap_id     uuid;
  v_schema      text;
  v_files       jsonb;
  v_manifest    jsonb;
begin
  if p_workspace_id is null or p_artifact is null or jsonb_typeof(p_artifact) <> 'object' then
    raise exception '[DESK_VALIDATION] workspace_id and artifact JSON object are required' using errcode = '22023';
  end if;

  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id
  for share;

  if not found or v_ws.kind <> 'demo' or v_ws.retired_at is not null then
    raise exception '[DESK_FORBIDDEN] Maintenance artifact store targets only an active demo workspace'
      using errcode = '42501';
  end if;

  if coalesce(p_artifact->>'package_kind', '') <> 'call_only'
     or nullif(btrim(coalesce(p_artifact->>'batch_id', '')), '') is not null then
    raise exception '[DESK_VALIDATION] Maintenance artifact store permits call_only artifacts only'
      using errcode = '22023';
  end if;

  v_policy_id := (p_artifact->>'policy_id')::uuid;
  v_snap_id := (p_artifact->>'call_snapshot_id')::uuid;
  v_schema := coalesce(nullif(btrim(coalesce(p_artifact->>'schema_version', '')), ''), 'desk-export/1');
  v_files := p_artifact->'files';
  v_manifest := p_artifact->'manifest';

  if v_policy_id is distinct from v_ws.current_policy_id or v_snap_id is null
     or v_files is null or v_manifest is null then
    raise exception '[DESK_CONFLICT] Maintenance artifact does not match active workspace current policy'
      using errcode = '55000';
  end if;

  select id
  into v_art_id
  from public.export_artifacts
  where workspace_id = p_workspace_id
    and package_kind = 'call_only'
    and batch_id is null
    and policy_id = v_policy_id
    and call_snapshot_id = v_snap_id
    and schema_version = v_schema
    and coalesce((manifest->'historical_policy') = 'true'::jsonb, false) = false
  limit 1;

  if found then
    return v_art_id;
  end if;

  insert into public.export_artifacts (
    workspace_id,
    id,
    package_kind,
    batch_id,
    policy_id,
    call_snapshot_id,
    schema_version,
    files,
    manifest
  ) values (
    p_workspace_id,
    coalesce(nullif(btrim(coalesce(p_artifact->>'id', '')), '')::uuid, pg_catalog.gen_random_uuid()),
    'call_only',
    null,
    v_policy_id,
    v_snap_id,
    v_schema,
    v_files,
    v_manifest
  )
  returning id into v_art_id;

  return v_art_id;
end;
$$;

-- -----------------------------------------------------------------------------
-- 7. Ownership and strict least-privilege grants
-- -----------------------------------------------------------------------------
alter function public.desk_canonical_json_text(text) owner to desk_owner;
alter function public.desk_canonical_json_float(jsonb) owner to desk_owner;
alter function public.desk_call_snapshot_content_hash(uuid, date, uuid, integer, text, integer, text, jsonb) owner to desk_owner;
alter function public.desk_publish_run(uuid, jsonb, uuid, uuid) owner to desk_owner;
alter function public.desk_claim_job(uuid) owner to desk_owner;
alter function public.desk_complete_job(uuid, text, text) owner to desk_owner;
alter function public.desk_check_rate_limit(uuid, uuid, text, integer, integer, timestamptz) owner to desk_owner;
alter function public.desk_rotate_demo(timestamptz) owner to desk_owner;
alter function public.desk_purge_retired_demo(timestamptz) owner to desk_owner;
alter function public.desk_maintenance_read_export_inputs(uuid) owner to desk_owner;
alter function public.desk_maintenance_store_call_artifact(uuid, jsonb) owner to desk_owner;

revoke all on function public.desk_canonical_json_text(text) from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_canonical_json_float(jsonb) from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_call_snapshot_content_hash(uuid, date, uuid, integer, text, integer, text, jsonb) from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_publish_run(uuid, jsonb, uuid, uuid) from public, anon, authenticated, desk_maintenance;
revoke all on function public.desk_claim_job(uuid) from public, anon, authenticated, desk_maintenance;
revoke all on function public.desk_complete_job(uuid, text, text) from public, anon, authenticated, desk_maintenance;
revoke all on function public.desk_check_rate_limit(uuid, uuid, text, integer, integer, timestamptz) from public, anon, authenticated, desk_maintenance;

grant execute on function public.desk_publish_run(uuid, jsonb, uuid, uuid) to service_role;
grant execute on function public.desk_claim_job(uuid) to service_role;
grant execute on function public.desk_complete_job(uuid, text, text) to service_role;
grant execute on function public.desk_check_rate_limit(uuid, uuid, text, integer, integer, timestamptz) to service_role;

-- Maintenance procedures are executable ONLY by desk_owner and dedicated desk_maintenance role
-- (never executable by service_role, anon, authenticated, or public).
revoke all on function public.desk_rotate_demo(timestamptz) from public, anon, authenticated, service_role;
revoke all on function public.desk_purge_retired_demo(timestamptz) from public, anon, authenticated, service_role;
revoke all on function public.desk_maintenance_read_export_inputs(uuid) from public, anon, authenticated, service_role;
revoke all on function public.desk_maintenance_store_call_artifact(uuid, jsonb) from public, anon, authenticated, service_role;

grant execute on function public.desk_rotate_demo(timestamptz) to desk_maintenance;
grant execute on function public.desk_purge_retired_demo(timestamptz) to desk_maintenance;
grant execute on function public.desk_maintenance_read_export_inputs(uuid) to desk_maintenance;
grant execute on function public.desk_maintenance_store_call_artifact(uuid, jsonb) to desk_maintenance;

commit;

-- Phase 4 Task 2: Daily AI Risk Memo schema, immutable revisions, maker/checker RPCs,
-- nightly demo rotation cloning, and 7-day retention purge integration.
-- Apply after 20261216_desk_lifecycle.sql. Idempotent, no live execution.
begin;

-- -----------------------------------------------------------------------------
-- 1. Memo & immutable memo revision tables (workspace-scoped composite PK/FKs)
-- -----------------------------------------------------------------------------
create table if not exists public.memos (
  workspace_id      uuid        not null references public.workspaces (id),
  id                uuid        not null default pg_catalog.gen_random_uuid(),
  as_of             date        not null,
  run_id            uuid        not null,
  policy_id         uuid        not null,
  revision          integer     not null default 1 check (revision >= 1),
  status            text        not null check (status in ('draft', 'submitted', 'approved', 'rejected', 'superseded')),
  source_kind       text        not null check (source_kind in ('deterministic_template', 'gemini', 'maker_edit')),
  title             text        not null check (length(btrim(title)) > 0 and title !~ '^[[:space:]]*$'),
  sections          jsonb       not null default '[]'::jsonb check (jsonb_typeof(sections) = 'array'),
  rendered_markdown text        not null check (length(btrim(rendered_markdown)) > 0 and rendered_markdown !~ '^[[:space:]]*$'),
  citations         jsonb       not null default '[]'::jsonb check (jsonb_typeof(citations) = 'array'),
  allowed_numbers   jsonb       not null default '[]'::jsonb check (jsonb_typeof(allowed_numbers) = 'array'),
  guard_meta        jsonb       not null default '{}'::jsonb check (jsonb_typeof(guard_meta) = 'object'),
  prompt_hash       text        not null check (length(btrim(prompt_hash)) > 0 and prompt_hash !~ '^[[:space:]]*$'),
  maker_id          uuid,
  checker_id        uuid,
  checker_reason    text,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  submitted_at      timestamptz,
  reviewed_at       timestamptz,
  primary key (workspace_id, id),
  foreign key (workspace_id, run_id) references public.desk_runs (workspace_id, id),
  foreign key (workspace_id, policy_id) references public.policy_versions (workspace_id, id),
  constraint chk_memos_no_self_check check (checker_id is null or checker_id <> maker_id),
  constraint chk_memos_reject_requires_reason check (
    status <> 'rejected' or (
      checker_reason is not null
      and length(btrim(checker_reason)) > 0
      and checker_reason !~ '^[[:space:]]*$'
    )
  )
);

create unique index if not exists uq_memos_active_workspace_as_of
  on public.memos (workspace_id, as_of)
  where status in ('draft', 'submitted', 'approved');

create index if not exists ix_memos_workspace_as_of_rev_id
  on public.memos (workspace_id, as_of desc, revision desc, id asc);

create table if not exists public.memo_revisions (
  workspace_id      uuid        not null references public.workspaces (id),
  id                uuid        not null default pg_catalog.gen_random_uuid(),
  memo_id           uuid        not null,
  revision          integer     not null check (revision >= 1),
  editor_id         uuid        not null,
  editor_role       text        not null check (editor_role in ('maker', 'checker', 'visitor', 'system', 'maintenance')),
  source_kind       text        not null check (source_kind in ('deterministic_template', 'gemini', 'maker_edit')),
  sections          jsonb       not null default '[]'::jsonb check (jsonb_typeof(sections) = 'array'),
  rendered_markdown text        not null check (length(btrim(rendered_markdown)) > 0 and rendered_markdown !~ '^[[:space:]]*$'),
  citations         jsonb       not null default '[]'::jsonb check (jsonb_typeof(citations) = 'array'),
  guard_meta        jsonb       not null default '{}'::jsonb check (jsonb_typeof(guard_meta) = 'object'),
  edit_note         text,
  created_at        timestamptz not null default now(),
  primary key (workspace_id, id),
  unique (workspace_id, memo_id, revision),
  foreign key (workspace_id, memo_id) references public.memos (workspace_id, id)
);

create index if not exists ix_memo_revisions_workspace_memo_rev
  on public.memo_revisions (workspace_id, memo_id, revision desc, id asc);

-- -----------------------------------------------------------------------------
-- 2. Append-only immutability triggers on public.memo_revisions (SQLSTATE 55000)
-- -----------------------------------------------------------------------------
create or replace function public.desk_reject_memo_revision_mutation()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  if tg_op = 'UPDATE' then
    raise exception 'Immutable desk record: % on %.% is prohibited',
      tg_op, tg_table_schema, tg_table_name
      using errcode = '55000';
  end if;

  -- Whole-workspace retention purge of an expired retired demo workspace may delete
  -- its memo_revisions rows ONLY as desk_owner AFTER the workspace's audit partition is dropped.
  if tg_op = 'DELETE' then
    if current_user = 'desk_owner'
       and exists (
         select 1
         from public.workspaces w
         where w.id = old.workspace_id
           and w.kind = 'demo'
           and w.retired_at is not null
       )
       and to_regclass(format('public.%I', 'audit_log_ws_' || replace(old.workspace_id::text, '-', ''))) is null then
      return old;
    end if;
    raise exception 'Immutable desk record: % on %.% is prohibited',
      tg_op, tg_table_schema, tg_table_name
      using errcode = '55000';
  end if;

  return old;
end;
$$;

do $$
begin
  if not exists (
    select 1 from pg_catalog.pg_trigger
    where tgrelid = 'public.memo_revisions'::regclass
      and tgname = 'trg_memo_revisions_immutable'
      and not tgisinternal
  ) then
    create trigger trg_memo_revisions_immutable
      before update or delete on public.memo_revisions
      for each row
      execute function public.desk_reject_memo_revision_mutation();
  end if;

  if not exists (
    select 1 from pg_catalog.pg_trigger
    where tgrelid = 'public.memo_revisions'::regclass
      and tgname = 'trg_memo_revisions_no_truncate'
      and not tgisinternal
  ) then
    create trigger trg_memo_revisions_no_truncate
      before truncate on public.memo_revisions
      for each statement
      execute function public.desk_reject_mutation();
  end if;
end
$$;

-- -----------------------------------------------------------------------------
-- 2b. Memo contract validators (owner-only internal helpers)
-- -----------------------------------------------------------------------------
-- Strip leading/trailing whitespace consistently with Python str.strip()
-- (ASCII spaces, tabs, CR/LF/FF/VT, POSIX [[:space:]], and Unicode whitespace).
create or replace function public.desk_strip_ws(p_text text)
returns text
language sql
immutable
security definer
set search_path = pg_catalog, public
as $$
  select case
    when p_text is null then null
    else pg_catalog.regexp_replace(
      pg_catalog.btrim(
        p_text,
        E' \t\n\r\f' || pg_catalog.chr(11)
          || pg_catalog.chr(28)
          || pg_catalog.chr(29)
          || pg_catalog.chr(30)
          || pg_catalog.chr(31)
          || pg_catalog.chr(133)
          || pg_catalog.chr(160)
          || pg_catalog.chr(5760)
          || pg_catalog.chr(8192)
          || pg_catalog.chr(8193)
          || pg_catalog.chr(8194)
          || pg_catalog.chr(8195)
          || pg_catalog.chr(8196)
          || pg_catalog.chr(8197)
          || pg_catalog.chr(8198)
          || pg_catalog.chr(8199)
          || pg_catalog.chr(8200)
          || pg_catalog.chr(8201)
          || pg_catalog.chr(8202)
          || pg_catalog.chr(8232)
          || pg_catalog.chr(8233)
          || pg_catalog.chr(8239)
          || pg_catalog.chr(8287)
          || pg_catalog.chr(12288)
      ),
      '^[[:space:]]+|[[:space:]]+$',
      '',
      'g'
    )
  end;
$$;

create or replace function public.desk_validate_memo_guard_meta(
  p_guard_meta jsonb
)
returns jsonb
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_key              text;
  v_source           text;
  v_guard_passed     boolean := true;
  v_repaired         boolean := false;
  v_rejected_numbers jsonb := '[]'::jsonb;
  v_citation_errors  jsonb := '[]'::jsonb;
  v_missing_sections jsonb := '[]'::jsonb;
  v_mode_used        text := 'bm25';
  v_arr_key          text;
  v_arr_val          jsonb;
  v_elem             record;
begin
  if p_guard_meta is null or jsonb_typeof(p_guard_meta) <> 'object' then
    raise exception '[DESK_VALIDATION] guard_meta must be a JSON object'
      using errcode = '22023';
  end if;

  for v_key in select jsonb_object_keys(p_guard_meta) loop
    if v_key not in (
      'source',
      'guard_passed',
      'repaired',
      'rejected_numbers',
      'citation_errors',
      'missing_sections',
      'mode_used'
    ) then
      raise exception '[DESK_VALIDATION] Unknown guard_meta field: %', v_key
        using errcode = '22023';
    end if;
  end loop;

  if not (p_guard_meta ? 'source')
     or jsonb_typeof(p_guard_meta->'source') <> 'string'
     or nullif(public.desk_strip_ws(p_guard_meta->>'source'), '') is null then
    raise exception '[DESK_VALIDATION] guard_meta.source must be a non-empty string'
      using errcode = '22023';
  end if;
  v_source := public.desk_strip_ws(p_guard_meta->>'source');

  if p_guard_meta ? 'guard_passed' then
    if jsonb_typeof(p_guard_meta->'guard_passed') <> 'boolean' then
      raise exception '[DESK_VALIDATION] guard_meta.guard_passed must be a boolean'
        using errcode = '22023';
    end if;
    v_guard_passed := (p_guard_meta->>'guard_passed')::boolean;
  end if;

  if p_guard_meta ? 'repaired' then
    if jsonb_typeof(p_guard_meta->'repaired') <> 'boolean' then
      raise exception '[DESK_VALIDATION] guard_meta.repaired must be a boolean'
        using errcode = '22023';
    end if;
    v_repaired := (p_guard_meta->>'repaired')::boolean;
  end if;

  foreach v_arr_key in array array['rejected_numbers', 'citation_errors', 'missing_sections'] loop
    if p_guard_meta ? v_arr_key then
      v_arr_val := p_guard_meta->v_arr_key;
      if jsonb_typeof(v_arr_val) <> 'array' then
        raise exception '[DESK_VALIDATION] guard_meta.% must be a JSON array of strings', v_arr_key
          using errcode = '22023';
      end if;
      for v_elem in select elem from jsonb_array_elements(v_arr_val) as t(elem) loop
        if jsonb_typeof(v_elem.elem) <> 'string' then
          raise exception '[DESK_VALIDATION] guard_meta.% elements must be strings', v_arr_key
            using errcode = '22023';
        end if;
      end loop;
      if v_arr_key = 'rejected_numbers' then
        v_rejected_numbers := v_arr_val;
      elsif v_arr_key = 'citation_errors' then
        v_citation_errors := v_arr_val;
      else
        v_missing_sections := v_arr_val;
      end if;
    end if;
  end loop;

  if p_guard_meta ? 'mode_used' then
    if jsonb_typeof(p_guard_meta->'mode_used') <> 'string'
       or nullif(public.desk_strip_ws(p_guard_meta->>'mode_used'), '') is null then
      raise exception '[DESK_VALIDATION] guard_meta.mode_used must be a non-empty string'
        using errcode = '22023';
    end if;
    v_mode_used := public.desk_strip_ws(p_guard_meta->>'mode_used');
  end if;

  return jsonb_build_object(
    'source', v_source,
    'guard_passed', v_guard_passed,
    'repaired', v_repaired,
    'rejected_numbers', v_rejected_numbers,
    'citation_errors', v_citation_errors,
    'missing_sections', v_missing_sections,
    'mode_used', v_mode_used
  );
end;
$$;

create or replace function public.desk_validate_memo_sections(
  p_sections jsonb
)
returns jsonb
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_elem record;
  v_key  text;
begin
  if p_sections is null or jsonb_typeof(p_sections) <> 'array' or jsonb_array_length(p_sections) = 0 then
    raise exception '[DESK_VALIDATION] Memo sections must be a non-empty JSON array'
      using errcode = '22023';
  end if;

  for v_elem in select elem from jsonb_array_elements(p_sections) as t(elem) loop
    if jsonb_typeof(v_elem.elem) <> 'object' then
      raise exception '[DESK_VALIDATION] Each memo section must be a JSON object'
        using errcode = '22023';
    end if;

    for v_key in select jsonb_object_keys(v_elem.elem) loop
      if v_key not in ('id', 'title', 'body') then
        raise exception '[DESK_VALIDATION] Unknown memo section field: %', v_key
          using errcode = '22023';
      end if;
    end loop;

    if not (v_elem.elem ? 'id') or jsonb_typeof(v_elem.elem->'id') <> 'string'
       or nullif(public.desk_strip_ws(v_elem.elem->>'id'), '') is null
       or not (v_elem.elem ? 'title') or jsonb_typeof(v_elem.elem->'title') <> 'string'
       or nullif(public.desk_strip_ws(v_elem.elem->>'title'), '') is null
       or not (v_elem.elem ? 'body') or jsonb_typeof(v_elem.elem->'body') <> 'string'
       or nullif(public.desk_strip_ws(v_elem.elem->>'body'), '') is null then
      raise exception '[DESK_VALIDATION] Each memo section requires non-empty string id, title, and body'
        using errcode = '22023';
    end if;
  end loop;

  return p_sections;
end;
$$;

create or replace function public.desk_validate_memo_citations(
  p_citations jsonb
)
returns jsonb
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_elem    record;
  v_key     text;
  v_opt_str text;
  v_opt_int text;
begin
  if p_citations is null or jsonb_typeof(p_citations) <> 'array' then
    raise exception '[DESK_VALIDATION] Memo citations must be a JSON array'
      using errcode = '22023';
  end if;

  for v_elem in select elem from jsonb_array_elements(p_citations) as t(elem) loop
    if jsonb_typeof(v_elem.elem) <> 'object' then
      raise exception '[DESK_VALIDATION] Each memo citation must be a JSON object'
        using errcode = '22023';
    end if;

    for v_key in select jsonb_object_keys(v_elem.elem) loop
      if v_key not in (
        'ref',
        'chunk_id',
        'doc_id',
        'citation',
        'doc_title',
        'doc_number',
        'issuer',
        'url',
        'accessed',
        'status_note',
        'text',
        'score',
        'bm25_rank',
        'vector_rank'
      ) then
        raise exception '[DESK_VALIDATION] Unknown memo citation field: %', v_key
          using errcode = '22023';
      end if;
    end loop;

    if not (v_elem.elem ? 'ref')
       or jsonb_typeof(v_elem.elem->'ref') <> 'number'
       or (v_elem.elem->>'ref') !~ '^[0-9]+$' then
      raise exception '[DESK_VALIDATION] Each memo citation requires integer ref >= 1'
        using errcode = '22023';
    end if;
    begin
      if (v_elem.elem->>'ref')::integer < 1 then
        raise exception '[DESK_VALIDATION] Each memo citation requires integer ref >= 1'
          using errcode = '22023';
      end if;
    exception when numeric_value_out_of_range then
      raise exception '[DESK_VALIDATION] Memo citation ref is out of range'
        using errcode = '22023';
    end;

    if not (v_elem.elem ? 'chunk_id') or jsonb_typeof(v_elem.elem->'chunk_id') <> 'string'
       or nullif(public.desk_strip_ws(v_elem.elem->>'chunk_id'), '') is null
       or not (v_elem.elem ? 'citation') or jsonb_typeof(v_elem.elem->'citation') <> 'string'
       or nullif(public.desk_strip_ws(v_elem.elem->>'citation'), '') is null then
      raise exception '[DESK_VALIDATION] Each memo citation requires non-empty string chunk_id and citation'
        using errcode = '22023';
    end if;

    foreach v_opt_str in array array[
      'doc_id', 'doc_title', 'doc_number', 'issuer', 'url', 'accessed', 'status_note', 'text'
    ] loop
      if v_elem.elem ? v_opt_str and v_elem.elem->v_opt_str <> 'null'::jsonb
         and jsonb_typeof(v_elem.elem->v_opt_str) <> 'string' then
        raise exception '[DESK_VALIDATION] Memo citation % must be a string or null', v_opt_str
          using errcode = '22023';
      end if;
    end loop;

    if v_elem.elem ? 'score' and v_elem.elem->'score' <> 'null'::jsonb
       and jsonb_typeof(v_elem.elem->'score') <> 'number' then
      raise exception '[DESK_VALIDATION] Memo citation score must be a number or null'
        using errcode = '22023';
    end if;

    foreach v_opt_int in array array['bm25_rank', 'vector_rank'] loop
      if v_elem.elem ? v_opt_int and v_elem.elem->v_opt_int <> 'null'::jsonb then
        if jsonb_typeof(v_elem.elem->v_opt_int) <> 'number'
           or (v_elem.elem->>v_opt_int) !~ '^-?[0-9]+$' then
          raise exception '[DESK_VALIDATION] Memo citation % must be an integer or null', v_opt_int
            using errcode = '22023';
        end if;
      end if;
    end loop;
  end loop;

  return p_citations;
end;
$$;

create or replace function public.desk_validate_memo_allowed_numbers(
  p_allowed_numbers jsonb
)
returns jsonb
language plpgsql
immutable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_elem record;
begin
  if p_allowed_numbers is null or jsonb_typeof(p_allowed_numbers) <> 'array' then
    raise exception '[DESK_VALIDATION] Memo allowed_numbers must be a JSON array of strings'
      using errcode = '22023';
  end if;

  for v_elem in select elem from jsonb_array_elements(p_allowed_numbers) as t(elem) loop
    if jsonb_typeof(v_elem.elem) <> 'string' then
      raise exception '[DESK_VALIDATION] Memo allowed_numbers elements must be strings'
        using errcode = '22023';
    end if;
  end loop;

  return p_allowed_numbers;
end;
$$;

-- -----------------------------------------------------------------------------
-- 3. Idempotent daily memo publisher (system or demo workspace)
-- -----------------------------------------------------------------------------
create or replace function public.desk_publish_memo(
  p_workspace_id uuid,
  p_payload jsonb
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_system_actor_id   constant uuid := '00000000-0000-0000-0000-000000000001'::uuid;
  v_ws                public.workspaces%rowtype;
  v_run               public.desk_runs%rowtype;
  v_policy            public.policy_versions%rowtype;
  v_policy_approved_date date;
  v_active_demo_id    uuid;
  v_as_of             date;
  v_run_id            uuid;
  v_policy_id         uuid;
  v_source_kind       text;
  v_title             text;
  v_sections          jsonb;
  v_rendered_markdown text;
  v_citations         jsonb;
  v_allowed_numbers   jsonb;
  v_guard_meta        jsonb;
  v_prompt_hash       text;
  v_actor_id          uuid;
  v_actor_role        text;
  v_member_role       text;
  v_edit_note         text;
  v_request_id        uuid;
  v_idempotency_key   uuid;
  v_req_fingerprint   jsonb;
  v_payload_hash      text;
  v_idem              public.desk_transition_idempotency%rowtype;
  v_protected         public.memos%rowtype;
  v_existing          public.memos%rowtype;
  v_sup               public.memos%rowtype;
  v_sup_updated       public.memos%rowtype;
  v_sup_rev           public.memo_revisions%rowtype;
  v_sup_old_status    text;
  v_sup_old_rev       integer;
  v_sup_event_id      uuid;
  v_superseded_ids    text[] := array[]::text[];
  v_audit_event_ids   text[] := array[]::text[];
  v_new_memo_id       uuid := pg_catalog.gen_random_uuid();
  v_memo              public.memos%rowtype;
  v_rev               public.memo_revisions%rowtype;
  v_event_id          uuid;
  v_response          jsonb;
begin
  if p_workspace_id is null or p_payload is null or jsonb_typeof(p_payload) <> 'object' then
    raise exception '[DESK_VALIDATION] desk_publish_memo requires workspace_id and a JSON object payload'
      using errcode = '22023';
  end if;

  select *
  into v_ws
  from public.workspaces
  where id = p_workspace_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown workspace_id: %', p_workspace_id
      using errcode = 'P0002';
  end if;

  if v_ws.retired_at is not null then
    select id
    into v_active_demo_id
    from public.workspaces
    where kind = 'demo'
      and retired_at is null
    order by generation desc, id asc
    limit 1;

    raise exception '[DESK_CONFLICT] Workspace % is retired and cannot accept published memos', p_workspace_id
      using errcode = '55000',
            hint = case
              when v_active_demo_id is not null then 'active_workspace_id=' || v_active_demo_id::text
              else ''
            end;
  end if;

  begin
    v_request_id := coalesce(
      nullif(btrim(coalesce(p_payload->>'request_id', '')), '')::uuid,
      pg_catalog.gen_random_uuid()
    );
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid request_id UUID' using errcode = '22023';
  end;

  begin
    v_idempotency_key := case
      when p_payload ? 'idempotency_key' and p_payload->'idempotency_key' <> 'null'::jsonb
        then nullif(btrim(p_payload->>'idempotency_key'), '')::uuid
      else null
    end;
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid idempotency_key UUID' using errcode = '22023';
  end;

  begin
    v_as_of := (p_payload->>'as_of')::date;
  exception when invalid_text_representation or datetime_field_overflow then
    raise exception '[DESK_VALIDATION] Invalid or missing as_of date' using errcode = '22023';
  end;
  if v_as_of is null then
    raise exception '[DESK_VALIDATION] desk_publish_memo requires as_of date' using errcode = '22023';
  end if;

  begin
    v_run_id := coalesce(
      nullif(btrim(coalesce(p_payload->>'run_id', '')), '')::uuid,
      v_ws.source_run_id
    );
    v_policy_id := coalesce(
      nullif(btrim(coalesce(p_payload->>'policy_id', '')), '')::uuid,
      v_ws.current_policy_id
    );
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid run_id or policy_id UUID' using errcode = '22023';
  end;

  if v_run_id is null or v_policy_id is null then
    raise exception '[DESK_VALIDATION] desk_publish_memo requires run_id and policy_id' using errcode = '22023';
  end if;

  select *
  into v_run
  from public.desk_runs
  where workspace_id = p_workspace_id
    and id = v_run_id;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown run_id % in workspace %', v_run_id, p_workspace_id
      using errcode = 'P0002';
  end if;

  if v_run.as_of > v_as_of then
    raise exception '[DESK_VALIDATION] Run as_of (%) exceeds memo cutoff as_of (%)', v_run.as_of, v_as_of
      using errcode = '22023';
  end if;

  select *
  into v_policy
  from public.policy_versions
  where workspace_id = p_workspace_id
    and id = v_policy_id;

  if not found then
    raise exception '[DESK_NOT_FOUND] Unknown policy_id % in workspace %', v_policy_id, p_workspace_id
      using errcode = 'P0002';
  end if;

  if v_policy.as_of > v_as_of then
    raise exception '[DESK_VALIDATION] Policy effective date as_of (%) exceeds memo cutoff as_of (%)',
      v_policy.as_of, v_as_of
      using errcode = '22023';
  end if;

  v_policy_approved_date := (v_policy.approved_at at time zone 'Asia/Ho_Chi_Minh')::date;
  if v_policy_approved_date > v_as_of then
    raise exception '[DESK_VALIDATION] Policy approval business date (%) exceeds memo cutoff as_of (%)',
      v_policy_approved_date, v_as_of
      using errcode = '22023';
  end if;

  v_source_kind := coalesce(nullif(public.desk_strip_ws(coalesce(p_payload->>'source_kind', '')), ''), 'deterministic_template');
  if v_source_kind not in ('deterministic_template', 'gemini') then
    raise exception '[DESK_VALIDATION] desk_publish_memo source_kind must be deterministic_template or gemini'
      using errcode = '22023';
  end if;

  v_title := nullif(public.desk_strip_ws(coalesce(p_payload->>'title', '')), '');
  v_sections := coalesce(p_payload->'sections', '[]'::jsonb);
  v_rendered_markdown := nullif(public.desk_strip_ws(coalesce(p_payload->>'rendered_markdown', '')), '');
  v_citations := coalesce(p_payload->'citations', '[]'::jsonb);
  v_allowed_numbers := coalesce(p_payload->'allowed_numbers', '[]'::jsonb);
  if p_payload ? 'guard_meta' then
    v_guard_meta := public.desk_validate_memo_guard_meta(p_payload->'guard_meta');
  else
    v_guard_meta := public.desk_validate_memo_guard_meta(jsonb_build_object('source', v_source_kind));
  end if;
  v_prompt_hash := nullif(public.desk_strip_ws(coalesce(p_payload->>'prompt_hash', '')), '');
  v_edit_note := nullif(public.desk_strip_ws(coalesce(p_payload->>'edit_note', '')), '');

  if v_title is null or v_rendered_markdown is null or v_prompt_hash is null then
    raise exception '[DESK_VALIDATION] desk_publish_memo requires non-empty title, rendered_markdown, and prompt_hash'
      using errcode = '22023';
  end if;

  v_sections := public.desk_validate_memo_sections(v_sections);
  v_citations := public.desk_validate_memo_citations(v_citations);
  v_allowed_numbers := public.desk_validate_memo_allowed_numbers(v_allowed_numbers);

  v_actor_role := coalesce(nullif(public.desk_strip_ws(coalesce(p_payload->>'actor_role', '')), ''), 'system');
  if v_actor_role not in ('system', 'maker', 'checker', 'maintenance') then
    raise exception '[DESK_VALIDATION] Unsupported actor_role for desk_publish_memo: %', v_actor_role
      using errcode = '22023';
  end if;

  begin
    v_actor_id := coalesce(
      nullif(btrim(coalesce(p_payload->>'actor_id', '')), '')::uuid,
      v_system_actor_id
    );
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid actor_id UUID' using errcode = '22023';
  end;

  if v_actor_role in ('maker', 'checker') then
    if v_ws.kind <> 'demo' then
      raise exception '[DESK_FORBIDDEN] System workspace is never browser-writable'
        using errcode = '42501';
    end if;
    select wm.role
    into v_member_role
    from public.workspace_members wm
    where wm.workspace_id = p_workspace_id
      and wm.user_id = v_actor_id;

    if not found or v_member_role <> v_actor_role then
      raise exception '[DESK_FORBIDDEN] Actor % does not hold role % in workspace %',
        v_actor_id, v_actor_role, p_workspace_id
        using errcode = '42501';
    end if;
  end if;

  if v_idempotency_key is not null then
    v_req_fingerprint := jsonb_build_object(
      'kind', 'publish_memo',
      'actor_id', v_actor_id::text,
      'actor_role', v_actor_role,
      'as_of', v_as_of::text,
      'run_id', v_run_id::text,
      'policy_id', v_policy_id::text,
      'source_kind', v_source_kind,
      'title', v_title,
      'sections', v_sections,
      'rendered_markdown', v_rendered_markdown,
      'citations', v_citations,
      'allowed_numbers', v_allowed_numbers,
      'guard_meta', v_guard_meta,
      'prompt_hash', v_prompt_hash,
      'edit_note', v_edit_note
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
  end if;

  -- Demo protection: never overwrite a submitted, approved, or maker-edited memo for the same date.
  if v_ws.kind = 'demo' then
    select *
    into v_protected
    from public.memos
    where workspace_id = p_workspace_id
      and as_of = v_as_of
      and (
        status in ('submitted', 'approved')
        or (status in ('draft', 'rejected') and source_kind = 'maker_edit')
      )
    order by updated_at desc, id asc
    limit 1
    for update;

    if found then
      v_response := jsonb_build_object(
        'workspace_id', p_workspace_id::text,
        'memo_id', v_protected.id::text,
        'memo', to_jsonb(v_protected),
        'revision_id', null,
        'created', false,
        'skipped', true,
        'replayed', true,
        'status_code', 200,
        'skip_reason', 'existing_demo_memo_protected',
        'audit_event_ids', '[]'::jsonb,
        'request_id', v_request_id::text
      );
      if v_idempotency_key is not null then
        insert into public.desk_transition_idempotency (
          workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
        ) values (
          p_workspace_id, v_idempotency_key, 'publish_memo', v_actor_id, v_payload_hash, v_response
        );
      end if;
      return v_response;
    end if;
  end if;

  -- Check existing active memo for (workspace_id, as_of).
  select *
  into v_existing
  from public.memos
  where workspace_id = p_workspace_id
    and as_of = v_as_of
    and status in ('draft', 'submitted', 'approved')
  for update;

  if found then
    -- Exact content match -> idempotent replay with zero duplicate rows or audit events.
    if v_existing.run_id = v_run_id
       and v_existing.policy_id = v_policy_id
       and v_existing.source_kind = v_source_kind
       and v_existing.title = v_title
       and v_existing.sections = v_sections
       and v_existing.rendered_markdown = v_rendered_markdown
       and v_existing.citations = v_citations
       and v_existing.allowed_numbers = v_allowed_numbers
       and v_existing.guard_meta = v_guard_meta
       and v_existing.prompt_hash = v_prompt_hash then
      v_response := jsonb_build_object(
        'workspace_id', p_workspace_id::text,
        'memo_id', v_existing.id::text,
        'memo', to_jsonb(v_existing),
        'revision_id', null,
        'created', false,
        'skipped', false,
        'replayed', true,
        'status_code', 200,
        'skip_reason', null,
        'audit_event_ids', '[]'::jsonb,
        'request_id', v_request_id::text
      );
      if v_idempotency_key is not null then
        insert into public.desk_transition_idempotency (
          workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
        ) values (
          p_workspace_id, v_idempotency_key, 'publish_memo', v_actor_id, v_payload_hash, v_response
        );
      end if;
      return v_response;
    end if;
  end if;

  -- Supersede any prior unedited active draft and any non-protected rejected memos for the same date,
  -- recording an immutable memo_revisions row and memo_superseded audit event for each transition.
  for v_sup in
    select *
    from public.memos
    where workspace_id = p_workspace_id
      and as_of = v_as_of
      and (
        (v_existing.id is not null and id = v_existing.id)
        or status = 'rejected'
      )
    order by created_at asc, id asc
    for update
  loop
    v_sup_old_status := v_sup.status;
    v_sup_old_rev := v_sup.revision;

    update public.memos
    set status = 'superseded',
        revision = v_sup.revision + 1,
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_sup.id
    returning * into v_sup_updated;

    insert into public.memo_revisions (
      workspace_id,
      memo_id,
      revision,
      editor_id,
      editor_role,
      source_kind,
      sections,
      rendered_markdown,
      citations,
      guard_meta,
      edit_note
    ) values (
      p_workspace_id,
      v_sup_updated.id,
      v_sup_updated.revision,
      v_actor_id,
      v_actor_role,
      v_sup_updated.source_kind,
      v_sup_updated.sections,
      v_sup_updated.rendered_markdown,
      v_sup_updated.citations,
      v_sup_updated.guard_meta,
      'superseded by republished memo ' || v_new_memo_id::text
    )
    returning * into v_sup_rev;

    v_sup_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'memo',
        'entity_id', v_sup_updated.id::text,
        'action', 'memo_superseded',
        'actor_id', v_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'status', v_sup_old_status,
          'revision', v_sup_old_rev
        ),
        'after_state', jsonb_build_object(
          'status', 'superseded',
          'revision', v_sup_updated.revision,
          'revision_id', v_sup_rev.id::text,
          'superseded_by_memo_id', v_new_memo_id::text
        ),
        'reason', coalesce(v_edit_note, 'superseded by republished daily memo'),
        'request_id', v_request_id::text
      )
    );

    v_superseded_ids := array_append(v_superseded_ids, v_sup_updated.id::text);
    v_audit_event_ids := array_append(v_audit_event_ids, v_sup_event_id::text);
  end loop;

  insert into public.memos (
    workspace_id,
    id,
    as_of,
    run_id,
    policy_id,
    revision,
    status,
    source_kind,
    title,
    sections,
    rendered_markdown,
    citations,
    allowed_numbers,
    guard_meta,
    prompt_hash,
    maker_id
  ) values (
    p_workspace_id,
    v_new_memo_id,
    v_as_of,
    v_run_id,
    v_policy_id,
    1,
    'draft',
    v_source_kind,
    v_title,
    v_sections,
    v_rendered_markdown,
    v_citations,
    v_allowed_numbers,
    v_guard_meta,
    v_prompt_hash,
    null
  )
  returning * into v_memo;

  insert into public.memo_revisions (
    workspace_id,
    memo_id,
    revision,
    editor_id,
    editor_role,
    source_kind,
    sections,
    rendered_markdown,
    citations,
    guard_meta,
    edit_note
  ) values (
    p_workspace_id,
    v_memo.id,
    1,
    v_actor_id,
    v_actor_role,
    v_source_kind,
    v_sections,
    v_rendered_markdown,
    v_citations,
    v_guard_meta,
    coalesce(v_edit_note, 'initial daily memo draft published')
  )
  returning * into v_rev;

  v_event_id := public.desk_append_audit(
    p_workspace_id,
    jsonb_build_object(
      'entity_type', 'memo',
      'entity_id', v_memo.id::text,
      'action', 'memo_published',
      'actor_id', v_actor_id::text,
      'actor_role', v_actor_role,
      'before_state', case
        when coalesce(array_length(v_superseded_ids, 1), 0) > 0 then jsonb_build_object(
          'superseded_memo_id', v_superseded_ids[1],
          'superseded_memo_ids', to_jsonb(v_superseded_ids)
        )
        else null
      end,
      'after_state', jsonb_build_object(
        'memo_id', v_memo.id::text,
        'revision_id', v_rev.id::text,
        'as_of', v_as_of::text,
        'run_id', v_run_id::text,
        'policy_id', v_policy_id::text,
        'revision', v_memo.revision,
        'status', v_memo.status,
        'source_kind', v_memo.source_kind,
        'title', v_memo.title,
        'prompt_hash', v_memo.prompt_hash,
        'section_count', jsonb_array_length(v_sections),
        'citation_count', jsonb_array_length(v_citations)
      ),
      'reason', coalesce(v_edit_note, 'daily risk memo published'),
      'request_id', v_request_id::text
    )
  );

  v_audit_event_ids := array_append(v_audit_event_ids, v_event_id::text);

  v_response := jsonb_build_object(
    'workspace_id', p_workspace_id::text,
    'memo_id', v_memo.id::text,
    'memo', to_jsonb(v_memo),
    'revision_id', v_rev.id::text,
    'created', true,
    'skipped', false,
    'replayed', false,
    'status_code', 201,
    'skip_reason', null,
    'audit_event_ids', to_jsonb(v_audit_event_ids),
    'request_id', v_request_id::text
  );

  if v_idempotency_key is not null then
    insert into public.desk_transition_idempotency (
      workspace_id, idempotency_key, command_kind, actor_id, payload_hash, response
    ) values (
      p_workspace_id, v_idempotency_key, 'publish_memo', v_actor_id, v_payload_hash, v_response
    );
  end if;

  return v_response;
end;
$$;

-- -----------------------------------------------------------------------------
-- 4. Maker/checker transactional memo state machine RPC
-- -----------------------------------------------------------------------------
create or replace function public.desk_memo_transition(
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
  v_memo              public.memos%rowtype;
  v_rev               public.memo_revisions%rowtype;
  v_old_status        text;
  v_old_revision      integer;
  v_old_source_kind   text;
  v_sections          jsonb;
  v_rendered_markdown text;
  v_guard_meta        jsonb;
  v_edit_note         text;
  v_action            text;
  v_reason            text;
  v_new_status        text;
  v_audit_action      text;
  v_event_id          uuid;
  v_response          jsonb;
begin
  if p_workspace_id is null or p_actor_id is null or p_command is null or jsonb_typeof(p_command) <> 'object' then
    raise exception '[DESK_VALIDATION] desk_memo_transition requires workspace_id, actor_id, and command JSON object'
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

  v_kind := nullif(btrim(coalesce(p_command->>'kind', '')), '');
  if v_kind is null or v_kind not in ('edit_memo', 'submit_memo', 'review_memo') then
    raise exception '[DESK_VALIDATION] Unsupported memo transition kind: %', coalesce(v_kind, '<null>')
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
    raise exception '[DESK_VALIDATION] Invalid idempotency_key UUID' using errcode = '22023';
  end;
  if v_idempotency_key is null then
    raise exception '[DESK_VALIDATION] idempotency_key is required' using errcode = '22023';
  end if;

  begin
    v_entity_id := nullif(btrim(coalesce(p_command->>'entity_id', '')), '')::uuid;
  exception when invalid_text_representation then
    raise exception '[DESK_VALIDATION] Invalid entity_id UUID' using errcode = '22023';
  end;
  if v_entity_id is null then
    raise exception '[DESK_VALIDATION] % requires entity_id', v_kind using errcode = '22023';
  end if;

  begin
    v_expected_revision := case
      when p_command ? 'expected_revision' and p_command->'expected_revision' <> 'null'::jsonb
        then (p_command->>'expected_revision')::integer
      else null
    end;
  exception when invalid_text_representation or numeric_value_out_of_range then
    raise exception '[DESK_VALIDATION] Invalid expected_revision integer' using errcode = '22023';
  end;
  if v_expected_revision is null or v_expected_revision < 1 then
    raise exception '[DESK_VALIDATION] % requires expected_revision >= 1', v_kind using errcode = '22023';
  end if;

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

  if v_kind in ('edit_memo', 'submit_memo') and v_actor_role <> 'maker' then
    raise exception '[DESK_FORBIDDEN] Transition % requires maker role (actor has %)', v_kind, v_actor_role
      using errcode = '42501';
  end if;

  if v_kind = 'review_memo' and v_actor_role <> 'checker' then
    raise exception '[DESK_FORBIDDEN] Transition % requires checker role (actor has %)', v_kind, v_actor_role
      using errcode = '42501';
  end if;

  -- Idempotency check (after locking workspace and validating actor role).
  v_req_fingerprint := jsonb_build_object(
    'kind', v_kind,
    'actor_id', p_actor_id::text,
    'entity_id', v_entity_id::text,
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

  select *
  into v_memo
  from public.memos
  where workspace_id = p_workspace_id
    and id = v_entity_id
  for update;

  if not found then
    raise exception '[DESK_NOT_FOUND] Memo % not found in workspace %', v_entity_id, p_workspace_id
      using errcode = 'P0002';
  end if;

  v_old_status := v_memo.status;
  v_old_revision := v_memo.revision;
  v_old_source_kind := v_memo.source_kind;

  -- ---------------------------------------------------------------------------
  -- 1. edit_memo (maker updates sections/prose on a draft or rejected memo)
  -- ---------------------------------------------------------------------------
  if v_kind = 'edit_memo' then
    if v_memo.revision <> v_expected_revision then
      raise exception '[DESK_CONFLICT] Stale memo revision: expected %, actual %', v_expected_revision, v_memo.revision
        using errcode = '55000';
    end if;

    if v_memo.status not in ('draft', 'rejected') then
      raise exception '[DESK_CONFLICT] Only draft or rejected memos can be edited (status=%)', v_memo.status
        using errcode = '55000';
    end if;

    if v_memo.status = 'rejected' and exists (
      select 1
      from public.memos other_m
      where other_m.workspace_id = p_workspace_id
        and other_m.as_of = v_memo.as_of
        and other_m.id <> v_memo.id
        and other_m.status in ('draft', 'submitted', 'approved')
    ) then
      raise exception '[DESK_CONFLICT] Another active memo already exists for %', v_memo.as_of
        using errcode = '55000';
    end if;

    if v_payload ? 'title' and v_payload->'title' <> 'null'::jsonb then
      raise exception '[DESK_VALIDATION] Memo title is immutable after publication and cannot be changed via edit_memo'
        using errcode = '22023';
    end if;

    v_sections := public.desk_validate_memo_sections(v_payload->'sections');

    if v_payload ? 'rendered_markdown' and v_payload->'rendered_markdown' <> 'null'::jsonb then
      v_rendered_markdown := nullif(public.desk_strip_ws(coalesce(v_payload->>'rendered_markdown', '')), '');
      if v_rendered_markdown is null then
        raise exception '[DESK_VALIDATION] rendered_markdown must be non-empty when provided'
          using errcode = '22023';
      end if;
    else
      select string_agg(
        '## ' || public.desk_strip_ws(elem->>'title') || E'\n\n' || public.desk_strip_ws(elem->>'body'),
        E'\n\n' order by ord
      )
      into v_rendered_markdown
      from jsonb_array_elements(v_sections) with ordinality as t(elem, ord);
    end if;

    if v_payload ? 'guard_meta' and v_payload->'guard_meta' <> 'null'::jsonb then
      v_guard_meta := public.desk_validate_memo_guard_meta(v_payload->'guard_meta');
    else
      v_guard_meta := public.desk_validate_memo_guard_meta(
        coalesce(v_memo.guard_meta, '{}'::jsonb) || jsonb_build_object('source', 'maker_edit')
      );
    end if;

    v_edit_note := case
      when v_payload ? 'edit_note' and v_payload->'edit_note' <> 'null'::jsonb
        then nullif(public.desk_strip_ws(v_payload->>'edit_note'), '')
      else null
    end;

    update public.memos
    set status = 'draft',
        revision = v_memo.revision + 1,
        source_kind = 'maker_edit',
        sections = v_sections,
        rendered_markdown = v_rendered_markdown,
        guard_meta = v_guard_meta,
        maker_id = p_actor_id,
        checker_id = null,
        checker_reason = null,
        submitted_at = null,
        reviewed_at = null,
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_memo.id
    returning * into v_memo;

    insert into public.memo_revisions (
      workspace_id,
      memo_id,
      revision,
      editor_id,
      editor_role,
      source_kind,
      sections,
      rendered_markdown,
      citations,
      guard_meta,
      edit_note
    ) values (
      p_workspace_id,
      v_memo.id,
      v_memo.revision,
      p_actor_id,
      v_actor_role,
      'maker_edit',
      v_memo.sections,
      v_memo.rendered_markdown,
      v_memo.citations,
      v_memo.guard_meta,
      v_edit_note
    )
    returning * into v_rev;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'memo',
        'entity_id', v_memo.id::text,
        'action', 'memo_edited',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'status', v_old_status,
          'revision', v_old_revision,
          'source_kind', v_old_source_kind
        ),
        'after_state', jsonb_build_object(
          'status', v_memo.status,
          'revision', v_memo.revision,
          'source_kind', v_memo.source_kind,
          'revision_id', v_rev.id::text,
          'maker_id', p_actor_id::text
        ),
        'reason', v_edit_note,
        'request_id', v_request_id::text
      )
    );

    v_response := jsonb_build_object(
      'workspace_id', p_workspace_id::text,
      'kind', v_kind,
      'status_code', 200,
      'replayed', false,
      'entity_type', 'memo',
      'entity_id', v_memo.id::text,
      'entity', to_jsonb(v_memo),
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
  -- 2. submit_memo (maker submits draft or rejected memo for checker review)
  -- ---------------------------------------------------------------------------
  if v_kind = 'submit_memo' then
    if v_memo.revision <> v_expected_revision then
      raise exception '[DESK_CONFLICT] Stale memo revision: expected %, actual %', v_expected_revision, v_memo.revision
        using errcode = '55000';
    end if;

    if v_memo.status not in ('draft', 'rejected') then
      raise exception '[DESK_CONFLICT] Only draft or rejected memos can be submitted (status=%)', v_memo.status
        using errcode = '55000';
    end if;

    if v_memo.status = 'rejected' and exists (
      select 1
      from public.memos other_m
      where other_m.workspace_id = p_workspace_id
        and other_m.as_of = v_memo.as_of
        and other_m.id <> v_memo.id
        and other_m.status in ('draft', 'submitted', 'approved')
    ) then
      raise exception '[DESK_CONFLICT] Another active memo already exists for %', v_memo.as_of
        using errcode = '55000';
    end if;

    v_edit_note := case
      when v_payload ? 'edit_note' and v_payload->'edit_note' <> 'null'::jsonb
        then nullif(public.desk_strip_ws(v_payload->>'edit_note'), '')
      when v_payload ? 'note' and v_payload->'note' <> 'null'::jsonb
        then nullif(public.desk_strip_ws(v_payload->>'note'), '')
      else null
    end;

    update public.memos
    set status = 'submitted',
        revision = v_memo.revision + 1,
        maker_id = p_actor_id,
        checker_id = null,
        checker_reason = null,
        reviewed_at = null,
        submitted_at = now(),
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_memo.id
    returning * into v_memo;

    insert into public.memo_revisions (
      workspace_id,
      memo_id,
      revision,
      editor_id,
      editor_role,
      source_kind,
      sections,
      rendered_markdown,
      citations,
      guard_meta,
      edit_note
    ) values (
      p_workspace_id,
      v_memo.id,
      v_memo.revision,
      p_actor_id,
      v_actor_role,
      v_memo.source_kind,
      v_memo.sections,
      v_memo.rendered_markdown,
      v_memo.citations,
      v_memo.guard_meta,
      coalesce(v_edit_note, 'submitted for checker review')
    )
    returning * into v_rev;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'memo',
        'entity_id', v_memo.id::text,
        'action', 'memo_submitted',
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'status', v_old_status,
          'revision', v_old_revision
        ),
        'after_state', jsonb_build_object(
          'status', 'submitted',
          'revision', v_memo.revision,
          'revision_id', v_rev.id::text,
          'maker_id', p_actor_id::text
        ),
        'reason', v_edit_note,
        'request_id', v_request_id::text
      )
    );

    v_response := jsonb_build_object(
      'workspace_id', p_workspace_id::text,
      'kind', v_kind,
      'status_code', 200,
      'replayed', false,
      'entity_type', 'memo',
      'entity_id', v_memo.id::text,
      'entity', to_jsonb(v_memo),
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
  -- 3. review_memo (checker approves or rejects a submitted memo atomically)
  -- ---------------------------------------------------------------------------
  if v_kind = 'review_memo' then
    v_action := lower(nullif(public.desk_strip_ws(coalesce(v_payload->>'action', '')), ''));
    if v_action is null or v_action not in ('approve', 'reject') then
      raise exception '[DESK_VALIDATION] Review action must be approve or reject'
        using errcode = '22023';
    end if;

    v_reason := case
      when v_payload ? 'reason' and v_payload->'reason' <> 'null'::jsonb
        then nullif(public.desk_strip_ws(v_payload->>'reason'), '')
      else null
    end;

    if v_action = 'reject' and (v_reason is null or v_reason ~ '^[[:space:]]*$') then
      raise exception '[DESK_VALIDATION] Rejecting a memo requires a non-whitespace reason'
        using errcode = '22023';
    end if;

    -- Self-check prohibition (enforced across current maker_id, immutable maker revisions,
    -- and the initial human publisher at revision 1 regardless of role, while preserving
    -- repeat reviews by independent checkers who only reviewed revision >= 2).
    if (v_memo.maker_id is not null and v_memo.maker_id = p_actor_id)
       or exists (
         select 1
         from public.memo_revisions mr
         where mr.workspace_id = p_workspace_id
           and mr.memo_id = v_memo.id
           and mr.editor_id = p_actor_id
           and (
             mr.editor_role = 'maker'
             or (mr.revision = 1 and mr.editor_role not in ('system', 'maintenance'))
           )
       ) then
      raise exception '[DESK_FORBIDDEN] Actor cannot check a memo they authored, published, edited, or submitted (%)', v_memo.id
        using errcode = '42501';
    end if;

    if v_memo.revision <> v_expected_revision then
      raise exception '[DESK_CONFLICT] Stale memo revision: expected %, actual %', v_expected_revision, v_memo.revision
        using errcode = '55000';
    end if;

    if v_memo.status <> 'submitted' then
      raise exception '[DESK_CONFLICT] Only submitted memos can be reviewed (status=%)', v_memo.status
        using errcode = '55000';
    end if;

    v_new_status := case when v_action = 'approve' then 'approved' else 'rejected' end;
    v_audit_action := case when v_action = 'approve' then 'memo_approved' else 'memo_rejected' end;

    update public.memos
    set status = v_new_status,
        revision = v_memo.revision + 1,
        checker_id = p_actor_id,
        checker_reason = v_reason,
        reviewed_at = now(),
        updated_at = now()
    where workspace_id = p_workspace_id
      and id = v_memo.id
    returning * into v_memo;

    insert into public.memo_revisions (
      workspace_id,
      memo_id,
      revision,
      editor_id,
      editor_role,
      source_kind,
      sections,
      rendered_markdown,
      citations,
      guard_meta,
      edit_note
    ) values (
      p_workspace_id,
      v_memo.id,
      v_memo.revision,
      p_actor_id,
      v_actor_role,
      v_memo.source_kind,
      v_memo.sections,
      v_memo.rendered_markdown,
      v_memo.citations,
      v_memo.guard_meta,
      coalesce(v_reason, 'checker ' || v_action)
    )
    returning * into v_rev;

    v_event_id := public.desk_append_audit(
      p_workspace_id,
      jsonb_build_object(
        'entity_type', 'memo',
        'entity_id', v_memo.id::text,
        'action', v_audit_action,
        'actor_id', p_actor_id::text,
        'actor_role', v_actor_role,
        'before_state', jsonb_build_object(
          'status', v_old_status,
          'revision', v_old_revision
        ),
        'after_state', jsonb_build_object(
          'status', v_memo.status,
          'revision', v_memo.revision,
          'revision_id', v_rev.id::text,
          'checker_id', p_actor_id::text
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
      'entity_type', 'memo',
      'entity_id', v_memo.id::text,
      'entity', to_jsonb(v_memo),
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

  raise exception '[DESK_VALIDATION] Unhandled memo transition kind: %', v_kind
    using errcode = '22023';
end;
$$;

-- -----------------------------------------------------------------------------
-- 5. Extend nightly demo rotation & 7-day retention purge to include memos
-- -----------------------------------------------------------------------------
create or replace function public.desk_rotate_demo(
  p_now timestamptz default null
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_maint_actor_id     constant uuid := '00000000-0000-0000-0000-000000000001'::uuid;
  v_now                timestamptz := coalesce(p_now, now());
  v_ict_date           date := (v_now at time zone 'Asia/Ho_Chi_Minh')::date;
  v_request_id         uuid := pg_catalog.gen_random_uuid();
  v_sys_ws             public.workspaces%rowtype;
  v_sys_run            public.desk_runs%rowtype;
  v_sys_policy         public.policy_versions%rowtype;
  v_sys_book           public.loan_books%rowtype;
  v_sys_snap           public.call_snapshots%rowtype;
  v_sys_memo           public.memos%rowtype;
  v_has_sys_book       boolean := false;
  v_has_sys_snap       boolean := false;
  v_has_sys_memo       boolean := false;
  v_old_demo           public.workspaces%rowtype;
  v_has_old_demo       boolean := false;
  v_member_source_ws   uuid := null;
  v_next_gen           integer;
  v_new_ws_id          uuid;
  v_new_run_id         uuid;
  v_new_policy_id      uuid;
  v_new_book_id        uuid := null;
  v_new_snap_id        uuid := null;
  v_new_snap_hash      text := null;
  v_new_memo_id        uuid := null;
  v_cloned_memo_source text := null;
  v_cloned_props       integer := 0;
begin
  -- Serialize concurrent demo rotations and retention purges across transactions.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('desk_demo_lifecycle'));

  -- Lock the single system workspace to read a consistent snapshot.
  select *
  into v_sys_ws
  from public.workspaces
  where kind = 'system'
  for share;

  if not found then
    raise exception '[DESK_CONFLICT] System workspace is not initialized; cannot rotate demo sandbox'
      using errcode = '55000';
  end if;

  if v_sys_ws.current_policy_id is null then
    raise exception '[DESK_CONFLICT] System workspace has no current_policy_id; cannot rotate demo sandbox'
      using errcode = '55000';
  end if;

  select *
  into v_sys_policy
  from public.policy_versions
  where workspace_id = v_sys_ws.id
    and id = v_sys_ws.current_policy_id;

  if not found then
    raise exception '[DESK_CONFLICT] System current policy % not found; cannot rotate demo sandbox',
      v_sys_ws.current_policy_id
      using errcode = '55000';
  end if;

  if v_sys_ws.source_run_id is not null then
    select *
    into v_sys_run
    from public.desk_runs
    where workspace_id = v_sys_ws.id
      and id = v_sys_ws.source_run_id;
  end if;
  if v_sys_run.id is null then
    select *
    into v_sys_run
    from public.desk_runs
    where workspace_id = v_sys_ws.id
    order by as_of desc, created_at desc, id asc
    limit 1;
  end if;
  if v_sys_run.id is null then
    raise exception '[DESK_CONFLICT] System workspace has no desk_runs; cannot rotate demo sandbox'
      using errcode = '55000';
  end if;

  -- Lock current active demo workspace (if any) and check idempotency for this ICT rotation date.
  select *
  into v_old_demo
  from public.workspaces
  where kind = 'demo'
    and retired_at is null
  for update;
  v_has_old_demo := found;

  if v_has_old_demo then
    if exists (
      select 1
      from public.audit_log
      where workspace_id = v_old_demo.id
        and entity_type = 'workspace'
        and entity_id = v_old_demo.id
        and action = 'workspace_rotated_from_system'
        and after_state->>'rotation_date_ict' = v_ict_date::text
    ) then
      return v_old_demo.id;
    end if;
    v_member_source_ws := v_old_demo.id;
  else
    select id
    into v_member_source_ws
    from public.workspaces
    where kind = 'demo'
    order by generation desc, created_at desc, id asc
    limit 1;
  end if;

  select coalesce(max(generation), 0) + 1
  into v_next_gen
  from public.workspaces
  where kind = 'demo';

  -- Insert new demo workspace temporarily retired while cloning so uq_workspaces_active_demo holds
  -- and any mid-clone failure rolls back completely leaving the old demo workspace active.
  insert into public.workspaces (kind, created_at, retired_at, generation)
  values ('demo', v_now, v_now, v_next_gen)
  returning id into v_new_ws_id;

  -- Carry forward demo workspace_members (maker/checker) without falsifying decisions or approvals.
  if v_member_source_ws is not null then
    insert into public.workspace_members (workspace_id, user_id, role, created_at)
    select v_new_ws_id, wm.user_id, wm.role, v_now
    from public.workspace_members wm
    where wm.workspace_id = v_member_source_ws;
  end if;

  -- Clone latest system desk_run with new UUID and explicit provenance.
  insert into public.desk_runs (
    workspace_id,
    as_of,
    input_hash,
    evidence,
    data_mode,
    model_version,
    config_hash,
    created_at
  ) values (
    v_new_ws_id,
    v_sys_run.as_of,
    v_sys_run.input_hash,
    coalesce(v_sys_run.evidence, '{}'::jsonb) || jsonb_build_object(
      'source_workspace_id', v_sys_ws.id::text,
      'source_run_id', v_sys_run.id::text,
      'cloned_at', v_now
    ),
    v_sys_run.data_mode,
    v_sys_run.model_version,
    v_sys_run.config_hash,
    v_now
  )
  returning id into v_new_run_id;

  -- Clone system current policy as version 1 with source_kind = 'cloned_system' (never impersonates checker).
  -- Preserve v_sys_policy.approved_at so call-list causal checks for v_sys_policy.as_of stay valid after rotation.
  insert into public.policy_versions (
    workspace_id,
    version,
    parent_id,
    batch_id,
    as_of,
    approved_by,
    approved_at,
    source_kind
  ) values (
    v_new_ws_id,
    1,
    null,
    null,
    v_sys_policy.as_of,
    null,
    v_sys_policy.approved_at,
    'cloned_system'
  )
  returning id into v_new_policy_id;

  insert into public.policy_items (workspace_id, policy_id, exchange, ticker, ratio_pct)
  select v_new_ws_id, v_new_policy_id, pi.exchange, pi.ticker, pi.ratio_pct
  from public.policy_items pi
  where pi.workspace_id = v_sys_ws.id
    and pi.policy_id = v_sys_policy.id;

  -- Clone active system proposals as fresh 'proposed' revision 1 rows (no falsified demo decisions).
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
    status,
    created_at,
    updated_at
  )
  select
    v_new_ws_id,
    p.ticker,
    p.exchange,
    p.as_of,
    1,
    null,
    v_new_policy_id,
    v_new_run_id,
    p.action,
    p.current_ratio_pct,
    p.proposed_ratio_pct,
    p.p_ineligible_next,
    p.reasons,
    'proposed',
    v_now,
    v_now
  from public.proposals p
  where p.workspace_id = v_sys_ws.id
    and p.status in ('proposed', 'decided', 'submitted');
  get diagnostics v_cloned_props = row_count;

  -- Clone system call snapshot + matching frozen synthetic loan book (if present).
  select *
  into v_sys_snap
  from public.call_snapshots
  where workspace_id = v_sys_ws.id
    and policy_id = v_sys_policy.id
  order by as_of desc, created_at desc, id asc
  limit 1;
  v_has_sys_snap := found;

  if v_has_sys_snap then
    select *
    into v_sys_book
    from public.loan_books
    where workspace_id = v_sys_ws.id
      and id = v_sys_snap.book_id;
    v_has_sys_book := found;
  else
    select *
    into v_sys_book
    from public.loan_books
    where workspace_id = v_sys_ws.id
    order by as_of desc, created_at desc, id asc
    limit 1;
    v_has_sys_book := found;
  end if;

  if v_has_sys_book then
    insert into public.loan_books (
      workspace_id,
      as_of,
      source_kind,
      seed,
      accounts,
      content_hash,
      created_at
    ) values (
      v_new_ws_id,
      v_sys_book.as_of,
      v_sys_book.source_kind,
      v_sys_book.seed,
      v_sys_book.accounts,
      v_sys_book.content_hash,
      v_now
    )
    returning id into v_new_book_id;
  end if;

  if v_has_sys_snap and v_new_book_id is not null then
    v_new_snap_hash := public.desk_call_snapshot_content_hash(
      v_new_ws_id,
      v_sys_snap.as_of,
      v_new_policy_id,
      1,
      v_sys_snap.ltv_basis,
      v_sys_snap.stress_sessions,
      v_sys_snap.data_mode,
      v_sys_snap.rows
    );

    insert into public.call_snapshots (
      workspace_id,
      as_of,
      policy_id,
      book_id,
      run_id,
      data_mode,
      rows,
      content_hash,
      ltv_basis,
      stress_sessions,
      source_content_hash,
      created_at
    ) values (
      v_new_ws_id,
      v_sys_snap.as_of,
      v_new_policy_id,
      v_new_book_id,
      v_new_run_id,
      v_sys_snap.data_mode,
      v_sys_snap.rows,
      v_new_snap_hash,
      v_sys_snap.ltv_basis,
      v_sys_snap.stress_sessions,
      v_sys_snap.content_hash,
      v_now
    )
    returning id into v_new_snap_id;
  end if;

  -- Clone latest system memo for v_sys_run.id + v_sys_policy.id as a fresh draft revision 1
  -- with maintenance provenance. Fail closed if an active memo for v_sys_run.id was generated under
  -- a different policy than v_sys_policy.id (never misrepresent the policy underlying memo figures).
  select *
  into v_sys_memo
  from public.memos
  where workspace_id = v_sys_ws.id
    and run_id = v_sys_run.id
    and policy_id = v_sys_policy.id
    and status in ('draft', 'submitted', 'approved')
  order by as_of desc, revision desc, created_at desc, id asc
  limit 1;
  v_has_sys_memo := found;

  if not v_has_sys_memo then
    select *
    into v_sys_memo
    from public.memos
    where workspace_id = v_sys_ws.id
      and run_id = v_sys_run.id
      and status in ('draft', 'submitted', 'approved')
    order by as_of desc, revision desc, created_at desc, id asc
    limit 1;

    if found and v_sys_memo.policy_id <> v_sys_policy.id then
      raise exception '[DESK_CONFLICT] System memo % references policy_id % which differs from current policy %; refusing to clone memo under mismatched policy',
        v_sys_memo.id, v_sys_memo.policy_id, v_sys_policy.id
        using errcode = '55000';
    end if;
  end if;

  if v_has_sys_memo then
    if v_sys_memo.policy_id <> v_sys_policy.id then
      raise exception '[DESK_CONFLICT] System memo % policy_id % does not match system current policy %',
        v_sys_memo.id, v_sys_memo.policy_id, v_sys_policy.id
        using errcode = '55000';
    end if;

    v_cloned_memo_source := case
      when v_sys_memo.source_kind = 'maker_edit' then 'deterministic_template'
      else v_sys_memo.source_kind
    end;

    insert into public.memos (
      workspace_id,
      as_of,
      run_id,
      policy_id,
      revision,
      status,
      source_kind,
      title,
      sections,
      rendered_markdown,
      citations,
      allowed_numbers,
      guard_meta,
      prompt_hash,
      maker_id,
      checker_id,
      checker_reason,
      created_at,
      updated_at,
      submitted_at,
      reviewed_at
    ) values (
      v_new_ws_id,
      v_sys_memo.as_of,
      v_new_run_id,
      v_new_policy_id,
      1,
      'draft',
      v_cloned_memo_source,
      v_sys_memo.title,
      v_sys_memo.sections,
      v_sys_memo.rendered_markdown,
      v_sys_memo.citations,
      v_sys_memo.allowed_numbers,
      v_sys_memo.guard_meta,
      v_sys_memo.prompt_hash,
      null,
      null,
      null,
      v_now,
      v_now,
      null,
      null
    )
    returning id into v_new_memo_id;

    insert into public.memo_revisions (
      workspace_id,
      memo_id,
      revision,
      editor_id,
      editor_role,
      source_kind,
      sections,
      rendered_markdown,
      citations,
      guard_meta,
      edit_note,
      created_at
    ) values (
      v_new_ws_id,
      v_new_memo_id,
      1,
      v_maint_actor_id,
      'maintenance',
      v_cloned_memo_source,
      v_sys_memo.sections,
      v_sys_memo.rendered_markdown,
      v_sys_memo.citations,
      v_sys_memo.guard_meta,
      'cloned from system memo ' || v_sys_memo.id::text,
      v_now
    );
  end if;

  -- Atomic active workspace swap: retire old demo workspace and activate new generation.
  if v_has_old_demo then
    update public.workspaces
    set retired_at = v_now
    where id = v_old_demo.id;

    -- Fail any open background jobs on the retiring demo workspace so recovery cron never wakes on them.
    update public.desk_jobs
    set status = 'failed',
        last_error = 'workspace retired during nightly demo rotation',
        updated_at = v_now
    where workspace_id = v_old_demo.id
      and status in ('queued', 'running');

    perform public.desk_append_audit(
      v_old_demo.id,
      jsonb_build_object(
        'entity_type', 'workspace',
        'entity_id', v_old_demo.id::text,
        'action', 'workspace_retired',
        'actor_id', v_maint_actor_id::text,
        'actor_role', 'maintenance',
        'before_state', jsonb_build_object('retired_at', null, 'generation', v_old_demo.generation),
        'after_state', jsonb_build_object(
          'retired_at', v_now,
          'generation', v_old_demo.generation,
          'replacement_workspace_id', v_new_ws_id::text,
          'replacement_generation', v_next_gen
        ),
        'reason', 'nightly demo sandbox rotation',
        'request_id', v_request_id::text,
        'created_at', v_now
      )
    );
  end if;

  update public.workspaces
  set retired_at = null,
      current_policy_id = v_new_policy_id,
      source_run_id = v_new_run_id
  where id = v_new_ws_id;

  -- Fresh audit genesis in new demo workspace (maintenance provenance; never impersonates checker/maker).
  perform public.desk_append_audit(
    v_new_ws_id,
    jsonb_build_object(
      'entity_type', 'workspace',
      'entity_id', v_new_ws_id::text,
      'action', 'workspace_rotated_from_system',
      'actor_id', v_maint_actor_id::text,
      'actor_role', 'maintenance',
      'before_state', null,
      'after_state', jsonb_build_object(
        'workspace_id', v_new_ws_id::text,
        'generation', v_next_gen,
        'rotation_date_ict', v_ict_date::text,
        'rotation_at', v_now,
        'source_workspace_id', v_sys_ws.id::text,
        'source_policy_id', v_sys_policy.id::text,
        'source_run_id', v_sys_run.id::text,
        'source_call_snapshot_id', case when v_has_sys_snap then v_sys_snap.id::text else null end,
        'source_call_snapshot_hash', case when v_has_sys_snap then v_sys_snap.content_hash else null end,
        'source_memo_id', case when v_has_sys_memo then v_sys_memo.id::text else null end,
        'cloned_policy_id', v_new_policy_id::text,
        'cloned_run_id', v_new_run_id::text,
        'cloned_book_id', case when v_new_book_id is not null then v_new_book_id::text else null end,
        'cloned_call_snapshot_id', case when v_new_snap_id is not null then v_new_snap_id::text else null end,
        'cloned_call_snapshot_hash', v_new_snap_hash,
        'cloned_memo_id', case when v_new_memo_id is not null then v_new_memo_id::text else null end,
        'cloned_proposal_count', v_cloned_props,
        'previous_demo_workspace_id', case when v_has_old_demo then v_old_demo.id::text else null end
      ),
      'reason', 'nightly demo sandbox rotation from system state',
      'request_id', v_request_id::text,
      'created_at', v_now
    )
  );

  perform public.desk_append_audit(
    v_new_ws_id,
    jsonb_build_object(
      'entity_type', 'policy',
      'entity_id', v_new_policy_id::text,
      'action', 'policy_cloned_from_system',
      'actor_id', v_maint_actor_id::text,
      'actor_role', 'maintenance',
      'before_state', null,
      'after_state', jsonb_build_object(
        'policy_id', v_new_policy_id::text,
        'version', 1,
        'source_kind', 'cloned_system',
        'source_workspace_id', v_sys_ws.id::text,
        'source_policy_id', v_sys_policy.id::text
      ),
      'reason', 'cloned baseline policy from system workspace; not human approval',
      'request_id', v_request_id::text,
      'created_at', v_now
    )
  );

  if v_has_sys_memo and v_new_memo_id is not null then
    perform public.desk_append_audit(
      v_new_ws_id,
      jsonb_build_object(
        'entity_type', 'memo',
        'entity_id', v_new_memo_id::text,
        'action', 'memo_cloned_from_system',
        'actor_id', v_maint_actor_id::text,
        'actor_role', 'maintenance',
        'before_state', null,
        'after_state', jsonb_build_object(
          'memo_id', v_new_memo_id::text,
          'as_of', v_sys_memo.as_of::text,
          'revision', 1,
          'status', 'draft',
          'source_kind', v_cloned_memo_source,
          'source_workspace_id', v_sys_ws.id::text,
          'source_memo_id', v_sys_memo.id::text,
          'source_run_id', v_sys_run.id::text
        ),
        'reason', 'cloned daily memo from system workspace; not human approval',
        'request_id', v_request_id::text,
        'created_at', v_now
      )
    );
  end if;

  return v_new_ws_id;
end;
$$;

create or replace function public.desk_purge_retired_demo(
  p_now timestamptz default null
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_now       timestamptz := coalesce(p_now, now());
  v_cutoff    timestamptz := v_now - interval '7 days';
  v_ws        record;
  v_part_name text;
  v_purged    integer := 0;
begin
  -- Serialize concurrent demo rotations and retention purges across transactions.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('desk_demo_lifecycle'));

  for v_ws in
    select id, kind, retired_at, generation
    from public.workspaces
    where kind = 'demo'
      and retired_at is not null
      and retired_at < v_cutoff
    order by retired_at asc, id asc
    for update
  loop
    -- Defensive check: never target system, active demo, or unexpired (< 7 days) workspaces.
    if v_ws.kind <> 'demo' or v_ws.retired_at is null or v_ws.retired_at >= v_cutoff then
      raise exception '[DESK_FORBIDDEN] Refusing to purge non-expired or non-demo workspace %', v_ws.id
        using errcode = '42501';
    end if;

    -- Whole-workspace retention: detach and drop ONLY the entire expired demo audit partition.
    -- Never executes UPDATE/DELETE on audit_log rows and never disables immutability triggers.
    v_part_name := 'audit_log_ws_' || replace(v_ws.id::text, '-', '');
    if exists (
      select 1
      from pg_catalog.pg_inherits i
      join pg_catalog.pg_class c on c.oid = i.inhrelid
      join pg_catalog.pg_namespace n on n.oid = c.relnamespace
      where i.inhparent = 'public.audit_log'::regclass
        and n.nspname = 'public'
        and c.relname = v_part_name
    ) then
      execute format('alter table public.audit_log detach partition public.%I', v_part_name);
      execute format('drop table public.%I', v_part_name);
    end if;

    update public.workspaces
    set current_policy_id = null,
        source_run_id = null
    where id = v_ws.id;

    delete from public.memo_revisions where workspace_id = v_ws.id;
    delete from public.memos where workspace_id = v_ws.id;
    delete from public.exports where workspace_id = v_ws.id;
    delete from public.export_artifacts where workspace_id = v_ws.id;
    delete from public.call_snapshots where workspace_id = v_ws.id;
    delete from public.loan_books where workspace_id = v_ws.id;
    delete from public.batch_items where workspace_id = v_ws.id;
    delete from public.decisions where workspace_id = v_ws.id;
    delete from public.proposals where workspace_id = v_ws.id;
    delete from public.batches where workspace_id = v_ws.id;
    delete from public.policy_items where workspace_id = v_ws.id;
    delete from public.policy_versions where workspace_id = v_ws.id;
    delete from public.desk_runs where workspace_id = v_ws.id;
    delete from public.desk_jobs where workspace_id = v_ws.id;
    delete from public.desk_rate_limits where workspace_id = v_ws.id;
    delete from public.desk_transition_idempotency where workspace_id = v_ws.id;
    delete from public.workspace_members where workspace_id = v_ws.id;
    delete from public.workspaces where id = v_ws.id;

    v_purged := v_purged + 1;
  end loop;

  return v_purged;
end;
$$;

-- -----------------------------------------------------------------------------
-- 6. Ownership, RLS, and strict least-privilege grants
-- -----------------------------------------------------------------------------
alter table public.memos          owner to desk_owner;
alter table public.memo_revisions owner to desk_owner;

alter table public.memos          enable row level security;
alter table public.memo_revisions enable row level security;

revoke all on table public.memos, public.memo_revisions
  from public, anon, authenticated, service_role, desk_maintenance;
grant select on table public.memos, public.memo_revisions to service_role;

alter function public.desk_reject_memo_revision_mutation() owner to desk_owner;
alter function public.desk_strip_ws(text) owner to desk_owner;
alter function public.desk_validate_memo_guard_meta(jsonb) owner to desk_owner;
alter function public.desk_validate_memo_sections(jsonb) owner to desk_owner;
alter function public.desk_validate_memo_citations(jsonb) owner to desk_owner;
alter function public.desk_validate_memo_allowed_numbers(jsonb) owner to desk_owner;
alter function public.desk_publish_memo(uuid, jsonb) owner to desk_owner;
alter function public.desk_memo_transition(uuid, uuid, jsonb, uuid) owner to desk_owner;
alter function public.desk_rotate_demo(timestamptz) owner to desk_owner;
alter function public.desk_purge_retired_demo(timestamptz) owner to desk_owner;

revoke all on function public.desk_reject_memo_revision_mutation()
  from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_strip_ws(text)
  from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_validate_memo_guard_meta(jsonb)
  from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_validate_memo_sections(jsonb)
  from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_validate_memo_citations(jsonb)
  from public, anon, authenticated, service_role, desk_maintenance;
revoke all on function public.desk_validate_memo_allowed_numbers(jsonb)
  from public, anon, authenticated, service_role, desk_maintenance;

revoke all on function public.desk_publish_memo(uuid, jsonb)
  from public, anon, authenticated, desk_maintenance;
revoke all on function public.desk_memo_transition(uuid, uuid, jsonb, uuid)
  from public, anon, authenticated, desk_maintenance;

grant execute on function public.desk_publish_memo(uuid, jsonb) to service_role;
grant execute on function public.desk_memo_transition(uuid, uuid, jsonb, uuid) to service_role;

revoke all on function public.desk_rotate_demo(timestamptz)
  from public, anon, authenticated, service_role;
revoke all on function public.desk_purge_retired_demo(timestamptz)
  from public, anon, authenticated, service_role;

grant execute on function public.desk_rotate_demo(timestamptz) to desk_maintenance;
grant execute on function public.desk_purge_retired_demo(timestamptz) to desk_maintenance;

commit;
