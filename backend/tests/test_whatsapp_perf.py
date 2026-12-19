"""WhatsApp performance overhaul: background send queue, status cache, sidecar hygiene.

A real local HTTP server stands in for the Node sidecar so the service's
urllib layer, token header, /send-file raw upload and timeouts are exercised
end to end, with configurable delays.
"""
import base64
import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

os.environ["KT_WHATSAPP_AUTOSTART"] = "0"

from app.services import whatsapp_service as wa  # noqa: E402
from app.models.whatsapp import WhatsAppMessageLog  # noqa: E402


# --------------------------------------------------------------------------- #
# Fake sidecar
# --------------------------------------------------------------------------- #
class FakeSidecar:
    def __init__(self, token):
        self.token = token
        self.requests = []          # (method, path, slot, body_len)
        self.lock = threading.Lock()
        self.send_delay = 0.0
        self.status_delay = 0.0
        self.states = {"primary": "connected", "secondary": "connected"}
        self.fail_slots = set()     # 409 "not linked" for these slots
        self.recipient_bad = False  # 422 on every send
        self.fail_after_parts = None  # fail every send once this many parts went out
        self.parts_ok = 0
        self.received = []          # (path, meta/body dict, raw bytes)

    def count(self, prefix):
        with self.lock:
            return sum(1 for r in self.requests if r[1].startswith(prefix))

    def sends(self):
        with self.lock:
            return [r[2] for r in self.requests if r[1] in ("/send", "/send-file")]

    def status_body(self):
        sessions = {s: {"slot": s, "state": st, "phone": "91999000111" + str(i) if st == "connected" else None}
                    for i, (s, st) in enumerate(self.states.items())}
        return {**sessions["primary"], "version": 4, "slots": list(self.states), "sessions": sessions,
                "service": {"pid": 4242}}


