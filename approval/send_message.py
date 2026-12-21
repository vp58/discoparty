#!/usr/bin/env python3
"""Send a message to a Discord channel via the configured bot token.

The token is loaded through Disco Party's narrow Keychain resolver and is never
placed in a curl command line.
"""

import argparse
import os
import re
import stat
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "conversations"))
from config import CONFIG  # noqa: E402
from discord_destination import validate_destination, validate_principal  # noqa: E402
from discord_http import DiscordPOSTAmbiguousError, json_request  # noqa: E402
from discord_secret import load_discord_token  # noqa: E402
from public_output import public_safe_output  # noqa: E402
import safe_files  # noqa: E402

CHANNEL_ALIASES = {
    "chat": CONFIG.discord.chat_channel_id,
    "errors": CONFIG.discord.errors_channel_id,
}
OWNER_MENTION = f"<@{CONFIG.discord.owner_user_id}>" if CONFIG.discord.owner_user_id else ""
SNOWFLAKE_RE = re.compile(r"^[1-9][0-9]{16,19}$")
INLINE_TEXT_EXTENSIONS = {".txt", ".md"}
CHUNK_LIMIT = 1900
MAX_INLINE_FILE_BYTES = 256 * 1024


def _read_regular_utf8_file(file_path: str) -> str:
    """Read a regular non-symlink UTF-8 file under MAX_INLINE_FILE_BYTES."""
    path = Path(file_path)
    try:
        meta = path.lstat()
    except OSError as exc:
        raise RuntimeError(f"message file unavailable: {file_path}") from exc
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
        raise RuntimeError("message file must be a regular non-symlink file")
    if meta.st_size > MAX_INLINE_FILE_BYTES:
        raise RuntimeError("message file exceeds maximum inline size")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            return handle.read(MAX_INLINE_FILE_BYTES + 1)
    except Exception:
        raise


def normalize_literal_newlines(text: str) -> str:
    """Convert escaped \\n sequences passed via shell flags into real newlines when no real newlines exist."""
    if "\n" not in text and "\\n" in text:
        return text.replace("\\n", "\n")
    return text


