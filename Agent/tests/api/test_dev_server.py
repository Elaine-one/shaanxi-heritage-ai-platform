# -*- coding: utf-8 -*-
"""本地开发启动入口契约测试（B07-C3.2；C3.6 故障边界；C3.7 异步资源生命周期）。

只测接缝逻辑（fail-closed 校验、工厂路径解析、组合根参数透传）；
MySQL 全链路已由 integration e2e 覆盖，本文件不连真实数据库/Django。
组合根经 monkeypatch 捕获参数（显式替身，不伪造业务行为）。

B07-C3.6 扩展：端口范围校验、verify URL 严格校验、step 可调用校验、
create_app 失败释放组合根与客户端、main 生命周期（先解析端口再装配、
uvicorn 抛错仍清理、原始异常不掩盖）、幂等退出清理。

B07-C3.7 扩展（异步资源生命周期修复）：C3.6 曾把"运行中事件循环内
同步关闭跳过、client 未关闭"误当成正确行为（``test_skips_sync_close_
inside_running_loop`` 断言 closed=False 通过）——该错误契约已删除。
现契约：同步入口在运行 loop 内**零资源 fail-closed**（创建任何资源
之前拒绝）；异步入口 ``build_dev_composition_async`` 装配失败时局部
client 在函数内真正关闭（不依赖调用方取得未返回的局部对象）；异步
清理 ``close_dev_composition_async`` 幂等且无 pending task 残留。

B07-C3.7.1 扩展（同步清理入口收紧）：C3.7 曾把"loop 内误用同步
``close_dev_composition`` → 组合根已关闭 + client 未关闭 + stderr
警告后正常返回"的半完成状态断言为通过（``test_sync_close_inside_
loop_reports_without_masking``）——仍属"未真正关闭 client 却表面
成功"的错误契约，已删除。现契约：同步 close 在 loop 内**零部分清理
fail-closed**（执行任何清理之前直接抛出，两资源均未触碰），调用方
随后经 ``await close_dev_composition_async(...)`` 在同一循环内真正
完成清理；异步清理部分失败隔离（一资源失败另一资源仍实际关闭）。
"""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from Agent.bootstrap import dev_server
from Agent.prompts.skill_loader import FileSystemSkillLoader
from Agent.api_v1.auth import DjangoSessionIdentityProvider
from Agent.tools.heritage_tools import (
    QUERY_HERITAGE_TOOL_NAME,
    QUERY_NEARBY_TOOL_NAME,
)
from Agent.api_v1.favorites import DjangoFavoritesProvider
from Agent.bootstrap.dev_server import (
    DevServerConfigError,
    build_dev_composition,
    build_dev_composition_async,
    close_dev_composition,
    close_dev_composition_async,
    load_model_factory,
    main,
    parse_dev_port,
)
from Agent.infrastructure.travel import MySqlHeritageQuerySource
from Agent.runtime import StaticToolCatalog
from Agent.runtime.tools import ToolExecutor
from Agent.runtime.model import ToolCallRequest

_BASE_ENV = {
    "AGENT_DEV_MODEL_FACTORY": "json:dumps",
    # 收藏 bridge URL 由 verify URL 同族派生（/agent-auth/verify/ 结尾），
    # 故 dev 环境的 verify URL 必须是真实路径族形态。
    "AGENT_DEV_IDENTITY_VERIFY_URL":
        "http://127.0.0.1:8000/api/agent-auth/verify/",
}


class TestLoadModelFactory:
    def test_resolves_callable(self):
        assert load_model_factory("json:dumps") is json.dumps

    def test_rejects_missing_separator(self):
        with pytest.raises(DevServerConfigError, match="module:attr"):
            load_model_factory("json.dumps")

    def test_rejects_unknown_module(self):
        with pytest.raises(DevServerConfigError, match="无法导入"):
            load_model_factory("no_such_module_b07:factory")

    def test_rejects_missing_attr(self):
        with pytest.raises(DevServerConfigError, match="不存在"):
            load_model_factory("json:no_such_attr_b07")

    def test_rejects_non_callable(self):
        with pytest.raises(DevServerConfigError, match="不可调用"):
            load_model_factory("os:sep")


class TestLoadDevTravelGeneration:
    """旅行生成能力工厂解析（B07-C11-E；缺省 None = 能力未装配）。"""

    def test_unset_returns_none(self):
        assert dev_server._load_dev_travel_generation({}) is None

    def test_resolves_bundle_with_planner(self):
        bundle = dev_server._load_dev_travel_generation({
            "AGENT_DEV_TRAVEL_PROVIDER_FACTORY": (
                "Agent.tests.e2e.browser_e2e_support:"
                "build_fake_travel_providers"
            ),
        })
        assert getattr(bundle, "planner", None) is not None
        assert getattr(bundle, "geocoding", None) is not None

    def test_rejects_bundle_without_planner(self):
        with pytest.raises(DevServerConfigError, match="planner"):
            dev_server._load_dev_travel_generation({
                "AGENT_DEV_TRAVEL_PROVIDER_FACTORY": "json:JSONEncoder",
            })


