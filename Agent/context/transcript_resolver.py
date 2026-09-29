# -*- coding: utf-8 -*-
"""Transcript 内容解析边界实现（B07-C4 修正批次；正式规格 §7.1）。

:class:`OwnerBoundTranscriptResolver` 是 :class:`TranscriptContextResolver`
协议的 canonical 实现：根据已验证的 thread_id、actor_user_id 与显式
``MessageReference`` 列表，从 Transcript owner（``TranscriptRepository``）
只读取得允许进入本次模型上下文的消息正文投影。

边界（不得违反）：
- 显式构造注入（thread_repo + transcript_repo），禁止全局单例/ContextVar/
  隐式 import 旧 Agent、旧 memory、旧 conversation service；
- 只解析显式传入的 references，禁止按 Thread 全量读取后自行选取窗口；
- 读取必须精确（B07-C4.1）：只经 ``get_messages_by_ids`` 按显式 ID 集合
  取数，**禁止调用仓储的按 Thread 全量列表读取接口后在本进程内存过滤**；
- 读取前校验：全部引用同 Thread、无重复、Thread 存在、actor 与 owner
  （``ThreadMetadata.user_id``）一致、Thread 未删除；跨 Thread/跨 owner/
  伪造/不存在引用一律 fail-closed；
- 返回顺序与 references 一一对应（按引用重排，不依赖仓储返回顺序）；
  重复/缺失/非法结构 fail-closed，不静默降级；
- 所有失败统一抛 :class:`TranscriptResolutionError`（固定文案，不泄露
  受保护 ID 或正文）；正文的唯一真相源仍是 TranscriptRepository，本
  模块不复制、不缓存、不持久化任何对话正文。
"""

from __future__ import annotations

from typing import Any, Sequence

from pydantic import ValidationError

from Agent.core.contracts import (
    MessageReference,
    ResolvedTranscriptMessage,
    ThreadStatus,
    TranscriptContextResolver,
    TranscriptResolutionError,
)

__all__ = ["OwnerBoundTranscriptResolver"]


class OwnerBoundTranscriptResolver:
    """owner 绑定的 Transcript 内容解析器（structural typing 注入仓储）。

    ``thread_repo``/``transcript_repo`` 只要求满足 ``ThreadRepository`` /
    ``TranscriptRepository`` 协议（``get`` / ``get_messages_by_ids``）；
    内存与 MySQL 双实现同型，可互换注入。本类不持有、不复制任何对话正文。
    """

    def __init__(self, *, thread_repo: Any, transcript_repo: Any) -> None:
        self._thread_repo = thread_repo
        self._transcript_repo = transcript_repo

    def resolve(
        self,
        *,
        thread_id: str,
        actor_user_id: str,
        references: Sequence[MessageReference],
    ) -> list[ResolvedTranscriptMessage]:
        """按引用顺序只读解析显式消息正文（fail-closed 语义见模块文档）。"""
        refs = list(references)
        if not refs:
            return []
        if not actor_user_id:
            raise TranscriptResolutionError(
                "transcript 窗口解析缺少 actor 身份，已拒绝"
            )

        # 1) 引用必须全部属于当前 Thread，且无重复（顺序保留）。
        seen: set[str] = set()
        for ref in refs:
            if not isinstance(ref, MessageReference) or ref.thread_id != thread_id:
                raise TranscriptResolutionError(
                    "transcript 窗口引用与当前 Thread 不一致，已拒绝"
                )
            if ref.message_id in seen:
                raise TranscriptResolutionError(
                    "transcript 窗口引用存在重复，已拒绝"
                )
            seen.add(ref.message_id)

        # 2) owner 校验：Thread 存在、actor 即 owner、未删除。
        try:
            metadata = self._thread_repo.get(thread_id)
        except TranscriptResolutionError:
            raise
        except Exception as exc:  # noqa: BLE001 — owner 仓储故障统一 fail-closed
            raise TranscriptResolutionError(
                "transcript 窗口 owner 校验失败，已拒绝"
            ) from exc
        if metadata is None:
            raise TranscriptResolutionError("transcript 窗口所属 Thread 不存在")
        if metadata.user_id != actor_user_id:
            raise TranscriptResolutionError(
                "transcript 窗口所属 Thread 与请求 actor 不一致，已拒绝"
            )
        if metadata.status == ThreadStatus.DELETED:
            raise TranscriptResolutionError(
                "transcript 窗口所属 Thread 已删除，已拒绝"
            )

        # 3) 精确读取（B07-C4.1）：只按显式引用 ID 集合取数（refs 已校验
        #    同 Thread 且无重复，按引用顺序传递保证对 owner 的请求确定性），
        #    不全量读取本 Thread；结果按引用顺序重排，不依赖仓储返回顺序。
        try:
            stored = list(self._transcript_repo.get_messages_by_ids(
                thread_id, [ref.message_id for ref in refs]
            ))
        except Exception as exc:  # noqa: BLE001
            raise TranscriptResolutionError(
                "transcript 窗口内容读取失败，已拒绝"
            ) from exc

        index: dict[str, Any] = {}
        for message in stored:
            if message.message_id in index:
                # 仓储完整性破坏（同 Thread message_id 重复）按 fail-closed。
                raise TranscriptResolutionError(
                    "transcript 窗口内容状态非法，已拒绝"
                )
            index[message.message_id] = message

        resolved: list[ResolvedTranscriptMessage] = []
        for ref in refs:
            message = index.get(ref.message_id)
            if message is None or message.thread_id != thread_id:
                raise TranscriptResolutionError(
                    "transcript 窗口引用无法解析为已授权消息，已拒绝"
                )
            if message.content is None:
                # canonical Harness 只写入带正文的 user/assistant 消息；
                # 无正文消息（仅结构化内容）没有可安全投影的文本，拒绝。
                raise TranscriptResolutionError(
                    "transcript 窗口引用缺少可投影正文，已拒绝"
                )
            try:
                resolved.append(
                    ResolvedTranscriptMessage(
                        message_id=message.message_id,
                        role=message.role.value,
                        sequence=message.sequence,
                        content=message.content,
                    )
                )
            except ValidationError as exc:
                raise TranscriptResolutionError(
                    "transcript 窗口内容投影非法，已拒绝"
                ) from exc
        return resolved
