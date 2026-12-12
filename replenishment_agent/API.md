# Replenishment Agent API (v4)

For the team building the production website. The website talks to the agent **only** through this JSON API.
Interactive docs with every field: `http://<host>:8000/docs`. A bare test page: `http://<host>:8000/`.

```
set AGENT_DB=work.db                      (a COPY of the database; the original is refused)
uvicorn api:app --host 127.0.0.1 --port 8000
```

## Ground rules

**Autonomy level 1.** The agent prepares the work (alerts, RFQ drafts, purchase requests, PO drafts) and people decide.
Every rule below is enforced inside the agent, not in the website. The website cannot bypass a rule. It can only show the refusal.

| Rule | Refusal |
|---|---|
| An RFQ is sent only when `status = approved` | 409 |
| The approver is not the creator, and not the person who last edited the text | 403 |
| The agent (`replenishment_agent`) never approves or sends | 403 |
| Editing an approved RFQ voids the approval (back to `pending_approval`) | (status changes) |
| A send re-checks that the text is unchanged since approval (`message_hash = approved_hash`). If not, the approval is voided | 409 |
| One send per RFQ. Sending again needs a new RFQ (e.g. a reminder) and a new approval | 409 |
| RFQ text never contains a price, discount, % or commitment, and keeps "does not commit us to a purchase" | 422 |
| Quote units: chemicals per `kg` or `ton`; packaging per `piece` or `1000` | 422 |
| Goods receipts may be partial and never exceed what is still open | 422 |
| Approving a purchase request or PO needs a role at least as high as the approval band (policy.json) | 403 |
| v4, real email (`smtp`): kill switch off, sandbox opt-in, address on the allowlist AND verified by a person, hourly/daily limits | 403 |
| v4: an RFQ whose send started but did not finish is blocked until a person checks the Sent folder | 409 |
| v4: a parsed reply is a DRAFT quote; only a person confirms it, and only confirmed quotes reach a PO | 403 / (not used) |

### Who is calling (authentication assumption)

Every write sends two headers:

```
X-User: sara_buyer                 the person's name; stored as the actor on every row and audit event
X-Role: buyer                      viewer | buyer | warehouse | procurement_manager | finance_director
```

**Assumption:** the website logs the person in and sets these headers. The API trusts them. Run the API behind the
website's backend or a gateway, and never expose it directly to the internet. A real login system (SSO, tokens) belongs to the
website team. Missing headers return 401, and a role that may not act returns 403. GET requests need no headers.

| Role | Can |
|---|---|
| buyer | prepare / edit / send RFQs, enter quotes, add companies, draft and send POs, delivery updates, receipts |
| procurement_manager | everything a buyer can, plus approve (bands up to 1,000,000 EGP) |
| finance_director | approve anything |
| warehouse | delivery updates, receipts |
| viewer | read only |

### Errors

```json
{"error": "NotAllowed", "detail": "maker and checker must be different people (you created this RFQ)"}
```
404 not found, 401 no user/role, 403 not allowed (who), 409 wrong state (what), 422 bad input.

### Units and dates

* Quantities are in **base units**: grams (`unit: "g"`) for chemicals, pieces (`unit: "pcs"`) for packaging. Show
  grams / 1000 as kg. Every row carries `unit`.
* Quote entry is the exception: `price_egp` per `kg` or `piece` (or `ton` / `1000`), and `moq` in kg or pieces, as the supplier writes them.
* Money in API responses is EGP (`*_egp`). The database stores piastres (`*_piastres`, 1 EGP = 100 piastres).
* Dates are `YYYY-MM-DD`. **Business clock:** `today` defaults to the date of the data (`GET /health` → `today`). Set env
  `AGENT_TODAY` (or send `today` / `on` / `received_on`) when running on live data.
* Arabic text: show `body_ar` / `subject_ar` with `dir="rtl"`. Each RFQ carries `text_direction: {"en":"ltr","ar":"rtl"}`.

