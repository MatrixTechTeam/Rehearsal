"""Email alert tests with a fake gateway and fake SMTP.

No real keys, email accounts or server: every secret here is synthetic
and SMTP is an in-memory fake. Run: python tests/test_email_alerts.py
"""
import io
import json
import logging
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import email_alerts as ea

RESULTS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    RESULTS.append(cond)
    assert cond, msg


def plain_body(message):
    part = message.get_body(preferencelist=("plain",))
    return part.get_content() if part else ""


def html_body(message):
    part = message.get_body(preferencelist=("html",))
    return part.get_content() if part else ""


BASE_ENV = {
    "APPROVAL_KEY": "test-approval-key-local",
    "APPROVAL_PAGE_URL": "http://127.0.0.1:5173/",
    "SMTP_HOST": "smtp.example.com",
    "SMTP_PORT": "587",
    "SMTP_USERNAME": "alerts@example.com",
    "SMTP_PASSWORD": "test-smtp-password-local",
    "SMTP_FROM": "alerts@example.com",
    "ALERT_EMAIL_TO": "human@example.com",
}


def config(**overrides):
    env = dict(BASE_ENV)
    env.update(overrides)
    return ea.Config.from_env(env)


def expect_config_error(env, name, msg):
    try:
        ea.Config.from_env(env)
    except ea.ConfigError as e:
        text = str(e)
        check(name in text, f"{msg}: names {name}")
        check("test-approval-key-local" not in text
              and "test-smtp-password-local" not in text,
              f"{msg}: no secret value in refusal")
        return
    check(False, f"{msg}: refused")


for name in BASE_ENV:
    env = dict(BASE_ENV)
    del env[name]
    expect_config_error(env, name, f"missing {name}")
expect_config_error(dict(BASE_ENV, SMTP_PORT="25"), "SMTP_PORT",
                    "port 25 refused")
expect_config_error(dict(BASE_ENV, SMTP_PORT="abc"), "SMTP_PORT",
                    "non-numeric port refused")
expect_config_error(dict(BASE_ENV, SMTP_FROM="not-an-email"), "SMTP_FROM",
                    "bad from refused")
expect_config_error(dict(BASE_ENV, ALERT_EMAIL_TO="a@b"), "ALERT_EMAIL_TO",
                    "bad recipient refused")
expect_config_error(
    dict(BASE_ENV,
         APPROVAL_PAGE_URL="http://127.0.0.1:5173/?k=test-approval-key-local"),
    "APPROVAL_PAGE_URL", "key in page URL refused")
expect_config_error(
    dict(BASE_ENV, GATEWAY_URL="http://192.168.1.10:9000"),
    "GATEWAY_URL", "non-loopback gateway refused")
expect_config_error(
    dict(BASE_ENV, GATEWAY_URL="http://example.com:9000"),
    "GATEWAY_URL", "remote gateway refused")
try:
    ea.GatewayClient("http://10.0.0.5:9000", "test-approval-key-local")
    check(False, "gateway client refuses non-loopback")
except ea.ConfigError:
    check(True, "gateway client refuses non-loopback")

multi_cfg = config(ALERT_EMAIL_TO="one@example.com, two@example.com, "
                    "one@example.com")
check(multi_cfg.alert_email_to == "one@example.com, two@example.com",
      "comma-separated approvers load and duplicates are removed")
expect_config_error(dict(BASE_ENV, ALERT_EMAIL_TO="one@example.com, bad"),
                    "ALERT_EMAIL_TO", "bad approver in list refused")
expect_config_error(dict(BASE_ENV, ALERT_EMAIL_TO="one@example.com,,"
                         "two@example.com"),
                    "ALERT_EMAIL_TO", "empty approver in list refused")

cfg = config()
check(cfg.smtp_port == 587 and cfg.gateway_url == "http://127.0.0.1:9000",
      "valid config loads with loopback default")


def delete_item(rid="req-1", group_id=None, reason="clean up"):
    return {
        "id": rid, "action": "delete_rows", "group_id": group_id,
        "sql": "delete from customers where status = 'inactive'",
        "reason": reason, "risk": "high", "expires_in": 540,
        "expires_at": 1798600000,
        "report": {
            "table": "customers", "rows_before": 15, "rows_after": 5,
            "rows_deleted": 10, "hidden_damage": True,
            "tables": {
                "customers": {"rows_before": 15, "rows_after": 5,
                              "rows_deleted": 10, "rows_changed": 0},
                "orders": {"rows_before": 4000, "rows_after": 0,
                           "rows_deleted": 4000, "rows_changed": 0},
            },
        },
    }

