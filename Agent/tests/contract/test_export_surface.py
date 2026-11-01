# -*- coding: utf-8 -*-
"""导出面完整性守卫（B07 结构批次）。

``Agent.runtime`` 自本批次起改为惰性 ``__getattr__`` 导出：未登记的名字
从「包导入期的 ImportError」变为「访问时的 AttributeError」。为避免惰性化
把问题推迟到请求期，本守卫遍历各包 ``__all__`` 逐个取值，缺名即红。

同时守卫惰性表与 ``__all__`` 的一致性（登记不全或多余登记都算缺陷）。
"""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

GUARDED_MODULES = (
    "Agent.core.contracts",
    "Agent.runtime",
    "Agent.runtime.loop",
)


@pytest.mark.parametrize("module_path", GUARDED_MODULES)
def test_all_names_resolve(module_path: str) -> None:
    """``__all__`` 中每个名字都必须能解析（惰性导出的核心守卫）。"""
    module = importlib.import_module(module_path)
    unresolved = [name for name in module.__all__ if not hasattr(module, name)]
    assert not unresolved, f"{module_path}.__all__ 中无法解析: {unresolved}"


@pytest.mark.parametrize("module_path", GUARDED_MODULES)
def test_all_names_sorted_unique(module_path: str) -> None:
    """``__all__`` 不得有重复项（重复会在文档与星号导入中产生噪声）。"""
    module = importlib.import_module(module_path)
    names = list(module.__all__)
    assert len(names) == len(set(names)), f"{module_path}.__all__ 存在重复项"


@pytest.mark.slow
@pytest.mark.parametrize("module_path", (
    "Agent.runtime.model_provider",
    "Agent.runtime.loop.controlled_model_stage",
    "Agent.runtime.loop",
    "Agent.runtime",
    "Agent.bootstrap.composition",
))
def test_module_survives_being_imported_first(module_path: str) -> None:
    """每个模块都必须能被**首导入**：进程内的导入顺序会掩盖循环导入。

    ``Agent.runtime.model_provider`` 曾因 ``loop`` 包的急切再导出成环——
    ``model_provider`` 需要叶子模块 ``loop.model_history``，触发 ``loop`` 包
    初始化，而包初始化又回头导入 ``model_provider``。该环只在它作为首个
    runtime 子模块导入时暴露；pytest 按目录收集时被先行模块掩盖，单跑某些
    测试文件却会整套收集失败。故用全新解释器逐个探针，与收集顺序无关。
    """
    result = subprocess.run(
        [sys.executable, "-c", f"import {module_path}"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, (
        f"{module_path} 无法作为首个模块导入（循环导入或导入期副作用）：\n{result.stderr}"
    )


def test_runtime_lazy_table_covers_all() -> None:
    """runtime 惰性表与 ``__all__`` 必须互为子集（不多登记、不漏登记）。"""
    runtime = importlib.import_module("Agent.runtime")
    lazy_names = set(runtime._LAZY_EXPORTS)
    exported = set(runtime.__all__)
    assert exported == lazy_names, (
        f"仅登记未导出: {sorted(lazy_names - exported)}；"
        f"仅导出未登记: {sorted(exported - lazy_names)}"
    )
