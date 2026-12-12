"""All writes to the simulation tables. History tables are sealed and never touched.

Rules enforced here (the database enforces most of them too, with triggers):
  * every row carries environment_id and an actor
  * stock is a ledger: opening (zero) -> receipts only; no opening = stock UNKNOWN
  * maker != checker for purchase requests and purchase orders
  * a purchase order can only come from an APPROVED purchase request
  * "send" is simulated: status + audit event, nothing leaves the system
  * RFQs (v3): draft -> pending_approval -> approved -> sent -> quote_received | no_response | declined | cancelled.
    Approver != creator, the agent can never approve or send, a send needs the text to be unchanged since approval
    (message hash), and a second send needs a new approval.
  * goods receipts may be partial; stock rises only through ledger movements
"""
from __future__ import annotations
import hashlib, json
from datetime import date, timedelta

from db import business_ts, now_utc, tx

OPEN_PO_STATUSES = ("draft", "approved", "sent", "partially_received")


class WorkflowError(Exception):
    """A rule refused the action (wrong state). The API answers 409."""


class NotAllowed(WorkflowError):
    """The actor may not do this (maker = checker, agent approving, wrong role). The API answers 403."""


class NotFound(WorkflowError):
    """The API answers 404."""


class InvalidInput(WorkflowError):
    """Bad values (units, dates, quantities, forbidden text). The API answers 422."""


# ------------------------------------------------------------ who may act
AGENT_ACTORS = {"replenishment_agent"}          # ReplenishmentAgent adds its configured actor name
ROLE_RANK = {"viewer": 0, "warehouse": 1, "buyer": 1, "procurement_manager": 2, "finance_director": 3}


def require_human(by, action: str):
    """Approvals and sends need a named person. The agent (or an empty name) is always refused."""
    name = (by or "").strip()
    if not name:
        raise NotAllowed(f"{action}: a named person is required")
    if name in AGENT_ACTORS:
        raise NotAllowed(f"{action}: the agent ({name}) can prepare but never {action}")
    return name


def require_role(role, required: str, action: str):
    """Approval bands (policy.json): the caller's role must rank at least as high as the band's role."""
    if role is None:                              # command line: no role system, maker != checker still applies
        return
    if ROLE_RANK.get(role, -1) < ROLE_RANK.get(required, 99):
        raise NotAllowed(f"{action} needs role {required} or higher; caller is {role}")


# ------------------------------------------------------------ environment / master data
def ensure_environment(con, name, created_by, provenance) -> int:
    row = con.execute("SELECT environment_id FROM simulation_environments WHERE name=?", (name,)).fetchone()
    if row:
        return row[0]
    with tx(con):
        cur = con.execute("INSERT INTO simulation_environments(name,created_at_utc,created_by,provenance) "
                          "VALUES (?,?,?,?)", (name, now_utc(), created_by, provenance))
    return cur.lastrowid


def ensure_location(con, env_id, name) -> int:
    row = con.execute("SELECT location_id FROM stock_locations WHERE environment_id=? AND location_name=?",
                      (env_id, name)).fetchone()
    if row:
        return row[0]
    with tx(con):
        cur = con.execute("INSERT INTO stock_locations(location_name,created_at_utc,environment_id) VALUES (?,?,?)",
                          (name, now_utc(), env_id))
    return cur.lastrowid


def ensure_stock_item(con, material, kind, unit) -> int:
    row = con.execute("SELECT stock_item_id FROM stock_items WHERE identity_reference=?", (material,)).fetchone()
    if row:
        return row[0]
    with tx(con):
        cur = con.execute("INSERT INTO stock_items(item_name,base_unit,material_reference,created_at_utc,"
                          "component_type,identity_reference) VALUES (?,?,?,?,?,?)",
                          (material, unit, f"MAT:{material}", now_utc(), kind, material))
    return cur.lastrowid


# ------------------------------------------------------------ ledger
def ensure_opening(con, env_id, stock_item_id, location_id, actor):
    """The ledger only accepts a ZERO opening. Positive stock arrives through goods receipts."""
    exists = con.execute("SELECT 1 FROM inventory_movements WHERE environment_id=? AND stock_item_id=? "
                         "AND location_id=? AND movement_kind='opening'",
                         (env_id, stock_item_id, location_id)).fetchone()
    if exists:
        return
    with tx(con):
        con.execute("INSERT INTO inventory_movements(stock_item_id,location_id,occurred_at_utc,movement_kind,"
                    "quantity_delta_base_units,reason,evidence_reference,actor_reference,idempotency_key,environment_id)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (stock_item_id, location_id, now_utc(), "opening", 0, "explicit zero opening",
                     "sandbox opening", actor, f"open:{env_id}:{stock_item_id}:{location_id}", env_id))


