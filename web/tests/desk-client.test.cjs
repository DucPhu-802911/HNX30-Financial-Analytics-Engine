// Run without a browser or new dependencies: node --test tests/desk-client.test.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

function loadClient(fetch) {
  const filename = path.resolve(__dirname, '../src/utils/deskApi.ts');
  const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exports = {};
  vm.runInNewContext(source, {
    exports, require: () => ({ API_BASE_URL: '' }), fetch,
    Headers, AbortController, DOMException, URLSearchParams, URL,
    document: {
      createElement: () => ({ click() {}, remove() {} }),
      body: { appendChild() {} },
    },
    window: { setTimeout, clearTimeout },
  }, { filename });
  return exports;
}

for (const body of [{}, [], { items: 'invalid' }]) {
  test(`rejects malformed proposal page ${JSON.stringify(body)}`, async () => {
    const api = loadClient(async () => Response.json(body));
    await assert.rejects(api.fetchProposals('workspace'), /invalid|malformed/i);
  });
}

test('an arbitrary JSON object cannot become a successful decision', async () => {
  const api = loadClient(async () => Response.json({ status: 'ok' }));
  await assert.rejects(api.decideProposal('workspace', 'proposal', {
    action: 'approve', expected_revision: 1,
  }, 'test-token', 'retry-key'), /invalid|malformed/i);
});

test('call pages must bind ready rows to a snapshot and policy', async () => {
  const api = loadClient(async () => Response.json({
    workspace_id: 'workspace', status: 'ready', items: [], next_cursor: null, limit: 100,
    snapshot_id: null, policy_id: null,
  }));
  await assert.rejects(api.fetchCalls('workspace'), /invalid|malformed/i);
});

test('caller cancellation aborts the bounded request', async () => {
  const caller = new AbortController();
  caller.abort();
  const api = loadClient(async (_url, init) => {
    assert.equal(init.signal.aborted, true);
    throw new DOMException('Aborted', 'AbortError');
  });
  await assert.rejects(api.deskRequest('/api/desk/session', { signal: caller.signal }),
    (error) => error.status === 503 && /cancelled/i.test(error.message));
});

test('retry sends identical payload and idempotency header; errors never simulate success', async () => {
  const requests = [];
  const api = loadClient(async (url, init) => {
    requests.push({ url, body: init.body, key: init.headers.get('Idempotency-Key') });
    return Response.json({ detail: 'Unavailable' }, { status: 503 });
  });
  const body = { action: 'approve', expected_revision: 1 };
  for (let attempt = 0; attempt < 2; attempt += 1) {
    await assert.rejects(api.decideProposal('workspace', 'proposal', body, 'test-token', 'same-key'),
      (error) => error.status === 503);
  }
  assert.deepEqual(requests[0], requests[1]);
});

test('HTML fallback cannot be downloaded as an export file', async () => {
  const api = loadClient(async () => new Response('<html>SPA fallback</html>', {
    headers: { 'Content-Type': 'text/html' },
  }));
  await assert.rejects(api.downloadExportFile('workspace', 'export', 'calls.csv'),
    /invalid.*export|export.*invalid/i);
});

function loadState() {
  const filename = path.resolve(__dirname, '../src/utils/deskState.ts');
  const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exports = {};
  vm.runInNewContext(source, { exports }, { filename });
  return exports;
}

test('a refreshed proposal binds the retained draft to the new evidence ID', () => {
  const { findCurrentProposal } = loadState();
  const old = { id: 'old', ticker: 'AAA', exchange: 'HOSE', status: 'superseded', revision: 1 };
  const fresh = { ...old, id: 'new', supersedes_id: 'old', status: 'proposed', revision: 2 };
  assert.equal(findCurrentProposal([old, fresh], old), fresh);
  assert.equal(findCurrentProposal([fresh], old), fresh);
  assert.equal(findCurrentProposal([{ ...fresh, exchange: 'HNX' }], old), null);
});

test('pagination never combines rows from different snapshots or workspaces', () => {
  const { mergeCallRows } = loadState();
  const old = { workspace_id: 'one', snapshot_id: 'v1', policy_id: 'p1', status: 'ready' };
  const row = { account_id: 'A' };
  assert.throws(() => mergeCallRows(old, [row], { ...old, snapshot_id: 'v2', items: [] }, true), /changed/i);
  assert.throws(() => mergeCallRows(old, [row], { ...old, workspace_id: 'two', items: [] }, true), /changed/i);
  const rows = mergeCallRows(old, [row], { ...old, items: [row, { account_id: 'B' }] }, true);
  assert.equal(rows.length, 2);
  assert.equal(mergeCallRows(old, [row], { ...old, status: 'recomputing', items: [] }, false).length, 0);
});

