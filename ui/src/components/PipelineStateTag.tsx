import { Tag } from "antd";
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
  MinusCircleOutlined,
  StopOutlined,
  SyncOutlined,
} from "@ant-design/icons";
import type { ReactNode } from "react";

// Task states and pipeline run statuses. Each has its own icon and text, not only a color.
const STATES: Record<string, { color: string; icon: ReactNode; text: string }> = {
  none: {
    color: "default",
    icon: <MinusCircleOutlined />,
    text: "Not started",
  },
  queued: { color: "default", icon: <ClockCircleOutlined />, text: "Queued" },
  running: {
    color: "processing",
    icon: <SyncOutlined spin />,
    text: "Running",
  },
  success: {
    color: "success",
    icon: <CheckCircleOutlined />,
    text: "Success",
  },
  failed: { color: "error", icon: <CloseCircleOutlined />, text: "Failed" },
  upstream_failed: {
    color: "orange",
    icon: <StopOutlined />,
    text: "Upstream failed",
  },
  skipped: {
    color: "default",
    icon: <MinusCircleOutlined />,
    text: "Skipped",
  },
  cancelled: { color: "default", icon: <StopOutlined />, text: "Cancelled" },
};

export function PipelineStateTag({ state }: { state: string }) {
  const cfg = STATES[state] ?? {
    color: "default",
    icon: null,
    text: state || "Unknown",
  };
  return (
    <Tag color={cfg.color} icon={cfg.icon} style={{ margin: 0 }} aria-label={`State: ${cfg.text}`}>
      {cfg.text}
    </Tag>
  );
}
