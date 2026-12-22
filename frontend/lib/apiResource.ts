// the decisions behind hooks/useApiResource.ts, kept apart from React so the tests can load them: what is stored when a read answers
// or fails and what the page is shown for the current path and params. The hook owns the timers, the request and the state. No
// import, so the tests can load it.

export interface ResourceState<T> {
  key: string;
  attempt: number;
  data: T | null;
  error: string | null;
  errorRef?: string | null;
  total: number | null;
  updatedAt: number | null;
}

export interface ResourceView<T> {
  data: T | null;
  error: string | null;
  errorRef: string | null;
  stale: boolean;
  loading: boolean;
  total: number | null;
  updatedAt: number | null;
}

// the key that tells one request from another: the path and its params
export function resourceKey(path: string | null, params: Record<string, unknown> | undefined): string {
  return `${path ?? ''}?${JSON.stringify(params ?? {})}`;
}

// the X-Total-Count header when the API sent a whole number that is not negative. Only digits count, so an empty or blank header gives
// null. lib/keysetList.ts reads the header through this too.
export function readTotal(headers: unknown): number | null {
  const raw = (headers as { get?: (name: string) => unknown } | undefined)?.get?.('x-total-count') ?? (headers as Record<string, unknown> | undefined)?.['x-total-count'];
  const n = typeof raw === 'string' ? (/^\d+$/.test(raw.trim()) ? Number(raw) : Number.NaN) : typeof raw === 'number' ? raw : Number.NaN;
  return Number.isSafeInteger(n) && n >= 0 ? n : null;
}

export function succeeded<T>(key: string, attempt: number, data: T, headers: unknown, now: number): ResourceState<T> {
  return { key, attempt, data, error: null, total: readTotal(headers), updatedAt: now };
}

// a failed read keeps the data, the total and the time of the last answer for the same key, so an error shows beside the stale list
// and not in place of it. A failure for a new key starts empty.
export function failed<T>(prev: ResourceState<T> | null, key: string, attempt: number, error: string, errorRef: string | null): ResourceState<T> {
  const same = prev && prev.key === key ? prev : null;
  return { key, attempt, data: same ? same.data : null, error, errorRef, total: same ? same.total : null, updatedAt: same ? same.updatedAt : null };
}

// what the page sees. With keepPrevious the last answer for an older key stays on screen (marked stale) until the new one lands and
// the page is not told it is loading.
export function resourceView<T>(state: ResourceState<T> | null, key: string, attempt: number, opts: { enabled: boolean; path: string | null; keepPrevious: boolean }): ResourceView<T> {
  const current = state && state.key === key ? state : null;
  const shown = current ?? (opts.keepPrevious && state ? state : null);
  const loading = opts.enabled && opts.path !== null && (current === null || current.attempt !== attempt);
  return {
    data: shown?.data ?? null,
    error: current?.error ?? null,
    errorRef: current?.errorRef ?? null,
    stale: current === null && shown !== null,
    loading: loading && !(opts.keepPrevious && shown !== null),
    total: shown?.total ?? null,
    updatedAt: shown?.updatedAt ?? null,
  };
}
