"""User-visible vocabulary guard: internal terms never reach the chat."""
from Agent.runtime.visible_text import (
    VisibleTextRedactor,
    redact_visible_text,
    strip_leading_narration,
)


def test_mid_text_internal_vocabulary_is_replaced():
    # 开头是正常内容 → 不被当叙述丢弃；中途内部词汇照常替换。
    text = redact_visible_text(
        "三条主线如下：\n我会先读取工作稿和技能说明，再把内容写进工作稿。")
    assert "技能" not in text
    assert "工作稿" not in text
    assert "当前行程" in text
    assert "说明" in text
    assert text.startswith("三条主线如下")


def test_leading_process_narration_is_dropped():
    """真机 2026-10-31：正文首句是「我先读取规划说明和你的收藏…」，
    属于内部过程而非回答，用户明确反馈这是问题。"""
    text = redact_visible_text(
        "我先读取规划说明和你的收藏，再把行程排成可讨论的当前行程。\n\n"
        "## 三天行程已排好")
    assert text.startswith("## 三天行程已排好")
    assert "规划说明" not in text


def test_english_process_narration_is_dropped():
    text = redact_visible_text(
        "I'll start by reading the planning skill and creating a draft for you."
        "## 先给你一个方向")
    assert text.startswith("## 先给你一个方向")


def test_real_machine_narration_phrasing_is_dropped():
    """真机 2026-10-31 transcript 原文：措辞与提示词示例不同（"读一下/规划流程"）。"""
    text = "我先读一下规划流程，再把你的条件记下来。\n\n## 三天行程已排好"
    assert strip_leading_narration(text).startswith("## 三天行程已排好")


def test_same_chunk_remainder_after_narration_is_kept():
    """对抗审核 P0-1：首句与后文落在同一块时，后文不得被吞。"""
    redactor = VisibleTextRedactor()
    out = redactor.feed("我先看看条件。好的，三天可行，")
    out += redactor.feed("第一天去兵马俑。")
    out += redactor.flush()
    assert out == "好的，三天可行，第一天去兵马俑。"


def test_non_streamed_multi_sentence_narration_keeps_body():
    text = "我先说结论：三天可行。第一天去兵马俑，第三天回程。"
    assert strip_leading_narration(text) == text
    text2 = "我先读取规划说明。\n\n## 三天行程\n\n第一天…"
    assert strip_leading_narration(text2).startswith("## 三天行程")


def test_decimal_and_url_are_not_split_as_sentence_end():
    """对抗审核 P1-1：半角句点不能腰斩小数/URL/缩写。"""
    assert redact_visible_text(
        "我先查一下，全程大约 3.5 小时。以下是安排：") == "以下是安排："
    assert redact_visible_text(
        "I'll check https://example.com/page. Here is the plan:") == (
            "Here is the plan:")
    assert redact_visible_text(
        "I'll plan a 3.5 day trip. Itinerary follows.") == "Itinerary follows."
    # 未被守卫处理的内容不受影响
    assert redact_visible_text("全程 3.5 小时，票价 12.5 元。") == "全程 3.5 小时，票价 12.5 元。"


def test_flush_drops_truncated_opener_prefix():
    redactor = VisibleTextRedactor()
    assert redactor.feed("我先") == ""
    assert redactor.flush() == ""
    assert redactor.text == ""


def test_legit_leading_sentence_without_process_verb_is_kept():
    text = "我先说结论：三天行程可行。"
    assert strip_leading_narration(text) == text


def test_narration_mid_text_is_not_dropped():
    text = "结论如下。我先读取一下路线数据，稍后补充。"
    assert strip_leading_narration(text) == text


def test_streaming_term_split_across_chunks_is_replaced():
    redactor = VisibleTextRedactor()
    out = "".join(redactor.feed(chunk) for chunk in ("技", "能", "说", "明"))
    out += redactor.flush()
    assert out == "说明"
    assert "技能" not in redactor.text


def test_streaming_drops_narration_before_emitting_any_delta():
    # 首句没定型前不能先流给用户（流出去就收不回）。
    redactor = VisibleTextRedactor()
    out = redactor.feed("我先读取")
    assert out == ""
    out += redactor.feed("规划说明和你的收藏。")
    assert out == ""
    out += redactor.feed("结论如下")
    out += redactor.flush()
    assert out == "结论如下"


def test_longer_term_holds_a_complete_shorter_prefix():
    redactor = VisibleTextRedactor()
    assert redactor.feed("技能") == ""
    assert redactor.feed("说明") == "说明"
    assert "技能" not in redactor.text


def test_flush_emits_a_held_partial_term():
    redactor = VisibleTextRedactor()
    assert redactor.feed("工") == ""
    assert redactor.flush() == "工"


def test_ordinary_words_are_untouched():
    redactor = VisibleTextRedactor()
    assert redactor.feed("传统技艺") == "传统技艺"
    assert redactor.flush() == ""


def test_streaming_narration_only_response_is_empty():
    redactor = VisibleTextRedactor()
    assert redactor.feed("我先查询收藏。") == ""
    assert redactor.flush() == ""
    assert redactor.text == ""