### Status flows

```
RFQ:       draft -> pending_approval -> approved -> sent -> quote_received | replied_needs_review | no_response
                                                          | declined | bounced | cancelled
           (approved -> pending_approval when edited; no_response -> quote_received when a late reply arrives;
            replied_needs_review -> quote_received when a person confirms the draft quote;
            bounced is final: a resend is a NEW RFQ via POST /rfq/{id}/redo, approved again)
PO:        draft -> approved -> sent -> partially_received -> received | cancelled           (po_status)
delivery:  sent -> confirmed_by_supplier -> shipped -> in_transit -> partially_received -> received
           delayed = past its ETA and not fully received                                   (tracking_status)
```

---

## Stock

### GET /stock
One row per material. `rag` is the dashboard colour: `red` = order now (cover shorter than lead time), `amber` = order
soon or supply at risk, `green` = fine, `grey` = cannot judge (stock unknown / no supplier / no demand).
```json
{"as_of": "2026-06-30", "rows": [
  {"material": "Carbomer_Ultrez_20", "kind": "chemical", "unit": "g", "status": "ALERT", "rag": "red",
   "severity": "critical", "on_hand": 461399.0, "open_supply": 0.0, "supply_at_risk": 0.0, "cover_days": 7.9,
   "rop": 723826.5, "safety_stock": 140515.0, "lead_days": 10, "lead_sd": 0.0, "stockout_date": "2026-07-07",
   "order_by": "2026-06-30", "order_qty": 1000000, "supplier_id": "SUP-EG-04", "price_source": "rfq_history",
   "lead_source": "rfq_history", "quote_id": null, "est_cost_egp": 278460.0}]}
```
`status`: OK | ALERT | STOCK_UNKNOWN | NO_SUPPLIER | NO_DEMAND. `price_source` / `lead_source` say where the numbers
come from: `rfq_history`, `quote` (a valid confirmed quote overrides history), or `...+actual(n)` once n measured lead times were blended in.
`supply_at_risk` is quantity on order that arrives after the stockout date. It is not counted as cover.

### POST /stock/{material}/count (warehouse, buyer)
`{"qty": 400}` in kg for chemicals, pieces for packaging. The counted stock is recorded in the ledger, never as a direct edit:
a lower count becomes a negative adjustment. A higher count, or the first count of a material, is allowed only in a
demo / sandbox environment, through a labelled "sandbox stock entry" receipt (the ledger accepts positive stock only from receipts).
Returns `before` / `after` in base units and the material's new `/stock` row.

### GET /alerts?today=
What to order and why, materials that need sourcing, late / at-risk deliveries, and RFQs waiting too long for a reply.
```json
{"as_of": "2026-06-30", "today": "2026-06-30",
 "replenishment": [{"material": "Carbomer_Ultrez_20", "rag": "red", "order_qty": 1000000, "...": "...",
   "why": "7.9 days of stock left, lead time 10 days: order NOW, stock runs out before a new order can arrive"}],
 "needs_sourcing": [{"material": "Aloe_Vera_Extract_10X", "kind": "chemical", "unit": "g", "avg_weekly_need": 544424,
   "suggested_rfq_qty": 2178000, "candidate_suppliers": ["SUP-EG-01", "SUP-EG-02", "SUP-EG-03", "SUP-EG-04"],
   "why": "no purchase history and no valid quote: ask suppliers for a quotation"}],
 "stock_unknown": [], "deliveries": [ "... same objects as GET /deliveries alerts ..." ],
 "rfq_followups_due": [{"rfq_id": 1, "rfq_number": "RFQ-3-00001", "supplier_id": "SUP-EG-04", "days_waited": 6,
   "action": "POST /rfq/followups marks it no_response and drafts a reminder for approval"}]}
```

## RFQs (requests for quotation)