def count_stock_down(con, env_id, stock_item_id, location_id, counted_qty: int, by, reason="physical stock count"):
    """A person counted LESS than the ledger shows: one negative 'adjustment' movement for the difference.
    The ledger only lets stock RISE through goods receipts, so a higher count is refused here."""
    by = require_human(by, "count stock")
    if counted_qty < 0:
        raise InvalidInput("counted quantity cannot be negative")
    have = stock_on_hand(con, env_id, stock_item_id, location_id)
    if have is None:
        raise WorkflowError("stock is UNKNOWN (no opening yet); it can only be set by a goods receipt")
    delta = int(counted_qty) - int(have)
    if delta > 0:
        raise WorkflowError("stock can only rise through a goods receipt")
    if delta == 0:
        return 0
    with tx(con):
        con.execute("INSERT INTO inventory_movements(stock_item_id,location_id,occurred_at_utc,movement_kind,"
                    "quantity_delta_base_units,reason,evidence_reference,actor_reference,idempotency_key,environment_id)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (stock_item_id, location_id, now_utc(), "adjustment", delta, reason, f"count by {by}", by,
                     f"count:{env_id}:{stock_item_id}:{now_utc()}", env_id))
    return delta


def stock_on_hand(con, env_id, stock_item_id, location_id):
    """None = UNKNOWN (no opening record). Never treat unknown as zero."""
    has_open = con.execute("SELECT 1 FROM inventory_movements WHERE environment_id=? AND stock_item_id=? "
                           "AND location_id=? AND movement_kind='opening'",
                           (env_id, stock_item_id, location_id)).fetchone()
    if not has_open:
        return None
    return con.execute("SELECT COALESCE(SUM(quantity_delta_base_units),0) FROM inventory_movements "
                       "WHERE environment_id=? AND stock_item_id=? AND location_id=?",
                       (env_id, stock_item_id, location_id)).fetchone()[0]


def open_supply(con, env_id, stock_item_id) -> int:
    """Quantity already on its way: open PO lines (minus received) + purchase request lines not yet in a PO."""
    marks = ",".join("?" * len(OPEN_PO_STATUSES))
    po = con.execute(f"""SELECT COALESCE(SUM(pl.quantity_base_units - COALESCE(
                 (SELECT SUM(rl.accepted_quantity_base_units) FROM goods_receipt_lines rl
                  WHERE rl.purchase_order_line_id=pl.purchase_order_line_id),0)),0)
             FROM purchase_order_lines pl JOIN purchase_orders p USING(purchase_order_id)
             WHERE p.environment_id=? AND pl.stock_item_id=? AND p.status IN ({marks})""",
                     (env_id, stock_item_id, *OPEN_PO_STATUSES)).fetchone()[0]
    pr = con.execute("""SELECT COALESCE(SUM(l.requested_quantity_base_units),0)
             FROM purchase_request_lines l JOIN purchase_requests r USING(purchase_request_id)
             WHERE r.environment_id=? AND l.stock_item_id=? AND r.status IN ('draft','approved')
               AND NOT EXISTS (SELECT 1 FROM purchase_order_lines pl
                               WHERE pl.purchase_request_line_id=l.purchase_request_line_id)""",
                     (env_id, stock_item_id)).fetchone()[0]
    return po + pr


# ------------------------------------------------------------ recommendation + purchase request
def create_recommendation(con, env_id, rec_type, method_version, import_batch_id, evidence, proposal, actor):
    with tx(con):
        cur = con.execute("INSERT INTO recommendations(created_at_utc,recommendation_type,status,method_version,"
                          "evidence_import_batch_id,evidence_json,proposal_json,environment_id) VALUES (?,?,?,?,?,?,?,?)",
                          (now_utc(), rec_type, "draft", method_version, import_batch_id,
                           json.dumps(evidence, ensure_ascii=False), json.dumps(proposal, ensure_ascii=False), env_id))
        rec_id = cur.lastrowid
        con.execute("INSERT INTO recommendation_events(recommendation_id,event_at_utc,actor_reference,new_status,reason)"
                    " VALUES (?,?,?,?,?)", (rec_id, now_utc(), actor, "draft", "created by agent"))
    return rec_id


def create_purchase_request(con, env_id, rec_id, lines, actor) -> int:
    """lines: dicts with stock_item_id, qty, note, policy (dict). Created as DRAFT."""
    if not lines:
        raise WorkflowError("no lines")
    with tx(con):
        n = con.execute("SELECT COALESCE(MAX(purchase_request_id),0)+1 FROM purchase_requests").fetchone()[0]
        cur = con.execute("INSERT INTO purchase_requests(request_number,recommendation_id,requested_at_utc,"
                          "requested_by,status,environment_id) VALUES (?,?,?,?,?,?)",
                          (f"PR-{env_id}-{n:05d}", rec_id, now_utc(), actor, "draft", env_id))
        pr_id = cur.lastrowid
        for ln in lines:
            con.execute("INSERT INTO purchase_request_lines(purchase_request_id,stock_item_id,"
                        "requested_quantity_base_units,source_note,quantity_policy_json) VALUES (?,?,?,?,?)",
                        (pr_id, ln["stock_item_id"], int(ln["qty"]), ln.get("note"),
                         json.dumps(ln["policy"], ensure_ascii=False)))
    return pr_id