class TestDevHeritageReadToolsWiring:
    """B07-C33：模型侧只读查询能力的装配语义。

    三件事必须一起成立才叫"装配好了"：查询源可建（凭据齐备且合法）、
    描述符进了模型目录（模型看得见）、实现进了执行器（真调得到）。
    缺任一件都退化为"模型调到一个必然报错的名字"，故断言成对出现。
    """

    _FULL = {
        "AGENT_CORPUS_DB_HOST": "127.0.0.1",
        "AGENT_CORPUS_DB_PORT": "3306",
        "AGENT_CORPUS_DB_NAME": "heritage_db",
        "AGENT_CORPUS_DB_USER": "ro_user",
        "AGENT_CORPUS_DB_PASSWORD": "test-password-placeholder",
    }

    def test_absent_credentials_means_capability_absent(self):
        assert dev_server._load_dev_heritage_query_source({}) is None

    @pytest.mark.parametrize("builder", ["sync", "async"])
    def test_env_is_normalized_before_read_tools_are_loaded(
        self, builder, monkeypatch,
    ):
        """回归：CLI 路径以 env=None 调用组合入口，只读工具装配不得收到 None。

        实证过的缺陷：``_load_dev_heritage_read_tools(env)`` 排在
        ``load_local_dev_environment`` 之前时，``python -m
        Agent.bootstrap.dev_server`` 一启动就 AttributeError（None.get），
        服务根本起不来。既有测试全部显式传 env，故一并补上无参路径守卫。
        """
        seen = {}

        def _spy(env):
            seen["env"] = env
            return dev_server.HeritageReadTools()

        def _fake_composition(env, **kwargs):
            return SimpleNamespace(
                deps=object(), close=lambda: None,
                persistence=SimpleNamespace(planning_store=None),
            )

        monkeypatch.setattr(dev_server, "_load_dev_heritage_read_tools", _spy)
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )
        monkeypatch.setattr(
            dev_server, "load_local_dev_environment", lambda env: dict(_BASE_ENV),
        )
        monkeypatch.setattr(
            dev_server, "_load_dev_knowledge_retrieval_factory", lambda env: None,
        )
        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _fake_composition,
        )

        if builder == "sync":
            _, _, client = build_dev_composition()
            asyncio.run(client.aclose())
        else:
            _, _, client = asyncio.run(build_dev_composition_async())
            asyncio.run(client.aclose())

        assert isinstance(seen["env"], dict)

    def test_partial_credentials_fail_closed(self):
        env = {
            key: value for key, value in self._FULL.items()
            if key != "AGENT_CORPUS_DB_PASSWORD"
        }

        with pytest.raises(DevServerConfigError) as excinfo:
            dev_server._load_dev_heritage_query_source(env)

        assert "五键同时提供" in str(excinfo.value)
        # 缺哪个键要报出来，否则运维只能猜。
        assert "AGENT_CORPUS_DB_PASSWORD" in str(excinfo.value)

    def test_blank_value_counts_as_missing(self):
        env = {**self._FULL, "AGENT_CORPUS_DB_HOST": "   "}

        with pytest.raises(DevServerConfigError, match="AGENT_CORPUS_DB_HOST"):
            dev_server._load_dev_heritage_query_source(env)

    def test_full_credentials_build_the_query_source(self):
        source = dev_server._load_dev_heritage_query_source(self._FULL)

        assert isinstance(source, MySqlHeritageQuerySource)

    def test_invalid_port_fails_closed(self):
        env = {**self._FULL, "AGENT_CORPUS_DB_PORT": "not-a-port"}

        with pytest.raises(DevServerConfigError, match="端口"):
            dev_server._load_dev_heritage_query_source(env)

    def test_absent_credentials_build_no_read_tools(self):
        bundle = dev_server._load_dev_heritage_read_tools({})

        # 不留半装配面：目录与执行器同时为空，模型看不到不存在的工具。
        assert bundle.descriptors == ()
        assert bundle.tools == ()

    def test_full_credentials_build_both_read_tools(self):
        bundle = dev_server._load_dev_heritage_read_tools(self._FULL)

        names = [descriptor.name for descriptor in bundle.descriptors]
        assert names == [QUERY_HERITAGE_TOOL_NAME, QUERY_NEARBY_TOOL_NAME]
        assert [tool.descriptor.name for tool in bundle.tools] == names

    def test_read_tool_descriptors_enter_the_model_catalog(self, monkeypatch):
        monkeypatch.setattr(
            dev_server,
            "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )
        bundle = dev_server._load_dev_heritage_read_tools(self._FULL)

        _, _, _, catalog = dev_server._load_dev_model_and_verify_url(
            _BASE_ENV, bundle.descriptors,
        )

        assert isinstance(catalog, StaticToolCatalog)
        assert catalog.get(QUERY_HERITAGE_TOOL_NAME) is not None
        assert catalog.get(QUERY_NEARBY_TOOL_NAME) is not None

    def test_composition_registers_read_tools_in_catalog_and_executor(
        self, monkeypatch,
    ):
        captured = {}
        monkeypatch.setattr(
            dev_server,
            "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )

        def _fake_composition(env, **kwargs):
            captured.update(kwargs)
            class _ResearchStore:
                def list_for_thread(self, **query):
                    return [{"record_id": "r1", "source": "query_nearby",
                             "run_id": "older-run", "queried_at": "2026-09-28T00:00:00Z",
                             "query": {"place": "回民街"}, "result": {"items": ["小吃"]}}]
            return SimpleNamespace(
                deps=object(), close=lambda: None,
                persistence=SimpleNamespace(planning_store=None,
                                            research_store=_ResearchStore()),
            )

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _fake_composition,
        )
        app, composition, client = build_dev_composition(
            {**_BASE_ENV, **self._FULL},
        )
        try:
            assert isinstance(app, FastAPI)
            assert composition is not None
            # 延迟加载形态下目录只暴露名字（str），非延迟形态给描述符——
            # 两种都要能取出名字（见 TestDeferredToolCatalog 的守卫）。
            catalog_names = {
                entry.name if hasattr(entry, "name") else entry
                for entry in captured["tool_catalog"].list_tools()
            }
            assert QUERY_HERITAGE_TOOL_NAME in catalog_names
            assert QUERY_NEARBY_TOOL_NAME in catalog_names
            assert {"internet_search", "fetch_webpage"} <= catalog_names
            assert "read_thread_research" in catalog_names
            assert "search_tools" in catalog_names
            assert {"read_working_draft", "edit_working_draft"} <= catalog_names
            # refresh_working_itinerary 与报告保存工具都按「旅行生成
            # 能力是否装配」门控：本用例未配工厂 → 两者都不许出现在目录里
            # （门控与提示词同源，见 test_refresh_rule_only_when_the_tool_is_assembled）。
            assert "refresh_working_itinerary" not in catalog_names
            assert {"begin_report_task", "save_travel_report"} <= catalog_names
            # 同源：目录里有，执行器里也必须真的有。
            executor_names = set(captured["executor"].names())
            assert "search_tools" in executor_names
            assert {QUERY_HERITAGE_TOOL_NAME, QUERY_NEARBY_TOOL_NAME} <= (
                executor_names
            )
            assert {"internet_search", "fetch_webpage"} <= executor_names
            assert {"read_thread_research", "read_working_draft",
                    "edit_working_draft"} <= executor_names
            assert "refresh_working_itinerary" not in executor_names
            # B07-C5 Profile 策略必须装配：曾恒为 None，使"工具白名单收紧"
            # 与"声明需要知识却无检索器即 fail-closed"两条治理路径永不生效。
            assert "profile_policy" in captured
            assert captured["profile_policy"].profile_id == "workbench-default"
            # §7.2 Skill loader 必须装配：曾恒为 None，技能指令永不进入模型输入。
            assert isinstance(captured["skill_loader"], FileSystemSkillLoader)
            read_result = asyncio.run(captured["executor"].execute_one(
                ToolCallRequest(tool_call_id="assembly-read", name="read_thread_research",
                                arguments={"limit": 3}),
                actor_user_id="actor", thread_id="thread", run_id="new-run",
            ))
            assert read_result.ok
            assert read_result.content["records"][0]["run_id"] == "older-run"
        finally:
            asyncio.run(client.aclose())

    def test_direct_edit_replaces_private_refresh_when_travel_is_assembled(
        self, monkeypatch,
    ):
        """回归守卫：``refresh_working_itinerary`` 曾"实现了、测过、没注册"。

        C49 把它写成模型面工具（"不必要求用户点击开始生成"），但两个装配点
        都只注册了 read/edit_working_draft，导致模型侧"对话内重算"不可达。
        本用例在**配了旅行生成工厂**的前提下要求它同时出现在目录与执行器里
        （与报告保存工具的门控一致）。
        """
        captured = {}
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )

        def _fake_composition(env, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                deps=object(), close=lambda: None,
                persistence=SimpleNamespace(planning_store=None, research_store=None),
            )

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _fake_composition,
        )
        app, composition, client = build_dev_composition({
            **_BASE_ENV, **self._FULL,
            "AGENT_DEV_TRAVEL_PROVIDER_FACTORY": (
                "Agent.tests.e2e.browser_e2e_support:build_fake_travel_providers"
            ),
        })
        try:
            # 延迟加载形态下目录只暴露名字（str），非延迟形态给描述符——
            # 两种都要能取出名字（见 TestDeferredToolCatalog 的守卫）。
            catalog_names = {
                entry.name if hasattr(entry, "name") else entry
                for entry in captured["tool_catalog"].list_tools()
            }
            executor_names = set(captured["executor"].names())
            assert "refresh_working_itinerary" not in catalog_names
            assert "refresh_working_itinerary" not in executor_names
            assert {"edit_working_draft", "begin_report_task", "save_travel_report"} <= catalog_names
            assert {"edit_working_draft", "begin_report_task", "save_travel_report"} <= executor_names
        finally:
            import asyncio

            asyncio.run(client.aclose())