### POST /rfq/prepare (buyer)
The **agent** drafts the RFQs (`created_by: replenishment_agent`), so any person may approve them. Three ways:
```json
{"from_alerts": true}                                       // current alerts -> draft purchase request -> RFQs
{"purchase_request_id": 2}                                  // RFQs for an existing purchase request
{"materials": [{"material": "Glycerin_BP_99.5", "qty": 500000, "needed_by": "2026-07-21"}],
 "suppliers": ["SUP-EG-01", "CO-00003"],                    // registered suppliers and/or directory companies
 "all_matching_companies": true}                            // + every active company that may sell each material
```
`qty` is optional (default: `sourcing_rfq_weeks` of average need). Response: the created RFQs, each already `pending_approval`:
```json
{"purchase_request_id": 2, "created": [{
  "rfq_id": 1, "rfq_number": "RFQ-3-00001", "supplier_id": "SUP-EG-04", "purpose": "replenishment",
  "channel": "email", "recipient": "rfq@supplier.example", "language": "ar",
  "subject_en": "[RFQ-3-00001] Request for quotation", "body_en": "Dear Clariant Chemicals Egypt, ...",
  "subject_ar": "[RFQ-3-00001] طلب عرض سعر", "body_ar": "السادة / Clariant Chemicals Egypt ...",
  "subject": "... the version that will be sent (language) ...", "body": "...",
  "status": "pending_approval", "created_by": "replenishment_agent", "approved_by": null, "approved_at_utc": null,
  "message_hash": "897a33c9...", "approved_hash": null, "sent_by": null, "sent_at_utc": null, "send_mode": null,
  "lines": [{"rfq_line_id": 1, "material": "Carbomer_Ultrez_20", "unit": "g", "qty_base_units": 1000000,
             "needed_by": "2026-07-10", "supplier_product_name": null, "supplier_product_code": null}],
  "can_send": false, "text_direction": {"en": "ltr", "ar": "rtl"}, "quotes": []}]}
```
**Send button:** enable it only when `can_send` is true. Show `approved_by` / `approved_at_utc` next to it.

### GET /rfq?status=&purchase_request_id=  ·  GET /rfq/{id}
A list of RFQ objects as above. `GET /rfq/{id}` adds `events` (the audit trail: who did what, when, and why).

### PUT /rfq/{id} (buyer)
```json
{"body_ar": "...", "subject_en": "...", "language": "en", "recipient": "sales@x.example", "channel": "email"}
```
Any subset. Editing an `approved` RFQ voids the approval: the response shows `status: "pending_approval"` and `approved_by: null`.
Text with a price, discount or commitment, or without the no-commitment sentence, returns 422.

### POST /rfq/{id}/approve (buyer, procurement_manager, finance_director)
`{"note": "checked quantities"}` (optional). Returns the RFQ with `status: "approved"`, `approved_by` and `can_send: true`.
```json
403 {"error": "NotAllowed", "detail": "approve: the agent (replenishment_agent) can prepare but never approve"}
```

### POST /rfq/approve-batch (approvers)  ·  POST /rfq/send-batch (buyer)
For asking many companies at once. The person reviews the list, then:
```json
{"rfq_ids": [9, 10, 11], "note": "reviewed list of 11 glycerin suppliers"}
```
```json
{"results": [{"rfq_id": 9, "ok": true, "status": "approved"},
             {"rfq_id": 10, "ok": false, "error": "maker and checker must be different people (you edited this RFQ)"}]}
```
Every RFQ still passes every rule on its own, and one refusal does not stop the others. `send-batch` returns one send result per RFQ (see below).
v4: every `send-batch` result has `status`: `sent` | `manual_pending` | `refused` (a rule; nothing left) | `failed`
(mail server; nothing marked sent). Real emails are `send_pause_seconds` apart.
```json
{"results": [{"rfq_id": 9, "ok": true, "status": "sent", "mode": "smtp", "to": "sales@nile-chem.example",
              "message_id": "<1797...RFQ-3-00009@ourcompany.com>", "rfq_status": "sent"},
             {"rfq_id": 10, "ok": false, "status": "refused",
              "error": "RFQ-3-00010: sales@new-co.example is not a VERIFIED contact of CO-00012. ..."},
             {"rfq_id": 11, "ok": false, "status": "failed",
              "error": "RFQ-3-00011: SMTP send failed at login (login refused: ...); RFQ stays approved, nothing marked sent"}]}
```

