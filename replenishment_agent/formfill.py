"""Optional helper for a supplier's OWN website contact form. OFF by default; a person enables it per supplier.

What it does, for an APPROVED RFQ whose channel is web_form:
  1. refuses business directories (Yellow Pages, Al Fehris, ...): their "request a quote" buttons are never automated
  2. checks robots.txt for the form page; if robots.txt disallows it, it stops
  3. reads the form and matches each field (name, company, email, phone, subject, message) to our company profile
     (messaging.json "company_profile") and the approved RFQ text
  4. writes a FILL SHEET outbox/<RFQ>_FORM.html: each field with its value and a Copy button, and a link to the real
     form. A CAPTCHA is reported, never bypassed.
It NEVER submits anything. A person opens the form, pastes, checks, presses Submit, then marks the RFQ sent
(rfq-mark-sent / POST /rfq/{id}/mark-sent).
"""
from __future__ import annotations
import html, os, re
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import workflow as wf
from db import now_utc, tx

DIRECTORY_HOSTS = ("yellowpages.com.eg", "alfehris.com", "kimatech", "yellowpages", "dalil", "egypt-business")
UA = "replenishment-agent-formhelper"
FIELDS = [   # (what, pattern on name / id / label / placeholder)
    ("email", r"e-?mail|بريد|ايميل|إيميل"),
    ("phone", r"phone|mobile|tel|whats|هاتف|موبايل|جوال|تليفون|واتس"),
    ("company", r"company|organi[sz]ation|business|firm|شركة|الشركة|مؤسسة"),
    ("subject", r"subject|topic|title|موضوع|عنوان"),
    ("message", r"message|comment|enquiry|inquiry|details|request|body|رسالة|استفسار|تفاصيل|طلب|ملاحظات"),
    ("city", r"city|مدينة|محافظة"),
    ("name", r"name|contact|person|الاسم|اسم"),
]
CAPTCHA = re.compile(r"g-recaptcha|recaptcha|hcaptcha|cf-turnstile|captcha", re.I)


def enable(con, env_id, party_id, by):
    """A person allows the helper for this supplier's own form."""
    by = wf.require_human(by, "enable the form helper")
    with tx(con):
        con.execute("INSERT INTO ext_form_prefill(party_id,environment_id,enabled_by,enabled_at_utc) VALUES (?,?,?,?) "
                    "ON CONFLICT(environment_id,party_id) DO UPDATE SET enabled_by=excluded.enabled_by, "
                    "enabled_at_utc=excluded.enabled_at_utc", (party_id, env_id, by, now_utc()))


def _fetch_default(url):
    import requests
    r = requests.get(url, timeout=20, headers={"User-Agent": UA})
    return r.status_code, r.text


def robots_allows(url, fetch) -> bool:
    u = urlparse(url)
    try:
        code, text = fetch(f"{u.scheme}://{u.netloc}/robots.txt")
    except Exception:
        return True                                   # robots.txt unreachable: treated as no rules (standard)
    if code >= 400:
        return True
    rp = RobotFileParser()
    rp.parse(text.splitlines())
    return rp.can_fetch(UA, url)


