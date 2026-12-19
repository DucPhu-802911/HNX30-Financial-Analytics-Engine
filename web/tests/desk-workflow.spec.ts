import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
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
  batchItemsByBatch: Record<string, Array<{ proposal_id: string; decision_id: string }>>;
  policies: Array<Record<string, unknown>>;
  policyItemsByPolicy: Record<string, Array<Record<string, unknown>>>;
  auditEvents: Array<Record<string, unknown>>;
  callRecomputingRemaining: number;
  forceNextDecision409: boolean;
  forceNextDecision503: boolean;
  forceNextMutationRetired409: boolean;
  forceOffline503: boolean;
  forceSessionVisitor503: boolean;
  forceRefreshToken400: boolean;
  forceBatchDetail503: boolean;
  delayNextCallsV1: boolean;
  delayedCallsGate: {
    started: Promise<void>;
    markStarted: () => void;
    waitToRelease: Promise<void>;
    release: () => void;
  } | null;
  decisionIdempotencyKeys: string[];
  createBatchPayloads: Array<{ decision_ids: string[]; base_policy_id: string; run_id: string }>;
  observedAuthHeaders: Array<{ path: string; auth: string }>;
  restTableRequests: string[];
  memos: Array<Record<string, any>>;
  memoRevisions: Array<Record<string, any>>;
}

const MEMO_SEED_ID = 'dddddddd-dddd-4ddd-8ddd-ddddddddddd1';
const MEMO_CITATION = {
  ref: 1,
  chunk_id: 'qd87_2017_ubck:p1:Điều 5',
  doc_id: 'qd87_2017_ubck',
  citation: '87/QĐ-UBCK, Quy chế, Điều 5',
  doc_title: 'Quy chế hướng dẫn giao dịch ký quỹ chứng khoán',
  doc_number: '87/QĐ-UBCK',
  url: 'https://example.test/qd87.pdf',
  status_note: 'Hiệu lực từ 01/04/2017',
  text: 'Tỷ lệ ký quỹ duy trì do công ty chứng khoán quy định nhưng không được thấp hơn 30%.',
};

function seedMemo(wsId: string, id: string, overrides: Record<string, unknown> = {}): Record<string, any> {
  const sections = [
    { id: 'market_overview', title: '1. Bối cảnh & Biến động so với phiên trước', body: '- Phiên ngày 2026-12-11 ghi nhận tổng 2 đề xuất.' },
    { id: 'proposals_and_decisions', title: '2. Đề xuất danh mục ký quỹ & Quyết định bàn rủi ro', body: '- Phân bổ đề xuất: 1 mã loại bỏ, 1 mã hạ tỷ lệ.' },
    { id: 'early_warning_calls', title: '3. Cảnh báo sớm tài khoản (Tổng hợp)', body: '- 1 tài khoản gọi ký quỹ, 0 tài khoản giải chấp.' },
    { id: 'disclosures_and_watch', title: '4. Sự kiện công bố thông tin & Lưu ý giám sát', body: '- 2026-12-11 | LGC (HOSE): chậm công bố thông tin.' },
    { id: 'regulatory_basis', title: '5. Cơ sở pháp lý & Trích dẫn quy định', body: '- Tỷ lệ ký quỹ duy trì tối thiểu [1].' },
  ];
  return {
    workspace_id: wsId, id, as_of: '2026-12-11', run_id: RUN_ID, policy_id: POL_V1_ID, revision: 1,
    status: 'draft', source_kind: 'deterministic_template', title: 'Bản tin rủi ro ký quỹ ngày 2026-12-11',
    sections, rendered_markdown: sections.map((s) => `## ${s.title}\n\n${s.body}`).join('\n\n'),
    citations: [MEMO_CITATION], allowed_numbers: ['2026', '12', '11', '2', '1', '0', '30'],
    guard_meta: { source: 'deterministic_template', guard_passed: true, repaired: false, rejected_numbers: [],
      citation_errors: [], missing_sections: [], mode_used: 'bm25' },
    prompt_hash: 'e'.repeat(64), maker_id: null, checker_id: null, checker_reason: null,
    created_at: '2026-12-11T09:00:00Z', updated_at: '2026-12-11T09:00:00Z', submitted_at: null, reviewed_at: null,
    ...overrides,
  };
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
    batchItemsByBatch: {},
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
    forceNextDecision503: false,
    forceNextMutationRetired409: false,
    forceOffline503: false,
    forceSessionVisitor503: false,
    forceRefreshToken400: false,
    forceBatchDetail503: false,
    delayNextCallsV1: false,
    delayedCallsGate: null,
    decisionIdempotencyKeys: [],
    createBatchPayloads: [],
    observedAuthHeaders: [],
    restTableRequests: [],
    memos: [seedMemo(WS_GEN2_ID, MEMO_SEED_ID)],
    memoRevisions: [],
  };
}

