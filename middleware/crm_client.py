"""Thin client for AutoSmart CRM POST /api/leads. Never raises: every outcome is classified."""
import json
import socket
import urllib.error
import urllib.request


class Outcome:
    CREATED = "created"      # 201, lead_id set
    RETRY = "retry"          # temporary: 429, 5xx, connection refused/reset
    FATAL = "fatal"          # retrying the same request cannot help: 400, 401, other 4xx
    UNCERTAIN = "uncertain"  # timed out: the CRM may still have created the lead

    def __init__(self, kind, status=None, lead_id=None, retry_after=None, detail=""):
        self.kind = kind
        self.status = status
        self.lead_id = lead_id
        self.retry_after = retry_after
        self.detail = detail

    def __repr__(self):
        return "Outcome(%s, status=%s, lead=%s, %s)" % (self.kind, self.status, self.lead_id, self.detail)


class CRMClient:
    def __init__(self, base_url, token, timeout, extra_headers=None):
        self.url = base_url.rstrip("/") + "/api/leads"
        self.token = token
        self.timeout = timeout
        self.extra_headers = extra_headers or {}

    def create_lead(self, lead):
        data = json.dumps(lead).encode("utf-8")
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + self.token,
                   "User-Agent": "autosmart-qiscus-middleware/1.0"}
        headers.update(self.extra_headers)
        req = urllib.request.Request(self.url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = _json(r.read())
                if r.status == 201 and body.get("id"):
                    return Outcome(Outcome.CREATED, r.status, lead_id=body["id"])
                return Outcome(Outcome.FATAL, r.status, detail="unexpected success body %r" % body)
        except urllib.error.HTTPError as e:
            body = _json(e.read())
            if e.code == 429:
                return Outcome(Outcome.RETRY, 429, retry_after=_retry_after(e.headers.get("Retry-After")),
                               detail="rate limited")
            if e.code >= 500:
                return Outcome(Outcome.RETRY, e.code, detail=body.get("error") or "server error")
            if e.code == 400:
                return Outcome(Outcome.FATAL, 400, detail="validation_error %s" % json.dumps(body.get("details")))
            if e.code == 401:
                return Outcome(Outcome.FATAL, 401, detail="unauthorized - check CRM_API_TOKEN")
            return Outcome(Outcome.FATAL, e.code, detail=str(body))
        except (socket.timeout, TimeoutError) as e:
            return Outcome(Outcome.UNCERTAIN, detail="timeout after %ss (%s)" % (self.timeout, e))
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                return Outcome(Outcome.UNCERTAIN, detail="timeout after %ss" % self.timeout)
            # Connection refused / DNS / reset before a response: the request never reached the CRM.
            return Outcome(Outcome.RETRY, detail="unreachable: %s" % e.reason)
        except (ConnectionError, OSError) as e:
            # Connection dropped mid-request: we cannot know if the CRM processed it.
            return Outcome(Outcome.UNCERTAIN, detail="connection error: %s" % e)


def _json(raw):
    try:
        v = json.loads(raw.decode("utf-8") or "{}")
        return v if isinstance(v, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def _retry_after(value):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None
