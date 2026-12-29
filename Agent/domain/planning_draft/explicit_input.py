# -*- coding: utf-8 -*-
"""用户原话证据归一与预算等值判定（Ask 证据链共用边界）。

职责边界：字段取值验证由结构化命题验证承担（见
``domain.planning_draft.propositions``），本模块只做证据记录归一、
quote 文本展开与预算等值比较：

- :func:`normalize_user_evidence`：把用户原话（初始消息 + 历次 Ask 答案）
  归一为有序结构化记录。Ask 的**题干只提供上下文**，不进入用户原话；
  只有用户的答案/消息才是证据（``runtime`` 内核恢复路径与命题验证面的
  证据域构造都以此为唯一入口）；
- :func:`evidence_quote_texts`：把证据记录展开为 quote 校验文本序列
  （消息原文 + Ask 答案；天数题的裸数字回答在同一记录文本追加 ``N天``
  归一片段，使其可作为 ``day_count`` 命题被日历重算）。字段作用域拆分由 ``propositions``
  按绑定元数据完成；quote 由模型锚定证据位置，残余语义风险由自纠与评估兜底；
- :func:`budget_values_equivalent`：预算表达的金额归一等值判定
  （``requirements_impact`` 判定"仅等值表达变化"时复用，1W/1万/一万与
  1万元 同额；限定词语义签名不一致时 fail-closed）。

依赖方向：仅依赖标准库，不 import 领域字段校验模块或工具层；无网络、
无模型调用。
"""
from __future__ import annotations

import re
from typing import Any, Mapping

__all__ = [
    "budget_values_equivalent",
    "evidence_quote_texts",
    "evidence_quotes",
    "normalize_user_evidence",
]

_QA_ANSWER_LINE = re.compile(r"^回答[:：]\s*(.*)$")
_QA_NUMBERED_PROMPT = re.compile(r"^\d+[.、]\s*(.+)$")

#: 天数问题的题干特征（只用于识别裸数字答案的语义，题干本身不是证据）。
_DAY_QUESTION_PROMPT = re.compile(r"(?<!第)(?:几|多少)\s*天")
_BARE_QUANTITY = re.compile(r"^(\d{1,2}|[一二两三四五六七八九十]{1,3})$")


def _parse_qa_evidence_text(text: str) -> list[dict[str, Any]]:
    """把 Ask 渲染文本拆成结构化证据：题干只做上下文，回答行才是用户原话。"""
    source = str(text or "")
    expanded: list[str] = []
    for line in source.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith(("回答：", "回答:")):
            split_at = None
            for marker in ("回答：", "回答:"):
                index = line.find(marker)
                if index > 0:
                    split_at = index
                    break
            if split_at is not None:
                prefix = line[:split_at].strip()
                if ("？" in prefix or "?" in prefix
                        or _QA_NUMBERED_PROMPT.match(prefix)):
                    expanded.append(prefix)
                    expanded.append(line[split_at:].strip())
                    continue
        expanded.append(line)
    raw_lines = expanded
    if not any(_QA_ANSWER_LINE.match(line.strip()) for line in raw_lines):
        stripped = source.strip()
        return [{"kind": "message", "text": stripped}] if stripped else []
    records: list[dict[str, Any]] = []
    pending_prompt: list[str] = []
    index = 0
    while index < len(raw_lines):
        line = raw_lines[index].strip()
        index += 1
        if not line:
            pending_prompt = []
            continue
        numbered = _QA_NUMBERED_PROMPT.match(line)
        if numbered:
            pending_prompt = [numbered.group(1).strip()]
            continue
        answer_match = _QA_ANSWER_LINE.match(line)
        if answer_match:
            records.append({
                "kind": "ask_answer",
                "question_id": "",
                "field": "",
                "prompt": " ".join(part for part in pending_prompt if part).strip(),
                "answer": answer_match.group(1).strip(),
            })
            pending_prompt = []
            continue
        lookahead = index
        while lookahead < len(raw_lines) and not raw_lines[lookahead].strip():
            lookahead += 1
        if lookahead < len(raw_lines) and _QA_ANSWER_LINE.match(raw_lines[lookahead].strip()):
            pending_prompt.append(line)
            continue
        pending_prompt = []
        records.append({"kind": "message", "text": line})
    return records


