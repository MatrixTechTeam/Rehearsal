# Email alerts for approval requests

`email_alerts.py` is a separate process, outbound only. It polls the
gateway on loopback and sends a separate email to each approver per
new pending request, plain text with an HTML version, with a link to
the approval page. Approvers are never grouped together on one email. The email contains no key
and approves nothing by itself: the human opens the page, enters the
approval key there, and approves, rejects or rolls back on the page.
Open the link on your laptop with the ssh tunnel running.

The gateway and the approval page are unchanged. Standard library
only, no new dependency, no listening socket.

## Hosted sender: approvers only add their email

In the hosted Greybox deployment, the Greybox team operates
`email_alerts.py` and the sending Gmail account. Approvers and other
users only add their email address to `ALERT_EMAIL_TO`. They do not
create a Gmail App Password, provide an SMTP password, or configure
SMTP. The hosted sender sends each listed approver their own alert.

Self-hosters are different: if you run your own Greybox deployment
and your own `email_alerts.py`, you operate the sender and configure
your own SMTP account. The SMTP credential then belongs to you as the
operator. It is never supplied by approvers or other alert recipients.

## Recipients: add every approver

Alerts go only to the addresses in `ALERT_EMAIL_TO`. Anyone using
Greybox who wants to receive approval emails must add their own email
address to that list, comma-separated with the other approvers:

```text
ALERT_EMAIL_TO=you@example.com,teammate@example.com
```

Every listed approver gets their own separate copy for each new
pending request, addressed only to them. Any approver may act: whoever approves, rejects or rolls back
first wins, because approval is single-use. A second approver opening
the link later sees the request already decided, expired or
superseded. There is one shared approval key, so history shows that a
request was approved, not which approver approved it.

## Environment variables

These variables are set by whoever operates `email_alerts.py`: the
Greybox team in the hosted deployment, or the self-hoster in a
self-hosted deployment. Approvers only supply the email address that
the operator puts in `ALERT_EMAIL_TO`.

| Variable | Meaning |
| --- | --- |
| `APPROVAL_KEY` | Gateway approval key. Sent only to the gateway on loopback, as a header. Never printed, logged or emailed. |
| `APPROVAL_PAGE_URL` | Link put in the email, for example `http://127.0.0.1:5173/`. Must not contain the approval key. |
| `GATEWAY_URL` | Optional, default `http://127.0.0.1:9000`. Must be http on loopback (`127.0.0.1`); anything else refuses startup. |
| `SMTP_HOST` | Operator only. SMTP server hostname, for Gmail `smtp.gmail.com`. Approvers do not set this. |
| `SMTP_PORT` | Operator only. `465` (SSL) or `587` (STARTTLS). Both check certificates. |
| `SMTP_USERNAME` | Operator only. SMTP login, for Gmail the full sending Gmail address. |
| `SMTP_PASSWORD` | Operator only. SMTP password for the sending account. For Gmail this is that account's App Password, see below. Never printed or logged, and never supplied by approvers. |
| `SMTP_FROM` | Operator only. From address on the alert email. |
| `ALERT_EMAIL_TO` | Every approver who should receive alerts, comma-separated. Anyone who wants alerts must add their email here, or they receive nothing. This is the only email detail approvers supply. |
| `EMAIL_POLL_SECONDS` | Optional, default `5`, between 1 and 300. |

Missing or invalid settings refuse startup with a message naming the
variable, never printing its value.

## Self-hosted Gmail sender setup

This section is for the operator of a self-hosted deployment only.
Hosted Greybox approvers skip it: the Greybox team already operates
the sending Gmail account, and approvers only add their address to
`ALERT_EMAIL_TO`.

1. Use a dedicated Gmail account for sending alerts.
2. Turn on 2-Step Verification for that sending account, then create
   an App Password (Google Account, Security, App passwords). The
   normal account password will not work for SMTP.
3. Set `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587` (or `465`),
   `SMTP_USERNAME` to the sending Gmail address, `SMTP_PASSWORD` to
   its App Password, and `SMTP_FROM` to the same Gmail address.
4. Keep the App Password in your secret store (for example Envi) and
   inject it as an environment variable at run time. Never commit it,
   paste it into chat, or put it in the email. Do not ask approvers
   for an App Password or any SMTP credential.

## Run it

The operator runs it on the same host as the gateway (it must reach
the gateway on `127.0.0.1`), with the variables above set in the
environment:

```bash
python3 email_alerts.py
```

It polls `GET /actions` every `EMAIL_POLL_SECONDS`, emails each new
pending request once, and backs off when the gateway or SMTP is down.
A request is only marked sent after SMTP accepts it, so failures
retry without flooding duplicates.

## Limits

- Restarting the process re-sends alerts for still-pending requests,
  same as the Discord bot. Sent state is kept in memory only.
- The email is a notification, not a decision channel. Approving,
  rejecting and rolling back happen only on the approval page, with
  the approval key entered there.
- The agent's reason is untrusted text: it is stripped of control
  characters, truncated, and HTML-escaped in the HTML version.
- A brand new sending account can land in spam at first. Each approver
  marking the first alert "not spam" and adding the sending address to
  contacts trains their mailbox to keep later alerts in the inbox.
