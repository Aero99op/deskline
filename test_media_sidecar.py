"""Comprehensive Unit & Integration Tests for Phase 2 Native GPU Sidecar (`opendesk-media.exe`)."""

from __future__ import annotations

import asyncio
import fractions
import logging
import subprocess
import sys
import time
from typing import List

import aiohttp
import av
import psutil
from aiohttp import web
from aiortc.codecs.h264 import H264Encoder

import media_sidecar
import open_desk

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("TestMediaSidecar")


def _count_sidecar_procs() -> int:
    count = 0
    for p in psutil.process_iter(["name"]):
        try:
            name = (p.info.get("name") or "").lower()
            if "opendesk-media" in name:
                count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return count


def _contains_h264_nal_types(buf: bytes) -> set[int]:
    nal_types: set[int] = set()
    i = 0
    n = len(buf)
    while i + 4 < n:
        pos = buf.find(b"\x00\x00\x01", i)
        if pos == -1:
            break
        hdr_idx = pos + 3
        if hdr_idx < n:
            nal_types.add(buf[hdr_idx] & 0x1F)
        i = hdr_idx + 1
    return nal_types


def test_probe_and_fallback() -> None:
    logger.info("--- [UNIT 1] Sidecar Probe & Missing-Binary Fallback ---")
    mgr = media_sidecar.MediaSidecarManager()
    assert mgr.is_available(), f"Expected compiled opendesk-media.exe to exist: {mgr.executable_path()}"
    probe = mgr.probe()
    assert probe.get("available") is True, f"Probe failed: {probe}"
    assert len(probe.get("adapters", [])) >= 1, f"No GPU adapters discovered: {probe}"
    assert any(e.get("hardware") for e in probe.get("encoders", [])), f"No HW encoders in probe: {probe}"

    # Verify silent fallback if executable is missing
    missing_mgr = media_sidecar.MediaSidecarManager(executable_path="")
    assert missing_mgr.is_available() is False
    assert missing_mgr.start({"width": 1280, "height": 720, "fps": 60}) is False
    assert missing_mgr.get_stats()["active"] is False
    logger.info("✓ [UNIT 1] Passed: Probe (%d adapters, %d encoders) & missing-binary fallback.", len(probe["adapters"]), len(probe["encoders"]))


def test_stream_annexb_resize_idr_and_aiortc_pack() -> None:
    logger.info("--- [UNIT 2] Live Stream Annex-B (SPS/PPS/IDR), Resize, Force-IDR, aiortc.pack() ---")
    mgr = media_sidecar.MediaSidecarManager()
    try:
        ok = mgr.start({
            "width": 1280,
            "height": 720,
            "fps": 120,
            "bitrate_mbps": 35,
            "codec": "h264",
            "mode": "gaming",
            "source": "gpu_surface",
        })
        assert ok, "Sidecar failed to start"

        pkts: List[media_sidecar.SidecarPacket] = []
        seq = 0
        for _ in range(15):
            pkt = mgr.wait_next_packet(last_seq=seq, timeout=0.5)
            if pkt is not None:
                pkts.append(pkt)
                seq = pkt.seq
        assert len(pkts) >= 5, f"Expected >= 5 packets, got {len(pkts)}"

        # First keyframe must contain SPS (7), PPS (8), and IDR (5) and pass H264Encoder.pack()
        key_pkts = [p for p in pkts if p.is_keyframe]
        assert len(key_pkts) >= 1, "No keyframe emitted in initial H.264 stream"
        nals = _contains_h264_nal_types(key_pkts[0].data)
        assert 7 in nals and 8 in nals and 5 in nals, f"Keyframe missing SPS/PPS/IDR NAL types: {nals}"

        enc = H264Encoder()
        av_pkt = av.Packet(key_pkts[0].data)
        av_pkt.pts = 9000
        av_pkt.time_base = fractions.Fraction(1, 90000)
        rtp_payloads, rtp_ts = enc.pack(av_pkt)
        assert len(rtp_payloads) >= 1 and rtp_ts == 9000, f"H264Encoder.pack failed: payloads={len(rtp_payloads)}"

        # Live reconfigure 720p -> 1080p -> 4K
        assert mgr.configure({"width": 1920, "height": 1080, "fps": 144, "bitrate_mbps": 50}) is True
        deadline = time.perf_counter() + 2.5
        resized_1080 = False
        while time.perf_counter() < deadline:
            pkt = mgr.wait_next_packet(last_seq=seq, timeout=0.3)
            if pkt is not None:
                seq = pkt.seq
                if pkt.width == 1920 and pkt.height == 1080:
                    resized_1080 = True
                    break
        assert resized_1080, "Sidecar did not resize live stream to 1920x1080"

        assert mgr.configure({"width": 3840, "height": 2160, "fps": 60, "bitrate_mbps": 60}) is True
        deadline = time.perf_counter() + 2.5
        resized_4k = False
        while time.perf_counter() < deadline:
            pkt = mgr.wait_next_packet(last_seq=seq, timeout=0.3)
            if pkt is not None:
                seq = pkt.seq
                if pkt.width == 3840 and pkt.height == 2160:
                    resized_4k = True
                    break
        assert resized_4k, "Sidecar did not resize live stream to 3840x2160"

        # Explicit force_keyframe triggers keyframe quickly
        assert mgr.force_keyframe() is True
        got_forced_idr = False
        deadline = time.perf_counter() + 1.5
        while time.perf_counter() < deadline:
            pkt = mgr.wait_next_packet(last_seq=seq, timeout=0.25)
            if pkt is not None:
                seq = pkt.seq
                if pkt.is_keyframe:
                    got_forced_idr = True
                    break
        assert got_forced_idr, "force_keyframe() did not yield a keyframe in time"

        st = mgr.get_stats(refresh=True)
        assert st["active"] is True and st["hardware"] is True
        assert "nvenc" in st["encoder"].lower() or st["hardware"] is True
    finally:
        mgr.stop()

    time.sleep(0.2)
    assert _count_sidecar_procs() == 0, f"Stray opendesk-media process left running: {_count_sidecar_procs()}"
    logger.info("✓ [UNIT 2] Passed: Annex-B SPS/PPS/IDR, live 720p->1080p->4K resize, force_keyframe, H264Encoder.pack(), clean stop.")


