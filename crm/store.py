"""Lead storage for the mock CRM.

A JSON file guarded by a lock. Good enough for a local mock: survives restarts,
human-readable, zero dependencies. Not meant for concurrent multi-process use.
Set CRM_DATA_FILE="" (empty) to keep everything in memory only.
"""
import json
import os
import threading
from datetime import datetime, timezone


class LeadStore:
    def __init__(self, path=None):
        self.path = path or None
        self._lock = threading.Lock()
        self._leads = []
        self._seq = 0
        if self.path and os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._leads = data.get("leads", [])
            self._seq = data.get("seq", len(self._leads))

    def _flush(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"seq": self._seq, "leads": self._leads}, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def create(self, fields, meta=None):
        """Create a lead. Deliberately does NOT check for duplicates (Appendix B)."""
        with self._lock:
            self._seq += 1
            lead = {
                "id": "LD-%06d" % self._seq,
                "status": "new",
                "full_name": fields["full_name"],
                "phone": fields.get("phone"),
                "source": fields["source"],
                "first_message": fields.get("first_message"),
                "external_ref": fields.get("external_ref"),
                "created_at": fields.get("created_at"),
                "received_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "meta": meta or {},
            }
            self._leads.append(lead)
            self._flush()
            return lead

    def all(self):
        with self._lock:
            return [dict(l) for l in self._leads]

    def reset(self):
        with self._lock:
            self._leads = []
            self._seq = 0
            self._flush()
