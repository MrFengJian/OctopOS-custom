import { request, requestBlob, requestStream, requestUpload } from "../request";

export type AppPermission =
  | "participate"
  | "view"
  | "edit_data"
  | "edit_structure";

export interface AppColumn {
  name: string;
  label: string;
  type: string;
  required: boolean;
  scale?: number | null;
  default?: string | null;
  values: string[];
  pii?: string | null;
  ref_table?: string | null;
  ref_label?: string | null;
}

export interface AppSummary {
  app_id: string;
  name: string;
  description: string;
  agent_id: string;
  agent_name: string;
  /** Owner of the hosting agent; may approve external participants. */
  agent_owner_user_id?: number | null;
  owner_user_id: number;
  owner_username: string;
  permission: AppPermission;
  row_count: number;
  html_bytes: number;
  data_bytes: number;
  has_html: boolean;
  has_preview: boolean;
  /** Whether the app ships a dedicated desktop icon (assets/icon.png). */
  has_icon?: boolean;
  /** Page capabilities; absent in older payloads (legacy all-on). */
  capabilities?: string[];
  previous_html_at?: number | null;
  created_at: number;
  updated_at: number;
  /** Collaboration workspace this app belongs to (null for legacy/system apps). */
  workspace_id?: string | null;
  /** Default role for workspace members (team workspaces only). */
  workspace_default_role?: "view" | "edit_data";
}

export type AppAccessPermission =
  | "participate"
  | "view"
  | "edit_data"
  | "edit_structure";

export interface AppAccessRequest {
  request_id: string;
  app_id: string | null;
  agent_id: string;
  requester_username: string;
  app_owner_username: string | null;
  agent_owner_username: string;
  needed: AppAccessPermission;
  note: string;
  status: "pending" | "approved" | "rejected";
  created_at: number;
  resolved_at: number | null;
}

export interface AppAccessRequestInput {
  agent_id: string;
  app_id?: string | null;
  needed: AppAccessPermission;
  note?: string;
}

export type AppMemberPermission = AppAccessPermission;
export type AppMemberKind = "member" | "guest";
export type AppMemberStatus = "active" | "pending" | "removed";

export interface AppMember {
  user_id: number;
  username: string;
  display_name: string;
  kind: AppMemberKind;
  permission: AppMemberPermission;
  status: AppMemberStatus;
  joined_via: string;
  invited_by: number | null;
  created_at: number;
  last_active_at: number;
}

export interface AppInvite {
  invite_id: string;
  invite_url: string;
  audience: "guest" | "member";
  permission: AppMemberPermission;
  expires_at: number;
  max_uses: number;
  used_count: number;
  host_status: "not_required" | "pending" | "approved" | "rejected";
  revoked_at: number | null;
}

export interface AppJoinCode {
  join_code_id: string;
  code: string | null;
  audience: "guest" | "member";
  permission: AppMemberPermission;
  expires_at: number;
  max_uses: number;
  used_count: number;
  requires_approval: boolean;
  revoked_at: number | null;
}

export interface AppInvitePreview {
  app_id: string;
  app_name: string;
  audience: "guest" | "member";
  permission: AppMemberPermission;
  host_status: string;
}

export interface AppJoinCodePreview {
  app_id: string;
  app_name: string;
  audience: "guest" | "member";
  role: AppMemberPermission;
  requires_approval: boolean;
  host_approval_required: boolean;
}

export interface AppRedemption {
  app_id: string;
  user_id: number;
  role: AppMemberPermission;
  status: AppMemberStatus;
  display_name: string;
  guest_token: string | null;
  refresh_token: string | null;
  app_token: string | null;
  expires_in: number;
  guest_expires_in: number | null;
  refresh_expires_in: number | null;
}

export interface AppSessionToken {
  access_token: string;
  token_type: string;
  expires_in: number;
  scope: string;
  app_id: string;
  role: string;
}

export interface GuestTokenPair {
  guest_token: string;
  refresh_token: string;
  guest_expires_in: number;
  refresh_expires_in: number;
}

export interface GuestApp {
  app_id: string;
  name: string;
  role: AppMemberPermission;
  last_opened_at: number;
}

export interface ExternalSharingPolicy {
  allow_external_participants: boolean;
  max_guests_per_app: number;
  require_host_approval: boolean;
  can_manage: boolean;
}

export interface ExternalSharingPatch {
  allow_external_participants?: boolean;
  max_guests_per_app?: number;
  require_host_approval?: boolean;
}

export interface CreateInviteInput {
  audience: "guest" | "member";
  permission?: AppMemberPermission;
  invitee_hint?: string;
  ttl_seconds?: number;
  max_uses?: number;
}

export interface CreateJoinCodeInput {
  audience: "guest" | "member";
  permission?: AppMemberPermission;
  ttl_seconds?: number;
  max_uses?: number;
  requires_approval?: boolean;
}

export interface AppTable {
  table_key: string;
  label: string;
  row_count: number;
  data_version?: number;
  is_main: boolean;
  public_visible: boolean;
  member_visible?: boolean;
  row_scope?: "app" | "user";
  rules?: Record<string, unknown>;
  columns: AppColumn[];
  entity_type?: string | null;
  entity_mode?: "none" | "source" | "projection";
  entity_key_json?: string;
  entity_map_json?: string;
  entity_ontology_version?: number | null;
}

export interface AppTableVersion {
  table_key: string;
  data_version: number;
  row_count: number;
}

export interface AppEvent {
  event_id: string;
  event_type: string;
  source: string;
  summary: string;
  payload: Record<string, unknown>;
  created_at: number;
  acknowledged_at: number | null;
}

export interface AppTaskType {
  name: string;
  label: string;
  tier: number;
  output_fields: string[];
  supports_write: boolean;
  write_mode: "column" | "fixed" | "none";
}

export interface AppTask {
  task_id: string;
  app_id: string;
  table: string;
  row_id: string;
  task_type: string;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  result: Record<string, unknown> | null;
  error: string;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
}

export interface AppDetail extends AppSummary {
  columns: AppColumn[];
  tables: AppTable[];
  /** Same-origin media path prefixes allowed by the page CSP. */
  media_paths?: string[];
}

export interface ServiceInvokeResult {
  ok: boolean;
  op_id: string;
  status: string;
  result?: unknown;
  error_code?: string;
  error_message?: string;
  confirmation_required: boolean;
  confirmation_token?: string | null;
  expires_at?: number | null;
  args_hash?: string;
}

export interface ServiceOperationResult {
  op_id: string;
  tool: string;
  status: string;
  result?: unknown;
  error_code?: string;
  error_message?: string;
  created_at: number;
  updated_at: number;
}

export interface ServiceUploadStart {
  upload_id: string;
  max_chunk_bytes: number;
  expires_in: number;
}

export interface ServiceUploadChunk {
  upload_id: string;
  next_index: number;
  received: number;
  size: number;
}

export interface ServiceMediaToken {
  token: string;
  expires_at: number;
  url: string;
}

export interface RestoreIssue {
  severity: "error" | "warning";
  code: string;
  component: string;
  name: string;
  message: string;
  action: string;
}

