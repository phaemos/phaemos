// run with `npm test`, which uses the Node test runner with type stripping.
// the decisions the data hooks make, taken out of React into lib so they run here with no DOM: useApiResource (lib/apiResource.ts),
// useKeysetList (lib/keysetList.ts), useWebSocketTelemetry (lib/liveStatus.ts, with lib/liveSocket.ts tested on its own),
// useIdempotencyKey (createKeyHolder in lib/idempotency.ts) and useUrlParam (lib/urlParam.ts).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { failed, readTotal, resourceKey, resourceView, succeeded, type ResourceState } from './apiResource.ts';
import { keysetView, moreCursor, withFirstPage, withOlderPage, type KeysetState } from './keysetList.ts';
import { liveStatusOf, STOPPED_REASONS, wsStatusOf } from './liveStatus.ts';
import { MAX_TRIES } from './liveSocket.ts';
import { createKeyHolder, validKey } from './idempotency.ts';
import { addressWithParam, readUrlParam } from './urlParam.ts';

// ---- useApiResource ----

const headers = (h: Record<string, string>) => ({ get: (n: string) => h[n.toLowerCase()] });

test('the key tells a path and its params apart', () => {
  assert.equal(resourceKey('/devices', { limit: 5 }), '/devices?{"limit":5}');
  assert.equal(resourceKey(null, undefined), '?{}');
  assert.notEqual(resourceKey('/devices', { limit: 5 }), resourceKey('/devices', { limit: 6 }));
});

test('readTotal takes a whole number that is not negative from either header shape', () => {
  assert.equal(readTotal(headers({ 'x-total-count': '42' })), 42);
  assert.equal(readTotal({ 'x-total-count': '7' }), 7);
  assert.equal(readTotal({ 'x-total-count': 0 }), 0);
  assert.equal(readTotal({ 'x-total-count': -3 }), null);
  assert.equal(readTotal({ 'x-total-count': 2.5 }), null);
  // spaces around the digits are dropped, as axios and fetch drop them from a header
  assert.equal(readTotal(headers({ 'x-total-count': ' 7 ' })), 7);
  // past 2^53 a number can no longer be held exactly, so it is not a total
  for (const bad of ['-1', '1.5', 'many', '', '   ', '1e3', '0x10', '9007199254740993']) assert.equal(readTotal(headers({ 'x-total-count': bad })), null, JSON.stringify(bad));
  assert.equal(readTotal(undefined), null);
  assert.equal(readTotal(headers({})), null);
});

test('an answer stores the data, the total and when it came', () => {
  const s = succeeded('k', 0, [1, 2], headers({ 'x-total-count': '9' }), 1000);
  assert.deepEqual(s, { key: 'k', attempt: 0, data: [1, 2], error: null, total: 9, updatedAt: 1000 });
});

test('a failed poll keeps the last answer for the same key beside the error', () => {
  const prev = succeeded('k', 0, ['row'], headers({ 'x-total-count': '3' }), 1000);
  const s = failed(prev, 'k', 0, 'Could not reach the server.', 'req-1');
  assert.deepEqual(s, { key: 'k', attempt: 0, data: ['row'], error: 'Could not reach the server.', errorRef: 'req-1', total: 3, updatedAt: 1000 });
});

test('a failure for a new key starts empty', () => {
  const prev = succeeded('old', 0, ['row'], headers({ 'x-total-count': '3' }), 1000);
  const s = failed(prev, 'new', 0, 'Nope.', null);
  assert.equal(s.data, null);
  assert.equal(s.total, null);
  assert.equal(s.updatedAt, null);
  assert.equal(failed(null, 'k', 0, 'Nope.', null).data, null);
});

const on = { enabled: true, path: '/devices', keepPrevious: false };

test('before the first answer the page is loading and shows nothing', () => {
  assert.deepEqual(resourceView(null, 'k', 0, on), { data: null, error: null, errorRef: null, stale: false, loading: true, total: null, updatedAt: null });
});