multi_msg = ea.build_email(multi_cfg, delete_item())
check(multi_msg["To"] == "one@example.com",
      "default alert is addressed to one approver only")
check(ea.build_email(multi_cfg, delete_item(),
                     recipient="two@example.com")["To"]
      == "two@example.com", "alert can be addressed to second approver")
check("Any approver may act" in plain_body(multi_msg)
      and "Whoever decides first wins" in plain_body(multi_msg),
      "body says any approver may act, first decision wins")


def update_item(rid="req-2", group_id=None):
    return {
        "id": rid, "action": "update_rows", "group_id": group_id,
        "sql": "update customers set status = 'closed' where status = 'inactive'",
        "reason": "close them instead", "risk": "normal",
        "expires_in": 600, "expires_at": 1798600060,
        "report": {
            "action": "update_rows", "table": "customers",
            "filter": {"status": "inactive"}, "set": {"status": "closed"},
            "rows_before": 15, "rows_after": 15, "rows_matched": 10,
            "rows_changed": 10, "rows_deleted": 0, "hidden_damage": False,
            "tables": {
                "customers": {"rows_before": 15, "rows_after": 15,
                              "rows_deleted": 0, "rows_changed": 10},
                "orders": {"rows_before": 4000, "rows_after": 4000,
                           "rows_deleted": 0, "rows_changed": 0},
            },
        },
    }


msg = ea.build_email(cfg, delete_item())
raw = msg.as_string()
body = plain_body(msg)
check(msg["Subject"] == "Greybox: a request is waiting for your approval",
      "calm subject format")
check(msg["From"] == "Greybox <alerts@example.com>"
      and msg["To"] == "human@example.com"
      and msg["Date"] and msg["Message-ID"]
      and msg["Auto-Submitted"] == "auto-generated",
      "from name, single recipient and delivery headers set")
for needle in ("Action: delete_rows", "Table: customers",
               "deletes 10 rows", "15 -> 5", "orders: 4000 deleted",
               "Hidden damage: yes", "Risk: high", "Time left: 9m 00s",
               "Expires at:", "UTC", "http://127.0.0.1:5173/",
               "ssh tunnel", "approves nothing"):
    check(needle in body, f"body contains {needle!r}")
check(msg.get_content_type() == "multipart/alternative",
      "multipart plain plus HTML")
html_part = html_body(msg)
for needle in ("greybox", "An agent task needs", "approval",
               "Review the request", "Allow the agent to run",
               "delete_rows on customers", "Agent says:",
               "What changes:", "Other tables affected:",
               "Hidden damage:", "Risk: high", "Time left:",
               "Button not working?", "Approval page", "GitHub",
               "http://127.0.0.1:5173/", "ALERT_EMAIL_TO",
               "ssh tunnel", "background:#000000",
               "border-top:3px solid #ff7a1a",
               "background:#ff7a1a;color:#000000"):
    check(needle in html_part, f"HTML body contains {needle!r}")
check("#22c55e" not in html_part and "#f59e0b" not in html_part
      and "<table" not in html_part,
      "HTML copy has no green table layout")
check("You received this because" in body, "plain footer explains why")
check("test-approval-key-local" not in raw
      and "test-smtp-password-local" not in raw, "no secret in email")

msg2 = ea.build_email(cfg, update_item())
body2 = plain_body(msg2)
check("Filter: status = inactive" in body2
      and "Set: status = closed" in body2
      and "10 matched, 10 changed" in body2
      and "Hidden damage: no" in body2, "update body details")

grouped = ea.build_email(cfg, delete_item(group_id="grp-1"), group_size=2)
check("alternatives" in plain_body(grouped)
      and "Approving one removes the other" in plain_body(grouped),
      "grouped labelled as alternatives")
solo = ea.build_email(cfg, delete_item(group_id="grp-1"), group_size=1)
check("alternatives" not in plain_body(solo),
      "single group member not labelled grouped")

