"""Deterministic planning math. No database writes, no LLM.

Pipeline:  weekly product orders -> BOM explosion -> weekly material need
           -> mean / std -> reorder point (ROP) and order quantity.
"""
from __future__ import annotations
import math
from dataclasses import dataclass, asdict
from datetime import date, timedelta

import numpy as np
import pandas as pd

# base unit stored in the ledger, and how many base units one RFQ price/MOQ unit covers
KIND_UNIT = {
    "chemical":          ("g",   1000),   # RFQ price and MOQ are per kg -> 1000 g
    "primary_packaging": ("pcs", 1),
    "closure_packaging": ("pcs", 1),
}
RFQ_KIND = {"Chemical Gradients": "chemical", "Primary Packaging": "primary_packaging",
            "Closures & Pumps": "closure_packaging"}


def canon(name: str, aliases: dict) -> str:
    return aliases.get(name, name)


# ---------------------------------------------------------------- BOM
def build_bom(con, aliases: dict):
    """One row per product x material: quantity per finished unit in base units (g or pcs).
    Returns (bom DataFrame, warnings list)."""
    import json
    rows, warnings = [], []
    q = """SELECT b.item_code, b.chemical_gradients_json, b.primary_pack_sku, b.closure_cap_sku,
                  p.nominal_size_value_unverified AS size, p.size_unit, p.specific_gravity_observed AS sg
           FROM product_bom_snapshots b JOIN products p USING(item_code)"""
    for r in con.execute(q):
        if r["size_unit"] is None:
            warnings.append(f"{r['item_code']}: size unit not approved, product skipped")
            continue
        # ml -> grams with density; g -> grams as is.  Density/size are UNVERIFIED in the source.
        mass_g = r["size"] * (r["sg"] if r["size_unit"] == "ml" else 1.0)
        for name, share in json.loads(r["chemical_gradients_json"]).items():
            rows.append((r["item_code"], canon(name, aliases), "chemical", "g", share * mass_g))
        if r["primary_pack_sku"]:
            rows.append((r["item_code"], canon(r["primary_pack_sku"], aliases), "primary_packaging", "pcs", 1.0))
        if r["closure_cap_sku"]:
            rows.append((r["item_code"], canon(r["closure_cap_sku"], aliases), "closure_packaging", "pcs", 1.0))
    bom = pd.DataFrame(rows, columns=["item_code", "material", "kind", "unit", "qty_per_unit"])
    # two source names can collapse into one canonical material inside one product
    bom = bom.groupby(["item_code", "material", "kind", "unit"], as_index=False).qty_per_unit.sum()
    return bom, warnings


def scrap_rates(con) -> dict:
    """Scrap per product from production history, used as an allowance on top of the BOM."""
    q = """SELECT item_code, SUM(good_units_produced) g,
                  SUM(scrap_supplier_container+scrap_supplier_cap+scrap_operational_body+
                      scrap_operational_cap+scrap_operational_pump+scrap_operational_plug_ball) s
           FROM production_shift_history GROUP BY item_code"""
    out = {}
    for r in con.execute(q):
        tot = (r["g"] or 0) + (r["s"] or 0)
        out[r["item_code"]] = min(0.15, (r["s"] or 0) / tot) if tot else 0.0
    return out


# ---------------------------------------------------------------- demand
def weekly_units(con, as_of: str) -> pd.DataFrame:
    """Recorded order quantity per week (Mon-Sun) x product. Only COMPLETE weeks up to as_of.
    NOTE: recorded orders are not true demand (lost sales are invisible)."""
    df = pd.read_sql("SELECT order_date, item_code, ordered_quantity_pcs q FROM commercial_order_history", con)
    df["order_date"] = pd.to_datetime(df["order_date"])
    df["week"] = df["order_date"].dt.to_period("W-SUN").dt.start_time
    wk = df.groupby(["week", "item_code"]).q.sum().unstack(fill_value=0)
    first_day, as_of_ts = df["order_date"].min(), pd.Timestamp(as_of)
    full = [w for w in wk.index
            if w >= first_day.normalize() and w + pd.Timedelta(days=6) <= as_of_ts]
    full_index = pd.date_range(min(full), max(full), freq="7D")
    return wk.reindex(full_index, fill_value=0)


