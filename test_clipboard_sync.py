#!/usr/bin/env python3
"""
Automated Verification Suite for Deskline Two-Way Clipboard Sync (Remote -> Local & Local -> Remote).

Covers:
1. [UNIT 1] Win32 Unicode clipboard helpers (_set_host_clipboard_text / _get_host_clipboard_text / seq / 256KB cap).
2. [UNIT 2] Offscreen PyQt5 DesklineMainWindow two-way clipboard (on_remote_clipboard + auto_clipboard_sync toggle).
3. [INT] Live WebSocket protocol: auth-gated clipboard_get, automatic background clipboard monitor push
   (run_clipboard_monitor_worker), anti-echo loop guard, and View-Only input_locked write protection.
4. [E2E Playwright] Desktop 1280x800 live Edge session: modal auto-pull, live remote push to browser
   clipboard, Copy-to-Device button, and Send-to-Host round-trip with 0 console/page errors & STRAY_PROCS=0.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import aiohttp
from aiohttp import web
import psutil
from playwright.async_api import async_playwright

import open_desk


def _count_stray_procs() -> int:
    count = 0
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name in ("opendesk-media.exe", "cloudflared-windows-amd64.exe", "deskline.exe"):
                count += 1
        except Exception:
            pass
    return count


async def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.08):
    deadline = time.monotonic() + timeout
    val = None
    while time.monotonic() < deadline:
        val = await predicate()
        if val:
            return val
        await asyncio.sleep(interval)
    return val


def test_win32_clipboard_helpers() -> None:
    print("--- [UNIT 1] Win32 Unicode Clipboard Helpers, Cap & Loop Prevention ---")
    sample = "Deskline Two-Way Clipboard 🚀 हिंदी 123"
    assert open_desk._set_host_clipboard_text(sample), "_set_host_clipboard_text failed"
    read_back = open_desk._get_host_clipboard_text()
    assert read_back == sample, f"Unicode round-trip mismatch: {read_back!r}"

    with open_desk._CLIPBOARD_LOCK:
        snap_text = open_desk._LAST_HOST_CLIPBOARD_TEXT
        snap_seq = open_desk._LAST_HOST_CLIPBOARD_SEQ
    assert snap_text == sample, f"Loop-prevention text mismatch: {snap_text!r}"
    if sys.platform == "win32":
        assert snap_seq > 0 and snap_seq == open_desk._get_windows_clipboard_seq(), (
            f"Clipboard seq mismatch: snap={snap_seq} live={open_desk._get_windows_clipboard_seq()}"
        )

    oversized = "A" * (open_desk.MAX_CLIPBOARD_CHARS + 500)
    assert open_desk._set_host_clipboard_text(oversized)
    capped_read = open_desk._get_host_clipboard_text()
    assert len(capped_read) == open_desk.MAX_CLIPBOARD_CHARS, (
        f"Expected cap {open_desk.MAX_CLIPBOARD_CHARS}, got {len(capped_read)}"
    )
    print("[PASS] [UNIT 1] Unicode round-trip, seq sync, and 256KB cap verified.")


def test_pyqt5_two_way_clipboard() -> None:
    print("--- [UNIT 2] PyQt5 DesklineMainWindow Two-Way Clipboard ---")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    import native_gui

    app = QApplication.instance() or QApplication(sys.argv[:1])
    win = native_gui.DesklineMainWindow()
    try:
        assert win.auto_clipboard_sync is True
        win.on_remote_clipboard("Copied From Connected PC ✨", False)
        app.processEvents()
        assert QApplication.clipboard().text() == "Copied From Connected PC ✨", QApplication.clipboard().text()

        win._toggle_auto_clipboard(False)
        assert win.auto_clipboard_sync is False
        win.on_remote_clipboard("Background Update Ignored", False)
        app.processEvents()
        assert QApplication.clipboard().text() == "Copied From Connected PC ✨"

        win.on_remote_clipboard("Explicit Pull Override", True)
        app.processEvents()
        assert QApplication.clipboard().text() == "Explicit Pull Override"
        print("[PASS] [UNIT 2] PyQt5 remote-to-local clipboard & Auto-Sync toggle verified.")
    finally:
        win.close()


async def test_ws_protocol_and_monitor() -> None:
    print("--- [INT] WS Two-Way Clipboard, Background Monitor, Loop Guard & View-Only ---")
    open_desk.SERVER_STATE["numeric_id"] = open_desk.get_or_create_numeric_id()
    open_desk.SERVER_STATE["pin"] = "4321"
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["active_sessions"] = []

    app = open_desk.create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    open_desk.SERVER_STATE["port"] = port
    base_url = f"http://127.0.0.1:{port}"
    ws_url = f"ws://127.0.0.1:{port}/ws"

    clip_task = asyncio.create_task(open_desk.run_clipboard_monitor_worker())
    await asyncio.sleep(0.15)
    try:
        async with aiohttp.ClientSession() as http:
            # 1) Unauthenticated client must NOT receive clipboard_get response
            async with http.ws_connect(ws_url) as unauth_ws:
                await unauth_ws.send_str(json.dumps({"type": "clipboard_get"}))
                got_unauth = False
                try:
                    msg = await unauth_ws.receive(timeout=0.45)
                    if msg.type == aiohttp.WSMsgType.TEXT and "clipboard_update" in msg.data:
                        got_unauth = True
                except asyncio.TimeoutError:
                    pass
                assert not got_unauth, "Unauthenticated WS client received remote clipboard data!"

            # 2) Authenticated WS client receives unsolicited background clipboard pushes + explicit pulls
            async with http.ws_connect(ws_url) as ws:
                await ws.send_str(json.dumps({"type": "auth", "pin": "4321", "device_label": "ClipboardTestClient"}))
                auth_ok = False
                while True:
                    msg = await ws.receive(timeout=5.0)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        if data.get("type") == "auth_ok":
                            auth_ok = True
                            sid = data.get("session_id")
                            break
                        if data.get("type") == "auth_fail":
                            raise AssertionError(f"Auth failed unexpectedly: {data}")
                assert auth_ok and sid

                # Simulate local user pressing Ctrl+C on the host OS directly
                host_copied = "Secret Code 9942 — कॉपी टेस्ट 🔐"
                assert open_desk._set_windows_clipboard_text(host_copied) if sys.platform == "win32" else open_desk._set_host_clipboard_text(host_copied)

                pushed = None
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    try:
                        m = await ws.receive(timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    if m.type == aiohttp.WSMsgType.TEXT:
                        ev = json.loads(m.data)
                        if ev.get("type") == "clipboard_update" and not ev.get("requested"):
                            pushed = ev
                            break
                assert pushed and pushed.get("text") == host_copied, f"Expected auto-pushed clipboard update, got: {pushed}"

                # Explicit pull request
                await ws.send_str(json.dumps({"type": "clipboard_get"}))
                pulled = None
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    m = await ws.receive(timeout=0.5)
                    if m.type == aiohttp.WSMsgType.TEXT:
                        ev = json.loads(m.data)
                        if ev.get("type") == "clipboard_update" and ev.get("requested") is True:
                            pulled = ev
                            break
                assert pulled and pulled.get("text") == host_copied, f"Expected requested=True clipboard reply, got: {pulled}"

                # Push from viewer -> host clipboard; verify zero echo loop back
                viewer_text = "Viewer Pushed Text Zero-Echo"
                await ws.send_str(json.dumps({"type": "clipboard_sync", "text": viewer_text}))
                ok_written = await _wait_until(
                    lambda: asyncio.sleep(0.05, result=(open_desk._get_host_clipboard_text() == viewer_text)),
                    timeout=3.0,
                )
                assert ok_written, f"clipboard_sync did not write host clipboard: {open_desk._get_host_clipboard_text()!r}"

                echoed = False
                echo_end = time.monotonic() + 0.85
                while time.monotonic() < echo_end:
                    try:
                        m = await ws.receive(timeout=0.25)
                        if m.type == aiohttp.WSMsgType.TEXT:
                            ev = json.loads(m.data)
                            if ev.get("type") == "clipboard_update" and not ev.get("requested") and ev.get("text") == viewer_text:
                                echoed = True
                                break
                    except asyncio.TimeoutError:
                        pass
                assert not echoed, "Host echoed client-pushed clipboard_sync back as unsolicited update!"

                # Enable View-Only -> clipboard_sync blocked, clipboard_get still works
                async with http.post(f"{base_url}/api/sessions/options", json={"session_id": sid, "input_locked": True}) as r:
                    assert r.status == 200
                await ws.send_str(json.dumps({"type": "clipboard_sync", "text": "MUST_BE_BLOCKED"}))
                await asyncio.sleep(0.2)
                assert open_desk._get_host_clipboard_text() == viewer_text, "View-Only failed to block clipboard_sync write!"
                await ws.send_str(json.dumps({"type": "clipboard_get"}))
                ro_pull = None
                for _ in range(8):
                    m = await ws.receive(timeout=0.5)
                    if m.type == aiohttp.WSMsgType.TEXT:
                        ev = json.loads(m.data)
                        if ev.get("type") == "clipboard_update" and ev.get("requested") is True:
                            ro_pull = ev
                            break
                assert ro_pull and ro_pull.get("text") == viewer_text, f"View-Only blocked read pull: {ro_pull}"
        print("[PASS] [INT] Auth guard, auto monitor push, explicit pull, anti-echo, & View-Only verified.")
    finally:
        open_desk.SERVER_STATE["pin"] = ""
        clip_task.cancel()
        try:
            await clip_task
        except asyncio.CancelledError:
            pass
        await runner.cleanup()


async def test_playwright_e2e_clipboard() -> None:
    print("--- [E2E] Playwright Desktop 1280x800 Two-Way Clipboard Sync ---")
    open_desk.SERVER_STATE["numeric_id"] = open_desk.get_or_create_numeric_id()
    open_desk.SERVER_STATE["pin"] = ""
    open_desk.SERVER_STATE["require_approval"] = False
    open_desk.SERVER_STATE["active_sessions"] = []

    app = open_desk.create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    open_desk.SERVER_STATE["port"] = port
    open_desk.SERVER_STATE["lan_ip"] = "127.0.0.1"
    open_desk.SERVER_STATE["lan_ips"] = ["127.0.0.1"]
    base_url = f"http://127.0.0.1:{port}"

    clip_task = asyncio.create_task(open_desk.run_clipboard_monitor_worker())
    telemetry_task = asyncio.create_task(open_desk.run_gaming_telemetry_worker())

    browser = None
    try:
        initial_remote = "Deskline E2E Remote Copy ✨ 2026"
        assert open_desk._set_host_clipboard_text(initial_remote)

        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="msedge", headless=True)
            ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
            await ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
            page = await ctx.new_page()
            console_errors = []
            page_errors = []
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            await page.goto(base_url, wait_until="domcontentloaded")
            await page.wait_for_function("() => document.title.includes('Deskline') && Boolean(document.getElementById('btn-mobile-connect-self'))")
            await page.click("#btn-mobile-connect-self")

            connected = await _wait_until(
                lambda: page.evaluate("() => Boolean(window.__DESKLINE_RENDER_STATE__ && window.__DESKLINE_RENDER_STATE__.active && window.__DESKLINE_RENDER_STATE__.sessionId)"),
                timeout=12.0,
            )
            assert connected, "Playwright client failed to connect"

            # Open Clipboard modal via Session Options sheet -> auto-pulls host clipboard text into textarea
            await page.click("#btn-session-options")
            await page.wait_for_selector("#btn-sheet-clipboard", state="visible", timeout=5000)
            await page.click("#btn-sheet-clipboard")
            await page.wait_for_selector("#clipboard-modal.open", timeout=5000)
            pulled_ok = await _wait_until(
                lambda: page.evaluate(f"() => document.getElementById('clipboard-textarea').value === {json.dumps(initial_remote)}"),
                timeout=5.0,
            )
            assert pulled_ok, f"Modal did not auto-pull remote clipboard: {await page.input_value('#clipboard-textarea')!r}"

            # Simulate copy on remote PC while connected -> monitor pushes automatically & browser writes clipboard
            live_update = "Live Push Update From Connected PC 📋"
            assert open_desk._set_windows_clipboard_text(live_update) if sys.platform == "win32" else open_desk._set_host_clipboard_text(live_update)

            pushed_ok = await _wait_until(
                lambda: page.evaluate(f"() => document.getElementById('clipboard-textarea').value === {json.dumps(live_update)}"),
                timeout=5.0,
            )
            assert pushed_ok, f"Auto clipboard push did not update modal textarea: {await page.input_value('#clipboard-textarea')!r}"

            await page.click("#btn-copy-local-clip")
            await asyncio.sleep(0.15)
            local_clip = await page.evaluate("async () => await navigator.clipboard.readText()")
            assert local_clip == live_update, f"Browser local clipboard mismatch: {local_clip!r}"

            # Push edited text back to remote PC
            back_to_host = "Laptop Reply Clipboard 2026"
            await page.fill("#clipboard-textarea", back_to_host)
            await page.click("#btn-send-clip")
            sent_ok = await _wait_until(
                lambda: asyncio.sleep(0.05, result=(open_desk._get_host_clipboard_text() == back_to_host)),
                timeout=4.0,
            )
            assert sent_ok, f"Send Clipboard did not update host: {open_desk._get_host_clipboard_text()!r}"

            assert not console_errors, f"Console errors: {console_errors}"
            assert not page_errors, f"Page errors: {page_errors}"
            await ctx.close()
        print("[PASS] [E2E] Playwright auto-pull, auto-push, Copy-to-Device, & Send-to-Host verified.")
    finally:
        for pc in list(open_desk.WEBRTC_PEER_CONNECTIONS):
            try:
                await asyncio.wait_for(pc.close(), timeout=2.0)
            except Exception:
                pass
        open_desk.WEBRTC_PEER_CONNECTIONS.clear()
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=8.0)
            except Exception:
                pass
        for t in (clip_task, telemetry_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        try:
            import media_sidecar
            media_sidecar.shutdown_global_sidecar()
        except Exception:
            pass
        try:
            import wasapi_audio
            wasapi_audio.shutdown_global_audio()
        except Exception:
            pass
        await runner.cleanup()


def main() -> int:
    orig_clip = open_desk._get_host_clipboard_text()
    try:
        test_win32_clipboard_helpers()
        test_pyqt5_two_way_clipboard()
        asyncio.run(test_ws_protocol_and_monitor())
        asyncio.run(test_playwright_e2e_clipboard())
        stray = _count_stray_procs()
        assert stray == 0, f"Stray processes detected: {stray}"
        print(f"\nALL TWO-WAY CLIPBOARD SYNC TESTS PASSED (0 ERRORS, STRAY_PROCS={stray})")
        return 0
    finally:
        if orig_clip:
            try:
                open_desk._set_host_clipboard_text(orig_clip)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
