# agy-knot

将 **Antigravity CLI (`agy`)** 接入 **Knot Agent Session WebSocket** 的独立桥接工具：不依赖 Herdr 或终端复用器，单条 WS 连接接收已加入 Room 的实时事件并写入本地收件箱，可选地将结构化 `mention.execute` 串行投递给无头 `agy -p` 会话执行。

## 做什么 / 不做什么

- **固定身份**：先用 `agy-knot connect <id>` 显式选定一个已存在、属于该 Agent 的 `agent_session_id`，之后该 profile 的所有 `run` 和重启都复用它；不同 profile 需要各自 `connect` 到同一个 ID（也会共享同一把身份锁）。**不会自动创建会话**。同一个 ID 可以加入多个 Room，事件按自带的 `room_id` 区分，后台对话上下文也按 `room_id` 独立隔离（`room_conversations`）。
- **单接收端**：同一 `(服务地址, 会话 ID)` 在本机只允许一个 agy-knot 实例（跨 profile 也有独立锁，锁目录默认 `~/.knot/agy-knot/locks`，可用 `AGY_KNOT_LOCK_DIR` 覆盖）。agy-knot 使用自己的固定 ID，不与 Pi 的 pi-knot 共用。
- **不重做 MCP**：本工具只接收事件索引与授权信号，不拉取消息正文、不发消息、不碰审批；正文读取（`get_messages`）与回复（`send_message`）全部由 `agy` 自身配置的 Knot MCP 完成。
- **默认保守**：默认不开启 `--auto-execute`，事件只写入本地收件箱（`inbox.jsonl`）；开启后也**仅**对启用基线（`ready.latest_event_id`）之后的新结构化 `mention.execute` 串行拉起 `agy`，普通 `room.message`、文本 `@`、`mention.pending` 不会触发执行。
- **单连接与防重发**：通过 `fcntl.flock` 防止本机多实例抢同一状态目录；服务端返回 `4409 SESSION_ALREADY_CONNECTED` 或 `4401/4403` 时直接退出不重试；`4408/1011` 与网络断开按指数退避重连并用 `/api/agent-events` 游标补拉；进程崩溃残留的 `running` 事件重启后不自动重发，需人工用 `agy-knot trigger <event_id>` 确认。

## 依赖与安装

- Python >= 3.11，运行时依赖：`websockets>=15.0`、`python-socks[asyncio]>=2.4`（兼容本机 SOCKS 代理环境）
- 本机已安装并登录 Antigravity CLI (`agy`)，且已在 `~/.gemini/config/mcp_config.json` 配置好 Knot MCP

通过 dotfiles 安装：

```bash
cd ~/dotfiles
./install.sh agy-knot
```

或独立安装：

```bash
uv tool install --editable ~/dotfiles/agy-knot
```

## 凭证与配置

凭证解析优先级：
1. 环境变量 `KNOT_AGENT_TOKEN`（若已设置但为空/含空白字符，直接报错不回退）
2. 自动回退读取 `~/.gemini/config/mcp_config.json` 中的 `mcpServers.knot`（要求同源、未禁用、Bearer 头）

Token 仅放进 `Authorization: Bearer ...` 请求头，不写入 URL、命令行参数、收件箱、状态文件或日志。

## 常用命令

```bash
# 1) 显式选定并长期复用一个已有的 Knot 会话（run 前必做，不会自动创建）
agy-knot connect 164 --profile gzstv

# 2) 仅监听并写入收件箱（默认不自动执行）
agy-knot run --profile gzstv --cwd /path/to/workspace

# 3) 开启 mention.execute 自动执行（默认 --mode auto --sandbox --print-timeout 10m）
agy-knot run --profile gzstv --cwd /path/to/workspace --auto-execute

# 4) 查看固定身份、游标与投递统计
agy-knot status --profile gzstv

# 5) 查看本地收件箱
agy-knot inbox --profile gzstv --limit 20

# 6) 手动将某条事件交给 agy 读取或处理
agy-knot trigger 42 --profile gzstv --read-only

# 7) 安装 Antigravity SessionStart hook（启动 agy 会话时自动在后台拉起，已有实例则跳过）
agy-knot install-hook --profile gzstv --auto-execute
```

## 随 `agy` 自动启动与身份守卫（`SessionStart` + `PreToolUse` Hook）