### POST /rfq/{id}/send (buyer)
What happens depends on `send_mode` in messaging.json (see `GET /health`):

| send_mode | Email RFQ | WhatsApp RFQ | Web-form / phone RFQ |
|---|---|---|---|
| `simulated` (default) | written to outbox only | written to outbox only | written to outbox only |
| `mailto` | returns `link` (`mailto:`): the person opens it and presses Send | returns `link` (`https://wa.me/...`) | text returned, then call `mark-sent` |
| `smtp` | sent by company SMTP, only to a **verified** address on `recipient_allowlist` (v4) | returns `link` | text returned, then call `mark-sent` |

v4: the email is ONE message, supplier's language first and the other below, plain text + HTML (Arabic right-to-left),
subject `RFQ-3-00009 - Request for quotation / طلب عرض سعر`, Reply-To the procurement mailbox. The `message_id` is
stored on the RFQ and used to match the reply. Refusals (403, nothing sent, RFQ stays approved):
`kill switch is ON`, `sandbox/demo` (needs env `AGENT_RFQ_SEND_MODE=smtp`), `not on recipient_allowlist`,
`not a VERIFIED contact`, `send_limit_per_hour` / `send_limit_per_day`. A mail-server failure is 409 (`SendFailed`),
also with nothing marked sent.

```json
{"mode": "mailto", "status": "sent", "to": "sales@nile-chem.example",
 "link": "mailto:sales@nile-chem.example?subject=%5BRFQ-3-00009%5D...&body=...",
 "note": "open the link and press Send in your own mail client / WhatsApp",
 "rfq_id": 9, "rfq_number": "RFQ-3-00009", "rfq_status": "sent", "rfq": {"...": "..."}}
```
`status: "manual_pending"` means a person still has to submit the text on the supplier's website and then call
`POST /rfq/{id}/mark-sent`. A second send returns 409.

### POST /rfq/{id}/mark-sent · /submit · /cancel (buyer)
`mark-sent`: after a web-form submission. `submit`: draft → pending_approval. `cancel`: final.

### POST /rfq/followups (buyer)
`{"today": "2026-07-10"}` (optional). RFQs sent more than `rfq_followup_days` ago without a reply are set to `no_response`,
and one reminder RFQ per RFQ is drafted (`purpose: "reminder"`, `reminder_of`). The reminder needs approval again.
```json
{"marked_no_response": [{"rfq_id": 1, "rfq_number": "RFQ-3-00001", "supplier_id": "SUP-EG-04", "days_waited": 10,
                         "reminder_rfq_id": 12}],
 "reminders": [{"rfq_id": 12, "status": "pending_approval", "subject_en": "[RFQ-3-00012] Reminder: request for quotation (ref RFQ-3-00001)", "...": "..."}]}
```

## Quotes (supplier replies)

