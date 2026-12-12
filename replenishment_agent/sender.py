"""How an APPROVED RFQ leaves the system. Only rfq.send_rfq calls deliver(), after workflow.rfq_send_gate passed.

send_mode (messaging.json "send_mode", or env AGENT_RFQ_SEND_MODE), default "simulated":
  simulated  nothing leaves: the email is written to outbox/ and logged in ext_outbox (status dry_run)
  mailto     nothing leaves either: a mailto: link (email) or wa.me link (WhatsApp) is returned and the person
             clicks it and presses Send in their own mail client / WhatsApp. No credentials are stored.
  smtp       the company SMTP server sends it (password only from the environment variable named in messaging.json).

Every real (smtp) send passes ALL of these checks first, in this order; any failure = nothing is sent:
  1. kill switch      messaging.json "send_enabled": false, or env AGENT_SEND_ENABLED=0, stops every real send
  2. sandbox          in an environment whose name contains demo / sandbox / test, smtp only when the mode is set
                      EXPLICITLY: env AGENT_RFQ_SEND_MODE=smtp for this session, or "allow_send_in_sandbox": true
  3. settings         smtp.host, from_address, and the password environment variable when a user is set
  4. recipient        test_recipient_override (env AGENT_TEST_RECIPIENT) sends every RFQ to that address instead,
                      with the real supplier shown in the subject. Without it: the address must be on
                      recipient_allowlist ("*" = any) AND be a VERIFIED contact (a person vouched for it:
                      contact-add, company verified_by, or "verified_by" in suppliers_contacts.json)
  5. limits           send_limit_per_hour / send_limit_per_day (real emails in ext_outbox)
Then: the RFQ is marked "send started" (committed) BEFORE the email leaves. If the program dies after the email
left, the gate refuses a second send until a person checks the Sent folder (rfq-mark-sent or rfq-send-reset).

The email: ONE message with the supplier's language first and the other language below it, a plain-text part and
an HTML part (Arabic right-to-left), Subject "RFQ-3-00001 - Request for quotation / طلب عرض سعر", Reply-To the
procurement mailbox, and a Message-ID that is stored so replies are matched by In-Reply-To / References.
Attachments: only if "attachments_enabled": true (default off). WhatsApp: always a wa.me link a person sends.
Web-form suppliers: the text is prepared for a person to paste into the form; they then call mark-sent.
"""
from __future__ import annotations
import html, imaplib, os, re, smtplib, socket, ssl, time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import quote

import workflow as wf
from workflow import InvalidInput, NotAllowed, WorkflowError

MODES = ("simulated", "mailto", "smtp")
SANDBOX_WORDS = ("demo", "sandbox", "test")
OFF = ("0", "false", "no", "off")


class SendRefused(NotAllowed):
    """A safety rule refused the send. Nothing left; the RFQ stays approved."""


class SendFailed(WorkflowError):
    """The mail server failed. Nothing was delivered; the RFQ stays approved (unless the outcome is unknown)."""


# ------------------------------------------------------------------ settings helpers (also used by mailer / ops / api)
def sending_enabled(cfg: dict) -> bool:
    """The kill switch. False if the file OR the environment says off."""
    env = os.environ.get("AGENT_SEND_ENABLED")
    if env is not None and env.strip().lower() in OFF:
        return False
    return cfg.get("send_enabled", True) is not False


def rfq_mode(cfg: dict) -> tuple[str, str]:
    """(mode, where it was set: 'env' or 'file')."""
    if os.environ.get("AGENT_RFQ_SEND_MODE"):
        return os.environ["AGENT_RFQ_SEND_MODE"], "env"
    return cfg.get("send_mode", "simulated"), "file"


def test_override(cfg: dict) -> str | None:
    return os.environ.get("AGENT_TEST_RECIPIENT") or cfg.get("test_recipient_override") or None


def is_sandbox(env_name: str | None) -> bool:
    return any(w in (env_name or "").lower() for w in SANDBOX_WORDS)


def _allowed(address: str, allowlist: list[str]) -> bool:
    a = (address or "").strip().lower()
    for item in allowlist or []:
        item = item.strip().lower()
        if item == "*" or (item and (a == item or (item.startswith("@") and a.endswith(item)))):
            return True
    return False


