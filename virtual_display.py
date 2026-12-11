"""Pure-ctypes Windows Virtual Display (IDD) & safe display mode manager for Deskline."""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

logger = logging.getLogger("Deskline.VirtualDisplay")

CCHDEVICENAME = 32
CCHFORMNAME = 32

DISPLAY_DEVICE_ATTACHED_TO_DESKTOP = 0x00000001
DISPLAY_DEVICE_PRIMARY_DEVICE = 0x00000004

ENUM_CURRENT_SETTINGS = 0xFFFFFFFF
ENUM_REGISTRY_SETTINGS = 0xFFFFFFFE

CDS_UPDATEREGISTRY = 0x00000001  # Never used by Deskline (temporary switches only)
CDS_TEST = 0x00000002
DISP_CHANGE_SUCCESSFUL = 0

DM_BITSPERPEL = 0x00040000
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
DM_DISPLAYFLAGS = 0x00200000
DM_DISPLAYFREQUENCY = 0x00400000

PRESETS: Tuple[str, ...] = ("1080p144", "4k120", "4k144", "match_client", "restore")
PRESET_SPECS: Dict[str, Tuple[int, int, int]] = {
    "1080p144": (1920, 1080, 144),
    "4k120": (3840, 2160, 120),
    "4k144": (3840, 2160, 144),
}

_DISPLAY_CLASS_REG_PATH = (
    r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
)
_ROOT_DISPLAY_REG_PATH = r"SYSTEM\CurrentControlSet\Enum\ROOT\DISPLAY"

_IDD_PATTERN = re.compile(
    r"\bidd\b|iddsampledriver|indirect\s*display|virtual\s*display|virtual\s*monitor|parsec|amyuni|mttvdd",
    re.IGNORECASE,
)


class DISPLAY_DEVICEW(ctypes.Structure):
    """Win32 DISPLAY_DEVICEW structure (840 bytes)."""

    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * CCHDEVICENAME),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


class POINTL(ctypes.Structure):
    """Win32 POINTL structure (8 bytes)."""

    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class _DEVMODE_PRINTER_STRUCT(ctypes.Structure):
    _fields_ = [
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short),
        ("dmPrintQuality", ctypes.c_short),
    ]


class _DEVMODE_DISPLAY_STRUCT(ctypes.Structure):
    _fields_ = [
        ("dmPosition", POINTL),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
    ]


class _DEVMODE_UNION1(ctypes.Union):
    _fields_ = [
        ("printer", _DEVMODE_PRINTER_STRUCT),
        ("display", _DEVMODE_DISPLAY_STRUCT),
    ]


class _DEVMODE_UNION2(ctypes.Union):
    _fields_ = [
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmNup", wintypes.DWORD),
    ]


class DEVMODEW(ctypes.Structure):
    """Win32 DEVMODEW structure (220 bytes)."""

    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * CCHDEVICENAME),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("u1", _DEVMODE_UNION1),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * CCHFORMNAME),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("u2", _DEVMODE_UNION2),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


assert ctypes.sizeof(DISPLAY_DEVICEW) == 840, f"Expected DISPLAY_DEVICEW=840, got {ctypes.sizeof(DISPLAY_DEVICEW)}"
assert ctypes.sizeof(DEVMODEW) == 220, f"Expected DEVMODEW=220, got {ctypes.sizeof(DEVMODEW)}"

_USER32: Any = None
if sys.platform == "win32":
    try:
        # Use a private WinDLL handle so argtypes never clobber third-party libraries (e.g. dxcam)
        _u32 = ctypes.WinDLL("user32")
        _u32.EnumDisplayDevicesW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(DISPLAY_DEVICEW),
            wintypes.DWORD,
        ]
        _u32.EnumDisplayDevicesW.restype = wintypes.BOOL

        _u32.EnumDisplaySettingsExW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(DEVMODEW),
            wintypes.DWORD,
        ]
        _u32.EnumDisplaySettingsExW.restype = wintypes.BOOL

        _u32.ChangeDisplaySettingsExW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(DEVMODEW),
            wintypes.HWND,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        _u32.ChangeDisplaySettingsExW.restype = ctypes.c_long
        _USER32 = _u32
    except Exception as exc:  # pragma: no cover
        logger.debug("Failed to initialize user32 display bindings: %s", exc)
        _USER32 = None