function createGate() {
  let markStarted!: () => void;
  let release!: () => void;
  const started = new Promise<void>((resolve) => {
    markStarted = resolve;
  });
  const waitToRelease = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { started, markStarted, waitToRelease, release };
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
      if (body.refresh_token && state.forceRefreshToken400) {
        await route.fulfill({
          status: 400,
          contentType: 'application/json',
          body: JSON.stringify({ error: 'invalid_grant', error_description: 'Refresh token revoked' }),
        });
        return;
      }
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
    state.observedAuthHeaders.push({ path: pathname, auth });
    const actor =
      auth === 'Bearer mock-maker-token'
        ? { user_id: MAKER_ID, email: MAKER_EMAIL, authenticated: true, role: 'maker' as const }
        : auth === 'Bearer mock-checker-token'
          ? { user_id: CHECKER_ID, email: CHECKER_EMAIL, authenticated: true, role: 'checker' as const }
          : { user_id: null, email: null, authenticated: false, role: 'visitor' as const };

    if (pathname === '/api/desk/session' && method === 'GET') {
      if (!auth && state.forceSessionVisitor503) {
        await route.fulfill({
          status: 503,
          contentType: 'application/json',
          headers: { 'Cache-Control': 'no-store' },
          body: JSON.stringify({ detail: 'Visitor session metadata unavailable' }),
        });
        return;
      }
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

    if (subPath === '/decisions' && method === 'GET') {
      const propFilter = url.searchParams.get('proposal_id');
      const filtered = propFilter
        ? state.decisions.filter((d) => d.proposal_id === propFilter)
        : state.decisions;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: filtered,
          next_cursor: null,
          limit: 100,
          workspace_id: wsId,
        }),
      });
      return;
    }

    const decideMatch = subPath.match(/^\/proposals\/([^/]+)\/decisions$/);
    if (decideMatch && method === 'POST') {
      const idemHeader = req.headers()['idempotency-key'] ?? '';
      if (idemHeader) state.decisionIdempotencyKeys.push(idemHeader);
      if (state.forceNextDecision503) {
        state.forceNextDecision503 = false;
        await route.fulfill({
          status: 503,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Transient decision service outage' }),
        });
        return;
      }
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
      const cursor = url.searchParams.get('cursor');
      const limitParam = Number.parseInt(url.searchParams.get('limit') ?? '100', 10);
      const limit = Number.isFinite(limitParam) && limitParam > 0 ? limitParam : 100;
      const offset = cursor && /^\d+$/.test(cursor) ? Number.parseInt(cursor, 10) : 0;
      const pageItems = state.batches.slice(offset, offset + limit);
      const nextCursor = offset + limit < state.batches.length ? String(offset + limit) : null;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: pageItems,
          next_cursor: nextCursor,
          limit,
          workspace_id: wsId,
        }),
      });
      return;
    }

    const batchDetailMatch = subPath.match(/^\/batches\/([^/]+)$/);
    if (batchDetailMatch && method === 'GET') {
      if (state.forceBatchDetail503) {
        await route.fulfill({
          status: 503,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Batch detail temporarily unavailable' }),
        });
        return;
      }
      const bId = batchDetailMatch[1];
      const batch = state.batches.find((b) => b.id === bId);
      if (!batch) {
        await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Batch not found.' }) });
        return;
      }
      const links = state.batchItemsByBatch[bId] ?? [];
      const items = links
        .map((link) => {
          const decision = state.decisions.find((d) => d.id === link.decision_id);
          const proposal = state.proposals.find((p) => p.id === link.proposal_id);
          if (!decision || !proposal) return null;
          return {
            proposal_id: link.proposal_id,
            decision_id: link.decision_id,
            decision,
            proposal,
          };
        })
        .filter((x): x is NonNullable<typeof x> => x !== null);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ batch, items }),
      });
      return;
    }

    if (subPath === '/batches' && method === 'POST') {
      if (actor.role !== 'maker') {
        await route.fulfill({ status: 403, contentType: 'application/json', body: JSON.stringify({ detail: 'Maker role required.' }) });
        return;
      }
      const body = req.postDataJSON() as { decision_ids: string[]; base_policy_id: string; run_id: string };
      state.createBatchPayloads.push(body);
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
      state.batchItemsByBatch[BATCH_ID] = body.decision_ids.map((decId) => {
        const dec = state.decisions.find((d) => d.id === decId);
        return {
          proposal_id: String(dec?.proposal_id ?? ''),
          decision_id: decId,
        };
      });
      state.batches = [batch, ...state.batches.filter((b) => b.id !== BATCH_ID)];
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
      const capturedPolicyVersion = state.currentPolicyVersion;
      if (capturedPolicyVersion === 1 && state.delayNextCallsV1 && state.delayedCallsGate) {
        state.delayNextCallsV1 = false;
        const gate = state.delayedCallsGate;
        gate.markStarted();
        await gate.waitToRelease;
        try {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              workspace_id: wsId,
              status: 'ready',
              as_of: '2026-12-11',
              policy_id: POL_V1_ID,
              policy_version: 1,
              policy_source_kind: 'bootstrap',
              snapshot_id: SNAP_V1_ID,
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
                  approved_collateral_now_vnd: 500_000_000,
                  approved_collateral_stress_vnd: 450_000_000,
                  ltv_now: 0.68,
                  ltv_stress: 0.75555556,
                  market_ltv_now: 0.34,
                  market_ltv_stress: 0.37777778,
                  status_now: 'OK',
                  status_stress: 'MARGIN_CALL',
                  shortfall_vnd: 25_000_000,
                  newly_crossing: true,
                  zero_capacity: false,
                  data_quality: 'OK',
                  missing_tickers: [],
                },
              ],
              next_cursor: null,
              limit: 100,
              total_rows: 1,
              job_id: null,
              job_status: null,
            }),
          });
        } catch {
          // Request may already have been aborted by CallListPanel cancellation — that's expected!
        }
        return;
      }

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

    // ---- Phase 4 memo routes (mirror api/desk_routes.py role and revision rules) ----
    const memoJson = async (status: number, body: unknown) =>
      route.fulfill({ status, contentType: 'application/json', headers: { 'Cache-Control': 'no-store' }, body: JSON.stringify(body) });
    const addMemoRevision = (memo: Record<string, any>, role: string, note: string | null) =>
      state.memoRevisions.push({
        workspace_id: memo.workspace_id, id: `rev-${memo.id}-${memo.revision}`, memo_id: memo.id, revision: memo.revision,
        editor_id: actor.user_id ?? 'system', editor_role: role, source_kind: memo.source_kind, sections: memo.sections,
        rendered_markdown: memo.rendered_markdown, citations: memo.citations, guard_meta: memo.guard_meta,
        edit_note: note, created_at: '2026-12-11T10:00:00Z',
      });
    if (subPath === '/memos' && method === 'GET') {
      const items = state.memos.filter((m) => m.workspace_id === wsId).slice().reverse();
      await memoJson(200, { items, next_cursor: null, limit: 50, workspace_id: wsId });
      return;
    }
    if (subPath === '/memos/draft' && method === 'POST') {
      if (actor.role === 'visitor') return void (await memoJson(403, { detail: 'Drafting a memo requires the maker or checker role.' }));
      const protectedMemo = state.memos.find((m) => m.workspace_id === wsId && m.as_of === '2026-12-11' &&
        (m.status === 'submitted' || m.status === 'approved' || (m.status === 'draft' && m.source_kind === 'maker_edit')));
      if (protectedMemo) {
        await memoJson(200, { workspace_id: wsId, memo_id: protectedMemo.id, memo: protectedMemo, created: false, skipped: true,
          replayed: false, skip_reason: 'existing_demo_memo_protected' });
        return;
      }
      for (const m of state.memos) if (m.workspace_id === wsId && (m.status === 'draft' || m.status === 'rejected')) m.status = 'superseded';
      const memo = seedMemo(wsId, `dddddddd-dddd-4ddd-8ddd-${String(state.memos.length + 1).padStart(12, '0')}`);
      state.memos.push(memo);
      addMemoRevision(memo, actor.role, null);
      await memoJson(201, { workspace_id: wsId, memo_id: memo.id, memo, created: true, skipped: false, replayed: false, skip_reason: null });
      return;
    }
    const memoMatch = subPath.match(/^\/memos\/([^/]+)(\/(edit|submit|review))?$/);
    if (memoMatch) {
      const memo = state.memos.find((m) => m.workspace_id === wsId && m.id === memoMatch[1]);
      if (!memo) return void (await memoJson(404, { detail: 'Memo not found.' }));
      const action = memoMatch[3];
      if (!action && method === 'GET') {
        await memoJson(200, { memo, revisions: state.memoRevisions.filter((r) => r.memo_id === memo.id) });
        return;
      }
      const body = (req.postDataJSON() ?? {}) as Record<string, any>;
      if (body.expected_revision !== memo.revision) {
        return void (await memoJson(409, { detail: { message: 'Memo changed since it was loaded.', code: 'stale_revision' } }));
      }
      if (action === 'edit' || action === 'submit') {
        if (actor.role !== 'maker') return void (await memoJson(403, { detail: 'Maker role required.' }));
        if (memo.status !== 'draft' && memo.status !== 'rejected') return void (await memoJson(409, { detail: 'Memo is not editable.' }));
        if (action === 'edit') {
          memo.sections = memo.sections.map((s: Record<string, any>) => ({
            ...s, body: (body.sections as Array<{ id: string; body: string }>).find((e) => e.id === s.id)?.body ?? s.body,
          }));
          memo.source_kind = 'maker_edit';
          memo.guard_meta = { ...memo.guard_meta, source: 'maker_edit' };
        } else {
          memo.status = 'submitted';
        }
        memo.maker_id = actor.user_id;
        memo.revision += 1;
        addMemoRevision(memo, 'maker', action === 'edit' ? (body.edit_note ?? null) : null);
        await memoJson(200, memo);
        return;
      }
      if (action === 'review') {
        if (actor.role !== 'checker') return void (await memoJson(403, { detail: 'Checker role required.' }));
        if (memo.maker_id === actor.user_id) return void (await memoJson(403, { detail: 'Self-check prohibited.' }));
        if (body.action === 'reject' && !String(body.reason ?? '').trim()) return void (await memoJson(422, { detail: 'Reason required.' }));
        memo.status = body.action === 'approve' ? 'approved' : 'rejected';
        memo.checker_id = actor.user_id;
        memo.checker_reason = body.action === 'approve' ? null : body.reason;
        memo.revision += 1;
        addMemoRevision(memo, 'checker', null);
        await memoJson(200, memo);
        return;
      }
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

  // Unlock grid, drag a panel, verify vn_desk_layout_v2 persists after reload (and vn_risk_layout_v4 untouched)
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

  const savedDeskLayout = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v2'));
  const savedRiskLayout = await page.evaluate(() => localStorage.getItem('vn_risk_layout_v4'));
  expect(savedDeskLayout).not.toBeNull();
  expect(savedDeskLayout).not.toBe(savedRiskLayout);
  expect(savedRiskLayout).toBe(riskLayoutBefore);

  await page.reload();
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  const persistedAfterReload = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v2'));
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

test('desk_call_list_ignores_delayed_v1_response_across_approval', async ({ page }) => {
  const state = createInitialState();
  // Seed a submitted batch so Checker can approve it immediately
  state.decisions.push({
    workspace_id: WS_GEN2_ID,
    id: DEC_AAA_ID,
    proposal_id: PROP_AAA_ID,
    proposal_revision: 1,
    maker_id: MAKER_ID,
    action: 'override',
    ratio_pct: '30.00',
    reason: 'liquidity cut',
    created_at: '2026-12-11T09:15:00Z',
  });
  state.proposals[1].status = 'submitted';
  state.batches.push({
    workspace_id: WS_GEN2_ID,
    id: BATCH_ID,
    maker_id: MAKER_ID,
    base_policy_id: POL_V1_ID,
    run_id: RUN_ID,
    revision: 2,
    status: 'submitted',
    checker_id: null,
    checker_reason: null,
    created_at: '2026-12-11T09:20:00Z',
    submitted_at: '2026-12-11T09:25:00Z',
  });
  state.batchItemsByBatch[BATCH_ID] = [{ proposal_id: PROP_AAA_ID, decision_id: DEC_AAA_ID }];

  await installDeskMocks(page, state);
  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();

  await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);

  const callPanel = page.locator('[data-panel-id="calls"]');
  const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  await expect(callPanel).toContainText(/Policy v1/i);

  // Trigger a v1 /calls read that stays in flight across batch approval
  const gate = createGate();
  state.delayedCallsGate = gate;
  state.delayNextCallsV1 = true;
  await callPanel.getByRole('button', { name: /Refresh/i }).click();
  await gate.started;

  // Approve the batch while the v1 /calls request is still pending
  await proposalsPanel.getByRole('button', { name: /Approve Batch/i }).click();
  await expect(callPanel).toContainText(/Recomputing/i);

  // Now release the delayed v1 response — it MUST be cancelled/ignored and never overwrite recomputing!
  gate.release();
  await page.waitForTimeout(250);
  await expect(callPanel).toContainText(/Recomputing/i);
  await expect(callPanel).not.toContainText('25,000,000');

  // Refresh to load the ready v2 snapshot and confirm v2 stays intact
  await callPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect(callPanel).toContainText(/Policy v2/i);
  await expect(callPanel).toContainText('88,000,000');
});

