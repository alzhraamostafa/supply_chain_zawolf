"""Requests for quotation (RFQ): supplier websites show no prices, so we ask.

Flow (rules live in workflow.py):
  draft -> pending_approval -> approved -> sent -> quote_received | replied_needs_review | no_response | declined
                                                  | bounced | cancelled
  * create_rfqs: one RFQ per supplier who can supply the lines of a purchase request
      (suppliers from purchase history + website matches a person confirmed). English AND Arabic text.
  * create_sourcing_rfqs: materials with NO purchase history ("needs sourcing"); a person picks the suppliers.
  * edit_rfq: a person changes the text; an edit after approval voids the approval.
  * approve_rfq: a person other than the creator / editor approves the exact text (message hash stored).
  * send_rfq: only when approved and the text is unchanged; simulated / mailto / smtp (sender.py). Never twice.
  * followups: no reply after policy rfq_followup_days -> no_response + a reminder DRAFT that needs approval.
  * redo: a bounced (or no-response) RFQ is never re-sent; redo makes a NEW RFQ (new number, optionally a corrected
    address) that needs a new approval.
An RFQ asks for prices; it never states one and does not commit us to buy.
"""
from __future__ import annotations
import json, re
from datetime import date, timedelta

import drafter
import scraper
import workflow as wf
from db import now_utc, tx
from workflow import InvalidInput, NotFound, WorkflowError

RFQError = WorkflowError                      # v2 name, kept so existing callers keep working
OPEN = wf.RFQ_OPEN
KIND_CATEGORY = {"chemical": "Chemical Gradients", "primary_packaging": "Primary Packaging",
                 "closure_packaging": "Closures & Pumps"}
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ------------------------------------------------------------------ supplier contacts
def add_contact(con, env_id, supplier_id, channel, address, language, by) -> int:
    """A person enters and vouches for a supplier contact (verified_by = that person)."""
    by = wf.require_human(by, "verify a contact")
    if not con.execute("SELECT 1 FROM suppliers WHERE supplier_id=?", (supplier_id,)).fetchone():
        raise NotFound(f"supplier {supplier_id} not found")
    if channel not in ("email", "whatsapp", "web_form"):
        raise InvalidInput("channel must be email, whatsapp or web_form")
    if language not in ("en", "ar"):
        raise InvalidInput("language must be en or ar")
    address = (address or "").strip()
    if channel == "email" and not EMAIL.match(address):
        raise InvalidInput(f"not an email address: {address}")
    if channel == "whatsapp" and len(re.sub(r"\D", "", address)) < 8:
        raise InvalidInput("WhatsApp number must include the country code, e.g. +2010xxxxxxxx")
    if channel == "web_form" and not address.startswith(("http://", "https://")):
        raise InvalidInput("web_form address must be the form URL")
    with tx(con):
        con.execute("UPDATE ext_supplier_contacts SET active=0 WHERE environment_id=? AND supplier_id=? AND channel=?",
                    (env_id, supplier_id, channel))
        cur = con.execute("""INSERT INTO ext_supplier_contacts(environment_id,supplier_id,channel,address,language,active,
                               verified_by,verified_at_utc,created_by,created_at_utc) VALUES (?,?,?,?,?,1,?,?,?,?)
                             ON CONFLICT(environment_id,supplier_id,channel,address) DO UPDATE SET active=1,
                               language=excluded.language, verified_by=excluded.verified_by,
                               verified_at_utc=excluded.verified_at_utc""",
                          (env_id, supplier_id, channel, address, language, by, now_utc(), by, now_utc()))
    return cur.lastrowid


def contact_for(con, env_id, supplier_id, json_contacts: dict) -> dict:
    """Verified contact from the database first (email > whatsapp > web_form), else suppliers_contacts.json."""
    rows = {r["channel"]: r for r in con.execute(
        "SELECT * FROM ext_supplier_contacts WHERE environment_id=? AND supplier_id=? AND active=1", (env_id, supplier_id))}
    for ch in ("email", "whatsapp", "web_form"):
        if ch in rows:
            return dict(channel=ch, recipient=rows[ch]["address"], language=rows[ch]["language"],
                        verified_by=rows[ch]["verified_by"])
    c = json_contacts.get(supplier_id, {})
    channel = c.get("rfq_channel") or ("email" if c.get("email") else "manual")
    if channel == "email" and not c.get("email"):
        channel = "manual"
    recipient = c.get("email") if channel == "email" else (c.get("form_url") or c.get("website") or c.get("phone"))
    return dict(channel=channel, recipient=recipient or None, language=c.get("language", "en"),
                verified_by=c.get("verified_by") or None)


