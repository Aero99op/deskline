#!/usr/bin/env python3
"""
Deskline - Enterprise Ultra-Low-Latency Remote Desktop & Mobile Gaming Engine (Windows, macOS, Linux, Mobile)
Features:
1. Multi-OS Desktop Host (Windows, macOS Darwin, Linux):
   - Platform-aware key mapping (Command/Option on macOS vs Win/Alt on Windows/Linux)
   - High-DPI scaling calibration on Windows & retina display handling on macOS
2. Mobile & Tablet Client Support (Android, iOS, iPadOS):
   - Full touch gesture engine & multi-touch game controller overlays:
     * Single Tap: Left Click
     * Touch & Drag: Cursor Move / Drag & Drop
     * Long Press (450ms): Right Click with haptic feedback
     * Two-Finger Drag: Smooth Vertical Scrolling
   - Mobile Soft Keyboard Bridge & 1:1 Virtual Laptop Keyboard
   - Auto-detection for text inputs & per-game touch overlays
3. Persistent 12-Digit Deskline Pairing & Private Share Links:
   - Zero-config UDP LAN discovery on port 8766 + Global Rendezvous
   - Persistent 12-digit machine ID (`XXX XXX XXX XXX`) + ISO QR codes
4. Real-Time WASAPI System Audio, WebCodecs GPU Streaming & Active Session Controls:
   - Host & client mute toggles, View-Only policy enforcement, one-click session disconnect
   - Optional Security PIN Protection & Host Approval prompts
"""

import argparse
import asyncio
import atexit
import concurrent.futures
import ctypes
import functools
import hmac
import inspect
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from urllib.parse import urlparse
import uuid
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# Track server process boot time for telemetry & uptime metrics
SERVER_START_TIME = time.time()

# Windowed GUI Runtime Safety: Guard stdout & stderr against NoneType write errors in GUI mode
if sys.stdout is None:
    try:
        sys.stdout = open(os.devnull, "w")
    except Exception:
        pass
if sys.stderr is None:
    try:
        sys.stderr = open(os.devnull, "w")
    except Exception:
        pass

import aiohttp
import cv2
import fractions
import mss
import numpy as np
import psutil
import pyautogui
from aiohttp import WSMsgType, web

import av
from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCDataChannel,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
    VideoStreamTrack,
)

HOST_OS = sys.platform  # 'win32', 'darwin', or 'linux'

# Windows High-DPI Awareness (Per-Monitor V2 with legacy fallback)
if HOST_OS == "win32":
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception as e:
            print(f"[WARN] Failed to set Windows DPI awareness: {e}")
elif HOST_OS == "darwin":
    logger = logging.getLogger("Deskline")
    logger.info("macOS detected. Ensure Terminal/Python has Screen Recording & Accessibility permissions.")


def is_running_as_admin() -> bool:
    """Return True if the host process runs with Administrator elevation (bypasses Windows UIPI)."""
    if HOST_OS != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def request_admin_elevation(extra_args: Optional[List[str]] = None) -> dict:
    """Prompt UAC to relaunch Deskline elevated so touch/input works inside restricted Admin windows."""
    if HOST_OS != "win32":
        return {"status": "unsupported", "is_admin": False}
    if is_running_as_admin():
        return {"status": "ok", "already_admin": True, "is_admin": True, "relaunching": False}

    try:
        raw_argv = [str(a) for a in sys.argv[1:] if a != "--elevated-relaunch"]
        if extra_args:
            for a in extra_args:
                if a not in raw_argv:
                    raw_argv.append(str(a))
        raw_argv.append("--elevated-relaunch")

        if getattr(sys, "frozen", False):
            exe = os.path.abspath(sys.executable)
            args_list = raw_argv
        else:
            exe = os.path.abspath(sys.executable)
            args_list = [os.path.abspath(__file__)] + raw_argv

        param_str = subprocess.list2cmdline(args_list)
        ret = int(ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, param_str, os.getcwd(), 1))
        if ret > 32:
            SERVER_STATE["relaunching_admin"] = True
            return {"status": "ok", "already_admin": False, "relaunching": True}
        return {
            "status": "cancelled",
            "already_admin": False,
            "relaunching": False,
            "error": "UAC elevation was declined or unavailable.",
        }
    except Exception as e:
        return {"status": "error", "already_admin": False, "relaunching": False, "error": str(e)}

# PyAutoGUI Safety Settings
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.001

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("Deskline")

UDP_DISCOVERY_PORT = 8766

# Peer discovery registry: {clean_id: {"ip": ip, "port": port, "last_seen": timestamp}}
PEER_REGISTRY: Dict[str, dict] = {}

connected_clients: Set[web.WebSocketResponse] = set()
authenticated_clients: Set[web.WebSocketResponse] = set()

# WebRTC P2P session registry & uncompressed frame buffer for WebRTC video track
WEBRTC_PEER_CONNECTIONS: Set[RTCPeerConnection] = set()
WEBCODECS_WEBRTC_PEERS: Set[RTCPeerConnection] = set()
PYTHON_WEBRTC_PEERS: Set[RTCPeerConnection] = set()
OPEN_CONTROL_CHANNELS: Set[RTCDataChannel] = set()
AUTHENTICATED_CONTROL_CHANNELS: Set[RTCDataChannel] = set()
WEBCODECS_WS_CLIENTS: Set[web.WebSocketResponse] = set()
WS_CLIENT_SENT_SEQ: Dict[web.WebSocketResponse, int] = {}
WS_CLIENT_ACK_SEQ: Dict[web.WebSocketResponse, int] = {}
WS_CLIENT_ACK_TS: Dict[web.WebSocketResponse, float] = {}

# Thread-safe registry of currently authenticated active viewer sessions (WebRTC & WebSocket)
ACTIVE_SESSIONS: Dict[str, dict] = {}
ACTIVE_SESSIONS_LOCK = threading.Lock()

LATEST_RAW_FRAME: Optional[np.ndarray] = None
LATEST_FRAME_LOCK = threading.Lock()
LOCAL_GUI_PREVIEW_ACTIVE: bool = False
NATIVE_GUI_BRIDGE = None

# Persistent single-thread capture executor for DXGI COM thread affinity
_CAPTURE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="DesklineCapture",
)
_WEBRTC_PATCH_LOCK = threading.Lock()
_WEBRTC_PATCHED = False
_SIDECAR_RECONFIG_LOCK = threading.Lock()
_PENDING_SIDECAR_CFG: Optional[Dict[str, Any]] = None
_ADAPTIVE_DOWNSCALE_UNTIL = 0.0
_ROLLING_FRAME_INTERVAL_MS = 16.7

# Signals when aiohttp site has bound and SERVER_STATE["port"] / ["lan_ip"] are ready
SERVER_READY_EVENT = threading.Event()


def get_client_ip(request: web.Request) -> str:
    """Resolve true client IP honoring Cloudflare / reverse proxy forwarding headers."""
    cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        first_ip = xff.split(",")[0].strip()
        if first_ip:
            return first_ip
    return (request.remote or "unknown").strip() or "unknown"


def is_local_host_request(request: web.Request) -> bool:
    """
    Return True ONLY when a request originates directly from loopback on the local host,
    with no Cloudflare/proxy forwarding headers and a local Origin (if Origin is provided).
    """
    remote = (request.remote or "").strip()
    if remote not in ("127.0.0.1", "::1"):
        return False
    for proxy_hdr in ("CF-Connecting-IP", "CF-Ray", "X-Forwarded-For"):
        if request.headers.get(proxy_hdr):
            return False
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        try:
            parsed_host = (urlparse(origin).hostname or "").lower()
            if parsed_host not in ("127.0.0.1", "localhost", "::1"):
                return False
        except Exception:
            return False
    return True

# Server runtime state
SERVER_STATE = {
    "numeric_id": "000000000000",
    "host_os": HOST_OS,
    "host": "0.0.0.0",
    "port": 0,
    "lan_ip": "",
    "lan_ips": [],
    "pin": "",
    "quality": 78,
    "scale": 1.00,
    "quality_preset": "game",
    "wan_url": "",
    "wan_active": False,
    "wan_state": "disabled",
    "firewall_allowed": False,
    "require_approval": True,
    "webrtc_active": True,
    "invite_token": secrets.token_urlsafe(24),
    "invite_active": True,
    "invite_single_use": False,
    "invite_require_approval": False,
    "invite_expiry_seconds": 0,
    "invite_expires_at": None,
    "invite_url": "",
    "invite_url_wan": "",
    "invite_url_lan": "",
    "capture_backend": "MSS",
    "video_codec": "VP8",
    "codec_hardware": False,
    "current_fps": 60,
    "current_rtt_ms": 0,
    "foreground_game": "",
    "foreground_category": "desktop",
    "is_admin": is_running_as_admin(),
    "input_privilege": "ADMIN" if is_running_as_admin() else "STANDARD",
    "input_blocked": False,
    "blocked_process": "",
    "text_input_active": False,
    "text_input_control": "",
    "text_input_reason": "none",
    "text_input_is_password": False,
    "cursor_ibeam": False,
    "text_input_seq": 0,
    "stream_mode": "gaming",
    "stream_resolution": "native",
    "auto_scale_resolution": False,
    "target_fps": 60,
    "max_bitrate_mbps": 25,
    "active_bitrate_mbps": 25,
    "preferred_codec": "auto",
    "capture_ms": 0.0,
    "encode_ms": 0.0,
    "effective_bitrate_mbps": 0.0,
    "output_resolution": "",
    "adaptive_idle": False,
    "media_engine": "python_webrtc",
    "gpu_adapter": "",
    "sidecar_available": False,
    "sidecar_active": False,
    "transport_mode": "p2p_auto",
    "client_renderer": "auto",
    "congestion_state": "optimal",
    "dropped_frames": 0,
    "packet_loss_pct": 0.0,
    "jitter_ms": 0.0,
    "client_width": 0,
    "client_height": 0,
    "idd_installed": False,
    "display_mode_overridden": False,
    "active_display_mode": "",
    "audio_enabled": True,
    "audio_muted": False,
    "audio_available": False,
    "audio_device": "",
    "app_name": "Deskline",
}

DEFAULT_STUN_URLS: List[str] = [
    "stun:stun.l.google.com:19302",
    "stun:stun1.l.google.com:19302",
    "stun:stun2.l.google.com:19302",
    "stun:stun3.l.google.com:19302",
    "stun:stun4.l.google.com:19302",
    "stun:stun.cloudflare.com:3478",
]

CODEC_NAME_TO_ID: Dict[str, int] = {"h264": 1, "hevc": 2, "av1": 3}

# Phase 3 WebCodecs low-latency chunk framing ("ODWC" 28-byte LE header)
ODWC_HEADER_STRUCT = struct.Struct("<4sIHHBBHHHQ")
assert ODWC_HEADER_STRUCT.size == 28
ODWC_MAX_CHUNK_BYTES = 16384

# Live WASAPI audio WS packet framing ("ODAD" 16-byte LE header)
ODAD_HEADER_STRUCT = struct.Struct("<4sIIHH")
assert ODAD_HEADER_STRUCT.size == 16


def _sync_audio_server_state() -> Dict[str, Any]:
    """Refresh SERVER_STATE audio hardware & host-mute fields cleanly from wasapi_audio."""
    try:
        import wasapi_audio
        st = wasapi_audio.get_global_audio().get_status()
        SERVER_STATE["audio_available"] = bool(st.get("available", False))
        SERVER_STATE["audio_device"] = str(st.get("device_name", "") or "")
        SERVER_STATE["audio_muted"] = bool(st.get("host_muted", False))
        return st
    except Exception:
        return {
            "available": False,
            "capturing": False,
            "host_muted": bool(SERVER_STATE.get("audio_muted", False)),
            "device_name": "",
            "sample_rate": 48000,
            "channels": 2,
            "subscribers": 0,
        }


def pack_odwc_chunks(
    pkt_data: bytes,
    frame_seq: int,
    is_keyframe: bool,
    codec_id: int,
    width: int,
    height: int,
    pts_us: int,
    adaptive_idle: bool = False,
    max_chunk_bytes: int = ODWC_MAX_CHUNK_BYTES,
) -> List[bytes]:
    """Split an encoded Annex-B Access Unit into ODWC binary chunks."""
    if not pkt_data:
        return []
    chunk_limit = max(256, int(max_chunk_bytes or ODWC_MAX_CHUNK_BYTES))
    flags = (1 if is_keyframe else 0) | (2 if adaptive_idle else 0)
    total = max(1, (len(pkt_data) + chunk_limit - 1) // chunk_limit)
    chunks: List[bytes] = []
    seq32 = int(frame_seq) & 0xFFFFFFFF
    w16 = max(0, min(65535, int(width)))
    h16 = max(0, min(65535, int(height)))
    cid = max(1, min(3, int(codec_id)))
    pts64 = max(0, int(pts_us)) & 0xFFFFFFFFFFFFFFFF
    for idx in range(total):
        start = idx * chunk_limit
        end = min(len(pkt_data), start + chunk_limit)
        hdr = ODWC_HEADER_STRUCT.pack(
            b"ODWC",
            seq32,
            idx,
            total,
            flags,
            cid,
            w16,
            h16,
            0,
            pts64,
        )
        chunks.append(hdr + pkt_data[start:end])
    return chunks


class StreamCongestionController:
    """Deterministic AIMD congestion controller for zero-stall dynamic bitrate scaling."""

    def __init__(self, user_max_mbps: int = 25, min_mbps: int = 4, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self.min_mbps = max(2, int(min_mbps))
        self.user_max_mbps = max(self.min_mbps, min(120, int(user_max_mbps)))
        self.active_mbps = self.user_max_mbps
        self.state = "optimal"
        self.baseline_rtt_ms: float = 0.0
        self.last_step_down_ts: float = -1e9
        self.clean_since_ts: Optional[float] = None
        self.step_downs: int = 0
        self.recoveries: int = 0
        self.last_telemetry: Dict[str, Any] = {}

    def set_user_ceiling(self, mbps: int) -> int:
        with self._lock:
            self.user_max_mbps = max(self.min_mbps, min(120, int(mbps)))
            self.active_mbps = self.user_max_mbps
            self.state = "optimal"
            self.clean_since_ts = None
            return self.active_mbps

    def cap_active_bitrate(self, cap_mbps: int) -> int:
        """Clamp active bitrate without erasing user_max_mbps (e.g. initial tunnel cap)."""
        with self._lock:
            cap = max(2, min(120, int(cap_mbps)))
            if self.active_mbps > cap:
                self.active_mbps = cap
            return self.active_mbps

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "user_max_mbps": self.user_max_mbps,
                "active_mbps": self.active_mbps,
                "min_mbps": self.min_mbps,
                "state": self.state,
                "baseline_rtt_ms": round(self.baseline_rtt_ms, 2),
                "step_downs": self.step_downs,
                "recoveries": self.recoveries,
            }

    def record_feedback(self, feedback: Dict[str, Any]) -> Optional[int]:
        """Ingest net_feedback and return new target bitrate (Mbps) only when bitrate should change."""
        now = self._clock()
        try:
            rtt_ms = max(0.0, float(feedback.get("rtt_ms", 0.0) or 0.0))
        except Exception:
            rtt_ms = 0.0
        try:
            jitter_ms = max(0.0, float(feedback.get("jitter_ms", 0.0) or 0.0))
        except Exception:
            jitter_ms = 0.0
        try:
            loss_pct = max(0.0, float(feedback.get("packet_loss_pct", 0.0) or 0.0))
        except Exception:
            loss_pct = 0.0
        try:
            decode_queue = max(0, int(feedback.get("decode_queue", 0) or 0))
        except Exception:
            decode_queue = 0
        try:
            dropped = max(0, int(feedback.get("dropped_frames", 0) or 0))
        except Exception:
            dropped = 0

        with self._lock:
            self.last_telemetry = {
                "rtt_ms": rtt_ms,
                "jitter_ms": jitter_ms,
                "packet_loss_pct": loss_pct,
                "decode_queue": decode_queue,
                "dropped_frames": dropped,
                "renderer": str(feedback.get("renderer", "") or ""),
                "transport_mode": str(feedback.get("transport_mode", "") or ""),
            }
            if rtt_ms > 0.0 and loss_pct < 1.0 and decode_queue <= 1 and dropped == 0:
                if self.baseline_rtt_ms <= 0.0:
                    self.baseline_rtt_ms = rtt_ms
                else:
                    self.baseline_rtt_ms = min(self.baseline_rtt_ms * 0.85 + rtt_ms * 0.15, rtt_ms + 5.0)

            base_rtt = self.baseline_rtt_ms if self.baseline_rtt_ms > 0.0 else 25.0
            rtt_congested = (rtt_ms >= 90.0) and (rtt_ms >= max(140.0, base_rtt * 1.65))
            congested = (
                loss_pct >= 2.0
                or rtt_congested
                or jitter_ms >= 25.0
                or decode_queue >= 2
                or dropped >= 3
            )

            if congested:
                self.clean_since_ts = None
                if (now - self.last_step_down_ts) < 1.5:
                    return None
                self.last_step_down_ts = now
                if self.active_mbps <= self.min_mbps:
                    self.state = "congested"
                    return None
                new_mbps = max(
                    self.min_mbps,
                    min(self.active_mbps - 2, int(round(self.active_mbps * 0.72))),
                )
                self.state = "congested"
                if new_mbps != self.active_mbps:
                    self.active_mbps = new_mbps
                    self.step_downs += 1
                    return new_mbps
                return None

            is_clean = (
                loss_pct < 0.5
                and jitter_ms < 12.0
                and decode_queue <= 1
                and dropped == 0
                and rtt_ms < max(70.0, base_rtt * 1.25)
            )
            if not is_clean:
                self.clean_since_ts = None
                return None

            if self.active_mbps >= self.user_max_mbps:
                self.state = "optimal"
                self.clean_since_ts = now
                return None

            if self.clean_since_ts is None:
                self.clean_since_ts = now
                self.state = "recovering"
                return None

            if (now - self.clean_since_ts) >= 3.0:
                new_mbps = min(
                    self.user_max_mbps,
                    max(self.active_mbps + 2, int(round(self.active_mbps * 1.12))),
                )
                self.clean_since_ts = now
                self.state = "optimal" if new_mbps >= self.user_max_mbps else "recovering"
                if new_mbps != self.active_mbps:
                    self.active_mbps = new_mbps
                    self.recoveries += 1
                    return new_mbps
            return None

    def record_server_backpressure(self, is_tunnel: bool = False) -> Optional[int]:
        """Step down bitrate immediately when server send buffers saturate."""
        now = self._clock()
        with self._lock:
            floor_mbps = 2 if is_tunnel else self.min_mbps
            self.clean_since_ts = None
            if (now - self.last_step_down_ts) < 0.6:
                return None
            self.last_step_down_ts = now
            self.state = "congested"
            if self.active_mbps <= floor_mbps:
                return None
            new_mbps = max(
                floor_mbps,
                min(self.active_mbps - 2, int(round(self.active_mbps * 0.72))),
            )
            if new_mbps != self.active_mbps:
                self.active_mbps = new_mbps
                self.step_downs += 1
                return new_mbps
            return None


CONGESTION_CONTROLLER = StreamCongestionController(user_max_mbps=25)
_LAST_KEYFRAME_REQ_MONO: float = 0.0

_INVITE_LOCK = threading.Lock()
_LAST_TEXT_FOCUS_KEY: Tuple[bool, str, bool] = (False, "", False)
_CLICK_TEXT_PROBE_TASK: Optional[asyncio.Task] = None
_LAST_CLICK_TEXT_PROBE_TS: float = 0.0
_LAST_INPUT_ACTIVITY_TS: float = time.monotonic()

_FAST_INLINE_INPUT_EVENTS = frozenset({
    "key_down", "key_up", "mouse_down", "mouse_up",
    "mouse_move", "mouse_move_rel",
    "rmb_drag_start", "rmb_drag_move", "rmb_drag_end",
    "mouse_scroll", "combo_down", "combo_up", "release_all",
})

_CLIPBOARD_LOCK = threading.Lock()
_LAST_HOST_CLIPBOARD_TEXT: str = ""
_LAST_HOST_CLIPBOARD_SEQ: int = 0
MAX_CLIPBOARD_CHARS = 256 * 1024
_WIN32_CLIPBOARD_CONFIGURED = False


def _refresh_invite_expiry_locked() -> None:
    """Expire active invite token if invite_expires_at has elapsed. Caller holds _INVITE_LOCK."""
    expires_at = SERVER_STATE.get("invite_expires_at")
    if SERVER_STATE.get("invite_active") and expires_at is not None:
        if time.time() > float(expires_at):
            SERVER_STATE["invite_active"] = False
            SERVER_STATE["invite_url"] = ""
            SERVER_STATE["invite_url_wan"] = ""
            SERVER_STATE["invite_url_lan"] = ""


def build_invite_urls() -> dict:
    """
    Build and store WAN/LAN Private Share Link URLs (?invite=<token>) in SERVER_STATE.
    Never uses 127.0.0.1 or link-local 169.254.x.x addresses.
    """
    with _INVITE_LOCK:
        _refresh_invite_expiry_locked()
        active = bool(SERVER_STATE.get("invite_active", False))
        token = str(SERVER_STATE.get("invite_token", "") or "").strip()
        if not active or not token:
            SERVER_STATE["invite_url_wan"] = ""
            SERVER_STATE["invite_url_lan"] = ""
            SERVER_STATE["invite_url"] = ""
            return {
                "invite_url": "",
                "invite_url_wan": "",
                "invite_url_lan": "",
            }

        wan_url = str(SERVER_STATE.get("wan_url", "") or "").strip().rstrip("/")
        wan_active = bool(SERVER_STATE.get("wan_active", False) and wan_url)
        invite_url_wan = f"{wan_url}/?invite={token}" if wan_active else ""

        lan_ip = str(SERVER_STATE.get("lan_ip", "") or "").strip()
        port = int(SERVER_STATE.get("port", 0) or 0)
        invite_url_lan = (
            f"http://{lan_ip}:{port}/?invite={token}"
            if (_is_usable_lan_ipv4(lan_ip) and port > 0)
            else ""
        )

        invite_url = invite_url_wan or invite_url_lan
        SERVER_STATE["invite_url_wan"] = invite_url_wan
        SERVER_STATE["invite_url_lan"] = invite_url_lan
        SERVER_STATE["invite_url"] = invite_url
        return {
            "invite_url": invite_url,
            "invite_url_wan": invite_url_wan,
            "invite_url_lan": invite_url_lan,
        }


def get_local_invite_payload() -> dict:
    """Return local-only Private Share Link fields (never expose over unauthenticated remote status)."""
    build_invite_urls()
    with _INVITE_LOCK:
        return {
            "invite_token": str(SERVER_STATE.get("invite_token", "") or ""),
            "invite_active": bool(SERVER_STATE.get("invite_active", False)),
            "invite_single_use": bool(SERVER_STATE.get("invite_single_use", False)),
            "invite_require_approval": bool(SERVER_STATE.get("invite_require_approval", False)),
            "invite_expiry_seconds": int(SERVER_STATE.get("invite_expiry_seconds", 0) or 0),
            "invite_expires_at": SERVER_STATE.get("invite_expires_at"),
            "invite_url": str(SERVER_STATE.get("invite_url", "") or ""),
            "invite_url_wan": str(SERVER_STATE.get("invite_url_wan", "") or ""),
            "invite_url_lan": str(SERVER_STATE.get("invite_url_lan", "") or ""),
        }


def regenerate_invite_token() -> dict:
    """Generate a new cryptographic Private Share Link token and reset expiry."""
    with _INVITE_LOCK:
        SERVER_STATE["invite_token"] = secrets.token_urlsafe(24)
        SERVER_STATE["invite_active"] = True
        secs = max(0, int(SERVER_STATE.get("invite_expiry_seconds", 0) or 0))
        SERVER_STATE["invite_expires_at"] = (time.time() + secs) if secs > 0 else None
    payload = get_local_invite_payload()
    emit_gui_status_update()
    return {"status": "ok", **payload}


def revoke_invite_token() -> dict:
    """Immediately revoke the active Private Share Link token and clear invite URLs."""
    with _INVITE_LOCK:
        SERVER_STATE["invite_active"] = False
        SERVER_STATE["invite_token"] = ""
        SERVER_STATE["invite_expires_at"] = None
        SERVER_STATE["invite_url"] = ""
        SERVER_STATE["invite_url_wan"] = ""
        SERVER_STATE["invite_url_lan"] = ""
    payload = get_local_invite_payload()
    emit_gui_status_update()
    return {"status": "ok", **payload}


def apply_invite_config(data: dict) -> dict:
    """Update Private Share Link security configuration (single-use, approval, expiry seconds)."""
    if not isinstance(data, dict):
        data = {}
    with _INVITE_LOCK:
        if "invite_single_use" in data:
            SERVER_STATE["invite_single_use"] = bool(data["invite_single_use"])
        elif "single_use" in data:
            SERVER_STATE["invite_single_use"] = bool(data["single_use"])

        if "invite_require_approval" in data:
            SERVER_STATE["invite_require_approval"] = bool(data["invite_require_approval"])
        elif "require_approval" in data:
            SERVER_STATE["invite_require_approval"] = bool(data["require_approval"])

        expiry_key = (
            "invite_expiry_seconds" if "invite_expiry_seconds" in data
            else ("expiry_seconds" if "expiry_seconds" in data else None)
        )
        if expiry_key is not None:
            secs = max(0, int(data[expiry_key] or 0))
            SERVER_STATE["invite_expiry_seconds"] = secs
            if secs > 0 and SERVER_STATE.get("invite_active") and SERVER_STATE.get("invite_token"):
                SERVER_STATE["invite_expires_at"] = time.time() + secs
            else:
                SERVER_STATE["invite_expires_at"] = None
    payload = get_local_invite_payload()
    emit_gui_status_update()
    return {"status": "ok", **payload}


def verify_invite_token(client_invite: str, consume_if_single_use: bool = False) -> Tuple[bool, str]:
    """
    Constant-time verification of a client's invite token against SERVER_STATE.
    Atomically consumes single-use tokens when consume_if_single_use=True.
    """
    token_in = str(client_invite or "").strip()
    if not token_in:
        return False, "Missing invite token"
    consumed = False
    expired_now = False
    with _INVITE_LOCK:
        was_active = bool(SERVER_STATE.get("invite_active", False))
        _refresh_invite_expiry_locked()
        if was_active and not SERVER_STATE.get("invite_active", False):
            expired_now = True
        server_token = str(SERVER_STATE.get("invite_token", "") or "").strip()
        if not SERVER_STATE.get("invite_active", False) or not server_token:
            reason = "Invite link expired" if expired_now else "Invite link has been revoked or expired"
        elif not hmac.compare_digest(token_in, server_token):
            reason = "Invalid invite link"
        else:
            if consume_if_single_use and SERVER_STATE.get("invite_single_use", False):
                SERVER_STATE["invite_active"] = False
                SERVER_STATE["invite_token"] = ""
                SERVER_STATE["invite_expires_at"] = None
                SERVER_STATE["invite_url"] = ""
                SERVER_STATE["invite_url_wan"] = ""
                SERVER_STATE["invite_url_lan"] = ""
                consumed = True
            return True, ""
    if expired_now:
        emit_gui_status_update()
    return False, reason


def consume_single_use_invite(client_invite: str) -> bool:
    """Consume a single-use invite token upon approval auth_ok. Returns True if valid/consumed."""
    ok, _ = verify_invite_token(client_invite, consume_if_single_use=True)
    if ok:
        emit_gui_status_update()
    return ok


def get_active_share_url() -> str:
    """Return active shareable URL: strictly prefer WAN URL if active, else primary non-loopback LAN IP:port, else ''."""
    wan_url = str(SERVER_STATE.get("wan_url", "") or "").strip()
    if SERVER_STATE.get("wan_active") and wan_url:
        return wan_url
    lan_ip = str(SERVER_STATE.get("lan_ip", "") or "").strip()
    port = int(SERVER_STATE.get("port", 0) or 0)
    if lan_ip and not lan_ip.startswith("127.") and not lan_ip.startswith("169.254.") and port > 0:
        return f"http://{lan_ip}:{port}"
    return ""


def build_gui_status_payload() -> dict:
    """Build unified status dictionary matching native_gui.py GuiBridge contract."""
    raw_id = str(SERVER_STATE.get("numeric_id", "000000000000"))
    fmt_id = format_id(raw_id)
    lan_ip = str(SERVER_STATE.get("lan_ip", "") or "")
    lan_ips = list(SERVER_STATE.get("lan_ips", []) or [])
    port = int(SERVER_STATE.get("port", 0) or 0)
    wan_url = str(SERVER_STATE.get("wan_url", "") or "")
    wan_active = bool(SERVER_STATE.get("wan_active", False) and wan_url)
    host_os = "Windows" if HOST_OS == "win32" else ("macOS" if HOST_OS == "darwin" else "Linux")
    approval = bool(SERVER_STATE.get("require_approval", True))
    invite_info = get_local_invite_payload()
    _sync_audio_server_state()
    sessions_snap = get_active_sessions_snapshot()
    return {
        "app_name": "Deskline",
        "formatted_id": fmt_id,
        "raw_id": raw_id,
        "lan_ip": lan_ip,
        "lan_ips": lan_ips,
        "port": port,
        "lan": f"{lan_ip}:{port}" if (lan_ip and port) else "",
        "host_os": host_os,
        "wan_active": wan_active,
        "wan_url": wan_url,
        "wan_state": SERVER_STATE.get("wan_state", "disabled"),
        "active_url": get_active_share_url(),
        "firewall_allowed": bool(SERVER_STATE.get("firewall_allowed", False)),
        "pin_required": bool(SERVER_STATE.get("pin")),
        "approval_mode": approval,
        "require_approval": approval,
        "quality_preset": SERVER_STATE.get("quality_preset", "balanced"),
        "capture_backend": SERVER_STATE.get("capture_backend", "MSS"),
        "video_codec": SERVER_STATE.get("video_codec", "VP8"),
        "codec_hardware": bool(SERVER_STATE.get("codec_hardware", False)),
        "current_fps": int(SERVER_STATE.get("current_fps", 30) or 30),
        "current_rtt_ms": int(SERVER_STATE.get("current_rtt_ms", 0) or 0),
        "foreground_game": str(SERVER_STATE.get("foreground_game", "") or ""),
        "foreground_category": str(SERVER_STATE.get("foreground_category", "desktop") or "desktop"),
        "is_admin": bool(SERVER_STATE.get("is_admin", is_running_as_admin())),
        "input_privilege": str(SERVER_STATE.get("input_privilege", "STANDARD")),
        "input_blocked": bool(SERVER_STATE.get("input_blocked", False)),
        "blocked_process": str(SERVER_STATE.get("blocked_process", "") or ""),
        "stream_mode": str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
        "stream_resolution": str(SERVER_STATE.get("stream_resolution", "native") or "native"),
        "auto_scale_resolution": bool(SERVER_STATE.get("auto_scale_resolution", False)),
        "target_fps": int(SERVER_STATE.get("target_fps", 60) or 60),
        "max_bitrate_mbps": int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25),
        "preferred_codec": str(SERVER_STATE.get("preferred_codec", "auto") or "auto"),
        "capture_ms": round(float(SERVER_STATE.get("capture_ms", 0.0) or 0.0), 2),
        "encode_ms": round(float(SERVER_STATE.get("encode_ms", 0.0) or 0.0), 2),
        "effective_bitrate_mbps": round(float(SERVER_STATE.get("effective_bitrate_mbps", 0.0) or 0.0), 2),
        "output_resolution": str(SERVER_STATE.get("output_resolution", "") or ""),
        "adaptive_idle": bool(SERVER_STATE.get("adaptive_idle", False)),
        "client_width": int(SERVER_STATE.get("client_width", 0) or 0),
        "client_height": int(SERVER_STATE.get("client_height", 0) or 0),
        "idd_installed": bool(SERVER_STATE.get("idd_installed", False)),
        "display_mode_overridden": bool(SERVER_STATE.get("display_mode_overridden", False)),
        "active_display_mode": str(SERVER_STATE.get("active_display_mode", "") or ""),
        "audio_enabled": bool(SERVER_STATE.get("audio_enabled", True)),
        "audio_muted": bool(SERVER_STATE.get("audio_muted", False)),
        "audio_available": bool(SERVER_STATE.get("audio_available", False)),
        "audio_device": str(SERVER_STATE.get("audio_device", "") or ""),
        "active_sessions": sessions_snap,
        "active_sessions_count": len(sessions_snap),
        **invite_info,
    }


def emit_gui_status_update() -> None:
    """Safely push updated SERVER_STATE payload to Native PyQt5 GUI if attached."""
    build_invite_urls()
    bridge = NATIVE_GUI_BRIDGE
    if bridge is None:
        return
    try:
        payload = build_gui_status_payload()
        if hasattr(bridge, "sig_status_updated"):
            bridge.sig_status_updated.emit(payload)
        elif hasattr(bridge, "sig_status_update"):
            bridge.sig_status_update.emit(payload)
    except Exception:
        pass


# Approval registry: { req_id: {"event": asyncio.Event(), "decision": None, "ip": ip} }
PENDING_APPROVALS: Dict[str, dict] = {}
HOST_NOTIFY_CLIENTS: Set[web.WebSocketResponse] = set()


RENDEZVOUS_BROKER_URL = "https://ntfy.sh"


def broadcast_rendezvous_now() -> Optional[int]:
    """Immediately broadcast current host state (including updated wan_url) to Global Rendezvous."""
    my_id = SERVER_STATE.get("numeric_id", "")
    if not my_id:
        return None
    topic = f"opendesk_id_{my_id}"
    pub_url = f"{RENDEZVOUS_BROKER_URL}/{topic}"
    payload = {
        "id": my_id,
        "lan_ip": SERVER_STATE.get("lan_ip", ""),
        "port": SERVER_STATE.get("port", 8088),
        "wan_url": SERVER_STATE.get("wan_url", ""),
        "wan_active": SERVER_STATE.get("wan_active", False),
        "host_os": HOST_OS,
        "time": time.time(),
    }
    body = json.dumps(payload).encode("utf-8")
    try:
        req = urllib.request.Request(
            pub_url,
            data=body,
            headers={
                "Title": "reg",
                "Tags": "opendesk",
                "User-Agent": "Deskline/1.0",
                "Content-Type": "application/json",
            }
        )
        with urllib.request.urlopen(req, timeout=4) as r:
            logger.info(f"Broadcasted to Global Rendezvous: {payload['id']} WAN={payload['wan_url']}")
            return r.status
    except Exception as e:
        logger.debug(f"Immediate rendezvous broadcast note: {e}")
        return None


