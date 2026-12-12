import hashlib, json, math, os, shutil, sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import planning as pl, workflow as wf, drafter
from agent import ReplenishmentAgent
from config import Config

SOURCE_DB = os.environ.get("SOURCE_DB", os.path.join(
    os.path.dirname(__file__), "..", "smart_supply_chain_simulation_v5_recovered_review1.db"))
SEALED = ["commercial_order_history", "product_bom_snapshots", "products", "procurement_rfq_history",
          "suppliers", "production_shift_history", "inventory_snapshot_history"]


@pytest.fixture()
def db(tmp_path):
    p = tmp_path / "work.db"
    shutil.copy(SOURCE_DB, p)
    return str(p)


@pytest.fixture()
def agent(db):
    return ReplenishmentAgent(Config(db_path=db))


def table_hash(con, table):
    h = hashlib.sha256()
    for row in con.execute(f"SELECT * FROM {table} ORDER BY 1"):
        h.update(repr(tuple(row)).encode())
    return h.hexdigest()


# ------------------------------------------------------------------ math (no database writes)
def test_bom_grams_match_hand_calculation(agent):
    bom, _ = pl.build_bom(agent.con, agent.cfg.aliases)
    r = agent.con.execute("""SELECT b.item_code, b.chemical_gradients_json, p.nominal_size_value_unverified s,
                                    p.size_unit u, p.specific_gravity_observed sg
                             FROM product_bom_snapshots b JOIN products p USING(item_code)
                             WHERE p.size_unit IS NOT NULL LIMIT 1""").fetchone()
    mass = r["s"] * (r["sg"] if r["u"] == "ml" else 1.0)
    shares = json.loads(r["chemical_gradients_json"])
    got = bom[(bom.item_code == r["item_code"]) & (bom.kind == "chemical")]
    assert math.isclose(got.qty_per_unit.sum(), sum(shares.values()) * mass, rel_tol=1e-9)
    assert math.isclose(sum(shares.values()), 1.0, abs_tol=1e-6)      # shares add up to 100%


def test_alias_merges_two_names_into_one_material(agent):
    bom, _ = pl.build_bom(agent.con, agent.cfg.aliases)
    assert "Sodium_Chloride_Pure" not in set(bom.material)
    assert "Sodium_Chloride" in set(bom.material)


def test_weekly_uses_only_complete_weeks(agent):
    w = pl.weekly_units(agent.con, agent.as_of)
    assert all(d.weekday() == 0 for d in w.index)                      # all Mondays
    assert w.index.max() + pd.Timedelta(days=6) <= pd.Timestamp(agent.as_of)


def _series(vals):
    return pd.Series(vals, index=pd.date_range("2026-01-05", periods=len(vals), freq="7D"))


def _src(**kw):
    base = dict(supplier_id="S1", supplier_name="Test Co", payment_terms="30", rfq_id=1,
                price_piastres=10000, price_min=8000, price_max=12000, moq_rfq_units=100.0,
                lead_mean=7.0, lead_sd=0.0)
    base.update(kw)
    return base


POLICY = dict(window_weeks=4, sigma_weeks=4, service_level_z=1.645, review_days=7)


def test_reorder_point_and_order_quantity():
    # constant 7000 g/week -> 1000 g/day, no variability -> safety stock 0
    a = pl.assess_material("X", "chemical", _series([7000] * 8), _src(), stock=5000, open_supply=0,
                           policy=POLICY, as_of="2026-06-30")
    assert math.isclose(a.mu_day, 1000.0) and a.safety_stock == 0 and a.lead_days == 7
    assert math.isclose(a.rop, 7000.0)
    assert a.status == "ALERT" and a.severity == "critical"            # 5 days of cover < 7 days lead time
    # target = 1000*(7+7) = 14000; shortfall = 9000; MOQ = 100 kg = 100000 g -> one MOQ
    assert a.moq_base == 100000 and a.order_qty == 100000
    assert a.est_cost_egp == round(100000 / 1000 * 10000 / 100, 2)     # 100 kg * 100 EGP/kg = 10,000 EGP


def test_safety_stock_formula():
    s = _series([6000, 8000] * 4)
    a = pl.assess_material("X", "chemical", s, _src(lead_mean=9.0, lead_sd=1.0), stock=1e9, open_supply=0,
                           policy=POLICY, as_of="2026-06-30")
    sig_d = s.tail(4).std(ddof=1) / math.sqrt(7)
    expect = 1.645 * math.sqrt(9 * sig_d ** 2 + (a.mu_day * 1.0) ** 2)
    assert math.isclose(a.safety_stock, expect, rel_tol=1e-9)
    assert a.status == "OK"


def test_enough_stock_means_no_alert():
    a = pl.assess_material("X", "chemical", _series([7000] * 8), _src(), stock=50000, open_supply=0,
                           policy=POLICY, as_of="2026-06-30")
    assert a.status == "OK" and a.order_qty == 0


def test_open_supply_prevents_double_ordering():
    kw = dict(policy=POLICY, as_of="2026-06-30")
    low = pl.assess_material("X", "chemical", _series([7000] * 8), _src(), stock=5000, open_supply=0, **kw)
    cov = pl.assess_material("X", "chemical", _series([7000] * 8), _src(), stock=5000, open_supply=100000, **kw)
    assert low.status == "ALERT" and cov.status == "OK"


def test_unknown_stock_is_not_treated_as_zero():
    a = pl.assess_material("X", "chemical", _series([7000] * 8), _src(), stock=None, open_supply=0,
                           policy=POLICY, as_of="2026-06-30")
    assert a.status == "STOCK_UNKNOWN" and a.order_qty == 0


def test_material_without_supplier_history_is_flagged_not_ordered():
    a = pl.assess_material("X", "chemical", _series([7000] * 8), None, stock=0, open_supply=0,
                           policy=POLICY, as_of="2026-06-30")
    assert a.status == "NO_SUPPLIER" and a.order_qty == 0


# ------------------------------------------------------------------ workflow and guardrails
def test_run_before_stock_exists_creates_nothing(agent):
    res = agent.run()
    assert not res["alerts"] and res["purchase_request_id"] is None
    assert len(res["unknown_stock"]) > 0
    assert agent.con.execute("SELECT COUNT(*) FROM purchase_requests WHERE environment_id=?",
                             (agent.env_id,)).fetchone()[0] == 0


