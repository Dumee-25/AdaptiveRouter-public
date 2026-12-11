/**
 * Generated from the Tenax Control API OpenAPI baseline (version 0.3.0).
 * Do not edit: run `npm run generate:api` (or `uv run scripts/tasks.py openapi`).
 */

export interface AliasList {
  data: Array<AliasOut>;
}

export interface AliasOut {
  alias: string;
  deployments: Array<AliasTargetOut>;
  status: string;
}

export interface AliasSet {
  deployments: Array<AliasTarget>;
  status?: string;
}

export interface AliasTarget {
  deployment_id: string;
  priority?: number;
}

export interface AliasTargetOut {
  approval_status: string;
  deployment_id: string;
  deployment_name: string;
  priority: number;
}

export interface AuditEventList {
  data: Array<AuditEventOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface AuditEventOut {
  actor: string;
  actor_label: string | null;
  event: string;
  id: string;
  metadata: Record<string, unknown>;
  occurred_at: string;
  project_id: string | null;
  project_name: string | null;
  subject: string;
}

export interface BudgetCreate {
  alert_threshold_percent?: number;
  limit_mode?: "hard" | "soft";
  limit_usd: number | string;
  period: "daily" | "monthly";
}

export interface BudgetList {
  data: Array<BudgetOut>;
}

export interface BudgetOut {
  alert_threshold_percent: number;
  created_at: string;
  currency: "USD";
  current: PeriodStatus;
  id: string;
  limit_mode: "hard" | "soft";
  limit_usd: string;
  period: "daily" | "monthly";
  project_id: string;
  updated_at: string;
}

export interface BudgetUpdate {
  alert_threshold_percent?: number | null;
  limit_mode?: "hard" | "soft" | null;
  limit_usd?: number | string | null;
}

/** What the deployment is declared to support. Anything omitted is unsupported. */
export interface CapabilitiesBody {
  chat?: boolean;
  developer_role?: boolean;
  stream_usage?: boolean;
  streaming?: boolean;
  system_messages?: boolean;
}

export interface CredentialRotate {
  secret: string;
}

export interface DefaultPolicyBody {
  policy: string;
}

export interface DeploymentCreate {
  capabilities: CapabilitiesBody;
  context_window?: number | null;
  enabled?: boolean;
  latency_prior?: LatencyPriorBody | null;
  max_concurrency?: number | null;
  max_output_tokens?: number | null;
  model_id: string;
  name: string;
  organization_id: string;
  provider_account_id: string;
  rate_card?: RateCardBody | null;
  rate_limit_rpm?: number | null;
  region?: string | null;
  region_verified?: boolean;
  reliability_prior?: number | null;
  timeouts?: TimeoutsBody | null;
}

export interface DeploymentList {
  data: Array<DeploymentOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface DeploymentOut {
  capabilities: Record<string, boolean>;
  capability_version: number;
  context_window: number | null;
  created_at: string;
  enabled: boolean;
  id: string;
  last_health: HealthOut | null;
  latency_prior: Record<string, unknown> | null;
  max_concurrency: number | null;
  max_output_tokens: number | null;
  model_id: string;
  name: string;
  organization_id: string;
  provider_account_id: string;
  provider_name: string;
  rate_card: RateCardOut | null;
  rate_limit_rpm: number | null;
  region: string | null;
  region_verified: boolean;
  reliability_prior: number | null;
  timeouts: TimeoutsBody;
  updated_at: string;
  vendor: string;
}

/** Every field optional; ``null`` clears the optional ones. */
export interface DeploymentUpdate {
  capabilities?: CapabilitiesBody | null;
  context_window?: number | null;
  enabled?: boolean | null;
  latency_prior?: LatencyPriorBody | null;
  max_concurrency?: number | null;
  max_output_tokens?: number | null;
  model_id?: string | null;
  rate_card?: RateCardBody | null;
  rate_limit_rpm?: number | null;
  region?: string | null;
  region_verified?: boolean | null;
  reliability_prior?: number | null;
  timeouts?: TimeoutsBody | null;
}

export interface ErrorBody {
  code: ErrorCode;
  message: string;
  request_id: string;
  retryable: boolean;
}

export type ErrorCode = "UNAUTHORIZED" | "FORBIDDEN" | "NOT_FOUND" | "INVALID_REQUEST" | "CONFLICT" | "RATE_LIMITED" | "UNAVAILABLE" | "INTERNAL_ERROR";

export interface ErrorResponse {
  error: ErrorBody;
}

export interface HealthHistory {
  deployment_id: string;
  samples: Array<HealthOut>;
}

export interface HealthOut {
  checked_at: string;
  error_code: string | null;
  latency_ms: number | null;
  status: "ok" | "failed";
}

export interface IssueOut {
  code: string;
  message: string;
  path: string;
}

export interface KeyCreate {
  expires_at?: string | null;
  name: string;
  scopes?: Array<"inference">;
}

export interface KeyCreated {
  created_at: string;
  expires_at: string | null;
  id: string;
  key_prefix: string;
  last_used_at: string | null;
  limits: KeyLimits;
  name: string;
  revoked_at: string | null;
  scopes: Array<string>;
  secret: string;
  status: "active" | "expired" | "revoked";
}

/** ``null`` means no limit of that kind. */
export interface KeyLimits {
  max_concurrent_requests?: number | null;
  rate_limit_rpm?: number | null;
  rate_limit_tpm?: number | null;
}

export interface KeyList {
  data: Array<KeyOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface KeyOut {
  created_at: string;
  expires_at: string | null;
  id: string;
  key_prefix: string;
  last_used_at: string | null;
  limits: KeyLimits;
  name: string;
  revoked_at: string | null;
  scopes: Array<string>;
  status: "active" | "expired" | "revoked";
}

export interface KeyRotate {
  grace_seconds?: number;
}

/** predicted duration = ttfb_ms + ms_per_output_token x output tokens. */
export interface LatencyPriorBody {
  ms_per_output_token: number | string;
  source?: "admin_declared" | "integration_test";
  ttfb_ms: number;
  verified?: boolean;
}

export interface LiveResponse {
  service: "control-api";
  status: "ok";
}

export interface LoginRequest {
  email: string;
  password: string;
}

export interface MeOut {
  csrf_token: string;
  memberships: Array<MembershipOut>;
  user: UserOut;
}

export interface MemberAdd {
  email: string;
  role: Role;
}

export interface MemberList {
  data: Array<MemberOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface MemberOut {
  display_name: string | null;
  email: string;
  joined_at: string;
  role: Role;
  user_id: string;
}

export interface MemberUpdate {
  role: Role;
}

export interface MembershipOut {
  organization_id: string;
  organization_name: string;
  permissions: Array<string>;
  role: string;
}

export interface OrganizationCreate {
  name: string;
}

export interface OrganizationList {
  data: Array<OrganizationOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface OrganizationOut {
  created_at: string;
  id: string;
  name: string;
  role: string;
  status: string;
}

export interface PeriodStatus {
  alert_reached: boolean;
  exhausted: boolean;
  period_start: string;
  remaining_usd: string;
  reserved_usd: string;
  resets_at: string;
  spent_usd: string;
  uncertain_usd: string;
  used_percent: string;
}

/** A policy document (SPEC.md section 9.2), exactly as it would be published. */
export interface PolicyBody {
  document: Record<string, unknown>;
}

export interface PolicyList {
  data: Array<PolicyOut>;
  default_policy: string | null;
  shadow: ShadowOut | null;
}

export interface PolicyOut {
  active_version: number | null;
  created_at: string;
  default: boolean;
  latest_version: number;
  name: string;
  versions: Array<VersionOut>;
}

export interface ProjectCreate {
  environment?: "development" | "staging" | "production";
  name: string;
  organization_id: string;
  task_classes?: Array<string>;
}

export interface ProjectList {
  data: Array<ProjectOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface ProjectOut {
  created_at: string;
  default_policy_id: string | null;
  environment: string;
  id: string;
  name: string;
  organization_id: string;
  task_classes: Array<string>;
}

export interface ProviderCreate {
  base_url: string;
  name: string;
  organization_id: string;
  provider_type?: "openai_compatible" | "anthropic";
  secret?: string | null;
  vendor: string;
}

export interface ProviderList {
  data: Array<ProviderOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface ProviderOut {
  base_url: string;
  created_at: string;
  credential_hint: string | null;
  credential_key_id: string | null;
  credential_rotated_at: string | null;
  has_credential: boolean;
  id: string;
  last_error: string | null;
  last_verified_at: string | null;
  name: string;
  organization_id: string;
  provider_type: string;
  status: "pending" | "active" | "failed" | "disabled";
  vendor: string;
}

export interface ProviderUpdate {
  name?: string | null;
  status?: "disabled" | "pending" | null;
}

export interface PublishedOut {
  created: boolean;
  document_hash: string;
  name: string;
  version: number;
  warnings: Array<IssueOut>;
}

export interface RateCardBody {
  currency?: "USD";
  input_per_million: number | string;
  output_per_million: number | string;
  source?: "provider_list_price" | "admin_declared";
  verified?: boolean;
}

export interface RateCardOut {
  currency: string;
  input_per_million: string;
  output_per_million: string;
  source: string;
  valid_from: string;
  verified: boolean;
}

export interface ReadyResponse {
  checks: Record<string, "ok" | "failed" | "pending">;
  service: "control-api";
  status: "ok" | "unavailable";
}

export type Role = "owner" | "admin" | "engineer" | "analyst" | "viewer";

export interface SessionOut {
  csrf_token: string;
  expires_at: string;
  user: UserOut;
}

export interface ShadowBody {
  policy: string;
  version: number;
}

export interface ShadowOut {
  policy: string;
  version: number;
}

export interface SignupRequest {
  display_name?: string | null;
  email: string;
  password: string;
}

/** Per-deployment overrides; omitted ones use the gateway's defaults. */
export interface TimeoutsBody {
  connect_seconds?: number | null;
  first_byte_seconds?: number | null;
  request_deadline_seconds?: number | null;
  stream_idle_seconds?: number | null;
}

export interface UserOut {
  display_name: string | null;
  email: string;
  id: string;
}

export interface ValidationOut {
  errors: Array<IssueOut>;
  ok: boolean;
  warnings: Array<IssueOut>;
}

export interface VerificationOut {
  checked_at: string;
  error_code: string | null;
  latency_ms: number | null;
  ok: boolean;
  status: "pending" | "active" | "failed" | "disabled";
}

export interface VersionDetail {
  active: boolean;
  document: Record<string, unknown>;
  document_hash: string;
  published_at: string;
  published_by: string;
  shadow: boolean;
  version: number;
}

export interface VersionOut {
  active: boolean;
  document_hash: string;
  published_at: string;
  published_by: string;
  shadow: boolean;
  version: number;
}