export interface RestorePreflight {
  ok: boolean;
  can_restore: boolean;
  error_count: number;
  warning_count: number;
  issues: RestoreIssue[];
  summary: Record<string, number>;
}

export interface AppPublication {
  active: boolean;
  url?: string | null;
  token?: string | null;
  expires_at?: number | null;
  published_at?: number | null;
  snapshot_stale?: boolean;
  stale_reasons?: string[];
}

export type AppTemplateSource = "system" | "agent";

export interface AppTemplate {
  template: string;
  template_id: string;
  label: string;
  name: string;
  description: string;
  category: string;
  version: number;
  has_html: boolean;
  has_preview: boolean;
  source: AppTemplateSource;
  agent_id?: string | null;
  scope: "global" | "agent";
}

export interface AppInspectColumn {
  source: string;
  name_suggestion: string;
  type: string;
  non_empty_ratio: number;
  distinct: number;
  samples: string[];
  max_length: number;
  pii?: string | null;
}

export interface AppInspectSheet {
  name: string;
  rows: number;
  rows_scanned: number;
  header_row: number;
  header: string[];
  sample_rows: string[][];
  columns: AppInspectColumn[];
  warnings: string[];
}

export interface AppInspectReport {
  file: string;
  size_bytes: number;
  sheets: AppInspectSheet[];
  pii_columns: { sheet: string; column: string; kind: string }[];
}

export type QuickView = "dashboard" | "ledger" | "board";

export interface AppViewSpec {
  view: QuickView;
  title: string;
  kpis: { column: string; agg: string; label: string }[];
  charts: { type: string; x: string; y: string; agg: string; label: string }[];
  filters: string[];
  group_by: string;
  table: { columns: string[]; page_size: number };
}

export interface QuickSheetInput {
  sheet: string;
  columns: AppColumn[];
  header_row?: number;
  mapping?: Record<string, string>;
  metric_column?: string | null;
  group_column?: string | null;
  view?: QuickView;
}

export interface QuickInspectResponse {
  upload_path: string;
  sheet: string;
  report: AppInspectReport;
  suggested_view: AppViewSpec;
}

export interface QuickCreateResponse {
  app: AppDetail;
  imported: number;
  updated: number;
  skipped: number;
  errors: string[];
  warnings: string[];
  pii_columns: string[];
  blocked_pii: string[];
  failed_rows: { row: number; values: Record<string, string>; error: string }[];
}

export interface SetupPlanAudit {
  ts: number;
  actor: string | null;
  action: string;
  payload: Record<string, unknown> | null;
}

export interface SetupPlanSummary {
  plan_id: string;
  status: string;
  name: string;
  user_id: number;
  agent_id: string;
  thread_id: string | null;
  app_id: string | null;
  file: string;
  table_count: number;
  service_count: number;
  capabilities: string[] | null;
  created_at: number;
  confirmed_at: number | null;
  executed_at: number | null;
  expires_at: number | null;
  error: string;
  would_import: number;
  imported: number;
  updated: number;
  skipped: number;
  errors: string[];
}

