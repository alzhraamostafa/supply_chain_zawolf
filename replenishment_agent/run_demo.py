"""One-command demo of the whole flow on a TEMPORARY COPY of the database (the original is never modified).

  alert -> RFQ draft (en + ar) -> approval -> REAL-MODE send through a MOCK SMTP server -> supplier reply email in
        inbox/ -> draft quote -> a person confirms -> PO -> shipped -> late alert -> partial receipt -> full receipt
        -> measured lead time fed back into planning
  Nothing leaves the machine: the "SMTP server" is an object in this script.

  python run_demo.py --db smart_supply_chain_simulation_v5_recovered_review1.db
  python run_demo.py --db <file>.db --keep work.db      # also keep the working copy to inspect
"""
import argparse, hashlib, os, shutil, sys, tempfile
from datetime import date, timedelta

if hasattr(sys.stdout, "reconfigure"):  # Windows consoles default to cp1252; Arabic text needs UTF-8
    sys.stdout.reconfigure(encoding="utf-8")

import json

import ops
import quotes
import rfq
import tracking
import workflow as wf
from agent import ReplenishmentAgent, format_report
from config import Config, _load_opt
from mailer import Mailer
from email.message import EmailMessage
from email.utils import format_datetime
from datetime import datetime, timezone

from notify import Notifier
from sender import RFQSender

BUYER, MANAGER, FINANCE, WAREHOUSE = "sara_buyer", "omar_procurement_manager", "fatma_finance", "wael_warehouse"


def step(n, text):
    print(f"\n{'=' * 78}\nSTEP {n}: {text}\n{'=' * 78}")


def refused(fn, *a, **k):
    try:
        fn(*a, **k)
    except wf.WorkflowError as e:
        print(f"  REFUSED ({type(e).__name__}): {e}")
        return
    raise SystemExit("a rule did NOT refuse; stopping the demo")


