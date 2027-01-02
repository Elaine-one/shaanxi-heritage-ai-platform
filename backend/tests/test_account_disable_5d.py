# -*- coding: utf-8 -*-
"""5D 账号禁用/恢复契约：拒绝登录、撤销会话、隐藏内容、保留数据与审核状态。"""
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.models.creation import CreationComment, UserCreation, CreationLike
from heritage_api.models.forum import ForumPost, ForumComment, ForumUserStats
from heritage_api.models.user import UserProfile


class AccountDisableEnableTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            'disable-admin', password='test-only-pass', is_staff=True)
        self.user = User.objects.create_user(
            'disable-target', email='disabled@example.test', password='test-only-pass')
        self.other = User.objects.create_user(
            'disable-other', password='test-only-pass')
        self.admin_client = APIClient(); self.admin_client.force_authenticate(self.admin)
        self.other_client = APIClient(); self.other_client.force_authenticate(self.other)
        self.anon = APIClient()
        self.user_client = APIClient()
        self.assertTrue(self.user_client.login(
            username='disable-target', password='test-only-pass'))

        UserProfile.objects.filter(user=self.user).update(avatar='user_avatars/target.png')
        self.published = UserCreation.objects.create(
            author=self.user, title='公开作品', description='公开说明', type='photo',
            status='published', is_public=True, media_file='user_creations/target.png')
        self.draft = UserCreation.objects.create(
            author=self.user, title='私密草稿', description='草稿说明', type='article',
            status='draft', is_public=False)
        self.rejected = UserCreation.objects.create(
            author=self.user, title='已下架作品', description='下架说明', type='article',
            status='rejected', is_public=True)
        self.post = ForumPost.objects.create(
            author=self.user, title='目标用户的公开帖子', content='帖子正文不少于十个字符',
            status='published')
        self.active_post = ForumPost.objects.create(
            author=self.other, title='其他用户的帖子', content='其他帖子正文不少于十个字符',
            status='published')
        self.hidden_comment = ForumComment.objects.create(
            author=self.user, post=self.active_post, content='被禁用作者的评论')
        self.visible_comment = ForumComment.objects.create(
            author=self.other, post=self.active_post, content='其他作者的评论')
        ForumUserStats.objects.filter(user=self.user).update(experience=500)

    def _disable(self, active):
        return self.admin_client.patch(
            f'/api/admin/users/{self.user.pk}/', {'is_active': active}, format='json')

    def _assert_hidden(self):
        # 列表/详情/互动均隐藏被禁用作者的内容
        self.assertEqual(self.anon.get(f'/api/creations/{self.published.pk}/').status_code, 404)
        listed = self.anon.get('/api/creations/').json()
        self.assertNotIn(self.published.pk, [row['id'] for row in listed['results']])
        self.assertEqual(self.other_client.get(f'/api/creations/{self.published.pk}/').status_code, 404)
        self.assertEqual(self.other_client.post(
            '/api/creation-likes/toggle/', {'creation_id': self.published.pk}, format='json'
        ).status_code, 404)
        self.assertEqual(self.anon.get(f'/api/forum/posts/{self.post.pk}/').status_code, 404)
        posts = self.anon.get('/api/forum/posts/').json()
        self.assertNotIn(self.post.pk, [row['id'] for row in posts['results']])
        comments = self.anon.get(f'/api/forum/posts/{self.active_post.pk}/comments/').json()
        ids = [row['id'] for row in comments.get('results', comments)]
        self.assertNotIn(self.hidden_comment.pk, ids)
        self.assertIn(self.visible_comment.pk, ids)
        # 搜索与排行榜隐藏
        users = self.anon.get('/api/forum/users/search/', {'q': 'disable-target'}).json()
        self.assertEqual(users, [])
        active = self.anon.get('/api/forum/users/active/', {'period': 'all'}).json()
        self.assertNotIn(self.user.pk, [row['id'] for row in active])
        # 媒体访问闸门：头像/创作媒体/被禁用作者内容中的论坛图片均拒绝
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/user_avatars/target.png'
        ).status_code, 403)
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/user_creations/target.png'
        ).status_code, 403)

    def test_disable_revokes_sessions_hides_content_and_keeps_data(self):
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/user_avatars/target.png'
        ).status_code, 200)
        response = self._disable(False)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()['is_active'])
        self.assertGreaterEqual(response.json()['revoked_sessions'], 1)

        # 既有登录态与 Agent 身份桥均失效
        self.assertEqual(self.user_client.get('/api/auth/user/').status_code, 403)
        self.assertEqual(self.user_client.get('/api/agent-auth/verify/').status_code, 401)
        self.assertEqual(self.anon.get('/api/auth/user/').status_code, 403)

        self._assert_hidden()

        # 内部数据、媒体引用与内容审核状态完全保留
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(UserCreation.objects.filter(pk=self.published.pk).exists())
        self.assertEqual(
            UserProfile.objects.get(user=self.user).avatar.name, 'user_avatars/target.png')
        self.assertEqual(UserCreation.objects.get(pk=self.published.pk).status, 'published')
        self.assertEqual(UserCreation.objects.get(pk=self.rejected.pk).status, 'rejected')
        self.assertEqual(ForumPost.objects.get(pk=self.post.pk).status, 'published')
        self.assertTrue(ForumComment.objects.filter(pk=self.hidden_comment.pk).exists())
        self.assertFalse(User.objects.get(pk=self.user.pk).is_active)

    def test_reenable_restores_only_originally_visible_content(self):
        self.assertEqual(self._disable(False).status_code, 200)
        response = self._disable(True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['is_active'])

        # 旧会话已撤销，需重新登录；内容审核状态未变
        self.assertEqual(self.user_client.get('/api/auth/user/').status_code, 403)
        self.assertEqual(self.user_client.login(
            username='disable-target', password='test-only-pass'), True)
        self.assertEqual(self.user_client.get('/api/auth/user/').status_code, 200)

        self.assertEqual(self.anon.get(f'/api/creations/{self.published.pk}/').status_code, 200)
        self.assertEqual(self.anon.get(f'/api/creations/{self.draft.pk}/').status_code, 404)
        self.assertEqual(self.anon.get(f'/api/creations/{self.rejected.pk}/').status_code, 404)
        self.assertEqual(self.anon.get(f'/api/forum/posts/{self.post.pk}/').status_code, 200)
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/user_avatars/target.png'
        ).status_code, 200)
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/user_creations/target.png'
        ).status_code, 200)

        # 用户名/邮箱仍占用
        duplicate = self.admin_client.post(
            '/api/admin/users/create/',
            {'username': 'new-name', 'email': 'disabled@example.test', 'password': 'test-only'},
            format='json',
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_admin_rejects_non_boolean_and_has_no_physical_delete(self):
        self.assertEqual(self.admin_client.patch(
            f'/api/admin/users/{self.user.pk}/', {'is_active': 'false'}, format='json'
        ).status_code, 400)
        self.assertEqual(self.admin_client.delete(
            f'/api/admin/users/{self.user.pk}/').status_code, 405)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

        # 原生 Django 后台同样禁用删除，只能通过 is_active 禁用/恢复
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from heritage_api.admin import UserAdmin
        admin_view = UserAdmin(User, AdminSite())
        request = RequestFactory().get('/admin/auth/user/')
        request.user = self.admin
        self.assertFalse(admin_view.has_delete_permission(request, self.user))

    def test_forum_image_in_disabled_content_is_hidden_but_active_content_allowed(self):
        self.post.content = '<p>正文</p><img src="/media/forum_images/disabled-img.png">'
        self.post.save(update_fields=['content'])
        self.active_post.content = '<p>正文</p><img src="/media/forum_images/active-img.png">'
        self.active_post.save(update_fields=['content'])
        self.assertEqual(self._disable(False).status_code, 200)
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/forum_images/disabled-img.png'
        ).status_code, 403)
        self.assertEqual(self.anon.get(
            '/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/forum_images/active-img.png'
        ).status_code, 200)

    def test_statistics_exclude_disabled_author_in_all_windows(self):
        """创作统计 total/today/week/month/by_type 与可见性同一口径。"""
        def statistics():
            return self.anon.get('/api/creations/statistics/').json()

        before = statistics()
        self.assertGreaterEqual(before['total'], 1)
        self.assertGreaterEqual(before['today'], 1)
        self.assertGreaterEqual(before['week'], 1)
        self.assertGreaterEqual(before['month'], 1)
        self.assertTrue(any(row['type'] == 'photo' for row in before['by_type']))

        self.assertEqual(self._disable(False).status_code, 200)
        after = statistics()
        # 其他作者本月无创作：禁用作者在全部窗口与类型分布中不再计入
        self.assertEqual(after['total'], 0)
        self.assertEqual(after['today'], 0)
        self.assertEqual(after['week'], 0)
        self.assertEqual(after['month'], 0)
        self.assertEqual(after['by_type'], [])

        self.assertEqual(self._disable(True).status_code, 200)
        self.assertGreaterEqual(statistics()['total'], 1)
