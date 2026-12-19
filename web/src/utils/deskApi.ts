import { API_BASE_URL } from './apiEngine';
import type {
  AuditEventRow,
  BatchDetailResponse,
  BatchRow,
  CallPageResponse,
  DecisionRow,
  DeskPage,
  DeskSessionResponse,
  ExportReceipt,
  MemoDetailResponse,
  MemoPublishResponse,
  MemoRow,
  MemoSection,
  PolicySnapshotResponse,
  PolicyVersionRow,
  ProposalRow,
} from '../types/desk';

const DESK_TIMEOUT_MS = 15_000;

export class DeskApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly activeWorkspaceId: string | null;
  readonly detail: unknown;
  readonly isNetworkError: boolean;
  readonly retryAfterSeconds: number | null;

  constructor(
    status: number,
    message: string,
    opts?: {
      code?: string | null;
      activeWorkspaceId?: string | null;
      detail?: unknown;
      isNetworkError?: boolean;
      retryAfterSeconds?: number | null;
    }
  ) {
    super(message);
    this.name = 'DeskApiError';
    this.status = status;
    this.code = opts?.code ?? null;
    this.activeWorkspaceId = opts?.activeWorkspaceId ?? null;
    this.detail = opts?.detail ?? null;
    this.isNetworkError = opts?.isNetworkError ?? false;
    this.retryAfterSeconds = opts?.retryAfterSeconds ?? null;
  }
}

export function generateIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  // RFC 4122 v4 fallback for environments without crypto.randomUUID
  const bytes = new Uint8Array(16);
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function parseErrorDetail(
  status: number,
  body: unknown,
  retryAfterHeader: string | null
): DeskApiError {
  const retryAfter =
    retryAfterHeader && /^\d+$/.test(retryAfterHeader.trim())
      ? Number.parseInt(retryAfterHeader.trim(), 10)
      : null;

  if (body && typeof body === 'object' && 'detail' in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === 'string' && detail.trim()) {
      return new DeskApiError(status, detail, { detail, retryAfterSeconds: retryAfter });
    }
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      const obj = detail as {
        message?: unknown;
        code?: unknown;
        active_workspace_id?: unknown;
      };
      const message =
        typeof obj.message === 'string' && obj.message.trim()
          ? obj.message
          : `Request failed (HTTP ${status})`;
      return new DeskApiError(status, message, {
        code: typeof obj.code === 'string' ? obj.code : null,
        activeWorkspaceId:
          typeof obj.active_workspace_id === 'string' ? obj.active_workspace_id : null,
        detail,
        retryAfterSeconds: retryAfter,
      });
    }
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((item) => {
          if (item && typeof item === 'object' && 'msg' in item) {
            const loc = Array.isArray((item as { loc?: unknown[] }).loc)
              ? (item as { loc: unknown[] }).loc.join('.')
              : '';
            return loc ? `${loc}: ${String((item as { msg: unknown }).msg)}` : String((item as { msg: unknown }).msg);
          }
          return String(item);
        })
        .filter(Boolean);
      return new DeskApiError(status, msgs.join('; ') || `Validation failed (HTTP ${status})`, {
        detail,
        retryAfterSeconds: retryAfter,
      });
    }
  }

  return new DeskApiError(status, `Desk API request failed (HTTP ${status})`, {
    detail: body,
    retryAfterSeconds: retryAfter,
  });
}