test('GET /batches rejects a single batch object instead of a page envelope', async () => {
  const api = loadClient(async () => Response.json({
    id: 'b1', workspace_id: 'ws1', maker_id: 'm1', status: 'draft', revision: 1,
  }));
  await assert.rejects(api.fetchBatches('ws1'), /invalid|malformed/i);
});

test('canExportApprovedBatch blocks stale pre-approval call snapshots and recomputing state', () => {
  const { canExportApprovedBatch } = loadState();
  const approvedBatch = {
    id: 'batch-1',
    base_policy_id: 'pol-v1',
    status: 'approved',
  };
  // Stale v1 call snapshot (matches base_policy_id) must be blocked even before policy map loads
  assert.equal(
    canExportApprovedBatch({
      batch: approvedBatch,
      role: 'checker',
      isStaleOffline: false,
      callStatus: 'ready',
      callSnapshotId: 'snap-v1',
      callPolicyId: 'pol-v1',
      batchPolicyId: null,
    }),
    false
  );
  // Recomputing call state must be blocked
  assert.equal(
    canExportApprovedBatch({
      batch: approvedBatch,
      role: 'checker',
      isStaleOffline: false,
      callStatus: 'recomputing',
      callSnapshotId: null,
      callPolicyId: 'pol-v2',
      batchPolicyId: 'pol-v2',
    }),
    false
  );
  // Mismatched newer policy v3 snapshot cannot export v2 batch blindly
  assert.equal(
    canExportApprovedBatch({
      batch: approvedBatch,
      role: 'checker',
      isStaleOffline: false,
      callStatus: 'ready',
      callSnapshotId: 'snap-v3',
      callPolicyId: 'pol-v3',
      batchPolicyId: 'pol-v2',
    }),
    false
  );
  // Matching ready v2 call snapshot is enabled for checker/maker
  assert.equal(
    canExportApprovedBatch({
      batch: approvedBatch,
      role: 'checker',
      isStaleOffline: false,
      callStatus: 'ready',
      callSnapshotId: 'snap-v2',
      callPolicyId: 'pol-v2',
      batchPolicyId: 'pol-v2',
    }),
    true
  );
  // Visitor cannot export policy batch
  assert.equal(
    canExportApprovedBatch({
      batch: approvedBatch,
      role: 'visitor',
      isStaleOffline: false,
      callStatus: 'ready',
      callSnapshotId: 'snap-v2',
      callPolicyId: 'pol-v2',
      batchPolicyId: 'pol-v2',
    }),
    false
  );
});

test('formatProposalReasons formats real backend message, model_factors, risk_factors, and hides complete coverage marker', () => {
  const { formatProposalReasons } = loadState();
  const formatted = formatProposalReasons([
    {
      code: 'model_cut_cap',
      message: 'Model probability 0.65 >= 0.60; cap margin ratio at 20%.',
    },
    {
      code: 'evidence_coverage',
      model_score: true,
      tier_data: true,
      official_list: true,
      complete: true,
    },
    {
      code: 'model_factors',
      top_reasons: [
        { feature: 'floor_days_60d', contribution: 0.412 },
        { feature: 'vol_20d', contribution: -0.051 },
      ],
    },
    {
      code: 'risk_factors',
      risk_tier: 'D',
      risk_score: 74.5,
    },
    {
      code: 'disclosure',
      event_date: '2026-12-09',
      event_type: 'warning',
      detail: 'Warning status notice',
      source_url: 'https://hnx.vn/disc/1',
    },
  ]);

  assert.equal(formatted.length, 4);
  assert.equal(formatted[0].text, 'Model probability 0.65 >= 0.60; cap margin ratio at 20%.');
  assert.match(formatted[1].text, /floor_days_60d \(\+0\.412\)/);
  assert.match(formatted[2].text, /Tier D.*74\.5/);
  assert.equal(formatted[3].date, '2026-12-09');
  assert.equal(formatted[3].sourceUrl, 'https://hnx.vn/disc/1');
});

test('fetchCalls forwards caller AbortSignal so superseded reads are cancelled', async () => {
  const controller = new AbortController();
  let observedSignal = null;
  const api = loadClient(async (_url, init) => {
    observedSignal = init.signal;
    controller.abort();
    throw new DOMException('Aborted', 'AbortError');
  });
  await assert.rejects(
    api.fetchCalls('ws1', { limit: 100 }, null, controller.signal),
    (error) => error.status === 503 && /cancelled/i.test(error.message)
  );
  assert.equal(observedSignal?.aborted, true);
});

