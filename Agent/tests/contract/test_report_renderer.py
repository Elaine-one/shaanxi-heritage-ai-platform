# -*- coding: utf-8 -*-
"""HtmlReportRenderer 契约测试（B07-C14；B07-C29 视觉重做与脚本放行）。

固化报告安全投影的硬边界（批次 §4 R1/R2/R3）：

- R1 COMMITTED 门：非 COMMITTED 状态一律 VALIDATION_ERROR 拒绝
  （输入只接受已最终确认的不可变 revision）；
- R2 注入反例：自由文本字段全部填注入载荷 → 注入载荷**逐字不出现在
  输出中**、无未闭合属性，且整篇无任何 ``src=``/``href=`` 属性（模板
  零属性插值硬约束，扩字段时不得破坏）；
- R3 输出承载校验回归：``RenderedReport`` 域校验不被破坏（空内容
  拒绝；renderer 只产 html）；
- 附：空值克制（无内容段落整段省略）与必现段落（封面/尾注）。

B07-C29 起报告带交互（目录/折叠/放大/打印/下载），原「整篇零
``<script>``」约束被**收窄为「只有一个 script 且它就是模块常量」**——
比原断言更强：注入的 ``<script>`` 依旧不出现、依旧不可执行，而报告
自身那一段是字节可核对的白名单。配套的 CSP 放行是同一常量的内容哈希，
见 ``test_report_script_*``。

不连 MySQL；不触网。
"""

import dataclasses
import hashlib
import base64
import re

import pytest
from html.parser import HTMLParser

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary,
    HeritageProjectProfile,
    InformationStatus,
    ItineraryDay,
    ItineraryLeg,
    ItineraryNarration,
    ItineraryPendingItem,
    ItineraryRevision,
    ItineraryStop,
    ItineraryTimeBlock,
    LocationPrecision,
    LocationRef,
    LocationSource,
    NarrationDayNote,
    NarrationStopNote,
    NarrationLodgingNote,
    NarrationFoodNote,
    NarrationBudgetNote,
    NarrationChecklistItem,
    RenderedReport,
    TradeOffNote,
    WeatherWindow,
    items_from_stops_and_blocks,
)
from Agent.infrastructure.rendering.html_report_renderer import (
    HtmlReportRenderer,
    REPORT_SCRIPT,
    _CATEGORY_MARKS,
    _PACKING_CHECKLIST,
    _heritage_mark,
    _parse_coord,
    report_script_csp_source,
)
from Agent.runtime import HarnessRuntimeError

INJECTION = "<script>alert(1)</script>"
INJECTION_ATTR = '<img src=x onerror=alert(2)>"\'&<>'


def _print_block(content: str) -> str:
    """切出**真正的** ``@media print { … }`` 块。

    不能用 ``content.split("@media print")[1]``：样式表顶部的中文注释里
    就写着"见 @media print"，``[1]`` 拿到的是"从那条注释到文档结尾"，
    里面包含大半张样式表与整个 body——于是 ``assert ".to-top" in
    print_block`` 这类断言会**恒真**（``.to-top`` 的基础规则本来就在
    里面），把整个 ``@media print`` 块删光测试照样绿。定位必须锚在
    ``@media print {`` 的**花括号**上，并以紧随的 ``</style>`` 收尾。
    """
    marker = "@media print {"
    if marker not in content:
        return ""
    start = content.index(marker)
    end = content.index("</style>", start)
    return content[start:end]


def _origin(name=INJECTION):
    return LocationRef(
        raw_text=name, name=name, longitude="108.94", latitude="34.34",
        admin_region="陕西省西安市", precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )


def _stop(name=INJECTION):
    return ItineraryStop(
        heritage_id="heritage-1",
        location=LocationRef(
            raw_text=name, name=name, longitude="109.32", latitude="36.86",
            admin_region=INJECTION_ATTR, precision=LocationPrecision.EXACT,
            source=LocationSource.HERITAGE_DB,
        ),
        preference_priority="manual", visit_note=INJECTION_ATTR,
        information_status=InformationStatus.ESTIMATED,
    )


def _full_revision(status=RevisionStatus.COMMITTED, name=INJECTION):
    itinerary = CandidateItinerary(
        itinerary_id="itin-1", draft_id="draft-1", origin=_origin(name=name),
        days=(
            ItineraryDay(
                day_index=1,
                items=items_from_stops_and_blocks(
                    (_stop(name=name),),
                    (
                    ItineraryTimeBlock(
                        kind="visit", start_time="09:00", end_time="10:00",
                        label=INJECTION_ATTR, duration_minutes=60,
                        heritage_id="heritage-1",
                    ),
                    ), id_seed="renderer-test-day-1",
                ),
                plan_date="2026-10-01", theme=INJECTION_ATTR,
            ),
            ItineraryDay(day_index=2),
        ),
        profiles=(
            HeritageProjectProfile(
                heritage_id="heritage-1", name=name,
                level=INJECTION_ATTR, category="传统音乐",
                region="陕西省延安市",
                introduction=INJECTION, features=INJECTION_ATTR,
                inheritors=INJECTION, history=INJECTION_ATTR,
                value=INJECTION, related_works=INJECTION_ATTR,
                protection=INJECTION, transmission_status=INJECTION_ATTR,
                image_paths=(
                    "/media/heritage_images/ansaiyaogu/1.jpg",
                    "/media/heritage_images/ansaiyaogu/2.jpg",
                ),
            ),
        ),
        legs=(
            ItineraryLeg(
                from_location=_origin(name=name), to_location=_stop(name=name).location,
                transport_mode="self_driving", distance_km=45.5,
                duration_minutes=60, information_status=InformationStatus.ESTIMATED,
                source=INJECTION,
            ),
        ),
        tradeoffs=(
            TradeOffNote(
                kind="reordered", reason=INJECTION_ATTR, heritage_id="heritage-1",
            ),
        ),
        pending_items=(
            ItineraryPendingItem(
                kind="weather_unavailable", reason=INJECTION_ATTR,
            ),
        ),
        weather=(
            WeatherWindow(
                date_start="2026-10-01", date_end="2026-10-01",
                summary=INJECTION_ATTR,
                information_status=InformationStatus.ESTIMATED,
                location_name=INJECTION, admin_region="陕西省延安市",
            ),
        ),
        assumptions=(INJECTION_ATTR, "出行方式未确定，暂按自驾估算"),
        created_at="2026-09-17T10:00:00+00:00",
    )
    return ItineraryRevision(
        revision_id="rev-1", itinerary_id="itin-1", itinerary=itinerary,
        status=status, created_at="2026-09-17T11:00:00+00:00",
    )


