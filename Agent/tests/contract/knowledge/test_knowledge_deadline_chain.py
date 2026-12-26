# -*- coding: utf-8 -*-
"""问答时限链条纯契约：从各层真实常量/配置读取并锁定不变量。

QA task ceiling 90 < Django 非流式代理 read 100 < gunicorn 120 < nginx 300。

不重复硬编码数值（否则改一层时测试不会提醒）：Agent 层读
``KnowledgeAnswerPolicy.task_timeout_ceiling_seconds``；Django 层读
canonical_proxy 源文件的常量；gunicorn / nginx 读各自部署配置。改动任一层
超时而破坏严格递增关系时本测试失败。

SSE 分支 read=None（长连接流式）不在本链条内，由任务级 deadline 与前端
AbortController 控制；这里锁定的是非流式问答的 read 超时。
"""
from __future__ import annotations

import re
from pathlib import Path

from Agent.orchestration.knowledge_answer import KnowledgeAnswerPolicy

_ROOT = Path(__file__).resolve().parents[4]


def _read(relative: str) -> str:
    path = _ROOT / relative
    assert path.is_file(), f"缺少时限配置来源文件: {relative}"
    return path.read_text(encoding="utf-8")


def _search(pattern: str, text: str, *, label: str) -> float:
    match = re.search(pattern, text, re.MULTILINE)
    assert match is not None, f"未能从 {label} 读取时限常量"
    return float(match.group(1))


def test_qa_deadline_chain_is_strictly_increasing():
    qa_ceiling = float(KnowledgeAnswerPolicy.task_timeout_ceiling_seconds)
    proxy_read = _search(
        r"^_KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS\s*(?::[^=]+)?=\s*([\d.]+)",
        _read("backend/heritage_api/api/canonical_proxy.py"),
        label="canonical_proxy 非流式问答 read 超时",
    )
    gunicorn = _search(
        r'"--timeout"\s*,\s*"(\d+)"',
        _read("docker/backend/Dockerfile"),
        label="gunicorn worker timeout",
    )
    compose_gunicorn = _search(
        r"--timeout\s+(\d+)",
        _read("docker/compose.yaml"),
        label="compose backend gunicorn timeout",
    )
    assert compose_gunicorn == gunicorn, (
        f"compose backend --timeout={compose_gunicorn} 与 Dockerfile CMD {gunicorn} 不一致"
    )
    nginx = _search(
        r"proxy_read_timeout\s+(\d+)s\s*;",
        _read("docker/nginx/locations.conf"),
        label="nginx proxy_read_timeout",
    )
    chain = (qa_ceiling, proxy_read, gunicorn, nginx)
    assert chain == (90.0, 100.0, 120.0, 300.0), chain
    assert all(a < b for a, b in zip(chain, chain[1:])), chain


def test_qa_ceiling_is_below_llm_request_default_timeout():
    """默认 LLM 请求超时 120s 高于 QA ceiling：问答取 min(请求超时, 90)。"""
    qa_ceiling = float(KnowledgeAnswerPolicy.task_timeout_ceiling_seconds)
    default_request_timeout = _search(
        r"request_timeout_seconds:\s*int\s*=\s*(\d+)",
        _read("Agent/runtime/models/model_capabilities.py"),
        label="模型默认请求超时",
    )
    assert qa_ceiling < default_request_timeout
