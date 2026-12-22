# -*- coding: utf-8 -*-
"""多问题批量交互契约。

一次中断可承载 N 题，答案逐题配对（数量不符/未知 id → 整批拒绝），单题为
长度 1 的特例（向后兼容旧现场）。

冻结字段（snake_case）::

    questions[] = {id, prompt, options, multi_select, allow_free_text, field}
    answers[]   = {id, answer}

要点：

- ``InteractionRequest.questions`` 以**原始映射元组**承载（run_store 的
  JSON 列经 ``asdict``/``**payload`` 往返无损；不依赖 dataclass 往返）；
  读取方经 :func:`question_specs` 取得校验后的 :class:`QuestionSpec`；
- **单题兼容**：``questions`` 为空 = 旧单题现场，顶层
  ``prompt/options/multi_select/allow_free_text/field`` 即该题；非空时顶层
  ``prompt`` 由第一题派生（旧消费者——SSE 渲染、Transcript 摘要——仍可读）；
- **答案形态互斥**：``answer``（单题旧形态）与 ``answers``（批量新形态）
  只能取一，同时提供 → VALIDATION_ERROR；
- **题干语义保留**：渲染给模型/下一模型步的答案文本按题干补计量单位——
  数量题（几/多少天、几/多少人）的裸数字回答渲染为「9天」「3人」，
  使「这次想玩几天？」+「回答：9」能读出天数 9；落库与 Transcript 仍用
  用户原始答案文本，不改写；
- **幂等键** = ``(interaction_id, answer_hash)``：``answer_hash`` 是规范化
  答案的 SHA-256（键排序、UTF-8、无空白 JSON），同批重复 resume 返回首次
  结果而不重复落 Transcript；
- **禁止超时默认作答**：本模块不提供任何"缺失即用默认值"的路径——缺题
  即整批拒绝（``InteractionAnswersInvalid``）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "QUESTION_FIELDS",
    "QuestionSpec",
    "QuestionAnswer",
    "InteractionAnswersInvalid",
    "normalize_questions",
    "question_specs",
    "canonical_answers",
    "answer_hash",
    "answers_from_payload",
    "format_answers_for_model",
    "render_answer_for_model",
]

#: 题目字段的冻结集合（新增字段须同步更新本表与参数校验）。
QUESTION_FIELDS = ("id", "prompt", "options", "multi_select",
                   "allow_free_text", "field")

#: 每批题数上限 / 每 Run 题数上限的默认值（env 键见 limits）。
DEFAULT_MAX_QUESTIONS_PER_BATCH = 4
DEFAULT_MAX_QUESTIONS_PER_RUN = 16


class InteractionAnswersInvalid(ValueError):
    """批量答案不合法（整批拒绝、同批可重试）。

    ``reason`` 供上层映射为 ``VALIDATION_ERROR`` 的可执行文案；本异常不出
    现在正常路径上（fail-closed）。
    """

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        self.reason = str(reason)
        self.detail = detail
        super().__init__(self.reason if not detail else f"{self.reason}: {detail}")


@dataclass(frozen=True)
class QuestionSpec:
    """一题的呈现定义（模型侧 ``ask_user`` 参数 → 服务端归一化）。"""

    id: str
    prompt: str
    options: tuple[str, ...] = ()
    multi_select: bool = False
    allow_free_text: bool = True
    field: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("题目标识不得为空")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("题目正文不得为空")
        if len(self.id) > 64:
            raise ValueError("题目标识过长")

    def to_payload(self) -> dict[str, Any]:
        return {"id": self.id, "prompt": self.prompt,
                "options": list(self.options), "multi_select": self.multi_select,
                "allow_free_text": self.allow_free_text, "field": self.field}


@dataclass(frozen=True)
class QuestionAnswer:
    """一题的答案（批量形态）。"""

    id: str
    answer: str

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("答案题目标识不得为空")
        if not isinstance(self.answer, str):
            raise ValueError("答案必须是字符串")


def _as_mapping(item: Any) -> Mapping[str, Any]:
    if not isinstance(item, Mapping):
        raise InteractionAnswersInvalid("question_not_mapping")
    return item


def normalize_questions(
    raw: Iterable[Any], *, max_questions: int = DEFAULT_MAX_QUESTIONS_PER_BATCH,
) -> tuple[QuestionSpec, ...]:
    """把模型自报的题目列表归一化为 :class:`QuestionSpec` 元组。

    - 未知字段 / 缺字段 / 空正文 / 重复 id / 超过每批上限 → 整批拒绝；
    - 不提供任何"缺失即补默认"的静默路径。
    """
    if max_questions < 1:
        raise ValueError("每批题数上限必须为正数")
    specs: list[QuestionSpec] = []
    seen: set[str] = set()
    for item in raw:
        value = _as_mapping(item)
        unknown = set(value) - set(QUESTION_FIELDS)
        if unknown:
            raise InteractionAnswersInvalid(
                "question_unknown_field", detail=",".join(sorted(unknown)))
        question_id = value.get("id")
        prompt = value.get("prompt")
        if not isinstance(question_id, str) or not question_id.strip():
            raise InteractionAnswersInvalid("question_id_missing")
        # 查重用 **strip 后** 的 id —— 原始值查重会让 ``"a"`` 与 ``"a "``
        # 同时通过、归一化后撞成同一 id，产生"永久不可答"的交互。
        normalized_id = question_id.strip()
        if normalized_id in seen:
            raise InteractionAnswersInvalid("question_id_duplicated",
                                            detail=normalized_id)
        seen.add(normalized_id)
        if not isinstance(prompt, str) or not prompt.strip():
            raise InteractionAnswersInvalid("question_prompt_missing",
                                            detail=question_id)
        options = value.get("options")
        if options is None:
            options = ()
        # 假值（""/0/False）不静默归零——非列表即拒（"选项非法"）。
        if not isinstance(options, (list, tuple)) or any(
                not isinstance(option, str) or not option.strip()
                for option in options):
            raise InteractionAnswersInvalid("question_options_invalid",
                                            detail=question_id)
        multi_select = value.get("multi_select", False)
        allow_free_text = value.get("allow_free_text", True)
        field = value.get("field", "")
        if not isinstance(multi_select, bool) or not isinstance(allow_free_text, bool):
            raise InteractionAnswersInvalid("question_flags_invalid",
                                            detail=question_id)
        if not isinstance(field, str):
            raise InteractionAnswersInvalid("question_field_invalid",
                                            detail=question_id)
        try:
            specs.append(QuestionSpec(
                id=normalized_id, prompt=prompt.strip(),
                options=tuple(str(option).strip() for option in options),
                multi_select=multi_select, allow_free_text=allow_free_text,
                field=field.strip()))
        except ValueError as error:
            raise InteractionAnswersInvalid("question_invalid",
                                            detail=str(error)) from None
    if not specs:
        raise InteractionAnswersInvalid("questions_empty")
    if len(specs) > max_questions:
        raise InteractionAnswersInvalid(
            "questions_over_batch_limit", detail=str(max_questions))
    return tuple(specs)


def question_specs(interaction: Any, *, max_questions: int = DEFAULT_MAX_QUESTIONS_PER_BATCH) -> tuple[QuestionSpec, ...]:
    """从 interaction 读取题目列表（旧单题现场 → 长度 1 的合成题目）。

    旧现场（``questions`` 为空）合成 id=``"q1"`` 的单题，字段沿用顶层——
    这是**兼容投影**而非"默认作答"：答案仍必须显式给出。
    """
    raw = getattr(interaction, "questions", None) or ()
    if raw:
        return normalize_questions(raw, max_questions=max_questions)
    prompt = getattr(interaction, "prompt", "")
    try:
        return (QuestionSpec(
            id="q1", prompt=str(prompt),
            options=tuple(getattr(interaction, "options", ()) or ()),
            multi_select=bool(getattr(interaction, "multi_select", False)),
            allow_free_text=bool(getattr(interaction, "allow_free_text", True)),
            field=str(getattr(interaction, "field", "") or ""),
        ),)
    except ValueError:
        raise InteractionAnswersInvalid("legacy_question_invalid") from None


def canonical_answers(pairs: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    """规范化答案（键排序、稳定序列化；供 hash 与落库共用）。"""
    return [{"id": str(question_id), "answer": str(answer)}
            for question_id, answer in pairs]


def answer_hash(pairs: Sequence[tuple[str, str]]) -> str:
    """``(interaction_id, answer_hash)`` 幂等键的后半：规范化答案的 SHA-256。

    规范化 = 键排序 + UTF-8 + 无多余空白（``separators=(",", ":")``）。
    """
    payload = json.dumps(canonical_answers(pairs), ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _validate_choice_answer(spec: QuestionSpec, text: str) -> None:
    # 完整选项优先：选项本身可以含顿号，不用 split 误拆。
    if text in spec.options or not spec.options:
        return
    # 有界动态匹配前端按定义顺序的多选编码，避免枚举全部 2^N 子集。
    positions = {0: 0}
    for option in spec.options:
        for offset, count in list(positions.items()):
            token = ("、" if count else "") + option
            if text.startswith(token, offset):
                end = offset + len(token)
                positions[end] = max(positions.get(end, 0), min(2, count + 1))
    count = positions.get(len(text), 0)
    if count > 1 and not spec.multi_select:
        raise InteractionAnswersInvalid("single_answer_multiple_options", detail=spec.id)
    if not count and not spec.allow_free_text:
        raise InteractionAnswersInvalid("answer_not_in_options", detail=spec.id)


def answers_from_payload(
    interaction: Any,
    *,
    answer: str | None = None,
    answers: Sequence[Mapping[str, Any]] | None = None,
    max_questions: int = DEFAULT_MAX_QUESTIONS_PER_BATCH,
) -> tuple[tuple[str, str], ...]:
    """解析并校验 resume 答案（单题旧形态 / 批量新形态），返回有序对。

    规则：
    - ``answer`` 与 ``answers`` **只能取一**；同时提供 → 整批拒绝；
    - 批量形态：数量必须与题目数相等、id 必须精确匹配（顺序无关）、
      答案非空字符串；任一不符 → 整批拒绝（不部分接受）；
    - 单题形态：仅当题目数为 1（单题现场或长度 1 的批量）时可用。
    """
    specs = question_specs(interaction, max_questions=max_questions)
    has_single = answer is not None
    has_batch = answers is not None
    if has_single and has_batch:
        raise InteractionAnswersInvalid("answer_and_answers_both_provided")
    if not has_single and not has_batch:
        raise InteractionAnswersInvalid("answer_missing")

    if has_single:
        if len(specs) != 1:
            raise InteractionAnswersInvalid(
                "single_answer_for_multi_question", detail=str(len(specs)))
        if not isinstance(answer, str) or not answer.strip():
            raise InteractionAnswersInvalid("answer_empty")
        _validate_choice_answer(specs[0], answer.strip())
        return ((specs[0].id, answer.strip()),)

    if not isinstance(answers, Sequence) or isinstance(answers, (str, bytes)):
        raise InteractionAnswersInvalid("answers_not_list")
    if len(answers) != len(specs):
        raise InteractionAnswersInvalid(
            "answers_count_mismatch", detail=f"{len(answers)}!={len(specs)}")
    expected = {spec.id for spec in specs}
    collected: dict[str, str] = {}
    for item in answers:
        value = _as_mapping(item)
        if set(value) != {"id", "answer"}:
            raise InteractionAnswersInvalid("answer_entry_fields_invalid")
        question_id = value.get("id")
        text = value.get("answer")
        if not isinstance(question_id, str) or question_id not in expected:
            raise InteractionAnswersInvalid("answer_unknown_question",
                                            detail=str(question_id))
        if question_id in collected:
            raise InteractionAnswersInvalid("answer_duplicated",
                                            detail=question_id)
        if not isinstance(text, str) or not text.strip():
            raise InteractionAnswersInvalid("answer_empty", detail=question_id)
        collected[question_id] = text.strip()
    # 顺序按题目定义（而非提交顺序）——落 Transcript/喂模型都稳定。
    for spec in specs:
        _validate_choice_answer(spec, collected[spec.id])
    return tuple((spec.id, collected[spec.id]) for spec in specs)


#: 数量题题干的计量信号：题干以「几/多少」+ 单位字提问。ask_user 的数字
#: 字段约定用纯数字选项/回答（不带单位），渲染文本若照搬裸数字会丢失
#: 题干语义——「这次想玩几天？」+「回答：9」必须能读出「9 天」，否则
#: 模型与下游按用户原话做的证据判定（天数须带「天」）都拿不到语义。
_DAY_PROMPT = re.compile(r"(?<!第)(?:几|多少)\s*天")
_PEOPLE_PROMPT = re.compile(r"(?:几|多少)\s*个?\s*(?:人|位|名)")
#: 裸数字回答（纯阿拉伯数字或中文数词；带单位的回答原样保留）。
_BARE_NUMBER = re.compile(r"^(\d{1,2}|[一二两三四五六七八九十]{1,3})$")


def _quantity_unit(prompt: str) -> str:
    """题干问的单一数量单位（天/人）；题干未问数量或同时问多种数量时不猜。"""
    units = set()
    if _DAY_PROMPT.search(prompt):
        units.add("天")
    if _PEOPLE_PROMPT.search(prompt):
        units.add("人")
    return units.pop() if len(units) == 1 else ""


def _render_answer_with_prompt_semantics(spec: "QuestionSpec | None",
                                         answer: str) -> str:
    """按题干语义渲染答案：数量题的裸数字回答补上题干要求的单位。

    只在题干明确问**单一**数量（天数/人数）且回答是裸数字时补单位；
    其余答案（带单位、非数字、未知题干）原样保留——这是保留题干语义，
    不是改写用户原话，也不做全局裸数字补单位。
    """
    if spec is None or not _BARE_NUMBER.match(answer):
        return answer
    unit = _quantity_unit(spec.prompt)
    return answer + unit if unit else answer


def format_answers_for_model(pairs: Sequence[tuple[str, str]], *,
                             questions: Sequence[QuestionSpec] = ()) -> str:
    """批量答案保留题干与对应关系；单题和无题干的旧调用保留原形。"""
    values = [(str(question_id), str(answer)) for question_id, answer in pairs]
    specs = {spec.id: spec for spec in questions}
    if len(values) == 1:
        return _render_answer_with_prompt_semantics(
            specs.get(values[0][0]), values[0][1])
    if specs:
        return "\n\n".join(
            f"{index}. {specs[question_id].prompt if question_id in specs else question_id}"
            f"\n回答：{_render_answer_with_prompt_semantics(specs.get(question_id), answer)}"
            for index, (question_id, answer) in enumerate(values, 1))
    return "\n".join(f"{index}. {answer}"
                     for index, (_question_id, answer) in enumerate(values, 1))


def render_answer_for_model(pairs: Sequence[tuple[str, str]]) -> str:
    """答案对 → 下一模型步的 user 文本（``format_answers_for_model`` 别名）。

    两个名字并存是为了在调用点表达意图：``format_answers_for_model`` 用于
    渲染给模型，``render_answer_for_model`` 用于 harness 侧生成 Transcript
    摘要文本——同一实现，避免两处漂移。
    """
    return format_answers_for_model(pairs)
