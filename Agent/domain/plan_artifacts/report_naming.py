# -*- coding: utf-8 -*-
"""报告下载/归档文件名与北京归日规则（纯领域命名 helper）。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

__all__ = ["beijing_date_text", "report_title_slug", "report_display_basename"]

_TITLE_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_TITLE_LIMIT = 60


def beijing_date_text(created_at: str) -> str:
    """保存时刻的北京日期（``YYYY-MM-DD``；解析失败回退当前时刻，仍按北京时间输出）。"""
    try:
        moment = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        moment = datetime.utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def report_title_slug(title: str) -> str:
    """报告标题 → 文件名安全片段（净化规则与下载名同源单一实现）。"""
    clean = _TITLE_FORBIDDEN.sub("_", str(title or ""))
    clean = " ".join(clean.split()).strip(" ._")[:_TITLE_LIMIT]
    return clean or "非遗旅行攻略"


def report_display_basename(*, title: str, created_at: str,
                            report_version: int | None) -> str:
    """统一显示文件名词干：``标题_YYYY-MM-DD_V版本.html``（下载名与归档键
    共用；归档键在其上恒追加 artifact 后缀，见 ``report_archive_object_key``）。"""
    date_text = beijing_date_text(created_at)
    stem = f"{report_title_slug(title)}_{date_text}"
    if report_version is not None:
        stem = f"{stem}_V{int(report_version)}"
    return f"{stem}.html"
