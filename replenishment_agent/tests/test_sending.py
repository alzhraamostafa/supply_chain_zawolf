"""v4: real sending (mocked SMTP), reading replies (mocked mailbox), form helper, documents (RAG).
NO network: every mail server and web page here is a fake object."""
import email, email.policy, io, json, os, smtplib, sys, zipfile
from email.message import EmailMessage

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import formfill, ops, quotes, rag, replies, rfq as rq, sender as snd, workflow as wf
from mailer import Mailer
from notify import Notifier
from sender import RFQSender, SendFailed, SendRefused
from test_agent import MANAGER, BUYER, SOURCE_DB, v3  # noqa: F401  (fixture)

PASSWORD = "S3cr3t-Pw!77"
SUP = "SUP-EG-04"
ADDR = "rfq@sup4.invalid"


class FakeSMTP:
    """Stands in for smtplib.SMTP. Records every message; can be told to fail at a step."""
    sent, logins, fail = [], [], {}

    def __init__(self, host, port):
        if "connect" in FakeSMTP.fail:
            raise FakeSMTP.fail["connect"]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def noop(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, pw):
        FakeSMTP.logins.append(user)
        if "login" in FakeSMTP.fail:
            raise FakeSMTP.fail["login"]

    def send_message(self, m):
        if "send" in FakeSMTP.fail:
            raise FakeSMTP.fail["send"]
        FakeSMTP.sent.append(m)


@pytest.fixture()
def smtp(v3, monkeypatch):
    FakeSMTP.sent, FakeSMTP.logins, FakeSMTP.fail = [], [], {}
    monkeypatch.setenv("AGENT_SMTP_PASSWORD", PASSWORD)
    for k in ("AGENT_RFQ_SEND_MODE", "AGENT_SEND_ENABLED", "AGENT_TEST_RECIPIENT"):
        monkeypatch.delenv(k, raising=False)
    cfg = dict(v3.v3["msg"], send_mode="smtp", from_address="procurement@factory.invalid",
               reply_to="rfq-replies@factory.invalid", recipient_allowlist=["@sup4.invalid", "@sup2.invalid"],
               allow_send_in_sandbox=True, send_pause_seconds=0, send_limit_per_hour=10, send_limit_per_day=50,
               smtp=dict(host="smtp.factory.invalid", port=587, user="procurement@factory.invalid",
                         password_env="AGENT_SMTP_PASSWORD", starttls=True))
    v3.cfg.messaging = cfg

    def make(**over):
        c = dict(cfg, **over)
        return RFQSender(c, Mailer(c), smtp_factory=FakeSMTP, contacts=v3.cfg.contacts,
                         environment=v3.cfg.environment, sleep=lambda s: v3.slept.append(s))
    v3.slept = []
    v3.make = make
    v3.rid = next(i for i in v3.v3["ids"] if wf.get_rfq(v3.con, i)["supplier_id"] == SUP)
    return v3


def threadsafe(ag):
    """The API runs requests on worker threads (as with the real server)."""
    from db import connect
    ag.con.close()
    ag.con = connect(ag.cfg.db_path, check_same_thread=False)
    return ag


def verify(ag, supplier=SUP, address=ADDR, lang="ar"):
    rq.add_contact(ag.con, ag.env_id, supplier, "email", address, lang, MANAGER)


def approve_email(ag, rid, address):
    """Point an RFQ at an email address (a person's edit) and have it approved by someone else."""
    rq.edit_rfq(ag.con, rid, BUYER, dict(channel="email", recipient=address))
    rq.approve_rfq(ag.con, rid, MANAGER)


def outbox_rfq(ag, status="sent"):
    return ag.con.execute("SELECT COUNT(*) FROM ext_outbox WHERE kind='rfq' AND status=?", (status,)).fetchone()[0]


