# -*- coding: utf-8 -*-
"""canonical API 身份验证测试替身（B07-C1；2026-09-02 安全修正后契约）。

``SessionIdentityProviderStub`` 模拟生产 ``DjangoSessionIdentityProvider``
+ Django verify endpoint 的组合对外契约（供 canonical app 测试显式注入）：

- 所有请求先判定 session（缺失/无效统一 → ``UNAUTHENTICATED``，不区分、
  不泄露存在性，**不再进行任何 CSRF/来源校验**）；
- session 有效且方法为 safe（GET/HEAD/OPTIONS）→ 返回身份；
- session 有效且方法为 unsafe → 按真实链路顺序校验：
  1. 来源门：``Origin`` 存在时必须是同源或受信任 origin（非法 →
     ``CSRF_FAILURE``）；``Origin`` 缺失时 ``Referer`` 必须为 https 且
     host 受信任（镜像 Django verify view 复用
     ``CsrfViewMiddleware._check_referer`` 的 secure 分支规则）；缺失或
     不合法 → ``CSRF_FAILURE``；
  2. CSRF token：``X-CSRFToken`` 不匹配 → ``CSRF_FAILURE``；
- 绝不读取 ``X-Actor-User-Id``（该 header 已退出 canonical 生产契约）。

边界声明：本替身**不是**真实 CSRF/Origin 校验——它只模拟认证顺序与错误
语义。真实 Django Session/CSRF/Origin 行为由 backend Django 端点测试
（``heritage_api.tests``）验证（其中 Origin 三态由真实
``CsrfViewMiddleware`` 判定）；生产 provider 的转发与响应映射由
``test_django_identity_provider.py`` 以 httpx MockTransport 验证。
"""

from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from Agent.api_v1.auth import SAFE_METHODS, ActorIdentity
from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError

__all__ = ["SessionIdentityProviderStub"]


class SessionIdentityProviderStub:
    """测试替身：显式注入 ``CanonicalDeps.identity_provider``，无全局状态。"""

    CSRF_TOKEN = "test-csrf-token"
    """替身认定的有效 CSRF token（对应浏览器真实从 /api/auth/csrf/ 获取）。"""

    SESSION_COOKIE_NAME = "sessionid"

    SAME_ORIGIN = "http://testserver"
    """Django 请求自身 origin（``_origin_verified`` 的精确匹配分支）。"""

    TRUSTED_ORIGIN = "http://localhost:5173"
    """替身认定的受信任浏览器 origin（对应生产 CSRF_TRUSTED_ORIGINS 语义）。"""

    TRUSTED_REFERER_HOSTS = frozenset({"testserver", "localhost:5173"})
    """Origin 缺失时 Referer 回退校验接受的 host（镜像 Django secure 分支：
    https + trusted origins / cookie domain / 请求 host）。"""

    def __init__(self, valid_csrf: str = CSRF_TOKEN):
        self._valid_csrf = valid_csrf
        self._sessions: dict[str, str] = {}

    # ── 测试注册与请求构造辅助 ──────────────────────────────────────────

    def add_user(self, user_id: str) -> str:
        """注册一个 user → sessionid 映射（sessionid 形如 ``sid-<user_id>``）。"""
        session_id = f"sid-{user_id}"
        self._sessions[session_id] = user_id
        return session_id

    @classmethod
    def cookie(cls, user_id: str, origin: str | None = None) -> dict[str, str]:
        """仅带 session cookie 的请求头（显式省略 CSRF；默认无 Origin，
        用于来源/CSRF 缺失三态场景；``origin`` 可显式传入）。"""
        return {"Cookie": f"{cls.SESSION_COOKIE_NAME}=sid-{user_id}",
                **({"Origin": origin} if origin else {})}

    @classmethod
    def headers(
        cls,
        user_id: str,
        csrf: str | None = CSRF_TOKEN,
        origin: str | None = TRUSTED_ORIGIN,
    ) -> dict[str, str]:
        """已登录浏览器请求头：session cookie +（默认）CSRF token +（默认）
        受信任 Origin（真实浏览器对 unsafe 请求总会携带 Origin）。"""
        result = cls.cookie(user_id)
        if csrf is not None:
            result["X-CSRFToken"] = csrf
        if origin is not None:
            result["Origin"] = origin
        return result

    # ── IdentityProvider 协议实现 ──────────────────────────────────────

    async def resolve(self, request) -> ActorIdentity:
        # ① 所有请求先判定 session（provider 第 1 段 GET 调用语义）：
        #    缺失/无效 → UNAUTHENTICATED，不再进行任何 CSRF/来源校验。
        jar = SimpleCookie()
        try:
            jar.load(request.headers.get("cookie", ""))
        except CookieError:
            pass
        session_id = (
            jar[self.SESSION_COOKIE_NAME].value
            if self.SESSION_COOKIE_NAME in jar
            else None
        )
        user_id = self._sessions.get(session_id)
        if user_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.UNAUTHENTICATED,
                message="未认证或会话已失效",
            )
        if request.method in SAFE_METHODS:
            return ActorIdentity(user_id=user_id)
        # ② session 有效且 unsafe → 来源门（镜像 Django verify：Origin 非法
        #    → 403；Origin 缺失时 Referer 须 https + 受信任 host，缺失或
        #    不合法 → 403）。
        origin = request.headers.get("origin")
        if origin is not None:
            if origin not in (self.SAME_ORIGIN, self.TRUSTED_ORIGIN):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.CSRF_FAILURE,
                    message="CSRF 校验失败",
                )
        else:
            referer = urlsplit(request.headers.get("referer") or "")
            if referer.scheme != "https" or (
                referer.netloc not in self.TRUSTED_REFERER_HOSTS
            ):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.CSRF_FAILURE,
                    message="CSRF 校验失败",
                )
        # ③ CSRF token（镜像 CsrfViewMiddleware token 校验）。
        if request.headers.get("x-csrftoken") != self._valid_csrf:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CSRF_FAILURE,
                message="CSRF 校验失败",
            )
        return ActorIdentity(user_id=user_id)
