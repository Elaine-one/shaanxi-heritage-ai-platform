# -*- coding: utf-8 -*-
"""B07-C5.2：本地 BGE 语义嵌入 provider 契约测试（用户选型 bge-small-zh）。

固化事实（批次验收条件）：
- ``LocalBgeEmbeddingProvider`` 是当前唯一声明
  ``production_semantic_embedding = True`` 的真实语义嵌入实现；仅当真实
  本地模型成功加载且冒烟编码通过后实例才存在；
- 离线加载（``local_files_only=True`` + CPU）：不下载、不联网、无远程
  代码执行面；依赖缺失/路径非法/文件缺失/模型损坏/加载失败/维度非法
  一律构造期 fail-closed；
- 同一输入 embedding 逐位确定（批量与单条同路径）；维度稳定（512）、
  输出 L2 归一化、全有限值；空/纯空白输入显式拒绝；超长输入安全截断；
- 工厂接线：五键配置构造本地 BGE provider → 再创建 Chroma（配置失败
  零持久化副作用）；注入与 env 双源拒绝；hashing/未标记仍被 C5.1 校验
  拒绝；
- synthetic 中文语义检索（互不混淆的测试夹具语料）：真实 BGE 排序把
  语义相关条目排高于无关条目，且与 hashing 字面替身的排序不同——
  证明检索结果不源于固定关键词匹配；
- 内存 Harness e2e：真实 BGE synthetic corpus 的 evidence 与 provenance
  进入模型 Context（KNOWLEDGE 段）。

模型缺失的环境整体 skip（如实记录；不下载模型）。全部持久化仅使用测试
临时目录；不触碰旧系统 Chroma、不导入真实语料、不访问网络。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

from Agent.knowledge import (
    PRODUCTION_EMBEDDING_MARKER,
    ChromaVectorIndex,
    CorpusKnowledgeRetriever,
    HashingEmbeddingProvider,
    InMemoryVectorIndex,
    KnowledgeChunk,
    LocalBgeEmbeddingProvider,
    RetrievalMode,
    RetrievalRequest,
    build_knowledge_retrieval_from_env,
    has_production_marker,
    require_production_knowledge_retrieval,
)
from Agent.core.contracts import ContextSource, ErrorCode, RunStatus
from Agent.runtime import ModelResponse, StartRunCommand
from Agent.runtime.context_binding import _KNOWLEDGE_FAILURE_MESSAGE
from Agent.threads import MessageRole

from _runtime_fakes import FakeModel
from test_context_capability_binding import (
    _seed_thread,
    _wait_terminal,
    _wired_harness,
)

pytestmark = pytest.mark.asyncio

# 仓库内模型目录（相对解析，不写机器私有绝对路径；缺失则 skip）。
_MODEL_DIR = Path(__file__).resolve().parents[2] / "data" / "models" / "bge-small-zh"
requires_bge = pytest.mark.skipif(
    not _MODEL_DIR.is_dir(), reason=f"本地 bge-small-zh 模型不存在: {_MODEL_DIR}"
)

pytestmark = [pytestmark, pytest.mark.slow, requires_bge]

_BGE_DIM = 512

# 测试/验收夹具语料（synthetic，互不混淆；非真实语料导入）。
_CORPUS = [
    KnowledgeChunk(
        chunk_id="c-py", doc_id="d-py", chunk_index=0,
        content="皮影戏是用兽皮或纸板做成的人物剪影，艺人在白色幕布后面"
                "操纵影人，配合灯光与唱腔表演民间故事。",
        metadata={"scope": "public", "heritage_id": "h-py", "title": "皮影戏"},
    ),
    KnowledgeChunk(
        chunk_id="c-qj", doc_id="d-qj", chunk_index=0,
        content="秦腔是流传于陕西甘肃一带的古老戏曲剧种，唱腔高亢激越，"
                "被誉为百戏之祖。",
        metadata={"scope": "public", "heritage_id": "h-qj", "title": "秦腔"},
    ),
    KnowledgeChunk(
        chunk_id="c-jz", doc_id="d-jz", chunk_index=0,
        content="剪纸是用剪刀或刻刀在红纸上裁剪出花鸟人物图案的民间"
                "装饰艺术。",
        metadata={"scope": "public", "heritage_id": "h-jz", "title": "剪纸"},
    ),
    KnowledgeChunk(
        chunk_id="c-rock", doc_id="d-rock", chunk_index=0,
        content="玄武岩是一种由火山喷发的熔岩冷却凝固后形成的黑色岩石，"
                "常见于火山地貌。",
        metadata={"scope": "public", "heritage_id": "h-rock", "title": "玄武岩"},
    ),
]


@pytest.fixture(scope="module")
def bge() -> LocalBgeEmbeddingProvider:
    """模块级共享 provider（模型仅加载一次；结束显式释放）。"""
    instance = LocalBgeEmbeddingProvider(_MODEL_DIR)
    yield instance
    instance.close()


def _kb_env(persist_dir, *, model_path=_MODEL_DIR):
    return {
        "AGENT_KB_BACKEND": "chroma",
        "AGENT_KB_PERSIST_DIR": str(persist_dir),
        "AGENT_KB_COLLECTION": "kb_bge_contract",
        "AGENT_KB_EMBEDDING_BACKEND": "local_bge",
        "AGENT_KB_EMBEDDING_MODEL_PATH": str(model_path),
    }


# ── provider 单元 ──────────────────────────────────────────────────────


class TestLocalBgeProvider:
    async def test_production_marker_declared(self, bge):
        """生产标记为 True 且经 C5.1 校验（真实加载成功后实例才存在）。"""
        assert LocalBgeEmbeddingProvider.production_semantic_embedding is True
        assert bge.production_semantic_embedding is True
        assert has_production_marker(bge, PRODUCTION_EMBEDDING_MARKER) is True

    async def test_dim_stable_512(self, bge):
        assert bge.dim == _BGE_DIM

    async def test_embed_query_legal_finite_normalized(self, bge):
        vector = await bge.embed_query("皮影戏的起源")
        assert len(vector) == _BGE_DIM
        assert all(v == v and abs(v) != float("inf") for v in vector)  # 有限值
        norm = sum(v * v for v in vector) ** 0.5
        assert 0.99 < norm < 1.01  # L2 归一化输出

    async def test_embedding_deterministic_bitwise(self, bge):
        text = "秦腔唱腔高亢激越"
        first = await bge.embed_query(text)
        second = await bge.embed_query(text)
        assert first == second  # 逐位一致（同路径同计算）

    async def test_batch_matches_single_bitwise(self, bge):
        """批量与单条逐位一致（同路径实现）且维度一致。"""
        texts = ["皮影戏影人", "剪纸图案", "秦腔唱段"]
        batch = await bge.embed_documents(texts)
        assert len(batch) == 3
        assert all(len(v) == _BGE_DIM for v in batch)
        for text, batch_vector in zip(texts, batch):
            single = await bge.embed_query(text)
            assert batch_vector == single

    async def test_empty_text_rejected(self, bge):
        for bad in ("", "   ", "\t\n"):
            with pytest.raises(ValueError, match="空白"):
                await bge.embed_query(bad)

    async def test_batch_with_blank_rejected(self, bge):
        """批量中含空白输入 → 整批拒绝（不返回部分结果）。"""
        with pytest.raises(ValueError):
            await bge.embed_documents(["皮影戏", "  "])

    async def test_non_string_rejected(self, bge):
        with pytest.raises(ValueError, match="字符串"):
            await bge.embed_query(123)  # type: ignore[arg-type]

    async def test_overlong_input_truncated_safely(self, bge):
        vector = await bge.embed_query("皮影" * 5000)
        assert len(vector) == _BGE_DIM
        assert all(abs(v) < float("inf") for v in vector)

    async def test_close_rejects_further_use(self, bge):
        fresh = LocalBgeEmbeddingProvider(_MODEL_DIR)
        fresh.close()
        with pytest.raises(ValueError, match="已关闭"):
            await fresh.embed_query("皮影戏")


# ── 构造期 fail-closed ─────────────────────────────────────────────────


class TestLocalBgeFailClosed:
    def _assert_rejected(self, model_path, match):
        with pytest.raises(ValueError, match=match):
            LocalBgeEmbeddingProvider(model_path)

    async def test_blank_path_rejected(self):
        self._assert_rejected("   ", "不得为空")
        self._assert_rejected(None, "不得为空")  # type: ignore[arg-type]

    async def test_missing_path_rejected(self, tmp_path):
        self._assert_rejected(tmp_path / "no-such-model", "不存在或不是目录")

    async def test_file_as_path_rejected(self, tmp_path):
        target = tmp_path / "a-file"
        target.write_text("x", encoding="utf-8")
        self._assert_rejected(target, "不存在或不是目录")

    async def test_incomplete_model_files_rejected(self, tmp_path):
        (tmp_path / "config.json").write_text("{}", encoding="utf-8")
        self._assert_rejected(tmp_path, "模型文件不完整")

    async def test_corrupted_weights_rejected(self, tmp_path):
        """必需文件存在但权重损坏 → 加载失败 fail-closed。"""
        (tmp_path / "config.json").write_text("{}", encoding="utf-8")
        (tmp_path / "model.safetensors").write_bytes(b"corrupted")
        (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
        self._assert_rejected(tmp_path, "加载失败")

    async def test_missing_dependency_rejected(self, tmp_path, monkeypatch):
        """sentence-transformers 依赖不可用 → fail-closed（不回退替身）。"""
        monkeypatch.setitem(sys.modules, "sentence_transformers", None)
        self._assert_rejected(_MODEL_DIR, "依赖不可用")


# ── 工厂接线 ───────────────────────────────────────────────────────────


class TestBgeFactoryWiring:
    async def test_five_key_env_builds_production_retriever(self, tmp_path):
        ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_bge_contract")
        retriever = build_knowledge_retrieval_from_env(_kb_env(tmp_path))
        assert isinstance(retriever, CorpusKnowledgeRetriever)
        assert isinstance(retriever._index, ChromaVectorIndex)
        assert retriever.production_semantic_embedding is True
        require_production_knowledge_retrieval(retriever)  # C5.1 两关通过
        retriever._embedding.close()  # 释放本测试构造的模型

    async def test_three_key_env_with_injected_bge(self, tmp_path, bge):
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "kb_inject",
        }
        ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_inject")
        retriever = build_knowledge_retrieval_from_env(env, embedding_provider=bge)
        assert retriever.production_semantic_embedding is True

    async def test_dual_source_rejected(self, tmp_path, bge):
        with pytest.raises(ValueError, match="二选一"):
            build_knowledge_retrieval_from_env(
                _kb_env(tmp_path), embedding_provider=bge
            )

    async def test_unknown_embedding_backend_rejected(self, tmp_path):
        env = _kb_env(tmp_path)
        env["AGENT_KB_EMBEDDING_BACKEND"] = "openai_cloud"
        with pytest.raises(ValueError, match="仅支持 local_bge"):
            build_knowledge_retrieval_from_env(env)
        assert not list(tmp_path.iterdir())  # 零持久化副作用

    async def test_bad_model_path_fails_before_chroma(self, tmp_path):
        """模型路径非法 → 在 Chroma 构造前失败，零目录/文件副作用。"""
        env = _kb_env(tmp_path, model_path=tmp_path / "no-model")
        with pytest.raises(ValueError, match="不存在"):
            build_knowledge_retrieval_from_env(env)
        assert not list(tmp_path.iterdir())  # 未创建 chroma.sqlite3 / 目录

    async def test_three_key_env_without_provider_still_rejected(self, tmp_path):
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "kb",
        }
        with pytest.raises(ValueError, match="embedding provider"):
            build_knowledge_retrieval_from_env(env)
        assert not list(tmp_path.iterdir())

    async def test_hashing_stub_still_rejected(self, tmp_path):
        """C5.1 边界不回归：hashing 替身经注入路径仍被拒绝。"""
        env = {
            "AGENT_KB_BACKEND": "chroma",
            "AGENT_KB_PERSIST_DIR": str(tmp_path),
            "AGENT_KB_COLLECTION": "kb",
        }
        with pytest.raises(ValueError, match="生产级语义嵌入"):
            build_knowledge_retrieval_from_env(
                env, embedding_provider=HashingEmbeddingProvider()
            )
        assert not list(tmp_path.iterdir())


# ── synthetic 中文语义检索（真实 BGE + 临时 Chroma） ────────────────────


async def _seeded_retriever(bge, tmp_path):
    index = ChromaVectorIndex(create=True, persist_dir=tmp_path, collection="kb_bge_semantic")
    vectors = await bge.embed_documents([c.content for c in _CORPUS])
    await index.add(_CORPUS, vectors)
    return CorpusKnowledgeRetriever(embedding_provider=bge, index=index)


class TestBgeSyntheticRetrieval:
    async def test_semantic_ranking_beats_unrelated(self, bge, tmp_path):
        """皮影 query：皮影条目 top1，无关条目（玄武岩）不进 top1。"""
        retriever = await _seeded_retriever(bge, tmp_path)
        result = await retriever.retrieve(RetrievalRequest(
            query="幕布后面灯光操纵影人表演故事", mode=RetrievalMode.VECTOR, top_k=4,
        ))
        ids = [e.provenance["chunk_id"] for e in result.evidence]
        assert ids[0] == "c-py"
        assert "c-rock" not in ids[:1]  # 无关条目不构成 top1
        raw = await retriever._index.query(await bge.embed_query("幕布后面灯光操纵影人表演故事"), top_k=4)
        by_id = {hit.chunk.chunk_id: hit for hit in raw}
        assert by_id["c-py"].score > by_id["c-rock"].score
        assert "c-rock" not in ids  # 低相关项应被检索门槛排除。
        assert result.evidence[0].heritage_id == "h-py"
        assert result.evidence[0].provenance["scope"] == "public"

    async def test_each_topic_resolves_to_own_entry(self, bge, tmp_path):
        """秦腔 / 剪纸 query 各自归位（互不混淆语料的语义区分）。"""
        retriever = await _seeded_retriever(bge, tmp_path)
        for query, expected in (
            ("古老戏曲剧种的历史地位", "c-qj"),
            ("红纸上裁剪花鸟图案的手艺", "c-jz"),
        ):
            result = await retriever.retrieve(RetrievalRequest(
                query=query, mode=RetrievalMode.VECTOR, top_k=4,
            ))
            assert [e.provenance["chunk_id"] for e in result.evidence][0] == expected

    async def test_ranking_not_explained_by_literal_matching(self, bge, tmp_path):
        """语义性对照证明：BGE 排序与 hashing 字面替身排序不同——检索结果
        不源于固定关键词匹配。"""
        bge_retriever = await _seeded_retriever(bge, tmp_path)
        hashing_retriever = CorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=InMemoryVectorIndex(),
        )
        vectors = [
            await HashingEmbeddingProvider().embed_query(c.content) for c in _CORPUS
        ]
        await hashing_retriever._index.add(_CORPUS, vectors)
        for query in ("幕布后面灯光操纵影人表演故事", "红纸上裁剪花鸟图案的手艺"):
            bge_hits = await bge_retriever._index.query(await bge.embed_query(query), top_k=4)
            hash_hits = await hashing_retriever._index.query(await hashing_retriever._embedding.embed_query(query), top_k=4)
            bge_ids = [hit.chunk.chunk_id for hit in bge_hits]
            hash_ids = [hit.chunk.chunk_id for hit in hash_hits]
            assert bge_ids != hash_ids, f"BGE 排序与字面替身相同: {query}"


# ── 内存 Harness e2e（真实 BGE → KNOWLEDGE 段） ────────────────────────


class TestBgeInMemoryHarnessE2E:
    async def test_bge_evidence_reaches_model_context(self, bge):
        index = InMemoryVectorIndex()
        vectors = await bge.embed_documents([c.content for c in _CORPUS[:1]])
        await index.add(_CORPUS[:1], vectors)
        retriever = CorpusKnowledgeRetriever(embedding_provider=bge, index=index)
        captured = []

        def on_step(request):
            captured.append(request)

        model = FakeModel(
            [ModelResponse(content="皮影戏是国家级非物质文化遗产。", done=True)],
            on_step=on_step,
        )
        harness, thread_repo, *_ = _wired_harness(
            model=model, deps_overrides={"knowledge_retrieval": retriever}
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="幕布后面灯光操纵影人表演故事",
            actor_user_id="u1",
        ))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.COMPLETED
        context = captured[0].context
        knowledge = next(
            s for s in context.sections
            if s["source"] == ContextSource.KNOWLEDGE
        )
        assert "皮影戏" in knowledge["text"]
        assert knowledge["provenance"] == {"evidence": ("h-py",)}

    async def test_bge_degraded_semantics_unchanged(self, bge):
        """检索失败仍按三态② KNOWLEDGE_DEGRADED 固定文案安全终止。"""

        class Boom:
            async def retrieve(self, request):
                raise RuntimeError("bge backend down; /internal/secret")

        harness, thread_repo, transcript_repo, *_ = _wired_harness(
            deps_overrides={"knowledge_retrieval": Boom()}
        )
        tid = _seed_thread(thread_repo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="皮影戏", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status == RunStatus.FAILED
        assert snapshot.error_code.value == ErrorCode.KNOWLEDGE_DEGRADED.value
        assert snapshot.error_message == _KNOWLEDGE_FAILURE_MESSAGE
        assert all(
            m.role is not MessageRole.ASSISTANT
            for m in transcript_repo.list_messages(tid)
        )


# ── B07-C5.3：async 安全（to_thread / 并发 / close 竞争） ───────────────


class _Spinner:
    """空转协程：统计编码期间事件循环的调度次数。"""

    def __init__(self):
        self.ticks = 0

    async def spin(self, stop: asyncio.Event):
        while not stop.is_set():
            self.ticks += 1
            await asyncio.sleep(0)


class TestBgeAsyncSafety:
    async def test_event_loop_schedulable_during_encoding(self, bge):
        """CPU 编码期间事件循环仍可调度其他协程（to_thread 行为级证明）。"""
        stop = asyncio.Event()
        spinner = _Spinner()
        spin_task = asyncio.create_task(spinner.spin(stop))
        await asyncio.sleep(0)  # spinner 先行启动
        vector = await bge.embed_query("皮影戏" * 2000)
        stop.set()
        await spin_task
        assert len(vector) == _BGE_DIM
        assert spinner.ticks > 10, (
            f"编码期间事件循环疑似被阻塞（调度 {spinner.ticks} 次）"
        )

    async def test_concurrent_requests_correct_and_serialized(self, bge):
        """并发请求结果正确（与串行逐位一致）且模型调用不并发（时间区间
        不重叠、不在事件循环线程执行）。"""
        loop_tid = threading.get_ident()
        spans: list[tuple[float, float, int]] = []
        original = bge._encode_sync

        def recording(texts):
            start = time.perf_counter()
            try:
                return original(texts)
            finally:
                spans.append((start, time.perf_counter(), threading.get_ident()))

        bge._encode_sync = recording  # type: ignore[method-assign]
        try:
            texts = ["皮影戏影人", "秦腔唱段", "剪纸图案", "玄武岩地貌", "皮影戏影人"]
            concurrent = await asyncio.gather(
                *(bge.embed_query(t) for t in texts)
            )
            serial = await asyncio.gather(
                *(bge.embed_query(t) for t in texts)
            )
        finally:
            del bge._encode_sync  # 恢复真实方法，保护共享 fixture
        assert concurrent == serial  # 并发结果与串行逐位一致
        assert all(len(v) == _BGE_DIM for v in concurrent)
        assert len(spans) == 10
        assert all(tid != loop_tid for _, _, tid in spans), (
            "编码出现在事件循环线程（未实际经 to_thread）"
        )
        spans.sort()
        for (_, end1, _), (start2, _, _) in zip(spans, spans[1:]):
            assert start2 >= end1, "检测到并发模型调用（Lock 串行化失效）"

    @pytest.fixture
    def cheap_provider(self, bge, monkeypatch):
        """复用共享 fixture 底层模型的独立 provider（不重复加载）。

        close 竞争测试需要可独立 close 的 provider 实例；若各自真实加载
        SentenceTransformer，同进程多次加载存在 transformers 多线程权重
        装配与前一模型释放竞争的崩溃风险（Windows access violation）。
        此处仅替换构造入口，provider 的校验/维度/冒烟链照常执行，
        底层模型对象仍由共享 fixture 持有，close 只断开新实例的引用。
        """
        import sentence_transformers

        monkeypatch.setattr(
            sentence_transformers,
            "SentenceTransformer",
            lambda *args, **kwargs: bge._model,
        )
        return LocalBgeEmbeddingProvider(_MODEL_DIR)

    async def test_inflight_encoding_completes_then_close_rejects(
        self, cheap_provider
    ):
        """close 与进行中编码竞争：已开始的编码自然完成，后续请求
        fail-closed；close 立即返回、不获取编码锁。"""
        provider = cheap_provider
        gate = threading.Event()
        entered = {"first": True}

        def slow(texts):
            model = provider._model  # 模拟 _encode_sync 开头先取局部引用
            if model is None:
                raise ValueError("本地 BGE provider 已关闭，拒绝编码")
            if entered["first"]:
                entered["first"] = False
                gate.wait(timeout=10)  # 模拟 CPU 推理进行中
            output = model.encode(
                texts, batch_size=len(texts), show_progress_bar=False
            )
            return [list(map(float, row)) for row in output]

        provider._encode_sync = slow  # type: ignore[method-assign]
        task = asyncio.create_task(provider.embed_query("皮影戏影人"))
        await asyncio.sleep(0.2)  # to_thread 提交并进入 slow（gate 等待中）
        close_started = time.perf_counter()
        provider.close()
        assert time.perf_counter() - close_started < 5  # close 不阻塞
        gate.set()
        vector = await task  # 进行中编码完成，正常返回
        assert len(vector) == _BGE_DIM
        assert all(v == v for v in vector)  # 有限值
        with pytest.raises(ValueError, match="已关闭"):
            await provider.embed_query("皮影戏影人")
        provider.close()

    async def test_close_vs_pending_request_is_safe(self, cheap_provider):
        """close 与待处理请求竞争：结果要么正常向量要么固定"已关闭"
        ValueError；无未回收异常/悬空 task。"""
        provider = cheap_provider
        try:
            loop = asyncio.get_running_loop()
            leaked: list[dict] = []
            handler = loop.get_exception_handler()

            def watching(loop_, context):
                leaked.append(context)
                if handler is not None:
                    handler(loop_, context)

            loop.set_exception_handler(watching)
            task = asyncio.create_task(provider.embed_query("皮影戏影人"))
            provider.close()  # 紧跟提交：竞争窗口
            try:
                vector = await task
                assert len(vector) == _BGE_DIM  # 分支一：线程先读到模型
            except ValueError as exc:  # 分支二：线程读到已关闭
                assert "已关闭" in str(exc)
            assert leaked == [], f"事件循环异常处理器被触发: {leaked}"
            with pytest.raises(ValueError, match="已关闭"):
                await provider.embed_query("皮影戏影人")
        finally:
            provider.close()

    async def test_encode_failure_message_sanitized(self, bge):
        """编码异常不泄露内部路径/模型细节/traceback 文本。"""
        model = bge._model
        original = model.encode

        def boom(texts, **kwargs):
            raise RuntimeError(
                "cuda error at /tmp/secret-model-path; traceback internals"
            )

        model.encode = boom  # type: ignore[method-assign]
        try:
            with pytest.raises(ValueError) as exc_info:
                await bge.embed_query("皮影戏")
        finally:
            del model.encode  # 恢复真实方法，保护共享 fixture
        message = str(exc_info.value)
        assert "/tmp" not in message
        assert "secret-model-path" not in message
        assert "traceback internals" not in message
        assert "RuntimeError" not in message
