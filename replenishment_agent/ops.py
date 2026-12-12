"""New agent commands: supplier catalog scraping, RFQs, quotes, inbox, delivery tracking, alerts, watch loop.

Registered into agent.py's command line; see README.md for the full list.
"""
from __future__ import annotations
import re
from datetime import date

import companies as co
import quotes
import rfq
import scraper
import tracking
from db import now_utc, tx
import workflow as wf
from mailer import Mailer
from notify import Notifier
from sender import RFQSender

DOC_KINDS = ("quote", "price_list", "spec", "coa", "msds", "contract", "other")

from replies import PO_TAG, RFQ_TAG          # kept here for old callers


def services(ag):
    mailer = Mailer(ag.cfg.messaging)
    return mailer, Notifier(ag.con, mailer, ag.cfg.messaging)


def rfq_sender(ag, mailer=None):
    return RFQSender(ag.cfg.messaging, mailer or Mailer(ag.cfg.messaging), contacts=ag.cfg.contacts,
                     environment=ag.cfg.environment)


def materials(ag):
    return sorted(ag._context()["kinds"])


# ------------------------------------------------------------------ inbox: replies to RFQs and POs
def poll_inbox(ag, mailer, notifier, llm=None) -> list[str]:
    """Read new mail: bounces, auto-replies, RFQ replies (draft quotes), PO updates. See replies.py."""
    import replies
    return replies.poll(ag, mailer, notifier, llm)


def watch(ag, today=None, scrape=False) -> dict:
    """One cycle. Schedule it (Windows Task Scheduler / cron) e.g. every hour:
    restock alerts -> new purchase request; read the inbox; chase late / unconfirmed deliveries and RFQ replies."""
    from agent import format_report
    mailer, notifier = services(ag)
    today = today or date.today().isoformat()
    out = {}
    if scrape:
        out["scrape"] = {s: scraper.scrape_supplier(ag.con, s, cfg, materials(ag))
                         for s, cfg in ag.cfg.sites.items() if cfg.get("start_urls")}
    res = ag.run()
    out["report"] = format_report(res)
    out["restock_alerts_sent"] = notifier.restock(res)
    out["inbox"] = poll_inbox(ag, mailer, notifier)
    exc = tracking.exceptions(ag.con, ag.env_id, today, ag.cfg.messaging.get("ack_expected_days", 2))
    out["delivery_alerts_sent"] = notifier.late(exc)
    late_rfq = rfq.followups(ag.con, ag.env_id, today, ag.cfg.policy.get("rfq_followup_days", 5),
                             ag.cfg.agent_actor, ag.cfg.contacts)
    for r in late_rfq:
        notifier.notify("rfq", f"rfq_no_response:{r['rfq_number']}", "warning",
                        f"No reply to {r['rfq_number']} from {r['supplier_id']} after {r['days_waited']} days",
                        f"Marked no_response. Reminder draft RFQ #{r['reminder_rfq_id']} is waiting for approval.")
    risk = ag.delivery_alerts(today)
    for d in risk:
        notifier.notify("delivery", f"delivery_{d['kind']}:{d['po_number']}:{d['material']}", d["severity"],
                        f"{'Supply at risk' if d['kind'] == 'at_risk' else 'Late delivery'}: {d['material']} "
                        f"({d['po_number']})", d["message"])
    out["exceptions"], out["rfq_overdue"], out["delivery_risk"] = exc, late_rfq, risk
    return out


