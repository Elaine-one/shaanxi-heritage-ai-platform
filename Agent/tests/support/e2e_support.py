# -*- coding: utf-8 -*-
"""浏览器 E2E 支撑设施（显式 opt-in；脱敏、无凭据、可重复运行）。

设计边界：
- **不依赖**真实用户、真实 Cookie、真实 API Key、真实 ``heritage_db`` 数据或
 生产服务：Django 侧使用 ``heritage_project.test_settings`` + 临时文件
 sqlite + 本测试自建 fixtures（1 个测试用户 / 3 个 Heritage / 2 条收藏）；
 Agent 服务端使用 dev_server 子进程 + ``AGENT_DEV_MODEL_FACTORY`` 指向
 本模块的确定性 fake 模型（零网络、零 Key、不调用任何真实模型）；
- 持久化使用既有授权库 ``heritage_agent_v1``（与集成测试同一
 前置门）：测试前后对测试用户做"快照-精准清理"，仅删除本次运行新增的
 thread 及其子行（先子后父），绝不 TRUNCATE/DROP/ALTER；
- 浏览器运行依赖显式 opt-in（环境变量 ``HERITAGE_E2E_BROWSER=1``）：
 Playwright 未安装、系统浏览器不可用、或授权库环境未配置时一律 **skip**
 而非失败；默认回归门（unit/api/contract 三目录）不收集本目录，
 且本模块在任何测试进程中被导入也零副作用（无顶层 Django/浏览器初始化）；
- 不自动下载浏览器内核、不自动安装包、不修改用户环境；channel 默认
 ``msedge``（可用 ``HERITAGE_E2E_BROWSER_CHANNEL`` 覆盖），仅尝试启动
 本机已有浏览器；
- 输出只含脱敏断言摘要（数量、枚举文案、布尔值、临时测试对象的行号），
 不打印请求正文、Cookie、Session、用户信息或业务数据行。
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import threading
import time
from importlib import import_module
from pathlib import Path
from wsgiref.simple_server import WSGIServer

REPO_ROOT = Path(__file__).resolve().parents[3]

LIVE_PORT = 8977
# 与 ``Agent.bootstrap.dev_server`` 的默认端口（8010）错开：两者相同会让
# E2E 与开发中的 agent 互相顶替——``wait_canonical`` 把 401 也当作「已就绪」，
# 于是本机跑着开发 agent 时，E2E 会连上那个 agent 走完整个旅程，而它按
# 8010 之外的 verify 地址校验身份，表现为满屏 401 而非端口冲突。E2E 必须
# 独占自己的端口，才能与开发 agent 并存。
# 可经环境变量覆盖：默认 8011 与真实栈 compose 的 agent 宿主映射冲突时
# （真实栈运行期间跑 E2E），用 AGENT_E2E_CANONICAL_PORT 换隔离端口。
CANONICAL_PORT = int(os.environ.get('AGENT_E2E_CANONICAL_PORT', '8011'))
TEST_USERNAME = "e2e-browser-user"
TEST_PASSWORD = "e2e-only-password-1"
_TEST_USER_ID_FLOOR = 1_500_000_000
_TEST_USER_ID_SPAN = 500_000_000

# canonical 每 Thread 的子行清理顺序（先子后父；绝不触碰 schema）。
# 报告链/研究/规划子表一并纳入，否则 report_operations、artifacts、
# plan_revisions、thread_research_records 会在隔离实例留 orphan，影响后续
# 断言与重复运行（如 plan 维度的 report_version 唯一键）。
_THREAD_CHILD_TABLES = (
    ("conversation_summary_heads", "thread_id"),
    ("conversation_summaries", "thread_id"),
    ("report_operations", "thread_id"),
    ("artifacts", "thread_id"),
    ("plan_revisions", "thread_id"),
    ("plans", "thread_id"),
    ("thread_research_records", "thread_id"),
    ("planning_drafts", "thread_id"),
    ("transcript_messages", "thread_id"),
    ("recovery_checkpoints", "thread_id"),
    ("runtime_events", "thread_id"),
    ("thread_deletion_runs", "thread_id"),
    ("thread_deletions", "thread_id"),
    ("runs", "thread_id"),
)

__all__ = [
    "REPO_ROOT",
    "LIVE_PORT",
    "CANONICAL_PORT",
    "TEST_USERNAME",
    "browser_opt_in",
    "build_fake_model",
    "build_fake_travel_providers",
    "setup_django_and_fixtures",
    "start_django_live_server",
    "spawn_canonical",
    "wait_canonical",
    "authorized_components",
    "snapshot_user_thread_ids",
    "cleanup_user_threads",
    "count_thread_run_plans",
    "count_runs_for_threads",
]


def browser_opt_in() -> bool:
    """显式 opt-in 判定：仅 ``HERITAGE_E2E_BROWSER=1`` 时启用浏览器 E2E。"""
    return os.environ.get("HERITAGE_E2E_BROWSER", "").strip() == "1"


def build_fake_model():
    """``AGENT_DEV_MODEL_FACTORY`` 指向的确定性测试模型工厂。

 返回满足 canonical ``RuntimeModel`` 协议（``async step(request)``）的
 脚本化模型：零网络、零 API Key。

 起假模型**真实执行当前工具与报告契约**，不再只回固定文案：

 - 规划消息：start_planning → update_draft（五必填 + interests）→
 edit_working_draft（replace_days：出发地交通 + 首景点，v13 交付门要求
 工作稿修订存在后报告卡才出现）→ 终态；
 - 报告动作消息（生成/更新攻略）：read_working_draft →
 begin_report_task（带 supersedes_operation_id 重绑定服务端预建的
 操作——与真实模型同样从任务系统提示里解析操作 ID）→
 save_travel_report（模型写完整解说，服务端渲染并自动保存）。
 报告阶段禁改稿（契约对齐）：假模型不再在报告 Run 里
 调 edit_working_draft；v2 更新走"同一 revision 重生成"。
 - 同一会话**第二次**更新请求：如实结束（业务未完成），用于验证旧报告
 保留与 honest incomplete；
 - 「给我一个行程推荐」触发 ask_user 交互（语义保留）。
 """
    import json as _json
    import re as _re

    from Agent.runtime.models.model import ModelResponse, ToolCallRequest

    _ASK_TRIGGER = "给我一个行程推荐"
    # 批量提问触发（浏览器多题卡 E2E）：一次中断问 3 题。
    _BATCH_ASK_TRIGGER = "一次问三个问题"
    _BATCH_ANSWER_MARK = "批量答案已收到"
    _ASK_ANSWER = "西安市"
    _SLOW_TRIGGER = "断流测试：慢回答"
    _VERY_SLOW_TRIGGER = "断流测试：很慢回答"
    _FAST_TRIGGER = "断流测试：快回答"
    # 报告卡按钮的代发消息已改成用户话术（帮我生成攻略 /
    # 根据最新行程更新攻略），假模型触发词同步放宽为两个动作词。
    _REPORT_TRIGGER = "生成攻略"
    _PLANNING_TRIGGER = (
        "我和朋友两个人从西安出发，玩三天，自驾，预算暂不确定，喜欢传统技艺")
    _OP_ID_PATTERN = _re.compile(r"操作 ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")

    class _FakeRuntimeModel:
        def __init__(self):
            self.planning_steps = {}
            self.report_steps = {}
            # 更新失败模拟按 **run** 计数（同一 run 的每个模型步共享一次尝试）：
            # 同一会话首次报告 run 走完整保存链；第二次报告 run 如实结束
            # （业务未完成），用于验证旧报告保留与 incomplete 语义。
            self.report_run_attempts = {}
            self.report_runs_seen = {}
            self.report_steps_seen = set()
            self.report_views = {}
            self.slow_steps = {}

        def _task_operation_id(self, request):
            """从任务系统提示解析服务端预建的操作 ID（真实模型同样读它）。

 历史条目经 checkpoint 冻结往返是 mappingproxy 而非 dict——
 按 Mapping 判别，不能用 isinstance(dict)。
 """
            from collections.abc import Mapping as _Mapping
            for entry in (request.model_history or ()):
                content = entry.get("content", "") if isinstance(entry, _Mapping) else ""
                match = _OP_ID_PATTERN.search(str(content))
                if match:
                    return match.group(1)
            return None

        async def step(self, request):
            text = (request.user_input or "").strip()

            # 独立审阅网关：无工具 + 审阅 JSON 输入 → 封闭 verdict。
            if request.allowed_tools == () and text.startswith('{"user_request"'):
                return ModelResponse(content=_json.dumps(
                    {"verdict": "consistent", "conflicts": [], "core_support": []},
                    ensure_ascii=False), token_usage=25)

            if text == _FAST_TRIGGER:
                return ModelResponse(content="快回答完成", done=True, token_usage=1)

            if text == _SLOW_TRIGGER:
                step = self.slow_steps.get(request.run_id, 0)
                self.slow_steps[request.run_id] = step + 1
                if step == 0:
                    return ModelResponse(content="第一段慢回答", token_usage=1)
                import asyncio as _asyncio
                await _asyncio.sleep(1.5)
                return ModelResponse(content="慢回答完成", done=True, token_usage=1)

            # 更慢的一轮：供「断流后切走再返回」用例使用，确保浏览器完成
            # 若干次有界核对期间 Run 仍是 running，不靠测试延长等待。
            if text == _VERY_SLOW_TRIGGER:
                key = ("very", request.run_id)
                step = self.slow_steps.get(key, 0)
                self.slow_steps[key] = step + 1
                if step == 0:
                    return ModelResponse(content="第一段很慢回答", token_usage=1)
                import asyncio as _asyncio
                await _asyncio.sleep(6.0)
                return ModelResponse(content="很慢回答完成", done=True, token_usage=1)

            if text == _PLANNING_TRIGGER:
                step = self.planning_steps.get(request.run_id, 0)
                self.planning_steps[request.run_id] = step + 1
                if step == 0:
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "start-1", "start_planning", {},
                    )], token_usage=1)
                if step == 1:
                    result = request.pending_tool_results[0]
                    assert result.ok, result.error_code
                    draft_id = result.content["draft_id"]
                    # 命题契约：fields 为 {value, quote, kind?}，
                    # quote 逐字摘自触发消息原文。
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "update-1", "update_draft",
                        {"draft_id": draft_id, "fields": {
                            "departure_location": {"value": "西安",
                                                   "quote": "从西安出发"},
                            "travel_days": {"value": 3, "quote": "玩三天",
                                            "kind": "day_count"},
                            "travel_mode": {"value": "self_driving",
                                            "quote": "自驾"},
                            "companion_count": {"value": 2, "quote": "两个人"},
                            "budget_range": {"value": "暂不确定",
                                             "quote": "预算暂不确定"},
                            "interests": {"value": ["crafts"],
                                          "quote": "传统技艺"},
                        }},
                    )], token_usage=1)
                if step == 2:
                    # 工具目录晋升：编辑工具属延迟披露工具，必须先经
                    # search_tools 确认可用才能调用（未晋升调用会被内核
                    # fail-closed 拒绝，不静默放行）。
                    result = request.pending_tool_results[0]
                    assert result.ok, result.error_code
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "search-1", "search_tools",
                        {"query": "replace_itinerary_days"},
                    )], token_usage=1)
                if step == 3:
                    # v13 交付门：报告卡生成入口只在工作稿修订（working
                    # revision）存在后出现——需求齐备后由模型用
                    # edit_working_draft 形成工作稿（与真实新流程一致：
                    # 无活动先形成工作稿，再谈生成）。
                    result = request.pending_tool_results[0]
                    assert result.ok, result.error_code
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "edit-1", "replace_itinerary_days",
                        {"expected_draft_version": 2,
                         "expected_revision_id": None,
                         "days": [
                             {"day_index": 1, "theme": "城墙与传统技艺",
                              "items": [
                                  {"kind": "transport", "title": "西安到西安城墙",
                                   "origin": {"place_id": "西安", "name": "西安"},
                                   "destination": {"place_id": "xian-city-wall",
                                                   "name": "西安城墙"},
                                   "mode": "driving", "start_time": "08:30",
                                   "duration_minutes": 30},
                                  {"kind": "poi", "title": "西安城墙",
                                   "place": {"place_id": "xian-city-wall",
                                             "name": "西安城墙"},
                                   "start_time": "09:00",
                                   "duration_minutes": 120}]},
                             {"day_index": 2, "theme": "博物馆与非遗",
                              "items": [
                                  {"kind": "poi", "title": "陕西历史博物馆",
                                   "place": {"place_id": "shaanxi-history-museum",
                                             "name": "陕西历史博物馆"},
                                   "start_time": "09:00",
                                   "duration_minutes": 150}]},
                             {"day_index": 3, "theme": "古塔与市井",
                              "items": [
                                  {"kind": "poi", "title": "大雁塔",
                                   "place": {"place_id": "xian-big-wild-goose-pagoda",
                                             "name": "大雁塔"},
                                   "start_time": "09:00",
                                   "duration_minutes": 120}]},
                         ]},
                    )], token_usage=1)
                assert request.pending_tool_results[0].ok, (
                    request.pending_tool_results[0].error_code)
                return ModelResponse(content="已记录你的条件，行程工作稿可以开始准备了。",
                                     done=True, token_usage=1)

            if _REPORT_TRIGGER in text or "更新攻略" in text:
                if request.run_id not in self.report_runs_seen:
                    self.report_runs_seen[request.run_id] = True
                    self.report_run_attempts[request.thread_id] = (
                        self.report_run_attempts.get(request.thread_id, 0) + 1)
                attempt = self.report_run_attempts[request.thread_id]
                step_key = (request.run_id, request.thread_id)
                step = self.report_steps.get(step_key, 0)
                self.report_steps[step_key] = step + 1
                # 第三次更新请求起：如实结束（业务未完成），最新成功版本必须
                # 保留。第 1/2 次分别产生 v1 首次生成与 v2 成功更新——
                # 浏览器用例必须同时覆盖"成功更新确实产生新版本"与
                # "失败不覆盖最新成功版本"，不能只测后者。
                if attempt >= 3:
                    return ModelResponse(
                        content="本次未能完成更新；上一份攻略仍可查看。",
                        done=True, token_usage=5)
                # 契约对齐：报告阶段工具面按设计**禁改稿**
                # （REPORT_STAGE_TOOLS 不含 edit_working_draft）。假模型旧
                # 脚本在报告 Run 里改工作稿，实际运行或测试会出现"工具不可用"
                # ——这是测试脚本与生产契约的冲突，修脚本而非放宽权限。
                # v2 更新改为"同一 revision 重生成"（纯内容改写，合法路径）。
                if step == 0:
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "rep-read", "read_working_draft", {})], token_usage=5)
                if step == 1:
                    # 报告工具属延迟披露工具，先经 search_tools 晋升。
                    read = request.pending_tool_results[-1]
                    assert read.ok, read.error_message
                    self.report_views[request.run_id] = read.content
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "rep-search-begin", "search_tools",
                        {"query": "begin_report_task"},
                    )], token_usage=5)
                if step == 2:
                    searched = request.pending_tool_results[-1]
                    assert searched.ok, searched.error_message
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "rep-search-save", "search_tools",
                        {"query": "save_travel_report"},
                    )], token_usage=5)
                if step == 3:
                    searched = request.pending_tool_results[-1]
                    assert searched.ok, searched.error_message
                    view = self.report_views.get(request.run_id)
                    assert view is not None, "缺少 read_working_draft 结果"
                    # 服务端已预建操作（typed action）时显式 rebase 绑定；
                    # 无预建操作（纯文字声明）时不传 supersedes（与真实模型
                    # 同一契约：该参数类型为 string，缺省即首次声明）。
                    arguments = {
                        "expected_revision_id": view["working_revision_id"],
                        "expected_draft_version": view["requirements_version"],
                        "purpose": "draft",
                    }
                    operation_id = self._task_operation_id(request)
                    if operation_id:
                        arguments["supersedes_operation_id"] = operation_id
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "rep-begin", "begin_report_task", arguments)], token_usage=5)
                if step == 4:
                    begin = request.pending_tool_results[-1]
                    assert begin.ok, begin.error_message
                    content = """## 总览
