import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import App from "../App";
import { renderWithProviders } from "../test/utils";
import { vi, beforeEach, describe, it, expect } from "vitest";
import { apiClient } from "../api/client";

const mockFetchWorkers = vi.fn();

vi.mock("../hooks/useDomains", () => ({
  useDomains: () => [
    { domain: "prod", label: "prod" },
    { domain: "staging", label: "staging" },
  ],
}));

vi.mock("../hooks/useEvents", () => ({
  useSchedulerEvents: () => [],
}));

vi.mock("../components/EventsFeed", () => ({
  EventsFeed: () => <div>EventsFeed</div>,
}));

vi.mock("../api/jobs", () => ({
  fetchWorkers: (...args: unknown[]) => mockFetchWorkers(...args),
  fetchJobPage: vi.fn().mockResolvedValue({ items: [], next_cursor: null, has_more: false }),
  fetchJobs: vi.fn().mockResolvedValue([]),
  fetchHistory: vi.fn().mockResolvedValue({ items: [], next_cursor: null, has_more: false }),
  fetchRun: vi.fn().mockResolvedValue(null),
  fetchDashboardSummary: vi.fn().mockResolvedValue({ total_jobs: 0, failed_runs: 0, running_runs: 0, success_rate: 0 }),
  fetchJobOverviewPage: vi.fn().mockResolvedValue({ items: [], next_cursor: null, has_more: false }),
  fetchQueueOverview: vi.fn().mockResolvedValue({ pending: [], upcoming: [] }),
  fetchQueuePressure: vi.fn().mockResolvedValue({}),
  fetchJobStatistics: vi.fn().mockResolvedValue({}),
  fetchJobRuns: vi.fn().mockResolvedValue([]),
  fetchJob: vi.fn().mockResolvedValue(null),
  fetchJobGrid: vi.fn().mockResolvedValue({ rows: [] }),
  fetchJobGantt: vi.fn().mockResolvedValue({ rows: [] }),
  fetchJobGraph: vi.fn().mockResolvedValue({ nodes: [], links: [] }),
  fetchWorkerMetrics: vi.fn().mockResolvedValue({ points: [] }),
  fetchWorkerTimeline: vi.fn().mockResolvedValue({ entries: [], max_concurrency: 1, window_start_ts: 0, window_end_ts: 0 }),
  fetchWorkerOperations: vi.fn().mockResolvedValue({ events: [], next_before_ts: null, has_more: false }),
  detachWorker: vi.fn().mockResolvedValue({ ok: true, worker_id: "", detached: true, requeued_jobs: 0 }),
  fetchTemplates: vi.fn().mockResolvedValue([]),
  generateJob: vi.fn(),
  createJob: vi.fn(),
  updateJob: vi.fn(),
  validateJob: vi.fn(),
  runJobNow: vi.fn(),
  runAdhocJob: vi.fn(),
}));

vi.mock("../api/admin", () => ({
  fetchDomains: vi.fn().mockResolvedValue({ domains: [] }),
  fetchTemplates: vi.fn().mockResolvedValue({ templates: [] }),
  rotateDomainToken: vi.fn(),
  createDomain: vi.fn(),
  updateDomain: vi.fn(),
  deleteDomain: vi.fn(),
  importTemplate: vi.fn(),
}));

describe("App navigation and routing", () => {
  const worker = {
    worker_id: "worker-123",
    status: "online",
    state: "online",
    domain: "prod",
    hostname: "host",
    ip: "127.0.0.1",
    os: "linux",
    deployment_type: "docker",
    subnet: "10.0.0.0/24",
    python_version: "3.11",
    run_user: "root",
    current_running: 1,
    max_concurrency: 4,
    queues: ["default"],
    tags: ["gpu"],
    allowed_users: ["alice"],
    running_jobs: ["job-a"],
    last_heartbeat: Date.now(),
  };
  const postSpy = vi.spyOn(apiClient, "post").mockResolvedValue({});

  beforeEach(() => {
    mockFetchWorkers.mockResolvedValue([worker]);
    postSpy.mockClear();
  });

  it("renders IA groups and active domain tag", () => {
    renderWithProviders(<App />);
    expect(screen.getByText("Operate")).toBeInTheDocument();
    expect(screen.getByText("Observe")).toBeInTheDocument();
    expect(screen.getByText("Workers")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Admin/i })).toBeInTheDocument();
  });

  it("routes to worker detail and allows state changes", async () => {
    renderWithProviders(<App />, { route: "/workers/worker-123" });
    expect(await screen.findByText("worker-123")).toBeInTheDocument();
    expect(screen.getByText("Running jobs")).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Drain/i }));
    await waitFor(() =>
      expect(postSpy).toHaveBeenCalledWith("/workers/worker-123/state", { state: "draining" }),
    );
  });
});
