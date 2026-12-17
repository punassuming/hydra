import { screen, waitFor, within } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { graphLayers } from "../api/pipelines";
import { renderWithProviders } from "../test/utils";
import { PipelineDetailPage } from "../pages/PipelineDetail";
import { PipelinesPage } from "../pages/Pipelines";

const { graph, run } = vi.hoisted(() => {
  const graph = {
    nodes: [
      { id: "extract", job: "extract-job", trigger_rule: "all_success" },
      { id: "a", job: "a-job", trigger_rule: "all_success" },
      { id: "b", job: "b-job", trigger_rule: "all_success" },
      { id: "join", job: "join-job", trigger_rule: "all_success" },
      { id: "cleanup", job: "cleanup-job", trigger_rule: "all_done" },
    ],
    edges: [
      { from: "extract", to: "a" },
      { from: "extract", to: "b" },
      { from: "a", to: "join" },
      { from: "b", to: "join" },
      { from: "join", to: "cleanup" },
    ],
  };

  const run = {
    id: "run-1234567890",
    pipeline_id: "p1",
    pipeline_name: "nightly",
    status: "failed",
    trigger: "manual",
    created_ts: "2026-12-16T01:00:00Z",
    execution_date: "2026-12-16",
    tasks: {
      extract: { state: "success", run_id: "r1", outputs: { rows: 10 } },
      a: { state: "success", run_id: "r2" },
      b: { state: "failed", run_id: "r3" },
      join: { state: "upstream_failed", reason: "upstream b failed" },
      cleanup: { state: "success", run_id: "r5" },
    },
    task_counts: { success: 3, failed: 1, upstream_failed: 1 },
  };
  return { graph, run };
});

vi.mock("../api/pipelines", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/pipelines")>();
  return {
    ...actual,
    fetchPipelines: vi.fn().mockResolvedValue([
      {
        id: "p1",
        name: "nightly",
        max_active_runs: 1,
        tasks: graph.nodes.map((n) => ({
          name: n.id,
          job: n.job,
          depends_on: [],
          trigger_rule: n.trigger_rule,
        })),
        latest_run: { id: "run-1234567890", status: "failed" },
      },
    ]),
    fetchPipeline: vi.fn().mockResolvedValue({
      id: "p1",
      name: "nightly",
      max_active_runs: 1,
      tasks: [],
    }),
    fetchPipelineGraph: vi.fn().mockResolvedValue(graph),
    fetchPipelineRuns: vi.fn().mockResolvedValue([run]),
    fetchPipelineRun: vi.fn().mockResolvedValue(run),
    runPipeline: vi.fn(),
    rerunPipelineRun: vi.fn(),
    cancelPipelineRun: vi.fn(),
  };
});

describe("graphLayers", () => {
  it("puts each task one column right of its deepest upstream", () => {
    expect(graphLayers(graph)).toEqual([["extract"], ["a", "b"], ["join"], ["cleanup"]]);
  });

  it("does not loop on a cycle", () => {
    const layers = graphLayers({
      nodes: [
        { id: "x", job: "x", trigger_rule: "all_success" },
        { id: "y", job: "y", trigger_rule: "all_success" },
      ],
      edges: [
        { from: "x", to: "y" },
        { from: "y", to: "x" },
      ],
    });
    expect(layers.flat().sort()).toEqual(["x", "y"]);
  });
});

describe("pipeline pages", () => {
  it("lists pipelines with their last run", async () => {
    renderWithProviders(<PipelinesPage />, { route: "/pipelines" });
    expect(await screen.findByText("nightly")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /run now/i })).toBeInTheDocument();
  });

  it("shows the graph with the selected run's task states and offers a rerun", async () => {
    renderWithProviders(
      <Routes>
        <Route path="/pipelines/:pipelineRef" element={<PipelineDetailPage />} />
      </Routes>,
      { route: "/pipelines/nightly" },
    );
    const join = await screen.findByTestId("task-join");
    await waitFor(() => expect(within(join).getByText("upstream b failed")).toBeInTheDocument());
    expect(within(screen.getByTestId("task-cleanup")).getByText(/all_done/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /rerun failed tasks/i })).toBeInTheDocument();
  });
});
