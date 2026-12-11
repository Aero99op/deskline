"""Pure Win32 SendInput hardware-scancode driver, session tracker, and game classifier."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

WHEEL_DELTA = 120
DESKTOP_ALL_ACCESS = 0x01FF
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    """Win32 MOUSEINPUT structure."""

    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Win32 KEYBDINPUT structure."""

    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Win32 HARDWAREINPUT structure."""

    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Win32 INPUT structure with exact 64-bit union alignment (40 bytes on x64)."""

    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


if ctypes.sizeof(ctypes.c_void_p) == 8:
    assert ctypes.sizeof(INPUT) == 40, f"Expected 64-bit INPUT size 40, got {ctypes.sizeof(INPUT)}"


# DirectInput Set-1 hardware ScanCodes: normalized_key -> (scan_code, is_extended)
SCANCODE_MAP: Dict[str, Tuple[int, bool]] = {
    # Top row & control
    "esc": (0x01, False),
    "1": (0x02, False),
    "2": (0x03, False),
    "3": (0x04, False),
    "4": (0x05, False),
    "5": (0x06, False),
    "6": (0x07, False),
    "7": (0x08, False),
    "8": (0x09, False),
    "9": (0x0A, False),
    "0": (0x0B, False),
    "minus": (0x0C, False),
    "equal": (0x0D, False),
    "backspace": (0x0E, False),
    "tab": (0x0F, False),
    # QWERTY row
    "q": (0x10, False),
    "w": (0x11, False),
    "e": (0x12, False),
    "r": (0x13, False),
    "t": (0x14, False),
    "y": (0x15, False),
    "u": (0x16, False),
    "i": (0x17, False),
    "o": (0x18, False),
    "p": (0x19, False),
    "bracketleft": (0x1A, False),
    "bracketright": (0x1B, False),
    "enter": (0x1C, False),
    "ctrl": (0x1D, False),
    # ASDF row
    "a": (0x1E, False),
    "s": (0x1F, False),
    "d": (0x20, False),
    "f": (0x21, False),
    "g": (0x22, False),
    "h": (0x23, False),
    "j": (0x24, False),
    "k": (0x25, False),
    "l": (0x26, False),
    "semicolon": (0x27, False),
    "quote": (0x28, False),
    "grave": (0x29, False),
    "shift": (0x2A, False),
    "backslash": (0x2B, False),
    # ZXCV row
    "z": (0x2C, False),
    "x": (0x2D, False),
    "c": (0x2E, False),
    "v": (0x2F, False),
    "b": (0x30, False),
    "n": (0x31, False),
    "m": (0x32, False),
    "comma": (0x33, False),
    "period": (0x34, False),
    "slash": (0x35, False),
    "rshift": (0x36, False),
    # Modifiers, Space, CapsLock, PrintScreen, Lock keys, Menu
    "printscreen": (0x37, True),
    "scrolllock": (0x46, False),
    "alt": (0x38, False),
    "space": (0x39, False),
    "capslock": (0x3A, False),
    "numlock": (0x45, True),
    # Function keys
    "f1": (0x3B, False),
    "f2": (0x3C, False),
    "f3": (0x3D, False),
    "f4": (0x3E, False),
    "f5": (0x3F, False),
    "f6": (0x40, False),
    "f7": (0x41, False),
    "f8": (0x42, False),
    "f9": (0x43, False),
    "f10": (0x44, False),
    "f11": (0x57, False),
    "f12": (0x58, False),
    # Right-side extended modifiers, Windows & Application/Menu keys
    "rctrl": (0x1D, True),
    "ralt": (0x38, True),
    "win": (0x5B, True),
    "rwin": (0x5C, True),
    "contextmenu": (0x5D, True),
    # Navigation / Arrow cluster (extended E0)
    "home": (0x47, True),
    "up": (0x48, True),
    "pageup": (0x49, True),
    "left": (0x4B, True),
    "right": (0x4D, True),
    "end": (0x4F, True),
    "down": (0x50, True),
    "pagedown": (0x51, True),
    "insert": (0x52, True),
    "delete": (0x53, True),
}

# Physical DOM event.code mappings (prioritized for shifted/layout-independent games)
_CODE_MAP: Dict[str, str] = {
    "space": "space",
    "enter": "enter",
    "numpadenter": "enter",
    "tab": "tab",
    "escape": "esc",
    "backspace": "backspace",
    "shiftleft": "shift",
    "shiftright": "rshift",
    "controlleft": "ctrl",
    "controlright": "rctrl",
    "altleft": "alt",
    "altright": "ralt",
    "metaleft": "win",
    "metaright": "rwin",
    "osleft": "win",
    "osright": "rwin",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "pagedown": "pagedown",
    "insert": "insert",
    "delete": "delete",
    "capslock": "capslock",
    "printscreen": "printscreen",
    "scrolllock": "scrolllock",
    "numlock": "numlock",
    "contextmenu": "contextmenu",
    "apps": "contextmenu",
    "menu": "contextmenu",
    "minus": "minus",
    "equal": "equal",
    "bracketleft": "bracketleft",
    "bracketright": "bracketright",
    "semicolon": "semicolon",
    "quote": "quote",
    "comma": "comma",
    "period": "period",
    "slash": "slash",
    "backslash": "backslash",
    "backquote": "grave",
}