### POST /quotes (buyer)
The buyer types the supplier's reply (email, phone call or PDF). The person typing it is the check, so the quote is saved as confirmed.
```json
{"rfq_id": 1, "received_on": "2026-07-02", "source_note": "phone call with Mr Ahmed",
 "lines": [{"rfq_line_id": 1, "price_egp": 88.5, "per": "kg", "moq": 100, "lead_time_days": 6,
            "promised_delivery_date": "2026-07-08", "valid_until": "2026-07-30"}]}
```
`material` may be given instead of `rfq_line_id`. The RFQ must be `sent` or `no_response`, and becomes `quote_received`.
```json
{"quote_id": 1, "lines": [{"material": "Carbomer_Ultrez_20", "supplier_id": "SUP-EG-04", "price_egp_per_unit": 88.5,
  "price_unit": "kg", "moq_display": 100.0, "lead_days": 6, "promised_delivery_date": "2026-07-08",
  "valid_until": "2026-07-30", "received_on": "2026-07-02", "age_days": 0, "expired": false,
  "registered_supplier": 1, "...": "..."}]}
```
```json
422 {"error": "InvalidInput", "detail": "price per 'piece' is not valid for chemicals; use kg, ton"}
```
From then on, the newest valid quote from a **registered supplier** replaces the old RFQ history for that material in
`/stock`: supplier, price, MOQ and lead time. A "needs sourcing" material stops being one. Quotes from directory companies
(`registered_supplier: 0`) are compared but cannot drive a purchase order until the data team adds the company to the suppliers master.

### POST /quotes/parse (buyer) · POST /quotes/{id}/confirm · /reject
`{"rfq_id": 1, "text": "<pasted email reply>"}`: the agent extracts the prices. Such a quote must be **confirmed** by a person before it is used.

### GET /quotes?material=Carbomer_Ultrez_20&include_expired=true
The newest quote per supplier, cheapest valid first. Without `material`, all quotes are grouped by material.
```json
{"material": "Carbomer_Ultrez_20", "today": "2026-07-02", "suppliers": [
  {"quote_id": 1, "supplier_id": "SUP-EG-04", "supplier_name": "Clariant Chemicals Egypt", "price_egp_per_unit": 88.5,
   "price_unit": "kg", "moq_display": 100.0, "lead_days": 6, "promised_delivery_date": "2026-07-08",
   "valid_until": "2026-07-30", "received_on": "2026-07-02", "age_days": 0, "expired": false,
   "extraction_method": "manual_entry", "decided_by": "sara_buyer"}]}
```
`expired`: `valid_until` is before today, or there is no validity date and the quote is older than `quote_max_age_days` (30).

## Suppliers and companies

### GET /suppliers · POST /suppliers/{id}/contacts (buyer)
The 10 registered suppliers with their contacts. Add a verified contact (`verified_by` = X-User):
```json
{"channel": "email", "address": "rfq@supplier.example", "language": "ar"}       // or whatsapp "+2010...", web_form URL
```

### Companies: everyone who may sell a material
Companies from business directories or imported lists. They are not registered suppliers. They can receive RFQs, and their quotes are compared.

| Endpoint | Body / query |
|---|---|
| `GET /companies?material=Glycerin_BP_99.5` | matching companies: `match: "product"` (names the material) first, then `"category"` |
| `GET /companies` | all active companies |
| `POST /companies` | `{"name": "...", "phone": "0103-3330-150", "email": "...", "category": "كيماويات", "products": "Glycerin, Citric acid"}` |
| `POST /companies/import` | `{"csv": "name,phone,whatsapp,email,website,form_url,city,category,products,source_url\n..."}` |
| `POST /companies/discover` | `{"material": "Glycerin_BP_99.5", "city": "Cairo", "max": 15}`: Gemini + Google Search returns CANDIDATES (`rows`, `csv`, `dropped`, `google_sources`). Nothing is saved. A person checks each row, fills `verified_by`, and sends the CSV to `/companies/import`. 503 if Gemini is not configured |
| `POST /companies/scrape` | `{"directory": "yellowpages_eg", "url": "<search page>"}`: only if switched on in directories.json |
| `POST /companies/{id}/status` | `{"status": "do_not_contact"}`: the company is never asked again |