def decide_purchase_request(con, pr_id, approve: bool, by: str, note: str):
    """Human decision. The checker must be a different person from the maker."""
    require_human(by, "approve")
    pr = con.execute("SELECT * FROM purchase_requests WHERE purchase_request_id=?", (pr_id,)).fetchone()
    if pr is None:
        raise NotFound("purchase request not found")
    if pr["status"] != "draft":
        raise WorkflowError(f"request already {pr['status']}")
    if by == pr["requested_by"]:
        raise NotAllowed("maker and checker must be different people")
    status = "approved" if approve else "rejected"
    with tx(con):
        con.execute("UPDATE purchase_requests SET status=?,decision_note=?,decided_by=?,decided_at_utc=? "
                    "WHERE purchase_request_id=?", (status, note, by, now_utc(), pr_id))
        if pr["recommendation_id"]:
            con.execute("UPDATE recommendations SET status=? WHERE recommendation_id=?",
                        (status, pr["recommendation_id"]))
            con.execute("INSERT INTO recommendation_events(recommendation_id,event_at_utc,actor_reference,new_status,reason)"
                        " VALUES (?,?,?,?,?)", (pr["recommendation_id"], now_utc(), by, status, note))
    return status


# ------------------------------------------------------------ purchase orders
def create_purchase_orders(con, pr_id, sourcing_by_stock_item: dict, as_of: str, actor: str):
    """One DRAFT purchase order per supplier from an APPROVED purchase request.
    sourcing_by_stock_item[stock_item_id] = dict(supplier_id, rfq_id, price_piastres, price_basis,
                                                 lead_days, material, unit)"""
    pr = con.execute("SELECT * FROM purchase_requests WHERE purchase_request_id=?", (pr_id,)).fetchone()
    if pr is None or pr["status"] != "approved":
        raise WorkflowError("purchase request must be APPROVED before a purchase order is drafted")
    lines = con.execute("SELECT * FROM purchase_request_lines WHERE purchase_request_id=?", (pr_id,)).fetchall()
    ids = [l["purchase_request_line_id"] for l in lines]
    taken = {r[0] for r in con.execute(
        f"SELECT purchase_request_line_id FROM purchase_order_lines WHERE purchase_request_line_id IN ({','.join('?'*len(ids))})",
        ids)} if ids else set()
    by_supplier: dict[str, list] = {}
    for ln in lines:
        if ln["purchase_request_line_id"] in taken:
            continue
        s = sourcing_by_stock_item[ln["stock_item_id"]]
        by_supplier.setdefault(s["supplier_id"], []).append((ln, s))
    po_ids = []
    with tx(con):
        for supplier_id, items in by_supplier.items():
            n = con.execute("SELECT COALESCE(MAX(purchase_order_id),0)+1 FROM purchase_orders").fetchone()[0]
            cur = con.execute("INSERT INTO purchase_orders(po_number,supplier_id,created_at_utc,status,recommendation_id,"
                              "source_rfq_id,currency_code,environment_id) VALUES (?,?,?,?,?,?,?,?)",
                              (f"PO-{pr['environment_id']}-{n:05d}", supplier_id, now_utc(), "draft",
                               pr["recommendation_id"], items[0][1]["rfq_id"], "EGP", pr["environment_id"]))
            po_id = cur.lastrowid
            for i, (ln, s) in enumerate(items, 1):
                eta = (date.fromisoformat(as_of) + timedelta(days=int(s["lead_days"]))).isoformat()
                con.execute("INSERT INTO purchase_order_lines(purchase_order_id,line_number,material_reference,"
                            "quantity_base_units,base_unit_snapshot,quoted_price_piastres,stock_item_id,"
                            "purchase_request_line_id,price_basis_quantity_base_units,expected_delivery_date)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (po_id, i, f"MAT:{s['material']}", ln["requested_quantity_base_units"], s["unit"],
                             int(s["price_piastres"]), ln["stock_item_id"], ln["purchase_request_line_id"],
                             int(s["price_basis"]), eta))
            con.execute("INSERT INTO purchase_order_events(purchase_order_id,event_at_utc,actor_reference,new_status,reason)"
                        " VALUES (?,?,?,?,?)", (po_id, now_utc(), actor, "draft", f"drafted from {pr['request_number']}"))
            po_ids.append(po_id)
    return po_ids


