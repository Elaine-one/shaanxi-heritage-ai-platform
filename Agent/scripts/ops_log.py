# -*- coding: utf-8 -*-
"""运维命令的运行留痕（append-only JSONL）。

定位：**不是遥测、不是业务真相源**。只记录运维命令自身的执行结果（命令名、
动作、计数、是否 applied），供事后回查"什么时候对图谱/知识库做了什么"。
真实业务真相仍在 MySQL / Neo4j 自身。

约定：

- 默认写入 ``Agent/logs/ops/<command>-YYYYMMDD.jsonl``（``Agent/logs`` 在
  ``.gitignore`` 的 ``logs/`` 覆盖内，不进版本控制）；可用 ``directory``
  参数覆盖（命令行暴露为 ``--log-dir``）；
- 追加写；**失败自兜底**（日志写不出来不得影响运维动作本身），失败返回
  ``None``；
- 调用方只传安全字段：命令名、动作、计数、路径、指纹前缀一类；凭据与
  正文一律不进日志（与 §8 脱敏纪律一致）。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = ["default_log_dir", "record_ops_run"]


def default_log_dir() -> Path:
    """默认日志目录：``Agent/logs/ops``（相对本模块定位，不依赖 cwd）。"""
    return Path(__file__).resolve().parents[1] / "logs" / "ops"


def record_ops_run(
    command: str,
    payload: Mapping[str, Any],
    *,
    directory: Path | str | None = None,
) -> Path | None:
    """追加一条运行记录，返回写入的文件路径；任何失败返回 ``None``。

    ``payload`` 会被 JSON 序列化（``ensure_ascii=False``）；不可序列化的值
    以 ``repr`` 兜底，避免因日志形状问题丢掉整条留痕。
    """
    try:
        target_dir = Path(directory) if directory is not None else default_log_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        path = target_dir / f"{command}-{now:%Y%m%d}.jsonl"
        record = {
            "ts": now.isoformat(),
            "command": command,
            **{key: _safe(value) for key, value in payload.items()},
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return path
    except Exception as exc:  # 日志失败不得影响运维结果
        print(f"[ops-log] 写入失败（已忽略）：{type(exc).__name__}", file=sys.stderr)
        return None


def _safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return repr(value)