class TestLocalDevEnvironment:
    def test_dotenv_values_loaded_literally_without_reference_expansion(
        self, tmp_path, monkeypatch,
    ):
        """B07-C25：单文件加载，值保持字面量、不做 ``${NAME}`` 引用展开。

        引用曾让外部进程环境的同名占位变量静默顶替真实凭据（B07-C24
        §6.1 实证），故加载器只做「进程环境优先 + 文件补缺」的原样合并。
        """
        (tmp_path / ".env").write_text(
            "LLM_API_KEY=literal-${LLM_API_KEY}\n"
            "AGENT_DB_HOST=db.example\n",
            encoding="utf-8",
        )
        from Agent.infrastructure import local_environment
        monkeypatch.setattr(local_environment, "_AGENT_DIRECTORY", tmp_path)
        # 旧栈 Agent/config/settings.py 在 import 时 load_dotenv(Agent/.env)，
        # 会把文件键写进 pytest 进程环境；B07-C25 单文件后 canonical 键也在
        # 其中。测试自隔离：剔除进程环境同名键（覆盖 tmp 文件写入的全部键），
        # 验证纯文件加载路径。
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("AGENT_DB_HOST", raising=False)
        monkeypatch.setenv("OTHER_KEY", "process-env-key")

        loaded = dev_server.load_local_dev_environment()

        assert loaded["LLM_API_KEY"] == (
            "literal-${LLM_API_KEY}"
        )
        assert loaded["AGENT_DB_HOST"] == "db.example"
        # 函数返回 snapshot，不污染进程环境或测试隔离。
        assert os.environ["OTHER_KEY"] == "process-env-key"

    def test_process_environment_takes_precedence_over_dotenv(
        self, tmp_path, monkeypatch,
    ):
        """进程环境同名键优先于文件值（快照合并的唯一优先级规则）。"""
        (tmp_path / ".env").write_text(
            "LLM_API_KEY=file-key\n", encoding="utf-8",
        )
        from Agent.infrastructure import local_environment
        monkeypatch.setattr(local_environment, "_AGENT_DIRECTORY", tmp_path)
        monkeypatch.setenv("LLM_API_KEY", "process-key")

        loaded = dev_server.load_local_dev_environment()

        assert loaded["LLM_API_KEY"] == "process-key"

    def test_explicit_environment_never_reads_local_dotenv(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("LLM_API_KEY=file-key\n", encoding="utf-8")
        from Agent.infrastructure import local_environment
        monkeypatch.setattr(local_environment, "_AGENT_DIRECTORY", tmp_path)

        assert dev_server.load_local_dev_environment({"ONLY": "explicit"}) == {
            "ONLY": "explicit"
        }


class TestBuildDevComposition:
    def test_missing_env_fails_closed_with_key_names(self):
        with pytest.raises(DevServerConfigError) as excinfo:
            build_dev_composition({"AGENT_DEV_MODEL_FACTORY": "json:dumps"})
        message = str(excinfo.value)
        assert "AGENT_DEV_IDENTITY_VERIFY_URL" in message
        assert "无默认模型路径" in message

    def test_factory_without_step_fails_closed(self):
        # JSONEncoder 可调用、构造成功但返回值无 step → 协议不符即失败
        env = {
            **_BASE_ENV,
            "AGENT_DEV_MODEL_FACTORY": "json:JSONEncoder",
        }
        with pytest.raises(DevServerConfigError, match="RuntimeModel"):
            build_dev_composition(env)

    def test_builds_app_and_forwards_composition_args(self, monkeypatch):
        captured = {}

        def _fake_composition(env, *, model, executor, identity_provider,
                              tool_catalog=None, favorites_provider=None,
                              travel_generation=None, profile_policy=None,
                              skill_loader=None):
            captured.update({
                "env": env, "model": model, "executor": executor,
                "tool_catalog": tool_catalog,
                "identity_provider": identity_provider,
                "favorites_provider": favorites_provider,
                "travel_generation": travel_generation,
                # B07-C5 Profile 策略（曾恒为 None，使治理路径永不生效）
                "profile_policy": profile_policy,
                # §7.2 Skill loader（曾恒为 None，技能指令永不进入模型输入）
                "skill_loader": skill_loader,
            })
            # 组合根形状：persistence.planning_store 必在（dev 入口据此
            # 填充 update_draft 的惰性存储引用）。
            return SimpleNamespace(
                deps=object(),
                persistence=SimpleNamespace(planning_store=None),
            )

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition",
            _fake_composition,
        )
        factory_sentinel = SimpleNamespace(step=lambda request: None)  # 通过协议预检的最小替身
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (
                captured.update(factory_path=path),
                (lambda: factory_sentinel),
            )[1],
        )
        env = {**_BASE_ENV, "AGENT_DB_NAME": "heritage_agent_v1"}
        app, composition, client = build_dev_composition(env)

        assert isinstance(app, FastAPI)
        assert captured["factory_path"] == "json:dumps"
        assert captured["model"] is factory_sentinel
        assert isinstance(captured["executor"], ToolExecutor)
        # B07-C5 Profile 策略必须随装配下发（曾恒为 None → 白名单与知识
        # fail-closed 两条治理路径永不生效）。
        assert captured["profile_policy"] is not None
        assert captured["profile_policy"].profile_id == "workbench-default"
        # §7.2 同上：技能选择器必须随装配下发（曾恒为 None）。
        assert isinstance(captured["skill_loader"], FileSystemSkillLoader)
        assert isinstance(
            captured["identity_provider"], DjangoSessionIdentityProvider)
        # 收藏 bridge 与身份验证同族派生且一并透传组合根（B07-C10）
        assert isinstance(captured["favorites_provider"],
                          DjangoFavoritesProvider)
        # 未配置旅行能力工厂时透传 None（生成能力未装配 → 端点 503 fail-closed）
        assert captured["travel_generation"] is None
        # B07-C22 二期：模型工具目录随组合根透传（ask_user/update_draft）
        assert isinstance(captured["tool_catalog"], StaticToolCatalog)
        # env 透传（dev 专用键不清除；组合根自行 fail-closed 校验）
        assert captured["env"]["AGENT_DEV_MODEL_FACTORY"] == "json:dumps"
        assert captured["env"]["AGENT_DB_NAME"] == (
            "heritage_agent_v1")

        # 客户端由本入口创建，测试内显式释放
        assert isinstance(client, httpx.AsyncClient)
        asyncio.run(client.aclose())
        assert composition is not None

    def test_forwards_travel_generation_when_configured(self, monkeypatch):
        captured = {}

        def _fake_composition(env, *, model, executor, identity_provider,
                              tool_catalog=None, favorites_provider=None,
                              travel_generation=None, profile_policy=None,
                              skill_loader=None):
            captured["travel_generation"] = travel_generation
            captured["profile_policy"] = profile_policy
            captured["skill_loader"] = skill_loader
            return SimpleNamespace(
                deps=object(),
                persistence=SimpleNamespace(planning_store=None),
            )

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition",
            _fake_composition,
        )
        factory_sentinel = SimpleNamespace(step=lambda request: None)
        monkeypatch.setattr(
            dev_server, "load_model_factory", lambda path: (lambda: factory_sentinel),
        )
        sentinel = SimpleNamespace(planner=object())
        monkeypatch.setattr(
            dev_server, "_load_dev_travel_generation",
            lambda env: sentinel,
        )
        build_dev_composition({**_BASE_ENV})

        assert captured["travel_generation"] is sentinel

    def test_composition_failure_closes_http_client(self, monkeypatch):
        """组合根装配失败时 dev 入口自释放 HTTP 客户端（不泄漏连接）。"""
        closed = {"flag": False}

        class _ClosedClient(httpx.AsyncClient):
            async def aclose(self):
                closed["flag"] = True
                await super().aclose()

        # 只替换 dev_server 命名空间内的 httpx 引用，不污染全局 httpx 模块
        monkeypatch.setattr(
            dev_server, "httpx",
            SimpleNamespace(AsyncClient=_ClosedClient),
        )
        # 工厂返回带可调用 step 的对象（通过协议预检后到达组合根）
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("组合根装配失败")

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _boom)
        with pytest.raises(RuntimeError, match="组合根装配失败"):
            build_dev_composition(_BASE_ENV)
        assert closed["flag"] is True


