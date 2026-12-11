import os
import sys
import tempfile
import time
import subprocess
import ctypes
from ctypes import wintypes

DOWNLOADS_EXE = os.path.expanduser(r"~\Downloads\Deskline.exe")
DIST_EXE = os.path.abspath(r"dist\Deskline.exe")
TARGET_EXE = DOWNLOADS_EXE if os.path.exists(DOWNLOADS_EXE) else DIST_EXE
assert os.path.exists(TARGET_EXE), f"Missing Deskline.exe ({DOWNLOADS_EXE} / {DIST_EXE})"

EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

def find_open_desk_windows():
    user32 = ctypes.windll.user32
    results = []

    def enum_callback(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buff = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buff, length + 1)
                title = buff.value
                if "Deskline" in title and "Visual Studio" not in title and "Code" not in title:
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    results.append({"hwnd": hwnd, "title": title, "pid": pid.value})
        return True

    user32.EnumWindows(EnumWindowsProc(enum_callback), 0)
    return results

print("1. Recording initial TEMP _MEI directories...")
tmp_dir = tempfile.gettempdir()
initial_meis = set(d for d in os.listdir(tmp_dir) if d.startswith("_MEI"))
print(f"   Initial _MEI count: {len(initial_meis)}")

print(f"\n2. Launching {TARGET_EXE}...")
proc = subprocess.Popen([TARGET_EXE, "--port", "8095"])
print(f"   Spawned bootloader PID: {proc.pid}")

# Wait for GUI window
t0 = time.time()
target_win = None
while time.time() - t0 < 45.0:
    wins = find_open_desk_windows()
    if wins:
        target_win = wins[0]
        break
    time.sleep(0.5)

assert target_win, "Failed to find Deskline GUI window!"
print(f"   Detected GUI Window: '{target_win['title']}' (HWND: {hex(target_win['hwnd'])}, PID: {target_win['pid']})")

time.sleep(2.0)
current_meis = set(d for d in os.listdir(tmp_dir) if d.startswith("_MEI"))
new_meis = current_meis - initial_meis
print(f"   Active extracted _MEI folder created by this run: {new_meis}")

print("\n3. Closing Deskline.exe by sending WM_CLOSE (simulating user clicking 'X')...")
WM_CLOSE = 0x0010
ctypes.windll.user32.PostMessageW(target_win["hwnd"], WM_CLOSE, 0, 0)

# Wait for process to exit
proc.wait(timeout=12.0)
print(f"   Process exited with returncode: {proc.returncode}")

time.sleep(1.5)

print(f"\n4. Verifying {tmp_dir} _MEI folder cleanup...")
final_meis = set(d for d in os.listdir(tmp_dir) if d.startswith("_MEI"))
leftover_from_run = final_meis.intersection(new_meis)
print(f"   Leftover _MEI from this run: {leftover_from_run}")
assert len(leftover_from_run) == 0, f"Error: _MEI folder was NOT removed: {leftover_from_run}"
print("✓ SUCCESS: Temporary extraction directory was COMPLETELY and AUTOMATICALLY removed on exit!")

# Check for warning popups
user32 = ctypes.windll.user32
popups = []
def check_dialog(hwnd, lparam):
    if user32.IsWindowVisible(hwnd):
        buff = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buff, 256)
        t = buff.value
        if "Warning" in t or "Failed to remove" in t:
            popups.append(t)
    return True

user32.EnumWindows(EnumWindowsProc(check_dialog), 0)
print(f"\n5. Active Warning / Error Popups: {popups}")
assert len(popups) == 0, f"Warning popup detected: {popups}"
print("✓ SUCCESS: ZERO warning popups detected on screen!")

print("\n====================================================================")
print("ALL RUNTIME & CLEANUP TESTS PASSED WITH 100% SUCCESS!")
print("====================================================================")