# Key names & symbols from JS event.key, Qt key names, and common aliases
_KEY_ALIASES: Dict[str, str] = {
    " ": "space",
    "space": "space",
    "spacebar": "space",
    "enter": "enter",
    "return": "enter",
    "tab": "tab",
    "backtab": "tab",
    "escape": "esc",
    "esc": "esc",
    "backspace": "backspace",
    "shift": "shift",
    "lshift": "shift",
    "shiftleft": "shift",
    "rshift": "rshift",
    "shiftright": "rshift",
    "control": "ctrl",
    "ctrl": "ctrl",
    "lctrl": "ctrl",
    "controlleft": "ctrl",
    "rctrl": "rctrl",
    "controlright": "rctrl",
    "alt": "alt",
    "lalt": "alt",
    "altleft": "alt",
    "ralt": "ralt",
    "altright": "ralt",
    "altgraph": "ralt",
    "meta": "win",
    "win": "win",
    "lwin": "win",
    "super": "win",
    "command": "win",
    "rwin": "rwin",
    "arrowup": "up",
    "up": "up",
    "arrowdown": "down",
    "down": "down",
    "arrowleft": "left",
    "left": "left",
    "arrowright": "right",
    "right": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "pgup": "pageup",
    "pagedown": "pagedown",
    "pgdown": "pagedown",
    "insert": "insert",
    "ins": "insert",
    "delete": "delete",
    "del": "delete",
    "capslock": "capslock",
    "caps": "capslock",
    "printscreen": "printscreen",
    "print": "printscreen",
    "sysreq": "printscreen",
    "prtsc": "printscreen",
    "scrolllock": "scrolllock",
    "numlock": "numlock",
    "contextmenu": "contextmenu",
    "apps": "contextmenu",
    "menu": "contextmenu",
    "-": "minus",
    "_": "minus",
    "minus": "minus",
    "=": "equal",
    "+": "equal",
    "equal": "equal",
    "[": "bracketleft",
    "{": "bracketleft",
    "bracketleft": "bracketleft",
    "]": "bracketright",
    "}": "bracketright",
    "bracketright": "bracketright",
    ";": "semicolon",
    ":": "semicolon",
    "semicolon": "semicolon",
    "'": "quote",
    '"': "quote",
    "quote": "quote",
    ",": "comma",
    "<": "comma",
    "comma": "comma",
    ".": "period",
    ">": "period",
    "period": "period",
    "/": "slash",
    "?": "slash",
    "slash": "slash",
    "\\": "backslash",
    "|": "backslash",
    "backslash": "backslash",
    "`": "grave",
    "~": "grave",
    "grave": "grave",
    "backquote": "grave",
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
}

for _ch in "abcdefghijklmnopqrstuvwxyz0123456789":
    _KEY_ALIASES[_ch] = _ch
for _fn in range(1, 13):
    _KEY_ALIASES[f"f{_fn}"] = f"f{_fn}"

_USER32 = ctypes.windll.user32 if sys.platform == "win32" else None
if _USER32 is not None:
    _USER32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    _USER32.SendInput.restype = wintypes.UINT

_LAST_INPUT_BLOCKED: bool = False
_BLOCKED_PROCESS: str = ""
_LAST_DESKTOP_ATTACH_BY_THREAD: Dict[int, float] = {}
_ATTACH_LOCK = threading.Lock()


