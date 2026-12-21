import { useEffect, useState } from "react";
import { SchedulerEvent } from "../types";
import { subscribeToStream } from "../api/client";
import { useActiveDomain } from "../context/ActiveDomainContext";

export function useSchedulerEvents(limit = 50) {
  const [events, setEvents] = useState<SchedulerEvent[]>([]);
  const { domain } = useActiveDomain();

  useEffect(() => {
    setEvents([]);
    return subscribeToStream("/events/stream", (evt) => {
      if (evt.type !== "message") return;
      try {
        const parsed = JSON.parse(evt.data) as SchedulerEvent;
        const evDomain = (parsed?.payload as any)?.domain;
        if (domain && evDomain && evDomain !== domain) {
          return;
        }
        setEvents((prev) => {
          const next = [parsed, ...prev];
          return next.slice(0, limit);
        });
      } catch (err) {
        console.error("failed to parse event", err);
      }
    }, { domain, reconnect: true, onRestart: () => setEvents([]) });
  }, [limit, domain]);

  return events;
}
