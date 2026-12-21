#!/usr/bin/env python3
"""Thread guard: no owner message ends in silence.

Uses the live Discord thread itself as the source of truth rather than relying
solely on local queue state:

- Typing indicator while a worker PID is running (`typing`).
- Exit check (`exit-check`): when a worker ends without posting a substantive
  reply, records a bounded restart candidate.
- Rolling lookback sweep (`sweep`, default 72 hours) across both active and
  recently archived registered threads regardless of stale registry status.
- Multi-message recovery: returns every unanswered owner message in the window,
  not only the last message.
- Error-stub filtering: treats rate-limit and expired-model stub posts as
  non-answers so dropped turns recover automatically.
- Configurable anti-cron-masking: automated scheduled broadcasts matching
  operator-configured regex patterns never mask an unanswered owner message.

Switches:
  DISCOPARTY_THREAD_GUARD_DISABLE=1  disable restarts and thread notices
  DISCOPARTY_TYPING=0                disable live typing heartbeats
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

NOTE_PREFIX = "Thread check:"

DEFAULT_NON_REPLY_PREFIXES: tuple[str, ...] = (
    NOTE_PREFIX,
    "Approved via button",
    "Verified live in",
    "Sent and verified",
)

DEFAULT_ERROR_STUB_RE = re.compile(
    r"(?i)(?:hit your limit|rate limit reached|usage limit|quota exceeded|"
    r"model .* unavailable|temporarily unavailable|worker stopped before replying|"
    r"request timed out before a reply)"
)

DISCORD_EPOCH_MS = 1420070400000


def snow_ts(snowflake: Any) -> float:
    """Decode a Discord snowflake ID into Unix epoch seconds."""
    try:
        return ((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def is_chat_message(msg: dict[str, Any]) -> bool:
    """Return True for normal chat messages (0) and replies (19); ignore renames (4) etc."""
    return msg.get("type") in (0, 19)


@dataclass(frozen=True)
class GuardPolicy:
    owner_user_id: str
    bot_user_id: str
    lookback_hours: float = 72.0
    grace_seconds: int = 600
    max_attempts: int = 2
    min_gap_seconds: int = 600
    non_reply_prefixes: tuple[str, ...] = DEFAULT_NON_REPLY_PREFIXES
    ignore_broadcast_patterns: tuple[re.Pattern[str], ...] = ()
    error_stub_pattern: re.Pattern[str] = DEFAULT_ERROR_STUB_RE


def is_error_stub_reply(msg: dict[str, Any], policy: GuardPolicy) -> bool:
    text = (msg.get("content") or "").strip()
    return bool(text and policy.error_stub_pattern.search(text))


def is_scheduled_broadcast(msg: dict[str, Any], policy: GuardPolicy) -> bool:
    """Return True when a bot post matches operator-configured automated broadcast patterns."""
    text = (msg.get("content") or "").strip()
    if not text or not policy.ignore_broadcast_patterns:
        return False
    return any(pattern.search(text) for pattern in policy.ignore_broadcast_patterns)


def is_bot_reply(msg: dict[str, Any], policy: GuardPolicy) -> bool:
    if not is_chat_message(msg):
        return False
    author = msg.get("author") or {}
    author_id = str(author.get("id") or "")
    if policy.bot_user_id:
        if author_id != policy.bot_user_id:
            return False
    elif not author.get("bot"):
        return False
    text = (msg.get("content") or "").strip()
    if not text:
        return bool(msg.get("attachments") or msg.get("embeds"))
    return not any(text.startswith(prefix) for prefix in policy.non_reply_prefixes)


def is_substantive_reply(msg: dict[str, Any], policy: GuardPolicy) -> bool:
    """A bot reply counts as substantive only if it is not a receipt, error stub, or cron broadcast."""
    return (
        is_bot_reply(msg, policy)
        and not is_error_stub_reply(msg, policy)
        and not is_scheduled_broadcast(msg, policy)
    )


def unanswered_in_window(
    messages: Sequence[dict[str, Any]],
    policy: GuardPolicy,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Return every unanswered owner message within the rolling lookback window.

    Walks chronologically so every owner message sent after the last substantive
    non-cron bot reply is surfaced, preventing silent drops and cron masking.
    """
    current = time.time() if now is None else float(now)
    floor_ts = current - policy.lookback_hours * 3600.0
    ordered = sorted(
        (m for m in messages if m.get("id") and is_chat_message(m)),
        key=lambda m: int(m["id"]),
    )
    last_substantive_id = 0
    for msg in ordered:
        if is_substantive_reply(msg, policy):
            last_substantive_id = max(last_substantive_id, int(msg["id"]))

    dropped: list[dict[str, Any]] = []
    for msg in ordered:
        mid = int(msg["id"])
        if mid <= last_substantive_id:
            continue
        if snow_ts(mid) < floor_ts:
            continue
        author = msg.get("author") or {}
        if str(author.get("id") or "") == policy.owner_user_id and not author.get("bot"):
            dropped.append(msg)
    return dropped