class TunnelManager:
    """Manages always-on self-healing Cloudflare WAN tunnels with backoff watchdog and zero pipe deadlock."""

    def __init__(self, keep_always_on: bool = True):
        self.process: Optional[subprocess.Popen] = None
        self.tunnel_url: str = ""
        self.active: bool = False
        self.keep_always_on: bool = keep_always_on
        self.target_port: int = 8088
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._spawn_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None
        self._drain_thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self.active

    def _ensure_watchdog(self) -> None:
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name="CloudflareWatchdog",
                daemon=True
            )
            self._watchdog_thread.start()

    def start(self, port: int, keep_always_on: Optional[bool] = None) -> Optional[str]:
        with self._lock:
            self.target_port = int(port)
            if keep_always_on is not None:
                self.keep_always_on = bool(keep_always_on)
            self.active = True
            self._stop_event.clear()

            with self._proc_lock:
                proc_alive = self.process is not None and self.process.poll() is None
            if proc_alive and self.tunnel_url:
                SERVER_STATE["wan_url"] = self.tunnel_url
                SERVER_STATE["wan_active"] = True
                SERVER_STATE["wan_state"] = "online"
                emit_gui_status_update()
                self._ensure_watchdog()
                return self.tunnel_url

            SERVER_STATE["wan_url"] = ""
            SERVER_STATE["wan_active"] = False
            SERVER_STATE["wan_state"] = "connecting"
            emit_gui_status_update()

        with self._spawn_lock:
            if self._stop_event.is_set() or not self.active:
                return None
            url = self._spawn_tunnel(self.target_port)

        if self._stop_event.is_set() or not self.active:
            return None

        if url:
            self.tunnel_url = url
            SERVER_STATE["wan_url"] = url
            SERVER_STATE["wan_active"] = True
            SERVER_STATE["wan_state"] = "online"
            logger.info(f"Cloudflare WAN Tunnel established: {url}")
            self._ensure_watchdog()
            emit_gui_status_update()
            threading.Thread(target=broadcast_rendezvous_now, daemon=True).start()
            return url

        if self.keep_always_on:
            # Stay active so _watchdog_loop retries with backoff until cloudflared succeeds
            self.active = True
            self.tunnel_url = ""
            SERVER_STATE["wan_url"] = ""
            SERVER_STATE["wan_active"] = False
            SERVER_STATE["wan_state"] = "retrying"
            logger.warning("Initial Cloudflare WAN Tunnel attempt failed; watchdog will retry automatically.")
            self._ensure_watchdog()
            emit_gui_status_update()
            return None

        self.active = False
        self.tunnel_url = ""
        SERVER_STATE["wan_url"] = ""
        SERVER_STATE["wan_active"] = False
        SERVER_STATE["wan_state"] = "disabled"
        emit_gui_status_update()
        return None

    def reconnect(self, port: Optional[int] = None) -> Optional[str]:
        """Force a clean restart of cloudflared while keeping always-on self-healing enabled."""
        with self._lock:
            if port is not None:
                self.target_port = int(port)
            self.active = True
            self._stop_event.clear()
            self.tunnel_url = ""
            SERVER_STATE["wan_url"] = ""
            SERVER_STATE["wan_active"] = False
            SERVER_STATE["wan_state"] = "connecting"
            emit_gui_status_update()

        with self._spawn_lock:
            self._kill_process()
            if self._stop_event.is_set() or not self.active:
                return None
            url = self._spawn_tunnel(self.target_port)

        if self._stop_event.is_set() or not self.active:
            return None

        if url:
            self.tunnel_url = url
            SERVER_STATE["wan_url"] = url
            SERVER_STATE["wan_active"] = True
            SERVER_STATE["wan_state"] = "online"
            logger.info(f"Cloudflare WAN Tunnel reconnected: {url}")
            self._ensure_watchdog()
            emit_gui_status_update()
            threading.Thread(target=broadcast_rendezvous_now, daemon=True).start()
            return url

        if self.keep_always_on:
            self.active = True
            self.tunnel_url = ""
            SERVER_STATE["wan_url"] = ""
            SERVER_STATE["wan_active"] = False
            SERVER_STATE["wan_state"] = "retrying"
            self._ensure_watchdog()
            emit_gui_status_update()
            return None

        self.active = False
        SERVER_STATE["wan_state"] = "disabled"
        emit_gui_status_update()
        return None

    def stop(self):
        """Synchronously stop cloudflared process, threads, and clean up all resources."""
        with self._lock:
            self.active = False
            self._stop_event.set()
            self._kill_process()
            self.tunnel_url = ""
            SERVER_STATE["wan_url"] = ""
            SERVER_STATE["wan_active"] = False
            SERVER_STATE["wan_state"] = "disabled"
            emit_gui_status_update()
            logger.info("Cloudflare WAN Tunnel stopped.")

        # Safely join drain and watchdog threads if still running
        if self._drain_thread and self._drain_thread.is_alive() and threading.current_thread() is not self._drain_thread:
            try:
                self._drain_thread.join(timeout=0.5)
            except Exception:
                pass
        if self._watchdog_thread and self._watchdog_thread.is_alive() and threading.current_thread() is not self._watchdog_thread:
            try:
                self._watchdog_thread.join(timeout=0.5)
            except Exception:
                pass

    def _kill_process(self):
        with self._proc_lock:
            proc = self.process
            self.process = None
        if proc:
            pid = proc.pid
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            # Windows: Ensure this child's process tree is terminated silently without console flash
            if HOST_OS == "win32" and pid:
                try:
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2.0,
                        creationflags=flags,
                    )
                except Exception:
                    pass

    def _drain_stderr(
        self,
        proc: subprocess.Popen,
        url_event: Optional[threading.Event] = None,
        url_holder: Optional[List[str]] = None,
    ):
        """Continuously drain stderr from line 1 so pipe buffer never locks up causing Error 1033."""
        url_pattern = re.compile(r"(?P<url>https?://\S+\.trycloudflare\.com)")
        try:
            if proc.stderr:
                for line in iter(proc.stderr.readline, ""):
                    if not line:
                        break
                    if url_event is not None and not url_event.is_set():
                        m = url_pattern.search(line)
                        if m and url_holder is not None:
                            cand_url = m.group("url").rstrip(").,;\"'")
                            if "api.trycloudflare.com" not in cand_url.lower():
                                url_holder[0] = cand_url
                                url_event.set()
                    line_s = line.strip()
                    if "ERR" in line_s or "fail" in line_s.lower() or "reconnect" in line_s.lower():
                        logger.debug(f"[cloudflared] {line_s}")
        except Exception:
            pass
        finally:
            try:
                if proc.stderr:
                    proc.stderr.close()
            except Exception:
                pass

    def _spawn_tunnel(self, port: int) -> Optional[str]:
        """Spawn cloudflared process and extract WAN tunnel URL without locking pipe buffers."""
        if self._stop_event.is_set():
            return None
        self._kill_process()
        exe = self._get_cloudflared_executable()
        if not exe or not os.path.exists(exe):
            logger.error("Cloudflared binary not found on this machine.")
            return None

        cmd = [
            exe,
            "tunnel",
            "--url",
            f"http://127.0.0.1:{port}",
            "--no-autoupdate",
        ]

        flags = 0
        if HOST_OS == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
            )
            with self._proc_lock:
                self.process = proc
        except Exception as e:
            logger.error(f"Failed to launch cloudflared: {e}")
            return None

        url_event = threading.Event()
        url_holder = [""]
        self._drain_thread = threading.Thread(
            target=self._drain_stderr,
            args=(proc, url_event, url_holder),
            name="CloudflareStderrDrainer",
            daemon=True
        )
        self._drain_thread.start()

        start_time = time.time()
        while time.time() - start_time < 20.0:
            if self._stop_event.is_set() or not self.active:
                self._kill_process()
                return None
            if url_event.wait(timeout=0.25):
                return url_holder[0]
            if proc.poll() is not None:
                # Give drainer a brief moment in case URL line was flushed right on exit
                if url_event.wait(timeout=0.15):
                    return url_holder[0]
                logger.error("Cloudflared process terminated prematurely during startup.")
                self._kill_process()
                return None

        logger.error("Timed out waiting for Cloudflare WAN Tunnel URL.")
        self._kill_process()
        return None

    def _watchdog_loop(self):
        """Active health watchdog loop: monitors process and auto-recovers with backoff (5s->10s->15s)."""
        logger.info("Cloudflare tunnel health watchdog thread started.")
        failure_count = 0
        while not self._stop_event.is_set():
            if not self.active:
                break

            with self._proc_lock:
                proc_alive = self.process is not None and self.process.poll() is None

            if proc_alive and self.tunnel_url:
                failure_count = 0
                if SERVER_STATE.get("wan_state") != "online" or not SERVER_STATE.get("wan_active"):
                    SERVER_STATE["wan_url"] = self.tunnel_url
                    SERVER_STATE["wan_active"] = True
                    SERVER_STATE["wan_state"] = "online"
                    emit_gui_status_update()
                if self._stop_event.wait(timeout=5.0):
                    break
                continue

            if not self.active or self._stop_event.is_set():
                break

            logger.warning("Watchdog detected Cloudflare tunnel offline/dropped. Attempting recovery...")
            self.tunnel_url = ""
            SERVER_STATE["wan_url"] = ""
            SERVER_STATE["wan_active"] = False
            SERVER_STATE["wan_state"] = "connecting"
            emit_gui_status_update()

            with self._spawn_lock:
                if self._stop_event.is_set() or not self.active:
                    break
                new_url = self._spawn_tunnel(self.target_port)

            if self._stop_event.is_set() or not self.active:
                break

            if new_url:
                failure_count = 0
                self.tunnel_url = new_url
                SERVER_STATE["wan_url"] = new_url
                SERVER_STATE["wan_active"] = True
                SERVER_STATE["wan_state"] = "online"
                logger.info(f"Watchdog successfully restored Cloudflare WAN Tunnel: {new_url}")
                emit_gui_status_update()
                threading.Thread(target=broadcast_rendezvous_now, daemon=True).start()
                if self._stop_event.wait(timeout=5.0):
                    break
            else:
                failure_count += 1
                backoff = min(15.0, 5.0 * failure_count)
                SERVER_STATE["wan_url"] = ""
                SERVER_STATE["wan_active"] = False
                SERVER_STATE["wan_state"] = "retrying"
                emit_gui_status_update()
                logger.warning(f"Watchdog failed to restore tunnel (attempt {failure_count}); retrying in {backoff:.0f}s.")
                if self._stop_event.wait(timeout=backoff):
                    break

    def _get_cloudflared_executable(self) -> Optional[str]:
        exe_name = "cloudflared-windows-amd64.exe" if HOST_OS == "win32" else "cloudflared"

        # CRITICAL PYINSTALLER CLEANUP FIX:
        # If running inside a PyInstaller --onefile bundle (sys._MEIPASS), NEVER execute
        # cloudflared directly out of the temporary _MEIxxxxxx directory!
        # Windows locks active executables; if cloudflared runs from _MEIPASS, PyInstaller's
        # bootloader cannot delete _MEIxxxxxx on exit, displaying the modal error:
        # "Failed to remove temporary directory: <TEMP>\_MEIxxxxxx".
        # Solution: Cache cloudflared in a permanent folder (%LOCALAPPDATA%\Deskline\bin)
        # and launch it from there.
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            try:
                base_dir = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
                perm_dir = os.path.join(base_dir, "Deskline", "bin")
                os.makedirs(perm_dir, exist_ok=True)
                target_exe = os.path.join(perm_dir, exe_name)

                # Look for bundled cloudflared inside _MEIPASS
                bundled_candidates = [
                    os.path.join(meipass, "pycloudflared", exe_name),
                    os.path.join(meipass, exe_name),
                ]
                bundled_src = next((p for p in bundled_candidates if os.path.exists(p)), None)

                if bundled_src:
                    # Copy if not exists or if file size differs
                    if not os.path.exists(target_exe) or os.path.getsize(target_exe) != os.path.getsize(bundled_src):
                        import shutil
                        try:
                            shutil.copy2(bundled_src, target_exe)
                        except Exception as ce:
                            logger.warning(f"Could not update cached cloudflared ({ce}); using existing if valid.")
                    if os.path.exists(target_exe):
                        logger.info(f"Using permanent cached cloudflared binary: {target_exe}")
                        return target_exe
            except Exception as e:
                logger.warning(f"Failed to copy cloudflared out of _MEIPASS: {e}")

        # If running inside PyInstaller bundle, check if already cached in perm_dir (or legacy OpenDesk\bin)
        if meipass:
            base_dir = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
            for app_folder in ("Deskline", "OpenDesk"):
                perm_exe = os.path.join(base_dir, app_folder, "bin", exe_name)
                if os.path.exists(perm_exe):
                    return perm_exe

        # Never run binary out of _MEIPASS directly to ensure clean PyInstaller cleanup
        candidates = [
            os.path.dirname(os.path.abspath(sys.argv[0])),
            os.path.dirname(os.path.abspath(getattr(sys, "executable", sys.argv[0]))),
            os.path.dirname(os.path.abspath(__file__)),
        ]
        try:
            import pycloudflared as _pcf
            candidates.append(os.path.dirname(os.path.abspath(_pcf.__file__)))
        except Exception:
            pass
        try:
            import pycloudflared.util
            info = pycloudflared.util.get_info()
            if info and getattr(info, "executable", None) and os.path.exists(info.executable):
                return info.executable
        except Exception:
            pass

        exe_name = "cloudflared-windows-amd64.exe" if HOST_OS == "win32" else "cloudflared"

        for c in candidates:
            if not c:
                continue
            cand_exe = os.path.join(c, exe_name)
            if os.path.exists(cand_exe):
                return cand_exe
            cand_cf = os.path.join(c, "cloudflared.exe")
            if os.path.exists(cand_cf):
                return cand_cf

        import shutil
        in_path = shutil.which("cloudflared")
        if in_path:
            return in_path

        return None


tunnel_manager = TunnelManager()
atexit.register(tunnel_manager.stop)


# ============================================================================
# PURE PYTHON QR CODE GENERATOR & SVG RENDERER (ZERO EXTERNAL DEPENDENCIES)
# Conforms to ISO/IEC 18004 QR Code Standard (Byte Mode, Mask 0, Level L)
# ============================================================================

FORMAT_INFO_L_MASK0 = [int(b) for b in "111011111000100"]


class PureQRGenerator:
    """Self-contained pure-Python QR Code engine producing standard ISO/IEC 18004 2D matrices."""
    # (data_codewords, ec_codewords_total, block_groups: [(num_blocks, data_cw_per_block), ...], align_coords)
    V_L: Dict[int, Tuple[int, int, List[Tuple[int, int]], List[int]]] = {
        1: (19, 7, [(1, 19)], []),
        2: (34, 10, [(1, 34)], [6, 18]),
        3: (55, 15, [(1, 55)], [6, 22]),
        4: (80, 20, [(1, 80)], [6, 26]),
        5: (108, 26, [(1, 108)], [6, 30]),
        6: (136, 36, [(2, 68)], [6, 34]),
        7: (156, 40, [(2, 78)], [6, 22, 38]),
        8: (194, 48, [(2, 97)], [6, 24, 42]),
        9: (232, 60, [(2, 116)], [6, 26, 46]),
        10: (274, 72, [(2, 68), (2, 69)], [6, 28, 50]),
    }

    VERSION_INFO: Dict[int, int] = {
        7: 0x07C94,
        8: 0x085BC,
        9: 0x09A99,
        10: 0x0A4D3,
    }

    EXP = [0] * 512
    LOG = [0] * 256
    _init = False

    @classmethod
    def _setup(cls):
        if cls._init:
            return
        x = 1
        for i in range(255):
            cls.EXP[i] = cls.EXP[i + 255] = x
            cls.LOG[x] = i
            x = (x << 1) ^ (285 if (x & 128) else 0)
        cls._init = True

    @classmethod
    def gf_mul(cls, a: int, b: int) -> int:
        cls._setup()
        return 0 if a == 0 or b == 0 else cls.EXP[cls.LOG[a] + cls.LOG[b]]

    @classmethod
    def rs_poly(cls, count: int) -> List[int]:
        cls._setup()
        g = [1]
        for i in range(count):
            root = cls.EXP[i]
            ng = [0] * (len(g) + 1)
            for j, c in enumerate(g):
                ng[j] ^= c
                ng[j + 1] ^= cls.gf_mul(c, root)
            g = ng
        return g

    @classmethod
    def rs_encode(cls, data: List[int], count: int) -> List[int]:
        poly = cls.rs_poly(count)
        msg = list(data) + [0] * count
        for i in range(len(data)):
            c = msg[i]
            if c != 0:
                for j in range(len(poly)):
                    msg[i + j] ^= cls.gf_mul(poly[j], c)
        return msg[len(data):]

    @classmethod
    def encode(cls, text: str) -> List[List[bool]]:
        cls._setup()
        data = text.encode("utf-8")
        ver = None
        for v in sorted(cls.V_L.keys()):
            header_bytes = 2 if v <= 9 else 3
            max_data = cls.V_L[v][0] - header_bytes
            if len(data) <= max_data:
                ver = v
                break
        if ver is None:
            raise ValueError(f"QR payload too large ({len(data)} bytes) for PureQRGenerator V1-V10")

        total_data, ec_count, block_groups, align_coords = cls.V_L[ver]
        size = 21 + 4 * (ver - 1)

        # Build bitstream: 0100 (byte mode) + 8-bit/16-bit length + raw bytes
        bits: List[int] = [0, 1, 0, 0]
        len_bits = 8 if ver <= 9 else 16
        for i in range(len_bits - 1, -1, -1):
            bits.append((len(data) >> i) & 1)
        for b in data:
            for i in range(7, -1, -1):
                bits.append((b >> i) & 1)

        # Terminator up to 4 bits
        req_bits = total_data * 8
        rem = req_bits - len(bits)
        bits.extend([0] * min(4, max(0, rem)))
        while len(bits) % 8 != 0:
            bits.append(0)

        codewords: List[int] = []
        for i in range(0, len(bits), 8):
            val = 0
            for j in range(8):
                val = (val << 1) | bits[i + j]
            codewords.append(val)

        # Pad codewords
        pads = [0xEC, 0x11]
        p_idx = 0
        while len(codewords) < total_data:
            codewords.append(pads[p_idx])
            p_idx ^= 1

        # Error correction encoding with ISO multi-group interleaving
        total_blocks = sum(n_b for n_b, _ in block_groups)
        if total_blocks == 1:
            ec = cls.rs_encode(codewords, ec_count)
            all_codewords = codewords + ec
        else:
            ec_per_b = ec_count // total_blocks
            d_blocks: List[List[int]] = []
            ec_blocks: List[List[int]] = []
            offset = 0
            for n_b, d_len in block_groups:
                for _ in range(n_b):
                    db = codewords[offset : offset + d_len]
                    offset += d_len
                    d_blocks.append(db)
                    ec_blocks.append(cls.rs_encode(db, ec_per_b))
            all_codewords = []
            max_data_len = max(len(b) for b in d_blocks)
            for i in range(max_data_len):
                for db in d_blocks:
                    if i < len(db):
                        all_codewords.append(db[i])
            for i in range(ec_per_b):
                for ecb in ec_blocks:
                    all_codewords.append(ecb[i])

        # Grid allocation: None = unassigned, 0 = light, 1 = dark
        grid: List[List[Optional[int]]] = [[None] * size for _ in range(size)]
        is_func: List[List[bool]] = [[False] * size for _ in range(size)]

        def set_func(r: int, c: int, val: int):
            if 0 <= r < size and 0 <= c < size:
                grid[r][c] = val
                is_func[r][c] = True

        # 1. Finder patterns (3 corners)
        for r0, c0 in [(0, 0), (0, size - 7), (size - 7, 0)]:
            for dr in range(-1, 8):
                for dc in range(-1, 8):
                    r, c = r0 + dr, c0 + dc
                    if 0 <= r < size and 0 <= c < size:
                        if 0 <= dr <= 6 and 0 <= dc <= 6:
                            if dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                                set_func(r, c, 1)
                            else:
                                set_func(r, c, 0)
                        else:
                            set_func(r, c, 0)

        # 2. Alignment patterns
        if align_coords:
            for r_a in align_coords:
                for c_a in align_coords:
                    if is_func[r_a][c_a]:
                        continue
                    for dr in range(-2, 3):
                        for dc in range(-2, 3):
                            r, c = r_a + dr, c_a + dc
                            if dr in (-2, 2) or dc in (-2, 2) or (dr == 0 and dc == 0):
                                set_func(r, c, 1)
                            else:
                                set_func(r, c, 0)

        # 3. Timing patterns
        for i in range(8, size - 8):
            set_func(6, i, 1 if i % 2 == 0 else 0)
            set_func(i, 6, 1 if i % 2 == 0 else 0)

        # 4. Dark module
        set_func(size - 8, 8, 1)

        # 5. Format info positions (reserve)
        for i in range(9):
            if not is_func[8][i]:
                set_func(8, i, 0)
            if not is_func[i][8]:
                set_func(i, 8, 0)
        for i in range(8):
            set_func(8, size - 1 - i, 0)
        for i in range(7):
            set_func(size - 1 - i, 8, 0)

        # 5b. Version info blocks (required for versions >= 7)
        if ver in cls.VERSION_INFO:
            vinfo = cls.VERSION_INFO[ver]
            for i in range(6):
                for j in range(3):
                    bit = (vinfo >> (i * 3 + j)) & 1
                    set_func(size - 11 + j, i, bit)
                    set_func(i, size - 11 + j, bit)

        # 6. Place data bits in 2-column zigzag with Mask 0 ((r+c)%2 == 0)
        stream_bits: List[int] = []
        for cw in all_codewords:
            for i in range(7, -1, -1):
                stream_bits.append((cw >> i) & 1)

        bit_idx = 0
        col = size - 1
        is_up = True
        while col > 0:
            if col == 6:
                col -= 1
            cols = [col, col - 1]
            rows = range(size - 1, -1, -1) if is_up else range(size)
            for r in rows:
                for c in cols:
                    if not is_func[r][c]:
                        bit = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                        bit_idx += 1
                        mask = 1 if ((r + c) % 2 == 0) else 0
                        grid[r][c] = bit ^ mask
            is_up = not is_up
            col -= 2

        # 7. Write format info (Level L, Mask 0)
        fmt = FORMAT_INFO_L_MASK0
        for i in range(6):
            grid[8][i] = fmt[i]
        grid[8][7] = fmt[6]
        grid[8][8] = fmt[7]
        grid[7][8] = fmt[8]
        for i in range(6):
            grid[5 - i][8] = fmt[9 + i]

        for i in range(7):
            grid[size - 1 - i][8] = fmt[i]
        for i in range(8):
            grid[8][size - 8 + i] = fmt[7 + i]

        return [[bool(cell) for cell in row] for row in grid]


def matrix_to_svg(matrix: List[List[bool]], border: int = 2, box_size: int = 8) -> str:
    """Convert a 2D boolean module matrix into a crisp, responsive SVG QR Code."""
    rows = len(matrix)
    cols = len(matrix[0]) if rows > 0 else 0
    total_w = (cols + border * 2) * box_size
    total_h = (rows + border * 2) * box_size
    paths = []
    for r in range(rows):
        for c in range(cols):
            if matrix[r][c]:
                x = (c + border) * box_size
                y = (r + border) * box_size
                paths.append(f"M{x},{y}h{box_size}v{box_size}h{-box_size}z")
    path_d = "".join(paths)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_w} {total_h}" width="100%" height="100%" shape-rendering="crispEdges">\n'
        f'  <rect width="100%" height="100%" fill="#ffffff" rx="8"/>\n'
        f'  <path d="{path_d}" fill="#0f172a"/>\n'
        f'</svg>'
    )


def generate_qr_svg(url: str, border: int = 4, box_size: int = 8) -> str:
    """Generate clean ISO/IEC 18004 SVG QR Code using qrcode (or PureQRGenerator fallback)."""
    if not url or not str(url).strip():
        raise ValueError("Cannot generate QR code for an empty URL")
    try:
        import qrcode
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=1,
            border=0,
        )
        qr.add_data(url)
        qr.make(fit=True)
        return matrix_to_svg(qr.modules, border=border, box_size=box_size)
    except ImportError:
        matrix = PureQRGenerator.encode(url)
        return matrix_to_svg(matrix, border=border, box_size=box_size)


# ============================================================================
# SECURITY & BRUTE-FORCE RATE LIMITING
# ============================================================================

FAILED_PIN_ATTEMPTS: Dict[str, List[float]] = {}
PIN_RATE_LIMIT_LOCK = threading.Lock()


def is_ip_rate_limited(ip: str, max_attempts: int = 5, window_seconds: float = 60.0) -> bool:
    """Check if the given IP address has exceeded max failed PIN attempts within window_seconds."""
    clean_ip = str(ip or "unknown").strip()
    with PIN_RATE_LIMIT_LOCK:
        now = time.time()
        cutoff = now - window_seconds
        attempts = [t for t in FAILED_PIN_ATTEMPTS.get(clean_ip, []) if t > cutoff]
        if attempts:
            FAILED_PIN_ATTEMPTS[clean_ip] = attempts
        else:
            FAILED_PIN_ATTEMPTS.pop(clean_ip, None)
        return len(attempts) >= max_attempts


def record_failed_pin_attempt(ip: str):
    """Record a failed PIN attempt timestamp for the specified IP address."""
    clean_ip = str(ip or "unknown").strip()
    with PIN_RATE_LIMIT_LOCK:
        now = time.time()
        if clean_ip not in FAILED_PIN_ATTEMPTS:
            FAILED_PIN_ATTEMPTS[clean_ip] = []
        FAILED_PIN_ATTEMPTS[clean_ip].append(now)


def clear_failed_pin_attempts(ip: str):
    """Clear failed attempts for an IP address upon successful authentication."""
    clean_ip = str(ip or "unknown").strip()
    with PIN_RATE_LIMIT_LOCK:
        FAILED_PIN_ATTEMPTS.pop(clean_ip, None)


def get_or_create_numeric_id() -> str:
    """Generate or retrieve a persistent 12-digit numeric Deskline ID (with OpenDesk migration)."""
    appdata = os.environ.get("APPDATA", os.path.expanduser("~"))
    deskline_dir = os.path.join(appdata, "Deskline")
    legacy_dir = os.path.join(appdata, "OpenDesk")
    try:
        os.makedirs(deskline_dir, exist_ok=True)
    except Exception:
        pass
    appdata_file = os.path.join(deskline_dir, "deskline_id.txt")
    legacy_appdata_file = os.path.join(legacy_dir, "opendesk_id.txt")
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    script_dir = os.path.dirname(os.path.abspath(__file__))

    candidates = (
        appdata_file,
        os.path.join(exe_dir, "deskline_id.txt"),
        os.path.join(script_dir, "deskline_id.txt"),
        legacy_appdata_file,
        os.path.join(exe_dir, "opendesk_id.txt"),
        os.path.join(script_dir, "opendesk_id.txt"),
    )
    for fpath in candidates:
        if os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                    if len(val) == 12 and val.isdigit():
                        if fpath != appdata_file and not os.path.exists(appdata_file):
                            try:
                                with open(appdata_file, "w", encoding="utf-8") as wf:
                                    wf.write(val)
                            except Exception:
                                pass
                        return val
            except Exception:
                pass

    import hashlib
    raw_node = str(uuid.getnode()).encode("utf-8")
    h = int(hashlib.sha256(raw_node).hexdigest(), 16)
    num = (h % 900000000000) + 100000000000
    id_str = str(num)

    for fpath in (appdata_file, os.path.join(script_dir, "deskline_id.txt")):
        try:
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(id_str)
        except Exception:
            pass

    return id_str


def format_id(id_num: str) -> str:
    """Format 12-digit ID ('XXX XXX XXX XXX') or legacy 9-digit ID ('XXX XXX XXX')."""
    clean = re.sub(r"\D", "", str(id_num or ""))
    if len(clean) == 12:
        return f"{clean[:3]} {clean[3:6]} {clean[6:9]} {clean[9:]}"
    if len(clean) == 9:
        return f"{clean[:3]} {clean[3:6]} {clean[6:]}"
    return str(id_num)


_VIRTUAL_IFACE_KEYWORDS = (
    "vmware", "vmnet", "virtualbox", "vbox", "vethernet", "hyper-v",
    "wsl", "docker", "br-", "veth", "tailscale", "zerotier", "nordlynx",
    "proton", "wireguard", "tun", "tap", "loopback", "pseudo", "npcap",
)
_PHYSICAL_LAN_KEYWORDS = (
    "wi-fi", "wifi", "wlan", "wireless", "ethernet", "eth", "en0", "en1",
    "enp", "eno", "local area connection",
)


def _is_usable_lan_ipv4(ip: str) -> bool:
    """Return True iff ip is a non-loopback, non-link-local, non-unspecified IPv4 address."""
    if not ip:
        return False
    try:
        addr = ipaddress.IPv4Address(ip.strip())
    except Exception:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    if str(addr).startswith("127.") or str(addr).startswith("169.254."):
        return False
    return True


def get_all_lan_ips() -> List[str]:
    """
    Enumerate active non-loopback, non-link-local IPv4 LAN addresses using socket route
    probes and psutil interface inspection, prioritizing primary Wi-Fi/Ethernet NICs.
    Never returns 127.x.x.x or 169.254.x.x addresses.
    """
    route_ips: List[str] = []
    for target in (("8.8.8.8", 80), ("1.1.1.1", 80), ("192.168.1.1", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if _is_usable_lan_ipv4(ip) and ip not in route_ips:
                route_ips.append(ip)
        except Exception:
            pass
        finally:
            sock.close()

    physical_ips: List[str] = []
    other_up_ips: List[str] = []
    virtual_ips: Set[str] = set()

    try:
        if_addrs = psutil.net_if_addrs()
        if_stats = psutil.net_if_stats()
        for iface_name, addrs in if_addrs.items():
            stats = if_stats.get(iface_name)
            if stats is not None and not stats.isup:
                continue
            lname = iface_name.lower()
            is_virtual = any(kw in lname for kw in _VIRTUAL_IFACE_KEYWORDS)
            is_physical = (not is_virtual) and any(kw in lname for kw in _PHYSICAL_LAN_KEYWORDS)

            for addr in addrs:
                if addr.family != socket.AF_INET:
                    continue
                ip = addr.address
                if not _is_usable_lan_ipv4(ip):
                    continue
                if is_virtual:
                    virtual_ips.add(ip)
                elif is_physical:
                    if ip not in physical_ips:
                        physical_ips.append(ip)
                else:
                    if ip not in other_up_ips:
                        other_up_ips.append(ip)
    except Exception as e:
        logger.debug(f"psutil network interface enumeration note: {e}")

    # Hostname DNS resolution fallback if psutil returned nothing
    if not physical_ips and not other_up_ips and not route_ips:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if _is_usable_lan_ipv4(ip) and ip not in virtual_ips and ip not in other_up_ips:
                    other_up_ips.append(ip)
        except Exception:
            pass

    ordered: List[str] = []
    for ip in route_ips:
        if ip not in virtual_ips and ip not in ordered:
            ordered.append(ip)
    for ip in physical_ips:
        if ip not in ordered:
            ordered.append(ip)
    for ip in other_up_ips:
        if ip not in ordered:
            ordered.append(ip)
    return ordered


def get_primary_lan_ip() -> str:
    """Return primary non-loopback Wi-Fi/Ethernet LAN IP, or '' if none."""
    ips = get_all_lan_ips()
    return ips[0] if ips else ""


def prune_stale_peers(max_age_seconds: float = 15.0) -> None:
    """Purge peers older than max_age_seconds from PEER_REGISTRY, preserving this host's self entry."""
    now = time.time()
    self_id = SERVER_STATE.get("numeric_id", "")
    stale = [
        pid for pid, data in list(PEER_REGISTRY.items())
        if pid != self_id and (now - data.get("last_seen", 0)) > max_age_seconds
    ]
    for pid in stale:
        PEER_REGISTRY.pop(pid, None)


async def check_peer_liveness(ip: str, port: int, timeout: float = 0.35) -> bool:
    """Fast non-blocking TCP socket probe to verify the peer is physically accepting connections."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


def run_udp_discovery_listener():
    """Background listener for LAN AnyDesk UDP broadcast beacons."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", UDP_DISCOVERY_PORT))
        sock.settimeout(1.0)
        logger.info(f"UDP Discovery listener active on port {UDP_DISCOVERY_PORT}.")
    except Exception as e:
        logger.warning(f"Could not bind UDP discovery listener: {e}")
        sock.close()
        return

    while True:
        try:
            data, addr = sock.recvfrom(2048)
            msg = json.loads(data.decode("utf-8"))
            peer_id = str(msg.get("id", "")).strip()
            if peer_id and len(peer_id) in (9, 12) and peer_id.isdigit():
                PEER_REGISTRY[peer_id] = {
                    "ip": msg.get("ip", addr[0]),
                    "port": int(msg.get("port", 8088)),
                    "os": str(msg.get("os") or "Desktop"),
                    "last_seen": time.time(),
                }
        except socket.timeout:
            prune_stale_peers(15.0)
            continue
        except Exception:
            continue


async def run_udp_discovery_broadcaster():
    """Background worker broadcasting this device's 9-digit ID to the LAN."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    while True:
        try:
            lan_ips = get_all_lan_ips()
            primary_ip = lan_ips[0] if lan_ips else ""
            SERVER_STATE["lan_ips"] = lan_ips
            SERVER_STATE["lan_ip"] = primary_ip
            build_invite_urls()

            # Refresh self entry in local peer registry
            if SERVER_STATE.get("numeric_id") and primary_ip:
                PEER_REGISTRY[SERVER_STATE["numeric_id"]] = {
                    "ip": primary_ip,
                    "port": SERVER_STATE["port"],
                    "os": HOST_OS,
                    "last_seen": time.time(),
                }

            if primary_ip and SERVER_STATE.get("port"):
                payload = json.dumps({
                    "id": SERVER_STATE["numeric_id"],
                    "ip": primary_ip,
                    "port": SERVER_STATE["port"],
                    "os": HOST_OS,
                }).encode("utf-8")

                sock.sendto(payload, ("255.255.255.255", UDP_DISCOVERY_PORT))

                parts = primary_ip.split(".")
                if len(parts) == 4 and parts[0] != "127":
                    subnet_bc = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
                    sock.sendto(payload, (subnet_bc, UDP_DISCOVERY_PORT))

        except Exception as e:
            logger.debug(f"UDP broadcast tick: {e}")

        await asyncio.sleep(1.5)


# Minimal fallback page if web/index.html is missing on disk or _MEIPASS bundle
HTML_DASHBOARD = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Deskline - Web Assets Missing</title>
    <style>
        body {
            margin: 0;
            min-height: 100vh;
            display: grid;
            place-items: center;
            background: #090b10;
            color: #f8fafc;
            font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
            padding: 24px;
        }
        .card {
            max-width: 520px;
            background: #0f1420;
            border: 1px solid #1e293b;
            border-radius: 12px;
            padding: 24px;
            line-height: 1.5;
        }
        h1 { margin: 0 0 8px; font-size: 20px; color: #ef4444; }
        p { margin: 0 0 12px; color: #94a3b8; font-size: 14px; }
        code { background: #141b2b; color: #f8fafc; padding: 2px 6px; border-radius: 4px; }
    </style>
</head>
<body>
    <main class="card">
        <h1>Deskline Web UI Not Found</h1>
        <p>Could not locate <code>web/index.html</code> in the application directory or bundled runtime resources.</p>
        <p>Verify that <code>web/index.html</code> exists alongside <code>open_desk.py</code> (or is bundled via <code>--add-data=web;web</code>) and reload this page.</p>
    </main>
</body>
</html>
"""


def _web_dir_candidates() -> List[str]:
    """Return ordered candidate directories for web assets (frozen _MEIPASS, script dir, exe dir, cwd)."""
    candidates: List[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "web"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "web"))
    candidates.append(os.path.join(os.getcwd(), "web"))
    candidates.append(os.path.abspath("./web"))
    deduped: List[str] = []
    for c in candidates:
        norm = os.path.normpath(c)
        if norm not in deduped:
            deduped.append(norm)
    return deduped


def get_web_dir_path() -> Optional[str]:
    """Resolve directory containing web assets (preferring directory containing index.html)."""
    candidates = _web_dir_candidates()
    for c in candidates:
        if os.path.isfile(os.path.join(c, "index.html")):
            return c
    for c in candidates:
        if os.path.isdir(c):
            return c
    return None


def get_web_index_path() -> Optional[str]:
    """Resolve path to web/index.html across _MEIPASS frozen bundle and local ./web/index.html."""
    for c in _web_dir_candidates():
        cand = os.path.join(c, "index.html")
        if os.path.isfile(cand):
            return cand
    return None


QUALITY_PRESETS: Dict[str, dict] = {
    "fast": {"fps": 60, "scale": 0.50, "quality": 45, "max_w": 1280, "max_h": 720, "mode": "gaming", "bitrate_mbps": 12},
    "balanced": {"fps": 60, "scale": 0.75, "quality": 65, "max_w": 1920, "max_h": 1080, "mode": "gaming", "bitrate_mbps": 18},
    "crisp": {"fps": 60, "scale": 1.00, "quality": 85, "max_w": 3840, "max_h": 2160, "mode": "gaming", "bitrate_mbps": 30},
    "game": {"fps": 60, "scale": 1.00, "quality": 78, "max_w": 1920, "max_h": 1080, "mode": "gaming", "bitrate_mbps": 25},
}

STREAM_PROFILES: Dict[str, dict] = {
    "work60": {"mode": "work", "resolution": "1080p", "target_fps": 60, "max_bitrate_mbps": 15},
    "smooth90": {"mode": "work", "resolution": "1080p", "target_fps": 90, "max_bitrate_mbps": 25},
    "pro120": {"mode": "work", "resolution": "1440p", "target_fps": 120, "max_bitrate_mbps": 45},
    "gaming144": {"mode": "gaming", "resolution": "1080p", "target_fps": 144, "max_bitrate_mbps": 60},
}


def build_stream_config_payload() -> dict:
    """Return normalized current stream configuration and live capture/encode metrics."""
    mode = str(SERVER_STATE.get("stream_mode", "gaming") or "gaming")
    resolution = str(SERVER_STATE.get("stream_resolution", "native") or "native")
    auto_scale_resolution = bool(SERVER_STATE.get("auto_scale_resolution", False))
    target_fps = int(SERVER_STATE.get("target_fps", 60) or 60)
    max_bitrate_mbps = int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25)
    codec = str(SERVER_STATE.get("preferred_codec", "auto") or "auto")
    return {
        "mode": mode,
        "resolution": resolution,
        "auto_scale_resolution": auto_scale_resolution,
        "target_fps": target_fps,
        "max_bitrate_mbps": max_bitrate_mbps,
        "codec": codec,
        "stream_mode": mode,
        "stream_resolution": resolution,
        "stream_target_fps": target_fps,
        "stream_bitrate_mbps": max_bitrate_mbps,
        "stream_codec": codec,
        "capture_ms": round(float(SERVER_STATE.get("capture_ms", 0.0) or 0.0), 2),
        "encode_ms": round(float(SERVER_STATE.get("encode_ms", 0.0) or 0.0), 2),
        "effective_bitrate_mbps": round(float(SERVER_STATE.get("effective_bitrate_mbps", 0.0) or 0.0), 2),
        "output_resolution": str(SERVER_STATE.get("output_resolution", "") or ""),
        "adaptive_idle": bool(SERVER_STATE.get("adaptive_idle", False)),
        "media_engine": str(SERVER_STATE.get("media_engine", "python_webrtc") or "python_webrtc"),
        "gpu_adapter": str(SERVER_STATE.get("gpu_adapter", "") or ""),
        "sidecar_available": bool(SERVER_STATE.get("sidecar_available", False)),
        "sidecar_active": bool(SERVER_STATE.get("sidecar_active", False)),
        "active_bitrate_mbps": int(SERVER_STATE.get("active_bitrate_mbps", max_bitrate_mbps) or max_bitrate_mbps),
        "congestion_state": str(SERVER_STATE.get("congestion_state", "optimal") or "optimal"),
        "transport_mode": str(SERVER_STATE.get("transport_mode", "p2p_auto") or "p2p_auto"),
        "client_renderer": str(SERVER_STATE.get("client_renderer", "auto") or "auto"),
        "dropped_frames": int(SERVER_STATE.get("dropped_frames", 0) or 0),
        "packet_loss_pct": round(float(SERVER_STATE.get("packet_loss_pct", 0.0) or 0.0), 2),
        "jitter_ms": round(float(SERVER_STATE.get("jitter_ms", 0.0) or 0.0), 2),
        "client_width": int(SERVER_STATE.get("client_width", 0) or 0),
        "client_height": int(SERVER_STATE.get("client_height", 0) or 0),
        "idd_installed": bool(SERVER_STATE.get("idd_installed", False)),
        "display_mode_overridden": bool(SERVER_STATE.get("display_mode_overridden", False)),
        "active_display_mode": str(SERVER_STATE.get("active_display_mode", "") or ""),
        "audio_enabled": bool(SERVER_STATE.get("audio_enabled", True)),
        "audio_muted": bool(SERVER_STATE.get("audio_muted", False)),
        "audio_available": bool(SERVER_STATE.get("audio_available", False)),
        "audio_device": str(SERVER_STATE.get("audio_device", "") or ""),
    }


def _get_virtual_display_manager() -> Any:
    """Safely import and return virtual_display.get_manager(), or None if unavailable."""
    try:
        import virtual_display
        get_mgr = getattr(virtual_display, "get_manager", None)
        if callable(get_mgr):
            return get_mgr()
    except Exception as e:
        logger.debug(f"virtual_display unavailable: {e}")
    return None


def _format_active_display_mode(active_display: Any) -> str:
    """Format an active_display dict into a compact 'WxH @ Hz' label."""
    if not isinstance(active_display, dict):
        return ""
    try:
        w = int(active_display.get("active_width", 0) or 0)
        h = int(active_display.get("active_height", 0) or 0)
        hz = int(active_display.get("active_hz", 0) or 0)
    except Exception:
        return ""
    if w <= 0 or h <= 0:
        return ""
    return f"{w}x{h} @ {hz}Hz" if hz > 0 else f"{w}x{h}"


def _sync_display_state_from_status(status: Any) -> None:
    """Synchronize SERVER_STATE display/IDD metadata from a virtual_display status dict."""
    if not isinstance(status, dict):
        return
    if "idd_installed" in status:
        SERVER_STATE["idd_installed"] = bool(status.get("idd_installed", False))
    if "mode_overridden" in status:
        SERVER_STATE["display_mode_overridden"] = bool(status.get("mode_overridden", False))
    active_disp = status.get("active_display")
    formatted = _format_active_display_mode(active_disp)
    if formatted:
        SERVER_STATE["active_display_mode"] = formatted


