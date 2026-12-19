import { useSyncExternalStore } from "react";
import { Alert, Button } from "antd";
import { Query, useQueryClient } from "@tanstack/react-query";
import { API_BASE_LABEL, isApiUnreachable } from "../api/client";

/** Queries on screen (they have observers) whose last fetch failed. Data from an earlier success may still show. */
function failedQueries(queries: Query[]): Query[] {
  return queries.filter((q) => q.state.status === "error" && q.getObserversCount() > 0);
}

/**
 * One banner for the whole app when data could not be loaded, so a failed call never passes for "nothing here":
 * without it an unreachable scheduler showed 0 jobs and "No failed jobs recently".
 */
export function ConnectionBanner() {
  const queryClient = useQueryClient();
  const cache = queryClient.getQueryCache();
  // A summary string keeps the snapshot stable between cache events that change nothing we show.
  const summary = useSyncExternalStore(
    (onChange) => cache.subscribe(onChange),
    () => {
      const failed = failedQueries(cache.getAll());
      if (failed.length === 0) return "";
      const unreachable = failed.some((q) => isApiUnreachable(q.state.error));
      const first = failed.find((q) => !isApiUnreachable(q.state.error))?.state.error;
      const detail = first instanceof Error ? first.message : "";
      return JSON.stringify({ count: failed.length, unreachable, detail });
    },
  );
  if (!summary) return null;
  const { count, unreachable, detail } = JSON.parse(summary) as { count: number; unreachable: boolean; detail: string };

  const retry = () =>
    queryClient.refetchQueries({ predicate: (q) => q.state.status === "error" && q.getObserversCount() > 0 });

  const message = unreachable
    ? `Can't reach the Hydra scheduler at ${API_BASE_LABEL}`
    : `${count} ${count === 1 ? "part" : "parts"} of this page couldn't be loaded`;
  const description = unreachable
    ? "Numbers and lists on this page may be missing or out of date."
    : detail
      ? `The scheduler answered with an error: ${detail}`
      : "The scheduler answered with an error. What you see may be incomplete.";

  return (
    <Alert
      type="error"
      showIcon
      banner
      message={message}
      description={description}
      action={
        <Button size="small" onClick={retry}>
          Try again
        </Button>
      }
    />
  );
}