def _po_status_change(con, po_id, new_status, by, reason, allowed_from, checker_must_differ=False, at=None):
    if new_status in ("approved", "sent"):
        require_human(by, "approve" if new_status == "approved" else "send")
    po = con.execute("SELECT * FROM purchase_orders WHERE purchase_order_id=?", (po_id,)).fetchone()
    if po is None:
        raise NotFound("purchase order not found")
    if po["status"] not in allowed_from:
        raise WorkflowError(f"purchase order is {po['status']}; expected {allowed_from}")
    if checker_must_differ:
        maker = con.execute("SELECT actor_reference FROM purchase_order_events WHERE purchase_order_id=? "
                            "AND new_status='draft' ORDER BY event_id LIMIT 1", (po_id,)).fetchone()[0]
        if by == maker:
            raise NotAllowed("maker and checker must be different people")
    with tx(con):
        con.execute("UPDATE purchase_orders SET status=? WHERE purchase_order_id=?", (new_status, po_id))
        con.execute("INSERT INTO purchase_order_events(purchase_order_id,event_at_utc,actor_reference,new_status,reason)"
                    " VALUES (?,?,?,?,?)", (po_id, now_utc(), by, new_status, reason))


def cancel_purchase_order(con, po_id, by, reason):
    require_human(by, "cancel")
    _po_status_change(con, po_id, "cancelled", by, reason, ("draft", "approved", "sent"))


def approve_purchase_order(con, po_id, by, note="approved"):
    _po_status_change(con, po_id, "approved", by, note, ("draft",), checker_must_differ=True)


def send_purchase_order_simulated(con, po_id, by):
    """SIMULATED send: records the status and an audit event. Nothing is transmitted anywhere."""
    _po_status_change(con, po_id, "sent", by, "SIMULATED SEND - no external transmission", ("approved",))


def mark_purchase_order_sent(con, po_id, by, reason):
    """Status change after the PO message was handed to the mailer (reason says email / dry run / manual)."""
    _po_status_change(con, po_id, "sent", by, reason, ("approved",))


def _received(con, po_line_id) -> int:
    return con.execute("SELECT COALESCE(SUM(accepted_quantity_base_units),0) FROM goods_receipt_lines "
                       "WHERE purchase_order_line_id=?", (po_line_id,)).fetchone()[0]


def po_sent_date(con, po_id):
    """Business date the PO was sent: the tracking 'sent' event (carries the simulation clock), else the audit event."""
    try:
        r = con.execute("SELECT event_at_utc FROM ext_shipment_events WHERE purchase_order_id=? AND status='sent' "
                        "ORDER BY event_at_utc, event_id LIMIT 1", (po_id,)).fetchone()
    except Exception:                               # ext tables not created (plain v1 use)
        r = None
    return r[0][:10] if r else None