class TestDevPublishedKnowledgeConfig:
    """C8：本地已发布 corpus 必须显式三键装配，不扫描或回退旧索引。"""

    def test_absent_knowledge_config_means_capability_absent(self):
        assert dev_server._load_dev_knowledge_retrieval_factory({}) is None

    @pytest.mark.parametrize(
        "env",
        [
            {"AGENT_DEV_PUBLISHED_CORPUS_ID": "heritage-public-v1"},
            {
                "AGENT_DEV_PUBLISHED_CORPUS_ID": "heritage-public-v1",
                "AGENT_DEV_KNOWLEDGE_PERSIST_DIR": "tmp/kb",
            },
        ],
    )
    def test_partial_knowledge_config_fails_closed(self, env):
        with pytest.raises(DevServerConfigError, match="三键同时提供"):
            dev_server._load_dev_knowledge_retrieval_factory(env)

    def test_build_forwards_explicit_knowledge_factory(self, monkeypatch):
        captured = {}
        sentinel_factory = object()

        monkeypatch.setattr(
            dev_server,
            "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )
        monkeypatch.setattr(
            dev_server,
            "_load_dev_knowledge_retrieval_factory",
            lambda env: sentinel_factory,
        )

        def _fake_composition(env, **kwargs):
            captured.update(env=env, **kwargs)
            return SimpleNamespace(
                deps=object(), close=lambda: None,
                persistence=SimpleNamespace(planning_store=None),
            )

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _fake_composition
        )
        app, composition, client = build_dev_composition(_BASE_ENV)
        try:
            assert isinstance(app, FastAPI)
            assert composition is not None
            assert captured["knowledge_retrieval_factory"] is sentinel_factory
        finally:
            asyncio.run(client.aclose())


class _FakeAsyncClient:
    """记录 aclose 调用的最小客户端替身（不建立真实连接）。"""

    def __init__(self, calls=None):
        self._calls = calls if calls is not None else []
        self.closed = False

    async def aclose(self):
        self.closed = True
        self._calls.append("aclose")


class _FakeComposition:
    """记录 close 调用的最小组合根替身（deps 供 create_app 参数求值）。"""

    deps = object()
    # 组合根形状：dev 入口装配后读取 persistence.planning_store 填充
    # update_draft 的惰性存储引用（B07-C22 二期）。
    persistence = SimpleNamespace(planning_store=None)

    def __init__(self, calls=None):
        self._calls = calls if calls is not None else []
        self.closed = False

    def close(self):
        self.closed = True
        self._calls.append("close")


class TestParseDevPort:
    """B07-C3.6：端口解析 fail-closed（非整数/越界一律拒绝）。"""

    @pytest.mark.parametrize("text", ["8010", "65535", "1"])
    def test_accepts_valid_ports(self, text):
        assert parse_dev_port(text) == int(text)

    @pytest.mark.parametrize("text", ["abc", "", "0", "-1", "65536", "99999"])
    def test_rejects_invalid_ports(self, text):
        with pytest.raises(DevServerConfigError, match="AGENT_DEV_PORT"):
            parse_dev_port(text)


class TestVerifyUrlAndModelProtocol:
    """B07-C3.6：verify URL 严格校验 + step 可调用校验（装配前 fail-closed）。"""

    def _patch_httpx_recorder(self, monkeypatch):
        created = {"count": 0}

        class _Client(httpx.AsyncClient):
            def __init__(self, *args, **kwargs):
                created["count"] += 1
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(dev_server, "httpx",
                            SimpleNamespace(AsyncClient=_Client))
        # 工厂替身：让流程越过工厂/step 预检，到达 URL 校验段
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )
        return created

    @pytest.mark.parametrize("url", ["ftp://127.0.0.1:8000/x/",
                                     "http://", "/api/verify/",
                                     "localhost:8000/x/"])
    def test_rejects_non_http_url_before_creating_client(
            self, monkeypatch, url):
        created = self._patch_httpx_recorder(monkeypatch)
        env = {**_BASE_ENV, "AGENT_DEV_IDENTITY_VERIFY_URL": url}
        with pytest.raises(DevServerConfigError, match=r"http\(s\)"):
            build_dev_composition(env)
        # URL 非法时根本不创建 HTTP 客户端（资源零产生）
        assert created["count"] == 0

    def test_rejects_non_callable_step(self, monkeypatch):
        created = self._patch_httpx_recorder(monkeypatch)
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step="not-callable")),
        )
        with pytest.raises(DevServerConfigError, match="RuntimeModel"):
            build_dev_composition(_BASE_ENV)
        assert created["count"] == 0


