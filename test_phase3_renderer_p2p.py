"""Phase 3 Proof Suite: WebCodecs+WebGL2 Renderer, Direct P2P ICE/STUN, ODWC Framing & AIMD Congestion Control."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from typing import Any, Dict, List

import aiohttp
import psutil
from aiohttp import web
from playwright.async_api import async_playwright

import game_input
import media_sidecar
import open_desk

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("TestPhase3")

TEST_PORT = 18093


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


def test_sidecar_live_bitrate_reconfigure() -> None:
    logger.info("--- [P3 CHECK 1] Native Sidecar Zero-Stall Bitrate Reconfigure (1080p @ 120 FPS) ---")
    mgr = media_sidecar.MediaSidecarManager()
    assert mgr.is_available(), f"Compiled opendesk-media.exe missing: {mgr.executable_path()}"
    try:
        started = mgr.start({
            "width": 1920,
            "height": 1080,
            "fps": 120,
            "bitrate_mbps": 40,
            "codec": "h264",
            "mode": "gaming",
            "source": "gpu_surface",
        })
        assert started, "Sidecar failed to start for Check 1"

        p1 = mgr.wait_next_packet(last_seq=0, timeout=4.0)
        assert p1 is not None and p1.width == 1920 and p1.height == 1080, f"Invalid initial packet: {p1}"

        t0 = time.perf_counter()
        ok_down = mgr.update_bitrate(12)
        rpc_down_ms = (time.perf_counter() - t0) * 1000.0
        assert ok_down and rpc_down_ms < 50.0, f"update_bitrate(12) failed or slow: ok={ok_down} {rpc_down_ms:.2f}ms"

        time.sleep(0.25)
        p2 = mgr.wait_next_packet(last_seq=p1.seq, timeout=0.6)
        assert p2 is not None and p2.seq > p1.seq, f"Stream stalled after step-down: p1={p1.seq}, p2={p2}"

        t1 = time.perf_counter()
        ok_up = mgr.update_bitrate(35)
        rpc_up_ms = (time.perf_counter() - t1) * 1000.0
        assert ok_up and rpc_up_ms < 50.0, f"update_bitrate(35) failed or slow: ok={ok_up} {rpc_up_ms:.2f}ms"

        time.sleep(0.25)
        p3 = mgr.wait_next_packet(last_seq=p2.seq, timeout=0.6)
        assert p3 is not None and p3.seq > p2.seq, f"Stream stalled after step-up: p2={p2.seq}, p3={p3}"

        st = mgr.get_stats(refresh=True)
        logger.info(
            "✓ [P3 CHECK 1] Passed: encoder=%s fps=%.1f mbps=%.1f rpc=(%.2fms, %.2fms) seq=(%d->%d->%d)",
            st.get("encoder"),
            float(st.get("fps", 0.0) or 0.0),
            float(st.get("effective_bitrate_mbps", 0.0) or 0.0),
            rpc_down_ms,
            rpc_up_ms,
            p1.seq,
            p2.seq,
            p3.seq,
        )
    finally:
        mgr.stop()


def test_congestion_controller_aimd() -> None:
    logger.info("--- [P3 CHECK 2] Deterministic AIMD StreamCongestionController ---")
    now_t = [100.0]
    ctrl = open_desk.StreamCongestionController(user_max_mbps=60, min_mbps=4, clock=lambda: now_t[0])

    # Baseline clean telemetry (25ms)
    res0 = ctrl.record_feedback({"rtt_ms": 24, "jitter_ms": 2.0, "packet_loss_pct": 0.0, "decode_queue": 0, "dropped_frames": 0})
    assert res0 is None and ctrl.snapshot()["active_mbps"] == 60

    # Spike 1: high packet loss & high RTT -> step down (60 * 0.72 = 43)
    now_t[0] += 2.0
    br1 = ctrl.record_feedback({"rtt_ms": 180, "jitter_ms": 28.0, "packet_loss_pct": 4.2, "decode_queue": 3, "dropped_frames": 2})
    assert br1 is not None and br1 < 60, f"Expected congestion step-down, got {br1}"
    assert ctrl.snapshot()["state"] == "congested"

    # Within 1.5s cooldown -> must NOT oscillate repeatedly
    now_t[0] += 0.5
    br_cool = ctrl.record_feedback({"rtt_ms": 195, "jitter_ms": 30.0, "packet_loss_pct": 5.0, "decode_queue": 3, "dropped_frames": 1})
    assert br_cool is None, f"Cooldown violated: {br_cool}"

    # Repeated congestion past cooldowns must clamp cleanly at min_mbps=4 floor
    for _ in range(12):
        now_t[0] += 2.0
        ctrl.record_feedback({"rtt_ms": 210, "jitter_ms": 35.0, "packet_loss_pct": 6.0, "decode_queue": 4, "dropped_frames": 3})
    assert ctrl.snapshot()["active_mbps"] == 4, f"Expected 4 Mbps floor, got {ctrl.snapshot()}"

    # Sustained clean 3s+ intervals -> smooth additive recovery back toward user_max_mbps (60)
    recovered_vals: List[int] = []
    for _ in range(25):
        now_t[0] += 3.2
        rv = ctrl.record_feedback({"rtt_ms": 18, "jitter_ms": 1.2, "packet_loss_pct": 0.0, "decode_queue": 0, "dropped_frames": 0})
        if rv is not None:
            recovered_vals.append(rv)
    snap_end = ctrl.snapshot()
    assert len(recovered_vals) >= 2, f"Expected stepped AIMD recovery, got {recovered_vals}"
    assert snap_end["active_mbps"] == 60 and snap_end["state"] == "optimal", f"Expected full recovery to 60/optimal: {snap_end}"

    # User ceiling update resets cleanly
    assert ctrl.set_user_ceiling(25) == 25
    assert ctrl.snapshot()["active_mbps"] == 25
    logger.info("✓ [P3 CHECK 2] Passed: AIMD step-down -> 4 Mbps floor -> smooth recovery (%s).", recovered_vals)


def test_odwc_framing_roundtrip() -> None:
    logger.info("--- [P3 CHECK 3] ODWC 28-Byte Framing & Chunked Reassembly Round-Trip ---")
    # Multi-chunk keyframe (45,000 bytes -> 3 chunks)
    kf_payload = bytes((i * 73 + 11) & 0xFF for i in range(45000))
    chunks = open_desk.pack_odwc_chunks(
        pkt_data=kf_payload,
        frame_seq=77,
        is_keyframe=True,
        codec_id=1,
        width=1920,
        height=1080,
        pts_us=1234567890,
        adaptive_idle=False,
    )
    assert len(chunks) == 3, f"Expected 3 chunks for 45000B, got {len(chunks)}"
    reassembled = bytearray()
    for idx, ch in enumerate(chunks):
        magic, seq, c_idx, c_tot, flags, cid, w, h, resv, pts = open_desk.ODWC_HEADER_STRUCT.unpack(ch[:28])
        assert magic == b"ODWC"
        assert seq == 77 and c_idx == idx and c_tot == 3
        assert flags == 1 and cid == 1 and w == 1920 and h == 1080 and resv == 0 and pts == 1234567890
        reassembled.extend(ch[28:])
    assert bytes(reassembled) == kf_payload, "Multi-chunk ODWC reassembly mismatch"

    # Single-chunk delta
    delta_payload = b"\x00\x00\x00\x01\x41\x9A\x22\x33"
    d_chunks = open_desk.pack_odwc_chunks(delta_payload, 78, False, 2, 3840, 2160, 998877, True)
    assert len(d_chunks) == 1
    magic, seq, c_idx, c_tot, flags, cid, w, h, _resv, pts = open_desk.ODWC_HEADER_STRUCT.unpack(d_chunks[0][:28])
    assert (magic, seq, c_idx, c_tot, flags, cid, w, h, pts) == (b"ODWC", 78, 0, 1, 2, 2, 3840, 2160, 998877)
    assert d_chunks[0][28:] == delta_payload
    logger.info("✓ [P3 CHECK 3] Passed: ODWC 28B header & 3-chunk/1-chunk reassembly verified.")


async def run_server_and_playwright_checks() -> None:
    snap = dict(open_desk.SERVER_STATE)
    open_desk.SERVER_STATE["port"] = TEST_PORT
    detected_ip = open_desk.get_primary_lan_ip() or "192.168.1.10"
    open_desk.SERVER_STATE["lan_ip"] = detected_ip
    open_desk.SERVER_STATE["lan_ips"] = [detected_ip]
    open_desk.SERVER_STATE["pin"] = ""
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["invite_single_use"] = False
    open_desk.SERVER_STATE["invite_require_approval"] = False
    open_desk.SERVER_STATE["invite_expiry_seconds"] = 0
    open_desk.SERVER_STATE["invite_expires_at"] = None
    open_desk.SERVER_STATE["stream_mode"] = "gaming"
    open_desk.SERVER_STATE["stream_resolution"] = "1080p"
    open_desk.SERVER_STATE["target_fps"] = 60
    open_desk.SERVER_STATE["max_bitrate_mbps"] = 30
    open_desk.CONGESTION_CONTROLLER.set_user_ceiling(30)
    open_desk.SERVER_STATE["active_bitrate_mbps"] = 30
    open_desk.SERVER_STATE["congestion_state"] = "optimal"
    open_desk.regenerate_invite_token()
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    orig_detect_text = game_input.detect_text_input_state
    orig_detect_game = game_input.detect_foreground_game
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

    app = open_desk.create_app()
    streamer_task = asyncio.create_task(open_desk.screen_streaming_worker())
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", TEST_PORT)
    await site.start()
    base_url = f"http://127.0.0.1:{TEST_PORT}"

    try:
        async with aiohttp.ClientSession() as session:
            logger.info("--- [P3 CHECK 4] Direct P2P ICE/STUN Endpoint, WebRTC Offer & 403 Guards ---")
            async with session.get(f"{base_url}/api/webrtc/ice-config") as resp:
                assert resp.status == 200
                ice_cfg = await resp.json()
                urls = ice_cfg["ice_servers"][0]["urls"]
                assert len(urls) >= 5, f"Expected >=5 STUN URLs, got {urls}"
                assert any("google.com" in u for u in urls) and any("cloudflare.com" in u for u in urls)
                assert ice_cfg.get("prefer_direct_p2p") is True

            cf_headers = {"X-Forwarded-For": "203.0.113.55"}
            async with session.post(f"{base_url}/api/stream/config", headers=cf_headers, json={"max_bitrate_mbps": 50}) as resp:
                assert resp.status == 403, f"Expected 403 for spoofed remote POST /api/stream/config, got {resp.status}"
            async with session.get(f"{base_url}/api/media/probe", headers=cf_headers) as resp:
                assert resp.status == 403, f"Expected 403 for spoofed remote GET /api/media/probe, got {resp.status}"

            async with session.get(f"{base_url}/api/info") as resp:
                assert resp.status == 200
                info = await resp.json()
                assert "ice_servers" in info and len(info["ice_servers"][0]["urls"]) >= 5
                inv_tok = info["invite_token"]
            logger.info("✓ [P3 CHECK 4] Passed: ICE/STUN config (%d STUN servers) + 403 guards.", len(urls))

            logger.info("--- [P3 CHECK 5] Live Playwright WebCodecs+WebGL2 (Desktop 1280x800 & Mobile 844x390) + Safari Fallback ---")
            async with async_playwright() as p:
                browser = await p.chromium.launch(channel="msedge", headless=True)
                try:
                    # 5A. Desktop 1280x800 live WebCodecs + WebGL2 + congestion spike
                    ctx_desk = await browser.new_context(viewport={"width": 1280, "height": 800})
                    page = await ctx_desk.new_page()
                    console_errs: List[str] = []
                    page_errs: List[str] = []
                    page.on("console", lambda m: console_errs.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errs.append(str(e)))

                    await page.goto(f"{base_url}/?invite={inv_tok}", wait_until="domcontentloaded")
                    await page.wait_for_selector("#view-session.active", timeout=10000)

                    # Wait for WebRTC P2P + WebCodecs VideoDecoder + WebGL2/2D to render >= 2 real frames
                    r_state: Dict[str, Any] = {}
                    deadline = time.monotonic() + 12.0
                    while time.monotonic() < deadline:
                        r_state = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__")
                        if (
                            int(r_state.get("framesRendered", 0)) >= 2
                            and str(r_state.get("transportMode", "")).startswith("p2p")
                            and int(r_state.get("decodeQueueSize", 99)) <= 2
                        ):
                            break
                        await page.wait_for_timeout(150)

                    assert r_state.get("webcodecsSupported") is True, f"Edge must support WebCodecs: {r_state}"
                    assert str(r_state.get("transportMode", "")).startswith("p2p"), f"Expected WebRTC P2P transport first, got {r_state}"
                    assert r_state.get("renderer") in ("webcodecs_webgl2", "webcodecs_2d"), f"Expected WebCodecs renderer, got {r_state}"
                    assert int(r_state.get("framesRendered", 0)) >= 2, f"Expected >= 2 rendered WebCodecs frames, got {r_state}"
                    assert int(r_state.get("decodeQueueSize", 99)) <= 2, f"Decode queue backed up: {r_state}"

                    hud_vals = await page.evaluate("""() => ({
                        renderer: (document.getElementById('stat-renderer')?.textContent || '').trim(),
                        transport: (document.getElementById('stat-transport')?.textContent || '').trim(),
                        drops: (document.getElementById('stat-drops')?.textContent || '').trim(),
                        glDisplay: getComputedStyle(document.getElementById('webgl-canvas')).display,
                        glW: document.getElementById('webgl-canvas').width,
                        glH: document.getElementById('webgl-canvas').height,
                        overflow: document.documentElement.scrollWidth - window.innerWidth
                    })""")
                    assert hud_vals["overflow"] <= 0, f"Desktop horizontal overflow: {hud_vals}"
                    assert "WebCodecs" in hud_vals["renderer"], f"HUD renderer chip mismatch: {hud_vals}"
                    if r_state.get("renderer") == "webcodecs_webgl2":
                        assert hud_vals["glDisplay"] == "block" and hud_vals["glW"] > 0 and hud_vals["glH"] > 0, hud_vals

                    # Simulate sustained net_feedback congestion over live connection -> verify active bitrate steps down
                    open_desk.CONGESTION_CONTROLLER.last_step_down_ts = -1e9
                    new_br = open_desk.handle_client_net_feedback({
                        "rtt_ms": 175,
                        "jitter_ms": 30.0,
                        "packet_loss_pct": 4.5,
                        "decode_queue": 3,
                        "dropped_frames": 2,
                        "renderer": r_state.get("renderer"),
                        "transport_mode": r_state.get("transportMode"),
                    })
                    assert new_br is not None and new_br < 30, f"Expected dynamic step-down < 30 Mbps, got {new_br}"
                    assert open_desk.SERVER_STATE["active_bitrate_mbps"] == new_br

                    # Verify input remains completely unblocked after bitrate shift
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(120)
                    r_after = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__")
                    assert int(r_after.get("framesRendered", 0)) >= int(r_state.get("framesRendered", 0)), f"Render stalled after congestion shift: {r_state} -> {r_after}"
                    assert not console_errs and not page_errs, f"Desktop console/page errors: {console_errs} / {page_errs}"
                    await ctx_desk.close()

                    # 5B. Mobile Landscape 844x390 live WebCodecs + Game Overlay 0 overflow
                    ctx_mob = await browser.new_context(viewport={"width": 844, "height": 390}, has_touch=True, is_mobile=True)
                    mob_page = await ctx_mob.new_page()
                    mob_c_errs: List[str] = []
                    mob_p_errs: List[str] = []
                    mob_page.on("console", lambda m: mob_c_errs.append(m.text) if m.type == "error" else None)
                    mob_page.on("pageerror", lambda e: mob_p_errs.append(str(e)))
                    await mob_page.goto(f"{base_url}/?invite={inv_tok}", wait_until="domcontentloaded")
                    await mob_page.wait_for_selector("#view-session.active", timeout=10000)
                    mob_state: Dict[str, Any] = {}
                    deadline = time.monotonic() + 12.0
                    while time.monotonic() < deadline:
                        mob_state = await mob_page.evaluate("() => window.__OPENDESK_RENDER_STATE__")
                        if int(mob_state.get("framesRendered", 0)) >= 2:
                            break
                        await mob_page.wait_for_timeout(150)
                    assert int(mob_state.get("framesRendered", 0)) >= 2, f"Mobile WebCodecs did not render: {mob_state}"
                    mob_overflow = await mob_page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    assert mob_overflow <= 0, f"Mobile landscape 844x390 horizontal overflow: {mob_overflow}px"
                    assert not mob_c_errs and not mob_p_errs, f"Mobile console/page errors: {mob_c_errs} / {mob_p_errs}"
                    await ctx_mob.close()

                    # 5C. Simulated Safari / legacy browser without WebCodecs -> automatic graceful fallback
                    ctx_fb = await browser.new_context(viewport={"width": 1280, "height": 800})
                    fb_page = await ctx_fb.new_page()
                    fb_c_errs: List[str] = []
                    fb_p_errs: List[str] = []
                    fb_page.on("console", lambda m: fb_c_errs.append(m.text) if m.type == "error" else None)
                    fb_page.on("pageerror", lambda e: fb_p_errs.append(str(e)))
                    await fb_page.add_init_script("try { delete window.VideoDecoder; delete window.EncodedVideoChunk; } catch (e) {}")
                    await fb_page.goto(f"{base_url}/?invite={inv_tok}", wait_until="domcontentloaded")
                    await fb_page.wait_for_selector("#view-session.active", timeout=10000)
                    await fb_page.wait_for_timeout(1500)

                    fb_state = await fb_page.evaluate("""() => ({
                        rs: window.__OPENDESK_RENDER_STATE__,
                        videoDisp: getComputedStyle(document.getElementById('remote-video')).display,
                        canvasDisp: getComputedStyle(document.getElementById('display-canvas')).display,
                        wcDisp: getComputedStyle(document.getElementById('webgl-canvas')).display
                    })""")
                    assert fb_state["rs"]["webcodecsSupported"] is False
                    assert fb_state["rs"]["wcActive"] is False
                    assert fb_state["wcDisp"] == "none"
                    assert fb_state["videoDisp"] == "block" or fb_state["canvasDisp"] == "block", f"Fallback surface not active: {fb_state}"
                    assert not fb_c_errs and not fb_p_errs, f"Fallback console/page errors: {fb_c_errs} / {fb_p_errs}"
                    await ctx_fb.close()

                    logger.info(
                        "✓ [P3 CHECK 5] Passed: Desktop=%s (%d frames, queue=%d, transport=%s), Mobile=%s (%d frames, 0 overflow), Fallback=%s (0 errors).",
                        r_state.get("renderer"),
                        int(r_state.get("framesRendered", 0)),
                        int(r_state.get("decodeQueueSize", 0)),
                        r_state.get("transportMode"),
                        mob_state.get("renderer"),
                        int(mob_state.get("framesRendered", 0)),
                        fb_state["rs"].get("renderer"),
                    )
                finally:
                    for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
                        try:
                            await asyncio.wait_for(pc.close(), timeout=3.0)
                        except Exception:
                            pass
                    open_desk.WEBRTC_PEER_CONNECTIONS.clear()
                    try:
                        await asyncio.wait_for(browser.close(), timeout=10.0)
                    except Exception:
                        pass
    finally:
        game_input.detect_text_input_state = orig_detect_text
        game_input.detect_foreground_game = orig_detect_game
        for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
            try:
                await pc.close()
            except Exception:
                pass
        open_desk.WEBRTC_PEER_CONNECTIONS.clear()
        streamer_task.cancel()
        try:
            await streamer_task
        except asyncio.CancelledError:
            pass
        await runner.cleanup()
        media_sidecar.shutdown_global_sidecar()
        open_desk.SERVER_STATE.clear()
        open_desk.SERVER_STATE.update(snap)
        open_desk.clear_failed_pin_attempts("127.0.0.1")


def main() -> int:
    test_sidecar_live_bitrate_reconfigure()
    test_congestion_controller_aimd()
    test_odwc_framing_roundtrip()
    asyncio.run(run_server_and_playwright_checks())
    time.sleep(0.25)
    stray = _count_sidecar_procs()
    assert stray == 0, f"Stray opendesk-media processes remain: {stray}"
    print("\nALL PHASE 3 PROOF CHECKS PASSED (EXIT 0, 0 STRAY PROCS)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
