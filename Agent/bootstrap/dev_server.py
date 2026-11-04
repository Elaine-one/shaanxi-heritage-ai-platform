# -*- coding: utf-8 -*-
"""canonical API 本地开发启动入口（B07-C3.2；C3.6 故障边界加固；C3.7
异步资源生命周期修复）。

**边界如实声明**：
- 这是本地开发/验证用的 canonical 组合入口，**不是生产进程管理配置**；
  Nginx 的新版 Agent 路由使用 8010。旧 ``Agent.api.app`` 网络入口已退役，
  此处不再提供旧 API 兼容服务；
- canonical 无默认模型路径（组合根 fail-closed，禁止伪生产化）：本地启动
  必须显式提供 ``AGENT_DEV_MODEL_FACTORY`` 测试工厂，或统一的
  ``LLM_*`` 的真实 provider 配置；统一读取 ``LLM_*``；
- 身份复用既有 Django Session 验证（``DjangoSessionIdentityProvider``）：
  ``AGENT_DEV_IDENTITY_VERIFY_URL`` 必须是含主机名的 http(s) URL
  （dev 层先做严格校验，provider 构造再兜底）；
- 工具：交互工具 ``ask_user`` / ``update_draft`` / ``start_planning``
  恒装配（目录与执行器同源）；非遗资料**只读**查询工具
  ``query_heritage`` / ``query_nearby``（B07-C33）在
  ``AGENT_CORPUS_DB_*`` 五键齐备时装配，全缺则两个工具都不注册
  （模型看不到不存在的工具），半配置即 fail-closed；
- 持久化：``build_canonical_persistent_composition``（MySQL
  ``heritage_agent_v1``，``AGENT_DB_*`` + ``AGENT_RUN_*``
  全部 fail-closed，缺失即失败——环境变量清单见批次文档与
  ``Agent/.env.example``）。
- 已发布知识库（C8，可选）：三个 ``AGENT_DEV_PUBLISHED_*`` / knowledge
  键齐备时，组合根用同一个 MySQL pool 读取发布指针并装配独立新版索引；
  不扫描、导入或发布任何语料，缺失三键则能力保持未装配。

用法（Agent 目录下）::

    python -m Agent.bootstrap.dev_server

**资源 ownership 与失败语义（B07-C3.7；C3.7.1 收紧同步清理入口）**：

- 同步入口 :func:`build_dev_composition` / :func:`close_dev_composition`
  仅适用于**没有运行中事件循环**的上下文（同步嵌入调用方）；
  在运行中的事件循环内调用会在创建任何资源 / 执行任何部分清理
  **之前** fail-closed 抛出（同步路径无法 await ``aclose``——装配失败
  会留下无人持有的局部 client，部分清理会留下"组合根已关闭、client
  未关闭"的半完成状态，均从源头堵死）；
- 运行中的事件循环内必须使用 :func:`build_dev_composition_async` /
  :func:`close_dev_composition_async`：装配失败时局部创建的 HTTP
  client 经 ``await client.aclose()`` 在函数内真正关闭（不依赖调用方
  取得未返回的局部对象）；成功时 ownership 交调用方，退出时必须
  ``await close_dev_composition_async(...)``；
- 两条路径的装配失败都不留下连接池（组合根自身负责）或 HTTP 客户端；
  清理步骤各自兜底，清理失败向 stderr 输出一行类型名提示（不含内部
  异常文本），不掩盖调用方正在传播的原始异常，也不阻断其余清理项。
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn

from Agent.api_v1.app import create_app
from Agent.api_v1.auth import DjangoSessionIdentityProvider
from Agent.api_v1.favorites import DjangoFavoritesProvider
from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.core.contracts import RuntimeLimitsError, load_runtime_limits
from Agent.infrastructure.persistence import PersistenceComponents
from Agent.infrastructure.persistence.kb_store import MySqlKnowledgeCorpusStore
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.knowledge import (
    ChromaVectorIndex,
    CorpusIngestionService,
    LocalBgeEmbeddingProvider,
    corpus_collection_name,
)
from Agent.tools.agent_tools import (
    build_ask_user_descriptor,
    build_favorites_descriptor,
    build_favorites_tool,
    build_start_planning_descriptor,
    build_start_planning_tool,
    build_update_draft_descriptor,
    build_update_draft_tool,
)
from Agent.tools.heritage_tools import (
    HeritageReadTools,
    build_heritage_read_tools,
)
from Agent.tools.knowledge_tools import (
    KnowledgeReadTools,
    build_graph_read_tools,
    build_rag_read_tools,
    load_graph_reader,
)
from Agent.tools.amap_mcp_tools import build_amap_mcp_tools
from Agent.tools.travel_read_tools import build_travel_read_tools
from Agent.tools.web_research_tools import build_web_research_tools
from Agent.tools.skill_tools import (
    build_load_skill_descriptor, build_load_skill_tool,
    build_search_tools_tool,
    build_search_tools_descriptor,
)
from Agent.tools.working_draft import (
    edit_working_draft_descriptor, build_edit_working_draft_tool,
    read_working_draft_descriptor, build_read_working_draft_tool,
)


def _working_place_scope_provider(composition_ref):
    """工具层不 import 编排层；地点归属由组合根注入。"""
    def provide(*, thread_id, actor_user_id, plan):
        composition = composition_ref[0] if composition_ref else None
        persistence = getattr(composition, "persistence", None)
        from Agent.orchestration.place_scope import working_place_scope
        return working_place_scope(
            getattr(persistence, "research_store", None),
            thread_id=thread_id, actor_user_id=actor_user_id, plan=plan)
    return provide
from Agent.tools.report_preparation import (
    build_report_task_tool, build_simplified_report_tool,
    report_task_descriptor, simplified_report_descriptor,
)
from Agent.tools.research_records import (
    build_research_reader, capture_research_tool, research_descriptor,
)
from Agent.tools.spill_read import build_read_spill_descriptor, build_read_spill_tool
from Agent.infrastructure.travel.heritage_query_source import (
    MySqlHeritageQuerySource,
)
from Agent.infrastructure.travel.local_assembly import (
    RO_DB_KEYS,
    TravelAssemblyError,
    read_ro_db_config,
)
from Agent.runtime.model_provider import build_canonical_production_model
from Agent.prompts.skill_loader import FileSystemSkillLoader
from Agent.runtime.profile import default_workbench_policy
from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.tools.conversation_history import (
    conversation_history_descriptor, build_conversation_history_reader,
)
from Agent.tools.execution_history import execution_history_descriptor, build_execution_history_reader
from Agent.runtime.tools import ToolExecutor

#: 活跃的自动退休调度器（dev_server 单实例语义；close 时统一停止）。
_ACTIVE_AUTO_RETIREMENT: list = []

__all__ = [
    "DevServerConfigError",
    "load_model_factory",
    "parse_dev_port",
    "build_dev_composition",
    "build_dev_composition_async",
    "close_dev_composition",
    "close_dev_composition_async",
    "load_local_dev_environment",
    "main",
]

_DEV_DEFAULT_HOST = "127.0.0.1"
_DEV_DEFAULT_PORT = "8010"
_DEV_COMPOSITION_CLOSE_TIMEOUT_SECONDS = 40.0
_DEV_HTTP_CLOSE_TIMEOUT_SECONDS = 5.0
_DEV_CLI_WATCHDOG_SECONDS = 55.0
_DEV_CLI_WATCHDOG_EXIT_CODE = 70
_CLI_SHUTDOWN_CLEANUP_COMPLETE = False
_CLI_SHUTDOWN_WATCHDOG = None
_CLI_INITIAL_THREAD_IDS: set[int | None] = set()
# 避开既有服务端口（Django 8000 / Nginx 80）。

_DEV_KNOWLEDGE_KEYS = (
    "AGENT_DEV_PUBLISHED_CORPUS_ID",
    "AGENT_DEV_KNOWLEDGE_PERSIST_DIR",
    "AGENT_DEV_KNOWLEDGE_MODEL_PATH",
)

class DevServerConfigError(RuntimeError):
    """本地开发启动配置缺失/非法（fail-closed，绝不回退默认模型）。"""


def load_model_factory(path: str):
    """解析 ``module:attr`` 工厂路径并返回可调用对象（不调用）。"""
    return _load_factory(path, "AGENT_DEV_MODEL_FACTORY")


def _load_factory(path: str, env_name: str):
    """``module:attr`` 工厂路径解析（共享实现；各 env 错误文案点名自身）。"""
    if ":" not in path:
        raise DevServerConfigError(
            f"{env_name} 必须是 'module:attr' 形式"
            "（如 'my_pkg.models:build_model'）"
        )
    module_name, _, attr_name = path.partition(":")
    if not module_name or not attr_name:
        raise DevServerConfigError(
            f"{env_name} 路径不完整: {path!r}"
        )
    try:
        module = importlib.import_module(module_name)
        factory = getattr(module, attr_name)
    except ImportError as exc:
        raise DevServerConfigError(
            f"{env_name} 模块无法导入: {module_name!r}"
            f"（{exc.__class__.__name__}）"
        ) from None
    except AttributeError:
        raise DevServerConfigError(
            f"模块 {module_name!r} 中不存在 {attr_name!r}"
        ) from None
    if not callable(factory):
        raise DevServerConfigError(
            f"{env_name} 指向的对象不可调用"
        )
    return factory


def parse_dev_port(port_text: str) -> int:
    """端口解析与范围校验（fail-closed：非整数或越界一律拒绝）。"""
    try:
        port = int(port_text)
    except ValueError:
        raise DevServerConfigError(
            f"AGENT_DEV_PORT 不是合法端口: {port_text!r}"
        ) from None
    if not 1 <= port <= 65535:
        raise DevServerConfigError(
            f"AGENT_DEV_PORT 超出合法范围 1-65535: {port_text!r}"
        )
    return port


def _validate_verify_url(url: str) -> None:
    """身份验证 URL 必须是含主机名的 http(s) URL（fail-closed）。"""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise DevServerConfigError(
            "AGENT_DEV_IDENTITY_VERIFY_URL 必须是含主机名的"
            " http(s) URL"
        )


def _assert_no_running_loop() -> None:
    """同步资源入口的安全前提：当前没有运行中的事件循环。

    同步路径无法 ``await`` ``aclose``——在运行中的事件循环内装配一旦
    失败，局部创建的 HTTP 客户端将无人持有且无法关闭（C3.6 确认的泄漏
    形态）。因此同步入口在此 fail-closed（在创建任何资源之前），异步
    调用方必须改用 ``build_dev_composition_async`` /
    ``close_dev_composition_async``。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise DevServerConfigError(
        "同步装配/清理入口不得在运行中的事件循环内调用"
        "（HTTP 客户端无法同步安全关闭）；"
        "请使用 build_dev_composition_async / close_dev_composition_async"
    )


