# -*- coding: utf-8 -*-
"""HTML 报告渲染器（B07-C14）：结构化行程的安全 HTML 投影。

安全投影硬约束（契约测试锁定，扩字段时不得破坏）：

- 固定模板：全部动态文本经 ``html.escape(..., quote=True)`` 后插入，
  插值**只允许出现在元素文本位置**。B07-C37 起模板**不生成任何
  ``src=``/``href=`` 属性**——图集与灯箱随自包含方案下线，剩余的
  ``<svg>`` 装饰几何全部是模块常量字面量（见 :data:`_CATEGORY_MARKS`
  与 :func:`_fret_band`），故连属性位都没有；
- **自包含红线**（B07-C37）：报告是**导出件**，主场景是离线读 / 打印 /
  转发。CSP 只在服务端响应头里生效，``file://`` 下完全不设防——任何指向
  站外的引用都会「站内好好的、导出后失效」且无任何报错。故守卫测试
  ``test_report_carries_no_external_reference`` 按「零外部引用」把关。
- 唯一的 ``<script>`` 是本模块的固定字面量 :data:`REPORT_SCRIPT`（目录
  跳转 / 清单勾选 / 每日折叠 / 返回顶部 / 打印 / 下载六项交互），**内容
  零插值**；其 CSP 放行由 :func:`report_script_csp_source` 从同一常量推导
  的内容哈希给出——注入的 ``<script>`` 哈希不匹配，浏览器照样拒绝执行
  （B07-C29，取代原「整篇禁脚本」约束）；
- 无外部资源（CDN 字体/脚本/图片一律不引用）、样式全部内联（陕西非遗
  站点红/金/米白视觉 + ``@media print`` 可打印）；
- 路线示意图放行 ``<svg>``（B07-C29）：几何只由**数值化坐标**与固定
  字面量构成——坐标经 :func:`_parse_coord` 解析为有限浮点后统一格式化，
  项目名只进 ``<text>`` 文本位与 ``<title>`` 子元素，不进任何属性值；
  不足两个有效坐标即整段省略（绝不编造坐标补形）；
- 空值克制：无内容段落整段省略，不渲染占位假数据；不可靠数据按
  ``information_status`` 如实标注（不把估算渲染成确认值）；
- 正式 render 输入仅接受 ``COMMITTED``；C50 render_preview 可只读渲染
  CANDIDATE/APPROVED，标明尚未保存且不创建正式产物。
  正式报告仍只渲染已最终确认的不可变版本；渲染器不访问仓储、不产生
  Artifact（落库属协调器事务职责）。

模板为 C14 基础版：封面总览 / 逐日行程 / 路线估算 / 天气参考 /
待确认与取舍 / 假设与尾注；七段完整化与信息真实性细验属 C14.1。
B07-C29 视觉重做：分层封面 / 统计卡 / 路线示意图 / 每日色带时间轴 /
图集大图与操作条；段落集合与转义闸门不变。
B07-C37：**项目图集与灯箱整体下线**（自包含红线，见上），代之以非遗
装饰（按 ``category`` 的类别标识 + 回纹分隔带）、实用信息段（静态通用
事实 + 可勾选行前准备）、返回顶部、打印态封面改浅色、时间轴补交通方式。
"""

from __future__ import annotations

import base64
import hashlib
import html
import math
from datetime import date, datetime

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.itinerary.travel_planning import (
    InformationStatus,
    ItineraryRevision,
    RenderedReport,
)
from Agent.runtime import HarnessRuntimeError

__all__ = [
    "HtmlReportRenderer",
    "REPORT_SCRIPT",
    "report_script_csp_source",
]

#: 域词表的报告呈现标签（未知取值原样呈现——开放词表不猜测语义）。
_STATUS_LABELS = {
    InformationStatus.CONFIRMED: "已确认",
    InformationStatus.ESTIMATED: "估算值",
    InformationStatus.UNAVAILABLE: "暂无数据",
    InformationStatus.NEEDS_CONFIRMATION: "待确认",
}
_PRIORITY_LABELS = {
    "manual": "手动选择",
    "favorites": "收藏推荐",
    "knowledge_fill": "知识库补充",
}
_TRANSPORT_LABELS = {
    "self_driving": "自驾",
    "public_transport": "公共交通",
    "charter": "包车",
    "walking_transfer": "步行接驳",
}
_PENDING_KIND_LABELS = {
    "missing_location": "项目地点信息缺失",
    "ambiguous_location": "地点解析存在多个候选",
    "unresolvable_location": "地点暂无法解析",
    "provider_unavailable": "路线/解析能力暂不可用",
    "weather_unavailable": "天气窗口暂不可用",
    "not_in_scope": "参考信息",
    "other": "其他待确认",
}

#: 「not_in_scope」条目的正文由渲染器落笔（P5-c）：该 kind 的 reason 是
#: 平台能力口径而非行程数据，与标签同源统一措辞；历史报告里存的旧文案
#: （"不在平台事实范围内"）不再原样进入正文。
_NOT_IN_SCOPE_TEXT = "开放时间、门票与展演场次请以官方渠道公示为准"

_TIME_BLOCK_KIND_LABELS = {
    "travel": "行车",
    "visit": "项目停留",
    "meal": "用餐时段",
    "rest": "休息与住宿准备",
}

#: 当日条目 kind 的展示标签（P5-a；与逐站时间轴的时间块词表分离——
#: 条目的 kind 取值见 ``ItineraryRevision`` 条目白名单）。
_CANDIDATE_ITEM_KIND_LABELS = {
    "heritage": "非遗参观", "dining": "餐饮", "poi": "游览点",
    "transport": "交通衔接", "lodging": "住宿", "rest": "休息",
    "optional": "可选安排",
}

#: 行车块 ``label`` 的固定前缀（B07-C37）。与引擎构造 travel 块时的写法
#: 一一对应（``"前往 " + leg.to_location.name``）；:func:`_travel_mode_hint`
#: 据此从标签切出站点名去匹配路线腿。**两边必须同时改**——只改一边会让
#: 交通方式静默消失（不报错，只是没显示）。
_TRAVEL_LABEL_PREFIX = "前往 "

_TRADEOFF_KIND_LABELS = {
    "dropped_conflict": "因路线冲突未安排",
    "reordered": "顺序调整",
    "time_constraint": "时间限制",
    "other": "其他取舍",
}

#: 逐日色带配色（B07-C29）：按日序取模循环，只作视觉区分，不承载语义。
_DAY_ACCENTS = (
    "#c1302e", "#8a6f3a", "#2f6b63", "#7a4a6b", "#a4471f", "#3f5b8b",
)

#: 非遗装饰图形（B07-C37）：按**业务库真实字段** ``category`` 映射的类别标识。
#:
#: 纪律（B07-C37 裁定，缺一不可）：
#:
#: 1. 只按**类别**（多个项目共享的粗粒度分类）取图形，**禁止"一项目一图形"**
#:    ——给单个项目配专属纹样会让读者误以为那纹样就是该项目的标志，
#:    而平台并无此事实，那是编造。
#: 2. 键只取**受控词表的子串**（:func:`_heritage_mark` 的匹配口径），
#:    未命中任何类别时**不渲染图形**，不猜、不兜底。
#: 3. 图形是纯装饰，不承载任何数量、等级、距离等可读数据；文本标签始终
#:    与图形并存，图形只是强化识别。
#:
#: 每个值是一段 ``viewBox="0 0 24 24"`` 内的路径字面量（``d`` 属性），
#: 笔画为 ``currentColor``，由 CSS 的 ``.heritage-mark path { stroke }``
#: 着色——**零插值、零外部引用**，与 C29 的 SVG 纪律同源。
_CATEGORY_MARKS: tuple[tuple[str, str], ...] = (
    # 传统美术（剪纸意象：对称折线）
    ("美术", "M3 12 Q7 5 12 12 Q17 19 21 12"),
    # 传统技艺
    ("技艺", "M4 18 L12 4 L20 18 M7 18 L12 11 L17 18"),
    # 传统戏剧
    ("戏剧", "M3 7 Q12 3 21 7 Q12 11 3 7 M6 10 Q12 14 18 10"),
    # 传统音乐
    ("音乐", "M9 19 V6 L20 4 V17 M9 19 Q6 19 6 16 Q6 13 9 13 Q12 13 12 16 "
            "Q12 19 9 19 M20 17 Q17 17 17 14 Q17 11 20 11"),
    # 传统舞蹈
    ("舞蹈", "M12 4 Q15 8 12 12 Q9 16 12 20 M6 8 Q12 6 18 8"),
    # 传统医药
    ("医药", "M6 4 H10 V10 H6 Z M14 4 H18 V10 H14 Z M6 14 H18 V20 H6 Z"),
    # 民俗
    ("民俗", "M4 6 Q12 2 20 6 M6 11 H18 M6 15 H18 M8 19 H16"),
    # 曲艺
    ("曲艺", "M5 6 H19 M5 11 H19 M5 16 H12 M15 14 L19 19 M19 14 L15 19"),
    # 传统体育、游艺与杂技（业务库的**实际类别名**）：这一条必须排在
    # 「体育」**之前**——真实取值「传统体育、游艺与杂技」同时含"体育"与
    # "游艺"两个子串，而 :func:`_heritage_mark` 首次命中即返回，排在后面
    # 就永远命中不到（初版把它放在末尾，属不可达条目）。
    ("游艺", "M4 12 Q12 4 20 12 Q12 20 4 12 Z M12 9 V15 M9 12 H15"),
    # 纯「体育」（不含"游艺"时命中，如"传统体育"）
    ("体育", "M12 3 L20 8 L16 17 H8 L4 8 Z M12 3 V20"),
)

#: 出行清单条目（B07-C37）：``(稳定键, 展示文本)``。
#:
#: 键是模块内字面量（不是数据），既作 ``data-check`` 的身份、也作下载复位时
#: 的一致性依据。条目本身是**通用出行事项**——不随行程变化、不需要核实
#: "这一次"的事实，故可静态给出；它们**不是**平台对用户的推荐。
_PACKING_CHECKLIST: tuple[tuple[str, str], ...] = (
    ("id-card", "身份证件（景区购票与安检常用）"),
    ("phone-charger", "手机与充电器"),
    ("comfortable-shoes", "适合长时间步行的鞋"),
    ("sun-protection", "防晒用品（户外参观占比高）"),
    ("water-bottle", "饮水容器"),
    ("power-bank", "充电宝（注意乘车与景区安检规定）"),
    ("ticket-record", "预约凭证或购票记录截图"),
    ("weather-layer", "便于增减的衣物（按当日天气调整）"),
)

#: 紧急联系方式（B07-C37）：全国统一号码，**非当地核实**（见免责句）。
#: ``(标签, 号码, 补充说明)``。
_EMERGENCY_NUMBERS: tuple[tuple[str, str, str], ...] = (
    ("报警", "110", "（全国统一）"),
    ("急救", "120", "（全国统一）"),
    ("消防", "119", "（全国统一）"),
    ("交通事故", "122", "（全国统一）"),
)

#: 参观通则（B07-C37）：文博与非遗场所的**通用**参观礼仪，不是任何具体
#: 场馆的现场规定——后者平台无事实来源。
_VISIT_ETIQUETTE: tuple[str, ...] = (
    "室内展陈与文物区域通常禁止使用闪光灯、自拍杆与三脚架",
    "多数展柜与遗址区域禁止触摸、跨越与投掷物品",
    "带儿童参观展演时注意保持安静、勿在演出中走动",
    "部分场所对无人机与航拍有限制，出行前查看当地公告",
    "拍摄前留意现场标识的拍摄限制标记",
)

#: 实用信息段的统一免责句（B07-C37）：这些是**通用信息**，不是对本次行程
#: 当地情况的核实结果。
_PRACTICAL_DISCLAIMER = (
    "以上为通用信息与通用参观通则，非针对本次行程的当地核实结果；"
    "开放时间、门票、预约与展演场次请以官方渠道公示为准。"
)

#: 非遗装饰分隔纹（B07-C37）：固定几何的连续回纹带，**纯装饰**、
#: 不承载任何语义。``viewBox`` 宽 120 高 8，横向平铺。
_FRET_BAND = (
    "M0 8 L0 4 L20 4 L20 0 L40 0 L40 4 L60 4 L60 0 L80 0 "
    "L80 4 L100 4 L100 0 L120 0 L120 8"
)

