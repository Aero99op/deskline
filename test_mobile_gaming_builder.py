#!/usr/bin/env python3
"""End-to-End & Unit Proof Suite for Deskline Adaptive Mobile Touch-Gaming Engine & Modular Builder.

Verifies:
1. [UNIT] `game_input.classify_game_process`: `RobloxPlayerBeta.exe` -> `"roblox"`,
   `TslGame.exe`/`FortniteClient-Win64-Shipping.exe`/`r5apex.exe` -> `"battleroyale"`,
   `GTA5.exe` -> `"gta"`, `ForzaHorizon5.exe` -> `"racing"`, `VALORANT` -> `"fps"`,
   `eldenring.exe` -> `"action"`, `msedge.exe` & `Deskline.exe` -> `"desktop"`.
2. [UNIT] `SessionInputTracker`: `drag_rmb_start`, `drag_rmb_move`, `drag_rmb_end`,
   guaranteed RMB release on `release_all()`, `combo_down`, `combo_up`, `tap_combo`,
   `tap_key`, zero stuck keys.
3. [UNIT] `open_desk.execute_client_event`: `hotkey_combo` with `shift` uses scancodes cleanly,
   plus `key_tap`, `combo_*`, and `rmb_drag_*` events.
4. [E2E Mobile Landscape 844x390] Playwright Edge (`has_touch=True, is_mobile=True`):
   - Simultaneous multi-touch: floating left WASD stick (outer-ring Shift Sprint + Sprint Lock),
     right-half camera swipe in Direct Look & Hold-RMB Drag Look (guaranteed RMB release),
     simultaneous Hold / Toggle / Tap / Combo button bindings.
   - Live Modular Builder: Edit Layout, `+ Add Button`, customize label/key/trigger/shape/opacity,
     `✕ Delete` control.
   - 1-Button Radial Wheel: pointerdown -> pointermove onto slice -> pointerup triggers slice
     binding with 0 clicks leaked to `#display-canvas`.
   - Per-`.exe` Auto-Profile + Roblox Named Sub-Profiles (`Blox Fruits` vs `Arsenal`) across
     page reload, plus JSON Export/Import round-trip & invalid JSON rejection.
   - 1-tap `🎮` collapsed pill toggle + No-Override check (host `desktop` hint never hides
     manually enabled overlay).
   - Ghost Idle fade behavior, `0px` horizontal overflow, `0` console/page errors, `0` stuck keys,
     and `STRAY_PROCS=0` on cleanup.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import tempfile
import time
from typing import Any, Dict, List, Optional

import psutil
from aiohttp import web
from playwright.async_api import Page, async_playwright

import game_input
import media_sidecar
import open_desk
from ui_test_helpers import open_session_settings, set_editor_options

EDGE_LAUNCH_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--autoplay-policy=no-user-gesture-required",
]

MOBILE_SPY_JS = """
(() => {
    window.__sentPackets = [];
    window.__canvasLeaks = 0;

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

    document.addEventListener('DOMContentLoaded', () => {
        const cvs = document.getElementById('display-canvas');
        if (cvs) {
            ['pointerdown', 'mousedown', 'click', 'touchstart'].forEach((evName) => {
                cvs.addEventListener(evName, () => {
                    window.__canvasLeaks += 1;
                }, true);
            });
        }
    });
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


def _snapshot_server_state() -> Dict[str, Any]:
    return {
        k: (list(v) if isinstance(v, list) else v)
        for k, v in open_desk.SERVER_STATE.items()
    }


def _restore_server_state(snap: Dict[str, Any]) -> None:
    open_desk.SERVER_STATE.clear()
    open_desk.SERVER_STATE.update(snap)
    open_desk.CONGESTION_CONTROLLER.set_user_ceiling(int(snap.get("max_bitrate_mbps", 25) or 25))


def test_unit_classifier_tracker_and_events() -> None:
    """Verify classify_game_process, SessionInputTracker extensions, and execute_client_event."""
    print("--- [UNIT] game_input classifier, SessionInputTracker, execute_client_event ---")

    # 1) classify_game_process
    assert game_input.classify_game_process("RobloxPlayerBeta.exe", "Roblox") == "roblox"
    assert game_input.classify_game_process("RobloxStudioBeta.exe", "Roblox Studio") == "roblox"
    assert game_input.classify_game_process("TslGame.exe", "PUBG: BATTLEGROUNDS") == "battleroyale"
    assert game_input.classify_game_process("FortniteClient-Win64-Shipping.exe", "Fortnite") == "battleroyale"
    assert game_input.classify_game_process("r5apex.exe", "Apex Legends") == "battleroyale"
    assert game_input.classify_game_process("GTA5.exe", "Grand Theft Auto V") == "gta"
    assert game_input.classify_game_process("ForzaHorizon5.exe", "Forza Horizon 5") == "racing"
    assert game_input.classify_game_process("VALORANT-Win64-Shipping.exe", "VALORANT") == "fps"
    assert game_input.classify_game_process("eldenring.exe", "ELDEN RING") == "action"
    assert game_input.classify_game_process("msedge.exe", "Deskline") == "desktop"
    assert game_input.classify_game_process("Deskline.exe", "Deskline Host") == "desktop"

    # 2) SessionInputTracker: RMB drag & guaranteed release_all(), combo_down/up, tap_combo, tap_key
    captured: List[game_input.INPUT] = []

    def mock_sender(inp: game_input.INPUT) -> None:
        captured.append(inp)

    tracker = game_input.SessionInputTracker(sender=mock_sender)

    # drag_rmb_start -> drag_rmb_move -> drag_rmb_end
    tracker.drag_rmb_start()
    assert "right" in tracker.held_buttons
    tracker.drag_rmb_move(14.4, -8.3)
    tracker.drag_rmb_end()
    assert "right" not in tracker.held_buttons

    rmb_seq = [
        (inp.mi.dwFlags, inp.mi.dx, inp.mi.dy)
        for inp in captured
        if inp.type == game_input.INPUT_MOUSE
    ]
    assert rmb_seq == [
        (game_input.MOUSEEVENTF_RIGHTDOWN, 0, 0),
        (game_input.MOUSEEVENTF_MOVE, 14, -8),
        (game_input.MOUSEEVENTF_RIGHTUP, 0, 0),
    ], f"Unexpected RMB drag sequence: {rmb_seq}"

    # Interrupted RMB drag -> release_all() MUST release RMB cleanly
    captured.clear()
    tracker.drag_rmb_move(5.0, 2.0)  # auto-starts RMB if not already held
    assert "right" in tracker.held_buttons
    released = tracker.release_all()
    assert released == 1, f"Expected 1 released input, got {released}"
    assert len(tracker.held_buttons) == 0 and len(tracker.held_keys) == 0
    assert any(
        inp.type == game_input.INPUT_MOUSE and inp.mi.dwFlags == game_input.MOUSEEVENTF_RIGHTUP
        for inp in captured
    ), "release_all() did not emit MOUSEEVENTF_RIGHTUP"

    # combo_down / combo_up / tap_combo / tap_key
    captured.clear()
    assert tracker.combo_down(["shift", "w"]) is True
    assert tracker.held_keys == {"shift", "w"}
    down_scans = [(inp.ki.wScan, inp.ki.dwFlags) for inp in captured if inp.type == game_input.INPUT_KEYBOARD]
    assert down_scans == [
        (0x2A, game_input.KEYEVENTF_SCANCODE),
        (0x11, game_input.KEYEVENTF_SCANCODE),
    ], f"Unexpected combo_down scans: {down_scans}"

    captured.clear()
    assert tracker.combo_up(["shift", "w"]) is True
    assert len(tracker.held_keys) == 0
    up_scans = [(inp.ki.wScan, inp.ki.dwFlags) for inp in captured if inp.type == game_input.INPUT_KEYBOARD]
    assert up_scans == [
        (0x11, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
        (0x2A, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
    ], f"Unexpected combo_up reverse-order scans: {up_scans}"

    captured.clear()
    assert tracker.tap_combo(["ctrl", "shift", "esc"]) is True
    assert len(tracker.held_keys) == 0
    tap_combo_scans = [(inp.ki.wScan, inp.ki.dwFlags) for inp in captured if inp.type == game_input.INPUT_KEYBOARD]
    assert tap_combo_scans == [
        (0x1D, game_input.KEYEVENTF_SCANCODE),
        (0x2A, game_input.KEYEVENTF_SCANCODE),
        (0x01, game_input.KEYEVENTF_SCANCODE),
        (0x01, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
        (0x2A, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
        (0x1D, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
    ], f"Unexpected tap_combo scans: {tap_combo_scans}"

    captured.clear()
    assert tracker.tap_key("e") is True
    assert len(tracker.held_keys) == 0
    tap_e_scans = [(inp.ki.wScan, inp.ki.dwFlags) for inp in captured if inp.type == game_input.INPUT_KEYBOARD]
    assert tap_e_scans == [
        (0x12, game_input.KEYEVENTF_SCANCODE),
        (0x12, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
    ], f"Unexpected tap_key scans: {tap_e_scans}"

    # combo_down + release_all() zero stuck keys
    assert tracker.combo_down(["ctrl", "a"]) is True
    assert tracker.release_all() == 2
    assert len(tracker.held_keys) == 0

    # 3) execute_client_event: hotkey_combo with shift uses scancodes cleanly + new tracker events
    orig_default_send = game_input._default_send_input
    os_captured: List[game_input.INPUT] = []

    def fake_default_send(inp: game_input.INPUT) -> int:
        os_captured.append(inp)
        return 1

    game_input._default_send_input = fake_default_send  # type: ignore[assignment]
    try:
        open_desk.execute_client_event(
            {"type": "hotkey_combo", "modifiers": ["ctrl", "shift"], "key": "esc"},
            1920,
            1080,
            tracker=None,
        )
        hk_scans = [(inp.ki.wScan, inp.ki.dwFlags) for inp in os_captured if inp.type == game_input.INPUT_KEYBOARD]
        assert hk_scans == [
            (0x1D, game_input.KEYEVENTF_SCANCODE),
            (0x2A, game_input.KEYEVENTF_SCANCODE),
            (0x01, game_input.KEYEVENTF_SCANCODE),
            (0x01, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
            (0x2A, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
            (0x1D, game_input.KEYEVENTF_SCANCODE | game_input.KEYEVENTF_KEYUP),
        ], f"hotkey_combo with shift did not dispatch expected scancodes: {hk_scans}"

        captured.clear()
        ev_tracker = game_input.SessionInputTracker(sender=mock_sender)
        open_desk.execute_client_event({"type": "rmb_drag_start"}, 1920, 1080, tracker=ev_tracker)
        open_desk.execute_client_event({"type": "rmb_drag_move", "dx": 9, "dy": -4}, 1920, 1080, tracker=ev_tracker)
        open_desk.execute_client_event({"type": "rmb_drag_end"}, 1920, 1080, tracker=ev_tracker)
        open_desk.execute_client_event({"type": "key_tap", "key": "space", "code": "Space"}, 1920, 1080, tracker=ev_tracker)
        open_desk.execute_client_event({"type": "combo_down", "keys": ["shift", "w"]}, 1920, 1080, tracker=ev_tracker)
        open_desk.execute_client_event({"type": "combo_up", "keys": ["shift", "w"]}, 1920, 1080, tracker=ev_tracker)
        open_desk.execute_client_event({"type": "combo_tap", "keys": ["ctrl", "c"]}, 1920, 1080, tracker=ev_tracker)
        assert len(ev_tracker.held_keys) == 0 and len(ev_tracker.held_buttons) == 0
        assert len(captured) >= 10
    finally:
        game_input._default_send_input = orig_default_send

    print("  [UNIT] Passed: classifier (roblox/battleroyale/Deskline.exe), RMB drag, combo/tap, shift hotkey_combo.")


async def _get_state(page: Page) -> Dict[str, Any]:
    return await page.evaluate("() => window.__DESKLINE_RENDER_STATE__ || window.__OPENDESK_RENDER_STATE__ || {}")


async def _connect_mobile_session(page: Page, url: str) -> None:
    await page.goto(url, wait_until="domcontentloaded")
    await page.wait_for_function(
        "() => document.getElementById('view-session') && document.getElementById('view-session').classList.contains('active')",
        timeout=12000,
    )
    await page.wait_for_function(
        "() => document.getElementById('session-overlay') && !document.getElementById('session-overlay').classList.contains('visible')",
        timeout=12000,
    )


async def run_mobile_builder_e2e() -> Dict[str, Any]:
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
    open_desk.SERVER_STATE["auto_scale_resolution"] = False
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

    app = open_desk.create_app()
    streamer_task = asyncio.create_task(open_desk.screen_streaming_worker())
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()

    base_url = f"http://127.0.0.1:{port}"
    browser = None
    prompt_queue: List[str] = []

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                channel="msedge",
                headless=True,
                args=EDGE_LAUNCH_ARGS,
            )
            ctx = await browser.new_context(
                viewport={"width": 844, "height": 390},
                has_touch=True,
                is_mobile=True,
            )
            await ctx.add_init_script(MOBILE_SPY_JS)
            page = await ctx.new_page()

            console_errors: List[str] = []
            page_errors: List[str] = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))

            async def _on_dialog(dialog) -> None:
                if dialog.type == "prompt":
                    ans = prompt_queue.pop(0) if prompt_queue else dialog.default_value
                    await dialog.accept(ans)
                else:
                    await dialog.accept()

            page.on("dialog", lambda d: asyncio.create_task(_on_dialog(d)))

            try:
                # Disable live WebRTC/WebCodecs media churn during UI builder tests by navigating cleanly
                await _connect_mobile_session(page, f"{base_url}/?invite={inv_tok}")
                overflow0 = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                assert overflow0 <= 0, f"Initial mobile 844x390 horizontal overflow: {overflow0}px"

                # --------------------------------------------------------------
                # 1) Simultaneous Multi-Touch: Left Stick (Sprint + Sprint Lock),
                #    Right Look (Hold-RMB & Direct Look), + Hold/Toggle/Tap/Combo Buttons
                # --------------------------------------------------------------
                print("--- [E2E 1] Multi-Touch (Stick + Sprint Lock + Hold-RMB/Direct Look + Hold/Toggle/Tap/Combo) ---")
                await page.select_option("#opt-preset", "roblox")
                await page.wait_for_function("() => document.getElementById('game-overlay').classList.contains('active')")

                st_roblox = await _get_state(page)
                assert st_roblox.get("cameraMode") == "direct", (
                    f"Roblox default cameraMode must be 'direct' (no accidental RMB/Scope on swipe): {st_roblox}"
                )

                # Verify default Direct Look emits mouse_move_rel with ZERO accidental RMB down on right swipe
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const rz = document.getElementById('zone-right-look');
                    const rr = rz.getBoundingClientRect();
                    const rx = rr.left + rr.width * 0.4;
                    const ry = rr.top + rr.height * 0.5;
                    rz.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 110, pointerType: 'touch', clientX: rx, clientY: ry }));
                    rz.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 110, pointerType: 'touch', clientX: rx + 35, clientY: ry - 12 }));
                    rz.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 110, pointerType: 'touch', clientX: rx + 35, clientY: ry - 12 }));
                }
                """)
                await page.wait_for_timeout(80)
                dir_pkts = await page.evaluate("() => window.__sentPackets")
                assert any(p.get("type") == "mouse_move_rel" for p in dir_pkts), f"Direct Look missing mouse_move_rel: {dir_pkts}"
                assert not any(p.get("button") == "right" or p.get("type") == "rmb_drag_start" for p in dir_pkts), (
                    f"Default Direct Look unexpectedly held RMB/Scope: {dir_pkts}"
                )

                # Explicitly toggle to Hold-RMB Drag Look via #btn-camera-mode-toggle
                await page.click("#btn-camera-mode-toggle")
                st_rmb = await _get_state(page)
                assert st_rmb.get("cameraMode") == "hold_rmb", f"Toggle did not switch to hold_rmb: {st_rmb}"

                # Test Hold-RMB Drag Look + simultaneous Left Stick >80% Sprint + Jump Hold button
                await page.evaluate("() => { window.__sentPackets = []; }")
                await page.evaluate("""
                () => {
                    const lz = document.getElementById('zone-left-stick');
                    const rz = document.getElementById('zone-right-look');
                    const jumpBtn = Array.from(document.querySelectorAll('#game-controls-layer .vbtn'))
                        .find(n => n.textContent.toLowerCase().includes('jump') || n.dataset.ctrlId.includes('jump'));
                    if (!jumpBtn) throw new Error('Missing Jump button in roblox preset');
                    const lr = lz.getBoundingClientRect();
                    const rr = rz.getBoundingClientRect();
                    const jr = jumpBtn.getBoundingClientRect();

                    const ptr = (el, type, id, x, y) => {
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
                    const jx = jr.left + jr.width / 2;
                    const jy = jr.top + jr.height / 2;

                    ptr(lz, 'pointerdown', 101, lx, ly);
                    ptr(rz, 'pointerdown', 102, rx, ry);
                    ptr(jumpBtn, 'pointerdown', 103, jx, jy);

                    const stickNode = document.querySelector('#game-controls-layer [data-ctrl-id="wasd_stick"]');
                    const stickR = stickNode ? Math.max(40, (stickNode.getBoundingClientRect().width || 116) / 2) : 58;
                    const sprintDist = Math.round(stickR * 1.02); // >80% and <=125% so outer-ring Shift fires without Sprint Lock

                    // Move left stick >80% upward -> w + shift; swipe right look >6px -> Hold-RMB + mouse_move_rel
                    ptr(lz, 'pointermove', 101, lx, ly - sprintDist);
                    ptr(rz, 'pointermove', 102, rx + 30, ry - 18);

                    // Release all 3 pointers
                    ptr(jumpBtn, 'pointerup', 103, jx, jy);
                    ptr(rz, 'pointerup', 102, rx + 30, ry - 18);
                    ptr(lz, 'pointerup', 101, lx, ly - sprintDist);
                }
                """)
                await page.wait_for_timeout(100)
                pkts = await page.evaluate("() => window.__sentPackets")
                k_downs = [p.get("key") for p in pkts if p.get("type") == "key_down"]
                k_ups = [p.get("key") for p in pkts if p.get("type") == "key_up"]
                rmb_downs = [p for p in pkts if (p.get("type") == "mouse_down" and p.get("button") == "right") or p.get("type") == "rmb_drag_start"]
                rmb_ups = [p for p in pkts if (p.get("type") == "mouse_up" and p.get("button") == "right") or p.get("type") == "rmb_drag_end"]
                rel_moves = [p for p in pkts if p.get("type") in ("mouse_move_rel", "rmb_drag_move")]

                assert "w" in k_downs and "shift" in k_downs, f"Missing w/shift key_down on outer ring: {pkts}"
                assert (" " in k_downs or "space" in k_downs), f"Missing Jump space key_down: {pkts}"
                assert "w" in k_ups and "shift" in k_ups and (" " in k_ups or "space" in k_ups), f"Missing key_up on release: {pkts}"
                assert len(rmb_downs) >= 1 and len(rmb_ups) >= 1, f"Hold-RMB Drag Look missing down/up: {pkts}"
                assert len(rel_moves) >= 1, f"Hold-RMB Drag Look missing relative move: {pkts}"

                # Guaranteed RMB release on pointercancel during Hold-RMB drag
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const rz = document.getElementById('zone-right-look');
                    const rr = rz.getBoundingClientRect();
                    const rx = rr.left + rr.width * 0.35;
                    const ry = rr.top + rr.height * 0.45;
                    rz.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 109, pointerType: 'touch', clientX: rx, clientY: ry }));
                    rz.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 109, pointerType: 'touch', clientX: rx + 25, clientY: ry }));
                    rz.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, cancelable: true, pointerId: 109, pointerType: 'touch', clientX: rx + 25, clientY: ry }));
                }
                """)
                await page.wait_for_timeout(80)
                cancel_pkts = await page.evaluate("() => window.__sentPackets")
                assert any(
                    (p.get("type") == "mouse_up" and p.get("button") == "right") or p.get("type") == "rmb_drag_end"
                    for p in cancel_pkts
                ), f"pointercancel did not guarantee RMB release: {cancel_pkts}"

                # Switch camera mode back to Direct Look via #btn-camera-mode-toggle
                await page.click("#btn-camera-mode-toggle")
                st_dir = await _get_state(page)
                assert st_dir.get("cameraMode") == "direct", f"Toggle did not switch back to direct look: {st_dir}"

                # Sprint Lock: drag left stick straight up > 125% radius, release -> w + shift stay held until next stick touch
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const lz = document.getElementById('zone-left-stick');
                    const lr = lz.getBoundingClientRect();
                    const lx = lr.left + lr.width * 0.45;
                    const ly = lr.top + lr.height * 0.72;
                    lz.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 111, pointerType: 'touch', clientX: lx, clientY: ly }));
                    lz.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 111, pointerType: 'touch', clientX: lx, clientY: ly - 155 }));
                    lz.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 111, pointerType: 'touch', clientX: lx, clientY: ly - 155 }));
                }
                """)
                await page.wait_for_timeout(80)
                sl_pkts = await page.evaluate("() => window.__sentPackets")
                sl_downs = {p.get("key") for p in sl_pkts if p.get("type") == "key_down"}
                sl_ups = {p.get("key") for p in sl_pkts if p.get("type") == "key_up"}
                assert "w" in sl_downs and "shift" in sl_downs, f"Sprint Lock failed to press w/shift: {sl_pkts}"
                assert "w" not in sl_ups and "shift" not in sl_ups, f"Sprint Lock released w/shift prematurely on pointerup: {sl_pkts}"

                # Next touch on left stick cancels Sprint Lock and releases cleanly on pointerup
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const lz = document.getElementById('zone-left-stick');
                    const lr = lz.getBoundingClientRect();
                    const lx = lr.left + lr.width * 0.45;
                    const ly = lr.top + lr.height * 0.72;
                    lz.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 112, pointerType: 'touch', clientX: lx, clientY: ly }));
                    lz.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 112, pointerType: 'touch', clientX: lx, clientY: ly }));
                }
                """)
                await page.wait_for_timeout(80)
                sl_rel_pkts = await page.evaluate("() => window.__sentPackets")
                sl_rel_ups = {p.get("key") for p in sl_rel_pkts if p.get("type") == "key_up"}
                assert "w" in sl_rel_ups and "shift" in sl_rel_ups, f"Next stick touch did not release Sprint Lock: {sl_rel_pkts}"

                # Test Toggle button (Sprint in Roblox) + Tap button (Menu esc in Roblox)
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const tapBtn = (btn, id) => {
                        const r = btn.getBoundingClientRect();
                        const x = r.left + r.width / 2, y = r.top + r.height / 2;
                        btn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: x, clientY: y }));
                        btn.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: x, clientY: y }));
                    };
                    const sprintBtn = Array.from(document.querySelectorAll('#game-controls-layer .vbtn'))
                        .find(n => n.textContent.toLowerCase().includes('sprint'));
                    const menuBtn = Array.from(document.querySelectorAll('#game-controls-layer .vbtn'))
                        .find(n => n.textContent.toLowerCase().includes('menu'));
                    if (!sprintBtn || !menuBtn) throw new Error('Missing Sprint or Menu button in Roblox preset');
                    tapBtn(sprintBtn, 121);
                    tapBtn(menuBtn, 122);
                }
                """)
                await page.wait_for_timeout(120)
                tt_pkts = await page.evaluate("() => window.__sentPackets")
                assert any(p.get("type") == "key_down" and p.get("key") == "shift" for p in tt_pkts), f"Toggle Sprint did not send key_down shift: {tt_pkts}"
                assert not any(p.get("type") == "key_up" and p.get("key") == "shift" for p in tt_pkts), f"Toggle Sprint released on 1st tap: {tt_pkts}"
                assert any(p.get("type") in ("key_down", "key_tap") and "esc" in str(p.get("key", "")).lower() for p in tt_pkts), f"Tap Menu missing esc down/tap: {tt_pkts}"
                assert any(p.get("type") in ("key_up", "key_tap") and "esc" in str(p.get("key", "")).lower() for p in tt_pkts), f"Tap Menu missing esc auto-release: {tt_pkts}"

                # 2nd tap on Toggle Sprint releases shift
                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const sprintBtn = Array.from(document.querySelectorAll('#game-controls-layer .vbtn'))
                        .find(n => n.textContent.toLowerCase().includes('sprint'));
                    const r = sprintBtn.getBoundingClientRect();
                    sprintBtn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 123, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                    sprintBtn.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 123, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                }
                """)
                await page.wait_for_timeout(80)
                t2_pkts = await page.evaluate("() => window.__sentPackets")
                assert any(p.get("type") == "key_up" and p.get("key") == "shift" for p in t2_pkts), f"2nd tap on Toggle Sprint did not release shift: {t2_pkts}"

                # --------------------------------------------------------------
                # 2) Live Modular Builder: + Add Button, Label/Key/Trigger/Shape/Opacity, Combo, Delete
                # --------------------------------------------------------------
                print("--- [E2E 2] Live Modular Builder (+ Add, Label/Rebind/Trigger/Shape/Opacity/Combo, Delete) ---")
                count_before = await page.locator("#game-controls-layer .vctrl").count()
                await page.click("#btn-edit-layout")
                await page.wait_for_function("() => document.getElementById('customizer-toolbar').classList.contains('open')")

                await page.click("#btn-add-btn")
                await set_editor_options(page, True)
                await page.wait_for_timeout(60)
                count_after_add = await page.locator("#game-controls-layer .vctrl").count()
                assert count_after_add == count_before + 1, f"Expected {count_before + 1} controls after +Add Button, got {count_after_add}"

                # Customize label, trigger mode, shape, opacity, rebind key
                await page.fill("#customizer-label-input", "Dash")
                await page.locator("#customizer-label-input").dispatch_event("input")
                await page.select_option("#sel-ctrl-trigger", "toggle")
                await page.click("#btn-ctrl-shape")
                await page.locator("#customizer-opacity-slider").evaluate("el => { el.value = '0.45'; el.dispatchEvent(new Event('input', { bubbles: true })); }")

                await page.click("#btn-customizer-rebind")
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')")
                await page.keyboard.press("q")
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")

                selected_info = await page.evaluate("""
                () => {
                    const sel = document.querySelector('#game-controls-layer .vctrl.selected');
                    if (!sel) return null;
                    return {
                        id: sel.dataset.ctrlId,
                        label: (sel.querySelector('.vbtn-label')?.textContent || '').trim(),
                        key: (sel.querySelector('.vbtn-key')?.textContent || '').trim(),
                        opacity: sel.style.getPropertyValue('--ctrl-opacity'),
                        className: sel.className,
                        shape: sel.dataset.shape || ''
                    };
                }
                """)
                assert selected_info is not None, "Added button is not selected"
                assert selected_info["label"] == "Dash", f"Label update failed: {selected_info}"
                assert selected_info["key"].upper().startswith("Q"), f"Key rebind failed: {selected_info}"
                assert selected_info["opacity"] == "0.45", f"Opacity update failed: {selected_info}"
                assert "pill" in selected_info["className"] or selected_info["shape"] == "pill", (
                    f"Shape toggle to pill failed: {selected_info}"
                )

                # Test Combo binding on an added button by binding combo:shift+e via custom combo UI
                # First delete the temporary Dash button to prove Delete Control works cleanly
                await page.click("#btn-delete-control")
                await page.wait_for_timeout(60)
                count_after_del = await page.locator("#game-controls-layer .vctrl").count()
                assert count_after_del == count_before, f"Expected {count_before} controls after Delete, got {count_after_del}"

                # Add a Combo button via builder + rebind modal custom combo input
                await page.click("#btn-add-btn")
                await set_editor_options(page, True)
                await page.fill("#customizer-label-input", "SuperDash")
                await page.locator("#customizer-label-input").dispatch_event("input")
                await page.select_option("#sel-ctrl-trigger", "hold")
                await page.click("#btn-customizer-rebind")
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')")
                await page.fill("#rebind-custom-input", "Shift+E")
                await page.click("#btn-rebind-custom-apply")
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")
                await page.click("#btn-customizer-done")
                await page.wait_for_function("() => !document.getElementById('customizer-toolbar').classList.contains('open')")

                await page.evaluate("""
                () => {
                    window.__sentPackets = [];
                    const btn = Array.from(document.querySelectorAll('#game-controls-layer .vbtn'))
                        .find(n => n.textContent.includes('SuperDash'));
                    const r = btn.getBoundingClientRect();
                    const x = r.left + r.width / 2, y = r.top + r.height / 2;
                    btn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 130, pointerType: 'touch', clientX: x, clientY: y }));
                    btn.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 130, pointerType: 'touch', clientX: x, clientY: y }));
                }
                """)
                await page.wait_for_timeout(80)
                cb_pkts = await page.evaluate("() => window.__sentPackets")
                cb_downs = {p.get("key") for p in cb_pkts if p.get("type") in ("key_down", "combo_down")}
                cb_ups = {p.get("key") for p in cb_pkts if p.get("type") in ("key_up", "combo_up")}
                assert ("shift" in cb_downs and "e" in cb_downs) or any(p.get("type") == "combo_down" for p in cb_pkts), (
                    f"Combo button did not press shift+e: {cb_pkts}"
                )
                assert ("shift" in cb_ups and "e" in cb_ups) or any(p.get("type") == "combo_up" for p in cb_pkts), (
                    f"Combo button did not release shift+e: {cb_pkts}"
                )

                # Clean up SuperDash button
                await page.click("#btn-edit-layout")
                await page.evaluate("""
                () => {
                    const btn = Array.from(document.querySelectorAll('#game-controls-layer .vbtn'))
                        .find(n => n.textContent.includes('SuperDash'));
                    if (btn) {
                        const r = btn.getBoundingClientRect();
                        btn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 131, pointerType: 'touch', clientX: r.left + 4, clientY: r.top + 4 }));
                        btn.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 131, pointerType: 'touch', clientX: r.left + 4, clientY: r.top + 4 }));
                    }
                }
                """)
                await page.click("#btn-delete-control")
                await page.click("#btn-customizer-done")

                # --------------------------------------------------------------
                # 3) 1-Button Radial Wheel (0 clicks leaked to #display-canvas)
                # --------------------------------------------------------------
                print("--- [E2E 3] 1-Button Radial Wheel (Zero Canvas Click Leak) ---")
                await page.evaluate("() => { window.__sentPackets = []; window.__canvasLeaks = 0; }")
                wheel_info = await page.evaluate("""
                () => {
                    const wBtn = document.querySelector('#game-controls-layer .vwheel-trigger, #game-controls-layer [data-ctrl-id*="wheel"]');
                    if (!wBtn) return { found: false };
                    const r = wBtn.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const cy = r.top + r.height / 2;
                    wBtn.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 140, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                    const overlay = document.getElementById('radial-wheel-overlay');
                    const isOpen = overlay ? overlay.classList.contains('open') : false;
                    const slices = document.querySelectorAll('#radial-wheel-overlay .radial-slice-chip, [data-slice-index]');
                    const sliceCount = slices.length;
                    // Move pointer 72px to the right of pointerdown origin (outside 26px deadzone)
                    const tx = cx + 72;
                    const ty = cy;
                    wBtn.dispatchEvent(new PointerEvent('pointermove', {
                        bubbles: true, cancelable: true, pointerId: 140, pointerType: 'touch', clientX: tx, clientY: ty
                    }));
                    const activeSlices = document.querySelectorAll('#radial-wheel-overlay .radial-slice-chip.active').length;
                    wBtn.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 140, pointerType: 'touch', clientX: tx, clientY: ty
                    }));
                    const stillOpen = overlay ? overlay.classList.contains('open') : false;
                    return { found: true, isOpen, sliceCount, activeSlices, stillOpen };
                }
                """)
                await page.wait_for_timeout(120)
                assert wheel_info.get("found") is True and wheel_info.get("isOpen") is True, (
                    f"Radial wheel trigger/overlay failed to open: {wheel_info}"
                )
                assert int(wheel_info.get("sliceCount", 0)) >= 6, f"Expected >= 6 radial slices, got {wheel_info}"
                assert int(wheel_info.get("activeSlices", 0)) == 1, f"Expected 1 active slice on move, got {wheel_info}"
                assert wheel_info.get("stillOpen") is False, f"Radial wheel did not close on pointerup: {wheel_info}"
                rad_pkts = await page.evaluate("() => window.__sentPackets")
                canvas_leaks = await page.evaluate("() => window.__canvasLeaks")
                assert canvas_leaks == 0, f"Radial wheel leaked {canvas_leaks} events onto #display-canvas!"
                assert not any(p.get("type") == "touch_tap" for p in rad_pkts), f"Radial wheel leaked touch_tap: {rad_pkts}"
                assert any(p.get("type") in ("key_down", "key_tap", "mouse_down", "combo_tap") for p in rad_pkts), (
                    f"Radial wheel did not trigger selected slice binding: {rad_pkts}"
                )

                # --------------------------------------------------------------
                # 4) Per-.exe Auto-Profile + Roblox Sub-Profiles (Blox Fruits vs Arsenal) + Reload + JSON Export/Import
                # --------------------------------------------------------------
                print("--- [E2E 4] Per-.exe Auto-Profile + Sub-Profiles (Blox Fruits/Arsenal) + Reload + JSON Export/Import ---")
                await open_desk._broadcast_control_json({
                    "type": "game_hint",
                    "category": "roblox",
                    "process": "RobloxPlayerBeta.exe",
                    "title": "Roblox",
                })
                await page.wait_for_function("() => document.getElementById('opt-preset').value === 'roblox'", timeout=5000)

                await page.click("#btn-edit-layout")
                await page.wait_for_function("() => document.getElementById('customizer-toolbar').classList.contains('open')")

                # Create "Blox Fruits" sub-profile (explicitly opt into hold_rmb for 3rd-person orbit)
                await set_editor_options(page, True)
                await page.click("#btn-new-subprofile")
                await page.wait_for_function("() => document.getElementById('subprofile-modal').classList.contains('open')")
                await page.fill("#subprofile-name-input", "Blox Fruits")
                await page.click("#btn-confirm-subprofile")
                await page.wait_for_function("() => !document.getElementById('subprofile-modal').classList.contains('open')")
                await page.select_option("#sel-camera-mode", "hold_rmb")
                await page.click("#btn-add-btn")
                await page.fill("#customizer-label-input", "Fruit Z")
                await page.locator("#customizer-label-input").dispatch_event("input")

                # Switch back to Default before creating "Arsenal" so Blox Fruits & Arsenal remain distinct
                await page.select_option("#sel-subprofile", "Default")
                await page.wait_for_timeout(60)
                await page.click("#btn-new-subprofile")
                await page.wait_for_function("() => document.getElementById('subprofile-modal').classList.contains('open')")
                await page.fill("#subprofile-name-input", "Arsenal")
                await page.click("#btn-confirm-subprofile")
                await page.wait_for_function("() => !document.getElementById('subprofile-modal').classList.contains('open')")
                await page.select_option("#sel-camera-mode", "direct")
                await page.click("#btn-add-btn")
                await page.fill("#customizer-label-input", "Knife")
                await page.locator("#customizer-label-input").dispatch_event("input")

                # Switch between Blox Fruits and Arsenal and verify separation
                await page.select_option("#sel-subprofile", "Blox Fruits")
                await page.wait_for_timeout(60)
                bf_labels = await page.evaluate("() => Array.from(document.querySelectorAll('#game-controls-layer .vbtn-label')).map(n => n.textContent.trim())")
                assert "Fruit Z" in bf_labels and "Knife" not in bf_labels, f"Blox Fruits sub-profile mismatch: {bf_labels}"
                assert (await _get_state(page)).get("cameraMode") == "hold_rmb"

                await page.select_option("#sel-subprofile", "Arsenal")
                await page.wait_for_timeout(60)
                ar_labels = await page.evaluate("() => Array.from(document.querySelectorAll('#game-controls-layer .vbtn-label')).map(n => n.textContent.trim())")
                assert "Knife" in ar_labels and "Fruit Z" not in ar_labels, f"Arsenal sub-profile mismatch: {ar_labels}"
                assert (await _get_state(page)).get("cameraMode") == "direct"

                # JSON Export & Invalid JSON Rejection + Valid Import Round-Trip
                await page.select_option("#sel-subprofile", "Blox Fruits")
                await page.wait_for_timeout(60)
                await page.click("#btn-export-profile")
                await page.wait_for_function("() => document.getElementById('profile-json-modal').classList.contains('open')")
                exported_json = await page.evaluate("() => document.getElementById('profile-json-textarea')?.value || ''")
                assert exported_json and "Blox Fruits" in exported_json and "Fruit Z" in exported_json, (
                    f"Exported JSON missing Blox Fruits sub-profile: {exported_json[:250]}"
                )
                parsed_export = json.loads(exported_json)
                assert isinstance(parsed_export, dict) and isinstance(parsed_export.get("controls"), list)
                await page.click("#btn-close-profile-json-modal")
                await page.wait_for_function("() => !document.getElementById('profile-json-modal').classList.contains('open')")

                # Test invalid JSON rejection
                await page.click("#btn-import-profile")
                await page.wait_for_function("() => document.getElementById('profile-json-modal').classList.contains('open')")
                await page.fill("#profile-json-textarea", "{invalid json !!!")
                await page.click("#btn-apply-import-json")
                await page.wait_for_timeout(80)
                # Modal stays open on error and existing controls remain intact
                assert await page.evaluate("() => document.getElementById('profile-json-modal').classList.contains('open')") is True
                bf_after_bad = await page.evaluate("() => Array.from(document.querySelectorAll('#game-controls-layer .vbtn-label')).map(n => n.textContent.trim())")
                assert "Fruit Z" in bf_after_bad, f"Invalid JSON corrupted active sub-profile: {bf_after_bad}"

                # Test valid JSON import round-trip (mutate exported label -> import -> verify applied)
                mutated_json = exported_json.replace('"Fruit Z"', '"Fruit X"')
                await page.fill("#profile-json-textarea", mutated_json)
                await page.click("#btn-apply-import-json")
                await page.wait_for_function("() => !document.getElementById('profile-json-modal').classList.contains('open')")
                bf_imported = await page.evaluate("() => Array.from(document.querySelectorAll('#game-controls-layer .vbtn-label')).map(n => n.textContent.trim())")
                assert "Fruit X" in bf_imported, f"Valid JSON import did not apply mutated label: {bf_imported}"

                await page.click("#btn-customizer-done")

                # Reload page & verify persistence across reload
                v2_raw = await page.evaluate("() => localStorage.getItem('deskline_layout_profiles_v2')")
                assert v2_raw and "RobloxPlayerBeta.exe".lower() in v2_raw.lower(), (
                    f"deskline_layout_profiles_v2 missing exe:robloxplayerbeta.exe: {v2_raw}"
                )

                await page.reload(wait_until="domcontentloaded")
                await _connect_mobile_session(page, f"{base_url}/?invite={inv_tok}")
                await open_desk._broadcast_control_json({
                    "type": "game_hint",
                    "category": "roblox",
                    "process": "RobloxPlayerBeta.exe",
                    "title": "Roblox",
                })
                await page.wait_for_function("() => document.getElementById('opt-preset').value === 'roblox'", timeout=5000)
                reloaded_labels = await page.evaluate("() => Array.from(document.querySelectorAll('#game-controls-layer .vbtn-label')).map(n => n.textContent.trim())")
                assert "Fruit X" in reloaded_labels, f"Roblox sub-profile did not persist across reload: {reloaded_labels}"

                # --------------------------------------------------------------
                # 5) Turning game controls on by hand + No-Override Check + Ghost Idle Fade
                # --------------------------------------------------------------
                print("--- [E2E 5] Game controls by hand + No-Override + Ghost Idle Fade + Overflow ---")
                await page.select_option("#opt-preset", "desktop")
                await page.wait_for_function("() => !document.getElementById('game-overlay').classList.contains('active')")

                # Choosing a game layout turns the overlay ON
                await page.select_option("#opt-preset", "roblox")
                await page.wait_for_function("() => document.getElementById('game-overlay').classList.contains('active')", timeout=5000)
                st_manual = await _get_state(page)
                assert st_manual.get("userManuallyEnabledOverlay") is True, f"userManuallyEnabledOverlay not set: {st_manual}"

                # Host sends game_hint("desktop") -> MUST NOT override manually enabled overlay!
                await open_desk._broadcast_control_json({
                    "type": "game_hint",
                    "category": "desktop",
                    "process": "msedge.exe",
                    "title": "Edge",
                })
                await page.wait_for_timeout(180)
                still_active = await page.evaluate("() => document.getElementById('game-overlay').classList.contains('active')")
                assert still_active is True, "Host desktop game_hint forcibly hid manually enabled overlay!"

                # Ghost Idle Fade: wait ~2.8s without touching -> fades; pointerdown -> snaps back immediately
                await page.wait_for_timeout(2800)
                faded_state = await page.evaluate("""
                () => {
                    const layer = document.getElementById('game-controls-layer');
                    const op = parseFloat(getComputedStyle(layer).opacity || '1');
                    return { op, ghostClass: layer.classList.contains('ghost-idle') || document.getElementById('game-overlay').classList.contains('ghost-idle') };
                }
                """)
                assert faded_state["op"] <= 0.35 or faded_state["ghostClass"], (
                    f"Ghost Idle did not fade controls after 2.8s idle: {faded_state}"
                )

                await page.evaluate("""
                () => {
                    const rz = document.getElementById('zone-right-look');
                    const r = rz.getBoundingClientRect();
                    rz.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 160, pointerType: 'touch', clientX: r.left + 20, clientY: r.top + 20 }));
                    rz.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 160, pointerType: 'touch', clientX: r.left + 20, clientY: r.top + 20 }));
                }
                """)
                await page.wait_for_timeout(80)
                woke_op = await page.evaluate("() => parseFloat(getComputedStyle(document.getElementById('game-controls-layer')).opacity || '1')")
                assert woke_op >= 0.7, f"Ghost Idle did not wake immediately on touch: opacity={woke_op}"

                # Choosing Desktop -> cleanly returns to desktop
                await page.select_option("#opt-preset", "desktop")
                await page.wait_for_function("() => !document.getElementById('game-overlay').classList.contains('active')", timeout=5000)

                # --------------------------------------------------------------
                # 6) Settings > Touch controls opens the editor: Tap Screen to Place Custom Key,
                #    Modifier Combo Chips, Wheel Binding, Inline Delete, & Key Execution
                # --------------------------------------------------------------
                print("--- [E2E 6] BlueStacks Tap-to-Place Custom Keymapper + Combo Chips + Wheel + Inline Delete ---")
                await open_session_settings(page)
                await page.click("#btn-sheet-edit-layout")
                await page.wait_for_function(
                    "() => document.getElementById('game-overlay').classList.contains('editing') && document.getElementById('keymapper-banner').classList.contains('open')",
                    timeout=5000,
                )
                overflow_km = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                assert overflow_km <= 0, f"Keymapper mode 844x390 horizontal overflow: {overflow_km}px"

                # Tap empty screen spot (66%, 40%) -> immediately places button & opens key picker
                await page.evaluate("""
                () => {
                    const ov = document.getElementById('game-overlay');
                    const r = ov.getBoundingClientRect();
                    ov.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 201, pointerType: 'touch',
                        clientX: r.left + r.width * 0.66, clientY: r.top + r.height * 0.40
                    }));
                }
                """)
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')", timeout=5000)
                await page.locator("#rebind-quick-grid .rebind-chip", has_text=re.compile(r"^G$")).first.click()
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")

                placed_g = await page.evaluate("""
                () => {
                    const n = document.querySelector('#game-controls-layer .vbtn.selected');
                    return n ? { id: n.dataset.ctrlId, label: n.querySelector('.vbtn-label')?.textContent?.trim(), key: n.querySelector('.vbtn-key')?.textContent?.trim(), left: parseFloat(n.style.left), top: parseFloat(n.style.top) } : null;
                }
                """)
                assert placed_g and placed_g["label"] == "G" and abs(placed_g["left"] - 66.0) < 4.0 and abs(placed_g["top"] - 40.0) < 4.0, (
                    f"Tap-to-place key G failed: {placed_g}"
                )

                # Tap another spot (56%, 40%) -> build Shift+F via modifier chip + key chip
                await page.evaluate("""
                () => {
                    const ov = document.getElementById('game-overlay');
                    const r = ov.getBoundingClientRect();
                    ov.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 202, pointerType: 'touch',
                        clientX: r.left + r.width * 0.56, clientY: r.top + r.height * 0.40
                    }));
                }
                """)
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')", timeout=5000)
                await page.click('#rebind-mod-row .rebind-mod-chip[data-mod="shift"]')
                await page.locator("#rebind-quick-grid .rebind-chip", has_text=re.compile(r"^F$")).first.click()
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")
                placed_combo = await page.evaluate("() => document.querySelector('#game-controls-layer .vbtn.selected .vbtn-label')?.textContent?.trim()")
                assert placed_combo == "SHIFT+F", f"Combo chip tap-to-place failed: {placed_combo}"

                # Tap another spot (46%, 40%) -> bind Wheel Up (Whl↑)
                await page.evaluate("""
                () => {
                    const ov = document.getElementById('game-overlay');
                    const r = ov.getBoundingClientRect();
                    ov.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 203, pointerType: 'touch',
                        clientX: r.left + r.width * 0.46, clientY: r.top + r.height * 0.40
                    }));
                }
                """)
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')", timeout=5000)
                await page.locator("#rebind-quick-grid .rebind-chip", has_text="Whl↑").first.click()
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")
                placed_whl_id = await page.evaluate("() => document.querySelector('#game-controls-layer .vbtn.selected')?.dataset?.ctrlId || ''")
                assert placed_whl_id, "Wheel Up control not placed"

                # Exit the editor and test pressing placed G & Wheel Up buttons
                await page.click("#btn-customizer-done")
                await page.wait_for_function("() => !document.getElementById('game-overlay').classList.contains('editing')")
                await page.evaluate("""
                ([gid, wid]) => {
                    window.__sentPackets = [];
                    const gBtn = document.querySelector(`[data-ctrl-id="${gid}"]`);
                    const wBtn = document.querySelector(`[data-ctrl-id="${wid}"]`);
                    if (!gBtn || !wBtn) throw new Error('Placed custom buttons missing');
                    const tap = (el, pid) => {
                        const r = el.getBoundingClientRect();
                        el.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: pid, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                        el.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: pid, pointerType: 'touch', clientX: r.left + r.width/2, clientY: r.top + r.height/2 }));
                    };
                    tap(gBtn, 210);
                    tap(wBtn, 211);
                }
                """, [placed_g["id"], placed_whl_id])
                await page.wait_for_timeout(80)
                km_pkts = await page.evaluate("() => window.__sentPackets")
                assert any(p.get("type") == "key_down" and p.get("key") == "g" for p in km_pkts), f"Placed G key_down missing: {km_pkts}"
                assert any(p.get("type") == "key_up" and p.get("key") == "g" for p in km_pkts), f"Placed G key_up missing: {km_pkts}"
                assert any(p.get("type") == "mouse_scroll" and p.get("delta") == 3 for p in km_pkts), f"Placed Wheel Up mouse_scroll missing: {km_pkts}"

                # Re-enter Keymapper and delete placed Wheel button via inline ✕ badge
                await page.click("#btn-edit-layout")
                await page.wait_for_function("() => document.getElementById('game-overlay').classList.contains('editing')")
                await page.evaluate("""
                (wid) => {
                    const badge = document.querySelector(`[data-ctrl-id="${wid}"] .vctrl-del-badge`);
                    if (!badge) throw new Error('Missing inline delete badge');
                    badge.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 215, pointerType: 'touch' }));
                }
                """, placed_whl_id)
                await page.wait_for_timeout(60)
                whl_exists = await page.evaluate("(wid) => Boolean(document.querySelector(`[data-ctrl-id=\"${wid}\"]`))", placed_whl_id)
                assert whl_exists is False, "Inline ✕ badge did not delete custom key control"
                await page.click("#btn-customizer-done")
                await page.wait_for_function("() => !document.getElementById('game-overlay').classList.contains('editing')")

                # --------------------------------------------------------------
                # 7) Decluttered HUD Ordering, Compact Keymapper Chrome,
                #    Separate RMB vs RMB Swipe (Keymapper & Laptop 1:1 Kbd)
                # --------------------------------------------------------------
                print("--- [E2E 7] Clean HUD Ordering, Compact Keymapper Chrome, & Separate RMB vs RMB Swipe ---")
                await page.click("#btn-hud-collapse")
                await page.wait_for_selector("#hud-main-pill.hidden", state="attached", timeout=5000)
                await page.click("#hud-collapsed-pill")
                await page.wait_for_selector("#hud-main-pill:not(.hidden)", timeout=5000)

                hud_order = await page.evaluate("""
                () => {
                    const pill = document.getElementById('hud-main-pill');
                    const ids = Array.from(pill.querySelectorAll('[id]')).map((el) => el.id);
                    return {
                        editIdx: ids.indexOf('btn-edit-layout'),
                        kbdIdx: ids.indexOf('btn-soft-keyboard'),
                        muteIdx: ids.indexOf('btn-audio-mute'),
                        discIdx: ids.indexOf('btn-disconnect'),
                        settingsIdx: ids.indexOf('btn-session-options'),
                        telemetryInPill: ['stat-codec', 'stat-encode-ms', 'stat-drops', 'opt-resolution', 'opt-bitrate'].filter((id) => ids.includes(id)),
                        pillFits: pill.scrollWidth <= pill.clientWidth + 1 && pill.getBoundingClientRect().right <= window.innerWidth,
                        diagMuted: document.getElementById('stat-codec').classList.contains('diag')
                    };
                }
                """)
                assert hud_order["diagMuted"] is True, f"Secondary telemetry chips missing diag muted class: {hud_order}"
                assert hud_order["editIdx"] >= 0 and hud_order["settingsIdx"] >= 0 and hud_order["discIdx"] >= 0
                assert not hud_order["telemetryInPill"] and hud_order["pillFits"], (
                    f"Toolbar must fit without scrolling and keep telemetry in Settings: {hud_order}"
                )
                shot_dir = os.environ.get("DESKLINE_TEST_SCREENSHOT_DIR") or tempfile.gettempdir()
                await page.screenshot(path=os.path.join(shot_dir, "mobile_hud_clean_844.png"))

                # Open Keymapper and verify compact heights on 844x390 landscape
                await page.click("#btn-edit-layout")
                await page.wait_for_function(
                    "() => document.getElementById('customizer-toolbar').classList.contains('open') && document.getElementById('keymapper-banner').classList.contains('open')",
                    timeout=5000,
                )
                km_rects = await page.evaluate("""
                () => {
                    const tb = document.getElementById('customizer-toolbar').getBoundingClientRect();
                    const bn = document.getElementById('keymapper-banner').getBoundingClientRect();
                    return { tbH: tb.height, bnH: bn.height, tbTop: tb.top, bnBottom: bn.bottom };
                }
                """)
                assert km_rects["tbH"] <= 52, f"Keymapper toolbar too tall (>52px): {km_rects}"
                assert km_rects["bnH"] <= 36, f"Keymapper banner too tall (>36px): {km_rects}"
                assert km_rects["tbTop"] > km_rects["bnBottom"] + 180, f"Center viewport cramped by keymapper UI: {km_rects}"

                # Place separate RMB Swipe button (74%, 42%)
                await page.evaluate("""
                () => {
                    const ov = document.getElementById('game-overlay');
                    const r = ov.getBoundingClientRect();
                    ov.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 301, pointerType: 'touch',
                        clientX: r.left + r.width * 0.74, clientY: r.top + r.height * 0.42
                    }));
                }
                """)
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')", timeout=5000)
                await page.locator("#rebind-quick-grid .rebind-chip", has_text="RMB Swipe").first.click()
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")
                rmb_swipe_id = await page.evaluate("() => document.querySelector('#game-controls-layer .vbtn.selected')?.dataset?.ctrlId || ''")
                assert rmb_swipe_id, "RMB Swipe custom button not created"
                rmb_swipe_meta = await page.evaluate(
                    "(cid) => { const n = document.querySelector(`[data-ctrl-id=\"${cid}\"]`); return n ? { hasCls: n.classList.contains('rmb-swipe-pad'), sub: n.querySelector('.vbtn-key')?.textContent?.trim() } : null; }",
                    rmb_swipe_id,
                )
                assert rmb_swipe_meta and rmb_swipe_meta["hasCls"] and "RMB⇄" in rmb_swipe_meta["sub"], (
                    f"RMB Swipe button styling/sub-label wrong: {rmb_swipe_meta}"
                )

                # Place separate plain RMB button (85%, 42%)
                await page.evaluate("""
                () => {
                    const ov = document.getElementById('game-overlay');
                    const r = ov.getBoundingClientRect();
                    ov.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 302, pointerType: 'touch',
                        clientX: r.left + r.width * 0.85, clientY: r.top + r.height * 0.42
                    }));
                }
                """)
                await page.wait_for_function("() => document.getElementById('rebind-modal').classList.contains('open')", timeout=5000)
                await page.locator("#rebind-quick-grid .rebind-chip", has_text=re.compile(r"^RMB$")).first.click()
                await page.wait_for_function("() => !document.getElementById('rebind-modal').classList.contains('open')")
                rmb_plain_id = await page.evaluate("() => document.querySelector('#game-controls-layer .vbtn.selected')?.dataset?.ctrlId || ''")
                assert rmb_plain_id and rmb_plain_id != rmb_swipe_id, "Plain RMB custom button not created separately"

                await page.screenshot(path=os.path.join(shot_dir, "mobile_keymapper_compact_844.png"))

                # Exit Keymapper and verify plain RMB vs RMB Swipe packets + pointercancel/lostpointercapture safety
                await page.click("#btn-customizer-done")
                await page.wait_for_function("() => !document.getElementById('game-overlay').classList.contains('editing')")
                await page.evaluate("""
                ([rmbId, swipeId]) => {
                    const rmbEl = document.querySelector(`[data-ctrl-id="${rmbId}"]`);
                    const swipeEl = document.querySelector(`[data-ctrl-id="${swipeId}"]`);
                    if (!rmbEl || !swipeEl) throw new Error('Custom RMB / RMB Swipe elements missing');

                    window.__sentPackets = [];
                    const rr = rmbEl.getBoundingClientRect();
                    rmbEl.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 310, pointerType: 'touch', clientX: rr.left + rr.width/2, clientY: rr.top + rr.height/2 }));
                    rmbEl.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 310, pointerType: 'touch', clientX: rr.left + rr.width/2, clientY: rr.top + rr.height/2 }));
                    window.__plainRmbPkts = window.__sentPackets.slice();

                    window.__sentPackets = [];
                    const sr = swipeEl.getBoundingClientRect();
                    const cx = sr.left + sr.width / 2;
                    const cy = sr.top + sr.height / 2;
                    swipeEl.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 311, pointerType: 'touch', clientX: cx, clientY: cy }));
                    swipeEl.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 311, pointerType: 'touch', clientX: cx + 22, clientY: cy - 12 }));
                    swipeEl.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 311, pointerType: 'touch', clientX: cx + 22, clientY: cy - 12 }));
                    window.__swipeUpPkts = window.__sentPackets.slice();

                    window.__sentPackets = [];
                    swipeEl.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 312, pointerType: 'touch', clientX: cx, clientY: cy }));
                    swipeEl.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, cancelable: true, pointerId: 312, pointerType: 'touch' }));
                    window.__swipeCancelPkts = window.__sentPackets.slice();

                    window.__sentPackets = [];
                    swipeEl.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 313, pointerType: 'touch', clientX: cx, clientY: cy }));
                    swipeEl.dispatchEvent(new PointerEvent('lostpointercapture', { bubbles: false, cancelable: false, pointerId: 313, pointerType: 'touch' }));
                    window.__swipeLostPkts = window.__sentPackets.slice();
                }
                """, [rmb_plain_id, rmb_swipe_id])
                await page.wait_for_timeout(60)
                km_rmb_res = await page.evaluate("() => ({ plain: window.__plainRmbPkts, swipe: window.__swipeUpPkts, cancel: window.__swipeCancelPkts, lost: window.__swipeLostPkts })")
                assert any(p.get("type") == "mouse_down" and p.get("button") == "right" for p in km_rmb_res["plain"]), f"Plain RMB missing mouse_down(right): {km_rmb_res['plain']}"
                assert any(p.get("type") == "mouse_up" and p.get("button") == "right" for p in km_rmb_res["plain"]), f"Plain RMB missing mouse_up(right): {km_rmb_res['plain']}"
                assert not any(p.get("type") == "rmb_drag_start" for p in km_rmb_res["plain"]), f"Plain RMB must not emit rmb_drag_start: {km_rmb_res['plain']}"
                assert any(p.get("type") == "rmb_drag_start" for p in km_rmb_res["swipe"]), f"RMB Swipe missing rmb_drag_start: {km_rmb_res['swipe']}"
                assert any(p.get("type") == "rmb_drag_move" and p.get("dx", 0) > 0 and p.get("dy", 0) < 0 for p in km_rmb_res["swipe"]), f"RMB Swipe missing rmb_drag_move: {km_rmb_res['swipe']}"
                assert any(p.get("type") == "rmb_drag_end" for p in km_rmb_res["swipe"]), f"RMB Swipe missing rmb_drag_end: {km_rmb_res['swipe']}"
                assert any(p.get("type") == "rmb_drag_end" for p in km_rmb_res["cancel"]), f"RMB Swipe pointercancel leaked RMB: {km_rmb_res['cancel']}"
                assert any(p.get("type") == "rmb_drag_end" for p in km_rmb_res["lost"]), f"RMB Swipe lostpointercapture leaked RMB: {km_rmb_res['lost']}"

                # Open 1:1 Virtual Laptop Keyboard and verify separate RMB vs RMB Swipe buttons
                await open_session_settings(page)
                await page.click("#btn-sheet-laptop-kbd")
                await page.wait_for_function("() => document.getElementById('virtual-laptop-kbd').classList.contains('open')", timeout=5000)
                await page.wait_for_selector("#btn-lkbd-rmb", state="visible", timeout=5000)
                await page.wait_for_selector("#btn-lkbd-rmb-swipe", state="visible", timeout=5000)
                await page.evaluate("""
                () => {
                    const bRmb = document.getElementById('btn-lkbd-rmb');
                    const bSwipe = document.getElementById('btn-lkbd-rmb-swipe');

                    window.__sentPackets = [];
                    const rr = bRmb.getBoundingClientRect();
                    bRmb.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 320, pointerType: 'touch', clientX: rr.left + rr.width/2, clientY: rr.top + rr.height/2 }));
                    bRmb.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerId: 320, pointerType: 'touch', clientX: rr.left + rr.width/2, clientY: rr.top + rr.height/2 }));
                    window.__lkbdRmbPkts = window.__sentPackets.slice();

                    window.__sentPackets = [];
                    const sr = bSwipe.getBoundingClientRect();
                    const cx = sr.left + sr.width / 2;
                    const cy = sr.top + sr.height / 2;
                    bSwipe.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerId: 321, pointerType: 'touch', clientX: cx, clientY: cy }));
                    bSwipe.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, cancelable: true, pointerId: 321, pointerType: 'touch', clientX: cx + 18, clientY: cy - 10 }));
                    bSwipe.dispatchEvent(new PointerEvent('lostpointercapture', { bubbles: false, cancelable: false, pointerId: 321, pointerType: 'touch' }));
                    window.__lkbdSwipePkts = window.__sentPackets.slice();
                }
                """)
                await page.wait_for_timeout(60)
                lkbd_res = await page.evaluate("() => ({ rmb: window.__lkbdRmbPkts, swipe: window.__lkbdSwipePkts })")
                assert any(p.get("type") == "mouse_down" and p.get("button") == "right" for p in lkbd_res["rmb"]), f"Laptop kbd RMB missing mouse_down(right): {lkbd_res['rmb']}"
                assert any(p.get("type") == "mouse_up" and p.get("button") == "right" for p in lkbd_res["rmb"]), f"Laptop kbd RMB missing mouse_up(right): {lkbd_res['rmb']}"
                assert any(p.get("type") == "rmb_drag_start" for p in lkbd_res["swipe"]), f"Laptop kbd RMB Swipe missing rmb_drag_start: {lkbd_res['swipe']}"
                assert any(p.get("type") == "rmb_drag_move" and p.get("dx", 0) > 0 for p in lkbd_res["swipe"]), f"Laptop kbd RMB Swipe missing rmb_drag_move: {lkbd_res['swipe']}"
                assert any(p.get("type") == "rmb_drag_end" for p in lkbd_res["swipe"]), f"Laptop kbd RMB Swipe missing rmb_drag_end: {lkbd_res['swipe']}"
                await page.click("#btn-lkbd-close")

                # Verify 0px horizontal overflow & 0 console/page errors
                overflow_final = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                assert overflow_final <= 0, f"Mobile 844x390 horizontal overflow: {overflow_final}px"
                assert len(console_errors) == 0, f"Mobile console errors: {console_errors}"
                assert len(page_errors) == 0, f"Mobile page errors: {page_errors}"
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

        streamer_task.cancel()
        try:
            await streamer_task
        except asyncio.CancelledError:
            pass

        await runner.cleanup()
        media_sidecar.shutdown_global_sidecar()
        _restore_server_state(snap)
        open_desk.clear_failed_pin_attempts("127.0.0.1")

    return {"status": "PASS", "overflow_px": 0}


def main() -> int:
    test_unit_classifier_tracker_and_events()
    e2e = asyncio.run(run_mobile_builder_e2e())
    time.sleep(0.25)
    stray = _count_sidecar_procs()
    assert stray == 0, f"STRAY_PROCS={stray} opendesk-media processes remain!"
    print(f"\nALL MOBILE GAMING BUILDER TESTS PASSED: {json.dumps({'e2e': e2e, 'stray_procs': stray})}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
