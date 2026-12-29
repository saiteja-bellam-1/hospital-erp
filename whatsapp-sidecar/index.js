// KT HEALTH ERP — WhatsApp Web sidecar. Bound to localhost, token-protected.
// Holds one linked-device session per slot (primary, secondary, ...) so the
// ERP can fail over to another number when one is down.
// Env: WA_PORT, WA_HOST, WA_TOKEN, WA_AUTH_DIR, WA_SLOTS (default "primary,secondary"),
//      WA_VERSION (optional "2.3000.NNNN" override for the WhatsApp Web client version)
//      WA_QR_IDLE_MS (optional; default 120000: pause an unwatched QR after this long)
//
// Kept deliberately light (it shares a reception PC with the ERP): no history
// sync, groups/status/channels ignored, signal keys cached in memory, number
// lookups cached, and un-linked slots stop showing QR codes when nobody looks.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import makeWASocket, {
  useMultiFileAuthState,
  makeCacheableSignalKeyStore,
  DisconnectReason,
  fetchLatestBaileysVersion,
  fetchLatestWaWebVersion,
} from '@whiskeysockets/baileys';
import QRCode from 'qrcode';
import pino from 'pino';
import {
  shouldIgnoreJid, shouldSyncHistoryMessage, backoffMs, JidCache, shouldIdle, decodeMeta, parseUrl,
  QR_IDLE_AFTER_MS, shouldWipeSession, statusAck, makeCredsSaver,
} from './lib.js';

// 4: POST /send-file (raw bytes), GET /status?watch=1, slot state "idle".
const API_VERSION = 4;
const PORT = Number(process.env.WA_PORT || 9100);
const HOST = process.env.WA_HOST || '127.0.0.1';
const TOKEN = process.env.WA_TOKEN || '';
const AUTH_DIR = process.env.WA_AUTH_DIR || './auth';
const SLOTS = (process.env.WA_SLOTS || 'primary,secondary').split(',').map((s) => s.trim()).filter(Boolean);
const PRIMARY = SLOTS[0];
const STARTED_AT = new Date().toISOString();
if (!TOKEN) { console.error('WA_TOKEN is required'); process.exit(1); }

const logger = pino({ level: 'warn' });
const ts = () => new Date().toISOString();
const log = (...a) => console.log(ts(), ...a);
const logErr = (...a) => console.error(ts(), ...a);
let shuttingDown = false;

const BAILEYS_VERSION = (() => {
  try {
    const req = createRequire(import.meta.url);
    const pkgPath = path.join(path.dirname(req.resolve('@whiskeysockets/baileys')), '..', 'package.json');
    return JSON.parse(fs.readFileSync(pkgPath, 'utf8')).version;
  } catch { return null; }
})();

// --------------------------------------------------------------------------
// WhatsApp Web client version. WhatsApp rejects outdated clients with 405
// "Connection Failure" before ever sending a QR, so the version baked into
// Baileys is a last resort. Order: env override -> web.whatsapp.com (the
// authoritative source) -> Baileys' GitHub -> last good value cached on disk
// -> Baileys built-in default.
// --------------------------------------------------------------------------
const VERSION_CACHE = path.join(path.dirname(path.resolve(AUTH_DIR)), 'wa-version.json');
const FETCH_TIMEOUT_MS = 8000;
const wa = { version: undefined, source: 'baileys-default', fetchedAt: null, error: null };

