"""JSON API for the replenishment agent. The production website (another team) talks to the agent ONLY through this.

Run (on a COPY of the database):
    set AGENT_DB=work.db            (Mac/Linux: export AGENT_DB=work.db)
    uvicorn api:app --port 8000     ->  http://localhost:8000/docs  (interactive docs)  and  /  (test page)

Who is calling: every write sends the headers X-User (the person's name, recorded as the actor) and X-Role
(viewer | buyer | warehouse | procurement_manager | finance_director). The agent's own name is refused for approvals
and sends. ASSUMPTION: the website authenticates the person and sets these headers; this API trusts them. Put it
behind the website's login (or a gateway) and never expose it directly to the internet.

All business rules (approval gate, maker != checker, message hash, send only when approved, units, partial receipts)
are enforced in workflow.py / rfq.py / quotes.py / tracking.py, not here. This file maps rule refusals to HTTP:
404 not found, 403 not allowed (who), 409 wrong state, 422 bad input.
"""
from __future__ import annotations
import json, math, os, threading
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Literal, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import companies as co
import ops, quotes, rag, replies, rfq, tracking
import sender as snd
import workflow as wf
from agent import ReplenishmentAgent
from config import Config

HERE = os.path.dirname(os.path.abspath(__file__))
ORIGINAL_DB = "smart_supply_chain_simulation_v5_recovered_review1.db"
ROLES = ("viewer", "buyer", "warehouse", "procurement_manager", "finance_director")
BUYERS = ("buyer", "procurement_manager")
APPROVERS = ("buyer", "procurement_manager", "finance_director")


# ------------------------------------------------------------------ request bodies
class SourcingItem(BaseModel):
    material: str
    qty: Optional[int] = Field(None, description="base units (g for chemicals, pcs for packaging); default: "
                                                 "policy sourcing_rfq_weeks of average need")
    needed_by: Optional[str] = Field(None, description="YYYY-MM-DD; default: today + policy sourcing_needed_days")


class PrepareRFQ(BaseModel):
    purchase_request_id: Optional[int] = Field(None, description="RFQs for the lines of this purchase request")
    from_alerts: bool = Field(False, description="run the agent first: current alerts -> draft purchase request -> RFQs")
    materials: Optional[list[SourcingItem]] = Field(None, description="'needs sourcing' materials (no purchase history)")
    suppliers: Optional[list[str]] = Field(None, description="with materials: registered suppliers (SUP-..) and/or "
                                                             "directory companies (CO-..) a person picked")
    all_matching_companies: bool = Field(False, description="with materials: also ask EVERY active directory company "
                                                            "that matches each material (GET /companies?material=)")


class EditRFQ(BaseModel):
    subject_en: Optional[str] = None
    body_en: Optional[str] = None
    subject_ar: Optional[str] = None
    body_ar: Optional[str] = None
    language: Optional[Literal["en", "ar"]] = Field(None, description="which text is sent")
    recipient: Optional[str] = None
    channel: Optional[Literal["email", "whatsapp", "web_form", "manual"]] = None


class Note(BaseModel):
    note: Optional[str] = None


class Contact(BaseModel):
    channel: Literal["email", "whatsapp", "web_form"]
    address: str
    language: Literal["en", "ar"] = "ar"


class QuoteLine(BaseModel):
    rfq_line_id: Optional[int] = Field(None, description="or give material")
    material: Optional[str] = None
    price_egp: float = Field(..., gt=0)
    per: Literal["kg", "ton", "piece", "1000"] = Field(..., description="chemicals: kg | ton; packaging: piece | 1000")
    moq: Optional[float] = Field(None, ge=0, description="kg for chemicals, pieces for packaging")
    lead_time_days: Optional[int] = Field(None, ge=0, le=365)
    promised_delivery_date: Optional[str] = None
    valid_until: Optional[str] = None


class EnterQuote(BaseModel):
    rfq_id: int
    received_on: Optional[str] = Field(None, description="YYYY-MM-DD; default: today (business clock)")
    source_note: Optional[str] = Field(None, description="e.g. 'phone call with Mr Ahmed', 'PDF quote Q-118'")
    lines: list[QuoteLine]


class ParseReply(BaseModel):
    rfq_id: int
    text: str
    received_on: Optional[str] = None


class SendPO(BaseModel):
    sent_on: Optional[str] = None


class UpdateLine(BaseModel):
    po_line_id: int
    confirmed_qty: Optional[int] = Field(None, ge=0, description="base units")
    shipped_qty: Optional[int] = Field(None, ge=0, description="base units, with status shipped")
    eta: Optional[str] = None


class DeliveryUpdate(BaseModel):
    status: Literal["confirmed_by_supplier", "acknowledged", "in_production", "shipped", "in_transit",
                    "out_for_delivery", "delivered", "delayed", "exception"]
    on: Optional[str] = Field(None, description="date of the update, YYYY-MM-DD; default today (business clock)")
    eta: Optional[str] = Field(None, description="new ETA for every open line")
    carrier: Optional[str] = None
    tracking_ref: Optional[str] = None
    note: Optional[str] = None
    lines: Optional[list[UpdateLine]] = None


class ReceiveLine(BaseModel):
    po_line_id: int
    qty: int = Field(..., gt=0, description="base units accepted (g or pcs)")


