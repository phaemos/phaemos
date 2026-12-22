// run with `npm test`, which uses the Node test runner with type stripping.
// the pure helpers that sit beside components: the headline readings on a machine card, an alert in words and a ticket's title.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { keyReadingsFrom } from '../components/dashboard/keyReadings.ts';
import { alertMachineHref, alertText } from '../components/alerts/alertText.ts';
import { ticketTitle } from '../components/tickets/ticketTitle.ts';
import type { Telemetry } from '../types/index';

// a number and its unit are joined by a non-breaking space (lib/units.ts)
const u = (text: string) => text.replace(/(\d) (°C|mA)/g, '$1\u00a0$2');

// ---- keyReadingsFrom ----

const NOW = Date.UTC(2026, 11, 21, 12, 0, 0);
const at = (secondsAgo: number) => new Date(NOW - secondsAgo * 1000).toISOString();
const row = (fields: Partial<Telemetry>, secondsAgo = 2) => ({ recorded_at: at(secondsAgo), ...fields }) as unknown as Telemetry;

test('the first three fields the data holds are chosen, in the fixed order', () => {
  const rows = [row({ pressure: 1013.24, humidity: 45.6, current_ma: 812.4, temperature: 23.45 })];
  const got = keyReadingsFrom(rows, { now: NOW });
  assert.deepEqual(got.map((k) => k.key), ['temperature', 'humidity', 'current_ma']);
  assert.deepEqual(got.map((k) => `${k.label} ${k.value} ${k.unit}`), ['Temperature 23.4 °C', 'Humidity 46 %', 'Current 812 mA']);
});

test('max limits how many are chosen', () => {
  const rows = [row({ temperature: 20, humidity: 40, pressure: 1000 })];
  assert.equal(keyReadingsFrom(rows, { max: 1, now: NOW }).length, 1);
  assert.equal(keyReadingsFrom(rows, { max: 5, now: NOW }).length, 3);
});

test('a field is read from the newest row that holds it', () => {
  const rows = [row({ temperature: 21 }, 1), row({ vib_magnitude: 0.123, temperature: 99 }, 3)];
  const got = keyReadingsFrom(rows, { now: NOW });
  assert.equal(got.find((k) => k.key === 'temperature')?.value, '21.0');
  assert.equal(got.find((k) => k.key === 'vib_magnitude')?.value, '0.12');
});

test('a faulted field reads "No reading" with its reason and never an older number', () => {
  const rows = [row({ temperature: 21 })];
  const faulted = new Map([['temperature', { name: 'air sensor', words: 'not answering', state: 'missing' }]]);
  const [first] = keyReadingsFrom(rows, { faulted, now: NOW });
  assert.equal(first.key, 'temperature');
  assert.equal(first.value, '');
  assert.equal(first.noReading, 'air sensor not answering');
});

test('a faulted field shows even when no row holds it', () => {
  const faulted = new Map([['humidity', { name: 'air sensor', words: 'x', state: 'not_fitted' }]]);
  const got = keyReadingsFrom([row({ temperature: 20 })], { faulted, now: NOW });
  assert.deepEqual(got.map((k) => [k.key, k.noReading]), [['temperature', undefined], ['humidity', 'not fitted']]);
});

test('a field that has gone quiet reads "No reading" with how long', () => {
  const got = keyReadingsFrom([row({ temperature: 20 }, 600)], { intervalS: 5, now: NOW });
  assert.equal(got[0].value, '');
  assert.match(got[0].noReading ?? '', /^nothing for /);
});

test('no readings, no key readings', () => {
  assert.deepEqual(keyReadingsFrom([], { now: NOW }), []);
  assert.deepEqual(keyReadingsFrom([row({ temperature: null })], { now: NOW }), []);
});

// ---- alertText and alertMachineHref ----

test('a rule alert reads as a breach in words', () => {
  assert.equal(alertText({ message: 'temperature is 38.672 (gt 30.0) on Walk Pump 1' }), u('Temperature 38.7 °C over 30.0 °C'));
});

test('a message that matches nothing is shown as the API wrote it and an empty one says so', () => {
  assert.equal(alertText({ message: 'Something odd' }), 'Something odd');
  assert.equal(alertText({ message: null }), 'No message');
});

test('a monitoring alert names its sensor in plain words', () => {
  assert.equal(
    alertText({ message: 'Pump: sensor bme280 is not answering (missing)', category: 'monitoring', sensor_key: 'bme280' }),
    'Air sensor not answering',
  );
});

test('clipping and a board mismatch are monitoring text whatever their category', () => {
  assert.match(alertText({ message: 'x', kind: 'clipping', category: 'machine' }), /^Vibration is beyond the sensor's range/);
  assert.equal(alertText({ message: 'x', kind: 'board_mismatch' }), 'The firmware image on this node does not match its board');
});

test('a model alert is told from its evidence, by kind or by its older message', () => {
  const evidence = { readings: 12, over_boundary: 9, median: 0.91, window_s: 120, sensor: 'current_ma', value: 14.2, range: [6.1, 9.8], direction: 'above' };
  const expected = u("Current is well above this machine's usual range: 14.2 mA against a usual 6.1 to 9.8 mA");
  assert.equal(alertText({ message: 'anything', kind: 'anomaly', evidence, severity: 'critical' }), expected);
  assert.equal(alertText({ message: 'Anomaly detected on Pump', rule_id: null, category: 'machine', evidence, severity: 'critical' }), expected);
  assert.match(alertText({ message: 'anything', kind: 'anomaly', evidence: null }), /as a whole/);
});

test('a monitoring alert leads to the machine health section and any other to the machine', () => {
  assert.equal(alertMachineHref({ device_id: 'd1', category: 'monitoring' }), '/devices/d1#monitoring-health');
  assert.equal(alertMachineHref({ device_id: 'd1', category: 'machine' }), '/devices/d1');
  assert.equal(alertMachineHref({ device_id: 'd1' }), '/devices/d1');
});

// ---- ticketTitle ----

test('a ticket raised from an alert reads like the alert with its machine', () => {
  assert.equal(ticketTitle('Alert: temperature is 38.672 (gt 30.0) on Walk Pump 1'), u('Temperature 38.7 °C over 30.0 °C on Walk Pump 1'));
  assert.equal(ticketTitle('alert:   temperature is 38.672 (gt 30.0) on Walk Pump 1'), u('Temperature 38.7 °C over 30.0 °C on Walk Pump 1'));
});

test('any other title is kept and a missing one says so', () => {
  assert.equal(ticketTitle('Pump noisy'), 'Pump noisy');
  assert.equal(ticketTitle('Alert: Pump noisy'), 'Alert: Pump noisy');
  assert.equal(ticketTitle(null), 'Untitled ticket');
  assert.equal(ticketTitle(''), 'Untitled ticket');
});