test('desk_checker_fresh_context_inspects_frozen_batch_before_approval', async ({ browser }) => {
  const state = createInitialState();

  // Context 1: Maker creates decisions, creates batch, submits batch
  const makerContext = await browser.newContext();
  const makerPage = await makerContext.newPage();
  await installDeskMocks(makerPage, state);
  await makerPage.goto('/');
  await expect(makerPage.locator('.topbar')).toBeVisible();
  await makerPage.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  await makerPage.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(makerPage.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  const makerProposals = makerPage.locator('[data-panel-id="proposals"]');
  await makerProposals.locator('tr', { hasText: 'AAA' }).getByRole('button', { name: /Override/i }).click();
  await makerProposals.getByLabel(/Override Ratio/i).selectOption('30');
  await makerProposals.getByLabel(/Override Reason/i).fill('liquidity cut');
  await makerProposals.getByRole('button', { name: /Submit Override/i }).click();
  await makerProposals.locator('tr', { hasText: 'HBS' }).getByRole('button', { name: /^Approve$/i }).click();
  await makerProposals.getByRole('button', { name: /Create Batch/i }).click();
  await makerProposals.getByRole('button', { name: /Submit Batch/i }).click();
  await expect(makerProposals).toContainText(/submitted/i);
  await makerContext.close();

  // Context 2: Brand-new Checker browser context with zero shared in-memory state
  const checkerContext = await browser.newContext();
  const checkerPage = await checkerContext.newPage();
  await installDeskMocks(checkerPage, state);

  // First verify that if batch detail fails to load, Checker cannot blindly approve
  state.forceBatchDetail503 = true;
  await checkerPage.goto('/');
  await expect(checkerPage.locator('.topbar')).toBeVisible();
  await checkerPage.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  await checkerPage.getByRole('button', { name: /Sign In as Checker/i }).click();
  await expect(checkerPage.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);

  const checkerProposals = checkerPage.locator('[data-panel-id="proposals"]');
  const approveBatchBtn = checkerProposals.getByRole('button', { name: /Approve Batch/i });
  await expect(approveBatchBtn).toBeDisabled();

  // Restore batch detail endpoint and refresh — frozen decisions & evidence appear before approval
  state.forceBatchDetail503 = false;
  await checkerProposals.getByRole('button', { name: /Refresh/i }).click();
  const batchDetail = checkerProposals.getByTestId(`batch-detail-${BATCH_ID}`);
  await expect(batchDetail).toBeVisible();
  await expect(batchDetail).toContainText('AAA');
  await expect(batchDetail).toContainText('30%');
  await expect(batchDetail).toContainText('liquidity cut');
  await expect(batchDetail).toContainText('Model p_ineligible >= 0.60 cap at 20%');
  await expect(batchDetail).toContainText('HBS');
  await expect(batchDetail).toContainText('0%');
  await expect(batchDetail.locator('a[href="https://hnx.vn/hbs"]')).toBeVisible();

  await expect(approveBatchBtn).toBeEnabled();
  await approveBatchBtn.click();
  await expect(checkerProposals).toContainText(/approved/i);
  await checkerContext.close();
});

test('desk_rehydrates_persisted_decisions_across_reload', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();

  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  await proposalsPanel.locator('tr', { hasText: 'AAA' }).getByRole('button', { name: /Override/i }).click();
  await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  await proposalsPanel.getByLabel(/Override Reason/i).fill('liquidity cut');
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  await proposalsPanel.locator('tr', { hasText: 'HBS' }).getByRole('button', { name: /^Approve$/i }).click();

  // Reload the page BEFORE creating a batch
  await page.reload();
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  const aaaRow = proposalsPanel.locator('tr', { hasText: 'AAA' });
  const hbsRow = proposalsPanel.locator('tr', { hasText: 'HBS' });
  await expect(aaaRow).toContainText('Override 30%');
  await expect(aaaRow).toContainText('liquidity cut');
  await expect(hbsRow).toContainText('Approved 0%');

  const aaaCheck = proposalsPanel.getByLabel('Select AAA for batch');
  const hbsCheck = proposalsPanel.getByLabel('Select HBS for batch');
  await expect(aaaCheck).toBeEnabled();
  await expect(hbsCheck).toBeEnabled();
  await aaaCheck.check();
  await hbsCheck.check();

  await proposalsPanel.getByRole('button', { name: /Create Batch \(2\)/i }).click();
  await expect(proposalsPanel).toContainText(/draft/i);
  expect(state.createBatchPayloads.length).toBe(1);
  expect([...state.createBatchPayloads[0].decision_ids].sort()).toEqual([DEC_HBS_ID, DEC_AAA_ID].sort());
});

