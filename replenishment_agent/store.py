"""Agent-owned tables for sourcing, RFQs, quotes, notifications and delivery tracking.

They live next to the simulation tables (prefix ext_) and never modify the sealed history tables.
Created with CREATE TABLE IF NOT EXISTS, so calling ensure_schema() on every start is safe.
v2 / v3 databases are migrated once (migrate_rfq_tables), and the migration is safe to run twice.
v4 adds: bounced / replied_needs_review RFQ statuses, the inbox log, uploaded documents (rag.py).
"""
from db import tx


RFQ_TABLES = {
    "ext_rfqs": """
CREATE TABLE IF NOT EXISTS {name}(
    rfq_id              INTEGER PRIMARY KEY,
    rfq_number          TEXT NOT NULL UNIQUE,
    environment_id      INTEGER NOT NULL,
    purchase_request_id INTEGER REFERENCES purchase_requests(purchase_request_id),   -- NULL: sourcing RFQ
    supplier_id         TEXT NOT NULL,          -- suppliers.supplier_id, or ext_companies.company_id (CO-...)
    channel             TEXT NOT NULL CHECK(channel IN ('email','whatsapp','web_form','manual')),
    recipient           TEXT,
    language            TEXT NOT NULL CHECK(language IN ('en','ar')),
    subject             TEXT NOT NULL,          -- the version that is sent (in `language`)
    body                TEXT NOT NULL,
    subject_en          TEXT, body_en TEXT, subject_ar TEXT, body_ar TEXT,
    body_source         TEXT NOT NULL,
    purpose             TEXT NOT NULL DEFAULT 'replenishment' CHECK(purpose IN ('replenishment','sourcing','reminder')),
    reminder_of         INTEGER REFERENCES ext_rfqs(rfq_id),
    status              TEXT NOT NULL CHECK(status IN ('draft','pending_approval','approved','sent','quote_received',
                                                       'replied_needs_review','no_response','declined','bounced',
                                                       'cancelled')),
    created_by          TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    reply_due_date      TEXT,
    message_hash        TEXT,                   -- sha256 of what would be sent, recomputed on every edit
    approved_by         TEXT,
    approved_at_utc     TEXT,
    approved_hash       TEXT,                   -- message_hash at approval; send refuses if they differ
    sent_by             TEXT,
    sent_at_utc         TEXT,
    send_mode           TEXT CHECK(send_mode IS NULL OR send_mode IN ('simulated','mailto','smtp','manual')),
    sent_to             TEXT,
    updated_by          TEXT,
    updated_at_utc      TEXT,
    message_id          TEXT,                   -- v4: Message-ID of the email, replies are matched by it
    send_started_at_utc TEXT,                   -- v4: set just before a real send; blocks a second send after a crash
    bounce_reason       TEXT,                   -- v4: why delivery failed (from the bounce email)
    last_reply_at_utc   TEXT
);""",
    "ext_rfq_lines": """
CREATE TABLE IF NOT EXISTS {name}(
    rfq_line_id         INTEGER PRIMARY KEY,
    rfq_id              INTEGER NOT NULL REFERENCES ext_rfqs(rfq_id),
    purchase_request_line_id INTEGER REFERENCES purchase_request_lines(purchase_request_line_id),  -- NULL: sourcing
    stock_item_id       INTEGER NOT NULL REFERENCES stock_items(stock_item_id),
    material            TEXT NOT NULL,
    unit                TEXT NOT NULL,
    qty_base_units      INTEGER NOT NULL,
    needed_by           TEXT NOT NULL,
    supplier_product_name TEXT,
    supplier_product_code TEXT
);""",
}

