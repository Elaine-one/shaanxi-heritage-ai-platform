"""公开的浏览器端地图配置。未配置在线底图时使用本地分布图。"""
from django.conf import settings
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response


@never_cache
@api_view(['GET'])
@permission_classes([AllowAny])
def get_map_config(request):
    ak = (settings.BAIDU_MAP_AK or '').strip()
    # 配置模板和离线测试中的占位值不能传给地图 SDK。
    if ak in {'local-offline', 'ci-test-baidu-ak', '在本地填写'}:
        ak = ''
    return Response({'status': 'success', 'enabled': bool(ak), 'bmap_ak': ak})
