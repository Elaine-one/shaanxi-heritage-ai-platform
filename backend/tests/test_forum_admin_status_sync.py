# -*- coding: utf-8 -*-
"""Django 原生后台帖子状态编辑与管理 API 同口径：同步作者发帖计数。

管理 API（``api/admin/forum.py``）的帖子 PATCH/DELETE 均经
``counters.on_forum_post_status_changed`` 同步 ``ForumUserStats.post_count``；
原生后台的详情页与 changelist ``list_editable`` 直改此前绕过该口径，
会造成统计漂移。回归锁定两条后台路径都走同一同步。
"""
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase

from heritage_api.admin import ForumPostAdmin
from heritage_api.models.forum import ForumPost, ForumUserStats


class ForumPostAdminStatusSyncTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            'forum-sync-admin', password='test-only-pass', is_staff=True)
        self.author = User.objects.create_user('forum-sync-author', password='test-only-pass')
        self.post = ForumPost.objects.create(
            author=self.author, title='同步发帖计数的帖子', content='帖子正文不少于十个字符',
            status='published')
        self.stats = ForumUserStats.objects.create(user=self.author, post_count=1)
        self.admin_view = ForumPostAdmin(ForumPost, AdminSite())
        request = RequestFactory().get('/admin/heritage_api/forumpost/')
        request.user = self.staff
        self.request = request

    def _save_with_status(self, status):
        self.post.status = status
        self.admin_view.save_model(self.request, self.post, form=None, change=True)

    def test_status_toggle_syncs_post_count(self):
        self._save_with_status('deleted')
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 0)
        self.assertEqual(ForumPost.objects.get(pk=self.post.pk).status, 'deleted')

        self._save_with_status('published')
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 1)

    def test_unchanged_status_keeps_count(self):
        self._save_with_status('published')
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 1)

    def test_admin_created_post_increments_count(self):
        post = ForumPost(
            author=self.author, title='后台直建的帖子', content='后台帖子正文足够长',
            status='published')
        self.admin_view.save_model(self.request, post, form=None, change=False)
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 2)

    def test_admin_hard_delete_decrements_count(self):
        self.admin_view.delete_model(self.request, self.post)
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 0)
        self.assertFalse(ForumPost.objects.filter(pk=self.post.pk).exists())

    def test_author_change_transfers_count(self):
        other_author = User.objects.create_user('forum-sync-other', password='test-only-pass')
        self.post.author = other_author
        self.admin_view.save_model(self.request, self.post, form=None, change=True)
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 0)
        other_stats = ForumUserStats.objects.get(user=other_author)
        self.assertEqual(other_stats.post_count, 1)

    def test_deleted_post_author_change_does_not_overcount(self):
        self._save_with_status('deleted')
        other_author = User.objects.create_user('forum-sync-del', password='test-only-pass')
        self.post.author = other_author
        self.admin_view.save_model(self.request, self.post, form=None, change=True)
        self.stats.refresh_from_db()
        self.assertEqual(self.stats.post_count, 0)
        # deleted 状态转移不给新作者建统计行/计数（delta=0）
        other_stats = ForumUserStats.objects.filter(user=other_author).first()
        self.assertTrue(other_stats is None or other_stats.post_count == 0)