evil = delete_item(reason="hi\r\nBcc: victim@example.com\x00\x1b[31m "
                          + "x" * 500)
evil_msg = ea.build_email(cfg, evil)
evil_raw = evil_msg.as_string()
check("\r\nBcc:" not in evil_raw and "\x00" not in evil_raw
      and "\x1b" not in evil_raw, "reason control chars stripped")
check(len(ea.clean_text(evil["reason"], ea.REASON_MAX_CHARS))
      <= ea.REASON_MAX_CHARS + 3, "reason truncated")
check(evil_msg["Bcc"] is None, "no injected header")
xss = delete_item(reason="<script>alert(1)</script> \" onmouseover=\"x")
xss_html = html_body(ea.build_email(cfg, xss))
check("<script>alert(1)</script>" not in xss_html
      and "&lt;script&gt;" in xss_html, "reason HTML-escaped in HTML part")
check("<script>alert(1)</script>" in plain_body(ea.build_email(cfg, xss)),
      "reason stays readable in plain part")


class FakeGateway:
    def __init__(self, items):
        self.items = items
        self.calls = 0

    def list_pending(self):
        self.calls += 1
        return list(self.items)


class FakeSender:
    def __init__(self, fail_times=0):
        self.sent = []
        self.fail_times = fail_times
        self.attempts = 0

    def send(self, message):
        self.attempts += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise OSError("smtp down (fake)")
        self.sent.append(message)


now = [1000.0]
gateway = FakeGateway([delete_item(), update_item()])
sender = FakeSender()
alerter = ea.EmailAlerter(cfg, gateway, sender, clock=lambda: now[0])
check(alerter.poll_once() == 2 and len(sender.sent) == 2,
      "one email per new pending request")
check(alerter.poll_once() == 0 and len(sender.sent) == 2,
      "dedupe: second poll sends nothing")
gateway.items.append(delete_item(rid="req-3"))
check(alerter.poll_once() == 1 and len(sender.sent) == 3,
      "new request after dedupe still alerts")

gateway = FakeGateway([delete_item(group_id="g"), update_item(group_id="g")])
sender = FakeSender()
alerter = ea.EmailAlerter(cfg, gateway, sender, clock=lambda: now[0])
alerter.poll_once()
check(all("alternatives" in plain_body(m) for m in sender.sent),
      "grouped poll: both emails labelled alternatives")

class DownGateway:
    def list_pending(self):
        raise ea.GatewayError("gateway /actions unreachable: URLError")


alerter = ea.EmailAlerter(cfg, DownGateway(), FakeSender(),
                          clock=lambda: now[0])
try:
    alerter.poll_once()
    check(False, "gateway down raises")
except ea.GatewayError as e:
    check("test-approval-key-local" not in str(e),
          "gateway down error has no secret")

sleeps = []


class FlakyGateway:
    def __init__(self):
        self.calls = 0

    def list_pending(self):
        self.calls += 1
        if self.calls < 3:
            raise ea.GatewayError("gateway /actions unreachable: URLError")
        return []


alerter = ea.EmailAlerter(cfg, FlakyGateway(), FakeSender(),
                          clock=lambda: now[0])


def fake_sleep(seconds):
    sleeps.append(seconds)
    if len(sleeps) >= 3:
        raise KeyboardInterrupt


try:
    alerter.run_forever(sleep=fake_sleep)
except KeyboardInterrupt:
    pass
check(sleeps[:2] == [5.0, 10.0], f"gateway failure backs off: {sleeps[:2]}")

now = [2000.0]
gateway = FakeGateway([delete_item()])
sender = FakeSender(fail_times=1)
alerter = ea.EmailAlerter(cfg, gateway, sender, clock=lambda: now[0])
check(alerter.poll_once() == 0 and sender.attempts == 1,
      "smtp failure: nothing sent")
check(alerter.poll_once() == 0 and sender.attempts == 1,
      "smtp failure: immediate repoll does not retry (no flood)")
now[0] += 6
check(alerter.poll_once() == 1 and len(sender.sent) == 1,
      "smtp retry after backoff succeeds once")
check(alerter.poll_once() == 0 and len(sender.sent) == 1,
      "no duplicate after successful retry")

seen = {}


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps([delete_item()]).encode()


