"""已保存报告的唯一下载名称：保存时间（北京时间）加报告主题。"""
import re
from datetime import datetime, timedelta, timezone


def artifact_download_filename(artifact):
    title = str((artifact.metadata or {}).get("title") or "非遗旅行攻略")
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', '_', title)
    title = ' '.join(title.split()).strip(' ._')[:90] or "非遗旅行攻略"
    try:
        stamp = datetime.fromisoformat(str(artifact.created_at).replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        prefix = stamp.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d_%H-%M-%S')
    except (ValueError, TypeError):
        prefix = '时间未知'
    return f'{prefix}_{title}.html'
