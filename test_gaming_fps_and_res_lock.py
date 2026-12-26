#!/usr/bin/env python3
"""End-to-End & Unit Proof Suite for Deskline Locked Resolution/FPS & 120/144 FPS Pipeline.

Verifies:
1. [UNIT] Backend stream config (`apply_stream_config`, `_compute_effective_dimensions`,
   `apply_quality_preset`) with `auto_scale_resolution=False` (default) keeps pinned
   resolution & target FPS locked under simulated high RTT (>200ms) and slow frames (>35ms).
2. [E2E A] Live Deskline server + `opendesk-media.exe` + Edge WebCodecs (`720p@60` & `1080p@60`):
   injects a 4.2s synthetic transient low-FPS dip (<38 FPS) and proves `streamResolution`
   NEVER downgrades to `270p`/`480p` and `webcodecsDisabledForSession` stays `false`
   (no permanent `wc_low_fps` kill into `canvas_2d` JPEG), then recovers cleanly.
3. [E2E B] Live `set_stream_config` switches (`480p@120`, `1080p@120`, `1080p@144`):
   proves sidecar `get_stats()` + server telemetry honor 120/144 FPS without clamping
   to 30/60 FPS, Dual FPS HUD shows `render/stream` + `60Hz cap` when display is 60Hz,
   and continuous motion stream sustains >= 58 FPS.
4. [CLEANUP] Zero console/page errors and `STRAY_PROCS=0` on exit.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import time
from typing import Any, Dict, List, Optional, Tuple

import psutil
from aiohttp import web
from playwright.async_api import Page, async_playwright

import game_input
import media_sidecar
import open_desk
from ui_test_helpers import select_picture_setting

EDGE_LAUNCH_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--autoplay-policy=no-user-gesture-required",
]

INIT_SPY_AND_DIP_JS = """
(() => {
    window.__sentPackets = [];
    window.__SIMULATE_LOW_FPS_DIP__ = false;

    const record = (transport, raw) => {
        if (typeof raw !== 'string') return;
        try {
            const parsed = JSON.parse(raw);
            window.__sentPackets.push({ transport, ...parsed });
        } catch (_e) {}
    };

    const origWsSend = WebSocket.prototype.send;
    WebSocket.prototype.send = function(data) {
        record('ws', data);
        return origWsSend.call(this, data);
    };

    if (typeof RTCDataChannel !== 'undefined' && RTCDataChannel.prototype.send) {
        const origDcSend = RTCDataChannel.prototype.send;
        RTCDataChannel.prototype.send = function(data) {
            record('dc:' + (this.label || 'unknown'), data);
            return origDcSend.call(this, data);
        };
    }

    if (typeof window.VideoDecoder === 'function') {
        const NativeVideoDecoder = window.VideoDecoder;
        window.VideoDecoder = function WrappedVideoDecoder(init) {
            let lastForwardedAt = 0;
            const origOutput = init && typeof init.output === 'function' ? init.output : null;
            const wrappedInit = {
                ...init,
                output: (frame) => {
                    if (window.__SIMULATE_LOW_FPS_DIP__) {
                        const now = performance.now();
                        // Throttle rendered output to ~22 FPS (< 38 FPS) while cleanly closing skipped frames
                        if ((now - lastForwardedAt) < 46) {
                            try { frame.close(); } catch (_err) {}
                            return;
                        }
                        lastForwardedAt = now;
                    }
                    if (origOutput) {
                        origOutput(frame);
                    } else {
                        try { frame.close(); } catch (_err) {}
                    }
                }
            };
            return new NativeVideoDecoder(wrappedInit);
        };
        window.VideoDecoder.isConfigSupported = NativeVideoDecoder.isConfigSupported.bind(NativeVideoDecoder);
        window.VideoDecoder.prototype = NativeVideoDecoder.prototype;
    }
})();
"""


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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


async def _wait_sidecar_stopped(timeout: float = 5.0) -> None:
    mgr = media_sidecar.get_global_sidecar()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not mgr.is_running() and _count_sidecar_procs() == 0:
            return
        await asyncio.sleep(0.1)
    media_sidecar.shutdown_global_sidecar()


def _snapshot_server_state() -> Dict[str, Any]:
    return {
        k: (list(v) if isinstance(v, list) else v)
        for k, v in open_desk.SERVER_STATE.items()
    }


def _restore_server_state(snap: Dict[str, Any]) -> None:
    open_desk.SERVER_STATE.clear()
    open_desk.SERVER_STATE.update(snap)
    open_desk.CONGESTION_CONTROLLER.set_user_ceiling(int(snap.get("max_bitrate_mbps", 25) or 25))


def test_backend_resolution_and_fps_lock() -> None:
    """Verify auto_scale_resolution=False default and strict res/FPS lock across RTT/frame spikes & preset switches."""
    print("--- [UNIT] Backend Resolution & Target FPS Lock ---")
    snap = _snapshot_server_state()
    orig_downscale_until = open_desk._ADAPTIVE_DOWNSCALE_UNTIL
    orig_interval_ms = open_desk._ROLLING_FRAME_INTERVAL_MS

    try:
        # 1) Default auto_scale_resolution must be False and exposed in payloads
        assert open_desk.SERVER_STATE.get("auto_scale_resolution") is False, (
            f"Expected default auto_scale_resolution=False, got {open_desk.SERVER_STATE.get('auto_scale_resolution')!r}"
        )
        cfg_payload = open_desk.build_stream_config_payload()
        gui_payload = open_desk.build_gui_status_payload()
        assert cfg_payload.get("auto_scale_resolution") is False, f"Missing auto_scale_resolution=False in stream payload: {cfg_payload}"
        assert gui_payload.get("auto_scale_resolution") is False, f"Missing auto_scale_resolution=False in GUI payload: {gui_payload}"

        # 2) Pin native/1080p/720p with auto_scale_resolution=False and simulate RTT > 200ms & frame interval > 35ms
        open_desk.apply_stream_config({
            "mode": "gaming",
            "resolution": "native",
            "target_fps": 120,
            "max_bitrate_mbps": 45,
            "auto_scale_resolution": False,
        })
        open_desk.SERVER_STATE["quality_preset"] = "game"
        open_desk.SERVER_STATE["current_rtt_ms"] = 240
        open_desk._ROLLING_FRAME_INTERVAL_MS = 41.5
        open_desk._ADAPTIVE_DOWNSCALE_UNTIL = 0.0

        w_nat, h_nat = open_desk._compute_effective_dimensions(1920, 1080, for_webrtc=True)
        assert (w_nat, h_nat) == (1920, 1080), (
            f"auto_scale_resolution=False failed to lock native 1080p under RTT=240ms / 41.5ms: got {(w_nat, h_nat)}"
        )

        # Explicitly pinned 1080p & 720p must stay locked regardless of RTT / slow frames
        for res_name, expected_dims in (("1080p", (1920, 1080)), ("720p", (1280, 720))):
            open_desk.apply_stream_config({"resolution": res_name, "auto_scale_resolution": False})
            open_desk.SERVER_STATE["current_rtt_ms"] = 310
            open_desk._ROLLING_FRAME_INTERVAL_MS = 48.0
            dims = open_desk._compute_effective_dimensions(1920, 1080, for_webrtc=True)
            assert dims == expected_dims, f"Pinned {res_name} changed under lag: {dims} != {expected_dims}"

        # Partial apply_stream_config must not clobber pinned resolution or target_fps
        open_desk.apply_stream_config({"mode": "gaming", "max_bitrate_mbps": 60})
        assert open_desk.SERVER_STATE["stream_resolution"] == "720p"
        assert int(open_desk.SERVER_STATE["target_fps"]) == 120

        # 3) When auto_scale_resolution=True on native game preset, high RTT/slow frame DOES downscale to 1280x720
        open_desk.apply_stream_config({"resolution": "native", "auto_scale_resolution": True})
        open_desk.SERVER_STATE["quality_preset"] = "game"
        open_desk.SERVER_STATE["current_rtt_ms"] = 240
        open_desk._ROLLING_FRAME_INTERVAL_MS = 40.0
        w_auto, h_auto = open_desk._compute_effective_dimensions(1920, 1080, for_webrtc=True)
        assert (w_auto, h_auto) == (1280, 720), f"Expected 1280x720 when auto_scale_resolution=True under lag, got {(w_auto, h_auto)}"

        # Re-lock auto_scale_resolution=False -> immediately restores native 1920x1080
        open_desk.apply_stream_config({"auto_scale_resolution": False})
        assert open_desk._compute_effective_dimensions(1920, 1080, for_webrtc=True) == (1920, 1080)

        # 4) apply_quality_preset must NEVER downgrade pinned resolution or lower target_fps
        open_desk.apply_stream_config({
            "mode": "gaming",
            "resolution": "1080p",
            "target_fps": 144,
            "auto_scale_resolution": False,
        })
        for preset in ("fast", "balanced", "crisp", "game"):
            applied = open_desk.apply_quality_preset(preset)
            assert applied == preset
            assert open_desk.SERVER_STATE["stream_resolution"] == "1080p", (
                f"apply_quality_preset({preset!r}) overwrote stream_resolution to {open_desk.SERVER_STATE['stream_resolution']!r}"
            )
            assert int(open_desk.SERVER_STATE["target_fps"]) >= 144, (
                f"apply_quality_preset({preset!r}) lowered target_fps to {open_desk.SERVER_STATE['target_fps']}"
            )
            assert open_desk._compute_effective_dimensions(1920, 1080, for_webrtc=True) == (1920, 1080)

        print("  [UNIT] Passed: auto_scale_resolution=False default, RTT>200ms/frame>35ms lock, apply_quality_preset preservation.")
    finally:
        open_desk._ADAPTIVE_DOWNSCALE_UNTIL = orig_downscale_until
        open_desk._ROLLING_FRAME_INTERVAL_MS = orig_interval_ms
        _restore_server_state(snap)


async def _get_render_state(page: Page) -> Dict[str, Any]:
    return await page.evaluate("() => window.__DESKLINE_RENDER_STATE__ || window.__OPENDESK_RENDER_STATE__ || {}")


async def _connect_and_wait_webcodecs(page: Page, url: str, timeout_s: float = 15.0) -> Dict[str, Any]:
    await page.goto(url, wait_until="domcontentloaded")
    await page.wait_for_selector("#view-session.active", timeout=10000)

    deadline = time.monotonic() + timeout_s
    last_state: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        last_state = await _get_render_state(page)
        frames = int(last_state.get("framesRendered", 0) or 0)
        r_mode = str(last_state.get("rendererMode", "") or "")
        if frames >= 5 and bool(last_state.get("wcActive")) and r_mode.startswith("webcodecs"):
            return last_state
        await page.wait_for_timeout(120)
    raise AssertionError(f"Timed out waiting for WebCodecs render state: {last_state}")


async def _drive_continuous_motion(page: Page, width: int, height: int, duration_s: float) -> None:
    """Continuously sweep pointer at ~60Hz across viewport so host DWM/capture has active motion."""
    steps = max(30, int(duration_s * 60))
    dt = duration_s / steps
    cx, cy = width * 0.5, height * 0.5
    for i in range(steps):
        tx = cx + 140.0 * ((i % 20) - 10) / 10.0
        ty = cy + 60.0 * (((i * 3) % 16) - 8) / 8.0
        try:
            await page.mouse.move(max(40.0, min(width - 40.0, tx)), max(60.0, min(height - 60.0, ty)))
        except Exception:
            pass
        await asyncio.sleep(dt)


async def _measure_fps_rates(
    page: Page,
    duration_s: float,
    viewport_w: int,
    viewport_h: int,
    drive_motion: bool = True,
) -> Dict[str, Any]:
    s0 = await _get_render_state(page)
    t0 = time.perf_counter()
    if drive_motion:
        await _drive_continuous_motion(page, viewport_w, viewport_h, duration_s)
    else:
        await asyncio.sleep(duration_s)
    s1 = await _get_render_state(page)
    elapsed = max(0.001, time.perf_counter() - t0)
    d_rendered = int(s1.get("framesRendered", 0) or 0) - int(s0.get("framesRendered", 0) or 0)
    d_decoded = int(s1.get("framesDecoded", 0) or 0) - int(s0.get("framesDecoded", 0) or 0)
    return {
        "elapsed": elapsed,
        "render_fps": d_rendered / elapsed,
        "decode_fps": d_decoded / elapsed,
        "d_rendered": d_rendered,
        "d_decoded": d_decoded,
        "start": s0,
        "end": s1,
    }


async def _wait_for_sidecar_and_server_config(
    expected_res_substr: str,
    expected_fps: int,
    timeout_s: float = 5.0,
) -> Dict[str, Any]:
    mgr = media_sidecar.get_global_sidecar()
    deadline = time.monotonic() + timeout_s
    last_stats: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        srv_fps = int(open_desk.SERVER_STATE.get("target_fps", 0) or 0)
        last_stats = mgr.get_stats(refresh=True) if mgr.is_running() else {}
        out_res = str(last_stats.get("output_resolution", "") or "")
        st_target_fps = int(last_stats.get("target_fps", 0) or 0)
        if srv_fps == expected_fps and expected_res_substr in out_res and (st_target_fps == expected_fps or float(last_stats.get("fps", 0) or 0) >= min(expected_fps * 0.7, 90.0)):
            return last_stats
        await asyncio.sleep(0.15)
    raise AssertionError(
        f"Sidecar/server did not apply {expected_res_substr}@{expected_fps} within {timeout_s}s: "
        f"SERVER_STATE(res={open_desk.SERVER_STATE.get('stream_resolution')}, target_fps={open_desk.SERVER_STATE.get('target_fps')}), "
        f"sidecar_stats={last_stats}"
    )


async def run_browser_e2e_checks() -> Dict[str, Any]:
    snap = _snapshot_server_state()
    orig_detect_text = game_input.detect_text_input_state
    orig_detect_game = game_input.detect_foreground_game

    port = _pick_free_port()
    open_desk.SERVER_STATE["port"] = port
    detected_ip = open_desk.get_primary_lan_ip() or "192.168.1.10"
    open_desk.SERVER_STATE["lan_ip"] = detected_ip
    open_desk.SERVER_STATE["lan_ips"] = [detected_ip]
    open_desk.SERVER_STATE["pin"] = ""
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["invite_single_use"] = False
    open_desk.SERVER_STATE["invite_require_approval"] = False
    open_desk.SERVER_STATE["invite_expiry_seconds"] = 0
    open_desk.SERVER_STATE["invite_expires_at"] = None
    open_desk.SERVER_STATE["quality_preset"] = "game"
    open_desk.SERVER_STATE["quality"] = 78
    open_desk.SERVER_STATE["scale"] = 1.00
    open_desk.SERVER_STATE["stream_mode"] = "gaming"
    open_desk.SERVER_STATE["stream_resolution"] = "native"
    open_desk.SERVER_STATE["target_fps"] = 60
    open_desk.SERVER_STATE["auto_scale_resolution"] = False
    open_desk.SERVER_STATE["max_bitrate_mbps"] = 25
    open_desk.CONGESTION_CONTROLLER.set_user_ceiling(25)
    open_desk.SERVER_STATE["active_bitrate_mbps"] = 25
    open_desk.SERVER_STATE["congestion_state"] = "optimal"
    open_desk.SERVER_STATE["dropped_frames"] = 0
    open_desk.regenerate_invite_token()
    inv_tok = open_desk.SERVER_STATE["invite_token"]
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    game_input.detect_text_input_state = lambda: {
        "active": False,
        "control": "",
        "reason": "none",
        "is_password": False,
        "cursor_ibeam": False,
        "focus_token": "",
    }
    game_input.detect_foreground_game = lambda: {
        "process": "",
        "title": "",
        "category": "desktop",
    }

    open_desk.ensure_webrtc_gaming_patched(144)
    app = open_desk.create_app()
    streamer_task = asyncio.create_task(open_desk.screen_streaming_worker())
    telemetry_task = asyncio.create_task(open_desk.run_gaming_telemetry_worker())
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()

    base_url = f"http://127.0.0.1:{port}"
    results: Dict[str, Any] = {}
    browser = None

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                channel="msedge",
                headless=True,
                args=EDGE_LAUNCH_ARGS,
            )
            ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            await ctx.add_init_script(INIT_SPY_AND_DIP_JS)
            page = await ctx.new_page()

            console_errors: List[str] = []
            page_errors: List[str] = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))

            try:
                # --------------------------------------------------------------
                # [E2E A] Pin 720p@60 & 1080p@60 + 4.2s Synthetic Transient Low-FPS Dip (<38 FPS)
                # --------------------------------------------------------------
                print("--- [E2E A] Pin 720p@60 & 1080p@60 + 4.2s Transient Low-FPS Dip (Zero Kill-Switch) ---")
                await _connect_and_wait_webcodecs(page, f"{base_url}/?invite={inv_tok}", timeout_s=15.0)
                await select_picture_setting(page, "#opt-stream-mode", "gaming")
                await page.wait_for_timeout(300)

                dip_results: Dict[str, Any] = {}
                for pin_res in ("720p", "1080p"):
                    await select_picture_setting(page, "#opt-resolution", pin_res)
                    await select_picture_setting(page, "#opt-target-fps", "60")
                    expected_dim = "1280x720" if pin_res == "720p" else "1920x1080"
                    await _wait_for_sidecar_and_server_config(expected_dim, 60, timeout_s=6.0)
                    await page.wait_for_timeout(500)

                    pre_state = await _get_render_state(page)
                    assert pre_state.get("autoScaleResolution") is False, f"autoScaleResolution != false: {pre_state}"
                    assert pre_state.get("userPinnedResolution") is True, f"userPinnedResolution != true: {pre_state}"
                    assert pre_state.get("userPinnedFps") is True, f"userPinnedFps != true: {pre_state}"
                    assert pre_state.get("streamResolution") == pin_res, f"Expected {pin_res}, got {pre_state}"

                    # Inject 4.2s transient low-FPS dip (< 38 FPS) + clear sent packets spy
                    await page.evaluate("() => { window.__sentPackets = []; window.__SIMULATE_LOW_FPS_DIP__ = true; }")
                    observed_low_fps: List[float] = []
                    for _tick in range(5):
                        await asyncio.sleep(0.85)
                        st = await _get_render_state(page)
                        observed_low_fps.append(float(st.get("realRenderedFps", 0) or 0))
                        assert st.get("streamResolution") == pin_res, (
                            f"Resolution downgraded during transient dip ({pin_res}): {st}"
                        )
                        assert st.get("streamResolution") not in ("270p", "480p"), (
                            f"Forbidden silent downgrade to 270p/480p: {st}"
                        )
                        assert st.get("webcodecsDisabledForSession") is False, (
                            f"WebCodecs permanently killed during transient dip: {st}"
                        )
                        assert st.get("rendererMode") != "canvas_2d", (
                            f"Renderer killed into canvas_2d JPEG during transient dip: {st}"
                        )

                    min_dip_fps = min(observed_low_fps)
                    assert min_dip_fps < 38.0, (
                        f"Synthetic dip did not drop realRenderedFps below 38 FPS (observed={observed_low_fps})"
                    )

                    # Also verify no wc_low_fps fallback packet was emitted
                    fallbacks = await page.evaluate(
                        "() => window.__sentPackets.filter(p => p.type === 'renderer_fallback')"
                    )
                    assert not any(f.get("reason") == "wc_low_fps" for f in fallbacks), (
                        f"Forbidden wc_low_fps renderer_fallback emitted: {fallbacks}"
                    )

                    # Release dip and verify smooth recovery back to ~60 FPS
                    await page.evaluate("() => { window.__SIMULATE_LOW_FPS_DIP__ = false; }")
                    await page.wait_for_timeout(1400)
                    rec = await _measure_fps_rates(page, 2.0, 1280, 800, drive_motion=True)
                    post_state = rec["end"]
                    assert post_state.get("streamResolution") == pin_res
                    assert post_state.get("webcodecsDisabledForSession") is False
                    assert rec["render_fps"] >= 50.0, (
                        f"Did not recover after transient dip on {pin_res}@60: {rec['render_fps']:.2f} FPS"
                    )
                    dip_results[pin_res] = {
                        "observed_dip_fps": observed_low_fps,
                        "recovered_fps": round(rec["render_fps"], 2),
                    }
                    print(
                        f"  Pin {pin_res}@60 dip test passed: dip_fps={observed_low_fps} -> "
                        f"recovered={rec['render_fps']:.2f} FPS, res={post_state.get('streamResolution')}"
                    )

                results["dip_lock"] = dip_results

                # --------------------------------------------------------------
                # [E2E B] Live set_stream_config 480p@120, 1080p@120, 1080p@144 + Dual FPS HUD
                # --------------------------------------------------------------
                print("--- [E2E B] Live 480p@120, 1080p@120, 1080p@144 + Dual FPS HUD + >=58 FPS ---")
                high_fps_results: Dict[str, Any] = {}
                for target_res, expected_wh, target_fps in (
                    ("480p", "480", 120),
                    ("1080p", "1920x1080", 120),
                    ("1080p", "1920x1080", 144),
                ):
                    await select_picture_setting(page, "#opt-resolution", target_res)
                    await select_picture_setting(page, "#opt-target-fps", str(target_fps))
                    sidecar_stats = await _wait_for_sidecar_and_server_config(expected_wh, target_fps, timeout_s=6.0)
                    await page.wait_for_timeout(800)

                    # Drive continuous motion and measure both decode/receive FPS and render FPS
                    rates = await _measure_fps_rates(page, 2.5, 1280, 800, drive_motion=True)
                    st_end = rates["end"]
                    sidecar_stats = media_sidecar.get_global_sidecar().get_stats(refresh=True)
                    sidecar_fps = float(sidecar_stats.get("fps", 0.0) or 0.0)
                    sidecar_target = int(sidecar_stats.get("target_fps", 0) or 0)
                    srv_target = int(open_desk.SERVER_STATE.get("target_fps", 0) or 0)
                    srv_cur_fps = int(open_desk.SERVER_STATE.get("current_fps", 0) or 0)
                    recv_fps = float(st_end.get("streamReceiveFps", 0) or 0)

                    assert srv_target == target_fps, f"Server target_fps clamped: {srv_target} != {target_fps}"
                    assert sidecar_target == target_fps, f"Sidecar target_fps clamped: {sidecar_target} != {target_fps} ({sidecar_stats})"
                    assert sidecar_fps >= 90.0 and srv_cur_fps >= 80, (
                        f"Sidecar/server FPS clamped below 120/144 target ({target_res}@{target_fps}): "
                        f"sidecar_fps={sidecar_fps}, srv_cur_fps={srv_cur_fps}, stats={sidecar_stats}"
                    )
                    assert rates["decode_fps"] >= 85.0 or recv_fps >= 85.0, (
                        f"Client receive/decode FPS clamped for {target_res}@{target_fps}: "
                        f"decode_fps={rates['decode_fps']:.2f}, streamReceiveFps={recv_fps}"
                    )
                    assert rates["render_fps"] >= 58.0 or max(rates["decode_fps"], recv_fps) >= 58.0, (
                        f"Continuous motion stream < 58 FPS: render={rates['render_fps']:.2f}, decode={rates['decode_fps']:.2f}"
                    )
                    # Verify actual rendered frame rate sustains >= 58 FPS on continuous stream
                    assert rates["render_fps"] >= 58.0, (
                        f"Rendered continuous motion FPS < 58.0 at {target_res}@{target_fps}: {rates['render_fps']:.2f}"
                    )

                    # Verify Dual FPS HUD & 60Hz cap indicator when displayRefreshHz <= 65
                    hud_info = await page.evaluate("""() => {
                        const sf = document.getElementById('stat-fps');
                        const capEl = document.getElementById('stat-hz-cap') || document.getElementById('stat-fps-cap');
                        return {
                            statFpsText: sf ? sf.textContent.trim() : '',
                            statFpsTitle: sf ? (sf.getAttribute('title') || '') : '',
                            capText: capEl ? capEl.textContent.trim() : '',
                            capVisible: capEl ? capEl.classList.contains('visible') : false,
                            hudBarText: (document.getElementById('session-top-hud')?.textContent || '').trim()
                        };
                    }""")
                    disp_hz = float(st_end.get("displayRefreshHz", 60) or 60)
                    if disp_hz <= 65.0:
                        assert "/" in hud_info["statFpsText"], (
                            f"Dual FPS HUD missing 'render/stream' format at {target_fps} FPS (disp_hz={disp_hz}): {hud_info}"
                        )
                        assert hud_info["capVisible"] and "hz cap" in hud_info["capText"].lower(), (
                            f"Missing '60Hz cap' badge when displayRefreshHz={disp_hz} and target={target_fps}: {hud_info}"
                        )

                    key = f"{target_res}@{target_fps}"
                    high_fps_results[key] = {
                        "render_fps": round(rates["render_fps"], 2),
                        "decode_fps": round(rates["decode_fps"], 2),
                        "streamReceiveFps": round(recv_fps, 2),
                        "sidecar_fps": round(sidecar_fps, 2),
                        "displayRefreshHz": disp_hz,
                        "stat_fps": hud_info["statFpsText"],
                    }
                    print(
                        f"  {key}: render={rates['render_fps']:.2f} decode={rates['decode_fps']:.2f} "
                        f"recv={recv_fps:.1f} sidecar={sidecar_fps:.1f} HUD='{hud_info['statFpsText']}'"
                    )

                results["high_fps"] = high_fps_results

                assert len(console_errors) == 0, f"Console errors encountered: {console_errors}"
                assert len(page_errors) == 0, f"Page errors encountered: {page_errors}"
            finally:
                await ctx.close()
    finally:
        game_input.detect_text_input_state = orig_detect_text
        game_input.detect_foreground_game = orig_detect_game
        for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
            try:
                await pc.close()
            except Exception:
                pass
        open_desk.WEBRTC_PEER_CONNECTIONS.clear()

        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=10.0)
            except Exception:
                pass

        for ws in list(open_desk.connected_clients):
            try:
                await ws.close()
            except Exception:
                pass
        open_desk.connected_clients.clear()
        open_desk.authenticated_clients.clear()
        open_desk.WEBCODECS_WS_CLIENTS.clear()

        for task in (streamer_task, telemetry_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        await runner.cleanup()
        media_sidecar.shutdown_global_sidecar()
        await _wait_sidecar_stopped()
        _restore_server_state(snap)
        open_desk.clear_failed_pin_attempts("127.0.0.1")

    return results


def main() -> int:
    test_backend_resolution_and_fps_lock()
    e2e_results = asyncio.run(run_browser_e2e_checks())
    time.sleep(0.3)
    stray = _count_sidecar_procs()
    assert stray == 0, f"STRAY_PROCS={stray} opendesk-media processes remain!"
    summary = {"status": "PASS", "stray_procs": stray, **e2e_results}
    print(f"\nALL GAMING FPS & RESOLUTION LOCK TESTS PASSED: {json.dumps(summary)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
