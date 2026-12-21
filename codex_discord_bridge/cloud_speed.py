"""Optional owner-only workspace search hints and single tracked progress update."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Awaitable, Callable

from . import quick_lookup as q
from .discord_io import public_safe_output, send_result

log = logging.getLogger(__name__)
_cache: dict[tuple[Path, bytes], tuple[tuple | None, float, list]] = {}


def generation(index_path: Path | None = None) -> tuple | None:
    """Return inode/size/mtime tuple for the search index and WAL to invalidate cache cleanly."""
    target = index_path or (Path.home() / ".cache/qmd/index.sqlite")
    try:
        index_stat = target.stat()
        wal = Path(str(target) + "-wal")
        wal_stat = wal.stat() if wal.exists() else index_stat
        return (
            (index_stat.st_ino, index_stat.st_size, index_stat.st_mtime_ns),
            (wal_stat.st_ino, wal_stat.st_size, wal_stat.st_mtime_ns),
        )
    except OSError:
        return None


async def hits(
    workspace: Path,
    query: str,
    *,
    collections: tuple[str, ...],
    search_fn: Callable[[str, str], Awaitable[list[dict]]],
    index_path: Path | None = None,
) -> list:
    """Cache only ranked file paths for 60 seconds (max 64 keys); always re-read live files."""
    if not collections:
        return []
    key = (workspace, hashlib.sha256(query.encode("utf-8")).digest())
    stamp = generation(index_path)
    cached = _cache.get(key)
    if stamp and cached and cached[0] == stamp and cached[1] > time.monotonic():
        return cached[2]
    groups = await asyncio.gather(
        *(search_fn(collection, query) for collection in collections),
        return_exceptions=True,
    )
    if not all(isinstance(group, list) for group in groups):
        return []
    paths = [
        [{"file": r["file"], "score": r.get("score", 0)} for r in group[:4] if isinstance(r, dict) and "file" in r]
        for group in groups
    ]
    if stamp and any(paths) and stamp == generation(index_path):
        if len(_cache) >= 64:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (stamp, time.monotonic() + 60, paths)
    return paths


def managed(config, store, event: str, dest: str) -> bool:
    if config.channel_trust != "owner_private" or not dest or dest in config.root_channel_ids():
        return False
    root = store.managed_root(dest)
    job = store.job_status(event)
    return bool(
        root
        and job
        and job[0] == "running"
        and job[3] == config.guild_id
        and job[5] == config.owner_user_id
        and (job[2] or job[4]) == dest
        and store.lane_for(root) == store.lane_for(event) == "cloud"
    )


async def evidence(
    config,
    store,
    event: str,
    content: str,
    dest: str,
    *,
    search_fn: Callable[[str, str], Awaitable[list[dict]]] | None = None,
    index_path: Path | None = None,
) -> str | None:
    """Return up to three untrusted live workspace leads for owner-private cloud turns."""
    try:
        collections = getattr(config, "quick_lookup_collections", ())
        if (
            not getattr(config, "quick_lookup_enabled", False)
            or not collections
            or not managed(config, store, event, dest)
            or (config.state_dir / "quick-lookup.disabled").exists()
            or len(content) > 320
            or q.SENSITIVE.search(content)
            or q.UNSAFE.search(content)
            or public_safe_output(content) != content.strip()
            or not re.match(r"(?i)^(who|where|what|when|which|how|find|look up|recall)\b", content)
            or re.search(r"(?i)Discord attachments|\b(approve[d]?|send|delete|publish)\b", content)
        ):
            return None
        words = set(q.terms(content))
        if not 1 <= len(words) <= 10:
            return None
        qmd_bin = str(getattr(config, "quick_lookup_bin", "") or "")
        effective_search = search_fn or (
            lambda col, query: q.default_qmd_search(qmd_bin, col, query)
        )
        async with asyncio.timeout(1.8):
            groups = await hits(
                config.working_directory,
                " ".join(q.keywords(content)),
                collections=collections,
                search_fn=effective_search,
                index_path=index_path,
            )
            rows = await asyncio.to_thread(
                q.candidates, config.working_directory, words, collections, groups
            )
            if rows:
                text = json.dumps([list(row[:2]) for row in rows[:3]], ensure_ascii=False)
                if len(text) <= 1600 and public_safe_output(text) == text:
                    return text
    except Exception as exc:
        log.info("cloud_search_skipped type=%s", type(exc).__name__)
    return None


async def progress(
    token: str,
    config,
    store,
    event: str,
    dest: str,
    lease: asyncio.Task,
    owner: str,
    generation_id: int,
    text: str,
) -> None:
    """Post at most one separately tracked progress update for a running cloud turn."""
    try:
        key = f"progress:{event}"
        if (
            lease.done()
            or not managed(config, store, event, dest)
            or store.delivery_manifest(key)
            or not 25 <= len(text) <= 480
            or q.SENSITIVE.search(text)
            or q.UNSAFE.search(text)
            or public_safe_output(text) != text
            or not store.renew(event, owner, generation_id)
        ):
            return
        async with asyncio.timeout(4):
            await send_result(token, config, key, text, dest, store)
    except Exception as exc:
        log.info("cloud_update_skipped type=%s", type(exc).__name__)
