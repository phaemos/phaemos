import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';
import { resetConsentForTests } from '@/lib/consent';

// each test starts from an empty page and empty storage, so no state leaks from one to the next
afterEach(() => {
  cleanup();
  resetConsentForTests();
  window.localStorage.clear();
  window.sessionStorage.clear();
  for (const part of document.cookie.split(';')) {
    const name = part.split('=')[0].trim();
    if (name) document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
  }
  document.head.querySelectorAll('script').forEach((s) => s.remove());
  document.body.querySelectorAll('script').forEach((s) => s.remove());
});
