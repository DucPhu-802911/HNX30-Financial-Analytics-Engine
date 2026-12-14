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