def material_weekly(weekly: pd.DataFrame, bom: pd.DataFrame, scrap: dict, use_scrap=True) -> pd.DataFrame:
    """weeks x materials, in base units (g / pcs), gross of scrap allowance."""
    b = bom.copy()
    factor = b["item_code"].map(lambda i: 1 + scrap.get(i, 0.0)) if use_scrap else 1.0
    b["gross"] = b["qty_per_unit"] * factor
    m = b.pivot_table(index="item_code", columns="material", values="gross", aggfunc="sum", fill_value=0.0)
    w = weekly.reindex(columns=m.index, fill_value=0)
    return w.astype(float) @ m


# ---------------------------------------------------------------- sourcing
def _weighted(values, weights):
    w = np.asarray(weights, float)
    x = np.asarray(values, float)
    m = float((w * x).sum() / w.sum())
    return m, float(np.sqrt((w * (x - m) ** 2).sum() / w.sum()))


def sourcing(con, aliases: dict, quotes: dict | None = None, actual_leads: dict | None = None,
             policy: dict | None = None) -> pd.DataFrame:
    """Supplier, price, MOQ and lead-time stats per canonical material.
    1. RFQ history (procurement_rfq_history): latest supplier, median price, max MOQ, lead mean / sd.
    2. quotes = {material: newest VALID confirmed quote} overrides supplier, price, MOQ and lead time. A material
       with no history but a valid quote stops being "needs sourcing".
    3. actual_leads = {(supplier_id, material): [days, ...]} measured at goods receipt are blended into lead_mean /
       lead_sd for the chosen supplier: weighted mean / sd of the history (or quoted) lead times plus the actual ones,
       each actual counting policy['actual_lead_weight'] (default 1) observations.
    Without quotes and actual_leads the result is exactly the v1 history calculation."""
    policy = policy or {}
    df = pd.read_sql("""SELECT r.rfq_id, r.rfq_date, r.supplier_id, s.supplier_name, s.payment_terms,
                               r.material_sku_code, r.material_category, r.contracted_lead_time_days c_lt,
                               r.actual_delivered_lead_time_days a_lt, r.moq_units,
                               r.initial_rfq_quote_price_piastres price
                        FROM procurement_rfq_history r JOIN suppliers s USING(supplier_id)""", con)
    df["material"] = df["material_sku_code"].map(lambda n: canon(n, aliases))
    rows, samples = {}, {}
    for m, g in df.groupby("material"):
        last = g.sort_values(["rfq_date", "rfq_id"]).iloc[-1]
        rows[m] = dict(material=m, supplier_id=last.supplier_id, supplier_name=last.supplier_name,
                       payment_terms=last.payment_terms, rfq_id=int(last.rfq_id),
                       price_piastres=int(round(g.price.median())), price_min=int(g.price.min()), price_max=int(g.price.max()),
                       moq_rfq_units=float(g.moq_units.max()),
                       lead_mean=float(g.a_lt.mean()), lead_sd=float(g.a_lt.std(ddof=0)),
                       lead_contracted=float(g.c_lt.mean()), n_rfq=len(g), price_source="rfq_history",
                       lead_source="rfq_history", quote_id=None, quote_valid_until=None, quote_age_days=None,
                       n_actual=0)
        samples[m] = [float(v) for v in g.a_lt.dropna()]
    sup = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
        "SELECT supplier_id, supplier_name, payment_terms, lead_time_days FROM suppliers")}
    frac = float(policy.get("new_supplier_lead_sd_fraction", 0.25))
    for m, q in (quotes or {}).items():
        factor = 1000 if q["unit"] == "g" else 1              # planning price is per kg / per piece
        price = int(round(q["unit_price_piastres"] * factor / q["price_basis_base_units"]))
        old = rows.get(m)
        lead = q["lead_days"]
        if lead is None:                                       # quote without lead time: history, else supplier master
            lead = old["lead_mean"] if old else float(sup[q["supplier_id"]][2])
        lead_sd = old["lead_sd"] if old else frac * float(lead)
        moq = q["moq_base_units"] / factor if q["moq_base_units"] else (old["moq_rfq_units"] if old and
                                                                         old["supplier_id"] == q["supplier_id"] else 1.0)
        rows[m] = dict(material=m, supplier_id=q["supplier_id"], supplier_name=sup[q["supplier_id"]][0],
                       payment_terms=sup[q["supplier_id"]][1], rfq_id=None, price_piastres=price, price_min=price,
                       price_max=price, moq_rfq_units=float(moq), lead_mean=float(lead), lead_sd=float(lead_sd),
                       lead_contracted=float(lead), n_rfq=old["n_rfq"] if old else 0, price_source="quote",
                       lead_source="quote", quote_id=q["quote_id"], quote_valid_until=q["valid_until"],
                       quote_age_days=q["age_days"], n_actual=0)
        samples[m] = [float(lead)]
    w = float(policy.get("actual_lead_weight", 1.0))
    for m, row in rows.items():
        act = (actual_leads or {}).get((row["supplier_id"], m), [])
        if not act:
            continue
        base = samples.get(m) or []
        mean, sd = _weighted(base + list(act), [1.0] * len(base) + [w] * len(act))
        row.update(lead_mean=mean, lead_sd=sd, n_actual=len(act), lead_source=row["lead_source"] + f"+actual({len(act)})")
    return pd.DataFrame(list(rows.values())).set_index("material")


