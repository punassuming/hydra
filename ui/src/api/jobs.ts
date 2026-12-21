import { apiClient } from "./client";
import {
  JobDefinition,
  JobRun,
  WorkerInfo,
  ScheduleConfig,
  CompletionCriteria,
  JobOverview,
  JobGridData,
  JobGanttData,
  JobGraphData,
  JobStatistics,
  WorkerMetricsData,
  WorkerTimelineData,
  WorkerOperationsData,
  SourceConfig,
  QueueOverview,
  QueuePressure,
  HistoryPage,
} from "../types";

export interface JobPayload {
  name: string;
  user: string;
  priority: number;
  affinity: JobDefinition["affinity"];
  executor: JobDefinition["executor"];
  execution_mode?: JobDefinition["execution_mode"];
  retries: number;
  timeout: number;
  bypass_concurrency?: boolean;
  source?: SourceConfig | null;
  schedule: ScheduleConfig;
  completion: CompletionCriteria;
  tags?: string[];
  depends_on?: string[];
  retry_count?: number | null;
  max_retries?: number;
  retry_delay_seconds?: number;
  on_failure_webhooks?: string[];
  on_failure_email_to?: string[];
  on_failure_email_credential_ref?: string;
  sla_max_duration_seconds?: number | null;
}

/** Strip server-assigned fields (id, domain, timestamps, computed next_run_at) so the
 * result can be re-imported as-is via createJob / Admin's Import Jobs flow. */
export function toExportPayload(job: JobDefinition): JobPayload {
  return {
    name: job.name,
    user: job.user,
    priority: job.priority,
    affinity: job.affinity,
    executor: job.executor,
    execution_mode: job.execution_mode,
    retries: job.retries,
    timeout: job.timeout,
    bypass_concurrency: job.bypass_concurrency,
    source: job.source ?? null,
    schedule: { ...job.schedule, next_run_at: undefined },
    completion: job.completion,
    tags: job.tags,
    depends_on: job.depends_on,
    max_retries: job.max_retries,
    retry_delay_seconds: job.retry_delay_seconds,
    on_failure_webhooks: job.on_failure_webhooks,
    on_failure_email_to: job.on_failure_email_to,
    on_failure_email_credential_ref: job.on_failure_email_credential_ref,
    sla_max_duration_seconds: job.sla_max_duration_seconds ?? null,
  };
}

export interface ValidationResult {
  valid: boolean;
  errors: string[];
  next_run_at?: string | null;
}

export const fetchJobs = (params?: { search?: string; tags?: string }) => {
  const queryParams = new URLSearchParams();
  if (params?.search) queryParams.append("search", params.search);
  if (params?.tags) queryParams.append("tags", params.tags);
  const queryString = queryParams.toString();
  return apiClient.get<JobDefinition[]>(`/jobs/${queryString ? `?${queryString}` : ""}`);
};
export interface CatalogPage<T> {
  items: T[];
  has_more: boolean;
  next_cursor: string | null;
}
function pagedResult<T>(result: CatalogPage<T> | T[]): CatalogPage<T> {
  // Mixed-version deployments can still return the original list.
  return Array.isArray(result) ? { items: result, has_more: false, next_cursor: null } : result;
}
export const fetchJobPage = async (cursor?: string, search?: string, tags: string[] = []) => {
  const params = new URLSearchParams({ paged: "true", limit: "50" });
  if (cursor) params.set("cursor", cursor);
  if (search) params.set("search", search);
  if (tags.length) {
    params.set("tags", tags.join(","));
    params.set("all_tags", "true");
  }
  return pagedResult(await apiClient.get<CatalogPage<JobDefinition> | JobDefinition[]>(`/jobs/?${params}`));
};
export const fetchJobRunPage = async (jobId: string, cursor?: string) => {
  const params = new URLSearchParams({ paged: "true", summary: "true", limit: "50" });
  if (cursor) params.set("cursor", cursor);
  return pagedResult(await apiClient.get<CatalogPage<JobRun> | JobRun[]>(`/jobs/${encodeURIComponent(jobId)}/runs?${params}`));
};
export const fetchJob = (jobId: string) => apiClient.get<JobDefinition>(`/jobs/${jobId}`);
export const fetchWorkers = () => apiClient.get<WorkerInfo[]>("/workers/");
export const fetchWorkerMetrics = (workerId: string, minutes = 30) =>
  apiClient.get<WorkerMetricsData>(`/workers/${workerId}/metrics?minutes=${minutes}`);
export const fetchWorkerTimeline = (workerId: string, minutes = 180) =>
  apiClient.get<WorkerTimelineData>(`/workers/${workerId}/timeline?minutes=${minutes}`);
export const fetchWorkerOperations = (workerId: string, limit = 50, beforeTs?: number) => {
  const params = new URLSearchParams({ limit: String(limit) });
  if (beforeTs !== undefined) params.set("before_ts", String(beforeTs));
  return apiClient.get<WorkerOperationsData>(`/workers/${workerId}/operations?${params.toString()}`);
};
export const detachWorker = (workerId: string, force = false) =>
  apiClient.post<{ ok: boolean; domain: string; worker_id: string; detached: boolean; requeued_jobs: number }>(
    `/workers/${workerId}/detach${force ? "?force=true" : ""}`,
    {},
  );
