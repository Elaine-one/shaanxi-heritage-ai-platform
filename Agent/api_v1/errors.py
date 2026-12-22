# -*- coding: utf-8 -*-
"""统一错误映射：``HarnessError`` / ``ErrorCode`` / ``http_status_for`` 为唯一来源。

不新建 API 私有错误码；不泄露 stack trace / 内部对象 / 文件路径 / 密钥 /
raw recovery state / 原始 provider 异常。FastAPI ``RequestValidationError``
（query/path）与 pydantic ``ValidationError``（body）统一映射为 canonical
422 错误形状；422 details 只保留 ``loc/msg/type``，不回显请求原文
（``input``/``ctx``）。

422 通道收窄：只有已知请求校验来源的 ``ValueError``（validate_id、cursor
解码等）映射 422；仓储存量数据反序列化错误（``StorageDataError``）专属
映射 500 ``TOOL_ERROR`` 固定安全文案，不伪装成请求校验错误。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from Agent.core.contracts import HarnessError, http_status_for
from Agent.infrastructure.persistence.planning_store import StorageDataError
from Agent.runtime import HarnessRuntimeError

__all__ = [
    "error_response_from_runtime",
    "register_error_handlers",
    "OPENAPI_ERROR_RESPONSES",
]


def _error_example(code: str, message: str, **extra) -> dict:
    """统一错误 payload 示例（形状与 HarnessError.model_dump 一致）。"""
    example = {
        "code": code, "message": message, "retryable": False,
        "details": None, "run_id": None, "correlation_id": None,
    }
    example.update(extra)
    return example


def _error_content(code: str, message: str, **extra) -> dict:
    return {"application/json": {"examples": {"canonical_error": {
        "value": _error_example(code, message, **extra),
    }}}}


# OpenAPI 统一错误响应文档：状态码集合与
# ``core.contracts.http_status_for`` 映射值集合完全一致（401/403/404/409/
# 410/422/500/502/503），由契约测试锁定。响应体形状唯一来源仍是本模块的
# handlers；此处只做文档声明，不构成第二套错误定义。
OPENAPI_ERROR_RESPONSES: dict[int, dict] = {
    401: {"description": "未认证（UNAUTHENTICATED）：session 缺失或无效，"
          "不泄露资源存在性",
          "content": _error_content(
              "UNAUTHENTICATED", "未认证或会话已失效")},
    403: {"description": "CSRF 校验失败（CSRF_FAILURE）或资源禁止访问"
          "（THREAD_FORBIDDEN）",
          "content": _error_content(
              "CSRF_FAILURE", "CSRF 校验失败")},
    404: {"description": "资源不存在（THREAD_NOT_FOUND / RUN_NOT_FOUND / "
          "PLAN_REVISION_NOT_FOUND / INTERACTION_NOT_FOUND）",
          "content": _error_content(
              "THREAD_NOT_FOUND", "对话不存在")},
    409: {"description": "状态冲突（THREAD_BUSY / RUN_CANCELLED / "
          "RUN_ALREADY_FINISHED / RUN_LIMIT_EXCEEDED / INVALID_RESUME / "
          "PLAN_REVISION_CONFLICT）",
          "content": _error_content(
              "THREAD_BUSY", "对话正被另一个运行占用",
              details={"active_run_id": "…"},
              retryable=True)},
    410: {"description": "交互已过期（INTERACTION_EXPIRED）",
          "content": _error_content(
              "INTERACTION_EXPIRED", "交互已过期")},
    422: {"description": "请求校验失败（VALIDATION_ERROR）：query/path/body "
          "校验统一形状；details.errors 只含 loc/msg/type，不回显请求原文",
          "content": _error_content(
              "VALIDATION_ERROR", "请求校验失败",
              details={"errors": [{"loc": ["query", "limit"],
                                   "msg": "输入应为小于或等于 100 的整数",
                                   "type": "less_than_equal"}]})},
    429: {"description": "知识问答限流（KNOWLEDGE_RATE_LIMITED；retryable）",
          "content": _error_content(
              "KNOWLEDGE_RATE_LIMITED", "非遗问答请求较多，请稍后再试。",
              retryable=True)},
    500: {"description": "服务器内部错误（TOOL_ERROR / CHECKPOINT_FAILURE；"
          "不泄露内部异常详情）",
          "content": _error_content(
              "TOOL_ERROR", "服务器内部错误", retryable=True)},
    502: {"description": "模型服务拒绝或返回不可解析结果"
          "（MODEL_PROVIDER_REJECTED；不可重试，不泄露模型名/URL/响应正文）",
          "content": _error_content(
              "MODEL_PROVIDER_REJECTED", "模型服务拒绝了本次请求")},
    503: {"description": "依赖不可用（AUTH_PROVIDER_UNAVAILABLE / "
          "MODEL_PROVIDER_UNAVAILABLE / KNOWLEDGE_DEGRADED；retryable）",
          "content": _error_content(
              "AUTH_PROVIDER_UNAVAILABLE", "身份验证服务暂不可用，请稍后重试",
              retryable=True)},
}


def _safe_error_items(errors: list[Any]) -> list[dict[str, Any]]:
    """提炼校验错误的安全字段（loc/msg/type），剔除 input/ctx/url 回显。

    自定义 field validator 抛出的 ``value_error`` 其 msg 是异常原文（可
    内嵌原始输入，如 validate_id 的"收到: {value!r}"），一律替换为固定
    文案；pydantic 内建校验的 msg 是固定模板（不含 input 值），原样保留。
    """
    items: list[dict[str, Any]] = []
    for err in errors:
        if not isinstance(err, dict):
            # 非 dict 错误对象（pydantic v2 实际不产生）：str() 可能内嵌
            # 任意原文，同样按固定文案处理。
            items.append({"msg": "输入不合法"})
            continue
        err_type = str(err.get("type", ""))
        msg = str(err.get("msg", ""))
        if err_type == "value_error" or err_type.startswith("value_error."):
            msg = "输入不合法"
        items.append({
            "loc": list(err.get("loc", ())),
            "msg": msg,
            "type": err_type,
        })
    return items


def _validation_payload(errors: list[Any]) -> dict:
    return HarnessError(
        code="VALIDATION_ERROR",
        message="请求校验失败",
        details={"errors": _safe_error_items(errors)},
    ).model_dump(mode="json")


def error_response_from_runtime(error: HarnessRuntimeError) -> tuple[int, dict]:
    """把 runtime/domain 异常归一化为安全 HarnessError payload。"""
    status = http_status_for(error.error.code)
    body = HarnessError(
        code=error.error.code,
        message=error.error.message,
        retryable=error.error.retryable,
        details=error.error.details,
        run_id=error.error.run_id,
        correlation_id=error.error.correlation_id,
    ).model_dump(mode="json")
    return status, body


def register_error_handlers(app) -> None:
    """为 canonical app 注册统一异常处理（不散落手写 HTTP status）。

    422 通道只承载**已知请求校验**的 ``ValueError``（validate_id、cursor
    解码等输入校验）；仓储存量数据反序列化错误走 ``StorageDataError``
    专属通道 → 500 固定安全文案，不伪装成请求校验错误。
    """

    @app.exception_handler(HarnessRuntimeError)
    async def _harness_error_handler(request: Request, exc: HarnessRuntimeError):
        status, body = error_response_from_runtime(exc)
        return JSONResponse(status_code=status, content=body)

    @app.exception_handler(StorageDataError)
    async def _storage_data_error_handler(request: Request, exc: StorageDataError):
        # 仓储存量数据反序列化失败（坏行/旧词表残留）是服务器内部数据
        # 错误：恒 500 固定安全文案，忽略异常携带的 message/details，
        # 不向客户端回显任何坏行内容（诊断细节只入服务端日志）。
        _ = exc
        return JSONResponse(
            status_code=500,
            content=HarnessError(
                code="TOOL_ERROR",
                message="服务器内部错误",
                retryable=True,
            ).model_dump(mode="json"),
        )

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error_handler(
        request: Request, exc: RequestValidationError,
    ):
        # Query/path 校验（如 list_threads 的 limit/cursor、transcript 的
        # after/limit）与 body 校验同一 canonical 422 形状。
        return JSONResponse(
            status_code=422,
            content=_validation_payload(exc.errors()),
        )

    @app.exception_handler(ValidationError)
    async def _validation_error_handler(request: Request, exc: ValidationError):
        return JSONResponse(
            status_code=422,
            content=_validation_payload(exc.errors()),
        )

    @app.exception_handler(ValueError)
    async def _value_error_handler(request: Request, exc: ValueError):
        # 收窄后的请求校验通道：只有**已知请求校验**来源的 ValueError
        # 走到这里（validate_id 的 canonical ID 校验、thread/report/event
        # cursor 解码等输入校验），统一 VALIDATION_ERROR 422。message 必须
        # 是固定文案：异常文本可能含原始 path/query/cursor/非法 ID 原文
        # （如 validate_id 与 cursor 校验的失败原因），一律不回显。
        # 仓储存量数据反序列化错误不得进入本通道——它们在仓储层已包装为
        # StorageDataError（→ 500 固定文案），见 _storage_data_error_handler。
        return JSONResponse(
            status_code=422,
            content=HarnessError(
                code="VALIDATION_ERROR",
                message="请求校验失败",
            ).model_dump(mode="json"),
        )

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(request: Request, exc: Exception):  # noqa: BLE001
        # 兜底：不泄露内部异常详情
        return JSONResponse(
            status_code=500,
            content=HarnessError(
                code="TOOL_ERROR",
                message="服务器内部错误",
                retryable=True,
            ).model_dump(mode="json"),
        )
