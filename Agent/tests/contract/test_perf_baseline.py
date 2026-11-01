# -*- coding: utf-8 -*-
"""T2 §5.0 性能基准回归（当前实现基线）。

改造前（旧图内联）实现已按 §9 删除，无法同口径复测"≤1/3、≤1/2"的比值；
这里以当前实现建立基线并锁住上界，防止历史压缩/spill 口径退化：

- 基线（2026-11-01，``python -m Agent.tests.acceptance.perf_baseline``）：
  max_input_tokens=20,275 / total_input_tokens=130,526 / peak_step_delta=15,174
  （30 轮、10 轮大输出按 spill 口径折叠为预览）；
- 阈值留约 25% 余量，只拦"数量级退化"（例如结果不再外置/压缩失效）。

口径说明见 ``Agent/tests/acceptance/perf_baseline.py`` 与
``完成度对照-2026-11-01.md``。
"""

from __future__ import annotations

from Agent.tests.acceptance.perf_baseline import measure


def test_long_session_input_growth_stays_within_baseline():
    report = measure()
    assert report["turns"] == 30
    assert report["max_input_tokens"] <= 26000, report["max_input_tokens"]
    assert report["peak_step_delta"] <= 20000, report["peak_step_delta"]
    assert report["total_input_tokens"] <= 170000, report["total_input_tokens"]
