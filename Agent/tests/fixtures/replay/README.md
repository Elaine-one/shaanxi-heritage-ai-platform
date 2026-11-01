# 冻结回放夹具（8.2.d）

- `smoke.jsonl`：2026-11-01 以 `AGENT_REPLAY_MODE=record` 跑**真实用户快速旅程**
  （知识问答 + 出行意图，含 4 题批量卡）录制的模型/工具边界记录（脱敏后）。
- 格式：每行一条 JSON，`kind=model|tool`；model 含 `response`（content/tool_calls/
  usage），tool 含 `name/arguments/result`。
- 回放：`AGENT_REPLAY_MODE=replay AGENT_REPLAY_PATH=<file>`；模型响应按序回放，
  **写工具仍真实执行**（运行时三重排除）。已验证：provider 指向死端口时
  快速旅程 3/3 通过（零真实调用）。
- 冻结纪律：夹具一经冻结不得为提高通过率而改写响应；需要新场景时新增文件。
