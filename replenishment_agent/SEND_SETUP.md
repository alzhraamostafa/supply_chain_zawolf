# Setting up real email sending (Windows, cmd)

This guide takes you from "nothing leaves the computer" to "the agent emails approved RFQs from the procurement mailbox
and reads the replies". Each stage is safe on its own. **Stop at any stage that fails** and fix it before going on.

The rules do not change at any stage. A person approves every RFQ (not the one who wrote or edited it). The agent
sends only what was approved, once, to a **verified** address. Passwords live only in environment variables.

> **Not tested against a real mail server yet.** Everything below was tested with a fake SMTP server and a fake
> mailbox (`tests/test_sending.py`, `run_demo.py`). Stage 3 is the first real test.

---

## Stage 0: questions for IT (before anything else)

Send these to IT and wait for the answers:

1. **Which mail provider?** Microsoft 365, Google Workspace, or our own server?
2. **Which mailbox sends RFQs?** For example `procurement@ourcompany.com`. Can replies go to the same mailbox?
3. **SMTP settings:** host, port (usually **587** with STARTTLS, or **465** with SSL), and the user name.
4. **Is password login (SMTP AUTH) allowed for that mailbox?**
   - **Microsoft 365:** an admin must enable "Authenticated SMTP" for this mailbox. It is often disabled. Otherwise
     you will see error `5.7.139` or `SmtpClientAuthentication is disabled`.
   - **Google Workspace:** use an **App Password**: turn on 2-step verification for the mailbox, then create an app
     password. The normal password is refused with error `5.7.9` or `534`.
5. **IMAP for reading replies:** host (port 993), and is IMAP enabled for the mailbox?
6. **SPF, DKIM and DMARC for our domain:** are they set up, and do they include the SMTP server we will use?
   Without them, supplier mail servers put our emails in spam or reject them.
7. **Sending limits** of the provider (emails per day). Our own limits must be lower.

## Stage 1: settings file (no passwords in it)

Open `messaging.json` and fill in these fields. Leave everything else as it is.

```json
"send_mode": "simulated",
"from_address": "procurement@ourcompany.com",
"reply_to": "procurement@ourcompany.com",
"recipient_allowlist": [],
"test_recipient_override": "",
"send_enabled": true,
"send_limit_per_hour": 10,
"send_limit_per_day": 50,
"send_pause_seconds": 5,
"smtp": {"host": "smtp.office365.com", "port": 587, "user": "procurement@ourcompany.com",
         "password_env": "AGENT_SMTP_PASSWORD", "starttls": true, "ssl": false},
"imap": {"host": "outlook.office365.com", "port": 993, "user": "procurement@ourcompany.com",
         "password_env": "AGENT_IMAP_PASSWORD", "folder": "INBOX", "enabled": true, "lookback_days": 14},
"company_profile": {"name": "Our Company", "contact_person": "Sara (Procurement)",
                    "email": "procurement@ourcompany.com", "phone": "+20 ...", "city": "Cairo"}
```

Typical hosts: Microsoft 365 uses `smtp.office365.com:587` and `outlook.office365.com:993`. Google uses
`smtp.gmail.com:587` (or 465 with `"ssl": true`) and `imap.gmail.com:993`.

## Stage 2: open cmd and check the connection (nothing is sent)

```bat
cd "C:\Users\moham\OneDrive - Mansoura University - Main\Desktop\zawolf\replenishment_agent"
set PYTHONIOENCODING=utf-8
set PY=C:\Users\moham\.venvs\replenishment_agent\Scripts\python.exe
copy /Y smart_supply_chain_simulation_v5_recovered_review1.db work.db

set AGENT_SMTP_PASSWORD=the-mailbox-password-or-app-password
set AGENT_IMAP_PASSWORD=the-mailbox-password-or-app-password

%PY% agent.py --db work.db mail-check
%PY% agent.py --db work.db send-status
```

`set` lasts only while this cmd window is open, so the password is never stored in a file. Type it again in each new
window. Do not put it in `messaging.json`, a `.bat` file, or a chat.

