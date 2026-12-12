# -*- coding: utf-8 -*-
"""运维命令守卫（B07-C57 / 数据面规整批次）。

锁住三件事：

1. **许可声明指纹**：``sync_heritage_corpus.DEFAULT_LICENSE`` 逐字参与
   manifest hash——被悄悄改写会让"重建"变成"新 revision"（发布指针漂移）。
   这里只断 SHA-256 指纹（不断文本，避免把可变文案固化成实现细节）。
2. **同步决策表**：``_decide`` 的六个分支与文档一致（无动作 / 重建 /
   切指针 / 重建后切指针 / 新导入 / 拒绝自动处理）。
3. **破坏性动作必须显式**：图谱用户侧清理默认只读（不带 ``--apply`` 不产生
   任何 DELETE），且只针对 ``User`` / ``Preference`` 两类标签；两个运维命令
   都不得 import dev_server 或已退役的 ``Agent.memory``。
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
from pathlib import Path

import pytest

from Agent.scripts import ops_log
from Agent.scripts import prune_graph_legacy_user_nodes as prune
from Agent.scripts import prune_graph_stale_near_relations as prune_near
from Agent.scripts import sync_heritage_corpus as corpus
from Agent.scripts import sync_heritage_graph as graph_sync

#: 首次授权导入许可声明的 SHA-256（B07-C6 §10.5 逐字文本）。
_LICENSE_SHA256 = "e1cf240b591197147db452d9cd578d0b9982fa6f5b7693f90feca28a9fa18a1f"

_FACTUAL_LABELS = (
    "Heritage", "Category", "Region", "Level", "Dynasty", "Inheritor", "Batch", "Location",
)


def _imported_modules(module) -> set[str]:
    tree = ast.parse(inspect.getsource(module))
    names = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    names.update(
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names
    )
    return {name for name in names if name}


class TestLicenseFingerprint:
    def test_license_statement_sha256_pinned(self):
        """许可声明被改写即 fail：它决定 manifest hash，进而决定"重建 or 新版本"。"""
        actual = hashlib.sha256(corpus.DEFAULT_LICENSE.encode("utf-8")).hexdigest()
        assert actual == _LICENSE_SHA256, (
            "许可声明已变更；这会改变 manifest hash——若确为有意变更，"
            "必须同步核对既有 revision 的 source_manifest_hash 与发布指针"
        )


class TestSyncDecisionTable:
    def _survey(self, published, revision_id, status="ready", healthy=True):
        matched = (
            None if revision_id is None
            else {"revision_id": revision_id, "status": status, "healthy": healthy}
        )
        return {"published_revision_id": published, "matched_revision": matched}

    def test_no_match_imports_new_revision(self):
        assert corpus._decide(self._survey("r1", None)) == "import"

    def test_published_and_healthy_is_noop(self):
        assert corpus._decide(self._survey("r1", "r1")) == "noop"

    def test_published_but_index_broken_repairs(self):
        assert corpus._decide(self._survey("r1", "r1", healthy=False)) == "repair"

    def test_unpublished_ready_revision_switches_pointer(self):
        assert corpus._decide(self._survey("r9", "r1")) == "publish"

    def test_unpublished_and_broken_repairs_then_publishes(self):
        assert corpus._decide(self._survey(None, "r1", healthy=False)) == "publish-after-repair"

    def test_non_ready_revision_is_blocked(self):
        assert corpus._decide(self._survey("r1", "r1", status="failed")) == "blocked"


class TestCorpusOperatorCommand:
    def test_corpus_config_fails_closed_on_missing_keys(self, monkeypatch):
        monkeypatch.delenv("AGENT_DEV_PUBLISHED_CORPUS_ID", raising=False)
        monkeypatch.delenv("AGENT_DEV_KNOWLEDGE_PERSIST_DIR", raising=False)
        monkeypatch.delenv("AGENT_DEV_KNOWLEDGE_MODEL_PATH", raising=False)
        with pytest.raises(RuntimeError) as excinfo:
            corpus._corpus_config({})
        message = str(excinfo.value)
        assert "AGENT_DEV_PUBLISHED_CORPUS_ID" in message
        assert "AGENT_DEV_KNOWLEDGE_MODEL_PATH" in message

    def test_index_probe_never_creates_persist_dir(self, tmp_path):
        """健康探测必须零写入：目录不存在返回 None，且不得创建它。"""
        missing = tmp_path / "not-created-yet"
        assert corpus._index_count(missing, "kb-x") is None
        assert not missing.exists()


class _FakeResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def single(self):
        return {"count": self._value, "deleted": self._value}


class _FakeSession:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def run(self, query, **_kwargs):
        self.queries.append(query)
        return _FakeResult(0)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakeDriver:
    def __init__(self) -> None:
        self._session = _FakeSession()
        self.closed = False

    def session(self):
        return self._session

    def close(self) -> None:
        self.closed = True


class TestGraphPruneCommand:
    def _install(self, monkeypatch) -> _FakeDriver:
        driver = _FakeDriver()
        monkeypatch.setattr(prune, "load_local_dev_environment", lambda **kwargs: {})
        monkeypatch.setattr(prune, "create_local_neo4j_driver", lambda env: driver)
        return driver

    def test_targets_only_legacy_user_labels(self):
        assert prune.LEGACY_USER_LABELS == ("User", "Preference")
        for label in prune.LEGACY_USER_LABELS:
            for query in (
                prune._count_query(label),
                prune._count_relations_query(label),
                prune._delete_query(label),
            ):
                assert f"`{label}`" in query
                for factual in _FACTUAL_LABELS:
                    assert factual not in query

    def test_dry_run_issues_no_delete(self, monkeypatch, capsys, tmp_path):
        driver = self._install(monkeypatch)
        assert prune._run(apply=False, log_dir=tmp_path) == 0
        assert not any("DELETE" in q for q in driver._session.queries)
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is False
        assert payload["target_labels"] == ["User", "Preference"]

    def test_apply_deletes_each_legacy_label(self, monkeypatch, capsys, tmp_path):
        driver = self._install(monkeypatch)
        assert prune._run(apply=True, log_dir=tmp_path) == 0
        deletes = [q for q in driver._session.queries if "DELETE" in q]
        assert len(deletes) == len(prune.LEGACY_USER_LABELS)
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is True
        assert set(payload["deleted"]) == set(prune.LEGACY_USER_LABELS)
        assert driver.closed is True


class TestOperatorCommandIsolation:
    @pytest.mark.parametrize("module", [prune, corpus, prune_near, graph_sync])
    def test_no_dev_server_or_retired_module_imports(self, module):
        imported = _imported_modules(module)
        assert "Agent.bootstrap.dev_server" not in imported
        assert not {name for name in imported if name.startswith("Agent.memory")}


class TestOpsLog:
    def test_appends_one_jsonl_record_per_run(self, tmp_path):
        payload = {"action": "skip", "applied": False, "source_rows": 32}
        path = ops_log.record_ops_run("demo-command", payload, directory=tmp_path)
        assert path is not None and path.parent == tmp_path
        assert path.name.startswith("demo-command-") and path.suffix == ".jsonl"
        line = json.loads(path.read_text(encoding="utf-8").strip())
        assert line["command"] == "demo-command"
        assert line["action"] == "skip" and line["ts"]
        second = ops_log.record_ops_run("demo-command", payload, directory=tmp_path)
        assert second == path
        assert len(path.read_text(encoding="utf-8").strip().splitlines()) == 2

    def test_never_raises_when_directory_is_unusable(self, tmp_path):
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        assert ops_log.record_ops_run("demo", {"a": 1}, directory=blocker) is None

    def test_unserializable_values_fall_back_to_repr(self, tmp_path):
        path = ops_log.record_ops_run("demo", {"obj": object()}, directory=tmp_path)
        line = json.loads(path.read_text(encoding="utf-8").strip())
        assert isinstance(line["obj"], str)

    def test_default_dir_lives_under_agent_logs(self):
        parts = ops_log.default_log_dir().parts
        assert parts[-2:] == ("logs", "ops")
        assert "Agent" in parts


def test_corpus_command_wires_the_quality_evaluator():
    """语料质量评估器必须真的被运维命令接线。

    ``Agent/knowledge/evaluation.py``（B07-C17 治理链的"评估"环节）曾长期
    **只有契约测试、生产零调用**——与 ``refresh_working_itinerary`` 同类：
    实现了、测过了、没接线。这条守卫要求命令模块确实构造它、并提供对应的
    子命令，避免再次静默失联。
    """
    source = Path(corpus.__file__).read_text(encoding="utf-8")
    assert "CorpusQualityEvaluator(" in source, "评估器未被运维命令接线"
    assert '"evaluate"' in source, "缺少 evaluate 子命令"
    # 存在判定必须走零写入探针 `_index_count`（其"不创建目录"由
    # test_index_probe_never_creates_persist_dir 功能断言保证）。
    assert "presence_checker=" in source and "_index_count(" in source, (
        "存在判定必须使用非创建性探针"
    )


def test_corpus_command_module_has_no_legacy_chroma_path():
    source = Path(corpus.__file__).read_text(encoding="utf-8")
    assert "data/chromadb" not in source and "data\\chromadb" not in source
    assert "legacy/chromadb" not in source