def _is_idd_text(text: str) -> bool:
    return bool(text and _IDD_PATTERN.search(text))


def _clamp_even_dimensions(width: int, height: int) -> Tuple[int, int]:
    w = max(320, min(3840, int(width)))
    h = max(240, min(2160, int(height)))
    w -= w % 2
    h -= h % 2
    return max(320, w), max(240, h)


def _clamp_fps(fps: int, default_fps: int = 60) -> int:
    try:
        val = int(fps)
    except Exception:
        val = 0
    if val <= 0:
        val = int(default_fps) if int(default_fps) > 0 else 60
    return max(30, min(240, val))


def _default_state_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    deskline_path = os.path.join(base, "Deskline", "display_restore.json")
    legacy_path = os.path.join(base, "OpenDesk", "display_restore.json")
    if (not os.path.exists(deskline_path)) and os.path.exists(legacy_path):
        try:
            os.makedirs(os.path.dirname(deskline_path), exist_ok=True)
            import shutil
            shutil.copy2(legacy_path, deskline_path)
        except Exception:
            return legacy_path
    return deskline_path


def _empty_display_dict() -> Dict[str, Any]:
    return {
        "device_name": "",
        "device_string": "",
        "is_primary": False,
        "is_idd": False,
        "active_width": 0,
        "active_height": 0,
        "active_hz": 0,
        "max_width": 0,
        "max_height": 0,
        "max_hz": 0,
        "mode_count": 0,
    }


