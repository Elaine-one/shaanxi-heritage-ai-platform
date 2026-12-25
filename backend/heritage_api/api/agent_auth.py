# -*- coding: utf-8 -*-
"""Agent → Django 内部 Session/CSRF 身份验证 endpoint。

canonical API（Agent 进程）对本 endpoint 的调用分两段（见 Agent ``auth.py``）：

- 第 1 段（所有请求）：Agent 以 **GET** 调用，仅由 SessionMiddleware +
  AuthenticationMiddleware 判定 Django session 身份；未认证 → 401；
- 第 2 段（仅 session 有效且方法 unsafe）：Agent 以 **POST** 调用，
  ``CsrfViewMiddleware``（本项目 MIDDLEWARE 默认启用）在进入本 view 之前
  执行真实 CSRF 校验：
  * ``Origin`` 头存在时——**无论内部 hop 是否 secure**——中间件都执行
    trusted-origin 校验（请求自身 origin 精确匹配，或 ``CSRF_TRUSTED_ORIGINS``
    精确/子域匹配），失败直接 403，不会到达本 view；
  * token 校验（csrftoken cookie vs ``X-CSRFToken`` header）失败直接 403，
    不会到达本 view；
  * ``Origin`` 缺失时：中间件仅对 secure 请求回退校验 ``Referer``；内部
    http hop 下中间件不执行该分支。为使来源检查不被内部 hop 绕过，本 view
    在 ``Origin`` 缺失时**直接复用 ``CsrfViewMiddleware`` 自身的
    ``_check_referer`` 校验**（与生产 secure hop 下中间件行为同规则同序：
    Referer 必须为 https 且 host 命中 trusted origins / cookie domain /
    请求 host），缺失或不合法 → 403。即：内部 http hop 的来源语义与
    secure hop 完全一致，不保留"非 secure hop 不校验 Referer"的缺口。

响应只包含最小 actor identity（``user_id``）与可选的自身 ``username``
（供 Agent 侧审计归档键的可读用户名段；不参与身份判定）；绝不返回密码、
session 内容、CSRF secret 或调试信息。安全边界说明：

- Agent 只转发 ``Cookie``/``X-CSRFToken``/``Origin``/``Referer`` 四个头
  （转发白名单，见 Agent ``auth.py``），不转发任何其他头；本项目不存在
  "内部可信" header，外部无法伪造内部身份；
- 即使外部调用者直接访问本 endpoint，得到的也只是"自己的" user_id 与
  username（信息量等价既有 ``/profile/me/``），无越权面；
- 本视图不做 ``@csrf_exempt``：POST 的 CSRF token 与 Origin 校验由中间件
  真实执行；本 view 不做任何"检查 header 是否存在"式的伪造 CSRF 替代，
  也不自造字符串匹配——``Origin`` 缺失时的 Referer 校验直接调用 Django
  ``CsrfViewMiddleware`` 自身的 ``_check_referer``（项目锁定 Django 4.2.x，
  私有方法与安装版本绑定，升级 Django 时须复核）。
"""

import logging

from django.http import JsonResponse
from django.middleware.csrf import CsrfViewMiddleware, RejectRequest

logger = logging.getLogger(__name__)

_CSRF_MIDDLEWARE = CsrfViewMiddleware(get_response=lambda request: None)
"""仅用于复用 ``CsrfViewMiddleware`` 的 Referer 回退校验规则；不参与
请求/响应处理链。trusted origins 等 cached_property 与 Django 自身
middleware 单例同样在进程内固化，语义一致。"""


def _browser_origin_verified(request) -> bool:
    """``Origin`` 缺失时按中间件 secure 分支规则校验 ``Referer``。

    ``Origin`` 存在的情形无需在此判定——``CsrfViewMiddleware`` 对携带
    Origin 的 unsafe 请求无论 hop 是否 secure 都已在 process_view 阶段
    执行 trusted-origin 校验，不合法根本不会到达本 view。
    """
    if request.headers.get("Origin"):
        return True
    try:
        _CSRF_MIDDLEWARE._check_referer(request)  # noqa: SLF001 — 复用 Django 自身规则
    except RejectRequest:
        return False
    return True


