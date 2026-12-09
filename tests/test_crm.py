"""Tests for the mock CRM: Appendix B contract + unreliable behaviour + leads view.

Run:  python3 -m unittest discover -s tests -v
"""
import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request

from crm.server import Config, build_server
from crm.view import phone_issues

TOKEN = "test-token"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class CRMTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = Config()
        cfg.port = free_port()
        cfg.token = TOKEN
        cfg.data_file = None          # in-memory
        cfg.p_slow = cfg.p_error = cfg.p_rate_limit = 0  # predictable
        cfg.slow_min, cfg.slow_max = 1.5, 1.5
        cfg.retry_after = 3
        cls.httpd, cls.state = build_server(cfg)
        cls.base = "http://127.0.0.1:%d" % cfg.port
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.state.store.reset()

    def call(self, method, path, body=None, token=TOKEN, scenario=None, timeout=10):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if scenario:
            headers["X-Mock-Scenario"] = scenario
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode()
                return r.status, dict(r.headers), raw
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def lead(self, **over):
        body = {"full_name": "Aisyah Rahman", "phone": "+60123456781", "source": "whatsapp",
                "first_message": "Hi, is the new SUV available?", "external_ref": "70004321",
                "created_at": "2026-10-01T03:15:42Z"}
        body.update(over)
        return body


class TestCreateLead(CRMTestCase):
    def test_created(self):
        status, _, raw = self.call("POST", "/api/leads", self.lead())
        self.assertEqual(status, 201)
        body = json.loads(raw)
        self.assertRegex(body["id"], r"^LD-\d{6}$")
        self.assertEqual(body["status"], "new")

    def test_no_duplicate_checking(self):
        self.call("POST", "/api/leads", self.lead())
        self.call("POST", "/api/leads", self.lead())
        self.assertEqual(len(self.state.store.all()), 2)

    def test_auth(self):
        self.assertEqual(self.call("POST", "/api/leads", self.lead(), token=None)[0], 401)
        self.assertEqual(self.call("POST", "/api/leads", self.lead(), token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/api/leads", token=None)[0], 401)

    def test_facebook_without_phone_ok(self):
        status, _, _ = self.call("POST", "/api/leads", self.lead(phone=None, source="facebook"))
        self.assertEqual(status, 201)


class TestValidation(CRMTestCase):
    def assertInvalid(self, body, field):
        status, _, raw = self.call("POST", "/api/leads", body)
        self.assertEqual(status, 400, raw)
        data = json.loads(raw)
        self.assertEqual(data["error"], "validation_error")
        self.assertIn(field, [d["field"] for d in data["details"]])
        self.assertEqual(self.state.store.all(), [])

    def test_phone_not_e164(self):
        for bad in ("60123456781", "+60 12-345 6782", "012-345 6783", "+0123456", "12345"):
            self.assertInvalid(self.lead(phone=bad), "phone")

    def test_phone_required_for_whatsapp(self):
        self.assertInvalid(self.lead(phone=None), "phone")

    def test_name(self):
        self.assertInvalid(self.lead(full_name=""), "full_name")
        self.assertInvalid(self.lead(full_name="x" * 101), "full_name")
        body = self.lead()
        del body["full_name"]
        self.assertInvalid(body, "full_name")

    def test_source(self):
        self.assertInvalid(self.lead(source="wa"), "source")

    def test_first_message_length(self):
        self.assertInvalid(self.lead(first_message="x" * 1001), "first_message")
        self.assertEqual(self.call("POST", "/api/leads", self.lead(first_message="x" * 1000))[0], 201)

    def test_created_at(self):
        self.assertInvalid(self.lead(created_at="yesterday"), "created_at")

    def test_invalid_json(self):
        req = urllib.request.Request(self.base + "/api/leads", data=b"{not json", method="POST",
                                     headers={"Authorization": "Bearer " + TOKEN})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)


class TestUnreliableBehaviour(CRMTestCase):
    def test_503_creates_nothing(self):
        status, _, raw = self.call("POST", "/api/leads", self.lead(), scenario="error")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw), {"error": "internal_error"})
        self.assertEqual(self.state.store.all(), [])

    def test_500(self):
        self.assertEqual(self.call("POST", "/api/leads", self.lead(), scenario="error_500")[0], 500)

    def test_rate_limit_has_retry_after(self):
        status, headers, raw = self.call("POST", "/api/leads", self.lead(), scenario="rate_limit")
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "3")
        self.assertEqual(json.loads(raw), {"error": "rate_limited"})
        self.assertEqual(self.state.store.all(), [])

    def test_slow_still_creates_lead_after_client_timeout(self):
        started = time.time()
        with self.assertRaises(Exception):  # socket.timeout / URLError
            self.call("POST", "/api/leads", self.lead(), scenario="slow", timeout=0.5)
        self.assertLess(time.time() - started, 1.4)
        # Lead exists even though the client gave up -- the trap the middleware must handle.
        self.assertEqual(len(self.state.store.all()), 1)

    def test_slow_completes(self):
        started = time.time()
        status, _, _ = self.call("POST", "/api/leads", self.lead(), scenario="slow", timeout=5)
        self.assertEqual(status, 201)
        self.assertGreaterEqual(time.time() - started, 1.4)

    def test_unknown_scenario(self):
        self.assertEqual(self.call("POST", "/api/leads", self.lead(), scenario="bogus")[0], 400)


class TestLeadsView(CRMTestCase):
    def test_view_flags_duplicates_and_bad_phones(self):
        self.call("POST", "/api/leads", self.lead())
        self.call("POST", "/api/leads", self.lead())                                  # duplicate
        self.call("POST", "/api/leads", self.lead(phone="+6008120000009", external_ref="9"))  # bad phone
        with urllib.request.urlopen(self.base + "/leads?refresh=0", timeout=5) as r:
            html = r.read().decode()
        self.assertIn("LD-000001", html)
        self.assertIn("DUPLICATE: Same Qiscus room as LD-000002", html)
        self.assertIn("trunk &#x27;0&#x27; kept", html)
        self.assertIn("Recent API calls", html)

    def test_view_escapes_html(self):
        self.call("POST", "/api/leads", self.lead(full_name="<script>alert(1)</script>"))
        with urllib.request.urlopen(self.base + "/leads?refresh=0", timeout=5) as r:
            html = r.read().decode()
        self.assertNotIn("<script>alert(1)</script>", html)

    def test_phone_checks(self):
        ok = ["+60123456781", "+601123456784", "+6581234565", "+6591234566", "+6281200000007"]
        for p in ok:
            self.assertEqual(phone_issues({"phone": p, "source": "whatsapp"}), [], p)
        bad = ["+6008120000009", "+60812000000", "+6512345", "+15551234567", "+620812000000"]
        for p in bad:
            self.assertTrue(phone_issues({"phone": p, "source": "whatsapp"}), p)


if __name__ == "__main__":
    unittest.main()
