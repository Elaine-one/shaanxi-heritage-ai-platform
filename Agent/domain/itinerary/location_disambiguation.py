# -*- coding: utf-8 -*-
"""地点歧义消解——确定性打分，零模型参与。

**为什么需要**：地点解析 provider 在返回多于一个候选时一律判
``pending_confirmation``，把决定权推回用户。但很多「歧义」其实有结构性的
唯一解——最典型的是「西安」：高德的候选里既有陕西省西安市，也有**黑龙江
省牡丹江市西安区**与**吉林省辽源市西安区**（同名市辖区）。把这种情况
一律判为「无法确定」，会让用户拿到空行程且**没有任何补救入口**。

判定只看**候选自身的结构**，不猜、不编：

1. **行政区层级**（主信号，零外部依赖）：候选的 ``name`` 与
   ``admin_region`` 相等 ⇒ 该结果是**市/省级**（``admin_region`` 由
   province+city 拼接，name 多出来的部分就是下级区县）；不等 ⇒ 是**区县
   级**结果。同名的市辖区与地级市因此可区分。
2. **行程省份一致**（辅信号）：候选 ``admin_region`` 以行程所在省份开头者
   得分更高。省份取自用户已选非遗项目的主要省份；无已选项目时取平台领域
   默认（本平台全部项目与行程都在陕西）。

打分后**只有唯一最高分且得分大于 0** 才自动选定；并列或全零一律不定，
交给上游的模型仲裁或用户选择——**绝不任选**。

判定依据以中文说明返回，供候选假设如实承载（用户可复核、可推翻）。
"""

from __future__ import annotations

from typing import Mapping, Protocol, Sequence, runtime_checkable

from Agent.domain.itinerary.travel_planning import LocationRef

__all__ = [
    "AmbiguityDecision",
    "LocationAmbiguityArbiter",
    "PLATFORM_DEFAULT_PROVINCE",
    "city_of",
    "disambiguate_candidates",
    "is_province_name",
    "province_of",
]


@runtime_checkable
class LocationAmbiguityArbiter(Protocol):
    """地点歧义仲裁协议（确定性打分定不了时的兜底）。

    实现方属 ``infrastructure``（可调用模型）。契约：

    - 只能从**给定候选**中选，不得返回候选之外的地点——候选坐标是 provider
      返回的事实，仲裁只决定「选哪一个」；
    - 返回候选下标，或 ``None`` 表示无法判定（调用方据此如实呈现歧义）；
    - 失败/超时一律返回 ``None``，不得抛出（仲裁是增强步骤，不阻塞生成）。
    """

    async def choose_candidate(
        self, candidates: Sequence[LocationRef], *,
        context: Mapping[str, str],
    ) -> int | None:
        """在候选下标中选一个；无法判定返回 ``None``。"""
        ...  # pragma: no cover

#: 平台领域默认省份（无已选项目时的兜底辅信号；本平台内容全在陕西）。
PLATFORM_DEFAULT_PROVINCE = "陕西省"


class AmbiguityDecision:
    """一次消歧判定的结果（选定地点 + 可复核的中文依据）。"""

    __slots__ = ("location", "reason")

    def __init__(self, location: LocationRef | None, reason: str) -> None:
        self.location = location
        self.reason = reason

    @property
    def resolved(self) -> bool:
        return self.location is not None


def _is_city_level(candidate: LocationRef) -> bool:
    """候选是否为市/省级结果（name 与 admin_region 相等，无下级区县）。

    ``admin_region`` 由 province+city+district 拼接，区县级的 name 也会与它
    相等（``黑龙江省牡丹江市西安区``）；末级是区县/乡镇时不算城市级。
    """
    region = (candidate.admin_region or "").strip()
    name = (candidate.name or "").strip()
    if not region or name != region:
        return False
    return not region.endswith(("区", "县", "旗", "镇", "乡"))