# ── R1 COMMITTED 门 ───────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "status",
    [
        RevisionStatus.CANDIDATE,
        RevisionStatus.PREVIEW,
        RevisionStatus.APPROVED,
        RevisionStatus.DISCARDED,
    ],
)
def test_r1_rejects_non_committed_revision(status):
    renderer = HtmlReportRenderer()
    with pytest.raises(HarnessRuntimeError) as excinfo:
        renderer.render(_full_revision(status=status))
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR


def test_r1_rejects_pdf_output_format():
    # PDF 暂缓实现：renderer 只产 html（格式门 fail-closed）。
    renderer = HtmlReportRenderer()
    with pytest.raises(HarnessRuntimeError) as excinfo:
        renderer.render(_full_revision(), output_format="pdf")
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR


# ── R2 注入反例：全字段转义 + 零属性插值 ──────────────────────────────────

def test_r2_full_field_injection_is_escaped():
    renderer = HtmlReportRenderer()
    report = renderer.render(_full_revision())
    content = report.content
    # B07-C29：报告含自身脚本，故不再断言「整篇无 <script>」（那会连
    # 报告的交互一起禁掉）。改断言**注入载荷逐字不可执行**——两个载荷
    # 都是完整的可执行片段，原样出现即等于可执行；转义形态另行断言。
    assert INJECTION not in content
    assert INJECTION_ATTR not in content
    # 注入载荷不得以未转义标签形态出现（全部经 html.escape 进入文本）。
    assert "&lt;script&gt;" in content
    assert "&lt;img" in content
    assert "&quot;" in content or "&#x27;" in content
    # B07-C37：报告已不再渲染任何 <img>（图集随自包含方案下线）。转义后的
    # 注入载荷里仍会以 "&lt;img" 文本形态出现（上面已断言），所以这里按
    # 「没有任何 img 标签」而不是「img 只带 src」来把关。
    assert "<img" not in content
    # 全文只有一个 <script>，且内容就是模块常量（白名单，可逐字核对）。
    assert content.count("<script") == 1
    assert content.count("</script>") == 1
    assert "<script>" + REPORT_SCRIPT + "</script>" in content


class _StructureCollector(HTMLParser):
    """收集 (tag, attrs) 结构节点（用于零属性插值断言）。

    ``nodes`` 是去重集合（供结构形状比对）；``ordered`` 保留文档顺序
    （供「目录条目与锚点同序」这类断言——集合无序，顺序断言必须另取）。
    """

    def __init__(self):
        super().__init__()
        self.tags: list[str] = []
        self.nodes: set[tuple] = set()
        self.ordered: list[tuple] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.nodes.add((tag, tuple(attrs)))
        self.ordered.append((tag, tuple(attrs)))

    def handle_startendtag(self, tag, attrs):
        self.tags.append(tag)
        self.nodes.add((tag, tuple(attrs)))
        self.ordered.append((tag, tuple(attrs)))


def _structure(content: str) -> _StructureCollector:
    parser = _StructureCollector()
    parser.feed(content)
    return parser


def _shape(struct: _StructureCollector) -> set:
    """结构形状 = (标签, 属性名集合)——不含属性取值。"""
    return {
        (tag, tuple(sorted(key for key, _ in attrs)))
        for tag, attrs in struct.nodes
    }


def test_r2_parsed_structure_identical_to_clean_baseline():
    """模板硬约束的精确语义：注入版解析后 DOM 结构（全部 tag 与属性
    键值）与干净版完全一致——插值只出现在文本位置，封死属性上下文
    与 javascript: URL 注入面。"""
    renderer = HtmlReportRenderer()
    clean = renderer.render(_full_revision(name="安塞腰鼓"))
    dirty = renderer.render(_full_revision())
    dirty_struct = _structure(dirty.content)
    # 禁用标签（外部资源/嵌套上下文/表单）零出现。script 自 B07-C29 起
    # 放行报告自身那一段（唯一、无属性、逐字等于常量），svg 放行路线示意
    # 图（几何只有数值，详见 test_route_map_svg_is_numeric_only），button
    # 是目录与操作条——三者都不再是「零出现」，改为按更严的形态约束。
    forbidden = {"iframe", "object", "embed", "link", "base",
                 "form", "video", "audio", "input", "textarea",
                 "select", "template", "canvas", "marquee"}
    assert not forbidden.intersection(dirty_struct.tags)
    # 结构形状恒等：注入不改变任何 tag 的属性**名集合**——若载荷越出
    # 文本/属性值上下文，解析后必然多出 onerror 之类的属性名。
    clean_struct = _structure(clean.content)
    assert _shape(dirty_struct) == _shape(clean_struct)


def test_r2_buttons_and_scripts_carry_only_fixed_attributes():
    """B07-C29 新增的交互元素只带固定属性（交互靠脚本绑定，不带内联处理器）。

    ``<script>`` 必须无属性（不能是 ``<script src=…>`` 之类的加载位）；
    ``<button>`` 只能有 ``type``/``class``/``data-*``——``on*`` 事件属性
    一旦出现即说明有人试图绕过脚本做内联执行。
    """
    struct = _structure(HtmlReportRenderer().render(_full_revision()).content)
    for tag, attrs in struct.nodes:
        if tag == "script":
            assert attrs == (), "script 不得带任何属性（无 src 加载位）"
        if tag == "button":
            keys = {key for key, _ in attrs}
            assert not any(key.startswith("on") for key in keys), keys
            # B07-C37：「返回顶部」按钮多两个无脚本依赖的属性——``id`` 是
            # 脚本的挂点，``aria-label`` 是无文字图标的可达名。两者都是
            # 模块字面量，不构成注入面。
            assert keys <= {
                "type", "class", "id", "aria-label", "data-act", "data-scroll",
            }, keys
    assert not any(key.startswith("on") for _, attrs in struct.nodes
                   for key, _ in attrs)


