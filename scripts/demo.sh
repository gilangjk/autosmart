#!/usr/bin/env bash
# End-to-end demo (R5): starts the mock CRM and the middleware, then walks through
# R1-R4 with plain curl calls. Takes ~1 minute. Needs: python3, curl.
#
#   ./scripts/demo.sh            # run, then stop both services
#   KEEP=1 ./scripts/demo.sh     # leave both running so you can browse /leads
#   DEMO_CRM_PORT=4100 DEMO_MW_PORT=5150 ./scripts/demo.sh   # if 4000/5050 are busy
set -u
cd "$(dirname "$0")/.."

CRM_PORT=${DEMO_CRM_PORT:-4000}
MW_PORT=${DEMO_MW_PORT:-5050}
CRM=http://127.0.0.1:$CRM_PORT
MW=http://127.0.0.1:$MW_PORT
TOKEN=autosmart-dev-token

# The demo must talk to the services it starts itself, not to older copies already running.
for p in "$CRM_PORT" "$MW_PORT"; do
  if lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Port $p is already in use (another CRM/middleware still running?):"
    lsof -nP -iTCP:"$p" -sTCP:LISTEN | awk 'NR>1{print "  pid " $2 " " $1}' | sort -u
    echo "Stop it (Ctrl+C in its terminal, or kill <pid>), or pick other ports:"
    echo "  DEMO_CRM_PORT=4100 DEMO_MW_PORT=5150 ./scripts/demo.sh"
    exit 1
  fi
