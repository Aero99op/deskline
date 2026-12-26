#!/usr/bin/env python3
"""
End-to-End QA Suite for OpenDesk 12-Digit IDs, Private Share Links,
60 FPS Game Streaming Pipeline, DirectInput Scancodes, and Mobile Multi-Touch UI.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import socket
import sys
import tempfile
import time
from typing import Any, Dict, List

import aiohttp
from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription
import numpy as np

import game_capture
import game_input
import open_desk
from ui_test_helpers import close_session_settings, open_session_settings, select_picture_setting, set_editor_options
import webrtc_gaming

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("TestGamePlatform")

TEST_PORT = 8091


def _snapshot_server_state() -> Dict[str, Any]:
    keys = (
        "port",
        "lan_ip",
        "lan_ips",
        "pin",
        "require_approval",
        "numeric_id",
        "invite_token",
        "invite_active",
        "invite_single_use",
        "invite_require_approval",
        "invite_expiry_seconds",
        "invite_expires_at",
        "invite_url",
        "invite_url_wan",
        "invite_url_lan",
        "wan_active",
        "wan_url",
        "quality_preset",
        "quality",
        "scale",
        "fps",
    )
    return {k: (list(open_desk.SERVER_STATE[k]) if isinstance(open_desk.SERVER_STATE.get(k), list) else open_desk.SERVER_STATE.get(k)) for k in keys}


def _restore_server_state(snap: Dict[str, Any]) -> None:
    for k, v in snap.items():
        open_desk.SERVER_STATE[k] = v


# ============================================================================
# 1. UNIT TESTS: game_input, game_capture, webrtc_gaming
# ============================================================================

def test_game_input_module() -> None:
    logger.info("--- [UNIT 1] game_input.py: Scancodes, INPUT size, Tracker, Classifier ---")
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(game_input.INPUT) == 40, (
            f"Expected 64-bit INPUT size == 40, got {ctypes.sizeof(game_input.INPUT)}"
        )

    assert len(game_input.SCANCODE_MAP) >= 80
    assert game_input.SCANCODE_MAP["w"] == (0x11, False)
    assert game_input.SCANCODE_MAP["up"] == (0x48, True)
    assert game_input.SCANCODE_MAP["rctrl"] == (0x1D, True)
    assert game_input.SCANCODE_MAP["ralt"] == (0x38, True)
    assert game_input.SCANCODE_MAP["printscreen"] == (0x37, True)

    assert game_input.normalize_key_name("W", "KeyW") == "w"
    assert game_input.normalize_key_name("Shift", "ShiftRight") == "rshift"
    assert game_input.normalize_key_name("Control", "ControlRight") == "rctrl"
    assert game_input.normalize_key_name("ArrowUp", "") == "up"
    assert game_input.normalize_key_name("Qt.Key_Return", "") == "enter"

    captured: List[game_input.INPUT] = []

    def mock_sender(inp: game_input.INPUT) -> None:
        captured.append(inp)

    assert game_input.send_scancode_key("w", True, sender=mock_sender) is True
    assert game_input.send_scancode_key("up", True, sender=mock_sender) is True
    assert game_input.send_scancode_key("up", False, sender=mock_sender) is True
    assert len(captured) == 3

    k_w = captured[0]
    assert k_w.type == game_input.INPUT_KEYBOARD
    assert k_w.ki.wVk == 0
    assert k_w.ki.wScan == 0x11
    assert k_w.ki.dwFlags == game_input.KEYEVENTF_SCANCODE

    k_up_down = captured[1]
    assert k_up_down.ki.wScan == 0x48
    assert k_up_down.ki.dwFlags == (game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_EXTENDEDKEY)

    k_up_up = captured[2]
    assert k_up_up.ki.dwFlags == (
        game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_EXTENDEDKEY | game_input.KEYEVENTF_KEYUP
    )

    captured.clear()
    game_input.send_mouse_relative(15.2, -9.4, sender=mock_sender)
    assert len(captured) == 1
    m_rel = captured[0]
    assert m_rel.type == game_input.INPUT_MOUSE
    assert m_rel.mi.dx == 15
    assert m_rel.mi.dy == -9
    assert m_rel.mi.dwFlags == game_input.MOUSEEVENTF_MOVE
    assert (m_rel.mi.dwFlags & game_input.MOUSEEVENTF_ABSOLUTE) == 0

    captured.clear()
    tracker = game_input.SessionInputTracker(sender=mock_sender)
    assert tracker.key_down("w", "KeyW") is True
    assert tracker.key_down("Shift", "ShiftLeft") is True
    assert tracker.key_down("ArrowUp", "ArrowUp") is True
    tracker.mouse_down("left")
    tracker.mouse_down("right")
    assert tracker.held_keys == {"w", "shift", "up"}
    assert tracker.held_buttons == {"left", "right"}

    captured.clear()
    released_count = tracker.release_all()
    assert released_count == 5, f"Expected 5 released inputs, got {released_count}"
    assert len(tracker.held_keys) == 0 and len(tracker.held_buttons) == 0
    assert len(captured) == 5
    key_up_scans = {inp.ki.wScan for inp in captured if inp.type == game_input.INPUT_KEYBOARD}
    assert key_up_scans == {0x11, 0x2A, 0x48}
    mouse_up_flags = {inp.mi.dwFlags for inp in captured if inp.type == game_input.INPUT_MOUSE}
    assert mouse_up_flags == {game_input.MOUSEEVENTF_LEFTUP, game_input.MOUSEEVENTF_RIGHTUP}

    captured.clear()
    game_input.send_mouse_absolute(0.5, 0.5, 1920, 1080, sender=mock_sender)
    assert len(captured) == 1
    m_abs = captured[0]
    assert m_abs.type == game_input.INPUT_MOUSE
    assert (m_abs.mi.dwFlags & (game_input.MOUSEEVENTF_MOVE | game_input.MOUSEEVENTF_ABSOLUTE)) == (
        game_input.MOUSEEVENTF_MOVE | game_input.MOUSEEVENTF_ABSOLUTE
    )
    assert (m_abs.mi.dwFlags & game_input.MOUSEEVENTF_VIRTUALDESK) == game_input.MOUSEEVENTF_VIRTUALDESK

    captured.clear()
    tap_tracker = game_input.SessionInputTracker(sender=mock_sender)
    open_desk.process_remote_input({"type": "touch_tap", "button": "left", "x": 0.25, "y": 0.75}, 1920, 1080, tracker=tap_tracker)
    assert any(inp.mi.dwFlags == game_input.MOUSEEVENTF_LEFTDOWN for inp in captured if inp.type == game_input.INPUT_MOUSE)
    assert any(inp.mi.dwFlags == game_input.MOUSEEVENTF_LEFTUP for inp in captured if inp.type == game_input.INPUT_MOUSE)
    assert len(tap_tracker.held_buttons) == 0

    diag = game_input.get_input_diagnostics()
    assert isinstance(diag.get("is_admin"), bool)
    assert diag.get("input_privilege") in ("ADMIN", "STANDARD")

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(game_input.COM_VARIANT) == 24, (
            f"Expected 64-bit COM_VARIANT size == 24, got {ctypes.sizeof(game_input.COM_VARIANT)}"
        )

    captured.clear()
    u_count = game_input.send_unicode_text("Hi!\n", sender=mock_sender)
    assert u_count == 4, f"Expected 4 dispatched Unicode/Enter events, got {u_count}"
    unicode_scans = [
        (inp.ki.wScan, inp.ki.dwFlags)
        for inp in captured
        if inp.type == game_input.INPUT_KEYBOARD
    ]
    # 'H', 'i', '!' => each down + up with KEYEVENTF_UNICODE; '\n' => Enter scancode down + up
    assert len(unicode_scans) == 8, f"Expected 8 KEYBDINPUT events for 'Hi!\\n', got {len(unicode_scans)}"
    assert unicode_scans[0] == (ord("H"), game_input.KEYEVENTF_UNICODE)
    assert unicode_scans[1] == (ord("H"), game_input.KEYEVENTF_UNICODE | game_input.KEYEVENTF_KEYUP)
    assert unicode_scans[6] == (0x1C, game_input.KEYEVENTF_SCANCODE)
    assert unicode_scans[7] == (0x1C, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP)

    assert game_input.classify_text_input_signals(50004, True, False, False, True, False, "Edit", False, "") == (True, "uia_edit")
    assert game_input.classify_text_input_signals(50003, True, False, False, True, False, "ComboBox", False, "") == (True, "uia_combobox_edit")
    assert game_input.classify_text_input_signals(50030, True, False, True, False, False, "Chrome_RenderWidgetHostHWND", False, "") == (True, "uia_text_edit")
    assert game_input.classify_text_input_signals(50004, True, True, False, True, False, "Edit", False, "") == (True, "uia_password")
    assert game_input.classify_text_input_signals(0, False, False, False, False, False, "", True, "") == (True, "gui_caret")
    assert game_input.classify_text_input_signals(50030, True, False, False, True, True, "Chrome_RenderWidgetHostHWND", False, "") == (False, "none")
    assert game_input.classify_text_input_signals(50004, True, False, False, True, True, "Edit", False, "") == (False, "none")
    assert game_input.classify_text_input_signals(50003, True, False, False, False, False, "ComboBox", False, "") == (False, "none")
    assert game_input.classify_text_input_signals(50004, False, False, False, True, False, "Edit", False, "") == (False, "none")
    assert game_input.classify_text_input_signals(50033, True, False, False, False, False, "#32769", False, "") == (False, "none")

    txt_state = game_input.detect_text_input_state()
    for req_key in ("active", "reason", "control", "is_password", "cursor_ibeam", "focus_token"):
        assert req_key in txt_state, f"Missing {req_key} in detect_text_input_state()"
    assert isinstance(txt_state["active"], bool)
    assert isinstance(txt_state["is_password"], bool)
    assert isinstance(txt_state["cursor_ibeam"], bool)

    assert game_input.SCANCODE_MAP["contextmenu"] == (0x5D, True)
    assert game_input.normalize_key_name("ContextMenu", "ContextMenu") == "contextmenu"

    captured.clear()
    game_input.send_mouse_hwheel(2, sender=mock_sender)
    assert len(captured) == 1
    assert captured[0].type == game_input.INPUT_MOUSE
    assert captured[0].mi.dwFlags == game_input.MOUSEEVENTF_HWHEEL
    assert captured[0].mi.mouseData == 240

    captured.clear()
    assert game_input.send_scancode_combo(["win", "tab"], sender=mock_sender) is True
    combo_seq = [(inp.ki.wScan, inp.ki.dwFlags) for inp in captured if inp.type == game_input.INPUT_KEYBOARD]
    assert combo_seq == [
        (0x5B, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_EXTENDEDKEY),
        (0x0F, game_input.KEYEVENTF_SCANCODE),
        (0x0F, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
        (0x5B, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_EXTENDEDKEY | game_input.KEYEVENTF_KEYUP),
    ], f"Unexpected Win+Tab combo scancode sequence: {combo_seq}"

    assert game_input.classify_game_process("GTA5.exe", "Grand Theft Auto V") == "gta"
    assert game_input.classify_game_process("ForzaHorizon5.exe", "Forza Horizon 5") == "racing"
    assert game_input.classify_game_process("VALORANT-Win64-Shipping.exe", "VALORANT") == "fps"
    assert game_input.classify_game_process("eldenring.exe", "ELDEN RING") == "action"
    assert game_input.classify_game_process("msedge.exe", "OpenDesk") == "desktop"
    logger.info("✓ [UNIT 1] Passed: SCANCODE_MAP, sizeof(INPUT)==40, mock SendInput, release_all(), classifier.")


def test_capture_and_webrtc_modules() -> None:
    logger.info("--- [UNIT 2] game_capture.py & webrtc_gaming.py ---")
    cap = game_capture.GameScreenCapture(target_fps=60, auto_install=False)
    try:
        assert cap.backend_name in ("DXGI", "MSS"), f"Unexpected backend: {cap.backend_name}"
        assert cap.target_fps == 60
        frame = cap.grab_frame()
        assert frame is not None, "GameScreenCapture.grab_frame() returned None"
        assert isinstance(frame, np.ndarray)
        assert frame.dtype == np.uint8
        assert frame.ndim == 3 and frame.shape[2] == 3
        assert frame.shape[0] > 100 and frame.shape[1] > 100
        logger.info("  Capture backend=%s frame=%s", cap.backend_name, frame.shape)
    finally:
        cap.close()

    codec_info = webrtc_gaming.patch_aiortc_h264_encoder(preferred_fps=60)
    assert isinstance(codec_info, dict)
    assert codec_info["b_frames"] == 0, f"Expected b_frames=0, got {codec_info}"
    assert codec_info["max_fps"] == 60, f"Expected max_fps=60, got {codec_info}"
    assert codec_info["codec"] in ("h264_nvenc", "h264_qsv", "h264_amf", "libx264")
    assert webrtc_gaming.get_active_codec_info() == codec_info

    import av
    import fractions
    import aiortc.codecs.h264 as h264_mod
    assert h264_mod.MAX_FRAME_RATE == 60
    enc = h264_mod.H264Encoder()
    dummy = av.VideoFrame(640, 360, "bgr24")
    dummy.pts = 0
    dummy.time_base = fractions.Fraction(1, 60)
    pkts = list(enc._encode_frame(dummy, True))
    assert len(pkts) >= 1 and sum(len(p) for p in pkts) > 0, "Patched H264Encoder produced 0 bytes"

    # Phase 1 additions: high-res timer, resolution scaling, Work idle detection, HEVC & telemetry
    assert game_capture.acquire_high_res_timer(1) in (True, False)
    game_capture.release_high_res_timer(1)
    assert game_capture.resolve_target_dimensions(1920, 1080, "native") == (1920, 1080)
    assert game_capture.resolve_target_dimensions(1920, 1080, "720p") == (1280, 720)
    assert game_capture.resolve_target_dimensions(1920, 1080, "1080p") == (1920, 1080)
    assert game_capture.resolve_target_dimensions(1920, 1080, "1440p") == (2560, 1440)
    assert game_capture.resolve_target_dimensions(1920, 1080, "4k") == (3840, 2160)

    cap_work = game_capture.GameScreenCapture(
        target_fps=120,
        auto_install=False,
        resolution="720p",
        mode="work",
        dxgi_retry_interval=9999.0,
    )
    try:
        src_img = np.full((1080, 1920, 3), 42, dtype=np.uint8)
        cap_work._camera = None
        cap_work.backend_name = "MSS"
        cap_work._dxgi_retry_interval = 9999.0
        cap_work._grab_mss = lambda: src_img  # type: ignore[method-assign]
        f1, m1 = cap_work.grab_frame_with_meta()
        assert f1 is not None and f1.shape == (720, 1280, 3), f"Expected 720p scaled shape, got {None if f1 is None else f1.shape}"
        assert m1["changed"] is True
        f2, m2 = cap_work.grab_frame_with_meta()
        assert f2 is not None and m2["changed"] is False, f"Identical frame should mark changed=False: {m2}"
        src_img2 = src_img.copy()
        src_img2[128:192, 128:192, 0] = 240
        cap_work._grab_mss = lambda: src_img2  # type: ignore[method-assign]
        f3, m3 = cap_work.grab_frame_with_meta()
        assert f3 is not None and m3["changed"] is True, f"Mutated 32-aligned region must trigger changed=True: {m3}"
    finally:
        cap_work.close()

    codec_144 = webrtc_gaming.patch_aiortc_h264_encoder(preferred_fps=144, max_bitrate_mbps=100)
    assert h264_mod.MAX_FRAME_RATE == 144 and h264_mod.MAX_BITRATE >= 100_000_000, f"144Hz/100Mbps patch failed: {codec_144}"
    yuv_frame = webrtc_gaming.bgr_to_yuv420p_frame(np.zeros((720, 1280, 3), dtype=np.uint8), 1, fractions.Fraction(1, 144))
    assert yuv_frame.format.name == "yuv420p" and yuv_frame.width == 1280 and yuv_frame.height == 720
    hevc_enc, hevc_name, _hevc_hw = webrtc_gaming.create_direct_encoder("hevc", 1920, 1080, 120, 45_000_000)
    hevc_in = webrtc_gaming.bgr_to_yuv420p_frame(np.full((1080, 1920, 3), 90, dtype=np.uint8), 0, fractions.Fraction(1, 120))
    hevc_pkts = list(hevc_enc.encode(hevc_in)) + list(hevc_enc.encode(None))
    assert sum(len(bytes(p)) for p in hevc_pkts) > 0, f"Direct HEVC encoder ({hevc_name}) produced 0 bytes"
    telem = webrtc_gaming.get_encoder_telemetry()
    assert isinstance(telem.get("encode_ms"), (int, float))
    assert isinstance(telem.get("effective_bitrate_mbps"), (int, float))
    assert isinstance(telem.get("encoded_fps"), (int, float))
    webrtc_gaming.patch_aiortc_h264_encoder(preferred_fps=60, max_bitrate_mbps=25)
    logger.info("✓ [UNIT 2] Passed: GameScreenCapture (%s), 144Hz/100Mbps patch, HEVC (%s), Work idle detection.", cap.backend_name, hevc_name)


# ============================================================================
# 2. ASYNC SERVER & WEBRTC / WS INTEGRATION TESTS
# ============================================================================

async def run_backend_integration_tests(session: aiohttp.ClientSession, base_url: str) -> None:
    logger.info("--- [INT 1] 12-Digit ID Generation & /api/resolve (12-digit + legacy 9-digit) ---")
    raw_id = open_desk.get_or_create_numeric_id()
    assert len(raw_id) == 12 and raw_id.isdigit(), f"Expected 12-digit ID, got {raw_id}"
    fmt_12 = open_desk.format_id(raw_id)
    assert re.fullmatch(r"\d{3} \d{3} \d{3} \d{3}", fmt_12), f"Bad 12-digit format: {fmt_12}"
    assert open_desk.format_id("123456789") == "123 456 789"

    # Spin up a tiny TCP listener so check_peer_liveness() passes for both 12-digit & 9-digit peers
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(4)
    peer_port = srv_sock.getsockname()[1]
    now_ts = time.time()
    open_desk.PEER_REGISTRY["987654321012"] = {
        "id": "987654321012",
        "name": "Peer-12",
        "ip": "127.0.0.1",
        "port": peer_port,
        "last_seen": now_ts,
    }
    open_desk.PEER_REGISTRY["123456789"] = {
        "id": "123456789",
        "name": "Legacy-Peer-9",
        "ip": "127.0.0.1",
        "port": peer_port,
        "last_seen": now_ts,
    }
    try:
        async with session.get(f"{base_url}/api/resolve?id={open_desk.SERVER_STATE['numeric_id']}") as resp:
            assert resp.status == 200
            d_self = await resp.json()
            assert d_self["found"] is True and d_self["is_self"] is True

        async with session.get(f"{base_url}/api/resolve?id=987%20654%20321%20012") as resp:
            assert resp.status == 200
            d_12 = await resp.json()
            assert d_12["found"] is True and d_12["port"] == peer_port

        async with session.get(f"{base_url}/api/resolve?id=123456789") as resp:
            assert resp.status == 200
            d_9 = await resp.json()
            assert d_9["found"] is True and d_9["port"] == peer_port

        async with session.get(f"{base_url}/api/resolve?id=12345") as resp:
            assert resp.status == 400
    finally:
        open_desk.PEER_REGISTRY.pop("987654321012", None)
        open_desk.PEER_REGISTRY.pop("123456789", None)
        srv_sock.close()
    logger.info("✓ [INT 1] Passed: 12-digit & legacy 9-digit ID generation and /api/resolve.")

    logger.info("--- [INT 2] Private Share Link Security, 403 Guards, Non-Leak, Single-Use, Expiry, WS & WebRTC Auth ---")
    cf_headers = {"CF-Connecting-IP": "203.0.113.77"}

    # Remote /api/status and /api/info MUST NOT leak invite_token or invite_url*
    for endpoint in ("/api/status", "/api/info"):
        async with session.get(f"{base_url}{endpoint}", headers=cf_headers) as resp:
            assert resp.status == 200
            remote_data = await resp.json()
            assert remote_data["is_local_host"] is False
            assert isinstance(remote_data.get("is_admin"), bool)
            assert remote_data.get("input_privilege") in ("ADMIN", "STANDARD")
            for forbidden in ("invite_token", "invite_url", "invite_url_wan", "invite_url_lan"):
                assert forbidden not in remote_data, f"{endpoint} leaked {forbidden} to remote client!"

    # Remote /api/invite/* and /api/system/* MUST return strict 403
    for path in ("/api/invite/regenerate", "/api/invite/revoke", "/api/invite/config", "/api/system/elevate"):
        async with session.post(f"{base_url}{path}", json={}, headers=cf_headers) as resp:
            assert resp.status == 403, f"Expected 403 on remote POST {path}, got {resp.status}"
        async with session.options(f"{base_url}{path}", headers=cf_headers) as resp:
            assert resp.status == 403, f"Expected 403 on OPTIONS {path}, got {resp.status}"

    # Local /api/info exposes cryptographic token & invite_url
    async with session.get(f"{base_url}/api/info") as resp:
        assert resp.status == 200
        local_info = await resp.json()
        assert local_info["is_local_host"] is True
        tok_initial = local_info["invite_token"]
        assert len(tok_initial) >= 32
        assert tok_initial in local_info["invite_url"]

    # Revoke -> invite_active=False, token rejected on WS
    async with session.post(f"{base_url}/api/invite/revoke", json={}) as resp:
        assert resp.status == 200
        rev_data = await resp.json()
        assert rev_data["invite_active"] is False
        assert rev_data["invite_token"] == ""

    async with session.ws_connect(f"{base_url}/ws") as ws:
        await ws.receive()  # init
        await ws.send_str(json.dumps({"type": "auth", "invite": tok_initial}))
        msg = json.loads((await asyncio.wait_for(ws.receive(), timeout=3.0)).data)
        assert msg["type"] == "auth_fail", f"Revoked token should fail, got {msg}"
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    # Regenerate -> new token, old token fails, new token bypasses PIN + approval on WS
    async with session.post(f"{base_url}/api/invite/regenerate", json={}) as resp:
        assert resp.status == 200
        reg_data = await resp.json()
        assert reg_data["invite_active"] is True
        tok_new = reg_data["invite_token"]
        assert tok_new != tok_initial and len(tok_new) >= 32

    open_desk.SERVER_STATE["pin"] = "7788"
    open_desk.SERVER_STATE["require_approval"] = True
    open_desk.SERVER_STATE["invite_require_approval"] = False

    async with session.ws_connect(f"{base_url}/ws") as ws:
        init_d = json.loads((await ws.receive()).data)
        assert init_d["type"] == "init"
        await ws.send_str(json.dumps({"type": "auth", "invite": tok_new}))
        auth_d = json.loads((await asyncio.wait_for(ws.receive(), timeout=3.0)).data)
        assert auth_d["type"] == "auth_ok", f"Valid invite should bypass PIN & approval, got {auth_d}"

    # WebRTC DataChannel invite auth + dual-channel verification
    pc = RTCPeerConnection()
    pc.addTransceiver("video", direction="recvonly")
    dc_ctrl = pc.createDataChannel("control", ordered=True)
    dc_unrel = pc.createDataChannel("input_unreliable", ordered=False, maxRetransmits=0)
    ctrl_open = asyncio.Event()
    unrel_open = asyncio.Event()
    ctrl_msgs: List[dict] = []

    @dc_ctrl.on("open")
    def _on_ctrl_open():
        ctrl_open.set()

    @dc_unrel.on("open")
    def _on_unrel_open():
        unrel_open.set()

    @dc_ctrl.on("message")
    def _on_ctrl_msg(raw):
        if isinstance(raw, str):
            ctrl_msgs.append(json.loads(raw))

    offer = await pc.createOffer()
    await pc.setLocalDescription(offer)
    async with session.post(
        f"{base_url}/api/webrtc/offer",
        json={"sdp": pc.localDescription.sdp, "type": pc.localDescription.type},
    ) as resp:
        assert resp.status == 200
        ans = await resp.json()
        await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))

    await asyncio.wait_for(asyncio.gather(ctrl_open.wait(), unrel_open.wait()), timeout=5.0)
    dc_ctrl.send(json.dumps({"type": "auth", "invite": tok_new}))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not any(m.get("type") == "auth_ok" for m in ctrl_msgs):
        await asyncio.sleep(0.05)
    assert any(m.get("type") == "auth_ok" for m in ctrl_msgs), f"WebRTC invite auth_ok missing: {ctrl_msgs}"
    dc_unrel.send(json.dumps({"type": "mouse_move_rel", "dx": 4, "dy": -3}))
    dc_ctrl.send(json.dumps({"type": "release_all"}))
    await asyncio.sleep(0.05)
    await pc.close()

    # Single-use invalidation
    async with session.post(f"{base_url}/api/invite/config", json={"single_use": True, "require_approval": False, "expiry_seconds": 0}) as resp:
        assert resp.status == 200
        cfg1 = await resp.json()
        assert cfg1["invite_single_use"] is True
        single_tok = cfg1["invite_token"]

    async with session.ws_connect(f"{base_url}/ws") as ws1:
        await ws1.receive()
        await ws1.send_str(json.dumps({"type": "auth", "invite": single_tok}))
        res1 = json.loads((await asyncio.wait_for(ws1.receive(), timeout=3.0)).data)
        assert res1["type"] == "auth_ok"

    async with session.ws_connect(f"{base_url}/ws") as ws2:
        await ws2.receive()
        await ws2.send_str(json.dumps({"type": "auth", "invite": single_tok}))
        res2 = json.loads((await asyncio.wait_for(ws2.receive(), timeout=3.0)).data)
        assert res2["type"] == "auth_fail", f"Single-use token reused unexpectedly: {res2}"
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    # Expiry enforcement
    async with session.post(f"{base_url}/api/invite/regenerate", json={}) as resp:
        assert resp.status == 200
        exp_tok = (await resp.json())["invite_token"]
    async with session.post(f"{base_url}/api/invite/config", json={"single_use": False, "expiry_seconds": 1}) as resp:
        assert resp.status == 200
    await asyncio.sleep(1.2)
    async with session.ws_connect(f"{base_url}/ws") as ws_exp:
        await ws_exp.receive()
        await ws_exp.send_str(json.dumps({"type": "auth", "invite": exp_tok}))
        res_exp = json.loads((await asyncio.wait_for(ws_exp.receive(), timeout=3.0)).data)
        assert res_exp["type"] == "auth_fail", f"Expired token succeeded unexpectedly: {res_exp}"
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    # Reset clean active unlimited invite for Playwright
    async with session.post(f"{base_url}/api/invite/config", json={"single_use": False, "require_approval": False, "expiry_seconds": 0}) as resp:
        assert resp.status == 200
    async with session.post(f"{base_url}/api/invite/regenerate", json={}) as resp:
        assert resp.status == 200

    logger.info("✓ [INT 2] Passed: Private Share Link lifecycle, 403/non-leak, single-use, expiry, WS & WebRTC auth.")

    logger.info("--- [INT 3] Phase 1 /api/stream/config (GET/POST + 403 Guard) & WS set_stream_config ---")
    try:
        async with session.get(f"{base_url}/api/stream/config") as resp:
            assert resp.status == 200
            sc0 = await resp.json()
            assert "stream_mode" in sc0 and "stream_target_fps" in sc0

        async with session.post(
            f"{base_url}/api/stream/config",
            headers=cf_headers,
            json={"mode": "work", "resolution": "4k", "target_fps": 144, "max_bitrate_mbps": 80},
        ) as resp:
            assert resp.status == 403, f"Remote POST /api/stream/config must return 403, got {resp.status}"

        async with session.post(
            f"{base_url}/api/stream/config",
            json={"mode": "work", "resolution": "1080p", "target_fps": 120, "max_bitrate_mbps": 45},
        ) as resp:
            assert resp.status == 200
            sc1 = await resp.json()
            assert sc1["stream_mode"] == "work"
            assert sc1["stream_resolution"] == "1080p"
            assert sc1["stream_target_fps"] == 120
            assert sc1["stream_bitrate_mbps"] == 45

        async with session.get(f"{base_url}/api/info") as resp:
            assert resp.status == 200
            info_sc = await resp.json()
            inv_tok = info_sc["invite_token"]

        async with session.ws_connect(f"{base_url.replace('http', 'ws')}/ws") as ws:
            # First init message
            init_raw = await ws.receive_str()
            init_msg = json.loads(init_raw)
            assert init_msg.get("stream_resolution") == "1080p"
            await ws.send_json({"type": "auth", "invite": inv_tok})
            auth_ok_seen = False
            for _ in range(8):
                msg = json.loads(await ws.receive_str())
                if msg.get("type") == "auth_ok":
                    auth_ok_seen = True
                    break
            assert auth_ok_seen, "WS failed to authenticate for set_stream_config test"
            await ws.send_json({
                "type": "set_stream_config",
                "mode": "gaming",
                "resolution": "4k",
                "target_fps": 144,
                "max_bitrate_mbps": 90,
            })
            sc_msg = None
            for _ in range(10):
                msg = json.loads(await ws.receive_str())
                if msg.get("type") == "stream_config":
                    sc_msg = msg
                    break
            assert sc_msg is not None, "Expected stream_config broadcast on WS"
            assert sc_msg["stream_mode"] == "gaming"
            assert sc_msg["stream_resolution"] == "4k"
            assert sc_msg["stream_target_fps"] == 144
            assert sc_msg["stream_bitrate_mbps"] == 90
            assert open_desk.SERVER_STATE["stream_resolution"] == "4k"
    finally:
        await session.post(
            f"{base_url}/api/stream/config",
            json={"mode": "gaming", "resolution": "native", "target_fps": 60, "max_bitrate_mbps": 25},
        )
    logger.info("✓ [INT 3] Passed: /api/stream/config local/remote guards & WS set_stream_config.")


# ============================================================================
# 3. PLAYWRIGHT EDGE HEADLESS AUDIT (MOBILE LANDSCAPE 844x390 + DESKTOP 1280x800)
# ============================================================================

async def run_playwright_audit(base_url: str, session: aiohttp.ClientSession) -> None:
    from playwright.async_api import async_playwright

    logger.info("--- [E2E] Playwright Edge Headless Mobile Landscape (844x390) & Desktop (1280x800) ---")
    async with session.get(f"{base_url}/api/info") as resp:
        info = await resp.json()
        invite_token = info["invite_token"]
        assert invite_token

    init_spy_js = """
    (() => {
        window.__sentPackets = [];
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
    })();
    """

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="msedge", headless=True)
        try:
            # -----------------------------------------------------------------
            # A. Mobile Landscape (844x390, is_mobile=True, has_touch=True)
            # -----------------------------------------------------------------
            mob_ctx = await browser.new_context(
                viewport={"width": 844, "height": 390},
                is_mobile=True,
                has_touch=True,
            )
            await mob_ctx.add_init_script(init_spy_js)
            page = await mob_ctx.new_page()
            console_errors: List[str] = []
            page_errors: List[str] = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1) ?invite=<token> 1-tap auto-connect & token strip
            await page.goto(f"{base_url}/?invite={invite_token}", wait_until="domcontentloaded")
            await page.wait_for_function(
                "() => document.getElementById('view-session').classList.contains('active')",
                timeout=10000,
            )
            await page.wait_for_function(
                "() => window.__sentPackets.some(p => p.type === 'auth' && p.invite === " + json.dumps(invite_token) + ")",
                timeout=8000,
            )
            await page.wait_for_function(
                "() => document.getElementById('session-overlay') && !document.getElementById('session-overlay').classList.contains('visible')",
                timeout=12000,
            )
            loc_search = await page.evaluate("() => window.location.search")
            assert "invite=" not in loc_search, f"Invite token was not stripped from URL: {loc_search}"

            overflow_mob = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow_mob <= 0, f"Mobile landscape horizontal overflow: {overflow_mob}px"

            # 2) Test all 5 presets + GTA submode + Gyro + FPS slider + Action 8-way D-Pad
            # Switch to GTA
            await page.select_option("#opt-preset", "gta")
            await page.wait_for_function("() => document.getElementById('game-overlay').classList.contains('active')")
            assert await page.locator("#btn-gta-submode").is_visible()
            assert "Mode: Foot" in await page.locator("#btn-gta-submode").inner_text()

            # 3) True simultaneous multi-touch: Left stick (>80% outer ring -> W + Shift), Right look -> mouse_move_rel, Fire btn -> mouse_down left
            await page.evaluate("() => { window.__sentPackets = []; }")
            await page.evaluate("""
            () => {
                const leftZone = document.getElementById('zone-left-stick');
                const rightZone = document.getElementById('zone-right-look');
                const fireBtn = document.querySelector('[data-ctrl-id="gta_fire"]');
                const lr = leftZone.getBoundingClientRect();
                const rr = rightZone.getBoundingClientRect();
                const fr = fireBtn.getBoundingClientRect();

                const dispatchPtr = (el, type, id, x, y) => {
                    el.dispatchEvent(new PointerEvent(type, {
                        bubbles: true, cancelable: true, pointerId: id,
                        pointerType: 'touch', isPrimary: id === 101,
                        clientX: x, clientY: y, button: 0, buttons: type === 'pointerup' ? 0 : 1
                    }));
                };

                const lx = lr.left + lr.width * 0.45;
                const ly = lr.top + lr.height * 0.65;
                const rx = rr.left + rr.width * 0.35;
                const ry = rr.top + rr.height * 0.45;
                const fx = fr.left + fr.width / 2;
                const fy = fr.top + fr.height / 2;

                // 3 concurrent pointers down simultaneously
                dispatchPtr(leftZone, 'pointerdown', 101, lx, ly);
                dispatchPtr(rightZone, 'pointerdown', 102, rx, ry);
                dispatchPtr(fireBtn, 'pointerdown', 103, fx, fy);

                // Move left thumb >80% upward for W + Shift sprint, while moving right thumb for look
                dispatchPtr(leftZone, 'pointermove', 101, lx, ly - 110);
                dispatchPtr(rightZone, 'pointermove', 102, rx + 26, ry - 14);

                // Release all 3 pointers
                dispatchPtr(fireBtn, 'pointerup', 103, fx, fy);
                dispatchPtr(rightZone, 'pointerup', 102, rx + 26, ry - 14);
                dispatchPtr(leftZone, 'pointerup', 101, lx, ly - 110);
            }
            """)
            await page.wait_for_timeout(120)
            pkts = await page.evaluate("() => window.__sentPackets")
            key_downs = {p.get("key") for p in pkts if p.get("type") == "key_down"}
            key_ups = {p.get("key") for p in pkts if p.get("type") == "key_up"}
            rel_moves = [p for p in pkts if p.get("type") == "mouse_move_rel"]
            mouse_downs = [p for p in pkts if p.get("type") == "mouse_down" and p.get("button") == "left"]
            mouse_ups = [p for p in pkts if p.get("type") == "mouse_up" and p.get("button") == "left"]

            assert "w" in key_downs and "shift" in key_downs, f"Multi-touch left stick missing w/shift: {key_downs}"
            assert "w" in key_ups and "shift" in key_ups, f"Multi-touch left stick missing key_up: {key_ups}"
            assert len(rel_moves) >= 1 and rel_moves[0]["dx"] != 0, f"Multi-touch look pad missing mouse_move_rel: {pkts}"
            assert len(mouse_downs) == 1 and len(mouse_ups) == 1, f"Multi-touch Fire button failed: {pkts}"

            # GTA Driving submode via #btn-gta-submode & via F auto-toggle
            await page.click("#btn-gta-submode")
            assert "Mode: Drive" in await page.locator("#btn-gta-submode").inner_text()
            assert await page.locator('[data-ctrl-id="gta_gas"]').is_visible()

            # Enable #toggle-auto-drive-f in Edit Layout, then tap F button to auto-switch Driving -> Foot
            await page.click("#btn-edit-layout")
            await set_editor_options(page, True)
            await page.locator("#toggle-auto-drive-f").check()
            await page.click("#btn-customizer-done")
            await page.evaluate("""
            () => {
                const btnF = document.querySelector('[data-ctrl-id="gta_exit_car"]');
                const r = btnF.getBoundingClientRect();
                btnF.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 201, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                btnF.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 201, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
            }
            """)
            assert "Mode: Foot" in await page.locator("#btn-gta-submode").inner_text(), "F auto-toggle failed to return to Mode: Foot"

            # Racing + Gyro
            await page.select_option("#opt-preset", "racing")
            assert await page.locator("#btn-gyro-toggle").is_visible()
            await page.click("#btn-gyro-toggle")
            assert "Gyro: ON" in await page.locator("#btn-gyro-toggle").inner_text()
            await page.evaluate("""
            () => {
                window.__sentPackets = [];
                const ang = (screen.orientation && typeof screen.orientation.angle === 'number') ? screen.orientation.angle : 0;
                const tilt = (ang === 90) ? { gamma: 0, beta: 22 }
                           : ((ang === -90 || ang === 270) ? { gamma: 0, beta: -22 } : { gamma: 22, beta: 0 });
                window.dispatchEvent(new DeviceOrientationEvent('deviceorientation', { gamma: 0, beta: 0 }));
                window.dispatchEvent(new DeviceOrientationEvent('deviceorientation', tilt));
            }
            """)
            await page.wait_for_timeout(60)
            gyro_pkts = await page.evaluate("() => window.__sentPackets")
            assert any(p.get("type") == "key_down" and p.get("key") == "d" for p in gyro_pkts), f"Gyro tilt failed to send 'd': {gyro_pkts}"

            # FPS + #fps-sens-slider
            await page.select_option("#opt-preset", "fps")
            assert await page.locator("#fps-sens-slider").is_visible()
            await page.locator("#fps-sens-slider").evaluate("el => { el.value = '2.4'; el.dispatchEvent(new Event('input', { bubbles: true })); }")
            assert "2.4x" in await page.locator("#fps-sens-value").inner_text()

            # Action: 8-way D-Pad + 6 buttons
            await page.select_option("#opt-preset", "action")
            assert await page.locator("#game-controls-layer .vdpad").count() == 1
            assert await page.locator("#game-controls-layer .vbtn").count() == 6

            # Desktop: zero overlay + 12px jitter tap & touchcancel recovery
            await page.select_option("#opt-preset", "desktop")
            has_active = await page.evaluate("() => document.getElementById('game-overlay').classList.contains('active')")
            assert has_active is False, "Desktop preset must have zero game overlay"

            await page.evaluate("""
            () => {
                window.__sentPackets = [];
                const stage = document.getElementById('viewport-stage');
                const r = stage.getBoundingClientRect();
                const sx = r.left + r.width * 0.52;
                const sy = r.top + r.height * 0.48;
                const t0 = new Touch({ identifier: 701, target: stage, clientX: sx, clientY: sy });
                const tMove = new Touch({ identifier: 701, target: stage, clientX: sx + 12, clientY: sy + 4 });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t0], targetTouches: [t0], changedTouches: [t0] }));
                stage.dispatchEvent(new TouchEvent('touchmove', { bubbles: true, cancelable: true, touches: [tMove], targetTouches: [tMove], changedTouches: [tMove] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [tMove] }));

                // Cancel mid-touch, then tap again cleanly
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t0], targetTouches: [t0], changedTouches: [t0] }));
                stage.dispatchEvent(new TouchEvent('touchcancel', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [t0] }));
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t0], targetTouches: [t0], changedTouches: [t0] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [t0] }));
            }
            """)
            await page.wait_for_timeout(80)
            desk_taps = await page.evaluate("() => window.__sentPackets.filter(p => p.type === 'touch_tap' && p.button === 'left')")
            assert len(desk_taps) >= 2, f"Expected reliable touch_tap on 12px jitter tap & post-touchcancel recovery: {desk_taps}"

            # Empty stage touch inside game presets (Racing & Action) + quick tap on #zone-right-look in GTA On-Foot
            for gp in ("racing", "action"):
                await page.select_option("#opt-preset", gp)
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const stage = document.getElementById('viewport-stage');
                    const r = stage.getBoundingClientRect();
                    const t0 = new Touch({ identifier: 702, target: stage, clientX: r.left + r.width * 0.5, clientY: r.top + r.height * 0.3 });
                    stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t0], targetTouches: [t0], changedTouches: [t0] }));
                    stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [t0] }));
                }
                """)
                await page.wait_for_timeout(60)
                gp_taps = await page.evaluate("() => window.__sentPackets.filter(p => p.type === 'touch_tap' && p.button === 'left')")
                assert len(gp_taps) >= 1, f"Empty stage touch failed inside {gp} preset: {gp_taps}"

            await page.select_option("#opt-preset", "gta")
            await page.evaluate("""
            () => {
                window.__sentPackets = [];
                const rz = document.getElementById('zone-right-look');
                const r = rz.getBoundingClientRect();
                const cx = r.left + r.width * 0.4;
                const cy = r.top + r.height * 0.4;
                rz.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 703, pointerType: 'touch', clientX: cx, clientY: cy }));
                rz.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 703, pointerType: 'touch', clientX: cx + 4, clientY: cy + 3 }));
            }
            """)
            await page.wait_for_timeout(60)
            rz_taps = await page.evaluate("() => window.__sentPackets.filter(p => p.type === 'touch_tap' && p.button === 'left')")
            assert len(rz_taps) >= 1, f"Quick stationary tap on #zone-right-look in GTA On-Foot did not click: {rz_taps}"
            await page.select_option("#opt-preset", "desktop")

            # 3B) Mobile Keyboard visibility + Auto-Open on host text_input_focus + Unicode typing + Portrait check
            assert await page.locator("#btn-dock-keyboard").is_visible(), "Dock keyboard button must be visible"
            assert not await page.locator("#btn-soft-keyboard").is_visible(), "Desktop mode must offer one keyboard button, not two"

            # Verify zero overflow and non-overlap in portrait (390x844) as well
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.wait_for_timeout(80)
            overflow_portrait = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow_portrait <= 0, f"Mobile portrait horizontal overflow: {overflow_portrait}px"
            overlap_ok = await page.evaluate("""
            () => {
                const hud = document.getElementById('hud-main-pill').getBoundingClientRect();
                const dock = document.getElementById('dock-panel').getBoundingClientRect();
                return hud.bottom < dock.top && dock.left >= 0 && dock.right <= window.innerWidth;
            }
            """)
            assert overlap_ok, "Toolbar and touch dock overlap or leave the screen on 390x844 portrait"
            await page.set_viewport_size({"width": 844, "height": 390})
            await page.wait_for_timeout(60)

            # Auto-open when host broadcasts text_input_focus active=true
            await page.evaluate("() => { window.__sentPackets = []; }")
            await open_desk._broadcast_control_json({
                "type": "text_input_focus",
                "active": True,
                "control": "Edit",
                "reason": "uia_edit",
                "is_password": False,
                "cursor_ibeam": True,
                "focus_seq": 1,
                "triggered_by_click": True,
            })
            await page.wait_for_function("() => document.getElementById('mobile-kbd-bar').classList.contains('open')", timeout=5000)
            active_id = await page.evaluate("() => document.activeElement ? document.activeElement.id : ''")
            assert active_id == "mobile-kbd-input", f"Expected #mobile-kbd-input focus, got {active_id!r}"

            await page.keyboard.type("hi")
            await page.click('[data-kbd-action="backspace"]')
            await page.click('[data-kbd-action="enter"]')
            await page.wait_for_timeout(60)
            assert await page.locator("#mobile-kbd-bar.open").count() == 1, "Quick key buttons must keep keyboard bar open"

            kbd_pkts = await page.evaluate("() => window.__sentPackets")
            typed_str = "".join(p.get("text", "") for p in kbd_pkts if p.get("type") == "text_input")
            assert typed_str == "hi", f"Expected typed text_input 'hi', got {typed_str!r} ({kbd_pkts})"
            specials = [p.get("action") for p in kbd_pkts if p.get("type") == "special_key"]
            assert "backspace" in specials and "enter" in specials, f"Missing backspace/enter quick keys: {specials}"

            # Auto-close when host broadcasts text_input_focus active=false (since it was auto-opened)
            await open_desk._broadcast_control_json({
                "type": "text_input_focus",
                "active": False,
                "control": "",
                "reason": "none",
                "is_password": False,
                "cursor_ibeam": False,
                "focus_seq": 2,
                "triggered_by_click": False,
            })
            await page.wait_for_function("() => !document.getElementById('mobile-kbd-bar').classList.contains('open')", timeout=5000)

            # Manual open via the dock must NOT auto-close on active=false
            await page.click("#btn-dock-keyboard")
            await page.wait_for_function("() => document.getElementById('mobile-kbd-bar').classList.contains('open')", timeout=5000)
            await open_desk._broadcast_control_json({
                "type": "text_input_focus",
                "active": False,
                "control": "",
                "reason": "none",
                "is_password": False,
                "cursor_ibeam": False,
                "focus_seq": 3,
                "triggered_by_click": False,
            })
            await page.wait_for_timeout(120)
            assert await page.locator("#mobile-kbd-bar.open").count() == 1, "Manually opened keyboard closed on active=false"
            await page.click("#btn-kbd-close")
            await page.wait_for_function("() => !document.getElementById('mobile-kbd-bar').classList.contains('open')", timeout=5000)

            # Auto-Keyboard OFF -> glows .text-ready badge without auto-opening bar
            await open_session_settings(page)
            await page.click("#btn-auto-kbd")
            assert await page.locator("#btn-auto-kbd").get_attribute("aria-checked") == "false"
            await close_session_settings(page)
            await open_desk._broadcast_control_json({
                "type": "text_input_focus",
                "active": True,
                "control": "Edit",
                "reason": "uia_edit",
                "is_password": False,
                "cursor_ibeam": True,
                "focus_seq": 4,
                "triggered_by_click": True,
            })
            await page.wait_for_function("() => document.getElementById('btn-dock-keyboard').classList.contains('text-ready')", timeout=5000)
            assert await page.locator("#mobile-kbd-bar.open").count() == 0, "Auto-open must respect Auto Kbd: OFF"
            await open_session_settings(page)
            await page.click("#btn-auto-kbd")
            await close_session_settings(page)
            await open_desk._broadcast_control_json({
                "type": "text_input_focus",
                "active": False,
                "control": "",
                "reason": "none",
                "is_password": False,
                "cursor_ibeam": False,
                "focus_seq": 5,
                "triggered_by_click": False,
            })

            # 3C) Multi-finger gestures: 2-finger V/H scroll (even in Direct Touch), 2-finger right tap, 3-finger middle tap & swipes
            await page.click("#btn-input-mode")
            assert "Direct Touch" in await page.locator("#input-mode-label").inner_text()
            await page.evaluate("""
            () => {
                window.__sentPackets = [];
                const stage = document.getElementById('viewport-stage');
                const r = stage.getBoundingClientRect();
                const cx = r.left + r.width * 0.5;
                const cy = r.top + r.height * 0.45;

                // 2-finger vertical scroll (+48px) with sequential finger lift (must NOT leak left tap)
                const a0 = new Touch({ identifier: 801, target: stage, clientX: cx - 70, clientY: cy });
                const b0 = new Touch({ identifier: 802, target: stage, clientX: cx + 70, clientY: cy });
                const a1 = new Touch({ identifier: 801, target: stage, clientX: cx - 70, clientY: cy + 48 });
                const b1 = new Touch({ identifier: 802, target: stage, clientX: cx + 70, clientY: cy + 48 });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [a0, b0], targetTouches: [a0, b0], changedTouches: [a0, b0] }));
                stage.dispatchEvent(new TouchEvent('touchmove', { bubbles: true, cancelable: true, touches: [a1, b1], targetTouches: [a1, b1], changedTouches: [a1, b1] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [a1], targetTouches: [a1], changedTouches: [b1] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [a1] }));

                // 2-finger horizontal scroll (+52px)
                const hA0 = new Touch({ identifier: 803, target: stage, clientX: cx - 60, clientY: cy });
                const hB0 = new Touch({ identifier: 804, target: stage, clientX: cx + 60, clientY: cy });
                const hA1 = new Touch({ identifier: 803, target: stage, clientX: cx - 8, clientY: cy });
                const hB1 = new Touch({ identifier: 804, target: stage, clientX: cx + 112, clientY: cy });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [hA0, hB0], targetTouches: [hA0, hB0], changedTouches: [hA0, hB0] }));
                stage.dispatchEvent(new TouchEvent('touchmove', { bubbles: true, cancelable: true, touches: [hA1, hB1], targetTouches: [hA1, hB1], changedTouches: [hA1, hB1] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [hA1, hB1] }));

                // 2-finger tap (sequential lift) -> Right Click
                const r0 = new Touch({ identifier: 805, target: stage, clientX: cx - 40, clientY: cy });
                const r1 = new Touch({ identifier: 806, target: stage, clientX: cx + 40, clientY: cy });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [r0, r1], targetTouches: [r0, r1], changedTouches: [r0, r1] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [r0], targetTouches: [r0], changedTouches: [r1] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [r0] }));

                // 3-finger tap -> Middle Click
                const m0 = new Touch({ identifier: 807, target: stage, clientX: cx - 60, clientY: cy });
                const m1 = new Touch({ identifier: 808, target: stage, clientX: cx, clientY: cy });
                const m2 = new Touch({ identifier: 809, target: stage, clientX: cx + 60, clientY: cy });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [m0, m1, m2], targetTouches: [m0, m1, m2], changedTouches: [m0, m1, m2] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [m0, m1], targetTouches: [m0, m1], changedTouches: [m2] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [m0, m1] }));

                // 3-finger swipe up (-70px) -> win_tab
                const u0 = new Touch({ identifier: 810, target: stage, clientX: cx - 60, clientY: cy });
                const u1 = new Touch({ identifier: 811, target: stage, clientX: cx, clientY: cy });
                const u2 = new Touch({ identifier: 812, target: stage, clientX: cx + 60, clientY: cy });
                const u0m = new Touch({ identifier: 810, target: stage, clientX: cx - 60, clientY: cy - 70 });
                const u1m = new Touch({ identifier: 811, target: stage, clientX: cx, clientY: cy - 70 });
                const u2m = new Touch({ identifier: 812, target: stage, clientX: cx + 60, clientY: cy - 70 });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [u0, u1, u2], targetTouches: [u0, u1, u2], changedTouches: [u0, u1, u2] }));
                stage.dispatchEvent(new TouchEvent('touchmove', { bubbles: true, cancelable: true, touches: [u0m, u1m, u2m], targetTouches: [u0m, u1m, u2m], changedTouches: [u0m, u1m, u2m] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [u0m, u1m, u2m] }));

                // 3-finger swipe down (+70px) -> win_d
                const d0m = new Touch({ identifier: 810, target: stage, clientX: cx - 60, clientY: cy + 70 });
                const d1m = new Touch({ identifier: 811, target: stage, clientX: cx, clientY: cy + 70 });
                const d2m = new Touch({ identifier: 812, target: stage, clientX: cx + 60, clientY: cy + 70 });
                stage.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [u0, u1, u2], targetTouches: [u0, u1, u2], changedTouches: [u0, u1, u2] }));
                stage.dispatchEvent(new TouchEvent('touchmove', { bubbles: true, cancelable: true, touches: [d0m, d1m, d2m], targetTouches: [d0m, d1m, d2m], changedTouches: [d0m, d1m, d2m] }));
                stage.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [d0m, d1m, d2m] }));
            }
            """)
            await page.wait_for_timeout(80)
            g_pkts = await page.evaluate("() => window.__sentPackets")
            assert any(p.get("type") == "mouse_scroll" and int(p.get("delta", 0)) > 0 for p in g_pkts), f"Missing 2-finger mouse_scroll: {g_pkts}"
            assert any(p.get("type") == "mouse_hscroll" and int(p.get("delta", 0)) < 0 for p in g_pkts), f"Missing 2-finger mouse_hscroll: {g_pkts}"
            assert any(p.get("type") == "touch_tap" and p.get("button") == "right" for p in g_pkts), f"Missing 2-finger right click: {g_pkts}"
            assert any(p.get("type") == "touch_tap" and p.get("button") == "middle" for p in g_pkts), f"Missing 3-finger middle click: {g_pkts}"
            assert not any(p.get("type") == "touch_tap" and p.get("button") == "left" for p in g_pkts), f"Stray left click leaked during multi-finger gestures: {g_pkts}"
            assert any(p.get("type") == "special_key" and p.get("action") == "win_tab" for p in g_pkts), f"Missing 3-finger swipe up win_tab: {g_pkts}"
            assert any(p.get("type") == "special_key" and p.get("action") == "win_d" for p in g_pkts), f"Missing 3-finger swipe down win_d: {g_pkts}"
            await page.click("#btn-input-mode")

            # 3D) 1:1 Virtual Laptop Keyboard (#virtual-laptop-kbd) alongside Mobile Keyboard
            await page.click("#btn-toggle-drawer")
            assert await page.locator("#btn-dock-laptop-kbd").is_visible(), "Keys drawer must offer the full keyboard"
            await page.click("#btn-dock-laptop-kbd")
            await page.wait_for_function("() => document.getElementById('virtual-laptop-kbd').classList.contains('open')", timeout=5000)
            assert await page.locator("#mobile-kbd-bar.open").count() == 0, "Mobile native bar must close when laptop kbd opens"

            lkbd_count = await page.locator("#lkbd-rows .lkbd-key").count()
            assert lkbd_count >= 75, f"Expected >= 75 1:1 laptop keycaps, found {lkbd_count}"
            for req_code in ("Escape", "F1", "F12", "Backquote", "Tab", "CapsLock", "ShiftLeft", "ControlLeft", "MetaLeft", "AltLeft", "Space", "ContextMenu", "ArrowUp", "ArrowLeft", "Delete"):
                assert await page.locator(f'#lkbd-rows .lkbd-key[data-code="{req_code}"]').count() == 1, f"Missing laptop keycap {req_code}"

            # Zero horizontal overflow with 1:1 Laptop Keyboard open in BOTH 844x390 landscape and 390x844 portrait
            overflow_lkbd_land = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow_lkbd_land <= 0, f"Laptop Kbd landscape horizontal overflow: {overflow_lkbd_land}px"
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.wait_for_timeout(60)
            overflow_lkbd_port = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow_lkbd_port <= 0, f"Laptop Kbd portrait horizontal overflow: {overflow_lkbd_port}px"
            await page.set_viewport_size({"width": 844, "height": 390})
            await page.wait_for_timeout(60)

            # Sticky ShiftLeft -> Digit1 legend flips to '!', KeyA flips to 'A' -> tap KeyA sends ShiftDown, KeyADown, KeyAUp, ShiftUp & disarms
            await page.evaluate("""
            () => {
                window.__sentPackets = [];
                const tapKey = (code, id) => {
                    const node = document.querySelector(`#lkbd-rows .lkbd-key[data-code="${code}"]`);
                    const r = node.getBoundingClientRect();
                    node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                    node.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                };
                tapKey('ShiftLeft', 901);
            }
            """)
            assert await page.locator('#lkbd-rows .lkbd-key[data-code="Digit1"]').inner_text() == "!", "ShiftLeft did not shift Digit1 legend to '!'"
            assert await page.locator('#lkbd-rows .lkbd-key[data-code="KeyA"]').inner_text() == "A", "ShiftLeft did not uppercase KeyA"
            await page.evaluate("""
            () => {
                const node = document.querySelector('#lkbd-rows .lkbd-key[data-code="KeyA"]');
                const r = node.getBoundingClientRect();
                node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 902, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                node.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 902, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
            }
            """)
            await page.wait_for_timeout(60)
            assert await page.locator('#lkbd-rows .lkbd-key[data-code="Digit1"]').inner_text() == "1", "ShiftLeft did not disarm after normal key"
            chord_pkts = await page.evaluate("() => window.__sentPackets.filter(p => p.type === 'key_down' || p.type === 'key_up').map(p => [p.type, p.code])")
            assert chord_pkts == [
                ["key_down", "ShiftLeft"],
                ["key_down", "KeyA"],
                ["key_up", "KeyA"],
                ["key_up", "ShiftLeft"],
            ], f"Unexpected sticky Shift+A packet sequence: {chord_pkts}"

            # Fn layer toggle + ArrowLeft -> sends Home
            await page.evaluate("""
            () => {
                window.__sentPackets = [];
                const tapKey = (code, id) => {
                    const node = document.querySelector(`#lkbd-rows .lkbd-key[data-code="${code}"]`);
                    const r = node.getBoundingClientRect();
                    node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                    node.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                };
                tapKey('Fn', 903);
                tapKey('ArrowLeft', 904);
                tapKey('Fn', 905);
            }
            """)
            fn_pkts = await page.evaluate("() => window.__sentPackets.filter(p => p.type === 'key_down' || p.type === 'key_up').map(p => [p.type, p.code])")
            assert fn_pkts == [["key_down", "Home"], ["key_up", "Home"]], f"Fn+ArrowLeft did not send Home: {fn_pkts}"

            # Switch between Laptop 1:1 and Phone Native Keyboard seamlessly
            await page.click("#btn-switch-to-native-kbd")
            await page.wait_for_function("() => document.getElementById('mobile-kbd-bar').classList.contains('open') && !document.getElementById('virtual-laptop-kbd').classList.contains('open')", timeout=5000)
            await page.click("#btn-switch-to-laptop-kbd")
            await page.wait_for_function("() => document.getElementById('virtual-laptop-kbd').classList.contains('open') && !document.getElementById('mobile-kbd-bar').classList.contains('open')", timeout=5000)
            await page.click("#btn-lkbd-close")
            await page.wait_for_function("() => !document.getElementById('virtual-laptop-kbd').classList.contains('open')", timeout=5000)

            # 4) Smart game_hint auto-switching + #btn-preset-lock override
            await open_desk._broadcast_control_json({"type": "game_hint", "category": "gta", "process": "GTA5.exe", "title": "Grand Theft Auto V"})
            await page.wait_for_function("() => document.getElementById('opt-preset').value === 'gta'", timeout=5000)

            await open_desk._broadcast_control_json({"type": "game_hint", "category": "racing", "process": "ForzaHorizon5.exe", "title": "Forza Horizon 5"})
            await page.wait_for_function("() => document.getElementById('opt-preset').value === 'racing'", timeout=5000)

            await open_session_settings(page)
            await page.click("#btn-preset-lock")
            assert "Locked" in await page.locator("#btn-preset-lock").inner_text()
            await close_session_settings(page)
            await open_desk._broadcast_control_json({"type": "game_hint", "category": "fps", "process": "VALORANT.exe", "title": "VALORANT"})
            await page.wait_for_timeout(150)
            assert await page.locator("#opt-preset").input_value() == "racing", "Preset lock failed to block auto-switch"
            await open_session_settings(page)
            await page.click("#btn-preset-lock")
            await close_session_settings(page)

            # 5) Interactive Overlay Customizer: drag, scale, opacity, #rebind-modal, localStorage persistence
            await open_desk._broadcast_control_json({"type": "game_hint", "category": "gta", "process": "", "title": ""})
            await page.wait_for_function("() => document.getElementById('opt-preset').value === 'gta'", timeout=5000)
            await page.select_option("#opt-preset", "gta")
            await page.click("#btn-edit-layout")
            assert await page.locator("#customizer-toolbar.open").count() == 1

            # Drag gta_fire button, adjust scale=1.45, opacity=0.55, rebind to 'key:x' via #rebind-modal
            await page.evaluate("""
            () => {
                const btn = document.querySelector('[data-ctrl-id="gta_fire"]');
                const r = btn.getBoundingClientRect();
                const cx = r.left + r.width / 2;
                const cy = r.top + r.height / 2;
                btn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 301, pointerType: 'touch', clientX: cx, clientY: cy }));
                btn.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 301, pointerType: 'touch', clientX: cx - 40, clientY: cy - 20 }));
                btn.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 301, pointerType: 'touch', clientX: cx - 40, clientY: cy - 20 }));
            }
            """)
            await page.locator("#customizer-scale-slider").evaluate("el => { el.value = '1.45'; el.dispatchEvent(new Event('input', { bubbles: true })); }")
            await page.locator("#customizer-opacity-slider").evaluate("el => { el.value = '0.55'; el.dispatchEvent(new Event('input', { bubbles: true })); }")
            await page.click("#btn-customizer-rebind")
            assert await page.locator("#rebind-modal.open").count() == 1
            await page.keyboard.press("x")
            await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")
            await page.click("#btn-customizer-done")

            saved_before_reload = await page.evaluate("() => localStorage.getItem('opendesk_layout_profiles_v1')")
            assert saved_before_reload and '"key:x"' in saved_before_reload, f"Customizer did not persist rebind: {saved_before_reload}"

            # Reload and verify localStorage layout profile persisted & applied
            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_selector("#btn-mobile-connect-self")
            await page.click("#btn-mobile-connect-self")
            await page.wait_for_function("() => document.getElementById('view-session').classList.contains('active')")
            await page.select_option("#opt-preset", "gta")
            reloaded_txt = await page.locator('[data-ctrl-id="gta_fire"] .vbtn-key').inner_text()
            reloaded_scale = await page.locator('[data-ctrl-id="gta_fire"]').evaluate("el => el.style.getPropertyValue('--ctrl-scale')")
            reloaded_opacity = await page.locator('[data-ctrl-id="gta_fire"]').evaluate("el => el.style.getPropertyValue('--ctrl-opacity')")
            assert reloaded_txt.strip().upper() == "X", f"Rebind did not persist across reload: {reloaded_txt}"
            assert reloaded_scale == "1.45", f"Scale did not persist across reload: {reloaded_scale}"
            assert reloaded_opacity == "0.55", f"Opacity did not persist across reload: {reloaded_opacity}"

            assert len(console_errors) == 0, f"Mobile console errors: {console_errors}"
            assert len(page_errors) == 0, f"Mobile page errors: {page_errors}"
            await mob_ctx.close()
            logger.info("✓ [E2E Mobile] Passed: 844x390 multi-touch, 5 presets, gyro, game_hint+lock, customizer+persistence, 0 errors.")

            # Verify Phase 1 High-FPS HUD controls & telemetry on mobile 844x390 before closing -> re-open quick check cleanly
            mob_stream_ctx = await browser.new_context(
                viewport={"width": 844, "height": 390},
                is_mobile=True,
                has_touch=True,
            )
            await mob_stream_ctx.add_init_script(init_spy_js)
            msp = await mob_stream_ctx.new_page()
            msp_console: List[str] = []
            msp_errs: List[str] = []
            msp.on("console", lambda m: msp_console.append(m.text) if m.type == "error" else None)
            msp.on("pageerror", lambda err: msp_errs.append(str(err)))
            await msp.goto(f"{base_url}/?invite={invite_token}", wait_until="domcontentloaded")
            await msp.wait_for_function("() => document.getElementById('view-session').classList.contains('active')", timeout=10000)
            await msp.wait_for_function(
                "() => document.getElementById('session-overlay') && !document.getElementById('session-overlay').classList.contains('visible')",
                timeout=12000,
            )
            await msp.evaluate("() => { window.__sentPackets = []; }")
            await select_picture_setting(msp, "#opt-resolution", "4k")
            await select_picture_setting(msp, "#opt-target-fps", "144")
            await msp.wait_for_timeout(120)
            sc_pkts = await msp.evaluate("() => window.__sentPackets.filter(p => p.type === 'set_stream_config')")
            assert any(p.get("resolution") == "4k" and int(p.get("target_fps") or 0) == 144 for p in sc_pkts), f"Mobile HUD missing set_stream_config: {sc_pkts}"
            await open_desk._broadcast_control_json({
                "type": "telemetry",
                "fps": 144,
                "capture_backend": "DXGI",
                "video_codec": "H264_NVENC",
                "output_resolution": "3840x2160",
                "encode_ms": 3.2,
                "effective_bitrate_mbps": 58.4,
            })
            await msp.wait_for_function("() => document.getElementById('stat-res').textContent.includes('3840x2160')", timeout=5000)
            await open_session_settings(msp, "stats")
            assert "3.2" in await msp.locator("#stat-encode-ms").inner_text()
            assert "58.4" in await msp.locator("#stat-bitrate").inner_text()
            assert await msp.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 0
            assert len(msp_console) == 0 and len(msp_errs) == 0, f"Mobile Phase 1 errors: {msp_console} / {msp_errs}"
            await mob_stream_ctx.close()
            # Reset server stream config after mobile HUD test
            await session.post(f"{base_url}/api/stream/config", json={"mode": "gaming", "resolution": "native", "target_fps": 60, "max_bitrate_mbps": 25})

            # -----------------------------------------------------------------
            # B. Desktop (1280x800) Audit
            # -----------------------------------------------------------------
            desk_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            await desk_ctx.add_init_script(init_spy_js)
            desk_page = await desk_ctx.new_page()
            desk_console_errs: List[str] = []
            desk_page_errs: List[str] = []
            desk_page.on("console", lambda m: desk_console_errs.append(m.text) if m.type == "error" else None)
            desk_page.on("pageerror", lambda err: desk_page_errs.append(str(err)))

            await desk_page.goto(f"{base_url}/", wait_until="domcontentloaded")
            await desk_page.wait_for_function(
                r"() => /^\d{3} \d{3} \d{3} \d{3}$/.test(document.getElementById('host-id-display').textContent.trim())",
                timeout=8000,
            )
            assert await desk_page.locator("#security-host-controls").is_visible()
            inv_text = await desk_page.locator("#invite-url-display").inner_text()
            assert "?invite=" in inv_text, f"Desktop invite URL missing token: {inv_text}"
            overflow_desk = await desk_page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow_desk <= 0, f"Desktop horizontal overflow: {overflow_desk}px"

            # Open desktop session HUD via invite URL & verify Phase 1 stream selectors + telemetry chips
            await desk_page.goto(f"{base_url}/?invite={invite_token}", wait_until="domcontentloaded")
            await desk_page.wait_for_function("() => document.getElementById('view-session').classList.contains('active')", timeout=8000)
            await desk_page.wait_for_function(
                "() => document.getElementById('session-overlay') && !document.getElementById('session-overlay').classList.contains('visible')",
                timeout=12000,
            )
            for tab, sel_ids in (
                ("picture", ("#opt-stream-mode", "#opt-resolution", "#opt-target-fps", "#opt-bitrate")),
                ("stats", ("#stat-res", "#stat-encode-ms", "#stat-bitrate")),
            ):
                await open_session_settings(desk_page, tab)
                for sel_id in sel_ids:
                    assert await desk_page.locator(sel_id).is_visible(), f"Settings > {tab} missing {sel_id}"
            await close_session_settings(desk_page)
            await select_picture_setting(desk_page, "#opt-stream-mode", "work")
            await select_picture_setting(desk_page, "#opt-target-fps", "120")
            await desk_page.wait_for_timeout(120)
            desk_sc = await desk_page.evaluate("() => window.__sentPackets.filter(p => p.type === 'set_stream_config')")
            assert any(p.get("mode") == "work" and int(p.get("target_fps") or 0) == 120 for p in desk_sc), f"Desktop HUD missing set_stream_config: {desk_sc}"
            await session.post(f"{base_url}/api/stream/config", json={"mode": "gaming", "resolution": "native", "target_fps": 60, "max_bitrate_mbps": 25})
            overflow_desk_sess = await desk_page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert overflow_desk_sess <= 0, f"Desktop session horizontal overflow: {overflow_desk_sess}px"

            assert len(desk_console_errs) == 0, f"Desktop console errors: {desk_console_errs}"
            assert len(desk_page_errs) == 0, f"Desktop page errors: {desk_page_errs}"
            await desk_ctx.close()
            logger.info("✓ [E2E Desktop] Passed: 1280x800 12-digit ID, invite panel, Phase 1 HUD controls & telemetry, 0 overflow, 0 errors.")
        finally:
            await browser.close()


