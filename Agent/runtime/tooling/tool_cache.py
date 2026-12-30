# -*- coding: utf-8 -*-
"""Run 内工具结果复用（tool result cache）。

同一 Run 中常有同一查询的改写重复（如地名加行政区前缀）。末尾「市」不再
折叠：``西安`` 与 ``西安市`` 在 provider 侧可能是不同候选，折叠会让补充
行政区的纠正查询命中旧结果而无法纠错。``loop_detection.extract_fingerprint``
负责识别同一查询，本模块负责识别后直接复用上次结果，避免重复执行与重复计费。

工作稿与研究记录的重复读取按运行内版本复用：首次或显式 ``force=true``
返回完整正文；状态未变化时再次读取只返回紧凑说明（避免相同的长篇正文
在后续步骤反复注入上下文）。任何改变工作稿/需求/报告指针的成功工具、
或新落库的研究记录都会使对应读取缓存失效。

生命周期：执行器在组合根创建一次、整个进程共用，缓存键必须带 Run/Thread
维度——否则第二个会话会拿到上一个会话的结果（证据链污染、天气/网页跨天
复用）。没有 Run/Thread 上下文的调用一律不缓存。

边界（fail-safe）：

- 只缓存**只读幂等**工具白名单；写工具永不缓存；
- 只缓存成功结果；失败结果下次照常重试；
- 键 = (run_id|thread_id, 工具名, 参数指纹)。知识工具按完整请求缓存，其余与循环检测同源。
- record/replay 模式不启用（回放要求每次命中录制序列）；
- 同批并行里重复的调用会**等首批执行完再取缓存**（否则并发全 miss）；
- 白名单之外、但描述符声明为无副作用只读（幂等 + 无 mutation_scope +
  非任务激活 + ``recovery_safe=True`` + 显式 ``persists_research=False``）
  的工具，在**整批都不含写/研究生产工具**时也做同批去重：name+规范化参数
  完全相同的调用只执行一次，其余复用结果副本；任一批含写/研究生产工具时
  保持现状，不做合并（避免同批状态依赖）；首查失败不合并；
- ``recovery_safe`` 只表达崩溃恢复可重试，**不**再作为"不落研究记录"的
  代理判定：研究生产资格以描述符显式 ``persists_research`` 字段为准
  （capture 包装的读取工具在描述符上显式标记），避免把高德 walking 等
  ``recovery_safe`` 但落研究记录的工具误当纯读取合并而丢失研究记录；
- 命中返回副本并带 ``cache_hit`` 标记（dict 结果）；缓存满时整体清空。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from dataclasses import replace
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

from Agent.runtime.middlewares.loop_detection import extract_fingerprint
from Agent.runtime.tooling.tool_names import WORKING_VIEW_MUTATION_TOOLS

__all__ = [
    "CachingToolExecutor", "CACHEABLE_TOOLS", "VERSIONED_READ_TOOLS",
    "WORKING_VIEW_MUTATION_TOOLS",
]

#: 可缓存工具：只读、幂等、单 Run 内结果不会变。
CACHEABLE_TOOLS = frozenset({
    "query_heritage_graph",
    "search_heritage_knowledge", "search_tools", "load_skill",
    "get_favorites",
    "lookup_travel_location", "lookup_travel_weather",
    "lookup_travel_route", "lookup_travel_transit",
    "amap_maps_text_search", "amap_maps_around_search",
    "amap_maps_search_detail",
    "internet_search", "fetch_webpage",
})

#: 工作稿/研究记录读取：同一 Run 同一状态下重复读取只返回紧凑说明，
#: 完整正文只在首次读取或显式 force 时返回（避免反复注入相同长结果）。
VERSIONED_READ_TOOLS = frozenset({"read_working_draft", "read_thread_research"})

#: 读取缓存返回的紧凑结果提示（避免把"内容在先前结果中"误当作未查到）。
_WORKING_UNCHANGED_NOTE = (
    "工作稿自本次运行上次读取后未变化；完整内容已在先前的 read_working_draft 结果中，"
    "直接使用该结果继续，不要重复分析或改写。若先前结果已被上下文折叠、确需重新查看"
    "完整活动正文，调用 read_working_draft(force=true) 一次。"
)
_RESEARCH_UNCHANGED_NOTE = (
    "本次运行已读取过相同查询且期间没有新增研究记录；完整结果已在先前结果中。"
    "若先前结果已被上下文折叠，确需正文时用 force=true 重新读取；不要凭记忆编造记录内容。"
)

# 技能与工具目录在本服务实例内不变；知识和收藏按 Run 隔离，避免人工更新后继续命中旧资料。
THREAD_SCOPED_TOOLS = frozenset({"load_skill", "search_tools"})

#: 缓存上限（防御无界增长；规划 Run 的工具调用上限远小于此）。
_MAX_ENTRIES = 256


class CachingToolExecutor:
    """包装 ``ToolExecutor``：同 Run 内同一归一化查询复用结果。"""

    def __init__(self, inner: Any, *, max_entries: int = _MAX_ENTRIES,
                 catalog: Any = None,
                 is_stale: Callable[[Mapping[str, Any]], bool] | None = None) -> None:
        self._inner = inner
        self._is_stale = is_stale
        self._max_entries = max_entries
        self._catalog = catalog
        self._cache: dict[tuple[str, str, str], Any] = {}
        self._versioned: dict[tuple[str, str, str], Any] = {}
        #: 研究记录新增后旧版本读取结果暂不删除：下次相同查询可用它算增量。
        self._stale: set[tuple[str, str, str]] = set()
        self.cache_hits = 0

    @staticmethod
    def _scope(tool_name: str, kwargs: dict[str, Any]) -> str:
        """缓存作用域：静态只读工具用 Thread，时效工具用 Run。"""
        run_id = str(kwargs.get("run_id") or "")
        thread_id = str(kwargs.get("thread_id") or "")
        if tool_name in THREAD_SCOPED_TOOLS and thread_id:
            return f"thread:{thread_id}"
        if run_id:
            return f"run:{run_id}"
        return ""

    @staticmethod
    def _read_scope(kwargs: dict[str, Any]) -> str:
        """版本化读取只在同一 Run、会话与用户内复用（权限/状态隔离）。"""
        run_id = str(kwargs.get("run_id") or "")
        thread_id = str(kwargs.get("thread_id") or "")
        actor_user_id = str(kwargs.get("actor_user_id") or "")
        if not (run_id and thread_id and actor_user_id):
            return ""
        return f"run:{run_id}|thread:{thread_id}|actor:{actor_user_id}"

    def _key(self, call: Any, kwargs: dict[str, Any]) -> tuple[str, str, str] | None:
        name = str(getattr(call, "name", "") or "")
        if name not in CACHEABLE_TOOLS:
            return None
        scope = self._scope(name, kwargs)
        if not scope:
            return None
        arguments = getattr(call, "arguments", None) or {}
        try:
            if name in {"query_heritage_graph", "search_heritage_knowledge"}:
                # 缓存先于参数校验。保留知识查询的原文、额外字段和空值，
                # 避免复用其他主体的证据或绕过校验。
                fingerprint = json.dumps(arguments, sort_keys=True, ensure_ascii=False, allow_nan=False)
            else:
                fingerprint = extract_fingerprint(name, arguments)
        except Exception:  # noqa: BLE001 — 指纹异常退化为"不缓存"，不影响执行
            return None
        if name == "search_tools":
            # search_tools 的结果取决于当前允许工具集与目录版本：不同权限
            # 视图或目录追加工具后不能复用旧 matches。
            fingerprint = self._search_tools_fingerprint(fingerprint, kwargs)
        return (scope, name, fingerprint)

    def _search_tools_fingerprint(self, fingerprint: str, kwargs: dict[str, Any]) -> str:
        execution_context = kwargs.get("execution_context")
        allowed = (execution_context.get("_allowed_tool_names")
                   if isinstance(execution_context, Mapping) else None)
        allowed_key = (sorted(str(item) for item in allowed)
                       if isinstance(allowed, (list, tuple, set, frozenset)) else None)
        identity = json.dumps(
            [fingerprint, allowed_key, getattr(self._catalog, "revision", None)],
            ensure_ascii=False, default=str)
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _resolved_descriptor(self, name: str) -> Any | None:
        """描述符解析：优先执行器（capture 包装后的真实契约），目录兜底。

        生产装配里 ``capture_research_tool`` 在**执行器**侧以
        ``model_copy`` 标记 ``persists_research=True``，目录注册的可能是
        包装前描述符；执行器缺席（测试替身）时退回目录。两处都取不到时
        返回 ``None``（按未知工具保守处理）。
        """
        getter = getattr(self._inner, "get_descriptor", None)
        if callable(getter):
            try:
                descriptor = getter(name)
            except Exception:  # noqa: BLE001 — 执行器异常按未知工具处理
                descriptor = None
            if descriptor is not None:
                return descriptor
        if self._catalog is None:
            return None
        try:
            return self._catalog.get(name)
        except Exception:  # noqa: BLE001 — 目录异常按未知工具处理，不阻断执行
            return None

    def _persists_research(self, name: str) -> bool:
        """描述符显式声明的研究生产判定；未知工具一律按可能落库保守处理。"""
        descriptor = self._resolved_descriptor(name)
        if descriptor is None:
            return False
        return bool(getattr(descriptor, "persists_research", False))

    def _descriptor_safe_read(self, name: str) -> bool:
        """描述符判据：无副作用、幂等、非任务激活、显式 recovery_safe 且
        显式声明不落研究记录的读取。

        分类依据是装配处声明的工具描述符本身，不做运行时按名通配或集中改写；
        目录缺席、描述符未知或判据不满足时一律按"可能写"处理（保守不合并）。
        ``recovery_safe`` 只用于崩溃恢复语义，这里额外要求
        ``persists_research=False``：高德 walking 等 recovery_safe 工具会
        落研究记录，不能当纯读取合并（否则丢失 record_id / 研究审计）。
        """
        descriptor = self._resolved_descriptor(name)
        if descriptor is None:
            return False
        return (bool(getattr(descriptor, "idempotent", False))
                and getattr(descriptor, "mutation_scope", "unset") is None
                and not getattr(descriptor, "task_activation", True)
                and bool(getattr(descriptor, "recovery_safe", False))
                and not bool(getattr(descriptor, "persists_research", False)))

    @staticmethod
    def _merge_identity(call: Any) -> str | None:
        """同批合并身份：name + 规范化参数（键序归一，值精确匹配）。"""
        arguments = getattr(call, "arguments", None)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            return None
        try:
            return json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None

    def _versioned_key(self, call: Any, kwargs: dict[str, Any]) -> tuple[str, str, str] | None:
        name = str(getattr(call, "name", "") or "")
        if name not in VERSIONED_READ_TOOLS:
            return None
        scope = self._read_scope(kwargs)
        if not scope:
            return None
        arguments = getattr(call, "arguments", None) or {}
        if not isinstance(arguments, Mapping):
            return None
        # 读取结果按精确参数区分（view/record_ids/limit 等语义不同不能合并）；
        # force 只控制是否绕过命中，不参与身份。
        identity = {key: value for key, value in arguments.items() if key != "force"}
        try:
            digest = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None
        return (scope, name, hashlib.sha256(digest.encode("utf-8")).hexdigest())

    @staticmethod
    def _force_requested(call: Any) -> bool:
        arguments = getattr(call, "arguments", None) or {}
        return isinstance(arguments, Mapping) and arguments.get("force") is True

    @staticmethod
    def _compact_read_content(name: str, content: Any, arguments: Any) -> Any:
        if not isinstance(content, Mapping):
            return content
        arguments = arguments if isinstance(arguments, Mapping) else {}
        if name == "read_working_draft":
            compact = {key: content.get(key) for key in (
                "working_revision_id", "requirements_version", "draft_id",
                "plan_id", "latest_report_id", "schema_version", "stage",
            ) if key in content}
            compact["unchanged"] = True
            compact["cache_hit"] = True
            compact["cache_note"] = "同一工作版本在本运行内已读取，本次只返回版本标识，不重复注入完整工作稿。"
            compact["note"] = _WORKING_UNCHANGED_NOTE
            return compact
        compact = {key: copy.deepcopy(content.get(key)) for key in (
            "applied_filters", "next_offset", "projection",
        ) if key in content}
        view = str(arguments.get("view") or "summary")
        compact["projection"] = {
            **compact.get("projection", {}), "view": view,
            **({"content_omitted": True} if view != "index" else {}),
        }
        rows = content.get("records")
        if isinstance(rows, list):
            compact_rows = []
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                item = {key: row.get(key) for key in (
                    "record_id", "source", "tool_name", "queried_at", "query",
                ) if key in row}
                if view != "index":
                    item["content_omitted"] = True
                compact_rows.append(item)
            compact["records"] = compact_rows
        compact["unchanged"] = True
        compact["cache_hit"] = True
        compact["cache_note"] = "同一研究记录查询在本运行内已读取且记录未新增，本次不重复注入相同正文。"
        compact["note"] = (_RESEARCH_UNCHANGED_NOTE if view == "index" else
            "本次运行已读取过相同查询且期间没有新增研究记录；正文未重复返回。"
            "若先前结果已被上下文折叠，调用 read_thread_research(force=true) 重新读取；"
            "不要凭记忆编造记录内容。")
        return compact

    def _mark_versioned_hit(self, cached: Any, call: Any, *, delivery_stale: bool = False):
        content = self._compact_read_content(
            str(getattr(cached, "name", "") or ""),
            getattr(cached, "content", None),
            getattr(call, "arguments", None),
        )
        if (delivery_stale and isinstance(content, MutableMapping)
                and getattr(cached, "name", None) == "read_working_draft"):
            content["delivery_stale"] = True
            content["cache_note"] = (
                "工作稿版本未变，但本运行在读取后有新增研究记录；交付/就绪状态可能已变化，"
                "完整逐日正文仍见先前结果。")
            content["note"] = (
                "研究记录有新增，先前工作稿读取的交付/就绪状态可能已过期；"
                "需要最新交付状态或完整正文时调用 read_working_draft(force=true) 重新读取。")
        try:
            return replace(cached, tool_call_id=getattr(call, "tool_call_id", ""),
                           content=content)
        except TypeError:
            return cached

    @staticmethod
    def _content_status(result: Any) -> Mapping[str, Any]:
        content = getattr(result, "content", None)
        return content if isinstance(content, Mapping) else {}

    @staticmethod
    def _row_identity(row: Mapping[str, Any]) -> str:
        record_id = row.get("record_id")
        if isinstance(record_id, str) and record_id:
            return record_id
        return hashlib.sha256(json.dumps(
            row, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    @staticmethod
    def _compact_identity_row(row: Mapping[str, Any]) -> dict[str, Any]:
        return {key: copy.deepcopy(row.get(key)) for key in (
            "record_id", "source", "tool_name", "queried_at", "query",
        ) if key in row}

    def _incremental_research_content(self, old_content: Any, new_content: Any,
                                      arguments: Any) -> Any:
        """研究记录新增后的增量读取：只返回新增/变化记录 + 旧记录目录标识。"""
        if not isinstance(new_content, Mapping):
            return new_content
        if not isinstance(old_content, Mapping) or new_content == old_content:
            return self._compact_read_content(
                "read_thread_research", new_content, arguments)
        old_rows, new_rows = old_content.get("records"), new_content.get("records")
        if not isinstance(old_rows, list) or not isinstance(new_rows, list):
            return self._compact_read_content(
                "read_thread_research", new_content, arguments)
        old_by_id = {}
        for row in old_rows:
            if isinstance(row, Mapping):
                old_by_id[self._row_identity(row)] = row
        delta, prior = [], []
        for row in new_rows:
            if not isinstance(row, Mapping):
                continue
            identity = self._row_identity(row)
            old = old_by_id.get(identity)
            if old is not None and old == row:
                prior.append(self._compact_identity_row(row))
            else:
                delta.append(row)
        if not delta:
            return self._compact_read_content(
                "read_thread_research", new_content, arguments)
        compact = {key: copy.deepcopy(new_content.get(key)) for key in (
            "applied_filters", "next_offset", "projection",
        ) if key in new_content}
        view = str((arguments or {}).get("view") or "summary") if isinstance(
            arguments, Mapping) else "summary"
        compact["projection"] = {**compact.get("projection", {}), "view": view}
        compact["records"] = copy.deepcopy(delta)
        if prior:
            compact["prior_records"] = prior
        compact["incremental"] = True
        compact["unchanged"] = False
        compact["cache_hit"] = True
        compact["cache_note"] = (
            f"相同查询在本运行有新研究记录；本次只返回新增 {len(delta)} 条，"
            f"复用先前 {len(prior)} 条记录的目录标识。")
        compact["note"] = (
            "自本运行上次相同读取后研究记录有新增，以上只返回新增部分，旧记录未重复注入。"
            "若先前结果已被上下文折叠或需完整目录/正文，调用 read_thread_research(force=true) 重读。")
        return compact

    def _drop_versioned(self, key: tuple[str, str, str]) -> None:
        self._versioned.pop(key, None)
        self._stale.discard(key)

    def _invalidate_after_success(self, name: str, result: Any) -> None:
        """状态变化后失效对应版本化读取缓存（成功才失效，失败不污染缓存）。"""
        if not bool(getattr(result, "ok", False)):
            return
        if name in WORKING_VIEW_MUTATION_TOOLS:
            for key in [key for key in self._versioned if key[1] == "read_working_draft"]:
                self._drop_versioned(key)
        status = self._content_status(result).get("research_record_status")
        if isinstance(status, Mapping) and status.get("status") == "persisted":
            for key in [key for key in self._versioned if key[1] == "read_thread_research"]:
                self._stale.add(key)
            # 工作稿读模型含交付/就绪状态（由研究记录派生）：研究记录新增后
            # 不丢弃完整正文，但必须标记交付状态可能过期，不能继续宣称未变化。
            for key in [key for key in self._versioned if key[1] == "read_working_draft"]:
                self._stale.add(key)

    async def execute_one(self, call: Any, **kwargs: Any):
        name = str(getattr(call, "name", "") or "")
        if name in VERSIONED_READ_TOOLS:
            key = self._versioned_key(call, kwargs)
            force = self._force_requested(call)
            cached = self._versioned.get(key) if key is not None else None
            stale = key in self._stale if key is not None else False
            if cached is not None and not force and (
                    not stale or name == "read_working_draft"):
                self.cache_hits += 1
                return self._mark_versioned_hit(
                    cached, call, delivery_stale=stale)
            result = await self._inner.execute_one(call, **kwargs)
            if bool(getattr(result, "ok", False)):
                returned = result
                if (name == "read_thread_research" and cached is not None
                        and stale and not force):
                    returned = replace(result, content=self._incremental_research_content(
                        getattr(cached, "content", None), getattr(result, "content", None),
                        getattr(call, "arguments", None)))
                if key is not None:
                    if key not in self._versioned and len(self._versioned) >= self._max_entries:
                        oldest = next(iter(self._versioned))
                        self._drop_versioned(oldest)
                    self._versioned[key] = result
                    self._stale.discard(key)
                    self._invalidate_after_success(name, result)
                else:
                    self._invalidate_after_success(name, result)
                return returned
            return result
        key = self._key(call, kwargs)
        if key is None:
            result = await self._inner.execute_one(call, **kwargs)
            self._invalidate_after_success(name, result)
            return result
        cached = self._cache.get(key)
        if cached is not None and self._is_stale is not None and self._is_stale({
                "tool_name": name, "queried_at": self._content_status(cached).get("queried_at")}):
            # 澄清等待可以跨天，恢复后允许模型用相同参数重新测量。
            self._cache.pop(key)
            cached = None
        if cached is not None:
            self.cache_hits += 1
            return self._mark_hit(cached, call)
        result = await self._inner.execute_one(call, **kwargs)
        if bool(getattr(result, "ok", False)):
            if len(self._cache) >= self._max_entries:
                # 满则整体清空（FIFO 语义会淘汰热条目；清空简单且不会长期膨胀）。
                self._cache.clear()
            self._cache[key] = result
            self._invalidate_after_success(name, result)
        return result

    async def execute_parallel(self, calls: list[Any], **kwargs: Any):
        """并行批次也走缓存，且**同批内重复调用只真正执行一次**。

        内层 ``execute_parallel`` 不经过本包装器；若直接 gather 全部调用，
        同批重复的调用会并发 miss。这里先把首次出现的调用并发执行，再把
        同批重复的调用放到第二批（此时缓存已写入，直接命中）。

        白名单外的无副作用只读（描述符判据）在整批不含写/研究生产工具时，
        同批 name+规范化参数完全相同的调用同样只执行一次，其余复用首查
        结果副本（``_merged``）；首查失败不合并。
        """
        if not calls:
            return []
        on_result = kwargs.pop("on_result", None)
        names = {str(getattr(call, "name", "") or "") for call in calls}
        # 同批混有工作稿/研究写入时，读取结果取决于写入后的状态：本批不命中
        # 旧缓存也不写入新缓存，写入成功后在批次末端统一失效，避免并发竞态。
        batch_mutates_working = bool(names & WORKING_VIEW_MUTATION_TOOLS)
        # 同批混有研究检索类工具时，read_thread_research 可能读取到新落库记录：
        # 本批读取绕过旧缓存，待结果产生 persisted 记录后再统一失效。
        research_producers = CACHEABLE_TOOLS - {"load_skill", "search_tools", "get_favorites"}
        # 白名单之外的未知工具按"可能写/可能落研究记录"保守处理；有描述符
        # 佐证的无副作用只读（幂等、无 mutation_scope、非任务激活、
        # recovery_safe、显式 persists_research=False）不算研究生产，避免纯
        # 读取使版本化缓存失效。描述符显式声明 persists_research 的工具
        # （含白名单外 recovery_safe 的 capture 包装读取）一律算研究生产。
        unclassified = (names - VERSIONED_READ_TOOLS
                        - {"load_skill", "search_tools", "get_favorites", "ask_user"})
        batch_may_add_research = bool(
            (names & research_producers)
            or any(self._persists_research(name) for name in unclassified)
            or any(not self._descriptor_safe_read(name) for name in unclassified))
        if batch_mutates_working:
            for key in [key for key in self._versioned if key[1] == "read_working_draft"]:
                self._drop_versioned(key)
        bypass_versioned = batch_mutates_working or batch_may_add_research
        # 同批安全合并：整批都无写/研究生产工具时，白名单外但描述符声明为
        # 无副作用只读的调用允许按 name+规范化参数折叠成一次执行；混批保持
        # 现状（读取可能与写/研究生产存在同批状态依赖，不跨调用合并）。
        batch_merges_reads = not batch_mutates_working and not batch_may_add_research
        seen: set[tuple[str, str, str]] = set()
        merge_first: dict[tuple[str, str], int] = {}
        merged: list[tuple[int, Any, tuple[str, str]]] = []
        unique: list[tuple[int, Any]] = []
        repeated: list[tuple[int, Any]] = []
        for index, call in enumerate(calls):
            name = str(getattr(call, "name", "") or "")
            merge_key = None
            if name in VERSIONED_READ_TOOLS:
                key = self._versioned_key(call, kwargs)
                if key is not None and (bypass_versioned or self._force_requested(call)):
                    key = None
            else:
                key = self._key(call, kwargs)
                # 白名单工具的同批去重走 seen/repeated（key 非空）；这里只补
                # 覆盖 key 为空的无副作用只读（如回读历史原文类工具）。
                if key is None and batch_merges_reads and self._descriptor_safe_read(name):
                    identity = self._merge_identity(call)
                    if identity is not None:
                        merge_key = (name, identity)
            if merge_key is not None:
                if merge_key in merge_first:
                    merged.append((index, call, merge_key))
                    continue
                merge_first[merge_key] = index
                unique.append((index, call))
                continue
            if key is not None and key in seen:
                repeated.append((index, call))
                continue
            if key is not None:
                seen.add(key)
            unique.append((index, call))
        results: dict[int, Any] = {}

        async def _one(index: int, call: Any) -> None:
            if bypass_versioned and str(getattr(call, "name", "") or "") in VERSIONED_READ_TOOLS:
                result = await self._inner.execute_one(call, **kwargs)
            else:
                result = await self.execute_one(call, **kwargs)
            if on_result is not None:
                on_result(result)
            results[index] = result

        await asyncio.gather(*(_one(index, call) for index, call in unique))
        if merged:
            async def _merged(index: int, call: Any, merge_key: tuple[str, str]) -> None:
                first = results.get(merge_first[merge_key])
                if first is not None and bool(getattr(first, "ok", False)):
                    # 复用首查结果副本：更新本调用的 tool_call_id 并标注命中。
                    self.cache_hits += 1
                    result = self._mark_hit(first, call)
                else:
                    # 失败不合并：首查失败/无结果时重复调用照常真实执行。
                    result = await self.execute_one(call, **kwargs)
                if on_result is not None:
                    on_result(result)
                results[index] = result
            await asyncio.gather(*(_merged(index, call, merge_key)
                                   for index, call, merge_key in merged))
        if repeated:
            await asyncio.gather(*(_one(index, call) for index, call in repeated))
        if batch_mutates_working or batch_may_add_research:
            for result in results.values():
                self._invalidate_after_success(
                    str(getattr(result, "name", "") or ""), result)
        return [results[index] for index in range(len(calls))]

    def _mark_hit(self, cached: Any, call: Any):
        """返回结果副本：改 tool_call_id 并标注缓存命中（dict 结果才标注）。"""
        content = getattr(cached, "content", None)
        if isinstance(content, dict):
            content = copy.deepcopy(content)
            content["cache_hit"] = True
            content["cache_note"] = "同一查询在本次运行内已执行，结果复用，无需重复调用"
        try:
            return replace(cached, tool_call_id=getattr(call, "tool_call_id", ""),
                           content=content)
        except TypeError:  # 非 dataclass 结果：放弃复用，走真实执行由调用方决定
            return cached

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