def test_r2_only_script_is_the_module_constant():
    """报告里唯一的 ``<script>`` 就是渲染器常量本身。

    B07-C29 用「内容哈希 CSP」替代「整篇禁脚本」放行交互——哈希只对
    字节完全一致的脚本生效，所以这里断言的就是白名单本身：脚本多一段
    或少一段都会让本例红，同时注入的 ``<script>`` 因不在白名单里而被
    CSP 拒执行。配套断言见 ``test_report_script_csp_*``。
    """
    renderer = HtmlReportRenderer()
    scripts = re.findall(
        r"<script[^>]*>(.*?)</script>", renderer.render(
            _full_revision()).content, re.S,
    )
    assert scripts == [REPORT_SCRIPT]
    # 常量内不得出现会提前闭合 script 标签的字面量。
    assert "</script" not in REPORT_SCRIPT
    # 常量本身不得含任何事件属性形态的字符串（结构上不生成属性，兜底）。
    assert not re.search(r"\son\w+\s*=", REPORT_SCRIPT)


def test_report_script_csp_source_is_hash_of_the_constant():
    """CSP 放行源必须是常量内容的 SHA-256（单一真相，不得手写字面量）。"""
    expected = base64.b64encode(
        hashlib.sha256(REPORT_SCRIPT.encode("utf-8")).digest()
    ).decode("ascii")
    assert report_script_csp_source() == "'sha256-" + expected + "'"
    # 内容哈希放行的全部价值：注入脚本算出的哈希不同 → 不被放行。
    injected = base64.b64encode(
        hashlib.sha256(
            (REPORT_SCRIPT + INJECTION).encode("utf-8")).digest()
    ).decode("ascii")
    assert injected not in report_script_csp_source()


def test_report_script_touches_no_storage_or_network():
    """不透明源（sandbox 无 allow-same-origin）下存储与网络必然抛错。

    脚本不得依赖 localStorage / sessionStorage / document.cookie /
    fetch / XHR——不是「已处理异常」，而是根本不该出现：一旦出现，勾选
    记忆等功能在真实宿主里会静默失效（在测试环境却看似正常）。
    """
    for forbidden in ("localStorage", "sessionStorage", "document.cookie",
                      "fetch(", "XMLHttpRequest", "eval(", "Function("):
        assert forbidden not in REPORT_SCRIPT, forbidden
    # 「下载单文件 HTML」允许 Blob + ObjectURL（同源资源，浏览器内生成）。
    assert "Blob(" in REPORT_SCRIPT


def test_report_carries_no_external_reference():
    """B07-C37 自包含红线：**导出件里不许有任何引用属性**。

    为什么这条必须存在：报告的 CSP 只在**服务端响应头**里，下载件在
    ``file://`` 下完全没有这层保护——站内预览好好的，导出后那些引用
    当场失效，且**没有任何机制会报错**。静态断言是唯一的保险。

    口径收紧到**零**（含 ``data:``）：``data:`` URI 在没有 CSP 的 ``file://``
    环境里恰恰是最容易被拿来塞东西的形态，放行它等于把红线从「零外部引用」
    悄悄降级成「零外部 HTTP 引用」。报告当前一条引用都不生成（正文无
    ``<img>``、无外链，``#`` 锚点由脚本 ``setAttribute`` 产生、不在静态
    标记里），所以按零断言即可。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    struct = _structure(content)
    offenders = [
        (tag, key, value)
        for tag, attrs in struct.ordered
        for key, value in attrs
        if key in {"src", "href"}
    ]
    assert not offenders, offenders


def test_report_renders_no_img_and_no_lightbox():
    """B07-C37：图集与灯箱**整体下线**，不留残余。

    两条反向断言（原本它们各有一条正向断言）：

    - 没有 ``<img>``：图集已随自包含方案移除；
    - 没有灯箱容器、没有 ``[data-zoom]`` 挂点、没有 ``gallery`` 容器：
      「点图看大图」依赖三者配套，缺一就是「看着能点、点了没反应」，
      图既已下线，留着就是永不触发的死代码。

    同时把住统计卡：「项目图集」卡随图集一并移除——不渲染图却显示
    "图集 N 张"，比不出这张卡更糟。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    struct = _structure(content)
    assert not [attrs for tag, attrs in struct.nodes if tag == "img"]
    assert "report-lightbox" not in content
    assert "data-zoom" not in content
    assert "gallery" not in content
    assert "[data-zoom]" not in REPORT_SCRIPT
    assert "项目图集" not in content
    # 图集字段在领域层仍保留（真实数据不丢），只是本渲染器不再投影它。
    assert _full_revision().itinerary.profiles[0].image_paths


# ── B07-C29：路线示意图（真实坐标投影） ────────────────────────────────────

def _two_stop_revision(lngs, lats, *, precision=LocationPrecision.EXACT):
    """按给定经纬度造一个两日各一站点的 revision（驱动示意图）。"""
    origin = LocationRef(raw_text="出发地", name="出发地", longitude="108.94",
                         latitude="34.34", admin_region="陕西省西安市",
                         precision=precision, source=LocationSource.PROVIDER)
    days = tuple(
        ItineraryDay(
            day_index=index,
            items=items_from_stops_and_blocks((ItineraryStop(
                heritage_id="heritage-" + str(index),
                location=LocationRef(
                    raw_text="站点" + str(index), name="站点" + str(index),
                    longitude=lngs[index - 1], latitude=lats[index - 1],
                    admin_region="陕西省", precision=precision,
                    source=LocationSource.HERITAGE_DB,
                ),
                preference_priority="manual",
            ),), (), id_seed=f"renderer-map-day-{index}"),
        )
        for index in (1, 2)
    )
    return ItineraryRevision(
        revision_id="rev-map", itinerary_id="itin-map",
        itinerary=CandidateItinerary(
            itinerary_id="itin-map", draft_id="draft-1", origin=origin,
            days=days,
        ),
        status=RevisionStatus.COMMITTED,
    )


