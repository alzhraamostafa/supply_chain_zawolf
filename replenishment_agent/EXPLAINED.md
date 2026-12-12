# The Replenishment Agent, explained simply

Written from the real code on 2026-11-29. Every claim names the file and function, so you can open it and show it.

**Status labels used everywhere:**
- **TESTED**: an automatic test or the demo proves it. I watched it run on a copy of the database: 66 tests passed, and `run_demo.py` finished with "Original database unchanged: True".
- **WRITTEN BUT NOT TESTED**: the code exists, but nothing has run it.
- **SIMULATED**: it runs, but on invented data, or without touching the outside world.
- **NOT BUILT**: it does not exist.

**Running example:** the chemical **Carbomer_Ultrez_20** (a thickener for gels). All its numbers below come from the real database, after the demo starting stock (`seed`).

---

> **Update 2026-12-12 (v4).** Some corrections below are now fixed in the code:
> - **Correction 1 is fixed:** `run_procurement_demo.py` runs again.
> - **Correction 4 is fixed:** purchase-order emails obey the kill switch, the test override and the allowlist, and
>   use a person-verified contact first.
> - **Correction 5 is fixed:** the docs no longer say "after 3 orders".
> - **Correction 7 is fixed:** a real email now goes only to a contact a person verified.
>
> There are now **103 tests**. v4 also adds the agent sending approved RFQs by itself, reading replies (bounces,
> auto-replies, matching, draft quotes), the website-form helper, and documents (upload, search, questions). See
> README.md "v4", HANDOVER.md "v4" and SEND_SETUP.md. Real SMTP / IMAP is still **not tested** against a real server.

## Corrections (things that were wrong or outdated)

1. **`run_procurement_demo.py` is broken.** Earlier it was said that "both demos run". That is no longer true. The v3 change made `rfq.send_rfq` return a dict, but line 97 of this older demo still does `out.startswith("manual")`, so it crashes at step 3.
   - I ran a corrected copy from my scratch folder, and everything else in it works: inbox reading, quotes, the delivery chain and the scorecard.
   - The fix is one line: `if out["status"] == "manual_pending":`. I did **not** change it, because you asked for no code changes.
   - `run_demo.py` (the main demo) works.
2. **The tests did not cover only the simulated sending path.** The answer you pasted says they did. In fact, `test_nothing_leaves_in_simulated_or_mailto_mode_and_smtp_respects_allowlist` also uses a **fake** SMTP server, and it proves two things:
   - an address that is not on the allowlist is refused, and nothing is sent
   - `test_recipient_override` redirects the message

   It is still true that **no real mail server has ever been used**.
3. **`messaging.json` exists and already has these settings.** The pasted answer guessed its layout. The real file has `send_mode`, `recipient_allowlist`, `test_recipient_override`, `from_address`, `smtp` and `imap`.
4. **Purchase-order emails do NOT use the allowlist or the test override.** Only RFQs do (`sender.py`). If you set the mailer to `"mode": "live"`, a PO email goes straight to the supplier address in `suppliers_contacts.json` (`agent.py`, `ReplenishmentAgent.send_purchase_order`). PO emails also ignore contacts entered through the API (`ext_supplier_contacts`), which only RFQs use.
5. **Lead-time feedback changed in v3.** `UPDATE.md` line 26 and `HANDOVER.md` line 43 still say "after 3 delivered orders the measured lead time replaces history". That is outdated. Now every completed receipt is **blended in** from the first one (`planning.sourcing`, see section 1).
6. **No LLM can run right now.** The `anthropic` Python package is not installed in the project environment, so even with an API key the code falls back to templates (section 5).
7. **Directory companies are not "verified".** Contacts read from a directory or a CSV are stored as they were found (`companies.add_company`). Only contacts entered with `rfq.add_contact` (or `POST /suppliers/{id}/contacts`) record who verified them. Today an approved RFQ **can** be sent to an unverified company contact: the only check is the person who approves the RFQ.
8. **The test count is 66**, not 65. A stock-count test was added today.
9. **`watch` (the hourly cycle) has no automatic test and does not call the carrier API.** `tracking.refresh_from_carriers` exists but nothing calls it (section 7).

---

## 1. How the agent knows a material needs restocking

Everything here is **TESTED** (`tests/test_agent.py`: `test_bom_grams_match_hand_calculation`, `test_reorder_point_and_order_quantity`, `test_safety_stock_formula`, `test_unknown_stock_is_not_treated_as_zero`, and the demo).

