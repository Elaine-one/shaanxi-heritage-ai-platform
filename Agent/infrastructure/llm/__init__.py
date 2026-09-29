# -*- coding: utf-8 -*-
"""模型辅助能力适配器（B07-C21；``infrastructure`` 层）。

供**管线内不涉及工具调用**的辅助步骤使用：出发地歧义仲裁、行程叙述撰写。
与 Harness 的 ReAct 循环分离——这些步骤不产生工具副作用，也不应占用 Run
生命周期。import 本包零副作用：不创建 client、不读 env、不发起请求。
"""

from Agent.infrastructure.llm.itinerary_narrator import ModelItineraryNarrator
from Agent.infrastructure.llm.text_completer import (
    ModelStreamTextCompleter,
    ModelTextCompleter,
)

__all__ = ["ModelItineraryNarrator", "ModelStreamTextCompleter",
           "ModelTextCompleter"]
