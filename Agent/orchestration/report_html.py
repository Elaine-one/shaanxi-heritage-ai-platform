# -*- coding: utf-8 -*-
"""模型报告 Markdown 的安全渲染辅助（转义、列表补空行、裸 URL 与图片过滤）。"""
from __future__ import annotations

import html as html_lib
import re

import markdown


_MARKDOWN_EXTENSIONS = ["tables", "fenced_code", "sane_lists"]
_UNSAFE_URL = re.compile(r"""(href|src)\s*=\s*(["'])\s*(?:javascript|data|vbscript):[^"']*\2""",
                         re.IGNORECASE)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)

_LIST_ITEM_LINE = re.compile(r"^\s{0,3}(?:[-*+]|\d{1,9}\.)\s+")
_FENCE_LINE = re.compile(r"^\s*```")
_TAG_SPLIT = re.compile(r"(<[^>]+>)")
#: URL 只认 RFC3986 ASCII 字符；紧贴的中文正文（无空格）不算 URL 的一部分。
_BARE_URL_TOKEN = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.IGNORECASE)
_URL_ENTITY_TAIL = re.compile(r"(?:&(?:amp|lt|gt|quot|#39);)+$")
#: URL 尾部不该进入链接的标点（中文收尾括号等不可能是 URL 的一部分）。
_URL_TRAILING_PUNCT = ".,;:!?、。！？；：）】」》〉”’…"


def _ensure_list_breaks(text: str) -> str:
    """在普通段落/加粗标题行与紧随的列表行之间补空行。

    模型正文常把「**小标题**」下一行直接写列表，Python-Markdown 会把列表
    当作段落延续行渲染成纯文本；插入空行让 `-/*/1.` 正常生成
    ``<ul>/<ol>``。表格后紧跟列表时也补空行，避免列表被吸进表格；
    引用行、标题行、代码围栏与已有空行不动。
    """
    lines = str(text or "").splitlines()
    out: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE_LINE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        if (not in_fence and _LIST_ITEM_LINE.match(line) and out
                and out[-1].strip()
                and not _LIST_ITEM_LINE.match(out[-1])
                and not out[-1].lstrip().startswith((">", "#", "    ", "\t"))):
            out.append("")
        out.append(line)
    return "\n".join(out)


def _linkify_bare_urls(rendered: str) -> str:
    """把正文文本节点里的裸 http(s) URL 转成可点击 <a>。

    只处理标签之间的文本（不碰已有 href/代码块）；尾部标点与转义实体
    不进入链接；以 ``...``/``…`` 结尾的 URL 属于被硬截断的地址，渲染层
    无法还原完整记录，保留原文不加链接（不伪造目标）。
    """
    parts = _TAG_SPLIT.split(rendered)
    skip_depth = 0
    for index, part in enumerate(parts):
        if index % 2:
            lowered = part.lower()
            if lowered.startswith(("<pre", "<code")) and not lowered.endswith("/>"):
                skip_depth += 1
            elif lowered.startswith(("</pre", "</code")) and skip_depth:
                skip_depth -= 1
            continue
        if skip_depth:
            continue

        def _replace(match: re.Match) -> str:
            url = match.group(0)
            if url.endswith(("...", "…")):
                # 被硬截断的 URL：渲染层无法还原完整记录，保留原文不加
                # 链接（不伪造目标）。
                return match.group(0)
            trail = ""
            entity = _URL_ENTITY_TAIL.search(url)
            if entity:
                trail, url = url[entity.start():], url[:entity.start()]
            while url and url[-1] in _URL_TRAILING_PUNCT:
                trail, url = url[-1] + trail, url[:-1]
            while url.endswith(")") and url.count("(") < url.count(")"):
                trail, url = ")" + trail, url[:-1]
            href = html_lib.escape(url.replace("&amp;", "&"), quote=True)
            return (f'<a href="{href}" target="_blank" rel="noopener noreferrer">'
                    f'{url}</a>{trail}')

        parts[index] = _BARE_URL_TOKEN.sub(_replace, part)
    return "".join(parts)


def _markdown_html(text: str) -> str:
    # 先转义原始 `<`，避免模型正文里的 HTML 标签直接进入 artifact；Markdown
    # 自身的强调/列表/表格仍正常生成。图片会引入外部资源，直接移除；
    # 裸 URL 在标签文本节点内补成可点击链接。
    escaped = str(text or "").replace("<", "&lt;")
    rendered = markdown.markdown(_ensure_list_breaks(escaped),
                                 extensions=_MARKDOWN_EXTENSIONS)
    rendered = _IMG_TAG.sub("", rendered)
    rendered = _linkify_bare_urls(rendered)
    return _UNSAFE_URL.sub(r'\1="about:blank"', rendered)