| Step | What happens | Code | Tables read | Carbomer (real numbers) |
|---|---|---|---|---|
| 1. Recipe (BOM) | For every product: grams of each chemical per unit = size × density × share of the chemical. Packaging = 1 piece per unit | `planning.build_bom` | `product_bom_snapshots`, `products` (size, size_unit, specific_gravity_observed) | 5 products use it: 6.0 g, 15.0 g, 15.0 g, 4.5 g, 4.5 g per unit |
| 2. Scrap allowance | Extra need for waste, per product, from production history (capped at 15%) | `planning.scrap_rates` | `production_shift_history` | 0.27% to 0.62% |
| 3. Weekly demand | Ordered pieces per week per product, complete weeks only | `planning.weekly_units` | `commercial_order_history` | 25 weeks (2026-01-05 to 2026-06-22) |
| 4. Weekly material need | weekly pieces × grams per piece × (1 + scrap) | `planning.material_weekly` | (from 1 to 3) | last 8 weeks: 468,739 … 397,504 g |
| 5. Daily use | average of the last 8 weeks ÷ 7; spread from the last 13 weeks (`policy.json`: window_weeks 8, sigma_weeks 13) | `planning.assess_material` | | 408.3 kg/week → **58.3 kg/day**, spread 27.0 kg/day |
| 6. Lead time | supplier, price, MOQ and lead time from the RFQ history. A valid quote replaces them, and measured deliveries are blended in | `planning.sourcing` | `procurement_rfq_history`, `suppliers`, `ext_quotes`, `ext_actual_lead_times` | SUP-EG-04 (Clariant), **10 days**, spread 0, MOQ 500 kg |
| 7. Safety stock | z × √(lead × spread² + (daily use × lead spread)²), with z = 1.645 (95% service level) | `assess_material` | | 1.645 × √(10 × 27.0²) = **140.5 kg** |
| 8. Reorder point (ROP) | daily use × lead + safety stock | `assess_material` | | 58.3 × 10 + 140.5 = **723.8 kg** |
| 9. Stock on hand | sum of the ledger movements. **No opening record = UNKNOWN** | `workflow.stock_on_hand` | `inventory_movements` | **461.4 kg** (demo seed) |
| 10. Open supply | open POs minus what was received, plus request lines not yet in a PO. A PO line whose ETA is **after** the stockout date does not count | `workflow.open_supply_detail`, `planning.split_supply` | `purchase_orders`, `purchase_order_lines`, `goods_receipt_lines`, `purchase_requests`, `purchase_request_lines`, `ext_po_line_status` | 0 |
| 11. Alert? | position (on hand + open supply) ≤ ROP → ALERT | `assess_material` | | 461.4 ≤ 723.8 → **ALERT** |
| 12. Severity | cover days = on hand ÷ daily use. Critical if cover < lead time | | | 461.4 ÷ 58.3 = **7.9 days** < 10 → **critical** |
| 13. Dates | stockout = today + cover; order-by = stockout − lead time (never before today) | | | stockout **2026-07-07**, order by **2026-06-30** |
| 14. Order quantity M | target = daily use × (lead + review 7 days) + safety stock; shortfall = target − position; **rounded UP to a multiple of the MOQ** | | | target 1,132.1 kg − 461.4 = 670.7 kg → 2 × 500 = **1,000 kg** |
| 15. Cost | quantity × median of past prices (also the cheapest and dearest) | | | 278.46 EGP/kg → **278,460 EGP** (range 84,930 to 412,670) |

**"Stock unknown, not zero":** the database has no real raw-material stock. If the agent treated "no record" as 0 kg, it would order everything. So `stock_on_hand` returns `None` when there is no opening record, and `assess_material` sets `STOCK_UNKNOWN` and orders nothing.
- The demo's step 1 shows this: "alerts: 0, materials with unknown stock: 29".
- **TESTED.**

**What happens after an alert:** `agent.run` writes a recommendation and a **draft purchase request** (`workflow.create_recommendation`, `workflow.create_purchase_request`). It also drafts supplier messages. A rerun does not duplicate them, because open requests count as supply (`test_rerun_does_not_duplicate_requests`).

**Weak points to say honestly:** the forecast is a simple 8-week average, not a trained model. Recorded orders are not true demand. Product size and density are marked "unverified" in the source. The Carbomer price history varies from 84.93 to 412.67 EGP/kg, so the median is shown together with its range.

---

## 2. How it connects to the database

- **SQLite file, opened by `db.connect`.** The agent controls transactions itself: `db.tx` does `BEGIN IMMEDIATE`, then `COMMIT`, or `ROLLBACK` on any error, so a half-finished change is never saved.
- **Always a copy:** the demos copy the file. The API refuses to open the original file name (`api.create_app`, `get_agent`). **TESTED:** `test_original_database_unchanged_after_full_demo` compares the file's fingerprint (sha256) before and after.

**It reads:** the history tables in section 1.

**It writes:**
- **The team's simulation tables:** `simulation_environments`, `stock_locations`, `stock_items`, `inventory_movements`, `recommendations` (+events), `purchase_requests` (+lines), `purchase_orders` (+lines, +events), `goods_receipts` (+lines).
- **Its own tables, all named `ext_…` (`store.py`):** RFQs, quotes, companies, contacts, delivery events, PO line status, actual lead times, receipt dates, notifications, outbox, and others.
- **Every row carries an `environment_id` and an actor.**

**It never modifies the history tables** (orders, BOM, products, suppliers, RFQ history, production, inventory snapshots, and others). Database triggers make any change to them fail with "immutable imported baseline". **TESTED** in `test_history_tables_are_never_modified` and `test_history_tables_untouched_by_procurement_flow`.

**Rules the database itself enforces on stock** (trigger `wf_ledger_balance`):

