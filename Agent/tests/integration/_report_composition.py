"""隔离 MySQL 报告 API 测试的共享组合根（新报告工具面）。"""
from __future__ import annotations

import os
from contextlib import nullcontext
from unittest.mock import patch

import Agent.bootstrap.composition as composition_module
from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.runtime import StaticToolCatalog, ToolExecutor
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tools.report_preparation import (
    build_report_task_tool, build_simplified_report_tool,
)
from Agent.tools.working_draft import (
    build_edit_working_draft_tools, build_read_working_draft_tool,
)
from test_canonical_persistent_e2e import _E2ESession


def build(model, actor, *, report_objects=None):
    """装配报告测试组合根；``report_objects`` 用于复用测试对象存储。

    生产组合根从 env 构造 MinIO；测试没有真实 MinIO 时显式注入同一
    对象存储实例，避免 API 侧与测试夹具各持一个内存替身而读不到正文。
    """
    holder = []
    tools = [*build_edit_working_draft_tools(lambda: holder[0]),
             build_read_working_draft_tool(lambda: holder[0]),
             build_report_task_tool(lambda: holder[0]),
             build_simplified_report_tool(lambda: holder[0])]
    identity = SessionIdentityProviderStub()
    identity.add_user(actor)
    identity.add_user("c71-intruder")
    override = (
        patch.object(composition_module, "build_report_object_store",
                     return_value=report_objects)
        if report_objects is not None else nullcontext()
    )
    with override:
        composition = build_canonical_persistent_composition(
            env={**os.environ, **_E2ESession._RT_LIMITS}, model=model,
            executor=ToolExecutor(tools, default_timeout_seconds=10),
            tool_catalog=StaticToolCatalog([tool.descriptor for tool in tools]),
            identity_provider=identity)
    holder.append(composition)
    return composition