done
LOGDIR=data/demo
mkdir -p "$LOGDIR"
rm -f "$LOGDIR"/*.json

bold() { printf "\n\033[1m%s\033[0m\n" "$*"; }
note() { printf "  \033[2m%s\033[0m\n" "$*"; }

start_crm() {
  CRM_PORT=$CRM_PORT CRM_DATA_FILE="$LOGDIR/crm.json" CRM_CHAOS_SLOW=0 CRM_CHAOS_ERROR=0 CRM_CHAOS_RATE_LIMIT=0 \
  CRM_SLOW_MIN_SECONDS=6 CRM_SLOW_MAX_SECONDS=7 CRM_RETRY_AFTER_SECONDS=1 \
    python3 -m crm.server >>"$LOGDIR/crm.log" 2>&1 &
  CRM_PID=$!
  wait_for "$CRM/healthz" "$CRM_PID" crm.log
}
start_mw() {
  MW_PORT=$MW_PORT CRM_BASE_URL=$CRM MW_DATA_FILE="$LOGDIR/middleware.json" BACKOFF_BASE_SECONDS=1 MAX_ATTEMPTS=4 \
    python3 -m middleware.server >>"$LOGDIR/middleware.log" 2>&1 &
  MW_PID=$!
  wait_for "$MW/healthz" "$MW_PID" middleware.log
}
wait_for() {  # wait_for <url> <pid> <log>: the process WE started must be alive and answering
  for _ in $(seq 1 50); do
    if ! kill -0 "$2" 2>/dev/null; then echo "service for $1 exited, see $LOGDIR/$3:"; tail -3 "$LOGDIR/$3"; exit 1; fi
    curl -sf "$1" >/dev/null && return 0
    sleep 0.1
  done
  echo "service at $1 did not start"; exit 1
}
cleanup() {
  if [ "${KEEP:-0}" = "1" ]; then
    bold "Services left running (CRM pid $CRM_PID, middleware pid $MW_PID). Leads view: $CRM/leads"
  else
    kill "${MW_PID:-}" "${CRM_PID:-}" 2>/dev/null
  fi
}
trap cleanup EXIT

webhook() {  # webhook <file> [sed-expression to make a variant]
  local body
  if [ -n "${2:-}" ]; then body=$(sed "$2" "$1"); else body=$(cat "$1"); fi
  local t0=$(python3 -c 'import time;print(time.time())')
  local resp=$(curl -s -w ' HTTP %{http_code}' -X POST "$MW/webhooks/qiscus/new-session" \
                 -H 'Content-Type: application/json' --data-binary "$body")
  local t1=$(python3 -c 'import time;print(time.time())')
  printf "  -> %s  (%.2fs)\n" "$(echo "$resp" | tr -d '\n' | tr -s ' ')" "$(echo "$t1 - $t0" | bc)"
}
crm_script() { curl -s -X POST "$CRM/_mock/scenarios" -H "Authorization: Bearer $TOKEN" \
                 -H 'Content-Type: application/json' -d "{\"next\": $1}" >/dev/null; note "CRM will answer next calls with: $1"; }
leads() {
  curl -s "$CRM/api/leads" -H "Authorization: Bearer $TOKEN" | python3 -c '
import json,sys
for l in json.load(sys.stdin)["data"]:
    print("    %-10s %-14s %-15s %-10s room=%s" % (l["id"], l["full_name"][:14], l["phone"] or "-", l["source"], l["external_ref"]))'
}
event() { curl -s "$MW/admin/events" | python3 -c "
import json,sys
for e in json.load(sys.stdin)['data']:
    if e['key']=='$1': print('    event %s: status=%s attempts=%s lead=%s %s' % (e['key'], e['status'], e.get('attempts'), e.get('lead_id'), e.get('last_error') or ''))"; }
settle() { sleep "${1:-1}"; }

start_crm
start_mw
curl -s -X DELETE "$CRM/api/leads" -H "Authorization: Bearer $TOKEN" >/dev/null
echo "Mock CRM: $CRM   Middleware: $MW   Logs: $LOGDIR/*.log"

bold "R1  Appendix A webhook (WhatsApp, text) -> lead with E.164 phone and source=whatsapp"
webhook samples/01_wa_text.json; settle
leads

bold "R3  Same webhook delivered again (Qiscus retry) -> no second lead"
webhook samples/01_wa_text.json
webhook samples/01_wa_text.json; settle
leads

bold "R1  Image with caption (WA, +65 typed with spaces), Facebook, Instagram, Indonesian number"
webhook samples/02_wa_image_caption.json
webhook samples/03_fb_text.json
webhook samples/04_ig_text.json
webhook samples/06_wa_indonesia_intl.json; settle
leads

bold "R2  Phone '0812 0000 0009' (local, not a valid MY number) -> NOT sent, parked as needs_review"
webhook samples/05_wa_local_indonesian.json
event qiscus:70004325:550001005

bold "R2  Admin checks the chat in Qiscus and fixes the phone -> lead is created"
note "a wrong correction is refused by the same normalizer:"
printf "  -> %s\n" "$(curl -s -w ' HTTP %{http_code}' -X POST "$MW/admin/fix-phone" -H 'Content-Type: application/json' \
  -d '{"key":"qiscus:70004325:550001005","phone":"0812 0000 0009"}' | tr -d '\n' | tr -s ' ')"
note "the right number (Indonesian, written with +62):"
printf "  -> %s\n" "$(curl -s -w ' HTTP %{http_code}' -X POST "$MW/admin/fix-phone" -H 'Content-Type: application/json' \
  -d '{"key":"qiscus:70004325:550001005","phone":"+62 812-0000-0009"}' | tr -d '\n' | tr -s ' ')"
settle
event qiscus:70004325:550001005

bold "R4  CRM returns 503 twice -> middleware answers Qiscus at once, retries with backoff, lead created"
crm_script '["error","error"]'
webhook samples/01_wa_text.json 's/550001001/550002001/g; s/70004321/70005001/g; s/Aisyah Rahman/Lim Mei Ling/g; s/60123456781/60123456790/g'
settle 4
event qiscus:70005001:550002001

bold "R4  CRM returns 429 (Retry-After: 1) -> retried after the delay"
crm_script '["rate_limit"]'
webhook samples/01_wa_text.json 's/550001001/550002002/g; s/70004321/70005002/g; s/Aisyah Rahman/Ahmad Faiz/g; s/60123456781/60123456791/g'
settle 2
event qiscus:70005002:550002002

bold "R4  CRM is slow (6-7s) and Qiscus re-sends meanwhile -> Qiscus never waits, still one lead"
crm_script '["slow"]'
webhook samples/01_wa_text.json 's/550001001/550002003/g; s/70004321/70005003/g; s/Aisyah Rahman/Siti Aminah/g; s/60123456781/60123456792/g'
webhook samples/01_wa_text.json 's/550001001/550002003/g; s/70004321/70005003/g; s/Aisyah Rahman/Siti Aminah/g; s/60123456781/60123456792/g'
note "waiting for the slow CRM..."
settle 8
event qiscus:70005003:550002003

bold "R4  CRM is DOWN -> webhook still accepted, retries exhausted, event goes to dead-letter, service keeps running"
kill "$CRM_PID"; wait "$CRM_PID" 2>/dev/null
webhook samples/01_wa_text.json 's/550001001/550002004/g; s/70004321/70005004/g; s/Aisyah Rahman/Wong Mei Fen/g; s/60123456781/60123456793/g'
settle 9
event qiscus:70005004:550002004
note "middleware health: $(curl -s $MW/healthz | tr -d '\n ' )"

bold "B1  CRM back up -> replay the dead-letter queue"
start_crm
curl -s -X POST "$MW/admin/replay" -d '{}' | tr -d '\n'; echo
settle 1
event qiscus:70005004:550002004

bold "3.3 Returning customer: 2 days later -> no new lead; 6 weeks later -> new lead"
webhook samples/07_wa_returning_same_week.json
webhook samples/08_wa_returning_after_6_weeks.json; settle

bold "Final CRM state (also visible at $CRM/leads)"
leads
echo
note "Middleware log: $LOGDIR/middleware.log"
