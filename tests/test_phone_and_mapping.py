"""Unit tests: phone normalization (R2) and webhook -> lead mapping (R1)."""
import copy
import json
import os
import unittest

from middleware.mapping import MalformedWebhook, NotALeadEvent, idempotency_key, to_lead
from middleware.phone import normalize

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "samples")


def sample(name):
    with open(os.path.join(SAMPLES, name), encoding="utf-8") as f:
        return json.load(f)


class TestPhoneAppendixC(unittest.TestCase):
    TABLE = [
        ("60123456781", "+60123456781"),
        ("+60 12-345 6782", "+60123456782"),
        ("012-345 6783", "+60123456783"),
        ("011-2345 6784", "+601123456784"),
        ("6581234565", "+6581234565"),
        ("+65 9123 4566", "+6591234566"),
        ("6281200000007", "+6281200000007"),
        ("+62 812-0000-0008", "+6281200000008"),
    ]

    def test_table(self):
        for raw, expected in self.TABLE:
            self.assertEqual(normalize(raw), (expected, None), raw)

    def test_ambiguous_local_indonesian_is_rejected_not_guessed(self):
        e164, reason = normalize("0812 0000 0009")
        self.assertIsNone(e164)
        self.assertIn("not a valid MY number", reason)

    def test_invalid(self):
        for raw in ("12345", "", None, "abc", "+", "60-12", "fb-2384729384723", "6+0123456781"):
            self.assertIsNone(normalize(raw)[0], raw)

    def test_default_country_is_configurable(self):
        self.assertEqual(normalize("0812 0000 0009", "ID"), ("+6281200000009", None))
        self.assertEqual(normalize("012-345 6783", "ID")[0], None)

    def test_other_formats(self):
        self.assertEqual(normalize("0060123456781")[0], "+60123456781")       # 00 prefix
        self.assertEqual(normalize("+60 012-345 6789")[0], "+60123456789")    # trunk 0 after cc
        self.assertEqual(normalize("(03) 2161 0000")[0], "+60321610000")      # MY landline
        self.assertEqual(normalize("+44 20 7946 0958")[0], "+442079460958")   # foreign, kept
        self.assertIsNone(normalize("+65 1234 5678")[0])                      # SG can't start with 1


class TestMapping(unittest.TestCase):
    def test_appendix_a_text(self):
        lead, info = to_lead(sample("01_wa_text.json"))
        self.assertEqual(lead, {
            "full_name": "Aisyah Rahman", "phone": "+60123456781", "source": "whatsapp",
            "first_message": "Hi, is the new SUV available for a test drive this weekend?",
            "external_ref": "70004321", "created_at": "2026-10-01T03:15:42Z"})
        self.assertEqual(info["customer_key"], "phone:+60123456781")

    def test_image_with_caption(self):
        lead, _ = to_lead(sample("02_wa_image_caption.json"))
        self.assertTrue(lead["first_message"].startswith("Can I get the price list for this model?"))
        self.assertIn("https://example.com/files/brochure-request.jpg", lead["first_message"])
        self.assertNotIn("[/file]", lead["first_message"])

    def test_attachment_without_caption(self):
        w = sample("02_wa_image_caption.json")
        del w["payload"]["message"]["payload"]["caption"]
        lead, _ = to_lead(w)
        self.assertEqual(lead["first_message"], "[file attachment: https://example.com/files/brochure-request.jpg]")

    def test_source_mapping(self):
        self.assertEqual(to_lead(sample("03_fb_text.json"))[0]["source"], "facebook")
        self.assertEqual(to_lead(sample("04_ig_text.json"))[0]["source"], "instagram")
        w = sample("01_wa_text.json")
        w["room_log"]["source"] = "telegram"
        w["payload"]["room"]["options"] = '{"channel":"telegram"}'
        self.assertEqual(to_lead(w)[0]["source"], "other")

    def test_source_from_options_string_when_room_log_missing(self):
        w = sample("03_fb_text.json")
        del w["room_log"]
        self.assertEqual(to_lead(w)[0]["source"], "facebook")

    def test_fb_ig_platform_id_is_not_a_phone(self):
        for f in ("03_fb_text.json", "04_ig_text.json"):
            lead, info = to_lead(sample(f))
            self.assertNotIn("phone", lead)
            self.assertIsNone(info["phone_error"])

    def test_bad_phone_reported(self):
        lead, info = to_lead(sample("05_wa_local_indonesian.json"))
        self.assertNotIn("phone", lead)
        self.assertIn("not a valid MY number", info["phone_error"])

    def test_limits(self):
        w = sample("01_wa_text.json")
        w["payload"]["from"]["name"] = "N" * 150
        w["payload"]["message"]["text"] = "x" * 1500
        lead, _ = to_lead(w)
        self.assertEqual(len(lead["full_name"]), 100)
        self.assertEqual(len(lead["first_message"]), 1000)

    def test_missing_name_falls_back(self):
        w = sample("01_wa_text.json")
        w["payload"]["from"]["name"] = ""
        w["payload"]["room"]["name"] = ""
        w["room_log"]["name"] = ""
        self.assertEqual(to_lead(w)[0]["full_name"], "Unknown whatsapp customer")

    def test_not_a_lead(self):
        w = sample("01_wa_text.json")
        w["webhook_type"] = "MARK_AS_RESOLVED_WEBHOOK"
        with self.assertRaises(NotALeadEvent):
            to_lead(w)
        with self.assertRaises(MalformedWebhook):
            to_lead({"webhook_type": "NEW_SESSION_WEBHOOK"})

    def test_idempotency_key(self):
        a = sample("01_wa_text.json")
        b = copy.deepcopy(a)
        self.assertEqual(idempotency_key(a), idempotency_key(b))
        self.assertEqual(idempotency_key(a), "qiscus:70004321:550001001")
        self.assertNotEqual(idempotency_key(a), idempotency_key(sample("07_wa_returning_same_week.json")))


if __name__ == "__main__":
    unittest.main()