```json
{"material": "Glycerin_BP_99.5", "kind": "chemical", "companies": [
  {"company_id": "CO-00001", "name": "شركة النيل للكيماويات", "phone": "+201033330150 | +20225910000",
   "whatsapp": "+201033330150", "email": "sales@nile-chem.example", "status": "active", "match": "product",
   "can_contact_by": ["email", "whatsapp", "phone"]}]}
```
Egyptian mobile numbers (010/011/012/015) are stored as `+20...` and used as WhatsApp. The RFQ channel for a company is
email if known, else WhatsApp, else its web form, else phone (a person calls).

## Purchase requests and orders

| Endpoint | Notes |
|---|---|
| `GET /purchase-requests?status=` | with `approval_required`, `total_est_cost_egp`, `lines` |
| `POST /purchase-requests/{id}/approve` or `/reject` | `{"note": "..."}`. The role must reach `approval_required` |
| `POST /purchase-orders?purchase_request_id=2` | one draft PO per supplier, using the best confirmed quote per line |
| `GET /purchase-orders?status=` | with `total_egp`, `approval_required`, `lines`, `events` |
| `POST /purchase-orders/{id}/approve` | a second person, with a role that reaches the band of the PO total |
| `POST /purchase-orders/{id}/send` | `{"sent_on": "2026-07-02"}` (optional): emails the PO (dry run unless messaging mode is live) and starts the delivery clock |

## Deliveries

### GET /deliveries?today=&include_closed=false
```json
{"today": "2026-07-12", "orders": [{
  "po_id": 10, "po_number": "PO-3-00010", "supplier_id": "SUP-EG-04", "po_status": "sent",
  "tracking_status": "delayed", "late": true, "at_risk": true, "sent_at": "2026-07-02T12:00:00Z",
  "carrier": "Aramex", "tracking_ref": "AWB-5512",
  "lines": [{"po_line_id": 30, "material": "Carbomer_Ultrez_20", "unit": "g", "ordered_qty": 1000000,
             "confirmed_qty": 1000000, "shipped_qty": 1000000, "received_qty": 0, "remaining_qty": 1000000,
             "promised_date": "2026-07-08", "current_eta": "2026-07-11", "stockout_date": "2026-07-07",
             "days_of_cover_left": -5, "days_late": 1, "late": true, "at_risk": true, "eta_vs_promised_days": 3}],
  "updates": [{"status": "shipped", "at": "2026-07-09T12:00:00Z", "eta": "2026-07-11", "carrier": "Aramex",
               "tracking_ref": "AWB-5512", "note": null, "entered_by": "sara_buyer", "created_at": "..."}]}],
 "alerts": [{"kind": "at_risk", "severity": "critical", "po_number": "PO-3-00010", "material": "Carbomer_Ultrez_20",
             "days_late": 1, "current_eta": "2026-07-11", "stockout_date": "2026-07-07", "days_of_cover_left": -5,
             "eta_after_stockout_days": 4,
             "suggestion": "ask SUP-EG-04 to expedite or ship part of the order now: ETA is 4 day(s) after the stockout",
             "message": "Carbomer_Ultrez_20 on PO-3-00010 (SUP-EG-04): 1 day(s) late (ETA 2026-07-11). Arrives 4 day(s) after the planned stockout on 2026-07-07. Suggestion: ..."}]}
```
* **late:** today is after `current_eta` and the line is not fully received.
* **at risk:** `current_eta` is after the material's stockout date. That quantity does not count as cover in `/stock`.
* **suggestion:** another known supplier who can deliver before the stockout, otherwise expedite / partial shipment
  (within `expedite_window_days`), otherwise expedite and look for another supplier. A late order that was never confirmed gets "call the supplier".

### POST /deliveries/{po}/update (buyer, warehouse)
```json
{"status": "confirmed_by_supplier", "on": "2026-07-03", "eta": "2026-07-08",
 "lines": [{"po_line_id": 30, "confirmed_qty": 1000000}]}
{"status": "shipped", "on": "2026-07-09", "eta": "2026-07-11", "carrier": "Aramex", "tracking_ref": "AWB-5512",
 "lines": [{"po_line_id": 30, "shipped_qty": 800000}]}
{"status": "delayed", "eta": "2026-07-15", "note": "customs"}
```
Statuses: confirmed_by_supplier, in_production, shipped, in_transit, out_for_delivery, delivered, delayed, exception.
With `confirmed_by_supplier`, `eta` is also the supplier's promised date. Returns the order view (as in `GET /deliveries`).