async def run_all() -> None:
    test_game_input_module()
    test_capture_and_webrtc_modules()

    snap = _snapshot_server_state()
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
    open_desk.regenerate_invite_token()
    open_desk.clear_failed_pin_attempts("127.0.0.1")

    app = open_desk.create_app()
    streamer_task = asyncio.create_task(open_desk.screen_streaming_worker())
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", TEST_PORT)
    await site.start()
    base_url = f"http://127.0.0.1:{TEST_PORT}"
    logger.info("Live OpenDesk test server started on %s", base_url)

    try:
        async with aiohttp.ClientSession() as session:
            await run_backend_integration_tests(session, base_url)
            # Prevent live desktop foreground window focus changes on the developer's PC
            # from asynchronously toggling text_input_focus mid-Playwright E2E assertions.
            orig_detect_text = game_input.detect_text_input_state
            orig_detect_game = game_input.detect_foreground_game
            game_input.detect_text_input_state = lambda: {
                "active": False,
                "control": "",
                "reason": "none",
                "is_password": False,
                "cursor_ibeam": False,
            }
            game_input.detect_foreground_game = lambda: {
                "process": "",
                "title": "",
                "category": "desktop",
            }
            open_desk.SERVER_STATE["text_input_active"] = False
            open_desk.SERVER_STATE["cursor_ibeam"] = False
            open_desk.SERVER_STATE["foreground_game"] = ""
            open_desk.SERVER_STATE["foreground_category"] = "desktop"
            try:
                await run_playwright_audit(base_url, session)
            finally:
                game_input.detect_text_input_state = orig_detect_text
                game_input.detect_foreground_game = orig_detect_game
    finally:
        streamer_task.cancel()
        try:
            await streamer_task
        except asyncio.CancelledError:
            pass
        try:
            import media_sidecar
            media_sidecar.shutdown_global_sidecar()
        except Exception:
            pass
        await runner.cleanup()
        _restore_server_state(snap)
        open_desk.clear_failed_pin_attempts("127.0.0.1")

    print("\n" + "=" * 72)
    print("ALL GAME PLATFORM & SECURITY E2E TESTS PASSED WITH 0 ERRORS (100%)!")
    print("=" * 72)


if __name__ == "__main__":
    asyncio.run(run_all())