class Win32DisplayAPI:
    """Pure-ctypes Win32 display enumeration, driver inspection, and temporary mode switcher."""

    def __init__(self, user32_lib: Any = None) -> None:
        self._user32 = user32_lib if user32_lib is not None else _USER32

    def enum_displays(self) -> List[Dict[str, Any]]:
        """Enumerate display adapters and their active/supported modes via pure ctypes."""
        if sys.platform != "win32" or self._user32 is None:
            return []

        displays: List[Dict[str, Any]] = []
        idx = 0
        while idx < 64:
            dd = DISPLAY_DEVICEW()
            dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
            if not self._user32.EnumDisplayDevicesW(None, idx, ctypes.byref(dd), 0):
                break
            idx += 1

            dev_name = str(dd.DeviceName or "").strip()
            dev_str = str(dd.DeviceString or "").strip()
            dev_id = str(dd.DeviceID or "").strip()
            if not dev_name:
                continue

            flags = int(dd.StateFlags)
            is_attached = bool(flags & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP)
            is_primary = bool(flags & DISPLAY_DEVICE_PRIMARY_DEVICE)

            # Inspect attached monitor child string/ID for additional IDD clues.
            mon_str = ""
            mon_id = ""
            mon_dd = DISPLAY_DEVICEW()
            mon_dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
            if self._user32.EnumDisplayDevicesW(dev_name, 0, ctypes.byref(mon_dd), 0):
                mon_str = str(mon_dd.DeviceString or "").strip()
                mon_id = str(mon_dd.DeviceID or "").strip()

            is_idd = any(_is_idd_text(s) for s in (dev_str, dev_id, mon_str, mon_id))

            active_w = 0
            active_h = 0
            active_hz = 0
            if is_attached:
                cur_dm = DEVMODEW()
                cur_dm.dmSize = ctypes.sizeof(DEVMODEW)
                if self._user32.EnumDisplaySettingsExW(dev_name, ENUM_CURRENT_SETTINGS, ctypes.byref(cur_dm), 0):
                    active_w = int(cur_dm.dmPelsWidth)
                    active_h = int(cur_dm.dmPelsHeight)
                    active_hz = int(cur_dm.dmDisplayFrequency)

            max_w = active_w
            max_h = active_h
            max_hz = active_hz
            mode_count = 0
            m_idx = 0
            while m_idx < 2048:
                mode_dm = DEVMODEW()
                mode_dm.dmSize = ctypes.sizeof(DEVMODEW)
                if not self._user32.EnumDisplaySettingsExW(dev_name, m_idx, ctypes.byref(mode_dm), 0):
                    break
                m_idx += 1
                mode_count += 1
                mw = int(mode_dm.dmPelsWidth)
                mh = int(mode_dm.dmPelsHeight)
                mhz = int(mode_dm.dmDisplayFrequency)
                if (mw * mh, mw, mh) > (max_w * max_h, max_w, max_h):
                    max_w, max_h = mw, mh
                if mhz > max_hz:
                    max_hz = mhz

            displays.append(
                {
                    "device_name": dev_name,
                    "device_string": dev_str or mon_str,
                    "is_primary": is_primary,
                    "is_idd": is_idd,
                    "active_width": active_w,
                    "active_height": active_h,
                    "active_hz": active_hz,
                    "max_width": max_w,
                    "max_height": max_h,
                    "max_hz": max_hz,
                    "mode_count": mode_count,
                }
            )

        return displays

    def scan_idd_drivers(self) -> List[str]:
        """Safely detect installed IDD / Virtual Display PnP drivers via Windows Registry."""
        if sys.platform != "win32" or winreg is None:
            return []

        found: List[str] = []
        seen: set[str] = set()

        def _add(label: str) -> None:
            clean = str(label or "").strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                found.append(clean)

        # 1. PnP Display Adapter class registry entries
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS_REG_PATH) as cls_key:
                sub_idx = 0
                while sub_idx < 256:
                    try:
                        sub_name = winreg.EnumKey(cls_key, sub_idx)
                    except OSError:
                        break
                    sub_idx += 1
                    if not sub_name.isdigit():
                        continue
                    try:
                        with winreg.OpenKey(cls_key, sub_name) as dev_key:
                            desc = ""
                            provider = ""
                            match_id = ""
                            for val_name, attr in (
                                ("DriverDesc", "desc"),
                                ("ProviderName", "provider"),
                                ("MatchingDeviceId", "match_id"),
                            ):
                                try:
                                    val, _ = winreg.QueryValueEx(dev_key, val_name)
                                    if attr == "desc":
                                        desc = str(val or "")
                                    elif attr == "provider":
                                        provider = str(val or "")
                                    else:
                                        match_id = str(val or "")
                                except OSError:
                                    pass
                            if any(_is_idd_text(x) for x in (desc, provider, match_id)):
                                _add(desc or match_id or provider)
                    except OSError:
                        continue
        except OSError:
            pass

        # 2. Root-enumerated virtual display devices (e.g. ROOT\DISPLAY\0000)
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _ROOT_DISPLAY_REG_PATH) as root_key:
                inst_idx = 0
                while inst_idx < 64:
                    try:
                        inst_name = winreg.EnumKey(root_key, inst_idx)
                    except OSError:
                        break
                    inst_idx += 1
                    try:
                        with winreg.OpenKey(root_key, inst_name) as inst_key:
                            desc = ""
                            for vn in ("DeviceDesc", "FriendlyName", "Driver"):
                                try:
                                    val, _ = winreg.QueryValueEx(inst_key, vn)
                                    if val:
                                        desc = str(val).split(";")[-1]
                                        break
                                except OSError:
                                    pass
                            if _is_idd_text(desc) or desc:
                                _add(desc or f"ROOT\\DISPLAY\\{inst_name}")
                    except OSError:
                        continue
        except OSError:
            pass

        return found

    def get_current_mode(self, device_name: str) -> Optional[Dict[str, Any]]:
        """Read current active DEVMODEW settings for ``device_name``."""
        if sys.platform != "win32" or self._user32 is None:
            return None
        dev = str(device_name or "").strip() or None
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        if not self._user32.EnumDisplaySettingsExW(dev, ENUM_CURRENT_SETTINGS, ctypes.byref(dm), 0):
            return None
        return {
            "device_name": str(device_name or ""),
            "width": int(dm.dmPelsWidth),
            "height": int(dm.dmPelsHeight),
            "refresh_hz": int(dm.dmDisplayFrequency),
            "bits_per_pel": int(dm.dmBitsPerPel) or 32,
        }

    def _build_devmode(
        self,
        device_name: str,
        width: int,
        height: int,
        refresh_hz: int,
        bits_per_pel: int = 32,
    ) -> DEVMODEW:
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        dev = str(device_name or "").strip() or None
        self._user32.EnumDisplaySettingsExW(dev, ENUM_CURRENT_SETTINGS, ctypes.byref(dm), 0)
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        dm.dmPelsWidth = max(320, int(width))
        dm.dmPelsHeight = max(240, int(height))
        dm.dmDisplayFrequency = max(24, int(refresh_hz))
        bpp = int(bits_per_pel) if int(bits_per_pel) > 0 else (int(dm.dmBitsPerPel) or 32)
        dm.dmBitsPerPel = bpp
        dm.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY | DM_BITSPERPEL
        return dm

    def test_display_mode(
        self,
        device_name: str,
        width: int,
        height: int,
        refresh_hz: int,
        bits_per_pel: int = 32,
    ) -> int:
        """Validate mode with ChangeDisplaySettingsExW(..., CDS_TEST=2, None) without altering display."""
        if sys.platform != "win32" or self._user32 is None:
            return -1
        dm = self._build_devmode(device_name, width, height, refresh_hz, bits_per_pel)
        dev = str(device_name or "").strip() or None
        return int(self._user32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm), None, CDS_TEST, None))

    def set_display_mode(
        self,
        device_name: str,
        width: int,
        height: int,
        refresh_hz: int,
        bits_per_pel: int = 32,
    ) -> int:
        """Apply temporary OS display mode with dwFlags=0 (never writes registry)."""
        if sys.platform != "win32" or self._user32 is None:
            return -1
        dm = self._build_devmode(device_name, width, height, refresh_hz, bits_per_pel)
        dev = str(device_name or "").strip() or None
        return int(self._user32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm), None, 0, None))