def receive_purchase_order(con, po_id, location_id, by, accepted: dict | None = None, delivery_ref="SIM-DELIVERY",
                           received_on=None, record_lead_time=True):
    """Goods receipt. accepted = {po_line_id: qty}; default = everything still open. PARTIAL receipts are allowed:
    the PO becomes partially_received and stays open for the rest. Receiving more than is still open is refused.
    Stock rises only through ledger movements (one 'receipt' movement per line). The ledger refuses backdated
    movements, so movements carry the real time; received_on (business date) is kept in ext_receipt_dates.
    When a line is complete, its actual lead time (received_on - sent date) is stored for planning."""
    po = con.execute("SELECT * FROM purchase_orders WHERE purchase_order_id=?", (po_id,)).fetchone()
    if po is None:
        raise NotFound("purchase order not found")
    if po["status"] not in ("sent", "partially_received"):
        raise WorkflowError(f"purchase order is {po['status']}; it must be sent before receiving")
    lines = con.execute("SELECT * FROM purchase_order_lines WHERE purchase_order_id=?", (po_id,)).fetchall()
    by_id = {l["purchase_order_line_id"]: l for l in lines}
    unknown = [k for k in (accepted or {}) if k not in by_id]
    if unknown:
        raise InvalidInput(f"lines {unknown} are not on {po['po_number']}")
    plan = []
    for ln in lines:
        already = _received(con, ln["purchase_order_line_id"])
        remaining = ln["quantity_base_units"] - already
        qty = (accepted or {}).get(ln["purchase_order_line_id"], remaining if accepted is None else 0)
        if qty < 0:
            raise InvalidInput("received quantity cannot be negative")
        if qty > remaining:
            raise InvalidInput(f"line {ln['purchase_order_line_id']}: receiving {qty} but only {remaining} is still open")
        if qty > 0:
            plan.append((ln, int(qty), already))
    if not plan:
        raise WorkflowError("nothing to receive")
    at = business_ts(received_on)
    payload = json.dumps([(l["purchase_order_line_id"], q) for l, q, _ in plan], sort_keys=True)
    sha = hashlib.sha256(f"{po_id}:{payload}:{already_total(con, po_id)}".encode()).hexdigest()
    sent_date = po_sent_date(con, po_id) if record_lead_time else None
    with tx(con):
        cur = con.execute("INSERT INTO goods_receipts(purchase_order_id,received_at_utc,received_by,status,"
                          "idempotency_key,delivery_reference,environment_id,request_sha256) VALUES (?,?,?,?,?,?,?,?)",
                          (po_id, now_utc(), by, "draft", f"recv:{po_id}:{sha[:16]}", delivery_ref,
                           po["environment_id"], sha))
        gr_id = cur.lastrowid
        for ln, qty, _ in plan:
            c2 = con.execute("INSERT INTO goods_receipt_lines(goods_receipt_id,purchase_order_line_id,"
                             "accepted_quantity_base_units,rejected_quantity_base_units,location_id) VALUES (?,?,?,?,?)",
                             (gr_id, ln["purchase_order_line_id"], qty, 0, location_id))
            con.execute("INSERT INTO inventory_movements(stock_item_id,location_id,occurred_at_utc,movement_kind,"
                        "quantity_delta_base_units,receipt_line_id,reason,evidence_reference,actor_reference,"
                        "idempotency_key,environment_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (ln["stock_item_id"], location_id, now_utc(), "receipt", qty, c2.lastrowid,
                         "simulated goods receipt", f"GR:{gr_id}", by, f"mv:{gr_id}:{c2.lastrowid}",
                         po["environment_id"]))
        con.execute("UPDATE goods_receipts SET status='posted' WHERE goods_receipt_id=?", (gr_id,))
        if record_lead_time:
            con.execute("INSERT INTO ext_receipt_dates(goods_receipt_id,purchase_order_id,receipt_date,partial,recorded_by,"
                        "recorded_at_utc) VALUES (?,?,?,?,?,?)", (gr_id, po_id, at[:10], 0, by, now_utc()))
        full = True
        for l in lines:
            done = _received(con, l["purchase_order_line_id"])
            complete = done >= l["quantity_base_units"]
            full = full and complete
            if complete and sent_date and any(p[0]["purchase_order_line_id"] == l["purchase_order_line_id"] for p in plan):
                days = (date.fromisoformat(at[:10]) - date.fromisoformat(sent_date)).days
                con.execute("INSERT OR IGNORE INTO ext_actual_lead_times(environment_id,purchase_order_id,"
                            "purchase_order_line_id,supplier_id,material,sent_date,receipt_date,lead_days,recorded_by,"
                            "recorded_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (po["environment_id"], po_id, l["purchase_order_line_id"], po["supplier_id"],
                             l["material_reference"].removeprefix("MAT:"), sent_date, at[:10], max(0, days), by,
                             now_utc()))
        new_status = "received" if full else "partially_received"
        if record_lead_time and not full:
            con.execute("UPDATE ext_receipt_dates SET partial=1 WHERE goods_receipt_id=?", (gr_id,))
        con.execute("UPDATE purchase_orders SET status=? WHERE purchase_order_id=?", (new_status, po_id))
        con.execute("INSERT INTO purchase_order_events(purchase_order_id,event_at_utc,actor_reference,new_status,reason)"
                    " VALUES (?,?,?,?,?)", (po_id, now_utc(), by, new_status,
                                            f"goods receipt {gr_id}" + ("" if full else " (partial)")))
    return gr_id


def already_total(con, po_id) -> int:
    return con.execute("SELECT COALESCE(SUM(g.accepted_quantity_base_units),0) FROM goods_receipt_lines g JOIN "
                       "purchase_order_lines l USING(purchase_order_line_id) WHERE l.purchase_order_id=?",
                       (po_id,)).fetchone()[0]