`mail-check` logs in to SMTP and IMAP and **sends nothing**. Good output:

```
SMTP  OK     (step: done) logged in to smtp.office365.com:587 as procurement@ourcompany.com; nothing was sent
IMAP  OK     (step: done) logged in to outlook.office365.com, folder INBOX has 214 messages
```

`send-status` prints every switch, plus **WARNINGS** for combinations that would surprise you. Read them.

### Troubleshooting `mail-check`

| Message contains | Meaning | Fix |
|---|---|---|
| `wrong host name (DNS cannot find it)` | Typo in `host` | Check the host name with IT |
| `cannot reach the server ... wrong port ... firewall` | Port blocked, or wrong port | 587 + `starttls: true`, or 465 + `ssl: true`. Ask IT whether the network blocks outgoing SMTP |
| `TLS problem` | Port and TLS setting don't match | 587 → `"starttls": true, "ssl": false`. 465 → `"ssl": true` |
| `login refused` + `Microsoft 365` | Authenticated SMTP is off for the mailbox | IT enables it (or moves to OAuth, not built yet) |
| `login refused` + `Google: use an App Password` | Normal password used | Create an App Password |
| `login refused` (other) | Wrong user or password, or the password variable isn't set in this window | `set AGENT_SMTP_PASSWORD=...` again |
| `environment variable AGENT_SMTP_PASSWORD is not set` | New cmd window | `set` it again |
| `IMAP refused` | IMAP disabled, or wrong password | IT enables IMAP for the mailbox |

## Stage 3: first real email, to YOUR OWN mailbox

The test override sends every RFQ to you instead of the supplier. The real supplier address appears in the
subject: `[TEST - real recipient sales@supplier.com] RFQ-3-00001 - Request for quotation / طلب عرض سعر`.

```bat
set AGENT_RFQ_SEND_MODE=smtp
set AGENT_TEST_RECIPIENT=your.name@ourcompany.com

%PY% agent.py --db work.db contact-add --supplier SUP-EG-04 --channel email --address sales@supplier.com --lang ar --by omar_manager
%PY% agent.py --db work.db seed
%PY% agent.py --db work.db run
%PY% agent.py --db work.db rfq-create --pr 1
%PY% agent.py --db work.db rfq-list
%PY% agent.py --db work.db rfq-show --rfq 1
%PY% agent.py --db work.db rfq-approve --rfq 1 --by omar_manager
%PY% agent.py --db work.db rfq-send --rfq 1 --by sara_buyer
```

An RFQ goes by email only if the supplier has an email contact when the RFQ is created, so `contact-add` comes
first. Use the RFQ that `rfq-list` shows for SUP-EG-04 (channel `email`) in place of `1`. The other RFQs have no email
yet (channel `manual`); they are prepared as text for a person.

Why `set AGENT_RFQ_SEND_MODE=smtp` and not just the file? The database environment is called `replenishment_demo`,
which is a sandbox. In a sandbox, real sending must be switched on **explicitly for this session**. You can also set
`"allow_send_in_sandbox": true` in the file, but the environment variable is safer because it disappears when the
window closes.

Check in your mailbox:
- The subject has the RFQ number.
- The supplier's language comes first and the other language below it. Arabic displays right to left.
- Pressing **Reply** goes to the procurement mailbox (Reply-To).
- It isn't in spam. If it is, ask IT about SPF and DKIM (Stage 0, question 6).

Then **reply to it** from your mailbox with a price line, for example:
`Carbomer_Ultrez_20 | EGP 88 per kg | MOQ 100 kg | 6 days | valid 2026-08-30`

```bat
%PY% agent.py --db work.db inbox
%PY% agent.py --db work.db quote-show --quote 1
%PY% agent.py --db work.db quote-confirm --quote 1 --by sara_buyer
%PY% agent.py --db work.db replies-unmatched
```