export interface SetupPlanListResponse {
  plans: SetupPlanSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface SetupPlanService {
  name: string;
  provider: string;
  connector_instance_id?: string;
  connector_kind?: string | null;
  allowed_tools?: string[];
  allowed_url_prefixes?: string[];
  request_headers?: Record<string, string>;
  cache_ttl_seconds?: number;
  max_calls_per_minute?: number;
  enabled?: boolean;
}

export interface SetupPlanTable {
  key: string;
  label: string;
  sheet: string;
  header_row: number;
  columns: AppColumn[];
  mapping: Record<string, string>;
  upsert_key: string[];
  include_pii: boolean;
}

export interface SetupPlan {
  plan_id: string;
  status: string;
  revision: number;
  name: string;
  file: string;
  sheet: string;
  header_row: number;
  columns: AppColumn[];
  include_pii: boolean;
  tables?: SetupPlanTable[];
  services?: SetupPlanService[];
  capabilities?: string[] | null;
  allowed_capabilities?: string[];
  audit?: SetupPlanAudit[];
  created_at?: number;
  confirmed_at?: number | null;
  executed_at?: number | null;
  app_id: string | null;
  dry_run: Record<string, unknown>;
  result: Record<string, unknown>;
  error: string;
  expires_at: number | null;
  report?: AppInspectReport;
  allowed_actions: string[];
}

export interface AppFile {
  name: string;
  path: string;
  size: number | null;
}

export interface AppWorkspaceFile {
  path: string;
  name: string;
  kind: "file" | "dir";
  size: number;
  version: number;
  sha256: string;
}

export interface AppWorkspaceRead {
  path: string;
  version: number;
  content: string;
}

export interface AppEntityLabel {
  entity_id: string;
  type_key: string;
  label: string;
  pii_masked: boolean;
}

export interface AppRowMeta {
  row_id: string;
  version: number;
  source?: string;
  pii_masked?: boolean;
}

export interface AppRowsResponse {
  columns: AppColumn[];
  rows: Record<string, string>[];
  row_meta: AppRowMeta[];
  total: number;
  limit: number;
  offset: number;
  table: string;
  pii_columns: string[];
  masked_pii_rows?: string[];
  refs?: Record<string, Record<string, string>>;
}

export interface AppQueryFilterNode {
  op: string;
  column?: string | null;
  value?: unknown;
  conditions?: AppQueryFilterNode[] | null;
}

export interface AppQuerySortItem {
  column: string;
  direction?: "asc" | "desc" | string;
}

export interface AppRowsQueryOptions {
  table?: string;
  filter?: AppQueryFilterNode | Record<string, unknown> | null;
  sort?: AppQuerySortItem[];
  fields?: string[] | null;
  limit?: number;
  offset?: number;
  expandRefs?: boolean;
}

export interface AppAggregateQueryOptions {
  table?: string;
  filter?: AppQueryFilterNode | Record<string, unknown> | null;
  groupBy?: string | null;
  metric?: string | null;
  agg?: "sum" | "avg" | "count" | "min" | "max";
  limit?: number;
}

export interface AppBatchOperationResult {
  index: number;
  op: string;
  table: string;
  row_id: string;
  version: number | null;
  row: Record<string, string> | null;
}

export interface AppBatchResponse {
  batch_id: string;
  replayed: boolean;
  results: AppBatchOperationResult[];
}

export interface AppRowUpdate {
  row_id: string;
  row: Record<string, string>;
  version: number;
}

export interface AppRowHistoryEntry {
  history_id: number;
  table: string;
  row_id: string;
  version: number;
  action: "update" | "delete" | "replace" | string;
  actor: string;
  source: string;
  changed_at: number;
  before: Record<string, string> | null;
  after: Record<string, string> | null;
}

export interface AppRowHistoryResponse {
  entries: AppRowHistoryEntry[];
  limit: number;
  offset: number;
}

export interface AppAggregateGroup {
  key: string;
  value: number | null;
  value_exact?: string | null;
  count: number;
}

export interface AppAggregateResponse {
  table: string;
  group_by: string | null;
  metric: string | null;
  agg: string;
  groups: AppAggregateGroup[];
  matched_rows: number;
  truncated: boolean;
}

export interface AppAggregateOptions {
  table?: string;
  groupBy?: string;
  metric?: string;
  agg?: "sum" | "avg" | "count" | "min" | "max";
  filters?: Record<string, string>;
  limit?: number;
}

export interface AppEmitEventResponse {
  external_id: string;
  emitted: number;
  duplicates: number;
  deliveries: number;
  rate_limited: number;
  webhooks: Array<{
    webhook_id: string;
    event_id: string;
    duplicate: boolean;
    deliveries: number;
    rate_limited: number;
  }>;
}

export interface AppWebhook {
  webhook_id: string;
  name: string;
  url: string;
  event_types: string[];
  enabled: boolean;
  created_at: number;
  updated_at: number;
}

export interface AppWebhookInput {
  name: string;
  url: string;
  event_types: string[];
  enabled: boolean;
}

export interface AppWebhookCreated extends AppWebhook {
  secret: string;
}

export type AppWebhookUpdated = AppWebhook & { secret: string | null };

export interface AppIngress {
  ingress_id: string;
  name: string;
  mode: "app.inbox" | "app.import" | "app.refresh";
  event_type: string;
  mapping: Record<string, unknown>;
  max_per_minute: number;
  enabled: boolean;
  source_id: string;
  hook_url: string;
  created_at: number;
  updated_at: number;
}

export interface AppIngressInput {
  name: string;
  mode: AppIngress["mode"];
  event_type: string;
  mapping: Record<string, unknown>;
  max_per_minute: number;
  enabled: boolean;
}

export interface AppIngressCreated extends AppIngress {
  secret: string;
}

export interface AppIngressSecret {
  secret: string;
  hook_url: string;
}

export interface AppIngressTestResult {
  event_id: string;
  event_type: string;
  deliveries: number;
  rate_limited: number;
}

export interface AppShare {
  user_id: number;
  username: string;
  display_name: string;
  permission: AppAccessPermission;
}

export interface AppShareInput {
  username: string;
  permission: AppAccessPermission;
}

export interface AppAssistantCitation {
  table: string;
  row_id: string;
}

export interface AppAssistantChartSeries {
  key: string;
  label: string;
}

export interface AppAssistantChart {
  type: "bar" | "line" | "pie" | "area" | "scatter" | "stacked_bar";
  title: string;
  x: string;
  x_label?: string;
  series: AppAssistantChartSeries[];
  data: Record<string, string | number>[];
  sampled?: boolean;
  sample_size?: number;
  matched_rows?: number;
  truncated?: boolean;
}

/** One ordered thinking or tool-call step of an assistant answer. */
export interface AppAssistantProcessStep {
  kind: "thinking" | "tool";
  text?: string;
  call_id?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  result?: string;
  /** "running" only exists while the turn is streaming. */
  status?: "running" | "ok" | "error";
}

export interface AppAssistantMessage {
  role: "user" | "assistant";
  content: string;
  created_at: number;
  citations?: AppAssistantCitation[];
  charts?: AppAssistantChart[];
  process?: AppAssistantProcessStep[];
}

export interface AppGenerateResult {
  text: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
}

/** One launch of an external game hosted on its own origin. */
export interface AppGameSession {
  session_id: string;
  game_id: string;
  name: string;
  url: string;
  token: string;
  expires_at: number;
  sandbox: string;
}

export type AppAssistantEvent =
  | { type: "token"; text: string }
  | { type: "thinking"; text: string }
  | {
      type: "tool_start";
      call_id: string;
      name: string;
      arguments?: Record<string, unknown>;
    }
  | {
      type: "tool_end";
      call_id: string;
      name: string;
      result: string;
      status: "ok" | "error";
    }
  | { type: "chart"; chart: AppAssistantChart }
  | {
      type: "done";
      rounds: number;
      input_tokens: number;
      output_tokens: number;
      citations?: AppAssistantCitation[];
      charts?: AppAssistantChart[];
    }
  | { type: "error"; message: string };

/**
 * Ask the app's built-in assistant. Resolves when the SSE stream ends;
 * ``onEvent`` receives each parsed frame (token / thinking / tool / chart /
 * done / error).
 */
export async function askAppAssistant(
  appId: string,
  question: string,
  onEvent: (event: AppAssistantEvent) => void,
): Promise<void> {
  const res = await requestStream(`/apps/${encodeId(appId)}/assistant`, {
    method: "POST",
    // requestStream does not set Content-Type; without it the browser sends
    // the string body as text/plain and FastAPI rejects it as a non-object.
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question }),
  });
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      const dataLine = block
        .split("\n")
        .find((line) => line.startsWith("data: "));
      if (!dataLine) continue;
      try {
        onEvent(JSON.parse(dataLine.slice(6)) as AppAssistantEvent);
      } catch {
        /* skip malformed frame */
      }
    }
  }
}

export type AppImportMode = "append" | "replace";

export interface AppImportResult {
  table: string;
  imported: number;
  updated: number;
  skipped: number;
  errors: string[];
  warnings: string[];
  would_import: number;
  dry_run: boolean;
  pii_columns: string[];
  blocked_pii: string[];
  failed_rows: { row: number; values: Record<string, string>; error: string }[];
}

export type AppSourceKind = "workspace_file" | "external";

export interface AppSource {
  source_id: string;
  table_key: string;
  kind: AppSourceKind;
  mode: AppImportMode;
  schedule_seconds: number;
  params: Record<string, unknown>;
  mapping: Record<string, string>;
  last_run_at: number | null;
  last_status: "ok" | "error" | null;
  last_error: string | null;
  last_row_count: number | null;
  created_by: number;
  created_at: number;
  updated_at: number;
}

export interface AppSourceTool {
  name: string;
  description: string;
  read_only: boolean;
  input_schema: Record<string, unknown>;
}

export interface AppSourceInput {
  table_key: string;
  kind: AppSourceKind;
  mode: AppImportMode;
  schedule_seconds?: number;
  params: Record<string, unknown>;
  mapping?: Record<string, string>;
}

export type AppScheduleAction = "sync_source" | "snapshot_publication";

export interface AppSchedule {
  schedule_id: string;
  action: AppScheduleAction;
  target: Record<string, unknown>;
  interval_seconds: number;
  next_run_at: number;
  last_run_at: number | null;
  last_status: string;
  last_error: string;
  failure_count: number;
  enabled: boolean;
  created_at: number;
  updated_at: number;
}

export interface AppScheduleInput {
  action: AppScheduleAction;
  interval_seconds: number;
  enabled?: boolean;
  target?: Record<string, unknown>;
}

export interface AppScheduleUpdate {
  interval_seconds: number;
  enabled: boolean;
}

export interface AppBinding {
  binding_id: string;
  provider: "builtin" | "connector" | "external";
  service_id: string;
  config: Record<string, unknown>;
  enabled: boolean;
  version: number;
  builtin: boolean;
}

