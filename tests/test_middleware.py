"""End-to-end tests: real middleware HTTP server -> real mock CRM, both in-process (R3, R4, R5).

The CRM's slow delay and the middleware's timeouts/backoff are shrunk so the suite runs in seconds.
"""
import json
import os
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request

from crm.server import Config as CRMConfig, build_server as build_crm
from middleware.server import Config as MWConfig, build as build_mw

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")
TOKEN = "test-token"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def sample_bytes(name):
    with open(os.path.join(SAMPLES, name), "rb") as f:
        return f.read()


def http(method, url, body=None, headers=None, timeout=10):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


class E2E(unittest.TestCase):
    crm_slow = 1.2

    def setUp(self):
        cc = CRMConfig()
        cc.port, cc.token, cc.data_file = free_port(), TOKEN, None
        cc.p_slow = cc.p_error = cc.p_rate_limit = 0
        cc.slow_min = cc.slow_max = self.crm_slow
        cc.retry_after = 0
        self.crm, self.crm_state = build_crm(cc)
        threading.Thread(target=self.crm.serve_forever, daemon=True).start()

        mc = MWConfig()
        mc.port, mc.data_file = free_port(), None
        mc.crm_base_url = "http://127.0.0.1:%d" % cc.port
        mc.crm_token = TOKEN
        mc.crm_timeout = 3          # > crm_slow, like 15s > 10s in production
        mc.backoff_base, mc.backoff_max, mc.max_attempts = 0.05, 0.2, 4
        self.mc = mc
        self.start_mw()
        self.crm_url = mc.crm_base_url

    def start_mw(self):
        self.mw, self.app = build_mw(self.mc)
        self.app.worker.start()
        threading.Thread(target=self.mw.serve_forever, daemon=True).start()
        self.mw_url = "http://127.0.0.1:%d" % self.mc.port

    def tearDown(self):
        self.app.worker.stop()
        for s in (self.mw, self.crm):
            s.shutdown()
            s.server_close()

    # ---- helpers ----
    def send(self, name_or_bytes):
        body = sample_bytes(name_or_bytes) if isinstance(name_or_bytes, str) else name_or_bytes
        started = time.time()
        status, resp = http("POST", self.mw_url + "/webhooks/qiscus/new-session", body,
                            {"Content-Type": "application/json"})
        return status, resp, time.time() - started

    def script_crm(self, *scenarios):
        http("POST", self.crm_url + "/_mock/scenarios", json.dumps({"next": list(scenarios)}).encode(),
             {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})

    def crm_leads(self):
        return self.crm_state.store.all()

    def wait_idle(self, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.app.worker.idle():
                return
            time.sleep(0.05)
        self.fail("worker did not finish")

    def event(self, key):
        return self.app.store.get(key)

    # ---- R1 ----
    def test_lead_created_with_mapped_fields(self):
        status, resp, _ = self.send("01_wa_text.json")
        self.assertEqual(status, 202)
        self.wait_idle()
        leads = self.crm_leads()
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["phone"], "+60123456781")
        self.assertEqual(leads[0]["source"], "whatsapp")
        self.assertEqual(leads[0]["external_ref"], "70004321")
        self.assertEqual(self.event(resp["key"])["lead_id"], leads[0]["id"])

    # ---- R3 ----
    def test_same_webhook_twice_creates_one_lead(self):
        s1, r1, _ = self.send("01_wa_text.json")
        s2, r2, _ = self.send("01_wa_text.json")
        self.wait_idle()
        s3, r3, _ = self.send("01_wa_text.json")
        self.assertEqual((s1, s2, s3), (202, 200, 200))
        self.assertEqual(r2["status"], "duplicate")
        self.assertEqual(r3["lead_id"], self.crm_leads()[0]["id"])
        self.assertEqual(len(self.crm_leads()), 1)

    def test_parallel_duplicates_create_one_lead(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.send("01_wa_text.json")[0]))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.wait_idle()
        self.assertEqual(sorted(results), [200] * 7 + [202])
        self.assertEqual(len(self.crm_leads()), 1)

    def test_duplicate_survives_restart(self):
        path = os.path.join(os.path.dirname(__file__), "_tmp_events.json")
        if os.path.exists(path):
            os.remove(path)
        try:
            self.app.worker.stop()
            self.mw.shutdown()
            self.mw.server_close()
            self.mc.data_file = path
            self.start_mw()
            self.send("01_wa_text.json")
            self.wait_idle()
            # restart the middleware: idempotency state must come back from disk
            self.app.worker.stop()
            self.mw.shutdown()
            self.mw.server_close()
            self.start_mw()
            status, resp, _ = self.send("01_wa_text.json")
            self.assertEqual(resp["status"], "duplicate")
            self.assertEqual(len(self.crm_leads()), 1)
        finally:
            if os.path.exists(path):
                os.remove(path)

    # ---- R4 / B1 ----
    def test_crm_503_then_recovers(self):
        self.script_crm("error", "error")
        status, resp, elapsed = self.send("01_wa_text.json")
        self.assertEqual(status, 202)
        self.assertLess(elapsed, 1)
        self.wait_idle()
        ev = self.event(resp["key"])
        self.assertEqual(ev["status"], "created")
        self.assertEqual(ev["attempts"], 3)
        self.assertEqual(len(self.crm_leads()), 1)

    def test_rate_limit_then_recovers(self):
        self.script_crm("rate_limit")
        _, resp, _ = self.send("01_wa_text.json")
        self.wait_idle()
        self.assertEqual(self.event(resp["key"])["status"], "created")
        self.assertEqual(len(self.crm_leads()), 1)

    def test_slow_crm_does_not_block_qiscus_and_no_duplicate(self):
        self.script_crm("slow")
        status, resp, elapsed = self.send("01_wa_text.json")
        self.assertEqual(status, 202)
        self.assertLess(elapsed, 1, "Qiscus must get its answer well within 5s")
        # Qiscus re-sends while the CRM is still slow: still one lead.
        self.assertEqual(self.send("01_wa_text.json")[1]["status"], "duplicate")
        self.wait_idle()
        self.assertEqual(self.event(resp["key"])["status"], "created")
        self.assertEqual(len(self.crm_leads()), 1)

    def test_timeout_is_not_blindly_retried(self):
        self.app.client.timeout = 0.3  # shorter than the CRM's slow response
        self.script_crm("slow")
        _, resp, _ = self.send("01_wa_text.json")
        self.wait_idle()
        time.sleep(self.crm_slow)  # let the CRM finish
        ev = self.event(resp["key"])
        self.assertEqual(ev["status"], "dead")
        self.assertIn("UNCERTAIN", ev["last_error"])
        self.assertEqual(len(self.crm_leads()), 1, "CRM created it; a blind retry would have made 2")

    def test_crm_unreachable_keeps_running_then_replay(self):
        self.crm.shutdown()
        self.crm.server_close()
        status, resp, _ = self.send("01_wa_text.json")
        self.assertEqual(status, 202)
        self.wait_idle()
        ev = self.event(resp["key"])
        self.assertEqual(ev["status"], "dead")
        self.assertEqual(ev["attempts"], 4)
        self.assertIn("unreachable", ev["last_error"])
        # service still alive
        self.assertEqual(http("GET", self.mw_url + "/healthz")[0], 200)
        # CRM comes back on the same port; replay the dead-letter
        cc = self.crm_state.config
        self.crm, self.crm_state = build_crm(cc)
        threading.Thread(target=self.crm.serve_forever, daemon=True).start()
        status, body = http("POST", self.mw_url + "/admin/replay", b"{}")
        self.assertEqual(body["replayed"], [resp["key"]])
        self.wait_idle()
        self.assertEqual(self.event(resp["key"])["status"], "created")
        self.assertEqual(len(self.crm_leads()), 1)

    def test_non_retryable_400_goes_to_dead_letter_once(self):
        self.app.client.token = "wrong"
        _, resp, _ = self.send("01_wa_text.json")
        self.wait_idle()
        ev = self.event(resp["key"])
        self.assertEqual(ev["status"], "dead")
        self.assertEqual(ev["attempts"], 1)
        self.assertIn("401", ev["last_error"])

    # ---- section 3.3 decisions ----
    def test_bad_phone_needs_review_not_sent(self):
        status, resp, _ = self.send("05_wa_local_indonesian.json")
        self.assertEqual((status, resp["status"]), (200, "needs_review"))
        self.wait_idle()
        self.assertEqual(self.crm_leads(), [])

    # ---- admin: fix a needs_review phone ----
    def fix(self, body):
        return http("POST", self.mw_url + "/admin/fix-phone", json.dumps(body).encode(),
                    {"Content-Type": "application/json"})

    def test_fix_phone_then_lead_is_created(self):
        _, resp, _ = self.send("05_wa_local_indonesian.json")
        key = "qiscus:70004325:550001005"
        self.assertEqual(resp["status"], "needs_review")

        # the correction is validated by the same normalizer
        status, body = self.fix({"key": key, "phone": "12345"})
        self.assertEqual((status, body["error"]), (400, "invalid_phone"))
        self.assertEqual(self.event(key)["status"], "needs_review")

        status, body = self.fix({"key": key, "phone": "+62 812-0000-0009"})
        self.assertEqual(status, 202)
        self.assertEqual(body["phone"], "+6281200000009")
        self.wait_idle()
        ev = self.event(key)
        self.assertEqual(ev["status"], "created")
        self.assertTrue(ev["info"]["phone_fixed_by_admin"])
        leads = self.crm_leads()
        self.assertEqual([l["phone"] for l in leads], ["+6281200000009"])
        self.assertEqual(ev["lead_id"], leads[0]["id"])

        # fixing twice is refused, and Qiscus redelivering the original webhook is still a duplicate
        self.assertEqual(self.fix({"key": key, "phone": "+6281200000009"})[0], 409)
        self.assertEqual(self.send("05_wa_local_indonesian.json")[1]["status"], "duplicate")
        self.wait_idle()
        self.assertEqual(len(self.crm_leads()), 1)

    def test_fix_phone_errors(self):
        self.assertEqual(self.fix({"key": "qiscus:nope:1", "phone": "+60123456781"})[0], 404)
        self.assertEqual(self.fix({"phone": "+60123456781"})[0], 400)
        self.assertEqual(http("POST", self.mw_url + "/admin/fix-phone", b"{bad")[0], 400)
        _, resp, _ = self.send("01_wa_text.json")
        self.wait_idle()
        self.assertEqual(self.fix({"key": resp["key"], "phone": "+60123456781"})[0], 409)  # already created

    def test_fix_phone_to_existing_customer_does_not_duplicate(self):
        self.send("01_wa_text.json")  # Aisyah, +60123456781, 1 Oct
        self.wait_idle()
        self.send("05_wa_local_indonesian.json")  # 2 Oct, bad phone
        status, body = self.fix({"key": "qiscus:70004325:550001005", "phone": "60123456781"})
        self.assertEqual((status, body["status"]), (200, "skipped_returning_customer"))
        self.assertEqual(body["lead_id"], self.crm_leads()[0]["id"])
        self.wait_idle()
        self.assertEqual(len(self.crm_leads()), 1)

    # ---- admin: resolve a dead / needs_review event without sending it ----
    def resolve(self, body):
        return http("POST", self.mw_url + "/admin/resolve", json.dumps(body).encode(),
                    {"Content-Type": "application/json"})

    def test_resolve_uncertain_timeout_when_lead_found_in_crm(self):
        self.app.client.timeout = 0.3
        self.script_crm("slow")
        _, resp, _ = self.send("01_wa_text.json")
        key = resp["key"]
        self.wait_idle()
        time.sleep(self.crm_slow)
        self.assertIn("UNCERTAIN", self.event(key)["last_error"])
        crm_id = self.crm_leads()[0]["id"]

        status, body = self.resolve({"key": key, "note": "found in CRM by external_ref", "lead_id": crm_id})
        self.assertEqual((status, body["status"], body["from_status"], body["lead_id"]),
                         (200, "resolved", "dead", crm_id))
        ev = self.event(key)
        self.assertEqual((ev["status"], ev["lead_id"]), ("resolved", crm_id))
        self.assertIn("UNCERTAIN", ev["last_error"], "audit trail keeps the original problem")

        # a resolved event is never replayed, so no duplicate
        self.assertEqual(http("POST", self.mw_url + "/admin/replay", b"{}")[1]["replayed"], [])
        # and it still counts as the customer's lead for the returning-customer rule
        status, body, _ = self.send("07_wa_returning_same_week.json")
        self.assertEqual((body["status"], body["lead_id"]), ("skipped_returning_customer", crm_id))
        self.wait_idle()
        self.assertEqual(len(self.crm_leads()), 1)

    def test_resolve_needs_review_without_sending(self):
        _, resp, _ = self.send("05_wa_local_indonesian.json")
        key = "qiscus:70004325:550001005"
        status, body = self.resolve({"key": key, "note": "spam, no real customer"})
        self.assertEqual((status, body["from_status"], body["lead_id"]), (200, "needs_review", None))
        self.assertEqual(self.event(key)["status"], "resolved")
        self.assertEqual(self.fix({"key": key, "phone": "+6281200000009"})[0], 409)
        self.wait_idle()
        self.assertEqual(self.crm_leads(), [])

    def test_resolve_errors(self):
        self.assertEqual(self.resolve({"key": "qiscus:nope:1", "note": "x"})[0], 404)
        self.assertEqual(self.resolve({"key": "qiscus:nope:1"})[0], 400)          # note is required
        self.assertEqual(self.resolve({"key": "qiscus:nope:1", "note": "  "})[0], 400)
        self.assertEqual(http("POST", self.mw_url + "/admin/resolve", b"{bad")[0], 400)
        _, resp, _ = self.send("01_wa_text.json")
        self.wait_idle()
        self.assertEqual(self.resolve({"key": resp["key"], "note": "x"})[0], 409)  # already created
        self.assertEqual(self.event(resp["key"])["status"], "created")

    def test_returning_customer_window(self):
        self.send("01_wa_text.json")
        self.wait_idle()
        _, r2, _ = self.send("07_wa_returning_same_week.json")   # 2 days later
        self.assertEqual(r2["status"], "skipped_returning_customer")
        self.assertEqual(r2["lead_id"], self.crm_leads()[0]["id"])
        _, r3, _ = self.send("08_wa_returning_after_6_weeks.json")  # 45 days later
        self.assertEqual(r3["status"], "accepted")
        self.wait_idle()
        self.assertEqual(len(self.crm_leads()), 2)

    def test_all_channels(self):
        for f in ("02_wa_image_caption.json", "03_fb_text.json", "04_ig_text.json", "06_wa_indonesia_intl.json"):
            self.assertEqual(self.send(f)[0], 202, f)
        self.wait_idle()
        self.assertEqual(sorted(l["source"] for l in self.crm_leads()),
                         ["facebook", "instagram", "whatsapp", "whatsapp"])

    def test_garbage_input(self):
        self.assertEqual(self.send(b"{not json")[0], 400)
        self.assertEqual(self.send(b"[]")[0], 400)
        self.assertEqual(self.send(b'{"webhook_type":"OTHER"}')[1]["status"], "ignored")
        self.assertEqual(http("GET", self.mw_url + "/healthz")[0], 200)


if __name__ == "__main__":
    unittest.main()
