import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { forgetToken, setTokenForDomain } from "../api/client";
import { RunInspector } from "../components/RunInspector";
import { renderWithProviders } from "../test/utils";
import type { JobRun } from "../types";

const runningRun = {
  _id: "run-1",
  job_id: "job-1",
  status: "running",
  stdout: "",
  stderr: "",
} as unknown as JobRun;

describe("RunInspector live log streaming", () => {
  afterEach(() => {
    forgetToken();
    vi.unstubAllGlobals();
  });

  it("uses header authentication and renders named log events split across chunks", async () => {
    setTokenForDomain("prod", "domain-credential");
    const bytes = new TextEncoder().encode(
      ": keep-alive\r\nevent: log_chunk\r\ndata: " +
      JSON.stringify({ text: "streamed-line-from-server 📄\n", stream: "stdout" }) +
      "\r\n\r\n",
    );
    const fetchMock = vi.fn(async () => new Response(
      new ReadableStream({
        start(controller) {
          for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
          controller.close();
        },
      }),
      { headers: { "content-type": "text/event-stream" } },
    ));
    vi.stubGlobal("fetch", fetchMock);
    renderWithProviders(<RunInspector run={runningRun} open onClose={() => {}} />);
    expect((await screen.findAllByText(/streamed-line-from-server 📄/)).length).toBeGreaterThan(0);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [URL, RequestInit];
    expect(url.pathname).toBe("/runs/run-1/stream");
    expect(url.searchParams.has("token")).toBe(false);
    expect(new Headers(init.headers).get("x-api-key")).toBe("domain-credential");
  });
});