# ------------------------------------------------------------------ command line
def register(sub):
    def add(name, *args):
        s = sub.add_parser(name)
        for a in args:
            flag, kw = a if isinstance(a, tuple) else (a, {})
            s.add_argument(flag, **kw)
        return s
    INT, REQ = dict(type=int, required=True), dict(required=True)
    add("scrape", ("--supplier", {}))
    add("catalog", ("--status", dict(default="candidate")))
    add("catalog-confirm", ("--id", INT), ("--by", REQ))
    add("catalog-reject", ("--id", INT), ("--by", REQ))
    add("contacts-found")
    add("names", ("--supplier", {}), ("--material", {}))
    add("name-add", ("--supplier", REQ), ("--material", REQ), ("--name", REQ), ("--code", {}), ("--by", REQ))
    add("rfq-create", ("--pr", INT))
    add("rfq-submit", ("--rfq", INT), ("--by", REQ))
    add("llm-check")
    add("discover", ("--material", REQ), ("--city", {}), ("--max", dict(type=int, default=15)))
    add("stock-set", ("--material", REQ), ("--qty", dict(type=float, required=True, help="kg for chemicals, pieces for packaging")),
        ("--by", REQ))
    add("stock", ("--all", dict(action="store_true", help="also materials with unknown stock / no supplier")))
    add("company-import", ("--file", REQ), ("--by", REQ))
    add("company-scrape", ("--directory", REQ), ("--url", REQ), ("--by", REQ), ("--category", {}))
    add("companies", ("--material", {}))
    add("rfq-companies", ("--material", dict(nargs="+", required=True)), ("--qty", dict(type=float)),
        ("--needed-by", {}))
    add("rfq-approve-batch", ("--rfq", dict(type=int, nargs="+", required=True)), ("--by", REQ))
    add("rfq-send-batch", ("--rfq", dict(type=int, nargs="+", required=True)), ("--by", REQ))
    add("rfq-cancel", ("--rfq", INT), ("--by", REQ))
    add("rfq-followups", ("--today", {}))
    add("contact-add", ("--supplier", REQ), ("--channel", dict(required=True, choices=["email", "whatsapp", "web_form"])),
        ("--address", REQ), ("--lang", dict(default="ar", choices=["en", "ar"])), ("--by", REQ))
    add("deliveries", ("--today", {}))
    add("receive", ("--po", INT), ("--by", REQ), ("--on", {}),
        ("--line", dict(nargs="*", help="LINE_ID=QTY in base units (g or pcs); default: everything still open")))
    add("rfq-list", ("--pr", dict(type=int)))
    add("rfq-show", ("--rfq", INT))
    for n in ("rfq-approve", "rfq-send", "rfq-mark-sent"):
        add(n, ("--rfq", INT), ("--by", REQ))
    add("quote-ingest", ("--rfq", INT), ("--file", {}), ("--text", {}))
    add("quote-new", ("--rfq", INT), ("--by", REQ))
    add("quote-add-line", ("--quote", INT), ("--line", INT), ("--price", dict(type=float, required=True)),
        ("--per", dict(choices=["kg", "ton", "piece", "1000"], required=True)), ("--moq", dict(type=float)),
        ("--lead", dict(type=int)), ("--valid", {}))
    add("quote-show", ("--quote", INT))
    add("quote-confirm", ("--quote", INT), ("--by", REQ))
    add("quote-reject", ("--quote", INT), ("--by", REQ))
    add("quote-compare", ("--pr", INT))
    add("inbox")
    s = add("track", ("--po", INT), ("--status", dict(required=True, choices=tracking.CHAIN + tracking.SIDE)),
            ("--by", REQ), ("--at", {}), ("--carrier", {}), ("--tracking", {}), ("--eta", {}), ("--note", {}),
            ("--ship", dict(nargs="*", help="LINE_ID=QTY in base units (g or pcs)")))
    s.add_argument("--receive", action="store_true", help="with --status delivered: post the goods receipt")
    add("track-show", ("--po", INT), ("--today", {}))
    add("track-check", ("--today", {}))
    add("scorecard")
    s = add("watch", ("--today", {}))
    s.add_argument("--scrape", action="store_true")
    # v4: sending, replies, forms, documents
    add("mail-check")
    add("send-status")
    add("rfq-send-reset", ("--rfq", INT), ("--by", REQ), ("--note", dict(default="checked the Sent folder: not sent")))
    add("rfq-redo", ("--rfq", INT), ("--by", REQ), ("--recipient", {}), ("--channel", dict(choices=["email", "whatsapp",
                                                                                                    "web_form", "manual"])))
    add("replies-unmatched")
    add("reply-assign", ("--id", INT), ("--rfq", INT), ("--by", REQ))
    add("reply-dismiss", ("--id", INT), ("--by", REQ), ("--note", dict(default="not a supplier reply")))
    add("company-verify", ("--id", REQ), ("--by", REQ))
    add("form-prefill-enable", ("--company", REQ), ("--by", REQ))
    add("form-prefill", ("--rfq", INT), ("--by", REQ))
    add("doc-add", ("--file", REQ), ("--by", REQ), ("--kind", dict(default="other", choices=list(DOC_KINDS))),
        ("--supplier", {}), ("--rfq", dict(type=int)), ("--material", {}),
        ("--as-quote", dict(action="store_true", help="with --rfq: also read it as the supplier's quote (draft)")))
    add("doc-list")
    add("doc-search", ("--q", REQ), ("--k", dict(type=int, default=5)))
    add("doc-ask", ("--q", REQ), ("--k", dict(type=int, default=5)))