# ------------------------------------------------------------------ who to ask
def candidate_suppliers(con, material: str, aliases: dict, limit: int) -> list[str]:
    """History suppliers first (best quality rating first), then suppliers found on the web and confirmed."""
    hist = [r[0] for r in con.execute(
        "SELECT r.supplier_id, MAX(s.quality_rating) q FROM procurement_rfq_history r JOIN suppliers s USING(supplier_id) "
        "WHERE r.material_sku_code IN (SELECT ? UNION SELECT key FROM json_each(?) WHERE value=?) "
        "GROUP BY r.supplier_id ORDER BY q DESC", (material, json.dumps(aliases), material))]
    out = list(hist)
    for s in scraper.suppliers_offering(con, material):
        if s not in out:
            out.append(s)
    return out[:limit]


def category_suppliers(con, kind: str) -> list[str]:
    """Suppliers whose category fits the material kind: shown to the person who picks sourcing candidates."""
    return [r[0] for r in con.execute("SELECT supplier_id FROM suppliers WHERE material_category=? "
                                      "ORDER BY quality_rating DESC", (KIND_CATEGORY.get(kind, ""),))]


# ------------------------------------------------------------------ creating drafts
def _next_number(con, env_id):
    n = con.execute("SELECT COALESCE(MAX(rfq_id),0)+1 FROM ext_rfqs").fetchone()[0]
    return f"RFQ-{env_id}-{n:05d}"


def party_name(con, party_id) -> str:
    """Registered supplier or directory company (CO-...)."""
    r = con.execute("SELECT supplier_name FROM suppliers WHERE supplier_id=?", (party_id,)).fetchone() or \
        con.execute("SELECT name FROM ext_companies WHERE company_id=?", (party_id,)).fetchone()
    if r is None:
        raise NotFound(f"unknown supplier / company {party_id}")
    return r[0].split(" (")[0]


def _insert(con, env_id, supplier_id, pr_id, items, actor, contact, purpose, reply_days, today, llm,
            reminder_of=None, original_number=None, submit=True) -> int:
    """items: dicts with material, stock_item_id, unit, qty, needed_by, pr_line_id (or None)."""
    name = party_name(con, supplier_id)
    number = _next_number(con, env_id)
    for i in items:                       # the supplier's own name/code, so they recognise it and reply with it
        i["s_name"], i["s_code"] = scraper.supplier_name_for(con, supplier_id, i["material"])
    msg_lines = [dict(material=i["material"], qty=i["qty"], unit=i["unit"], needed_by=i["needed_by"],
                      supplier_name=i["s_name"], supplier_code=i["s_code"]) for i in items]
    texts, source = {}, "template"
    for lang in ("en", "ar"):
        if purpose == "reminder":
            s, b, src = drafter.reminder_message(name, number, original_number, msg_lines, lang)
        else:
            s, b, src = drafter.rfq_message(name, number, msg_lines, lang, llm)
        texts[lang] = (s, b)
        source = "llm" if src == "llm" else source
    lang = contact["language"] if contact["language"] in ("en", "ar") else "en"
    row = dict(channel=contact["channel"], recipient=contact["recipient"], language=lang,
               subject=texts[lang][0], body=texts[lang][1], subject_en=texts["en"][0], body_en=texts["en"][1],
               subject_ar=texts["ar"][0], body_ar=texts["ar"][1])
    h = wf.rfq_message_hash(row)
    due = (date.fromisoformat(today) + timedelta(days=reply_days)).isoformat()
    with tx(con):
        cur = con.execute("""INSERT INTO ext_rfqs(rfq_number,environment_id,purchase_request_id,supplier_id,channel,recipient,
                               language,subject,body,subject_en,body_en,subject_ar,body_ar,body_source,purpose,reminder_of,
                               status,created_by,created_at_utc,reply_due_date,message_hash)
                             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'draft',?,?,?,?)""",
                          (number, env_id, pr_id, supplier_id, row["channel"], row["recipient"], lang, row["subject"],
                           row["body"], *texts["en"], *texts["ar"], source, purpose, reminder_of, actor, now_utc(), due, h))
        rid = cur.lastrowid
        for i in items:
            con.execute("INSERT INTO ext_rfq_lines(rfq_id,purchase_request_line_id,stock_item_id,material,unit,"
                        "qty_base_units,needed_by,supplier_product_name,supplier_product_code) VALUES (?,?,?,?,?,?,?,?,?)",
                        (rid, i.get("pr_line_id"), i["stock_item_id"], i["material"], i["unit"], int(i["qty"]),
                         i["needed_by"], i["s_name"], i["s_code"]))
        con.execute("INSERT INTO ext_rfq_events(rfq_id,event_at_utc,actor,old_status,new_status,reason) VALUES (?,?,?,?,?,?)",
                    (rid, now_utc(), actor, None, "draft",
                     f"{purpose} RFQ drafted" + (f" (reminder for {original_number})" if original_number else "")))
    if submit:
        wf.rfq_submit(con, rid, actor, "drafted by the agent, waiting for a person to approve")
    return rid