### POST /deliveries/{po}/receive (warehouse, buyer)
```json
{"received_on": "2026-07-12", "delivery_ref": "DN-4471", "lines": [{"po_line_id": 30, "qty": 500000}]}
```
Without `lines`, everything still open is received. Stock rises by exactly the accepted quantity, through the stock ledger.
A partial receipt leaves the PO `partially_received`. Receiving more than is open returns 422. When a line is complete, its
actual lead time (receipt date − sent date) is stored and blended into planning (`lead_source: "...+actual(n)"`).
```json
{"goods_receipt_id": 10, "order": {"po_status": "partially_received", "lines": [{"received_qty": 500000, "remaining_qty": 500000, "...": "..."}]}}
```

## v4: mail, replies, forms, documents

### GET /mail/status
Every sending switch and warning, for a settings page. Nothing secret (passwords only show as set / not set).
```json
{"rfq_send_mode": "smtp", "rfq_send_mode_set_in": "env", "mailer_mode": "dry_run", "send_enabled": true,
 "test_recipient_override": null, "recipient_allowlist": ["@nile-chem.example"], "send_limit_per_hour": 10,
 "send_limit_per_day": 50, "send_pause_seconds": 5.0, "from_address": "procurement@ourcompany.com",
 "smtp_host": "smtp.office365.com", "smtp_password_set": true, "imap_reading": true, "environment": "replenishment_demo",
 "sandbox": true, "real_emails_last_hour": 2, "real_emails_last_24h": 7,
 "warnings": ["RFQs go out by SMTP but mailer mode is dry_run: purchase-order emails and alerts are still only written to outbox/"]}
```

### POST /mail/check (buyer)
Logs in to SMTP and IMAP and sends nothing. Each part has `ok`, the `step` that failed, and a plain-language `detail`.
```json
{"smtp": {"ok": false, "step": "login", "detail": "login refused: wrong user / password, or the provider blocks password login. Microsoft 365: an admin must enable 'Authenticated SMTP' ..."},
 "imap": {"ok": true, "step": "done", "detail": "logged in to outlook.office365.com, folder INBOX has 214 messages"},
 "note": "logins only; nothing was sent"}
```

### POST /mail/poll (buyer)
Reads new mail now (IMAP, or `.eml` files in `inbox/`). Each email is handled once. Messages stay unread for people.
```json
{"read": 3, "needs_person": 1,
 "log": ["'Re: our prices': draft quote 14 for RFQ-3-00009 (2/2 lines, parser, confidence high) -> RFQ quote_received",
         "'Undelivered Mail Returned to Sender': RFQ-3-00010: BOUNCED (550 5.1.1 User unknown)",
         "'prices': not matched to any RFQ: needs a person"]}
```
Matching order: `In-Reply-To` / `References` = the RFQ's stored `message_id`; then the RFQ number in the **subject**.
The sender must be the RFQ's address or the same company domain (free mail such as gmail.com does not count).
Anything else goes to the "needs a person" list. A bounce marks the RFQ `bounced` and raises a critical alert. An
auto-reply is logged and ignored. A draft quote with missing items, a unit doubt, or AI reading makes the RFQ
`replied_needs_review`; its `review_flags` say why.