def test_full_flow_with_human_gates(agent):
    agent.seed_demo_stock()
    res = agent.run()
    assert res["alerts"] and res["purchase_request_id"]
    pr = res["purchase_request_id"]
    row = agent.con.execute("SELECT status, requested_by FROM purchase_requests WHERE purchase_request_id=?",
                            (pr,)).fetchone()
    assert row["status"] == "draft" and row["requested_by"] == agent.cfg.agent_actor
    n_lines = agent.con.execute("SELECT COUNT(*) FROM purchase_request_lines WHERE purchase_request_id=?",
                                (pr,)).fetchone()[0]
    assert n_lines == len(res["alerts"])

    with pytest.raises(wf.WorkflowError):                       # no PO before approval
        agent.make_purchase_orders(pr)
    with pytest.raises(wf.WorkflowError):                       # maker cannot approve own request
        agent.approve_request(pr, by=agent.cfg.agent_actor)
    assert agent.approve_request(pr, by="procurement_manager") == "approved"
    with pytest.raises(wf.WorkflowError):                       # cannot decide twice
        agent.approve_request(pr, by="someone_else")

    pos = agent.make_purchase_orders(pr)
    assert len(pos) == len({a.supplier_id for a in res["alerts"]})      # one PO per supplier
    assert agent.make_purchase_orders(pr) == []                         # no duplicate POs
    po = pos[0]
    with pytest.raises(wf.WorkflowError):                       # not sent before approved
        wf.send_purchase_order_simulated(agent.con, po, "finance_checker")
    with pytest.raises(wf.WorkflowError):                       # maker cannot approve own PO
        wf.approve_purchase_order(agent.con, po, agent.cfg.agent_actor)
    wf.approve_purchase_order(agent.con, po, "finance_checker")
    wf.send_purchase_order_simulated(agent.con, po, "finance_checker")
    st = agent.con.execute("SELECT status FROM purchase_orders WHERE purchase_order_id=?", (po,)).fetchone()[0]
    assert st == "sent"
    reason = agent.con.execute("SELECT reason FROM purchase_order_events WHERE purchase_order_id=? "
                               "ORDER BY event_id DESC LIMIT 1", (po,)).fetchone()[0]
    assert "SIMULATED" in reason


def test_rerun_does_not_duplicate_requests(agent):
    agent.seed_demo_stock()
    first = agent.run()
    second = agent.run()
    assert first["alerts"] and not second["alerts"] and second["purchase_request_id"] is None
    assert agent.con.execute("SELECT COUNT(*) FROM recommendations WHERE environment_id=? AND "
                             "recommendation_type='replenishment_alert'", (agent.env_id,)).fetchone()[0] == 1


def test_receipt_raises_stock_and_clears_alert(agent):
    agent.seed_demo_stock()
    res = agent.run()
    pr = res["purchase_request_id"]
    agent.approve_request(pr, by="procurement_manager")
    pos = agent.make_purchase_orders(pr)
    for po in pos:
        wf.approve_purchase_order(agent.con, po, "finance_checker")
        wf.send_purchase_order_simulated(agent.con, po, "finance_checker")
    first = res["alerts"][0]
    sid = agent._stock_item(first.material)
    before = wf.stock_on_hand(agent.con, agent.env_id, sid, agent.loc_id)
    for po in pos:
        wf.receive_purchase_order(agent.con, po, agent.loc_id, "warehouse_user")
    after = wf.stock_on_hand(agent.con, agent.env_id, sid, agent.loc_id)
    assert after == before + first.order_qty
    states = {p: agent.con.execute("SELECT status FROM purchase_orders WHERE purchase_order_id=?", (p,)).fetchone()[0]
              for p in pos}
    assert set(states.values()) == {"received"}
    assert not agent.run()["alerts"]


