"""Reading the procurement mailbox: what each email is, which RFQ it answers, and what happens next.

For every email (IMAP, or .eml files in inbox/ for demos and tests), handled once (by Message-ID):
  1. kind     bounce (delivery failure) | auto_reply (out of office) | reply
  2. match    In-Reply-To / References = the Message-ID we stored when the RFQ was sent; then the RFQ number in
              the SUBJECT. A bounce is matched by our Message-ID or RFQ number inside the returned message.
              Purchase-order updates ([PO-...]) go to tracking as before.
  3. sender   a reply must come from the RFQ's address, or the same company domain (not gmail/yahoo/...).
  4. outcome
       bounce      RFQ -> bounced, CRITICAL alert, never re-sent (a resend is a NEW RFQ: rfq.redo + approval)
       auto_reply  logged, RFQ unchanged
       reply       quotes.ingest -> a DRAFT quote (never used before a person confirms it).
                   All lines priced, units clear, read by the rule parser -> RFQ quote_received;
                   otherwise (missing lines, unit problem, AI-read, nothing found) -> replied_needs_review.
                   "Quote received" alert either way.
     Anything that cannot be matched with certainty (no RFQ, unknown sender, RFQ already closed) goes to the
     "needs a person" list (ext_inbox_messages.needs_person = 1). Never guessed. A person assigns it to an RFQ
     (assign) or dismisses it.
"""
from __future__ import annotations
import re

import quotes
import scraper
import tracking
import workflow as wf
from db import now_utc, tx

RFQ_TAG = re.compile(r"\bRFQ-\d+-\d{5}\b")
PO_TAG = re.compile(r"\bPO-\d+-\d{5}\b")
MSGID = re.compile(r"<[^<>\s]+@[^<>\s]+>")
BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster|mail delivery (?:sub)?system", re.I)
BOUNCE_SUBJ = re.compile(r"undeliver|delivery status notification|delivery (?:has )?fail|returned mail|failure notice|"
                         r"could not be delivered|mail delivery failed|لم يتم تسليم|تعذر تسليم|فشل التسليم", re.I)
AUTO_SUBJ = re.compile(r"^\s*(?:automatic reply|auto(?:matic)?[- ]?(?:reply|response)|out of (?:the )?office|auto:|"
                       r"رد تلقائي|خارج المكتب)", re.I)
BOUNCE_REASON = re.compile(r"(?:^|\s)((?:5\d\d|4\d\d)[ -]?\d?\.?\d*\.?\d*[^\n]{0,160})", re.M)
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "msn.com",
             "icloud.com", "aol.com", "yandex.com", "proton.me", "protonmail.com", "mail.com", "gmx.com"}


def classify(m: dict) -> str:
    if m.get("report") or BOUNCE_FROM.search(m.get("sender", "")) or BOUNCE_SUBJ.search(m.get("subject", "")):
        return "bounce"
    if m.get("auto_submitted", "") not in ("", "no") or m.get("auto_reply") or AUTO_SUBJ.search(m.get("subject", "")):
        return "auto_reply"
    return "reply"


def _by_message_id(con, ids: list[str]):
    for i in ids:
        r = con.execute("SELECT * FROM ext_rfqs WHERE message_id=?", (i,)).fetchone()
        if r:
            return r
    return None


def match(con, m: dict, kind: str):
    """(rfq row or None, matched_by)."""
    r = _by_message_id(con, MSGID.findall(m.get("in_reply_to", "")))
    if r:
        return r, "in_reply_to"
    r = _by_message_id(con, MSGID.findall(m.get("references", "")))
    if r:
        return r, "references"
    if kind == "bounce":                                 # the returned message carries our Message-ID / RFQ number
        r = _by_message_id(con, MSGID.findall(m.get("text", "")))
        if r:
            return r, "returned_message_id"
        t = RFQ_TAG.search(m.get("subject", "") + "\n" + m.get("text", ""))
        if t:
            r = con.execute("SELECT * FROM ext_rfqs WHERE rfq_number=?", (t.group(0),)).fetchone()
            return r, "returned_rfq_number" if r else None
        return None, None
    t = RFQ_TAG.search(m.get("subject", ""))
    if t:
        r = con.execute("SELECT * FROM ext_rfqs WHERE rfq_number=?", (t.group(0),)).fetchone()
        if r:
            return r, "subject"
    return None, None


def sender_ok(r, address: str) -> bool:
    """The reply comes from the RFQ's address (or the test address it went to), or the same company domain."""
    a = (address or "").lower()
    if not a:
        return False
    known = {(r["recipient"] or "").lower(), (r["sent_to"] or "").lower()} - {""}
    if a in known:
        return True
    dom = a.split("@")[-1]
    return dom not in FREE_MAIL and any(k.split("@")[-1] == dom for k in known if "@" in k)


