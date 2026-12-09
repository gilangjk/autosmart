"""Seed the mock CRM with the kind of data AutoSmart has TODAY (manual entry):
duplicates and wrong phone numbers. Useful to show the leads view before the
middleware is plugged in.

    python3 scripts/seed_crm.py            # adds sample leads
    python3 scripts/seed_crm.py --reset    # wipe first

All names and numbers are fictional.
"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("CRM_BASE_URL", "http://127.0.0.1:4000")
TOKEN = os.environ.get("CRM_API_TOKEN", "autosmart-dev-token")

SAMPLES = [
    {"full_name": "Aisyah Rahman", "phone": "+60123456781", "source": "whatsapp",
     "first_message": "Hi, is the new SUV available for a test drive this weekend?",
     "external_ref": "70004321", "created_at": "2026-10-01T03:15:42Z"},
    # same webhook delivered twice -> duplicate by room id and phone
    {"full_name": "Aisyah Rahman", "phone": "+60123456781", "source": "whatsapp",
     "first_message": "Hi, is the new SUV available for a test drive this weekend?",
     "external_ref": "70004321", "created_at": "2026-10-01T03:15:42Z"},
    {"full_name": "Tan Wei Ming", "phone": "+6581234565", "source": "whatsapp",
     "first_message": "What financing options do you have for the sedan?",
     "external_ref": "70004322", "created_at": "2026-10-01T04:01:10Z"},
    {"full_name": "Budi Santoso", "phone": "+6281200000007", "source": "whatsapp",
     "first_message": "Can I get the price list for this model?",
     "external_ref": "70004323", "created_at": "2026-10-01T04:02:10Z"},
    # agent typed an Indonesian local number as Malaysian -> trunk 0 kept
    {"full_name": "Dewi Lestari", "phone": "+6008120000009", "source": "whatsapp",
     "first_message": "Is there a promo this month?",
     "external_ref": "70004324", "created_at": "2026-10-02T02:20:00Z"},
    {"full_name": "Nur Iman", "source": "instagram",
     "first_message": "Saw your post about the hybrid, how much?",
     "external_ref": "70004325", "created_at": "2026-10-02T05:45:00Z"},
    {"full_name": "Ravi Kumar", "source": "facebook",
     "first_message": "[image] Can I get the brochure for this model?",
     "external_ref": "70004326", "created_at": "2026-10-02T06:10:00Z"},
    # returning customer, new session weeks later -> same phone, different room
    {"full_name": "Tan Wei Ming", "phone": "+6581234565", "source": "whatsapp",
     "first_message": "Hi again, ready to book that test drive.",
     "external_ref": "70009910", "created_at": "2026-10-28T09:00:00Z"},
]


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + TOKEN,
        "X-Mock-Scenario": "normal"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def main():
    if "--reset" in sys.argv:
        print("DELETE /api/leads ->", call("DELETE", "/api/leads")[0])
    for s in SAMPLES:
        status, body = call("POST", "/api/leads", s)
        print(status, body, "-", s["full_name"])
    print("\nOpen %s/leads" % BASE)


if __name__ == "__main__":
    main()
