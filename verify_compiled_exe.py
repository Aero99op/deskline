#!/usr/bin/env python3
"""
Verification Script for Compiled OpenDesk.exe
Launches the standalone executable in headless mode, polls until ready,
tests HTTP endpoints & web UI serving, and confirms clean lifecycle management.
"""

import glob
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
import json
import sys

EXE_PATH = os.path.abspath(r"dist\Deskline\Deskline.exe")
TEST_PORT = 8095
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def test_executable():
    print(f"Checking executable existence: {EXE_PATH}")
    assert os.path.exists(EXE_PATH), f"Executable not found at {EXE_PATH}"
    size_mb = os.path.getsize(EXE_PATH) / (1024 * 1024)
    print(f"Executable found. File size: {size_mb:.2f} MB")

    cmd = [EXE_PATH, "--port", str(TEST_PORT), "--no-gui", "--no-wan"]
    print(f"Launching subprocess: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        cwd=os.path.dirname(EXE_PATH),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )

    try:
        print("Polling OpenDesk.exe until port binds (up to 25s)...")
        ready = False
        start_t = time.time()
        while time.time() - start_t < 25:
            ret = proc.poll()
            if ret is not None:
                stdout, stderr = proc.communicate()
                raise RuntimeError(f"OpenDesk.exe exited prematurely with code {ret}.\nStdout: {stdout.decode()}\nStderr: {stderr.decode()}")
            try:
                with _LOCAL_OPENER.open(f"http://127.0.0.1:{TEST_PORT}/api/status", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        elapsed = time.time() - start_t
                        print(f"OpenDesk.exe bound and responded in {elapsed:.2f}s!")
                        break
            except Exception:
                time.sleep(0.5)

        assert ready, f"OpenDesk.exe failed to bind to port {TEST_PORT} within 25s."
        print(f"Process alive with PID {proc.pid}. Running comprehensive audit...")

        # 1. GET / (Full Web Portal)
        url_home = f"http://127.0.0.1:{TEST_PORT}/"
        req = urllib.request.Request(url_home, headers={"User-Agent": "Deskline-QA-Auditor"})
        with _LOCAL_OPENER.open(req, timeout=5) as resp:
            status = resp.status
            content_type = resp.headers.get("Content-Type", "")
            cache_ctrl = resp.headers.get("Cache-Control", "")
            body = resp.read().decode("utf-8")

            print(f"GET / -> Status {status}, Content-Type: {content_type}, Length: {len(body)} bytes")
            assert status == 200, f"Expected 200, got {status}"
            assert len(body) > 50000, f"HTML too short ({len(body)} bytes)"
            assert "Deskline" in body, "Missing Deskline branding"
            assert "view-home" in body, "Missing view-home"
            assert "qr-image" in body, "Missing qr-image"
            assert "btn-mobile-connect-self" in body, "Missing btn-mobile-connect-self"
            assert "display-canvas" in body, "Missing display-canvas"
            assert "remote-video" in body, "Missing remote-video"
            assert "no-store" in cache_ctrl, "Missing no-store in Cache-Control"
            print("✓ GET /: Production Web Portal successfully served by compiled OpenDesk.exe!")

        # 2. GET /api/info
        url_info = f"http://127.0.0.1:{TEST_PORT}/api/info"
        with _LOCAL_OPENER.open(url_info, timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            print(f"GET /api/info -> ID: {data.get('formatted_id')}, OS: {data.get('host_os')}, LAN: {data.get('lan_ip')}:{data.get('port')}")
            assert data.get("port") == TEST_PORT
            assert len(data.get("numeric_id", "")) == 12, f"Expected 12-digit numeric_id, got {data.get('numeric_id')}"
            assert data.get("numeric_id", "").isdigit()
            assert len(data.get("formatted_id", "").replace(" ", "")) == 12
            assert data.get("is_local_host") is True
            assert "invite_token" in data and len(data.get("invite_token", "")) >= 20
            print("✓ GET /api/info: Valid 12-digit host metadata & local invite fields returned.")

        # 2B. Legacy 9-digit /api/resolve compatibility & remote security isolation
        url_resolve_9 = f"http://127.0.0.1:{TEST_PORT}/api/resolve?id=123456789"
        try:
            with _LOCAL_OPENER.open(url_resolve_9, timeout=5) as resp:
                pass
        except urllib.error.HTTPError as http_err:
            assert http_err.code == 404, f"Expected 404 (valid 9-digit fallback, peer not found), got {http_err.code}"
            print("✓ GET /api/resolve?id=123456789: 9-digit fallback compatibility confirmed.")

        req_remote_st = urllib.request.Request(
            f"http://127.0.0.1:{TEST_PORT}/api/status",
            headers={"CF-Connecting-IP": "203.0.113.55"},
        )
        with _LOCAL_OPENER.open(req_remote_st, timeout=5) as resp:
            assert resp.status == 200
            remote_st = json.loads(resp.read().decode("utf-8"))
            assert remote_st.get("is_local_host") is False
            for secret_key in ("invite_token", "invite_url", "invite_url_wan", "invite_url_lan"):
                assert secret_key not in remote_st, f"Remote /api/status leaked {secret_key}"

        req_remote_inv = urllib.request.Request(
            f"http://127.0.0.1:{TEST_PORT}/api/invite/regenerate",
            data=b"{}",
            headers={"Content-Type": "application/json", "CF-Connecting-IP": "203.0.113.55"},
        )
        try:
            with _LOCAL_OPENER.open(req_remote_inv, timeout=5) as resp:
                raise AssertionError("Expected 403 on remote /api/invite/regenerate")
        except urllib.error.HTTPError as http_err:
            assert http_err.code == 403, f"Expected 403 on remote /api/invite/regenerate, got {http_err.code}"
            print("✓ Remote security isolation: no invite leak & 403 on /api/invite/regenerate.")

        # 3. GET /api/status
        url_status = f"http://127.0.0.1:{TEST_PORT}/api/status"
        with _LOCAL_OPENER.open(url_status, timeout=5) as resp:
            assert resp.status == 200
            st_data = json.loads(resp.read().decode("utf-8"))
            print(f"GET /api/status -> Status: {st_data.get('status')}, Uptime: {st_data.get('uptime')}s")
            assert st_data.get("status") == "online"
            print("✓ GET /api/status: Live server telemetry verified.")

        # 4. GET /api/qr
        url_qr = f"http://127.0.0.1:{TEST_PORT}/api/qr"
        with _LOCAL_OPENER.open(url_qr, timeout=5) as resp:
            assert resp.status == 200
            qr_content_type = resp.headers.get("Content-Type", "")
            qr_svg = resp.read().decode("utf-8")
            print(f"GET /api/qr -> Content-Type: {qr_content_type}, Length: {len(qr_svg)} chars")
            assert qr_content_type.startswith("image/svg+xml")
            assert "<svg" in qr_svg and "</svg>" in qr_svg
            print("✓ GET /api/qr: Pure-Python SVG QR Code generated cleanly.")

        # 5. POST /api/webrtc/offer endpoint validation
        url_webrtc = f"http://127.0.0.1:{TEST_PORT}/api/webrtc/offer"
        req_webrtc = urllib.request.Request(
            url_webrtc,
            data=json.dumps({"probe": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        try:
            with _LOCAL_OPENER.open(req_webrtc, timeout=5) as resp:
                pass
        except urllib.error.HTTPError as http_err:
            # 400 Bad Request indicates endpoint is actively listening and validating schema
            assert http_err.code == 400, f"Expected 400 Bad Request, got {http_err.code}"
            err_body = http_err.read().decode("utf-8")
            assert "error" in err_body
            print(f"POST /api/webrtc/offer -> Status 400 (Active endpoint schema validation confirmed: {err_body})")
            print("✓ POST /api/webrtc/offer: Compiled binary has WebRTC routes actively mounted.")

        print("\n" + "=" * 64)
        print("STANDALONE OPENDESK.EXE VERIFICATION: 100% SUCCESSFUL!")
        print("=" * 64)

    finally:
        print(f"Terminating subprocess tree PID {proc.pid}...")
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        # Force-killing a --windowed --onefile bootloader skips its self-cleanup; remove this run's _MEI dir.
        for temp_root in {tempfile.gettempdir()}:
            if os.path.isdir(temp_root):
                for mei_dir in glob.glob(os.path.join(temp_root, f"_MEI{proc.pid}*")):
                    for _ in range(5):
                        shutil.rmtree(mei_dir, ignore_errors=True)
                        if not os.path.exists(mei_dir):
                            break
                        time.sleep(0.2)
        print("Subprocess terminated cleanly.")

if __name__ == "__main__":
    test_executable()
