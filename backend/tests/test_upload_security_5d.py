# -*- coding: utf-8 -*-
"""5D 上传安全回归：头像/论坛/创作图片真实解码、重编码与服务端命名。"""
import io
import tempfile

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from heritage_api.models.user import UserProfile


def png_bytes(color=(200, 30, 30)):
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (24, 24), (30, 120, 200)).save(buffer, format="JPEG")
    return buffer.getvalue()


class UploadSecurityTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.mkdtemp(prefix="heritage-5d-media-")
        self.override = override_settings(MEDIA_ROOT=self.media_dir)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.user = User.objects.create_user(
            username="upload-5d", password="test-only-pass")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _avatar(self, name, content, content_type="image/png"):
        return SimpleUploadedFile(name, content, content_type=content_type)

    def test_avatar_rejects_html_svg_fake_and_oversized_without_saving(self):
        cases = [
            ("evil.html", b"<script>alert(1)</script>", "text/html"),
            ("evil.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", "image/svg+xml"),
            ("fake.png", b"<html><script>alert(1)</script></html>", "image/png"),
            ("big.png", b"0" * (5 * 1024 * 1024 + 1), "image/png"),
        ]
        for name, content, ctype in cases:
            with self.subTest(name=name):
                response = self.client.post(
                    "/api/profile/upload-avatar/",
                    {"avatar": self._avatar(name, content, ctype)},
                    format="multipart",
                )
                self.assertEqual(response.status_code, 400, response.content[:200])
        profile = UserProfile.objects.get(user=self.user)
        self.assertFalse(profile.avatar)

    def test_avatar_reencodes_and_replaces_old_file(self):
        response = self.client.post(
            "/api/profile/upload-avatar/",
            {"avatar": self._avatar("photo.png", png_bytes() + b"<script>x</script>")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)
        profile = UserProfile.objects.get(user=self.user)
        first_name = profile.avatar.name
        self.assertTrue(first_name.startswith("user_avatars/"))
        self.assertTrue(first_name.endswith(".png"))
        with profile.avatar.open("rb") as handle:
            stored = handle.read()
        self.assertNotIn(b"<script", stored)
        with Image.open(io.BytesIO(stored)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (32, 32))

        response = self.client.post(
            "/api/profile/upload-avatar/",
            {"avatar": self._avatar("photo.jpg", jpeg_bytes(), "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content)
        profile.refresh_from_db()
        self.assertTrue(profile.avatar.name.startswith("user_avatars/"))
        self.assertTrue(profile.avatar.name.endswith(".jpg"))
        self.assertNotEqual(profile.avatar.name, first_name)
        self.assertFalse(profile.avatar.storage.exists(first_name))

    def test_forum_upload_rejects_fake_image_and_accepts_real_png(self):
        bad = self.client.post(
            "/api/forum/upload/image/",
            {"image": self._avatar("fake.png", b"<html>not image</html>")},
            format="multipart",
        )
        self.assertEqual(bad.status_code, 400, bad.content[:200])
        good = self.client.post(
            "/api/forum/upload/image/",
            {"image": self._avatar("ok.png", png_bytes((10, 20, 30)))},
            format="multipart",
        )
        self.assertEqual(good.status_code, 200, good.content[:200])
        payload = good.json()
        self.assertTrue(payload["filename"].startswith("forum_images/"))
        self.assertTrue(payload["filename"].endswith(".png"))

    def test_creation_photo_rejects_fake_png_and_accepts_real_image(self):
        fake = SimpleUploadedFile("fake.png", b"<html>x</html>", content_type="image/png")
        bad = self.client.post(
            "/api/creations/",
            {"title": "假图", "description": "说明", "type": "photo", "tags": "[]", "media_file": fake},
            format="multipart",
        )
        self.assertEqual(bad.status_code, 400, bad.content[:200])
        good_file = SimpleUploadedFile("ok.png", png_bytes((5, 99, 10)), content_type="image/png")
        good = self.client.post(
            "/api/creations/",
            {"title": "真图", "description": "说明", "type": "photo", "tags": "[]", "media_file": good_file},
            format="multipart",
        )
        self.assertEqual(good.status_code, 201, good.content[:300])
        self.assertTrue(good.json()["media_file"].endswith(".png"))
