// Run without a browser or new dependencies: node --test e2e/desk-client.test.cjs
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