def create_rfqs(con, pr_id: int, actor: str, contacts: dict, aliases: dict, *, max_suppliers=3,
                reply_days=3, llm=None, today=None, env_id=None, submit=True) -> list[int]:
    """One RFQ per candidate supplier for the lines of a purchase request. Skips suppliers with an open RFQ."""
    pr = con.execute("SELECT * FROM purchase_requests WHERE purchase_request_id=?", (pr_id,)).fetchone()
    if pr is None:
        raise NotFound("purchase request not found")
    if pr["status"] == "rejected":
        raise WorkflowError("purchase request was rejected")
    env_id = env_id or pr["environment_id"]
    lines = con.execute("""SELECT l.purchase_request_line_id, l.stock_item_id, l.requested_quantity_base_units qty,
                                  l.quantity_policy_json, s.item_name material, s.base_unit unit
                           FROM purchase_request_lines l JOIN stock_items s USING(stock_item_id)
                           WHERE l.purchase_request_id=?""", (pr_id,)).fetchall()
    by_supplier: dict[str, list] = {}
    for ln in lines:
        pol = json.loads(ln["quantity_policy_json"])
        as_of = pol.get("as_of") or today or date.today().isoformat()
        needed_by = (date.fromisoformat(as_of) + timedelta(days=int(pol.get("lead_days") or 0))).isoformat()
        for sup in candidate_suppliers(con, ln["material"], aliases, max_suppliers):
            by_supplier.setdefault(sup, []).append(dict(material=ln["material"], stock_item_id=ln["stock_item_id"],
                                                        unit=ln["unit"], qty=ln["qty"], needed_by=needed_by,
                                                        pr_line_id=ln["purchase_request_line_id"]))
    today = today or json.loads(lines[0]["quantity_policy_json"]).get("as_of") if lines else today
    created = []
    for sup, items in by_supplier.items():
        exists = con.execute(f"SELECT 1 FROM ext_rfqs WHERE purchase_request_id=? AND supplier_id=? "
                             f"AND status IN ({','.join('?' * len(OPEN))})", (pr_id, sup, *OPEN)).fetchone()
        if exists:
            continue
        created.append(_insert(con, env_id, sup, pr_id, items, actor, contact_for(con, env_id, sup, contacts),
                               "replenishment", reply_days, today or date.today().isoformat(), llm, submit=submit))
    return created


def create_sourcing_rfqs(con, env_id, items: list[dict], suppliers: list[str], actor, contacts, *, reply_days=3,
                         today=None, llm=None, submit=True) -> list[int]:
    """Materials with no purchase history. items: material, kind, unit, qty (base units), needed_by.
    A person picks the suppliers; every supplier gets one RFQ for all items. No price in the message."""
    if not items:
        raise InvalidInput("no materials given")
    if not suppliers:
        raise InvalidInput("pick at least one supplier; candidates by category: " + "; ".join(
            f"{i['material']}: {', '.join(category_suppliers(con, i['kind'])) or '-'}" for i in items))
    import companies as co
    known = {r[0] for r in con.execute("SELECT supplier_id FROM suppliers")}
    comp = {r["company_id"]: r for r in con.execute("SELECT * FROM ext_companies WHERE environment_id=?", (env_id,))}
    bad = [s for s in suppliers if s not in known and s not in comp]
    if bad:
        raise NotFound(f"unknown supplier(s) / company(ies) {bad}")
    blocked = [s for s in suppliers if s in comp and comp[s]["status"] != "active"]
    if blocked:
        raise wf.NotAllowed(f"{blocked} must not be contacted (status do_not_contact / rejected)")
    for i in items:
        if int(i["qty"]) <= 0:
            raise InvalidInput(f"{i['material']}: quantity must be positive")
        date.fromisoformat(i["needed_by"])
        i["stock_item_id"] = wf.ensure_stock_item(con, i["material"], i["kind"], i["unit"])
    today = today or date.today().isoformat()
    created = []
    for sup in dict.fromkeys(suppliers):
        open_mats = {r[0] for r in con.execute(
            f"SELECT l.material FROM ext_rfq_lines l JOIN ext_rfqs r USING(rfq_id) WHERE r.supplier_id=? AND "
            f"r.environment_id=? AND r.purpose='sourcing' AND r.status IN ({','.join('?' * len(OPEN))})",
            (sup, env_id, *OPEN))}
        todo = [dict(i) for i in items if i["material"] not in open_mats]
        if todo:
            ct = co.contact(comp[sup]) if sup in comp else contact_for(con, env_id, sup, contacts)
            created.append(_insert(con, env_id, sup, None, todo, actor, ct, "sourcing", reply_days, today, llm,
                                   submit=submit))
    return created


