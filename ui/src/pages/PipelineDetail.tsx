import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button, Card, Descriptions, Empty, Popconfirm, Space, Table, Tooltip, Typography, message } from "antd";
import { useParams } from "react-router-dom";
import {
  cancelPipelineRun,
  fetchPipeline,
  fetchPipelineGraph,
  fetchPipelineRun,
  fetchPipelineRuns,
  graphLayers,
  rerunPipelineRun,
  runPipeline,
} from "../api/pipelines";
import { PipelineStateTag } from "../components/PipelineStateTag";
import { RunInspector } from "../components/RunInspector";
import { useActiveDomain } from "../context/ActiveDomainContext";
import { PipelineGraph, PipelineRun, PipelineTaskEntry } from "../types";

const ACTIVE = new Set(["queued", "running"]);

function GraphView({
  graph,
  run,
  onOpenTask,
}: {
  graph: PipelineGraph;
  run?: PipelineRun;
  onOpenTask: (task: string, entry?: PipelineTaskEntry) => void;
}) {
  const layers = useMemo(() => graphLayers(graph), [graph]);
  const byId = useMemo(() => new Map(graph.nodes.map((n) => [n.id, n])), [graph]);
  const upstreams = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const e of graph.edges) map.set(e.to, [...(map.get(e.to) ?? []), e.from]);
    return map;
  }, [graph]);
  return (
    <div style={{ display: "flex", gap: 32, overflowX: "auto", paddingBottom: 8 }} data-testid="pipeline-graph">
      {layers.map((layer, idx) => (
        <div
          key={idx}
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 12,
            minWidth: 200,
          }}
          aria-label={`Step ${idx + 1}`}
        >
          {layer.map((id) => {
            const node = byId.get(id);
            const entry = run?.tasks?.[id];
            const ups = upstreams.get(id) ?? [];
            return (
              <Card
                key={id}
                size="small"
                hoverable={Boolean(entry?.run_id)}
                onClick={() => onOpenTask(id, entry)}
                data-testid={`task-${id}`}
                title={id}
                extra={<PipelineStateTag state={entry?.state ?? "none"} />}
              >
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  job {node?.job}
                  {node && node.trigger_rule !== "all_success" ? ` · ${node.trigger_rule}` : ""}
                </Typography.Text>
                {ups.length ? (
                  <div style={{ fontSize: 12 }}>
                    <Typography.Text type="secondary">after {ups.join(", ")}</Typography.Text>
                  </div>
                ) : null}
                {entry?.reason ? (
                  <div style={{ fontSize: 12 }}>
                    <Typography.Text type="warning">{entry.reason}</Typography.Text>
                  </div>
                ) : null}
                {entry?.outputs && Object.keys(entry.outputs).length ? (
                  <Tooltip title={<pre style={{ margin: 0 }}>{JSON.stringify(entry.outputs, null, 2)}</pre>}>
                    <Typography.Text style={{ fontSize: 12 }}>
                      {Object.keys(entry.outputs).length} output(s)
                    </Typography.Text>
                  </Tooltip>
                ) : null}
              </Card>
            );
          })}
        </div>
      ))}
    </div>
  );
}