def _handler(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _reply(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def do_GET(self):
            with fake.lock:
                fake.requests.append(("GET", self.path, None, 0))
            if self.headers.get("X-Token") != fake.token:
                return self._reply(401, {"error": "unauthorized"})
            if self.path.startswith("/status"):
                time.sleep(fake.status_delay)
                return self._reply(200, fake.status_body())
            self._reply(404, {"error": "not found"})

        def do_POST(self):
            raw = self._body()
            if self.headers.get("X-Token") != fake.token:
                return self._reply(401, {"error": "unauthorized"})
            if self.path == "/send-file":
                meta = json.loads(base64.b64decode(self.headers["X-WA-Meta"]))
                meta["mimetype"] = self.headers.get("Content-Type")
            else:
                meta = json.loads(raw or b"{}")
            slot = meta.get("slot", "primary")
            with fake.lock:
                fake.requests.append(("POST", self.path, slot, len(raw)))
            if self.path in ("/send", "/send-file"):
                time.sleep(fake.send_delay)
                if fake.recipient_bad:
                    return self._reply(422, {"error": "This number is not on WhatsApp"})
                if slot in fake.fail_slots or (fake.fail_after_parts is not None
                                               and fake.parts_ok >= fake.fail_after_parts):
                    return self._reply(409, {"error": f"WhatsApp {slot} number is not linked."})
                fake.parts_ok += 1
                fake.received.append((self.path, meta, raw if self.path == "/send-file" else None))
                return self._reply(200, {"ok": True, "slot": slot})
            if self.path in ("/start", "/reconnect"):
                return self._reply(200, {"slot": slot, "state": "connecting"})
            if self.path == "/logout":
                return self._reply(200, {"ok": True})
            self._reply(404, {"error": "not found"})
    return H


@pytest.fixture()
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "get_state_dir", lambda: str(tmp_path))
    wa._reset_token_cache()
    token = wa._get_token()
    f = FakeSidecar(token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(f))
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(wa, "SIDECAR_URL", f"http://127.0.0.1:{server.server_address[1]}")
    # The poller must never spawn a real node process in tests.
    monkeypatch.setattr(wa, "ensure_sidecar_running", lambda: (True, "running"))
    yield f
    wa.stop_poller(timeout=3)
    wa.wait_until_idle(15)
    server.shutdown()
    server.server_close()
    wa._reset_token_cache()


@pytest.fixture(autouse=True)
def _clean():
    wa.stop_poller(timeout=3)
    wa._reset_status_cache()
    yield
    wa.wait_until_idle(15)
    wa.stop_poller(timeout=3)
    wa._reset_status_cache()


@pytest.fixture()
def enabled(client, auth_headers, monkeypatch):
    """WhatsApp switched on, without the settings route starting the poller."""
    monkeypatch.setattr(wa, "start_poller", lambda: None)
    r = client.put("/api/whatsapp/settings", json={"enabled": True, "default_country_code": "91"}, headers=auth_headers)
    assert r.status_code == 200
    return True


def _token_for(username):
    from app.utils.auth import create_access_token
    return {"Authorization": f"Bearer {create_access_token(data={'sub': username})}"}


def _msg(client, headers, mid):
    return client.get(f"/api/whatsapp/messages/{mid}", headers=headers).json()


def _wait_status(client, headers, mid, want, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = _msg(client, headers, mid)
        if body.get("status") in want:
            return body
        time.sleep(0.05)
    raise AssertionError(f"message {mid} never reached {want}: {_msg(client, headers, mid)}")


PDF = lambda n: ("files", (n, b"%PDF-1.4 " + n.encode(), "application/pdf"))  # noqa: E731


# --------------------------------------------------------------------------- #
# Background send queue
# --------------------------------------------------------------------------- #
def test_send_returns_fast_while_sidecar_is_slow(client, auth_headers, enabled, fake):
    fake.send_delay = 3.0
    t0 = time.monotonic()
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "kind": "lab_report", "message": "hi"},
                    files=[PDF("a.pdf")], headers=auth_headers)
    elapsed = time.monotonic() - t0
    assert r.status_code == 202, r.text
    print(f"/send returned 202 in {elapsed * 1000:.0f} ms (sidecar send takes 3000 ms)")
    assert elapsed < 0.5, f"/send took {elapsed:.2f}s"
    first = r.json()["id"]
    # A second send waits in the queue behind the first (one worker, sequential).
    r2 = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "second"}, headers=auth_headers)
    assert r2.status_code == 202
    second = r2.json()["id"]

    assert _wait_status(client, auth_headers, first, {"sending"})["status"] == "sending"
    assert _msg(client, auth_headers, second)["status"] == "queued"

    # The rest of the ERP keeps answering while the sidecar is busy.
    for path in ("/health", "/api/whatsapp/settings", "/api/whatsapp/status"):
        t0 = time.monotonic()
        assert client.get(path, headers=auth_headers).status_code == 200
        assert time.monotonic() - t0 < 0.5, path

    done = _wait_status(client, auth_headers, first, {"sent", "failed"})
    assert done["status"] == "sent" and done["sent_via"] == "primary" and done["failover"] is False
    assert done["delivered"] == 1 and done["attachments"] == 1 and done["error"] is None
    assert _wait_status(client, auth_headers, second, {"sent", "failed"})["status"] == "sent"
    # Attachment went out as raw bytes on /send-file with metadata in a header.
    path, meta, raw = fake.received[0]
    assert path == "/send-file" and raw == b"%PDF-1.4 a.pdf"
    assert meta == {"slot": "primary", "phone": "919876543210", "text": "hi", "filename": "a.pdf",
                    "mimetype": "application/pdf"}
    assert fake.received[1][0] == "/send" and fake.received[1][1]["text"] == "second"


def test_failed_send_records_error(client, auth_headers, enabled, fake):
    fake.fail_slots = {"primary", "secondary"}
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "x"}, headers=auth_headers)
    body = _wait_status(client, auth_headers, r.json()["id"], {"sent", "failed"})
    assert body["status"] == "failed"
    assert "Primary" in body["error"] and "Secondary" in body["error"]
    assert fake.sends() == ["primary", "secondary"]


