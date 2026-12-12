# Replenishment agent (alert -> purchase list -> draft supplier message)

Autonomy level 1: the agent PREPARES. A human approves. Sending is simulated by default; v4 can email an approved RFQ
through the company mailbox (see SEND_SETUP.md). Numbers never come from an LLM.

## Files
| File | Job |
|---|---|
| `planning.py` | BOM explosion, weekly demand, safety stock, reorder point, order quantity (pure math) |
| `workflow.py` | All writes to the simulation tables, maker != checker, audit events, ledger rules |
| `drafter.py` | Supplier messages (Arabic / English). An LLM may only rephrase; invented numbers are rejected |
| `agent.py` | Orchestrator, demo stock seeding, command line |
| `policy.json` | Service level, review days, approval bands (ASSUMPTIONS, replace with real policy) |
| `material_aliases.json` | Name matching result (a human must confirm each line) |
| `run_demo.py` | One-command demo of the whole flow on a temporary copy |
| `HANDOVER.md` | Status, assumptions to confirm, open questions, next steps |
| `tests/test_agent.py` | 20 tests: math, workflow gates, sealed history, drafter guardrails |

## Quick start
```
python -m venv .venv && .venv\Scripts\activate        (Mac/Linux: source .venv/bin/activate)
pip install -r requirements.txt
python run_demo.py --db smart_supply_chain_simulation_v5_recovered_review1.db     # whole flow, 12 steps
pytest tests -q                                                                    # 65 tests
```
On this PC a ready environment exists: `C:\Users\moham\.venvs\replenishment_agent\Scripts\python.exe`
(Anaconda's packages + FastAPI; kept outside OneDrive so it is not synced).
`sample_output.txt` is the output of that demo. `HANDOVER.md` lists what is done, what to confirm and what is next.

## Run step by step (always on a COPY of the database)
```
cp smart_supply_chain_simulation_v5_recovered_review1.db work.db
python agent.py --db work.db seed                       # demo stock (sandbox only)
python agent.py --db work.db run                        # alerts + draft purchase request + drafts
python agent.py --db work.db approve --pr 2 --by procurement_manager
python agent.py --db work.db po --pr 2                  # draft purchase orders, one per supplier
python agent.py --db work.db po-approve --po 10 --by finance_checker
python agent.py --db work.db po-send --po 10 --by finance_checker    # SIMULATED
pytest tests -q
```
Optional AI (Gemini): `set GEMINI_API_KEY=...` and optionally `set GEMINI_MODEL=...` (default gemini-3.8-flash,
fallback gemini-3.5-flash-lite), then `python agent.py --db work.db llm-check`. Without a key the templates are used.
The AI may only rephrase letters and help read replies; numbers are guarded and quotes need a person (see `llm.py`).

## The logic
```
need/week  = weekly recorded orders x BOM (grams or pieces) x (1 + scrap allowance)
safety     = z * sqrt(lead * sigma_day^2 + (mu_day * sigma_lead)^2)
ROP        = mu_day * lead + safety
alert when   on_hand + open orders <= ROP        (critical if cover days < lead time)
order qty  = (mu_day * (lead + review days) + safety - position), rounded UP to a MOQ multiple
```

## Sourcing, quotations and delivery tracking (v2)
```
alert ──> purchase request ──> RFQ to each supplier who has the item ──> supplier replies with prices
  │                                   ▲                                      │
  │ email/Slack/Telegram       website scraping finds                 quote read from inbox,
  ▼                            who sells what (+ contacts)            checked by a person
buyer                                                                         │
                     purchase order (best confirmed quote) <──────────────────┘
                          │ emailed to supplier
                          ▼
   sent -> acknowledged -> shipped (what + how much) -> out_for_delivery -> delivered -> goods receipt
          time to confirm, time to ship, transit days, total lead time, days late, short shipments
```
| File | Job |
|---|---|
| `scraper.py` | Reads supplier catalog pages (robots.txt respected), matches product names to our materials, stores contacts / quote forms found |
| `rfq.py` | One request for quotation per supplier, maker-checker approval, email or prepared text for a web form |
| `quotes.py` | Reads replies (EN/AR), extracts price, MOQ, lead time, validity; a person confirms; compares offers |
| `tracking.py` | Delivery events, shipped quantities, timeline and durations, late / short / unconfirmed detection, supplier scorecard |
| `notify.py` | Alerts by console, email, Slack/Teams webhook, Telegram; no repeats unless worse |
| `mailer.py` | SMTP out, IMAP in. **Dry run by default**: messages go to `outbox/`, replies are read from `inbox/*.eml` |
| `ops.py` | The new commands and the `watch` cycle |
| `store.py` | The new `ext_*` tables (history tables are not touched) |
| `messaging.json`, `suppliers_contacts.json`, `supplier_sites.json` | Settings to fill in (emails, sites, selectors) |
| `run_procurement_demo.py` | Offline demo of the whole v2 flow (invented sites in `demo/sites`, generated replies) |

```
python run_procurement_demo.py --db smart_supply_chain_simulation_v5_recovered_review1.db

python agent.py --db work.db scrape                       # read supplier sites in supplier_sites.json
python agent.py --db work.db catalog                      # matches waiting for review
python agent.py --db work.db catalog-confirm --id 3 --by buyer
python agent.py --db work.db contacts-found               # emails / quote forms seen on the sites
python agent.py --db work.db names                        # our material <-> each supplier's name and code
python agent.py --db work.db name-add --supplier SUP-EG-06 --material PK-PLASTIC-TUBE-125ML --name "Lamitube 125 cc" --code LT-125 --by buyer
python agent.py --db work.db rfq-create --pr 2
python agent.py --db work.db rfq-approve --rfq 1 --by buyer
python agent.py --db work.db rfq-send --rfq 1 --by buyer      # email, or text to paste in a web form
python agent.py --db work.db rfq-mark-sent --rfq 1 --by buyer # after submitting a web form by hand
python agent.py --db work.db inbox                        # reads replies: quotes and shipping notices
python agent.py --db work.db quote-ingest --rfq 1 --file reply.txt   # or paste a reply by hand
python agent.py --db work.db quote-new --rfq 1 --by buyer            # phone/PDF quote, then:
python agent.py --db work.db quote-add-line --quote 4 --line 2 --price 310 --per kg --moq 500 --lead 7
python agent.py --db work.db quote-show --quote 1
python agent.py --db work.db quote-confirm --quote 1 --by buyer
python agent.py --db work.db quote-compare --pr 2
python agent.py --db work.db po --pr 2                    # uses the best CONFIRMED quote per line
python agent.py --db work.db po-send --po 10 --by finance_checker    # emails the PO, starts the clock
python agent.py --db work.db track --po 10 --status shipped --by supplier --carrier Aramex --tracking AWB123 --ship 30=800000
python agent.py --db work.db track --po 10 --status delivered --by warehouse --receive
python agent.py --db work.db track-show --po 10
python agent.py --db work.db track-check                  # late / unconfirmed / short / ETA moved -> alerts
python agent.py --db work.db scorecard
python agent.py --db work.db watch                        # one full cycle; schedule it every hour
```
Going live: fill `suppliers_contacts.json`, set SMTP/IMAP hosts in `messaging.json`, put passwords in the
environment (`AGENT_SMTP_PASSWORD`, `AGENT_IMAP_PASSWORD`, optional `AGENT_ALERT_WEBHOOK`, `AGENT_TELEGRAM_TOKEN`),
then set `"mode": "live"` (or `AGENT_SEND_MODE=live`). Schedule `watch` with Windows Task Scheduler.

## v3: permission-gated RFQs, asking every company, delivery tracking, JSON API
```
alert -> RFQ drafts (en + ar, no prices) -> a person approves -> send (simulated | mailto/WhatsApp link | SMTP)
      -> supplier reply typed in as a quote -> newest valid quote overrides history in planning
      -> PO -> confirmed / shipped / ETA updates -> late + at-risk alerts with a suggestion
      -> partial / full goods receipt -> measured lead time blended into safety stock
```
| File | Job |
|---|---|
| `api.py` | FastAPI JSON API for the website team; `uvicorn api:app` with `AGENT_DB=<copy>.db`; docs at `/docs`; `API.md` |
| `static/index.html` | Bare test page for the API (Arabic shown right-to-left) |
| `sender.py` | How an approved RFQ leaves: `send_mode` simulated / mailto / smtp, recipient allowlist, test-recipient override |
| `companies.py` | Companies beyond the 10 suppliers: CSV import, business-directory reader (`directories.json`, off by default), matching to materials |
| `workflow.py` | + RFQ state machine, approval gate, message hash, agent-never-approves, partial receipts, actual lead times, ETAs |
| `planning.py` | + quotes override history, actual lead times blended into lead mean / sd, supply arriving after stockout not counted |

```
set AGENT_DB=work.db && uvicorn api:app --port 8000                        # API + test page on http://localhost:8000
python agent.py --db work.db stock-set --material Carbomer_Ultrez_20 --qty 400 --by wael   # your own stock numbers (kg / pcs)
python agent.py --db work.db stock                                         # stock table: red / amber / green
python agent.py --db work.db discover --material Glycerin_BP_99.5          # Gemini + Google Search -> discovered\*.csv
                                       # a person checks each row, writes their name in verified_by, then:
python agent.py --db work.db company-import --file companies.csv --by sara  # imports only checked rows
python agent.py --db work.db rfq-companies --material Glycerin_BP_99.5 --qty 500   # RFQ to every matching company
python agent.py --db work.db rfq-approve-batch --rfq 9 10 11 --by omar
python agent.py --db work.db rfq-send-batch --rfq 9 10 11 --by sara        # emails / WhatsApp links
python agent.py --db work.db rfq-followups                                 # no reply -> no_response + reminder draft
python agent.py --db work.db deliveries                                    # open POs, late / at-risk + suggestions
python agent.py --db work.db receive --po 10 --by wael --line 30=500000    # partial goods receipt
```

## v4: the agent sends approved RFQs itself, reads the replies, and searches uploaded files
```
approved RFQ -> ONE email (supplier's language first, other below; Reply-To; stored Message-ID) via company SMTP
            -> mailbox read by IMAP (messages stay unread for people) -> bounce | auto-reply | reply
            -> reply matched by In-Reply-To / References, then the RFQ number in the subject; sender checked
            -> DRAFT quote (confidence + review flags) -> a person confirms -> only then usable in a PO
uploaded files (PDF, Word, Excel, CSV, text, email) -> searchable -> questions answered only from them, with sources
```
| File | Job |
|---|---|
| `sender.py` | Bilingual email, every pre-send check (kill switch, sandbox, allowlist, verified contact, limits), crash-safe send, `mail-check`, `send-status` |
| `replies.py` | Reading the mailbox: classify, match, sender check, bounce → `bounced`, draft quotes, the "needs a person" list |
| `formfill.py` | Optional fill sheet for a supplier's OWN website form: off by default, robots.txt checked, never submits |
| `rag.py` | Documents: upload, text extraction, chunking, BM25 search (English + Arabic), answers with sources and a number check |
| `SEND_SETUP.md` | Step-by-step setup of real sending for a Windows cmd user, with IT questions and troubleshooting |
| `tests/test_sending.py` | 28 tests with a fake SMTP server and a fake mailbox (no network) |

```
python agent.py --db work.db send-status                 # every switch + warnings
python agent.py --db work.db mail-check                  # SMTP + IMAP login only, nothing sent
python agent.py --db work.db rfq-send-batch --rfq 9 10 --by sara     # SENT / MANUAL_PENDING / REFUSED / FAILED each
python agent.py --db work.db inbox                       # read replies now
python agent.py --db work.db replies-unmatched           # emails a person must decide on
python agent.py --db work.db reply-assign --id 7 --rfq 9 --by sara
python agent.py --db work.db rfq-redo --rfq 10 --recipient right@supplier.com --by sara    # after a bounce
python agent.py --db work.db rfq-send-reset --rfq 9 --by sara       # a send that did not finish, not in Sent folder
python agent.py --db work.db doc-add --file "quote.pdf" --kind quote --rfq 9 --as-quote --by sara
python agent.py --db work.db doc-ask --q "What MOQ did Nile Chem give for glycerin?"
set AGENT_SEND_ENABLED=0                                 # EMERGENCY STOP for every real send
```

## Rules it enforces
- Stock with no opening record is UNKNOWN, never zero.
- Materials with no RFQ history are listed as "needs sourcing", never ordered.
- Open purchase requests and orders count as supply, so a rerun does not duplicate requests.
- A purchase order needs an APPROVED request. Maker and checker must be different people.
- Every row carries environment_id and an actor. History tables are never modified.
- A website match, an RFQ and a supplier quote each need a person's confirmation; the agent cannot approve its own work.
- Prices only come from supplier replies. An LLM may help read a reply, but any number it returns that is not in the reply rejects its answer.
- Nothing is emailed or posted unless messaging mode is `live` (alerts, POs) / `send_mode` is `mailto` or `smtp` (RFQs).
- An RFQ is sent only when approved, by a person other than its creator / editor, with the exact approved text
  (message hash). An edit after approval voids it. One send per RFQ; a reminder is a new RFQ needing approval.
- RFQ text never states a price, discount or commitment. SMTP only to `recipient_allowlist`; WhatsApp is always a
  link a person presses Send on. Companies marked do_not_contact are never asked.
- Partial receipts allowed, never more than is open. Supply arriving after the stockout date is not counted as cover.
- Stock rises only by what the warehouse receives, which defaults to what the supplier says it shipped.
- v4: a real email goes only to an address a PERSON verified and that is on the allowlist, within hourly / daily
  limits, never with the kill switch on, and in a sandbox only when the mode is set explicitly for the session.
  A send that started but did not finish blocks the RFQ until a person checks the Sent folder (no double email).
- v4: a bounce marks the RFQ `bounced` and alerts; it is never re-sent. A resend is a new RFQ with a new approval.
- v4: a reply that cannot be matched with certainty (no header or subject match, unknown sender) waits for a person.
- v4: a reply or a document becomes a DRAFT quote; only a person confirms it. Answers about documents cite their
  passages, and an AI answer with a number that is not in those passages is refused.

## Known limits (be honest about these in the meeting)
- Baseline forecast (recent weekly average), not a trained model. Recorded orders are not true demand.
- Product size and density are unverified in the source, so quantities are scenario estimates.
- RFQ quotes for the same material vary by more than 100%; cost uses the median and shows the range.
- RFQ price and MOQ are read as per kg (chemicals) / per piece (packaging): confirm with the team.
- No raw-material stock exists in the history: the demo seed is invented. 39 materials have no supplier history.
- Approval bands are invented for the simulation.
- The Gemini connection was tested with a real key (letters); Google-Search company discovery hit the free quota (429).
- v4 real SMTP / IMAP is NOT tested against a real mail server: only fake servers. See SEND_SETUP.md, stage 3.
