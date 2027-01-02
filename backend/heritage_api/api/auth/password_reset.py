# -*- coding: utf-8 -*-
"""密码重置 API：令牌签发与消费，走共享 Django 缓存并 fail-closed。"""
import logging
from datetime import datetime

from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.utils.crypto import get_random_string
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from ...redis_utils import redis_client
from ...utils import get_client_ip, mask_email, mask_ip
from .common import _rate_limit_response, _trusted_frontend_origin, validate_password_strength

logger = logging.getLogger(__name__)

#: 已消费令牌的哨兵值。合法缓存值是含 ``user_id`` 的 dict，令牌本身是
#: ``get_random_string`` 产出的纯字母数字串；哨兵为带下划线的字符串，
#: 与两者形态均不同。
CONSUMED_TOKEN_SENTINEL = '__password_reset_consumed__'


def _consume_reset_token(reset_key: str) -> bool:
    """原子抢占令牌消费权：首次消费返回 True，重复/并发消费返回 False。

    使用 ``cache.add``（仅当键不存在时写入；Django 各缓存后端保证原子：
    LocMem 在进程锁内完成，RedisCache 经 SET NX 原生原子）对独立消费键
    ``<reset_key>:consumed`` 竞争，闭环"读取有效负载到写回墓碑之间"的
    并发双消费窗口。门 TTL 与令牌签发 TTL 同为 900 秒：门过期时令牌
    负载亦已过期，两者同时失效。
    """
    return cache.add(f'{reset_key}:consumed', CONSUMED_TOKEN_SENTINEL, 900)


@api_view(['POST'])
@permission_classes([AllowAny])
def request_password_reset(request):
    """
    请求密码重置
    """
    # 检查密码重置请求速率限制 (5次/小时)；本地调试开关可临时跳过
    from django.conf import settings
    ip_address = get_client_ip(request) or 'unknown'
    if not getattr(settings, 'DISABLE_LOGIN_RATE_LIMIT', False):
        rate_limit_status = redis_client.check_rate_limit('password_reset', ip_address, 5, 3600)
        if not rate_limit_status['allowed']:
            return _rate_limit_response(rate_limit_status)
    email = request.data.get('email')

    if not email:
        return Response({'message': '请提供邮箱地址'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        user = User.objects.get(email__iexact=email)

        # 生成重置令牌
        reset_token = get_random_string(32)
        reset_key = f'password_reset:{reset_token}'

        # 存储重置信息（15分钟有效）；写入共享缓存失败时 fail-closed。
        try:
            cache.set(reset_key, {
                'user_id': user.id,
                'email': user.email,
                'timestamp': datetime.now().timestamp()
            }, 900)
        except Exception:
            logger.error('密码重置令牌存储失败', exc_info=True)
            return Response(
                {'message': '服务暂时不可用，请稍后再试'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # 发送密码重置邮件
        try:
            frontend_url = _trusted_frontend_origin(request)
            reset_url = f'{frontend_url}/pages/reset-password.html?token={reset_token}'

            send_mail(
                '陕西非物质文化遗产展示平台 - 密码重置请求',
                f'''
尊敬的 {user.username}：

您收到了此邮件是因为您（或其他人）请求重置您在陕西非物质文化遗产展示平台的账户密码。

请点击以下链接重置密码：
{reset_url}

此链接将在15分钟后失效。

如果您没有请求重置密码，请忽略此邮件，您的密码将保持不变。

感谢您使用我们的平台！

陕西非物质文化遗产展示平台团队
                ''',
                getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@heritage-platform.com'),
                [user.email],
                fail_silently=False,
            )

            logger.info(f'密码重置邮件已发送: {mask_email(user.email)}')

        except Exception as e:
            logger.error(f'发送密码重置邮件失败: {str(e)}', exc_info=True)
            return Response({
                'message': '邮件发送失败，请稍后重试'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        logger.info(f'密码重置请求: {mask_email(user.email)}', extra={
            'user_id': user.id,
            'ip_address': mask_ip(get_client_ip(request) or 'unknown')
        })

        return Response({
            'message': '密码重置链接已发送到您的邮箱'
        })

    except User.DoesNotExist:
        # 出于安全考虑，不透露邮箱是否存在
        return Response({'message': '如果邮箱存在，重置链接将发送到您的邮箱'})


@api_view(['POST'])
@permission_classes([AllowAny])
def reset_password(request):
    """
    重置密码
    """
    token = request.data.get('token')
    new_password = request.data.get('new_password')

    if not token or not new_password:
        return Response({'message': '请提供重置令牌和新密码'}, status=status.HTTP_400_BAD_REQUEST)

    reset_key = f'password_reset:{token}'
    try:
        reset_data = cache.get(reset_key)
    except Exception:
        logger.error('密码重置令牌读取失败', exc_info=True)
        return Response(
            {'message': '服务暂时不可用，请稍后再试'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    # 严格类型比对：合法缓存值是含 user_id 的 dict；None（不存在/过期）
    # 与消费哨兵（字符串）都拒绝，不进入重置流程。
    if not isinstance(reset_data, dict) or 'user_id' not in reset_data:
        return Response({'message': '重置令牌无效或已过期'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        user = User.objects.get(id=reset_data['user_id'])

        # 验证密码强度（失败不消费令牌，用户可修正后重试——与既有交互一致）
        try:
            validate_password_strength(new_password)
            validate_password(new_password)
        except ValidationError as e:
            return Response({'message': '；'.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

        # 消费互斥门：并发到达的同一有效令牌恰有一个请求抢占成功，其余
        # 按"令牌无效或已过期"拒绝（见 _consume_reset_token）。放在密码
        # 变更前一步，保证"抢占成功者"必然是即将改密的那一个请求。
        try:
            first_use = _consume_reset_token(reset_key)
        except Exception:
            logger.error('密码重置消费状态写入失败', exc_info=True)
            return Response(
                {'message': '服务暂时不可用，请稍后再试'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not first_use:
            return Response({'message': '重置令牌无效或已过期'}, status=status.HTTP_400_BAD_REQUEST)

        # 设置新密码。此后令牌已消费：即使保存失败也须重新申请重置
        # （"已消费但未改密"远安全于"已改密但未消费"）。
        user.set_password(new_password)
        user.save()

        # 尽力删除原令牌条目（含 user_id 负载，减少敏感残留）；删除失败
        # 不影响安全——消费门已拦截后续所有消费，负载按 TTL 自然过期。
        try:
            cache.delete(reset_key)
        except Exception:
            logger.warning('密码重置令牌删除失败（重放已由消费门拦截）')

        # 记录密码重置日志
        logger.info(f'密码重置成功: {user.username}', extra={
            'user_id': user.id,
            'ip_address': mask_ip(get_client_ip(request) or 'unknown')
        })

        return Response({'message': '密码重置成功'})

    except User.DoesNotExist:
        return Response({'message': '用户不存在'}, status=status.HTTP_400_BAD_REQUEST)