def test_failover_primary_to_secondary(client, auth_headers, enabled, fake, db_session):
    fake.fail_slots = {"primary"}
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m", "kind": "lab_report"},
                    files=[PDF("a.pdf"), PDF("b.pdf")], headers=auth_headers)
    body = _wait_status(client, auth_headers, r.json()["id"], {"sent", "failed"})
    assert body["status"] == "sent" and body["sent_via"] == "secondary" and body["failover"] is True
    assert body["delivered"] == 2
    assert fake.sends() == ["primary", "secondary", "secondary"]
    # The audit trail is written by the worker, as before.
    from app.models.audit import AuditLog
    row = db_session.query(AuditLog).filter(AuditLog.action == "whatsapp_send").order_by(AuditLog.id.desc()).first()
    assert row and "via secondary number" in row.description and "a.pdf, b.pdf" in row.description


def test_cached_status_prefers_connected_slot(client, auth_headers, enabled, fake):
    # The poller knows the primary is down: go straight to the secondary.
    wa._store_status(wa._normalize_conn({"state": "qr", "sessions": {
        "primary": {"state": "qr"}, "secondary": {"state": "connected"}}}), True, "running")
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=auth_headers)
    body = _wait_status(client, auth_headers, r.json()["id"], {"sent", "failed"})
    assert body["status"] == "sent" and body["sent_via"] == "secondary"
    assert fake.sends() == ["secondary"]


def test_recipient_problem_does_not_fail_over(client, auth_headers, enabled, fake):
    fake.recipient_bad = True
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=auth_headers)
    body = _wait_status(client, auth_headers, r.json()["id"], {"sent", "failed"})
    assert body["status"] == "failed" and "not on WhatsApp" in body["error"]
    assert fake.sends() == ["primary"]


def test_partial_attachments(client, auth_headers, enabled, fake):
    fake.fail_after_parts = 1
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"},
                    files=[PDF("a.pdf"), PDF("b.pdf")], headers=auth_headers)
    body = _wait_status(client, auth_headers, r.json()["id"], {"sent", "failed"})
    assert body["status"] == "failed" and body["delivered"] == 1
    assert "(1 of 2 attachments were already delivered)" in body["error"]
    assert body["sent_via"] == "primary"


def test_message_status_auth(client, auth_headers, enabled, fake):
    doctor = _token_for("testdoctor")
    reception = _token_for("testreceptionist")
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=doctor)
    assert r.status_code == 202, r.text
    mid = r.json()["id"]
    assert client.get(f"/api/whatsapp/messages/{mid}", headers=doctor).status_code == 200
    assert client.get(f"/api/whatsapp/messages/{mid}", headers=auth_headers).status_code == 200  # admin
    assert client.get(f"/api/whatsapp/messages/{mid}", headers=reception).status_code == 404
    assert client.get(f"/api/whatsapp/messages/{mid}").status_code in (401, 403)
    assert client.get("/api/whatsapp/messages/99999999", headers=auth_headers).status_code == 404


def test_restart_marks_leftover_rows_failed(db_session):
    rows = [WhatsAppMessageLog(kind="custom", status=s, attachments=0, delivered=0, phone_last4="0000")
            for s in ("queued", "sending", "sent")]
    db_session.add_all(rows)
    db_session.commit()
    wa.on_startup(db_session)
    for r in rows:
        db_session.refresh(r)
    assert [r.status for r in rows] == ["failed", "failed", "sent"]
    assert rows[0].error == wa.INTERRUPTED_ERROR and rows[1].error == wa.INTERRUPTED_ERROR
    assert rows[2].error is None
    assert not wa.poller_running()  # KT_WHATSAPP_AUTOSTART=0