def _resolve_target_dimensions_safe(src_w: int, src_h: int, res_pref: str) -> Tuple[int, int]:
    """Resolve target dimensions via game_capture, safely handling client_size and older signatures."""
    w = max(2, int(src_w))
    h = max(2, int(src_h))
    norm_res = str(res_pref or "native").strip().lower()
    cw = int(SERVER_STATE.get("client_width", 0) or 0)
    ch = int(SERVER_STATE.get("client_height", 0) or 0)
    client_size = (cw, ch) if (cw > 0 and ch > 0) else None

    try:
        import game_capture
        fn = game_capture.resolve_target_dimensions
        try:
            sig = inspect.signature(fn)
            supports_client_size = "client_size" in sig.parameters
        except Exception:
            supports_client_size = False

        if supports_client_size:
            return fn(w, h, norm_res, client_size=client_size)

        if norm_res in ("match_client", "match", "client", "viewport") and client_size is not None:
            cw_c = max(320, min(3840, cw))
            ch_c = max(240, min(2160, ch))
            return max(2, cw_c - (cw_c % 2)), max(2, ch_c - (ch_c % 2))
        return fn(w, h, norm_res)
    except Exception:
        if norm_res in ("match_client", "match", "client", "viewport") and client_size is not None:
            cw_c = max(320, min(3840, cw))
            ch_c = max(240, min(2160, ch))
            return max(2, cw_c - (cw_c % 2)), max(2, ch_c - (ch_c % 2))
        return max(2, w - (w % 2)), max(2, h - (h % 2))


def _reconfigure_live_encoders() -> None:
    """Propagate current SERVER_STATE stream config to WebRTC encoder and native GPU sidecar."""
    try:
        running_loop = asyncio.get_running_loop()
        if not running_loop.is_running():
            running_loop = None
    except RuntimeError:
        running_loop = None

    try:
        import webrtc_gaming
        fps_v = int(SERVER_STATE.get("target_fps", 60) or 60)
        mbps_v = int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25)
        codec_v = str(SERVER_STATE.get("preferred_codec", "auto") or "auto")
        mode_v = str(SERVER_STATE.get("stream_mode", "gaming") or "gaming")

        def _apply_wg_cfg() -> None:
            info = webrtc_gaming.configure_encoder_stream(
                target_fps=fps_v,
                max_bitrate_mbps=mbps_v,
                codec=codec_v,
                mode=mode_v,
            )
            if isinstance(info, dict):
                engine = str(SERVER_STATE.get("media_engine", "") or "")
                if engine == "ws_jpeg":
                    SERVER_STATE["video_codec"] = "WS JPEG"
                    SERVER_STATE["codec_hardware"] = False
                elif WEBRTC_PEER_CONNECTIONS and engine == "python_webrtc" and SERVER_STATE.get("video_codec") == "VP8":
                    SERVER_STATE["codec_hardware"] = False
                else:
                    SERVER_STATE["video_codec"] = str(info.get("codec", SERVER_STATE.get("video_codec", "VP8")))
                    SERVER_STATE["codec_hardware"] = bool(info.get("hardware", False))

        if running_loop is not None and not getattr(webrtc_gaming, "_PATCHED", False):
            running_loop.run_in_executor(None, _apply_wg_cfg)
        else:
            _apply_wg_cfg()
    except Exception:
        pass

    try:
        import media_sidecar
        mgr = media_sidecar.get_global_sidecar()
        SERVER_STATE["sidecar_available"] = mgr.is_available()
        if mgr.is_running() and bool(SERVER_STATE.get("sidecar_active", False)):
            src_w, src_h = 1920, 1080
            with LATEST_FRAME_LOCK:
                if LATEST_RAW_FRAME is not None:
                    src_h, src_w = LATEST_RAW_FRAME.shape[:2]
            out_w, out_h = _resolve_target_dimensions_safe(
                src_w, src_h, str(SERVER_STATE.get("stream_resolution", "native") or "native")
            )
            pref_c = str(SERVER_STATE.get("preferred_codec", "auto") or "auto")
            cfg_dict = {
                "width": out_w,
                "height": out_h,
                "fps": int(SERVER_STATE.get("target_fps", 60) or 60),
                "bitrate_mbps": int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25),
                "mode": str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
                "codec": "h264" if pref_c == "auto" else pref_c,
            }
            with _SIDECAR_RECONFIG_LOCK:
                global _PENDING_SIDECAR_CFG
                cur_m_cfg = dict(getattr(mgr, "_config", {}) or {})
                matches_live = all(cur_m_cfg.get(k) == v for k, v in cfg_dict.items())
                matches_pending = (_PENDING_SIDECAR_CFG == cfg_dict)
                if matches_live or matches_pending:
                    should_dispatch = False
                else:
                    _PENDING_SIDECAR_CFG = dict(cfg_dict)
                    should_dispatch = True

            if should_dispatch:
                def _do_mgr_configure(target_cfg: Dict[str, Any] = cfg_dict) -> None:
                    try:
                        mgr.configure(target_cfg)
                    finally:
                        with _SIDECAR_RECONFIG_LOCK:
                            global _PENDING_SIDECAR_CFG
                            if _PENDING_SIDECAR_CFG == target_cfg:
                                _PENDING_SIDECAR_CFG = None

                if running_loop is not None:
                    running_loop.run_in_executor(None, _do_mgr_configure)
                else:
                    _do_mgr_configure()
    except Exception:
        pass


def _apply_display_preset_and_sync(
    preset: str,
    width: int = 0,
    height: int = 0,
    refresh_hz: int = 0,
    device_name: str = "",
) -> dict:
    """Apply a virtual_display preset, sync SERVER_STATE, reconfigure encoders/sidecar, and notify GUI."""
    mgr = _get_virtual_display_manager()
    if mgr is None:
        return {"ok": False, "error": "virtual_display unavailable"}

    norm_preset = str(preset or "").strip()
    res = mgr.apply_preset(
        norm_preset,
        width=int(width or 0),
        height=int(height or 0),
        refresh_hz=int(refresh_hz or 0),
        device_name=str(device_name or ""),
    )
    if not isinstance(res, dict):
        res = {"ok": False, "error": "Invalid response from virtual_display.apply_preset"}

    status = res.get("status")
    if not isinstance(status, dict):
        try:
            status = mgr.get_status()
        except Exception:
            status = {}
    _sync_display_state_from_status(status)

    os_switched = bool(res.get("os_mode_switched", False))
    stream_override = res.get("stream_override")
    if not isinstance(stream_override, dict) and isinstance(status, dict):
        svo = status.get("stream_viewport_override")
        if isinstance(svo, dict):
            stream_override = svo

    if norm_preset.lower() == "restore" or bool(res.get("restored", False)):
        if str(SERVER_STATE.get("stream_resolution", "")).lower() == "match_client":
            SERVER_STATE["stream_resolution"] = "native"
        SERVER_STATE["client_width"] = 0
        SERVER_STATE["client_height"] = 0
        active_disp = status.get("active_display") if isinstance(status, dict) else {}
        if isinstance(active_disp, dict):
            ahz = int(active_disp.get("active_hz", 0) or 0)
            if ahz > 0:
                SERVER_STATE["target_fps"] = max(1, min(240, ahz))
    elif os_switched:
        active_disp = status.get("active_display") if isinstance(status, dict) else {}
        aw = int((active_disp or {}).get("active_width", 0) or width or 0)
        ah = int((active_disp or {}).get("active_height", 0) or height or 0)
        ahz = int((active_disp or {}).get("active_hz", 0) or refresh_hz or 0)
        if aw > 0 and ah > 0:
            SERVER_STATE["client_width"] = aw
            SERVER_STATE["client_height"] = ah
        if norm_preset.lower() == "match_client":
            SERVER_STATE["stream_resolution"] = "match_client"
        else:
            SERVER_STATE["stream_resolution"] = "native"
        if ahz > 0:
            SERVER_STATE["target_fps"] = max(1, min(240, ahz))
    elif isinstance(stream_override, dict):
        ow = int(stream_override.get("width", 0) or 0)
        oh = int(stream_override.get("height", 0) or 0)
        ofps = int(stream_override.get("fps", 0) or 0)
        if ow > 0 and oh > 0:
            SERVER_STATE["client_width"] = ow
            SERVER_STATE["client_height"] = oh
        p_low = norm_preset.lower()
        if p_low == "1080p144":
            SERVER_STATE["stream_resolution"] = "1080p"
        elif p_low in ("4k120", "4k144"):
            SERVER_STATE["stream_resolution"] = "4k"
        else:
            SERVER_STATE["stream_resolution"] = "match_client"
        if ofps > 0:
            SERVER_STATE["target_fps"] = max(1, min(240, ofps))

    _reconfigure_live_encoders()
    emit_gui_status_update()
    return res


def _restore_display_on_disconnect_safe() -> dict:
    """Safely restore display mode when all remote sessions disconnect or host exits."""
    mgr = _get_virtual_display_manager()
    if mgr is None:
        return {"ok": False, "restored": False}
    try:
        res = mgr.restore_on_disconnect()
        if isinstance(res, dict):
            status = res.get("status")
            if not isinstance(status, dict):
                try:
                    status = mgr.get_status()
                except Exception:
                    status = {}
            _sync_display_state_from_status(status)
            if res.get("restored"):
                if str(SERVER_STATE.get("stream_resolution", "")).lower() == "match_client":
                    SERVER_STATE["stream_resolution"] = "native"
                SERVER_STATE["client_width"] = 0
                SERVER_STATE["client_height"] = 0
                emit_gui_status_update()
            return res
    except Exception as e:
        logger.debug(f"virtual_display restore_on_disconnect note: {e}")
    return {"ok": False, "restored": False}


def _recover_display_crash_safe() -> bool:
    """Safely run virtual_display crash recovery and initial status sync at startup."""
    mgr = _get_virtual_display_manager()
    if mgr is None:
        return False
    recovered = False
    try:
        recovered = bool(mgr.recover_from_crash_if_needed())
    except Exception as e:
        logger.debug(f"virtual_display recover_from_crash_if_needed note: {e}")
    try:
        _sync_display_state_from_status(mgr.get_status())
    except Exception as e:
        logger.debug(f"virtual_display initial get_status note: {e}")
    return recovered


def _apply_dynamic_bitrate(new_mbps: int) -> None:
    """Propagate live congestion-controlled bitrate cleanly without restarting or blocking the event loop."""
    clamped = max(2, min(120, int(new_mbps)))
    SERVER_STATE["active_bitrate_mbps"] = clamped

    def _apply_sync() -> None:
        try:
            import media_sidecar
            mgr = media_sidecar.get_global_sidecar()
            if mgr.is_running() and bool(SERVER_STATE.get("sidecar_active", False)):
                mgr.update_bitrate(clamped)
        except Exception:
            pass
        try:
            import webrtc_gaming
            webrtc_gaming.configure_encoder_stream(
                target_fps=int(SERVER_STATE.get("target_fps", 60) or 60),
                max_bitrate_mbps=clamped,
                codec=str(SERVER_STATE.get("preferred_codec", "auto") or "auto"),
                mode=str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
            )
        except Exception:
            pass

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        loop.run_in_executor(None, _apply_sync)
    else:
        _apply_sync()


def handle_client_net_feedback(feedback: Dict[str, Any]) -> Optional[int]:
    """Process client net_feedback telemetry and run AIMD congestion control."""
    if not isinstance(feedback, dict):
        return None
    if feedback.get("rtt_ms") is not None:
        try:
            SERVER_STATE["current_rtt_ms"] = max(0, int(round(float(feedback["rtt_ms"]))))
        except Exception:
            pass
    if feedback.get("jitter_ms") is not None:
        try:
            SERVER_STATE["jitter_ms"] = max(0.0, float(feedback["jitter_ms"]))
        except Exception:
            pass
    if feedback.get("packet_loss_pct") is not None:
        try:
            SERVER_STATE["packet_loss_pct"] = max(0.0, float(feedback["packet_loss_pct"]))
        except Exception:
            pass
    if feedback.get("dropped_total") is not None:
        try:
            SERVER_STATE["dropped_frames"] = max(0, int(feedback["dropped_total"]))
        except Exception:
            pass
    elif feedback.get("dropped_frames") is not None:
        try:
            SERVER_STATE["dropped_frames"] = int(SERVER_STATE.get("dropped_frames", 0) or 0) + max(0, int(feedback["dropped_frames"]))
        except Exception:
            pass
    if feedback.get("transport_mode"):
        SERVER_STATE["transport_mode"] = str(feedback["transport_mode"])[:32]
    if feedback.get("renderer"):
        SERVER_STATE["client_renderer"] = str(feedback["renderer"])[:32]

    new_mbps = CONGESTION_CONTROLLER.record_feedback(feedback)
    snap = CONGESTION_CONTROLLER.snapshot()
    SERVER_STATE["congestion_state"] = str(snap["state"])
    SERVER_STATE["active_bitrate_mbps"] = int(snap["active_mbps"])
    if new_mbps is not None:
        _apply_dynamic_bitrate(new_mbps)
        emit_gui_status_update()
    return new_mbps


def handle_client_keyframe_request() -> bool:
    """Rate-limited IDR keyframe trigger for instant recovery from frame drops."""
    global _LAST_KEYFRAME_REQ_MONO
    now = time.monotonic()
    if (now - _LAST_KEYFRAME_REQ_MONO) < 0.25:
        return False
    _LAST_KEYFRAME_REQ_MONO = now
    try:
        import media_sidecar
        mgr = media_sidecar.get_global_sidecar()
        if not mgr.is_running():
            return False

        def _force_kf_safe() -> bool:
            try:
                return bool(mgr.force_keyframe())
            except Exception:
                return False

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            loop.run_in_executor(None, _force_kf_safe)
            return True
        return _force_kf_safe()
    except Exception:
        pass
    return False


def apply_stream_config(data: dict) -> dict:
    """Apply stream profile/mode/resolution/FPS/bitrate updates and reconfigure the live encoder."""
    cfg = dict(data or {})
    SERVER_STATE["dropped_frames"] = 0
    prof_key = str(cfg.get("profile", "") or "").strip().lower()
    if prof_key in STREAM_PROFILES:
        merged = dict(STREAM_PROFILES[prof_key])
        merged.update({k: v for k, v in cfg.items() if k != "profile"})
        cfg = merged

    if "mode" in cfg and cfg["mode"] is not None:
        raw_mode = str(cfg["mode"]).strip().lower()
        SERVER_STATE["stream_mode"] = "work" if raw_mode == "work" else "gaming"

    if "auto_scale_resolution" in cfg and cfg["auto_scale_resolution"] is not None:
        SERVER_STATE["auto_scale_resolution"] = bool(cfg["auto_scale_resolution"])

    if "client_width" in cfg and cfg["client_width"] is not None:
        try:
            SERVER_STATE["client_width"] = max(0, min(7680, int(round(float(cfg["client_width"])))))
        except Exception:
            pass

    if "client_height" in cfg and cfg["client_height"] is not None:
        try:
            SERVER_STATE["client_height"] = max(0, min(4320, int(round(float(cfg["client_height"])))))
        except Exception:
            pass

    if "resolution" in cfg and cfg["resolution"] is not None:
        raw_r = str(cfg["resolution"]).strip().lower()
        try:
            import game_capture
            norm_r = game_capture.normalize_resolution_name(raw_r)
            if raw_r in ("match_client", "match", "client", "viewport") and norm_r == "native":
                norm_r = "match_client"
            SERVER_STATE["stream_resolution"] = norm_r
        except Exception:
            SERVER_STATE["stream_resolution"] = (
                raw_r if raw_r in ("native", "270p", "324p", "360p", "480p", "540p", "720p", "1080p", "1440p", "4k", "match_client") else "native"
            )

    if "target_fps" in cfg and cfg["target_fps"] is not None:
        try:
            fps_val = max(1, min(240, int(cfg["target_fps"])))
            SERVER_STATE["target_fps"] = fps_val
        except Exception:
            pass

    if "max_bitrate_mbps" in cfg and cfg["max_bitrate_mbps"] is not None:
        try:
            mbps = max(4, min(120, int(cfg["max_bitrate_mbps"])))
            SERVER_STATE["max_bitrate_mbps"] = mbps
            CONGESTION_CONTROLLER.set_user_ceiling(mbps)
            SERVER_STATE["active_bitrate_mbps"] = mbps
            SERVER_STATE["congestion_state"] = "optimal"
        except Exception:
            pass

    if "codec" in cfg and cfg["codec"] is not None:
        raw_c = str(cfg["codec"]).strip().lower()
        if raw_c in ("auto", "h264", "hevc"):
            SERVER_STATE["preferred_codec"] = raw_c

    _reconfigure_live_encoders()

    emit_gui_status_update()
    return {"status": "ok", **build_stream_config_payload()}


def get_active_preset_config() -> dict:
    """Return active QUALITY_PRESETS entry merged with live stream target_fps."""
    preset = str(SERVER_STATE.get("quality_preset", "balanced") or "balanced").strip().lower()
    cfg = dict(QUALITY_PRESETS.get(preset, QUALITY_PRESETS["balanced"]))
    if "target_fps" in SERVER_STATE:
        cfg["fps"] = int(SERVER_STATE.get("target_fps", cfg["fps"]) or cfg["fps"])
    return cfg


def _compute_effective_dimensions(src_w: int, src_h: int, for_webrtc: bool = False) -> Tuple[int, int]:
    """Compute output dimensions honoring explicit stream resolution, quality preset, and adaptive downscale."""
    global _ADAPTIVE_DOWNSCALE_UNTIL
    res_pref = str(SERVER_STATE.get("stream_resolution", "native") or "native").strip().lower()
    preset = str(SERVER_STATE.get("quality_preset", "balanced") or "balanced").strip().lower()
    cfg = QUALITY_PRESETS.get(preset, QUALITY_PRESETS["balanced"])
    now = time.time()

    if res_pref != "native":
        return _resolve_target_dimensions_safe(src_w, src_h, res_pref)

    if preset == "game":
        max_w = int(cfg["max_w"])
        max_h = int(cfg["max_h"])
        if bool(SERVER_STATE.get("auto_scale_resolution", False)):
            rtt_ms = int(SERVER_STATE.get("current_rtt_ms", 0) or 0)
            if rtt_ms > 120 or _ROLLING_FRAME_INTERVAL_MS > 28.5:
                _ADAPTIVE_DOWNSCALE_UNTIL = now + 3.0
            if now < _ADAPTIVE_DOWNSCALE_UNTIL:
                max_w, max_h = 1280, 720
        else:
            _ADAPTIVE_DOWNSCALE_UNTIL = 0.0
        ratio = min(1.0, max_w / max(1, src_w), max_h / max(1, src_h))
        out_w = max(2, int(src_w * ratio))
        out_h = max(2, int(src_h * ratio))
    else:
        curr_scale = float(SERVER_STATE.get("scale", cfg["scale"]) or cfg["scale"])
        if curr_scale == 1.0:
            out_w, out_h = src_w, src_h
        else:
            out_w = max(100, int(src_w * curr_scale))
            out_h = max(100, int(src_h * curr_scale))

    if for_webrtc:
        out_w = max(2, out_w - (out_w % 2))
        out_h = max(2, out_h - (out_h % 2))
    return out_w, out_h


def apply_quality_preset(preset: str) -> str:
    """Apply named quality preset ('fast' | 'balanced' | 'crisp' | 'game') to SERVER_STATE."""
    norm = str(preset or "balanced").strip().lower()
    if norm not in QUALITY_PRESETS:
        norm = "balanced"
    cfg = QUALITY_PRESETS[norm]
    SERVER_STATE["quality"] = int(cfg["quality"])
    SERVER_STATE["scale"] = float(cfg["scale"])
    SERVER_STATE["quality_preset"] = norm
    SERVER_STATE["stream_mode"] = str(cfg.get("mode", "gaming"))
    SERVER_STATE["target_fps"] = max(int(cfg.get("fps", 60)), int(SERVER_STATE.get("target_fps", 60) or 60))
    SERVER_STATE["max_bitrate_mbps"] = int(cfg.get("bitrate_mbps", 25))
    CONGESTION_CONTROLLER.set_user_ceiling(SERVER_STATE["max_bitrate_mbps"])
    SERVER_STATE["active_bitrate_mbps"] = SERVER_STATE["max_bitrate_mbps"]
    SERVER_STATE["congestion_state"] = "optimal"
    _reconfigure_live_encoders()
    return norm


def apply_settings_payload(data: dict) -> dict:
    """Apply pin, require_approval, and quality_preset updates cleanly to SERVER_STATE."""
    if "require_approval" in data:
        SERVER_STATE["require_approval"] = bool(data["require_approval"])
    elif "approval_mode" in data:
        SERVER_STATE["require_approval"] = bool(data["approval_mode"])
    if "pin" in data and data["pin"] is not None:
        SERVER_STATE["pin"] = str(data["pin"]).strip()
    preset = data.get("quality_preset") or data.get("quality") or data.get("preset")
    if isinstance(preset, str) and preset.strip():
        apply_quality_preset(preset)
    emit_gui_status_update()
    return {
        "status": "ok",
        "require_approval": bool(SERVER_STATE.get("require_approval", True)),
        "pin_required": bool(SERVER_STATE.get("pin")),
        "quality": SERVER_STATE["quality"],
        "scale": SERVER_STATE["scale"],
        "quality_preset": SERVER_STATE.get("quality_preset", "balanced"),
    }


def check_windows_firewall_rule(port: int) -> bool:
    """Check whether Windows Firewall explicitly has an enabled Inbound Allow rule for this port."""
    if HOST_OS != "win32":
        return True
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    for rule_name in ("Deskline Server", "OpenDesk Server"):
        try:
            res = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule", f"name={rule_name}", "verbose"],
                capture_output=True,
                text=True,
                timeout=3.0,
                creationflags=flags,
            )
            if res.returncode != 0 or not res.stdout:
                continue
            stdout = res.stdout
            has_enabled = bool(re.search(r"(?im)^\s*Enabled\s*:\s*Yes\b", stdout))
            has_inbound = bool(re.search(r"(?im)^\s*Direction\s*:\s*In\b", stdout))
            has_allow = bool(re.search(r"(?im)^\s*Action\s*:\s*Allow\b", stdout))
            port_match = re.search(rf"(?im)^\s*LocalPort\s*:.*\b{int(port)}\b", stdout)
            if has_enabled and has_inbound and has_allow and port_match:
                return True
        except Exception as e:
            logger.debug(f"Firewall rule check note ({rule_name}): {e}")
    return False


def ensure_admin_firewall_rules_silent(port: int) -> bool:
    """Silently ensure Windows Firewall inbound Allow rules exist when running elevated."""
    if HOST_OS != "win32":
        return True
    port_i = int(port or SERVER_STATE.get("port", 8088) or 8088)
    if not is_running_as_admin():
        return check_windows_firewall_rule(port_i)
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        exe_path = os.path.abspath(sys.executable)
        commands = [
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=OpenDesk Engine Program"],
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=Deskline Engine Program"],
            [
                "netsh", "advfirewall", "firewall", "add", "rule",
                "name=Deskline Engine Program", "dir=in", "action=allow",
                f"program={exe_path}", "enable=yes",
            ],
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=OpenDesk Server"],
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=Deskline Server"],
            [
                "netsh", "advfirewall", "firewall", "add", "rule",
                "name=Deskline Server", "dir=in", "action=allow",
                "protocol=TCP", f"localport={port_i}", "enable=yes",
            ],
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=OpenDesk Discovery UDP"],
            ["netsh", "advfirewall", "firewall", "delete", "rule", "name=Deskline Discovery UDP"],
            [
                "netsh", "advfirewall", "firewall", "add", "rule",
                "name=Deskline Discovery UDP", "dir=in", "action=allow",
                "protocol=UDP", f"localport={UDP_DISCOVERY_PORT}", "enable=yes",
            ],
        ]
        for cmd in commands:
            subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=flags,
            )
        return check_windows_firewall_rule(port_i)
    except Exception as e:
        logger.debug(f"Silent admin firewall setup note: {e}")
        return check_windows_firewall_rule(port_i)


def request_windows_firewall_allow(port: int) -> dict:
    """
    On Windows, check/request elevated netsh advfirewall rule 'Deskline Engine Program',
    'Deskline Server' for TCP port, and 'Deskline Discovery UDP' for UDP 8766.
    """
    port_i = int(port or SERVER_STATE.get("port", 8088) or 8088)
    if HOST_OS != "win32":
        SERVER_STATE["firewall_allowed"] = True
        emit_gui_status_update()
        return {"status": "ok", "allowed": True, "already_allowed": True, "requested": False, "port": port_i}

    if check_windows_firewall_rule(port_i):
        SERVER_STATE["firewall_allowed"] = True
        emit_gui_status_update()
        return {"status": "ok", "allowed": True, "already_allowed": True, "requested": False, "port": port_i}

    if is_running_as_admin():
        allowed_now = ensure_admin_firewall_rules_silent(port_i)
        SERVER_STATE["firewall_allowed"] = bool(allowed_now)
        emit_gui_status_update()
        return {
            "status": "ok" if allowed_now else "error",
            "allowed": bool(allowed_now),
            "already_allowed": False,
            "requested": False,
            "port": port_i,
        }

    exe_path = os.path.abspath(sys.executable)
    cmd_args = (
        f'/c netsh advfirewall firewall delete rule name="OpenDesk Engine Program" & '
        f'netsh advfirewall firewall delete rule name="Deskline Engine Program" & '
        f'netsh advfirewall firewall add rule name="Deskline Engine Program" '
        f'dir=in action=allow program="{exe_path}" enable=yes & '
        f'netsh advfirewall firewall delete rule name="OpenDesk Server" & '
        f'netsh advfirewall firewall delete rule name="Deskline Server" & '
        f'netsh advfirewall firewall add rule name="Deskline Server" '
        f'dir=in action=allow protocol=TCP localport={port_i} enable=yes & '
        f'netsh advfirewall firewall delete rule name="OpenDesk Discovery UDP" & '
        f'netsh advfirewall firewall delete rule name="Deskline Discovery UDP" & '
        f'netsh advfirewall firewall add rule name="Deskline Discovery UDP" '
        f'dir=in action=allow protocol=UDP localport={UDP_DISCOVERY_PORT} enable=yes'
    )
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", cmd_args, None, 0)
    except Exception as e:
        logger.warning(f"ShellExecuteW firewall request failed: {e}")
        return {"status": "error", "allowed": False, "requested": False, "port": port_i, "error": str(e)}

    if rc <= 32:
        return {
            "status": "error",
            "allowed": False,
            "requested": False,
            "port": port_i,
            "error": f"Elevation canceled or failed (ShellExecuteW={rc})",
        }

    def _poll_firewall_status():
        for delay in (1.0, 2.0, 3.0):
            time.sleep(delay)
            if check_windows_firewall_rule(port_i):
                SERVER_STATE["firewall_allowed"] = True
                emit_gui_status_update()
                if NATIVE_GUI_BRIDGE is not None:
                    try:
                        NATIVE_GUI_BRIDGE.sig_toast.emit(f"Windows Firewall allowed port {port_i}.", "success")
                    except Exception:
                        pass
                return

    threading.Thread(target=_poll_firewall_status, name="FirewallCheck", daemon=True).start()
    return {
        "status": "ok",
        "allowed": bool(SERVER_STATE.get("firewall_allowed", False)),
        "already_allowed": False,
        "requested": True,
        "port": port_i,
    }


async def handle_index(request: web.Request) -> web.Response:
    """Serve the AnyDesk Web App UI (web/index.html if present, else clean fallback error page)."""
    web_file = get_web_index_path()
    if web_file:
        try:
            with open(web_file, "r", encoding="utf-8") as f:
                content = f.read()
            return web.Response(
                text=content,
                content_type="text/html",
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
                    "Pragma": "no-cache",
                    "Expires": "0",
                }
            )
        except Exception as e:
            logger.warning(f"Error reading {web_file}: {e}, falling back to minimal error page.")

    return web.Response(
        text=HTML_DASHBOARD,
        content_type="text/html",
        status=200 if web_file is None else 500,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        }
    )


async def handle_status(request: web.Request) -> web.Response:
    """Return live server status, connectivity, and active endpoints (sanitized for remote requests)."""
    now = time.time()
    is_local = is_local_host_request(request)
    invite_info = get_local_invite_payload()
    sessions_snap = get_active_sessions_snapshot()
    payload = {
        "app_name": "Deskline",
        "status": "online",
        "numeric_id": SERVER_STATE["numeric_id"],
        "formatted_id": format_id(SERVER_STATE["numeric_id"]),
        "host_os": SERVER_STATE["host_os"],
        "lan_ip": SERVER_STATE.get("lan_ip", ""),
        "lan_ips": list(SERVER_STATE.get("lan_ips", []) or []),
        "port": SERVER_STATE.get("port", 0),
        "wan_url": SERVER_STATE.get("wan_url", ""),
        "wan_active": bool(SERVER_STATE.get("wan_active", False)),
        "wan_state": SERVER_STATE.get("wan_state", "disabled"),
        "active_url": get_active_share_url(),
        "firewall_allowed": bool(SERVER_STATE.get("firewall_allowed", False)),
        "pin_required": bool(SERVER_STATE.get("pin")),
        "require_approval": bool(SERVER_STATE.get("require_approval", True)),
        "quality_preset": SERVER_STATE.get("quality_preset", "balanced"),
        "connected_clients": len(connected_clients),
        "authenticated_clients": len(authenticated_clients),
        "active_sessions_count": len(sessions_snap),
        "webrtc_active": True,
        "webrtc_peers": len(WEBRTC_PEER_CONNECTIONS),
        "ice_servers": [{"urls": DEFAULT_STUN_URLS}],
        "is_local_host": is_local,
        "invite_active": bool(invite_info["invite_active"]),
        "capture_backend": SERVER_STATE.get("capture_backend", "MSS"),
        "video_codec": SERVER_STATE.get("video_codec", "VP8"),
        "codec_hardware": bool(SERVER_STATE.get("codec_hardware", False)),
        "current_fps": int(SERVER_STATE.get("current_fps", 30) or 30),
        "current_rtt_ms": int(SERVER_STATE.get("current_rtt_ms", 0) or 0),
        "foreground_game": str(SERVER_STATE.get("foreground_game", "") or ""),
        "foreground_category": str(SERVER_STATE.get("foreground_category", "desktop") or "desktop"),
        "is_admin": bool(SERVER_STATE.get("is_admin", is_running_as_admin())),
        "input_privilege": str(SERVER_STATE.get("input_privilege", "STANDARD")),
        "input_blocked": bool(SERVER_STATE.get("input_blocked", False)),
        **build_stream_config_payload(),
        "uptime": round(now - SERVER_START_TIME, 2),
    }
    if is_local:
        payload.update(invite_info)
        payload["active_sessions"] = sessions_snap
    return web.json_response(payload, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
    })


async def handle_info(request: web.Request) -> web.Response:
    """Return local host networking & OS metadata (sanitized for remote requests)."""
    is_local = is_local_host_request(request)
    invite_info = get_local_invite_payload()
    sessions_snap = get_active_sessions_snapshot()
    payload = {
        "app_name": "Deskline",
        "numeric_id": SERVER_STATE["numeric_id"],
        "formatted_id": format_id(SERVER_STATE["numeric_id"]),
        "host_os": SERVER_STATE["host_os"],
        "lan_ip": SERVER_STATE.get("lan_ip", ""),
        "lan_ips": list(SERVER_STATE.get("lan_ips", []) or []),
        "port": SERVER_STATE.get("port", 0),
        "wan_url": SERVER_STATE.get("wan_url", ""),
        "wan_active": bool(SERVER_STATE.get("wan_active", False)),
        "wan_state": SERVER_STATE.get("wan_state", "disabled"),
        "active_url": get_active_share_url(),
        "firewall_allowed": bool(SERVER_STATE.get("firewall_allowed", False)),
        "active_sessions_count": len(sessions_snap),
        "webrtc_active": True,
        "ice_servers": [{"urls": DEFAULT_STUN_URLS}],
        "pin_required": bool(SERVER_STATE.get("pin")),
        "require_approval": bool(SERVER_STATE.get("require_approval", True)),
        "quality_preset": SERVER_STATE.get("quality_preset", "balanced"),
        "is_local_host": is_local,
        "is_tunnel": bool(request.headers.get("CF-Connecting-IP") or request.headers.get("CF-Ray")),
        "invite_active": bool(invite_info["invite_active"]),
        "capture_backend": SERVER_STATE.get("capture_backend", "MSS"),
        "video_codec": SERVER_STATE.get("video_codec", "VP8"),
        "codec_hardware": bool(SERVER_STATE.get("codec_hardware", False)),
        "current_fps": int(SERVER_STATE.get("current_fps", 30) or 30),
        "foreground_game": str(SERVER_STATE.get("foreground_game", "") or ""),
        "foreground_category": str(SERVER_STATE.get("foreground_category", "desktop") or "desktop"),
        "is_admin": bool(SERVER_STATE.get("is_admin", is_running_as_admin())),
        "input_privilege": str(SERVER_STATE.get("input_privilege", "STANDARD")),
        "input_blocked": bool(SERVER_STATE.get("input_blocked", False)),
        **build_stream_config_payload(),
    }
    if is_local:
        payload.update(invite_info)
        payload["active_sessions"] = sessions_snap
    return web.json_response(payload, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
    })


async def handle_qr(request: web.Request) -> web.Response:
    """Generate and return SVG QR Code for instant mobile scan-to-connect."""
    url = (request.query.get("url") or "").strip()
    if not url:
        invite_info = get_local_invite_payload()
        if (
            is_local_host_request(request)
            and invite_info["invite_active"]
            and invite_info["invite_url"]
        ):
            url = invite_info["invite_url"]
        else:
            url = get_active_share_url()

    if not url:
        return web.json_response(
            {"error": "No shareable LAN or WAN URL available yet"},
            status=503,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    try:
        svg_data = generate_qr_svg(url)
    except Exception as e:
        return web.json_response({"error": f"Failed to generate QR code: {e}"}, status=400)

    return web.Response(
        text=svg_data,
        content_type="image/svg+xml",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
        }
    )


async def handle_tunnel_toggle(request: web.Request) -> web.Response:
    """Host-only tunnel control: preserves always-on global connection if keep_always_on is True."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    loop = asyncio.get_running_loop()
    if SERVER_STATE.get("wan_active", False):
        if tunnel_manager.keep_always_on:
            return web.json_response({
                "status": "always_on",
                "active": True,
                "wan_active": True,
                "wan_state": SERVER_STATE.get("wan_state", "online"),
                "url": SERVER_STATE.get("wan_url", ""),
            })
        tunnel_manager.stop()
        return web.json_response({
            "active": False,
            "wan_active": False,
            "wan_state": SERVER_STATE.get("wan_state", "disabled"),
            "url": "",
        })
    else:
        url = await loop.run_in_executor(None, tunnel_manager.start, SERVER_STATE["port"])
        return web.json_response({
            "active": bool(url),
            "wan_active": bool(SERVER_STATE.get("wan_active", False)),
            "wan_state": SERVER_STATE.get("wan_state", "retrying"),
            "url": url or "",
        })


async def handle_tunnel_reconnect(request: web.Request) -> web.Response:
    """Host-only: Force a clean restart of the Cloudflare WAN tunnel."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    loop = asyncio.get_running_loop()
    url = await loop.run_in_executor(None, tunnel_manager.reconnect, SERVER_STATE.get("port", 8088))
    return web.json_response({
        "status": "ok",
        "active": bool(url),
        "wan_active": bool(SERVER_STATE.get("wan_active", False)),
        "wan_state": SERVER_STATE.get("wan_state", "retrying"),
        "url": url or "",
        "wan_url": SERVER_STATE.get("wan_url", ""),
    })


async def handle_security_mode(request: web.Request) -> web.Response:
    """Host-only: Update incoming connection security mode."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
        return web.json_response(apply_settings_payload(data))
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_settings(request: web.Request) -> web.Response:
    """Host-only: Update PIN, require_approval, and quality preset."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
        return web.json_response(apply_settings_payload(data))
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_firewall_allow(request: web.Request) -> web.Response:
    """Host-only: Check/request elevated Windows Firewall inbound allow rule without blocking server."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    loop = asyncio.get_running_loop()
    port = int(SERVER_STATE.get("port", 8088) or 8088)
    result = await loop.run_in_executor(None, request_windows_firewall_allow, port)
    status_code = 200 if result.get("status") == "ok" else 400
    return web.json_response(result, status=status_code)


async def handle_approval(request: web.Request) -> web.Response:
    """Host-only: Accept or reject an incoming connection request."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
        req_id = data.get("id")
        decision = data.get("decision")
        if req_id in PENDING_APPROVALS:
            PENDING_APPROVALS[req_id]["decision"] = decision
            PENDING_APPROVALS[req_id]["event"].set()
            return web.json_response({"status": "ok"})
        return web.json_response({"error": "Request not found or expired"}, status=404)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_invite_regenerate(request: web.Request) -> web.Response:
    """Host-only: Regenerate Private Share Link invite token and reset expiry."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    return web.json_response(regenerate_invite_token())


async def handle_invite_revoke(request: web.Request) -> web.Response:
    """Host-only: Revoke active Private Share Link token."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    return web.json_response(revoke_invite_token())


async def handle_invite_config(request: web.Request) -> web.Response:
    """Host-only: Update Private Share Link security configuration."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
        return web.json_response(apply_invite_config(data))
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_system_elevate(request: web.Request) -> web.Response:
    """Host-only: Request UAC Administrator relaunch so touch works inside elevated/restricted apps."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    res = request_admin_elevation()
    if res.get("relaunching"):
        loop = asyncio.get_running_loop()

        def _delayed_exit():
            time.sleep(0.35)
            os._exit(0)

        loop.run_in_executor(None, _delayed_exit)
    status_code = 200 if res.get("status") in ("ok", "cancelled") else 400
    return web.json_response(res, status=status_code)


