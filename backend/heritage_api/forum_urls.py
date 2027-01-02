from django.urls import path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from .api.forum import config as forum_config
from .api.forum import interactions as forum_interactions
from .api.forum import posts as forum_posts
from .api.forum import users as forum_users

app_name = 'forum'


@api_view(['GET'])
@permission_classes([AllowAny])
def forum_root(request):
    """
    论坛API根视图

    提供论坛所有可用端点的列表
    """
    return Response({
        'message': '陕西非物质文化遗产展示平台 - 论坛API',
        'endpoints': {
            'posts': request.build_absolute_uri('posts/'),
            'tags': request.build_absolute_uri('tags/'),
            'announcements': request.build_absolute_uri('announcements/'),
            'rules': request.build_absolute_uri('rules/'),
            'hot-tags': request.build_absolute_uri('hot-tags/'),
            'users': {
                'search': request.build_absolute_uri('users/search/'),
                'active': request.build_absolute_uri('users/active/'),
                'stats': request.build_absolute_uri('users/stats/'),
            },
            'personal': {
                'favorites': request.build_absolute_uri('my/favorites/'),
                'notifications': request.build_absolute_uri('my/notifications/'),
                'following': request.build_absolute_uri('my/following/'),
                'followers': request.build_absolute_uri('my/followers/'),
            },
            'upload': {
                'image': request.build_absolute_uri('upload/image/'),
            }
        }
    })


urlpatterns = [
    # 论坛根路径
    path('', forum_root, name='forum-root'),

    # 帖子相关
    path('posts/', forum_posts.ForumPostListView.as_view(), name='post-list'),
    path('posts/<int:pk>/', forum_posts.ForumPostDetailView.as_view(), name='post-detail'),
    path('posts/<int:post_id>/like/', forum_interactions.toggle_post_like, name='post-like'),
    path('posts/<int:post_id>/favorite/', forum_interactions.toggle_post_favorite, name='post-favorite'),
    path('posts/<int:post_id>/report/', forum_interactions.report_post, name='post-report'),
    path('posts/<int:post_id>/view/', forum_interactions.increment_post_view, name='post-view'),

    # 管理员功能
    path('posts/<int:post_id>/pin/', forum_interactions.toggle_post_pin, name='post-pin'),
    path('posts/<int:post_id>/feature/', forum_interactions.toggle_post_feature, name='post-feature'),

    # 评论相关
    path('posts/<int:post_id>/comments/', forum_posts.ForumCommentListCreateView.as_view(), name='comment-list'),
    path('comments/<int:comment_id>/like/', forum_interactions.toggle_comment_like, name='comment-like'),
    path('comments/<int:comment_id>/report/', forum_interactions.report_comment, name='comment-report'),
    path('comments/<int:comment_id>/delete/', forum_interactions.delete_comment, name='comment-delete'),

    # 标签
    path('tags/', forum_posts.ForumTagListView.as_view(), name='tag-list'),

    # 论坛配置（公告、版规、热门标签）
    path('announcements/', forum_config.forum_announcements, name='announcements'),
    path('rules/', forum_config.forum_rules, name='rules'),
    path('hot-tags/', forum_config.forum_hot_tags, name='hot-tags'),

    # 用户相关
    path('users/<int:user_id>/follow-status/', forum_users.check_user_follow_status, name='check-user-follow-status'),
    path('users/<int:user_id>/follow/', forum_users.toggle_user_follow, name='user-follow'),
    path('users/<int:user_id>/follow/toggle/', forum_users.toggle_follow_command, name='user-follow-toggle'),
    path('users/<int:user_id>/posts/', forum_users.user_posts, name='user-posts'),
    path('users/search/', forum_users.search_users, name='user-search'),
    path('users/active/', forum_users.active_users, name='active-users'),
    path('users/stats/', forum_posts.ForumUserStatsListView.as_view(), name='user-stats'),

    # 个人中心
    path('my/favorites/', forum_users.user_favorites, name='my-favorites'),
    path('my/notifications/', forum_users.user_notifications, name='my-notifications'),
    path('my/following/', forum_users.user_following_list, name='my-following'),
    path('my/followers/', forum_users.user_followers_list, name='my-followers'),

    # 文件上传
    path('upload/image/', forum_posts.upload_image, name='upload-image'),
]