def verify_agent_identity(request):
    """最小身份验证视图：GET/POST；CSRF token 与 Origin 由中间件真实校验。"""
    user = request.user  # SessionMiddleware + AuthenticationMiddleware 注入
    if not user.is_authenticated or not user.is_active:
        return JsonResponse({"error": "unauthenticated"}, status=401)
    if request.method == "POST" and not _browser_origin_verified(request):
        # 补齐 secure 语义（安全修正）：Origin 与 Referer 均缺失，或
        # Referer 不符合中间件 secure 分支规则（非 https / host 不受信任）
        # → 403；内部 http hop 下的来源语义与 secure hop 一致。
        return JsonResponse({"error": "csrf_failure"}, status=403)
    # username 为可选附加段（与 /profile/me 的自身信息量等价）：仅供 Agent
    # 侧报告归档键等审计可读场景使用；身份判定仍只以 user_id 为准。
    return JsonResponse({"user_id": str(user.pk),
                         "username": user.get_username()}, status=200)


# ── 收藏 allow-list bridge ────────────────────────────────────

_FAVORITE_ALLOW_LIST_FIELDS = (
    "heritage_id", "name", "category", "region", "image", "is_public",
)
"""收藏 bridge 响应的固定 allow-list 字段（canonical 契约镜像）。"""


def agent_favorites_allowlist(request):
    """当前用户收藏的 allow-list 投影（canonical 规划草稿专用；GET）。

    安全边界（镜像 verify endpoint 语义）：
    - 用户身份只来自 Django session（``request.user``）；不读取任何
      client 自报 user_id；未认证 401（不区分"未登录"与"session 过期"）；
    - 仅 GET；POST/PUT/DELETE 等一律 405（无写路径；Django
      ``CsrfViewMiddleware`` 对 unsafe 方法仍会先行校验，本 view 不做
      ``@csrf_exempt``）；
    - 响应仅含 allow-list 字段：稳定 heritage ID（``heritage-<pk>``）、
      名称、类别、地域、缩略图引用、可公开状态；**绝不返回**完整
      user/heritage 序列化行、邮箱、用户资料、经纬度、gallery 原始列表
      或 SQL/查询信息；
    - 每行必附 ``user_id``（session 用户），供 canonical 与身份验证
      结果交叉断言；
    - 收藏读取失败不伪造数据：查询异常按 503 返回固定文案（不泄露
      异常细节）。
    """
    if request.method != "GET":
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    user = request.user
    if not user.is_authenticated or not user.is_active:
        return JsonResponse({"error": "unauthenticated"}, status=401)
    from heritage_api.models import UserFavorite

    try:
        rows = (
            UserFavorite.objects.filter(user=user)
            .select_related("heritage")
            .order_by("-created_at", "pk")
        )
        favorites = [
            {
                # Heritage 表无独立"下架/草稿"状态字段（``status`` 是存续
                # 状况正文）；收藏 FK 有效即该行是前台公开展示项目——
                # is_public 如实固定为 True，未来引入下架状态时在此收窄。
                "heritage_id": f"heritage-{row.heritage.pk}",
                "name": row.heritage.name,
                "category": row.heritage.category or "",
                "region": row.heritage.region or "",
                "image": row.heritage.main_image_url or "",
                "is_public": True,
            }
            for row in rows
        ]
    except Exception:  # noqa: BLE001 — fail-closed：不泄露查询异常细节
        logger.warning("agent favorites allowlist 查询失败", exc_info=True)
        return JsonResponse({"error": "favorites_unavailable"}, status=503)
    return JsonResponse({"user_id": str(user.pk), "favorites": favorites})
