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


# Config refusals.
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


# Email content.
msg = ea.build_email(cfg, delete_item())
raw = msg.as_string()
body = msg.get_content()
check(msg["Subject"] == "Greybox approval needed: delete_rows on customers "
      "(high risk)", "subject format")
for needle in ("Action: delete_rows", "Table: customers",
               "deletes 10 rows", "15 -> 5", "orders: 4000 deleted",
               "Hidden damage: yes", "Risk: high", "Time left: 9m 00s",
               "Expires at:", "UTC", "http://127.0.0.1:5173/",
               "ssh tunnel", "approves nothing"):
    check(needle in body, f"body contains {needle!r}")
check(msg.get_content_type() == "text/plain", "plain text only")
check("test-approval-key-local" not in raw
      and "test-smtp-password-local" not in raw, "no secret in email")

msg2 = ea.build_email(cfg, update_item())
body2 = msg2.get_content()
check("Filter: status = inactive" in body2
      and "Set: status = closed" in body2
      and "10 matched, 10 changed" in body2
      and "Hidden damage: no" in body2, "update body details")

# Grouped alternatives.
grouped = ea.build_email(cfg, delete_item(group_id="grp-1"), group_size=2)
check("alternatives" in grouped.get_content()
      and "Approving one removes the other" in grouped.get_content(),
      "grouped labelled as alternatives")
solo = ea.build_email(cfg, delete_item(group_id="grp-1"), group_size=1)
check("alternatives" not in solo.get_content(),
      "single group member not labelled grouped")

# Reason sanitising: control chars, header injection, truncation.
evil = delete_item(reason="hi\r\nBcc: victim@example.com\x00\x1b[31m "
                          + "x" * 500)
evil_msg = ea.build_email(cfg, evil)
evil_raw = evil_msg.as_string()
check("\r\nBcc:" not in evil_raw and "\x00" not in evil_raw
      and "\x1b" not in evil_raw, "reason control chars stripped")
check(len(ea.clean_text(evil["reason"], ea.REASON_MAX_CHARS))
      <= ea.REASON_MAX_CHARS + 3, "reason truncated")
check(evil_msg["Bcc"] is None, "no injected header")


# Fake gateway + fake sender: dedupe.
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

# Grouped poll labels both alternatives.
gateway = FakeGateway([delete_item(group_id="g"), update_item(group_id="g")])
sender = FakeSender()
alerter = ea.EmailAlerter(cfg, gateway, sender, clock=lambda: now[0])
alerter.poll_once()
check(all("alternatives" in m.get_content() for m in sender.sent),
      "grouped poll: both emails labelled alternatives")

# Gateway down: error surfaces, no email, loop backs off.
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

# SMTP failure: no duplicate flood, retry after backoff, then success once.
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

# Gateway client: key only in header, fake opener.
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


# SMTP sender: 587 STARTTLS and 465 SSL, fake servers, cert context passed.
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

# Logs carry no secrets on failure paths.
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

print(f"\n{sum(RESULTS)}/{len(RESULTS)} email alert checks passed")
