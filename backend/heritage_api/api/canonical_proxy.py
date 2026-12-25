"""同源 canonical API 开发网关。

浏览器访问 ``/api/v1/...`` 时，本模块把请求转给独立运行的 canonical
FastAPI 服务。它不是旧 ``/api/agent/`` 代理的扩展：

* 服务地址必须显式由 ``CANONICAL_AGENT_SERVICE_URL`` 配置；缺失或上游
  不可达均返回不含内部详情的 503，不会回退到旧 Agent；
* 方法白名单为 ``GET``/``POST``/``PATCH``（扩展 PATCH：规划
  草稿受控更新；仅限本条 ``/api/v1/`` 上游路径，不扩大到旧
  ``/api/agent/``，也不提供 DELETE/PUT/OPTIONS）；
* unsafe 请求在这里被 ``csrf_exempt``，原因是 canonical 服务的
  ``DjangoSessionIdentityProvider`` 会先回调 Django 的
  ``/api/agent-auth/verify/`` 并执行真实 Session/CSRF/Origin/Referer
  校验。若在本层再次拦截，将产生不符合 canonical 错误模型的 Django HTML
  403。此豁免只适用于这一条受限上游路径；
* 转发头为最小 allow-list。特别地，``X-Actor-User-Id`` 若出现会被原样
  送到 canonical，由 canonical 按契约拒绝，而不是由网关悄悄忽略；
* SSE 仅流式透传已建立的 canonical event stream，不缓冲也不伪造事件。

本模块不管理上游进程、不读取旧 Agent 配置，也不记录 Cookie、CSRF 或任何
请求正文。本模块用于同源本地开发和受控验证；生产部署由 Nginx 直接代理
``/api/v1/``。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final
from urllib.parse import urlsplit

import httpx
from django.conf import settings
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

_SERVICE_SETTING: Final = "CANONICAL_AGENT_SERVICE_URL"
#: 站点问答非流式代理读取上限：略高于 agent 侧问答任务上限（90s ceiling），
#: 低于 gunicorn worker timeout（120s），避免代理先于上游截断。
_KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS: Final = 100.0
_FORWARDABLE_REQUEST_HEADERS: Final = frozenset({
    "accept",
    "content-type",
    "cookie",
    "last-event-id",
    "origin",
    "referer",
    "x-actor-user-id",
    "x-csrftoken",
})
_FORWARDABLE_RESPONSE_HEADERS: Final = frozenset({
    "cache-control",
    "content-disposition",
    "content-security-policy",
    "content-type",
    "x-accel-buffering",
    "x-content-type-options",
    "x-frame-options",
})


def _service_url() -> str | None:
    """返回显式配置的安全 http(s) 上游地址，绝不猜测默认端口。"""
    raw = str(getattr(settings, _SERVICE_SETTING, "") or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return None
    return raw


def _safe_headers(request) -> dict[str, str]:
    """构造显式 allow-list；不转发 Host、Authorization、转发链或任意头。"""
    return {
        name: value
        for name, value in request.headers.items()
        if name.lower() in _FORWARDABLE_REQUEST_HEADERS
    }


def _unavailable_response() -> JsonResponse:
    """避免把连接地址、异常或 canonical 内部状态暴露给浏览器。

    错误结构对齐 Agent 产品契约（{code,message,retryable,details,run_id,
    correlation_id}），code 取 ErrorCode 白名单内的 MODEL_PROVIDER_UNAVAILABLE
    语义（上游不可达/未就绪），机器侧可按 retryable 统一退避。
    """
    return JsonResponse(
        {
            "code": "MODEL_PROVIDER_UNAVAILABLE",
            "message": "新版对话服务暂不可用，请稍后重试",
            "retryable": True,
            "details": None,
            "run_id": None,
            "correlation_id": None,
        },
        status=503,
    )


def _copy_response_headers(source: httpx.Response, target: HttpResponse) -> None:
    for name, value in source.headers.items():
        if name.lower() in _FORWARDABLE_RESPONSE_HEADERS:
            target[name] = value
    # HTML 报告直出：iframe 挂载依赖 XFO SAMEORIGIN。上游若
    # 已带 X-Frame-Options 则经 allow-list 原样转发（防劫持语义不放松、
    # 不降级）；仅缺失时对 text/html 显式补置 SAMEORIGIN——允许同源
    # profile 页 iframe 挂载，同时保留同站防点击劫持；其余 JSON 端点不
    # 受影响（XFrameOptionsMiddleware DENY 只补缺省头，不覆盖已存在的值）。
    content_type = source.headers.get("content-type", "")
    if (
        content_type.split(";", 1)[0].strip().lower() == "text/html"
        and "x-frame-options" not in target
    ):
        target["X-Frame-Options"] = "SAMEORIGIN"


def _is_event_stream(path: str) -> bool:
    return path.startswith("runs/") and path.endswith("/events")


def _new_http_client(*, stream: bool = False) -> httpx.Client:
    """可在测试注入 MockTransport；生产中不共享跨请求 client ownership。"""
    timeout = httpx.Timeout(60.0, read=None) if stream else httpx.Timeout(15.0)
    return httpx.Client(timeout=timeout)


def _iter_open_event_stream(
    client: httpx.Client, upstream: httpx.Response,
) -> Iterator[bytes]:
    """由 generator 关闭已打开的 stream 与其专属 client。"""
    try:
        yield from upstream.iter_bytes()
    finally:
        upstream.close()
        client.close()


@csrf_exempt
@require_http_methods(["GET", "POST", "PATCH"])
def proxy_canonical_request(request, path: str):
    """受限同源网关；下游 canonical 是认证、授权和资源 owner。

    ``PATCH`` 仅供 canonical 规划草稿等受控更新端点使用；
    unsafe 语义与 POST 相同：本层豁免，由 canonical 侧
    ``DjangoSessionIdentityProvider`` 执行真实 Session/CSRF 校验。
    不新增 DELETE/PUT/OPTIONS 等不需要的方法。
    """
    base_url = _service_url()
    if base_url is None:
        return _unavailable_response()

    # Django route 已消费外部 `/api/v1/` 前缀（`path` 仅是 `threads/…`）。
    # canonical FastAPI 自身也以 `/api/v1` 为唯一产品前缀，因此必须在上游
    # URL 明确补回，不能依赖 service URL 含 path（_service_url 已拒绝 path）。
    target_url = f"{base_url}/api/v1/{path.lstrip('/')}"
    headers = _safe_headers(request)
    content = request.body

    try:
        is_answer_stream = path == "knowledge/answer" and "text/event-stream" in request.headers.get("Accept", "")
        if _is_event_stream(path) or is_answer_stream:
            client = _new_http_client(stream=True)
            upstream_request = client.build_request(
                request.method, target_url, params=request.GET,
                content=content, headers=headers,
            )
            try:
                upstream = client.send(upstream_request, stream=True)
            except httpx.HTTPError:
                client.close()
                raise
            if not upstream.headers.get("content-type", "").startswith("text/event-stream"):
                try:
                    response = HttpResponse(
                        content=upstream.read(), status=upstream.status_code,
                    )
                    _copy_response_headers(upstream, response)
                    return response
                finally:
                    upstream.close()
                    client.close()
            response = StreamingHttpResponse(
                _iter_open_event_stream(client, upstream),
                status=upstream.status_code,
                content_type=upstream.headers.get("content-type", "text/event-stream"),
            )
            _copy_response_headers(upstream, response)
            response.setdefault("Cache-Control", "no-cache")
            response["X-Accel-Buffering"] = "no"
            return response

        with _new_http_client() as client:
            # 站点问答在一次请求内完成检索和模型调用，等待其有界执行结束；
            # 读取上限与 agent 任务上限对齐（旧 35s 会早于模型推理超时）。
            options = (
                {"timeout": httpx.Timeout(
                    15.0, read=_KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS)}
                if path == "knowledge/answer" else {}
            )
            upstream = client.request(
                request.method,
                target_url,
                params=request.GET,
                content=content,
                headers=headers,
                **options,
            )
        response = HttpResponse(content=upstream.content, status=upstream.status_code)
        _copy_response_headers(upstream, response)
        return response
    except httpx.HTTPError:
        return _unavailable_response()