test('a disabled or pathless read is never loading', () => {
  assert.equal(resourceView(null, 'k', 0, { ...on, enabled: false }).loading, false);
  assert.equal(resourceView(null, 'k', 0, { ...on, path: null }).loading, false);
});

test('an answer for this key shows and is not loading. A retry loads again over it', () => {
  const s = succeeded('k', 0, ['a'], headers({ 'x-total-count': '1' }), 5);
  const v = resourceView(s, 'k', 0, on);
  assert.deepEqual([v.data, v.loading, v.total, v.updatedAt, v.stale], [['a'], false, 1, 5, false]);
  const retrying = resourceView(s, 'k', 1, on);
  assert.equal(retrying.loading, true);
  assert.deepEqual(retrying.data, ['a'], 'the rows stay while the retry runs');
});

test('an error for this key shows with its reference', () => {
  const v = resourceView(failed<string[]>(null, 'k', 0, 'Nope.', 'req-9'), 'k', 0, on);
  assert.equal(v.error, 'Nope.');
  assert.equal(v.errorRef, 'req-9');
  assert.equal(v.loading, false);
});

test('when the key changes the old answer is dropped unless keepPrevious holds it, marked stale', () => {
  const s: ResourceState<string[]> = failed(succeeded('old', 0, ['a'], headers({ 'x-total-count': '4' }), 5), 'old', 0, 'Old error.', 'req-old');
  const dropped = resourceView(s, 'new', 0, on);
  assert.deepEqual([dropped.data, dropped.loading, dropped.stale, dropped.error, dropped.errorRef, dropped.total, dropped.updatedAt], [null, true, false, null, null, null, null]);
  const kept = resourceView(s, 'new', 0, { ...on, keepPrevious: true });
  assert.deepEqual(kept.data, ['a']);
  assert.equal(kept.stale, true);
  assert.equal(kept.loading, false, 'the page is not told it is loading while it shows the earlier rows');
  // the earlier rows keep their own total and time ("Read N of M" stays true of the rows on screen)
  assert.equal(kept.total, 4);
  assert.equal(kept.updatedAt, 5);
  assert.equal(kept.error, null, 'an error from the old key is not shown for the new one');
  assert.equal(kept.errorRef, null, 'nor its reference');
});

test('with keepPrevious the first visit is loading and a retry over this key keeps its rows or its error on screen', () => {
  const keep = { ...on, keepPrevious: true };
  // nothing is held yet, so there is nothing to keep: the page shows its loading rows, not an empty or failed list
  const first = resourceView<string[]>(null, 'k', 0, keep);
  assert.deepEqual([first.data, first.loading, first.stale, first.error], [null, true, false, null]);
  // a retry after an error for this key: the error stays in place and the page is not told it is loading
  const err = failed<string[]>(null, 'k', 0, 'Nope.', 'req-1');
  const retry = resourceView(err, 'k', 1, keep);
  assert.deepEqual([retry.loading, retry.error, retry.errorRef, retry.stale], [false, 'Nope.', 'req-1', false]);
  // a retry over rows for this key keeps them too
  const rows = resourceView(succeeded('k', 0, ['a'], headers({}), 5), 'k', 1, keep);
  assert.deepEqual([rows.loading, rows.data], [false, ['a']]);
});

test('a resource read takes its total from each answer alone: a blank or missing header gives none', () => {
  // unlike a keyset list (below), an answer replaces the whole state, so a known total is not carried over
  const before = succeeded('k', 0, ['a'], headers({ 'x-total-count': '4' }), 1);
  assert.equal(before.total, 4);
  for (const h of [{ 'x-total-count': '' }, { 'x-total-count': ' ' }, {}]) assert.equal(succeeded('k', 1, ['a'], headers(h), 2).total, null, JSON.stringify(h));
});

// ---- useKeysetList ----

interface Row {
  id: string;
  at: string;
}
const r = (id: string, at: string): Row => ({ id, at });
const cursorOf = (x: Row) => `${x.at},${x.id}`;
const page = (h: Record<string, string> = {}) => headers(h);

