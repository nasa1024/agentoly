"use client";

import { useCallback, useEffect, useRef, useState } from "react";

export type ResourceState = {
  data: unknown;
  loading: boolean;
  error: string | null;
  refreshedAt: Date | null;
  refresh: () => Promise<void>;
};

export function useResource(path: string, intervalMs = 15_000): ResourceState {
  const [data, setData] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshedAt, setRefreshedAt] = useState<Date | null>(null);
  const active = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const response = await fetch(`/api/bff/${path}`, { cache: "no-store" });
      const payload: unknown = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" ? JSON.stringify(payload) : response.statusText;
        throw new Error(`${response.status} ${detail}`);
      }
      if (active.current) {
        setData(payload);
        setError(null);
        setRefreshedAt(new Date());
      }
    } catch (cause) {
      if (active.current) setError(cause instanceof Error ? cause.message : "Upstream unavailable");
    } finally {
      if (active.current) setLoading(false);
    }
  }, [path]);

  useEffect(() => {
    active.current = true;
    void refresh();
    const timer = window.setInterval(() => void refresh(), intervalMs);
    return () => {
      active.current = false;
      window.clearInterval(timer);
    };
  }, [intervalMs, refresh]);

  return { data, loading, error, refreshedAt, refresh };
}

export async function mutate(path: string, body: unknown): Promise<unknown> {
  const response = await fetch(`/api/bff/${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": crypto.randomUUID(),
    },
    body: JSON.stringify(body),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(JSON.stringify(payload ?? { status: response.status }));
  return payload;
}

