export type DeskRole = 'maker' | 'checker' | 'visitor';
export type DeskFunctionCode = 'DESK' | 'CALL' | 'AUDIT' | 'MEMO' | 'MLST';
export type DeskPanelId = 'proposals' | 'calls' | 'audit' | 'memo' | 'mlst';

export type ProposalAction = 'cut_ratio' | 'remove' | 'restore' | 'no_change';
export type ProposalStatus =
  | 'proposed'
  | 'decided'
  | 'submitted'
  | 'approved'
  | 'rejected'
  | 'exported'
  | 'superseded';

export type DecisionAction = 'approve' | 'override';

export type BatchStatus =
  | 'draft'
  | 'submitted'
  | 'approved'
  | 'rejected'
  | 'invalidated'
  | 'exported';

export type PolicySourceKind = 'bootstrap' | 'approved_batch' | 'cloned_system';
export type CallStatus = 'OK' | 'MARGIN_CALL' | 'FORCE_SELL' | 'DATA_MISSING';
export type CallDataQuality = 'OK' | 'DATA_MISSING';
export type ExportPackageKind = 'approved_batch' | 'call_only';

export interface DeskActorInfo {
  user_id: string | null;
  email: string | null;
  authenticated: boolean;
}

export interface DemoLoginInfo {
  enabled: boolean;
  maker_email: string | null;
  maker_password: string | null;
  checker_email: string | null;
  checker_password: string | null;
  supabase_url: string | null;
  supabase_anon_key: string | null;
  reset_schedule: string;
}

export interface DeskSessionResponse {
  actor: DeskActorInfo;
  role: DeskRole;
  workspace_id: string;
  generation: number | null;
  current_policy_id: string | null;
  demo_login: DemoLoginInfo;
}

export interface DeskSession {
  accessToken: string | null;
  refreshToken: string | null;
  expiresAt: number | null;
  actor: DeskActorInfo;
  role: DeskRole;
  workspaceId: string;
  generation: number | null;
  currentPolicyId: string | null;
  demoLogin: DemoLoginInfo;
}

export interface DeskPage<T> {
  items: T[];
  next_cursor: string | null;
  limit: number;
  workspace_id: string;
}

export interface ProposalReason {
  code?: string;
  category?: string;
  label?: string;
  message?: string;
  detail?: string;
  text?: string;
  reason_text?: string;
  source_url?: string;
  announce_date?: string;
  effective_date?: string;
  event_date?: string;
  event_type?: string;
  feature?: string;
  contribution?: number;
  top_reasons?: Array<{ feature?: string; contribution?: number }>;
  risk_tier?: string | null;
  risk_score?: number | null;
  complete?: boolean;
  [key: string]: unknown;
}

export interface ProposalRow {
  workspace_id: string;
  id: string;
  ticker: string;
  exchange: string;
  as_of: string;
  revision: number;
  supersedes_id: string | null;
  base_policy_id: string;
  run_id: string;
  action: ProposalAction;
  current_ratio_pct: string | number;
  proposed_ratio_pct: string | number;
  p_ineligible_next: string | number | null;
  reasons: ProposalReason[];
  status: ProposalStatus;
  created_at?: string | null;
  updated_at?: string | null;
  superseded_at?: string | null;
}

export interface DecisionRow {
  workspace_id: string;
  id: string;
  proposal_id: string;
  proposal_revision: number;
  maker_id: string;
  action: DecisionAction;
  ratio_pct: string | number;
  reason: string | null;
  created_at: string;
}

export interface BatchRow {
  workspace_id: string;
  id: string;
  maker_id: string;
  base_policy_id: string;
  run_id: string;
  revision: number;
  status: BatchStatus;
  checker_id: string | null;
  checker_reason: string | null;
  created_at: string;
  updated_at?: string | null;
  submitted_at?: string | null;
  reviewed_at?: string | null;
  exported_at?: string | null;
  policy_version?: PolicyVersionRow | null;
  job_id?: string | null;
  dispatched?: boolean | null;
  dispatch_status?: string | null;
}

export interface BatchDetailItem {
  proposal_id: string;
  decision_id: string;
  decision: DecisionRow;
  proposal: ProposalRow;
}

export interface BatchDetailResponse {
  batch: BatchRow;
  items: BatchDetailItem[];
}

export interface CallRow {
  account_id: string;
  loan_vnd: number;
  market_collateral_now_vnd: number;
  approved_collateral_now_vnd: number;
  approved_collateral_stress_vnd: number;
  ltv_now: number | null;
  ltv_stress: number | null;
  market_ltv_now: number | null;
  market_ltv_stress: number | null;
  status_now: CallStatus;
  status_stress: CallStatus;
  shortfall_vnd: number;
  newly_crossing: boolean;
  zero_capacity: boolean;
  data_quality: CallDataQuality;
  missing_tickers: string[];
}

export interface CallPageResponse {
  workspace_id: string;
  status: 'ready' | 'recomputing';
  as_of: string | null;
  policy_id: string | null;
  policy_version: number | null;
  policy_source_kind: string | null;
  snapshot_id: string | null;
  book_id: string | null;
  run_id: string | null;
  data_mode: string | null;
  ltv_basis: string;
  synthetic: boolean;
  items: CallRow[];
  next_cursor: string | null;
  limit: number;
  total_rows: number;
  job_id: string | null;
  job_status: string | null;
}

export interface PolicyVersionRow {
  workspace_id: string;
  id: string;
  version: number;
  parent_id: string | null;
  batch_id: string | null;
  as_of: string;
  approved_by: string | null;
  approved_at: string;
  source_kind: PolicySourceKind;
}