def _qty(q, unit):
    return f"{q / 1000:,.1f} kg" if unit == "g" else f"{int(q):,} pcs"


def handle(a, ag) -> bool:
    c, cmd = ag.con, a.cmd
    actor = ag.cfg.agent_actor
    if cmd == "scrape":
        mats = materials(ag)
        for sup, site in ag.cfg.sites.items():
            if (a.supplier and sup != a.supplier) or not site.get("start_urls"):
                continue
            print(sup, scraper.scrape_supplier(c, sup, site, mats))
        if not any(s.get("start_urls") for s in ag.cfg.sites.values()):
            print("No supplier website configured: add start_urls in supplier_sites.json")
    elif cmd == "catalog":
        for r in c.execute("SELECT catalog_item_id,supplier_id,matched_material,match_score,product_name,source_url "
                           "FROM ext_catalog_items WHERE status=? ORDER BY matched_material,match_score DESC", (a.status,)):
            print(f"#{r[0]:<4} {r[1]:10} {r[2]:30} {r[3]:.2f}  {r[4][:50]:50} {r[5][:50]}")
    elif cmd in ("catalog-confirm", "catalog-reject"):
        scraper.decide(c, a.id, cmd == "catalog-confirm", a.by); print("ok")
    elif cmd == "names":
        q = ("SELECT matched_material, supplier_id, product_name, product_code, source_url FROM ext_catalog_items "
             "WHERE status='confirmed'" + (" AND supplier_id=?" if a.supplier else "") +
             (" AND matched_material=?" if a.material else "") + " ORDER BY 1, 2")
        rows = c.execute(q, tuple(v for v in (a.supplier, a.material) if v)).fetchall()
        print(f"{'our material':30} {'supplier':10} {'supplier name':36} {'their code':12} source")
        for r in rows:
            print(f"{r[0]:30} {r[1]:10} {r[2][:36]:36} {(r[3] or '-'):12} {r[4][:40]}")
        if not rows:
            print("no confirmed names yet: scrape + catalog-confirm, or name-add")
    elif cmd == "name-add":
        if a.material not in materials(ag):
            raise SystemExit(f"unknown material {a.material}")
        scraper.add_name(c, a.supplier, a.material, a.name, a.code, a.by); print("ok")
    elif cmd == "contacts-found":
        for r in c.execute("SELECT supplier_id, kind, value, source_url FROM ext_supplier_contacts_found ORDER BY 1,2"):
            print(f"{r[0]:10} {r[1]:6} {r[2]:40} (from {r[3]})")
    elif cmd == "rfq-create":
        ids = rfq.create_rfqs(c, a.pr, actor, ag.cfg.contacts, ag.cfg.aliases,
                              max_suppliers=ag.cfg.policy.get("rfq_max_suppliers_per_material", 3),
                              reply_days=ag.cfg.messaging.get("rfq_reply_days", 3), llm=ag.llm, today=ag.today,
                              env_id=ag.env_id)
        print(f"RFQs pending approval: {ids}  (a person must approve each: rfq-approve --rfq N --by NAME)")
    elif cmd == "llm-check":
        import drafter, llm as llm_mod
        print("AI provider:", llm_mod.describe())
        fn = llm_mod.default()
        if fn is None:
            print("No AI configured: set GEMINI_API_KEY (and optionally GEMINI_MODEL). Templates are used.")
        else:
            try:
                print("answer:", fn("Reply with exactly: OK").strip()[:80])
            except Exception as e:
                print("AI call FAILED (the agent falls back to templates):", e)
            lines = [dict(material="Carbomer_Ultrez_20", qty=1_000_000, unit="g", needed_by="2026-07-10")]
            for lang in ("en", "ar"):
                text, src = drafter.draft_message("Clariant Chemicals Egypt", "RFQ-TEST", lines, lang, rfq=True)
                note = "" if src == "llm" else ": AI text refused or failed, template used"
                print(f"\n--- {lang} letter (source={src}{note}) ---\n{text}")
    elif cmd == "discover":
        import discover
        kinds = ag._context()["kinds"]
        if a.material not in kinds:
            raise SystemExit(f"unknown material {a.material}; see: stock --all")
        import llm
        try:
            res = discover.search(c, ag.env_id, a.material, kinds[a.material], a.city, a.max)
        except llm.LLMError as e:
            msg = str(e)
            hint = ("Google quota used up (HTTP 429). Search with Google grounding has a small or zero free quota "
                    "on some models/keys: wait and retry, try another model (set GEMINI_MODEL=...), or enable "
                    "billing in AI Studio." if "429" in msg else
                    "check GEMINI_API_KEY and the model name; run: agent.py --db ... llm-check")
            raise SystemExit(f"company search FAILED, nothing saved.\n  reason: {msg[:300]}\n  what to do: {hint}")
        path = discover.write_csv(res["rows"], a.material)
        print(f"Gemini found {res['raw_count']} companies; {len(res['rows'])} kept (with a source page).")
        for r in res["rows"]:
            print(f"  {r['name'][:45]:45} {r['phone'] or '-':28} {r['email'] or '-':30} {r['source_url'][:60]}")
        for d in res["dropped"]:
            print("  dropped:", d)
        print(f"\nSaved: {path}")
        print("NEXT: open it in Excel, check each company on its source page, delete wrong rows,")
        print("      write your name in verified_by, save, then:")
        print(f"  agent.py --db ... company-import --file \"{path}\" --by NAME")
    elif cmd == "stock-set":
        old, new, unit = ag.count_stock(a.material, a.qty, a.by)
        print(f"{a.material}: {'UNKNOWN' if old is None else _qty(old, unit)} -> {_qty(new, unit)} (stock count by {a.by})")
    elif cmd == "stock":
        print(f"{'':6} {'material':30} {'on hand':>13} {'cover d':>7} {'lead d':>6} {'reorder pt':>13} {'order qty':>13}  status")
        for r in ag.stock_table():
            if not a.all and r["status"] in ("STOCK_UNKNOWN", "NO_SUPPLIER", "NO_DEMAND"):
                continue
            f = lambda v: "-" if v is None else _qty(v, r["unit"])
            print(f"{r['rag'].upper():6} {r['material'][:30]:30} {f(r['on_hand']):>13} {r['cover_days'] if r['cover_days'] is not None else '-':>7} "
                  f"{r['lead_days'] if r['lead_days'] is not None else '-':>6} {f(r['rop']):>13} {f(r['order_qty'] or None):>13}  "
                  f"{r['status']} {r['severity'] or ''}")
    elif cmd == "company-import":
        print(co.import_csv(c, ag.env_id, open(a.file, encoding="utf-8-sig").read(), a.by))
    elif cmd == "company-scrape":
        print(co.scrape_directory(c, ag.env_id, a.directory, a.url, a.by, category=a.category))
    elif cmd == "companies":
        kinds = ag._context()["kinds"] if a.material else {}
        rows = co.matching(c, ag.env_id, a.material, kinds.get(a.material, "")) if a.material else \
            [dict(r) for r in c.execute("SELECT * FROM ext_companies WHERE environment_id=?", (ag.env_id,))]
        for r in rows:
            print(f"{r['company_id']} {r['name'][:40]:40} {r.get('match', ''):8} email {r['email'] or '-':28} "
                  f"WhatsApp {r['whatsapp'] or '-':14} {r['status']}")
    elif cmd == "rfq-companies":
        from datetime import date as _d, timedelta as _t
        assessments = {x.material: x for x in ag.analyze()[0]}
        ids = []
        for m in a.material:
            x = assessments.get(m)
            if x is None:
                raise SystemExit(f"unknown material {m}")
            q = int(a.qty * (1000 if x.unit == "g" else 1)) if a.qty else \
                int(max(1, x.mu_week * ag.cfg.policy.get("sourcing_rfq_weeks", 4)))
            need = a.needed_by or (_d.fromisoformat(ag.today) + _t(days=ag.cfg.policy.get("sourcing_needed_days", 21))).isoformat()
            who = [d["company_id"] for d in co.matching(c, ag.env_id, m, x.kind)]
            if who:
                ids += rfq.create_sourcing_rfqs(c, ag.env_id, [dict(material=m, kind=x.kind, unit=x.unit, qty=q,
                                                needed_by=need)], who, actor, ag.cfg.contacts, today=ag.today)
            print(f"{m}: {len(who)} matching companies")
        print(f"RFQs pending approval: {ids}\nreview them (rfq-show), then: rfq-approve-batch --rfq {' '.join(map(str, ids))} --by NAME")
    elif cmd == "rfq-approve-batch":
        for r in rfq.approve_batch(c, a.rfq, a.by):
            print(r)
    elif cmd == "rfq-send-batch":
        res = rfq.send_batch(c, a.rfq, a.by, rfq_sender(ag), sent_on=ag.today)
        for r in res:
            print(f"  RFQ {r['rfq_id']:<4} {r['status'].upper():15} " + (f"{r.get('mode')} to {r.get('to')}" if r["ok"]
                                                                       else r.get("error", "")))
            if r.get("link"):
                print(f"       link: {r['link'][:120]}")
        print("summary: " + ", ".join(f"{k} {sum(r['status'] == k for r in res)}"
                                       for k in ("sent", "manual_pending", "refused", "failed")))
    elif cmd == "rfq-submit":
        wf.rfq_submit(c, a.rfq, a.by); print("pending approval")
    elif cmd == "rfq-cancel":
        rfq.cancel_rfq(c, a.rfq, a.by); print("cancelled")
    elif cmd == "rfq-followups":
        for r in rfq.followups(c, ag.env_id, a.today or ag.today, ag.cfg.policy.get("rfq_followup_days", 5), actor,
                               ag.cfg.contacts) or ["no RFQ is overdue"]:
            print(r)
    elif cmd == "contact-add":
        rfq.add_contact(c, ag.env_id, a.supplier, a.channel, a.address, a.lang, a.by); print("ok")
    elif cmd == "deliveries":
        today = a.today or ag.today
        for v in ag.deliveries(today):
            flags = ("LATE " if v["late"] else "") + ("AT-RISK" if v["at_risk"] else "")
            print(f"{v['po_number']} {v['supplier_id']:10} {v['tracking_status']:20} {flags}")
            for l in v["lines"]:
                print(f"    line {l['po_line_id']}: {l['material'][:30]:30} open {_qty(l['remaining_qty'], l['unit']):>13}"
                      f"  promised {l['promised_date']}  ETA {l['current_eta']}  stockout {l['stockout_date'] or '-'}")
        for d in ag.delivery_alerts(today):
            print(f"[{d['severity'].upper()}] {d['message']}")
    elif cmd == "receive":
        acc = {int(k): int(v) for k, v in (x.split("=") for x in a.line)} if a.line else None
        wf.receive_purchase_order(c, a.po, ag.loc_id, a.by, accepted=acc, received_on=a.on or ag.today)
        print("received")
    elif cmd == "rfq-list":
        q = "SELECT rfq_id,rfq_number,supplier_id,channel,status,reply_due_date,(SELECT COUNT(*) FROM ext_rfq_lines l " \
            "WHERE l.rfq_id=r.rfq_id) FROM ext_rfqs r" + (" WHERE purchase_request_id=?" if a.pr else "") + " ORDER BY 1"
        for r in c.execute(q, (a.pr,) if a.pr else ()):
            print(f"#{r[0]:<3} {r[1]:16} {r[2]:10} {r[3]:8} {r[4]:9} reply by {r[5]}  {r[6]} line(s)")
    elif cmd == "rfq-show":
        r = c.execute("SELECT * FROM ext_rfqs WHERE rfq_id=?", (a.rfq,)).fetchone()
        print(f"{r['rfq_number']} to {r['supplier_id']} via {r['channel']} ({r['recipient'] or '-'}), {r['status']}\n"
              f"Subject: {r['subject']}\n\n{r['body']}\n\nLines:")
        for l in c.execute("SELECT * FROM ext_rfq_lines WHERE rfq_id=?", (a.rfq,)):
            print(f"  line {l['rfq_line_id']}: {l['material']} {_qty(l['qty_base_units'], l['unit'])} by {l['needed_by']}")
    elif cmd == "rfq-approve":
        rfq.approve_rfq(c, a.rfq, a.by); print("approved")
    elif cmd == "rfq-send":
        print(rfq.send_rfq(c, a.rfq, a.by, rfq_sender(ag), sent_on=ag.today))
    elif cmd == "rfq-mark-sent":
        rfq.mark_sent(c, a.rfq, a.by, sent_on=ag.today); print("marked sent")
    elif cmd == "quote-ingest":
        text = open(a.file, encoding="utf-8").read() if a.file else a.text
        if not text:
            raise SystemExit("give --file or --text")
        print(quotes.ingest(c, a.rfq, text, "pasted", llm=ag.llm))
    elif cmd == "quote-new":
        print(quotes.ingest(c, a.rfq, "(manual entry: phone call / PDF)", "manual", actor=a.by))
    elif cmd == "quote-add-line":
        quotes.add_line(c, a.quote, a.line, a.price, a.per, a.moq, a.lead, a.valid); print("ok")
    elif cmd == "quote-show":
        q = c.execute("SELECT * FROM ext_quotes WHERE quote_id=?", (a.quote,)).fetchone()
        print(f"quote {a.quote} ({q['status']}, {q['extraction_method']}) for RFQ {q['rfq_id']}\n--- reply ---\n"
              f"{q['raw_text']}\n--- extracted ---")
        for l in c.execute("SELECT ql.*, rl.material, rl.unit FROM ext_quote_lines ql JOIN ext_rfq_lines rl "
                           "USING(rfq_line_id) WHERE quote_id=?", (a.quote,)):
            per = "kg" if l["unit"] == "g" and l["price_basis_base_units"] == 1000 else \
                  "ton" if l["price_basis_base_units"] == 1_000_000 else \
                  "1000 pcs" if l["price_basis_base_units"] == 1000 else "piece"
            print(f"  {l['material']}: EGP {l['unit_price_piastres'] / 100:,.2f} per {per}; MOQ "
                  f"{_qty(l['moq_base_units'], l['unit']) if l['moq_base_units'] else '-'}; lead {l['lead_days'] or '-'} d;"
                  f" valid {l['valid_until'] or '-'}   [{l['evidence']}]")
    elif cmd in ("quote-confirm", "quote-reject"):
        quotes.decide(c, a.quote, a.by, cmd == "quote-confirm"); print("ok")
    elif cmd == "quote-compare":
        rows = quotes.offers(c, a.pr)
        if not rows:
            print("no confirmed quotes yet")
        best = set()
        for o in rows:
            mark = "BEST" if o["purchase_request_line_id"] not in best else "    "
            best.add(o["purchase_request_line_id"])
            flags = ("" if o["meets_date"] else " LATE") + ("" if o["meets_moq"] else " BELOW-MOQ")
            print(f"{mark} {o['material'][:28]:28} {o['supplier_id']:10} {_qty(o['qty'], o['unit']):>14} "
                  f"EGP {o['total_egp']:>13,.2f}  lead {o['lead_days'] if o['lead_days'] is not None else '-':>3} d{flags}")
    elif cmd == "inbox":
        mailer, notifier = services(ag)
        for line in poll_inbox(ag, mailer, notifier, ag.llm) or ["no new messages"]:
            print(line)
    elif cmd == "track":
        ship = {int(k): int(v) for k, v in (x.split("=") for x in a.ship)} if a.ship else None
        tracking.record(c, a.po, a.status, a.by, at=a.at, carrier=a.carrier, tracking_number=a.tracking, eta=a.eta,
                        note=a.note, shipped=ship, receive_location=ag.loc_id if a.receive else None)
        print("recorded")
    elif cmd == "track-show":
        print_timeline(tracking.timeline(c, a.po, a.today))
    elif cmd == "track-check":
        today = a.today or date.today().isoformat()
        exc = tracking.exceptions(c, ag.env_id, today, ag.cfg.messaging.get("ack_expected_days", 2))
        for e in exc:
            print(f"{e['po_number']} {e['supplier_id']}: {e['reason']} - {e['detail']}")
        print(f"{len(exc)} issue(s); alerts sent: {services(ag)[1].late(exc)}")
    elif cmd == "scorecard":
        print(f"{'supplier':10} {'orders':>6} {'deliv':>5} {'confirm d':>9} {'lead d':>6} {'sd':>4} {'on time':>7} {'fill':>5}")
        for s in tracking.scorecard(c, ag.env_id):
            f = lambda v, suf="": "-" if v is None else f"{v}{suf}"
            print(f"{s['supplier_id']:10} {s['orders']:6} {s['delivered']:5} {f(s['avg_confirm_days']):>9} "
                  f"{f(s['avg_lead_days']):>6} {f(s['lead_sd']):>4} {f(s['on_time_pct'], '%'):>7} {f(s['fill_rate_pct'], '%'):>5}")
    elif cmd == "mail-check":
        import sender as snd
        res = snd.check_connections(ag.cfg.messaging)
        for part in ("smtp", "imap"):
            r = res[part]
            print(f"{part.upper():5} {'OK    ' if r['ok'] else 'FAILED'} (step: {r['step']}) {r['detail']}")
        print("Nothing was sent to anyone.")
    elif cmd == "send-status":
        import sender as snd
        st = snd.send_status(ag.cfg.messaging, c, ag.cfg.environment)
        for k, v in st.items():
            if k != "warnings":
                print(f"  {k:26} {v}")
        print("\nWARNINGS:" if st["warnings"] else "\nno warnings")
        for w in st["warnings"]:
            print("  !", w)
    elif cmd == "rfq-send-reset":
        wf.rfq_send_reset(c, a.rfq, a.by, a.note); print("unfinished send cleared; the RFQ can be sent again")
    elif cmd == "rfq-redo":
        new = rfq.redo(c, a.rfq, a.by, a.recipient, a.channel, today=ag.today,
                       reply_days=ag.cfg.messaging.get("rfq_reply_days", 3))
        print(f"new RFQ #{new} pending approval (another person approves it: rfq-approve --rfq {new} --by NAME)")
    elif cmd == "replies-unmatched":
        import replies
        rows = replies.unmatched(c, ag.env_id)
        for r in rows:
            print(f"#{r['inbox_id']:<4} {r['received_at_utc'][:16]} {r['sender'][:35]:35} {r['subject'][:40]:40}\n"
                  f"       {r['outcome']}")
        print(f"{len(rows)} message(s) need a person: reply-assign --id N --rfq M --by NAME, or reply-dismiss")
    elif cmd == "reply-assign":
        import replies
        mailer, notifier = services(ag)
        print(replies.assign(c, a.id, a.rfq, a.by, actor, ag.llm, notifier)["detail"])
    elif cmd == "reply-dismiss":
        import replies
        replies.dismiss(c, a.id, a.by, a.note); print("dismissed")
    elif cmd == "company-verify":
        co.verify(c, ag.env_id, a.id, a.by); print(f"{a.id} verified by {a.by}")
    elif cmd == "form-prefill-enable":
        import formfill
        formfill.enable(c, ag.env_id, a.company, a.by); print(f"form pre-fill enabled for {a.company} by {a.by}")
    elif cmd == "form-prefill":
        import formfill
        res = formfill.prepare(c, a.rfq, a.by, Mailer(ag.cfg.messaging).outbox)
        print(f"open {res['path']}\n{res['note']}")
        for f in res["fields"]:
            print(f"  {f['label'][:30]:30} <- {str(f['value'])[:60]}")
    elif cmd == "doc-add":
        import rag
        res = rag.add_file(c, ag.env_id, a.file, a.by, kind=a.kind, supplier_id=a.supplier, rfq_id=a.rfq,
                           material=a.material)
        print({k: res[k] for k in ("document_id", "file_name", "status", "chunks", "text_chars", "note")})
        if a.as_quote:
            if not a.rfq:
                raise SystemExit("--as-quote needs --rfq")
            q = rag.quote_from_document(c, res["document_id"], a.rfq, actor, ag.llm)
            print(f"draft quote {q['quote_id']}: {q['lines']}/{q['of']} lines, confidence {q['confidence']}"
                  + (f"; CHECK: {'; '.join(q['flags'])}" if q["flags"] else "") + " (a person confirms it)")
    elif cmd == "doc-list":
        import rag
        for d in rag.documents(c, ag.env_id):
            print(f"#{d['document_id']:<4} {d['file_name'][:40]:40} {d['kind']:10} {d['status']:8} "
                  f"{d['chunks']:>4} chunks  supplier {d['supplier_id'] or '-'}  RFQ {d['rfq_id'] or '-'}")
    elif cmd == "doc-search":
        import rag
        for h in rag.search(c, ag.env_id, a.q, a.k):
            print(f"[{h['ref']}] {h['file_name']} (page {h['page'] or '-'}, score {h['score']:.2f})\n    "
                  + h["text"][:300].replace("\n", " "))
    elif cmd == "doc-ask":
        import rag
        res = rag.ask(c, ag.env_id, a.q, ag.llm if ag.llm else None, a.k)
        print(f"({res['method']})\n{res['answer']}\n\nsources:")
        for h in res["sources"]:
            print(f"  [{h['ref']}] {h['file_name']} page {h['page'] or '-'}")
    elif cmd == "watch":
        out = watch(ag, a.today, a.scrape)
        print(out["report"])
        print(f"\nrestock alerts sent: {out['restock_alerts_sent']}   delivery alerts sent: {out['delivery_alerts_sent']}")
        for line in out["inbox"]:
            print("inbox:", line)
    else:
        return False
    return True


def print_timeline(t):
    print(f"{t['po_number']}  supplier {t['supplier_id']}  status {t['current']}  (PO {t['po_status']})")
    print(f"order by {t['order_by'] or '-'} | sent {(t['sent_at'] or '-')[:10]} | promised {t['promised'] or '-'} | "
          f"latest ETA {t['latest_eta'] or '-'} | " + ("on time" if t["days_late"] is None else
          f"{t['days_late']} day(s) late" if t["days_late"] > 0 else f"{-t['days_late']} day(s) early" if t["days_late"] < 0 else "on time"))
    print(f"carrier {t['carrier'] or '-'}  tracking {t['tracking_number'] or '-'}")
    for s in tracking.CHAIN + tracking.SIDE:
        if s in t["reached"]:
            print(f"   {s:17} {t['reached'][s][:16]}")
    d = t["days"]
    print("days: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in d.items() if v is not None))
    for l in t["lines"]:
        print(f"   line {l['purchase_order_line_id']}: {l['material'][:30]:30} ordered {_qty(l['ordered'], l['base_unit_snapshot']):>13}"
              f"  shipped {_qty(l['shipped'], l['base_unit_snapshot']):>13}  received {_qty(l['received'], l['base_unit_snapshot']):>13}")