# ------------------------------------------------------------ open supply with ETAs
def open_supply_detail(con, env_id, stock_item_id) -> list[dict]:
    """Every open quantity on its way, with its ETA. PO lines: current ETA (supplier update) or the promised date.
    Purchase-request lines not yet in a PO have no ETA (eta None) and always count as cover, so a rerun never
    duplicates a request."""
    marks = ",".join("?" * len(OPEN_PO_STATUSES))
    out = []
    try:
        eta_sql = "COALESCE((SELECT current_eta FROM ext_po_line_status s WHERE s.purchase_order_line_id=pl.purchase_order_line_id), pl.expected_delivery_date)"
        con.execute("SELECT 1 FROM ext_po_line_status LIMIT 1")
    except Exception:
        eta_sql = "pl.expected_delivery_date"
    for r in con.execute(f"""SELECT p.purchase_order_id, p.po_number, p.supplier_id,
                 pl.quantity_base_units - COALESCE((SELECT SUM(rl.accepted_quantity_base_units) FROM goods_receipt_lines rl
                  WHERE rl.purchase_order_line_id=pl.purchase_order_line_id),0) AS qty, {eta_sql} AS eta
             FROM purchase_order_lines pl JOIN purchase_orders p USING(purchase_order_id)
             WHERE p.environment_id=? AND pl.stock_item_id=? AND p.status IN ({marks})""",
                         (env_id, stock_item_id, *OPEN_PO_STATUSES)):
        if r["qty"] > 0:
            out.append(dict(source="po", po_id=r["purchase_order_id"], po_number=r["po_number"],
                            supplier_id=r["supplier_id"], qty=r["qty"], eta=r["eta"]))
    pr = con.execute("""SELECT COALESCE(SUM(l.requested_quantity_base_units),0)
             FROM purchase_request_lines l JOIN purchase_requests r USING(purchase_request_id)
             WHERE r.environment_id=? AND l.stock_item_id=? AND r.status IN ('draft','approved')
               AND NOT EXISTS (SELECT 1 FROM purchase_order_lines pl
                               WHERE pl.purchase_request_line_id=l.purchase_request_line_id)""",
                     (env_id, stock_item_id)).fetchone()[0]
    if pr:
        out.append(dict(source="purchase_request", po_id=None, po_number=None, supplier_id=None, qty=pr, eta=None))
    return out


# ------------------------------------------------------------ PO line status (confirmed qty, promised date, ETA)
def set_po_line_status(con, po_id, by, line_id=None, confirmed_qty=None, promised_date=None, current_eta=None):
    """Upsert for one line (or every line of the PO when line_id is None). Only given fields change."""
    po = con.execute("SELECT * FROM purchase_orders WHERE purchase_order_id=?", (po_id,)).fetchone()
    if po is None:
        raise NotFound("purchase order not found")
    lines = con.execute("SELECT purchase_order_line_id, quantity_base_units, expected_delivery_date FROM "
                        "purchase_order_lines WHERE purchase_order_id=?" + (" AND purchase_order_line_id=?" if line_id else ""),
                        (po_id, line_id) if line_id else (po_id,)).fetchall()
    if line_id and not lines:
        raise InvalidInput(f"line {line_id} is not on {po['po_number']}")
    for d in (promised_date, current_eta):
        if d is not None:
            try:
                date.fromisoformat(d)
            except ValueError:
                raise InvalidInput(f"not a date (YYYY-MM-DD): {d}")
    if confirmed_qty is not None and confirmed_qty < 0:
        raise InvalidInput("confirmed quantity cannot be negative")
    for l in lines:
        con.execute("""INSERT INTO ext_po_line_status(purchase_order_line_id,purchase_order_id,environment_id,confirmed_qty,
                         promised_date,current_eta,updated_by,updated_at_utc) VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(purchase_order_line_id) DO UPDATE SET
                         confirmed_qty=COALESCE(?, confirmed_qty),
                         promised_date=COALESCE(?, promised_date),
                         current_eta=COALESCE(?, current_eta),
                         updated_by=excluded.updated_by, updated_at_utc=excluded.updated_at_utc""",
                    (l["purchase_order_line_id"], po_id, po["environment_id"], confirmed_qty,
                     promised_date or l["expected_delivery_date"], current_eta or promised_date or l["expected_delivery_date"],
                     by, now_utc(), confirmed_qty, promised_date, current_eta))   # update: only the given fields


# ------------------------------------------------------------ RFQ state machine (v3)
RFQ_FLOW = {
    "draft":            {"pending_approval", "cancelled"},
    "pending_approval": {"approved", "draft", "cancelled"},
    "approved":         {"sent", "pending_approval", "cancelled"},     # -> pending_approval: approval void (edited)
    "sent":             {"quote_received", "replied_needs_review", "declined", "no_response", "bounced", "cancelled"},
    "no_response":      {"quote_received", "replied_needs_review", "declined", "bounced", "cancelled"},  # late reply ok
    "replied_needs_review": {"quote_received", "declined", "cancelled"},  # a person checks the reply / draft quote
    "quote_received":   set(),
    "declined":         set(),
    "bounced":          {"cancelled"},      # never re-sent: a resend is a NEW RFQ with a new approval (rfq.redo)
    "cancelled":        set(),
}
RFQ_OPEN = ("draft", "pending_approval", "approved", "sent", "quote_received", "replied_needs_review")
RFQ_HASHED = ("channel", "recipient", "language", "subject", "body", "subject_en", "body_en", "subject_ar", "body_ar")