async def handle_stream_config(request: web.Request) -> web.Response:
    """Inspect or update stream mode, resolution, target FPS, and bitrate ceiling."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)

    if request.method == "GET":
        _sync_audio_server_state()
        payload = build_stream_config_payload()
        payload["video_codec"] = SERVER_STATE.get("video_codec", "VP8")
        payload["codec_hardware"] = bool(SERVER_STATE.get("codec_hardware", False))
        payload["capture_backend"] = SERVER_STATE.get("capture_backend", "MSS")
        return web.json_response(payload, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    try:
        data = await request.json()
        res = apply_stream_config(data if isinstance(data, dict) else {})
        await _broadcast_control_json({"type": "stream_config", **build_stream_config_payload()})
        return web.json_response(res)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


async def handle_audio_config(request: web.Request) -> web.Response:
    """Inspect or toggle host-wide audio loopback mute (local-host only for POST)."""
    if request.method == "GET":
        st = _sync_audio_server_state()
        return web.json_response({
            "audio_enabled": bool(SERVER_STATE.get("audio_enabled", True)),
            "audio_muted": bool(SERVER_STATE.get("audio_muted", False)),
            "audio_available": bool(st.get("available", False)),
            "audio_device": str(st.get("device_name", "") or ""),
        }, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
        muted = bool((data or {}).get("audio_muted", False)) if isinstance(data, dict) else False
        try:
            import wasapi_audio
            wasapi_audio.get_global_audio().set_host_muted(muted)
        except Exception:
            pass
        st = _sync_audio_server_state()
        SERVER_STATE["audio_muted"] = muted
        emit_gui_status_update()
        await _broadcast_control_json({
            "type": "audio_state",
            "host_muted": muted,
            "audio_muted": muted,
            "audio_available": bool(st.get("available", False)),
            "audio_device": str(st.get("device_name", "") or ""),
        })
        return web.json_response({
            "ok": True,
            "audio_muted": muted,
            "audio_available": bool(st.get("available", False)),
            "audio_device": str(st.get("device_name", "") or ""),
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


def _infer_client_device_label(
    user_agent: str = "",
    client_label: str = "",
    peer_ip: str = "",
    transport: str = "",
) -> str:
    """Derive a concise, enterprise-friendly device label from client metadata / User-Agent."""
    clean_custom = re.sub(r"[\r\n\t]+", " ", str(client_label or "")).strip()[:40]
    if clean_custom:
        return clean_custom

    ua = str(user_agent or "")
    ua_low = ua.lower()
    os_tag = ""
    if "iphone" in ua_low:
        os_tag = "iPhone"
    elif "ipad" in ua_low:
        os_tag = "iPad"
    elif "android" in ua_low:
        os_tag = "Android Mobile"
    elif "macintosh" in ua_low or "mac os x" in ua_low:
        os_tag = "macOS"
    elif "windows" in ua_low:
        os_tag = "Windows PC"
    elif "linux" in ua_low:
        os_tag = "Linux"

    browser_tag = ""
    if "edg/" in ua_low or "edga/" in ua_low or "edgios/" in ua_low:
        browser_tag = "Edge"
    elif "chrome/" in ua_low or "crios/" in ua_low:
        browser_tag = "Chrome"
    elif "firefox/" in ua_low or "fxios/" in ua_low:
        browser_tag = "Firefox"
    elif "safari/" in ua_low:
        browser_tag = "Safari"

    if os_tag and browser_tag:
        return f"{os_tag} ({browser_tag})"
    if os_tag:
        return os_tag
    if browser_tag:
        return f"{browser_tag} Viewer"
    if str(transport or "").lower().startswith("webrtc") and str(peer_ip or "").startswith("p2p-"):
        return "Global P2P Viewer"
    clean_ip = str(peer_ip or "").strip()
    if clean_ip in ("127.0.0.1", "::1", "localhost"):
        return "Local Browser"
    return f"Viewer ({clean_ip})" if clean_ip else "Deskline Viewer"


def _serialize_session_public(rec: dict, now: Optional[float] = None) -> dict:
    """Return UI-safe session dictionary (strips internal socket/tracker references)."""
    ts_now = float(now if now is not None else time.time())
    connected_at = float(rec.get("connected_at", ts_now) or ts_now)
    return {
        "session_id": str(rec.get("session_id", "")),
        "peer_ip": str(rec.get("peer_ip", "")),
        "device_label": str(rec.get("device_label", "Deskline Viewer")),
        "transport": str(rec.get("transport", "WebSocket")),
        "mode": str(rec.get("mode", "gaming") or "gaming"),
        "connected_at": round(connected_at, 3),
        "duration_sec": max(0, int(ts_now - connected_at)),
        "input_locked": bool(rec.get("input_locked", False)),
        "audio_muted": bool(rec.get("audio_muted", False)),
    }


def get_active_sessions_snapshot() -> List[dict]:
    """Return a clean list of currently active authenticated sessions sorted oldest first."""
    now = time.time()
    with ACTIVE_SESSIONS_LOCK:
        items = list(ACTIVE_SESSIONS.values())
    items.sort(key=lambda r: float(r.get("connected_at", 0.0) or 0.0))
    return [_serialize_session_public(r, now=now) for r in items]


def _build_auth_ok_payload(session_id: Optional[str]) -> dict:
    """Build enriched auth_ok payload so connectors see the connected host name and ID."""
    return {
        "type": "auth_ok",
        "session_id": session_id,
        "host_id": format_id(SERVER_STATE.get("numeric_id", "")),
        "host_name": socket.gethostname(),
        "host_os": HOST_OS,
    }


async def _broadcast_host_sessions_update() -> None:
    """Push real-time incoming session updates to local Host UI WebSockets."""
    if not HOST_NOTIFY_CLIENTS:
        return
    payload = json.dumps({
        "type": "active_sessions_update",
        "sessions": get_active_sessions_snapshot(),
        "fps": int(SERVER_STATE.get("current_fps", 0) or 0),
        "output_resolution": str(SERVER_STATE.get("output_resolution", "") or ""),
        "video_codec": str(SERVER_STATE.get("video_codec", "") or ""),
        "capture_backend": str(SERVER_STATE.get("capture_backend", "") or ""),
        "audio_muted": bool(SERVER_STATE.get("audio_muted", False)),
    })
    for hws in list(HOST_NOTIFY_CLIENTS):
        if not getattr(hws, "closed", True):
            try:
                await hws.send_str(payload)
            except Exception:
                HOST_NOTIFY_CLIENTS.discard(hws)


def _notify_host_sessions_changed() -> None:
    """Schedule non-blocking active_sessions_update broadcast if asyncio loop is active."""
    if not HOST_NOTIFY_CLIENTS:
        return
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_broadcast_host_sessions_update())
    except RuntimeError:
        pass


def _register_active_session(
    *,
    session_id: Optional[str] = None,
    peer_ip: str = "",
    user_agent: str = "",
    client_label: str = "",
    transport: str = "WebSocket",
    mode: str = "gaming",
    ws: Any = None,
    pc: Any = None,
    control_channel_getter: Any = None,
    tracker: Any = None,
    disconnect_fn: Any = None,
    input_locked_flag: Optional[List[bool]] = None,
    audio_muted_flag: Optional[List[bool]] = None,
) -> str:
    """Register or update an authenticated active viewer session and notify host GUI."""
    sid = str(session_id or uuid.uuid4().hex[:12])
    now = time.time()
    label = _infer_client_device_label(
        user_agent=user_agent,
        client_label=client_label,
        peer_ip=peer_ip,
        transport=transport,
    )
    with ACTIVE_SESSIONS_LOCK:
        existing = ACTIVE_SESSIONS.get(sid)
        if existing is not None:
            if client_label:
                existing["device_label"] = label
            elif user_agent and existing.get("device_label", "").startswith("Viewer"):
                existing["device_label"] = label
            existing["mode"] = str(mode or existing.get("mode", "gaming"))
            existing["transport"] = str(transport or existing.get("transport", "WebSocket"))
            existing["last_seen"] = now
        else:
            ACTIVE_SESSIONS[sid] = {
                "session_id": sid,
                "peer_ip": str(peer_ip or "unknown"),
                "device_label": label,
                "transport": str(transport or "WebSocket"),
                "mode": str(mode or "gaming"),
                "connected_at": now,
                "last_seen": now,
                "input_locked": bool(input_locked_flag[0]) if input_locked_flag else False,
                "audio_muted": bool(audio_muted_flag[0]) if audio_muted_flag else False,
                "_ws": ws,
                "_pc": pc,
                "_control_channel_getter": control_channel_getter,
                "_tracker": tracker,
                "_disconnect_fn": disconnect_fn,
                "_input_locked_flag": input_locked_flag,
                "_audio_muted_flag": audio_muted_flag,
            }
    emit_gui_status_update()
    _notify_host_sessions_changed()
    return sid


def _unregister_active_session(session_id: Optional[str]) -> None:
    """Remove an active session cleanly and emit updated host status."""
    if not session_id:
        return
    with ACTIVE_SESSIONS_LOCK:
        removed = ACTIVE_SESSIONS.pop(str(session_id), None)
    if removed is not None:
        emit_gui_status_update()
        _notify_host_sessions_changed()


async def _send_session_json(rec: dict, payload: dict) -> None:
    """Best-effort send of a JSON control payload to a specific session (WS or WebRTC DataChannel)."""
    text = json.dumps(payload)
    ws_obj = rec.get("_ws")
    if ws_obj is not None and not getattr(ws_obj, "closed", True):
        try:
            await asyncio.wait_for(ws_obj.send_str(text), timeout=1.0)
            return
        except Exception:
            pass
    getter = rec.get("_control_channel_getter")
    if callable(getter):
        try:
            ch = getter()
            if ch is not None and getattr(ch, "readyState", "") == "open":
                ch.send(text)
        except Exception:
            pass


async def _disconnect_active_sessions(
    session_id: str = "",
    disconnect_all: bool = False,
    reason: str = "Disconnected by host",
) -> int:
    """Terminate one or all active viewer sessions cleanly with zero stuck keys."""
    clean_id = str(session_id or "").strip()
    is_all = bool(disconnect_all or clean_id.lower() == "all")
    with ACTIVE_SESSIONS_LOCK:
        if is_all:
            targets = list(ACTIVE_SESSIONS.values())
            ACTIVE_SESSIONS.clear()
        elif clean_id and clean_id in ACTIVE_SESSIONS:
            targets = [ACTIVE_SESSIONS.pop(clean_id)]
        else:
            targets = []

    for rec in targets:
        sid = str(rec.get("session_id", ""))
        tracker = rec.get("_tracker")
        if tracker is not None:
            try:
                tracker.release_all()
            except Exception:
                pass
        try:
            await _send_session_json(
                rec,
                {"type": "session_terminated", "reason": str(reason or "Disconnected by host"), "session_id": sid},
            )
        except Exception:
            pass
        disc_fn = rec.get("_disconnect_fn")
        if callable(disc_fn):
            try:
                res = disc_fn(reason)
                if asyncio.iscoroutine(res):
                    await asyncio.wait_for(res, timeout=2.0)
            except Exception:
                pass
        else:
            ws_obj = rec.get("_ws")
            if ws_obj is not None and not getattr(ws_obj, "closed", True):
                try:
                    await asyncio.wait_for(
                        ws_obj.close(code=4000, message=str(reason)[:120].encode("utf-8", errors="ignore")),
                        timeout=1.5,
                    )
                except Exception:
                    pass
            pc_obj = rec.get("_pc")
            if pc_obj is not None:
                try:
                    await asyncio.wait_for(pc_obj.close(), timeout=1.5)
                except Exception:
                    pass

    if targets:
        logger.info(f"Host disconnected {len(targets)} active session(s) (reason={reason}).")
        emit_gui_status_update()
        _notify_host_sessions_changed()
    return len(targets)


async def _update_active_session_options(
    session_id: str,
    input_locked: Optional[bool] = None,
    audio_muted: Optional[bool] = None,
) -> Optional[dict]:
    """Update per-session View-Only lock and/or Mute policy and push live update to viewer."""
    clean_id = str(session_id or "").strip()
    if not clean_id:
        return None
    tracker_to_release = None
    notify_rec = None
    snap = None
    with ACTIVE_SESSIONS_LOCK:
        rec = ACTIVE_SESSIONS.get(clean_id)
        if rec is None:
            return None
        if input_locked is not None:
            locked_b = bool(input_locked)
            rec["input_locked"] = locked_b
            flag = rec.get("_input_locked_flag")
            if isinstance(flag, list) and flag:
                flag[0] = locked_b
            if locked_b:
                tracker_to_release = rec.get("_tracker")
        if audio_muted is not None:
            muted_b = bool(audio_muted)
            rec["audio_muted"] = muted_b
            aflag = rec.get("_audio_muted_flag")
            if isinstance(aflag, list) and aflag:
                aflag[0] = muted_b
        notify_rec = dict(rec)
        snap = _serialize_session_public(rec)

    if tracker_to_release is not None:
        try:
            tracker_to_release.release_all()
        except Exception:
            pass

    if notify_rec is not None:
        await _send_session_json(
            notify_rec,
            {
                "type": "session_policy",
                "session_id": clean_id,
                "input_locked": bool(snap["input_locked"]),
                "audio_muted": bool(snap["audio_muted"]),
                "host_muted": bool(SERVER_STATE.get("audio_muted", False)),
            },
        )
    emit_gui_status_update()
    _notify_host_sessions_changed()
    return snap


async def handle_sessions_list(request: web.Request) -> web.Response:
    """Host-only: List active authenticated remote sessions with duration and policy flags."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    sessions = get_active_sessions_snapshot()
    return web.json_response(
        {"sessions": sessions, "count": len(sessions)},
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_sessions_disconnect(request: web.Request) -> web.Response:
    """Host-only: Disconnect a specific active session by session_id or disconnect all ('all')."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    session_id = str(data.get("session_id") or "").strip()
    disconnect_all = bool(data.get("all", False)) or (session_id.lower() == "all")
    reason = str(data.get("reason") or "Disconnected by host").strip()[:120]
    if not disconnect_all and not session_id:
        return web.json_response({"error": "session_id or all=true required"}, status=400)
    count = await _disconnect_active_sessions(
        session_id=session_id,
        disconnect_all=disconnect_all,
        reason=reason,
    )
    if not disconnect_all and count == 0:
        return web.json_response(
            {"ok": False, "error": "Session not found or already closed", "disconnected": 0, "sessions": get_active_sessions_snapshot()},
            status=404,
        )
    return web.json_response(
        {"ok": True, "disconnected": count, "sessions": get_active_sessions_snapshot()},
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_sessions_options(request: web.Request) -> web.Response:
    """Host-only: Update per-session View-Only (input_locked) or Audio Mute policy."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
    except Exception as exc:
        return web.json_response({"error": f"Invalid JSON: {exc}"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "JSON object required"}, status=400)
    session_id = str(data.get("session_id") or "").strip()
    if not session_id:
        return web.json_response({"error": "session_id required"}, status=400)
    input_locked = data["input_locked"] if "input_locked" in data else None
    audio_muted = data["audio_muted"] if "audio_muted" in data else None
    updated = await _update_active_session_options(
        session_id=session_id,
        input_locked=input_locked,
        audio_muted=audio_muted,
    )
    if updated is None:
        return web.json_response({"error": "Session not found or already closed"}, status=404)
    return web.json_response(
        {"ok": True, "session": updated, "sessions": get_active_sessions_snapshot()},
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


async def handle_media_probe(request: web.Request) -> web.Response:
    """Return local-only native GPU media sidecar availability, adapters, hardware MFTs, and live stats."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        import media_sidecar
        mgr = media_sidecar.get_global_sidecar()
        loop = asyncio.get_running_loop()
        probe_info = await loop.run_in_executor(None, mgr.probe)
        stats = mgr.get_stats()
        SERVER_STATE["sidecar_available"] = bool(probe_info.get("available", False))
        return web.json_response({
            "available": bool(probe_info.get("available", False)),
            "active": bool(stats.get("active", False)),
            "media_engine": SERVER_STATE.get("media_engine", "python_webrtc"),
            "adapters": probe_info.get("adapters", []),
            "encoders": probe_info.get("encoders", []),
            "stats": stats,
        }, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    except Exception as e:
        return web.json_response({"available": False, "active": False, "error": str(e)}, status=200)


async def handle_display_status(request: web.Request) -> web.Response:
    """Host-only: Return virtual/physical display state, presets, and IDD availability."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    mgr = _get_virtual_display_manager()
    if mgr is None:
        return web.json_response(
            {
                "ok": False,
                "idd_installed": False,
                "mode_overridden": False,
                "error": "virtual_display unavailable",
            },
            status=503,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    try:
        loop = asyncio.get_running_loop()
        status = await loop.run_in_executor(None, mgr.get_status)
        _sync_display_state_from_status(status)
        payload = dict(status) if isinstance(status, dict) else {}
        payload.setdefault("ok", True)
        return web.json_response(payload, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def handle_display_mode(request: web.Request) -> web.Response:
    """Host-only: Apply a display preset or match_client viewport mode and sync stream config."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            return web.json_response({"error": "Invalid JSON body"}, status=400)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)

    preset = str(data.get("preset", "") or "").strip()
    if not preset:
        return web.json_response({"error": "Missing 'preset'"}, status=400)

    try:
        width = int(data.get("width", 0) or 0)
        height = int(data.get("height", 0) or 0)
        refresh_hz = int(data.get("refresh_hz", 0) or 0)
    except Exception as e:
        return web.json_response({"error": f"Invalid numeric parameter: {e}"}, status=400)
    device_name = str(data.get("device_name", "") or "")

    if preset.lower() == "match_client" and (width <= 0 or height <= 0):
        width = int(SERVER_STATE.get("client_width", 0) or 0)
        height = int(SERVER_STATE.get("client_height", 0) or 0)

    if _get_virtual_display_manager() is None:
        return web.json_response({"ok": False, "error": "virtual_display unavailable"}, status=503)

    try:
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            None,
            _apply_display_preset_and_sync,
            preset,
            width,
            height,
            refresh_hz,
            device_name,
        )
        await _broadcast_control_json({"type": "stream_config", **build_stream_config_payload()})
        status_code = 200 if res.get("ok", True) else 400
        return web.json_response(res, status=status_code)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)


async def handle_display_restore(request: web.Request) -> web.Response:
    """Host-only: Restore original OS display mode and clear viewport overrides."""
    if not is_local_host_request(request):
        return web.json_response({"error": "Forbidden: host-only local action"}, status=403)
    if _get_virtual_display_manager() is None:
        return web.json_response({"ok": False, "error": "virtual_display unavailable"}, status=503)
    try:
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, _apply_display_preset_and_sync, "restore")
        await _broadcast_control_json({"type": "stream_config", **build_stream_config_payload()})
        status_code = 200 if res.get("ok", True) else 400
        return web.json_response(res, status=status_code)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)


_ADMIN_ROUTE_PREFIXES = (
    "/api/settings",
    "/api/security/",
    "/api/approval",
    "/api/firewall/",
    "/api/tunnel/",
    "/api/invite/",
    "/api/system/",
    "/api/stream/",
    "/api/media/",
    "/api/display/",
)


@web.middleware
async def cors_middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
    """Allow CORS for public/viewer endpoints; block wildcard CORS on host-only admin endpoints."""
    is_admin_route = any(request.path.startswith(p) for p in _ADMIN_ROUTE_PREFIXES)
    if request.method == "OPTIONS":
        if is_admin_route:
            return web.Response(status=403)
        response = web.Response(status=204)
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With, Cache-Control"
        return response

    response = await handler(request)

    if not is_admin_route and not getattr(response, "prepared", False):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With, Cache-Control"

    return response


# ============================================================================
# WEBRTC P2P HOST ENGINE (GOOGLE STUN & LOW-LATENCY DATACHANNEL)
# ============================================================================

def _patch_aioice_proactor_safe_close() -> None:
    """Prevent Windows ProactorDatagramTransport hang in aioice StunProtocol.close() and stray STUN AssertionError."""
    try:
        import aioice.ice as _aioice_ice
    except Exception:
        return

    stun_cls = getattr(_aioice_ice, "StunProtocol", None)
    if stun_cls is not None and not getattr(stun_cls.close, "_opendesk_safe_close_patched", False):
        async def _safe_stun_close(self) -> None:
            tr = getattr(self, "transport", None)
            if tr is not None:
                try:
                    tr.close()
                except Exception:
                    pass
            closed_fut = getattr(self, "_StunProtocol__closed", None)
            if closed_fut is not None and not closed_fut.done():
                try:
                    await asyncio.wait_for(asyncio.shield(closed_fut), timeout=0.35)
                except asyncio.TimeoutError:
                    if tr is not None:
                        try:
                            tr.abort()
                        except Exception:
                            pass
                    if not closed_fut.done():
                        try:
                            self.connection_lost(None)
                        except Exception:
                            if not closed_fut.done():
                                closed_fut.set_result(True)

        _safe_stun_close._opendesk_safe_close_patched = True  # type: ignore[attr-defined]
        stun_cls.close = _safe_stun_close  # type: ignore[method-assign]

    conn_cls = getattr(_aioice_ice, "Connection", None)
    if conn_cls is not None and hasattr(conn_cls, "check_incoming"):
        orig_check_incoming = conn_cls.check_incoming
        if not getattr(orig_check_incoming, "_opendesk_safe_check_patched", False):
            def _safe_check_incoming(self, message, addr, protocol):
                try:
                    return orig_check_incoming(self, message, addr, protocol)
                except AssertionError:
                    logger.debug("Ignoring mismatched ICE component STUN check from %s", addr)
                    return None

            _safe_check_incoming._opendesk_safe_check_patched = True  # type: ignore[attr-defined]
            conn_cls.check_incoming = _safe_check_incoming  # type: ignore[method-assign]

    if stun_cls is not None and hasattr(stun_cls, "connection_made"):
        orig_conn_made = stun_cls.connection_made
        if not getattr(orig_conn_made, "_opendesk_buf_patched", False):
            def _buffered_connection_made(self, transport):
                res = orig_conn_made(self, transport)
                if transport is not None:
                    sock = transport.get_extra_info("socket")
                    if sock is not None:
                        for opt_name in ("SO_RCVBUF", "SO_SNDBUF"):
                            opt = getattr(socket, opt_name, None)
                            if opt is not None:
                                try:
                                    sock.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
                                except Exception:
                                    pass
                return res

            _buffered_connection_made._opendesk_buf_patched = True  # type: ignore[attr-defined]
            stun_cls.connection_made = _buffered_connection_made  # type: ignore[method-assign]

    if conn_cls is not None and hasattr(conn_cls, "query_consent"):
        orig_query_consent = conn_cls.query_consent
        if not getattr(orig_query_consent, "_opendesk_consent_patched", False):
            async def _resilient_query_consent(self) -> None:
                import random as _random
                try:
                    import aioice.stun as _aioice_stun
                except Exception:
                    return await orig_query_consent(self)
                if self.remote_password is None:
                    return
                consent_interval = getattr(_aioice_ice, "CONSENT_INTERVAL", 5)
                consent_failures = getattr(_aioice_ice, "CONSENT_FAILURES", 6)
                failures = 0
                while True:
                    await asyncio.sleep(consent_interval * (0.8 + 0.4 * _random.random()))
                    for pair in list(self._nominated.values()):
                        request = self.build_request(pair, nominate=False)
                        try:
                            await pair.protocol.request(
                                request,
                                pair.remote_addr,
                                integrity_key=self.remote_password.encode("utf8"),
                                retransmissions=2,
                            )
                            failures = 0
                        except _aioice_stun.TransactionError:
                            failures += 1
                        if failures >= consent_failures:
                            log_fn = getattr(self, "_Connection__log_info", None)
                            if callable(log_fn):
                                log_fn("Consent to send expired")
                            self._query_consent_task = None
                            return await self.close()

            _resilient_query_consent._opendesk_consent_patched = True  # type: ignore[attr-defined]
            conn_cls.query_consent = _resilient_query_consent  # type: ignore[method-assign]


def ensure_webrtc_gaming_patched(preferred_fps: int = 60) -> Dict[str, Any]:
    """Safely apply aiortc H.264 60 FPS encoder patch & fast aioice patch once and sync codec metadata."""
    global _WEBRTC_PATCHED
    with _WEBRTC_PATCH_LOCK:
        _patch_aioice_proactor_safe_close()
        if not _WEBRTC_PATCHED:
            try:
                import webrtc_gaming
                fps = max(60, int(SERVER_STATE.get("target_fps", preferred_fps) or preferred_fps))
                mbps = int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25)
                info = webrtc_gaming.patch_aiortc_h264_encoder(preferred_fps=fps, max_bitrate_mbps=mbps)
                webrtc_gaming.patch_aioice_fast_candidates(get_all_lan_ips)
                getattr(webrtc_gaming, "patch_aiortc_sctp_low_latency", lambda: False)()
                if isinstance(info, dict):
                    SERVER_STATE["video_codec"] = str(info.get("codec", "VP8") or "VP8")
                    SERVER_STATE["codec_hardware"] = bool(info.get("hardware", False))
                _WEBRTC_PATCHED = True
            except Exception as e:
                logger.warning(f"webrtc_gaming patch note: {e}")
    return {
        "codec": SERVER_STATE.get("video_codec", "VP8"),
        "hardware": bool(SERVER_STATE.get("codec_hardware", False)),
    }


def _create_session_input_tracker():
    """Create a per-session game_input.SessionInputTracker (or None if unavailable)."""
    try:
        import game_input
        return game_input.SessionInputTracker()
    except Exception as e:
        logger.debug(f"SessionInputTracker unavailable: {e}")
        return None


class DesktopVideoStreamTrack(VideoStreamTrack):
    """WebRTC Video Stream Track streaming live desktop frames (Native GPU Sidecar -> Python fallback)."""

    def __init__(
        self,
        auth_flag: Optional[List[bool]] = None,
        webcodecs_active_flag: Optional[List[bool]] = None,
        prefer_codec: str = "h264",
        webcodecs_wanted_flag: Optional[List[bool]] = None,
        on_python_fallback: Optional[Callable[[], None]] = None,
    ):
        super().__init__()
        self._time_base = fractions.Fraction(1, 90000)
        self._start_time = time.perf_counter()
        self._next_frame_t = self._start_time
        self._last_pts = -1
        self._auth_flag = auth_flag
        self._webcodecs_active_flag = webcodecs_active_flag
        self._webcodecs_wanted_flag = webcodecs_wanted_flag
        self._on_python_fallback = on_python_fallback
        self._prefer_codec = str(prefer_codec or "h264").strip().lower()
        self._sidecar_seq = 0
        self._sent_auth_idr = False
        self._wait_first_key = True
        self._extra_auth_idr_at = 0.0
        self._rtp_sender = None
        self._sidecar_failed = (self._prefer_codec == "vp8")
        self._sidecar_timeouts = 0
        self._got_first_packet = False
        self._keepalive_frame = None
        self._cached_bgr_frame = None
        self._cached_yuv_dims = (0, 0)
        self._cached_yuv_arr = None

    def _is_negotiated_h264(self) -> bool:
        """Return True unless sender/encoder explicitly negotiated a non-H.264 codec (e.g. VP8)."""
        sender = self._rtp_sender
        if sender is not None:
            enc = getattr(sender, "_RTCRtpSender__encoder", None)
            if enc is not None and not type(enc).__name__.lower().startswith("h264"):
                return False
            tr = getattr(sender, "_RTCRtpSender__transport", None)
            _ = tr
        return True

    def _next_pts(self) -> int:
        pts = max(0, int((time.perf_counter() - self._start_time) * 90000))
        if pts <= self._last_pts:
            pts = self._last_pts + 1
        self._last_pts = pts
        return pts

    def _build_keepalive_frame(self) -> av.VideoFrame:
        """Build a cached minimal black VideoFrame with monotonic PTS to keep RTP alive without encoder resets."""
        if self._keepalive_frame is None:
            self._keepalive_frame = np.zeros((128, 192, 3), dtype=np.uint8)
        vf = av.VideoFrame.from_ndarray(self._keepalive_frame, format="bgr24")
        vf.pts = self._next_pts()
        vf.time_base = self._time_base
        return vf

    async def recv(self):
        target_fps = max(1, min(240, int(SERVER_STATE.get("target_fps", get_active_preset_config().get("fps", 60)) or 60)))

        # Wait briefly during initial pre-auth handshake so WebCodecs clients never trigger a wasteful
        # synchronous h264_nvenc ctx.open() (~200ms GIL stall) before dcControl auth enables WebCodecs.
        if self._auth_flag is not None and not bool(self._auth_flag[0]):
            wait_deadline = time.monotonic() + 0.35
            while (
                getattr(self, "readyState", "live") == "live"
                and not bool(self._auth_flag[0])
                and not (self._webcodecs_wanted_flag is not None and bool(self._webcodecs_wanted_flag[0]))
                and not (self._webcodecs_active_flag is not None and bool(self._webcodecs_active_flag[0]))
                and time.monotonic() < wait_deadline
            ):
                await asyncio.sleep(0.05)
            if (
                getattr(self, "readyState", "live") == "live"
                and not bool(self._auth_flag[0])
                and not (self._webcodecs_wanted_flag is not None and bool(self._webcodecs_wanted_flag[0]))
                and not (self._webcodecs_active_flag is not None and bool(self._webcodecs_active_flag[0]))
            ):
                await asyncio.sleep(0.20)
                return self._build_keepalive_frame()

        while (
            getattr(self, "readyState", "live") == "live"
            and (
                (self._webcodecs_active_flag is not None and bool(self._webcodecs_active_flag[0]))
                or (self._webcodecs_wanted_flag is not None and bool(self._webcodecs_wanted_flag[0]))
            )
        ):
            self._sent_auth_idr = False
            self._wait_first_key = True
            await asyncio.sleep(0.05)

        if getattr(self, "readyState", "live") != "live":
            await asyncio.sleep(0.05)
            return self._build_keepalive_frame()

        if self._auth_flag is not None and not bool(self._auth_flag[0]):
            await asyncio.sleep(0.05)
            return self._build_keepalive_frame()

        # Try Phase 2 Zero-Copy Native GPU Sidecar (`opendesk-media.exe`) for H.264 WebRTC passthrough
        pref_codec = str(SERVER_STATE.get("preferred_codec", "auto") or "auto").lower()
        if (not self._sidecar_failed) and (pref_codec in ("auto", "h264")) and self._is_negotiated_h264():
            try:
                import media_sidecar
                mgr = media_sidecar.get_global_sidecar()
                if mgr.is_available():
                    loop = asyncio.get_running_loop()
                    if not mgr.is_running():
                        src_w, src_h = 1920, 1080
                        with LATEST_FRAME_LOCK:
                            if LATEST_RAW_FRAME is not None:
                                src_h, src_w = LATEST_RAW_FRAME.shape[:2]
                        out_w, out_h = _resolve_target_dimensions_safe(
                            src_w, src_h, str(SERVER_STATE.get("stream_resolution", "native") or "native")
                        )
                        started = await loop.run_in_executor(
                            None,
                            functools.partial(
                                mgr.start,
                                {
                                    "width": out_w,
                                    "height": out_h,
                                    "fps": target_fps,
                                    "bitrate_mbps": int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25),
                                    "codec": "h264",
                                    "mode": str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
                                    "source": "dxgi",
                                },
                                timeout=8.0,
                            ),
                        )
                        if not started:
                            self._sidecar_failed = True
                            SERVER_STATE["sidecar_active"] = False
                            SERVER_STATE["media_engine"] = "python_webrtc"
                    if mgr.is_running() and not self._sidecar_failed:
                        need_kf = False
                        if not self._sent_auth_idr:
                            self._sent_auth_idr = True
                            self._wait_first_key = True
                            self._extra_auth_idr_at = time.monotonic() + 0.55
                            need_kf = True
                        elif self._extra_auth_idr_at > 0.0 and time.monotonic() >= self._extra_auth_idr_at:
                            self._extra_auth_idr_at = 0.0
                            need_kf = True
                        if self._rtp_sender is not None and getattr(self._rtp_sender, "_RTCRtpSender__force_keyframe", False):
                            try:
                                setattr(self._rtp_sender, "_RTCRtpSender__force_keyframe", False)
                            except Exception:
                                pass
                            need_kf = True
                        if need_kf:
                            await loop.run_in_executor(None, mgr.force_keyframe)

                        pkt = None
                        for _wait_try in range(4 if self._wait_first_key else 1):
                            cand = await loop.run_in_executor(None, mgr.wait_next_packet, self._sidecar_seq, 0.25)
                            if cand is None or cand.codec != "h264" or not cand.data:
                                pkt = cand
                                break
                            self._sidecar_seq = cand.seq
                            if self._wait_first_key and not cand.is_keyframe:
                                await loop.run_in_executor(None, mgr.force_keyframe)
                                continue
                            pkt = cand
                            if cand.is_keyframe:
                                self._wait_first_key = False
                            break

                        if pkt is not None and pkt.codec == "h264" and pkt.data and self._is_negotiated_h264():
                            self._got_first_packet = True
                            self._sidecar_timeouts = 0
                            self._sidecar_seq = pkt.seq
                            av_pkt = av.Packet(pkt.data)
                            av_pkt.pts = self._next_pts()
                            av_pkt.time_base = self._time_base
                            st = mgr.get_stats()
                            SERVER_STATE["media_engine"] = "native_sidecar"
                            SERVER_STATE["sidecar_available"] = True
                            SERVER_STATE["sidecar_active"] = True
                            if st.get("capture_backend"):
                                SERVER_STATE["capture_backend"] = str(st["capture_backend"])
                            if st.get("encoder"):
                                SERVER_STATE["video_codec"] = str(st["encoder"])
                                SERVER_STATE["codec_hardware"] = bool(st.get("hardware", True))
                            if st.get("adapter"):
                                SERVER_STATE["gpu_adapter"] = str(st["adapter"])
                            SERVER_STATE["capture_ms"] = round(float(st.get("capture_ms", pkt.capture_ms) or pkt.capture_ms), 2)
                            SERVER_STATE["encode_ms"] = round(float(st.get("encode_ms", pkt.encode_ms) or pkt.encode_ms), 2)
                            SERVER_STATE["effective_bitrate_mbps"] = round(float(st.get("effective_bitrate_mbps", 0.0) or 0.0), 2)
                            SERVER_STATE["output_resolution"] = f"{pkt.width}x{pkt.height}"
                            if float(st.get("fps", 0.0) or 0.0) > 0:
                                SERVER_STATE["current_fps"] = int(round(float(st["fps"])))
                            return av_pkt
                        if not self._is_negotiated_h264():
                            self._sidecar_failed = True
                        else:
                            self._sidecar_timeouts += 1
                            min_timeouts = 2 if self._got_first_packet else 6
                            if self._sidecar_timeouts >= min_timeouts:
                                self._sidecar_failed = True
                                SERVER_STATE["sidecar_active"] = False
                                SERVER_STATE["media_engine"] = "python_webrtc"
            except Exception as e:
                logger.debug(f"Sidecar stream fallback to Python WebRTC: {e}")
                self._sidecar_failed = True
                SERVER_STATE["sidecar_active"] = False
                SERVER_STATE["media_engine"] = "python_webrtc"

        # Phase 1 Python fallback path
        if callable(self._on_python_fallback):
            try:
                self._on_python_fallback()
            except Exception:
                pass
        SERVER_STATE["media_engine"] = "python_webrtc"
        SERVER_STATE["sidecar_active"] = False
        if self._prefer_codec == "vp8" or not self._is_negotiated_h264():
            SERVER_STATE["video_codec"] = "VP8"
            SERVER_STATE["codec_hardware"] = False
        is_idle = (
            str(SERVER_STATE.get("stream_mode", "gaming")) == "work"
            and bool(SERVER_STATE.get("adaptive_idle", False))
        )
        effective_fps = min(target_fps, 4) if is_idle else target_fps
        frame_interval = 1.0 / float(effective_fps)

        now = time.perf_counter()
        self._next_frame_t += frame_interval
        if self._next_frame_t < now - frame_interval:
            self._next_frame_t = now
        while True:
            rem = self._next_frame_t - time.perf_counter()
            if rem <= 0.0005:
                break
            await asyncio.sleep(min(rem, 0.04))
            if is_idle and not bool(SERVER_STATE.get("adaptive_idle", False)):
                break

        pts = self._next_pts()

        frame = None
        with LATEST_FRAME_LOCK:
            if LATEST_RAW_FRAME is not None:
                frame = LATEST_RAW_FRAME

        if frame is None:
            try:
                with mss.mss() as sct:
                    monitor = sct.monitors[1]
                    raw_shot = sct.grab(monitor)
                    frame_bgra = np.array(raw_shot)
                    frame = cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2BGR)
            except Exception as e:
                logger.debug(f"Direct capture fallback note: {e}")
                frame = np.zeros((720, 1280, 3), dtype=np.uint8)

        # Apply stream resolution / preset scaling and enforce even dimensions
        raw_frame = frame
        h, w = frame.shape[:2]
        out_w, out_h = _compute_effective_dimensions(w, h, for_webrtc=True)
        if self._prefer_codec == "vp8" or not self._is_negotiated_h264():
            if out_w > 1280 or out_h > 720:
                vp8_ratio = min(1280.0 / max(1, out_w), 720.0 / max(1, out_h))
                out_w = max(2, int(out_w * vp8_ratio) & ~1)
                out_h = max(2, int(out_h * vp8_ratio) & ~1)

        even_w = max(2, out_w & ~1)
        even_h = max(2, out_h & ~1)
        if (
            self._cached_bgr_frame is raw_frame
            and self._cached_yuv_dims == (even_w, even_h)
            and self._cached_yuv_arr is not None
        ):
            vf = av.VideoFrame.from_ndarray(self._cached_yuv_arr, format="yuv420p")
            vf.pts = pts
            vf.time_base = self._time_base
            return vf

        if out_w != w or out_h != h:
            if out_w < w and out_h < h and (w - out_w <= 1 and h - out_h <= 1):
                frame = frame[:out_h, :out_w]
            else:
                frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_LINEAR)

        try:
            src = frame if (even_w == frame.shape[1] and even_h == frame.shape[0]) else frame[:even_h, :even_w]
            yuv = cv2.cvtColor(src, cv2.COLOR_BGR2YUV_I420)
            self._cached_bgr_frame = raw_frame
            self._cached_yuv_dims = (even_w, even_h)
            self._cached_yuv_arr = yuv
            vf = av.VideoFrame.from_ndarray(yuv, format="yuv420p")
            vf.pts = pts
            vf.time_base = self._time_base
            return vf
        except Exception:
            video_frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(frame), format="bgr24")
            video_frame.pts = pts
            video_frame.time_base = self._time_base
            return video_frame


class DesktopAudioStreamTrack(MediaStreamTrack):
    """WebRTC Opus 48 kHz stereo audio track backed by Windows WASAPI system loopback."""

    kind = "audio"

    def __init__(
        self,
        auth_flag: Optional[List[bool]] = None,
        client_muted_flag: Optional[List[bool]] = None,
        host_session_muted_flag: Optional[List[bool]] = None,
    ) -> None:
        super().__init__()
        self._time_base = fractions.Fraction(1, 48000)
        self._pts = 0
        self._auth_flag = auth_flag
        self._client_muted_flag = client_muted_flag
        self._host_session_muted_flag = host_session_muted_flag
        self._sub: Any = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._silence = b"\x00" * 3840

    def _ensure_subscribed(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._sub is not None:
            return
        try:
            import wasapi_audio
            self._loop = loop
            self._sub = wasapi_audio.get_global_audio().subscribe(loop=loop)
        except Exception as exc:
            logger.debug("WASAPI audio subscribe failed (%s); emitting silence.", exc)
            self._sub = None

    def stop(self) -> None:
        sub = self._sub
        self._sub = None
        if sub is not None:
            try:
                sub.close()
            except Exception:
                pass
        super().stop()

    async def recv(self) -> av.AudioFrame:
        is_auth = True if self._auth_flag is None else bool(self._auth_flag[0])
        is_muted = (
            bool(SERVER_STATE.get("audio_muted", False))
            or (self._client_muted_flag is not None and bool(self._client_muted_flag[0]))
            or (self._host_session_muted_flag is not None and bool(self._host_session_muted_flag[0]))
        )

        pcm_bytes = self._silence
        if not is_auth:
            await asyncio.sleep(0.020)
        else:
            loop = asyncio.get_running_loop()
            self._ensure_subscribed(loop)
            if self._sub is not None:
                chunk = await self._sub.wait_chunk_async(timeout=0.05)
                if chunk is not None and not is_muted and not chunk.is_silent and len(chunk.pcm48k) == 3840:
                    pcm_bytes = chunk.pcm48k
            else:
                await asyncio.sleep(0.020)

        if is_muted or not is_auth:
            pcm_bytes = self._silence

        arr = np.frombuffer(pcm_bytes, dtype=np.int16).reshape(1, 1920).copy()
        af = av.AudioFrame.from_ndarray(arr, format="s16", layout="stereo")
        af.sample_rate = 48000
        af.pts = self._pts
        af.time_base = self._time_base
        self._pts += 960
        return af


async def _notify_host_of_approval(req_id: str, peer: str, req_time: str) -> None:
    """Broadcast incoming approval prompt to local host control listeners and native GUI."""
    notif = json.dumps({
        "type": "incoming_request",
        "id": req_id,
        "ip": peer,
        "time": req_time,
    })
    for h_ws in list(HOST_NOTIFY_CLIENTS):
        try:
            await h_ws.send_str(notif)
        except Exception:
            HOST_NOTIFY_CLIENTS.discard(h_ws)
    if NATIVE_GUI_BRIDGE is not None:
        try:
            NATIVE_GUI_BRIDGE.sig_approval_requested.emit(req_id, str(peer), req_time)
        except Exception:
            pass


async def _run_webcodecs_odwc_pump(
    send_bytes_fn: Callable[[bytes], Any],
    is_open_fn: Callable[[], bool],
    get_buffered_bytes_fn: Callable[[], int],
    max_buffered_bytes: int,
    auth_flag: List[bool],
    active_flag: List[bool],
    supported_codecs: Set[str],
    on_fallback: Optional[Callable[[str], None]] = None,
    is_tunnel: bool = False,
    max_chunk_bytes: int = ODWC_MAX_CHUNK_BYTES,
    get_last_client_rx_fn: Optional[Callable[[], float]] = None,
    on_dead_peer: Optional[Callable[[], None]] = None,
) -> None:
    """Shared zero-copy Sidecar -> ODWC 28B chunked bitstream pump for WebRTC DataChannel & WS."""
    loop = asyncio.get_running_loop()
    last_seq = 0
    timeouts = 0
    got_first_packet = False
    sent_first_keyframe = False
    synced_first_stats = False
    need_idr = False
    last_kf_req = 0.0
    last_stat_sync = 0.0
    fallback_reason = ""

    try:
        import media_sidecar
        mgr = media_sidecar.get_global_sidecar()
        if not mgr.is_available():
            fallback_reason = "sidecar_unavailable"
            return

        pref_codec = str(SERVER_STATE.get("preferred_codec", "auto") or "auto").lower()
        target_codec = "hevc" if (pref_codec == "hevc" and "hevc" in supported_codecs) else "h264"
        stream_mode = str(SERVER_STATE.get("stream_mode", "gaming") or "gaming")
        target_fps = max(1, min(240, int(SERVER_STATE.get("target_fps", 60) or 60)))
        bitrate_mbps = max(
            3 if is_tunnel else 4,
            min(120, int(SERVER_STATE.get("active_bitrate_mbps", SERVER_STATE.get("max_bitrate_mbps", 25)) or 25)),
        )
        if is_tunnel:
            bitrate_mbps = min(bitrate_mbps, 12)
            CONGESTION_CONTROLLER.cap_active_bitrate(bitrate_mbps)

        src_w, src_h = 1920, 1080
        with LATEST_FRAME_LOCK:
            if LATEST_RAW_FRAME is not None:
                src_h, src_w = LATEST_RAW_FRAME.shape[:2]
        out_w, out_h = _resolve_target_dimensions_safe(
            src_w, src_h, str(SERVER_STATE.get("stream_resolution", "native") or "native")
        )

        if not mgr.is_running():
            started = await loop.run_in_executor(
                None,
                functools.partial(
                    mgr.start,
                    {
                        "width": out_w,
                        "height": out_h,
                        "fps": target_fps,
                        "bitrate_mbps": bitrate_mbps,
                        "codec": target_codec,
                        "mode": stream_mode,
                        "source": "dxgi",
                    },
                    timeout=8.0,
                ),
            )
            if not started:
                fallback_reason = "sidecar_start_failed"
                return
            if is_tunnel:
                SERVER_STATE["active_bitrate_mbps"] = bitrate_mbps
        else:
            st_cur = mgr.get_stats(refresh=False)
            cfg_cur = dict(getattr(mgr, "_config", {}) or {})
            cur_fps = int(st_cur.get("target_fps") or cfg_cur.get("fps") or 0)
            cur_w = int(cfg_cur.get("width") or 0)
            cur_h = int(cfg_cur.get("height") or 0)
            cur_res_str = str(st_cur.get("output_resolution") or "")
            cur_mode = str(cfg_cur.get("mode") or "")
            cur_codec = str(cfg_cur.get("codec") or "")
            need_reconfig = (
                cur_fps != target_fps
                or cur_w != out_w
                or cur_h != out_h
                or (bool(cur_res_str) and cur_res_str != f"{out_w}x{out_h}")
                or cur_mode != stream_mode
                or cur_codec != target_codec
            )
            cur_active = int(SERVER_STATE.get("active_bitrate_mbps", bitrate_mbps) or bitrate_mbps)
            if need_reconfig:
                SERVER_STATE["active_bitrate_mbps"] = bitrate_mbps
                await loop.run_in_executor(
                    None,
                    mgr.configure,
                    {
                        "width": out_w,
                        "height": out_h,
                        "fps": target_fps,
                        "bitrate_mbps": bitrate_mbps,
                        "mode": stream_mode,
                        "codec": target_codec,
                    },
                )
            elif cur_active != bitrate_mbps:
                SERVER_STATE["active_bitrate_mbps"] = bitrate_mbps
                await loop.run_in_executor(None, mgr.update_bitrate, bitrate_mbps)

        last_cfg_fps = target_fps
        last_cfg_res = (out_w, out_h)
        last_cfg_mode = stream_mode

        SERVER_STATE["media_engine"] = "native_sidecar"
        SERVER_STATE["sidecar_available"] = True
        SERVER_STATE["sidecar_active"] = True
        active_flag[0] = True
        last_kf_req = time.monotonic()
        backpressure_streak = 0
        stall_since: Optional[float] = None
        last_seq = max(last_seq, int(getattr(mgr, "_packet_seq", 0) or 0))
        await loop.run_in_executor(None, mgr.force_keyframe)

        pkt_event = asyncio.Event()
        mgr.register_async_waiter(loop, pkt_event)
        try:
            while active_flag[0] and is_open_fn() and bool(auth_flag[0]):
                waited_in_iter = False
                pkt, gap_detected = mgr.pop_next_packet_nowait(last_seq)
                if pkt is None:
                    pkt_event.clear()
                    pkt, gap_detected = mgr.pop_next_packet_nowait(last_seq)
                if pkt is None:
                    waited_in_iter = True
                    try:
                        await asyncio.wait_for(pkt_event.wait(), timeout=0.30)
                        pkt, gap_detected = mgr.pop_next_packet_nowait(last_seq)
                    except asyncio.TimeoutError:
                        pkt = None
                if pkt is None:
                    timeouts += 1
                    max_timeouts = 6 if got_first_packet else 15
                    if timeouts >= max_timeouts or not mgr.is_running():
                        fallback_reason = "sidecar_timeout"
                        break
                    continue
                got_first_packet = True
                timeouts = 0
                last_seq = pkt.seq
                if not pkt.data:
                    if not waited_in_iter:
                        await asyncio.sleep(0)
                    continue

                if pkt.codec not in ("h264", "hevc", "av1"):
                    if not waited_in_iter:
                        await asyncio.sleep(0)
                    continue

                if gap_detected and not pkt.is_keyframe:
                    need_idr = True
                    now_kf = time.monotonic()
                    if (now_kf - last_kf_req) >= 0.35:
                        last_kf_req = now_kf
                        handle_client_keyframe_request()

                # Ensure the very first packet sent to client is a clean IDR keyframe (0 pre-keyframe drops)
                if not sent_first_keyframe:
                    if not pkt.is_keyframe:
                        now_kf = time.monotonic()
                        if (now_kf - last_kf_req) >= 0.25:
                            last_kf_req = now_kf
                            loop.run_in_executor(None, mgr.force_keyframe)
                        if not waited_in_iter:
                            await asyncio.sleep(0)
                        continue
                    sent_first_keyframe = True

                # Zero-backlog sender gating: yield once before dropping so SCTP can flush, and gate IDR/AIMD on sustained congestion
                buffered = 0
                try:
                    buffered = int(get_buffered_bytes_fn() or 0)
                except Exception:
                    buffered = 0
                now_bp = time.monotonic()
                if buffered > 65536:
                    if stall_since is None:
                        stall_since = now_bp
                    if get_last_client_rx_fn is not None and on_dead_peer is not None:
                        client_silent_s = now_bp - float(get_last_client_rx_fn())
                        if (now_bp - stall_since) >= 2.0 and client_silent_s >= 2.5:
                            logger.info(
                                f"Closing stale WebRTC peer after {now_bp - stall_since:.1f}s SCTP stall and {client_silent_s:.1f}s client silence."
                            )
                            active_flag[0] = False
                            try:
                                on_dead_peer()
                            except Exception:
                                pass
                            break
                else:
                    stall_since = None
                drop_limit = (max_buffered_bytes * 2) if pkt.is_keyframe else max_buffered_bytes
                if buffered > drop_limit:
                    await asyncio.sleep(0)
                    try:
                        buffered = int(get_buffered_bytes_fn() or 0)
                    except Exception:
                        buffered = 0
                if buffered > drop_limit:
                    client_silent_s = (
                        (now_bp - float(get_last_client_rx_fn()))
                        if get_last_client_rx_fn is not None
                        else 0.0
                    )
                    backpressure_streak += 1
                    SERVER_STATE["dropped_frames"] = int(SERVER_STATE.get("dropped_frames", 0) or 0) + 1
                    if not need_idr:
                        need_idr = True
                    if (
                        backpressure_streak >= 3
                        and client_silent_s < 2.5
                        and len(WEBRTC_PEER_CONNECTIONS) <= 1
                    ):
                        new_mbps = CONGESTION_CONTROLLER.record_server_backpressure(is_tunnel=is_tunnel)
                        if new_mbps is not None:
                            SERVER_STATE["congestion_state"] = "congested"
                            _apply_dynamic_bitrate(new_mbps)
                            asyncio.create_task(_broadcast_control_json({
                                "type": "stream_config",
                                "active_bitrate_mbps": new_mbps,
                                "congestion_state": SERVER_STATE.get("congestion_state", "congested"),
                            }))
                    if not waited_in_iter:
                        await asyncio.sleep(0)
                    continue
                backpressure_streak = 0
                if need_idr:
                    if not pkt.is_keyframe:
                        now_kf = time.monotonic()
                        if buffered <= max_buffered_bytes and (now_kf - last_kf_req) >= 0.35:
                            last_kf_req = now_kf
                            handle_client_keyframe_request()
                        SERVER_STATE["dropped_frames"] = int(SERVER_STATE.get("dropped_frames", 0) or 0) + 1
                        if not waited_in_iter:
                            await asyncio.sleep(0)
                        continue
                    need_idr = False

                cid = CODEC_NAME_TO_ID.get(pkt.codec, 1)
                chunks = pack_odwc_chunks(
                    pkt.data,
                    pkt.seq,
                    pkt.is_keyframe,
                    cid,
                    pkt.width,
                    pkt.height,
                    pkt.pts_us,
                    pkt.adaptive_idle,
                    max_chunk_bytes=max_chunk_bytes,
                )
                yielded_end = False
                for chunk_idx, chunk in enumerate(chunks):
                    if not is_open_fn() or not active_flag[0]:
                        break
                    res = send_bytes_fn(chunk)
                    if asyncio.iscoroutine(res):
                        await res
                        yielded_end = True
                    else:
                        yielded_end = False
                        if len(chunks) > 1 and (chunk_idx % 2 == 1):
                            await asyncio.sleep(0)
                            yielded_end = True
                if not yielded_end:
                    await asyncio.sleep(0)

                now_mono = time.monotonic()
                if (not synced_first_stats) or (now_mono - last_stat_sync) >= 0.35:
                    synced_first_stats = True
                    last_stat_sync = now_mono
                    st = mgr.get_stats()
                    SERVER_STATE["media_engine"] = "native_sidecar"
                    SERVER_STATE["sidecar_available"] = True
                    SERVER_STATE["sidecar_active"] = True
                    if st.get("capture_backend"):
                        SERVER_STATE["capture_backend"] = str(st["capture_backend"])
                    if st.get("encoder"):
                        SERVER_STATE["video_codec"] = str(st["encoder"])
                        SERVER_STATE["codec_hardware"] = bool(st.get("hardware", True))
                    if st.get("adapter"):
                        SERVER_STATE["gpu_adapter"] = str(st["adapter"])
                    SERVER_STATE["capture_ms"] = round(float(st.get("capture_ms", pkt.capture_ms) or pkt.capture_ms), 2)
                    SERVER_STATE["encode_ms"] = round(float(st.get("encode_ms", pkt.encode_ms) or pkt.encode_ms), 2)
                    SERVER_STATE["effective_bitrate_mbps"] = round(float(st.get("effective_bitrate_mbps", 0.0) or 0.0), 2)
                    SERVER_STATE["output_resolution"] = f"{pkt.width}x{pkt.height}"
                    want_fps = max(1, min(240, int(SERVER_STATE.get("target_fps", last_cfg_fps) or last_cfg_fps)))
                    want_mode = str(SERVER_STATE.get("stream_mode", last_cfg_mode) or last_cfg_mode)
                    want_res = _resolve_target_dimensions_safe(
                        src_w, src_h, str(SERVER_STATE.get("stream_resolution", "native") or "native")
                    )
                    st_target_fps = int(st.get("target_fps") or 0)
                    cfg_cur_live = dict(getattr(mgr, "_config", {}) or {})
                    cfg_matches = (
                        int(cfg_cur_live.get("fps") or 0) == want_fps
                        and int(cfg_cur_live.get("width") or 0) == want_res[0]
                        and int(cfg_cur_live.get("height") or 0) == want_res[1]
                        and str(cfg_cur_live.get("mode") or "") == want_mode
                    )
                    if cfg_matches:
                        last_cfg_fps = want_fps
                        last_cfg_res = want_res
                        last_cfg_mode = want_mode
                    elif (
                        want_fps != last_cfg_fps
                        or want_res != last_cfg_res
                        or want_mode != last_cfg_mode
                        or (st_target_fps and st_target_fps != want_fps)
                    ):
                        last_cfg_fps = want_fps
                        last_cfg_res = want_res
                        last_cfg_mode = want_mode
                        loop.run_in_executor(
                            None,
                            mgr.configure,
                            {
                                "width": want_res[0],
                                "height": want_res[1],
                                "fps": want_fps,
                                "bitrate_mbps": int(SERVER_STATE.get("active_bitrate_mbps", bitrate_mbps) or bitrate_mbps),
                                "mode": want_mode,
                                "codec": target_codec,
                            },
                        )
                    SERVER_STATE["target_fps"] = want_fps
                    if float(st.get("fps", 0.0) or 0.0) > 0:
                        SERVER_STATE["current_fps"] = int(round(float(st["fps"])))
        finally:
            mgr.unregister_async_waiter(pkt_event)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        fallback_reason = str(exc) or "pump_error"
    finally:
        active_flag[0] = False
        if fallback_reason and on_fallback is not None:
            try:
                on_fallback(fallback_reason)
            except Exception:
                pass


async def _wait_ice_gathering_complete(pc: RTCPeerConnection, max_wait: float = 0.85) -> None:
    """Wait briefly for STUN srflx candidates to populate local SDP without stalling indefinitely."""
    deadline = time.monotonic() + max(0.05, float(max_wait))
    while getattr(pc, "iceGatheringState", "") != "complete" and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


def _is_lan_or_loopback_peer(peer_ip: str) -> bool:
    """Return True if peer_ip is loopback/RFC1918 LAN so host WebRTC avoids 5s virtual-NIC STUN delays."""
    raw = str(peer_ip or "").strip().split("%")[0]
    if not raw or raw.startswith("p2p-"):
        return False
    try:
        ip_obj = ipaddress.ip_address(raw)
        return bool(ip_obj.is_loopback or ip_obj.is_private)
    except Exception:
        return raw in ("127.0.0.1", "::1", "localhost")


async def create_webrtc_peer_connection(
    peer_ip: str = "127.0.0.1",
    prefer_codec: str = "h264",
    enable_audio: bool = False,
    user_agent: str = "",
) -> RTCPeerConnection:
    """Create and configure an RTCPeerConnection with STUN for WAN, fast LAN host-ICE, H.264/VP8 60+ FPS, Opus audio, and WebCodecs."""
    ensure_webrtc_gaming_patched(60)
    req_codec = str(prefer_codec or "h264").strip().lower()
    use_stun = not _is_lan_or_loopback_peer(peer_ip)
    ice_list = [RTCIceServer(urls=DEFAULT_STUN_URLS[:2] + [DEFAULT_STUN_URLS[-1]])] if use_stun else []
    config = RTCConfiguration(iceServers=ice_list)
    pc = RTCPeerConnection(configuration=config)
    WEBRTC_PEER_CONNECTIONS.add(pc)
    loop = asyncio.get_running_loop()

    is_authenticated = [not bool(SERVER_STATE.get("pin")) and not bool(SERVER_STATE.get("require_approval", True))]
    client_audio_muted = [False]
    session_input_locked = [False]
    session_audio_muted = [False]
    session_id_holder: List[Optional[str]] = [None]
    webcodecs_wanted = [False]
    webcodecs_active = [False]
    client_wc_codecs: Set[str] = {"h264"}
    webcodecs_channel_holder: List[Optional[RTCDataChannel]] = [None]
    webcodecs_task_holder: List[Optional[asyncio.Task]] = [None]
    last_client_rx_at = [time.monotonic()]
    tracker = _create_session_input_tracker()

    def _on_pc_python_fallback() -> None:
        if pc in WEBRTC_PEER_CONNECTIONS and pc not in WEBCODECS_WEBRTC_PEERS and not webcodecs_wanted[0]:
            PYTHON_WEBRTC_PEERS.add(pc)

    if req_codec == "vp8" and is_authenticated[0]:
        PYTHON_WEBRTC_PEERS.add(pc)

    video_track = DesktopVideoStreamTrack(
        auth_flag=is_authenticated,
        webcodecs_active_flag=webcodecs_active,
        prefer_codec=req_codec,
        webcodecs_wanted_flag=webcodecs_wanted,
        on_python_fallback=_on_pc_python_fallback,
    )
    video_sender = pc.addTrack(video_track)
    video_track._rtp_sender = video_sender
    audio_track: Optional[DesktopAudioStreamTrack] = None
    if enable_audio:
        audio_track = DesktopAudioStreamTrack(
            auth_flag=is_authenticated,
            client_muted_flag=client_audio_muted,
            host_session_muted_flag=session_audio_muted,
        )
        pc.addTrack(audio_track)
    try:
        import webrtc_gaming
        if req_codec == "vp8":
            webrtc_gaming.prefer_vp8_on_peer_connection(pc)
        else:
            webrtc_gaming.prefer_h264_on_peer_connection(pc)
    except Exception as e:
        logger.debug(f"codec preference note: {e}")

    with mss.mss() as sct:
        mon = sct.monitors[1]
        screen_w = mon["width"]
        screen_h = mon["height"]

    approval_tasks: Set[asyncio.Task] = set()
    pc_channels: Set[RTCDataChannel] = set()
    cleaned_up = [False]
    watchdog_task_holder: List[Optional[asyncio.Task]] = [None]

    def _get_pc_control_channel() -> Optional[RTCDataChannel]:
        for ch in list(pc_channels):
            lbl = str(getattr(ch, "label", "") or "")
            if lbl not in ("video_webcodecs", "input_unreliable") and getattr(ch, "readyState", "") == "open":
                return ch
        return None

    async def _close_pc_safe(_reason: str = "") -> None:
        if not cleaned_up[0]:
            cleaned_up[0] = True
            _release_pc_resources()
            for t in list(approval_tasks):
                t.cancel()
        try:
            await pc.close()
        except Exception:
            pass

    def _ensure_pc_session_registered(client_label: str = "", client_mode: str = "") -> str:
        mode_val = str(client_mode or SERVER_STATE.get("stream_mode", "gaming") or "gaming")
        transport_name = "WebRTC P2P (LAN)" if _is_lan_or_loopback_peer(peer_ip) else "WebRTC P2P"
        sid = _register_active_session(
            session_id=session_id_holder[0],
            peer_ip=peer_ip,
            user_agent=user_agent,
            client_label=client_label,
            transport=transport_name,
            mode=mode_val,
            pc=pc,
            control_channel_getter=_get_pc_control_channel,
            tracker=tracker,
            disconnect_fn=_close_pc_safe,
            input_locked_flag=session_input_locked,
            audio_muted_flag=session_audio_muted,
        )
        session_id_holder[0] = sid
        return sid

    if is_authenticated[0]:
        _ensure_pc_session_registered()

    def _maybe_start_webcodecs_pump() -> None:
        ch = webcodecs_channel_holder[0]
        t_cur = webcodecs_task_holder[0]
        if (
            not webcodecs_wanted[0]
            or not is_authenticated[0]
            or ch is None
            or getattr(ch, "readyState", "") != "open"
            or (t_cur is not None and not t_cur.done())
        ):
            return
        if len(WEBRTC_PEER_CONNECTIONS) <= 1 and len(authenticated_clients) <= 1:
            SERVER_STATE["dropped_frames"] = 0
            _fresh_mbps = int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25)
            CONGESTION_CONTROLLER.set_user_ceiling(_fresh_mbps)
            SERVER_STATE["active_bitrate_mbps"] = _fresh_mbps
            SERVER_STATE["congestion_state"] = "optimal"

        def _on_wc_fallback(_reason: str) -> None:
            webcodecs_active[0] = False
            WEBCODECS_WEBRTC_PEERS.discard(pc)

        WEBCODECS_WEBRTC_PEERS.add(pc)
        PYTHON_WEBRTC_PEERS.discard(pc)

        def _get_dc_buffered() -> int:
            ba = int(getattr(ch, "bufferedAmount", 0) or 0)
            tr = getattr(ch, "transport", None)
            oq = getattr(tr, "_outbound_queue", None) if tr is not None else None
            if oq is not None:
                try:
                    ba += len(oq) * 1160
                except Exception:
                    pass
            return ba

        remote_max_msg = min(
            65536,
            max(16384, int(getattr(getattr(ch, "transport", None), "_remote_max_message_size", 65536) or 65536)),
        )
        dc_max_chunk_bytes = max(4096, remote_max_msg - ODWC_HEADER_STRUCT.size)

        is_lan_peer = _is_lan_or_loopback_peer(peer_ip)
        is_tunnel_peer = (not is_lan_peer) or bool(SERVER_STATE.get("wan_active", False))
        dc_max_buffered_bytes = 262144
        task = loop.create_task(
            _run_webcodecs_odwc_pump(
                send_bytes_fn=ch.send,
                is_open_fn=lambda: getattr(ch, "readyState", "") == "open" and pc in WEBRTC_PEER_CONNECTIONS,
                get_buffered_bytes_fn=_get_dc_buffered,
                max_buffered_bytes=dc_max_buffered_bytes,
                auth_flag=is_authenticated,
                active_flag=webcodecs_active,
                supported_codecs=client_wc_codecs,
                on_fallback=_on_wc_fallback,
                is_tunnel=is_tunnel_peer,
                max_chunk_bytes=dc_max_chunk_bytes,
                get_last_client_rx_fn=lambda: last_client_rx_at[0],
                on_dead_peer=lambda: loop.create_task(_close_pc_safe("dead_peer_sctp_stall")),
            )
        )
        webcodecs_task_holder[0] = task

    def _stop_webcodecs_pump() -> None:
        webcodecs_active[0] = False
        t_cur = webcodecs_task_holder[0]
        if t_cur is not None and not t_cur.done():
            t_cur.cancel()
        webcodecs_task_holder[0] = None

    def _release_pc_resources():
        _unregister_active_session(session_id_holder[0])
        session_id_holder[0] = None
        WEBRTC_PEER_CONNECTIONS.discard(pc)
        WEBCODECS_WEBRTC_PEERS.discard(pc)
        PYTHON_WEBRTC_PEERS.discard(pc)
        wt = watchdog_task_holder[0]
        if wt is not None and not wt.done():
            try:
                cur_t = asyncio.current_task()
            except RuntimeError:
                cur_t = None
            if cur_t is not wt:
                wt.cancel()
        _stop_webcodecs_pump()
        if audio_track is not None:
            try:
                audio_track.stop()
            except Exception:
                pass
        if tracker is not None:
            try:
                tracker.release_all()
            except Exception:
                pass
        for ch in list(pc_channels):
            OPEN_CONTROL_CHANNELS.discard(ch)
            AUTHENTICATED_CONTROL_CHANNELS.discard(ch)
        if not WEBRTC_PEER_CONNECTIONS and not WEBCODECS_WS_CLIENTS:
            try:
                import media_sidecar
                if media_sidecar.get_global_sidecar().is_running():
                    threading.Thread(target=media_sidecar.shutdown_global_sidecar, daemon=True).start()
                    SERVER_STATE["sidecar_active"] = False
                    SERVER_STATE["media_engine"] = "python_webrtc"
            except Exception:
                pass
        if not WEBRTC_PEER_CONNECTIONS and not WEBCODECS_WS_CLIENTS and not connected_clients:
            threading.Thread(target=_restore_display_on_disconnect_safe, daemon=True).start()

    @pc.on("datachannel")
    def on_datachannel(channel: RTCDataChannel):
        label = str(getattr(channel, "label", "") or "control")
        if label == "video_webcodecs":
            try:
                channel.binaryType = "arraybuffer"
            except Exception:
                pass
            pc_channels.add(channel)
            webcodecs_channel_holder[0] = channel
            webcodecs_wanted[0] = True
            WEBCODECS_WEBRTC_PEERS.add(pc)
            PYTHON_WEBRTC_PEERS.discard(pc)
            logger.info(f"WebRTC DataChannel opened: 'video_webcodecs' from {peer_ip}")

            @channel.on("open")
            def on_wc_open():
                _maybe_start_webcodecs_pump()

            @channel.on("close")
            def on_wc_close():
                pc_channels.discard(channel)
                if webcodecs_channel_holder[0] is channel:
                    webcodecs_channel_holder[0] = None
                WEBCODECS_WEBRTC_PEERS.discard(pc)
                _stop_webcodecs_pump()

            if getattr(channel, "readyState", "") == "open":
                _maybe_start_webcodecs_pump()
            return

        is_control_channel = (label != "input_unreliable")
        pc_channels.add(channel)
        if is_control_channel:
            OPEN_CONTROL_CHANNELS.add(channel)
            if is_authenticated[0]:
                AUTHENTICATED_CONTROL_CHANNELS.add(channel)
        logger.info(f"WebRTC DataChannel opened: '{label}' from {peer_ip}")

        if is_control_channel:
            init_meta = {
                "type": "init",
                "width": screen_w,
                "height": screen_h,
                "fps_target": int(get_active_preset_config().get("fps", 30) or 30),
                "host_os": HOST_OS,
                "webrtc": True,
                "capture_backend": SERVER_STATE.get("capture_backend", "MSS"),
                "video_codec": SERVER_STATE.get("video_codec", "VP8"),
                "codec_hardware": bool(SERVER_STATE.get("codec_hardware", False)),
                "foreground_game": str(SERVER_STATE.get("foreground_game", "") or ""),
                "foreground_category": str(SERVER_STATE.get("foreground_category", "desktop") or "desktop"),
                "text_input_active": bool(SERVER_STATE.get("text_input_active", False)),
                "cursor_ibeam": bool(SERVER_STATE.get("cursor_ibeam", False)),
                **build_stream_config_payload(),
            }
            try:
                channel.send(json.dumps(init_meta))
            except Exception:
                pass

        async def _webrtc_approval_flow(pending_invite_token: str = "", pending_device_label: str = ""):
            req_id = str(uuid.uuid4())[:8]
            app_event = asyncio.Event()
            PENDING_APPROVALS[req_id] = {
                "event": app_event,
                "decision": None,
                "ip": peer_ip,
            }
            try:
                if channel.readyState == "open":
                    channel.send(json.dumps({"type": "waiting_approval"}))
                req_time = time.strftime("%H:%M:%S")
                await _notify_host_of_approval(req_id, peer_ip, req_time)

                try:
                    await asyncio.wait_for(app_event.wait(), timeout=45.0)
                    decision = PENDING_APPROVALS[req_id].get("decision")
                except asyncio.TimeoutError:
                    decision = "timeout"

                if decision == "accept":
                    if pending_invite_token and SERVER_STATE.get("invite_single_use", False):
                        if not consume_single_use_invite(pending_invite_token):
                            if channel.readyState == "open":
                                channel.send(json.dumps({"type": "auth_fail", "reason": "Invite link already consumed or expired"}))
                                channel.close()
                            return
                    is_authenticated[0] = True
                    if is_control_channel:
                        AUTHENTICATED_CONTROL_CHANNELS.add(channel)
                    _ensure_pc_session_registered(
                        client_label=pending_device_label,
                        client_mode=str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
                    )
                    logger.info(f"WebRTC peer {peer_ip} accepted by host.")
                    if channel.readyState == "open":
                        channel.send(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                        _maybe_start_webcodecs_pump()
                        fg_cat = str(SERVER_STATE.get("foreground_category", "desktop") or "desktop")
                        fg_proc = str(SERVER_STATE.get("foreground_game", "") or "")
                        if fg_proc or fg_cat != "desktop":
                            channel.send(json.dumps({
                                "type": "game_hint",
                                "category": fg_cat,
                                "process": fg_proc,
                                "title": "",
                            }))
                else:
                    reason = "Connection Rejected by Host" if decision == "reject" else "Connection Request Timed Out"
                    logger.info(f"WebRTC peer {peer_ip} rejected ({reason}).")
                    if channel.readyState == "open":
                        channel.send(json.dumps({"type": "auth_fail", "reason": reason}))
                        channel.close()
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug(f"WebRTC approval task note: {e}")
            finally:
                PENDING_APPROVALS.pop(req_id, None)

        @channel.on("close")
        def on_channel_close():
            OPEN_CONTROL_CHANNELS.discard(channel)
            AUTHENTICATED_CONTROL_CHANNELS.discard(channel)
            pc_channels.discard(channel)
            if tracker is not None:
                try:
                    tracker.release_all()
                except Exception:
                    pass

        @channel.on("message")
        def on_message(message):
            last_client_rx_at[0] = time.monotonic()
            try:
                if isinstance(message, str):
                    data = json.loads(message)
                    if not isinstance(data, dict):
                        return
                    ev_type = data.get("type")

                    if ev_type == "ping":
                        if data.get("rtt_ms") is not None:
                            try:
                                SERVER_STATE["current_rtt_ms"] = max(0, int(float(data["rtt_ms"])))
                            except Exception:
                                pass
                        if channel.readyState == "open":
                            channel.send(json.dumps({"type": "pong", "t": data.get("t")}))
                        return

                    if ev_type == "rtt_report":
                        if data.get("rtt_ms") is not None:
                            try:
                                SERVER_STATE["current_rtt_ms"] = max(0, int(float(data["rtt_ms"])))
                            except Exception:
                                pass
                        return

                    if ev_type == "net_feedback":
                        if is_authenticated[0]:
                            new_mbps = handle_client_net_feedback(data)
                            if new_mbps is not None:
                                asyncio.create_task(_broadcast_control_json({
                                    "type": "stream_config",
                                    "active_bitrate_mbps": new_mbps,
                                    "congestion_state": SERVER_STATE.get("congestion_state", "optimal"),
                                }))
                        return

                    if ev_type == "request_keyframe":
                        if is_authenticated[0]:
                            handle_client_keyframe_request()
                        return

                    if ev_type == "webcodecs_ready":
                        if bool(data.get("enabled", True)):
                            webcodecs_wanted[0] = True
                            WEBCODECS_WEBRTC_PEERS.add(pc)
                            PYTHON_WEBRTC_PEERS.discard(pc)
                            raw_codecs = data.get("codecs")
                            if isinstance(raw_codecs, list) and raw_codecs:
                                client_wc_codecs.clear()
                                client_wc_codecs.update(str(c).lower() for c in raw_codecs if str(c).lower() in ("h264", "hevc", "av1"))
                            _maybe_start_webcodecs_pump()
                        else:
                            webcodecs_wanted[0] = False
                            WEBCODECS_WEBRTC_PEERS.discard(pc)
                            _stop_webcodecs_pump()
                        return

                    if ev_type == "renderer_fallback":
                        webcodecs_wanted[0] = False
                        WEBCODECS_WEBRTC_PEERS.discard(pc)
                        _stop_webcodecs_pump()
                        if data.get("renderer"):
                            SERVER_STATE["client_renderer"] = str(data["renderer"])[:32]
                        if str(data.get("renderer", "") or "").lower() in ("vp8", "webrtc"):
                            PYTHON_WEBRTC_PEERS.add(pc)
                        if str(data.get("renderer", "") or "").lower() in ("vp8", "webrtc", "ws_jpeg", "canvas_jpeg") and not WEBCODECS_WS_CLIENTS and len(WEBRTC_PEER_CONNECTIONS) <= 1:
                            try:
                                import media_sidecar
                                mgr = media_sidecar.get_global_sidecar()
                                if mgr.is_running() and str(data.get("reason", "") or "").lower() in ("zero_render_watchdog", "unsupported", "user_switch"):
                                    loop.run_in_executor(None, mgr.stop)
                                    SERVER_STATE["sidecar_active"] = False
                            except Exception:
                                pass
                        return

                    if ev_type == "auth" and is_control_channel:
                        if bool(data.get("webcodecs")):
                            webcodecs_wanted[0] = True
                            WEBCODECS_WEBRTC_PEERS.add(pc)
                            PYTHON_WEBRTC_PEERS.discard(pc)
                            raw_codecs = data.get("webcodecs_codecs")
                            if isinstance(raw_codecs, list) and raw_codecs:
                                client_wc_codecs.clear()
                                client_wc_codecs.update(str(c).lower() for c in raw_codecs if str(c).lower() in ("h264", "hevc", "av1"))
                        else:
                            webcodecs_wanted[0] = False
                            WEBCODECS_WEBRTC_PEERS.discard(pc)
                            if req_codec == "vp8":
                                PYTHON_WEBRTC_PEERS.add(pc)
                        client_invite = str(data.get("invite") or data.get("invite_token") or "").strip()
                        client_pin = str(data.get("pin", "")).strip()
                        server_pin = str(SERVER_STATE.get("pin", "")).strip()

                        if is_ip_rate_limited(peer_ip):
                            logger.warning(f"WebRTC peer {peer_ip} rate-limited.")
                            channel.send(json.dumps({
                                "type": "auth_fail",
                                "reason": "Too many failed PIN attempts. Access temporarily locked (max 5/min).",
                                "rate_limited": True
                            }))
                            channel.close()
                            return

                        if client_invite:
                            require_invite_approval = bool(SERVER_STATE.get("invite_require_approval", False))
                            ok_invite, err_reason = verify_invite_token(
                                client_invite,
                                consume_if_single_use=(not require_invite_approval),
                            )
                            if not ok_invite:
                                record_failed_pin_attempt(peer_ip)
                                logger.warning(f"WebRTC peer {peer_ip} invalid/expired invite token ({err_reason}).")
                                channel.send(json.dumps({
                                    "type": "auth_fail",
                                    "reason": err_reason or "Invalid or expired invite link",
                                }))
                                channel.close()
                                return

                            clear_failed_pin_attempts(peer_ip)
                            if require_invite_approval:
                                task = asyncio.create_task(_webrtc_approval_flow(
                                    pending_invite_token=client_invite,
                                    pending_device_label=str(data.get("device_label", "") or ""),
                                ))
                                approval_tasks.add(task)
                                task.add_done_callback(approval_tasks.discard)
                                return
                            if SERVER_STATE.get("invite_single_use", False):
                                emit_gui_status_update()
                            is_authenticated[0] = True
                            AUTHENTICATED_CONTROL_CHANNELS.add(channel)
                            _ensure_pc_session_registered(
                                client_label=str(data.get("device_label", "") or ""),
                                client_mode=str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
                            )
                            logger.info(f"WebRTC peer {peer_ip} authenticated via Private Share Link.")
                            channel.send(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                            _maybe_start_webcodecs_pump()
                            return

                        if server_pin and hmac.compare_digest(client_pin, server_pin):
                            clear_failed_pin_attempts(peer_ip)
                            is_authenticated[0] = True
                            AUTHENTICATED_CONTROL_CHANNELS.add(channel)
                            _ensure_pc_session_registered(
                                client_label=str(data.get("device_label", "") or ""),
                                client_mode=str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
                            )
                            logger.info(f"WebRTC peer {peer_ip} authenticated with valid PIN.")
                            channel.send(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                            _maybe_start_webcodecs_pump()
                            return
                        elif server_pin and not hmac.compare_digest(client_pin, server_pin):
                            record_failed_pin_attempt(peer_ip)
                            failed_count = len(FAILED_PIN_ATTEMPTS.get(peer_ip, []))
                            logger.warning(f"WebRTC peer {peer_ip} failed PIN verification (attempts: {failed_count}/5).")
                            channel.send(json.dumps({
                                "type": "auth_fail",
                                "reason": "Incorrect PIN",
                                "attempts_remaining": max(0, 5 - failed_count)
                            }))
                            channel.close()
                            return
                        elif SERVER_STATE.get("require_approval", True):
                            task = asyncio.create_task(_webrtc_approval_flow(
                                pending_device_label=str(data.get("device_label", "") or ""),
                            ))
                            approval_tasks.add(task)
                            task.add_done_callback(approval_tasks.discard)
                            return
                        else:
                            is_authenticated[0] = True
                            AUTHENTICATED_CONTROL_CHANNELS.add(channel)
                            _ensure_pc_session_registered(
                                client_label=str(data.get("device_label", "") or ""),
                                client_mode=str(SERVER_STATE.get("stream_mode", "gaming") or "gaming"),
                            )
                            channel.send(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                            _maybe_start_webcodecs_pump()
                            return

                    if not is_authenticated[0]:
                        if not SERVER_STATE.get("pin") and not SERVER_STATE.get("require_approval", True):
                            is_authenticated[0] = True
                            if is_control_channel:
                                AUTHENTICATED_CONTROL_CHANNELS.add(channel)
                            _ensure_pc_session_registered()
                        else:
                            return

                    if ev_type == "set_quality":
                        preset = apply_quality_preset(data.get("preset", "balanced"))
                        logger.info(f"WebRTC quality preset set to '{preset}'")
                        asyncio.create_task(_broadcast_control_json({"type": "stream_config", **build_stream_config_payload()}))
                    elif ev_type == "set_stream_config":
                        apply_stream_config(data)
                        logger.info(f"WebRTC stream config updated: {build_stream_config_payload()}")
                        asyncio.create_task(_broadcast_control_json({"type": "stream_config", **build_stream_config_payload()}))
                    elif ev_type == "set_audio":
                        client_audio_muted[0] = bool(data.get("muted", False))
                        if channel.readyState == "open":
                            channel.send(json.dumps({
                                "type": "audio_state",
                                "host_muted": bool(SERVER_STATE.get("audio_muted", False)),
                                "client_muted": bool(client_audio_muted[0]) or bool(session_audio_muted[0]),
                                "session_muted": bool(session_audio_muted[0]),
                                "audio_available": bool(SERVER_STATE.get("audio_available", False)),
                            }))
                    elif ev_type == "clipboard_get":
                        async def _send_webrtc_clipboard():
                            try:
                                clip_text, clip_seq = await _read_host_clipboard_snapshot(loop)
                                if channel.readyState == "open":
                                    channel.send(json.dumps({
                                        "type": "clipboard_update",
                                        "text": clip_text,
                                        "seq": clip_seq,
                                        "requested": True,
                                    }))
                            except Exception as clip_err:
                                logger.debug(f"WebRTC clipboard_get error: {clip_err}")
                        asyncio.create_task(_send_webrtc_clipboard())
                    else:
                        if session_input_locked[0]:
                            return
                        execute_client_event(data, screen_w, screen_h, tracker=tracker)
                        if ev_type == "touch_tap" or (
                            ev_type == "mouse_up"
                            and str(data.get("button", "left") or "left").lower() in ("left", "lmb", "primary", "0")
                        ):
                            _schedule_click_text_probe(loop, explicit_tap=(ev_type == "touch_tap"))
            except Exception as e:
                logger.debug(f"WebRTC DataChannel dispatch error: {e}")

    @pc.on("connectionstatechange")
    async def on_connectionstatechange():
        logger.info(f"WebRTC peer {peer_ip} connection state: {pc.connectionState}")
        if pc.connectionState in ("failed", "closed"):
            if not cleaned_up[0]:
                cleaned_up[0] = True
                _release_pc_resources()
                for t in list(approval_tasks):
                    t.cancel()
                if pc.connectionState == "failed":
                    await pc.close()

    @pc.on("iceconnectionstatechange")
    async def on_iceconnectionstatechange():
        logger.debug(f"WebRTC peer {peer_ip} ICE state: {pc.iceConnectionState}")
        if pc.iceConnectionState in ("failed", "closed"):
            if not cleaned_up[0]:
                cleaned_up[0] = True
                _release_pc_resources()
                for t in list(approval_tasks):
                    t.cancel()
                if pc.iceConnectionState == "failed":
                    await pc.close()

    async def _establishment_watchdog() -> None:
        try:
            await asyncio.sleep(15.0)
            if (
                pc in WEBRTC_PEER_CONNECTIONS
                and not approval_tasks
                and getattr(pc, "connectionState", "") not in ("connected", "closed")
            ):
                logger.info(
                    f"Closing abandoned WebRTC peer {peer_ip} after 15s handshake timeout (state={pc.connectionState})."
                )
                if not cleaned_up[0]:
                    cleaned_up[0] = True
                    _release_pc_resources()
                await pc.close()
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    watchdog_task_holder[0] = asyncio.create_task(_establishment_watchdog())

    return pc


async def handle_webrtc_ice_config(request: web.Request) -> web.Response:
    """Return Direct P2P ICE/STUN server configuration for connecting peers."""
    return web.json_response({
        "ice_servers": [{"urls": DEFAULT_STUN_URLS}],
        "prefer_direct_p2p": True,
        "ice_candidate_pool_size": 4,
    }, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


async def handle_webrtc_offer(request: web.Request) -> web.Response:
    """Handle incoming WebRTC SDP offer via direct HTTP endpoint and return local SDP answer."""
    try:
        data = await request.json()
        offer = RTCSessionDescription(sdp=data["sdp"], type=data["type"])
        prefer_codec = str(data.get("prefer_codec") or "h264").strip().lower()
        peer_ip = get_client_ip(request)
        sdp_text = str(offer.sdp or "")
        has_audio = ("\nm=audio " in sdp_text) or sdp_text.startswith("m=audio ")

        pc = await create_webrtc_peer_connection(
            peer_ip=peer_ip,
            prefer_codec=prefer_codec,
            enable_audio=has_audio,
            user_agent=str(request.headers.get("User-Agent", "") or ""),
        )
        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # Gather STUN srflx candidates cleanly before returning SDP answer
        await _wait_ice_gathering_complete(pc, max_wait=0.85)

        return web.json_response({
            "sdp": pc.localDescription.sdp,
            "type": pc.localDescription.type,
        }, headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Access-Control-Allow-Origin": "*",
        })
    except Exception as e:
        logger.error(f"Error handling WebRTC offer: {e}")
        return web.json_response({"error": str(e)}, status=400)


async def run_webrtc_global_signaling() -> None:
    """Listen for remote WebRTC SDP offers on 9-digit signaling broker and post STUN answers."""
    loop = asyncio.get_running_loop()
    processed_offers: Set[str] = set()
    last_poll_time = int(time.time() - 30)

    while True:
        try:
            my_id = SERVER_STATE.get("numeric_id", "")
            if not my_id:
                await asyncio.sleep(1.0)
                continue

            sig_topic = f"opendesk_sig_{my_id}"
            poll_url = f"{RENDEZVOUS_BROKER_URL}/{sig_topic}/json?poll=1&since={last_poll_time}"

            def do_poll() -> Optional[str]:
                try:
                    req = urllib.request.Request(
                        poll_url,
                        headers={"User-Agent": "Deskline/1.0"}
                    )
                    with urllib.request.urlopen(req, timeout=4) as r:
                        return r.read().decode("utf-8")
                except Exception:
                    return None

            data = await loop.run_in_executor(None, do_poll)
            if data:
                for line in data.splitlines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                        if obj.get("event") == "message" and "message" in obj:
                            inner = json.loads(obj["message"])
                            offer_id = str(inner.get("offer_id") or inner.get("id") or obj.get("id", "")).strip()
                            if not offer_id or offer_id in processed_offers:
                                continue

                            if inner.get("type") == "offer" and "sdp" in inner:
                                processed_offers.add(offer_id)
                                if len(processed_offers) > 300:
                                    processed_offers.clear()

                                logger.info(f"Incoming 9-digit WebRTC SDP offer: {offer_id}")

                                offer = RTCSessionDescription(sdp=inner["sdp"], type=inner["type"])
                                sdp_text = str(offer.sdp or "")
                                has_audio = ("\nm=audio " in sdp_text) or sdp_text.startswith("m=audio ")
                                pc = await create_webrtc_peer_connection(peer_ip=f"p2p-{offer_id[:6]}", enable_audio=has_audio)
                                await pc.setRemoteDescription(offer)
                                answer = await pc.createAnswer()
                                await pc.setLocalDescription(answer)

                                await _wait_ice_gathering_complete(pc, max_wait=0.85)

                                ans_topic = f"opendesk_ans_{my_id}"
                                ans_url = f"{RENDEZVOUS_BROKER_URL}/{ans_topic}"
                                ans_payload = {
                                    "offer_id": offer_id,
                                    "type": "answer",
                                    "sdp": pc.localDescription.sdp,
                                    "time": time.time(),
                                }
                                ans_body = json.dumps(ans_payload).encode("utf-8")

                                def do_post_answer():
                                    try:
                                        ans_req = urllib.request.Request(
                                            ans_url,
                                            data=ans_body,
                                            headers={
                                                "Title": "ans",
                                                "Tags": "opendesk_ans",
                                                "User-Agent": "Deskline/1.0",
                                                "Content-Type": "application/json",
                                            }
                                        )
                                        with urllib.request.urlopen(ans_req, timeout=5) as resp:
                                            return resp.status
                                    except Exception as ex:
                                        logger.warning(f"Error publishing WebRTC answer: {ex}")
                                        return None

                                await loop.run_in_executor(None, do_post_answer)
                                logger.info(f"Published WebRTC answer to {ans_topic} for offer {offer_id}")
                    except Exception as line_err:
                        logger.debug(f"Signaling line parse error: {line_err}")

            last_poll_time = int(time.time() - 5)
        except Exception as e:
            logger.debug(f"WebRTC global signaling tick note: {e}")

        await asyncio.sleep(1.0)


def create_app() -> web.Application:
    """Construct production aiohttp Application with CORS, status, QR, settings, firewall, and web routes."""
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/info", handle_info)
    app.router.add_get("/api/resolve", handle_resolve)
    app.router.add_get("/api/resolve/{id}", handle_resolve)
    app.router.add_get("/api/qr", handle_qr)
    app.router.add_post("/api/tunnel/toggle", handle_tunnel_toggle)
    app.router.add_post("/api/tunnel/reconnect", handle_tunnel_reconnect)
    app.router.add_post("/api/security/mode", handle_security_mode)
    app.router.add_post("/api/settings", handle_settings)
    app.router.add_post("/api/firewall/allow", handle_firewall_allow)
    app.router.add_post("/api/approval", handle_approval)
    app.router.add_post("/api/invite/regenerate", handle_invite_regenerate)
    app.router.add_post("/api/invite/revoke", handle_invite_revoke)
    app.router.add_post("/api/invite/config", handle_invite_config)
    app.router.add_post("/api/system/elevate", handle_system_elevate)
    app.router.add_get("/api/stream/config", handle_stream_config)
    app.router.add_post("/api/stream/config", handle_stream_config)
    app.router.add_get("/api/audio/config", handle_audio_config)
    app.router.add_post("/api/audio/config", handle_audio_config)
    app.router.add_get("/api/sessions", handle_sessions_list)
    app.router.add_post("/api/sessions/disconnect", handle_sessions_disconnect)
    app.router.add_post("/api/sessions/options", handle_sessions_options)
    app.router.add_get("/api/media/probe", handle_media_probe)
    app.router.add_get("/api/display/status", handle_display_status)
    app.router.add_post("/api/display/mode", handle_display_mode)
    app.router.add_post("/api/display/restore", handle_display_restore)
    app.router.add_get("/api/webrtc/ice-config", handle_webrtc_ice_config)
    app.router.add_post("/api/webrtc/offer", handle_webrtc_offer)
    app.router.add_get("/ws", handle_ws)

    # Static file routes if web asset directory exists
    web_dir = get_web_dir_path()
    if web_dir:
        app.router.add_static("/web", web_dir)
        app.router.add_static("/static", web_dir)

    return app


async def run_global_rendezvous_heartbeat():
    """Periodically publish this host's 12-digit Deskline ID & connection route to Global Rendezvous."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.run_in_executor(None, broadcast_rendezvous_now)
        except Exception as e:
            logger.debug(f"Rendezvous heartbeat note: {e}")
        await asyncio.sleep(20)


async def fetch_global_rendezvous(target_id: str) -> Optional[dict]:
    """Resolve a 12-digit Deskline ID across the internet via Global Rendezvous Directory."""
    loop = asyncio.get_running_loop()
    topic = f"opendesk_id_{target_id}"
    poll_url = f"{RENDEZVOUS_BROKER_URL}/{topic}/json?poll=1"

    def do_fetch():
        try:
            req = urllib.request.Request(
                poll_url,
                headers={"User-Agent": "Deskline/1.0"}
            )
            with urllib.request.urlopen(req, timeout=4) as r:
                data = r.read().decode("utf-8")
                lines = [l.strip() for l in data.splitlines() if l.strip()]
                for line in reversed(lines):
                    try:
                        obj = json.loads(line)
                        if obj.get("event") == "message" and "message" in obj:
                            inner = json.loads(obj["message"])
                            if inner.get("id") == target_id:
                                return inner
                    except Exception as parse_err:
                        logger.debug(f"do_fetch line parse error: {parse_err}")
                        continue
        except Exception as fetch_err:
            logger.warning(f"do_fetch request error for {target_id}: {fetch_err}")
        return None

    try:
        return await loop.run_in_executor(None, do_fetch)
    except Exception as e:
        logger.warning(f"Global rendezvous lookup error for {target_id}: {e}")
        return None


async def handle_resolve(request: web.Request) -> web.Response:
    """Resolve a 9-digit AnyDesk Number via ?id=... or /{id} to its LAN IP, Port, or Global WAN Tunnel."""
    raw_id = request.match_info.get("id") or request.query.get("id", "")
    clean_raw = str(raw_id or "").strip()
    target_id = re.sub(r"\D", "", clean_raw)

    # Fast Path: Empty ID, "self", or matching this host's ID
    if not clean_raw or clean_raw.lower() == "self" or target_id == SERVER_STATE["numeric_id"]:
        wan_url = SERVER_STATE.get("wan_url", "") if SERVER_STATE.get("wan_active") else ""
        lan_ip = SERVER_STATE.get("lan_ip", "")
        port = SERVER_STATE.get("port", 8088)
        return web.json_response({
            "found": True,
            "ip": lan_ip,
            "port": port,
            "url": wan_url or (f"http://{lan_ip}:{port}" if lan_ip else ""),
            "type": "self",
            "is_self": True
        })

    if len(target_id) not in (9, 12):
        return web.json_response({"found": False, "error": "Invalid 12-digit or 9-digit ID format"}, status=400)

    # Tier 1: Local Network (LAN) Peer Registry check (0ms latency direct local connect)
    prune_stale_peers(15.0)
    now = time.time()
    if target_id in PEER_REGISTRY:
        peer = PEER_REGISTRY[target_id]
        if now - peer.get("last_seen", 0) < 15.0:
            # Active liveness verification: ensure peer is accepting TCP connections (not dead/killed)
            if await check_peer_liveness(peer["ip"], peer["port"]):
                return web.json_response({
                    "found": True,
                    "ip": peer["ip"],
                    "port": peer["port"],
                    "type": "lan",
                    "is_self": False
                })
            else:
                logger.info(f"Purging dead LAN peer {target_id} at {peer['ip']}:{peer['port']}")
                PEER_REGISTRY.pop(target_id, None)
        else:
            PEER_REGISTRY.pop(target_id, None)

    # Tier 2: Check Global Internet Rendezvous Directory (AnyDesk-style ID discovery across any network)
    wan_peer = await fetch_global_rendezvous(target_id)
    if wan_peer:
        peer_age = time.time() - float(wan_peer.get("time", 0) or 0)
        if peer_age <= 300.0:
            wan_url = wan_peer.get("wan_url")
            lan_ip = wan_peer.get("lan_ip")
            port = wan_peer.get("port", 8088)
            is_self = (target_id == SERVER_STATE["numeric_id"])

            if wan_url:
                return web.json_response({
                    "found": True,
                    "url": wan_url,
                    "ip": lan_ip,
                    "port": port,
                    "type": "self" if is_self else "wan",
                    "is_self": is_self
                })
            elif lan_ip and _is_usable_lan_ipv4(str(lan_ip)):
                # Check if this LAN fallback is alive before returning
                if await check_peer_liveness(lan_ip, port):
                    return web.json_response({
                        "found": True,
                        "ip": lan_ip,
                        "port": port,
                        "type": "self" if is_self else "lan",
                        "is_self": is_self
                    })

    # Wait up to 0.5s for local UDP response if peer just broadcasted
    for _ in range(5):
        await asyncio.sleep(0.1)
        prune_stale_peers(15.0)
        if target_id in PEER_REGISTRY:
            peer = PEER_REGISTRY[target_id]
            if (time.time() - peer.get("last_seen", 0)) < 15.0:
                if await check_peer_liveness(peer["ip"], peer["port"]):
                    return web.json_response({
                        "found": True,
                        "ip": peer["ip"],
                        "port": peer["port"],
                        "type": "lan",
                        "is_self": False
                    })
                else:
                    logger.info(f"Purging dead LAN peer {target_id} in wait loop: {peer['ip']}:{peer['port']}")
                    PEER_REGISTRY.pop(target_id, None)
            else:
                PEER_REGISTRY.pop(target_id, None)

    return web.json_response({"found": False, "error": f"Deskline ID {target_id} is offline or not found"}, status=404)


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    """Handle incoming WebSocket stream from remote desktop, Mac, or mobile phone."""
    ws = web.WebSocketResponse(max_msg_size=2 * 1024 * 1024)
    await ws.prepare(request)

    peer = get_client_ip(request)
    is_tunnel = bool(request.headers.get("CF-Connecting-IP") or request.headers.get("CF-Ray"))
    logger.info(f"Incoming connection request from {peer} (tunnel={is_tunnel}).")

    # Host control listener (STRICTLY local-host only; blocks remote tunnel/LAN hijacking)
    is_host_control = (
        request.query.get("host_control") == "1"
        or request.query.get("role") == "host"
    )
    if is_host_control:
        if not is_local_host_request(request):
            logger.warning(f"Blocked unauthorized remote host-control WebSocket from {peer}.")
            await ws.close(code=4003, message=b"Forbidden: host-only control channel")
            return ws
        HOST_NOTIFY_CLIENTS.add(ws)
        try:
            await _broadcast_host_sessions_update()
            async for _ in ws:
                pass
        finally:
            HOST_NOTIFY_CLIENTS.discard(ws)
        return ws

    connected_clients.add(ws)
    tracker = _create_session_input_tracker()
    user_agent = str(request.headers.get("User-Agent", "") or "")
    ws_transport_label = (
        "WebSocket Tunnel"
        if is_tunnel
        else ("WebSocket Local" if peer in ("127.0.0.1", "::1", "localhost") else "WebSocket LAN")
    )
    ws_auth_flag = [False]
    ws_wc_active = [False]
    ws_wc_wanted = [False]
    ws_wc_codecs: Set[str] = {"h264"}
    ws_wc_task: List[Optional[asyncio.Task]] = [None]
    ws_audio_muted = [False]
    ws_audio_task: List[Optional[asyncio.Task]] = [None]
    session_input_locked = [False]
    session_audio_muted = [False]
    session_id_holder: List[Optional[str]] = [None]

    def _ensure_ws_session_registered(data: Optional[dict] = None) -> str:
        c_label = str(data.get("device_label", "") or "") if isinstance(data, dict) else ""
        mode_val = str(SERVER_STATE.get("stream_mode", "gaming") or "gaming")
        sid = _register_active_session(
            session_id=session_id_holder[0],
            peer_ip=str(peer or "unknown"),
            user_agent=user_agent,
            client_label=c_label,
            transport=ws_transport_label,
            mode=mode_val,
            ws=ws,
            tracker=tracker,
            input_locked_flag=session_input_locked,
            audio_muted_flag=session_audio_muted,
        )
        session_id_holder[0] = sid
        return sid

    def _stop_ws_audio() -> None:
        t_aud = ws_audio_task[0]
        if t_aud is not None and not t_aud.done():
            t_aud.cancel()
        ws_audio_task[0] = None

    async def _run_ws_audio_pump() -> None:
        sub = None
        try:
            import wasapi_audio
            sub = wasapi_audio.get_global_audio().subscribe(loop=loop)
            pkt_seq = 0
            while ws_auth_flag[0] and not ws.closed and (ws in authenticated_clients):
                chunk = await sub.wait_chunk_async(timeout=0.06)
                if chunk is None:
                    continue
                if ws_audio_muted[0] or session_audio_muted[0] or bool(SERVER_STATE.get("audio_muted", False)) or chunk.is_silent:
                    continue
                if _get_ws_buffered() > 131072:
                    continue
                pcm24k = wasapi_audio.downsample_48k_to_24k_stereo(chunk.pcm48k)
                pkt_seq += 1
                hdr = ODAD_HEADER_STRUCT.pack(b"ODAD", pkt_seq & 0xFFFFFFFF, 24000, 2, 0)
                await asyncio.wait_for(ws.send_bytes(hdr + pcm24k), timeout=1.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(f"WS audio pump stopped: {exc}")
        finally:
            if sub is not None:
                try:
                    sub.close()
                except Exception:
                    pass

    def _maybe_start_ws_audio() -> None:
        if not ws_auth_flag[0]:
            return
        t_aud = ws_audio_task[0]
        if t_aud is not None and not t_aud.done():
            return
        ws_audio_task[0] = loop.create_task(_run_ws_audio_pump())

    def _stop_ws_webcodecs(stop_sidecar: bool = True) -> None:
        ws_wc_active[0] = False
        WEBCODECS_WS_CLIENTS.discard(ws)
        t_cur = ws_wc_task[0]
        if t_cur is not None and not t_cur.done():
            t_cur.cancel()
        ws_wc_task[0] = None
        if stop_sidecar and not WEBRTC_PEER_CONNECTIONS and not WEBCODECS_WS_CLIENTS:
            SERVER_STATE["sidecar_active"] = False
            if authenticated_clients:
                SERVER_STATE["media_engine"] = "ws_jpeg"
                SERVER_STATE["video_codec"] = "WS JPEG"
                SERVER_STATE["codec_hardware"] = False
            try:
                import media_sidecar
                mgr = media_sidecar.get_global_sidecar()
                if mgr.is_running():
                    loop.run_in_executor(None, mgr.stop)
            except Exception:
                pass

    def _get_ws_buffered() -> int:
        tr = getattr(ws, "_req", None)
        transport = getattr(tr, "transport", None) if tr is not None else None
        if transport is not None and hasattr(transport, "get_write_buffer_size"):
            try:
                return int(transport.get_write_buffer_size() or 0)
            except Exception:
                return 0
        return 0

    def _maybe_start_ws_webcodecs() -> None:
        if not ws_wc_wanted[0] or not ws_auth_flag[0]:
            return
        t_cur = ws_wc_task[0]
        if t_cur is not None and not t_cur.done():
            return
        WEBCODECS_WS_CLIENTS.add(ws)

        def _on_ws_fallback(_reason: str) -> None:
            ws_wc_active[0] = False
            WEBCODECS_WS_CLIENTS.discard(ws)

        ws_wc_task[0] = loop.create_task(
            _run_webcodecs_odwc_pump(
                send_bytes_fn=ws.send_bytes,
                is_open_fn=lambda: not ws.closed and (ws in authenticated_clients),
                get_buffered_bytes_fn=_get_ws_buffered,
                max_buffered_bytes=(786432 if is_tunnel else 1572864),
                auth_flag=ws_auth_flag,
                active_flag=ws_wc_active,
                supported_codecs=ws_wc_codecs,
                on_fallback=_on_ws_fallback,
                is_tunnel=is_tunnel,
                max_chunk_bytes=65536,
            )
        )

    def _complete_ws_auth(data: Optional[dict] = None) -> None:
        ws_auth_flag[0] = True
        authenticated_clients.add(ws)
        if len(WEBRTC_PEER_CONNECTIONS) == 0 and len(authenticated_clients) <= 1:
            SERVER_STATE["dropped_frames"] = 0
            _fresh_mbps = int(SERVER_STATE.get("max_bitrate_mbps", 25) or 25)
            CONGESTION_CONTROLLER.set_user_ceiling(_fresh_mbps)
            SERVER_STATE["active_bitrate_mbps"] = _fresh_mbps
            SERVER_STATE["congestion_state"] = "optimal"
        if isinstance(data, dict) and bool(data.get("webcodecs")):
            ws_wc_wanted[0] = True
            raw_c = data.get("webcodecs_codecs")
            if isinstance(raw_c, list) and raw_c:
                ws_wc_codecs.clear()
                ws_wc_codecs.update(str(c).lower() for c in raw_c if str(c).lower() in ("h264", "hevc", "av1"))
            _maybe_start_ws_webcodecs()
        else:
            SERVER_STATE["media_engine"] = "ws_jpeg"
            SERVER_STATE["video_codec"] = "WS JPEG"
            SERVER_STATE["codec_hardware"] = False
        if isinstance(data, dict) and bool(data.get("audio")):
            ws_audio_muted[0] = bool(data.get("audio_muted", False))
            _maybe_start_ws_audio()
        _ensure_ws_session_registered(data)

    with mss.mss() as sct:
        monitor = sct.monitors[1]
        init_meta = {
            "type": "init",
            "width": monitor["width"],
            "height": monitor["height"],
            "fps_target": int(get_active_preset_config().get("fps", 30) or 30),
            "host_os": HOST_OS,
            "capture_backend": SERVER_STATE.get("capture_backend", "MSS"),
            "video_codec": SERVER_STATE.get("video_codec", "VP8"),
            "codec_hardware": bool(SERVER_STATE.get("codec_hardware", False)),
            "foreground_game": str(SERVER_STATE.get("foreground_game", "") or ""),
            "foreground_category": str(SERVER_STATE.get("foreground_category", "desktop") or "desktop"),
            "text_input_active": bool(SERVER_STATE.get("text_input_active", False)),
            "cursor_ibeam": bool(SERVER_STATE.get("cursor_ibeam", False)),
            **build_stream_config_payload(),
        }
        await ws.send_str(json.dumps(init_meta))

    loop = asyncio.get_running_loop()
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                ev_type = data.get("type")

                if ev_type == "ping":
                    if data.get("rtt_ms") is not None:
                        try:
                            SERVER_STATE["current_rtt_ms"] = max(0, int(float(data["rtt_ms"])))
                        except Exception:
                            pass
                    await ws.send_str(json.dumps({"type": "pong", "t": data.get("t")}))
                    continue

                if ev_type == "rtt_report":
                    if data.get("rtt_ms") is not None:
                        try:
                            SERVER_STATE["current_rtt_ms"] = max(0, int(float(data["rtt_ms"])))
                        except Exception:
                            pass
                    continue

                if ev_type == "net_feedback":
                    if ws in authenticated_clients:
                        new_mbps = handle_client_net_feedback(data)
                        if new_mbps is not None:
                            await _broadcast_control_json({
                                "type": "stream_config",
                                "active_bitrate_mbps": new_mbps,
                                "congestion_state": SERVER_STATE.get("congestion_state", "optimal"),
                            })
                    continue

                if ev_type == "request_keyframe":
                    if ws in authenticated_clients:
                        handle_client_keyframe_request()
                    continue

                if ev_type == "webcodecs_ready":
                    if bool(data.get("enabled", True)):
                        ws_wc_wanted[0] = True
                        raw_codecs = data.get("codecs")
                        if isinstance(raw_codecs, list) and raw_codecs:
                            ws_wc_codecs.clear()
                            ws_wc_codecs.update(str(c).lower() for c in raw_codecs if str(c).lower() in ("h264", "hevc", "av1"))
                        _maybe_start_ws_webcodecs()
                    else:
                        ws_wc_wanted[0] = False
                        _stop_ws_webcodecs(stop_sidecar=False)
                    continue

                if ev_type == "renderer_fallback":
                    ws_wc_wanted[0] = False
                    want_stop = str(data.get("renderer", "") or "").lower() in ("ws_jpeg", "canvas_jpeg") and str(data.get("reason", "") or "").lower() in ("zero_render_watchdog", "unsupported", "user_switch")
                    _stop_ws_webcodecs(stop_sidecar=want_stop)
                    if not WEBRTC_PEER_CONNECTIONS and not WEBCODECS_WS_CLIENTS:
                        SERVER_STATE["sidecar_active"] = False
                        SERVER_STATE["media_engine"] = "ws_jpeg"
                    if data.get("renderer"):
                        SERVER_STATE["client_renderer"] = str(data["renderer"])[:32]
                    continue

                if ev_type == "auth":
                    client_invite = str(data.get("invite") or data.get("invite_token") or "").strip()
                    client_pin = str(data.get("pin", "")).strip()
                    server_pin = str(SERVER_STATE.get("pin", "")).strip()

                    # Rate limiting check: max 5 failed attempts per minute per IP to prevent brute force
                    if is_ip_rate_limited(peer):
                        logger.warning(f"Client {peer} rate-limited: exceeded max failed PIN attempts.")
                        await ws.send_str(json.dumps({
                            "type": "auth_fail",
                            "reason": "Too many failed PIN attempts. Access temporarily locked (max 5/min).",
                            "rate_limited": True
                        }))
                        await ws.close()
                        break

                    # 0. Private Share Link Invite Token Auth
                    if client_invite:
                        require_invite_approval = bool(SERVER_STATE.get("invite_require_approval", False))
                        ok_invite, err_reason = verify_invite_token(
                            client_invite,
                            consume_if_single_use=(not require_invite_approval),
                        )
                        if not ok_invite:
                            record_failed_pin_attempt(peer)
                            logger.warning(f"Client {peer} rejected invalid/expired invite token ({err_reason}).")
                            await ws.send_str(json.dumps({
                                "type": "auth_fail",
                                "reason": err_reason or "Invalid or expired invite link",
                            }))
                            await ws.close()
                            break

                        clear_failed_pin_attempts(peer)
                        if require_invite_approval:
                            req_id = str(uuid.uuid4())[:8]
                            app_event = asyncio.Event()
                            PENDING_APPROVALS[req_id] = {
                                "event": app_event,
                                "decision": None,
                                "ip": peer,
                            }
                            await ws.send_str(json.dumps({"type": "waiting_approval"}))
                            req_time = time.strftime("%H:%M:%S")
                            await _notify_host_of_approval(req_id, str(peer), req_time)
                            try:
                                await asyncio.wait_for(app_event.wait(), timeout=45.0)
                                decision = PENDING_APPROVALS[req_id].get("decision")
                            except asyncio.TimeoutError:
                                decision = "timeout"
                            finally:
                                PENDING_APPROVALS.pop(req_id, None)

                            if decision == "accept":
                                if SERVER_STATE.get("invite_single_use", False) and not consume_single_use_invite(client_invite):
                                    await ws.send_str(json.dumps({"type": "auth_fail", "reason": "Invite link already consumed or expired"}))
                                    await ws.close()
                                    break
                                _complete_ws_auth(data)
                                logger.info(f"Client {peer} accepted by host via invite link.")
                                await ws.send_str(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                                continue
                            else:
                                reason = "Connection Rejected by Host" if decision == "reject" else "Connection Request Timed Out"
                                logger.info(f"Client {peer} invite rejected ({reason}).")
                                await ws.send_str(json.dumps({"type": "auth_fail", "reason": reason}))
                                await ws.close()
                                break
                        else:
                            if SERVER_STATE.get("invite_single_use", False):
                                emit_gui_status_update()
                            _complete_ws_auth(data)
                            logger.info(f"Client {peer} authenticated via Private Share Link.")
                            await ws.send_str(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                            continue

                    # 1. Valid PIN provided (constant-time)
                    if server_pin and hmac.compare_digest(client_pin, server_pin):
                        clear_failed_pin_attempts(peer)
                        _complete_ws_auth(data)
                        logger.info(f"Client {peer} authenticated with valid PIN.")
                        await ws.send_str(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                        continue
                    elif server_pin and not hmac.compare_digest(client_pin, server_pin):
                        record_failed_pin_attempt(peer)
                        failed_count = len(FAILED_PIN_ATTEMPTS.get(str(peer or "unknown").strip(), []))
                        logger.warning(f"Client {peer} failed PIN verification (failed attempts: {failed_count}/5).")
                        await ws.send_str(json.dumps({
                            "type": "auth_fail",
                            "reason": "Incorrect PIN",
                            "attempts_remaining": max(0, 5 - failed_count)
                        }))
                        await ws.close()
                        break

                    # 2. No PIN set - check if Host Approval is required
                    if SERVER_STATE.get("require_approval", True):
                        req_id = str(uuid.uuid4())[:8]
                        app_event = asyncio.Event()
                        PENDING_APPROVALS[req_id] = {
                            "event": app_event,
                            "decision": None,
                            "ip": peer,
                        }
                        # Never expose req_id to the untrusted connecting viewer
                        await ws.send_str(json.dumps({"type": "waiting_approval"}))
                        req_time = time.strftime("%H:%M:%S")
                        await _notify_host_of_approval(req_id, str(peer), req_time)

                        try:
                            await asyncio.wait_for(app_event.wait(), timeout=45.0)
                            decision = PENDING_APPROVALS[req_id].get("decision")
                        except asyncio.TimeoutError:
                            decision = "timeout"
                        finally:
                            PENDING_APPROVALS.pop(req_id, None)

                        if decision == "accept":
                            _complete_ws_auth(data)
                            logger.info(f"Client {peer} accepted by host.")
                            await ws.send_str(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                            continue
                        else:
                            reason = "Connection Rejected by Host" if decision == "reject" else "Connection Request Timed Out"
                            logger.info(f"Client {peer} rejected ({reason}).")
                            await ws.send_str(json.dumps({"type": "auth_fail", "reason": reason}))
                            await ws.close()
                            break
                    else:
                        # Open access: auto-authenticate
                        _complete_ws_auth(data)
                        logger.info(f"Client {peer} auto-authenticated (Open Access).")
                        await ws.send_str(json.dumps(_build_auth_ok_payload(session_id_holder[0])))
                        continue

                if ws not in authenticated_clients:
                    if not SERVER_STATE.get("pin") and not SERVER_STATE.get("require_approval", True):
                        _complete_ws_auth(data)
                    else:
                        continue

                if ev_type == "set_quality":
                    preset = apply_quality_preset(data.get("preset", "balanced"))
                    emit_gui_status_update()
                    logger.info(f"Quality preset set to '{preset}'")
                    await _broadcast_control_json({"type": "stream_config", **build_stream_config_payload()})
                elif ev_type == "set_stream_config":
                    apply_stream_config(data)
                    logger.info(f"Stream config updated via WS: {build_stream_config_payload()}")
                    await _broadcast_control_json({"type": "stream_config", **build_stream_config_payload()})
                elif ev_type == "set_audio":
                    ws_audio_muted[0] = bool(data.get("muted", False))
                    if not ws_audio_muted[0]:
                        _maybe_start_ws_audio()
                    await ws.send_str(json.dumps({
                        "type": "audio_state",
                        "host_muted": bool(SERVER_STATE.get("audio_muted", False)),
                        "client_muted": bool(ws_audio_muted[0]) or bool(session_audio_muted[0]),
                        "session_muted": bool(session_audio_muted[0]),
                        "audio_available": bool(SERVER_STATE.get("audio_available", False)),
                    }))
                elif ev_type == "clipboard_get":
                    clip_text, clip_seq = await _read_host_clipboard_snapshot(loop)
                    await ws.send_str(json.dumps({
                        "type": "clipboard_update",
                        "text": clip_text,
                        "seq": clip_seq,
                        "requested": True,
                    }))
                else:
                    if session_input_locked[0]:
                        continue
                    if ev_type in _FAST_INLINE_INPUT_EVENTS and not (
                        ev_type in ("mouse_down", "mouse_up") and data.get("x") is not None
                    ):
                        execute_client_event(data, monitor["width"], monitor["height"], tracker=tracker)
                    else:
                        await loop.run_in_executor(None, execute_client_event, data, monitor["width"], monitor["height"], tracker)
                    if ev_type == "touch_tap" or (
                        ev_type == "mouse_up"
                        and str(data.get("button", "left") or "left").lower() in ("left", "lmb", "primary", "0")
                    ):
                        _schedule_click_text_probe(loop, explicit_tap=(ev_type == "touch_tap"))

            elif msg.type == WSMsgType.BINARY and len(msg.data) >= 4:
                ack_seq = int.from_bytes(msg.data[:4], "little")
                WS_CLIENT_ACK_SEQ[ws] = max(WS_CLIENT_ACK_SEQ.get(ws, 0), ack_seq)
                WS_CLIENT_ACK_TS[ws] = time.perf_counter()

            elif msg.type == WSMsgType.ERROR:
                logger.error(f"WebSocket error on client {peer}: {ws.exception()}")

    finally:
        _unregister_active_session(session_id_holder[0])
        session_id_holder[0] = None
        _stop_ws_audio()
        _stop_ws_webcodecs()
        if tracker is not None:
            try:
                tracker.release_all()
            except Exception:
                pass
        connected_clients.discard(ws)
        authenticated_clients.discard(ws)
        WEBCODECS_WS_CLIENTS.discard(ws)
        WS_CLIENT_SENT_SEQ.pop(ws, None)
        WS_CLIENT_ACK_SEQ.pop(ws, None)
        WS_CLIENT_ACK_TS.pop(ws, None)
        if not WEBRTC_PEER_CONNECTIONS and not WEBCODECS_WS_CLIENTS:
            try:
                import media_sidecar
                if media_sidecar.get_global_sidecar().is_running():
                    threading.Thread(target=media_sidecar.shutdown_global_sidecar, daemon=True).start()
                    SERVER_STATE["sidecar_active"] = False
                    SERVER_STATE["media_engine"] = "python_webrtc"
            except Exception:
                pass
        if not WEBRTC_PEER_CONNECTIONS and not WEBCODECS_WS_CLIENTS and not connected_clients:
            try:
                asyncio.get_running_loop().run_in_executor(None, _restore_display_on_disconnect_safe)
            except Exception:
                threading.Thread(target=_restore_display_on_disconnect_safe, daemon=True).start()
        logger.info(f"Client {peer} disconnected. Active sessions: {len(connected_clients)}")

    return ws


def process_remote_input(event: dict, screen_w: int, screen_h: int, tracker: Any = None) -> None:
    """Safely process and inject remote input events into the host OS (SendInput ScanCodes + relative mouse)."""
    try:
        ev_type = event.get("type")
        if ev_type == "release_all":
            if tracker is not None:
                tracker.release_all()
            return

        if ev_type == "mouse_move_rel":
            dx = float(event.get("dx", 0.0) or 0.0)
            dy = float(event.get("dy", 0.0) or 0.0)
            if tracker is not None:
                tracker.move_rel(dx, dy)
            else:
                try:
                    import game_input
                    game_input.send_mouse_relative(dx, dy)
                except Exception:
                    if HOST_OS != "win32":
                        pyautogui.moveRel(int(round(dx)), int(round(dy)))
            return

        if ev_type == "touch_tap":
            button = str(event.get("button", "left") or "left")
            norm_x = event.get("x")
            norm_y = event.get("y")
            if norm_x is not None and norm_y is not None:
                if tracker is not None and HOST_OS == "win32":
                    tracker.move_abs(float(norm_x), float(norm_y), screen_w, screen_h)
                else:
                    target_x = int(min(max(float(norm_x), 0.0), 1.0) * (screen_w - 1))
                    target_y = int(min(max(float(norm_y), 0.0), 1.0) * (screen_h - 1))
                    if HOST_OS == "win32":
                        ctypes.windll.user32.SetCursorPos(target_x, target_y)
                    else:
                        pyautogui.moveTo(target_x, target_y)
                time.sleep(0.008)
            if tracker is not None and HOST_OS == "win32":
                tracker.mouse_down(button)
                time.sleep(0.025)
                tracker.mouse_up(button)
            elif HOST_OS == "win32":
                down_flag, up_flag = {
                    "left": (0x0002, 0x0004),
                    "right": (0x0008, 0x0010),
                    "middle": (0x0020, 0x0040),
                }.get(button, (0x0002, 0x0004))
                ctypes.windll.user32.mouse_event(down_flag, 0, 0, 0, 0)
                time.sleep(0.025)
                ctypes.windll.user32.mouse_event(up_flag, 0, 0, 0, 0)
            else:
                if button in ("left", "right", "middle"):
                    pyautogui.mouseDown(button=button)
                    time.sleep(0.025)
                    pyautogui.mouseUp(button=button)
            return

        if ev_type == "mouse_move":
            norm_x = float(event.get("x", 0.0))
            norm_y = float(event.get("y", 0.0))
            if tracker is not None and HOST_OS == "win32":
                tracker.move_abs(norm_x, norm_y, screen_w, screen_h)
            else:
                target_x = int(min(max(norm_x, 0.0), 1.0) * (screen_w - 1))
                target_y = int(min(max(norm_y, 0.0), 1.0) * (screen_h - 1))
                if HOST_OS == "win32":
                    ctypes.windll.user32.SetCursorPos(target_x, target_y)
                else:
                    pyautogui.moveTo(target_x, target_y)

        elif ev_type == "mouse_down":
            button = str(event.get("button", "left") or "left")
            norm_x = event.get("x")
            norm_y = event.get("y")
            if norm_x is not None and norm_y is not None:
                if tracker is not None and HOST_OS == "win32":
                    tracker.move_abs(float(norm_x), float(norm_y), screen_w, screen_h)
                    time.sleep(0.004)
                else:
                    target_x = int(min(max(float(norm_x), 0.0), 1.0) * (screen_w - 1))
                    target_y = int(min(max(float(norm_y), 0.0), 1.0) * (screen_h - 1))
                    if HOST_OS == "win32":
                        ctypes.windll.user32.SetCursorPos(target_x, target_y)
                    else:
                        pyautogui.moveTo(target_x, target_y)

            if tracker is not None and HOST_OS == "win32":
                tracker.mouse_down(button)
            elif HOST_OS == "win32":
                flags = {
                    "left": 0x0002,   # MOUSEEVENTF_LEFTDOWN
                    "right": 0x0008,  # MOUSEEVENTF_RIGHTDOWN
                    "middle": 0x0020, # MOUSEEVENTF_MIDDLEDOWN
                }.get(button, 0x0002)
                ctypes.windll.user32.mouse_event(flags, 0, 0, 0, 0)
            else:
                if button in ("left", "right", "middle"):
                    pyautogui.mouseDown(button=button)

        elif ev_type == "mouse_up":
            button = str(event.get("button", "left") or "left")
            norm_x = event.get("x")
            norm_y = event.get("y")
            if norm_x is not None and norm_y is not None:
                if tracker is not None and HOST_OS == "win32":
                    tracker.move_abs(float(norm_x), float(norm_y), screen_w, screen_h)
                    time.sleep(0.004)
                else:
                    target_x = int(min(max(float(norm_x), 0.0), 1.0) * (screen_w - 1))
                    target_y = int(min(max(float(norm_y), 0.0), 1.0) * (screen_h - 1))
                    if HOST_OS == "win32":
                        ctypes.windll.user32.SetCursorPos(target_x, target_y)
                    else:
                        pyautogui.moveTo(target_x, target_y)

            if tracker is not None and HOST_OS == "win32":
                tracker.mouse_up(button)
            elif HOST_OS == "win32":
                flags = {
                    "left": 0x0004,   # MOUSEEVENTF_LEFTUP
                    "right": 0x0010,  # MOUSEEVENTF_RIGHTUP
                    "middle": 0x0040, # MOUSEEVENTF_MIDDLEUP
                }.get(button, 0x0004)
                ctypes.windll.user32.mouse_event(flags, 0, 0, 0, 0)
            else:
                if button in ("left", "right", "middle"):
                    pyautogui.mouseUp(button=button)

        elif ev_type == "mouse_scroll":
            delta = int(event.get("delta", 0))
            if tracker is not None and HOST_OS == "win32":
                tracker.wheel(delta)
            elif HOST_OS == "win32":
                ctypes.windll.user32.mouse_event(0x0800, 0, 0, delta * 120, 0)
            else:
                pyautogui.scroll(delta * 120)

        elif ev_type == "mouse_hscroll":
            delta = int(event.get("delta", 0))
            if tracker is not None and HOST_OS == "win32":
                tracker.hwheel(delta)
            elif HOST_OS == "win32":
                ctypes.windll.user32.mouse_event(0x01000, 0, 0, delta * 120, 0)
            else:
                pyautogui.hscroll(delta * 120)

        elif ev_type == "key_down":
            raw_key = str(event.get("key", "") or "")
            raw_code = str(event.get("code", "") or "")
            handled = False
            if HOST_OS == "win32":
                try:
                    import game_input
                    norm_key = game_input.normalize_key_name(raw_key, raw_code)
                    if norm_key:
                        if tracker is not None:
                            handled = bool(tracker.key_down(norm_key))
                        else:
                            handled = bool(game_input.send_scancode_key(norm_key, True))
                except Exception:
                    handled = False
            if not handled:
                key_name = map_js_key_to_pyautogui(raw_key, raw_code)
                if key_name:
                    pyautogui.keyDown(key_name)

        elif ev_type == "key_up":
            raw_key = str(event.get("key", "") or "")
            raw_code = str(event.get("code", "") or "")
            handled = False
            if HOST_OS == "win32":
                try:
                    import game_input
                    norm_key = game_input.normalize_key_name(raw_key, raw_code)
                    if norm_key:
                        if tracker is not None:
                            handled = bool(tracker.key_up(norm_key))
                        else:
                            handled = bool(game_input.send_scancode_key(norm_key, False))
                except Exception:
                    handled = False
            if not handled:
                key_name = map_js_key_to_pyautogui(raw_key, raw_code)
                if key_name:
                    pyautogui.keyUp(key_name)

    except Exception as e:
        logger.debug(f"Input suppressed error: {e}")


def _win32_clipboard_apis():
    """Return configured Win32 (user32, kernel32) with 64-bit pointer safety."""
    global _WIN32_CLIPBOARD_CONFIGURED
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if not _WIN32_CLIPBOARD_CONFIGURED:
        from ctypes import wintypes
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.GetClipboardSequenceNumber.argtypes = []
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p
        _WIN32_CLIPBOARD_CONFIGURED = True
    return user32, kernel32


def _open_clipboard_retry(user32: Any, attempts: int = 5) -> bool:
    """Retry OpenClipboard briefly to tolerate transient Windows clipboard locks."""
    for _ in range(attempts):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.01)
    return False


def _get_windows_clipboard_seq() -> int:
    """Return Windows clipboard sequence counter (0 outside win32)."""
    if HOST_OS != "win32":
        return 0
    try:
        user32, _ = _win32_clipboard_apis()
        return int(user32.GetClipboardSequenceNumber() or 0)
    except Exception:
        return 0


def _get_windows_clipboard_text() -> str:
    """Safely read Unicode text from the Windows clipboard via user32/kernel32."""
    if HOST_OS != "win32":
        return ""
    try:
        user32, kernel32 = _win32_clipboard_apis()
        CF_UNICODETEXT = 13
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        if not _open_clipboard_retry(user32):
            return ""
        try:
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return ""
            h_data = user32.GetClipboardData(CF_UNICODETEXT)
            if not h_data:
                return ""
            ptr = kernel32.GlobalLock(h_data)
            if not ptr:
                return ""
            try:
                text = ctypes.wstring_at(ptr) or ""
            finally:
                kernel32.GlobalUnlock(h_data)
            return text[:MAX_CLIPBOARD_CHARS]
        finally:
            user32.CloseClipboard()
    except Exception:
        return ""


def _set_windows_clipboard_text(text: str) -> bool:
    """Safely write Unicode text directly to the Windows clipboard via user32/kernel32."""
    if HOST_OS != "win32":
        return False
    try:
        user32, kernel32 = _win32_clipboard_apis()
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002

        capped = str(text)[:MAX_CLIPBOARD_CHARS]
        raw = (capped + "\0").encode("utf-16-le")
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            return False
        ctypes.memmove(ptr, raw, len(raw))
        kernel32.GlobalUnlock(h_mem)

        if not _open_clipboard_retry(user32):
            kernel32.GlobalFree(h_mem)
            return False
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
                kernel32.GlobalFree(h_mem)
                return False
        finally:
            user32.CloseClipboard()
        return True
    except Exception:
        return False


def _get_host_clipboard_text() -> str:
    """Read current host OS clipboard text, capped at MAX_CLIPBOARD_CHARS."""
    if HOST_OS == "win32":
        txt = _get_windows_clipboard_text()
        if txt:
            return txt[:MAX_CLIPBOARD_CHARS]
    try:
        import pyperclip
        val = pyperclip.paste()
        if isinstance(val, str) and val:
            return val[:MAX_CLIPBOARD_CHARS]
    except Exception:
        pass
    return ""


def _set_host_clipboard_text(text: str) -> bool:
    """Write text to host OS clipboard and sync loop-prevention snapshot state."""
    global _LAST_HOST_CLIPBOARD_TEXT, _LAST_HOST_CLIPBOARD_SEQ
    capped = str(text or "")[:MAX_CLIPBOARD_CHARS]
    if not capped:
        return False
    copied = False
    with _CLIPBOARD_LOCK:
        if HOST_OS == "win32":
            copied = _set_windows_clipboard_text(capped)
        if not copied:
            try:
                import pyperclip
                pyperclip.copy(capped)
                copied = True
            except Exception:
                copied = _set_windows_clipboard_text(capped)
        if copied:
            _LAST_HOST_CLIPBOARD_TEXT = capped
            _LAST_HOST_CLIPBOARD_SEQ = _get_windows_clipboard_seq()
    return copied


async def _read_host_clipboard_snapshot(loop: asyncio.AbstractEventLoop) -> Tuple[str, int]:
    """Read host clipboard text in an executor and update snapshot state."""
    global _LAST_HOST_CLIPBOARD_TEXT, _LAST_HOST_CLIPBOARD_SEQ
    text = await loop.run_in_executor(None, _get_host_clipboard_text)
    seq = _get_windows_clipboard_seq()
    with _CLIPBOARD_LOCK:
        _LAST_HOST_CLIPBOARD_SEQ = seq
        if text:
            _LAST_HOST_CLIPBOARD_TEXT = text
    return text, seq


def map_js_key_to_pyautogui(key: str, code: str) -> str:
    """Map browser JS KeyboardEvent keys AND PyQt5 RemoteSessionWidget key names to PyAutoGUI."""
    raw = str(key or "")
    k_low = raw.strip().lower()
    mapping = {
        "enter": "enter",
        "return": "enter",
        "backspace": "backspace",
        "tab": "tab",
        "escape": "esc",
        "esc": "esc",
        "control": "ctrl",
        "ctrl": "ctrl",
        "shift": "shift",
        "alt": "option" if HOST_OS == "darwin" else "alt",
        "option": "option" if HOST_OS == "darwin" else "alt",
        "meta": "command" if HOST_OS == "darwin" else "win",
        "win": "command" if HOST_OS == "darwin" else "win",
        "command": "command" if HOST_OS == "darwin" else "win",
        "arrowup": "up",
        "up": "up",
        "arrowdown": "down",
        "down": "down",
        "arrowleft": "left",
        "left": "left",
        "arrowright": "right",
        "right": "right",
        "delete": "delete",
        "del": "delete",
        "home": "home",
        "end": "end",
        "pageup": "pageup",
        "pagedown": "pagedown",
        "space": "space",
        "capslock": "capslock",
        "insert": "insert",
        "printscreen": "printscreen",
        "numlock": "numlock",
    }
    for i in range(1, 13):
        mapping[f"f{i}"] = f"f{i}"

    if raw == " ":
        return "space"
    if k_low in mapping:
        return mapping[k_low]
    if len(raw) == 1 and raw.isprintable():
        return raw.lower()
    return ""


def execute_client_event(data: dict, monitor_w: int, monitor_h: int, tracker: Any = None) -> None:
    """Execute incoming remote desktop input event (stream config, quality, clipboard, hotkey, key, mouse)."""
    global _LAST_INPUT_ACTIVITY_TS
    ev_type = data.get("type")
    if ev_type not in ("set_quality", "set_stream_config", "ping", "rtt_report"):
        _LAST_INPUT_ACTIVITY_TS = time.monotonic()

    if ev_type == "set_quality":
        preset = apply_quality_preset(data.get("preset", "balanced"))
        logger.info(f"Quality preset set to '{preset}'")

    elif ev_type == "set_stream_config":
        apply_stream_config(data)

    elif ev_type == "clipboard_sync":
        text = str(data.get("text", "") or "")
        if text:
            if _set_host_clipboard_text(text):
                logger.info(f"Clipboard synced ({min(len(text), MAX_CLIPBOARD_CHARS)} chars).")
            else:
                logger.warning("Clipboard sync failed (OS clipboard and pyperclip unavailable).")

    elif ev_type == "text_input":
        text = data.get("text", "")
        if text:
            handled = False
            if HOST_OS == "win32":
                try:
                    import game_input
                    handled = bool(game_input.send_unicode_text(str(text)) > 0)
                except Exception:
                    handled = False
            if not handled:
                pyautogui.write(str(text))

    elif ev_type == "hotkey_combo":
        modifiers = data.get("modifiers", [])
        key = data.get("key", "")
        if key:
            keys_to_press = []
            for m in modifiers:
                m_low = str(m or "").strip().lower()
                if m_low in ("ctrl", "control", "lctrl", "rctrl"):
                    keys_to_press.append("command" if HOST_OS == "darwin" else "ctrl")
                elif m_low in ("alt", "option", "lalt", "ralt"):
                    keys_to_press.append("option" if HOST_OS == "darwin" else "alt")
                elif m_low in ("shift", "lshift", "rshift"):
                    keys_to_press.append("shift")
                elif m_low in ("win", "meta", "command", "super"):
                    keys_to_press.append("command" if HOST_OS == "darwin" else "win")
            keys_to_press.append(str(key))
            sc_ok = False
            if HOST_OS == "win32":
                try:
                    import game_input
                    sc_ok = bool(game_input.send_scancode_combo(keys_to_press))
                except Exception:
                    sc_ok = False
            if not sc_ok:
                try:
                    pyautogui.hotkey(*keys_to_press)
                except Exception as e:
                    logger.warning(f"Error executing hotkey {keys_to_press}: {e}")

    elif ev_type == "key_tap":
        raw_key = str(data.get("key", "") or "")
        raw_code = str(data.get("code", "") or "")
        try:
            if "hold_sec" in data and data["hold_sec"] is not None:
                hold_sec = max(0.0, min(0.25, float(data["hold_sec"])))
            elif "hold_ms" in data and data["hold_ms"] is not None:
                hold_sec = max(0.0, min(0.25, float(data["hold_ms"]) / 1000.0))
            else:
                hold_sec = 0.025
        except Exception:
            hold_sec = 0.025
        handled = False
        if HOST_OS == "win32":
            try:
                import game_input
                if tracker is not None:
                    handled = bool(tracker.tap_key(raw_key, raw_code, hold_sec=hold_sec))
                else:
                    norm_k = game_input.normalize_key_name(raw_key, raw_code)
                    if norm_k:
                        ok_d = game_input.send_scancode_key(norm_k, True)
                        if hold_sec > 0:
                            time.sleep(hold_sec)
                        ok_u = game_input.send_scancode_key(norm_k, False)
                        handled = bool(ok_d and ok_u)
            except Exception:
                handled = False
        if not handled:
            key_name = map_js_key_to_pyautogui(raw_key, raw_code)
            if key_name:
                pyautogui.press(key_name)

    elif ev_type == "combo_down":
        raw_keys = data.get("keys")
        if isinstance(raw_keys, list):
            keys = [str(k) for k in raw_keys if str(k or "").strip()]
            if keys:
                handled = False
                if HOST_OS == "win32":
                    try:
                        import game_input
                        if tracker is not None:
                            handled = bool(tracker.combo_down(keys))
                        else:
                            norm_keys = [
                                (k if k in game_input.SCANCODE_MAP else game_input.normalize_key_name(k))
                                for k in keys
                            ]
                            if all(nk and nk in game_input.SCANCODE_MAP for nk in norm_keys):
                                handled = all(game_input.send_scancode_key(nk, True) for nk in norm_keys)
                    except Exception:
                        handled = False
                if not handled:
                    for k in keys:
                        kn = map_js_key_to_pyautogui(k, "")
                        if kn:
                            pyautogui.keyDown(kn)

    elif ev_type == "combo_up":
        raw_keys = data.get("keys")
        if isinstance(raw_keys, list):
            keys = [str(k) for k in raw_keys if str(k or "").strip()]
            if keys:
                handled = False
                if HOST_OS == "win32":
                    try:
                        import game_input
                        if tracker is not None:
                            handled = bool(tracker.combo_up(keys))
                        else:
                            norm_keys = [
                                (k if k in game_input.SCANCODE_MAP else game_input.normalize_key_name(k))
                                for k in keys
                            ]
                            valid = [nk for nk in norm_keys if nk and nk in game_input.SCANCODE_MAP]
                            if valid:
                                handled = all(game_input.send_scancode_key(nk, False) for nk in reversed(valid))
                    except Exception:
                        handled = False
                if not handled:
                    for k in reversed(keys):
                        kn = map_js_key_to_pyautogui(k, "")
                        if kn:
                            pyautogui.keyUp(kn)

    elif ev_type == "combo_tap":
        raw_keys = data.get("keys")
        if isinstance(raw_keys, list):
            keys = [str(k) for k in raw_keys if str(k or "").strip()]
            if keys:
                handled = False
                if HOST_OS == "win32":
                    try:
                        import game_input
                        if tracker is not None:
                            handled = bool(tracker.tap_combo(keys))
                        else:
                            handled = bool(game_input.send_scancode_combo(keys))
                    except Exception:
                        handled = False
                if not handled:
                    mapped = [map_js_key_to_pyautogui(k, "") for k in keys]
                    mapped = [m for m in mapped if m]
                    if mapped:
                        pyautogui.hotkey(*mapped)

    elif ev_type == "rmb_drag_start":
        if HOST_OS == "win32":
            if tracker is not None:
                tracker.drag_rmb_start()
            else:
                try:
                    import game_input
                    game_input.send_mouse_button("right", True)
                except Exception:
                    ctypes.windll.user32.mouse_event(0x0008, 0, 0, 0, 0)
        else:
            pyautogui.mouseDown(button="right")

    elif ev_type == "rmb_drag_move":
        dx = float(data.get("dx", 0.0) or 0.0)
        dy = float(data.get("dy", 0.0) or 0.0)
        if HOST_OS == "win32":
            if tracker is not None:
                tracker.drag_rmb_move(dx, dy)
            else:
                try:
                    import game_input
                    game_input.send_mouse_relative(dx, dy)
                except Exception:
                    pass
        else:
            pyautogui.moveRel(int(round(dx)), int(round(dy)))

    elif ev_type == "rmb_drag_end":
        if HOST_OS == "win32":
            if tracker is not None:
                tracker.drag_rmb_end()
            else:
                try:
                    import game_input
                    game_input.send_mouse_button("right", False)
                except Exception:
                    ctypes.windll.user32.mouse_event(0x0010, 0, 0, 0, 0)
        else:
            pyautogui.mouseUp(button="right")

    elif ev_type == "special_key":
        action = str(data.get("action", "")).lower()
        win32_scancode_actions = {
            "win": "win",
            "cmd": "win",
            "escape": "esc",
            "esc": "esc",
            "enter": "enter",
            "backspace": "backspace",
            "del": "delete",
            "delete": "delete",
            "tab": "tab",
            "home": "home",
            "end": "end",
            "pageup": "pageup",
            "pagedown": "pagedown",
            "insert": "insert",
            "arrowup": "up",
            "up": "up",
            "arrowdown": "down",
            "down": "down",
            "arrowleft": "left",
            "left": "left",
            "arrowright": "right",
            "right": "right",
        }
        if HOST_OS == "win32" and action in win32_scancode_actions:
            sc_name = win32_scancode_actions[action]
            sc_ok = False
            try:
                import game_input
                if game_input.send_scancode_key(sc_name, True):
                    time.sleep(0.015)
                    game_input.send_scancode_key(sc_name, False)
                    sc_ok = True
            except Exception:
                sc_ok = False
            if sc_ok:
                return

        win32_scancode_combos = {
            "win_d": ["win", "d"],
            "win_tab": ["win", "tab"],
            "win_r": ["win", "r"],
            "win_e": ["win", "e"],
            "alttab": ["alt", "tab"],
            "alt_shift_tab": ["alt", "shift", "tab"],
            "alt_f4": ["alt", "f4"],
            "ctrl_shift_esc": ["ctrl", "shift", "esc"],
            "ctrl_alt_del": ["ctrl", "shift", "esc"],
            "ctrl_c": ["ctrl", "c"],
            "cmd_c": ["ctrl", "c"],
            "ctrl_v": ["ctrl", "v"],
            "cmd_v": ["ctrl", "v"],
            "ctrl_x": ["ctrl", "x"],
            "cmd_x": ["ctrl", "x"],
            "ctrl_z": ["ctrl", "z"],
            "cmd_z": ["ctrl", "z"],
            "ctrl_a": ["ctrl", "a"],
            "cmd_a": ["ctrl", "a"],
            "ctrl_s": ["ctrl", "s"],
            "cmd_s": ["ctrl", "s"],
        }
        if HOST_OS == "win32" and action in win32_scancode_combos:
            combo_ok = False
            try:
                import game_input
                combo_ok = bool(game_input.send_scancode_combo(win32_scancode_combos[action]))
            except Exception:
                combo_ok = False
            if combo_ok:
                return

        if action in ("win", "cmd"):
            pyautogui.press("command" if HOST_OS == "darwin" else "win")
        elif action == "win_d":
            pyautogui.hotkey("win", "d")
        elif action == "win_tab":
            pyautogui.hotkey("win", "tab")
        elif action == "win_r":
            pyautogui.hotkey("win", "r")
        elif action == "win_e":
            pyautogui.hotkey("win", "e")
        elif action == "alttab":
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "alt", "tab")
        elif action == "alt_shift_tab":
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "alt", "shift", "tab")
        elif action == "alt_f4":
            pyautogui.hotkey("alt", "f4")
        elif action == "ctrl_shift_esc":
            pyautogui.hotkey("ctrl", "shift", "esc")
        elif action == "ctrl_alt_del":
            if HOST_OS == "win32":
                # Windows kernel blocks user-mode Ctrl+Alt+Del (SAS); open Task Manager as safe security alternative
                logger.info("ctrl_alt_del requested on Windows: invoking Task Manager (Ctrl+Shift+Esc).")
                pyautogui.hotkey("ctrl", "shift", "esc")
            else:
                pyautogui.hotkey("ctrl", "alt", "delete")
        elif action in ("escape", "esc"):
            pyautogui.press("esc")
        elif action == "enter":
            pyautogui.press("enter")
        elif action == "backspace":
            pyautogui.press("backspace")
        elif action in ("del", "delete"):
            pyautogui.press("delete")
        elif action == "tab":
            pyautogui.press("tab")
        elif action == "ctrl":
            pyautogui.press("ctrl")
        elif action == "alt":
            pyautogui.press("alt")
        elif action == "home":
            pyautogui.press("home")
        elif action == "end":
            pyautogui.press("end")
        elif action == "pageup":
            pyautogui.press("pageup")
        elif action == "pagedown":
            pyautogui.press("pagedown")
        elif action == "insert":
            pyautogui.press("insert")
        elif action == "printscreen":
            pyautogui.press("printscreen")
        elif action in ("arrowup", "up"):
            pyautogui.press("up")
        elif action in ("arrowdown", "down"):
            pyautogui.press("down")
        elif action in ("arrowleft", "left"):
            pyautogui.press("left")
        elif action in ("arrowright", "right"):
            pyautogui.press("right")
        elif action in [f"f{i}" for i in range(1, 13)]:
            pyautogui.press(action)
        elif action in ("ctrl_c", "cmd_c"):
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "ctrl", "c")
        elif action in ("ctrl_v", "cmd_v"):
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "ctrl", "v")
        elif action in ("ctrl_x", "cmd_x"):
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "ctrl", "x")
        elif action in ("ctrl_z", "cmd_z"):
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "ctrl", "z")
        elif action in ("ctrl_a", "cmd_a"):
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "ctrl", "a")
        elif action in ("ctrl_s", "cmd_s"):
            pyautogui.hotkey("command" if HOST_OS == "darwin" else "ctrl", "s")

    else:
        process_remote_input(data, monitor_w, monitor_h, tracker=tracker)


def attach_interactive_desktop() -> bool:
    """Attach the calling thread to the active Windows interactive desktop."""
    if HOST_OS == "win32":
        try:
            user32 = ctypes.windll.user32
            hdesk = user32.OpenInputDesktop(0, False, 0x01FF)  # GENERIC_ALL
            if hdesk:
                success = user32.SetThreadDesktop(hdesk)
                user32.CloseDesktop(hdesk)
                return bool(success)
        except Exception as e:
            logger.debug(f"attach_interactive_desktop: {e}")
    return False


async def _broadcast_control_json(payload: dict) -> None:
    """Broadcast a JSON event to all authenticated WebSocket clients and open authenticated WebRTC control channels."""
    text = json.dumps(payload)
    for ws in list(authenticated_clients):
        if not ws.closed:
            try:
                await ws.send_str(text)
            except Exception:
                pass
    for ch in list(AUTHENTICATED_CONTROL_CHANNELS):
        if getattr(ch, "readyState", "") == "open":
            try:
                ch.send(text)
            except Exception:
                AUTHENTICATED_CONTROL_CHANNELS.discard(ch)


async def _check_and_broadcast_text_input(triggered_by_click: bool = False) -> None:
    """Inspect focused Windows text field/caret state and push updates to connected clients."""
    global _LAST_TEXT_FOCUS_KEY
    if HOST_OS != "win32":
        return

    loop = asyncio.get_running_loop()
    state = {
        "active": False,
        "reason": "none",
        "control": "",
        "is_password": False,
        "cursor_ibeam": False,
        "focus_token": "",
    }
    try:
        import game_input
        state = await loop.run_in_executor(None, game_input.detect_text_input_state)
    except Exception:
        return

    active = bool(state.get("active", False))
    reason = str(state.get("reason", "none") or "none")
    control = str(state.get("control", "") or "")
    is_password = bool(state.get("is_password", False))
    cursor_ibeam = bool(state.get("cursor_ibeam", False))
    focus_token = str(state.get("focus_token", "") or "")

    SERVER_STATE["text_input_active"] = active
    SERVER_STATE["text_input_control"] = control
    SERVER_STATE["text_input_reason"] = reason
    SERVER_STATE["text_input_is_password"] = is_password
    SERVER_STATE["cursor_ibeam"] = cursor_ibeam

    prev_active = bool(_LAST_TEXT_FOCUS_KEY[0])
    new_key = (active, focus_token, is_password)
    should_broadcast = (
        (active != prev_active)
        or (triggered_by_click and (active or cursor_ibeam))
        or (active and new_key != _LAST_TEXT_FOCUS_KEY)
    )
    _LAST_TEXT_FOCUS_KEY = new_key

    if should_broadcast and (authenticated_clients or AUTHENTICATED_CONTROL_CHANNELS):
        SERVER_STATE["text_input_seq"] = int(SERVER_STATE.get("text_input_seq", 0) or 0) + 1
        seq = SERVER_STATE["text_input_seq"]
        await _broadcast_control_json({
            "type": "text_input_focus",
            "active": active,
            "control": control,
            "reason": reason,
            "is_password": is_password,
            "cursor_ibeam": cursor_ibeam,
            "focus_seq": seq,
            "triggered_by_click": bool(triggered_by_click),
        })


def _schedule_click_text_probe(loop: asyncio.AbstractEventLoop, explicit_tap: bool = False) -> None:
    """Schedule a debounced 75ms post-click probe to detect newly opened/clicked text fields."""
    global _CLICK_TEXT_PROBE_TASK, _LAST_CLICK_TEXT_PROBE_TS
    if HOST_OS != "win32":
        return
    if not explicit_tap and str(SERVER_STATE.get("foreground_category", "desktop") or "desktop").lower() != "desktop":
        return
    now_mono = time.monotonic()
    if (now_mono - _LAST_CLICK_TEXT_PROBE_TS) < 0.45:
        return
    _LAST_CLICK_TEXT_PROBE_TS = now_mono

    async def _probe_after_click() -> None:
        try:
            await asyncio.sleep(0.075)
            await _check_and_broadcast_text_input(triggered_by_click=True)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    try:
        if _CLICK_TEXT_PROBE_TASK is not None and not _CLICK_TEXT_PROBE_TASK.done():
            _CLICK_TEXT_PROBE_TASK.cancel()
        _CLICK_TEXT_PROBE_TASK = loop.create_task(_probe_after_click())
    except Exception:
        pass


async def run_gaming_telemetry_worker() -> None:
    """Periodically poll text-input focus, foreground game detection & codec telemetry and notify connected clients/GUI."""
    loop = asyncio.get_running_loop()
    last_proc = ""
    last_cat = "desktop"
    last_gui_emit = 0.0
    last_blocked_alert = 0.0
    last_fg_tick = 0.0

    while True:
        active_sessions = bool(authenticated_clients or WEBRTC_PEER_CONNECTIONS)
        try:
            if active_sessions:
                await _check_and_broadcast_text_input(triggered_by_click=False)

            now = time.time()
            if (active_sessions or NATIVE_GUI_BRIDGE is not None) and (now - last_fg_tick >= 1.0):
                last_fg_tick = now
                fg = {"process": "", "title": "", "category": "desktop"}
                diag = {"is_admin": is_running_as_admin(), "input_privilege": "ADMIN" if is_running_as_admin() else "STANDARD", "last_input_blocked": False, "blocked_process": ""}
                try:
                    import game_input
                    fg = await loop.run_in_executor(None, game_input.detect_foreground_game)
                    diag = game_input.get_input_diagnostics()
                except Exception:
                    pass

                SERVER_STATE["is_admin"] = bool(diag.get("is_admin", False))
                SERVER_STATE["input_privilege"] = str(diag.get("input_privilege", "STANDARD"))
                SERVER_STATE["input_blocked"] = bool(diag.get("last_input_blocked", False))
                SERVER_STATE["blocked_process"] = str(diag.get("blocked_process", "") or "")
                _sync_audio_server_state()

                sidecar_synced = False
                if SERVER_STATE.get("sidecar_active"):
                    try:
                        import media_sidecar
                        st = media_sidecar.get_global_sidecar().get_stats()
                        if isinstance(st, dict) and st:
                            if st.get("capture_backend"):
                                SERVER_STATE["capture_backend"] = str(st["capture_backend"])
                            if st.get("encoder"):
                                SERVER_STATE["video_codec"] = str(st["encoder"])
                                SERVER_STATE["codec_hardware"] = bool(st.get("hardware", True))
                            if st.get("adapter"):
                                SERVER_STATE["gpu_adapter"] = str(st["adapter"])
                            SERVER_STATE["capture_ms"] = round(float(st.get("capture_ms", SERVER_STATE.get("capture_ms", 0.0)) or 0.0), 2)
                            SERVER_STATE["encode_ms"] = round(float(st.get("encode_ms", SERVER_STATE.get("encode_ms", 0.0)) or 0.0), 2)
                            SERVER_STATE["effective_bitrate_mbps"] = round(float(st.get("effective_bitrate_mbps", SERVER_STATE.get("effective_bitrate_mbps", 0.0)) or 0.0), 2)
                            if st.get("output_resolution"):
                                SERVER_STATE["output_resolution"] = str(st["output_resolution"])
                            if float(st.get("fps", 0.0) or 0.0) > 0:
                                SERVER_STATE["current_fps"] = int(round(float(st["fps"])))
                            sidecar_synced = True
                    except Exception:
                        pass
                if not sidecar_synced:
                    engine = str(SERVER_STATE.get("media_engine", "") or "")
                    if engine == "ws_jpeg":
                        SERVER_STATE["video_codec"] = "WS JPEG"
                        SERVER_STATE["codec_hardware"] = False
                    elif WEBRTC_PEER_CONNECTIONS and engine == "python_webrtc" and SERVER_STATE.get("video_codec") == "VP8":
                        SERVER_STATE["codec_hardware"] = False
                    else:
                        try:
                            import webrtc_gaming
                            cinfo = webrtc_gaming.get_active_codec_info()
                            if isinstance(cinfo, dict):
                                SERVER_STATE["video_codec"] = str(cinfo.get("codec", SERVER_STATE.get("video_codec", "VP8")))
                                SERVER_STATE["codec_hardware"] = bool(cinfo.get("hardware", False))
                        except Exception:
                            pass

                proc = str(fg.get("process", "") or "")
                title = str(fg.get("title", "") or "")
                cat = str(fg.get("category", "desktop") or "desktop")
                SERVER_STATE["foreground_game"] = proc
                SERVER_STATE["foreground_category"] = cat

                fg_changed = (proc != last_proc or cat != last_cat)
                last_proc, last_cat = proc, cat

                if active_sessions:
                    if fg_changed:
                        await _broadcast_control_json({
                            "type": "game_hint",
                            "category": cat,
                            "process": proc,
                            "title": title,
                        })
                    await _broadcast_control_json({
                        "type": "telemetry",
                        "fps": int(SERVER_STATE.get("current_fps", 30) or 30),
                        "rtt_ms": int(SERVER_STATE.get("current_rtt_ms", 0) or 0),
                        "capture_backend": SERVER_STATE.get("capture_backend", "MSS"),
                        "video_codec": SERVER_STATE.get("video_codec", "VP8"),
                        "codec_hardware": bool(SERVER_STATE.get("codec_hardware", False)),
                        "foreground_game": proc,
                        "foreground_category": cat,
                        "quality_preset": SERVER_STATE.get("quality_preset", "balanced"),
                        "is_admin": bool(SERVER_STATE.get("is_admin", False)),
                        "input_privilege": str(SERVER_STATE.get("input_privilege", "STANDARD")),
                        "input_blocked": bool(SERVER_STATE.get("input_blocked", False)),
                        "text_input_active": bool(SERVER_STATE.get("text_input_active", False)),
                        "cursor_ibeam": bool(SERVER_STATE.get("cursor_ibeam", False)),
                        **build_stream_config_payload(),
                    })
                    if SERVER_STATE.get("input_blocked") and not SERVER_STATE.get("is_admin"):
                        now_blk = time.time()
                        if now_blk - last_blocked_alert >= 8.0:
                            last_blocked_alert = now_blk
                            await _broadcast_control_json({
                                "type": "input_blocked",
                                "reason": "elevated_window",
                                "process": SERVER_STATE.get("blocked_process") or proc,
                                "is_admin": False,
                            })

                if NATIVE_GUI_BRIDGE is not None and (fg_changed or now - last_gui_emit >= 1.5):
                    last_gui_emit = now
                    emit_gui_status_update()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"Gaming telemetry worker note: {e}")

        await asyncio.sleep(0.5 if active_sessions else 1.0)


