from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .api.heritage import HeritageViewSet, UserFavoriteViewSet, NewsViewSet, PolicyViewSet
from .api.creation import (
    UserCreationViewSet, CreationLikeViewSet, CreationCommentViewSet,
    CreationViewHistoryViewSet, CreationFavoriteViewSet,
)
from django.http import HttpResponseNotFound
from .map_config import get_map_config
from .api.auth.account import (
    register_user, login_user, logout_user, get_user_info, get_security_status,
)
from .api.auth.password_reset import request_password_reset, reset_password
from .api.auth.captcha import get_csrf_token, generate_captcha_view, verify_captcha
from .api.user import (
    UserProfileViewSet, UserAnalyticsView, UserDataExportView, UserStatsView,
)
from .api.history import UserHistoryViewSet
from .api.agent_auth import agent_favorites_allowlist, verify_agent_identity
from .api.media_access import media_access
from .api.canonical_proxy import proxy_canonical_request
from .api.admin.auth_stats import admin_login, admin_stats
from .api.admin.users import (
    admin_user_list, admin_user_detail, admin_user_create, admin_user_reset_password,
)
from .api.admin.operation_logs import admin_operation_log_list
from .api.admin.forum import (
    admin_forum_tag_list, admin_forum_tag_detail,
    admin_forum_announcement_list, admin_forum_announcement_detail,
    admin_forum_rule_list, admin_forum_rule_detail,
    admin_forum_report_list, admin_forum_report_detail,
    admin_forum_post_list, admin_forum_post_detail,
)
from .api.admin.creations import admin_creation_list, admin_creation_detail
from .api.admin.content import AdminHeritageViewSet, AdminNewsViewSet, AdminPolicyViewSet

# 创建路由器并设置API根视图的中文描述
class ChineseDefaultRouter(DefaultRouter):
    """自定义路由器，提供中文API根视图描述"""
    
    def get_api_root_view(self, api_urls=None):
        """
        返回API根视图，使用中文描述
        """
        from rest_framework.views import APIView
        from rest_framework.response import Response
        
        class APIRoot(APIView):
            _ignore_model_permissions = True

            def get(self, request, *args, **kwargs):
                # 构建API根响应，包含中文描述
                ret = {}
                
                # 非遗相关
                ret['非遗项目'] = request.build_absolute_uri('items/')
                ret['用户收藏'] = request.build_absolute_uri('favorites/')
                ret['浏览历史'] = request.build_absolute_uri('history/')
                
                # 资讯政策
                ret['非遗资讯'] = request.build_absolute_uri('news/')
                ret['政策法规'] = request.build_absolute_uri('policies/')
                
                # 用户创作
                ret['用户创作'] = request.build_absolute_uri('creations/')
                ret['创作点赞'] = request.build_absolute_uri('creation-likes/')
                ret['创作评论'] = request.build_absolute_uri('creation-comments/')
                ret['创作历史'] = request.build_absolute_uri('creation-history/')
                ret['创作收藏'] = request.build_absolute_uri('creation-favorites/')
                
                # 用户相关
                ret['用户资料'] = request.build_absolute_uri('profile/me/')
                ret['用户统计'] = request.build_absolute_uri('user/stats/')
                
                # 认证相关
                ret['用户注册'] = request.build_absolute_uri('auth/register/')
                ret['用户登录'] = request.build_absolute_uri('auth/login/')
                ret['用户登出'] = request.build_absolute_uri('auth/logout/')
                ret['用户信息'] = request.build_absolute_uri('auth/user/')
                
                # 其他
                ret['地图配置'] = request.build_absolute_uri('map/config/')
                ret['论坛'] = request.build_absolute_uri('forum/')
                
                return Response(ret)
        
        return APIRoot.as_view()

router = ChineseDefaultRouter()
router.register(r'admin/items', AdminHeritageViewSet, basename='admin-heritage')
router.register(r'admin/news', AdminNewsViewSet, basename='admin-news')
router.register(r'admin/policies', AdminPolicyViewSet, basename='admin-policy')

# 非遗相关
router.register(r'items', HeritageViewSet, basename='heritage')
router.register(r'favorites', UserFavoriteViewSet, basename='userfavorite')
router.register(r'history', UserHistoryViewSet, basename='userhistory')

# 资讯政策
router.register(r'news', NewsViewSet, basename='news')
router.register(r'policies', PolicyViewSet, basename='policy')

# 用户创作
router.register(r'creations', UserCreationViewSet, basename='creation')
router.register(r'creation-likes', CreationLikeViewSet, basename='creationlike')
router.register(r'creation-comments', CreationCommentViewSet, basename='creationcomment')
router.register(r'creation-history', CreationViewHistoryViewSet, basename='creationhistory')
router.register(r'creation-favorites', CreationFavoriteViewSet, basename='creationfavorite')

# 用户资料由下方显式动作路由承接，不再注册通用 ModelViewSet 增删改查。