function normalizeUrl(path: string): string {
  const suffix = path.startsWith('/') ? path : `/${path}`;
  return `${API_BASE_URL}${suffix}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/** Check the envelopes before callers can display a successful read or mutation. */
const MEMO_STATUSES = ['draft', 'submitted', 'approved', 'rejected', 'superseded'];
const MEMO_SOURCE_KINDS = ['deterministic_template', 'gemini', 'maker_edit'];

function isMemoRow(value: unknown): boolean {
  return (
    isRecord(value) &&
    typeof value.id === 'string' &&
    typeof value.workspace_id === 'string' &&
    typeof value.as_of === 'string' &&
    Number.isInteger(value.revision) &&
    MEMO_STATUSES.includes(String(value.status)) &&
    MEMO_SOURCE_KINDS.includes(String(value.source_kind)) &&
    Array.isArray(value.sections) &&
    value.sections.every((sec) => isRecord(sec) && typeof sec.id === 'string' && typeof sec.body === 'string') &&
    Array.isArray(value.citations) &&
    isRecord(value.guard_meta)
  );
}

function validateResponse(path: string, method: string, body: unknown): void {
  const route = path.split('?')[0];
  const upperMethod = method.toUpperCase();
  let valid = isRecord(body);
  if (isRecord(body)) {
    const hasStrings = (...keys: string[]) => keys.every((key) => typeof body[key] === 'string');
    if (route.endsWith('/session')) {
      valid = hasStrings('workspace_id') && ['visitor', 'maker', 'checker'].includes(String(body.role)) &&
        isRecord(body.actor) && typeof body.actor.authenticated === 'boolean' && isRecord(body.demo_login);
    } else if (route.endsWith('/decisions') && upperMethod === 'POST') {
      valid = hasStrings('id', 'workspace_id', 'proposal_id', 'maker_id') &&
        Number.isInteger(body.proposal_revision) && ['approve', 'override'].includes(String(body.action));
    } else if (route.endsWith('/exports') && upperMethod === 'POST') {
      valid = hasStrings('export_id', 'workspace_id', 'policy_id', 'call_snapshot_id') &&
        Array.isArray(body.files) && body.files.every((file) =>
          ['policy.csv', 'policy.json', 'calls.csv', 'calls.json', 'manifest.json'].includes(String(file))) &&
        isRecord(body.manifest) && Array.isArray(body.manifest.files) &&
        body.manifest.files.every((file) => isRecord(file) && typeof file.filename === 'string' &&
          typeof file.sha256 === 'string' && /^[a-f0-9]{64}$/.test(file.sha256) &&
          Number.isSafeInteger(file.byte_count));
    } else if (/\/batches\/[^/]+$/.test(route) && upperMethod === 'GET') {
      valid = isRecord(body.batch) && typeof body.batch.id === 'string' &&
        typeof body.batch.workspace_id === 'string' && typeof body.batch.maker_id === 'string' &&
        typeof body.batch.status === 'string' && Number.isInteger(body.batch.revision) &&
        Array.isArray(body.items) && body.items.every((item) => isRecord(item) &&
          typeof item.proposal_id === 'string' && typeof item.decision_id === 'string' &&
          isRecord(item.decision) && typeof item.decision.id === 'string' &&
          ['approve', 'override'].includes(String(item.decision.action)) &&
          isRecord(item.proposal) && typeof item.proposal.id === 'string' &&
          typeof item.proposal.ticker === 'string');
    } else if (/\/policies\/[^/]+$/.test(route) && upperMethod === 'GET') {
      valid = isRecord(body.version) && typeof body.version.id === 'string' &&
        Array.isArray(body.items) && body.items.every((item) => isRecord(item) &&
          typeof item.ticker === 'string' && typeof item.exchange === 'string');
    } else if (/\/memos\/[^/]+$/.test(route) && upperMethod === 'GET') {
      valid = isMemoRow(body.memo) && Array.isArray(body.revisions) &&
        body.revisions.every((rev) => isRecord(rev) && typeof rev.id === 'string' && Number.isInteger(rev.revision));
    } else if (route.endsWith('/memos/draft') && upperMethod === 'POST') {
      valid = hasStrings('workspace_id', 'memo_id') && isMemoRow(body.memo) && typeof body.replayed === 'boolean';
    } else if (upperMethod === 'POST' && /\/memos\/[^/]+\/(?:edit|submit|review)$/.test(route)) {
      valid = isMemoRow(body);
    } else if (route.endsWith('/calls') && upperMethod === 'GET') {
      valid = hasStrings('workspace_id') && Array.isArray(body.items) &&
        (body.status === 'recomputing' || (body.status === 'ready' &&
          hasStrings('snapshot_id', 'policy_id') && Number.isInteger(body.policy_version))) &&
        body.items.every((item) => isRecord(item) && typeof item.account_id === 'string' &&
          Number.isSafeInteger(item.shortfall_vnd) && Array.isArray(item.missing_tickers));
    } else if (
      upperMethod === 'GET' &&
      (route.endsWith('/proposals') ||
        route.endsWith('/decisions') ||
        route.endsWith('/batches') ||
        route.endsWith('/policies') ||
        route.endsWith('/audit') ||
        route.endsWith('/memos') ||
        route.endsWith('/jobs'))
    ) {
      valid = hasStrings('workspace_id') && Array.isArray(body.items) && Number.isInteger(body.limit) &&
        (body.next_cursor === null || typeof body.next_cursor === 'string') &&
        body.items.every((item) => {
          if (!isRecord(item)) return false;
          if (route.endsWith('/audit')) return typeof item.event_id === 'string';
          if (route.endsWith('/decisions')) {
            return (
              typeof item.id === 'string' &&
              typeof item.proposal_id === 'string' &&
              Number.isInteger(item.proposal_revision) &&
              ['approve', 'override'].includes(String(item.action))
            );
          }
          return typeof item.id === 'string';
        });
    } else if (upperMethod === 'POST' && /\/batches(?:\/[^/]+\/(?:submit|review))?$/.test(route)) {
      valid = hasStrings('id', 'workspace_id', 'maker_id', 'status') && Number.isInteger(body.revision);
    } else {
      valid = false;
    }
  }
  if (!valid) throw new DeskApiError(503, 'Desk API returned an invalid response.', { isNetworkError: true });
}

/**
 * Bounded JSON HTTP client for Task 4/5 `/api/desk/*` endpoints.
 *
 * - Uses `API_BASE_URL` from `apiEngine.ts`.
 * - Enforces JSON response validation and bounded timeout.
 * - Retains caller-provided `Idempotency-Key` headers verbatim across retries.
 * - Never falls back to simulated write successes when offline or unavailable.
 */
export async function deskRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers ?? undefined);
  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json');
  }
  if (typeof init?.body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (init?.signal?.aborted) cancel();
  init?.signal?.addEventListener('abort', cancel, { once: true });
  const timer = window.setTimeout(() => controller.abort(), DESK_TIMEOUT_MS);

  try {
    const res = await fetch(normalizeUrl(path), {
      ...init,
      headers,
      cache: 'no-store',
      signal: controller.signal,
    });

    const contentType = res.headers.get('content-type') ?? '';
    const isJson = contentType.toLowerCase().includes('application/json');

    let parsed: unknown = null;
    if (isJson) {
      try {
        parsed = await res.json();
      } catch {
        throw new DeskApiError(res.status || 503, 'Desk API returned malformed JSON.', {
          isNetworkError: true,
        });
      }
    }

    if (!res.ok) {
      if (isJson) {
        throw parseErrorDetail(res.status, parsed, res.headers.get('retry-after'));
      }
      throw new DeskApiError(
        res.status,
        res.status === 503
          ? 'Desk workflow service temporarily unavailable (503).'
          : `Desk API request failed (HTTP ${res.status}).`,
        { isNetworkError: res.status >= 500 }
      );
    }

    if (!isJson || parsed === null || typeof parsed !== 'object') {
      throw new DeskApiError(
        503,
        'Desk workflow API unavailable (received non-JSON response).',
        { isNetworkError: true }
      );
    }

    validateResponse(path, init?.method ?? 'GET', parsed);
    return parsed as T;
  } catch (err) {
    if (err instanceof DeskApiError) {
      throw err;
    }
    const aborted = err instanceof DOMException && err.name === 'AbortError';
    throw new DeskApiError(
      503,
      init?.signal?.aborted
        ? 'Desk API request cancelled.'
        : aborted
        ? 'Desk API request timed out. Retrying will keep your draft safely.'
        : 'Desk workflow API unreachable (offline or network error).',
      { isNetworkError: true }
    );
  } finally {
    window.clearTimeout(timer);
    init?.signal?.removeEventListener('abort', cancel);
  }
}

