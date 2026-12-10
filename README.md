# AutoSmart × Qiscus — CRM Integration

Part 2 of the Qiscus Technical Account Manager test (AutoSmart case).

When a customer starts a chat on WhatsApp, Facebook or Instagram, Qiscus sends a
**New Session webhook**. This service turns it into a **lead in AutoSmart's CRM**: once,
with a correct phone number, even when the CRM is slow, rate-limited or down.

```
 WhatsApp / FB / IG ──► Qiscus Omnichannel ──webhook──► Middleware ──POST /api/leads──► AutoSmart CRM
                                                         │  map + normalize phone           (mock)
                                                         │  dedupe (idempotency key)          │
                                                         │  queue + retry + dead-letter       └─► /leads view
                                                         └─► data/middleware_events.json
```

| Component | Path | Default URL |
|---|---|---|
| Integration middleware | [`middleware/`](middleware/) | `http://127.0.0.1:5050/webhooks/qiscus/new-session` |
| Mock AutoSmart CRM (Appendix B) | [`crm/`](crm/) | `http://127.0.0.1:4000/api/leads` |
| Leads view | `crm/view.py` | `http://127.0.0.1:4000/leads` |

**Python 3.9+ standard library only.** No `pip install`, no Docker, no database.

---

## 1. Install & run (≈ 2 minutes)

```bash
git clone https://github.com/gilangjk/autosmart.git && cd autosmart
python3 --version          # 3.9 or newer, that's the only requirement
```

**Option A: the full demo in one command (R5).** It starts both services, runs every scenario with curl, and prints the result:

```bash
./scripts/demo.sh            # ~1 min, stops both services at the end
KEEP=1 ./scripts/demo.sh     # same, but leaves them running so you can open the leads view
```

To test one scenario at a time by hand, follow [docs/TEST_CASES.md](docs/TEST_CASES.md): every case
from the brief with its curl command and the expected result.

**Option B: run the services yourself** (two terminals):

```bash
python3 -m crm.server          # mock CRM on :4000 (random slow/503/429 ON by default)
python3 -m middleware.server   # middleware on :5050
```

```bash
curl -i -X POST http://127.0.0.1:5050/webhooks/qiscus/new-session \
  -H 'Content-Type: application/json' --data-binary @samples/01_wa_text.json
open http://127.0.0.1:4000/leads
```

**Automated tests:** 56 tests, ~20 s. They include end-to-end runs where the real middleware talks to the real mock CRM:

```bash
python3 -m unittest discover -s tests -t . -v
```

> Port 5000 is taken by AirPlay Receiver on macOS, which is why the middleware uses 5050.
> The demo refuses to start if 4000 or 5050 is already in use (e.g. a CRM you started by hand), so it never talks to
> a stale copy. Stop that copy, or run on other ports: `DEMO_CRM_PORT=4100 DEMO_MW_PORT=5150 ./scripts/demo.sh`.

---