def test_route_map_svg_is_numeric_only():
    """示意图的几何属性只能是数值：坐标是「数出来的」不是「拼出来的」。

    ``points``/``cx``/``cy``/``r``/``viewBox`` 的取值形态逐个核对——注入
    载荷若能进入这些属性位，必然是非数值字符。这里同时把住 B07-C29 放行
    ``<svg>`` 之后新增的属性面。

    B07-C37：文档里现在有**两类** svg（示意图 + 回纹装饰带），故逐个
    子树核对，取代原先"全文只有一个 svg"的全文档计数。
    """
    renderer = HtmlReportRenderer()
    revision = _two_stop_revision(["109.32", "110.09"], ["36.86", "34.57"])
    content = renderer.render(revision).content
    assert "<svg" in content
    number = r"^-?\d+(?:\.\d+)?$"
    for match in re.finditer(
        r'\b(points|cx|cy|r|x1|y1|x2|y2)="([^"]*)"', content
    ):
        key, value = match.groups()
        if key == "points":
            for pair in value.split(" "):
                parts = pair.split(",")
                assert len(parts) == 2, pair
                assert all(re.match(number, part) for part in parts), pair
        else:
            assert re.match(number, value), (key, value)
    # 每一个 svg 都必须声明数值 viewBox，且不得带事件属性或外链引用面
    # （href / xlink:href / src）。只取 svg 子树：图例色点用行内 style
    # 上色，那是模块调色板字面量。
    fragments = re.findall(r"<svg\b.*?</svg>", content, re.DOTALL)
    assert fragments, "至少应有示意图"
    for fragment in fragments:
        view_box = re.search(r'viewBox="([^"]*)"', fragment)
        assert view_box, fragment[:80]
        assert all(
            re.match(number, part) for part in view_box.group(1).split(" ")
        ), view_box.group(1)
        for tag, attrs in _structure(fragment).ordered:
            for key, _ in attrs:
                assert not key.startswith("on"), (tag, key)
                assert key not in {"href", "xlink:href", "src"}, (tag, key)


def test_route_map_projection_stays_inside_viewbox():
    """投影出的全部坐标必须落在 viewBox 内——极区/极端经度不得把点甩出
    画布。P5-c 起 viewBox 是内容包围盒的裁切（不再是固定 720×400），
    断言按**实际渲染出的 viewBox** 逐例核对，并夹在原画布量程内。"""
    renderer = HtmlReportRenderer()
    for lngs, lats in (
        (["109.32", "110.09"], ["36.86", "34.57"]),
        (["-179.9", "179.9"], ["80.0", "81.0"]),      # 北极高纬
        (["-179.9", "179.9"], ["-80.0", "-81.0"]),    # 南极高纬
        (["108.94", "108.95"], ["34.34", "34.35"]),  # 极小跨度
    ):
        content = renderer.render(
            _two_stop_revision(lngs, lats)).content
        assert "<svg" in content, (lngs, lats)
        box = re.search(r'viewBox="([^"]*)"[^>]*role="img"', content)
        assert box, (lngs, lats)
        x0, y0, width, height = (float(v) for v in box.group(1).split(" "))
        assert 0.0 <= x0 and 0.0 <= y0, (box.group(1), lngs, lats)
        assert x0 + width <= 720.0 and y0 + height <= 400.0, (
            box.group(1), lngs, lats)
        for key, lo, hi in (
            ("cx", x0, x0 + width), ("cy", y0, y0 + height),
        ):
            for value in re.findall(r'\b' + key + r'="([^"]*)"', content):
                assert lo - 1e-6 <= float(value) <= hi + 1e-6, (
                    key, value, box.group(1), lngs, lats)


def test_parse_coord_rejects_non_finite_and_out_of_range():
    """渲染器的坐标闸门（第二道防线）。

    领域层 ``_COORD_PATTERN`` 已在构造期拦住非数值与越界坐标；这里单测
    渲染器这一侧——它可能被直接喂入手工构造的对象（模块 docstring 已声明
    渲染器是纯函数、不假设调用方一定走过领域层），闸门必须自己站得住。
    """
    for bad in (None, "", "nan", "inf", "abc", "1e400", "999", "-999",
                True, object(), [1.0]):
        assert _parse_coord(bad, -180.0, 180.0) is None, bad
    assert _parse_coord("109.32", -180.0, 180.0) == pytest.approx(109.32)
    assert _parse_coord(-109.32, -180.0, 180.0) == pytest.approx(-109.32)
    # 量程边界含端点（±180 / ±90 本身是合法经纬度）。
    assert _parse_coord("180", -180.0, 180.0) == pytest.approx(180.0)
    assert _parse_coord("90", -90.0, 90.0) == pytest.approx(90.0)
    assert _parse_coord("90.1", -90.0, 90.0) is None


def test_route_map_omitted_without_enough_real_coordinates():
    """缺坐标就不画：不足两个有效点、或坐标全重合 → 整段省略。

    这是「不伪造」的红线——不能为了好看而给没有坐标的站点编一个位置。

    B07-C37：文档里另有回纹装饰带（``fret-band``）与类别标识
    （``heritage-mark``），它们是**纯装饰**、与坐标无关，故断言收窄到
    「路线示意图不出现」而不是「文档里没有 svg」——后者会随装饰元素增减
    反复失效，起不到守门作用。
    """
    renderer = HtmlReportRenderer()
    # 只有一个站有坐标。
    thin = renderer.render(
        _two_stop_revision(["109.32", None], ["36.86", None])).content
    # 只查**渲染出的 svg 子树**，不看类名字符串——``.map-wrap`` 之类的
    # CSS 规则恒定存在于 <style> 里，按字符串找类名会与样式表耦合
    # （且装饰带的类一改名就误报）。示意图的唯一标记是 <svg> 上带
    # ``role="img"``；装饰带是 ``aria-hidden``，据此可稳定区分。
    def _is_map_svg(fragment: str) -> bool:
        return 'role="img"' in fragment
    svgs = re.findall(r"<svg\b.*?</svg>", thin, re.DOTALL)
    assert not [_ for _ in svgs if _is_map_svg(_)], svgs
    # 两个站都无坐标。
    none = renderer.render(
        _two_stop_revision([None, None], [None, None])).content
    assert not [_ for _ in re.findall(r"<svg\b.*?</svg>", none, re.DOTALL)
                if _is_map_svg(_)]
    # 两个站坐标完全重合：没有可展示的分布（scale 无解）。
    same = renderer.render(
        _two_stop_revision(["109.32", "109.32"], ["36.86", "36.86"])).content
    assert not [_ for _ in re.findall(r"<svg\b.*?</svg>", same, re.DOTALL)
                if _is_map_svg(_)]


