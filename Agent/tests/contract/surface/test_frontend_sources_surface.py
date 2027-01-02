# -*- coding: utf-8 -*-
""" 来源引用（``sources``）前端表面契约（静态断言，无浏览器依赖）。

锁定「对话 Run 流来源引用」的前端表面约束，防止回退：

1. ``agent-workbench.js`` 注册 ``sources`` 命名帧监听（onSources 契约）；
2. 来源 chips 渲染（``renderSourceChips`` 函数体， 修订：折叠行 → 底部
 chips）只经 createElement/createTextNode，零 innerHTML/document.write/
 insertAdjacentHTML；
3. 渲染字段不含分数（score）与内部定位（doc_id/chunk_id）——仅项目名称
 与来源类型； chips 修订后取消 heritage_id 兜底（无标题条目只显示
 来源类型，内部编号一律不上界面）；
4. 生成 Run 链（``planning-draft.js``/``user/compact-planning.js``）不注册
 sources 监听——后端生成 Run 不经 binding 不投影（未知事件忽略即可，
 不加死监听）；
5. chips 样式存在且空容器默认隐藏（``.sources-box:empty``）。

文件路径以测试文件位置反推仓库根，不依赖工作目录。
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
FRONTEND = REPO_ROOT / "frontend"

WORKBENCH_JS = FRONTEND / "js" / "pages" / "agent-workbench.js"
PLANNING_JS = FRONTEND / "js" / "pages" / "planning-draft.js"
COMPACT_JS = FRONTEND / "js" / "pages" / "user" / "compact-planning.js"
WORKBENCH_CSS = FRONTEND / "css" / "pages" / "agent-workbench.css"


def _read(path: Path) -> str:
    assert path.exists(), f"受控前端文件缺失：{path}"
    return path.read_text(encoding="utf-8")


def _extract_function(source: str, name: str) -> str:
    """按函数名提取 function 声明起的函数体片段（到下一个顶层 function）。"""
    marker = f"function {name}("
    start = source.index(marker)
    nxt = source.find("\n        function ", start + len(marker))
    if nxt == -1:
        nxt = source.find("\n    function ", start + len(marker))
    return source[start:nxt] if nxt != -1 else source[start:]


def test_workbench_registers_sources_listener():
    source = _read(WORKBENCH_JS)
    named = ("source.addEventListener('sources'" in source
             or ("bind('sources'" in source
                 and "activeSource.addEventListener(type" in source))
    assert named, "agent-workbench.js 未注册 sources 命名帧监听"
    assert "handlers.onSources?.(payload)" in source, (
        "openRunStream sources 处理器未派发到 onSources"
    )
    assert "onSources" in source, "openRunStream 处理器契约缺 onSources"
    assert "onSources/onDone" in source.replace(
        "onDelta/onProgress/onSources/onDone", "onSources/onDone"
    ), "处理器契约注释未同步 sources"


def test_source_chips_use_only_create_and_text_nodes():
    source = _read(WORKBENCH_JS)
    body = _extract_function(source, "renderSourceChips")
    for banned in (".innerHTML", "document.write", "insertAdjacentHTML"):
        assert banned not in body, (
            f"renderSourceChips 出现 {banned}：来源 chips 只允许 "
            "createElement/createTextNode 渲染"
        )
    assert "createElement" in body and "createTextNode" in body


def test_source_chips_render_no_score_or_internal_location():
    source = _read(WORKBENCH_JS)
    body = _extract_function(source, "renderSourceChips")
    for banned_field in ("score", "doc_id", "chunk_id", "corpus_id",
                         "revision_id", "provenance", "content", "heritage_id"):
        assert banned_field not in body, (
            f"来源 chips 渲染引用了 {banned_field}：仅项目名称与来源类型"
            "可展示，分数与内部定位不得透出（P4 起不再以 heritage_id 兜底）"
        )
    assert "title" in body and "source_type" in body


def test_generation_run_chains_do_not_listen_sources():
    for path in (PLANNING_JS, COMPACT_JS):
        source = _read(path)
        assert "addEventListener('sources'" not in source, (
            f"{path.name} 注册了 sources 监听：生成 Run 不经 binding 不投影"
            "sources（后端口径），前端不加死监听"
        )


def test_source_chip_styles_present_and_empty_hidden():
    source = _read(WORKBENCH_CSS)
    assert ".source-chip" in source, "来源 chips 样式缺失"
    assert ".sources-box:empty" in source, "空来源容器未默认隐藏"
