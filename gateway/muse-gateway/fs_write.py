#!/usr/bin/env python3
"""Write a workspace file directly through Muse's gateway fs.write RPC.

This script is invoked by the desktop workbench with a private Netscape cookie
file exported from the account's Electron partition. The file is written with
the same Noise RPC the Muse web app uses, without sending anything to the
model. It prints only diagnostics on stdout and stores its structured result
in --result-file so other library output cannot corrupt the result.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from muse.client import MuseClient  # noqa: E402

MAX_READ_BYTES = 4 * 1024 * 1024
READ_CHUNK = 512 * 1024


async def rpc(client: MuseClient, path: str, payload: dict, timeout: float = 60.0):
    status, raw = await client.request(
        "POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=timeout,
    )
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        body = {"ok": False, "error": {"message": raw[:300].decode("utf-8", "replace")}}
    return status, body


async def read_existing(client: MuseClient, path: str) -> bytes | None:
    chunks = []
    total = 0
    offset = 0
    while True:
        status, body = await rpc(client, "/fs/read", {
            "path": path, "offset": offset, "len": READ_CHUNK,
        }, timeout=30)
        if status == 404:
            return None
        if status != 200 or not body.get("ok"):
            message = ((body.get("error") or {}).get("message") if isinstance(body, dict) else None) or f"HTTP {status}"
            if "not_found" in str(body).lower() or "not found" in str(message).lower():
                return None
            raise RuntimeError(f"fs.read failed: {message}")
        result = body.get("result") or {}
        encoded = result.get("data_base64") or ""
        chunk = base64.b64decode(encoded)
        declared = result.get("len")
        if isinstance(declared, int) and declared >= 0 and declared < len(chunk):
            chunk = chunk[:declared]
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_READ_BYTES:
            raise RuntimeError("existing file exceeds backup limit")
        offset += len(chunk)
        if result.get("eof") or len(chunk) == 0:
            break
    return b"".join(chunks)


async def write_text(client: MuseClient, path: str, text: str) -> dict:
    status, body = await rpc(client, "/fs/write", {
        "path": path,
        "text": text,
        "overwrite": True,
        "append": False,
        "create_parent": True,
    }, timeout=90)
    if status != 200 or not body.get("ok"):
        message = ((body.get("error") or {}).get("message") if isinstance(body, dict) else None) or f"HTTP {status}"
        raise RuntimeError(f"fs.write failed: {message}")
    return body.get("result") or {}


async def run(args) -> dict:
    content = Path(args.content_file).read_text(encoding="utf-8")
    expected = content.encode("utf-8")
    client = MuseClient(cookies_file=args.cookies)
    await client.connect()
    try:
        previous = await read_existing(client, args.path)
        if previous is not None:
            status, raw = await rpc(client, "/fs/stat", {"path": args.path}, timeout=30)
            if status == 200 and raw.get("ok"):
                size = (raw.get("result") or {}).get("size")
                if isinstance(size, int) and 0 <= size < len(previous):
                    # Drop the display-only home-file note before backing up.
                    previous = previous[-size:] if size else b""
        backup_written = False
        if previous is not None and args.backup and previous != expected:
            old_text = previous.decode("utf-8", "replace")
            await write_text(client, args.backup, old_text)
            backup_written = True
        result = await write_text(client, args.path, content)
        # Read the file back through the same RPC and verify exact bytes.
        current = await read_existing(client, args.path)
        # Some home files (including AGENTS.md) come back from fs.read with
        # a short display-only "About this file" note prepended. The stat
        # size and the actual suffix remain the real file bytes.
        if current is None or len(current) < len(expected) or not current.endswith(expected):
            raise RuntimeError("verification failed: file content does not match after write")
        status, raw = await rpc(client, "/fs/stat", {"path": args.path}, timeout=30)
        if status != 200 or not raw.get("ok"):
            raise RuntimeError("verification failed: fs.stat did not succeed")
        stat = raw.get("result") or {}
        if stat.get("size") != len(expected):
            raise RuntimeError("verification failed: file size does not match after write")
        return {
            "ok": True,
            "path": args.path,
            "bytes": len(expected),
            "previousBytes": None if previous is None else len(previous),
            "backup": args.backup if backup_written else None,
            "verified": True,
            "result": result,
        }
    finally:
        await client.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cookies", required=True)
    parser.add_argument("--content-file", required=True)
    parser.add_argument("--path", default="AGENTS.md")
    parser.add_argument("--backup", default="AGENTS.md.bak")
    parser.add_argument("--result-file", required=True)
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args))
        code = 0
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": str(exc)[:1200]}
        code = 1
    try:
        Path(args.result_file).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    print(json.dumps({"ok": bool(result.get("ok")), "error": result.get("error")}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
