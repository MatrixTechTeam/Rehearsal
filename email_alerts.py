"""Greybox email alerts: a separate process, outbound only.

Polls the gateway on loopback (GET /actions, approval key) and sends a
separate email to each approver per new pending request, as plain text
with an HTML alternative. The email only links to the
approval page; it contains no key and approves nothing by itself. The
human opens the page, enters the approval key there, and approves,
rejects or rolls back on the page.

No listening socket is opened. The gateway and approval page are
unchanged. Standard library only. Keys and the SMTP password come from
the environment and are never printed, logged or emailed. The agent's
reason is untrusted text: control characters are stripped, it is
truncated, and it is HTML-escaped before it goes into an email.

Setup steps: docs/email-alerts.md
"""
import html
import json
import math
import logging
import os
import smtplib
import ssl
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import unquote, urlparse

log = logging.getLogger("greybox.email")

DEFAULT_GATEWAY_URL = "http://127.0.0.1:9000"
LOOPBACK_HOSTS = {"127.0.0.1", "::1"}
REASON_MAX_CHARS = 300
FIELD_MAX_CHARS = 120


class ConfigError(Exception):
    """Startup refusal naming the variable, never its value."""


def _has_control(text):
    return any(unicodedata.category(ch) in ("Cc", "Cf") for ch in text)


def _valid_email(value):
    if _has_control(value) or any(ch.isspace() for ch in value):
        return False
    if value.count("@") != 1 or len(value) > 254:
        return False
    local, domain = value.rsplit("@", 1)
    if not local or len(local) > 64 or local.startswith(".") \
            or local.endswith(".") or ".." in local:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    return all(label and len(label) <= 63
               and not label.startswith("-") and not label.endswith("-")
               and all(ch.isalnum() or ch == "-" for ch in label)
               for label in labels)


@dataclass
class Config:
    approval_key: str
    approval_page_url: str
    smtp_host: str
    smtp_port: int
    smtp_username: str
    smtp_password: str
    smtp_from: str
    alert_email_to: str
    alert_recipients: tuple = ()
    gateway_url: str = DEFAULT_GATEWAY_URL
    poll_seconds: float = 5.0

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env

        def required(name):
            value = (env.get(name) or "").strip()
            if not value:
                raise ConfigError(f"{name} is not set")
            return value

        approval_key = required("APPROVAL_KEY")
        page_url = required("APPROVAL_PAGE_URL")
        parsed_page = urlparse(page_url)
        if parsed_page.scheme not in ("http", "https") \
                or not parsed_page.hostname \
                or parsed_page.username or parsed_page.password \
                or _has_control(page_url):
            raise ConfigError(
                "APPROVAL_PAGE_URL must be an http(s) URL with no credentials")
        if approval_key in page_url or approval_key in unquote(page_url):
            raise ConfigError(
                "APPROVAL_PAGE_URL must not contain the approval key")

        smtp_host = required("SMTP_HOST")
        if _has_control(smtp_host) or any(ch.isspace() for ch in smtp_host) \
                or any(ch in smtp_host for ch in "/@:") \
                or smtp_host.startswith((".", "-")) \
                or smtp_host.endswith((".", "-")) or ".." in smtp_host \
                or not all(ch.isalnum() or ch in ".-" for ch in smtp_host):
            raise ConfigError("SMTP_HOST must be a hostname")
        raw_port = required("SMTP_PORT")
        try:
            smtp_port = int(raw_port)
        except ValueError:
            raise ConfigError("SMTP_PORT must be 465 or 587") from None
        if smtp_port not in (465, 587):
            raise ConfigError("SMTP_PORT must be 465 or 587")
        smtp_username = required("SMTP_USERNAME")
        smtp_password = required("SMTP_PASSWORD")
        if _has_control(smtp_username) \
                or any(ch.isspace() for ch in smtp_username):
            raise ConfigError("SMTP_USERNAME contains control characters")
        if _has_control(smtp_password):
            raise ConfigError("SMTP_PASSWORD contains control characters")
        smtp_from = required("SMTP_FROM")
        if not _valid_email(smtp_from):
            raise ConfigError("SMTP_FROM must be an email address")
        alert_to_raw = required("ALERT_EMAIL_TO")
        alert_recipients = []
        for part in alert_to_raw.split(","):
            recipient = part.strip()
            if not _valid_email(recipient):
                raise ConfigError(
                    "ALERT_EMAIL_TO must be a comma-separated list of "
                    "email addresses")
            if recipient.lower() not in [r.lower() for r in alert_recipients]:
                alert_recipients.append(recipient)
        alert_to = ", ".join(alert_recipients)

        gateway_url = (env.get("GATEWAY_URL") or DEFAULT_GATEWAY_URL).strip()
        parsed = urlparse(gateway_url)
        if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS \
                or parsed.username or parsed.password or parsed.query \
                or parsed.fragment or parsed.path not in ("", "/"):
            raise ConfigError(
                "GATEWAY_URL must be http on loopback (127.0.0.1), "
                "the approval key never leaves this host")
        raw_poll = (env.get("EMAIL_POLL_SECONDS") or "5").strip()
        try:
            poll = float(raw_poll)
        except ValueError:
            raise ConfigError("EMAIL_POLL_SECONDS must be a number") from None
        if not math.isfinite(poll) or not 1 <= poll <= 300:
            raise ConfigError("EMAIL_POLL_SECONDS must be between 1 and 300")
        return cls(
            approval_key=approval_key,
            approval_page_url=page_url,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_username=smtp_username,
            smtp_password=smtp_password,
            smtp_from=smtp_from,
            alert_email_to=alert_to,
            alert_recipients=tuple(alert_recipients),
            gateway_url=gateway_url.rstrip("/"),
            poll_seconds=poll,
        )