| Rule | Error message |
|---|---|
| The opening must be exactly 0 | "opening must explicitly be zero" |
| No movement before an opening | "stock UNKNOWN before opening" |
| No movement dated earlier than the last one | "backdated stock movement" |
| Stock can never go below zero | "negative inventory" |
| Stock goes **up** only through a goods receipt | "unsupported positive stock movement" |
| A receipt movement must match its receipt line exactly | "receipt ledger mismatch" |
| Movements can never be edited or deleted | "append-only simulation record" |
| PO lines are frozen once the PO leaves draft | |

**How `stock-set` works with these rules** (`agent.ReplenishmentAgent.count_stock`):
- **A lower count** becomes one negative *adjustment* movement (`workflow.count_stock_down`).
- **A higher count, or the first count**, is allowed only in a demo/sandbox environment. It goes through a labelled "SANDBOX STOCK ENTRY" chain: request → approval → PO → send → immediate receipt (`agent._sandbox_receive`). This is the only way the ledger accepts more stock.
- **The agent itself can never count stock.**
- **TESTED:** `test_stock_count_sets_stock_through_the_ledger_and_drives_the_alert`. **SIMULATED:** the stock is invented.

---

## 3. How alerts are sent, and how they will appear on the website

**Sending** (`notify.Notifier`):
- `notify()` always prints to the **console**.
- It also emails every address in `messaging.json` → `alerts.email_to` (currently empty).
- It posts to a Slack/Teams **webhook** if env `AGENT_ALERT_WEBHOOK` is set.
- It posts to **Telegram** if env `AGENT_TELEGRAM_TOKEN` and `telegram_chat_id` are set.

**Dry run versus live:**
- **Dry run:** the mailer `mode` is `"dry_run"` by default (`mailer.Mailer`). Emails are written as `.eml` files in `outbox/`, and webhooks are only logged.
- **Live:** `"live"` (or env `AGENT_SEND_MODE=live`) sends for real.

**Repeat rule:** the same alert (same key, for example `restock:Carbomer_Ultrez_20`) is not repeated within `repeat_hours` (24), **unless it gets worse** (warning → critical). Every alert that goes out is saved in `ext_notifications`, and every message in `ext_outbox`.
- **TESTED** (dry run only): `test_alert_not_repeated_but_escalation_is_sent`.
- Real email, webhook and Telegram: **WRITTEN BUT NOT TESTED.**

Alert types:
- `restock`: one per material.
- `late`: delivery problems.
- `quote`: a quote arrived.
- In `ops.watch` also: "no reply to the RFQ" and "supply at risk / late delivery".

**On the website (`api.py`):**
- `GET /alerts` is **computed live** every time it is called (`ag.analyze()`, `ag.delivery_alerts()`). It is **not** read from `ext_notifications`, and calling it sends nothing.
- It returns what to order and why, materials that need sourcing, materials with unknown stock, late/at-risk deliveries, and RFQs waiting for a reply.
- `GET /stock` returns red/amber/green per material.
- **TESTED** through the API test client.

**Missing for the website team (NOT BUILT):**
- an endpoint for the alert history (`ext_notifications`)
- a way to acknowledge or dismiss an alert
- the time of the last `watch` run
- summary counts
- a push channel (for now the website must poll `GET /alerts`, for example every few minutes)

**Hourly run:** `python agent.py --db work.db watch` runs one cycle (`ops.watch`):
- runs the agent and sends restock alerts
- reads the inbox
- chases late deliveries
- marks RFQs with no reply and drafts reminders
- sends delivery-risk alerts

It does **not** run by itself. **WRITTEN BUT NOT TESTED** as a whole (no test calls `watch`). On Windows, schedule it with Task Scheduler:
```
schtasks /Create /SC HOURLY /TN ReplenishmentWatch /TR "\"C:\Users\moham\.venvs\replenishment_agent\Scripts\python.exe\" \"C:\Users\moham\OneDrive - Mansoura University - Main\Desktop\zawolf\replenishment_agent\agent.py\" --db \"C:\Users\moham\OneDrive - Mansoura University - Main\Desktop\zawolf\replenishment_agent\work.db\" watch"
```
Careful: `watch` uses the real date unless you pass `--today`. With the sandbox data (June 2026), every delivery would look late.

---

## 4. How the supplier message (RFQ) is written

**Builder:** `drafter.rfq_message`, called by `rfq._insert` for English and Arabic.
- **The letter part** (`drafter.template_message`): "Dear …, please confirm your unit price, delivery date and minimum order quantity for: item, quantity in kg or pieces, needed-by date", plus the sentence **"This is a draft request for quotation and does not commit us to a purchase."** The Arabic version is the same.
- **The reply block** (always fixed): one line per item, with blanks the supplier fills in: `unit price: EGP ____ per kg | MOQ: ____ | lead time: ____ days | valid until: ____`. The fixed format lets `quotes.parse_reply` read the answer back.
- **Supplier's own product name:** if a person confirmed it, it is shown next to ours (`drafter._label`).
- **Reminders** (`drafter.reminder_message`) add "we have not yet received your reply to RFQ-…".

