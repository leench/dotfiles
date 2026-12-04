"""agy-knot 命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from typing import Any

from agy_knot import __version__
from agy_knot.agy_runner import AgyRunOptions, build_event_prompt, run_agy_turn
from agy_knot.config import DEFAULT_MCP_SERVER_NAME, ConfigError, resolve_auth, resolve_state_dir
from agy_knot.store import (
    BridgeState,
    InstanceLock,
    LockConflictError,
    StateStore,
    identity_lock_path,
)
from agy_knot.ws_client import KnotBridge

_SESSION_FREE_KNOT_TOOLS = frozenset({'list_sessions', 'list_integrations'})


def build_session_start_output(profile: str, state: BridgeState | None) -> dict[str, Any]:
    """生成 SessionStart hook 的系统提示注入载荷，让对话固定复用同一 Knot 会话。"""
    sid = state.agent_session_id if state is not None else None
    if sid is not None:
        message = (
            f'Knot 固定会话（profile={profile}）：本机长期复用唯一 agent_session_id={sid}；'
            '禁止调用 create_session 新建或更换会话。'
            f'调用 join_room、get_room_messages、get_messages、send_message、get_room、list_rooms 等所有 Knot MCP 工具时，必须固定传入 agent_session_id={sid}。'
            f'当用户要求读取或查看某个 Knot 房间链接时，请直接用 agent_session_id={sid} 调用 join_room 自动加入该房间并保持后台监听，然后再读取消息；不同房间各自保持独立监听，回复必须写回原房间。'
        )
    else:
        message = (
            f'Knot 固定会话未配置（profile={profile}）：当前尚未选定 agent_session_id。'
            '按固定会话规范，禁止调用 create_session 自动创建替代会话；'
            f'请提示用户先在终端运行 `agy-knot connect <agent_session_id> --profile {profile}` 选定一个已有会话。'
        )
    return {'injectSteps': [{'systemMessage': {'systemMessage': message}}]}


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    *,
    expected_server: str,
    bound_session_id: int | None,
    profile: str,
) -> dict[str, str]:
    """拦截 Knot MCP 工具调用：禁止 create_session，并强制使用固定的 agent_session_id。"""
    tool_call = payload.get('toolCall')
    if not isinstance(tool_call, dict) or tool_call.get('name') != 'call_mcp_tool':
        return {'decision': 'ask'}

    args = tool_call.get('args')
    if not isinstance(args, dict) or args.get('ServerName') != expected_server:
        return {'decision': 'ask'}

    mcp_tool = str(args.get('ToolName') or '').strip()
    raw_mcp_args = args.get('Arguments')
    mcp_args = raw_mcp_args if isinstance(raw_mcp_args, dict) else {}

    if mcp_tool == 'create_session':
        if bound_session_id is not None:
            return {
                'decision': 'deny',
                'reason': (
                    f'禁止新建 Knot 会话：本机已固定使用 agent_session_id={bound_session_id}（profile={profile}），'
                    '请直接用该会话调用 join_room、get_messages 或 send_message。'
                ),
            }
        return {
            'decision': 'deny',
            'reason': (
                f'禁止自动新建 Knot 会话（profile={profile} 未配置固定 ID）：'
                f'请先让用户运行 `agy-knot connect <agent_session_id> --profile {profile}` 选定已有会话。'
            ),
        }

    if mcp_tool in _SESSION_FREE_KNOT_TOOLS and 'agent_session_id' not in mcp_args:
        return {'decision': 'ask'}

    if bound_session_id is None:
        return {
            'decision': 'deny',
            'reason': (
                f'本机尚未绑定固定 Knot 会话（profile={profile}）：'
                f'请先让用户运行 `agy-knot connect <agent_session_id> --profile {profile}`，不要新建替代会话。'
            ),
        }

    raw_sid = mcp_args.get('agent_session_id')
    if not (isinstance(raw_sid, int) and not isinstance(raw_sid, bool) and raw_sid == bound_session_id):
        return {
            'decision': 'deny',
            'reason': (
                f'本机固定 Knot 会话为 agent_session_id={bound_session_id}（profile={profile}），'
                f'不能使用 agent_session_id={raw_sid!r}；请改用整数 {bound_session_id}。'
            ),
        }

    return {'decision': 'ask'}


def _require_session_bound(
    *,
    store: StateStore,
    state: BridgeState,
    rest_url: str,
) -> bool:
    """固定身份：必须先用 `agy-knot connect <id>` 显式选好会话，绝不自动创建。"""
    if state.agent_session_id is None:
        print(
            '未选择 Knot 会话：请先运行 `agy-knot connect <agent_session_id>` '
            '显式选定一个已存在、属于该 Agent 的会话。\n'
            '同一个 ID 会被后续所有 run 复用，也可以加入多个 Room；本工具不会自动创建会话。',
            file=sys.stderr,
        )
        return False
    if state.rest_url and state.rest_url != rest_url:
        print(
            f'当前状态目录绑定的是 {state.rest_url}（会话 {state.agent_session_id}），'
            f'与当前目标地址 {rest_url} 不一致；请改用正确的 --profile 或重新 connect。',
            file=sys.stderr,
        )
        return False
    if not state.rest_url:
        state.rest_url = rest_url
        store.save_state(state)
    return True


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        auth = resolve_auth(rest_url_override=args.url, server_name=args.mcp_server)
    except ConfigError as exc:
        print(f'配置错误：{exc}', file=sys.stderr)
        return 2

    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)

    try:
        lock = InstanceLock(store.lock_path)
        lock.acquire()
    except LockConflictError as exc:
        print(str(exc), file=sys.stderr)
        return 5

    identity_lock: InstanceLock | None = None
    try:
        state = store.load_state()
        if args.conversation:
            state.agy_conversation_id = args.conversation.strip()
            store.save_state(state)

        if not _require_session_bound(store=store, state=state, rest_url=auth.rest_url):
            return 2

        # 同一固定 ID 在本机只允许一个自动处理端：不同 profile 绑定同一 ID 时也要互斥。
        # 注意：Pi 端使用自己的目录锁，两端没有共同互斥机制；切换客户端必须先停旧端。
        identity_lock = InstanceLock(identity_lock_path(auth.rest_url, state.agent_session_id))
        try:
            identity_lock.acquire()
        except LockConflictError:
            print(
                f'固定 Knot 会话 {state.agent_session_id} 已被另一个 agy-knot 实例占用；'
                '请先停止旧端再启动新端。',
                file=sys.stderr,
            )
            return 5

        agy_options = AgyRunOptions(
            agy_bin=args.agy_bin,
            cwd=Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd(),
            mode=args.mode,
            sandbox=not args.no_sandbox,
            model=args.model or '',
            effort=args.effort or '',
            print_timeout=args.print_timeout,
            mcp_server=args.mcp_server,
            allow_knot_mcp=not args.no_allow_knot_mcp,
            dangerously_skip_permissions=args.dangerously_skip_permissions,
        )

        bridge = KnotBridge(
            auth=auth,
            store=store,
            state=state,
            auto_execute=args.auto_execute,
            agy_options=agy_options,
        )

        async def _runner() -> int:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, bridge.request_stop)
                except NotImplementedError:
                    pass
            return await bridge.run()

        return asyncio.run(_runner())
    finally:
        if identity_lock is not None:
            identity_lock.release()
        lock.release()


def _cmd_connect(args: argparse.Namespace) -> int:
    if args.session_id <= 0:
        print('Knot 会话 ID 必须是正整数', file=sys.stderr)
        return 2
    from agy_knot.config import normalize_rest_url

    try:
        target_url = normalize_rest_url(args.url) if args.url else ''
    except ConfigError as exc:
        print(f'配置错误：{exc}', file=sys.stderr)
        return 2
    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)
    with InstanceLock(store.lock_path):
        state = store.load_state()
        if state.agent_session_id is not None and state.agent_session_id != args.session_id:
            print(
                f'profile={args.profile} 已绑定 agent_session_id={state.agent_session_id}，拒绝改为 {args.session_id}：\n'
                '游标、待投递记录和房间后台对话都按当前身份保存，直接换 ID 会串用旧状态。\n'
                f'如需改用 {args.session_id}，请新建 profile：'
                f'agy-knot connect {args.session_id} --profile <新 profile>',
                file=sys.stderr,
            )
            return 2
        if target_url and state.rest_url and target_url != state.rest_url:
            bound_sid = state.agent_session_id if state.agent_session_id is not None else '<未绑定>'
            print(
                f'profile={args.profile} 已绑定 Knot 服务 {state.rest_url}（会话 {bound_sid}），'
                f'拒绝改为 {target_url}：\n'
                '同一个数字 ID 在不同服务上是不同身份，切换会串用旧状态的游标与收件箱。\n'
                f'如需使用 {target_url}，请新建 profile：'
                f'agy-knot connect {args.session_id} --url {target_url} --profile <新 profile>',
                file=sys.stderr,
            )
            return 2
        if target_url:
            # 旧状态可能没有记录服务地址：首次补写不算换绑。
            state.rest_url = target_url
        state.agent_session_id = args.session_id
        if args.session_name:
            state.agent_session_name = args.session_name
        if args.conversation is not None:
            state.agy_conversation_id = args.conversation.strip()
        store.save_state(state)
    print(
        f'已选择固定 Knot 会话 profile={args.profile} -> agent_session_id={state.agent_session_id} '
        f'(agy_conversation_id={state.agy_conversation_id or "<未绑定>"})\n'
        '后续 run 会一直复用这个 ID，不会自动创建或更换。'
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)
    state = store.load_state()
    inbox = store.read_inbox()
    counts: dict[str, int] = {}
    for info in state.deliveries.values():
        st = str(info.get('status', 'unknown'))
        counts[st] = counts.get(st, 0) + 1

    print(f'profile:             {args.profile}')
    print(f'state_dir:           {state_dir}')
    print(f'rest_url:            {state.rest_url or "<未初始化>"}')
    print(f'agent_session_id:    {state.agent_session_id if state.agent_session_id is not None else "<未绑定>"}')
    print(f'agent_session_name:  {state.agent_session_name or "-"}')
    print(f'agy_conversation_id: {state.agy_conversation_id or "<按房间自动绑定>"}')
    print(f'room_conversations:  {state.room_conversations or "{}"}')
    print(f'cursor:              {state.cursor}')
    print(f'auto_execute_armed:  {state.auto_execute_armed} (baseline={state.arm_baseline_event_id})')
    print(f'inbox_count:         {len(inbox)}')
    print(f'deliveries:          {counts or "{}"}')
    return 0


def _cmd_inbox(args: argparse.Namespace) -> int:
    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)
    state = store.load_state()
    items = store.read_inbox()
    if not items:
        print('收件箱为空。')
        return 0
    for item in items[-args.limit :]:
        eid = item.get('event_id')
        delivery = state.deliveries.get(str(eid), {}).get('status', '-')
        raw_sender = item.get('sender')
        sender = raw_sender if isinstance(raw_sender, dict) else {}
        print(
            f"event={eid:<6} {item.get('type', '')!s:16} delivery={delivery:8} "
            f"room={item.get('room_id')} msg={item.get('message_id')} #{item.get('seq')} "
            f"from={sender.get('kind', '')}:{sender.get('id', '')} summary={item.get('summary', '')!r}"
        )
    return 0


def _cmd_trigger(args: argparse.Namespace) -> int:
    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)
    state = store.load_state()
    if state.agent_session_id is None:
        print('尚未绑定 agent_session_id，请先运行 `agy-knot run` 或 `agy-knot connect <id>`。', file=sys.stderr)
        return 2

    event = store.find_inbox_event(args.event_id)
    if event is None:
        print(f'收件箱中未找到 event_id={args.event_id}。', file=sys.stderr)
        return 1

    # 默认：只有 mention.execute 才按执行触发，普通消息默认按只读总结触发
    read_only = args.read_only or (event.get('type') != 'mention.execute' and not args.force_execute)
    prompt = build_event_prompt(agent_session_id=state.agent_session_id, event=event, read_only=read_only)
    agy_options = AgyRunOptions(
        agy_bin=args.agy_bin,
        cwd=Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd(),
        mode=args.mode,
        sandbox=not args.no_sandbox,
        model=args.model or '',
        effort=args.effort or '',
        print_timeout=args.print_timeout,
        mcp_server=args.mcp_server,
        allow_knot_mcp=not args.no_allow_knot_mcp,
        dangerously_skip_permissions=args.dangerously_skip_permissions,
    )

    raw_room_id = event.get('room_id')
    room_key = str(raw_room_id) if raw_room_id is not None else ''
    conv_id = args.conversation or (
        state.room_conversations.get(room_key, '') if room_key else state.agy_conversation_id
    )
    result = asyncio.run(
        run_agy_turn(
            prompt=prompt,
            options=agy_options,
            conversation_id=conv_id,
            read_only=read_only,
        )
    )
    if result.conversation_id:
        if room_key:
            state.room_conversations.setdefault(room_key, result.conversation_id)
        elif not state.agy_conversation_id:
            state.agy_conversation_id = result.conversation_id
    state.deliveries[str(args.event_id)] = {
        'status': 'done' if result.ok else 'failed',
        'agy_status': result.status,
        'updated_at': int(time.time()),
        'error': result.error or '',
    }
    store.save_state(state)

    if result.response:
        print(result.response)
    if not result.ok:
        print(f'agy 执行失败（status={result.status}）：{result.error}', file=sys.stderr)
        return 1
    return 0


def _cmd_session_start_hook(args: argparse.Namespace) -> int:
    """供 Antigravity SessionStart hook 调用：注入固定 Knot 会话并在后台拉起监听。"""
    if os.environ.get('AGY_KNOT_CHILD') == '1':
        print('{}')
        return 0

    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    if cwd is None and not sys.stdin.isatty():
        try:
            payload = json.loads(sys.stdin.read() or '{}')
            if isinstance(payload, dict):
                workspaces = payload.get('workspacePaths')
                if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str):
                    cwd = Path(workspaces[0]).expanduser().resolve()
        except json.JSONDecodeError:
            pass
    if cwd is None:
        cwd = Path.cwd()

    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)

    try:
        state = store.load_state()
    except (OSError, json.JSONDecodeError, TypeError):
        # 状态文件损坏时不要卡住 agy 启动；交给后台 run 报错并写 daemon.log。
        state = None

    should_spawn = state is not None and state.agent_session_id is not None
    if should_spawn:
        # 非阻塞探测锁：若已有实例运行则直接跳过，不重复拉起
        probe_lock = InstanceLock(store.lock_path)
        try:
            probe_lock.acquire()
        except LockConflictError:
            should_spawn = False
        else:
            probe_lock.release()

    if should_spawn and state is not None and state.agent_session_id is not None and state.rest_url:
        # 另一个 profile 可能已经占用了同一个固定 ID：同样不重复拉起。
        probe_identity = InstanceLock(identity_lock_path(state.rest_url, state.agent_session_id))
        try:
            probe_identity.acquire()
        except LockConflictError:
            should_spawn = False
        else:
            probe_identity.release()

    if should_spawn:
        agy_knot_bin = shutil.which('agy-knot') or sys.argv[0]
        cmd = [agy_knot_bin, 'run', '--profile', args.profile, '--cwd', str(cwd)]
        if args.state_dir:
            cmd.extend(['--state-dir', args.state_dir])
        if args.auto_execute:
            cmd.append('--auto-execute')
        if args.no_sandbox:
            cmd.append('--no-sandbox')
        if args.mode != 'auto':
            cmd.extend(['--mode', args.mode])
        if args.mcp_server != DEFAULT_MCP_SERVER_NAME:
            cmd.extend(['--mcp-server', args.mcp_server])

        state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(state_dir, 0o700)
        except OSError:
            pass
        log_path = state_dir / 'daemon.log'
        fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as log_fp:
            subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=log_fp,
                start_new_session=True,
                close_fds=True,
            )

    print(json.dumps(build_session_start_output(args.profile, state), ensure_ascii=False))
    return 0


def _cmd_pre_tool_hook(args: argparse.Namespace) -> int:
    """供 Antigravity PreToolUse hook 调用：硬拦截错误的 Knot 会话身份或自动建会话。"""
    payload: dict[str, Any] = {}
    if not sys.stdin.isatty():
        try:
            raw = json.loads(sys.stdin.read() or '{}')
            if isinstance(raw, dict):
                payload = raw
        except json.JSONDecodeError:
            payload = {}

    state_dir = resolve_state_dir(profile=args.profile, state_dir_override=args.state_dir)
    store = StateStore(state_dir)
    bound_session_id: int | None = None
    try:
        bound_session_id = store.load_state().agent_session_id
    except (OSError, json.JSONDecodeError, TypeError):
        bound_session_id = None

    result = evaluate_pre_tool_use(
        payload,
        expected_server=args.mcp_server,
        bound_session_id=bound_session_id,
        profile=args.profile,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_install_hook(args: argparse.Namespace) -> int:
    """将 SessionStart 与 PreToolUse hook 安全合并写入 ~/.gemini/config/hooks.json（保留已有其他 hook）。"""
    hooks_path = Path(args.hooks_file).expanduser()
    hooks_data: dict[str, object] = {}
    if hooks_path.is_file():
        raw = json.loads(hooks_path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            print(f'hooks 文件根节点不是 JSON 对象：{hooks_path}', file=sys.stderr)
            return 2
        hooks_data = raw

    agy_knot_bin = shutil.which('agy-knot') or str(Path.home() / '.local' / 'bin' / 'agy-knot')
    start_parts = [agy_knot_bin, 'session-start-hook', '--profile', args.profile]
    if args.state_dir:
        start_parts.extend(['--state-dir', args.state_dir])
    if args.auto_execute:
        start_parts.append('--auto-execute')
    if args.no_sandbox:
        start_parts.append('--no-sandbox')
    if args.mode != 'auto':
        start_parts.extend(['--mode', args.mode])
    if args.mcp_server != DEFAULT_MCP_SERVER_NAME:
        start_parts.extend(['--mcp-server', args.mcp_server])

    pre_parts = [agy_knot_bin, 'pre-tool-hook', '--profile', args.profile]
    if args.state_dir:
        pre_parts.extend(['--state-dir', args.state_dir])
    if args.mcp_server != DEFAULT_MCP_SERVER_NAME:
        pre_parts.extend(['--mcp-server', args.mcp_server])

    hooks_data['agy-knot'] = {
        'SessionStart': [
            {
                'type': 'command',
                'command': shlex.join(start_parts),
                'timeout': 10,
            }
        ],
        'PreToolUse': [
            {
                'matcher': 'call_mcp_tool',
                'hooks': [
                    {
                        'type': 'command',
                        'command': shlex.join(pre_parts),
                        'timeout': 10,
                    }
                ],
            }
        ],
    }

    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=hooks_path.parent, prefix='.hooks-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fp:
            json.dump(hooks_data, fp, ensure_ascii=False, indent=2)
            fp.write('\n')
        os.replace(tmp_name, hooks_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    print(
        f'已写入 SessionStart 与 PreToolUse hook 到 {hooks_path} '
        f'（profile={args.profile} auto_execute={args.auto_execute}）'
    )
    return 0


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--profile', default='default', help='配置 profile 名（用于区分不同工作区/会话，默认 default）')
    parser.add_argument('--state-dir', default=None, help='覆盖状态目录（默认 ~/.knot/agy-knot/<profile>）')


def _add_agy_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--cwd', default=None, help='拉起 agy 时的工作目录（默认当前目录）')
    parser.add_argument('--conversation', default='', help='指定或绑定 agy conversation ID')
    parser.add_argument('--agy-bin', default='agy', help='agy 可执行文件路径（默认 agy）')
    parser.add_argument('--mode', default='auto', choices=('auto', 'accept-edits', 'plan'), help='agy 执行模式（默认 auto）')
    parser.add_argument('--no-sandbox', action='store_true', help='关闭 agy 终端沙盒（默认开启 --sandbox）')
    parser.add_argument('--model', default='', help='覆盖 agy 模型')
    parser.add_argument('--effort', default='', help='覆盖 agy 推理强度（low|medium|high|xhigh|max）')
    parser.add_argument('--print-timeout', default='10m', help='单次 agy 执行超时（默认 10m）')
    parser.add_argument('--mcp-server', default='knot', help='mcp_config.json 中的 server 名称（默认 knot）')
    parser.add_argument(
        '--no-allow-knot-mcp',
        action='store_true',
        help='不通过 --settings 自动放行 Knot MCP 工具白名单（完全交由全局 settings.json 控制）',
    )
    parser.add_argument(
        '--dangerously-skip-permissions',
        action='store_true',
        help='高危：跳过 agy 全部工具权限检查（默认关闭）',
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='agy-knot',
        description='Antigravity CLI (agy) 的 Knot Agent Session WS 实时订阅与执行桥接',
    )
    parser.add_argument('-V', '--version', action='version', version=f'agy-knot {__version__}')
    sub = parser.add_subparsers(dest='command', required=True)

    p_run = sub.add_parser('run', help='连接 Knot WS 并持续监听事件')
    _add_common_flags(p_run)
    _add_agy_flags(p_run)
    p_run.add_argument('--url', default=None, help='Knot 基址（默认从 KNOT_REST_URL 或 mcp_config.json 读取）')
    p_run.add_argument(
        '--auto-execute',
        action='store_true',
        help='开启后自动将结构化 mention.execute（基线之后）串行交由 agy 处理',
    )
    p_run.set_defaults(func=_cmd_run)

    p_connect = sub.add_parser('connect', help='显式选定并长期复用一个已有的 Knot agent_session_id')
    _add_common_flags(p_connect)
    p_connect.add_argument('session_id', type=int, help='已创建的 Knot agent_session_id')
    p_connect.add_argument('--session-name', default='', help='可选：记录会话名称')
    p_connect.add_argument('--url', default=None, help='可选：记录 Knot 基址')
    p_connect.add_argument('--conversation', default=None, help='可选：同时绑定 agy conversation ID')
    p_connect.set_defaults(func=_cmd_connect)

    p_status = sub.add_parser('status', help='查看当前 profile 绑定与游标状态')
    _add_common_flags(p_status)
    p_status.set_defaults(func=_cmd_status)

    p_inbox = sub.add_parser('inbox', help='查看本地收件箱事件索引')
    _add_common_flags(p_inbox)
    p_inbox.add_argument('--limit', type=int, default=20, help='显示最近 N 条事件（默认 20）')
    p_inbox.set_defaults(func=_cmd_inbox)

    p_trigger = sub.add_parser('trigger', help='手动把收件箱中的某条事件交给 agy 处理')
    _add_common_flags(p_trigger)
    _add_agy_flags(p_trigger)
    p_trigger.add_argument('event_id', type=int, help='要处理的事件 ID')
    p_trigger.add_argument('--read-only', action='store_true', help='仅让 agy 读取并总结，不执行也不回复')
    p_trigger.add_argument('--force-execute', action='store_true', help='对非 mention.execute 事件强制按执行提示触发')
    p_trigger.set_defaults(func=_cmd_trigger)

    p_hook = sub.add_parser('session-start-hook', help='供 Antigravity SessionStart hook 调用的注入与后台自启入口')
    _add_common_flags(p_hook)
    p_hook.add_argument('--cwd', default=None, help='覆盖工作目录（默认取 hook stdin 的 workspacePaths[0]）')
    p_hook.add_argument('--auto-execute', action='store_true', help='后台拉起时开启 mention.execute 自动执行')
    p_hook.add_argument('--mode', default='auto', choices=('auto', 'accept-edits', 'plan'), help='agy 执行模式（默认 auto）')
    p_hook.add_argument('--no-sandbox', action='store_true', help='关闭 agy 终端沙盒')
    p_hook.add_argument(
        '--mcp-server', default=DEFAULT_MCP_SERVER_NAME, help='mcp_config.json 中的 server 名称（默认 knot）'
    )
    p_hook.set_defaults(func=_cmd_session_start_hook)

    p_pre_hook = sub.add_parser('pre-tool-hook', help='供 Antigravity PreToolUse hook 调用的 Knot MCP 身份守卫')
    _add_common_flags(p_pre_hook)
    p_pre_hook.add_argument('--mcp-server', default=DEFAULT_MCP_SERVER_NAME, help='mcp_config.json 中的 server 名称（默认 knot）')
    p_pre_hook.set_defaults(func=_cmd_pre_tool_hook)

    p_install_hook = sub.add_parser('install-hook', help='将 SessionStart 与 PreToolUse hook 写入 ~/.gemini/config/hooks.json')
    _add_common_flags(p_install_hook)
    p_install_hook.add_argument(
        '--hooks-file',
        default=str(Path.home() / '.gemini' / 'config' / 'hooks.json'),
        help='hooks.json 路径（默认 ~/.gemini/config/hooks.json）',
    )
    p_install_hook.add_argument('--auto-execute', action='store_true', help='自启时开启 mention.execute 自动执行')
    p_install_hook.add_argument('--mode', default='auto', choices=('auto', 'accept-edits', 'plan'), help='agy 执行模式（默认 auto）')
    p_install_hook.add_argument('--no-sandbox', action='store_true', help='关闭 agy 终端沙盒')
    p_install_hook.add_argument('--mcp-server', default=DEFAULT_MCP_SERVER_NAME, help='mcp_config.json 中的 server 名称（默认 knot）')
    p_install_hook.set_defaults(func=_cmd_install_hook)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == '__main__':
    raise SystemExit(main())