const withTimeout = () => ({ signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
const validVersion = (v) => Array.isArray(v) && v.length === 3 && v.every((n) => Number.isInteger(n) && n >= 0);

async function resolveVersion({ force = false } = {}) {
  if (wa.version && !force) return wa.version;
  const override = (process.env.WA_VERSION || '').trim();
  if (override) {
    const v = override.split('.').map(Number);
    if (validVersion(v)) { Object.assign(wa, { version: v, source: 'env', fetchedAt: ts(), error: null }); return v; }
    logErr('Ignoring invalid WA_VERSION', override);
  }
  const errors = [];
  for (const [source, fn] of [['web.whatsapp.com', fetchLatestWaWebVersion], ['baileys-github', fetchLatestBaileysVersion]]) {
    try {
      const r = await fn(withTimeout());
      if (r?.isLatest && validVersion(r.version)) {
        Object.assign(wa, { version: r.version, source, fetchedAt: ts(), error: null });
        try { fs.mkdirSync(path.dirname(VERSION_CACHE), { recursive: true }); fs.writeFileSync(VERSION_CACHE, JSON.stringify({ version: r.version, source, at: wa.fetchedAt })); } catch { /* cache is optional */ }
        log(`WhatsApp Web version ${r.version.join('.')} from ${source}`);
        return r.version;
      }
      errors.push(`${source}: ${r?.error?.message || r?.error || 'no version'}`);
    } catch (e) {
      errors.push(`${source}: ${e?.message || e}`);
    }
  }
  try {
    const cached = JSON.parse(fs.readFileSync(VERSION_CACHE, 'utf8'));
    if (validVersion(cached.version)) {
      Object.assign(wa, { version: cached.version, source: 'cache', fetchedAt: cached.at || null, error: errors.join('; ') });
      logErr('Version lookup failed, using cached', cached.version.join('.'), '-', wa.error);
      return cached.version;
    }
  } catch { /* no cache */ }
  Object.assign(wa, { version: undefined, source: 'baileys-default', fetchedAt: null, error: errors.join('; ') });
  logErr('Version lookup failed, using Baileys default -', wa.error);
  return undefined;
}

// --------------------------------------------------------------------------
// Disconnect reasons -> a plain explanation the ERP can show to the admin.
// --------------------------------------------------------------------------
const NET_HINTS = {
  ENOTFOUND: 'Cannot resolve web.whatsapp.com (DNS). Check the internet connection / DNS server.',
  EAI_AGAIN: 'DNS lookup for web.whatsapp.com failed. Check the internet connection / DNS server.',
  ETIMEDOUT: 'Connection to web.whatsapp.com timed out. A firewall or proxy may be blocking WhatsApp.',
  ECONNREFUSED: 'Connection to web.whatsapp.com was refused. A firewall may be blocking WhatsApp.',
  ECONNRESET: 'Connection to web.whatsapp.com was reset. A firewall or proxy may be blocking WhatsApp.',
  ENETUNREACH: 'No network route to WhatsApp. Check the internet connection.',
  CERT_HAS_EXPIRED: 'TLS certificate error. Check the computer date/time, or SSL inspection on the firewall.',
  UNABLE_TO_VERIFY_LEAF_SIGNATURE: 'TLS certificate could not be verified. A firewall doing SSL inspection may be intercepting WhatsApp.',
  SELF_SIGNED_CERT_IN_CHAIN: 'TLS certificate could not be verified. A firewall doing SSL inspection may be intercepting WhatsApp.',
};

function describeClose(err) {
  const status = err?.output?.statusCode;
  const netCode = err?.code || err?.cause?.code || (String(err?.message || '').match(/\b(E[A-Z]{3,}|CERT_[A-Z_]+|[A-Z_]*CERT[A-Z_]*)\b/) || [])[1];
  const message = err?.output?.payload?.message || err?.message || 'Connection closed';
  let hint;
  switch (status) {
    case DisconnectReason.loggedOut: hint = 'The phone unlinked this device. Scan a new QR code.'; break;
    case DisconnectReason.connectionReplaced: hint = 'Another session using this number took over (opened elsewhere).'; break;
    case DisconnectReason.badSession: hint = 'WhatsApp dropped the connection. Reconnecting with the saved login.'; break;
    case DisconnectReason.multideviceMismatch: hint = 'Saved session is not compatible; it has been cleared. Scan a new QR code.'; break;
    case DisconnectReason.forbidden: hint = 'WhatsApp refused this number (it may be restricted or banned).'; break;
    case DisconnectReason.restartRequired: hint = 'Restarting after pairing (normal).'; break;
    case DisconnectReason.timedOut: hint = 'Connection to WhatsApp timed out. Check the internet connection / firewall.'; break;
    case DisconnectReason.connectionLost: hint = 'Connection to WhatsApp was lost. Check the internet connection.'; break;
    case 405: hint = 'WhatsApp rejected the client version. Refreshing the version from web.whatsapp.com and retrying.'; break;
    default: hint = (netCode && NET_HINTS[netCode]) || undefined;
  }
  if (!hint && netCode) hint = `Network error ${netCode}. Check the internet connection / firewall / proxy.`;
  return { code: status ?? netCode ?? null, message, hint: hint || null, at: ts() };
}

// --------------------------------------------------------------------------
// Sessions
// --------------------------------------------------------------------------
// The primary keeps the original auth folder so existing links survive.
const authDirFor = (slot) => (slot === PRIMARY ? AUTH_DIR : `${AUTH_DIR}-${slot}`);
const hasCreds = (slot) => fs.existsSync(`${authDirFor(slot)}/creds.json`);

// slot -> { sock, state: off|idle|connecting|qr|connected, qr, phone, gen, failures, lastError,
//           nextRetryAt, connectedAt, pairingSince, creds }
// "idle" = not linked and nobody looked at the QR for a while: no socket, no
// reconnect loop. A watch (GET /status?watch=1) or POST /start resumes it.
const sessions = Object.fromEntries(SLOTS.map((s) => [s, {
  sock: null, state: 'off', qr: null, phone: null, gen: 0,
  failures: 0, lastError: null, nextRetryAt: null, connectedAt: null, timer: null,
  pairingSince: null, creds: null,
}]));
const jidCache = new JidCache();
let lastWatchAt = 0; // last time the ERP settings page was open (forwarded by the ERP poller)

const isLinked = (slot) => !!sessions[slot].creds?.me?.id;

function scheduleRestart(slot, delay) {
  const s = sessions[slot];
  const gen = s.gen;
  clearTimeout(s.timer);
  s.nextRetryAt = new Date(Date.now() + delay).toISOString();
  s.timer = setTimeout(() => {
    if (gen !== s.gen || shuttingDown || s.state === 'off' || s.state === 'idle') return;
    start(slot).catch((e) => logErr(slot, 'start failed', e));
  }, delay);
}

async function start(slot) {
  const s = sessions[slot];
  const gen = ++s.gen; // ignore events from sockets replaced since
  clearTimeout(s.timer);
  s.state = 'connecting';
  s.nextRetryAt = null;
  let sock;
  try {
    // Same on-disk folder format as before (existing links keep working); the
    // in-memory key cache avoids re-reading hundreds of small JSON files, each
    // of which Windows Defender would otherwise scan.
    const { state: authState } = await useMultiFileAuthState(authDirFor(slot));
    const version = await resolveVersion();
    if (gen !== s.gen) return;
    s.creds = authState.creds;
    if (!isLinked(slot) && !s.pairingSince) s.pairingSince = Date.now();
    sock = makeWASocket({
      auth: { creds: authState.creds, keys: makeCacheableSignalKeyStore(authState.keys, logger) },
      version,
      logger,
      printQRInTerminal: false,
      markOnlineOnConnect: false,
      // No chat history: the ERP never reads messages. The small bootstrap
      // parts (LID mappings, push names) are still processed, see lib.js.
      syncFullHistory: false,
      shouldSyncHistoryMessage,
      // Do not decrypt group / broadcast / status / channel traffic.
      shouldIgnoreJid,
      emitOwnEvents: false,
      generateHighQualityLinkPreview: false,
      // Kept at Baileys defaults on purpose:
      //  fireInitQueries: fetches the server AB props that switch on privacy
      //    tokens for 1:1 messages to new contacts (patients); 3 small queries
      //    once per connect.
      //  enableRecentMessageCache: lets Baileys re-send a message when the
      //    patient's phone asks for a retry (decrypt failure); small LRU, 5 min.
    });
    const saveCreds = makeCredsSaver(path.join(authDirFor(slot), 'creds.json'), authState.creds);
    sock.ev.on('creds.update', () => {
      if (gen !== s.gen) return; // replaced or unlinked: do not bring an erased login back
      saveCreds().catch((e) => logErr(slot, 'could not save the login', e));
    });
    const { ws, sendNode } = sock;
    ws.on('CB:status', (node) => {
      sendNode(statusAck(node)).catch((e) => logErr(slot, 'status ack failed', e?.message || e));
    });
  } catch (e) {
    // Without this the slot would sit in "connecting" forever.
    s.failures += 1;
    s.lastError = { code: e?.code || null, message: `Could not start: ${e?.message || e}`, hint: null, at: ts() };
    logErr(slot, s.lastError.message);
    if (gen === s.gen) scheduleRestart(slot, backoffMs(s.failures));
    return;
  }
  s.sock = sock;
  log(slot, `connecting (version ${wa.version ? wa.version.join('.') : 'baileys-default'}, attempt ${s.failures + 1})`);
  sock.ev.on('connection.update', async (u) => {
    if (gen !== s.gen) return;
    if (u.qr) {
      try {
        s.qr = await QRCode.toDataURL(u.qr, { margin: 1, width: 280 });
        if (gen !== s.gen) return;
        if (s.state !== 'qr') log(slot, 'QR ready');
        s.state = 'qr'; s.failures = 0; s.lastError = null;
      } catch (e) { logErr(slot, 'QR render failed', e); }
    }
    if (u.connection === 'open') {
      s.state = 'connected'; s.qr = null; s.failures = 0; s.lastError = null; s.connectedAt = ts();
      s.pairingSince = null;
      s.phone = (sock.user?.id || '').split(':')[0].split('@')[0] || null;
      log(slot, 'connected as', s.phone ? `***${s.phone.slice(-4)}` : '(unknown)');
    } else if (u.connection === 'close') {
      const err = u.lastDisconnect?.error;
      const info = describeClose(err);
      const code = err?.output?.statusCode;
      s.phone = null; s.qr = null; s.connectedAt = null;
      if (shuttingDown || s.state === 'off' || s.state === 'idle') return;
      logErr(slot, `closed code=${info.code ?? '-'} msg="${info.message}"${info.hint ? ` hint="${info.hint}"` : ''}`);

      if (code === DisconnectReason.restartRequired) { // normal right after a QR scan
        s.state = 'connecting';
        scheduleRestart(slot, 200);
        return;
      }
      s.lastError = info;
      if (code !== DisconnectReason.forbidden && shouldWipeSession(code)) {
        await wipe(slot);
        s.failures = 0;
        // Primary always offers a fresh QR; other slots wait until asked.
        if (slot === PRIMARY) { s.state = 'connecting'; scheduleRestart(slot, 500); }
        else { s.state = 'off'; }
        return;
      }
      s.failures += 1;
      s.state = 'connecting';
      if (code === 405) await resolveVersion({ force: true });
      // A refused number (403) never recovers; after repeated failures clear it
      // so a fresh QR is offered. Not on 405: that is the client version.
      if (shouldWipeSession(code, s.failures) && hasCreds(slot)) {
        logErr(slot, `clearing saved session after ${s.failures} failures`);
        await wipe(slot);
      }
      scheduleRestart(slot, backoffMs(s.failures));
    }
  });
}

async function wipe(slot) {
  const s = sessions[slot];
  s.qr = null; s.phone = null;
  await fs.promises.rm(authDirFor(slot), { recursive: true, force: true });
}

async function stopSlot(slot, state = 'off') {
  const s = sessions[slot];
  s.gen += 1; // drop pending reconnects
  clearTimeout(s.timer);
  s.state = state;
  try { s.sock?.end(undefined); } catch { /* already closed */ }
  Object.assign(s, { sock: null, qr: null, phone: null, failures: 0, lastError: null, nextRetryAt: null,
    connectedAt: null, pairingSince: null });
}

// Resume an idle / off slot for linking with a fresh 2-minute QR window.
async function resumeForLinking(slot) {
  const s = sessions[slot];
  if (s.state !== 'off' && s.state !== 'idle') return;
  s.pairingSince = Date.now();
  await start(slot);
}

// Un-linked slots nobody is looking at stop cycling QR codes.
const QR_IDLE_MS = Number(process.env.WA_QR_IDLE_MS || QR_IDLE_AFTER_MS);
const IDLE_CHECK_MS = Math.max(1000, Math.min(10000, Math.floor(QR_IDLE_MS / 4)));
setInterval(() => {
  const now = Date.now();
  for (const slot of SLOTS) {
    const s = sessions[slot];
    if (shouldIdle({ state: s.state, linked: isLinked(slot), pairingSince: s.pairingSince, lastWatchAt, now,
      idleAfterMs: QR_IDLE_MS })) {
      log(slot, 'no one is looking at the QR code: pausing until the WhatsApp settings page is opened');
      stopSlot(slot, 'idle').catch((e) => logErr(slot, 'idle failed', e));
    }
  }
}, IDLE_CHECK_MS).unref();

// --------------------------------------------------------------------------
// HTTP API
// --------------------------------------------------------------------------
const MAX_BODY = 25 * 1024 * 1024;
function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = []; let size = 0;
    req.on('data', (c) => {
      size += c.length;
      if (size > MAX_BODY) { reject(Object.assign(new Error('too large'), { code: 413 })); req.destroy(); } else chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}
async function readJson(req) {
  const buf = await readBody(req);
  try { return JSON.parse(buf.toString() || '{}'); } catch { throw Object.assign(new Error('invalid JSON'), { code: 400 }); }
}
const reply = (res, code, obj) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(obj)); };
const fail = (code, message) => Object.assign(new Error(message), { code });
const slotOf = (body) => {
  const slot = body?.slot || PRIMARY;
  if (!sessions[slot]) throw fail(422, `Unknown WhatsApp slot "${slot}"`);
  return slot;
};
const view = (slot) => {
  const s = sessions[slot];
  return {
    slot, state: s.state, qr: s.qr, phone: s.phone,
    attempts: s.failures, last_error: s.lastError, next_retry_at: s.nextRetryAt,
    connected_at: s.connectedAt, has_saved_session: hasCreds(slot),
    pairing_since: s.pairingSince ? new Date(s.pairingSince).toISOString() : null,
  };
};
const serviceInfo = () => ({
  pid: process.pid,
  started_at: STARTED_AT,
  uptime_s: Math.round(process.uptime()),
  node_version: process.version,
  baileys_version: BAILEYS_VERSION,
  wa_version: wa.version ? wa.version.join('.') : null,
  wa_version_source: wa.source,
  wa_version_fetched_at: wa.fetchedAt,
  wa_version_error: wa.error,
  jid_cache_size: jidCache.size,
  last_watch_at: lastWatchAt ? new Date(lastWatchAt).toISOString() : null,
  rss_mb: Math.round(process.memoryUsage().rss / 1048576),
});

async function lookupJid(sock, digits) {
  let hit = jidCache.get(digits);
  if (!hit) {
    const [res] = (await sock.onWhatsApp(digits)) || [];
    jidCache.set(digits, { jid: res?.jid || null, exists: !!res?.exists });
    hit = jidCache.get(digits);
  }
  if (!hit?.exists) throw fail(422, 'This number is not on WhatsApp');
  return hit.jid;
}

// body: {slot, phone, text, filename?, mimetype?, file_base64?}; file = raw Buffer (POST /send-file)
async function handleSend(body, file = null) {
  const slot = slotOf(body);
  const s = sessions[slot];
  if (s.state !== 'connected') throw fail(409, `WhatsApp ${slot} number is not linked.`);
  const digits = String(body.phone || '').replace(/\D/g, '');
  if (digits.length < 8) throw fail(422, 'Invalid phone');
  const jid = await lookupJid(s.sock, digits);
  const buf = file || (body.file_base64 ? Buffer.from(body.file_base64, 'base64') : null);
  if (buf && buf.length) {
    const mt = body.mimetype || 'application/pdf';
    const msg = mt.startsWith('image/')
      ? { image: buf, caption: body.text || undefined, mimetype: mt }
      : { document: buf, mimetype: mt, fileName: body.filename || 'document.pdf', caption: body.text || undefined };
    await s.sock.sendMessage(jid, msg);
  } else {
    await s.sock.sendMessage(jid, { text: String(body.text || '') });
  }
  return slot;
}

// Large header limit: X-WA-Meta carries the (base64) message text.
const server = http.createServer({ maxHeaderSize: 64 * 1024 }, async (req, res) => {
  if (req.headers['x-token'] !== TOKEN) return reply(res, 401, { error: 'unauthorized' });
  const { pathname, watch } = parseUrl(req.url);
  try {
    if (req.method === 'GET' && pathname === '/status') {
      if (watch) {
        // The admin has the settings page open: un-linked slots show a QR again.
        lastWatchAt = Date.now();
        for (const slot of SLOTS) {
          if (sessions[slot].state === 'idle') resumeForLinking(slot).catch((e) => logErr(slot, e));
        }
      }
      // Top-level fields describe the primary (older ERP builds read these).
      return reply(res, 200, {
        ...view(PRIMARY),
        version: API_VERSION,
        slots: SLOTS,
        sessions: Object.fromEntries(SLOTS.map((s) => [s, view(s)])),
        service: serviceInfo(),
      });
    }
    if (req.method === 'POST' && pathname === '/send') {
      const slot = await handleSend(await readJson(req));
      return reply(res, 200, { ok: true, slot });
    }
    if (req.method === 'POST' && pathname === '/send-file') {
      // Raw attachment bytes (no base64-in-JSON); metadata in X-WA-Meta.
      const meta = decodeMeta(req.headers['x-wa-meta']);
      const file = await readBody(req);
      if (!file.length) throw fail(400, 'Empty file');
      const mimetype = meta.mimetype || String(req.headers['content-type'] || 'application/pdf').split(';')[0].trim();
      const slot = await handleSend({ ...meta, mimetype }, file);
      return reply(res, 200, { ok: true, slot });
    }
    if (req.method === 'POST' && pathname === '/start') {
      const slot = slotOf(await readJson(req));
      await resumeForLinking(slot);
      return reply(res, 200, view(slot));
    }
    if (req.method === 'POST' && pathname === '/reconnect') {
      // Retry now instead of waiting for the backoff; refresh the WA version too.
      const body = await readJson(req);
      const slot = slotOf(body);
      const s = sessions[slot];
      if (body.reset_session) {
        const sock = s.sock;
        await stopSlot(slot);
        try { sock?.end(undefined); } catch { /* closed */ }
        await wipe(slot);
      }
      await resolveVersion({ force: true });
      if (s.state !== 'connected' && (slot === PRIMARY || hasCreds(slot) || s.state !== 'off')) {
        try { s.sock?.end(undefined); } catch { /* closed */ }
        s.failures = 0;
        if (s.state === 'idle' || s.state === 'off') s.pairingSince = Date.now();
        await start(slot);
      }
      return reply(res, 200, view(slot));
    }
    if (req.method === 'POST' && pathname === '/logout') {
      const slot = slotOf(await readJson(req));
      const s = sessions[slot];
      if (slot === PRIMARY) {
        try { await s.sock?.logout(); } catch { /* already closed */ }
      } else {
        // Unlinking a backup number turns that slot off instead of showing a new QR.
        const sock = s.sock;
        await stopSlot(slot);
        try { await sock?.logout(); } catch { /* already closed */ }
        await wipe(slot);
      }
      return reply(res, 200, { ok: true });
    }
    reply(res, 404, { error: 'not found' });
  } catch (e) {
    reply(res, e.code && Number.isInteger(e.code) ? e.code : 500, { error: e.message || 'failed' });
  }
});
server.on('error', (e) => {
  // Most often EADDRINUSE: another program holds the port. Exit with a clear
  // message so the ERP can report it instead of waiting forever.
  logErr(`sidecar cannot listen on ${HOST}:${PORT}: ${e.code || ''} ${e.message}`);
  process.exit(e.code === 'EADDRINUSE' ? 98 : 1);
});
server.listen(PORT, HOST, () => {
  log(`whatsapp sidecar on ${HOST}:${PORT} slots=${SLOTS.join(',')} node=${process.version} baileys=${BAILEYS_VERSION}`);
  // Primary always runs; other slots resume only if they were linked before.
  for (const slot of SLOTS) {
    if (slot === PRIMARY || hasCreds(slot)) start(slot).catch((e) => logErr(slot, e));
  }
});

// Exit when the ERP backend dies (upgrade, crash, End Task) so node.exe never
// lingers holding files in the install folder or the WhatsApp session.
const PARENT_PID = Number(process.env.WA_PARENT_PID || 0);
if (PARENT_PID) {
  setInterval(() => {
    try { process.kill(PARENT_PID, 0); } catch (e) { if (e.code === 'ESRCH') process.exit(0); }
  }, 5000);
}
process.on('unhandledRejection', (e) => logErr('unhandledRejection', e));
process.on('SIGTERM', () => { shuttingDown = true; server.close(); process.exit(0); });
