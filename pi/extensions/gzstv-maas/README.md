# GZSTV MaaS

Pi 的独立 `gzstv-maas` Provider。仅注册已批准的 8 个编程模型，复用 Pi 原生 OpenAI Chat Completions、流式输出、Tool Calling 与 Token 用量记录。此扩展只负责模型接入，不查询平台账单或余额，也不运行性能基准。

## 凭据

在启动 Pi 的环境中设置 `GZSTV_MAAS_API_KEY`。扩展不写入、不打印、不提交密钥。

## 模型发现与离线回退

- 使用 Pi 原生 `refreshModels` 刷新模型目录，不另设定时器。
- 模型列表来自 `GET https://api.xyzc.net/api/v3/models`，严格与代码中的 8 个准确 ID 取交集。
- 成功刷新后通过 `context.publish({ persist })` 保存精简目录快照，仅含白名单 ID、上下文上限和输出上限。
- 网络、鉴权、格式异常时回退到上次有效快照；无有效快照时回退到内置的 8 模型配置。
- 取消信号直接传给 `fetch`；用户取消时抛回取消，不当作离线回退。
- 远端缺失的 `token_limits` 使用保守客户端上限。所有模型只声明已验证的文本输入；`reasoning` 只对已观察到返回思考内容的模型开启。
- 平台未提供单价及金额接口。模型定义里的零费用是元数据占位，不代表免费。Pi 会按原生机制将 Token 用量写入会话日志，可供外部工具读取；本插件不维护额外用量存储。

## 启用

源码位于 dotfiles，逐文件软链接由 `pi/sync.sh` 管理。当前本机链接到 `~/.pi/agent/extensions/gzstv-maas/`，新会话或 `/reload` 后可选择 `gzstv-maas/<model-id>`。

## 验证

```sh
node --test pi/extensions/gzstv-maas/index.test.mjs
```

隔离真实端点验证可使用临时 `--agent-dir` 和 `--extension`，避免改动日常配置：
`pi-bolt --agent-dir /tmp/example-agent --no-extensions --extension "$PWD/pi/extensions/gzstv-maas/index.ts" --list-models gzstv-maas`。
