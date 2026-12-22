'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import api from '@/lib/api';
import { describeApiError } from '@/lib/apiError';
import { requestIdOf } from '@/lib/apiCode';
import { noteResponse } from '@/lib/serverClock';
import { keysetView, moreCursor, withFirstPage, withOlderPage, type KeysetError, type KeysetState } from '@/lib/keysetList';
import { resourceKey } from '@/lib/apiResource';

interface Options<T> {
  params?: Record<string, string | number | boolean | undefined>;
  pageSize: number;
  // the cursor position of a row, `<ISO time>,<id>` as the API writes it in X-Next-Before. It is how a refreshed first page is joined to the
  // older pages already loaded.
  cursorOf: (item: T) => string;
  intervalMs?: number;
  what?: string;
  enabled?: boolean;
}

export interface KeysetList<T> {
  items: T[];
  error: string | null;
  errorRef: string | null;
  // true until the first page answers
  loading: boolean;
  loadingMore: boolean;
  // false once a page has come back short
  hasMore: boolean;
  loadMore: () => void;
  retry: () => void;
  // X-Total-Count of the first page when the route sends one
  total: number | null;
  updatedAt: number | null;
}

// a list read by keyset paging: the first page, then `before=<cursor>` for each older page until one comes back short. A row that
// arrives live goes to the front and cannot shift the pages already read. The first page is refreshed on an interval and joined to the
// older pages (lib/keyset.ts), so a row that has left the list (an alert resolved) leaves it and no row is ever listed twice.
export function useKeysetList<T extends { id: string }>(path: string, { params, pageSize, cursorOf, intervalMs, what, enabled = true }: Options<T>): KeysetList<T> {
  const key = resourceKey(path, params);
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<KeysetState<T> | null>(null);
  const [error, setError] = useState<KeysetError | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const latest = useRef({ params, cursorOf, what, state });
  useEffect(() => {
    latest.current = { params, cursorOf, what, state };
  });

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let inFlight = false;
    const controller = new AbortController();
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const sentAt = Date.now();
        const res = await api.get<T[]>(path, { params: { ...latest.current.params, limit: pageSize }, timeout: 20_000, signal: controller.signal });
        noteResponse(res.headers as never, res.data, sentAt, Date.now());
        if (!alive) return;
        const at = Date.now();
        setState((prev) => withFirstPage(prev, key, res.data, res.headers, latest.current.cursorOf, pageSize, at));
        setError(null);
      } catch (err) {
        if (alive) setError({ key, text: describeApiError(err, latest.current.what), ref: requestIdOf(err) ?? null });
      } finally {
        inFlight = false;
      }
    };
    load();
    if (!intervalMs) return () => { alive = false; controller.abort(); };
    const id = setInterval(() => { if (document.visibilityState === 'visible') load(); }, intervalMs);
    return () => { alive = false; controller.abort(); clearInterval(id); };
  }, [path, key, attempt, intervalMs, enabled, pageSize]);

  const loadMore = useCallback(async () => {
    const cursor = moreCursor(latest.current.state, key);
    if (!cursor) return;
    setLoadingMore(true);
    try {
      const res = await api.get<T[]>(path, { params: { ...latest.current.params, limit: pageSize, before: cursor }, timeout: 20_000 });
      setState((prev) => withOlderPage(prev, key, res.data, res.headers, pageSize));
      setError(null);
    } catch (err) {
      setError({ key, text: describeApiError(err, latest.current.what), ref: requestIdOf(err) ?? null });
    } finally {
      setLoadingMore(false);
    }
  }, [key, path, pageSize]);

  const retry = useCallback(() => setAttempt((a) => a + 1), []);
  return { ...keysetView(state, error, key, enabled), loadingMore, loadMore, retry };
}
