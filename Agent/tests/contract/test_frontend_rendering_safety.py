# -*- coding: utf-8 -*-
"""B07-C18 前端渲染安全与呈现契约（静态断言，无浏览器依赖）。

锁定 C18.1 第 7 条（Markdown 安全渲染 + 超长回答折叠）与 D-3 候选卡
呈现的前端表面约束，防止回退：

1. ``agent-workbench.html`` 与 ``profile.html`` 引入既有本地 sanitizer.js；
2. 两处活跃 marked 渲染站点（``agent-workbench.js`` /
   ``user/compact-planning.js``）必经 ``Sanitizer.sanitizeRichHTML``
   白名单净化（marked 9.x 已移除内置 sanitize，原始 HTML 透传）；
3. ``planning-draft.js`` 候选卡渲染 ``transit_options``（payload v3
   交通可达性服务端事实），``MODE_LABELS`` 与服务端
   KNOWN_TRANSPORT_MODES 五值对齐，缺失数据占位呈现不编造；
4. 超长回答折叠（C18 D-7）已撤销：两入口都不得再有折叠函数与折叠态
   样式——本项目不暴露隐藏推理，没有可折叠的「思考过程」。
5. profile 隐藏区重新可见时会触发简略对话的输入框重测；交通方式缺失时
   候选交通行不会以冒号开头。
6. 两入口对话外壳同款：同一组头像变量（用户头像同源、助手头像同一
   占位口子）、同为圆角自增高输入区，高度上限脚本与 CSS 同值。

文件路径以测试文件位置反推仓库根，不依赖工作目录。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND = REPO_ROOT / "frontend"

WORKBENCH_HTML = FRONTEND / "pages" / "agent-workbench.html"
PROFILE_HTML = FRONTEND / "pages" / "profile.html"
WORKBENCH_JS = FRONTEND / "js" / "pages" / "agent-workbench.js"
COMPACT_JS = FRONTEND / "js" / "pages" / "user" / "compact-planning.js"
PLANNING_JS = FRONTEND / "js" / "pages" / "planning-draft.js"
WORKBENCH_CSS = FRONTEND / "css" / "pages" / "agent-workbench.css"
COMPACT_CSS = FRONTEND / "css" / "agent" / "compact-planning.css"
PROFILE_JS = FRONTEND / "js" / "pages" / "user" / "profile.js"
ASSISTANT_MD = FRONTEND / "lib" / "assistant-markdown.js"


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


# ── D-2：Markdown 安全渲染 ────────────────────────────────────────────────


def test_markdown_pages_load_local_sanitizer():
    for path in (WORKBENCH_HTML, PROFILE_HTML):
        source = _read(path)
        assert "js/core/sanitizer.js" in source, (
            f"{path.name} 未引入既有本地 sanitizer.js（C18 D-2：marked "
            "渲染必须经白名单净化，复用 index/forum 既有组件）"
        )


def test_markdown_rendering_sites_pass_through_sanitizer():
    """P4：marked→sanitize 管线收敛到 lib/assistant-markdown.js 单站点。

    ``paint()`` 是唯一的白名单净化点（marked.parse → Sanitizer.
    sanitizeRichHTML → innerHTML）；两页与两个 HTML 都必须经
    ``window.AssistantMarkdown`` 渲染，页面内不得再自建裸 marked→innerHTML。
    """
    lib = _read(ASSISTANT_MD)
    assert "marked.parse" in lib, "渲染管线缺既有 marked"
    assert re.search(r"sanitizeRichHTML\(\s*marked\.parse\(", lib), (
        "lib 的 marked 渲染未经 Sanitizer.sanitizeRichHTML 白名单净化（C18 D-2）"
    )
    for line in lib.splitlines():
        if ".innerHTML" in line and "marked.parse" in line:
            assert "sanitizeRichHTML" in line, (
                f"lib 存在裸 marked→innerHTML 行：{line.strip()}"
            )
    for path in (WORKBENCH_HTML, PROFILE_HTML):
        assert "lib/assistant-markdown.js" in _read(path), (
            f"{path.name} 未引入统一渲染管线（P4）"
        )
    for path in (WORKBENCH_JS, COMPACT_JS):
        source = _read(path)
        assert "window.AssistantMarkdown" in source, (
            f"{path.name} 未经 window.AssistantMarkdown 渲染"
        )
        for line in source.splitlines():
            if ".innerHTML" in line and "marked.parse" in line:
                raise AssertionError(
                    f"{path.name} 出现页面自建的裸 marked→innerHTML 行："
                    f"{line.strip()}"
                )


def test_markdown_rendering_degrades_to_text_without_sanitizer():
    """依赖缺失时必须降级 textContent，不得裸 innerHTML 透传（D-2）。

    P4：降级守卫在 lib 的 paint() 内（marked/Sanitizer 任一缺失 →
    textContent）；两页在 AssistantMarkdown 缺失时同样降级 textContent。
    """
    lib = _read(ASSISTANT_MD)
    assert "marked" in lib and "Sanitizer" in lib, (
        "lib 渲染站点未探测 marked/Sanitizer 可用性（降级守卫缺失）"
    )
    assert "textContent" in lib, "lib 缺依赖缺失时的 textContent 降级路径"
    for path in (WORKBENCH_JS, COMPACT_JS):
        source = _read(path)
        assert "window.AssistantMarkdown" in source, (
            f"{path.name} 渲染分支未探测 AssistantMarkdown 可用性"
        )
        assert "textContent" in source, (
            f"{path.name} 缺管线缺失时的 textContent 降级路径"
        )


# ── D-3：候选行程交通可达性呈现 ──────────────────────────────────────────


def test_planning_candidate_renders_transit_options():
    source = _read(PLANNING_JS)
    # B07-C31 把候选块的构造搬到 buildCandidateBox（与挂载点分离），断言跟着
    # 构造体走，另补一条「挂载点确实调用构造」的守卫——否则构造体哪天成了
    # 死代码，本测试仍然全绿。B07-C32 撤掉草稿条后挂载点只剩右栏快照。
    render_body = _extract_function(source, "buildCandidateBox")
    assert "transit_options" in render_body, (
        "buildCandidateBox 未渲染 transit_options（payload v3 交通可达性，"
        "C18 D-3）"
    )
    option_body = _extract_function(source, "formatTransitOption")
    for field in ("reachable", "estimated_minutes", "information_status"):
        assert field in option_body, f"候选交通卡缺字段 {field} 的呈现"
    assert "交通可达性信息待生成" in render_body, (
        "缺失数据必须占位呈现，不得编造"
    )
    assert "buildCandidateBox()" in _extract_function(source, "renderSnapshot"), (
        "renderSnapshot 未挂载 buildCandidateBox（构造体成了死代码）"
    )


def test_mode_labels_align_with_server_known_transport_modes():
    """前端 MODE_LABELS 与服务端 KNOWN_TRANSPORT_MODES 五值对齐。"""
    source = _read(PLANNING_JS)
    for key in ("self_driving:", "public_transport:", "charter:",
                "walking_transfer:", "high_speed_rail:"):
        assert key in source, (
            f"MODE_LABELS 缺服务端已知模式键 {key}（未知模式将显示英文"
            "原值，C18 D-3 词表扩展）"
        )


# ── C19 后续：撤销 D-7 回答折叠、两入口对话外壳同款 ──────────────────────


def test_answer_collapse_removed_from_both_entries():
    """撤销 C18 D-7：回答不折叠。

    本项目的对外事件契约不暴露隐藏推理（见 test_events.py 的
    test_no_hidden_reasoning_semantics 与正式规格「progress 绝不能是
    hidden reasoning」），前端没有可折叠的「思考过程」，被折叠的只能是
    用户要读的答案本身。当初加它是为了控制整页长度，而消息区已改为框内
    滚动，该理由不再成立。钉住撤销结果，防止回退。
    """
    for path, css in ((WORKBENCH_JS, WORKBENCH_CSS), (COMPACT_JS, COMPACT_CSS)):
        assert "applyLongAnswerCollapse" not in _read(path), (
            f"{path.name} 又出现了回答折叠函数"
        )
        assert "is-collapsed" not in _read(css), f"{css.name} 又出现了折叠态样式"


def test_entries_remeasure_composer_after_profile_tab_becomes_visible():
    """隐藏态测不出高度（scrollHeight 为 0）：切到规划 tab 后必须重测输入框。"""
    profile = _read(PROFILE_JS)
    compact = _read(COMPACT_JS)
    assert "profile:sectionchange" in profile, "profile tab 切换未派发可见性事件"
    assert "profile:sectionchange" in compact, "简略对话未监听 profile 可见性事件"
    assert "requestAnimationFrame(autosizeInput)" in compact, (
        "简略对话未在可见后的渲染帧重测输入框高度"
    )


def test_both_entries_share_the_same_avatar_variables():
    """两入口取同一组头像变量：用户头像同源，助手头像同一占位口子。"""
    for css in (WORKBENCH_CSS, COMPACT_CSS):
        stylesheet = _read(css)
        assert "var(--ph-user-avatar" in stylesheet, f"{css.name} 未取用户头像变量"
        assert "var(--ph-assistant-avatar" in stylesheet, f"{css.name} 未留助手头像变量"
    auth = _read(FRONTEND / "js" / "core" / "auth.js")
    assert "--ph-user-avatar" in auth and "--ph-user-initial" in auth, (
        "auth.js 未发布头像变量——工作台没有 .user-icon，头像解析必须与"
        "元素渲染解耦，否则完整版拿不到真实头像"
    )


def test_both_entries_use_round_autogrow_composer():
    """两个入口的输入区同为「单行起 + 随输入增高 + 圆角容器」。"""
    for markup, script, css in (
        (WORKBENCH_HTML, WORKBENCH_JS, WORKBENCH_CSS),
        (PROFILE_HTML, COMPACT_JS, COMPACT_CSS),
    ):
        assert 'rows="1"' in _read(markup), f"{markup.name} 输入框未改为单行起"
        source = _read(script)
        assert "autosizeInput" in source, f"{script.name} 缺输入框自增高"
        assert "INPUT_MAX_HEIGHT = 168" in source, f"{script.name} 缺高度上限"
        assert "max-height: 168px" in _read(css), (
            f"{css.name} 的高度上限与脚本不一致（脚本按 INPUT_MAX_HEIGHT 截断，"
            "CSS 必须同值，否则要么提前出滚动条、要么永远不出）"
        )


def test_send_buttons_are_icon_only_and_js_does_not_write_text_into_them():
    """发送键已无文字节点：任何往键内取 span 写文案的代码都会取到 null。

    两入口的忙/闲切换只应换图标。工作台曾残留
    ``elements.send.querySelector('span').textContent = ...``——把发送键改成
    圆形图标钮后该表达式为 null，首次发送即 TypeError。
    """
    button = re.search(r'<button id="send-button".*?</button>',
                       _read(WORKBENCH_HTML), re.S)
    assert button, "工作台缺发送键"
    assert "<span" not in button.group(0), "工作台发送键应只含图标，不含文字节点"
    workbench_js = _read(WORKBENCH_JS)
    assert "querySelector('span')" not in workbench_js, (
        "工作台 JS 仍在取发送键内的 span 写文案"
    )
    # B07-C19.1 #6：发送键由「忙/闲」两态扩为三态（send/waiting/stop，
    # 取消与发送合并成同一颗钮），图标改由 replaceChildren 重建——断言随
    # 实现形态更新，约束不变：只换图标，绝不往键内写文字。
    assert "elements.send.replaceChildren(icon)" in workbench_js, (
        "工作台忙/闲/停止三态应只重建发送键的图标节点"
    )
    compact_button = re.search(r'<button class="planning-compact-send".*?</button>',
                              _read(PROFILE_HTML), re.S)
    assert compact_button and "<span" not in compact_button.group(0), (
        "简略入口发送键应只含图标，不含文字节点"
    )
    assert "querySelector('span')" not in _read(COMPACT_JS), (
        "简略入口 JS 仍在取发送键内的 span 写文案"
    )


def test_transit_note_without_mode_has_no_leading_colon():
    """transport_mode 缺失、仅有 note 时仍应显示自然文本。"""
    source = _read(PLANNING_JS)
    assert "function formatTransitOption(option)" in source
    assert "text ? text + '：' + option.note : option.note" in source, (
        "交通备注必须在没有前置事实时直接显示，不得产生前导冒号"
    )
