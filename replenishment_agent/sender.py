"""How an APPROVED RFQ leaves the system. Only rfq.send_rfq calls this, after workflow.rfq_send_gate passed.

send_mode (messaging.json "send_mode", or env AGENT_RFQ_SEND_MODE), default "simulated":
  simulated  nothing leaves: the message is written to outbox/ and logged in ext_outbox (status dry_run)
  mailto     nothing leaves either: a mailto: link (email) or wa.me link (WhatsApp) is returned and the person
             clicks it and presses Send in their own mail client / WhatsApp. No credentials are stored.
  smtp       the company SMTP server sends it. Password only from the environment variable in messaging.json.
             Refused unless the recipient is on recipient_allowlist (or test_recipient_override is set).
             "*" in the allowlist = any recipient a person approved (needed to write to many new companies).
             WhatsApp: no automatic sending. In mailto and smtp mode a wa.me link with the text comes back;
             the person opens it and presses Send (WhatsApp Business API would need Meta approval and templates).
test_recipient_override (messaging.json, or env AGENT_TEST_RECIPIENT): every RFQ goes to this address instead of
the supplier, with the real recipient shown in the subject. Tests and trials use it so no supplier is contacted.
Web-form suppliers: the text is prepared for a person to paste into the form; they then call mark-sent.
"""
from __future__ import annotations
import os, re, smtplib
from email.message import EmailMessage
from email.utils import make_msgid
from urllib.parse import quote

from workflow import InvalidInput, NotAllowed, WorkflowError

MODES = ("simulated", "mailto", "smtp")


class SendRefused(NotAllowed):
    pass


def _allowed(address: str, allowlist: list[str]) -> bool:
    a = (address or "").strip().lower()
    for item in allowlist or []:
        item = item.strip().lower()
        if item == "*" or (item and (a == item or (item.startswith("@") and a.endswith(item)))):
            return True
    return False


def mailto_link(to, subject, body) -> str:
    return f"mailto:{quote(to or '', safe='@,')}?subject={quote(subject)}&body={quote(body)}"


def whatsapp_link(number, body) -> str:
    digits = re.sub(r"\D", "", number or "")
    if not digits:
        raise InvalidInput("WhatsApp number missing or not a number")
    return f"https://wa.me/{digits}?text={quote(body)}"


class RFQSender:
    def __init__(self, cfg: dict, mailer, smtp_factory=None):
        self.cfg, self.mailer = cfg, mailer
        self.mode = os.environ.get("AGENT_RFQ_SEND_MODE") or cfg.get("send_mode", "simulated")
        if self.mode not in MODES:
            raise WorkflowError(f"send_mode must be one of {MODES}, not {self.mode!r}")
        self.allowlist = cfg.get("recipient_allowlist", [])
        self.override = os.environ.get("AGENT_TEST_RECIPIENT") or cfg.get("test_recipient_override") or None
        self.smtp_factory = smtp_factory or (lambda host, port: smtplib.SMTP(host, port, timeout=30))

    def deliver(self, con, r) -> dict:
        """r = the ext_rfqs row that passed the gate. Returns dict(mode, status, to, link?, file?, note).
        status 'sent' = the RFQ may be marked sent now; 'manual_pending' = a person still has to submit it."""
        channel, to, subject, body = r["channel"], r["recipient"], r["subject"], r["body"]
        if self.override:
            subject = f"[TEST - real recipient {to or 'none'}] {subject}"
            to = self.override
            if channel == "whatsapp" and "@" in to:
                channel = "email"                 # a test override is an email address
        ref = r["rfq_number"]
        if self.mode == "simulated":
            path = self.mailer.simulate(con, "rfq", ref, channel, to, subject, body)
            return dict(mode="simulated", status="sent", to=to, file=path,
                        note="SIMULATED: nothing left the system (written to outbox only)")
        if channel in ("web_form", "manual"):
            path = self.mailer.save_manual(con, "rfq", ref, to, subject, body)
            return dict(mode="manual", status="manual_pending", to=to, file=path,
                        note=f"submit the prepared text at {to or 'the supplier website'}, then call mark-sent")
        if not to:
            raise InvalidInput(f"{ref}: no {channel} address for {r['supplier_id']}; add a supplier contact first")
        if self.mode == "mailto" or channel == "whatsapp":      # WhatsApp: always a link the person opens and sends
            link = whatsapp_link(to, body) if channel == "whatsapp" else mailto_link(to, subject, body)
            self.mailer.log_link(con, "rfq", ref, channel, to, subject, body, link)
            return dict(mode="mailto", status="sent", to=to, link=link,
                        note="open the link and press Send in your own mail client / WhatsApp")
        # smtp (email only; WhatsApp was handled above)
        if not self.override and not _allowed(to, self.allowlist):
            raise SendRefused(f"{ref}: {to} is not on recipient_allowlist in messaging.json; nothing was sent")
        s = self.cfg.get("smtp", {})
        if not s.get("host"):
            raise SendRefused("smtp mode but no smtp.host in messaging.json; nothing was sent")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.mailer.from_addr, to, subject
        msg["Message-ID"] = make_msgid(domain="replenishment-agent")
        msg.set_content(body)
        try:
            with self.smtp_factory(s["host"], int(s.get("port", 587))) as smtp:
                if s.get("starttls", True):
                    smtp.starttls()
                if s.get("user"):
                    smtp.login(s["user"], os.environ.get(s.get("password_env", "AGENT_SMTP_PASSWORD"), ""))
                smtp.send_message(msg)
        except Exception as e:
            self.mailer.log(con, "rfq", ref, "email", to, subject, body, "failed", error=str(e))
            raise WorkflowError(f"{ref}: SMTP send failed ({e}); RFQ stays approved, nothing marked sent")
        self.mailer.log(con, "rfq", ref, "email", to, subject, body, "sent")
        return dict(mode="smtp", status="sent", to=to, note="sent by company SMTP")
