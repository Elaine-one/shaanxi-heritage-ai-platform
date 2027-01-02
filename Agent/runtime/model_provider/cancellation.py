# -*- coding: utf-8 -*-
"""取消感知等待（provider 调用可阻塞数十秒）。

自 ``Agent/runtime/model_provider.py`` 取消感知等待段原样迁移。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from typing import Any, Callable

from Agent.core.contracts import ErrorCode, HarnessRuntimeError

__all__ = [
    "await_cancellable",
    "sleep_cancellable",
    "iter_cancellable",
]

_CANCEL_POLL_SECONDS = 0.2
# 轮询间隔之外再对 is_cancelled 回调做短 TTL 节流：persistent harness 的
# 跨实例取消检查会同步回读 MySQL，模型等待期间不能每 0.2s 查库。
_CANCEL_CHECK_TTL_SECONDS = 0.5


def _throttled_cancel_check(is_cancelled):
    if not callable(is_cancelled):
        return None
    last_checked = -1.0
    last_value = False

    def check() -> bool:
        nonlocal last_checked, last_value
        now = time.monotonic()
        if last_checked >= 0.0 and now - last_checked < _CANCEL_CHECK_TTL_SECONDS:
            return last_value
        last_checked = now
        last_value = bool(is_cancelled())
        return last_value

    return check


def _raise_if_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    if callable(is_cancelled) and is_cancelled():
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_CANCELLED, message="模型调用已取消")


async def _cancel_task_and_wait(task: "asyncio.Future[Any]") -> None:
    if not task.done():
        task.cancel()
    pending_cancel: asyncio.CancelledError | None = None
    try:
        await asyncio.wait({task}, timeout=1.0)
    except asyncio.CancelledError as exc:
        # 等待清理期间调用方自身被取消（二次取消/关服）：不能吞掉，
        # 完成对子任务的回收后继续向上传播。
        pending_cancel = exc
    except BaseException:
        pass
    if task.done() and not task.cancelled():
        try:
            task.exception()
        except BaseException:
            pass
    elif not task.done():
        logging.getLogger(__name__).warning(
            "取消上游模型任务后 1s 内未收敛，任务将继续在后台收尾")
    if pending_cancel is not None:
        raise pending_cancel


async def await_cancellable(awaitable, is_cancelled):
    """等待一次可能阻塞的 provider 调用，同时响应 Run 协作式取消。

    上游 HTTP 请求可能长时间无响应；取消请求到达时不能等它自然返回。
    轮询间隔只决定取消收敛延迟，不改变调用本身的超时/重试语义。
    """
    if not callable(is_cancelled):
        return await awaitable
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if is_cancelled():
                await _cancel_task_and_wait(task)
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED, message="模型调用已取消")
            done, _ = await asyncio.wait({task}, timeout=_CANCEL_POLL_SECONDS)
            if task in done:
                return task.result()
    except BaseException:
        if not task.done():
            await _cancel_task_and_wait(task)
        raise


async def sleep_cancellable(seconds: float, is_cancelled) -> None:
    if not callable(is_cancelled):
        await asyncio.sleep(seconds)
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(seconds))
    while True:
        _raise_if_cancelled(is_cancelled)
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, _CANCEL_POLL_SECONDS))


async def iter_cancellable(events: AsyncIterator[Any], is_cancelled):
    """把流式事件消费变为可取消：provider 长时间不产帧时也能收敛。"""
    if not callable(is_cancelled):
        async for event in events:
            yield event
        return
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=64)

    async def _pump() -> None:
        iterator = events.__aiter__()
        try:
            while True:
                try:
                    event = await iterator.__anext__()
                except StopAsyncIteration:
                    await queue.put(("end", None))
                    return
                await queue.put(("event", event))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 — 原样转交消费侧
            try:
                await queue.put(("error", exc))
            except BaseException:
                pass
        finally:
            aclose = getattr(iterator, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except BaseException:
                    pass

    pump = asyncio.ensure_future(_pump())
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(
                    queue.get(), timeout=_CANCEL_POLL_SECONDS)
            except asyncio.TimeoutError:
                _raise_if_cancelled(is_cancelled)
                continue
            if kind == "event":
                yield payload
            elif kind == "error":
                raise payload
            else:
                return
    finally:
        await _cancel_task_and_wait(pump)
