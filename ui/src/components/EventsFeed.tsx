import { Card, Tag, Typography, Space } from "antd";
import { ItemList } from "./ItemList";
import { SchedulerEvent } from "../types";

interface Props {
  events: SchedulerEvent[];
}

export function EventsFeed({ events }: Props) {
  return (
    <Card title="Scheduler Events" variant="borderless">
      {events.length === 0 ? (
        <Typography.Text type="secondary">No recent events.</Typography.Text>
      ) : (
        <ItemList
          items={events}
          rowKey={(evt, idx) => `${evt.ts}-${evt.type}-${idx}`}
          renderItem={(evt) => (
            <Space orientation="vertical" size={0}>
              <Tag>{evt.type}</Tag>
              <Typography.Text type="secondary">{new Date(evt.ts * 1000).toLocaleTimeString()}</Typography.Text>
              <Typography.Text code>{JSON.stringify(evt.payload)}</Typography.Text>
            </Space>
          )}
        />
      )}
    </Card>
  );
}