def retired_agent_endpoint(request, path=""):
    """旧 Agent API 明确退役，阻止开发服务器 SPA fallback 返回 200 HTML。"""
    return HttpResponseNotFound("Legacy Agent API retired; use /api/v1/.")


urlpatterns = [
    # canonical 同源开发网关匹配 /api/v1/...；未匹配的 /api/ 请求会由
    # heritage_project.urls 的 API 404 兜底返回 JSON 404。
    # 认证/CSRF 仍由 canonical → Django verify 链完成。
    path('v1/<path:path>', proxy_canonical_request, name='canonical-agent-proxy'),
    path('agent/<path:path>', retired_agent_endpoint, name='retired-agent-api'),
    path('', include(router.urls)),
    path('map/config/', get_map_config, name='map-config'),
    
    # Agent → Django 内部身份验证 endpoint（canonical API 认证接线）
    # GET：仅 session 判定；POST：CsrfViewMiddleware 真实 CSRF 校验后 session 判定；
    # 仅返回最小 user_id；该身份桥接仅供 canonical /api/v1 使用。
    path('agent-auth/verify/', verify_agent_identity, name='agent-auth-verify'),

    # Agent → Django 收藏 allow-list bridge（canonical 规划草稿）；
    # 仅 GET、session 认证、allow-list 字段（不返回完整业务行/账户资料）。
    path('agent-auth/favorites/', agent_favorites_allowlist, name='agent-auth-favorites'),
    
    # 认证相关
    path('auth/register/', register_user, name='register'),
    path('auth/login/', login_user, name='login'),
    path('auth/logout/', logout_user, name='logout'),
    path('auth/user/', get_user_info, name='user-info'),
    path('auth/csrf/', get_csrf_token, name='csrf-token'),
    path('auth/request-password-reset/', request_password_reset, name='request-password-reset'),
    path('auth/reset-password/', reset_password, name='reset-password'),
    path('auth/security-status/', get_security_status, name='security-status'),
    path('auth/captcha/generate/', generate_captcha_view, name='generate-captcha'),
    path('auth/captcha/verify/', verify_captcha, name='verify-captcha'),
    
    # 媒体访问闸门（Nginx auth_request 子请求；不返回文件字节）
    path('media/auth/', media_access, name='media-auth'),

    # 用户相关：每条路径只接受其语义对应的方法
    path('analytics/', UserAnalyticsView.as_view(), name='user-analytics'),
    path('export-data/', UserDataExportView.as_view(), name='export-user-data'),
    path('user/stats/', UserStatsView.as_view(), name='user-stats'),
    path('profile/me/', UserProfileViewSet.as_view({'get': 'me'}), name='profile-me'),
    path('profile/update_profile/',
         UserProfileViewSet.as_view({'patch': 'update_profile'}), name='profile-update'),
    path('profile/upload-avatar/',
         UserProfileViewSet.as_view({'post': 'upload_avatar'}), name='profile-upload-avatar'),
    path('profile/clear-avatar/',
         UserProfileViewSet.as_view({'post': 'clear_avatar'}), name='profile-clear-avatar'),
    
    path('forum/', include('heritage_api.forum_urls')),

    # 管理后台 API
    path('admin/login/', admin_login, name='admin-login'),
    path('admin/users/', admin_user_list, name='admin-user-list'),
    path('admin/users/create/', admin_user_create, name='admin-user-create'),
    path('admin/users/<int:pk>/', admin_user_detail, name='admin-user-detail'),
    path('admin/users/<int:pk>/reset-password/', admin_user_reset_password, name='admin-user-reset-password'),
    path('admin/stats/', admin_stats, name='admin-stats'),
    path('admin/operation-logs/', admin_operation_log_list, name='admin-operation-log-list'),
    path('admin/forum/tags/', admin_forum_tag_list, name='admin-forum-tag-list'),
    path('admin/forum/tags/<int:pk>/', admin_forum_tag_detail, name='admin-forum-tag-detail'),
    path('admin/forum/announcements/', admin_forum_announcement_list, name='admin-forum-announcement-list'),
    path('admin/forum/announcements/<int:pk>/', admin_forum_announcement_detail, name='admin-forum-announcement-detail'),
    path('admin/forum/rules/', admin_forum_rule_list, name='admin-forum-rule-list'),
    path('admin/forum/rules/<int:pk>/', admin_forum_rule_detail, name='admin-forum-rule-detail'),
    path('admin/forum/reports/', admin_forum_report_list, name='admin-forum-report-list'),
    path('admin/forum/reports/<int:pk>/', admin_forum_report_detail, name='admin-forum-report-detail'),
    path('admin/forum/posts/', admin_forum_post_list, name='admin-forum-post-list'),
    path('admin/forum/posts/<int:pk>/', admin_forum_post_detail, name='admin-forum-post-detail'),
    path('admin/creations/', admin_creation_list, name='admin-creation-list'),
    path('admin/creations/<int:pk>/', admin_creation_detail, name='admin-creation-detail'),
]