test('desk_maximize_preserves_override_draft_selections_and_retry_key', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();

  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  // Approve HBS so it is selected in the table
  await proposalsPanel.locator('tr', { hasText: 'HBS' }).getByRole('button', { name: /^Approve$/i }).click();
  await expect(proposalsPanel.getByLabel('Select HBS for batch')).toBeChecked();

  // Open AAA override draft and fail the first submit with 503 to establish an Idempotency-Key
  await proposalsPanel.locator('tr', { hasText: 'AAA' }).getByRole('button', { name: /Override/i }).click();
  await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  await proposalsPanel.getByLabel(/Override Reason/i).fill('draft survives maximize');
  state.forceNextDecision503 = true;
  const keysBefore = state.decisionIdempotencyKeys.length;
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  await expect(proposalsPanel).toContainText(/503/);
  expect(state.decisionIdempotencyKeys.length).toBe(keysBefore + 1);
  const firstRetryKey = state.decisionIdempotencyKeys[keysBefore];

  // Maximize proposals panel: draft, selections, and single table remain intact inside dialog
  await page.locator('[data-panel-id="proposals"] button[aria-label^="Maximize"]').click();
  const dialog = page.locator('[role="dialog"]');
  await expect(dialog).toBeVisible();
  await expect(page.locator('[data-testid="proposals-table"]')).toHaveCount(1);
  await expect(dialog.getByLabel(/Override Reason/i)).toHaveValue('draft survives maximize');
  await expect(dialog.getByLabel(/Override Ratio/i)).toHaveValue('30');
  await expect(dialog.getByLabel('Select HBS for batch')).toBeChecked();

  // Restore with Escape: draft and selections still intact
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(proposalsPanel.getByLabel(/Override Reason/i)).toHaveValue('draft survives maximize');
  await expect(proposalsPanel.getByLabel(/Override Ratio/i)).toHaveValue('30');
  await expect(proposalsPanel.getByLabel('Select HBS for batch')).toBeChecked();

  // After a 503 marks the panel stale, Submit Override stays disabled until a successful Refresh,
  // which must preserve both the draft and the retry Idempotency-Key.
  await expect(proposalsPanel.getByTestId('proposals-stale-badge')).toBeVisible();
  await expect(proposalsPanel.getByRole('button', { name: /Submit Override/i })).toBeDisabled();
  await proposalsPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect(proposalsPanel.getByTestId('proposals-stale-badge')).toHaveCount(0);
  await expect(proposalsPanel.getByLabel(/Override Reason/i)).toHaveValue('draft survives maximize');
  await expect(proposalsPanel.getByLabel(/Override Ratio/i)).toHaveValue('30');
  await expect(proposalsPanel.getByRole('button', { name: /Submit Override/i })).toBeEnabled();

  // Retry submit after refresh: must reuse the EXACT same Idempotency-Key!
  await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  await expect(proposalsPanel.locator('tr', { hasText: 'AAA' })).toContainText('draft survives maximize');
  expect(state.decisionIdempotencyKeys[keysBefore + 1]).toBe(firstRetryKey);
});