SCHEMA = """
-- products found on supplier websites, matched to our materials (a human confirms each match)
CREATE TABLE IF NOT EXISTS ext_catalog_items(
    catalog_item_id   INTEGER PRIMARY KEY,
    supplier_id       TEXT NOT NULL REFERENCES suppliers(supplier_id),
    source_url        TEXT NOT NULL,
    product_name      TEXT NOT NULL,
    product_code      TEXT,
    matched_material  TEXT,
    match_score       REAL,
    status            TEXT NOT NULL DEFAULT 'candidate' CHECK(status IN ('candidate','confirmed','rejected')),
    scraped_at_utc    TEXT NOT NULL,
    decided_by        TEXT,
    decided_at_utc    TEXT,
    UNIQUE(supplier_id, product_name, source_url)
);
-- contact details found while scraping (mailto links, quotation forms)
CREATE TABLE IF NOT EXISTS ext_supplier_contacts_found(
    supplier_id     TEXT NOT NULL REFERENCES suppliers(supplier_id),
    kind            TEXT NOT NULL CHECK(kind IN ('email','form','phone')),
    value           TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    found_at_utc    TEXT NOT NULL,
    UNIQUE(supplier_id, kind, value)
);

-- ext_rfqs and ext_rfq_lines: see RFQ_TABLES above (also used to migrate v2 databases)
CREATE TABLE IF NOT EXISTS ext_rfq_events(
    event_id        INTEGER PRIMARY KEY,
    rfq_id          INTEGER NOT NULL REFERENCES ext_rfqs(rfq_id),
    event_at_utc    TEXT NOT NULL,
    actor           TEXT NOT NULL,
    new_status      TEXT NOT NULL,
    reason          TEXT NOT NULL
);

-- supplier replies with prices
CREATE TABLE IF NOT EXISTS ext_quotes(
    quote_id          INTEGER PRIMARY KEY,
    rfq_id            INTEGER NOT NULL REFERENCES ext_rfqs(rfq_id),
    received_at_utc   TEXT NOT NULL,
    source            TEXT NOT NULL,
    raw_text          TEXT NOT NULL,
    extracted_by      TEXT NOT NULL,
    extraction_method TEXT NOT NULL,
    status            TEXT NOT NULL CHECK(status IN ('extracted','confirmed','rejected')),
    decided_by        TEXT,
    decided_at_utc    TEXT
);
CREATE TABLE IF NOT EXISTS ext_quote_lines(
    quote_line_id           INTEGER PRIMARY KEY,
    quote_id                INTEGER NOT NULL REFERENCES ext_quotes(quote_id),
    rfq_line_id             INTEGER NOT NULL REFERENCES ext_rfq_lines(rfq_line_id),
    unit_price_piastres     INTEGER NOT NULL CHECK(unit_price_piastres > 0),
    price_basis_base_units  INTEGER NOT NULL CHECK(price_basis_base_units > 0),
    moq_base_units          INTEGER,
    lead_days               INTEGER,
    valid_until             TEXT,
    evidence                TEXT
);
CREATE TABLE IF NOT EXISTS ext_po_quote_links(
    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(purchase_order_id),
    quote_id          INTEGER NOT NULL REFERENCES ext_quotes(quote_id),
    PRIMARY KEY(purchase_order_id, quote_id)
);

-- delivery tracking: one row per status update the supplier / carrier / warehouse reports
CREATE TABLE IF NOT EXISTS ext_shipment_events(
    event_id          INTEGER PRIMARY KEY,
    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(purchase_order_id),
    status            TEXT NOT NULL CHECK(status IN ('sent','acknowledged','in_production','shipped','in_transit',
                                                     'out_for_delivery','delivered','delayed','exception')),
    event_at_utc      TEXT NOT NULL,
    recorded_at_utc   TEXT NOT NULL,
    actor             TEXT NOT NULL,
    source            TEXT NOT NULL,
    carrier           TEXT,
    tracking_number   TEXT,
    eta_date          TEXT,
    note              TEXT
);
-- what was physically put on the truck (can differ from what was ordered)
CREATE TABLE IF NOT EXISTS ext_shipment_lines(
    shipment_line_id      INTEGER PRIMARY KEY,
    event_id              INTEGER NOT NULL REFERENCES ext_shipment_events(event_id),
    purchase_order_line_id INTEGER NOT NULL REFERENCES purchase_order_lines(purchase_order_line_id),
    qty_base_units        INTEGER NOT NULL CHECK(qty_base_units >= 0)
);

-- every alert raised and every message prepared (sent or dry run)
CREATE TABLE IF NOT EXISTS ext_notifications(
    notification_id INTEGER PRIMARY KEY,
    dedupe_key      TEXT NOT NULL,
    kind            TEXT NOT NULL,
    severity        TEXT NOT NULL,
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    channels        TEXT NOT NULL,
    created_at_utc  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ext_outbox(
    message_id      INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL,
    ref             TEXT,
    channel         TEXT NOT NULL,
    recipient       TEXT,
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    status          TEXT NOT NULL CHECK(status IN ('dry_run','sent','failed','manual')),
    file_path       TEXT,
    error           TEXT,
    created_at_utc  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ext_inbox_seen(
    message_key     TEXT PRIMARY KEY,
    handled_as      TEXT NOT NULL,
    seen_at_utc     TEXT NOT NULL
);

-- v3: supplier contacts a PERSON entered and verified (preferred over suppliers_contacts.json)
CREATE TABLE IF NOT EXISTS ext_supplier_contacts(
    contact_id      INTEGER PRIMARY KEY,
    environment_id  INTEGER NOT NULL,
    supplier_id     TEXT NOT NULL REFERENCES suppliers(supplier_id),
    channel         TEXT NOT NULL CHECK(channel IN ('email','whatsapp','web_form')),
    address         TEXT NOT NULL,
    language        TEXT NOT NULL CHECK(language IN ('en','ar')),
    active          INTEGER NOT NULL DEFAULT 1,
    verified_by     TEXT NOT NULL,
    verified_at_utc TEXT NOT NULL,
    created_by      TEXT NOT NULL,
    created_at_utc  TEXT NOT NULL,
    UNIQUE(environment_id, supplier_id, channel, address)
);

-- v3: per PO line, what the supplier confirmed and when it is now expected (PO lines themselves are frozen)
CREATE TABLE IF NOT EXISTS ext_po_line_status(
    purchase_order_line_id INTEGER PRIMARY KEY REFERENCES purchase_order_lines(purchase_order_line_id),
    purchase_order_id      INTEGER NOT NULL REFERENCES purchase_orders(purchase_order_id),
    environment_id         INTEGER NOT NULL,
    confirmed_qty          INTEGER CHECK(confirmed_qty IS NULL OR confirmed_qty >= 0),
    promised_date          TEXT,
    current_eta            TEXT,
    updated_by             TEXT NOT NULL,
    updated_at_utc         TEXT NOT NULL
);

-- v3: companies found in business directories / imported lists that may sell our materials. NOT registered
-- suppliers (the suppliers master is sealed): they can receive RFQs; ordering from one needs it added to the master.
CREATE TABLE IF NOT EXISTS ext_companies(
    company_id      TEXT PRIMARY KEY,               -- CO-00001
    environment_id  INTEGER NOT NULL,
    name            TEXT NOT NULL,
    city            TEXT,
    category        TEXT,
    products        TEXT,                           -- what they say they sell (free text), used for matching
    phone           TEXT,
    whatsapp        TEXT,                           -- +20... (Egyptian mobiles are WhatsApp candidates)
    email           TEXT,
    website         TEXT,
    form_url        TEXT,
    source          TEXT NOT NULL,                  -- csv | directory name | manual
    source_url      TEXT,
    status          TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','do_not_contact','rejected')),
    added_by        TEXT NOT NULL,
    added_at_utc    TEXT NOT NULL,
    updated_by      TEXT,
    updated_at_utc  TEXT,
    UNIQUE(environment_id, name)
);

-- v3: business date of each goods receipt (the ledger itself only accepts real, non-backdated times)
CREATE TABLE IF NOT EXISTS ext_receipt_dates(
    goods_receipt_id   INTEGER PRIMARY KEY REFERENCES goods_receipts(goods_receipt_id),
    purchase_order_id  INTEGER NOT NULL REFERENCES purchase_orders(purchase_order_id),
    receipt_date       TEXT NOT NULL,
    partial            INTEGER NOT NULL,
    recorded_by        TEXT NOT NULL,
    recorded_at_utc    TEXT NOT NULL
);

-- v3: measured lead time per received PO line (receipt date - sent date), fed back into planning
CREATE TABLE IF NOT EXISTS ext_actual_lead_times(
    lead_time_id           INTEGER PRIMARY KEY,
    environment_id         INTEGER NOT NULL,
    purchase_order_id      INTEGER NOT NULL REFERENCES purchase_orders(purchase_order_id),
    purchase_order_line_id INTEGER NOT NULL UNIQUE REFERENCES purchase_order_lines(purchase_order_line_id),
    supplier_id            TEXT NOT NULL,
    material               TEXT NOT NULL,
    sent_date              TEXT NOT NULL,
    receipt_date           TEXT NOT NULL,
    lead_days              INTEGER NOT NULL CHECK(lead_days >= 0),
    recorded_by            TEXT NOT NULL,
    recorded_at_utc        TEXT NOT NULL
);

-- v4: every email read from the procurement mailbox, what it was, which RFQ it belongs to, what the agent did.
-- needs_person=1 rows are the "needs a person" list (unmatched / unknown sender): never guessed.
CREATE TABLE IF NOT EXISTS ext_inbox_messages(
    inbox_id        INTEGER PRIMARY KEY,
    environment_id  INTEGER NOT NULL,
    message_key     TEXT NOT NULL UNIQUE,
    received_at_utc TEXT NOT NULL,
    sender          TEXT,
    subject         TEXT,
    in_reply_to     TEXT,
    references_hdr  TEXT,
    body_text       TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK(kind IN ('reply','bounce','auto_reply','po_update','other')),
    rfq_id          INTEGER REFERENCES ext_rfqs(rfq_id),
    matched_by      TEXT,
    outcome         TEXT NOT NULL,
    needs_person    INTEGER NOT NULL DEFAULT 0,
    resolved_by     TEXT,
    resolved_at_utc TEXT,
    resolution      TEXT,
    created_at_utc  TEXT NOT NULL
);

-- v4: a person allowed the form helper (formfill.py) for this supplier / company's OWN website form
CREATE TABLE IF NOT EXISTS ext_form_prefill(
    party_id        TEXT NOT NULL,
    environment_id  INTEGER NOT NULL,
    enabled_by      TEXT NOT NULL,
    enabled_at_utc  TEXT NOT NULL,
    PRIMARY KEY(environment_id, party_id)
);

-- v4: files people upload (quotes, price lists, specs, CoA, MSDS ...). Text is split into chunks for search (rag.py)
CREATE TABLE IF NOT EXISTS ext_documents(
    document_id     INTEGER PRIMARY KEY,
    environment_id  INTEGER NOT NULL,
    file_name       TEXT NOT NULL,
    sha256          TEXT NOT NULL,
    file_type       TEXT NOT NULL,
    size_bytes      INTEGER NOT NULL,
    kind            TEXT NOT NULL CHECK(kind IN ('quote','price_list','spec','coa','msds','contract','other')),
    supplier_id     TEXT,
    rfq_id          INTEGER REFERENCES ext_rfqs(rfq_id),
    material        TEXT,
    status          TEXT NOT NULL CHECK(status IN ('indexed','no_text')),
    text_chars      INTEGER NOT NULL,
    note            TEXT,
    uploaded_by     TEXT NOT NULL,
    uploaded_at_utc TEXT NOT NULL,
    full_text       TEXT,
    UNIQUE(environment_id, sha256)
);
CREATE TABLE IF NOT EXISTS ext_document_chunks(
    chunk_id        INTEGER PRIMARY KEY,
    document_id     INTEGER NOT NULL REFERENCES ext_documents(document_id),
    seq             INTEGER NOT NULL,
    page            INTEGER,
    text            TEXT NOT NULL
);
"""


