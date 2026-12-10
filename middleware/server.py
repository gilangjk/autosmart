"""Qiscus -> AutoSmart CRM integration middleware.

  POST /webhooks/qiscus/new-session   Qiscus New Session webhook (R1-R4)
  GET  /admin/events[?status=dead]    event log / dead-letter list (JSON)
  POST /admin/replay                  move dead-letter events back to the queue
                                      body: {"keys": [...]} (optional, default all dead)
  POST /admin/fix-phone               correct the phone of a needs_review event and send it
                                      body: {"key": "qiscus:...", "phone": "+62 812-..."}
  POST /admin/resolve                 close a dead / needs_review event without sending it
                                      body: {"key": "qiscus:...", "note": "...", "lead_id": "LD-..."}
  GET  /healthz                       liveness + queue counters

Run:  python3 -m middleware.server
"""
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from middleware.crm_client import CRMClient
from middleware.mapping import MalformedWebhook, NotALeadEvent, idempotency_key, to_lead
from middleware.phone import normalize
from middleware.store import EventStore
from middleware.worker import DeliveryWorker

log = logging.getLogger("middleware")


def _f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


class Config:
    def __init__(self):
        self.host = os.environ.get("MW_HOST", "127.0.0.1")
        self.port = int(os.environ.get("MW_PORT", "5050"))
        self.crm_base_url = os.environ.get("CRM_BASE_URL", "http://127.0.0.1:4000")
        self.crm_token = os.environ.get("CRM_API_TOKEN", "autosmart-dev-token")
        # Must be longer than the CRM's worst case (10s) so a slow-but-successful call is not
        # mistaken for a failure; we never hold Qiscus's request while waiting.
        self.crm_timeout = _f("CRM_TIMEOUT_SECONDS", 15)
        self.default_country = os.environ.get("DEFAULT_COUNTRY", "MY").upper()
        self.data_file = os.environ.get("MW_DATA_FILE", "data/middleware_events.json") or None
        self.max_attempts = int(_f("MAX_ATTEMPTS", 5))
        self.backoff_base = _f("BACKOFF_BASE_SECONDS", 1)
        self.backoff_max = _f("BACKOFF_MAX_SECONDS", 60)
        self.returning_window_days = _f("RETURNING_CUSTOMER_WINDOW_DAYS", 30)
        self.webhook_secret = os.environ.get("WEBHOOK_SECRET", "")
        self.max_body = 1024 * 1024


class App:
    def __init__(self, config=None, crm_extra_headers=None):
        self.config = c = config or Config()
        self.store = EventStore(c.data_file)
        self.client = CRMClient(c.crm_base_url, c.crm_token, c.crm_timeout, crm_extra_headers)
        self.worker = DeliveryWorker(self.store, self.client, c.max_attempts, c.backoff_base, c.backoff_max)

    def handle_webhook(self, raw):
        """Returns (http_status, body). Fast: never calls the CRM inline."""
        try:
            webhook = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            log.warning("webhook rejected: invalid JSON (%d bytes)", len(raw))
            return 400, {"status": "rejected", "reason": "invalid JSON"}

        key = idempotency_key(webhook) if isinstance(webhook, dict) else None
        try:
            lead, info = to_lead(webhook, self.config.default_country)
        except NotALeadEvent as e:
            if key:
                self.store.record_ignored(key, str(e))
            log.info("webhook ignored key=%s: %s", key, e)
            return 200, {"status": "ignored", "reason": str(e)}
        except MalformedWebhook as e:
            log.warning("webhook rejected key=%s: %s", key, e)
            return 400, {"status": "rejected", "reason": str(e)}

        decision, ev = self.store.accept(key, lead, info, self.config.returning_window_days)
        if decision == "duplicate":
            log.info("duplicate webhook key=%s (event is %s, lead=%s) - no new lead",
                     key, ev["status"], ev.get("lead_id"))
            return 200, {"status": "duplicate", "event_status": ev["status"], "lead_id": ev.get("lead_id")}
        if decision == "review":
            log.error("lead needs review key=%s: %s", key, ev["last_error"])
            return 200, {"status": "needs_review", "reason": ev["last_error"]}
        if decision == "skipped":
            log.info("returning customer key=%s: %s", key, ev["skipped_because"])
            return 200, {"status": "skipped_returning_customer", "lead_id": ev.get("lead_id")}

        self.worker.schedule(key)
        log.info("webhook accepted key=%s source=%s phone=%s -> queued for CRM",
                 key, lead["source"], lead.get("phone"))
        return 202, {"status": "accepted", "key": key}

    def fix_phone(self, body):
        """Human correction for a needs_review event. Returns (http_status, body)."""
        if not isinstance(body, dict) or not body.get("key") or not body.get("phone"):
            return 400, {"error": "validation_error", "reason": "body must be {\"key\": ..., \"phone\": ...}"}
        key, raw = body["key"], body["phone"]
        # The correction goes through the same normalizer, so an admin can't store a bad number either.
        phone, err = normalize(raw, self.config.default_country)
        if not phone:
            log.warning("fix-phone rejected key=%s phone=%r: %s", key, raw, err)
            return 400, {"error": "invalid_phone", "reason": "%r: %s" % (raw, err)}

        decision, ev = self.store.fix_phone(key, phone, self.config.returning_window_days)
        if decision == "not_found":
            return 404, {"error": "not_found", "reason": "no event with key %s" % key}
        if decision == "conflict":
            return 409, {"error": "conflict",
                         "reason": "event is %s, only needs_review events can be fixed" % ev["status"]}
        if decision == "skipped":
            log.info("fix-phone key=%s phone=%s: %s", key, phone, ev["skipped_because"])
            return 200, {"status": "skipped_returning_customer", "phone": phone, "lead_id": ev.get("lead_id")}

        self.worker.schedule(key)
        log.info("fix-phone key=%s phone %r -> %s, queued for CRM", key, ev["info"].get("phone_raw"), phone)
        return 202, {"status": "accepted", "key": key, "phone": phone}

    def resolve(self, body):
        """Human decision to close a dead / needs_review event. Returns (http_status, body)."""
        if not isinstance(body, dict) or not body.get("key") or not str(body.get("note") or "").strip():
            return 400, {"error": "validation_error",
                         "reason": "body must be {\"key\": ..., \"note\": ..., \"lead_id\": optional}"}
        key, note = body["key"], str(body["note"]).strip()
        lead_id = str(body["lead_id"]).strip() if body.get("lead_id") else None
        decision, ev = self.store.resolve(key, note, lead_id)
        if decision == "not_found":
            return 404, {"error": "not_found", "reason": "no event with key %s" % key}
        if decision == "conflict":
            return 409, {"error": "conflict",
                         "reason": "event is %s, only dead or needs_review events can be resolved" % ev["status"]}
        log.info("event resolved by admin key=%s from=%s lead_id=%s: %s",
                 key, ev["resolution"]["from_status"], lead_id, note)
        return 200, {"status": "resolved", "key": key, "from_status": ev["resolution"]["from_status"],
                     "lead_id": ev.get("lead_id")}