async def run_clipboard_monitor_worker() -> None:
    """Monitor host OS clipboard changes and push new text to authenticated remote viewers."""
    global _LAST_HOST_CLIPBOARD_TEXT, _LAST_HOST_CLIPBOARD_SEQ
    loop = asyncio.get_running_loop()
    with _CLIPBOARD_LOCK:
        _LAST_HOST_CLIPBOARD_SEQ = _get_windows_clipboard_seq()

    while True:
        has_clients = bool(authenticated_clients or AUTHENTICATED_CONTROL_CHANNELS)
        try:
            if has_clients:
                seq = _get_windows_clipboard_seq()
                with _CLIPBOARD_LOCK:
                    prev_seq = _LAST_HOST_CLIPBOARD_SEQ
                    prev_text = _LAST_HOST_CLIPBOARD_TEXT

                if HOST_OS != "win32" or seq != prev_seq:
                    text = await loop.run_in_executor(None, _get_host_clipboard_text)
                    should_broadcast = False
                    with _CLIPBOARD_LOCK:
                        # Avoid echoing text written concurrently via _set_host_clipboard_text
                        if HOST_OS == "win32" and _LAST_HOST_CLIPBOARD_SEQ != prev_seq:
                            pass
                        else:
                            _LAST_HOST_CLIPBOARD_SEQ = seq
                            if text and text != _LAST_HOST_CLIPBOARD_TEXT and text != prev_text:
                                _LAST_HOST_CLIPBOARD_TEXT = text
                                should_broadcast = True
                    if should_broadcast:
                        await _broadcast_control_json({
                            "type": "clipboard_update",
                            "text": text,
                            "seq": seq,
                            "requested": False,
                        })
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"Clipboard monitor worker note: {e}")

        await asyncio.sleep(0.35 if has_clients else 1.5)


