"""User-visible vocabulary and streaming redaction.

The model occasionally narrates its internal process and leaks internal terms
(技能 / 工作稿 / 工具调用 / 接口 / 模型) into the chat. The prompt forbids them,
but prompt-only enforcement has leaked in real runs. This module is the single
user-visible output boundary's vocabulary guard: replacements are deterministic
and apply to both streamed deltas and persisted text.

Two guards live here:

1. :func:`redact_visible_text` replaces internal vocabulary;
2. :func:`strip_leading_narration` drops a **leading process-narration
   sentence** such as「我先读取规划说明和你的收藏，再把行程排出来」/「I'll start
   by reading the planning skill.」——真机 2026-10-31 用户可见正文首句仍在
   讲"读取技能/规划说明"，属于内部过程而非回答。提示词已禁止但单靠提示词
   会漏，与词汇替换同理改为确定性出口守卫。

``VisibleTextRedactor`` keeps a small suffix buffer so a term split across two
stream chunks is still replaced once, and holds a complete shorter term while
it can still grow into a longer term (技能 → 技能说明)；开头句未定型时也暂存，
判定后再放行（最多 :data:`_MAX_LEAD_HOLD` 字符，避免长句卡住首字）。
"""
from __future__ import annotations

__all__ = [
    "VisibleTextRedactor",
    "redact_visible_text",
    "strip_leading_narration",
]

# Longest first: a phrase is replaced before its shorter prefix.
_REPLACEMENTS = {
    "技能说明": "说明",
    "技能": "说明",
    "工作稿": "当前行程",
    "规划说明": "行程信息",
    "工具调用": "查询",
    "接口": "服务",
    "模型": "助手",
}
_TERMS = tuple(sorted(_REPLACEMENTS, key=len, reverse=True))
# Proper prefixes only: a complete term at the buffer tail is replaced now.
_PREFIXES = frozenset(
    term[:size] for term in _TERMS for size in range(1, len(term))
)

#: 过程叙述的开头标记（中文按原样匹配，英文忽略大小写）。
_NARRATION_OPENERS = (
    "我先", "让我先", "我会先", "首先我", "我先去", "正在",
    "let me", "i'll", "i will", "i'm going to", "first, i", "first i",
)
#: 英文开头标记一律视为叙述：产品语言是中文，英文开场句在真机上都是
#: 模型的执行旁白（「I'll start by reading the planning skill…」）。
_ENGLISH_OPENERS = frozenset(
    {"let me", "i'll", "i will", "i'm going to", "first, i", "first i"}
)
#: 中文叙述句还必须含**过程动作**才丢弃——「我先说结论：三天可行」这类有
#: 信息量的开场必须保留。
_NARRATION_PROCESS = (
    # 过程动词（真机逐字出现过的写法都收进来：读一下 / 查一遍 / 看看 …）
    "读取", "读一下", "读一遍", "查询", "查一下", "查看", "看一下", "看看",
    "检索", "加载", "调用", "搜索", "搜一下", "打开", "同步", "获取",
    # 内部资产（提到这些基本就是在讲执行过程，而不是回答用户）。
    # 不收「规划」：它常出现在有信息量的句子里（「我先规划一下三天路线，
    # 你看行不行」），误删代价大于漏删。
    "流程", "说明", "技能", "工作稿", "草稿", "资料", "记录", "收藏",
)
_SENTENCE_ENDS = "。！？!?\n"
#: 首句最多暂存多少字符仍无法定型就原样放行（防御模型不写句号的长句）。
_MAX_LEAD_HOLD = 200


def _replace_terms(value: str) -> str:
    for term in _TERMS:
        value = value.replace(term, _REPLACEMENTS[term])
    return value


def redact_visible_text(text: str) -> str:
    """完整用户可见文本的出口守卫：丢开头过程叙述句 + 换内部词汇。

    只处理**开头**一句是有意的：中途出现「读取」等词属于正常内容，不能按
    句子位置之外的位置吞掉正文。流式路径的 ``VisibleTextRedactor`` 用同一
    规则处理开头段，之后只换词，因此两条路径结果一致。
    """
    return _replace_terms(strip_leading_narration(text))


def _is_narration_sentence(sentence: str) -> bool:
    # 模型会输出弯引号（’），按直引号归一后再匹配英文开头标记。
    lowered = sentence.strip().lower().replace("\u2019", "'")
    if not lowered:
        return False
    opener = next(
        (candidate for candidate in _NARRATION_OPENERS
         if lowered.startswith(candidate)),
        None,
    )
    if opener is None:
        return False
    if opener in _ENGLISH_OPENERS:
        return True
    return any(word in lowered for word in _NARRATION_PROCESS)


