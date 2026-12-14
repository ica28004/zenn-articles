"""Generic single-slot GPU/VRAM exclusive lock and state manager.

記事との対応（vram_exclusive_guard.md）:
- 2-1 排他フローと実装ポイント:
  - Python 標準ライブラリのみで先着 1 枠・競合時即 409（Fail-Fast）を実装
  - 単一プロセス前提（threading.Lock）。別プロセス／複数ワーカーは対象外
  - run_id 照合と finally 解放で誤解放・デッドロックを防止
- 2-2 初回 import torch（21.36 秒）の回避:
  - default_cleanup_vram() で sys.modules.get("torch") を参照し未読込時の遅延を回避
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import gc
import sys
import threading
import time
from typing import Any, Literal
import uuid

# 記事 2-1: 許可する排他モード（これ以外は ValueError で弾く）
ALLOWED_MODES: tuple[str, ...] = ("inference", "training", "swap")
Outcome = Literal["ok", "conflict", "error_released"]


def _now_iso_ms() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


# 記事 2-2: 遅延 import torch（手元実測で初回コールド 21.36 秒）を踏まないよう、
# すでにプロセスへ読み込み済みのときだけ torch.cuda.empty_cache() を呼ぶ。
# ※ 記事 2-1 / 4-2 の通り、呼び出し側に CUDA テンソル参照が残ったままだと VRAM は下がらないため、
#   実モデルやテンソルは呼び出し側で参照破棄（del や関数脱出）してから解放へ入る必要がある。
def default_cleanup_vram() -> None:
    """Trigger Python GC and release CUDA cache if PyTorch is already loaded."""
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()


class ResourceBusyError(RuntimeError):
    """Raised when an exclusive GPU/VRAM slot is already occupied."""

    def __init__(
        self,
        *,
        requested_mode: str,
        active_mode: str,
        active_run_id: str,
        active_since: str,
        detail: str,
    ) -> None:
        super().__init__(detail)
        self.requested_mode = requested_mode
        self.active_mode = active_mode
        self.active_run_id = active_run_id
        self.active_since = active_since
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {
            "detail": self.detail,
            "requested_mode": self.requested_mode,
            "active_mode": self.active_mode,
            "active_run_id": self.active_run_id,
            "active_since": self.active_since,
        }


@dataclass(frozen=True)
class Lease:
    """Represents an acquired exclusive execution lease."""

    run_id: str
    mode: str
    request_id: str
    acquired_at: str
    started_monotonic: float


@dataclass(frozen=True)
class EventRecord:
    """Structured audit log entry for lock acquisition, conflict, or release."""

    timestamp: str
    request_id: str
    run_id: str
    mode: str
    status_code: int
    outcome: Outcome
    hold_ms: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "request_id": self.request_id,
            "run_id": self.run_id,
            "mode": self.mode,
            "status_code": self.status_code,
            "outcome": self.outcome,
            "hold_ms": self.hold_ms,
            "detail": self.detail,
        }


class GpuExclusiveGuard:
    """Thread-safe single-slot exclusive lock with cleanup hook and audit history."""

    def __init__(
        self,
        *,
        cleanup_hook: Callable[[], None] | None = None,
        max_events: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._cleanup_hook = cleanup_hook if cleanup_hook is not None else default_cleanup_vram
        self._active_lease: Lease | None = None
        self._counters: dict[str, int] = {
            "ok": 0,
            "conflict": 0,
            "error_released": 0,
            "cleanup_calls": 0,
        }
        self._events: deque[EventRecord] = deque(maxlen=max_events)

    def acquire(self, mode: str, *, request_id: str | None = None) -> Lease:
        """Acquire the exclusive slot or raise ResourceBusyError on contention."""
        if mode not in ALLOWED_MODES:
            raise ValueError(f"Unsupported mode: {mode!r}. Expected one of {ALLOWED_MODES}.")

        req_id = request_id or f"req-{uuid.uuid4().hex[:8]}"
        now_iso = _now_iso_ms()

        # 記事 2-1: 空き確認と Lease 確保を同一 Lock 内に閉じ込め、同時突入でも勝者を 1 件に限定
        with self._lock:
            if self._active_lease is not None:
                # 記事 1 / 2-1: 使用中はキュー待機せず即座に ResourceBusyError（HTTP 409）を送出
                active = self._active_lease
                self._counters["conflict"] += 1
                detail = (
                    f"Resource busy: active_mode={active.mode} "
                    f"(run_id={active.run_id}) blocks requested_mode={mode}."
                )
                self._events.append(
                    EventRecord(
                        timestamp=now_iso,
                        request_id=req_id,
                        run_id=active.run_id,
                        mode=mode,
                        status_code=409,
                        outcome="conflict",
                        hold_ms=0.0,
                        detail=detail,
                    )
                )
                raise ResourceBusyError(
                    requested_mode=mode,
                    active_mode=active.mode,
                    active_run_id=active.run_id,
                    active_since=active.acquired_at,
                    detail=detail,
                )

            lease = Lease(
                run_id=f"{mode[:3]}-{uuid.uuid4().hex[:8]}",
                mode=mode,
                request_id=req_id,
                acquired_at=now_iso,
                started_monotonic=time.monotonic(),
            )
            self._active_lease = lease
            return lease

    def release(
        self,
        lease: Lease,
        *,
        failed: bool = False,
        error_detail: str = "",
    ) -> EventRecord | None:
        """Release the slot only if the given lease still owns it, then run cleanup."""
        with self._lock:
            # 記事 2-1: run_id が一致しない古いリースや二重解放は無視し、別ジョブのロックを壊さない
            if self._active_lease is None or self._active_lease.run_id != lease.run_id:
                return None

            cleanup_error = ""
            try:
                self._cleanup_hook()
            except Exception as exc:
                cleanup_error = f"{type(exc).__name__}: {exc}"
            finally:
                # 記事 2-1: cleanup_hook が失敗しても必ずスロットを解放しデッドロックを防ぐ
                self._active_lease = None
                self._counters["cleanup_calls"] += 1
                hold_ms = round((time.monotonic() - lease.started_monotonic) * 1000.0, 2)
                if failed:
                    self._counters["error_released"] += 1
                    outcome: Outcome = "error_released"
                    status_code = 500
                    detail = error_detail or "Released after execution failure."
                else:
                    self._counters["ok"] += 1
                    outcome = "ok"
                    status_code = 200
                    detail = "Completed and released slot."

                if cleanup_error:
                    detail = f"{detail} (cleanup warning: {cleanup_error})"

                record = EventRecord(
                    timestamp=_now_iso_ms(),
                    request_id=lease.request_id,
                    run_id=lease.run_id,
                    mode=lease.mode,
                    status_code=status_code,
                    outcome=outcome,
                    hold_ms=hold_ms,
                    detail=detail,
                )
                self._events.append(record)
            return record

    # 記事 2-1: 通常終了・例外送出（BaseException 含む）のいずれでも必ず release() を呼ぶ
    @contextmanager
    def hold(self, mode: str, *, request_id: str | None = None) -> Iterator[Lease]:
        """Context manager guaranteeing slot release even on exceptions."""
        lease = self.acquire(mode, request_id=request_id)
        try:
            yield lease
        except BaseException as exc:
            self.release(lease, failed=True, error_detail=f"{type(exc).__name__}: {exc}")
            raise
        else:
            self.release(lease, failed=False)

    def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of lock state, counters, and recent events."""
        with self._lock:
            active = self._active_lease
            active_hold_ms = (
                round((time.monotonic() - active.started_monotonic) * 1000.0, 2)
                if active is not None
                else 0.0
            )
            recent = [ev.to_dict() for ev in list(self._events)[-50:]][::-1]
            return {
                "locked": active is not None,
                "mode": active.mode if active is not None else "idle",
                "active_run_id": active.run_id if active is not None else None,
                "active_request_id": active.request_id if active is not None else None,
                "active_since": active.acquired_at if active is not None else None,
                "active_hold_ms": active_hold_ms,
                "counters": dict(self._counters),
                "recent_events": recent,
            }

    def reset(self) -> dict[str, Any]:
        """Clear counters and event history when idle; raise ResourceBusyError when locked."""
        with self._lock:
            if self._active_lease is not None:
                active = self._active_lease
                raise ResourceBusyError(
                    requested_mode="reset",
                    active_mode=active.mode,
                    active_run_id=active.run_id,
                    active_since=active.acquired_at,
                    detail=f"Cannot reset while {active.mode} ({active.run_id}) holds the lock.",
                )
            self._counters = {
                "ok": 0,
                "conflict": 0,
                "error_released": 0,
                "cleanup_calls": 0,
            }
            self._events.clear()
        return self.snapshot()