## 2. Middleware

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/webhooks/qiscus/new-session` | Receives the Qiscus webhook |
| `GET` | `/admin/events[?status=dead\|needs_review\|…]` | Every event with its status, attempts and error history |
| `POST` | `/admin/replay` | Re-queues dead-letter events. Body `{"keys":[…]}` or `{}` for all |
| `POST` | `/admin/fix-phone` | Corrects the phone of a `needs_review` event and sends it to the CRM. Body `{"key":"qiscus:…","phone":"+62 812-…"}` |
| `POST` | `/admin/resolve` | Closes a `dead` or `needs_review` event **without** sending it (lead already found in the CRM, or spam). Body `{"key":"qiscus:…","note":"why","lead_id":"LD-… (optional)"}` |
| `GET` | `/healthz` | Liveness plus counts per status |

### What happens to a webhook

1. **Parse and map (R1).** The handler reads the fields listed in the mapping table below.
2. **Normalize the phone (R2).** WhatsApp only; FB/IG carry a platform ID, not a phone.
3. **Deduplicate (R3).** The idempotency key is `qiscus:<room_id>:<first_message_id>`. If the key was seen before, the handler answers `200 duplicate` and does nothing else. The decision and the write happen atomically under one lock. The store lives on disk, so deduplication also survives a restart.
4. **Answer Qiscus right away.** The response is `202 accepted` within ~50 ms. The CRM call never happens inside the webhook request, because the CRM can take 10 s and Qiscus only waits 5 s.
5. **Deliver in the background (R4, B1).** A worker thread calls `POST /api/leads`:

| CRM answer | What the middleware does |
|---|---|
| `201` | `created`, lead id stored |
| `503` / `500` / connection refused | Retry with exponential backoff and jitter (1 s, 2 s, 4 s … max 60 s), up to `MAX_ATTEMPTS` |
| `429` | Retry, waiting at least `Retry-After` |
| `400` / `401` | **No retry.** The same request will fail again. Goes to the dead-letter list with the CRM's error |
| **Timeout** | **No automatic retry.** Goes to the dead-letter list marked `UNCERTAIN`, see below |
| Retries used up | Dead-letter. Replay later with `POST /admin/replay` |

Every failure is logged on one line with its key, attempt number and cause. An exception inside the worker is caught and logged, so the service keeps running.

### Field mapping (R1)

| CRM field | Source in webhook | Notes |
|---|---|---|
| `full_name` | `payload.from.name` → `room.name` → `room_log.name` | Cut to 100 characters. Falls back to "Unknown \<source\> customer" |
| `phone` | `payload.from.email` → `room_log.user_id` | **WhatsApp only**, normalized to E.164 |
| `source` | `room_log.source` → `room.options` (a JSON **string**, parsed) | `wa→whatsapp`, `fb→facebook`, `ig→instagram`, anything else → `other` |
| `first_message` | `message.text` | For non-text messages: the caption plus `[file attachment: <url>]`. Without a caption, just the placeholder. Cut to 1000 characters |
| `external_ref` | `payload.room.id_str` | Qiscus room id, so sales can open the chat from the CRM |
| `created_at` | `message.timestamp` → `room_log.created_at` | |

### Phone normalization (R2), `middleware/phone.py`

| Input | Rule | Result |
|---|---|---|
| `+60 12-345 6782`, `0060…` | International: strip punctuation, check the national number for MY/SG/ID | `+60123456782` |
| `60123456781`, `6581234565`, `6281200000007` | Starts with 60/65/62, as WhatsApp sends it | `+60123456781` … |
| `012-345 6783`, `011-2345 6784` | Starts with trunk `0` → `DEFAULT_COUNTRY` (MY) | `+60123456783`, `+601123456784` |
| `+60 012-345 6789` | Trunk 0 left after the country code (common typing mistake) | `+60123456789` |
| `0812 0000 0009` | Local, but not a valid **MY** number | **Rejected** |
| `12345` | No country code, not a known pattern | **Rejected** |
| `+44 20 7946 0958` | Country outside MY/SG/ID, 8–15 digits | Kept as `+442079460958` |

Per-country checks: MY `1xxxxxxxx(x)` mobile or `[3-9]…` landline; SG 8 digits starting 3/6/8/9; ID `8…` mobile or landline.
All 10 rows of Appendix C are covered by `tests/test_phone_and_mapping.py`.

**Why `0812 0000 0009` is rejected and not "fixed" to +62:** it *looks* Indonesian, but the rule is
"no country code → default country". Guessing would sometimes put a wrong number in the CRM, which is exactly the
problem AutoSmart has today. Setting `DEFAULT_COUNTRY=ID` (for example on a deployment for the Indonesian branches) turns it into `+6281200000009`.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MW_PORT` / `MW_HOST` | `5050` / `127.0.0.1` | Listen address |
| `CRM_BASE_URL` | `http://127.0.0.1:4000` | CRM location |
| `CRM_API_TOKEN` | `autosmart-dev-token` | Bearer token |
| `CRM_TIMEOUT_SECONDS` | `15` | Longer than the CRM's worst case (10 s) on purpose |
| `DEFAULT_COUNTRY` | `MY` | `MY`, `SG` or `ID` |
| `MAX_ATTEMPTS` | `5` | Including the first attempt |
| `BACKOFF_BASE_SECONDS` / `BACKOFF_MAX_SECONDS` | `1` / `60` | Exponential backoff |
| `RETURNING_CUSTOMER_WINDOW_DAYS` | `30` | See 3.3 below. `0` = every session creates a lead |
| `MW_DATA_FILE` | `data/middleware_events.json` | Event store; empty = in memory |
| `WEBHOOK_SECRET` | *(off)* | If set, requires header `X-Webhook-Secret` or `?secret=` |