def test_queue_full_returns_503(client, auth_headers, enabled, fake, monkeypatch, db_session):
    before = db_session.query(WhatsAppMessageLog).count()
    monkeypatch.setattr(wa, "queue_full", lambda: True)
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=auth_headers)
    assert r.status_code == 503 and r.json()["detail"] == "WhatsApp queue is full, try again shortly"
    monkeypatch.setattr(wa, "queue_full", lambda: False)

    # Lost the race for the last slot: the row is removed, not left "queued".
    def full(job):
        raise wa.QueueFull()
    monkeypatch.setattr(wa, "enqueue", full)
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=auth_headers)
    assert r.status_code == 503
    db_session.expire_all()
    assert db_session.query(WhatsAppMessageLog).count() == before
    assert fake.sends() == []


def test_enqueue_bounded(monkeypatch):
    monkeypatch.setattr(wa, "_send_queue", queue.Queue(maxsize=1))
    monkeypatch.setattr(wa, "start_worker", lambda: None)
    job = wa.SendJob(log_id=0, user_id=None, kind="custom", patient_ref=None, number="1", text="t",
                     attachments=[], bind=None)
    wa.enqueue(job)
    assert wa.queue_full()
    with pytest.raises(wa.QueueFull):
        wa.enqueue(job)


def test_stats_counts_pending_separately(client, auth_headers, enabled, fake, db_session):
    before = client.get("/api/whatsapp/stats", headers=auth_headers).json()
    db_session.add(WhatsAppMessageLog(kind="lab_report", status="queued", attachments=1, delivered=0,
                                      phone_last4="0000"))
    db_session.commit()
    after = client.get("/api/whatsapp/stats", headers=auth_headers).json()
    assert after["failed"] == before["failed"] and after["sent"] == before["sent"]
    assert after["pending"] == before["pending"] + 1
    fake.fail_slots = {"primary", "secondary"}
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=auth_headers)
    _wait_status(client, auth_headers, r.json()["id"], {"failed"})
    fake.fail_slots = set()
    r = client.post("/api/whatsapp/send", data={"phone": "9876543210", "message": "m"}, headers=auth_headers)
    _wait_status(client, auth_headers, r.json()["id"], {"sent"})
    final = client.get("/api/whatsapp/stats", headers=auth_headers).json()
    assert final["failed"] == before["failed"] + 1 and final["sent"] == before["sent"] + 1
    db_session.query(WhatsAppMessageLog).filter(WhatsAppMessageLog.status == "queued").delete()
    db_session.commit()


# --------------------------------------------------------------------------- #
# Status cache + poller
# --------------------------------------------------------------------------- #
def test_status_and_connection_served_from_cache(client, auth_headers, enabled, fake):
    fake.states = {"primary": "qr", "secondary": "connected"}
    wa.refresh_status()  # what the poller does
    n = len(fake.requests)
    for _ in range(20):
        assert client.get("/api/whatsapp/status", headers=auth_headers).json() == {
            "enabled": True, "connected": True, "connected_slots": ["secondary"]}
    conn = client.get("/api/whatsapp/connection", headers=auth_headers).json()
    assert conn["sessions"]["secondary"]["state"] == "connected" and conn["service"]["running"] is True
    diag = client.get("/api/whatsapp/diagnostics", headers=auth_headers).json()
    assert diag["running"] is True and diag["status_age_s"] is not None
    assert len(fake.requests) == n, "status routes must not call the sidecar"


def test_status_is_fast_when_sidecar_hangs(client, auth_headers, enabled, fake):
    wa.refresh_status()
    fake.status_delay = 3.0
    t0 = time.monotonic()
    for _ in range(10):
        client.get("/api/whatsapp/status", headers=auth_headers)
    assert time.monotonic() - t0 < 1.0


def test_stale_cache_reports_stopped(client, auth_headers, enabled, fake):
    wa.refresh_status()
    assert wa.get_connection()["state"] == "connected"
    with wa._status_lock:
        wa._status["at"] = time.monotonic() - (wa.STATUS_STALE_S + 5)
    conn = wa.get_connection()
    assert conn["state"] == "stopped" and "not been refreshed" in conn["message"]
    assert client.get("/api/whatsapp/status", headers=auth_headers).json()["connected"] is False
    body = client.get("/api/whatsapp/connection", headers=auth_headers).json()
    assert body["state"] == "stopped" and "not been refreshed" in body["message"]
    assert body["service"]["running"] is False


