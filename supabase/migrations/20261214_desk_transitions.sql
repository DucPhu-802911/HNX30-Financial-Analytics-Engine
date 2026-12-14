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