def is_process_elevated() -> bool:
    """Return True if the current Windows process holds Administrator elevation."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def attach_input_desktop(force: bool = False) -> bool:
    """Attach calling thread to the active interactive input desktop (throttled unless forced)."""
    if sys.platform != "win32" or _USER32 is None:
        return False
    tid = threading.get_ident()
    now = time.monotonic()
    if not force:
        with _ATTACH_LOCK:
            last = _LAST_DESKTOP_ATTACH_BY_THREAD.get(tid, 0.0)
            if now - last < 3.0:
                return True
    try:
        hdesk = _USER32.OpenInputDesktop(0, False, DESKTOP_ALL_ACCESS)
        if hdesk:
            try:
                ok = bool(_USER32.SetThreadDesktop(hdesk))
            finally:
                _USER32.CloseDesktop(hdesk)
            with _ATTACH_LOCK:
                _LAST_DESKTOP_ATTACH_BY_THREAD[tid] = now
            return ok
    except Exception:
        pass
    return False


def _record_input_result(sent: int) -> None:
    """Track UIPI/desktop-switch block diagnostics whenever SendInput returns 0."""
    global _LAST_INPUT_BLOCKED, _BLOCKED_PROCESS
    if sent > 0:
        _LAST_INPUT_BLOCKED = False
        _BLOCKED_PROCESS = ""
    else:
        _LAST_INPUT_BLOCKED = True
        try:
            fg = detect_foreground_game()
            _BLOCKED_PROCESS = str(fg.get("process", "") or "")
        except Exception:
            _BLOCKED_PROCESS = ""


def get_input_diagnostics() -> Dict[str, Any]:
    """Return host elevation status and latest SendInput UIPI block state."""
    elevated = is_process_elevated()
    return {
        "is_admin": elevated,
        "input_privilege": "ADMIN" if elevated else "STANDARD",
        "last_input_blocked": bool(_LAST_INPUT_BLOCKED),
        "blocked_process": str(_BLOCKED_PROCESS or ""),
    }


def _default_send_input(inp: INPUT) -> int:
    if _USER32 is None:
        return 0
    attach_input_desktop(force=False)
    sent = int(_USER32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
    if sent == 0:
        attach_input_desktop(force=True)
        sent = int(_USER32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
    _record_input_result(sent)
    return sent


def _dispatch_input(inp: INPUT, sender: Optional[Callable[[INPUT], Any]] = None) -> bool:
    if sender is not None:
        sender(inp)
        return True
    sent = _default_send_input(inp)
    return sent > 0


def normalize_key_name(key: str, code: str = "") -> str:
    """Normalize JS ``event.key`` / ``event.code`` or Qt key names to a ``SCANCODE_MAP`` key.

    Examples:
        - ``("W", "KeyW")`` -> ``"w"``
        - ``("Shift", "ShiftLeft")`` -> ``"shift"``
        - ``("Shift", "ShiftRight")`` -> ``"rshift"``
        - ``("Control", "ControlLeft")`` -> ``"ctrl"``
        - ``("ArrowUp", "")`` -> ``"up"``
        - ``("!", "Digit1")`` -> ``"1"``
        - ``("Qt.Key_Return", "")`` / ``("Return", "")`` -> ``"enter"``
    """
    c_raw = (code or "").strip()
    c_low = c_raw.lower()
    if c_low:
        if c_low in _CODE_MAP:
            return _CODE_MAP[c_low]
        if c_low.startswith("key") and len(c_low) == 4 and c_low[3] in _KEY_ALIASES:
            return c_low[3]
        if c_low.startswith("digit") and len(c_low) == 6 and c_low[5].isdigit():
            return c_low[5]
        if c_low.startswith("numpad") and len(c_low) == 7 and c_low[6].isdigit():
            return c_low[6]
        if c_low in _KEY_ALIASES:
            return _KEY_ALIASES[c_low]

    k_raw = "" if key is None else str(key)
    if k_raw == " ":
        return "space"

    k_low = k_raw.strip().lower()
    if not k_low:
        return ""
    if k_low.startswith("qt.key_"):
        k_low = k_low[7:]
    elif k_low.startswith("key_"):
        k_low = k_low[4:]

    return _KEY_ALIASES.get(k_low, "")


def send_scancode_key(
    key_name: str,
    is_down: bool,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> bool:
    """Send a hardware DirectInput scancode key event via Win32 ``SendInput``."""
    norm = key_name if key_name in SCANCODE_MAP else normalize_key_name(key_name)
    entry = SCANCODE_MAP.get(norm)
    if entry is None:
        return False

    scan_code, is_extended = entry
    flags = KEYEVENTF_SCANCODE
    if is_extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    if not is_down:
        flags |= KEYEVENTF_KEYUP

    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(
        wVk=0,
        wScan=scan_code,
        dwFlags=flags,
        time=0,
        dwExtraInfo=0,
    )
    return _dispatch_input(inp, sender=sender)


def send_unicode_text(
    text: str,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> int:
    """Inject arbitrary Unicode text cleanly via Win32 ``KEYEVENTF_UNICODE`` (with ``\\n``/``\\t`` scancodes)."""
    if not text:
        return 0

    dispatched = 0
    for ch in str(text):
        if ch == "\r":
            continue
        if ch == "\n":
            ok_down = send_scancode_key("enter", True, sender=sender)
            ok_up = send_scancode_key("enter", False, sender=sender)
            if ok_down or ok_up:
                dispatched += 1
            continue
        if ch == "\t":
            ok_down = send_scancode_key("tab", True, sender=sender)
            ok_up = send_scancode_key("tab", False, sender=sender)
            if ok_down or ok_up:
                dispatched += 1
            continue

        raw_units = ch.encode("utf-16-le")
        for idx in range(0, len(raw_units), 2):
            code_unit = int.from_bytes(raw_units[idx : idx + 2], "little")
            inp_down = INPUT(type=INPUT_KEYBOARD)
            inp_down.ki = KEYBDINPUT(
                wVk=0,
                wScan=code_unit,
                dwFlags=KEYEVENTF_UNICODE,
                time=0,
                dwExtraInfo=0,
            )
            ok_d = _dispatch_input(inp_down, sender=sender)

            inp_up = INPUT(type=INPUT_KEYBOARD)
            inp_up.ki = KEYBDINPUT(
                wVk=0,
                wScan=code_unit,
                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=0,
            )
            ok_u = _dispatch_input(inp_up, sender=sender)
            if ok_d or ok_u:
                dispatched += 1
    return dispatched


def send_mouse_relative(
    dx: float,
    dy: float,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> None:
    """Send a relative mouse movement delta using ``MOUSEEVENTF_MOVE`` without ``ABSOLUTE``."""
    idx = int(round(float(dx)))
    idy = int(round(float(dy)))
    if idx == 0 and idy == 0:
        return

    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(
        dx=idx,
        dy=idy,
        mouseData=0,
        dwFlags=MOUSEEVENTF_MOVE,
        time=0,
        dwExtraInfo=0,
    )
    _dispatch_input(inp, sender=sender)


def send_mouse_absolute(
    norm_x: float,
    norm_y: float,
    screen_w: int,
    screen_h: int,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> None:
    """Move cursor to normalized coordinates ``[0.0, 1.0]`` via ``MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK``."""
    clamped_x = max(0.0, min(1.0, float(norm_x)))
    clamped_y = max(0.0, min(1.0, float(norm_y)))

    px = int(round(clamped_x * max(1, screen_w - 1))) if screen_w > 1 else 0
    py = int(round(clamped_y * max(1, screen_h - 1))) if screen_h > 1 else 0

    if sender is None and _USER32 is not None and screen_w > 1 and screen_h > 1:
        vx = int(_USER32.GetSystemMetrics(SM_XVIRTUALSCREEN) or 0)
        vy = int(_USER32.GetSystemMetrics(SM_YVIRTUALSCREEN) or 0)
        vw = int(_USER32.GetSystemMetrics(SM_CXVIRTUALSCREEN) or 0)
        vh = int(_USER32.GetSystemMetrics(SM_CYVIRTUALSCREEN) or 0)
        if vw > 1 and vh > 1:
            abs_x = int(round(((px - vx) / float(vw - 1)) * 65535))
            abs_y = int(round(((py - vy) / float(vh - 1)) * 65535))
        else:
            abs_x = int(round((px / max(1, screen_w - 1)) * 65535))
            abs_y = int(round((py / max(1, screen_h - 1)) * 65535))
    elif screen_w > 1 and screen_h > 1:
        abs_x = int(round((px / max(1, screen_w - 1)) * 65535))
        abs_y = int(round((py / max(1, screen_h - 1)) * 65535))
    else:
        abs_x = int(round(clamped_x * 65535))
        abs_y = int(round(clamped_y * 65535))

    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(
        dx=max(0, min(65535, abs_x)),
        dy=max(0, min(65535, abs_y)),
        mouseData=0,
        dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        time=0,
        dwExtraInfo=0,
    )
    ok = _dispatch_input(inp, sender=sender)
    if not ok and sender is None and _USER32 is not None and screen_w > 1 and screen_h > 1:
        try:
            _USER32.SetCursorPos(px, py)
        except Exception:
            pass


def _normalize_button(button: str) -> str:
    b = (button or "").strip().lower()
    if b in ("left", "lmb", "primary", "0"):
        return "left"
    if b in ("right", "rmb", "secondary", "2"):
        return "right"
    if b in ("middle", "mmb", "wheel", "1"):
        return "middle"
    return ""


def send_mouse_button(
    button: str,
    is_down: bool,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> bool:
    """Send a mouse button press or release (``'left'``, ``'right'``, ``'middle'``)."""
    norm = _normalize_button(button)
    flag_map = {
        ("left", True): MOUSEEVENTF_LEFTDOWN,
        ("left", False): MOUSEEVENTF_LEFTUP,
        ("right", True): MOUSEEVENTF_RIGHTDOWN,
        ("right", False): MOUSEEVENTF_RIGHTUP,
        ("middle", True): MOUSEEVENTF_MIDDLEDOWN,
        ("middle", False): MOUSEEVENTF_MIDDLEUP,
    }
    flag = flag_map.get((norm, bool(is_down)))
    if flag is None:
        return False

    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(
        dx=0,
        dy=0,
        mouseData=0,
        dwFlags=flag,
        time=0,
        dwExtraInfo=0,
    )
    ok = _dispatch_input(inp, sender=sender)
    if not ok and sender is None and _USER32 is not None:
        try:
            _USER32.mouse_event(flag, 0, 0, 0, 0)
            return True
        except Exception:
            return False
    return ok


def send_mouse_wheel(
    delta: int,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> None:
    """Send a vertical mouse wheel scroll event (``delta`` in wheel notches, * 120)."""
    notch = int(delta)
    if notch == 0:
        return

    mouse_data = (notch * WHEEL_DELTA) & 0xFFFFFFFF
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(
        dx=0,
        dy=0,
        mouseData=mouse_data,
        dwFlags=MOUSEEVENTF_WHEEL,
        time=0,
        dwExtraInfo=0,
    )
    _dispatch_input(inp, sender=sender)


def send_mouse_hwheel(
    delta: int,
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> None:
    """Send a horizontal mouse wheel scroll event (``delta`` in wheel notches, * 120)."""
    notch = int(delta)
    if notch == 0:
        return

    mouse_data = (notch * WHEEL_DELTA) & 0xFFFFFFFF
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(
        dx=0,
        dy=0,
        mouseData=mouse_data,
        dwFlags=MOUSEEVENTF_HWHEEL,
        time=0,
        dwExtraInfo=0,
    )
    _dispatch_input(inp, sender=sender)


def send_scancode_combo(
    keys: List[str],
    sender: Optional[Callable[[INPUT], Any]] = None,
) -> bool:
    """Press modifier scancodes down, tap the final key, then release modifiers in reverse order."""
    norm_keys: List[str] = []
    for k in keys:
        norm = k if k in SCANCODE_MAP else normalize_key_name(k)
        if not norm or norm not in SCANCODE_MAP:
            return False
        norm_keys.append(norm)
    if not norm_keys:
        return False

    mods = norm_keys[:-1]
    final_key = norm_keys[-1]
    pressed_mods: List[str] = []
    try:
        for mod in mods:
            if not send_scancode_key(mod, True, sender=sender):
                return False
            pressed_mods.append(mod)
        ok_down = send_scancode_key(final_key, True, sender=sender)
        if sender is None:
            time.sleep(0.015)
        ok_up = send_scancode_key(final_key, False, sender=sender)
        return bool(ok_down and ok_up)
    finally:
        for mod in reversed(pressed_mods):
            try:
                send_scancode_key(mod, False, sender=sender)
            except Exception:
                pass


class SessionInputTracker:
    """Thread-safe per-session input tracker ensuring zero stuck keys or mouse buttons."""

    def __init__(self, sender: Optional[Callable[[INPUT], Any]] = None) -> None:
        self._sender: Optional[Callable[[INPUT], Any]] = sender
        self._lock = threading.RLock()
        self.held_keys: Set[str] = set()
        self.held_buttons: Set[str] = set()
        self._rem_dx: float = 0.0
        self._rem_dy: float = 0.0

    def key_down(self, k: str, code: str = "") -> bool:
        """Press a key by scancode and track it as held."""
        norm = normalize_key_name(k, code)
        if not norm or norm not in SCANCODE_MAP:
            return False
        with self._lock:
            if norm in self.held_keys:
                return True
            ok = send_scancode_key(norm, True, sender=self._sender)
            if ok:
                self.held_keys.add(norm)
            return ok

    def key_up(self, k: str, code: str = "") -> bool:
        """Release a key by scancode and untrack it."""
        norm = normalize_key_name(k, code)
        if not norm or norm not in SCANCODE_MAP:
            return False
        with self._lock:
            self.held_keys.discard(norm)
            return send_scancode_key(norm, False, sender=self._sender)

    def mouse_down(self, b: str) -> None:
        """Press a mouse button and track it as held."""
        norm = _normalize_button(b)
        if not norm:
            return
        with self._lock:
            if norm in self.held_buttons:
                return
            send_mouse_button(norm, True, sender=self._sender)
            self.held_buttons.add(norm)

    def mouse_up(self, b: str) -> None:
        """Release a mouse button and untrack it."""
        norm = _normalize_button(b)
        if not norm:
            return
        with self._lock:
            self.held_buttons.discard(norm)
            send_mouse_button(norm, False, sender=self._sender)

    def move_rel(self, dx: float, dy: float) -> None:
        """Send relative mouse movement with sub-pixel remainder accumulation."""
        with self._lock:
            total_x = self._rem_dx + float(dx)
            total_y = self._rem_dy + float(dy)
            step_x = int(round(total_x))
            step_y = int(round(total_y))
            self._rem_dx = total_x - step_x
            self._rem_dy = total_y - step_y
        if step_x != 0 or step_y != 0:
            send_mouse_relative(step_x, step_y, sender=self._sender)

    def move_abs(self, nx: float, ny: float, w: int = 0, h: int = 0) -> None:
        """Send normalized absolute cursor movement."""
        send_mouse_absolute(nx, ny, w, h, sender=self._sender)

    def combo_down(self, keys: List[str]) -> bool:
        """Normalize keys against SCANCODE_MAP, press any not already held, and track in held_keys."""
        norm_keys: List[str] = []
        for k in keys:
            norm = k if k in SCANCODE_MAP else normalize_key_name(k)
            if not norm or norm not in SCANCODE_MAP:
                return False
            norm_keys.append(norm)
        if not norm_keys:
            return False
        with self._lock:
            all_ok = True
            for norm in norm_keys:
                if norm in self.held_keys:
                    continue
                ok = send_scancode_key(norm, True, sender=self._sender)
                if ok:
                    self.held_keys.add(norm)
                else:
                    all_ok = False
            return all_ok

    def combo_up(self, keys: List[str]) -> bool:
        """Release keys in reverse order and discard them from held_keys."""
        norm_keys: List[str] = []
        for k in keys:
            norm = k if k in SCANCODE_MAP else normalize_key_name(k)
            if norm and norm in SCANCODE_MAP:
                norm_keys.append(norm)
        if not norm_keys:
            return False
        with self._lock:
            all_ok = True
            for norm in reversed(norm_keys):
                self.held_keys.discard(norm)
                if not send_scancode_key(norm, False, sender=self._sender):
                    all_ok = False
            return all_ok

    def tap_key(self, k: str, code: str = "", hold_sec: float = 0.025) -> bool:
        """Press a key via scancode, optionally hold when dispatching live, and release."""
        norm = k if (not code and k in SCANCODE_MAP) else normalize_key_name(k, code)
        if not norm or norm not in SCANCODE_MAP:
            return False
        ok_down = send_scancode_key(norm, True, sender=self._sender)
        try:
            if self._sender is None and hold_sec > 0:
                time.sleep(hold_sec)
        finally:
            with self._lock:
                self.held_keys.discard(norm)
            ok_up = send_scancode_key(norm, False, sender=self._sender)
        return bool(ok_down and ok_up)

    def tap_combo(self, keys: List[str]) -> bool:
        """Tap a multi-key scancode combination via send_scancode_combo."""
        return send_scancode_combo(keys, sender=self._sender)

    def drag_rmb_start(self) -> None:
        """Press and hold the right mouse button for camera drag-look."""
        self.mouse_down("right")

    def drag_rmb_move(self, dx: float, dy: float) -> None:
        """Ensure right mouse button is held and dispatch relative camera movement."""
        with self._lock:
            if "right" not in self.held_buttons:
                self.mouse_down("right")
        self.move_rel(dx, dy)

    def drag_rmb_end(self) -> None:
        """Release the right mouse button after camera drag-look."""
        self.mouse_up("right")

    def wheel(self, delta: int) -> None:
        """Send vertical scroll wheel ticks."""
        send_mouse_wheel(delta, sender=self._sender)

    def hwheel(self, delta: int) -> None:
        """Send horizontal scroll wheel ticks."""
        send_mouse_hwheel(delta, sender=self._sender)

    def release_all(self) -> int:
        """Release every currently held key and mouse button; returns total released count."""
        with self._lock:
            keys_to_release = list(self.held_keys)
            buttons_to_release = list(self.held_buttons)
            self.held_keys.clear()
            self.held_buttons.clear()
            self._rem_dx = 0.0
            self._rem_dy = 0.0

        released = 0
        for k in keys_to_release:
            try:
                if send_scancode_key(k, False, sender=self._sender):
                    released += 1
            except Exception:
                pass
        for b in buttons_to_release:
            try:
                send_mouse_button(b, False, sender=self._sender)
                released += 1
            except Exception:
                pass
        return released


_DESKTOP_PROCESSES = {
    "explorer.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "code.exe",
    "cursor.exe",
    "antigravity.exe",
    "pycharm64.exe",
    "idea64.exe",
    "devenv.exe",
    "notepad.exe",
    "notepad++.exe",
    "windowsterminal.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "taskmgr.exe",
    "shellexperiencehost.exe",
    "searchhost.exe",
    "applicationframehost.exe",
    "python.exe",
    "pythonw.exe",
    "opendesk.exe",
    "deskline.exe",
}

_ROBLOX_RE = re.compile(
    r"(robloxplayerbeta|robloxstudiobeta|robloxplayerlauncher|\broblox\b)",
    re.IGNORECASE,
)
_BATTLEROYALE_RE = re.compile(
    r"(tslgame|\bpubg\b|fortnite|r5apex|apex\s*legends|warzone|\bcod\b|modern\s*warfare)",
    re.IGNORECASE,
)
_GTA_RE = re.compile(
    r"(gta5|gtav|grand\s*theft\s*auto|fivem|redm|rdr2|red\s*dead|watchdogs|watch_dogs|watch\s*dogs|minecraft)",
    re.IGNORECASE,
)
_RACING_RE = re.compile(
    r"(forza|needforspeed|need\s*for\s*speed|\bnfs\b|assetto|\bf1[\s_]*(?:20)?\d{2}\b|\bf1\b|dirt\s*rally|dirtrally|\bdirt\b|beamng|trackmania|iracing|thecrew)",
    re.IGNORECASE,
)
_FPS_RE = re.compile(
    r"(valorant|\bcs2\b|\bcsgo\b|counter[\s-]*strike|blackops|overwatch|\bdoom\b|\bhalo\b|rainbowsix|battlefield|destiny2|escapefromtarkov)",
    re.IGNORECASE,
)
_ACTION_RE = re.compile(
    r"(eldenring|elden\s*ring|sekiro|tekken|streetfighter|street\s*fighter|hollowknight|hollow\s*knight|\bhades\b|\bdmc\d*\b|devil\s*may\s*cry|darksouls|dark\s*souls|liesofp|blackmyth|wukong)",
    re.IGNORECASE,
)


def classify_game_process(process_name: str, window_title: str) -> str:
    """Classify a foreground process + window title into ``'roblox'``, ``'battleroyale'``, ``'gta'``, ``'racing'``, ``'fps'``, ``'action'``, or ``'desktop'``."""
    proc_clean = os.path.basename((process_name or "").strip()).lower()
    title_clean = (window_title or "").strip()

    if proc_clean in _DESKTOP_PROCESSES:
        return "desktop"

    haystack = f"{proc_clean} {title_clean}".strip()
    if not haystack:
        return "desktop"

    if _ROBLOX_RE.search(haystack):
        return "roblox"
    if _BATTLEROYALE_RE.search(haystack):
        return "battleroyale"
    if _GTA_RE.search(haystack):
        return "gta"
    if _RACING_RE.search(haystack):
        return "racing"
    if _FPS_RE.search(haystack):
        return "fps"
    if _ACTION_RE.search(haystack):
        return "action"
    return "desktop"


def _get_process_name_from_pid(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        import psutil
        return psutil.Process(pid).name()
    except Exception:
        pass

    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    return os.path.basename(buf.value)
            finally:
                kernel32.CloseHandle(handle)
    return ""


def detect_foreground_game() -> Dict[str, str]:
    """Detect the active foreground window's process, title, and game category."""
    if sys.platform != "win32":
        return {"process": "", "title": "", "category": "desktop"}

    hwnd = 0
    title = ""
    pid = 0

    try:
        import win32gui
        import win32process

        hwnd = int(win32gui.GetForegroundWindow() or 0)
        if hwnd:
            title = str(win32gui.GetWindowText(hwnd) or "")
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except Exception:
        try:
            user32 = ctypes.windll.user32
            hwnd = int(user32.GetForegroundWindow() or 0)
            if hwnd:
                length = int(user32.GetWindowTextLengthW(hwnd) or 0)
                buf = ctypes.create_unicode_buffer(max(1, length + 1))
                user32.GetWindowTextW(hwnd, buf, len(buf))
                title = buf.value
                pid_dw = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
                pid = int(pid_dw.value)
        except Exception:
            pass

    process = _get_process_name_from_pid(int(pid or 0))
    category = classify_game_process(process, title)
    return {
        "process": process,
        "title": title,
        "category": category,
    }