def test_no_snapshot_yet_reports_starting(client, auth_headers, enabled, fake):
    body = client.get("/api/whatsapp/connection", headers=auth_headers).json()
    assert body["state"] == "starting" and "message" not in body


def test_sidecar_down_records_health(monkeypatch, fake):
    monkeypatch.setattr(wa, "SIDECAR_URL", "http://127.0.0.1:9")  # nothing listens
    monkeypatch.setattr(wa, "ensure_sidecar_running", lambda: (False, "Node.js was not found."))
    conn = wa.refresh_status()
    assert conn["state"] == "stopped"
    assert wa.service_health() == (False, "Node.js was not found.")


def test_poller_and_admin_action_refresh(client, auth_headers, enabled, fake, monkeypatch):
    monkeypatch.setattr(wa, "POLL_FAST_S", 30.0)
    monkeypatch.setattr(wa, "POLL_SLOW_S", 30.0)
    # `enabled` stubbed start_poller out; run the real background poller here.
    monkeypatch.setattr(wa, "start_poller", _real_start_poller)
    wa.start_poller()
    assert _wait(lambda: fake.count("/status") >= 1)
    n = fake.count("/status")
    time.sleep(0.3)
    assert fake.count("/status") == n  # long interval: no extra polls
    r = client.post("/api/whatsapp/connection/primary/reconnect", headers=auth_headers)
    assert r.status_code == 200
    assert _wait(lambda: fake.count("/status") > n), "admin action should wake the poller"
    # The settings page watching: the poller forwards watch=1 to the sidecar.
    m = fake.count("/status?watch=1")
    assert client.get("/api/whatsapp/connection?watch=1", headers=auth_headers).status_code == 200
    assert _wait(lambda: fake.count("/status?watch=1") > m)
    wa.stop_poller(timeout=3)
    assert not wa.poller_running()


def test_poll_interval(monkeypatch):
    monkeypatch.setattr(wa, "_last_watch_mono", None)
    linked = {"sessions": {"primary": {"state": "connected"}, "secondary": {"state": "off"}}}
    assert wa._next_poll_interval(linked) == wa.POLL_SLOW_S
    both = {"sessions": {"primary": {"state": "connected"}, "secondary": {"state": "connected"}}}
    assert wa._next_poll_interval(both) == wa.POLL_SLOW_S
    qr = {"sessions": {"primary": {"state": "qr"}, "secondary": {"state": "connected"}}}
    assert wa._next_poll_interval(qr) == wa.POLL_FAST_S
    assert wa._next_poll_interval(None) == wa.POLL_FAST_S
    monkeypatch.setattr(wa, "_last_watch_mono", time.monotonic())
    assert wa._next_poll_interval(both) == wa.POLL_FAST_S  # admin watching


# --------------------------------------------------------------------------- #
# Sidecar process hygiene
# --------------------------------------------------------------------------- #
def test_token_read_once(monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "get_state_dir", lambda: str(tmp_path))
    wa._reset_token_cache()
    tok = wa._get_token()
    path = wa._token_path()
    assert open(path).read() == tok
    opens = []
    real_open = open

    def counting_open(p, *a, **k):
        opens.append(p)
        return real_open(p, *a, **k)
    monkeypatch.setattr("builtins.open", counting_open)
    for _ in range(50):
        assert wa._get_token() == tok
    assert path not in opens
    wa._reset_token_cache()


