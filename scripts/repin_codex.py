#!/usr/bin/env python3
"""Re-pin the installed Codex CLI for Disco Party after an upgrade.

Computes the CLI version, launcher and native Apple Silicon binary SHA-256
hashes, and the official experimental JSON schema bundle hash from the
installed Codex CLI, then writes codex_discord_bridge/codex_pins.json.

Fails closed (exit 2) when the ServerRequest method set changed or when any
protocol method required by the bridge disappeared; those changes require a
manual code review of codex_discord_bridge/appserver.py before re-pinning.

Usage:
  python3 scripts/repin_codex.py [--codex /opt/homebrew/bin/codex] [--check]
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codex_discord_bridge import codex_auth  # noqa: E402

PINS = ROOT / "codex_discord_bridge" / "codex_pins.json"
BRIDGE_CLIENT_METHODS = {
    "thread/start",
    "thread/resume",
    "turn/start",
    "turn/steer",
    "turn/interrupt",
    "hooks/list",
    "account/read",
    "model/list",
    "config/read",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schema_bundle_sha256(schema_root: Path) -> str:
    return codex_auth._schema_bundle_hash(schema_root)


def _extract_methods(schema_path: Path) -> set[str]:
    if not schema_path.is_file():
        return set()
    data = json.loads(schema_path.read_text(encoding="utf-8"))
    methods: set[str] = set()
    for variant in data.get("oneOf", []):
        props = variant.get("properties", {}) if isinstance(variant, dict) else {}
        method = props.get("method", {}) if isinstance(props, dict) else {}
        enum = method.get("enum")
        if isinstance(enum, list):
            methods.update(str(m) for m in enum)
        const = method.get("const")
        if isinstance(const, str):
            methods.add(const)
    return methods


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify or update Codex CLI pins")
    parser.add_argument("--codex", default="/opt/homebrew/bin/codex")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify whether the installed CLI matches codex_pins.json without writing",
    )
    args = parser.parse_args()

    codex = Path(args.codex)
    env = codex_auth.child_environment()
    version_proc = subprocess.run(
        [str(codex), "--version"],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if version_proc.returncode != 0 or not version_proc.stdout.strip():
        print("failed to read codex --version", file=sys.stderr)
        return 1
    version = version_proc.stdout.strip()
    launcher = codex.resolve(strict=True)
    native = (
        launcher.parents[1]
        / "node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex"
    )
    if not native.is_file():
        print(f"native binary not found: {native}", file=sys.stderr)
        return 1

    with TemporaryDirectory(prefix="discoparty-codex-schema-") as tmp:
        result = subprocess.run(
            [str(codex), "app-server", "generate-json-schema", "--experimental", "--out", tmp],
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            print("schema generation failed:", result.stderr[-500:], file=sys.stderr)
            return 1
        schema_root = Path(tmp)
        server_methods = _extract_methods(schema_root / "ServerRequest.json")
        client_methods = _extract_methods(schema_root / "ClientRequest.json")
        bundle_hash = _schema_bundle_sha256(schema_root)

    if server_methods != codex_auth.EXPECTED_SERVER_REQUEST_METHODS:
        added = sorted(server_methods - codex_auth.EXPECTED_SERVER_REQUEST_METHODS)
        removed = sorted(codex_auth.EXPECTED_SERVER_REQUEST_METHODS - server_methods)
        print(
            f"ServerRequest method set changed (added={added}, removed={removed}); "
            "review appserver.py before updating pins.",
            file=sys.stderr,
        )
        return 2
    missing_client = sorted(BRIDGE_CLIENT_METHODS - client_methods)
    if missing_client:
        print(
            f"Required bridge client methods missing: {missing_client}; "
            "review appserver.py before updating pins.",
            file=sys.stderr,
        )
        return 2

    current = json.loads(PINS.read_text(encoding="utf-8")) if PINS.is_file() else {}
    updated = {
        "version": version,
        "launcher_realpath": str(launcher),
        "launcher_sha256": _sha256(launcher),
        "native_realpath": str(native),
        "native_sha256": _sha256(native),
        "schema_bundle_sha256": bundle_hash,
        "reviewed_at": datetime.date.today().isoformat(),
        "review_note": (
            f"Re-pinned from {current.get('version', 'unknown')} by repin_codex.py; "
            "ServerRequest set and bridge client methods unchanged."
        ),
    }

    keys = (
        "version",
        "launcher_realpath",
        "launcher_sha256",
        "native_realpath",
        "native_sha256",
        "schema_bundle_sha256",
    )
    matches = all(current.get(k) == updated[k] for k in keys)
    if args.check:
        print("MATCH" if matches else f"DRIFT: installed={version}, pinned={current.get('version')}")
        return 0 if matches else 1

    PINS.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    print(f"Updated {PINS} to {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
