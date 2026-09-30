# -*- coding: utf-8 -*-
"""地点歧义仲裁 adapter（B07-C21）——模型兜底，严格限定在给定候选内。

**分工**：确定性结构打分（:mod:`Agent.domain.location_disambiguation`）先跑；
它定不了时才轮到本层。模型只做一件事——**在给定候选下标里挑一个**，不产出
任何新地点、不改写名称/坐标（候选是 provider 返回的事实，仲裁只决定选谁）。

**失败语义**：任何异常、超时、越界下标、非整数输出一律返回 ``None``——
仲裁是增强步骤，拿不准就如实呈现歧义，绝不猜。

边界：不读 env（补全函数由组合根注入）；不记录 prompt/响应正文（仅记
候选数这类计数），用户原文只出现在内存中的当次 prompt 里。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Callable, Mapping, Sequence

from Agent.domain.itinerary.travel_planning import LocationRef

__all__ = ["ModelLocationArbiter"]

_LOG = logging.getLogger(__name__)  # 只记失败类别，不记 prompt/响应正文

_SYSTEM = (
    "你是地点消歧助手。用户会给出一个原文本与若干同名候选地点，"
    "请从候选中选出最可能的那一个。你只能返回候选的序号，"
    "不得创造新的地点，也不得改写候选的名称或坐标。"
)

_TEMPLATE = """请从下列候选地点中选出用户最可能指代的那一个。

原文本：{raw_text}
行程所在省份提示：{province_hint}

候选（序号从 0 开始）：
{options}

只输出 JSON，格式：{{"index": <序号>, "reason": "<不超过30字的理由>"}}
如果无法判断，输出：{{"index": -1, "reason": "<理由>"}}"""

_JSON_PATTERN = re.compile(r"\{.*\}", re.DOTALL)


class ModelLocationArbiter:
    """``LocationAmbiguityArbiter`` 的模型实现（严格限定候选内选择）。"""

    def __init__(self, complete: Callable[..., object]) -> None:
        #: ``async def complete(prompt, *, system) -> str``（见
        #: :class:`Agent.infrastructure.llm.text_completer.ModelTextCompleter`）。
        self._complete = complete

    async def choose_candidate(
        self, candidates: Sequence[LocationRef], *,
        context: Mapping[str, str],
    ) -> int | None:
        items = [c for c in candidates if isinstance(c, LocationRef)]
        if len(items) < 2:
            return None
        options = "\n".join(
            "{index}. {name}（行政区：{region}；坐标：{lon},{lat}）".format(
                index=index,
                name=candidate.name,
                region=candidate.admin_region or "未知",
                lon=candidate.longitude,
                lat=candidate.latitude,
            )
            for index, candidate in enumerate(items)
        )
        prompt = _TEMPLATE.format(
            raw_text=str(context.get("raw_text", ""))[:50],
            province_hint=str(context.get("province_hint", ""))[:20] or "未知",
            options=options,
        )
        try:
            raw = await self._complete(prompt, system=_SYSTEM)
        except Exception as exc:
            _LOG.warning(
                "地点仲裁模型调用失败：%s kind=%s",
                type(exc).__name__, getattr(exc, "kind", "?"),
            )
            return None
        index = self._parse_index(raw)
        if index is None or not 0 <= index < len(items):
            _LOG.warning("地点仲裁输出不可用（非 JSON 或下标越界），如实呈现歧义")
            return None
        return index

    @staticmethod
    def _parse_index(raw: object) -> int | None:
        """从模型输出里取下标；输出不合法一律 None（不猜）。"""
        if not isinstance(raw, str):
            return None
        match = _JSON_PATTERN.search(raw)
        if match is None:
            return None
        try:
            payload = json.loads(match.group(0))
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        index = payload.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            return None
        return index