class VirtualDisplayManager:
    """Thread-safe Virtual Display (IDD) & safe temporary OS mode manager with crash restore."""

    def __init__(self, api: Any = None, state_path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self._api = api if api is not None else Win32DisplayAPI()
        self._state_path = os.path.abspath(state_path) if state_path else _default_state_path()
        self._mode_overridden: bool = False
        self._saved_original_mode: Optional[Dict[str, Any]] = None
        self._stream_viewport_override: Optional[Dict[str, int]] = None
        self._atexit_registered: bool = False
        self._load_state_readonly()

    def _load_state_readonly(self) -> None:
        """Load persisted restore state without touching any OS display settings."""
        if not os.path.exists(self._state_path):
            return
        try:
            with open(self._state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data.get("mode_overridden") and isinstance(data.get("saved_original_mode"), dict):
                self._mode_overridden = True
                self._saved_original_mode = dict(data["saved_original_mode"])
        except Exception as exc:
            logger.debug("Could not load display restore state: %s", exc)

    def _save_state_file(self, saved_original_mode: Dict[str, Any], target_mode: Optional[Dict[str, Any]] = None) -> None:
        os.makedirs(os.path.dirname(self._state_path), exist_ok=True)
        payload = {
            "version": 1,
            "pid": os.getpid(),
            "saved_at": time.time(),
            "mode_overridden": True,
            "saved_original_mode": dict(saved_original_mode),
            "target_mode": dict(target_mode) if target_mode else None,
        }
        tmp_path = f"{self._state_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp_path, self._state_path)

    def _clear_state_file(self) -> None:
        try:
            if os.path.exists(self._state_path):
                os.remove(self._state_path)
        except Exception as exc:
            logger.debug("Failed to clear display restore state file: %s", exc)

    def _ensure_atexit_registered(self) -> None:
        if not self._atexit_registered:
            self._atexit_registered = True
            atexit.register(self._atexit_restore_hook)

    def _atexit_restore_hook(self) -> None:
        try:
            with self._lock:
                if self._mode_overridden and self._saved_original_mode is not None:
                    self.restore_original_mode()
        except Exception:
            pass

    def _collect_status_locked(self) -> Dict[str, Any]:
        try:
            displays = list(self._api.enum_displays() or [])
        except Exception as exc:
            logger.debug("enum_displays failed: %s", exc)
            displays = []

        try:
            reg_drivers = list(self._api.scan_idd_drivers() or [])
        except Exception as exc:
            logger.debug("scan_idd_drivers failed: %s", exc)
            reg_drivers = []

        idd_drivers: List[str] = []
        seen_drv: set[str] = set()

        def _add_driver(name: str) -> None:
            clean = str(name or "").strip()
            if clean and clean.lower() not in seen_drv:
                seen_drv.add(clean.lower())
                idd_drivers.append(clean)

        for drv in reg_drivers:
            _add_driver(drv)

        idd_display_name = ""
        for disp in displays:
            if disp.get("is_idd"):
                _add_driver(str(disp.get("device_string") or disp.get("device_name") or "Indirect Display"))
                if not idd_display_name:
                    idd_display_name = str(disp.get("device_name") or "")

        idd_installed = bool(idd_drivers or idd_display_name)
        active_display = _empty_display_dict()
        for disp in displays:
            if disp.get("is_primary") and int(disp.get("active_width", 0) or 0) > 0:
                active_display = dict(disp)
                break
        if not active_display.get("device_name"):
            for disp in displays:
                if int(disp.get("active_width", 0) or 0) > 0:
                    active_display = dict(disp)
                    break
        if not active_display.get("device_name") and displays:
            active_display = dict(displays[0])

        if idd_installed:
            install_hint = (
                f"Virtual Display (IDD) detected: {', '.join(idd_drivers)}."
                if idd_drivers
                else "Virtual Display (IDD) active."
            )
        else:
            install_hint = (
                "No Virtual Display (IDD) detected. Optional: install Parsec VDD or IddSampleDriver "
                "for native 4K/144Hz virtual monitor switching; stream viewport scaling works automatically."
            )

        return {
            "platform": sys.platform,
            "idd_installed": idd_installed,
            "idd_drivers": idd_drivers,
            "idd_display_name": idd_display_name,
            "install_hint": install_hint,
            "displays": [dict(d) for d in displays],
            "active_display": active_display,
            "mode_overridden": bool(self._mode_overridden),
            "saved_original_mode": dict(self._saved_original_mode) if self._saved_original_mode else None,
            "stream_viewport_override": (
                dict(self._stream_viewport_override) if self._stream_viewport_override else None
            ),
            "presets": list(PRESETS),
        }

    def get_status(self) -> Dict[str, Any]:
        """Inspect displays and IDD drivers safely without modifying any display mode."""
        with self._lock:
            return self._collect_status_locked()

    def _select_target_display(self, status: Dict[str, Any], requested_device: str) -> Optional[Dict[str, Any]]:
        displays = status.get("displays") or []
        req = str(requested_device or "").strip()
        if req:
            for d in displays:
                if str(d.get("device_name") or "").lower() == req.lower():
                    return d
            return {"device_name": req, "active_width": 0, "active_height": 0, "active_hz": 0, "is_idd": False}

        # Prefer an attached IDD display when available, else the active/primary display.
        for d in displays:
            if d.get("is_idd") and int(d.get("active_width", 0) or 0) > 0:
                return d
        active = status.get("active_display") or {}
        if active.get("device_name"):
            return active
        return displays[0] if displays else None

    def apply_preset(
        self,
        preset: str,
        width: int = 0,
        height: int = 0,
        refresh_hz: int = 0,
        device_name: str = "",
    ) -> Dict[str, Any]:
        """Apply a display preset (testing with CDS_TEST first, falling back cleanly to stream scaling)."""
        norm_preset = str(preset or "").strip().lower()
        if norm_preset == "restore":
            return self.restore_original_mode()

        with self._lock:
            status_before = self._collect_status_locked()
            if norm_preset not in PRESET_SPECS and norm_preset != "match_client":
                return {
                    "ok": False,
                    "preset": norm_preset,
                    "os_mode_switched": False,
                    "applied_via": "none",
                    "idd_installed": status_before["idd_installed"],
                    "message": f"Unsupported display preset: {preset}",
                    "status": status_before,
                }

            active = status_before.get("active_display") or _empty_display_dict()
            active_w = int(active.get("active_width", 0) or 0) or 1920
            active_h = int(active.get("active_height", 0) or 0) or 1080
            active_hz = int(active.get("active_hz", 0) or 0) or 60

            if norm_preset in PRESET_SPECS:
                raw_w, raw_h, raw_hz = PRESET_SPECS[norm_preset]
                even_w, even_h = _clamp_even_dimensions(raw_w, raw_h)
                target_fps = _clamp_fps(raw_hz, default_fps=raw_hz)
            else:
                req_w = int(width) if int(width or 0) > 0 else active_w
                req_h = int(height) if int(height or 0) > 0 else active_h
                even_w, even_h = _clamp_even_dimensions(req_w, req_h)
                target_fps = _clamp_fps(refresh_hz, default_fps=active_hz)

            target_disp = self._select_target_display(status_before, device_name)
            target_dev = str((target_disp or {}).get("device_name") or "")

            # Snapshot original mode before any OS switch; never overwrite an earlier original snapshot.
            orig_mode: Optional[Dict[str, Any]] = (
                dict(self._saved_original_mode) if (self._mode_overridden and self._saved_original_mode) else None
            )
            if orig_mode is None and target_dev:
                try:
                    cur = self._api.get_current_mode(target_dev)
                except Exception:
                    cur = None
                if isinstance(cur, dict) and int(cur.get("width", 0) or 0) > 0:
                    orig_mode = cur
                elif target_disp and int(target_disp.get("active_width", 0) or 0) > 0:
                    orig_mode = {
                        "device_name": target_dev,
                        "width": int(target_disp["active_width"]),
                        "height": int(target_disp["active_height"]),
                        "refresh_hz": int(target_disp.get("active_hz", 60) or 60),
                        "bits_per_pel": 32,
                    }

            bits_per_pel = int((orig_mode or {}).get("bits_per_pel", 32) or 32)
            cds_test_rc = -1
            if target_dev:
                try:
                    cds_test_rc = int(
                        self._api.test_display_mode(target_dev, even_w, even_h, target_fps, bits_per_pel)
                    )
                except Exception as exc:
                    logger.debug("CDS_TEST raised for %s: %s", target_dev, exc)
                    cds_test_rc = -1

            if cds_test_rc == DISP_CHANGE_SUCCESSFUL and orig_mode is not None:
                had_prior_override = bool(self._mode_overridden)
                try:
                    self._save_state_file(
                        orig_mode,
                        {
                            "device_name": target_dev,
                            "width": even_w,
                            "height": even_h,
                            "refresh_hz": target_fps,
                        },
                    )
                    self._ensure_atexit_registered()
                    apply_rc = int(
                        self._api.set_display_mode(target_dev, even_w, even_h, target_fps, bits_per_pel)
                    )
                except Exception as exc:
                    logger.warning("Temporary OS mode switch failed for %s: %s", target_dev, exc)
                    apply_rc = -1

                if apply_rc == DISP_CHANGE_SUCCESSFUL:
                    self._mode_overridden = True
                    self._saved_original_mode = dict(orig_mode)
                    self._stream_viewport_override = None
                    status_after = self._collect_status_locked()
                    return {
                        "ok": True,
                        "preset": norm_preset,
                        "os_mode_switched": True,
                        "applied_via": "os_display_mode",
                        "device_name": target_dev,
                        "width": even_w,
                        "height": even_h,
                        "fps": target_fps,
                        "idd_installed": status_after["idd_installed"],
                        "message": f"Switched {target_dev} temporarily to {even_w}x{even_h}@{target_fps}Hz.",
                        "status": status_after,
                    }

                if not had_prior_override:
                    self._clear_state_file()

            # CDS_TEST != 0 or live switch declined: fall back cleanly to stream viewport scaling.
            override = {"width": even_w, "height": even_h, "fps": target_fps}
            self._stream_viewport_override = dict(override)
            status_after = self._collect_status_locked()
            msg = (
                f"Physical display kept untouched (CDS_TEST={cds_test_rc}); "
                f"applied stream viewport match {even_w}x{even_h}@{target_fps}Hz."
            )
            return {
                "ok": True,
                "preset": norm_preset,
                "os_mode_switched": False,
                "applied_via": "stream_viewport_match",
                "stream_override": dict(override),
                "idd_installed": status_after["idd_installed"],
                "message": msg,
                "status": status_after,
            }

    def restore_original_mode(self) -> Dict[str, Any]:
        """Restore saved original OS display mode (if overridden) and clear viewport overrides."""
        with self._lock:
            os_restored = False
            if self._mode_overridden and isinstance(self._saved_original_mode, dict):
                orig = self._saved_original_mode
                dev = str(orig.get("device_name") or "")
                w = int(orig.get("width", 0) or 0)
                h = int(orig.get("height", 0) or 0)
                hz = int(orig.get("refresh_hz", 60) or 60)
                bpp = int(orig.get("bits_per_pel", 32) or 32)
                if dev and w > 0 and h > 0:
                    try:
                        rc = int(self._api.set_display_mode(dev, w, h, hz, bpp))
                        os_restored = rc == DISP_CHANGE_SUCCESSFUL
                    except Exception as exc:
                        logger.warning("Failed to restore display mode on %s: %s", dev, exc)

            self._mode_overridden = False
            self._saved_original_mode = None
            self._stream_viewport_override = None
            self._clear_state_file()
            status_after = self._collect_status_locked()
            return {
                "ok": True,
                "preset": "restore",
                "restored": True,
                "os_mode_restored": os_restored,
                "message": "Display mode restored to original state.",
                "status": status_after,
            }

    def restore_on_disconnect(self) -> Dict[str, Any]:
        """Restore original display mode and clear overrides when remote session disconnects."""
        return self.restore_original_mode()

    def recover_from_crash_if_needed(self) -> bool:
        """Restore original OS display mode on startup if a prior session crashed mid-override."""
        with self._lock:
            if not os.path.exists(self._state_path):
                return False
            try:
                with open(self._state_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                self._clear_state_file()
                return False

            if not isinstance(data, dict) or not data.get("mode_overridden"):
                self._clear_state_file()
                return False

            orig = data.get("saved_original_mode")
            if not isinstance(orig, dict):
                self._clear_state_file()
                return False

            dev = str(orig.get("device_name") or "")
            w = int(orig.get("width", 0) or 0)
            h = int(orig.get("height", 0) or 0)
            hz = int(orig.get("refresh_hz", 60) or 60)
            bpp = int(orig.get("bits_per_pel", 32) or 32)

            recovered = False
            if dev and w > 0 and h > 0:
                try:
                    cur = self._api.get_current_mode(dev)
                except Exception:
                    cur = None
                needs_restore = (
                    cur is None
                    or int(cur.get("width", 0) or 0) != w
                    or int(cur.get("height", 0) or 0) != h
                    or int(cur.get("refresh_hz", 0) or 0) != hz
                )
                if needs_restore:
                    try:
                        self._api.set_display_mode(dev, w, h, hz, bpp)
                    except Exception as exc:
                        logger.warning("Crash recovery mode restore failed on %s: %s", dev, exc)
                recovered = True

            self._mode_overridden = False
            self._saved_original_mode = None
            self._stream_viewport_override = None
            self._clear_state_file()
            return recovered


_MANAGER_LOCK = threading.Lock()
_MANAGER_SINGLETON: Optional[VirtualDisplayManager] = None


def get_manager() -> VirtualDisplayManager:
    """Return the process-wide ``VirtualDisplayManager`` singleton."""
    global _MANAGER_SINGLETON
    with _MANAGER_LOCK:
        if _MANAGER_SINGLETON is None:
            _MANAGER_SINGLETON = VirtualDisplayManager()
        return _MANAGER_SINGLETON