function buildAuthHeaders(accessToken?: string | null, idempotencyKey?: string): HeadersInit {
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (accessToken) {
    headers.Authorization = `Bearer ${accessToken}`;
  }
  if (idempotencyKey) {
    headers['Idempotency-Key'] = idempotencyKey;
  }
  return headers;
}

function buildQuery(params: Record<string, string | number | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && String(v) !== '') {
      sp.set(k, String(v));
    }
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : '';
}

export function fetchDeskSession(accessToken?: string | null): Promise<DeskSessionResponse> {
  return deskRequest<DeskSessionResponse>('/api/desk/session', {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
  });
}

export function fetchProposals(
  workspaceId: string,
  opts?: { asOf?: string; status?: string; cursor?: string | null; limit?: number },
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<DeskPage<ProposalRow>> {
  const qs = buildQuery({
    as_of: opts?.asOf,
    status: opts?.status,
    cursor: opts?.cursor,
    limit: opts?.limit ?? 100,
  });
  return deskRequest<DeskPage<ProposalRow>>(`/api/desk/workspaces/${workspaceId}/proposals${qs}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
    signal,
  });
}

export function fetchDecisions(
  workspaceId: string,
  opts?: { proposalId?: string; cursor?: string | null; limit?: number },
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<DeskPage<DecisionRow>> {
  const qs = buildQuery({
    proposal_id: opts?.proposalId,
    cursor: opts?.cursor,
    limit: opts?.limit ?? 100,
  });
  return deskRequest<DeskPage<DecisionRow>>(`/api/desk/workspaces/${workspaceId}/decisions${qs}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
    signal,
  });
}