async def screen_streaming_worker() -> None:
    """Capture screen via GameScreenCapture up to 240 FPS with Adaptive Work idle skipping."""
    global LATEST_RAW_FRAME, _ROLLING_FRAME_INTERVAL_MS
    logger.info("Screen capture worker initialized.")
    loop = asyncio.get_running_loop()

    cap_holder: List[Any] = [None]
    sct_holder: List[Any] = [None]
    last_cfg_sig: List[Tuple[int, str, str]] = [(60, "native", "gaming")]
    frame_times: deque = deque(maxlen=240)
    last_frame_t = [time.perf_counter()]
    ws_jpeg_q = [32]
    last_jpg_cache: List[Any] = [None, 0, (0, 0), None]
    timer_ok = False
    try:
        import game_capture
        timer_ok = game_capture.acquire_high_res_timer(1)
    except Exception:
        pass

    def _init_capture() -> Tuple[str, int, int]:
        attach_interactive_desktop()
        try:
            import game_capture
            init_fps = max(1, min(240, int(SERVER_STATE.get("target_fps", 60) or 60)))
            init_res = str(SERVER_STATE.get("stream_resolution", "native") or "native")
            init_mode = str(SERVER_STATE.get("stream_mode", "gaming") or "gaming")
            cap = game_capture.GameScreenCapture(
                target_fps=init_fps,
                monitor_idx=0,
                resolution=init_res,
                mode=init_mode,
            )
            cap_holder[0] = cap
            w, h = cap.monitor_size
            return str(cap.backend_name), int(w), int(h)
        except Exception as e:
            logger.debug(f"GameScreenCapture fallback to mss ({e})")
            sct = mss.mss()
            sct_holder[0] = sct
            mon = sct.monitors[1]
            return "MSS", int(mon["width"]), int(mon["height"])

    def _grab_one(target_fps: int, res_name: str, mode_name: str) -> Tuple[Optional[np.ndarray], Dict[str, Any]]:
        cap = cap_holder[0]
        if cap is not None:
            sig = (target_fps, res_name, mode_name)
            if sig != last_cfg_sig[0]:
                try:
                    cap.set_stream_params(target_fps=target_fps, resolution=res_name, mode=mode_name)
                except Exception:
                    pass
                last_cfg_sig[0] = sig
            frame, meta = cap.grab_frame_with_meta()
            if frame is not None and not frame[::64, ::64].any() and HOST_OS == "win32":
                attach_interactive_desktop()
                frame, meta = cap.grab_frame_with_meta()
            return frame, meta

        t0 = time.perf_counter()
        sct = sct_holder[0]
        if sct is None:
            sct = mss.mss()
            sct_holder[0] = sct
        mon = sct.monitors[1]
        raw_shot = sct.grab(mon)
        frame_bgra = np.array(raw_shot)
        if not frame_bgra[::64, ::64].any() and HOST_OS == "win32":
            attach_interactive_desktop()
            raw_shot = sct.grab(mon)
            frame_bgra = np.array(raw_shot)
        bgr = cv2.cvtColor(frame_bgra, cv2.COLOR_BGRA2BGR)
        fh, fw = bgr.shape[:2]
        return bgr, {"changed": True, "capture_ms": (time.perf_counter() - t0) * 1000.0, "backend": "MSS", "width": fw, "height": fh}

    def _close_capture() -> None:
        if cap_holder[0] is not None:
            try:
                cap_holder[0].close()
            except Exception:
                pass
            cap_holder[0] = None
        if sct_holder[0] is not None:
            try:
                sct_holder[0].close()
            except Exception:
                pass
            sct_holder[0] = None

    def _probe_monitor_size() -> Tuple[str, int, int]:
        try:
            with mss.mss() as sct:
                mon = sct.monitors[1]
                return "MSS", int(mon["width"]), int(mon["height"])
        except Exception:
            return "MSS", 1920, 1080

    backend_name, mon_w, mon_h = await loop.run_in_executor(_CAPTURE_EXECUTOR, _probe_monitor_size)
    SERVER_STATE["capture_backend"] = backend_name
    SERVER_STATE["output_resolution"] = f"{mon_w}x{mon_h}"
    def _ws_client_ready(ws: web.WebSocketResponse, now_t: float) -> bool:
        if ws.closed:
            return False
        if ws in WS_CLIENT_ACK_SEQ:
            in_flight = WS_CLIENT_SENT_SEQ.get(ws, 0) - WS_CLIENT_ACK_SEQ.get(ws, 0)
            if in_flight >= 5 and (now_t - WS_CLIENT_ACK_TS.get(ws, 0.0)) < 0.12:
                return False
        try:
            ws_tr = (
                getattr(getattr(ws, "_req", None), "transport", None)
                or getattr(getattr(ws, "_writer", None), "transport", None)
            )
            if ws_tr is not None:
                get_buf = getattr(ws_tr, "get_write_buffer_size", None)
                if callable(get_buf) and int(get_buf() or 0) > (96 * 1024):
                    return False
        except Exception:
            pass
        return True

    emit_gui_status_update()
    last_change_mono = time.monotonic()
    next_frame_t = time.perf_counter()

    try:
        while True:
            t_start = time.perf_counter()
            if next_frame_t < (t_start - 0.1):
                next_frame_t = t_start

            jpeg_clients = [w for w in list(authenticated_clients) if not w.closed and w not in WEBCODECS_WS_CLIENTS]
            sidecar_running = bool(SERVER_STATE.get("sidecar_active", False))
            need_py_capture = (
                bool(jpeg_clients)
                or bool(LOCAL_GUI_PREVIEW_ACTIVE)
                or (bool(PYTHON_WEBRTC_PEERS & WEBRTC_PEER_CONNECTIONS) and not sidecar_running and not WEBCODECS_WEBRTC_PEERS)
            )
            if not need_py_capture:
                if cap_holder[0] is not None or sct_holder[0] is not None:
                    await loop.run_in_executor(_CAPTURE_EXECUTOR, _close_capture)
                await asyncio.sleep(0.08)
                continue

            if jpeg_clients and (not LOCAL_GUI_PREVIEW_ACTIVE) and (not WEBRTC_PEER_CONNECTIONS):
                now_chk = time.perf_counter()
                if not any(_ws_client_ready(w, now_chk) for w in jpeg_clients):
                    await asyncio.sleep(0.002)
                    next_frame_t = time.perf_counter()
                    continue

            if cap_holder[0] is None and sct_holder[0] is None:
                backend_name, mon_w, mon_h = await loop.run_in_executor(_CAPTURE_EXECUTOR, _init_capture)

            preset_cfg = get_active_preset_config()
            target_fps = max(1, min(240, int(SERVER_STATE.get("target_fps", preset_cfg.get("fps", 60)) or 60)))
            res_name = str(SERVER_STATE.get("stream_resolution", "native") or "native")
            mode_name = str(SERVER_STATE.get("stream_mode", "gaming") or "gaming")
            curr_q = int(SERVER_STATE.get("quality", preset_cfg["quality"]) or 65)
            encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), curr_q]

            if target_fps >= 60:
                if res_name in ("270p", "324p"):
                    jpeg_q = max(22, min(min(curr_q, 36), ws_jpeg_q[0]))
                else:
                    jpeg_q = max(22, min(min(curr_q, 55), ws_jpeg_q[0]))
            else:
                jpeg_q = curr_q

            def _grab_and_encode_ws() -> Tuple[Optional[np.ndarray], Dict[str, Any], Optional[bytes]]:
                f_bgr, c_meta = _grab_one(target_fps, res_name, mode_name)
                if f_bgr is None:
                    return None, c_meta, None
                fh, fw = f_bgr.shape[:2]
                ew, eh = _compute_effective_dimensions(fw, fh, for_webrtc=False)
                if (
                    last_jpg_cache[0] is f_bgr
                    and last_jpg_cache[1] == int(jpeg_q)
                    and last_jpg_cache[2] == (ew, eh)
                    and last_jpg_cache[3] is not None
                ):
                    return f_bgr, c_meta, last_jpg_cache[3]
                ws_frame = (
                    cv2.resize(f_bgr, (ew, eh), interpolation=cv2.INTER_LINEAR)
                    if (ew != fw or eh != fh)
                    else f_bgr
                )
                ok_jpg, enc_jpg = cv2.imencode(".jpg", ws_frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_q)])
                if not ok_jpg:
                    return f_bgr, c_meta, None
                jb = enc_jpg.tobytes()
                last_jpg_cache[0] = f_bgr
                last_jpg_cache[1] = int(jpeg_q)
                last_jpg_cache[2] = (ew, eh)
                last_jpg_cache[3] = jb
                return f_bgr, c_meta, jb

            if jpeg_clients and mode_name != "work":
                frame_bgr, cap_meta, jpg_bytes = await loop.run_in_executor(_CAPTURE_EXECUTOR, _grab_and_encode_ws)
            else:
                jpg_bytes = None
                frame_bgr, cap_meta = await loop.run_in_executor(_CAPTURE_EXECUTOR, _grab_one, target_fps, res_name, mode_name)

            if frame_bgr is None:
                await asyncio.sleep(0.005)
                continue

            sidecar_now = bool(SERVER_STATE.get("sidecar_active", False))
            if not sidecar_now:
                if cap_holder[0] is not None:
                    live_backend = str(getattr(cap_holder[0], "backend_name", backend_name) or backend_name)
                    if live_backend != SERVER_STATE.get("capture_backend"):
                        SERVER_STATE["capture_backend"] = live_backend
                cap_ms = float(cap_meta.get("capture_ms", 0.0) or 0.0)
                SERVER_STATE["capture_ms"] = round(cap_ms, 2)
                try:
                    import webrtc_gaming
                    etel = webrtc_gaming.get_encoder_telemetry()
                    SERVER_STATE["encode_ms"] = float(etel.get("encode_ms", 0.0) or 0.0)
                    SERVER_STATE["effective_bitrate_mbps"] = float(etel.get("effective_bitrate_mbps", 0.0) or 0.0)
                except Exception:
                    pass

            changed = bool(cap_meta.get("changed", True))
            now_mono = time.monotonic()
            if changed:
                last_change_mono = now_mono

            is_idle = (
                mode_name == "work"
                and not changed
                and (now_mono - max(last_change_mono, _LAST_INPUT_ACTIVITY_TS)) > 0.35
            )
            SERVER_STATE["adaptive_idle"] = is_idle

            now_perf = time.perf_counter()
            dt_ms = (now_perf - last_frame_t[0]) * 1000.0
            last_frame_t[0] = now_perf
            _ROLLING_FRAME_INTERVAL_MS = (0.85 * _ROLLING_FRAME_INTERVAL_MS) + (0.15 * dt_ms)
            frame_times.append(now_perf)
            cutoff = now_perf - 1.0
            while frame_times and frame_times[0] < cutoff:
                frame_times.popleft()
            if not sidecar_now:
                SERVER_STATE["current_fps"] = len(frame_times)

            h, w = frame_bgr.shape[:2]
            if not sidecar_now:
                SERVER_STATE["output_resolution"] = f"{w}x{h}"

            with LATEST_FRAME_LOCK:
                LATEST_RAW_FRAME = frame_bgr

            jpeg_clients = [w for w in list(authenticated_clients) if not w.closed and w not in WEBCODECS_WS_CLIENTS]
            if not jpeg_clients or is_idle:
                pace = 0.25 if is_idle else (1.0 / float(max(1, target_fps)))
                next_frame_t += pace
                t_now = time.perf_counter()
                if next_frame_t < (t_now - pace):
                    next_frame_t = t_now
                t_sleep = next_frame_t - t_now
                if t_sleep > 0.0015:
                    await asyncio.sleep(t_sleep - 0.0005)
                else:
                    await asyncio.sleep(0)
                continue

            if jpg_bytes is None:
                out_w, out_h = _compute_effective_dimensions(w, h, for_webrtc=False)

                def _encode_ws_jpeg() -> Optional[bytes]:
                    ws_frame = (
                        cv2.resize(frame_bgr, (out_w, out_h), interpolation=cv2.INTER_LINEAR)
                        if (out_w != w or out_h != h)
                        else frame_bgr
                    )
                    ok_jpg, enc_jpg = cv2.imencode(".jpg", ws_frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_q)])
                    if not ok_jpg:
                        return None
                    return enc_jpg.tobytes()

                jpg_bytes = await loop.run_in_executor(_CAPTURE_EXECUTOR, _encode_ws_jpeg)
            if not jpg_bytes:
                await asyncio.sleep(0.01)
                continue
            if target_fps >= 60:
                is_small_res = res_name in ("270p", "324p") or w <= 576
                max_kb = (9 * 1024) if is_small_res else (22 * 1024)
                min_kb = (6 * 1024) if is_small_res else (14 * 1024)
                min_q = 22 if is_small_res else 22
                max_q = min(curr_q, 36) if is_small_res else min(curr_q, 55)
                if len(jpg_bytes) > max_kb:
                    ws_jpeg_q[0] = max(min_q, jpeg_q - 2)
                elif len(jpg_bytes) < min_kb:
                    ws_jpeg_q[0] = min(max_q, jpeg_q + 1)

            ts_ms = int(time.time() * 1000) & 0xFFFFFFFF
            ts_bytes = ts_ms.to_bytes(4, byteorder="little")
            now_ack_t = time.perf_counter()

            stale_clients = []
            sent_any = False
            for ws in jpeg_clients:
                if ws.closed:
                    stale_clients.append(ws)
                    continue
                if not _ws_client_ready(ws, now_ack_t):
                    continue
                seq = WS_CLIENT_SENT_SEQ.get(ws, 0) + 1
                WS_CLIENT_SENT_SEQ[ws] = seq
                payload = ts_bytes + (seq & 0xFFFFFFFF).to_bytes(4, byteorder="little") + jpg_bytes
                try:
                    await asyncio.wait_for(ws.send_bytes(payload), timeout=1.5)
                    sent_any = True
                except Exception as e:
                    logger.debug(f"Broadcast error: {e}")
                    stale_clients.append(ws)

            for ws in stale_clients:
                authenticated_clients.discard(ws)
                connected_clients.discard(ws)

            if not sent_any:
                await asyncio.sleep(0.002)
                next_frame_t = time.perf_counter()
                continue

            pace_fps = (target_fps + 1) if target_fps >= 60 else target_fps
            interval = 1.0 / float(max(1, pace_fps))
            next_frame_t += interval
            t_sleep = next_frame_t - time.perf_counter()
            if t_sleep > 0.001:
                await asyncio.sleep(t_sleep)
            else:
                if t_sleep < -0.05:
                    next_frame_t = time.perf_counter()
                await asyncio.sleep(0)
    finally:
        if timer_ok:
            try:
                import game_capture
                game_capture.release_high_res_timer(1)
            except Exception:
                pass
        await loop.run_in_executor(_CAPTURE_EXECUTOR, _close_capture)