class Receive(BaseModel):
    received_on: Optional[str] = None
    delivery_ref: Optional[str] = None
    lines: Optional[list[ReceiveLine]] = Field(None, description="default: everything still open")


class Batch(BaseModel):
    rfq_ids: list[int]
    note: Optional[str] = None


class CompanyIn(BaseModel):
    name: str
    phone: Optional[str] = None
    whatsapp: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    form_url: Optional[str] = None
    city: Optional[str] = None
    category: Optional[str] = None
    products: Optional[str] = Field(None, description="what they sell, free text; used to match materials")
    source_url: Optional[str] = None


class CompanyImport(BaseModel):
    csv: str = Field(..., description="CSV text with a header row: name,phone,whatsapp,email,website,form_url,city,"
                                      "category,products,source_url")
    source: str = "csv"


class DirectoryScrape(BaseModel):
    directory: str = Field(..., description="a key of directories.json (must be enabled there)")
    url: str = Field(..., description="a search or sector page of that directory")
    category: Optional[str] = None


class Discover(BaseModel):
    material: str
    city: Optional[str] = None
    max: int = Field(15, ge=1, le=40)


class CompanyStatus(BaseModel):
    status: Literal["active", "do_not_contact", "rejected"]


class StockCount(BaseModel):
    qty: float = Field(..., ge=0, description="counted quantity: kg for chemicals, pieces for packaging")


class Followups(BaseModel):
    today: Optional[str] = None


class Assign(BaseModel):
    rfq_id: int


class Redo(BaseModel):
    recipient: Optional[str] = Field(None, description="corrected address; default: the same one")
    channel: Optional[Literal["email", "whatsapp", "web_form", "manual"]] = None


class Ask(BaseModel):
    question: str
    k: int = Field(5, ge=1, le=20)
    supplier_id: Optional[str] = None
    rfq_id: Optional[int] = None
    material: Optional[str] = None
    kind: Optional[str] = None


class DocQuote(BaseModel):
    rfq_id: int


# ------------------------------------------------------------------ app
class Caller(BaseModel):
    user: Optional[str]
    role: Optional[str]


