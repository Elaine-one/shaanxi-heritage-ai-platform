# -*- coding: utf-8 -*-
"""本地 BGE 语义嵌入 provider（B07-C5.2；用户选型 BAAI/bge-small-zh）。

首个通过 ``production_semantic_embedding`` 生产标记的真实语义嵌入实现：

- **模型来源**：仓库内本地模型目录（用户已决定第一版采用本地
  ``bge-small-zh``；MIT 许可，允许商用）。路径必须显式配置，本模块不猜测
  默认路径、不下载、不联网。
- **离线与安全边界**：构造时以 ``local_files_only=True`` + ``device="cpu"``
  加载，禁止远程代码执行（``BertTokenizer``/``BertModel`` 为标准实现，
  不需要也不允许 ``trust_remote_code``）；禁用进度条输出。依赖缺失、路径
  非法、模型文件缺失/损坏、加载失败、维度非法一律构造期 fail-closed
  （``ValueError``）——失败则不存在实例，生产标记无从生效。
- **确定性**：``embed_documents`` 逐条编码（与 ``embed_query`` 同路径），
  同一文本任何调用方式下得到逐位一致向量；同步 CPU 推理实际经
  ``await asyncio.to_thread(...)`` 在工作线程执行（不占事件循环线程），
  并由实例级 ``asyncio.Lock`` 串行化——同一 ``SentenceTransformer`` 不被
  并发调用，事件循环在编码期间可正常调度其他协程（SSE/取消/并发请求
  不被 CPU 推理阻塞）。编码异常包装为不含内部路径/模型细节/traceback
  文本的固定文案 ``ValueError``。
- **生命周期与 close 竞争语义**：``close()`` 立即生效于**后续**编码请求
  （fail-closed 拒绝）；已经开始的编码持有模型局部引用，自然完成并正常
  返回结果（不做中断、不产生未回收 task 或未取回异常——所有编码均经
  ``await`` 取回）。``close()`` 不获取编码锁（无死锁面）。
- **查询指令边界（如实声明）**：本模型为 bge-small-zh（非 v1.5），官方
  建议检索类短查询加指令前缀可小幅提升召回；第一版接线**不加指令**
  （query 语义与正式规格 §7.3"query 仅由 user_input 构成"严格一致），
  synthetic 语料验证排序成立；指令开关属后续优化范围。
- **生命周期**：实例由组合根工厂/测试显式构造并长期持有（模型仅加载一次，
  不逐 query 重载）；无全局单例；``close()`` 显式释放（关闭后调用编码
  fail-closed）。
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Sequence

__all__ = ["LocalBgeEmbeddingProvider"]

#: 构造期要求存在的最小模型文件集（缺失即 fail-closed）。
_REQUIRED_MODEL_FILES = ("config.json", "model.safetensors", "tokenizer.json")

#: 构造期冒烟验证文本（验证"加载成功且可生成合法向量"）。
_SMOKE_TEXT = "知识检索嵌入加载验证"


class LocalBgeEmbeddingProvider:
    """本地 BGE 嵌入 provider（生产实现；``production_semantic_embedding``）。

    Args:
        model_path: 本地模型目录（如仓库内 ``Agent/data/models/bge-small-zh``）。
            必须存在且包含 ``config.json`` / ``model.safetensors`` /
            ``tokenizer.json``；不满足即构造期 ``ValueError``。

    生产可用性声明（B07-C5.1 标记协议）：类级 ``True``，且仅当构造成功
    （真实本地模型加载 + 冒烟编码验证通过）后实例才存在。
    """

    #: 生产级语义嵌入声明（capability 校验依据；构造失败则无实例）。
    production_semantic_embedding = True

    def __init__(self, model_path: str | Path) -> None:
        raw_path = str(model_path or "").strip()
        if not raw_path:
            raise ValueError("本地 BGE 模型路径不得为空（HERITAGE_KB_EMBEDDING_MODEL_PATH）")
        path = Path(raw_path).expanduser()
        if not path.exists() or not path.is_dir():
            raise ValueError(f"本地 BGE 模型路径不存在或不是目录: {path}")
        missing = [name for name in _REQUIRED_MODEL_FILES if not (path / name).is_file()]
        if missing:
            raise ValueError(f"本地 BGE 模型文件不完整，缺少: {','.join(missing)}")

        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:  # 依赖缺失 fail-closed，不回退任何替身
            raise ValueError(
                "sentence-transformers 依赖不可用，无法加载本地 BGE 模型"
            ) from exc

        try:
            model = SentenceTransformer(
                str(path), local_files_only=True, device="cpu"
            )
        except Exception as exc:
            raise ValueError(f"本地 BGE 模型加载失败: {exc}") from exc

        dim = model.get_sentence_embedding_dimension()
        if not isinstance(dim, int) or dim < 1:
            model = None
            raise ValueError(f"本地 BGE 模型维度非法: {dim}")
        self._dim = dim
        self._model = model
        self._encode_lock = asyncio.Lock()

        # 冒烟验证：加载成功且可生成合法向量（维度/有限值/非零）——失败即
        # 整体构造失败，生产标记无从生效。
        try:
            vector = self._encode_sync([_SMOKE_TEXT])[0]
        except ValueError:
            raise
        except Exception as exc:
            self._model = None
            raise ValueError(f"本地 BGE 模型冒烟编码失败: {exc}") from exc
        if len(vector) != self._dim or not all(math.isfinite(v) for v in vector):
            self._model = None
            raise ValueError("本地 BGE 模型冒烟编码向量非法（维度/有限值校验未通过）")
        if not any(v != 0.0 for v in vector):
            self._model = None
            raise ValueError("本地 BGE 模型冒烟编码向量为全零，拒绝装配")

    @property
    def dim(self) -> int:
        """嵌入维度（bge-small-zh 为 512）。"""
        return self._dim

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """批量嵌入：逐条编码（与单条同路径，保证逐位确定性）。

        每条经 ``await asyncio.to_thread`` 在工作线程执行，持锁期间事件
        循环不被 CPU 推理阻塞。
        """
        texts = list(texts)
        if not texts:
            return []
        async with self._encode_lock:
            vectors: list[list[float]] = []
            for text in texts:
                vectors.extend(
                    await asyncio.to_thread(
                        self._encode_sync, [self._validated(text)]
                    )
                )
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """单条查询嵌入（不加指令；与语料编码同路径）。"""
        async with self._encode_lock:
            return (
                await asyncio.to_thread(
                    self._encode_sync, [self._validated(text)]
                )
            )[0]

    def close(self) -> None:
        """显式释放模型引用（测试/组合根生命周期管理用）。"""
        self._model = None

    def _validated(self, text: object) -> str:
        if not isinstance(text, str):
            raise ValueError("嵌入输入必须为字符串")
        if not text.strip():
            raise ValueError("嵌入输入不得为空或纯空白文本")
        return text

    def _encode_sync(self, texts: list[str]) -> list[list[float]]:
        model = self._model
        if model is None:
            raise ValueError("本地 BGE provider 已关闭，拒绝编码")
        try:
            output = model.encode(
                texts, batch_size=len(texts), show_progress_bar=False
            )
        except Exception as exc:  # 编码失败不泄露内部路径/模型细节/traceback 文本
            raise ValueError("本地 BGE 编码失败，输入已被安全拒绝") from exc
        return [list(map(float, row)) for row in output]
