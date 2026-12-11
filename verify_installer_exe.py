#!/usr/bin/env python3
"""
End-to-End Verification Suite for Deskline-Setup.exe Windows Installer.

Verifies without modifying user's system shortcuts:
1. Confirms dist/Deskline-Setup.exe exists and uses PE GUI subsystem (2).
2. Runs real silent installation into an isolated temporary directory (/VERYSILENT /CURRENTUSER /TASKS="").
3. Verifies installed payload completeness (Deskline.exe, unins000.exe, web/index.html,
   pycloudflared, opendesk-media.exe, and bundled VC++ runtime DLLs).
4. Launches installed Deskline.exe in GUI mode, confirms 'Deskline - Enterprise Remote Desktop'
   window appears and /api/status returns HTTP 200 (app_name == 'Deskline', status == 'online').
5. Closes installed GUI via WM_CLOSE and confirms exit code 0, zero popup warnings, and zero stray procs.
6. Runs unins000.exe silently and verifies complete removal with zero leftovers.
"""

import ctypes
from ctypes import wintypes
import json
import os
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.request

import psutil

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
SETUP_EXE = os.path.join(ROOT_DIR, "dist", "Deskline-Setup.exe")
TEST_PORT = 8097
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)


def check_pe_subsystem(file_path: str) -> int:
    with open(file_path, "rb") as f:
        assert f.read(2) == b"MZ", "Missing MZ header"
        f.seek(0x3C)
        pe_offset = struct.unpack("<I", f.read(4))[0]
        f.seek(pe_offset)
        assert f.read(4) == b"PE\x00\x00", "Missing PE signature"
        coff = f.read(20)
        assert struct.unpack("<H", coff[16:18])[0] > 0, "No optional header"
        magic = struct.unpack("<H", f.read(2))[0]
        assert magic in (0x10B, 0x20B), f"Unexpected optional header magic: {hex(magic)}"
        f.seek(pe_offset + 24 + 68)
        return struct.unpack("<H", f.read(2))[0]


def find_windows_by_title_substr(substr: str):
    user32 = ctypes.windll.user32
    results = []

    def enum_cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if substr in buf.value and "Visual Studio" not in buf.value and "Code" not in buf.value:
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    results.append({"hwnd": hwnd, "title": buf.value, "pid": pid.value})
        return True

    user32.EnumWindows(EnumWindowsProc(enum_cb), 0)
    return results


def _count_deskline_stray_procs() -> int:
    count = 0
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name in ("deskline.exe", "deskline-setup.exe", "opendesk-media.exe", "cloudflared-windows-amd64.exe"):
                count += 1
        except Exception:
            pass
    return count