class GatewayError(Exception):
    """Gateway unreachable or answered badly. Carries no key material."""


class GatewayClient:
    """Approval-key client for the loopback gateway. Stdlib only."""

    def __init__(self, base_url, approval_key, opener=None, timeout=10):
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
            raise ConfigError(
                "GATEWAY_URL must be http on loopback (127.0.0.1), "
                "the approval key never leaves this host")
        self.base_url = base_url.rstrip("/")
        self._key = approval_key
        self._opener = opener or urllib.request.urlopen
        self._timeout = timeout

    def list_pending(self):
        request = urllib.request.Request(
            self.base_url + "/actions", method="GET",
            headers={"X-Approval-Key": self._key})
        try:
            with self._opener(request, timeout=self._timeout) as response:
                status = response.status
                body = json.loads(response.read() or b"null")
        except urllib.error.HTTPError as e:
            raise GatewayError(f"gateway /actions answered {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise GatewayError(
                f"gateway /actions unreachable: {e.__class__.__name__}") from None
        if status != 200 or not isinstance(body, list):
            raise GatewayError(f"gateway /actions answered {status}")
        return [item for item in body if isinstance(item, dict)]


def clean_text(value, limit=FIELD_MAX_CHARS):
    """Untrusted text for a plain-text email: control characters become
    spaces, whitespace collapses, length is capped."""
    text = str(value if value is not None else "")
    text = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf") else ch
        for ch in text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "..."
    return text


