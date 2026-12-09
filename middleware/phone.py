"""Phone normalization to E.164 for AutoSmart's markets (MY, SG, ID).

Rules (see README "Phone normalization" for the reasoning):
  * "+cc..." or "00cc..."            -> international; validated against the country's rules
                                        when cc is MY/SG/ID, otherwise accepted if 8-15 digits.
  * "0..." (trunk prefix)            -> local number of DEFAULT_COUNTRY (configurable, MY by default).
  * digits starting with 60/65/62    -> international without "+", as WhatsApp sends them.
  * anything else                    -> rejected. We never guess: a wrong phone number in the CRM
                                        is worse than a lead that a human reviews.

normalize() returns (e164, None) on success or (None, reason) on failure.
"""
import re

# country -> (calling code, list of valid national-number patterns)
COUNTRIES = {
    "MY": ("60", [re.compile(r"^1\d{8,9}$"),        # mobile: 01x-xxx xxxx / 011-xxxx xxxx
                  re.compile(r"^[3-9]\d{7,8}$")]),   # landline: 03-xxxx xxxx etc.
    "SG": ("65", [re.compile(r"^[3689]\d{7}$")]),    # 8 digits, no trunk prefix
    "ID": ("62", [re.compile(r"^8\d{8,11}$"),        # mobile: 08xx-xxxx-xxxx
                  re.compile(r"^[2-7]\d{7,10}$")]),  # landline
}
CODE_TO_COUNTRY = {code: cc for cc, (code, _) in COUNTRIES.items()}

_ALLOWED = re.compile(r"^[\d\s\-\.\(\)\+/]+$")


def _valid_national(country, national):
    return any(p.match(national) for p in COUNTRIES[country][1])


def _from_country_code(digits):
    """digits already stripped of '+'/'00'. Returns (e164, reason)."""
    for code, country in CODE_TO_COUNTRY.items():
        if digits.startswith(code):
            national = digits[len(code):]
            # Common mistake: "+60 012-345 6789" -> trunk 0 kept after the country code.
            if national.startswith("0"):
                national = national[1:]
            if _valid_national(country, national):
                return "+" + code + national, None
            return None, "not a valid %s number" % country
    return None, None  # not one of our countries


def normalize(raw, default_country="MY"):
    if raw is None:
        return None, "empty"
    if not isinstance(raw, str):
        raw = str(raw)
    s = raw.strip()
    if not s:
        return None, "empty"
    if not _ALLOWED.match(s):
        return None, "contains characters that are not part of a phone number"
    if s.count("+") > 1 or ("+" in s and not s.startswith("+")):
        return None, "misplaced '+'"

    digits = re.sub(r"\D", "", s)
    international = s.startswith("+")
    if not international and digits.startswith("00"):
        international, digits = True, digits[2:]

    if international:
        e164, reason = _from_country_code(digits)
        if e164 or reason:
            return e164, reason
        # Foreign number outside MY/SG/ID: accept if it is a plausible E.164 length.
        if re.match(r"^[1-9]\d{7,14}$", digits):
            return "+" + digits, None
        return None, "not a valid international number"

    if digits.startswith("0"):
        country = default_country.upper()
        if country not in COUNTRIES:
            return None, "unsupported default country %s" % country
        national = digits[1:]
        if _valid_national(country, national):
            return "+" + COUNTRIES[country][0] + national, None
        return None, "local format but not a valid %s number" % country

    # No '+' and no trunk 0: WhatsApp-style "60123456781".
    e164, reason = _from_country_code(digits)
    if e164 or reason:
        return e164, reason
    return None, "no country code and not a recognisable local number"
