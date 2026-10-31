# -*- coding: utf-8 -*-
"""启动扫描协调（T4-1，参照 deer-flow ``reconcile_orphaned_inflight_runs``）。

**语义**（方案 §7 T4-1）：启动窗口内（任何执行者开始工作之前）queued/running
的 Run 必然是孤儿——不以"租约存在"作为跳过依据（崩溃进程的租约不会消失）。

两种模式（``AGENT_STARTUP_RECONCILE``）：

- ``report``（**首版默认**）：**只读**——列出孤儿 run_id 清单并写报告文件
  ``logs/startup-reconcile-<ts>.json``，**不清理任何状态**；孤儿 Run 的
  ``THREAD_BUSY`` 如实保留（用户据报告确认后再切 enforce）。
- ``enforce``：沿用既有 ``fail_orphaned_executing_runs``（queued→cancelled、
  running→failed，同事务清执行租约）。

审计落点复用结构化日志 sink + 报告文件；**不新增 EventType**（事件 store 按
run_id 组织，全局事件无处落）。调用点是组合根装配完成后、HTTP 就绪前。

紧急性：report 模式对 TTL 自动退休**不触发任何写**；enforce 模式与退休互斥
（退休必须由 owner 显式发起，见 D-35）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = [
    "STARTUP_RECONCILE_ENV",
    "STARTUP_RECONCILE_MODES",
    "StartupReconcileResult",
    "resolve_startup_mode",
    "reconcile_startup",
    "write_reconcile_report",
]

_LOG = logging.getLogger(__name__)

#: 启动扫描模式开关（空/缺省 = report；enforce 需用户显式设置后重启）。
STARTUP_RECONCILE_ENV = "AGENT_STARTUP_RECONCILE"

STARTUP_RECONCILE_MODES = ("report", "enforce")

#: 报告落盘目录（相对服务启动目录 Agent/）。
REPORT_DIR = Path("logs")


@dataclass(frozen=True)
class StartupReconcileResult:
    """一次启动扫描的结果（report 模式 affected 恒为空）。"""

    mode: str
    inflight_run_ids: tuple[str, ...]
    affected_run_ids: tuple[str, ...]
    report_path: str | None

    @property
    def orphan_count(self) -> int:
        return len(self.inflight_run_ids)


def resolve_startup_mode(env: Mapping[str, str] | None) -> str:
    """解析 ``AGENT_STARTUP_RECONCILE``（非法值 fail-closed 到 report）。

    非法值不会静默当 enforce——清理是不可逆动作，配置拼错必须退到只读。
    """
    raw = str((env or {}).get(STARTUP_RECONCILE_ENV, "") or "").strip().lower()
    if not raw:
        return "report"
    if raw in STARTUP_RECONCILE_MODES:
        return raw
    _LOG.warning("AGENT_STARTUP_RECONCILE=%r 非法（只接受 report/enforce），"
                 "已按 report（只读）执行", raw)
    return "report"


def reconcile_startup(
    harness: Any, *, mode: str, report_dir: Path | str | None = None,
    now: datetime | None = None,
) -> StartupReconcileResult:
    """执行启动扫描（report 只读 / enforce 清理）。

    ``harness`` 需提供 ``list_inflight_runs()``；enforce 另需
    ``fail_orphaned_executing_runs()``。任一缺失按对应模式的空操作处理
    （内存 harness 无持久现场，本来就不会有孤儿）。
    """
    if mode not in STARTUP_RECONCILE_MODES:
        raise ValueError(f"未知启动扫描模式: {mode}")
    lister = getattr(harness, "list_inflight_runs", None)
    inflight: tuple[str, ...] = ()
    if callable(lister):
        inflight = tuple(str(run_id) for run_id in (lister() or ()))
    affected: tuple[str, ...] = ()
    if mode == "enforce" and inflight:
        sweeper = getattr(harness, "fail_orphaned_executing_runs", None)
        if not callable(sweeper):
            _LOG.error("enforce 模式缺少 fail_orphaned_executing_runs，未清理")
        else:
            affected = tuple(str(run_id) for run_id in (sweeper() or ()))
    report_path = write_reconcile_report(
        mode=mode, inflight=inflight, affected=affected,
        report_dir=report_dir, now=now)
    _LOG.info("启动扫描完成：mode=%s 在途=%d 已处置=%d 报告=%s",
              mode, len(inflight), len(affected), report_path)
    return StartupReconcileResult(mode=mode, inflight_run_ids=inflight,
                                  affected_run_ids=affected,
                                  report_path=report_path)


def write_reconcile_report(
    *, mode: str, inflight: Iterable[str], affected: Iterable[str],
    report_dir: Path | str | None = None, now: datetime | None = None,
) -> str | None:
    """写启动扫描报告（JSON）；写失败返回 None 并告警，不阻断启动。"""
    moment = now or datetime.now(timezone.utc)
    directory = Path(report_dir) if report_dir is not None else REPORT_DIR
    target = directory / f"startup-reconcile-{moment.strftime('%Y%m%dT%H%M%SZ')}.json"
    payload = {
        "mode": mode,
        "generated_at": moment.isoformat(),
        "inflight_run_ids": list(inflight),
        "affected_run_ids": list(affected),
        "note": ("report 模式只读：未清理任何状态；确认后设 "
                 "AGENT_STARTUP_RECONCILE=enforce 重启执行清理"
                 if mode == "report" else "enforce 模式已按孤儿策略落终态"),
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    except OSError:
        _LOG.warning("启动扫描报告写入失败（不阻断启动）：%s", target)
        return None
    return str(target)