def fake_opener(request, timeout=None):
    seen["url"] = request.full_url
    seen["key"] = request.get_header("X-approval-key")
    return FakeResponse()


client = ea.GatewayClient("http://127.0.0.1:9000",
                          "test-approval-key-local", opener=fake_opener)
items = client.list_pending()
check(seen["url"] == "http://127.0.0.1:9000/actions"
      and seen["key"] == "test-approval-key-local"
      and len(items) == 1, "gateway poll sends key as header only")


class FakeSMTP:
    instances = []

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port, self.context = host, port, context
        self.events = []
        FakeSMTP.instances.append(self)

    def ehlo(self):
        self.events.append("ehlo")

    def starttls(self, context=None):
        self.events.append(("starttls", context is not None))

    def login(self, username, password):
        self.events.append(("login", username, bool(password)))

    def send_message(self, message):
        self.events.append(("send", message["Subject"]))

    def quit(self):
        self.events.append("quit")


sender587 = ea.SmtpSender(cfg, smtp_plain=FakeSMTP, smtp_ssl=FakeSMTP,
                          context=object())
sender587.send(ea.build_email(cfg, delete_item()))
inst = FakeSMTP.instances[-1]
check(inst.events[0] == "ehlo" and inst.events[1][0] == "starttls"
      and inst.events[1][1] is True and inst.events[3][0] == "login",
      "587 uses STARTTLS with a certificate context before login")

cfg465 = config(SMTP_PORT="465")
sender465 = ea.SmtpSender(cfg465, smtp_plain=FakeSMTP, smtp_ssl=FakeSMTP,
                          context=object())
sender465.send(ea.build_email(cfg465, delete_item()))
inst = FakeSMTP.instances[-1]
check(inst.port == 465 and inst.context is not None
      and not any(isinstance(e, tuple) and e[0] == "starttls"
                  for e in inst.events),
      "465 uses implicit SSL with a certificate context")

stream = io.StringIO()
handler = logging.StreamHandler(stream)
logging.getLogger("greybox.email").addHandler(handler)
logging.getLogger("greybox.email").setLevel(logging.INFO)
now = [3000.0]
alerter = ea.EmailAlerter(cfg, FakeGateway([delete_item()]),
                          FakeSender(fail_times=1), clock=lambda: now[0])
alerter.poll_once()
now[0] += 6
alerter.poll_once()
log_text = stream.getvalue()
check("test-approval-key-local" not in log_text
      and "test-smtp-password-local" not in log_text,
      "logs contain no secrets")

import smtplib
import ssl
import tokenize
import urllib.error
from email import policy
from email.parser import BytesParser

for fname in ("email_alerts.py", "tests/test_email_alerts.py"):
    with open(REPO / fname, "rb") as fh:
        comments = [t for t in tokenize.tokenize(fh.readline)
                    if t.type == tokenize.COMMENT]
    check(not comments, f"no code comments in {fname}")
check("<!--" not in (REPO / "docs/email-alerts.md").read_text(),
      "no HTML comments in docs")

for name in BASE_ENV:
    expect_config_error(dict(BASE_ENV, **{name: "   "}), name,
                        f"blank {name} refused")
for bad_url, label in [
        ("javascript:alert(1)", "javascript page URL refused"),
        ("ftp://127.0.0.1/", "ftp page URL refused"),
        ("http://user:pass@127.0.0.1:5173/", "page URL credentials refused"),
        ("http://127.0.0.1:5173/\r\nBcc: x@example.com",
         "page URL control chars refused"),
        ("http://127.0.0.1:5173/?k=test%2Dapproval%2Dkey%2Dlocal",
         "URL-encoded key in page URL refused"),
        ("not a url", "relative page URL refused")]:
    expect_config_error(dict(BASE_ENV, APPROVAL_PAGE_URL=bad_url),
                        "APPROVAL_PAGE_URL", label)
for bad_host in ("smtp.example.com:587", "smtp/example.com",
                 "smtp@example.com", "-smtp.example.com",
                 "smtp..example.com", "smtp_example.com", "smtp example.com"):
    expect_config_error(dict(BASE_ENV, SMTP_HOST=bad_host), "SMTP_HOST",
                        f"bad SMTP host {bad_host!r} refused")