def make_handler(app):
    cfg = app.config

    class Handler(BaseHTTPRequestHandler):
        server_version = "AutoSmartQiscusMiddleware/1.0"

        def log_message(self, fmt, *args):
            pass

        def _send(self, status, body):
            raw = json.dumps(body, indent=1).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                log.warning("caller disconnected before response")

        def _read_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > cfg.max_body:
                return None
            return self.rfile.read(length) if length else b""

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/healthz":
                counts = {}
                for ev in app.store.all():
                    counts[ev["status"]] = counts.get(ev["status"], 0) + 1
                return self._send(200, {"ok": True, "events": counts})
            if url.path == "/admin/events":
                status = parse_qs(url.query).get("status", [None])[0]
                evs = app.store.all()
                if status:
                    evs = [e for e in evs if e["status"] == status]
                return self._send(200, {"data": evs})
            return self._send(404, {"error": "not_found"})

        def do_POST(self):
            url = urlparse(self.path)
            if url.path == "/webhooks/qiscus/new-session":
                if cfg.webhook_secret:
                    given = self.headers.get("X-Webhook-Secret") or parse_qs(url.query).get("secret", [""])[0]
                    if given != cfg.webhook_secret:
                        log.warning("webhook rejected: bad secret")
                        return self._send(401, {"status": "rejected", "reason": "unauthorized"})
                raw = self._read_body()
                if raw is None:
                    return self._send(413, {"status": "rejected", "reason": "body too large"})
                try:
                    status, body = app.handle_webhook(raw)
                except Exception:
                    # We could not even persist the event: ask Qiscus to redeliver.
                    log.exception("failed to accept webhook")
                    status, body = 500, {"status": "error", "reason": "could not store event, please retry"}
                return self._send(status, body)

            if url.path == "/admin/replay":
                raw = self._read_body() or b"{}"
                try:
                    keys = json.loads(raw.decode("utf-8") or "{}").get("keys")
                except (ValueError, AttributeError):
                    return self._send(400, {"error": "invalid JSON"})
                moved = app.store.requeue(set(keys) if keys else None)
                for k in moved:
                    app.worker.schedule(k)
                log.info("replayed %d dead-letter event(s)", len(moved))
                return self._send(200, {"replayed": moved})

            if url.path == "/admin/fix-phone":
                raw = self._read_body() or b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    return self._send(400, {"error": "invalid JSON"})
                return self._send(*app.fix_phone(body))

            if url.path == "/admin/resolve":
                raw = self._read_body() or b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    return self._send(400, {"error": "invalid JSON"})
                return self._send(*app.resolve(body))
            return self._send(404, {"error": "not_found"})

    return Handler


class _Server(ThreadingHTTPServer):
    # The stdlib default listen backlog is 5: a burst of simultaneous webhooks would get
    # "connection reset" before a thread even picks them up.
    request_queue_size = 128


def build(config=None, crm_extra_headers=None):
    app = App(config, crm_extra_headers)
    httpd = _Server((app.config.host, app.config.port), make_handler(app))
    httpd.daemon_threads = True
    return httpd, app


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s")
    httpd, app = build()
    c = app.config
    app.worker.start()
    log.info("middleware on http://%s:%s/webhooks/qiscus/new-session -> CRM %s",
             c.host, c.port, c.crm_base_url)
    log.info("default country=%s, crm timeout=%ss, max attempts=%d, returning-customer window=%gd",
             c.default_country, c.crm_timeout, c.max_attempts, c.returning_window_days)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.worker.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
