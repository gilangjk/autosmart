"""Background delivery of pending events to the CRM, with backoff and dead-letter (R4, B1).

The webhook handler only *accepts* events; this worker does the slow CRM call so
Qiscus always gets its answer well inside its 5-second window.
"""
import heapq
import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from middleware.crm_client import Outcome
from middleware.store import iso, parse_ts

log = logging.getLogger("middleware.worker")


class DeliveryWorker:
    def __init__(self, store, client, max_attempts=5, backoff_base=1.0, backoff_max=60.0):
        self.store = store
        self.client = client
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self._heap = []  # (due_epoch, seq, key)
        self._seq = 0
        self._cv = threading.Condition()
        self._stop = False
        self._busy = False
        self._thread = threading.Thread(target=self._run, name="crm-delivery", daemon=True)

    # ---------- public ----------
    def start(self):
        # Crash recovery: anything still pending from a previous run is scheduled again.
        for ev in self.store.by_status("pending"):
            due = parse_ts(ev.get("next_attempt_at"))
            self.schedule(ev["key"], due.timestamp() if due else time.time())
        self._thread.start()

    def stop(self):
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        self._thread.join(timeout=5)

    def schedule(self, key, due=None):
        with self._cv:
            self._seq += 1
            heapq.heappush(self._heap, (due or time.time(), self._seq, key))
            self._cv.notify_all()

    def idle(self):
        with self._cv:
            return not self._heap and not self._busy

    # ---------- loop ----------
    def _run(self):
        while True:
            with self._cv:
                while not self._stop and (not self._heap or self._heap[0][0] > time.time()):
                    timeout = (self._heap[0][0] - time.time()) if self._heap else None
                    self._cv.wait(timeout=timeout)
                if self._stop:
                    return
                _, _, key = heapq.heappop(self._heap)
                self._busy = True
            try:
                self._deliver(key)
            except Exception:  # a bug here must never kill the worker thread (R4)
                log.exception("unexpected error delivering %s", key)
                try:
                    self.store.update(key, status="dead", last_error="internal error, see logs",
                                      note="internal error")
                except Exception:
                    log.exception("could not mark %s dead", key)
            finally:
                with self._cv:
                    self._busy = False

    def _backoff(self, attempt, retry_after=None):
        delay = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
        delay = delay * (0.8 + 0.4 * random.random())  # jitter
        if retry_after is not None:
            delay = max(delay, retry_after)
        return delay

    def _deliver(self, key):
        ev = self.store.get(key)
        if not ev or ev["status"] != "pending":
            return
        attempt = ev["attempts"] + 1
        self.store.update(key, attempts=attempt)
        started = time.time()
        out = self.client.create_lead(ev["lead"])
        ms = int((time.time() - started) * 1000)

        if out.kind == Outcome.CREATED:
            log.info("lead created key=%s lead_id=%s attempt=%d %dms", key, out.lead_id, attempt, ms)
            self.store.update(key, status="created", lead_id=out.lead_id, last_error=None,
                              note="created %s on attempt %d" % (out.lead_id, attempt))
            return

        err = "HTTP %s %s" % (out.status, out.detail) if out.status else out.detail

        if out.kind == Outcome.RETRY and attempt < self.max_attempts:
            delay = self._backoff(attempt, out.retry_after)
            due = datetime.now(timezone.utc) + timedelta(seconds=delay)
            log.warning("CRM temporary failure key=%s attempt=%d/%d: %s -> retry in %.1fs",
                        key, attempt, self.max_attempts, err, delay)
            self.store.update(key, last_error=err, next_attempt_at=iso(due),
                              note="attempt %d failed (%s), retry in %.1fs" % (attempt, err, delay))
            self.schedule(key, time.time() + delay)
            return

        if out.kind == Outcome.RETRY:
            reason = "gave up after %d attempts: %s" % (attempt, err)
        elif out.kind == Outcome.UNCERTAIN:
            # Do NOT blindly retry: the CRM may have created the lead after we stopped waiting,
            # and it has no duplicate check. A human (or a lookup API, if AutoSmart has one)
            # must confirm before replay.
            reason = "UNCERTAIN - %s; lead may already exist in CRM, verify before replay" % err
        else:
            reason = "rejected by CRM: %s" % err
        log.error("lead NOT created key=%s attempt=%d: %s (moved to dead-letter)", key, attempt, reason)
        self.store.update(key, status="dead", last_error=reason, note="dead-letter: " + reason)