export interface AppBindingInput {
  provider: "builtin" | "connector" | "external";
  service_id: string;
  config?: Record<string, unknown>;
  enabled?: boolean;
}

export interface ServiceToolDeclaration {
  name: string;
  method: string;
  path: string;
  input_schema: Record<string, unknown>;
}

export interface AppServiceDeclaration {
  service_id: string;
  name: string;
  provider: "connector" | "external" | "extension";
  connector_instance_id: string;
  allowed_tools: string[];
  allowed_url_prefixes: string[];
  request_headers: Record<string, string>;
  cache_ttl_seconds: number;
  max_calls_per_minute: number;
  public_live: boolean;
  enabled: boolean;
  created_at: number;
  updated_at: number;
  mode?: "read" | "write";
  base_url?: string;
  extension_id?: string;
  token_configured?: boolean;
  read_tools?: ServiceToolDeclaration[];
  write_tools?: ServiceToolDeclaration[];
  timeout_seconds?: number;
  max_request_bytes?: number;
  max_response_bytes?: number;
  idempotency_required?: boolean;
  confirmation?: Record<string, string>;
  allow_private_network?: boolean;
}

export interface AppServiceInput {
  provider: "connector" | "external" | "extension";
  connector_instance_id: string;
  allowed_tools: string[];
  allowed_url_prefixes?: string[];
  request_headers?: Record<string, string>;
  cache_ttl_seconds?: number;
  max_calls_per_minute?: number;
  public_live?: boolean;
  enabled?: boolean;
  mode?: "read" | "write";
  base_url?: string;
  extension_id?: string;
  service_token?: string;
  read_tools?: ServiceToolDeclaration[];
  write_tools?: ServiceToolDeclaration[];
  timeout_seconds?: number;
  max_request_bytes?: number;
  max_response_bytes?: number;
  idempotency_required?: boolean;
  confirmation?: Record<string, string>;
  allow_private_network?: boolean;
}

function encodeId(appId: string): string {
  return encodeURIComponent(appId);
}

function encodeWorkspacePath(path: string): string {
  return path
    .split("/")
    .map((part) => encodeURIComponent(part))
    .join("/");
}

/** Path of the app's preview image (the SVG cover drawn by the agent). */
export function appPreviewPath(appId: string): string {
  return `/apps/${encodeId(appId)}/preview`;
}

/** Path of the app's dedicated desktop icon (assets/icon.png). */
export function appIconPath(appId: string): string {
  return `/apps/${encodeId(appId)}/assets/icon.png`;
}

/** Path of a template's preview image. */
export function templatePreviewPath(
  template: Pick<AppTemplate, "template_id" | "source">,
  agentId: string,
): string {
  return `/apps/templates/${encodeURIComponent(
    template.template_id,
  )}/preview?source=${encodeURIComponent(
    template.source,
  )}&agent_id=${encodeURIComponent(agentId)}`;
}

/** Fetch the preview image of an app as a blob (the API needs the JWT). */
export function fetchAppPreview(appId: string): Promise<Blob> {
  return requestBlob(appPreviewPath(appId));
}

/** Fetch the preview image of a template as a blob. */
export function fetchTemplatePreview(
  template: Pick<AppTemplate, "template_id" | "source">,
  agentId: string,
): Promise<Blob> {
  return requestBlob(templatePreviewPath(template, agentId));
}