def scrub(text: str, cfg: dict) -> str:
    """Remove any password / token the settings point to from a text (errors, logs)."""
    out = str(text)
    for part in ("smtp", "imap"):
        name = (cfg.get(part) or {}).get("password_env")
        pw = os.environ.get(name) if name else None
        if pw:
            out = out.replace(pw, "***")
    return out


def real_sends(con, since_iso: str) -> int:
    return con.execute("SELECT COUNT(*) FROM ext_outbox WHERE channel='email' AND status='sent' "
                       "AND kind IN ('rfq','purchase_order') AND created_at_utc >= ?", (since_iso,)).fetchone()[0]


def _ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S")


def verified_contact(con, r, json_contacts: dict | None) -> str | None:
    """Who vouched for the RFQ's recipient address, or None (unverified)."""
    to = (r["recipient"] or "").strip().lower()
    row = con.execute("SELECT verified_by FROM ext_supplier_contacts WHERE environment_id=? AND supplier_id=? AND "
                      "active=1 AND lower(address)=?", (r["environment_id"], r["supplier_id"], to)).fetchone()
    if row:
        return row[0]
    row = con.execute("SELECT verified_by FROM ext_companies WHERE company_id=? AND lower(COALESCE(email,''))=? "
                      "AND verified_by IS NOT NULL AND status='active'", (r["supplier_id"], to)).fetchone()
    if row:
        return row[0]
    c = (json_contacts or {}).get(r["supplier_id"]) or {}
    if c.get("verified_by") and (c.get("email") or "").strip().lower() == to:
        return c["verified_by"]
    return None


def mailto_link(to, subject, body) -> str:
    return f"mailto:{quote(to or '', safe='@,')}?subject={quote(subject)}&body={quote(body)}"


def whatsapp_link(number, body) -> str:
    digits = re.sub(r"\D", "", number or "")
    if not digits:
        raise InvalidInput("WhatsApp number missing or not a number")
    return f"https://wa.me/{digits}?text={quote(body)}"


# ------------------------------------------------------------------ the email itself
SUBJECT = {"replenishment": "Request for quotation / طلب عرض سعر", "sourcing": "Request for quotation / طلب عرض سعر",
           "reminder": "Reminder: request for quotation / تذكير: طلب عرض سعر"}
HEADING = {"en": "English", "ar": "العربية"}


def rfq_texts(r) -> list[tuple[str, str]]:
    """[(lang, body)] supplier's language first, then the other one (if there is a text for it)."""
    first = r["language"]
    out = []
    for lang in (first, "ar" if first == "en" else "en"):
        body = r[f"body_{lang}"] if f"body_{lang}" in r.keys() else None
        if lang == first and not body:
            body = r["body"]
        if body:
            out.append((lang, body))
    return out


def compose(r, from_addr: str, to: str, reply_to: str | None, message_id: str, subject_prefix: str = "",
            attachments: list | None = None) -> EmailMessage:
    texts = rfq_texts(r)
    sep = "\n\n" + "─" * 40 + "\n"
    plain = sep.join((f"[{HEADING[l]}]\n" if i else "") + b for i, (l, b) in enumerate(texts))
    parts = "".join(f'<div lang="{l}" dir="{"rtl" if l == "ar" else "ltr"}" style="white-space:pre-wrap;'
                    f'font-family:Arial,Tahoma,sans-serif;font-size:14px;margin:0 0 24px 0;'
                    f'text-align:{"right" if l == "ar" else "left"}">{html.escape(b)}</div>'
                    + ('<hr style="border:0;border-top:1px solid #ccc">' if i < len(texts) - 1 else "")
                    for i, (l, b) in enumerate(texts))
    msg = EmailMessage()
    msg["From"], msg["To"] = from_addr, to
    msg["Subject"] = f"{subject_prefix}{r['rfq_number']} - {SUBJECT.get(r['purpose'], SUBJECT['replenishment'])}"
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Message-ID"] = message_id
    msg["Date"] = formatdate(localtime=False)
    msg["X-RFQ-Number"] = r["rfq_number"]
    msg["Content-Language"] = ", ".join(l for l, _ in texts)
    msg.set_content(plain, charset="utf-8")
    msg.add_alternative(f"<!DOCTYPE html><html><body>{parts}</body></html>", subtype="html", charset="utf-8")
    for name, data, mime in attachments or []:
        main, sub = (mime or "application/octet-stream").split("/", 1)
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return msg


