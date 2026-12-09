"""Durable event store: idempotency (R3), the retry queue and the dead-letter list (B1).

Every webhook becomes one *event*, keyed by its idempotency key. Event states:

  pending        accepted, waiting for (or between) CRM attempts
  created        lead exists in the CRM (lead_id set)
  dead           gave up after retries / non-retryable CRM answer; replayable
  needs_review   cannot become a lead without a human (e.g. phone not normalizable)
  skipped        returning customer inside the window; existing lead referenced
  ignored        not a lead event (other webhook type)

A JSON file is used so state survives restarts and a reviewer can read it.
Trade-off: single process only, whole-file rewrite per change. In production
this would be Postgres/Redis with a unique index on the key.
"""
import json
import os
import threading
from datetime import datetime, timedelta, timezone

ACTIVE = ("pending", "created")


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class EventStore:
    def __init__(self, path=None):
        self.path = path or None
        self.lock = threading.RLock()
        self.events = {}
        self.customers = {}  # customer_key -> event key of the customer's latest lead
        if self.path and os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.events = data.get("events", {})
            self.customers = data.get("customers", {})

    def _flush(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"events": self.events, "customers": self.customers}, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def accept(self, key, lead, info, window_days):
        """Atomically decide what to do with an incoming webhook.

        Returns (decision, event):
          "duplicate"  -- same webhook seen before; nothing new happens
          "skipped"    -- returning customer within window_days of an active lead
          "review"     -- stored as needs_review (e.g. bad phone)
          "queued"     -- new pending event; caller must enqueue it
        """
        with self.lock:
            if key in self.events:
                return "duplicate", self.events[key]

            now = iso(utcnow())
            event = {"key": key, "status": "pending", "lead": lead, "info": info,
                     "attempts": 0, "lead_id": None, "last_error": None,
                     "received_at": now, "updated_at": now, "next_attempt_at": now,
                     "history": []}

            if info.get("phone_error"):
                event["status"] = "needs_review"
                event["last_error"] = "phone %r: %s" % (info.get("phone_raw"), info["phone_error"])
                self.events[key] = event
                self._flush()
                return "review", event

            ck = info.get("customer_key")
            prev_key = self.customers.get(ck) if ck else None
            prev = self.events.get(prev_key) if prev_key else None
            if prev and prev["status"] in ACTIVE and window_days > 0:
                this_at = parse_ts(lead.get("created_at")) or utcnow()
                prev_at = parse_ts(prev["lead"].get("created_at")) or parse_ts(prev["received_at"])
                if prev_at and abs(this_at - prev_at) < timedelta(days=window_days):
                    event["status"] = "skipped"
                    event["lead_id"] = prev.get("lead_id")
                    event["last_error"] = None
                    event["skipped_because"] = "returning customer, existing lead from event %s" % prev_key
                    self.events[key] = event
                    self._flush()
                    return "skipped", event

            self.events[key] = event
            if ck:
                self.customers[ck] = key
            self._flush()
            return "queued", event

    def record_ignored(self, key, reason):
        with self.lock:
            if key in self.events:
                return
            now = iso(utcnow())
            self.events[key] = {"key": key, "status": "ignored", "last_error": reason,
                                "received_at": now, "updated_at": now, "history": []}
            self._flush()

    def update(self, key, **fields):
        with self.lock:
            ev = self.events[key]
            note = fields.pop("note", None)
            ev.update(fields)
            ev["updated_at"] = iso(utcnow())
            if note:
                ev["history"].append({"at": ev["updated_at"], "note": note})
                ev["history"] = ev["history"][-20:]
            self._flush()
            return dict(ev)

    def get(self, key):
        with self.lock:
            ev = self.events.get(key)
            return dict(ev) if ev else None

    def by_status(self, *statuses):
        with self.lock:
            return [dict(e) for e in self.events.values() if e["status"] in statuses]

    def all(self):
        with self.lock:
            return [dict(e) for e in self.events.values()]

    def requeue(self, keys=None):
        """Move dead (and optionally needs_review) events back to pending. Returns moved keys."""
        moved = []
        with self.lock:
            for k, ev in self.events.items():
                if keys is not None and k not in keys:
                    continue
                if ev["status"] == "dead":
                    ev.update(status="pending", attempts=0, next_attempt_at=iso(utcnow()),
                              updated_at=iso(utcnow()))
                    ev["history"].append({"at": ev["updated_at"], "note": "replayed from dead-letter"})
                    moved.append(k)
            if moved:
                self._flush()
        return moved