export const appsApi = {
  list: () => request<{ apps: AppSummary[] }>("/apps"),

  /** MiniApps referenced anywhere in a thread, most recently mentioned first. */
  inThread: (agentId: string, threadId: string) =>
    request<{ apps: AppSummary[] }>(
      `/apps/in-thread?agent_id=${encodeURIComponent(
        agentId,
      )}&thread_id=${encodeURIComponent(threadId)}`,
    ),

  get: (appId: string) => request<AppDetail>(`/apps/${encodeId(appId)}`),

  setCapabilities: (appId: string, capabilities: string[]) =>
    request<AppDetail>(`/apps/${encodeId(appId)}/capabilities`, {
      method: "PUT",
      body: JSON.stringify({ capabilities }),
    }),

  restoreHtml: (appId: string) =>
    request<AppDetail>(`/apps/${encodeId(appId)}/restore-html`, {
      method: "POST",
    }),

  publication: (appId: string) =>
    request<AppPublication>(`/apps/${encodeId(appId)}/publication`),

  createPublication: (appId: string, ttlDays = 0) =>
    request<AppPublication>(`/apps/${encodeId(appId)}/publication`, {
      method: "POST",
      body: JSON.stringify({ ttl_days: ttlDays }),
    }),

  revokePublication: (appId: string) =>
    request<AppPublication>(`/apps/${encodeId(appId)}/publication`, {
      method: "DELETE",
    }),

  publish: (appId: string) =>
    request<AppPublication>(`/apps/${encodeId(appId)}/publication/publish`, {
      method: "POST",
    }),

  listTemplates: (
    agentId: string,
    source: "all" | "system" | "agent" = "all",
  ) =>
    request<{ templates: AppTemplate[] }>(
      `/apps/templates?agent_id=${encodeURIComponent(
        agentId,
      )}&source=${encodeURIComponent(source)}`,
    ),

  createFromTemplate: (body: {
    agent_id: string;
    template: string;
    source?: AppTemplateSource;
    name?: string;
    description?: string;
  }) =>
    request<AppDetail>("/apps/from-template", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  quickInspect: (agentId: string, file: File, sheet?: string) => {
    const form = new FormData();
    form.append("agent_id", agentId);
    form.append("file", file);
    if (sheet) form.append("sheet", sheet);
    return requestUpload<QuickInspectResponse>("/apps/quick/inspect", form);
  },

  quickCreate: (body: {
    agent_id: string;
    path: string;
    columns?: AppColumn[];
    sheets?: QuickSheetInput[];
    view?: QuickView;
    name: string;
    description?: string;
    sheet?: string;
    header_row?: number;
    mapping?: Record<string, string>;
    metric_column?: string | null;
    group_column?: string | null;
    include_pii?: boolean;
    upsert_key?: string[];
  }) =>
    request<QuickCreateResponse>("/apps/quick/create", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  getSetupPlan: (planId: string) =>
    request<SetupPlan>(`/apps/setup-plans/${encodeURIComponent(planId)}`),

  listSetupPlans: (
    params: {
      status?: string;
      agent_id?: string;
      user_id?: number;
      app_id?: string;
      thread_id?: string;
      has_error?: boolean;
      limit?: number;
      offset?: number;
    } = {},
  ) => {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== null && value !== "") {
        query.set(key, String(value));
      }
    }
    const suffix = query.toString();
    return request<SetupPlanListResponse>(
      `/apps/setup-plans${suffix ? `?${suffix}` : ""}`,
    );
  },

  confirmSetupPlan: (
    planId: string,
    body: {
      revision: number;
      name: string;
      columns?: AppColumn[];
      include_pii?: boolean;
      tables?: {
        key?: string;
        label?: string;
        sheet: string;
        header_row?: number | null;
        columns: AppColumn[];
        mapping?: Record<string, string>;
        upsert_key?: string[];
        include_pii?: boolean;
      }[];
      services?: {
        name: string;
        provider: string;
        connector_instance_id?: string;
        connector_kind?: string | null;
        allowed_tools?: string[];
        allowed_url_prefixes?: string[];
        request_headers?: Record<string, string>;
        cache_ttl_seconds?: number;
        max_calls_per_minute?: number;
        enabled?: boolean;
      }[];
      capabilities?: string[] | null;
    },
  ) =>
    request<SetupPlan>(
      `/apps/setup-plans/${encodeURIComponent(planId)}/confirm`,
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),

  executeSetupPlan: (planId: string, revision: number) =>
    request<SetupPlan>(
      `/apps/setup-plans/${encodeURIComponent(planId)}/execute`,
      {
        method: "POST",
        body: JSON.stringify({ revision }),
      },
    ),

  cancelSetupPlan: (planId: string) =>
    request<SetupPlan>(
      `/apps/setup-plans/${encodeURIComponent(planId)}/cancel`,
      { method: "POST" },
    ),

  getHtml: async (appId: string): Promise<string> => {
    const blob = await requestBlob(`/apps/${encodeId(appId)}/html`);
    return blob.text();
  },

  asset: (appId: string, name: string) =>
    requestBlob(`/apps/${encodeId(appId)}/assets/${encodeURIComponent(name)}`),

  assets: (appId: string) =>
    request<{ assets: { name: string; size: number }[] }>(
      `/apps/${encodeId(appId)}/assets`,
    ),

  /** Upload one page asset. `page=true` enforces the asset.write capability. */
  uploadAsset: (appId: string, file: File, page = true) => {
    const form = new FormData();
    form.append("file", file);
    return requestUpload<{ name: string; size: number }>(
      `/apps/${encodeId(appId)}/assets${page ? "?page=true" : ""}`,
      form,
    );
  },

  files: (appId: string) =>
    request<{ files: AppFile[] }>(`/apps/${encodeId(appId)}/files`),

  workspaceFiles: (appId: string, path = ".") =>
    request<{ files: AppWorkspaceFile[] }>(
      `/apps/${encodeId(appId)}/workspace/files?path=${encodeURIComponent(
        path,
      )}`,
    ),

  workspaceFile: (appId: string, path: string) =>
    request<AppWorkspaceRead>(
      `/apps/${encodeId(appId)}/workspace/files/${encodeWorkspacePath(path)}`,
    ),

  entityLabels: (appId: string, entityIds: string[]) =>
    request<{ labels: AppEntityLabel[] }>(
      `/apps/${encodeId(appId)}/entity-labels`,
      { method: "POST", body: JSON.stringify({ entity_ids: entityIds }) },
    ),

  entityCreate: (
    appId: string,
    body: { type_key: string; properties: Record<string, unknown> },
  ) =>
    request<Record<string, unknown>>(`/apps/${encodeId(appId)}/entities`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  entityUpdate: (
    appId: string,
    entityId: string,
    properties: Record<string, unknown>,
    expectedVersion: number,
  ) =>
    request<Record<string, unknown>>(
      `/apps/${encodeId(appId)}/entities/${encodeURIComponent(entityId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          properties,
          expected_version: expectedVersion,
        }),
      },
    ),

  tables: (appId: string) =>
    request<{ tables: AppTable[] }>(`/apps/${encodeId(appId)}/tables`),

  configureEntityBinding: (
    appId: string,
    tableKey: string,
    body: {
      entity_type?: string | null;
      entity_mode: "none" | "source" | "projection";
      key_columns: string[];
      column_map: Record<string, string>;
    },
  ) =>
    request<Record<string, unknown>>(
      `/apps/${encodeId(appId)}/tables/${encodeURIComponent(
        tableKey,
      )}/entity-binding`,
      { method: "PUT", body: JSON.stringify(body) },
    ),

  dataVersion: (appId: string) =>
    request<{ tables: AppTableVersion[] }>(
      `/apps/${encodeId(appId)}/data-version`,
    ),

  events: (appId: string, since = 0, limit = 100) =>
    request<{ events: AppEvent[]; latest_id: number }>(
      `/apps/${encodeId(appId)}/events?since=${since}&limit=${limit}`,
    ),

  ackEvents: (appId: string, eventIds: string[]) =>
    request<{ acknowledged: number }>(`/apps/${encodeId(appId)}/events/ack`, {
      method: "POST",
      body: JSON.stringify({ event_ids: eventIds }),
    }),

  callService: (
    appId: string,
    name: string,
    tool: string,
    args: Record<string, unknown>,
  ) =>
    request<{
      value: unknown;
      cached: boolean;
      expires_at: number | null;
    }>(`/apps/${encodeId(appId)}/services/${encodeURIComponent(name)}/call`, {
      method: "POST",
      body: JSON.stringify({ tool, args }),
    }),

  serviceImage: (appId: string, name: string, url: string) =>
    request<{ asset: string }>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(name)}/image`,
      {
        method: "POST",
        body: JSON.stringify({ url }),
      },
    ),

  invokeService: (
    appId: string,
    name: string,
    body: {
      tool: string;
      args: Record<string, unknown>;
      idempotency_key: string;
      confirmation_token?: string;
    },
  ) =>
    request<ServiceInvokeResult>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(name)}/invoke`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  getServiceOperation: (appId: string, name: string, opId: string) =>
    request<ServiceOperationResult>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/operations/${encodeURIComponent(opId)}`,
    ),

  resolveServiceOperation: (
    appId: string,
    name: string,
    opId: string,
    body: {
      status: "succeeded" | "failed" | "cancelled";
      result?: unknown;
      error_message?: string;
    },
  ) =>
    request<ServiceOperationResult>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/operations/${encodeURIComponent(opId)}/resolve`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  uploadServiceAsset: (
    appId: string,
    name: string,
    file: File,
    purpose: string,
  ) => {
    const form = new FormData();
    form.append("file", file);
    const query = purpose ? `?purpose=${encodeURIComponent(purpose)}` : "";
    return requestUpload<{ value: unknown }>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/upload${query}`,
      form,
    );
  },

  startServiceUpload: (
    appId: string,
    name: string,
    body: {
      filename: string;
      content_type: string;
      size: number;
      purpose: string;
    },
  ) =>
    request<ServiceUploadStart>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/upload-sessions`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  uploadServiceChunk: (
    appId: string,
    name: string,
    uploadId: string,
    index: number,
    bytes: Uint8Array,
  ) =>
    request<ServiceUploadChunk>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/upload-sessions/${encodeURIComponent(uploadId)}/chunks/${index}`,
      {
        method: "PUT",
        body: bytes as BodyInit,
        headers: { "Content-Type": "application/octet-stream" },
      },
    ),

  finishServiceUpload: (appId: string, name: string, uploadId: string) =>
    request<{ value: unknown }>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/upload-sessions/${encodeURIComponent(uploadId)}/finish`,
      { method: "POST" },
    ),

  issueServiceMediaToken: (appId: string, name: string, assetId: string) =>
    request<ServiceMediaToken>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(
        name,
      )}/media-token`,
      { method: "POST", body: JSON.stringify({ asset_id: assetId }) },
    ),

  setTableVisibility: (
    appId: string,
    tableKey: string,
    publicVisible: boolean,
  ) =>
    request<AppTable>(
      `/apps/${encodeId(appId)}/tables/${encodeURIComponent(tableKey)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ public_visible: publicVisible }),
      },
    ),

  setTableMemberVisible: (
    appId: string,
    tableKey: string,
    publicVisible: boolean,
    memberVisible: boolean,
  ) =>
    request<AppTable>(
      `/apps/${encodeId(appId)}/tables/${encodeURIComponent(tableKey)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          public_visible: publicVisible,
          member_visible: memberVisible,
        }),
      },
    ),

  rows: (
    appId: string,
    limit = 200,
    offset = 0,
    table = "main",
    filters?: Record<string, string>,
    sort?: string,
    expandRefs = false,
  ) => {
    const params = new URLSearchParams();
    params.set("limit", String(limit));
    params.set("offset", String(offset));
    params.set("table", table);
    for (const [column, value] of Object.entries(filters ?? {})) {
      params.append("filter", `${column}=${value}`);
    }
    if (sort) params.set("sort", sort);
    if (expandRefs) params.set("expand_refs", "true");
    return request<AppRowsResponse>(
      `/apps/${encodeId(appId)}/rows?${params.toString()}`,
    );
  },

  rowsQuery: (appId: string, options: AppRowsQueryOptions = {}) =>
    request<AppRowsResponse>(`/apps/${encodeId(appId)}/rows/query`, {
      method: "POST",
      body: JSON.stringify({
        table: options.table || "main",
        filter: options.filter ?? null,
        sort: options.sort ?? [],
        fields: options.fields ?? null,
        limit: options.limit ?? 200,
        offset: options.offset ?? 0,
        expand_refs: options.expandRefs === true,
      }),
    }),

  aggregateQuery: (appId: string, options: AppAggregateQueryOptions = {}) =>
    request<AppAggregateResponse>(`/apps/${encodeId(appId)}/aggregate/query`, {
      method: "POST",
      body: JSON.stringify({
        table: options.table || "main",
        filter: options.filter ?? null,
        group_by: options.groupBy ?? null,
        metric: options.metric ?? null,
        agg: options.agg || "count",
        limit: options.limit ?? 50,
      }),
    }),

  batchRows: (
    appId: string,
    operations: Array<Record<string, unknown>>,
    idempotencyKey: string,
  ) =>
    request<AppBatchResponse>(`/apps/${encodeId(appId)}/rows/batch`, {
      method: "POST",
      body: JSON.stringify({
        idempotency_key: idempotencyKey,
        operations,
      }),
    }),

  appendRow: (
    appId: string,
    row: Record<string, unknown>,
    table = "main",
    clientRequestId?: string,
  ) =>
    request<{
      row_index: number;
      row: Record<string, string>;
      table: string;
      row_id: string;
      version: number;
    }>(`/apps/${encodeId(appId)}/rows`, {
      method: "POST",
      body: JSON.stringify({
        row,
        table,
        client_request_id: clientRequestId,
      }),
    }),

  updateRow: (
    appId: string,
    rowId: string,
    row: Record<string, unknown>,
    expectedVersion?: number,
  ) =>
    request<AppRowUpdate>(
      `/apps/${encodeId(appId)}/rows/${encodeURIComponent(rowId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ row, expected_version: expectedVersion }),
      },
    ),

  deleteRow: (appId: string, rowId: string, expectedVersion?: number) =>
    request<{ deleted: string }>(
      `/apps/${encodeId(appId)}/rows/${encodeURIComponent(rowId)}` +
        (expectedVersion === undefined
          ? ""
          : `?expected_version=${expectedVersion}`),
      { method: "DELETE" },
    ),

  rowHistory: (appId: string, rowId: string, limit = 100, offset = 0) => {
    const params = new URLSearchParams({
      limit: String(limit),
      offset: String(offset),
    });
    return request<AppRowHistoryResponse>(
      `/apps/${encodeId(appId)}/rows/${encodeURIComponent(
        rowId,
      )}/history?${params.toString()}`,
    );
  },

  listWebhooks: (appId: string) =>
    request<AppWebhook[]>(`/apps/${encodeId(appId)}/webhooks`),

  createWebhook: (appId: string, input: AppWebhookInput) =>
    request<AppWebhookCreated>(`/apps/${encodeId(appId)}/webhooks`, {
      method: "POST",
      body: JSON.stringify(input),
    }),

  updateWebhook: (
    appId: string,
    webhookId: string,
    input: Partial<AppWebhookInput> & { rotate_secret?: boolean },
  ) =>
    request<AppWebhookUpdated>(
      `/apps/${encodeId(appId)}/webhooks/${encodeURIComponent(webhookId)}`,
      { method: "PATCH", body: JSON.stringify(input) },
    ),

  listIngress: (appId: string) =>
    request<AppIngress[]>(`/apps/${encodeId(appId)}/ingress`),

  createIngress: (appId: string, input: AppIngressInput) =>
    request<AppIngressCreated>(`/apps/${encodeId(appId)}/ingress`, {
      method: "POST",
      body: JSON.stringify(input),
    }),

  updateIngress: (
    appId: string,
    ingressId: string,
    input: Partial<AppIngressInput>,
  ) =>
    request<AppIngress>(
      `/apps/${encodeId(appId)}/ingress/${encodeURIComponent(ingressId)}`,
      { method: "PATCH", body: JSON.stringify(input) },
    ),

  deleteIngress: (appId: string, ingressId: string) =>
    request<{ deleted: boolean }>(
      `/apps/${encodeId(appId)}/ingress/${encodeURIComponent(ingressId)}`,
      { method: "DELETE" },
    ),

  rotateIngressSecret: (appId: string, ingressId: string) =>
    request<AppIngressSecret>(
      `/apps/${encodeId(appId)}/ingress/${encodeURIComponent(
        ingressId,
      )}/rotate-secret`,
      { method: "POST" },
    ),

  testIngress: (
    appId: string,
    ingressId: string,
    input: { event_type?: string; payload?: Record<string, unknown> } = {},
  ) =>
    request<AppIngressTestResult>(
      `/apps/${encodeId(appId)}/ingress/${encodeURIComponent(ingressId)}/test`,
      { method: "POST", body: JSON.stringify(input) },
    ),

  deleteWebhook: (appId: string, webhookId: string) =>
    request<{ deleted: boolean }>(
      `/apps/${encodeId(appId)}/webhooks/${encodeURIComponent(webhookId)}`,
      { method: "DELETE" },
    ),

  emitEvent: (
    appId: string,
    eventType: string,
    payload: Record<string, unknown> = {},
    options: { summary?: string; clientEventId?: string } = {},
  ) =>
    request<AppEmitEventResponse>(`/apps/${encodeId(appId)}/events/emit`, {
      method: "POST",
      body: JSON.stringify({
        event_type: eventType,
        payload,
        summary: options.summary || "",
        client_event_id: options.clientEventId || null,
      }),
    }),

  aggregate: (appId: string, options: AppAggregateOptions = {}) => {
    const params = new URLSearchParams({
      table: options.table || "main",
      agg: options.agg || "count",
      limit: String(options.limit ?? 50),
    });
    if (options.groupBy) params.set("group_by", options.groupBy);
    if (options.metric) params.set("metric", options.metric);
    for (const [column, value] of Object.entries(options.filters || {})) {
      params.append("filter", `${column}=${value}`);
    }
    return request<AppAggregateResponse>(
      `/apps/${encodeId(appId)}/aggregate?${params.toString()}`,
    );
  },

  exportTable: (appId: string, table = "main") =>
    requestBlob(
      `/apps/${encodeId(appId)}/export?table=${encodeURIComponent(table)}`,
    ),

  backup: (appId: string) => requestBlob(`/apps/${encodeId(appId)}/backup`),

  preflightRestore: (agentId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return requestUpload<RestorePreflight>(
      `/apps/restore/preflight?agent_id=${encodeURIComponent(agentId)}`,
      form,
    );
  },

  restore: (agentId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return requestUpload<AppDetail>(
      `/apps/restore?agent_id=${encodeURIComponent(agentId)}`,
      form,
    );
  },

  update: (
    appId: string,
    body: {
      name?: string;
      description?: string;
      workspace_default_role?: "view" | "edit_data";
    },
  ) =>
    request<AppDetail>(`/apps/${encodeId(appId)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  remove: (appId: string) =>
    request<{ deleted: string }>(`/apps/${encodeId(appId)}`, {
      method: "DELETE",
    }),

  shares: (appId: string) =>
    request<{ shares: AppShare[] }>(`/apps/${encodeId(appId)}/shares`),

  members: (appId: string) =>
    request<{ members: AppMember[] }>(`/apps/${encodeId(appId)}/members`),

  addMember: (
    appId: string,
    body: {
      username?: string;
      user_id?: number;
      permission: AppMemberPermission;
    },
  ) =>
    request<AppMember>(`/apps/${encodeId(appId)}/members`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  addGuest: (appId: string, displayName: string) =>
    request<AppMember>(`/apps/${encodeId(appId)}/guests`, {
      method: "POST",
      body: JSON.stringify({
        display_name: displayName,
        permission: "participate",
      }),
    }),

  updateMember: (
    appId: string,
    userId: number,
    body: { permission?: AppMemberPermission; status?: AppMemberStatus },
  ) =>
    request<AppMember>(`/apps/${encodeId(appId)}/members/${userId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  removeMember: (appId: string, userId: number) =>
    request<void>(`/apps/${encodeId(appId)}/members/${userId}`, {
      method: "DELETE",
    }),

  invites: (appId: string) =>
    request<{ invites: AppInvite[] }>(`/apps/${encodeId(appId)}/invites`),

  createInvite: (appId: string, body: CreateInviteInput) =>
    request<AppInvite>(`/apps/${encodeId(appId)}/invites`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  revokeInvite: (appId: string, inviteId: string) =>
    request<void>(
      `/apps/${encodeId(appId)}/invites/${encodeURIComponent(inviteId)}`,
      { method: "DELETE" },
    ),

  updateInviteHost: (
    appId: string,
    inviteId: string,
    hostStatus: "approved" | "rejected",
  ) =>
    request<AppInvite>(
      `/apps/${encodeId(appId)}/invites/${encodeURIComponent(inviteId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ host_status: hostStatus }),
      },
    ),

  joinCodes: (appId: string) =>
    request<{ join_codes: AppJoinCode[] }>(
      `/apps/${encodeId(appId)}/join-codes`,
    ),

  createJoinCode: (appId: string, body: CreateJoinCodeInput) =>
    request<AppJoinCode>(`/apps/${encodeId(appId)}/join-codes`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  revokeJoinCode: (appId: string, joinCodeId: string) =>
    request<void>(
      `/apps/${encodeId(appId)}/join-codes/${encodeURIComponent(joinCodeId)}`,
      { method: "DELETE" },
    ),

  previewInvite: (token: string) =>
    request<AppInvitePreview>("/apps/invites/preview", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),

  redeemInvite: (token: string, displayName = "") =>
    request<AppRedemption>("/apps/invites/redeem", {
      method: "POST",
      body: JSON.stringify({ token, display_name: displayName }),
    }),

  previewJoinCode: (code: string) =>
    request<AppJoinCodePreview>("/apps/join/preview", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),

  redeemJoinCode: (code: string, displayName = "") =>
    request<AppRedemption>("/apps/join/redeem", {
      method: "POST",
      body: JSON.stringify({ code, display_name: displayName }),
    }),

  appSession: (appId: string) =>
    request<AppSessionToken>(`/apps/${encodeId(appId)}/session`, {
      method: "POST",
    }),

  guestAppSession: (appId: string) =>
    request<AppSessionToken>(`/guest/apps/${encodeId(appId)}/session`, {
      method: "POST",
    }),

  createLinkCode: (appId: string) =>
    request<{ code: string; expires_at: number; ttl_seconds: number }>(
      `/apps/${encodeId(appId)}/link-code`,
      { method: "POST" },
    ),

  refreshGuestSession: (refreshToken: string) =>
    request<GuestTokenPair>("/guest/session/refresh", {
      method: "POST",
      body: JSON.stringify({ refresh_token: refreshToken }),
    }),

  revokeGuestSession: () =>
    request<void>("/guest/sessions/current", { method: "DELETE" }),

  guestApps: () => request<{ apps: GuestApp[] }>("/guest/apps"),

  leaveGuestApp: (appId: string) =>
    request<void>(`/guest/memberships/${encodeId(appId)}`, {
      method: "DELETE",
    }),

  deleteGuestAccount: () =>
    request<void>("/guest/account", { method: "DELETE" }),

  externalSharing: (agentId: string) =>
    request<ExternalSharingPolicy>(
      `/agents/${encodeURIComponent(agentId)}/external-sharing`,
    ),

  updateExternalSharing: (agentId: string, body: ExternalSharingPatch) =>
    request<ExternalSharingPolicy>(
      `/agents/${encodeURIComponent(agentId)}/external-sharing`,
      { method: "PATCH", body: JSON.stringify(body) },
    ),

  assistantHistory: (appId: string) =>
    request<{ messages: AppAssistantMessage[] }>(
      `/apps/${encodeId(appId)}/assistant/history`,
    ),

  /** One-shot text generation through the app's owning agent model. */
  generate: (appId: string, body: { prompt: string; system?: string }) =>
    request<AppGenerateResult>(`/apps/${encodeId(appId)}/generate`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  listTaskTypes: (appId: string) =>
    request<AppTaskType[]>(`/apps/${encodeId(appId)}/task-types`),

  createTask: (
    appId: string,
    body: {
      task_type: string;
      table?: string;
      row_id: string;
      input?: Record<string, unknown>;
      idempotency_key?: string;
    },
  ) =>
    request<AppTask>(`/apps/${encodeId(appId)}/tasks`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  getTask: (appId: string, taskId: string) =>
    request<AppTask>(`/apps/${encodeId(appId)}/tasks/${encodeId(taskId)}`),

  listTasks: (
    appId: string,
    options: { status?: string; limit?: number; offset?: number } = {},
  ) => {
    const params = new URLSearchParams();
    if (options.status) params.set("status", options.status);
    if (options.limit != null) params.set("limit", String(options.limit));
    if (options.offset != null) params.set("offset", String(options.offset));
    const query = params.toString();
    return request<AppTask[]>(
      `/apps/${encodeId(appId)}/tasks${query ? `?${query}` : ""}`,
    );
  },

  cancelTask: (appId: string, taskId: string) =>
    request<AppTask>(
      `/apps/${encodeId(appId)}/tasks/${encodeId(taskId)}/cancel`,
      {
        method: "POST",
      },
    ),

  /** Record a sandbox CSP violation the page reported. Fire-and-forget. */
  reportViolation: (
    appId: string,
    body: {
      kind?: "csp_violation" | "sandbox_integrity";
      directive: string;
      blockedURI: string;
      disposition?: string;
    },
  ) =>
    request<void>(`/apps/${encodeId(appId)}/security-events`, {
      method: "POST",
      body: JSON.stringify({
        kind: body.kind ?? "csp_violation",
        directive: body.directive,
        blocked_uri: body.blockedURI,
        disposition: body.disposition ?? "",
      }),
    }),

  /** Issue a short-lived, app/user-scoped session for an external game. */
  createGameSession: (appId: string, gameId: string) =>
    request<AppGameSession>(`/apps/${encodeId(appId)}/game-sessions`, {
      method: "POST",
      body: JSON.stringify({ game_id: gameId }),
    }),

  uploadImportFile: (
    appId: string,
    file: File,
  ): Promise<{ path: string; filename: string; size: number }> => {
    const form = new FormData();
    form.append("file", file);
    return requestUpload(`/apps/${encodeId(appId)}/upload`, form);
  },

  importTable: (
    appId: string,
    tableKey: string,
    body: {
      kind: "upload" | "workspace_file";
      path?: string;
      paths?: string[];
      mode: AppImportMode;
      mapping?: Record<string, string> | null;
      sheet?: string | null;
      header_row?: number | null;
      dry_run?: boolean;
      upsert_key?: string[] | null;
      include_pii?: boolean;
    },
  ) =>
    request<AppImportResult>(
      `/apps/${encodeId(appId)}/tables/${encodeURIComponent(tableKey)}/import`,
      { method: "POST", body: JSON.stringify(body) },
    ),

  setShares: (appId: string, shares: AppShareInput[]) =>
    request<{ shares: AppShare[] }>(`/apps/${encodeId(appId)}/shares`, {
      method: "PUT",
      body: JSON.stringify({ shares }),
    }),

  accessRequests: (params?: { scope?: "owner" | "mine"; app_id?: string }) => {
    const query = new URLSearchParams();
    if (params?.scope) query.set("scope", params.scope);
    if (params?.app_id) query.set("app_id", params.app_id);
    const suffix = query.toString();
    return request<{ requests: AppAccessRequest[] }>(
      `/apps/access-requests${suffix ? `?${suffix}` : ""}`,
    );
  },

  createAccessRequest: (body: AppAccessRequestInput) =>
    request<AppAccessRequest>("/apps/access-requests", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  approveAccessRequest: (requestId: string) =>
    request<AppAccessRequest>(
      `/apps/access-requests/${encodeURIComponent(requestId)}/approve`,
      { method: "POST" },
    ),

  rejectAccessRequest: (requestId: string) =>
    request<AppAccessRequest>(
      `/apps/access-requests/${encodeURIComponent(requestId)}/reject`,
      { method: "POST" },
    ),

  listBindings: (appId: string) =>
    request<{ bindings: AppBinding[] }>(`/apps/${encodeId(appId)}/bindings`),

  saveBinding: (appId: string, bindingId: string, body: AppBindingInput) =>
    request<AppBinding>(
      `/apps/${encodeId(appId)}/bindings/${encodeURIComponent(bindingId)}`,
      { method: "PUT", body: JSON.stringify(body) },
    ),

  deleteBinding: (appId: string, bindingId: string) =>
    request<{ deleted: string }>(
      `/apps/${encodeId(appId)}/bindings/${encodeURIComponent(bindingId)}`,
      { method: "DELETE" },
    ),

  listServices: (appId: string) =>
    request<{ services: AppServiceDeclaration[] }>(
      `/apps/${encodeId(appId)}/services`,
    ),

  saveService: (appId: string, name: string, body: AppServiceInput) =>
    request<AppServiceDeclaration>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(name)}`,
      { method: "PUT", body: JSON.stringify(body) },
    ),

  deleteService: (appId: string, name: string) =>
    request<{ deleted: string }>(
      `/apps/${encodeId(appId)}/services/${encodeURIComponent(name)}`,
      { method: "DELETE" },
    ),

  listSources: (appId: string) =>
    request<{ sources: AppSource[] }>(`/apps/${encodeId(appId)}/sources`),

  saveSource: (appId: string, sourceId: string, body: AppSourceInput) =>
    request<AppSource>(
      `/apps/${encodeId(appId)}/sources/${encodeURIComponent(sourceId)}`,
      { method: "PUT", body: JSON.stringify(body) },
    ),

  deleteSource: (appId: string, sourceId: string) =>
    request<void>(
      `/apps/${encodeId(appId)}/sources/${encodeURIComponent(sourceId)}`,
      { method: "DELETE" },
    ),

  runSource: (appId: string, sourceId: string) =>
    request<AppImportResult>(
      `/apps/${encodeId(appId)}/sources/${encodeURIComponent(sourceId)}/run`,
      { method: "POST" },
    ),

  listSchedules: (appId: string) =>
    request<{ schedules: AppSchedule[] }>(`/apps/${encodeId(appId)}/schedules`),

  saveSchedule: (appId: string, body: AppScheduleInput) =>
    request<AppSchedule>(`/apps/${encodeId(appId)}/schedules`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  updateSchedule: (
    appId: string,
    scheduleId: string,
    body: AppScheduleUpdate,
  ) =>
    request<AppSchedule>(
      `/apps/${encodeId(appId)}/schedules/${encodeURIComponent(scheduleId)}`,
      { method: "PATCH", body: JSON.stringify(body) },
    ),

  deleteSchedule: (appId: string, scheduleId: string) =>
    request<void>(
      `/apps/${encodeId(appId)}/schedules/${encodeURIComponent(scheduleId)}`,
      {
        method: "DELETE",
      },
    ),

  sourceTools: (appId: string, instanceId: string) =>
    request<{ tools: AppSourceTool[] }>(
      `/apps/${encodeId(appId)}/source-tools?instance_id=${encodeURIComponent(
        instanceId,
      )}`,
    ),
};