def _warn_cleanup_failed(name: str, exc: Exception) -> None:
    """退出清理失败的统一提示：一行、仅类型名、无内部异常文本。"""
    print(
        f"警告: 退出清理 {name} 未完全成功（{type(exc).__name__}）",
        file=sys.stderr,
    )


async def _close_composition_async(composition) -> None:
    """优先走组合根异步关闭（真实 provider client），兼容旧同步替身。"""
    aclose = getattr(composition, "aclose", None)
    if callable(aclose):
        await aclose()
    else:
        composition.close()


def _close_composition_sync(composition) -> None:
    """同步 CLI 的组合根关闭；异步 owner 经独立事件循环安全释放。"""
    aclose = getattr(composition, "aclose", None)
    if callable(aclose):
        _assert_no_running_loop()
        asyncio.run(aclose())
    else:
        composition.close()


async def _close_model_if_owned_async(model: object) -> None:
    """组合根尚未返回时，dev 入口仍负责释放已构造的真实模型。"""
    aclose = getattr(model, "aclose", None)
    if callable(aclose):
        await aclose()


def _close_model_if_owned_sync(model: object) -> None:
    aclose = getattr(model, "aclose", None)
    if callable(aclose):
        _assert_no_running_loop()
        asyncio.run(aclose())


def _load_dev_model_and_verify_url(
    env: dict[str, str] | None,
    read_tool_descriptors: tuple = (),
) -> tuple[dict[str, str], object, str, StaticToolCatalog]:
    """共享 fail-closed 校验段（零资源）：env 缺失/工厂/step/URL。

    ``read_tool_descriptors`` 为可选的非遗资料只读工具描述符（B07-C33）；
    仅在查询能力已装配时非空——目录与执行器必须同源，否则模型会调到一个
    必然报"工具不存在"的名字。返回 ``(env_copy, model, verify_url,
    tool_catalog)``；任何失败发生时尚未创建任何资源（连接池由组合根在
    装配段自管，HTTP 客户端尚未创建）。
    """
    env = load_local_dev_environment(env)
    factory_path = env.get("AGENT_DEV_MODEL_FACTORY", "").strip()
    verify_url = env.get("AGENT_DEV_IDENTITY_VERIFY_URL", "").strip()
    canonical_llm_present = any(
        key.startswith("LLM_")
        for key in env
    )
    missing = [
        name for name, value in (
            ("AGENT_DEV_IDENTITY_VERIFY_URL", verify_url),
        ) if not value
    ]
    if not factory_path and not canonical_llm_present:
        missing.append("AGENT_DEV_MODEL_FACTORY 或 LLM_*")
    if missing:
        raise DevServerConfigError(
            "本地开发启动缺少必需环境变量: " + ", ".join(missing)
            + "（canonical 无默认模型路径；env 清单见 Agent/.env.example）"
        )
    # B07-C22 二期：模型侧交互工具（ask_user 提问 / update_draft 写草稿）
    # 的描述符目录——真实 canonical 模型经它获得工具 schema；同一目录
    # 也传给组合根（allowed_tools 解析与 executor 授权同源）。fake 工厂
    # 路径（测试）不消费目录，但传入保持装配路径单一。
    # 延迟加载：低频工具的完整 input_schema 不进每步重发的工具列表，由模型经
    # search_tools 按需拉取。21 个工具的完整 schema 每步重发约 5.3k est tokens，
    # 而其中多数工具在一次 Run 里不会被调用（对齐 Claude Code 的 deferred 工具、
    # deepseek-harness 的 tool_search）。
    #
    # 判定口径是**使用频率**，不是"看起来高级"：核心工具（提问、读/写草稿、
    # 取收藏、开始规划、取技能）必须常驻，否则模型连"该调什么"都要多花一轮。
    _DEFERRED_TOOLS = frozenset({
        "query_heritage", "query_nearby", "query_heritage_graph",
        "search_heritage_knowledge", "lookup_travel_location",
        "lookup_travel_weather", "lookup_travel_places",
        "lookup_travel_route", "lookup_travel_transit",
        "internet_search", "fetch_webpage",
    })
    tool_catalog = StaticToolCatalog([
        build_ask_user_descriptor(),
        build_favorites_descriptor(),
        build_start_planning_descriptor(),
        build_update_draft_descriptor(),
        build_search_tools_descriptor(),
        *read_tool_descriptors,
    ], deferred=_DEFERRED_TOOLS)
    # C40：生产模型统一读取 LLM_*；显式测试工厂路径仍优先。
    model = (
        load_model_factory(factory_path)()
        if factory_path
        else build_canonical_production_model(
            env, limits=load_runtime_limits(env), tool_catalog=tool_catalog,
        )
    )
    step = getattr(model, "step", None)
    if not callable(step):
        raise DevServerConfigError(
            "模型工厂返回值不符合 canonical RuntimeModel 协议"
            "（缺少可调用的 async step(request)）"
        )
    _validate_verify_url(verify_url)
    return env, model, verify_url, tool_catalog


