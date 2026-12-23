# -*- coding: utf-8 -*-
"""第三阶段架构边界守卫：禁止已确认的反向/跨层 import 回归。"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            for alias in node.names:
                found.add(f"{node.module}.{alias.name}")
    return found


def _modules(*relative: str):
    result = []
    for part in relative:
        root = AGENT / part
        if root.is_dir():
            result.extend(p for p in root.rglob("*.py"))
        elif root.is_file():
            result.append(root)
    return [p for p in result if "__pycache__" not in p.parts]


CASES = [
    ("core", ("core",), (
        "Agent.knowledge", "Agent.personalization", "Agent.runtime",
        "Agent.orchestration", "Agent.infrastructure", "Agent.api_v1", "Agent.tools",
    )),
    ("domain", ("domain",), (
        "Agent.runtime", "Agent.orchestration", "Agent.api_v1",
        "Agent.tools", "Agent.infrastructure",
    )),
    ("orchestration", ("orchestration",), ("Agent.scripts", "Agent.tools")),
    ("api_v1", ("api_v1",), ("Agent.infrastructure",)),
    ("personalization", ("personalization",), (
        "Agent.runtime", "Agent.knowledge", "Agent.orchestration",
        "Agent.api_v1", "Agent.tools", "Agent.infrastructure",
    )),
    ("runtime", ("runtime",), (
        "Agent.orchestration", "Agent.api_v1", "Agent.tools", "Agent.scripts",
    )),
    ("knowledge", ("knowledge",), (
        "Agent.runtime", "Agent.orchestration", "Agent.api_v1",
        "Agent.tools", "Agent.infrastructure", "Agent.personalization",
        "Agent.scripts",
    )),
    ("tools", ("tools",), (
        "Agent.api_v1", "Agent.orchestration", "Agent.scripts",
    )),
]


@pytest.mark.parametrize("name,roots,forbidden", CASES)
def test_layer_imports_follow_target_boundaries(name, roots, forbidden):
    violations = []
    for path in _modules(*roots):
        for imported in _imports(path):
            if any(imported == bad or imported.startswith(bad + ".") for bad in forbidden):
                violations.append(f"{path.relative_to(AGENT)} -> {imported}")
    assert not violations, f"{name} 边界违例: {violations}"


# ===== 第四阶段补强：已登记例外锁定、纯度守卫与层间环检测 =====

def _rel_posix(path: Path) -> str:
    return str(path.relative_to(AGENT)).replace("\\", "/")


def _importfrom_targets(path: Path, prefix: str) -> set[str]:
    """收集以 ``prefix`` 开头的绝对导入目标（ImportFrom 与 import X 两种形态）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0 \
                and node.module.startswith(prefix):
            found.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(prefix):
                    found.add(alias.name)
    return found


#: infrastructure→runtime 已登记例外（3 文件 4 条 ImportFrom，全部为
#: 持久化 DTO/值模型/常量/校验器——阶段三遗留，见审计 13 号 D1；
#: completion/execution_archive 两模块已于第四阶段下沉 core/contracts，
#: 对应 5 条边与 execution_archive_store 条目随之清零收缩）。
#: 守卫只拦"超出白名单的新增边"；例外边被下沉清零后请同步收缩白名单。
INFRA_RUNTIME_EXCEPTIONS = {
    "infrastructure/persistence/retirement_store.py":
        {"Agent.runtime.lifecycle.retirement"},
    "infrastructure/persistence/run_store.py": {
        "Agent.runtime.execution.run_lifecycle", "Agent.runtime.execution.types",
    },
    "infrastructure/persistence/thread_deletion_store.py":
        {"Agent.runtime.lifecycle.thread_deletion"},
}


def test_infrastructure_runtime_edges_match_registered_allowlist():
    """infrastructure→runtime 仅允许白名单登记的 ImportFrom 目标。"""
    violations = []
    for path in _modules("infrastructure"):
        rel = _rel_posix(path)
        targets = _importfrom_targets(path, "Agent.runtime")
        extra = targets - INFRA_RUNTIME_EXCEPTIONS.get(rel, set())
        if extra:
            violations.append(f"{rel} -> {sorted(extra)}")
    assert not violations, (
        "infrastructure→runtime 出现白名单之外的新增边（请先登记例外或"
        f"下沉，再引入依赖）: {violations}")