**Why there is no price:** an RFQ *asks* for prices. Two checks enforce this:
- `drafter.check_rfq_text` refuses a price, discount, %, or purchase promise, and requires the no-commitment sentence.
- It runs when a person edits the text (`rfq.edit_rfq`) and again just before sending (`rfq.send_rfq`).
- **TESTED:** `test_text_with_a_price_is_refused`.

**The number guardrail** (`drafter.numbers_are_safe`): if an LLM rewrites the letter and its text contains **any number that is not in the template**, the rewrite is thrown away and the template is used. **TESTED** with a fake LLM: `test_llm_text_with_invented_number_is_rejected`.

**Real example from the demo (RFQ-3-00001):**
```
Dear Clariant Chemicals Egypt,
Regarding our request for quotation RFQ-3-00001, please confirm your unit price, delivery date and minimum
order quantity for the following items:
- Carbomer_Ultrez_20: 1,000 kg - needed by 2026-07-10
- Coco_Amido_Betaine_CAPB: 1,500 kg - needed by 2026-07-11
This is a draft request for quotation and does not commit us to a purchase.
Reference: RFQ-3-00001 (please keep it in the subject of your reply)
Carbomer_Ultrez_20 | unit price: EGP ____ per kg | MOQ: ____ | lead time: ____ days | valid until: ____
```
"Needed by" = today (2026-06-30) + lead time (10 days).

---

## 5. Which AI / LLM is used, and where

**There are exactly two places:**