def _load_dev_knowledge_retrieval_factory(
    env: dict[str, str],
) -> Callable[[PersistenceComponents], tuple[object, Callable[[], None]]] | None:
    """可选装配已发布知识库，三键必须同时给出。

    这是本地开发的显式 opt-in：不扫描目录、不选择任意 ready revision，必须
    指定 corpus id；实际 active revision 仍由 MySQL 发布指针裁决。缺省时
    延续 canonical "知识能力未装配"语义，而不是回退旧 Chroma。
    """
    values = {key: env.get(key, "").strip() for key in _DEV_KNOWLEDGE_KEYS}
    present = [key for key, value in values.items() if value]
    if not present:
        return None
    if len(present) != len(_DEV_KNOWLEDGE_KEYS):
        missing = [key for key in _DEV_KNOWLEDGE_KEYS if not values[key]]
        raise DevServerConfigError(
            "本地已发布知识库配置必须三键同时提供，缺少: "
            + ", ".join(missing)
        )

    corpus_id = values["AGENT_DEV_PUBLISHED_CORPUS_ID"]
    persist_dir = values["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"]
    model_path = values["AGENT_DEV_KNOWLEDGE_MODEL_PATH"]

    def _factory(
        persistence: PersistenceComponents,
    ) -> tuple[object, Callable[[], None]]:
        provider = LocalBgeEmbeddingProvider(model_path)
        try:
            service = CorpusIngestionService(
                store=MySqlKnowledgeCorpusStore(persistence.pool),
                index_factory=lambda revision_id: ChromaVectorIndex(
                    persist_dir=persist_dir,
                    collection=corpus_collection_name(revision_id),
                ),
            )
            retrieval = service.assemble_published_retrieval(
                corpus_id,
                embedding_provider=provider,
            )
            if retrieval is None:
                raise DevServerConfigError(
                    "指定 corpus 没有已发布 revision，拒绝以空知识库启动"
                )
            return retrieval, provider.close
        except Exception:
            provider.close()
            raise

    return _factory


def _load_dev_travel_generation(env: dict[str, str]):
    """可选装配旅行候选生成能力包（``AGENT_DEV_TRAVEL_PROVIDER_FACTORY``）。

    显式 opt-in（B07-C11-E）：``module:attr`` 指向无参工厂，返回含
    ``planner``（确定性规划引擎）与可选 ``geocoding`` 的能力包。未设置 =
    生成能力未装配（start fail-closed 503，默认组合根不因 env 存在自动
    启用）；设置但工厂异常/返回值缺 ``planner`` → fail-closed 启动失败，
    不静默降级为无生成能力。工厂实现方自行负责 provider 的显式装配与
    生命周期（组合根不接手工厂内部资源）。
    """
    path = env.get("AGENT_DEV_TRAVEL_PROVIDER_FACTORY", "").strip()
    if not path:
        return None
    factory = _load_factory(path, "AGENT_DEV_TRAVEL_PROVIDER_FACTORY")
    package = factory()
    if getattr(package, "planner", None) is None:
        raise DevServerConfigError(
            "AGENT_DEV_TRAVEL_PROVIDER_FACTORY 返回值缺少 planner"
            "（确定性规划引擎）"
        )
    return package