# ---------------------------------------------------------------------------
# Windows Text-Input Focus Detection (UIA + GUITHREADINFO + Cursor I-Beam)
# ---------------------------------------------------------------------------

GUI_CARETBLINKING = 0x00000001
CURSOR_SHOWING = 0x00000001
IDC_IBEAM = 32513

_CLSID_CUIAutomation = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_IUIAutomation = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"

UIA_ComboBoxControlTypeId = 50003
UIA_EditControlTypeId = 50004
UIA_DocumentControlTypeId = 50030
UIA_IsValuePatternAvailablePropertyId = 30043
UIA_ValueIsReadOnlyPropertyId = 30046
UIA_IsTextEditPatternAvailablePropertyId = 30149


class COM_GUID(ctypes.Structure):
    """Win32 COM GUID structure."""

    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class COM_VARIANT(ctypes.Structure):
    """Win32 COM VARIANT structure (24 bytes on 64-bit Windows)."""

    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("r1", ctypes.c_ushort),
        ("r2", ctypes.c_ushort),
        ("r3", ctypes.c_ushort),
        ("data", ctypes.c_ulonglong),
        ("data2", ctypes.c_ulonglong),
    ]


if ctypes.sizeof(ctypes.c_void_p) == 8:
    assert ctypes.sizeof(COM_VARIANT) == 24, f"Expected 64-bit COM_VARIANT size 24, got {ctypes.sizeof(COM_VARIANT)}"