`inbox` reads the mailbox (messages stay **unread** for people), matches your reply to RFQ 1 by its Message-ID, and
creates a **draft** quote. It is never used for a purchase order until a person confirms it.

The supplier-reply check accepts your own address here, because the RFQ really went to you.

## Stage 4: one real supplier

1. Phone the supplier and confirm their email address. Record it as **verified**, as a person:
   ```bat
   %PY% agent.py --db work.db contact-add --supplier SUP-EG-04 --channel email --address sales@supplier.com --lang ar --by omar_manager
   ```
   A directory company (CO-...) is verified with `company-verify --id CO-00012 --by omar_manager`.
2. Allow that address in `messaging.json`: `"recipient_allowlist": ["sales@supplier.com"]` or the whole domain
   `"@supplier.com"`.
3. Turn the test override off: `set AGENT_TEST_RECIPIENT=` (empty), and keep `"test_recipient_override": ""`.
4. Create, approve, send:
   ```bat
   %PY% agent.py --db work.db rfq-approve --rfq 2 --by omar_manager
   %PY% agent.py --db work.db rfq-send --rfq 2 --by sara_buyer
   ```
5. Check the **Sent** folder of the procurement mailbox. Next day, run `inbox`.

An unverified address, or one not on the allowlist, is refused and **nothing is sent**. The RFQ stays approved.

## Stage 5: a batch

```bat
%PY% agent.py --db work.db rfq-approve-batch --rfq 3 4 5 6 --by omar_manager
%PY% agent.py --db work.db rfq-send-batch --rfq 3 4 5 6 --by sara_buyer
```

Each RFQ is reported as `SENT`, `MANUAL_PENDING` (web form, prepared for a person), `REFUSED` (a rule; nothing left)
or `FAILED` (mail server; nothing marked sent). One failure doesn't stop the others. The agent waits
`send_pause_seconds` between emails and stops at `send_limit_per_hour` / `send_limit_per_day`.

## Every day

```bat
%PY% agent.py --db work.db inbox                 (or: watch, which also does alerts and follow-ups)
%PY% agent.py --db work.db replies-unmatched     (emails the agent could not match: a person decides)
%PY% agent.py --db work.db rfq-followups         (no reply after rfq_followup_days -> reminder DRAFT for approval)
```

| What you see | What to do |
|---|---|
| `[ALERT CRITICAL] Delivery FAILED: RFQ-...` | The address bounced. Phone the supplier, record the right address (`contact-add`), then `rfq-redo --rfq N --recipient new@... --by NAME`. That creates a **new** RFQ that someone else approves. Nothing is re-sent automatically |
| RFQ status `replied_needs_review` | The reply was read, but something is unclear (missing items, unit doubt, read by AI). Open `quote-show`, fix it with `quote-add-line` if needed, then `quote-confirm` |
| `REFUSED ... a send started ... did not finish` | The program stopped while sending. Look in the **Sent** folder. Sent → `rfq-mark-sent --rfq N --by NAME`. Not sent → `rfq-send-reset --rfq N --by NAME` and send again |
| Out-of-office replies | Logged and ignored. The RFQ keeps waiting |

## Emergency stop

```bat
set AGENT_SEND_ENABLED=0
```

Or set `"send_enabled": false` in `messaging.json`. Every real send (RFQs, purchase orders, alerts) stops at once and
is refused or written to `outbox/` only. Reading replies continues.

## Supplier websites and WhatsApp

- **Business directories** (Yellow Pages, Al Fehris, ...): never automated. Use `rfq-show` to copy the text, submit it
  yourself, then `rfq-mark-sent`.
- **A supplier's own contact form:** optional helper, off by default. A person turns it on for that supplier:
  `form-prefill-enable --company SUP-EG-07 --by omar_manager`. Then `form-prefill --rfq N --by sara_buyer` writes a
  fill sheet in `outbox/` with each field and a Copy button. It reads `robots.txt` first and **never presses Submit**.
  A CAPTCHA is left to the person.
- **WhatsApp:** always a `wa.me` link that a person opens and sends. No WhatsApp automation.
