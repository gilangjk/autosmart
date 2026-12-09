"""Server-rendered HTML leads view.

Purpose: let a reviewer see at a glance whether the integration created
duplicate leads or stored wrong phone numbers. No JavaScript needed.
"""
import re
from collections import defaultdict
from html import escape

COUNTRIES = (("+60", "MY"), ("+65", "SG"), ("+62", "ID"))

PHONE_RULES = {
    # country: (valid pattern, human description)
    "MY": (re.compile(r"^\+601\d{8,9}$"), "MY mobile is +60 1x followed by 7-8 digits"),
    "SG": (re.compile(r"^\+65[3689]\d{7}$"), "SG numbers are +65 then 8 digits starting 3/6/8/9"),
    "ID": (re.compile(r"^\+628\d{8,11}$"), "ID mobile is +62 8xx with 9-12 digits after +62"),
}


def phone_country(phone):
    for prefix, cc in COUNTRIES:
        if phone.startswith(prefix):
            return cc
    return None


def phone_issues(lead):
    """Return a list of human-readable problems with the stored phone number."""
    phone = lead.get("phone")
    if not phone:
        if lead.get("source") == "whatsapp":
            return ["missing phone on a WhatsApp lead"]
        return []
    cc = phone_country(phone)
    if cc is None:
        return ["country code is not MY/SG/ID"]
    if phone[3:4] == "0":
        return ["trunk '0' kept after country code"]
    pattern, hint = PHONE_RULES[cc]
    if not pattern.match(phone):
        return ["does not look like a valid %s number (%s)" % (cc, hint)]
    return []


