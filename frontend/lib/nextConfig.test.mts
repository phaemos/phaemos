// run with `npm test`, which uses the Node test runner with type stripping.
// checkApiUrl from next.config.mjs: a production build bakes the API address into the browser bundle, so it must be https unless
// ALLOW_INSECURE_API_URL=1 says a local test build means it.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { PHASE_DEVELOPMENT_SERVER, PHASE_PRODUCTION_BUILD, PHASE_PRODUCTION_SERVER } from 'next/constants.js';
import nextConfig, { checkApiUrl } from '../next.config.mjs';

test('a production build with an https address goes ahead', () => {
  assert.doesNotThrow(() => checkApiUrl('https://api.example.test', PHASE_PRODUCTION_BUILD, undefined));
  assert.doesNotThrow(() => checkApiUrl('HTTPS://API.EXAMPLE.TEST', PHASE_PRODUCTION_BUILD, undefined));
});

test('a production build with no address stops and says how to fix it', () => {
  for (const value of [undefined, '']) {
    assert.throws(() => checkApiUrl(value, PHASE_PRODUCTION_BUILD, undefined), /NEXT_PUBLIC_API_URL is not set.*ALLOW_INSECURE_API_URL=1/);
  }
});

test('a production build with an address that is not https stops and names it', () => {
  for (const value of ['http://api.example.test', 'http://placeholder', 'api.example.test', 'ftp://api.example.test', ' https://api.example.test']) {
    assert.throws(() => checkApiUrl(value, PHASE_PRODUCTION_BUILD, undefined), (e: Error) => e.message.includes(`is ${value}, which is not https`), value);
  }
});

test('ALLOW_INSECURE_API_URL=1 lets a test build through and no other value does', () => {
  assert.doesNotThrow(() => checkApiUrl('http://placeholder', PHASE_PRODUCTION_BUILD, '1'));
  assert.doesNotThrow(() => checkApiUrl(undefined, PHASE_PRODUCTION_BUILD, '1'));
  for (const allow of ['true', 'yes', '0', '']) {
    assert.throws(() => checkApiUrl('http://placeholder', PHASE_PRODUCTION_BUILD, allow), /not https/, allow);
  }
});

test('every other phase is not checked', () => {
  for (const phase of [PHASE_DEVELOPMENT_SERVER, PHASE_PRODUCTION_SERVER, 'phase-test']) {
    assert.doesNotThrow(() => checkApiUrl(undefined, phase, undefined), phase);
    assert.doesNotThrow(() => checkApiUrl('http://localhost:8000', phase, undefined), phase);
  }
});

test('the config runs the check itself and bakes in the address it checked', () => {
  const saved = { url: process.env.NEXT_PUBLIC_API_URL, allow: process.env.ALLOW_INSECURE_API_URL };
  try {
    process.env.NEXT_PUBLIC_API_URL = 'http://checked.example.test';
    delete process.env.ALLOW_INSECURE_API_URL;
    assert.throws(() => nextConfig(PHASE_PRODUCTION_BUILD), /not https/);
    process.env.ALLOW_INSECURE_API_URL = '1';
    const config = nextConfig(PHASE_PRODUCTION_BUILD);
    assert.equal(config.output, 'standalone');
    // set after this file loaded the config, so only a read at call time sees it
    assert.equal(config.env?.NEXT_PUBLIC_API_URL, 'http://checked.example.test');
    delete process.env.NEXT_PUBLIC_API_URL;
    assert.equal(nextConfig(PHASE_DEVELOPMENT_SERVER).env?.NEXT_PUBLIC_API_URL, 'http://localhost:8000', 'the development default');
  } finally {
    for (const [k, v] of [['NEXT_PUBLIC_API_URL', saved.url], ['ALLOW_INSECURE_API_URL', saved.allow]] as const) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  }
});
