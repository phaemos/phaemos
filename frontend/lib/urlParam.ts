// the decisions behind hooks/useUrlParam.ts, kept apart from React and the router so the tests can load them. One value is kept in the
// address so a view can be linked and survives a reload. An unknown or missing value reads as the fallback and the fallback is never
// written, so the plain page keeps a plain address. No import, so the tests can load it.

export function readUrlParam<T extends string>(raw: string | null, fallback: T, allowed: readonly T[]): T {
  return (allowed as readonly string[]).includes(raw ?? '') ? (raw as T) : fallback;
}

// the address to replace the current one with when the value changes. Every other parameter is kept as it was.
export function addressWithParam(pathname: string, search: string, name: string, next: string, fallback: string): string {
  const q = new URLSearchParams(search);
  if (next === fallback) q.delete(name);
  else q.set(name, next);
  const s = q.toString();
  return s ? `${pathname}?${s}` : pathname;
}