# ------------------------------------------------------------------ human steps
def line_names(con, rfq_id) -> list[str]:
    """Our material names and the supplier's own product names / codes on this RFQ (allowed in the text)."""
    out = []
    for l in con.execute("SELECT material, supplier_product_name, supplier_product_code FROM ext_rfq_lines "
                         "WHERE rfq_id=?", (rfq_id,)):
        out += [x for x in l if x]
    return out


def edit_rfq(con, rfq_id, by, changes: dict) -> str:
    by = wf.require_human(by, "edit")
    names = line_names(con, rfq_id)
    return wf.rfq_edit(con, rfq_id, by, changes, validate=lambda t, lang: drafter.check_rfq_text(t, lang, names))


def approve_rfq(con, rfq_id, by, note="approved to send"):
    wf.rfq_approve(con, rfq_id, by, note)


def approve_batch(con, rfq_ids, by, note="approved in a batch") -> list[dict]:
    """The person reviewed the whole list. Every RFQ still passes every rule on its own; one refusal does not
    stop the others."""
    out = []
    for i in rfq_ids:
        try:
            wf.rfq_approve(con, i, by, note)
            out.append(dict(rfq_id=i, ok=True, status="approved"))
        except WorkflowError as e:
            out.append(dict(rfq_id=i, ok=False, error=str(e)))
    return out


def send_batch(con, rfq_ids, by, sender, sent_on=None) -> list[dict]:
    """Send every APPROVED RFQ of the list. Each RFQ passes every rule on its own; a refusal or failure is reported
    and the batch continues. Between real emails the sender pauses send_pause_seconds.
    result status: sent | manual_pending | refused (a rule, nothing left) | failed (mail server, nothing marked sent)"""
    from sender import SendFailed
    out, real = [], 0
    for i in rfq_ids:
        if real and getattr(sender, "mode", "") == "smtp" and getattr(sender, "pause_seconds", 0) > 0:
            sender.sleep(sender.pause_seconds)
        try:
            res = send_rfq(con, i, by, sender, sent_on)
            real += res.get("mode") == "smtp"
            out.append(dict(res, ok=True))
        except SendFailed as e:
            out.append(dict(rfq_id=i, ok=False, status="failed", error=str(e)))
        except WorkflowError as e:
            out.append(dict(rfq_id=i, ok=False, status="refused", error=str(e)))
        except Exception as e:                                       # unexpected: report it, keep going
            out.append(dict(rfq_id=i, ok=False, status="failed", error=f"{type(e).__name__}: {e}"))
    return out


def send_rfq(con, rfq_id, by, sender, sent_on=None) -> dict:
    """Gate (workflow) -> text check (both languages) -> deliver (sender) -> mark sent. Returns what happened.
    sender: sender.RFQSender (a v2 Mailer is wrapped in one)."""
    from sender import RFQSender
    if not isinstance(sender, RFQSender):
        sender = RFQSender(getattr(sender, "cfg", {}), sender)
    r = wf.rfq_send_gate(con, rfq_id, by)
    for lang in ("en", "ar"):
        body = r[f"body_{lang}"] or (r["body"] if r["language"] == lang else None)
        problems = drafter.check_rfq_text(body, lang, line_names(con, rfq_id)) if body else []
        if problems:
            raise InvalidInput(f"{r['rfq_number']} {lang} text refused: " + "; ".join(problems))
    out = sender.deliver(con, r, by=wf.require_human(by, "send"))
    if out["status"] == "sent":
        wf.rfq_mark_sent(con, rfq_id, by, out["mode"], out["to"], sent_on, out["note"], message_id=out.get("message_id"))
    out.update(rfq_id=rfq_id, rfq_number=r["rfq_number"], rfq_status=wf.get_rfq(con, rfq_id)["status"])
    return out