test('fetchDecisions and fetchBatchDetail validate response envelopes', async () => {
  const badApi = loadClient(async () => Response.json({ invalid: true }));
  await assert.rejects(badApi.fetchDecisions('ws1'), /invalid|malformed/i);
  await assert.rejects(badApi.fetchBatchDetail('ws1', 'b1'), /invalid|malformed/i);

  const okDecisionsApi = loadClient(async () => Response.json({
    workspace_id: 'ws1',
    items: [
      {
        workspace_id: 'ws1',
        id: 'dec-1',
        proposal_id: 'prop-1',
        proposal_revision: 1,
        maker_id: 'maker-1',
        action: 'override',
        ratio_pct: '30.00',
        reason: 'liquidity cut',
        created_at: '2026-12-11T09:15:00Z',
      },
    ],
    next_cursor: null,
    limit: 100,
  }));
  const decPage = await okDecisionsApi.fetchDecisions('ws1');
  assert.equal(decPage.items.length, 1);
  assert.equal(decPage.items[0].reason, 'liquidity cut');

  const okDetailApi = loadClient(async () => Response.json({
    batch: {
      workspace_id: 'ws1',
      id: 'b1',
      maker_id: 'maker-1',
      base_policy_id: 'pol-1',
      run_id: 'run-1',
      revision: 2,
      status: 'submitted',
      checker_id: null,
      checker_reason: null,
      created_at: '2026-12-11T09:20:00Z',
    },
    items: [
      {
        proposal_id: 'prop-1',
        decision_id: 'dec-1',
        decision: {
          workspace_id: 'ws1',
          id: 'dec-1',
          proposal_id: 'prop-1',
          proposal_revision: 1,
          maker_id: 'maker-1',
          action: 'override',
          ratio_pct: '30.00',
          reason: 'liquidity cut',
          created_at: '2026-12-11T09:15:00Z',
        },
        proposal: {
          workspace_id: 'ws1',
          id: 'prop-1',
          ticker: 'AAA',
          exchange: 'HOSE',
          as_of: '2026-12-11',
          revision: 1,
          supersedes_id: null,
          base_policy_id: 'pol-1',
          run_id: 'run-1',
          action: 'cut_ratio',
          current_ratio_pct: '40.00',
          proposed_ratio_pct: '20.00',
          p_ineligible_next: '0.65',
          reasons: [],
          status: 'submitted',
        },
      },
    ],
  }));
  const detail = await okDetailApi.fetchBatchDetail('ws1', 'b1');
  assert.equal(detail.batch.id, 'b1');
  assert.equal(detail.items[0].decision.reason, 'liquidity cut');
});

test('rehydrateCurrentDecisions selects latest decision matching each proposal revision', () => {
  const { rehydrateCurrentDecisions } = loadState();
  const proposals = [
    { id: 'p1', revision: 2, status: 'decided' },
    { id: 'p2', revision: 1, status: 'decided' },
  ];
  const decisions = [
    { id: 'd-old-rev', proposal_id: 'p1', proposal_revision: 1, action: 'approve', ratio_pct: '20.00', reason: null, created_at: '2026-12-11T08:00:00Z' },
    { id: 'd-p1-earlier', proposal_id: 'p1', proposal_revision: 2, action: 'approve', ratio_pct: '20.00', reason: null, created_at: '2026-12-11T09:00:00Z' },
    { id: 'd-p1-latest', proposal_id: 'p1', proposal_revision: 2, action: 'override', ratio_pct: '30.00', reason: 'liquidity cut', created_at: '2026-12-11T10:00:00Z' },
    { id: 'd-p2', proposal_id: 'p2', proposal_revision: 1, action: 'approve', ratio_pct: '0.00', reason: null, created_at: '2026-12-11T09:30:00Z' },
  ];
  const map = rehydrateCurrentDecisions(proposals, decisions);
  assert.equal(map.p1.id, 'd-p1-latest');
  assert.equal(map.p1.reason, 'liquidity cut');
  assert.equal(map.p2.id, 'd-p2');
});

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function loadTsModule(relPath, moduleOverrides = {}) {
  const filename = path.resolve(__dirname, relPath);
  const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.React,
      esModuleInterop: true,
    },
  }).outputText;
  const mod = { exports: {} };
  const customRequire = (spec) => {
    if (Object.prototype.hasOwnProperty.call(moduleOverrides, spec)) {
      return moduleOverrides[spec];
    }
    if (spec === 'lucide-react') {
      return new Proxy({}, { get: () => () => null });
    }
    if (spec.startsWith('.')) {
      const base = path.resolve(path.dirname(filename), spec);
      for (const ext of ['.ts', '.tsx', '.js']) {
        if (fs.existsSync(base + ext)) {
          return loadTsModule(path.relative(__dirname, base + ext), moduleOverrides);
        }
      }
    }
    return require(spec);
  };
  vm.runInNewContext(
    source,
    {
      module: mod,
      exports: mod.exports,
      require: customRequire,
      console,
      setTimeout,
      clearTimeout,
      Promise,
      URLSearchParams,
      URL,
      crypto,
    },
    { filename }
  );
  return mod.exports;
}