test('desk_sign_out_clears_auth_on_visitor_failure_and_signed_out_event', async ({ context, page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();

  // Part A: Sign out while visitor metadata /api/desk/session fails with 503
  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  state.forceSessionVisitor503 = true;
  state.observedAuthHeaders = [];
  await page.getByRole('button', { name: /Sign Out/i }).click();

  // Local and parent auth MUST clear immediately even though visitor metadata failed
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/VISITOR/i);
  const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  await expect(proposalsPanel.getByText(/Read-only visitor/i)).toBeVisible();
  await expect(proposalsPanel.getByRole('button', { name: /^Approve$/i })).toHaveCount(0);

  // Subsequent panel refresh must NOT send the previous bearer token
  state.observedAuthHeaders = [];
  await proposalsPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect.poll(() => state.observedAuthHeaders.some((h) => h.path.endsWith('/proposals'))).toBe(true);
  for (const req of state.observedAuthHeaders) {
    expect(req.auth).toBe('');
  }

  // Recover visitor metadata and sign in again for Part B
  state.forceSessionVisitor503 = false;
  await page.locator('[data-testid="desk-login-bar"]').getByRole('button', { name: /Retry/i }).click();
  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);

  // Part B: External Supabase SIGNED_OUT event broadcast from a second tab in the same browser context
  const secondTab = await context.newPage();
  await installDeskMocks(secondTab, state);
  await secondTab.goto('/');
  await expect(secondTab.locator('.topbar')).toBeVisible();
  await secondTab.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  await expect(secondTab.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);
  await secondTab.getByRole('button', { name: /Sign Out/i }).click();
  await expect(secondTab.locator('[data-testid="desk-role-badge"]')).toContainText(/VISITOR/i);
  await secondTab.close();

  // First tab MUST react to SIGNED_OUT and clear both local and parent auth immediately
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/VISITOR/i);
  await expect(proposalsPanel.getByText(/Read-only visitor/i)).toBeVisible();
  await expect(proposalsPanel.getByRole('button', { name: /^Approve$/i })).toHaveCount(0);
  state.observedAuthHeaders = [];
  await proposalsPanel.getByRole('button', { name: /Refresh/i }).click();
  await expect.poll(() => state.observedAuthHeaders.some((h) => h.path.endsWith('/proposals'))).toBe(true);
  for (const req of state.observedAuthHeaders) {
    expect(req.auth).toBe('');
  }
});

