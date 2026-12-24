# -*- coding: utf-8 -*-
"""第三阶段架构边界守卫：禁止已确认的反向/跨层 import 回归。"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2]


def _package_of(path: Path) -> str:
    """由文件路径推导其所属包的绝对名（Agent 包内，供相对导入解析）。"""
    rel = path.relative_to(AGENT.parent)
    parts = list(rel.parts[:-1])
    if parts[-1] == "__pycache__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(path: Path) -> set[str]:
    """收集文件的全部绝对导入目标（含相对导入解析为绝对名）。

    相对导入按文件所在包解析：``from .errors import X`` 于
    ``Agent/runtime/execution/`` 下解析为 ``Agent.runtime.execution.errors``；
    上跳超过 Agent 包根或解析失败时保守跳过（不做猜测性判定）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = _package_of(path)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and (node.module or node.level > 0):
            if node.level == 0:
                base = node.module
                found.add(base)
                for alias in node.names:
                    found.add(f"{base}.{alias.name}")
            elif node.module:
                base = _resolve_relative(package, node.level, node.module)
                if base is None:
                    continue
                found.add(base)
                for alias in node.names:
                    found.add(f"{base}.{alias.name}")
            else:
                # ``from . import X``：module 为 None，alias.name 即子模块名。
                for alias in node.names:
                    resolved = _resolve_relative(package, node.level, alias.name)
                    if resolved:
                        found.add(resolved)
    return found


def _resolve_relative(package: str, level: int, module: str | None) -> str | None:
    """解析 ``level`` 个上跳的相对导入为绝对模块名；越界返回 None。"""
    parts = package.split(".") if package else []
    if level > len(parts):
        return None
    base_parts = parts[: len(parts) - (level - 1)] if level > 1 else parts
    if module:
        base_parts = base_parts + module.split(".")
    resolved = ".".join(base_parts)
    return resolved or None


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


def _layer_violations(roots, forbidden):
    """收集 roots 下对 forbidden 层/模块的违规（含相对导入解析后的绝对名）。"""
    violations = []
    for path in _modules(*roots):
        for imported in _imports(path):
            if any(imported == bad or imported.startswith(bad + ".") for bad in forbidden):
                violations.append(f"{path.relative_to(AGENT)} -> {imported}")
    return violations


@pytest.mark.parametrize("name,roots,forbidden", CASES)
def test_layer_imports_follow_target_boundaries(name, roots, forbidden):
    violations = _layer_violations(roots, forbidden)
    assert not violations, f"{name} 边界违例: {violations}"


# ===== 第四阶段补强：已登记例外锁定、纯度守卫与层间环检测 =====

def _rel_posix(path: Path) -> str:
    return str(path.relative_to(AGENT)).replace("\\", "/")


