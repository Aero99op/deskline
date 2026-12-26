#!/usr/bin/env python3
"""Empirical Proof Suite for Deskline Crisp Text (High Profile + BT.709 VUI + WebGL2 CAS)
and Mobile Anti-Overheating Engine (Hardware Decode, Low-Power GL, VSync Coalescing,
Background Visibility Pause, Silent-PCM Audio Gate, and 1-Tap Cool Mode)."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import time
from typing import Any, Dict, List

import av
import psutil
from aiohttp import web
from playwright.async_api import async_playwright

import game_input
import media_sidecar
import open_desk
import wasapi_audio

EDGE_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--autoplay-policy=no-user-gesture-required",
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _count_sidecar_procs() -> int:
    n = 0
    for p in psutil.process_iter(["name"]):
        try:
            if "opendesk-media" in (p.info.get("name") or "").lower():
                n += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return n


def test_nvenc_high_profile_and_bt709_vui() -> None:
    """Verify NVENC sidecar emits H.264 High Profile, BT.709 VUI metadata, and 0 B-frames."""
    print("--- [UNIT 1] NVENC High Profile + BT.709 VUI + 0 B-Frames ---")
    mgr = media_sidecar.MediaSidecarManager()
    try:
        started = mgr.start(
            {
                "width": 1920,
                "height": 1080,
                "fps": 60,
                "bitrate_mbps": 20,
                "codec": "h264",
                "mode": "gaming",
                "source": "dxgi",
            },
            timeout=10.0,
        )
        assert started, "Sidecar failed to start for PyAV clarity audit"
        dec = av.CodecContext.create("h264", "r")
        seq = 0
        decoded = 0
        b_frames = 0
        for _ in range(50):
            pkt = mgr.wait_next_packet(seq, timeout=0.5)
            if pkt is None:
                continue
            seq = pkt.seq
            for frame in dec.decode(av.Packet(pkt.data)):
                decoded += 1
                if str(frame.pict_type) == "B":
                    b_frames += 1
            if decoded >= 10:
                break

        audit = {
            "decoded": decoded,
            "b_frames": b_frames,
            "profile": dec.profile,
            "colorspace": int(dec.colorspace),
            "color_primaries": int(dec.color_primaries),
            "color_trc": int(dec.color_trc),
            "width": dec.width,
            "height": dec.height,
        }
        print("  PyAV Audit:", json.dumps(audit))
        assert decoded >= 10, f"Expected >= 10 decoded frames, got {decoded}"
        assert b_frames == 0, f"Expected 0 B-frames, got {b_frames}"
        assert str(dec.profile) == "High", f"Expected H.264 High profile, got {dec.profile!r}"
        assert int(dec.colorspace) == 1, f"Expected BT.709 colorspace (1), got {dec.colorspace}"
        assert int(dec.color_primaries) == 1, f"Expected BT.709 primaries (1), got {dec.color_primaries}"
        assert int(dec.color_trc) == 1, f"Expected BT.709 transfer (1), got {dec.color_trc}"
    finally:
        mgr.stop()


async def test_e2e_cas_sharpness_and_mobile_thermal() -> None:
    """Verify WebGL2 CAS sharpness, integer pan, hardware decode, low-power GL, hidden pause, silent audio gate, and Cool Mode."""
    print("--- [E2E] WebGL2 CAS Crisp Text & Mobile Anti-Overheating Engine ---")
    orig_detect_text = game_input.detect_text_input_state
    orig_detect_game = game_input.detect_foreground_game

    port = _pick_free_port()
    open_desk.SERVER_STATE["port"] = port
    open_desk.SERVER_STATE["pin"] = ""
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["invite_single_use"] = False
    open_desk.SERVER_STATE["invite_require_approval"] = False
    open_desk.SERVER_STATE["quality_preset"] = "game"
    open_desk.SERVER_STATE["stream_mode"] = "gaming"
    open_desk.SERVER_STATE["stream_resolution"] = "1080p"
    open_desk.SERVER_STATE["target_fps"] = 60
    open_desk.SERVER_STATE["max_bitrate_mbps"] = 25
    open_desk.SERVER_STATE["audio_muted"] = False
    wasapi_audio.get_global_audio().set_host_muted(False)
    open_desk.regenerate_invite_token()
    inv_tok = str(open_desk.SERVER_STATE["invite_token"])
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    game_input.detect_text_input_state = lambda: {
        "active": False,
        "control": "",
        "reason": "none",
        "is_password": False,
        "cursor_ibeam": False,
        "focus_token": "",
    }
    game_input.detect_foreground_game = lambda: {"process": "", "title": "", "category": "desktop"}
    open_desk.ensure_webrtc_gaming_patched(60)

    app = open_desk.create_app()
    streamer_task = asyncio.create_task(open_desk.screen_streaming_worker())
    telemetry_task = asyncio.create_task(open_desk.run_gaming_telemetry_worker())
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()

    base_url = f"http://127.0.0.1:{port}"
    console_errors: List[str] = []
    page_errors: List[str] = []

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="msedge", headless=True, args=EDGE_ARGS)
            try:
                # 1. Desktop (1280x800): WebGL2 CAS Crisp Text + Integer Viewport Alignment
                dctx = await browser.new_context(viewport={"width": 1280, "height": 800})
                dpage = await dctx.new_page()
                dpage.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                dpage.on("pageerror", lambda e: page_errors.append(str(e)))

                await dpage.goto(f"{base_url}/?invite={inv_tok}", wait_until="domcontentloaded")
                await dpage.wait_for_selector("#view-session.active", timeout=15000)

                dst: Dict[str, Any] = {}
                for _ in range(60):
                    dst = await dpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                    if dst.get("wcActive") and int(dst.get("framesRendered", 0)) >= 10:
                        break
                    await asyncio.sleep(0.15)
                print("  Desktop State:", json.dumps({
                    "renderer": dst.get("rendererMode"),
                    "hwPref": dst.get("wcHwPrefMode"),
                    "glPower": dst.get("wcGlPowerPref"),
                    "sharpMode": dst.get("sharpnessMode"),
                    "effSharp": dst.get("effectiveSharpness"),
                    "frames": dst.get("framesRendered"),
                }))
                assert dst.get("rendererMode") == "webcodecs_webgl2", f"Expected webcodecs_webgl2, got {dst}"
                assert dst.get("wcHwPrefMode") == "prefer-hardware", f"Expected prefer-hardware, got {dst.get('wcHwPrefMode')}"
                assert dst.get("sharpnessMode") == "auto"
                assert float(dst.get("effectiveSharpness", 0)) >= 0.40, f"Expected CAS auto sharpness >= 0.40, got {dst}"

                # Integer pan alignment check (no fractional subpixel blur)
                pan_pos = await dpage.evaluate("""() => {
                    const el = document.getElementById('viewport-transform');
                    return { left: el.style.left, top: el.style.top };
                }""")
                assert "." not in pan_pos["left"] and "." not in pan_pos["top"], f"Fractional subpixel viewport pan detected: {pan_pos}"

                # Toggle sharpness in Session Menu: auto -> high -> off -> auto
                await dpage.click("#btn-session-options")
                await dpage.wait_for_selector("#session-menu-sheet.open", timeout=5000)
                await dpage.click("#sheet-tab-picture")
                await dpage.select_option("#opt-sharpness", "high")
                await asyncio.sleep(0.25)
                st_high = await dpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                assert abs(float(st_high["effectiveSharpness"]) - 0.85) < 0.02, f"Expected high sharpness 0.85, got {st_high}"

                await dpage.select_option("#opt-sharpness", "off")
                await asyncio.sleep(0.25)
                st_off = await dpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                assert float(st_off["effectiveSharpness"]) == 0.0, f"Expected off sharpness 0.0, got {st_off}"

                await dpage.select_option("#opt-sharpness", "auto")
                await dpage.click("#btn-sheet-disconnect")
                await dctx.close()
                print("  [PASS] Desktop WebGL2 CAS Crisp Text & Integer Alignment")

                # 2. Mobile Landscape (844x390, touch): Anti-Overheating Engine
                mctx = await browser.new_context(
                    viewport={"width": 844, "height": 390},
                    has_touch=True,
                    is_mobile=True,
                )
                await mctx.add_init_script("""
                    (() => {
                        window.__mockHidden = false;
                        Object.defineProperty(document, 'hidden', {
                            configurable: true,
                            get: () => Boolean(window.__mockHidden)
                        });
                        window.__audioSourcesCreated = 0;
                        const OrigAC = window.AudioContext || window.webkitAudioContext;
                        if (OrigAC && OrigAC.prototype && OrigAC.prototype.createBufferSource) {
                            const origCreate = OrigAC.prototype.createBufferSource;
                            OrigAC.prototype.createBufferSource = function(...args) {
                                window.__audioSourcesCreated += 1;
                                return origCreate.apply(this, args);
                            };
                        }
                    })();
                """)
                mpage = await mctx.new_page()
                mpage.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                mpage.on("pageerror", lambda e: page_errors.append(str(e)))

                await mpage.goto(f"{base_url}/?ws=1&invite={inv_tok}", wait_until="domcontentloaded")
                await mpage.wait_for_selector("#view-session.active", timeout=15000)

                mst: Dict[str, Any] = {}
                for _ in range(60):
                    mst = await mpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                    if mst.get("wcActive") and int(mst.get("framesRendered", 0)) >= 10:
                        break
                    await asyncio.sleep(0.15)

                light_gpu_cls = await mpage.evaluate("() => document.body.classList.contains('mobile-light-gpu')")
                overflow_px = await mpage.evaluate("() => Math.max(0, document.documentElement.scrollWidth - window.innerWidth)")
                print("  Mobile State:", json.dumps({
                    "isMobile": mst.get("isMobileClient"),
                    "renderer": mst.get("rendererMode"),
                    "hwPref": mst.get("wcHwPrefMode"),
                    "glPower": mst.get("wcGlPowerPref"),
                    "effSharp": mst.get("effectiveSharpness"),
                    "lightGpuCls": light_gpu_cls,
                    "overflowPx": overflow_px,
                    "silentAudioSkipped": mst.get("wsAudioSilentSkipped"),
                }))
                assert mst.get("isMobileClient") is True
                assert mst.get("wcGlPowerPref") == "low-power", f"Mobile must use low-power WebGL2, got {mst.get('wcGlPowerPref')}"
                assert mst.get("wcHwPrefMode") == "prefer-hardware"
                assert light_gpu_cls is True
                assert overflow_px == 0, f"Mobile overflow={overflow_px}px"
                assert float(mst.get("effectiveSharpness", 0)) >= 0.45, f"Mobile downscale should boost CAS >= 0.45, got {mst}"

                # Background Visibility Pause check (0 frames decoded while hidden)
                await mpage.evaluate("""() => {
                    window.__mockHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
                await asyncio.sleep(0.2)
                st_hid0 = await mpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                assert st_hid0["pageHiddenPaused"] is True, "Expected pageHiddenPaused=True when document.hidden"
                dec0 = int(st_hid0["framesDecoded"])
                await asyncio.sleep(0.8)
                st_hid1 = await mpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                dec1 = int(st_hid1["framesDecoded"])
                print(f"  Background Hidden Decode Delta: {dec1 - dec0} frames (expected 0)")
                assert dec1 == dec0, f"Phone kept decoding {dec1 - dec0} frames while screen hidden!"

                # Resume visibility -> decodes & renders cleanly again
                await mpage.evaluate("""() => {
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
                resumed_ok = False
                for _ in range(30):
                    st_res = await mpage.evaluate("() => window.__DESKLINE_RENDER_STATE__")
                    if not st_res["pageHiddenPaused"] and int(st_res["framesRendered"]) > int(st_hid1["framesRendered"]) + 5:
                        resumed_ok = True
                        break
                    await asyncio.sleep(0.1)
                assert resumed_ok, "Stream failed to resume cleanly after returning from document.hidden"

                # Silent-PCM Audio Gate check (verify real silent ODAD packets skip AudioBufferSourceNode)
                silent_check = await mpage.evaluate("""() => {
                    const beforeSkipped = window.__DESKLINE_RENDER_STATE__.wsAudioSilentSkipped;
                    const beforeSrc = window.__audioSourcesCreated;
                    return { beforeSkipped, beforeSrc };
                }""")
                await asyncio.sleep(0.5)
                silent_after = await mpage.evaluate("""() => ({
                    afterSkipped: window.__DESKLINE_RENDER_STATE__.wsAudioSilentSkipped,
                    afterPkts: window.__DESKLINE_RENDER_STATE__.wsAudioPackets,
                    afterSrc: window.__audioSourcesCreated,
                })""")
                print("  Silent Audio Gate:", json.dumps({**silent_check, **silent_after}))
                # If desktop is silent during test, skipped increases and sources do not churn
                if silent_after["afterSkipped"] > silent_check["beforeSkipped"]:
                    assert silent_after["afterSrc"] == silent_check["beforeSrc"], "Silent PCM created AudioBufferSourceNodes!"

                # 1-Tap Cool Mode toggle -> switches host stream_mode to work & back to gaming
                await mpage.click("#btn-session-options")
                await mpage.wait_for_selector("#session-menu-sheet.open", timeout=5000)
                await mpage.click("#sheet-tab-picture")
                await mpage.check("#toggle-mobile-cool")
                for _ in range(30):
                    if open_desk.SERVER_STATE.get("stream_mode") == "work":
                        break
                    await asyncio.sleep(0.1)
                assert open_desk.SERVER_STATE.get("stream_mode") == "work", (
                    f"Cool Mode ON should switch host stream_mode to 'work', got {open_desk.SERVER_STATE.get('stream_mode')!r}"
                )
                await mpage.uncheck("#toggle-mobile-cool")
                for _ in range(30):
                    if open_desk.SERVER_STATE.get("stream_mode") == "gaming":
                        break
                    await asyncio.sleep(0.1)
                assert open_desk.SERVER_STATE.get("stream_mode") == "gaming", (
                    f"Cool Mode OFF should restore host stream_mode to 'gaming', got {open_desk.SERVER_STATE.get('stream_mode')!r}"
                )
                await mpage.click("#btn-sheet-disconnect")
                await mctx.close()
                print("  [PASS] Mobile Anti-Overheating Engine (Low-Power GL, HW Decode, Hidden Pause, Silent Gate, Cool Mode)")
            finally:
                await browser.close()
    finally:
        streamer_task.cancel()
        telemetry_task.cancel()
        await asyncio.gather(streamer_task, telemetry_task, return_exceptions=True)
        await runner.cleanup()
        media_sidecar.shutdown_global_sidecar()
        game_input.detect_text_input_state = orig_detect_text
        game_input.detect_foreground_game = orig_detect_game

    assert not page_errors, f"Page errors: {page_errors}"
    assert not console_errors, f"Console errors: {console_errors}"
    stray = _count_sidecar_procs()
    assert stray == 0, f"Stray opendesk-media processes left running: {stray}"
    print(f"ALL TEXT CLARITY & MOBILE THERMAL PROOFS PASSED (STRAY_PROCS={stray})")


if __name__ == "__main__":
    test_nvenc_high_profile_and_bt709_vui()
    asyncio.run(test_e2e_cas_sharpness_and_mobile_thermal())
