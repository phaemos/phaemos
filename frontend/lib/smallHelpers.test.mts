// run with `npm test`, which uses the Node test runner with type stripping.
// the small helpers with no other home: error sentences, units, node names, the analytics call and the contact form's mark.
import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { AxiosError, AxiosHeaders } from 'axios';
import { describeApiError } from './apiError.ts';
import { formatReading, NBSP, tieUnit } from './units.ts';
import { NODE_TYPES, nodeTypeLabel } from './nodeTypes.ts';
import { track } from './analytics.ts';
import { markContactSent, readContactSent } from './contactSent.ts';
import { installBrowser, type Browser } from './fakeBrowser.mts';

let b: Browser | null = null;
afterEach(() => {
  b?.restore();
  b = null;
  delete (globalThis as { window?: unknown }).window;
});

// ---- describeApiError ----

function failed(status?: number): AxiosError {
  const config = { headers: new AxiosHeaders() };
  if (status === undefined) return new AxiosError('Network Error', AxiosError.ERR_NETWORK, config as never, {});
  return new AxiosError(`Request failed with status code ${status}`, AxiosError.ERR_BAD_RESPONSE, config as never, {}, { status, statusText: '', headers: {}, config: config as never, data: null });
}

test('each status gets its own plain sentence and the library message never shows', () => {
  assert.equal(describeApiError(failed()), 'Could not reach the server. Check your connection and try again.');
  assert.match(describeApiError(failed(403)), /^Your account is not allowed/);
  assert.equal(describeApiError(failed(404), 'The machine'), 'The machine could not be found. It may have been removed or you may not have access to it.');
  assert.equal(describeApiError(failed(422), 'The rule'), 'The rule was not accepted. Check the address or the values you entered and try again.');
  assert.equal(describeApiError(failed(429)), 'Too many requests. Wait a moment and try again.');
  assert.equal(describeApiError(failed(500)), 'The server had a problem with that. Try again in a moment.');
  assert.equal(describeApiError(failed(503)), 'The server had a problem with that. Try again in a moment.');
  for (const s of [400, 401, 409]) assert.equal(describeApiError(failed(s)), 'The request did not complete. Try again.', String(s));
  for (const s of [undefined, 403, 404, 500]) assert.doesNotMatch(describeApiError(failed(s)), /status code|Network Error/);
});

test('an error that is not from axios gets the general sentence', () => {
  assert.equal(describeApiError(new Error('boom'), 'The export'), 'The export did not complete. Try again.');
  assert.equal(describeApiError('text'), 'The request did not complete. Try again.');
  assert.equal(describeApiError(null), 'The request did not complete. Try again.');
});

// ---- units ----

test('formatReading joins a number and its unit with a non-breaking space', () => {
  assert.equal(NBSP, '\u00a0');
  assert.equal(formatReading(23.45, '°C'), `23.4${NBSP}°C`);
  assert.equal(formatReading(1013.25, 'hPa', 0), `1013${NBSP}hPa`);
  assert.equal(formatReading(0.1234, 'g', 2), `0.12${NBSP}g`);
});

test('a percent sign follows its number directly and no unit is no space', () => {
  assert.equal(formatReading(45.04, '%'), '45.0%');
  assert.equal(formatReading(3, ''), '3.0');
});

test('a missing value is a dash with no unit', () => {
  for (const v of [null, undefined, Number.NaN]) assert.equal(formatReading(v, '°C'), '-');
});

test('tieUnit joins units written with an ordinary space and leaves other words alone', () => {
  assert.equal(tieUnit('Temperature 38.7 °C over 30 °C'), `Temperature 38.7${NBSP}°C over 30${NBSP}°C`);
  assert.equal(tieUnit('5 min and 12 s'), `5${NBSP}min and 12${NBSP}s`);
  assert.equal(tieUnit('3  mA'), `3${NBSP}mA`);
  assert.equal(tieUnit('5 machines and 2 sensors'), '5 machines and 2 sensors');
  assert.equal(tieUnit('version 2 V2'), 'version 2 V2');
});

// ---- nodeTypes ----

test('every known node type has its plain name and anything else is shown as stored', () => {
  assert.deepEqual(NODE_TYPES.map((n) => n.value), ['esp32', 'stm32', 'nano', 'pico_w']);
  assert.equal(nodeTypeLabel('pico_w'), 'Pico 2 W ambient node');
  assert.equal(nodeTypeLabel('esp32'), 'ESP32 hub');
  assert.equal(nodeTypeLabel('custom rig'), 'custom rig');
  assert.equal(nodeTypeLabel(''), 'Not set');
  assert.equal(nodeTypeLabel(null), 'Not set');
  assert.equal(nodeTypeLabel(undefined), 'Not set');
});

// ---- analytics ----

test('track does nothing on the server or before the tag is on the page', () => {
  assert.doesNotThrow(() => track('docs_opened'));
  (globalThis as { window?: unknown }).window = {};
  assert.doesNotThrow(() => track('docs_opened'));
});

test('track sends one event with its fixed words once the tag is there', () => {
  const calls: unknown[][] = [];
  (globalThis as { window?: unknown }).window = { gtag: (...args: unknown[]) => calls.push(args) };
  track('repository_opened', { place: 'footer' });
  track('contact_message_sent');
  assert.deepEqual(calls, [['event', 'repository_opened', { place: 'footer' }], ['event', 'contact_message_sent', {}]]);
});

test('a tag that throws never breaks the page', () => {
  (globalThis as { window?: unknown }).window = { gtag: () => { throw new Error('blocked'); } };
  assert.doesNotThrow(() => track('docs_opened'));
});

// ---- contactSent ----

test('a mark made in this tab is read as a real send for ten minutes', () => {
  b = installBrowser();
  const now = Date.now();
  markContactSent();
  assert.equal(readContactSent(now), true);
  assert.equal(readContactSent(now + 9 * 60 * 1000), true);
  assert.equal(readContactSent(now + 11 * 60 * 1000), false);
});

test('no mark, a mark that is not a time or blocked storage is not a send', () => {
  b = installBrowser();
  assert.equal(readContactSent(), false, 'a direct visit');
  b.sessionStorage.setItem('phaemos-contact-sent', 'nonsense');
  assert.equal(readContactSent(), false);
  b.sessionStorage.setItem('phaemos-contact-sent', '0');
  assert.equal(readContactSent(), false);
  b.sessionStorage.blocked = true;
  assert.doesNotThrow(() => markContactSent());
  assert.equal(readContactSent(), false);
});
