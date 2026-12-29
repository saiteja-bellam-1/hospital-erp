// Pure helpers for the WhatsApp sidecar (no sockets, no timers) so they can be
// unit-tested with `node --test`.
import fs from 'node:fs/promises';
import {
  BufferJSON,
  DisconnectReason,
  isJidGroup,
  isJidBroadcast,
  isJidStatusBroadcast,
  isJidNewsletter,
  proto,
} from '@whiskeysockets/baileys';

// The ERP only sends 1:1 messages. Groups, broadcast lists, status updates and
// channels are never needed, so Baileys should not decrypt or process them.
export function shouldIgnoreJid(jid) {
  if (!jid) return false;
  return !!(isJidGroup(jid) || isJidBroadcast(jid) || isJidStatusBroadcast(jid) || isJidNewsletter(jid));
}

// History sync happens once, right after a number is linked. Only the small
// parts are kept: they carry the LID <-> phone-number mappings Baileys needs to
// encrypt to contacts (Baileys warns that disabling every type causes session
// errors). Chat history (RECENT / FULL / ON_DEMAND) and status are skipped.
const HST = proto.HistorySync.HistorySyncType;
export const ESSENTIAL_HISTORY_TYPES = new Set([HST.INITIAL_BOOTSTRAP, HST.PUSH_NAME, HST.NON_BLOCKING_DATA]);
export function shouldSyncHistoryMessage(msg) {
  return ESSENTIAL_HISTORY_TYPES.has(msg?.syncType);
}

// --------------------------------------------------------------------------
// When to erase the saved login. Erasing forces a new QR scan, so only do it
// when WhatsApp says the link itself is gone. In particular NOT on 500
// (Baileys calls it badSession): Baileys also uses 500 for every stream error
// it does not recognise, and the saved login is still valid then. A login that
// really is unusable can be cleared from the settings page (Reset session).
// --------------------------------------------------------------------------
export function shouldWipeSession(code, failures = 0) {
  if (code === DisconnectReason.loggedOut || code === DisconnectReason.multideviceMismatch) return true;
  return code === DisconnectReason.forbidden && failures >= 5;
}

// Contacts' status updates can arrive as a top-level <status> stanza, which
// Baileys 7.0.0-rc14 never acks. WhatsApp then drops the connection after ~50
// minutes and redelivers it on every reconnect (Baileys issue #2858). No error
// code on purpose: a rejection keeps the stanza pending on the server.
export function statusAck({ attrs }) {
  const ack = { id: attrs.id, to: attrs.from, class: 'status' };
  for (const k of ['participant', 'recipient', 'type']) if (attrs[k]) ack[k] = attrs[k];
  return { tag: 'ack', attrs: ack };
}

// Saves creds.json through a temp file + rename. Baileys overwrites it in
// place, so closing the ERP mid-write (a hard kill on Windows) could leave a
// truncated file, which Baileys silently treats as "never linked".
export function makeCredsSaver(file, creds) {
  let chain = Promise.resolve();
  const save = async () => {
    const tmp = `${file}.tmp`;
    await fs.writeFile(tmp, JSON.stringify(creds, BufferJSON.replacer));
    for (let attempt = 1; ; attempt += 1) {
      try { await fs.rename(tmp, file); return; } catch (e) {
        // Windows: antivirus may hold the file for a moment.
        if (attempt >= 5 || !['EPERM', 'EACCES', 'EBUSY'].includes(e.code)) throw e;
        await new Promise((r) => { setTimeout(r, 50 * attempt); });
      }
    }
  };
  return () => {
    const run = chain.then(save);
    chain = run.catch(() => {}); // one failed save must not block the next
    return run;
  };
}

// 2s, 4s, 8s ... capped at 60s.
export const backoffMs = (n) => Math.min(60000, 2000 * 2 ** Math.max(0, n - 1));

// --------------------------------------------------------------------------
// onWhatsApp() lookup cache: one WhatsApp round trip per new number instead of
// one per send. Found numbers are kept 24 h, numbers not on WhatsApp 1 h.
// --------------------------------------------------------------------------
export const JID_FOUND_TTL_MS = 24 * 60 * 60 * 1000;
export const JID_MISS_TTL_MS = 60 * 60 * 1000;
export const JID_CACHE_MAX = 5000;

export class JidCache {
  constructor({ foundTtlMs = JID_FOUND_TTL_MS, missTtlMs = JID_MISS_TTL_MS, max = JID_CACHE_MAX, now = Date.now } = {}) {
    this.foundTtlMs = foundTtlMs;
    this.missTtlMs = missTtlMs;
    this.max = max;
    this.now = now;
    this.map = new Map(); // insertion order = age order (oldest first)
  }

  get size() { return this.map.size; }

  get(digits) {
    const e = this.map.get(digits);
    if (!e) return undefined;
    const ttl = e.exists ? this.foundTtlMs : this.missTtlMs;
    if (this.now() - e.at >= ttl) { this.map.delete(digits); return undefined; }
    return e;
  }

  set(digits, { jid = null, exists = false } = {}) {
    this.map.delete(digits); // re-insert so it becomes the newest
    this.map.set(digits, { jid, exists: !!exists, at: this.now() });
    while (this.map.size > this.max) {
      this.map.delete(this.map.keys().next().value); // evict oldest
    }
  }

  delete(digits) { this.map.delete(digits); }
}

// --------------------------------------------------------------------------
// QR idle: an un-linked slot that nobody is looking at stops generating QR
// codes (each QR / reconnect is a WhatsApp round trip and a log line). The
// admin settings page "watches" through the ERP; a watch or POST /start
// brings the slot back.
// --------------------------------------------------------------------------
export const QR_IDLE_AFTER_MS = 2 * 60 * 1000;

export function shouldIdle({ state, linked, pairingSince, lastWatchAt, now, idleAfterMs = QR_IDLE_AFTER_MS }) {
  if (linked) return false; // linked numbers keep reconnecting with backoff
  if (state !== 'qr' && state !== 'connecting') return false;
  const since = Math.max(pairingSince || 0, lastWatchAt || 0);
  if (!since) return false;
  return now - since >= idleAfterMs;
}

// --------------------------------------------------------------------------
// Raw-bytes upload metadata (POST /send-file, header X-WA-Meta: base64 JSON).
// --------------------------------------------------------------------------
export function decodeMeta(header) {
  if (!header) throw Object.assign(new Error('Missing X-WA-Meta header'), { code: 400 });
  let meta;
  try {
    meta = JSON.parse(Buffer.from(String(header), 'base64').toString('utf8'));
  } catch {
    throw Object.assign(new Error('Invalid X-WA-Meta header'), { code: 400 });
  }
  if (!meta || typeof meta !== 'object' || Array.isArray(meta)) {
    throw Object.assign(new Error('Invalid X-WA-Meta header'), { code: 400 });
  }
  return meta;
}

export function encodeMeta(meta) {
  return Buffer.from(JSON.stringify(meta), 'utf8').toString('base64');
}

// "/status?watch=1" -> { pathname: '/status', watch: true }
export function parseUrl(url) {
  const u = new URL(url || '/', 'http://localhost');
  const w = u.searchParams.get('watch');
  return { pathname: u.pathname, watch: w === '1' || w === 'true' };
}
