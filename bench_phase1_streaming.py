"""Phase 1 Empirical Benchmark & Adaptive Work Test for OpenDesk.

Measures real capture time, SIMD color conversion + GPU NVENC/QSV/AMF/x264 encode
time, achieved FPS (avg and p99 frame time), effective Mbps, and CPU% across
live host capture+encode runs and sustained 10s 1080p@144 + 4K@60/120 GPU runs,
plus Adaptive Work Mode idle/burst verification.
"""

from __future__ import annotations

import fractions
import os
import time
from typing import Any, Dict, List

import cv2
import numpy as np

import game_capture
import webrtc_gaming


def _read_cpu_times() -> float:
    t = os.times()
    return float(t.user + t.system)


def _run_encode_bench(
    label: str,
    codec_family: str,
    target_w: int,
    target_h: int,
    target_fps: int,
    bitrate_mbps: int,
    duration_s: float,
    live_cap: game_capture.GameScreenCapture | None,
) -> Dict[str, Any]:
    bit_rate = int(bitrate_mbps) * 1_000_000
    enc, enc_name, is_hw = webrtc_gaming.create_direct_encoder(
        codec_family, target_w, target_h, target_fps, bit_rate
    )
    time_base = fractions.Fraction(1, max(1, target_fps))
    frame_interval = 1.0 / max(1, target_fps)

    # Synthetic textured surface used for isolated GPU encode / 4K surface benchmarks
    synthetic = np.random.randint(0, 255, (target_h, target_w, 3), dtype=np.uint8)
    cv2.rectangle(synthetic, (40, 40), (min(target_w - 40, 900), min(target_h - 40, 400)), (32, 180, 240), 4)

    capture_ms_samples: List[float] = []
    encode_ms_samples: List[float] = []
    frame_ms_samples: List[float] = []
    total_bytes = 0
    frames = 0
    active_backend = "GPU_SURFACE"

    cpu_count = max(1, os.cpu_count() or 1)
    game_capture.acquire_high_res_timer(1)
    try:
        cpu_start = _read_cpu_times()
        wall_start = time.perf_counter()
        deadline = wall_start + duration_s
        next_due = wall_start
        prev_tick = wall_start

        while True:
            now = time.perf_counter()
            if now >= deadline:
                break
            if now < next_due:
                rem = next_due - now
                if rem > 0.0015:
                    time.sleep(rem - 0.001)
                continue

            if live_cap is not None:
                bgr, meta = live_cap.grab_frame_with_meta()
                cap_ms = float(meta.get("capture_ms", 0.0))
                active_backend = str(meta.get("backend", live_cap.backend_name))
                if bgr is None:
                    bgr = synthetic
            else:
                t_cap0 = time.perf_counter()
                synthetic[12, (frames * 7) % max(1, target_w - 16), :] = ((frames * 29) & 0xFF)
                bgr = synthetic
                cap_ms = (time.perf_counter() - t_cap0) * 1000.0
            capture_ms_samples.append(cap_ms)

            t_enc0 = time.perf_counter()
            av_frame = webrtc_gaming.bgr_to_yuv420p_frame(bgr, frames, time_base)
            pkts = enc.encode(av_frame)
            enc_ms = (time.perf_counter() - t_enc0) * 1000.0
            encode_ms_samples.append(enc_ms)
            for p in pkts:
                total_bytes += len(bytes(p))

            frames += 1
            tick_now = time.perf_counter()
            frame_ms_samples.append((tick_now - prev_tick) * 1000.0)
            prev_tick = tick_now

            next_due += frame_interval
            if next_due < tick_now - frame_interval:
                next_due = tick_now

        for p in enc.encode(None):
            total_bytes += len(bytes(p))

        elapsed = max(0.001, time.perf_counter() - wall_start)
        cpu_used = max(0.0, _read_cpu_times() - cpu_start)
    finally:
        game_capture.release_high_res_timer(1)

    avg_fps = frames / elapsed
    p99_ms = float(np.percentile(frame_ms_samples, 99)) if len(frame_ms_samples) >= 2 else (elapsed * 1000.0)
    avg_cap_ms = float(np.mean(capture_ms_samples)) if capture_ms_samples else 0.0
    avg_enc_ms = float(np.mean(encode_ms_samples)) if encode_ms_samples else 0.0
    eff_mbps = (total_bytes * 8.0) / elapsed / 1_000_000.0
    cpu_pct = (cpu_used / elapsed) * 100.0 / cpu_count

    return {
        "label": label,
        "backend": active_backend,
        "encoder": enc_name,
        "hardware": is_hw,
        "resolution": f"{target_w}x{target_h}",
        "target_fps": target_fps,
        "frames": frames,
        "elapsed_s": elapsed,
        "avg_fps": avg_fps,
        "p99_frame_ms": p99_ms,
        "capture_ms": avg_cap_ms,
        "encode_ms": avg_enc_ms,
        "effective_mbps": eff_mbps,
        "cpu_pct": cpu_pct,
    }


