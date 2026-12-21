import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { JobsDashboard } from "../components/JobsDashboard";
import { renderWithProviders } from "../test/utils";

const mockOverview = vi.fn();
const mockHistory = vi.fn();

vi.mock("../api/jobs", () => ({
  fetchDashboardSummary: () => mockOverview(),
  fetchHistory: () => mockHistory(),
}));

describe("JobsDashboard", () => {
  it("shows dashes, not zeros, when the numbers couldn't be loaded", async () => {
    mockOverview.mockRejectedValue(new Error("unreachable"));
    mockHistory.mockRejectedValue(new Error("unreachable"));
    renderWithProviders(<JobsDashboard />);
    await waitFor(() => expect(screen.getByText("Recent runs couldn't be loaded")).toBeInTheDocument());
    expect(screen.queryByText("No failed jobs recently")).not.toBeInTheDocument();
    expect(screen.getAllByText("–").length).toBe(4);
  });

  it("shows real zeros when there is genuinely nothing yet", async () => {
    mockOverview.mockResolvedValue({ total_jobs: 0, failed_runs: 0, running_runs: 0, success_rate: 0 });
    mockHistory.mockResolvedValue({ items: [] });
    renderWithProviders(<JobsDashboard />);
    await waitFor(() => expect(screen.getByText("No failed jobs recently")).toBeInTheDocument());
    expect(screen.queryByText("–")).not.toBeInTheDocument();
  });
});