def create_app(agent: ReplenishmentAgent | None = None, sender_factory=None) -> FastAPI:
    """agent: an already opened agent (tests). Otherwise opened from the environment (AGENT_DB, AGENT_ENV)."""
    app = FastAPI(title="Replenishment Agent API", version="4.0.0",
                  description="Autonomy level 1: the agent prepares, people decide. See API.md for examples.")
    lock = threading.RLock()
    state = {"agent": agent}

    def get_agent() -> ReplenishmentAgent:
        if state["agent"] is None:
            path = os.environ.get("AGENT_DB")
            if not path:
                raise HTTPException(500, "set AGENT_DB to a COPY of the database")
            if os.path.basename(path) == ORIGINAL_DB:
                raise HTTPException(500, f"refusing to open the original {ORIGINAL_DB}; copy it first")
            state["agent"] = ReplenishmentAgent(Config(db_path=path, environment=os.environ.get("AGENT_ENV",
                                                       "replenishment_demo")), threadsafe=True)
        return state["agent"]

    @contextmanager
    def agent_locked():
        with lock:
            yield get_agent()

    def sender(ag):
        return sender_factory(ag) if sender_factory else ops.rfq_sender(ag)

    def caller(x_user: Optional[str] = Header(None), x_role: Optional[str] = Header(None)) -> Caller:
        if x_role is not None and x_role not in ROLES:
            raise HTTPException(422, f"X-Role must be one of {ROLES}")
        return Caller(user=(x_user or "").strip() or None, role=x_role)

    def need(*roles):
        def dep(c: Caller = Depends(caller)) -> Caller:
            if not c.user:
                raise HTTPException(401, "send the X-User header (the person's name)")
            if c.role is None:
                raise HTTPException(401, "send the X-Role header")
            if roles and c.role not in roles:
                raise HTTPException(403, f"role {c.role} may not do this; needs one of {roles}")
            return c
        return dep

    @app.exception_handler(wf.WorkflowError)
    def _refused(request: Request, e: wf.WorkflowError):
        code = 404 if isinstance(e, wf.NotFound) else 403 if isinstance(e, wf.NotAllowed) else \
            422 if isinstance(e, wf.InvalidInput) else 409
        return JSONResponse(status_code=code, content={"error": type(e).__name__, "detail": str(e)})

    @app.exception_handler(ValueError)
    def _bad_value(request: Request, e: ValueError):
        return JSONResponse(status_code=422, content={"error": "InvalidInput", "detail": str(e)})

    # -------------------------------------------------------------- read
    @app.get("/", include_in_schema=False)
    def test_page():
        return FileResponse(os.path.join(HERE, "static", "index.html"))

    @app.get("/health", tags=["info"])
    def health():
        with agent_locked() as ag:
            return dict(ok=True, environment=ag.cfg.environment, data_as_of=ag.as_of, today=ag.today,
                        rfq_send_mode=sender(ag).mode, agent_actor=ag.cfg.agent_actor,
                        ai=__import__("llm").describe())

    @app.get("/stock", tags=["stock"])
    def stock():
        with agent_locked() as ag:
            return clean(dict(as_of=ag.as_of, rows=ag.stock_table()))

    @app.post("/stock/{material}/count", tags=["stock"])
    def stock_count(material: str, body: StockCount, c: Caller = Depends(need("warehouse", *BUYERS))):
        with agent_locked() as ag:
            old, new, unit = ag.count_stock(material, body.qty, c.user)
            row = next(r for r in ag.stock_table() if r["material"] == material)
            return clean(dict(material=material, unit=unit, before=old, after=new, row=row))

    @app.get("/alerts", tags=["stock"])
    def alerts(today: Optional[str] = None):
        with agent_locked() as ag:
            today = today or ag.today
            assessments, ctx = ag.analyze()
            rows = {r["material"]: r for r in ag.stock_table(assessments)}
            repl = []
            for a in sorted((a for a in assessments if a.status == "ALERT"),
                            key=lambda a: (a.severity != "critical", a.order_by or "")):
                why = (f"{a.cover_days:.1f} days of stock left, lead time {a.lead_days} days: "
                       + ("order NOW, stock runs out before a new order can arrive" if a.severity == "critical"
                          else f"position {a.position:,.0f} is at or below the reorder point {a.rop:,.0f}"))
                if a.supply_at_risk:
                    why += f"; {a.supply_at_risk:,.0f} {a.unit} on order arrives after the stockout and is not counted"
                repl.append(dict(rows[a.material], why=why))
            weeks = ag.cfg.policy.get("sourcing_rfq_weeks", 4)
            sourcing = [dict(material=a.material, kind=a.kind, unit=a.unit, avg_weekly_need=round(a.mu_week),
                             suggested_rfq_qty=_ceil_unit(a.mu_week * weeks, a.unit),
                             candidate_suppliers=rfq.category_suppliers(ag.con, a.kind),
                             why="no purchase history and no valid quote: ask suppliers for a quotation")
                        for a in assessments if a.status == "NO_SUPPLIER"]
            views = ag.deliveries(today, assessments=assessments)
            return clean(dict(as_of=ag.as_of, today=today, replenishment=repl, needs_sourcing=sourcing,
                              stock_unknown=[a.material for a in assessments if a.status == "STOCK_UNKNOWN"],
                              deliveries=ag.delivery_alerts(today, views), rfq_followups_due=_followups_due(ag, today)))

    # -------------------------------------------------------------- RFQs
    @app.post("/rfq/prepare", tags=["rfq"])
    def rfq_prepare(body: PrepareRFQ, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            actor = ag.cfg.agent_actor                     # the AGENT drafts; any person may then approve
            kw = dict(reply_days=ag.cfg.messaging.get("rfq_reply_days", 3), today=ag.today)
            if body.materials:
                assessments, _ = ag.analyze()
                by = {a.material: a for a in assessments}
                items = []
                for m in body.materials:
                    a = by.get(m.material)
                    if a is None:
                        raise wf.NotFound(f"unknown material {m.material}")
                    needed = m.needed_by or (date.fromisoformat(ag.today) + timedelta(
                        days=ag.cfg.policy.get("sourcing_needed_days", 21))).isoformat()
                    qty = m.qty or _ceil_unit(a.mu_week * ag.cfg.policy.get("sourcing_rfq_weeks", 4), a.unit)
                    items.append(dict(material=a.material, kind=a.kind, unit=a.unit, qty=qty, needed_by=needed))
                if body.all_matching_companies:          # each material to every company that may sell it
                    ids = []
                    for it in items:
                        who = list(dict.fromkeys((body.suppliers or []) + [
                            d["company_id"] for d in co.matching(ag.con, ag.env_id, it["material"], it["kind"])]))
                        if who:
                            ids += rfq.create_sourcing_rfqs(ag.con, ag.env_id, [it], who, actor, ag.cfg.contacts,
                                                            llm=ag.llm, **kw)
                else:
                    ids = rfq.create_sourcing_rfqs(ag.con, ag.env_id, items, body.suppliers or [], actor,
                                                   ag.cfg.contacts, llm=ag.llm, **kw)
                pr_id = None
            else:
                pr_id = body.purchase_request_id
                if body.from_alerts:
                    res = ag.run()
                    pr_id = res["purchase_request_id"] or pr_id
                    if pr_id is None:
                        return dict(created=[], purchase_request_id=None,
                                    detail="no new alerts (open requests and orders already cover them); "
                                           "give purchase_request_id to ask for quotes on an existing request")
                if pr_id is None:
                    raise wf.InvalidInput("give purchase_request_id, from_alerts=true, or materials + suppliers")
                ids = rfq.create_rfqs(ag.con, pr_id, actor, ag.cfg.contacts, ag.cfg.aliases, env_id=ag.env_id,
                                      max_suppliers=ag.cfg.policy.get("rfq_max_suppliers_per_material", 3),
                                      llm=ag.llm, **kw)
            for i in ids:
                ag.con.execute("INSERT INTO ext_rfq_events(rfq_id,event_at_utc,actor,old_status,new_status,reason) "
                               "SELECT rfq_id, ?, ?, status, status, ? FROM ext_rfqs WHERE rfq_id=?",
                               (wf.now_utc(), c.user, f"prepare requested by {c.user} ({c.role})", i))
            return dict(created=[_rfq(ag, i) for i in ids], purchase_request_id=pr_id)

    @app.get("/rfq", tags=["rfq"])
    def rfq_list(status: Optional[str] = None, purchase_request_id: Optional[int] = None):
        with agent_locked() as ag:
            q, p = "SELECT rfq_id FROM ext_rfqs WHERE environment_id=?", [ag.env_id]
            if status:
                q, p = q + " AND status=?", p + [status]
            if purchase_request_id:
                q, p = q + " AND purchase_request_id=?", p + [purchase_request_id]
            return [_rfq(ag, r[0]) for r in ag.con.execute(q + " ORDER BY rfq_id", p).fetchall()]

    @app.get("/rfq/{rfq_id}", tags=["rfq"])
    def rfq_get(rfq_id: int):
        with agent_locked() as ag:
            return _rfq(ag, rfq_id, events=True)

    @app.put("/rfq/{rfq_id}", tags=["rfq"])
    def rfq_edit(rfq_id: int, body: EditRFQ, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            rfq.edit_rfq(ag.con, rfq_id, c.user, body.model_dump(exclude_none=True))
            return _rfq(ag, rfq_id)

    @app.post("/rfq/{rfq_id}/submit", tags=["rfq"])
    def rfq_submit(rfq_id: int, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            wf.rfq_submit(ag.con, rfq_id, c.user)
            return _rfq(ag, rfq_id)

    @app.post("/rfq/{rfq_id}/approve", tags=["rfq"])
    def rfq_approve(rfq_id: int, body: Note = Note(), c: Caller = Depends(need(*APPROVERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            rfq.approve_rfq(ag.con, rfq_id, c.user, body.note or f"approved by {c.user} ({c.role})")
            return _rfq(ag, rfq_id)

    @app.post("/rfq/approve-batch", tags=["rfq"])
    def rfq_approve_batch(body: Batch, c: Caller = Depends(need(*APPROVERS))):
        with agent_locked() as ag:
            for i in body.rfq_ids:
                _own(ag, i)
            return dict(results=rfq.approve_batch(ag.con, body.rfq_ids, c.user,
                                                  body.note or f"approved in a batch by {c.user} ({c.role})"))

    @app.post("/rfq/send-batch", tags=["rfq"])
    def rfq_send_batch(body: Batch, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            for i in body.rfq_ids:
                _own(ag, i)
            return dict(results=rfq.send_batch(ag.con, body.rfq_ids, c.user, sender(ag), sent_on=ag.today))

    @app.post("/rfq/{rfq_id}/send", tags=["rfq"])
    def rfq_send(rfq_id: int, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            out = rfq.send_rfq(ag.con, rfq_id, c.user, sender(ag), sent_on=ag.today)
            return dict(out, rfq=_rfq(ag, rfq_id))

    @app.post("/rfq/{rfq_id}/mark-sent", tags=["rfq"])
    def rfq_mark_sent(rfq_id: int, body: Note = Note(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            rfq.mark_sent(ag.con, rfq_id, c.user, body.note or "submitted on the supplier's website form",
                          sent_on=ag.today)
            return _rfq(ag, rfq_id)

    @app.post("/rfq/{rfq_id}/cancel", tags=["rfq"])
    def rfq_cancel(rfq_id: int, body: Note = Note(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            rfq.cancel_rfq(ag.con, rfq_id, c.user, body.note or "cancelled")
            return _rfq(ag, rfq_id)

    @app.post("/rfq/followups", tags=["rfq"])
    def rfq_followups(body: Followups = Followups(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            out = rfq.followups(ag.con, ag.env_id, body.today or ag.today, ag.cfg.policy.get("rfq_followup_days", 5),
                                ag.cfg.agent_actor, ag.cfg.contacts)
            return dict(marked_no_response=out, reminders=[_rfq(ag, o["reminder_rfq_id"]) for o in out])

    # -------------------------------------------------------------- quotes
    @app.post("/quotes", tags=["quotes"])
    def quote_enter(body: EnterQuote, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, body.rfq_id)
            qid = quotes.enter_quote(ag.con, body.rfq_id, c.user, [l.model_dump() for l in body.lines],
                                     body.received_on or ag.today, body.source_note)
            return clean(dict(quote_id=qid, lines=[d for d in quotes.quote_rows(ag.con, ag.env_id, ag.today,
                                                                               ag.cfg.policy.get("quote_max_age_days", 30))
                                                   if d["quote_id"] == qid]))

    @app.post("/quotes/parse", tags=["quotes"])
    def quote_parse(body: ParseReply, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, body.rfq_id)
            res = quotes.ingest(ag.con, body.rfq_id, body.text, f"pasted by {c.user}", body.received_on or ag.today,
                                actor=ag.cfg.agent_actor, llm=ag.llm)
            return dict(res, detail="extracted by the agent: a person must confirm it (POST /quotes/{id}/confirm)")

    @app.post("/quotes/{quote_id}/confirm", tags=["quotes"])
    def quote_confirm(quote_id: int, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            quotes.decide(ag.con, quote_id, c.user, True)
            return dict(quote_id=quote_id, status="confirmed", by=c.user)

    @app.post("/quotes/{quote_id}/reject", tags=["quotes"])
    def quote_reject(quote_id: int, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            quotes.decide(ag.con, quote_id, c.user, False)
            return dict(quote_id=quote_id, status="rejected", by=c.user)

    @app.get("/quotes", tags=["quotes"])
    def quote_list(material: Optional[str] = None, include_expired: bool = True):
        with agent_locked() as ag:
            age = ag.cfg.policy.get("quote_max_age_days", 30)
            if material:
                rows = quotes.compare_material(ag.con, ag.env_id, material, ag.today, age)
                return clean(dict(material=material, today=ag.today,
                                  suppliers=[_quote(d) for d in rows if include_expired or not d["expired"]]))
            by = {}
            for d in quotes.quote_rows(ag.con, ag.env_id, ag.today, age):
                if include_expired or not d["expired"]:
                    by.setdefault(d["material"], []).append(_quote(d))
            return clean(dict(today=ag.today, materials=by))

    # -------------------------------------------------------------- suppliers
    @app.get("/suppliers", tags=["suppliers"])
    def suppliers():
        with agent_locked() as ag:
            out = []
            for s in ag.con.execute("SELECT supplier_id, supplier_name, material_category, lead_time_days, "
                                    "quality_rating FROM suppliers ORDER BY supplier_id").fetchall():
                db = [dict(r) for r in ag.con.execute("SELECT channel, address, language, verified_by, verified_at_utc "
                                                      "FROM ext_supplier_contacts WHERE environment_id=? AND supplier_id=?"
                                                      " AND active=1", (ag.env_id, s[0]))]
                out.append(dict(dict(s), contacts=db, rfq_contact=rfq.contact_for(ag.con, ag.env_id, s[0], ag.cfg.contacts)))
            return out

    @app.post("/suppliers/{supplier_id}/contacts", tags=["suppliers"])
    def contact_add(supplier_id: str, body: Contact, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            rfq.add_contact(ag.con, ag.env_id, supplier_id, body.channel, body.address, body.language, c.user)
            return rfq.contact_for(ag.con, ag.env_id, supplier_id, ag.cfg.contacts)

    # -------------------------------------------------------------- companies from directories / lists
    @app.get("/companies", tags=["companies"])
    def companies_list(material: Optional[str] = None, include_inactive: bool = False):
        with agent_locked() as ag:
            if material:
                a = next((x for x in ag.analyze()[0] if x.material == material), None)
                if a is None:
                    raise wf.NotFound(f"unknown material {material}")
                return dict(material=material, kind=a.kind,
                            companies=co.matching(ag.con, ag.env_id, material, a.kind, include_inactive))
            q = "SELECT * FROM ext_companies WHERE environment_id=?" + ("" if include_inactive else " AND status='active'")
            return [dict(r) for r in ag.con.execute(q + " ORDER BY company_id", (ag.env_id,))]

    @app.post("/companies", tags=["companies"])
    def company_add(body: CompanyIn, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            d = body.model_dump()
            cid, created = co.add_company(ag.con, ag.env_id, c.user, d.pop("name"), "manual", **d)
            return dict(dict(co.get(ag.con, cid, ag.env_id)), created=created)

    @app.post("/companies/import", tags=["companies"])
    def company_import(body: CompanyImport, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            return co.import_csv(ag.con, ag.env_id, body.csv, c.user, body.source)

    @app.post("/companies/scrape", tags=["companies"])
    def company_scrape(body: DirectoryScrape, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            return co.scrape_directory(ag.con, ag.env_id, body.directory, body.url, c.user, category=body.category)

    @app.post("/companies/discover", tags=["companies"])
    def company_discover(body: Discover, c: Caller = Depends(need(*BUYERS))):
        """Gemini + Google Search -> CANDIDATE companies. Nothing is saved: a person checks the rows, fills
        verified_by, and sends the CSV to POST /companies/import (only signed rows are imported)."""
        import discover
        with agent_locked() as ag:
            kinds = ag._context()["kinds"]
            if body.material not in kinds:
                raise wf.NotFound(f"unknown material {body.material}")
            try:
                res = discover.search(ag.con, ag.env_id, body.material, kinds[body.material], body.city, body.max)
            except __import__("llm").LLMError as e:
                raise HTTPException(503, f"company search unavailable: {e}")
            return dict(res, csv=discover.to_csv_text(res["rows"]),
                        next_step="check each row on its source page, fill verified_by, then POST /companies/import")

    @app.post("/companies/{company_id}/status", tags=["companies"])
    def company_status(company_id: str, body: CompanyStatus, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            co.set_status(ag.con, company_id, body.status, c.user, ag.env_id)
            return dict(co.get(ag.con, company_id, ag.env_id))

    # -------------------------------------------------------------- purchase requests and orders
    @app.get("/purchase-requests", tags=["purchase orders"])
    def pr_list(status: Optional[str] = None):
        with agent_locked() as ag:
            q = "SELECT * FROM purchase_requests WHERE environment_id=?" + (" AND status=?" if status else "")
            return [_pr(ag, r) for r in ag.con.execute(q + " ORDER BY purchase_request_id",
                                                       (ag.env_id, status) if status else (ag.env_id,)).fetchall()]

    @app.post("/purchase-requests/{pr_id}/{decision}", tags=["purchase orders"])
    def pr_decide(pr_id: int, decision: Literal["approve", "reject"], body: Note = Note(),
                  c: Caller = Depends(need(*APPROVERS))):
        with agent_locked() as ag:
            pr = _pr(ag, _own_pr(ag, pr_id))
            wf.require_role(c.role, pr["approval_required"] or "buyer", "approving this purchase request")
            st = wf.decide_purchase_request(ag.con, pr_id, decision == "approve", c.user, body.note or decision)
            return dict(purchase_request_id=pr_id, status=st, by=c.user)

    @app.post("/purchase-orders", tags=["purchase orders"])
    def po_create(purchase_request_id: int = Query(...), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own_pr(ag, purchase_request_id)
            ids = ag.make_purchase_orders(purchase_request_id)
            return dict(created=[_po(ag, i) for i in ids])

    @app.get("/purchase-orders", tags=["purchase orders"])
    def po_list(status: Optional[str] = None):
        with agent_locked() as ag:
            q = "SELECT purchase_order_id FROM purchase_orders WHERE environment_id=?" + (" AND status=?" if status else "")
            return [_po(ag, r[0]) for r in ag.con.execute(q + " ORDER BY purchase_order_id",
                                                          (ag.env_id, status) if status else (ag.env_id,)).fetchall()]

    @app.post("/purchase-orders/{po_id}/approve", tags=["purchase orders"])
    def po_approve(po_id: int, body: Note = Note(), c: Caller = Depends(need(*APPROVERS))):
        with agent_locked() as ag:
            po = _po(ag, po_id)
            wf.require_role(c.role, ag.cfg.approval_role(po["total_egp"]), "approving this purchase order")
            wf.approve_purchase_order(ag.con, po_id, c.user, body.note or f"approved by {c.user} ({c.role})")
            return _po(ag, po_id)

    @app.post("/purchase-orders/{po_id}/send", tags=["purchase orders"])
    def po_send(po_id: int, body: SendPO = SendPO(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _po(ag, po_id)
            reason = ag.send_purchase_order(po_id, c.user, ops.services(ag)[0], at=body.sent_on or ag.today)
            return dict(_po(ag, po_id), detail=reason)

    # -------------------------------------------------------------- deliveries
    @app.get("/deliveries", tags=["deliveries"])
    def deliveries(today: Optional[str] = None, include_closed: bool = False):
        with agent_locked() as ag:
            today = today or ag.today
            views = ag.deliveries(today, include_closed)
            return clean(dict(today=today, orders=views, alerts=ag.delivery_alerts(today, views)))

    @app.post("/deliveries/{po_id}/update", tags=["deliveries"])
    def delivery_update(po_id: int, body: DeliveryUpdate, c: Caller = Depends(need(*BUYERS, "warehouse"))):
        with agent_locked() as ag:
            _po(ag, po_id)
            lines = body.lines or []
            shipped = {l.po_line_id: l.shipped_qty for l in lines if l.shipped_qty is not None} or None
            tracking.record(ag.con, po_id, body.status, c.user, at=body.on or ag.today, source=f"api:{c.role}",
                            carrier=body.carrier, tracking_number=body.tracking_ref, eta=body.eta, note=body.note,
                            shipped=shipped, confirmed={l.po_line_id: l.confirmed_qty for l in lines
                                                        if l.confirmed_qty is not None} or None,
                            line_etas={l.po_line_id: l.eta for l in lines if l.eta} or None)
            return clean(tracking.delivery_view(ag.con, po_id, body.on or ag.today,
                                                {a.material: a for a in ag.analyze()[0]}))

    @app.post("/deliveries/{po_id}/receive", tags=["deliveries"])
    def delivery_receive(po_id: int, body: Receive = Receive(), c: Caller = Depends(need("warehouse", *BUYERS))):
        with agent_locked() as ag:
            _po(ag, po_id)
            acc = {l.po_line_id: l.qty for l in body.lines} if body.lines else None
            gr = wf.receive_purchase_order(ag.con, po_id, ag.loc_id, c.user, accepted=acc,
                                           delivery_ref=body.delivery_ref or f"API-{c.user}",
                                           received_on=body.received_on or ag.today)
            day = body.received_on or ag.today
            return clean(dict(goods_receipt_id=gr, order=tracking.delivery_view(ag.con, po_id, day,
                                                                               {a.material: a for a in ag.analyze()[0]})))

    # -------------------------------------------------------------- v4: sending, mailbox, replies
    @app.get("/mail/status", tags=["mail"])
    def mail_status():
        with agent_locked() as ag:
            return snd.send_status(ag.cfg.messaging, ag.con, ag.cfg.environment)

    @app.post("/mail/check", tags=["mail"])
    def mail_check(c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            return dict(snd.check_connections(ag.cfg.messaging), note="logins only; nothing was sent")

    @app.post("/mail/poll", tags=["mail"])
    def mail_poll(c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            mailer, notifier = ops.services(ag)
            log = ops.poll_inbox(ag, mailer, notifier, ag.llm)
            return dict(read=len(log), log=log, needs_person=len(replies.unmatched(ag.con, ag.env_id)))

    @app.get("/replies/unmatched", tags=["mail"])
    def replies_unmatched():
        with agent_locked() as ag:
            return replies.unmatched(ag.con, ag.env_id)

    @app.post("/replies/{inbox_id}/assign", tags=["mail"])
    def reply_assign(inbox_id: int, body: Assign, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, body.rfq_id)
            return replies.assign(ag.con, inbox_id, body.rfq_id, c.user, ag.cfg.agent_actor, ag.llm,
                                  ops.services(ag)[1])

    @app.post("/replies/{inbox_id}/dismiss", tags=["mail"])
    def reply_dismiss(inbox_id: int, body: Note = Note(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            replies.dismiss(ag.con, inbox_id, c.user, body.note or "not a supplier reply")
            return dict(inbox_id=inbox_id, dismissed_by=c.user)

    @app.post("/rfq/{rfq_id}/send-reset", tags=["rfq"])
    def rfq_send_reset(rfq_id: int, body: Note = Note(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            wf.rfq_send_reset(ag.con, rfq_id, c.user, body.note or "checked the Sent folder: not sent")
            return _rfq(ag, rfq_id)

    @app.post("/rfq/{rfq_id}/redo", tags=["rfq"])
    def rfq_redo(rfq_id: int, body: Redo = Redo(), c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, rfq_id)
            new = rfq.redo(ag.con, rfq_id, c.user, body.recipient, body.channel, today=ag.today,
                           reply_days=ag.cfg.messaging.get("rfq_reply_days", 3))
            return dict(old=_rfq(ag, rfq_id), new=_rfq(ag, new))

    @app.post("/rfq/{rfq_id}/form-prefill", tags=["rfq"])
    def rfq_form_prefill(rfq_id: int, c: Caller = Depends(need(*BUYERS))):
        import formfill
        from mailer import Mailer
        with agent_locked() as ag:
            _own(ag, rfq_id)
            res = formfill.prepare(ag.con, rfq_id, c.user, Mailer(ag.cfg.messaging).outbox,
                                   ag.cfg.messaging.get("company_profile", {}))
            return res

    @app.post("/suppliers/{party_id}/form-prefill/enable", tags=["suppliers"])
    def form_prefill_enable(party_id: str, c: Caller = Depends(need(*BUYERS))):
        import formfill
        with agent_locked() as ag:
            formfill.enable(ag.con, ag.env_id, party_id, c.user)
            return dict(party_id=party_id, enabled_by=c.user)

    @app.post("/companies/{company_id}/verify", tags=["companies"])
    def company_verify(company_id: str, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            co.verify(ag.con, ag.env_id, company_id, c.user)
            return dict(dict(ag.con.execute("SELECT * FROM ext_companies WHERE company_id=?", (company_id,)).fetchone()))

    # -------------------------------------------------------------- v4: documents (RAG)
    @app.post("/documents", tags=["documents"])
    async def document_upload(file: UploadFile = File(...), kind: str = Form("other"),
                              supplier_id: Optional[str] = Form(None), rfq_id: Optional[int] = Form(None),
                              material: Optional[str] = Form(None), c: Caller = Depends(need(*BUYERS, "warehouse"))):
        data = await file.read(rag.MAX_BYTES + 1)
        with agent_locked() as ag:
            if rfq_id is not None:
                _own(ag, rfq_id)
            return rag.add_file(ag.con, ag.env_id, file.filename or "upload", c.user, data=data, kind=kind,
                                supplier_id=supplier_id, rfq_id=rfq_id, material=material)

    @app.get("/documents", tags=["documents"])
    def document_list():
        with agent_locked() as ag:
            return rag.documents(ag.con, ag.env_id)

    @app.get("/documents/search", tags=["documents"])
    def document_search(q: str, k: int = Query(5, ge=1, le=20), supplier_id: Optional[str] = None,
                        rfq_id: Optional[int] = None, material: Optional[str] = None, kind: Optional[str] = None):
        with agent_locked() as ag:
            return rag.search(ag.con, ag.env_id, q, k, supplier_id=supplier_id, rfq_id=rfq_id, material=material,
                              kind=kind)

    @app.post("/documents/ask", tags=["documents"])
    def document_ask(body: Ask, c: Caller = Depends(need())):
        with agent_locked() as ag:
            return rag.ask(ag.con, ag.env_id, body.question, ag.llm, body.k, supplier_id=body.supplier_id,
                           rfq_id=body.rfq_id, material=body.material, kind=body.kind)

    @app.post("/documents/{document_id}/as-quote", tags=["documents"])
    def document_as_quote(document_id: int, body: DocQuote, c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            _own(ag, body.rfq_id)
            d = ag.con.execute("SELECT environment_id FROM ext_documents WHERE document_id=?", (document_id,)).fetchone()
            if d is None or d[0] != ag.env_id:
                raise wf.NotFound("document not found")
            res = rag.quote_from_document(ag.con, document_id, body.rfq_id, ag.cfg.agent_actor, ag.llm)
            return dict(res, detail="DRAFT quote: a person confirms it (POST /quotes/{id}/confirm)")

    # -------------------------------------------------------------- sandbox
    @app.post("/sandbox/seed-demo-stock", tags=["sandbox"])
    def seed(c: Caller = Depends(need(*BUYERS))):
        with agent_locked() as ag:
            if "demo" not in ag.cfg.environment and "sandbox" not in ag.cfg.environment:
                raise wf.NotAllowed("demo stock only in a demo / sandbox environment")
            if ag.con.execute("SELECT 1 FROM inventory_movements WHERE environment_id=? AND movement_kind='receipt'",
                              (ag.env_id,)).fetchone():
                raise wf.WorkflowError("this environment already has stock")
            pr, n = ag.seed_demo_stock()
            return dict(materials=n, purchase_request_id=pr, detail="DEMO stock (invented)")

    return app


# ------------------------------------------------------------------ helpers
def clean(o):
    """JSON-safe: NaN / inf -> null, numpy scalars -> Python."""
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if hasattr(o, "item") and not isinstance(o, (str, bytes)):
        o = o.item()
    if isinstance(o, float) and not math.isfinite(o):
        return None
    return o


def _ceil_unit(base_qty, unit):
    """Round an indicative RFQ quantity up to whole kg / whole pieces."""
    return int(math.ceil(base_qty / 1000) * 1000) if unit == "g" else int(math.ceil(base_qty))


def _own(ag, rfq_id):
    r = wf.get_rfq(ag.con, rfq_id)
    if r["environment_id"] != ag.env_id:
        raise wf.NotFound("RFQ not found")
    return r


def _own_pr(ag, pr_id):
    r = ag.con.execute("SELECT * FROM purchase_requests WHERE purchase_request_id=? AND environment_id=?",
                       (pr_id, ag.env_id)).fetchone()
    if r is None:
        raise wf.NotFound("purchase request not found")
    return r


def _rfq(ag, rfq_id, events=False) -> dict:
    r = dict(_own(ag, rfq_id))
    r["lines"] = [dict(x) for x in ag.con.execute("SELECT * FROM ext_rfq_lines WHERE rfq_id=?", (rfq_id,))]
    r["can_send"] = r["status"] == "approved" and bool(r["approved_hash"]) and r["approved_hash"] == r["message_hash"]
    r["text_direction"] = {"en": "ltr", "ar": "rtl"}
    r["quotes"] = [dict(q) for q in ag.con.execute("SELECT quote_id, status, extraction_method, received_at_utc, "
                                                   "extracted_by, decided_by FROM ext_quotes WHERE rfq_id=?", (rfq_id,))]
    if events:
        r["events"] = [dict(e) for e in ag.con.execute("SELECT event_at_utc, actor, old_status, new_status, reason "
                                                       "FROM ext_rfq_events WHERE rfq_id=? ORDER BY event_id", (rfq_id,))]
    return r


def _quote(d) -> dict:
    keys = ("quote_id", "rfq_id", "rfq_number", "supplier_id", "supplier_name", "material", "price_egp_per_unit",
            "price_unit", "moq_display", "lead_days", "promised_delivery_date", "valid_until", "received_on",
            "age_days", "expired", "extraction_method", "decided_by")
    return {k: d.get(k) for k in keys}


def _pr(ag, r) -> dict:
    d = dict(r)
    rec = ag.con.execute("SELECT proposal_json FROM recommendations WHERE recommendation_id=?",
                         (r["recommendation_id"],)).fetchone() if r["recommendation_id"] else None
    prop = json.loads(rec[0]) if rec else {}
    d["approval_required"] = prop.get("approval_required")
    d["total_est_cost_egp"] = prop.get("total_est_cost_egp")
    d["lines"] = [dict(x) for x in ag.con.execute(
        "SELECT l.purchase_request_line_id, s.item_name material, s.base_unit unit, l.requested_quantity_base_units qty, "
        "l.source_note FROM purchase_request_lines l JOIN stock_items s USING(stock_item_id) WHERE purchase_request_id=?",
        (r["purchase_request_id"],))]
    return d


def _po(ag, po_id) -> dict:
    po = ag.con.execute("SELECT * FROM purchase_orders WHERE purchase_order_id=? AND environment_id=?",
                        (po_id, ag.env_id)).fetchone()
    if po is None:
        raise wf.NotFound("purchase order not found")
    lines = [dict(x) for x in ag.con.execute("SELECT * FROM purchase_order_lines WHERE purchase_order_id=? "
                                             "ORDER BY line_number", (po_id,))]
    total = sum(l["quantity_base_units"] / l["price_basis_quantity_base_units"] * l["quoted_price_piastres"] / 100
                for l in lines)
    ev = [dict(e) for e in ag.con.execute("SELECT event_at_utc, actor_reference actor, new_status, reason FROM "
                                          "purchase_order_events WHERE purchase_order_id=? ORDER BY event_id", (po_id,))]
    return dict(dict(po), total_egp=round(total, 2), approval_required=ag.cfg.approval_role(total), lines=lines, events=ev)


def _followups_due(ag, today):
    days = ag.cfg.policy.get("rfq_followup_days", 5)
    out = []
    for r in ag.con.execute("SELECT rfq_id, rfq_number, supplier_id, sent_at_utc FROM ext_rfqs WHERE environment_id=? "
                            "AND status='sent' AND sent_at_utc IS NOT NULL", (ag.env_id,)):
        waited = (date.fromisoformat(today) - date.fromisoformat(r[3][:10])).days
        if waited > days:
            out.append(dict(rfq_id=r[0], rfq_number=r[1], supplier_id=r[2], days_waited=waited,
                            action="POST /rfq/followups marks it no_response and drafts a reminder for approval"))
    return out


app = create_app()          # the database is opened on the first request (AGENT_DB)
