"""Phase 4 Proof Suite: Virtual Display (IDD), Safe Temporary OS Mode Switching, Crash Recovery, and Match-Screen Viewport E2E."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import psutil
from aiohttp import web
from playwright.async_api import async_playwright

import game_capture
import game_input
import media_sidecar
import open_desk
from ui_test_helpers import select_picture_setting
import virtual_display

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("TestPhase4")

TEST_PORT = 18094


def _count_stray_procs() -> int:
    count = 0
    for p in psutil.process_iter(["name"]):
        try:
            name = (p.info.get("name") or "").lower()
            if "opendesk-media" in name:
                count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return count


class MockDisplayAPI:
    """Deterministic in-memory mock for Win32DisplayAPI (zero OS monitor mutation)."""

    def __init__(self, cds_test_rc: int = 0, idd_installed: bool = False) -> None:
        self.cds_test_rc = int(cds_test_rc)
        self.idd_installed = bool(idd_installed)
        self.current_mode: Dict[str, Any] = {
            "device_name": r"\\.\DISPLAY1",
            "width": 1920,
            "height": 1080,
            "refresh_hz": 60,
            "bits_per_pel": 32,
        }
        self.test_calls: List[Tuple[str, int, int, int, int]] = []
        self.set_calls: List[Tuple[str, int, int, int, int]] = []

    def enum_displays(self) -> List[Dict[str, Any]]:
        return [
            {
                "device_name": r"\\.\DISPLAY1",
                "device_string": "Virtual Display (IDD)" if self.idd_installed else "Mock Primary Display",
                "is_primary": True,
                "is_idd": self.idd_installed,
                "active_width": int(self.current_mode["width"]),
                "active_height": int(self.current_mode["height"]),
                "active_hz": int(self.current_mode["refresh_hz"]),
                "max_width": 3840,
                "max_height": 2160,
                "max_hz": 144,
                "mode_count": 64,
            }
        ]

    def scan_idd_drivers(self) -> List[str]:
        return ["IddSampleDriver"] if self.idd_installed else []

    def get_current_mode(self, device_name: str) -> Optional[Dict[str, Any]]:
        return dict(self.current_mode)

    def test_display_mode(
        self,
        device_name: str,
        width: int,
        height: int,
        refresh_hz: int,
        bits_per_pel: int = 32,
    ) -> int:
        self.test_calls.append((device_name, int(width), int(height), int(refresh_hz), int(bits_per_pel)))
        return self.cds_test_rc

    def set_display_mode(
        self,
        device_name: str,
        width: int,
        height: int,
        refresh_hz: int,
        bits_per_pel: int = 32,
    ) -> int:
        self.set_calls.append((device_name, int(width), int(height), int(refresh_hz), int(bits_per_pel)))
        self.current_mode = {
            "device_name": device_name,
            "width": int(width),
            "height": int(height),
            "refresh_hz": int(refresh_hz),
            "bits_per_pel": int(bits_per_pel),
        }
        return virtual_display.DISP_CHANGE_SUCCESSFUL


def test_readonly_ctypes_enumeration() -> Dict[str, Any]:
    logger.info("--- [P4 CHECK 1] Read-Only Pure-Ctypes Display Enumeration & IDD Check ---")
    assert ctypes.sizeof(virtual_display.DISPLAY_DEVICEW) == 840
    assert ctypes.sizeof(virtual_display.DEVMODEW) == 220

    mgr = virtual_display.get_manager()
    st = mgr.get_status()
    assert isinstance(st, dict)
    assert isinstance(st.get("idd_installed"), bool), f"idd_installed must be bool: {st}"
    displays = st.get("displays") or []
    assert len(displays) >= 1, f"Expected >= 1 enumerated display, got: {st}"
    active = st.get("active_display") or {}
    assert int(active.get("active_width", 0)) > 0 and int(active.get("active_height", 0)) > 0, active
    logger.info(
        "✓ [P4 CHECK 1] Passed: displays=%d idd_installed=%s active=%s (%dx%d@%dHz, max=%dHz, modes=%d)",
        len(displays),
        st["idd_installed"],
        active.get("device_name"),
        int(active.get("active_width", 0)),
        int(active.get("active_height", 0)),
        int(active.get("active_hz", 0)),
        int(active.get("max_hz", 0)),
        int(active.get("mode_count", 0)),
    )
    return st


def test_virtual_display_manager_deterministic() -> None:
    logger.info("--- [P4 CHECK 2] Deterministic VirtualDisplayManager (CDS_TEST pass, restore, crash recovery, fallback) ---")
    with tempfile.TemporaryDirectory(prefix="od_vdd_test_") as tmp_dir:
        state_file = os.path.join(tmp_dir, "display_restore.json")

        # 2A. CDS_TEST=0 pre-flight pass -> temporary OS mode switches & clean restore
        api_ok = MockDisplayAPI(cds_test_rc=0, idd_installed=True)
        mgr = virtual_display.VirtualDisplayManager(api=api_ok, state_path=state_file)

        for preset, kw, expected in (
            ("1080p144", {}, (1920, 1080, 144)),
            ("4k120", {}, (3840, 2160, 120)),
            ("match_client", {"width": 2400, "height": 1080, "refresh_hz": 120}, (2400, 1080, 120)),
        ):
            res = mgr.apply_preset(preset, **kw)
            assert res["ok"] is True, res
            assert res["os_mode_switched"] is True, res
            assert res["applied_via"] == "os_display_mode", res
            assert (res["width"], res["height"], res["fps"]) == expected, res
            assert os.path.exists(state_file), "display_restore.json must persist while mode overridden"
            with open(state_file, "r", encoding="utf-8") as fh:
                persisted = json.load(fh)
            assert persisted["mode_overridden"] is True
            assert persisted["saved_original_mode"]["width"] == 1920
            assert persisted["saved_original_mode"]["height"] == 1080
            assert persisted["saved_original_mode"]["refresh_hz"] == 60
            assert res["status"]["mode_overridden"] is True

        assert len(api_ok.test_calls) == 3 and len(api_ok.set_calls) == 3

        # Restore via restore_on_disconnect() and confirm restore_original_mode() is idempotent
        rest = mgr.restore_on_disconnect()
        assert rest["ok"] is True and rest["restored"] is True and rest["os_mode_restored"] is True, rest
        assert rest["status"]["mode_overridden"] is False
        assert not os.path.exists(state_file), "State file must be deleted on restore"
        assert (api_ok.current_mode["width"], api_ok.current_mode["height"], api_ok.current_mode["refresh_hz"]) == (
            1920,
            1080,
            60,
        )
        rest_again = mgr.restore_original_mode()
        assert rest_again["ok"] is True and rest_again["os_mode_restored"] is False

        # 2B. Crash recovery test: stale display_restore.json on startup -> restores original mode & deletes file
        crash_state_file = os.path.join(tmp_dir, "crash_restore.json")
        api_crash = MockDisplayAPI(cds_test_rc=0, idd_installed=False)
        api_crash.current_mode = {
            "device_name": r"\\.\DISPLAY1",
            "width": 2400,
            "height": 1080,
            "refresh_hz": 120,
            "bits_per_pel": 32,
        }
        with open(crash_state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": 1,
                    "pid": 999999,
                    "mode_overridden": True,
                    "saved_original_mode": {
                        "device_name": r"\\.\DISPLAY1",
                        "width": 1920,
                        "height": 1080,
                        "refresh_hz": 60,
                        "bits_per_pel": 32,
                    },
                },
                fh,
            )
        crash_mgr = virtual_display.VirtualDisplayManager(api=api_crash, state_path=crash_state_file)
        assert crash_mgr.recover_from_crash_if_needed() is True
        assert (api_crash.current_mode["width"], api_crash.current_mode["height"], api_crash.current_mode["refresh_hz"]) == (
            1920,
            1080,
            60,
        )
        assert len(api_crash.set_calls) == 1
        assert not os.path.exists(crash_state_file)
        assert crash_mgr.recover_from_crash_if_needed() is False

        # 2C. Unsupported hardware fallback: CDS_TEST != 0 -> never calls set_display_mode
        fb_state_file = os.path.join(tmp_dir, "fb_restore.json")
        api_fail = MockDisplayAPI(cds_test_rc=-2, idd_installed=False)
        fb_mgr = virtual_display.VirtualDisplayManager(api=api_fail, state_path=fb_state_file)
        fb_res = fb_mgr.apply_preset("match_client", width=2400, height=1080, refresh_hz=120)
        assert fb_res["ok"] is True, fb_res
        assert fb_res["os_mode_switched"] is False, fb_res
        assert fb_res["applied_via"] == "stream_viewport_match", fb_res
        assert fb_res["stream_override"] == {"width": 2400, "height": 1080, "fps": 120}, fb_res
        assert len(api_fail.test_calls) == 1
        assert len(api_fail.set_calls) == 0, f"set_display_mode must NEVER be called when CDS_TEST != 0: {api_fail.set_calls}"
        assert not os.path.exists(fb_state_file)

    logger.info("✓ [P4 CHECK 2] Passed: OS mode switch + persist + restore, crash recovery, and CDS_TEST!=0 fallback.")


def test_game_capture_resolve_target_dimensions() -> None:
    logger.info("--- [P4 CHECK 3] game_capture.resolve_target_dimensions & Normalization ---")
    assert game_capture.normalize_resolution_name("match_client") == "match_client"
    assert game_capture.normalize_resolution_name("Match-Client") == "match_client"
    assert game_capture.normalize_resolution_name("match_screen") == "match_client"

    assert game_capture.resolve_target_dimensions(1920, 1080, "match_client", (2400, 1080)) == (2400, 1080)
    assert game_capture.resolve_target_dimensions(1920, 1080, "match_client", (2401, 1081)) == (2400, 1080)
    assert game_capture.resolve_target_dimensions(1920, 1080, "match_client", (100, 100)) == (320, 240)
    assert game_capture.resolve_target_dimensions(1920, 1080, "match_client", (5000, 3000)) == (3840, 2160)
    assert game_capture.resolve_target_dimensions(1920, 1080, "match_client", None) == (1920, 1080)
    assert game_capture.resolve_target_dimensions(1920, 1080, "1080p", (2400, 1080)) == (1920, 1080)
    logger.info("✓ [P4 CHECK 3] Passed: match_client (2400, 1080), odd rounding, and [320..3840]x[240..2160] clamping.")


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
    open_desk.SERVER_STATE["stream_resolution"] = "native"
    open_desk.SERVER_STATE["client_width"] = 0
    open_desk.SERVER_STATE["client_height"] = 0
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
            logger.info("--- [P4 CHECK 4] Live open_desk.py /api/display/* Endpoints & 403 Remote Guards ---")
            remote_headers = {"X-Forwarded-For": "203.0.113.55"}

            async with session.get(f"{base_url}/api/display/status") as resp:
                assert resp.status == 200, f"GET /api/display/status failed: {resp.status}"
                disp_st = await resp.json()
                assert disp_st.get("ok") is True and len(disp_st.get("displays", [])) >= 1, disp_st
                assert isinstance(disp_st.get("idd_installed"), bool)

            async with session.get(f"{base_url}/api/display/status", headers=remote_headers) as resp:
                assert resp.status == 403, f"Expected 403 for spoofed GET /api/display/status, got {resp.status}"

            async with session.options(f"{base_url}/api/display/mode") as resp:
                assert resp.status == 403, f"Expected 403 for OPTIONS /api/display/mode, got {resp.status}"

            mode_body = {"preset": "match_client", "width": 2400, "height": 1080, "refresh_hz": 60}
            async with session.post(f"{base_url}/api/display/mode", json=mode_body) as resp:
                assert resp.status == 200, f"POST /api/display/mode failed: {resp.status}"
                mode_res = await resp.json()
                assert mode_res.get("ok") is True, mode_res
                assert open_desk.SERVER_STATE["stream_resolution"] == "match_client", open_desk.SERVER_STATE
                assert open_desk.SERVER_STATE["client_width"] == 2400, open_desk.SERVER_STATE
                assert open_desk.SERVER_STATE["client_height"] == 1080, open_desk.SERVER_STATE

            async with session.post(f"{base_url}/api/display/mode", headers=remote_headers, json=mode_body) as resp:
                assert resp.status == 403, f"Expected 403 for spoofed POST /api/display/mode, got {resp.status}"

            async with session.post(f"{base_url}/api/display/restore") as resp:
                assert resp.status == 200, f"POST /api/display/restore failed: {resp.status}"
                rest_res = await resp.json()
                assert rest_res.get("ok") is True and rest_res.get("restored") is True, rest_res
                assert open_desk.SERVER_STATE["stream_resolution"] == "native"
                assert open_desk.SERVER_STATE["client_width"] == 0
                assert open_desk.SERVER_STATE["client_height"] == 0

            async with session.post(f"{base_url}/api/display/restore", headers=remote_headers) as resp:
                assert resp.status == 403, f"Expected 403 for spoofed POST /api/display/restore, got {resp.status}"

            async with session.get(f"{base_url}/api/info") as resp:
                assert resp.status == 200
                inv_tok = (await resp.json())["invite_token"]

            logger.info("✓ [P4 CHECK 4] Passed: /api/display/status, /mode, /restore local 200 + remote 403 + SERVER_STATE sync.")

            logger.info("--- [P4 CHECK 5] Playwright Edge E2E (Mobile 844x390 & Desktop 1280x800) Match Screen ---")
            packet_hook_script = """
            (() => {
                window.__SENT_STREAM_CONFIGS__ = [];
                const record = (raw) => {
                    if (typeof raw !== 'string') return;
                    try {
                        const obj = JSON.parse(raw);
                        if (obj && obj.type === 'set_stream_config') {
                            window.__SENT_STREAM_CONFIGS__.push(obj);
                        }
                    } catch (_) {}
                };
                const origWsSend = WebSocket.prototype.send;
                WebSocket.prototype.send = function(data) {
                    record(data);
                    return origWsSend.apply(this, arguments);
                };
                if (typeof RTCDataChannel !== 'undefined' && RTCDataChannel.prototype.send) {
                    const origDcSend = RTCDataChannel.prototype.send;
                    RTCDataChannel.prototype.send = function(data) {
                        record(data);
                        return origDcSend.apply(this, arguments);
                    };
                }
            })();
            """

            async with async_playwright() as p:
                browser = await p.chromium.launch(channel="msedge", headless=True)
                try:
                    scenarios = [
                        ("MobileLandscape", {"width": 844, "height": 390}, {"has_touch": True, "is_mobile": True}),
                        ("Desktop", {"width": 1280, "height": 800}, {}),
                    ]
                    for label, viewport, extra_ctx in scenarios:
                        ctx = await browser.new_context(viewport=viewport, **extra_ctx)
                        page = await ctx.new_page()
                        c_errs: List[str] = []
                        p_errs: List[str] = []
                        page.on("console", lambda m, out=c_errs: out.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e, out=p_errs: out.append(str(e)))
                        await page.add_init_script(packet_hook_script)

                        await page.goto(f"{base_url}/?invite={inv_tok}", wait_until="domcontentloaded")
                        await page.wait_for_selector("#view-session.active", timeout=10000)

                        # Wait for auth & live renderer activation before interacting with HUD resolution selector
                        deadline = time.monotonic() + 12.0
                        while time.monotonic() < deadline:
                            rs = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__ || {}")
                            if int(rs.get("framesRendered", 0)) >= 2:
                                break
                            await page.wait_for_timeout(120)
                        rs_ready = await page.evaluate("() => window.__OPENDESK_RENDER_STATE__ || {}")
                        assert int(rs_ready.get("framesRendered", 0)) >= 1, f"{label}: session failed to render: {rs_ready}"

                        await page.evaluate("() => { window.__SENT_STREAM_CONFIGS__.length = 0; }")
                        await select_picture_setting(page, "#opt-resolution", "match_client")
                        await page.wait_for_timeout(300)

                        sent = await page.evaluate("() => window.__SENT_STREAM_CONFIGS__")
                        match_pkts = [pkt for pkt in sent if pkt.get("resolution") == "match_client"]
                        assert match_pkts, f"{label}: expected set_stream_config with resolution='match_client', got {sent}"
                        pkt = match_pkts[-1]
                        cw = pkt.get("client_width")
                        ch = pkt.get("client_height")
                        assert isinstance(cw, int) and cw >= 640 and cw % 2 == 0, f"{label}: invalid client_width={cw}"
                        assert isinstance(ch, int) and ch >= 360 and ch % 2 == 0, f"{label}: invalid client_height={ch}"
                        assert open_desk.SERVER_STATE["stream_resolution"] == "match_client", open_desk.SERVER_STATE
                        assert open_desk.SERVER_STATE["client_width"] == cw, open_desk.SERVER_STATE
                        assert open_desk.SERVER_STATE["client_height"] == ch, open_desk.SERVER_STATE

                        overflow = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                        assert overflow <= 0, f"{label} ({viewport['width']}x{viewport['height']}) horizontal overflow: {overflow}px"

                        # Restore 'native' afterward
                        await select_picture_setting(page, "#opt-resolution", "native")
                        await page.wait_for_timeout(250)
                        sent_after = await page.evaluate("() => window.__SENT_STREAM_CONFIGS__")
                        assert sent_after and sent_after[-1].get("resolution") == "native", f"{label}: failed to restore native: {sent_after}"
                        assert open_desk.SERVER_STATE["stream_resolution"] == "native", open_desk.SERVER_STATE
                        assert not c_errs and not p_errs, f"{label} console/page errors: {c_errs} / {p_errs}"
                        logger.info(
                            "✓ [P4 CHECK 5 - %s] Passed: viewport=%dx%d -> match_client (%dx%d), overflow=%dpx, restored=native, 0 errors.",
                            label,
                            viewport["width"],
                            viewport["height"],
                            cw,
                            ch,
                            overflow,
                        )
                        await ctx.close()
                finally:
                    await browser.close()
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
    test_readonly_ctypes_enumeration()
    test_virtual_display_manager_deterministic()
    test_game_capture_resolve_target_dimensions()
    asyncio.run(run_server_and_playwright_checks())
    time.sleep(0.25)
    stray = _count_stray_procs()
    assert stray == 0, f"Stray opendesk-media processes remain: {stray}"
    print("\nALL PHASE 4 VIRTUAL DISPLAY PROOF CHECKS PASSED (EXIT 0, 0 STRAY PROCS)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