class TestCreateAppFailureCleanup:
    def test_create_app_failure_closes_composition_and_client(
            self, monkeypatch):
        """B07-C3.6（D1）：create_app 失败时组合根（池）与客户端双释放。"""
        closed = {"flag": False}
        pool_closed = {"flag": False}

        class _ClosedClient(httpx.AsyncClient):
            async def aclose(self):
                closed["flag"] = True
                await super().aclose()

        monkeypatch.setattr(dev_server, "httpx",
                            SimpleNamespace(AsyncClient=_ClosedClient))
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )

        def _fake_composition(env, **kwargs):
            return SimpleNamespace(
                deps=object(),
                close=lambda: pool_closed.__setitem__("flag", True),
                persistence=SimpleNamespace(planning_store=None),
            )

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition",
            _fake_composition)

        def _boom(deps):
            raise RuntimeError("create_app 失败")

        monkeypatch.setattr(dev_server, "create_app", _boom)
        with pytest.raises(RuntimeError, match="create_app 失败"):
            build_dev_composition(_BASE_ENV)
        assert pool_closed["flag"] is True
        assert closed["flag"] is True


class TestCloseDevComposition:
    """B07-C3.6：幂等退出清理——各自兜底、失败不互相阻断、不掩盖原始异常。"""

    def test_closes_both_resources(self):
        calls = []
        composition = SimpleNamespace(close=lambda: calls.append("close"))
        client = _FakeAsyncClient(calls)
        close_dev_composition(composition, client)
        assert calls == ["close", "aclose"]

    def test_is_idempotent(self):
        calls = []
        composition = SimpleNamespace(close=lambda: calls.append("close"))
        client = _FakeAsyncClient(calls)
        close_dev_composition(composition, client)
        close_dev_composition(composition, client)
        assert calls.count("close") == 2
        assert calls.count("aclose") == 2

    def test_composition_failure_does_not_block_client(
            self, capsys):
        def _boom():
            raise RuntimeError("close 失败")

        calls = []
        composition = SimpleNamespace(close=_boom)
        client = _FakeAsyncClient(calls)
        close_dev_composition(composition, client)  # 不向调用方抛出
        assert calls == ["aclose"]
        captured = capsys.readouterr()
        assert "composition.close" in captured.err
        # 提示只含异常类型名，不含内部异常文本
        assert "close 失败" not in captured.err

    def test_client_failure_does_not_block_composition(self, capsys):
        class _BrokenClient:
            async def aclose(self):
                raise RuntimeError("aclose 失败")

        calls = []
        composition = SimpleNamespace(close=lambda: calls.append("close"))
        close_dev_composition(composition, _BrokenClient())
        assert calls == ["close"]
        captured = capsys.readouterr()
        assert "http_client.aclose" in captured.err

    def test_sync_client_close_fails_closed_inside_running_loop(self):
        """B07-C3.7 修正：运行中的事件循环内同步关闭必须显式失败——
        C3.6 曾把"静默跳过、client 未关闭"断言为通过（错误契约已删除），
        跳过即泄漏，不得伪装资源已释放。"""
        closed = {"flag": False}

        class _Client:
            async def aclose(self):
                closed["flag"] = True

        async def _scenario():
            with pytest.raises(DevServerConfigError,
                               match="close_dev_composition_async"):
                dev_server._close_http_client_sync(_Client())

        asyncio.run(_scenario())
        # 显式失败而非假装关闭：aclose 从未执行
        assert closed["flag"] is False

    def test_sync_close_inside_loop_fails_closed_before_any_cleanup(
            self, capsys):
        """B07-C3.7.1 修正：loop 内误用同步 close_dev_composition 必须
        在执行任何部分清理之前 fail-closed——C3.7 曾把"组合根已关闭 +
        client 未关闭 + stderr 警告后返回"断言为通过（半完成状态的错误
        契约）。现契约：直接抛出、两个资源均未触碰；调用方随后用异步
        入口在同一事件循环内真正完成清理。"""
        calls = []
        composition = _FakeComposition(calls)
        client = _FakeAsyncClient(calls)

        async def _scenario():
            with pytest.raises(DevServerConfigError,
                               match="close_dev_composition_async"):
                close_dev_composition(composition, client)
            # 零部分清理：composition.close 与 aclose 均未执行
            assert calls == []
            assert composition.closed is False
            assert client.closed is False
            _assert_no_pending_tasks()
            # 随后异步入口在同一 loop 内真正完成清理
            await close_dev_composition_async(composition, client)
            assert calls == ["close", "aclose"]
            assert composition.closed is True
            assert client.closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        # 失败路径直接抛给调用方，不留 stderr 警告；异步清理成功无提示
        assert capsys.readouterr().err == ""

    def test_closes_client_outside_loop(self):
        closed = {"flag": False}

        class _Client:
            async def aclose(self):
                closed["flag"] = True

        dev_server._close_http_client_sync(_Client())
        assert closed["flag"] is True


def _async_result(value):
    async def result():
        return value
    return result


def _patch_server(monkeypatch, action):
    class Server:
        def __init__(self, config):
            self.config = config
        async def serve(self):
            action()
    monkeypatch.setattr(dev_server.uvicorn, "Server", Server)