function createComponentHarness(componentRelPath, exportName, deskApiOverrides) {
  const slots = [];
  const effects = [];
  let hookIdx = 0;
  let currentProps = null;
  let lastTree = null;
  let mounted = true;
  let dirty = false;

  const depsChanged = (prev, next) => {
    if (!prev || !next || prev.length !== next.length) return true;
    for (let i = 0; i < next.length; i += 1) {
      if (!Object.is(prev[i], next[i])) return true;
    }
    return false;
  };

  const mockReact = {
    Fragment: Symbol.for('react.fragment'),
    createElement(type, props, ...children) {
      const flat = [];
      const push = (item) => {
        if (Array.isArray(item)) item.forEach(push);
        else if (item !== null && item !== undefined && item !== false && item !== true) flat.push(item);
      };
      push(children);
      return { type, props: { ...(props || {}), children: flat } };
    },
    useState(init) {
      const idx = hookIdx++;
      if (slots.length <= idx) {
        slots[idx] = typeof init === 'function' ? init() : init;
      }
      const setter = (val) => {
        if (!mounted) return;
        const next = typeof val === 'function' ? val(slots[idx]) : val;
        if (!Object.is(slots[idx], next)) {
          slots[idx] = next;
          dirty = true;
        }
      };
      return [slots[idx], setter];
    },
    useRef(init) {
      const idx = hookIdx++;
      if (slots.length <= idx) {
        slots[idx] = { current: init };
      }
      return slots[idx];
    },
    useMemo(factory, deps) {
      const idx = hookIdx++;
      if (slots.length <= idx || depsChanged(slots[idx].deps, deps)) {
        slots[idx] = { value: factory(), deps };
      }
      return slots[idx].value;
    },
    useCallback(fn, deps) {
      return mockReact.useMemo(() => fn, deps);
    },
    useEffect(fn, deps) {
      const idx = hookIdx++;
      const prev = slots[idx];
      if (!prev || depsChanged(prev.deps, deps)) {
        slots[idx] = { deps, cleanup: prev?.cleanup };
        effects.push({ idx, fn });
      }
    },
  };

  class MockDeskApiError extends Error {
    constructor(status, message, opts = {}) {
      super(message);
      this.name = 'DeskApiError';
      this.status = status;
      this.code = opts.code ?? null;
      this.activeWorkspaceId = opts.activeWorkspaceId ?? null;
      this.detail = opts.detail ?? null;
      this.isNetworkError = opts.isNetworkError ?? false;
      this.retryAfterSeconds = opts.retryAfterSeconds ?? null;
    }
  }

  const deskApiMock = {
    DeskApiError: MockDeskApiError,
    generateIdempotencyKey: (() => {
      let n = 0;
      return () => `idem-key-${++n}`;
    })(),
    ...deskApiOverrides,
  };

  const mod = loadTsModule(componentRelPath, {
    react: { ...mockReact, default: mockReact },
    '../../utils/deskApi': deskApiMock,
  });
  const Component = mod[exportName];

  const renderOnce = () => {
    hookIdx = 0;
    dirty = false;
    lastTree = Component(currentProps);
    const pending = effects.splice(0, effects.length);
    for (const eff of pending) {
      if (typeof slots[eff.idx]?.cleanup === 'function') {
        slots[eff.idx].cleanup();
      }
      const cleanup = eff.fn();
      slots[eff.idx].cleanup = typeof cleanup === 'function' ? cleanup : undefined;
    }
  };

  const settle = async (ticks = 12) => {
    for (let i = 0; i < ticks; i += 1) {
      if (dirty) renderOnce();
      await new Promise((r) => setImmediate(r));
      if (dirty) renderOnce();
    }
  };

  const walk = (node, pred, out = []) => {
    if (!node || typeof node !== 'object') return out;
    if (pred(node)) out.push(node);
    const ch = node.props?.children;
    if (Array.isArray(ch)) {
      for (const c of ch) walk(c, pred, out);
    }
    return out;
  };

  const textOf = (node) => {
    if (node === null || node === undefined || typeof node === 'boolean') return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(textOf).join('');
    return textOf(node.props?.children ?? []);
  };

  return {
    MockDeskApiError,
    mount(props) {
      currentProps = props;
      renderOnce();
    },
    rerender(props) {
      currentProps = props;
      renderOnce();
    },
    unmount() {
      mounted = false;
      for (const s of slots) {
        if (s && typeof s.cleanup === 'function') s.cleanup();
      }
    },
    settle,
    getTree: () => lastTree,
    findAll: (pred) => walk(lastTree, pred),
    findByTestId: (id) => walk(lastTree, (n) => n.props?.['data-testid'] === id)[0] ?? null,
    textOf,
  };
}