ADDED_COLUMNS = {   # columns added after the first release: added to existing databases on start
    "ext_rfq_lines": {"supplier_product_name": "TEXT", "supplier_product_code": "TEXT"},
    "ext_rfq_events": {"old_status": "TEXT"},
    "ext_quote_lines": {"promised_delivery_date": "TEXT"},
    "ext_companies": {"verified_by": "TEXT", "verified_at_utc": "TEXT"},
    "ext_quotes": {"environment_id": "INTEGER", "source_note": "TEXT", "confidence": "TEXT", "review_flags": "TEXT",
                   "inbox_id": "INTEGER", "document_id": "INTEGER"},
}


def _table_sql(con, name):
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row[0] if row else None


def _cols(con, name):
    return [r[1] for r in con.execute(f"PRAGMA table_info({name})")]


def _rebuild(con, name, status_map=None):
    """Copy a v2 table into its v3 definition (SQLite cannot change a CHECK constraint in place)."""
    tmp = f"{name}__v3"
    con.execute(f"DROP TABLE IF EXISTS {tmp}")
    con.execute(RFQ_TABLES[name].replace("{name}", tmp))
    new = set(_cols(con, tmp))
    common = [c for c in _cols(con, name) if c in new]
    select = [(f"CASE status {' '.join(f'WHEN {a!r} THEN {b!r}' for a, b in status_map.items())} ELSE status END"
               if status_map and c == "status" else c) for c in common]
    con.execute(f"INSERT INTO {tmp}({','.join(common)}) SELECT {','.join(select)} FROM {name}")
    con.execute(f"DROP TABLE {name}")
    con.execute(f"ALTER TABLE {tmp} RENAME TO {name}")


