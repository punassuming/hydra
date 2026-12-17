import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button, Card, Empty, Table, Typography, message } from "antd";
import { useNavigate } from "react-router-dom";
import { fetchPipelines, runPipeline } from "../api/pipelines";
import { PipelineStateTag } from "../components/PipelineStateTag";
import { useActiveDomain } from "../context/ActiveDomainContext";
import { Pipeline } from "../types";

export function PipelinesPage() {
  const { domain } = useActiveDomain();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data, isLoading } = useQuery({
    queryKey: ["pipelines", domain],
    queryFn: fetchPipelines,
    refetchInterval: 5000,
  });
  const runMutation = useMutation({
    mutationFn: (name: string) => runPipeline(name),
    onSuccess: (result, name) => {
      message.success(`Started a run of ${name} (${result.status}).`);
      queryClient.invalidateQueries({ queryKey: ["pipelines", domain] });
    },
    onError: (err: unknown) => message.error(err instanceof Error ? err.message : "Could not start the pipeline"),
  });

  const columns = [
    {
      title: "Name",
      dataIndex: "name",
      key: "name",
      render: (name: string) => <Typography.Link>{name}</Typography.Link>,
    },
    {
      title: "Tasks",
      key: "tasks",
      render: (_: unknown, p: Pipeline) => p.tasks.length,
    },
    {
      title: "Schedule",
      key: "schedule",
      render: (_: unknown, p: Pipeline) =>
        p.schedule?.cron ?? (p.schedule?.interval_seconds ? `every ${p.schedule.interval_seconds}s` : "manual"),
    },
    {
      title: "Last run",
      key: "last",
      render: (_: unknown, p: Pipeline) => (p.latest_run ? <PipelineStateTag state={p.latest_run.status} /> : "never"),
    },
    {
      title: "",
      key: "actions",
      render: (_: unknown, p: Pipeline) => (
        <Button
          size="small"
          loading={runMutation.isPending && runMutation.variables === p.name}
          onClick={(event) => {
            event.stopPropagation();
            runMutation.mutate(p.name);
          }}
        >
          Run now
        </Button>
      ),
    },
  ];

  return (
    <div style={{ padding: 24 }}>
      <Card title="Pipelines">
        <Table<Pipeline>
          rowKey="id"
          loading={isLoading}
          dataSource={data ?? []}
          columns={columns}
          pagination={false}
          onRow={(p) => ({
            onClick: () => navigate(`/pipelines/${encodeURIComponent(p.name)}`),
            style: { cursor: "pointer" },
          })}
          locale={{
            emptyText: (
              <Empty description="No pipelines yet. Write a pipeline file and load it with hydra-ctl apply -f pipeline.yaml." />
            ),
          }}
        />
      </Card>
    </div>
  );
}