test('a first page that is full carries the cursor for the next', () => {
  const s = withFirstPage<Row>(null, 'k', [r('c', '03'), r('b', '02')], page({ 'x-next-before': '02,b', 'x-total-count': '5' }), cursorOf, 2, 100);
  assert.deepEqual(s, { key: 'k', items: [r('c', '03'), r('b', '02')], cursor: '02,b', done: false, total: 5, updatedAt: 100 });
});

test('a short first page is the whole list', () => {
  const s = withFirstPage<Row>(null, 'k', [r('a', '01')], page({ 'x-next-before': 'ignored' }), cursorOf, 2, 100);
  assert.equal(s.cursor, null);
  assert.equal(s.done, true);
});

test('an answer that is not a list is an empty page', () => {
  const s = withFirstPage<Row>(null, 'k', { detail: 'odd' }, page(), cursorOf, 2, 100);
  assert.deepEqual(s.items, []);
  assert.equal(s.done, true);
});

test('a refreshed first page keeps the older pages already read with their cursor', () => {
  let s = withFirstPage<Row>(null, 'k', [r('d', '04'), r('c', '03')], page({ 'x-next-before': '03,c', 'x-total-count': '4' }), cursorOf, 2, 1);
  s = withOlderPage(s, 'k', [r('b', '02'), r('a', '01')], page({ 'x-next-before': '01,a' }), 2) as KeysetState<Row>;
  assert.equal(s.cursor, '01,a');
  // a new row arrives and d's alert is resolved: the fresh first page is e and c
  s = withFirstPage(s, 'k', [r('e', '05'), r('c', '03')], page({ 'x-next-before': '03,c' }), cursorOf, 2, 2);
  assert.deepEqual(s.items.map((x) => x.id), ['e', 'c', 'b', 'a']);
  assert.equal(s.cursor, '01,a', 'the cursor of the older pages is kept');
  assert.equal(s.total, 4, 'a missing total keeps the one known');
  assert.equal(s.updatedAt, 2);
});

test('a refreshed first page joined to older pages that reached the end keeps the end', () => {
  let s = withFirstPage<Row>(null, 'k', [r('d', '04'), r('c', '03')], page({ 'x-next-before': '03,c' }), cursorOf, 2, 1);
  s = withOlderPage(s, 'k', [r('b', '02')], page(), 2) as KeysetState<Row>;
  assert.equal(s.done, true);
  // the next poll answers a full first page that overlaps the rows held
  s = withFirstPage(s, 'k', [r('e', '05'), r('d', '04')], page({ 'x-next-before': '04,d' }), cursorOf, 2, 2);
  assert.deepEqual(s.items.map((x) => x.id), ['e', 'd', 'c', 'b']);
  // otherwise the list would offer older readings again with no cursor to ask for them
  assert.equal(s.done, true, 'still the end');
  assert.equal(moreCursor(s, 'k'), null);
  assert.equal(keysetView(s, null, 'k', true).hasMore, false);
});

test('a refreshed first page that is short ends the list, even with older pages held', () => {
  let s = withFirstPage<Row>(null, 'k', [r('d', '04'), r('c', '03')], page({ 'x-next-before': '03,c', 'x-total-count': '4' }), cursorOf, 2, 1);
  s = withOlderPage(s, 'k', [r('b', '02'), r('a', '01')], page({ 'x-next-before': '01,a' }), 2) as KeysetState<Row>;
  assert.deepEqual([s.cursor, s.done], ['01,a', false]);
  // most rows left the list (alerts resolved): the next poll answers one row, which is the whole list now
  s = withFirstPage(s, 'k', [r('e', '05')], page({ 'x-total-count': '1' }), cursorOf, 2, 2);
  assert.deepEqual(s.items.map((x) => x.id), ['e']);
  assert.deepEqual([s.cursor, s.done], [null, true], 'the old cursor and end are not kept');
  assert.equal(moreCursor(s, 'k'), null);
  assert.equal(keysetView(s, null, 'k', true).hasMore, false);
});