### GET /replies/unmatched · POST /replies/{inbox_id}/assign (buyer) · POST /replies/{inbox_id}/dismiss (buyer)
```json
[{"inbox_id": 7, "received_at_utc": "2026-07-03T09:12:00Z", "sender": "Ahmed <ahmed@gmail.com>", "subject": "prices",
  "kind": "reply", "rfq_id": null, "outcome": "not matched to any RFQ: needs a person", "preview": "Dear sir ..."}]
```
`assign` with `{"rfq_id": 9}` reads the email into a DRAFT quote for that RFQ (person recorded). `dismiss` with
`{"note": "spam"}` closes it.

### POST /rfq/{id}/send-reset (buyer) · POST /rfq/{id}/redo (buyer)
* `send-reset` `{"note": "not in the Sent folder"}`: clears a send that started but did not finish (409 otherwise).
  If it **is** in the Sent folder, call `mark-sent` instead.
* `redo` `{"recipient": "right@address.example"}` for a `bounced` / `no_response` RFQ: creates a NEW RFQ
  (pending approval, another person approves it). A bounced original becomes `cancelled`.
```json
{"old": {"rfq_id": 10, "status": "cancelled", "bounce_reason": "550 5.1.1 User unknown"},
 "new": {"rfq_id": 15, "status": "pending_approval", "recipient": "right@address.example"}}
```

### POST /companies/{id}/verify (buyer)
A person checked the company and its contact details. Only verified addresses receive real email.
(Registered suppliers: `POST /suppliers/{id}/contacts` records a verified contact.)

### POST /suppliers/{party_id}/form-prefill/enable (buyer) · POST /rfq/{id}/form-prefill (buyer)
The optional helper for a supplier's **own** website form. Off until enabled per supplier. For an approved web-form RFQ
it reads `robots.txt`, reads the form, and writes a fill sheet. **It never submits.** Directory sites are refused (403).
```json
{"path": ".../outbox/RFQ-3-00008_FORM.html", "form_url": "https://supplier.example/contact", "captcha": true,
 "fields": [{"name": "fullname", "label": "Your name", "what": "name", "value": "Sara (Procurement)"},
            {"name": "msg", "label": "Message", "what": "message", "value": "Dear ..."}],
 "note": "NOT submitted. Open the form, paste each value, check it, press Submit yourself, then rfq-mark-sent. The form has a CAPTCHA: a person must solve it."}
```

### Documents (RAG): POST /documents · GET /documents · GET /documents/search · POST /documents/ask
Upload as `multipart/form-data`: `file`, and optionally `kind` (quote | price_list | spec | coa | msds | contract |
other), `supplier_id`, `rfq_id`, `material`. Roles: buyer, procurement_manager, warehouse. Limit 25 MB.
Accepted: PDF (with text), .docx, .xlsx, .csv, .txt/.md, .html, .eml. Photos and scanned PDFs are stored as
`no_text` (nothing to search).
```json
{"document_id": 4, "file_name": "nile_chem_quote.pdf", "status": "indexed", "chunks": 3, "text_chars": 2140, "note": null}
```
`GET /documents/search?q=glycerin moq&k=5` → ranked passages (`ref` like `D4#2` = document 4, chunk 2).
`POST /documents/ask` `{"question": "What MOQ did Nile Chem give for glycerin?"}`:
```json
{"answer": "The MOQ is 200 kg [D4#2].", "method": "ai (checked against the passages)", "refused": null,
 "sources": [{"ref": "D4#2", "file_name": "nile_chem_quote.pdf", "page": 1, "text": "..."}]}
```
The AI answers only from the passages and must cite them. If it cites a passage it was not given, or writes a number
that isn't in the cited passages, its answer is refused (`refused` says why) and the passages are returned instead.
With no AI configured, `method` is `search only` and `answer` lists the best passages.

### POST /documents/{id}/as-quote (buyer)
`{"rfq_id": 9}`: reads a quote file into a **draft** quote for that (sent) RFQ, like an email reply.

## Other
* `GET /health`: environment, data date, business clock, RFQ send mode.
* `POST /sandbox/seed-demo-stock`: demo / sandbox environments only. Invented starting stock.