def read_form(page_html: str, url: str) -> dict:
    """The first form that has a text area or an email field: its fields with labels."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(page_html, "html.parser")
    forms = soup.find_all("form") or [soup]
    form = next((f for f in forms if f.find("textarea") or f.find("input", attrs={"type": "email"})), forms[0])
    labels = {l.get("for"): l.get_text(" ", strip=True) for l in soup.find_all("label") if l.get("for")}
    fields = []
    for el in form.find_all(["input", "textarea", "select"]):
        typ = (el.get("type") or el.name).lower()
        if typ in ("hidden", "submit", "button", "image", "reset", "file", "checkbox", "radio", "password"):
            continue
        key = el.get("name") or el.get("id") or ""
        label = labels.get(el.get("id")) or el.get("placeholder") or el.get("aria-label") or key
        fields.append(dict(name=key, label=label or typ, type=typ))
    action = form.get("action") if hasattr(form, "get") else None
    return dict(fields=fields, action=urljoin(url, action) if action else url,
                captcha=bool(CAPTCHA.search(page_html)))


def match_values(fields: list[dict], r, profile: dict) -> list[dict]:
    body = r["body"]
    values = dict(name=profile.get("contact_person") or "", company=profile.get("name") or "",
                  email=profile.get("email") or "", phone=profile.get("phone") or "", city=profile.get("city") or "",
                  subject=f"{r['rfq_number']} - Request for quotation / طلب عرض سعر", message=body)
    out, used = [], set()
    for f in fields:
        hay = f"{f['name']} {f['label']}".lower()
        what = "message" if f["type"] == "textarea" else "email" if f["type"] == "email" else \
            "phone" if f["type"] == "tel" else next((w for w, pat in FIELDS if re.search(pat, hay, re.I)), None)
        if what in used and what != "message":
            what = None
        if what:
            used.add(what)
        out.append(dict(f, what=what or "?", value=values.get(what, "") if what else "(a person decides)"))
    return out


def prepare(con, rfq_id, by, outbox_dir, profile: dict | None = None, fetch=None) -> dict:
    by = wf.require_human(by, "prepare a form")
    r = wf.get_rfq(con, rfq_id)
    if r["channel"] != "web_form" or not (r["recipient"] or "").startswith(("http://", "https://")):
        raise wf.InvalidInput(f"{r['rfq_number']} is not a web-form RFQ with a form URL")
    if r["status"] != "approved" or not wf.rfq_hash_unchanged(r):
        raise wf.WorkflowError(f"{r['rfq_number']} must be approved (unchanged text) before the form is prepared")
    host = urlparse(r["recipient"]).netloc.lower()
    if any(d in host for d in DIRECTORY_HOSTS):
        raise wf.NotAllowed(f"{host} is a business directory: its forms are never automated. Use the prepared text "
                            "(rfq-show), submit it yourself, then rfq-mark-sent")
    if not con.execute("SELECT 1 FROM ext_form_prefill WHERE environment_id=? AND party_id=?",
                       (r["environment_id"], r["supplier_id"])).fetchone():
        raise wf.NotAllowed(f"the form helper is OFF for {r['supplier_id']}; a person enables it first "
                            "(form-prefill-enable --company ID --by NAME)")
    fetch = fetch or _fetch_default
    if not robots_allows(r["recipient"], fetch):
        raise wf.NotAllowed(f"robots.txt of {host} does not allow reading {r['recipient']}; submit it by hand")
    code, page = fetch(r["recipient"])
    if code >= 400:
        raise wf.WorkflowError(f"the form page answered HTTP {code}; submit it by hand")
    form = read_form(page, r["recipient"])
    if profile is None:
        import config
        profile = config._load_opt("messaging.json").get("company_profile", {})
    fields = match_values(form["fields"], r, profile)
    note = ("NOT submitted. Open the form, paste each value, check it, press Submit yourself, then rfq-mark-sent."
            + (" The form has a CAPTCHA: a person must solve it." if form["captcha"] else ""))
    rows = "".join(
        f"<tr><td>{html.escape(f['label'])}</td><td><textarea id='f{i}' rows='{8 if f['what'] == 'message' else 1}' "
        f"dir='auto'>{html.escape(str(f['value']))}</textarea></td><td><button onclick=\"navigator.clipboard."
        f"writeText(document.getElementById('f{i}').value)\">Copy</button></td></tr>" for i, f in enumerate(fields))
    page_out = (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(r['rfq_number'])} form</title>"
                f"<style>body{{font-family:Arial,Tahoma,sans-serif;margin:16px}}td{{padding:6px;vertical-align:top}}"
                f"textarea{{width:min(560px,70vw)}}</style></head><body><h2>{html.escape(r['rfq_number'])}: fill sheet"
                f"</h2><p><b>{html.escape(note)}</b></p><p><a href='{html.escape(r['recipient'])}' target='_blank' "
                f"rel='noopener'>Open the supplier's form</a></p><table>{rows}</table></body></html>")
    os.makedirs(outbox_dir, exist_ok=True)
    path = os.path.join(outbox_dir, f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', r['rfq_number'])}_FORM.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(page_out)
    with tx(con):
        con.execute("INSERT INTO ext_rfq_events(rfq_id,event_at_utc,actor,old_status,new_status,reason) "
                    "VALUES (?,?,?,?,?,?)", (rfq_id, now_utc(), by, r["status"], r["status"],
                                             f"form fill sheet prepared ({len(fields)} fields); not submitted"))
    return dict(path=path, fields=fields, captcha=form["captcha"], form_url=r["recipient"], note=note)
