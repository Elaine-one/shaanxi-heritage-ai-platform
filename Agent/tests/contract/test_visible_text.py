"""User-visible vocabulary guard: internal terms never reach the chat."""
from Agent.runtime.visible_text import VisibleTextRedactor, redact_visible_text


def test_complete_text_replaces_internal_vocabulary():
    text = redact_visible_text("我会先读取工作稿和技能说明，再把行程写入工作稿。")
    assert "技能" not in text
    assert "工作稿" not in text
    assert "当前行程" in text
    assert "说明" in text


def test_streaming_term_split_across_chunks_is_replaced():
    redactor = VisibleTextRedactor()
    out = "".join(redactor.feed(chunk) for chunk in ("技", "能", "说", "明"))
    out += redactor.flush()
    assert out == "说明"
    assert "技能" not in redactor.text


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
