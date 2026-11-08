# -*- coding: utf-8 -*-
"""B07-C10.2 规划前端表面契约（静态断言，无浏览器依赖）。

锁定「规划输入统一走主对话入口」的前端表面约束，防止后续改动回退：

1. ``planning-draft.js`` 不再有面板内第二自由输入框（chatInput/chatSend
   已删除），且暴露 ``proposeFromText``/``hasDraft`` 受控接管 API；
2. 建议卡/收藏/草稿/服务端错误的渲染只经 createElement/textContent
   （``planning-draft.js`` 零 ``innerHTML`` 赋值）；
3. workbench HTML 无遗留 ``ph-plan-chat`` 输入区，规划面板容器仍挂载；
4. ``agent-workbench.js`` 的主输入发送分流必须先问 ``hasDraft()`` 并调用
   ``proposeFromText``；
5. 三个关键 JS 文件零旧链路 ``/api/agent/`` 引用（同源 ``/api/v1`` 唯一）。

B07-C19 追加：个人中心简略入口为**纯对话**（无面板、无接管分支），完整
工作台是独立整页（无站点 header/nav/footer、高度不寄生外壳）、卡片一次
一张、草稿界面只在右栏快照（B07-C32 起；此前是对话面板顶部的草稿条）。

文件路径以测试文件位置反推仓库根，不依赖工作目录。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND = REPO_ROOT / "frontend"

PLANNING_JS = FRONTEND / "js" / "pages" / "planning-draft.js"
WORKBENCH_JS = FRONTEND / "js" / "pages" / "agent-workbench.js"
COMPACT_JS = FRONTEND / "js" / "pages" / "user" / "compact-planning.js"
NOTICE_COPY_JS = FRONTEND / "js" / "shared" / "notice-copy.js"
WORKBENCH_HTML = FRONTEND / "pages" / "agent-workbench.html"
PROFILE_HTML = FRONTEND / "pages" / "profile.html"
PLANNING_CSS = FRONTEND / "css" / "pages" / "planning-draft.css"


def _read(path: Path) -> str:
    assert path.exists(), f"受控前端文件缺失：{path}"
    return path.read_text(encoding="utf-8")


def test_panel_js_has_no_second_free_input():
    source = _read(PLANNING_JS)
    assert "nodes.chatInput" not in source, (
        "planning-draft.js 仍注册面板内自由输入框（应已删除，"
        "规划输入统一走主对话输入框）"
    )
    assert "nodes.chatSend" not in source, (
        "planning-draft.js 仍注册面板内发送按钮（应已删除）"
    )
    assert "updateChatControls" not in source, (
        "planning-draft.js 仍保留面板输入框的控制逻辑（应随输入框一并删除）"
    )


def test_panel_js_exposes_state_projection_not_chat_takeover():
    source = _read(PLANNING_JS)
    assert "function hasDraft(" in source
    assert "hasDraft: hasDraft" in source
    assert "function proposeFromText(" not in source
    assert "function createDraftAndPropose(" not in source
    assert "'/proposals'" not in source
    assert "function onCreateDraft(" not in source

def test_panel_js_renders_only_via_create_and_textcontent():
    source = _read(PLANNING_JS)
    assert ".innerHTML" not in source, (
        "planning-draft.js 出现 innerHTML 赋值：建议卡/收藏/草稿/服务端"
        "错误一律 createElement/textContent 渲染"
    )
    assert "document.write" not in source
    assert "insertAdjacentHTML" not in source


def test_pages_have_no_legacy_panel_chat_markup():
    """规划面板容器只在完整工作台；两页都无面板内自由输入区。

    B07-C19 D-1：个人中心简略入口收敛为纯对话，不再挂载面板。
    """
    workbench = _read(WORKBENCH_HTML)
    assert workbench.count('data-ph-plan-panel="1"') >= 1, (
        "agent-workbench.html 规划面板容器缺失"
    )
    for path in (WORKBENCH_HTML, PROFILE_HTML):
        source = _read(path)
        assert "ph-plan-chat" not in source, (
            f"{path.name} 仍遗留面板内自由输入区 ph-plan-chat（应已删除）"
        )


def test_main_inputs_use_agent_run_not_proposal_takeover():
    """C38：两入口正常消息进入 Agent；待答消息恢复同一 Run。"""
    for path in (WORKBENCH_JS, COMPACT_JS):
        source = _read(path)
        assert "user_input: text" in source
        assert "state.pendingQuestion.answer(text)" in source
        assert "proposeFromText(" not in source
        assert "createDraftAndPropose(" not in source
        assert "/resume" in source

def test_key_js_files_reference_no_legacy_api_path():
    for path in (PLANNING_JS, WORKBENCH_JS, COMPACT_JS):
        source = _read(path)
        assert "/api/agent/" not in source, (
            f"{path.name} 出现旧链路 /api/agent/ 引用（应仅同源 /api/v1）"
        )


def test_planning_css_has_no_dead_chat_styles():
    source = _read(PLANNING_CSS)
    assert ".ph-plan-chat" not in source, (
        "planning-draft.css 仍保留已删除输入框的死样式"
    )


# ── C16：受控流式 / 刷新恢复 / 取消 / 旧链退役 ────────────────────────────

C16_STREAM_JS = (PLANNING_JS, WORKBENCH_JS, COMPACT_JS)


def test_c16_runs_streamed_via_eventsource_with_dedup_and_recovery():
    """fetch 手工解析退役：EventSource 订阅 + lastEventId 去重 + 活动发现。"""
    for path in C16_STREAM_JS:
        source = _read(path)
        assert "new EventSource(" in source, (
            f"{path.name} 应以 EventSource 订阅 Run 事件流（原生重连"
            "+Last-Event-ID，C16 D-3）"
        )
        assert "getReader()" not in source, (
            f"{path.name} 仍残留 fetch 手工流解析（C16 已退役）"
        )
        assert "lastEventId" in source, (
            f"{path.name} 缺 lastEventId 去重（防 replay 重叠）"
        )
        assert "/runs/active" in source, (
            f"{path.name} 缺活动 Run 发现（刷新恢复，C16 D-3）"
        )


def test_c16_terminal_frames_drive_transcript_recalibration():
    """终态后以 Transcript 回读校准，事件流只是过程投影（不落正文）。"""
    for path in (WORKBENCH_JS, COMPACT_JS):
        source = _read(path)
        assert "loadTranscript" in source or "transcript?after=0" in source, (
            f"{path.name} 终态后应回读 Transcript 校准正文"
        )


def test_c16_cancel_entrypoints_present_in_both_pages():
    """对话生成与规划生成各提供取消入口；按钮 hidden 初始隐藏。

    B07-C19 D-1：规划生成取消入口随面板一并收敛到完整工作台；个人中心
    只保留对话取消按钮。
    """
    workbench = _read(WORKBENCH_HTML)
    profile = _read(PROFILE_HTML)
    # B07-C19.1 #6：对话取消与发送合并成同一个按钮（GPT 做法，同一位置只
    # 换图标）。取消入口不再是独立元素，断言随之改为「发送键存在且不再有
    # 第二个取消钮 + 停止态由 JS 切换 + 取消端点仍被调用」。
    assert 'id="send-button"' in workbench, "工作台缺发送按钮"
    assert 'cancel-run-button' not in workbench, (
        "工作台仍有独立的对话取消按钮（已合并进发送键）"
    )
    assert "setSendMode('stop')" in _read(WORKBENCH_JS), (
        "工作台缺发送键的停止态切换（取消入口应表现为同一按钮换图标）"
    )
    # C71 §7：旧"生成 HTML 攻略"操作条（含其取消按钮）已随该流程退役；
    # 停止是独立能力，由发送键的停止态与对话取消端点承载。
    assert 'data-ph-plan="cancel-run"' not in workbench, (
        "工作台仍保留旧规划流程取消按钮（该流程已退役，停止走发送键停止态）"
    )
    assert 'id="planning-compact-cancel"' in profile, "个人中心缺对话取消按钮"
    assert 'data-ph-plan="cancel-run"' not in profile, (
        "个人中心仍挂载规划生成取消入口（面板已迁至完整工作台）"
    )
    for path in (WORKBENCH_JS, COMPACT_JS, PLANNING_JS):
        source = _read(path)
        assert "/cancel" in source, f"{path.name} 缺取消端点调用"
    planning_css = _read(PLANNING_CSS)
    assert "ph-plan-button[hidden]" in planning_css, (
        "规划取消按钮缺 hidden 兜底（隐藏态必须可靠）"
    )


def test_c16_profile_legacy_agent_stack_retired():
    """profile 旧 agent 栈 UI 链退役：无旧栈加载/planTravelBtn/伪造进度。"""
    source = _read(PROFILE_HTML)
    for legacy in ("js/agent/", "planTravelBtn", "planning-progress",
                   "progress-manager", "streaming-core", "plan-editor",
                   "css/agent/travel-planning"):
        assert legacy not in source, (
            f"profile.html 仍遗留旧 agent 栈引用：{legacy}（C16 D-4 退役）"
        )
    assert "planning-compact" in source, "profile.html 缺现役链路标记：planning-compact"
    # B07-C19 D-1：规划面板与「我的规划」已迁至完整工作台，profile 不再挂载。
    for moved in ('data-ph-plan-panel="1"', 'data-ph-reports-panel="1"',
                  "planning-draft.js", "planning-reports.js",
                  "planning-draft.css", "planning-reports.css"):
        assert moved not in source, (
            f"profile.html 仍引入已迁出的规划链路：{moved}"
        )
    workbench = _read(WORKBENCH_HTML)
    for kept in ('data-ph-plan-panel="1"', 'data-ph-reports-panel="1"',
                 "planning-draft.js", "planning-reports.js"):
        assert kept in workbench, (
            f"agent-workbench.html 缺现役链路标记：{kept}（迁移后必须仍可达）"
        )
    profile_js = _read(FRONTEND / "js" / "pages" / "user" / "profile.js")
    for legacy in ("travelAgent", "exportTravelPlan", "planTravelBtn"):
        assert legacy not in profile_js, (
            f"profile.js 仍引用退役规划栈符号：{legacy}（C16 D-4 清理）"
        )


def test_c16_no_fake_progress_percent_in_stream_consumers():
    """无百分比伪造：进度只消费 PROGRESS message（阶段摘要），无进度条。"""
    for path in C16_STREAM_JS:
        source = _read(path)
        for forbidden in ("progress-bar", "progressBar", "+ '%'"):
            assert forbidden not in source, (
                f"{path.name} 出现百分比进度痕迹：{forbidden}（C16 D-2 禁止伪造）"
            )


def test_c16_fixed_copy_vocabulary_present():
    """D-6 固定文案词表存在（不泄露内部，按码映射）。

    2026-11-08 阅读统一：终态失败/限制文案收敛到 shared/notice-copy.js
    唯一来源（两页委托调用），页面内不再各留一份副本；本用例改为断言
    "页面委托 + 共享模块持有全部终态码文案"。
    """
    workbench = _read(WORKBENCH_JS)
    # B07-C19.1 #6：工作台的取消与发送合并成同一颗钮，该按钮的用户可见
    # 文案由「取消生成」变为「停止生成」（title/aria-label）；「取消生成」
    # 在工作台只剩规划面板那个按钮，文案在 HTML 不在本 JS 里。
    for copy in ("正在取消…", "正在回复…",
                 "连接中断，正在重连…", "请先登录后再使用智能规划",
                 "停止生成"):
        assert copy in workbench, f"agent-workbench.js 缺固定文案：{copy}"
    compact = _read(COMPACT_JS)
    for copy in ("正在取消…", "正在回复…", "取消生成"):
        assert copy in compact, f"compact-planning.js 缺固定文案：{copy}"
    notice = _read(NOTICE_COPY_JS)
    for code in ("RUN_CANCELLED", "PLANNING_CAPABILITY_UNAVAILABLE",
                 "MODEL_PROVIDER_UNAVAILABLE", "KNOWLEDGE_DEGRADED",
                 "MODEL_PROVIDER_REJECTED", "REPORT_DRAFT_INVALID",
                 "RUN_LIMIT_EXCEEDED", "RUN_FAILED"):
        assert f"{code}:" in notice, f"notice-copy.js 缺终态码文案：{code}"
    for copy in ("已按你的请求取消本次处理", "生成候选行程的能力还没就绪",
                 "执行上限"):
        assert copy in notice, f"notice-copy.js 缺固定文案：{copy}"
    for relative in (WORKBENCH_JS, COMPACT_JS):
        assert "C71NoticeCopy" in _read(relative), (
            f"{relative} 应委托 shared/notice-copy.js 的文案源")
        # 页面不得私藏旧取消文案副本（统一为"本次处理"，共享模块口径）。
        assert "已按您的请求取消本次生成" not in _read(relative), (
            f"{relative} 仍有旧取消文案副本")


def test_c16_streaming_bubble_markup_and_styles_aligned():
    """流式气泡类名与样式对齐（is-streaming / streaming-hint）。"""
    workbench_js = _read(WORKBENCH_JS)
    assert "streaming-hint" in workbench_js and "is-streaming" in workbench_js
    css = _read(FRONTEND / "css" / "pages" / "agent-workbench.css")
    assert ".streaming-hint" in css and ".is-streaming" in css
    compact_css = _read(FRONTEND / "css" / "agent" / "compact-planning.css")
    assert "is-streaming" in compact_css


# ── C18：multi-select 闭环 / 死多选移除 / 双入口 Thread 口径 ─────────────

PROFILE_JS = FRONTEND / "js" / "pages" / "user" / "profile.js"
PROFILE_CSS = FRONTEND / "css" / "pages" / "user" / "profile.css"


def _extract_function(source: str, name: str) -> str:
    """按函数名提取 function 声明起的函数体片段（到下一个顶层 function）。"""
    marker = f"function {name}("
    start = source.index(marker)
    nxt = source.find("\n        function ", start + len(marker))
    if nxt == -1:
        nxt = source.find("\n    function ", start + len(marker))
    return source[start:nxt] if nxt != -1 else source[start:]


def test_c39_chat_is_not_swallowed_by_old_proposals():
    for path in (WORKBENCH_JS, COMPACT_JS):
        source = _read(path)
        assert "proposeFromText" not in source
        assert "createDraftAndPropose" not in source
        assert "pendingQuestion" in source

def test_c50_report_creation_is_explicit_and_uses_chat_not_route_start():
    source = _read(PLANNING_JS)
    body = _extract_function(source, "onStart")
    assert "state.candidate.days" in body
    assert "_globalReportRequests[0]" in body
    assert "'/start'" not in body
    assert "nodes.start.addEventListener('click', onStart)" in source
    assert "function ensureThreadId(" not in source

def test_c39_dead_frontend_preference_state_removed():
    source = _read(PLANNING_JS)
    assert "hasSelections" not in source
    assert "state.selectedIds" not in source
    assert "state.pendingProposals" not in source
    assert "function favoriteChip(" not in source


def test_c71_manual_save_flow_is_retired_and_report_card_present():
    """C71 §7 迁移：旧"预览 + 一次最终保存"前端链退役；报告卡承载
    查看/更新/下载，更新经 typed action，不由前端注入保存文字。"""
    source = _read(PLANNING_JS)
    assert "onSaveReport" not in source, "planning-draft.js 仍保留最终保存处理函数"
    assert "previewReport" not in source, "planning-draft.js 仍保留未保存预览处理函数"
    assert "/report/save" not in source, "planning-draft.js 仍调用旧手动保存端点"
    assert "最终保存" not in source and "尚未保存" not in source and "不要保存" not in source, (
        "planning-draft.js 仍保留旧保存流程文案"
    )
    workbench = _read(WORKBENCH_HTML)
    assert 'id="c71-report-card"' in workbench, "工作台缺 C71 报告卡容器"
    assert "report-session.js" in workbench, "工作台未接入共享会话控制器"
    workbench_js = _read(WORKBENCH_JS)
    assert "report_action" in workbench_js, "工作台更新入口未走 typed action"
    assert "report-operations/latest" in workbench_js, "工作台报告卡未读取最新保存操作"

def test_c18_profile_dead_multiselect_removed():
    """收藏 tab 死多选收敛：勾选无任何去向的死端 UI 不保留。"""
    assert "multi-select-actions" not in _read(PROFILE_HTML), (
        "profile.html 仍保留死多选操作栏（只有取消无去向）"
    )
    assert "getSelectedItems" not in _read(PROFILE_JS), (
        "profile.js 仍保留 getSelectedItems 死代码"
    )
    assert ".multi-select-actions" not in _read(PROFILE_CSS), (
        "profile.css 仍保留死多选孤儿样式"
    )


def test_c18_dual_entry_thread_continuity():
    """来回跳转不丢对话：返回链接补参 + 简略入口读参 + 草稿面板同参。"""
    workbench = _read(WORKBENCH_JS)
    assert "conversation-back" in workbench, (
        "agent-workbench.js 未动态改写返回个人中心链接（D-5）"
    )
    assert "searchParams.set('thread'" in workbench, (
        "返回链接缺动态 ?thread= 补参（URLSearchParams.set，D-5）"
    )
    compact = _read(COMPACT_JS)
    assert "URLSearchParams" in compact, (
        "compact-planning.js 未读取 URL ?thread=（工作台旧 Thread 回跳口径）"
    )
    planning = _read(PLANNING_JS)
    assert "getThreadId" in planning, (
        "profile 自动绑定未传 getThreadId：草稿面板与简略对话将绑定不同 "
        "Thread（破坏两入口同一状态，D-5 遗漏 1）"
    )


# ── C19：双入口职责分离 / 独立整页 / 一次一张 / 草稿界面唯一化 ────────────

WORKBENCH_CSS = FRONTEND / "css" / "pages" / "agent-workbench.css"


def test_c19_profile_entry_is_pure_conversation():
    """简洁入口只保留对话：规划面板与「我的规划」整体迁出（D-1）。"""
    source = _read(PROFILE_HTML)
    for marker in ('data-ph-plan-panel="1"', 'data-ph-reports-panel="1"',
                   'data-ph-plan="cards"', 'data-ph-plan="start"'):
        assert marker not in source, (
            f"profile.html 仍挂载规划写入表面：{marker}（简洁入口应只剩对话）"
        )
    assert "planning-compact" in source, "profile.html 缺简略对话容器"
    assert 'id="planning-open-full"' in source, (
        "profile.html 缺进入完整工作台的箭头入口"
    )
    compact = _read(COMPACT_JS)
    assert "function renderTranscript(" in compact and "streamRun(" in compact, (
        "compact-planning.js 应保留对话流式与 Transcript 渲染"
    )


def test_c19_workbench_is_standalone_full_page():
    """完整工作台不包在站点外壳里：无 header/nav/footer 占位（D-2）。"""
    source = _read(WORKBENCH_HTML)
    assert "<footer" not in source, "工作台仍含站点页脚"
    assert 'class="logo-container"' not in source, "工作台仍含站点红色标题栏"
    assert 'class="main-nav"' not in source, "工作台仍含站点导航菜单"
    assert 'class="workbench-body"' in source, "工作台缺少整页 body 类"
    assert 'class="agent-workbench"' in source, "工作台缺少整页布局根节点"


def test_c19_workbench_css_has_no_site_shell_height_assumption():
    """高度不再寄生站点外壳：无 calc(100vh - Npx) 形态（D-2）。"""
    source = _read(WORKBENCH_CSS)
    # 注释里会说明「已移除该假设」，断言只看实际生效的规则。
    rules = re.sub(r"/\*.*?\*/", " ", source, flags=re.S)
    leftovers = re.findall(r"calc\(\s*100vh\s*-", rules)
    assert not leftovers, (
        "agent-workbench.css 仍用 calc(100vh - Npx) 推算站点外壳高度："
        "整页布局应直接占满视口（100vh/100dvh）"
    )
    assert "100dvh" in source, "工作台缺移动端视口单位兜底（100dvh）"


def test_c38_questions_come_from_agent_not_field_queue():
    source = _read(PLANNING_JS)
    assert "function renderQuestionCard(" not in source
    assert "questionQueue()" not in source
    assert "renderFavoritesQuestion" not in source
    assert 'id="planning-cards"' not in _read(WORKBENCH_HTML)
    for path in (WORKBENCH_JS, COMPACT_JS):
        assert "window.AgentInteraction.mount(" in _read(path)
        assert "'interaction_request'" in _read(path)

def test_c32_draft_surface_lives_only_in_the_report_panel():
    """B07-C32：草稿界面只有右栏快照一处，对话面板顶部不再有草稿条。

    原先是对话面板顶部的 ``<details class="planning-bar">``：对话被它挤下
    一截，同屏两份同源摘要又分不出主次。撤掉之后要钉住的是「撤干净」——
    残留的标记与节点查找会静默走空分支（候选读取曾以草稿条内的候选容器
    兼作守卫，容器一没就永远提前返回，右栏再也等不到候选）。
    """
    workbench = _read(WORKBENCH_HTML)
    assert "planning-bar" not in workbench, "对话面板顶部仍残留草稿条标记"
    source = _read(PLANNING_JS)
    for leftover in ("nodes.bar", "barSummaryText", "renderSummary",
                     "renderMissing", "barOpenedForStatus"):
        assert leftover not in source, f"草稿条残留引用：{leftover}"
    assert "function renderDraftState(" in source, "缺草稿显隐汇聚点 renderDraftState"
    body = _extract_function(source, "renderDraftState")
    assert "state.draft" in body, "renderDraftState 未按 state.draft 判定显隐"
    assert "renderDraftState()" in _extract_function(source, "applyDraftResponse"), (
        "草稿状态变化后未刷新草稿显隐"
    )
    # 候选读取的守卫不得再落在 DOM 容器上：容器随草稿条一起没了。
    candidate_loader = _extract_function(source, "loadCandidate")
    assert "nodes." not in candidate_loader, (
        "loadCandidate 仍以 DOM 容器为守卫——草稿条删除后该容器恒为 null，"
        "候选数据会根本不去拉，右栏永远停在「没有候选」"
    )
    # 快照里的摘要与缺口是草稿条件的唯一去处，撤条后必须还在。
    snapshot = _extract_function(source, "renderSnapshot")
    assert "buildSummaryGrid(state.readiness)" in snapshot, (
        "右栏快照未渲染草稿摘要——撤掉草稿条后条件摘要无处可读"
    )
    assert "missing_labels" in snapshot, "右栏快照未渲染就绪缺口"


def test_c38_welcome_has_chat_example_not_service_activation():
    html = _read(WORKBENCH_HTML)
    assert 'id="start-planning-button"' not in html
    assert 'id="planning-entry-chip"' not in html
    assert 'data-prompt="我想规划一次陕西非遗旅行' in html
    assert "startPlanningFromEntry" not in _read(WORKBENCH_JS)
    for path in (WORKBENCH_HTML, PROFILE_HTML):
        # 只锁"接入了交互组件"，不锁具体 ?v= 版本串——版本号随批次递进
        # （P4/P5 起多次升版），钉死会每次升版误红。
        assert "components/agent-interaction.js?v=" in _read(path)

REPORTS_CSS = FRONTEND / "css" / "pages" / "planning-reports.css"
WORKBENCH_SHEETS = (WORKBENCH_CSS, PLANNING_CSS, REPORTS_CSS)


def test_c19_workbench_does_not_load_site_shell_stylesheet():
    """独立整页不加载站点外壳样式表（D-2 的实际生效口径）。

    ``css/base/common.css`` 是站点首页样式表，其 ``main`` 元素规则
    （``padding: 20px 20px 40px``、``flex`` + ``align-items: center``、
    背景图）与 ``header`` 元素规则（陕西红顶栏）会命中共用同一标签名的
    工作台节点——工作台会因此被重新拉回站点版心、红色顶栏与垂直居中，
    高度也只能靠 calc(100vh - Npx) 反推外壳。个人中心仍正常使用该表，
    本断言只约束工作台。
    """
    shell_link = re.compile(
        r"<link\b[^>]*href\s*=\s*[\"'][^\"']*css/base/common\.css[\"']", re.I
    )
    assert not shell_link.search(_read(WORKBENCH_HTML)), (
        "agent-workbench.html 仍以 <link> 加载站点外壳样式表 css/base/common.css："
        "工作台应自带基座（D-2 独立整页）"
    )
    assert shell_link.search(_read(PROFILE_HTML)), (
        "profile.html 缺站点外壳样式表引用（个人中心是站点内页，应继续沿用）"
    )


def test_c19_workbench_sheets_define_every_bare_custom_property():
    """不加载外壳表 ⇒ 自带基座：无 fallback 的 var() 必须有本地定义。

    带 fallback 的 ``var(--x, #hex)`` 不受约束（有兜底）；``var(--x)``
    一旦没有本地 ``--x:`` 定义，计算值阶段即失效——底色/文字色会静默
    变成透明或初始值。
    """
    stripped = {
        path.name: re.sub(r"/\*.*?\*/", " ", _read(path), flags=re.S)
        for path in WORKBENCH_SHEETS
    }
    defined = set()
    for source in stripped.values():
        defined.update(re.findall(r"(--[a-z0-9-]+)\s*:", source))
    missing = sorted({
        f"{name}:{token}"
        for name, source in stripped.items()
        for token in re.findall(r"var\((--[a-z0-9-]+)\)", source)
        if token not in defined
    })
    assert not missing, (
        f"工作台样式表使用了无本地定义的自定义属性（无 fallback）：{missing}——"
        "槽位样式靠 common.css 供值，而工作台已不加载该表"
    )
    assert "--shaanxi-red:" in stripped["agent-workbench.css"], (
        "工作台缺自带设计令牌定义（陕西红）"
    )
    assert "box-sizing: border-box" in stripped["agent-workbench.css"], (
        "工作台缺自带盒模型重置（外壳表不再供应 * 重置）"
    )


# ── 个人中心白框等高（六个 tab 同高）─────────────────────────────────────

COMPACT_CSS = FRONTEND / "css" / "agent" / "compact-planning.css"


def _strip_comments(source: str) -> str:
    return re.sub(r"/\*.*?\*/", " ", source, flags=re.S)


def _strip_at_blocks(source: str) -> str:
    """移除 @media 等单层嵌套的 at 规则，只留基准声明。"""
    return re.sub(r"@[a-z-]+[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", " ", source)


def _rule_body(source: str, selector: str) -> str:
    """取某选择器的规则体（调用前应已剥注释/at 块）。"""
    bodies = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", source)
    assert bodies, f"未找到规则：{selector}"
    return bodies[-1]


def _shared_rule_body(source: str, *selectors: str) -> str:
    """取选择器列表同时包含全部给定选择器的那条规则体。"""
    for match in re.finditer(r"([^{}]+)\{([^}]*)\}", source):
        declared = [part.strip() for part in match.group(1).split(",")]
        if all(selector in declared for selector in selectors):
            return match.group(2)
    raise AssertionError(f"未找到同时含 {selectors} 的共用规则")


TAB_CONTENT_CONTAINERS = (
    ".favorites-container",
    ".following-container",
    ".followers-container",
    ".history-scroll-wrapper",
    ".settings-form",
)


def test_profile_content_boxes_share_one_height_rule():
    """六个 tab 的白框同高：单一取高口径 + 交叉轴拉伸，不得按 tab 特例化。

    回归对象（均为实测复现过的偏差）：

    * ``.profile-content:has(#planning-section.active) { min-height:
      calc(100vh - 190px) }``——min-height 同属性覆盖会连 600px 地板
      一起顶掉，矮屏（720p 下 535px）时智能规划反而比其余 tab 矮，
      高屏（2560×1271 下 1086px）又高出 75px；
    * 容器 ``align-items: flex-start`` + 侧栏 ``height: fit-content``——
      两块白底各按自身内容取高，侧栏恒定比内容框高 109px；
    * 高度只写在 ``min-height`` 上——内容能顶破，长对话把白框从
      1031px 撑到 1600px 并拉长整页，故高度改由容器一条定高，见
      test_profile_tab_content_areas_scroll_inside_the_box。
    """
    # 两套视图：base 剥掉 @media 只看基准声明；whole 保留 @media 用于查
    # 后置的移动端重申。下标只在 whole 上算，避免剥注释造成的偏移错位。
    whole = _strip_comments(_read(PROFILE_CSS))
    base = _strip_at_blocks(whole)
    assert ":has(" not in base, (
        "profile.css 又出现 :has() 高度特例：白框高度应按 tab 统一，"
        "任何单 tab 的 min-height 覆盖都会顶掉公共地板"
    )
    container = _rule_body(base, ".profile-container")
    assert re.search(r"height:\s*max\(\s*600px\s*,\s*calc\(\s*100vh\s*-", container), (
        ".profile-container 应以 height: max(600px, calc(100vh - Npx)) 定高："
        "这是六个 tab 与侧栏唯一的高度来源，min-height 挡不住内容"
    )
    assert "min-height" not in container, (
        ".profile-container 同时写 height 与 min-height 会留下第二处口径"
    )
    assert "align-items: stretch" in container, (
        ".profile-container 应对交叉轴拉伸（stretch）：侧栏与内容框是同一行"
        "的两块白底，flex-start 会让两者各按内容取高而无法等高"
    )
    content = _rule_body(base, ".profile-content")
    assert "min-height: 0" in content, (
        ".profile-content 不应自带高度口径（含 max(600px, …) 地板）："
        "地板归 .profile-container，且 min-height 会让内容顶破白框"
    )
    sidebar = _rule_body(base, ".profile-sidebar")
    assert "align-self: stretch" in sidebar, (
        ".profile-sidebar 应随内容框一起被拉伸到行高"
    )
    assert "fit-content" not in sidebar, (
        ".profile-sidebar 高度被 fit-content 钉死在内容高度上：会与内容框脱钩"
    )
    assert "overflow-y: auto" in sidebar and "min-height: 0" in sidebar, (
        ".profile-sidebar 缺矮屏内滚（min-height: 0 + overflow-y: auto）："
        "定高后侧栏自身内容会溢出白框"
    )
    # 竖排（移动端）时 flex-basis 就是高度，必须由后置的 @media 重申
    # 覆盖基准的 flex: 0 0 300px，否则侧栏会被压成 300px 并内部裁剪。
    # 直接从「选择器 + 规则体」上找，不能先剥 @media 再找规则体：
    # 剥掉 @media 就把这条移动端重申一起删了，永远匹配不到。
    assert "flex: 0 0 300px" in whole, (
        "profile.css 缺 .profile-sidebar 基准规则（flex: 0 0 300px）"
    )
    base_at = whole.index("flex: 0 0 300px")
    assert re.search(
        r"\.profile-sidebar\s*\{[^}]*flex:\s*0 0 auto", whole[base_at:]
    ), (
        "profile.css 缺「基准 .profile-sidebar 之后」的竖排重申：文件开头的"
        "@media 同权重会被基准的 flex: 0 0 300px 压掉，竖排时它就成了侧栏高度"
    )


def test_profile_tab_content_areas_scroll_inside_the_box():
    """长内容在白框内滚动：列表容器填满余高并自滚，不撑长整页。

    ``overflow-y: auto``（非 scroll）保证内容不多时不出滚动条，即
    「默认不滚动，多了才滚动」。
    """
    source = _strip_comments(_read(PROFILE_CSS))
    shared = _shared_rule_body(source, *TAB_CONTENT_CONTAINERS)
    assert "flex: 1 1 auto" in shared, (
        "六个 tab 的内容容器应 flex: 1 1 auto 填满标题下方的余高"
    )
    assert "min-height: 0" in shared, (
        "内容容器缺 min-height: 0：flex 自动最小尺寸仍会顶着白框长高"
    )
    assert "overflow-y: auto" in shared, (
        "内容容器缺 overflow-y: auto：超出部分无处可滚"
    )
    assert "max-height" not in _rule_body(source, ".history-scroll-wrapper"), (
        ".history-scroll-wrapper 又写回 max-height：会形成「白框内滚 + "
        "列表内滚」双层滚动条，上限应交给外层定高"
    )
    section = _rule_body(source, ".content-section.active")
    assert "min-height: 0" in section, (
        ".content-section.active 缺 min-height: 0：无法被压进白框定高之内"
    )
    compact = _read(COMPACT_CSS)
    assert re.search(r"\.planning-compact\s*\{[^}]*flex:\s*1", compact), (
        ".planning-compact 应 flex: 1 撑满白框，滚动交给内部消息区"
    )
    assert re.search(
        r"\.planning-compact-messages\s*\{[^}]*min-height:\s*0[^}]*overflow-y:\s*auto"
        r"|\.planning-compact-messages\s*\{[^}]*overflow-y:\s*auto[^}]*min-height:\s*0",
        compact,
    ), (
        ".planning-compact-messages 缺 min-height: 0 + overflow-y: auto："
        "长对话无处可滚，会顶破白框"
    )


def test_compact_planning_section_has_no_viewport_height():
    """智能规划 tab 不自算视口高度：由 flex 撑满白框，内部消息区滚动。"""
    source = _strip_comments(_read(COMPACT_CSS))
    body = _rule_body(source, "#planning-section")
    assert "min-height" not in body, (
        "#planning-section 又以视口推算自身高度：它是 .profile-content 的 "
        "flex 子项，应由 .content-section.active 的 flex: 1 撑满白框，"
        "内部 .planning-compact-messages 自行滚动"
    )
    assert "100vh" not in source, (
        "compact-planning.css 仍以视口推算个人中心白框高度："
        "个人中心是站点内页，白框高度由 .profile-content 单点决定"
    )


LOGIN_JS = FRONTEND / "js" / "pages" / "user" / "login.js"
REGISTER_JS = FRONTEND / "js" / "pages" / "user" / "register.js"


def _function_body(source: str, name: str) -> str:
    """取具名函数的完整文本（大括号配对；只够用于本文件的简单函数）。"""
    start = source.index(f"function {name}(")
    depth = 0
    for index in range(source.index("{", start), len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"{name} 的大括号不配对")


def test_c19_captcha_loader_checks_response_ok_before_json():
    """验证码加载必须先判 response.ok，再解析 JSON。

    缺陷形态（B07-C19 缺陷②）：限流（20/min → 429）与缓存不可用
    （503）返回的**仍是 JSON 错误体**，直接 ``response.json()`` 会把它
    当成功数据——``captcha_key`` 取到 undefined、图片 src 变成
    ``data:image/png;base64,undefined`` 的空图，且不进入 catch，页面既
    无图也无任何提示。静默失效比报错更难查，故把顺序钉死。
    """
    for path in (LOGIN_JS, REGISTER_JS):
        body = _function_body(path.read_text(encoding="utf-8"), "loadCaptcha")
        assert "response.ok" in body, (
            f"{path.name} 的 loadCaptcha 未判 response.ok："
            "非 2xx 的 JSON 错误体会被当成功数据处理，静默渲染成空图"
        )
        assert body.index("response.ok") < body.index("response.json()"), (
            f"{path.name} 的 loadCaptcha 在判 ok 之前就调用了 response.json()"
        )
        assert "throw" in body, (
            f"{path.name} 的 loadCaptcha 判出非 2xx 后必须抛出："
            "不抛则 .catch 不触发，界面上不会有任何提示"
        )
        assert "error.message" in body, (
            f"{path.name} 的 loadCaptcha 的 catch 应透出 error.message："
            "否则 429 与其它失败在界面上无法区分"
        )


NGINX_CONF = REPO_ROOT / "nginx.conf"


def test_c19_error_page_target_exists_under_prefix():
    """nginx error_page 指向的错误页必须真实存在。

    缺陷形态（B07-C19 缺陷①）：``error_page 500 502 503 504 /50x.html;``
    配合 ``location = /50x.html { root html; }``，而 prefix（= 仓库根）下
    从无 ``html/`` 目录——错误页自身 404，于是上游宕机产生的 502 被伪装成
    404 送到浏览器。前端会据此走「资源不存在」分支（如 planning-draft.js
    在 404 时静默不提示），真故障被掩盖成正常。这条断言把「配置里的路径
    是否真的存在」钉死，靠人眼读配置是拦不住的。
    """
    conf = NGINX_CONF.read_text(encoding="utf-8")
    directive = re.search(r"error_page\s+([\d\s]+?)\s+(\S+);", conf)
    assert directive, "nginx.conf 中找不到 error_page 指令"
    uri = directive.group(2)

    location = re.search(
        r"location\s+=\s+" + re.escape(uri) + r"\s*\{([^}]*)\}", conf
    )
    assert location, f"error_page 指向 {uri}，但没有对应的 location 块"
    root = re.search(r"root\s+([^;]+);", location.group(1))
    assert root, f"location = {uri} 缺少 root 指令"

    # nginx 的相对 root 以 prefix 解析。本项目实测 prefix = 仓库根：
    # nginx_logs/ 与 root frontend 均落在仓库根下。故如下解析与运行一致。
    target = REPO_ROOT / root.group(1).strip() / uri.lstrip("/")
    assert target.is_file(), (
        f"error_page 目标不存在：{target}——错误页自身会 404，"
        "把 5xx 伪装成 404（本批次缺陷①）"
    )


# ── B07-C31：候选明细归右栏 + 头部右栏开关 ──────────────────────────────


def test_c31_candidate_box_builder_has_no_mount_point_coupling():
    """候选块构造与挂载点分离：构造只依赖 state，挂载由调用方决定。

    B07-C32 起挂载点只剩右栏快照一处，这层分离仍要保住——构造体里任何
    一次 ``nodes.*`` 读取都会把「候选明细画什么」重新绑回某个具体容器，
    草稿条时期正是这样一步步长成两处同源重复的。
    """
    source = _read(PLANNING_JS)
    assert "function buildCandidateBox(" in source, "缺候选块构造 buildCandidateBox"
    builder = _extract_function(source, "buildCandidateBox")
    assert "nodes." not in builder, (
        "buildCandidateBox 不得读取任何挂载点（nodes.*）——构造只依赖 state"
    )
    assert "return box;" in builder, "buildCandidateBox 未返回构造结果"
    snapshot = _extract_function(source, "renderSnapshot")
    assert "buildCandidateBox()" in snapshot, (
        "右栏快照未挂载完整候选明细——只给「N 天 · M 个项目」的数字，"
        "确认动作等于盲签"
    )


def test_c32_candidate_change_refreshes_the_snapshot():
    """候选一变右栏快照就得跟：停在上一版候选等于让人对着废稿点确认。"""
    source = _read(PLANNING_JS)
    body = _extract_function(source, "renderCandidate")
    assert "renderSnapshot()" in body, (
        "renderCandidate 未刷新快照：右栏会停在上一版候选"
    )


def test_c31_candidate_ready_opens_the_snapshot_panel():
    """候选就绪自动掀开右栏：候选明细只此一处完整。"""
    source = _read(PLANNING_JS)
    state_change = _extract_function(source, "renderDraftState")
    assert "candidate_ready" in state_change, (
        "renderDraftState 未按 candidate_ready 判定自动打开"
    )
    assert "openSnapshotPanel()" in state_change, (
        "renderDraftState 未掀开右栏快照"
    )
    # 判定只读 hasDraft 与 candidateStatus，不得在任何 DOM 容器的存在与否上
    # 分叉（草稿条时期正是这样写成「没有草稿条就不自动开右栏」）。
    assert "if (hasDraft && candidateStatus" in state_change, (
        "renderDraftState 的候选推进判定与 DOM 容器存在与否耦合"
    )
    open_body = _extract_function(source, "openSnapshotPanel")
    assert "openSnapshot" in open_body, (
        "openSnapshotPanel 未走工作台暴露的 openSnapshot 接口"
    )
    assert "WorkbenchReportPanel" in open_body, (
        "openSnapshotPanel 绕开了工作台面板接口（面板显隐归 workbench 所有）"
    )


def test_c31_header_exposes_a_report_panel_toggle():
    """会话头部有右栏开关：aria-expanded 与面板显隐同源。"""
    workbench = _read(WORKBENCH_HTML)
    assert 'id="report-panel-toggle"' in workbench, "工作台头部缺右栏开关"
    assert 'aria-controls="workbench-report-panel"' in workbench, (
        "开关未声明它控制的面板——读屏用户无从知道它开的是什么"
    )
    js = _read(WORKBENCH_JS)
    assert "document.getElementById('report-panel-toggle')" in js, (
        "agent-workbench.js 未注册右栏开关"
    )
    toggle = _extract_function(js, "setReportPanelOpen")
    assert "aria-expanded" in toggle, (
        "setReportPanelOpen 未同步 aria-expanded——按钮状态会与面板脱节"
    )
    assert "reportPanelToggle" in js and "addEventListener('click'" in js, (
        "右栏开关未绑定点击"
    )


def test_free_text_interaction_keeps_a_send_action_in_the_composer():
    """ask_user 允许自由文本时，底部必须是发送，不是只能取消的停止键。"""
    js = _read(WORKBENCH_JS)
    assert "if (payload.allow_free_text === false) {" in js
    assert "} else {\n                setSendMode('send');" in js
    compact = _read(COMPACT_JS)
    assert "$('planning-compact-input').disabled = false;" in compact


def test_c71_working_plan_is_rendered_as_the_right_panel_candidate():
    """工作稿就是候选：右侧快照必须逐日展示，而不是只有“候选已就绪”状态。"""
    source = _read(PLANNING_JS)
    assert "state.workingPlan" in source
    assert "当前候选行程" in source
    assert "ph-plan-working-days" in source


def test_thread_selection_is_guarded_and_interaction_answers_release_input():
    """Thread 选择竞态与交互答完后的输入框释放（真机 2026-10-29）。

    旧实现：初始化/建线程的异步 select 完成后可覆盖 activeThreadId/URL；
    ask_user 答完后 input.disabled=true 且没有复位，Run 终态因 thread 不匹配
    直接 return，输入框一直锁死到刷新。这里锁定两道守卫。
    """
    js = _read(WORKBENCH_JS)
    assert "let selectionEpoch = 0;" in js, "缺少线程选择代际"
    assert "function claimThread(" in js, "缺少唯一选择权声明"
    assert js.count("if (state.activeThreadId !== threadId) return;") >= 3, (
        "selectThread/loadTranscript/refresh 未全部按当前 thread 守卫"
    )
    assert "elements.input.disabled = true" not in js, (
        "交互卡答完后不得把输入框永久锁死"
    )
    compact = _read(COMPACT_JS)
    assert "$('planning-compact-input').disabled = false;" in compact, (
        "简略页交互答完后未释放输入框"
    )


def test_interaction_question_uses_the_same_question_surface_live_and_after_refresh():
    """ask_user 现场与刷新后必须同形（真机 2026-10-29）。

    刷新后的 Transcript 按 interaction_question provenance 渲染提问面板；
    现场如果只在流式正文里显示普通文本、或答完后补一条无 provenance 的
    问题，用户就必须刷新一次才能看到正确样式。锁定三处现场路径：流式
    气泡命中提问正文时加 is-question；答完后补的问题带 provenance；
    Transcript 复用节点时按 provenance 同步 class。
    """
    js = _read(WORKBENCH_JS)
    card = _extract_function(js, "renderInteractionCard")
    assert "kind: 'interaction_question'" in card, (
        "交互卡答完后补的问题缺少 interaction_question provenance"
    )
    stream = _extract_function(js, "streamRun")
    assert "node.classList.add('is-question')" in stream, (
        "流式正文承载提问时未在现场切换为提问面板"
    )
    assert "node.classList.toggle('is-question', isQuestion)" in js, (
        "Transcript 复用节点时未按 provenance 同步提问样式"
    )
    compact = _read(COMPACT_JS)
    assert "node.classList.toggle('is-question', isQuestion)" in compact, (
        "简略页 Transcript 复用节点时未同步提问样式"
    )
