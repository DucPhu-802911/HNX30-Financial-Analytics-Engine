import { expect, test, type Page } from '@playwright/test';

const WS_GEN2_ID = '11111111-1111-4111-8111-111111111112';
const WS_GEN3_ID = '11111111-1111-4111-8111-111111111113';
const MAKER_ID = '22222222-2222-4222-8222-222222222221';
const CHECKER_ID = '22222222-2222-4222-8222-222222222222';
const POL_V1_ID = '33333333-3333-4333-8333-333333333331';
const POL_V2_ID = '33333333-3333-4333-8333-333333333332';
const RUN_ID = '44444444-4444-4444-8444-444444444441';
const BOOK_ID = '55555555-5555-4555-8555-555555555551';
const SNAP_V1_ID = '66666666-6666-4666-8666-666666666661';
const SNAP_V2_ID = '66666666-6666-4666-8666-666666666662';
const PROP_HBS_ID = '77777777-7777-4777-8777-777777777771';
const PROP_AAA_ID = '77777777-7777-4777-8777-777777777772';
const PROP_AAA_REV2_ID = '77777777-7777-4777-8777-777777777773';
const DEC_HBS_ID = '88888888-8888-4888-8888-888888888881';
const DEC_AAA_ID = '88888888-8888-4888-8888-888888888882';
const BATCH_ID = '99999999-9999-4999-8999-999999999991';
const CALL_EXPORT_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1';
const BATCH_EXPORT_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2';
const ARTIFACT_CALL_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1';
const ARTIFACT_BATCH_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2';
const JOB_V2_ID = 'cccccccc-cccc-4ccc-8ccc-ccccccccccc1';

const MOCK_SUPABASE_URL = 'https://mock-desk-auth.example.test';
const MOCK_ANON_KEY = 'sb_publishable_demo_mock_key_001';
const MAKER_EMAIL = 'analyst.demo@example.test';
const MAKER_PASS = 'demo-maker-pass';
const CHECKER_EMAIL = 'cro.demo@example.test';
const CHECKER_PASS = 'demo-checker-pass';

const SHA_CALLS_CSV = 'a'.repeat(64);
const SHA_CALLS_JSON = 'b'.repeat(64);
const SHA_POLICY_CSV = 'c'.repeat(64);
const SHA_POLICY_JSON = 'd'.repeat(64);

interface MockServerState {
  activeWorkspaceId: string;
  generation: number;
  currentPolicyId: string;
  currentPolicyVersion: number;
  proposals: Array<Record<string, unknown>>;
  decisions: Array<Record<string, unknown>>;
  batches: Array<Record<string, unknown>>;
  policies: Array<Record<string, unknown>>;
  policyItemsByPolicy: Record<string, Array<Record<string, unknown>>>;
  auditEvents: Array<Record<string, unknown>>;
  callRecomputingRemaining: number;
  forceNextDecision409: boolean;
  forceNextMutationRetired409: boolean;
  forceOffline503: boolean;
  restTableRequests: string[];
}

function createInitialState(): MockServerState {
  const now = '2026-12-11T09:00:00Z';
  return {
    activeWorkspaceId: WS_GEN2_ID,
    generation: 2,
    currentPolicyId: POL_V1_ID,
    currentPolicyVersion: 1,
    proposals: [
      {
        workspace_id: WS_GEN2_ID,
        id: PROP_HBS_ID,
        ticker: 'HBS',
        exchange: 'HNX',
        as_of: '2026-12-11',
        revision: 1,
        supersedes_id: null,
        base_policy_id: POL_V1_ID,
        run_id: RUN_ID,
        action: 'remove',
        current_ratio_pct: '40.00',
        proposed_ratio_pct: '0.00',
        p_ineligible_next: null,
        reasons: [
          {
            code: 'regulatory',
            category: 'regulatory',
            label: 'Official HNX non-marginable list addition',
            announce_date: '2026-12-11',
            source_url: 'https://hnx.vn/hbs',
          },
        ],
        status: 'proposed',
        created_at: '2026-12-10T09:00:00Z',
        updated_at: now,
        superseded_at: null,
      },
      {
        workspace_id: WS_GEN2_ID,
        id: PROP_AAA_ID,
        ticker: 'AAA',
        exchange: 'HOSE',
        as_of: '2026-12-11',
        revision: 1,
        supersedes_id: null,
        base_policy_id: POL_V1_ID,
        run_id: RUN_ID,
        action: 'cut_ratio',
        current_ratio_pct: '40.00',
        proposed_ratio_pct: '20.00',
        p_ineligible_next: '0.65000000',
        reasons: [
          {
            code: 'model_cut_cap',
            category: 'model',
            label: 'Model p_ineligible >= 0.60 cap at 20%',
          },
        ],
        status: 'proposed',
        created_at: now,
        updated_at: now,
        superseded_at: null,
      },
    ],
    decisions: [],
    batches: [],
    policies: [
      {
        workspace_id: WS_GEN2_ID,
        id: POL_V1_ID,
        version: 1,
        parent_id: null,
        batch_id: null,
        as_of: '2026-12-11',
        approved_by: null,
        approved_at: now,
        source_kind: 'bootstrap',
      },
    ],
    policyItemsByPolicy: {
      [POL_V1_ID]: [
        { workspace_id: WS_GEN2_ID, policy_id: POL_V1_ID, exchange: 'HNX', ticker: 'HBS', ratio_pct: '40.00' },
        { workspace_id: WS_GEN2_ID, policy_id: POL_V1_ID, exchange: 'HOSE', ticker: 'AAA', ratio_pct: '40.00' },
      ],
      [POL_V2_ID]: [
        { workspace_id: WS_GEN2_ID, policy_id: POL_V2_ID, exchange: 'HNX', ticker: 'HBS', ratio_pct: '0.00' },
        { workspace_id: WS_GEN2_ID, policy_id: POL_V2_ID, exchange: 'HOSE', ticker: 'AAA', ratio_pct: '30.00' },
      ],
    },
    auditEvents: [
      {
        workspace_id: WS_GEN2_ID,
        event_id: 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee1',
        entity_type: 'policy_version',
        entity_id: POL_V1_ID,
        action: 'bootstrap_policy',
        actor_id: '00000000-0000-0000-0000-000000000001',
        actor_role: 'system',
        before_state: null,
        after_state: { version: 1, source_kind: 'bootstrap' },
        reason: 'Initial policy v1 baseline',
        request_id: 'ffffffff-ffff-4fff-8fff-fffffffffff1',
        created_at: '2026-12-11T08:00:00Z',
      },
      {
        workspace_id: WS_GEN2_ID,
        event_id: 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee2',
        entity_type: 'desk_run',
        entity_id: RUN_ID,
        action: 'publish_run',
        actor_id: '00000000-0000-0000-0000-000000000001',
        actor_role: 'system',
        before_state: null,
        after_state: { as_of: '2026-12-11' },
        reason: 'Daily EOD proposals published',
        request_id: 'ffffffff-ffff-4fff-8fff-fffffffffff2',
        created_at: '2026-12-11T08:05:00Z',
      },
    ],
    callRecomputingRemaining: 0,
    forceNextDecision409: false,
    forceNextMutationRetired409: false,
    forceOffline503: false,
    restTableRequests: [],
  };
}