def _load_dev_heritage_query_source(
    env: dict[str, str],
):
    """可选装配非遗资料只读查询源（B07-C33）。

    ``AGENT_CORPUS_DB_*`` 五键全缺 → ``None``：查询能力缺席，模型
    侧两个只读工具**不注册**（模型看不到不存在的工具，比给一个必然报错
    的工具干净；与"知识能力未装配"同一语义）。任一键出现即要求齐备，
    半配置属配置错误 → fail-closed 启动失败，不静默少装。

    reader 自身不持连接（每次查询建只读连接、用完即关），故装配期零资源，
    无需在组合根关闭路径上登记。
    """
    values = {key: (env.get(key) or "").strip() for key in RO_DB_KEYS}
    present = [key for key, value in values.items() if value]
    if not present:
        return None
    if len(present) != len(RO_DB_KEYS):
        missing = [key for key in RO_DB_KEYS if not values[key]]
        raise DevServerConfigError(
            "heritage_db 只读凭据必须五键同时提供，缺少: " + ", ".join(missing)
        )
    try:
        return MySqlHeritageQuerySource(**read_ro_db_config(env))
    except TravelAssemblyError as exc:
        raise DevServerConfigError(str(exc)) from exc


def _load_dev_heritage_read_tools(env: dict[str, str]) -> HeritageReadTools:
    """查询源缺席 → 空工具包（目录与执行器同时为空，不留半装配面）。"""
    source = _load_dev_heritage_query_source(env)
    if source is None:
        return HeritageReadTools()
    return build_heritage_read_tools(lambda: source)


def _load_dev_graph_read_tools(env: dict[str, str]) -> KnowledgeReadTools:
    """Attach existing Neo4j heritage facts as an optional, read-only capability.

    T4-2：图谱查询带熔断（连续失败达阈值 → 开窗期零网络调用直接
    KNOWLEDGE_DEGRADED；半开单探针）——Neo4j 不可达时不再让每个查询
    都阻塞到超时。
    """
    try:
        reader = load_graph_reader(env)
    except ValueError as exc:
        raise DevServerConfigError(str(exc)) from None
    if reader is None:
        return KnowledgeReadTools()
    from Agent.runtime.middlewares.error_resilience import ProviderCircuitBreaker

    # 熔断两键独立解析（不借 load_runtime_limits —— 后者要求全套 Run 限制
    # 配置存在，而图谱能力可单独装配；键名/默认值与 limits 字段一致）。
    try:
        threshold = int(str(env.get("AGENT_KG_BREAKER_THRESHOLD", "3")).strip())
        open_seconds = int(str(
            env.get("AGENT_KG_BREAKER_OPEN_SECONDS", "60")).strip())
    except (TypeError, ValueError) as exc:
        raise DevServerConfigError(
            "AGENT_KG_BREAKER_THRESHOLD/OPEN_SECONDS 必须是整数") from exc
    if threshold < 1 or open_seconds < 1:
        raise DevServerConfigError(
            "AGENT_KG_BREAKER_THRESHOLD/OPEN_SECONDS 必须是正整数")
    breaker = ProviderCircuitBreaker(
        threshold=threshold, recovery_seconds=float(open_seconds))
    return build_graph_read_tools(reader, breaker=breaker)


def _favorites_url_from_verify_url(verify_url: str) -> str:
    """由 verify URL 派生收藏 bridge URL（同 Django 服务、同路径族）。

    ``.../agent-auth/verify/`` → ``.../agent-auth/favorites/``；非同族
    URL 在装配期 fail-closed（收藏 bridge 必须与身份验证同源同信任域）。
    """
    marker = "/agent-auth/verify/"
    if not verify_url.endswith(marker):
        raise ValueError(
            "收藏 bridge URL 只能由同族 verify URL 派生（/agent-auth/verify/ 结尾）"
        )
    return verify_url[: -len(marker)] + "/agent-auth/favorites/"