export function PipelineDetailPage() {
  const { pipelineRef = "" } = useParams();
  const { domain } = useActiveDomain();
  const queryClient = useQueryClient();
  const [selectedRunId, setSelectedRunId] = useState<string | undefined>();
  const [inspectRunId, setInspectRunId] = useState<string | undefined>();

  const pipelineQuery = useQuery({
    queryKey: ["pipeline", domain, pipelineRef],
    queryFn: () => fetchPipeline(pipelineRef),
  });
  const graphQuery = useQuery({
    queryKey: ["pipeline-graph", domain, pipelineRef],
    queryFn: () => fetchPipelineGraph(pipelineRef),
  });
  const runsQuery = useQuery({
    queryKey: ["pipeline-runs", domain, pipelineRef],
    queryFn: () => fetchPipelineRuns(pipelineRef),
    refetchInterval: 5000,
  });
  const runs = runsQuery.data ?? [];
  useEffect(() => {
    if (!selectedRunId && runs.length) setSelectedRunId(runs[0].id);
  }, [runs, selectedRunId]);
  const runQuery = useQuery({
    queryKey: ["pipeline-run", domain, selectedRunId],
    queryFn: () => fetchPipelineRun(selectedRunId as string),
    enabled: Boolean(selectedRunId),
    refetchInterval: (query) => (query.state.data && ACTIVE.has(query.state.data.status) ? 3000 : false),
  });
  const selectedRun = runQuery.data;

  const refresh = () => {
    queryClient.invalidateQueries({
      queryKey: ["pipeline-runs", domain, pipelineRef],
    });
    queryClient.invalidateQueries({ queryKey: ["pipeline-run", domain] });
  };
  const runMutation = useMutation({
    mutationFn: () => runPipeline(pipelineRef),
    onSuccess: (result) => {
      setSelectedRunId(result.pipeline_run_id);
      refresh();
    },
    onError: (err: unknown) => message.error(err instanceof Error ? err.message : "Could not start the pipeline"),
  });
  const rerunMutation = useMutation({
    mutationFn: (runId: string) => rerunPipelineRun(runId),
    onSuccess: (result) => {
      message.success(`Running again: ${result.tasks.join(", ")}`);
      refresh();
    },
    onError: (err: unknown) => message.error(err instanceof Error ? err.message : "Could not rerun"),
  });
  const cancelMutation = useMutation({
    mutationFn: (runId: string) => cancelPipelineRun(runId),
    onSuccess: refresh,
    onError: (err: unknown) => message.error(err instanceof Error ? err.message : "Could not cancel"),
  });

  const pipeline = pipelineQuery.data;
  const columns = [
    {
      title: "Created",
      dataIndex: "created_ts",
      key: "created",
      render: (v: string) => new Date(v).toLocaleString(),
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      render: (s: string) => <PipelineStateTag state={s} />,
    },
    { title: "Trigger", dataIndex: "trigger", key: "trigger" },
    {
      title: "Run date",
      dataIndex: "execution_date",
      key: "date",
      render: (v?: string | null) => v ?? "",
    },
    {
      title: "Tasks",
      key: "tasks",
      render: (_: unknown, r: PipelineRun) =>
        Object.entries(r.task_counts ?? {})
          .map(([state, n]) => `${n} ${state.replace("_", " ")}`)
          .join(", "),
    },
  ];

  return (
    <div style={{ padding: 24, display: "flex", flexDirection: "column", gap: 16 }}>
      <Card
        loading={pipelineQuery.isLoading}
        title={pipeline?.name ?? pipelineRef}
        extra={
          <Button type="primary" loading={runMutation.isPending} onClick={() => runMutation.mutate()}>
            Run now
          </Button>
        }
      >
        {pipeline ? (
          <Descriptions size="small" column={3}>
            <Descriptions.Item label="Schedule">
              {pipeline.schedule?.cron ?? (pipeline.schedule ? "interval" : "manual")}
            </Descriptions.Item>
            <Descriptions.Item label="Next run">{pipeline.schedule?.next_run_at ?? ""}</Descriptions.Item>
            <Descriptions.Item label="Runs at once">{pipeline.max_active_runs}</Descriptions.Item>
            {pipeline.description ? (
              <Descriptions.Item label="Description">{pipeline.description}</Descriptions.Item>
            ) : null}
          </Descriptions>
        ) : null}
      </Card>

      <Card
        title={selectedRun ? `Run ${selectedRun.id.slice(0, 8)}` : "Graph"}
        extra={
          selectedRun ? (
            <Space>
              <PipelineStateTag state={selectedRun.status} />
              {ACTIVE.has(selectedRun.status) ? (
                <Popconfirm
                  title="Cancel this pipeline run? Tasks not started are skipped."
                  onConfirm={() => cancelMutation.mutate(selectedRun.id)}
                >
                  <Button danger size="small">
                    Cancel run
                  </Button>
                </Popconfirm>
              ) : null}
              {selectedRun.status === "failed" ? (
                <Button
                  size="small"
                  onClick={() => rerunMutation.mutate(selectedRun.id)}
                  loading={rerunMutation.isPending}
                >
                  Rerun failed tasks
                </Button>
              ) : null}
            </Space>
          ) : null
        }
      >
        {graphQuery.data ? (
          <GraphView
            graph={graphQuery.data}
            run={selectedRun}
            onOpenTask={(_task, entry) => entry?.run_id && setInspectRunId(entry.run_id)}
          />
        ) : (
          <Empty />
        )}
      </Card>

      <Card title="Run history">
        <Table<PipelineRun>
          rowKey="id"
          size="small"
          loading={runsQuery.isLoading}
          dataSource={runs}
          columns={columns}
          pagination={{ pageSize: 20 }}
          rowClassName={(r) => (r.id === selectedRunId ? "ant-table-row-selected" : "")}
          onRow={(r) => ({
            onClick: () => setSelectedRunId(r.id),
            style: { cursor: "pointer" },
          })}
        />
      </Card>
      <RunInspector runId={inspectRunId} open={Boolean(inspectRunId)} onClose={() => setInspectRunId(undefined)} />
    </div>
  );
}
