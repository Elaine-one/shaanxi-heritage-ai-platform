# -*- coding: utf-8 -*-
"""CSRF 令牌与图形验证码 API。"""
import base64

from django.utils.crypto import get_random_string
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from ...redis_utils import redis_client
from ...utils import generate_captcha, get_client_ip
from .common import _rate_limit_response


@api_view(['GET'])
@ensure_csrf_cookie
@permission_classes([AllowAny])
def get_csrf_token(request):
    """
    获取CSRF令牌
    """
    from django.middleware.csrf import get_token
    # 强制生成并设置CSRF token
    csrf_token = get_token(request)
    return Response({
        'csrfToken': csrf_token,
        'message': 'CSRF cookie set'
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def generate_captcha_view(request):
    """
    生成图形验证码
    """
    # 检查验证码生成速率限制 (20次/分钟)；本地调试开关可临时跳过
    from django.conf import settings
    ip_address = get_client_ip(request) or 'unknown'
    if not getattr(settings, 'DISABLE_LOGIN_RATE_LIMIT', False):
        rate_limit_status = redis_client.check_rate_limit('captcha', ip_address, 20, 60)
        if not rate_limit_status['allowed']:
            return _rate_limit_response(rate_limit_status)
    # 生成验证码图片和验证码文本
    captcha_text, buffer = generate_captcha()

    if captcha_text is None or buffer is None:
        return Response({'message': '生成验证码失败'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # 将验证码存储到Redis，有效期5分钟
    captcha_key = get_random_string(32)
    # 验证码文本必须落 Redis；写入失败时不得返回一个无法校验的“成功”验证码。
    if not redis_client.set_captcha(captcha_key, captcha_text):
        return Response(
            {'message': '验证码服务暂不可用，请稍后重试'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    # 将图片转换为base64格式
    img_str = base64.b64encode(buffer.getvalue()).decode()

    return Response({
        'captcha_key': captcha_key,
        'captcha_image': img_str,
        'message': '验证码生成成功'
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def verify_captcha(request):
    """
    验证图形验证码
    """
    captcha_key = request.data.get('captcha_key')
    user_input = request.data.get('captcha_value')

    if not captcha_key or not user_input:
        return Response({
            'message': '验证码参数不完整',
            'valid': False
        }, status=status.HTTP_400_BAD_REQUEST)

    # 获取正确的验证码
    correct_captcha = redis_client.get_captcha(captcha_key)

    if not correct_captcha:
        return Response({
            'message': '验证码已过期或无效',
            'valid': False
        }, status=status.HTTP_400_BAD_REQUEST)

    # 验证验证码
    is_valid = user_input.lower() == correct_captcha.lower()

    # 无论验证成功与否，都删除验证码
    redis_client.delete_captcha(captcha_key)

    if is_valid:
        return Response({
            'message': '验证码验证成功',
            'valid': True
        })
    else:
        return Response({
            'message': '验证码错误',
            'valid': False
        }, status=status.HTTP_400_BAD_REQUEST)
