'use client';

import { useCallback } from 'react';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { addressWithParam, readUrlParam } from '@/lib/urlParam';

// one value kept in the address, so a view can be linked and survives a reload. An unknown or missing value reads as the
// fallback and the fallback is never written, so the plain page keeps a plain address. The page that calls this sits inside a
// suspense boundary, as useSearchParams needs.
export function useUrlParam<T extends string>(name: string, fallback: T, allowed: readonly T[]): [T, (value: T) => void] {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const value = readUrlParam(params.get(name), fallback, allowed);
  const set = useCallback(
    (next: T) => {
      router.replace(addressWithParam(pathname, params.toString(), name, next, fallback), { scroll: false });
    },
    [fallback, name, params, pathname, router],
  );
  return [value, set];
}
