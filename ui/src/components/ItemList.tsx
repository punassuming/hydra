import type { Key, ReactNode } from "react";
import { Empty, Listy, Skeleton, Typography } from "antd";

/**
 * A plain list built on antd 6's `Listy`, which replaces the deprecated `List` (removed in antd 7).
 * `Listy` only draws rows, so this adds what the UI used from `List`: a header, a loading state, an empty
 * state, clickable rows and the avatar / title / description / actions row layout (`ItemRow`).
 */
interface ItemListProps<T> {
  items: T[];
  rowKey: keyof T | ((item: T, index: number) => Key);
  renderItem: (item: T, index: number) => ReactNode;
  header?: ReactNode;
  loading?: boolean;
  emptyText?: ReactNode;
  /** Called when a row is clicked; rows for which `isClickable` returns false ignore clicks. */
  onItemClick?: (item: T) => void;
  isClickable?: (item: T) => boolean;
}

export function ItemList<T extends object>({
  items,
  rowKey,
  renderItem,
  header,
  loading = false,
  emptyText = "No data",
  onItemClick,
  isClickable = () => true,
}: ItemListProps<T>) {
  const clickable = (item: T) => Boolean(onItemClick) && isClickable(item);
  return (
    <div>
      {header && (
        <Typography.Text type="secondary" strong style={{ display: "block", padding: "8px 16px" }}>
          {header}
        </Typography.Text>
      )}
      {loading && items.length === 0 ? (
        <Skeleton active paragraph={{ rows: 3 }} style={{ padding: "12px 16px" }} />
      ) : items.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText} />
      ) : (
        <Listy<T>
          items={items}
          rowKey={rowKey}
          rowHoverable={Boolean(onItemClick)}
          itemRender={(item, index) =>
            clickable(item) ? (
              <div
                role="button"
                tabIndex={0}
                style={{ cursor: "pointer" }}
                onClick={() => onItemClick?.(item)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onItemClick?.(item);
                  }
                }}
              >
                {renderItem(item, index)}
              </div>
            ) : (
              renderItem(item, index)
            )
          }
        />
      )}
    </div>
  );
}

interface ItemRowProps {
  avatar?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
}

/** One row laid out as avatar, title over description, and actions on the right. */
export function ItemRow({ avatar, title, description, actions }: ItemRowProps) {
  return (
    <div style={{ display: "flex", alignItems: "flex-start", gap: 16 }}>
      {avatar && <div style={{ flex: "none" }}>{avatar}</div>}
      <div style={{ flex: 1, minWidth: 0 }}>
        <div>{title}</div>
        {description && <div style={{ marginTop: 4 }}>{description}</div>}
      </div>
      {actions && <div style={{ flex: "none", alignSelf: "center" }}>{actions}</div>}
    </div>
  );
}