export function fetchBatches(
  workspaceId: string,
  opts?: { cursor?: string | null; limit?: number },
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<DeskPage<BatchRow>> {
  const qs = buildQuery({
    cursor: opts?.cursor,
    limit: opts?.limit ?? 100,
  });
  return deskRequest<DeskPage<BatchRow>>(`/api/desk/workspaces/${workspaceId}/batches${qs}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
    signal,
  });
}

export function fetchBatchDetail(
  workspaceId: string,
  batchId: string,
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<BatchDetailResponse> {
  return deskRequest<BatchDetailResponse>(
    `/api/desk/workspaces/${workspaceId}/batches/${batchId}`,
    {
      method: 'GET',
      headers: buildAuthHeaders(accessToken),
      signal,
    }
  );
}

export function fetchCalls(
  workspaceId: string,
  opts?: { asOf?: string; cursor?: string | null; limit?: number },
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<CallPageResponse> {
  const qs = buildQuery({
    as_of: opts?.asOf,
    cursor: opts?.cursor,
    limit: opts?.limit ?? 100,
  });
  return deskRequest<CallPageResponse>(`/api/desk/workspaces/${workspaceId}/calls${qs}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
    signal,
  });
}

export function fetchPolicies(
  workspaceId: string,
  opts?: { cursor?: string | null; limit?: number },
  accessToken?: string | null
): Promise<DeskPage<PolicyVersionRow>> {
  const qs = buildQuery({
    cursor: opts?.cursor,
    limit: opts?.limit ?? 100,
  });
  return deskRequest<DeskPage<PolicyVersionRow>>(
    `/api/desk/workspaces/${workspaceId}/policies${qs}`,
    {
      method: 'GET',
      headers: buildAuthHeaders(accessToken),
    }
  );
}

