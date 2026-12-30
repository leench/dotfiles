#!/usr/bin/env python3
"""Antigravity CLI statusLine script for ssh-workspace."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Optional


def _normalize_session_id(session_id: Optional[str]) -> str:
    """Normalize a conversation/session ID to a safe filename stem."""
    raw = (session_id or "").strip()
    if not raw:
        return "default"
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    sanitized = sanitized.lstrip(".")[:128]
    return sanitized or "default"


def _control_dir() -> str:
    env_dir = (os.environ.get("SSH_WORKSPACE_CONTROL_DIR") or "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/agy-ssh-mcp-{uid}"


def main() -> int:
    try:
        raw_stdin = sys.stdin.read()
    except OSError:
        return 0

    if not raw_stdin.strip():
        return 0

    try:
        payload = json.loads(raw_stdin)
    except ValueError:
        return 0

    if not isinstance(payload, dict):
        return 0

    raw_sid = str(
        payload.get("conversation_id") or payload.get("session_id") or ""
    ).strip()
    if not raw_sid:
        return 0

    safe_sid = _normalize_session_id(raw_sid)
    state_path = os.path.join(_control_dir(), "sessions", f"{safe_sid}.json")

    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return 0

    if not isinstance(data, dict):
        return 0

    host = str(data.get("host") or "").strip()
    cwd = str(data.get("cwd") or "").strip()
    alias = str(data.get("alias") or "").strip()
    if not host or not cwd:
        return 0

    if alias:
        label = f"\033[1m{alias}\033[0m ({host})"
    else:
        label = f"\033[1m{host}\033[0m"
    sys.stdout.write(f"\033[36m[SSH]\033[0m {label}:{cwd}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