export const fetchJobRuns = (jobId: string) => apiClient.get<JobRun[]>(`/jobs/${jobId}/runs?summary=true&limit=100`);
export const fetchRun = (runId: string) => apiClient.get<JobRun>(`/runs/${runId}`);
export const fetchJobOverview = () => apiClient.get<JobOverview[]>("/overview/jobs");
export const fetchJobOverviewPage = async (cursor?: string, search?: string) => {
  const params = new URLSearchParams({ paged: "true", limit: "50" });
  if (cursor) params.set("cursor", cursor);
  if (search) params.set("search", search);
  return pagedResult(await apiClient.get<CatalogPage<JobOverview> | JobOverview[]>(`/overview/jobs?${params}`));
};
export const fetchDashboardSummary = () =>
  apiClient.get<Pick<JobStatistics, "total_jobs" | "failed_runs" | "running_runs" | "success_rate">>(
    "/overview/statistics?summary=true",
  );
export const fetchQueueOverview = () => apiClient.get<QueueOverview>("/overview/queue");
export const fetchQueuePressure = () => apiClient.get<QueuePressure>("/overview/pressure");
export const fetchJobStatistics = () => apiClient.get<JobStatistics>("/overview/statistics");
export const fetchHistory = (cursor?: string, limit = 50) => {
  const params = new URLSearchParams({ paged: "true", summary: "true", limit: String(limit) });
  if (cursor) params.set("cursor", cursor);
  return apiClient.get<HistoryPage>(`/history/?${params.toString()}`);
};
export const fetchJobGrid = (jobId: string) => apiClient.get<JobGridData>(`/jobs/${jobId}/grid`);
export const fetchJobGantt = (jobId: string) => apiClient.get<JobGanttData>(`/jobs/${jobId}/gantt`);
export const fetchJobGraph = (jobId: string) => apiClient.get<JobGraphData>(`/jobs/${jobId}/graph`);
export const createJob = (payload: JobPayload) => apiClient.post<JobDefinition>("/jobs/", payload);
export const createJobWithToken = (payload: JobPayload, auth: { token: string; domain: string }) =>
  apiClient.postWithToken<JobDefinition>("/jobs/", payload, auth);
export const updateJob = (jobId: string, payload: Partial<JobPayload>) =>
  apiClient.put<JobDefinition>(`/jobs/${jobId}`, payload);
export const deleteJob = (jobId: string) =>
  apiClient.delete<{ job_id: string; deleted: boolean }>(`/jobs/${jobId}`);
export const setJobEnabled = (job: JobDefinition, enabled: boolean) =>
  apiClient.put<JobDefinition>(`/jobs/${job._id}`, {
    schedule: { ...job.schedule, enabled },
  } as Partial<JobPayload>);
export const validateJob = (payload: JobPayload) => apiClient.post<ValidationResult>("/jobs/validate", payload);
export const validateJobById = (jobId: string) => apiClient.post<ValidationResult>(`/jobs/${jobId}/validate`, {});
export const runJobNow = (jobId: string, params?: Record<string, string>) =>
  apiClient.post<{ job_id: string; queued: boolean }>(`/jobs/${jobId}/run`, { params: params ?? {} });
export const killRun = (runId: string) => apiClient.post<{ run_id: string; signal: string }>(`/runs/${runId}/kill`, {});
export const runAdhocJob = (payload: JobPayload) => apiClient.post<JobDefinition>("/jobs/adhoc", payload);
export const backfillJob = (jobId: string, startDate: string, endDate: string) =>
  apiClient.post<{ job_id: string; queued_count: number; start_date: string; end_date: string }>(
    `/jobs/${jobId}/backfill`,
    { start_date: startDate, end_date: endDate },
  );

export const generateJob = (prompt: string, provider: "gemini" | "openai" = "gemini", model?: string) =>
  apiClient.post<JobPayload>("/ai/generate_job", { prompt, provider, model });

export const fetchTemplates = () => apiClient.get<JobPayload[]>("/jobs/templates");

export const analyzeRun = (payload: {
  run_id: string;
  stdout: string;
  stderr: string;
  exit_code: number;
  provider?: "gemini" | "openai";
  model?: string;
  analysis_type?: "failure" | "summary" | "errors" | "retry" | "custom";
  question?: string;
}) =>
  apiClient.post<{ analysis: string }>("/ai/analyze_run", { provider: "gemini", ...payload });

export interface RegressionDiagnosis {
  likely_cause: string;
  confidence: "low" | "medium" | "high";
  evidence: string[];
  suggested_fix: string;
  is_transient: boolean;
  compared_run_id: string;
  compared_run_started_at?: string | null;
  current_duration_seconds?: number | null;
  baseline_p90_seconds?: number | null;
  baseline_sample_size: number;
}

export const diagnoseRegression = (runId: string, provider: "gemini" | "openai" = "gemini", model?: string) =>
  apiClient.post<RegressionDiagnosis>("/ai/diagnose_regression", { run_id: runId, provider, model });
