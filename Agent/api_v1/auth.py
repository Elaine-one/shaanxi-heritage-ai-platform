# -*- coding: utf-8 -*-
"""Canonical API 身份验证能力。

认证边界：

- 身份只通过显式依赖注入的 ``IdentityProvider`` 获取（``CanonicalDeps``）；
  不得通过全局可变变量、ContextVar、请求 body、query 或 ``X-Actor-User-Id``
  header 获取身份；
- 复用现有 Django 登录态：浏览器携带 Django ``sessionid`` Cookie；未带或无效
  sessionid 统一 ``UNAUTHENTICATED``（401），不得泄露资源存在性；
- 认证顺序（对 unsafe 请求，session 判定先于 CSRF）：
  1. 所有请求先经 Django safe identity verification 验证 session（GET 调用）；
  2. session 缺失/无效 → ``UNAUTHENTICATED``，不再进行任何 CSRF 校验；
  3. session 有效且方法为 GET/HEAD/OPTIONS → 认证完成；
  4. session 有效且方法为 unsafe → 再执行 Django 真实 CSRF verification
     （POST 调用，``CsrfViewMiddleware`` 在 view 前完成校验）；
  5. CSRF 失败 → ``CSRF_FAILURE``（403）；
  6. Django 验证服务超时、连接失败、畸形响应、意外状态 →
     ``AUTH_PROVIDER_UNAVAILABLE``（503，retryable）；
  7. 无论成功或失败，``X-Actor-User-Id`` 都不作为身份来源（由
     ``require_actor`` 在 resolve 之前统一拒绝）；
- 转发白名单：向 Django 只转发 ``Cookie``、``X-CSRFToken``（浏览器凭据）与
  ``Origin``、``Referer``（CSRF 来源证据）四个头；绝不转发
  ``X-Actor-User-Id``、``Authorization``、``Host`` 或任何其他客户端可自行
  声明的身份/"内部可信" header；不记录 Cookie/CSRF/来源值。

测试可注入显式 fake/identity provider（不得留下 header 后门）；Django 侧
真实 Session/CSRF/Origin 行为由 backend Django 测试验证，本 provider 的
转发与映射行为由 ``Agent/tests/api/test_django_identity_provider.py`` 以
MockTransport 验证（不连接真实 Django/Redis/数据库）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx
from fastapi import Request

from Agent.core.contracts import ErrorCode
from Agent.core.contracts import HarnessRuntimeError

__all__ = ["SAFE_METHODS", "FORWARDABLE_HEADERS", "ActorIdentity",
           "IdentityProvider", "DjangoSessionIdentityProvider"]


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
"""RFC 7231 safe/幂等读方法：仅需 session 身份判定，不要求 CSRF。"""

FORWARDABLE_HEADERS = ("cookie", "x-csrftoken", "origin", "referer")
"""Agent→Django 转发白名单：浏览器凭据 + CSRF 来源证据。

