// Prefer a runtime-injected base URL (set by ui/docker-entrypoint.sh from
// HYDRA_API_BASE_URL at container start) over the Vite build-time constant,
// so one built image can be deployed against different scheduler endpoints
// without a rebuild — needed for the Helm chart's "build once" story.
const runtimeApiBase = (window as Window & { __HYDRA_API_BASE__?: string }).__HYDRA_API_BASE__;
const API_BASE_RAW = (runtimeApiBase && runtimeApiBase.trim()) || import.meta.env.VITE_API_BASE_URL || "http://localhost:8000";
// The base may be a path on the UI's own host (e.g. "/api" behind the Helm chart's login proxy) or carry a path
// prefix, so it is resolved against the page and API paths are appended to it rather than replacing its path.
const API_BASE = new URL(API_BASE_RAW, window.location.origin).toString().replace(/\/+$/, "");

/** Where the UI sends API calls, for messages: the host (and any path prefix), without a trailing slash. */
export const API_BASE_LABEL = API_BASE.replace(/^https?:\/\//, "");

/** A call that never got an HTTP answer: the scheduler is down, unreachable, or blocked by the browser (CORS). */
export class ApiUnreachableError extends Error {
  constructor() {
    super(`Can't reach the Hydra scheduler at ${API_BASE_LABEL}`);
    this.name = "ApiUnreachableError";
  }
}

export function isApiUnreachable(error: unknown): boolean {
  return error instanceof ApiUnreachableError;
}

/**
 * Retry policy for queries. Most views poll every few seconds, and a poll restarts a query that is still retrying,
 * so react-query's default (3 retries over ~7 s) kept a failing query "loading" forever and its error never showed.
 * An unreachable scheduler is not retried at all (the next poll tries again); any other error is retried once.
 */
export function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  return !isApiUnreachable(error) && failureCount < 1;
}

export function apiUrl(path: string): URL {
  return new URL(API_BASE + (path.startsWith("/") ? path : `/${path}`));
}

const ACTIVE_DOMAIN_KEY = "hydra_domain";
export const AUTH_REQUIRED_EVENT = "hydra-auth-required";
export const AUTH_CHANGED_EVENT = "hydra-auth-changed";

// Older releases could persist the administrator credential under any domain.
// Purge the whole legacy map instead of guessing which entries are privileged.
// Credentials remain in memory only; a reload deliberately requires sign-in.
const tokens = new Map<string, string>();
let tokenPreference: "domain" | "admin" = "domain";
try {
  localStorage.removeItem("hydra_token_map");
  localStorage.removeItem("hydra_token_preference");
} catch {
  // Storage can be blocked by the browser. Never fall back to storing credentials.
}

function authChanged() {
  window.dispatchEvent(new CustomEvent(AUTH_CHANGED_EVENT));
}

export function setTokenForDomain(domain: string, token: string) {
  tokens.set(domain, token);
  authChanged();
}

export function setTokenPreference(preference: "domain" | "admin") {
  tokenPreference = preference;
  authChanged();
}

export function getTokenForDomain(domain: string): string | undefined {
  return tokens.get(domain);
}

export function hasTokenForDomain(domain: string): boolean {
  return Boolean(getTokenForDomain(domain));
}

export function getAdminToken(): string | undefined {
  return tokens.get("admin");
}

export function hasAnyToken(): boolean {
  return tokens.size > 0;
}

export function hasAuthContext(domain?: string): boolean {
  return getTokenContext(domain).source !== "none";
}

export function forgetToken(domain?: string) {
  if (!domain) {
    tokens.clear();
    tokenPreference = "domain";
  } else {
    tokens.delete(domain);
    if (domain === "admin") tokenPreference = "domain";
  }
  authChanged();
  if (!tokens.size) {
    window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT));
  }
}

export function setActiveDomain(domain: string) {
  localStorage.setItem(ACTIVE_DOMAIN_KEY, domain);
}

export function getActiveDomain(): string {
  return localStorage.getItem(ACTIVE_DOMAIN_KEY) || "prod";
}

type TokenContext =
  | { token: string; activeDomain: string; source: "domain" | "admin" }
  | { token?: undefined; activeDomain: string; source: "none" };

export function getTokenContext(domain?: string): TokenContext {
  const activeDomain = domain || getActiveDomain();
  const admin = getAdminToken();
  const domainToken = getTokenForDomain(activeDomain);
  if (tokenPreference === "admin" && admin) {
    return { token: admin, activeDomain, source: "admin" };
  }
  if (domainToken) {
    return { token: domainToken, activeDomain, source: "domain" };
  }
  return { activeDomain, source: "none" };
}

export function getEffectiveToken(domain?: string): string | undefined {
  return getTokenContext(domain).token;
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    if (res.status === 401) {
      window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT));
    }
    const detail = await res.json().catch(() => ({} as any));
    const rawDetail = detail?.detail;
    if (Array.isArray(rawDetail)) {
      const flat = rawDetail
        .map((item: any) => {
          if (typeof item === "string") return item;
          if (item?.msg) return String(item.msg);
          return JSON.stringify(item);
        })
        .join("; ");
      throw new Error(flat || res.statusText);
    }
    if (rawDetail && typeof rawDetail === "object") {
      throw new Error(JSON.stringify(rawDetail));
    }
    throw new Error(rawDetail ?? res.statusText);
  }
  return res.json();
}