def launch_app_window(port: int) -> None:
    """Launch Deskline in an authentic standalone desktop application window."""
    url = f"http://127.0.0.1:{port}"
    import urllib.request
    _local_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(40):
        try:
            with _local_opener.open(f"{url}/api/info", timeout=0.4) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.12)

    app_data = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "Deskline", "profile")
    try:
        os.makedirs(app_data, exist_ok=True)
    except Exception:
        pass

    # Edge (Installed on 100% of Windows 10/11)
    edge_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in edge_paths:
        if os.path.exists(p):
            try:
                import subprocess
                subprocess.Popen([
                    p,
                    f"--app={url}",
                    f"--user-data-dir={app_data}",
                    "--window-size=1060,760",
                    "--no-first-run",
                    "--no-default-browser-check",
                ])
                return
            except Exception:
                pass

    # Chrome fallback
    chrome_paths = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for p in chrome_paths:
        if os.path.exists(p):
            try:
                import subprocess
                subprocess.Popen([
                    p,
                    f"--app={url}",
                    f"--user-data-dir={app_data}",
                    "--window-size=1060,760",
                    "--no-first-run",
                    "--no-default-browser-check",
                ])
                return
            except Exception:
                pass

    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass


async def main_async(host: str = "0.0.0.0", port: int = 8088, pin: str = "", wan: bool = True, approval: bool = True, no_gui: bool = False) -> None:
    """Initialize Deskline server with 12-digit numeric ID & cross-platform support."""
    SERVER_READY_EVENT.clear()
    SERVER_STATE["numeric_id"] = get_or_create_numeric_id()
    SERVER_STATE["host"] = host
    SERVER_STATE["pin"] = pin
    lan_ips = get_all_lan_ips()
    SERVER_STATE["lan_ips"] = lan_ips
    SERVER_STATE["lan_ip"] = lan_ips[0] if lan_ips else ""
    SERVER_STATE["require_approval"] = bool(approval)
    SERVER_STATE["wan_state"] = "connecting" if wan else "disabled"

    await asyncio.get_running_loop().run_in_executor(None, _recover_display_crash_safe)

    app = create_app()

    runner = web.AppRunner(app)
    await runner.setup()

    active_port = port
    active_host = host
    site = None
    max_retries = 20

    for attempt in range(max_retries):
        try:
            site = web.TCPSite(runner, active_host, active_port)
            await site.start()
            break
        except (PermissionError, OSError) as e:
            logger.warning(f"Could not bind to {active_host}:{active_port} ({e}). Trying next port...")
            active_port += 1

    if site is None and active_host != "127.0.0.1":
        try:
            active_host = "127.0.0.1"
            active_port = port
            site = web.TCPSite(runner, active_host, active_port)
            await site.start()
        except (PermissionError, OSError) as e:
            logger.warning(f"Loopback fallback bind failed on {active_host}:{active_port}: {e}")
            site = None

    if site is None or not site._server:
        logger.error("Failed to bind to an available port.")
        SERVER_READY_EVENT.set()
        await runner.cleanup()
        sys.exit(1)

    SERVER_STATE["port"] = active_port
    build_invite_urls()

    loop = asyncio.get_running_loop()
    try:
        SERVER_STATE["firewall_allowed"] = await loop.run_in_executor(
            None, ensure_admin_firewall_rules_silent, active_port
        )
    except Exception:
        SERVER_STATE["firewall_allowed"] = (HOST_OS != "win32")

    if SERVER_STATE["lan_ip"]:
        PEER_REGISTRY[SERVER_STATE["numeric_id"]] = {
            "ip": SERVER_STATE["lan_ip"],
            "port": active_port,
            "last_seen": time.time(),
        }

    # Signal main() that port, lan_ip, lan_ips, and firewall state are ready
    ensure_webrtc_gaming_patched(60)

    def _prewarm_sidecar_safe() -> None:
        try:
            import media_sidecar
            mgr = media_sidecar.get_global_sidecar()
            prewarm_fn = getattr(mgr, "prewarm", None)
            if callable(prewarm_fn) and mgr.is_available():
                prewarm_fn()
        except Exception:
            pass

    loop.run_in_executor(None, _prewarm_sidecar_safe)
    SERVER_READY_EVENT.set()
    emit_gui_status_update()

    streamer_task = asyncio.create_task(screen_streaming_worker())
    telemetry_task = asyncio.create_task(run_gaming_telemetry_worker())
    clipboard_task = asyncio.create_task(run_clipboard_monitor_worker())
    udp_task = asyncio.create_task(run_udp_discovery_broadcaster())
    rendezvous_task = asyncio.create_task(run_global_rendezvous_heartbeat())
    webrtc_task = asyncio.create_task(run_webrtc_global_signaling())

    listener_thread = threading.Thread(target=run_udp_discovery_listener, daemon=True)
    listener_thread.start()

    if wan:
        logger.info("Initializing always-on Cloudflare WAN Tunnel on startup...")
        threading.Thread(target=tunnel_manager.start, args=(active_port, True), daemon=True).start()

    # Launch desktop application window in Edge/Chrome App Mode
    if not no_gui:
        threading.Thread(target=launch_app_window, args=(active_port,), daemon=True).start()

    fmt_id = format_id(SERVER_STATE["numeric_id"])
    lan_ip = SERVER_STATE["lan_ip"]
    os_name = "macOS" if HOST_OS == "darwin" else ("Windows" if HOST_OS == "win32" else "Linux")
    print("\n" + "=" * 68)
    print(f"  DESKLINE: Enterprise Remote Desktop & Mobile Control ({os_name} / Desktop / Mobile)")
    print("=" * 68)
    print(f"  [>] YOUR DESKLINE ID     : {fmt_id}")
    if lan_ip:
        print(f"  * Web Client URL       : http://{lan_ip}:{active_port} (Local: http://localhost:{active_port})")
    else:
        print(f"  * Web Client URL       : Local http://localhost:{active_port} (No LAN IP; awaiting WAN tunnel)")
    print(f"  * Host Operating System: {os_name} ({HOST_OS})")
    if pin:
        print(f"  * Security PIN         : {pin}")
    elif approval:
        print("  * Access Mode          : Prompt for Approval (Accept / Reject)")
    else:
        print("  * Security PIN         : None (Open Access)")
    print("=" * 68)
    print("  SUPPORTED PLATFORMS:")
    print("    * Mobile (Android/iOS) : Touch Tap=Click, Hold=Right-Click, 2-Finger=Scroll")
    print("    * macOS / MacBooks    : Command / Option key mapping + Retina rendering")
    print("    * Windows & Linux     : Direct User32 / X11 injection + Fullscreen support")
    print("=" * 68)
    print("  Press Ctrl+C to stop the server safely.\n")

    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    finally:
        _restore_display_on_disconnect_safe()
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
        tunnel_manager.stop()
        webrtc_task.cancel()
        rendezvous_task.cancel()
        telemetry_task.cancel()
        clipboard_task.cancel()
        streamer_task.cancel()
        udp_task.cancel()
        for pc in list(WEBRTC_PEER_CONNECTIONS):
            try:
                asyncio.create_task(pc.close())
            except Exception:
                pass
        WEBRTC_PEER_CONNECTIONS.clear()
        WEBCODECS_WEBRTC_PEERS.clear()
        PYTHON_WEBRTC_PEERS.clear()
        await runner.cleanup()