def build_dev_composition(env: dict[str, str] | None = None):
    """按 dev 环境装配 canonical 组合根（同步入口，fail-closed）。

    **仅用于没有运行中事件循环的上下文**（同步嵌入调用方）：
    创建任何资源之前断言当前无运行中的事件循环，否则抛
    :class:`DevServerConfigError`——异步调用方必须改用
    :func:`build_dev_composition_async`。

    返回 ``(app, composition, http_client)``；调用方负责在退出时
    :func:`close_dev_composition`。装配路径上任何一步失败都不留下
    连接池或 HTTP 客户端（组合根失败时其内部已释放池；create_app
    失败时本入口释放 composition 与客户端）。
    """
    # 归一在前：CLI 路径以 ``env=None`` 调用本入口，而只读工具装配要读
    # 具体键；先取快照再装配，后续各 _load_* 收到的一律是 dict。
    env = load_local_dev_environment(env)
    heritage_read = _load_dev_heritage_read_tools(env)
    graph_read = _load_dev_graph_read_tools(env)
    travel_generation = _load_dev_travel_generation(env)
    # D-22 薄注册：装配期握手 + list_tools 发现（失败降级为薄工具缺席，
    # 进程照常启动）。同步入口在资源创建前断言无运行中事件循环，此处
    # asyncio.run 一次完成发现并缓存到 bundle。
    if getattr(travel_generation, "mcp_client", None) is not None:
        asyncio.run(travel_generation.discover_mcp_read_tools())
    mcp_read = build_amap_mcp_tools(travel_generation)
    travel_read = build_travel_read_tools(travel_generation)
    web_research = build_web_research_tools()
    # 技能：装配期校验全部 SKILL.md（写坏了要在启动时就知道），同一实例既供
    # 上下文目录（Level 1）也供 load_skill 工具（Level 2/3），避免两处各扫一遍。
    skill_loader = FileSystemSkillLoader()
    knowledge_retrieval_factory = _load_dev_knowledge_retrieval_factory(env)
    composition_ref: list = []
    rag_read = (build_rag_read_tools(lambda: composition_ref[0])
                if knowledge_retrieval_factory is not None else KnowledgeReadTools())
    env, model, verify_url, tool_catalog = _load_dev_model_and_verify_url(
        env, (*heritage_read.descriptors, *graph_read.descriptors,
              *travel_read.descriptors, *mcp_read.descriptors,
              *rag_read.descriptors,
              *web_research.descriptors, research_descriptor(), conversation_history_descriptor(), execution_history_descriptor(),
              build_read_spill_descriptor(),
              build_load_skill_descriptor(),
              read_working_draft_descriptor(),
              edit_working_draft_descriptor(),
              report_task_descriptor(), simplified_report_descriptor()),
    )
    _assert_no_running_loop()  # 零资源 fail-closed（见 docstring）
    # 客户端显式注入（身份提供方不持有全局连接）；超时与 provider 默认一致。
    http_client = httpx.AsyncClient(timeout=5.0)
    composition = None
    try:
        identity = DjangoSessionIdentityProvider(verify_url, http_client)
        # update_draft 的存储依赖在组合根构建 persistence 后才存在：
        # 惰性解析（首次工具调用时取值），组合根成功后立即填充。
        planning_store_ref: list = []
        composition_kwargs = {
            "env": env,
            "model": model,
            "executor": ToolExecutor(
                [
                    build_start_planning_tool(
                        lambda: planning_store_ref[0] if planning_store_ref else None
                    ),
                    build_update_draft_tool(
                        lambda: planning_store_ref[0] if planning_store_ref else None
                    ),
                    build_favorites_tool(),
                    *(capture_research_tool(tool, lambda: composition_ref[0])
                      for tool in (*heritage_read.tools, *graph_read.tools,
                                   *travel_read.tools, *mcp_read.tools,
                                   *rag_read.tools,
                                   *web_research.tools)),
                    build_research_reader(lambda: composition_ref[0]),
                    build_conversation_history_reader(lambda: composition_ref[0]),
                    build_execution_history_reader(),
                    # T2-2 读回工具：组合根惰性解析（composition_ref 装配后
                    # 才有 spill_store；模型只读本 Run 自己的落盘内容）。
                    build_read_spill_tool(
                        lambda: getattr(composition_ref[0], "spill_store", None)
                        if composition_ref else None),
                    build_load_skill_tool(skill_loader),
                    build_search_tools_tool(tool_catalog),
                    build_read_working_draft_tool(
                        lambda: composition_ref[0] if composition_ref else None,
                        _working_place_scope_provider(composition_ref)),
                    build_edit_working_draft_tool(
                        lambda: composition_ref[0] if composition_ref else None,
                        _working_place_scope_provider(composition_ref)),
                    build_report_task_tool(lambda: composition_ref[0]),
                    build_simplified_report_tool(lambda: composition_ref[0]),
                ],
                default_timeout_seconds=10,
            ),
            "tool_catalog": tool_catalog,
            "identity_provider": identity,
            "favorites_provider": DjangoFavoritesProvider(
                _favorites_url_from_verify_url(verify_url), http_client
            ),
            "travel_generation": travel_generation,
            # B07-C5 Profile 策略：不装配时 HarnessDependencies.profile_policy
            # 恒为 None，使"工具白名单收紧"与"声明需要知识却无检索器即
            # fail-closed"两条治理路径永不生效。工作台默认档不收紧
            # （permitted_tool_names=None）、不强制知识检索，故接线不改变既有
            # 能力面；受限档 heritage_qa_policy() 留给纯问答入口。
            "profile_policy": default_workbench_policy(),
            # §7.2 技能：不装配时 loader 为 None，组装层技能目录为空、load_skill
            # 也无从取正文——技能永不生效（"实现了、测过、没接上"）。装配后
            # 目录（name+description）常驻模型上下文，技能正文由模型经 load_skill
            # 按需取回（规范做法：选择权归模型，不由程序匹配关键词）。
            "skill_loader": skill_loader,
        }
        if knowledge_retrieval_factory is not None:
            composition_kwargs["knowledge_retrieval_factory"] = (
                knowledge_retrieval_factory
            )
        composition = build_canonical_persistent_composition(
            **composition_kwargs,
        )
        planning_store_ref.append(composition.persistence.planning_store)
        composition_ref.append(composition)
        # T4-1 启动扫描：装配完成、HTTP 就绪前。report（默认）只读并写报告，
        # enforce 才按孤儿策略落终态——清理是不可逆动作，默认不自动执行。
        from Agent.runtime.startup_reconcile import (
            reconcile_startup,
            resolve_startup_mode,
        )

        reconcile_startup(getattr(composition.deps, "harness", None),
                          mode=resolve_startup_mode(env))
        # T4-3 自动退休：同步装配入口无法启动异步调度（await outside
        # async）——调度仅在异步入口（build_dev_composition_async）启动；
        # 同步入口**不启动**（启用时须用异步入口）。
        app = create_app(composition.deps)
    except Exception:
        # 装配失败即释放已构造的资源（清理失败不掩盖原始装配异常）。
        try:
            if composition is not None:
                _close_composition_sync(composition)
            else:
                _close_model_if_owned_sync(model)
        except Exception:  # noqa: BLE001 — 清理尽力而为
            pass
        try:
            _close_http_client_sync(http_client)
        except Exception:  # noqa: BLE001 — 清理尽力而为
            pass
        raise
    return app, composition, http_client


