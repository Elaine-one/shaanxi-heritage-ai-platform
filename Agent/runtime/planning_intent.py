"""Conservative startup routing for requests to arrange a whole trip."""

import re


_FULL_TRIP = re.compile(
    r"^(?:(?:请|先|能否|能不能|可以|可不可以)?(?:帮我(?:们)?|给我(?:们)?|替我(?:们)?)(?:先)?"
    r"|(?:我(?:们)?想|我(?:们)?要)(?:请你)?|(?:请|先))"
    r"(?:安排|规划|设计|拟定|排)(?:一下|一份)?.{0,80}(?:行程|旅行路线|[0-9一二两三四五六七八九十]+日游)"
)
_SPECIFIC_DAY = re.compile(r"第\s*[0-9一二两三四五六七八九十]+\s*[天日]|最后[一1]天|返程当天")
_ARRANGE_NOW = re.compile(
    r"^(?:好[，,、 ]*)?(?:那(?:就)?|就)?(?:先)?(?:帮我(?:们)?)?"
    r"(?:排出来|把行程排出来|排一下(?:行程)?|开始(?:排(?:行程)?|安排(?:行程)?|规划(?:行程)?))[吧嘛]?$"
)
_CONTINUE_TRIP = re.compile(r"^(?:请)?继续(?:规划|排行程|安排(?:行程)?|把行程补(?:齐|完))吧?$")
_REFINE_TRIP = re.compile(
    r"(?:完善|补充|细化|优化|修改|调整|更新|重排).{0,12}(?:行程|安排|计划|路线|日程)"
    r"|(?:行程|安排|计划|路线|日程).{0,12}(?:完善|补充|细化|优化|修改|调整|更新|重排)")
_REFINE_QUESTION = re.compile(r"(怎么|如何|为什么|是否|能不能|可不可以|要不要|吗)")
_REFINE_IMPERATIVE = re.compile(r"(请|帮我|给我|把|将|继续|只做)")


def itinerary_request(text: str) -> str:
    """Return a bounded intent hint. A short reply still needs conversation state."""
    text = text.strip().rstrip("。！!？?，, ")
    if _CONTINUE_TRIP.fullmatch(text):
        return "continue_trip"
    if text in {"继续", "请继续", "继续吧", "接着来", "接着做吧"}:
        return "continue_previous"
    if _REFINE_TRIP.search(text) and (
            not _REFINE_QUESTION.search(text) or _REFINE_IMPERATIVE.search(text)):
        return "refine_trip"
    if _ARRANGE_NOW.fullmatch(text):
        return "arrange_now"
    if _FULL_TRIP.search(text) and not _SPECIFIC_DAY.search(text):
        return "new_trip"
    return ""
