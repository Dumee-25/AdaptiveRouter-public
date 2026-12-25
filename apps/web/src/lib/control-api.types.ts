/**
 * Generated from the Tenax Control API OpenAPI baseline (version 0.5.0).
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

/** One arm's finished requests in the current stage. */
export interface ArmReport {
  cancelled: number;
  costed: number;
  failed: number;
  failure_rate: number | null;
  failure_rate_interval: RateInterval;
  failures_by_code: Record<string, number>;
  finished: number;
  in_progress: number;
  latency_p50_ms: number | null;
  latency_p95_ms: number | null;
  latency_samples: number;
  mean_cost_usd: string | null;
  succeeded: number;
  uncertain_costs: number;
}

export interface AttemptCounts {
  failed_by_error: Array<CodeCount>;
  fallbacks: number;
  initial: number;
  requests_with_fallback: number;
  requests_with_retry: number;
  retries: number;
  sent: number;
  skipped: number;
  skipped_by_reason: Array<CodeCount>;
}

export interface AttemptList {
  data: Array<AttemptOut>;
  request_id: string;
}

export interface AttemptOut {
  alias: string;
  cost: CostOut | null;
  deployment: DeploymentRef | null;
  duration_ms: number | null;
  ended_at: string | null;
  error_type: string | null;
  first_byte_ms: number | null;
  kind: "initial" | "retry" | "fallback";
  offset_ms: number;
  ordinal: number;
  outcome: "succeeded" | "failed" | "interrupted" | "cancelled" | "skipped";
  provider: string;
  response_status: number | null;
  started_at: string;
  usage: UsageOut | null;
  usage_status: "reported" | "uncertain" | "none";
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

export interface BaselineRef {
  alias?: string | null;
  strategy: "cheapest" | "fastest" | "priority" | "fixed";
}

export interface BenchmarkCreate {
  baselines?: Array<BaselineRef>;
  confirm_billable?: boolean;
  kind: "simulated" | "replayed" | "live";
  max_spend_usd?: number | string | null;
  name: string;
  policies: Array<PolicyChoice>;
  repetitions?: number;
  seed?: number | null;
  window?: Window | null;
  workload?: WorkloadRef | null;
}

export interface BenchmarkDetail {
  created_at: string;
  decisions_digest: string | null;
  error_code: string | null;
  finished_at: string | null;
  id: string;
  kind: "simulated" | "replayed" | "live";
  label: string;
  max_spend_usd: string | null;
  name: string;
  policies: Array<ComparedOut>;
  project_id: string;
  repetitions: number;
  report: Record<string, unknown> | null;
  requested_by: string | null;
  rerun_of: string | null;
  results_digest: string | null;
  sample_size: number;
  seed: number;
  snapshot_captured_at: string;
  snapshot_digest: string;
  spent_uncertain: boolean;
  spent_usd: string;
  started_at: string | null;
  status: "queued" | "running" | "succeeded" | "failed";
  window: Record<string, string> | null;
  workload: Record<string, unknown> | null;
}

export interface BenchmarkList {
  data: Array<BenchmarkOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface BenchmarkOut {
  created_at: string;
  decisions_digest: string | null;
  error_code: string | null;
  finished_at: string | null;
  id: string;
  kind: "simulated" | "replayed" | "live";
  label: string;
  max_spend_usd: string | null;
  name: string;
  policies: Array<ComparedOut>;
  project_id: string;
  repetitions: number;
  requested_by: string | null;
  rerun_of: string | null;
  results_digest: string | null;
  sample_size: number;
  seed: number;
  snapshot_captured_at: string;
  snapshot_digest: string;
  spent_uncertain: boolean;
  spent_usd: string;
  started_at: string | null;
  status: "queued" | "running" | "succeeded" | "failed";
  window: Record<string, string> | null;
  workload: Record<string, unknown> | null;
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

/** What routing believed of the deployments it chose, against what then happened. */
export interface CalibrationReport {
  caveats: Array<string>;
  confidence: number;
  deployments: Array<DeploymentCalibration>;
  project: ProjectRef;
  provenance?: "measured";
  requests: number;
  sample_limit: number;
  truncated: boolean;
  window: InsightsWindow;
}

export interface CanaryCreate {
  candidate_version: number;
  guardrails?: Guardrails;
  percent: number;
}

export interface CanaryDetail {
  baseline_version: number;
  candidate_served: boolean;
  candidate_version: number;
  checked_at: string | null;
  comparison: Comparison | null;
  created_at: string;
  end_reason: string | null;
  ended_at: string | null;
  guardrails: GuardrailsOut;
  id: string;
  percent: number;
  policy: string;
  stage_started_at: string;
  status: string;
}

export interface CanaryList {
  data: Array<CanaryOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface CanaryOut {
  baseline_version: number;
  candidate_served: boolean;
  candidate_version: number;
  checked_at: string | null;
  created_at: string;
  end_reason: string | null;
  ended_at: string | null;
  guardrails: GuardrailsOut;
  id: string;
  percent: number;
  policy: string;
  stage_started_at: string;
  status: string;
}

export interface CanaryPercent {
  percent: number;
}

export interface CanaryPromote {
  accept_insufficient_evidence?: boolean;
}

/** The canary a request was part of, and which version of the policy served it. */
export interface CanaryRef {
  arm: "baseline" | "candidate";
  id: string;
}

export interface CandidateOut {
  contributions?: Record<string, number> | null;
  deployment: string;
  eligible: boolean;
  estimated_cost_usd?: string | null;
  output_tokens?: TokenEstimateOut | null;
  predicted_latency_ms?: number | null;
  price?: PriceOut | null;
  provider?: string | null;
  quality?: QualityOut | null;
  reasons?: Array<string>;
  reliability?: number | null;
  reservation_cost_usd?: string | null;
  reservation_output_tokens?: TokenEstimateOut | null;
  score?: number | null;
  utilities?: Record<string, number> | null;
  warnings?: Array<string>;
}

/** What the deployment is declared to support. Anything omitted is unsupported. */
export interface CapabilitiesBody {
  chat?: boolean;
  developer_role?: boolean;
  stream_usage?: boolean;
  streaming?: boolean;
  system_messages?: boolean;
}

export interface CodeCount {
  code: string;
  count: number;
}

export interface ComparedOut {
  derived_from: string | null;
  document_hash: string;
  key: string;
  kind: "published" | "baseline";
  label: string;
  name: string;
  policy_version_id: string | null;
  version: number | null;
}

/** The two arms, what differs and what the guardrails say of it. */
export interface Comparison {
  baseline: ArmReport;
  breaches: Array<"FAILURE_RATE" | "LATENCY_P95" | "MEAN_COST">;
  candidate: ArmReport;
  confidence: number;
  evaluated_at: string;
  failure_rate_difference: number | null;
  failure_rate_difference_interval: RateInterval | null;
  latency_limit_ms: number | null;
  mean_cost_ratio: number | null;
  slower_than_limit_interval: RateInterval | null;
  slower_than_limit_share: number | null;
  stage_started_at: string;
  state: "collecting" | "within_guardrails" | "breached";
}

export interface CostCalibration {
  calculated_usd: string;
  estimated_usd: string;
  pairs: number;
  ratio: string | null;
}

export interface CostOut {
  amount_usd: string;
  currency?: "USD";
  rate_card: RateCardRef | null;
  source: string;
  uncertain: boolean;
}

export interface CredentialRotate {
  secret: string;
}

/** How many application requests have their routing decision recorded. A decision is written with its request (ADR 0034); requests from before that could lose theirs under load. Counts application requests (origin ``api``) in the window that started more than ``settle_seconds`` ago, and how many of them have a recorded decision. Tenax Lab's calls are not counted: a Lab run keeps its decisions with the run, and a playground call names its deployment and has none. */
export interface DecisionCoverage {
  missing: number;
  recorded: number;
  requests: number;
  settle_seconds: number;
}

export interface DecisionOut {
  budget_remaining_usd: string | null;
  candidates: Array<CandidateOut>;
  evaluation_ms: string;
  input_tokens: TokenEstimateOut | null;
  margin: MarginOut | null;
  policy: PolicyRef | null;
  quality_weight_disabled: boolean;
  ranking: Array<string>;
  recorded_at: string;
  route_id: string;
  schema_version: number;
  selected_alias: string | null;
  selected_deployment: DeploymentRef | null;
  selected_score: number | null;
  selection_reason: string;
  strategy: string;
  task_class: string;
}

export interface DecisionView {
  decision: DecisionOut | null;
  recorded: boolean;
  request_id: string;
  shadow: ShadowDecisionOut | null;
}

export interface DefaultPolicyBody {
  policy: string;
}

export interface DeploymentCalibration {
  alias: string;
  cost: CostCalibration | null;
  deployment: DeploymentRef | null;
  latency: LatencyCalibration;
  reliability: ReliabilityCalibration;
  requests: number;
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

export interface DeploymentRef {
  id: string;
  model_id: string | null;
  name: string | null;
}

/** Every attempt made to one deployment through one alias. */
export interface DeploymentReliability {
  alias: string;
  cancelled: number;
  deployment: DeploymentRef | null;
  duration: LatencyStat;
  errors: Array<CodeCount>;
  failed: number;
  first_byte: LatencyStat;
  interrupted: number;
  provider: string;
  sent: number;
  skipped: number;
  skips: Array<CodeCount>;
  succeeded: number;
  success_rate_percent: string | null;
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

export interface EstimateSide {
  estimated_cost_usd: string | null;
  predicted_latency_p50_ms: number | null;
  predicted_latency_p95_ms: number | null;
}

/** Router estimates for both routes of the same requests, as of decision time. Not measured savings: the shadow route was never executed and its output quality was not observed (SPEC.md 7.10). */
export interface EstimatedDifference {
  cost_difference_percent: string | null;
  cost_difference_usd: string | null;
  cost_pairs: number;
  latency_pairs: number;
  methodology: string;
  provenance?: "estimated";
  sample_limit: number;
  sampled: boolean;
  served: EstimateSide;
  shadow: EstimateSide;
}

export interface EvaluationRunCreate {
  confirm_billable?: boolean;
  deployment_ids: Array<string>;
  max_spend_usd: number | string;
}

export interface EvaluationRunList {
  data: Array<EvaluationRunOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface EvaluationRunOut {
  created_at: string;
  error_code: string | null;
  evaluation_set_id: string;
  finished_at: string | null;
  id: string;
  label: "live measured";
  max_spend_usd: string;
  project_id: string;
  requested_by: string | null;
  set_version: number;
  spent_uncertain: boolean;
  spent_usd: string;
  started_at: string | null;
  status: "queued" | "running" | "succeeded" | "failed";
  summary: Array<Record<string, unknown>> | null;
  targets: Array<Record<string, unknown>>;
}

export interface EvaluationSetCreate {
  instructions?: string | null;
  items: Array<ItemIn>;
  max_output_tokens?: number | null;
  min_samples?: number | null;
  name: string;
  pass_bar?: number | string | null;
  scoring_method: "exact_match" | "field_match" | "schema_validity";
  synthetic: boolean;
  task_class: string;
}

export interface EvaluationSetDetail {
  content_digest: string | null;
  created_at: string;
  id: string;
  item_count: number;
  items_available: boolean;
  items_purged_at: string | null;
  max_output_tokens: number;
  min_samples: number | null;
  name: string;
  pass_bar: string | null;
  project_id: string;
  results: Array<QualityResultOut>;
  scoring_method: string;
  synthetic: boolean;
  task_class: string;
  updated_at: string | null;
  version: number;
}

export interface EvaluationSetList {
  data: Array<EvaluationSetOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface EvaluationSetOut {
  content_digest: string | null;
  created_at: string;
  id: string;
  item_count: number;
  items_available: boolean;
  items_purged_at: string | null;
  max_output_tokens: number;
  min_samples: number | null;
  name: string;
  pass_bar: string | null;
  project_id: string;
  scoring_method: string;
  synthetic: boolean;
  task_class: string;
  updated_at: string | null;
  version: number;
}

export interface FlipConditionOut {
  achievable: boolean;
  objective: string;
  reason?: string | null;
  runner_up_needs?: Record<string, unknown> | null;
}

/** When a canary is rolled back. Every limit compares the candidate with the baseline. */
export interface Guardrails {
  max_failure_rate_increase?: number | string;
  max_latency_p95_ratio?: number | string | null;
  max_mean_cost_ratio?: number | string | null;
  min_samples?: number;
}

/** The limits as stored: decimals as text, like every amount this API returns. */
export interface GuardrailsOut {
  max_failure_rate_increase: string;
  max_latency_p95_ratio: string | null;
  max_mean_cost_ratio: string | null;
  min_samples: number;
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

/** A condition read from the records. Fixed codes; no threshold is invented here. */
export interface InsightsAlert {
  code: "BUDGET_EXHAUSTED" | "BUDGET_ALERT" | "UNCERTAIN_SPEND" | "RESERVATIONS_EXPIRED" | "CIRCUIT_OPEN_SKIPS" | "DECISIONS_NOT_RECORDED" | "REQUESTS_STUCK";
  count?: number | null;
  message: string;
  project?: ProjectRef | null;
  severity: "critical" | "warning" | "info";
}

/** ``[since, until)`` in UTC, and which timestamp places a record in it. */
export interface InsightsWindow {
  basis: "request_started_at" | "shadow_decision_created_at" | "live_shadow_created_at";
  since: string;
  until: string;
}

export interface IssueOut {
  code: string;
  message: string;
  path: string;
}

export interface ItemIn {
  expected: unknown;
  input: string;
}

export interface ItemsIn {
  instructions?: string | null;
  items: Array<ItemIn>;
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

export interface KeyRef {
  id: string;
  name: string | null;
  prefix: string | null;
}

export interface KeyRotate {
  grace_seconds?: number;
}

export interface LatencyCalibration {
  consistent: boolean | null;
  median_difference_interval: RateInterval | null;
  median_difference_ms: number | null;
  observed_median_ms: number | null;
  pairs: number;
  predicted_median_ms: number | null;
}

export interface LatencyPoint {
  bucket_start: string;
  by_status: Record<string, number>;
  request_duration: LatencyStat;
  requests: number;
  upstream_first_byte: LatencyStat;
  with_fallback: number;
}

/** predicted duration = ttfb_ms + ms_per_output_token x output tokens. */
export interface LatencyPriorBody {
  ms_per_output_token: number | string;
  source?: "admin_declared" | "integration_test";
  ttfb_ms: number;
  verified?: boolean;
}

export interface LatencyReport {
  bucket: "hour" | "day";
  deployments: Array<DeploymentReliability>;
  project_id: string | null;
  request_outcomes: Array<RequestOutcome>;
  series: Array<LatencyPoint>;
  window: InsightsWindow;
}

/** Exact nearest-rank percentiles over every sample, in milliseconds. */
export interface LatencyStat {
  p50_ms: number | null;
  p95_ms: number | null;
  provenance?: "measured";
  samples: number;
}

export interface LiveResponse {
  service: "control-api";
  status: "ok";
}

/** Whether the two answers were the same text. Agreement, never quality. */
export interface LiveShadowAnswers {
  agreement: number | null;
  agreement_interval: RateInterval | null;
  compared: number;
  matched: number;
}

export interface LiveShadowApproval {
  approved_at: string;
  approved_by: string;
  daily_limit_usd: string;
  expired: boolean;
  expires_at: string;
  policy: PolicyRef;
  sample_percent: number;
}

export interface LiveShadowApprove {
  confirm_billable?: boolean;
  confirm_content_sharing?: boolean;
  daily_limit_usd: number | string;
  expires_in_days: number;
  sample_percent: number;
}

export interface LiveShadowCost {
  difference_usd: string;
  pairs: number;
  served_usd: string;
  shadow_usd: string;
  spent_usd: string;
  uncertain_pairs: number;
}

/** Both routes of the same requests: which failed. Differences are shadow minus served. */
export interface LiveShadowFailures {
  only_served_failed: number;
  only_shadow_failed: number;
  p_value: number | null;
  pairs: number;
  rate_difference: number | null;
  rate_difference_interval: RateInterval | null;
  served_failed: number;
  shadow_codes: Array<CodeCount>;
  shadow_failed: number;
}

/** From dispatch to the response, or to a stream's first chunk, on both sides. */
export interface LiveShadowLatency {
  median_difference_interval: RateInterval | null;
  median_difference_ms: number | null;
  pairs: number;
  served_median_ms: number | null;
  shadow_median_ms: number | null;
}

/** Measured on both sides: sampled requests whose shadow choice was also called. */
export interface LiveShadowReport {
  answers: LiveShadowAnswers;
  called: number;
  caveats: Array<string>;
  confidence: number;
  cost: LiveShadowCost | null;
  failures: LiveShadowFailures;
  latency: LiveShadowLatency;
  project: ProjectRef;
  provenance?: "measured";
  routes: Array<LiveShadowRoute>;
  sample_limit: number;
  sampled: number;
  shadow_policy: PolicyRef | null;
  skipped: Array<CodeCount>;
  truncated: boolean;
  window: InsightsWindow;
}

export interface LiveShadowRoute {
  pairs: number;
  served_alias: string | null;
  shadow_alias: string | null;
  shadow_failed: number;
}

export interface LiveShadowState {
  approval: LiveShadowApproval | null;
  calls_today: number;
  shadow_policy: PolicyRef | null;
  spent_today_usd: string | null;
}

export interface LoginRequest {
  email: string;
  password: string;
}

export interface MarginOut {
  compared?: Record<string, unknown> | null;
  flip_conditions?: Array<FlipConditionOut>;
  quality_intervals_overlap?: boolean | null;
  runner_up_deployment: string;
  score_margin?: number | null;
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

export interface ObserveModeReport {
  active_policy: PolicyRef | null;
  agreed: number;
  agreement_percent: string | null;
  by_shadow_version: Array<ShadowVersionCount>;
  compared: number;
  estimates: EstimatedDifference | null;
  pairs: Array<RoutePair>;
  project: ProjectRef;
  shadow_decisions: number;
  shadow_policy: PolicyRef | null;
  window: InsightsWindow;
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

export interface OverviewLatency {
  request_duration: LatencyStat;
  upstream_first_byte: LatencyStat;
}

export interface OverviewOut {
  alerts: Array<InsightsAlert>;
  attempts: AttemptCounts;
  decisions: DecisionCoverage;
  generated_at: string;
  latency: OverviewLatency;
  project_id: string | null;
  requests: RequestCounts;
  served_by: Array<ServedBy>;
  spend: SpendTotals | null;
  tokens: TokenTotals | null;
  window: InsightsWindow;
}

export interface PasswordChangeOut {
  other_sessions_revoked: number;
}

export interface PasswordChangeRequest {
  current_password: string;
  new_password: string;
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

export interface PlaygroundCall {
  alias?: string | null;
  max_tokens?: number | null;
  messages: Array<PlaygroundMessage>;
  policy?: string | null;
  stream?: boolean;
  task_class: string;
}

export interface PlaygroundMessage {
  content: string;
  role: "system" | "developer" | "user" | "assistant";
}

export interface PlaygroundOutcome {
  attempts: number;
  code: string | null;
  cost_uncertain: boolean;
  cost_usd: string | null;
  duration_ms: number;
  input_tokens: number | null;
  output_tokens: number | null;
  reasons: Record<string, Array<string>>;
  request_id: string | null;
  served_alias: string | null;
  status: "succeeded" | "failed" | "refused";
  ttfb_ms: number | null;
}

export interface PlaygroundResult {
  considered: Array<string>;
  content: string | null;
  decision: Record<string, unknown>;
  label: "live measured";
  outcome: PlaygroundOutcome;
  policy: Record<string, unknown>;
}

/** A policy document (SPEC.md section 9.2), exactly as it would be published. */
export interface PolicyBody {
  document: Record<string, unknown>;
}

export interface PolicyChoice {
  name: string;
  version?: number | null;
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

/** A policy version: the name and number the request was routed under. */
export interface PolicyRef {
  id: string;
  name: string | null;
  version: number | null;
}

export interface PriceOut {
  source?: string | null;
  verified?: boolean | null;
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

export interface ProjectRef {
  id: string;
  name: string | null;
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

export interface QualityIntervalOut {
  confidence?: number | null;
  lower: number;
  upper: number;
}

/** A quality prior and what it rests on (explanation schema 4; earlier ones lack it). */
export interface QualityOut {
  capability_version?: number | null;
  evaluated_at?: string | null;
  evaluation_set?: string | null;
  evaluation_set_version?: number | null;
  interval?: QualityIntervalOut | null;
  samples?: number | null;
  scored?: number | null;
  source?: string | null;
  value?: number | null;
}

export interface QualityResultOut {
  capability_version: number;
  deployment_id: string;
  deployment_name: string | null;
  error_count: number | null;
  evaluated_at: string;
  evaluation_set_version: number;
  pass_rate: string;
  passed: boolean | null;
  run_id: string | null;
  sample_count: number;
  source: string;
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

export interface RateCardRef {
  id: string;
  input_per_million: string | null;
  output_per_million: string | null;
  source: string | null;
  valid_from: string | null;
  verified: boolean | null;
}

/** A 95% interval, in the unit of the number it belongs to. */
export interface RateInterval {
  lower: number;
  upper: number;
}

export interface ReadyResponse {
  checks: Record<string, "ok" | "failed" | "pending">;
  service: "control-api";
  status: "ok" | "unavailable";
}

/** The declared reliability against first attempts that ended. */
export interface ReliabilityCalibration {
  consistent: boolean | null;
  interval: RateInterval;
  observed: number;
  predicted: number | null;
  samples: number;
  succeeded: number;
}

export interface RequestCounts {
  by_status: Record<string, number>;
  streamed: number;
  success_rate_percent: string | null;
  total: number;
}

export interface RequestList {
  data: Array<RequestSummary>;
  keys_visible: boolean;
  limit: number;
  offset: number;
  order: "asc" | "desc";
  sort: "started_at" | "duration_ms" | "cost_usd";
  spend_visible: boolean;
  total: number;
  window: InsightsWindow;
}

/** Finished requests that did not succeed, by status and the error code returned. */
export interface RequestOutcome {
  count: number;
  error_code: string | null;
  status: "in_progress" | "succeeded" | "failed" | "rejected" | "interrupted" | "cancelled";
}

export interface RequestSummary {
  attempts_sent: number;
  canary: CanaryRef | null;
  cost_uncertain: boolean;
  cost_usd: string | null;
  decision_recorded: boolean;
  duration_ms: number | null;
  ended_at: string | null;
  error_code: string | null;
  fallbacks: number;
  key: KeyRef | null;
  origin: "api" | "lab" | "shadow";
  policy: PolicyRef | null;
  project: ProjectRef;
  request_id: string;
  requested_model: string;
  retries: number;
  route_id: string;
  served_alias: string | null;
  served_deployment: DeploymentRef | null;
  served_provider: string | null;
  skipped: number;
  started_at: string;
  status: "in_progress" | "succeeded" | "failed" | "rejected" | "interrupted" | "cancelled";
  streamed: boolean;
  task_class: string;
}

export interface RequestTrace {
  attempts: Array<AttemptOut>;
  decision: DecisionOut | null;
  keys_visible: boolean;
  request: RequestSummary;
  reservations: Array<ReservationOut>;
  shadow: ShadowDecisionOut | null;
  spend_visible: boolean;
}

export interface Rerun {
  confirm_billable?: boolean;
}

export interface ReservationOut {
  attempt_ordinal: number;
  created_at: string;
  expires_at: string;
  reserved_usd: string;
  settled_at: string | null;
  settled_usd: string | null;
  state: "reserved" | "settled" | "expired";
}

export interface ResultList {
  data: Array<ResultOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface ResultOut {
  attempts: number;
  case_id: string;
  cost_uncertain: boolean;
  cost_usd: string | null;
  error_code: string | null;
  fallback: boolean;
  latency_ms: number | null;
  measurement: "simulated" | "estimated" | "measured";
  outcome: "succeeded" | "failed" | "rejected" | "unknown";
  policy_key: string;
  quality_pass: boolean | null;
  repetition: number;
  request_id: string | null;
  sample: number;
  selected_alias: string | null;
  selection_reason: string | null;
  served_alias: string | null;
  served_deployment_id: string | null;
  task_class: string;
  ttfb_ms: number | null;
}

export type Role = "owner" | "admin" | "engineer" | "analyst" | "viewer";

/** How often the active policy chose ``served_alias`` while the shadow chose ``shadow_alias``. */
export interface RoutePair {
  agrees: boolean;
  count: number;
  served_alias: string | null;
  shadow_alias: string | null;
}

export interface RunItemList {
  data: Array<RunItemOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface RunItemOut {
  cost_usd: string | null;
  deployment_id: string;
  duration_ms: number | null;
  error_code: string | null;
  ordinal: number;
  outcome: "pass" | "fail" | "error";
  request_id: string | null;
}

/** Requests whose successful attempt went to this deployment through this alias. */
export interface ServedBy {
  alias: string;
  deployment: DeploymentRef | null;
  provider: string;
  requests: number;
}

export interface SessionOut {
  csrf_token: string;
  expires_at: string;
  user: UserOut;
}

export interface ShadowBody {
  policy: string;
  version: number;
}

export interface ShadowDecisionOut {
  agrees: boolean;
  candidates: Array<CandidateOut>;
  estimated_cost_usd: string | null;
  margin: MarginOut | null;
  policy: PolicyRef | null;
  predicted_latency_ms: number | null;
  provenance?: "estimated";
  recorded_at: string;
  selection_reason: string | null;
  served_alias: string | null;
  would_select_alias: string | null;
  would_select_deployment: DeploymentRef | null;
}

export interface ShadowOut {
  policy: string;
  version: number;
}

export interface ShadowVersionCount {
  count: number;
  policy: PolicyRef;
}

export interface SignupRequest {
  display_name?: string | null;
  email: string;
  password: string;
}

/** Cost observations of the attempts counted, split by how they were arrived at. ``calculated_usd`` is reported usage priced with the deployment's rate card; ``upper_bound_usd`` was charged because usage was not reported (uncertain: the true cost is at most this). ``total_usd`` is their sum. */
export interface SpendTotals {
  attempts_costed: number;
  attempts_uncertain: number;
  calculated_usd: string;
  currency?: "USD";
  total_usd: string;
  upper_bound_usd: string;
}

/** Per-deployment overrides; omitted ones use the gateway's defaults. */
export interface TimeoutsBody {
  connect_seconds?: number | null;
  first_byte_seconds?: number | null;
  request_deadline_seconds?: number | null;
  stream_idle_seconds?: number | null;
}

export interface TokenEstimateOut {
  source?: string | null;
  tokens?: number | null;
}

/** Usage observations: as reported by the provider, or the gateway's upper bound. */
export interface TokenTotals {
  attempts_reported: number;
  attempts_upper_bound: number;
  input_reported: number;
  input_upper_bound: number;
  output_reported: number;
  output_upper_bound: number;
}

/** One row of a breakdown. ``key`` identifies the group (an id, a name or a date); ``label`` is what to show; ``detail`` adds context such as a deployment's model id or a key prefix. For ``model`` and ``provider`` an attempt is counted where it was sent, so a request that fell back appears under both deployments. */
export interface UsageGroup {
  attempts: number;
  detail: string | null;
  key: string;
  label: string;
  requests: number;
  spend: SpendTotals;
  tokens: TokenTotals;
  unpriced_attempts: number;
}

export interface UsageOut {
  confidence: "reported" | "upper_bound";
  input_tokens: number | null;
  output_tokens: number | null;
  source: string;
  total_tokens: number | null;
}

export interface UsageReport {
  data: Array<UsageGroup>;
  group_by: "project" | "model" | "provider" | "task_class" | "key" | "day";
  limit: number;
  offset: number;
  project_id: string | null;
  total: number;
  totals: UsageTotals;
  window: InsightsWindow;
}

export interface UsageTotals {
  attempts: number;
  requests: number;
  spend: SpendTotals;
  tokens: TokenTotals;
  unpriced_attempts: number;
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

export interface Window {
  end: string;
  start: string;
}

export interface WorkloadList {
  data: Array<WorkloadOut>;
  limit: number;
  offset: number;
  total: number;
}

export interface WorkloadOut {
  cases: number;
  description: string;
  digest: string;
  name: string;
  samples_per_repetition: number;
  synthetic: boolean;
  task_classes: Array<string>;
  version: number;
}

export interface WorkloadRef {
  name: string;
  version: number;
}
