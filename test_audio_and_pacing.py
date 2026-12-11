"""Verification suite for Host System Audio Streaming (WASAPI WebRTC Opus + WS ODAD) & FPS Consistency."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from typing import Any, Dict, List

import aiohttp
from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription
import numpy as np
from playwright.async_api import async_playwright
import psutil

import media_sidecar
import open_desk
import wasapi_audio

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("TestAudioAndPacing")

TEST_PORT = 18096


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


def test_wasapi_loopback_unit() -> None:
    logger.info("--- [UNIT 1] Pure Ctypes WASAPI Loopback Capture, Downsample & Host Mute ---")
    mgr = wasapi_audio.get_global_audio()
    sub = mgr.subscribe()
    try:
        chunks = []
        t0 = time.perf_counter()
        while len(chunks) < 10 and (time.perf_counter() - t0) < 2.0:
            c = sub.wait_chunk(0.2)
            if c is not None:
                chunks.append(c)
        assert len(chunks) == 10, f"Expected 10 chunks, got {len(chunks)}"
        assert all(len(c.pcm48k) == 3840 for c in chunks)

        st = mgr.get_status()
        assert st["available"] is True and st["capturing"] is True, f"Bad WASAPI status: {st}"
        assert st["subscribers"] >= 1

        mgr.set_host_muted(True)
        time.sleep(0.05)
        while sub.get_nowait() is not None:
            pass
        mc = sub.wait_chunk(0.25)
        assert mc is not None and mc.is_silent is True and mc.pcm48k == wasapi_audio.SILENCE_20MS
        mgr.set_host_muted(False)

        # Synthetic tone -> non-silent detection & exact 1,920-byte 24kHz decimation
        tone = (np.sin(np.linspace(0, 2 * np.pi * 8, 960)) * 12000).astype(np.int16)
        stereo = np.column_stack([tone, tone]).tobytes()
        assert len(stereo) == 3840
        down = wasapi_audio.downsample_48k_to_24k_stereo(stereo)
        assert len(down) == 1920
        assert int(np.max(np.abs(np.frombuffer(down, dtype=np.int16)))) > 5000
    finally:
        sub.close()
    time.sleep(0.08)
    st_after = mgr.get_status()
    assert st_after["capturing"] is False and st_after["subscribers"] == 0, f"Thread not stopped: {st_after}"
    logger.info("✓ [UNIT 1] Passed: WASAPI loopback (%s), mute strict zeros, 24k downsample, clean unsubscribe.", st_after["device_name"])


def test_sidecar_bounded_ring_unit() -> None:
    logger.info("--- [UNIT 2] Sidecar Bounded Packet Ring & Gap Detection ---")
    mgr = media_sidecar.MediaSidecarManager()
    ring_cap = int(mgr._packet_ring.maxlen or 12)
    # Push (ring_cap + 2) P-frames directly into the ring -> oldest 2 dropped -> gap_detected=True
    for idx in range(1, ring_cap + 3):
        pkt = media_sidecar.SidecarPacket(
            codec="h264",
            is_keyframe=(idx == 1),
            width=1920,
            height=1080,
            pts_us=idx * 16666,
            capture_ms=0.5,
            encode_ms=2.0,
            data=b"\x00\x00\x00\x01\x65" + bytes([idx]),
            seq=idx,
            received_at=time.perf_counter(),
        )
        with mgr._pkt_cond:
            mgr._packet_ring.append(pkt)
            mgr._packet_seq = idx
            mgr._latest_packet = pkt

    p_first, gap_first = mgr.pop_next_packet_nowait(last_seq=1)
    assert p_first is not None and p_first.seq == 3 and gap_first is True, f"Expected seq=3 gap=True, got {p_first}, {gap_first}"
    p_next, gap_next = mgr.pop_next_packet_nowait(last_seq=3)
    assert p_next is not None and p_next.seq == 4 and gap_next is False, f"Expected seq=4 gap=False, got {p_next}, {gap_next}"
    logger.info("✓ [UNIT 2] Passed: Bounded %d-packet ring preserves sequence order and flags gaps accurately.", ring_cap)


async def test_audio_track_and_sdp_compat() -> None:
    logger.info("--- [UNIT 3] DesktopAudioStreamTrack Silence/Auth & WebRTC Audio+Video vs Video-Only SDP ---")
    auth_flag = [False]
    muted_flag = [False]
    track = open_desk.DesktopAudioStreamTrack(auth_flag=auth_flag, client_muted_flag=muted_flag)
    try:
        # Unauthenticated -> must produce strict silence frame (960 samples @ 48kHz)
        f_unauth = await track.recv()
        assert f_unauth.sample_rate == 48000 and f_unauth.samples == 960
        assert not np.any(f_unauth.to_ndarray()), "Unauthenticated client must never receive audio!"

        auth_flag[0] = True
        muted_flag[0] = True
        f_muted = await track.recv()
        assert f_muted.samples == 960 and not np.any(f_muted.to_ndarray()), "Muted client must receive silence!"
    finally:
        track.stop()

    # Check both audio+video offer AND legacy video-only offer against create_webrtc_peer_connection
    pc_av = RTCPeerConnection()
    pc_v = RTCPeerConnection()
    pc_srv_av = None
    pc_srv_v = None
    try:
        pc_av.addTransceiver("video", direction="recvonly")
        pc_av.addTransceiver("audio", direction="recvonly")
        off_av = await pc_av.createOffer()
        assert "m=audio " in off_av.sdp
        pc_srv_av = await open_desk.create_webrtc_peer_connection(peer_ip="127.0.0.1", prefer_codec="h264", enable_audio=True)
        await pc_srv_av.setRemoteDescription(RTCSessionDescription(sdp=off_av.sdp, type=off_av.type))
        ans_av = await pc_srv_av.createAnswer()
        assert "m=audio " in ans_av.sdp and "opus" in ans_av.sdp.lower(), "Audio m-line or Opus missing from answer!"

        pc_v.addTransceiver("video", direction="recvonly")
        off_v = await pc_v.createOffer()
        assert "m=audio " not in off_v.sdp
        pc_srv_v = await open_desk.create_webrtc_peer_connection(peer_ip="127.0.0.1", prefer_codec="h264", enable_audio=False)
        await pc_srv_v.setRemoteDescription(RTCSessionDescription(sdp=off_v.sdp, type=off_v.type))
        ans_v = await pc_srv_v.createAnswer()
        assert "m=audio " not in ans_v.sdp
    finally:
        for p in (pc_av, pc_v, pc_srv_av, pc_srv_v):
            if p is not None:
                try:
                    await p.close()
                except Exception:
                    pass
    open_desk.WEBRTC_PEER_CONNECTIONS.clear()
    logger.info("✓ [UNIT 3] Passed: DesktopAudioStreamTrack auth/mute safety + both AV Opus and Video-Only SDP compatible.")


async def run_server_e2e() -> None:
    open_desk.SERVER_STATE["numeric_id"] = open_desk.get_or_create_numeric_id()
    open_desk.SERVER_STATE["pin"] = ""
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["wan_active"] = False
    open_desk.SERVER_STATE["stream_mode"] = "gaming"
    open_desk.SERVER_STATE["stream_resolution"] = "1080p"
    open_desk.SERVER_STATE["target_fps"] = 60
    open_desk.SERVER_STATE["max_bitrate_mbps"] = 35
    open_desk.SERVER_STATE["preferred_codec"] = "auto"
    open_desk.SERVER_STATE["audio_muted"] = False
    wasapi_audio.get_global_audio().set_host_muted(False)

    app = open_desk.create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", TEST_PORT)
    await site.start()

    bg_tasks = [
        asyncio.create_task(open_desk.screen_streaming_worker()),
        asyncio.create_task(open_desk.run_gaming_telemetry_worker()),
    ]
    await asyncio.sleep(0.5)

    try:
        # 1. Test /api/audio/config GET + strict 403 remote guard + local toggle
        async with aiohttp.ClientSession() as http:
            async with http.get(f"http://127.0.0.1:{TEST_PORT}/api/audio/config") as resp:
                assert resp.status == 200
                cfg0 = await resp.json()
                assert cfg0["audio_available"] is True and cfg0["audio_muted"] is False

            async with http.post(
                f"http://127.0.0.1:{TEST_PORT}/api/audio/config",
                json={"audio_muted": True},
                headers={"CF-Connecting-IP": "203.0.113.77"},
            ) as resp_remote:
                assert resp_remote.status == 403, f"Expected 403 remote block, got {resp_remote.status}"

            async with http.post(
                f"http://127.0.0.1:{TEST_PORT}/api/audio/config",
                json={"audio_muted": True},
            ) as resp_loc:
                assert resp_loc.status == 200
                cfg1 = await resp_loc.json()
                assert cfg1["audio_muted"] is True
                assert wasapi_audio.get_global_audio().is_host_muted() is True

            async with http.post(
                f"http://127.0.0.1:{TEST_PORT}/api/audio/config",
                json={"audio_muted": False},
            ) as resp_unmute:
                assert resp_unmute.status == 200
                assert wasapi_audio.get_global_audio().is_host_muted() is False
        logger.info("✓ [INT 1] Passed: /api/audio/config GET/POST local 200 & remote CF-Connecting-IP 403 guard.")

        # 2. Playwright E2E: Audio Mute Controls + WebRTC Audio Routing + 5x1s Consistent 60 FPS Stability
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel="msedge",
                headless=True,
                args=["--autoplay-policy=no-user-gesture-required"],
            )
            page_errors: List[str] = []
            console_errors: List[str] = []
            try:
                # A. Desktop 1280x800: WebRTC Audio + 5-second Consistent FPS Check
                ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
                page = await ctx.new_page()
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

                await page.goto(f"http://127.0.0.1:{TEST_PORT}/", wait_until="domcontentloaded")
                await page.wait_for_selector("#btn-mobile-connect-self", state="visible", timeout=10000)
                await page.click("#btn-mobile-connect-self")
                await page.wait_for_selector("#view-session.active", timeout=10000)

                for _ in range(40):
                    st = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__")
                    if st["wcActive"] and st["realRenderedFps"] >= 55 and st["decodeQueueSize"] <= 2:
                        break
                    await asyncio.sleep(0.25)
                await asyncio.sleep(1.5)  # Allow initial keyframe burst to settle before 5x1s stability window

                fps_samples: List[int] = []
                for _sec_idx in range(5):
                    await asyncio.sleep(1.0)
                    st = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__")
                    fps_samples.append(int(st["realRenderedFps"]))
                final_st = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__")
                audio_dom = await page.evaluate("""() => {
                    const v = document.getElementById('remote-video');
                    const a = document.getElementById('remote-audio');
                    const b = document.getElementById('btn-audio-mute');
                    return {
                        videoMuted: Boolean(v && v.muted),
                        audioExists: Boolean(a),
                        audioMutedAttr: Boolean(a && a.muted),
                        btnText: b ? b.textContent.trim() : '',
                    };
                }""")
                avg_fps = sum(fps_samples) / len(fps_samples)
                min_fps = min(fps_samples)
                logger.info(
                    "✓ [E2E DESKTOP] 5x1s FPS samples=%s (avg=%.1f min=%d), drops=%d, renderer=%s, audio=%s",
                    fps_samples, avg_fps, min_fps, final_st["droppedFrames"], final_st["rendererMode"], audio_dom,
                )
                assert audio_dom["videoMuted"] is True, "remote-video must remain muted so browser never blocks video autoplay!"
                assert audio_dom["audioExists"] is True
                assert min_fps >= 55 and avg_fps >= 58.0, f"Inconsistent FPS samples: {fps_samples}"
                assert final_st["droppedFrames"] == 0, f"Expected 0 dropped frames, got {final_st['droppedFrames']}"

                # Test Client Mute Toggle + Host Mute Propagation in live session
                await page.click("#btn-audio-mute")
                await asyncio.sleep(0.2)
                st_muted = await page.evaluate("() => ({ muted: window.__OPENDESK_RENDER_STATE__.audioMuted, text: document.getElementById('btn-audio-mute').textContent.trim(), elMuted: document.getElementById('remote-audio').muted })")
                assert st_muted["muted"] is True and st_muted["elMuted"] is True and "Muted" in st_muted["text"], f"Client mute failed: {st_muted}"

                await page.click("#btn-audio-mute")
                await asyncio.sleep(0.2)
                st_unmuted = await page.evaluate("() => ({ muted: window.__OPENDESK_RENDER_STATE__.audioMuted, text: document.getElementById('btn-audio-mute').textContent.trim() })")
                assert st_unmuted["muted"] is False and "Sound" in st_unmuted["text"], f"Client unmute failed: {st_unmuted}"

                async with aiohttp.ClientSession() as http:
                    await http.post(f"http://127.0.0.1:{TEST_PORT}/api/audio/config", json={"audio_muted": True})
                await asyncio.sleep(0.35)
                host_muted_ui = await page.evaluate("() => ({ hostMuted: window.__OPENDESK_RENDER_STATE__.hostAudioMuted, text: document.getElementById('btn-audio-mute').textContent.trim() })")
                assert host_muted_ui["hostMuted"] is True and "Host Muted" in host_muted_ui["text"], f"Host mute UI sync failed: {host_muted_ui}"
                async with aiohttp.ClientSession() as http:
                    await http.post(f"http://127.0.0.1:{TEST_PORT}/api/audio/config", json={"audio_muted": False})

                await page.click("#btn-disconnect")
                await ctx.close()

                # B. Mobile Landscape 844x390 (?ws=1): Collapsed Mini Audio Button + Overflow Check
                mctx = await browser.new_context(viewport={"width": 844, "height": 390}, has_touch=True, is_mobile=True)
                mpage = await mctx.new_page()
                mpage.on("pageerror", lambda e: page_errors.append(str(e)))
                mpage.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

                await mpage.goto(f"http://127.0.0.1:{TEST_PORT}/?ws=1", wait_until="domcontentloaded")
                await mpage.wait_for_selector("#btn-mobile-connect-self", state="visible", timeout=10000)
                await mpage.click("#btn-mobile-connect-self")
                await mpage.wait_for_selector("#view-session.active", timeout=10000)
                await asyncio.sleep(0.6)

                await mpage.click("#btn-hud-collapse")
                await asyncio.sleep(0.15)
                mob_audio = await mpage.evaluate("""() => {
                    const b = document.getElementById('btn-hud-mini-audio');
                    const r = b ? b.getBoundingClientRect() : null;
                    return {
                        visible: Boolean(b && r && r.width > 10 && r.height > 10),
                        text: b ? b.textContent.trim() : '',
                        overflow: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
                    };
                }""")
                assert mob_audio["visible"] is True and mob_audio["overflow"] == 0, f"Mobile mini audio UI broken: {mob_audio}"
                await mpage.click("#btn-hud-mini-audio")
                await asyncio.sleep(0.15)
                mob_muted = await mpage.evaluate("() => window.__OPENDESK_RENDER_STATE__.audioMuted")
                assert mob_muted is True
                await mpage.click("#btn-hud-mini-audio")
                await mctx.close()
            finally:
                for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
                    try:
                        await pc.close()
                    except Exception:
                        pass
                open_desk.WEBRTC_PEER_CONNECTIONS.clear()
                try:
                    await asyncio.wait_for(browser.close(), timeout=10.0)
                except Exception:
                    pass

            assert not page_errors, f"Page errors: {page_errors}"
            assert not console_errors, f"Console errors: {console_errors}"
            logger.info("✓ [E2E MOBILE] Passed: Mini audio button visible, 0px overflow, 0 page/console errors.")
    finally:
        for t in bg_tasks:
            t.cancel()
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
            try:
                await pc.close()
            except Exception:
                pass
        open_desk.WEBRTC_PEER_CONNECTIONS.clear()
        media_sidecar.shutdown_global_sidecar()
        wasapi_audio.shutdown_global_audio()
        await runner.cleanup()


def main() -> None:
    test_wasapi_loopback_unit()
    test_sidecar_bounded_ring_unit()
    asyncio.run(test_audio_track_and_sdp_compat())
    asyncio.run(run_server_e2e())
    assert _count_sidecar_procs() == 0, "Stray opendesk-media.exe left behind!"
    logger.info("========================================================================")
    logger.info("ALL AUDIO STREAMING & FPS CONSISTENCY TESTS PASSED (100%%)!")
    logger.info("========================================================================")


if __name__ == "__main__":
    main()
