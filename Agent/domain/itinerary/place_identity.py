# -*- coding: utf-8 -*-
"""地点同一性判定（领域纯函数；工作稿校验与报告校验共用一个实现）。

同一对起终点字符串若在两处采用不同判定（语义匹配 vs 逐字相等），会出现
"编辑能通过的合法工作稿，报告无法生成"。本模块把判定下沉到领域层，
两边复用，避免规则漂移。
"""
from __future__ import annotations

import re

__all__ = ["same_route_place"]

_ADMIN_MARKERS = "省市县区镇乡旗盟"


def _admin_suffixes(text: str) -> tuple[str, ...]:
    """「陕西省西安市碑林区城墙」→ 逐步丢掉行政区前缀后的候选核心名。

    provider 会把行政层级拼在自然地名前，活动侧用自然名（例如
    ``陕西省西安市碑林区城墙`` vs ``西安城墙``）。
    """
    tokens = [token for token in re.findall(
        rf"[^{_ADMIN_MARKERS}]+[{_ADMIN_MARKERS}]?", text) if token]
    if len(tokens) <= 1:
        return ()
    return tuple("".join(tokens[index:]) for index in range(1, len(tokens)))


def _place_variants(value) -> tuple[str, ...]:
    """一个地点名的可比较形态（原名 + 去尾缀 + 丢行政区前缀的各级核心）。

    迭代到不动点：``陕西省西安市`` → 西安市 → 西安（去省前缀后再去市尾缀），
    使 ``西安``/``西安市``/``陕西省西安市`` 互相等价；其他用法（路线端点）
    的防误合分支不受影响（方位/分支标记、2 字短名规则照旧）。
    """
    text = "".join(str(value or "").split())
    if not text:
        return ()
    variants = [text]
    seen = {text}
    changed = True
    while changed:
        changed = False
        for base in tuple(variants):
            candidates = [base]
            if len(base) > 2 and base[-1] in "市区县":
                candidates.append(base[:-1])
            candidates.extend(_admin_suffixes(base))
            for candidate in candidates:
                if candidate and candidate not in seen:
                    seen.add(candidate)
                    variants.append(candidate)
                    changed = True
    return tuple(variants)


def _longest_common_substring(left: str, right: str) -> str:
    """最长公共子串（名称都很短，朴素 O(n*m) 足够）。"""
    best_start, best_len = 0, 0
    previous = [0] * (len(right) + 1)
    for i in range(1, len(left) + 1):
        current = [0] * (len(right) + 1)
        for j in range(1, len(right) + 1):
            if left[i - 1] == right[j - 1]:
                current[j] = previous[j - 1] + 1
                if current[j] > best_len:
                    best_len = current[j]
                    best_start = i - current[j]
        previous = current
    return left[best_start:best_start + best_len]


#: 方位/分支标记：模糊命中后，若"多出来的字"含这些字符，说明是**同园区的
#: 不同点**（大雁塔南广场 / 北广场、陕历博 / 陕历博秦汉馆、城墙朝阳门 /
#: 永宁门）——不能把 A 段的路线数据安到 B 段。
_PLACE_DISTINGUISHERS = frozenset("南北东西中门馆站校支分期")


def _extra_is_branch(long_name: str, common: str) -> bool:
    """模糊命中后，多出来的部分是否指向**同园区的另一个点**。

    只看两处（不能扫描全部多余字符：「西安城墙」的多余字是「西安」，其中
    「西」是方位词但显然不是分支）：
    1. 括号分支——`陕西历史博物馆(秦汉馆)`、`西安城墙(朝阳门)`；
    2. 紧邻公共核心的一字——`大雁塔|北|广场`、`大雁塔|南|广场`。
    """
    if not common:
        return False
    before, separator, after = long_name.partition(common)
    if not separator:
        return False
    if re.search(r"[（(].+?[)）]", before + after):
        return True
    adjacent = before[-1:] + after[:1]
    return any(char in _PLACE_DISTINGUISHERS for char in adjacent)


_BRACKET_SEGMENT = re.compile(r"[（(].+?[)）]")


def _has_bracket_segment(text) -> bool:
    return bool(_BRACKET_SEGMENT.search(str(text or "")))


def same_route_place(recorded, expected) -> bool:
    """路线记录与活动的同一地点判定（按语义而非逐字）。

    provider 常带省/市/区前缀、同一地点有多种叫法（``西安易俗社`` /
    ``易俗社文化街区``）。逐字比较会把它们判成不同地点，合法工作稿无法
    落库。这里按三级判定：

    1. 任一形态相等；
    2. 短名（≥2 字）是长名的后缀（``咸阳市`` ⊃ ``咸阳``）；
    3. 短名（≥3 字）包含于长名，或两者最长公共子串 ≥3 字且覆盖短名一半
       以上（``西安易俗社`` ↔ ``易俗社文化街区``）。

    边界：
    - 规则 2/3 命中后检查**多出来的字**是否含方位/分支标记，含则判不同——
      否则 ``大雁塔南广场`` / ``大雁塔北广场`` 会被当成同一地点，把 A 段的
      路线数字安到 B 段；
    - 刻意**不**放宽「城市名 = 任意该城市 POI」：``西安`` 与 ``西安北站`` 的
      公共子串只有 2 字，仍判不同。
    """
    left_variants = _place_variants(recorded)
    right_variants = _place_variants(expected)
    if not left_variants or not right_variants:
        return False
    # 带括号分支说明（`西安城墙(朝阳门)`）只能逐字相等：括号内容就是分支
    # 限定词，模糊匹配会把不同门/不同馆判成同一地点。
    if _has_bracket_segment(recorded) or _has_bracket_segment(expected):
        return bool(set(left_variants) & set(right_variants))
    for left in left_variants:
        for right in right_variants:
            if left == right:
                return True
            short, long = (left, right) if len(left) <= len(right) else (right, left)
            if len(short) >= 2 and long.endswith(short):
                if not _extra_is_branch(long, short):
                    return True
                continue
            if len(short) >= 3 and short in long:
                if not _extra_is_branch(long, short):
                    return True
                continue
    left_text, right_text = left_variants[0], right_variants[0]
    common = _longest_common_substring(left_text, right_text)
    shorter = min(len(left_text), len(right_text))
    if len(common) >= 3 and len(common) * 2 >= shorter:
        longer = left_text if len(left_text) >= len(right_text) else right_text
        return not _extra_is_branch(longer, common)
    return False




# 私有别名：工作稿与既有测试沿用同一实现。
_same_route_place = same_route_place



def _admin_route_parts(value):
    text = str(value or "").strip()
    if text.startswith("陕西省"):
        text = text[3:]
    if "市" not in text:
        return text, ""
    city, rest = text.split("市", 1)
    return city + "市", rest.strip()


def same_route_endpoint(recorded, expected) -> bool:
    """路线端点判定：语义同一地点，且不能把同市不同区/县当成同一点。

    ``same_route_place`` 的模糊匹配适合 POI 别名，但“宝鸡市陈仓区”和
    “宝鸡市陇县”会因共享“宝鸡市”被判为同地，导致反向路线进入已验证里程。
    这里在同一判定的基础上，对同市不同下级行政区做显式拒绝。
    """
    if not same_route_place(recorded, expected):
        return False
    left_city, left_rest = _admin_route_parts(recorded)
    right_city, right_rest = _admin_route_parts(expected)
    if left_city == right_city and left_rest and right_rest:
        if left_rest != right_rest and left_rest not in right_rest and right_rest not in left_rest:
            return False
    return True