test('AuditPanel ignores delayed responses from a retired workspace after rotation', async () => {
  const wsOld = '11111111-1111-4111-8111-111111111112';
  const wsNew = '11111111-1111-4111-8111-111111111113';

  const oldAudit = createDeferred();
  const oldPolicies = createDeferred();
  const newAudit = createDeferred();
  const newPolicies = createDeferred();
  const policiesLoadedCalls = [];

  const harness = createComponentHarness('../src/components/desk/AuditPanel.tsx', 'AuditPanel', {
    fetchAuditEvents: (wsId) => (wsId === wsOld ? oldAudit.promise : newAudit.promise),
    fetchPolicies: (wsId) => (wsId === wsOld ? oldPolicies.promise : newPolicies.promise),
    fetchPolicySnapshot: async () => ({ version: {}, items: [] }),
    downloadExportFile: async () => {},
  });

  harness.mount({
    workspaceId: wsOld,
    session: null,
    refreshToken: 0,
    sessionExports: [],
    onPoliciesLoaded: (items) => policiesLoadedCalls.push(items.map((p) => p.id)),
  });
  await harness.settle(3);

  // Rotate to new active workspace BEFORE old workspace requests complete.
  harness.rerender({
    workspaceId: wsNew,
    session: null,
    refreshToken: 1,
    sessionExports: [],
    onPoliciesLoaded: (items) => policiesLoadedCalls.push(items.map((p) => p.id)),
  });
  await harness.settle(3);

  // New workspace responses arrive FIRST.
  newAudit.resolve({
    workspace_id: wsNew,
    items: [
      {
        workspace_id: wsNew,
        event_id: 'ev-new-1',
        entity_type: 'desk_run',
        entity_id: 'run-new-0001',
        action: 'new_gen_event',
        actor_id: '00000000-0000-0000-0000-000000000001',
        actor_role: 'system',
        before_state: null,
        after_state: { generation: 3 },
        reason: 'fresh gen3 audit event',
        request_id: 'req-new-1',
        created_at: '2026-12-12T00:17:00Z',
      },
    ],
    next_cursor: null,
    limit: 100,
  });
  newPolicies.resolve({
    workspace_id: wsNew,
    items: [
      {
        workspace_id: wsNew,
        id: 'pol-new-v1',
        version: 1,
        parent_id: null,
        batch_id: null,
        as_of: '2026-12-12',
        approved_by: null,
        approved_at: '2026-12-12T00:00:00Z',
        source_kind: 'bootstrap',
      },
    ],
    next_cursor: null,
    limit: 100,
  });
  await harness.settle(6);

  const tableBeforeOld = harness.textOf(harness.findByTestId('audit-log-table'));
  assert.match(tableBeforeOld, /fresh gen3 audit event/);
  assert.deepEqual(policiesLoadedCalls, [['pol-new-v1']]);

  // Delayed responses from retired workspace arrive SECOND (out of order).
  oldAudit.resolve({
    workspace_id: wsOld,
    items: [
      {
        workspace_id: wsOld,
        event_id: 'ev-old-1',
        entity_type: 'desk_run',
        entity_id: 'run-old-0001',
        action: 'retired_gen_event',
        actor_id: '00000000-0000-0000-0000-000000000001',
        actor_role: 'system',
        before_state: null,
        after_state: { generation: 2 },
        reason: 'RETIRED gen2 stale audit event',
        request_id: 'req-old-1',
        created_at: '2026-12-11T08:00:00Z',
      },
    ],
    next_cursor: null,
    limit: 100,
  });
  oldPolicies.resolve({
    workspace_id: wsOld,
    items: [
      {
        workspace_id: wsOld,
        id: 'pol-old-v1',
        version: 1,
        parent_id: null,
        batch_id: 'batch-old-1',
        as_of: '2026-12-11',
        approved_by: null,
        approved_at: '2026-12-11T00:00:00Z',
        source_kind: 'approved_batch',
      },
    ],
    next_cursor: null,
    limit: 100,
  });
  await harness.settle(6);

  const tableAfterOld = harness.textOf(harness.findByTestId('audit-log-table'));
  assert.match(tableAfterOld, /fresh gen3 audit event/);
  assert.doesNotMatch(tableAfterOld, /RETIRED gen2 stale audit event/);
  assert.deepEqual(policiesLoadedCalls, [['pol-new-v1']]);
  assert.equal(harness.findByTestId('audit-stale-badge'), null);
  harness.unmount();
});

