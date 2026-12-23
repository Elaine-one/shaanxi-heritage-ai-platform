# -*- coding: utf-8 -*-
"""领域检索离线评测（确定性；不落库、零持久化副作用）。

读取评测样本 JSON（``query``/``expected_ids``/``expected_status``/
``expected_missing``/``group`` 等），对注入的异步 ``retrieve`` 回调逐条执行
检索，计算：

- Recall@K 与命中率、MRR（期望项目首次出现的倒数排名）；
- no-match 准确率（``expect="none"`` 样本上检索器诚实返回空证据）；
- 跨项目误召回率（``allow_extra=False`` 样本中返回了期望之外项目）；
- 多实体覆盖率（多期望项目样本的平均 Recall@K）；
- 主体/歧义/部分命中/泛化反馈正确率（``match_status`` 与
  ``expected_status`` 一致率；partial/ambiguous/no_match 样本的
  ``feedback`` 非空率与 ``missing_subjects`` 召回率）。

输出为确定性 JSON（同一批样本 + 同一检索器 → 逐位一致；不含时间戳），
仅供离线评测与回归对比，不落库、不进入生产链路。

问题归因字段（``problem_attribution``）为粗粒度留位：``data_coverage``
指库内确实缺少期望主体却未给出缺失反馈/误返回；``retrieval`` 指命中、
排序、误召回或状态反馈失败；``graph`` 在本检索层不使用（恒 0，留位）；
``model`` 需要嵌入分数级诊断才能区分，当前统一归入 ``retrieval``，字段
保留以便后续细分。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Sequence

from Agent.knowledge.protocols import RetrievalResult

__all__ = [
    "DomainEvalCase",
    "CaseEvaluation",
    "DomainEvalReport",
    "MATCH_STATUS_VOCABULARY",
    "load_domain_eval_cases",
    "run_domain_evaluation",
    "domain_report_to_dict",
    "cases_file_sha256",
]

#: 与 protocols.RetrievalResult.match_status 一致的状态词表。
MATCH_STATUS_VOCABULARY = frozenset({"matched", "partial", "no_match", "ambiguous", "generic"})

_EXPECT_MODES = frozenset({"all", "any", "none"})


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


@dataclass(frozen=True)
class DomainEvalCase:
    """一条领域评测样本（fail-closed 校验后构建）。"""

    case_id: str
    query: str
    group: str
    expected_ids: tuple[str, ...] = ()
    expect_mode: str = "all"
    expected_status: str | None = None
    expected_missing: tuple[str, ...] = ()
    allow_extra: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if not self.query.strip():
            raise ValueError(f"评测样本 {self.case_id} 的 query 不得为空")
        if self.expect_mode not in _EXPECT_MODES:
            raise ValueError(
                f"评测样本 {self.case_id} 的 expect 必须是 {sorted(_EXPECT_MODES)}: "
                f"{self.expect_mode}"
            )
        if self.expected_status is not None and self.expected_status not in MATCH_STATUS_VOCABULARY:
            raise ValueError(
                f"评测样本 {self.case_id} 的 expected_status 非法: {self.expected_status}"
            )
        if self.expect_mode == "none" and self.expected_ids:
            raise ValueError(f"评测样本 {self.case_id} expect=none 时不得设置 expected_ids")
        if self.expect_mode == "all" and not self.expected_ids:
            raise ValueError(f"评测样本 {self.case_id} expect=all 时必须给出 expected_ids")

    @property
    def is_no_match_case(self) -> bool:
        return self.expect_mode == "none"

    @property
    def is_multi_entity(self) -> bool:
        return len(self.expected_ids) > 1

    @property
    def checks_status(self) -> bool:
        return self.expected_status is not None

    @property
    def checks_feedback(self) -> bool:
        return self.expected_status in ("partial", "ambiguous", "no_match")


@dataclass(frozen=True)
class CaseEvaluation:
    """单条样本的确定性评测结果（内嵌样本判定所需字段，报告自包含）。"""

    case_id: str
    group: str
    query: str
    expected_ids: tuple[str, ...]
    expect_mode: str
    expected_status: str | None
    expected_missing: tuple[str, ...]
    allow_extra: bool
    returned_ids: tuple[str, ...]
    #: 期望项目首次命中的名次（1 起；未命中为 0）。
    first_hit_rank: int
    recall: float
    #: 按 expect 模式判定是否命中（all=全部出现；any=至少一个；none=无证据）。
    hit: bool
    match_status: str
    status_correct: bool
    no_match_flag: bool
    false_recall_ids: tuple[str, ...]
    missing_reported: tuple[str, ...]
    missing_recall: float
    feedback: str
    attribution: str = ""


@dataclass(frozen=True)
class DomainEvalReport:
    """一次领域评测的确定性报告（仅返回值，不落库）。"""

    cases: tuple[CaseEvaluation, ...]
    params: dict = field(default_factory=dict)

    def _with_expected(self) -> list[CaseEvaluation]:
        return [c for c in self.cases if c.expected_ids]

    @property
    def recall_at_k(self) -> float:
        rows = self._with_expected()
        return _mean([c.recall for c in rows]) if rows else 0.0

    @property
    def hit_rate(self) -> float:
        rows = self._with_expected()
        if not rows:
            return 0.0
        return sum(1 for c in rows if c.hit) / len(rows)

    @property
    def mrr(self) -> float:
        rows = self._with_expected()
        if not rows:
            return 0.0
        # 未命中样本按 0 计入分母，避免只在命中样本上平均导致 MRR 高估。
        return _mean([(1.0 / c.first_hit_rank) if c.first_hit_rank > 0 else 0.0
                      for c in rows])

    @property
    def no_match_accuracy(self) -> float:
        rows = [c for c in self.cases if c.expect_mode == "none"]
        if not rows:
            return 0.0
        return sum(1 for c in rows if c.hit) / len(rows)

    @property
    def false_recall_rate(self) -> float:
        rows = [c for c in self._with_expected() if not c.allow_extra]
        if not rows:
            return 0.0
        return sum(1 for c in rows if c.false_recall_ids) / len(rows)

    @property
    def multi_entity_coverage(self) -> float:
        rows = [c for c in self.cases if len(c.expected_ids) > 1]
        return _mean([c.recall for c in rows]) if rows else 0.0

    @property
    def status_accuracy(self) -> float:
        rows = [c for c in self.cases if c.expected_status is not None]
        if not rows:
            return 0.0
        return sum(1 for c in rows if c.status_correct) / len(rows)

    @property
    def feedback_rate(self) -> float:
        rows = [c for c in self.cases
                if c.expected_status in ("partial", "ambiguous", "no_match")]
        if not rows:
            return 0.0
        return sum(1 for c in rows if c.feedback) / len(rows)

    @property
    def missing_subject_recall(self) -> float:
        rows = [c for c in self.cases if c.expected_missing]
        return _mean([c.missing_recall for c in rows]) if rows else 0.0

    @property
    def problem_attribution(self) -> dict:
        counts = {"data_coverage": 0, "retrieval": 0, "model": 0, "graph": 0, "unattributed": 0}
        for c in self.cases:
            if c.hit and c.status_correct and not c.false_recall_ids:
                continue
            counts[c.attribution or "unattributed"] = counts.get(c.attribution or "unattributed", 0) + 1
        return counts

    def group_breakdown(self) -> dict:
        groups: dict[str, list[CaseEvaluation]] = {}
        for c in self.cases:
            groups.setdefault(c.group, []).append(c)
        return {
            group: {
                "count": len(rows),
                "hits": sum(1 for c in rows if c.hit),
                "status_correct": sum(1 for c in rows if c.status_correct),
                "recall_mean": round(_mean([c.recall for c in rows]), 6),
            }
            for group, rows in sorted(groups.items())
        }


def load_domain_eval_cases(source: str | Path | Mapping | Sequence) -> tuple[DomainEvalCase, ...]:
    """从 JSON 文件或已解析对象加载样本；结构非法 fail-closed。"""
    if isinstance(source, (str, Path)):
        raw = json.loads(Path(source).read_text(encoding="utf-8"))
    else:
        raw = source
    cases_raw = raw.get("cases") if isinstance(raw, Mapping) else raw
    if not isinstance(cases_raw, list) or not cases_raw:
        raise ValueError("评测样本必须是非空 cases 列表")
    cases: list[DomainEvalCase] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(cases_raw):
        if not isinstance(item, Mapping):
            raise ValueError(f"第 {index} 条样本必须是对象")
        case_id = str(item.get("id") or f"case-{index:03d}")
        if case_id in seen_ids:
            raise ValueError(f"评测样本 id 重复: {case_id}")
        seen_ids.add(case_id)
        expected_status = item.get("expected_status")
        cases.append(DomainEvalCase(
            case_id=case_id,
            query=str(item.get("query", "")),
            group=str(item.get("group", "default")),
            expected_ids=tuple(str(v) for v in (item.get("expected_ids") or ())),
            expect_mode=str(item.get("expect", "all")),
            expected_status=str(expected_status) if expected_status is not None else None,
            expected_missing=tuple(str(v) for v in (item.get("expected_missing") or ())),
            allow_extra=bool(item.get("allow_extra", False)),
            note=str(item.get("note", "")),
        ))
    return tuple(cases)


def _attribute_failure(
    case: DomainEvalCase,
    returned: Sequence[str],
    hit: bool,
    status_correct: bool,
    false_recalls: Sequence[str],
    reported_missing: Sequence[str],
) -> str:
    """粗粒度问题归因（留位字段；graph 本层不使用，model 待分数级诊断细分）。"""
    failed = (not hit) or (case.checks_status and not status_correct) or bool(false_recalls)
    if not failed:
        return ""
    if case.expected_missing:
        if not returned:
            return "data_coverage"
        if set(case.expected_missing) - set(reported_missing):
            return "data_coverage"
    return "retrieval"


async def run_domain_evaluation(
    cases: Sequence[DomainEvalCase],
    retrieve: Callable[[str], Awaitable[RetrievalResult]],
    *,
    top_k: int = 4,
    params: Mapping | None = None,
) -> DomainEvalReport:
    """对注入检索回调执行全部样本；样本顺序即输出顺序（确定性）。"""
    if top_k < 1:
        raise ValueError("top_k 必须为正整数")
    evaluated: list[CaseEvaluation] = []
    for case in cases:
        result = await retrieve(case.query)
        returned: list[str] = []
        for item in result.evidence:
            hid = item.heritage_id
            if hid and hid not in returned:
                returned.append(hid)
        expected_set = set(case.expected_ids)
        if case.expected_ids:
            ranks = [i for i, hid in enumerate(returned, 1) if hid in expected_set]
            first_hit_rank = ranks[0] if ranks else 0
            recall = len(expected_set & set(returned)) / len(expected_set)
            hit = expected_set <= set(returned) if case.expect_mode == "all" else bool(ranks)
        else:
            first_hit_rank = 0
            recall = 0.0
            hit = (not returned) if case.is_no_match_case else True
        status_correct = case.expected_status is None or result.match_status == case.expected_status
        false_recalls: tuple[str, ...] = ()
        if case.expected_ids and not case.allow_extra:
            false_recalls = tuple(hid for hid in returned if hid not in expected_set)
        if case.is_no_match_case and returned:
            false_recalls = tuple(returned)
        reported_missing = tuple(result.missing_subjects)
        if case.expected_missing:
            missing_set = set(case.expected_missing)
            missing_recall = len(missing_set & set(reported_missing)) / len(missing_set)
        else:
            missing_recall = 0.0
        evaluated.append(CaseEvaluation(
            case_id=case.case_id,
            group=case.group,
            query=case.query,
            expected_ids=case.expected_ids,
            expect_mode=case.expect_mode,
            expected_status=case.expected_status,
            expected_missing=case.expected_missing,
            allow_extra=case.allow_extra,
            returned_ids=tuple(returned),
            first_hit_rank=first_hit_rank,
            recall=round(recall, 6),
            hit=hit,
            match_status=result.match_status,
            status_correct=status_correct,
            no_match_flag=result.no_match,
            false_recall_ids=false_recalls,
            missing_reported=reported_missing,
            missing_recall=round(missing_recall, 6),
            feedback=result.feedback,
            attribution=_attribute_failure(case, returned, hit, status_correct,
                                           false_recalls, reported_missing),
        ))
    return DomainEvalReport(cases=tuple(evaluated), params=dict(params or {}))


def domain_report_to_dict(report: DomainEvalReport) -> dict:
    """确定性 JSON 结构（不含时间戳；同输入逐位一致）。"""
    cases_out = [{
        "case_id": c.case_id,
        "group": c.group,
        "query": c.query,
        "expected_ids": list(c.expected_ids),
        "returned_ids": list(c.returned_ids),
        "first_hit_rank": c.first_hit_rank,
        "recall": c.recall,
        "hit": c.hit,
        "match_status": c.match_status,
        "expected_status": c.expected_status,
        "status_correct": c.status_correct,
        "no_match": c.no_match_flag,
        "false_recall_ids": list(c.false_recall_ids),
        "missing_expected": list(c.expected_missing),
        "missing_reported": list(c.missing_reported),
        "missing_recall": c.missing_recall,
        "feedback": c.feedback,
        "attribution": c.attribution,
    } for c in report.cases]
    return {
        "params": dict(report.params),
        "metrics": {
            "cases": len(report.cases),
            "recall_at_k": round(report.recall_at_k, 6),
            "mrr": round(report.mrr, 6),
            "hit_rate": round(report.hit_rate, 6),
            "no_match_accuracy": round(report.no_match_accuracy, 6),
            "false_recall_rate": round(report.false_recall_rate, 6),
            "multi_entity_coverage": round(report.multi_entity_coverage, 6),
            "status_accuracy": round(report.status_accuracy, 6),
            "feedback_rate": round(report.feedback_rate, 6),
            "missing_subject_recall": round(report.missing_subject_recall, 6),
            "problem_attribution": report.problem_attribution,
        },
        "groups": report.group_breakdown(),
        "cases": cases_out,
    }


def cases_file_sha256(path: str | Path) -> str:
    """样本文件内容校验和（报告溯源用）。"""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
