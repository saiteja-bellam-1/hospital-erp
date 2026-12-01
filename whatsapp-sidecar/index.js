// KT HEALTH ERP — WhatsApp Web sidecar. Bound to localhost, token-protected.
// Holds one linked-device session per slot (primary, secondary, ...) so the
// ERP can fail over to another number when one is down.
// Env: WA_PORT, WA_HOST, WA_TOKEN, WA_AUTH_DIR, WA_SLOTS (default "primary,secondary"),
//      WA_VERSION (optional "2.3000.NNNN" override for the WhatsApp Web client version)
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import makeWASocket, {
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
  fetchLatestWaWebVersion,
} from '@whiskeysockets/baileys';
import QRCode from 'qrcode';
import pino from 'pino';

const API_VERSION = 3;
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
    case DisconnectReason.badSession: hint = 'Saved session was corrupt; it has been cleared. Scan a new QR code.'; break;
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

// slot -> { sock, state: off|connecting|qr|connected, qr, phone, gen, failures, lastError, nextRetryAt, connectedAt }
const sessions = Object.fromEntries(SLOTS.map((s) => [s, {
  sock: null, state: 'off', qr: null, phone: null, gen: 0,
  failures: 0, lastError: null, nextRetryAt: null, connectedAt: null, timer: null,
}]));

const backoffMs = (n) => Math.min(60000, 2000 * 2 ** Math.max(0, n - 1)); // 2s,4s,8s..60s

function scheduleRestart(slot, delay) {
  const s = sessions[slot];
  const gen = s.gen;
  clearTimeout(s.timer);
  s.nextRetryAt = new Date(Date.now() + delay).toISOString();
  s.timer = setTimeout(() => {
    if (gen !== s.gen || shuttingDown || s.state === 'off') return;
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
    const { state: auth, saveCreds } = await useMultiFileAuthState(authDirFor(slot));
    const version = await resolveVersion();
    if (gen !== s.gen) return;
    sock = makeWASocket({ auth, version, logger, printQRInTerminal: false, markOnlineOnConnect: false });
    sock.ev.on('creds.update', saveCreds);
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
      s.phone = (sock.user?.id || '').split(':')[0].split('@')[0] || null;
      log(slot, 'connected as', s.phone ? `***${s.phone.slice(-4)}` : '(unknown)');
    } else if (u.connection === 'close') {
      const err = u.lastDisconnect?.error;
      const info = describeClose(err);
      const code = err?.output?.statusCode;
      s.phone = null; s.qr = null; s.connectedAt = null;
      if (shuttingDown || s.state === 'off') return;
      logErr(slot, `closed code=${info.code ?? '-'} msg="${info.message}"${info.hint ? ` hint="${info.hint}"` : ''}`);

      if (code === DisconnectReason.restartRequired) { // normal right after a QR scan
        s.state = 'connecting';
        scheduleRestart(slot, 200);
        return;
      }
      s.lastError = info;
      if (code === DisconnectReason.loggedOut || code === DisconnectReason.badSession
          || code === DisconnectReason.multideviceMismatch) {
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
      // A stale saved session can also get 405/403 forever; after repeated
      // failures clear it so a fresh QR is offered instead of looping.
      if ((code === 405 || code === DisconnectReason.forbidden) && s.failures >= 5 && hasCreds(slot)) {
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

async function stopSlot(slot) {
  const s = sessions[slot];
  s.gen += 1; // drop pending reconnects
  clearTimeout(s.timer);
  s.state = 'off';
  try { s.sock?.end(undefined); } catch { /* already closed */ }
  Object.assign(s, { sock: null, qr: null, phone: null, failures: 0, lastError: null, nextRetryAt: null, connectedAt: null });
}

// --------------------------------------------------------------------------
// HTTP API
// --------------------------------------------------------------------------
function readJson(req) {
  return new Promise((resolve, reject) => {
    const chunks = []; let size = 0;
    req.on('data', (c) => { size += c.length; if (size > 25 * 1024 * 1024) { reject(new Error('too large')); req.destroy(); } else chunks.push(c); });
    req.on('end', () => { try { resolve(JSON.parse(Buffer.concat(chunks).toString() || '{}')); } catch (e) { reject(e); } });
    req.on('error', reject);
  });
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
});

async function handleSend(body) {
  const slot = slotOf(body);
  const s = sessions[slot];
  if (s.state !== 'connected') throw fail(409, `WhatsApp ${slot} number is not linked.`);
  const digits = String(body.phone || '').replace(/\D/g, '');
  if (digits.length < 8) throw fail(422, 'Invalid phone');
  const [hit] = (await s.sock.onWhatsApp(digits)) || [];
  if (!hit?.exists) throw fail(422, 'This number is not on WhatsApp');
  const jid = hit.jid;
  if (body.file_base64) {
    const buf = Buffer.from(body.file_base64, 'base64');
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

const server = http.createServer(async (req, res) => {
  if (req.headers['x-token'] !== TOKEN) return reply(res, 401, { error: 'unauthorized' });
  try {
    if (req.method === 'GET' && req.url === '/status') {
      // Top-level fields describe the primary (older ERP builds read these).
      return reply(res, 200, {
        ...view(PRIMARY),
        version: API_VERSION,
        slots: SLOTS,
        sessions: Object.fromEntries(SLOTS.map((s) => [s, view(s)])),
        service: serviceInfo(),
      });
    }
    if (req.method === 'POST' && req.url === '/send') {
      const slot = await handleSend(await readJson(req));
      return reply(res, 200, { ok: true, slot });
    }
    if (req.method === 'POST' && req.url === '/start') {
      const slot = slotOf(await readJson(req));
      if (sessions[slot].state === 'off') await start(slot);
      return reply(res, 200, view(slot));
    }
    if (req.method === 'POST' && req.url === '/reconnect') {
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
        await start(slot);
      }
      return reply(res, 200, view(slot));
    }
    if (req.method === 'POST' && req.url === '/logout') {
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