test('ProposalsPanel hydrates all 200 decided proposals across paginated pages in bounded chunks', async () => {
  const wsId = '11111111-1111-4111-8111-111111111112';
  const polId = '33333333-3333-4333-8333-333333333331';
  const runId = '44444444-4444-4444-8444-444444444441';
  const makerId = '22222222-2222-4222-8222-222222222221';

  // 200 decided proposals across two 100-item pages.
  const allProposals = Array.from({ length: 200 }, (_, i) => ({
    workspace_id: wsId,
    id: `77777777-0000-4000-8000-${String(i + 1).padStart(12, '0')}`,
    ticker: `T${String(i + 1).padStart(3, '0')}`,
    exchange: 'HOSE',
    as_of: '2026-12-11',
    revision: 1,
    supersedes_id: null,
    base_policy_id: polId,
    run_id: runId,
    action: 'cut_ratio',
    current_ratio_pct: '40.00',
    proposed_ratio_pct: '20.00',
    p_ineligible_next: '0.65000000',
    reasons: [{ code: 'model_cut_cap', message: 'cap 20%' }],
    status: 'decided',
  }));

  // 100 newer historical decisions + 200 active decisions -> initial limit=200 page only covers page 1 proposals.
  const historicalDecisions = Array.from({ length: 100 }, (_, i) => ({
    workspace_id: wsId,
    id: `88888888-9999-4000-8000-${String(i + 1).padStart(12, '0')}`,
    proposal_id: `77777777-9999-4000-8000-${String(i + 1).padStart(12, '0')}`,
    proposal_revision: 1,
    maker_id: makerId,
    action: 'approve',
    ratio_pct: '20.00',
    reason: null,
    created_at: '2026-12-11T11:00:00Z',
  }));
  const activeDecisions = allProposals.map((p, i) => ({
    workspace_id: wsId,
    id: `88888888-0000-4000-8000-${String(i + 1).padStart(12, '0')}`,
    proposal_id: p.id,
    proposal_revision: 1,
    maker_id: makerId,
    action: 'approve',
    ratio_pct: '20.00',
    reason: null,
    created_at: '2026-12-11T09:00:00Z',
  }));
  const allDecisions = [...historicalDecisions, ...activeDecisions];

  let activeBackfillConcurrency = 0;
  let maxBackfillConcurrency = 0;
  const backfillIds = [];

  const harness = createComponentHarness('../src/components/desk/ProposalsPanel.tsx', 'ProposalsPanel', {
    fetchProposals: async (_ws, params = {}) => {
      const offset = params.cursor ? Number(String(params.cursor).replace('offset:', '')) : 0;
      const limit = params.limit ?? 100;
      const items = allProposals.slice(offset, offset + limit);
      const nextOffset = offset + items.length;
      return {
        workspace_id: wsId,
        items,
        next_cursor: nextOffset < allProposals.length ? `offset:${nextOffset}` : null,
        limit,
      };
    },
    fetchDecisions: async (_ws, params = {}) => {
      if (params.proposalId) {
        activeBackfillConcurrency += 1;
        maxBackfillConcurrency = Math.max(maxBackfillConcurrency, activeBackfillConcurrency);
        backfillIds.push(params.proposalId);
        await new Promise((r) => setImmediate(r));
        activeBackfillConcurrency -= 1;
        const matched = allDecisions.filter((d) => d.proposal_id === params.proposalId);
        return { workspace_id: wsId, items: matched, next_cursor: null, limit: params.limit ?? 20 };
      }
      const offset = params.cursor ? Number(String(params.cursor).replace('offset:', '')) : 0;
      const limit = params.limit ?? 100;
      const items = allDecisions.slice(offset, offset + limit);
      const nextOffset = offset + items.length;
      return {
        workspace_id: wsId,
        items,
        next_cursor: nextOffset < allDecisions.length ? `offset:${nextOffset}` : null,
        limit,
      };
    },
    fetchBatches: async () => ({ workspace_id: wsId, items: [], next_cursor: null, limit: 100 }),
    fetchBatchDetail: async () => ({ batch: {}, items: [] }),
    decideProposal: async () => ({}),
    createBatch: async () => ({}),
    submitBatch: async () => ({}),
    reviewBatch: async () => ({}),
    registerBatchExport: async () => ({}),
  });

  const makerSession = {
    accessToken: 'maker-token',
    refreshToken: 'maker-refresh',
    expiresAt: Date.now() + 3600_000,
    actor: { user_id: makerId, email: 'maker@demo.local', authenticated: true },
    role: 'maker',
    workspaceId: wsId,
    generation: 2,
    currentPolicyId: polId,
    demoLogin: { enabled: true },
  };

  harness.mount({ workspaceId: wsId, session: makerSession, refreshToken: 0 });
  await harness.settle(15);

  const page1Boxes = harness.findAll(
    (n) => n.type === 'input' && n.props?.type === 'checkbox' && /^Select T\d+ for batch$/.test(n.props?.['aria-label'] || '')
  );
  assert.equal(page1Boxes.length, 100);
  assert.equal(page1Boxes.filter((b) => !b.props.disabled).length, 100);

  const loadMoreBtn = harness.findAll(
    (n) => n.type === 'button' && /Load More Proposals/i.test(harness.textOf(n))
  )[0];
  assert.ok(loadMoreBtn, 'Expected Load More Proposals button for page 2');

  loadMoreBtn.props.onClick();
  await harness.settle(40);

  const allBoxes = harness.findAll(
    (n) => n.type === 'input' && n.props?.type === 'checkbox' && /^Select T\d+ for batch$/.test(n.props?.['aria-label'] || '')
  );
  assert.equal(allBoxes.length, 200);
  const selectableCount = allBoxes.filter((b) => !b.props.disabled).length;
  assert.equal(selectableCount, 200, `Expected all 200 decided proposals to be selectable, got ${selectableCount}`);
  assert.ok(maxBackfillConcurrency > 0 && maxBackfillConcurrency <= 20, `Expected bounded chunk concurrency <= 20, got ${maxBackfillConcurrency}`);
  assert.equal(backfillIds.length, 100);
  harness.unmount();
});