def rfq_message_hash(r) -> str:
    """Fingerprint of everything that decides what leaves the building: channel, recipient, both texts."""
    keys = r.keys() if hasattr(r, "keys") else r
    payload = json.dumps([r[k] if k in keys else None for k in RFQ_HASHED], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_rfq(con, rfq_id):
    r = con.execute("SELECT * FROM ext_rfqs WHERE rfq_id=?", (rfq_id,)).fetchone()
    if r is None:
        raise NotFound("RFQ not found")
    return r


def _rfq_move(con, r, new, by, reason, **cols):
    """Change status (must be a legal step), set extra columns, write the audit event. Caller holds the transaction."""
    if new != r["status"] and new not in RFQ_FLOW[r["status"]]:
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; cannot go to {new}")
    sets = ", ".join(f"{k}=?" for k in ("status", *cols))
    con.execute(f"UPDATE ext_rfqs SET {sets} WHERE rfq_id=?", (new, *cols.values(), r["rfq_id"]))
    con.execute("INSERT INTO ext_rfq_events(rfq_id,event_at_utc,actor,old_status,new_status,reason) VALUES (?,?,?,?,?,?)",
                (r["rfq_id"], now_utc(), by, r["status"], new, reason))


def rfq_submit(con, rfq_id, by, note="submitted for approval"):
    r = get_rfq(con, rfq_id)
    with tx(con):
        _rfq_move(con, r, "pending_approval", by, note)


def rfq_approve(con, rfq_id, by, note="approved to send"):
    """A person other than the creator (and other than the last editor) approves the exact text."""
    by = require_human(by, "approve")
    r = get_rfq(con, rfq_id)
    if r["status"] != "pending_approval":
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; only an RFQ pending approval can be approved")
    if by == r["created_by"]:
        raise NotAllowed("maker and checker must be different people (you created this RFQ)")
    if r["updated_by"] and by == r["updated_by"]:
        raise NotAllowed("maker and checker must be different people (you edited this RFQ)")
    h = rfq_message_hash(r)
    with tx(con):
        _rfq_move(con, r, "approved", by, note, approved_by=by, approved_at_utc=now_utc(), approved_hash=h,
                  message_hash=h)


def rfq_edit(con, rfq_id, by, changes: dict, validate=None):
    """Edit text / recipient / channel / language. Editing an APPROVED RFQ voids the approval (back to pending)."""
    allowed = {"subject_en", "body_en", "subject_ar", "body_ar", "language", "recipient", "channel"}
    bad = set(changes) - allowed
    if bad:
        raise InvalidInput(f"cannot edit {sorted(bad)}")
    r = get_rfq(con, rfq_id)
    if r["status"] not in ("draft", "pending_approval", "approved"):
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; it can no longer be edited")
    row = dict(r)
    row.update({k: v for k, v in changes.items() if v is not None})
    if row["language"] not in ("en", "ar"):
        raise InvalidInput("language must be en or ar")
    if row["channel"] not in ("email", "whatsapp", "web_form", "manual"):
        raise InvalidInput("channel must be email, whatsapp, web_form or manual")
    row["subject"], row["body"] = row[f"subject_{row['language']}"], row[f"body_{row['language']}"]
    if not row["subject"] or not row["body"]:
        raise InvalidInput(f"no {row['language']} text to send")
    if validate:
        for lang in ("en", "ar"):
            problems = validate(row[f"body_{lang}"] or "", lang)
            if problems:
                raise InvalidInput(f"{lang} text refused: " + "; ".join(problems))
    new_hash = rfq_message_hash(row)
    if new_hash == r["message_hash"]:
        return r["status"]                           # nothing changed
    cols = {k: row[k] for k in ("subject_en", "body_en", "subject_ar", "body_ar", "language", "recipient", "channel",
                                "subject", "body")}
    cols.update(message_hash=new_hash, updated_by=by, updated_at_utc=now_utc(), body_source="edited")
    with tx(con):
        if r["status"] == "approved":
            cols.update(approved_by=None, approved_at_utc=None, approved_hash=None)
            _rfq_move(con, r, "pending_approval", by, f"approval by {r['approved_by']} VOID: text edited after approval",
                      **cols)
            return "pending_approval"
        _rfq_move(con, r, r["status"], by, "edited", **cols)
    return r["status"]


def rfq_hash_unchanged(r) -> bool:
    return bool(r["approved_hash"]) and rfq_message_hash(r) == r["approved_hash"]


def rfq_send_gate(con, rfq_id, by):
    """Every check before anything may leave: a person, status approved, never sent before, text unchanged."""
    by = require_human(by, "send")
    r = get_rfq(con, rfq_id)
    if r["status"] != "approved":
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; it must be approved before sending"
                            + (" (a second send needs a new RFQ and a new approval)" if r["sent_at_utc"] else ""))
    if r["sent_at_utc"]:
        raise WorkflowError(f"RFQ {r['rfq_number']} was already sent; a second send needs a new approval")
    if r["send_started_at_utc"]:
        raise WorkflowError(f"RFQ {r['rfq_number']}: a send started at {r['send_started_at_utc']} and did not finish "
                            "(crash or lost connection). It may have reached the supplier. A person checks the Sent "
                            "folder, then either marks it sent (rfq-mark-sent) or clears the attempt (rfq-send-reset)")
    if not rfq_hash_unchanged(r):
        with tx(con):
            _rfq_move(con, r, "pending_approval", by, "approval VOID: message changed since approval (hash mismatch)",
                      approved_by=None, approved_at_utc=None, approved_hash=None, message_hash=rfq_message_hash(r))
        raise WorkflowError(f"RFQ {r['rfq_number']}: the message changed after approval; approval is void, approve again")
    return r


