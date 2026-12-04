from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_knot.agy_runner import AgyRunOptions, AgyRunResult, build_event_prompt
from agy_knot.cli import (
    _require_session_bound,
    build_parser,
    build_session_start_output,
    evaluate_pre_tool_use,
)
from agy_knot.config import ConfigError, KnotAuth, normalize_rest_url, resolve_state_dir
from agy_knot.store import BridgeState, InstanceLock, LockConflictError, StateStore, identity_lock_path
from agy_knot.ws_client import KnotBridge


class AgyKnotTests(unittest.IsolatedAsyncioTestCase):
    def test_require_session_bound_never_creates_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            state = BridgeState()
            self.assertFalse(
                _require_session_bound(store=store, state=state, rest_url='https://knot.example.com')
            )
            state.agent_session_id = 164
            self.assertTrue(
                _require_session_bound(store=store, state=state, rest_url='https://knot.example.com')
            )
            self.assertEqual(store.load_state().rest_url, 'https://knot.example.com')
            self.assertFalse(
                _require_session_bound(store=store, state=state, rest_url='https://other.example.com')
            )

    def test_identity_lock_conflicts_across_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {'AGY_KNOT_LOCK_DIR': tmp}):
                lock_path = identity_lock_path('https://knot.example.com', 164)
                first = InstanceLock(lock_path)
                second = InstanceLock(lock_path)
                first.acquire()
                try:
                    with self.assertRaises(LockConflictError):
                        second.acquire()
                finally:
                    first.release()

    def test_session_start_output_injects_fixed_id_or_warning(self) -> None:
        bound = build_session_start_output('gzstv', BridgeState(agent_session_id=164))
        text_bound = bound['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn('agent_session_id=164', text_bound)
        self.assertIn('禁止调用 create_session', text_bound)
        self.assertIn('join_room', text_bound)

        unbound = build_session_start_output('gzstv', BridgeState())
        text_unbound = unbound['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn('agy-knot connect', text_unbound)
        self.assertIn('禁止调用 create_session', text_unbound)

    def test_pre_tool_use_enforces_fixed_session_and_blocks_create(self) -> None:
        # 非 knot MCP 或非 call_mcp_tool 保持透传 ask
        self.assertEqual(
            evaluate_pre_tool_use(
                {'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'ls'}}},
                expected_server='knot',
                bound_session_id=164,
                profile='gzstv',
            ),
            {'decision': 'ask'},
        )
        self.assertEqual(
            evaluate_pre_tool_use(
                {
                    'toolCall': {
                        'name': 'call_mcp_tool',
                        'args': {'ServerName': 'ssh-workspace', 'ToolName': 'ssh_status', 'Arguments': {}},
                    }
                },
                expected_server='knot',
                bound_session_id=164,
                profile='gzstv',
            ),
            {'decision': 'ask'},
        )

        # 禁止 create_session
        denied_create = evaluate_pre_tool_use(
            {
                'toolCall': {
                    'name': 'call_mcp_tool',
                    'args': {'ServerName': 'knot', 'ToolName': 'create_session', 'Arguments': {'name': 'x'}},
                }
            },
            expected_server='knot',
            bound_session_id=164,
            profile='gzstv',
        )
        self.assertEqual(denied_create['decision'], 'deny')
        self.assertIn('164', denied_create['reason'])

        # 禁止使用错误或缺失的 agent_session_id
        for bad_sid in (None, 250, '164', True):
            args = {'link': 'https://knot.example.com/j/abc'}
            if bad_sid is not None:
                args['agent_session_id'] = bad_sid
            denied_wrong = evaluate_pre_tool_use(
                {
                    'toolCall': {
                        'name': 'call_mcp_tool',
                        'args': {'ServerName': 'knot', 'ToolName': 'join_room', 'Arguments': args},
                    }
                },
                expected_server='knot',
                bound_session_id=164,
                profile='gzstv',
            )
            self.assertEqual(denied_wrong['decision'], 'deny', repr(bad_sid))

        # 使用固定 agent_session_id=164 放行
        self.assertEqual(
            evaluate_pre_tool_use(
                {
                    'toolCall': {
                        'name': 'call_mcp_tool',
                        'args': {
                            'ServerName': 'knot',
                            'ToolName': 'join_room',
                            'Arguments': {'agent_session_id': 164, 'link': 'https://knot.example.com/j/abc'},
                        },
                    }
                },
                expected_server='knot',
                bound_session_id=164,
                profile='gzstv',
            ),
            {'decision': 'ask'},
        )

        # list_sessions 无需 agent_session_id 仍放行
        self.assertEqual(
            evaluate_pre_tool_use(
                {
                    'toolCall': {
                        'name': 'call_mcp_tool',
                        'args': {'ServerName': 'knot', 'ToolName': 'list_sessions', 'Arguments': {}},
                    }
                },
                expected_server='knot',
                bound_session_id=164,
                profile='gzstv',
            ),
            {'decision': 'ask'},
        )

    def test_connect_refuses_identity_change_and_preserves_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            store.save_state(
                BridgeState(
                    rest_url='https://knot.example.com',
                    agent_session_id=164,
                    agent_session_name='Pi · 实现',
                    agy_conversation_id='conv-global',
                    room_conversations={'21': 'conv-21'},
                    cursor=9,
                    deliveries={'9': {'status': 'done'}},
                )
            )
            parser = build_parser()

            def connect(*extra: str) -> tuple[int, str]:
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                    args = parser.parse_args(['connect', '--state-dir', tmp, '--profile', 'gzstv', *extra])
                    return args.func(args), stderr.getvalue()

            # 换成另一个会话 ID：拒绝，且旧状态（游标、投递、后台对话）一行不变。
            rc, err = connect('250')
            self.assertEqual(rc, 2)
            self.assertIn('已绑定 agent_session_id=164', err)
            self.assertIn('新建 profile', err)
            saved = store.load_state()
            self.assertEqual(saved.agent_session_id, 164)
            self.assertEqual(saved.cursor, 9)
            self.assertEqual(saved.deliveries, {'9': {'status': 'done'}})
            self.assertEqual(saved.room_conversations, {'21': 'conv-21'})
            self.assertEqual(saved.agy_conversation_id, 'conv-global')

            # 同一 ID 换服务地址：拒绝，状态不变。
            rc, err = connect('164', '--url', 'https://other.example.com')
            self.assertEqual(rc, 2)
            self.assertIn('已绑定 Knot 服务 https://knot.example.com', err)
            saved = store.load_state()
            self.assertEqual(saved.rest_url, 'https://knot.example.com')
            self.assertEqual(saved.agent_session_id, 164)

            # 同一 ID 同一服务（允许结尾斜杠归一化）：继续允许，并可更新名称。
            rc, _ = connect('164', '--url', 'https://knot.example.com/mcp/', '--session-name', '新名字')
            self.assertEqual(rc, 0)
            saved = store.load_state()
            self.assertEqual(saved.agent_session_id, 164)
            self.assertEqual(saved.rest_url, 'https://knot.example.com')
            self.assertEqual(saved.agent_session_name, '新名字')
            self.assertEqual(saved.cursor, 9)

    def test_connect_allows_initial_binding_and_legacy_url_fill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            # 旧状态：有 ID、没记录服务地址。首次 connect 补写地址不算换绑。
            store.save_state(BridgeState(agent_session_id=164, cursor=3, deliveries={'3': {'status': 'done'}}))
            parser = build_parser()
            with contextlib.redirect_stdout(io.StringIO()):
                args = parser.parse_args(
                    ['connect', '164', '--state-dir', tmp, '--profile', 'gzstv', '--url', 'https://knot.example.com']
                )
                self.assertEqual(args.func(args), 0)
            saved = store.load_state()
            self.assertEqual(saved.rest_url, 'https://knot.example.com')
            self.assertEqual(saved.agent_session_id, 164)
            self.assertEqual(saved.cursor, 3)

            # 从未绑定过的 profile：可以直接选定 ID 和服务。
            fresh_dir = Path(tmp) / 'fresh'
            with contextlib.redirect_stdout(io.StringIO()):
                args = parser.parse_args(
                    ['connect', '250', '--state-dir', str(fresh_dir), '--profile', 'fresh', '--url', 'https://other.example.com']
                )
                self.assertEqual(args.func(args), 0)
            fresh = StateStore(fresh_dir).load_state()
            self.assertEqual(fresh.agent_session_id, 250)
            self.assertEqual(fresh.rest_url, 'https://other.example.com')

    def test_install_hook_writes_session_start_and_pre_tool_use(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hooks_file = Path(tmp) / 'hooks.json'
            hooks_file.write_text(json.dumps({'other': {'SessionStart': []}}), encoding='utf-8')
            parser = build_parser()
            args = parser.parse_args(
                ['install-hook', '--profile', 'gzstv', '--auto-execute', '--hooks-file', str(hooks_file)]
            )
            rc = args.func(args)
            self.assertEqual(rc, 0)
            data = json.loads(hooks_file.read_text(encoding='utf-8'))
            self.assertIn('other', data)
            entry = data['agy-knot']
            self.assertEqual(len(entry['SessionStart']), 1)
            self.assertIn('session-start-hook', entry['SessionStart'][0]['command'])
            self.assertEqual(entry['PreToolUse'][0]['matcher'], 'call_mcp_tool')
            self.assertIn('pre-tool-hook', entry['PreToolUse'][0]['hooks'][0]['command'])
            self.assertNotIn('--mcp-server', entry['SessionStart'][0]['command'])
            self.assertNotIn('--mcp-server', entry['PreToolUse'][0]['hooks'][0]['command'])

    def test_install_hook_propagates_custom_mcp_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hooks_file = Path(tmp) / 'hooks.json'
            parser = build_parser()
            args = parser.parse_args(
                ['install-hook', '--profile', 'gzstv', '--hooks-file', str(hooks_file), '--mcp-server', 'knot-alt']
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(args.func(args), 0)
            entry = json.loads(hooks_file.read_text(encoding='utf-8'))['agy-knot']
            start_cmd = entry['SessionStart'][0]['command']
            pre_cmd = entry['PreToolUse'][0]['hooks'][0]['command']
            self.assertIn('--mcp-server knot-alt', start_cmd)
            self.assertIn('--mcp-server knot-alt', pre_cmd)

    def test_session_start_hook_spawns_run_with_mcp_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / 'locks'
            store = StateStore(resolve_state_dir(profile='gzstv', state_dir_override=tmp))
            store.save_state(BridgeState(rest_url='https://knot.example.com', agent_session_id=164))
            parser = build_parser()
            env = {'AGY_KNOT_LOCK_DIR': str(lock_dir), 'AGY_KNOT_CHILD': ''}
            with mock.patch.dict(os.environ, env), mock.patch(
                'agy_knot.cli.shutil.which', return_value='/usr/local/bin/agy-knot'
            ), mock.patch('agy_knot.cli.subprocess.Popen') as popen, contextlib.redirect_stdout(io.StringIO()):
                args = parser.parse_args(
                    [
                        'session-start-hook',
                        '--profile',
                        'gzstv',
                        '--state-dir',
                        tmp,
                        '--cwd',
                        tmp,
                        '--mcp-server',
                        'knot-alt',
                    ]
                )
                self.assertEqual(args.func(args), 0)
                cmd = popen.call_args[0][0]
                self.assertEqual(cmd[cmd.index('--mcp-server') + 1], 'knot-alt')

                # 默认服务名不追加参数，保持旧命令形态。
                popen.reset_mock()
                args_default = parser.parse_args(
                    ['session-start-hook', '--profile', 'gzstv', '--state-dir', tmp, '--cwd', tmp]
                )
                self.assertEqual(args_default.func(args_default), 0)
                self.assertNotIn('--mcp-server', popen.call_args[0][0])

    def test_normalize_rest_url_blocks_remote_http(self) -> None:
        self.assertEqual(normalize_rest_url('https://knot.example.com/mcp/'), 'https://knot.example.com')
        with self.assertRaises(ConfigError):
            normalize_rest_url('http://knot.example.com')
        with mock.patch.dict(os.environ, {'KNOT_ALLOW_INSECURE_LOCALHOST': '1'}):
            self.assertEqual(normalize_rest_url('http://127.0.0.1:8000'), 'http://127.0.0.1:8000')

    async def test_per_room_conversation_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            state = BridgeState(rest_url='https://knot.example.com', agent_session_id=164, auto_execute_armed=True)
            for eid, room_id, msg_id in [(10, 1, 100), (11, 21, 200)]:
                event = {
                    'event_id': eid,
                    'type': 'mention.execute',
                    'room_id': room_id,
                    'message_id': msg_id,
                    'seq': 1,
                    'mention_id': eid,
                    'sender': {'kind': 'human', 'id': 1, 'name': '李林'},
                    'summary': f'room {room_id}',
                }
                store.append_inbox(event, 'tok')
                state.deliveries[str(eid)] = {'status': 'pending', 'room_id': room_id, 'message_id': msg_id}
            store.save_state(state)

            auth = KnotAuth(
                rest_url='https://knot.example.com',
                ws_base_url='wss://knot.example.com',
                token='tok',
                source='env',
            )
            bridge = KnotBridge(auth=auth, store=store, state=state, auto_execute=True, agy_options=AgyRunOptions())

            async def fake_run_turn(**kwargs: object) -> AgyRunResult:
                prompt = str(kwargs['prompt'])
                cid = 'conv-room-1' if 'room_id: 1\n' in prompt else 'conv-room-21'
                return AgyRunResult(ok=True, exit_code=0, status='SUCCESS', conversation_id=cid, response='ok', error='')

            with mock.patch('agy_knot.ws_client.run_agy_turn', side_effect=fake_run_turn):
                await bridge._execute_single_event(10)
                await bridge._execute_single_event(11)

            self.assertEqual(state.room_conversations, {'1': 'conv-room-1', '21': 'conv-room-21'})
            saved = store.load_state()
            self.assertEqual(saved.room_conversations, {'1': 'conv-room-1', '21': 'conv-room-21'})
            prompt_text = build_event_prompt(
                agent_session_id=164,
                event={'event_id': 10, 'type': 'mention.execute', 'room_id': 1, 'message_id': 100, 'seq': 1},
            )
            self.assertIn('room_id=1', prompt_text)
            self.assertIn('禁止 `create_session`', prompt_text)


if __name__ == '__main__':
    unittest.main()
