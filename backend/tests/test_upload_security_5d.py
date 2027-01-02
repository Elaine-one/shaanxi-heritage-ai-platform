# -*- coding: utf-8 -*-
"""5D 上传安全回归：头像/论坛/创作图片真实解码、重编码与服务端命名。"""
import io
import tempfile
from pathlib import Path

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from heritage_api.models.creation import UserCreation
from heritage_api.models.user import UserProfile
from heritage_api.validators import reencode_image_upload


def png_bytes(color=(200, 30, 30)):
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (24, 24), (30, 120, 200)).save(buffer, format="JPEG")
    return buffer.getvalue()


def animated_gif_bytes(frame_sizes, color=(30, 90, 160)):
    """构造多帧 GIF；frame_sizes 为逐帧 (width, height)，GIF 支持变长帧。"""
    frames = [
        Image.new("RGB", size, (color[0] + i * 20 % 256, color[1], color[2]))
        for i, size in enumerate(frame_sizes)
    ]
    buffer = io.BytesIO()
    frames[0].save(
        buffer, format="GIF", save_all=True, append_images=frames[1:],
        duration=100, loop=0)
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

        with self.captureOnCommitCallbacks(execute=True):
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
        # 旧头像在数据库引用切换后（on_commit）删除
        self.assertFalse(profile.avatar.storage.exists(first_name))

    def test_avatar_clear_removes_file_after_reference_release(self):
        """清除头像：先解除引用提交，再删文件（on_commit）；不留悬空引用。"""
        upload_response = self.client.post(
            "/api/profile/upload-avatar/",
            {"avatar": self._avatar("photo.png", png_bytes((44, 22, 11)))},
            format="multipart",
        )
        self.assertEqual(upload_response.status_code, 200, upload_response.content)
        profile = UserProfile.objects.get(user=self.user)
        stored_name = profile.avatar.name
        self.assertTrue(profile.avatar.storage.exists(stored_name))

        with self.captureOnCommitCallbacks(execute=True):
            clear_response = self.client.post("/api/profile/clear-avatar/")
        self.assertEqual(clear_response.status_code, 200, clear_response.content)
        profile.refresh_from_db()
        self.assertFalse(profile.avatar)
        self.assertFalse(profile.avatar.storage.exists(stored_name))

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

    def _create_photo_creation(self):
        good_file = SimpleUploadedFile(
            "ok.png", png_bytes((5, 99, 10)), content_type="image/png")
        created = self.client.post(
            "/api/creations/",
            {"title": "更新测试作品", "description": "说明", "type": "photo",
             "tags": "[]", "media_file": good_file},
            format="multipart",
        )
        self.assertEqual(created.status_code, 201, created.content[:300])
        return UserCreation.objects.get(pk=created.json()["id"])

    def test_creation_update_rejects_fake_media_and_keeps_original(self):
        """PATCH 更新媒体与 create 同口径：假图 400 且原文件不被替换。"""
        creation = self._create_photo_creation()
        stored_name = creation.media_file.name

        fake = SimpleUploadedFile(
            "fake.png", b"<html>fake image</html>", content_type="image/png")
        response = self.client.patch(
            f"/api/creations/{creation.pk}/",
            {"media_file": fake},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400, response.content[:200])

        creation.refresh_from_db()
        self.assertEqual(creation.media_file.name, stored_name)
        self.assertTrue(creation.media_file.storage.exists(stored_name))

    def test_creation_update_reencodes_media_and_cleans_replaced_file(self):
        """PATCH 换图走真实解码重编码 + 服务端命名，被替换旧文件清理。"""
        creation = self._create_photo_creation()
        old_name = creation.media_file.name

        new_file = SimpleUploadedFile(
            "two.png", png_bytes((1, 2, 3)), content_type="image/png")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/creations/{creation.pk}/",
                {"media_file": new_file},
                format="multipart",
            )
        self.assertEqual(response.status_code, 200, response.content[:300])

        creation.refresh_from_db()
        self.assertNotEqual(creation.media_file.name, old_name)
        self.assertNotEqual(Path(creation.media_file.name).name, "two.png")
        with creation.media_file.open("rb") as handle:
            with Image.open(io.BytesIO(handle.read())) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.size, (32, 32))
        self.assertFalse(creation.media_file.storage.exists(old_name))

    def test_creation_update_type_change_cannot_bypass_image_reencode(self):
        """改 type 为 article 同时上传假图（HTML 冒充 .jpg）仍被真实解码拒绝。"""
        creation = self._create_photo_creation()

        fake = SimpleUploadedFile(
            "fake.jpg", b"<html>fake image</html>", content_type="image/jpeg")
        response = self.client.patch(
            f"/api/creations/{creation.pk}/",
            {"type": "article", "media_file": fake},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400, response.content[:200])

        # 图片扩展名上传到非 photo 类型同样强制重编码（article 附图不落原文）
        real = SimpleUploadedFile(
            "cover.png", png_bytes((2, 140, 90)), content_type="image/png")
        ok = self.client.patch(
            f"/api/creations/{creation.pk}/",
            {"type": "article", "media_file": real},
            format="multipart",
        )
        self.assertEqual(ok.status_code, 200, ok.content[:300])
        creation.refresh_from_db()
        self.assertEqual(creation.type, "article")
        with creation.media_file.open("rb") as handle:
            with Image.open(io.BytesIO(handle.read())) as image:
                self.assertEqual(image.format, "PNG")

    def test_creation_update_thumbnail_reencodes_and_none_clears_file(self):
        """PATCH 缩略图同样重编码；置空时同步清理旧文件，不留孤儿。"""
        creation = self._create_photo_creation()
        thumb = SimpleUploadedFile(
            "thumb.png", png_bytes((9, 8, 7)), content_type="image/png")
        response = self.client.patch(
            f"/api/creations/{creation.pk}/",
            {"thumbnail": thumb},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        creation.refresh_from_db()
        thumb_name = creation.thumbnail.name
        self.assertTrue(thumb_name.startswith("creation_thumbnails/"))
        with creation.thumbnail.open("rb") as handle:
            with Image.open(io.BytesIO(handle.read())) as image:
                self.assertEqual(image.format, "PNG")

        with self.captureOnCommitCallbacks(execute=True):
            cleared = self.client.patch(
            f"/api/creations/{creation.pk}/",
            {"thumbnail": None},
            format="json",
        )
        self.assertEqual(cleared.status_code, 200, cleared.content[:300])
        creation.refresh_from_db()
        self.assertFalse(creation.thumbnail)
        self.assertFalse(creation.thumbnail.storage.exists(thumb_name))


class AnimationPixelBudgetTests(TestCase):
    """动图逐帧与累计像素预算（认证用户资源耗尽面收敛）。"""

    def _reencode(self, data):
        upload = SimpleUploadedFile("anim.gif", data, content_type="image/gif")
        return reencode_image_upload(
            upload,
            allowed_extensions={"gif"},
            allowed_formats={"GIF"},
            max_bytes=5 * 1024 * 1024,
            max_pixels=1000,
            keep_animation=True,
        )

    def test_single_frame_over_budget_rejected(self):
        # PIL 的 GIF 逐帧迭代统一为首帧画布尺寸，因此单帧超限由进入循环前的
        # 首帧校验拒绝（循环内逐帧检查作为其他格式的防御性兜底）。
        with self.assertRaisesMessage(ValueError, "图片像素尺寸超限"):
            self._reencode(animated_gif_bytes([(40, 40), (40, 40)]))

    def test_accumulated_frames_over_budget_rejected(self):
        # 每帧 30x30=900 ≤ 1000，累计 5 帧 4500 > 4×1000 被拒
        with self.assertRaisesMessage(ValueError, "图片像素尺寸超限"):
            self._reencode(animated_gif_bytes([(30, 30)] * 5))

    def test_legitimate_animation_still_reencoded_with_frames(self):
        data, ext = self._reencode(animated_gif_bytes([(20, 20), (20, 20)]))
        self.assertEqual(ext, "gif")
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(getattr(image, "n_frames", 1), 2)