以传统技艺为主线的三日行程。
### 第 1 天
第一天安排非遗体验与城区慢走。
### 第 2 天
第二天继续手作体验，下午留白。
### 第 3 天
第三天返程，上午整理伴手礼。
## 住宿与预算
住城区经济型酒店，预算按实际发生为准。
## 出发前清单
提前确认体验点接待与天气。
## 出发前确认
具体开放时间与体验收费待核实。"""
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "rep-save", "save_travel_report", {
                            "operation_id": begin.content["operation_id"],
                            "title": "非遗三日攻略", "content": content,
                        })], token_usage=5)
                saved = request.pending_tool_results[-1]
                assert saved.ok, saved.error_message
                assert saved.content.get("saved") is True, saved.content
                return ModelResponse(
                    content="攻略已生成并自动保存，可在右侧查看或下载。",
                    done=True, token_usage=5)

            if _BATCH_ASK_TRIGGER in text:
                return ModelResponse(
                    request_interaction=True,
                    interaction_prompt="从哪出发？",
                    interaction_field="departure_location",
                    interaction_questions=(
                        {"id": "departure", "prompt": "从哪出发？",
                         "options": ["西安市", "宝鸡市"],
                         "field": "departure_location"},
                        {"id": "days", "prompt": "玩几天？"},
                        {"id": "style", "prompt": "偏好哪种节奏？",
                         "options": ["紧凑", "轻松"], "allow_free_text": False},
                    ),
                    token_usage=1,
                )
            if _BATCH_ANSWER_MARK in text or text.startswith("1. "):
                return ModelResponse(
                    content="好的，已按批量答案准备行程。",
                    done=True,
                    token_usage=1,
                )
            if _ASK_TRIGGER in text:
                return ModelResponse(
                    request_interaction=True,
                    interaction_prompt="你想从哪个城市出发？",
                    interaction_options=["西安市", "宝鸡市"],
                    token_usage=1,
                )
            # 单题交互 resume 的模型输入是「题干 + 换行 + 回答：答案」
            # （interaction 批量通道的确定性格式）；裸答案仅在没有题目
            # 定义时出现。
            if text == _ASK_ANSWER or text.endswith(f"回答：{_ASK_ANSWER}"):
                return ModelResponse(
                    content="好的，已按西安市为你准备行程介绍。",
                    done=True,
                    token_usage=1,
                )
            return ModelResponse(
                content="这是测试环境的固定回复，用于验证 canonical 对话链路。",
                done=True,
                token_usage=1,
            )

    return _FakeRuntimeModel()


def setup_django_and_fixtures(db_path: Path, *, user_id: int | None = None) -> dict:
    """初始化 Django（临时文件 sqlite）+ 测试 fixtures。

 测试用户/收藏只存在于 ``db_path`` 临时库中，整个文件在收尾删除；
 Session 经 Django 真实密码校验（``login``）建立——Session 有效性由
 canonical verify 链逐请求检验。返回脱敏句柄：一次性临时 session 键、
 测试用户主键（canonical actor id）、收藏条目主键。
 """
    backend_dir = str(REPO_ROOT / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "heritage_project.test_settings")

    import django
    from django.conf import settings

    django.setup()
    settings.DATABASES["default"]["NAME"] = str(db_path)
    for host in ("127.0.0.1", "localhost"):
        if host not in settings.ALLOWED_HOSTS:
            settings.ALLOWED_HOSTS.append(host)
    # 同源网关上游显式指向本次拉起的 canonical（覆盖 test_settings 占位值；
    # canonical_proxy 每请求读取该设置）。
    settings.CANONICAL_AGENT_SERVICE_URL = (
        f"http://127.0.0.1:{CANONICAL_PORT}"
    )

    from django.contrib.auth.models import User
    from django.core.management import call_command

    call_command("migrate", verbosity=0, interactive=False)

    from heritage_api.models import Heritage, UserFavorite

    # canonical owner 使用 Django user id。每次运行使用高位随机 id，避免
    # 被中断的旧 E2E 残留与下一次临时 sqlite 中恒为 1 的用户混淆；收尾
    # 仍只按本次唯一 owner 精准删除差集，不碰既有 owner 的任何数据。
    test_user_id = user_id or (_TEST_USER_ID_FLOOR + secrets.randbelow(_TEST_USER_ID_SPAN))
    user = User.objects.create_user(
        id=test_user_id,
        username=TEST_USERNAME,
        email=f"{TEST_USERNAME}@example.invalid",
        password=TEST_PASSWORD,
    )
    # profile 页面读取 user.profile；临时库不走真实注册流程，显式补齐夹具。
    from heritage_api.models.user import UserProfile
    UserProfile.objects.get_or_create(user=user)
    heritages = [
        Heritage.objects.create(
            name=f"浏览器验证条目{index}",
            category="传统戏剧",
            region="陕西",
            description=f"浏览器验证条目{index}的测试描述文本",
        )
        for index in (1, 2, 3)
    ]
    UserFavorite.objects.create(user=user, heritage=heritages[0])
    UserFavorite.objects.create(user=user, heritage=heritages[1])

    # 官方测试模式：构造带 session 的伪请求完成真实 login（密码校验）。
    from django.contrib.auth import login
    from django.http import HttpRequest

    engine = import_module(settings.SESSION_ENGINE)
    request = HttpRequest()
    request.session = engine.SessionStore()
    request.session.create()
    login(request, user)
    # 中间件链之外 login() 不会自动落库：cycle_key() 换键后的认证数据必须
    # 显式 save()，否则库中行内无 _auth_user_id，服务端解析为匿名用户。
    request.session.save()
    session_key = request.session.session_key
    if not session_key:
        raise RuntimeError("测试 session 建立失败")
    return {
        "session_key": session_key,
        "user_pk": str(user.pk),
        "favorite_ids": [f"heritage-{heritages[0].pk}", f"heritage-{heritages[1].pk}"],
    }


def start_django_live_server(port: int = LIVE_PORT):
    """启动多线程 WSGI LiveServer（canonical verify 回环回调需要多线程）。

 单线程 WSGIServer 会让 canonical 每请求的 verify 回环调用排队死锁
 （.1 实证），必须 ThreadingMixIn。
 """
    from django.core.servers.basehttp import (
        WSGIRequestHandler,
        WSGIServer,
        get_internal_wsgi_application,
    )
    from socketserver import ThreadingMixIn

    class _ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            # 浏览器收尾断开 keep-alive 连接时的常规噪音，非测试缺陷。
            import sys

            exc_type = sys.exc_info()[0]
            if exc_type is ConnectionResetError:
                return
            super().handle_error(request, client_address)

    server = _ThreadedWSGIServer(("127.0.0.1", port), WSGIRequestHandler)
    server.set_app(get_internal_wsgi_application())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class _FakeHeritageLocationReader:
    """``HeritageLocationReader`` fake：任意合法稳定 ID → 陕西域内确定性坐标。

 坐标由 ID 末位数字微移（无数字则基准点），同一 ID 恒定同值；全部为
 显式 fake 事实（provider 标识可审计），不读真实业务库。
 """

    async def read_locations(self, heritage_ids):
        from Agent.domain.itinerary.travel_planning import (
            HeritageProjectLocation,
            LocationPrecision,
        )

        facts = {}
        for heritage_id in heritage_ids:
            digits = "".join(ch for ch in heritage_id if ch.isdigit())
            offset = int(digits[-1]) if digits else 0
            facts[heritage_id] = HeritageProjectLocation(
                heritage_id=heritage_id,
                name=f"测试非遗项目-{heritage_id}",
                region="陕西省西安市",
                category="传统戏剧",
                longitude=str(108.90 + 0.01 * (offset % 10)),
                latitude="34.30",
                precision=LocationPrecision.EXACT,
            )
        return facts


class _FakeGeocoding:
    """``GeocodingProvider`` fake：任意文本 → 西安市内固定精确坐标。"""

    async def resolve_location(self, raw_text, *, admin_hint=None):
        from Agent.domain.itinerary.travel_planning import (
            CapabilityState,
            CapabilityStatus,
            LocationPrecision,
            LocationRef,
            LocationResolution,
            LocationSource,
        )

        capability = CapabilityStatus(
            CapabilityState.AVAILABLE, provider="fake_geocoding",
            detail="浏览器端到端验证固定解析结果",
        )
        location = LocationRef(
            raw_text=raw_text,
            name="西安市",
            longitude="108.94",
            latitude="34.34",
            admin_region="陕西省西安市",
            precision=LocationPrecision.EXACT,
            source=LocationSource.PROVIDER,
        )
        return LocationResolution(capability=capability, location=location)


class _FakeRouteProvider:
    """``RouteProvider`` fake：固定估算距离/时长（estimated，可审计）。"""

    async def get_route(self, origin, stops, *, transport_mode):
        from Agent.domain.itinerary.travel_planning import (
            CapabilityState,
            CapabilityStatus,
            InformationStatus,
            RouteSummary,
        )

        return RouteSummary(
            capability=CapabilityStatus(
                CapabilityState.AVAILABLE, provider="fake_route",
                detail="浏览器端到端验证固定估算值",
            ),
            transport_mode=transport_mode,
            distance_km=45.2,
            duration_minutes=60,
            information_status=InformationStatus.ESTIMATED,
        )


class _FakeTravelProviderBundle:
    """``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 返回的能力包（geocoding 必备）。"""

    def __init__(self, geocoding) -> None:
        self.geocoding = geocoding


class _FakeProfileReader:
    """项目内容事实的确定性替身（含站内图集路径）。

 与业务库字段同形但**内容为测试文本**——E2E 只验证「内容能一路渲染
 到候选与报告」，真实字段丰富度由离线契约测试与真实数据冒烟覆盖。
 不注入知识库补足来源：E2E 的候选形状依赖用户勾选集，补足会改变
 既有断言的停靠集合。
 """

    async def read_profiles(self, heritage_ids):
        from Agent.domain.itinerary.travel_planning import HeritageProjectProfile

        return {
            value: HeritageProjectProfile(
                heritage_id=value,
                name=f"测试项目 {str(value).rsplit('-', 1)[-1]}",
                category="传统美术", level="国家级",
                batch="国家级第一批（2006年）", region="陕西省延安市",
                introduction="测试简介：用于验证候选与报告的内容渲染链路。",
                features="测试特色：造型夸张、色彩浓烈。",
                history="测试历史脉络。",
                inheritors="测试代表性传承人。",
                protection="测试保护与传承措施。",
                transmission_status="测试存续状况。",
                image_paths=("/media/heritage_images/ansaiyaogu/1.jpg",),
            )
            for value in heritage_ids
        }


def build_fake_travel_providers():
    """``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 指向的确定性旅行能力工厂。

 fake 地点解析：零网络、零 Key、不写业务库。行程规划由主 Agent 模型经
 工作稿工具承担，本工厂只提供 geocoding 能力。
 """
    geocoding = _FakeGeocoding()
    return _FakeTravelProviderBundle(geocoding=geocoding)


_FAKE_TRAVEL_FACTORY = (
    "Agent.tests.support.e2e_support:build_fake_travel_providers")


def spawn_canonical(log_path: Path, live_port: int = LIVE_PORT,
                    canonical_port: int = CANONICAL_PORT, *, db_env=None,
                    model_factory: str | None = None,
                    travel_provider_factory: str | None = _FAKE_TRAVEL_FACTORY):
    """启动 canonical dev_server 子进程（fake 模型工厂 + verify 指向 LiveServer）。

 持久化环境**只来自显式传入的隔离库 env**（数据隔离门；进程环境与
 Agent/.env 中的 ``AGENT_DB_*`` 一律剥离，防止组合根把迁移落到开发库）。
 默认注入 fake 旅行能力工厂（候选行程本地确定性完成、零网络）；
 ``travel_provider_factory=None`` 时不覆盖，使用 Agent/.env 配置的真实
 provider（仅用于需要真实地点归属的联调用例）。
 """
    env = dict(os.environ)
    if not db_env:
        raise RuntimeError("spawn_canonical 需要显式隔离库 env（C71 数据隔离门）")
    for key in [key for key in env if key.startswith("AGENT_DB_")]:
        env.pop(key, None)
    env.update(db_env)
    # Graph checkpoints and tool receipts are execution data too: never inherit
    # the developer's SQLite site just because MySQL was isolated correctly.
    env["AGENT_CHECKPOINT_DB"] = str(log_path.resolve().with_name(
        f"{log_path.stem}-{secrets.token_hex(6)}.checkpoint.db"))
    # 隔离实例没有已发布语料：显式置空 dev 知识库三键（.env 提供的值会被
    # 同名进程环境覆盖为空 → 检索能力缺席，这是合法状态：Run 以"未装配"
    # 语义留空继续），dev_server 不再因空 corpus 拒启。仅 pop 不够——缺失键
    # 会从 Agent/.env 补缺而重新生效。
    for key in ("AGENT_DEV_PUBLISHED_CORPUS_ID", "AGENT_DEV_KNOWLEDGE_PERSIST_DIR",
                "AGENT_DEV_KNOWLEDGE_MODEL_PATH"):
        env[key] = ""
    env["AGENT_DEV_PORT"] = str(canonical_port)
    # 报告发布需要对象存储；浏览器 E2E 无 MinIO，显式 opt-in 进程内替身
    # （组合根只认 inmemory，其余取值 fail-closed）。
    env["AGENT_DEV_REPORT_OBJECT_STORE"] = "inmemory"
    env["AGENT_DEV_IDENTITY_VERIFY_URL"] = (
        f"http://127.0.0.1:{live_port}/api/agent-auth/verify/"
    )
    # 真实模型模式（显式 opt-in）：开启时不注入假模型工厂，走 LLM_*
    # 生产工厂；默认（浏览器旅程）仍用确定性假模型，零额度消耗。
    if model_factory:
        # 显式注入（离线故障注入）：优先于默认假模型。
        env["AGENT_DEV_MODEL_FACTORY"] = model_factory
    elif os.environ.get("AGENT_E2E_REAL_MODEL") != "1":
        env["AGENT_DEV_MODEL_FACTORY"] = (
            "Agent.tests.support.e2e_support:build_fake_model"
        )
    if travel_provider_factory is not None:
        env["AGENT_DEV_TRAVEL_PROVIDER_FACTORY"] = travel_provider_factory
    else:
        # 让 Agent/.env 的真实 provider 工厂生效；不得继承进程里的 fake。
        env.pop("AGENT_DEV_TRAVEL_PROVIDER_FACTORY", None)
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "Agent.bootstrap.dev_server"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return proc, log


def ensure_port_free(port: int) -> None:
    """端口被其他进程占用时立即失败：不能把对方服务误认作测试服务。

 仅检查可连接性（不读写数据）；占用者身份不猜测，报错让操作者处置。
 """
    import socket as _socket

    probe = _socket.socket()
    probe.settimeout(0.5)
    try:
        probe.connect(("127.0.0.1", port))
    except OSError:
        return
    finally:
        probe.close()
    raise RuntimeError(
        f"端口 127.0.0.1:{port} 已被其他进程占用；拒绝启动测试服务"
        "（可能是残留的 dev_server 或无关服务，请先释放端口）")


def wait_canonical(proc, base_url: str, timeout: float = 90.0) -> bool:
    """轮询 canonical 就绪（无凭据探测：200/307/401/403 均视为已监听）。"""
    import httpx

    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            response = httpx.get(
                base_url + "/api/v1/threads",
                timeout=3.0,
                follow_redirects=False,
            )
            if response.status_code in (200, 307, 401, 403):
                # 端口有应答不等于应答者是本测试的服务：liveness 是匿名
                # 探针，返回 {"status":"live"} 才认（占用者通常不满足）。
                try:
                    # health 路由挂载在 /api/v1 前缀下（api_v1.health_router）。
                    probe = httpx.get(base_url + "/api/v1/health/live", timeout=3.0)
                    if probe.status_code == 200 and probe.json().get("status") == "live":
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(1)
    return False


def isolated_db_env():
    """从显式指定的隔离实例读取测试配置。

    AGENT_E2E_DB_ENV_FILE 应指向 scripts/harness_test_mysql.py 生成的 test.env。
    配置文件只提供连接参数。建表或迁移前仍须通过 verify_db_identity 核对
    实例 UUID 和专用标记，避免将测试数据写入开发库。
    """
    env_file = os.environ.get("AGENT_E2E_DB_ENV_FILE", "").strip()
    if not env_file:
        raise RuntimeError(
            "浏览器 E2E 需要显式隔离数据库：设置 AGENT_E2E_DB_ENV_FILE "
            "指向隔离实例 test.env（不得指向 Agent/.env 或开发库）")
    path = Path(env_file)
    if not path.is_file():
        raise RuntimeError(f"AGENT_E2E_DB_ENV_FILE 不存在：{env_file}")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.startswith(("AGENT_DB_", "AGENT_TEST_MYSQL_")):
            values[key] = value
    required = ("AGENT_DB_HOST", "AGENT_DB_PORT", "AGENT_DB_NAME", "AGENT_DB_USER",
                "AGENT_DB_PASSWORD", "AGENT_TEST_MYSQL_UUID", "AGENT_TEST_MYSQL_MARKER")
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise RuntimeError("隔离 env 文件缺少必需配置: " + ", ".join(missing))
    if values["AGENT_DB_NAME"] != "heritage_agent_v1":
        raise RuntimeError(
            f"隔离库名必须为 heritage_agent_v1（收到 {values['AGENT_DB_NAME']}）；"
            "开发库或其他库一律拒绝")
    return values


def verify_db_identity(db_env, *, connect=None):
    """连接目标库并核验实例身份；任何不匹配立即拒绝（迁移前调用）。

 开发库没有 ``harness_test_control`` marker 表且 ``@@server_uuid`` 不同，
 因此"env 文件指向开发库 / 指错实例 / marker 伪造"三类都会在这里失败。
 ``connect`` 仅供测试注入替身；生产路径用真实 pymysql 连接。
 """
    if connect is None:
        import pymysql

        def connect(**kwargs):
            return pymysql.connect(connect_timeout=5, **kwargs)

    connection = connect(host=db_env["AGENT_DB_HOST"],
                         port=int(db_env["AGENT_DB_PORT"]),
                         user=db_env["AGENT_DB_USER"],
                         password=db_env["AGENT_DB_PASSWORD"],
                         database=db_env["AGENT_DB_NAME"])
    try:
        from Agent.tests.integration.mysql_safety import verify_isolated_mysql

        with connection.cursor() as cursor:
            verify_isolated_mysql(cursor,
                                  expected_uuid=db_env["AGENT_TEST_MYSQL_UUID"],
                                  expected_marker=db_env["AGENT_TEST_MYSQL_MARKER"])
    finally:
        connection.close()
    return True


def authorized_components(db_env=None):
    """按隔离实例配置构建持久化组件（必须显式传入 isolated_db_env()）。

 身份核验发生在 ``build_persistence_components`` **之前**——后者会应用
 迁移，任何把迁移引到非隔离实例的路径都必须在此之前被拒绝。
 """
    from Agent.infrastructure.persistence import (
        build_persistence_components,
        load_persistence_config,
    )

    if not db_env:
        raise RuntimeError("浏览器 E2E 必须经 isolated_db_env() 显式指定隔离库")
    verify_db_identity(db_env)
    config = load_persistence_config({**os.environ, **db_env})
    return build_persistence_components(config)


def snapshot_user_thread_ids(components, user_id: str) -> set:
    """只读快照：测试用户在授权库中的既有 thread_id 集合。"""
    with components.pool.transaction() as cur:
        cur.execute("SELECT thread_id FROM threads WHERE user_id = %s", (user_id,))
        return {row[0] for row in cur.fetchall()}


def cleanup_user_threads(components, user_id: str, before_ids: set) -> int:
    """精准清理：仅删除本次新增（差集）thread 及其子行，返回删除个数。"""
    after = snapshot_user_thread_ids(components, user_id)
    new_ids = sorted(after - before_ids)
    with components.pool.transaction() as cur:
        for thread_id in new_ids:
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, thread_id=thread_id)
            for table, column in _THREAD_CHILD_TABLES:
                cur.execute(
                    f"DELETE FROM {table} WHERE {column} = %s", (thread_id,)
                )
            cur.execute("DELETE FROM threads WHERE thread_id = %s", (thread_id,))
    return len(new_ids)


def count_thread_run_plans(components, thread_id: str) -> dict:
    """只读计数：指定 thread 的 runs/plans 行数（start gate DB 级断言用）。"""
    counts = {}
    with components.pool.transaction() as cur:
        cur.execute("SELECT COUNT(*) FROM runs WHERE thread_id = %s", (thread_id,))
        counts["runs"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM plans WHERE thread_id = %s", (thread_id,))
        counts["plans"] = cur.fetchone()[0]
    return counts


def count_runs_for_threads(components, thread_ids) -> int:
    """只读计数：给定 thread_id 集合的 runs 总行数（本次新增范围断言用）。"""
    ids = sorted(thread_ids)
    if not ids:
        return 0
    placeholders = ", ".join("%s" for _ in ids)
    with components.pool.transaction() as cur:
        cur.execute(
            f"SELECT COUNT(*) FROM runs WHERE thread_id IN ({placeholders})",
            tuple(ids),
        )
        return cur.fetchone()[0]