async function request<T>(
  path: string, init?: RequestInit, auth?: { token: string; domain: string },
): Promise<T> {
  const headers = new Headers(init?.headers || {});
  const context = getTokenContext();
  const activeDomain = auth?.domain || context.activeDomain;
  const token = auth?.token || (path.startsWith("/admin/") ? getAdminToken() : context.token);
  if (token) headers.set("x-api-key", token);
  const url = apiUrl(path);
  if (!url.searchParams.has("domain")) {
    url.searchParams.set("domain", activeDomain);
  }
  let res: Response;
  try {
    res = await fetch(url.toString(), { ...init, headers, redirect: "error", referrerPolicy: "no-referrer" });
  } catch {
    // fetch only rejects when there is no HTTP response at all (network down, DNS, refused, CORS).
    throw new ApiUnreachableError();
  }
  return handleResponse<T>(res);
}

export const apiClient = {
  get: <T>(path: string) => request<T>(path),
  post: <T>(path: string, body: unknown) =>
    request<T>(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  postWithToken: <T>(path: string, body: unknown, auth: { token: string; domain: string }) =>
    request<T>(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }, auth),
  put: <T>(path: string, body: unknown) =>
    request<T>(path, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  delete: <T>(path: string) =>
    request<T>(path, {
      method: "DELETE",
    }),
};

async function requestWithExplicitToken(path: string, token: string, domain?: string): Promise<Response> {
  const headers = new Headers();
  headers.set("x-api-key", token);
  const url = apiUrl(path);
  if (domain && !url.searchParams.has("domain")) {
    url.searchParams.set("domain", domain);
  }
  return fetch(url.toString(), { headers, redirect: "error", referrerPolicy: "no-referrer" });
}

export async function validateDomainToken(domain: string, token: string): Promise<void> {
  const res = await requestWithExplicitToken("/jobs/", token, domain);
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    throw new Error(detail?.detail ?? "Invalid domain token");
  }
}

export async function validateAdminToken(token: string): Promise<void> {
  const res = await requestWithExplicitToken("/admin/domains", token);
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    throw new Error(detail?.detail ?? "Invalid admin token");
  }
}

function streamRequest(path: string, domain?: string) {
  const { token, activeDomain } = getTokenContext(domain);
  const headers = new Headers({ Accept: "text/event-stream" });
  if (token) headers.set("x-api-key", token);
  const url = apiUrl(path);
  url.searchParams.set("domain", activeDomain);
  return { headers, url, token };
}

export const streamUrl = () => streamRequest("/events/stream").url.toString();
export const runStreamUrl = (runId: string) => streamRequest(`/runs/${encodeURIComponent(runId)}/stream`).url.toString();

export type StreamMessage = { type: string; data: string };

/** Consume SSE with header authentication. Do not turn credentials into URLs or retry auth failures. */
export function subscribeToStream(
  path: string,
  onMessage: (message: StreamMessage) => void,
  options: { reconnect?: boolean; domain?: string; onRestart?: () => void } = {},
): () => void {
  let disposed = false;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;
  let retryMs = 1000;

  const connect = async () => {
    if (disposed) return;
    const { headers, url, token } = streamRequest(path, options.domain);
    if (!token) return;
    const current = new AbortController();
    controller = current;
    const signal = current.signal;
    try {
      const response = await fetch(url, {
        headers, signal, redirect: "error", cache: "no-store", referrerPolicy: "no-referrer",
      });
      if (signal.aborted || disposed) {
        await response.body?.cancel().catch(() => {});
        return;
      }
      if (response.status === 401) {
        window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT));
        return;
      }
      if (response.status >= 400 && response.status < 500) return;
      if (!response.ok || !response.body || !response.headers.get("content-type")?.includes("text/event-stream")) {
        throw new Error("stream unavailable");
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let eventName = "message";
      let lines: string[] = [];
      let eventSize = 0;
      const maxSize = 1024 * 1024;
      try {
        while (!signal.aborted) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          // Preserve an ending CR until the next chunk, when it may be CRLF.
          while (!signal.aborted) {
            const lineEnd = buffer.search(/[\r\n]/);
            if (lineEnd < 0 || (lineEnd === buffer.length - 1 && buffer[lineEnd] === "\r")) break;
            const line = buffer.slice(0, lineEnd);
            const ending = buffer.slice(lineEnd, lineEnd + 2) === "\r\n" ? 2 : 1;
            buffer = buffer.slice(lineEnd + ending);
            if (!line) {
              if (lines.length) {
                retryMs = 1000;
                onMessage({ type: eventName, data: lines.join("\n") });
              }
              eventName = "message";
              lines = [];
              eventSize = 0;
            } else if (line.startsWith("event:")) {
              eventName = line.slice(6).replace(/^ /, "") || "message";
            } else if (line.startsWith("data:")) {
              const content = line.slice(5).replace(/^ /, "");
              eventSize += content.length + 1;
              if (eventSize > maxSize) throw new Error("stream event exceeded bounds");
              lines.push(content);
            }
          }
          if (buffer.length > maxSize) throw new Error("stream line exceeded bounds");
        }
      } finally {
        await reader.cancel().catch(() => {});
        reader.releaseLock();
      }
    } catch {
      // Health/status polling still works; scheduler streams can reconnect.
    }
    if (!disposed && !signal.aborted && options.reconnect) {
      retry = setTimeout(connect, retryMs);
      retryMs = Math.min(retryMs * 2, 15000);
    }
  };

  const reset = () => {
    controller?.abort();
    clearTimeout(retry);
    retryMs = 1000;
    options.onRestart?.();
    void connect();
  };
  window.addEventListener(AUTH_CHANGED_EVENT, reset);
  void connect();
  return () => {
    disposed = true;
    clearTimeout(retry);
    controller?.abort();
    window.removeEventListener(AUTH_CHANGED_EVENT, reset);
  };
}
