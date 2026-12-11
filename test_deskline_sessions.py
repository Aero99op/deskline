#!/usr/bin/env python3
"""
Automated QA Suite for Deskline Rebranding & Active Sessions Management.
Covers:
1. Deskline branding across /api/status, /api/info, web/index.html, and native GUI window.
2. Strict local-host-only 403 guards on /api/sessions, /api/sessions/options, /api/sessions/disconnect
   plus sanitization of active_sessions list from remote /api/status calls.
3. Live Playwright Desktop E2E: session tracking, Host View-Only & Audio Mute enforcement,
   in-session #session-menu-sheet controls, and Host Disconnect termination without auto-reconnect.
4. Live Playwright Mobile Landscape (844x390) E2E: collapsed HUD mini options button opens
   #session-menu-sheet with 0px horizontal overflow and disconnects cleanly.
5. Offscreen PyQt5 DesklineMainWindow test: Active Sessions card populates, updates counts,
   renders View-Only / Mute / Disconnect actions, and clears cleanly.
"""

import asyncio
import json
import os
import sys
import time
import urllib.request

import aiohttp
from aiohttp import web
from playwright.async_api import async_playwright

import open_desk

TEST_PORT = 8121
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"


async def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.08):
    deadline = time.monotonic() + timeout
    last_val = None
    while time.monotonic() < deadline:
        last_val = await predicate()
        if last_val:
            return last_val
        await asyncio.sleep(interval)
    return last_val


def _test_native_gui_active_sessions_widget() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication, QPushButton, QLabel
    import native_gui

    app = QApplication.instance() or QApplication(sys.argv[:1])
    assert native_gui.OpenDeskMainWindow is native_gui.DesklineMainWindow
    win = native_gui.DesklineMainWindow()
    assert "Deskline" in win.windowTitle(), f"Unexpected title: {win.windowTitle()}"
    assert win.lbl_active_sessions_pill.text() == "0 Active"

    sample_session = {
        "session_id": "sess_qa_01",
        "peer_ip": "192.168.1.77",
        "device_label": "Android Mobile (Chrome)",
        "transport": "WebRTC P2P (LAN)",
        "mode": "gaming",
        "duration_sec": 15,
        "input_locked": False,
        "audio_muted": False,
    }
    win.update_status({"active_sessions": [sample_session]})
    app.processEvents()

    assert win.lbl_active_sessions_pill.text() == "1 Active", win.lbl_active_sessions_pill.text()
    assert not win.btn_disconnect_all.isHidden()

    buttons = [b.text() for b in win.active_sessions_host.findChildren(QPushButton)]
    labels = [l.text() for l in win.active_sessions_host.findChildren(QLabel)]
    assert "View-Only" in buttons, f"Missing View-Only button in {buttons}"
    assert "Mute" in buttons, f"Missing Mute button in {buttons}"
    assert "Disconnect" in buttons, f"Missing Disconnect button in {buttons}"
    assert any("Android Mobile (Chrome)" in txt for txt in labels), f"Missing device label in {labels}"

    win.update_status({
        "active_sessions": [{**sample_session, "input_locked": True, "audio_muted": True}]
    })
    app.processEvents()
    buttons2 = [b.text() for b in win.active_sessions_host.findChildren(QPushButton)]
    assert "View-Only: ON" in buttons2, f"Expected active View-Only state: {buttons2}"
    assert "Muted" in buttons2, f"Expected active Muted state: {buttons2}"

    win.update_status({"active_sessions": []})
    app.processEvents()
    assert win.lbl_active_sessions_pill.text() == "0 Active"
    assert win.btn_disconnect_all.isHidden()
    empty_labels = [l.text() for l in win.active_sessions_host.findChildren(QLabel)]
    assert any("No remote devices" in txt for txt in empty_labels), f"Expected empty state: {empty_labels}"

    win.close()
    print("[PASS] Offscreen PyQt5 DesklineMainWindow Active Sessions card verified.")