def _sentence_end(text: str) -> int | None:
    """首个句末位置（返回**句末后**的下标）。

    半角句点只在句末语境算句末：``3.5 小时``、``example.com``、``a.m.``
    不能把句子腰斩（对抗审核 P1-1：``我先查一下，全程大约 3.5 小时。``
    曾被切成 ``5 小时。``）。判定：前字符数字且后字符数字 → 小数；后字符
    非空白 → URL/缩写内部；其余（句点+空白/结尾）视为句末。
    """
    for index, character in enumerate(text):
        if character in _SENTENCE_ENDS:
            return index + 1
        if character == ".":
            previous = text[index - 1] if index else ""
            following = text[index + 1] if index + 1 < len(text) else ""
            if previous.isdigit() and following.isdigit():
                continue
            # 只有「后面还连着 ASCII 词元」才算 URL/缩写内部；空格、换行、
            # Markdown 标记、中文都视为句末（模型常把句号与下一句直接连写）。
            if following and following.isascii() and (
                    following.isalnum() or following in "/._-%?&="):
                continue
            return index + 1
    return None


def strip_leading_narration(text: str) -> str:
    """丢弃开头的**过程叙述句**（只处理第一句；正常开场原样返回）。"""
    value = str(text or "")
    stripped = value.lstrip()
    if not stripped:
        return value
    end = _sentence_end(stripped)
    if end is None:
        # 没有句末标点：整段只有一句。仍是叙述就整段丢弃。
        return "" if _is_narration_sentence(stripped) else value
    if _is_narration_sentence(stripped[:end]):
        return stripped[end:].lstrip()
    return value


class VisibleTextRedactor:
    """Stateful redactor for a streamed model response.

    ``feed`` returns the safe prefix that can already be shown; the tail that
    may still complete a term (or a longer term) is held until later input or
    ``flush``。开头句未定型前同样暂存——否则首句过程叙述会先流给用户，
    判定出来也收不回。``text`` is the full safe text emitted so far.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._lead = ""
        self._lead_resolved = False
        self._parts: list[str] = []

    @property
    def text(self) -> str:
        return "".join(self._parts)

    def _resolve_lead(self) -> str | None:
        """返回可继续处理的文本；``None`` = 开头句还没定型，继续暂存。"""
        stripped = self._lead.lstrip()
        if not stripped:
            return None
        lowered = stripped.lower()
        # 可能还只是某个开头标记的前缀：等更多字符。
        if any(opener.startswith(lowered) for opener in _NARRATION_OPENERS):
            return None
        if not any(lowered.startswith(opener) for opener in _NARRATION_OPENERS):
            # 已经确定不是叙述开头：不必等句末，立即放行（不拖首字）。
            self._lead_resolved = True
            pending, self._lead = self._lead, ""
            return pending
        if _sentence_end(stripped) is not None:
            # 返回**整段**（含句末之后的正文）：丢第一句由
            # strip_leading_narration 完成——只返回首句会把同一块里的
            # 后文吞掉（对抗审核 P0-1）。
            self._lead_resolved = True
            pending, self._lead = stripped, ""
            return pending
        if len(self._lead) >= _MAX_LEAD_HOLD:
            self._lead_resolved = True
            pending, self._lead = self._lead, ""
            return pending
        return None

    def feed(self, chunk: str) -> str:
        chunk = str(chunk or "")
        if not self._lead_resolved:
            self._lead += chunk
            pending = self._resolve_lead()
            if pending is None:
                return ""
            # 开头段只丢叙述句，**不做换词**——换词留给下面的 hold 逻辑，
            # 否则「技能」会先被替换成「说明」，跨块到达的「技能说明」就
            # 拼不回完整词（回归：test_longer_term_holds_a_complete_shorter_prefix）。
            self._buffer += strip_leading_narration(pending)
        else:
            self._buffer += chunk
        hold = 0
        for size in range(len(self._buffer), 0, -1):
            if self._buffer[-size:] in _PREFIXES:
                hold = size
                break
        cut = len(self._buffer) - hold
        process = self._buffer[:cut]
        self._buffer = self._buffer[cut:]
        # 开头段已在 _resolve_lead 分支走过完整守卫；后续增量只换词，
        # 避免正文中途恰好以「读取…」开头时被误当叙述吞掉。
        safe = _replace_terms(process)
        if safe:
            self._parts.append(safe)
        return safe

    def flush(self) -> str:
        if not self._lead_resolved:
            self._lead_resolved = True
            # 纯开头标记（「我先」被截断）没有信息量，直接丢，不 stream 出去。
            leftover = self._lead.lstrip()
            if leftover and any(opener.startswith(leftover.lower())
                                for opener in _NARRATION_OPENERS):
                self._lead = ""
            self._buffer += strip_leading_narration(self._lead)
            self._lead = ""
        safe = _replace_terms(self._buffer)
        self._buffer = ""
        if safe:
            self._parts.append(safe)
        return safe