async def build_dev_composition_async(env: dict[str, str] | None = None):
    """按 dev 环境装配 canonical 组合根（异步入口，B07-C3.7）。

    fail-closed 校验与装配顺序与 :func:`build_dev_composition` 一致；
    差异仅在资源失败路径——局部创建的 HTTP 客户端经
    ``await http_client.aclose()`` **在本函数内真正关闭**（C3.6 缺陷
    修正：不再跳过、不依赖调用方取得未返回的局部对象）。

    返回 ``(app, composition, http_client)``；成功后 ownership 交调用方，
    退出时必须 ``await close_dev_composition_async(composition,
    http_client)``（幂等）。
    """
    # 归一在前：CLI 路径以 ``env=None`` 调用本入口，而只读工具装配要读
    # 具体键；先取快照再装配，后续各 _load_* 收到的一律是 dict。
    env = load_local_dev_environment(env)
    heritage_read = _load_dev_heritage_read_tools(env)
    graph_read = _load_dev_graph_read_tools(env)
    travel_generation = _load_dev_travel_generation(env)
    # D-22 薄注册：装配期握手 + list_tools 发现（失败降级为薄工具缺席，
    # 进程照常启动）；异步入口直接 await。
    if getattr(travel_generation, "mcp_client", None) is not None:
        await travel_generation.discover_mcp_read_tools()
    mcp_read = build_amap_mcp_tools(travel_generation)
    travel_read = build_travel_read_tools(travel_generation)
    web_research = build_web_research_tools()
    # 技能：装配期校验全部 SKILL.md（写坏了要在启动时就知道），同一实例既供
    # 上下文目录（Level 1）也供 load_skill 工具（Level 2/3），避免两处各扫一遍。
    skill_loader = FileSystemSkillLoader()
    knowledge_retrieval_factory = _load_dev_knowledge_retrieval_factory(env)
    composition_ref: list = []
    rag_read = (build_rag_read_tools(lambda: composition_ref[0])
                if knowledge_retrieval_factory is not None else KnowledgeReadTools())
    env, model, verify_url, tool_catalog = _load_dev_model_and_verify_url(
        env, (*heritage_read.descriptors, *graph_read.descriptors,
              *travel_read.descriptors, *mcp_read.descriptors,
              *rag_read.descriptors,
              *web_research.descriptors, research_descriptor(), conversation_history_descriptor(), execution_history_descriptor(),
              build_read_spill_descriptor(),
              build_load_skill_descriptor(),
              read_working_draft_descriptor(),
              edit_working_draft_descriptor(),
              report_task_descriptor(), simplified_report_descriptor()),
    )
    http_client = httpx.AsyncClient(timeout=5.0)
    composition = None
    try:
        identity = DjangoSessionIdentityProvider(verify_url, http_client)
        # update_draft 的存储依赖在组合根构建 persistence 后才存在：
        # 惰性解析（首次工具调用时取值），组合根成功后立即填充。
        planning_store_ref: list = []
        composition_kwargs = {
            "env": env,
            "model": model,
            "executor": ToolExecutor(
                [
                    build_start_planning_tool(
                        lambda: planning_store_ref[0] if planning_store_ref else None
                    ),
                    build_update_draft_tool(
                        lambda: planning_store_ref[0] if planning_store_ref else None
                    ),
                    build_favorites_tool(),
                    *(capture_research_tool(tool, lambda: composition_ref[0])
                      for tool in (*heritage_read.tools, *graph_read.tools,
                                   *travel_read.tools, *mcp_read.tools,
                                   *rag_read.tools,
                                   *web_research.tools)),
                    build_research_reader(lambda: composition_ref[0]),
                    build_conversation_history_reader(lambda: composition_ref[0]),
                    build_execution_history_reader(),
                    # T2-2 读回工具：组合根惰性解析（composition_ref 装配后
                    # 才有 spill_store；模型只读本 Run 自己的落盘内容）。
                    build_read_spill_tool(
                        lambda: getattr(composition_ref[0], "spill_store", None)
                        if composition_ref else None),
                    build_load_skill_tool(skill_loader),
                    build_search_tools_tool(tool_catalog),
                    build_read_working_draft_tool(
                        lambda: composition_ref[0] if composition_ref else None,
                        _working_place_scope_provider(composition_ref)),
                    build_edit_working_draft_tool(
                        lambda: composition_ref[0] if composition_ref else None,
                        _working_place_scope_provider(composition_ref)),
                    build_report_task_tool(lambda: composition_ref[0]),
                    build_simplified_report_tool(lambda: composition_ref[0]),
                ],
                default_timeout_seconds=10,
            ),
            "tool_catalog": tool_catalog,
            "identity_provider": identity,
            "favorites_provider": DjangoFavoritesProvider(
                _favorites_url_from_verify_url(verify_url), http_client
            ),
            "travel_generation": travel_generation,
            # B07-C5 Profile 策略：不装配时 HarnessDependencies.profile_policy
            # 恒为 None，使"工具白名单收紧"与"声明需要知识却无检索器即
            # fail-closed"两条治理路径永不生效。工作台默认档不收紧
            # （permitted_tool_names=None）、不强制知识检索，故接线不改变既有
            # 能力面；受限档 heritage_qa_policy() 留给纯问答入口。
            "profile_policy": default_workbench_policy(),
            # §7.2 技能：不装配时 loader 为 None，组装层技能目录为空、load_skill
            # 也无从取正文——技能永不生效（"实现了、测过、没接上"）。装配后
            # 目录（name+description）常驻模型上下文，技能正文由模型经 load_skill
            # 按需取回（规范做法：选择权归模型，不由程序匹配关键词）。
            "skill_loader": skill_loader,
        }
        if knowledge_retrieval_factory is not None:
            composition_kwargs["knowledge_retrieval_factory"] = (
                knowledge_retrieval_factory
            )
        composition = build_canonical_persistent_composition(**composition_kwargs)
        planning_store_ref.append(composition.persistence.planning_store)
        from Agent.runtime.startup_reconcile import (
            reconcile_startup,
            resolve_startup_mode,
        )

        reconcile_startup(getattr(composition.deps, "harness", None),
                          mode=resolve_startup_mode(env))
        # T4-3 自动退休（P0-N0 审核修正）：异步入口在这里**真正启动**调度
        # ——此前只有全局注册表与 close 停止循环、从未 append，启用键是摆设。
        from Agent.runtime.auto_retirement import (
            AutoRetirementScheduler,
            load_auto_retirement_config,
        )

        scheduler = AutoRetirementScheduler(
            getattr(composition.deps, "harness", None),
            load_auto_retirement_config(env))
        if scheduler.enabled:
            await scheduler.start()
            _ACTIVE_AUTO_RETIREMENT.append(scheduler)
        composition_ref.append(composition)
        app = create_app(composition.deps)
    except Exception:
        # 装配失败即释放已构造的资源（清理失败不掩盖原始装配异常）。
        # P2-1（T4 复核）：已启动的自动退休调度必须一并停止——否则它持有
        # 已关闭的 harness 继续周期扫描，且注册表残留到下一次任意 close。
        while _ACTIVE_AUTO_RETIREMENT:
            scheduler = _ACTIVE_AUTO_RETIREMENT.pop()
            try:
                await scheduler.stop()
            except Exception:  # noqa: BLE001 — 停止失败不掩盖原始异常
                pass
        try:
            if composition is not None:
                await _close_composition_async(composition)
            else:
                await _close_model_if_owned_async(model)
        except Exception:  # noqa: BLE001 — 清理尽力而为
            pass
        try:
            await http_client.aclose()
        except Exception:  # noqa: BLE001 — 清理尽力而为
            pass
        raise
    return app, composition, http_client