def _importfrom_targets(path: Path, prefix: str) -> set[str]:
    """收集以 ``prefix`` 开头的**模块级**导入目标。

    与 ``_imports`` 同口径：覆盖 ``from X import ...``、``import X`` 与
    相对导入（按文件所在包解析为绝对名）；只返回模块名本身，
    不含 ``X.y`` 符号级引用（避免符号误计为新增边）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = _package_of(path)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(prefix):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and (node.module or node.level > 0):
            if node.module:
                base = node.module if node.level == 0 \
                    else _resolve_relative(package, node.level, node.module)
                if base and base.startswith(prefix):
                    found.add(base)
                if node.level == 0:
                    # ``from Agent import runtime``：alias.name 可能是 base 包
                    # 的子模块（模块级目标），也可能是普通符号——以磁盘存在
                    # 性区分（AGENT/<候选>.py 或 /__init__.py 在场才算模块）。
                    for alias in node.names:
                        candidate = f"{base}.{alias.name}"
                        if not candidate.startswith(prefix):
                            continue
                        rel_under_agent = candidate[len("Agent."):].split(".")
                        py = AGENT.joinpath(*rel_under_agent).with_suffix(".py")
                        pkg = AGENT.joinpath(*rel_under_agent, "__init__.py")
                        if py.is_file() or pkg.is_file():
                            found.add(candidate)
            else:
                # ``from . import X``：alias.name 即子模块名。
                for alias in node.names:
                    resolved = _resolve_relative(package, node.level, alias.name)
                    if resolved and resolved.startswith(prefix):
                        found.add(resolved)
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


def _actual_infra_runtime_edges() -> dict[str, set[str]]:
    actual: dict[str, set[str]] = {}
    for path in _modules("infrastructure"):
        targets = _importfrom_targets(path, "Agent.runtime")
        if targets:
            actual[_rel_posix(path)] = targets
    return actual


def test_infrastructure_runtime_edges_match_registered_allowlist():
    """infrastructure→runtime 实际边与白名单**精确相等**（双向校验）。

    超出白名单的新增边 → 未登记违规；白名单登记而实际边已消失 → 过期
    登记必须收缩。两向都拦，防止以扩大/遗留白名单掩盖真实依赖。
    """
    actual = _actual_infra_runtime_edges()
    unregistered = {
        rel: sorted(targets - INFRA_RUNTIME_EXCEPTIONS.get(rel, set()))
        for rel, targets in actual.items()
        if targets - INFRA_RUNTIME_EXCEPTIONS.get(rel, set())
    }
    stale = sorted(set(INFRA_RUNTIME_EXCEPTIONS) - set(actual))
    shrunk = {
        rel: sorted(INFRA_RUNTIME_EXCEPTIONS[rel] - targets)
        for rel, targets in actual.items()
        if INFRA_RUNTIME_EXCEPTIONS.get(rel, set()) - targets
    }
    problems = []
    if unregistered:
        problems.append(f"未登记的新增边: {unregistered}")
    if stale:
        problems.append(f"白名单过期条目（实际边已清零，请收缩）: {stale}")
    if shrunk:
        problems.append(f"白名单多登记的目标（请收缩）: {shrunk}")
    assert not problems, (
        "infrastructure→runtime 例外登记与实际边不一致: " + "; ".join(problems))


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
    """context↔runtime 双向边与登记**精确相等**（双向校验，同 infra 白名单）。"""
    actual: dict[str, set[str]] = {}
    for root, counterpart in (("context", "Agent.runtime"),
                              ("runtime", "Agent.context")):
        for path in _modules(root):
            targets = _importfrom_targets(path, counterpart)
            if targets:
                actual[_rel_posix(path)] = targets
    unregistered = {
        rel: sorted(targets - CONTEXT_RUNTIME_EXCEPTIONS.get(rel, set()))
        for rel, targets in actual.items()
        if targets - CONTEXT_RUNTIME_EXCEPTIONS.get(rel, set())
    }
    stale = sorted(set(CONTEXT_RUNTIME_EXCEPTIONS) - set(actual))
    shrunk = {
        rel: sorted(CONTEXT_RUNTIME_EXCEPTIONS[rel] - targets)
        for rel, targets in actual.items()
        if CONTEXT_RUNTIME_EXCEPTIONS.get(rel, set()) - targets
    }
    problems = []
    if unregistered:
        problems.append(f"未登记的新增边: {unregistered}")
    if stale:
        problems.append(f"白名单过期条目（实际边已清零，请收缩）: {stale}")
    if shrunk:
        problems.append(f"白名单多登记的目标（请收缩）: {shrunk}")
    assert not problems, (
        "context↔runtime 例外登记与实际边不一致: " + "; ".join(problems))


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


# ===== 对抗测试：验证守卫本身能抓到违规（含相对导入与形态绕过） =====

import test_architecture_boundaries as _guard


def _make_pkg(tmp_path, rel: str, text: str) -> Path:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")
    return p


def test_resolve_relative_levels():
    """相对导入解析：按文件所在包与上跳层级推导绝对名，越界返回 None。"""
    pkg = "Agent.runtime.execution"
    assert _resolve_relative(pkg, 1, "errors") == "Agent.runtime.execution.errors"
    assert _resolve_relative(pkg, 2, "tools") == "Agent.runtime.tools"
    assert _resolve_relative(pkg, 3, "core.contracts") == "Agent.core.contracts"
    assert _resolve_relative(pkg, 1, None) == "Agent.runtime.execution"
    assert _resolve_relative(pkg, 5, "x") is None


def test_adversarial_relative_import_violation_is_caught(tmp_path, monkeypatch):
    """反向依赖对抗：core 内相对导入上跳引 runtime，必须被抓。"""
    agent = tmp_path / "Agent"
    _make_pkg(tmp_path, "Agent/core/probe.py",
              "from ..runtime.tools import ToolResult\n")
    monkeypatch.setattr(_guard, "AGENT", agent)
    violations = _guard._layer_violations(("core",), ("Agent.runtime",))
    assert violations and "Agent.runtime.tools" in violations[0], violations


def test_adversarial_plain_import_form_is_caught_by_allowlist(tmp_path, monkeypatch):
    """形态绕过对抗：``import Agent.runtime.harness``（非 ImportFrom）也计入白名单比对。"""
    agent = tmp_path / "Agent"
    _make_pkg(tmp_path, "Agent/infrastructure/persistence/probe.py",
              "import Agent.runtime.harness\n")
    monkeypatch.setattr(_guard, "AGENT", agent)
    actual = _guard._actual_infra_runtime_edges()
    assert actual == {
        "infrastructure/persistence/probe.py": {"Agent.runtime.harness"}
    }, actual


def test_adversarial_stale_allowlist_entries_fail(monkeypatch):
    """过期登记对抗：实际边清零而白名单未收缩时必须红（防白名单腐化）。"""
    monkeypatch.setattr(_guard, "_actual_infra_runtime_edges", dict)
    with pytest.raises(AssertionError, match="过期"):
        _guard.test_infrastructure_runtime_edges_match_registered_allowlist()


def test_adversarial_bare_relative_import_is_resolved(tmp_path, monkeypatch):
    """``from . import X``（module=None）形态也须解析为绝对名并参与比对。"""
    agent = tmp_path / "Agent"
    _make_pkg(tmp_path, "Agent/core/probe.py",
              "from . import llm_defaults as defaults\n")
    monkeypatch.setattr(_guard, "AGENT", agent)
    imports = _guard._imports(agent / "core" / "probe.py")
    assert "Agent.core.llm_defaults" in imports, imports
    targets = _guard._importfrom_targets(
        agent / "core" / "probe.py", "Agent.runtime")
    assert targets == set(), targets


def test_adversarial_package_level_symbol_import_is_caught(tmp_path, monkeypatch):
    """``from Agent import runtime``（包级符号导入）也计入白名单比对。"""
    agent = tmp_path / "Agent"
    _make_pkg(tmp_path, "Agent/infrastructure/persistence/probe.py",
              "from Agent import runtime\n\n_ = runtime.harness\n")
    _make_pkg(tmp_path, "Agent/runtime/__init__.py", "")
    monkeypatch.setattr(_guard, "AGENT", agent)
    actual = _guard._actual_infra_runtime_edges()
    assert actual == {
        "infrastructure/persistence/probe.py": {"Agent.runtime"}
    }, actual


def test_package_level_plain_symbol_is_ignored(tmp_path, monkeypatch):
    """普通符号（非磁盘子模块）不得被计入模块目标（防符号误计为新增边）。"""
    agent = tmp_path / "Agent"
    _make_pkg(tmp_path, "Agent/infrastructure/persistence/probe.py",
              "from Agent.runtime.lifecycle.retirement import SiteCounts\n")
    _make_pkg(tmp_path, "Agent/runtime/lifecycle/retirement.py", "")
    _make_pkg(tmp_path, "Agent/runtime/__init__.py", "")
    monkeypatch.setattr(_guard, "AGENT", agent)
    actual = _guard._actual_infra_runtime_edges()
    assert actual == {
        "infrastructure/persistence/probe.py": {
            "Agent.runtime.lifecycle.retirement",
        }
    }, actual