for bad_port in ("465.0", "0", "65536", "-587", "587x", ""):
    expect_config_error(dict(BASE_ENV, SMTP_PORT=bad_port), "SMTP_PORT",
                        f"bad SMTP port {bad_port!r} refused")
check(config(SMTP_PORT="465").smtp_port == 465, "port 465 accepted")
for field in ("SMTP_FROM", "ALERT_EMAIL_TO"):
    for bad in ("a@@example.com", ".a@example.com", "a.@example.com",
                "a..b@example.com", "a@-example.com", "a@example-.com",
                "a@example..com", "a b@example.com",
                "a@example.com\r\nBcc: x@example.com", "@example.com",
                "a@.com", "a@example.com."):
        expect_config_error(dict(BASE_ENV, **{field: bad}), field,
                            f"bad {field} {bad!r} refused")
expect_config_error(dict(BASE_ENV, SMTP_USERNAME="a b@example.com"),
                    "SMTP_USERNAME", "username with space refused")
expect_config_error(dict(BASE_ENV, SMTP_PASSWORD="bad\r\npassword"),
                    "SMTP_PASSWORD", "password control chars refused")
for bad_gw, label in [
        ("https://127.0.0.1:9000", "https gateway refused"),
        ("http://localhost:9000", "localhost name gateway refused"),
        ("http://0.0.0.0:9000", "0.0.0.0 gateway refused"),
        ("http://[::1]:9000/actions", "gateway path refused"),
        ("http://127.0.0.1:9000?x=1", "gateway query refused"),
        ("http://127.0.0.1:9000#frag", "gateway fragment refused"),
        ("http://user@127.0.0.1:9000", "gateway credentials refused"),
        ("http://127.0.0.1.evil.com:9000", "loopback lookalike refused")]:
    expect_config_error(dict(BASE_ENV, GATEWAY_URL=bad_gw), "GATEWAY_URL",
                        label)
check(config(GATEWAY_URL="http://[::1]:9000").gateway_url
      == "http://[::1]:9000", "IPv6 loopback gateway accepted")
for bad_poll in ("0", "0.5", "301", "nan", "inf", "-inf", "abc"):
    expect_config_error(dict(BASE_ENV, EMAIL_POLL_SECONDS=bad_poll),
                        "EMAIL_POLL_SECONDS", f"poll {bad_poll} refused")
check(config(EMAIL_POLL_SECONDS="1").poll_seconds == 1, "poll 1 accepted")
check(config(EMAIL_POLL_SECONDS="300").poll_seconds == 300,
      "poll 300 accepted")

check(ea.clean_text(None) == "", "clean None empty")
check(ea.clean_text(123) == "123", "clean number stringified")
check(ea.clean_text("a\u200bb\u202ec\ufeffd") == "a b c d",
      "zero-width and bidi controls stripped")
check(ea.clean_text("héllo 🌍 ünïcode") == "héllo 🌍 ünïcode",
      "unicode and emoji preserved")
check(ea.clean_text("  many\n\n spaces\t here ") == "many spaces here",
      "whitespace collapsed")
check(ea.clean_text("x" * 300, 300) == "x" * 300,
      "exact limit not truncated")
check(ea.clean_text("x" * 301, 300).endswith("..."),
      "one over limit truncated with ellipsis")

for expires, label in [(0, "0s"), (59, "59s"), (60, "1m 00s"),
                       (600, "10m 00s"), (-5, "0s"), ("90", "1m 30s"),
                       (None, "unknown"), ("soon", "unknown")]:
    item = delete_item()
    item["expires_in"] = expires
    item.pop("expires_at", None)
    body = plain_body(ea.build_email(cfg, item, now=1798600000))
    check(f"Time left: {label}" in body, f"expiry {expires!r} shows {label}")
item = delete_item()
item["expires_at"] = 999999999999999999
check("Expires at: unknown" in plain_body(ea.build_email(cfg, item)),
      "absurd expires_at does not crash")
item = delete_item()
item["expires_at"] = "not-a-time"
item["expires_in"] = 60
check("Expires at: 2026" in plain_body(ea.build_email(
    cfg, item, now=1798600000)),
    "bad expires_at falls back to expires_in deadline")

