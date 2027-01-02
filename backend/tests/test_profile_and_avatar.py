# -*- coding: utf-8 -*-
"""User profile signal, avatar clear route, and analytics semantics."""
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.models.creation import CreationViewHistory, UserCreation
from heritage_api.models.user import UserProfile


class ProfileSignalTests(TestCase):
    def test_profile_is_created_and_self_healed_without_overwriting_fields(self):
        user = User.objects.create_user(username="profile-user", password="test-only-pass")
        profile = UserProfile.objects.get(user=user)
        profile.display_name = "保留显示名"
        profile.save(update_fields=["display_name"])

        UserProfile.objects.filter(user=user).delete()
        user.save(update_fields=["last_login"])
        healed = UserProfile.objects.get(user=user)
        self.assertEqual(healed.display_name, "")

        user = User.objects.get(pk=user.pk)
        client = APIClient()
        self.assertTrue(client.login(username="profile-user", password="test-only-pass"))
        self.assertTrue(UserProfile.objects.filter(user=user).exists())
        # Existing profile fields are not overwritten by the signal.
        healed.display_name = "保留显示名"
        healed.save(update_fields=["display_name"])
        user.save(update_fields=["last_login"])
        self.assertEqual(UserProfile.objects.get(user=user).display_name, "保留显示名")

    def test_clear_avatar_route_only_clears_avatar_and_legacy_route_retired(self):
        user = User.objects.create_user(username="avatar-user", password="test-only-pass")
        profile = UserProfile.objects.get(user=user)
        profile.avatar = "user_avatars/legacy.png"
        profile.save(update_fields=["avatar"])
        client = APIClient()
        client.force_authenticate(user)

        # 旧无 profile 前缀路由退役，不可达；新显式动作仅 POST。
        self.assertEqual(client.post("/api/clear-avatar/").status_code, 404)
        self.assertEqual(client.get("/api/profile/clear-avatar/").status_code, 405)
        self.assertEqual(client.delete("/api/profile/clear-avatar/").status_code, 405)
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

        response = client.post("/api/profile/clear-avatar/")
        self.assertEqual(response.status_code, 200, response.content)
        profile.refresh_from_db()
        self.assertFalse(profile.avatar)
        self.assertTrue(User.objects.filter(pk=user.pk).exists())


class UserAnalyticsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="analytics-user", password="test-only-pass")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.work = UserCreation.objects.create(
            author=self.user, title="分析作品", description="说明", type="article",
            status="published", share_count=2,
        )

    def test_interactions_shares_uses_share_count_not_view_history(self):
        CreationViewHistory.objects.create(user=self.user, creation=self.work)
        response = self.client.get("/api/analytics/", {"range": "2"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["interactions"]["shares"], 2)

    def test_range_is_clamped_and_invalid_uses_default(self):
        for value in ("abc", "0", "-5", "99999"):
            response = self.client.get("/api/analytics/", {"range": value})
            self.assertEqual(response.status_code, 200, response.content)
        response = self.client.get("/api/analytics/", {"range": "abc"})
        self.assertGreater(len(response.json()["views"]["labels"]), 1)