def new_message_id(rfq_number: str, from_addr: str) -> str:
    domain = from_addr.split("@")[-1] if "@" in (from_addr or "") else "replenishment-agent"
    return make_msgid(idstring=re.sub(r"[^A-Za-z0-9-]", "", rfq_number), domain=domain)


# ------------------------------------------------------------------ SMTP / IMAP connections
def _smtp_open(s: dict, factory=None):
    host, port = s["host"], int(s.get("port", 587))
    use_ssl = bool(s.get("ssl")) or port == 465
    if factory:
        conn = factory(host, port)
    elif use_ssl:
        conn = smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
    else:
        conn = smtplib.SMTP(host, port, timeout=30)
    return conn, use_ssl


def _starttls(conn):
    try:
        conn.starttls(context=ssl.create_default_context())
    except TypeError:                                 # test doubles without the context argument
        conn.starttls()


def _password(part: dict, default_env: str) -> tuple[str, str | None]:
    name = part.get("password_env", default_env)
    return name, os.environ.get(name)


def hint(e: Exception, cfg: dict) -> str:
    """Plain-language reason for a connection error (the password is never included)."""
    t = scrub(f"{type(e).__name__}: {e}", cfg)
    low = t.lower()
    if isinstance(e, socket.gaierror) or "getaddrinfo" in low or "name or service not known" in low:
        return f"wrong host name (DNS cannot find it): {t}"
    if isinstance(e, (ConnectionRefusedError, socket.timeout, TimeoutError)) or "timed out" in low or "refused" in low:
        return (f"cannot reach the server: wrong port, or the network / firewall / provider blocks it "
                f"(try 587 with starttls, or 465 with ssl): {t}")
    if isinstance(e, ssl.SSLError) or "ssl" in low or "tls" in low or "wrong version number" in low:
        return f"TLS problem: port 587 needs starttls=true, port 465 needs ssl=true: {t}"
    if isinstance(e, smtplib.SMTPAuthenticationError) or "auth" in low or "login" in low or "credentials" in low:
        extra = ""
        if "smtpclientauthentication" in low or "5.7.139" in low or "basic authentication is disabled" in low:
            extra = " Microsoft 365: an admin must enable 'Authenticated SMTP' for this mailbox (or use OAuth)."
        elif "application-specific password" in low or "5.7.9" in low or "534" in low:
            extra = " Google: use an App Password (2-step verification on), not the normal password."
        return f"login refused: wrong user / password, or the provider blocks password login.{extra} {t}"
    if isinstance(e, imaplib.IMAP4.error):
        return f"IMAP refused: {t}"
    return t


def check_connections(cfg: dict, smtp_factory=None, imap_factory=None) -> dict:
    """mail-check: log in to SMTP and IMAP WITHOUT sending anything to anyone."""
    out = {}
    s = cfg.get("smtp") or {}
    if not s.get("host"):
        out["smtp"] = dict(ok=False, step="settings", detail="smtp.host is empty in messaging.json")
    else:
        step = "connect"
        try:
            conn, use_ssl = _smtp_open(s, smtp_factory)
            with conn:
                conn.ehlo()
                if not use_ssl and s.get("starttls", True):
                    step = "starttls"
                    _starttls(conn)
                    conn.ehlo()
                if s.get("user"):
                    step = "login"
                    name, pw = _password(s, "AGENT_SMTP_PASSWORD")
                    if not pw:
                        raise smtplib.SMTPAuthenticationError(0, f"environment variable {name} is not set".encode())
                    conn.login(s["user"], pw)
                step = "noop"
                conn.noop()
            out["smtp"] = dict(ok=True, step="done", detail=f"logged in to {s['host']}:{s.get('port', 587)} "
                                                            f"as {s.get('user') or '(no login)'}; nothing was sent")
        except Exception as e:
            out["smtp"] = dict(ok=False, step=step, detail=hint(e, cfg))
    i = cfg.get("imap") or {}
    if not i.get("host"):
        out["imap"] = dict(ok=False, step="settings", detail="imap.host is empty in messaging.json (replies "
                                                             "cannot be read automatically)")
    else:
        step = "connect"
        try:
            box = (imap_factory or _imap_default)(i)
            step = "login"
            name, pw = _password(i, "AGENT_IMAP_PASSWORD")
            if not pw:
                raise imaplib.IMAP4.error(f"environment variable {name} is not set")
            box.login(i["user"], pw)
            step = "select"
            typ, data = box.select(i.get("folder", "INBOX"), readonly=True)
            if typ != "OK":
                raise imaplib.IMAP4.error(f"folder {i.get('folder', 'INBOX')} not found")
            box.logout()
            out["imap"] = dict(ok=True, step="done", detail=f"logged in to {i['host']}, folder "
                                                            f"{i.get('folder', 'INBOX')} has {data[0].decode()} messages")
        except Exception as e:
            out["imap"] = dict(ok=False, step=step, detail=hint(e, cfg))
    return out