def _run_adaptive_work_test() -> Dict[str, Any]:
    """Verify Work mode drops static frames to <= 10 FPS and bursts in < 100 ms."""
    static_frame = np.full((1080, 1920, 3), 24, dtype=np.uint8)
    active_frame = static_frame.copy()
    cv2.rectangle(active_frame, (128, 128), (640, 448), (80, 210, 255), -1)

    state = {"dirty": False}

    cap = game_capture.GameScreenCapture(
        target_fps=60,
        auto_install=False,
        resolution="1080p",
        mode="work",
        dxgi_retry_interval=9999.0,
    )

    def _deterministic_grab():
        return active_frame if state["dirty"] else static_frame

    cap._camera = None
    cap.backend_name = "MSS"
    cap._dxgi_retry_interval = 9999.0
    cap._grab_mss = _deterministic_grab  # type: ignore[method-assign]

    encoded_idle = 0
    burst_latency_ms = 999.0
    burst_encoded = 0

    try:
        # Phase A: Static desktop for 1.5s -> keepalive every 0.25s (~4 FPS <= 10 FPS)
        last_sent = 0.0
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 1.5:
            now = time.perf_counter()
            frame, meta = cap.grab_frame_with_meta()
            if frame is not None and (bool(meta.get("changed")) or (now - last_sent >= 0.25)):
                encoded_idle += 1
                last_sent = now
            time.sleep(0.016)
        idle_fps = encoded_idle / 1.5

        # Phase B: Window change triggers -> mutate 32-aligned region so _fast_frame_digest detects every frame
        trigger_t = time.perf_counter()
        state["dirty"] = True
        first_seen = None
        for idx in range(40):
            active_frame[128:192, 128:192, 0] = ((idx * 17 + 5) & 0xFF)
            frame, meta = cap.grab_frame_with_meta()
            if frame is not None and bool(meta.get("changed")):
                if first_seen is None:
                    first_seen = time.perf_counter()
                burst_encoded += 1
            time.sleep(1.0 / 60.0)
        burst_latency_ms = ((first_seen - trigger_t) * 1000.0) if first_seen else 999.0
        burst_fps = burst_encoded / (40.0 / 60.0)
    finally:
        cap.close()

    passed = (idle_fps <= 10.0) and (burst_latency_ms < 100.0) and (burst_fps >= 45.0)
    return {
        "idle_encoded_fps": idle_fps,
        "burst_latency_ms": burst_latency_ms,
        "burst_fps": burst_fps,
        "passed": passed,
    }


def main() -> int:
    print("=" * 104)
    print("OPENDESK PHASE 1 BENCHMARK & ADAPTIVE WORK VERIFICATION")
    print("=" * 104)

    cap_1080 = game_capture.GameScreenCapture(target_fps=144, auto_install=False, resolution="1080p", mode="gaming")
    cap_4k = game_capture.GameScreenCapture(target_fps=60, auto_install=False, resolution="4k", mode="gaming")
    results: List[Dict[str, Any]] = []
    try:
        specs = [
            ("1080p@60 Live Cap+Enc", "h264", 1920, 1080, 60, 15, 2.5, cap_1080),
            ("1080p@120 Live Cap+Enc", "h264", 1920, 1080, 120, 35, 2.5, cap_1080),
            ("1080p@144 Live Cap+Enc", "h264", 1920, 1080, 144, 45, 3.0, cap_1080),
            ("1080p@144 GPU 10s Sustained", "h264", 1920, 1080, 144, 45, 10.0, None),
            ("1080p@144 HEVC GPU", "hevc", 1920, 1080, 144, 45, 2.5, None),
            ("4K@60 H264 Live Scale+Enc", "h264", 3840, 2160, 60, 60, 2.5, cap_4k),
            ("4K@60 HEVC GPU Surface", "hevc", 3840, 2160, 60, 60, 2.5, None),
            ("4K@120 HEVC GPU Surface", "hevc", 3840, 2160, 120, 90, 2.5, None),
        ]
        for spec in specs:
            r = _run_encode_bench(*spec)
            results.append(r)
            print(
                f"{r['label']:<29} | Src={r['backend']:<11} | Enc={r['encoder']:<10} | "
                f"FPS={r['avg_fps']:6.1f}/{r['target_fps']:<3} | "
                f"p99={r['p99_frame_ms']:5.2f}ms | Cap={r['capture_ms']:5.2f}ms | "
                f"Enc={r['encode_ms']:5.2f}ms | {r['effective_mbps']:5.1f}Mbps | "
                f"CPU={r['cpu_pct']:4.1f}%"
            )
    finally:
        cap_1080.close()
        cap_4k.close()

    print("-" * 104)
    adapt = _run_adaptive_work_test()
    print(
        f"Adaptive Work Test | Static FPS={adapt['idle_encoded_fps']:.2f} (<= 10.0) | "
        f"Wake Latency={adapt['burst_latency_ms']:.2f} ms (< 100 ms) | "
        f"Burst FPS={adapt['burst_fps']:.1f} | PASS={adapt['passed']}"
    )
    print("=" * 104)

    live_60 = next(r for r in results if r["label"] == "1080p@60 Live Cap+Enc")
    gpu_144 = next(r for r in results if r["label"] == "1080p@144 GPU 10s Sustained")
    live_min = 95.0 if live_60["backend"] == "DXGI" else 40.0
    assert live_60["avg_fps"] >= live_min, f"Live capture+encode below floor: {live_60}"
    gpu_min = 115.0 if gpu_144["hardware"] else 55.0
    assert gpu_144["avg_fps"] >= gpu_min, f"Sustained 1080p@144 encode below floor: {gpu_144}"
    assert adapt["passed"], f"Adaptive Work test failed: {adapt}"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