class MockSMTP:
    """Plays the company mail server: accepts the login and the message, keeps it, sends nothing anywhere."""
    received = []

    def __init__(self, host, port):
        print(f"  [mock SMTP {host}:{port}] connection opened")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, pw):
        print(f"  [mock SMTP] login as {user} (password read from the environment, never printed)")

    def send_message(self, m):
        MockSMTP.received.append(m)
        print(f"  [mock SMTP] accepted: To {m['To']} | Subject {m['Subject']} | Message-ID {m['Message-ID']}")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def qty(q, unit):
    return f"{q / 1000:,.1f} kg" if unit == "g" else f"{q:,} pcs"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, help="original database (it is never modified)")
    ap.add_argument("--keep", help="save the working copy here instead of deleting it")
    a = ap.parse_args()
    original_hash = sha256(a.db)
    tmp = tempfile.mkdtemp()
    work = os.path.join(tmp, "work.db")
    shutil.copy(a.db, work)
    messaging = dict(_load_opt("messaging.json"), mode="dry_run", send_mode="simulated",
                     outbox_dir=os.path.join(tmp, "outbox"), inbox_dir=os.path.join(tmp, "inbox"))
    ag = ReplenishmentAgent(Config(db_path=work, messaging=messaging))
    d0 = date.fromisoformat(ag.as_of)
    day = lambda n: (d0 + timedelta(days=n)).isoformat()
    mailer = Mailer(messaging)
    sender = RFQSender(messaging, mailer)
    print(f"Data as of {ag.as_of}. RFQ send mode: {sender.mode} for most RFQs, one real-mode send through a MOCK "
          "SMTP server (nothing leaves the machine).")

    step(1, "Before any stock exists, the agent must NOT order (stock is unknown, not zero)")
    r0 = ag.run()
    print(f"alerts: {len(r0['alerts'])}   materials with unknown stock: {len(r0['unknown_stock'])}")

    step(2, "Give the sandbox warehouse a demo starting stock (invented data)")
    _, n = ag.seed_demo_stock()
    print(f"demo stock created for {n} materials")

    step(3, "ALERT: what to order and why; the agent drafts a purchase request")
    res = ag.run()
    print(format_report(res))
    pr_id = res["purchase_request_id"]
    top = res["alerts"][0]

    step(4, "RFQ DRAFTS: one per supplier, English and Arabic, waiting for approval (no price in the text)")
    ids = rfq.create_rfqs(ag.con, pr_id, ag.cfg.agent_actor, ag.cfg.contacts, ag.cfg.aliases, env_id=ag.env_id,
                          today=ag.today, max_suppliers=1)
    rid = next(i for i in ids if any(l["material"] == top.material for l in quotes.rfq_lines(ag.con, i)))
    r = wf.get_rfq(ag.con, rid)
    print(f"{len(ids)} RFQs created. Showing {r['rfq_number']} to {r['supplier_id']} ({r['status']}):")
    print("--- English ---\n" + r["body_en"][:520] + " ...")
    print("--- Arabic (shown right-to-left on the website) ---\n" + r["body_ar"][:420] + " ...")

    step(5, "RULES: nothing is sent before a person approves; the agent cannot approve")
    refused(rfq.send_rfq, ag.con, rid, BUYER, sender)
    refused(rfq.approve_rfq, ag.con, rid, ag.cfg.agent_actor)

    step(6, "APPROVAL, edit after approval voids it, re-approval, REAL-MODE send (mock SMTP), second send refused")
    supplier_email = "quotes@supplier-demo.invalid"
    rfq.add_contact(ag.con, ag.env_id, r["supplier_id"], "email", supplier_email, r["language"], MANAGER)
    print(f"  {MANAGER} checked the supplier's email by phone and recorded it as VERIFIED: {supplier_email}")
    rfq.approve_rfq(ag.con, rid, MANAGER)
    print(f"  approved by {MANAGER}")
    st = rfq.edit_rfq(ag.con, rid, BUYER, {"channel": "email", "recipient": supplier_email})
    print(f"  {BUYER} changed the recipient to the verified email -> status {st} (approval void)")
    refused(rfq.send_rfq, ag.con, rid, BUYER, sender)
    refused(rfq.approve_rfq, ag.con, rid, BUYER)                       # the editor cannot approve their own edit
    rfq.approve_rfq(ag.con, rid, MANAGER)
    os.environ.setdefault("DEMO_SMTP_PASSWORD", "demo-only")
    smtp_cfg = dict(messaging, send_mode="smtp", from_address="procurement@factory-demo.invalid",
                    reply_to="procurement@factory-demo.invalid", recipient_allowlist=["@supplier-demo.invalid"],
                    allow_send_in_sandbox=True, send_pause_seconds=0,
                    smtp=dict(host="smtp.factory-demo.invalid", port=587, user="procurement@factory-demo.invalid",
                              password_env="DEMO_SMTP_PASSWORD", starttls=True))
    real = RFQSender(smtp_cfg, mailer, smtp_factory=MockSMTP, contacts=ag.cfg.contacts, environment=ag.cfg.environment)
    print("  kill switch ON (send_enabled false):")
    refused(rfq.send_rfq, ag.con, rid, BUYER, RFQSender(dict(smtp_cfg, send_enabled=False), mailer,
                                                        smtp_factory=MockSMTP, environment=ag.cfg.environment))
    out = rfq.send_rfq(ag.con, rid, BUYER, real, sent_on=day(0))
    sent_msg = MockSMTP.received[-1]
    print(f"  sent: mode={out['mode']}  {out['note']}. One email, Arabic and English, Reply-To {sent_msg['Reply-To']}")
    refused(rfq.send_rfq, ag.con, rid, BUYER, real)
    for i in ids:                                                     # the other RFQs, same steps, quietly
        if i != rid:
            rfq.approve_rfq(ag.con, i, MANAGER)
            rfq.send_rfq(ag.con, i, BUYER, sender, sent_on=day(0))

    step(7, "NEEDS SOURCING: a material with no purchase history; a person picks suppliers")
    before = ag.run(persist=False)["no_supplier"]
    mat = before[0]
    a_ = next(x for x in ag.analyze()[0] if x.material == mat)
    cands = rfq.category_suppliers(ag.con, a_.kind)[:2]
    sids = rfq.create_sourcing_rfqs(ag.con, ag.env_id, [dict(material=mat, kind=a_.kind, unit=a_.unit,
                                    qty=int(a_.mu_week * 4) or 1000, needed_by=day(21))], cands,
                                    ag.cfg.agent_actor, ag.cfg.contacts, today=ag.today)
    print(f"  {mat}: sourcing RFQs {sids} to {cands}")
    rfq.approve_rfq(ag.con, sids[0], MANAGER)
    rfq.send_rfq(ag.con, sids[0], BUYER, sender, sent_on=day(0))
    ag.today = day(2)                                                 # the business clock moves on: replies arrive
    print(f"  ... two days later ({ag.today}) the supplier replies by phone")
    per = "kg" if a_.unit == "g" else "piece"
    quotes.enter_quote(ag.con, sids[0], BUYER, [dict(material=mat, price_egp=120.0, per=per, moq=50,
                                                     lead_time_days=9, valid_until=day(30))], received_on=day(2),
                       source_note="phone call")
    after = ag.run(persist=False)["no_supplier"]
    print(f"  quote entered: {mat} needs sourcing before: {mat in before}, after: {mat in after} "
          f"({len(before)} -> {len(after)} materials need sourcing)")

    step(8, "SUPPLIER REPLIES BY EMAIL: the agent reads the inbox, matches the reply, makes a DRAFT quote; "
            "a person confirms")
    lines = quotes.rfq_lines(ag.con, rid)
    bad = lines[0]
    refused(quotes.enter_quote, ag.con, rid, BUYER, [dict(rfq_line_id=bad["rfq_line_id"], price_egp=10,
                                                          per="piece" if bad["unit"] == "g" else "kg")])
    reply = EmailMessage()                                           # the supplier answers our email (no RFQ number
    reply["From"], reply["To"] = supplier_email, "procurement@factory-demo.invalid"   # in the subject: matched by
    reply["Subject"], reply["Message-ID"] = "Re: our prices", "<reply-1@supplier-demo.invalid>"   # In-Reply-To)
    reply["In-Reply-To"] = reply["References"] = sent_msg["Message-ID"]
    reply["Date"] = format_datetime(datetime.fromisoformat(day(2) + "T10:00:00").replace(tzinfo=timezone.utc))
    reply.set_content("Dear team,\nOur offer:\n" + "\n".join(
        f"{l['material']} | EGP {88.0 if l['unit'] == 'g' else 1.15} per {'kg' if l['unit'] == 'g' else 'piece'} | "
        f"MOQ 10 {'kg' if l['unit'] == 'g' else 'pcs'} | 6 days | valid {day(30)}" for l in lines) + "\nRegards")
    os.makedirs(messaging["inbox_dir"], exist_ok=True)
    with open(os.path.join(messaging["inbox_dir"], "reply-1.eml"), "wb") as f:
        f.write(bytes(reply))
    notifier = Notifier(ag.con, mailer, messaging)
    for line in ops.poll_inbox(ag, mailer, notifier):
        print("  inbox:", line)
    q = ag.con.execute("SELECT quote_id, status, confidence FROM ext_quotes WHERE rfq_id=? ORDER BY quote_id DESC",
                       (rid,)).fetchone()
    qid = q["quote_id"]
    print(f"  quote {qid}: status {q['status']} (draft), confidence {q['confidence']}; offers usable for a PO now: "
          f"{len(quotes.offers(ag.con, pr_id))}")
    refused(quotes.decide, ag.con, qid, ag.cfg.agent_actor)          # the agent cannot confirm its own reading
    quotes.decide(ag.con, qid, BUYER)
    print(f"  {BUYER} checked the reply and CONFIRMED quote {qid}; offers usable for a PO now: "
          f"{len(quotes.offers(ag.con, pr_id))}")
    for d in quotes.compare_material(ag.con, ag.env_id, top.material, ag.today):
        print(f"  {d['material']}: {d['supplier_id']} EGP {d['price_egp_per_unit']:,.2f} per {d['price_unit']}, "
              f"lead {d['lead_days']} d, valid until {d['valid_until']}, age {d['age_days']} d")
    print(f"  RFQ status now: {wf.get_rfq(ag.con, rid)['status']}")

    step(9, "PURCHASE ORDER from the best confirmed quote: request approved, PO approved by a second person, sent")
    ag.approve_request(pr_id, by=MANAGER)
    pos = ag.make_purchase_orders(pr_id)
    po = next(p for p in pos if ag.con.execute("SELECT 1 FROM ext_po_quote_links WHERE purchase_order_id=?", (p,)).fetchone())
    for p in pos:
        wf.approve_purchase_order(ag.con, p, FINANCE)
        ag.send_purchase_order(p, BUYER, mailer, at=day(2))
    po_no = ag.con.execute("SELECT po_number FROM purchase_orders WHERE purchase_order_id=?", (po,)).fetchone()[0]
    print(f"  {len(pos)} POs sent (dry run). Following {po_no}.")

    step(10, "SUPPLIER CONFIRMS, then SHIPS with a later ETA; on day 12 the order is LATE")
    ag.today = day(12)
    tracking.record(ag.con, po, "confirmed_by_supplier", BUYER, at=day(3), eta=day(8), note="confirmed by phone")
    tracking.record(ag.con, po, "shipped", BUYER, at=day(9), eta=day(11), carrier="Aramex", tracking_number="AWB-5512")
    for d in ag.delivery_alerts(day(12)):
        if d["po_id"] == po:
            print(f"  [{d['severity'].upper()} {d['kind']}] {d['message']}")

    step(11, "PARTIAL RECEIPT: stock rises by exactly what arrived, the PO stays open for the rest")
    line = tracking.line_status(ag.con, po)[0]
    before_stock = wf.stock_on_hand(ag.con, ag.env_id, line["stock_item_id"], ag.loc_id)
    half = line["ordered_qty"] // 2
    wf.receive_purchase_order(ag.con, po, ag.loc_id, WAREHOUSE, accepted={line["po_line_id"]: half}, received_on=day(12))
    after_stock = wf.stock_on_hand(ag.con, ag.env_id, line["stock_item_id"], ag.loc_id)
    st = ag.con.execute("SELECT status FROM purchase_orders WHERE purchase_order_id=?", (po,)).fetchone()[0]
    print(f"  {line['material']}: +{qty(after_stock - before_stock, line['unit'])} (received {qty(half, line['unit'])}); "
          f"PO status {st}")

    step(12, "FULL RECEIPT: PO closed; the measured lead time goes back into planning")
    ag.today = day(14)
    src_before = ag._context()["src"].loc[line["material"]]
    wf.receive_purchase_order(ag.con, po, ag.loc_id, WAREHOUSE, received_on=day(14))
    st = ag.con.execute("SELECT status FROM purchase_orders WHERE purchase_order_id=?", (po,)).fetchone()[0]
    src_after = ag._context()["src"].loc[line["material"]]
    lt = ag.con.execute("SELECT material, sent_date, receipt_date, lead_days FROM ext_actual_lead_times "
                        "WHERE purchase_order_id=?", (po,)).fetchall()
    print(f"  PO status {st}. Measured: " + ", ".join(f"{r[0]} {r[1]} -> {r[2]} = {r[3]} days" for r in lt))
    print(f"  {line['material']} lead time used by planning: {src_before['lead_mean']:.1f} d (sd {src_before['lead_sd']:.1f})"
          f" -> {src_after['lead_mean']:.1f} d (sd {src_after['lead_sd']:.1f}) [{src_after['lead_source']}]")

    if a.keep:
        ag.con.close()
        shutil.copy(work, a.keep)
        print(f"\nworking copy saved to {a.keep}")
    ag.con.close()
    shutil.rmtree(tmp, ignore_errors=True)
    same = sha256(a.db) == original_hash
    print(f"\nOriginal database unchanged: {same} (sha256 {original_hash[:16]}...)")
    if not same:
        raise SystemExit("the original database changed")


if __name__ == "__main__":
    main()
