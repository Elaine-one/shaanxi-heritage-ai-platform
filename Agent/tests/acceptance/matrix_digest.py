# -*- coding: utf-8 -*-
"""生成 248 业务矩阵的公开摘要校验夹具（仅纯元数据与哈希）。

源文档《攻略交付与工具可靠性-测试矩阵.md》不随公开仓库提供（见
``Agent/tests/acceptance/README.md``），contract 层的矩阵口径检查因此
需要一份可入库的摘要：本脚本在**本地存在源文档**时运行::

    python -m Agent.tests.acceptance.matrix_digest

产出 ``Agent/tests/contract/matrix_map_digest.json``，内容只有：

- 条目总数、分组计数、三态分布、历史记录排除数等**纯计数元数据**；
- 排序后编号列表的 sha256（编号清单本身已在公开生成物
  ``matrix_map.yaml`` 中，摘要不重复保存原文）；
- 两份跟踪生成物（``matrix_map.yaml`` / ``MATRIX_GAPS.md``）的全文 sha256。

不含文档正文内容。``test_matrix_map_entries.py`` 的无条件层据此在
CI/干净 clone 上锁定生成物与源文档同源；生成物或口径变化时，先运行
``python -m Agent.tests.acceptance.build_matrix_map`` 重新生成，再运行
本脚本刷新摘要。
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

from . import build_matrix_map as bmm

DIGEST_PATH = (bmm.REPO_ROOT / "Agent" / "tests" / "contract"
               / "matrix_map_digest.json")


def _sha256(path: Path) -> str:
    # 换行归一化后取哈希：Windows 工作树可能被检出为 CRLF，而 git blob
    # 恒为 LF；按归一化字节计算才能同时锁定两种检出形态。
    return hashlib.sha256(
        path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def build_digest() -> dict:
    """从本地源文档与已同步生成物计算摘要（不含任何文档正文内容）。"""
    entries, stats = bmm.build_map_with_stats()
    rendered_yaml = bmm.render_yaml(entries)
    rendered_gaps = bmm.render_gaps(entries, stats)
    # 生成物必须先与源文档同步（--check 同源逻辑），摘要锁定才有意义。
    problems = []
    for path, expected in ((bmm.OUT_YAML, rendered_yaml),
                           (bmm.OUT_GAPS, rendered_gaps)):
        if not path.exists():
            problems.append(f"缺失：{path.relative_to(bmm.REPO_ROOT)}")
        elif path.read_text(encoding="utf-8") != expected:
            problems.append(f"过期：{path.relative_to(bmm.REPO_ROOT)}")
    if problems:
        raise SystemExit(
            "生成物与源文档不同步，请先运行 "
            "python -m Agent.tests.acceptance.build_matrix_map：\n"
            + "\n".join(problems))
    ids = sorted(entry.entry_id for entry in entries)
    return {
        "schema": 1,
        "comment": "248 业务矩阵源文档摘要（仅纯元数据与 sha256，不含文档内容）；"
                   "本地存在源文档时用 python -m Agent.tests.acceptance.matrix_digest 刷新。",
        "source_doc": bmm.MATRIX_DOC.relative_to(bmm.REPO_ROOT).as_posix(),
        "entry_total": len(entries),
        "history_rows_excluded": stats["history_rows_excluded"],
        "group_counts": dict(sorted(Counter(
            entry.entry_id.split("-")[0] for entry in entries).items())),
        "status_counts": dict(sorted(Counter(
            entry.status for entry in entries).items())),
        "sorted_entry_ids_sha256":
            hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest(),
        "out_yaml_sha256": _sha256(bmm.OUT_YAML),
        "out_gaps_sha256": _sha256(bmm.OUT_GAPS),
    }


def main(argv: list[str] | None = None) -> int:
    if not bmm.MATRIX_DOC.exists():
        print("本地不存在矩阵源文档，无法生成摘要（摘要须从源文档计算）。",
              file=sys.stderr)
        return 1
    digest = build_digest()
    DIGEST_PATH.write_text(
        json.dumps(digest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"写出 {DIGEST_PATH.relative_to(bmm.REPO_ROOT)}")
    print(f"entry_total={digest['entry_total']} "
          f"groups={len(digest['group_counts'])} "
          f"status_counts={digest['status_counts']}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