async function installDeskMocks(page: Page, state: MockServerState) {
  await page.route(`${MOCK_SUPABASE_URL}/**`, async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/rest/v1/')) {
      state.restTableRequests.push(url.pathname);
      await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ message: 'Forbidden' }) });
      return;
    }

    if (url.pathname === '/auth/v1/token') {
      const body = route.request().postDataJSON() as { email?: string; password?: string; refresh_token?: string };
      let email = body.email ?? '';
      let userId = MAKER_ID;
      let accessToken = 'mock-maker-token';
      let refreshToken = 'mock-maker-refresh';

      if (body.refresh_token === 'mock-checker-refresh' || email === CHECKER_EMAIL) {
        if (body.email && body.password !== CHECKER_PASS) {
          await route.fulfill({
            status: 400,
            contentType: 'application/json',
            body: JSON.stringify({ error: 'invalid_grant', error_description: 'Invalid login credentials' }),
          });
          return;
        }
        email = CHECKER_EMAIL;
        userId = CHECKER_ID;
        accessToken = 'mock-checker-token';
        refreshToken = 'mock-checker-refresh';
      } else if (body.refresh_token === 'mock-maker-refresh' || email === MAKER_EMAIL) {
        if (body.email && body.password !== MAKER_PASS) {
          await route.fulfill({
            status: 400,
            contentType: 'application/json',
            body: JSON.stringify({ error: 'invalid_grant', error_description: 'Invalid login credentials' }),
          });
          return;
        }
        email = MAKER_EMAIL;
        userId = MAKER_ID;
        accessToken = 'mock-maker-token';
        refreshToken = 'mock-maker-refresh';
      } else {
        await route.fulfill({
          status: 400,
          contentType: 'application/json',
          body: JSON.stringify({ error: 'invalid_grant', error_description: 'Invalid login credentials' }),
        });
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          access_token: accessToken,
          token_type: 'bearer',
          expires_in: 3600,
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          refresh_token: refreshToken,
          user: {
            id: userId,
            aud: 'authenticated',
            role: 'authenticated',
            email,
            user_metadata: {},
            app_metadata: {},
            created_at: '2026-12-01T00:00:00Z',
          },
        }),
      });
      return;
    }

    if (url.pathname === '/auth/v1/user') {
      const auth = route.request().headers()['authorization'] ?? '';
      if (auth === 'Bearer mock-maker-token') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ id: MAKER_ID, email: MAKER_EMAIL, aud: 'authenticated' }),
        });
        return;
      }
      if (auth === 'Bearer mock-checker-token') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ id: CHECKER_ID, email: CHECKER_EMAIL, aud: 'authenticated' }),
        });
        return;
      }
      await route.fulfill({ status: 401, contentType: 'application/json', body: JSON.stringify({ message: 'Unauthorized' }) });
      return;
    }

    if (url.pathname === '/auth/v1/logout') {
      await route.fulfill({ status: 204, body: '' });
      return;
    }

    await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ message: 'Not found' }) });
  });

  await page.route('**/api/desk/**', async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const pathname = url.pathname;
    const method = req.method();
    const auth = req.headers()['authorization'] ?? '';
    const actor =
      auth === 'Bearer mock-maker-token'
        ? { user_id: MAKER_ID, email: MAKER_EMAIL, authenticated: true, role: 'maker' as const }
        : auth === 'Bearer mock-checker-token'
          ? { user_id: CHECKER_ID, email: CHECKER_EMAIL, authenticated: true, role: 'checker' as const }
          : { user_id: null, email: null, authenticated: false, role: 'visitor' as const };

    if (pathname === '/api/desk/session' && method === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        headers: { 'Cache-Control': 'no-store' },
        body: JSON.stringify({
          actor: {
            user_id: actor.user_id,
            email: actor.email,
            authenticated: actor.authenticated,
          },
          role: actor.role,
          workspace_id: state.activeWorkspaceId,
          generation: state.generation,
          current_policy_id: state.currentPolicyId,
          demo_login: {
            enabled: true,
            maker_email: MAKER_EMAIL,
            maker_password: MAKER_PASS,
            checker_email: CHECKER_EMAIL,
            checker_password: CHECKER_PASS,
            supabase_url: MOCK_SUPABASE_URL,
            supabase_anon_key: MOCK_ANON_KEY,
            reset_schedule: 'Nightly at 00:17 ICT (17:17 UTC); retired demo workspaces retained 7 days',
          },
        }),
      });
      return;
    }

    const wsMatch = pathname.match(/^\/api\/desk\/workspaces\/([^/]+)(\/.*)$/);
    if (!wsMatch) {
      await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Not found' }) });
      return;
    }
    const wsId = wsMatch[1];
    const subPath = wsMatch[2];

    if (method === 'POST' && state.forceNextMutationRetired409) {
      state.forceNextMutationRetired409 = false;
      state.activeWorkspaceId = WS_GEN3_ID;
      state.generation = 3;
      state.proposals = state.proposals.map((p) => ({
        ...p,
        workspace_id: WS_GEN3_ID,
        status: 'proposed',
        revision: 1,
      }));
      await route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({
          detail: {
            message: 'This demo workspace generation has been retired and is read-only.',
            code: 'workspace_retired',
            active_workspace_id: WS_GEN3_ID,
          },
        }),
      });
      return;
    }

    if (state.forceOffline503 && subPath !== '/session') {
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Desk service temporarily unavailable' }),
      });
      return;
    }

    if (subPath === '/proposals' && method === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: state.proposals,
          next_cursor: null,
          limit: 100,
          workspace_id: wsId,
        }),
      });
      return;
    }

    const decideMatch = subPath.match(/^\/proposals\/([^/]+)\/decisions$/);
    if (decideMatch && method === 'POST') {
      if (actor.role !== 'maker') {
        await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ detail: 'Maker role required.' }) });
        return;
      }
      const propId = decideMatch[1];
      const body = req.postDataJSON() as {
        action: 'approve' | 'override';
        ratio_pct?: number | null;
        reason?: string | null;
        expected_revision: number;
      };
      if (state.forceNextDecision409) {
        state.forceNextDecision409 = false;
        const idx = state.proposals.findIndex((p) => p.id === propId);
        if (idx >= 0) {
          const prev = state.proposals[idx];
          state.proposals[idx] = {
            ...prev,
            status: 'superseded',
            superseded_at: '2026-12-12T08:00:00Z',
          };
          state.proposals.push({
            ...prev,
            id: PROP_AAA_REV2_ID,
            supersedes_id: propId,
            revision: 2,
            as_of: '2026-12-12',
            proposed_ratio_pct: '20.00',
            status: 'proposed',
            reasons: [{ code: 'model_cut_cap', message: 'Refreshed 2026-12-12 evidence (p=0.69)' }],
          });
        }
        await route.fulfill({
          status: 409,
          contentType: 'application/json',
          body: JSON.stringify({
            detail: 'Stale proposal revision: evidence has been updated to revision 2. Please review new evidence.',
          }),
        });
        return;
      }
      const prop = state.proposals.find((p) => p.id === propId);
      if (!prop) {
        await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Proposal not found.' }) });
        return;
      }
      if (body.action === 'override' && (!body.reason || !body.reason.trim())) {
        await route.fulfill({ status: 422, contentType: 'application/json', body: JSON.stringify({ detail: 'Override reason is required.' }) });
        return;
      }
      const decId = prop.ticker === 'HBS' ? DEC_HBS_ID : DEC_AAA_ID;
      const ratioPct =
        body.action === 'override' && body.ratio_pct !== undefined && body.ratio_pct !== null
          ? Number(body.ratio_pct).toFixed(2)
          : String(prop.proposed_ratio_pct);
      const decision = {
        workspace_id: wsId,
        id: decId,
        proposal_id: propId,
        proposal_revision: Number(prop.revision),
        maker_id: MAKER_ID,
        action: body.action,
        ratio_pct: ratioPct,
        reason: body.reason ?? null,
        created_at: '2026-12-11T09:15:00Z',
      };
      state.decisions = [...state.decisions.filter((d) => d.proposal_id !== propId), decision];
      prop.status = 'decided';
      state.auditEvents.unshift({
        workspace_id: wsId,
        event_id: `eeeeeeee-eeee-4eee-8eee-${String(state.auditEvents.length + 10).padStart(12, '0')}`,
        entity_type: 'decision',
        entity_id: decId,
        action: body.action === 'override' ? 'override_proposal' : 'approve_proposal',
        actor_id: MAKER_ID,
        actor_role: 'maker',
        before_state: { status: 'proposed', ratio_pct: prop.current_ratio_pct },
        after_state: { status: 'decided', ratio_pct: ratioPct, ticker: prop.ticker },
        reason: body.reason ?? 'Approved model/regulatory proposal',
        request_id: 'ffffffff-ffff-4fff-8fff-fffffffffff3',
        created_at: '2026-12-11T09:15:00Z',
      });
      await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify(decision) });
      return;
    }

    if (subPath === '/batches' && method === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: state.batches,
          next_cursor: null,
          limit: 100,
          workspace_id: wsId,
        }),
      });
      return;
    }

    if (subPath === '/batches' && method === 'POST') {
      if (actor.role !== 'maker') {
        await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ detail: 'Maker role required.' }) });
        return;
      }
      const batch = {
        workspace_id: wsId,
        id: BATCH_ID,
        maker_id: MAKER_ID,
        base_policy_id: POL_V1_ID,
        run_id: RUN_ID,
        revision: 1,
        status: 'draft',
        checker_id: null,
        checker_reason: null,
        created_at: '2026-12-11T09:20:00Z',
        updated_at: '2026-12-11T09:20:00Z',
        submitted_at: null,
        reviewed_at: null,
        exported_at: null,
      };
      state.batches = [batch];
      await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify(batch) });
      return;
    }

    const submitMatch = subPath.match(/^\/batches\/([^/]+)\/submit$/);
    if (submitMatch && method === 'POST') {
      if (actor.role !== 'maker') {
        await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ detail: 'Maker role required.' }) });
        return;
      }
      const batch = state.batches.find((b) => b.id === submitMatch[1]);
      if (!batch) {
        await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Batch not found.' }) });
        return;
      }
      batch.status = 'submitted';
      batch.revision = 2;
      batch.submitted_at = '2026-12-11T09:25:00Z';
      for (const p of state.proposals) {
        if (p.status === 'decided') p.status = 'submitted';
      }
      state.auditEvents.unshift({
        workspace_id: wsId,
        event_id: `eeeeeeee-eeee-4eee-8eee-${String(state.auditEvents.length + 10).padStart(12, '0')}`,
        entity_type: 'batch',
        entity_id: BATCH_ID,
        action: 'submit_batch',
        actor_id: MAKER_ID,
        actor_role: 'maker',
        before_state: { status: 'draft' },
        after_state: { status: 'submitted' },
        reason: 'Submitted batch for checker approval',
        request_id: 'ffffffff-ffff-4fff-8fff-fffffffffff4',
        created_at: '2026-12-11T09:25:00Z',
      });
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(batch) });
      return;
    }

    const reviewMatch = subPath.match(/^\/batches\/([^/]+)\/review$/);
    if (reviewMatch && method === 'POST') {
      if (actor.role !== 'checker') {
        await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ detail: 'Checker role required.' }) });
        return;
      }
      const body = req.postDataJSON() as { action: 'approve' | 'reject'; reason?: string | null };
      const batch = state.batches.find((b) => b.id === reviewMatch[1]);
      if (!batch) {
        await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Batch not found.' }) });
        return;
      }
      if (body.action === 'approve') {
        batch.status = 'approved';
        batch.revision = 3;
        batch.checker_id = CHECKER_ID;
        batch.checker_reason = body.reason ?? 'Approved by Head of Risk';
        batch.reviewed_at = '2026-12-11T09:30:00Z';
        state.currentPolicyId = POL_V2_ID;
        state.currentPolicyVersion = 2;
        state.callRecomputingRemaining = 1;
        for (const p of state.proposals) {
          if (p.status === 'submitted') p.status = 'approved';
        }
        const polV2 = {
          workspace_id: wsId,
          id: POL_V2_ID,
          version: 2,
          parent_id: POL_V1_ID,
          batch_id: BATCH_ID,
          as_of: '2026-12-11',
          approved_by: CHECKER_ID,
          approved_at: '2026-12-11T09:30:00Z',
          source_kind: 'approved_batch',
        };
        state.policies = [polV2, ...state.policies];
        state.auditEvents.unshift({
          workspace_id: wsId,
          event_id: `eeeeeeee-eeee-4eee-8eee-${String(state.auditEvents.length + 10).padStart(12, '0')}`,
          entity_type: 'batch',
          entity_id: BATCH_ID,
          action: 'approve_batch',
          actor_id: CHECKER_ID,
          actor_role: 'checker',
          before_state: { status: 'submitted' },
          after_state: { status: 'approved', policy_version: 2 },
          reason: batch.checker_reason,
          request_id: 'ffffffff-ffff-4fff-8fff-fffffffffff5',
          created_at: '2026-12-11T09:30:00Z',
        });
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            ...batch,
            policy_version: polV2,
            job_id: JOB_V2_ID,
            dispatched: true,
            dispatch_status: 'dispatched',
          }),
        });
        return;
      }
      batch.status = 'rejected';
      batch.checker_id = CHECKER_ID;
      batch.checker_reason = body.reason ?? 'Rejected';
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(batch) });
      return;
    }

    if (subPath === '/calls' && method === 'GET') {
      if (state.currentPolicyVersion === 2 && state.callRecomputingRemaining > 0) {
        state.callRecomputingRemaining -= 1;
        await route.fulfill({
          status: 202,
          contentType: 'application/json',
          body: JSON.stringify({
            workspace_id: wsId,
            status: 'recomputing',
            as_of: '2026-12-11',
            policy_id: POL_V2_ID,
            policy_version: 2,
            policy_source_kind: 'approved_batch',
            snapshot_id: null,
            book_id: BOOK_ID,
            run_id: RUN_ID,
            data_mode: 'full_market_live',
            ltv_basis: 'approved_collateral',
            synthetic: true,
            items: [],
            next_cursor: null,
            limit: 100,
            total_rows: 0,
            job_id: JOB_V2_ID,
            job_status: 'running',
          }),
        });
        return;
      }

      const isV2 = state.currentPolicyVersion === 2;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          workspace_id: wsId,
          status: 'ready',
          as_of: '2026-12-11',
          policy_id: isV2 ? POL_V2_ID : POL_V1_ID,
          policy_version: isV2 ? 2 : 1,
          policy_source_kind: isV2 ? 'approved_batch' : 'bootstrap',
          snapshot_id: isV2 ? SNAP_V2_ID : SNAP_V1_ID,
          book_id: BOOK_ID,
          run_id: RUN_ID,
          data_mode: 'full_market_live',
          ltv_basis: 'approved_collateral',
          synthetic: true,
          items: [
            {
              account_id: 'ACC-0001',
              loan_vnd: 340_000_000,
              market_collateral_now_vnd: 1_000_000_000,
              approved_collateral_now_vnd: isV2 ? 400_000_000 : 500_000_000,
              approved_collateral_stress_vnd: isV2 ? 360_000_000 : 450_000_000,
              ltv_now: isV2 ? 0.85 : 0.68,
              ltv_stress: isV2 ? 0.94444444 : 0.75555556,
              market_ltv_now: 0.34,
              market_ltv_stress: 0.37777778,
              status_now: isV2 ? 'FORCE_SELL' : 'OK',
              status_stress: isV2 ? 'FORCE_SELL' : 'MARGIN_CALL',
              shortfall_vnd: isV2 ? 88_000_000 : 25_000_000,
              newly_crossing: !isV2,
              zero_capacity: false,
              data_quality: 'OK',
              missing_tickers: [],
            },
            {
              account_id: 'ACC-0002',
              loan_vnd: 340_000_000,
              market_collateral_now_vnd: 1_000_000_000,
              approved_collateral_now_vnd: 500_000_000,
              approved_collateral_stress_vnd: 465_000_000,
              ltv_now: 0.68,
              ltv_stress: 0.7311828,
              market_ltv_now: 0.34,
              market_ltv_stress: 0.3655914,
              status_now: 'OK',
              status_stress: 'MARGIN_CALL',
              shortfall_vnd: 14_500_000,
              newly_crossing: true,
              zero_capacity: false,
              data_quality: 'OK',
              missing_tickers: [],
            },
            {
              account_id: 'ACC-MISS',
              loan_vnd: 50_000_000,
              market_collateral_now_vnd: 0,
              approved_collateral_now_vnd: 0,
              approved_collateral_stress_vnd: 0,
              ltv_now: null,
              ltv_stress: null,
              market_ltv_now: null,
              market_ltv_stress: null,
              status_now: 'DATA_MISSING',
              status_stress: 'DATA_MISSING',
              shortfall_vnd: 0,
              newly_crossing: false,
              zero_capacity: false,
              data_quality: 'DATA_MISSING',
              missing_tickers: ['HBS'],
            },
          ],
          next_cursor: null,
          limit: 100,
          total_rows: 3,
          job_id: null,
          job_status: null,
        }),
      });
      return;
    }

    const callExpMatch = subPath.match(/^\/calls\/([^/]+)\/exports$/);
    if (callExpMatch && method === 'POST') {
      const snapId = callExpMatch[1];
      const idemKey = req.headers()['idempotency-key'] ?? '00000000-0000-4000-8000-000000000009';
      const receipt = {
        export_id: CALL_EXPORT_ID,
        artifact_id: ARTIFACT_CALL_ID,
        workspace_id: wsId,
        package_kind: 'call_only',
        batch_id: null,
        policy_id: state.currentPolicyId,
        policy_version: state.currentPolicyVersion,
        call_snapshot_id: snapId,
        as_of: '2026-12-11',
        schema_version: 'desk-export/1',
        historical_policy: false,
        current_policy_id: state.currentPolicyId,
        actor_id: actor.user_id ?? '00000000-0000-0000-0000-000000000002',
        actor_role: actor.role,
        idempotency_key: idemKey,
        replayed: false,
        status_code: 201,
        files: ['calls.csv', 'calls.json', 'manifest.json'],
        manifest: {
          schema_version: 'desk-export/1',
          package_kind: 'call_only',
          policy_id: state.currentPolicyId,
          policy_version: state.currentPolicyVersion,
          call_snapshot_id: snapId,
          files: [
            { filename: 'calls.csv', byte_count: 412, sha256: SHA_CALLS_CSV },
            { filename: 'calls.json', byte_count: 1024, sha256: SHA_CALLS_JSON },
          ],
        },
        audit_event_ids: ['eeeeeeee-eeee-4eee-8eee-eeeeeeeeee91'],
        created_at: '2026-12-11T09:26:00Z',
      };
      await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify(receipt) });
      return;
    }

    const batchExpMatch = subPath.match(/^\/batches\/([^/]+)\/exports$/);
    if (batchExpMatch && method === 'POST') {
      const batch = state.batches.find((b) => b.id === batchExpMatch[1]);
      if (!batch || (batch.status !== 'approved' && batch.status !== 'exported')) {
        await route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ detail: 'Only approved batches can be exported.' }) });
        return;
      }
      batch.status = 'exported';
      batch.exported_at = '2026-12-11T09:35:00Z';
      const body = req.postDataJSON() as { call_snapshot_id: string };
      const idemKey = req.headers()['idempotency-key'] ?? '00000000-0000-4000-8000-000000000010';
      const receipt = {
        export_id: BATCH_EXPORT_ID,
        artifact_id: ARTIFACT_BATCH_ID,
        workspace_id: wsId,
        package_kind: 'approved_batch',
        batch_id: BATCH_ID,
        policy_id: POL_V2_ID,
        policy_version: 2,
        call_snapshot_id: body.call_snapshot_id,
        as_of: '2026-12-11',
        schema_version: 'desk-export/1',
        historical_policy: false,
        current_policy_id: POL_V2_ID,
        actor_id: actor.user_id ?? CHECKER_ID,
        actor_role: actor.role,
        idempotency_key: idemKey,
        replayed: false,
        status_code: 201,
        files: ['policy.csv', 'policy.json', 'calls.csv', 'calls.json', 'manifest.json'],
        manifest: {
          schema_version: 'desk-export/1',
          package_kind: 'approved_batch',
          batch_id: BATCH_ID,
          policy_id: POL_V2_ID,
          policy_version: 2,
          call_snapshot_id: body.call_snapshot_id,
          files: [
            { filename: 'policy.csv', byte_count: 256, sha256: SHA_POLICY_CSV },
            { filename: 'policy.json', byte_count: 612, sha256: SHA_POLICY_JSON },
            { filename: 'calls.csv', byte_count: 412, sha256: SHA_CALLS_CSV },
            { filename: 'calls.json', byte_count: 1024, sha256: SHA_CALLS_JSON },
          ],
        },
        audit_event_ids: ['eeeeeeee-eeee-4eee-8eee-eeeeeeeeee92'],
        created_at: '2026-12-11T09:35:00Z',
      };
      await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify(receipt) });
      return;
    }

    const dlMatch = subPath.match(/^\/exports\/([^/]+)\/files\/([^/]+)$/);
    if (dlMatch && method === 'GET') {
      const filename = decodeURIComponent(dlMatch[2]);
      await route.fulfill({
        status: 200,
        contentType: filename.endsWith('.csv') ? 'text/csv; charset=utf-8' : 'application/json',
        headers: {
          'Content-Disposition': `attachment; filename="${filename}"`,
          'X-Export-Sha256': SHA_POLICY_CSV,
        },
        body: filename.endsWith('.csv') ? 'schema_version,ticker\ndesk-export/1,HBS\n' : '{"schema_version":"desk-export/1"}',
      });
      return;
    }

    if (subPath === '/policies' && method === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: state.policies,
          next_cursor: null,
          limit: 100,
          workspace_id: wsId,
        }),
      });
      return;
    }

    const polSnapMatch = subPath.match(/^\/policies\/([^/]+)$/);
    if (polSnapMatch && method === 'GET') {
      const pid = polSnapMatch[1];
      const version = state.policies.find((p) => p.id === pid);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          version: version ?? state.policies[0],
          items: state.policyItemsByPolicy[pid] ?? [],
        }),
      });
      return;
    }

    if (subPath === '/audit' && method === 'GET') {
      const cursor = url.searchParams.get('cursor');
      const offset = cursor && /^\d+$/.test(cursor) ? Number.parseInt(cursor, 10) : 0;
      const pageItems = state.auditEvents.slice(offset, offset + 2);
      const nextCursor = offset + 2 < state.auditEvents.length ? String(offset + 2) : null;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: pageItems,
          next_cursor: nextCursor,
          limit: 2,
          workspace_id: wsId,
        }),
      });
      return;
    }

    await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Unknown endpoint' }) });
  });
}