class TestMainLifecycle:
    """B07-C3.6：main 生命周期——先解析端口再装配、uvicorn 抛错仍清理、
    原始启动/运行异常不被清理失败掩盖。"""

    @staticmethod
    def _patch_resources(monkeypatch):
        calls = []
        composition = SimpleNamespace(close=lambda: calls.append("close"))
        client = _FakeAsyncClient(calls)
        monkeypatch.setattr(
            dev_server, "build_dev_composition_async",
            _async_result(("app", composition, client)),
        )
        return calls

    @pytest.mark.parametrize("port", ["70000", "abc", "0"])
    def test_rejects_invalid_port_without_building(
            self, monkeypatch, port):
        built = {"flag": False}

        async def _record():
            built["flag"] = True
            return ("app", SimpleNamespace(close=lambda: None), _FakeAsyncClient([]))

        monkeypatch.setattr(dev_server, "build_dev_composition_async", _record)
        monkeypatch.setenv("AGENT_DEV_PORT", port)
        with pytest.raises(SystemExit, match="AGENT_DEV_PORT"):
            main()
        # 端口非法时不进入装配，不产生任何资源
        assert built["flag"] is False

    def test_config_error_exits_without_traceback(self, monkeypatch):
        async def _boom():
            raise DevServerConfigError("缺少必需环境变量: X")

        monkeypatch.setattr(dev_server, "build_dev_composition_async", _boom)
        with pytest.raises(SystemExit, match="配置错误"):
            main()

    def test_uvicorn_failure_still_closes_and_reraises(self, monkeypatch):
        calls = self._patch_resources(monkeypatch)

        def _boom(*args, **kwargs):
            raise RuntimeError("uvicorn 启动失败")

        _patch_server(monkeypatch, _boom)
        with pytest.raises(RuntimeError, match="uvicorn 启动失败"):
            main()
        # 原始异常传播不被掩盖，且退出清理已完成
        assert calls == ["close", "aclose"]

    def test_normal_exit_closes_resources(self, monkeypatch):
        calls = self._patch_resources(monkeypatch)
        _patch_server(monkeypatch, lambda *args, **kwargs: None)
        main()
        assert calls == ["close", "aclose"]

    def test_cleanup_failure_does_not_mask_uvicorn_error(
            self, monkeypatch, capsys):
        def _broken_close():
            raise RuntimeError("close 失败")

        composition = SimpleNamespace(close=_broken_close)

        class _BrokenClient:
            async def aclose(self):
                raise RuntimeError("aclose 失败")

        monkeypatch.setattr(
            dev_server, "build_dev_composition_async",
            _async_result(("app", composition, _BrokenClient())),
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("uvicorn 启动失败")

        _patch_server(monkeypatch, _boom)
        with pytest.raises(RuntimeError, match="uvicorn 启动失败"):
            main()
        captured = capsys.readouterr()
        assert "composition.close" in captured.err
        assert "http_client.aclose" in captured.err


def test_sigint_with_real_anyio_mcp_lifecycle(monkeypatch, capsys):
    import signal
    from contextlib import asynccontextmanager
    import anyio
    from Agent.infrastructure.travel import amap_mcp_client as mcp_module

    owners, exits, closed = [], [], []

    @asynccontextmanager
    async def transport(*args, **kwargs):
        owners.append(asyncio.current_task())
        async with anyio.create_task_group():
            try:
                yield (None, None, None)
            finally:
                exits.append(asyncio.current_task())

    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def initialize(self):
            pass

    class HttpClient:
        async def aclose(self):
            closed.append(True)

    async def build():
        client = mcp_module.AmapMcpClient(api_key="fake")
        # 独立请求任务建立会话；CLI 的退出清理又是另一个任务。
        await asyncio.create_task(client.open(capability="poi"))
        return "app", SimpleNamespace(aclose=client.aclose), HttpClient()

    monkeypatch.setattr(mcp_module, "_mcp_sdk", lambda: (
        lambda *args: Session(), transport, transport,
    ))
    monkeypatch.setattr(dev_server, "build_dev_composition_async", build)
    _patch_server(monkeypatch, lambda: signal.raise_signal(signal.SIGINT))
    original = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        main()
    finally:
        signal.signal(signal.SIGINT, original)
    assert owners == exits and len(exits) == 1
    assert closed == [True]
    assert "Traceback" not in capsys.readouterr().err


class TestCliSingleLoop:
    @pytest.mark.slow
    def test_sigint_subprocess_closes_resources_and_exits(self):
        script = textwrap.dedent("""
            import asyncio, signal
            from types import SimpleNamespace
            from Agent.bootstrap import dev_server

            class Client:
                async def aclose(self): print('CLIENT_CLOSED', flush=True)
            class Composition:
                async def aclose(self): print('COMPOSITION_CLOSED', flush=True)
            async def build(): return 'app', Composition(), Client()
            class Server:
                def __init__(self, config): pass
                async def serve(self):
                    signal.raise_signal(signal.SIGINT)
                    await asyncio.sleep(0)
            dev_server.build_dev_composition_async = build
            dev_server._DEV_CLI_WATCHDOG_SECONDS = 1
            dev_server.uvicorn.Config = lambda *a, **k: object()
            dev_server.uvicorn.Server = Server
            dev_server.main(cli_shutdown_guard=True)
            print('MAIN_RETURNED', flush=True)
        """)
        result = subprocess.run(
            # Canonical package import takes ~15s in the full Windows Conda
            # environment. Keep startup outside the shutdown assertion's
            # effective watchdog (0.25s), but allow realistic cold import time.
            [sys.executable, "-c", script], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=45,
        )
        assert result.returncode == 0, result.stderr
        assert "COMPOSITION_CLOSED" in result.stdout
        assert "CLIENT_CLOSED" in result.stdout
        assert "MAIN_RETURNED" in result.stdout

    @pytest.mark.slow
    def test_cli_watchdog_exits_70_for_cancellation_swallowing_cleanup(self):
        script = textwrap.dedent("""
            import asyncio, signal
            from Agent.bootstrap import dev_server

            class Client:
                async def aclose(self): pass
            class Composition:
                async def aclose(self):
                    while True:
                        try: await asyncio.sleep(10)
                        except asyncio.CancelledError: continue
            async def build(): return 'app', Composition(), Client()
            class Server:
                def __init__(self, config): pass
                async def serve(self):
                    asyncio.get_running_loop().call_later(
                        0.05, signal.raise_signal, signal.SIGINT
                    )
                    signal.raise_signal(signal.SIGINT)
                    await asyncio.sleep(0)
            dev_server._DEV_COMPOSITION_CLOSE_TIMEOUT_SECONDS = 0.02
            dev_server._DEV_HTTP_CLOSE_TIMEOUT_SECONDS = 0.02
            dev_server._DEV_CLI_WATCHDOG_SECONDS = 0.25
            dev_server.build_dev_composition_async = build
            dev_server.uvicorn.Config = lambda *a, **k: object()
            dev_server.uvicorn.Server = Server
            dev_server.main(cli_shutdown_guard=True)
        """)
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=45,
        )
        assert result.returncode == dev_server._DEV_CLI_WATCHDOG_EXIT_CODE
        assert "异常退出码 70" in result.stderr

    @pytest.mark.slow
    def test_cli_watchdog_bounds_non_daemon_thread_after_asyncio_run(self):
        script = textwrap.dedent("""
            import asyncio, signal, threading
            from Agent.bootstrap import dev_server

            class Client:
                async def aclose(self): pass
            class Composition:
                async def aclose(self):
                    threading.Thread(target=threading.Event().wait, daemon=False).start()
            async def build(): return 'app', Composition(), Client()
            class Server:
                def __init__(self, config): pass
                async def serve(self):
                    signal.raise_signal(signal.SIGINT)
                    await asyncio.sleep(0)
            dev_server._DEV_CLI_WATCHDOG_SECONDS = 0.25
            dev_server.build_dev_composition_async = build
            dev_server.uvicorn.Config = lambda *a, **k: object()
            dev_server.uvicorn.Server = Server
            dev_server.main(cli_shutdown_guard=True)
        """)
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=45,
        )
        assert result.returncode == dev_server._DEV_CLI_WATCHDOG_EXIT_CODE
        assert "异常退出码 70" in result.stderr

    def test_cancel_during_cleanup_waits_for_client_close(self, monkeypatch):
        closed = []

        class Client:
            async def aclose(self):
                await asyncio.sleep(0)
                closed.append("client")

        async def build():
            return "app", SimpleNamespace(close=lambda: closed.append("composition")), Client()

        def serve():
            # Same timing as Uvicorn replaying SIGINT to asyncio.Runner:
            # cancellation arrives at the resource-cleanup await, not serve.
            task = asyncio.current_task()
            asyncio.get_running_loop().call_soon(task.cancel)

        monkeypatch.setattr(dev_server, "build_dev_composition_async", build)
        _patch_server(monkeypatch, serve)
        with pytest.raises(asyncio.CancelledError):
            main()
        assert closed == ["composition", "client"]

    def test_ctrl_c_is_quiet_after_cleanup(self, monkeypatch, capsys):
        closed = []

        async def interrupted(host, port):
            closed.append(True)
            raise KeyboardInterrupt()

        monkeypatch.setattr(dev_server, "_serve_dev", interrupted)
        main()
        assert closed == [True]
        assert "Traceback" not in capsys.readouterr().err

    def test_real_sigint_finishes_cleanup_without_traceback(self, monkeypatch, capsys):
        import signal
        closed = []

        class Client:
            async def aclose(self):
                await asyncio.sleep(0)
                closed.append(True)

        async def build():
            return "app", SimpleNamespace(close=lambda: None), Client()

        monkeypatch.setattr(dev_server, "build_dev_composition_async", build)
        _patch_server(monkeypatch, lambda: signal.raise_signal(signal.SIGINT))
        original = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            main()
        finally:
            signal.signal(signal.SIGINT, original)
        assert closed == [True]
        assert "Traceback" not in capsys.readouterr().err

    def test_real_http_connection_closes_before_loop_exit(self, monkeypatch, capsys):
        servers = []
        clients = []
        closed = []
        real_server = dev_server.uvicorn.Server

        class Server(real_server):
            def __init__(self, config):
                config.log_level = "critical"
                super().__init__(config)
                servers.append(self)

        async def build():
            app = FastAPI()

            @app.get("/health")
            async def health():
                return {"ok": True}

            client = httpx.AsyncClient()
            clients.append(client)
            return app, SimpleNamespace(close=lambda: closed.append(True)), client

        async def scenario():
            task = asyncio.create_task(dev_server._serve_dev("127.0.0.1", 0))
            try:
                async with asyncio.timeout(10):
                    while not servers or not servers[0].started:
                        if task.done():
                            await task
                        await asyncio.sleep(0.01)
                    port = servers[0].servers[0].sockets[0].getsockname()[1]
                    response = await clients[0].get(f"http://127.0.0.1:{port}/health")
                    assert response.json() == {"ok": True}
            finally:
                if servers:
                    servers[0].should_exit = True
                await asyncio.wait_for(task, timeout=10)
            assert clients[0].is_closed and closed == [True]

        monkeypatch.setattr(dev_server.uvicorn, "Server", Server)
        monkeypatch.setattr(dev_server, "build_dev_composition_async", build)
        asyncio.run(scenario())
        assert "退出清理" not in capsys.readouterr().err

    def test_build_serve_and_cleanup_share_loop(self, monkeypatch):
        loops = []

        class Client:
            async def aclose(self):
                loops.append(asyncio.get_running_loop())
                assert loops[-1] is loops[0]

        async def build():
            loops.append(asyncio.get_running_loop())
            return "app", SimpleNamespace(close=lambda: None), Client()

        def serve():
            loops.append(asyncio.get_running_loop())

        monkeypatch.setattr(dev_server, "build_dev_composition_async", build)
        _patch_server(monkeypatch, serve)
        main()
        assert len(loops) == 3 and all(loop is loops[0] for loop in loops)
        assert loops[0].is_closed()

    def test_cancellation_closes_resources(self, monkeypatch):
        calls = TestMainLifecycle._patch_resources(monkeypatch)

        def cancel():
            raise asyncio.CancelledError()

        _patch_server(monkeypatch, cancel)
        with pytest.raises(asyncio.CancelledError):
            main()
        assert calls == ["close", "aclose"]

    def test_server_constructor_failure_closes_resources(self, monkeypatch):
        calls = TestMainLifecycle._patch_resources(monkeypatch)

        def fail(config):
            raise RuntimeError("server constructor failed")

        monkeypatch.setattr(dev_server.uvicorn, "Server", fail)
        with pytest.raises(RuntimeError, match="server constructor failed"):
            main()
        assert calls == ["close", "aclose"]