def supplier_options(con, aliases: dict, quotes_by_material: dict | None = None) -> dict:
    """{material: [dict(supplier_id, lead_days, source)]}: every supplier known for a material (history average
    actual lead time, or a valid quote). Used to suggest another supplier when a delivery is at risk."""
    df = pd.read_sql("SELECT supplier_id, material_sku_code, actual_delivered_lead_time_days a_lt "
                     "FROM procurement_rfq_history", con)
    df["material"] = df["material_sku_code"].map(lambda n: canon(n, aliases))
    out = {}
    for (m, s), g in df.groupby(["material", "supplier_id"]):
        out.setdefault(m, []).append(dict(supplier_id=s, lead_days=float(g.a_lt.mean()), source="rfq_history"))
    for m, q in (quotes_by_material or {}).items():
        if q.get("lead_days") is not None:
            out.setdefault(m, [])
            out[m] = [o for o in out[m] if o["supplier_id"] != q["supplier_id"]] + [
                dict(supplier_id=q["supplier_id"], lead_days=float(q["lead_days"]), source="quote")]
    return out


# ---------------------------------------------------------------- reorder logic
@dataclass
class Assessment:
    material: str
    kind: str
    unit: str
    status: str = "OK"        # OK | ALERT | STOCK_UNKNOWN | NO_SUPPLIER | NO_DEMAND
    severity: str | None = None
    on_hand: float | None = None
    open_supply: float = 0.0
    mu_week: float = 0.0
    mu_day: float = 0.0
    sigma_day: float = 0.0
    lead_days: int | None = None
    lead_sd: float | None = None
    safety_stock: float | None = None
    rop: float | None = None
    position: float | None = None
    cover_days: float | None = None
    stockout_date: str | None = None
    order_by: str | None = None
    shortfall: float | None = None
    moq_base: int | None = None
    order_qty: int = 0
    supplier_id: str | None = None
    supplier_name: str | None = None
    payment_terms: str | None = None
    rfq_id: int | None = None
    price_piastres: int | None = None
    price_basis: int | None = None
    est_cost_egp: float | None = None
    est_cost_low_egp: float | None = None
    est_cost_high_egp: float | None = None
    supply_at_risk: float = 0.0          # open PO quantity whose ETA is after the stockout date (not counted)
    supply_detail: list | None = None    # every open quantity with its ETA and whether it protects the material
    price_source: str | None = None      # rfq_history | quote
    lead_source: str | None = None       # rfq_history | quote, "+actual(n)" when measured lead times were blended
    quote_id: int | None = None

    def to_dict(self):
        return {k: (None if isinstance(v, float) and not math.isfinite(v) else v)
                for k, v in asdict(self).items()}