def test_route_map_caption_disclaims_straight_lines():
    """图上连线是直线示意，不得让用户误读为实际行车路径。"""
    content = HtmlReportRenderer().render(
        _two_stop_revision(["109.32", "110.09"], ["36.86", "34.57"])).content
    assert "不是实际行车路径" in content


# ── B07-C29：交互可及性（目录 / 折叠 / 打印 / 下载） ──────────────────────

def test_report_exposes_interaction_affordances():
    """报告带操作条：收起全部 / 打印 / 下载，三者都由脚本按 data-act 绑定。"""
    content = HtmlReportRenderer().render(_full_revision()).content
    # 只看正文部分——脚本常量里同样出现这些选择器串。
    markup = content.split("<script>")[0]
    assert 'data-act="fold"' in markup
    assert 'data-act="print"' in markup
    assert 'data-act="download"' in markup
    for action in ("fold", "print", "download"):
        assert 'data-act="' + action + '"' in REPORT_SCRIPT
    # 每日卡片带折叠标记（data-fold-head 由脚本绑定点击）。
    assert markup.count('data-fold="1"') == 2
    assert markup.count("data-fold-head") == 2
    # 打印样式必须隐藏操作条并强制展开折叠内容。
    print_block = _print_block(content)
    assert print_block, "报告必须带 @media print 块"
    assert ".report-bar" in print_block
    assert ".day-card.is-folded .day-body" in print_block