test('a list that a short page ended has no more to load', () => {
  const s = withFirstPage<Row>(null, 'k', [r('a', '01')], page(), cursorOf, 2, 1);
  assert.equal(keysetView(s, null, 'k', true).hasMore, false);
});

test('a refreshed total that is missing, blank, negative or not whole keeps the one known', () => {
  const rows = [r('d', '04'), r('c', '03')];
  const s = withFirstPage<Row>(null, 'k', rows, page({ 'x-next-before': '03,c', 'x-total-count': '5' }), cursorOf, 2, 1);
  for (const bad of ['-1', '1.5', '', ' ', 'many']) {
    assert.equal(withFirstPage(s, 'k', rows, page({ 'x-next-before': '03,c', 'x-total-count': bad }), cursorOf, 2, 2).total, 5, JSON.stringify(bad));
  }
  assert.equal(withFirstPage(s, 'k', rows, page({ 'x-next-before': '03,c', 'x-total-count': '0' }), cursorOf, 2, 2).total, 0, 'a real 0 replaces it');
});

test('a first page for a different list starts again', () => {
  const s = withFirstPage<Row>(null, 'old', [r('a', '01'), r('b', '00')], page({ 'x-next-before': '00,b', 'x-total-count': '9' }), cursorOf, 2, 1);
  const next = withFirstPage<Row>(s, 'new', [r('z', '09')], page(), cursorOf, 2, 2);
  assert.deepEqual(next.items.map((x) => x.id), ['z']);
  assert.equal(next.total, null);
});

test('an older page adds only rows not already held and a short one ends the list', () => {
  const s = withFirstPage<Row>(null, 'k', [r('c', '03'), r('b', '02')], page({ 'x-next-before': '02,b' }), cursorOf, 2, 1);
  const more = withOlderPage(s, 'k', [r('b', '02'), r('a', '01')], page({ 'x-next-before': '01,a' }), 2) as KeysetState<Row>;
  assert.deepEqual(more.items.map((x) => x.id), ['c', 'b', 'a']);
  assert.equal(more.done, false);
  const last = withOlderPage(more, 'k', [r('0', '00')], page(), 2) as KeysetState<Row>;
  assert.equal(last.done, true);
  assert.equal(last.cursor, null);
});

test('an older page for a list no longer shown changes nothing', () => {
  const s = withFirstPage<Row>(null, 'k', [r('c', '03'), r('b', '02')], page({ 'x-next-before': '02,b' }), cursorOf, 2, 1);
  assert.equal(withOlderPage(s, 'other', [r('a', '01')], page(), 2), s);
  assert.equal(withOlderPage<Row>(null, 'k', [r('a', '01')], page(), 2), null);
});

test('another page is asked for only for this list, with a cursor and not at its end', () => {
  const s = withFirstPage<Row>(null, 'k', [r('c', '03'), r('b', '02')], page({ 'x-next-before': '02,b' }), cursorOf, 2, 1);
  assert.equal(moreCursor(s, 'k'), '02,b');
  assert.equal(moreCursor(s, 'other'), null);
  assert.equal(moreCursor({ ...s, done: true }, 'k'), null);
  assert.equal(moreCursor({ ...s, cursor: null }, 'k'), null);
  assert.equal(moreCursor(null, 'k'), null);
});

test('the list view: loading until the first page or an error, then items and whether there is more', () => {
  assert.deepEqual(keysetView(null, null, 'k', true), { items: [], error: null, errorRef: null, loading: true, hasMore: false, total: null, updatedAt: null });
  assert.equal(keysetView(null, null, 'k', false).loading, false);
  const err = keysetView(null, { key: 'k', text: 'Nope.', ref: 'req-2' }, 'k', true);
  assert.deepEqual([err.loading, err.error, err.errorRef], [false, 'Nope.', 'req-2']);
  assert.equal(keysetView(null, { key: 'old', text: 'Nope.', ref: null }, 'k', true).error, null, 'an error for another list is not shown');
  const s = withFirstPage<Row>(null, 'k', [r('c', '03'), r('b', '02')], page({ 'x-next-before': '02,b', 'x-total-count': '3' }), cursorOf, 2, 7);
  const v = keysetView(s, null, 'k', true);
  assert.deepEqual([v.items.length, v.hasMore, v.total, v.updatedAt, v.loading], [2, true, 3, 7, false]);
  assert.deepEqual(keysetView(s, null, 'other', true).items, []);
});

