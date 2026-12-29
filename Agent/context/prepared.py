# -*- coding: utf-8 -*-
"""prepare_context 的可传投影句柄与指纹（prepare 与 step 双跑复用）。

一次模型步内 ``prepare_context``（context_step）与 ``step``（模型调用）
各自完整跑一遍三层投影（规划引导/静态核 → 会话窗口/摘要 → 技能资产/
执行历史）。定稿投影句柄把 prepare 的**定稿投影**传给 step：指纹与
当前状态一致时跳过第二次完整投影，直接到 provider 序列化。

fingerprint 定义（见 :func:`projection_fingerprint`）——对**投影输入**
（而非输出）做摘要，只含跨层不变的量：

- thread/run/actor/context_mode/task_key/guidance_mode（身份、任务域与
  任务引导声明——guidance_mode 决定规划 guidance 是否注入，属投影输入）；
- raw model_history 前缀（``[:raw_history_length]``）的规范 JSON SHA256
  （执行历史的唯一变化来源是工具结算，跨节点发生）；
- checkpoint 的投影相关键（``run_summary`` / ``active_summary_id``——
  压缩结果随 context_step 提交，force 压缩会改变它们 → 指纹失效）；
- ``read_execution_history`` 是否在 allowed_tools（Run 层恢复注记的
  投影分支条件）。

**不含**注记后缀（``model_history[raw_history_length:]``）：prepare 与
wrap 的动态注记（nudge/digest/save-window）天然不同，由
:func:`spliced_history` 精确处理——投影恒等分支（总字符量不超投影预算）
下，非 tool_exchange 注记原样通过，尾注拼接与全量重投影逐条相等。

stale 判据（任一命中 → 回退完整投影路径，行为与现状完全一致）：

- 无句柄（首次、context_step 命中阶段回执重放、恢复/新进程、fake 模型
  无 prepare_context）；
- 指纹不一致（跨步复用、force 压缩改写了 checkpoint、工具结算追加了
  历史等）；
- ``under_limit=False``（prepare 时历史超投影预算、已走省略/钉住分支；
  尾注差异可能改变省略决策，不保证精确等价 → 回退）；
- 尾注拼接后总字符量超投影预算（同上）。

句柄仅进程内传递（内核 ``KernelContext.prepared_context`` → wrap 装配
进 ``ModelRequest.prepared_projection``），**不落 checkpoint**；恢复后
自然 miss。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

from Agent.core.contracts.immutable import unfreeze_json

__all__ = ["PreparedContext", "projection_fingerprint", "spliced_history", "entries_size"]


def entries_size(entries) -> int:
    """投影条目的规范字符量（与 ``step_context.project_history`` 同口径）。"""
    return len(json.dumps(entries, ensure_ascii=False, separators=(",", ":")))


@dataclass(frozen=True)
class PreparedContext:
    """``prepare_context`` 的定稿投影句柄（仅进程内，不落 checkpoint）。

    ``request`` 是 prepare 链的最终投影 ``ModelRequest``（context 已含
    静态核/reminders/窗口/技能资产/运行摘要，model_history 已投影）；
    ``notes_suffix`` 是 prepare 请求 model_history 的注记后缀（供 step
    侧尾注拼接）；``under_limit`` 表示 prepare 时投影走了恒等分支。
    """

    request: Any
    fingerprint: str
    notes_suffix: tuple[Any, ...]
    under_limit: bool
    character_limit: int


def _entries_digest(entries) -> str:
    return hashlib.sha256(json.dumps(
        [unfreeze_json(entry) for entry in entries],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def projection_fingerprint(request, *, archive_reader: bool) -> str:
    """投影输入指纹（跨层不变量的规范 JSON SHA256；见模块 docstring）。"""
    checkpoint = (request.context_checkpoint
                  if isinstance(request.context_checkpoint, Mapping) else {})
    history = request.model_history
    raw_length = request.raw_history_length
    payload = {
        "thread_id": request.thread_id,
        "run_id": request.run_id,
        "actor_user_id": request.actor_user_id,
        "context_mode": request.context_mode,
        "task_key": request.task_key,
        "guidance_mode": request.guidance_mode,
        "raw_history_length": raw_length,
        "raw_history_digest": (
            _entries_digest(history[:raw_length])
            if history is not None and raw_length is not None else None),
        "checkpoint_run_summary": checkpoint.get("run_summary"),
        "checkpoint_active_summary_id": checkpoint.get("active_summary_id"),
        "archive_reader": bool(archive_reader),
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def spliced_history(prepared: PreparedContext, request) -> tuple | None:
    """把 step 请求的注记后缀拼接到 prepare 定稿历史上（恒等分支精确等价）。

    - 后缀与 prepare 完全一致 → 直接复用定稿历史；
    - 后缀不同且 ``|定稿历史−prepare后缀 + step后缀|`` 不超投影预算 →
      尾注拼接（非 tool_exchange 注记在投影恒等分支原样通过，与全量
      重投影逐条相等）；
    - 超预算 → ``None``（调用方回退完整投影路径）。
    """
    suffix = tuple(request.model_history[request.raw_history_length:])
    if suffix == prepared.notes_suffix:
        return prepared.request.model_history
    projected_history = prepared.request.model_history
    tail = tuple(projected_history[:len(projected_history) - len(prepared.notes_suffix)])
    if entries_size([*tail, *suffix]) > prepared.character_limit:
        return None
    return tail + suffix
