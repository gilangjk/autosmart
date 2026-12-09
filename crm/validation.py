"""Request validation for POST /api/leads, following Appendix B."""
import re
from datetime import datetime

E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
SOURCES = ("whatsapp", "facebook", "instagram", "other")


def _is_iso8601(value):
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except (ValueError, AttributeError):
        return False


def validate_lead(body):
    """Return a list of {"field", "message"} errors; empty list means valid."""
    if not isinstance(body, dict):
        return [{"field": "body", "message": "must be a JSON object"}]

    errors = []

    def err(field, message):
        errors.append({"field": field, "message": message})

    name = body.get("full_name")
    if name is None:
        err("full_name", "is required")
    elif not isinstance(name, str):
        err("full_name", "must be a string")
    elif not (1 <= len(name.strip()) and len(name) <= 100):
        err("full_name", "must be 1-100 characters")

    source = body.get("source")
    if source is None:
        err("source", "is required")
    elif source not in SOURCES:
        err("source", "must be one of: " + ", ".join(SOURCES))

    phone = body.get("phone")
    if phone is None or phone == "":
        if source == "whatsapp":
            err("phone", "is required when source is whatsapp")
    elif not isinstance(phone, str) or not E164_RE.match(phone):
        err("phone", "must be E.164")

    msg = body.get("first_message")
    if msg is not None:
        if not isinstance(msg, str):
            err("first_message", "must be a string")
        elif len(msg) > 1000:
            err("first_message", "must be at most 1000 characters")

    ref = body.get("external_ref")
    if ref is not None and not isinstance(ref, str):
        err("external_ref", "must be a string")

    created = body.get("created_at")
    if created is not None and (not isinstance(created, str) or not _is_iso8601(created)):
        err("created_at", "must be an ISO 8601 timestamp")

    return errors