def test_toc_targets_exist_and_cover_every_section():
    """目录条目与实际锚点同源（B07-C29）：不悬空、不漏项、同序。

    目录是「点一下就跳过去」，锚点对不上就是坏功能。逐个核对 data-scroll
    指向的 id 都真实存在，且顺序与 section 出现顺序完全一致。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    section_ids = [
        dict(attrs).get("id") for tag, attrs in _structure(
            content).ordered if tag == "section"
    ]
    section_ids = [value for value in section_ids if value]
    assert section_ids, "报告必须有分段锚点"
    targets = re.findall(r'data-scroll="([^"]*)"', content)
    assert targets == section_ids
    for target in targets:
        assert 'id="' + target + '"' in content


def test_toc_omitted_when_fewer_than_two_sections():
    """段落不足两节时不出目录——单项目录是无意义的装饰。

    按元素而非类名断言：``.report-nav`` 这条 CSS 规则恒在样式表里。
    """
    itinerary = CandidateItinerary(
        itinerary_id="itin-thin", draft_id="draft-1", origin=_origin(),
    )
    revision = ItineraryRevision(
        revision_id="rev-thin", itinerary_id="itin-thin", itinerary=itinerary,
        status=RevisionStatus.COMMITTED,
    )
    content = HtmlReportRenderer().render(revision).content
    assert '<nav class="report-nav"' not in content
    assert 'id="sec-days"' not in content


# ── R3 输出承载与正常渲染 ─────────────────────────────────────────────────

def test_r3_rendered_report_rejects_empty_content():
    with pytest.raises(HarnessRuntimeError) as excinfo:
        RenderedReport(format="html", content="")
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
    with pytest.raises(HarnessRuntimeError) as excinfo:
        RenderedReport(format="txt", content="x")
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR


def test_render_committed_contains_expected_sections():
    renderer = HtmlReportRenderer()
    report = renderer.render(_full_revision())
    assert report.format == "html"
    for fragment in (
        "陕西非遗旅行规划报告",
        "逐日行程", "第 1 天", "第 2 天", "2026-10-01",
        "路线估算", "天气参考", "待确认与取舍", "行程假设",
        "rev-1",  # 版本追溯凭据（封面）
        "不含预订、支付或出票确认",
    ):
        assert fragment in report.content


def test_render_blocked_candidate_omits_empty_sections():
    """空值克制：blocked 候选（无 days/legs/weather/待确认）只渲染封面
    与尾注，不渲染占位假数据。"""
    itinerary = CandidateItinerary(
        itinerary_id="itin-blocked", draft_id="draft-1", origin=_origin(),
        pending_items=(
            ItineraryPendingItem(kind="missing_location", reason="缺坐标"),
        ),
    )
    revision = ItineraryRevision(
        revision_id="rev-b", itinerary_id="itin-blocked",
        itinerary=itinerary, status=RevisionStatus.COMMITTED,
    )
    content = HtmlReportRenderer().render(revision).content
    assert "逐日行程" not in content
    assert "路线估算" not in content
    assert "天气参考" not in content
    assert "行程假设" not in content
    assert "待确认事项" in content
    assert "陕西非遗旅行规划报告" in content


# ── B07-C21 叙述层：模型撰写的可读性文本进报告 ────────────────────────────


def _narrated_revision(name=INJECTION):
    """在完整 revision 上附加叙述（全部自由文本字段填注入载荷）。"""
    base = _full_revision(name=name)
    itinerary = dataclasses.replace(
        base.itinerary,
        narration=ItineraryNarration(
            overview=INJECTION,
            days=(NarrationDayNote(
                day_index=1, title=INJECTION_ATTR, note=INJECTION,
            ),),
            stops=(NarrationStopNote(
                heritage_id="heritage-1",
                highlight=INJECTION, tip=INJECTION_ATTR,
            ),),
            unverified=(INJECTION, "店铺营业时间请自行核实"),
        ),
    )
    return ItineraryRevision(
        revision_id=base.revision_id, itinerary_id=base.itinerary_id,
        itinerary=itinerary, status=base.status, created_at=base.created_at,
    )


def test_narration_sections_render_in_order():
    """总述/每日导读/单站看点提示/「补充建议」四类叙述均入报告。"""
    content = HtmlReportRenderer().render(_narrated_revision(name="安塞腰鼓")
                                          ).content
    for fragment in (
        "行程总述", "看点：", "提示：", "补充建议",
        "店铺营业时间请自行核实",
    ):
        assert fragment in content
    # P5-c：AI 免责不再整段铺垫正文，参考口径统一收在文末尾注。
    assert "以下内容由 AI 撰写" not in content
    assert "本报告由 AI 生成，仅供出行参考" in content


def test_practical_notes_live_with_daily_stops_and_background_block_removed():
    """P5-c：看点/提示留在逐日与项目卡片；「了解非遗背景」整块移除——
    报告为出行服务，背景知识与逐卡重复的免责不占版面；参考口径收拢为
    项目段尾一行。"""
    content = HtmlReportRenderer().render(_narrated_revision(name="安塞腰鼓")).content
    daily = content.split('id="sec-days"', 1)[1].split('id="sec-profiles"', 1)[0]
    assert "看点：" in daily
    assert "提示：" in daily
    assert "了解非遗背景" not in content
    assert "profile-background" not in content
    assert "各项目开放时间、门票与展演场次请以官方渠道公示为准" in content


def test_report_prompt_keeps_discretion_without_length_quotas():
    from Agent.prompts.travel_report_v1 import build_report_prompt
    prompt = build_report_prompt('{"note":"保留原始数据"}')
    assert '{"note":"保留原始数据"}' in prompt
    assert "不必凑字数" in prompt
    assert "没有有用内容就返回空内容" in prompt
    assert "免责声明不能替编造背书" in prompt
    assert "不要堆砌「待核实」" in prompt
    assert "80–200" not in prompt


def test_narration_text_is_escaped():
    """叙述是模型自由文本：注入载荷必须全部转义（与事实字段同闸）。

    B07-C29 起报告带脚本，故断言「注入载荷逐字不可执行」而非「整篇无
    ``<script>``」——见 test_r2_only_script_is_the_module_constant。
    """
    renderer = HtmlReportRenderer()
    content = renderer.render(_narrated_revision()).content
    assert INJECTION not in content
    assert INJECTION_ATTR not in content
    assert "&lt;script&gt;" in content
    # 补充建议列表项同样转义
    assert "&lt;script&gt;" in content.split("补充建议")[1]


def test_narration_absent_omits_all_narration_sections():
    """narration 缺席（payload v4 及更旧行）：叙述段整段省略。"""
    content = HtmlReportRenderer().render(_full_revision()).content
    assert "行程总述" not in content
    assert "补充建议" not in content
    assert "看点：" not in content


def test_empty_narration_omits_all_narration_sections():
    """narration 存在但全空（is_empty）：同样整段省略，不渲染空壳。"""
    base = _full_revision(name="安塞腰鼓")
    itinerary = dataclasses.replace(
        base.itinerary, narration=ItineraryNarration(),
    )
    revision = ItineraryRevision(
        revision_id=base.revision_id, itinerary_id=base.itinerary_id,
        itinerary=itinerary, status=base.status, created_at=base.created_at,
    )
    content = HtmlReportRenderer().render(revision).content
    assert "行程总述" not in content
    assert "补充建议" not in content
    assert "看点：" not in content


def _suggestion_narrated_revision(name=INJECTION):
    """在叙述上附加 P5-b 建议字段族（自由文本全部填注入载荷）。"""
    base = _narrated_revision(name=name)
    itinerary = dataclasses.replace(
        base.itinerary,
        narration=ItineraryNarration(
            overview=INJECTION,
            lodging=(NarrationLodgingNote(area=INJECTION_ATTR, note=INJECTION),),
            food=(NarrationFoodNote(area=INJECTION_ATTR, note=INJECTION_ATTR),),
            budget_notes=(NarrationBudgetNote(key=INJECTION_ATTR, note=INJECTION),),
            checklist=(NarrationChecklistItem(
                phase=INJECTION_ATTR, text=INJECTION, how=INJECTION_ATTR),),
        ),
    )
    return ItineraryRevision(
        revision_id=base.revision_id, itinerary_id=base.itinerary_id,
        itinerary=itinerary, status=base.status, created_at=base.created_at,
    )


def test_suggestion_sections_render_in_order():
    """P5-b：住宿锚点/美食/预算/出发前清单按序入报告并带固定口径尾注。"""
    content = HtmlReportRenderer().render(
        _suggestion_narrated_revision(name="安塞腰鼓")).content
    for fragment in (
        "住宿锚点", "美食与小吃", "预算视野", "出发前清单",
        "住宿只给区域锚点与理由", "以上为估算区间，不是报价",
        "勾选状态仅在本次打开时有效",
    ):
        assert fragment in content
    order = [content.index('id="' + sid + '"') for sid in (
        "sec-lodging", "sec-food", "sec-budget", "sec-open", "sec-checklist",
    )]
    assert order == sorted(order)


def test_suggestion_fields_are_escaped():
    """建议字段是模型自由文本：注入载荷必须全部转义（与事实字段同闸）。"""
    content = HtmlReportRenderer().render(
        _suggestion_narrated_revision()).content
    assert INJECTION not in content
    assert INJECTION_ATTR not in content


def test_suggestion_sections_omitted_without_data():
    """叙述只有旧四字段：建议四段整段省略（按段 id 断言，避开样式注释）。"""
    content = HtmlReportRenderer().render(
        _narrated_revision(name="安塞腰鼓")).content
    for fragment in ('id="sec-lodging"', 'id="sec-food"', 'id="sec-budget"',
                     'id="sec-checklist"', "预览注"):
        assert fragment not in content


def test_preview_notes_missing_suggestion_sections():
    """完整性自检只在预览：叙述在而建议段缺席 → 预览显式标注。"""
    renderer = HtmlReportRenderer()
    narrated = dataclasses.replace(
        _narrated_revision(name="安塞腰鼓"), status=RevisionStatus.CANDIDATE)
    preview = renderer.render_preview(narrated).content
    assert ("预览注：本次 AI 叙述未提供 出发前清单、住宿锚点、美食与小吃、"
            "预算视野 段。") in preview
    final = renderer.render(_narrated_revision(name="安塞腰鼓")).content
    assert "预览注" not in final


def test_checklist_is_interactive_and_grouped_by_phase():
    """出发前清单复用勾选交互：动态 data-check 键 + 阶段标题 + 渠道小字。"""
    content = HtmlReportRenderer().render(
        _suggestion_narrated_revision(name="安塞腰鼓")).content
    assert 'data-check="narrated-chk-0"' in content
    assert 'class="chk-phase"' in content
    assert 'class="chk-how"' in content


# ── B07-C37：非遗装饰（类别标识 + 回纹带） ──────────────────────────────

def test_category_mark_is_chosen_by_real_category_only():
    """类别标识按业务库真实 ``category`` 取，**取不到就不画**。

    三条纪律的守门：

    1. 命中已知类别 → 出一个 ``aria-hidden`` 的 svg（纯装饰，不进无障碍树）；
    2. 未命中 → **返回空串**，不猜、不兜底成"通用图形"（那会让每个项目
       都长出同一个纹样，等于假装自己知道类别）；
    3. 类别是**开放词表**（业务库可给任何真实取值），故断言按子串命中，
       而不是按全等。
    """
    for keyword, _ in _CATEGORY_MARKS:
        mark = _heritage_mark("传统" + keyword)
        assert mark.startswith('<svg class="heritage-mark"'), (keyword, mark)
        # 装饰不进无障碍树：读者靠文字标签识别，不靠图形。
        assert 'aria-hidden="true"' in mark
        # 不得带任何引用面或事件属性。
        for tag, attrs in _structure(mark).ordered:
            for key, _v in attrs:
                assert not key.startswith("on"), (tag, key)
                assert key not in {"href", "xlink:href", "src"}, (tag, key)
    # 未命中任何已知类别 → 不画。
    assert _heritage_mark("") == ""
    assert _heritage_mark("   ") == ""
    assert _heritage_mark("完全不相干的取值") == ""
    assert _heritage_mark(None) == ""
    assert _heritage_mark(123) == ""


def test_category_mark_is_reachable_for_real_category_values():
    """用**业务库真实取值**测，而不是拿常量自己测自己。

    初版的守门用例是 ``_heritage_mark("传统" + keyword)`` 遍历常量自身，
    于是构造出的是"传统游艺"这种**现实中不存在的**串——真实取值是
    「传统体育、游艺与杂技」，它同时含"体育"与"游艺"两个子串，而匹配
    是首次命中即返回。这条用例因此看不见"游艺条目排在末尾 ⇒ 永不可达"
    这个真实缺陷。
    """
    # 十类非遗的实际类别名（国标分类口径）。
    real_values = {
        "传统美术": "美术", "传统技艺": "技艺", "传统戏剧": "戏剧",
        "传统音乐": "音乐", "传统舞蹈": "舞蹈",
        "传统体育、游艺与杂技": "游艺",     # ← 复合名，两个子串都在
        "传统医药": "医药", "民俗": "民俗", "曲艺": "曲艺",
        "传统体育": "体育",                 # 纯体育，不含"游艺"
    }
    for value, expected_keyword in real_values.items():
        mark = _heritage_mark(value)
        assert mark, value
        expected = dict(_CATEGORY_MARKS)[expected_keyword]
        assert mark == (
            '<svg class="heritage-mark" viewBox="0 0 24 24" '
            'aria-hidden="true" focusable="false">'
            '<path d="' + expected + '"></path></svg>'
        ), (value, expected_keyword)
    # 复合名必须走「游艺」而不是「体育」——两条路径不同，图形不同。
    assert _heritage_mark("传统体育、游艺与杂技") != _heritage_mark("传统体育")


def test_category_mark_never_depends_on_project_identity():
    """**禁止"一项目一图形"**：图形只由 ``category`` 决定，与项目名/ID 无关。

    这是本项最容易在日后被违反的一条——给某个项目配专属纹样看起来很
    "用心"，但会让读者以为那纹样就是该项目的标志，而平台并无此事实。
    断言方式：同一类别下两个不同项目名，必须拿到**完全相同**的图形。
    """
    a = _heritage_mark("传统音乐")
    b = _heritage_mark("传统音乐")
    assert a == b and a != ""
    # 类别不同则图形不同（否则映射形同虚设）。
    assert _heritage_mark("传统音乐") != _heritage_mark("传统美术")


def test_fret_band_is_purely_decorative():
    """回纹带是**纯装饰**：每个 section 标题后一条，几何是模块常量。

    守两条：不得带引用面/事件属性；不得依赖数据（同一份报告里每条带子
    完全相同——带子若随内容变化，就说明混进了数据）。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    bands = re.findall(r'<svg class="fret-band".*?</svg>', content, re.DOTALL)
    assert bands, "每个段落标题后应有一条回纹带"
    assert len(bands) >= 2
    assert len(set(bands)) == 1, "回纹带不得随段落变化（那说明混进了数据）"
    for band in bands:
        assert 'aria-hidden="true"' in band
        for tag, attrs in _structure(band).ordered:
            for key, _v in attrs:
                assert not key.startswith("on"), (tag, key)
                assert key not in {"href", "xlink:href", "src"}, (tag, key)