for (const check of ['button', 'handler']) {
  test(`ProposalsPanel override ${check} requires a successful refresh and retains retry identity`, async () => {
    const proposal = {
      workspace_id: 'ws', id: 'proposal', ticker: 'AAA', exchange: 'HOSE',
      as_of: '2026-12-11', revision: 1, base_policy_id: 'policy', run_id: 'run',
      action: 'cut_ratio', current_ratio_pct: '40.00', proposed_ratio_pct: '20.00',
      p_ineligible_next: '0.65', reasons: [], status: 'proposed',
    };
    const page = (items) => ({ workspace_id: 'ws', items, next_cursor: null, limit: 100 });
    let refresh;
    const mutations = [];
    const harness = createComponentHarness('../src/components/desk/ProposalsPanel.tsx', 'ProposalsPanel', {
      fetchProposals: () => refresh ? refresh.promise : Promise.resolve(page([proposal])),
      fetchDecisions: async () => page([]),
      fetchBatches: async () => page([]),
      decideProposal: async (...args) => {
        mutations.push(args);
        throw new harness.MockDeskApiError(503, 'Offline', { isNetworkError: true });
      },
    });
    const button = (label) => harness.findAll(
      (n) => n.type === 'button' && harness.textOf(n).trim() === label
    )[0];
    const reason = () => harness.findAll((n) => n.props?.['aria-label'] === 'Override Reason')[0];
    const attemptBlocked = async (expectedMutations = 1) => {
      if (check === 'button') assert.equal(button('Submit Override').props.disabled, true);
      // Invoke even a disabled control to verify the handler's own guard.
      button('Submit Override').props.onClick();
      await harness.settle();
      assert.equal(mutations.length, expectedMutations);
      assert.equal(reason().props.value, 'liquidity cut');
    };
    harness.mount({
      workspaceId: 'ws', refreshToken: 0,
      session: { role: 'maker', accessToken: 'maker-token' },
    });
    await harness.settle();
    button('Override').props.onClick();
    await harness.settle();
    reason().props.onChange({ target: { value: 'liquidity cut' } });
    await harness.settle();
    refresh = createDeferred();
    button('Refresh').props.onClick();
    await harness.settle();
    await attemptBlocked(0);
    refresh.resolve(page([proposal]));
    await harness.settle();
    button('Submit Override').props.onClick();
    await harness.settle();
    assert.equal(mutations.length, 1);
    await attemptBlocked();

    refresh = createDeferred();
    button('Refresh').props.onClick();
    await harness.settle();
    await attemptBlocked();
    refresh.reject(new harness.MockDeskApiError(503, 'Refresh failed'));
    await harness.settle();
    await attemptBlocked();

    refresh = createDeferred();
    button('Refresh').props.onClick();
    await harness.settle();
    await attemptBlocked();
    refresh.resolve(page([proposal]));
    await harness.settle();
    assert.equal(button('Submit Override').props.disabled, false);
    button('Submit Override').props.onClick();
    await harness.settle();
    assert.equal(mutations.length, 2);
    assert.deepEqual(mutations[1], mutations[0]);
    harness.unmount();
  });
}