test('desk_roles_versions_and_exports', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);

  await page.goto('/');
  // Wait for bundle to finish loading
  await expect(page.locator('.topbar')).toBeVisible();

  // Navigate to DESK via sidebar
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();

  // Anonymous visitor sees all three panels, demo credentials, reset notice, and read-only guard
  await expect(page.locator('[data-panel-id="proposals"]')).toBeVisible();
  await expect(page.locator('[data-panel-id="calls"]')).toBeVisible();
  await expect(page.locator('[data-panel-id="audit"]')).toBeVisible();
  await expect(page.getByText(/Nightly at 00:17 ICT/i)).toBeVisible();
  await expect(page.getByText(MAKER_EMAIL)).toBeVisible();
  await expect(page.getByText(CHECKER_EMAIL)).toBeVisible();

  // Visitor cannot decide
  const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  await expect(proposalsPanel.getByText(/Read-only visitor/i)).toBeVisible();
  await expect(proposalsPanel.getByRole('button', { name: /^Approve$/i })).toHaveCount(0);

  // Check HBS regulatory details, source link, null p_ineligible as Unavailable, and evidence date
  const hbsRow = proposalsPanel.locator('tr', { hasText: 'HBS' });
  await expect(hbsRow).toContainText('40%');
  await expect(hbsRow).toContainText('0%');
  await expect(hbsRow).toContainText(/Unavailable/i);
  await expect(hbsRow).toContainText('2026-12-11');
  const regLink = hbsRow.locator('a[href="https://hnx.vn/hbs"]');
  await expect(regLink).toBeVisible();

  // CALL panel: synthetic book, approved v1, 0.68 -> 0.75555556, VND 25,000,000 shortfall, DATA_MISSING group
  const callPanel = page.locator('[data-panel-id="calls"]');
  await expect(callPanel).toContainText(/Synthetic Book/i);
  await expect(callPanel).toContainText(/Policy v1/i);
  await expect(callPanel).toContainText('0.68');
  await expect(callPanel).toContainText('0.75555556');
  await expect(callPanel).toContainText('25,000,000');
  await expect(callPanel).toContainText('ACC-MISS');
  await expect(callPanel).toContainText('DATA_MISSING');

  // Sign in as Maker using DeskLogin
  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);
  expect(state.restTableRequests).toEqual([]);

  // Maker cannot submit empty/whitespace override reason on AAA
  const aaaRow = proposalsPanel.locator('tr', { hasText: 'AAA' });
  await aaaRow.getByRole('button', { name: /Override/i }).click();
  await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  await proposalsPanel.getByLabel(/Override Reason/i).fill('   ');
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  await expect(proposalsPanel.getByText(/Override reason is required/i)).toBeVisible();

  // Valid override on AAA (40% -> 30%, reason "liquidity cut")
  await proposalsPanel.getByLabel(/Override Reason/i).fill('liquidity cut');
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  await expect(aaaRow).toContainText('liquidity cut');
  await expect(aaaRow).toContainText(/decided/i);

  // Approve HBS regulatory removal
  await hbsRow.getByRole('button', { name: /^Approve$/i }).click();
  await expect(hbsRow).toContainText(/decided/i);

  // Create and submit batch as Maker
  await proposalsPanel.getByRole('button', { name: /Create Batch/i }).click();
  await expect(proposalsPanel).toContainText(/draft/i);
  await proposalsPanel.getByRole('button', { name: /Submit Batch/i }).click();
  await expect(proposalsPanel).toContainText(/submitted/i);

  // Maker cannot approve/reject own submitted batch; Policy export is NOT enabled while pending
  await expect(proposalsPanel.getByRole('button', { name: /Approve Batch/i })).toHaveCount(0);
  const policyExportBtnPending = proposalsPanel.getByRole('button', { name: /Export Policy/i });
  if ((await policyExportBtnPending.count()) > 0) {
    await expect(policyExportBtnPending).toBeDisabled();
  }

  // Pending v2 batch does NOT relabel CALL as v2
  await expect(callPanel).toContainText(/Policy v1/i);
  await expect(callPanel).not.toContainText(/Policy v2/i);

  // Call-only export works while batch is still pending
  await callPanel.getByRole('button', { name: /Export Call List/i }).click();
  await expect(callPanel).toContainText(SHA_CALLS_CSV.slice(0, 16));
  await expect(callPanel.getByRole('button', { name: /calls\.csv/i })).toBeVisible();

  // Sign out Maker and sign in as Checker
  await page.getByRole('button', { name: /Sign Out/i }).click();
  await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);

  // Checker approves the submitted batch -> Policy v2
  await proposalsPanel.getByRole('button', { name: /Approve Batch/i }).click();

  // CALL shows recomputing until matching v2 snapshot arrives
  await expect(callPanel).toContainText(/Recomputing/i);
  // Trigger refresh / poll to get the v2 ready snapshot
  await callPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect(callPanel).toContainText(/Policy v2/i);
  await expect(callPanel).toContainText('88,000,000');

  // Policy export activates only after checker approval -> exports 5 files with SHA-256 manifest
  await proposalsPanel.getByRole('button', { name: /Export Policy/i }).click();
  const auditPanel = page.locator('[data-panel-id="audit"]');
  await auditPanel.getByRole('button', { name: /^Exports/i }).click();
  await expect(auditPanel).toContainText('policy.csv');
  await expect(auditPanel).toContainText('policy.json');
  await expect(auditPanel).toContainText('calls.csv');
  await expect(auditPanel).toContainText('calls.json');
  await expect(auditPanel).toContainText('manifest.json');
  await expect(auditPanel).toContainText(SHA_POLICY_CSV.slice(0, 16));

  // Audit panel: paginated transitions & policy diff (v2 vs v1)
  await auditPanel.getByRole('button', { name: /^Audit Log/i }).click();
  await expect(auditPanel).toContainText('approve_batch');
  const loadMoreBtn = auditPanel.getByRole('button', { name: /Load More/i });
  for (let step = 0; step < 5 && (await loadMoreBtn.isVisible()); step += 1) {
    const prevRows = await auditPanel.locator('[data-testid="audit-log-table"] tbody tr').count();
    await loadMoreBtn.click();
    await expect(auditPanel.locator('[data-testid="audit-log-table"] tbody tr')).not.toHaveCount(prevRows);
  }
  await expect(auditPanel).toContainText('bootstrap_policy');

  await auditPanel.getByRole('button', { name: /^Policy History/i }).click();
  await expect(auditPanel).toContainText(/v2/i);
  await auditPanel.getByRole('button', { name: /Diff vs v1/i }).click();
  await expect(auditPanel).toContainText('AAA');
  await expect(auditPanel).toContainText('30%');
});

