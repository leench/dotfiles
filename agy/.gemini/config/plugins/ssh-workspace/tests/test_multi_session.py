#!/usr/bin/env python3
"""Unit tests for per-session isolation in ssh-workspace plugin."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = PLUGIN_ROOT / "server" / "ssh_mcp_server.py"
STATUSLINE_PATH = PLUGIN_ROOT / "server" / "statusline.py"
HOOK_PATH = PLUGIN_ROOT / "hooks" / "inject_session.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ssh_server = _load_module("ssh_mcp_server_under_test", SERVER_PATH)
inject_hook = _load_module("inject_session_under_test", HOOK_PATH)


class MultiSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ctrl_dir = Path(self._tmp.name) / "ctrl"
        self.aliases_file = Path(self._tmp.name) / "aliases.json"
        self._env = mock.patch.dict(
            os.environ,
            {
                "SSH_WORKSPACE_CONTROL_DIR": str(self.ctrl_dir),
                "SSH_WORKSPACE_ALIASES_FILE": str(self.aliases_file),
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _fake_ssh_for_connect(self, homes_by_host: dict[str, str]):
        calls: list[tuple[str, str]] = []

        def _run_ssh_text(host: str, remote_cmd: str, *, stdin_text=None, timeout=60):
            calls.append((host, remote_cmd))
            home = homes_by_host.get(host, "/home/user")
            if "uname -srm" in remote_cmd:
                # Extract target cwd from `cd -- <path> && pwd`
                cwd = home
                marker = "cd -- "
                if marker in remote_cmd:
                    rest = remote_cmd.split(marker, 1)[1].split(" && pwd", 1)[0].strip()
                    if rest == '"$HOME"':
                        cwd = home
                    elif rest.startswith('"$HOME"/'):
                        cwd = home + "/" + rest[len('"$HOME"/') :].strip("'")
                    else:
                        cwd = rest.strip("'")
                return 0, f"{home}\n{cwd}\nLinux 6.1 x86_64\n1\n", ""
            if "wc -l <" in remote_cmd:
                return 0, "1\nhello from " + host + "\n", ""
            if "find " in remote_cmd:
                return 0, f"{home}/file.txt\n", ""
            return 0, f"ok:{host}", ""

        return calls, _run_ssh_text

    def test_two_sessions_isolated_in_same_state(self) -> None:
        state = ssh_server.SshSessionState()
        calls, fake = self._fake_ssh_for_connect(
            {"host-a": "/home/alice", "host-b": "/home/bob"}
        )
        self.aliases_file.write_text(
            json.dumps(
                {
                    "proj-a": {"host": "host-a", "cwd": "/srv/app-a"},
                    "proj-b": {"host": "host-b", "cwd": "/srv/app-b"},
                }
            ),
            encoding="utf-8",
        )

        with mock.patch.object(state, "_run_ssh_text", side_effect=fake):
            out_a = state.connect("proj-a", session_id="conv-a")
            out_b = state.connect("proj-b", session_id="conv-b")
            self.assertIn("Session: conv-a", out_a)
            self.assertIn("Remote CWD: /srv/app-a", out_a)
            self.assertIn("Session: conv-b", out_b)
            self.assertIn("Remote CWD: /srv/app-b", out_b)

            exec_a = state.exec_cmd("pwd", session_id="conv-a")
            exec_b = state.exec_cmd("pwd", session_id="conv-b")
            self.assertIn("Host: host-a", exec_a)
            self.assertIn("CWD: /srv/app-a", exec_a)
            self.assertIn("Host: host-b", exec_b)
            self.assertIn("CWD: /srv/app-b", exec_b)

            ld_a = state.list_dir(".", session_id="conv-a")
            ld_b = state.list_dir(".", session_id="conv-b")
            self.assertIn("Directory: /srv/app-a (host=host-a", ld_a)
            self.assertIn("Directory: /srv/app-b (host=host-b", ld_b)

            rf_a = state.read_file("README.md", session_id="conv-a")
            rf_b = state.read_file("README.md", session_id="conv-b")
            self.assertIn("File: /srv/app-a/README.md", rf_a)
            self.assertIn("File: /srv/app-b/README.md", rf_b)

            lh_a = state.list_hosts(session_id="conv-a")
            lh_b = state.list_hosts(session_id="conv-b")
            self.assertIn("- proj-a -> host-a:/srv/app-a [connected]", lh_a)
            self.assertNotIn("proj-b -> host-b:/srv/app-b [connected]", lh_a)
            self.assertIn("- proj-b -> host-b:/srv/app-b [connected]", lh_b)
            self.assertNotIn("proj-a -> host-a:/srv/app-a [connected]", lh_b)

        with mock.patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=b"", stderr=b"Master running"
            ),
        ):
            st_a = state.status(session_id="conv-a")
            st_all = state.status(session_id="conv-a", all_sessions=True)
            self.assertIn("Host: host-a", st_a)
            self.assertIn("Remote CWD: /srv/app-a", st_a)
            self.assertIn("All sessions:", st_all)
            self.assertIn("conv-a: host-a (proj-a):/srv/app-a [active] [current]", st_all)
            self.assertIn("conv-b: host-b (proj-b):/srv/app-b [active]", st_all)

        self.assertTrue(any(h == "host-a" for h, _ in calls))
        self.assertTrue(any(h == "host-b" for h, _ in calls))

    def test_persistence_and_resume_across_instances(self) -> None:
        state1 = ssh_server.SshSessionState()
        _, fake = self._fake_ssh_for_connect({"host-a": "/home/alice"})
        with mock.patch.object(state1, "_run_ssh_text", side_effect=fake):
            state1.connect("host-a", cwd="/srv/alpha", session_id="conv-a")

        state2 = ssh_server.SshSessionState()
        with mock.patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=b"", stderr=b"Master running"
            ),
        ):
            st_a = state2.status(session_id="conv-a")
            st_new = state2.status(session_id="conv-unconnected")
        self.assertIn("Status: connected", st_a)
        self.assertIn("Host: host-a", st_a)
        self.assertIn("Remote CWD: /srv/alpha", st_a)
        self.assertIn("Status: disconnected", st_new)
        self.assertIn("conv-unconnected", st_new)

    def test_disconnect_keeps_control_master_while_other_session_alive(self) -> None:
        state = ssh_server.SshSessionState()
        _, fake = self._fake_ssh_for_connect({"shared-host": "/home/dev"})
        with mock.patch.object(state, "_run_ssh_text", side_effect=fake):
            state.connect("shared-host", cwd="/srv/one", session_id="conv-1")
            state.connect("shared-host", cwd="/srv/two", session_id="conv-2")

        exit_calls: list[list[str]] = []

        def _fake_subproc_run(cmd, **kwargs):
            exit_calls.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=b"", stderr=b"Exit request sent."
            )

        with mock.patch.object(subprocess, "run", side_effect=_fake_subproc_run):
            res1 = state.disconnect(session_id="conv-1")
            self.assertIn("Kept ControlMaster alive", res1)
            self.assertEqual(exit_calls, [])
            self.assertFalse(Path(ssh_server._session_state_path("conv-1")).exists())
            self.assertTrue(Path(ssh_server._session_state_path("conv-2")).exists())
            # conv-2 still connected
            self.assertIn("shared-host", state.status(session_id="conv-2"))

            exit_calls.clear()
            res2 = state.disconnect(session_id="conv-2")
            self.assertIn("Disconnected ControlMaster for 'shared-host'", res2)
            self.assertEqual(len(exit_calls), 1)
            self.assertIn("-O", exit_calls[0])
            self.assertIn("exit", exit_calls[0])
            self.assertFalse(Path(ssh_server._session_state_path("conv-2")).exists())

    def test_normalize_session_id_prevents_path_traversal(self) -> None:
        self.assertEqual(ssh_server._normalize_session_id(None), "default")
        self.assertEqual(ssh_server._normalize_session_id("   "), "default")
        self.assertEqual(ssh_server._normalize_session_id("../../etc/passwd"), "_.._etc_passwd")
        self.assertNotIn("/", ssh_server._normalize_session_id("a/b\\c"))
        self.assertNotIn("\\", ssh_server._normalize_session_id("a/b\\c"))
        self.assertFalse(ssh_server._normalize_session_id("...hidden").startswith("."))

    def test_statusline_scoped_by_conversation_id(self) -> None:
        sessions_dir = self.ctrl_dir / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        (sessions_dir / "conv-a.json").write_text(
            json.dumps(
                {
                    "session_id": "conv-a",
                    "host": "host-a",
                    "cwd": "/srv/a",
                    "alias": "proj-a",
                    "pid": 999999,
                }
            ),
            encoding="utf-8",
        )
        (sessions_dir / "conv-b.json").write_text(
            json.dumps(
                {
                    "session_id": "conv-b",
                    "host": "host-b",
                    "cwd": "/srv/b",
                    "alias": "",
                    "pid": 999999,
                }
            ),
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["SSH_WORKSPACE_CONTROL_DIR"] = str(self.ctrl_dir)

        def _run_statusline(stdin_text: str) -> str:
            proc = subprocess.run(
                [sys.executable, str(STATUSLINE_PATH)],
                input=stdin_text,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=True,
            )
            return proc.stdout

        out_a = _run_statusline(json.dumps({"conversation_id": "conv-a"}))
        self.assertIn("proj-a", out_a)
        self.assertIn("host-a", out_a)
        self.assertIn("/srv/a", out_a)

        out_b = _run_statusline(json.dumps({"session_id": "conv-b"}))
        self.assertIn("host-b", out_b)
        self.assertIn("/srv/b", out_b)
        self.assertNotIn("proj-a", out_b)

        out_c = _run_statusline(json.dumps({"conversation_id": "conv-c"}))
        self.assertEqual(out_c, "")

        out_empty = _run_statusline("")
        self.assertEqual(out_empty, "")

    def test_pre_tool_use_hook_injection(self) -> None:
        # Injects into call_mcp_tool when missing session_id while preserving existing args
        res = inject_hook.evaluate_pre_tool_use(
            {
                "conversationId": "conv-123",
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "ssh-workspace_ssh-workspace",
                        "ToolName": "ssh_connect",
                        "Arguments": {"host": "aliyun", "cwd": "/srv/app"},
                    },
                },
            }
        )
        self.assertEqual(
            res,
            {
                "decision": "allow",
                "overwrite": {
                    "Arguments": {
                        "host": "aliyun",
                        "cwd": "/srv/app",
                        "session_id": "conv-123",
                    }
                },
            },
        )

        # No-op when session_id is already provided
        res_existing = inject_hook.evaluate_pre_tool_use(
            {
                "conversationId": "conv-123",
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "ssh-workspace",
                        "ToolName": "ssh_status",
                        "Arguments": {"session_id": "custom-sid"},
                    },
                },
            }
        )
        self.assertEqual(res_existing, {})

        # No-op for unrelated MCP server (e.g. knot)
        res_knot = inject_hook.evaluate_pre_tool_use(
            {
                "conversationId": "conv-123",
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "knot",
                        "ToolName": "ssh_status",
                        "Arguments": {},
                    },
                },
            }
        )
        self.assertEqual(res_knot, {})

        # No-op for non-session tool (ssh_set_alias)
        res_alias = inject_hook.evaluate_pre_tool_use(
            {
                "conversationId": "conv-123",
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "ssh-workspace",
                        "ToolName": "ssh_set_alias",
                        "Arguments": {"name": "a", "host": "h", "cwd": "/"},
                    },
                },
            }
        )
        self.assertEqual(res_alias, {})

        # Injects for direct MCP tool call (exact or prefixed)
        res_direct = inject_hook.evaluate_pre_tool_use(
            {
                "conversationId": "conv-999",
                "toolCall": {
                    "name": "ssh_workspace_ssh_exec",
                    "args": {"command": "ls"},
                },
            }
        )
        self.assertEqual(
            res_direct,
            {
                "decision": "allow",
                "overwrite": {"session_id": "conv-999"},
            },
        )

    def test_jsonrpc_stdio_tools_schema(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        stdin_data = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(SERVER_PATH)],
            input=stdin_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        tools = {t["name"]: t for t in responses[1]["result"]["tools"]}
        expected_session_tools = {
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
        for name in expected_session_tools:
            self.assertIn(name, tools)
            props = tools[name]["inputSchema"]["properties"]
            self.assertIn("session_id", props, f"Missing session_id in {name}")
        self.assertIn("all_sessions", tools["ssh_status"]["inputSchema"]["properties"])


if __name__ == "__main__":
    unittest.main()