def province_of(admin_region: str) -> str:
    """行政区划串 → 省级前缀（``陕西省西安市`` → ``陕西省``）。"""
    region = (admin_region or "").strip()
    for marker in ("省", "自治区", "市"):
        index = region.find(marker)
        if index == 0:
            continue
        if index > 0:
            if marker == "市" and region[:index].endswith("省"):
                continue  # 直辖市的第一个「市」在省名之后，跳过
            return region[: index + len(marker)]
    return region


_MUNICIPALITIES = frozenset({"北京市", "上海市", "天津市", "重庆市"})

#: 地级行政区后缀（含自治州/盟/地区）。只用于解析 provider 的结构化
#: ``admin_region``，不用于猜测自由文本地点名。
_CITY_SUFFIXES = ("市", "自治州", "州", "盟", "地区")


def city_of(admin_region: str) -> str | None:
    """provider 行政区划串 → 地级市名（不含省级前缀）。

    ``陕西省宝鸡市凤翔区`` → ``宝鸡市``；``宝鸡市`` → ``宝鸡市``；
    ``北京市朝阳区`` → ``北京市``。省级串或不含地级单元时返回 ``None``，
    调用方必须把该地点视为**归属未知**，不得按名称猜成同城/跨城。
    跨省同名城市由 :func:`province_of` 另行提供省级前缀区分。
    """
    region = (admin_region or "").strip()
    if not region:
        return None
    province = province_of(region)
    rest = region[len(province):] if province and region.startswith(province) else region
    if not rest:
        if province in _MUNICIPALITIES or province.endswith(_CITY_SUFFIXES):
            return province
        return None
    # 自治区/省之后的地级单元：取第一个地级后缀（避免把「自治州」拆成「州」）。
    for suffix in _CITY_SUFFIXES:
        index = rest.find(suffix)
        if index > 0:
            return rest[: index + len(suffix)]
    if province.endswith(_CITY_SUFFIXES):
        # 裸「宝鸡市凤翔区」：province_of 返回的其实是地级市本身。
        return province
    if province in _MUNICIPALITIES:
        return province
    return None


def is_province_name(name: str) -> bool:
    """串是否为**省级名**（省/自治区结尾，或直辖市名）。

    :func:`province_of` 对裸市名（如数据里的 ``宝鸡市``）与直辖市同形、
    返回整串，无法区分——本谓词供消费方过滤：只有真正的省级名才可
    作为省份提示（否则裸市名会被当成「省份」传给 provider 的城市
    参数，反而把查询收窄到错误城市）。
    """
    province = (name or "").strip()
    if not province:
        return False
    return province.endswith(("省", "自治区")) or province in _MUNICIPALITIES


def disambiguate_candidates(
    candidates: Sequence[LocationRef], *,
    province_hint: str = "",
) -> AmbiguityDecision:
    """按结构信号消解地点歧义（唯一最高分才选定；否则不定）。

    ``province_hint`` 为空时退化为平台默认省份。
    """
    items = [c for c in candidates if isinstance(c, LocationRef)]
    if len(items) <= 1:
        return AmbiguityDecision(None, "")
    hint = (province_hint or "").strip() or PLATFORM_DEFAULT_PROVINCE

    scored: list[tuple[int, int, LocationRef]] = []
    for index, candidate in enumerate(items):
        score = 0
        if _is_city_level(candidate):
            score += 2
        if province_of(candidate.admin_region) == hint:
            score += 1
        scored.append((score, -index, candidate))

    best = max(score for score, _, _ in scored)
    if best <= 0:
        return AmbiguityDecision(None, "")
    winners = [item for item in scored if item[0] == best]
    if len(winners) != 1:
        # 并列：不任选（交由模型仲裁或用户选择）。
        return AmbiguityDecision(None, "")
    _, _, chosen = winners[0]

    reasons: list[str] = []
    if _is_city_level(chosen):
        reasons.append("其余候选均为同名下级区县，仅此项为地级市级别")
    if province_of(chosen.admin_region) == hint:
        reasons.append(f"与行程所在省份（{hint}）一致")
    if not reasons:  # pragma: no cover — best>0 必有其一
        reasons.append("候选唯一可判定项")
    return AmbiguityDecision(
        chosen, "；".join(reasons),
    )
