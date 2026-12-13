"""隔离 MySQL 报告 API 测试的共享组合根（新报告工具面）。"""
from __future__ import annotations

import os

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


def build(model, actor):
    holder = []
    tools = [*build_edit_working_draft_tools(lambda: holder[0]),
             build_read_working_draft_tool(lambda: holder[0]),
             build_report_task_tool(lambda: holder[0]),
             build_simplified_report_tool(lambda: holder[0])]
    identity = SessionIdentityProviderStub()
    identity.add_user(actor)
    identity.add_user("c71-intruder")
    composition = build_canonical_persistent_composition(
        env={**os.environ, **_E2ESession._RT_LIMITS}, model=model,
        executor=ToolExecutor(tools, default_timeout_seconds=10),
        tool_catalog=StaticToolCatalog([tool.descriptor for tool in tools]),
        identity_provider=identity)
    holder.append(composition)
    return composition