#: 路线示意图画布尺寸（CSS 像素；viewBox 与之一致，不缩放坐标）。
_MAP_WIDTH = 720.0
_MAP_HEIGHT = 400.0
_MAP_PADDING = 54.0
#: viewBox 最小宽高（P5-c）：内容包围盒过小时给一个仍能读标注的画布
#: （居中放置），避免少量锚点时贴边或退化。
_MAP_MIN_WIDTH = 460.0
_MAP_MIN_HEIGHT = 250.0
#: 标签盒估算尺寸（11px 字高约 15px；中文按全宽计）。仅用于去重叠排布，
#: 不参与任何缩放计算——估算偏大只是让标签排得松一点，不会压字。
_MAP_LABEL_WIDTH_PER_CHAR = 11.5
_MAP_LABEL_HEIGHT = 15.0
#: 点位最小间距（像素）：小于该距离视为视觉上重叠，触发错开。
_MAP_PIN_CLEARANCE = 23.0

#: 报告内交互脚本（B07-C29 建；B07-C37 改）：**固定字面量，零插值**——不
#: 接受任何渲染期数据，因此可以对整段内容取 SHA-256 作为唯一的 CSP 放行源。
#: 脚本只做六件事：目录平滑跳转、出行清单勾选（内存态）、每日卡片折叠、
#: 返回顶部、打印、下载单文件 HTML；每一步都包在 try/catch 里，宿主沙箱
#: 未放行该能力时静默降级，不抛错、不改动正文。
#:
#: B07-C37 移除了原「图集看大图」（灯箱）：图集随自包含方案整体下线，
#: 留着一个永不触发的灯箱容器是死代码。
#:
#: 注意：本常量不得出现 ``</script>`` 字面量，也不得读取/写入 localStorage
#: ——报告在 ``sandbox="allow-scripts"``（不带 allow-same-origin）下运行，
#: 文档源为不透明源，访问存储会抛 SecurityError。（下载件在 ``file://``
#: 下不受此限，但站内预览才是首次打开的那一份，故维持不碰存储。）
REPORT_SCRIPT = r"""
(function () {
  'use strict';
  var doc = document;
  var hostToken = null;
  window.addEventListener('message', function (event) {
    var body = event.data;
    if (event.source === window.parent && window.parent !== window && body
        && Object.keys(body).length === 2 && body.type === 'heritage-report-session'
        && typeof body.token === 'string' && /^[0-9a-f-]{7,80}$/.test(body.token)) {
      hostToken = body.token;
    }
  });

  function each(selector, handler) {
    var nodes = doc.querySelectorAll(selector);
    for (var i = 0; i < nodes.length; i++) { handler(nodes[i]); }
  }

  /* ① 目录平滑跳转：data-scroll 指向目标段 id。 */
  doc.addEventListener('click', function (event) {
    var node = event.target;
    while (node && node !== doc.body && !(node.getAttribute
            && node.getAttribute('data-scroll'))) {
      node = node.parentNode;
    }
    if (!node || node === doc.body) { return; }
    var target = doc.getElementById(node.getAttribute('data-scroll'));
    if (!target) { return; }
    event.preventDefault();
    try {
      target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    } catch (error) { target.scrollIntoView(); }
  });

  /* ② 出行清单勾选：仅内存态（站内预览不透明源下无存储可用）。
        清单项与每日卡片标题都标了 role="button" 并进了 Tab 序列，故
        **必须**同时支持键盘激活：ARIA 对 role="button" 的强制要求是
        Enter 与 Space 都能触发。只绑 click 的话，键盘用户 Tab 得到、
        按键无反应，而读屏仍把它播报成可用的切换按钮。 */
  function onActivate(node, handler) {
    node.addEventListener('click', handler);
    node.addEventListener('keydown', function (event) {
      if (event.key !== 'Enter' && event.key !== ' '
          && event.key !== 'Spacebar') { return; }
      event.preventDefault();
      handler(event);
    });
  }

  var checked = {};
  each('[data-check]', function (item) {
    item.setAttribute('aria-pressed', 'false');
    onActivate(item, function () {
      var key = item.getAttribute('data-check');
      checked[key] = !checked[key];
      item.classList.toggle('is-done', !!checked[key]);
      item.setAttribute('aria-pressed', checked[key] ? 'true' : 'false');
    });
  });

  /* ③ 每日卡片折叠：点标题行切换，工具条按钮整篇收放。 */
  var FOLD_LABEL_OPEN = '收起全部';
  var FOLD_LABEL_ALL = '展开全部';
  function foldAll() { return doc.querySelectorAll('[data-fold]').length; }
  function foldedCount() {
    return doc.querySelectorAll('[data-fold].is-folded').length;
  }
  function syncFold() {
    var folded = foldedCount();
    var label = (folded > 0 && folded === foldAll()) ? FOLD_LABEL_ALL
      : FOLD_LABEL_OPEN;
    each('[data-act="fold"]', function (button) { button.textContent = label; });
  }
  each('[data-fold-head]', function (head) {
    onActivate(head, function () {
      var card = head.parentNode;
      while (card && card !== doc.body && !card.getAttribute('data-fold')) {
        card = card.parentNode;
      }
      if (!card || card === doc.body) { return; }
      card.classList.toggle('is-folded');
      syncFold();
    });
  });
  each('[data-act="fold"]', function (button) {
    button.addEventListener('click', function () {
      var open = foldedCount() === foldAll();
      each('[data-fold]', function (card) {
        card.classList.toggle('is-folded', !open);
      });
      syncFold();
    });
  });
  syncFold();

  /* ④ 返回顶部：滚动超过一屏才显形，纯样式切换，状态不入存储。 */
  var toTop = doc.getElementById('report-to-top');
  if (toTop) {
    var syncTop = function () {
      var show = (doc.documentElement.scrollTop || 0) > 420;
      toTop.classList.toggle('is-on', show);
    };
    toTop.addEventListener('click', function () {
      try {
        doc.documentElement.scrollTo({ top: 0, behavior: 'smooth' });
      } catch (error) {
        doc.documentElement.scrollTop = 0;
      }
    });
    doc.addEventListener('scroll', syncTop, { passive: true });
    syncTop();
  }

  /* ⑤ 打印（浏览器「打印 / 存为 PDF」；@media print 已隐藏操作条）。 */
  each('[data-act="print"]', function (button) {
    button.addEventListener('click', function () {
      if (window.parent !== window) {
        button.textContent = '请下载 HTML 后在浏览器打印';
        return;
      }
      try { window.print(); } catch (error) { button.textContent = '打印未完成，请使用浏览器菜单'; }
    });
  });

  /* ⑥ 下载单文件 HTML：序列化当前文档，样式与脚本随文件自带。
        下载件必须是**报告本身**，不是「用户当时看到的那个界面」——先克隆
        再抹掉运行期痕迹，否则折叠/勾选会被一并存进去：下载下来
        打开是一张空白页（正文全折叠），按钮文案还停在「展开全部」。
        痕迹清单必须**与实际运行态一一对应**：`.is-folded`（每日折叠）、
        `.is-done`（清单勾选）、`.is-on`（返回顶部的滚动显形）。
        B07-C37 起原 `.is-open` 已移除——那是灯箱的运行态，灯箱随图集
        整体下线后无处产生，留着是永不命中的死代码。 */
  each('[data-act="download"]', function (button) {
    button.addEventListener('click', function () {
      if (window.parent !== window) {
        if (hostToken) window.parent.postMessage({ type: 'heritage-report-download', token: hostToken }, '*');
        else button.textContent = '请使用预览上方的下载按钮';
        return;
      }
      try {
        var clone = doc.documentElement.cloneNode(true);
        var transient = clone.querySelectorAll(
          '.is-folded, .is-done, .is-on');
        for (var i = 0; i < transient.length; i++) {
          transient[i].classList.remove('is-folded');
          transient[i].classList.remove('is-done');
          transient[i].classList.remove('is-on');
        }
        /* 运行期改写过的文本与 ARIA 也要复原：勾选项清掉 is-done 后
           aria-pressed 若还留着 true，就与视觉状态自相矛盾。 */
        var checks = clone.querySelectorAll('[data-check]');
        for (var j = 0; j < checks.length; j++) {
          checks[j].setAttribute('aria-pressed', 'false');
        }
        var folds = clone.querySelectorAll('[data-act="fold"]');
        for (var k = 0; k < folds.length; k++) {
          folds[k].textContent = FOLD_LABEL_OPEN;
        }
        var source = '<!DOCTYPE html>\n' + clone.outerHTML;
        var blob = new Blob([source], { type: 'text/html;charset=utf-8' });
        var url = URL.createObjectURL(blob);
        var link = doc.createElement('a');
        link.setAttribute('href', url);
        link.setAttribute('download', '陕西非遗旅行规划报告.html');
        doc.body.appendChild(link);
        link.click();
        doc.body.removeChild(link);
        window.setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
      } catch (error) { button.textContent = '下载未完成，请使用浏览器另存为'; }
    });
  });
})();
"""