def _close_http_client_sync(client: httpx.AsyncClient) -> None:
    """同步上下文关闭 ``httpx.AsyncClient``。

    运行中的事件循环内**抛出**（fail-closed，C3.7 修正：不再静默跳过
    ——跳过即泄漏）。C3.7.1 起同步 :func:`close_dev_composition` 在
    入口处即断言无运行中事件循环（零部分清理），loop 内不会到达此处；
    保留本断言作为内部函数自身的安全前提（直接调用者仍受保护）。
    """
    _assert_no_running_loop()
    asyncio.run(client.aclose())


def close_dev_composition(composition, http_client: httpx.AsyncClient) -> None:
    """退出清理（同步入口，幂等可重复）。

    **仅适用于没有运行中事件循环的上下文**（同步嵌入调用方）：
    入口处在执行**任何部分清理之前**断言当前无运行中的事件循环，命中
    即抛 :class:`DevServerConfigError`——否则会出现"组合根已关闭、
    HTTP 客户端未关闭"的半完成状态（C3.7 曾把该形态当"stderr 警告后
    返回"处理，C3.7.1 修正为零清理 fail-closed）。异步调用方必须改用
    :func:`close_dev_composition_async`。

    通过入口断言后，连接池与 HTTP 客户端各自兜底释放：任一清理失败不
    掩盖调用方正在传播的原始异常，也不阻断其余清理项（仅向 stderr 输出
    一行类型名提示，不含内部异常文本）。
    """
    _assert_no_running_loop()  # 零部分清理 fail-closed（见 docstring）
    for name, action in (
        ("composition.close", lambda: _close_composition_sync(composition)),
        ("http_client.aclose", lambda: _close_http_client_sync(http_client)),
    ):
        try:
            action()
        except Exception as exc:  # noqa: BLE001 — 退出清理尽力而为
            _warn_cleanup_failed(name, exc)


async def close_dev_composition_async(composition, http_client) -> bool:
    """退出清理（异步入口，幂等可重复；B07-C3.7）。

    语义与 :func:`close_dev_composition` 一致：连接池（同步 ``close``）
    与 HTTP 客户端（``await aclose``）各自兜底，任一失败不掩盖调用方
    正在传播的原始异常、不阻断其余清理项（stderr 一行类型名提示）。
    """
    complete = True
    # T4-3：先停自动退休调度（后台任务不得跨装配存活）。
    while _ACTIVE_AUTO_RETIREMENT:
        scheduler = _ACTIVE_AUTO_RETIREMENT.pop()
        try:
            await scheduler.stop()
        except Exception:  # noqa: BLE001 — 停止失败不阻断其余清理
            complete = False
    for name, action, timeout in (
        ("composition.close", lambda: _close_composition_async(composition),
         _DEV_COMPOSITION_CLOSE_TIMEOUT_SECONDS),
        ("http_client.aclose", http_client.aclose, _DEV_HTTP_CLOSE_TIMEOUT_SECONDS),
    ):
        task = asyncio.create_task(action())
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:
            task.cancel()
            task.add_done_callback(_observe_cleanup_task)
            _warn_cleanup_failed(name, RuntimeError("cancelled"))
            complete = False
            continue
        if not done:
            task.cancel()
            task.add_done_callback(_observe_cleanup_task)
            _warn_cleanup_failed(name, TimeoutError("deadline"))
            complete = False
            continue
        try:
            task.result()
        except Exception as exc:  # noqa: BLE001 — 退出清理尽力而为
            _warn_cleanup_failed(name, exc)
            complete = False
    return complete


