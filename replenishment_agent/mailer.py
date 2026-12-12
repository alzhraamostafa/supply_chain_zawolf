"""Outgoing email / webhooks and incoming email.

mode "dry_run" (default): every message is written to outbox/ as an .eml file and logged in ext_outbox.
                          Nothing leaves the machine.
mode "live":              email goes out over SMTP, replies are read over IMAP, webhooks are posted.
Set it in messaging.json ("mode") or with the environment variable AGENT_SEND_MODE=live.
Passwords and tokens come ONLY from environment variables, never from files in the project.

v4: the kill switch (sender.sending_enabled) also stops live PO emails, alerts and webhooks (they go to outbox/).
    Purchase-order emails obey test_recipient_override and recipient_allowlist like RFQs.
    Reading the mailbox (IMAP) no longer needs mode live: set imap.enabled true (or AGENT_IMAP_ENABLED=1).
    Messages are read with PEEK (they stay unread for the people who use the mailbox) from the last
    imap.lookback_days days, and each one is handled once (by its Message-ID).
"""
from __future__ import annotations
import email, email.policy, imaplib, json, os, re, smtplib, ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr, parsedate_to_datetime

from db import now_utc, tx

HERE = os.path.dirname(os.path.abspath(__file__))


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80]


class Mailer:
    def __init__(self, cfg: dict, base_dir: str = HERE):
        self.cfg = cfg
        self.mode = os.environ.get("AGENT_SEND_MODE", cfg.get("mode", "dry_run"))
        self.outbox = os.path.join(base_dir, cfg.get("outbox_dir", "outbox"))
        self.inbox = os.path.join(base_dir, cfg.get("inbox_dir", "inbox"))
        self.from_addr = cfg.get("from_address") or "procurement@example.invalid"

    @property
    def live(self) -> bool:
        """Real sending of PO emails / alerts / webhooks: mode live AND the kill switch is off."""
        import sender
        return self.mode == "live" and sender.sending_enabled(self.cfg)

    @property
    def reads_imap(self) -> bool:
        i = self.cfg.get("imap", {})
        return bool(i.get("host")) and (self.mode == "live" or i.get("enabled") is True or
                                        os.environ.get("AGENT_IMAP_ENABLED", "").lower() in ("1", "true", "yes"))

    # ------------------------------------------------------------------ outgoing
    def _log(self, con, kind, ref, channel, recipient, subject, body, status, path=None, error=None):
        with tx(con):
            cur = con.execute("INSERT INTO ext_outbox(kind,ref,channel,recipient,subject,body,status,file_path,error,"
                              "created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (kind, ref, channel, recipient, subject, body, status, path, error, now_utc()))
        return cur.lastrowid

    def write_eml(self, msg: EmailMessage, ref: str) -> str:
        os.makedirs(self.outbox, exist_ok=True)
        path = os.path.join(self.outbox, f"{now_utc()[:19].replace(':', '')}_{_safe(ref)}.eml")
        with open(path, "wb") as f:
            f.write(msg.as_bytes(policy=email.policy.SMTP))
        return path

    def send_email(self, con, kind, ref, to, subject, body) -> str:
        """Returns the status written to ext_outbox: dry_run | sent | failed.
        Purchase orders: test_recipient_override redirects them; without it the address must be on the allowlist."""
        import sender
        if kind == "purchase_order" and self.live:
            over = sender.test_override(self.cfg)
            if over:
                subject, to = f"[TEST - real recipient {to or 'none'}] {subject}", over
            elif to and not sender._allowed(to, self.cfg.get("recipient_allowlist", [])):
                self._log(con, kind, ref, "email", to, subject, body, "failed",
                          error=f"refused: {to} is not on recipient_allowlist; nothing was sent")
                return "failed"
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.from_addr, to or "undisclosed", subject
        msg["Message-ID"] = make_msgid(domain="replenishment-agent")
        msg.set_content(body)
        path = self.write_eml(msg, ref)
        if not self.live or not to:
            self._log(con, kind, ref, "email", to, subject, body, "dry_run", path)
            return "dry_run"
        s = self.cfg.get("smtp", {})
        try:
            conn, use_ssl = sender._smtp_open(s, getattr(self, "smtp_factory", None))
            with conn as smtp:
                if not use_ssl and s.get("starttls", True):
                    sender._starttls(smtp)
                if s.get("user"):
                    smtp.login(s["user"], os.environ.get(s.get("password_env", "AGENT_SMTP_PASSWORD"), ""))
                smtp.send_message(msg)
        except Exception as e:                          # keep the record, report the failure (never the password)
            self._log(con, kind, ref, "email", to, subject, body, "failed", path, sender.scrub(str(e), self.cfg))
            return "failed"
        self._log(con, kind, ref, "email", to, subject, body, "sent", path)
        return "sent"

    def save_manual(self, con, kind, ref, where, subject, body) -> str:
        """For suppliers who only accept a website form or a phone call: the text is prepared for a person."""
        os.makedirs(self.outbox, exist_ok=True)
        path = os.path.join(self.outbox, f"{now_utc()[:19].replace(':', '')}_{_safe(ref)}_MANUAL.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"SUBMIT MANUALLY AT: {where or '(no form URL configured)'}\nSUBJECT: {subject}\n\n{body}\n")
        self._log(con, kind, ref, "manual", where, subject, body, "manual", path)
        return path

    log = _log

    def simulate(self, con, kind, ref, channel, to, subject, body) -> str:
        """Never transmits, whatever the mode: written to outbox/ and logged as dry_run."""
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.from_addr, to or "undisclosed", subject
        msg.set_content(body)
        path = self.write_eml(msg, ref)
        self._log(con, kind, ref, channel, to, subject, body, "dry_run", path)
        return path

    def log_link(self, con, kind, ref, channel, to, subject, body, link) -> None:
        """mailto / wa.me link handed to a person: nothing was transmitted by the agent."""
        self._log(con, kind, ref, f"{channel}_link", to, subject, body, "manual", error=None, path=link[:500])

    def post_webhook(self, con, kind, ref, url, payload: dict) -> str:
        body = json.dumps(payload, ensure_ascii=False)
        if not self.live or not url:
            self._log(con, kind, ref, "webhook", "(webhook)", kind, body, "dry_run")
            return "dry_run"
        import requests
        try:
            requests.post(url, json=payload, timeout=15).raise_for_status()
        except Exception as e:
            self._log(con, kind, ref, "webhook", "(webhook)", kind, body, "failed", error=str(e))
            return "failed"
        self._log(con, kind, ref, "webhook", "(webhook)", kind, body, "sent")
        return "sent"

    # ------------------------------------------------------------------ incoming
    @staticmethod
    def _text_of(msg) -> str:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain" and not part.get_filename():
                    return part.get_content()
            for part in msg.walk():                      # html only: strip the tags
                if part.get_content_type() == "text/html":
                    from bs4 import BeautifulSoup
                    return BeautifulSoup(part.get_content(), "html.parser").get_text("\n")
            return ""
        return msg.get_content()

    def _parse(self, raw: bytes, key: str) -> dict:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        try:
            when = parsedate_to_datetime(msg["Date"]).strftime("%Y-%m-%dT%H:%M:%SZ") if msg["Date"] else now_utc()
        except Exception:
            when = now_utc()
        try:
            text = self._text_of(msg)
        except Exception:                               # broken encoding: keep what can be read
            text = raw.decode("utf-8", "replace")
        report = msg.get_content_type() == "multipart/report" or any(
            p.get_content_type() in ("message/delivery-status", "message/rfc822") for p in msg.walk())
        if report:                                      # bounce: keep the returned headers (they hold our Message-ID)
            for p in msg.walk():
                if p.get_content_type() in ("message/delivery-status", "message/rfc822", "text/rfc822-headers"):
                    try:
                        payload = p.get_payload()
                        text += "\n" + "\n".join(str(x) for x in (payload if isinstance(payload, list) else [payload]))
                    except Exception:
                        pass
        return dict(key=(msg["Message-ID"] or key).strip(), subject=str(msg["Subject"] or ""),
                    sender=str(msg["From"] or ""), sender_address=parseaddr(str(msg["From"] or ""))[1].lower(),
                    date=when, text=text, in_reply_to=str(msg["In-Reply-To"] or "").strip(),
                    references=str(msg["References"] or "").strip(),
                    auto_submitted=str(msg["Auto-Submitted"] or "").strip().lower(),
                    auto_reply=bool(msg["X-Autoreply"] or msg["X-Autorespond"] or
                                    str(msg["Precedence"] or "").lower() in ("auto_reply", "bulk", "junk")),
                    content_type=msg.get_content_type(), report=report)

    def fetch(self, imap_factory=None, seen=None) -> list[dict]:
        """IMAP (when reading is on): messages of the last imap.lookback_days days, read with PEEK so they stay
        unread for people. Otherwise: every .eml file dropped in inbox/ (demo and tests)."""
        out = []
        if self.reads_imap:
            import sender
            i = self.cfg["imap"]
            box = (imap_factory or getattr(self, "imap_factory", None) or sender._imap_default)(i)
            box.login(i["user"], os.environ.get(i.get("password_env", "AGENT_IMAP_PASSWORD"), ""))
            box.select(i.get("folder", "INBOX"), readonly=True)
            since = (datetime.now(timezone.utc) - timedelta(days=int(i.get("lookback_days", 14)))).strftime("%d-%b-%Y")
            _, ids = box.search(None, "SINCE", since)
            for num in (ids[0] or b"").split():
                if seen is not None:                      # headers first: skip messages already handled
                    _, head = box.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                    h = next((d[1] for d in head if isinstance(d, tuple)), b"") or b""
                    mid = email.message_from_bytes(h, policy=email.policy.default)["Message-ID"]
                    if mid and seen(str(mid).strip()):
                        continue
                _, data = box.fetch(num, "(BODY.PEEK[])")
                raw = next((d[1] for d in data if isinstance(d, tuple)), None)
                if raw:
                    out.append(self._parse(raw, f"imap:{num.decode()}"))
            box.logout()
            return out
        if os.path.isdir(self.inbox):
            for name in sorted(os.listdir(self.inbox)):
                if name.lower().endswith(".eml"):
                    with open(os.path.join(self.inbox, name), "rb") as f:
                        out.append(self._parse(f.read(), f"file:{name}"))
        return out