def _assert_no_pending_tasks() -> None:
    """当前事件循环内除自身外无 pending task（无未检索异常/泄漏 task）。"""
    pending = [
        t for t in asyncio.all_tasks() if t is not asyncio.current_task()
    ]
    assert not pending, pending


def _patch_async_env(monkeypatch, *, composition_calls=None,
                     client_calls=None):
    """装配异步场景替身：可观测 fake client + fake composition + 哨兵工厂。

    返回 ``(created_clients, composition)``——client 实例记录在
    ``created_clients``，composition（或 None）供失败注入断言。
    """
    created_clients = []
    composition = _FakeComposition(composition_calls)

    class _Client:
        def __init__(self, *args, **kwargs):
            created_clients.append(self)
            self.closed = False

        async def aclose(self):
            self.closed = True
            if client_calls is not None:
                client_calls.append("aclose")

    monkeypatch.setattr(dev_server, "httpx",
                        SimpleNamespace(AsyncClient=_Client))
    monkeypatch.setattr(
        dev_server, "load_model_factory",
        lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
    )
    # 默认组合根替身（不连真实库）；失败注入场景随后覆盖 patch 即可。
    monkeypatch.setattr(
        dev_server, "build_canonical_persistent_composition",
        lambda env, **kwargs: composition,
    )
    return created_clients, composition


class TestSyncEntrypointsRejectRunningLoop:
    """B07-C3.7：同步入口在运行中的事件循环内零资源 fail-closed——
    C3.6 的"静默跳过"泄漏形态从源头堵死。"""

    def test_sync_build_rejects_running_loop_before_creating_client(
            self, monkeypatch):
        created_clients, _ = _patch_async_env(monkeypatch)

        async def _scenario():
            with pytest.raises(DevServerConfigError,
                               match="build_dev_composition_async"):
                build_dev_composition(_BASE_ENV)
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        # 零资源：client 从未被创建，装配函数从未被调用
        assert not created_clients


