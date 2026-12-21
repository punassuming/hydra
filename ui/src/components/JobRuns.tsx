import { useInfiniteQuery } from "@tanstack/react-query";
import { Table, Typography, Space, Button } from "antd";
import { JobRun } from "../types";
import { fetchJobRunPage } from "../api/jobs";
import { useState } from "react";
import { Link } from "react-router-dom";
import { useActiveDomain } from "../context/ActiveDomainContext";
import { StatusBadge } from "./StatusBadge";
import { RunInspector } from "./RunInspector";

interface Props {
  jobId?: string | null;
  runs?: JobRun[];
  loading?: boolean;
  onKillRun?: (runId: string) => void;
}

export function JobRuns({ jobId, runs: providedRuns, loading, onKillRun }: Props) {
  const { domain } = useActiveDomain();
  const enabled = Boolean(jobId);
  const shouldQuery = !providedRuns && enabled;
  const runsQuery = useInfiniteQuery({
    queryKey: ["job-runs", domain, jobId, "pages"],
    queryFn: ({ pageParam }) => fetchJobRunPage(jobId!, pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: shouldQuery,
    // Only poll the newest page. Once inspecting older history, refetch on explicit refresh.
    refetchInterval: (query) => shouldQuery && (query.state.data?.pages.length ?? 0) <= 1 ? 10000 : false,
  });
  const [inspectedRun, setInspectedRun] = useState<JobRun | undefined>(undefined);

  const columns = [
    {
      title: "Job",
      dataIndex: "job_id",
      key: "job_id",
      render: (value: string) => (value ? <Link to={`/jobs/${value}`}>{value.slice(0, 8)}</Link> : "-"),
      hidden: Boolean(jobId),
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      render: (status: string) => <StatusBadge status={status} />,
    },
    { title: "Worker", dataIndex: "worker_id", key: "worker_id" },
    { title: "Slot", dataIndex: "slot", key: "slot" },
    { title: "Attempt", dataIndex: "attempt", key: "attempt" },
    {
      title: "Queued (ms)",
      dataIndex: "queue_latency_ms",
      key: "queue_latency_ms",
      render: (value?: number) => (typeof value === "number" ? value.toFixed(0) : "-"),
    },
    {
      title: "Queued At",
      dataIndex: "scheduled_ts",
      key: "scheduled_ts",
      render: (value?: string) => (value ? new Date(value).toLocaleTimeString() : "-"),
    },
    {
      title: "Started",
      dataIndex: "start_ts",
      key: "start_ts",
      render: (value?: string) => (value ? new Date(value).toLocaleTimeString() : "-"),
    },
    {
      title: "Finished",
      dataIndex: "end_ts",
      key: "end_ts",
      render: (value?: string) => (value ? new Date(value).toLocaleTimeString() : "-"),
    },
    { title: "Reason", dataIndex: "completion_reason", key: "completion_reason" },
    {
      title: "",
      key: "actions",
      render: (_: unknown, record: any) => (
        <Space>
          <Typography.Link onClick={() => setInspectedRun(record)}>View Logs</Typography.Link>
          {record.status === "running" && onKillRun && (
            <Button size="small" danger onClick={() => onKillRun(record._id)}>Stop</Button>
          )}
        </Space>
      ),
    },
  ];

  const combinedRuns = (providedRuns ?? runsQuery.data?.pages.flatMap((page) => page.items) ?? []).map((run) => ({ ...run, key: run._id }));
  const tableLoading = typeof loading === "boolean" ? loading : runsQuery.isLoading;
  const visibleColumns = columns.filter((col: any) => !col.hidden);

  return (
    <>
      {!jobId && !providedRuns ? (
        <p>Select a job to view run history.</p>
      ) : (
        <>
          <Table dataSource={combinedRuns} columns={visibleColumns} loading={tableLoading} pagination={{ pageSize: 10 }} size="small" />
          {shouldQuery && (runsQuery.hasNextPage || (runsQuery.data?.pages.length ?? 0) > 1) && (
            <Space>
              {runsQuery.hasNextPage && (
                <Button onClick={() => runsQuery.fetchNextPage()} loading={runsQuery.isFetchingNextPage}>Load older runs</Button>
              )}
              <Button onClick={() => runsQuery.refetch()} loading={runsQuery.isRefetching}>Refresh runs</Button>
            </Space>
          )}
        </>
      )}
      <RunInspector run={inspectedRun} open={Boolean(inspectedRun)} onClose={() => setInspectedRun(undefined)} />
    </>
  );
}