| Place | What the LLM may do | Guardrail |
|---|---|---|
| `drafter.draft_message` (used for the purchase-request messages in `agent._drafts` and the RFQ letter in `drafter.rfq_message`) | Rephrase the letter politely | Any new number → rejected, template used. The reply block is never rewritten. The RFQ text check still runs before sending |
| `quotes.ingest` → `quotes._llm_extract` (reading a supplier's reply email) | Extract price, MOQ, lead time and validity when the normal parser finds fewer lines | Price, MOQ and lead time must appear in the email, or the whole answer is rejected. **Dates are not checked** (a weakness). The quote is saved as "extracted" and a **person must confirm it** before it is used |

**Provider and model (file `llm.py`, the only file that knows model names):**
- **Gemini**, called through Google's REST API with the `requests` library (no extra package), exactly like your `anchor` project.
- `GEMINI_API_KEY` switches it on.
- `GEMINI_MODEL` chooses the model. The default is `gemini-3.8-flash`. For a "3.7" model, set its exact ID.
- If the main model is overloaded (HTTP 429/5xx) or unknown (404), `GEMINI_MODEL_FAST` (`gemini-3.5-flash-lite`) is tried.
- `LLM_PROVIDER=none` switches all AI off.
- Claude is still possible with `LLM_PROVIDER=anthropic`, which needs `pip install anthropic`.

**Check it:** `python agent.py --db work.db llm-check` prints which provider is used, a test answer, and an English and an Arabic letter with `source=llm`, or `template` if the AI text was refused or failed.

**Without a key, or when the call fails:** `llm.LLMError` is caught. Messages use the template, and replies use the parser.

- **TESTED with a fake server** (`tests/test_llm.py`): the request shape, the key sent in a header, fallback to the fast model, no retry on a bad key, and the number guardrail applied to Gemini text.
- I also called Google's real endpoint with an **invalid** key and got "HTTP 400, key not valid", so the connection reaches Gemini.
- A call with a **real key has not been run yet.**

**Can the LLM change a quantity, price, date, approval or send? No.**
- Quantities, dates and costs are calculated in `planning.py`.
- Approvals and sends happen only in `workflow.py`, by named people.
- An LLM-extracted price still needs a person to confirm it.

**In the demo and tests:** never a real LLM. The demo prints `source=template`. The tests pass **fake** LLM functions (`lambda p: …`) to prove the guardrails.

**Cost:** Gemini has a free tier with request limits; above it, and with Claude, you pay per use (per token). Nothing has been spent.

**Swapping models:** change `GEMINI_MODEL`. For another provider, add one function to `llm.py`. The guardrails stay the same, because they check the output, not the model.

**Status:** guardrails **TESTED** (with fakes). A real model **WRITTEN BUT NOT TESTED.**

---

## 6. How the agent connects with suppliers

### Your question: "how does it send an email directly after my permission?"

Three pieces of code, in this order:
1. **`workflow.rfq_send_gate`** (the permission check), before anything leaves:
   - the sender is a named person, not the agent
   - the RFQ status is `approved`
   - it was never sent before
   - its text is exactly what was approved (`message_hash == approved_hash`). Otherwise the approval is cancelled.
2. **`sender.RFQSender.deliver`** (the delivery). With `"send_mode": "smtp"` it builds a normal email and sends it through your mail server:
   - uses Python's standard `smtplib`: STARTTLS, login, `send_message`
   - takes the server from `messaging.json` → `smtp.host/port/user`
   - reads the password **only** from the environment variable `AGENT_SMTP_PASSWORD`
   - refuses any recipient not on `recipient_allowlist`, unless `test_recipient_override` redirects the email to you
3. **`workflow.rfq_mark_sent`**: only if delivery succeeded, the RFQ becomes `sent`, with who sent it, when and how. If the mail server fails, the RFQ stays `approved` and nothing is marked sent.

**What you used to connect:** nothing external beyond your company's normal mail server. There is no third-party email service, and no extra library (`smtplib` comes with Python).

**Status:**
- The gate and the allowlist/override logic are **TESTED** with a fake mail server.
- A **real** server: **WRITTEN BUT NOT TESTED.** Your first trial to your own mailbox is the proof.

### The two separate switches (both in `messaging.json`)

| Switch | Controls | Default | Environment override |
|---|---|---|---|
| `"mode"` | the mailer: alert emails, **PO emails**, webhooks, reading the inbox by IMAP | `"dry_run"` | `AGENT_SEND_MODE` |
| `"send_mode"` | **RFQs only** | `"simulated"` | `AGENT_RFQ_SEND_MODE` |

`send_mode` values:
- **simulated:** written to `outbox/`. **TESTED.**
- **mailto:** a `mailto:` link the person opens in their own mail program, with nothing stored. **TESTED.**
- **smtp:** see above.

Other channels:
- **WhatsApp:** always a `wa.me` link the person opens and presses Send on. **TESTED.**
- **Web form or phone:** the text is saved for a person, who then runs `rfq-mark-sent`.

An RFQ sent by SMTP **ignores** `mode`. A PO email **ignores** the allowlist and the override (Correction 4).

### Incoming replies

**Reading** (`mailer.Mailer.fetch`):
- In live mode with an IMAP host, it reads unread emails (**WRITTEN BUT NOT TESTED**).
- Otherwise it reads `.eml` files dropped in `inbox/` (**TESTED**: demo and tests).

**Matching and parsing:**
- `ops.poll_inbox` matches an email by the `[RFQ-…]` or `[PO-…]` tag in the subject, and handles each email only once.
- `quotes.parse_reply` reads English or Arabic, Arabic digits, the pipe format, kg/ton/piece, and "regret / غير متوفر" as a decline.
- **TESTED:** `test_parse_pipe_format_reply`, `test_parse_arabic_free_text_with_arabic_digits`, and the procurement demo (8 replies: 7 quotes, 1 decline).

**Entering a quote by hand:**
- `quotes.enter_quote` (API `POST /quotes`) is saved as confirmed by the person who typed it.
- The CLI `quote-new` + `quote-add-line` path needs a second person (`quote-confirm`).

**Units** (`quotes.price_basis`): chemicals per kg or ton, packaging per piece or 1000. Anything else is refused. **TESTED.**

**To a purchase order:**
- `agent.make_purchase_orders` uses the best confirmed quote per line (`quotes.selection`: on time and above MOQ first, then cheapest).
- The newest valid quote also replaces the history price in planning (`quotes.latest_valid_quotes` → `planning.sourcing`).
- **TESTED.**

### A SAFE first real test to your own mailbox
1. Keep `"mode": "dry_run"`, so no alert or PO email can go out.
2. Set:
   - `"send_mode": "smtp"`
   - `"from_address"`
   - `"smtp": {"host", "port": 587, "user", "starttls": true}`
   - **`"test_recipient_override": "your.own@email"`**
   - keep `"recipient_allowlist": []`
3. In cmd: `set AGENT_SMTP_PASSWORD=...`. Gmail and Microsoft 365 need an app password, and IT must allow SMTP.
4. Approve one RFQ and send it. It arrives at **your** address, with the real supplier shown in the subject. Check that the Arabic displays correctly.

---

## 7. How delivery tracking works

**Status chain** (`tracking.CHAIN`): sent → acknowledged (= confirmed_by_supplier) → in_production → shipped → in_transit → out_for_delivery → delivered, plus delayed or exception. The website-friendly status comes from `tracking.delivery_view`.

**Three sources of updates:**

| Source | Code | What it can and cannot do | Status |
|---|---|---|---|
| Supplier email parser | `tracking.parse_status_email` | **Can:** English/Arabic status words, tracking numbers after "tracking/AWB/رقم الشحنة", a list of carrier names, an ETA date after "expected/ETA/موعد الوصول", and shipped quantities per line with kg/ton/pcs. **Cannot:** "next Tuesday", attachments, quantities without units, or two POs in one email | **TESTED** |
| Carrier API | `tracking.GenericJsonCarrier`, `refresh_from_carriers` | General connector, no carrier configured, and nothing calls it | **WRITTEN BUT NOT TESTED** |
| A person | CLI `track`, API `POST /deliveries/{po}/update` | Any status, ETA, confirmed quantity, carrier | **TESTED** |

**Late versus at risk** (`tracking.delivery_view`):
- **Late:** today is after the current ETA and the line is not fully received.
- **At risk:** the current ETA is after the material's stockout date.
- At-risk supply is **not counted** as cover in planning (`planning.split_supply`).
- `tracking.delivery_alerts` suggests one of three actions:
  - another known supplier who can deliver before the stockout
  - expediting or a partial shipment (if the delay is within 7 days)
  - expediting and looking for another supplier
- **TESTED:** `test_late_and_at_risk_alerts_fire_on_the_right_dates`.
- Demo example: "Carbomer … 1 day(s) late (ETA 2026-07-11). Arrives 4 day(s) after the planned stockout on 2026-07-07."

**Partial receipts** (`workflow.receive_purchase_order`): stock rises by exactly what was received, through a ledger `receipt`. The PO becomes `partially_received` and stays open. Receiving more than is open is refused. **TESTED.**

**Real lead times feed back:** when a line is complete, receipt date − sent date is stored in `ext_actual_lead_times`. `planning.sourcing` then blends it into lead mean and spread.
- Demo: Carbomer 6.0 days (quote) + 12 days (measured) → **9.0 days, spread 3.0**.
- **TESTED:** `test_actual_lead_times_change_lead_mean_and_sd`.

**Supplier scorecard** (`tracking.scorecard`): average confirmation days, lead time, on-time %, fill rate.
- It ran correctly in the (corrected copy of the) procurement demo. Example: SUP-EG-04: confirmed in 1 day, lead 7 days, 100% on time, 80% filled.
- There is **no automatic test** for it.

---

## 8. Supplier discovery and companies

**CSV import** (`companies.import_csv`):
- Reads columns name, phone, whatsapp, email, website, city, category, products. Arabic headers also work.
- Updates the same company name instead of duplicating it.
- **TESTED** with `demo/companies_sample.csv`.

**Egyptian phones** (`companies.egypt_phone`): turns `0103-3330-150` or Arabic digits into `+201033330150`. Mobiles (010/011/012/015) are used as WhatsApp. **TESTED.**

**Matching** (`companies.matching`):
- **"product" match:** the company's product text names the material.
- **"category" match:** words like كيماويات / خامات / عبوات fit the kind of material. This is broad, so a person must review the list.
- Companies marked `do_not_contact` are never asked.
- **TESTED.**

**Verification:** companies are **not** verified (Correction 7). The only protection is the person who approves each RFQ.

**Does anything search the web today?**
- `scraper.py` reads supplier catalog pages listed in `supplier_sites.json`. **All are empty.** It obeys robots.txt.
- `companies.scrape_directory` reads business directories in `directories.json`. **Yellow Pages and Al Fehris are switched OFF** (`"enabled": false`): their terms of use were not checked, and Yellow Pages refused automated access (403) on 2026-11-29.
- Only the offline demo pages are switched on. **TESTED** on demo pages only.
- **AI web search (added 2026-11-29): `discover.py`.**
  - Gemini with Google Search lists companies for a material, and keeps only rows with a source page.
  - It writes `discovered/<material>_<date>.csv` with an empty `verified_by` column. **Nothing is saved or contacted.**
  - A person checks each row on its source page, deletes the wrong ones, and writes their name in `verified_by`.
  - `companies.import_csv` imports only signed rows and stores who checked them.
  - **TESTED** with a fake Gemini server (`tests/test_llm.py`). A real search has not been run (needs your key).

**Status of the safe AI discovery design** (items 1 to 3 are now built in `discover.py` as a CSV a person signs; 4 and 5 still apply to old CSVs without a `verified_by` column):
1. Store results only as *candidates* (a new status such as `candidate`). Never send to them directly.
2. Require a source link for every contact detail.
3. A person verifies each one (opens the source, and for important suppliers calls them), and the system records `verified_by`.
4. Block RFQs to unverified contacts in `rfq.create_sourcing_rfqs`.
5. Keep the same RFQ approval and allowlist.

---

## 9. What is real, simulated and not done

| Feature | Status |
|---|---|
| Restock math (BOM → daily use → safety stock → ROP → order quantity) | TESTED |
| Stock unknown ≠ zero | TESTED |
| Purchase request, maker-checker, PO approvals | TESTED |
| RFQ approval gate, hash check, no second send, agent never approves or sends | TESTED (+ 2 "mutation" tests that remove a rule and confirm a test fails) |
| RFQ text in English and Arabic, no price | TESTED |
| Send: simulated / mailto / WhatsApp link | TESTED |
| Send: real SMTP | WRITTEN BUT NOT TESTED (fake server only) |
| Inbox from files / IMAP | TESTED / WRITTEN BUT NOT TESTED |
| Quote parsing, manual quotes, unit checks, comparison | TESTED |
| LLM rewriting / extraction | Guardrails TESTED with fakes; real model WRITTEN BUT NOT TESTED (package not installed) |
| Delivery tracking, late / at-risk, partial receipts, lead-time feedback | TESTED |
| Carrier tracking API | WRITTEN BUT NOT TESTED |
| Supplier scorecard | Seen working in the demo copy; no automatic test |
| Alerts: console + dry run / real email, webhook, Telegram | TESTED / WRITTEN BUT NOT TESTED |
| `watch` hourly cycle | WRITTEN BUT NOT TESTED as a whole |
| Companies: CSV, matching, phones, batch approve/send | TESTED (demo companies) |
| Directory reading on real sites | Switched OFF |
| JSON API (34 paths) + test page | TESTED (test client + one real server start) |
| `run_procurement_demo.py` | BROKEN by one line (Correction 1) |
| Opening stock | SIMULATED (invented by `seed` or `stock-set`) |
| Approval limits (100,000 / 1,000,000 EGP) and other policy values | SIMULATED (invented in `policy.json`) |
| Prices per kg (chemicals) / per piece (packaging) | Assumption, not confirmed |
| Product size and density | Unverified in the source data |
| Website login, alert history / acknowledge endpoints, WhatsApp Business API, automatic web forms, AI web search, real forecasting model | NOT BUILT |

---

## 10. What you did, and what to say in the meeting

**A fair description** (say it this way, honestly): "I specified the problem and the rules, and built the agent in stages with an AI coding assistant, reviewing and testing each stage."
- **Version 1:** restock math, purchase request, maker-checker, simulated send.
- **Version 2:** supplier website matching, RFQs, quote reading, delivery tracking, alerts.
- **Version 3:** permission-gated sending with a message fingerprint, Arabic/English RFQs, quotes overriding history, at-risk logic, partial receipts, measured lead times, JSON API, company lists, stock counting.

The specifications for v3 (the task documents) were written by you. Every stage is checked by automatic tests (66), by a demo, and by proving that the original database file is unchanged. Say clearly that most of the code was generated, and that your job was the specification, the decisions and the verification. Supervisors respect that more than a claim you can't defend.

**10 likely supervisor questions:**
1. *Why trust the order quantity?* Every number comes from code and data (section 1). An LLM never sets a number, and the formula is tested against hand calculations.
2. *What if the stock data is wrong?* Unknown stock means no order. A wrong count gives a wrong alert, so a real stock feed is needed before real use.
3. *Can it email a supplier by mistake?* Only after a person approves, only once, only with the exact approved text, and in SMTP mode only to allowed addresses. Default: nothing leaves.
4. *Why a safety stock of 95%?* `service_level_z` = 1.645 is an assumption in `policy.json`. The company should choose it.
5. *What if the supplier changes the price later?* Quotes have a validity date. Expired ones (or ones older than 30 days) are ignored.
6. *Is the forecast good?* It is a baseline 8-week average. Replacing it means changing one function in `planning.py`.
7. *What did the AI do?* It helped write the code. In the running agent, the LLM is optional, off, and guarded.
8. *Can the database be damaged?* It only works on copies, history tables are protected by triggers, and stock is append-only.
9. *What is not finished?* Real email, IMAP, carrier API, login, real stock, real contacts (section 9).
10. *How would the website use it?* Through the JSON API (`API.md`). All the rules are inside the agent, so the website can't bypass them.

**10 questions to ask your supervisor:**
1. Who may approve an RFQ and a PO, and what are the real EGP limits?
2. Are prices per kg (chemicals) and per piece (packaging) correct?
3. Where will real opening stock come from?
4. May we contact new suppliers found in directories, and who checks the contacts?
5. Which mailbox should send RFQs, and can IT allow SMTP?
6. What service level (stockout risk) does the company accept?
7. Should the agent write directly to the simulation tables or call the teammate's APIs?
8. Which carriers do the suppliers use (Aramex, Bosta…)?
9. Should the forecast use the Data team's model?
10. What must be finished before a pilot with one real supplier?

---

## Glossary

| Term | Meaning |
|---|---|
| BOM (bill of materials) | The recipe: how much of each material goes into one product |
| Scrap allowance | Extra material for waste in production |
| Lead time | Days from ordering until the goods arrive |
| Safety stock | Extra stock kept for surprises (demand or delay) |
| Reorder point (ROP) | The stock level at which you must order |
| Cover days | How many days the current stock lasts |
| Stockout date | The day the stock runs out if nothing arrives |
| MOQ | Minimum order quantity the supplier accepts |
| Order quantity (M) | How much the agent proposes to order, rounded up to the MOQ |
| RFQ | Request for quotation: asking a supplier for price and delivery |
| Quote | The supplier's answer with prices |
| PR (purchase request) | An internal request to buy, waiting for approval |
| PO (purchase order) | The official order sent to the supplier |
| Maker-checker | The person who prepares something cannot approve it |
| Ledger | A list of stock movements that can only grow, never be edited |
| Goods receipt | Recording that goods arrived; the only way stock rises |
| ETA | Estimated time of arrival |
| Late / at risk | Past the ETA / arriving after the stockout |
| SMTP / IMAP | The standard ways to send / read email |
| Allowlist | The addresses the agent may email |
| Message hash | A fingerprint of the text; any change after approval is detected |
| Dry run / simulated | Practice mode: written to files, nothing sent |
| API | A way for the website to talk to the agent using JSON |
| LLM | A large language model, an AI that writes text (here: optional, off) |

## The whole flow (where a person must act: 👤)

```
 orders + recipes + stock
          |
   [agent] calculates -> ALERT (red/amber) -> draft purchase request
          |
   [agent] drafts RFQs (EN + AR, no price)
          |
   👤 approve RFQ (not the creator, never the agent)
          |
   👤 send  -> gate: approved? unchanged? not sent before? -> simulated | mailto | SMTP | WhatsApp link
          |
   supplier replies -> [agent] reads it  ->  👤 confirm quote  (or 👤 type the quote in)
          |
   👤 approve purchase request (role must reach the EGP limit)
          |
   [agent] drafts POs from the best quotes -> 👤 approve PO (second person) -> 👤 send PO
          |
   updates: supplier email / 👤 manual / (carrier API, not tested)
          |
   [agent] late? at risk? -> alert + suggestion
          |
   👤 warehouse receives (partial or full) -> stock rises -> real lead time back into planning
```

## Demo script for the meeting (cmd)

```bat
cd "C:\Users\moham\OneDrive - Mansoura University - Main\Desktop\zawolf\replenishment_agent"
set PYTHONIOENCODING=utf-8
set PY=C:\Users\moham\.venvs\replenishment_agent\Scripts\python.exe
```

| # | Command | Say | Expect |
|---|---|---|---|
| 1 | `%PY% -m pytest tests -q` | "66 automatic checks of the math and the rules" | `66 passed` |
| 2 | `%PY% run_demo.py --db smart_supply_chain_simulation_v5_recovered_review1.db` | "The whole story in 12 steps on a copy" | STEP 1 to 12, last line `Original database unchanged: True` |
| 3 | `copy /Y smart_supply_chain_simulation_v5_recovered_review1.db work.db` | "A working copy; the original is never touched" | `1 file(s) copied.` |
| 4 | `%PY% agent.py --db work.db stock-set --material Carbomer_Ultrez_20 --qty 400 --by wael` | "The warehouse counts 400 kg of Carbomer" | `UNKNOWN -> 400.0 kg` |
| 5 | `%PY% agent.py --db work.db stock-set --material Glycerin_BP_99.5 --qty 20000 --by wael` | "Plenty of glycerin" | `UNKNOWN -> 20,000.0 kg` |
| 6 | `%PY% agent.py --db work.db stock` | "Red = order now, green = fine" | Carbomer RED (6.9 days, lead 10), Glycerin GREEN |
| 7 | `%PY% agent.py --db work.db run` | "The alert and the proposal" | Carbomer critical, 1,000 kg from SUP-EG-04; `Draft purchase request PR-3-0000X created` |
| 8 | `%PY% agent.py --db work.db rfq-create --pr 3` (3 = the number in `PR-3-00003` from step 7) | "The agent drafts the price request" | `RFQs pending approval: [1]` |
| 9 | `%PY% agent.py --db work.db rfq-approve --rfq 1 --by replenishment_agent` | "The agent tries to approve its own work" | `REFUSED: … can prepare but never approve` |
| 10 | `%PY% agent.py --db work.db rfq-approve --rfq 1 --by omar` then `%PY% agent.py --db work.db rfq-send --rfq 1 --by sara` (twice) | "A person approves; practice send; a second send is blocked" | `approved`, `'mode': 'simulated'`, then `REFUSED` |

Afterwards: `del work.db` and `rmdir /S /Q outbox`.

---

## Where I differ from what you were told before

1. "Both demos run": `run_procurement_demo.py` crashes at step 3 (Correction 1).
2. "Tests covered only the simulated path": they also cover a fake SMTP server (Correction 2).
3. "I haven't seen your messaging.json": it exists, with these settings (Correction 3).
4. Nothing earlier mentioned that PO emails bypass the allowlist and the test override (Correction 4).
5. "Measured lead time replaces history after 3 orders": it is now blended from the first one (Correction 5).
6. "LLM needs an API key": it also needs `pip install anthropic`, which is not installed (Correction 6).
7. "A person verifies contacts": only for supplier contacts added with `add_contact`. Directory and CSV companies are unverified (Correction 7).
8. "65 tests": 66. "33 API endpoints": 34 paths.
9. "`watch` is meant to run every hour": true, but it is untested as a whole and does not call the carrier API.
10. "Al Fehris has no terms page": this was only checked on its home page.

## Settings to check before any real supplier is contacted

**`messaging.json`:**
- `mode` (keep `dry_run` until PO emails are wanted)
- `send_mode`
- `recipient_allowlist`, and **never `"*"` until contacts are verified**
- `test_recipient_override` (your own address for the first trial)
- `from_address`
- `smtp.*`
- `imap.*`
- `alerts.email_to`

**`policy.json`:** approval bands (invented), `service_level_z`, `review_days`, `rfq_followup_days`, `quote_max_age_days`.

**`suppliers_contacts.json`:** PO emails use these addresses, with no allowlist.

**`directories.json`:** keep real directories `"enabled": false` until their terms are checked.

**Environment variables:**

| Variable | Note |
|---|---|
| `AGENT_SEND_MODE` | overrides `mode` |
| `AGENT_RFQ_SEND_MODE` | overrides `send_mode` |
| `AGENT_TEST_RECIPIENT` | overrides `test_recipient_override` |
| `AGENT_SMTP_PASSWORD` | |
| `AGENT_IMAP_PASSWORD` | |
| `AGENT_ALERT_WEBHOOK` | |
| `AGENT_TELEGRAM_TOKEN` | |
| `GEMINI_API_KEY` | turns the AI on |
| `GEMINI_MODEL` | |
| `GEMINI_MODEL_FAST` | |
| `LLM_PROVIDER` | gemini / anthropic / none |
| `ANTHROPIC_API_KEY` | |
| `CLAUDE_MODEL` | |
| `AGENT_TODAY` | the business date |
| `AGENT_DB` | for the API |