``Cookie``/``X-CSRFToken`` 供 session 与 CSRF token 校验；``Origin``/
``Referer`` 供 Django CSRF 来源校验（``CsrfViewMiddleware`` 对带 Origin 的
unsafe 请求无论 hop 是否 secure 都执行 trusted-origin 校验）。白名单之外
一律不转发——尤其 ``X-Actor-User-Id``、``Authorization``、``Host`` 与任何
自声明身份/"内部可信" header。
"""

_UNAUTHENTICATED_MESSAGE = "未认证或会话已失效"
_CSRF_FAILURE_MESSAGE = "CSRF 校验失败"
_PROVIDER_UNAVAILABLE_MESSAGE = "身份验证服务暂不可用，请稍后重试"


@dataclass(frozen=True)
class ActorIdentity:
    """已认证 actor 的最小身份（canonical user_id）。

    ``display_name`` 是请求时快照的用户名（Django 验证响应附带，可缺省），
    仅用于报告归档键等审计可读场景；身份判定仍只以 ``user_id`` 为准，
    缺省/异常一律回退空串并按 user_id 兜底，不参与任何鉴权语义。
    """

    user_id: str
    display_name: str = ""


def _unavailable() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
        message=_PROVIDER_UNAVAILABLE_MESSAGE,
        retryable=True,
    )


def _forwardable_headers(request: Request) -> dict[str, str]:
    """按白名单提取转发头（存在才转发；其余一律丢弃）。"""
    headers: dict[str, str] = {}
    for name in FORWARDABLE_HEADERS:
        value = request.headers.get(name)
        if value:
            headers[name] = value
    return headers


@runtime_checkable
class IdentityProvider(Protocol):
    """canonical API 的身份验证能力协议（显式 DI，可替换）。

    实现契约（认证顺序）：
    - 所有请求先验证 session：session 缺失/无效 → 抛 ``UNAUTHENTICATED``
      （缺失与无效不得区分），**不再进行任何 CSRF 校验**；
    - session 有效且 ``request.method`` 为 safe 方法 → 返回身份；
    - session 有效且方法为 unsafe → 必须再经 Django 真实 CSRF 规则验证
      （含 Origin/Referer 来源校验），失败 → 抛 ``CSRF_FAILURE``；
    - 身份验证上游不可达/超时/畸形响应 → 抛 ``AUTH_PROVIDER_UNAVAILABLE``；
    - 绝不读取 ``X-Actor-User-Id`` 或任何客户端可自行声明的身份 header。
    """

    async def resolve(self, request: Request) -> ActorIdentity: ...


class DjangoSessionIdentityProvider:
    """生产身份提供方：经 Django 内部验证 endpoint 判定 Session + CSRF。

    对 Django endpoint（``/api/agent-auth/verify/``，backend
    ``agent_auth.py``）的调用分两段：

    - 第 1 段（所有请求）：以 **GET** 调用，由 SessionMiddleware +
      AuthenticationMiddleware 判定 session，仅返回 ``{"user_id": ...}``；
      401 → 未认证，直接终止，不再进行 CSRF 校验；
    - 第 2 段（仅 session 有效且方法 unsafe）：以 **POST** 调用，
      ``CsrfViewMiddleware`` 在 view 前执行真实 CSRF 校验：``Origin`` 头
      存在时无论内部 hop 是否 secure 都执行 trusted-origin 校验，token
      校验随后；``Origin``/``Referer`` 均缺失时由 verify view 补齐 secure
      同语义的来源存在性门控（403）。本层不做任何本地 token/来源匹配。

    响应映射：200 → ``ActorIdentity``；401 → ``UNAUTHENTICATED``；
    CSRF 验证段（POST）403 → ``CSRF_FAILURE``；session 判定段（GET）403
    属意外状态（该段不做 CSRF）→ ``AUTH_PROVIDER_UNAVAILABLE``；
    连接失败/超时/其他状态/畸形响应 → ``AUTH_PROVIDER_UNAVAILABLE``
    （retryable）。
    """

    def __init__(
        self,
        verify_url: str,
        client: httpx.AsyncClient,
        timeout_seconds: float = 5.0,
    ) -> None:
        """``client`` 必须显式注入（生产组合根负责创建与关闭；测试注入
        MockTransport），本类不持有全局连接。"""
        if not verify_url.startswith("http"):
            raise ValueError("verify_url 必须是 http(s) URL")
        self._verify_url = verify_url
        self._client = client
        self._timeout = timeout_seconds

    async def resolve(self, request: Request) -> ActorIdentity:
        headers = _forwardable_headers(request)
        # 第 1 段：所有请求先经 Django 判定 session（safe identity
        # verification）。session 缺失/无效在 _verify 内抛 UNAUTHENTICATED
        # 终止，不再进行任何 CSRF 校验。该段为 GET 调用，Django 端点不做
        # CSRF/来源校验，403 属意外状态（→ 503），而非 CSRF 失败。
        identity = await self._verify("GET", headers, csrf_phase=False)
        if request.method in SAFE_METHODS:
            return identity
        # 第 2 段：session 有效且方法 unsafe → Django 真实 CSRF 校验
        # （Origin/Referer 与 token 均由 Django CSRF 机制判定），
        # 403 = CSRF 失败。
        return await self._verify("POST", headers, csrf_phase=True)

    async def _verify(
        self, method: str, headers: dict[str, str], *, csrf_phase: bool,
    ) -> ActorIdentity:
        """一次 Django 验证调用 + 响应映射。

        ``csrf_phase`` 区分两段语义：session 判定段（GET）出现 403 属
        意外状态 → ``AUTH_PROVIDER_UNAVAILABLE``；CSRF 验证段（POST）
        的 403 → ``CSRF_FAILURE``。
        """
        try:
            response = await self._client.request(
                method, self._verify_url, headers=headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError:
            raise _unavailable() from None
        if response.status_code == 200:
            try:
                payload = response.json()
                user_id = payload["user_id"]
            except (ValueError, KeyError, TypeError):
                raise _unavailable() from None
            if not isinstance(user_id, (str, int)) or isinstance(user_id, bool):
                raise _unavailable()
            # 用户名是可选附加信息（旧验证端点不返回）：缺省/畸形回退空串，
            # 不影响身份判定（display_name 不参与鉴权）。
            raw_name = payload.get("username")
            display_name = raw_name.strip() if isinstance(raw_name, str) else ""
            return ActorIdentity(user_id=str(user_id), display_name=display_name)
        if response.status_code == 401:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.UNAUTHENTICATED,
                message=_UNAUTHENTICATED_MESSAGE,
            )
        if response.status_code == 403:
            if csrf_phase:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.CSRF_FAILURE,
                    message=_CSRF_FAILURE_MESSAGE,
                )
            raise _unavailable()
        raise _unavailable()
