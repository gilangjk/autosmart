# Test Cases — AutoSmart Integration (manual, with curl)

Every scenario in the test brief (sections 3.2 and 3.3, Appendix A–C, bonus B1) as a test case you
can run by hand. Each case has the curl to send and what you should see.

The same behaviour is also covered by the automated tests (`python3 -m unittest discover -s tests -t .`)
and by `./scripts/demo.sh`. This document is the step-by-step, one-request-at-a-time version.

**Run the cases in order.** Later cases rely on data from earlier ones (for example 3.3 needs the
lead created in R1-01). All names and numbers are fictional; most come from the brief itself.

| Section | Covers |
|---|---|
| [0. Setup](#0-setup) | start both services with clean test data |
| [1. Mock CRM](#1-mock-crm-appendix-b) | Appendix B: validation, auth, no duplicate check, slow / 503 / 429, leads view |
| [2. R1 Field mapping](#2-r1--field-mapping) | wa/fb/ig/other → CRM source, image with caption, non-lead and broken webhooks |
| [3. R3 No duplicate leads](#3-r3--no-duplicate-leads) | same webhook twice, 5 copies at once |
| [4. 3.3 Returning customer](#4-33--returning-customer) | 2 days later vs 6 weeks later |
| [5. R2 Phone normalization](#5-r2--phone-normalization-appendix-c) | all 10 rows of Appendix C, needs_review, admin fix, admin resolve |
| [6. R4 Resilient error handling + B1](#6-r4--resilient-error-handling--b1-retry-and-dead-letter) | 503, 429, slow CRM, CRM down, dead-letter, replay |
| [7. Clean up](#7-clean-up) | stop and remove test data |

---

## 0. Setup

All commands run from the repository folder.

**Tab 1: mock CRM** with random chaos turned **off**, so every test gives the same result.
Failures are only produced when a test asks for them. Test data goes to its own file, so your
normal data in `data/` is not touched.

```bash
cd ~/Documents/autosmart && rm -f data/tc_crm.json && CRM_DATA_FILE=data/tc_crm.json CRM_CHAOS_SLOW=0 CRM_CHAOS_ERROR=0 CRM_CHAOS_RATE_LIMIT=0 python3 -m crm.server
```

**Tab 2: middleware**

```bash
cd ~/Documents/autosmart && rm -f data/tc_mw.json && MW_DATA_FILE=data/tc_mw.json python3 -m middleware.server
```

**Tab 3: tests.** Run this once in the tab where you will paste the test cases. It sets the URLs and adds
two small helpers that print the CRM leads and the middleware events as short tables.

```bash
cd ~/Documents/autosmart
export CRM=http://127.0.0.1:4000 MW=http://127.0.0.1:5050 TOKEN=autosmart-dev-token
leads()  { curl -s "$CRM/api/leads" -H "Authorization: Bearer $TOKEN" | python3 -c 'import json,sys
for l in json.load(sys.stdin)["data"]: print("%-10s %-16s %-16s %-10s ref=%s" % (l["id"], l["full_name"][:16], l.get("phone") or "-", l["source"], l.get("external_ref")))'; }
events() { curl -s "$MW/admin/events${1:+?status=$1}" | python3 -c 'import json,sys
for e in json.load(sys.stdin)["data"]: print("%-28s %-12s attempts=%s %s %s" % (e["key"], e["status"], e.get("attempts"), e.get("lead_id") or "", e.get("last_error") or ""))'; }
```

**TC-0.1 Both services are up**

```bash
curl -s $CRM/healthz; echo; curl -s $MW/healthz; echo
```

Expected: `{"ok": true}` from the CRM and `{"ok": true, "events": {}}` from the middleware.

---

## 1. Mock CRM (Appendix B)

These call the CRM directly, the way the middleware does, to show the mock follows the spec.

**TC-CRM-01 Valid lead → 201**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"full_name":"Test Direct","phone":"+60111111111","source":"whatsapp","first_message":"direct call","external_ref":"CRM-TC-01"}'
```

Expected: `HTTP 201`, body `{"id": "LD-000001", "status": "new"}`.

**TC-CRM-02 No token → 401**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H 'Content-Type: application/json' -d '{"full_name":"No Token","source":"other"}'
```

Expected: `HTTP 401`, `{"error": "unauthorized"}`.

**TC-CRM-03 Phone not in E.164 → 400**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"full_name":"Bad Phone","phone":"012-345 6783","source":"whatsapp"}'
```

Expected: `HTTP 400`, `validation_error` with `"field": "phone"`, `"message": "must be E.164"`.

**TC-CRM-04 WhatsApp lead without a phone, unknown source, empty name → 400**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"full_name":"No Phone","source":"whatsapp"}'
```

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"full_name":"","source":"telegram"}'
```

Expected: both `HTTP 400`. The first one: phone is required for whatsapp. The second one: errors for
both `full_name` and `source`.

**TC-CRM-05 The CRM does not check duplicates**

Send the same lead twice:

```bash
for i in 1 2; do curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"full_name":"Same Person","phone":"+60122222222","source":"whatsapp","external_ref":"CRM-TC-05"}'; done
```

Expected: two different ids (`LD-000002`, `LD-000003`). This is why the middleware must prevent
duplicates itself (section 3).

**TC-CRM-06 Forced slow response (`X-Mock-Scenario: slow`)**

```bash
time curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'X-Mock-Scenario: slow' -H 'Content-Type: application/json' -d '{"full_name":"Slow Call","source":"other","external_ref":"CRM-TC-06"}'
```

Expected: `HTTP 201` after **6–10 seconds**. The lead is saved *before* the delay, as in the real CRM.

**TC-CRM-07 Forced slow response, client gives up after 3 seconds**

```bash
curl -s -m 3 -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'X-Mock-Scenario: slow' -H 'Content-Type: application/json' -d '{"full_name":"Gave Up Waiting","source":"other","external_ref":"CRM-TC-07"}'; leads
```

Expected: curl times out (`HTTP 000`), but **"Gave Up Waiting" is still in the list**. This is the
trap from Appendix B: a client that retries after a timeout would create a second lead.

**TC-CRM-08 Forced 503 / 500 → nothing saved**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'X-Mock-Scenario: error' -H 'Content-Type: application/json' -d '{"full_name":"Error 503","source":"other"}'
```

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'X-Mock-Scenario: error_500' -H 'Content-Type: application/json' -d '{"full_name":"Error 500","source":"other"}'
```

Expected: `HTTP 503` and `HTTP 500`, both `{"error": "internal_error"}`. Neither lead is created.

**TC-CRM-09 Forced 429 with Retry-After**

```bash
curl -s -i -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'X-Mock-Scenario: rate_limit' -H 'Content-Type: application/json' -d '{"full_name":"Rate Limited","source":"other"}' | grep -iE '^HTTP|retry-after|error'
```

Expected: `HTTP/1.0 429`, header `Retry-After: 2`, body `{"error": "rate_limited"}`.

**TC-CRM-10 Scripted failures for the next calls**

The middleware calls the CRM itself, so you cannot add a header to its requests. Instead you queue
the answers the CRM will give to the next calls, whoever makes them:

```bash
curl -s -X POST $CRM/_mock/scenarios -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"next":["error","rate_limit"]}'; echo
for i in 1 2 3; do curl -s -o /dev/null -w "call $i -> HTTP %{http_code}\n" -X POST $CRM/api/leads -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"full_name":"Queued '$i'","source":"other"}'; done
```

Expected: `{"queued": ["error", "rate_limit"]}`, then `call 1 -> 503`, `call 2 -> 429`, `call 3 -> 201`.

> Sending a new list **replaces** the queue. `{"next": []}` clears it.

**TC-CRM-11 Leads view**

Open http://127.0.0.1:4000/leads. Expected: the leads above, the two "Same Person" rows flagged as
**duplicates** (same phone and same `external_ref`), and a "Recent API calls" table that shows the
slow, 503 and 429 calls.

**Before section 2**, empty the CRM so the next sections start from zero:

```bash
curl -s -X DELETE $CRM/api/leads -H "Authorization: Bearer $TOKEN"; echo
```

---

## 2. R1 — Field mapping

The webhook goes to the middleware, which answers Qiscus straight away (`202`) and creates the lead
in the CRM in the background. Check the result with `leads` about a second later.

**TC-R1-01 Appendix A: WhatsApp text**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @samples/01_wa_text.json
```

```bash
sleep 1; leads
```

Expected: `HTTP 202` with `"status": "accepted"` and key `qiscus:70004321:550001001`. In the CRM:
`Aisyah Rahman  +60123456781  whatsapp  ref=70004321`. `wa` is mapped to `whatsapp`, the phone is
E.164, `external_ref` is the Qiscus room id, `created_at` is the message time.

**TC-R1-02 First message is an image with a caption (Appendix A note)**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @samples/02_wa_image_caption.json
```

```bash
sleep 1; curl -s $CRM/api/leads -H "Authorization: Bearer $TOKEN" | python3 -c 'import json,sys; l=json.load(sys.stdin)["data"][-1]; print(l["full_name"], l["phone"], "|", l["first_message"])'
```

Expected: `Tan Wei Ming +6581234565 | Can I get the price list for this model? [file attachment: https://example.com/files/brochure-request.jpg]`.
The caption is kept and the file link is not lost. The phone `+65 8123 4565` is cleaned up.

**TC-R1-03 Attachment without a caption**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"91000003","name":"Farah Zain","email":"60123450003"},
  "message":{"id_str":"551000003","type":"file_attachment","text":"[file] https://example.com/files/car.jpg [/file]","payload":{"url":"https://example.com/files/car.jpg"},"timestamp":"2026-10-04T01:00:00Z"},
  "room":{"id_str":"71000003","name":"Farah Zain","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"71000003","source":"wa","user_id":"60123450003"}}
JSON
```

```bash
sleep 1; curl -s $CRM/api/leads -H "Authorization: Bearer $TOKEN" | python3 -c 'import json,sys; l=json.load(sys.stdin)["data"][-1]; print(l["full_name"], "|", l["first_message"])'
```

Expected: `Farah Zain | [file attachment: https://example.com/files/car.jpg]`. A readable placeholder
instead of an empty message or the raw `[file]` tags.

**TC-R1-04 Facebook, Instagram and another channel**

```bash
for f in 03_fb_text 04_ig_text 09_other_telegram; do curl -s -w "  HTTP %{http_code}\n" -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @samples/$f.json; done
```

```bash
sleep 1; leads
```

Expected: three `HTTP 202`, then `Ravi Kumar - facebook`, `Nur Iman - instagram`,
`Hafiz Abdullah - other`. **No phone** for these: for FB/IG the `from.email` field is a platform ID,
not a phone number, so it is not sent as one. Any source other than wa/fb/ig becomes `other`.

**TC-R1-05 Not a new-session webhook → ignored**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' -d '{"webhook_type":"MARK_AS_RESOLVED_WEBHOOK","payload":{}}'
```

Expected: `HTTP 200`, `"status": "ignored"`. No lead. Qiscus gets a 2xx so it does not retry.

**TC-R1-06 Broken body → 400**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' -d '{"webhook_type": "NEW_SESSION_WEBHOOK", "payload": '
```

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' -d '{"webhook_type":"NEW_SESSION_WEBHOOK","payload":{}}'
```

Expected: both `HTTP 400` with `"status": "rejected"` (invalid JSON, then missing `payload.from`).
The middleware keeps running. Check with `curl -s $MW/healthz`.

---

## 3. R3 — No duplicate leads

**TC-R3-01 Same webhook delivered again**

Qiscus may send the identical webhook again (Appendix A delivery assumption). Send sample 01 twice more:

```bash
for i in 1 2; do curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @samples/01_wa_text.json; done
```

```bash
sleep 1; leads | grep Aisyah
```

Expected: `HTTP 200` with `"status": "duplicate"` both times, and still **one** Aisyah lead.
The answer is `200` (not an error), so Qiscus stops resending.

**TC-R3-02 Five copies at the same moment**

```bash
(for i in 1 2 3 4 5; do curl -s -o /dev/null -w "copy $i -> HTTP %{http_code}\n" -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON' &
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"91000010","name":"Parallel Test","email":"60123450010"},
  "message":{"id_str":"551000010","type":"text","text":"Sent 5 times at once","timestamp":"2026-10-05T01:00:00Z"},
  "room":{"id_str":"71000010","name":"Parallel Test","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"71000010","source":"wa","user_id":"60123450010"}}
JSON
done; wait)
```

```bash
sleep 1; leads | grep Parallel
```

Expected: exactly one `202`, four `200` (duplicate), and **one** "Parallel Test" lead.

> The key is `qiscus:<room id>:<first message id>`, stored on disk. Restarting the middleware does not
> forget it: stop Tab 2 with Ctrl+C, start it again **without** `rm -f data/tc_mw.json`
> (`MW_DATA_FILE=data/tc_mw.json python3 -m middleware.server`), and repeat TC-R3-01. It is still `duplicate`.

---

## 4. 3.3 — Returning customer

Decision: a returning customer within **30 days** (`RETURNING_CUSTOMER_WINDOW_DAYS`) is the same sales
opportunity, so no new lead. After 30 days it is a new opportunity, so a new lead. Both samples are
Aisyah (same phone as TC-R1-01) in a **new** session (new room message id).

**TC-3.3-01 Same customer, 2 days later → no new lead**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @samples/07_wa_returning_same_week.json
```

Expected: `HTTP 200`, `"status": "skipped_returning_customer"` and the existing lead id. Still one Aisyah lead.

**TC-3.3-02 Same customer, 6 weeks later → new lead**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @samples/08_wa_returning_after_6_weeks.json
```

```bash
sleep 1; leads | grep Aisyah
```

Expected: `HTTP 202` `accepted`, and now **two** Aisyah leads (October and mid-November).

---

## 5. R2 — Phone normalization (Appendix C)

**TC-R2-01 All ten Appendix C inputs**

One webhook per row. Each gets its own room and message id. The date is January 2027, far
from the earlier samples, so the 30-day rule in section 4 does not interfere with rows that reuse
a sample's number (rows 1, 5, 7).

```bash
n=0
for phone in "60123456781" "+60 12-345 6782" "012-345 6783" "011-2345 6784" "6581234565" "+65 9123 4566" "6281200000007" "+62 812-0000-0008" "0812 0000 0009" "12345"; do
  n=$((n+1)); id=$(printf %02d $n)
  printf "row %-2s %-20s -> " "$n" "$phone"
  curl -s -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<JSON | python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["status"], r.get("reason",""))'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"920000$id","name":"Phone Row $n","email":"$phone"},
  "message":{"id_str":"5520000$id","type":"text","text":"Appendix C row $n","timestamp":"2027-01-10T09:00:00Z"},
  "room":{"id_str":"720000$id","name":"Phone Row $n","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"720000$id","source":"wa","user_id":"$phone"}}
JSON
done
```

```bash
sleep 1; leads | grep "Phone Row"
```

Expected:

| Row | Input | Webhook answer | Phone in CRM |
|---|---|---|---|
| 1 | `60123456781` | accepted | `+60123456781` |
| 2 | `+60 12-345 6782` | accepted | `+60123456782` |
| 3 | `012-345 6783` | accepted | `+60123456783` (default country MY) |
| 4 | `011-2345 6784` | accepted | `+601123456784` |
| 5 | `6581234565` | accepted | `+6581234565` (SG) |
| 6 | `+65 9123 4566` | accepted | `+6591234566` (SG) |
| 7 | `6281200000007` | accepted | `+6281200000007` (ID) |
| 8 | `+62 812-0000-0008` | accepted | `+6281200000008` (ID) |
| 9 | `0812 0000 0009` | **needs_review** | not sent |
| 10 | `12345` | **needs_review** | not sent |

Rows 9 and 10 are **not guessed** and **not dropped**. Row 9 looks like an Indonesian mobile, but
under the Malaysian default it is not a valid number. Guessing could put a wrong number in the CRM,
which is one of AutoSmart's three complaints. The lead waits for a person instead (section 3.3 answer).

**TC-R2-02 List leads waiting for review**

```bash
events needs_review
```

Expected: rows 9 and 10 (`qiscus:72000009:552000009`, `qiscus:72000010:552000010`) with the reason in `last_error`.

**TC-R2-03 Admin fix: wrong correction is refused**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/fix-phone -H 'Content-Type: application/json' -d '{"key":"qiscus:72000009:552000009","phone":"0812 0000 0009"}'
```

Expected: `HTTP 400`, `invalid_phone`. The correction goes through the same normalizer.

**TC-R2-04 Admin fix: correct number → lead created**

The agent checks the chat, sees the customer is in Indonesia, and enters the number with `+62`:

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/fix-phone -H 'Content-Type: application/json' -d '{"key":"qiscus:72000009:552000009","phone":"+62 812-0000-0009"}'
```

```bash
sleep 1; leads | grep "Phone Row 9"
```

Expected: `HTTP 202` with `"status": "accepted"` and `"phone": "+6281200000009"`, then `Phone Row 9  +6281200000009` in the CRM.

**TC-R2-05 Admin fix: unknown key and already-fixed event**

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/fix-phone -H 'Content-Type: application/json' -d '{"key":"qiscus:0:0","phone":"+60123456789"}'
```

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/fix-phone -H 'Content-Type: application/json' -d '{"key":"qiscus:72000009:552000009","phone":"+6281200000009"}'
```

Expected: `HTTP 404` (no such event), then `HTTP 409` (already fixed). An event can never be sent twice.

**TC-R2-06 Admin resolve: close a needs_review event without sending it**

Row 10 is still in `needs_review`. Suppose the agent decides it is not a real customer (for example a test
number). Closing it needs a note, so the reason is on record:

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/resolve -H 'Content-Type: application/json' -d '{"key":"qiscus:72000010:552000010"}'
```

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/resolve -H 'Content-Type: application/json' -d '{"key":"qiscus:72000010:552000010","note":"test number, not a real customer"}'
```

```bash
events resolved; leads | grep "Phone Row 10"
```

Expected: `HTTP 400` (note missing), then `HTTP 200` with `"status": "resolved"` and `"from_status": "needs_review"`.
The event is listed as `resolved` and keeps its original phone error. No Phone Row 10 lead in the CRM.

The same call on an event that is already `created` (Row 9) is refused:

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/admin/resolve -H 'Content-Type: application/json' -d '{"key":"qiscus:72000009:552000009","note":"x"}'
```

Expected: `HTTP 409`. Only `dead` and `needs_review` events can be resolved. For a `dead` event marked
`UNCERTAIN` (see "Not covered here"), add `"lead_id":"LD-…"` once the lead is found in the CRM.

**TC-R2-07 Default country is configurable (optional, needs a restart)**

Stop Tab 2 (Ctrl+C) and start it with Indonesia as the default, keeping its data:

```bash
cd ~/Documents/autosmart && DEFAULT_COUNTRY=ID MW_DATA_FILE=data/tc_mw.json python3 -m middleware.server
```

Then send the ambiguous number again as a new session:

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"92000099","name":"Default ID Test","email":"0812 0000 0099"},
  "message":{"id_str":"552000099","type":"text","text":"default country = ID","timestamp":"2027-01-11T09:00:00Z"},
  "room":{"id_str":"72000099","name":"Default ID Test","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"72000099","source":"wa","user_id":"0812 0000 0099"}}
JSON
```

Expected: `HTTP 202` and the lead gets `+6281200000099`. Afterwards restart Tab 2 again **without**
`DEFAULT_COUNTRY=ID` before section 6.

---

## 6. R4 — Resilient error handling + B1 (retry and dead-letter)

Each case first queues the CRM's answers (TC-CRM-10), then sends a new webhook. The middleware answers
Qiscus within milliseconds in every case. The CRM call happens in the background.

**TC-R4-01 CRM returns 503 twice → retried with backoff → lead created**

```bash
curl -s -X POST $CRM/_mock/scenarios -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"next":["error","error"]}'; echo
curl -s -w '  HTTP %{http_code}  %{time_total}s\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"93000001","name":"Lim Mei Ling","email":"60123456790"},
  "message":{"id_str":"553000001","type":"text","text":"Retry test 503","timestamp":"2026-10-06T01:00:00Z"},
  "room":{"id_str":"73000001","name":"Lim Mei Ling","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"73000001","source":"wa","user_id":"60123456790"}}
JSON
```

```bash
sleep 5; events | grep 73000001; curl -s "$MW/admin/events" | python3 -c 'import json,sys
for e in json.load(sys.stdin)["data"]:
    if e["key"]=="qiscus:73000001:553000001": [print("  ", h["note"]) for h in e["history"]]'
```

Expected: webhook `HTTP 202` in well under a second. After a few seconds: `created attempts=3`, and
the history shows `attempt 1 failed (HTTP 503 ...) retry in ~1s`, `attempt 2 failed ... retry in ~2s`,
`created LD-... on attempt 3`. Tab 2 logs each failure as a `WARNING`.

**TC-R4-02 CRM returns 429 → waits for Retry-After → lead created**

```bash
curl -s -X POST $CRM/_mock/scenarios -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"next":["rate_limit"]}'; echo
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"93000002","name":"Ahmad Faiz","email":"60123456791"},
  "message":{"id_str":"553000002","type":"text","text":"Retry test 429","timestamp":"2026-10-06T02:00:00Z"},
  "room":{"id_str":"73000002","name":"Ahmad Faiz","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"73000002","source":"wa","user_id":"60123456791"}}
JSON
```

```bash
sleep 4; events | grep 73000002
```

Expected: `created attempts=2`. The retry waited at least the CRM's `Retry-After: 2` seconds.

**TC-R4-03 CRM is slow and Qiscus re-sends meanwhile → one lead**

```bash
curl -s -X POST $CRM/_mock/scenarios -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"next":["slow"]}'; echo
for i in 1 2; do curl -s -w '  HTTP %{http_code}  %{time_total}s\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"93000003","name":"Siti Aminah","email":"60123456792"},
  "message":{"id_str":"553000003","type":"text","text":"Slow CRM test","timestamp":"2026-10-06T03:00:00Z"},
  "room":{"id_str":"73000003","name":"Siti Aminah","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"73000003","source":"wa","user_id":"60123456792"}}
JSON
done
```

```bash
sleep 10; events | grep 73000003; leads | grep Siti
```

Expected: both webhook answers in well under a second (`202` then `200 duplicate`), never close to
Qiscus's 5-second limit. After the slow CRM finishes: `created attempts=1` and **one** Siti Aminah lead.

**TC-R4-04 CRM is down → webhook still accepted → dead-letter → replay (B1)**

1. Stop the CRM: press **Ctrl+C in Tab 1**.
2. Send a webhook:

```bash
curl -s -w '  HTTP %{http_code}\n' -X POST $MW/webhooks/qiscus/new-session -H 'Content-Type: application/json' --data-binary @- <<'JSON'
{"webhook_type":"NEW_SESSION_WEBHOOK","is_new_session":true,
 "payload":{"from":{"id_str":"93000004","name":"Wong Mei Fen","email":"60123456793"},
  "message":{"id_str":"553000004","type":"text","text":"CRM down test","timestamp":"2026-10-06T04:00:00Z"},
  "room":{"id_str":"73000004","name":"Wong Mei Fen","options":"{\"channel\":\"wa\",\"source\":\"wa\"}"}},
 "room_log":{"room_id":"73000004","source":"wa","user_id":"60123456793"}}
JSON
```

Expected: `HTTP 202` `accepted`. The event is safely stored, so the 3.3 answer is to accept, not to make
Qiscus retry against a CRM that is down.

3. Wait for the retries to run out (5 attempts, about 15–20 seconds), then check:

```bash
sleep 20; events dead; curl -s $MW/healthz; echo
```

Expected: `qiscus:73000004:553000004  dead  attempts=5  gave up after 5 attempts: unreachable: [Errno 61] Connection refused`,
and `/healthz` still answers. Tab 2 shows a clear `ERROR` line per failure and keeps running.

4. Start the CRM again in Tab 1. **Do not delete its data file this time:**

```bash
cd ~/Documents/autosmart && CRM_DATA_FILE=data/tc_crm.json CRM_CHAOS_SLOW=0 CRM_CHAOS_ERROR=0 CRM_CHAOS_RATE_LIMIT=0 python3 -m crm.server
```

5. Replay the dead-letter queue:

```bash
curl -s -X POST $MW/admin/replay -H 'Content-Type: application/json' -d '{}'; echo
```

```bash
sleep 1; events | grep 73000004; leads | grep Wong
```

Expected: `{"replayed": ["qiscus:73000004:553000004"]}`, then `created`, and a Wong Mei Fen lead.
To replay only some events: `-d '{"keys":["qiscus:73000004:553000004"]}'`.

**TC-R4-05 Final check**

```bash
leads; echo; curl -s $MW/healthz; echo
```

Expected: 22 leads, every phone in E.164, `/healthz` still answering, and no lead created twice for
the same webhook.

Open http://127.0.0.1:4000/leads. The view flags some rows as sharing a phone number. Each of these is a
**different session**, not a repeated webhook, and they are expected:
- Aisyah Rahman twice (same phone and same Qiscus room): the October lead and the new lead 6 weeks later (TC-3.3-02).
- Phone Row 1 has Aisyah's number and Phone Row 5 has Tan Wei Ming's number, because Appendix C reuses
  those numbers.

This is the point of the leads view: a sales person can see at a glance that these leads belong to the same
customer. Lead ids can differ if you skipped a case.

---

## 7. Clean up

Stop Tab 1 and Tab 2 with **Ctrl+C**, then remove the test data:

```bash
rm -f ~/Documents/autosmart/data/tc_crm.json ~/Documents/autosmart/data/tc_mw.json
```

## Not covered here

Two behaviours need special timing or a broken config, so they are only in the automated tests
(`tests/test_middleware.py`):

- **CRM timeout** (`test_timeout_is_not_blindly_retried`): when the middleware stops waiting, the lead
  may already exist, so the event is not retried automatically. It goes to dead-letter with a note to
  check the CRM first, which avoids the duplicate from TC-CRM-07. If the lead is there, the admin closes the
  event with `POST /admin/resolve` and its `lead_id` (`test_resolve_uncertain_timeout_when_lead_found_in_crm`).
- **Non-retryable CRM error** (`test_non_retryable_400_goes_to_dead_letter_once`): a 400 or 401 goes
  to dead-letter after one attempt, because sending the same request again cannot help.