def test_database_refuses_negative_stock_and_nonzero_opening(agent):
    sid = wf.ensure_stock_item(agent.con, "TEST_MAT", "chemical", "g")
    wf.ensure_opening(agent.con, agent.env_id, sid, agent.loc_id, "tester")
    assert wf.stock_on_hand(agent.con, agent.env_id, sid, agent.loc_id) == 0
    with pytest.raises(Exception):
        agent.con.execute("INSERT INTO inventory_movements(stock_item_id,location_id,occurred_at_utc,movement_kind,"
                          "quantity_delta_base_units,reason,evidence_reference,actor_reference,idempotency_key,environment_id)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (sid, agent.loc_id, "2099-01-01T00:00:00Z", "issue", -5, "x", "x", "t", "k1", agent.env_id))


def test_history_tables_are_never_modified(db):
    import sqlite3
    con = sqlite3.connect(db)
    before = {t: table_hash(con, t) for t in SEALED}
    con.close()
    ag = ReplenishmentAgent(Config(db_path=db))
    ag.seed_demo_stock()
    res = ag.run()
    ag.approve_request(res["purchase_request_id"], by="procurement_manager")
    ag.make_purchase_orders(res["purchase_request_id"])
    con = sqlite3.connect(db)
    assert {t: table_hash(con, t) for t in SEALED} == before


def test_every_agent_row_is_in_its_own_environment(agent):
    agent.seed_demo_stock()
    agent.run()
    for table in ("recommendations", "purchase_requests", "purchase_orders", "inventory_movements", "goods_receipts"):
        bad = agent.con.execute(f"SELECT COUNT(*) FROM {table} WHERE environment_id IS NOT ? "
                                "AND environment_id IN (SELECT environment_id FROM simulation_environments WHERE name IN ('exp1','exp2'))",
                                (agent.env_id,)).fetchone()[0]
        assert bad == 0       # nothing leaked into the team's test environments


# ------------------------------------------------------------------ drafter guardrails
LINES = [dict(material="Glycerin_BP_99.5", qty=500000, unit="g", needed_by="2026-07-08")]


def test_template_has_no_price_and_states_no_commitment():
    t = drafter.template_message("Supplier A", "PR-3-00002", LINES, "en")
    assert "500 kg" in t and "does not commit" in t and "EGP" not in t
    ar = drafter.template_message("Supplier A", "PR-3-00002", LINES, "ar")
    assert "500 كجم" in ar and "التزامًا" in ar


def test_llm_text_with_invented_number_is_rejected():
    base = drafter.template_message("Supplier A", "PR-3-00002", LINES, "en")
    text, src = drafter.draft_message("Supplier A", "PR-3-00002", LINES, "en",
                                      llm=lambda p: base + "\nWe can offer a 15% discount if you ship 900 kg.")
    assert src == "template" and "15%" not in text


def test_faithful_llm_rewrite_is_accepted():
    ok = ("Hello Supplier A, for request PR-3-00002 please send your price, lead time and MOQ for "
          "Glycerin_BP_99.5, 500 kg, needed by 2026-07-08. This is only a draft quote request.")
    text, src = drafter.draft_message("Supplier A", "PR-3-00002", LINES, "en", llm=lambda p: ok)
    assert src == "llm" and text == ok


def test_llm_failure_falls_back_to_template():
    def boom(prompt):
        raise RuntimeError("network down")
    text, src = drafter.draft_message("Supplier A", "PR-3-00002", LINES, "en", llm=boom)
    assert src == "template" and "500 kg" in text


# ==================================================================== v3: permission-gated RFQs, quotes, deliveries
import subprocess
from datetime import date, timedelta

import quotes as qt
import rfq as rq
import store
import tracking as tr
from mailer import Mailer
from sender import RFQSender

BUYER, MANAGER, WAREHOUSE = "sara_buyer", "omar_manager", "wael_warehouse"


@pytest.fixture()
def v3(tmp_path):
    """Seeded sandbox with a draft purchase request and RFQs pending approval. Nothing can leave: simulated mode."""
    p = tmp_path / "work.db"
    shutil.copy(SOURCE_DB, p)
    msg = dict(mode="dry_run", send_mode="simulated", outbox_dir=str(tmp_path / "outbox"),
               inbox_dir=str(tmp_path / "inbox"), recipient_allowlist=[], alerts=dict(email_to=[]))
    contacts = {"SUP-EG-04": dict(email="rfq@sup4.invalid", rfq_channel="email", language="ar")}
    ag = ReplenishmentAgent(Config(db_path=str(p), messaging=msg, contacts=contacts, sites={}))
    ag.seed_demo_stock()
    res = ag.run()
    ids = rq.create_rfqs(ag.con, res["purchase_request_id"], ag.cfg.agent_actor, ag.cfg.contacts, ag.cfg.aliases,
                         env_id=ag.env_id, today=ag.today, max_suppliers=1)
    ag.v3 = dict(res=res, ids=ids, sender=RFQSender(msg, Mailer(msg)), msg=msg)
    return ag


def _day(ag, n):
    return (date.fromisoformat(ag.as_of) + timedelta(days=n)).isoformat()


def _approved_and_sent(ag, rid):
    rq.approve_rfq(ag.con, rid, MANAGER)
    return rq.send_rfq(ag.con, rid, BUYER, ag.v3["sender"], sent_on=_day(ag, 0))


# ---- the checks, written once so the mutation tests can prove they catch a removed rule
def check_send_before_approval_refused(ag):
    rid = ag.v3["ids"][0]
    with pytest.raises(wf.WorkflowError):
        rq.send_rfq(ag.con, rid, BUYER, ag.v3["sender"])
    assert wf.get_rfq(ag.con, rid)["status"] == "pending_approval"
    assert ag.con.execute("SELECT COUNT(*) FROM ext_outbox WHERE kind='rfq'").fetchone()[0] == 0   # nothing delivered


def check_changed_text_after_approval_refused(ag):
    rid = ag.v3["ids"][0]
    rq.approve_rfq(ag.con, rid, MANAGER)
    ag.con.execute("UPDATE ext_rfqs SET body=body || ' We can pay EGP 10 per kg.' WHERE rfq_id=?", (rid,))  # behind the rules
    with pytest.raises(wf.WorkflowError):
        rq.send_rfq(ag.con, rid, BUYER, ag.v3["sender"])
    r = wf.get_rfq(ag.con, rid)
    assert r["status"] == "pending_approval" and r["approved_by"] is None          # approval void, nothing sent
    assert ag.con.execute("SELECT COUNT(*) FROM ext_outbox WHERE kind='rfq'").fetchone()[0] == 0


def test_rfq_cannot_be_sent_before_approval(v3):
    check_send_before_approval_refused(v3)


def test_creator_and_agent_cannot_approve_their_own_rfq(v3):
    with pytest.raises(wf.NotAllowed):
        rq.approve_rfq(v3.con, v3.v3["ids"][0], v3.cfg.agent_actor)                # the agent created it
    a = _needs_sourcing_material(v3)
    mine = rq.create_sourcing_rfqs(v3.con, v3.env_id, [dict(material=a.material, kind=a.kind, unit=a.unit, qty=1000,
                                   needed_by=_day(v3, 20))], ["SUP-EG-01"], BUYER, {}, today=v3.today)  # a person creates one
    assert mine
    with pytest.raises(wf.NotAllowed):
        rq.approve_rfq(v3.con, mine[0], BUYER)
    rq.approve_rfq(v3.con, mine[0], MANAGER)


def test_editing_after_approval_voids_it(v3):
    rid = v3.v3["ids"][0]
    rq.approve_rfq(v3.con, rid, MANAGER)
    r = wf.get_rfq(v3.con, rid)
    assert rq.edit_rfq(v3.con, rid, BUYER, {"body_ar": r["body_ar"] + "\nمع خالص الشكر"}) == "pending_approval"
    r = wf.get_rfq(v3.con, rid)
    assert r["approved_by"] is None and r["approved_hash"] is None
    with pytest.raises(wf.WorkflowError):
        rq.send_rfq(v3.con, rid, BUYER, v3.v3["sender"])
    with pytest.raises(wf.NotAllowed):
        rq.approve_rfq(v3.con, rid, BUYER)                                          # the editor is now a maker
    rq.approve_rfq(v3.con, rid, MANAGER)
    assert rq.send_rfq(v3.con, rid, BUYER, v3.v3["sender"])["rfq_status"] == "sent"
    reasons = [e[0] for e in v3.con.execute("SELECT reason FROM ext_rfq_events WHERE rfq_id=?", (rid,))]
    assert any("VOID" in x for x in reasons)


def test_changed_text_behind_the_rules_voids_approval(v3):
    check_changed_text_after_approval_refused(v3)


def test_text_with_a_price_is_refused(v3):
    rid = v3.v3["ids"][0]
    r = wf.get_rfq(v3.con, rid)
    with pytest.raises(wf.InvalidInput):
        rq.edit_rfq(v3.con, rid, BUYER, {"body_en": r["body_en"] + "\nOur budget is EGP 95 per kg."})
    with pytest.raises(wf.InvalidInput):
        rq.edit_rfq(v3.con, rid, BUYER, {"body_en": r["body_en"].replace("does not commit us to a purchase", "")})


def test_sending_twice_is_refused_without_a_new_approval(v3):
    rid = v3.v3["ids"][0]
    _approved_and_sent(v3, rid)
    with pytest.raises(wf.WorkflowError):
        rq.send_rfq(v3.con, rid, BUYER, v3.v3["sender"])
    with pytest.raises(wf.WorkflowError):
        rq.approve_rfq(v3.con, rid, MANAGER)                                        # a sent RFQ cannot be re-approved
    assert v3.con.execute("SELECT COUNT(*) FROM ext_outbox WHERE kind='rfq' AND ref=?",
                          (wf.get_rfq(v3.con, rid)["rfq_number"],)).fetchone()[0] == 1


def test_agent_can_never_send(v3):
    rid = v3.v3["ids"][0]
    rq.approve_rfq(v3.con, rid, MANAGER)
    with pytest.raises(wf.NotAllowed):
        rq.send_rfq(v3.con, rid, v3.cfg.agent_actor, v3.v3["sender"])


def test_nothing_leaves_in_simulated_or_mailto_mode_and_smtp_respects_allowlist(v3, monkeypatch):
    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: (_ for _ in ()).throw(AssertionError("SMTP used")))
    rid = next(i for i in v3.v3["ids"] if wf.get_rfq(v3.con, i)["supplier_id"] == "SUP-EG-04")
    out = _approved_and_sent(v3, rid)                                                # simulated
    assert out["mode"] == "simulated" and "SIMULATED" in out["note"]
    assert v3.con.execute("SELECT status FROM ext_outbox WHERE kind='rfq'").fetchone()[0] == "dry_run"
    # mailto: only a link comes back
    other = [i for i in v3.v3["ids"] if i != rid]
    mail = RFQSender(dict(v3.v3["msg"], send_mode="mailto"), Mailer(v3.v3["msg"]))
    v3.con.execute("UPDATE ext_rfqs SET channel='email', recipient='sales@x.invalid' WHERE rfq_id=?", (other[0],))
    v3.con.execute("UPDATE ext_rfqs SET message_hash=NULL WHERE rfq_id=?", (other[0],))
    rq.approve_rfq(v3.con, other[0], MANAGER)
    link = rq.send_rfq(v3.con, other[0], BUYER, mail)
    assert link["link"].startswith("mailto:sales@x.invalid?subject=") and link["mode"] == "mailto"
    # smtp: refused for a recipient not on the allowlist; with the test override it goes to the test address
    sent = []

    class FakeSMTP:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, m): sent.append(m)
    smtp_cfg = dict(v3.v3["msg"], send_mode="smtp", smtp=dict(host="smtp.invalid", port=587, starttls=True),
                    from_address="procurement@company.invalid", allow_send_in_sandbox=True)   # v4: explicit opt-in
    v3.con.execute("UPDATE ext_rfqs SET channel='email', recipient='sales@y.invalid' WHERE rfq_id=?", (other[1],))
    rq.approve_rfq(v3.con, other[1], MANAGER)
    with pytest.raises(wf.NotAllowed):
        rq.send_rfq(v3.con, other[1], BUYER, RFQSender(smtp_cfg, Mailer(smtp_cfg), smtp_factory=FakeSMTP))
    assert sent == [] and wf.get_rfq(v3.con, other[1])["status"] == "approved"
    test_cfg = dict(smtp_cfg, test_recipient_override="tester@company.invalid")
    rq.send_rfq(v3.con, other[1], BUYER, RFQSender(test_cfg, Mailer(test_cfg), smtp_factory=FakeSMTP))
    assert len(sent) == 1 and sent[0]["To"] == "tester@company.invalid" and "sales@y.invalid" in sent[0]["Subject"]


