"""Unit and API tests for GpuExclusiveGuard and 409 Conflict handling.

記事との対応（vram_exclusive_guard.md）:
- 2-3 単体テスト（pytest 11 件）:
  - 排他ユニット 7 件 + FastAPI 統合 4 件 = 計 11 件で合否確認を担当
  - cleanup_hook=lambda: None と time.sleep を使い、論理排他と HTTP 契約のみを高速検証
- 3 章との境界:
  - TestClient でインメモリ実行するため、ローカル JSONL 再生専用の demo.html とは連動しない
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import time

from fastapi.testclient import TestClient
import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from app import create_app  # noqa: E402
from guard import GpuExclusiveGuard, ResourceBusyError  # noqa: E402


# === 記事 2-3: 排他ユニットテスト（7 件） ===

def test_acquire_and_release_updates_state_and_counters() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    snap0 = guard.snapshot()
    assert snap0["locked"] is False
    assert snap0["mode"] == "idle"

    with guard.hold("inference", request_id="req-1") as lease:
        snap_active = guard.snapshot()
        assert snap_active["locked"] is True
        assert snap_active["mode"] == "inference"
        assert snap_active["active_run_id"] == lease.run_id
        assert snap_active["active_request_id"] == "req-1"

    snap_after = guard.snapshot()
    assert snap_after["locked"] is False
    assert snap_after["mode"] == "idle"
    assert snap_after["counters"] == {
        "ok": 1,
        "conflict": 0,
        "error_released": 0,
        "cleanup_calls": 1,
    }


def test_concurrent_conflict_returns_busy_error() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    entered = threading.Event()
    allow_exit = threading.Event()

    def holder() -> None:
        with guard.hold("inference", request_id="holder-1"):
            entered.set()
            allow_exit.wait(timeout=2.0)

    t = threading.Thread(target=holder)
    t.start()
    assert entered.wait(timeout=2.0)

    try:
        for req_mode in ("inference", "training"):
            with pytest.raises(ResourceBusyError) as exc_info:
                guard.acquire(req_mode, request_id=f"req-{req_mode}")
            assert exc_info.value.active_mode == "inference"
            assert exc_info.value.requested_mode == req_mode
    finally:
        allow_exit.set()
        t.join(timeout=2.0)

    snap = guard.snapshot()
    assert snap["locked"] is False
    assert snap["counters"]["ok"] == 1
    assert snap["counters"]["conflict"] == 2

    with guard.hold("training", request_id="after-release"):
        assert guard.snapshot()["mode"] == "training"


# 記事 2-3: threading.Barrier(10) で 10 スレッド同時突入させ、勝者が厳密に 1 件だけになることを検証
def test_parallel_burst_allows_exactly_one_winner() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    workers = 10
    barrier = threading.Barrier(workers)

    def attempt(idx: int) -> str:
        barrier.wait(timeout=2.0)
        try:
            with guard.hold("inference" if idx % 2 == 0 else "training", request_id=f"w-{idx}"):
                time.sleep(0.08)
                return "ok"
        except ResourceBusyError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(attempt, range(workers)))

    assert results.count("ok") == 1
    assert results.count("conflict") == workers - 1
    snap = guard.snapshot()
    assert snap["locked"] is False
    assert snap["counters"]["ok"] == 1
    assert snap["counters"]["conflict"] == workers - 1


def test_exception_releases_lock_and_increments_error_counter() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)

    with pytest.raises(RuntimeError, match="boom"):
        with guard.hold("training", request_id="fail-1"):
            raise RuntimeError("boom")

    snap = guard.snapshot()
    assert snap["locked"] is False
    assert snap["mode"] == "idle"
    assert snap["counters"] == {
        "ok": 0,
        "conflict": 0,
        "error_released": 1,
        "cleanup_calls": 1,
    }
    assert snap["recent_events"][0]["outcome"] == "error_released"
    assert snap["recent_events"][0]["status_code"] == 500

    with guard.hold("inference", request_id="recover-1"):
        assert guard.snapshot()["locked"] is True


def test_cleanup_hook_exception_still_releases_lock() -> None:
    def broken_cleanup() -> None:
        raise OSError("simulated cleanup failure")

    guard = GpuExclusiveGuard(cleanup_hook=broken_cleanup)
    with guard.hold("swap", request_id="swap-1"):
        pass

    snap = guard.snapshot()
    assert snap["locked"] is False
    assert snap["counters"]["ok"] == 1
    assert snap["counters"]["cleanup_calls"] == 1
    assert "cleanup warning" in snap["recent_events"][0]["detail"]


def test_stale_or_double_release_cannot_unlock_other_job() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    lease_1 = guard.acquire("inference", request_id="r1")
    first_release = guard.release(lease_1)
    assert first_release is not None
    assert guard.release(lease_1) is None

    lease_2 = guard.acquire("training", request_id="r2")
    assert guard.release(lease_1) is None
    assert guard.snapshot()["locked"] is True
    assert guard.snapshot()["active_run_id"] == lease_2.run_id
    guard.release(lease_2)
    assert guard.snapshot()["locked"] is False


def test_invalid_mode_raises_value_error() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    with pytest.raises(ValueError):
        guard.acquire("unknown")


# === 記事 2-3: FastAPI 統合テスト（4 件） ===

def test_api_demo_and_status_endpoints() -> None:
    client = TestClient(create_app(GpuExclusiveGuard(cleanup_hook=lambda: None)))
    for path in ("/", "/demo"):
        res = client.get(path)
        assert res.status_code in (200, 404)
    status_res = client.get("/api/status")
    assert status_res.status_code == 200
    body = status_res.json()
    assert body["locked"] is False
    assert body["mode"] == "idle"
    assert "counters" in body


# 記事 2-3: 6 スレッド並列突入で 200×1 / 409×5（active_mode・active_run_id 付き）を検証
def test_api_concurrent_requests_return_409() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    client = TestClient(create_app(guard))
    total = 6
    barrier = threading.Barrier(total)

    def send_job(idx: int) -> tuple[int, dict]:
        barrier.wait(timeout=3.0)
        endpoint = "/api/jobs/inference" if idx % 2 == 0 else "/api/jobs/training"
        resp = client.post(endpoint, json={"duration_ms": 180, "request_id": f"api-{idx}"})
        return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=total) as pool:
        outcomes = list(pool.map(send_job, range(total)))

    statuses = [code for code, _ in outcomes]
    assert statuses.count(200) == 1
    assert statuses.count(409) == total - 1
    for code, body in outcomes:
        if code == 409:
            assert "active_mode" in body
            assert "active_run_id" in body


def test_api_failure_releases_lock_for_next_request() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    client = TestClient(create_app(guard))

    fail_res = client.post(
        "/api/jobs/training",
        json={"duration_ms": 20, "fail": True, "request_id": "fail-api"},
    )
    assert fail_res.status_code == 500
    fail_body = fail_res.json()
    assert fail_body["status"] == "error_released"
    assert fail_body["locked"] is False

    status_body = client.get("/api/status").json()
    assert status_body["locked"] is False
    assert status_body["counters"]["error_released"] == 1

    ok_res = client.post(
        "/api/jobs/inference",
        json={"duration_ms": 20, "request_id": "ok-after-fail"},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["status"] == "ok"


def test_api_reset_blocked_while_locked_and_works_when_idle() -> None:
    guard = GpuExclusiveGuard(cleanup_hook=lambda: None)
    client = TestClient(create_app(guard))
    entered = threading.Event()
    release_now = threading.Event()

    def hold_slot() -> None:
        with guard.hold("inference", request_id="hold-for-reset"):
            entered.set()
            release_now.wait(timeout=2.0)

    t = threading.Thread(target=hold_slot)
    t.start()
    assert entered.wait(timeout=2.0)

    try:
        conflict_reset = client.post("/api/reset")
        assert conflict_reset.status_code == 409
    finally:
        release_now.set()
        t.join(timeout=2.0)

    ok_reset = client.post("/api/reset")
    assert ok_reset.status_code == 200
    assert ok_reset.json()["counters"]["ok"] == 0
