import { Card, Col, Row, Space, Tag, Typography, Skeleton } from "antd";
import { useQuery } from "@tanstack/react-query";
import { fetchWorkers } from "../api/jobs";
import { Link } from "react-router-dom";
import { useActiveDomain } from "../context/ActiveDomainContext";

export function WorkersMini() {
  const { domain } = useActiveDomain();
  const { data, isLoading } = useQuery({ queryKey: ["workers", domain], queryFn: fetchWorkers, refetchInterval: 8000 });
  const workers = data ?? [];

  return (
    <Card
      title={
        <Space>
          <Typography.Text strong>Workers</Typography.Text>
          <Tag color="geekblue">
            {workers.length} online / <Link to="/workers">view all</Link>
          </Tag>
        </Space>
      }
      variant="borderless"
    >
      {isLoading ? (
        <Skeleton active paragraph={{ rows: 2 }} />
      ) : (
        <Row gutter={[12, 12]}>
          {workers.slice(0, 4).map((w) => (
            <Col key={w.worker_id} xs={24} sm={12} md={12} lg={12}>
              <Card size="small" style={{ minHeight: 120 }}>
                <Space orientation="vertical" size={4}>
                  <Space>
                    <Typography.Text strong>{w.worker_id}</Typography.Text>
                    <Tag color={w.status === "online" ? "green" : "volcano"}>{w.status}</Tag>
                  </Space>
                  <div>{w.hostname || w.worker_id}</div>
                  <div>Tags: {(w.tags ?? []).join(", ") || "none"}</div>
                  <div>
                    Running: {w.current_running}/{w.max_concurrency}
                  </div>
                  <Link to="/workers">Details</Link>
                </Space>
              </Card>
            </Col>
          ))}
        </Row>
      )}
    </Card>
  );
}