def _imap_default(i: dict):
    return imaplib.IMAP4_SSL(i["host"], int(i.get("port", 993)), ssl_context=ssl.create_default_context())


def send_status(cfg: dict, con=None, env_name: str | None = None) -> dict:
    """send-status / GET /mail/status: every switch in one place, plus warnings for combinations that surprise."""
    mode, where = rfq_mode(cfg)
    mailer_mode = os.environ.get("AGENT_SEND_MODE", cfg.get("mode", "dry_run"))
    s, i = cfg.get("smtp") or {}, cfg.get("imap") or {}
    imap_on = bool(i.get("host")) and (mailer_mode == "live" or i.get("enabled") is True
                                       or os.environ.get("AGENT_IMAP_ENABLED", "").lower() in ("1", "true", "yes"))
    st = dict(rfq_send_mode=mode, rfq_send_mode_set_in=where, mailer_mode=mailer_mode,
              send_enabled=sending_enabled(cfg), test_recipient_override=test_override(cfg),
              recipient_allowlist=cfg.get("recipient_allowlist", []),
              send_limit_per_hour=int(cfg.get("send_limit_per_hour", 10)),
              send_limit_per_day=int(cfg.get("send_limit_per_day", 50)),
              send_pause_seconds=float(cfg.get("send_pause_seconds", 5)),
              from_address=cfg.get("from_address") or None, reply_to=cfg.get("reply_to") or cfg.get("from_address") or None,
              smtp_host=s.get("host") or None, smtp_port=s.get("port", 587), smtp_user=s.get("user") or None,
              smtp_password_set=bool(os.environ.get(s.get("password_env", "AGENT_SMTP_PASSWORD"))),
              imap_host=i.get("host") or None, imap_reading=imap_on,
              imap_password_set=bool(os.environ.get(i.get("password_env", "AGENT_IMAP_PASSWORD"))),
              attachments_enabled=bool(cfg.get("attachments_enabled", False)),
              environment=env_name, sandbox=is_sandbox(env_name))
    if con is not None:
        st["real_emails_last_hour"], st["real_emails_last_24h"] = real_sends(con, _ago(hours=1)), real_sends(con, _ago(days=1))
    w = []
    if mode not in MODES:
        w.append(f"send_mode {mode!r} is not one of {MODES}")
    if mode == "smtp":
        if not st["send_enabled"]:
            w.append("send_mode is smtp but the kill switch is ON (send_enabled false / AGENT_SEND_ENABLED=0): "
                     "every real send is refused")
        if mailer_mode != "live":
            w.append("RFQs go out by SMTP but mailer mode is dry_run: purchase-order emails and alerts are still "
                     "only written to outbox/")
        if not st["smtp_host"]:
            w.append("send_mode is smtp but smtp.host is empty: every send is refused")
        if st["smtp_user"] and not st["smtp_password_set"]:
            w.append(f"smtp.user is set but the password variable {s.get('password_env', 'AGENT_SMTP_PASSWORD')} "
                     "is not set in this window")
        if not st["from_address"]:
            w.append("from_address is empty: every send is refused")
        if not st["test_recipient_override"] and not st["recipient_allowlist"]:
            w.append("recipient_allowlist is empty and there is no test override: every send is refused")
        if "*" in st["recipient_allowlist"]:
            w.append("allowlist is '*': any VERIFIED address a person approved can receive email")
        if not imap_on:
            w.append("RFQs go out but the inbox is not read (imap.host empty or reading off): replies will not be "
                     "matched automatically")
        if st["sandbox"] and where != "env" and cfg.get("allow_send_in_sandbox") is not True:
            w.append(f"environment {env_name!r} is a sandbox: smtp is refused unless set for this session with "
                     "AGENT_RFQ_SEND_MODE=smtp")
    if st["test_recipient_override"]:
        w.append(f"TEST MODE: every RFQ goes to {st['test_recipient_override']}, not to the supplier")
    if mailer_mode == "live" and not st["send_enabled"]:
        w.append("mailer mode is live but the kill switch is ON: PO emails and alerts are written to outbox/ only")
    st["warnings"] = w
    return st