def normalize_user_evidence(source: Any) -> list[dict[str, Any]]:
    """证据源归一为有序记录：文本按问答渲染格式拆分，记录列表保持结构。

    记录形态：
    - ``{"kind": "message", "text": ...}``：无题干的用户消息；
    - ``{"kind": "ask_answer", "question_id": ..., "field": ...,
      "prompt": ..., "answer": ...}``：Ask 单题答案（prompt 仅上下文）；
      生产恢复记录若携带来源 ``interaction_id`` 则原样保留，供长期记忆
      沉淀核对来源交互（不影响 quote 存在性/作用域判断）。
    """
    if isinstance(source, str):
        return _parse_qa_evidence_text(source)
    if isinstance(source, Mapping):
        source = (source,)
    if not isinstance(source, (list, tuple)):
        return []
    records: list[dict[str, Any]] = []
    for item in source:
        if not isinstance(item, Mapping):
            continue
        has_answer = "answer" in item
        kind = str(item.get("kind") or ("ask_answer" if has_answer else "message"))
        if kind == "ask_answer":
            answer = str(item.get("answer") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            field = str(item.get("field") or "").strip()
            question_id = str(item.get("question_id") or "").strip()
            interaction_id = str(item.get("interaction_id") or "").strip()
            if answer:
                record = {
                    "kind": "ask_answer",
                    "question_id": question_id,
                    "field": field,
                    "prompt": prompt,
                    "answer": answer,
                }
                if interaction_id:
                    record["interaction_id"] = interaction_id
                if item.get("options"):
                    record["options"] = tuple(item["options"])
                records.append(record)
            else:
                continue
        else:
            text = str(item.get("text", item.get("content", "")) or "").strip()
            if text:
                records.append({"kind": "message", "text": text})
            else:
                continue
        for key in ("answered_at", "anchor"):
            if item.get(key):
                records[-1][key] = item[key]
    return records


def _day_answer_fragment(answer: str) -> str:
    """天数问题的裸数字回答转成同义天数片段，仅用于证据解析，不改原话。"""
    text = str(answer or "").strip()
    if _BARE_QUANTITY.match(text):
        return f"{text}天"
    return text


def evidence_quotes(records: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """证据记录 → (quote 校验文本序列, 各文本的字段绑定)（题干不进入）。

    - ``message`` 记录：用户消息原文，字段绑定为 ``""``（对所有字段开放）；
    - ``ask_answer`` 记录：**原始答案文本始终进入证据域**（quote 须逐字
      摘自用户原话，裸数字答案 "9" 的原文保留在证据域中）；天数题
      （``field=travel_days`` 或无 field 但题干在问天数）的裸数字回答
      在同一记录文本追加 ``N天`` 归一片段，供 ``day_count`` 命题日历重算
      （不新增证据序号，provenance 仍指向原答案记录）；
    - 字段绑定取答案记录的 ``field``（生产 ``answer_records`` 携带），
      供 ``propositions`` 做同字段作用域校验（他题绑定答案不能支持本字段）。
    """
    texts: list[str] = []
    fields: list[str] = []
    for record in records:
        if record.get("kind") == "message":
            text = str(record.get("text") or "").strip()
            if text:
                texts.append(text)
                fields.append("")
            continue
        answer = str(record.get("answer") or "").strip()
        if not answer:
            continue
        field = str(record.get("field") or "")
        prompt = str(record.get("prompt") or "")
        evidence_text = answer
        if field == "travel_days" or (
                not field and _DAY_QUESTION_PROMPT.search(prompt)):
            fragment = _day_answer_fragment(answer)
            if fragment != answer:
                evidence_text = f"{answer}（{fragment}）"
        texts.append(evidence_text)
        fields.append(field)
    return texts, fields


def evidence_quote_texts(records: list[dict[str, Any]]) -> list[str]:
    """证据记录 → 命题 quote 校验文本序列（测试与脚本辅助；字段绑定见
    :func:`evidence_quotes`，生产路径使用后者）。"""
    return evidence_quotes(records)[0]


# ── 预算表达等值判定（requirements_impact 复用） ─────────────────────────

#: 预算金额口语写法归一：1W/1w/1万 = 10000，3k/3千 = 3000。
_BUDGET_UNITS: Mapping[str, int] = {
    "万": 10000, "w": 10000, "W": 10000, "千": 1000, "k": 1000, "K": 1000,
}
_BUDGET_AMOUNT_RE = re.compile(
    r"(?<![\dA-Za-z])(\d+(?:\.\d+)?)\s*(万|[wW]|千|[kK])?\s*(?:块钱|块|元|rmb|RMB|￥|¥)?"
)
#: 「1万5」「1W5」口语：万后单个数字表示千位（15000）。
_BUDGET_TEN_THOUSAND_TAIL_RE = re.compile(
    r"(?<![\dA-Za-z])(\d+(?:\.\d+)?)\s*(万|[wW])\s*(\d)(?!\d)\s*"
    r"(?:块钱|块|元|rmb|RMB|￥|¥)?"
)
_CN_BUDGET_RE = re.compile(r"[零一二两三四五六七八九十百千万]+")
_CN_DIGITS: Mapping[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _cn_budget_value(raw: str) -> float | None:
    """中文金额：一万/两万五/三千五/一百五 等口语；无单位纯中文数字不猜测。"""
    if not raw or not any(ch in raw for ch in "十百千万"):
        return None
    total: int = 0
    section: int = 0
    number: int = 0
    last_unit: int | None = None
    tail_allowed = False
    for ch in raw:
        if ch == "零":
            number = 0
            tail_allowed = False
        elif ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch == "十":
            section += (number or 1) * 10
            number = 0
            last_unit = 10
            tail_allowed = True
        elif ch in ("百", "千"):
            if number == 0:
                return None
            unit = 100 if ch == "百" else 1000
            section += number * unit
            number = 0
            last_unit = unit
            tail_allowed = True
        elif ch == "万":
            amount = section + number
            if amount == 0:
                return None
            total += amount * 10000
            section = 0
            number = 0
            last_unit = 10000
            tail_allowed = True
        else:
            return None
    # 「一百五 / 三千五 / 一万五」口语尾数：末位数字表示下一级单位。
    if number and tail_allowed and last_unit in (100, 1000, 10000):
        total += number * (last_unit // 10)
        number = 0
    value = total + section + number
    return float(value) if value > 0 else None


def _budget_amounts(text: str) -> set[float]:
    """用户原话中的预算金额（统一为元）。

    只做金额解析与单位归一，不做肯定/否定语境分桶：否定、限定词差异由
    ``_budget_qualifier_signature`` 对残余文本 fail-closed 处理，无法归类
    的限定表达不会被误判为等值。
    """
    text = _normalize_text(text)
    amounts: set[float] = set()

    def record(value: float) -> None:
        if value > 0:
            amounts.add(round(value, 2))

    tail_spans: list[tuple[int, int]] = []
    for match in _BUDGET_TEN_THOUSAND_TAIL_RE.finditer(text):
        try:
            base = float(match.group(1))
            tail = int(match.group(3))
        except ValueError:
            continue
        record(base * 10000 + tail * 1000)
        tail_spans.append((match.start(), match.end()))
    for match in _BUDGET_AMOUNT_RE.finditer(text):
        if any(start <= match.start() < end for start, end in tail_spans):
            continue
        raw = match.group(1)
        unit = match.group(2)
        try:
            value = float(raw)
        except ValueError:
            continue
        if unit:
            value *= _BUDGET_UNITS.get(unit, 1)
        record(value)
    for match in _CN_BUDGET_RE.finditer(text):
        value = _cn_budget_value(match.group(0))
        if value is not None:
            record(value)
    return amounts


_BUDGET_SCOPE_PERSON_RE = re.compile(
    r"(?:人均|每人|每个人|按人|人头|/人)")
_BUDGET_SCOPE_DAY_RE = re.compile(r"(?:每天|每日|日均|每晚|/天)")
_BUDGET_CAP_RE = re.compile(
    r"(?:以内|以下|不超过|不要超过|别超过|最多|至多|上限(?:是|为)?|封顶|"
    r"不高于|别高于|控制在)")
_BUDGET_APPROX_RE = re.compile(r"(?:左右|上下|大约|大概|约莫|差不多)")
_BUDGET_MIN_RE = re.compile(r"(?:(?<!一)起步|(?<!一)起(?!码))")
_BUDGET_INCLUSION_RE = re.compile(
    r"(不含|不包括|不包含|除去|去掉|除了|含|包含|包括)"
    r"([^，,。；;、（）()【】\[\]\s|]+)")
_BUDGET_FILLER_RE = re.compile(
    r"(?:预算|预计|花费|费用|开销|总计|总额|总|合计|人民币|rmb|RMB|整|吧|呢|啊|呀|的|了|"
    r"人均|每人|每个人|按人|人头|每天|每日|日均|每晚|全程|全部|总共|"
    r"以内|以下|不超过|不要超过|别超过|最多|至多|上限(?:是|为)?|封顶|不高于|别高于|控制在|"
    r"大约|大概|约莫|差不多|左右|上下|起(?:步)?|预算内|总预算内)")
# 金额两侧的比较、加减、范围符号可能改变约束，不能作为标点抹除。
_BUDGET_PUNCT_RE = re.compile(r"[\s|，,。；;、（）()【】\[\]{}《》_/\\:：]+")


def _budget_amount_spans(text: str) -> list[tuple[int, int]]:
    """金额表达在规范化文本中的区间（与 ``_budget_amounts`` 同一解析口径）。"""
    spans: list[tuple[int, int]] = []
    tail_spans: list[tuple[int, int]] = []
    for match in _BUDGET_TEN_THOUSAND_TAIL_RE.finditer(text):
        spans.append((match.start(), match.end()))
        tail_spans.append((match.start(), match.end()))
    for match in _BUDGET_AMOUNT_RE.finditer(text):
        if any(start <= match.start() < end for start, end in tail_spans):
            continue
        spans.append((match.start(), match.end()))
    for match in _CN_BUDGET_RE.finditer(text):
        if _cn_budget_value(match.group(0)) is not None:
            spans.append((match.start(), match.end()))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _budget_qualifier_signature(text: str) -> tuple[str, ...] | None:
    """预算限定词语义签名；无法归类或残留未知词时 fail-closed 返回 None。"""
    normalized = _normalize_text(text)
    spans = _budget_amount_spans(normalized)
    # 多笔金额不能只比较金额集合，会丢失金额与各自用途的对应关系。
    if len(spans) != 1:
        return None
    start, end = spans[0]
    residual = normalized[:start] + "|" + normalized[end:]

    tags: set[str] = set()
    per_person = bool(_BUDGET_SCOPE_PERSON_RE.search(residual))
    per_day = bool(_BUDGET_SCOPE_DAY_RE.search(residual))
    if per_person:
        tags.add("scope:person")
    if per_day:
        tags.add("scope:day")
    if not per_person and not per_day:
        tags.add("scope:total")
    cap = bool(_BUDGET_CAP_RE.search(residual))
    approx = bool(_BUDGET_APPROX_RE.search(residual))
    minimum = bool(_BUDGET_MIN_RE.search(residual))
    if cap:
        tags.add("bound:cap")
    if approx:
        tags.add("bound:approx")
    if minimum:
        tags.add("bound:min")
    if not (cap or approx or minimum):
        tags.add("bound:exact")

    matches = list(_BUDGET_INCLUSION_RE.finditer(residual))
    for match in matches:
        prefix, phrase = match.group(1), match.group(2)
        polarity = ("exclude"
                    if prefix in {"不含", "不包括", "不包含", "除去", "去掉", "除了"}
                    else "include")
        # 包含项是开放文本，保留完整短语，避免按已知名词吞掉新增费用。
        tags.add(f"{polarity}:{phrase}")
    kept: list[str] = []
    cursor = 0
    for match in matches:
        kept.append(residual[cursor:match.start()])
        cursor = match.end()
    kept.append(residual[cursor:])
    leftover = _BUDGET_PUNCT_RE.sub("", _BUDGET_FILLER_RE.sub("", "".join(kept)))
    if leftover:
        return None
    return tuple(sorted(tags))


def budget_values_equivalent(left: Any, right: Any) -> bool:
    """预算表达等值：金额相同且语义限定词一致；限定词未知时 fail-closed。"""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    left_values = _budget_amounts(left)
    right_values = _budget_amounts(right)
    if not left_values or not right_values or left_values != right_values:
        return False
    left_signature = _budget_qualifier_signature(left)
    right_signature = _budget_qualifier_signature(right)
    return (left_signature is not None and left_signature == right_signature)
