# -*- coding: utf-8 -*-
"""收藏读取的请求域桥接（B07-C10，自 api_v1/planning.py 拆出）。

职责与边界：
- ``UserFavoritesProvider`` / ``HeritagePreferenceProvider``：显式收藏
  读取/收窄协议。实现方（生产 = :class:`DjangoFavoritesProvider`）从
  **已认证 session 的 Django 端**获取当前用户收藏，不接受任何客户端
  自报 ``user_id`` 或收藏列表；canonical 侧不 import Django ORM；
- ``DjangoFavoritesProvider``：镜像 ``DjangoSessionIdentityProvider`` 的
  转发与失败映射——仅转发 ``FORWARDABLE_HEADERS`` 四头白名单；401 →
  ``UNAUTHENTICATED``、403 → ``CSRF_FAILURE``、连接失败/超时/意外状态/
  畸形响应 → ``AUTH_PROVIDER_UNAVAILABLE``（fail-closed：不建、不改
  带伪造偏好的草稿）；响应仅接受 allow-list 字段；
- ``load_user_favorites``：服务端把 bridge 响应中的 ``user_id`` 与
  identity provider 判定的 actor 做交叉断言（不一致即 fail-closed）；

与 ``auth.py`` 同族（请求域桥接：转发浏览器凭据到 Django），因此留在传输
层包内；上下文装配器部分见 ``Agent.context.planning_aware``。

无全局状态；所有资源显式注入。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

import httpx
from fastapi import Request

from Agent.core.contracts import ErrorCode, HarnessRuntimeError
from Agent.domain.planning_draft.planning import UserFavoriteEntry

__all__ = [
    "UserFavoritesProvider",
    "UserFavoritesSnapshot",
    "HeritagePreferenceProvider",
    "DjangoFavoritesProvider",
    "load_user_favorites",
]

_FAVORITES_UNAVAILABLE_MESSAGE = "收藏读取失败，请稍后重试"


@dataclass(frozen=True)
class UserFavoritesSnapshot:
    """一次收藏读取的结果（bridge user_id + allow-list 投影）。

    ``user_id`` 是 Django 端响应声明的当前用户（供 canonical 与 identity
    provider 判定的 actor 做交叉断言）；断言在 :func:`load_user_favorites`
    完成。
    """

    user_id: str | None
    entries: tuple[UserFavoriteEntry, ...]


@runtime_checkable
class UserFavoritesProvider(Protocol):
    """当前用户收藏读取协议（身份由 Django session 决定，不收 user_id）。"""

    async def get_user_favorites(self, request: Request) -> UserFavoritesSnapshot: ...


@runtime_checkable
class HeritagePreferenceProvider(Protocol):
    """上游收藏行 → 规划偏好 allow-list 投影的收窄协议。

    canonical 不复用 Django 序列化器（其返回完整 user + heritage 对象，
    含邮箱等账户字段）；本协议是唯一允许进入规划域的数据收窄点。
    """

    def as_preference_entry(self, raw: Mapping[str, Any]) -> UserFavoriteEntry: ...


class DjangoFavoritesProvider:
    """生产收藏提供方：经 Django 内部 allow-list endpoint 读取收藏。

    Django 端点（``/api/agent-auth/favorites/``，backend ``agent_auth.py``）
    从已认证 session 取当前用户，仅返回 allow-list 字段（``user_id`` +
    ``favorites``：稳定 heritage ID、名称、类别、地域、缩略图引用、
    可公开状态）。本类不缓存、不落库、不持有全局连接。

    响应映射（镜像 verify provider）：200 且结构合法 → allow-list 投影；
    401 → ``UNAUTHENTICATED``；403 → ``CSRF_FAILURE``；连接失败/超时/
    意外状态/结构非法 → ``AUTH_PROVIDER_UNAVAILABLE``（retryable，
    fail-closed）。不记录、不返回 Cookie/CSRF/来源值与上游响应原文。
    """

    def __init__(
        self,
        favorites_url: str,
        client: httpx.AsyncClient,
        timeout_seconds: float = 5.0,
    ) -> None:
        if not favorites_url.startswith("http"):
            raise ValueError("favorites_url 必须是 http(s) URL")
        self._favorites_url = favorites_url
        self._client = client
        self._timeout = timeout_seconds

    def _forwardable_headers(self, request: Request) -> dict[str, str]:
        """按白名单提取转发头（存在才转发；其余一律丢弃）。"""
        headers: dict[str, str] = {}
        for name in ("cookie", "x-csrftoken", "origin", "referer"):
            value = request.headers.get(name)
            if value:
                headers[name] = value
        return headers

    def as_preference_entry(self, raw: Mapping[str, Any]) -> UserFavoriteEntry:
        """allow-list 收窄：仅接受白名单字段；类型不符 → 不可用。"""
        if not isinstance(raw, Mapping):
            raise _unavailable()
        try:
            return UserFavoriteEntry(
                heritage_id=str(raw["heritage_id"]),
                name=raw["name"],
                category=raw.get("category", ""),
                region=raw.get("region", ""),
                image_ref=raw.get("image"),
                is_public=bool(raw.get("is_public", False)),
            )
        except (KeyError, TypeError, ValueError, HarnessRuntimeError):
            # UserFavoriteEntry 构造期校验失败（ID/名称不合法，抛
            # HarnessRuntimeError）同样按上游不可用处理：绝不把畸形数据
            # 静默转成"空名称"条目，也不让上游畸形以 422 伪装成请求错误。
            raise _unavailable() from None

    async def get_user_favorites(
        self, request: Request
    ) -> UserFavoritesSnapshot:
        try:
            response = await self._client.request(
                "GET", self._favorites_url,
                headers=self._forwardable_headers(request),
                timeout=self._timeout,
            )
        except httpx.HTTPError:
            raise _unavailable() from None
        if response.status_code == 401:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.UNAUTHENTICATED, message="未认证或会话已失效",
            )
        if response.status_code == 403:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CSRF_FAILURE, message="CSRF 校验失败",
            )
        if response.status_code != 200:
            raise _unavailable()
        try:
            payload = response.json()
            user_id = payload["user_id"]
            rows = payload["favorites"]
        except (ValueError, KeyError, TypeError):
            raise _unavailable() from None
        if not isinstance(user_id, (str, int)) or isinstance(user_id, bool):
            raise _unavailable()
        if not isinstance(rows, list):
            raise _unavailable()
        entries = tuple(self.as_preference_entry(row) for row in rows)
        return UserFavoritesSnapshot(user_id=str(user_id), entries=entries)


def _unavailable() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.AUTH_PROVIDER_UNAVAILABLE,
        message=_FAVORITES_UNAVAILABLE_MESSAGE,
        retryable=True,
    )


def load_user_favorites(
    snapshot: UserFavoritesSnapshot, expected_user_id: str,
) -> tuple[UserFavoriteEntry, ...]:
    """bridge ``user_id`` 与已认证 actor 的交叉断言（fail-closed）。

    不一致或缺失时按上游不可用处理（不泄露"存在但非本人"等差异细节）；
    空收藏为正常结果（返回空元组，不视为错误）。
    """
    if snapshot.user_id is None or str(snapshot.user_id) != str(expected_user_id):
        raise _unavailable()
    return snapshot.entries
