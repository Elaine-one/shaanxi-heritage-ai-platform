# -*- coding: utf-8 -*-
"""C71 小规模真实验证的额度准入（不是通用计费平台）。

三个数字必须分别明确，不允许混写：

- ``historical_tokens``：隔离库已发生的**保守**累计（settled 实际 +
  unknown 预留）；其中只有 settled/exceeded 是供应方确认用量；
- ``authorized_additional_tokens``：用户本轮明确授权的**新增**额度；
- ``absolute_cap = historical_tokens + authorized_additional_tokens``。

准入规则：只有 ``remaining >= run_budget + overshoot_margin`` 才允许启动
Run。Run 内部的主模型、provider 重试和有限审阅共用同一 TaskPolicy 累计
预算（本模块不另开账本）；剩余额度不足时拒绝启动、拒绝冷却重试、拒绝
重新开始，不自动重置任何数字。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    "AuthorizationError",
    "AuthorizationRecord",
    "QuotaStop",
    "SpendBreakdown",
    "SpendQuota",
    "authorization_lock",
    "create_authorization",
    "execution_evidence_paths",
    "load_authorization",
    "quota_from_authorization",
    "safe_token",
    "summarize_receipts",
]

#: 单次模型调用实际用量可能略超预扣（provider usage 对拍失败会硬停）；
#: 准入时为这一步留出余量，避免"刚好等于额度"时被判超支。
DEFAULT_OVERSHOOT_MARGIN_TOKENS = 16_384


class QuotaStop(RuntimeError):
    """额度边界：不得再启动 Run、重试或重新开始。"""


@dataclass(frozen=True)
class SpendBreakdown:
    confirmed_tokens: int = 0
    unknown_reserved_tokens: int = 0

    @property
    def conservative_total(self) -> int:
        return self.confirmed_tokens + self.unknown_reserved_tokens


def summarize_receipts(rows) -> SpendBreakdown:
    """按 call_id 取终态凭据汇总（含 ``review:*`` 审阅与 provider 重试）。

    ``rows`` 为 ``(run_id, payload)``；payload 是 ``model_usage`` 事件体。
    同一 call_id 的 reserved 后跟 settled/exceeded 时只算终态一次；失败/
    缺 usage 的预留在 unknown 中保留（保守口径）。这不是新账本，只是把
    已有事件按同一口径重新求和。
    """
    per_call: dict[tuple, tuple[str, int]] = {}
    for run_id, payload in rows:
        data = json.loads(payload) if isinstance(payload, str) else dict(payload or {})
        phase = str(data.get("phase") or "").split(":")[-1]
        if phase not in ("reserved", "settled", "unknown", "exceeded"):
            continue
        key = (run_id, data.get("call_id") or f"{data.get('phase')}:{len(per_call)}",
               str(data.get("phase") or "").startswith("review:"))
        if phase in ("settled", "exceeded"):
            per_call[key] = ("confirmed", int(data.get("actual_tokens") or 0))
        elif key not in per_call:
            per_call[key] = ("unknown", int(data.get("reserved_tokens") or 0))
    confirmed = sum(value for kind, value in per_call.values() if kind == "confirmed")
    unknown = sum(value for kind, value in per_call.values() if kind == "unknown")
    return SpendBreakdown(confirmed_tokens=confirmed, unknown_reserved_tokens=unknown)


@dataclass
class SpendQuota:
    historical_tokens: int
    authorized_additional_tokens: int
    overshoot_margin_tokens: int = DEFAULT_OVERSHOOT_MARGIN_TOKENS
    stopped: bool = field(default=False, init=False)
    stop_reason: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        for name in ("historical_tokens", "authorized_additional_tokens",
                     "overshoot_margin_tokens"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} 必须是非负整数")

    @property
    def absolute_cap(self) -> int:
        return self.historical_tokens + self.authorized_additional_tokens

    def remaining(self, breakdown: SpendBreakdown) -> int:
        return max(0, self.absolute_cap - breakdown.conservative_total)

    def admit(self, *, breakdown: SpendBreakdown, run_budget_tokens: int) -> dict:
        """启动 Run 前的准入；不足则抛出且永久停止，不自动重试/重置。"""
        if self.stopped:
            raise QuotaStop(f"额度已停止：{self.stop_reason}")
        if isinstance(run_budget_tokens, bool) or run_budget_tokens <= 0:
            raise ValueError("run_budget_tokens 必须为正整数")
        remaining = self.remaining(breakdown)
        required = run_budget_tokens + self.overshoot_margin_tokens
        if remaining < required:
            self.stop("insufficient_remaining")
            raise QuotaStop(
                f"剩余额度 {remaining} 不足以覆盖 Run 预算 {run_budget_tokens} "
                f"+ 余量 {self.overshoot_margin_tokens}")
        return self.report(breakdown)

    def observe(self, *, breakdown: SpendBreakdown) -> None:
        """运行中/运行后观察；达到绝对上限即停止（在途预留同样计入）。"""
        if breakdown.conservative_total >= self.absolute_cap:
            self.stop("absolute_cap_reached")

    def stop(self, reason: str) -> None:
        if not self.stopped:
            self.stopped = True
            self.stop_reason = reason

    def may_start_run(self) -> bool:
        return not self.stopped

    def may_retry(self) -> bool:
        return not self.stopped

    def report(self, breakdown: SpendBreakdown) -> dict:
        return {
            "historical_tokens": self.historical_tokens,
            "authorized_additional_tokens": self.authorized_additional_tokens,
            "absolute_cap_tokens": self.absolute_cap,
            "confirmed_tokens": breakdown.confirmed_tokens,
            "unknown_reserved_tokens": breakdown.unknown_reserved_tokens,
            "spent_conservative_tokens": breakdown.conservative_total,
            "remaining_tokens": self.remaining(breakdown),
            "overshoot_margin_tokens": self.overshoot_margin_tokens,
            "stopped": self.stopped,
            "stop_reason": self.stop_reason,
        }


# ── 固定授权记录（2026-10-25）──────────────────────────────────────────────
#
# 缺陷：历史基线若在每次启动时取“最新累计”，同一新增授权在重启/切换脚本
# 后会被重复叠加（消耗 200k 重启后又得到完整新增额度）。授权一旦生效，
# 历史基线与绝对上限必须固定；最新账本只用于算剩余。


class AuthorizationError(RuntimeError):
    """授权缺失、记录冲突、实例占用或基线不成立：不得启动真实 Run。"""


@dataclass(frozen=True)
class AuthorizationRecord:
    authorization_id: str
    historical_baseline_tokens: int
    additional_tokens: int
    absolute_cap_tokens: int
    created_at: str
    schema: int = 1

    @property
    def token_budget(self) -> int:
        return self.additional_tokens

    @classmethod
    def from_dict(cls, data: dict) -> "AuthorizationRecord":
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise AuthorizationError("授权记录格式不受支持")
        authorization_id = str(data.get("authorization_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", authorization_id):
            raise AuthorizationError("授权标识不合法")
        numbers = {}
        for name in ("historical_baseline_tokens", "additional_tokens", "absolute_cap_tokens"):
            value = data.get(name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AuthorizationError(f"授权记录字段不合法: {name}")
            numbers[name] = value
        if numbers["additional_tokens"] <= 0:
            raise AuthorizationError("新增额度必须为正整数")
        if numbers["absolute_cap_tokens"] != (numbers["historical_baseline_tokens"]
                                              + numbers["additional_tokens"]):
            raise AuthorizationError("授权记录上限与基线/新增额度不一致")
        return cls(authorization_id=authorization_id, created_at=str(data.get("created_at") or ""),
                   **numbers)

    def to_dict(self) -> dict:
        return {
            "schema": self.schema,
            "authorization_id": self.authorization_id,
            "historical_baseline_tokens": self.historical_baseline_tokens,
            "additional_tokens": self.additional_tokens,
            "absolute_cap_tokens": self.absolute_cap_tokens,
            "created_at": self.created_at,
        }


def load_authorization(path) -> AuthorizationRecord:
    path = Path(path)
    if not path.exists():
        raise AuthorizationError("未找到固定授权记录：拒绝启动真实 Run")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthorizationError("授权记录不可读") from exc
    return AuthorizationRecord.from_dict(data)


def create_authorization(path, *, authorization_id: str, historical_baseline_tokens: int,
                         additional_tokens: int, measured_spend_tokens: int) -> AuthorizationRecord:
    """由授权动作一次性写入；重复写入相同记录幂等，任何差异都视为冲突。"""
    path = Path(path)
    for name, value in (("historical_baseline_tokens", historical_baseline_tokens),
                        ("additional_tokens", additional_tokens),
                        ("measured_spend_tokens", measured_spend_tokens)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise AuthorizationError(f"{name} 必须是非负整数")
    if additional_tokens <= 0:
        raise AuthorizationError("新增额度必须为正整数")
    if measured_spend_tokens < historical_baseline_tokens:
        raise AuthorizationError("实测累计低于授权基线：拒绝高估剩余额度")
    record = AuthorizationRecord(
        authorization_id=authorization_id,
        historical_baseline_tokens=historical_baseline_tokens,
        additional_tokens=additional_tokens,
        absolute_cap_tokens=historical_baseline_tokens + additional_tokens,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    payload = json.dumps(record.to_dict(), ensure_ascii=False, indent=1) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        existing = load_authorization(path)
        same = (existing.schema, existing.authorization_id,
                existing.historical_baseline_tokens, existing.additional_tokens,
                existing.absolute_cap_tokens)
        if same != (record.schema, record.authorization_id,
                    record.historical_baseline_tokens, record.additional_tokens,
                    record.absolute_cap_tokens):
            raise AuthorizationError("授权记录已存在且与本轮参数冲突") from None
        return existing
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    return record


def quota_from_authorization(record: AuthorizationRecord, *,
                             overshoot_margin_tokens: int = DEFAULT_OVERSHOOT_MARGIN_TOKENS) -> SpendQuota:
    """用**固定**历史基线构造额度；最新账本只在 remaining() 里参与计算。"""
    return SpendQuota(historical_tokens=record.historical_baseline_tokens,
                      authorized_additional_tokens=record.additional_tokens,
                      overshoot_margin_tokens=overshoot_margin_tokens)


def safe_token(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-")
    return cleaned[:64] or "authorization"


def execution_evidence_paths(directory, authorization_id: str) -> dict:
    """每次执行的独立证据路径（不覆盖历史 summary）。"""
    directory = Path(directory)
    tag = (time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-"
           + safe_token(authorization_id) + "-" + uuid.uuid4().hex[:6])
    return {"tag": tag, "summary": directory / f"c71-live-{tag}.summary.json"}


def _pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not process:
            return False
        ctypes.windll.kernel32.CloseHandle(process)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextmanager
def authorization_lock(path, *, authorization_id: str, script_name: str):
    """同一授权只允许一个执行实例；持有者进程存活时第二个实例被拒绝。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"authorization_id": authorization_id, "pid": os.getpid(),
                          "script": script_name,
                          "started_at": datetime.now(timezone.utc).isoformat()},
                         ensure_ascii=False)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            holder = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise AuthorizationError("授权锁不可读：拒绝并发启动") from None
        if holder.get("authorization_id") != authorization_id:
            raise AuthorizationError("授权锁属于另一个授权：拒绝启动")
        pid = holder.get("pid")
        if _pid_alive(pid):
            raise AuthorizationError(f"另一个执行实例正在使用该授权 (pid={pid})")
        # 持有者已退出：接管遗留锁（同一次授权，不重算额度）。
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise AuthorizationError("另一个执行实例刚刚取得该授权") from None
    try:
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        yield
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