---

## 3. Design decisions and assumptions

### 3.3 a) A returning customer starts a new session weeks later: new lead or not?

**It depends on how long ago. Within 30 days: no new lead. After 30 days: a new lead.** The window is configurable.

- A customer who comes back a few days later is usually continuing the same buying conversation. A second lead
  splits the history and two salespeople may call the same person, which is one of today's problems.
- A customer who comes back after weeks is often a **new buying intent** (a different car, or ready to buy now). If
  that never shows up as a lead, sales misses it.
- "Same customer" means the same normalized phone for WhatsApp, or the same platform user id for FB/IG.
  The middleware response returns the existing `lead_id` so it can be traced.
- The CRM API has no update or lookup endpoint, so the middleware can't add a note to the existing lead. With
  such an endpoint, I would log the new session on the existing lead instead of skipping it.
- **Confirm with AutoSmart sales:** what is their real buying cycle, and is a lead per *customer* or per *enquiry*?
  The 30 days is my assumption, not a fact.

### 3.3 b) A lead whose phone number cannot be normalized

**It is not sent to the CRM. It is stored as `needs_review` with the raw number and the reason, and logged at ERROR level.**

- The CRM requires a valid E.164 phone for WhatsApp leads, so sending it would only get a 400.
- Sending it with a guessed or empty phone would recreate the "wrong phone numbers" problem the project is meant to fix.
- For WhatsApp this should be very rare in practice, because WhatsApp always supplies the full international number. A failure
  there most likely signals a mapping bug, which is another reason to make it visible and not hide it.
- `GET /admin/events?status=needs_review` lists them with the raw number and the reason. In production this would
  feed an alert or a daily report to the AutoSmart admin, who can find the customer in Qiscus (the room id is kept).
- Once the admin knows the right number, `POST /admin/fix-phone` sends the lead:

  ```bash
  curl -s "http://127.0.0.1:5050/admin/events?status=needs_review" | python3 -m json.tool
  curl -s -X POST http://127.0.0.1:5050/admin/fix-phone -H 'Content-Type: application/json' \
       -d '{"key":"qiscus:70004325:550001005","phone":"+62 812-0000-0009"}'
  ```

  - The corrected number goes through **the same normalizer**, so a wrong correction is refused (`400 invalid_phone`)
    and the event stays in `needs_review`.
  - Only `needs_review` events can be fixed (`409` otherwise, `404` for an unknown key), so a lead can't be sent twice this way.
  - The returning-customer rule still applies: if the corrected number belongs to a customer who already has a recent
    lead, no new lead is created (`skipped_returning_customer` with the existing `lead_id`).
  - The original webhook stays deduplicated: if Qiscus redelivers it after the fix, the answer is still `duplicate`.
  - The event history records the change (`phone corrected '0812 0000 0009' -> +6281200000009`) for audit.

### 3.3 c) What the service returns to Qiscus when the CRM is down

**`202 Accepted`, as soon as the event is safely stored. The middleware owns the retrying, not Qiscus.**

- Returning 5xx would make Qiscus redeliver, but we don't know how often or for how long Qiscus retries
  (see the assumption below). It would also make delivery depend on two retry systems at once.
- Once the event is on disk, it will be retried with backoff and replayed from the dead-letter list if needed.
  Qiscus has nothing more to contribute.
- The service answers **`500`** only when it **could not store the event itself**. That is the one case where we
  *want* Qiscus to send it again. Malformed JSON gets `400`; other webhook types get `200 ignored`.

### The slow CRM trap (why a timeout is *not* retried)

The CRM may take up to 10 s **and still create the lead after the caller stops waiting**, and it never checks
for duplicates. A naive "timeout → retry" would create duplicate leads. So:

1. Qiscus is answered immediately, so a slow CRM can't trigger a Qiscus redelivery.
2. The CRM timeout (15 s) is longer than the CRM's slowest normal response (10 s).
3. If a timeout still happens, the outcome is **unknown**. The event goes to dead-letter marked `UNCERTAIN, verify before replay`
   and is not retried automatically. A missing lead can be found and replayed; a duplicate lead
   spreads confusion in sales. With a CRM lookup endpoint (`GET /api/leads?external_ref=…`), this would become an
   automatic check-then-retry.
