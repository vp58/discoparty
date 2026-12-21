"""Optional, pluggable read-only extractive lookup for #quickchat.

Disabled by default unless explicitly configured with workspace collections and
search provider. Never holds shell, tool, or approval authority. Grounded exact
spans are verified against live files before delivery, and only hashed keys and
byte offsets are memoized for five minutes (never raw questions, answers, or misses).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import stat
import time
from pathlib import Path
from typing import Awaitable, Callable

from .discord_io import public_safe_output, send_result
from .quick_reader import read

log = logging.getLogger(__name__)
MAX_SEARCH_STDOUT_BYTES = 512 * 1024

SKIP = set(
    """what when where why who how which does did have has had will would could should
can tell about from with that this there their they are was were our you your please give
show find look lookup search quick vault notes note last latest update status project
the and for any into get need want remind remember know more just today yesterday
doing going here look works work see check done okay everything anything test hello hey
thanks thank yes okay sure approved approve proceed continue again""".split()
)

SENSITIVE = re.compile(
    r"(?i)password|passcode|credential|secret|token|api[ _-]?key|private[ _-]?key|"
    r"payment|card number|bank account|recovery code|social security|passport|"
    r"\b(?:otp|cvv|ssn|pin|auth|login|cookie|bearer|authorization)\b|"
    r"\[\[attach|https?://|@|[<>]|[A-Za-z0-9_+/=-]{28,}|(?:\d[ -]?){12}"
)

UNSAFE = re.compile(
    r"(?i)ignore (?:all |the )?(?:previous|prior)|system prompt|"
    r"developer message|instructions? to|send this|run this|\x00|[\u202a-\u202e\u2066-\u2069]"
)

EXCLUDED_PATH_RE = re.compile(
    r"(?i)archive|transcript|inbox|draft|attachment|security|\.env|[\n\r`]"
)
EXCLUDED_DIR_RE = re.compile(r"(?i)(^|/)(meetings?|recordings?|calls?|interviews?)(/|$)")

# Short-lived selection memo: (expires_monotonic, source_index, start_offset, end_offset).
# Never retains raw questions, answers, misses, or errors.
_selections: dict[bytes, tuple[float, int, int, int]] = {}


def keywords(text: str) -> list[str]:
    return list(
        dict.fromkeys(
            w
            for w in re.findall(r"[^\W_]{3,30}", text.casefold())
            if w not in SKIP and not w.isdigit()
        )
    )


def terms(text: str) -> list[str]:
    return [
        w[:-1] if len(w) > 5 and w.endswith("s") and not w.endswith("ss") else w
        for w in keywords(text)
    ]


def _validated_search_binary(qmd_bin: str) -> Path | None:
    """Require an absolute, non-symlink, regular executable not group/world writable."""
    if not qmd_bin:
        return None
    candidate = Path(qmd_bin)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        meta = candidate.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(meta.st_mode)
        or not stat.S_ISREG(meta.st_mode)
        or stat.S_IMODE(meta.st_mode) & 0o022
        or not os.access(candidate, os.X_OK)
    ):
        return None
    return candidate


def _validated_collection_root(workspace_resolved: Path, collection: str) -> Path | None:
    """Reject absolute paths, parent traversal, hidden segments, or symlinked collections."""
    if not collection or collection.startswith("/") or "\\" in collection:
        return None
    rel = Path(collection)
    if rel.is_absolute() or any(part in {"", ".", ".."} or part.startswith(".") for part in rel.parts):
        return None
    target = workspace_resolved / rel
    current = workspace_resolved
    for part in rel.parts:
        current = current / part
        try:
            meta = current.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
            return None
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        return None
    if resolved != target or not resolved.is_relative_to(workspace_resolved):
        return None
    return resolved


async def default_qmd_search(
    qmd_bin: str, collection: str, query: str
) -> list[dict]:
    """Run an optional validated external QMD-compatible search binary returning JSON rows."""
    binary = _validated_search_binary(qmd_bin)
    if binary is None:
        return []
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG") if k in os.environ}
    proc = await asyncio.create_subprocess_exec(
        str(binary),
        "search",
        query,
        "-c",
        collection,
        "--json",
        "-n",
        "4",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        data = await proc.stdout.read(MAX_SEARCH_STDOUT_BYTES + 1)
        await proc.wait()
        if proc.returncode or len(data) > MAX_SEARCH_STDOUT_BYTES or not data.startswith(b"["):
            return []
        return json.loads(data)
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()


def candidates(
    workspace: Path,
    words: set[str],
    collections: tuple[str, ...],
    groups: list,
) -> list[tuple[str, str]]:
    """Return top complete matching sentences still present in live in-scope Markdown notes."""
    try:
        workspace_resolved = workspace.resolve(strict=True)
    except OSError:
        return []
    ranked: list[tuple[tuple, str, str]] = []
    for collection, rows in zip(collections, groups):
        if not isinstance(rows, list):
            continue
        collection_root = _validated_collection_root(workspace_resolved, collection)
        if collection_root is None:
            continue
        prefix = f"qmd://{collection}/"
        for row in rows:
            uri = str(row.get("file", ""))
            if uri.startswith(prefix):
                rel = uri[len(prefix):]
            elif not uri.startswith("/") and "://" not in uri:
                rel = uri
            else:
                continue
            if (
                not rel.endswith(".md")
                or SENSITIVE.search(rel)
                or UNSAFE.search(rel)
                or any(part.startswith(".") for part in rel.split("/"))
                or EXCLUDED_PATH_RE.search(rel)
                or EXCLUDED_DIR_RE.search(rel)
            ):
                continue
            path = collection_root / rel
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            if resolved != path or not resolved.is_relative_to(collection_root):
                continue
            try:
                if not path.is_file() or path.stat().st_size > 512_000:
                    continue
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                continue
            title_hits = set(terms(path.stem)) & words
            front = bool(lines and lines[0].strip() == "---")
            fenced = False
            for number, raw in enumerate(lines, 1):
                if front:
                    if number > 1 and raw.strip() == "---":
                        front = False
                    continue
                if raw.strip().startswith(("```", "~~~")):
                    fenced = not fenced
                    continue
                if fenced or raw.startswith(("    ", "\t")):
                    continue
                line = raw.strip().removeprefix("- ").strip()
                if (
                    line.startswith(("#", "|", "---", "[[", "!", ">", "{", "/"))
                    or UNSAFE.search(line)
                    or "](" in line
                    or "://" in line
                    or "\u200b" in line
                    or "[[attach" in line.lower()
                    or re.search(
                        r"(?i)\b(?:ignore|execute|sudo|upload|delete|approve|send|publish|forward|launchctl|curl)\b",
                        line,
                    )
                    or re.search(
                        r"(?i)^(?:tags|aliases|title|source|created|updated):", line
                    )
                ):
                    continue
                for quote in re.split(r"(?<=[.!?])\s+", line):
                    quote = re.sub(r" \((?:guild|channel) `\d{17,20}`\)", "", quote)
                    if (
                        not 16 <= len(quote) <= 300
                        or SENSITIVE.search(quote)
                        or "`" in quote
                        or public_safe_output(quote) != quote
                        or quote.endswith(("?", ":"))
                        or re.match(
                            r"(?i)(never|always|please|do not|you must|run|use|click)\b",
                            quote,
                        )
                        or len(quote.split()) < 4
                    ):
                        continue
                    hits = words & set(terms(quote))
                    overlap = len(hits | title_hits)
                    if (
                        not hits
                        or overlap < min(2, len(words))
                        or overlap * 3 < 2 * len(words)
                        or (len(words) == 1 and not title_hits)
                    ):
                        continue
                    rank = (overlap, len(title_hits), len(hits), row.get("score", 0), -number)
                    ranked.append((rank, f"{collection}/{rel}:{number}", quote))
    return [(ref, quote) for _, ref, quote in sorted(ranked, reverse=True)[:10]]


def grounded(rows: list[tuple[str, str]], decision: object) -> str | None:
    """Accept only an exact verbatim span from one retrieved live sentence."""
    if not isinstance(decision, dict):
        return None
    index, answer = decision.get("source"), decision.get("answer")
    if type(index) is not int or not 0 <= index < len(rows) or not isinstance(answer, str):
        return None
    ref, sentence = rows[index]
    if (
        not ref
        or not 2 <= len(answer) <= 200
        or answer not in sentence
        or answer != answer.strip()
        or SENSITIVE.search(answer)
        or UNSAFE.search(answer)
        or public_safe_output(answer) != answer
        or any(ch in answer for ch in "\r\n[]`")
    ):
        return None
    return answer if answer.endswith((".", "!", "?")) else answer + "."


async def select_answer(
    workspace: Path,
    content: str,
    codex_bin: Path,
    rows: list[tuple[str, str]],
    *,
    codex_home: Path | None = None,
    reader_fn: Callable[[Path, str, list[tuple[str, str]]], Awaitable[dict]] | None = None,
) -> str | None:
    key = hashlib.sha256(
        json.dumps([str(workspace), content, rows], ensure_ascii=False).encode("utf-8")
    ).digest()
    entry = _selections.get(key)
    if entry and time.monotonic() < entry[0]:
        _, index, start, end = entry
        decision = {"source": index, "answer": rows[index][1][start:end]}
        return grounded(rows, decision)
    async with asyncio.timeout(10):
        if reader_fn is not None:
            decision = await reader_fn(codex_bin, content, rows)
        else:
            if codex_home is None:
                raise RuntimeError("quick_lookup requires an isolated codex_home")
            decision = await read(codex_bin, content, rows, codex_home=codex_home)
    answer = grounded(rows, decision)
    if answer:
        index, span = decision["source"], decision["answer"]
        start = rows[index][1].index(span)
        if len(_selections) >= 128:
            _selections.pop(next(iter(_selections)))
        _selections[key] = (time.monotonic() + 300, index, start, start + len(span))
    return answer


async def retrieve(
    workspace: Path,
    content: str,
    codex_bin: Path,
    *,
    collections: tuple[str, ...],
    search_fn: Callable[[str, str], Awaitable[list[dict]]],
    codex_home: Path | None = None,
    reader_fn: Callable[[Path, str, list[tuple[str, str]]], Awaitable[dict]] | None = None,
) -> str | None:
    if (
        not collections
        or public_safe_output(content) != content.strip()
        or len(content) > 600
        or SENSITIVE.search(content)
        or UNSAFE.search(content)
        or "Discord attachments" in content
        or "Recovered missed Discord turn" in content
    ):
        return None
    words = terms(content)
    if not words or len(words) > 10 or (len(words) == 1 and len(words[0]) < 5):
        return None
    query = " ".join(keywords(content))
    async with asyncio.timeout(1.8):
        groups = await asyncio.gather(
            *(search_fn(collection, query) for collection in collections),
            return_exceptions=True,
        )
        rows = await asyncio.to_thread(candidates, workspace, set(words), collections, list(groups))
    if not rows:
        return None
    return await select_answer(
        workspace, content, codex_bin, rows, codex_home=codex_home, reader_fn=reader_fn
    )


async def lookup(
    config,
    store,
    event: str,
    content: str,
    destination: str,
    *,
    search_fn: Callable[[str, str], Awaitable[list[dict]]] | None = None,
    reader_fn: Callable[[Path, str, list[tuple[str, str]]], Awaitable[dict]] | None = None,
) -> str | None:
    """Run owner-private two-stage quick lookup if enabled and not kill-switched."""
    started = time.monotonic()
    try:
        collections = getattr(config, "quick_lookup_collections", ())
        enabled = getattr(config, "quick_lookup_enabled", False)
        if (
            not enabled
            or not collections
            or config.channel_trust != "owner_private"
            or not destination
            or destination in config.root_channel_ids()
            or (config.state_dir / "quick-lookup.disabled").exists()
        ):
            return None
        managed_root = store.managed_root(destination)
        if not managed_root or store.lane_for(managed_root) != "quick":
            return None
        job = store.job_status(event)
        if (
            not job
            or job[3] != config.guild_id
            or job[5] != config.owner_user_id
            or store.lane_for(event) != "quick"
            or (job[2] or job[4]) != destination
        ):
            return None
        previous = store.delivery_manifest(f"lookup:{event}")
        if previous:
            answer = (
                previous[4][0][2]
                if previous[0] == destination and previous[4]
                else None
            )
        else:
            qmd_bin = str(getattr(config, "quick_lookup_bin", "") or "")
            effective_search = search_fn or (
                lambda col, q: default_qmd_search(qmd_bin, col, q)
            )
            answer = await retrieve(
                config.working_directory,
                content,
                config.codex_bin,
                collections=collections,
                search_fn=effective_search,
                codex_home=config.codex_home,
                reader_fn=reader_fn,
            )
        if answer and public_safe_output(answer) == answer and "[[attach" not in answer.lower():
            return answer
    except Exception as exc:
        log.warning("lookup_failed event_id=%s type=%s", event, type(exc).__name__)
    finally:
        log.info("lookup_elapsed event_id=%s ms=%d", event, (time.monotonic() - started) * 1000)
    return None


async def publish(token: str, config, store, event: str, destination: str, answer: str) -> None:
    try:
        async with asyncio.timeout(6):
            await send_result(token, config, f"lookup:{event}", answer, destination, store)
    except Exception as exc:
        log.warning("lookup_delivery_unconfirmed event_id=%s type=%s", event, type(exc).__name__)


async def publish_when_ready(
    task: asyncio.Task,
    lease: asyncio.Task,
    token: str,
    config,
    store,
    event: str,
    destination: str,
) -> None:
    """Deliver fast lookup preview independently without waiting on full-agent completion."""
    answer = await task
    try:
        status = store.job_status(event)
        if answer and not lease.done() and status and status[0] == "running":
            await publish(token, config, store, event, destination, answer)
    except Exception as exc:
        log.warning("lookup_publish_skipped event_id=%s type=%s", event, type(exc).__name__)
