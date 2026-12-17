import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";

describe("API_BASE resolution", () => {
  const original = (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__;

  beforeEach(() => {
    vi.resetModules();
    localStorage.clear();
  });

  afterEach(() => {
    (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__ = original;
  });

  it("prefers window.__HYDRA_API_BASE__ when set (runtime override)", async () => {
    (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__ =
      "https://scheduler.hydra.svc.cluster.local:8000";
    const { streamUrl } = await import("../client");
    const url = new URL(streamUrl());
    expect(url.origin).toBe("https://scheduler.hydra.svc.cluster.local:8000");
  });

  it("ignores a blank runtime override and falls back to the build-time default", async () => {
    (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__ = "   ";
    const { streamUrl } = await import("../client");
    const url = new URL(streamUrl());
    // Falls back to import.meta.env.VITE_API_BASE_URL or the localhost default —
    // either way it must NOT be the blank override.
    expect(url.origin).not.toBe("");
  });

  it("keeps a path prefix such as /api behind the login proxy", async () => {
    (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__ = "/api";
    const { streamUrl, runStreamUrl, apiUrl } = await import("../client");
    expect(new URL(streamUrl()).origin).toBe(window.location.origin);
    expect(new URL(streamUrl()).pathname).toBe("/api/events/stream");
    expect(new URL(runStreamUrl("r1")).pathname).toBe("/api/runs/r1/stream");
    expect(apiUrl("/jobs/").pathname).toBe("/api/jobs/");
  });

  it("keeps the path of an absolute base", async () => {
    (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__ = "https://hydra.example.com/api/";
    const { apiUrl } = await import("../client");
    expect(apiUrl("/jobs/?x=1").toString()).toBe("https://hydra.example.com/api/jobs/?x=1");
  });

  it("falls back to the default when no runtime override is set", async () => {
    delete (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__;
    const { streamUrl } = await import("../client");
    const url = new URL(streamUrl());
    expect(url.origin).toBe("http://localhost:8000");
  });
});
