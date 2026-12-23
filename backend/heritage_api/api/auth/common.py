# -*- coding: utf-8 -*-
"""认证域共享辅助：限流响应、来源校验、密码强度、登录锁定检查。"""
import re
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.response import Response

from ...redis_utils import redis_client


def _rate_limit_response(rate_limit_status):
    """统一速率限制响应：Redis 不可用返回 503，超限返回 429（均 fail-closed）。"""
    if rate_limit_status.get('unavailable'):
        return Response(
            {'message': '服务暂时不可用，请稍后再试'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return Response(
        {'message': '请求过于频繁，请稍后再试'},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


def _normalized_origin(value):
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = urlparse(value.strip())
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    return f'{parsed.scheme.lower()}://{parsed.netloc.lower()}'


def _trusted_frontend_origin(request):
    """仅接受配置的前端/可信来源或当前同源，防重置链接被请求头投毒。"""
    allowed = set()
    for candidate in [getattr(settings, 'FRONTEND_URL', None),
                      *(getattr(settings, 'CSRF_TRUSTED_ORIGINS', []) or [])]:
        origin = _normalized_origin(candidate)
        if origin:
            allowed.add(origin)
    try:
        same_origin = _normalized_origin(request.build_absolute_uri('/'))
    except Exception:
        same_origin = None
    if same_origin:
        allowed.add(same_origin)
    for header in ('HTTP_ORIGIN', 'HTTP_REFERER'):
        candidate = _normalized_origin(request.META.get(header))
        if candidate and candidate in allowed:
            return candidate
    return (_normalized_origin(getattr(settings, 'FRONTEND_URL', None))
            or 'http://localhost')


def validate_password_strength(password):
    """验证密码强度"""
    if len(password) < 8:
        raise ValidationError("密码长度至少8位")

    if len(password) > 128:
        raise ValidationError("密码长度不能超过128位")

    if not re.search(r'[A-Z]', password):
        raise ValidationError("密码必须包含至少一个大写字母")

    if not re.search(r'[a-z]', password):
        raise ValidationError("密码必须包含至少一个小写字母")

    if not re.search(r'\d', password):
        raise ValidationError("密码必须包含至少一个数字")

    if not re.search(r'[!@#$%^&*(),.?":{}|<>]', password):
        raise ValidationError("密码必须包含至少一个特殊字符")

    # 检查是否包含空格
    if ' ' in password:
        raise ValidationError("密码不能包含空格")


def check_login_attempts(username, ip_address):
    """检查登录尝试次数"""
    # 检查是否被锁定
    lock_status = redis_client.is_login_locked(username, ip_address)
    if lock_status['locked']:
        return False, f'登录失败次数过多，请{lock_status["remaining_minutes"]}分钟后再试'

    return True, None