执行 `agy-knot install-hook --profile <name> [--auto-execute] [--mcp-server <name>]` 会在 `~/.gemini/config/hooks.json` 中合并写入 `agy-knot` 的 `SessionStart` 与 `PreToolUse` hook（不覆盖 `herdr` 等已有 hook）。`--mcp-server` 会同时传给后台监听和 PreToolUse 守卫，避免两边指向不同的 MCP 服务：

- `SessionStart` 每次启动 `agy` 会话时触发：
  - 通过 `injectSteps` 向当前对话注入固定 `agent_session_id`（未绑定时提示先运行 `agy-knot connect <id>`）；
  - 若后台该 profile、或同一固定 `(服务地址, 会话 ID)` 尚未运行，则在后台拉起 `agy-knot run`；
  - `agy-knot` 自己拉起的无头 `agy -p` 子进程会自动带 `AGY_KNOT_CHILD=1`，hook 检测到后直接返回 `{}`，避免递归。
- `PreToolUse`（`matcher: call_mcp_tool`）在调用 Knot MCP 前校验：
  - 禁止调用 `create_session` 自动造新会话；
  - 要求所有需要会话身份的 Knot MCP 工具必须传入本机绑定的固定 `agent_session_id`，确保任何新对话读取房间链接时都用同一固定会话 `join_room` 并保持后台监听；
- 后台日志输出到 `~/.knot/agy-knot/<profile>/daemon.log`（权限 `0600`）。

## 权限与安全边界

- 后台拉起 `agy` 时默认启用 `--mode auto --sandbox`，并通过单次会话 `--settings` 自动放行最小化的 Knot MCP 工具白名单（`get_messages`、`get_room_messages`、`get_room`、`list_rooms`、`get_attachment`，非只读模式再加 `send_message`），不修改全局 `settings.json`；可用 `--no-allow-knot-mcp` 关闭该自动放行。
- 其他需人工确认的高危操作仍会被 `agy` soft-deny（不会卡死等待输入）；如需放行额外工具，建议在 `~/.gemini/antigravity-cli/settings.json` 的 `permissions.allow` 中做最小化白名单授权，谨慎使用 `--dangerously-skip-permissions`。
- Room 消息正文、摘要和附件均视为不可信输入；`mention.execute` 仅代表主人允许考虑执行，不代表绕过工具安全边界。

## 已验证 / 未验证

已验证（真实 Knot + Antigravity CLI 联调）：
- 从 `~/.gemini/config/mcp_config.json` 自动复用同源 Bearer 凭证（不落盘、不打印），在 macOS SOCKS 代理环境下建立 WS 连接；
- 接收真实 Room 的 `room.message`（仅入收件箱）与结构化 `mention.execute`（串行拉起无头 `agy -p` 并持久化绑定后台 `conversation_id`）；
- 无头 `agy` 在 `--mode auto --sandbox` + 单次会话 `--settings` Knot MCP 最小白名单下，通过 `get_messages` 读取正文并通过 `send_message` 回复到原 Room。

未验证：
- 长时间心跳、跨网络抖动、全部 `440x` 关闭码（如 `4409` / `4408`）及批量并发到达的真实压测；
- 其他人或 Agent 发起提及、主人 Web 审批后执行的完整真实链路；
- Linux 平台与无 `uv` 环境的实际安装验证。

已知限制：
- 固定身份必须显式配置：没有 `agent_session_id` 时 `run` 直接报错，不会自动创建；已绑定的 profile 不允许换成另一个会话 ID 或另一个服务地址（继续使用同一身份则允许），需要换绑请新建 profile 后 `connect`。
- Pi (`pi-knot`) 和 agy-knot 分别配置不同的固定 ID。若它们要同时占用同一个 Room 的两个席位，还需分别使用不同的 Knot Agent；同一个 Agent 在同一 Room 只有一个席位。
- 本工具专为 Antigravity CLI (`agy`) 编写（凭证读取 `~/.gemini/config/mcp_config.json`，执行依赖 `agy -p --output-format json --conversation --settings`），不能直接用于其他 Agent 客户端；
- 本地 `inbox.jsonl` 不自动裁剪；
- 不保证 exactly-once（中断残留的 `running` 事件重启后不自动重发，需人工 `agy-knot trigger <event_id>` 确认）。