def _observe_cleanup_task(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:
        pass


def _arm_cli_shutdown_watchdog():
    """CLI-only last resort for a stuck asyncio.run/interpreter shutdown."""
    def force_exit() -> None:
        print(
            "警告: 停服清理超过最终期限，CLI 以异常退出码 70 结束",
            file=sys.stderr,
            flush=True,
        )
        os._exit(_DEV_CLI_WATCHDOG_EXIT_CODE)

    timer = threading.Timer(_DEV_CLI_WATCHDOG_SECONDS, force_exit)
    # The guard itself must keep the process alive when asyncio.run returned
    # with incomplete cleanup (daemon timers are discarded at interpreter exit).
    timer.daemon = False
    timer.start()
    return timer


def _set_cli_watchdog():
    global _CLI_SHUTDOWN_WATCHDOG
    _CLI_SHUTDOWN_WATCHDOG = _arm_cli_shutdown_watchdog()
    return _CLI_SHUTDOWN_WATCHDOG


def _finish_cli_shutdown_watchdog() -> None:
    """Cancel only after asyncio.run returns and no shutdown work remains."""
    timer = _CLI_SHUTDOWN_WATCHDOG
    if timer is None or not _CLI_SHUTDOWN_CLEANUP_COMPLETE:
        return
    current = threading.current_thread()
    blocking_workers = any(
        thread is not current and thread is not timer
        and thread.ident not in _CLI_INITIAL_THREAD_IDS
        and thread.is_alive() and not thread.daemon
        for thread in threading.enumerate()
    )
    if not blocking_workers:
        timer.cancel()


async def _serve_dev(host: str, port: int, *, arm_watchdog=None) -> None:
    """Build, serve and close loop-bound resources in one event loop."""
    global _CLI_SHUTDOWN_CLEANUP_COMPLETE
    global _CLI_INITIAL_THREAD_IDS
    app, composition, http_client = await build_dev_composition_async()
    # Threads created while importing/building the application are part of the
    # runtime baseline. Only a new non-daemon thread still alive after resource
    # closure can keep this CLI from exiting.
    _CLI_INITIAL_THREAD_IDS = {
        thread.ident for thread in threading.enumerate()
        if thread.ident is not None
    }
    try:
        server = uvicorn.Server(
            uvicorn.Config(app, host=host, port=port, log_level="info")
        )
        await server.serve()
    finally:
        # Uvicorn replays SIGINT after graceful shutdown. asyncio.Runner then
        # cancels this task at the first await in cleanup; shield resource close
        # and wait for it before propagating cancellation to the CLI boundary.
        # Task-affine resources (MCP/AnyIO scopes) must close in their own
        # lifetime owner; their aclose only notifies/joins that owner here.
        if arm_watchdog is not None:
            arm_watchdog()
        cleanup = asyncio.create_task(
            close_dev_composition_async(composition, http_client)
        )
        cleanup_complete = False
        deadline = asyncio.get_running_loop().time() + (
            _DEV_COMPOSITION_CLOSE_TIMEOUT_SECONDS + _DEV_HTTP_CLOSE_TIMEOUT_SECONDS + 2
        )
        try:
            cleanup_complete = await asyncio.wait_for(
                asyncio.shield(cleanup),
                timeout=_DEV_COMPOSITION_CLOSE_TIMEOUT_SECONDS
                + _DEV_HTTP_CLOSE_TIMEOUT_SECONDS + 1,
            )
        except asyncio.CancelledError:
            # Uvicorn's first SIGINT cancellation may arrive while closing.
            # Continue only to the same absolute deadline; a second Ctrl+C is
            # allowed to escape to the CLI watchdog instead of joining forever.
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                done, _ = await asyncio.wait({cleanup}, timeout=remaining)
                if done:
                    cleanup_complete = cleanup.result()
                else:
                    cleanup.cancel()
            except asyncio.CancelledError:
                cleanup.cancel()
            except Exception:  # noqa: BLE001 — 不让清理结果掩盖退出信号
                cleanup_complete = False
            finally:
                _CLI_SHUTDOWN_CLEANUP_COMPLETE = cleanup_complete
            raise
        except TimeoutError as exc:
            cleanup.cancel()
            _warn_cleanup_failed("shutdown.deadline", exc)
        finally:
            _CLI_SHUTDOWN_CLEANUP_COMPLETE = cleanup_complete


# ``__file__`` = Agent/bootstrap/dev_server.py：parents[1] 才是 Agent，
# 日志落在 ``Agent/logs/dev_server.log``（与运维日志 ops/ 同处）。曾误用
# parents[2] 写到**仓库根** ``logs/``，与文档承诺的位置不符。
_DEV_LOG_PATH = Path(__file__).resolve().parents[1] / "logs" / "dev_server.log"


class _Tee:
    """把写入同时送到原流与日志文件（控制台行为不变）。"""

    def __init__(self, *streams) -> None:
        self._streams = streams

    def write(self, data):
        for stream in self._streams:
            try:
                stream.write(data)
            except Exception:  # 任一目标失败不得影响另一目标
                pass
        return len(data)

    def flush(self) -> None:
        for stream in self._streams:
            try:
                stream.flush()
            except Exception:
                pass

    def isatty(self) -> bool:  # uvicorn/argparse 会问
        return False

    def __getattr__(self, name):
        return getattr(self._streams[0], name)


def _install_dev_log():
    """把 stdio 接到 ``logs/dev_server.log``（追加）；返回还原函数。

    文件不可写时**不阻断启动**——日志是运维辅助，不构成启动前置条件。
    """
    original_out, original_err = sys.stdout, sys.stderr
    handle = None
    try:
        _DEV_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle = _DEV_LOG_PATH.open("a", encoding="utf-8", buffering=1)
        handle.write(
            f"\n===== dev server start {datetime.now(timezone.utc).isoformat()} =====\n"
        )
        sys.stdout = _Tee(original_out, handle)
        sys.stderr = _Tee(original_err, handle)
    except Exception:
        if handle is not None:
            handle.close()
        sys.stdout, sys.stderr = original_out, original_err
        return lambda: None

    def restore() -> None:
        sys.stdout, sys.stderr = original_out, original_err
        try:
            handle.close()
        except Exception:
            pass

    return restore


def main(*, cli_shutdown_guard: bool = False, install_log: bool = False) -> None:
    """CLI 阻塞入口；同一 asyncio.run 内完成运行与资源退出清理。

    ``install_log`` 只由 ``__main__`` 打开：把 stdout/stderr 同时落到
    ``logs/dev_server.log``（追加 + 启动横幅）。此前只有
    ``scripts/start_canonical_dev.py`` 会重定向输出，裸入口的日志只存在于
    控制台，事后无法回查（真机故障调查因此只能依赖数据库记录）。默认关闭是
    为了让测试等非服务调用方保持零副作用。
    """
    global _CLI_SHUTDOWN_CLEANUP_COMPLETE, _CLI_SHUTDOWN_WATCHDOG
    global _CLI_INITIAL_THREAD_IDS
    # host/port 先解析：端口非法时不进入装配，不产生任何资源。
    host = os.environ.get("AGENT_DEV_HOST", _DEV_DEFAULT_HOST).strip()
    try:
        port = parse_dev_port(
            os.environ.get("AGENT_DEV_PORT", _DEV_DEFAULT_PORT).strip()
        )
    except DevServerConfigError as exc:
        raise SystemExit(f"本地开发启动配置错误: {exc}") from None
    restore_log = _install_dev_log() if install_log else (lambda: None)
    _CLI_SHUTDOWN_CLEANUP_COMPLETE = False
    _CLI_SHUTDOWN_WATCHDOG = None
    _CLI_INITIAL_THREAD_IDS = {
        thread.ident for thread in threading.enumerate()
        if thread.ident is not None
    }
    try:
        if cli_shutdown_guard:
            asyncio.run(_serve_dev(host, port, arm_watchdog=_set_cli_watchdog))
        else:
            asyncio.run(_serve_dev(host, port))
    except KeyboardInterrupt:
        # Normal Ctrl+C termination, after the runner has completed cleanup.
        return
    except DevServerConfigError as exc:
        raise SystemExit(f"本地开发启动配置错误: {exc}") from None
    except RuntimeLimitsError as exc:
        # 限制配置非法（如 token 预算填 0）同属启动配置错误：给干净文案，
        # 不把 pydantic 校验栈直接甩给使用者。
        raise SystemExit(f"本地开发启动配置错误: {exc}") from None
    finally:
        if cli_shutdown_guard:
            _finish_cli_shutdown_watchdog()
        restore_log()


if __name__ == "__main__":
    main(cli_shutdown_guard=True, install_log=True)
