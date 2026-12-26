#!/usr/bin/env python3
"""
Dual-Side AnyDesk-Style Connected UI Verification Suite.
Verifies BOTH Host & Connector Connected UI pages across:
1. Unit check: open_desk._build_auth_ok_payload includes host_id, host_name, host_os.
2. Offscreen PyQt5 DesklineMainWindow:
   - Incoming viewer auto-switches Host to PAGE_HOST_CONNECTED, shows emerald host_tab_wrap,
     populates peer banner, status tiles, View-Only / Mute / Disconnect buttons,
     supports <- Home Portal dismiss + top tab re-entry, and auto-returns on disconnect.
   - Outgoing connector sig_session_connected updates PAGE_SESSION Connected badge & timer.
3. Live Playwright Dual-Side E2E:
   - Host Portal (1280x800 desktop) + Mobile Connector (844x390 landscape via ?invite=).
   - Both sides automatically enter their Connected UI views, show peer info & live timers,
     render 0px overflow & 0 errors, save PNG screenshots for visual QA, test Host <- Home Portal
     toggle + Host Disconnect, and verify clean termination on both sides.
"""

import asyncio
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from playwright.async_api import async_playwright

import media_sidecar
import open_desk
import wasapi_audio

TEST_PORT = 8123
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"


async def _wait_until(predicate, timeout: float = 12.0, interval: float = 0.08):
    deadline = time.monotonic() + timeout
    last_val = None
    while time.monotonic() < deadline:
        last_val = await predicate()
        if last_val:
            return last_val
        await asyncio.sleep(interval)
    return last_val


def _test_auth_payload_helper() -> None:
    open_desk.SERVER_STATE["numeric_id"] = open_desk.get_or_create_numeric_id()
    payload = open_desk._build_auth_ok_payload("sess_unit_01")
    assert payload.get("type") == "auth_ok", payload
    assert payload.get("session_id") == "sess_unit_01", payload
    assert payload.get("host_id"), f"Missing host_id in {payload}"
    assert payload.get("host_name"), f"Missing host_name in {payload}"
    assert payload.get("host_os"), f"Missing host_os in {payload}"
    print("[PASS] _build_auth_ok_payload includes host_id, host_name, host_os.")


