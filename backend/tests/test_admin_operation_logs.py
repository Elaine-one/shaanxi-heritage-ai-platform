# -*- coding: utf-8 -*-
"""Admin operation log aggregation and Redis rate-limit helper tests."""
from datetime import timedelta
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from heritage_api.models import AdminOperationLog
from heritage_api.redis_utils import RedisClient


class AdminOperationLogTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="log-admin", password="test-only-pass", is_staff=True, is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_operation_logs_merge_both_sources_without_truncating_at_fifty(self):
        now = timezone.now()
        content_type = ContentType.objects.get_for_model(User)
        base_custom = now - timedelta(minutes=120)
        base_django = now - timedelta(days=1)
        custom_ids = []
        for i in range(60):
            log = AdminOperationLog.objects.create(
                user=self.admin, action="create", resource_type="test",
                resource_id=i, resource_name=f"custom-{i}", detail={}, ip_address="127.0.0.1",
            )
            AdminOperationLog.objects.filter(pk=log.pk).update(created_at=base_custom + timedelta(minutes=i))
            custom_ids.append(log.pk)
        for i in range(60):
            log = LogEntry.objects.create(
                user=self.admin, content_type=content_type, object_id=str(i),
                object_repr=f"django-{i}", action_flag=1, change_message="create",
            )
            LogEntry.objects.filter(pk=log.pk).update(action_time=base_django + timedelta(minutes=i))

        response = self.client.get("/api/admin/operation-logs/")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["count"], 120)
        self.assertEqual(len(payload["results"]), 20)
        self.assertTrue(all(row["source"] == "vue_admin" for row in payload["results"]))
        self.assertEqual(payload["results"][0]["id"], f"custom_{custom_ids[-1]}")

        response = self.client.get("/api/admin/operation-logs/?page=3&page_size=25")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["count"], 120)
        self.assertEqual(len(payload["results"]), 25)
        self.assertTrue(all(row["source"] == "vue_admin" for row in payload["results"][:10]))
        self.assertTrue(all(row["source"] == "django_admin" for row in payload["results"][10:]))
        self.assertIn("page=4", payload["next"])
        self.assertIn("page=2", payload["previous"])

        response = self.client.get("/api/admin/operation-logs/?page=last&page_size=25")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(len(payload["results"]), 20)
        self.assertTrue(all(row["source"] == "django_admin" for row in payload["results"]))
        self.assertIsNone(payload["next"])

        for bad_page in ("0", "abc", "99"):
            response = self.client.get(f"/api/admin/operation-logs/?page={bad_page}")
            self.assertEqual(response.status_code, 404)

    def test_operation_logs_apply_action_and_resource_filters_to_both_sources(self):
        content_type = ContentType.objects.get_for_model(User)
        AdminOperationLog.objects.create(
            user=self.admin, action="create", resource_type="test", resource_name="custom-create")
        AdminOperationLog.objects.create(
            user=self.admin, action="delete", resource_type="test", resource_name="custom-delete")
        LogEntry.objects.create(
            user=self.admin, content_type=content_type, object_id="1", object_repr="django-create",
            action_flag=1, change_message="create")
        LogEntry.objects.create(
            user=self.admin, content_type=content_type, object_id="2", object_repr="django-update",
            action_flag=2, change_message="update")

        response = self.client.get("/api/admin/operation-logs/?action=create")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["count"], 2)
        self.assertEqual({row["source"] for row in payload["results"]}, {"vue_admin", "django_admin"})

        response = self.client.get("/api/admin/operation-logs/?resource_type=user")
        self.assertEqual(response.json()["count"], 2)

    def test_redis_delete_rate_limit_helper(self):
        client = RedisClient()
        with mock.patch.object(client, "is_available", return_value=False):
            self.assertFalse(client.delete_rate_limit("admin_login", "127.0.0.1"))
        client.redis_client = mock.Mock()
        with mock.patch.object(client, "is_available", return_value=True):
            self.assertTrue(client.delete_rate_limit("admin_login", "127.0.0.1"))
        client.redis_client.delete.assert_called_once_with("rate_limit:admin_login:127.0.0.1")
