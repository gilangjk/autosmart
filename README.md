# AutoSmart × Qiscus — CRM Integration

Part 2 of the Qiscus Technical Account Manager test (AutoSmart case).

| Component | Status | Path |
|---|---|---|
| Mock AutoSmart CRM (Appendix B API) | ✅ done | [`crm/`](crm/) |
| Leads view (HTML) | ✅ done | `GET /leads` on the mock CRM |
| Integration middleware (Qiscus webhook → CRM) | ⏳ next | `middleware/` |

Everything is **Python 3.9+ standard library only** — no `pip install`, no Docker needed.

---

## Quick start (≈ 1 minute)

```bash
# 1. start the mock CRM (port 4000)
python3 -m crm.server

# 2. in another terminal: load sample leads (duplicates + a wrong phone number)
python3 scripts/seed_crm.py --reset

# 3. open the leads view
open http://127.0.0.1:4000/leads
```

Run the tests:

```bash
python3 -m unittest discover -s tests -t . -v
```

---

## Mock CRM

Implements [Appendix B](#appendix-b-recap) of the brief.

### Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/leads` | Bearer | Create a lead (spec endpoint) |
| `GET` | `/api/leads` | Bearer | List leads as JSON (helper for tests/demo) |
| `DELETE` | `/api/leads` | Bearer | Wipe all leads (helper for tests/demo) |
| `GET` | `/leads` | – | **Leads view** for reviewers |
| `GET` | `/healthz` | – | Liveness |

### Validation (returns `400 validation_error` with per-field `details`)

- `full_name` — required string, 1–100 chars
- `phone` — E.164 (`^\+[1-9]\d{6,14}$`); required when `source = whatsapp`
- `source` — one of `whatsapp | facebook | instagram | other`
- `first_message` — optional, ≤ 1000 chars
- `external_ref` — optional string
- `created_at` — optional ISO 8601

### Unreliable behaviour (on purpose)

| Scenario | Response | Lead created? |
|---|---|---|
| `normal` | `201 {"id":"LD-000123","status":"new"}` | yes |
| `slow` | `201` after 6–10 s | **yes — saved before the delay**, so a client that times out still gets a lead (this is the duplicate trap) |
| `error` | `503 {"error":"internal_error"}` | no |
| `error_500` | `500 {"error":"internal_error"}` | no |
| `rate_limit` | `429 {"error":"rate_limited"}` + `Retry-After` | no |

- **Forced per request:** header `X-Mock-Scenario: slow | error | error_500 | rate_limit | normal`
- **Random:** when no header is sent, by default 10 % slow, 5 % 503, 5 % 429.
- **No duplicate checking** — every successful call creates a new lead.

```bash
curl -i -X POST http://127.0.0.1:4000/api/leads \
  -H 'Authorization: Bearer autosmart-dev-token' \
  -H 'Content-Type: application/json' \
  -H 'X-Mock-Scenario: rate_limit' \
  -d '{"full_name":"Aisyah Rahman","phone":"+60123456781","source":"whatsapp"}'
```

### Configuration (env vars)

| Variable | Default | Meaning |
|---|---|---|
| `CRM_PORT` | `4000` | Listen port |
| `CRM_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` in a container) |
| `CRM_API_TOKEN` | `autosmart-dev-token` | Expected Bearer token |
| `CRM_DATA_FILE` | `data/crm_leads.json` | JSON file storage; set to empty for in-memory |
| `CRM_CHAOS_SLOW` | `0.10` | Probability of a slow response |
| `CRM_CHAOS_ERROR` | `0.05` | Probability of a 503 |
| `CRM_CHAOS_RATE_LIMIT` | `0.05` | Probability of a 429 |
| `CRM_SLOW_MIN_SECONDS` / `CRM_SLOW_MAX_SECONDS` | `6` / `10` | Slow response delay range |
| `CRM_RETRY_AFTER_SECONDS` | `2` | `Retry-After` value on 429 |

Predictable CRM (no randomness): `CRM_CHAOS_SLOW=0 CRM_CHAOS_ERROR=0 CRM_CHAOS_RATE_LIMIT=0 python3 -m crm.server`

### Storage trade-off

A JSON file behind a lock: survives restarts, readable by a reviewer, zero dependencies.
It is single-process only and rewrites the whole file on each insert — fine for a mock,
not for production. The real CRM would of course be AutoSmart's own system.

---

## Leads view — `http://127.0.0.1:4000/leads`

Built so a reviewer can spot integration problems **at a glance**:

- **Summary cards** — total leads, leads in duplicate groups, suspicious phone numbers, count per source.
- **Amber rows = duplicates** — two leads share the same Qiscus room (`external_ref`) or the same phone.
  The tag names the other lead IDs (e.g. *"Same Qiscus room as LD-000002"*).
- **Red rows = wrong phone numbers** — the CRM only checks E.164 *syntax*, so a number like
  `+6008120000009` (Indonesian local number wrongly prefixed with +60) passes the API but is flagged here:
  - trunk `0` kept after the country code
  - not a plausible MY (`+601…`), SG (`+65[3689]…`) or ID (`+628…`) mobile
  - country code outside MY/SG/ID
- **Filters** — "Only problems", and by source.
- **Recent API calls** — the last 50 `POST /api/leads` calls with status (201/400/429/503), scenario,
  duration and lead id, so you can see the middleware coping with slow/503/429 responses.
- Auto-refreshes every 5 s (toggle in the page). Server-rendered HTML, no JavaScript, all output HTML-escaped.

---

## Project layout

```
crm/
  server.py       HTTP server, auth, chaos scenarios, routing
  validation.py   Appendix B request validation
  store.py        JSON-file lead storage (no duplicate check, by design)
  view.py         Leads view (HTML) + duplicate / phone-plausibility analysis
scripts/
  seed_crm.py     Sample data reproducing today's manual-entry problems
tests/
  test_crm.py     20 tests: contract, validation, 503/429/slow, leads view
```

## Appendix B recap

`POST /api/leads` with `Authorization: Bearer <CRM_API_TOKEN>`; body
`{full_name, phone, source, first_message?, external_ref?, created_at?}`;
responses `201`, `400`, `401`, `429` (+`Retry-After`), `500/503`.

---

## Still to write (before submission)

- Middleware + its tests/demo script (R1–R5)
- Design decisions & answers to section 3.3
- What I would improve with more time
- How I Used AI