def bounce_reason(m: dict) -> str:
    hit = BOUNCE_REASON.search(m.get("text", ""))
    return (hit.group(1).strip() if hit else m.get("subject", "delivery failed"))[:300]


def _record(con, env_id, m, kind, rfq_id, matched_by, outcome, needs_person) -> int:
    with tx(con):
        cur = con.execute(
            "INSERT INTO ext_inbox_messages(environment_id,message_key,received_at_utc,sender,subject,in_reply_to,"
            "references_hdr,body_text,kind,rfq_id,matched_by,outcome,needs_person,created_at_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (env_id, m["key"], m["date"], m.get("sender"), m.get("subject"), m.get("in_reply_to"), m.get("references"),
             m.get("text", "")[:100_000], kind, rfq_id, matched_by, outcome, int(needs_person), now_utc()))
        con.execute("INSERT OR IGNORE INTO ext_inbox_seen(message_key,handled_as,seen_at_utc) VALUES (?,?,?)",
                    (m["key"], outcome[:200], now_utc()))
    return cur.lastrowid


def seen(con, key: str) -> bool:
    return bool(con.execute("SELECT 1 FROM ext_inbox_seen WHERE message_key=? UNION ALL "
                            "SELECT 1 FROM ext_inbox_messages WHERE message_key=?", (key, key)).fetchone())


def ingest_reply(con, r, text, source, received, actor, llm, notifier=None, inbox_id=None) -> tuple[str, dict]:
    res = quotes.ingest(con, r["rfq_id"], text, source, received, actor=actor, llm=llm, inbox_id=inbox_id)
    status = wf.get_rfq(con, r["rfq_id"])["status"]
    if notifier is not None:
        notifier.quote(r["rfq_number"], r["supplier_id"], res["lines"], res.get("flags"))
    if res["declined"]:
        return f"{r['rfq_number']}: supplier DECLINED", res
    flags = f"; CHECK: {'; '.join(res['flags'])}" if res.get("flags") else ""
    return (f"draft quote {res['quote_id']} for {r['rfq_number']} ({res['lines']}/{res['of']} lines, {res['method']}, "
            f"confidence {res['confidence']}) -> RFQ {status}{flags}"), res


def _po_update(ag, m, tag) -> str:
    row = ag.con.execute("SELECT purchase_order_id, supplier_id FROM purchase_orders WHERE po_number=?", (tag,)).fetchone()
    if not row:
        return ""
    lines = []
    for r in ag.con.execute("SELECT purchase_order_line_id, material_reference, base_unit_snapshot "
                            "FROM purchase_order_lines WHERE purchase_order_id=?", (row[0],)).fetchall():
        mat = r[1].removeprefix("MAT:")
        s_name, s_code = scraper.supplier_name_for(ag.con, row[1], mat)
        lines.append(dict(purchase_order_line_id=r[0], material=mat, unit=r[2], supplier_name=s_name,
                          supplier_code=s_code))
    st = tracking.parse_status_email(m["text"], lines)
    if not st["status"]:
        return f"{tag}: no status recognised, left for a person"
    tracking.record(ag.con, row[0], st["status"], "supplier_email", at=m["date"], source=f"email:{m['sender']}",
                    carrier=st["carrier"], tracking_number=st["tracking_number"], eta=st["eta"],
                    shipped=st["shipped"], note=m["subject"][:200])
    return f"{tag} -> {st['status']}"


