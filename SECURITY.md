# Security

Greybox is an in-development hackathon project. Treat it as a demo of the
approval-boundary design, not as production security software.

## Known limits

- **Audit log:** hash-chained and verified at startup against the separate
  `audit.log.head` file, so edits to `audit.log` alone (including tail
  deletion) are detected. Rewriting **both** files consistently recomputing
  the chain and head gets through — the attack tests demonstrate this.
- **Keys are all-or-nothing:** there are no per-user accounts. Only the
  model-planning endpoint is rate limited (10 calls/minute); submissions
  and key attempts are not, but pending approvals are capped
  (`MAX_PENDING`, default 20 — excess submissions are refused with 429
  before any rehearsal fork is created). Whoever holds the agent key can
  submit; whoever holds the approval key can approve, reject and roll
  back. Keep the approval key away from the agent and out of logs, shell
  history, chat and git.
- **Narrow action surface:** only `delete_rows` and `update_rows` on
  `orders`/`customers` filtered by `status`, with allowlisted values for
  updates and no raw SQL. That narrowness is intentional. The model
  planner still proposes only `delete_rows`. `POST /compare` (agent key
  only) rehearses exactly two such actions as alternatives under one
  group id; approving one removes the other, and if either rehearsal
  fails neither is kept.
- **Fingerprints detect change, they do not authenticate it:** the
  rehearsal-state check is a row count plus an MD5-based hash computed in
  SQL. It is not a signature.
- **Pending requests live in memory** and expire after 10 minutes
  (`APPROVAL_TTL_SECONDS`); rollback covers only the most recent applied
  request, and anything written after an approved delete is not carried
  over by a rollback.
- **Forks are hardened** (random password, network auth required, copied
  sessions ended, egress none) before any action runs on them, and the
  real database is never modified by a rehearsal.

- **Email alerts:** `email_alerts.py` is a second process that holds the
  approval key, so treat its host and environment like the gateway's. It
  talks to the gateway on loopback only and refuses a non-loopback
  gateway URL. The SMTP app password (for Gmail, an App Password, never
  the account password) belongs in Envi or your secret store, injected at
  run time, never committed or emailed. The recipient list
  (`ALERT_EMAIL_TO`) is effectively the approver registry: everyone on it
  is told a decision is needed, any of them may act with the shared
  approval key, and history does not identify which approver decided.
  The emailed link contains no key and approves nothing by itself.
- **One operation at a time:** a single lock is held through each
  rehearsal, so one submission blocks approvals, listings and history
  until it finishes.
- **Whole tables are loaded in memory** to build each report, so very
  large tables cost memory and time.

## Reporting a problem

Please report security problems privately first: open a GitHub issue
without sensitive details first, or contact MatrixTechTeam via the
repository owner page (<https://github.com/MatrixTechTeam/Rehearsal>),
so we can agree a safe way to share details.

Never include in a report: API keys, approval/agent/Gemini keys, virtax
state files, `.env` contents, or unredacted logs that might contain them.
Redact keys and private addresses; describe the route, inputs and observed
behaviour instead.