def split_message_chunks(content: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split long text cleanly under Discord's message cap while preserving fenced code blocks."""
    if len(content) <= limit:
        return [content]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    fence: str | None = None
    closing_overhead = 4  # "\n```"

    def flush() -> None:
        nonlocal current, current_len
        if not current:
            return
        body = "\n".join(current)
        if fence is not None:
            body += "\n```"
        chunks.append(body)
        if fence is not None:
            reopen = fence[: min(len(fence), 32)]
            current = [reopen]
            current_len = len(reopen) + 1
        else:
            current = []
            current_len = 0

    for raw_line in content.split("\n"):
        max_line = max(1, limit - closing_overhead - 36)
        parts = [raw_line] if len(raw_line) <= max_line else [
            raw_line[i : i + max_line] for i in range(0, len(raw_line), max_line)
        ]
        for line in parts:
            overhead = closing_overhead if fence is not None else 0
            if current and current_len + len(line) + 1 + overhead > limit:
                flush()
            current.append(line)
            current_len += len(line) + 1
            if line.strip().startswith("```"):
                fence = None if fence is not None else line.strip()[:32]
    flush()
    return [chunk for chunk in chunks if chunk.strip()]


def resolve_body_from_args(
    *,
    message: str = "",
    message_exchange_id: str = "",
    message_file: str = "",
    files: list[str] | None = None,
) -> tuple[str, list[str], bool]:
    """Resolve message body and remaining attachments.

    When a lone .txt or .md file is passed with no message text, inline its contents
    as the message body so Discord renders formatted prose instead of a raw .txt block.
    Returns (message_text, remaining_files, allow_chunking).
    """
    chosen = sum(bool(x) for x in (message, message_exchange_id, message_file))
    if chosen > 1:
        raise RuntimeError(
            "choose at most one of --message, --message-exchange-id, or --message-file"
        )
    remaining_files = list(files or [])
    if message_exchange_id:
        return safe_files.read("response", message_exchange_id, consume=False), remaining_files, False
    if message_file:
        return _read_regular_utf8_file(message_file), remaining_files, True
    if message:
        return normalize_literal_newlines(message), remaining_files, False
    if len(remaining_files) == 1:
        candidate = Path(remaining_files[0])
        if candidate.suffix.lower() in INLINE_TEXT_EXTENSIONS:
            return _read_regular_utf8_file(str(candidate)), [], True
    return "", remaining_files, False


def load_token():
    return load_discord_token()


def send_message(channel_id, content, token, max_retries=0, *, mention_owner=False):
    if max_retries != 0:
        raise ValueError(
            "Discord message POST retries are disabled because an unsuccessful "
            "response can have an ambiguous delivery outcome"
        )
    allowed_mentions = {"parse": []}
    if mention_owner:
        allowed_mentions["users"] = [CONFIG.discord.owner_user_id]
    payload_obj = {"content": content, "allowed_mentions": allowed_mentions}
    path = f"/channels/{channel_id}/messages"
    result = json_request(
        "POST", path, token, payload_obj, timeout=45, max_attempts=1
    )
    author = result.get("author")
    if (
        not SNOWFLAKE_RE.fullmatch(str(result.get("id") or ""))
        or str(result.get("channel_id") or "") != str(channel_id)
        or not isinstance(author, dict)
        or str(author.get("id") or "") != CONFIG.discord.bot_user_id
    ):
        raise DiscordPOSTAmbiguousError(
            "Discord message POST response could not be bound; do not retry automatically"
        )
    return result


def main():
    parser = argparse.ArgumentParser(description="Send a Discord message")
    parser.add_argument(
        "--channel-id",
        required=True,
        help="Discord channel id or configured alias (chat, errors)",
    )
    parser.add_argument("--message", default="", help="Message content")
    parser.add_argument(
        "--message-file",
        default="",
        help="Read message body from a local UTF-8 text file (auto-chunked if long)",
    )
    parser.add_argument(
        "--file",
        dest="files",
        action="append",
        default=[],
        help="Optional file path (a lone .txt or .md file with no message posts inline as body text)",
    )
    parser.add_argument(
        "--message-exchange-id",
        default="",
        help="Private response exchange ID allocated by conversations/safe_files.py",
    )
    parser.add_argument(
        "--mention-owner",
        action="store_true",
        help="Prepend the configured owner mention",
    )
    args = parser.parse_args()

    channel_id = CHANNEL_ALIASES.get(args.channel_id, args.channel_id)
    message, remaining_files, allow_chunking = resolve_body_from_args(
        message=args.message,
        message_exchange_id=args.message_exchange_id,
        message_file=args.message_file,
        files=args.files,
    )
    if remaining_files:
        raise RuntimeError(
            "binary/multi-file attachments are not supported by send_message.py; "
            "only a lone .txt or .md file with no message text is auto-inlined"
        )
    if not message:
        raise RuntimeError("Discord message must not be empty")
    message = public_safe_output(message, agent_name="Claude")
    if args.mention_owner:
        if not OWNER_MENTION:
            raise RuntimeError("owner_user_id is missing in config.toml")
        message = f"{OWNER_MENTION} {message}"
    if not allow_chunking and len(message) > 1900:
        raise RuntimeError("Discord message must contain 1 to 1900 characters")

    token = load_token()
    validate_principal(token)
    validate_destination(
        token,
        channel_id,
        allow_chat_root=channel_id == CONFIG.discord.chat_channel_id,
        allow_errors=channel_id == CONFIG.discord.errors_channel_id,
    )
    chunks = split_message_chunks(message, limit=CHUNK_LIMIT) if allow_chunking else [message]
    result = None
    for idx, chunk in enumerate(chunks):
        result = send_message(  # gitleaks:allow - variables are loaded at runtime; no literal credential.
            channel_id, chunk, token, mention_owner=(args.mention_owner and idx == 0)  # gitleaks:allow
        )

    msg_id = result.get("id", "unknown") if isinstance(result, dict) else "unknown"
    print(f"Sent to channel {channel_id}: {result.get('content', '') if isinstance(result, dict) else ''} (id: {msg_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
