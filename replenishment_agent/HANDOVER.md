# Handover: Replenishment Agent (v1)

## What it is
An agent that raises an alert when a raw material or packaging item will run short, prepares a draft purchase
request and Arabic/English supplier messages, and follows human approval to a draft purchase order and a
SIMULATED send. Level 1 autonomy: the agent prepares, humans decide, nothing leaves the system.

## Status
| Item | State |
|---|---|
| Demand to material need (orders x BOM x scrap) | Done, tested |
| Reorder point, safety stock, order quantity (MOQ rounding), cost range | Done, tested |
| Draft purchase request, recommendation, audit events | Done, tested |
| Maker-checker approvals, PO drafts, simulated send, simulated receipt | Done, tested |
| Arabic / English supplier message templates + number guardrail | Done, tested |
| LLM rewriting of messages (needs ANTHROPIC_API_KEY) | Written, NOT tested live |
| 20 automated tests (4 rule-breaking mutations caught) | Passing |
| Full explanation of every calculation and line | Document "Replenishment Agent: Calculations and Code Explained" |

## Confirm before trusting the numbers
1. RFQ price and MOQ are per kg (chemicals) and per piece (packaging)?
2. Name matches in material_aliases.json: Sodium_Chloride_Pure = Sodium_Chloride; PK-ALUM-TUBE-10ML = 10G; 25ML = 25G.
3. May the agent write to the simulation tables directly, or must it call the teammate's APIs? (Only workflow.py changes.)
4. Real approval limits (policy.json has invented ones: 100,000 and 1,000,000 EGP).
5. Who creates real opening stock for raw materials? (None exists in the history; the demo stock is invented.)

## Known limits
- Forecast = average of the last 8 complete weeks (not a trained model). Recorded orders are not true demand.
- Product size and density are unverified in the source: quantities are scenario estimates.
- RFQ quotes for one material vary by more than 100%: cost uses the median and shows the range.
- 39 materials have no supplier history and cannot be ordered.
- Safety stock assumes roughly normal demand and independent weeks, from 25 weekly points.

## v2: sourcing, RFQs, quotes, delivery tracking (added 2026-11-22)
| Item | State |
|---|---|
| Restock alerts by console / email / webhook / Telegram, no repeats unless worse | Done, tested (dry run) |
| Website scraping of supplier catalogs, match to our materials, contacts found | Done, tested on demo pages; no real site configured yet |
| RFQ per supplier, maker-checker, email or web-form text | Done, tested (dry run) |
| Reading replies (EN/AR, pipe format or free text), confirmation, comparison | Done, tested |
| PO from the best confirmed quote, emailed (dry run) | Done, tested |
| Delivery tracking: events, shipped quantities, durations, late/short/unconfirmed, scorecard | Done, tested |
| Observed lead times replace history lead times after 3 delivered orders | Done |
| Real SMTP/IMAP, carrier tracking APIs, LLM quote extraction, JavaScript sites (Playwright) | Written, NOT tested live |
| 37 automated tests | Passing |

Still to confirm: each supplier's email / RFQ form (`suppliers_contacts.json`), catalog URLs and selectors
(`supplier_sites.json`), each website's terms of use for scraping, the mailbox to use, and the carrier APIs.

## Not in this version
Negotiation agent, Copilot, RAG over policies, quote PDF/Excel attachment extraction, automatic web-form submission.

## Next steps
1. Send the confirmation questions above and agree the API endpoints.
2. Replace the baseline forecast with the Data team's model (one function in planning.py).
3. Test the LLM rewrite with an API key.
4. Add the negotiation and delivery agents, then the Copilot and RAG.