export function fetchPolicySnapshot(
  workspaceId: string,
  policyId: string,
  accessToken?: string | null
): Promise<PolicySnapshotResponse> {
  return deskRequest<PolicySnapshotResponse>(
    `/api/desk/workspaces/${workspaceId}/policies/${policyId}`,
    {
      method: 'GET',
      headers: buildAuthHeaders(accessToken),
    }
  );
}

export function fetchAuditEvents(
  workspaceId: string,
  opts?: { cursor?: string | null; limit?: number },
  accessToken?: string | null
): Promise<DeskPage<AuditEventRow>> {
  const qs = buildQuery({
    cursor: opts?.cursor,
    limit: opts?.limit ?? 100,
  });
  return deskRequest<DeskPage<AuditEventRow>>(`/api/desk/workspaces/${workspaceId}/audit${qs}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
  });
}

export function decideProposal(
  workspaceId: string,
  proposalId: string,
  body: {
    action: 'approve' | 'override';
    ratio_pct?: number | null;
    reason?: string | null;
    expected_revision: number;
  },
  accessToken: string,
  idempotencyKey: string
): Promise<DecisionRow> {
  return deskRequest<DecisionRow>(
    `/api/desk/workspaces/${workspaceId}/proposals/${proposalId}/decisions`,
    {
      method: 'POST',
      headers: buildAuthHeaders(accessToken, idempotencyKey),
      body: JSON.stringify(body),
    }
  );
}

export function createBatch(
  workspaceId: string,
  body: { decision_ids: string[]; base_policy_id: string; run_id: string },
  accessToken: string,
  idempotencyKey: string
): Promise<BatchRow> {
  return deskRequest<BatchRow>(`/api/desk/workspaces/${workspaceId}/batches`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}

export function submitBatch(
  workspaceId: string,
  batchId: string,
  body: { expected_revision: number },
  accessToken: string,
  idempotencyKey: string
): Promise<BatchRow> {
  return deskRequest<BatchRow>(`/api/desk/workspaces/${workspaceId}/batches/${batchId}/submit`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}

export function reviewBatch(
  workspaceId: string,
  batchId: string,
  body: { action: 'approve' | 'reject'; reason?: string | null; expected_revision: number },
  accessToken: string,
  idempotencyKey: string
): Promise<BatchRow> {
  return deskRequest<BatchRow>(`/api/desk/workspaces/${workspaceId}/batches/${batchId}/review`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}

export function registerBatchExport(
  workspaceId: string,
  batchId: string,
  callSnapshotId: string,
  accessToken: string,
  idempotencyKey: string
): Promise<ExportReceipt> {
  return deskRequest<ExportReceipt>(
    `/api/desk/workspaces/${workspaceId}/batches/${batchId}/exports`,
    {
      method: 'POST',
      headers: buildAuthHeaders(accessToken, idempotencyKey),
      body: JSON.stringify({ call_snapshot_id: callSnapshotId }),
    }
  );
}

export function registerCallExport(
  workspaceId: string,
  snapshotId: string,
  accessToken: string | null,
  idempotencyKey: string
): Promise<ExportReceipt> {
  return deskRequest<ExportReceipt>(
    `/api/desk/workspaces/${workspaceId}/calls/${snapshotId}/exports`,
    {
      method: 'POST',
      headers: buildAuthHeaders(accessToken, idempotencyKey),
      body: JSON.stringify({}),
    }
  );
}

export async function downloadExportFile(
  workspaceId: string,
  exportId: string,
  filename: string,
  accessToken?: string | null
): Promise<{ filename: string; sha256Header: string | null; bytes: number }> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), DESK_TIMEOUT_MS);
  try {
    const headers: Record<string, string> = {};
    if (accessToken) {
      headers.Authorization = `Bearer ${accessToken}`;
    }
    const res = await fetch(
      normalizeUrl(
        `/api/desk/workspaces/${workspaceId}/exports/${exportId}/files/${encodeURIComponent(filename)}`
      ),
      {
        method: 'GET',
        headers,
        cache: 'no-store',
        signal: controller.signal,
      }
    );
    if (!res.ok) {
      const contentType = res.headers.get('content-type') ?? '';
      if (contentType.includes('application/json')) {
        const body = await res.json().catch(() => null);
        throw parseErrorDetail(res.status, body, res.headers.get('retry-after'));
      }
      throw new DeskApiError(res.status, `Export file download failed (HTTP ${res.status}).`);
    }

    const expectedType = filename.endsWith('.csv') ? 'text/csv' : 'application/json';
    if (!(res.headers.get('content-type') ?? '').toLowerCase().includes(expectedType)) {
      throw new DeskApiError(503, 'Invalid export response: expected a CSV or JSON file.');
    }
    const blob = await res.blob();
    const sha256Header = res.headers.get('x-export-sha256');
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    return { filename, sha256Header, bytes: blob.size };
  } catch (err) {
    if (err instanceof DeskApiError) throw err;
    const aborted = err instanceof DOMException && err.name === 'AbortError';
    throw new DeskApiError(
      503,
      aborted ? 'Export download timed out.' : 'Unable to reach export endpoint.',
      { isNetworkError: true }
    );
  } finally {
    window.clearTimeout(timer);
  }
}

// ---------------------------------------------------------------------------
// Phase 4 daily risk memo
// ---------------------------------------------------------------------------
export function fetchMemos(
  workspaceId: string,
  opts?: { asOf?: string | null; cursor?: string | null; limit?: number },
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<DeskPage<MemoRow>> {
  const qs = buildQuery({ as_of: opts?.asOf, cursor: opts?.cursor, limit: opts?.limit ?? 100 });
  return deskRequest<DeskPage<MemoRow>>(`/api/desk/workspaces/${workspaceId}/memos${qs}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
    signal,
  });
}