// ---------------------------------------------------------------------------
// Phase 4 memo client
// ---------------------------------------------------------------------------
const memoRow = {
  workspace_id: 'ws', id: 'memo-1', as_of: '2026-12-11', run_id: 'run', policy_id: 'pol', revision: 1,
  status: 'draft', source_kind: 'deterministic_template', title: 'Bản tin',
  sections: [{ id: 'market_overview', title: '1. Bối cảnh', body: '- Phiên ngày 2026-12-11.' }],
  rendered_markdown: '## 1', citations: [], allowed_numbers: [], prompt_hash: 'h',
  guard_meta: { source: 'deterministic_template', guard_passed: true, repaired: false,
    rejected_numbers: [], citation_errors: [], missing_sections: [], mode_used: 'bm25' },
  maker_id: null, checker_id: null, checker_reason: null, created_at: '2026-12-11T00:00:00Z',
};

test('accepts memo pages, details and transitions', async () => {
  const api = loadClient(async (url) => {
    const u = String(url);
    if (u.includes('/memos/memo-1/submit')) return Response.json({ ...memoRow, status: 'submitted', revision: 2 });
    if (u.endsWith('/memos/memo-1')) return Response.json({ memo: memoRow, revisions: [{ id: 'r1', revision: 1 }] });
    if (u.includes('/memos/draft')) return Response.json({ workspace_id: 'ws', memo_id: 'memo-1', memo: memoRow,
      created: true, skipped: false, replayed: false, skip_reason: null });
    return Response.json({ workspace_id: 'ws', items: [memoRow], limit: 100, next_cursor: null });
  });
  assert.equal((await api.fetchMemos('ws', { asOf: '2026-12-11' })).items[0].id, 'memo-1');
  assert.equal((await api.fetchMemoDetail('ws', 'memo-1')).revisions.length, 1);
  assert.equal((await api.draftMemo('ws', {}, 'token', 'key')).memo_id, 'memo-1');
  assert.equal((await api.submitMemo('ws', 'memo-1', { expected_revision: 1 }, 'token', 'key')).status, 'submitted');
});

for (const bad of [{ ...memoRow, status: 'shipped' }, { ...memoRow, sections: 'x' }, { ...memoRow, revision: '1' }]) {
  test(`rejects malformed memo row ${JSON.stringify(Object.keys(bad).length)}-${bad.status}`, async () => {
    const api = loadClient(async () => Response.json(bad));
    await assert.rejects(api.reviewMemo('ws', 'memo-1', { action: 'approve', expected_revision: 1 }, 't', 'k'),
      /invalid|malformed/i);
  });
}

test('memo mutations send the caller Idempotency-Key', async () => {
  let seen = null;
  const api = loadClient(async (_url, init) => {
    seen = new Headers(init.headers).get('Idempotency-Key');
    return Response.json({ ...memoRow, source_kind: 'maker_edit', revision: 2 });
  });
  await api.editMemo('ws', 'memo-1', { sections: [{ id: 'market_overview', body: 'x' }], expected_revision: 1 },
    'token', 'idem-123');
  assert.equal(seen, 'idem-123');
});
