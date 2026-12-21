import { useQuery } from "@tanstack/react-query";
import { Card, Tag } from "antd";
import { ItemList } from "./ItemList";
import { fetchJobGraph } from "../api/jobs";
import { useActiveDomain } from "../context/ActiveDomainContext";

interface Props {
  jobId: string;
}

export function JobGraphView({ jobId }: Props) {
  const { domain } = useActiveDomain();
  const { data, isLoading } = useQuery({
    queryKey: ["job-graph", domain, jobId],
    queryFn: () => fetchJobGraph(jobId),
    enabled: Boolean(jobId),
  });

  return (
    <Card loading={isLoading}>
      <ItemList
        header="Nodes"
        items={data?.nodes ?? []}
        rowKey="id"
        renderItem={(node) => (
          <>
            {node.label} <Tag style={{ marginLeft: 8 }}>{node.status}</Tag>
          </>
        )}
      />
      {data?.edges?.length ? (
        <ItemList
          header="Edges"
          items={data.edges}
          rowKey={(edge, idx) => `${edge.source}-${edge.target}-${idx}`}
          renderItem={(edge) => (
            <>
              {edge.source} → {edge.target}
            </>
          )}
        />
      ) : (
        <p>No edges defined.</p>
      )}
    </Card>
  );
}