def mid_flight_messages(
    messages: Sequence[dict[str, Any]],
    *,
    owner_user_id: str,
    after_message_id: str | int,
) -> list[dict[str, Any]]:
    """Pre-send mid-flight check: return any owner message posted after after_message_id."""
    anchor = int(after_message_id)
    ordered = sorted(
        (m for m in messages if m.get("id") and is_chat_message(m)),
        key=lambda m: int(m["id"]),
    )
    newer: list[dict[str, Any]] = []
    for msg in ordered:
        mid = int(msg["id"])
        if mid <= anchor:
            continue
        author = msg.get("author") or {}
        if str(author.get("id") or "") == str(owner_user_id) and not author.get("bot"):
            newer.append(msg)
    return newer


def registered_thread_ids(registry_path: Path) -> list[str]:
    """Return all registered thread IDs regardless of stale status (active/working/archived/blocked)."""
    if not registry_path.is_file():
        return []
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    threads: list[str] = []
    if isinstance(data, dict):
        items = data.get("conversations", data.values())
        if isinstance(items, dict):
            items = items.values()
        for entry in items:
            if isinstance(entry, dict) and entry.get("discord_thread_id"):
                threads.append(str(entry["discord_thread_id"]))
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and entry.get("discord_thread_id"):
                threads.append(str(entry["discord_thread_id"]))
    return list(dict.fromkeys(threads))


def sweep_threads(
    thread_ids: Sequence[str],
    fetch_fn: Callable[[str], Sequence[dict[str, Any]] | None],
    policy: GuardPolicy,
    *,
    active_thread_ids: set[str] | None = None,
    state_path: Path | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Scan threads for unanswered owner messages eligible for bounded recovery."""
    current = time.time() if now is None else float(now)
    busy = active_thread_ids or set()
    state: dict[str, Any] = {}
    if state_path and state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}
    attempts_map = state.setdefault("attempts", {})
    findings: list[dict[str, Any]] = []

    for tid in thread_ids:
        if str(tid) in busy:
            continue
        msgs = fetch_fn(str(tid))
        if msgs is None:
            continue
        unanswered = unanswered_in_window(msgs, policy, now=current)
        if not unanswered:
            continue
        oldest_ts = snow_ts(unanswered[0]["id"])
        if current - oldest_ts < policy.grace_seconds:
            continue
        newest_id = str(unanswered[-1]["id"])
        rec = attempts_map.get(newest_id, {"count": 0, "last_at": 0.0})
        if rec["count"] >= policy.max_attempts:
            continue
        if current - float(rec.get("last_at", 0.0)) < policy.min_gap_seconds:
            continue
        findings.append(
            {
                "thread_id": str(tid),
                "unanswered_count": len(unanswered),
                "latest_message_id": newest_id,
                "messages": [
                    {
                        "id": str(m["id"]),
                        "content": str(m.get("content") or ""),
                    }
                    for m in unanswered
                ],
                "attempt": rec["count"] + 1,
            }
        )
        attempts_map[newest_id] = {"count": rec["count"] + 1, "last_at": current}

    if state_path is not None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return findings


def compile_patterns(raw_patterns: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pat) for pat in raw_patterns if pat)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Disco Party Thread Guard utilities")
    parser.add_argument(
        "--check-json",
        default="",
        help="Path to a JSON array of Discord messages to inspect for unanswered owner posts",
    )
    parser.add_argument("--owner-id", required=True, help="Configured owner Discord user ID")
    parser.add_argument("--bot-id", default="", help="Configured bot Discord user ID")
    parser.add_argument("--lookback-hours", type=float, default=72.0)
    parser.add_argument(
        "--ignore-broadcast",
        action="append",
        default=[],
        help="Regex matching automated scheduled broadcast messages that must not mask owner posts",
    )
    args = parser.parse_args(argv)
    if not args.check_json:
        raise SystemExit("--check-json is required")
    msgs = json.loads(Path(args.check_json).read_text(encoding="utf-8"))
    policy = GuardPolicy(
        owner_user_id=args.owner_id,
        bot_user_id=args.bot_id,
        lookback_hours=args.lookback_hours,
        ignore_broadcast_patterns=compile_patterns(args.ignore_broadcast),
    )
    result = unanswered_in_window(msgs, policy)
    print(json.dumps({"unanswered": result}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
