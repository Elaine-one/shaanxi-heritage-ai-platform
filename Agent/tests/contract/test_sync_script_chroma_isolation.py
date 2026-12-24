# -*- coding: utf-8 -*-
"""运维语料脚本 Chroma 入口的隔离行为测试（测试替身，零触碰真实旧库）。

固化事实（对应外部审查的实际复现）：

- ``sync_heritage_corpus._chroma_client`` 是脚本内全部 Chroma 直接访问
  （_index_count 只读探测 / _remove_index 删除）的唯一客户端建立入口，
  必须在 ``import chromadb`` 与 ``PersistentClient`` 之前 fail-closed
  校验（``assert_chroma_isolated``）——旧系统目录及其子目录被拒时，
  **客户端不建立、collection 不删除、任何业务状态不变更**；
- 正常路径行为保持：目录缺失返回 None、只读探测计数、按名删除。
- 替身：monkeypatch ``sys.modules["chromadb"]``（假 PersistentClient，
  记录建立次数与删除调用），不加载真实 chromadb，不打开真实旧库。
"""

from __future__ import annotations

import sys
import types

import pytest

from Agent.knowledge.ingestion.ingest import corpus_collection_name
from Agent.scripts import sync_heritage_corpus as sync


class _FakeChromaHarness:
    """假 chromadb 模块：记录客户端建立次数与删除调用。"""

    def __init__(self):
        self.clients_built = 0
        self.deleted: list[str] = []
        self.collections: dict[str, int] = {}
        self.module = types.ModuleType("chromadb")
        self.config_module = types.ModuleType("chromadb.config")

        class _Settings:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        harness = self

        class _PersistentClient:
            def __init__(self, path=None, settings=None):
                harness.clients_built += 1
                self.path = path
                self.settings = settings
                self._collections = harness.collections

            def list_collections(self):
                return [types.SimpleNamespace(name=n) for n in self._collections]

            def get_collection(self, name):
                count = harness.collections.get(name)

                class _Coll:
                    def count(self_inner):
                        return count

                return _Coll()

            def delete_collection(self, name):
                assert name in harness.collections, name
                del harness.collections[name]
                harness.deleted.append(name)

        self.module.PersistentClient = _PersistentClient
        self.module._collections = self.collections  # 客户端共享视图
        self.config_module.Settings = _Settings


@pytest.fixture
def fake_chromadb(monkeypatch, tmp_path):
    """替身 chromadb + 隔离基准指向临时旧树（测试内不得触碰真实旧库）。"""
    from Agent.knowledge.indexes import chroma_index

    harness = _FakeChromaHarness()
    monkeypatch.setitem(sys.modules, "chromadb", harness.module)
    monkeypatch.setitem(sys.modules, "chromadb.config", harness.config_module)
    harness.legacy_dir = tmp_path / "legacy" / "chromadb"
    harness.legacy_dir.mkdir(parents=True)
    monkeypatch.setattr(chroma_index, "LEGACY_CHROMA_DIR", harness.legacy_dir.resolve())
    return harness


def test_index_count_rejects_legacy_dir_without_building_client(
        tmp_path, fake_chromadb):
    """旧系统目录形态：只读探测也必须拒绝，且客户端零建立。"""
    with pytest.raises(ValueError):
        sync._index_count(fake_chromadb.legacy_dir, "kb_any")
    assert fake_chromadb.clients_built == 0


def test_remove_index_rejects_legacy_subdir_without_deletion(
        tmp_path, fake_chromadb):
    """旧系统子目录：删除入口被拒，零客户端建立、零删除调用。"""
    remove = sync._remove_index(fake_chromadb.legacy_dir / "coll")
    with pytest.raises(ValueError):
        remove("rev-1")
    assert fake_chromadb.clients_built == 0
    assert fake_chromadb.deleted == []


def test_chroma_client_rejects_legacy_dir_before_import(
        tmp_path, fake_chromadb, monkeypatch):
    """统一入口：_chroma_client 在隔离校验失败时不进入 chromadb 加载。"""
    with pytest.raises(ValueError):
        sync._chroma_client(fake_chromadb.legacy_dir)
    assert fake_chromadb.clients_built == 0


def test_missing_dir_returns_none_without_client(tmp_path, fake_chromadb):
    """正常路径保持：目录不存在返回 None（与原行为一致），不建客户端。"""
    missing = tmp_path / "kb-v2" / "absent"
    assert sync._index_count(missing, "kb_any") is None
    assert fake_chromadb.clients_built == 0


def test_normal_path_preserves_readonly_and_removal(tmp_path, fake_chromadb):
    """正常路径保持：只读探测计数、缺失 collection 返回 None、按名删除。"""
    published = tmp_path / "kb-v2" / "published"
    published.mkdir(parents=True)
    coll = corpus_collection_name("rev1")
    fake_chromadb.collections[coll] = 7

    assert sync._index_count(published, coll) == 7
    assert sync._index_count(published, "kb_absent") is None
    assert fake_chromadb.clients_built == 2  # 每次探测各建一个（原行为）

    remove = sync._remove_index(published)
    remove("rev1")
    assert fake_chromadb.deleted == [coll]
    remove("rev1")  # 幂等：不存在时静默返回（原行为）
    assert fake_chromadb.deleted == [coll]