for payload, label in [
        ({}, "empty item builds"),
        ({"id": "x", "report": "junk"}, "string report builds"),
        ({"id": "x", "report": {"tables": [1, 2]}}, "list tables builds"),
        ({"id": "x", "report": {"tables": {"orders": "junk"}}},
         "string table damage builds"),
        ({"id": "x", "report": {"filter": "junk", "set": None},
          "action": "update_rows"}, "junk filter/set builds"),
        (None, "None item builds"),
        ("junk", "string item builds")]:
    m = ea.build_email(cfg, payload)
    check(m.get_content_type() == "multipart/alternative", label)

item = delete_item()
item["action"] = "delete_rows\r\nBcc: victim@example.com"
item["report"]["table"] = "customers\nSubject: pwned"
item["risk"] = "high\r\nX-Evil: 1"
item["report"]["rows_deleted"] = "10\nBcc: victim@example.com"
m = ea.build_email(cfg, item)
parsed = BytesParser(policy=policy.default).parsebytes(m.as_bytes())
check(parsed["Bcc"] is None and parsed["X-Evil"] is None,
      "malicious fields inject no headers")
check("\nBcc:" not in plain_body(m), "malicious counts inject no lines")
check(len(m["Subject"]) < 200, "subject length bounded")

cfg_q = config(APPROVAL_PAGE_URL="https://example.com/approve?tab=queue")
body_q = plain_body(ea.build_email(cfg_q, delete_item()))
check("https://example.com/approve?tab=queue" in body_q,
      "approval link preserved exactly")
check("test-approval-key-local" not in body_q
      and "approve=" not in body_q, "link carries no key or approve token")

now = [4000.0]
gateway = FakeGateway([delete_item(), delete_item(), {"no_id": True},
                       "junk", None, delete_item(rid="req-9")])
sender = FakeSender()
alerter = ea.EmailAlerter(cfg, gateway, sender, clock=lambda: now[0])
check(alerter.poll_once() == 2 and len(sender.sent) == 2,
      "duplicate ids in one poll and junk items send once each")
gateway.items = []
check(alerter.poll_once() == 0, "empty poll sends nothing")
gateway.items = [delete_item()]
check(alerter.poll_once() == 0 and len(sender.sent) == 2,
      "request reappearing after absence still deduped")


class SelectiveSender:
    def __init__(self):
        self.sent = []
        self.fail_ids = {"req-1"}

    def send(self, message):
        if "Request: req-1" in plain_body(message) \
                and "req-1" in self.fail_ids:
            self.fail_ids.discard("req-1")
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
        self.sent.append(message)


now = [5000.0]
gateway = FakeGateway([delete_item(), update_item()])
sender = SelectiveSender()
alerter = ea.EmailAlerter(cfg, gateway, sender, clock=lambda: now[0])
check(alerter.poll_once() == 1 and len(sender.sent) == 1,
      "partial failure: other request still emailed")
now[0] += 6
check(alerter.poll_once() == 1 and len(sender.sent) == 2,
      "partial failure: failed request retried once")


now = [5500.0]
sender = FakeSender()
alerter = ea.EmailAlerter(multi_cfg, FakeGateway([delete_item()]), sender,
                          clock=lambda: now[0])
check(alerter.poll_once() == 2 and len(sender.sent) == 2,
      "separate email sent per approver")
check([m["To"] for m in sender.sent]
      == ["one@example.com", "two@example.com"],
      "each approver email addressed only to that approver")
check(alerter.poll_once() == 0 and len(sender.sent) == 2,
      "per-recipient dedupe on repoll")


class RecipientFlakySender:
    def __init__(self):
        self.sent = []
        self.failed = False

    def send(self, message):
        if message["To"] == "two@example.com" and not self.failed:
            self.failed = True
            raise OSError("smtp down for one recipient (fake)")
        self.sent.append(message)


now = [5600.0]
sender = RecipientFlakySender()
alerter = ea.EmailAlerter(multi_cfg, FakeGateway([delete_item()]), sender,
                          clock=lambda: now[0])
check(alerter.poll_once() == 1
      and [m["To"] for m in sender.sent] == ["one@example.com"],
      "one recipient failure does not block the other approver")
check(alerter.poll_once() == 0 and len(sender.sent) == 1,
      "failed recipient backs off, delivered recipient not resent")
now[0] += 6
check(alerter.poll_once() == 1
      and [m["To"] for m in sender.sent]
      == ["one@example.com", "two@example.com"],
      "failed recipient retried alone after backoff")