async def _run_backend_and_browser_tests() -> None:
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

    try:
        async with aiohttp.ClientSession() as http:
            # 1. Branding & Local Status
            async with http.get(f"{BASE_URL}/api/status") as r:
                assert r.status == 200
                st = await r.json()
                assert st.get("app_name") == "Deskline"
                assert st.get("is_local_host") is True
                assert isinstance(st.get("active_sessions"), list)
                assert st.get("active_sessions_count") == 0

            async with http.get(f"{BASE_URL}/api/info") as r:
                assert r.status == 200
                info = await r.json()
                assert info.get("app_name") == "Deskline"

            async with http.get(f"{BASE_URL}/") as r:
                assert r.status == 200
                html = await r.text()
                for token in (
                    "Deskline",
                    "card-active-sessions",
                    "session-menu-sheet",
                    "btn-session-options",
                    "btn-hud-mini-options",
                    "__DESKLINE_RENDER_STATE__",
                ):
                    assert token in html, f"Missing expected web UI token: {token}"

            # 2. Remote-IP Security Guard Checks (403 on admin endpoints, no session list leak)
            remote_hdrs = {"X-Forwarded-For": "203.0.113.88"}
            async with http.get(f"{BASE_URL}/api/status", headers=remote_hdrs) as r:
                assert r.status == 200
                rem_st = await r.json()
                assert rem_st.get("is_local_host") is False
                assert "active_sessions" not in rem_st, "Remote /api/status must NOT expose active_sessions list!"
                assert "active_sessions_count" in rem_st

            async with http.get(f"{BASE_URL}/api/sessions", headers=remote_hdrs) as r:
                assert r.status == 403, f"Expected 403 on remote GET /api/sessions, got {r.status}"

            async with http.post(f"{BASE_URL}/api/sessions/options", json={"session_id": "x", "input_locked": True}, headers=remote_hdrs) as r:
                assert r.status == 403, f"Expected 403 on remote POST /api/sessions/options, got {r.status}"

            async with http.post(f"{BASE_URL}/api/sessions/disconnect", json={"all": True}, headers=remote_hdrs) as r:
                assert r.status == 403, f"Expected 403 on remote POST /api/sessions/disconnect, got {r.status}"

            print("[PASS] Deskline branding + strict 403 remote guards on /api/sessions* verified.")

            # 3. Playwright Desktop & Mobile Active Sessions E2E
            async with async_playwright() as p:
                browser = await p.chromium.launch(channel="msedge", headless=True)
                try:
                    # 3a. Desktop 1280x800 session -> host View-Only/Mute -> session sheet -> host Disconnect
                    d_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
                    d_page = await d_ctx.new_page()
                    page_errors = []
                    d_page.on("pageerror", lambda err: page_errors.append(str(err)))

                    await d_page.goto(BASE_URL, wait_until="domcontentloaded")
                    await d_page.wait_for_function("() => document.title.includes('Deskline')")
                    await d_page.click("#btn-mobile-connect-self")

                    ok_conn = await _wait_until(
                        lambda: d_page.evaluate(
                            "() => Boolean(window.__DESKLINE_RENDER_STATE__ && window.__DESKLINE_RENDER_STATE__.active && window.__DESKLINE_RENDER_STATE__.sessionId)"
                        ),
                        timeout=12.0,
                    )
                    assert ok_conn, "Desktop viewer failed to connect & receive sessionId"

                    async with http.get(f"{BASE_URL}/api/sessions") as r:
                        assert r.status == 200
                        sdata = await r.json()
                        assert sdata["count"] == 1, f"Expected 1 active session, got {sdata}"
                        sid = sdata["sessions"][0]["session_id"]

                    # Toggle View-Only & Audio Mute from Host API
                    async with http.post(
                        f"{BASE_URL}/api/sessions/options",
                        json={"session_id": sid, "input_locked": True, "audio_muted": True},
                    ) as r:
                        assert r.status == 200
                        opt_res = await r.json()
                        assert opt_res["session"]["input_locked"] is True
                        assert opt_res["session"]["audio_muted"] is True

                    ok_policy = await _wait_until(
                        lambda: d_page.evaluate(
                            "() => Boolean(window.__DESKLINE_RENDER_STATE__.hostInputLocked && window.__DESKLINE_RENDER_STATE__.hostSessionMuted)"
                        ),
                        timeout=5.0,
                    )
                    assert ok_policy, "Desktop viewer did not apply host session_policy (View-Only + Mute)"

                    # Open in-session Active Session Options sheet and inspect badge
                    await d_page.click("#btn-session-options")
                    await d_page.wait_for_function("() => window.__DESKLINE_RENDER_STATE__.sessionMenuOpen === true")
                    badge_txt = await d_page.text_content("#session-sheet-policy-badge")
                    assert "Host locked View-Only" in (badge_txt or ""), f"Unexpected policy badge: {badge_txt}"
                    await d_page.click("#btn-close-session-sheet")

                    # Host Disconnect
                    async with http.post(
                        f"{BASE_URL}/api/sessions/disconnect",
                        json={"session_id": sid, "reason": "Disconnected by host QA"},
                    ) as r:
                        assert r.status == 200
                        disc_res = await r.json()
                        assert disc_res["disconnected"] == 1

                    ok_term = await _wait_until(
                        lambda: d_page.evaluate("() => window.__DESKLINE_RENDER_STATE__.active === false"),
                        timeout=6.0,
                    )
                    assert ok_term, "Viewer did not return to Home on host disconnect"

                    # Ensure viewer does NOT auto-reconnect
                    await asyncio.sleep(0.8)
                    still_off = await d_page.evaluate("() => window.__DESKLINE_RENDER_STATE__.active === false")
                    assert still_off, "Viewer unexpectedly auto-reconnected after host disconnect!"
                    async with http.get(f"{BASE_URL}/api/sessions") as r:
                        s_after = await r.json()
                        assert s_after["count"] == 0, f"Expected 0 sessions after disconnect, got {s_after}"
                    assert not page_errors, f"Desktop pageerrors: {page_errors}"
                    await d_ctx.close()
                    print("[PASS] Desktop Playwright Active Sessions + Host View-Only/Mute + Host Disconnect verified.")

                    # 3b. Mobile Landscape 844x390: collapsed HUD mini gear -> sheet (0px overflow) -> self disconnect
                    m_ctx = await browser.new_context(
                        viewport={"width": 844, "height": 390},
                        has_touch=True,
                        is_mobile=True,
                    )
                    m_page = await m_ctx.new_page()
                    m_errors = []
                    m_page.on("pageerror", lambda err: m_errors.append(str(err)))

                    await m_page.goto(BASE_URL, wait_until="domcontentloaded")
                    await m_page.click("#btn-mobile-connect-self")
                    ok_mob = await _wait_until(
                        lambda: m_page.evaluate(
                            "() => Boolean(window.__DESKLINE_RENDER_STATE__ && window.__DESKLINE_RENDER_STATE__.active && window.__DESKLINE_RENDER_STATE__.sessionId)"
                        ),
                        timeout=12.0,
                    )
                    assert ok_mob, "Mobile viewer failed to connect cleanly"

                    # Collapse HUD and open Options Sheet via mobile mini gear button (#btn-hud-mini-options)
                    await m_page.click("#btn-hud-collapse")
                    await m_page.wait_for_selector("#btn-hud-mini-options.visible", timeout=3000)
                    await m_page.click("#btn-hud-mini-options")
                    await m_page.wait_for_function("() => window.__DESKLINE_RENDER_STATE__.sessionMenuOpen === true")

                    overflow_check = await m_page.evaluate("""() => {
                        const docOverflow = document.documentElement.scrollWidth > window.innerWidth;
                        const box = document.querySelector('.session-sheet-box').getBoundingClientRect();
                        const discBtn = document.getElementById('btn-sheet-disconnect').getBoundingClientRect();
                        return {
                            docOverflow,
                            boxRight: box.right,
                            winW: window.innerWidth,
                            discWidth: discBtn.width,
                            discHeight: discBtn.height
                        };
                    }""")
                    assert not overflow_check["docOverflow"], f"Mobile horizontal overflow: {overflow_check}"
                    assert overflow_check["boxRight"] <= overflow_check["winW"] + 1, f"Sheet overflows width: {overflow_check}"
                    assert overflow_check["discWidth"] > 100 and overflow_check["discHeight"] >= 40, overflow_check

                    # Toggle local View-Only inside sheet, then disconnect via sheet CTA
                    await m_page.click("#btn-sheet-viewonly")
                    local_locked = await m_page.evaluate("() => window.__DESKLINE_RENDER_STATE__.viewerInputLocked === true")
                    assert local_locked, "Expected viewerInputLocked === true after clicking #btn-sheet-viewonly"

                    await m_page.click("#btn-sheet-disconnect")
                    ok_mob_disc = await _wait_until(
                        lambda: m_page.evaluate("() => window.__DESKLINE_RENDER_STATE__.active === false"),
                        timeout=5.0,
                    )
                    assert ok_mob_disc, "Mobile session did not disconnect from Options Sheet"
                    await asyncio.sleep(0.4)
                    async with http.get(f"{BASE_URL}/api/sessions") as r:
                        s_mob_after = await r.json()
                        assert s_mob_after["count"] == 0, f"Expected 0 sessions after mobile disconnect, got {s_mob_after}"
                    assert not m_errors, f"Mobile pageerrors: {m_errors}"
                    await m_ctx.close()
                    print("[PASS] Mobile Landscape (844x390) Session Options Sheet (0px overflow) + Disconnect verified.")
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
        await runner.cleanup()


def main() -> int:
    _test_native_gui_active_sessions_widget()
    asyncio.run(_run_backend_and_browser_tests())
    print("\nALL DESKLINE REBRAND & ACTIVE SESSIONS TESTS PASSED (0 ERRORS)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