def split_supply(open_supply, stockout_date):
    """open_supply: a number (v1) or a list of dict(qty, eta). Supply arriving AFTER the stockout date does not
    protect the material. Returns (protecting, at_risk, detail)."""
    if not isinstance(open_supply, (list, tuple)):
        return float(open_supply or 0), 0.0, None
    detail, prot, risk = [], 0.0, 0.0
    for s in open_supply:
        ok = s.get("eta") is None or stockout_date is None or s["eta"] <= stockout_date
        prot, risk = (prot + s["qty"], risk) if ok else (prot, risk + s["qty"])
        detail.append(dict(s, protects=ok))
    return prot, risk, detail


def assess_material(material, kind, mat_series: pd.Series, src, stock, open_supply,
                    policy: dict, as_of: str) -> Assessment:
    unit, factor = KIND_UNIT[kind]
    a = Assessment(material=material, kind=kind, unit=unit)
    win, sig_w = policy["window_weeks"], policy["sigma_weeks"]
    a.mu_week = float(mat_series.tail(win).mean())
    a.mu_day = a.mu_week / 7.0
    a.sigma_day = float(mat_series.tail(sig_w).std(ddof=1)) / math.sqrt(7.0) if len(mat_series) > 1 else 0.0
    if a.mu_week <= 0:
        a.status = "NO_DEMAND"
        return a
    if src is None:
        a.status = "NO_SUPPLIER"            # no purchasing history: cannot build a purchase line
        a.on_hand = stock
        return a
    a.supplier_id, a.supplier_name = src["supplier_id"], src["supplier_name"]
    rid = src["rfq_id"] if "rfq_id" in src else None
    a.payment_terms, a.rfq_id = src["payment_terms"], (None if rid is None or rid != rid else int(rid))
    a.price_source = src["price_source"] if "price_source" in src else "rfq_history"
    a.lead_source = src["lead_source"] if "lead_source" in src else "rfq_history"
    qid = src["quote_id"] if "quote_id" in src else None
    a.quote_id = None if qid is None or qid != qid else int(qid)
    a.price_piastres, a.price_basis = int(src["price_piastres"]), factor
    a.moq_base = int(round(src["moq_rfq_units"] * factor))
    a.lead_days = int(math.ceil(src["lead_mean"]))
    a.lead_sd = float(src["lead_sd"])
    z, review = policy["service_level_z"], policy["review_days"]
    a.safety_stock = z * math.sqrt(a.lead_days * a.sigma_day ** 2 + (a.mu_day * a.lead_sd) ** 2)
    a.rop = a.mu_day * a.lead_days + a.safety_stock
    if stock is None:
        a.open_supply = split_supply(open_supply, None)[0]
        a.status = "STOCK_UNKNOWN"          # never assume zero: the ledger has no opening record
        return a
    a.on_hand = float(stock)
    a.cover_days = a.on_hand / a.mu_day
    d0 = date.fromisoformat(as_of)
    a.stockout_date = (d0 + timedelta(days=a.cover_days)).isoformat()
    a.open_supply, a.supply_at_risk, a.supply_detail = split_supply(open_supply, a.stockout_date)
    a.position = a.on_hand + a.open_supply
    a.order_by = max(d0, d0 + timedelta(days=a.cover_days - a.lead_days)).isoformat()
    if a.position > a.rop:
        a.status = "OK"
        return a
    target = a.mu_day * (a.lead_days + review) + a.safety_stock
    a.shortfall = target - a.position
    a.order_qty = int(math.ceil(a.shortfall / a.moq_base) * a.moq_base)   # round UP to MOQ multiple
    a.severity = "critical" if a.cover_days < a.lead_days else "warning"
    a.status = "ALERT"
    per = a.order_qty / factor / 100.0
    a.est_cost_egp = round(per * a.price_piastres, 2)           # median of all quotes
    a.est_cost_low_egp = round(per * int(src["price_min"]), 2)   # cheapest quote seen
    a.est_cost_high_egp = round(per * int(src["price_max"]), 2)  # dearest quote seen
    return a