def mark_sent(con, rfq_id, by, note="submitted manually on the supplier website / by phone", sent_on=None):
    """A person sent it outside the agent (web form, phone), or checked the Sent folder after an unfinished send."""
    r = wf.get_rfq(con, rfq_id)
    if not wf.rfq_hash_unchanged(r):
        wf.rfq_send_gate(con, rfq_id, by)            # voids the approval and raises
    mode = "smtp" if r["send_started_at_utc"] else "manual"
    wf.rfq_mark_sent(con, rfq_id, by, mode, r["recipient"], sent_on, note, message_id=r["message_id"])


def redo(con, rfq_id, by, recipient=None, channel=None, today=None, reply_days=3) -> int:
    """Bounced / no-response RFQ -> a NEW RFQ with the same lines (optionally a corrected address), pending approval.
    The old one is never re-sent."""
    by = wf.require_human(by, "redo an RFQ")
    r = wf.get_rfq(con, rfq_id)
    if r["status"] not in ("bounced", "no_response"):
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; only a bounced or unanswered RFQ is redone")
    items = [dict(material=l["material"], stock_item_id=l["stock_item_id"], unit=l["unit"], qty=l["qty_base_units"],
                  needed_by=l["needed_by"], pr_line_id=l["purchase_request_line_id"])
             for l in con.execute("SELECT * FROM ext_rfq_lines WHERE rfq_id=?", (rfq_id,))]
    contact = dict(channel=channel or r["channel"], recipient=recipient or r["recipient"], language=r["language"])
    if contact["channel"] == "email" and not EMAIL.match(contact["recipient"] or ""):
        raise InvalidInput(f"not an email address: {contact['recipient']}")
    new = _insert(con, r["environment_id"], r["supplier_id"], r["purchase_request_id"], items, by, contact,
                  r["purpose"] if r["purpose"] != "reminder" else "replenishment", reply_days,
                  today or date.today().isoformat(), None, submit=False)
    wf.rfq_submit(con, new, by, f"redo of {r['rfq_number']} ({r['status']}"
                                + (f": {r['bounce_reason']}" if r["bounce_reason"] else "") + "); needs approval")
    if r["status"] == "bounced":
        with tx(con):
            wf._rfq_move(con, r, "cancelled", by, f"replaced by a new RFQ #{new}")
    return new


def cancel_rfq(con, rfq_id, by, reason="cancelled"):
    wf.rfq_cancel(con, rfq_id, by, reason)


def set_status(con, rfq_id, status, by, reason):      # v2 helper; now goes through the state machine
    r = wf.get_rfq(con, rfq_id)
    with tx(con):
        wf._rfq_move(con, r, status, by, reason)


# ------------------------------------------------------------------ follow-up
def followups(con, env_id, today: str, days: int, actor: str, contacts: dict) -> list[dict]:
    """Sent RFQs with no reply after `days`: mark no_response and draft ONE reminder (pending approval)."""
    out = []
    for r in con.execute("SELECT * FROM ext_rfqs WHERE environment_id=? AND status='sent' AND sent_at_utc IS NOT NULL",
                         (env_id,)).fetchall():
        waited = (date.fromisoformat(today) - date.fromisoformat(r["sent_at_utc"][:10])).days
        if waited <= days:
            continue
        if con.execute("SELECT 1 FROM ext_quotes WHERE rfq_id=?", (r["rfq_id"],)).fetchone():
            continue
        wf.rfq_mark_no_response(con, r["rfq_id"], actor, f"no reply {waited} days after sending (limit {days})")
        rem = con.execute("SELECT rfq_id FROM ext_rfqs WHERE reminder_of=? AND status!='cancelled'",
                          (r["rfq_id"],)).fetchone()
        rid = rem[0] if rem else None
        if rid is None:
            items = [dict(material=l["material"], stock_item_id=l["stock_item_id"], unit=l["unit"],
                          qty=l["qty_base_units"], needed_by=l["needed_by"], pr_line_id=l["purchase_request_line_id"])
                     for l in con.execute("SELECT * FROM ext_rfq_lines WHERE rfq_id=?", (r["rfq_id"],))]
            contact = dict(channel=r["channel"], recipient=r["recipient"], language=r["language"])
            rid = _insert(con, env_id, r["supplier_id"], r["purchase_request_id"], items, actor, contact, "reminder",
                          days, today, None, reminder_of=r["rfq_id"], original_number=r["rfq_number"])
        out.append(dict(rfq_id=r["rfq_id"], rfq_number=r["rfq_number"], supplier_id=r["supplier_id"],
                        days_waited=waited, reminder_rfq_id=rid))
    return out


def overdue_replies(con, env_id, today: str) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT rfq_number, supplier_id, reply_due_date FROM ext_rfqs WHERE environment_id=? AND status='sent' "
        "AND reply_due_date < ?", (env_id, today))]