def rfq_mark_sent(con, rfq_id, by, mode, sent_to, sent_on=None, reason="sent", message_id=None):
    by = require_human(by, "send")
    r = get_rfq(con, rfq_id)
    if r["status"] != "approved":
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; it must be approved")
    with tx(con):
        _rfq_move(con, r, "sent", by, reason, sent_by=by, sent_at_utc=business_ts(sent_on), send_mode=mode,
                  sent_to=sent_to, send_started_at_utc=None, message_id=message_id or r["message_id"])


def rfq_send_started(con, rfq_id, by, message_id=None):
    """Written (and committed) just BEFORE a real transmission. If the process dies after the email left but before
    rfq_mark_sent, the gate refuses a second send until a person checks (no double email to a supplier)."""
    r = get_rfq(con, rfq_id)
    with tx(con):
        _rfq_move(con, r, r["status"], by, "send started", send_started_at_utc=now_utc(), message_id=message_id)


def rfq_send_failed(con, rfq_id, by, reason):
    """The mail server refused before accepting the message: nothing left, the RFQ stays approved."""
    r = get_rfq(con, rfq_id)
    with tx(con):
        _rfq_move(con, r, r["status"], by, f"send failed, nothing delivered: {reason}"[:500], send_started_at_utc=None)


def rfq_send_reset(con, rfq_id, by, note):
    """A person checked the Sent folder: the email did NOT leave. Clears the stuck attempt (audit event kept)."""
    by = require_human(by, "clear a send attempt")
    r = get_rfq(con, rfq_id)
    if r["status"] != "approved" or not r["send_started_at_utc"]:
        raise WorkflowError(f"RFQ {r['rfq_number']} has no unfinished send attempt")
    with tx(con):
        _rfq_move(con, r, "approved", by, f"unfinished send cleared by {by}: {note}", send_started_at_utc=None)


def rfq_mark_bounced(con, rfq_id, by, reason):
    """Delivery failed (bounce email). Never re-sent automatically."""
    r = get_rfq(con, rfq_id)
    if r["status"] == "bounced":
        return "bounced"
    with tx(con):
        _rfq_move(con, r, "bounced", by, f"delivery failed: {reason}"[:500], bounce_reason=reason[:500])
    return "bounced"


def rfq_record_reply(con, rfq_id, by, declined=False, reason="reply received", needs_review=False):
    """sent / no_response -> quote_received, replied_needs_review (a person must look) or declined.
    A second reply leaves a final status as it is."""
    r = get_rfq(con, rfq_id)
    new = "declined" if declined else "replied_needs_review" if needs_review else "quote_received"
    if r["status"] == "replied_needs_review" and new == "quote_received":
        with tx(con):
            _rfq_move(con, r, new, by, reason, last_reply_at_utc=now_utc())
        return new
    if r["status"] in (new, "quote_received", "replied_needs_review"):
        with tx(con):
            con.execute("INSERT INTO ext_rfq_events(rfq_id,event_at_utc,actor,old_status,new_status,reason) "
                        "VALUES (?,?,?,?,?,?)", (rfq_id, now_utc(), by, r["status"], r["status"], reason))
        return r["status"]
    if r["status"] not in ("sent", "no_response"):
        raise WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; a reply can only be recorded after it was sent")
    with tx(con):
        _rfq_move(con, r, new, by, reason, last_reply_at_utc=now_utc())
    return new


def rfq_mark_no_response(con, rfq_id, by, reason):
    r = get_rfq(con, rfq_id)
    with tx(con):
        _rfq_move(con, r, "no_response", by, reason)


def rfq_cancel(con, rfq_id, by, reason="cancelled"):
    by = require_human(by, "cancel")
    r = get_rfq(con, rfq_id)
    with tx(con):
        _rfq_move(con, r, "cancelled", by, reason)
