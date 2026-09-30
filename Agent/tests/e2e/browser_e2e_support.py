# -*- coding: utf-8 -*-
"""B07-C10.2 浏览器 E2E 支撑设施（显式 opt-in；脱敏、无凭据、可重复运行）。

设计边界（B07-C10.2 指令第二部分）：
- **不依赖**真实用户、真实 Cookie、真实 API Key、真实 ``heritage_db`` 数据或
  生产服务：Django 侧使用 ``heritage_project.test_settings`` + 临时文件
  sqlite + 本测试自建 fixtures（1 个测试用户 / 3 个 Heritage / 2 条收藏）；
  canonical 侧使用 dev_server 子进程 + ``HERITAGE_DEV_MODEL_FACTORY`` 指向
  本模块的确定性 fake 模型（零网络、零 Key、不调用任何真实模型）；
- canonical 持久化使用既有授权库 ``heritage_agent_v1``（与集成测试同一
  前置门）：测试前后对测试用户做"快照-精准清理"，仅删除本次运行新增的
  thread 及其子行（先子后父），绝不 TRUNCATE/DROP/ALTER；
- 浏览器运行依赖显式 opt-in（环境变量 ``HERITAGE_E2E_BROWSER=1``）：
  Playwright 未安装、系统浏览器不可用、或授权库环境未配置时一律 **skip**
  而非失败；默认回归门（unit/component/api/contract 四目录）不收集本目录，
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
CANONICAL_PORT = 8011
TEST_USERNAME = "e2e-browser-user"
TEST_PASSWORD = "e2e-only-password-1"
_TEST_USER_ID_FLOOR = 1_500_000_000
_TEST_USER_ID_SPAN = 500_000_000

# canonical 每 Thread 的子行清理顺序（先子后父；绝不触碰 schema）。
_THREAD_CHILD_TABLES = (
    ("planning_drafts", "thread_id"),
    ("transcript_messages", "thread_id"),
    ("recovery_checkpoints", "thread_id"),
    ("runtime_events", "thread_id"),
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
    """``HERITAGE_DEV_MODEL_FACTORY`` 指向的确定性测试模型工厂。

    返回满足 canonical ``RuntimeModel`` 协议（``async step(request)``）的
    固定回复模型：零网络、零 API Key、每次返回同一句固定文案。

    B07-C22 二期：按输入内容分流支持交互场景——消息含「给我一个行程
    推荐」时模型主动请求澄清（``request_interaction``，Run 挂起
    WAITING_FOR_USER）；resume 答案「西安市」作为下一模型步输入返回
    终态正文。其余输入维持原固定回复（主旅程/渲染安全场景不受影响）。
    """
    from Agent.runtime.model import ModelResponse, ToolCallRequest

    _ASK_TRIGGER = "给我一个行程推荐"
    _ASK_ANSWER = "西安市"

    class _FakeRuntimeModel:
        def __init__(self):
            self.planning_steps = {}

        async def step(self, request):
            text = (request.user_input or "").strip()
            if text == "我从西安出发，玩三天，自驾，喜欢传统技艺":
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
                    return ModelResponse(tool_calls=[ToolCallRequest(
                        "update-1", "update_draft",
                        {"draft_id": draft_id, "fields": {
                            "departure_location": "西安", "travel_days": 3,
                            "travel_mode": "self_driving", "interests": ["crafts"],
                        }},
                    )], token_usage=1)
                assert request.pending_tool_results[0].ok
                return ModelResponse(content="已记录你的条件，可以点击开始生成路线。",
                                     done=True, token_usage=1)
            if _ASK_TRIGGER in text:
                return ModelResponse(
                    request_interaction=True,
                    interaction_prompt="你想从哪个城市出发？",
                    interaction_options=["西安市", "宝鸡市"],
                    token_usage=1,
                )
            if text == _ASK_ANSWER:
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


def setup_django_and_fixtures(db_path: Path) -> dict:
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
    test_user_id = _TEST_USER_ID_FLOOR + secrets.randbelow(_TEST_USER_ID_SPAN)
    user = User.objects.create_user(
        id=test_user_id,
        username=TEST_USERNAME,
        email=f"{TEST_USERNAME}@example.invalid",
        password=TEST_PASSWORD,
    )
    # profile 页面读取 user.profile；临时库不走真实注册流程，显式补齐夹具。
    from heritage_api.user_models import UserProfile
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
    （C10.1 实证），必须 ThreadingMixIn。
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
    """``HERITAGE_DEV_TRAVEL_PROVIDER_FACTORY`` 返回的能力包（planner 必备）。"""

    def __init__(self, planner, geocoding) -> None:
        self.planner = planner
        self.geocoding = geocoding


class _FakeProfileReader:
    """项目内容事实的确定性替身（B07-C20；含站内图集路径）。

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
    """``HERITAGE_DEV_TRAVEL_PROVIDER_FACTORY`` 指向的确定性旅行能力工厂。

    组合确定性规划引擎 + fake 地点事实/解析/路线 provider：零网络、零
    Key、不写业务库；天气 provider 缺席（引擎据实生成待确认项，正好
    覆盖候选预览中"不可靠数据如实标记"路径）；项目内容事实由
    :class:`_FakeProfileReader` 提供，覆盖「内容 → 候选卡 → 报告」的
    渲染链路（B07-C20）。
    """
    from Agent.domain.itinerary.travel_planner_engine import DeterministicItineraryPlanner

    geocoding = _FakeGeocoding()
    planner = DeterministicItineraryPlanner(
        heritage_location_reader=_FakeHeritageLocationReader(),
        route_provider=_FakeRouteProvider(),
        geocoding_provider=geocoding,
        heritage_profile_reader=_FakeProfileReader(),
    )
    return _FakeTravelProviderBundle(planner=planner, geocoding=geocoding)


def spawn_canonical(log_path: Path, live_port: int = LIVE_PORT,
                    canonical_port: int = CANONICAL_PORT):
    """启动 canonical dev_server 子进程（fake 模型工厂 + verify 指向 LiveServer）。

    持久化环境沿用本机既有 ``HERITAGE_AGENT_V1_DB_*``（dev_server 内部经
    ``load_local_dev_environment`` 读取，本函数不复制任何凭据到日志）。
    同时注入 fake 旅行能力工厂：候选行程生成本地确定性完成（零网络）。
    """
    env = dict(os.environ)
    env["HERITAGE_DEV_PORT"] = str(canonical_port)
    env["HERITAGE_DEV_IDENTITY_VERIFY_URL"] = (
        f"http://127.0.0.1:{live_port}/api/agent-auth/verify/"
    )
    env["HERITAGE_DEV_MODEL_FACTORY"] = (
        "Agent.tests.e2e.browser_e2e_support:build_fake_model"
    )
    env["HERITAGE_DEV_TRAVEL_PROVIDER_FACTORY"] = (
        "Agent.tests.e2e.browser_e2e_support:build_fake_travel_providers"
    )
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "Agent.bootstrap.dev_server"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return proc, log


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
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def authorized_components():
    """按授权库配置构建持久化组件（与 dev_server 子进程同源环境合并）。"""
    from Agent.bootstrap.dev_server import load_local_dev_environment
    from Agent.infrastructure.persistence import (
        build_persistence_components,
        load_persistence_config,
    )

    config = load_persistence_config(load_local_dev_environment(None))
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
