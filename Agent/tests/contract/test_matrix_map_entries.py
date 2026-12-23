# -*- coding: utf-8 -*-
"""8.0.1 业务矩阵口径回归（锁 248 = §1–§10 的 21 组）。

背景：生成器曾只认 17 个前缀，漏掉 UI/FLOW/LIVE/REG（49 条），且把 §11 之后
历史执行记录里复用的 ``STAGE-01..04`` 当成规格条目，得出 ``entries=203``
的残缺口径。本测试锁住正确口径，防止再次跑偏：

- 条目数 = 248（与方案所称的 248 业务矩阵一致）；
- 21 个分组全部出现，且各组条目数与源文档一致；
- 编号唯一；三态之和 = 总数；
- 生成物与源文档同步（``--check`` 同源逻辑）。
"""

from __future__ import annotations

from collections import Counter

import pytest

from Agent.tests.acceptance import build_matrix_map as bmm

pytestmark = pytest.mark.skipif(
    not bmm.MATRIX_DOC.exists(),
    reason="历史测试矩阵源文档不随公开仓库提供（见 Agent/tests/acceptance/README.md）",
)

#: 源文档 §1–§10 各分组条目数（核对基准，）。
EXPECTED_GROUPS = {
    "QUALITY": 8, "ARCH": 16, "CORE": 12, "TOOL": 29, "SEARCH": 12,
    "FETCH": 8, "EVID": 8, "ERR": 8, "CONS": 16, "REPORT": 10, "BUD": 10,
    "STAGE": 8, "OUT": 8, "OBS": 8, "SAVE": 18, "EDIT": 8, "API": 12,
    "UI": 20, "FLOW": 12, "LIVE": 10, "REG": 7,
}


def test_matrix_entries_match_spec_sections():
    entries, stats = bmm.build_map_with_stats()
    assert len(entries) == 248
    counts = Counter(entry.entry_id.split("-")[0] for entry in entries)
    assert dict(counts) == EXPECTED_GROUPS
    # 历史区（§11 之后）里复用的规格编号被排除，而不是静默并表。
    assert stats["history_rows_excluded"] == 4


def test_matrix_ids_unique_and_status_partitioned():
    entries = bmm.build_map()
    ids = [entry.entry_id for entry in entries]
    assert len(ids) == len(set(ids))
    statuses = Counter(entry.status for entry in entries)
    assert set(statuses) <= {"covered", "gap", "needs_review", "no_scenario"}
    assert sum(statuses.values()) == 248
    # covered/gap 必须有可核对依据：covered 指向存在的文件，gap 指向不存在/未解析。
    for entry in entries:
        if entry.status == "covered":
            assert entry.test_files, entry.entry_id
            assert all((bmm.REPO_ROOT / item).exists() for item in entry.test_files)
        if entry.status == "gap":
            # gap 有两种来源：源列解析不出文件，或引用的测试文件至少缺一个
            # （例如 TOOL-07 引用的 test_location_disambiguation.py 已随退役模块删除）。
            assert (not entry.test_files
                    or any(not (bmm.REPO_ROOT / item).exists()
                           for item in entry.test_files)), entry.entry_id


def test_generated_files_are_in_sync_with_source():
    entries, stats = bmm.build_map_with_stats()
    assert bmm.OUT_YAML.read_text(encoding="utf-8") == bmm.render_yaml(entries)
    assert bmm.OUT_GAPS.read_text(encoding="utf-8") == bmm.render_gaps(entries, stats)