export function fetchMemoDetail(
  workspaceId: string,
  memoId: string,
  accessToken?: string | null,
  signal?: AbortSignal
): Promise<MemoDetailResponse> {
  return deskRequest<MemoDetailResponse>(`/api/desk/workspaces/${workspaceId}/memos/${memoId}`, {
    method: 'GET',
    headers: buildAuthHeaders(accessToken),
    signal,
  });
}

export function draftMemo(
  workspaceId: string,
  body: { as_of?: string | null; use_llm?: boolean | null },
  accessToken: string,
  idempotencyKey: string
): Promise<MemoPublishResponse> {
  return deskRequest<MemoPublishResponse>(`/api/desk/workspaces/${workspaceId}/memos/draft`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}

export function editMemo(
  workspaceId: string,
  memoId: string,
  body: { sections: Pick<MemoSection, 'id' | 'body'>[]; edit_note?: string | null; expected_revision: number },
  accessToken: string,
  idempotencyKey: string
): Promise<MemoRow> {
  return deskRequest<MemoRow>(`/api/desk/workspaces/${workspaceId}/memos/${memoId}/edit`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}

export function submitMemo(
  workspaceId: string,
  memoId: string,
  body: { expected_revision: number },
  accessToken: string,
  idempotencyKey: string
): Promise<MemoRow> {
  return deskRequest<MemoRow>(`/api/desk/workspaces/${workspaceId}/memos/${memoId}/submit`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}

export function reviewMemo(
  workspaceId: string,
  memoId: string,
  body: { action: 'approve' | 'reject'; reason?: string | null; expected_revision: number },
  accessToken: string,
  idempotencyKey: string
): Promise<MemoRow> {
  return deskRequest<MemoRow>(`/api/desk/workspaces/${workspaceId}/memos/${memoId}/review`, {
    method: 'POST',
    headers: buildAuthHeaders(accessToken, idempotencyKey),
    body: JSON.stringify(body),
  });
}