// ---- useWebSocketTelemetry ----

test('each socket state maps to what the page shows and what onStatusChange hears', () => {
  assert.deepEqual(liveStatusOf({ state: 'live' }), { state: 'live', reason: null });
  assert.deepEqual(liveStatusOf({ state: 'reconnecting' }), { state: 'reconnecting', reason: null });
  assert.equal(wsStatusOf({ state: 'live' }), 'open');
  assert.equal(wsStatusOf({ state: 'reconnecting' }), 'connecting');
  for (const why of ['session', 'refused', 'retries', 'frame'] as const) {
    assert.deepEqual(liveStatusOf({ state: 'stopped', why }), { state: 'stopped', reason: STOPPED_REASONS[why] });
    assert.equal(wsStatusOf({ state: 'stopped', why }), why === 'retries' ? 'unavailable' : 'auth_failed');
  }
});

test('the stop sentences say why and how many tries were made', () => {
  assert.match(STOPPED_REASONS.session, /Sign in again/);
  assert.ok(STOPPED_REASONS.retries.includes(`${MAX_TRIES} tries`));
  for (const s of Object.values(STOPPED_REASONS)) assert.match(s, /\.$/);
});

// ---- useIdempotencyKey ----

test('the same text keeps its key across retries and a new text gets a new key', () => {
  let n = 0;
  const h = createKeyHolder(() => `key-${++n}-padding`);
  const a = h.keyFor('machine:Pump 1');
  assert.equal(h.keyFor('machine:Pump 1'), a, 'a retry reuses the key');
  const b = h.keyFor('machine:Pump 2');
  assert.notEqual(b, a, 'a changed body gets its own key');
  assert.equal(h.keyFor('machine:Pump 1'), 'key-3-padding', 'going back is a new body too');
});

test('renew starts a new key for the same text', () => {
  const h = createKeyHolder();
  const a = h.keyFor('x');
  h.renew();
  const b = h.keyFor('x');
  assert.notEqual(a, b);
  assert.ok(validKey(a) && validKey(b));
});

test('two forms hold their own keys', () => {
  const one = createKeyHolder();
  const two = createKeyHolder();
  assert.notEqual(one.keyFor('x'), two.keyFor('x'));
});

// ---- useUrlParam ----

const VIEWS = ['list', 'grid', 'map'] as const;

test('a value in the address is read when it is allowed and the fallback otherwise', () => {
  assert.equal(readUrlParam('grid', 'list', VIEWS), 'grid');
  assert.equal(readUrlParam('table', 'list', VIEWS), 'list');
  assert.equal(readUrlParam(null, 'list', VIEWS), 'list');
  assert.equal(readUrlParam('', 'list', VIEWS), 'list');
  assert.equal(readUrlParam('GRID', 'list', VIEWS), 'list', 'case counts');
});

test('setting a value keeps every other parameter and the fallback is never written', () => {
  assert.equal(addressWithParam('/devices', 'q=pump&view=grid', 'view', 'map', 'list'), '/devices?q=pump&view=map');
  assert.equal(addressWithParam('/devices', 'q=pump&view=grid', 'view', 'list', 'list'), '/devices?q=pump');
  assert.equal(addressWithParam('/devices', 'view=grid', 'view', 'list', 'list'), '/devices', 'a plain page keeps a plain address');
  assert.equal(addressWithParam('/devices', '', 'view', 'grid', 'list'), '/devices?view=grid');
  assert.equal(addressWithParam('/devices', 'q=a+b%26c', 'view', 'grid', 'list'), '/devices?q=a+b%26c&view=grid', 'other values stay encoded');
});