def _needs_sourcing_material(ag):
    a = next(x for x in ag.analyze()[0] if x.status == "NO_SUPPLIER")
    return a


def test_saved_quote_feeds_sourcing_and_ends_needs_sourcing(v3):
    a = _needs_sourcing_material(v3)
    sup = rq.category_suppliers(v3.con, a.kind)[0]
    rid = rq.create_sourcing_rfqs(v3.con, v3.env_id, [dict(material=a.material, kind=a.kind, unit=a.unit, qty=50_000,
                                  needed_by=_day(v3, 20))], [sup], v3.cfg.agent_actor, v3.cfg.contacts, today=v3.today)[0]
    body = wf.get_rfq(v3.con, rid)["body_en"]
    assert "EGP ____" in body and not drafter.check_rfq_text(body, "en")             # asks, states no price
    with pytest.raises(wf.WorkflowError):                                             # no quote before it was sent
        qt.enter_quote(v3.con, rid, BUYER, [dict(material=a.material, price_egp=50, per="kg")])
    _approved_and_sent(v3, rid)
    per = "kg" if a.unit == "g" else "piece"
    with pytest.raises(wf.InvalidInput):                                              # wrong unit for the material
        qt.enter_quote(v3.con, rid, BUYER, [dict(material=a.material, price_egp=50, per="piece" if per == "kg" else "kg")])
    qt.enter_quote(v3.con, rid, BUYER, [dict(material=a.material, price_egp=50, per=per, moq=25, lead_time_days=9,
                                             valid_until=_day(v3, 30))], received_on=v3.today)
    src = v3._context()["src"]
    assert a.material in src.index
    row = src.loc[a.material]
    assert row["supplier_id"] == sup and row["price_source"] == "quote" and row["lead_mean"] == 9
    assert row["price_piastres"] == 5000 and row["moq_rfq_units"] == 25
    assert a.material not in v3.run(persist=False)["no_supplier"]
    assert wf.get_rfq(v3.con, rid)["status"] == "quote_received"


def test_quote_overrides_history_and_expired_quote_is_ignored(v3):
    rid = v3.v3["ids"][0]
    _approved_and_sent(v3, rid)
    line = qt.rfq_lines(v3.con, rid)[0]
    hist = v3._context()["src"].loc[line["material"]]
    per = "kg" if line["unit"] == "g" else "piece"
    qt.enter_quote(v3.con, rid, BUYER, [dict(rfq_line_id=line["rfq_line_id"], price_egp=12.34, per=per,
                                             lead_time_days=4, valid_until=_day(v3, 10))], received_on=v3.today)
    row = v3._context()["src"].loc[line["material"]]
    assert row["price_piastres"] == 1234 and row["lead_mean"] == 4 and row["price_source"] == "quote"
    v3.today = _day(v3, 11)                                                           # quote expired
    old = qt.compare_material(v3.con, v3.env_id, line["material"], v3.today)
    assert old[0]["expired"] and old[0]["age_days"] == 11
    row = v3._context()["src"].loc[line["material"]]
    assert row["price_source"] == "rfq_history" and row["price_piastres"] == hist["price_piastres"]


def _sent_po(ag, sent_on):
    pr = ag.v3["res"]["purchase_request_id"]
    ag.approve_request(pr, by=MANAGER)
    po = ag.make_purchase_orders(pr)[0]
    wf.approve_purchase_order(ag.con, po, "fatma_finance")
    ag.send_purchase_order(po, BUYER, Mailer(ag.v3["msg"]), at=sent_on)
    return po


