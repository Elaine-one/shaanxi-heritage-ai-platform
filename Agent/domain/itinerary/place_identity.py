# -*- coding: utf-8 -*-
"""地点同一性判定（领域纯函数；工作稿校验与报告校验共用一个实现）。

同一对地点名若在两处采用不同判定（语义匹配 vs 逐字相等），会出现
"编辑能通过的合法工作稿，报告无法生成"。本模块把判定下沉到领域层，
两边复用，避免规则漂移。

判定不是单一字符串等价，而是先解析出**行政区锚点**（省/市/区县）与
**自然地名核心**，再给出四态关系：

- ``same``：同一地点（``西安``/``西安市``/``陕西省西安市``；行政区前缀
  加在自然名前而核心一致，如 ``陕西省西安市碑林区城墙`` 与 ``西安城墙``）；
- ``contains``：一方是另一方的上级范围（``西安`` ⊃ ``陕西省西安市雁塔区``、
  ``宝鸡市`` ⊃ ``宝鸡青铜器博物院``）；
- ``different``：行政区同级冲突（``北京市朝阳区`` ≠ ``长春市朝阳区``）
  或分支限定词不同（``大雁塔南广场`` ≠ ``大雁塔北广场``、``陕西历史博物馆``
  ≠ ``陕西历史博物馆(秦汉馆)``）；
- ``unknown``：证据不足以判断（不猜，不合并）。

消费方按自己的业务语义取用：身份登记要求 ``same``；路线端点兼容接受
``same``/``contains``（更粗粒度的测量可用于更具体的一端）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "ParsedPlace",
    "normalize_coordinate_text",
    "parse_coordinate_pair",
    "parse_place_name",
    "place_relation",
    "same_place_identity",
    "same_route_place",
    "same_route_endpoint",
]

_ADMIN_MARKERS = "省市县区镇乡旗盟"

#: 地级/县级单位后缀（按最长匹配优先判定）。
_PROVINCE_SUFFIXES = ("自治区", "省")
_CITY_SUFFIXES = ("自治州", "地区", "盟", "市")
_DISTRICT_SUFFIXES = ("区", "县", "旗", "镇", "乡")

#: 直辖市：``市`` 既是省级也是市级。
_MUNICIPALITIES = frozenset({"北京市", "上海市", "天津市", "重庆市"})


@dataclass(frozen=True)
class ParsedPlace:
    """一个地点名的结构化事实（全部来自名称本身，不做外部推断）。"""

    province: str = ""
    city: str = ""
    district: str = ""
    core: str = ""

    @property
    def anchor(self) -> str:
        """最具体的行政区锚点级别：``province``/``city``/``district``/``""``。"""
        if self.district:
            return "district"
        if self.city:
            return "city"
        if self.province:
            return "province"
        return ""


#: 区县层后缀里的“通名”例外：以这些词结尾的 token 是 POI 名（景区/街区/
#: 园区/小区/广场），不是行政区（``钟楼景区`` 不因结尾「区」变成区县）。
_POI_LIKE_SUFFIXES = ("景区", "街区", "园区", "小区", "市区", "城区", "场区",
                     "开发区", "广场", "公园", "市场")


def parse_place_name(value) -> ParsedPlace:
    """地点名 → 行政区锚点 + 自然地名核心。

    provider 会把行政层级拼在自然地名前（``陕西省西安市碑林区城墙``），
    也可能只给下级单位（``陇县``、``韩城市`` 这类县级市出现在市之后）。
    解析只认名称里真实出现的行政后缀；括号内容（``(秦汉馆)``/``（市区）``）
    是分支/修饰限定，整体归入核心，不参与行政区解析。
    """
    text = "".join(str(value or "").split())
    if not text:
        return ParsedPlace()
    brackets = _BRACKET_SEGMENT.findall(text)
    stripped = _BRACKET_SEGMENT.sub("", text)
    tokens = [token for token in re.findall(
        rf"[^{_ADMIN_MARKERS}]+[{_ADMIN_MARKERS}]?", stripped) if token]
    province = city = district = ""
    core_parts: list[str] = []
    for token in tokens:
        if core_parts:
            core_parts.append(token)
            continue
        if token.endswith(_PROVINCE_SUFFIXES) and not province:
            province = token
        elif token.endswith(_CITY_SUFFIXES) and not city:
            city = token
            if token in _MUNICIPALITIES:
                province = token
        elif token.endswith("市") and city:
            # 市之后的第二个「市」是县级市（韩城市、华阴市），归入区县层。
            if not district:
                district = token
        elif (token.endswith(_DISTRICT_SUFFIXES) and not district
              and not token.endswith(_POI_LIKE_SUFFIXES)):
            # 无城市前缀时只有短 token 才按区县处理（「朝阳区」是区县，
            # 「西安站东区」是站点区域）；有城市前缀时接受区县全名。
            if city or province or len(token) <= 4:
                district = token
            else:
                core_parts.append(token)
        else:
            core_parts.append(token)
    return ParsedPlace(province=province, city=city, district=district,
                       core="".join(core_parts) + "".join(brackets))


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


#: 方位/分支标记：多出来的部分含这些字符时，说明是**同园区的不同点**
#: （大雁塔南广场/北广场、陕历博/陕历博秦汉馆、城墙朝阳门/永宁门）。
_PLACE_DISTINGUISHERS = frozenset("南北东西中门馆站校支分期")

#: 分支名词尾缀（``秦汉馆``/``游客中心``/``东门``）：多出来的尾段以这些字
#: 结尾时按分支处理。不含「区」——``易俗社文化街区`` 的「区」是街区不是分支。
_BRANCH_SUFFIXES = "馆站门校院"

_BRACKET_SEGMENT = re.compile(r"[（(].+?[)）]")


def _bracket_content(text: str) -> str | None:
    match = _BRACKET_SEGMENT.search(text)
    return match.group(0)[1:-1] if match else None


def _extra_is_branch(long_name: str, common: str) -> bool:
    """模糊命中后，多出来的部分是否指向**同园区的另一个点**。

    只看两处（不能扫描全部多余字符：「西安城墙」的多余字是「西安」，其中
    「西」是方位词但显然不是分支）：
    1. 括号分支——``陕西历史博物馆(秦汉馆)`` 是分支，``宝鸡民俗博物馆（市区）``
       只是行政区修饰（括号内无自然名核心）；
    2. 紧邻公共核心的一字——``大雁塔|北|广场``、``大雁塔|南|广场``；
    3. 多出来的尾段以分支名词结尾——``秦汉馆``、``游客中心``。
    """
    if not common:
        return False
    before, separator, after = long_name.partition(common)
    if not separator:
        return False
    content = _bracket_content(before + after)
    if content is not None:
        parsed = parse_place_name(content)
        if not parsed.core:
            return False  # 括号内只是行政/方位修饰，不是分支
        return any(char in _PLACE_DISTINGUISHERS for char in parsed.core)
    if after and after[0] in _PLACE_DISTINGUISHERS:
        return True
    if before and before[-1] in _PLACE_DISTINGUISHERS:
        return True
    if after and after[-1] in _BRANCH_SUFFIXES:
        return True
    return False


def _core_relation(left: str, right: str) -> str:
    """两个自然名核心的关系（same/different/unknown；不含 contains）。"""
    if left == right:
        return "same"
    left_bracket, right_bracket = _bracket_content(left), _bracket_content(right)
    if left_bracket is not None and right_bracket is not None:
        if left_bracket != right_bracket:
            return "different"  # 括号就是分支限定词，内容不同即不同点
        plain = _core_relation(_BRACKET_SEGMENT.sub("", left).strip(),
                               _BRACKET_SEGMENT.sub("", right).strip())
        return plain
    if left_bracket is not None or right_bracket is not None:
        plain_left = _BRACKET_SEGMENT.sub("", left).strip()
        plain_right = _BRACKET_SEGMENT.sub("", right).strip()
        content = left_bracket if left_bracket is not None else right_bracket
        other_plain = plain_right if left_bracket is not None else plain_left
        parsed = parse_place_name(content)
        # 括号就是另一个名字（「人民街一带（社火博物馆）」/「社火博物馆」）：
        # 这是同一地点的别名，不是分支。
        if parsed.core and other_plain and _core_relation(parsed.core, other_plain) == "same":
            return "same"
        base = (_core_relation(plain_left, plain_right)
                if plain_left and plain_right else "same")
        if base != "same":
            return base
        if parsed.core and any(char in _PLACE_DISTINGUISHERS for char in parsed.core):
            return "different"
        return "same"
    short, long_name = (left, right) if len(left) <= len(right) else (right, left)
    if len(short) >= 2 and short in long_name:
        return "different" if _extra_is_branch(long_name, short) else "same"
    common = _longest_common_substring(left, right)
    if len(common) >= 3 and len(common) * 2 >= len(short):
        longer = left if len(left) >= len(right) else right
        return "different" if _extra_is_branch(longer, common) else "same"
    return "unknown"


def _covered_by(core: str, region: ParsedPlace) -> bool:
    """一个核心名是否落在纯行政区的一侧（城市简称/POI 前缀/区县名）。"""
    for name in (region.district, region.city, region.province):
        if not name:
            continue
        base = name[:-1] if name[-1:] in "市区县" else name
        if not base:
            continue
        if core == name or core == base or core.startswith(base) or base.startswith(core):
            return True
    return False


def _admin_chain(parsed: ParsedPlace) -> list[str]:
    """行政单元从大到小（直辖市不重复；县级市在市级之后仍保留）。"""
    chain: list[str] = []
    for unit in (parsed.province, parsed.city, parsed.district):
        if unit and (not chain or chain[-1] != unit):
            chain.append(unit)
    return chain


def _admin_level(unit: str) -> str:
    if unit.endswith(("自治区", "省")):
        return "province"
    if unit.endswith(("自治州", "地区", "盟", "市")):
        return "city"
    return "district"


def _chain_relation_one(left: list[str], right: list[str]) -> str:
    last = left[-1]
    if last in right:
        index = right.index(last)
        # 最深单元相同：其上的祖先不得互相矛盾（同名区县跨城市）。从最深
        # 祖先向前对齐：一侧没写省前缀时不能把「西安市」对上「陕西省」。
        for ancestor_left, ancestor_right in zip(
                reversed(left[:-1]), reversed(right[:index])):
            if ancestor_left != ancestor_right:
                return "different"
        return "contains" if index < len(right) - 1 else "same"
    for unit_left, unit_right in zip(left, right):
        if unit_left == unit_right:
            continue
        return ("different" if _admin_level(unit_left) == _admin_level(unit_right)
                else "unknown")
    return "contains"  # 一条链是另一条的前缀


def _chain_relation(left: list[str], right: list[str]) -> str | None:
    """两条行政链的关系；任一侧为空时返回 None（由核心名路径决定）。"""
    if not left or not right:
        return None
    results = {_chain_relation_one(left, right), _chain_relation_one(right, left)}
    for relation in ("different", "same", "contains"):
        if relation in results:
            return relation
    return "unknown"


_COORD_PAIR = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*[,，]\s*(-?\d{1,2}(?:\.\d+)?)\s*$")


def parse_coordinate_pair(longitude, latitude) -> tuple[float, float] | None:
    """解析外部记录的经纬度。布尔值不能当作 0 或 1 度。"""
    if isinstance(longitude, bool) or isinstance(latitude, bool):
        return None
    try:
        lon, lat = float(longitude), float(latitude)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    return lon, lat


def normalize_coordinate_text(value) -> str | None:
    """坐标文本「经度,纬度」→ 六位小数的规范形式；非坐标返回 None。

    provider 不同接口可能给出不同小数位（``108.94`` 与 ``108.940000``），
    同一物理点的字符串并不稳定；规范化后比较才不会被精度差异拆散。
    """
    if not isinstance(value, str):
        return None
    match = _COORD_PAIR.match(value)
    if not match:
        return None
    return f"{float(match.group(1)):.6f},{float(match.group(2)):.6f}"


def place_relation(left, right) -> str:
    """两个地点名的关系：``same``/``contains``/``different``/``unknown``。

    ``contains`` 只表达"一方是另一方的上级范围"，不区分方向；需要方向的
    调用方再看两侧解析出的 ``anchor``。
    """

    left_coord = normalize_coordinate_text(left)
    right_coord = normalize_coordinate_text(right)
    if left_coord is not None or right_coord is not None:
        if left_coord is not None and right_coord is not None:
            return "same" if left_coord == right_coord else "different"
        return "unknown"
    first, second = parse_place_name(left), parse_place_name(right)
    if not (first.province or first.city or first.district or first.core) and not (
            second.province or second.city or second.district or second.core):
        return "unknown"
    chain = _chain_relation(_admin_chain(first), _admin_chain(second))
    if chain == "different":
        return "different"  # 行政身份冲突优先于名称巧合
    if first.core and second.core:
        core = _core_relation(first.core, second.core)
        if core == "different":
            return "different"
        if chain == "unknown":
            # 两侧都写了行政区但互不兼容（如「陇县社火广场」与
            # 「湖南省长沙市宁乡市社火广场」）：名称核心相同也不能判同点。
            return "unknown"
        return "same" if core == "same" else (chain or "unknown")
    if not first.core and not second.core:
        return chain or "unknown"
    empty, filled = (first, second) if not first.core else (second, first)
    if _covered_by(filled.core, empty):
        # 核心名正好是对方最具体锚点本身（西安/西安市）→ 同一地点；
        # 只是祖先锚点（西安/雁塔区、宝鸡市/宝鸡青铜器博物院）→ 上下级范围。
        deepest = empty.district or empty.city or empty.province
        base = deepest[:-1] if deepest[-1:] in "市区县" else deepest
        if filled.core in (deepest, base):
            return "same"
        return "contains"
    return "unknown"


def same_place_identity(left, right) -> bool:
    """同一地点身份（同一 place_id 登记名的一致性判据；不看包含关系）。"""
    return place_relation(left, right) == "same"


def same_landing_point(left, right) -> bool:
    """位置链落点判定：同一地点，或一个**具体点**落在城市/区县范围内。

    「西安」→「西安北站」是同一城市内的细化，允许；「宝鸡市」→
    「宝鸡市凤翔区」是行政区之间的包含（不是同一个落点），仍拒绝；
    分支（南/北广场、馆区）与同名异地区县由 :func:`place_relation` 拒绝。
    """
    relation = place_relation(left, right)
    if relation == "same":
        return True
    if relation != "contains":
        return False

    first, second = parse_place_name(left), parse_place_name(right)
    empty, filled = (first, second) if not first.core else (second, first)
    return bool(filled.core) and empty.anchor in {"city", "district"}


def same_route_place(recorded, expected) -> bool:
    """路线记录与活动的同一地点判定（``same`` 或 ``contains``）。

    历史语义：provider 常带省/市/区前缀、同一地点有多种叫法
    （``西安易俗社`` / ``易俗社文化街区``）。逐字比较会把它们判成不同地点，
    合法工作稿无法落库。
    """
    return place_relation(recorded, expected) in {"same", "contains"}


def same_route_endpoint(recorded, expected) -> bool:
    """路线端点兼容判定：同一地点或上下级范围，但不得跨城市/跨区县/跨分支。

    比 :func:`same_route_place` 多一条粒度约束：``contains`` 只在**更具体的
    一侧**至少是城市级时接受（``西安`` ⊃ ``雁塔区``、``宝鸡市`` ⊃ POI），
    省级范围太粗，不能把「陕西省」的测量安到「西安市」一段上。
    同级行政区冲突与分支限定词由 :func:`place_relation` 直接拒绝。
    """
    relation = place_relation(recorded, expected)
    if relation == "same":
        if normalize_coordinate_text(recorded) is not None:
            return True
        # 测量比位置链更严格。同区或仅分店括号中包含的街区不代表同一个上车点。
        first, second = parse_place_name(recorded), parse_place_name(expected)
        if first.core and second.core:
            left = _BRACKET_SEGMENT.sub("", first.core).strip()
            right = _BRACKET_SEGMENT.sub("", second.core).strip()
            # 有数字限定的门牌或场馆编号不能按公共路名或主体名近似匹配。
            if any(c.isdecimal() for c in first.core + second.core):
                return first.core == second.core
            return _core_relation(left, right) == "same"
        return True
    if relation != "contains":
        return False
    first, second = parse_place_name(recorded), parse_place_name(expected)
    # 较空的一侧是"范围"，较满的一侧是"具体点"；范围是省级则过粗，不能把
    # 「陕西省」的测量安到「西安市」一段上（即使两侧都只有行政区名）。
    empty, _filled = (first, second) if not first.core else (second, first)
    return empty.anchor in {"city", "district"}