def _fmt_time_left(expires_in):
    try:
        seconds = max(0, int(expires_in))
    except (TypeError, ValueError):
        return "unknown"
    minutes, secs = divmod(seconds, 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def _fmt_deadline(item, now=None):
    expires_at = item.get("expires_at")
    try:
        stamp = float(expires_at)
    except (TypeError, ValueError):
        try:
            stamp = (time.time() if now is None else now) \
                + max(0, int(item.get("expires_in")))
        except (TypeError, ValueError):
            return "unknown"
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _fmt_mapping(mapping):
    if not isinstance(mapping, dict) or not mapping:
        return "none"
    parts = []
    for key in sorted(mapping, key=lambda k: str(k)):
        parts.append(f"{clean_text(key, 40)} = {clean_text(mapping[key], 60)}")
    return ", ".join(parts)


def _request_details(config, item, group_size=1, now=None):
    if not isinstance(item, dict):
        item = {}
    report = item.get("report")
    if not isinstance(report, dict):
        report = {}
    action = clean_text(item.get("action") or report.get("action")
                        or "delete_rows", 40)
    table = clean_text(report.get("table") or "?", 40)
    risk = clean_text(item.get("risk") or "normal", 10)
    rows = [("Action", action), ("Table", table)]
    if action == "update_rows":
        rows.append(("Filter", _fmt_mapping(report.get("filter"))))
        rows.append(("Set", _fmt_mapping(report.get("set"))))
        rows.append(("What changes",
                     f"{clean_text(report.get('rows_matched', '?'), 20)} matched, "
                     f"{clean_text(report.get('rows_changed', '?'), 20)} changed "
                     f"({clean_text(report.get('rows_before', '?'), 20)} rows before, "
                     f"{clean_text(report.get('rows_after', '?'), 20)} after)"))
    else:
        rows.append(("Filter", clean_text(item.get("sql"), 200) or "none"))
        rows.append(("What changes",
                     f"deletes {clean_text(report.get('rows_deleted', '?'), 20)} rows "
                     f"({clean_text(report.get('rows_before', '?'), 20)} -> "
                     f"{clean_text(report.get('rows_after', '?'), 20)} in {table})"))
    others = []
    tables = report.get("tables")
    if not isinstance(tables, dict):
        tables = {}
    for name, damage in sorted(tables.items(), key=lambda kv: str(kv[0])):
        if name == report.get("table") or not isinstance(damage, dict):
            continue
        deleted = clean_text(damage.get("rows_deleted") or 0, 20)
        changed = clean_text(damage.get("rows_changed") or 0, 20)
        if deleted not in ("", "0") or changed not in ("", "0"):
            others.append(f"{clean_text(name, 40)}: {deleted} deleted, "
                          f"{changed} changed")
    rows.append(("Other tables affected",
                 "; ".join(others) if others else "no change"))
    rows.append(("Hidden damage",
                 "yes, changes beyond the named table/rows"
                 if report.get("hidden_damage") else "no"))
    rows.append(("Risk", risk))
    rows.append(("Time left", _fmt_time_left(item.get("expires_in"))))
    rows.append(("Expires at", _fmt_deadline(item, now=now)))
    reason = clean_text(item.get("reason"), REASON_MAX_CHARS)
    if reason:
        rows.append(("Agent reason (untrusted)", reason))
    rows.append(("Request", clean_text(item.get("id"), 60)))
    grouped = bool(item.get("group_id")) and group_size > 1
    return action, table, risk, rows, grouped


def _plain_body(config, rows, grouped):
    lines = ["A Greybox request is waiting for your approval.", ""]
    if grouped:
        lines.append("Grouped request: one of a set of alternatives.")
        lines.append("Approving one removes the other.")
        lines.append("")
    lines.extend(f"{label}: {value}" for label, value in rows)
    lines.append("")
    lines.append("Any approver may act. Whoever decides first wins; "
                 "approval is single-use, so a later approver will see "
                 "the request already decided, expired or superseded.")
    lines.append("Open the approval page, enter the approval key there, "
                 "and approve, reject or roll back on the page:")
    lines.append(config.approval_page_url)
    lines.append("Open on your laptop with the ssh tunnel running. "
                 "This link contains no key and approves nothing by itself.")
    lines.append("")
    lines.append("You received this because your email is listed as a "
                 "Greybox approver in ALERT_EMAIL_TO.")
    return "\n".join(lines) + "\n"


def _html_body(config, table, risk, rows, grouped):
    esc = html.escape
    url = esc(config.approval_page_url, quote=True)
    values = dict(rows)
    action = values.get("Action", "delete_rows")
    high = risk.lower() == "high"
    hidden = values.get("Hidden damage", "no").startswith("yes")
    risk_label = risk + (" · hidden damage" if hidden else "")
    risk_style = ("background:#fff4ec;color:#b94e08" if high
                  else "background:#eef7f2;color:#159b70")
    grouped_html = ""
    if grouped:
        grouped_html = (
            '<p style="margin:16px 0 0;padding:12px 14px;background:#fff4ec;'
            'border-radius:6px;color:#b94e08;font-size:14px;line-height:1.55">'
            'Grouped request: one of a set of alternatives. '
            'Approving one removes the other.</p>')
    detail_rows = "".join(
        '<tr><td class="lab" width="30%" style="color:#68716a;'
        'padding:11px 0;vertical-align:top">' + esc(label.lower()) + '</td>'
        '<td style="background:#f7f8f7;border-radius:5px;padding:11px 14px;'
        'word-break:break-word">' + esc(value) + '</td></tr>'
        for label, value in rows
        if label not in ("Action", "Table", "Risk", "Time left"))
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Greybox approval request</title>
<style>
@media only screen and (max-width:620px){{
 .pad{{padding-left:22px!important;padding-right:22px!important}}
 .headbtn{{display:none!important}}
 .strip span{{float:none!important;display:block;margin-top:6px}}
 .rows td{{display:block;width:auto!important}}
 .rows .lab{{padding:12px 0 5px!important}}
 h1{{font-size:27px!important}}
}}
</style></head>
<body style="margin:0;background:#f3f4f2;font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;color:#171a17">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f2;padding:28px 12px"><tr><td align="center">
<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;max-width:680px;background:#ffffff;border:1px solid #dfe3df;border-radius:8px;overflow:hidden">
<tr><td class="pad" style="padding:24px 32px 20px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
<td><span style="display:inline-block;width:38px;height:38px;background:#6e6e6e;border-radius:9px;vertical-align:middle;text-align:center"><span style="display:inline-block;width:5px;height:20px;background:#404040;margin:9px 1px 0"></span><span style="display:inline-block;width:5px;height:20px;background:#8a8a8a;margin:9px 1px 0"></span><span style="display:inline-block;width:5px;height:20px;background:#ffffff;margin:9px 1px 0"></span></span><span style="font-size:24px;font-weight:750;letter-spacing:-.5px;vertical-align:middle;margin-left:10px">greybox</span></td>
<td class="headbtn" align="right"><a href="{url}" style="display:inline-block;padding:11px 18px;background:#159b70;color:#ffffff;text-decoration:none;font-size:15px;font-weight:650;border-radius:6px">Review request</a></td>
</tr></table></td></tr>
<tr><td class="pad strip" style="background:#f7f8f7;border-top:1px solid #e5e8e5;border-bottom:1px solid #e5e8e5;padding:14px 32px;font-size:14px;color:#4b554d"><b style="color:#e86a17">●</b>&nbsp; Production has not changed. This action is waiting in the fork.<span style="float:right;color:#159b70;font-weight:650">Time left {esc(values.get("Time left", "unknown"))}</span></td></tr>
<tr><td class="pad" style="padding:34px 32px 8px">
<h1 style="margin:0;font-size:30px;line-height:1.15;font-weight:750;letter-spacing:-.6px">Approval requested</h1>
<p style="margin:10px 0 0;font-size:16px;line-height:1.55;color:#68716a">An agent wants to run a database action. Review the full effect before you approve or reject it.</p>
{grouped_html}
<div style="margin:34px 0 0;padding-bottom:12px;border-bottom:1px solid #dfe3df;font-size:12px;font-weight:750;letter-spacing:.14em;color:#8a918a">REQUEST</div>
<div style="padding:22px 0 4px;font-size:21px;font-weight:700"><span style="color:#159b70">{esc(action)}</span> <span style="color:#9aa19a;font-weight:400">/</span> {esc(table)}</div>
<div style="font-size:15px;color:#68716a;margin-top:5px;word-break:break-word">{esc(values.get("Filter", "none"))}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:24px;font-size:14px;color:#68716a"><tr><td>Expires {esc(values.get("Expires at", "unknown"))}</td><td align="right">Request: {esc(values.get("Request", ""))}</td></tr></table>
<table class="rows" role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:16px;font-size:15px;border-collapse:separate;border-spacing:0 7px">
<tr><td class="lab" width="30%" style="color:#68716a">action</td><td style="background:#f7f8f7;border-radius:5px;padding:11px 14px;font-family:ui-monospace,Menlo,monospace">{esc(action)}</td></tr>
<tr><td class="lab" style="color:#68716a">table</td><td style="background:#f7f8f7;border-radius:5px;padding:11px 14px">{esc(table)}</td></tr>
<tr><td class="lab" style="color:#68716a">risk</td><td style="{risk_style};border-radius:5px;padding:11px 14px;font-weight:700">{esc(risk_label)}</td></tr>
<tr><td class="lab" style="color:#68716a">time left</td><td style="background:#f7f8f7;border-radius:5px;padding:11px 14px">{esc(values.get("Time left", "unknown"))}</td></tr>
{detail_rows}
</table>
<div style="font-size:21px;font-weight:750;margin:30px 0 14px">Effect in the fork</div>
<div style="background:#171a17;border-radius:7px;padding:20px 22px;color:#e8ece8;font-family:ui-monospace,Menlo,monospace;font-size:14px;line-height:1.8;overflow-wrap:anywhere">
<span style="color:#8a918a">{esc(table)}</span>&nbsp;&nbsp;{esc(values.get("What changes", ""))}<br>
<span style="color:#8a918a">other tables</span>&nbsp;&nbsp;{esc(values.get("Other tables affected", "no change"))}<br>
<span style="color:#8a918a">production</span>&nbsp;unchanged
</div>
<p style="font-size:15px;line-height:1.6;color:#4b554d;margin:20px 0 0">Any approver may act. Whoever decides first wins, and this request then closes for everyone else.</p>
<div style="margin:30px 0 6px"><a href="{url}" style="display:inline-block;padding:14px 24px;background:#171a17;color:#ffffff;text-decoration:none;font-size:16px;font-weight:700;border-radius:6px">Review the request</a></div>
<p style="font-size:13px;line-height:1.55;color:#8a918a;margin:16px 0 28px">Open the approval page on your laptop with the ssh tunnel running, then enter the approval key there. This email link contains no key and approves nothing by itself.<br><a href="{url}" style="color:#159b70;word-break:break-all">{url}</a></p>
</td></tr>
<tr><td class="pad" style="border-top:1px solid #e5e8e5;padding:20px 32px 26px;font-size:13px;line-height:1.6;color:#8a918a">You received this because your email is listed as a Greybox approver in <span style="font-family:ui-monospace,Menlo,monospace">ALERT_EMAIL_TO</span>. Each approver gets their own copy.<br><a href="{url}" style="color:#159b70;font-weight:650;text-decoration:none">Approval page</a> &nbsp;·&nbsp; <a href="https://github.com/MatrixTechTeam/Rehearsal" style="color:#159b70;font-weight:650;text-decoration:none">GitHub</a></td></tr>
</table></td></tr></table></body></html>
"""


def build_email(config, item, group_size=1, now=None, recipient=None):
    """One pending request as one approver's email: plain text with an
    HTML alternative. Pure; no secrets in, no secrets out."""
    action, table, risk, rows, grouped = _request_details(
        config, item, group_size=group_size, now=now)
    recipients = config.alert_recipients or tuple(
        part.strip() for part in config.alert_email_to.split(",")
        if part.strip())
    to = recipient or (recipients[0] if recipients else config.alert_email_to)
    message = EmailMessage()
    message["Subject"] = "Greybox: a request is waiting for your approval"
    message["From"] = f"Greybox <{config.smtp_from}>"
    message["To"] = to
    message["Reply-To"] = config.smtp_from
    message["Date"] = formatdate(localtime=False)
    domain = config.smtp_from.rsplit("@", 1)[-1]
    message["Message-ID"] = make_msgid(domain=domain)
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(_plain_body(config, rows, grouped))
    message.add_alternative(
        _html_body(config, table, risk, rows, grouped), subtype="html")
    return message


class SmtpSender:
    """Sends via SMTP with TLS and certificate checks. 465 is implicit
    SSL, 587 is STARTTLS. The password goes only to the SMTP server."""

    def __init__(self, config, smtp_ssl=None, smtp_plain=None, context=None):
        self._config = config
        self._smtp_ssl = smtp_ssl or smtplib.SMTP_SSL
        self._smtp_plain = smtp_plain or smtplib.SMTP
        self._context = context or ssl.create_default_context()

    def send(self, message):
        cfg = self._config
        if cfg.smtp_port == 465:
            server = self._smtp_ssl(cfg.smtp_host, cfg.smtp_port,
                                    context=self._context, timeout=30)
        else:
            server = self._smtp_plain(cfg.smtp_host, cfg.smtp_port, timeout=30)
        try:
            if cfg.smtp_port == 587:
                server.ehlo()
                server.starttls(context=self._context)
                server.ehlo()
            server.login(cfg.smtp_username, cfg.smtp_password)
            server.send_message(message)
        finally:
            try:
                server.quit()
            except Exception:
                pass


class EmailAlerter:
    """Poll once, email each new pending request once.

    Each approver gets a separate email, addressed only to them. A
    request is marked sent per recipient only after SMTP accepts it, so
    a failure retries that recipient later without resending to the
    others; per-recipient backoff keeps a broken SMTP server from
    being hammered or flooding duplicates. Restarting the process
    re-sends alerts for still-pending requests (same limit as the
    Discord bot).
    """

    def __init__(self, config, gateway, sender, clock=time.monotonic,
                 now=None):
        self._config = config
        self._gateway = gateway
        self._sender = sender
        self._clock = clock
        self._now = now
        self._sent = set()
        self._retry_at = {}
        self._failures = {}

    def poll_once(self):
        pending = [item for item in self._gateway.list_pending()
                   if isinstance(item, dict)]
        group_sizes = {}
        for item in pending:
            gid = item.get("group_id")
            if gid:
                group_sizes[gid] = group_sizes.get(gid, 0) + 1
        recipients = self._config.alert_recipients or tuple(
            part.strip() for part in self._config.alert_email_to.split(",")
            if part.strip())
        sent = 0
        for item in pending:
            rid = item.get("id")
            if not rid:
                continue
            for recipient in recipients:
                key = (rid, recipient.lower())
                if key in self._sent:
                    continue
                if self._retry_at.get(key, 0) > self._clock():
                    continue
                message = build_email(
                    self._config, item,
                    group_size=group_sizes.get(item.get("group_id"), 1),
                    now=self._now() if self._now else None,
                    recipient=recipient)
                try:
                    self._sender.send(message)
                except Exception as e:
                    failures = self._failures.get(key, 0) + 1
                    self._failures[key] = failures
                    delay = min(300, 5 * (2 ** min(failures - 1, 6)))
                    self._retry_at[key] = self._clock() + delay
                    log.warning("email alert failed (%s); retry in %ss",
                                e.__class__.__name__, delay)
                    continue
                self._sent.add(key)
                self._retry_at.pop(key, None)
                self._failures.pop(key, None)
                sent += 1
                log.info("email alert sent for request %s",
                         clean_text(rid, 60))
        return sent

    def run_forever(self, sleep=time.sleep):
        delay = self._config.poll_seconds
        while True:
            try:
                self.poll_once()
                delay = self._config.poll_seconds
            except GatewayError as e:
                log.warning("%s; retry in %ss", e, int(delay))
                sleep(delay)
                delay = min(300, delay * 2)
                continue
            sleep(self._config.poll_seconds)


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = Config.from_env()
    except ConfigError as e:
        raise SystemExit(f"email_alerts: {e}") from None
    gateway = GatewayClient(config.gateway_url, config.approval_key)
    alerter = EmailAlerter(config, gateway, SmtpSender(config))
    log.info("email alerts polling gateway on loopback")
    alerter.run_forever()


if __name__ == "__main__":
    main()
