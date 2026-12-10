"""Mock AutoSmart CRM.

Implements Appendix B of the AutoSmart test, including the unreliable behaviour
the real CRM has:
  * no duplicate checking (every successful call creates a lead)
  * slow responses (up to 10s) where the lead IS still created
  * 503 / 500 temporary errors (lead NOT created)
  * 429 with a Retry-After header (lead NOT created)

Behaviour can be forced per request with the header
    X-Mock-Scenario: normal | slow | error | error_500 | rate_limit
or happen randomly, controlled by env vars (see README).

Endpoints
  POST   /api/leads   create a lead            (Bearer auth)
  GET    /api/leads   list leads as JSON       (Bearer auth)
  DELETE /api/leads   wipe all leads (testing) (Bearer auth)
  POST   /_mock/scenarios  script the next responses, e.g. {"next":["error","error"]}
  GET    /leads       HTML leads view for reviewers
  GET    /healthz     liveness check

Run:  python3 -m crm.server
"""
import json
import logging
import os
import random
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from crm.store import LeadStore
from crm.validation import validate_lead
from crm import view


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class Config:
    def __init__(self):
        self.host = os.environ.get("CRM_HOST", "127.0.0.1")
        self.port = int(os.environ.get("CRM_PORT", "4000"))
        self.token = os.environ.get("CRM_API_TOKEN", "autosmart-dev-token")
        data_file = os.environ.get("CRM_DATA_FILE", "data/crm_leads.json")
        self.data_file = data_file or None
        # Random chaos probabilities (0..1). Set all to 0 for a fully predictable CRM.
        self.p_slow = _env_float("CRM_CHAOS_SLOW", 0.10)
        self.p_error = _env_float("CRM_CHAOS_ERROR", 0.05)
        self.p_rate_limit = _env_float("CRM_CHAOS_RATE_LIMIT", 0.05)
        # How long a "slow" response takes. Spec says up to 10s.
        self.slow_min = _env_float("CRM_SLOW_MIN_SECONDS", 6)
        self.slow_max = _env_float("CRM_SLOW_MAX_SECONDS", 10)
        self.retry_after = int(_env_float("CRM_RETRY_AFTER_SECONDS", 2))


SCENARIOS = ("normal", "slow", "error", "error_500", "rate_limit")

log = logging.getLogger("mock-crm")


class CRMState:
    def __init__(self, config):
        self.config = config
        self.store = LeadStore(config.data_file)
        # Recent API calls, shown on the leads view so reviewers can see 503/429/slow.
        self.calls = deque(maxlen=50)
        self._calls_lock = threading.Lock()
        # Scripted scenarios for tests/demos: consumed one per POST /api/leads.
        self.scenario_queue = deque()

    def record_call(self, entry):
        with self._calls_lock:
            self.calls.appendleft(entry)

    def recent_calls(self):
        with self._calls_lock:
            return list(self.calls)

    def pick_scenario(self, forced):
        if forced:
            return forced, "forced"
        with self._calls_lock:
            if self.scenario_queue:
                return self.scenario_queue.popleft(), "queued"
        r = random.random()
        c = self.config
        if r < c.p_error:
            return "error", "random"
        if r < c.p_error + c.p_rate_limit:
            return "rate_limit", "random"
        if r < c.p_error + c.p_rate_limit + c.p_slow:
            return "slow", "random"
        return "normal", "random"