def migrate_rfq_tables(con) -> list[str]:
    """v2 / v3 -> v4. Safe to run any number of times: does nothing once the tables are v4."""
    rfqs, lines = _table_sql(con, "ext_rfqs"), _table_sql(con, "ext_rfq_lines")
    todo = []
    v2 = bool(rfqs) and "pending_approval" not in rfqs
    if rfqs and (v2 or "replied_needs_review" not in rfqs):       # v2 or v3 -> v4 (new statuses and columns)
        todo.append("ext_rfqs")
    if lines and "purchase_request_line_id INTEGER NOT NULL" in lines:
        todo.append("ext_rfq_lines")
    if not todo:
        return []
    import workflow as wf                       # lazy: workflow does not import store
    before = len(con.execute("PRAGMA foreign_key_check").fetchall())
    con.execute("PRAGMA foreign_keys=OFF")      # only possible outside a transaction
    try:
        with tx(con):
            if "ext_rfqs" in todo:
                _rebuild(con, "ext_rfqs", {"quoted": "quote_received"})
            if v2:
                con.execute("UPDATE ext_rfqs SET subject_en=subject, body_en=body WHERE language='en' AND body_en IS NULL")
                con.execute("UPDATE ext_rfqs SET subject_ar=subject, body_ar=body WHERE language='ar' AND body_ar IS NULL")
                for r in con.execute("SELECT * FROM ext_rfqs").fetchall():
                    h = wf.rfq_message_hash(r)
                    ev = con.execute("SELECT actor, event_at_utc FROM ext_rfq_events WHERE rfq_id=? AND new_status="
                                     "'approved' ORDER BY event_id DESC LIMIT 1", (r["rfq_id"],)).fetchone()
                    snt = con.execute("SELECT actor, event_at_utc FROM ext_rfq_events WHERE rfq_id=? AND new_status="
                                      "'sent' ORDER BY event_id LIMIT 1", (r["rfq_id"],)).fetchone()
                    # v2 approvals are taken at face value: the text could not be edited in v2
                    con.execute("UPDATE ext_rfqs SET message_hash=?, approved_by=?, approved_at_utc=?, approved_hash=?, "
                                "sent_by=?, sent_at_utc=?, send_mode=? WHERE rfq_id=?",
                                (h, ev[0] if ev else None, ev[1] if ev else None, h if ev else None,
                                 snt[0] if snt else None, snt[1] if snt else None, "simulated" if snt else None,
                                 r["rfq_id"]))
            if "ext_rfq_lines" in todo:
                _rebuild(con, "ext_rfq_lines")
            after = con.execute("PRAGMA foreign_key_check").fetchall()
            if len(after) > before:                     # refuse only problems the migration itself created
                raise RuntimeError(f"RFQ migration broke foreign keys: {[tuple(b) for b in after[:5]]}")
    finally:
        con.execute("PRAGMA foreign_keys=ON")
    return todo


def ensure_schema(con):
    for name, ddl in RFQ_TABLES.items():          # fresh databases get v3 directly
        if _table_sql(con, name) is None:
            con.executescript(ddl.replace("{name}", name))
    con.executescript(SCHEMA)
    for table, cols in ADDED_COLUMNS.items():
        have = set(_cols(con, table))
        for col, typ in cols.items():
            if col not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    migrate_rfq_tables(con)
    con.execute("UPDATE ext_quotes SET environment_id=(SELECT environment_id FROM ext_rfqs r WHERE r.rfq_id=ext_quotes.rfq_id)"
                " WHERE environment_id IS NULL")
