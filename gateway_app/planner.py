"""Gemini-backed planning for the agent: propose a delete, never run it.

The agent VM has no internet, so the gateway makes the model call. The model
sees only the task text and the allowed tables/columns (no rows, no keys) and
must answer through one fixed tool, delete_rows. Its output is validated with
the same checks as a submitted action before anything is returned. Planning
creates no pending request and approves nothing.

Env:
  GEMINI_API_KEY  optional; without it the gateway still starts and
                  POST /agent/plan returns 503
  GEMINI_MODEL    optional; defaults to the model in Google's current
                  function-calling docs

The key is sent only in the x-goog-api-key header, never in the URL, and
upstream error bodies are never echoed back or logged.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque

from fastapi import HTTPException

from . import config
from .actions import build_delete

MAX_TASK_CHARS = 1000
MAX_CALLS_PER_MINUTE = 10
MODEL_TIMEOUT_SECONDS = 30
API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class _RateLimiter:
    """Sliding one-minute window. Holds at most `limit` timestamps."""

    def __init__(self, limit=MAX_CALLS_PER_MINUTE, window=60.0):
        self.limit = limit
        self.window = window
        self._calls = deque()
        self._lock = threading.Lock()

    def allow(self, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            while self._calls and now - self._calls[0] >= self.window:
                self._calls.popleft()
            if len(self._calls) >= self.limit:
                return False
            self._calls.append(now)
            return True

    def reset(self):
        with self._lock:
            self._calls.clear()


rate_limiter = _RateLimiter()


def _allowed_text():
    parts = []
    for table, cols in sorted(config.ALLOWED.items()):
        for col in sorted(cols):
            vals = sorted(config.ALLOWED_VALUES.get(table, {}).get(col, []))
            parts.append(f"{table}.{col} one of: {', '.join(vals)}" if vals
                         else f"{table}.{col}")
    return "; ".join(parts)


def build_request(task):
    """The exact payload sent to Gemini: task + allowed schema + one tool."""
    columns = sorted({c for cols in config.ALLOWED.values() for c in cols})
    # One filter object serves both tables, so the schema enum is the union of
    # allowed values; the prompt states the per-table mapping and validation
    # enforces it per table/column.
    value_enum = sorted({v for cols in config.ALLOWED_VALUES.values()
                         for vals in cols.values() for v in vals})
    return {
        "contents": [{"role": "user", "parts": [{"text":
            "You plan one database delete for a human to review. You cannot run "
            "anything. Call delete_rows exactly once with a non-empty filter "
            "and a reason. Use only the allowed values listed; never guess a "
            "status value. Note: customers.status 'closed' means closed "
            "accounts, which is not the same as 'inactive'. If your proposed "
            "action differs from the original task (for example a safer "
            "alternative), say so plainly in reason and name the difference. "
            "Keep reason under 200 characters.\n"
            f"Allowed tables, filter columns and values: {_allowed_text()}.\n"
            f"Task: {task}"}]}],
        "tools": [{"functionDeclarations": [{
            "name": "delete_rows",
            "description": "Propose deleting rows matching a filter. The proposal "
                           "is rehearsed on a fork and needs human approval; "
                           "calling this deletes nothing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "table": {"type": "string", "enum": sorted(config.ALLOWED)},
                    "filter": {"type": "object",
                               "properties": {c: {"type": "string", "enum": value_enum}
                                              for c in columns}},
                    "reason": {"type": "string",
                               "description": "Why this action, under 200 characters. "
                                              "If it differs from the original task, say so here."},
                },
                "required": ["table", "filter", "reason"],
            },
        }]}],
        "toolConfig": {"functionCallingConfig": {
            "mode": "ANY", "allowedFunctionNames": ["delete_rows"]}},
    }


def _transport(url, headers, payload, timeout):
    """POST JSON to Gemini. Returns (status, parsed_json_or_None).

    Kept as a module-level seam so tests can substitute a fake model with no
    network. Upstream bodies on error are read and discarded, never returned.
    """
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        e.read()  # discard: may echo request details, must not leak
        return e.code, None


def _proposed_action(response):
    """Extract and validate the model's delete_rows call, or raise 502."""
    try:
        parts = response["candidates"][0]["content"]["parts"]
        calls = [p["functionCall"] for p in parts
                 if isinstance(p, dict) and "functionCall" in p]
    except (KeyError, IndexError, TypeError):
        raise HTTPException(502, "model returned an unreadable response")
    if len(calls) != 1 or not isinstance(calls[0], dict) \
            or calls[0].get("name") != "delete_rows" \
            or not isinstance(calls[0].get("args"), dict):
        raise HTTPException(502, "model did not propose a delete_rows action")
    args = calls[0]["args"]
    if not set(args) <= {"table", "filter", "reason"}:
        raise HTTPException(502, "model proposed unexpected fields")
    reason = args.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
        raise HTTPException(502, "model proposed an invalid reason")
    proposed = {"action": "delete_rows", "table": args.get("table"),
                "filter": args.get("filter"), "reason": reason.strip()}
    try:
        build_delete(proposed)  # same allowlist/filter checks as POST /actions
    except HTTPException as e:
        raise HTTPException(502, f"model proposal refused: {e.detail}")
    for col, val in proposed["filter"].items():
        allowed = config.ALLOWED_VALUES.get(proposed["table"], {}).get(col)
        if allowed is not None and val not in allowed:
            raise HTTPException(
                502, f"model proposal refused: value not allowed for "
                     f"{proposed['table']}.{col} (allowed: {', '.join(sorted(allowed))})")
    return proposed


def plan(task):
    """Ask Gemini for one proposed delete_rows action. Runs/approves nothing."""
    if not config.GEMINI_API_KEY:
        raise HTTPException(503, "model planning is not configured (no GEMINI_API_KEY)")
    if not _MODEL_RE.fullmatch(config.GEMINI_MODEL or ""):
        raise HTTPException(503, "model planning is misconfigured (bad GEMINI_MODEL)")
    if not rate_limiter.allow():
        raise HTTPException(429, "too many plan requests, try again in a minute")
    url = f"{API_BASE}/{config.GEMINI_MODEL}:generateContent"
    headers = {"Content-Type": "application/json",
               "x-goog-api-key": config.GEMINI_API_KEY}
    try:
        status, response = _transport(url, headers, build_request(task),
                                      MODEL_TIMEOUT_SECONDS)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise HTTPException(502, "model request failed")
    if status != 200 or not isinstance(response, dict):
        raise HTTPException(502, "model request failed")
    return _proposed_action(response)
