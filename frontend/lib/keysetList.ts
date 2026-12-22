// the decisions behind hooks/useKeysetList.ts, kept apart from React so the tests can load them: how a refreshed first page and an
// older page change what is held, whether another page may be asked for and what the page is shown. The paging rules themselves are in
// lib/keyset.ts. The hook owns the timers, the requests and the state.
import { mergeFirstPage, nextCursor } from './keyset.ts';
import { readTotal } from './apiResource.ts';

export interface KeysetState<T> {
  key: string;
  items: T[];
  cursor: string | null;
  done: boolean;
  total: number | null;
  updatedAt: number;
}

export interface KeysetError {
  key: string;
  text: string;
  ref: string | null;
}

interface HeaderReader {
  get?: (name: string) => unknown;
}

export function headerOf(headers: unknown, name: string): unknown {
  return (headers as HeaderReader | undefined)?.get?.(name);
}

// a first page has answered. For the same list it is joined to the older pages already read (lib/keyset.ts), which keep their cursor
// and end; a new list starts from this page alone. A total that is missing or not a whole number (readTotal) keeps the one already known.
export function withFirstPage<T extends { id: string }>(
  prev: KeysetState<T> | null,
  key: string,
  data: unknown,
  headers: unknown,
  cursorOf: (item: T) => string,
  pageSize: number,
  now: number,
): KeysetState<T> {
  const page = (Array.isArray(data) ? data : []) as T[];
  const header = headerOf(headers, 'x-next-before');
  const total = readTotal(headers);
  const old = prev && prev.key === key ? prev : null;
  const merged = old ? mergeFirstPage(page, old.items, cursorOf, pageSize) : null;
  const keep = Boolean(merged && merged.keptOlder && old);
  return {
    key,
    items: merged ? merged.items : page,
    cursor: keep && old ? old.cursor : nextCursor(header, page.length, pageSize),
    done: keep && old ? old.done : page.length < pageSize,
    total: total ?? old?.total ?? null,
    updatedAt: now,
  };
}

// an older page has answered. Rows already held are not listed twice. An answer for a list that is no longer shown changes nothing.
export function withOlderPage<T extends { id: string }>(prev: KeysetState<T> | null, key: string, data: unknown, headers: unknown, pageSize: number): KeysetState<T> | null {
  if (!prev || prev.key !== key) return prev;
  const page = (Array.isArray(data) ? data : []) as T[];
  const have = new Set(prev.items.map((i) => i.id));
  return { ...prev, items: [...prev.items, ...page.filter((i) => !have.has(i.id))], cursor: nextCursor(headerOf(headers, 'x-next-before'), page.length, pageSize), done: page.length < pageSize };
}

// the cursor to ask for the next older page with or null when there is none to ask for
export function moreCursor<T>(state: KeysetState<T> | null, key: string): string | null {
  if (!state || state.key !== key || state.done || !state.cursor) return null;
  return state.cursor;
}

export function keysetView<T>(state: KeysetState<T> | null, error: KeysetError | null, key: string, enabled: boolean) {
  const cur = state && state.key === key ? state : null;
  const err = error && error.key === key ? error : null;
  return {
    items: cur?.items ?? [],
    error: err?.text ?? null,
    errorRef: err?.ref ?? null,
    loading: enabled && cur === null && err === null,
    hasMore: cur ? !cur.done : false,
    total: cur?.total ?? null,
    updatedAt: cur?.updatedAt ?? null,
  };
}