4. The admin looks up the `external_ref` (the Qiscus room id, the middle part of the key) in the CRM.
   Lead found: `POST /admin/resolve` with its `lead_id`, which closes the event for good and still counts it as the
   customer's lead. Lead missing: `POST /admin/replay` with that key.

`test_timeout_is_not_blindly_retried` proves this: the CRM ends up with exactly one lead.

### Delivery assumption (Appendix A)

The brief says Qiscus waits 5 s and may redeliver the identical body. I designed for that, but I would
**verify it** before go-live:
- Ask the Qiscus platform team for the documented retry policy (how many retries, what interval, which status codes trigger a retry).
- Test it on a staging app: point the webhook at an endpoint that answers `500` or sleeps 6 s, and log
  every delivery with its timestamp and headers. This also shows whether Qiscus sends a delivery ID header that could be
  used as the idempotency key instead of room id + message id.

### Other assumptions

- **Idempotency key = room id + first message id.** A redelivered webhook carries the same pair. A *new* session from the
  same customer has a new message id (often in the same room), so it is not treated as a redelivery.
  If both ids are missing, the key falls back to a SHA-256 of the canonical JSON body.
- `is_new_session: false` or another `webhook_type` → `200 ignored`, logged.
- Storage is a JSON file per service: survives restarts, readable during review, single process only. In
  production I would use Postgres with a unique index on the key, or Redis `SET NX`.

---

## 4. Mock CRM

Implements Appendix B: `POST /api/leads` with Bearer auth and field validation (`400 validation_error` with
per-field `details`). It **never checks for duplicates**.

Unreliable behaviour, forced with the header `X-Mock-Scenario`, scripted with `POST /_mock/scenarios`
(`{"next":["error","error","rate_limit"]}`), or **random** by default (10 % slow, 5 % 503, 5 % 429):

| Scenario | Response | Lead created? |
|---|---|---|
| `normal` | `201 {"id":"LD-000123","status":"new"}` | yes |
| `slow` | `201` after 6–10 s | **yes, saved before the delay** |
| `error` / `error_500` | `503` / `500 {"error":"internal_error"}` | no |
| `rate_limit` | `429 {"error":"rate_limited"}` + `Retry-After` | no |

Helpers for the demo: `GET /api/leads` (JSON list), `DELETE /api/leads` (wipe).
Settings: `CRM_PORT`, `CRM_API_TOKEN`, `CRM_DATA_FILE`, `CRM_CHAOS_SLOW|ERROR|RATE_LIMIT` (0–1),
`CRM_SLOW_MIN_SECONDS`/`MAX`, `CRM_RETRY_AFTER_SECONDS`.
For a predictable CRM: `CRM_CHAOS_SLOW=0 CRM_CHAOS_ERROR=0 CRM_CHAOS_RATE_LIMIT=0 python3 -m crm.server`.

### Leads view: `http://127.0.0.1:4000/leads`

- **Amber rows:** duplicates, meaning leads that share a Qiscus room or a phone. The tag names the other lead ids.
- **Red rows:** phone numbers that are valid E.164 (so the CRM accepted them) but not a plausible MY/SG/ID
  number, e.g. `+6008120000009`.
- Summary cards, an "only problems" filter, a source filter, and a log of the last 50 CRM API calls (status, scenario, duration).
- Refreshes every 5 s. Server-rendered and HTML-escaped, no JavaScript.

Run `python3 scripts/seed_crm.py --reset` to see the "before" picture (manual entry with duplicates and a wrong phone).
After `demo.sh`, the only amber pair is the returning customer after 6 weeks. That is intended (see 3.3a) and
shows the view doing its job.

---

## 5. Project layout

```
middleware/
  server.py       HTTP endpoints, config, webhook handling
  mapping.py      webhook -> lead fields, source map, first message, idempotency key
  phone.py        E.164 normalization (MY/SG/ID, configurable default)
  store.py        durable event store: idempotency, returning-customer index, dead-letter
  worker.py       background delivery, backoff, Retry-After, dead-letter
  crm_client.py   classifies every CRM outcome (created/retry/fatal/uncertain)
crm/              mock CRM: server, validation, storage, leads view
samples/          9 webhooks: WA text, WA image+caption, FB, IG, other (Telegram), bad phone, ID number, returning customers
docs/TEST_CASES.md  every scenario of the brief as a manual test case with its curl command
docs/ARCHITECTURE.md  architecture diagrams and design explanation (Bahasa Indonesia)
scripts/demo.sh   curl demo of R1-R4 + B1 (R5)
scripts/seed_crm.py  "today's" messy CRM data for the leads view
tests/            56 unittest cases (unit + end-to-end)
```

