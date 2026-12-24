import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { readFileSync } from "node:fs";

export default function deepseekBehavior(pi: ExtensionAPI) {
  pi.on("before_agent_start", (event, ctx) => {
    if (ctx.model?.provider !== "opencode-go" || ctx.model.id !== "deepseek-v4.1-flash") return;

    const rules = readFileSync(new URL("./instructions.md", import.meta.url), "utf8").trim();
    const child = process.env.PI_SUBAGENT_CHILD === "1" || /<active_agent name="[^"]+"\s*\/>/.test(event.systemPrompt);
    const reporting = child
      ? "子代理正常推进时保持静默。持续受阻、明显超出范围或需要决策时，及时联系主代理；无通信工具则返回已有结果和阻塞。"
      : "主代理多步骤任务开始时简述计划；重要阶段完成或约 5～8 轮有新进展时，简报结果和下一步。持续受阻或明显超出预期时主动说明，不重复空泛状态。";
    return { systemPrompt: [event.systemPrompt, rules, reporting].join("\n\n") };
  });
}