#: context↔runtime 双向边为已登记偏差（审计 13 号 D2）：目标契约为
#: CTX→core/domain、RT→CTX 单向；当前实现以 runtime 的 token 估算/
#: 工具目录/名称表/历史模型支撑上下文组装。解依赖需搬迁行为模块，
#: 本阶段以登记+精确锁定防扩大，解环留待后续专项。
CONTEXT_RUNTIME_EXCEPTIONS = {
    "context/planning_aware.py": {"Agent.runtime.models.token_estimation"},
    "context/step_context.py": {
        "Agent.runtime.models.token_estimation", "Agent.runtime.loop.model_history",
        "Agent.runtime.tooling.tool_catalog", "Agent.runtime.tooling.tool_names",
    },
    "context/v1_context.py": {"Agent.runtime.models.token_estimation"},
    "runtime/session/context_binding.py": {
        "Agent.context.transcript_resolver", "Agent.context.v1_context",
    },
    "runtime/session/planning_model.py": {"Agent.context.step_context"},
    "runtime/execution/run_context.py": {"Agent.context.step_context"},
}


def test_context_runtime_bidirectional_edges_are_locked():
    """context↔runtime 双向边仅允许登记在案的 ImportFrom 目标。"""
    violations = []
    for root, counterpart in (("context", "Agent.runtime"),
                              ("runtime", "Agent.context")):
        for path in _modules(root):
            rel = _rel_posix(path)
            targets = _importfrom_targets(path, counterpart)
            extra = targets - CONTEXT_RUNTIME_EXCEPTIONS.get(rel, set())
            if extra:
                violations.append(f"{rel} -> {sorted(extra)}")
    assert not violations, (
        f"context↔runtime 出现登记之外的新增边: {violations}")


#: 共享规则层禁入框架/传输依赖（denylist 口径：以下顶层包名不得出现；
#: 其余第三方依赖的引入仍需人工评审，本守卫不做白名单式强约束），
#: 供 Agent 与 Django 后端双端安全复用。
SHARED_FORBIDDEN_TOP_LEVEL = (
    "django", "rest_framework", "fastapi", "pydantic", "uvicorn",
    "langchain", "langgraph", "requests", "httpx",
)


def test_shared_fact_policy_stays_framework_free():
    """shared/ 纯度守卫：禁止任何框架/传输依赖渗入共享规则层。"""
    shared_root = AGENT.parent / "shared"
    violations = []
    for path in sorted(shared_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for imported in _imports(path):
            top = imported.split(".")[0]
            if top in SHARED_FORBIDDEN_TOP_LEVEL:
                violations.append(f"{path.name} -> {imported}")
    assert not violations, f"shared/ 出现框架依赖: {violations}"


_LAYER_NAMES = (
    "core", "domain", "context", "runtime", "knowledge", "tools",
    "infrastructure", "observability", "personalization", "threads",
    "api_v1", "orchestration", "scripts", "bootstrap",
)
#: 唯一允许的层间环：context↔runtime（已登记偏差，见上方白名单）。
_ALLOWED_CYCLE = frozenset({"context", "runtime"})


def _layer_import_graph():
    edges: dict[str, set[str]] = {}
    for layer in _LAYER_NAMES:
        root = AGENT / layer
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for imported in _imports(path):
                target = imported.split(".")
                if len(target) < 2 or target[0] != "Agent":
                    continue
                other = target[1]
                if other in _LAYER_NAMES and other != layer:
                    edges.setdefault(layer, set()).add(other)
    return edges


def _find_cycles(edges: dict[str, set[str]]) -> list[frozenset]:
    """Tarjan 强连通分量：返回所有规模 >1 的层间环。"""
    index_counter = [0]
    stack, on_stack = [], set()
    index, low = {}, {}
    result = []

    def strongconnect(node: str):
        index[node] = low[node] = index_counter[0]
        index_counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in edges.get(node, ()):
            if nxt not in index:
                strongconnect(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            component = []
            while True:
                item = stack.pop()
                on_stack.discard(item)
                component.append(item)
                if item == node:
                    break
            if len(component) > 1:
                result.append(frozenset(component))

    for node in _LAYER_NAMES:
        if node in edges and node not in index:
            strongconnect(node)
    return result


def test_layer_graph_has_no_new_cycles():
    """层间 import 图除已登记的 context↔runtime 外不得出现任何新环。"""
    cycles = [c for c in _find_cycles(_layer_import_graph())
              if c != _ALLOWED_CYCLE]
    assert not cycles, (
        "层间出现新的 import 环（context↔runtime 是唯一登记例外）: "
        f"{[sorted(c) for c in cycles]}")