test('desk_batches_pagination_accesses_older_pending_batch', async ({ page }) => {
  const state = createInitialState();
  // Seed 100 newer completed batches on page 1, plus 2 older pending batches on page 2
  for (let i = 0; i < 100; i += 1) {
    state.batches.push({
      workspace_id: WS_GEN2_ID,
      id: `99999999-0000-4000-8000-${String(i + 1).padStart(12, '0')}`,
      maker_id: MAKER_ID,
      base_policy_id: POL_V1_ID,
      run_id: RUN_ID,
      revision: 3,
      status: 'rejected',
      checker_id: CHECKER_ID,
      checker_reason: `Historical batch ${i + 1}`,
      created_at: `2026-12-11T08:${String(Math.floor(i / 60)).padStart(2, '0')}:${String(i % 60).padStart(2, '0')}Z`,
    });
  }
  const olderDraftId = 'dddddddd-ffff-4000-8000-000000000101';
  const olderSubmittedId = 'eeeeeeee-ffff-4000-8000-000000000102';
  state.decisions.push({
    workspace_id: WS_GEN2_ID,
    id: DEC_AAA_ID,
    proposal_id: PROP_AAA_ID,
    proposal_revision: 1,
    maker_id: MAKER_ID,
    action: 'override',
    ratio_pct: '30.00',
    reason: 'older batch liquidity cut',
    created_at: '2026-12-10T09:15:00Z',
  });
  state.batches.push(
    {
      workspace_id: WS_GEN2_ID,
      id: olderDraftId,
      maker_id: MAKER_ID,
      base_policy_id: POL_V1_ID,
      run_id: RUN_ID,
      revision: 1,
      status: 'draft',
      checker_id: null,
      checker_reason: null,
      created_at: '2026-12-10T09:20:00Z',
    },
    {
      workspace_id: WS_GEN2_ID,
      id: olderSubmittedId,
      maker_id: MAKER_ID,
      base_policy_id: POL_V1_ID,
      run_id: RUN_ID,
      revision: 2,
      status: 'submitted',
      checker_id: null,
      checker_reason: null,
      created_at: '2026-12-10T09:21:00Z',
    }
  );
  state.batchItemsByBatch[olderDraftId] = [{ proposal_id: PROP_AAA_ID, decision_id: DEC_AAA_ID }];
  state.batchItemsByBatch[olderSubmittedId] = [{ proposal_id: PROP_AAA_ID, decision_id: DEC_AAA_ID }];

  await installDeskMocks(page, state);
  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();
  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();

  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  const batchesSection = page.getByTestId('desk-batches-section');
  await expect(batchesSection.getByRole('button', { name: /Load More Batches/i })).toBeVisible();
  await expect(batchesSection).not.toContainText(olderDraftId.slice(0, 8));

  await batchesSection.getByRole('button', { name: /Load More Batches/i }).click();
  const olderDraftRow = batchesSection.locator('tr', { hasText: olderDraftId.slice(0, 8) });
  await expect(olderDraftRow).toBeVisible();
  await olderDraftRow.getByRole('button', { name: /Submit Batch/i }).click();
  await expect(olderDraftRow).toContainText(/submitted/i);

  // Checker can also page to the older submitted batch, inspect its frozen evidence, and approve it
  await page.getByRole('button', { name: /Sign Out/i }).click();
  await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);
  await batchesSection.getByRole('button', { name: /Load More Batches/i }).click();
  const olderSubmittedRow = batchesSection.locator('tr', { hasText: olderSubmittedId.slice(0, 8) });
  await expect(olderSubmittedRow).toBeVisible();
  const olderDetail = batchesSection.getByTestId(`batch-detail-${olderSubmittedId}`);
  await expect(olderDetail).toContainText('older batch liquidity cut');
  await olderSubmittedRow.getByRole('button', { name: /Approve Batch/i }).click();
  await expect(olderSubmittedRow).toContainText(/approved/i);
});

test('desk_and_risk_reset_counters_are_isolated', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);

  const customRiskLayout = JSON.stringify({
    lg: [{ i: 'indices', x: 1, y: 1, w: 6, h: 8 }],
  });
  const customDeskLayout = JSON.stringify({
    lg: [
      { i: 'proposals', x: 0, y: 0, w: 12, h: 10 },
      { i: 'calls', x: 0, y: 10, w: 8, h: 10 },
      { i: 'audit', x: 8, y: 10, w: 8, h: 10 },
      { i: 'memo', x: 0, y: 20, w: 8, h: 12 },
      { i: 'mlst', x: 8, y: 20, w: 8, h: 12 },
    ],
  });

  await page.addInitScript(
    ({ riskVal, deskVal }) => {
      if (!window.localStorage.getItem('__test_seeded_layouts')) {
        window.localStorage.setItem('vn_risk_layout_v4', riskVal);
        window.localStorage.setItem('vn_desk_layout_v2', deskVal);
        window.localStorage.setItem('__test_seeded_layouts', '1');
      }
    },
    { riskVal: customRiskLayout, deskVal: customDeskLayout }
  );

  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();

  // Select a RISK preset and reset RISK grid — DESK saved layout MUST remain untouched when DESK next mounts
  await page.locator('.sidebar').getByRole('button', { name: /Compact Monitor/i }).click();
  const riskAfterPreset = await page.evaluate(() => localStorage.getItem('vn_risk_layout_v4'));
  expect(riskAfterPreset).not.toBe(customRiskLayout);

  await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  await expect(page.locator('[data-panel-id="proposals"]')).toBeVisible();
  const deskAfterRiskPreset = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v2'));
  expect(deskAfterRiskPreset).toBe(customDeskLayout);

  // Now reset DESK grid — RISK saved layout MUST remain untouched when RISK next mounts
  await page.locator('.topbar button[title="Reset dashboard layout to default"]').click();
  const deskAfterDeskReset = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v2'));
  expect(deskAfterDeskReset).not.toBe(customDeskLayout);

  await page.locator('.sidebar button[title="Today\'s Risk [RISK]"]').click();
  await expect(page.locator('[data-panel-id="proposals"]')).toHaveCount(0);
  const riskAfterDeskReset = await page.evaluate(() => localStorage.getItem('vn_risk_layout_v4'));
  expect(riskAfterDeskReset).toBe(riskAfterPreset);
});