def test_partial_receipt_raises_stock_exactly_and_keeps_po_open(v3):
    po = _sent_po(v3, _day(v3, 0))
    line = tr.line_status(v3.con, po)[0]
    before = wf.stock_on_hand(v3.con, v3.env_id, line["stock_item_id"], v3.loc_id)
    part = line["ordered_qty"] // 3
    wf.receive_purchase_order(v3.con, po, v3.loc_id, WAREHOUSE, accepted={line["po_line_id"]: part},
                              received_on=_day(v3, 5))
    assert wf.stock_on_hand(v3.con, v3.env_id, line["stock_item_id"], v3.loc_id) == before + part
    po_row = v3.con.execute("SELECT status FROM purchase_orders WHERE purchase_order_id=?", (po,)).fetchone()
    assert po_row[0] == "partially_received"
    assert tr.line_status(v3.con, po)[0]["remaining_qty"] == line["ordered_qty"] - part
    open_left = [s for s in wf.open_supply_detail(v3.con, v3.env_id, line["stock_item_id"]) if s["po_id"] == po]
    assert open_left[0]["qty"] == line["ordered_qty"] - part                        # still counted as on its way
    with pytest.raises(wf.InvalidInput):                                              # never more than is open
        wf.receive_purchase_order(v3.con, po, v3.loc_id, WAREHOUSE, accepted={line["po_line_id"]: line["ordered_qty"]})
    assert not v3.con.execute("SELECT 1 FROM ext_actual_lead_times WHERE purchase_order_line_id=?",
                              (line["po_line_id"],)).fetchone()                       # not complete yet
    wf.receive_purchase_order(v3.con, po, v3.loc_id, WAREHOUSE, received_on=_day(v3, 9))
    assert v3.con.execute("SELECT status FROM purchase_orders WHERE purchase_order_id=?", (po,)).fetchone()[0] == "received"
    lt = v3.con.execute("SELECT sent_date, receipt_date, lead_days FROM ext_actual_lead_times WHERE "
                        "purchase_order_line_id=?", (line["po_line_id"],)).fetchone()
    assert tuple(lt) == (_day(v3, 0), _day(v3, 9), 9)


def test_late_and_at_risk_alerts_fire_on_the_right_dates(v3):
    po = _sent_po(v3, _day(v3, 0))
    tr.record(v3.con, po, "confirmed_by_supplier", BUYER, at=_day(v3, 1), eta=_day(v3, 5))
    assess = {a.material: a for a in v3.analyze()[0]}
    view = lambda today: tr.delivery_view(v3.con, po, today, assess)
    l0 = view(_day(v3, 5))["lines"][0]
    assert not l0["late"] and l0["promised_date"] == _day(v3, 5)                     # on the ETA day: not late
    assert view(_day(v3, 6))["lines"][0]["late"] and view(_day(v3, 6))["lines"][0]["days_late"] == 1
    stockout = assess[l0["material"]].stockout_date
    tr.record(v3.con, po, "delayed", BUYER, at=_day(v3, 2), eta=stockout)            # ETA = stockout day: still OK
    assert not view(_day(v3, 2))["lines"][0]["at_risk"]
    later = (date.fromisoformat(stockout) + timedelta(days=1)).isoformat()
    tr.record(v3.con, po, "delayed", BUYER, at=_day(v3, 2), eta=later)               # one day after: at risk
    v = view(_day(v3, 2))
    assert v["lines"][0]["at_risk"] and v["lines"][0]["promised_date"] == _day(v3, 5)
    alerts = [d for d in tr.delivery_alerts([v], _day(v3, 2)) if d["material"] == l0["material"]]
    assert alerts and alerts[0]["kind"] == "at_risk" and alerts[0]["stockout_date"] == stockout
    assert alerts[0]["days_of_cover_left"] == (date.fromisoformat(stockout) - date.fromisoformat(_day(v3, 2))).days
    assert alerts[0]["suggestion"]


def test_supply_arriving_after_stockout_is_not_cover():
    s = pd.Series([7000] * 8, index=pd.date_range("2026-01-05", periods=8, freq="7D"))
    src = dict(supplier_id="S1", supplier_name="T", payment_terms="30", rfq_id=1, price_piastres=100, price_min=100,
               price_max=100, moq_rfq_units=1.0, lead_mean=12.0, lead_sd=0.0)          # ROP = 12 kg
    pol = dict(window_weeks=4, sigma_weeks=4, service_level_z=1.645, review_days=7)
    # 10 days of stock -> stockout 2026-07-10. 20 kg arriving on the 9th protects; on the 12th it does not
    ok = pl.assess_material("X", "chemical", s, src, stock=10000, open_supply=[dict(qty=20000, eta="2026-07-09")],
                            policy=pol, as_of="2026-06-30")
    late = pl.assess_material("X", "chemical", s, src, stock=10000, open_supply=[dict(qty=20000, eta="2026-07-12")],
                              policy=pol, as_of="2026-06-30")
    assert ok.stockout_date == "2026-07-10" and ok.open_supply == 20000 and ok.supply_at_risk == 0 and ok.status == "OK"
    assert late.open_supply == 0 and late.supply_at_risk == 20000 and late.status == "ALERT"
    nodate = pl.assess_material("X", "chemical", s, src, stock=10000, open_supply=[dict(qty=20000, eta=None)],
                                policy=pol, as_of="2026-06-30")
    assert nodate.open_supply == 20000                                                # requests without a PO still count


def test_actual_lead_times_change_lead_mean_and_sd(agent):
    base = pl.sourcing(agent.con, agent.cfg.aliases)
    m = base.index[0]
    row = base.loc[m]
    hist = pd.read_sql("SELECT material_sku_code, actual_delivered_lead_time_days a FROM procurement_rfq_history",
                       agent.con)
    hist = hist[hist.material_sku_code.map(lambda n: pl.canon(n, agent.cfg.aliases)) == m]["a"].astype(float).tolist()
    actual = [row["lead_mean"] + 10, row["lead_mean"] + 14]
    got = pl.sourcing(agent.con, agent.cfg.aliases, actual_leads={(row["supplier_id"], m): actual}).loc[m]
    allv = hist + actual
    assert math.isclose(got["lead_mean"], float(np.mean(allv)), rel_tol=1e-9)
    assert math.isclose(got["lead_sd"], float(np.std(allv)), rel_tol=1e-9)
    assert got["lead_mean"] > row["lead_mean"] and got["n_actual"] == 2
    heavy = pl.sourcing(agent.con, agent.cfg.aliases, actual_leads={(row["supplier_id"], m): actual},
                        policy=dict(actual_lead_weight=3.0)).loc[m]
    assert heavy["lead_mean"] > got["lead_mean"]                                     # actuals weigh more
    other = pl.sourcing(agent.con, agent.cfg.aliases, actual_leads={("SUP-OTHER", m): actual}).loc[m]
    assert other["lead_mean"] == row["lead_mean"]                                     # only the chosen supplier counts


