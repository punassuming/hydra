import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useQuery } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { ApiUnreachableError, shouldRetryQuery } from "../api/client";
import { ConnectionBanner } from "../components/ConnectionBanner";
import { renderWithProviders } from "../test/utils";

function Probe({ fetcher, queryKey = "probe" }: { fetcher: () => Promise<unknown>; queryKey?: string }) {
  useQuery({ queryKey: [queryKey], queryFn: fetcher });
  return null;
}

describe("ConnectionBanner", () => {
  it("says the scheduler can't be reached when a call gets no answer", async () => {
    renderWithProviders(
      <>
        <ConnectionBanner />
        <Probe fetcher={() => Promise.reject(new ApiUnreachableError())} />
      </>,
    );
    await waitFor(() => expect(screen.getByText(/Can't reach the Hydra scheduler at/)).toBeInTheDocument());
    expect(screen.getByText(/may be missing or out of date/)).toBeInTheDocument();
  });

  it("names the error when the scheduler answers with one", async () => {
    renderWithProviders(
      <>
        <ConnectionBanner />
        <Probe fetcher={() => Promise.reject(new Error("database unavailable"))} />
      </>,
    );
    await waitFor(() => expect(screen.getByText("1 part of this page couldn't be loaded")).toBeInTheDocument());
    expect(screen.getByText(/database unavailable/)).toBeInTheDocument();
  });

  it("shows nothing when every call succeeds", async () => {
    const fetcher = vi.fn().mockResolvedValue([]);
    renderWithProviders(
      <>
        <ConnectionBanner />
        <Probe fetcher={fetcher} />
      </>,
    );
    await waitFor(() => expect(fetcher).toHaveBeenCalled());
    expect(screen.queryByText(/couldn't be loaded|Can't reach/)).not.toBeInTheDocument();
  });

  it("tries again on request and goes away once the call succeeds", async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new ApiUnreachableError()).mockResolvedValue([]);
    renderWithProviders(
      <>
        <ConnectionBanner />
        <Probe fetcher={fetcher} />
      </>,
    );
    await waitFor(() => expect(screen.getByText(/Can't reach the Hydra scheduler/)).toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByText(/Can't reach the Hydra scheduler/)).not.toBeInTheDocument());
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("doesn't retry an unreachable scheduler and retries other errors once, so polling can't hide the error", () => {
    expect(shouldRetryQuery(0, new ApiUnreachableError())).toBe(false);
    expect(shouldRetryQuery(0, new Error("boom"))).toBe(true);
    expect(shouldRetryQuery(1, new Error("boom"))).toBe(false);
  });
});
