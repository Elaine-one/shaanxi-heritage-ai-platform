# -*- coding: utf-8 -*-
"""认证账户 API：注册/登录/登出/用户信息/安全状态。"""
import logging
import re

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from ...redis_utils import redis_client
from ...utils import get_client_ip, mask_email, mask_ip
from .common import _rate_limit_response, check_login_attempts, validate_password_strength

logger = logging.getLogger(__name__)


@api_view(['POST'])
@permission_classes([AllowAny])
def register_user(request):
    """
    注册新用户 - 邮箱注册版
    """
    # 检查注册请求速率限制 (10次/分钟)
    # 如果配置了禁用登录失败次数限制，跳过速率限制检查
    from django.conf import settings
    if not getattr(settings, 'DISABLE_LOGIN_RATE_LIMIT', False):
        ip_address = get_client_ip(request) or 'unknown'
        rate_limit_status = redis_client.check_rate_limit('register', ip_address, 10, 60)
        if not rate_limit_status['allowed']:
            return _rate_limit_response(rate_limit_status)
    email = request.data.get('email')
    password = request.data.get('password')
    captcha_key = request.data.get('captcha_key')
    captcha_value = request.data.get('captcha_value')

    # 验证数据
    if not email or not password or not captcha_key or not captcha_value:
        return Response({'message': '请提供邮箱、密码和验证码'}, status=status.HTTP_400_BAD_REQUEST)

    # 验证邮箱格式和长度
    # 更严格的邮箱格式验证，确保包含有效域名
    email_regex = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    if not re.match(email_regex, email):
        return Response({'message': '邮箱格式不正确，请输入有效的邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)

    # 更严格的长度限制
    if len(email) > 254:
        return Response({'message': '邮箱长度不能超过254位'}, status=status.HTTP_400_BAD_REQUEST)

    if len(email) < 8:
        return Response({'message': '邮箱长度不能少于8位，请输入有效的邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)

    # 检查@符号位置，确保用户名和域名都有足够长度
    at_index = email.find('@')

    # 更严格的用户名部分限制
    username_part = email[:at_index]
    domain_part = email[at_index+1:]

    # 用户名部分验证：
    # - 如果是纯数字：至少8位
    # - 如果包含字母或其他字符：至少3位
    if username_part.isdigit():
        # 纯数字用户名至少8位
        if len(username_part) < 8:
            return Response({'message': '邮箱用户名部分如果是纯数字，不能少于8位字符，请输入有效的邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)
    else:
        # 包含字母的用户名至少3位
        if len(username_part) < 3:
            return Response({'message': '邮箱用户名部分不能少于3个字符，请输入有效的邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)

    # 域名部分至少4个字符，确保包含有效的二级域名和顶级域名
    if len(domain_part) < 4:
        return Response({'message': '邮箱域名部分格式不正确，请输入有效的邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)

    # 检查域名是否包含有效后缀
    if '.' not in domain_part or len(domain_part.split('.')[-1]) < 2:
        return Response({'message': '邮箱格式不正确，请输入有效的邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)

    # 验证验证码
    correct_captcha = redis_client.get_captcha(captcha_key)
    if not correct_captcha or captcha_value.lower() != correct_captcha.lower():
        redis_client.delete_captcha(captcha_key)
        return Response({'message': '验证码错误'}, status=status.HTTP_400_BAD_REQUEST)

    # 删除已验证的验证码
    redis_client.delete_captcha(captcha_key)

    # 检查邮箱是否已存在 - 使用不区分大小写的查询
    if User.objects.filter(email__iexact=email).exists():
        return Response({'message': '邮箱已被注册'}, status=status.HTTP_400_BAD_REQUEST)

    # 验证密码强度
    try:
        validate_password_strength(password)
        validate_password(password)
    except ValidationError as e:
        return Response({'message': '；'.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    # 基于邮箱自动生成用户名
    # 使用邮箱前缀作为用户名基础，确保唯一性
    username_base = email.split('@')[0]
    username = username_base
    counter = 1

    # 确保用户名唯一
    while User.objects.filter(username__iexact=username).exists():
        username = f"{username_base}{counter}"
        counter += 1

        # 防止无限循环，设置最大尝试次数
        if counter > 100:
            return Response({'message': '无法生成唯一用户名，请稍后重试'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # 创建新用户
    try:
        user = User.objects.create_user(username=username, email=email, password=password)

        # 记录注册日志（邮箱/IP 掩码，日志可关联账户但不落完整 PII）
        client_ip = get_client_ip(request) or 'unknown'
        logger.info(f'用户注册成功: {mask_email(email)} from {mask_ip(client_ip)}', extra={
            'user_id': user.id,
            'username': username,
            'email': mask_email(email),
            'ip_address': mask_ip(client_ip)
        })

        return Response({
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'message': '注册成功'
        }, status=status.HTTP_201_CREATED)
    except Exception:
        logger.exception("用户注册失败", extra={
            'email': mask_email(email),
            'ip_address': mask_ip(get_client_ip(request) or 'unknown')
        })
        return Response({'message': '注册失败，请稍后重试'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([AllowAny])
def login_user(request):
    """
    用户登录 - 使用邮箱登录
    """
    # 检查登录请求速率限制 (10次/分钟)
    # 如果配置了禁用登录失败次数限制，跳过速率限制检查
    from django.conf import settings
    if not getattr(settings, 'DISABLE_LOGIN_RATE_LIMIT', False):
        ip_address = get_client_ip(request) or 'unknown'
        rate_limit_status = redis_client.check_rate_limit('login', ip_address, 10, 60)
        if not rate_limit_status['allowed']:
            return _rate_limit_response(rate_limit_status)
    email = request.data.get('email')
    password = request.data.get('password')
    # remember_me 严格布尔：multipart/误传字符串 "false" 此前为真值，
    # 会意外签发 30 天持久会话。
    from ...utils import parse_strict_bool
    remember_me = parse_strict_bool(request.data.get('remember_me', False),
                                    accept_string=True)
    if remember_me is None:
        return Response({'message': 'remember_me 必须为布尔值'},
                        status=status.HTTP_400_BAD_REQUEST)
    captcha_key = request.data.get('captcha_key')
    captcha_value = request.data.get('captcha_value')

    # 验证数据
    if not email or not password or not captcha_key or not captcha_value:
        return Response({'message': '请提供邮箱、密码和验证码'}, status=status.HTTP_400_BAD_REQUEST)

    # 验证验证码
    correct_captcha = redis_client.get_captcha(captcha_key)
    if not correct_captcha or captcha_value.lower() != correct_captcha.lower():
        redis_client.delete_captcha(captcha_key)
        return Response({'message': '验证码错误'}, status=status.HTTP_400_BAD_REQUEST)

    # 删除已验证的验证码
    redis_client.delete_captcha(captcha_key)

    # 验证邮箱格式和长度
    if not re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', email):
        return Response({'message': '邮箱格式不正确'}, status=status.HTTP_400_BAD_REQUEST)

    if len(email) > 254:
        return Response({'message': '邮箱长度不能超过254位'}, status=status.HTTP_400_BAD_REQUEST)

    if len(email) < 5:
        return Response({'message': '邮箱长度不能少于5位'}, status=status.HTTP_400_BAD_REQUEST)

    ip_address = get_client_ip(request) or 'unknown'

    # 检查登录尝试次数
    allowed, error_message = check_login_attempts(email, ip_address)
    if not allowed:
        logger.warning(f'登录尝试被阻止: {mask_email(email)} from {mask_ip(ip_address)} - {error_message}')
        return Response({'message': error_message}, status=status.HTTP_429_TOO_MANY_REQUESTS)

    # 通过邮箱查找用户
    try:
        user = User.objects.get(email__iexact=email)

        # 使用用户名进行认证（Django authenticate需要用户名）
        authenticated_user = authenticate(username=user.username, password=password)

        if authenticated_user is not None:
            if not authenticated_user.is_active:
                logger.warning(f'尝试登录已禁用账户: {mask_email(email)} from {mask_ip(ip_address)}')
                return Response({'message': '账户已被禁用'}, status=status.HTTP_403_FORBIDDEN)

            login(request, authenticated_user)

            # 设置session过期时间
            if remember_me:
                request.session.set_expiry(30 * 24 * 60 * 60)  # 30天
            else:
                request.session.set_expiry(0)  # 浏览器关闭时过期

            # 清除登录失败计数
            redis_client.reset_login_attempts(email, ip_address)

            # 记录登录日志（邮箱/IP 掩码，日志可关联账户但不落完整 PII）
            logger.info(f'用户登录成功: {mask_email(email)} from {mask_ip(ip_address)}', extra={
                'user_id': user.id,
                'username': user.username,
                'email': mask_email(email),
                'ip_address': mask_ip(ip_address),
                'remember_me': remember_me
            })

            return Response({
                'id': user.id,
                'username': user.username,
                'email': user.email,
                'message': '登录成功'
            })
        else:
            # 增加登录失败计数
            attempts = redis_client.incr_login_attempts(email, ip_address)

            # 记录失败日志（邮箱/IP 掩码；不区分失败原因，与对外防枚举口径一致）
            logger.warning(f'登录失败: {mask_email(email)} from {mask_ip(ip_address)} - 尝试次数: {attempts}', extra={
                'email': mask_email(email),
                'ip_address': mask_ip(ip_address),
                'attempts': attempts
            })

            return Response({'message': '邮箱或密码错误'}, status=status.HTTP_401_UNAUTHORIZED)

    except User.DoesNotExist:
        # 用户不存在，也增加失败计数
        attempts = redis_client.incr_login_attempts(email, ip_address)

        # 与密码错误分支使用同一日志文案：日志层面同样不区分失败原因，
        # 防止日志被用于枚举已注册邮箱。
        logger.warning(f'登录失败: {mask_email(email)} from {mask_ip(ip_address)} - 尝试次数: {attempts}', extra={
            'email': mask_email(email),
            'ip_address': mask_ip(ip_address),
            'attempts': attempts
        })

        return Response({'message': '邮箱或密码错误'}, status=status.HTTP_401_UNAUTHORIZED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout_user(request):
    """
    用户登出
    """
    logout(request)
    return Response({'message': '已成功登出'}, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_user_info(request):
    """
    获取当前登录用户信息
    """
    user = request.user
    return Response({
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_security_status(request):
    """
    获取账户安全状态
    """
    user = request.user

    recent_logins = []
    password_strength = '未知'

    return Response({
        'username': user.username,
        'email': user.email,
        'last_login': user.last_login.isoformat() if user.last_login else None,
        'date_joined': user.date_joined.isoformat(),
        'is_active': user.is_active,
        'password_strength': password_strength,
        'recent_logins': recent_logins
    })