test('desk_refresh_and_layout', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);

  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();

  // '/' + DESK / CALL / AUDIT command palette navigation
  await page.keyboard.press('/');
  await expect(page.locator('.cmdk-dialog')).toBeVisible();
  await page.locator('.cmdk-input').fill('CALL');
  await page.keyboard.press('Enter');
  await expect(page.locator('[data-panel-id="calls"]')).toHaveAttribute('data-focused-panel', 'true');

  await page.keyboard.press('/');
  await page.locator('.cmdk-input').fill('AUDIT');
  await page.keyboard.press('Enter');
  await expect(page.locator('[data-panel-id="audit"]')).toHaveAttribute('data-focused-panel', 'true');

  await page.keyboard.press('/');
  await page.locator('.cmdk-input').fill('DESK');
  await page.keyboard.press('Enter');
  await expect(page.locator('[data-panel-id="proposals"]')).toHaveAttribute('data-focused-panel', 'true');

  // Sign in as Maker
  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  // 409 conflict keeps user-entered reason and asks to review new evidence
  state.forceNextDecision409 = true;
  const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  const aaaRow = proposalsPanel.locator('tr', { hasText: 'AAA' });
  await aaaRow.getByRole('button', { name: /Override/i }).click();
  await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  await proposalsPanel.getByLabel(/Override Reason/i).fill('keep my liquidity cut rationale');
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();

  await expect(proposalsPanel).toContainText(/409/);
  await expect(proposalsPanel).toContainText(/review.*new evidence/i);
  await expect(proposalsPanel.getByTestId('override-editor')).toContainText(/Rev 2.*2026-12-12/);
  await expect(proposalsPanel.getByLabel(/Override Reason/i)).toHaveValue('keep my liquidity cut rationale');
  await expect(aaaRow).toContainText('2026-12-12');

  // Decide HBS so we have a selection, then trigger nightly workspace rotation (409 workspace_retired)
  const hbsRow = proposalsPanel.locator('tr', { hasText: 'HBS' });
  await hbsRow.getByRole('button', { name: /^Approve$/i }).click();
  const rowCheckbox = proposalsPanel.locator('[data-testid="proposals-table"] input[type="checkbox"]').first();
  await expect(rowCheckbox).toBeChecked();
  state.forceNextMutationRetired409 = true;
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  await expect(page.locator('[data-testid="desk-generation-badge"]')).toContainText(/Gen 3/i);
  await expect(page.getByText(/rotated to generation 3/i)).toBeVisible();
  await expect(proposalsPanel.locator('[data-testid="proposals-table"] input[type="checkbox"]:checked')).toHaveCount(0);

  // Offline 503 retains last known read snapshot with STALE · OFFLINE badge and blocks writes
  state.forceOffline503 = true;
  await proposalsPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect(proposalsPanel.getByTestId('proposals-stale-badge')).toBeVisible();
  await expect(proposalsPanel).toContainText('HBS');
  await expect(proposalsPanel.getByRole('button', { name: /^Approve$/i })).toHaveCount(0);
  state.forceOffline503 = false;
  await proposalsPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect(proposalsPanel.getByTestId('proposals-stale-badge')).toHaveCount(0);

  // Unlock grid, drag a panel, verify vn_desk_layout_v1 persists after reload (and vn_risk_layout_v4 untouched)
  const riskLayoutBefore = await page.evaluate(() => localStorage.getItem('vn_risk_layout_v4'));
  await page.getByRole('button', { name: /Locked/i }).click();
  await expect(page.getByRole('button', { name: /Editing Grid/i })).toBeVisible();

  const auditHandle = page.locator('[data-panel-id="audit"] .panel-drag-handle');
  const handleBox = await auditHandle.boundingBox();
  expect(handleBox).not.toBeNull();
  if (handleBox) {
    await page.mouse.move(handleBox.x + handleBox.width / 2, handleBox.y + handleBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(handleBox.x + handleBox.width / 2 + 120, handleBox.y + handleBox.height / 2 + 80, {
      steps: 8,
    });
    await page.mouse.up();
  }

  const savedDeskLayout = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v1'));
  const savedRiskLayout = await page.evaluate(() => localStorage.getItem('vn_risk_layout_v4'));
  expect(savedDeskLayout).not.toBeNull();
  expect(savedDeskLayout).not.toBe(savedRiskLayout);
  expect(savedRiskLayout).toBe(riskLayoutBefore);

  await page.reload();
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  const persistedAfterReload = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v1'));
  expect(persistedAfterReload).toBe(savedDeskLayout);

  // Maximize panel -> single mounted dialog, Escape restores
  await page.locator('[data-panel-id="proposals"] button[aria-label^="Maximize"]').click();
  const dialog = page.locator('[role="dialog"]');
  await expect(dialog).toBeVisible();
  await expect(page.locator('[data-testid="proposals-table"]')).toHaveCount(1);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('[data-testid="proposals-table"]')).toHaveCount(1);

  // Classic and Dark themes retain tabular numerals
  const checkTabular = async () => {
    const numCell = page.locator('[data-panel-id="calls"] .mono').first();
    const fontVariant = await numCell.evaluate((el) => getComputedStyle(el).fontVariantNumeric);
    expect(fontVariant).toContain('tabular-nums');
  };
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'classic');
  await checkTabular();

  await page.getByRole('button', { name: /Dark/i }).click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await checkTabular();
});