class GUITHREADINFO(ctypes.Structure):
    """Win32 GUITHREADINFO structure for caret & focus inspection."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


class CURSORINFO(ctypes.Structure):
    """Win32 CURSORINFO structure for cursor visibility & I-beam inspection."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


_UIA_LOCAL = threading.local()
_OLE32 = ctypes.WinDLL("ole32", use_last_error=True) if sys.platform == "win32" else None
_OLEAUT32 = ctypes.WinDLL("oleaut32", use_last_error=True) if sys.platform == "win32" else None

_EDIT_CLASS_TOKENS = (
    "edit",
    "richedit",
    "scintilla",
    "textbox",
    "chrome_omniboxview",
    "searcheditbox",
    "qlineedit",
    "qtextedit",
    "qplaintextedit",
    "consolewindowclass",
)

_DOC_EDIT_CLASS_TOKENS = (
    "richedit",
    "scintilla",
    "notepad",
    "textbox",
)


def classify_text_input_signals(
    control_type: int,
    is_enabled: bool,
    is_password: bool,
    is_text_edit: bool,
    is_value_avail: bool,
    is_value_readonly: bool,
    class_name: str,
    gui_caret_active: bool,
    focus_class_name: str,
) -> Tuple[bool, str]:
    """Classify combined UIA and Win32 caret/class focus signals into ``(active, reason)``."""
    cls_str = str(class_name or "").strip()
    cls_low = cls_str.lower()
    fcls_low = str(focus_class_name or "").strip().lower()

    if is_enabled and is_password:
        return True, "uia_password"
    if is_enabled and int(control_type or 0) == UIA_EditControlTypeId and not (is_value_avail and is_value_readonly):
        return True, "uia_edit"
    if is_enabled and int(control_type or 0) == UIA_ComboBoxControlTypeId and is_value_avail and not is_value_readonly:
        return True, "uia_combobox_edit"
    if is_enabled and is_text_edit:
        return True, "uia_text_edit"
    if is_enabled and int(control_type or 0) == UIA_DocumentControlTypeId:
        if (is_value_avail and not is_value_readonly) or any(tok in cls_low for tok in _DOC_EDIT_CLASS_TOKENS):
            return True, "uia_document_edit"
    if gui_caret_active:
        return True, "gui_caret"

    if int(control_type or 0) != 0 and not is_enabled:
        return False, "none"
    if is_value_avail and is_value_readonly and not is_text_edit:
        return False, "none"

    for candidate in (fcls_low, cls_low if is_enabled else ""):
        if candidate and "textblock" not in candidate and any(tok in candidate for tok in _EDIT_CLASS_TOKENS):
            return True, "win32_edit_class"

    return False, "none"