def parse_args():
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description="Deskline: Enterprise Ultra-Low-Latency Remote Desktop Engine")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="Host interface (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8088, help="Port to listen on (default: 8088)")
    parser.add_argument("--pin", type=str, default="", help="Optional session PIN")
    parser.add_argument("--wan", action="store_true", default=True, help="Automatically start Cloudflare WAN tunnel (default: True)")
    parser.add_argument("--no-wan", dest="wan", action="store_false", help="Disable Cloudflare WAN tunnel")
    parser.add_argument("--approval", dest="approval", action="store_true", default=True, help="Require host approval for incoming connections (default: True)")
    parser.add_argument("--no-approval", dest="approval", action="store_false", help="Disable host approval requirement")
    parser.add_argument("--no-gui", action="store_true", help="Do not open desktop app window")
    parser.add_argument("--no-elevate", action="store_true", help="Skip automatic UAC elevation prompt on startup")
    parser.add_argument("--elevated-relaunch", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def run_backend_server_thread(host: str, port: int, pin: str, wan: bool, approval: bool, loop: asyncio.AbstractEventLoop) -> None:
    """Run aiohttp backend server inside a dedicated background thread."""
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(main_async(
            host=host,
            port=port,
            pin=pin,
            wan=wan,
            approval=approval,
            no_gui=True,
        ))
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    except Exception as e:
        logger.error(f"Error in backend server thread: {e}", exc_info=True)
    finally:
        SERVER_READY_EVENT.set()


def main():
    """Main Deskline entry point supporting Native PyQt5 GUI and Headless Mode."""
    args = parse_args()

    # Headless / Server / Test Mode
    if args.no_gui:
        try:
            asyncio.run(main_async(
                host=args.host,
                port=args.port,
                pin=args.pin,
                wan=args.wan,
                approval=args.approval,
                no_gui=True,
            ))
        except KeyboardInterrupt:
            print("\n[Deskline] Server shutdown cleanly.")
        return

    # Attempt seamless Administrator elevation once in interactive Windows GUI mode
    # so mobile touch/scancodes work inside Task Manager, elevated apps, and anti-cheat/DX games.
    if HOST_OS == "win32" and not is_running_as_admin() and not args.no_elevate and not args.elevated_relaunch:
        elev = request_admin_elevation()
        if elev.get("relaunching"):
            os._exit(0)
        logger.info("Running in Standard user privilege mode (UAC declined or skipped).")

    SERVER_STATE["is_admin"] = is_running_as_admin()
    SERVER_STATE["input_privilege"] = "ADMIN" if SERVER_STATE["is_admin"] else "STANDARD"

    # Check if native PyQt5 GUI is available
    pyqt_available = False
    try:
        from PyQt5 import QtWidgets
        import native_gui
        pyqt_available = True
    except ImportError as e:
        logger.warning(f"Native PyQt5 GUI not available ({e}). Falling back to browser app mode.")

    if not pyqt_available:
        try:
            asyncio.run(main_async(
                host=args.host,
                port=args.port,
                pin=args.pin,
                wan=args.wan,
                approval=args.approval,
                no_gui=False,
            ))
        except KeyboardInterrupt:
            print("\n[Deskline] Server shutdown cleanly.")
        return

    # Native PyQt5 AnyDesk GUI Mode (Main Thread)
    SERVER_READY_EVENT.clear()
    server_loop = asyncio.new_event_loop()
    server_thread = threading.Thread(
        target=run_backend_server_thread,
        args=(args.host, args.port, args.pin, args.wan, args.approval, server_loop),
        name="Deskline-ServerThread",
        daemon=True,
    )
    server_thread.start()

    # Wait up to 6s for site.start() and port/lan_ip assignment in main_async()
    SERVER_READY_EVENT.wait(timeout=6.0)

    global NATIVE_GUI_BRIDGE, LOCAL_GUI_PREVIEW_ACTIVE
    NATIVE_GUI_BRIDGE = native_gui.BRIDGE

    # Resolve primary monitor size for safe local input forwarding
    try:
        with mss.mss() as _sct:
            _mon = _sct.monitors[1]
            _mon_w, _mon_h = int(_mon["width"]), int(_mon["height"])
    except Exception:
        _mon_w, _mon_h = 1920, 1080

    def on_toggle_tunnel():
        if tunnel_manager.is_running:
            tunnel_manager.stop()
            native_gui.BRIDGE.sig_toast.emit("Cloudflare WAN Tunnel stopped.", "info")
        else:
            def _start_and_notify():
                url = tunnel_manager.start(SERVER_STATE.get("port", 8088), keep_always_on=True)
                if url:
                    native_gui.BRIDGE.sig_toast.emit("Global WAN Tunnel online!", "success")
                else:
                    native_gui.BRIDGE.sig_toast.emit("Connecting to Global WAN Tunnel in background...", "info")
            threading.Thread(target=_start_and_notify, daemon=True).start()

    def on_reconnect_tunnel():
        def _reconnect_and_notify():
            native_gui.BRIDGE.sig_toast.emit("Reconnecting Global WAN Tunnel...", "info")
            url = tunnel_manager.reconnect(SERVER_STATE.get("port", 8088))
            if url:
                native_gui.BRIDGE.sig_toast.emit("Global WAN Tunnel online!", "success")
            else:
                native_gui.BRIDGE.sig_toast.emit("Tunnel retrying in background...", "info")
        threading.Thread(target=_reconnect_and_notify, daemon=True).start()

    def on_toggle_approval_mode(req: bool):
        SERVER_STATE["require_approval"] = bool(req)
        emit_gui_status_update()

    def on_settings_updated(pin: str, approval: bool):
        SERVER_STATE["pin"] = str(pin or "").strip()
        SERVER_STATE["require_approval"] = bool(approval)
        emit_gui_status_update()
        logger.info(
            f"GUI settings updated: pin_required={bool(SERVER_STATE['pin'])}, "
            f"require_approval={SERVER_STATE['require_approval']}"
        )

    def on_request_firewall():
        def _fw():
            port = int(SERVER_STATE.get("port", 8088) or 8088)
            res = request_windows_firewall_allow(port)
            if res.get("already_allowed"):
                native_gui.BRIDGE.sig_toast.emit(f"Windows Firewall already allows port {port}.", "success")
            elif res.get("requested"):
                native_gui.BRIDGE.sig_toast.emit("Requested Windows Firewall permission (accept UAC prompt).", "info")
            else:
                native_gui.BRIDGE.sig_toast.emit(res.get("error", "Could not configure Windows Firewall."), "error")
        threading.Thread(target=_fw, daemon=True).start()

    def on_invite_regenerate():
        regenerate_invite_token()
        try:
            native_gui.BRIDGE.sig_toast.emit("Private Share Link regenerated.", "success")
        except Exception:
            pass

    def on_invite_revoke():
        revoke_invite_token()
        try:
            native_gui.BRIDGE.sig_toast.emit("Private Share Link revoked.", "info")
        except Exception:
            pass

    def on_invite_config_updated(cfg: dict):
        apply_invite_config(cfg if isinstance(cfg, dict) else {})
        try:
            native_gui.BRIDGE.sig_toast.emit("Invite link settings updated.", "info")
        except Exception:
            pass

    def on_request_admin_elevation():
        res = request_admin_elevation()
        if res.get("already_admin"):
            native_gui.BRIDGE.sig_toast.emit("Already running with Administrator privileges.", "success")
        elif res.get("relaunching"):
            native_gui.BRIDGE.sig_toast.emit("Relaunching Deskline with Administrator privileges...", "info")
            try:
                on_app_closing()
            except Exception:
                pass
            time.sleep(0.2)
            os._exit(0)
        else:
            native_gui.BRIDGE.sig_toast.emit(
                res.get("error", "UAC elevation cancelled; continuing in Standard mode."),
                "info",
            )

    def on_display_mode_requested(payload: dict):
        data = dict(payload or {}) if isinstance(payload, dict) else {}

        def _apply_disp():
            try:
                preset = str(data.get("preset", "") or "").strip()
                if not preset:
                    return
                w = int(data.get("width", 0) or 0)
                h = int(data.get("height", 0) or 0)
                hz = int(data.get("refresh_hz", 0) or 0)
                dev = str(data.get("device_name", "") or "")
                if preset.lower() == "match_client" and (w <= 0 or h <= 0):
                    w = int(SERVER_STATE.get("client_width", 0) or 0)
                    h = int(SERVER_STATE.get("client_height", 0) or 0)
                res = _apply_display_preset_and_sync(
                    preset,
                    width=w,
                    height=h,
                    refresh_hz=hz,
                    device_name=dev,
                )
                emit_gui_status_update()
                try:
                    if server_loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            _broadcast_control_json({"type": "stream_config", **build_stream_config_payload()}),
                            server_loop,
                        )
                except Exception:
                    pass
                if isinstance(res, dict) and not res.get("ok", True) and hasattr(native_gui.BRIDGE, "sig_toast"):
                    native_gui.BRIDGE.sig_toast.emit(str(res.get("error", "Display mode change failed")), "error")
            except Exception as e:
                logger.warning(f"Display mode switch error: {e}")
                try:
                    if hasattr(native_gui.BRIDGE, "sig_toast"):
                        native_gui.BRIDGE.sig_toast.emit(f"Display mode error: {e}", "error")
                except Exception:
                    pass

        threading.Thread(target=_apply_disp, daemon=True).start()

    if hasattr(native_gui.BRIDGE, "sig_toggle_tunnel"):
        native_gui.BRIDGE.sig_toggle_tunnel.connect(on_toggle_tunnel)
    if hasattr(native_gui.BRIDGE, "sig_reconnect_tunnel"):
        native_gui.BRIDGE.sig_reconnect_tunnel.connect(on_reconnect_tunnel)
    if hasattr(native_gui.BRIDGE, "sig_toggle_approval_mode"):
        native_gui.BRIDGE.sig_toggle_approval_mode.connect(on_toggle_approval_mode)
    if hasattr(native_gui.BRIDGE, "sig_settings_updated"):
        native_gui.BRIDGE.sig_settings_updated.connect(on_settings_updated)
    if hasattr(native_gui.BRIDGE, "sig_request_firewall"):
        native_gui.BRIDGE.sig_request_firewall.connect(on_request_firewall)
    if hasattr(native_gui.BRIDGE, "sig_invite_regenerate"):
        native_gui.BRIDGE.sig_invite_regenerate.connect(on_invite_regenerate)
    if hasattr(native_gui.BRIDGE, "sig_invite_revoke"):
        native_gui.BRIDGE.sig_invite_revoke.connect(on_invite_revoke)
    if hasattr(native_gui.BRIDGE, "sig_invite_config_updated"):
        native_gui.BRIDGE.sig_invite_config_updated.connect(on_invite_config_updated)
    if hasattr(native_gui.BRIDGE, "sig_request_admin_elevation"):
        native_gui.BRIDGE.sig_request_admin_elevation.connect(on_request_admin_elevation)
    if hasattr(native_gui.BRIDGE, "sig_display_mode_requested"):
        native_gui.BRIDGE.sig_display_mode_requested.connect(on_display_mode_requested)

    def on_approval_response(req_id: str, approved: bool):
        def _resolve():
            entry = PENDING_APPROVALS.get(req_id)
            if entry:
                entry["decision"] = "accept" if approved else "reject"
                entry["event"].set()
        try:
            server_loop.call_soon_threadsafe(_resolve)
        except Exception:
            pass

    native_gui.BRIDGE.sig_approval_response.connect(on_approval_response)

    # Active session state for local preview and remote WebSocket viewer
    local_session_active = [False]
    remote_ws_ref = [None]
    remote_viewer_task = [None]

    def on_input_event(data: dict):
        ws_client = remote_ws_ref[0]
        if ws_client is not None and not ws_client.closed:
            try:
                asyncio.run_coroutine_threadsafe(ws_client.send_str(json.dumps(data)), server_loop)
            except Exception:
                pass
        elif data.get("type") in ("set_quality", "set_stream_config"):
            execute_client_event(data, _mon_w, _mon_h)
            emit_gui_status_update()

    native_gui.BRIDGE.sig_input_event.connect(on_input_event)

    def local_stream_feeder():
        from PyQt5.QtGui import QImage
        while local_session_active[0]:
            with LATEST_FRAME_LOCK:
                frame = LATEST_RAW_FRAME
            if frame is not None:
                h, w, ch = frame.shape
                bytes_per_line = ch * w
                rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                qimg = QImage(rgb_frame.data, w, h, bytes_per_line, QImage.Format_RGB888).copy()
                native_gui.BRIDGE.sig_frame_ready.emit(qimg)
                native_gui.BRIDGE.sig_telemetry_update.emit(0)
            time.sleep(1.0 / 30.0)

    async def remote_ws_viewer_coro(target: str, pin: str):
        from PyQt5.QtGui import QImage
        clean = target.replace(" ", "").strip()
        ws_url = ""
        ping_task = None
        try:
            timeout_cfg = aiohttp.ClientTimeout(connect=10, sock_connect=10)
            async with aiohttp.ClientSession(timeout=timeout_cfg) as client:
                if clean.startswith(("http://", "https://", "ws://", "wss://")):
                    ws_url = clean.replace("https://", "wss://").replace("http://", "ws://").rstrip("/") + "/ws"
                elif re.fullmatch(r"\d{12}|\d{9}", clean):
                    local_port = SERVER_STATE.get("port", 8088)
                    async with client.get(f"http://127.0.0.1:{local_port}/api/resolve?id={clean}") as resp:
                        if resp.status != 200:
                            try:
                                err_data = await resp.json()
                                err_msg = err_data.get("error", f"Peer {clean} is offline")
                            except Exception:
                                err_msg = (await resp.text())[:200] or f"Peer {clean} is offline ({resp.status})"
                            raise ConnectionError(err_msg)
                        res = await resp.json()
                        if res.get("url"):
                            ws_url = str(res["url"]).replace("https://", "wss://").replace("http://", "ws://").rstrip("/") + "/ws"
                        elif res.get("ip"):
                            ws_url = f"ws://{res['ip']}:{res.get('port', 8088)}/ws"
                        elif res.get("is_self"):
                            ws_url = f"ws://127.0.0.1:{res.get('port', local_port)}/ws"
                        else:
                            raise ConnectionError(f"Could not resolve peer {clean}")
                else:
                    host_port = clean if ":" in clean else f"{clean}:8088"
                    ws_url = f"ws://{host_port}/ws"

                async with client.ws_connect(ws_url, max_msg_size=8 * 1024 * 1024, heartbeat=10.0) as ws:
                    remote_ws_ref[0] = ws
                    await ws.send_str(json.dumps({"type": "auth", "pin": pin}))

                    async def _ping_loop():
                        while not ws.closed:
                            try:
                                await ws.send_str(json.dumps({"type": "ping", "t": time.perf_counter() * 1000.0}))
                            except Exception:
                                break
                            await asyncio.sleep(2.0)

                    async for msg in ws:
                        if msg.type == WSMsgType.TEXT:
                            try:
                                ev = json.loads(msg.data)
                            except Exception:
                                continue
                            et = ev.get("type")
                            if et == "pong" and ev.get("t") is not None:
                                rtt_ms = max(0, int((time.perf_counter() * 1000.0) - float(ev["t"])))
                                native_gui.BRIDGE.sig_telemetry_update.emit(rtt_ms)
                            elif et == "auth_ok":
                                host_label = str(ev.get("host_name") or ev.get("host_id") or target)
                                native_gui.BRIDGE.sig_toast.emit(f"Connected to {host_label}", "success")
                                if hasattr(native_gui.BRIDGE, "sig_session_connected"):
                                    native_gui.BRIDGE.sig_session_connected.emit({
                                        "target": target,
                                        "host_id": str(ev.get("host_id", "") or ""),
                                        "host_name": str(ev.get("host_name", "") or ""),
                                        "host_os": str(ev.get("host_os", "") or ""),
                                    })
                                if ping_task is None:
                                    ping_task = asyncio.create_task(_ping_loop())
                            elif et == "waiting_approval":
                                native_gui.BRIDGE.sig_toast.emit("Waiting for remote host approval...", "info")
                            elif et == "auth_fail":
                                raise PermissionError(ev.get("reason", "Authentication rejected"))
                            elif et == "clipboard_update":
                                if hasattr(native_gui.BRIDGE, "sig_remote_clipboard"):
                                    native_gui.BRIDGE.sig_remote_clipboard.emit(
                                        str(ev.get("text", "") or ""),
                                        bool(ev.get("requested", False)),
                                    )
                        elif msg.type == WSMsgType.BINARY:
                            payload = msg.data
                            if len(payload) > 8:
                                np_arr = np.frombuffer(payload[8:], dtype=np.uint8)
                                frame_bgr = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
                                if frame_bgr is not None:
                                    h, w, ch = frame_bgr.shape
                                    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                                    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888).copy()
                                    native_gui.BRIDGE.sig_frame_ready.emit(qimg)
                        elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                            break
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning(f"Remote viewer error for '{target}': {e}")
            native_gui.BRIDGE.sig_session_ended.emit(str(e))
            return
        finally:
            if ping_task is not None:
                ping_task.cancel()
            remote_ws_ref[0] = None

        native_gui.BRIDGE.sig_session_ended.emit("Remote host disconnected")

    def stop_active_viewer():
        global LOCAL_GUI_PREVIEW_ACTIVE
        local_session_active[0] = False
        LOCAL_GUI_PREVIEW_ACTIVE = False
        if remote_viewer_task[0] is not None:
            try:
                server_loop.call_soon_threadsafe(remote_viewer_task[0].cancel)
            except Exception:
                pass
            remote_viewer_task[0] = None
        remote_ws_ref[0] = None

    def on_connect_requested(target: str, pin: str):
        global LOCAL_GUI_PREVIEW_ACTIVE
        stop_active_viewer()
        clean_target = target.replace(" ", "").strip()
        local_ids = tuple(x for x in ("self", "127.0.0.1", "localhost", SERVER_STATE.get("numeric_id", "")) if x)
        if clean_target.lower() in local_ids:
            local_session_active[0] = True
            LOCAL_GUI_PREVIEW_ACTIVE = True
            native_gui.BRIDGE.sig_session_started.emit("Local Desktop (Self)")
            threading.Thread(target=local_stream_feeder, daemon=True).start()
        else:
            native_gui.BRIDGE.sig_session_started.emit(target)
            remote_viewer_task[0] = asyncio.run_coroutine_threadsafe(
                remote_ws_viewer_coro(target, pin),
                server_loop
            )

    def on_session_ended(reason: str):
        stop_active_viewer()

    native_gui.BRIDGE.sig_connect_requested.connect(on_connect_requested)
    native_gui.BRIDGE.sig_session_ended.connect(on_session_ended)

    closed_once = [False]

    def on_app_closing():
        if closed_once[0]:
            return
        closed_once[0] = True
        logger.info("Deskline GUI closing: initiating synchronous server & tunnel teardown...")
        stop_active_viewer()
        _restore_display_on_disconnect_safe()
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
        try:
            tunnel_manager.stop()
        except Exception as e:
            logger.warning(f"Error stopping tunnel manager on close: {e}")

        def _shutdown_loop():
            for pc in list(WEBRTC_PEER_CONNECTIONS):
                try:
                    asyncio.create_task(pc.close())
                except Exception:
                    pass
            WEBRTC_PEER_CONNECTIONS.clear()
            WEBCODECS_WEBRTC_PEERS.clear()
            PYTHON_WEBRTC_PEERS.clear()
            for task in asyncio.all_tasks(server_loop):
                task.cancel()
            server_loop.stop()

        try:
            if server_loop.is_running():
                server_loop.call_soon_threadsafe(_shutdown_loop)
        except Exception:
            pass

    native_gui.BRIDGE.sig_app_closing.connect(on_app_closing)

    try:
        exit_code = native_gui.run_native_gui(server_state=SERVER_STATE, peer_registry=PEER_REGISTRY)
    except Exception as e:
        logger.error(f"Error running native GUI: {e}", exc_info=True)
        exit_code = 1
    finally:
        on_app_closing()
        import gc
        gc.collect()
        time.sleep(0.1)

    # Use os._exit() for immediate kernel-level termination of the child process.
    # This prevents python interpreter shutdown hangs on daemon threads and immediately
    # unmaps all DLLs/files so the PyInstaller bootloader can remove _MEIPASS with 0 warning popups.
    os._exit(exit_code)


if __name__ == "__main__":
    main()