now = [6000.0]
sender = FakeSender(fail_times=99)
alerter = ea.EmailAlerter(cfg, FakeGateway([delete_item()]), sender,
                          clock=lambda: now[0])
delays = []
for _ in range(9):
    before = sender.attempts
    alerter.poll_once()
    check(sender.attempts == before + 1, "backoff attempt happens when due")
    retry_at = alerter._retry_at[("req-1", "human@example.com")]
    delays.append(retry_at - now[0])
    now[0] = retry_at - 1
    alerter.poll_once()
    check(sender.attempts == before + 1, "no attempt before backoff expires")
    now[0] = retry_at
check(delays == [5, 10, 20, 40, 80, 160, 300, 300, 300],
      f"backoff doubles and caps at 300: {delays}")


class Resp:
    def __init__(self, status=200, payload=b"[]"):
        self.status = status
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def gateway_error(opener, label):
    client = ea.GatewayClient("http://127.0.0.1:9000",
                              "test-approval-key-local", opener=opener)
    try:
        client.list_pending()
        check(False, label)
    except ea.GatewayError as e:
        check("test-approval-key-local" not in str(e), label)


gateway_error(lambda req, timeout=None: Resp(500, b"[]"),
              "gateway 500 refused without secret")
gateway_error(lambda req, timeout=None: Resp(200, b"not json"),
              "gateway malformed JSON refused")
gateway_error(lambda req, timeout=None: Resp(200, b'{"a": 1}'),
              "gateway non-list JSON refused")
gateway_error(lambda req, timeout=None: Resp(200, b""),
              "gateway empty body refused")


def raise_http(req, timeout=None):
    raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", {}, None)


gateway_error(raise_http, "gateway 401 refused without secret")


def raise_timeout(req, timeout=None):
    raise TimeoutError("slow")


gateway_error(raise_timeout, "gateway timeout refused without secret")
client = ea.GatewayClient(
    "http://127.0.0.1:9000", "test-approval-key-local",
    opener=lambda req, timeout=None: Resp(
        200, json.dumps([delete_item(), "junk", 42, None]).encode()))
check(len(client.list_pending()) == 1, "gateway junk items filtered")


class FailingSMTP(FakeSMTP):
    fail_at = None

    def starttls(self, context=None):
        if self.fail_at == "starttls":
            raise ssl.SSLError("cert verify failed (fake)")
        super().starttls(context=context)

    def login(self, username, password):
        if self.fail_at == "login":
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
        super().login(username, password)

    def send_message(self, message):
        if self.fail_at == "send":
            raise smtplib.SMTPRecipientsRefused(
                {"human@example.com": (550, b"no")})
        super().send_message(message)

    def quit(self):
        self.events.append("quit")
        if self.fail_at == "quit":
            raise OSError("quit failed (fake)")


for fail_at, label in [("starttls", "TLS failure stops before login"),
                       ("login", "auth failure stops before send"),
                       ("send", "recipient refusal surfaces")]:
    FailingSMTP.fail_at = fail_at
    sender = ea.SmtpSender(cfg, smtp_plain=FailingSMTP, context=object())
    try:
        sender.send(ea.build_email(cfg, delete_item()))
        check(False, label)
    except Exception as e:
        inst = FakeSMTP.instances[-1]
        check("quit" in inst.events, f"{label}: connection closed")
        check("test-smtp-password-local" not in str(e),
              f"{label}: error carries no password")
        if fail_at == "starttls":
            check(not any(isinstance(ev, tuple) and ev[0] == "login"
                          for ev in inst.events), label)
FailingSMTP.fail_at = "quit"
ea.SmtpSender(cfg, smtp_plain=FailingSMTP,
              context=object()).send(ea.build_email(cfg, delete_item()))
check(True, "quit failure after send is swallowed")
ctx = ssl.create_default_context()
check(ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname,
      "default TLS context verifies certificates and hostname")

source = (REPO / "email_alerts.py").read_text()
for banned in ("import socket", "socket.", "bind(", "listen(", "accept(", "import requests",
               "subprocess", "eval(", "exec("):
    check(banned not in source, f"no {banned} in email_alerts.py")


print(f"\n{sum(RESULTS)}/{len(RESULTS)} email alert checks passed")