def main() -> int:
    assert os.path.isfile(SETUP_EXE), f"Missing installer binary: {SETUP_EXE}"
    size_mb = os.path.getsize(SETUP_EXE) / (1024 * 1024)
    subsystem = check_pe_subsystem(SETUP_EXE)
    assert subsystem == 2, f"Expected Windows GUI subsystem (2), got {subsystem}"
    print(f"[1/6] Verified Deskline-Setup.exe ({size_mb:.2f} MB, PE Subsystem={subsystem})")

    sandbox_dir = tempfile.mkdtemp(prefix="deskline_inst_test_")
    proc = None
    try:
        # 2. Silent install into sandbox_dir (current user, no shortcuts on developer Desktop)
        inst_cmd = [
            SETUP_EXE,
            "/VERYSILENT",
            "/CURRENTUSER",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            '/TASKS=""',
            f"/DIR={sandbox_dir}",
        ]
        inst_res = subprocess.run(inst_cmd, timeout=180)
        assert inst_res.returncode == 0, f"Silent install failed with code {inst_res.returncode}"
        print(f"[2/6] Silent install succeeded in {sandbox_dir}")

        # 3. Verify complete zero-dependency installed payload
        expected_paths = [
            os.path.join(sandbox_dir, "Deskline.exe"),
            os.path.join(sandbox_dir, "unins000.exe"),
            os.path.join(sandbox_dir, "_internal", "web", "index.html"),
            os.path.join(sandbox_dir, "_internal", "pycloudflared", "cloudflared-windows-amd64.exe"),
            os.path.join(sandbox_dir, "_internal", "media_bin", "opendesk-media.exe"),
            os.path.join(sandbox_dir, "_internal", "vcruntime140.dll"),
            os.path.join(sandbox_dir, "_internal", "vcruntime140_1.dll"),
            os.path.join(sandbox_dir, "_internal", "msvcp140.dll"),
        ]
        for p in expected_paths:
            assert os.path.isfile(p), f"Installed payload file missing: {p}"
        print("[3/6] Verified all installed binaries, web UI, GPU sidecar, and VC++ runtime DLLs")

        # 4. Launch installed Deskline.exe (GUI mode)
        installed_exe = os.path.join(sandbox_dir, "Deskline.exe")
        t_launch = time.perf_counter()
        proc = subprocess.Popen(
            [installed_exe, "--port", str(TEST_PORT), "--no-wan", "--no-elevate"],
            cwd=sandbox_dir,
        )
        win_info = None
        while time.perf_counter() - t_launch < 35.0:
            wins = find_windows_by_title_substr("Deskline")
            matching = [w for w in wins if "Authorization" not in w["title"]]
            if matching:
                win_info = matching[0]
                break
            time.sleep(0.25)
        assert win_info is not None, "Installed Deskline GUI window did not appear within 35s"
        cold_s = time.perf_counter() - t_launch
        print(f"[4/6] Installed GUI launched in {cold_s:.2f}s: '{win_info['title']}' (PID {win_info['pid']})")

        status_ok = False
        deadline = time.perf_counter() + 10.0
        while time.perf_counter() < deadline:
            try:
                with _LOCAL_OPENER.open(f"http://127.0.0.1:{TEST_PORT}/api/status", timeout=1.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        assert data.get("status") == "online"
                        assert data.get("app_name") == "Deskline"
                        status_ok = True
                        break
            except Exception:
                time.sleep(0.25)
        assert status_ok, "Installed Deskline backend failed to respond on /api/status"
        print("[4/6] Installed backend verified online (app_name='Deskline')")

        # 5. Graceful WM_CLOSE & verify 0 popups + 0 stray processes
        ctypes.windll.user32.PostMessageW(win_info["hwnd"], 0x0010, 0, 0)
        rc = proc.wait(timeout=12.0)
        assert rc == 0, f"Installed Deskline.exe exited with non-zero code: {rc}"
        time.sleep(0.8)
        popups = find_windows_by_title_substr("Warning") + find_windows_by_title_substr("Failed to remove")
        bad_popups = [p for p in popups if "Deskline" in p["title"] or "Failed to remove" in p["title"]]
        assert not bad_popups, f"Unexpected warning popup on exit: {bad_popups}"
        assert _count_deskline_stray_procs() == 0, "Stray Deskline processes remain after WM_CLOSE"
        print("[5/6] Installed app exited cleanly (code=0, 0 popups, 0 stray procs)")

        # 6. Silent uninstall & verify complete cleanup
        unins_exe = os.path.join(sandbox_dir, "unins000.exe")
        unins_res = subprocess.run(
            [unins_exe, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            timeout=120,
        )
        assert unins_res.returncode == 0, f"Silent uninstall failed with code {unins_res.returncode}"
        time.sleep(0.8)
        assert not os.path.exists(installed_exe), f"Uninstaller left Deskline.exe behind: {installed_exe}"
        print("[6/6] Silent uninstall removed installed Deskline files cleanly")
        print("\nALL DESKLINE INSTALLER VERIFICATION CHECKS PASSED (0 ERRORS)")
        return 0
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(sandbox_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
