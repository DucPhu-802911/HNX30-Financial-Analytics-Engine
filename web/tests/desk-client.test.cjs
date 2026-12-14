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