test('memo_draft_edit_citations_and_checker_approval', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();

  await page.keyboard.press('/');
  await page.locator('.cmdk-input').fill('MEMO');
  await page.keyboard.press('Enter');
  await expect(page.locator('[data-panel-id="memo"]')).toHaveAttribute('data-focused-panel', 'true');
  const memoPanel = page.locator('[data-panel-id="memo"]');

  // Visitor: full read-only memo, citations inspectable, no mutation controls
  await expect(memoPanel.getByTestId('memo-section-market_overview')).toContainText('2026-12-11');
  await expect(memoPanel.getByTestId('memo-guard-badge')).toContainText(/guard passed/i);
  for (const name of [/Tạo \/ Làm mới nháp/, /Chỉnh sửa/, /Trình duyệt/, /Phê duyệt/]) {
    await expect(memoPanel.getByRole('button', { name })).toHaveCount(0);
  }
  await memoPanel.getByTestId('memo-cite-1').click();
  await expect(memoPanel.getByTestId('memo-citation-card')).toContainText('87/QĐ-UBCK');
  await expect(memoPanel.getByTestId('memo-citation-card')).toContainText('Hiệu lực từ 01/04/2017');

  // Maker drafts, edits a Vietnamese section, and the unsaved text survives maximize/Escape
  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);
  await memoPanel.getByRole('button', { name: /Tạo \/ Làm mới nháp/ }).click();
  await expect(memoPanel.getByTestId('memo-status')).toHaveText('draft');
  await memoPanel.getByRole('button', { name: /^Chỉnh sửa$/ }).click();
  const editor = memoPanel.getByLabel(/Edit 4\. Sự kiện công bố thông tin/);
  const edited = '- 2026-12-11 | LGC (HOSE): chậm công bố thông tin.\n- Ghi chú bàn rủi ro: theo dõi thanh khoản.';
  await editor.fill(edited);
  await page.locator('[data-panel-id="memo"] button[aria-label^="Maximize"]').click();
  const dialog = page.locator('[role="dialog"]');
  await expect(dialog.getByLabel(/Edit 4\. Sự kiện công bố thông tin/)).toHaveValue(edited);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(editor).toHaveValue(edited);
  await memoPanel.getByRole('button', { name: /Lưu chỉnh sửa/ }).click();
  await expect(memoPanel.getByTestId('memo-guard-badge')).toContainText(/Maker edit/);
  await expect(memoPanel.getByTestId('memo-section-disclosures_and_watch')).toContainText('theo dõi thanh khoản');
  await memoPanel.getByRole('button', { name: /Trình duyệt/ }).click();
  await expect(memoPanel.getByTestId('memo-status')).toHaveText('submitted');
  await expect(memoPanel.getByRole('button', { name: /Phê duyệt/ })).toHaveCount(0); // maker cannot approve

  // Checker approves (reject needs a non-blank reason)
  await page.getByRole('button', { name: /Sign Out/i }).click();
  await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);
  await expect(memoPanel.getByRole('button', { name: /^Từ chối$/ })).toBeDisabled();
  await memoPanel.getByPlaceholder(/Lý do từ chối/).fill('   ');
  await expect(memoPanel.getByRole('button', { name: /^Từ chối$/ })).toBeDisabled();
  await memoPanel.getByRole('button', { name: /Phê duyệt/ }).click();
  await expect(memoPanel.getByTestId('memo-status')).toHaveText('approved');
  await expect(memoPanel.getByTestId('memo-timeline')).toContainText('checker');

  // 409 workspace rotation clears the old selection cleanly
  state.forceNextMutationRetired409 = true;
  await memoPanel.getByRole('button', { name: /Tạo \/ Làm mới nháp/ }).click();
  await expect(page.getByText(/rotated to generation 3/)).toBeVisible();
  await expect(memoPanel).toContainText('No memo for this workspace yet.');
});

test('mlst_displays_phase2_metrics_and_top_scores', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  const bundle = JSON.parse(readFileSync(resolve(process.cwd(), 'public/data/dashboard_bundle.json'), 'utf-8'));
  const mg = bundle.marginability;
  test.skip(!mg, 'dashboard bundle has no marginability block');
  const headline = mg.eval_summary.models.find((m: { model: string }) => m.model === 'selected_procedure');

  await page.goto('/');
  await expect(page.locator('.topbar')).toBeVisible();
  await page.keyboard.press('/');
  await page.locator('.cmdk-input').fill('MLST');
  await page.keyboard.press('Enter');
  const panel = page.locator('[data-panel-id="mlst"]');
  await expect(panel).toHaveAttribute('data-focused-panel', 'true');

  await expect(panel.getByTestId('mlst-kpi-prauc')).toHaveText(headline.macro_pr_auc.toFixed(3));
  await expect(panel.getByTestId('mlst-kpi-pk')).toHaveText(`${(headline.macro_precision_at_k * 100).toFixed(1)}%`);
  await expect(panel.getByTestId('mlst-exchange-HOSE')).toBeVisible();
  await expect(panel.getByTestId('mlst-exchange-HNX')).toBeVisible();
  await expect(panel.getByTestId('mlst-model-table').locator('tbody tr')).toHaveCount(mg.eval_summary.models.length);
  for (const ex of ['HOSE', 'HNX']) {
    const sel = mg.eval_summary.by_exchange[ex].models.find((m: { model: string }) => m.model === 'selected_procedure');
    const row = panel.getByTestId(`mlst-exchange-${ex}`).locator('tbody tr', { hasText: sel.display_name });
    await expect(row.locator('td').nth(1)).toHaveText(sel.macro_pr_auc.toFixed(3));
  }
  const ordered = mg.scores_top.slice().sort((a: { p_ineligible_next: number }, b: { p_ineligible_next: number }) => b.p_ineligible_next - a.p_ineligible_next);
  for (let i = 0; i < 5; i += 1) {
    const cells = panel.getByTestId('mlst-scores-table').locator('tbody tr').nth(i).locator('td');
    await expect(cells.nth(1)).toHaveText(ordered[i].ticker);
    await expect(cells.nth(3)).toHaveText(`${(ordered[i].p_ineligible_next * 100).toFixed(1)}%`);
  }

  const table = panel.getByTestId('mlst-scores-table');
  await expect(table.locator('tbody tr')).toHaveCount(mg.scores_top.length);
  const hnx = mg.scores_top.filter((r: { exchange: string }) => r.exchange === 'HNX');
  await panel.getByRole('button', { name: 'HNX', exact: true }).click();
  await expect(table.locator('tbody tr')).toHaveCount(hnx.length);

  for (const theme of ['classic', 'dark']) {
    if (theme === 'dark') {
      await page.getByRole('button', { name: /Dark/i }).click();
      await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
    }
    const fvn = await panel.getByTestId('mlst-kpi-prauc').evaluate((el) => getComputedStyle(el).fontVariantNumeric);
    expect(fvn).toContain('tabular-nums');
  }

  // Ticker click routes to SEC only for tickers SEC can show; others are plain text (no wrong-stock jump).
  const universe = new Set(bundle.scorecard.map((r: { ticker: string }) => r.ticker));
  await panel.getByRole('button', { name: 'ALL', exact: true }).click();
  const outside = mg.scores_top.find((r: { ticker: string }) => !universe.has(r.ticker));
  if (outside) {
    await expect(table.getByRole('button', { name: outside.ticker, exact: true })).toHaveCount(0);
    await expect(table.getByText(outside.ticker, { exact: true }).first()).toBeVisible();
  }
  const inside = mg.scores_top.find((r: { ticker: string }) => universe.has(r.ticker));
  if (inside) {
    await table.getByRole('button', { name: inside.ticker, exact: true }).click();
    await expect(page.locator('.topbar')).toContainText('Security Analysis');
    await expect(page.locator('main select').first()).toHaveValue(inside.ticker);
  }
});

