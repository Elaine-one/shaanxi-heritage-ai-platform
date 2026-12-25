"""
通用工具函数模块
"""
import datetime
import logging
import re

from django.utils import timezone

logger = logging.getLogger(__name__)

_POSITIVE_INT_ID_PATTERN = re.compile(r'[1-9][0-9]*')
# heritage_api 模型主键均为 BigAutoField（64 位有符号）；django.contrib.auth.User
# 主键为 AutoField（32 位）。本函数统一服务所有 ID 参数，按最宽字段取上界，
# 即 MySQL BIGINT / SQLite INTEGER 可表示的最大正整数；超出后在 SQLite/驱动层
# 会触发 OverflowError，须在此处直接拒绝。
_MAX_POSITIVE_INT_ID = 2**63 - 1


def parse_positive_int_id(value):
    """严格解析正整数 ID，拒绝一切隐式类型转换与越界值。

    接受：
    - 非 bool 的 int 且 ``0 < value <= 2**63 - 1``（如 ``1``）；
    - 完全匹配 ``^[1-9][0-9]*$`` 的纯数字字符串（如 ``"1"``）且解析值
      不超过 ``2**63 - 1``：不允许正负号、空白或前导零。

    拒绝（返回 None）：
    - bool（``True``/``False``；Python 中 bool 是 int 子类，须显式排除）；
    - float（含 ``1.0``，不做截断）；
    - ``None``、空串、非数字字符串、负数、0、``"0"``、``"01"``
      （前导零语义歧义）；
    - list/dict/tuple/bytes 等非 int/str 结构；
    - 超出数据库有符号 64 位整数上界 ``2**63 - 1`` 的 int/数字串，以及
      超出 Python 整数转换长度上限的纯数字字符串。

    Args:
        value: 待解析的原始输入值

    Returns:
        解析后的正整数 int；不符合上述规则时返回 None
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= _MAX_POSITIVE_INT_ID else None
    if isinstance(value, str) and _POSITIVE_INT_ID_PATTERN.fullmatch(value):
        try:
            parsed = int(value)
        except ValueError:
            # Python 3.11+ 对超长数字串的 int 转换上限
            return None
        return parsed if parsed <= _MAX_POSITIVE_INT_ID else None
    return None


def format_datetime(dt, format_str='%Y-%m-%d %H:%M'):
    """
    统一的日期时间格式化方法

    时区约定：ORM 的 aware datetime 以 UTC 返回；DRF ``DateTimeField``
    输出按 ``TIME_ZONE``（Asia/Shanghai）本地化。本函数同样先转换到
    当前时区再格式化，保证 ``*_formatted`` 字段与 ``created_at`` 等原生
    序列化字段展示同一墙钟时间（此前 formatted 直接 strftime 输出 UTC，
    与 ISO 字段相差 8 小时）。naive datetime 与 ``date`` 对象原样格式化
    （如政策的日期字段本身无时区语义）。

    Args:
        dt: datetime/date 对象
        format_str: 格式化字符串，默认 '%Y-%m-%d %H:%M'

    Returns:
        格式化后的日期时间字符串，如果dt为None则返回None
    """
    if not dt:
        return None
    if isinstance(dt, datetime.datetime) and timezone.is_aware(dt):
        dt = timezone.localtime(dt)
    return dt.strftime(format_str)


def get_client_ip(request):
    """
    获取客户端IP地址
    
    Args:
        request: Django请求对象
    
    Returns:
        客户端IP地址字符串
    """
    # compose 部署下请求必经 nginx:它以 $remote_addr 覆写 X-Real-IP,客户端
    # 无法伪造该头来轮换身份。X-Forwarded-For 由 nginx 追加在客户端自带值
    # 之后,首段不可信,仅作无 X-Real-IP 时的兜底(直连开发模式)。
    real_ip = request.META.get('HTTP_X_REAL_IP')
    if real_ip:
        return real_ip.strip()
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip


def mask_email(email):
    """
    邮箱地址掩码：保留首字符与域名，隐藏用户名其余部分。

    供日志排障使用，可将日志关联到具体账户而不暴露完整邮箱。

    解析规则（宽松，调用方负责入口格式校验）：
    - 按首个 ``@`` 分割，多个 ``@`` 不拒绝（``a@b@c`` → ``a***@b@c``）；
    - ``@`` 开头（无 local part）返回 ``***@domain``；
    - 无 ``@`` 或域名为空、None/空串时返回 ``'***'``。

    Args:
        email: 邮箱地址字符串

    Returns:
        掩码后的邮箱（如 a***@example.com）；无法解析时返回 '***'
    """
    text = str(email or '')
    local, sep, domain = text.partition('@')
    if not sep or not domain:
        return '***'
    return f'{local[:1]}***@{domain}'


def mask_ip(ip):
    """
    IP 地址掩码：保留前两段网段，隐藏后两段。

    供日志排障使用，可区分来源网段而不暴露完整地址。

    解析规则（宽松，调用方负责入口格式校验）：仅要求按 ``.`` 恰好分割出
    4 段且每段均为纯数字（``isdigit``），不校验 0-255 数值范围（如
    ``1.2.3.999`` 同样掩码为 ``1.2.*.*``）；IPv6 等非四段形态、None/空串
    一律返回 ``'***'``。

    Args:
        ip: IP 地址字符串

    Returns:
        掩码后的 IP（如 203.0.*.*）；非 IPv4 形态时返回 '***'
    """
    parts = str(ip or '').split('.')
    if len(parts) == 4 and all(part.isdigit() for part in parts):
        return f'{parts[0]}.{parts[1]}.*.*'
    return '***'


def sanitize_html_content(content):
    """
    清理HTML内容，移除危险标签和属性

    Args:
        content: HTML内容字符串

    Returns:
        清理后的HTML内容
    """
    if not content:
        return content

    try:
        import bleach
    except ImportError as exc:  # fail-closed：缺少净化依赖时不得静默放行原 HTML
        raise RuntimeError("bleach 依赖缺失，拒绝跳过 HTML 净化") from exc

    allowed_tags = [
        'b', 'i', 'em', 'strong', 'u', 's', 'del', 'ins', 'mark',
        'a', 'p', 'br', 'hr',
        'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'ul', 'ol', 'li',
        'blockquote', 'pre', 'code',
        'img', 'span', 'div',
        'table', 'thead', 'tbody', 'tr', 'th', 'td',
        'sub', 'sup'
    ]

    allowed_attrs = {
        '*': ['class', 'id'],
        'a': ['href', 'title', 'target', 'rel'],
        'img': ['src', 'alt', 'width', 'height'],
        'td': ['colspan', 'rowspan'],
        'th': ['colspan', 'rowspan'],
    }

    allowed_protocols = ['http', 'https', 'mailto', 'ftp']

    return bleach.clean(
        content,
        tags=allowed_tags,
        attributes=allowed_attrs,
        protocols=allowed_protocols,
        strip=True,
    )


def handle_view_count_increase(instance, content_type='generic'):
    """
    统一处理浏览量增加的通用函数

    Args:
        instance: 模型实例（如News, Policy等）
        content_type: 内容类型，用于Redis键名区分

    Returns:
        更新后的浏览量数值
    """
    # News/Policy 为低频编辑内容：每次阅读直接在数据库原子递增（F() 更新），不经 Redis。
    if content_type in ('news', 'policy'):
        from django.db.models import F
        type(instance).objects.filter(pk=instance.pk).update(view_count=F('view_count') + 1)
        instance.refresh_from_db(fields=['view_count'])
        return instance.view_count

    try:
        from .redis_utils import redis_client
        if redis_client.incr_view_count(content_type, instance.id) is None:
            raise RuntimeError('View counter unavailable')
        logger.debug(f"{content_type} {instance.id} 浏览量已通过Redis增加")

    except Exception as e:
        logger.warning(f"Redis增加浏览量失败: {e}，降级到数据库直接更新")
        from django.db.models import F
        type(instance).objects.filter(pk=instance.pk).update(view_count=F('view_count') + 1)
        instance.refresh_from_db(fields=['view_count'])

    return instance.view_count


def generate_captcha(length=4, width=390, height=45):
    """
    生成图形验证码
    
    Args:
        length: 验证码字符长度，默认4位
        width: 验证码图片宽度，默认390px
        height: 验证码图片高度，默认45px
    
    Returns:
        tuple: (验证码文本, 验证码图片字节流)
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
        import random
        import string
        from io import BytesIO
        import os
        
        # 生成随机验证码文本
        chars = string.ascii_uppercase + string.digits
        captcha_text = ''.join(random.choice(chars) for _ in range(length))
        
        # 创建图片对象
        image = Image.new('RGB', (width, height), (255, 255, 255))
        draw = ImageDraw.Draw(image)
        
        # 增加干扰元素
        for _ in range(150):
            x = random.randint(0, width - 1)
            y = random.randint(0, height - 1)
            draw.point((x, y), fill=(random.randint(50, 200), random.randint(50, 200), random.randint(50, 200)))
        
        for _ in range(5):
            x1 = random.randint(0, width - 1)
            y1 = random.randint(0, height - 1)
            x2 = random.randint(0, width - 1)
            y2 = random.randint(0, height - 1)
            draw.line((x1, y1, x2, y2), fill=(random.randint(100, 180), random.randint(100, 180), random.randint(100, 180)), width=2)
        
        for _ in range(10):
            x = random.randint(0, width - 20)
            y = random.randint(0, height - 20)
            fill_color = (random.randint(80, 180), random.randint(80, 180), random.randint(80, 180), random.randint(50, 120))
            draw.rectangle(
                [(x, y), (x + random.randint(5, 20), y + random.randint(5, 20))],
                fill=fill_color,
                outline=None
            )
        
        # 字体设置：优先仓库自带字体（跨平台一致，容器内无系统字体目录时
        # 也能渲染到目标字号；见 heritage_api/fonts/，含 LICENSE_DEJAVU.txt）
        font = None
        font_size = 32

        bundled_font = os.path.join(os.path.dirname(__file__), 'fonts', 'DejaVuSans-Bold.ttf')
        if os.path.exists(bundled_font):
            font = ImageFont.truetype(bundled_font, font_size)

        # 仍无匹配时按目标字号加载 Pillow 内置字体（新版 Pillow 支持 size，
        # 避免 load_default 的极小位图字让验证码变得不可读）
        if not font:
            try:
                font = ImageFont.load_default(size=font_size)
            except TypeError:
                font = ImageFont.load_default()
        
        # 绘制文本
        try:
            text_bbox = draw.textbbox((0, 0), captcha_text, font=font)
            text_width = text_bbox[2] - text_bbox[0]
            text_height = text_bbox[3] - text_bbox[1]
            
            # 确保文本居中，并有足够的边距
            x = (width - text_width) // 2
            y = (height - text_height) // 2
            
            # 绘制文本，使用随机深色
            draw.text((x, y), captcha_text, font=font, fill=(random.randint(0, 80), random.randint(0, 80), random.randint(0, 80)))
        except Exception:
            # 如果文本绘制失败，使用逐个字符绘制的方式，增加随机性
            char_width = width // (length + 1)
            for i, char in enumerate(captcha_text):
                # 随机位置，增加扭曲效果
                x = i * char_width + random.randint(5, 15)
                y = random.randint(5, height // 3)
                draw.text((x, y), char, font=font, fill=(random.randint(0, 80), random.randint(0, 80), random.randint(0, 80)))
        
        # 将图片转换为字节流
        buffer = BytesIO()
        image.save(buffer, format='PNG')
        buffer.seek(0)
        
        return captcha_text, buffer
    except Exception as e:
        logger.error(f"生成验证码失败: {e}")
        return None, None


def parse_strict_bool(value, *, accept_string=False):
    """管理端写入口的严格布尔解析。

    只接受真实 JSON bool；``accept_string=True``（multipart 表单）额外接受
    ``"true"/"false"``（不区分大小写）。其余一律返回 None，由调用方返回 400。
    该口径与 ``PATCH /api/admin/users/{id}/`` 的 is_active 校验一致，替换
    各管理端点"直接取 request.data"的宽松写法（``"false"`` 字符串为真值、
    非法值落库或 500）。
    """
    if isinstance(value, bool):
        return value
    if accept_string and isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == 'true':
            return True
        if lowered == 'false':
            return False
    return None


class QueryParamError(ValueError):
    """查询参数非法（列表端点应转 400，而非静默回落默认值）。"""


def parse_query_bool(value, *, param='bool'):
    """查询串布尔解析：仅接受 true/false/1/0，其余抛 QueryParamError。

    替换三套并存口径（仅认 true/1/yes、``x.lower()=='true'``、('true','1')
    其余当 False）——此前 ``?is_featured=false`` 会静默返回全量。
    """
    if value is None:
        return None
    lowered = str(value).strip().lower()
    if lowered in ('true', '1'):
        return True
    if lowered in ('false', '0'):
        return False
    raise QueryParamError(f'{param} 仅接受 true/false/1/0')


def parse_id_list(value, *, param='ids'):
    """逗号分隔正整数 ID 列表解析；任何非法项抛 QueryParamError。

    替换"ValueError 时 pass 返回全量"的写法（``?ids=1,abc`` 触发全量名录
    查询）。空串返回空列表；全部拒绝由调用方决定（空列表=空集）。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return []
    parsed = []
    for item in text.split(','):
        item = item.strip()
        parsed_id = parse_positive_int_id(item)
        if parsed_id is None:
            raise QueryParamError(f'{param} 含非法 ID: {item!r}')
        parsed.append(parsed_id)
    return parsed