class TestAsyncBuildResourceLifecycle:
    """B07-C3.7：异步装配入口的资源生命周期（验收反例 A/B/C）。"""

    def test_a_composition_failure_closes_client_inside_function(
            self, monkeypatch):
        """A：运行 loop + 组合根装配失败 → 局部 client 在函数内真正关闭
        （不依赖调用方取得未返回的局部对象），原始异常保持可识别。"""
        client_calls = []
        created_clients, _ = _patch_async_env(
            monkeypatch, client_calls=client_calls)

        def _boom(*args, **kwargs):
            raise RuntimeError("组合根装配失败")

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _boom)

        async def _scenario():
            with pytest.raises(RuntimeError, match="组合根装配失败"):
                await build_dev_composition_async(_BASE_ENV)
            # 失败后 client 已真正关闭（C3.6 缺陷反例的修复态）
            assert created_clients and created_clients[0].closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        assert client_calls == ["aclose"]

    def test_b_create_app_failure_closes_composition_and_client(
            self, monkeypatch):
        """B：运行 loop + create_app 失败 → composition 与 client 双关闭，
        原始异常保持可识别、清理异常不覆盖它。"""
        client_calls = []
        created_clients, composition = _patch_async_env(
            monkeypatch, composition_calls=client_calls, client_calls=client_calls)

        def _boom(deps):
            raise RuntimeError("create_app 失败")

        monkeypatch.setattr(dev_server, "create_app", _boom)

        async def _scenario():
            with pytest.raises(RuntimeError, match="create_app 失败"):
                await build_dev_composition_async(_BASE_ENV)
            assert composition.closed is True
            assert created_clients and created_clients[0].closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        assert client_calls.count("close") == 1
        assert client_calls.count("aclose") == 1

    def test_c_success_then_idempotent_async_close_no_leaks(
            self, monkeypatch, capsys):
        """C：正常装配后经正式 API 关闭——client 与 composition 均关闭、
        幂等可重复、无 stderr 失败提示、无 pending task 残留。"""
        client_calls = []
        created_clients, composition = _patch_async_env(
            monkeypatch, composition_calls=client_calls, client_calls=client_calls)

        async def _scenario():
            app, comp, client = await build_dev_composition_async(_BASE_ENV)
            assert app is not None and comp is composition
            await close_dev_composition_async(comp, client)
            await close_dev_composition_async(comp, client)  # 幂等
            assert composition.closed is True
            assert created_clients[0].closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        assert client_calls.count("close") == 2
        assert client_calls.count("aclose") == 2
        # 正常清理路径无任何失败提示
        assert capsys.readouterr().err == ""

    def test_async_build_failure_closes_real_httpx_client(
            self, monkeypatch):
        """A 的真实客户端变体：真实 httpx.AsyncClient（记录子类）经异步
        失败路径后 ``is_closed`` 为 True——不依赖 fake 的自定义标志。"""
        created_clients = []

        class _Recording(httpx.AsyncClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_clients.append(self)

        monkeypatch.setattr(dev_server, "httpx",
                            SimpleNamespace(AsyncClient=_Recording))
        monkeypatch.setattr(
            dev_server, "load_model_factory",
            lambda path: (lambda: SimpleNamespace(step=lambda request: None)),
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("组合根装配失败")

        monkeypatch.setattr(
            dev_server, "build_canonical_persistent_composition", _boom)

        async def _scenario():
            with pytest.raises(RuntimeError, match="组合根装配失败"):
                await build_dev_composition_async(_BASE_ENV)
            assert created_clients[0].is_closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())

    def test_async_close_failure_collected_without_masking(
            self, monkeypatch, capsys):
        """清理自身失败：stderr 收集类型名（无内部文本），不掩盖调用方
        正在传播的原始异常，其余清理项不被阻断。"""

        class _BrokenComposition:
            def close(self):
                raise RuntimeError("close 失败")

        class _BrokenClient:
            async def aclose(self):
                raise RuntimeError("aclose 失败")

        async def _scenario():
            with pytest.raises(RuntimeError, match="原始业务异常"):
                try:
                    raise RuntimeError("原始业务异常")
                except RuntimeError:
                    await close_dev_composition_async(
                        _BrokenComposition(), _BrokenClient())
                    raise
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        captured = capsys.readouterr()
        assert "composition.close" in captured.err
        assert "http_client.aclose" in captured.err
        # 提示仅含类型名，不含内部异常文本
        assert "close 失败" not in captured.err
        assert "aclose 失败" not in captured.err


class TestAsyncClosePartialFailureIsolation:
    """B07-C3.7.1：异步清理的部分失败隔离——一个资源的清理失败不得
    阻断另一个资源的**实际关闭**（而非仅 stderr 报告后遗漏）。"""

    def test_d_composition_failure_still_closes_client(self, capsys):
        """d：composition.close 失败 → http_client 仍实际关闭。"""

        class _BrokenComposition:
            def close(self):
                raise RuntimeError("close 失败")

        calls = []
        client = _FakeAsyncClient(calls)

        async def _scenario():
            await close_dev_composition_async(_BrokenComposition(), client)
            assert client.closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        captured = capsys.readouterr()
        assert "composition.close" in captured.err
        # 提示仅含类型名，不含内部异常文本
        assert "close 失败" not in captured.err

    def test_e_client_failure_after_composition_closed(self, capsys):
        """e：http_client.aclose 失败 → composition.close 已实际执行。"""
        calls = []
        composition = _FakeComposition(calls)

        class _BrokenClient:
            async def aclose(self):
                raise RuntimeError("aclose 失败")

        async def _scenario():
            await close_dev_composition_async(composition, _BrokenClient())
            assert composition.closed is True
            _assert_no_pending_tasks()

        asyncio.run(_scenario())
        captured = capsys.readouterr()
        assert "http_client.aclose" in captured.err
        assert "aclose 失败" not in captured.err


def test_dev_log_path_lives_under_agent_logs():
    """裸入口日志必须落在 ``Agent/logs/``，与 ops 运维日志同处。

    真机教训（2026-10-04）：曾用 ``parents[2]`` 把日志写到**仓库根**
    ``logs/dev_server.log``——文件确实生成了、内容也有用，但位置与文档承诺
    的 ``Agent/logs/dev_server.log`` 不符，排查时按文档去翻是空的。
    """
    from Agent.bootstrap.dev_server import _DEV_LOG_PATH

    parts = _DEV_LOG_PATH.parts
    assert parts[-2:] == ("logs", "dev_server.log"), _DEV_LOG_PATH
    assert "Agent" in parts, f"日志不在 Agent/ 下：{_DEV_LOG_PATH}"