def test_followup_marks_no_response_and_drafts_a_reminder_needing_approval(v3):
    rid = v3.v3["ids"][0]
    _approved_and_sent(v3, rid)
    days = v3.cfg.policy["rfq_followup_days"]
    assert rq.followups(v3.con, v3.env_id, _day(v3, days), days, v3.cfg.agent_actor, {}) == []      # not yet
    out = rq.followups(v3.con, v3.env_id, _day(v3, days + 1), days, v3.cfg.agent_actor, {})
    assert len(out) == 1 and wf.get_rfq(v3.con, rid)["status"] == "no_response"
    rem = wf.get_rfq(v3.con, out[0]["reminder_rfq_id"])
    assert rem["status"] == "pending_approval" and rem["purpose"] == "reminder" and rem["reminder_of"] == rid
    assert "Reminder" in rem["subject_en"] and not drafter.check_rfq_text(rem["body_en"], "en")
    assert rq.followups(v3.con, v3.env_id, _day(v3, days + 2), days, v3.cfg.agent_actor, {}) == []  # once only
    # a late reply is still accepted
    line = qt.rfq_lines(v3.con, rid)[0]
    qt.enter_quote(v3.con, rid, BUYER, [dict(rfq_line_id=line["rfq_line_id"], price_egp=3,
                                             per="kg" if line["unit"] == "g" else "piece")], received_on=_day(v3, 8))
    assert wf.get_rfq(v3.con, rid)["status"] == "quote_received"


def test_illegal_rfq_jumps_are_refused(v3):
    rid = v3.v3["ids"][0]
    with pytest.raises(wf.WorkflowError):
        wf.rfq_record_reply(v3.con, rid, BUYER)                                       # pending -> quote_received
    with pytest.raises(wf.WorkflowError):
        wf.rfq_mark_sent(v3.con, rid, BUYER, "simulated", None)                       # pending -> sent
    rq.cancel_rfq(v3.con, rid, BUYER)
    with pytest.raises(wf.WorkflowError):
        wf.rfq_submit(v3.con, rid, BUYER)                                             # cancelled is final