## v3: permission-gated RFQs, all companies, delivery tracking, API (added 2026-11-29)
| Item | State |
|---|---|
| RFQ flow draft -> pending_approval -> approved -> sent -> quote_received / no_response / declined / cancelled | Done, tested |
| Approver != creator / editor; agent never approves or sends; edit after approval voids it; message hash checked at send; never sent twice | Done, tested (+ 2 mutation tests) |
| RFQ text checked: no price, discount, %, commitment; no-commitment sentence kept; English + Arabic | Done, tested |
| Send modes simulated / mailto (mailto: and wa.me links) / smtp with allowlist and test-recipient override | Done, tested with a fake SMTP; real SMTP NOT tried |
| Sourcing RFQs for "needs sourcing" materials; a typed-in quote overrides history and ends "needs sourcing" | Done, tested |
| Companies beyond the 10 suppliers: CSV import, directory reader, matching, batch approve / send | Done, tested on demo pages; real directories OFF |
| Follow-up: no reply after rfq_followup_days -> no_response + reminder draft needing approval | Done, tested |
| Delivery: confirmed qty, promised date, current ETA per line; late / at-risk alerts with a suggestion | Done, tested |
| Partial receipts; actual lead time blended into lead mean / sd; supply after stockout not counted | Done, tested |
| FastAPI API (33 paths) + API.md + test page | Done, tested with TestClient and a real uvicorn run |
| 65 automated tests; original database hash unchanged after the demo | Passing |

### Assumptions made in v3 (confirm or correct)
1. The website sends `X-User` / `X-Role` after its own login; the API trusts them. Roles and their ranks are in `workflow.ROLE_RANK`.
2. An RFQ prepared through the API is created by the agent, so the requesting buyer may approve it. A buyer who EDITS
   the text becomes a maker and cannot approve it.
3. A quote typed in by a person is saved as confirmed (typing it is the check). Quotes read automatically from an email still need a person to confirm them.
4. `mailto` and WhatsApp links count as "sent" when the link is handed over. The agent cannot see if the person pressed Send.
5. Quote validity: `valid_until`, or 30 days (`quote_max_age_days`) when the supplier gave none. A quote without a lead time
   uses the history lead time, else the supplier master. A new supplier's lead-time spread = 25% of its lead time (`new_supplier_lead_sd_fraction`).
6. Actual lead times count like one history observation each (`actual_lead_weight` 1.0), only for the chosen supplier.
   They are recorded only for POs sent through the tracking path (the demo seed is excluded).
7. Business clock: `today` = the data date (2026-06-30) unless `AGENT_TODAY` is set. Audit timestamps are always real.
   Stock movements always carry the real time (the ledger refuses backdated movements). The business receipt date is kept in `ext_receipt_dates`.
8. Purchase-request lines not yet in a PO always count as cover (no ETA), so reruns do not duplicate requests.
9. A PO whose ETA is after the stockout no longer counts as cover. For a material whose cover is shorter than the lead time,
   the next run raises a new alert (that is what the brief asked for). The delivery alert suggests a faster supplier or expediting.
   Ordering the same quantity again from the same slow supplier rarely helps, so the buyer decides.
10. Companies from directories are NOT registered suppliers (the suppliers master is sealed). They get RFQs and their quotes
    are compared, but a PO needs the data team to add the company to the suppliers master first.
11. Directory matching is broad (category words such as كيماويات / خامات / عبوات). The approver reviews the list before the batch approval.
12. `rfq_followup_days` 5, `expedite_window_days` 7, `sourcing_rfq_weeks` 4, `sourcing_needed_days` 21: invented, in policy.json.

### Before real use (v3)
- Choose the RFQ send mode: `mailto` (safest: the buyer's own mail client / WhatsApp, no stored password) or `smtp`
  (needs the company mailbox and `recipient_allowlist`; `"*"` allows any approved recipient).
- Read the terms of use of yellowpages.com.eg (it refused automated access on 2026-11-29) and alfehris.com before switching
  either on in directories.json. Until then, copy the lists into a CSV and import it.
- Automatic WhatsApp sending needs the WhatsApp Business API (Meta account, approved message templates). Not built.
- Load real supplier contacts (`POST /suppliers/{id}/contacts` or suppliers_contacts.json).
