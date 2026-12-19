import { test } from 'node:test';
import assert from 'node:assert/strict';
import { proto } from '@whiskeysockets/baileys';
import {
  shouldIgnoreJid, shouldSyncHistoryMessage, backoffMs, JidCache, shouldIdle, decodeMeta, encodeMeta, parseUrl,
  QR_IDLE_AFTER_MS, JID_FOUND_TTL_MS, JID_MISS_TTL_MS,
} from '../lib.js';

test('shouldIgnoreJid skips groups, broadcasts, status and channels only', () => {
  assert.equal(shouldIgnoreJid('120363025246125486@g.us'), true);
  assert.equal(shouldIgnoreJid('status@broadcast'), true);
  assert.equal(shouldIgnoreJid('1234567890@broadcast'), true);
  assert.equal(shouldIgnoreJid('120363144038483540@newsletter'), true);
  assert.equal(shouldIgnoreJid('919876543210@s.whatsapp.net'), false);
  assert.equal(shouldIgnoreJid('12345678901234@lid'), false);
  assert.equal(shouldIgnoreJid(''), false);
  assert.equal(shouldIgnoreJid(undefined), false);
});

test('backoff doubles from 2 s and caps at 60 s', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5, 6, 10].map(backoffMs), [2000, 2000, 4000, 8000, 16000, 32000, 60000, 60000]);
});

test('JidCache keeps found numbers 24 h and misses 1 h', () => {
  let now = 1_000_000;
  const c = new JidCache({ now: () => now });
  c.set('919876543210', { jid: '919876543210@s.whatsapp.net', exists: true });
  c.set('910000000000', { jid: null, exists: false });
  assert.equal(c.get('919876543210').jid, '919876543210@s.whatsapp.net');
  assert.equal(c.get('910000000000').exists, false);
  now += JID_MISS_TTL_MS;
  assert.equal(c.get('910000000000'), undefined, 'miss expires after 1 h');
  assert.ok(c.get('919876543210'));
  now += JID_FOUND_TTL_MS - JID_MISS_TTL_MS;
  assert.equal(c.get('919876543210'), undefined, 'hit expires after 24 h');
  assert.equal(c.size, 0);
});

test('JidCache evicts the oldest entries past its cap', () => {
  const c = new JidCache({ max: 3 });
  for (const d of ['1', '2', '3']) c.set(d, { jid: `${d}@s.whatsapp.net`, exists: true });
  c.set('1', { jid: '1@s.whatsapp.net', exists: true }); // refresh -> newest
  c.set('4', { jid: '4@s.whatsapp.net', exists: true });
  assert.equal(c.size, 3);
  assert.equal(c.get('2'), undefined);
  assert.ok(c.get('1') && c.get('3') && c.get('4'));
});

test('JidCache default cap is 5000', () => {
  const c = new JidCache();
  for (let i = 0; i < 5100; i += 1) c.set(String(i), { exists: true, jid: `${i}@s.whatsapp.net` });
  assert.equal(c.size, 5000);
  assert.equal(c.get('0'), undefined);
  assert.ok(c.get('5099'));
});

test('shouldIdle: only un-linked QR/connecting slots nobody watched for 2 min', () => {
  const now = 10 * 60 * 1000;
  const old = now - QR_IDLE_AFTER_MS;
  assert.equal(shouldIdle({ state: 'qr', linked: false, pairingSince: old, lastWatchAt: 0, now }), true);
  assert.equal(shouldIdle({ state: 'connecting', linked: false, pairingSince: old, lastWatchAt: 0, now }), true);
  assert.equal(shouldIdle({ state: 'qr', linked: false, pairingSince: old + 1, lastWatchAt: 0, now }), false);
  // a recent watch keeps the QR alive
  assert.equal(shouldIdle({ state: 'qr', linked: false, pairingSince: old, lastWatchAt: now - 1000, now }), false);
  // linked numbers keep their reconnect/backoff behaviour
  assert.equal(shouldIdle({ state: 'connecting', linked: true, pairingSince: old, lastWatchAt: 0, now }), false);
  for (const state of ['connected', 'off', 'idle']) {
    assert.equal(shouldIdle({ state, linked: false, pairingSince: old, lastWatchAt: 0, now }), false);
  }
  assert.equal(shouldIdle({ state: 'qr', linked: false, pairingSince: null, lastWatchAt: 0, now }), false);
});

test('X-WA-Meta round trip and validation', () => {
  const meta = { slot: 'secondary', phone: '919876543210', text: 'నమస్కారం — your report', filename: 'r.pdf' };
  assert.deepEqual(decodeMeta(encodeMeta(meta)), meta);
  // Python side: base64(json.dumps(...)) with ASCII escapes decodes the same way
  const py = Buffer.from(JSON.stringify(meta).replace(/[\u0080-￿]/g, (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`)).toString('base64');
  assert.deepEqual(decodeMeta(py), meta);
  assert.throws(() => decodeMeta(undefined), (e) => e.code === 400);
  assert.throws(() => decodeMeta('not base64 json'), (e) => e.code === 400);
  assert.throws(() => decodeMeta(Buffer.from('[1]').toString('base64')), (e) => e.code === 400);
});

test('parseUrl splits path and watch flag', () => {
  assert.deepEqual(parseUrl('/status'), { pathname: '/status', watch: false });
  assert.deepEqual(parseUrl('/status?watch=1'), { pathname: '/status', watch: true });
  assert.deepEqual(parseUrl('/send-file'), { pathname: '/send-file', watch: false });
});

test('history sync keeps only the small bootstrap parts', () => {
  const T = proto.HistorySync.HistorySyncType;
  assert.equal(shouldSyncHistoryMessage({ syncType: T.INITIAL_BOOTSTRAP }), true);
  assert.equal(shouldSyncHistoryMessage({ syncType: T.PUSH_NAME }), true);
  assert.equal(shouldSyncHistoryMessage({ syncType: T.NON_BLOCKING_DATA }), true);
  for (const t of [T.RECENT, T.FULL, T.ON_DEMAND, T.INITIAL_STATUS_V3]) {
    assert.equal(shouldSyncHistoryMessage({ syncType: t }), false);
  }
  assert.equal(shouldSyncHistoryMessage(undefined), false);
});