def _test_native_gui_connected_pages() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication, QPushButton
    import native_gui

    app = QApplication.instance() or QApplication(sys.argv[:1])
    win = native_gui.DesklineMainWindow()
    win.resize(1120, 740)
    app.processEvents()

    # Initial clean state: no host connected page or emerald host tab
    assert win.stack.currentIndex() != win.PAGE_HOST_CONNECTED
    assert win.host_tab_wrap.isHidden()

    sample_session = {
        "session_id": "sess_dual_gui_01",
        "peer_ip": "192.168.1.91",
        "device_label": "Android Mobile (Chrome)",
        "transport": "WebRTC P2P (LAN)",
        "mode": "gaming",
        "duration_sec": 12,
        "input_locked": False,
        "audio_muted": False,
    }
    win.update_status({
        "numeric_id": "521592077441",
        "formatted_id": "521 592 077 441",
        "current_fps": 144,
        "capture_backend": "dxgi",
        "video_codec": "H264",
        "audio_muted": False,
        "stream_mode": "gaming",
        "stream_resolution": "1080p",
        "stream_target_fps": 144,
        "output_resolution": "1920x1080",
        "active_sessions": [sample_session],
    })
    app.processEvents()

    # Auto-switched to PAGE_HOST_CONNECTED with emerald tab + peer details + controls
    assert win.stack.currentIndex() == win.PAGE_HOST_CONNECTED, f"Expected PAGE_HOST_CONNECTED, got {win.stack.currentIndex()}"
    assert not win.host_tab_wrap.isHidden(), "Expected host_tab_wrap visible while viewer connected"
    assert "Connected" in win.tab_host_session.text(), win.tab_host_session.text()
    assert "Android Mobile (Chrome)" in win.lbl_host_conn_peer.text(), win.lbl_host_conn_peer.text()
    assert "192.168.1.91" in win.lbl_host_conn_meta.text(), win.lbl_host_conn_meta.text()
    stream_txt = win.lbl_host_conn_stream.text()
    assert ("1920x1080" in stream_txt or "1080p" in stream_txt.lower()), stream_txt
    assert "144 FPS" in stream_txt, stream_txt
    assert "DXGI" in win.lbl_host_conn_engine.text(), win.lbl_host_conn_engine.text()

    host_btns = [b.text() for b in win.host_connected_sessions_host.findChildren(QPushButton)]
    for expected in ("View-Only", "Mute", "Disconnect"):
        assert expected in host_btns, f"Missing {expected} on PAGE_HOST_CONNECTED: {host_btns}"

    # <- Home Portal dismisses back to Home while keeping emerald tab accessible
    win.btn_host_back_home.click()
    app.processEvents()
    assert win.stack.currentIndex() == win.PAGE_CONNECT
    assert not win.host_tab_wrap.isHidden()

    # Clicking emerald tab returns to Host Connected Dashboard
    win.tab_host_session.click()
    app.processEvents()
    assert win.stack.currentIndex() == win.PAGE_HOST_CONNECTED

    # When session ends, auto-returns cleanly to PAGE_CONNECT and hides host tab
    win.update_status({"active_sessions": []})
    app.processEvents()
    assert win.stack.currentIndex() == win.PAGE_CONNECT
    assert win.host_tab_wrap.isHidden()

    # Connector side: sig_session_connected shows emerald badge & host info + duration ticks
    win.on_session_started("987 654 321 012")
    app.processEvents()
    assert win.stack.currentIndex() == win.PAGE_SESSION
    win.on_session_connected({
        "target": "987654321012",
        "host_id": "987654321012",
        "host_name": "Studio-Workstation",
        "host_os": "Windows 11",
    })
    app.processEvents()
    assert "Connected" in win.lbl_session_connected_badge.text()
    assert "Studio-Workstation" in win.lbl_session_connected_badge.text(), win.lbl_session_connected_badge.text()

    win._outgoing_session_started_mono = time.monotonic() - 65.0
    win._tick_active_session_durations()
    app.processEvents()
    assert re.match(r"^01:0[456]$", win.lbl_session_duration.text()), win.lbl_session_duration.text()

    win.on_session_ended("Disconnected")
    win.close()
    print("[PASS] Offscreen PyQt5 Host Connected Dashboard & Connector Connected UI verified.")