# ── B07-C37：实用信息（静态通用事实） ────────────────────────────────────

def test_practical_section_is_static_and_disclaimed():
    """实用信息段是**静态通用事实**，且自带"非当地核实"标注。

    守纪律：内容与行程无关（同一份报告里只出现一次、不随 itinerary 变化）、
    勾选条目带 ``data-check`` 挂点、整段带免责句。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    assert 'id="sec-practical"' in content
    assert "非针对本次行程的当地核实结果" in content
    # 勾选条目必须真的存在——这正是 B07-C37 修的那个空壳（此前
    # data-check 只出现在脚本里，正文零条目）。
    items = re.findall(r'<li class="check-item" data-check="([^"]+)"', content)
    assert items, "勾选清单必须有真实条目（否则 data-check 是空壳）"
    assert len(items) == len(set(items)), "勾选键必须唯一"
    assert set(items) == {key for key, _t in _PACKING_CHECKLIST}
    # 每条都带 aria-pressed（脚本按它切换，缺了就"点了没反应"）。
    assert content.count('aria-pressed="false"') >= len(items)
    # 通用紧急号码：不写任何地点化的东西。
    for number in ("110", "120", "119", "122"):
        assert number in content, number


def test_practical_section_says_nothing_about_this_trip():
    """实用信息**不得**出现任何与本次行程绑定的断言。

    守的是"绝不编造"的红线：景区开放时间、门票、预约方式平台无事实来源。

    口径不能是"整段不含这些词"——本段的**免责句本身**就要提到"开放时间、
    门票、预约……请以官方渠道公示为准"，那是**否定式指引**（把责任推回官方
    渠道），恰恰是本段该有的东西。所以改为按**肯定式断言**检测：黑名单词
    后面跟着时间/价格/动作的具体取值（如"8:30""XX 元""需提前预约"）才算
    违规；后面跟着"以官方渠道为准"这类免责指向是允许的。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    body = content[content.index('id="sec-practical"'):]
    body = body[:body.index("</section>")]
    # 肯定式断言 = 黑名单词附近出现具体取值（数字时刻 / 金额 / 预约动作）。
    claims = re.findall(
        r"(开放时间|门票|票价|场次|开馆|营业|预约)"
        r"[^。]{0,12}?(\d{1,2}[:：]\d{2}|\d+\s*元|需(提前)?预约|请提前)",
        body,
    )
    assert not claims, claims
    # 免责指向必须仍在：把"以官方渠道为准"删掉才是真问题。
    assert "以官方渠道公示为准" in body


