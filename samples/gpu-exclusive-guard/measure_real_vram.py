"""Real GPU/VRAM measurement script emitting JSONL replay events.

記事との対応（vram_exclusive_guard.md）:
- 2-4 実機 GPU 計測（measure_real_vram.py）:
  - 実モデルではなく torch.empty による 1024 MiB テンソル確保・明示 del・empty_cache() で
    nvidia-smi と torch.cuda.memory_allocated() を計測し、real_vram_log.jsonl（全 9 イベント）へ記録
- 2-1 / 4-2 例外時の VRAM 回収:
  - 例外発生時に hold() 内の empty_cache() が効くよう、with ブロック内で finally: del err_buf により
    テンソル参照を先に破棄してから hold() を抜ける構造を実証
- 3 章との連携:
  - 出力した real_vram_log.jsonl を再生専用ビューア demo.html で読み込んで波形とイベントを再現する
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from guard import GpuExclusiveGuard, ResourceBusyError  # noqa: E402


def query_nvidia_smi() -> dict[str, Any]:
    """Query GPU name and VRAM metrics in MiB via nvidia-smi."""
    proc = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total,memory.used,memory.free",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    line = proc.stdout.strip().splitlines()[0]
    name, total, used, free = [part.strip() for part in line.split(",")]
    return {
        "name": name,
        "total_mib": int(total),
        "used_mib": int(used),
        "free_mib": int(free),
    }


def make_event(
    *,
    t0: float,
    phase: str,
    status: int,
    smi: dict[str, Any],
    torch_allocated_mib: float | None,
    elapsed_ms: float,
    note: str,
) -> dict[str, Any]:
    """Build one JSONL record with exact schema keys."""
    return {
        "t_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "phase": phase,
        "status": status,
        "nvidia_used_mib": int(smi["used_mib"]),
        "nvidia_free_mib": int(smi["free_mib"]),
        "torch_allocated_mib": torch_allocated_mib,
        "elapsed_ms": round(elapsed_ms, 3),
        "note": note,
    }


def run_benchmark(*, output_path: Path, alloc_mib: int) -> dict[str, Any]:
    """Run real CUDA allocation/release/conflict checks and write JSONL log."""
    events: list[dict[str, Any]] = []
    t0 = time.perf_counter()

    # 記事 2-4 [Event 1/9]: torch 未読込のアイドルベースライン取得
    guard_idle = GpuExclusiveGuard()
    smi_idle = query_nvidia_smi()
    assert "torch" not in sys.modules
    events.append(
        make_event(
            t0=t0,
            phase="idle_no_torch",
            status=200,
            smi=smi_idle,
            torch_allocated_mib=None,
            elapsed_ms=0.0,
            note="Idle baseline before importing torch",
        )
    )

    # 記事 2-2 / 2-4 [Event 2/9]: torch 未読込のまま保持〜解放しても import torch が走らないことを検証
    t_hold0 = time.perf_counter()
    with guard_idle.hold("inference", request_id="bench-no-torch"):
        pass
    release_no_torch_ms = (time.perf_counter() - t_hold0) * 1000.0
    assert "torch" not in sys.modules
    smi_after_no_torch = query_nvidia_smi()
    events.append(
        make_event(
            t0=t0,
            phase="guard_release_no_torch",
            status=200,
            smi=smi_after_no_torch,
            torch_allocated_mib=None,
            elapsed_ms=release_no_torch_ms,
            note="Guard hold/release skipped torch import via sys.modules lookup",
        )
    )

    # 記事 2-4 [Event 3/9]: import torch と CUDA コンテキスト初期化の固定費（+64 MiB 等）を計測
    t_imp0 = time.perf_counter()
    import torch  # noqa: PLC0415

    import_torch_s = round(time.perf_counter() - t_imp0, 3)
    assert torch.cuda.is_available(), "CUDA is not available"
    warm = torch.empty((1,), dtype=torch.float32, device="cuda")
    del warm
    torch.cuda.empty_cache()
    torch.cuda.synchronize()
    smi_cuda_base = query_nvidia_smi()
    base_alloc_mib = round(torch.cuda.memory_allocated() / (1024 ** 2), 2)
    base_resv_mib = round(torch.cuda.memory_reserved() / (1024 ** 2), 2)
    events.append(
        make_event(
            t0=t0,
            phase="cuda_init_baseline",
            status=200,
            smi=smi_cuda_base,
            torch_allocated_mib=base_alloc_mib,
            elapsed_ms=import_torch_s * 1000.0,
            note="Imported torch and initialized CUDA context baseline",
        )
    )

    # 記事 2-4 [Events 4-7/9]: inference ロック下で 1024 MiB 確保 → 409 競合×2 → 正常解放を計測
    guard = GpuExclusiveGuard()
    num_elements = alloc_mib * 256 * 1024  # float32 (4 bytes) * 262,144 = 1 MiB
    t_rel_start = 0.0
    t_alloc0 = time.perf_counter()
    with guard.hold("inference", request_id="bench-cuda-ok"):
        buf = torch.empty((num_elements,), dtype=torch.float32, device="cuda")
        torch.cuda.synchronize()
        alloc_elapsed_ms = (time.perf_counter() - t_alloc0) * 1000.0
        smi_inf_alloc = query_nvidia_smi()
        inf_alloc_mib = round(torch.cuda.memory_allocated() / (1024 ** 2), 2)
        inf_resv_mib = round(torch.cuda.memory_reserved() / (1024 ** 2), 2)
        events.append(
            make_event(
                t0=t0,
                phase="inference_alloc",
                status=200,
                smi=smi_inf_alloc,
                torch_allocated_mib=inf_alloc_mib,
                elapsed_ms=alloc_elapsed_ms,
                note=f"Allocated {alloc_mib} MiB CUDA buffer under inference lock",
            )
        )

        # Two concurrent contention checks returning 409 Conflict
        for req_mode, req_id in (("training", "bench-409-trn"), ("inference", "bench-409-inf")):
            conflict_info: dict[str, Any] = {}

            def contend(mode: str = req_mode, rid: str = req_id) -> None:
                tc0 = time.perf_counter()
                try:
                    guard.acquire(mode, request_id=rid)
                except ResourceBusyError as exc:
                    conflict_info["elapsed_ms"] = (time.perf_counter() - tc0) * 1000.0
                    conflict_info["active_run_id"] = exc.active_run_id
                    conflict_info["active_mode"] = exc.active_mode

            th = threading.Thread(target=contend)
            th.start()
            th.join(timeout=2.0)
            smi_conflict = query_nvidia_smi()
            events.append(
                make_event(
                    t0=t0,
                    phase="conflict_rejected",
                    status=409,
                    smi=smi_conflict,
                    torch_allocated_mib=round(torch.cuda.memory_allocated() / (1024 ** 2), 2),
                    elapsed_ms=float(conflict_info["elapsed_ms"]),
                    note=(
                        f"409 Conflict: requested={req_mode} blocked by "
                        f"active={conflict_info['active_mode']} ({conflict_info['active_run_id']})"
                    ),
                )
            )

        del buf
        t_rel_start = time.perf_counter()

    torch.cuda.synchronize()
    inf_release_ms = (time.perf_counter() - t_rel_start) * 1000.0
    smi_inf_rel = query_nvidia_smi()
    events.append(
        make_event(
            t0=t0,
            phase="inference_released",
            status=200,
            smi=smi_inf_rel,
            torch_allocated_mib=round(torch.cuda.memory_allocated() / (1024 ** 2), 2),
            elapsed_ms=inf_release_ms,
            note="Released inference lock and emptied CUDA cache",
        )
    )

    # 記事 2-4 [Events 8-9/9]: training ロック下で 1024 MiB 確保 → 例外送出による自動解放（status=500）
    t_err_start = 0.0
    t_trn0 = time.perf_counter()
    try:
        with guard.hold("training", request_id="bench-cuda-fail"):
            err_buf = torch.empty((num_elements,), dtype=torch.float32, device="cuda")
            torch.cuda.synchronize()
            trn_alloc_ms = (time.perf_counter() - t_trn0) * 1000.0
            smi_trn_alloc = query_nvidia_smi()
            events.append(
                make_event(
                    t0=t0,
                    phase="training_alloc",
                    status=200,
                    smi=smi_trn_alloc,
                    torch_allocated_mib=round(torch.cuda.memory_allocated() / (1024 ** 2), 2),
                    elapsed_ms=trn_alloc_ms,
                    note=f"Allocated {alloc_mib} MiB CUDA buffer under training lock",
                )
            )
            # 記事 2-1 / 4-2: 例外時にローカル変数 err_buf が残ったままだと
            # hold() の except BaseException 内 empty_cache() 時点で VRAM が解放されないため、
            # 先に参照を破棄（del err_buf）してから hold() へ例外を渡す
            try:
                raise RuntimeError("Simulated CUDA job failure")
            finally:
                del err_buf
                t_err_start = time.perf_counter()
    except RuntimeError:
        pass

    torch.cuda.synchronize()
    err_release_ms = (time.perf_counter() - t_err_start) * 1000.0
    smi_err_rel = query_nvidia_smi()
    snap = guard.snapshot()
    assert snap["locked"] is False
    events.append(
        make_event(
            t0=t0,
            phase="training_error_released",
            status=500,
            smi=smi_err_rel,
            torch_allocated_mib=round(torch.cuda.memory_allocated() / (1024 ** 2), 2),
            elapsed_ms=err_release_ms,
            note="Exception auto-released training lock and emptied CUDA cache",
        )
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(ev, ensure_ascii=False) for ev in events]
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "gpu_name": smi_idle["name"],
        "gpu_total_mib": smi_idle["total_mib"],
        "torch_version": torch.__version__,
        "import_torch_s": import_torch_s,
        "alloc_mib": alloc_mib,
        "cuda_baseline_reserved_mib": base_resv_mib,
        "inference_alloc_reserved_mib": inf_resv_mib,
        "after_release_reserved_mib": round(torch.cuda.memory_reserved() / (1024 ** 2), 2),
        "event_count": len(events),
        "counters": snap["counters"],
        "events": events,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure real GPU VRAM with GpuExclusiveGuard.")
    parser.add_argument(
        "--output",
        type=Path,
        default=_HERE / "real_vram_log.jsonl",
        help="Path to output JSONL file.",
    )
    parser.add_argument(
        "--alloc-mib",
        type=int,
        default=1024,
        help="CUDA tensor allocation size in MiB.",
    )
    args = parser.parse_args()
    summary = run_benchmark(output_path=args.output, alloc_mib=args.alloc_mib)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