# ------------------------------------------------------------------ the sender
class RFQSender:
    def __init__(self, cfg: dict, mailer, smtp_factory=None, contacts: dict | None = None,
                 environment: str | None = None, sleep=time.sleep):
        self.cfg, self.mailer = cfg, mailer
        self.mode, self.mode_source = rfq_mode(cfg)
        if self.mode not in MODES:
            raise WorkflowError(f"send_mode must be one of {MODES}, not {self.mode!r}")
        self.allowlist = cfg.get("recipient_allowlist", [])
        self.override = test_override(cfg)
        self.smtp_factory = smtp_factory
        self.contacts = contacts
        self.environment = environment
        self.sleep = sleep
        self.pause_seconds = float(cfg.get("send_pause_seconds", 5))
        self.from_addr = cfg.get("from_address") or getattr(mailer, "from_addr", None) or "procurement@example.invalid"
        self.reply_to = cfg.get("reply_to") or cfg.get("from_address") or None

    # every check that must pass before a REAL email; raises SendRefused, sends nothing
    def precheck(self, con, r, to: str, attachments=None):
        if not sending_enabled(self.cfg):
            raise SendRefused("kill switch is ON (send_enabled false or AGENT_SEND_ENABLED=0): nothing is sent")
        env = self.environment or (con.execute("SELECT name FROM simulation_environments WHERE environment_id=?",
                                               (r["environment_id"],)).fetchone() or [None])[0]
        if is_sandbox(env) and self.mode_source != "env" and self.cfg.get("allow_send_in_sandbox") is not True:
            raise SendRefused(f"environment {env!r} is a sandbox/demo: real sending only when this session sets "
                              "AGENT_RFQ_SEND_MODE=smtp explicitly; nothing was sent")
        s = self.cfg.get("smtp") or {}
        if not s.get("host"):
            raise SendRefused("smtp mode but no smtp.host in messaging.json; nothing was sent")
        if not self.cfg.get("from_address"):
            raise SendRefused("from_address is empty in messaging.json; nothing was sent")
        if s.get("user"):
            name, pw = _password(s, "AGENT_SMTP_PASSWORD")
            if not pw:
                raise SendRefused(f"set the SMTP password in the environment variable {name}; nothing was sent")
        if attachments and not self.cfg.get("attachments_enabled", False):
            raise SendRefused("attachments are disabled (attachments_enabled false); nothing was sent")
        if not self.override:
            if not _allowed(to, self.allowlist):
                raise SendRefused(f"{r['rfq_number']}: {to} is not on recipient_allowlist in messaging.json; "
                                  "nothing was sent")
            if not verified_contact(con, r, self.contacts):
                raise SendRefused(f"{r['rfq_number']}: {to} is not a VERIFIED contact of {r['supplier_id']}. A person "
                                  "checks it and records it (contact-add --by NAME, or company-verify); nothing was sent")
        hour, day = int(self.cfg.get("send_limit_per_hour", 10)), int(self.cfg.get("send_limit_per_day", 50))
        if real_sends(con, _ago(hours=1)) >= hour:
            raise SendRefused(f"send_limit_per_hour ({hour}) reached; try later. Nothing was sent")
        if real_sends(con, _ago(days=1)) >= day:
            raise SendRefused(f"send_limit_per_day ({day}) reached; try tomorrow. Nothing was sent")

    def deliver(self, con, r, by=None, attachments=None) -> dict:
        """r = the ext_rfqs row that passed the gate. Returns dict(mode, status, to, message_id, link?, file?, note).
        status 'sent' = the RFQ may be marked sent now; 'manual_pending' = a person still has to submit it."""
        channel, to = r["channel"], r["recipient"]
        prefix = ""
        if self.override:
            prefix = f"[TEST - real recipient {to or 'none'}] "
            to = self.override
            if channel == "whatsapp" and "@" in to:
                channel = "email"                 # a test override is an email address
        ref = r["rfq_number"]
        msg_id = new_message_id(ref, self.from_addr)
        if self.mode == "simulated":
            msg = compose(r, self.from_addr, to or "undisclosed", self.reply_to, msg_id, prefix)
            path = self.mailer.write_eml(msg, ref)
            self.mailer.log(con, "rfq", ref, channel, to, str(msg["Subject"]), msg.get_body(("plain",)).get_content(),
                            "dry_run", path)
            return dict(mode="simulated", status="sent", to=to, file=path, message_id=msg_id,
                        note="SIMULATED: nothing left the system (written to outbox only)")
        if channel in ("web_form", "manual"):
            path = self.mailer.save_manual(con, "rfq", ref, to, r["subject"], r["body"])
            return dict(mode="manual", status="manual_pending", to=to, file=path,
                        note=f"submit the prepared text at {to or 'the supplier website'}, then call mark-sent")
        if not to:
            raise InvalidInput(f"{ref}: no {channel} address for {r['supplier_id']}; add a supplier contact first")
        if self.mode == "mailto" or channel == "whatsapp":      # WhatsApp: always a link the person opens and sends
            subject = f"{prefix}{ref} - {SUBJECT.get(r['purpose'], SUBJECT['replenishment'])}"
            body = "\n\n".join(b for _, b in rfq_texts(r)) if channel == "email" else r["body"]
            link = whatsapp_link(to, body) if channel == "whatsapp" else mailto_link(to, subject, body)
            self.mailer.log_link(con, "rfq", ref, channel, to, subject, body, link)
            return dict(mode="mailto", status="sent", to=to, link=link,
                        note="open the link and press Send in your own mail client / WhatsApp")
        # ---- smtp (email only; WhatsApp was handled above)
        self.precheck(con, r, to, attachments)
        msg = compose(r, self.from_addr, to, self.reply_to, msg_id, prefix, attachments)
        subject, plain = str(msg["Subject"]), msg.get_body(("plain",)).get_content()
        wf.rfq_send_started(con, r["rfq_id"], by or "unknown", msg_id)    # committed BEFORE the email leaves
        s = self.cfg["smtp"]
        stage = "connect"
        try:
            conn, use_ssl = _smtp_open(s, self.smtp_factory)
            with conn:
                if not use_ssl and s.get("starttls", True):
                    stage = "starttls"
                    _starttls(conn)
                if s.get("user"):
                    stage = "login"
                    conn.login(s["user"], _password(s, "AGENT_SMTP_PASSWORD")[1] or "")
                stage = "send"
                conn.send_message(msg)
                stage = "done"
        except Exception as e:
            err = scrub(f"{type(e).__name__}: {e}", self.cfg)
            unknown = stage == "send" and isinstance(e, (smtplib.SMTPServerDisconnected, socket.timeout,
                                                         TimeoutError, ConnectionError))
            self.mailer.log(con, "rfq", ref, "email", to, subject, plain, "failed", error=err[:500])
            if unknown:
                raise SendFailed(f"{ref}: the connection broke WHILE sending ({err}); the email may or may not have "
                                 "arrived. The RFQ is blocked: check the Sent folder, then rfq-mark-sent or "
                                 "rfq-send-reset")
            wf.rfq_send_failed(con, r["rfq_id"], by or "unknown", err)
            raise SendFailed(f"{ref}: SMTP send failed at {stage} ({hint(e, self.cfg)}); RFQ stays approved, "
                             "nothing marked sent")
        path = self.mailer.write_eml(msg, ref)
        self.mailer.log(con, "rfq", ref, "email", to, subject, plain, "sent", path)
        return dict(mode="smtp", status="sent", to=to, message_id=msg_id, file=path, note="sent by company SMTP")
