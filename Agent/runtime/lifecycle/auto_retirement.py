# -*- coding: utf-8 -*-
"""TTL 自动退休。

**默认关**（``AGENT_AUTO_RETIREMENT_ENABLED=0``）——启用后按既有证明路径
批量退休超龄 Run，不新增任何删除语义（退休=执行现场证明+删除+台账，
不删归档/对话/费用/报告）。

参数：

- ``AGENT_AUTO_RETIREMENT_ENABLED``：默认 0（关；关时零对象零后台任务）
- ``AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS``：默认 30（仅 completed 且
  ``updated_at`` 早于 now - N 天、无执行租约/无待答交互的 Run 进候选）
- ``AGENT_AUTO_RETIREMENT_SCAN_INTERVAL_HOURS``：默认 24（后台扫描间隔）
- ``AGENT_AUTO_RETIREMENT_BATCH_LIMIT``：默认 64（单轮最多退休数）

安全边界：

- 自动退休只挑 **completed** 且**不在等待、无租约、无待答交互**的 Run；
  failed/cancelled 不能仅按年龄自动回收（需显式人工退休并走证明路径）；
- 每个 Run 走 ``harness.retire_run``（owner 显式授权路径的原语）——资格、
  证明、标记、台账全部复用既有实现；单条失败不阻断整批（继续下一条），
  失败原因汇总返回（可审计）；
- 不触碰 waiting_for_user（合法停放可恢复）与报告保留项。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

__all__ = [
    "AUTO_RETIREMENT_ENV_KEYS",
    "AutoRetirementConfig",
    "AutoRetirementScheduler",
    "load_auto_retirement_config",
    "scan_once",
]

_LOG = logging.getLogger(__name__)

AUTO_RETIREMENT_ENV_KEYS = {
    "AGENT_AUTO_RETIREMENT_ENABLED": "enabled",
    "AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS": "max_age_days",
    "AGENT_AUTO_RETIREMENT_SCAN_INTERVAL_HOURS": "scan_interval_hours",
    "AGENT_AUTO_RETIREMENT_BATCH_LIMIT": "batch_limit",
}


@dataclass(frozen=True)
class AutoRetirementConfig:
    """自动退休参数（默认全关/30 天/24 小时/64 条）。"""

    enabled: bool = False
    max_age_days: int = 30
    scan_interval_hours: float = 24.0
    batch_limit: int = 64

    def __post_init__(self) -> None:
        if self.max_age_days < 1:
            raise ValueError("AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS 必须 ≥1")
        if self.scan_interval_hours <= 0:
            raise ValueError("AGENT_AUTO_RETIREMENT_SCAN_INTERVAL_HOURS 必须 >0")
        if self.batch_limit < 1:
            raise ValueError("AGENT_AUTO_RETIREMENT_BATCH_LIMIT 必须 ≥1")

    @property
    def cutoff(self) -> datetime:
        """候选截止时刻（updated_at 早于它才可退休）。"""
        return datetime.now(timezone.utc) - timedelta(days=self.max_age_days)


def load_auto_retirement_config(env: Mapping[str, str] | None = None) -> AutoRetirementConfig:
    """从环境读取（fail-closed：非法值抛 ValueError，不静默回退默认）。"""
    source = dict(env or {})
    enabled_raw = str(source.get("AGENT_AUTO_RETIREMENT_ENABLED", "0")).strip()
    if enabled_raw not in {"0", "1"}:
        raise ValueError("AGENT_AUTO_RETIREMENT_ENABLED 只能是 0 或 1")
    try:
        max_age = int(source.get("AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS", "30"))
        interval = float(source.get(
            "AGENT_AUTO_RETIREMENT_SCAN_INTERVAL_HOURS", "24"))
        batch = int(source.get("AGENT_AUTO_RETIREMENT_BATCH_LIMIT", "64"))
    except (TypeError, ValueError) as exc:
        raise ValueError("自动退休参数必须是数字") from exc
    return AutoRetirementConfig(
        enabled=enabled_raw == "1", max_age_days=max_age,
        scan_interval_hours=interval, batch_limit=batch)


async def scan_once(harness: Any, config: AutoRetirementConfig) -> dict[str, Any]:
    """执行一轮自动退休（异步；单条失败不阻断整批）。

    ``retire_run`` 是异步 owner 原语（既有证明路径），逐条 await；异常只记
    该条失败并继续下一条。返回
    ``{"candidates": N, "retired": [...], "failed": [{"run_id","reason"}]}``。
    """
    lister = getattr(harness, "list_retireable_runs", None)
    retire = getattr(harness, "retire_run", None)
    if not callable(lister) or not callable(retire):
        return {"candidates": 0, "retired": [], "failed": [],
                "skipped": "harness_without_retirement_support"}
    candidates = list(lister(cutoff=config.cutoff, limit=config.batch_limit) or ())
    retired: list[str] = []
    failed: list[dict[str, str]] = []
    for item in candidates:
        run_id = str(getattr(item, "run_id", item))
        actor = str(getattr(item, "user_id", "") or "")
        try:
            result = retire(run_id, actor)
            if inspect.isawaitable(result):
                await result
            retired.append(run_id)
        except Exception as error:  # noqa: BLE001 — 单条失败不阻断整批
            reason = getattr(getattr(error, "error", None), "details", None) or {}
            failed.append({"run_id": run_id,
                           "reason": str(reason.get("reason") or type(error).__name__)})
            _LOG.warning("自动退休失败：run=%s reason=%s", run_id,
                         type(error).__name__)
    if retired or failed:
        _LOG.info("自动退休一轮完成：候选=%d 成功=%d 失败=%d",
                  len(candidates), len(retired), len(failed))
    return {"candidates": len(candidates), "retired": retired, "failed": failed}


class AutoRetirementScheduler:
    """后台定期扫描（默认关；``enabled=False`` 时 start() 为空操作）。"""

    def __init__(self, harness: Any, config: AutoRetirementConfig) -> None:
        self._harness = harness
        self._config = config
        self._task: asyncio.Task | None = None
        self._stopped = False

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    async def start(self) -> None:
        if not self._config.enabled or self._task is not None:
            return
        self._stopped = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _loop(self) -> None:
        interval = self._config.scan_interval_hours * 3600.0
        while not self._stopped:
            try:
                await scan_once(self._harness, self._config)
            except Exception:  # noqa: BLE001 — 扫描失败不终止调度
                _LOG.warning("自动退休扫描异常（下一轮继续）", exc_info=True)
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
