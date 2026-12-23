# -*- coding: utf-8 -*-
"""测试用报告对象存储：跨进程共享的目录后端。

生产报告正文由 MinIO 保存，同一对象键可被不同 worker 读取。集成测试中的
子进程无法共享 ``InMemoryReportObjectStore``，因此用目录文件模拟这一跨进程
契约；读写语义与 MinIO 适配器保持一致（不存在时抛 ``ObjectNotFound``）。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from threading import Lock
from uuid import uuid4

from Agent.infrastructure.object_store import ObjectNotFound


class DirectoryReportObjectStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()
        return self.root / f"{digest}.bin"

    def put(self, key: str, data: bytes, *,
            content_type: str = "text/html; charset=utf-8") -> None:
        target = self._path(key)
        temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid4().hex}.tmp")
        with self._lock:
            temp.write_bytes(bytes(data))
            os.replace(temp, target)

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def get(self, key: str) -> bytes:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError:
            raise ObjectNotFound("对象不存在") from None