def analyse(leads):
    by_phone = defaultdict(list)
    by_ref = defaultdict(list)
    for l in leads:
        if l.get("phone"):
            by_phone[l["phone"]].append(l["id"])
        if l.get("external_ref"):
            by_ref[l["external_ref"]].append(l["id"])
    dup_phone = {k: v for k, v in by_phone.items() if len(v) > 1}
    dup_ref = {k: v for k, v in by_ref.items() if len(v) > 1}

    rows = []
    for l in leads:
        flags = []
        p_issues = phone_issues(l)
        if l.get("external_ref") in dup_ref:
            others = [i for i in dup_ref[l["external_ref"]] if i != l["id"]]
            flags.append(("dup", "Same Qiscus room as " + ", ".join(others)))
        if l.get("phone") in dup_phone:
            others = [i for i in dup_phone[l["phone"]] if i != l["id"]]
            flags.append(("dup", "Same phone as " + ", ".join(others)))
        for issue in p_issues:
            flags.append(("phone", issue))
        rows.append({"lead": l, "flags": flags,
                     "is_dup": any(k == "dup" for k, _ in flags),
                     "bad_phone": bool(p_issues)})

    stats = {
        "total": len(leads),
        "dup_leads": sum(1 for r in rows if r["is_dup"]),
        # a pair flagged by both room and phone is still one group
        "dup_groups": len({frozenset(v) for v in list(dup_ref.values()) + list(dup_phone.values())}),
        "bad_phone": sum(1 for r in rows if r["bad_phone"]),
        "by_source": defaultdict(int),
    }
    for l in leads:
        stats["by_source"][l.get("source")] += 1
    return rows, stats


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b2430;--muted:#667085;--line:#e4e7ec;
--accent:#0b6bcb;--dup:#fff4e0;--dupink:#9a5b00;--bad:#fde8e8;--badink:#b42318;--ok:#067647}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
header{background:#12263f;color:#fff;padding:16px 24px;display:flex;align-items:baseline;gap:16px;flex-wrap:wrap}
header h1{font-size:18px;margin:0}
header span{color:#b8c4d6;font-size:13px}
main{padding:20px 24px;max-width:1400px;margin:0 auto}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:16px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.stat b{display:block;font-size:24px;font-variant-numeric:tabular-nums}
.stat small{color:var(--muted)}
.stat.warn b{color:var(--dupink)} .stat.err b{color:var(--badink)}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0 12px}
.bar a{padding:4px 10px;border:1px solid var(--line);border-radius:999px;background:#fff;color:var(--ink);text-decoration:none;font-size:13px}
.bar a.on{background:var(--accent);border-color:var(--accent);color:#fff}
.bar .sp{flex:1}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:#f2f4f7;font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:var(--muted);position:sticky;top:0}
tr.dup td{background:var(--dup)} tr.bad td{background:var(--bad)}
td.mono,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;white-space:nowrap}
td.msg{min-width:220px;max-width:340px;color:#344054}
.tag{display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;font-weight:600;margin:1px 4px 1px 0;white-space:nowrap}
.src-whatsapp{background:#dcfae6;color:#085d3a}.src-facebook{background:#e0eaff;color:#2d31a6}
.src-instagram{background:#fce7f6;color:#9e165f}.src-other{background:#f2f4f7;color:#344054}
.cc{background:#eef4ff;color:#3538cd}
.f-dup{background:#ffead5;color:var(--dupink)} .f-phone{background:#fee4e2;color:var(--badink)}
.ok{color:var(--ok);font-size:12px}
.empty{padding:40px;text-align:center;color:var(--muted)}
h2{font-size:15px;margin:28px 0 8px}
.s2xx{color:var(--ok);font-weight:600}.s4xx{color:var(--dupink);font-weight:600}.s5xx{color:var(--badink);font-weight:600}
.legend{color:var(--muted);font-size:12px;margin-top:8px}
"""


def _qs(q, **changes):
    merged = dict(q)
    merged.update(changes)
    parts = ["%s=%s" % (k, escape(str(v))) for k, v in merged.items() if v not in (None, "")]
    return "?" + "&amp;".join(parts) if parts else "?"


def render(leads, calls, q):
    rows, stats = analyse(leads)
    show = q.get("show", "all")
    source = q.get("source", "")
    refresh = q.get("refresh", "5")

    visible = rows
    if show == "issues":
        visible = [r for r in rows if r["flags"]]
    if source:
        visible = [r for r in visible if r["lead"].get("source") == source]
    visible = list(reversed(visible))  # newest first

    out = []
    out.append("<!doctype html><html lang='en'><head><meta charset='utf-8'>")
    out.append("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    if refresh not in ("0", "off"):
        out.append("<meta http-equiv='refresh' content='%s'>" % escape(refresh))
    out.append("<title>AutoSmart CRM - Leads</title><style>%s</style></head><body>" % CSS)
    out.append("<header><h1>AutoSmart CRM &middot; Leads</h1>"
               "<span>Mock CRM for the Qiscus integration test &middot; data is fictional</span></header><main>")

    src_counts = ", ".join("%s %d" % (k, v) for k, v in sorted(stats["by_source"].items())) or "-"
    out.append("<div class='stats'>")
    out.append("<div class='stat'><b>%d</b><small>Total leads</small></div>" % stats["total"])
    out.append("<div class='stat %s'><b>%d</b><small>Leads in %d duplicate group(s)</small></div>"
               % ("warn" if stats["dup_leads"] else "", stats["dup_leads"], stats["dup_groups"]))
    out.append("<div class='stat %s'><b>%d</b><small>Suspicious phone numbers</small></div>"
               % ("err" if stats["bad_phone"] else "", stats["bad_phone"]))
    out.append("<div class='stat'><b style='font-size:15px;padding:6px 0'>%s</b><small>By source</small></div>"
               % escape(src_counts))
    out.append("</div>")

    out.append("<div class='bar'>")
    for key, label in (("all", "All leads"), ("issues", "Only problems")):
        out.append("<a class='%s' href='%s'>%s</a>" % ("on" if show == key else "", _qs(q, show=key), label))
    out.append("<span style='width:8px'></span>")
    for s in ("", "whatsapp", "facebook", "instagram", "other"):
        out.append("<a class='%s' href='%s'>%s</a>" % ("on" if source == s else "", _qs(q, source=s), s or "any source"))
    out.append("<span class='sp'></span>")
    if refresh in ("0", "off"):
        out.append("<a href='%s'>Auto-refresh: off</a>" % _qs(q, refresh="5"))
    else:
        out.append("<a class='on' href='%s'>Auto-refresh: %ss</a>" % (_qs(q, refresh="0"), escape(refresh)))
    out.append("</div>")

    out.append("<div class='wrap'><table><thead><tr>"
               "<th>Lead ID</th><th>Received</th><th>Name</th><th>Phone</th><th>Source</th>"
               "<th>Qiscus room (external_ref)</th><th>First message</th><th>First contact</th><th>Checks</th>"
               "</tr></thead><tbody>")
    if not visible:
        out.append("<tr><td colspan='9' class='empty'>No leads yet. POST to <span class='mono'>/api/leads</span> "
                   "or send a webhook through the middleware.</td></tr>")
    for r in visible:
        l = r["lead"]
        cls = "bad" if r["bad_phone"] else ("dup" if r["is_dup"] else "")
        phone = l.get("phone") or ""
        cc = phone_country(phone) if phone else None
        phone_html = "<span class='mono'>%s</span>" % escape(phone) if phone else "<span class='ok' style='color:#98a2b3'>&mdash;</span>"
        if cc:
            phone_html += " <span class='tag cc'>%s</span>" % cc
        msg = l.get("first_message") or ""
        short = msg if len(msg) <= 140 else msg[:140] + "..."
        flags_html = "".join("<span class='tag f-%s' title='%s'>%s</span><br>" % (
            kind, escape(text), escape(("DUPLICATE: " if kind == "dup" else "PHONE: ") + text))
            for kind, text in r["flags"]) or "<span class='ok'>&#10003; ok</span>"
        out.append(
            "<tr class='%s'><td class='mono'>%s</td><td class='mono'>%s</td><td>%s</td><td>%s</td>"
            "<td><span class='tag src-%s'>%s</span></td><td class='mono'>%s</td>"
            "<td class='msg' title='%s'>%s</td><td class='mono'>%s</td><td>%s</td></tr>" % (
                cls, escape(l["id"]), escape(l.get("received_at") or ""), escape(l.get("full_name") or ""),
                phone_html, escape(l.get("source") or "other"), escape(l.get("source") or ""),
                escape(l.get("external_ref") or "-"), escape(msg), escape(short),
                escape(l.get("created_at") or "-"), flags_html))
    out.append("</tbody></table></div>")
    out.append("<div class='legend'>Amber row = same Qiscus room or phone already has a lead. "
               "Red row = phone stored in E.164 but not a plausible MY/SG/ID number. "
               "The CRM itself never rejects duplicates &mdash; this page only makes them visible.</div>")

    out.append("<h2>Recent API calls to POST /api/leads</h2>")
    out.append("<div class='wrap'><table><thead><tr><th>Time (UTC)</th><th>Status</th><th>Scenario</th>"
               "<th>Lead</th><th>Duration</th><th>Note</th></tr></thead><tbody>")
    if not calls:
        out.append("<tr><td colspan='6' class='empty'>No calls since the CRM started.</td></tr>")
    for c in calls:
        st = c.get("status") or 0
        scls = "s2xx" if st < 300 else ("s4xx" if st < 500 else "s5xx")
        out.append("<tr><td class='mono'>%s</td><td class='%s'>%s</td><td>%s</td><td class='mono'>%s</td>"
                   "<td class='mono'>%s ms</td><td>%s</td></tr>" % (
                       escape(c.get("at") or ""), scls, st, escape(c.get("scenario") or "-"),
                       escape(c.get("lead_id") or "-"), c.get("ms", 0), escape(c.get("note") or "")))
    out.append("</tbody></table></div></main></body></html>")
    return "".join(out)