# ==================================================================== Part 1: sending
def test_unverified_contact_is_refused_then_verified_contact_gets_one_bilingual_email(smtp):
    ag = smtp
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    with pytest.raises(SendRefused, match="VERIFIED"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    r = wf.get_rfq(ag.con, ag.rid)
    assert FakeSMTP.sent == [] and r["status"] == "approved" and r["send_started_at_utc"] is None
    verify(ag)
    out = rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert out["mode"] == "smtp" and len(FakeSMTP.sent) == 1
    m = FakeSMTP.sent[0]
    r = wf.get_rfq(ag.con, ag.rid)
    assert r["status"] == "sent" and r["message_id"] == m["Message-ID"] and r["send_started_at_utc"] is None
    assert m["Subject"] == f"{r['rfq_number']} - Request for quotation / طلب عرض سعر"
    assert m["Reply-To"] == "rfq-replies@factory.invalid" and m["To"] == ADDR
    # Arabic first (supplier language), English below; survives encode -> wire -> decode
    back = email.message_from_bytes(m.as_bytes(policy=email.policy.SMTP), policy=email.policy.default)
    plain = back.get_body(("plain",)).get_content()
    assert plain.index(r["body_ar"][:30]) < plain.index(r["body_en"][:30])
    assert back["Subject"] == m["Subject"]
    assert 'dir="rtl"' in back.get_body(("html",)).get_content()
    with pytest.raises(wf.WorkflowError):                       # never twice
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert len(FakeSMTP.sent) == 1


def check_allowlist_refuses(ag):
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    with pytest.raises(SendRefused, match="allowlist"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make(recipient_allowlist=["@other.invalid"]))
    assert FakeSMTP.sent == [] and wf.get_rfq(ag.con, ag.rid)["status"] == "approved"


def test_address_not_on_allowlist_is_refused(smtp):
    check_allowlist_refuses(smtp)


def test_override_redirects_and_shows_the_real_supplier(smtp):
    ag = smtp
    rq.approve_rfq(ag.con, ag.rid, MANAGER)                     # unverified is fine: nothing reaches the supplier
    rq.send_rfq(ag.con, ag.rid, BUYER, ag.make(test_recipient_override="me@factory.invalid"))
    m = FakeSMTP.sent[0]
    assert m["To"] == "me@factory.invalid" and ADDR in m["Subject"] and m["Subject"].startswith("[TEST")


def check_kill_switch_blocks(ag, monkeypatch):
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    with pytest.raises(SendRefused, match="kill switch"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make(send_enabled=False))
    monkeypatch.setenv("AGENT_SEND_ENABLED", "0")
    with pytest.raises(SendRefused, match="kill switch"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert FakeSMTP.sent == [] and wf.get_rfq(ag.con, ag.rid)["status"] == "approved"


def test_kill_switch_blocks_every_real_send(smtp, monkeypatch):
    check_kill_switch_blocks(smtp, monkeypatch)


def test_sandbox_needs_the_mode_set_explicitly(smtp, monkeypatch):
    ag = smtp
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    with pytest.raises(SendRefused, match="sandbox"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make(allow_send_in_sandbox=False))
    monkeypatch.setenv("AGENT_RFQ_SEND_MODE", "smtp")
    rq.send_rfq(ag.con, ag.rid, BUYER, ag.make(allow_send_in_sandbox=False))
    assert len(FakeSMTP.sent) == 1


def test_hourly_and_daily_limits(smtp):
    ag = smtp
    verify(ag)
    other = next(i for i in ag.v3["ids"] if i != ag.rid)
    sup2 = wf.get_rfq(ag.con, other)["supplier_id"]
    verify(ag, sup2, "sales@sup2.invalid")
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    approve_email(ag, other, "sales@sup2.invalid")
    rq.send_rfq(ag.con, ag.rid, BUYER, ag.make(send_limit_per_hour=1))
    with pytest.raises(SendRefused, match="per_hour"):
        rq.send_rfq(ag.con, other, BUYER, ag.make(send_limit_per_hour=1))
    with pytest.raises(SendRefused, match="per_day"):
        rq.send_rfq(ag.con, other, BUYER, ag.make(send_limit_per_day=1))
    assert len(FakeSMTP.sent) == 1 and wf.get_rfq(ag.con, other)["status"] == "approved"


def test_smtp_failure_leaves_rfq_approved_and_a_retry_works(smtp):
    ag = smtp
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    FakeSMTP.fail = {"login": smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials")}
    with pytest.raises(SendFailed, match="login"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    r = wf.get_rfq(ag.con, ag.rid)
    assert r["status"] == "approved" and r["sent_at_utc"] is None and r["send_started_at_utc"] is None
    assert outbox_rfq(ag, "failed") == 1 and FakeSMTP.sent == []
    FakeSMTP.fail = {}
    rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert wf.get_rfq(ag.con, ag.rid)["status"] == "sent" and len(FakeSMTP.sent) == 1


def test_crash_after_the_email_left_blocks_a_second_email(smtp, monkeypatch):
    ag = smtp
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    real = wf.rfq_mark_sent
    monkeypatch.setattr(wf, "rfq_mark_sent", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("power cut")))
    with pytest.raises(RuntimeError):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    monkeypatch.setattr(wf, "rfq_mark_sent", real)
    with pytest.raises(wf.WorkflowError, match="Sent folder"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert len(FakeSMTP.sent) == 1                               # the supplier got ONE email
    rq.mark_sent(ag.con, ag.rid, BUYER, "found it in the Sent folder")   # a person checked
    r = wf.get_rfq(ag.con, ag.rid)
    assert r["status"] == "sent" and r["message_id"] == FakeSMTP.sent[0]["Message-ID"]


def test_broken_connection_while_sending_blocks_until_a_person_checks(smtp):
    ag = smtp
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    FakeSMTP.fail = {"send": smtplib.SMTPServerDisconnected("connection lost")}
    with pytest.raises(SendFailed, match="may or may not"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    FakeSMTP.fail = {}
    with pytest.raises(wf.WorkflowError, match="Sent folder"):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    with pytest.raises(wf.NotAllowed):
        wf.rfq_send_reset(ag.con, ag.rid, ag.cfg.agent_actor, "agent may not")
    wf.rfq_send_reset(ag.con, ag.rid, BUYER, "not in the Sent folder")
    rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert len(FakeSMTP.sent) == 1


def test_password_never_appears_in_errors_logs_or_database(smtp, tmp_path):
    ag = smtp
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    FakeSMTP.fail = {"login": smtplib.SMTPAuthenticationError(535, f"bad password {PASSWORD}".encode())}
    with pytest.raises(SendFailed) as e:
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.make())
    assert PASSWORD not in str(e.value)
    chk = snd.check_connections(ag.cfg.messaging, smtp_factory=FakeSMTP)
    assert chk["smtp"]["ok"] is False and PASSWORD not in json.dumps(chk)
    dump = "\n".join(ag.con.iterdump())
    assert PASSWORD not in dump
    for root, _, files in os.walk(tmp_path):
        for f in files:
            if not f.endswith(".db"):
                assert PASSWORD.encode() not in open(os.path.join(root, f), "rb").read()


def test_batch_reports_each_rfq_continues_after_failure_and_pauses(smtp):
    ag = smtp
    verify(ag)
    ids = ag.v3["ids"]
    assert len(ids) >= 3
    a, b, c = ag.rid, *[i for i in ids if i != ag.rid][:2]
    rq.approve_rfq(ag.con, a, MANAGER)
    sb = wf.get_rfq(ag.con, b)["supplier_id"]
    verify(ag, sb, "sales@sup2.invalid")
    approve_email(ag, b, "sales@sup2.invalid")
    # c stays pending approval -> refused
    res = rq.send_batch(ag.con, [c, a, b], BUYER, ag.make(send_pause_seconds=3))
    assert [r["status"] for r in res] == ["refused", "sent", "sent"]
    assert ag.slept == [3] and len(FakeSMTP.sent) == 2
    # a mail-server failure is "failed", and the batch goes on
    d = next(i for i in ids if i not in (a, b, c)) if len(ids) > 3 else None
    FakeSMTP.fail = {"connect": ConnectionRefusedError("refused")}
    res = rq.send_batch(ag.con, [x for x in (c, d) if x], BUYER, ag.make())
    assert res[0]["status"] == "refused"


def test_api_send_batch_and_status(smtp):
    from fastapi.testclient import TestClient
    import api
    ag = threadsafe(smtp)
    verify(ag)
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    cl = TestClient(api.create_app(ag, sender_factory=lambda a: ag.make()))
    h = {"X-User": BUYER, "X-Role": "buyer"}
    st = cl.get("/mail/status").json()
    assert st["rfq_send_mode"] == "smtp" and "real_emails_last_hour" in st
    r = cl.post("/rfq/send-batch", json={"rfq_ids": [ag.rid]}, headers=h).json()
    assert r["results"][0]["status"] == "sent"
    agent_h = {"X-User": ag.cfg.agent_actor, "X-Role": "buyer"}
    assert cl.post(f"/rfq/{ag.rid}/send", headers=agent_h).status_code in (403, 409)


def test_send_status_warns_about_surprising_combinations(smtp):
    st = snd.send_status(dict(smtp.cfg.messaging, mode="dry_run", recipient_allowlist=["*"], send_enabled=False),
                         smtp.con, "replenishment_demo")
    text = " | ".join(st["warnings"])
    assert "mailer mode is dry_run" in text and "kill switch" in text and "'*'" in text and "not read" in text


def test_mail_check_logs_in_without_sending(smtp, monkeypatch):
    class FakeIMAP:
        def __init__(self, i): pass
        def login(self, u, p): pass
        def select(self, f, readonly=False): return "OK", [b"12"]
        def logout(self): pass
    cfg = dict(smtp.cfg.messaging, imap=dict(host="imap.factory.invalid", user="u", password_env="AGENT_SMTP_PASSWORD"))
    res = snd.check_connections(cfg, smtp_factory=FakeSMTP, imap_factory=FakeIMAP)
    assert res["smtp"]["ok"] and res["imap"]["ok"] and "12 messages" in res["imap"]["detail"]
    assert FakeSMTP.sent == []
    FakeSMTP.fail = {"login": smtplib.SMTPAuthenticationError(535, b"5.7.139 SmtpClientAuthentication is disabled")}
    res = snd.check_connections(cfg, smtp_factory=FakeSMTP, imap_factory=FakeIMAP)
    assert not res["smtp"]["ok"] and res["smtp"]["step"] == "login" and "Microsoft 365" in res["smtp"]["detail"]


def test_purchase_order_email_obeys_allowlist_override_and_kill_switch(smtp, monkeypatch):
    ag = smtp
    cfg = dict(ag.cfg.messaging, mode="live", recipient_allowlist=[])
    m = Mailer(cfg)
    m.smtp_factory = FakeSMTP
    assert m.send_email(ag.con, "purchase_order", "PO-X", "orders@sup4.invalid", "PO", "text") == "failed"
    assert FakeSMTP.sent == []
    m2 = Mailer(dict(cfg, test_recipient_override="me@factory.invalid"))
    m2.smtp_factory = FakeSMTP
    assert m2.send_email(ag.con, "purchase_order", "PO-X", "orders@sup4.invalid", "PO", "text") == "sent"
    assert FakeSMTP.sent[-1]["To"] == "me@factory.invalid"
    monkeypatch.setenv("AGENT_SEND_ENABLED", "0")
    assert m2.send_email(ag.con, "purchase_order", "PO-X", "orders@sup4.invalid", "PO", "text") == "dry_run"
    assert len(FakeSMTP.sent) == 1


# ---- mutation checks: remove a rule, the test above must fail
def test_mutation_removing_the_allowlist_check_is_caught(smtp, monkeypatch):
    monkeypatch.setattr(snd, "_allowed", lambda *a: True)
    with pytest.raises(BaseException):
        check_allowlist_refuses(smtp)


def test_mutation_removing_the_kill_switch_is_caught(smtp, monkeypatch):
    monkeypatch.setattr(snd, "sending_enabled", lambda cfg: True)
    with pytest.raises(BaseException):
        check_kill_switch_blocks(smtp, monkeypatch)


# ==================================================================== Part 2: replies
def eml(ag, name, sender, subject, body, in_reply_to=None, **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, "procurement@factory.invalid", subject
    m["Message-ID"] = f"<{name}@supplier.invalid>"
    if in_reply_to:
        m["In-Reply-To"] = m["References"] = in_reply_to
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    os.makedirs(ag.cfg.messaging["inbox_dir"], exist_ok=True)
    with open(os.path.join(ag.cfg.messaging["inbox_dir"], f"{name}.eml"), "wb") as f:
        f.write(bytes(m))


def poll(ag):
    mailer = Mailer(ag.cfg.messaging)
    return ops.poll_inbox(ag, mailer, Notifier(ag.con, mailer, ag.cfg.messaging, echo=lambda *a: None))


def sent_simulated(ag):
    """Approved and sent (simulated): the Message-ID is stored like a real send."""
    rq.approve_rfq(ag.con, ag.rid, MANAGER)
    rq.send_rfq(ag.con, ag.rid, BUYER, ag.v3["sender"])
    return wf.get_rfq(ag.con, ag.rid)


def priced(ag, rid, per="kg"):
    return "\n".join(f"{l['material']} | EGP {80 + i} per {per if l['unit'] == 'g' else 'piece'} | MOQ 100 | 6 days"
                     for i, l in enumerate(quotes.rfq_lines(ag.con, rid)))


def test_reply_matched_by_in_reply_to_makes_a_draft_quote_that_needs_a_person(v3):
    ag = v3
    ag.rid = next(i for i in ag.v3["ids"] if wf.get_rfq(ag.con, i)["supplier_id"] == SUP)
    r = sent_simulated(ag)
    assert r["message_id"]
    eml(ag, "r1", ADDR, "Our offer", priced(ag, ag.rid), in_reply_to=r["message_id"])   # no RFQ number anywhere
    log = poll(ag)
    assert "draft quote" in log[0]
    q = ag.con.execute("SELECT * FROM ext_quotes WHERE rfq_id=?", (ag.rid,)).fetchone()
    assert q["status"] == "extracted" and q["confidence"] == "high"
    assert wf.get_rfq(ag.con, ag.rid)["status"] == "quote_received"
    row = ag.con.execute("SELECT matched_by FROM ext_inbox_messages").fetchone()
    assert row[0] == "in_reply_to"
    pr = r["purchase_request_id"]
    assert quotes.offers(ag.con, pr) == []                       # a draft quote can never feed a PO
    with pytest.raises(quotes.QuoteError):
        quotes.decide(ag.con, q["quote_id"], ag.cfg.agent_actor)
    quotes.decide(ag.con, q["quote_id"], BUYER)
    assert quotes.offers(ag.con, pr)
    assert ag.con.execute("SELECT COUNT(*) FROM ext_notifications WHERE kind='quote'").fetchone()[0] == 1
    assert poll(ag) == []                                         # each email is handled once


def test_reply_matched_by_subject_and_unit_problem_needs_review(v3):
    ag = v3
    ag.rid = next(i for i in ag.v3["ids"] if wf.get_rfq(ag.con, i)["supplier_id"] == SUP)
    r = sent_simulated(ag)
    eml(ag, "r2", ADDR, f"RE: {r['rfq_number']} - Request for quotation", priced(ag, ag.rid, per="piece"))
    log = poll(ag)
    assert "CHECK" in log[0]
    q = ag.con.execute("SELECT * FROM ext_quotes WHERE rfq_id=?", (ag.rid,)).fetchone()
    assert q["confidence"] == "low" and "per piece" in q["review_flags"]
    assert wf.get_rfq(ag.con, ag.rid)["status"] == "replied_needs_review"
    assert ag.con.execute("SELECT matched_by FROM ext_inbox_messages").fetchone()[0] == "subject"
    quotes.decide(ag.con, q["quote_id"], BUYER)                  # a person checked it
    assert wf.get_rfq(ag.con, ag.rid)["status"] == "quote_received"


def test_unmatched_and_unknown_sender_go_to_a_person_never_guessed(v3):
    ag = v3
    ag.rid = next(i for i in ag.v3["ids"] if wf.get_rfq(ag.con, i)["supplier_id"] == SUP)
    r = sent_simulated(ag)
    eml(ag, "u1", ADDR, "prices", "Carbomer EGP 90 per kg")                          # no number, no header
    eml(ag, "u2", "stranger@evil.invalid", f"Re: {r['rfq_number']}", priced(ag, ag.rid))
    eml(ag, "u3", "other@gmail.com", f"Re: {r['rfq_number']}", "body text")          # free mail != supplier
    poll(ag)
    todo = replies.unmatched(ag.con, ag.env_id)
    assert len(todo) == 3 and wf.get_rfq(ag.con, ag.rid)["status"] == "sent"
    assert ag.con.execute("SELECT COUNT(*) FROM ext_quotes").fetchone()[0] == 0
    u1 = next(t for t in todo if t["subject"] == "prices")
    with pytest.raises(wf.NotAllowed):
        replies.assign(ag.con, u1["inbox_id"], ag.rid, ag.cfg.agent_actor, ag.cfg.agent_actor)
    res = replies.assign(ag.con, u1["inbox_id"], ag.rid, BUYER, ag.cfg.agent_actor)
    assert res["quote_id"] and len(replies.unmatched(ag.con, ag.env_id)) == 2
    replies.dismiss(ag.con, todo[1]["inbox_id"], BUYER, "spam")
    assert len(replies.unmatched(ag.con, ag.env_id)) == 1


def test_auto_reply_is_ignored(v3):
    ag = v3
    ag.rid = next(i for i in ag.v3["ids"] if wf.get_rfq(ag.con, i)["supplier_id"] == SUP)
    r = sent_simulated(ag)
    eml(ag, "a1", ADDR, f"Automatic reply: {r['rfq_number']}", "I am out of office", in_reply_to=r["message_id"],
        Auto_Submitted="auto-replied")
    assert "auto-reply" in poll(ag)[0]
    assert wf.get_rfq(ag.con, ag.rid)["status"] == "sent"
    assert ag.con.execute("SELECT COUNT(*) FROM ext_quotes").fetchone()[0] == 0


def test_bounce_marks_bounced_alerts_never_resends_and_redo_needs_new_approval(v3):
    ag = v3
    ag.rid = next(i for i in ag.v3["ids"] if wf.get_rfq(ag.con, i)["supplier_id"] == SUP)
    r = sent_simulated(ag)
    sent_before = outbox_rfq(ag, "dry_run")
    eml(ag, "b1", "MAILER-DAEMON@mx.supplier.invalid", "Undelivered Mail Returned to Sender",
        f"550 5.1.1 <{ADDR}>: Recipient address rejected: User unknown\n\n--- original message ---\n"
        f"Message-ID: {r['message_id']}\nSubject: {r['rfq_number']} - Request for quotation")
    assert "BOUNCED" in poll(ag)[0]
    r = wf.get_rfq(ag.con, ag.rid)
    assert r["status"] == "bounced" and "550" in r["bounce_reason"]
    assert ag.con.execute("SELECT severity FROM ext_notifications WHERE kind='rfq'").fetchone()[0] == "critical"
    assert ag.con.execute("SELECT COUNT(*) FROM ext_quotes").fetchone()[0] == 0     # a bounce is not a quote
    with pytest.raises(wf.WorkflowError):
        rq.send_rfq(ag.con, ag.rid, BUYER, ag.v3["sender"])
    assert outbox_rfq(ag, "dry_run") == sent_before
    new = rq.redo(ag.con, ag.rid, BUYER, recipient="sales@sup4.invalid", today=ag.today)
    assert wf.get_rfq(ag.con, new)["status"] == "pending_approval"
    assert wf.get_rfq(ag.con, ag.rid)["status"] == "cancelled"
    with pytest.raises(wf.NotAllowed):                         # the person who redid it cannot approve it
        rq.approve_rfq(ag.con, new, BUYER)


def test_imap_reads_with_peek_and_skips_handled_messages(v3):
    ag = v3
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = ADDR, "hello", "<x1@s.invalid>"
    m.set_content("text")
    raw = bytes(m)

    class FakeIMAP:
        fetched = []
        def __init__(self, i): pass
        def login(self, u, p): pass
        def select(self, f, readonly=False): self.ro = readonly; return "OK", [b"1"]
        def search(self, *a): return "OK", [b"1"]
        def fetch(self, n, what):
            FakeIMAP.fetched.append(what)
            return "OK", [(b"1", raw)]
        def logout(self): pass
    cfg = dict(ag.cfg.messaging, imap=dict(host="imap.invalid", user="u", enabled=True))
    mail = Mailer(cfg)
    got = mail.fetch(imap_factory=FakeIMAP)
    assert got[0]["key"] == "<x1@s.invalid>" and all("PEEK" in w for w in FakeIMAP.fetched)
    assert mail.fetch(imap_factory=FakeIMAP, seen=lambda k: True) == []


# ==================================================================== Part 3: supplier website forms
FORM = """<html><body><form action="/send" method="post">
<label for="n">Your name</label><input id="n" name="fullname">
<label for="e">Email</label><input id="e" name="mail" type="email">
<input name="company" placeholder="Company">
<label for="m">Message</label><textarea id="m" name="msg"></textarea>
<div class="g-recaptcha"></div><button type="submit">Send</button></form></body></html>"""


def test_form_helper_is_off_by_default_refuses_directories_and_never_submits(v3, tmp_path):
    ag = v3
    rid = ag.v3["ids"][0]
    rq.edit_rfq(ag.con, rid, BUYER, dict(channel="web_form", recipient="https://supplier.invalid/contact"))
    rq.approve_rfq(ag.con, rid, MANAGER)
    calls = []

    def fetch(url):
        calls.append(url)
        return (200, "User-agent: *\nAllow: /\n") if url.endswith("robots.txt") else (200, FORM)
    with pytest.raises(wf.NotAllowed, match="OFF"):
        formfill.prepare(ag.con, rid, BUYER, str(tmp_path), {}, fetch)
    sup = wf.get_rfq(ag.con, rid)["supplier_id"]
    formfill.enable(ag.con, ag.env_id, sup, MANAGER)
    res = formfill.prepare(ag.con, rid, BUYER, str(tmp_path), dict(name="Zawolf Cosmetics", email="buy@f.invalid"),
                           fetch)
    what = {f["name"]: f["what"] for f in res["fields"]}
    assert what == {"fullname": "name", "mail": "email", "company": "company", "msg": "message"}
    assert res["captcha"] and "NOT submitted" in res["note"] and os.path.exists(res["path"])
    assert all(not u.endswith("/send") for u in calls)          # only GETs of the page and robots.txt
    assert wf.get_rfq(ag.con, rid)["status"] == "approved"      # a person submits, then marks sent
    # robots.txt says no -> stop
    with pytest.raises(wf.NotAllowed, match="robots"):
        formfill.prepare(ag.con, rid, BUYER, str(tmp_path), {},
                         lambda u: (200, "User-agent: *\nDisallow: /\n") if u.endswith("robots.txt") else (200, FORM))
    # business directories are never automated
    rid2 = ag.v3["ids"][1]
    rq.edit_rfq(ag.con, rid2, BUYER, dict(channel="web_form", recipient="https://www.yellowpages.com.eg/en/quote"))
    rq.approve_rfq(ag.con, rid2, MANAGER)
    formfill.enable(ag.con, ag.env_id, wf.get_rfq(ag.con, rid2)["supplier_id"], MANAGER)
    with pytest.raises(wf.NotAllowed, match="directory"):
        formfill.prepare(ag.con, rid2, BUYER, str(tmp_path), {}, fetch)


# ==================================================================== documents (RAG)
def _pdf(text):
    """A one-page PDF with real text (built by hand, no library)."""
    stream = f"BT /F1 12 Tf 50 750 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)


def _docx(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", '<w:document xmlns:w="w"><w:body><w:p><w:r><w:t>' + text +
                   "</w:t></w:r></w:p></w:body></w:document>")
    return buf.getvalue()


def _xlsx(rows):
    from openpyxl import Workbook
    wb, buf = Workbook(), io.BytesIO()
    for r in rows:
        wb.active.append(r)
    wb.save(buf)
    return buf.getvalue()


def test_documents_of_every_type_are_read_searched_and_answered_with_guardrail(v3, tmp_path):
    ag = v3
    add = lambda name, data, **k: rag.add_file(ag.con, ag.env_id, name, BUYER, data=data, store_dir=str(tmp_path), **k)
    with pytest.raises(wf.NotAllowed):
        rag.add_file(ag.con, ag.env_id, "x.txt", ag.cfg.agent_actor, data=b"hello world text")
    d1 = add("glycerin_quote.pdf", _pdf("Glycerin BP 99.5 price EGP 55 per kg, MOQ 200 kg, lead time 7 days"),
             kind="quote", supplier_id=SUP)
    d2 = add("spec.docx", _docx("Carbomer viscosity 40000 to 60000 mPa.s at 0.5 percent"), kind="spec")
    d3 = add("prices.xlsx", _xlsx([["material", "price"], ["Cetyl alcohol", 120]]), kind="price_list")
    d4 = add("ملاحظات.txt", "سعر الجلسرين ٥٥ جنيه للكيلو\n".encode("utf-8"))
    d5 = add("photo.jpg", b"\xff\xd8\xff\xe0 not really a photo")
    assert [d["status"] for d in (d1, d2, d3, d4, d5)] == ["indexed"] * 4 + ["no_text"]
    assert add("glycerin_quote.pdf", _pdf("Glycerin BP 99.5 price EGP 55 per kg, MOQ 200 kg, lead time 7 days"))[
        "note"].startswith("this exact file")
    with pytest.raises(wf.InvalidInput):
        add("virus.exe", b"MZ....")
    assert rag.search(ag.con, ag.env_id, "glycerin price")[0]["document_id"] == d1["document_id"]
    assert rag.search(ag.con, ag.env_id, "الجلسرين")[0]["document_id"] == d4["document_id"]   # Arabic, article stripped
    assert rag.search(ag.con, ag.env_id, "carbomer viscosity")[0]["document_id"] == d2["document_id"]
    # no AI: passages, no generated text
    res = rag.ask(ag.con, ag.env_id, "What is the glycerin MOQ?", llm=None)
    assert res["method"].startswith("search only") and "200 kg" in res["answer"]
    ref = rag.search(ag.con, ag.env_id, "glycerin MOQ")[0]["ref"]
    good = rag.ask(ag.con, ag.env_id, "What is the glycerin MOQ?", llm=lambda p: f"The MOQ is 200 kg [{ref}].")
    assert good["method"].startswith("ai") and good["refused"] is None
    bad = rag.ask(ag.con, ag.env_id, "What is the glycerin MOQ?", llm=lambda p: f"The MOQ is 250 kg [{ref}].")
    assert bad["method"].endswith("refused)") and "250" in bad["refused"]
    fake = rag.ask(ag.con, ag.env_id, "glycerin MOQ?", llm=lambda p: "The MOQ is 200 kg [D99#1].")
    assert "D99#1" in fake["refused"]


def test_a_quote_document_becomes_a_draft_quote_only(v3, tmp_path):
    ag = v3
    rid = next(i for i in ag.v3["ids"] if wf.get_rfq(ag.con, i)["supplier_id"] == SUP)
    text = priced(ag, rid).replace("|", " | ")
    d = rag.add_file(ag.con, ag.env_id, "offer.txt", BUYER, data=text.encode(), kind="quote", rfq_id=rid,
                     store_dir=str(tmp_path))
    with pytest.raises(wf.WorkflowError):                        # RFQ not sent yet
        rag.quote_from_document(ag.con, d["document_id"], rid, ag.cfg.agent_actor)
    rq.approve_rfq(ag.con, rid, MANAGER)
    rq.send_rfq(ag.con, rid, BUYER, ag.v3["sender"])
    q = rag.quote_from_document(ag.con, d["document_id"], rid, ag.cfg.agent_actor)
    assert q["lines"] == q["of"] and q["status"].startswith("draft")
    row = ag.con.execute("SELECT status, document_id FROM ext_quotes WHERE quote_id=?", (q["quote_id"],)).fetchone()
    assert row[0] == "extracted" and row[1] == d["document_id"]


def test_api_document_upload_and_ask(v3):
    from fastapi.testclient import TestClient
    import api
    cl = TestClient(api.create_app(threadsafe(v3)))
    h = {"X-User": BUYER, "X-Role": "buyer"}
    r = cl.post("/documents", headers=h, files={"file": ("list.csv", "material,price\nGlycerin,55\n".encode(), "text/csv")},
                data={"kind": "price_list"})
    assert r.status_code == 200 and r.json()["status"] == "indexed"
    assert cl.get("/documents").json()[0]["file_name"] == "list.csv"
    assert cl.get("/documents/search", params={"q": "glycerin"}).json()[0]["file_name"] == "list.csv"
    a = cl.post("/documents/ask", headers=h, json={"question": "glycerin price"}).json()
    assert "Glycerin" in a["answer"]
    assert cl.post("/documents", headers={"X-User": v3.cfg.agent_actor, "X-Role": "buyer"},
                   files={"file": ("a.txt", b"hello there text", "text/plain")}).status_code == 403


def test_product_name_with_percent_is_allowed_but_a_percentage_offer_is_not():
    import drafter
    keep = "\nThis request for quotation does not commit us to a purchase."
    assert drafter.check_rfq_text("Please quote SLES 70% Surfactant, 500 kg." + keep, "en", ["SLES 70% Surfactant"]) == []
    assert drafter.check_rfq_text("Please quote SLES 70% Surfactant; we pay 30% in advance." + keep, "en",
                                  ["SLES 70% Surfactant"])