def handle(ag, m: dict, notifier, llm=None) -> str:
    con, env_id = ag.con, ag.env_id
    kind = classify(m)
    own = (ag.cfg.messaging.get("from_address") or "").lower()
    if own and m.get("sender_address") == own:
        _record(con, env_id, m, "other", None, None, "our own message, ignored", False)
        return "our own message, ignored"
    r, how = match(con, m, kind)

    if kind == "bounce":
        if r is None:
            _record(con, env_id, m, kind, None, None, "delivery failure for an unknown message", True)
            return "bounce NOT matched to an RFQ: needs a person"
        reason = bounce_reason(m)
        if r["status"] in ("sent", "no_response"):
            wf.rfq_mark_bounced(con, r["rfq_id"], ag.cfg.agent_actor, reason)
            notifier.notify("rfq", f"rfq_bounced:{r['rfq_number']}", "critical",
                            f"Delivery FAILED: {r['rfq_number']} to {r['sent_to'] or r['recipient']}",
                            f"Reason: {reason}\nThe RFQ is marked bounced and will NOT be re-sent automatically. "
                            f"Check the address; a resend is a new RFQ that needs a new approval (rfq-redo).")
            out = f"{r['rfq_number']}: BOUNCED ({reason[:80]})"
        else:
            out = f"{r['rfq_number']}: delivery failure noted (RFQ already {r['status']})"
        _record(con, env_id, m, kind, r["rfq_id"], how, out, r["status"] not in ("sent", "no_response"))
        return out

    if kind == "auto_reply":
        out = f"auto-reply ignored{' (' + r['rfq_number'] + ' stays ' + r['status'] + ')' if r else ''}"
        _record(con, env_id, m, kind, r["rfq_id"] if r else None, how, out, False)
        return out

    if r is None:                                       # not an RFQ reply: maybe a purchase-order update
        p = PO_TAG.search(m["subject"] + "\n" + m["text"])
        if p:
            out = _po_update(ag, m, p.group(0))
            if out:
                _record(con, env_id, m, "po_update", None, "po_number", out, "left for a person" in out)
                return out
        tag = RFQ_TAG.search(m["text"])
        out = ("mentions " + tag.group(0) + " only in the text, not in the subject or headers: needs a person"
               if tag else "not matched to any RFQ: needs a person")
        _record(con, env_id, m, kind, None, None, out, True)
        return out
    if not sender_ok(r, m.get("sender_address", "")):
        out = (f"reply about {r['rfq_number']} from an UNEXPECTED sender {m.get('sender_address') or '?'} "
               f"(RFQ went to {r['sent_to'] or r['recipient']}): needs a person")
        _record(con, env_id, m, kind, r["rfq_id"], how, out, True)
        return out
    if r["status"] not in ("sent", "no_response", "quote_received", "replied_needs_review"):
        out = f"reply to {r['rfq_number']} which is {r['status']}: needs a person"
        _record(con, env_id, m, kind, r["rfq_id"], how, out, True)
        return out
    iid = _record(con, env_id, m, kind, r["rfq_id"], how, "reading the reply", False)
    out, _ = ingest_reply(con, r, m["text"], f"email:{m.get('sender_address') or m.get('sender')}", m["date"],
                          ag.cfg.agent_actor, llm, notifier, inbox_id=iid)
    with tx(con):
        con.execute("UPDATE ext_inbox_messages SET outcome=? WHERE inbox_id=?", (out, iid))
    return out


def poll(ag, mailer, notifier, llm=None) -> list[str]:
    log = []
    for m in mailer.fetch(seen=lambda k: seen(ag.con, k)):
        if seen(ag.con, m["key"]):
            continue
        try:
            out = handle(ag, m, notifier, llm)
        except wf.WorkflowError as e:                    # a rule refused: keep the email for a person
            out = f"refused ({e}): needs a person"
            if seen(ag.con, m["key"]):
                with tx(ag.con):
                    ag.con.execute("UPDATE ext_inbox_messages SET outcome=?, needs_person=1 WHERE message_key=?",
                                   (out[:500], m["key"]))
            else:
                _record(ag.con, ag.env_id, m, classify(m), None, None, out, True)
        log.append(f"{m['subject'][:60]!r}: {out}")
    return log


# ------------------------------------------------------------------ the "needs a person" list
def unmatched(con, env_id) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT inbox_id, received_at_utc, sender, subject, kind, rfq_id, matched_by, outcome, substr(body_text,1,500) "
        "preview FROM ext_inbox_messages WHERE environment_id=? AND needs_person=1 AND resolved_by IS NULL "
        "ORDER BY inbox_id", (env_id,))]


def _open_item(con, inbox_id):
    m = con.execute("SELECT * FROM ext_inbox_messages WHERE inbox_id=?", (inbox_id,)).fetchone()
    if m is None:
        raise wf.NotFound("inbox message not found")
    if not m["needs_person"] or m["resolved_by"]:
        raise wf.WorkflowError("this message does not need a person (or was already resolved)")
    return m


def assign(con, inbox_id, rfq_id, by, actor, llm=None, notifier=None) -> dict:
    """A person says: this email is the reply to that RFQ. The text is read into a DRAFT quote."""
    by = wf.require_human(by, "assign a reply")
    m = _open_item(con, inbox_id)
    r = wf.get_rfq(con, rfq_id)
    if r["status"] not in ("sent", "no_response", "quote_received", "replied_needs_review"):
        raise wf.WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; a reply can only be added after it was sent")
    out, res = ingest_reply(con, r, m["body_text"], f"email:{m['sender']} (assigned by {by})", m["received_at_utc"],
                            actor, llm, notifier, inbox_id=inbox_id)
    with tx(con):
        con.execute("UPDATE ext_inbox_messages SET rfq_id=?, matched_by='person', resolved_by=?, resolved_at_utc=?, "
                    "resolution=? WHERE inbox_id=?", (rfq_id, by, now_utc(), out[:500], inbox_id))
    return dict(res, detail=out)


def dismiss(con, inbox_id, by, note="not a supplier reply"):
    by = wf.require_human(by, "dismiss a message")
    _open_item(con, inbox_id)
    with tx(con):
        con.execute("UPDATE ext_inbox_messages SET resolved_by=?, resolved_at_utc=?, resolution=? WHERE inbox_id=?",
                    (by, now_utc(), f"dismissed: {note}"[:500], inbox_id))
