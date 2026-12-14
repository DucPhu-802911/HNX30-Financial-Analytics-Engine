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