def test_migration_from_v2_is_safe_to_run_twice(tmp_path):
    import sqlite3
    p = tmp_path / "v2.db"
    shutil.copy(SOURCE_DB, p)
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE ext_rfqs(rfq_id INTEGER PRIMARY KEY, rfq_number TEXT NOT NULL UNIQUE, environment_id INTEGER NOT NULL,
          purchase_request_id INTEGER NOT NULL REFERENCES purchase_requests(purchase_request_id),
          supplier_id TEXT NOT NULL REFERENCES suppliers(supplier_id), channel TEXT NOT NULL CHECK(channel IN
          ('email','web_form','manual')), recipient TEXT, language TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
          body_source TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('draft','approved','sent','quoted','declined',
          'cancelled')), created_by TEXT NOT NULL, created_at_utc TEXT NOT NULL, reply_due_date TEXT);
        CREATE TABLE ext_rfq_lines(rfq_line_id INTEGER PRIMARY KEY, rfq_id INTEGER NOT NULL REFERENCES ext_rfqs(rfq_id),
          purchase_request_line_id INTEGER NOT NULL REFERENCES purchase_request_lines(purchase_request_line_id),
          stock_item_id INTEGER NOT NULL REFERENCES stock_items(stock_item_id), material TEXT NOT NULL,
          unit TEXT NOT NULL, qty_base_units INTEGER NOT NULL, needed_by TEXT NOT NULL);
        INSERT INTO ext_rfqs VALUES (1,'RFQ-9-00001',9,1,'SUP-EG-01','email','a@b.invalid','en','s','b','template',
          'quoted','agent','2026-07-01T00:00:00Z','2026-07-04');
        INSERT INTO ext_rfq_lines VALUES (1,1,1,1,'X','g',1000,'2026-07-10');""")
    con.commit()
    con.close()
    for _ in range(2):
        c = connect_db(str(p))
        store.ensure_schema(c)
        c.close()
    c = connect_db(str(p))
    r = c.execute("SELECT status, body_en, message_hash FROM ext_rfqs WHERE rfq_id=1").fetchone()
    assert r["status"] == "quote_received" and r["body_en"] == "b" and r["message_hash"]
    assert "pending_approval" in c.execute("SELECT sql FROM sqlite_master WHERE name='ext_rfqs'").fetchone()[0]
    assert c.execute("SELECT COUNT(*) FROM ext_rfq_lines").fetchone()[0] == 1
    assert store.migrate_rfq_tables(c) == []                                          # nothing left to do


def connect_db(path):
    from db import connect
    return connect(path)


def test_original_database_unchanged_after_full_demo():
    def sha(p):
        return hashlib.sha256(open(p, "rb").read()).hexdigest()
    before = sha(SOURCE_DB)
    here = os.path.join(os.path.dirname(__file__), "..")
    out = subprocess.run([sys.executable, "run_demo.py", "--db", os.path.abspath(SOURCE_DB)], cwd=here,
                         capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert out.returncode == 0, out.stderr[-2000:]
    assert "Original database unchanged: True" in out.stdout and "STEP 12" in out.stdout
    assert sha(SOURCE_DB) == before


# ---- mutation checks: remove a rule and confirm the tests above would FAIL
def test_mutation_removing_the_approval_gate_is_caught(v3, monkeypatch):
    def no_gate(con, rfq_id, by):                                                     # gate without the status check
        return wf.get_rfq(con, rfq_id)
    monkeypatch.setattr(wf, "rfq_send_gate", no_gate)
    with pytest.raises((pytest.fail.Exception, AssertionError)):
        check_send_before_approval_refused(v3)


def test_mutation_removing_the_hash_check_is_caught(v3, monkeypatch):
    monkeypatch.setattr(wf, "rfq_hash_unchanged", lambda r: True)
    with pytest.raises((pytest.fail.Exception, AssertionError)):
        check_changed_text_after_approval_refused(v3)


# ---- the API: rules hold through HTTP too
@pytest.fixture()
def client(v3):
    from fastapi.testclient import TestClient
    import api
    v3.con.close()
    ag = ReplenishmentAgent(Config(db_path=v3.cfg.db_path, messaging=v3.v3["msg"], contacts=v3.cfg.contacts, sites={}),
                            threadsafe=True)
    ag.v3 = v3.v3
    return TestClient(api.create_app(ag)), ag


H = lambda user, role="buyer": {"X-User": user, "X-Role": role}


def test_api_approval_gate_roles_and_agent_refusal(client):
    c, ag = client
    rid = ag.v3["ids"][0]
    assert c.post(f"/rfq/{rid}/approve").status_code == 401                         # no user
    assert c.post(f"/rfq/{rid}/approve", headers=H("x", "viewer")).status_code == 403
    assert c.post(f"/rfq/{rid}/approve", headers=H(ag.cfg.agent_actor)).status_code == 403
    r = c.get(f"/rfq/{rid}").json()
    assert r["can_send"] is False and r["text_direction"]["ar"] == "rtl" and r["body_ar"] and r["body_en"]
    assert c.post(f"/rfq/{rid}/send", headers=H(BUYER)).status_code == 409           # not approved
    ok = c.post(f"/rfq/{rid}/approve", headers=H(MANAGER, "procurement_manager")).json()
    assert ok["status"] == "approved" and ok["approved_by"] == MANAGER and ok["can_send"]
    edit = c.put(f"/rfq/{rid}", json={"body_en": r["body_en"] + "\nThanks."}, headers=H(BUYER)).json()
    assert edit["status"] == "pending_approval" and edit["can_send"] is False
    assert c.post(f"/rfq/{rid}/approve", headers=H(MANAGER, "procurement_manager")).status_code == 200
    s = c.post(f"/rfq/{rid}/send", headers=H(BUYER))
    assert s.status_code == 200 and s.json()["mode"] == "simulated"
    assert c.post(f"/rfq/{rid}/send", headers=H(BUYER)).status_code == 409           # twice


def test_api_quote_delivery_and_receipt_flow(client):
    c, ag = client
    rid = ag.v3["ids"][0]
    c.post(f"/rfq/{rid}/approve", headers=H(MANAGER, "procurement_manager"))
    c.post(f"/rfq/{rid}/send", headers=H(BUYER))
    lines = c.get(f"/rfq/{rid}").json()["lines"]
    wrong = [dict(rfq_line_id=l["rfq_line_id"], price_egp=5, per="piece" if l["unit"] == "g" else "kg") for l in lines]
    assert c.post("/quotes", json=dict(rfq_id=rid, lines=wrong), headers=H(BUYER)).status_code == 422
    good = [dict(rfq_line_id=l["rfq_line_id"], price_egp=5, per="kg" if l["unit"] == "g" else "piece", lead_time_days=5,
                 valid_until=_day(ag, 20)) for l in lines]
    assert c.post("/quotes", json=dict(rfq_id=rid, lines=good), headers=H(BUYER)).status_code == 200
    comp = c.get("/quotes", params=dict(material=lines[0]["material"])).json()
    assert comp["suppliers"][0]["expired"] is False and comp["suppliers"][0]["price_egp_per_unit"] == 5
    pr = ag.v3["res"]["purchase_request_id"]
    need = next(p for p in c.get("/purchase-requests").json() if p["purchase_request_id"] == pr)["approval_required"]
    if need != "buyer":
        assert c.post(f"/purchase-requests/{pr}/approve", headers=H(BUYER)).status_code == 403   # band too high
    assert c.post(f"/purchase-requests/{pr}/approve", headers=H("fatma", "finance_director")).status_code == 200
    po = c.post("/purchase-orders", params=dict(purchase_request_id=pr), headers=H(BUYER)).json()["created"][0]
    assert c.post(f"/purchase-orders/{po['purchase_order_id']}/approve", headers=H("fatma", "finance_director")).status_code == 200
    assert c.post(f"/purchase-orders/{po['purchase_order_id']}/send", headers=H(BUYER)).json()["status"] == "sent"
    pid = po["purchase_order_id"]
    up = c.post(f"/deliveries/{pid}/update", json=dict(status="shipped", eta=_day(ag, 3), carrier="Aramex"),
                headers=H(BUYER)).json()
    assert up["tracking_status"] == "shipped" and up["lines"][0]["current_eta"] == _day(ag, 3)
    late = c.get("/deliveries", params=dict(today=_day(ag, 6))).json()
    mine = next(o for o in late["orders"] if o["po_id"] == pid)
    assert mine["late"] and mine["tracking_status"] == "delayed" and any(a["po_id"] == pid for a in late["alerts"])
    l0 = mine["lines"][0]
    part = c.post(f"/deliveries/{pid}/receive", json=dict(received_on=_day(ag, 6),
                  lines=[dict(po_line_id=l0["po_line_id"], qty=l0["ordered_qty"] // 2)]), headers=H(WAREHOUSE, "warehouse"))
    assert part.json()["order"]["po_status"] == "partially_received"
    assert c.post(f"/deliveries/{pid}/receive", json=dict(received_on=_day(ag, 7)),
                  headers=H(WAREHOUSE, "warehouse")).json()["order"]["po_status"] == "received"
    stock = {r["material"]: r for r in c.get("/stock").json()["rows"]}
    assert stock[l0["material"]]["lead_source"].endswith("+actual(1)")


# ==================================================================== companies from directories: ask everyone for prices
import companies as co
import scraper as sc

DEMO_DIR = os.path.join(os.path.dirname(__file__), "..", "demo")


def _load_demo_companies(ag):
    url = "file:///" + os.path.abspath(os.path.join(DEMO_DIR, "directory", "search.html")).replace("\\", "/")
    found = co.scrape_directory(ag.con, ag.env_id, "demo_directory", url, BUYER, fetcher=sc.Fetcher(delay_seconds=0))
    imp = co.import_csv(ag.con, ag.env_id, open(os.path.join(DEMO_DIR, "companies_sample.csv"), encoding="utf-8").read(),
                        BUYER)
    return found, imp


def test_egyptian_phone_numbers_and_whatsapp():
    assert co.egypt_phone("0103-3330-150") == "+201033330150" and co.is_mobile("+201033330150")
    assert co.egypt_phone("٠١٠٩٦٩٥٣٤٥٤") == "+201096953454"
    assert co.egypt_phone("+20 2 3345 6789") == "+20233456789" and not co.is_mobile("+20233456789")
    assert co.egypt_phone("12") is None


def test_directory_reader_and_csv_import_find_contacts(v3):
    found, imp = _load_demo_companies(v3)
    assert found["pages"] == 2 and found["companies"] == 4 and not found["errors"]
    assert imp["created"] == 3
    nile = v3.con.execute("SELECT * FROM ext_companies WHERE name LIKE 'شركة النيل%'").fetchone()
    assert nile["email"] == "sales@nile-chem.invalid" and nile["whatsapp"] == "+201033330150"   # Arabic digits read
    again = co.import_csv(v3.con, v3.env_id, open(os.path.join(DEMO_DIR, "companies_sample.csv"), encoding="utf-8").read(),
                          BUYER)
    assert again["created"] == 0                                                       # no duplicates
    with pytest.raises(wf.NotAllowed):                                                 # real directories start OFF
        co.scrape_directory(v3.con, v3.env_id, "yellowpages_eg", "https://yellowpages.com.eg/ar/search/x", BUYER)


def test_ask_every_matching_company_for_prices(v3, monkeypatch):
    import smtplib
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: (_ for _ in ()).throw(AssertionError("SMTP used")))
    _load_demo_companies(v3)
    a = next(x for x in v3.analyze()[0] if x.material == "Glycerin_BP_99.5")
    who = co.matching(v3.con, v3.env_id, a.material, a.kind)
    names = " ".join(d["name"] for d in who)
    assert "النيل" in names and "الفجر" not in names                                    # the print shop is not asked
    assert who[0]["match"] == "product"                                                # names the product: first
    stop = next(d["company_id"] for d in who if "نيرول" in d["name"])
    co.set_status(v3.con, stop, "do_not_contact", BUYER, v3.env_id)
    who = [d["company_id"] for d in co.matching(v3.con, v3.env_id, a.material, a.kind)]
    assert stop not in who
    with pytest.raises(wf.NotAllowed):
        rq.create_sourcing_rfqs(v3.con, v3.env_id, [dict(material=a.material, kind=a.kind, unit=a.unit, qty=1000,
                                needed_by=_day(v3, 20))], [stop], v3.cfg.agent_actor, {}, today=v3.today)
    ids = rq.create_sourcing_rfqs(v3.con, v3.env_id, [dict(material=a.material, kind=a.kind, unit=a.unit, qty=500_000,
                                  needed_by=_day(v3, 20))], who, v3.cfg.agent_actor, {}, today=v3.today)
    assert len(ids) == len(who)
    rows = [wf.get_rfq(v3.con, i) for i in ids]
    assert {r["status"] for r in rows} == {"pending_approval"} and {r["language"] for r in rows} == {"ar"}
    assert all(not drafter.check_rfq_text(r["body_ar"], "ar") and "500 كجم" in r["body_ar"] for r in rows)
    # nothing goes out before a person approves; the agent cannot approve the batch
    assert all(not x["ok"] for x in rq.send_batch(v3.con, ids, BUYER, v3.v3["sender"]))
    assert all(not x["ok"] for x in rq.approve_batch(v3.con, ids, v3.cfg.agent_actor))
    assert all(x["ok"] for x in rq.approve_batch(v3.con, ids, MANAGER))
    mailto = RFQSender(dict(v3.v3["msg"], send_mode="mailto"), Mailer(v3.v3["msg"]))
    out = rq.send_batch(v3.con, ids, BUYER, mailto, sent_on=v3.today)
    assert all(x["ok"] for x in out)
    links = [x["link"] for x in out]
    assert any(l.startswith("mailto:sales@nile-chem.invalid") for l in links)
    assert any(l.startswith("https://wa.me/201096953454?text=") for l in links)      # WhatsApp: a link to press Send
    assert all(x["ok"] is False for x in rq.send_batch(v3.con, ids, BUYER, mailto))     # never twice
    # a company's price is compared, but only registered suppliers drive the purchase order
    nile_rfq = next(i for i, x in zip(ids, out) if "nile-chem" in x["link"])
    qt.enter_quote(v3.con, nile_rfq, BUYER, [dict(material=a.material, price_egp=55, per="kg", lead_time_days=4,
                                                  valid_until=_day(v3, 20))], received_on=v3.today)
    comp = qt.compare_material(v3.con, v3.env_id, a.material, v3.today)
    assert comp[0]["supplier_name"].startswith("شركة النيل") and not comp[0]["registered_supplier"]
    assert v3._context()["src"].loc[a.material]["price_source"] == "rfq_history"


def test_api_prepare_rfqs_for_all_matching_companies(client):
    c, ag = client
    _load_demo_companies(ag)
    m = c.get("/companies", params=dict(material="PK-PET-BOTTLE-250ML")).json()
    assert m["companies"] and m["companies"][0]["match"] == "product"
    r = c.post("/rfq/prepare", json=dict(materials=[dict(material="PK-PET-BOTTLE-250ML", qty=20000)],
                                         all_matching_companies=True), headers=H(BUYER)).json()
    ids = [x["rfq_id"] for x in r["created"]]
    assert len(ids) == len(m["companies"]) and all(x["status"] == "pending_approval" for x in r["created"])
    res = c.post("/rfq/approve-batch", json=dict(rfq_ids=ids), headers=H(MANAGER, "procurement_manager")).json()
    assert all(x["ok"] for x in res["results"])
    sent = c.post("/rfq/send-batch", json=dict(rfq_ids=ids), headers=H(BUYER)).json()["results"]
    assert all(x["ok"] and x["mode"] == "simulated" for x in sent)


def test_stock_count_sets_stock_through_the_ledger_and_drives_the_alert(agent):
    old, new, unit = agent.count_stock("Glycerin_BP_99.5", 20000, "wael")            # plenty
    assert old is None and new == 20_000_000 and unit == "g"
    agent.count_stock("Carbomer_Ultrez_20", 300, "wael")                              # very little
    agent.count_stock("Carbomer_Ultrez_20", 250, "wael")                              # counted lower: adjustment
    sid = agent._stock_item("Carbomer_Ultrez_20")
    assert wf.stock_on_hand(agent.con, agent.env_id, sid, agent.loc_id) == 250_000
    kinds = {r[0] for r in agent.con.execute("SELECT movement_kind FROM inventory_movements WHERE stock_item_id=? "
                                             "AND environment_id=?", (sid, agent.env_id))}
    assert kinds == {"opening", "receipt", "adjustment"}                              # never a direct edit
    with pytest.raises(wf.NotAllowed):
        agent.count_stock("Carbomer_Ultrez_20", 10, agent.cfg.agent_actor)
    rows = {r["material"]: r for r in agent.stock_table()}
    assert rows["Carbomer_Ultrez_20"]["rag"] == "red" and rows["Carbomer_Ultrez_20"]["order_qty"] > 0
    assert rows["Glycerin_BP_99.5"]["rag"] == "green"
    res = agent.run()
    assert [a.material for a in res["alerts"]] == ["Carbomer_Ultrez_20"]               # only what is short
    assert not agent.con.execute("SELECT 1 FROM ext_actual_lead_times").fetchone()      # stock entry is not a delivery
