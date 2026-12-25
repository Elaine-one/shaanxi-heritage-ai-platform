# -*- coding: utf-8 -*-
"""上传内容校验：以实际解码结果为准，不信任客户端扩展名/MIME。"""
from __future__ import annotations

import io
import uuid
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image, ImageSequence, UnidentifiedImageError

ALLOWED_AVATAR_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "webp"})
ALLOWED_AVATAR_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
ALLOWED_UPLOAD_IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "gif", "webp"})
ALLOWED_UPLOAD_IMAGE_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP"})
MAX_AVATAR_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_AVATAR_PIXELS = 4096 * 4096
MAX_IMAGE_PIXELS = 4096 * 4096
MAX_ANIMATION_FRAMES = 200
# 动图所有帧转 RGBA 后全部驻留内存：单帧受 max_pixels 限制，累计像素
# 再按 max_pixels 的倍数收紧，防止多帧大尺寸 GIF 放大认证用户的内存占用。
MAX_ANIMATION_TOTAL_PIXELS_RATIO = 4


def reencode_image_upload(
    upload,
    *,
    allowed_extensions,
    allowed_formats,
    max_bytes: int,
    max_pixels: int,
    keep_animation: bool = True,
    max_size_label: str = "5MB",
) -> tuple[bytes, str]:
    """校验真实图片像素/格式/大小并重编码，返回 ``(bytes, ext)``。

    不信任客户端扩展名、MIME 或尾随数据；输出仅 JPEG/PNG（GIF 保持动画
    时仍输出 GIF，但每一帧都重新编码）。异常统一转 ``ValueError``，由
    调用方返回 400，不落盘。
    """
    filename = str(getattr(upload, "name", "") or "")
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix not in allowed_extensions:
        raise ValueError("不支持的文件类型")
    if getattr(upload, "size", 0) > max_bytes:
        raise ValueError(f"文件大小不能超过{max_size_label}")
    try:
        raw = upload.read()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("文件读取失败") from exc
    if not raw:
        raise ValueError("文件为空")
    if len(raw) > max_bytes:
        raise ValueError(f"文件大小不能超过{max_size_label}")

    try:
        with Image.open(io.BytesIO(raw)) as image:
            image_format = (image.format or "").upper()
            if image_format not in allowed_formats:
                raise ValueError("不支持的文件类型")
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > max_pixels:
                raise ValueError("图片像素尺寸超限")
            buffer = io.BytesIO()
            if image_format == "GIF" and keep_animation and getattr(image, "n_frames", 1) > 1:
                frames = []
                durations = []
                total_pixels = 0
                for index, frame in enumerate(ImageSequence.Iterator(image)):
                    if index >= MAX_ANIMATION_FRAMES:
                        raise ValueError("动图帧数过多")
                    frame.load()
                    fw, fh = frame.size
                    if fw <= 0 or fh <= 0 or fw * fh > max_pixels:
                        raise ValueError("图片像素尺寸超限")
                    total_pixels += fw * fh
                    if total_pixels > max_pixels * MAX_ANIMATION_TOTAL_PIXELS_RATIO:
                        raise ValueError("图片像素尺寸超限")
                    frames.append(frame.convert("RGBA"))
                    durations.append(int(image.info.get("duration", 100) or 100))
                frames[0].save(
                    buffer, format="GIF", save_all=True, append_images=frames[1:],
                    duration=durations, loop=int(image.info.get("loop", 0) or 0),
                    optimize=False, disposal=2,
                )
                return buffer.getvalue(), "gif"
            image.load()
            if image_format == "JPEG":
                out_format, out_ext = "JPEG", "jpg"
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                if image.mode == "L":
                    image = image.convert("RGB")
            elif image_format == "GIF":
                out_format, out_ext = "GIF", "gif"
                if image.mode not in ("P", "L", "RGB", "RGBA"):
                    image = image.convert("RGBA")
            else:
                out_format, out_ext = "PNG", "png"
                if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                    image = image.convert("RGBA")
            image.save(buffer, format=out_format, optimize=True)
            return buffer.getvalue(), out_ext
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("文件不是有效图片") from exc


def validate_image_upload(
    upload,
    *,
    allowed_extensions,
    allowed_formats,
    max_bytes: int,
    max_pixels: int,
    prefix: str,
    keep_animation: bool = True,
    max_size_label: str = "5MB",
) -> str:
    data, ext = reencode_image_upload(
        upload,
        allowed_extensions=allowed_extensions,
        allowed_formats=allowed_formats,
        max_bytes=max_bytes,
        max_pixels=max_pixels,
        keep_animation=keep_animation,
        max_size_label=max_size_label,
    )
    return default_storage.save(
        f"{prefix}/{uuid.uuid4().hex}.{ext}", ContentFile(data))


def validate_avatar_upload(upload) -> str:
    """校验并重编码头像，返回存储层相对名称（``user_avatars/...``）。"""
    return validate_image_upload(
        upload,
        allowed_extensions=ALLOWED_AVATAR_EXTENSIONS,
        allowed_formats=ALLOWED_AVATAR_FORMATS,
        max_bytes=MAX_AVATAR_BYTES,
        max_pixels=MAX_AVATAR_PIXELS,
        prefix="user_avatars",
        keep_animation=False,
    )


def validate_forum_image_upload(upload) -> str:
    """论坛图片上传：真实解码 + 重编码；保留 GIF 动画但逐帧重编码。"""
    try:
        return validate_image_upload(
            upload,
            allowed_extensions=ALLOWED_UPLOAD_IMAGE_EXTENSIONS,
            allowed_formats=ALLOWED_UPLOAD_IMAGE_FORMATS,
            max_bytes=MAX_IMAGE_BYTES,
            max_pixels=MAX_IMAGE_PIXELS,
            prefix="forum_images",
            keep_animation=True,
        )
    except ValueError as exc:
        # 兼容既有论坛接口的 400 文案，不把内部异常直接抛出。
        raise ValueError(str(exc)) from exc
