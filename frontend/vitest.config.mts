import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';

// component tests only: React components rendered in jsdom with Testing Library. The pure logic tests in lib/ stay on
// node --test (npm test) and the browser tests in e2e/ run under Playwright, so neither is picked up here.
export default defineConfig({
  resolve: {
    alias: { '@': fileURLToPath(new URL('./', import.meta.url)) },
  },
  // the dashboard compiles JSX with the automatic runtime, so the tests do too and no component needs to import React
  oxc: { jsx: { runtime: 'automatic' } },
  test: {
    environment: 'jsdom',
    include: ['tests/components/**/*.test.tsx'],
    setupFiles: ['./tests/components/setup.ts'],
    // the 5 second default was met only just on a loaded machine. A real hang still fails, at 20 seconds
    testTimeout: 20_000,
    restoreMocks: true,
    unstubEnvs: true,
    unstubGlobals: true,
  },
});