def report_script_csp_source() -> str:
    """由 :data:`REPORT_SCRIPT` 推导的 CSP ``script-src`` 源（内容哈希）。

    单一真相：脚本改了哈希跟着变，不会与引用它的 CSP 头脱节。返回值形如
    ``'sha256-<base64>'``；CSP 里以内容哈希放行时，浏览器只执行**字节完全
    一致**的那一段脚本，任何注入的内联脚本都因哈希不匹配被拒。
    """
    digest = hashlib.sha256(REPORT_SCRIPT.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def _parse_coord(value: object, low: float, high: float) -> float | None:
    """坐标解析闸门：只收有限且在量程内的浮点，其余返回 ``None``。

    ``None`` 即「该点不进示意图」——不猜测、不用 0 或默认值顶替。
    ``bool`` 显式排除：``float(True) == 1.0``，不拦就会把布尔当经度用
    （与领域层其他数值字段的 ``isinstance(x, bool)`` 前置校验同口径）。
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < low or number > high:
        return None
    return number


def _fmt(value: float) -> str:
    """SVG 数值格式化：统一两位小数并去掉负零，杜绝科学计数法。"""
    text = format(round(value, 2), ".2f")
    return "0" if text == "-0.00" else text

_TEMPLATE_HEAD = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>陕西非遗旅行规划报告</title>
<style>
:root {
  color-scheme: light;
  --ink: #2f2820;
  --ink-2: #574c3d;
  --muted: #8d8067;
  --line: #e5d9bb;
  --line-soft: #f0e7d1;
  --paper: #fffdf7;
  --cream: #faf6ec;
  --red: #c1302e;
  --red-deep: #8e1f1d;
  --gold: #b08d3f;
  --gold-deep: #8a6f3a;
  --jade: #2f6b63;
  --shadow: 0 1px 2px rgba(90, 68, 24, .05), 0 10px 26px rgba(120, 96, 48, .07);
}
* { box-sizing: border-box; margin: 0; padding: 0; }
html { scroll-behavior: smooth; }
body {
  font-family: -apple-system, "Segoe UI", "Microsoft YaHei",
               "PingFang SC", sans-serif;
  background-color: var(--cream);
  background-image:
    radial-gradient(circle at 10% 4%, rgba(193, 48, 46, .05), transparent 40%),
    radial-gradient(circle at 92% 2%, rgba(176, 141, 63, .09), transparent 36%);
  background-repeat: no-repeat;
  color: var(--ink); font-size: 15px; line-height: 1.85;
  padding: 0 16px 44px;
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
}
.report { max-width: 900px; margin: 0 auto; }

/* ① 顶部操作条（打印时隐藏，见 @media print） */
.report-bar {
  position: sticky; top: 0; z-index: 9;
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; flex-wrap: wrap;
  background: rgba(250, 246, 236, .93);
  border-bottom: 1px solid var(--line);
  padding: 9px 2px; margin-bottom: 16px;
}
.bar-title {
  font-size: 13px; color: var(--gold-deep); letter-spacing: 1px;
}
.bar-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.bar-btn {
  font: inherit; font-size: 12.5px; cursor: pointer;
  color: var(--ink-2); background: var(--paper);
  border: 1px solid var(--line); border-radius: 999px;
  padding: 5px 14px; transition: all .15s ease;
}
.bar-btn:hover { border-color: var(--gold); color: var(--gold-deep); }
.bar-btn.is-primary {
  background: linear-gradient(135deg, var(--red-deep), var(--red));
  border-color: var(--red-deep); color: #fff6e8;
}
.bar-btn.is-primary:hover { filter: brightness(1.08); color: #fff6e8; }

/* ② 分层封面 */
.hero {
  position: relative; overflow: hidden;
  background: linear-gradient(135deg, #7d1b19, #b52c2a 46%, #8e3a1c);
  color: #fdf3e2; border-radius: 14px;
  padding: 34px 30px 26px; margin-bottom: 18px;
  box-shadow: 0 12px 30px rgba(120, 30, 24, .22);
}
.hero::after {
  content: ""; position: absolute; inset: 0;
  background-image:
    radial-gradient(circle at 88% -10%, rgba(255, 226, 168, .22), transparent 45%),
    radial-gradient(circle at 4% 110%, rgba(255, 226, 168, .16), transparent 42%);
  pointer-events: none;
}
.hero-kicker {
  position: relative; font-size: 12px; letter-spacing: 3px;
  color: #f2d59a; margin-bottom: 10px;
}
.hero h1 {
  position: relative; font-size: 30px; letter-spacing: 3px;
  line-height: 1.35; font-weight: 700; color: #fff8ec;
}
.hero-rule {
  position: relative; height: 5px; width: 96px; margin: 14px 0 12px;
  background-image: repeating-linear-gradient(
    90deg, rgba(255, 226, 168, .95) 0 11px, transparent 11px 19px);
}
.hero-lead {
  position: relative; font-size: 14px; color: #f6e3c4; letter-spacing: .5px;
}
.hero-chips {
  position: relative; list-style: none; display: flex; flex-wrap: wrap;
  gap: 8px; margin-top: 18px;
}
.hero-chips li {
  font-size: 12.5px; color: #fff4e2;
  background: rgba(255, 245, 226, .14);
  border: 1px solid rgba(255, 226, 168, .34);
  border-radius: 999px; padding: 4px 13px;
}
.hero-chips .k { color: #f0cf94; margin-right: 5px; }
.hero-chips .v { color: #fff4e2; }

/* ③ 目录 */
.report-nav {
  display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px;
}
.report-nav button {
  font: inherit; font-size: 12.5px; cursor: pointer;
  color: var(--gold-deep); background: var(--paper);
  border: 1px solid var(--line); border-radius: 999px;
  padding: 5px 14px;
}
.report-nav button:hover { border-color: var(--gold); color: var(--red); }

/* ④ 段落卡片 */
section {
  background: var(--paper); border: 1px solid var(--line);
  border-radius: 12px; padding: 20px 22px; margin-bottom: 16px;
  box-shadow: var(--shadow);
  /* 顶部操作条是 sticky 的：没有这段留白，目录跳转会把段落标题正好
     顶到操作条底下（标题看不见，像坏了）。 */
  scroll-margin-top: 62px;
}
section > h2 {
  color: var(--ink); font-size: 20px; font-weight: 700;
  margin-bottom: 14px; padding-left: 10px;
  border-left: 4px solid var(--red);
}
/* B07-C37：回纹带由 _section() 挂在标题之后（`.has-band` 由渲染器给出，
   不用 `:has()`——选择器支持面窄，而这条是纯视觉微调，退化即可）。
   标题的下边距交给纹带，避免标题与纹带之间出现双重留白。 */
section.has-band > h2 { margin-bottom: 6px; }
.sub-title { font-size: 14px; margin: 12px 0 8px; color: var(--ink-2); }
.muted { color: var(--muted); font-size: 12.5px; }
.lead { font-size: 14px; line-height: 1.9; color: var(--ink-2); }

/* ⑤ 统计卡 */
.stats {
  list-style: none; display: grid; gap: 10px; margin-bottom: 16px;
  grid-template-columns: repeat(auto-fit, minmax(132px, 1fr));
}
.stat {
  background: linear-gradient(180deg, var(--paper), #fbf5e6);
  border: 1px solid var(--line); border-radius: 10px;
  padding: 12px 14px; box-shadow: var(--shadow);
}
.stat .k {
  display: block; font-size: 12px; color: var(--muted); letter-spacing: 1px;
}
.stat .v {
  display: block; font-size: 20px; font-weight: 700;
  color: var(--red-deep); line-height: 1.35;
}
.stat .v small {
  font-size: 12.5px; font-weight: 400; color: var(--gold-deep);
  margin-left: 3px; letter-spacing: 0;
}

/* ⑥ 路线示意图 */
.map-wrap {
  background: linear-gradient(160deg, var(--paper), #f6efdb);
  border: 1px solid var(--line); border-radius: 12px;
  padding: 10px; box-shadow: var(--shadow);
}
.map-wrap svg { display: block; width: 100%; height: auto; }
/* viewBox 等比缩放：窄屏上 13px 的标注会被压到 8px 左右读不出来。
   保持最小宽度、窄屏横向滚动，牺牲一点横向空间换标注可读。 */
@media (max-width: 620px) {
  .map-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  .map-wrap svg { min-width: 580px; }
}
.map-line {
  fill: none; stroke-width: 2.4; stroke-linecap: round;
  stroke-linejoin: round; opacity: .82;
}
.map-first-leg {
  stroke: #8e1f1d; stroke-width: 1.8; stroke-dasharray: 5 4; opacity: .55;
}
.map-leader {
  stroke: #b6a67f; stroke-width: 1.2; stroke-dasharray: 3 3;
}
.map-pin circle { fill: var(--paper); stroke-width: 2.4; }
.map-pin text {
  font-size: 11px; font-weight: 700; text-anchor: middle;
  dominant-baseline: central;
}
.map-name {
  font-size: 13px; fill: var(--ink-2); text-anchor: middle;
  paint-order: stroke; stroke: var(--paper); stroke-width: 3px;
  stroke-linejoin: round;
}
.map-origin polygon {
  fill: var(--red-deep); stroke: #fff4e2; stroke-width: 1.6;
}
.map-legend {
  list-style: none; display: flex; flex-wrap: wrap;
  gap: 6px 16px; margin-top: 12px;
}
.map-legend li {
  font-size: 12px; color: var(--ink-2);
  display: flex; align-items: center; gap: 6px;
}
.map-legend .dot {
  width: 10px; height: 10px; border-radius: 50%; display: inline-block;
}
.map-cap { margin-top: 10px; }

/* ⑦ 每日卡片与时间轴 */
.day-card {
  position: relative; border: 1px solid var(--line);
  border-left: 6px solid var(--day, var(--red));
  border-radius: 12px; background: var(--paper);
  margin-bottom: 14px; overflow: hidden; box-shadow: var(--shadow);
}
.day-card:last-child { margin-bottom: 0; }
/* 轻日（休整日）：虚线框 + 弱化日序，读作"这天不赶路"（样张同款）。 */
.day-card.is-rest { border-style: dashed; border-left-style: solid; background: #fdfaf2; }
.day-card.is-rest .day-no { background: #b8a77f; }
.day-head {
  display: flex; align-items: center; gap: 12px;
  padding: 12px 16px; cursor: pointer; user-select: none;
  background: linear-gradient(90deg, #fdf8ec, var(--paper) 60%);
  border-bottom: 1px solid var(--line-soft);
}
.day-head:hover { background: linear-gradient(90deg, #fbf2dd, var(--paper) 60%); }
.day-no {
  flex: none; width: 30px; height: 30px; border-radius: 50%;
  background: var(--day, var(--red)); color: #fff8ec;
  font-size: 14px; font-weight: 700;
  display: flex; align-items: center; justify-content: center;
}
.day-title { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.day-name { font-size: 15.5px; font-weight: 700; color: var(--ink); }
.day-date { font-size: 12.5px; color: var(--muted); letter-spacing: .5px; }
.day-chev { margin-left: auto; color: var(--muted); font-size: 12px; }
.day-chev::before { content: "▾"; }
.day-card.is-folded .day-chev::before { content: "▸"; }
.day-card.is-folded .day-head { border-bottom-color: transparent; }
.day-body { padding: 14px 18px 16px; }
.day-card.is-folded .day-body { display: none; }
.day-note-title {
  font-size: 14px; font-weight: 700; color: var(--gold-deep);
  margin-bottom: 4px;
}
.day-theme {
  font-size: 12.5px; color: var(--gold-deep); margin-bottom: 6px;
}
.day-theme::before { content: "◇ "; color: var(--red); }
.day-note {
  font-size: 13.5px; line-height: 1.8; color: var(--ink-2);
  margin-bottom: 10px;
}
.day-totals {
  display: flex; flex-wrap: wrap; gap: 6px; list-style: none;
  margin-bottom: 12px;
}
.day-totals li {
  font-size: 12px; color: var(--gold-deep); background: #f7efd9;
  border-radius: 6px; padding: 2px 9px;
}
.tl { list-style: none; position: relative; margin: 2px 0 12px; }
.tl::before {
  content: ""; position: absolute; left: 91px; top: 10px; bottom: 10px;
  width: 2px; background: linear-gradient(
    180deg, var(--day, var(--red)), var(--line-soft));
}
.tl-item {
  display: grid; grid-template-columns: 84px 18px 1fr;
  align-items: start; padding: 4px 0;
}
.tl-time {
  font-size: 12px; color: var(--muted); text-align: right;
  padding-right: 7px; white-space: nowrap; line-height: 1.9;
}
.tl-dot { position: relative; }
.tl-dot::before {
  content: ""; position: absolute; left: 3px; top: 8px;
  width: 11px; height: 11px; border-radius: 50%;
  background: var(--paper); border: 2.5px solid var(--day, var(--red));
}
.tl-item.is-visit .tl-dot::before {
  background: var(--day, var(--red)); left: 2px; top: 7px;
  width: 13px; height: 13px;
}
.tl-body { font-size: 13px; padding-left: 4px; }
.tl-body b { color: var(--ink); }
.tl-meta { display: block; font-size: 12px; color: var(--muted); }
.stops { width: 100%; border-collapse: collapse; margin-top: 6px; }
.stops th {
  font-size: 12px; color: var(--gold-deep); text-align: left;
  padding: 6px 8px; border-bottom: 1px solid var(--line);
  font-weight: 600; letter-spacing: .5px;
}
.stops td {
  padding: 7px 8px; font-size: 13px; vertical-align: top;
  text-align: left; border-bottom: 1px solid var(--line-soft);
}
.stops tr:last-child td { border-bottom: none; }
.stops tbody tr:nth-child(even) td { background: #fdf9ef; }
.tag {
  display: inline-block; font-size: 11.5px; padding: 1px 8px;
  border-radius: 999px; background: #f3ead3; color: var(--gold-deep);
  white-space: nowrap;
}
.tag-warn { background: #fbeee7; color: #a4471f; }

/* ⑧ 项目详解与图集 */
.profile {
  border-top: 1px dashed var(--line); padding: 16px 0 6px;
}
.profile:first-of-type { border-top: none; padding-top: 2px; }
.profile h3 {
  font-size: 16px; color: var(--ink); margin-bottom: 4px;
}
.profile h3::before {
  content: ""; display: inline-block; width: 5px; height: 5px;
  border-radius: 50%; background: var(--red);
  margin-right: 9px; vertical-align: 3px;
}
.profile .head-tags {
  font-size: 12px; color: var(--gold-deep); margin-bottom: 10px;
  letter-spacing: .5px;
}
.stop-highlight, .stop-tip {
  font-size: 13px; line-height: 1.8; margin-bottom: 7px;
  padding: 7px 11px; border-radius: 8px; color: var(--ink-2);
}
.stop-highlight { background: #fdf3e8; border-left: 3px solid var(--gold); }
.stop-tip { background: #f1f5ec; border-left: 3px solid var(--jade); }
/* ⑨ 非遗装饰（B07-C37）：类别标识与回纹分隔带，纯装饰、零插值。
      图形不承载可读数据，文本标签始终并存（见 _heritage_mark 纪律）。 */
.heritage-mark {
  display: inline-block; width: 19px; height: 19px;
  margin-right: 7px; vertical-align: -3px;
  fill: none; stroke: var(--gold-deep); stroke-width: 1.6;
  stroke-linecap: round; stroke-linejoin: round;
}
.fret-band {
  display: block; width: 100%; height: 8px; margin: 0 0 14px;
  fill: none; stroke: var(--line); stroke-width: 1;
}
/* B07-C37：带子按 `width: 100%` 横向拉伸（viewBox 120×8 铺到约 860px
   宽 ⇒ X 方向放大约 7 倍、Y 方向 1 倍）。非等比缩放下 SVG 描边会随
   变换矩阵变形：竖线被拉成粗条、横线仍是细线，回纹会变成一排粗竖杠。
   `non-scaling-stroke` 让描边宽度按屏幕像素计，与缩放解耦。 */
.fret-band path { vector-effect: non-scaling-stroke; }
section > h2 + .fret-band { margin-top: -2px; margin-bottom: 12px; }

/* ⑩ 返回顶部（B07-C37）：滚动才显形，打印时隐藏。 */
.to-top {
  position: fixed; right: 18px; bottom: 18px; z-index: 12;
  width: 40px; height: 40px; border-radius: 50%;
  border: 1px solid var(--line); background: var(--paper);
  color: var(--gold-deep); font: inherit; font-size: 15px;
  cursor: pointer; opacity: 0; visibility: hidden;
  box-shadow: var(--shadow); transition: opacity .2s ease;
}
.to-top.is-on { opacity: 1; visibility: visible; }
.to-top:hover { border-color: var(--gold); color: var(--red); }

/* ⑪ 出行清单勾选（B07-C37 补条目）：条目是静态通用事项，
      勾选态仅内存；`aria-pressed` 与 `is-done` 同源切换。 */
.check-list { list-style: none; margin-bottom: 10px; }
.check-item {
  display: flex; align-items: flex-start; gap: 9px;
  padding: 7px 0; font-size: 13px; line-height: 1.7;
  color: var(--ink-2); border-bottom: 1px dashed var(--line-soft);
  cursor: pointer;
}
.check-item:last-child { border-bottom: none; }
.check-item::before {
  content: ''; flex: none; width: 15px; height: 15px; margin-top: 4px;
  border: 1.5px solid var(--gold); border-radius: 4px;
  background: var(--paper); transition: all .15s ease;
}
.check-item.is-done { color: var(--muted); text-decoration: line-through; }
.check-item.is-done::before {
  background: var(--jade); border-color: var(--jade);
}

/* ⑫ 清单与尾部 */
.leg-list, .note-list { list-style: none; }
.leg-list li, .note-list li {
  font-size: 13px; padding: 6px 0; color: var(--ink-2);
  border-bottom: 1px dashed var(--line-soft);
}
.leg-list li:last-child, .note-list li:last-child { border-bottom: none; }
/* ⑬ P5-b 建议段：住宿锚点 / 预算视野 / 美食 / 出发前清单 */
.lodging {
  display: grid; grid-template-columns: 1fr 1fr; gap: 12px;
  margin: 4px 0 10px;
}
.lod-card {
  border: 1px solid var(--line); border-radius: 12px;
  background: var(--paper); padding: 13px 15px; box-shadow: var(--shadow);
}
.lod-card b {
  display: block; margin-bottom: 5px; color: var(--ink); font-size: 14.5px;
}
.lod-why { display: block; color: var(--ink-2); font-size: 13.5px; line-height: 1.7; }
.budget {
  border: 1px solid var(--line); border-radius: 12px;
  background: var(--paper); padding: 4px 16px; margin: 4px 0 10px;
  box-shadow: var(--shadow);
}
.b-row {
  display: flex; gap: 12px; align-items: baseline;
  padding: 9px 0; border-bottom: 1px dashed var(--line-soft);
}
.b-row:last-of-type { border-bottom: 0; }
.b-key { flex: 0 0 76px; color: var(--muted); font-size: 13px; }
.b-val { flex: 1 1 auto; font-size: 14px; color: var(--ink-2); }
.b-tag {
  flex: 0 0 auto; padding: 2px 9px; border-radius: 999px;
  font-size: 11px; color: #9a6b1f; background: #f9efd8;
}
.food-list li b { color: var(--ink); }
.chk-phase {
  margin: 14px 0 4px; font-size: 13px; font-weight: 700;
  color: var(--gold-deep);
}
.chk-items { list-style: none; }
.chk-items .check-item .chk-how {
  margin-left: auto; flex: 0 0 auto;
  color: var(--muted); font-size: 12px;
}
.footnote {
  border-top: 1px solid var(--line); margin-top: 22px;
  padding: 14px 4px 0; color: var(--muted); font-size: 12px;
}
.footnote p { margin-bottom: 4px; }
.footnote .stamp { color: var(--gold-deep); }

@media (max-width: 620px) {
  body { padding: 0 10px 34px; }
  .hero { padding: 24px 18px 20px; border-radius: 12px; }
  .hero h1 { font-size: 23px; letter-spacing: 2px; }
  section { padding: 16px 14px; }
  .tl-item { grid-template-columns: 62px 18px 1fr; }
  .tl::before { left: 69px; }
  .tl-time { font-size: 11px; }
  .stops .col-region, .stops .col-source { display: none; }
  .to-top { right: 12px; bottom: 12px; }
  .lodging { grid-template-columns: 1fr; }
  .b-row { flex-wrap: wrap; }
  .chk-items .check-item .chk-how {
    display: block; margin-left: 0; flex-basis: 100%;
  }
}
@media print {
  body { background: #fff; padding: 0; }
  .report-bar, .to-top, .report-nav { display: none !important; }
  .day-card.is-folded .day-body { display: block !important; }
  section, .day-card { break-inside: avoid; box-shadow: none; }
  .day-head { cursor: auto; }
  a { text-decoration: none; }
  /* B07-C37：封面深色渐变在打印时耗墨且多数打印机不出背景色，原样打印
     往往是一整块黑。只在 @media print 内改浅色，站内视觉不动。 */
  .hero {
    border-radius: 0; border: 1px solid var(--line);
    background: var(--paper); color: var(--ink);
    background-image: none;
  }
  .hero h1, .hero .hero-lead, .hero-kicker, .hero-chips .v { color: var(--ink); }
  .hero-rule { background: var(--line); }
  .hero-chips .k { color: var(--gold-deep); }
  .hero-chips li { background: var(--cream); border-color: var(--line); }
  /* 勾选态是运行期内存态，打印出来不该带删除线（用户勾的是"要带"）。 */
  .check-item.is-done { text-decoration: none; }
}
/* ── P5-a：速览逐日行 / 出发倒计时 / 时间轴细节 ── */
.day-lines { list-style: none; margin: 12px 0 0; padding: 0; }
.day-lines li { display: flex; flex-wrap: wrap; gap: 2px 12px; align-items: baseline; padding: 7px 0; border-bottom: 1px dashed var(--line-soft); font-size: 14px; }
.day-lines li:last-child { border-bottom: 0; }
.day-lines .dl-day { flex: 0 0 auto; font-weight: 700; color: var(--gold, #b08d4f); font-size: 13px; }
.day-lines .dl-title { flex: 0 0 auto; font-weight: 700; color: var(--ink); }
.day-lines .dl-tail { flex: 1 1 100%; color: var(--ink-2); font-size: 13px; }
.hero { position: relative; }
.hero-countdown { position: absolute; top: 20px; right: 24px; text-align: center; margin: 0; padding: 7px 13px; border: 1px solid rgba(255,255,255,.35); border-radius: 12px; background: rgba(255,255,255,.14); color: #fff4e2; font-size: 12px; }
.hero-countdown b { display: block; font-size: 20px; color: #fff; }
.tl-body { display: block; }
.tl-body .tl-note { display: block; margin-top: 3px; color: var(--ink-2); font-size: 13px; line-height: 1.6; }
.day-extras-title { margin: 14px 0 0; color: var(--muted); font-size: 12px; letter-spacing: .08em; }
.day-extras { list-style: none; margin: 4px 0 0; padding: 0; }
.day-extras li { display: flex; flex-wrap: wrap; gap: 2px 10px; align-items: baseline; padding: 6px 0; border-bottom: 1px dashed var(--line-soft); font-size: 14px; }
.day-extras li:last-child { border-bottom: 0; }
.day-extras .dx-kind { flex: 0 0 auto; padding: 1px 8px; border-radius: 999px; background: var(--line-soft); color: var(--gold-deep, #8a6f3a); font-size: 12px; }
.day-extras .dx-title { font-weight: 700; color: var(--ink); }
.day-extras .dx-when, .day-extras .dx-place { color: var(--muted); font-size: 13px; }
.day-extras .dx-note { flex: 1 1 100%; color: var(--ink-2); font-size: 13px; line-height: 1.6; }
</style>
</head>
<body>
<main class="report">
<div class="report-bar">
  <span class="bar-title">陕西非遗 · 旅行规划</span>
  <span class="bar-actions"><button class="bar-btn" type="button" data-act="fold">收起全部</button><button class="bar-btn" type="button" data-act="print">打印 / 存 PDF</button><button class="bar-btn is-primary" type="button" data-act="download">下载 HTML</button></span>
</div>
<button class="to-top" id="report-to-top" type="button" aria-label="返回顶部">↑</button>
"""

_FOOT = (
    "</main>\n<script>" + REPORT_SCRIPT + "</script>\n</body>\n</html>\n"
)

_NEED_CONFIRM_BADGE = '<span class="tag tag-warn">需确认</span>'


def _esc(value: object) -> str:
    """文本插值唯一入口：quote=True 防属性上下文闭合。"""
    return html.escape(str(value), quote=True)


def _section(
    section_id: str, title: str, body: str, css_class: str = "",
) -> str:
    """段落外壳（B07-C29）：锚点 id + 标题 + 正文。

    所有段落一律经此生成——目录跳转目标（``section_id``）与段落标签
    只有这一处定义，目录与实际锚点不可能脱节。``title`` 是模块内的
    字面量标题，仍走 :func:`_esc` 收口，杜绝日后误传数据成注入面。
    """
    # B07-C37：标题后挂一条回纹带（非遗装饰），并给 section 加 `has-band`
    # 让 CSS 收紧标题下边距。带子是纯装饰，段落正文一字未改。
    cls = "has-band"
    if css_class:
        cls += " " + css_class
    return (
        '<section id="' + section_id + '" class="' + cls + '"><h2>'
        + _esc(title) + "</h2>" + _fret_band() + body + "</section>"
    )


def _heritage_mark(category: object) -> str:
    """非遗类别装饰图形（B07-C37）：按真实 ``category`` 取，**取不到就不画**。

    纪律见 :data:`_CATEGORY_MARKS`：只按类别取、**绝不"一项目一图形"**、
    未命中不兜底。图形是纯装饰，文本标签始终并存。

    匹配口径是**受控子串**：``category`` 是开放词表（业务库里的真实取值），
    按子串命中第一个已知类别；多个命中时取 :data:`_CATEGORY_MARKS` 里
    靠前的那条——词表顺序即优先级，与呈现成本无关，故不声称它有任何语义
    优先关系。
    """
    if not isinstance(category, str) or not category.strip():
        return ""
    for keyword, path in _CATEGORY_MARKS:
        if keyword in category:
            return (
                '<svg class="heritage-mark" viewBox="0 0 24 24" '
                'aria-hidden="true" focusable="false">'
                '<path d="' + path + '"></path></svg>'
            )
    return ""


def _fret_band() -> str:
    """回纹分隔带（B07-C37）：固定几何、**纯装饰**，零插值。

    几何是模块常量（不含任何数据），故可直接作为 ``d`` 字面量放进
    ``<path>``——与 C29 路线示意图同一条纪律：只有数值化坐标与固定字面量
    可以进 SVG 属性。
    """
    return (
        '<svg class="fret-band" viewBox="0 0 120 8" preserveAspectRatio="none"'
        ' aria-hidden="true" focusable="false">'
        '<path d="' + _FRET_BAND + '"></path></svg>'
    )

# B07-C37：原 `_media_src` / `_MEDIA_SRC_PATTERN`（站内 ``/media/`` 图片
# 放行闸门）随图集下线一并移除——报告已不含任何 ``<img>``，闸门无处可用。
# 重新启用图集时须一并恢复，并解决自包含（base64 内联或改用矢量）。

def _status_tag(status: InformationStatus) -> str:
    text = _STATUS_LABELS.get(status, status.value)
    return '<span class="tag">' + _esc(text) + "</span>"


def _need_confirm_badge(required: bool) -> str:
    return _NEED_CONFIRM_BADGE if required else ""


class HtmlReportRenderer:
    """``ReportRenderer`` 协议的 HTML 生产实现（纯函数；零 IO）。"""

    def render(
        self, revision: ItineraryRevision, *, output_format: str = "html",
    ) -> RenderedReport:
        if output_format != "html":
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="报告格式不合法",
            )
        if revision.status is not RevisionStatus.COMMITTED:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="报告只接受已最终确认的行程版本",
            )
        return RenderedReport(
            format="html", content=self._render_html(revision),
        )

    # ---- 模板段落（全部插值经 _esc，且只出现在文本位置） ------------------

    def render_preview(self, revision: ItineraryRevision) -> RenderedReport:
        """只读候选预览，不改 revision 状态、不创建正式 Artifact。"""
        from Agent.domain.itinerary.itinerary_quality import require_transport_complete
        from Agent.domain.plan_artifacts.report_workflow import require_prepared_report
        if revision.status not in (RevisionStatus.CANDIDATE, RevisionStatus.APPROVED):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="仅当前未保存的攻略可以预览")
        require_transport_complete(revision.itinerary)
        require_prepared_report(revision.itinerary)
        content = self._render_html(revision, preview=True).replace("<body>",
            '<body><p role="status" style="text-align:center;padding:12px">攻略预览 · 尚未保存，最终确认后进入我的规划</p>', 1)
        content = content.replace('<button class="bar-btn" type="button" data-act="print">打印 / 存 PDF</button>', '')
        content = content.replace('<button class="bar-btn is-primary" type="button" data-act="download">下载 HTML</button>',
            '<span>最终保存后可下载 HTML</span>')
        return RenderedReport(format="html", content=content)

    def _render_html(self, revision: ItineraryRevision, *,
                     preview: bool = False) -> str:
        itinerary = revision.itinerary
        # B07-C21 叙述层：模型撰写的总述/导读/看点与「补充建议」。
        # narration 缺席（payload v4 及更早）或为空时各段整段省略。
        narration = itinerary.narration
        has_narration = narration is not None and not narration.is_empty()
        # B07-C29：段落先进注册表（锚点 id / 目录标题 / 段落类名 / 正文），
        # 再统一拼装——目录只列**实际存在**的段落，空段不产生目录项，
        # 段落标签（含 id 属性）只有 :func:`_section` 一处定义。
        sections: list[tuple[str, str, str, str]] = []
        overview = self._overview(itinerary) + self._day_lines(itinerary, narration)
        if overview:
            sections.append(("sec-overview", "行程总览", "", overview))
        if has_narration and narration.overview:
            sections.append(("sec-summary", "行程总述", "",
                             self._narration_overview(narration)))
        if itinerary.days:
            sections.append(("sec-days", "逐日行程", "",
                             self._days(itinerary, narration)))
        if itinerary.profiles:
            sections.append(("sec-profiles", "项目详解", "",
                             self._profiles(itinerary, narration)))
        if itinerary.all_legs:
            sections.append(("sec-legs", "路线估算", "",
                             self._legs(itinerary)))
        if itinerary.weather:
            sections.append(("sec-weather", "天气参考", "",
                             self._weather(itinerary)))
        # P5-b：建议字段族四段（有数据才成段；缺席合法）。
        if has_narration and narration.lodging:
            sections.append(("sec-lodging", "住宿锚点", "",
                             self._lodging(narration)))
        if has_narration and narration.food:
            sections.append(("sec-food", "美食与小吃", "",
                             self._food(narration)))
        if has_narration and narration.budget_notes:
            sections.append(("sec-budget", "预算视野", "",
                             self._budget(narration)))
        if itinerary.pending_items or itinerary.tradeoffs:
            sections.append(("sec-open", "待确认与取舍", "",
                             self._open_items(itinerary)))
        if has_narration and narration.unverified:
            # 「补充建议」独立 section（P5-c 更名）：模型撰写的通用建议
            # 与事实区隔开；免责口径统一收在文末一行，不再整段铺垫。
            sections.append(("sec-unverified", "补充建议", "",
                             self._unverified(narration)))
        if itinerary.assumptions:
            sections.append(("sec-assumptions", "行程假设", "",
                             self._assumptions(itinerary)))
        # B07-C37：实用信息段**无条件**渲染——其内容是静态通用事实，与本次
        # 行程无关，故不受"缺数据就整段省略"约束（那是对行程事实的纪律）。
        sections.append(("sec-practical", "实用信息", "", self._practical()))
        if has_narration and narration.checklist:
            sections.append(("sec-checklist", "出发前清单", "",
                             self._checklist(narration)))
        # P5-b 完整性自检（仅预览）：叙述在而某建议段缺席时显式标注，
        # 不让"模型没写"与"没有有用建议"在预览里无法区分。
        preview_note = ""
        if preview and has_narration:
            absent = [title for title, present in (
                ("出发前清单", bool(narration.checklist)),
                ("住宿锚点", bool(narration.lodging)),
                ("美食与小吃", bool(narration.food)),
                ("预算视野", bool(narration.budget_notes)),
            ) if not present]
            if absent:
                preview_note = ('<p class="muted">预览注：本次 AI 叙述未提供 '
                                + _esc("、".join(absent)) + " 段。</p>")
        return "".join((
            _TEMPLATE_HEAD,
            self._hero(revision),
            self._toc(sections),
            "".join(
                _section(sid, title, body, css_class)
                for sid, title, css_class, body in sections
            ),
            preview_note,
            self._footnote(revision),
            _FOOT,
        ))

    def _toc(self, sections) -> str:
        """目录（B07-C29）：只列已渲染的段落；不足两段不成目录。"""
        if len(sections) < 2:
            return ""
        items = "".join(
            '<button type="button" data-scroll="' + sid + '">'
            + _esc(title) + "</button>"
            for sid, title, _, _ in sections
        )
        return ('<nav class="report-nav" aria-label="报告目录">'
                + items + "</nav>")

    def _narration_overview(self, narration) -> str:
        return '<p class="lead">' + _esc(narration.overview) + "</p>"


    @staticmethod
    def _countdown(dated) -> str:
        """封面出发倒计时（P5）：首个出发日可解析且在 0-180 天内才显示。"""
        if not dated:
            return ""
        try:
            first = datetime.strptime(min(dated), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return ""
        days_left = (first - date.today()).days
        if days_left < 0 or days_left > 180:
            return ""
        return ('<p class="hero-countdown">距出发 <b>' + str(days_left)
                + "</b> 天</p>")

    @staticmethod
    def _weekday_cn(plan_date: str) -> str:
        try:
            parsed = datetime.strptime(plan_date, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return ""
        return "周" + "一二三四五六日"[parsed.weekday()]

    def _day_lines(self, itinerary, narration=None) -> str:
        """行程速览（P5）：每日一行——日期 / 主题 / 主线项目 / 里程。

        全部取自已渲染事实（计划日期、叙述日标题、heritage 条目、行车块
        里程）；缺失即留白，不编造。无任何行时不渲染本段。
        """
        day_notes = (
            {note.day_index: note for note in narration.days}
            if narration is not None else {}
        )
        rows: list[str] = []
        for day in itinerary.days:
            note = day_notes.get(day.day_index)
            title = (note.title if note is not None and note.title else "") \
                or day.theme or "自由安排"
            names = [
                item.title for item in day.items if item.kind == "heritage"
            ]
            tail = "、".join(names) if names else "休整 / 自由活动"
            kilometres = sum(
                block.distance_km for block in day.blocks
                if block.kind == "travel" and block.distance_km is not None
            )
            if kilometres:
                tail += " · 行车约 " + str(round(kilometres, 1)) + " 公里"
            date_text = day.plan_date or "日期待定"
            weekday = self._weekday_cn(day.plan_date) if day.plan_date else ""
            head = ("第 " + str(day.day_index) + " 天 · " + date_text
                    + ((" " + weekday) if weekday else ""))
            rows.append(
                '<li><span class="dl-day">' + _esc(head) + '</span>'
                '<span class="dl-title">' + _esc(title) + '</span>'
                '<span class="dl-tail">' + _esc(tail) + "</span></li>"
            )
        if not rows:
            return ""
        return ('<ul class="day-lines" aria-label="逐日速览">'
                + "".join(rows) + "</ul>")

    def _unverified(self, narration) -> str:
        """补充建议（P5-c）：直给建议清单——AI 与参考口径收在文末尾注。

        研究报告口径（2026-10-16）：长免责只出现一次且不占正文；呈现层
        不再整段铺垫"由 AI 撰写、未经核实"。
        """
        items = "".join(
            "<li>" + _esc(text) + "</li>" for text in narration.unverified
        )
        return '<ul class="note-list">' + items + "</ul>"

    def _lodging(self, narration) -> str:
        """住宿锚点（P5-b）：区域级卡片 + 固定口径尾注；不渲染具体酒店。"""
        cards = "".join(
            '<div class="lod-card"><b>' + _esc(note.area) + "</b>"
            '<span class="lod-why">' + _esc(note.note) + "</span></div>"
            for note in narration.lodging
        )
        return (
            '<div class="lodging">' + cards + "</div>"
            '<p class="muted">住宿只给区域锚点与理由，不推荐具体酒店——'
            "平台不掌握实时房态与价格，预订请自行完成。</p>"
        )

    def _food(self, narration) -> str:
        """美食与小吃（P5-b）：区域 + 说明直给清单（工具来源店名可用）。"""
        items = "".join(
            "<li><b>" + _esc(note.area) + "：</b>" + _esc(note.note) + "</li>"
            for note in narration.food
        )
        return '<ul class="note-list food-list">' + items + "</ul>"

    def _budget(self, narration) -> str:
        """预算视野（P5-b）：分项估算行 + 固定口径尾注；不做精确对账。"""
        rows = "".join(
            '<div class="b-row"><span class="b-key">' + _esc(note.key)
            + '</span><span class="b-val">' + _esc(note.note)
            + '</span><span class="b-tag">估算</span></div>'
            for note in narration.budget_notes
        )
        return (
            '<div class="budget">' + rows + "</div>"
            '<p class="muted">以上为估算区间，不是报价；门票、场次与房价'
            "以官方或商家公示为准。</p>"
        )

    def _checklist(self, narration) -> str:
        """出发前清单（P5-b）：按阶段分组的勾选清单（勾选态仅本次打开有效）。

        复用静态行前清单的交互类（``check-item``/``data-check``）——交互
        脚本是固定字面量、按属性泛化处理，动态键天然可用；渠道小字右对齐。
        """
        blocks: list[str] = []
        items: list[str] = []
        current_phase: str | None = None

        def flush() -> None:
            if items:
                blocks.append(
                    '<ul class="chk-items">' + "".join(items) + "</ul>")
                items.clear()

        for index, item in enumerate(narration.checklist):
            if item.phase != current_phase:
                flush()
                current_phase = item.phase
                blocks.append(
                    '<p class="chk-phase">'
                    + _esc(item.phase or "出发前") + "</p>"
                )
            how = ('<span class="chk-how">' + _esc(item.how) + "</span>"
                   if item.how else "")
            items.append(
                '<li class="check-item" data-check="narrated-chk-'
                + str(index) + '" role="button" tabindex="0"'
                ' aria-pressed="false"><span>' + _esc(item.text) + "</span>"
                + how + "</li>"
            )
        flush()
        return (
            "".join(blocks)
            + '<p class="muted">勾选状态仅在本次打开时有效，关闭后不保留。</p>'
        )

    def _hero(self, revision: ItineraryRevision) -> str:
        """分层封面（B07-C29）：题名 / 引导语 / 速览药丸。

        封面只呈现聚合层已经确定的事实（出发地、天数、日期区间、覆盖
        地区），不推算用户没给的出行方式等信息。版本标识与生成时间移到
        尾注的落款行（追溯凭据仍在报告内，只是不再占据封面）。
        """
        itinerary = revision.itinerary
        origin = itinerary.origin
        days = itinerary.days
        dated = [d.plan_date for d in days if d.plan_date]
        if dated:
            date_range = (
                min(dated) + " 至 " + max(dated) if len(dated) > 1 else dated[0]
            )
        else:
            date_range = "暂定（未确定出行日期）"
        countdown_html = self._countdown(dated)
        origin_name = origin.name or "未标注出发地"
        if days:
            lead = ("从 " + origin_name + " 出发 · 共 " + str(len(days))
                    + " 天 · " + date_range)
        else:
            lead = "暂未成行：" + date_range
        chips: list[tuple[str, str]] = [
            ("出发地", origin_name),
            ("行程天数", str(len(days)) + " 天" if days else "待安排"),
            ("日期区间", date_range),
        ]
        regions = self._regions(itinerary)
        if regions:
            if len(regions) > 4:
                chips.append(("覆盖地区", "、".join(regions[:4])
                              + " 等 " + str(len(regions)) + " 个地区"))
            else:
                chips.append(("覆盖地区", "、".join(regions)))
        chip_html = "".join(
            '<li><span class="k">' + _esc(label) + "</span>"
            '<span class="v">' + _esc(value) + "</span></li>"
            for label, value in chips
        )
        return (
            '<header class="hero">'
            '<p class="hero-kicker">陕西非遗 · 行程规划</p>'
            "<h1>陕西非遗旅行规划报告</h1>"
            '<div class="hero-rule" aria-hidden="true"></div>'
            '<p class="hero-lead">' + _esc(lead) + "</p>"
            + countdown_html
            + '<ul class="hero-chips">' + chip_html + "</ul>"
            "</header>"
        )

    @staticmethod
    def _regions(itinerary) -> list[str]:
        """有来源地点条目覆盖的行政区（按首次出现序去重；空值不计入）。"""
        seen: list[str] = []
        for day in itinerary.days:
            for item in day.items:
                region = ((item.location_ref.admin_region or "").strip()
                          if item.location_ref else "")
                if region and region not in seen:
                    seen.append(region)
        return seen

    def _overview(self, itinerary) -> str:
        """行程总览（B07-C29）：统计卡 + 路线示意图。

        两半都是**派生**呈现：统计卡只汇总既有字段，示意图只投影真实
        坐标；两者都无内容即整段省略（blocked 候选不出现空壳总览）。
        """
        cards = self._stat_cards(itinerary)
        route_map = self._route_map(itinerary)
        if not cards and not route_map:
            return ""
        stats = (
            '<ul class="stats">' + "".join(cards) + "</ul>" if cards else ""
        )
        return stats + route_map

    def _stat_cards(self, itinerary) -> list[str]:
        """统计卡：只汇总已有数据，缺哪项就不出哪张卡（不补零不估算）。"""
        days = itinerary.days
        if not days:
            return []
        cards: list[tuple[str, str, str]] = [
            ("行程天数", str(len(days)), "天"),
        ]
        item_ids: list[str] = []
        for day in days:
            for item in day.items:
                if item.activity_id not in item_ids:
                    item_ids.append(item.activity_id)
        if item_ids:
            cards.append(("行程活动", str(len(item_ids)), "项"))
        regions = self._regions(itinerary)
        if regions:
            cards.append(("覆盖地区", str(len(regions)), "个"))
        measured_legs = [
            leg for leg in itinerary.all_legs
            if leg.distance_km is not None
            and leg.information_status in (InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)
        ]
        if measured_legs:
            # Current v9 stores ordered activities in items and route facts in
            # legs. Never infer totals from a parallel legacy time-block view.
            complete = bool(itinerary.all_legs) and all(
                leg.distance_km is not None and leg.duration_minutes is not None
                and leg.information_status in (InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)
                for leg in itinerary.all_legs
            )
            kilometres = sum(leg.distance_km for leg in measured_legs)
            cards.append(("已核实路段里程" if complete else "已知路段里程（不完整）", str(round(kilometres, 1)),
                          "公里（估算）"))
        # B07-C37：「项目图集」卡随图集一并移除——不渲染图却有"图集 N 张"
        # 的卡片，比不出这张卡更糟（缺项不出卡是本渲染器的既有口径）。
        return [
            '<li class="stat"><span class="k">' + _esc(label)
            + '</span><span class="v">' + _esc(value)
            + ("<small>" + _esc(unit) + "</small>" if unit else "")
            + "</span></li>"
            for label, value, unit in cards
        ]

    @staticmethod
    def _map_label(point) -> str:
        parts = [point["name"], point["region"]]
        return " · ".join(part for part in parts if part) or "未命名地点"

    def _route_map(self, itinerary) -> str:
        """真实坐标路线示意图（B07-C29）。

        几何全部派生自 payload v5 起随停靠点携带的 ``longitude``/
        ``latitude``：坐标先经 :func:`_parse_coord` 收成量程内的有限浮点，
        再按等距圆柱投影（经度乘中心纬度余弦，避免高纬横向拉伸）线性映射
        进映射画布。**不足两个有效坐标即整段省略**——不猜测、不用
        0 或区域中心顶替缺失坐标。连线是按行程顺序的直线示意（含跨日
        转场段与出发地引出线），不是实际行车路径，故图上不标里程。

        P5-c：viewBox 按内容包围盒裁切（真机反馈"太空"）——固定 720×400
        画布在少量锚点时上下大片留白；裁切后画布贴合点位与标签的实际
        范围，不足 :data:`_MAP_MIN_WIDTH`/:data:`_MAP_MIN_HEIGHT` 时居中
        扩展到最小画布。
        """
        points: list[dict] = []
        seen: set[str] = set()
        seen_spots: set[tuple[float, float]] = set()
        for day in itinerary.days:
            for item in day.items:
                location = item.location_ref
                if location is None or item.activity_id in seen:
                    continue
                if item.kind == "transport":
                    # P5-a：行车条目与紧随的到访条目共用终点坐标——只画到访
                    # 点，否则每个项目出两个相邻编号（真机 2026-10-16 目验）。
                    continue
                lng = _parse_coord(location.longitude, -180.0, 180.0)
                lat = _parse_coord(location.latitude, -90.0, 90.0)
                if lng is None or lat is None:
                    continue
                spot = (round(lng, 3), round(lat, 3))
                if spot in seen_spots:
                    continue  # 同坐标只保留首个到访点
                seen_spots.add(spot)
                seen.add(item.activity_id)
                points.append({
                    "day": day.day_index, "name": location.name,
                    "region": location.admin_region, "lng": lng, "lat": lat,
                })
        if len(points) < 2:
            return ""
        origin_lng = _parse_coord(itinerary.origin.longitude, -180.0, 180.0)
        origin_lat = _parse_coord(itinerary.origin.latitude, -90.0, 90.0)

        latitudes = [point["lat"] for point in points]
        mid_lat = (min(latitudes) + max(latitudes)) / 2.0
        # 极区守卫：|纬度| 趋近 90° 时余弦趋 0，横轴会被压成一条线。
        cos_lat = max(math.cos(math.radians(mid_lat)), 0.05)
        eastings = [point["lng"] * cos_lat for point in points]
        span_x = max(eastings) - min(eastings)
        span_y = max(latitudes) - min(latitudes)
        inner_w = _MAP_WIDTH - 2 * _MAP_PADDING
        inner_h = _MAP_HEIGHT - 2 * _MAP_PADDING
        candidates = [
            inner_w / span_x if span_x > 1e-9 else 0.0,
            inner_h / span_y if span_y > 1e-9 else 0.0,
        ]
        usable = [value for value in candidates if value > 0.0]
        if not usable:
            # 全部有效坐标重合：没有可展示的空间分布，省略而非伪造形状。
            return ""
        scale = min(usable)
        centre_x = (max(eastings) + min(eastings)) / 2.0
        centre_y = (max(latitudes) + min(latitudes)) / 2.0

        def project(lng: float, lat: float) -> tuple[float, float]:
            return (
                _MAP_WIDTH / 2.0 + (lng * cos_lat - centre_x) * scale,
                _MAP_HEIGHT / 2.0 - (lat - centre_y) * scale,
            )

        # P5-c：收集全部已落位几何的坐标范围，供结尾的 viewBox 裁切。
        bound_xs: list[float] = []
        bound_ys: list[float] = []

        def mark_bounds(x: float, y: float) -> None:
            bound_xs.append(x)
            bound_ys.append(y)

        layers: list[str] = []
        day_indexes = sorted({point["day"] for point in points})
        # P5-c：按行程顺序把全部停靠点串成一条路线（逐段一天一色）。
        # 先前只连同日点——每天只有一个项目时，图里只剩一颗颗孤点，
        # "路线图"名不副实；顺序连线（含跨日转场段）才读得出空间关系。
        chain = [(point, project(point["lng"], point["lat"]))
                 for point in points]
        for (head, (x1, y1)), (tail, (x2, y2)) in zip(chain, chain[1:]):
            # 段色按**到达日**取：跨日段是次日清晨开过去的车程，归次日。
            accent = _DAY_ACCENTS[(tail["day"] - 1) % len(_DAY_ACCENTS)]
            mark_bounds(x1, y1)
            mark_bounds(x2, y2)
            layers.append(
                '<line class="map-line" x1="' + _fmt(x1) + '" y1="'
                + _fmt(y1) + '" x2="' + _fmt(x2) + '" y2="' + _fmt(y2)
                + '" stroke="' + accent + '"><title>'
                + _esc((head["name"] or "未命名") + " → "
                       + (tail["name"] or "未命名") + "（示意）")
                + "</title></line>"
            )

        # 落位分两趟：先定全部**点位**（去重叠），再排**标签**（同时避开点位
        # 与已排标签）。站点在真实地理上常常挨得很近（同一县城/同一景区），
        # 单趟处理会出现「华县皮影」压在「华阴老腔」上——图注读不出来等于
        # 没画。
        def overlaps(
            a: tuple[float, float, float, float],
            b: tuple[float, float, float, float],
        ) -> bool:
            return (a[0] < b[0] + b[2] and b[0] < a[0] + a[2]
                    and a[1] < b[1] + b[3] and b[1] < a[1] + a[3])

        def label_box(
            px: float, py: float, text: str, dx: float, dy: float,
        ) -> tuple[float, float, float, float]:
            """标签盒：由相对点位的偏移推左上角，再夹回画布内。"""
            width = _MAP_LABEL_WIDTH_PER_CHAR * max(len(text), 1)
            height = _MAP_LABEL_HEIGHT
            x = min(max(px + dx, 2.0), max(_MAP_WIDTH - width - 2.0, 2.0))
            y = min(max(py + dy, 2.0), max(_MAP_HEIGHT - height - 2.0, 2.0))
            return x, y, width, height

        # 第一趟：点位。同一县城的相邻项目经纬度只差零点几度，投影后几乎
        # 重合，圆点会叠成一个（读图时看不出是两个项目）。按固定方向序列
        # 错开；错开的只是**画布位置**，图注与 title 仍标明真实地点。
        offsets = (
            (0.0, 0.0), (0.0, 19.0), (0.0, -19.0), (19.0, 0.0), (-19.0, 0.0),
            (13.0, 13.0), (-13.0, 13.0), (13.0, -13.0), (-13.0, -13.0),
            (0.0, 38.0), (0.0, -38.0), (38.0, 0.0), (-38.0, 0.0),
        )
        pin_centres: list[tuple[float, float]] = []
        leader_lines: list[str] = []
        for point in points:
            px, py = project(point["lng"], point["lat"])
            mark_bounds(px, py)
            dx, dy = offsets[0]
            for candidate in offsets:
                dx, dy = candidate
                if all(
                    (px + dx - cx) ** 2 + (py + dy - cy) ** 2
                    >= _MAP_PIN_CLEARANCE ** 2
                    for cx, cy in pin_centres
                ):
                    break
            # 连线画的是**真实投影**，圆点被错开了就补一条引线指回去，
            # 否则读者看到的线与圆点对不上（图看着像坏的）。
            if dx or dy:
                leader_lines.append(
                    '<line class="map-leader" x1="' + _fmt(px) + '" y1="'
                    + _fmt(py) + '" x2="' + _fmt(px + dx) + '" y2="'
                    + _fmt(py + dy) + '"/>'
                )
            centre = (
                min(max(px + dx, 12.0), _MAP_WIDTH - 12.0),
                min(max(py + dy, 12.0), _MAP_HEIGHT - 12.0),
            )
            mark_bounds(centre[0], centre[1])
            pin_centres.append(centre)

        # 第二趟：标签。障碍 = 全部圆点（半径 + 留白）+ 已排标签。
        pin_boxes = [
            (cx - 13.0, cy - 13.0, 26.0, 26.0) for cx, cy in pin_centres
        ]
        label_boxes: list[tuple[float, float, float, float]] = []

        def place(px: float, py: float, text: str) -> tuple[float, float]:
            """在点位周围按「就近优先」试一圈落位，取第一个不压任何盒子的。

            不能只朝一个方向让位：靠底的点往下挪很快就出画布，绕回顶部
            又会让标签和自己的点脱节（读图时不知道那个名字属于哪个点）。
            候选顺序＝下 → 上 → 右 → 左 → 四个斜角 → 加大间距重来。
            """
            width = _MAP_LABEL_WIDTH_PER_CHAR * max(len(text), 1)
            height = _MAP_LABEL_HEIGHT
            gap = 15.0
            for reach in (gap, gap + height, gap + height * 2.0):
                candidates = (
                    (-width / 2.0, reach),
                    (-width / 2.0, -reach - height),
                    (reach, -height / 2.0),
                    (-reach - width, -height / 2.0),
                    (reach * 0.7, reach * 0.7),
                    (-reach * 0.7 - width, reach * 0.7),
                    (reach * 0.7, -reach * 0.7 - height),
                    (-reach * 0.7 - width, -reach * 0.7 - height),
                )
                for dx, dy in candidates:
                    box = label_box(px, py, text, dx, dy)
                    if not any(overlaps(box, other) for other in pin_boxes) \
                            and not any(
                                overlaps(box, other) for other in label_boxes
                            ):
                        label_boxes.append(box)
                        return box[0] + width / 2.0, box[1] + height / 2.0
            # 全被占满（站点极密集）：退回首选位，如实接受压字。
            box = label_box(px, py, text, -width / 2.0, gap)
            label_boxes.append(box)
            return box[0] + width / 2.0, box[1] + height / 2.0

        if origin_lng is not None and origin_lat is not None:
            ox, oy = project(origin_lng, origin_lat)
            half = 7.5
            mark_bounds(ox - half, oy - half)
            mark_bounds(ox + half, oy + half)
            # P5-c：出发地到首个停靠点补一条虚线引出，让菱形标记不再
            # 孤悬（与实线路线同一"示意"口径，见图注）。
            if chain:
                fx, fy = chain[0][1]
                layers.append(
                    '<line class="map-first-leg" x1="' + _fmt(ox)
                    + '" y1="' + _fmt(oy) + '" x2="' + _fmt(fx)
                    + '" y2="' + _fmt(fy) + '"><title>'
                    + _esc("从" + (itinerary.origin.name or "出发地")
                           + "出发（示意）")
                    + "</title></line>"
                )
            layers.append(
                '<g class="map-origin"><polygon points="'
                + " ".join((
                    _fmt(ox) + "," + _fmt(oy - half),
                    _fmt(ox + half) + "," + _fmt(oy),
                    _fmt(ox) + "," + _fmt(oy + half),
                    _fmt(ox - half) + "," + _fmt(oy),
                ))
                + '"><title>'
                + _esc("出发地：" + (itinerary.origin.name or "未标注"))
                + "</title></polygon></g>"
            )
        # 引线在圆点之下、连线之上，保证圆点始终压在引线端点上。
        layers[0:0] = leader_lines
        for index, (point, (px, py)) in enumerate(
            zip(points, pin_centres)
        ):
            accent = _DAY_ACCENTS[(point["day"] - 1) % len(_DAY_ACCENTS)]
            layers.append(
                '<g class="map-pin" stroke="' + accent + '">'
                '<circle cx="' + _fmt(px) + '" cy="' + _fmt(py)
                + '" r="10"/><text x="' + _fmt(px) + '" y="' + _fmt(py)
                + '" fill="' + accent + '">' + _esc(str(index + 1))
                + "</text><title>" + _esc(self._map_label(point))
                + "</title></g>"
            )
            name = point["name"] or "未命名"
            lx, ly = place(px, py, name)
            placed_box = label_boxes[-1]
            mark_bounds(placed_box[0], placed_box[1])
            mark_bounds(placed_box[0] + placed_box[2],
                        placed_box[1] + placed_box[3])
            layers.append(
                '<text class="map-name" x="' + _fmt(lx) + '" y="'
                + _fmt(ly) + '" text-anchor="middle">' + _esc(name) + "</text>"
            )
        legend = [
            '<li><span class="dot" style="background:'
            + _DAY_ACCENTS[(day_index - 1) % len(_DAY_ACCENTS)]
            + '"></span>第 ' + _esc(str(day_index)) + " 天</li>"
            for day_index in day_indexes
        ]
        if origin_lng is not None and origin_lat is not None:
            legend.append(
                '<li><span class="dot" style="background:#8e1f1d"></span>'
                "出发地</li>"
            )
        # P5-c：viewBox 取内容包围盒（先前固定 720×400，少量锚点时上下
        # 大片留白）。扁平路线得到横条、聚簇路线得到方框，都不带空带；
        # 小于最小画布时居中扩展（位置仍在原量程内）。
        margin = 12.0
        x0 = max(min(bound_xs) - margin, 0.0)
        y0 = max(min(bound_ys) - margin, 0.0)
        x1 = min(max(bound_xs) + margin, _MAP_WIDTH)
        y1 = min(max(bound_ys) + margin, _MAP_HEIGHT)
        width = max(x1 - x0, _MAP_MIN_WIDTH)
        height = max(y1 - y0, _MAP_MIN_HEIGHT)
        x0 = min(max((x0 + x1) / 2.0 - width / 2.0, 0.0),
                 _MAP_WIDTH - width)
        y0 = min(max((y0 + y1) / 2.0 - height / 2.0, 0.0),
                 _MAP_HEIGHT - height)
        view_box = " ".join(_fmt(v) for v in (x0, y0, width, height))
        return (
            '<div class="map-wrap">'
            '<svg viewBox="' + view_box
            + '" role="img" aria-label="行程路线示意图">'
            + "".join(layers) + "</svg></div>"
            '<ul class="map-legend">' + "".join(legend) + "</ul>"
            '<p class="muted map-cap">示意图：连线按停靠顺序串接（含跨日'
            "转场段），<b>不是实际行车路径</b>；实际里程与时长以报告中的"
            "路线数据为准。</p>"
        )

    def _days(self, itinerary, narration=None) -> str:
        """逐日卡片（B07-C29）：色带 + 圆形日序 + 可折叠正文。

        色带色值取自固定调色板（按日序取模），只作视觉区分不承载语义；
        折叠只是呈现层交互，正文内容与展开态完全一致（打印时强制展开）。
        """
        day_notes = (
            {note.day_index: note for note in narration.days}
            if narration is not None else {}
        )
        stop_notes = {note.heritage_id: note for note in narration.stops} if narration else {}
        cards: list[str] = []
        for day in itinerary.days:
            accent = _DAY_ACCENTS[(day.day_index - 1) % len(_DAY_ACCENTS)]
            order = str(day.day_index)
            # 轻日：无条目也无时间轴块（休息/自由日），整卡弱化呈现。
            is_rest = not day.items and not day.blocks
            head = (
                '<header class="day-head" data-fold-head role="button"'
                ' tabindex="0">'
                '<span class="day-no">' + _esc(order) + "</span>"
                '<span class="day-title"><span class="day-name">第 '
                + _esc(order) + " 天</span>"
                + (
                    '<span class="day-date">' + _esc(day.plan_date) + "</span>"
                    if day.plan_date else ""
                )
                + '</span><span class="day-chev" aria-hidden="true">'
                "</span></header>"
            )
            body_parts: list[str] = []
            note = day_notes.get(day.day_index)
            if note is not None and note.title:
                body_parts.append('<p class="day-note-title">'
                                  + _esc(note.title) + "</p>")
            if day.theme:
                body_parts.append('<p class="day-theme">'
                                  + _esc(day.theme) + "</p>")
            if note is not None and note.note:
                body_parts.append('<p class="day-note">'
                                  + _esc(note.note) + "</p>")
            # P5-a：六列表格退役——与逐站时间轴信息重复，且"类型"列曾漏出
            # raw 词表值（transport/heritage）。说明/看点/提示并入时间轴节点。
            if is_rest:
                body_parts.append('<p class="muted">当日暂无停靠项目</p>')
            timeline = self._timeline(day, itinerary, stop_notes)
            if timeline:
                body_parts.append(timeline)
            leftovers = self._uncovered_items(day)
            if leftovers:
                body_parts.append(self._day_extras(leftovers))
            cards.append(
                '<article class="day-card'
                + (' is-rest' if is_rest else '')
                + '" data-fold="1" style="--day:'
                + accent + '">' + head + '<div class="day-body">'
                + "".join(body_parts) + "</div></article>"
            )
        return "".join(cards)

    @staticmethod
    def _uncovered_items(day) -> list:
        """未被时间轴块覆盖的当日条目（P5-a）。

        时间轴（``day.blocks``）覆盖已排程的行车/停留/用餐时段；条目中
        没有时间轴对应项的（如无时刻的返程条目、通用餐饮/游览条目）不得
        在退役表格后丢失——归入"当日补充安排"清单逐条呈现。
        覆盖判据：heritage_id 命中任一块的 heritage_id，或条目标题与块
        label 相同（行车块 label 带"前往 "前缀，不与条目标题等同）。
        """
        covered_ids = {
            block.heritage_id for block in day.blocks if block.heritage_id
        }
        covered_labels = {block.label for block in day.blocks}
        leftovers = []
        for item in day.items:
            if item.heritage_id and item.heritage_id in covered_ids:
                continue
            if item.title and item.title in covered_labels:
                continue
            leftovers.append(item)
        return leftovers

    def _day_extras(self, items) -> str:
        """当日补充安排：条目标题 / 类型 / 地点 / 说明（全部转义）。"""
        rows: list[str] = []
        for item in items:
            when = ""
            if item.start_time and item.end_time:
                when = item.start_time + "–" + item.end_time + " · "
            location = item.location or (
                item.location_ref.name if item.location_ref else ""
            )
            detail = (item.visit_note or item.description or "").strip()
            row = (
                '<li><span class="dx-kind">'
                + _esc(_CANDIDATE_ITEM_KIND_LABELS.get(item.kind, item.kind))
                + '</span><span class="dx-title">'
                + _esc(item.title or "未命名安排") + "</span>"
                + ('<span class="dx-when">' + _esc(when.rstrip(" ·")) + "</span>"
                   if when else "")
                + ('<span class="dx-place">' + _esc(location) + "</span>"
                   if location else "")
                + _status_tag(item.information_status)
            )
            if detail:
                row += '<span class="dx-note">' + _esc(detail) + "</span>"
            rows.append(row + "</li>")
        return ('<p class="day-extras-title">当日补充安排</p>'
                '<ul class="day-extras">' + "".join(rows) + "</ul>")

    def _practical_stop_note(self, note) -> str:
        """每日行程就近展示有用说明，避免读者到百科附录来回找。"""
        if note is None:
            return ""
        return "".join(
            '<p class="stop-' + field + '">' + label + '：' + _esc(value) + '</p>'
            for field, label, value in (
                ("highlight", "看点", note.highlight), ("tip", "提示", note.tip),
            ) if value
        )

    def _day_totals(self, day) -> list[str]:
        """当日速览条目（由时间轴派生；无时间轴即无速览，不编造）。"""
        blocks = day.blocks
        if not blocks:
            return []
        kilometres = 0.0
        minutes = 0
        has_km = False
        end = ""
        for block in blocks:
            if block.kind == "travel":
                if block.distance_km is not None:
                    kilometres += block.distance_km
                    has_km = True
                if block.duration_minutes:
                    minutes += block.duration_minutes
            if block.end_time:
                end = block.end_time
        parts = [str(len(day.items)) + " 项活动"]
        if end:
            parts.append("预计 " + end + " 结束")
        return parts

    def _travel_mode_hint(self, itinerary, block) -> str:
        """行车块的交通方式前缀（B07-C37）：**取不到就返回空串**。

        ``ItineraryTimeBlock`` 没有 ``transport_mode``，``ItineraryLeg`` 也没有
        ``day_index``（腿不按日归属），所以**不能按日反查**。可用的对应只有
        **按终点名称**：引擎派生行车块时 ``label = "前往 " + leg.to_location.name``
        （``travel_planner_engine.py`` 的 travel 块构造），故从该前缀切出站点
        名，与各腿的 ``to_location.name`` 比对。

        这是**命名约定**而非结构化关联，故口径从严。判据是**命中腿的方式
        集合恰好只有一种**：命中零条（无对应腿）、或同名站点对应**多种不同
        方式**（归属不可判）都返回空串。同名但方式相同（如两条腿都是自驾）
        时显示仍然正确，故不退回。找不到
        对应腿、或方式不在受控词表内，同样返回空串——**宁可时间轴上少一个
        词，也不给用户一个靠猜补出来的交通方式**（渲染器不猜事实是本模块的
        贯穿纪律）。
        """
        if not block.label.startswith(_TRAVEL_LABEL_PREFIX):
            return ""
        name = block.label[len(_TRAVEL_LABEL_PREFIX):].strip()
        for suffix in ("（返程）", "（返程中途休息）"):
            if name.endswith(suffix):
                name = name[:-len(suffix)].strip()
        if not name:
            return ""
        modes = {
            leg.transport_mode for leg in itinerary.all_legs
            if leg.to_location.name == name
            and leg.transport_mode in _TRANSPORT_LABELS
        }
        if len(modes) != 1:
            # 零条 = 无对应腿；多条 = 同名站点，归属不可判。都不显示。
            return ""
        return _TRANSPORT_LABELS[modes.pop()] + " "

    def _travel_leg_for_block(self, itinerary, block):
        """从有来源的路线腿补回统一活动模型未冗余保存的测量值。"""
        if not block.label.startswith(_TRAVEL_LABEL_PREFIX):
            return None
        name = block.label[len(_TRAVEL_LABEL_PREFIX):].strip()
        for suffix in ("（返程）", "（返程中途休息）"):
            if name.endswith(suffix):
                name = name[:-len(suffix)].strip()
        matches = [leg for leg in itinerary.all_legs
                   if leg.to_location.name == name]
        if not matches:
            return None
        measurements = {
            (leg.distance_km, leg.duration_minutes, leg.information_status)
            for leg in matches
        }
        return matches[0] if len(measurements) == 1 else None

    def _timeline(self, day, itinerary, stop_notes=None) -> str:
        """单日时间轴（排程参考；时刻非现场公示信息）。"""
        if not day.blocks:
            return ""
        items: list[str] = []
        for block in day.blocks:
            measured_leg = (
                self._travel_leg_for_block(itinerary, block)
                if block.kind == "travel" else None
            )
            distance_km = (
                block.distance_km if block.distance_km is not None
                else measured_leg.distance_km if measured_leg is not None
                else None
            )
            duration_minutes = (
                block.duration_minutes if block.duration_minutes is not None
                else measured_leg.duration_minutes if measured_leg is not None
                else None
            )
            # 类名先过受控词表再进 class 属性位（属性位不直接吃数据）。
            kind_class = (
                block.kind if block.kind in _TIME_BLOCK_KIND_LABELS
                else "other"
            )
            kind_label = _TIME_BLOCK_KIND_LABELS.get(block.kind, block.kind)
            if block.kind == "travel" and distance_km is not None:
                # B07-C37：逐日时间轴此前只有距离与耗时，"怎么去"缺位。
                # 取法与判据全在 :meth:`_travel_mode_hint` 里（按站点名
                # 匹配路线腿，**不是**按日反查——腿没有 day_index）。
                meta = self._travel_mode_hint(itinerary, block) + str(
                    round(distance_km, 1)
                ) + " 公里 · 约 " \
                    + str(duration_minutes) + " 分钟"
            elif block.kind == "visit":
                meta = "建议停留约 " + str(block.duration_minutes) + " 分钟"
            else:
                meta = "约 " + str(block.duration_minutes) + " 分钟"
            extras = ""
            if block.kind == "visit" and block.heritage_id:
                item = next(
                    (candidate for candidate in day.items
                     if candidate.heritage_id == block.heritage_id), None,
                )
                if item is not None:
                    detail = (item.visit_note or item.description or "").strip()
                    if detail:
                        extras += ('<span class="tl-note">'
                                   + _esc(detail) + "</span>")
                if stop_notes:
                    extras += self._practical_stop_note(
                        stop_notes.get(block.heritage_id))
            items.append(
                '<li class="tl-item is-' + kind_class + '">'
                '<span class="tl-time">' + _esc(block.start_time) + "–"
                + _esc(block.end_time) + "</span>"
                '<span class="tl-dot" aria-hidden="true"></span>'
                '<div class="tl-body"><b>' + _esc(block.label) + "</b> "
                + _status_tag(block.information_status)
                + '<span class="tl-meta">' + _esc(kind_label) + " · "
                + _esc(meta) + "</span>" + extras
                + "</div></li>"
            )
        return (
            '<ul class="tl">' + "".join(items) + "</ul>"
            '<p class="muted">当日时刻为排程参考：由固定出发时刻、地图服务'
            "行车时长与建议停留时长推导，不是现场公示的开放时间或场次。</p>"
        )

    def _profiles(self, itinerary, narration=None) -> str:
        """项目详解段：名称/标签 + AI 撰写的看点与出行提示（叙述不改事实）。

        P5-c（真机反馈）：折叠的「了解非遗背景」整块移除——报告为出行
        服务，背景知识与逐卡重复的免责不占版面；开放时间/门票/场次的
        参考口径收拢为段尾一行。
        """
        stop_notes = (
            {note.heritage_id: note for note in narration.stops}
            if narration is not None else {}
        )
        blocks: list[str] = []
        for profile in itinerary.profiles:
            tags = [
                value for value in (
                    profile.level, profile.category, profile.region,
                    profile.batch,
                ) if value
            ]
            mark = _heritage_mark(profile.category)
            parts = [
                '<div class="profile"><h3>'
                + (mark + _esc(profile.name) if mark else _esc(profile.name))
                + "</h3>"
            ]
            if tags:
                parts.append(
                    '<p class="head-tags">' + _esc(" · ".join(tags)) + "</p>"
                )
            note = stop_notes.get(profile.heritage_id)
            if note is not None and note.highlight:
                parts.append(
                    '<p class="stop-highlight">看点：' + _esc(note.highlight)
                    + "</p>"
                )
            if note is not None and note.tip:
                parts.append(
                    '<p class="stop-tip">提示：' + _esc(note.tip) + "</p>"
                )
            # B07-C37：项目图集整体移除。下载件在 `file://` 下无 `/media/`
            # 可解析（CSP `img-src 'self'` 只在服务端响应头里生效），留图
            # 必然是"站内好好的、导出后一片破图"。替代物是 :func:`_heritage_mark`
            # 的类别装饰图形——纯矢量、自包含。
            # `image_paths` 字段仍在领域层保留（真实数据不丢），只是本渲染器
            # 不再投影它；重新启用时须一并解决自包含（见批次文件 §5）。
            parts.append("</div>")
            blocks.append("".join(parts))
        if blocks:
            blocks.append(
                '<p class="muted">各项目开放时间、门票与展演场次'
                "请以官方渠道公示为准。</p>"
            )
        return "".join(blocks)

    def _legs(self, itinerary) -> str:
        items: list[str] = []
        for leg in itinerary.all_legs:
            if leg.information_status is InformationStatus.UNAVAILABLE \
                    or leg.distance_km is None or leg.duration_minutes is None:
                # 不可靠路线段无数值可渲染（unavailable 语义守卫已保证），
                # 如实标注，不编造估算值。
                detail = "距离/时长暂无数据"
            else:
                detail = (
                    "约 " + str(leg.distance_km) + " 公里 / 约 "
                    + str(leg.duration_minutes) + " 分钟"
                )
            mode = _TRANSPORT_LABELS.get(leg.transport_mode, leg.transport_mode)
            source = ("（来源：" + _esc(leg.source) + "）") if leg.source else ""
            items.append(
                "<li>" + _esc(leg.from_location.name) + " → "
                + _esc(leg.to_location.name) + "：" + _esc(mode) + "，"
                + _esc(detail) + " " + _status_tag(leg.information_status)
                + source + "</li>"
            )
        return (
            '<ul class="leg-list">' + "".join(items) + "</ul>"
            '<p class="muted">路线数值为估算参考，实际通行时间以现场为准。</p>'
        )

    def _weather(self, itinerary) -> str:
        items: list[str] = []
        for window in itinerary.weather:
            where = window.location_name or window.admin_region
            scope = _esc(where) + "：" if where else ""
            if window.information_status is InformationStatus.UNAVAILABLE:
                summary = "暂无可用预报（超出可预报期或能力不可用）"
            else:
                summary = window.summary or "暂无摘要"
            items.append(
                "<li>" + scope + _esc(window.date_start) + " 至 "
                + _esc(window.date_end) + "：" + _esc(summary) + " "
                + _status_tag(window.information_status) + "</li>"
            )
        return (
            '<ul class="note-list">' + "".join(items) + "</ul>"
            '<p class="muted">天气为出行期预估，出发前请再次核实。</p>'
        )

    def _open_items(self, itinerary) -> str:
        blocks: list[str] = []
        if itinerary.pending_items:
            items = "".join(
                "<li>" + _esc(_PENDING_KIND_LABELS.get(item.kind, item.kind))
                + ("（" + _esc(item.heritage_id) + "）" if item.heritage_id else "")
                + "：" + _esc(
                    _NOT_IN_SCOPE_TEXT if item.kind == "not_in_scope"
                    else item.reason)
                + "</li>"
                for item in itinerary.pending_items
            )
            blocks.append(
                '<h3 class="sub-title">待确认事项</h3>'
                '<ul class="note-list">' + items + "</ul>"
            )
        if itinerary.tradeoffs:
            items = "".join(
                "<li>" + _esc(_TRADEOFF_KIND_LABELS.get(t.kind, t.kind))
                + ("（" + _esc(t.heritage_id) + "）" if t.heritage_id else "")
                + "：" + _esc(t.reason) + _need_confirm_badge(
                    t.requires_confirmation)
                + "</li>"
                for t in itinerary.tradeoffs
            )
            blocks.append(
                '<h3 class="sub-title">取舍说明</h3>'
                '<ul class="note-list">' + items + "</ul>"
            )
        return "".join(blocks)

    def _assumptions(self, itinerary) -> str:
        items = "".join(
            "<li>" + _esc(text) + "</li>" for text in itinerary.assumptions
        )
        return '<ul class="note-list">' + items + "</ul>"

    def _practical(self) -> str:
        """实用信息（B07-C37）：**静态通用事实**，与本次行程无关。

        纪律（三条，缺一条就是编造）：

        1. 只写**通用**事项（全国统一号码、通用参观通则），**不写**任何与本次
           行程绑定的地点事实——景区开放时间、门票、预约方式平台拿不到，
           写出来就是编造。这类事项由「项目详解」段尾注统一提示以官方渠道为准。
        2. 整段带"通用信息，非当地核实"标注（:data:`_PRACTICAL_DISCLAIMER`）。
        3. 勾选清单条目是**出行前要自己办的事**，不是平台给出的建议——
           状态由用户勾选产生，平台不预判、不推荐。
        """
        checklist = "".join(
            '<li class="check-item" data-check="' + _esc(key) + '" '
            'role="button" tabindex="0" aria-pressed="false">'
            "<span>" + _esc(text) + "</span></li>"
            for key, text in _PACKING_CHECKLIST
        )
        contacts = "".join(
            "<li><b>" + _esc(label) + "</b>：" + _esc(number) + _esc(note)
            + "</li>"
            for label, number, note in _EMERGENCY_NUMBERS
        )
        etiquette = "".join(
            "<li>" + _esc(item) + "</li>" for item in _VISIT_ETIQUETTE
        )
        return (
            "<h3 class=\"sub-title\">行前准备</h3>"
            '<ul class="check-list">' + checklist + "</ul>"
            "<p class=\"muted\">勾选状态仅在本次打开时有效；"
            "下载件离线打开同样可用，关闭后不保留。</p>"
            '<h3 class="sub-title">紧急联系方式</h3>'
            '<ul class="note-list">' + contacts + "</ul>"
            '<h3 class="sub-title">参观通则</h3>'
            '<ul class="note-list">' + etiquette + "</ul>"
            '<p class="muted">' + _esc(_PRACTICAL_DISCLAIMER) + "</p>"
        )

    def _footnote(self, revision: ItineraryRevision) -> str:
        return (
            '<div class="footnote">'
            "<p>数据来源说明：非遗项目与地点事实来自平台业务数据库；"
            "路线距离/时长为地图服务估算；天气为预估窗口。</p>"
            "<p>本报告由 AI 生成，仅供出行参考；不含预订、支付或出票"
            "确认。</p>"
            '<p class="stamp">版本标识 ' + _esc(revision.revision_id)
            + " · 报告生成时间 "
            + _esc(revision.created_at or "未知") + "</p>"
            "</div>"
        )
