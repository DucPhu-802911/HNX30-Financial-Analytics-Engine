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