## 6. What I would improve with more time

- **Lookup before retry:** agree a `GET /api/leads?external_ref=` (or an `Idempotency-Key` header) with AutoSmart IT,
  so `UNCERTAIN` timeouts resolve automatically.
- **Real storage and several workers:** Postgres with a unique key, a proper queue (SQS/Redis), so the middleware can scale out.
- **Verify the webhook's origin:** use Qiscus's signature if available; otherwise a secret plus an IP allow-list.
- **Alerting:** notify Slack/email when the dead-letter or `needs_review` list grows, plus metrics (lead capture rate, CRM error rate, delivery latency).
- **Protect the admin endpoints** (`/admin/*`) with a token or keep them on an internal network only. They are open here because everything runs locally.
- **A small admin UI** on top of `/admin/events`, `/admin/fix-phone`, `/admin/replay` and `/admin/resolve`, so AutoSmart staff don't need curl.
- **Update the lead for returning customers**, once the CRM exposes an update endpoint.
- Phone validation with `libphonenumber` (`phonenumbers`) for full number-range accuracy. I kept the standard library only to make it easy to run.
- **B2:** `docker compose up`. I left it out because Docker wasn't available on my machine to test it, and the services already start with one command.

---

## 7. How I Used AI

**Tools.** Claude (claude.ai) to think through the AutoSmart case and shape the Part 1 proposal.
Claude Code (desktop app) to write the mock CRM, middleware, tests and demo script. I ran
everything myself, tested it with my own curl requests, and asked for changes when something
didn't make sense.

**How I worked.** I gave short, goal-level instructions, reviewed what came back (running the tests,
the demo and the leads view), and then pushed on the parts I cared about as a TAM: what happens
to a lead that can't be processed, and how an admin would recover it.

**Prompts that were most useful** (originally in Bahasa Indonesia):
1. *"Help me build a mock CRM with a leads view, connected to my GitHub"*, together with the test PDF.
   This produced the Appendix B mock, including the slow/503/429 behaviour.
2. *"How do I check the status of the needs-review leads?"* The answer showed that a lead with
   a bad phone could be seen but never recovered, which led to my next prompt:
3. *"OK, add a fix-phone endpoint."* An admin corrects the number, it is validated by the same normalizer,
   and the lead is sent, with no way to send it twice.

**What the AI got wrong, and how I noticed.**
- **Its demo script silently used my old servers.** When I already had the CRM and middleware running
  on 4000/5050, the demo did not fail. It talked to my older servers instead of its own. I noticed because
  the results made no sense (fix-phone returned 404, and the first webhook came back as "duplicate").
  The demo now refuses to start when the ports are busy.
- **Its test data contradicted itself.** After I seeded the CRM, the leads view flagged two different
  customers as duplicates. The seed script and the sample webhooks used the same Qiscus room id. The
  detection logic was right; the test data was wrong.
- **A confident but wrong diagnosis.** When one of my curl calls failed, it blamed a "full-width @"
  character. Running the same command from the right folder worked, so the real cause was the working
  directory. I learned to check AI explanations against an actual run.
- **A test that passed by luck, hiding a real bug.** After I asked for an `/admin/resolve` endpoint, a full
  test run failed once on `test_parallel_duplicates_create_one_lead` (8 identical webhooks at the same time).
  Running it alone, it failed every time, even on the code from before the change, so it had been flaky from the
  start. The cause was in the server, not the test: Python's `ThreadingHTTPServer` only queues 5 waiting
  connections, so in a burst some webhooks were refused with "broken pipe" before the middleware even saw them.
  Qiscus can send bursts like that. The fix was a larger listen backlog (128) for both services; the test then
  passed 8 runs in a row. The lesson: a test that sometimes fails is a finding to investigate, not noise to re-run.

**What I verified myself:** the 56 tests and the demo pass on my machine, every Appendix C phone case,
and the 3.3 decisions (30-day returning-customer window, needs_review, 202 to Qiscus), which I can explain
and would confirm with AutoSmart.