export interface PolicyItemRow {
  workspace_id?: string;
  policy_id?: string;
  exchange: string;
  ticker: string;
  ratio_pct: string | number;
}

export interface PolicySnapshotResponse {
  version: PolicyVersionRow;
  items: PolicyItemRow[];
}

export interface AuditEventRow {
  workspace_id: string;
  event_id: string;
  entity_type: string;
  entity_id: string;
  action: string;
  actor_id: string;
  actor_role: string;
  before_state: Record<string, unknown> | null;
  after_state: Record<string, unknown> | null;
  reason: string | null;
  request_id: string;
  created_at: string;
}

export interface ExportManifestFile {
  filename: string;
  byte_count: number;
  sha256: string;
}

export interface ExportManifest {
  schema_version?: string;
  workspace_id?: string;
  package_kind?: string;
  batch_id?: string | null;
  policy_id?: string;
  policy_version?: number | null;
  call_snapshot_id?: string;
  historical_policy?: boolean;
  files?: ExportManifestFile[];
  [key: string]: unknown;
}

export interface ExportReceipt {
  export_id: string;
  artifact_id: string;
  workspace_id: string;
  package_kind: ExportPackageKind;
  batch_id: string | null;
  policy_id: string;
  policy_version: number | null;
  call_snapshot_id: string;
  as_of: string | null;
  schema_version: string;
  historical_policy: boolean;
  current_policy_id: string | null;
  actor_id: string;
  actor_role: string;
  idempotency_key: string;
  replayed: boolean;
  status_code: number;
  files: string[];
  manifest: ExportManifest;
  audit_event_ids: string[];
  created_at: string;
}

export function parseDecimalRatio(value: string | number | null | undefined): number {
  if (value === null || value === undefined) return 0;
  const parsed = typeof value === 'number' ? value : Number.parseFloat(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

export function formatRatioPct(value: string | number | null | undefined): string {
  const num = parseDecimalRatio(value);
  return Number.isInteger(num) ? `${num}%` : `${num.toFixed(1)}%`;
}

export function parseProbability(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null;
  const parsed = typeof value === 'number' ? value : Number.parseFloat(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export function isRegulatoryProposal(proposal: ProposalRow): boolean {
  if (!Array.isArray(proposal.reasons)) return false;
  return proposal.reasons.some((r) => {
    const code = String(r?.code ?? '').toLowerCase();
    const cat = String(r?.category ?? '').toLowerCase();
    return code.includes('regulatory') || cat === 'regulatory';
  });
}

export function formatVnd(amount: number | null | undefined): string {
  if (amount === null || amount === undefined || !Number.isFinite(amount)) return '—';
  return `VND ${Math.round(amount).toLocaleString('en-US')}`;
}

export function formatLtvExact(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  const rounded = Number(value.toFixed(8));
  const fixed2 = Number(value.toFixed(2));
  if (Math.abs(rounded - fixed2) < 1e-8) {
    return fixed2.toFixed(2);
  }
  return rounded.toFixed(8);
}

// ---------------------------------------------------------------------------
// Phase 4 daily risk memo (deterministic Vietnamese template by default)
// ---------------------------------------------------------------------------
export type MemoStatus = 'draft' | 'submitted' | 'approved' | 'rejected' | 'superseded';
export type MemoSourceKind = 'deterministic_template' | 'gemini' | 'maker_edit';
export type MemoSectionId =
  | 'market_overview'
  | 'proposals_and_decisions'
  | 'early_warning_calls'
  | 'disclosures_and_watch'
  | 'regulatory_basis';

export interface MemoSection {
  id: MemoSectionId;
  title: string;
  body: string;
}

export interface MemoCitation {
  ref: number;
  chunk_id: string;
  doc_id?: string | null;
  citation: string;
  doc_title?: string | null;
  doc_number?: string | null;
  issuer?: string | null;
  url?: string | null;
  accessed?: string | null;
  status_note?: string | null;
  text?: string | null;
  score?: number | null;
  bm25_rank?: number | null;
  vector_rank?: number | null;
}

export interface MemoGuardMeta {
  source: string;
  guard_passed: boolean;
  repaired: boolean;
  rejected_numbers: string[];
  citation_errors: string[];
  missing_sections: string[];
  mode_used: string;
}

export interface MemoRow {
  workspace_id: string;
  id: string;
  as_of: string;
  run_id: string;
  policy_id: string;
  revision: number;
  status: MemoStatus;
  source_kind: MemoSourceKind;
  title: string;
  sections: MemoSection[];
  rendered_markdown: string;
  citations: MemoCitation[];
  allowed_numbers: string[];
  guard_meta: MemoGuardMeta;
  prompt_hash: string;
  maker_id: string | null;
  checker_id: string | null;
  checker_reason: string | null;
  created_at: string;
  updated_at?: string | null;
  submitted_at?: string | null;
  reviewed_at?: string | null;
}

export interface MemoRevisionRow {
  workspace_id: string;
  id: string;
  memo_id: string;
  revision: number;
  editor_id: string;
  editor_role: DeskRole | 'system' | 'maintenance';
  source_kind: MemoSourceKind;
  sections: MemoSection[];
  rendered_markdown: string;
  citations: MemoCitation[];
  guard_meta: MemoGuardMeta;
  edit_note: string | null;
  created_at: string;
}

export interface MemoDetailResponse {
  memo: MemoRow;
  revisions: MemoRevisionRow[];
}

export interface MemoPublishResponse {
  workspace_id: string;
  memo_id: string;
  memo: MemoRow;
  created: boolean;
  skipped: boolean;
  replayed: boolean;
  skip_reason: string | null;
}
