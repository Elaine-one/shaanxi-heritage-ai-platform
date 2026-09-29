# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 基础设施层（B07-C2 起建立）。

生产持久化 backend 与组合根落点。依赖方向：
``infrastructure → core.contracts + threads + domain``，单向；
本包不得 import 旧业务模块（``Agent.agent``/``Agent.api``/``Agent.memory``/
``Agent.services``/``backend`` 等），不使用 Django ORM。
"""