async def _run_dual_side_e2e() -> None:
    open_desk.SERVER_STATE["numeric_id"] = open_desk.get_or_create_numeric_id()
    open_desk.SERVER_STATE["pin"] = ""
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["port"] = TEST_PORT
    open_desk.SERVER_STATE["lan_ip"] = "127.0.0.1"
    open_desk.SERVER_STATE["lan_ips"] = ["127.0.0.1"]
    open_desk.SERVER_STATE["active_sessions"] = []

    app = open_desk.create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", TEST_PORT)
    await site.start()

    stream_task = asyncio.create_task(open_desk.screen_streaming_worker())
    telemetry_task = asyncio.create_task(open_desk.run_gaming_telemetry_worker())

    screenshot_dir = Path(os.environ.get("DESKLINE_TEST_SCREENSHOT_DIR") or tempfile.gettempdir())
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    host_shot = screenshot_dir / "host_connected_1280.png"
    conn_shot = screenshot_dir / "connector_connected_844.png"

    try:
        async with aiohttp.ClientSession() as http:
            # Generate a reusable invite token so Mobile Connector auto-connects via ?invite=
            async with http.post(f"{BASE_URL}/api/invite/regenerate", json={"single_use": False}) as r:
                assert r.status == 200
                inv_data = await r.json()
                invite_token = inv_data.get("invite_token")
                assert invite_token, f"Failed to obtain invite_token: {inv_data}"

            async with async_playwright() as p:
                browser = await p.chromium.launch(channel="msedge", headless=True)
                try:
                    # 1. Host Portal Browser (Desktop 1280x800, local IP, no invite token)
                    host_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
                    host_page = await host_ctx.new_page()
                    host_page_errors = []
                    host_console_errors = []
                    host_page.on("pageerror", lambda err: host_page_errors.append(str(err)))
                    host_page.on("console", lambda msg: host_console_errors.append(msg.text) if msg.type == "error" else None)

                    await host_page.goto(BASE_URL, wait_until="domcontentloaded")
                    await host_page.wait_for_function(
                        "() => window.__DESKLINE_RENDER_STATE__ && document.getElementById('card-active-sessions').style.display === 'block'",
                        timeout=10000,
                    )
                    # Wait briefly so hostCtrlWs establishes
                    await asyncio.sleep(0.35)
                    init_host_state = await host_page.evaluate("() => window.__DESKLINE_RENDER_STATE__.hostConnectedViewOpen")
                    assert init_host_state is False, "Host must start on Home Portal before any viewer connects"

                    # 2. Mobile Connector Browser (Landscape 844x390, auto-connect via ?invite=)
                    conn_ctx = await browser.new_context(
                        viewport={"width": 844, "height": 390},
                        has_touch=True,
                        is_mobile=True,
                    )
                    conn_page = await conn_ctx.new_page()
                    conn_page_errors = []
                    conn_console_errors = []
                    conn_page.on("pageerror", lambda err: conn_page_errors.append(str(err)))
                    conn_page.on("console", lambda msg: conn_console_errors.append(msg.text) if msg.type == "error" else None)

                    await conn_page.goto(f"{BASE_URL}/?invite={invite_token}", wait_until="domcontentloaded")

                    ok_conn = await _wait_until(
                        lambda: conn_page.evaluate(
                            "() => Boolean(window.__DESKLINE_RENDER_STATE__ && window.__DESKLINE_RENDER_STATE__.active && window.__DESKLINE_RENDER_STATE__.sessionId)"
                        ),
                        timeout=14.0,
                    )
                    assert ok_conn, "Mobile Connector failed to auto-connect into #view-session.active"

                    # Wait for BOTH Host Connected Dashboard to open automatically AND Connector timer to show
                    ok_host_open = await _wait_until(
                        lambda: host_page.evaluate(
                            "() => Boolean(window.__DESKLINE_RENDER_STATE__ && window.__DESKLINE_RENDER_STATE__.hostConnectedViewOpen === true && window.__DESKLINE_RENDER_STATE__.activeSessionsCount >= 1)"
                        ),
                        timeout=6.0,
                    )
                    assert ok_host_open, "Host Portal did NOT automatically switch to #view-host-connected when peer connected!"

                    # Allow 1.1s so both timers tick visibly (>= 00:01) and frame/HUD settle cleanly
                    await asyncio.sleep(1.15)

                    # Verify Host Connected Dashboard details & 0px overflow
                    host_metrics = await host_page.evaluate("""() => {
                        const sec = document.getElementById('view-host-connected');
                        const pill = document.getElementById('btn-header-host-connected');
                        const timer = document.getElementById('host-conn-timer');
                        const peerTitle = document.getElementById('host-conn-peer-title');
                        const peerMeta = document.getElementById('host-conn-peer-meta');
                        const rows = document.querySelectorAll('#host-conn-sessions-list .active-session-row');
                        return {
                            viewActive: sec.classList.contains('active'),
                            pillVisible: getComputedStyle(pill).display !== 'none',
                            pillActive: pill.classList.contains('active'),
                            timerText: (timer.textContent || '').trim(),
                            peerTitle: (peerTitle.textContent || '').trim(),
                            peerMeta: (peerMeta.textContent || '').trim(),
                            rowsCount: rows.length,
                            overflow: document.documentElement.scrollWidth > window.innerWidth,
                            scrollW: document.documentElement.scrollWidth,
                            winW: window.innerWidth,
                        };
                    }""")
                    assert host_metrics["viewActive"], host_metrics
                    assert host_metrics["pillVisible"] and host_metrics["pillActive"], host_metrics
                    assert re.match(r"^\d{2}:\d{2}$", host_metrics["timerText"]), host_metrics
                    assert len(host_metrics["peerTitle"]) > 0, host_metrics
                    assert host_metrics["rowsCount"] >= 1, host_metrics
                    assert not host_metrics["overflow"], f"Host desktop horizontal overflow: {host_metrics}"

                    # Verify Mobile Connector Connected UI & 0px overflow
                    conn_metrics = await conn_page.evaluate("""() => {
                        const view = document.getElementById('view-session');
                        const lbl = document.getElementById('session-target-label');
                        const timer = document.getElementById('hud-session-timer');
                        return {
                            viewActive: view.classList.contains('active'),
                            hostConnectedViewOpen: Boolean(window.__DESKLINE_RENDER_STATE__.hostConnectedViewOpen),
                            targetLabel: (lbl.textContent || '').trim(),
                            timerText: (timer.textContent || '').trim(),
                            overflow: document.documentElement.scrollWidth > window.innerWidth,
                            scrollW: document.documentElement.scrollWidth,
                            winW: window.innerWidth,
                        };
                    }""")
                    assert conn_metrics["viewActive"], conn_metrics
                    assert conn_metrics["hostConnectedViewOpen"] is False, conn_metrics
                    assert conn_metrics["targetLabel"] not in ("", "Remote PC", "Remote computer", "self"), conn_metrics
                    assert re.match(r"^\d{2}:\d{2}$", conn_metrics["timerText"]), conn_metrics
                    assert not conn_metrics["overflow"], f"Connector mobile horizontal overflow: {conn_metrics}"

                    # Save visual QA screenshots of BOTH connected screens
                    await host_page.screenshot(path=str(host_shot))
                    await conn_page.screenshot(path=str(conn_shot))
                    print(f"[PASS] Saved dual Connected UI screenshots: {host_shot} | {conn_shot}")

                    # Test Host <- Home Portal <-> emerald top pill navigation
                    await host_page.click("#btn-host-back-home")
                    await host_page.wait_for_function("() => window.__DESKLINE_RENDER_STATE__.hostConnectedViewOpen === false")
                    home_pill_still_shown = await host_page.evaluate(
                        "() => getComputedStyle(document.getElementById('btn-header-host-connected')).display !== 'none'"
                    )
                    assert home_pill_still_shown, "Expected emerald header pill to remain visible on Home Portal while connected"

                    await host_page.click("#btn-header-host-connected")
                    await host_page.wait_for_function("() => window.__DESKLINE_RENDER_STATE__.hostConnectedViewOpen === true")

                    # Click Disconnect All on Host Connected Dashboard -> both sides terminate cleanly
                    await host_page.click("#btn-host-disconnect-all")

                    ok_host_closed = await _wait_until(
                        lambda: host_page.evaluate(
                            "() => window.__DESKLINE_RENDER_STATE__.hostConnectedViewOpen === false && window.__DESKLINE_RENDER_STATE__.activeSessionsCount === 0"
                        ),
                        timeout=6.0,
                    )
                    assert ok_host_closed, "Host did not return automatically to Home Portal after Disconnect All"

                    ok_conn_closed = await _wait_until(
                        lambda: conn_page.evaluate("() => window.__DESKLINE_RENDER_STATE__.active === false"),
                        timeout=6.0,
                    )
                    assert ok_conn_closed, "Connector did not return to Home Portal when Host disconnected"

                    # Ignore expected aborted network console errors only if non-fatal? Check zero console/page errors!
                    # Filter benign WebSocket close logs if any Chromium internal noise? No, only actual errors:
                    assert not host_page_errors, f"Host pageerrors: {host_page_errors}"
                    assert not conn_page_errors, f"Connector pageerrors: {conn_page_errors}"
                    assert not host_console_errors, f"Host console.errors: {host_console_errors}"
                    assert not conn_console_errors, f"Connector console.errors: {conn_console_errors}"

                    await conn_ctx.close()
                    await host_ctx.close()
                    print(f"[PASS] Dual-Side Connected UI Playwright E2E verified ({host_metrics['peerTitle']} | Timer host={host_metrics['timerText']} conn={conn_metrics['timerText']}).")
                finally:
                    for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
                        try:
                            await asyncio.wait_for(pc.close(), timeout=2.0)
                        except Exception:
                            pass
                    open_desk.WEBRTC_PEER_CONNECTIONS.clear()
                    await asyncio.wait_for(browser.close(), timeout=10.0)
    finally:
        telemetry_task.cancel()
        stream_task.cancel()
        for t in (telemetry_task, stream_task):
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        media_sidecar.shutdown_global_sidecar()
        wasapi_audio.shutdown_global_audio()
        await runner.cleanup()


def main() -> int:
    _test_auth_payload_helper()
    _test_native_gui_connected_pages()
    asyncio.run(_run_dual_side_e2e())
    print("\nALL DUAL-SIDE CONNECTED UI TESTS PASSED (0 ERRORS)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
