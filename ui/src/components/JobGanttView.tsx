import { useQuery } from "@tanstack/react-query";
import { Card, Tag, Typography } from "antd";
import { ItemList, ItemRow } from "./ItemList";
import { fetchJobGantt } from "../api/jobs";
import { useActiveDomain } from "../context/ActiveDomainContext";

interface Props {
  jobId: string;
}

export function JobGanttView({ jobId }: Props) {
  const { domain } = useActiveDomain();
  const { data, isLoading } = useQuery({
    queryKey: ["job-gantt", domain, jobId],
    queryFn: () => fetchJobGantt(jobId),
    enabled: Boolean(jobId),
    refetchInterval: 5000,
  });

  return (
    <Card loading={isLoading}>
      <ItemList
        items={data?.entries ?? []}
        rowKey="run_id"
        renderItem={(entry) => (
          <ItemRow
            title={
              <>
                Run {entry.run_id} <Tag>{entry.status}</Tag>
              </>
            }
            description={
              <Typography.Text type="secondary">
                {`Start: ${entry.start_ts ?? "-"} | End: ${entry.end_ts ?? "-"} | Duration: ${
                  entry.duration != null ? entry.duration.toFixed(1) : "-"
                }s`}
              </Typography.Text>
            }
          />
        )}
      />
    </Card>
  );
}
