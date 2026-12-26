# -*- coding: utf-8 -*-
"""8.0.1 业务矩阵口径回归（锁 248 = §1–§10 的 21 组）。

背景：生成器曾只认 17 个前缀，漏掉 UI/FLOW/LIVE/REG（49 条），且把 §11 之后
历史执行记录里复用的 ``STAGE-01..04`` 当成规格条目，得出 ``entries=203``
的残缺口径。本测试锁住正确口径，防止再次跑偏：

- 条目数 = 248（与方案所称的 248 业务矩阵一致）；
- 21 个分组全部出现，且各组条目数与源文档一致；
- 编号唯一；三态之和 = 总数；
- 生成物与源文档同步（``--check`` 同源逻辑）。

源文档不随公开仓库提供（见 Agent/tests/acceptance/README.md），检查分两层：

- **无条件层**（公开 CI 必跑）：跟踪生成物 ``matrix_map.yaml`` /
  ``MATRIX_GAPS.md`` 必须与摘要夹具 ``matrix_map_digest.json``（纯元数据
  与 sha256，由 ``python -m Agent.tests.acceptance.matrix_digest`` 在本地
  有源文档时生成）同源；
- **本地深层**（源文档在场才跑）：文档 ↔ 生成物逐条比对。
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest
import yaml

from Agent.tests.acceptance import build_matrix_map as bmm

#: 源文档 §1–§10 各分组条目数（核对基准，）。
EXPECTED_GROUPS = {
    "QUALITY": 8, "ARCH": 16, "CORE": 12, "TOOL": 29, "SEARCH": 12,
    "FETCH": 8, "EVID": 8, "ERR": 8, "CONS": 16, "REPORT": 10, "BUD": 10,
    "STAGE": 8, "OUT": 8, "OBS": 8, "SAVE": 18, "EDIT": 8, "API": 12,
    "UI": 20, "FLOW": 12, "LIVE": 10, "REG": 7,
}

#: 公开摘要夹具（随仓库跟踪；只含计数元数据与 sha256，不含文档内容）。
DIGEST = json.loads(
    Path(__file__).with_name("matrix_map_digest.json").read_text(
        encoding="utf-8"))

#: 本地深层：仅当源文档在本机存在时执行，不阻塞公开 CI。
_requires_matrix_doc = pytest.mark.skipif(
    not bmm.MATRIX_DOC.exists(),
    reason="历史测试矩阵源文档不随公开仓库提供（见 Agent/tests/acceptance/README.md）",
)


def _sha256(path) -> str:
    # 换行归一化后取哈希（与 matrix_digest.py 一致）：Windows 工作树可能
    # 被检出为 CRLF，而 git blob 恒为 LF，两种形态必须锁定同一摘要。
    return hashlib.sha256(
        path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _generated_items() -> list[dict]:
    """解析跟踪生成物 matrix_map.yaml（不依赖源文档）。"""
    data = yaml.safe_load(bmm.OUT_YAML.read_text(encoding="utf-8"))
    return data["items"]


def test_tracked_artifacts_match_public_digest():
    """无条件层：生成物与公开摘要夹具同源（无私有文档的 CI 必跑）。"""
    items = _generated_items()
    ids = [item["id"] for item in items]
    assert bmm.OUT_YAML.exists() and bmm.OUT_GAPS.exists()
    assert len(ids) == DIGEST["entry_total"] == 248
    # 编号唯一；分组计数与既有核对基准、摘要夹具三方一致。
    assert len(ids) == len(set(ids))
    group_counts = Counter(entry_id.split("-")[0] for entry_id in ids)
    assert dict(group_counts) == DIGEST["group_counts"] == EXPECTED_GROUPS
    # 三态全部落在合法集合内，且之和 = 总数（无静默并表/丢行）。
    statuses = Counter(item["status"] for item in items)
    assert set(statuses) <= {"covered", "gap", "needs_review", "no_scenario"}
    assert statuses == DIGEST["status_counts"]
    assert sum(statuses.values()) == DIGEST["entry_total"]
    assert DIGEST["history_rows_excluded"] == 4
    # 排序编号列表与两份生成物全文哈希同源（防无私有文档时的口径漂移）。
    sorted_ids_digest = hashlib.sha256(
        "\n".join(sorted(ids)).encode("utf-8")).hexdigest()
    assert sorted_ids_digest == DIGEST["sorted_entry_ids_sha256"]
    assert _sha256(bmm.OUT_YAML) == DIGEST["out_yaml_sha256"]
    assert _sha256(bmm.OUT_GAPS) == DIGEST["out_gaps_sha256"]


@_requires_matrix_doc
def test_matrix_entries_match_spec_sections():
    entries, stats = bmm.build_map_with_stats()
    assert len(entries) == 248
    counts = Counter(entry.entry_id.split("-")[0] for entry in entries)
    assert dict(counts) == EXPECTED_GROUPS
    # 历史区（§11 之后）里复用的规格编号被排除，而不是静默并表。
    assert stats["history_rows_excluded"] == 4


@_requires_matrix_doc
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
            # （例如 TOOL-07 引用的 test_location_disambiguation.py 随对应模块一并移除）。
            assert (not entry.test_files
                    or any(not (bmm.REPO_ROOT / item).exists()
                           for item in entry.test_files)), entry.entry_id


@_requires_matrix_doc
def test_generated_files_are_in_sync_with_source():
    entries, stats = bmm.build_map_with_stats()
    assert bmm.OUT_YAML.read_text(encoding="utf-8") == bmm.render_yaml(entries)
    assert bmm.OUT_GAPS.read_text(encoding="utf-8") == bmm.render_gaps(entries, stats)
