# Replenishment Agent: every feature, how it works, and what was done

**What the agent is.** It watches raw-material stock for a cosmetics factory. It tells people what to order and when,
prepares the purchase paperwork, and asks suppliers for prices. Since v4 it can also email approved requests for
quotation, read the replies, and answer questions from uploaded files.

**Autonomy level 1.** The agent **prepares**; **people decide**. It never approves, never confirms a price and never
sends anything on its own. Every quantity, price and date is calculated by code from the database or typed by a
person. An AI model may only rephrase text or help read a reply, and its output is checked.

**Status labels** used below:

| Label | Meaning |
|---|---|
| **TESTED** | An automatic test or the demo proves it (103 tests pass, both demos run) |
| **SIMULATED** | It runs, but only against a fake (fake mail server, fake mailbox, fake web page, invented stock) |
| **WRITTEN, NOT TESTED** | The code exists but has never run against the real thing |
| **NOT BUILT** | It does not exist |

**Running example:** the gel thickener **Carbomer_Ultrez_20**. Its numbers come from the real database, after the
demo starting stock.

---

## Contents

1. [Restock alert: does a material need ordering?](#1-restock-alert-does-a-material-need-ordering)
2. [Stock: where the on-hand number comes from](#2-stock-where-the-on-hand-number-comes-from)
3. [Purchase request and approval bands](#3-purchase-request-and-approval-bands)
4. [Who to ask: suppliers and companies](#4-who-to-ask-suppliers-and-companies)
5. [Requests for quotation (RFQ): drafting](#5-requests-for-quotation-rfq-drafting)
6. [RFQ approval rules](#6-rfq-approval-rules)
7. [Sending RFQs (v4: by the agent itself)](#7-sending-rfqs-v4-by-the-agent-itself)
8. [Reading replies from the mailbox (v4)](#8-reading-replies-from-the-mailbox-v4)
9. [Quotes: prices from suppliers](#9-quotes-prices-from-suppliers)
10. [Purchase orders](#10-purchase-orders)
11. [Delivery tracking, late and at-risk alerts, receipts](#11-delivery-tracking-late-and-at-risk-alerts-receipts)
12. [Follow-ups for unanswered RFQs](#12-follow-ups-for-unanswered-rfqs)
13. [Alerts to people](#13-alerts-to-people)
14. [Supplier website forms (v4)](#14-supplier-website-forms-v4)
15. [Documents: upload, search, ask (RAG, v4)](#15-documents-upload-search-ask-rag-v4)
16. [AI (Gemini / Claude) and its guardrails](#16-ai-gemini--claude-and-its-guardrails)
17. [JSON API for the website team](#17-json-api-for-the-website-team)
18. [Data safety rules](#18-data-safety-rules)
19. [Tests and demos](#19-tests-and-demos)
20. [What is not done, and what needs real-world testing](#20-what-is-not-done-and-what-needs-real-world-testing)

---

## 1. Restock alert: does a material need ordering?

**What it does.** For every raw material, the agent works out how much is used per day, how long the stock will
last, and whether it is time to order. If so, it says how much to order, from whom, by when, and at roughly what cost.

**How it works, step by step** (`planning.py`, `agent.py` → `ReplenishmentAgent.analyze` / `run`):

| Step | What happens | Carbomer |
|---|---|---|
| 1. Bill of materials | Each product's recipe (`product_bom_snapshots`) gives the grams of each material per unit. Different names for the same material are merged (`material_aliases.json`) | — |
| 2. Demand | Weekly units sold (`commercial_order_history`) × grams per unit × (1 + scrap rate) = material used per week. Only complete weeks count | — |
| 3. Average use | Mean of the last 8 weeks (`window_weeks`) ÷ 7 = **mu_day**. Spread from the last 13 weeks (`sigma_weeks`) = **sigma_day** | 58.3 kg/day, sd 27.0 |
| 4. Supplier and lead time | From the RFQ history: latest supplier, median price, highest MOQ, mean and spread of the actual lead time. A newer valid quote or measured deliveries override it (sections 9 and 11) | lead 10 days, sd 0 |
| 5. Safety stock | z × √(lead × sigma_day² + (mu_day × lead_sd)²), z = 1.645 (95% service) | 140.5 kg |
| 6. Reorder point (ROP) | mu_day × lead + safety stock | 723.8 kg |
| 7. Position | stock on hand + open supply (open requests and orders that arrive before the stockout) | 461.4 kg |
| 8. Decision | position ≤ ROP → **ALERT**; otherwise OK | ALERT |
| 9. Severity | cover days (on hand ÷ mu_day) shorter than the lead time → **critical**, else warning | cover 7.9 d < 10 → critical |
| 10. Dates | stockout = today + cover; order by = stockout − lead (not before today) | stockout 2026-07-07 |
| 11. Quantity | target = mu_day × (lead + 7 review days) + safety stock; shortfall = target − position; rounded **up** to a multiple of the MOQ | 1,000 kg (MOQ 500) |
| 12. Cost | quantity × median price, with a low–high range from the cheapest and dearest quotes ever seen | 278,460 EGP (84.93–412.67 EGP/kg) |

**Other outcomes:**
- `STOCK_UNKNOWN`: the ledger has no opening record, so stock is **unknown**, never zero, and nothing is ordered.
- `NO_SUPPLIER`: no purchase history, so the material "needs sourcing". It is never ordered blindly (see section 5).
- `NO_DEMAND`: nothing uses it.

**Use it:** `python agent.py --db work.db run` (report + draft purchase request) · `stock` (red / amber / green
table) · API `GET /stock`, `GET /alerts`.

**Status:** TESTED (`test_bom_grams_match_hand_calculation`, `test_safety_stock_formula`,
`test_reorder_point_and_order_quantity`, `test_unknown_stock_is_not_treated_as_zero`, ...).
**Limits:** the forecast is a recent average, not a trained model. Recorded orders are not true demand. Product size
and density are not verified in the data. Settings in `policy.json` are invented.

---

## 2. Stock: where the on-hand number comes from

**What it does.** Stock is kept in a ledger (`inventory_movements`) that only accepts:
- a zero opening
- goods receipts (stock in)
- issues or adjustments (stock out)

The ledger never goes negative or backwards in time, and its rows are never changed. Database triggers enforce all of this.

**How stock gets in:**
- **Demo stock** (`seed`, `POST /sandbox/seed-demo-stock`): 0.4–3 weeks of use per material, posted through the real
  chain request → approval → PO → receipt, because the ledger accepts nothing else. **Invented data.**
- **Your own count** (`stock-set --material X --qty 400 --by NAME`, `POST /stock/{material}/count`): a higher count goes
  through a sandbox receipt, a lower one through an adjustment. kg for chemicals, pieces for packaging.
- **Goods receipts** from real purchase orders (section 11).

**Status:** TESTED (`test_stock_count_sets_stock_through_the_ledger_and_drives_the_alert`,
`test_database_refuses_negative_stock_and_nonzero_opening`). **SIMULATED** in the sense that there is no real stock in the data.

---

## 3. Purchase request and approval bands

**What it does.** One agent run with alerts creates **one draft purchase request** with all alert lines. Each line
stores its reasoning (mu, sigma, lead, ROP, safety stock, caveats). Running again does not create duplicates,
because open requests count as supply.

**Approval** (`approve --pr N --by NAME`, `POST /purchase-requests/{id}/approve`) needs a person who is **not** the
creator. Above a value, a higher role is needed (`policy.json` → `approval_bands_egp`):

| Total | Role needed |
|---|---|
| up to 100,000 EGP | buyer |
| up to 1,000,000 EGP | procurement_manager |
| above | finance_director |

**Status:** TESTED (`test_full_flow_with_human_gates`, `test_rerun_does_not_duplicate_requests`). The bands are invented.

---

## 4. Who to ask: suppliers and companies

**Registered suppliers** (10 in `suppliers`, a sealed table) are chosen per material from the RFQ history (best
quality rating first), plus supplier-website products that a person confirmed (`scrape`, `catalog-confirm`).

**Other companies** (`ext_companies`, `companies.py`) are everyone else who might sell the material:

| Way in | How | Verified? |
|---|---|---|
| CSV import (`company-import --file x.csv --by NAME`, `POST /companies/import`) | name, phone, WhatsApp, email, website, products... Egyptian phones normalised to +20, mobiles marked as WhatsApp | Only rows with a name in `verified_by` (when the file has that column) |
| Business-directory reader (`company-scrape`, `directories.json`) | reads a directory's search pages | Off for Yellow Pages and Al Fehris (their terms; Yellow Pages refused automated access). Only a demo directory is on |
| Gemini + Google Search (`discover --material X`, `POST /companies/discover`) | the AI searches the web and writes `discovered/<material>_<date>.csv`. Rows without a name and a source page are dropped. Nothing is saved in the database | A person checks each row on its source page and writes their name in `verified_by`, then imports |
| By hand (`POST /companies`) | a person types it | `company-verify --id CO-.. --by NAME` / `POST /companies/{id}/verify` (v4) |

**Matching** (`companies --material X`, `GET /companies?material=`) compares a company's products and category words
(English and Arabic) with the material. Companies marked `do_not_contact` or `rejected` are never asked.

**Status:**
- Import and matching: TESTED. The directory reader is TESTED on demo pages only.
- Discover: TESTED with a fake AI. With the real key it hit Google's search quota (HTTP 429), so it has not run for real.

---

## 5. Requests for quotation (RFQ): drafting

**What it does.** The supplier websites show no prices, so the agent asks for them. It drafts one RFQ per supplier,
covering all of that supplier's materials, in **English and Arabic**.

**How it works** (`rfq.py` → `create_rfqs`, `create_sourcing_rfqs`, `drafter.py`):
- **Replenishment RFQs** come from a purchase request (`rfq-create --pr 1`, `POST /rfq/prepare`).
- **Sourcing RFQs** are for "needs sourcing" materials (no history). A person picks suppliers or companies, or
  `rfq-companies --material X` asks **every** matching company.
- The text says the material (with the supplier's own product name and code when known), quantity and needed-by
  date. It asks for unit price, MOQ, lead time and validity in a reply format, and **never states a price**. It always
  keeps "this request does not commit us to a purchase" (Arabic: "لا تمثل التزامًا بالشراء").
- The recipient comes from a person-verified contact first, then `suppliers_contacts.json`.
  - Channel: email → WhatsApp → web form → manual (phone).
- An AI may rephrase the template (section 16). If it adds any number, its text is thrown away.
- A new RFQ is submitted for approval immediately (`pending_approval`).

**Text check** (`drafter.check_rfq_text`, run at edit and at send, on both languages). An RFQ is refused if it:
- contains a price, a discount, "we will buy / pay", a percentage, or the Arabic equivalents
- has lost the no-commitment sentence

The RFQ's own product names are ignored by the percentage rule. This was fixed in v4: "SLES 70% Surfactant" used to
block the RFQ.

**Status:** TESTED (`test_template_has_no_price_and_states_no_commitment`, `test_text_with_a_price_is_refused`,
`test_product_name_with_percent_is_allowed_but_a_percentage_offer_is_not`).

---

## 6. RFQ approval rules

**Status flow** (`workflow.RFQ_FLOW`, every change writes an audit event in `ext_rfq_events`):

```
draft -> pending_approval -> approved -> sent -> quote_received
                                              -> replied_needs_review -> quote_received     (v4)
                                              -> no_response -> (late reply still accepted)
                                              -> declined
                                              -> bounced -> cancelled (a redo is a NEW RFQ)   (v4)
any open state -> cancelled
```

| Rule | How it is enforced |
|---|---|
| Only a named person approves or sends; the agent never does | `workflow.require_human` refuses the agent's name |
| Approver ≠ creator, approver ≠ last editor (maker ≠ checker) | `rfq_approve` |
| The exact approved text is sent | a SHA-256 hash of channel, recipient and both texts is stored at approval. At send it is recomputed; a mismatch voids the approval |
| Editing an approved RFQ voids the approval | `rfq_edit` moves it back to `pending_approval` |
| One send per RFQ | a second send is refused; a reminder or redo is a new RFQ with a new approval |
| No illegal jumps (e.g. draft → sent) | state machine |

**Use it:** `rfq-list`, `rfq-show`, `rfq-approve --rfq N --by NAME`, `rfq-approve-batch --rfq 9 10 11 --by NAME`,
`rfq-cancel`. API `/rfq/{id}/approve`, `/rfq/approve-batch`, `PUT /rfq/{id}` (edit).

**Status:** TESTED, including mutation tests. If the approval gate or the hash check is removed, a test fails.

---

## 7. Sending RFQs (v4: by the agent itself)

**What it does.** After approval, one command or one API call sends the RFQ. Nobody copies and pastes. Code:
`sender.py`, `rfq.send_rfq`, `rfq.send_batch`.

**Send modes** (`send_mode` in `messaging.json`, or `set AGENT_RFQ_SEND_MODE=...` for one cmd window):

| Mode | Email RFQ | WhatsApp RFQ | Web form / phone RFQ |
|---|---|---|---|
| `simulated` (default) | written to `outbox/` as an .eml file, nothing leaves | same | same |
| `mailto` | a `mailto:` link: the person presses Send in their own mail program | `wa.me` link | text prepared, a person submits it, then `rfq-mark-sent` |
| `smtp` | **sent by the company mail server** | `wa.me` link (never automated) | same as above |

**The email** (`sender.compose`):
- **One message:** the supplier's language first, a divider, then the other language.
- **Two versions inside:** plain text and HTML, with Arabic right-to-left.
- **Subject:** `RFQ-3-00001 - Request for quotation / طلب عرض سعر` (reminders start with "Reminder").
- **Reply-To:** the procurement mailbox.
- **Message-ID:** a unique ID that is **stored on the RFQ**, so the reply can be matched.
- **Encoding:** UTF-8 everywhere. Arabic survives the round trip (tested).
- **Attachments:** only if `attachments_enabled` is true (default off).

**Checks before every real (smtp) email** (`RFQSender.precheck`). Any failure means nothing is sent and the RFQ stays approved:

| # | Check | Setting |
|---|---|---|
| 1 | **Kill switch** | `"send_enabled": false` or `set AGENT_SEND_ENABLED=0` stops every real send (RFQs, POs, alerts) |
| 2 | **Sandbox** | the database environment `replenishment_demo` is a sandbox: real sending only with `set AGENT_RFQ_SEND_MODE=smtp` in that window (or `allow_send_in_sandbox: true`) |
| 3 | **Settings** | `smtp.host`, `from_address`, and the password environment variable must exist |
| 4 | **Recipient** | with `test_recipient_override` every RFQ goes to **your** address, and the subject shows the real supplier. Otherwise the address must be on `recipient_allowlist` (`"sales@x.com"`, `"@x.com"` or `"*"`) **and** verified by a person |
| 5 | **Limits** | `send_limit_per_hour` (10) and `send_limit_per_day` (50) real emails |

**No double emails after a crash.** Just before the email leaves, the RFQ is marked "send started" and saved.
- If the program dies after the email left, the next send is **refused** until a person looks in the Sent folder:
  - it is there → `rfq-mark-sent`
  - it is not there → `rfq-send-reset`, then send again
- If the mail server refuses (wrong password, bad recipient), nothing was delivered. The attempt is cleared and you can send again.
- If the connection breaks *during* sending, the outcome is unknown, so the RFQ stays blocked.

**Passwords** come only from environment variables (`AGENT_SMTP_PASSWORD`, `AGENT_IMAP_PASSWORD`) and are scrubbed
from every error message. A test checks they never appear in errors, the database or output files.

**Batch** (`rfq-send-batch --rfq 9 10 11 --by NAME`, `POST /rfq/send-batch`) reports each RFQ as one of:
- `SENT`
- `MANUAL_PENDING` (web form or phone: a person still has to do it)
- `REFUSED` (a rule; nothing left)
- `FAILED` (mail server; nothing marked sent)

The batch carries on after a failure and waits `send_pause_seconds` (5) between real emails.

**Checking the setup:**
- `mail-check` / `POST /mail/check` logs in to SMTP and IMAP and **sends nothing**. Errors are explained in plain
  words: wrong host, port blocked, TLS mismatch, Microsoft 365 "Authenticated SMTP disabled", Google "use an App Password".
- `send-status` / `GET /mail/status` prints every switch and today's email count, and **warns** about confusing
  combinations, for example "RFQs go out by SMTP but PO emails are still dry run", or "allowlist is `*`".

**Status:**
- **TESTED** with a fake SMTP server (`tests/test_sending.py`, 14 sending tests including mutation tests for the
  allowlist and the kill switch) and in `run_demo.py` (step 6).
- **NOT TESTED against a real mail server.** Setup steps: `SEND_SETUP.md`.

---

## 8. Reading replies from the mailbox (v4)

**What it does.** It reads the procurement mailbox, works out what each email is and which RFQ it answers, and acts.
Code: `replies.py`, `mailer.Mailer.fetch`.

**Reading** (`inbox`, `watch`, `POST /mail/poll`):
- IMAP (`imap.enabled: true` or `set AGENT_IMAP_ENABLED=1`) reads the last 14 days with **PEEK**, so messages stay
  **unread** for the people who use the mailbox.
- Without IMAP, `.eml` files dropped in `inbox/` are read (used by the demo and tests).
- Each email is handled **once**, by its Message-ID. Already-handled emails are skipped by their header alone.

**Step 1: what is it?**

| Kind | Recognised by | What happens |
|---|---|---|
| **Bounce** (delivery failed) | sender mailer-daemon / postmaster, subjects like "Undelivered", "Delivery Status Notification", Arabic equivalents, or a delivery report | RFQ → `bounced`, reason saved (e.g. "550 5.1.1 User unknown"), **critical alert**, **never re-sent** |
| **Auto-reply** | `Auto-Submitted` header, "Automatic reply", "Out of office", "رد تلقائي" | logged and ignored; the RFQ keeps waiting |
| **Reply** | everything else | see below |

**Step 2: which RFQ?** In this order:
1. `In-Reply-To` / `References` header = the stored Message-ID
2. the RFQ number **in the subject**

A bounce is matched by our Message-ID or RFQ number inside the returned message. Emails tagged `[PO-...]` go to
delivery tracking. **Nothing is guessed.** An RFQ number found only in the body is not enough.

**Step 3: is the sender right?** The sender must be one of:
- the RFQ's address
- the test address it went to
- the same company domain

Free mail (gmail.com, yahoo.com, hotmail.com...) must match exactly, because many suppliers use it.

**Step 4: the reply becomes a DRAFT quote** (`quotes.ingest`). Price, MOQ, lead time and validity are read per item
by a rule-based parser (an AI may help, section 16). The quote gets a **confidence** and **review flags**:
- an item without a price
- a chemical priced "per piece", or packaging priced "per kg"
- a unit not stated (read as per kg / per piece)
- read by the AI

No flags → RFQ `quote_received`. Any flag → `replied_needs_review`. Either way a "Quote received" alert goes out,
listing the flags. **A draft quote is never used in a purchase order until a person confirms it.** Confirming moves
`replied_needs_review` → `quote_received`.

**The "needs a person" list** (`replies-unmatched`, `GET /replies/unmatched`) holds:
- unmatched emails
- unexpected senders
- replies to closed RFQs
- unmatched bounces

A person either:
- **assigns** the email to an RFQ (`reply-assign --id 7 --rfq 9 --by NAME`), which reads it into a draft quote, or
- **dismisses** it (`reply-dismiss`).

**After a bounce:** phone the supplier, record the right address (`contact-add`), then
`rfq-redo --rfq N --recipient right@x.com --by NAME`. That creates a **new** RFQ that someone else approves; the old one becomes `cancelled`.

**Everything is logged** in `ext_inbox_messages`: kind, matched RFQ, how it was matched, outcome, and who resolved it.

**Status:**
- **TESTED:** header and subject matching, unmatched and unknown senders, auto-reply, bounce and redo, unit flags, draft-quote rules.
- **SIMULATED:** IMAP, with a fake mailbox. A real mailbox has not been tried.

---

## 9. Quotes: prices from suppliers

**Ways a quote comes in:**

| Way | Command / API | Saved as |
|---|---|---|
| Buyer types it (phone call, PDF, WhatsApp) | `POST /quotes` | **confirmed** (the person typing it is the check) |
| Email reply read by the agent | `inbox`, `POST /mail/poll` | **draft**; a person confirms |
| Text pasted | `quote-ingest`, `POST /quotes/parse` | draft |
| Quote file uploaded (v4) | `doc-add --rfq 9 --as-quote`, `POST /documents/{id}/as-quote` | draft |

**Unit rules:** chemicals per **kg** or **ton**, packaging per **piece** or **1000**. Anything else is refused (422).
Lead time must be 0–365 days, a quote must not already be expired, and the delivery date must not be before the quote date.

**Confirm / reject:** `quote-confirm --quote N --by NAME`, `POST /quotes/{id}/confirm`. The agent can never confirm.

**Using quotes** (`quotes.latest_valid_quotes`, `planning.sourcing`). The newest **confirmed, non-expired** quote from
a **registered** supplier overrides the history price, MOQ, lead time and supplier in planning. A quote is expired when:
- its `valid_until` has passed, or
- it has no validity date and is older than 30 days (`quote_max_age_days`)

A material that needed sourcing stops needing it once it has a valid quote.

**Comparison:** `quote-compare --pr N`, `GET /quotes?material=X` rank offers: on time and above MOQ first, then cheapest.

**Status:** TESTED (`test_saved_quote_feeds_sourcing_and_ends_needs_sourcing`,
`test_quote_overrides_history_and_expired_quote_is_ignored`, `test_po_uses_only_confirmed_quote`).

---

## 10. Purchase orders

**How it works** (`agent.make_purchase_orders`, `workflow`):
1. An **approved** purchase request is split into one PO per supplier. The best **confirmed** quote is used, else the history.
2. A second person approves the PO. Maker ≠ checker, and the approval band applies.
3. Sending: `po-send --po N --by NAME`, `POST /purchase-orders/{id}/send`.
   - **Email address:** a person-verified contact first (v4), else `suppliers_contacts.json`.
   - **Dry run** unless the mailer `mode` is `live`.
   - **v4:** PO emails also obey the kill switch, the test override and the allowlist.
   - **No email address:** the text is prepared for a person.
4. Sending starts the delivery clock (section 11).

PO lines cannot change after draft (a database trigger).

**Status:**
- **TESTED** in dry run and with a fake mail server.
- Real PO emailing has not been tried.

---

## 11. Delivery tracking, late and at-risk alerts, receipts

**Tracking chain** (`tracking.py`): sent → acknowledged (confirmed by the supplier) → in production → shipped → in
transit → out for delivery → delivered, plus `delayed` and `exception`. Updates come from:
- a person (`track`, `POST /deliveries/{po}/update`)
- supplier emails tagged with the PO number (read by the inbox)
- carrier connectors (written, not connected)

**Per PO line:** confirmed quantity, promised date, current ETA (`ext_po_line_status`). Changing one field keeps the others.

**Two kinds of alerts** (`tracking.delivery_alerts`, `deliveries`):

| Alert | When | Suggestion (calculated, not AI) |
|---|---|---|
| **late** (warning) | past the ETA and not fully received | "call the supplier for a new date", or "it was never confirmed" |
| **at risk** (critical) | ETA is **after the material's stockout date** | a faster known supplier, or "ask to expedite" if the gap is ≤ 7 days, or "expedite and look for another supplier" |

A PO arriving after the stockout is **not counted as cover**, so the next run raises a new alert.

**Receipts** (`receive --po N --by NAME --line 30=500000`, `POST /deliveries/{po}/receive`):
- **Partial receipts:** stock rises by exactly what was accepted, through the ledger, and the PO stays `partially_received`.
- **Over-receipt:** receiving more than is open is refused.

**Measured lead time:** when a line is complete, receipt date − sent date is stored (`ext_actual_lead_times`) and
**blended** into that supplier's lead mean and spread from the first delivery. Example from the demo: Carbomer lead
6.0 d (sd 0) → 9.0 d (sd 3.0) after a 12-day delivery.

**Supplier scorecard** (`scorecard`): orders, deliveries, average confirm days, lead time, on-time %, fill rate.

**Status:**
- **TESTED** (`test_late_and_at_risk_alerts_fire_on_the_right_dates`, `test_partial_receipt_raises_stock_exactly_and_keeps_po_open`,
  `test_actual_lead_times_change_lead_mean_and_sd`, ...).
- **Carrier APIs:** WRITTEN, NOT TESTED, and nothing calls them.

---

## 12. Follow-ups for unanswered RFQs

`rfq-followups`, `POST /rfq/followups`, and `watch` find RFQs sent more than `rfq_followup_days` (5) ago with no
reply. Each one is marked `no_response`, and **one reminder RFQ** is drafted. The reminder needs a new approval and is
**never sent automatically**. A late reply to a `no_response` RFQ is still accepted.

**Status:** TESTED (`test_followup_marks_no_response_and_drafts_a_reminder_needing_approval`).

---

## 13. Alerts to people

`notify.py` sends restock, quote-received, late / at-risk delivery, unanswered-RFQ and bounced-RFQ alerts to:

| Channel | Setting in `messaging.json` → `alerts` |
|---|---|
| console | always |
| email | `email_to` |
| Slack / Teams / Google Chat | webhook URL in an environment variable |
| Telegram | bot token in an environment variable + `telegram_chat_id` |

The same alert is not repeated within 24 hours unless it gets worse (warning → critical). Alerts are logged in
`ext_notifications`. In dry run they go to `outbox/`, and the kill switch also stops them.

**Status:**
- **TESTED** for the console, dry run and repeat suppression.
- **Real webhook, Telegram and alert email:** WRITTEN, NOT TESTED.

---

## 14. Supplier website forms (v4)

Some suppliers only take requests through a form on their website. Code: `formfill.py`.

- **Business directories** (Yellow Pages, Al Fehris...): **never automated**. Copy the text (`rfq-show`), submit it
  yourself, then `rfq-mark-sent`.
- **A supplier's own form:** optional helper, **off by default**. A person turns it on per supplier
  (`form-prefill-enable --company SUP-EG-07 --by NAME`). For an **approved** web-form RFQ,
  `form-prefill --rfq N --by NAME`:
  1. reads `robots.txt` and stops if it forbids the page
  2. reads the form and matches each field (name, company, email, phone, subject, message; English and Arabic labels)
     to the company profile (`messaging.json` → `company_profile`) and the approved RFQ text
  3. writes a **fill sheet** `outbox/<RFQ>_FORM.html`: every field with its value, a Copy button, and a link to the real form
  4. reports a CAPTCHA for a person to solve, and **never presses Submit**
- **WhatsApp:** always a `wa.me` link a person opens and sends. No WhatsApp automation.

**Status:** TESTED with a fake web page. It has not been tried on a real supplier website.

---

## 15. Documents: upload, search, ask (RAG, v4)

**What it does.** People upload supplier files (quotes, price lists, specifications, certificates of analysis,
safety data sheets, contracts). The agent makes them searchable and answers questions **only from them**, showing
where each answer comes from. Code: `rag.py`.

**Accepted:** PDF with text, Word `.docx`, Excel `.xlsx`, `.csv`, `.txt` / `.md`, `.html`, email `.eml`.
Up to 25 MB.

Photos and scanned PDFs have no text. They are stored as `no_text` and need a person (OCR is not built).

**How it works:**
1. **Upload** (`doc-add --file quote.pdf --kind quote --supplier SUP-EG-04 --by NAME`, `POST /documents`):
   - a person only; the agent cannot upload
   - the file is copied to `documents/` next to the database, named by its fingerprint (SHA-256)
   - the same file twice is stored once
   - the text is extracted page by page (Excel: sheet by sheet; CSV: "column: value")
2. **Chunks:** the text is cut into overlapping pieces of about 900 characters, ending at line or sentence breaks.
3. **Search** (`doc-search --q "glycerin moq"`, `GET /documents/search`): keyword ranking (BM25), offline, in English and Arabic.
   - Arabic is normalised: letter forms (أ إ آ → ا, ة → ه, ى → ي), diacritics removed, Arabic digits ٠–٩ → 0–9, and the article "ال" stripped.
   - Results can be filtered by supplier, RFQ, material or kind.
   - Each result has a reference like **D4#2** (document 4, chunk 2).
4. **Ask** (`doc-ask --q "..."`, `POST /documents/ask`): the best passages go to the AI with strict instructions (use
   only these passages, cite `[D4#2]`, copy numbers exactly, say "not in the documents" otherwise).
   - **Guardrail:** the answer is **refused** if it cites a passage it was not given, cites nothing, or contains a
     number that is not written in the cited passages. The passages themselves are then shown instead.
   - **Without an AI:** the best matching sentences are shown, and no text is generated.
5. **Quote from a file** (`--as-quote --rfq 9`, `POST /documents/{id}/as-quote`): the file's text goes through the same
   reply parser and becomes a **draft** quote that a person confirms (section 9).

**Example:** "ما سعر الجلسرين" finds the line "سعر الجلسرين ٥٥ جنيه للكيلو" in an uploaded text file.

**Status:**
- **TESTED:** all file types, search in both languages, the guardrail (with a fake AI), the API upload, and quote from a file.
- Real Gemini answers have not been tried.
- **Limit:** keyword search finds exact names, codes and numbers well, and synonyms less well (no AI embeddings).

---

## 16. AI (Gemini / Claude) and its guardrails

**Provider** (`llm.py`, the only file that knows model names):
- `GEMINI_API_KEY` set → Gemini: `gemini-3.8-flash`, falling back to `gemini-3.5-flash-lite` when overloaded or unknown.
- `ANTHROPIC_API_KEY` → Claude.
- `LLM_PROVIDER=none` → templates and rules only.

Any AI failure falls back to the template or parser, so the agent keeps working.

**Where the AI is allowed, and the check on each:**

| Use | Guardrail |
|---|---|
| Rephrasing an RFQ letter | refused if it adds any number not in the template |
| Reading a messy reply | refused if price, MOQ or lead time are not in the email; the quote is flagged "read by the AI" and a person confirms |
| Searching the web for companies | only a CSV of candidates with source pages; a person checks each row before import |
| Answering from documents (v4) | must cite the given passages; any number not in them → refused |

**An AI never sets a quantity, price, date, approval or send.**

**Status:**
- **Real key tested:** `llm-check` wrote both letters through Gemini.
- **Web search:** blocked by Google's quota (HTTP 429). It needs billing or a later retry.
- **Every guardrail:** TESTED with fake AIs.

---

## 17. JSON API for the website team

`api.py`. Run: `set AGENT_DB=work.db` then `uvicorn api:app --port 8000`. Interactive docs at `/docs`, a bare test page
at `/` (Arabic right-to-left). Full examples are in `API.md`.

- **Who is calling:** headers `X-User` (the person's name, recorded on every row) and `X-Role` (viewer, buyer,
  warehouse, procurement_manager, finance_director). The website logs people in; the API trusts the headers, so it
  must sit behind the website and never be exposed to the internet directly.
- **Refusals** come from the rules inside the agent, never only from the website:
  - 404 not found
  - 401 no user
  - 403 not allowed (who)
  - 409 wrong state
  - 422 bad input
- The original database file name is refused; the API only opens a copy.
- **Areas:**
  - stock and alerts
  - RFQs: prepare, edit, approve (single or batch), send (single or batch), mark-sent, cancel, follow-ups, send-reset, redo, form-prefill
  - quotes
  - suppliers and companies, including import, scrape, discover and verify
  - purchase requests and orders
  - deliveries and receipts
  - v4 additions: `/mail/status`, `/mail/check`, `/mail/poll`, `/replies/unmatched`, `/replies/{id}/assign`,
    `/replies/{id}/dismiss`, `/documents` (upload, list, search, ask, as-quote)
  - `/health`

**Status:** TESTED with FastAPI's test client, and once with a real uvicorn start.

---

## 18. Data safety rules

- Always work on a **copy** of the database. The original's SHA-256 (`70216a82…`) is checked unchanged after every demo run.
- History tables are **sealed**: orders, recipes, products, RFQ history, suppliers, shifts, snapshots. A test proves they never change.
- Every agent row carries `environment_id` (sandbox `replenishment_demo`) and an actor. Every status change writes an audit event.
- All writes go through transactions. The stock ledger only appends.
- Secrets live only in environment variables. Never put them in files or chats, and never in this repository.

---

## 19. Tests and demos

```bat
set PYTHONIOENCODING=utf-8
set PY=C:\Users\moham\.venvs\replenishment_agent\Scripts\python.exe
%PY% -m pytest tests -q                                                              -> 103 passed
%PY% run_demo.py --db smart_supply_chain_simulation_v5_recovered_review1.db          -> 12 steps, "Original database unchanged: True"
%PY% run_procurement_demo.py --db smart_supply_chain_simulation_v5_recovered_review1.db   -> v2 flow (scraping, inbox, scorecard)
```

| Test file | Tests | Covers |
|---|---|---|
| `tests/test_agent.py` | 47 | planning math, workflow gates, sealed history, RFQ rules, quotes, deliveries, migration, API, companies, mutation tests |
| `tests/test_procurement.py` | 19 | scraping, reply parsing (English / Arabic), tracking, alerts, supplier names |
| `tests/test_llm.py` | 9 | Gemini request shape, fallback, guardrails, discover |
| `tests/test_sending.py` (v4) | 28 | real-mode sending with a fake SMTP, limits, kill switch, crash safety, password scrubbing, replies, bounces, form helper, documents |

`run_demo.py` (v4 version):
1. no stock → no order
2. demo stock
3. alert and purchase request
4. bilingual RFQ drafts
5. refusals (send before approval, agent approval)
6. approval, edit voids it, re-approval, kill-switch refusal, **send through a mock SMTP server**, second send refused
7. needs-sourcing RFQ and phone quote
8. **supplier reply email read from inbox/ → draft quote → agent may not confirm → buyer confirms**
9. purchase orders
10. confirmation and shipping, late alert
11. partial receipt
12. full receipt, measured lead time fed back

---

## 20. What is not done, and what needs real-world testing

| Item | State |
|---|---|
| Real SMTP sending and IMAP reading | WRITTEN, NOT TESTED: needs the company mailbox. Follow `SEND_SETUP.md` (IT questions → `mail-check` → first email to your own mailbox) |
| Microsoft 365 when "Authenticated SMTP" is disabled (OAuth2 login) | NOT BUILT |
| Supplier email addresses | none yet: `suppliers_contacts.json` has 0 emails for the 10 suppliers. Each must be recorded and verified by a person |
| Gemini web search for companies | blocked by Google's quota (429); needs billing or a retry |
| OCR for scanned PDFs and photos | NOT BUILT |
| WhatsApp automation | NOT BUILT on purpose: needs the WhatsApp Business API (Meta approval, templates) |
| Carrier tracking APIs | WRITTEN, NOT TESTED, not connected |
| `watch` on a schedule (Windows Task Scheduler) | WRITTEN, NOT TESTED as a scheduled job |
| Real stock, real policy (service level, approval bands, limits) | the stock is invented demo data and the settings are invented; replace them |
| Website login | the website team's job; the API trusts `X-User` / `X-Role` |

**Decisions still needed from the business:**
- which mail provider
- which mailbox sends
- who may approve and who may send
- whether to allow `*` in the allowlist or add addresses one by one