def _vtable_call(obj_ptr: Any, index: int, restype: Any, *argtypes: Any) -> Any:
    vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])


def _get_thread_uia_pointer() -> Optional[ctypes.c_void_p]:
    """Lazily create and cache a per-thread IUIAutomation COM interface pointer."""
    if sys.platform != "win32" or _OLE32 is None:
        return None
    cached = getattr(_UIA_LOCAL, "uia_ptr", None)
    if cached is not None and getattr(cached, "value", None):
        return cached
    try:
        _OLE32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
        clsid = COM_GUID()
        iid = COM_GUID()
        _OLE32.CLSIDFromString(_CLSID_CUIAutomation, ctypes.byref(clsid))
        _OLE32.IIDFromString(_IID_IUIAutomation, ctypes.byref(iid))
        uia_ptr = ctypes.c_void_p()
        hr = int(_OLE32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(uia_ptr)))
        if hr == 0 and uia_ptr.value:
            _UIA_LOCAL.uia_ptr = uia_ptr
            return uia_ptr
    except Exception:
        pass
    return None


def _reset_thread_uia_pointer() -> None:
    cached = getattr(_UIA_LOCAL, "uia_ptr", None)
    _UIA_LOCAL.uia_ptr = None
    if cached is not None and getattr(cached, "value", None):
        try:
            _vtable_call(cached, 2, ctypes.c_ulong)(cached)
        except Exception:
            pass


