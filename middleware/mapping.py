"""Map a Qiscus NEW_SESSION_WEBHOOK payload to an AutoSmart CRM lead (R1)."""
import hashlib
import json
import re

from middleware.phone import normalize

SOURCE_MAP = {
    "wa": "whatsapp", "whatsapp": "whatsapp",
    "fb": "facebook", "facebook": "facebook",
    "ig": "instagram", "instagram": "instagram",
}
MAX_NAME = 100
MAX_MESSAGE = 1000
_FILE_TAG = re.compile(r"\[/?file\]")


class NotALeadEvent(Exception):
    """Valid JSON, but not something that should become a lead (e.g. other webhook type)."""


class MalformedWebhook(Exception):
    """Payload is missing the structure we need."""


def _get(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _room_options(room):
    """payload.room.options is a JSON-encoded *string*, not an object."""
    raw = (room or {}).get("options")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def map_source(webhook):
    room = _get(webhook, "payload", "room")
    opts = _room_options(room)
    raw = (_get(webhook, "room_log", "source") or opts.get("source") or opts.get("channel") or "")
    raw = str(raw).strip().lower()
    return SOURCE_MAP.get(raw, "other"), raw


def first_message(message):
    """Text for text messages; caption (or a readable placeholder) for attachments."""
    if not isinstance(message, dict):
        return None
    mtype = (message.get("type") or "text").lower()
    text = message.get("text")
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    if mtype == "text":
        result = text
    else:
        caption = (payload.get("caption") or "").strip()
        url = payload.get("url") or ""
        if not url and isinstance(text, str):
            url = _FILE_TAG.sub("", text).strip()
        label = "[%s%s]" % (mtype.replace("_", " "), (": " + url) if url else "")
        result = ("%s %s" % (caption, label)).strip() if caption else label
    if not isinstance(result, str):
        return None
    result = result.strip()
    if len(result) > MAX_MESSAGE:
        result = result[:MAX_MESSAGE - 3] + "..."
    return result or None


def idempotency_key(webhook):
    """Same session => same key. Room id + first message id identifies a session;
    falls back to a hash of the canonical body (identical redelivery => identical hash)."""
    room_id = _get(webhook, "payload", "room", "id_str") or _get(webhook, "room_log", "room_id")
    msg_id = _get(webhook, "payload", "message", "id_str") or _get(webhook, "payload", "message", "id")
    if room_id and msg_id:
        return "qiscus:%s:%s" % (room_id, msg_id)
    canonical = json.dumps(webhook, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def to_lead(webhook, default_country="MY"):
    """Returns (lead_fields, info). info carries data the middleware needs but the CRM doesn't:
    phone_error, raw_source, customer_key."""
    if not isinstance(webhook, dict):
        raise MalformedWebhook("body is not a JSON object")
    wtype = webhook.get("webhook_type")
    if wtype and wtype != "NEW_SESSION_WEBHOOK":
        raise NotALeadEvent("webhook_type=%s" % wtype)
    if webhook.get("is_new_session") is False:
        raise NotALeadEvent("is_new_session=false")
    payload = webhook.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("from"), dict):
        raise MalformedWebhook("payload.from is missing")

    sender = payload["from"]
    room = payload.get("room") if isinstance(payload.get("room"), dict) else {}
    room_log = webhook.get("room_log") if isinstance(webhook.get("room_log"), dict) else {}

    source, raw_source = map_source(webhook)

    name = (sender.get("name") or room.get("name") or room_log.get("name") or "").strip()
    if not name:
        name = "Unknown %s customer" % source
    name = name[:MAX_NAME]

    lead = {"full_name": name, "source": source}
    info = {"raw_source": raw_source, "phone_error": None, "phone_raw": None}

    # Only WhatsApp carries a phone number; for FB/IG this field is a platform ID.
    if source == "whatsapp":
        raw_phone = sender.get("email") or room_log.get("user_id")
        info["phone_raw"] = raw_phone
        phone, err = normalize(raw_phone, default_country)
        if phone:
            lead["phone"] = phone
        else:
            info["phone_error"] = err

    msg = first_message(payload.get("message"))
    if msg:
        lead["first_message"] = msg

    ref = room.get("id_str") or (str(room["id"]) if room.get("id") is not None else None) or room_log.get("room_id")
    if ref:
        lead["external_ref"] = str(ref)

    created = _get(payload, "message", "timestamp") or room_log.get("created_at")
    if created:
        lead["created_at"] = created

    # Who is this customer, independent of the session? Used for the returning-customer rule.
    if lead.get("phone"):
        info["customer_key"] = "phone:" + lead["phone"]
    else:
        platform_id = sender.get("id_str") or sender.get("email") or room_log.get("user_id")
        info["customer_key"] = "%s:%s" % (source, platform_id) if platform_id else None
    return lead, info
