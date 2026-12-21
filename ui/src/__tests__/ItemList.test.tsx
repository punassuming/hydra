import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ItemList, ItemRow } from "../components/ItemList";

type Row = { id: string; label: string; runId?: string };

const rows: Row[] = [
  { id: "a", label: "first", runId: "run-1" },
  { id: "b", label: "second" },
];

describe("ItemList", () => {
  it("renders every item and the header", () => {
    render(<ItemList header="Nodes" items={rows} rowKey="id" renderItem={(row) => row.label} />);
    expect(screen.getByText("Nodes")).toBeInTheDocument();
    expect(screen.getByText("first")).toBeInTheDocument();
    expect(screen.getByText("second")).toBeInTheDocument();
  });

  it("shows the empty text when there are no items", () => {
    render(<ItemList items={[] as Row[]} rowKey="id" emptyText="Nothing here." renderItem={(row) => row.label} />);
    expect(screen.getByText("Nothing here.")).toBeInTheDocument();
  });

  it("shows a loading placeholder instead of the empty text while the first page loads", () => {
    render(<ItemList loading items={[] as Row[]} rowKey="id" emptyText="Nothing here." renderItem={(row) => row.label} />);
    expect(screen.queryByText("Nothing here.")).not.toBeInTheDocument();
  });

  it("calls onItemClick only for clickable rows, by mouse or keyboard", () => {
    const onItemClick = vi.fn();
    render(
      <ItemList
        items={rows}
        rowKey="id"
        onItemClick={onItemClick}
        isClickable={(row) => Boolean(row.runId)}
        renderItem={(row) => row.label}
      />,
    );
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(1);
    fireEvent.click(screen.getByText("first"));
    fireEvent.keyDown(buttons[0], { key: "Enter" });
    fireEvent.click(screen.getByText("second"));
    expect(onItemClick).toHaveBeenCalledTimes(2);
    expect(onItemClick).toHaveBeenCalledWith(rows[0]);
  });
});

describe("ItemRow", () => {
  it("shows the title, description and actions", () => {
    render(<ItemRow title="Run 1" description="took 2s" actions={<a href="/jobs/1">View Job</a>} />);
    expect(screen.getByText("Run 1")).toBeInTheDocument();
    expect(screen.getByText("took 2s")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View Job" })).toBeInTheDocument();
  });
});
