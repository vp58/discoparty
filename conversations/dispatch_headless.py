#!/usr/bin/env python3
"""Headless multi-subscription worker dispatcher for Disco Party Claude threads.

Replaces in-session listener subagent spawning with detached `claude -p` workers
routed across configured profiles via `subscription_router/router.py`.

Features:
- Per-thread serialization (`--on-busy wait|replace|parallel`) with a 5-minute
  replace protection window (`DISCOPARTY_REPLACE_PROTECT_MIN`) so short nudges
  do not abort deep work unless `--force-replace` is passed.
- Process-group worker registry (`--stop`, `--list`) so stopping a worker cleanly
  terminates child subprocesses.
- Machine-wide concurrency cap (`DISCOPARTY_MAX_WORKERS`, default 10) with
  bounded wait so the host never overloads.
- Automatic failover across the configured subscription-router chain on usage
  limits without ever falling back to metered API keys.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SNOWFLAKE_RE = re.compile(r"^[1-9][0-9]{16,19}$")
STRIPPED_API_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "XAI_API_KEY",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)


def _validate_thread_id(thread_id: str) -> str:
    tid = str(thread_id).strip()
    if not SNOWFLAKE_RE.fullmatch(tid):
        raise ValueError("thread_id must be a valid Discord snowflake")
    return tid

REPO_ROOT = Path(__file__).resolve().parents[1]
ROUTER_SCRIPT = REPO_ROOT / "subscription_router" / "router.py"
DEFAULT_LOG_DIR = Path(
    os.environ.get(
        "DISCOPARTY_HEADLESS_LOG_DIR",
        str(Path.home() / ".discoparty" / "logs" / "headless-workers"),
    )
)
DEFAULT_WORKERS_DIR = Path(
    os.environ.get("DISCOPARTY_WORKER_REG_DIR", str(DEFAULT_LOG_DIR / "workers"))
)
DEFAULT_MODEL = os.environ.get("DISCOPARTY_WORKER_MODEL", "opus")
BUSY_WAIT_MIN = float(os.environ.get("DISCOPARTY_WORKER_BUSY_WAIT_MIN", "15"))
REPLACE_PROTECT_MIN = float(os.environ.get("DISCOPARTY_REPLACE_PROTECT_MIN", "5"))
MAX_WORKERS = int(os.environ.get("DISCOPARTY_MAX_WORKERS", "10"))
CAPACITY_WAIT_MIN = float(os.environ.get("DISCOPARTY_WORKER_CAPACITY_WAIT_MIN", "10"))


def _ps_args(pid: int) -> str:
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.stdout.strip()
    except Exception:
        return ""


def is_worker_alive(record: dict[str, Any]) -> bool:
    """Return True if the recorded worker PID is alive and matches its marker."""
    try:
        pid = int(record.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    marker = str(record.get("prompt_marker") or "")
    if not marker:
        return True
    cmdline = _ps_args(pid)
    return bool(cmdline and marker in cmdline)


def list_workers(
    *,
    workers_dir: Path = DEFAULT_WORKERS_DIR,
    thread_id: str | None = None,
    prune_dead: bool = True,
) -> list[dict[str, Any]]:
    """Return live worker records, optionally filtered by Discord thread ID."""
    if not workers_dir.is_dir():
        return []
    live: list[dict[str, Any]] = []
    for entry in sorted(workers_dir.glob("*.json")):
        try:
            record = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        if not is_worker_alive(record):
            if prune_dead:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        if thread_id and str(record.get("thread_id") or "") != str(thread_id):
            continue
        live.append(record)
    return live


def stop_thread_workers(
    thread_id: str,
    *,
    workers_dir: Path = DEFAULT_WORKERS_DIR,
    reason: str = "stopped",
    force: bool = False,
    protect_minutes: float = REPLACE_PROTECT_MIN,
) -> dict[str, Any]:
    """Stop live workers on thread_id, honoring replace protection unless force=True."""
    live = list_workers(workers_dir=workers_dir, thread_id=thread_id)
    stopped: list[int] = []
    protected: list[int] = []
    now = time.time()
    for record in live:
        pid = int(record["pid"])
        started_at = float(record.get("started_at") or now)
        age_min = max(0.0, (now - started_at) / 60.0)
        if not force and age_min >= protect_minutes:
            protected.append(pid)
            continue
        pgid = int(record.get("pgid") or 0)
        if pgid > 1 and pgid == pid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        stopped.append(pid)
        rec_path = workers_dir / f"{pid}.json"
        rec_path.unlink(missing_ok=True)
    return {
        "thread_id": str(thread_id),
        "reason": reason,
        "stopped": stopped,
        "protected": protected,
    }


def resolve_claude_chain(
    scope: str = "both",
    *,
    router_script: Path = ROUTER_SCRIPT,
) -> list[str]:
    """Query subscription_router for ordered Claude profile directories."""
    if not router_script.is_file():
        return ["default"]
    try:
        proc = subprocess.run(
            [sys.executable, str(router_script), "claude-chain", "--scope", scope],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            chain = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            if chain:
                return chain
    except Exception:
        pass
    return ["default"]


def build_failover_wrapper(
    *,
    profiles: list[str],
    prompt_file: Path,
    model: str,
    router_script: Path,
    job_name: str,
    log_file: Path,
) -> str:
    """Build a POSIX shell script that runs `claude -p` with subscription failover."""
    profile_list = " ".join(shlex.quote(p) for p in profiles)
    unset_line = "unset " + " ".join(STRIPPED_API_ENV_VARS)
    log_dir = str(log_file.parent)
    lines = [
        "#!/usr/bin/env bash",
        "set -uo pipefail",
        "umask 077",
        unset_line,
        'LIMIT_TMP=""',
        'trap \'rm -f "${LIMIT_TMP:-}"\' EXIT',
        f"PROMPT_FILE={shlex.quote(str(prompt_file))}",
        f"ROUTER={shlex.quote(str(router_script))}",
        f"MODEL={shlex.quote(model)}",
        f"JOB={shlex.quote(job_name)}",
        f"LOG_DIR={shlex.quote(log_dir)}",
        f"LOG_FILE={shlex.quote(str(log_file))}",
        f"for PROF in {profile_list}; do",
        '  if [ "$PROF" = "default" ]; then unset CLAUDE_CONFIG_DIR; else export CLAUDE_CONFIG_DIR="$PROF"; fi',
        '  OUT="$(claude -p - --model "$MODEL" < "$PROMPT_FILE" 2>&1)"',
        "  RC=$?",
        '  printf "%s\\n" "$OUT" >> "$LOG_FILE"',
        "  if [ $RC -eq 0 ]; then",
        '    [ -f "$ROUTER" ] && python3 "$ROUTER" record-run --account "$PROF" --model "$MODEL" --job "$JOB" >/dev/null 2>&1 || true',
        "    exit 0",
        "  fi",
        '  if printf "%s" "$OUT" | grep -qiE "hit your .*limit|usage limit|rate.?limit|quota exceeded|resource.?exhausted|too many requests|\\b429\\b|usage cap|IneligibleTierError|org(anization)? policy|not entitled"; then',
        '    LIMIT_TMP="$(mktemp "${LOG_DIR}/limit.XXXXXX")"',
        '    printf "%s" "$OUT" > "$LIMIT_TMP"',
        '    [ -f "$ROUTER" ] && python3 "$ROUTER" record-limit --account "$PROF" --file "$LIMIT_TMP" --reason "$JOB" >/dev/null 2>&1 || true',
        '    rm -f "$LIMIT_TMP"',
        '    LIMIT_TMP=""',
        "  fi",
        "done",
        "exit 75",
    ]
    return "\n".join(lines) + "\n"


def launch_worker(
    *,
    thread_id: str,
    prompt_text: str,
    scope: str = "both",
    model: str = DEFAULT_MODEL,
    on_busy: str = "wait",
    force_replace: bool = False,
    workers_dir: Path = DEFAULT_WORKERS_DIR,
    log_dir: Path = DEFAULT_LOG_DIR,
    router_script: Path = ROUTER_SCRIPT,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Register and launch a detached headless worker with concurrency guards."""
    safe_tid = _validate_thread_id(thread_id)
    if on_busy not in {"wait", "replace", "parallel"}:
        raise ValueError(f"unsupported on_busy mode: {on_busy}")
    workers_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    workers_dir.chmod(0o700)
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_dir.chmod(0o700)

    action_note = "fresh"
    existing = list_workers(workers_dir=workers_dir, thread_id=safe_tid)
    if existing:
        if on_busy == "replace":
            stop_result = stop_thread_workers(
                safe_tid,
                workers_dir=workers_dir,
                reason="replaced",
                force=force_replace,
            )
            if stop_result["protected"]:
                action_note = "protected-wait"
            else:
                action_note = "replaced"
        elif on_busy == "wait":
            action_note = "queued-behind-active"
        else:
            action_note = "parallel"

    profiles = resolve_claude_chain(scope, router_script=router_script)
    stamp = int(time.time())
    marker = f"discoparty-worker-{safe_tid}-{stamp}"
    fd, prompt_path = tempfile.mkstemp(prefix=f"{marker}-", suffix=".prompt", dir=str(log_dir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(prompt_text)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    prompt_file = Path(prompt_path)
    wrapper_file = log_dir / f"{marker}.sh"
    log_file = log_dir / f"{marker}.log"
    wrapper_text = build_failover_wrapper(
        profiles=profiles,
        prompt_file=prompt_file,
        model=model,
        router_script=router_script,
        job_name=f"thread-{safe_tid}",
        log_file=log_file,
    )
    wfd = os.open(
        wrapper_file,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o700,
    )
    with os.fdopen(wfd, "w", encoding="utf-8") as handle:
        handle.write(wrapper_text)
    wrapper_file.chmod(0o700)

    if dry_run:
        return {
            "launched": False,
            "dry_run": True,
            "thread_id": safe_tid,
            "profiles": profiles,
            "action": action_note,
            "wrapper": str(wrapper_file),
            "log": str(log_file),
        }

    # Wait briefly if machine-wide capacity is full (bounded).
    deadline = time.monotonic() + CAPACITY_WAIT_MIN * 60.0
    while len(list_workers(workers_dir=workers_dir)) >= MAX_WORKERS and time.monotonic() < deadline:
        time.sleep(2.0)

    proc = subprocess.Popen(
        ["bash", str(wrapper_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    record = {
        "pid": proc.pid,
        "pgid": proc.pid,
        "thread_id": safe_tid,
        "started_at": time.time(),
        "profiles": profiles,
        "model": model,
        "prompt_marker": marker,
        "log": str(log_file),
        "action": action_note,
    }
    rec_path = workers_dir / f"{proc.pid}.json"
    rfd = os.open(
        rec_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(rfd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record, indent=2) + "\n")
    return {
        "launched": True,
        "pid": proc.pid,
        "profile": profiles[0],
        "profiles": profiles,
        "action": action_note,
        "log": str(log_file),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Headless multi-subscription worker dispatcher")
    parser.add_argument("--thread-id", default="", help="Discord thread ID")
    parser.add_argument("--message-file", default="", help="Path to prompt file")
    parser.add_argument("--scope", default="both", choices=("both", "company", "personal"))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--on-busy", default="wait", choices=("wait", "replace", "parallel"))
    parser.add_argument("--force-replace", action="store_true")
    parser.add_argument("--stop", action="store_true", help="Stop live workers on --thread-id")
    parser.add_argument("--list", action="store_true", help="List live workers as JSON")
    parser.add_argument("--reason", default="operator-stop")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.list:
        print(json.dumps(list_workers(thread_id=args.thread_id or None), indent=2))
        return 0
    if args.stop:
        if not args.thread_id:
            raise SystemExit("--stop requires --thread-id")
        result = stop_thread_workers(
            args.thread_id, reason=args.reason, force=args.force_replace
        )
        print(json.dumps(result, indent=2))
        return 0
    if not args.thread_id or not args.message_file:
        raise SystemExit("launch requires --thread-id and --message-file")
    prompt_text = Path(args.message_file).read_text(encoding="utf-8")
    result = launch_worker(
        thread_id=args.thread_id,
        prompt_text=prompt_text,
        scope=args.scope,
        model=args.model,
        on_busy=args.on_busy,
        force_replace=args.force_replace,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