def test_log_rotation(tmp_path):
    log = tmp_path / "sidecar.log"
    log.write_bytes(b"old line\n" * 10)
    assert wa._rotate_log(str(log), max_bytes=1024) is False  # small: untouched
    log.write_bytes(b"x" * 2048)
    assert wa._rotate_log(str(log), max_bytes=1024) is True
    assert not log.exists() and (tmp_path / "sidecar.log.1").stat().st_size == 2048
    log.write_bytes(b"y" * 2048)
    assert wa._rotate_log(str(log), max_bytes=1024) is True
    log.write_bytes(b"z" * 2048)
    assert wa._rotate_log(str(log), max_bytes=1024) is True
    assert (tmp_path / "sidecar.log.1").read_bytes()[:1] == b"z"
    assert (tmp_path / "sidecar.log.2").read_bytes()[:1] == b"y"
    assert not (tmp_path / "sidecar.log.3").exists()  # keeps two
    assert wa._rotate_log(str(tmp_path / "missing.log")) is False


def test_log_tail_after_rotation(monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "get_state_dir", lambda: str(tmp_path))
    os.makedirs(tmp_path / "whatsapp")
    path = wa._log_path()
    with open(path, "wb") as fh:
        fh.write(b"a" * 2048)
    wa._rotate_log(path, max_bytes=1024)
    with open(path, "ab") as fh:
        fh.write(b"fresh line\n")
    assert wa.log_tail() == ["fresh line"]


class _FakeProc:
    pid = 777
    returncode = None

    def poll(self):
        return None


def _spawn_with(monkeypatch, tmp_path, windows):
    sdir = tmp_path / "whatsapp-sidecar"
    (sdir / "node_modules").mkdir(parents=True)
    (sdir / "index.js").write_text("// stub\n")
    seen = {}

    def fake_popen(args, **kwargs):
        seen["args"], seen["kwargs"] = args, kwargs
        return _FakeProc()
    monkeypatch.setattr(wa, "_is_windows", lambda: windows)
    monkeypatch.setattr(wa.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(wa, "_find_node", lambda: "/opt/node/bin/node")
    monkeypatch.setattr(wa, "_sidecar_dir", lambda: str(sdir))
    monkeypatch.setattr(wa, "_probe", lambda: "down")
    monkeypatch.setattr(wa, "get_state_dir", lambda: str(tmp_path))
    monkeypatch.setattr(wa, "_proc", None)
    monkeypatch.setattr(wa, "_logf", None)
    monkeypatch.setattr(wa, "_last_spawn_mono", None)
    monkeypatch.setattr(wa, "_svc", {"spawns": 0, "last_spawn_at": None, "last_exit_code": None,
                                     "last_exit_at": None, "last_error": None})
    wa._reset_token_cache()
    try:
        assert wa.ensure_sidecar_running() == (True, "starting")
    finally:
        wa._close_log()
        wa._reset_token_cache()
    return seen


def test_windows_spawn_flags_and_node_args(monkeypatch, tmp_path):
    seen = _spawn_with(monkeypatch, tmp_path, windows=True)
    assert seen["args"] == ["/opt/node/bin/node", "--max-old-space-size=256", "index.js"]
    assert seen["kwargs"]["creationflags"] == 0x08000000 | 0x00004000
    assert seen["kwargs"]["env"]["WA_PARENT_PID"] == str(os.getpid())


def test_posix_spawn_has_no_creationflags(monkeypatch, tmp_path):
    seen = _spawn_with(monkeypatch, tmp_path, windows=False)
    assert "creationflags" not in seen["kwargs"]
    assert seen["args"][1] == "--max-old-space-size=256"


def test_spawn_rotates_big_log(monkeypatch, tmp_path):
    os.makedirs(tmp_path / "whatsapp")
    big = tmp_path / "whatsapp" / "sidecar.log"
    big.write_bytes(b"x" * (wa.LOG_MAX_BYTES + 10))
    _spawn_with(monkeypatch, tmp_path, windows=False)
    assert (tmp_path / "whatsapp" / "sidecar.log.1").stat().st_size == wa.LOG_MAX_BYTES + 10
    assert big.stat().st_size == 0


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
_real_start_poller = wa.start_poller


def _wait(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()
