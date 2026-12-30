---
name: ssh
description: >-
  Quick slash command for managing and connecting to remote SSH workspaces
  (/ssh <alias|host>, /ssh list, /ssh status, /ssh off, /ssh alias).
---

# /ssh Command Handler

Parse the arguments following `/ssh` and execute the matching `ssh-workspace` MCP tool immediately. Always pass `session_id` set to the current `Conversation ID` (from `<user_information>`) on session-scoped `ssh_*` calls so each conversation keeps its own remote workspace (the plugin's `PreToolUse` hook also injects it as a fallback). Keep responses concise.

## Argument Dispatch

- Empty or `list`:
  Call `ssh_list_hosts(session_id=<conversation_id>)` and show the available workspace aliases and `~/.ssh/config` hosts.
- `status`:
  Call `ssh_status(session_id=<conversation_id>)`.
- `status all`:
  Call `ssh_status(session_id=<conversation_id>, all_sessions=true)`.
- `off` or `disconnect`:
  Call `ssh_disconnect(session_id=<conversation_id>)`.
- `alias <name> <host> <cwd>`:
  Call `ssh_set_alias(name=name, host=host, cwd=cwd)`.
- `unalias <name>`:
  Call `ssh_remove_alias(name=name)`.
- `<target> [cwd]` (anything else, e.g. `my-project`, `devbox`, `devbox /srv/app`, `devbox:/srv/app`):
  Call `ssh_connect(host=target, cwd=optional_cwd, session_id=<conversation_id>)`. Once connected, report the connected host, alias (if any), session ID, and remote working directory.
