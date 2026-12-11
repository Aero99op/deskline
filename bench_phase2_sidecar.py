"""Phase 2 Empirical Zero-Copy Native GPU Sidecar Benchmark (`opendesk-media.exe`).

Verifies GPU VRAM zero-copy capture/encode throughput, p99 frame time,
CPU overhead, flat RAM/working-set stability across sustained 10-second
1080p@144 and 4K@144 runs, live desktop capture, and Adaptive Work pacing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any, Dict, List

import media_sidecar


def _run_json_cmd(exe: str, args: List[str], timeout: float = 30.0) -> Dict[str, Any]:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    raw = subprocess.check_output(
        [exe, *args],
        timeout=timeout,
        creationflags=flags,
        stderr=subprocess.DEVNULL,
    )
    text = raw.decode("utf-8", errors="replace").strip().splitlines()[-1]
    return json.loads(text)


def main() -> int:
    exe = media_sidecar._resolve_sidecar_executable()
    if not exe:
        raise RuntimeError("opendesk-media.exe not found; run media_engine/build_sidecar.ps1 first")

    print("=" * 112)
    print(f"OPENDESK PHASE 2 ZERO-COPY GPU SIDECAR BENCHMARK ({exe})")
    print("=" * 112)

    probe = _run_json_cmd(exe, ["--probe"], timeout=10.0)
    assert probe.get("available") is True, f"Probe unavailable: {probe}"
    print("Adapters:", json.dumps(probe.get("adapters", [])))
    print("Encoders:", json.dumps(probe.get("encoders", [])))
    print("-" * 112)

    has_av1_hw = any(
        e.get("codec") == "av1" and e.get("hardware")
        for e in probe.get("encoders", [])
    )

    specs = [
        ("1080p@60 H264 (GPU VRAM)", "h264", 1920, 1080, 60, 20, 3.0, "gpu_surface"),
        ("1080p@120 H264 (GPU VRAM)", "h264", 1920, 1080, 120, 40, 3.0, "gpu_surface"),
        ("1080p@144 H264 (10s Sustained)", "h264", 1920, 1080, 144, 50, 10.0, "gpu_surface"),
        ("1080p@144 HEVC (GPU VRAM)", "hevc", 1920, 1080, 144, 50, 3.0, "gpu_surface"),
        ("4K@60 H264 (GPU VRAM)", "h264", 3840, 2160, 60, 60, 3.0, "gpu_surface"),
        ("4K@120 HEVC (GPU VRAM)", "hevc", 3840, 2160, 120, 80, 5.0, "gpu_surface"),
        ("4K@144 HEVC (10s Sustained)", "hevc", 3840, 2160, 144, 90, 10.0, "gpu_surface"),
        ("1080p@60 Live Desktop", "h264", 1920, 1080, 60, 20, 3.0, "dxgi"),
        ("1080p@144 Live Desktop", "h264", 1920, 1080, 144, 45, 3.0, "dxgi"),
    ]
    if has_av1_hw:
        specs.append(("1080p@144 AV1 (GPU HW)", "av1", 1920, 1080, 144, 45, 2.5, "gpu_surface"))
    else:
        print("Note: AV1 HW MFT not enumerated for primary NVENC; testing H.264 & HEVC.")

    results: Dict[str, Dict[str, Any]] = {}
    for label, codec, w, h, fps, br, dur, src in specs:
        try:
            res = _run_json_cmd(
                exe,
                [
                    "--bench",
                    "--codec", codec,
                    "--width", str(w),
                    "--height", str(h),
                    "--fps", str(fps),
                    "--bitrate", str(br),
                    "--duration", str(dur),
                    "--source", src,
                ],
                timeout=dur + 20.0,
            )
        except Exception as exc:
            if codec == "av1":
                print(f"{label:<29} | SKIPPED (AV1 probe failed: {exc})")
                continue
            raise
        if codec == "av1" and not res.get("ok"):
            print(f"{label:<29} | SKIPPED ({res.get('error', 'AV1 unavailable')})")
            continue
        assert res.get("ok") is True, f"Bench failed for {label}: {res}"
        results[label] = res
        ws_delta = float(res["working_set_end_mb"]) - float(res["working_set_start_mb"])
        print(
            f"{label:<29} | Src={res['backend']:<11} | Enc={res['encoder']:<20} | "
            f"FPS={res['avg_fps']:6.1f}/{res['target_fps']:<3} | p99={res['p99_frame_ms']:5.2f}ms | "
            f"Cap={res['capture_ms']:5.2f}ms | Enc={res['encode_ms']:5.2f}ms | "
            f"{res['effective_mbps']:5.1f}Mbps | CPU={res['cpu_pct']:4.1f}% | "
            f"RAM={res['working_set_end_mb']:5.1f}MB ({ws_delta:+.1f}MB)"
        )

    print("-" * 112)
    work = _run_json_cmd(exe, ["--bench-work"], timeout=15.0)
    print(
        f"Adaptive Work Test | Static FPS={work['idle_encoded_fps']:.2f} (<= 10.0) | "
        f"Wake Latency={work['burst_latency_ms']:.2f} ms (< 100 ms) | "
        f"Burst FPS={work['burst_fps']:.1f} | PASS={work['passed']}"
    )
    print("=" * 112)

    # Strict empirical SLO assertions
    r_144 = results["1080p@144 H264 (10s Sustained)"]
    assert r_144["hardware"] is True, f"Expected hardware NVENC on 1080p@144: {r_144}"
    assert r_144["avg_fps"] >= 135.0, f"1080p@144 FPS below SLO: {r_144}"
    assert (r_144["working_set_end_mb"] - r_144["working_set_start_mb"]) < 40.0, f"Memory leak suspected: {r_144}"

    r_4k120 = results["4K@120 HEVC (GPU VRAM)"]
    assert r_4k120["hardware"] is True, f"Expected hardware NVENC on 4K@120 HEVC: {r_4k120}"
    assert r_4k120["avg_fps"] >= 105.0, f"4K@120 HEVC FPS below SLO: {r_4k120}"

    r_4k144 = results["4K@144 HEVC (10s Sustained)"]
    assert r_4k144["hardware"] is True
    assert r_4k144["avg_fps"] >= 115.0, f"4K@144 HEVC FPS too low: {r_4k144}"
    assert (r_4k144["working_set_end_mb"] - r_4k144["working_set_start_mb"]) < 40.0, f"4K Memory leak suspected: {r_4k144}"

    r_live144 = results["1080p@144 Live Desktop"]
    assert r_live144["hardware"] is True
    assert r_live144["avg_fps"] >= 110.0, f"Live 1080p@144 FPS below SLO: {r_live144}"

    assert work.get("passed") is True, f"Adaptive Work test failed: {work}"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