def _read_uia_bool_prop(elem_ptr: ctypes.c_void_p, prop_id: int) -> bool:
    if _OLEAUT32 is None:
        return False
    variant = COM_VARIANT()
    try:
        hr = int(
            _vtable_call(
                elem_ptr,
                10,
                ctypes.c_long,
                ctypes.c_long,
                ctypes.POINTER(COM_VARIANT),
            )(elem_ptr, prop_id, ctypes.byref(variant))
        )
        if hr == 0 and variant.vt == 11:
            return (variant.data & 0xFFFF) != 0
    except Exception:
        pass
    finally:
        try:
            _OLEAUT32.VariantClear(ctypes.byref(variant))
        except Exception:
            pass
    return False


def _get_hwnd_class_name(hwnd: Any) -> str:
    if not hwnd or _USER32 is None:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        n = int(_USER32.GetClassNameW(hwnd, buf, len(buf)) or 0)
        return buf.value[:n] if n > 0 else ""
    except Exception:
        return ""


def detect_text_input_state() -> Dict[str, Any]:
    """Detect whether a Windows text input field or caret is currently focused."""
    default_state: Dict[str, Any] = {
        "active": False,
        "reason": "none",
        "control": "",
        "is_password": False,
        "cursor_ibeam": False,
        "focus_token": "",
    }
    if sys.platform != "win32" or _USER32 is None:
        return default_state

    attach_input_desktop(force=False)

    gui_caret_active = False
    focus_hwnd = 0
    focus_class_name = ""
    try:
        fg_hwnd = int(_USER32.GetForegroundWindow() or 0)
        tid = int(_USER32.GetWindowThreadProcessId(fg_hwnd, None) or 0) if fg_hwnd else 0
        gti = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        if _USER32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
            focus_hwnd = int(gti.hwndFocus or 0)
            if focus_hwnd:
                focus_class_name = _get_hwnd_class_name(gti.hwndFocus)
            has_caret_rect = (
                gti.rcCaret.bottom > gti.rcCaret.top
                or gti.rcCaret.right > gti.rcCaret.left
            )
            if gti.hwndCaret and (bool(gti.flags & GUI_CARETBLINKING) or has_caret_rect):
                gui_caret_active = True
    except Exception:
        pass

    cursor_ibeam = False
    try:
        ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
        if _USER32.GetCursorInfo(ctypes.byref(ci)):
            ibeam = _USER32.LoadCursorW(None, IDC_IBEAM)
            cursor_ibeam = bool((ci.flags & CURSOR_SHOWING) != 0 and ibeam and ci.hCursor == ibeam)
    except Exception:
        pass

    control_type = 0
    is_enabled = False
    is_password = False
    is_text_edit = False
    is_value_avail = False
    is_value_readonly = False
    class_name = ""

    uia_ptr = _get_thread_uia_pointer()
    if uia_ptr is not None and _OLEAUT32 is not None:
        elem_ptr = ctypes.c_void_p()
        try:
            hr = int(
                _vtable_call(
                    uia_ptr,
                    8,
                    ctypes.c_long,
                    ctypes.POINTER(ctypes.c_void_p),
                )(uia_ptr, ctypes.byref(elem_ptr))
            )
            if hr != 0:
                _reset_thread_uia_pointer()
            elif elem_ptr.value:
                ct = ctypes.c_long(0)
                en = ctypes.c_long(0)
                pw = ctypes.c_long(0)
                bstr = ctypes.c_void_p()
                try:
                    _vtable_call(elem_ptr, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_long))(elem_ptr, ctypes.byref(ct))
                    _vtable_call(elem_ptr, 28, ctypes.c_long, ctypes.POINTER(ctypes.c_long))(elem_ptr, ctypes.byref(en))
                    _vtable_call(elem_ptr, 35, ctypes.c_long, ctypes.POINTER(ctypes.c_long))(elem_ptr, ctypes.byref(pw))
                    control_type = int(ct.value)
                    is_enabled = bool(en.value)
                    is_password = bool(pw.value)

                    _vtable_call(elem_ptr, 30, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(elem_ptr, ctypes.byref(bstr))
                    if bstr.value:
                        class_name = ctypes.wstring_at(bstr.value)

                    is_text_edit = _read_uia_bool_prop(elem_ptr, UIA_IsTextEditPatternAvailablePropertyId)
                    is_value_avail = _read_uia_bool_prop(elem_ptr, UIA_IsValuePatternAvailablePropertyId)
                    is_value_readonly = _read_uia_bool_prop(elem_ptr, UIA_ValueIsReadOnlyPropertyId)
                finally:
                    if bstr.value:
                        try:
                            _OLEAUT32.SysFreeString(bstr)
                        except Exception:
                            pass
        except Exception:
            _reset_thread_uia_pointer()
        finally:
            if elem_ptr.value:
                try:
                    _vtable_call(elem_ptr, 2, ctypes.c_ulong)(elem_ptr)
                except Exception:
                    pass

    active, reason = classify_text_input_signals(
        control_type=control_type,
        is_enabled=is_enabled,
        is_password=is_password,
        is_text_edit=is_text_edit,
        is_value_avail=is_value_avail,
        is_value_readonly=is_value_readonly,
        class_name=class_name,
        gui_caret_active=gui_caret_active,
        focus_class_name=focus_class_name,
    )
    control_label = class_name or focus_class_name or (f"UIA:{control_type}" if control_type else "")
    focus_token = f"{control_type}:{class_name}:{focus_hwnd}:{focus_class_name}:{int(gui_caret_active)}:{reason}"
    return {
        "active": bool(active),
        "reason": reason,
        "control": str(control_label),
        "is_password": bool(is_password),
        "cursor_ibeam": bool(cursor_ibeam),
        "focus_token": focus_token,
    }
