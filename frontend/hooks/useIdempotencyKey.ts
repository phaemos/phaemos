'use client';

import { useState } from 'react';
import { createKeyHolder } from '@/lib/idempotency';

// one Idempotency-Key for each submission of a create form. The key is made the first time it is asked for after the form opens (or after
// the last create worked) and the same key goes with every retry of that submission, so a double click or a retry after a time-out cannot
// make two. The rules live in lib/idempotency.ts (createKeyHolder). The holder is made once for the component and returned as it is, so
// the object and its keyFor and renew keep one identity across renders.
export function useIdempotencyKey() {
  const [holder] = useState(() => createKeyHolder());
  return holder;
}