def make_handler(state):
    cfg = state.config

    class Handler(BaseHTTPRequestHandler):
        server_version = "AutoSmartMockCRM/1.0"

        # quiet default access log; we log ourselves
        def log_message(self, fmt, *args):
            pass

        # ---------- helpers ----------
        def _send_json(self, status, body, headers=None):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                # Client gave up (e.g. middleware timeout during a slow response).
                log.warning("client disconnected before response was sent (status=%s)", status)

        def _send_html(self, status, html):
            raw = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self):
            auth = self.headers.get("Authorization", "")
            return auth == "Bearer " + cfg.token

        # ---------- routes ----------
        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/healthz":
                return self._send_json(200, {"ok": True})
            if url.path in ("/", "/leads"):
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                html = view.render(state.store.all(), state.recent_calls(), q)
                return self._send_html(200, html)
            if url.path == "/api/leads":
                if not self._authorized():
                    return self._send_json(401, {"error": "unauthorized"})
                return self._send_json(200, {"data": state.store.all()})
            return self._send_json(404, {"error": "not_found"})

        def do_DELETE(self):
            if urlparse(self.path).path != "/api/leads":
                return self._send_json(404, {"error": "not_found"})
            if not self._authorized():
                return self._send_json(401, {"error": "unauthorized"})
            state.store.reset()
            with state._calls_lock:
                state.calls.clear()
                state.scenario_queue.clear()
            log.info("all leads deleted")
            return self._send_json(200, {"deleted": True})

        def do_POST(self):
            if urlparse(self.path).path == "/_mock/scenarios":
                if not self._authorized():
                    return self._send_json(401, {"error": "unauthorized"})
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    nxt = json.loads(self.rfile.read(length).decode("utf-8") or "{}").get("next", [])
                except (ValueError, AttributeError):
                    nxt = None
                if not isinstance(nxt, list) or any(x not in SCENARIOS for x in nxt):
                    return self._send_json(400, {"error": "validation_error", "details": [
                        {"field": "next", "message": "list of: " + ", ".join(SCENARIOS)}]})
                with state._calls_lock:
                    state.scenario_queue.clear()
                    state.scenario_queue.extend(nxt)
                log.info("scenario queue set: %s", nxt)
                return self._send_json(200, {"queued": nxt})
            if urlparse(self.path).path != "/api/leads":
                return self._send_json(404, {"error": "not_found"})

            started = time.time()
            call = {
                "at": datetime.now(timezone.utc).strftime("%H:%M:%S"),
                "scenario": None,
                "status": None,
                "lead_id": None,
                "note": "",
            }

            def finish(status, body, headers=None, note=""):
                call["status"] = status
                call["note"] = note
                call["ms"] = int((time.time() - started) * 1000)
                state.record_call(call)
                log.info("POST /api/leads -> %s scenario=%s lead=%s %s",
                         status, call["scenario"], call["lead_id"], note)
                self._send_json(status, body, headers)

            if not self._authorized():
                return finish(401, {"error": "unauthorized"}, note="bad/missing token")

            forced = (self.headers.get("X-Mock-Scenario") or "").strip().lower() or None
            if forced and forced not in SCENARIOS:
                return finish(400, {"error": "validation_error", "details": [
                    {"field": "X-Mock-Scenario", "message": "must be one of: " + ", ".join(SCENARIOS)}]})
            scenario, how = state.pick_scenario(forced)
            call["scenario"] = scenario + ("" if how == "forced" else " (%s)" % how)

            # Failures that happen before the CRM does any work: no lead is created.
            if scenario == "rate_limit":
                return finish(429, {"error": "rate_limited"},
                              {"Retry-After": str(cfg.retry_after)}, note="rate limited")
            if scenario in ("error", "error_500"):
                code = 503 if scenario == "error" else 500
                return finish(code, {"error": "internal_error"}, note="temporary error")

            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8") or "null")
            except (ValueError, UnicodeDecodeError):
                return finish(400, {"error": "validation_error",
                                    "details": [{"field": "body", "message": "invalid JSON"}]},
                              note="invalid JSON")

            errors = validate_lead(body)
            if errors:
                return finish(400, {"error": "validation_error", "details": errors},
                              note="; ".join("%s %s" % (e["field"], e["message"]) for e in errors))

            # The lead is persisted BEFORE the slow delay: like the real CRM, it is
            # created even if the caller stops waiting.
            lead = state.store.create(body, meta={"scenario": scenario,
                                                  "user_agent": self.headers.get("User-Agent", "")})
            call["lead_id"] = lead["id"]

            if scenario == "slow":
                delay = random.uniform(cfg.slow_min, cfg.slow_max)
                log.info("slow scenario: lead %s saved, delaying response %.1fs", lead["id"], delay)
                time.sleep(delay)

            return finish(201, {"id": lead["id"], "status": lead["status"]},
                          note="slow response" if scenario == "slow" else "")

    return Handler


class _Server(ThreadingHTTPServer):
    # The stdlib default listen backlog is 5: a burst of simultaneous webhooks would get
    # "connection reset" before a thread even picks them up.
    request_queue_size = 128


def build_server(config=None):
    config = config or Config()
    state = CRMState(config)
    httpd = _Server((config.host, config.port), make_handler(state))
    httpd.daemon_threads = True
    return httpd, state


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    httpd, state = build_server()
    c = state.config
    log.info("Mock AutoSmart CRM on http://%s:%s  (leads view: /leads)", c.host, c.port)
    log.info("chaos: slow=%.0f%% error=%.0f%% rate_limit=%.0f%%  data=%s",
             c.p_slow * 100, c.p_error * 100, c.p_rate_limit * 100, c.data_file or "in-memory")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
