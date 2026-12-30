#!/usr/bin/env python3
"""PreToolUse hook that auto-injects conversationId as session_id for ssh-workspace MCP tools."""

from __future__ import annotations

import json
import sys
from typing import Any

SESSION_SCOPED_TOOLS = frozenset(
    {
        "ssh_list_hosts",
        "ssh_connect",
        "ssh_status",
        "ssh_disconnect",
        "ssh_exec",
        "ssh_list_dir",
        "ssh_read_file",
        "ssh_write_file",
        "ssh_edit_file",
        "ssh_search",
    }
)


def _matches_session_tool(tool_name: str) -> bool:
    if tool_name in SESSION_SCOPED_TOOLS:
        return True
    return any(tool_name.endswith("_" + name) for name in SESSION_SCOPED_TOOLS)


def evaluate_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Return hook output JSON dict for a PreToolUse event."""
    if not isinstance(payload, dict):
        return {}

    conversation_id = str(payload.get("conversationId") or "").strip()
    if not conversation_id:
        return {}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}

    name = str(tool_call.get("name") or "").strip()
    args = tool_call.get("args")
    if not isinstance(args, dict):
        args = {}

    if name == "call_mcp_tool":
        server_name = str(args.get("ServerName") or "")
        mcp_tool = str(args.get("ToolName") or "")
        if "ssh-workspace" in server_name and mcp_tool in SESSION_SCOPED_TOOLS:
            inner = args.get("Arguments")
            if not isinstance(inner, dict):
                inner = {}
            if not str(inner.get("session_id") or "").strip():
                new_inner = dict(inner)
                new_inner["session_id"] = conversation_id
                return {
                    "decision": "allow",
                    "overwrite": {"Arguments": new_inner},
                }
        return {}

    if _matches_session_tool(name):
        if not str(args.get("session_id") or "").strip():
            return {
                "decision": "allow",
                "overwrite": {"session_id": conversation_id},
            }

    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        sys.stdout.write("{}\n")
        return 0

    result = evaluate_pre_tool_use(payload if isinstance(payload, dict) else {})
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
