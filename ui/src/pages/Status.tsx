import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Card, Space, Typography, Button, Progress, Table, Tag } from "antd";
import { fetchJobOverview, runJobNow } from "../api/jobs";
import { JobRun } from "../types";
import { useActiveDomain } from "../context/ActiveDomainContext";
import { StatusBadge } from "../components/StatusBadge";
import { useTheme } from "../theme";

export function StatusPage() {
  const queryClient = useQueryClient();
  const { domain } = useActiveDomain();
  const { colors } = useTheme();
  const overviewQuery = useQuery({ queryKey: ["job-overview", domain], queryFn: fetchJobOverview, refetchInterval: 5000 });

  const runNow = useMutation({
    mutationFn: (jobId: string) => runJobNow(jobId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["job-overview", domain] });
    },
  });

  const renderRunStrip = (runs: JobRun[] | undefined) => {
    const recent = (runs ?? []).slice(0, 10);
    if (!recent.length) return <Typography.Text type="secondary">No runs yet</Typography.Text>;
    const color = (status?: string) =>
      status === "success" ? colors.success : status === "running" ? colors.info : colors.warning;
    return (
      <Space size={6}>
        {recent.map((run, idx) => (
          <div
            key={run._id ?? idx}
            title={`${run.status} · ${run.start_ts ? new Date(run.start_ts).toLocaleString() : "n/a"}`}
            style={{
              width: 12,
              height: 12,
              borderRadius: 3,
              background: color(run.status),
              opacity: idx === 0 ? 1 : 0.7,
            }}
          />
        ))}
      </Space>
    );
  };

  const renderDurationSpark = (runs: JobRun[] | undefined) => {
    const durations = (runs ?? [])
      .map((r) => (typeof r.duration === "number" ? r.duration : null))
      .filter((d): d is number => d !== null);
    if (!durations.length) return <Typography.Text type="secondary">No duration data</Typography.Text>;
    const max = Math.max(...durations, 1);
    return (
      <div style={{ display: "flex", alignItems: "flex-end", gap: 4, height: 40 }}>
        {durations.map((d, idx) => (
          <div
            key={`${d}-${idx}`}
            style={{
              width: 12,
              height: Math.max(6, (d / max) * 36),
              background: colors.primary,
              borderRadius: 4,
              opacity: 0.8,
            }}
            title={`~${d.toFixed(1)}s`}
          />
        ))}
      </div>
    );
  };

  return (
    <Space orientation="vertical" size="large" style={{ width: "100%" }}>
      <Card title="Worker Quick Start">
        <Space orientation="vertical" size={4}>
          <Typography.Text>
            Worker key is <Typography.Text code>domain + token</Typography.Text> (two separate values), not a single <Typography.Text code>domain:token</Typography.Text> string.
          </Typography.Text>
          <Typography.Paragraph style={{ marginBottom: 0 }}>
            <pre style={{ margin: 0, whiteSpace: "pre-wrap" }}>
{`DOMAIN=${domain} API_TOKEN=<domain_token> \\
docker compose -f docker-compose.worker.yml up --build`}
            </pre>
          </Typography.Paragraph>
          <Typography.Text type="secondary">
            Get the domain token from Admin page by creating/rotating token for the domain.
          </Typography.Text>
        </Space>
      </Card>
      <Card
        title="Status"
        extra={<Typography.Text type="secondary">Status aggregates run health; jump to Jobs for configuration or Workers for placement.</Typography.Text>}
      >
        <Table
          rowKey="job_id"
          loading={overviewQuery.isLoading}
          dataSource={overviewQuery.data ?? []}
          pagination={{ pageSize: 8 }}
          columns={[
            {
              title: "Job",
              dataIndex: "name",
              key: "name",
              render: (_: unknown, job) => {
                const last = job.last_run;
                return (
                  <Space>
                    <Typography.Text strong>{job.name}</Typography.Text>
                    <Tag color="default">{job.schedule_mode === "immediate" ? "manual" : job.schedule_mode}</Tag>
                    {last && <StatusBadge status={last.status} />}
                  </Space>
                );
              },
            },
            {
              title: "Success / Failed / Total / Queued",
              key: "counts",
              render: (_: unknown, job) => (
                <Space orientation="vertical" size={4}>
                  <div>
                    {job.success_runs} / {job.failed_runs} / {job.total_runs} / {job.queued_runs ?? 0}
                  </div>
                  <Progress
                    percent={job.total_runs ? Math.round((job.success_runs / job.total_runs) * 100) : 0}
                    size="small"
                    status="active"
                  />
                </Space>
              ),
            },
            {
              title: "Recent Runs",
              key: "recent",
              render: (_: unknown, job) => renderRunStrip(job.recent_runs),
            },
            {
              title: "Durations",
              key: "durations",
              render: (_: unknown, job) => renderDurationSpark(job.recent_runs),
            },
            {
              title: "Last Run",
              key: "last",
              render: (_: unknown, job) => {
                const last = job.last_run as JobRun | undefined;
                if (!last) return "-";
                return (
                  <Space orientation="vertical" size={2}>
                    <div>{last.start_ts ? new Date(last.start_ts).toLocaleString() : "-"}</div>
                    {typeof last.duration === "number" && <div>{last.duration.toFixed(1)}s</div>}
                  </Space>
                );
              },
            },
            {
              title: "",
              key: "actions",
              render: (_: unknown, job) => (
                <Button size="small" onClick={() => runNow.mutate(job.job_id)} loading={runNow.isPending}>
                  Run Now
                </Button>
              ),
            },
          ]}
        />
      </Card>
    </Space>
  );
}
