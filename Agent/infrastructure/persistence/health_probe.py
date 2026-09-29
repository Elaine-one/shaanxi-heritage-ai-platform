# -*- coding: utf-8 -*-
"""MySQL 持久化 readiness probe（B07-C3）。

structural typing 满足 ``api_v1/health.ReadinessProbe`` 协议（本模块**不
import api_v1**，依赖方向保持 ``api_v1 → infrastructure.persistence`` 单向）。

检查内容（授权库 ``heritage_agent_v1``）：
1. 连接可用（``SELECT 1``）；
2. 迁移账本可读（``SELECT version FROM schema_migrations``）——迁移账本
   不可读意味着 schema 状态未知，不得声明 ready；
3. 迁移账本完整（B07-C3.6）：实际版本集合必须覆盖代码迁移全集
   :data:`MIGRATIONS` 的全部版本——账本缺版本意味着 schema 落后于代码，
   不得声明 ready。

detail 只允许固定描述性 safe 文本（不含 host/端口/库名/凭据/异常文本）；
探针自捕获全部异常（不得向调用方抛出）。
"""

from __future__ import annotations

from Agent.core.contracts import ProbeOutcome

from .schema import MIGRATIONS

__all__ = ["MySqlReadinessProbe"]


class MySqlReadinessProbe:
    """持久化连接池 + 迁移账本的 readiness 探针（一个装配一个实例）。"""

    name = "mysql_persistence"

    def __init__(self, pool) -> None:
        """``pool`` 为 :class:`PersistenceConnectionPool`（组合根注入）。"""
        self._pool = pool

    def check(self) -> ProbeOutcome:
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                    cur.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                    applied = {row[0] for row in cur.fetchall()}
        except Exception:  # noqa: BLE001 — 探针必须自兜底
            return ProbeOutcome(
                name=self.name, healthy=False,
                detail="mysql: 连接或查询失败",
            )
        if not applied:
            return ProbeOutcome(
                name=self.name, healthy=False,
                detail="mysql: 迁移账本为空（schema 未初始化）",
            )
        missing = sorted(v for v, _ in MIGRATIONS if v not in applied)
        if missing:
            return ProbeOutcome(
                name=self.name, healthy=False,
                detail=f"mysql: 迁移账本不完整（缺少 {len(missing)} 个版本）",
            )
        return ProbeOutcome(
            name=self.name, healthy=True,
            detail=f"mysql: 连接可用，迁移账本 {len(applied)} 条（完整）",
        )