# ── B07-C37：返回顶部 ───────────────────────────────────────────────────

def test_to_top_button_is_wired_to_the_script():
    """返回顶部按钮与脚本挂点同名：少一个就整体失效。

    沿用 B07-C29 灯箱那条"看着能点就得真能点"的探针口径。
    """
    content = HtmlReportRenderer().render(_full_revision()).content
    assert 'id="report-to-top"' in content
    assert "report-to-top" in REPORT_SCRIPT
    # 图标按钮必须有无障碍名（否则读屏只念一个箭头符号）。
    assert 'aria-label="返回顶部"' in content
    # 打印时必须隐藏（页脚位置会印到纸上）。
    print_block = _print_block(content)
    assert print_block
    assert ".to-top" in print_block


# ── B07-C37：交通方式前缀（命名约定，判据从严） ────────────────────────

def _travel_block(label: str):
    return ItineraryTimeBlock(
        kind="travel", start_time="10:00", end_time="11:00", label=label,
        duration_minutes=60, distance_km=32.4,
        information_status=InformationStatus.ESTIMATED,
    )


def _clean_stop():
    """干净站名的站点（``_stop`` 默认名是注入载荷，按名匹配时对不上）。"""
    return _stop(name="站点A")


def _mode_revision(legs, block_label="前往 站点A"):
    """构造一份带时间轴与路线腿的最小 revision（驱动交通方式前缀）。"""
    base = _full_revision()
    stop = _clean_stop()
    return dataclasses.replace(
        base,
        itinerary=dataclasses.replace(
            base.itinerary,
            days=(ItineraryDay(
                day_index=1,
                items=items_from_stops_and_blocks(
                    (stop,), (_travel_block(block_label),),
                    id_seed="renderer-mode-day",
                ),
                plan_date="2026-10-01",
            ),),
            legs=legs or (ItineraryLeg(
                from_location=_origin(), to_location=stop.location,
                transport_mode="self_driving", distance_km=32.4,
                duration_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ),),
        ),
    )


class TestTravelModeHint:
    """按站点名匹配路线腿的四种分支（这段逻辑此前零覆盖）。

    它依赖 ``_TRAVEL_LABEL_PREFIX`` 与引擎那行
    ``label = "前往 " + leg.to_location.name`` 的**字符串约定**，是最该有
    守门用例的地方。
    """

    def test_unique_match_shows_the_mode(self):
        content = HtmlReportRenderer().render(_mode_revision(())).content
        assert "自驾 32.4 公里" in content

    def test_same_name_same_mode_still_shows(self):
        """同名但方式相同：显示仍然正确，不该退回空串。"""
        stop = _clean_stop()
        legs = tuple(
            ItineraryLeg(
                from_location=_origin(), to_location=stop.location,
                transport_mode="self_driving", distance_km=32.4,
                duration_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ) for _ in range(2)
        )
        content = HtmlReportRenderer().render(_mode_revision(legs)).content
        assert "自驾 32.4 公里" in content

    def test_same_name_different_modes_shows_nothing(self):
        """同名但方式不同：归属不可判 ⇒ 不显示（宁可少一个词）。"""
        stop = _clean_stop()
        legs = (
            ItineraryLeg(
                from_location=_origin(), to_location=stop.location,
                transport_mode="self_driving", distance_km=32.4,
                duration_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ),
            ItineraryLeg(
                from_location=_origin(), to_location=stop.location,
                transport_mode="public_transport", distance_km=32.4,
                duration_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ),
        )
        content = HtmlReportRenderer().render(_mode_revision(legs)).content
        assert "自驾 32.4 公里" not in content
        assert "32.4 公里" in content, "距离本身仍要显示"

    def test_unknown_mode_in_vocabulary_is_not_shown(self):
        """方式不在受控词表 ⇒ **时间轴上**不显示（开放词表不猜语义）。

        注意断言范围：「路线估算」段本来就按
        ``_TRANSPORT_LABELS.get(mode, mode)`` **原样呈现**未知方式（开放
        词表不猜测语义，既有纪律），所以 ``teleport`` 出现在报告里是对的。
        这里守的是时间轴那一处不得拿未受控的词去拼前缀。
        """
        stop = _clean_stop()
        legs = (ItineraryLeg(
            from_location=_origin(), to_location=stop.location,
            transport_mode="teleport", distance_km=32.4, duration_minutes=60,
            information_status=InformationStatus.ESTIMATED,
        ),)
        content = HtmlReportRenderer().render(_mode_revision(legs)).content
        meta = re.findall(r'<span class="tl-meta">([^<]+)', content)
        assert meta, "时间轴应当渲染出行车行"
        assert not any("teleport" in item for item in meta), meta
        assert "32.4 公里" in content

    def test_polluted_label_shows_nothing(self):
        """label 被数据污染（非「前往 」开头）⇒ 不切、不猜。"""
        content = HtmlReportRenderer().render(
            _mode_revision((), block_label="恶意 <b>标签</b>")
        ).content
        assert "&lt;b&gt;标签&lt;/b&gt;" in content, "仍须正确转义"
        assert "自驾 32.4 公里" not in content
