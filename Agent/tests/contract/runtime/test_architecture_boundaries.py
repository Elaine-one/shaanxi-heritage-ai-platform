# -*- coding: utf-8 -*-
"""架构边界守卫：禁止已确认的反向/跨层 import 回归。"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[3]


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
    # runtime 显式允许的导入方向：允许 ``Agent.prompts``（提示词叶子包，
    # 仅 planning_model.py 使用）与 ``Agent.knowledge.protocols``（领域值对象，
    # 经 CASES_ALLOWED_PREFIXES 豁免）；其余 ``Agent.knowledge.*`` 能力模块
    # 禁止。runtime→domain 不入 forbidden，由 RUNTIME_DOMAIN_EXCEPTIONS 白名单
    # 双向精确锁定（同时拦截已消失的过期登记）；tools→runtime 待禁边见
    # DEFERRED_GUARDS。
    ("runtime", ("runtime",), (
        "Agent.orchestration", "Agent.api_v1", "Agent.tools", "Agent.scripts",
        "Agent.knowledge",
    )),
    ("knowledge", ("knowledge",), (
        "Agent.runtime", "Agent.orchestration", "Agent.api_v1",
        "Agent.tools", "Agent.infrastructure", "Agent.personalization",
        "Agent.scripts",
    )),
    ("tools", ("tools",), (
        "Agent.api_v1", "Agent.orchestration", "Agent.scripts",
    )),
    # ── prompts / threads / observability / context 包边界守卫 ──
    # prompts：提示词叶子包，只允许依赖 core 与自身，禁止依赖其它层。
    ("prompts", ("prompts",), (
        "Agent.domain", "Agent.context", "Agent.runtime", "Agent.knowledge",
        "Agent.tools", "Agent.infrastructure", "Agent.observability",
        "Agent.personalization", "Agent.threads", "Agent.api_v1",
        "Agent.orchestration", "Agent.scripts",
    )),
    # threads：会话持久化，只允许依赖 core 与自身，禁止依赖其它层。
    ("threads", ("threads",), (
        "Agent.domain", "Agent.context", "Agent.runtime", "Agent.knowledge",
        "Agent.tools", "Agent.infrastructure", "Agent.observability",
        "Agent.personalization", "Agent.api_v1", "Agent.orchestration",
        "Agent.scripts", "Agent.prompts",
    )),
    # observability：观测横切，只允许依赖 core 与自身，禁止依赖其它层。
    ("observability", ("observability",), (
        "Agent.domain", "Agent.context", "Agent.runtime", "Agent.knowledge",
        "Agent.tools", "Agent.infrastructure", "Agent.personalization",
        "Agent.threads", "Agent.api_v1", "Agent.orchestration",
        "Agent.scripts", "Agent.prompts",
    )),
    # context：Agent.runtime 方向不入本条目——该边由
    # CONTEXT_RUNTIME_EXCEPTIONS 双向精确锁定守卫（budgets/step_context/
    # v1_context 共 3 文件 6 条登记例外，下沉 core 后须清零，双向锁定
    # 语义严于 forbidden+豁免）；Agent.domain 属允许边（CTX→core/domain，
    # 如 step_context→research.projection）。本条目禁其余全部层，当前均无边。
    ("context", ("context",), (
        "Agent.knowledge", "Agent.tools", "Agent.infrastructure",
        "Agent.observability", "Agent.personalization", "Agent.threads",
        "Agent.api_v1", "Agent.orchestration", "Agent.scripts", "Agent.prompts",
    )),
]


def _layer_violations(roots, forbidden, allowed=()):
    """收集 roots 下对 forbidden 层/模块的违规（含相对导入解析后的绝对名）。

    ``allowed`` 为显式登记的前缀豁免（如 runtime→knowledge.protocols 值
    对象，见 ``CASES_ALLOWED_PREFIXES``）：命中 forbidden 但属于豁免前缀
    （相等或其子模块）的目标不计违规。
    """
    violations = []
    for path in _modules(*roots):
        for imported in _imports(path):
            if not any(imported == bad or imported.startswith(bad + ".") for bad in forbidden):
                continue
            if any(imported == ok or imported.startswith(ok + ".") for ok in allowed):
                continue
            violations.append(f"{path.relative_to(AGENT)} -> {imported}")
    return violations


#: CASES 的前缀级豁免登记：runtime 允许 ``Agent.knowledge.protocols``
#: ——领域值对象（RetrievalMode/
#: RetrievalRequest/RetrievalResult 与 core 的 KnowledgeEvidence 经
#: protocols 暴露）；其余 ``Agent.knowledge.*`` 能力模块（ingestion/
#: retrieval/indexes/evaluation/config/capability/models）保持禁止。
#: 若后续值对象下沉 core，须同步删除本条目。
CASES_ALLOWED_PREFIXES = {
    "runtime": ("Agent.knowledge.protocols",),
}


@pytest.mark.parametrize("name,roots,forbidden", CASES)
def test_layer_imports_follow_target_boundaries(name, roots, forbidden):
    violations = _layer_violations(
        roots, forbidden, CASES_ALLOWED_PREFIXES.get(name, ()))
    assert not violations, f"{name} 边界违例: {violations}"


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
#: 持久化 DTO/值模型/常量/校验器）。
#: 守卫只拦"超出白名单的新增边"；例外边随依赖下沉清零后请同步收缩白名单。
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


#: runtime→domain 已登记例外（3 文件 4 条 ImportFrom）：
#: - edit_ledger→edit_outcome：编辑回执领域推演端口直连（待端口经装配注入后收缩）；
#: - steps→explicit_input：挂起 Ask 答案的结构化记录兜底归一（函数内导入）；
#: - research_digest→freshness/usability：研究摘要的领域值对象投影
#:   （待值对象下沉 core 或经 knowledge.protocols 暴露后收缩）。
#: 守卫双向锁定"实际边 = 白名单"；例外边消除后须同步收缩本清单。
RUNTIME_DOMAIN_EXCEPTIONS = {
    "runtime/loop/agent_kernel/edit_ledger.py":
        {"Agent.domain.planning_draft.edit_outcome"},
    "runtime/loop/agent_kernel/steps.py":
        {"Agent.domain.planning_draft.explicit_input"},
    "runtime/session/research_digest.py": {
        "Agent.domain.research.freshness", "Agent.domain.research.usability",
    },
}


def _actual_runtime_domain_edges() -> dict[str, set[str]]:
    actual: dict[str, set[str]] = {}
    for path in _modules("runtime"):
        targets = _importfrom_targets(path, "Agent.domain")
        if targets:
            actual[_rel_posix(path)] = targets
    return actual


def test_runtime_domain_edges_match_registered_allowlist():
    """runtime→domain 实际边与白名单**精确相等**（双向校验）。

    目标依赖方向禁止 runtime→domain；当前仅允许上列登记例外。
    超出白名单的新增边 → 未登记违规；白名单登记而实际边已消失 → 过期
    登记必须收缩。两向都拦，防止以扩大/遗留白名单掩盖真实依赖。
    """
    actual = _actual_runtime_domain_edges()
    unregistered = {
        rel: sorted(targets - RUNTIME_DOMAIN_EXCEPTIONS.get(rel, set()))
        for rel, targets in actual.items()
        if targets - RUNTIME_DOMAIN_EXCEPTIONS.get(rel, set())
    }
    stale = sorted(set(RUNTIME_DOMAIN_EXCEPTIONS) - set(actual))
    shrunk = {
        rel: sorted(RUNTIME_DOMAIN_EXCEPTIONS[rel] - targets)
        for rel, targets in actual.items()
        if RUNTIME_DOMAIN_EXCEPTIONS.get(rel, set()) - targets
    }
    problems = []
    if unregistered:
        problems.append(f"未登记的新增边（目标方向禁止 runtime→domain）: {unregistered}")
    if stale:
        problems.append(f"白名单过期条目（实际边已清零，请收缩）: {stale}")
    if shrunk:
        problems.append(f"白名单多登记的目标（请收缩）: {shrunk}")
    assert not problems, (
        "runtime→domain 例外登记与实际边不一致: " + "; ".join(problems))


#: context↔runtime 双向边为已登记偏差：目标契约为
#: CTX→core/domain、RT→CTX 单向；当前实现以 runtime 的 token 估算/
#: 工具目录/名称表/历史模型支撑上下文组装。解依赖需搬迁行为模块，
#: 现以登记+精确锁定防扩大，解环留待后续专项。
CONTEXT_RUNTIME_EXCEPTIONS = {
    "context/budgets.py": {"Agent.runtime.models.token_estimation"},
    "context/step_context.py": {
        "Agent.runtime.models.token_estimation", "Agent.runtime.loop.model_history",
        "Agent.runtime.tooling.tool_catalog", "Agent.runtime.tooling.tool_names",
    },
    "context/v1_context.py": {"Agent.runtime.models.token_estimation"},
    "runtime/session/context_binding.py": {
        "Agent.context.transcript_resolver", "Agent.context.v1_context",
    },
    "runtime/session/conversation_context.py": {
        "Agent.context.budgets", "Agent.context.prepared",
    },
    "runtime/session/planning_model.py": {"Agent.context.step_context"},
    "runtime/execution/run_context.py": {"Agent.context.step_context"},
    "runtime/loop/agent_kernel/steps.py": {"Agent.context.prepared"},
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


# ===== 延后强制守卫清单：已存在但尚未纳入强制禁止的反向边 =====
#: 下列反向边真实存在但当前不纳入 CASES 强制禁止（直接硬禁会使现有生产
#: 导入失败），解除前提是相关协议先下沉 core：
#: - api_v1→domain：routes.py/planning_routes.py 等直接调用 domain 判定，
#:   须由编排门面（orchestration/planning_*、ReportAssessmentService）承接后方可禁；
#: - tools→runtime：AsyncTool/ProvenToolOutcome/ToolResult 执行协议与
#:   ASK_USER_TOOL_NAME、发现索引协议下沉 core/contracts 后方可禁。
#: 条目值复用 CASES 的 (roots, forbidden) 形状；注释记录当前 AST 边数快照。
#: 对应边清零并迁入 CASES 后须删除条目；清单清空后删除本清单及对应测试。
DEFERRED_GUARDS = {
    # 当前实测：5 文件 12 条（artifact_download/deps/favorites/
    # planning_routes/routes）。
    "api_v1 -> domain": (("api_v1",), ("Agent.domain",)),
    # 当前实测：13 文件 20 条（working_draft/agent_tools/
    # skill_tools/spill_read 等对 tooling.tools/run_context/model_provider）。
    "tools -> runtime": (("tools",), ("Agent.runtime",)),
}


def test_deferred_guards_track_real_unenforced_gaps():
    """延后守卫清单必须仍对应真实未守卫缺口（显式化 + 防腐化）。

    某条目违规清零 → 缺口已消除或守卫已升级入 CASES：条目过期必须删除；
    清单清空即缺口清零，届时删除本测试与清单。
    """
    assert DEFERRED_GUARDS, "延后守卫清单为空：如缺口确已清零，请退役本测试"
    stale = [
        name for name, (roots, forbidden) in DEFERRED_GUARDS.items()
        if not _layer_violations(roots, forbidden)
    ]
    assert not stale, (
        f"延后守卫条目已无真实违规（请删除条目并升级为 CASES 强制守卫）: {stale}")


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


def test_package_boundary_guards_and_prefix_exemptions(tmp_path, monkeypatch):
    """包边界守卫对抗验证：4 个包守卫与 runtime→knowledge 守卫均能抓违规，
    且 runtime→knowledge.protocols 前缀豁免对值对象导入生效（豁免不过宽）。
    """
    agent = tmp_path / "Agent"
    cases = [
        (("prompts",), ("Agent.runtime",), (), "Agent.runtime.tools"),
        (("threads",), ("Agent.orchestration",), (), "Agent.orchestration.events"),
        (("observability",), ("Agent.api_v1",), (), "Agent.api_v1.routes"),
        (("context",), ("Agent.knowledge",), (), "Agent.knowledge.models"),
        (("runtime",), ("Agent.knowledge",), ("Agent.knowledge.protocols",),
         "Agent.knowledge.ingestion.chroma"),
    ]
    for i, (roots, _, _, target) in enumerate(cases):
        _make_pkg(tmp_path, f"Agent/{roots[0]}/probe{i}.py",
                  f"from {target} import X\n")
    monkeypatch.setattr(_guard, "AGENT", agent)
    for i, (roots, forbidden, allowed, target) in enumerate(cases):
        violations = _guard._layer_violations(roots, forbidden, allowed)
        assert any(f"probe{i}" in v and target in v for v in violations), \
            (i, target, violations)
    # 前缀豁免精确性：runtime 内 import knowledge.protocols 值对象不计违规
    # （同目录 probe4 的非豁免违规仍在，此处只核 probe_ok 未计入）。
    _make_pkg(tmp_path, "Agent/runtime/probe_ok.py",
              "from Agent.knowledge.protocols import KnowledgeEvidence\n")
    violations = _guard._layer_violations(
        ("runtime",), ("Agent.knowledge",), ("Agent.knowledge.protocols",))
    assert not any("probe_ok" in v for v in violations), violations
    # 包根形态（from Agent.knowledge import X）不匹配豁免前缀，必须被抓。
    _make_pkg(tmp_path, "Agent/runtime/probe_root.py",
              "from Agent.knowledge import KnowledgeEvidence\n")
    violations = _guard._layer_violations(
        ("runtime",), ("Agent.knowledge",), ("Agent.knowledge.protocols",))
    assert any("probe_root" in v for v in violations), violations


# ── 内核不内联领域工具名/任务键字面量 ────────────────────────────────────
#: 内核文件（策略模块除外）不得出现 6 个编辑工具名、报告保存工具名、
#: 规划草稿/工作稿读取工具名与 "report" 任务键字面量——领域声明集中在
#: policies/（工具面/技能名单）、core.contracts.tool_names（跨层工具名
#: 常量）、domain edit_outcome（目标提取/失败分类）与 TaskContract/任务策略
#: （收尾/截断/墙钟/激活文案）。若后续由 descriptor domain/stages 声明统一
#: 承载工具元数据，可进一步收敛常量模块；本守卫防止内核重新出现字符串特判。
KERNEL_SCOPE_ROOTS = ("runtime/loop/agent_kernel", "runtime/loop/support.py")
KERNEL_FORBIDDEN_LITERALS = frozenset({
    "replace_itinerary_days", "add_activities", "update_activity",
    "remove_activities", "reorder_activities", "move_activity",
    "save_travel_report", "report",
    # 规划草稿工具名（单一来源 core.contracts.tool_names）。
    "start_planning", "update_draft", "read_working_draft",
})


def _string_constants(path: Path) -> list[str]:
    """AST 提取文件内全部字符串常量（含 docstring；不含 f-string 插值）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            values.append(node.value)
    return values


def test_kernel_files_have_no_domain_tool_or_taskkey_literals():
    offenders = []
    for path in _modules(*KERNEL_SCOPE_ROOTS):
        for value in _string_constants(path):
            for token in KERNEL_FORBIDDEN_LITERALS:
                if token in value:
                    offenders.append(
                        f"{path.relative_to(AGENT)}: {token!r} in {value[:60]!r}")
    assert not offenders, f"内核出现领域字面量（应迁 policies/domain/TaskContract）: {offenders}"
