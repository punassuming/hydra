import { apiClient } from "./client";
import { Pipeline, PipelineGraph, PipelineRun } from "../types";

const q = (value: string) => encodeURIComponent(value);

export const fetchPipelines = () => apiClient.get<Pipeline[]>("/pipelines/");
export const fetchPipeline = (ref: string) => apiClient.get<Pipeline>(`/pipelines/${q(ref)}`);
export const fetchPipelineGraph = (ref: string) => apiClient.get<PipelineGraph>(`/pipelines/${q(ref)}/graph`);
export const fetchPipelineRuns = (ref: string, limit = 50) =>
  apiClient.get<PipelineRun[]>(`/pipelines/${q(ref)}/runs?limit=${limit}`);
export const fetchPipelineRun = (pipelineRunId: string) =>
  apiClient.get<PipelineRun>(`/pipeline-runs/${q(pipelineRunId)}`);
export const runPipeline = (ref: string, params?: Record<string, string>) =>
  apiClient.post<{
    pipeline_id: string;
    pipeline_run_id: string;
    status: string;
  }>(`/pipelines/${q(ref)}/run`, {
    params: params ?? {},
  });
export const rerunPipelineRun = (pipelineRunId: string, fromTask?: string) =>
  apiClient.post<{ pipeline_run_id: string; tasks: string[]; status: string }>(
    `/pipeline-runs/${q(pipelineRunId)}/rerun`,
    fromTask ? { from_task: fromTask } : {},
  );
export const cancelPipelineRun = (pipelineRunId: string) =>
  apiClient.post<{
    pipeline_run_id: string;
    cancelled: boolean;
    queued_task_runs_dropped: number;
  }>(`/pipeline-runs/${q(pipelineRunId)}/cancel`, {});

/** Columns for drawing a pipeline: each task sits one column right of its deepest upstream. */
export function graphLayers(graph: PipelineGraph): string[][] {
  const upstreams = new Map<string, string[]>(graph.nodes.map((n) => [n.id, []]));
  for (const edge of graph.edges) upstreams.get(edge.to)?.push(edge.from);
  const depth = new Map<string, number>();
  const visit = (id: string, seen: Set<string>): number => {
    const known = depth.get(id);
    if (known !== undefined) return known;
    if (seen.has(id)) return 0; // a cycle cannot be saved, but never loop on bad data
    seen.add(id);
    const ups = upstreams.get(id) ?? [];
    const d = ups.length ? Math.max(...ups.map((u) => visit(u, seen))) + 1 : 0;
    depth.set(id, d);
    return d;
  };
  const layers: string[][] = [];
  for (const node of graph.nodes) {
    const d = visit(node.id, new Set());
    (layers[d] ??= []).push(node.id);
  }
  return layers.filter(Boolean);
}