def test_public_isolation_guard_matches_legacy_tree(tmp_path, monkeypatch):
    """公共隔离函数：旧目录及其子路径拒绝、无关路径放行（公共实现行为）。"""
    from Agent.knowledge.indexes import chroma_index

    fake_legacy = tmp_path / "legacy" / "chromadb"
    (fake_legacy / "coll").mkdir(parents=True)
    monkeypatch.setattr(chroma_index, "LEGACY_CHROMA_DIR", fake_legacy.resolve())

    with pytest.raises(ValueError):
        chroma_index.assert_chroma_isolated(fake_legacy.resolve())
    with pytest.raises(ValueError):
        chroma_index.assert_chroma_isolated((fake_legacy / "coll").resolve())
    outside = tmp_path / "kb-v2"
    outside.mkdir()
    chroma_index.assert_chroma_isolated(outside.resolve())


class _FakeComponents:
    """build_persistence_from_env 的替身：记录调用、提供 close。"""

    def __init__(self, calls):
        self.calls = calls
        self.pool = object()

    def close(self):
        self.calls["closed"] = self.calls.get("closed", 0) + 1


def _fake_env(tmp_path, monkeypatch, calls):
    """组件级替身：build/store/service 各记一次调用（拒绝路径必须全零）。"""
    from Agent.scripts import sync_heritage_corpus as sync

    def _fake_build(env):
        calls["build"] += 1
        return _FakeComponents(calls)

    monkeypatch.setattr(sync, "build_persistence_from_env", _fake_build)
    monkeypatch.setattr(sync, "MySqlKnowledgeCorpusStore",
                        lambda pool: calls.__setitem__("store", calls["store"] + 1) or object())
    monkeypatch.setattr(sync, "CorpusIngestionService",
                        lambda **kwargs: calls.__setitem__("service", calls["service"] + 1) or object())
    env = {key: "placeholder" for key in sync.CORPUS_ENV_KEYS}
    return env


def test_context_init_rejects_legacy_path_before_any_state_setup(
        tmp_path, fake_chromadb, monkeypatch):
    """命令级前置：错误路径下 _Context 拒绝且零组件/零版本/零发布变更。"""
    calls = {"build": 0, "store": 0, "service": 0}
    env = _fake_env(tmp_path, monkeypatch, calls)
    env["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"] = str(fake_chromadb.legacy_dir)

    with pytest.raises(ValueError):
        sync._Context(env)
    assert calls == {"build": 0, "store": 0, "service": 0}, calls
    assert fake_chromadb.clients_built == 0


def test_context_init_rejects_legacy_subdir_before_any_state_setup(
        tmp_path, fake_chromadb, monkeypatch):
    """旧库子目录配置同样在组件初始化前拒绝。"""
    calls = {"build": 0, "store": 0, "service": 0}
    env = _fake_env(tmp_path, monkeypatch, calls)
    env["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"] = str(
        fake_chromadb.legacy_dir / "coll")

    with pytest.raises(ValueError):
        sync._Context(env)
    assert calls == {"build": 0, "store": 0, "service": 0}, calls
    assert fake_chromadb.clients_built == 0


def test_context_init_normal_path_keeps_setup_order(tmp_path, fake_chromadb, monkeypatch):
    """正常路径保持：校验通过后才依次初始化组件/store/service。"""
    calls = {"build": 0, "store": 0, "service": 0}
    env = _fake_env(tmp_path, monkeypatch, calls)
    published = tmp_path / "kb-v2" / "published"
    published.mkdir(parents=True)
    env["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"] = str(published)

    context = sync._Context(env)
    assert calls == {"build": 1, "store": 1, "service": 1}, calls
    assert context.persist_dir == published.resolve()
    context.close()


def test_sync_apply_command_rejects_before_any_state_change(
        tmp_path, fake_chromadb, monkeypatch):
    """命令级：sync --apply 在错误路径下零状态变更（不进 create_revision）。"""
    from Agent.scripts import sync_heritage_corpus as sync

    calls = {"build": 0, "store": 0, "service": 0}
    env = _fake_env(tmp_path, monkeypatch, calls)
    env["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"] = str(fake_chromadb.legacy_dir)
    monkeypatch.setattr(sync, "load_local_dev_environment",
                        lambda maintenance: env)

    with pytest.raises(ValueError):
        sync._run_sync("license", apply=True, log_dir=None)
    assert calls == {"build": 0, "store": 0, "service": 0}, calls
    assert fake_chromadb.clients_built == 0


def test_unpublish_apply_command_rejects_before_any_state_change(
        tmp_path, fake_chromadb, monkeypatch):
    """命令级：unpublish --apply 在错误路径下零发布指针变更。"""
    from Agent.scripts import sync_heritage_corpus as sync

    calls = {"build": 0, "store": 0, "service": 0}
    env = _fake_env(tmp_path, monkeypatch, calls)
    env["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"] = str(fake_chromadb.legacy_dir)
    monkeypatch.setattr(sync, "load_local_dev_environment",
                        lambda maintenance: env)

    with pytest.raises(ValueError):
        sync._run_unpublish(apply=True, log_dir=None)
    assert calls == {"build": 0, "store": 0, "service": 0}, calls
    assert fake_chromadb.clients_built == 0