test('memo_concurrent_edit_conflict_keeps_text_and_never_overwrites', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  await page.goto('/');
  await page.locator('.sidebar button[title="Risk Memo [MEMO]"]').click();
  const memoPanel = page.locator('[data-panel-id="memo"]');
  await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  await expect(memoPanel.getByTestId('memo-status')).toHaveText('draft');

  await memoPanel.getByRole('button', { name: /^Chỉnh sửa$/ }).click();
  const editor = memoPanel.getByLabel(/Edit 4\. Sự kiện công bố thông tin/);
  await editor.fill('- Bản của tôi cho mục 4.');

  // Another maker saves a change to the SAME section meanwhile.
  const seed = state.memos[0];
  seed.sections = seed.sections.map((x: Record<string, any>) =>
    x.id === 'disclosures_and_watch' ? { ...x, body: '- Bản của người khác cho mục 4.' } : x);
  seed.revision += 1;
  await memoPanel.getByRole('button', { name: /Lưu chỉnh sửa/ }).click();
  await expect(memoPanel).toContainText(/409/);
  await expect(editor).toHaveValue('- Bản của tôi cho mục 4.');
  // Retrying on the new revision must not silently overwrite the other edit.
  const revBefore = seed.revision;
  await memoPanel.getByRole('button', { name: /Lưu chỉnh sửa/ }).click();
  await expect(memoPanel.getByTestId('memo-conflict-banner')).toContainText(/another edit changed the same section/);
  expect(seed.revision).toBe(revBefore);
  expect(seed.sections.find((x: Record<string, any>) => x.id === 'disclosures_and_watch').body).toBe('- Bản của người khác cho mục 4.');
  await memoPanel.getByRole('button', { name: /Dùng bản mới cho phần xung đột/ }).click();
  await expect(editor).toHaveValue('- Bản của người khác cho mục 4.');

  // A change to a DIFFERENT section by someone else is kept when my edit is saved.
  await memoPanel.getByLabel(/Edit 1\. Bối cảnh/).fill('- Phiên ngày 2026-12-11 ghi nhận tổng 2 đề xuất (đã rà soát).');
  seed.sections = seed.sections.map((x: Record<string, any>) =>
    x.id === 'early_warning_calls' ? { ...x, body: '- 1 tài khoản gọi ký quỹ, 0 tài khoản giải chấp (đã đối chiếu).' } : x);
  seed.revision += 1;
  await memoPanel.getByRole('button', { name: /Lưu chỉnh sửa/ }).click(); // 409, reload
  await expect(memoPanel).toContainText(/409/);
  await memoPanel.getByRole('button', { name: /Lưu chỉnh sửa/ }).click();
  await expect(memoPanel.getByTestId('memo-section-market_overview')).toContainText('đã rà soát');
  await expect(memoPanel.getByTestId('memo-section-early_warning_calls')).toContainText('đã đối chiếu');

  // Draft over a maker-edited memo is skipped by the server and the user is told so.
  await memoPanel.getByRole('button', { name: /Tạo \/ Làm mới nháp/ }).click();
  await expect(memoPanel.getByTestId('memo-notice')).toContainText('existing_demo_memo_protected');
});

test('memo_switching_to_an_unloadable_memo_leaves_nothing_actionable', async ({ page }) => {
  const state = createInitialState();
  const OTHER_ID = 'dddddddd-dddd-4ddd-8ddd-dddddddddd99';
  state.memos[0].status = 'submitted';
  state.memos[0].maker_id = MAKER_ID;
  state.memos.unshift(seedMemo(WS_GEN2_ID, OTHER_ID, { as_of: '2026-12-10', status: 'submitted', maker_id: MAKER_ID }));
  await installDeskMocks(page, state);
  await page.goto('/');
  await page.locator('.sidebar button[title="Risk Memo [MEMO]"]').click();
  await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  const memoPanel = page.locator('[data-panel-id="memo"]');
  await expect(memoPanel.getByRole('button', { name: /Phê duyệt/ })).toBeVisible();

  state.memos = state.memos.filter((m) => m.id !== OTHER_ID); // its detail now 404s
  await memoPanel.getByLabel('Memo session').selectOption(OTHER_ID);
  await expect(memoPanel).toContainText(/404/);
  await expect(memoPanel.getByRole('button', { name: /Phê duyệt/ })).toHaveCount(0);
  await expect(memoPanel.getByTestId('memo-status')).toHaveCount(0);
});

test('mlst_empty_evaluation_shows_a_gap_without_breaking_the_desk', async ({ page }) => {
  const state = createInitialState();
  await installDeskMocks(page, state);
  await page.route('**/data/dashboard_bundle.json', async (route) => {
    const res = await route.fetch();
    const json = await res.json();
    json.marginability = { ...json.marginability, eval_summary: {}, scores_top: [],
      unavailable_reason: 'model trained on labels announced up to 2026-10-08, after as_of' };
    await route.fulfill({ response: res, json });
  });
  await page.goto('/');
  await page.locator('.sidebar button[title="Marginability [MLST]"]').click();
  await expect(page.getByTestId('mlst-unavailable')).toContainText('2026-10-08, after as_of');
  await expect(page.locator('[data-panel-id="proposals"]')).toBeVisible();
  await expect(page.locator('[data-panel-id="memo"]')).toBeVisible();
});