def test_parent_pid_orphan_watchdog() -> None:
    logger.info("--- [UNIT 3] Parent-PID Watchdog Zero-Orphan Exit ---")
    exe = media_sidecar._resolve_sidecar_executable()
    assert exe
    # Spawn a tiny dummy parent process that launches opendesk-media.exe with --parent-pid=<its pid>, prints child pid, then sleeps
    code = (
        "import os, subprocess, sys; "
        f"p = subprocess.Popen([{exe!r}, '--parent-pid', str(os.getpid())], "
        "stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL); "
        "print(p.pid, flush=True); "
        "import time; time.sleep(60)"
    )
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    parent_proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    child_pid = 0
    try:
        line = parent_proc.stdout.readline().decode().strip()
        child_pid = int(line)
        assert psutil.pid_exists(child_pid), f"Sidecar child PID {child_pid} not alive"
    finally:
        # Forcefully terminate dummy parent (simulating crash)
        parent_proc.kill()
        parent_proc.wait(timeout=3)

    deadline = time.perf_counter() + 2.0
    exited = False
    while time.perf_counter() < deadline:
        if not psutil.pid_exists(child_pid):
            exited = True
            break
        time.sleep(0.05)
    assert exited, f"Orphan sidecar PID {child_pid} failed to self-exit after parent died"
    logger.info("✓ [UNIT 3] Passed: Sidecar PID %d self-terminated cleanly after parent kill.", child_pid)


async def test_api_media_probe_endpoint() -> None:
    logger.info("--- [INT 1] GET /api/media/probe (Local 200 vs Remote 403) ---")
    app = open_desk.create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 8097)
    await site.start()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get("http://127.0.0.1:8097/api/media/probe") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["available"] is True
                assert len(data["adapters"]) >= 1
                assert len(data["encoders"]) >= 1

            async with session.get(
                "http://127.0.0.1:8097/api/media/probe",
                headers={"CF-Connecting-IP": "203.0.113.55"},
            ) as resp:
                assert resp.status == 403
    finally:
        media_sidecar.shutdown_global_sidecar()
        await runner.cleanup()
    logger.info("✓ [INT 1] Passed: /api/media/probe local 200 & remote 403 guard.")


def main() -> int:
    test_probe_and_fallback()
    test_stream_annexb_resize_idr_and_aiortc_pack()
    test_parent_pid_orphan_watchdog()
    asyncio.run(test_api_media_probe_endpoint())
    assert _count_sidecar_procs() == 0, f"Stray opendesk-media procs at end: {_count_sidecar_procs()}"
    print("=" * 72)
    print("ALL PHASE 2 SIDECAR TESTS PASSED WITH 0 ERRORS (100%)!")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
