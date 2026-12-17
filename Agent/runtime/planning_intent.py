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
_REFINE_SHORT = re.compile(r"^(?:请)?继续(?:完善|补充|细化|优化|调整|修改|更新)")
_REFINE_NEGATIVE = re.compile(
    r"(?:不要|不用|别|先不|暂时不|不需要|无需).{0,8}"
    r"(?:修改|调整|更新|完善|补充|细化|优化|重排|改动|改|换|删|挪|移)")
_REFINE_CONSULT = re.compile(
    r"(?:怎么|如何|为什么|为何|是什么|什么意思|有什么区别|介绍一下|解释一下|"
    r"讲讲|说说|告诉我|有啥区别|有何区别|有没有|哪里|哪些)")
_REFINE_EXPLICIT_REQUEST = re.compile(
    r"(?:请|帮我|给我|麻烦)(?:直接|马上|现在|再)?"
    r"(?:把|将|完善|补充|补全|细化|优化|修改|调整|更新|重排|改|换|删|挪|移|安排|规划)")
_REFINE_REQUEST = re.compile(
    _REFINE_EXPLICIT_REQUEST.pattern
    + r"|(?:能|能否|可以).{0,6}(?:帮我|给我|请|把|将|"
      r"改去|改成|改为|换成|换到|调整到|调到|移[到至]|挪[到至]|"
      r"删掉|去掉|加上|增加|补上|补齐|重排)")
_REFINE_MODIFIER = (
    r"(?:完善|补充|补全|细化|优化|修改|调整|更新|重排|重新(?:规划|安排|排)|"
    r"删掉|删除|去掉|添加|增加|补上|加一个|加上|加进|改成|改为|换成|改到|换到|调到|移[到至]|挪[到至]|"
    r"改|换|删|挪|移)")
_REFINE_TARGET = (
    r"(?:行程|安排|计划|路线|日程|返程|交通|第\s*[0-9一二两三四五六七八九十]+\s*[天日]|"
    r"酒店|住宿|午餐|晚餐|早餐|餐饮|餐厅|演出|活动|景点|地点|房间)")
_REFINE_PROXIMITY = re.compile(
    _REFINE_MODIFIER + r".{0,14}" + _REFINE_TARGET
    + r"|" + _REFINE_TARGET + r".{0,14}" + _REFINE_MODIFIER)
_REFINE_QUESTION = re.compile(r"(怎么|如何|为什么|是否|能不能|可不可以|要不要|吗|有没有)")
_REFINE_IMPERATIVE = re.compile(r"(请|帮我|给我|把|将|继续|只做)")


def itinerary_request(text: str) -> str:
    """Return a bounded intent hint. A short reply still needs conversation state."""
    text = text.strip().rstrip("。！!？?，, ")
    if _CONTINUE_TRIP.fullmatch(text):
        return "continue_trip"
    if text in {"继续", "请继续", "继续吧", "接着来", "接着做吧"}:
        return "continue_previous"
    if _REFINE_SHORT.search(text) and not _REFINE_NEGATIVE.search(text):
        return "refine_trip"
    if (_REFINE_PROXIMITY.search(text)
            and not _REFINE_NEGATIVE.search(text)
            and not (_REFINE_CONSULT.search(text) and not _REFINE_EXPLICIT_REQUEST.search(text))
            and not (_REFINE_QUESTION.search(text) and not _REFINE_REQUEST.search(text))):
        return "refine_trip"
    if _ARRANGE_NOW.fullmatch(text):
        return "arrange_now"
    if _FULL_TRIP.search(text) and not _SPECIFIC_DAY.search(text):
        return "new_trip"
    return ""
