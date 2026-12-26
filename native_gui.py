# -*- coding: utf-8 -*-
"""
Deskline native desktop GUI (PyQt5)
===================================
Home, nearby devices, mobile sharing, host controls and the live viewer.
The web and desktop clients share the Deskline mark and connection artwork.
- Real ISO/IEC 18004 scannable QR Code renderer (`IsoQrWidget`) powered by
  `qrcode.QRCode(..., border=0)` reading `qr.modules` directly via QPainter
  (zero PIL import for PyInstaller `--exclude-module=PIL` compatibility).
- Non-loopback LAN filtering (never advertises 127.0.0.1 as shareable) and
  "Waiting for an address…" placeholder while tunnel initializes.
- Edge-to-edge `RemoteSessionWidget` with Top Collapsible HUD (Fit / 1:1 /
  Fullscreen, Input Lock, Quality selector, Clipboard Sync, Special OS Keys,
  live FPS + ms RTT, and Disconnect).
"""

import ipaddress
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from typing import Dict, List, Optional, Set, Tuple

import qrcode
import qrcode.constants

from PyQt5.QtCore import (
    QObject, QPoint, QRect, Qt, QTimer, pyqtSignal, pyqtSlot
)
from PyQt5.QtGui import (
    QBrush, QColor, QCursor, QFont, QIcon, QImage, QKeySequence,
    QPainter, QPen, QPixmap
)
from PyQt5.QtWidgets import (
    QAction, QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPushButton, QScrollArea, QShortcut,
    QSizePolicy, QSpacerItem, QStackedWidget, QSystemTrayIcon, QToolButton, QVBoxLayout, QWidget
)

logger = logging.getLogger("Deskline.GUI")


# ============================================================================
# THREAD-SAFE GUI BRIDGE (SERVER <-> PYQT5 EVENT LOOP)
# ============================================================================
class GuiBridge(QObject):
    """
    Qt Signal Bridge enabling thread-safe communication between background
    asyncio / WebRTC / WebSocket / Tunnel threads and the main Qt GUI loop.
    """
    # Server -> GUI
    sig_status_updated = pyqtSignal(dict)
    sig_status_update = pyqtSignal(dict)               # Backwards-compat alias
    sig_peers_updated = pyqtSignal(list)
    sig_frame_ready = pyqtSignal(QImage)
    sig_telemetry_update = pyqtSignal(int)             # rtt_ms
    sig_session_started = pyqtSignal(str)              # remote target label
    sig_session_connected = pyqtSignal(dict)           # host_id, host_name, host_os, target
    sig_session_ended = pyqtSignal(str)                # reason
    sig_approval_requested = pyqtSignal(str, str, str)  # req_id, ip, time
    sig_remote_clipboard = pyqtSignal(str, bool)      # text, requested
    sig_toast = pyqtSignal(str, str)                   # message, level

    # GUI -> Server / Input / Security / Tunnel
    sig_connect_requested = pyqtSignal(str, str)       # target_id, pin
    sig_input_event = pyqtSignal(dict)
    sig_toggle_tunnel = pyqtSignal()
    sig_reconnect_tunnel = pyqtSignal()
    sig_toggle_approval_mode = pyqtSignal(bool)
    sig_settings_updated = pyqtSignal(str, bool)       # pin, approval_mode
    sig_request_firewall = pyqtSignal()
    sig_request_admin_elevation = pyqtSignal()
    sig_approval_response = pyqtSignal(str, bool)      # req_id, approved
    sig_invite_regenerate = pyqtSignal()
    sig_invite_revoke = pyqtSignal()
    sig_invite_config_updated = pyqtSignal(dict)
    sig_display_mode_requested = pyqtSignal(dict)
    sig_app_closing = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._forwarding_status = False
        self.sig_status_update.connect(self._forward_legacy_status)
        self.sig_status_updated.connect(self._forward_modern_status)

    @pyqtSlot(dict)
    def _forward_legacy_status(self, payload: dict):
        if self._forwarding_status:
            return
        self._forwarding_status = True
        try:
            self.sig_status_updated.emit(payload)
        finally:
            self._forwarding_status = False

    @pyqtSlot(dict)
    def _forward_modern_status(self, payload: dict):
        if self._forwarding_status:
            return
        self._forwarding_status = True
        try:
            self.sig_status_update.emit(payload)
        finally:
            self._forwarding_status = False


BRIDGE = GuiBridge()


# ============================================================================
# NETWORK / URL / RECENT PEERS HELPERS
# ============================================================================
def is_non_loopback_ip(ip_str: str) -> bool:
    """Return True only for real, shareable non-loopback IP addresses."""
    raw = str(ip_str or "").strip()
    if not raw:
        return False
    # Strip port or brackets if present
    host = raw
    if host.startswith("[") and "]" in host:
        host = host[1:host.index("]")]
    elif ":" in host and host.count(":") == 1:
        host = host.split(":", 1)[0]
    lower = host.lower()
    if lower in ("localhost", "0.0.0.0", "::", "::1") or lower.startswith("127."):
        return False
    try:
        addr = ipaddress.ip_address(host)
        return not (addr.is_loopback or addr.is_unspecified or addr.is_link_local)
    except ValueError:
        return False


def extract_shareable_lan_urls(data: dict) -> List[str]:
    """Build deduplicated list of non-loopback http://<ip>:<port> URLs."""
    port = int(data.get("port") or 8088)
    candidates: List[str] = []

    raw_list = data.get("lan_ips")
    if isinstance(raw_list, (list, tuple)):
        for item in raw_list:
            s = str(item or "").strip()
            if s:
                candidates.append(s)

    single = str(data.get("lan_ip") or "").strip()
    if single:
        candidates.append(single)

    lan_combo = str(data.get("lan") or "").strip()
    if lan_combo:
        candidates.append(lan_combo)

    urls: List[str] = []
    seen = set()
    for item in candidates:
        clean = item.replace("http://", "").replace("https://", "").strip("/")
        if not clean:
            continue
        if ":" in clean and not clean.startswith("["):
            host, maybe_port = clean.rsplit(":", 1)
            if maybe_port.isdigit():
                item_port = int(maybe_port)
            else:
                host, item_port = clean, port
        else:
            host, item_port = clean, port
        if not is_non_loopback_ip(host):
            continue
        formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        url = f"http://{formatted_host}:{item_port}"
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _get_recent_peers_path() -> str:
    base_dir = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    app_dir = os.path.join(base_dir, "Deskline")
    os.makedirs(app_dir, exist_ok=True)
    deskline_path = os.path.join(app_dir, "recent_peers.json")
    legacy_path = os.path.join(base_dir, "OpenDesk", "recent_peers.json")
    if (not os.path.exists(deskline_path)) and os.path.exists(legacy_path):
        try:
            import shutil
            shutil.copy2(legacy_path, deskline_path)
        except Exception:
            return legacy_path
    return deskline_path


def load_recent_peers() -> List[dict]:
    """Load persisted recent remote connections safely."""
    path = _get_recent_peers_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict) and p.get("id")]
    except Exception:
        pass
    return []


QUALITY_PRESET_SPECS: List[Tuple[str, str, str]] = [
    ("fast", "Fast", "Fast (60 FPS)"),
    ("balanced", "Balanced", "Balanced (60 FPS)"),
    ("crisp", "Crisp Retina (60 FPS)", "Crisp Retina (60 FPS)"),
    ("game", "Game (60+ FPS Low-Latency)", "Game (60+ FPS Low-Latency)"),
]

INVITE_EXPIRY_CHOICES: List[Tuple[str, int]] = [
    ("No time limit", 0),
    ("15 Minutes", 900),
    ("1 Hour", 3600),
    ("24 Hours", 86400),
]


def format_desk_id(raw_value: str) -> str:
    """Format 12-digit ('XXX XXX XXX XXX') or legacy 9-digit ('XXX XXX XXX') IDs cleanly."""
    clean = str(raw_value or "").strip()
    if not clean:
        return ""
    if any(ch.isalpha() for ch in clean) or ":" in clean or "." in clean or "/" in clean:
        return clean
    digits = re.sub(r"\D", "", clean)
    if len(digits) in (9, 12):
        return " ".join(digits[i:i + 3] for i in range(0, len(digits), 3))
    return clean


def normalize_peer_target(target: str) -> Tuple[str, str, str, bool]:
    """
    Normalize a remote target string (12-digit ID, legacy 9-digit ID, IP:Port,
    or https:// URL) into (canon_id, formatted_id, display_name, is_numeric_id).
    """
    clean_target = str(target or "").strip()
    if not clean_target:
        return ("", "", "", False)
    has_non_id_syntax = (
        any(ch.isalpha() for ch in clean_target)
        or ":" in clean_target
        or "." in clean_target
        or "/" in clean_target
    )
    digits = re.sub(r"\D", "", clean_target)
    is_numeric_id = (not has_non_id_syntax) and len(digits) in (9, 12)
    if is_numeric_id:
        formatted = format_desk_id(digits)
        return (digits, formatted, f"Desk {formatted}", True)
    return (clean_target, clean_target, clean_target, False)


def format_codec_label(codec: str) -> str:
    """Normalize backend encoder / codec identifier into a clean HUD chip label."""
    raw = str(codec or "").strip()
    if not raw:
        return "--"
    low = raw.lower()
    mapping = {
        "nvenc_h264_d3d11": "NVENC H.264",
        "nvenc_hevc_d3d11": "NVENC HEVC",
        "nvenc_av1_d3d11": "NVENC AV1",
        "h264_nvenc": "NVENC H.264",
        "nvenc": "NVENC H.264",
        "nvenc h.264": "NVENC H.264",
        "h264_qsv": "QSV",
        "qsv": "QSV",
        "h264_amf": "AMF",
        "amf": "AMF",
        "libx264": "x264",
        "x264": "x264",
        "vp8": "VP8",
        "h264": "H.264",
    }
    return mapping.get(low, raw)


def format_game_category_badge(category: str, game_name: str = "") -> Tuple[str, str, str]:
    """Return (badge_text, object_name, tooltip) for Detected Game category."""
    cat = str(category or "").strip().lower()
    game = str(game_name or "").strip()
    cat_labels = {
        "roblox": ("ROBLOX", "pillGameActive"),
        "battleroyale": ("BR", "pillGameActive"),
        "gta": ("GTA", "pillGameActive"),
        "racing": ("RACING", "pillGameActive"),
        "fps": ("FPS", "pillGameActive"),
        "action": ("ACTION", "pillGameActive"),
        "desktop": ("Desktop", "pillNeutral"),
    }
    label, obj_name = cat_labels.get(cat, (cat.upper() if cat else "Desktop", "pillRecent" if cat else "pillNeutral"))
    if game and cat != "desktop":
        short_game = game if len(game) <= 18 else game[:15] + "..."
        text = f"{label}: {short_game}"
        tip = f"Detected Game ({label}): {game}"
    elif game:
        text = label
        tip = f"Foreground Window: {game}"
    else:
        text = label
        tip = f"Detected Category: {label}"
    return (text, obj_name, tip)


def save_recent_peer(target: str, label: str = "", host_os: str = "Remote Desk") -> List[dict]:
    """Save or promote a recently connected target (12/9-digit ID, IP:Port, or https:// URL; max 8)."""
    clean_target = str(target or "").strip()
    if not clean_target or clean_target.lower() in ("self", "127.0.0.1", "localhost"):
        return load_recent_peers()
    canon_id, formatted_id, default_label, _is_numeric = normalize_peer_target(clean_target)
    if not canon_id:
        return load_recent_peers()
    peers = [
        p for p in load_recent_peers()
        if normalize_peer_target(str(p.get("id", "")))[0] != canon_id
    ]
    display_name = label or default_label
    peers.insert(0, {
        "id": canon_id,
        "name": display_name,
        "formatted_id": formatted_id,
        "host_os": host_os or "Remote Desk",
        "source": "Recent",
        "last_connected": int(time.time()),
    })
    peers = peers[:8]
    try:
        with open(_get_recent_peers_path(), "w", encoding="utf-8") as f:
            json.dump(peers, f, indent=2)
    except Exception:
        pass
    return peers


def clear_recent_peers() -> List[dict]:
    """Clear persisted recent peers history cleanly."""
    path = _get_recent_peers_path()
    try:
        if os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                json.dump([], f)
    except Exception:
        pass
    return []


# ============================================================================
# PROCEDURAL QPAINTER VECTOR ICONS
# ============================================================================
def _icon_path(filename: str) -> str:
    resources = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(resources, "web", "icons", filename)


def create_anydesk_icon(size: int = 64) -> QIcon:
    """Use the shared mark, with a drawing fallback for standalone Qt builds."""
    mark = QPixmap(_icon_path("icon-192.png"))
    if not mark.isNull():
        return QIcon(mark.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)

    painter.setBrush(QBrush(QColor("#306be1")))
    painter.setPen(Qt.NoPen)
    radius = size * 0.24
    painter.drawRoundedRect(0, 0, size, size, radius, radius)

    painter.setBrush(QBrush(QColor("#ffffff")))
    margin = size * 0.21
    points = [
        QPoint(int(size / 2), int(margin)),
        QPoint(int(size - margin), int(size / 2)),
        QPoint(int(size / 2), int(size - margin)),
        QPoint(int(margin), int(size / 2)),
    ]
    painter.drawPolygon(*points)

    painter.setBrush(QBrush(QColor("#306be1")))
    dot_radius = max(2, int(size * 0.11))
    painter.drawEllipse(QPoint(int(size / 2), int(size / 2)), dot_radius, dot_radius)
    painter.end()
    return QIcon(pixmap)


def create_nav_icon(kind: str, color: str = "#94a3b8", size: int = 16) -> QIcon:
    """Generate crisp 16x16 vector icons for the left navigation rail."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.scale(size / 16, size / 16)
    pen = QPen(QColor(color), 1.35, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)

    if kind == "connect":
        # Two linked nodes / bolt diamond
        painter.drawRoundedRect(2, 3, 12, 9, 2, 2)
        painter.drawLine(6, 14, 10, 14)
        painter.drawLine(8, 12, 8, 14)
    elif kind == "devices":
        # Grid of 4 workstations
        painter.drawRoundedRect(2, 2, 5, 5, 1, 1)
        painter.drawRoundedRect(9, 2, 5, 5, 1, 1)
        painter.drawRoundedRect(2, 9, 5, 5, 1, 1)
        painter.drawRoundedRect(9, 9, 5, 5, 1, 1)
    elif kind == "mobile":
        # Smartphone / QR silhouette
        painter.drawRoundedRect(4, 1, 8, 14, 2, 2)
        painter.drawLine(7, 12, 9, 12)
    elif kind == "settings":
        # Precision sliders / shield gear
        painter.drawLine(2, 4, 14, 4)
        painter.drawLine(2, 8, 14, 8)
        painter.drawLine(2, 12, 14, 12)
        painter.setBrush(QBrush(QColor(color)))
        painter.drawEllipse(QPoint(5, 4), 2, 2)
        painter.drawEllipse(QPoint(11, 8), 2, 2)
        painter.drawEllipse(QPoint(6, 12), 2, 2)

    painter.end()
    return QIcon(pixmap)


def create_search_icon(color: str = "#64748b", size: int = 15) -> QIcon:
    """Generate crisp vector magnifying glass icon for search box."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(QPen(QColor(color), 1.7, Qt.SolidLine, Qt.RoundCap))
    painter.setBrush(Qt.NoBrush)
    painter.drawEllipse(2, 2, 8, 8)
    painter.drawLine(9, 9, 13, 13)
    painter.end()
    return QIcon(pixmap)


def create_eye_icon(revealed: bool = False, color: str = "#94a3b8", size: int = 18) -> QIcon:
    """Generate crisp vector eye / eye-slash icon for PIN visibility toggle."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(QPen(QColor(color), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.setBrush(Qt.NoBrush)

    painter.drawArc(2, 4, 14, 10, 0, 180 * 16)
    painter.drawArc(2, 4, 14, 10, 180 * 16, 180 * 16)
    painter.setBrush(QBrush(QColor(color)))
    painter.drawEllipse(QPoint(9, 9), 2, 2)
    if not revealed:
        painter.drawLine(3, 15, 15, 3)
    painter.end()
    return QIcon(pixmap)


# ============================================================================
# REAL ISO SCANNABLE QR CODE WIDGET (ZERO PIL IMPORT)
# ============================================================================
class IsoQrWidget(QWidget):
    """
    Real ISO/IEC 18004 scannable QR code widget using `qrcode.QRCode` with
    `border=0` and direct QPainter rendering from `qr.modules` (ZERO PIL import).
    When no valid URL is set, renders a clean 'Waiting for an address…' card
    instead of encoding 127.0.0.1.
    """
    clicked = pyqtSignal()

    def __init__(self, url: str = "", size: int = 120, clickable: bool = True, parent=None):
        super().__init__(parent)
        self._size = max(84, int(size))
        self._clickable = clickable
        self._hovered = False
        self._url = ""
        self._modules: Optional[List[List[bool]]] = None

        self.setFixedSize(self._size, self._size)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        if clickable:
            self.setCursor(QCursor(Qt.PointingHandCursor))
            self.setFocusPolicy(Qt.StrongFocus)
            self.setAccessibleName("Enlarge QR code")
        self.setUrl(url)

    @property
    def qr_url(self) -> str:
        return self._url

    def setUrl(self, url: str) -> None:
        clean = (url or "").strip()
        # Safety guard: never encode loopback 127.0.0.1 or localhost into shareable QR
        lower = clean.lower()
        if "127.0.0.1" in lower or "://localhost" in lower or "[::1]" in lower:
            clean = ""
        if clean == self._url and (self._modules is not None or not clean):
            return
        self._url = clean
        if not clean:
            self._modules = None
        else:
            qr = qrcode.QRCode(
                version=None,
                error_correction=qrcode.constants.ERROR_CORRECT_M,
                box_size=1,
                border=0,
            )
            qr.add_data(clean)
            qr.make(fit=True)
            self._modules = qr.modules
        self.update()

    # Backwards-compatible alias
    def setText(self, text: str) -> None:
        self.setUrl(text)

    def render_pixmap(self, target_size: Optional[int] = None) -> QPixmap:
        """Render crisp integer-aligned QR pixmap (usable by UI & cv2.QRCodeDetector)."""
        s = int(target_size or self._size)
        pixmap = QPixmap(s, s)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        self._draw_into(painter, s)
        painter.end()
        return pixmap

    def _draw_into(self, painter: QPainter, s: int) -> None:
        if not self._modules:
            # Clean placeholder: Waiting for an address…
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setBrush(QBrush(QColor("#101b2d")))
            painter.setPen(QPen(QColor("#344761"), 1.5, Qt.DashLine))
            painter.drawRoundedRect(1, 1, s - 2, s - 2, 10, 10)

            # Subtle finder corner motif
            painter.setPen(QPen(QColor("#334155"), 1.5))
            painter.setBrush(Qt.NoBrush)
            pad = max(12, s // 7)
            box = max(12, s // 7)
            painter.drawRoundedRect(pad, pad, box, box, 2, 2)
            painter.drawRoundedRect(s - pad - box, pad, box, box, 2, 2)
            painter.drawRoundedRect(pad, s - pad - box, box, box, 2, 2)

            painter.setPen(QColor("#94a3b8"))
            painter.setFont(QFont("Segoe UI", 9 if s < 150 else 11, QFont.DemiBold))
            painter.drawText(
                QRect(8, 8, s - 16, s - 16),
                Qt.AlignCenter | Qt.TextWordWrap,
                "Waiting for\nan address…"
            )
            return

        # Crisp ISO QR rendering with >= 4-module white quiet zone
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(QColor("#ffffff")))
        painter.drawRect(0, 0, s, s)

        n = len(self._modules)
        quiet = 4
        cell = max(1, s // (n + quiet * 2))
        matrix_px = n * cell
        offset = (s - matrix_px) // 2

        painter.setBrush(QBrush(QColor("#000000")))
        for r in range(n):
            row = self._modules[r]
            py = offset + r * cell
            for c in range(n):
                if row[c]:
                    painter.drawRect(offset + c * cell, py, cell, cell)

        if self._clickable and (self._hovered or self.hasFocus()):
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor("#78abfc"), 2))
            painter.drawRect(1, 1, s - 2, s - 2)

    def keyPressEvent(self, event):
        if self._clickable and event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(event)

    def enterEvent(self, event):
        if self._clickable:
            self._hovered = True
            self.update()

    def leaveEvent(self, event):
        if self._clickable:
            self._hovered = False
            self.update()

    def mousePressEvent(self, event):
        if self._clickable and event.button() == Qt.LeftButton:
            self.clicked.emit()

    def paintEvent(self, event):
        painter = QPainter(self)
        self._draw_into(painter, min(self.width(), self.height()))
        painter.end()


# ============================================================================
# CUSTOM COMMAND-CENTER CONTROLS: TOGGLE SWITCH, OS ICON, TOAST, QR DIALOG
# ============================================================================
class DesklineComboBox(QComboBox):
    """Keep the dropdown indicator visible on the dark Windows palette."""

    def __init__(self, label: str):
        super().__init__()
        self.setAccessibleName(label)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor("#b6c6dc"), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, y = self.width() - 15, self.height() // 2
        painter.drawPolyline(QPoint(x - 4, y - 2), QPoint(x, y + 2), QPoint(x + 4, y - 2))


class ToggleSwitch(QWidget):
    """Keyboard and pointer switch for host settings."""
    toggled = pyqtSignal(bool)

    def __init__(self, checked: bool = False, parent=None):
        super().__init__(parent)
        self._checked = bool(checked)
        self.setFixedSize(44, 24)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(QCursor(Qt.PointingHandCursor))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space:
            if not event.isAutoRepeat():
                self.setChecked(not self._checked)
        else:
            super().keyPressEvent(event)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool, emit_signal: bool = True) -> None:
        checked = bool(checked)
        if self._checked != checked:
            self._checked = checked
            self.update()
            if emit_signal:
                self.toggled.emit(self._checked)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setChecked(not self._checked, emit_signal=True)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        track_color = QColor("#3978ee") if self._checked else QColor("#53647f")
        painter.setBrush(QBrush(track_color))
        painter.setPen(QPen(QColor("#b2d2ff"), 2) if self.hasFocus() else Qt.NoPen)
        painter.drawRoundedRect(0, 0, self.width(), self.height(), 12, 12)
        painter.setPen(Qt.NoPen)

        painter.setBrush(QBrush(QColor("#ffffff")))
        knob_x = 22 if self._checked else 2
        painter.drawEllipse(knob_x, 2, 20, 20)
        painter.end()


class OsIconWidget(QWidget):
    """Crisp custom QPainter OS icon badge (Windows, macOS, Linux, Generic)."""

    def __init__(self, host_os: str = "Windows", parent=None):
        super().__init__(parent)
        self.host_os = (host_os or "desktop").lower()
        self.setFixedSize(36, 36)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        if "win" in self.host_os:
            bg, fg, kind = QColor(56, 189, 248, 26), QColor("#38bdf8"), "win"
        elif "mac" in self.host_os or "darwin" in self.host_os:
            bg, fg, kind = QColor(226, 232, 240, 24), QColor("#e2e8f0"), "mac"
        elif "lin" in self.host_os or "ubuntu" in self.host_os:
            bg, fg, kind = QColor(251, 191, 36, 26), QColor("#fbbf24"), "lin"
        else:
            bg, fg, kind = QColor(239, 68, 68, 26), QColor("#f87171"), "desk"

        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(0, 0, 36, 36, 8, 8)

        painter.setBrush(QBrush(fg))
        if kind == "win":
            painter.drawRoundedRect(10, 10, 7, 7, 1, 1)
            painter.drawRoundedRect(19, 10, 7, 7, 1, 1)
            painter.drawRoundedRect(10, 19, 7, 7, 1, 1)
            painter.drawRoundedRect(19, 19, 7, 7, 1, 1)
        elif kind == "mac":
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(fg, 1.8))
            painter.drawRoundedRect(9, 10, 18, 12, 2, 2)
            painter.drawLine(7, 25, 29, 25)
        elif kind == "lin":
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(fg, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawRoundedRect(8, 10, 20, 16, 3, 3)
            painter.drawLine(12, 15, 16, 18)
            painter.drawLine(16, 18, 12, 21)
            painter.drawLine(18, 21, 23, 21)
        else:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(fg, 1.8))
            painter.drawRoundedRect(8, 9, 20, 14, 2, 2)
            painter.drawLine(15, 23, 15, 26)
            painter.drawLine(21, 23, 21, 26)
            painter.drawLine(12, 26, 24, 26)
        painter.end()


class ToastOverlay(QLabel):
    """Non-blocking floating status pill positioned bottom-center."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("toastBanner")
        self.setAlignment(Qt.AlignCenter)
        self.hide()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def show_message(self, message: str, level: str = "info", duration_ms: int = 2600):
        styles = {
            "success": "background-color: rgba(16, 48, 30, 0.96); border: 1px solid #43d4a4; color: #f4f7ff;",
            "error": "background-color: rgba(76, 5, 25, 0.96); border: 1px solid #c83646; color: #f4f7ff;",
            "info": "background-color: rgba(17, 19, 25, 0.96); border: 1px solid #344761; color: #f4f7ff;",
        }
        base = "border-radius: 16px; padding: 8px 18px; font-size: 12px; font-weight: 700;"
        self.setStyleSheet(base + styles.get(level, styles["info"]))
        self.setText(message)
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        self._timer.start(duration_ms)

    def reposition(self):
        if self.parent():
            pw = self.parent().width()
            ph = self.parent().height()
            w = min(pw - 36, max(200, self.sizeHint().width() + 14))
            h = self.sizeHint().height()
            self.setGeometry((pw - w) // 2, ph - h - 22, w, h)


class QrCodeDialog(QDialog):
    """Enlarged ISO QR code dialog + 1-click Copy URL for Mobile/Web access."""

    def __init__(self, target_url: str, parent=None):
        super().__init__(parent)
        self.target_url = (target_url or "").strip()
        self.setWindowTitle("Deskline - Mobile Scan-to-Connect")
        self.setFixedSize(380, 440)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setObjectName("qrModalDialog")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        title = QLabel("Scan with your phone")
        title.setFont(QFont("Segoe UI", 14, QFont.Bold))
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        subtitle = QLabel("Open your phone camera or browser to view & control this PC:")
        subtitle.setStyleSheet("color: #94a3b8; font-size: 12px;")
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        self.qr_widget = IsoQrWidget(self.target_url, size=220, clickable=False, parent=self)
        layout.addWidget(self.qr_widget, alignment=Qt.AlignCenter)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        url_box = QLineEdit(self.target_url or "Waiting for an address…")
        url_box.setReadOnly(True)
        url_box.setObjectName("monoUrlBox")
        url_row.addWidget(url_box, stretch=1)

        btn_copy_url = QPushButton("Copy")
        btn_copy_url.setObjectName("btnSecondary")
        btn_copy_url.setCursor(QCursor(Qt.PointingHandCursor))
        btn_copy_url.setEnabled(bool(self.target_url))
        btn_copy_url.clicked.connect(lambda: self._copy_url(btn_copy_url))
        url_row.addWidget(btn_copy_url)
        layout.addLayout(url_row)

        btn_close = QPushButton("Done")
        btn_close.setObjectName("btnSecondary")
        btn_close.setFixedHeight(36)
        btn_close.setCursor(QCursor(Qt.PointingHandCursor))
        btn_close.clicked.connect(self.accept)
        layout.addWidget(btn_close)

    def _copy_url(self, btn: QPushButton):
        if not self.target_url:
            return
        QApplication.clipboard().setText(self.target_url)
        btn.setText("Copied!")
        QTimer.singleShot(1400, lambda: btn.setText("Copy"))


# ============================================================================
# SCOPED MODERN DARK COMMAND-CENTER QSS (ZERO BARE SELECTOR LEAKAGE)
# ============================================================================
ANYDESK_STYLE = """
QWidget {
    font-family: "Segoe UI";
}
QMainWindow#mainWindow, QDialog#qrModalDialog, QMessageBox {
    background-color: #0e1624;
    color: #f4f7ff;
    font-family: "Segoe UI";
    font-size: 13px;
    outline: none;
}

QWidget#centralWidget, QWidget#mainPane, QWidget#scrollContent {
    background-color: #0e1624;
}

QScrollArea#pageScroll {
    background-color: #0e1624;
    border: none;
}

QLabel {
    color: #f4f7ff;
    background: transparent;
    border: none;
}

/* LEFT ICON RAIL (84px) */
QFrame#navRail {
    background-color: #131e30;
    border-right: 1px solid #2b3c55;
}

QLabel#brandWordmark {
    font-size: 20px;
    font-weight: 700;
    color: #f4f7ff;
    letter-spacing: -0.5px;
}

QLabel#brandSub {
    font-size: 9px;
    font-weight: 700;
    color: #98aac6;
    letter-spacing: 0.3px;
}

QToolButton#navBtn {
    background: transparent;
    border: none;
    border-radius: 10px;
    color: #b7c9e3;
    font-size: 11px;
    font-weight: 500;
    padding: 8px 3px;
    min-width: 60px;
    min-height: 47px;
}
QToolButton#navBtn:hover {
    background-color: #1b2c45;
    color: #f4f7ff;
}
QToolButton#navBtn[active="true"] {
    background-color: #243e64;
    color: #b3d3ff;
    font-weight: 600;
}

QPushButton#railGlobalPill {
    background: transparent;
    border: none;
    border-radius: 8px;
    color: #b6c6dc;
    font-size: 12px;
    font-weight: 500;
    min-height: 20px;
    padding: 5px 10px;
}
QPushButton#railGlobalPill[online="true"] {
    color: #81e6c1;
}
QPushButton#railGlobalPill[online="false"] {
    color: #bdcff0;
}

/* TOP BAR (54px full-width) */
QFrame#topBar {
    background-color: #131e30;
    border-bottom: 1px solid #2b3c55;
}

QFrame#topSegWrap {
    background-color: #0e1624;
    border: 1px solid #2c3d57;
    border-radius: 9px;
}

QPushButton#topSegBtn {
    background-color: transparent;
    border: none;
    border-radius: 7px;
    color: #b6c6dc;
    font-size: 12px;
    font-weight: 600;
    padding: 5px 16px;
    min-height: 20px;
}
QPushButton#topSegBtn:hover {
    color: #f4f7ff;
}
QPushButton#topSegBtn[active="true"] {
    background-color: #273d5f;
    color: #f4f7ff;
    font-weight: 700;
}

QLabel#pageTitleLabel {
    font-size: 14px;
    font-weight: 700;
    color: #f4f7ff;
}

QPushButton#sessionTabBtn {
    background-color: #27436c;
    border: none;
    border-radius: 7px;
    color: #c0d9ff;
    font-size: 12px;
    font-weight: 600;
    padding: 5px 10px;
    min-height: 20px;
}
QPushButton#sessionTabBtn[active="false"] {
    background-color: transparent;
    color: #b6c6dc;
}
QPushButton#sessionTabBtn:hover {
    background-color: #325889;
    color: #fff;
}

QPushButton#hostTabBtn {
    background-color: rgba(36, 184, 142, 0.16);
    border: none;
    border-radius: 7px;
    color: #dcfce7;
    font-size: 12px;
    font-weight: 700;
    padding: 5px 12px;
    min-height: 20px;
}
QPushButton#hostTabBtn[active="false"] {
    background-color: transparent;
    color: #81e6c1;
}
QPushButton#hostTabBtn:hover {
    background-color: rgba(36, 184, 142, 0.26);
    color: #ffffff;
}

QPushButton#sessionTabClose {
    background-color: #20314b;
    border: 1px solid #344761;
    border-radius: 9px;
    color: #b6c6dc;
    font-size: 11px;
    font-weight: 700;
    min-width: 20px;
    max-width: 20px;
    min-height: 20px;
    max-height: 20px;
    padding: 0px;
}
QPushButton#sessionTabClose:hover {
    background-color: #c83646;
    border-color: #c83646;
    color: #ffffff;
}

QLineEdit#headerSearch {
    background-color: #0e1624;
    border: 1px solid #2c3d57;
    border-radius: 8px;
    color: #f4f7ff;
    font-size: 12px;
    font-weight: 500;
    padding: 0px 10px;
    min-width: 120px;
    max-width: 205px;
    min-height: 32px;
    max-height: 32px;
}
QLineEdit#headerSearch:focus {
    border-color: #76aaff;
}

QPushButton#securityChip {
    background-color: #20314b;
    border: 1px solid #344761;
    border-radius: 8px;
    color: #c2d4ed;
    font-size: 12px;
    font-weight: 500;
    padding: 5px 10px;
    min-height: 20px;
}
QPushButton#securityChip[secure="true"] {
    color: #b4d3ff;
}
QPushButton#securityChip:hover {
    border-color: #516687;
}

QPushButton#privilegeChip {
    background: transparent;
    border: 1px solid #344761;
    border-radius: 8px;
    color: #c4d2e5;
    font-size: 12px;
    font-weight: 500;
    min-height: 20px;
    padding: 5px 10px;
}
QPushButton#privilegeChip[admin="true"] {
    background-color: rgba(36, 184, 142, 0.10);
    border: 1px solid rgba(36, 184, 142, 0.28);
    color: #81e6c1;
}
QPushButton#privilegeChip:hover {
    border-color: #4b5563;
}

QFrame#connectBanner {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0.35, stop:0 #192b47, stop:1 #203d64);
    border: 1px solid #304c73;
    border-radius: 16px;
}
QLabel#connectTitle {
    font-size: 24px;
    font-weight: 650;
    letter-spacing: -0.5px;
}
QLabel#connectCaption, QLabel#accessHint {
    color: #c3cfe3;
    font-size: 13px;
}
QToolButton#pinDisclosure {
    background: transparent;
    border: 1px solid transparent;
    color: #c4d9f8;
    padding: 3px;
    font-size: 12px;
    font-weight: 500;
}
QToolButton#pinDisclosure:hover { color: #ffffff; }
QPushButton:focus, QToolButton:focus, QComboBox:focus {
    border: 1px solid #91bcff;
}
QPushButton:disabled { color: #8396b1; }
QFrame#emptySession { background: transparent; border: none; }

/* Panels */
QFrame#commandCard, QFrame#workstationCard {
    background-color: #182438;
    border: 1px solid #2c3d57;
    border-radius: 12px;
}
QFrame#workstationCard:hover {
    border-color: #516687;
    background-color: #20314b;
}

QFrame#heroCard {
    background-color: #182438;
    border: 1px solid #30425f;
    border-radius: 12px;
}

QFrame#hcRow {
    background: transparent;
    border: none;
    border-bottom: 1px solid #2d3d56;
    border-radius: 0px;
}

QFrame#hcRowLast {
    background: transparent;
    border: none;
    border-radius: 0px;
}

QFrame#hcDivider {
    background-color: #324560;
    max-height: 1px;
    min-height: 1px;
    border: none;
}

QFrame#telemBar {
    background-color: #101b2d;
    border: none;
    border-top: 1px solid #2b3c55;
    border-radius: 0px;
}

QLabel#telemStatText {
    color: #b6c6dc;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 11px;
    font-weight: 600;
    background: transparent;
    border: none;
}

QPushButton#telemAudioBtn {
    background: transparent;
    border: none;
    color: #b6c6dc;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 11px;
    font-weight: 600;
    padding: 2px 6px;
}
QPushButton#telemAudioBtn:hover {
    color: #f4f7ff;
}
QPushButton#telemAudioBtn:checked {
    color: #ffadb7;
}

QPushButton#btnCompact {
    background-color: #21334f;
    border: 1px solid #344965;
    border-radius: 7px;
    color: #d7e7ff;
    font-size: 12px;
    font-weight: 500;
    padding: 4px 10px;
    min-height: 21px;
}
QPushButton#btnCompact:hover {
    background-color: #293e5e;
    border-color: #516687;
}

QPushButton#btnCompactDanger {
    background-color: transparent;
    border: 1px solid #784050;
    border-radius: 7px;
    color: #ffadb7;
    font-size: 12px;
    font-weight: 500;
    padding: 4px 10px;
    min-height: 21px;
}
QPushButton#btnCompactDanger:hover {
    background-color: #c83646;
    border-color: #c83646;
    color: #ffffff;
}

QFrame#flatRow {
    background: transparent;
    border: none;
    border-bottom: 1px solid #2b3c55;
    border-radius: 0px;
}

QFrame#shareLine {
    background-color: #31435d;
    max-height: 1px;
    min-height: 1px;
    border: none;
}

QFrame#insetPanel {
    background-color: #101b2d;
    border: 1px solid #2c3d57;
    border-radius: 9px;
}

QLabel#cardHeading {
    font-size: 17px;
    font-weight: 600;
    color: #f4f7ff;
}

QLabel#sectionSub {
    font-size: 12px;
    font-weight: 500;
    color: #b7c9e3;
}

QLabel#deskIdValue {
    font-size: 24px;
    font-weight: 600;
    color: #f4f7ff;
    letter-spacing: 0.3px;
}

QLabel#deskIdValueCompact {
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 15px;
    font-weight: 800;
    color: #f4f7ff;
    letter-spacing: 0.7px;
}

QLabel#pillOnline {
    background-color: rgba(36, 184, 142, 0.10);
    border: 1px solid rgba(36, 184, 142, 0.28);
    color: #81e6c1;
    font-size: 10px;
    font-weight: 700;
    border-radius: 10px;
    padding: 3px 9px;
}

QLabel#pillConnecting {
    background-color: rgba(245, 158, 11, 0.10);
    border: 1px solid rgba(245, 158, 11, 0.28);
    color: #fbbf24;
    font-size: 10px;
    font-weight: 700;
    border-radius: 10px;
    padding: 3px 9px;
}

QLabel#pillNeutral {
    background-color: #20314b;
    border: 1px solid #344761;
    color: #b6c6dc;
    font-size: 10px;
    font-weight: 700;
    border-radius: 10px;
    padding: 3px 9px;
}

QLabel#pillRecent {
    background-color: rgba(56, 189, 248, 0.10);
    border: 1px solid rgba(56, 189, 248, 0.26);
    color: #38bdf8;
    font-size: 10px;
    font-weight: 700;
    border-radius: 10px;
    padding: 3px 9px;
}

QLabel#pillRevoked {
    background-color: rgba(225, 29, 72, 0.12);
    border: 1px solid rgba(225, 29, 72, 0.32);
    color: #ffadb7;
    font-size: 10px;
    font-weight: 700;
    border-radius: 10px;
    padding: 3px 9px;
}

QLabel#pillGameActive {
    background-color: rgba(168, 85, 247, 0.14);
    border: 1px solid rgba(168, 85, 247, 0.34);
    color: #c084fc;
    font-size: 10px;
    font-weight: 800;
    border-radius: 10px;
    padding: 3px 9px;
}

QLabel#pillTelemetry {
    background-color: #20314b;
    border: 1px solid #2c3d57;
    color: #d1d5db;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 11px;
    font-weight: 600;
    border-radius: 7px;
    padding: 3px 8px;
}

QLabel#hudChip {
    background-color: #101b2d;
    border: 1px solid #2c3d57;
    color: #d1d5db;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 10px;
    font-weight: 700;
    border-radius: 7px;
    padding: 2px 7px;
}

/* INPUTS & MONO URL FIELDS */
QLineEdit#inputField {
    background-color: #101b2d;
    border: 1px solid #344761;
    border-radius: 8px;
    color: #f4f7ff;
    padding: 0px 12px;
    font-size: 13px;
    font-weight: 600;
    min-height: 38px;
}
QLineEdit#inputField:focus {
    border-color: #76aaff;
}

QLineEdit#inputRemoteId {
    background-color: #101c2d;
    border: 1px solid #495f7f;
    border-radius: 9px;
    color: #f4f7ff;
    padding: 0 10px;
    font-size: 15px;
    font-weight: 500;
    min-height: 40px;
}
QLineEdit#inputRemoteId:focus {
    border-color: #76aaff;
}

QLineEdit#monoUrlBox {
    background-color: #101b2d;
    border: 1px solid #344761;
    border-radius: 7px;
    color: #e5e7eb;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 11px;
    font-weight: 600;
    padding: 4px 9px;
    min-height: 24px;
    max-height: 28px;
}

/* BUTTONS */
QPushButton#btnPrimary {
    background-color: #306be1;
    border: none;
    border-radius: 9px;
    color: #ffffff;
    font-size: 14px;
    font-weight: 600;
    min-height: 42px;
    padding: 0 14px;
}
QPushButton#btnPrimary:hover {
    background-color: #3978ee;
}
QPushButton#btnPrimary:pressed {
    background-color: #2255be;
}
QPushButton#btnPrimary:disabled {
    background-color: #304465;
    color: #b6c6dc;
}

QPushButton#btnSecondary {
    background-color: #20314b;
    border: 1px solid #344761;
    border-radius: 7px;
    color: #f4f7ff;
    font-size: 12px;
    font-weight: 600;
    padding: 6px 12px;
    min-height: 24px;
}
QPushButton#btnSecondary:hover {
    background-color: #293e5e;
    border-color: #516687;
}

QPushButton#btnPreview {
    background-color: #20314b;
    border: 1px solid #496da6;
    border-radius: 8px;
    color: #f4f7ff;
    font-size: 12px;
    font-weight: 600;
    min-height: 36px;
    padding: 6px 12px;
}
QPushButton#btnPreview:hover {
    background-color: #2c4874;
    border-color: #6294df;
}

QPushButton#btnFilterTab {
    background-color: #182438;
    border: 1px solid #2c3d57;
    border-radius: 7px;
    color: #b6c6dc;
    font-size: 11px;
    font-weight: 700;
    padding: 5px 12px;
}
QPushButton#btnFilterTab[active="true"] {
    background-color: #2f68d8;
    border-color: #3977e9;
    color: #ffffff;
}

QPushButton#btnPeerConnect {
    background-color: #20314b;
    border: 1px solid #344761;
    border-radius: 7px;
    color: #f4f7ff;
    font-size: 12px;
    font-weight: 600;
    padding: 6px 10px;
    min-height: 26px;
}
QPushButton#btnPeerConnect:hover {
    background-color: #2f68d8;
    border-color: #3977e9;
    color: #ffffff;
}

QPushButton#btnDangerGhost {
    background-color: rgba(225, 29, 72, 0.10);
    border: 1px solid rgba(225, 29, 72, 0.32);
    border-radius: 7px;
    color: #ffadb7;
    font-size: 12px;
    font-weight: 600;
    padding: 6px 12px;
    min-height: 24px;
}
QPushButton#btnDangerGhost:hover {
    background-color: #c83646;
    border-color: #c83646;
    color: #ffffff;
}
QPushButton#btnDangerGhost:disabled {
    background-color: #182438;
    border-color: #2c3d57;
    color: #4b5563;
}

QComboBox#settingsCombo {
    background-color: #101b2d;
    border: 1px solid #344761;
    border-radius: 7px;
    color: #f4f7ff;
    padding: 4px 24px 4px 10px;
    font-size: 12px;
    font-weight: 600;
    min-height: 26px;
}
QComboBox#qualityCombo {
    background-color: #101b2d;
    border: 1px solid #344761;
    border-radius: 6px;
    color: #f4f7ff;
    padding: 3px 26px 3px 8px;
    font-size: 12px;
    font-weight: 600;
    min-height: 22px;
    min-width: 175px;
    max-width: 215px;
}
QComboBox#settingsCombo::down-arrow, QComboBox#qualityCombo::down-arrow { image: none; }
QComboBox#settingsCombo::drop-down, QComboBox#qualityCombo::drop-down {
    border: none;
    width: 18px;
}
QComboBox#settingsCombo QAbstractItemView, QComboBox#qualityCombo QAbstractItemView {
    background-color: #182438;
    border: 1px solid #344761;
    color: #f4f7ff;
    selection-background-color: #306be1;
    selection-color: #ffffff;
    outline: none;
}

QCheckBox#settingsCheckbox {
    color: #d1d5db;
    font-size: 12px;
    font-weight: 600;
    spacing: 8px;
    padding: 4px 2px;
}
QCheckBox#settingsCheckbox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid #516687;
    background-color: #101b2d;
}
QCheckBox#settingsCheckbox::indicator:checked {
    background-color: #2f68d8;
    border-color: #3977e9;
    color: #ffffff;
}

/* SLIM DARK SCROLLBAR */
QScrollBar:vertical {
    border: none;
    background: #0e1624;
    width: 6px;
    margin: 0px;
}
QScrollBar::handle:vertical {
    background: #2c3d57;
    min-height: 24px;
    border-radius: 3px;
}
QScrollBar::handle:vertical:hover {
    background: #516687;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar:horizontal {
    height: 0px;
}

/* REMOTE SESSION HUD */
QFrame#sessionHud {
    background-color: #172438;
    border: 1px solid #2c3d57;
    border-radius: 14px;
}

QPushButton#hudBtn {
    background-color: #20314b;
    border: 1px solid #344761;
    color: #f4f7ff;
    border-radius: 6px;
    padding: 6px 7px;
    font-weight: 600;
    font-size: 12px;
}
QPushButton#hudBtn:hover {
    background-color: #293e5e;
}
QPushButton#hudBtn:checked {
    background-color: #2f68d8;
    border-color: #3977e9;
    color: #ffffff;
}

QPushButton#btnDisconnect {
    background-color: #c83646;
    color: #ffffff;
    border: none;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 600;
    font-size: 12px;
}
QPushButton#btnDisconnect:hover {
    background-color: #ab2938;
}

QMessageBox QLabel {
    color: #f4f7ff;
}
QMessageBox QPushButton {
    background-color: #20314b;
    border: 1px solid #344761;
    border-radius: 6px;
    color: #f4f7ff;
    font-weight: 700;
    padding: 6px 14px;
    min-width: 72px;
}
QMessageBox QPushButton:hover {
    background-color: #2f68d8;
    border-color: #3977e9;
    color: #ffffff;
}
"""

COMMAND_CENTER_STYLE = ANYDESK_STYLE


# ============================================================================
# ACTIVE REMOTE SESSION VIEWPORT (EDGE-TO-EDGE CANVAS + INPUT FORWARDING)
# ============================================================================
class RemoteSessionWidget(QWidget):
    """
    Edge-to-edge remote desktop canvas rendering live QImage frames and
    forwarding normalized mouse & keyboard events via BRIDGE.sig_input_event.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

        self.current_frame: Optional[QImage] = None
        self.target_rect: QRect = QRect()
        self.pan_offset: QPoint = QPoint(0, 0)
        self._pan_drag_active: bool = False
        self._pan_last_pos: QPoint = QPoint()
        self.is_control_enabled: bool = True
        self.view_mode: str = "fit"  # "fit" | "orig"
        self.fps_counter: int = 0
        self.last_fps_time: float = time.time()
        self.current_fps: int = 0
        self.status_message: str = "Connecting to Remote Host Video Stream..."

    def reset_stream(self, status_msg: str = "Connecting to Remote Host Video Stream...") -> None:
        self.current_frame = None
        self.target_rect = QRect()
        self.pan_offset = QPoint(0, 0)
        self._pan_drag_active = False
        self.current_fps = 0
        self.fps_counter = 0
        self.last_fps_time = time.time()
        self.status_message = status_msg
        self.update()

    def update_frame(self, image: QImage) -> None:
        self.current_frame = image
        self.fps_counter += 1
        now = time.time()
        if now - self.last_fps_time >= 1.0:
            self.current_fps = int(self.fps_counter / max(0.1, now - self.last_fps_time))
            self.fps_counter = 0
            self.last_fps_time = now
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#05070c"))

        if not self.current_frame or self.current_frame.isNull():
            painter.setPen(QColor("#f4f7ff"))
            painter.setFont(QFont("Segoe UI", 14, QFont.Bold))
            painter.drawText(
                self.rect().adjusted(0, -16, 0, -16),
                Qt.AlignCenter,
                self.status_message,
            )
            painter.setPen(QColor("#94a3b8"))
            painter.setFont(QFont("Segoe UI", 11))
            painter.drawText(
                self.rect().adjusted(0, 18, 0, 18),
                Qt.AlignCenter,
                "Waiting for the first video frame…",
            )
            painter.end()
            return

        fw = self.current_frame.width()
        fh = self.current_frame.height()
        ww = self.width()
        wh = self.height()

        if self.view_mode == "fit":
            scale = min(ww / max(1, fw), wh / max(1, fh))
            dw = int(fw * scale)
            dh = int(fh * scale)
            dx = (ww - dw) // 2
            dy = (wh - dh) // 2
            self.target_rect = QRect(dx, dy, dw, dh)
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(self.target_rect, self.current_frame)
        else:
            max_pan_x = max(0, (fw - ww) // 2 + 24)
            max_pan_y = max(0, (fh - wh) // 2 + 24)
            px = max(-max_pan_x, min(max_pan_x, self.pan_offset.x())) if fw > ww else 0
            py = max(-max_pan_y, min(max_pan_y, self.pan_offset.y())) if fh > wh else 0
            self.pan_offset = QPoint(px, py)
            dx = ((ww - fw) // 2) + px
            dy = ((wh - fh) // 2) + py
            self.target_rect = QRect(dx, dy, fw, fh)
            painter.drawImage(self.target_rect, self.current_frame)
        painter.end()

    def normalize_coords(self, pos: QPoint) -> Optional[tuple]:
        if self.target_rect.isEmpty():
            return None
        rx = pos.x() - self.target_rect.x()
        ry = pos.y() - self.target_rect.y()
        rw = self.target_rect.width()
        rh = self.target_rect.height()
        if rw <= 0 or rh <= 0:
            return None
        return (max(0.0, min(1.0, rx / rw)), max(0.0, min(1.0, ry / rh)))

    def mouseMoveEvent(self, event):
        if self._pan_drag_active and self.view_mode == "orig":
            delta = event.pos() - self._pan_last_pos
            self._pan_last_pos = event.pos()
            self.pan_offset += delta
            self.update()
            return
        if not self.is_control_enabled:
            return
        coords = self.normalize_coords(event.pos())
        if coords:
            BRIDGE.sig_input_event.emit({"type": "mouse_move", "x": coords[0], "y": coords[1]})

    def mousePressEvent(self, event):
        self.setFocus()
        if self.view_mode == "orig" and (
            event.button() == Qt.MidButton or (event.button() == Qt.LeftButton and (event.modifiers() & Qt.ShiftModifier))
        ):
            self._pan_drag_active = True
            self._pan_last_pos = event.pos()
            self.setCursor(QCursor(Qt.ClosedHandCursor))
            return
        if not self.is_control_enabled:
            return
        coords = self.normalize_coords(event.pos())
        if coords:
            btn_map = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MidButton: "middle"}
            BRIDGE.sig_input_event.emit({
                "type": "mouse_down",
                "button": btn_map.get(event.button(), "left"),
                "x": coords[0],
                "y": coords[1],
            })

    def mouseReleaseEvent(self, event):
        if self._pan_drag_active:
            self._pan_drag_active = False
            self.unsetCursor()
            return
        if not self.is_control_enabled:
            return
        coords = self.normalize_coords(event.pos())
        if coords:
            btn_map = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MidButton: "middle"}
            BRIDGE.sig_input_event.emit({
                "type": "mouse_up",
                "button": btn_map.get(event.button(), "left"),
                "x": coords[0],
                "y": coords[1],
            })

    def wheelEvent(self, event):
        if not self.is_control_enabled:
            return
        delta = event.angleDelta().y()
        if delta != 0:
            BRIDGE.sig_input_event.emit({"type": "mouse_scroll", "delta": 1 if delta > 0 else -1})

    def keyPressEvent(self, event):
        if not self.is_control_enabled or event.isAutoRepeat():
            return
        key_name = self.map_qt_key_to_name(event.key(), event.text())
        if key_name:
            BRIDGE.sig_input_event.emit({"type": "key_down", "key": key_name, "code": key_name})
        if (event.modifiers() & Qt.ControlModifier) and event.key() in (Qt.Key_C, Qt.Key_X):
            if getattr(self.window(), "auto_clipboard_sync", True):
                QTimer.singleShot(160, lambda: BRIDGE.sig_input_event.emit({"type": "clipboard_get"}))

    def keyReleaseEvent(self, event):
        if not self.is_control_enabled or event.isAutoRepeat():
            return
        key_name = self.map_qt_key_to_name(event.key(), event.text())
        if key_name:
            BRIDGE.sig_input_event.emit({"type": "key_up", "key": key_name, "code": key_name})

    @staticmethod
    def map_qt_key_to_name(qt_key: int, text: str) -> str:
        mapping = {
            Qt.Key_Return: "enter",
            Qt.Key_Enter: "enter",
            Qt.Key_Backspace: "backspace",
            Qt.Key_Tab: "tab",
            Qt.Key_Escape: "esc",
            Qt.Key_Control: "ctrl",
            Qt.Key_Shift: "shift",
            Qt.Key_Alt: "alt",
            Qt.Key_Meta: "win",
            Qt.Key_Up: "up",
            Qt.Key_Down: "down",
            Qt.Key_Left: "left",
            Qt.Key_Right: "right",
            Qt.Key_Delete: "delete",
            Qt.Key_Home: "home",
            Qt.Key_End: "end",
            Qt.Key_PageUp: "pageup",
            Qt.Key_PageDown: "pagedown",
            Qt.Key_CapsLock: "capslock",
            Qt.Key_Insert: "insert",
            Qt.Key_Print: "printscreen",
            Qt.Key_NumLock: "numlock",
            Qt.Key_Space: "space",
            Qt.Key_F1: "f1", Qt.Key_F2: "f2", Qt.Key_F3: "f3", Qt.Key_F4: "f4",
            Qt.Key_F5: "f5", Qt.Key_F6: "f6", Qt.Key_F7: "f7", Qt.Key_F8: "f8",
            Qt.Key_F9: "f9", Qt.Key_F10: "f10", Qt.Key_F11: "f11", Qt.Key_F12: "f12",
        }
        if qt_key in mapping:
            return mapping[qt_key]
        if text and len(text) == 1 and text.isprintable():
            return text.lower()
        return ""


# ============================================================================
# MAIN COMMAND-CENTER WINDOW
# ============================================================================
class DesklineMainWindow(QMainWindow):
    """Home, devices, sharing, settings and live sessions in a single window."""

    PAGE_CONNECT = 0
    PAGE_DEVICES = 1
    PAGE_MOBILE = 2
    PAGE_SETTINGS = 3
    PAGE_SESSION = 4
    PAGE_HOST_CONNECTED = 5

    def __init__(self):
        super().__init__()
        self.setObjectName("mainWindow")
        self.setWindowTitle("Deskline – Remote desktop")
        self.resize(1140, 740)
        self.setMinimumSize(900, 600)
        self.setWindowIcon(create_anydesk_icon(64))

        # Core live state
        self.raw_id: str = ""
        self.current_id: str = "Waiting for ID…"
        self.lan_ip: str = ""
        self.lan_urls: List[str] = []
        self.port: int = 8088
        self.host_os: str = "Windows"
        self.active_wan_url: str = ""
        self.wan_state: str = "connecting"
        self.approval_mode: bool = True      # Default ON per specification
        self.pin_required: bool = False
        self.firewall_allowed: Optional[bool] = None

        # Private Share Link state
        self.invite_url: str = ""
        self.invite_url_wan: str = ""
        self.invite_url_lan: str = ""
        self.invite_active: Optional[bool] = None
        self.invite_single_use: bool = False
        self.invite_require_approval: bool = False
        self.invite_expiry_seconds: int = 0
        self.invite_expired: bool = False
        self.invite_expires_at: Optional[float] = None
        self.invite_status_override: str = ""

        # Live gaming / stream telemetry state
        self.capture_backend: str = "--"
        self.video_codec: str = "--"
        self.server_fps: int = 0
        self.current_rtt_ms: Optional[int] = None
        self.foreground_game: str = ""
        self.foreground_category: str = "desktop"
        self.stream_mode: str = "gaming"
        self.stream_resolution: str = "native"
        self.auto_scale_resolution: bool = False
        self.stream_target_fps: int = 60
        self.stream_bitrate_mbps: int = 25
        self.stream_codec: str = "auto"
        self.output_resolution: str = "--"
        self.capture_ms: float = 0.0
        self.encode_ms: float = 0.0
        self.effective_bitrate_mbps: float = 0.0
        self.transport_mode: str = "p2p_auto"
        self.congestion_state: str = "optimal"
        self.active_bitrate_mbps: int = 25
        self.is_admin: bool = False
        self.input_privilege: str = "STANDARD"
        self.input_blocked: bool = False
        self.blocked_process: str = ""
        self.idd_installed: bool = False
        self.display_mode_overridden: bool = False
        self.active_display_mode: str = "1920x1080 @ 60Hz"
        self.audio_muted: bool = False
        self.audio_available: bool = True
        self.audio_device: str = ""

        self.is_session_active: bool = False
        self._active_page: int = self.PAGE_CONNECT
        self._device_filter: str = "all"     # "all" | "lan" | "recent"
        self._pin_visible: bool = False
        self._settings_pin_visible: bool = False
        self._hud_collapsed: bool = False
        self._live_peers: List[dict] = []
        self._recent_peers: List[dict] = load_recent_peers()
        self._search_query: str = ""
        self._last_grid_cols: int = 3
        self._syncing_quality: bool = False
        self._syncing_stream_config: bool = False
        self._syncing_invite_config: bool = False
        self.auto_clipboard_sync: bool = True
        self._last_remote_clipboard_text: str = ""
        self._approval_dialogs: Dict[str, QMessageBox] = {}
        self._last_rendered_lan_urls: Optional[List[str]] = None
        self._last_sec_sig: Optional[tuple] = None
        self._last_conn_sig: Optional[tuple] = None
        self._last_invite_sig: Optional[tuple] = None
        self._last_telemetry_sig: Optional[tuple] = None
        self._last_display_sig: Optional[tuple] = None
        self._invite_views: List[dict] = []
        self._active_sessions: List[dict] = []
        self._last_sessions_sig: Optional[tuple] = None
        self._session_duration_labels: Dict[str, Tuple[QLabel, float]] = {}
        self._extra_duration_labels: List[Tuple[QLabel, float]] = []
        self._prev_incoming_ids: Set[str] = set()
        self._host_page_dismissed: bool = False
        self._outgoing_session_started_mono: float = 0.0
        self.session_tick_timer = QTimer(self)
        self.session_tick_timer.setInterval(1000)
        self.session_tick_timer.timeout.connect(self._tick_active_session_durations)

        self.init_ui()
        self.render_quick_connect_strip()
        self.init_shortcuts()
        self.init_tray()
        self.connect_signals()
        self._refresh_security_indicators()
        self._refresh_connectivity_views()
        self._refresh_invite_views()
        self._refresh_telemetry_views()
        self._refresh_display_views()
        self._refresh_active_sessions_ui([])

    # ------------------------------------------------------------------
    # UI CONSTRUCTION
    # ------------------------------------------------------------------
    def init_ui(self):
        central = QWidget(self)
        central.setObjectName("centralWidget")
        self.setCentralWidget(central)
        self.setStyleSheet(ANYDESK_STYLE)

        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Brand, active sessions and host status
        self.top_bar = self._build_top_bar()
        root.addWidget(self.top_bar)

        # 2. Body Row: Slim Icon Left Rail (84px) + Main Pane (Stack + Docked Bottom Telemetry Bar)
        body_row = QHBoxLayout()
        body_row.setContentsMargins(0, 0, 0, 0)
        body_row.setSpacing(0)

        self.nav_rail = self._build_nav_rail()
        body_row.addWidget(self.nav_rail)

        self.main_pane = QWidget()
        self.main_pane.setObjectName("mainPane")
        main_layout = QVBoxLayout(self.main_pane)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.stack = QStackedWidget()
        self.stack.setObjectName("pageStack")
        main_layout.addWidget(self.stack, stretch=1)

        self.bottom_telem_bar = self._build_bottom_telem_bar()
        main_layout.addWidget(self.bottom_telem_bar)

        self.page_connect = self._build_page_connect()
        self.page_devices = self._build_page_devices()
        self.page_mobile = self._build_page_mobile()
        self.page_settings = self._build_page_settings()
        self.page_session = self._build_page_session()
        self.page_host_connected = self._build_page_host_connected()

        self.stack.addWidget(self.page_connect)
        self.stack.addWidget(self.page_devices)
        self.stack.addWidget(self.page_mobile)
        self.stack.addWidget(self.page_settings)
        self.stack.addWidget(self.page_session)
        self.stack.addWidget(self.page_host_connected)

        body_row.addWidget(self.main_pane, stretch=1)
        root.addLayout(body_row, stretch=1)

        # Floating Toast Overlay
        self.toast = ToastOverlay(central)

        self.navigate_to(self.PAGE_CONNECT)

    def _build_nav_rail(self) -> QFrame:
        rail = QFrame()
        rail.setObjectName("navRail")
        rail.setFixedWidth(84)

        layout = QVBoxLayout(rail)
        layout.setContentsMargins(6, 14, 6, 14)
        layout.setSpacing(6)

        # 4 Slim Icon-Above-Label Navigation Items (Mockup 1)
        self.nav_buttons: Dict[int, QToolButton] = {}
        nav_specs = [
            (self.PAGE_CONNECT, "Home", "connect"),
            (self.PAGE_DEVICES, "Devices", "devices"),
            (self.PAGE_MOBILE, "Mobile", "mobile"),
            (self.PAGE_SETTINGS, "Settings", "settings"),
        ]
        for page_idx, label, icon_kind in nav_specs:
            btn = QToolButton()
            btn.setObjectName("navBtn")
            btn.setText(label)
            btn.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            btn.setIcon(create_nav_icon(icon_kind, "#b6c6dc", 20))
            btn.setIconSize(QPixmap(20, 20).size())
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.setProperty("active", page_idx == self.PAGE_CONNECT)
            btn.setCursor(QCursor(Qt.PointingHandCursor))
            btn.clicked.connect(lambda checked=False, idx=page_idx: self.navigate_to(idx))
            layout.addWidget(btn)
            self.nav_buttons[page_idx] = btn

        layout.addStretch()
        return rail

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topBar")
        bar.setFixedHeight(62)

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(20, 0, 16, 0)
        layout.setSpacing(9)

        # Brand Left: Diamond mark + Deskline wordmark
        logo = QLabel()
        logo.setPixmap(create_anydesk_icon(32).pixmap(32, 32))
        layout.addWidget(logo)

        lbl_brand = QLabel("Deskline")
        lbl_brand.setObjectName("brandWordmark")
        layout.addWidget(lbl_brand)

        self.lbl_page_title = QLabel("Connect")
        self.lbl_page_title.setObjectName("pageTitleLabel")
        self.lbl_page_title.setVisible(False)
        layout.addWidget(self.lbl_page_title)

        layout.addStretch()

        # Center Segmented Workspace Switcher (Home | Connected | Session)
        seg_wrap = QFrame()
        seg_wrap.setObjectName("topSegWrap")
        seg_lay = QHBoxLayout(seg_wrap)
        seg_lay.setContentsMargins(3, 3, 3, 3)
        seg_lay.setSpacing(3)

        self.tab_home = QPushButton("Home")
        self.tab_home.setObjectName("topSegBtn")
        self.tab_home.setProperty("active", True)
        self.tab_home.setCursor(QCursor(Qt.PointingHandCursor))
        self.tab_home.clicked.connect(lambda: self.navigate_to(self.PAGE_CONNECT))
        seg_lay.addWidget(self.tab_home)

        self.host_tab_wrap = QWidget()
        ht_layout = QHBoxLayout(self.host_tab_wrap)
        ht_layout.setContentsMargins(0, 0, 0, 0)
        ht_layout.setSpacing(3)

        self.tab_host_session = QPushButton("● Connected")
        self.tab_host_session.setObjectName("hostTabBtn")
        self.tab_host_session.setProperty("active", False)
        self.tab_host_session.setCursor(QCursor(Qt.PointingHandCursor))
        self.tab_host_session.clicked.connect(lambda: self.navigate_to(self.PAGE_HOST_CONNECTED))
        ht_layout.addWidget(self.tab_host_session)

        self.tab_host_close = QPushButton("✕")
        self.tab_host_close.setObjectName("sessionTabClose")
        self.tab_host_close.setToolTip("Disconnect all incoming viewers")
        self.tab_host_close.setCursor(QCursor(Qt.PointingHandCursor))
        self.tab_host_close.clicked.connect(lambda: self._on_disconnect_session("all", disconnect_all=True))
        ht_layout.addWidget(self.tab_host_close)

        self.host_tab_wrap.setVisible(False)
        seg_lay.addWidget(self.host_tab_wrap)

        self.session_tab_wrap = QWidget()
        st_layout = QHBoxLayout(self.session_tab_wrap)
        st_layout.setContentsMargins(0, 0, 0, 0)
        st_layout.setSpacing(3)

        self.tab_session = QPushButton("Session: Remote")
        self.tab_session.setObjectName("sessionTabBtn")
        self.tab_session.setProperty("active", False)
        self.tab_session.setCursor(QCursor(Qt.PointingHandCursor))
        self.tab_session.clicked.connect(lambda: self.navigate_to(self.PAGE_SESSION))
        st_layout.addWidget(self.tab_session)

        self.tab_session_close = QPushButton("✕")
        self.tab_session_close.setObjectName("sessionTabClose")
        self.tab_session_close.setToolTip("Disconnect active session")
        self.tab_session_close.setCursor(QCursor(Qt.PointingHandCursor))
        self.tab_session_close.clicked.connect(self.end_session)
        st_layout.addWidget(self.tab_session_close)

        self.session_tab_wrap.setVisible(False)
        seg_lay.addWidget(self.session_tab_wrap)

        self.workspace_tabs = seg_wrap
        seg_wrap.setVisible(False)
        seg_wrap.setFixedHeight(40)
        layout.addWidget(seg_wrap)

        layout.addStretch()

        # Right Status Pills (Admin | Approval: ON | ● Global Online)
        self.privilege_chip = QPushButton("Run as admin")
        self.privilege_chip.setObjectName("privilegeChip")
        self.privilege_chip.setProperty("admin", False)
        self.privilege_chip.setCursor(QCursor(Qt.PointingHandCursor))
        self.privilege_chip.setToolTip(
            "Relaunch as Administrator so mobile touch & scancodes work inside Task Manager, elevated games, and restricted Windows apps"
        )
        self.privilege_chip.clicked.connect(self._on_privilege_chip_clicked)
        layout.addWidget(self.privilege_chip)

        self.security_chip = QPushButton("Approval: ON")
        self.security_chip.setObjectName("securityChip")
        self.security_chip.setProperty("secure", True)
        self.security_chip.setCursor(QCursor(Qt.PointingHandCursor))
        self.security_chip.setToolTip("Click to configure Host Approval & Session PIN")
        self.security_chip.clicked.connect(lambda: self.navigate_to(self.PAGE_SETTINGS))
        layout.addWidget(self.security_chip)

        self.rail_global_pill = QPushButton("⟳ Connecting...")
        self.rail_global_pill.setObjectName("railGlobalPill")
        self.rail_global_pill.setProperty("online", False)
        self.rail_global_pill.setCursor(QCursor(Qt.PointingHandCursor))
        self.rail_global_pill.setToolTip("Always-On Internet tunnel Status (click to view Settings)")
        self.rail_global_pill.clicked.connect(lambda: self.navigate_to(self.PAGE_SETTINGS))
        layout.addWidget(self.rail_global_pill)

        return bar

    def _build_bottom_telem_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("telemBar")
        bar.setFixedHeight(34)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(20, 0, 20, 0)
        lay.setSpacing(12)

        self.cmd_capture_chip = QLabel("DXGI")
        self.cmd_capture_chip.setObjectName("telemStatText")
        lay.addWidget(self.cmd_capture_chip)

        lay.addStretch()

        self.cmd_codec_chip = QLabel("--")
        self.cmd_codec_chip.setObjectName("telemStatText")
        lay.addWidget(self.cmd_codec_chip)

        lay.addStretch()

        self.cmd_res_chip = QLabel("Native · 60 FPS")
        self.cmd_res_chip.setObjectName("telemStatText")
        lay.addWidget(self.cmd_res_chip)

        lay.addStretch()

        self.cmd_rtt_chip = QLabel("-- ms")
        self.cmd_rtt_chip.setObjectName("telemStatText")
        lay.addWidget(self.cmd_rtt_chip)

        lay.addStretch()

        self.btn_host_audio_toggle = QPushButton("WASAPI Audio: ON")
        self.btn_host_audio_toggle.setObjectName("telemAudioBtn")
        self.btn_host_audio_toggle.setCheckable(True)
        self.btn_host_audio_toggle.setChecked(False)
        self.btn_host_audio_toggle.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_host_audio_toggle.setToolTip("Mute or unmute system audio streamed from this PC")
        self.btn_host_audio_toggle.clicked.connect(self._on_host_audio_toggle_clicked)
        lay.addWidget(self.btn_host_audio_toggle)

        # Hidden secondary holders so telemetry updates remain cleanly backwards-compatible
        self.cmd_fps_chip = QLabel("0 FPS")
        self.cmd_fps_chip.setVisible(False)
        self.cmd_encode_chip = QLabel("Enc: -- ms")
        self.cmd_encode_chip.setVisible(False)
        self.cmd_bitrate_chip = QLabel("-- Mbps")
        self.cmd_bitrate_chip.setVisible(False)
        self.cmd_profile_chip = QLabel("Gaming 60Hz")
        self.cmd_profile_chip.setVisible(False)
        self.cmd_game_badge = QLabel("Desktop")
        self.cmd_game_badge.setVisible(False)

        return bar

    def _wrap_scroll(self, content: QWidget) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setObjectName("pageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        content.setMaximumWidth(1240)
        scroll.setWidget(content)
        return scroll

    def _create_private_share_panel(self, compact: bool = False) -> QFrame:
        """Build a clean Private Share Link panel (borderless inline mode on Home, boxed elsewhere)."""
        panel = QFrame()
        panel.setObjectName("shareInline" if compact else "insetPanel")
        if compact:
            panel.setStyleSheet("QFrame#shareInline { background: transparent; border: none; }")
        panel.setMinimumWidth(0)
        p_lay = QVBoxLayout(panel)
        p_lay.setContentsMargins(0, 0, 0, 0) if compact else p_lay.setContentsMargins(10, 9, 10, 9)
        p_lay.setSpacing(6 if compact else 7)

        head = QHBoxLayout()
        head.setSpacing(6)
        lbl_title = QLabel("Invite link")
        lbl_title.setObjectName("sectionSub")
        head.addWidget(lbl_title)
        head.addStretch()

        badge = QLabel("Active")
        badge.setObjectName("pillOnline")
        head.addWidget(badge)
        p_lay.addLayout(head)

        url_box = QLineEdit("Waiting for an address…")
        url_box.setObjectName("monoUrlBox")
        url_box.setReadOnly(True)
        url_box.setMinimumWidth(0)

        btn_copy = QPushButton("Copy")
        btn_copy.setObjectName("btnCompact" if compact else "btnSecondary")
        btn_copy.setCursor(QCursor(Qt.PointingHandCursor))
        btn_copy.clicked.connect(self.copy_invite_url)

        btn_regen = QPushButton("New link")
        btn_regen.setObjectName("btnCompact" if compact else "btnSecondary")
        btn_regen.setCursor(QCursor(Qt.PointingHandCursor))
        btn_regen.clicked.connect(self._on_invite_regenerate)

        btn_revoke = QPushButton("Turn off link")
        btn_revoke.setObjectName("btnCompactDanger" if compact else "btnDangerGhost")
        btn_revoke.setCursor(QCursor(Qt.PointingHandCursor))
        btn_revoke.clicked.connect(self._on_invite_revoke)

        if compact:
            p_lay.addWidget(url_box)
            act_row = QHBoxLayout()
            act_row.setSpacing(5)
            act_row.addWidget(btn_copy)
            act_row.addWidget(btn_regen)
            act_row.addWidget(btn_revoke)
            act_row.addStretch()
            p_lay.addLayout(act_row)
        else:
            url_row = QHBoxLayout()
            url_row.setSpacing(6)
            url_row.addWidget(url_box, stretch=1)
            url_row.addWidget(btn_copy)
            p_lay.addLayout(url_row)
            act_row = QHBoxLayout()
            act_row.setSpacing(6)
            act_row.addWidget(btn_regen)
            act_row.addWidget(btn_revoke)
            act_row.addStretch()
            p_lay.addLayout(act_row)

        self._invite_views.append({
            "badge": badge,
            "url_box": url_box,
            "btn_copy": btn_copy,
            "btn_regen": btn_regen,
            "btn_revoke": btn_revoke,
        })
        return panel

    def _create_compact_recent_row(self, dev: dict) -> QFrame:
        row = QFrame()
        row.setObjectName("flatRow")
        row.setMinimumWidth(0)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 6, 0, 8)
        lay.setSpacing(10)

        dot = QLabel("●")
        is_lan = (dev.get("source") != "Recent")
        dot.setStyleSheet(f"color: {'#43d4a4' if is_lan else '#98aac6'}; font-size: 9px;")
        lay.addWidget(dot)

        info = QVBoxLayout()
        info.setSpacing(1)
        name_lbl = QLabel(str(dev.get("name") or "Remote PC"))
        name_lbl.setTextFormat(Qt.PlainText)
        name_lbl.setWordWrap(True)
        name_lbl.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 600;")
        info.addWidget(name_lbl)

        raw_sub = str(dev.get("formatted_id") or format_desk_id(dev.get("id", "")) or dev.get("ip", ""))
        id_lbl = QLabel(raw_sub)
        id_lbl.setStyleSheet("color: #98aac6; font-size: 11px; font-family: Consolas, monospace;")
        info.addWidget(id_lbl)
        lay.addLayout(info, stretch=1)

        target_val = str(dev.get("id") or dev.get("ip") or "")
        btn_conn = QPushButton("Connect")
        btn_conn.setObjectName("btnCompact")
        btn_conn.setCursor(QCursor(Qt.PointingHandCursor))
        btn_conn.clicked.connect(lambda checked=False, t=target_val: BRIDGE.sig_connect_requested.emit(t, ""))
        lay.addWidget(btn_conn)
        return row

    # ------------------------------------------------------------------
    # HOME
    # ------------------------------------------------------------------
    def _build_connection_banner(self) -> QFrame:
        banner = QFrame()
        banner.setObjectName("connectBanner")
        content = QHBoxLayout(banner)
        content.setContentsMargins(26, 12, 22, 12)
        content.setSpacing(16)
        form = QVBoxLayout()
        form.setSpacing(5)
        form.addStretch()

        heading = QLabel("Connect to a computer")
        heading.setObjectName("connectTitle")
        form.addWidget(heading)
        caption = QLabel("Enter the Desk ID or network address of the remote computer.")
        caption.setObjectName("connectCaption")
        caption.setWordWrap(True)
        form.addWidget(caption)
        form.addSpacing(4)

        fields = QHBoxLayout()
        fields.setSpacing(10)
        self.input_remote_id = QLineEdit()
        self.input_remote_id.setObjectName("inputRemoteId")
        self.input_remote_id.setAccessibleName("Desk ID or address")
        self.input_remote_id.setPlaceholderText("Desk ID or address")
        self.input_remote_id.setClearButtonEnabled(True)
        self.input_remote_id.addAction(create_nav_icon("connect", "#a9bfdf", 18), QLineEdit.LeadingPosition)
        self.input_remote_id.textChanged.connect(self.format_remote_input)
        self.input_remote_id.returnPressed.connect(self.handle_connect_click)
        fields.addWidget(self.input_remote_id, stretch=1)

        self.btn_connect = QPushButton("Connect")
        self.btn_connect.setObjectName("btnPrimary")
        self.btn_connect.setMinimumWidth(112)
        self.btn_connect.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_connect.clicked.connect(self.handle_connect_click)
        fields.addWidget(self.btn_connect)
        form.addLayout(fields)

        self.pin_disclosure = QToolButton()
        self.pin_disclosure.setObjectName("pinDisclosure")
        self.pin_disclosure.setText("Use an access PIN")
        self.pin_disclosure.setCheckable(True)
        self.pin_disclosure.setArrowType(Qt.RightArrow)
        self.pin_disclosure.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.pin_disclosure.setCursor(QCursor(Qt.PointingHandCursor))
        self.pin_disclosure.toggled.connect(self._show_connection_pin)
        form.addWidget(self.pin_disclosure, alignment=Qt.AlignLeft)

        self.input_pin = QLineEdit()
        self.input_pin.setObjectName("inputField")
        self.input_pin.setEchoMode(QLineEdit.Password)
        self.input_pin.setAccessibleName("Remote access PIN")
        self.input_pin.setPlaceholderText("Access PIN")
        self.act_toggle_pin = QAction(create_eye_icon(False), "Show or hide PIN", self.input_pin)
        self.act_toggle_pin.triggered.connect(self.toggle_pin_visibility)
        self.input_pin.addAction(self.act_toggle_pin, QLineEdit.TrailingPosition)
        self.input_pin.returnPressed.connect(self.handle_connect_click)
        self.input_pin.hide()
        form.addWidget(self.input_pin)
        form.addStretch()
        content.addLayout(form, stretch=1)

        # Qt 5's SVG renderer lacks pattern and clip path support. Use the
        # high-resolution export of the web artwork in the native window.
        self._connection_art = QPixmap(_icon_path("remote.png"))
        self._art_label = QLabel()
        self._art_label.setAlignment(Qt.AlignCenter)
        if not self._connection_art.isNull():
            content.addWidget(self._art_label)
        return banner

    def _show_connection_pin(self, expanded: bool) -> None:
        self.pin_disclosure.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.input_pin.setVisible(expanded)
        if expanded:
            self.input_pin.setFocus()
        else:
            self.input_pin.clear()
            if self._pin_visible:
                self.toggle_pin_visibility()

    def _build_page_connect(self) -> QScrollArea:
        container = QWidget()
        container.setObjectName("scrollContent")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(16)
        banner = self._build_connection_banner()
        layout.addWidget(banner)

        grid = QGridLayout()
        grid.setSpacing(16)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(0, 1)

        # Host identity and share controls
        card_share = QFrame()
        card_share.setObjectName("commandCard")
        card_share.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        share_lay = QVBoxLayout(card_share)
        share_lay.setContentsMargins(22, 18, 22, 18)
        share_lay.setSpacing(10)
        share_head = QHBoxLayout()
        lbl_share = QLabel("Share this computer")
        lbl_share.setObjectName("cardHeading")
        share_head.addWidget(lbl_share)
        share_head.addStretch()
        access = QPushButton("Access settings")
        access.setObjectName("btnCompact")
        access.setCursor(QCursor(Qt.PointingHandCursor))
        access.clicked.connect(lambda: self.navigate_to(self.PAGE_SETTINGS))
        share_head.addWidget(access)
        share_lay.addLayout(share_head)
        share_lay.addStretch(1)

        identity = QHBoxLayout()
        identity.setSpacing(14)
        id_column = QVBoxLayout()
        id_column.setSpacing(6)
        id_label = QLabel("Your Desk ID")
        id_label.setObjectName("sectionSub")
        id_column.addWidget(id_label)

        self.lbl_address = QLabel(self.current_id)
        self.lbl_address.setObjectName("deskIdValue")
        self.lbl_address.setTextInteractionFlags(Qt.TextSelectableByMouse)
        id_column.addWidget(self.lbl_address)
        self.btn_copy = QPushButton("Copy ID")
        self.btn_copy.setObjectName("btnCompact")
        self.btn_copy.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_copy.setEnabled(bool(self.raw_id))
        self.btn_copy.clicked.connect(self.copy_address)
        id_column.addWidget(self.btn_copy, alignment=Qt.AlignLeft)
        identity.addLayout(id_column, stretch=1)
        self.connect_qr = IsoQrWidget("", size=106, clickable=True, parent=card_share)
        self.connect_qr.setToolTip("Scan to connect or select to enlarge")
        self.connect_qr.clicked.connect(self.show_qr_dialog)
        identity.addWidget(self.connect_qr)
        share_lay.addLayout(identity)
        share_lay.addStretch(1)

        divider = QFrame()
        divider.setObjectName("shareLine")
        share_lay.addWidget(divider)
        self.connect_invite_panel = self._create_private_share_panel(compact=True)
        share_lay.addWidget(self.connect_invite_panel)
        self.invite_access_hint = QLabel()
        self.invite_access_hint.setObjectName("accessHint")
        self.invite_access_hint.setWordWrap(True)
        share_lay.addWidget(self.invite_access_hint)
        grid.addWidget(card_share, 0, 0, 2, 1)

        # Nearby and recent computers

        strip_card = QFrame()
        strip_card.setObjectName("commandCard")
        strip_card.setMinimumWidth(0)
        strip_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        strip_lay = QVBoxLayout(strip_card)
        strip_lay.setContentsMargins(22, 18, 22, 18)
        strip_lay.setSpacing(10)

        strip_head = QHBoxLayout()
        lbl_strip = QLabel("Nearby and recent")
        lbl_strip.setObjectName("cardHeading")
        strip_head.addWidget(lbl_strip)
        strip_head.addStretch()

        self.lbl_quick_count = QLabel("UDP :8766")
        self.lbl_quick_count.setObjectName("pillNeutral")
        self.lbl_quick_count.setVisible(False)
        btn_all_devices = QPushButton("All devices →")
        btn_all_devices.setObjectName("btnCompact")
        btn_all_devices.setCursor(QCursor(Qt.PointingHandCursor))
        btn_all_devices.clicked.connect(lambda: self.navigate_to(self.PAGE_DEVICES))
        strip_head.addWidget(btn_all_devices)
        strip_lay.addLayout(strip_head)

        self.quick_strip_host = QWidget()
        self.quick_strip_grid = QGridLayout(self.quick_strip_host)
        self.quick_strip_grid.setContentsMargins(0, 0, 0, 0)
        self.quick_strip_grid.setSpacing(4)
        strip_lay.addWidget(self.quick_strip_host)
        strip_lay.addStretch()

        grid.addWidget(strip_card, 0, 1)

        # Incoming devices
        self.active_sessions_card = QFrame()
        self.active_sessions_card.setObjectName("commandCard")
        self.active_sessions_card.setMinimumWidth(0)
        self.active_sessions_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        as_lay = QVBoxLayout(self.active_sessions_card)
        as_lay.setContentsMargins(22, 18, 22, 18)
        as_lay.setSpacing(10)

        as_head = QHBoxLayout()
        as_head.setSpacing(8)
        lbl_as = QLabel("Connected devices")
        lbl_as.setObjectName("cardHeading")
        as_head.addWidget(lbl_as)

        self.lbl_active_sessions_pill = QLabel("0 Active")
        self.lbl_active_sessions_pill.setObjectName("pillNeutral")
        as_head.addWidget(self.lbl_active_sessions_pill)
        as_head.addStretch()

        self.btn_disconnect_all = QPushButton("Disconnect All")
        self.btn_disconnect_all.setObjectName("btnCompactDanger")
        self.btn_disconnect_all.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_disconnect_all.setVisible(False)
        self.btn_disconnect_all.clicked.connect(lambda: self._on_disconnect_session("all", disconnect_all=True))
        as_head.addWidget(self.btn_disconnect_all)
        as_lay.addLayout(as_head)

        self.active_sessions_host = QWidget()
        self.active_sessions_body = QVBoxLayout(self.active_sessions_host)
        self.active_sessions_body.setContentsMargins(0, 0, 0, 0)
        self.active_sessions_body.setSpacing(6)
        as_lay.addWidget(self.active_sessions_host)
        as_lay.addStretch()

        grid.addWidget(self.active_sessions_card, 1, 1)

        layout.addLayout(grid, stretch=1)
        # Extra height belongs below the cards. The spacer can shrink to zero
        # when a PIN field or additional incoming devices need that space.
        self._home_footer = QSpacerItem(0, 0)
        layout.addSpacerItem(self._home_footer)
        self._home_layout = layout
        self._home_grid = grid
        self._home_cards = (share_lay, strip_lay, as_lay)
        self._banner_layout = banner.layout()
        self._compact_home = None
        self._fit_home_height()
        return self._wrap_scroll(container)

    def _fit_home_height(self) -> None:
        """Leave room for both cards on short laptop displays."""
        footer = max(0, self.height() - 820)
        if footer != self._home_footer.sizeHint().height():
            self._home_footer.changeSize(0, footer, QSizePolicy.Minimum, QSizePolicy.Maximum)
            self._home_layout.invalidate()
        compact = self.height() < 690
        if self._compact_home == compact:
            return
        self._compact_home = compact
        gap = 10 if compact else 16
        side, inset = (16, 10) if compact else (22, 18)
        if not self._connection_art.isNull():
            scale = self.devicePixelRatioF()
            width = 268 if compact else 304
            art = self._connection_art.scaledToWidth(round(width * scale), Qt.SmoothTransformation)
            art.setDevicePixelRatio(scale)
            self._art_label.setPixmap(art)
        self._home_layout.setContentsMargins(side, inset, side, inset)
        self._home_layout.setSpacing(gap)
        self._home_grid.setSpacing(gap)
        self._banner_layout.setContentsMargins(side + 4, 6 if compact else 12, side, 6 if compact else 12)
        for layout in self._home_cards:
            layout.setContentsMargins(side, inset, side, inset)
            layout.setSpacing(5 if compact else 10)

    # ------------------------------------------------------------------
    # PAGE 2: DEVICES (UDP LAN + RECENT PEERS GRID)
    # ------------------------------------------------------------------
    def _build_page_devices(self) -> QScrollArea:
        container = QWidget()
        container.setObjectName("scrollContent")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(14)

        # Toolbar Header Card
        header_card = QFrame()
        header_card.setObjectName("commandCard")
        header_card.setMinimumWidth(0)
        header_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        hc_lay = QHBoxLayout(header_card)
        hc_lay.setContentsMargins(14, 10, 14, 10)
        hc_lay.setSpacing(6)

        self.btn_filter_all = QPushButton("All")
        self.btn_filter_lan = QPushButton("LAN")
        self.btn_filter_recent = QPushButton("Recent")
        for key, btn in (("all", self.btn_filter_all), ("lan", self.btn_filter_lan), ("recent", self.btn_filter_recent)):
            btn.setObjectName("btnFilterTab")
            btn.setProperty("active", key == "all")
            btn.setCursor(QCursor(Qt.PointingHandCursor))
            btn.clicked.connect(lambda checked, k=key: self._set_device_filter(k))
            hc_lay.addWidget(btn)

        self.lbl_peer_count = QLabel("0 Online")
        self.lbl_peer_count.setObjectName("pillOnline")
        hc_lay.addWidget(self.lbl_peer_count)

        hc_lay.addStretch()

        self.header_search = QLineEdit()
        self.header_search.setObjectName("headerSearch")
        self.header_search.setPlaceholderText("Filter devices")
        self.header_search.setToolTip("Filter devices (Ctrl+K)")
        self.header_search.setAccessibleName("Filter devices")
        self.header_search.setClearButtonEnabled(True)
        self.header_search.addAction(create_search_icon("#b6c6dc", 15), QLineEdit.LeadingPosition)
        self.header_search.textChanged.connect(self.on_search_changed)
        self.header_search.returnPressed.connect(self.on_search_submit)
        hc_lay.addWidget(self.header_search)

        lbl_udp = QLabel("● UDP :8766")
        lbl_udp.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 700;")
        hc_lay.addWidget(lbl_udp)

        self.btn_clear_history = QPushButton("Clear History")
        self.btn_clear_history.setObjectName("btnSecondary")
        self.btn_clear_history.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_clear_history.clicked.connect(self._on_clear_history)
        hc_lay.addWidget(self.btn_clear_history)

        layout.addWidget(header_card)

        self.peers_grid_host = QWidget()
        self.peers_grid = QGridLayout(self.peers_grid_host)
        self.peers_grid.setContentsMargins(0, 0, 0, 0)
        self.peers_grid.setSpacing(12)
        layout.addWidget(self.peers_grid_host)
        layout.addStretch()

        self.render_peer_cards()
        return self._wrap_scroll(container)

    # ------------------------------------------------------------------
    # PAGE 3: MOBILE & WEB (LARGE ISO QR >= 180px + FIREWALL + LAN LIST)
    # ------------------------------------------------------------------
    def _build_page_mobile(self) -> QScrollArea:
        container = QWidget()
        container.setObjectName("scrollContent")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(14)

        top_grid = QGridLayout()
        top_grid.setSpacing(14)
        top_grid.setColumnStretch(0, 0)
        top_grid.setColumnStretch(1, 1)

        # Left Card: Large Crisp ISO QR (>= 180px)
        qr_card = QFrame()
        qr_card.setObjectName("commandCard")
        qr_lay = QVBoxLayout(qr_card)
        qr_lay.setContentsMargins(20, 18, 20, 18)
        qr_lay.setSpacing(10)

        lbl_qr_head = QLabel("Scan to connect")
        lbl_qr_head.setObjectName("cardHeading")
        lbl_qr_head.setAlignment(Qt.AlignCenter)
        qr_lay.addWidget(lbl_qr_head)

        self.mobile_qr = IsoQrWidget("", size=196, clickable=True, parent=qr_card)
        self.mobile_qr.setToolTip("Click to enlarge QR dialog")
        self.mobile_qr.clicked.connect(self.show_qr_dialog)
        qr_lay.addWidget(self.mobile_qr, alignment=Qt.AlignCenter)

        self.lbl_mobile_qr_source = QLabel("Waiting for an address…")
        self.lbl_mobile_qr_source.setObjectName("pillConnecting")
        self.lbl_mobile_qr_source.setAlignment(Qt.AlignCenter)
        qr_lay.addWidget(self.lbl_mobile_qr_source, alignment=Qt.AlignCenter)

        qr_lay.addStretch()
        top_grid.addWidget(qr_card, 0, 0)

        # Right Card: Desk ID + Private Share Link + Global HTTPS URL + Local Wi-Fi URLs + Windows Firewall
        links_card = QFrame()
        links_card.setObjectName("commandCard")
        links_card.setMinimumWidth(0)
        links_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        links_lay = QVBoxLayout(links_card)
        links_lay.setContentsMargins(18, 18, 18, 18)
        links_lay.setSpacing(12)

        # Mobile & Web Deskline ID Display
        mob_id_box = QFrame()
        mob_id_box.setObjectName("insetPanel")
        mob_id_lay = QHBoxLayout(mob_id_box)
        mob_id_lay.setContentsMargins(12, 8, 12, 8)
        mob_id_lay.setSpacing(10)

        mob_id_cap = QLabel("DESKLINE ID")
        mob_id_cap.setObjectName("sectionSub")
        mob_id_lay.addWidget(mob_id_cap)

        self.lbl_mobile_desk_id = QLabel(self.current_id)
        self.lbl_mobile_desk_id.setObjectName("deskIdValueCompact")
        self.lbl_mobile_desk_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        mob_id_lay.addWidget(self.lbl_mobile_desk_id)
        mob_id_lay.addStretch()

        self.btn_mobile_copy_id = QPushButton("Copy ID")
        self.btn_mobile_copy_id.setObjectName("btnSecondary")
        self.btn_mobile_copy_id.setEnabled(False)
        self.btn_mobile_copy_id.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_mobile_copy_id.clicked.connect(self.copy_address)
        mob_id_lay.addWidget(self.btn_mobile_copy_id)
        links_lay.addWidget(mob_id_box)

        # Private Share Link panel (Copy, Regenerate, Revoke + Active/Expired/Revoked/Single-Use badge)
        self.mobile_invite_panel = self._create_private_share_panel()
        links_lay.addWidget(self.mobile_invite_panel)

        # Global HTTPS section
        gh_row = QHBoxLayout()
        lbl_gh = QLabel("Internet address (HTTPS)")
        lbl_gh.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 800;")
        gh_row.addWidget(lbl_gh)
        gh_row.addStretch()
        self.mobile_wan_pill = QLabel("⟳ Connecting...")
        self.mobile_wan_pill.setObjectName("pillConnecting")
        gh_row.addWidget(self.mobile_wan_pill)
        links_lay.addLayout(gh_row)

        g_url_row = QHBoxLayout()
        g_url_row.setSpacing(8)
        self.mobile_wan_url_box = QLineEdit("Connecting to Cloudflare Tunnel...")
        self.mobile_wan_url_box.setObjectName("monoUrlBox")
        self.mobile_wan_url_box.setReadOnly(True)
        self.mobile_wan_url_box.setMinimumWidth(0)
        g_url_row.addWidget(self.mobile_wan_url_box, stretch=1)

        self.btn_mobile_copy_wan = QPushButton("Copy address")
        self.btn_mobile_copy_wan.setObjectName("btnPrimary")
        self.btn_mobile_copy_wan.setMinimumHeight(32)
        self.btn_mobile_copy_wan.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_mobile_copy_wan.clicked.connect(self.copy_wan_url)
        g_url_row.addWidget(self.btn_mobile_copy_wan)
        links_lay.addLayout(g_url_row)

        # Local Wi-Fi URL List
        lbl_wifi = QLabel("Local addresses (same network)")
        lbl_wifi.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 800;")
        links_lay.addWidget(lbl_wifi)

        self.mobile_lan_list_widget = QWidget()
        self.mobile_lan_list_layout = QVBoxLayout(self.mobile_lan_list_widget)
        self.mobile_lan_list_layout.setContentsMargins(0, 0, 0, 0)
        self.mobile_lan_list_layout.setSpacing(6)
        links_lay.addWidget(self.mobile_lan_list_widget)

        # Windows Firewall Inbound Rule Status + Button
        fw_box = QFrame()
        fw_box.setObjectName("insetPanel")
        fw_lay = QHBoxLayout(fw_box)
        fw_lay.setContentsMargins(12, 10, 12, 10)
        fw_lay.setSpacing(10)

        fw_text = QVBoxLayout()
        fw_text.setSpacing(2)
        lbl_fw_title = QLabel("Windows Firewall Inbound Rule")
        lbl_fw_title.setStyleSheet("color: #f4f7ff; font-size: 12px; font-weight: 700;")
        self.lbl_firewall_badge = QLabel("Status: Checking...")
        self.lbl_firewall_badge.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: 600;")
        fw_text.addWidget(lbl_fw_title)
        fw_text.addWidget(self.lbl_firewall_badge)
        fw_lay.addLayout(fw_text, stretch=1)

        self.btn_firewall = QPushButton("Allow Port in Windows Firewall")
        self.btn_firewall.setObjectName("btnSecondary")
        self.btn_firewall.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_firewall.clicked.connect(self._on_request_firewall)
        fw_lay.addWidget(self.btn_firewall)
        links_lay.addWidget(fw_box)

        links_lay.addStretch()
        top_grid.addWidget(links_card, 0, 1)
        layout.addLayout(top_grid)

        # Mobile Usage Tips Card
        tips_card = QFrame()
        tips_card.setObjectName("commandCard")
        tips_lay = QVBoxLayout(tips_card)
        tips_lay.setContentsMargins(18, 14, 18, 14)
        tips_lay.setSpacing(8)

        lbl_tips_title = QLabel("Connecting from a phone")
        lbl_tips_title.setStyleSheet("color: #f4f7ff; font-size: 14px; font-weight: 800;")
        tips_lay.addWidget(lbl_tips_title)

        tips = [
            "1. Use the internet address when your phone is on mobile data or another Wi-Fi network.",
            "2. In trackpad mode, drag to move the pointer and tap to click. Use two fingers to scroll or tap with two fingers to right-click.",
            "3. For local connections, use a local address and check the Windows Firewall rule above.",
        ]
        for tip in tips:
            lbl_t = QLabel(tip)
            lbl_t.setStyleSheet("color: #94a3b8; font-size: 12px;")
            lbl_t.setWordWrap(True)
            lbl_t.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            tips_lay.addWidget(lbl_t)

        layout.addWidget(tips_card)
        layout.addStretch()
        return self._wrap_scroll(container)

    # ------------------------------------------------------------------
    # PAGE 4: SETTINGS (APPROVAL, PIN, QUALITY, ALWAYS-ON TUNNEL)
    # ------------------------------------------------------------------
    def _build_page_settings(self) -> QScrollArea:
        container = QWidget()
        container.setObjectName("scrollContent")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(14)

        # Card 1: Security & Access Control
        sec_card = QFrame()
        sec_card.setObjectName("commandCard")
        sec_card.setMinimumWidth(0)
        sec_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        sec_lay = QVBoxLayout(sec_card)
        sec_lay.setContentsMargins(18, 16, 18, 16)
        sec_lay.setSpacing(14)

        sec_head = QHBoxLayout()
        lbl_sec = QLabel("Computer access")
        lbl_sec.setObjectName("cardHeading")
        lbl_sec.setMinimumWidth(0)
        sec_head.addWidget(lbl_sec)
        sec_head.addStretch()
        self.settings_sec_badge = QLabel("Approval: ON")
        self.settings_sec_badge.setObjectName("pillOnline")
        sec_head.addWidget(self.settings_sec_badge)
        sec_lay.addLayout(sec_head)

        # Require approval Row (Default ON)
        app_row = QHBoxLayout()
        app_row.setSpacing(12)
        app_txt = QVBoxLayout()
        app_txt.setSpacing(2)
        lbl_app_title = QLabel("Require approval")
        lbl_app_title.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        self.lbl_approval_hint = QLabel("Ask confirmation popup before allowing incoming remote control")
        self.lbl_approval_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        self.lbl_approval_hint.setWordWrap(True)
        self.lbl_approval_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        app_txt.addWidget(lbl_app_title)
        app_txt.addWidget(self.lbl_approval_hint)
        app_row.addLayout(app_txt, stretch=1)

        self.toggle_approval = ToggleSwitch(checked=self.approval_mode)
        self.toggle_approval.setAccessibleName("Require approval")
        self.toggle_approval.toggled.connect(self._on_approval_toggled)
        app_row.addWidget(self.toggle_approval, alignment=Qt.AlignVCenter)
        sec_lay.addLayout(app_row)

        # Session PIN Configuration
        pin_head = QHBoxLayout()
        lbl_pin_title = QLabel("Access PIN")
        lbl_pin_title.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        pin_head.addWidget(lbl_pin_title)
        pin_head.addStretch()
        self.lbl_pin_status = QLabel("No PIN Set")
        self.lbl_pin_status.setObjectName("pillNeutral")
        pin_head.addWidget(self.lbl_pin_status)
        sec_lay.addLayout(pin_head)

        pin_row = QHBoxLayout()
        pin_row.setSpacing(8)
        self.input_settings_pin = QLineEdit()
        self.input_settings_pin.setObjectName("inputField")
        self.input_settings_pin.setEchoMode(QLineEdit.Password)
        self.input_settings_pin.setPlaceholderText("Enter a new access PIN")
        self.input_settings_pin.setAccessibleName("New access PIN")
        self.input_settings_pin.returnPressed.connect(self._on_apply_pin)
        self.act_settings_pin_eye = QAction(create_eye_icon(False), "Show/Hide PIN", self.input_settings_pin)
        self.act_settings_pin_eye.triggered.connect(self.toggle_settings_pin_visibility)
        self.input_settings_pin.addAction(self.act_settings_pin_eye, QLineEdit.TrailingPosition)
        pin_row.addWidget(self.input_settings_pin, stretch=1)

        self.btn_apply_pin = QPushButton("Save PIN")
        self.btn_apply_pin.setEnabled(False)
        self.input_settings_pin.textChanged.connect(lambda text: self.btn_apply_pin.setEnabled(bool(text.strip())))
        self.btn_apply_pin.setObjectName("btnPrimary")
        self.btn_apply_pin.setMinimumHeight(38)
        self.btn_apply_pin.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_apply_pin.clicked.connect(self._on_apply_pin)
        pin_row.addWidget(self.btn_apply_pin)

        self.btn_clear_pin = QPushButton("Remove PIN")
        self.btn_clear_pin.setObjectName("btnSecondary")
        self.btn_clear_pin.setMinimumHeight(38)
        self.btn_clear_pin.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_clear_pin.clicked.connect(self._on_clear_pin)
        pin_row.addWidget(self.btn_clear_pin)
        sec_lay.addLayout(pin_row)

        layout.addWidget(sec_card)

        # Card 2: Invite links Controls
        link_sec_card = QFrame()
        link_sec_card.setObjectName("commandCard")
        link_sec_card.setMinimumWidth(0)
        link_sec_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        ls_lay = QVBoxLayout(link_sec_card)
        ls_lay.setContentsMargins(18, 16, 18, 16)
        ls_lay.setSpacing(12)

        ls_head = QHBoxLayout()
        lbl_ls = QLabel("Invite links")
        lbl_ls.setObjectName("cardHeading")
        lbl_ls.setMinimumWidth(0)
        ls_head.addWidget(lbl_ls)
        ls_head.addStretch()
        self.settings_invite_badge = QLabel("Active")
        self.settings_invite_badge.setObjectName("pillOnline")
        ls_head.addWidget(self.settings_invite_badge)
        ls_lay.addLayout(ls_head)

        exp_row = QHBoxLayout()
        exp_row.setSpacing(12)
        exp_txt = QVBoxLayout()
        exp_txt.setSpacing(2)
        lbl_exp_title = QLabel("Link expiry")
        lbl_exp_title.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        lbl_exp_hint = QLabel("Choose how long new links stay active.")
        lbl_exp_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        lbl_exp_hint.setWordWrap(True)
        lbl_exp_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        exp_txt.addWidget(lbl_exp_title)
        exp_txt.addWidget(lbl_exp_hint)
        exp_row.addLayout(exp_txt, stretch=1)

        self.combo_invite_expiry = DesklineComboBox("Link expiry")
        self.combo_invite_expiry.setObjectName("settingsCombo")
        self.combo_invite_expiry.setMinimumWidth(165)
        for label, secs in INVITE_EXPIRY_CHOICES:
            self.combo_invite_expiry.addItem(label, secs)
        self.combo_invite_expiry.currentIndexChanged.connect(self._on_invite_config_changed)
        exp_row.addWidget(self.combo_invite_expiry, alignment=Qt.AlignVCenter)
        ls_lay.addLayout(exp_row)

        su_row = QHBoxLayout()
        su_row.setSpacing(12)
        su_txt = QVBoxLayout()
        su_txt.setSpacing(2)
        lbl_su_title = QLabel("Single-use link")
        lbl_su_title.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        lbl_su_hint = QLabel("Turn the link off after the first connection.")
        lbl_su_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        lbl_su_hint.setWordWrap(True)
        lbl_su_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        su_txt.addWidget(lbl_su_title)
        su_txt.addWidget(lbl_su_hint)
        su_row.addLayout(su_txt, stretch=1)

        self.toggle_invite_single_use = ToggleSwitch(checked=self.invite_single_use)
        self.toggle_invite_single_use.setAccessibleName("Single-use link")
        self.toggle_invite_single_use.toggled.connect(self._on_invite_config_changed)
        su_row.addWidget(self.toggle_invite_single_use, alignment=Qt.AlignVCenter)
        ls_lay.addLayout(su_row)

        inv_app_row = QHBoxLayout()
        inv_app_row.setSpacing(12)
        inv_app_txt = QVBoxLayout()
        inv_app_txt.setSpacing(2)
        lbl_inv_app_title = QLabel("Require approval for invite links")
        lbl_inv_app_title.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        lbl_inv_app_hint = QLabel("Ask before letting a guest connect with an invite link.")
        lbl_inv_app_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        lbl_inv_app_hint.setWordWrap(True)
        lbl_inv_app_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        inv_app_txt.addWidget(lbl_inv_app_title)
        inv_app_txt.addWidget(lbl_inv_app_hint)
        inv_app_row.addLayout(inv_app_txt, stretch=1)

        self.toggle_invite_require_approval = ToggleSwitch(checked=self.invite_require_approval)
        self.toggle_invite_require_approval.setAccessibleName("Require approval for invite links")
        self.toggle_invite_require_approval.toggled.connect(self._on_invite_config_changed)
        inv_app_row.addWidget(self.toggle_invite_require_approval, alignment=Qt.AlignVCenter)
        ls_lay.addLayout(inv_app_row)

        layout.addWidget(link_sec_card)

        # Card 3: Stream Quality & Always-On Internet tunnel
        bottom_grid = QGridLayout()
        bottom_grid.setSpacing(14)
        bottom_grid.setColumnStretch(0, 1)
        bottom_grid.setColumnStretch(1, 1)

        # Quality Card
        qual_card = QFrame()
        qual_card.setObjectName("commandCard")
        qual_card.setMinimumWidth(0)
        qual_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        qual_lay = QVBoxLayout(qual_card)
        qual_lay.setContentsMargins(18, 16, 18, 16)
        qual_lay.setSpacing(10)

        lbl_qual = QLabel("Stream quality")
        lbl_qual.setObjectName("cardHeading")
        qual_lay.addWidget(lbl_qual)

        lbl_qual_desc = QLabel("Preset quality plus target resolution, 60-240 FPS pacing, bitrate cap, and Work/Gaming mode.")
        lbl_qual_desc.setStyleSheet("color: #94a3b8; font-size: 12px;")
        lbl_qual_desc.setWordWrap(True)
        lbl_qual_desc.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        qual_lay.addWidget(lbl_qual_desc)

        self.combo_default_quality = DesklineComboBox("Default quality")
        self.combo_default_quality.setObjectName("settingsCombo")
        for key, _hud_label, settings_label in QUALITY_PRESET_SPECS:
            self.combo_default_quality.addItem(settings_label, key)
        self.combo_default_quality.setCurrentIndex(1)
        self.combo_default_quality.currentIndexChanged.connect(self._on_settings_quality_changed)
        qual_lay.addWidget(self.combo_default_quality)

        stream_grid = QGridLayout()
        stream_grid.setSpacing(8)
        stream_grid.setColumnStretch(0, 1)
        stream_grid.setColumnStretch(1, 1)

        lbl_smode = QLabel("MODE")
        lbl_smode.setObjectName("sectionSub")
        self.combo_stream_mode = DesklineComboBox("Stream mode")
        self.combo_stream_mode.setObjectName("settingsCombo")
        self.combo_stream_mode.addItem("Gaming (Continuous)", "gaming")
        self.combo_stream_mode.addItem("Work (Adaptive Idle)", "work")
        self.combo_stream_mode.currentIndexChanged.connect(self._on_stream_config_changed)

        lbl_sres = QLabel("RESOLUTION")
        lbl_sres.setObjectName("sectionSub")
        self.combo_stream_res = DesklineComboBox("Resolution")
        self.combo_stream_res.setObjectName("settingsCombo")
        for r_label, r_val in [
            ("Native", "native"),
            ("720p", "720p"),
            ("1080p", "1080p"),
            ("1440p", "1440p"),
            ("4K (2160p)", "4k"),
            ("Match Client", "match_client"),
        ]:
            self.combo_stream_res.addItem(r_label, r_val)
        self.combo_stream_res.currentIndexChanged.connect(self._on_stream_config_changed)

        lbl_sfps = QLabel("TARGET FPS")
        lbl_sfps.setObjectName("sectionSub")
        self.combo_stream_fps = DesklineComboBox("Frame rate")
        self.combo_stream_fps.setObjectName("settingsCombo")
        for fps_val in (60, 90, 120, 144, 165, 240):
            self.combo_stream_fps.addItem(f"{fps_val} FPS", fps_val)
        self.combo_stream_fps.currentIndexChanged.connect(self._on_stream_config_changed)

        lbl_sbit = QLabel("MAX BITRATE")
        lbl_sbit.setObjectName("sectionSub")
        self.combo_stream_bitrate = DesklineComboBox("Maximum bitrate")
        self.combo_stream_bitrate.setObjectName("settingsCombo")
        for br_val in (10, 25, 45, 60, 100):
            self.combo_stream_bitrate.addItem(f"{br_val} Mbps", br_val)
        self.combo_stream_bitrate.setCurrentIndex(1)
        self.combo_stream_bitrate.currentIndexChanged.connect(self._on_stream_config_changed)

        stream_grid.addWidget(lbl_smode, 0, 0)
        stream_grid.addWidget(lbl_sres, 0, 1)
        stream_grid.addWidget(self.combo_stream_mode, 1, 0)
        stream_grid.addWidget(self.combo_stream_res, 1, 1)
        stream_grid.addWidget(lbl_sfps, 2, 0)
        stream_grid.addWidget(lbl_sbit, 2, 1)
        stream_grid.addWidget(self.combo_stream_fps, 3, 0)
        stream_grid.addWidget(self.combo_stream_bitrate, 3, 1)

        self.chk_auto_scale_res = QCheckBox("Auto-Scale Res")
        self.chk_auto_scale_res.setObjectName("settingsCheckbox")
        self.chk_auto_scale_res.setChecked(False)
        self.chk_auto_scale_res.setCursor(QCursor(Qt.PointingHandCursor))
        self.chk_auto_scale_res.setToolTip(
            "Allow adaptive resolution downscaling under high latency/slow frames (unchecked keeps resolution locked)"
        )
        self.chk_auto_scale_res.stateChanged.connect(self._on_auto_scale_res_changed)
        stream_grid.addWidget(self.chk_auto_scale_res, 4, 0, 1, 2)
        qual_lay.addLayout(stream_grid)

        qual_lay.addStretch()
        bottom_grid.addWidget(qual_card, 0, 0)

        # Always-On Internet tunnel Card (Reconnect ONLY, NEVER Stop)
        tun_card = QFrame()
        tun_card.setObjectName("commandCard")
        tun_card.setMinimumWidth(0)
        tun_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tun_lay = QVBoxLayout(tun_card)
        tun_lay.setContentsMargins(18, 16, 18, 16)
        tun_lay.setSpacing(10)

        tun_head = QHBoxLayout()
        lbl_tun = QLabel("Internet tunnel")
        lbl_tun.setObjectName("cardHeading")
        lbl_tun.setMinimumWidth(0)
        tun_head.addWidget(lbl_tun)
        tun_head.addStretch()
        self.settings_wan_pill = QLabel("⟳ Connecting...")
        self.settings_wan_pill.setObjectName("pillConnecting")
        self.settings_wan_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        tun_head.addWidget(self.settings_wan_pill, alignment=Qt.AlignVCenter)
        tun_lay.addLayout(tun_head)

        self.settings_wan_url = QLineEdit("Connecting to Cloudflare Tunnel...")
        self.settings_wan_url.setObjectName("monoUrlBox")
        self.settings_wan_url.setReadOnly(True)
        self.settings_wan_url.setMinimumWidth(0)
        tun_lay.addWidget(self.settings_wan_url)

        self.btn_reconnect_tunnel = QPushButton("Reconnect tunnel")
        self.btn_reconnect_tunnel.setObjectName("btnSecondary")
        self.btn_reconnect_tunnel.setMinimumHeight(36)
        self.btn_reconnect_tunnel.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_reconnect_tunnel.clicked.connect(self._on_reconnect_tunnel)
        tun_lay.addWidget(self.btn_reconnect_tunnel)
        tun_lay.addStretch()

        bottom_grid.addWidget(tun_card, 0, 1)
        layout.addLayout(bottom_grid)

        # Card 4: Virtual Display (IDD) & Mode Switch
        vdd_card = QFrame()
        vdd_card.setObjectName("commandCard")
        vdd_card.setMinimumWidth(0)
        vdd_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        vdd_lay = QVBoxLayout(vdd_card)
        vdd_lay.setContentsMargins(18, 16, 18, 16)
        vdd_lay.setSpacing(10)

        vdd_head = QHBoxLayout()
        vdd_head.setSpacing(8)
        lbl_vdd = QLabel("Virtual Display (IDD) & Mode Switch")
        lbl_vdd.setObjectName("cardHeading")
        lbl_vdd.setMinimumWidth(0)
        vdd_head.addWidget(lbl_vdd)
        vdd_head.addStretch()
        self.lbl_idd_badge = QLabel("IDD Optional (Stream Scale)")
        self.lbl_idd_badge.setObjectName("pillNeutral")
        self.lbl_idd_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        vdd_head.addWidget(self.lbl_idd_badge, alignment=Qt.AlignVCenter)
        vdd_lay.addLayout(vdd_head)

        lbl_vdd_hint = QLabel(
            "Switch virtual/host display resolution and refresh rate for mobile or high-FPS play, or safely scale the stream when no IDD is installed."
        )
        lbl_vdd_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        lbl_vdd_hint.setWordWrap(True)
        lbl_vdd_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        vdd_lay.addWidget(lbl_vdd_hint)

        vdd_panel = QFrame()
        vdd_panel.setObjectName("insetPanel")
        vdd_panel.setMinimumWidth(0)
        vdd_panel_lay = QHBoxLayout(vdd_panel)
        vdd_panel_lay.setContentsMargins(12, 9, 12, 9)
        vdd_panel_lay.setSpacing(10)

        lbl_mode_key = QLabel("ACTIVE MODE")
        lbl_mode_key.setObjectName("sectionSub")
        vdd_panel_lay.addWidget(lbl_mode_key)

        self.lbl_display_mode = QLabel(self.active_display_mode or "1920x1080 @ 60Hz")
        self.lbl_display_mode.setStyleSheet(
            'color: #f4f7ff; font-family: Consolas, "Cascadia Mono", monospace; font-size: 12px; font-weight: 700;'
        )
        self.lbl_display_mode.setMinimumWidth(0)
        vdd_panel_lay.addWidget(self.lbl_display_mode)
        vdd_panel_lay.addStretch()

        self.lbl_display_override_pill = QLabel("Native")
        self.lbl_display_override_pill.setObjectName("pillNeutral")
        self.lbl_display_override_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        vdd_panel_lay.addWidget(self.lbl_display_override_pill, alignment=Qt.AlignVCenter)
        vdd_lay.addWidget(vdd_panel)

        vdd_btn_row = QHBoxLayout()
        vdd_btn_row.setSpacing(8)
        self.display_mode_buttons: Dict[str, QPushButton] = {}
        for btn_label, preset_id, btn_obj in (
            ("1080p 144Hz", "1080p144", "btnSecondary"),
            ("4K 120Hz", "4k120", "btnSecondary"),
            ("Match Phone", "match_client", "btnSecondary"),
            ("Restore", "restore", "btnDangerGhost"),
        ):
            btn = QPushButton(btn_label)
            btn.setObjectName(btn_obj)
            btn.setMinimumWidth(0)
            btn.setMinimumHeight(34)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.setCursor(QCursor(Qt.PointingHandCursor))
            btn.clicked.connect(lambda _checked=False, p=preset_id: self._on_display_mode_preset(p))
            vdd_btn_row.addWidget(btn)
            self.display_mode_buttons[preset_id] = btn
        vdd_lay.addLayout(vdd_btn_row)

        layout.addWidget(vdd_card)
        layout.addStretch()

        return self._wrap_scroll(container)

    # ------------------------------------------------------------------
    # PAGE 6: ANYDESK-STYLE HOST CONNECTED SESSION DASHBOARD
    # ------------------------------------------------------------------
    def _build_page_host_connected(self) -> QScrollArea:
        container = QWidget()
        container.setObjectName("scrollContent")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(20, 16, 20, 18)
        layout.setSpacing(14)

        # 1. Unified Enterprise Session Header Card
        hero_card = QFrame()
        hero_card.setObjectName("heroCard")
        hero_card.setMinimumWidth(0)
        hero_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        h_lay = QHBoxLayout(hero_card)
        h_lay.setContentsMargins(20, 16, 20, 16)
        h_lay.setSpacing(14)

        id_col = QVBoxLayout()
        id_col.setSpacing(5)
        id_col.setContentsMargins(0, 0, 0, 0)

        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        title_row.setContentsMargins(0, 0, 0, 0)

        self.lbl_host_conn_badge = QLabel("● Connected")
        self.lbl_host_conn_badge.setObjectName("pillOnline")
        title_row.addWidget(self.lbl_host_conn_badge)

        self.lbl_host_conn_peer = QLabel("Remote Viewer")
        self.lbl_host_conn_peer.setStyleSheet("color: #f4f7ff; font-size: 19px; font-weight: 700;")
        self.lbl_host_conn_peer.setTextFormat(Qt.PlainText)
        self.lbl_host_conn_peer.setWordWrap(True)
        self.lbl_host_conn_peer.setMinimumWidth(0)
        self.lbl_host_conn_peer.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_host_conn_peer.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        title_row.addWidget(self.lbl_host_conn_peer, stretch=1)
        id_col.addLayout(title_row)

        self.lbl_host_conn_meta = QLabel("Authenticated peer · Encrypted live transport")
        self.lbl_host_conn_meta.setStyleSheet("color: #a3b4cc; font-size: 12px; font-weight: 500;")
        self.lbl_host_conn_meta.setMinimumWidth(0)
        self.lbl_host_conn_meta.setWordWrap(True)
        id_col.addWidget(self.lbl_host_conn_meta)
        h_lay.addLayout(id_col, stretch=1)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)
        actions_row.setContentsMargins(0, 0, 0, 0)

        self.lbl_host_conn_duration = QLabel("00:00")
        self.lbl_host_conn_duration.setObjectName("pillTelemetry")
        self.lbl_host_conn_duration.setToolTip("Connected session duration")
        actions_row.addWidget(self.lbl_host_conn_duration)

        self.btn_host_back_home = QPushButton("← Home")
        self.btn_host_back_home.setObjectName("btnSecondary")
        self.btn_host_back_home.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_host_back_home.clicked.connect(self._on_host_back_home)
        actions_row.addWidget(self.btn_host_back_home)

        self.btn_host_disconnect_all = QPushButton("Disconnect All")
        self.btn_host_disconnect_all.setObjectName("btnDisconnect")
        self.btn_host_disconnect_all.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_host_disconnect_all.clicked.connect(lambda: self._on_disconnect_session("all", disconnect_all=True))
        actions_row.addWidget(self.btn_host_disconnect_all)
        h_lay.addLayout(actions_row)

        layout.addWidget(hero_card)

        # 2. Asymmetric 2-Column Enterprise Console
        workspace = QHBoxLayout()
        workspace.setSpacing(14)

        def _make_divider() -> QFrame:
            div = QFrame()
            div.setObjectName("hcDivider")
            return div

        def _make_kv_row(key_text: str, default_val: str, is_last: bool = False, mono: bool = False) -> Tuple[QLabel, QFrame]:
            row = QFrame()
            row.setObjectName("hcRowLast" if is_last else "hcRow")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 12, 0, 12)
            rl.setSpacing(12)
            k_lbl = QLabel(key_text)
            k_lbl.setStyleSheet("color: #a3b4cc; font-size: 12px; font-weight: 500;")
            rl.addWidget(k_lbl)
            v_lbl = QLabel(default_val)
            font_css = 'font-family: Consolas, "Cascadia Mono", monospace;' if mono else ""
            v_lbl.setStyleSheet(f"color: #f4f7ff; font-size: 12px; font-weight: 600; {font_css}")
            v_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            v_lbl.setMinimumWidth(0)
            v_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            v_lbl.setToolTip(default_val)
            rl.addWidget(v_lbl, stretch=1)
            return v_lbl, row

        def _make_ctrl_row(title_txt: str, sub_txt: str, right_widget: QWidget, is_last: bool = False) -> Tuple[QLabel, QFrame]:
            row = QFrame()
            row.setObjectName("hcRowLast" if is_last else "hcRow")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 13, 0, 13)
            rl.setSpacing(14)
            txt_col = QVBoxLayout()
            txt_col.setSpacing(3)
            t_lbl = QLabel(title_txt)
            t_lbl.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 600;")
            txt_col.addWidget(t_lbl)
            s_lbl = QLabel(sub_txt)
            s_lbl.setStyleSheet("color: #a3b4cc; font-size: 12px; font-weight: 400;")
            s_lbl.setWordWrap(True)
            txt_col.addWidget(s_lbl)
            rl.addLayout(txt_col, stretch=1)
            rl.addWidget(right_widget, alignment=Qt.AlignRight | Qt.AlignVCenter)
            return s_lbl, row

        # Left Column (stretch 16)
        left_col = QVBoxLayout()
        left_col.setSpacing(14)

        viewers_card = QFrame()
        viewers_card.setObjectName("commandCard")
        viewers_card.setMinimumWidth(0)
        viewers_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        vc_lay = QVBoxLayout(viewers_card)
        vc_lay.setContentsMargins(20, 16, 20, 16)
        vc_lay.setSpacing(10)

        vc_head = QHBoxLayout()
        vc_head.setSpacing(10)
        lbl_vc_title = QLabel("Connected devices")
        lbl_vc_title.setObjectName("cardHeading")
        vc_head.addWidget(lbl_vc_title)

        self.lbl_host_conn_count_pill = QLabel("0 Active")
        self.lbl_host_conn_count_pill.setObjectName("pillOnline")
        vc_head.addWidget(self.lbl_host_conn_count_pill)
        vc_head.addStretch()
        vc_lay.addLayout(vc_head)
        vc_lay.addWidget(_make_divider())

        self.host_connected_sessions_host = QWidget()
        self.host_connected_sessions_body = QVBoxLayout(self.host_connected_sessions_host)
        self.host_connected_sessions_body.setContentsMargins(0, 0, 0, 0)
        self.host_connected_sessions_body.setSpacing(0)
        vc_lay.addWidget(self.host_connected_sessions_host)
        left_col.addWidget(viewers_card)

        policy_card = QFrame()
        policy_card.setObjectName("commandCard")
        policy_card.setMinimumWidth(0)
        policy_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        pc_lay = QVBoxLayout(policy_card)
        pc_lay.setContentsMargins(20, 16, 20, 10)
        pc_lay.setSpacing(4)

        lbl_pc_title = QLabel("Session controls")
        lbl_pc_title.setObjectName("cardHeading")
        pc_lay.addWidget(lbl_pc_title)
        pc_lay.addSpacing(6)
        pc_lay.addWidget(_make_divider())

        self.btn_hc_toggle_input = QPushButton("Lock All View-Only")
        self.btn_hc_toggle_input.setObjectName("btnCompact")
        self.btn_hc_toggle_input.setMinimumWidth(132)
        self.btn_hc_toggle_input.setMinimumHeight(30)
        self.btn_hc_toggle_input.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_hc_toggle_input.clicked.connect(self._on_host_toggle_all_input)
        self.lbl_hc_input_sub, row_inp = _make_ctrl_row(
            "Remote input control",
            "Keyboard, mouse and touch enabled for active viewers",
            self.btn_hc_toggle_input,
        )
        pc_lay.addWidget(row_inp)

        self.btn_hc_toggle_audio = QPushButton("Mute Host Audio")
        self.btn_hc_toggle_audio.setObjectName("btnCompact")
        self.btn_hc_toggle_audio.setMinimumWidth(132)
        self.btn_hc_toggle_audio.setMinimumHeight(30)
        self.btn_hc_toggle_audio.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_hc_toggle_audio.clicked.connect(self._on_host_audio_toggle_clicked)
        self.lbl_hc_audio_sub, row_aud = _make_ctrl_row(
            "Host system audio",
            "WASAPI 48 kHz stereo audio streaming",
            self.btn_hc_toggle_audio,
        )
        pc_lay.addWidget(row_aud)

        self.lbl_hc_sec_pill = QLabel("Protected")
        self.lbl_hc_sec_pill.setObjectName("pillOnline")
        self.lbl_hc_sec_sub, row_sec = _make_ctrl_row(
            "Clipboard & security gate",
            "Two-way clipboard active · Approval gate enabled",
            self.lbl_hc_sec_pill,
            is_last=True,
        )
        pc_lay.addWidget(row_sec)
        left_col.addWidget(policy_card)
        left_col.addStretch()

        # Right Column (stretch 10)
        right_col = QVBoxLayout()
        right_col.setSpacing(14)

        pipe_card = QFrame()
        pipe_card.setObjectName("commandCard")
        pipe_card.setMinimumWidth(0)
        pipe_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        pp_lay = QVBoxLayout(pipe_card)
        pp_lay.setContentsMargins(20, 16, 20, 10)
        pp_lay.setSpacing(2)

        lbl_pp_title = QLabel("Stream details")
        lbl_pp_title.setObjectName("cardHeading")
        pp_lay.addWidget(lbl_pp_title)
        pp_lay.addSpacing(8)
        pp_lay.addWidget(_make_divider())

        self.lbl_host_conn_stream, r_s = _make_kv_row("Video output", "1920x1080 · 60 FPS", mono=True)
        self.lbl_host_conn_engine, r_e = _make_kv_row("Capture & codec", "DXGI · NVENC H.264", mono=True)
        self.lbl_host_conn_control, r_c = _make_kv_row("Control policy", "Interactive")
        self.lbl_host_conn_audio, r_a = _make_kv_row("Audio & clipboard", "WASAPI Live · Clip ON")
        self.lbl_host_conn_latency, r_l = _make_kv_row("Latency & profile", "-- ms · Gaming", is_last=True, mono=True)
        for kv_w in (r_s, r_e, r_c, r_a, r_l):
            pp_lay.addWidget(kv_w)
        right_col.addWidget(pipe_card)

        host_card = QFrame()
        host_card.setObjectName("commandCard")
        host_card.setMinimumWidth(0)
        host_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        hi_lay = QVBoxLayout(host_card)
        hi_lay.setContentsMargins(20, 16, 20, 10)
        hi_lay.setSpacing(2)

        lbl_hi_title = QLabel("This computer")
        lbl_hi_title.setObjectName("cardHeading")
        hi_lay.addWidget(lbl_hi_title)
        hi_lay.addSpacing(8)
        hi_lay.addWidget(_make_divider())

        id_row_frame = QFrame()
        id_row_frame.setObjectName("hcRow")
        id_rl = QHBoxLayout(id_row_frame)
        id_rl.setContentsMargins(0, 10, 0, 10)
        id_rl.setSpacing(10)
        lbl_id_key = QLabel("Your Desk ID")
        lbl_id_key.setStyleSheet("color: #a3b4cc; font-size: 12px; font-weight: 500;")
        id_rl.addWidget(lbl_id_key)
        id_rl.addStretch()
        self.lbl_hc_host_id = QLabel(self.current_id)
        self.lbl_hc_host_id.setStyleSheet('color: #f4f7ff; font-size: 12px; font-weight: 700; font-family: Consolas, "Cascadia Mono", monospace;')
        self.lbl_hc_host_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        id_rl.addWidget(self.lbl_hc_host_id)
        self.btn_hc_copy_id = QPushButton("Copy")
        self.btn_hc_copy_id.setObjectName("btnCompact")
        self.btn_hc_copy_id.setMinimumHeight(26)
        self.btn_hc_copy_id.setEnabled(False)
        self.btn_hc_copy_id.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_hc_copy_id.clicked.connect(self.copy_address)
        id_rl.addWidget(self.btn_hc_copy_id)
        hi_lay.addWidget(id_row_frame)

        self.lbl_hc_network, r_net = _make_kv_row("Network path", "Internet tunnel · LAN" if self.active_wan_url else "LAN Direct")
        self.lbl_hc_priv, r_priv = _make_kv_row("Privilege mode", "Administrator" if self.is_admin else "Standard User", is_last=True)
        hi_lay.addWidget(r_net)
        hi_lay.addWidget(r_priv)
        right_col.addWidget(host_card)
        right_col.addStretch()

        workspace.addLayout(left_col, stretch=16)
        workspace.addLayout(right_col, stretch=10)
        layout.addLayout(workspace)
        layout.addStretch()
        return self._wrap_scroll(container)

    # ------------------------------------------------------------------
    # PAGE 5: REMOTE SESSION VIEWPORT + TOP COLLAPSIBLE HUD
    # ------------------------------------------------------------------
    def _build_page_session(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.session_widget = RemoteSessionWidget(container)
        layout.addWidget(self.session_widget)

        self.toolbar = QFrame(self.session_widget)
        self.toolbar.setObjectName("sessionHud")
        hud_root = QVBoxLayout(self.toolbar)
        hud_root.setContentsMargins(10, 6, 10, 6)
        hud_root.setSpacing(5)

        # Keep the connection, frame rate, latency and disconnect action in view.
        tb_top = QHBoxLayout()
        tb_top.setContentsMargins(0, 0, 0, 0)
        tb_top.setSpacing(6)

        self.btn_hud_collapse = QPushButton("▲")
        self.btn_hud_collapse.setObjectName("hudBtn")
        self.btn_hud_collapse.setToolTip("Hide session controls")
        self.btn_hud_collapse.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_hud_collapse.clicked.connect(self.toggle_hud_collapse)
        tb_top.addWidget(self.btn_hud_collapse)

        self.lbl_session_connected_badge = QLabel("Connecting…")
        self.lbl_session_connected_badge.setTextFormat(Qt.PlainText)
        self.lbl_session_connected_badge.setObjectName("pillOnline")
        tb_top.addWidget(self.lbl_session_connected_badge)

        self.lbl_session_duration = QLabel("00:00")
        self.lbl_session_duration.setStyleSheet("color: #a7f3d0; font-weight: 800; font-size: 11px; font-family: Consolas, monospace;")
        tb_top.addWidget(self.lbl_session_duration)

        self.stat_fps_label = QLabel("0 FPS")
        self.stat_fps_label.setStyleSheet("color: #43d4a4; font-weight: 800; font-size: 11px; font-family: Consolas, monospace;")
        tb_top.addWidget(self.stat_fps_label)

        self.stat_rtt_label = QLabel("-- ms")
        self.stat_rtt_label.setStyleSheet("color: #38bdf8; font-weight: 800; font-size: 11px; font-family: Consolas, monospace;")
        tb_top.addWidget(self.stat_rtt_label)

        self.hud_stats_wrap = QWidget()
        stats_row = QHBoxLayout(self.hud_stats_wrap)
        stats_row.setContentsMargins(0, 0, 0, 0)
        stats_row.setSpacing(6)
        self.hud_stats_wrap.hide()

        self.stat_capture_label = QLabel("Capture: --")
        self.stat_capture_label.setObjectName("hudChip")
        stats_row.addWidget(self.stat_capture_label)

        self.stat_codec_label = QLabel("Codec: --")
        self.stat_codec_label.setObjectName("hudChip")
        stats_row.addWidget(self.stat_codec_label)

        self.stat_res_label = QLabel("--")
        self.stat_res_label.setObjectName("hudChip")
        stats_row.addWidget(self.stat_res_label)

        self.stat_encode_label = QLabel("Enc: -- ms")
        self.stat_encode_label.setObjectName("hudChip")
        stats_row.addWidget(self.stat_encode_label)

        self.stat_bitrate_label = QLabel("-- Mbps")
        self.stat_bitrate_label.setObjectName("hudChip")
        stats_row.addWidget(self.stat_bitrate_label)

        self.stat_game_badge = QLabel("Desktop")
        self.stat_game_badge.setObjectName("pillNeutral")
        stats_row.addWidget(self.stat_game_badge)

        tb_top.addStretch()
        self.btn_hud_stats = QPushButton("Stats")
        self.btn_hud_stats.setObjectName("hudBtn")
        self.btn_hud_stats.setToolTip("Show capture, encoding, resolution and bitrate")
        self.btn_hud_stats.setCheckable(True)
        self.btn_hud_stats.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_hud_stats.toggled.connect(self._sync_hud_details)
        tb_top.addWidget(self.btn_hud_stats)

        self.btn_disconnect = QPushButton("Disconnect")
        self.btn_disconnect.setObjectName("btnDisconnect")
        self.btn_disconnect.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_disconnect.clicked.connect(self.end_session)
        tb_top.addWidget(self.btn_disconnect)
        hud_root.addLayout(tb_top)

        # Row 2 (Collapsible): Quality selector (incl. Game 60 FPS) + View/Input/Clipboard/OS Keys
        self.hud_controls_wrap = QWidget()
        hc = QHBoxLayout(self.hud_controls_wrap)
        hc.setContentsMargins(0, 0, 0, 0)
        hc.setSpacing(5)

        self.combo_quality = DesklineComboBox("Session quality")
        self.combo_quality.setObjectName("qualityCombo")
        for key, hud_label, _settings_label in QUALITY_PRESET_SPECS:
            self.combo_quality.addItem(hud_label, key)
        self.combo_quality.setCurrentIndex(1)
        self.combo_quality.currentIndexChanged.connect(self.change_quality)
        hc.addWidget(self.combo_quality)

        self.btn_fit = QPushButton("Fit")
        self.btn_fit.setObjectName("hudBtn")
        self.btn_fit.setCheckable(True)
        self.btn_fit.setChecked(True)
        self.btn_fit.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_fit.clicked.connect(lambda: self.set_view_mode("fit"))
        hc.addWidget(self.btn_fit)

        self.btn_orig = QPushButton("1:1")
        self.btn_orig.setObjectName("hudBtn")
        self.btn_orig.setCheckable(True)
        self.btn_orig.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_orig.clicked.connect(lambda: self.set_view_mode("orig"))
        hc.addWidget(self.btn_orig)

        self.btn_fs = QPushButton("Full screen")
        self.btn_fs.setObjectName("hudBtn")
        self.btn_fs.setToolTip("Toggle Fullscreen")
        self.btn_fs.setCheckable(True)
        self.btn_fs.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_fs.clicked.connect(self.toggle_fullscreen)
        hc.addWidget(self.btn_fs)

        self.btn_input_toggle = QPushButton("Input: ON")
        self.btn_input_toggle.setObjectName("hudBtn")
        self.btn_input_toggle.setCursor(QCursor(Qt.PointingHandCursor))
        self._apply_input_btn_style(True)
        self.btn_input_toggle.clicked.connect(self.toggle_input_control)
        hc.addWidget(self.btn_input_toggle)

        self.btn_clipboard_sync = QPushButton("Clipboard")
        self.btn_clipboard_sync.setObjectName("hudBtn")
        self.btn_clipboard_sync.setToolTip("Two-way clipboard sync (Copy from / Push to remote PC)")
        self.btn_clipboard_sync.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_clipboard_sync.clicked.connect(self.show_clipboard_menu)
        hc.addWidget(self.btn_clipboard_sync)

        self.btn_special_keys = QPushButton("Shortcuts")
        self.btn_special_keys.setObjectName("hudBtn")
        self.btn_special_keys.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_special_keys.clicked.connect(self.show_special_keys_menu)
        hc.addWidget(self.btn_special_keys)

        hud_root.addWidget(self.hud_controls_wrap)
        hud_root.addWidget(self.hud_stats_wrap)

        self._reposition_hud()
        return container

    def _reposition_hud(self):
        if hasattr(self, "toolbar") and self.toolbar and hasattr(self, "session_widget"):
            self.toolbar.adjustSize()
            sw = max(self.session_widget.width(), self.toolbar.width() + 16)
            x = max(8, (sw - self.toolbar.width()) // 2)
            self.toolbar.move(x, 12)

    # ------------------------------------------------------------------
    # SHORTCUTS & SYSTEM TRAY
    # ------------------------------------------------------------------
    def init_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self._focus_search)
        QShortcut(QKeySequence("Escape"), self, activated=self._handle_escape)

    def _focus_search(self):
        if self._active_page == self.PAGE_SESSION and hasattr(self, "session_widget") and self.session_widget.hasFocus():
            return
        if self.isFullScreen():
            self.toggle_fullscreen()
        if self._active_page != self.PAGE_DEVICES:
            self.navigate_to(self.PAGE_DEVICES)
        self.header_search.setFocus()
        self.header_search.selectAll()

    def _handle_escape(self):
        if self.isFullScreen():
            self.toggle_fullscreen()
        elif self._active_page == self.PAGE_SESSION and self.is_session_active:
            if self.session_widget.is_control_enabled:
                BRIDGE.sig_input_event.emit({"type": "special_key", "action": "escape"})
        elif self.header_search.hasFocus() and self.header_search.text():
            self.header_search.clear()

    def init_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(create_anydesk_icon(32), self)
        self.tray.setToolTip("Deskline - Enterprise Remote Desktop")

        tray_menu = QMenu()
        tray_menu.setStyleSheet("""
            QMenu { background-color: #182438; border: 1px solid #344761; color: #f4f7ff; padding: 6px; }
            QMenu::item { padding: 6px 14px; border-radius: 4px; }
            QMenu::item:selected { background-color: #306be1; }
        """)
        act_open = tray_menu.addAction("Open Deskline")
        act_open.triggered.connect(self.showNormal)
        act_copy = tray_menu.addAction("Copy Deskline ID")
        act_copy.triggered.connect(self.copy_address)
        tray_menu.addSeparator()
        act_exit = tray_menu.addAction("Exit")
        act_exit.triggered.connect(self.close)

        self.tray.setContextMenu(tray_menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self.showNormal()
            self.activateWindow()

    # ------------------------------------------------------------------
    # SIGNALS & BACKEND STATE SYNC
    # ------------------------------------------------------------------
    def connect_signals(self):
        BRIDGE.sig_status_updated.connect(self.on_status_updated)
        BRIDGE.sig_peers_updated.connect(self.on_peers_updated)
        BRIDGE.sig_frame_ready.connect(self.on_frame_received)
        BRIDGE.sig_telemetry_update.connect(self.on_telemetry_update)
        BRIDGE.sig_session_started.connect(self.on_session_started)
        BRIDGE.sig_session_connected.connect(self.on_session_connected)
        BRIDGE.sig_session_ended.connect(self.on_session_ended)
        BRIDGE.sig_approval_requested.connect(self.on_approval_requested)
        BRIDGE.sig_remote_clipboard.connect(self.on_remote_clipboard)
        BRIDGE.sig_toast.connect(self.on_toast)

    @pyqtSlot(str, bool)
    def on_remote_clipboard(self, text: str, requested: bool):
        if not requested and not self.auto_clipboard_sync:
            return
        clean_text = str(text or "")
        if clean_text:
            try:
                QApplication.clipboard().setText(clean_text)
                self._last_remote_clipboard_text = clean_text
                self.toast.show_message(f"Copied {len(clean_text)} chars from remote desktop", "success")
            except Exception as exc:
                self.toast.show_message(f"Local clipboard error: {exc}", "error")
        elif requested:
            self.toast.show_message("Remote desktop clipboard has no text", "info")

    @pyqtSlot(str, str)
    def on_toast(self, message: str, level: str):
        self.toast.show_message(message, level)

    @pyqtSlot(int)
    def on_telemetry_update(self, rtt_ms: int):
        self.current_rtt_ms = max(0, int(rtt_ms))
        self._refresh_telemetry_views()

    @pyqtSlot(QImage)
    def on_frame_received(self, image: QImage):
        if hasattr(self, "session_widget"):
            self.session_widget.update_frame(image)
            self._refresh_telemetry_views()

    @pyqtSlot(dict)
    def on_status_updated(self, data: dict):
        """Sync ID, non-loopback LAN URLs, Always-On WAN state, Private Share Link, Telemetry, Firewall, PIN, and Approval."""
        self.update_status(data)

    @pyqtSlot(dict)
    def update_status(self, state: dict):
        """Read SERVER_STATE fields cleanly and update cached GUI views."""
        if not isinstance(state, dict):
            return
        data = state

        if data.get("raw_id") or data.get("numeric_id"):
            self.raw_id = str(data.get("raw_id") or data.get("numeric_id"))
        if data.get("formatted_id"):
            self.current_id = format_desk_id(str(data["formatted_id"]))
        elif self.raw_id:
            self.current_id = format_desk_id(self.raw_id)
        self.lbl_address.setText(self.current_id)
        ready = len(re.sub(r"\D", "", self.current_id)) in (9, 12)
        self.btn_copy.setEnabled(ready)
        self.btn_mobile_copy_id.setEnabled(ready)
        self.btn_hc_copy_id.setEnabled(ready)
        if hasattr(self, "lbl_mobile_desk_id"):
            self.lbl_mobile_desk_id.setText(self.current_id)

        if data.get("port"):
            try:
                self.port = int(data["port"])
            except Exception:
                pass
        if data.get("host_os"):
            self.host_os = str(data["host_os"])

        # Non-loopback LAN URLs only (NEVER 127.0.0.1)
        if any(k in data for k in ("lan_ips", "lan_ip", "lan")):
            self.lan_urls = extract_shareable_lan_urls(data)
            if self.lan_urls:
                self.lan_ip = self.lan_urls[0].replace("http://", "")
            else:
                self.lan_ip = ""

        # WAN tunnel status & state
        if any(k in data for k in ("wan_url", "wan_active", "wan_state")):
            wan_url = str(data.get("wan_url") or "").strip()
            wan_active = bool(data.get("wan_active", False) or wan_url)
            raw_wan_state = str(data.get("wan_state") or "").strip().lower()
            if wan_active and wan_url:
                self.active_wan_url = wan_url
                self.wan_state = "online"
            else:
                self.active_wan_url = ""
                self.wan_state = raw_wan_state if raw_wan_state in ("connecting", "reconnecting", "retrying", "error", "disabled") else "connecting"

        # Approval, PIN & quality preset status
        if "approval_mode" in data:
            self.approval_mode = bool(data["approval_mode"])
        elif "require_approval" in data:
            self.approval_mode = bool(data["require_approval"])
        self.toggle_approval.setChecked(self.approval_mode, emit_signal=False)

        if "pin_required" in data:
            self.pin_required = bool(data["pin_required"])
        elif "pin" in data:
            self.pin_required = bool(data["pin"])

        if "firewall_allowed" in data:
            fw = data["firewall_allowed"]
            self.firewall_allowed = None if fw is None else bool(fw)

        if "quality_preset" in data and data["quality_preset"]:
            preset_map = {key: idx for idx, (key, _hud, _settings) in enumerate(QUALITY_PRESET_SPECS)}
            q_idx = preset_map.get(str(data["quality_preset"]).strip().lower())
            if q_idx is not None and not self._syncing_quality:
                self._syncing_quality = True
                try:
                    if self.combo_default_quality.currentIndex() != q_idx:
                        self.combo_default_quality.setCurrentIndex(q_idx)
                    if self.combo_quality.currentIndex() != q_idx:
                        self.combo_quality.setCurrentIndex(q_idx)
                finally:
                    self._syncing_quality = False

        # Private Share Link fields
        if "invite_url" in data:
            self.invite_url = str(data.get("invite_url") or "").strip()
        if "invite_url_wan" in data:
            self.invite_url_wan = str(data.get("invite_url_wan") or "").strip()
        if "invite_url_lan" in data:
            self.invite_url_lan = str(data.get("invite_url_lan") or "").strip()
        if "invite_active" in data:
            self.invite_active = bool(data["invite_active"])
        if "invite_single_use" in data:
            self.invite_single_use = bool(data["invite_single_use"])
        if "invite_require_approval" in data:
            self.invite_require_approval = bool(data["invite_require_approval"])
        if "invite_expiry_seconds" in data:
            try:
                self.invite_expiry_seconds = max(0, int(data.get("invite_expiry_seconds") or 0))
            except Exception:
                self.invite_expiry_seconds = 0
        if "invite_expires_at" in data:
            exp_at = data.get("invite_expires_at")
            try:
                self.invite_expires_at = float(exp_at) if exp_at is not None else None
            except Exception:
                self.invite_expires_at = None
        if "invite_expired" in data:
            self.invite_expired = bool(data["invite_expired"])
        elif self.invite_expires_at is not None and not self.invite_active and time.time() >= self.invite_expires_at:
            self.invite_expired = True
        elif self.invite_active:
            self.invite_expired = False
        if "invite_status" in data:
            self.invite_status_override = str(data.get("invite_status") or "").strip().lower()
            if self.invite_status_override == "expired":
                self.invite_expired = True
            elif self.invite_status_override == "active":
                self.invite_expired = False

        # Sync Settings Invite links controls without re-emitting
        if any(k in data for k in ("invite_single_use", "invite_require_approval", "invite_expiry_seconds")):
            self._sync_invite_security_controls()

        # Live Gaming / Capture / Codec Telemetry fields
        if "capture_backend" in data:
            cb = str(data.get("capture_backend") or "").strip()
            self.capture_backend = cb.upper() if cb else "--"
        if "video_codec" in data:
            self.video_codec = format_codec_label(str(data.get("video_codec") or ""))
        if "current_fps" in data:
            try:
                self.server_fps = max(0, int(round(float(data.get("current_fps") or 0))))
            except Exception:
                pass
        raw_rtt = data.get("current_rtt_ms", data.get("rtt_ms"))
        if raw_rtt is not None:
            try:
                self.current_rtt_ms = max(0, int(raw_rtt))
            except Exception:
                pass
        if "foreground_game" in data:
            self.foreground_game = str(data.get("foreground_game") or "").strip()
        if "foreground_category" in data:
            cat = str(data.get("foreground_category") or "").strip().lower()
            self.foreground_category = cat or "desktop"
        if "stream_mode" in data:
            self.stream_mode = str(data.get("stream_mode") or "gaming").strip().lower()
        if "stream_resolution" in data:
            self.stream_resolution = str(data.get("stream_resolution") or "native").strip().lower()
        if "auto_scale_resolution" in data:
            self.auto_scale_resolution = bool(data.get("auto_scale_resolution", False))
        if "stream_target_fps" in data:
            try:
                self.stream_target_fps = max(1, int(data.get("stream_target_fps") or 60))
            except Exception:
                pass
        if "stream_bitrate_mbps" in data:
            try:
                self.stream_bitrate_mbps = max(1, int(data.get("stream_bitrate_mbps") or 25))
            except Exception:
                pass
        if "stream_codec" in data:
            self.stream_codec = str(data.get("stream_codec") or "auto").strip().lower()
        if "output_resolution" in data:
            self.output_resolution = str(data.get("output_resolution") or "--").strip()
        if "capture_ms" in data:
            try:
                self.capture_ms = max(0.0, float(data.get("capture_ms") or 0.0))
            except Exception:
                pass
        if "encode_ms" in data:
            try:
                self.encode_ms = max(0.0, float(data.get("encode_ms") or 0.0))
            except Exception:
                pass
        if "effective_bitrate_mbps" in data:
            try:
                self.effective_bitrate_mbps = max(0.0, float(data.get("effective_bitrate_mbps") or 0.0))
            except Exception:
                pass
        if "transport_mode" in data:
            self.transport_mode = str(data.get("transport_mode") or "p2p_auto").strip().lower()
        if "congestion_state" in data:
            self.congestion_state = str(data.get("congestion_state") or "optimal").strip().lower()
        if "active_bitrate_mbps" in data:
            try:
                self.active_bitrate_mbps = max(4, int(data.get("active_bitrate_mbps") or self.stream_bitrate_mbps))
            except Exception:
                pass
        if any(
            k in data
            for k in ("stream_mode", "stream_resolution", "auto_scale_resolution", "stream_target_fps", "stream_bitrate_mbps")
        ):
            self._sync_stream_config_controls()
        if "is_admin" in data:
            self.is_admin = bool(data["is_admin"])
        if "input_privilege" in data:
            self.input_privilege = str(data.get("input_privilege") or "STANDARD").upper()
        if "input_blocked" in data:
            self.input_blocked = bool(data["input_blocked"])
        if "blocked_process" in data:
            self.blocked_process = str(data.get("blocked_process") or "")
        if "idd_installed" in data:
            self.idd_installed = bool(data["idd_installed"])
        if "display_mode_overridden" in data:
            self.display_mode_overridden = bool(data["display_mode_overridden"])
        if "active_display_mode" in data:
            mode_val = str(data.get("active_display_mode") or "").strip()
            self.active_display_mode = mode_val or "1920x1080 @ 60Hz"
        if "audio_muted" in data:
            self.audio_muted = bool(data["audio_muted"])
        if "audio_available" in data:
            self.audio_available = bool(data["audio_available"])
        if "audio_device" in data:
            self.audio_device = str(data.get("audio_device") or "").strip()
        if "active_sessions" in data:
            raw_sessions = data.get("active_sessions")
            self._refresh_active_sessions_ui(raw_sessions if isinstance(raw_sessions, list) else [])

        self._refresh_security_indicators()
        self._refresh_invite_views()
        self._refresh_connectivity_views()
        self._refresh_telemetry_views()
        self._refresh_display_views()

    @staticmethod
    def _format_session_duration(seconds: int) -> str:
        secs = max(0, int(seconds))
        hours, rem = divmod(secs, 3600)
        mins, s = divmod(rem, 60)
        if hours > 0:
            return f"{hours:02d}:{mins:02d}:{s:02d}"
        return f"{mins:02d}:{s:02d}"

    def _clear_vbox(self, box: QVBoxLayout) -> None:
        while box.count():
            item = box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif item.layout() is not None:
                while item.layout().count():
                    sub = item.layout().takeAt(0)
                    sw = sub.widget()
                    if sw is not None:
                        sw.hide()
                        sw.setParent(None)
                        sw.deleteLater()

    def _tick_active_session_durations(self) -> None:
        if not self._active_sessions and not self.is_session_active:
            self.session_tick_timer.stop()
            return
        now = time.monotonic()
        for sid, (lbl, started_mono) in list(self._session_duration_labels.items()):
            try:
                lbl.setText(self._format_session_duration(int(max(0.0, now - started_mono))))
            except Exception:
                pass
        for lbl, started_mono in list(self._extra_duration_labels):
            try:
                lbl.setText(self._format_session_duration(int(max(0.0, now - started_mono))))
            except Exception:
                pass
        if self.is_session_active and self._outgoing_session_started_mono > 0 and hasattr(self, "lbl_session_duration"):
            try:
                self.lbl_session_duration.setText(
                    self._format_session_duration(int(max(0.0, now - self._outgoing_session_started_mono)))
                )
            except Exception:
                pass

    def _on_host_back_home(self) -> None:
        self._host_page_dismissed = True
        self.navigate_to(self.PAGE_CONNECT)

    def _build_active_session_row(self, s: dict, now_mono: float, track_primary_key: bool = False, compact: bool = False) -> QFrame:
        sid = str(s.get("session_id", ""))
        dev_label = str(s.get("device_label") or "Deskline Viewer")
        peer_ip = str(s.get("peer_ip") or "")
        transport = str(s.get("transport") or "WebSocket")
        mode = str(s.get("mode") or "gaming").title()
        dur_sec = max(0, int(s.get("duration_sec") or 0))
        input_locked = bool(s.get("input_locked", False))
        audio_muted = bool(s.get("audio_muted", False))

        row_frame = QFrame()
        row_frame.setObjectName("flatRow")
        row_frame.setMinimumWidth(0)
        layout = QVBoxLayout(row_frame)
        pad = 5 if compact else 10
        layout.setContentsMargins(0, pad, 0, pad)
        layout.setSpacing(6 if compact else 10)
        row_lay = QHBoxLayout()
        row_lay.setSpacing(8)
        layout.addLayout(row_lay)

        dot = QLabel("●")
        dot.setStyleSheet(f"color: #43d4a4; font-size: {'9px' if compact else '10px'};")
        row_lay.addWidget(dot)

        info_col = QVBoxLayout()
        info_col.setSpacing(1 if compact else 2)
        lbl_dev = QLabel(dev_label)
        lbl_dev.setStyleSheet(f"color: #f4f7ff; font-size: {'12px' if compact else '13px'}; font-weight: 700;")
        lbl_dev.setMinimumWidth(0)
        lbl_dev.setTextFormat(Qt.PlainText)
        lbl_dev.setWordWrap(True)
        lbl_dev.setToolTip(dev_label)
        info_col.addWidget(lbl_dev)

        lbl_dur = QLabel(self._format_session_duration(dur_sec))
        if track_primary_key:
            self._session_duration_labels[sid] = (lbl_dur, now_mono - dur_sec)
        else:
            self._extra_duration_labels.append((lbl_dur, now_mono - dur_sec))

        meta_text = transport if compact else f"{peer_ip}  ·  {transport}  ·  {mode}"
        lbl_meta = QLabel(meta_text)
        lbl_meta.setTextFormat(Qt.PlainText)
        lbl_meta.setStyleSheet("color: #b6c6dc; font-size: 12px;")
        lbl_meta.setWordWrap(True)
        info_col.addWidget(lbl_meta)
        row_lay.addLayout(info_col, stretch=1)
        lbl_dur.setObjectName("pillTelemetry")
        lbl_dur.setToolTip("Connected duration")
        row_lay.addWidget(lbl_dur)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        layout.addLayout(actions)
        btn_cls = "btnCompact" if compact else "btnSecondary"
        btn_view = QPushButton("View-Only: ON" if input_locked else "View-Only")
        btn_view.setObjectName(btn_cls)
        btn_view.setCursor(QCursor(Qt.PointingHandCursor))
        btn_view.setToolTip("Block or allow remote mouse, touch, and keyboard input for this viewer")
        if input_locked:
            btn_view.setStyleSheet(
                "background-color: #451a03; border: 1px solid #f59e0b; color: #fde68a; "
                f"border-radius: 6px; padding: {'4px 6px' if compact else '6px 10px'}; font-size: {'10px' if compact else '12px'}; font-weight: 700;"
            )
        btn_view.clicked.connect(
            lambda checked=False, s_id=sid, lock_val=(not input_locked): self._on_session_option_toggled(
                s_id, input_locked=lock_val
            )
        )
        actions.addWidget(btn_view)

        btn_mute = QPushButton("Muted" if audio_muted else "Mute")
        btn_mute.setObjectName(btn_cls)
        btn_mute.setCursor(QCursor(Qt.PointingHandCursor))
        btn_mute.setToolTip("Mute or unmute system audio streamed to this viewer")
        if audio_muted:
            btn_mute.setStyleSheet(
                "background-color: rgba(225, 29, 72, 0.16); border: 1px solid #c83646; color: #fecdd3; "
                f"border-radius: 6px; padding: {'4px 6px' if compact else '6px 10px'}; font-size: {'10px' if compact else '12px'}; font-weight: 700;"
            )
        btn_mute.clicked.connect(
            lambda checked=False, s_id=sid, mute_val=(not audio_muted): self._on_session_option_toggled(
                s_id, audio_muted=mute_val
            )
        )
        actions.addWidget(btn_mute)

        btn_disc = QPushButton("Disconnect")
        btn_disc.setObjectName("btnCompactDanger" if compact else "btnDangerGhost")
        btn_disc.setCursor(QCursor(Qt.PointingHandCursor))
        btn_disc.setToolTip("Terminate this remote session immediately")
        btn_disc.clicked.connect(
            lambda checked=False, s_id=sid: self._on_disconnect_session(s_id, disconnect_all=False)
        )
        actions.addWidget(btn_disc)
        return row_frame

    def _refresh_active_sessions_ui(self, sessions: List[dict]) -> None:
        if not hasattr(self, "active_sessions_body"):
            return
        norm_list = [dict(s) for s in (sessions or []) if isinstance(s, dict) and s.get("session_id")]
        self._active_sessions = norm_list
        count = len(norm_list)
        current_ids = {str(s.get("session_id", "")) for s in norm_list}
        new_incoming = current_ids - self._prev_incoming_ids
        self._prev_incoming_ids = current_ids

        sig = tuple(
            (
                str(s.get("session_id", "")),
                str(s.get("peer_ip", "")),
                str(s.get("device_label", "")),
                str(s.get("transport", "")),
                str(s.get("mode", "")),
                bool(s.get("input_locked", False)),
                bool(s.get("audio_muted", False)),
            )
            for s in norm_list
        )
        if sig == self._last_sessions_sig:
            return
        self._last_sessions_sig = sig
        self.workspace_tabs.setVisible(self.is_session_active or bool(count))

        self.lbl_active_sessions_pill.setText(f"{count} Active")
        self.lbl_active_sessions_pill.setObjectName("pillOnline" if count > 0 else "pillNeutral")
        self.lbl_active_sessions_pill.style().unpolish(self.lbl_active_sessions_pill)
        self.lbl_active_sessions_pill.style().polish(self.lbl_active_sessions_pill)
        self.btn_disconnect_all.setVisible(count > 0)

        self._session_duration_labels.clear()
        self._extra_duration_labels.clear()
        self._clear_vbox(self.active_sessions_body)
        if hasattr(self, "host_connected_sessions_body"):
            self._clear_vbox(self.host_connected_sessions_body)

        if count == 0:
            if not self.is_session_active:
                self.session_tick_timer.stop()
            if hasattr(self, "host_tab_wrap"):
                self.host_tab_wrap.setVisible(False)
            self._host_page_dismissed = False
            empty_box = QFrame()
            empty_box.setObjectName("emptySession")
            empty_lay = QHBoxLayout(empty_box)
            empty_lay.setContentsMargins(0, 3, 0, 3)
            lbl_empty = QLabel("No remote devices connected")
            lbl_empty.setStyleSheet("color: #94a3b8; font-size: 12px; font-weight: 600;")
            empty_lay.addWidget(lbl_empty)
            empty_lay.addStretch()
            self.active_sessions_body.addWidget(empty_box)
            if self._active_page == self.PAGE_HOST_CONNECTED:
                self.navigate_to(self.PAGE_CONNECT)
            return

        now_mono = time.monotonic()
        primary = norm_list[0]
        prim_label = str(primary.get("device_label") or "Deskline Viewer")
        prim_ip = str(primary.get("peer_ip") or "")
        prim_transport = str(primary.get("transport") or "WebSocket")
        prim_mode = str(primary.get("mode") or "gaming").title()
        prim_dur = max(0, int(primary.get("duration_sec") or 0))
        all_view_only = all(bool(s.get("input_locked", False)) for s in norm_list)
        all_muted = all(bool(s.get("audio_muted", False)) for s in norm_list)

        if hasattr(self, "host_tab_wrap"):
            self.tab_host_session.setText(
                f"● Connected ({count})"
            )
            self.tab_host_session.setToolTip(f"Incoming Session: {prim_label} ({prim_ip})")
            self.host_tab_wrap.setVisible(True)

        if hasattr(self, "lbl_host_conn_peer"):
            self.lbl_host_conn_peer.setText(
                prim_label if count == 1 else f"{prim_label} (+{count - 1})"
            )
            self.lbl_host_conn_peer.setToolTip(prim_label)
            self.lbl_host_conn_meta.setText(
                f"{prim_ip} · {prim_transport} · {prim_mode} Mode"
            )
            self.lbl_host_conn_duration.setText(self._format_session_duration(prim_dur))
            self._extra_duration_labels.append((self.lbl_host_conn_duration, now_mono - prim_dur))
            self.lbl_host_conn_count_pill.setText(f"{count} Active")
            self.lbl_host_conn_control.setText(
                "View-Only Locked" if all_view_only else "Interactive"
            )
            self.lbl_host_conn_control.setToolTip(self.lbl_host_conn_control.text())
            audio_note = "Muted" if (self.audio_muted or all_muted) else "WASAPI Live"
            self.lbl_host_conn_audio.setText(f"{audio_note} · Clip ON")
            self.lbl_host_conn_audio.setToolTip(self.lbl_host_conn_audio.text())

        self._sync_host_connected_cards()

        for s_idx, s in enumerate(norm_list):
            self.active_sessions_body.addWidget(
                self._build_active_session_row(s, now_mono, track_primary_key=True, compact=True)
            )
            if hasattr(self, "host_connected_sessions_body"):
                hc_row = self._build_active_session_row(s, now_mono, track_primary_key=False, compact=False)
                if s_idx == len(norm_list) - 1:
                    hc_row.setObjectName("hcRowLast")
                self.host_connected_sessions_body.addWidget(hc_row)

        if not self.session_tick_timer.isActive():
            self.session_tick_timer.start()

        if new_incoming and not self.is_session_active:
            self._host_page_dismissed = False
            self.navigate_to(self.PAGE_HOST_CONNECTED)

    def _post_session_api(self, endpoint: str, payload: dict, success_toast: str) -> None:
        port = int(self.port or 8088)

        def _worker() -> None:
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{endpoint}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=3.0) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
                try:
                    resp_obj = json.loads(raw) if raw else {}
                except Exception:
                    resp_obj = {}
                if isinstance(resp_obj, dict) and isinstance(resp_obj.get("sessions"), list):
                    BRIDGE.sig_status_updated.emit({"active_sessions": resp_obj["sessions"]})
                if success_toast:
                    BRIDGE.sig_toast.emit(success_toast, "info")
            except Exception as exc:
                BRIDGE.sig_toast.emit(f"Session action failed: {exc}", "error")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_disconnect_session(self, session_id: str, disconnect_all: bool = False) -> None:
        payload = {"all": True} if disconnect_all else {"session_id": str(session_id)}
        msg = "Disconnecting all active viewers..." if disconnect_all else "Disconnecting viewer session..."
        self._post_session_api("/api/sessions/disconnect", payload, msg)

    def _on_session_option_toggled(
        self,
        session_id: str,
        input_locked: Optional[bool] = None,
        audio_muted: Optional[bool] = None,
    ) -> None:
        payload: Dict[str, object] = {"session_id": str(session_id)}
        toast_msg = "Updated session policy"
        if input_locked is not None:
            payload["input_locked"] = bool(input_locked)
            toast_msg = "Session set to View-Only" if input_locked else "Remote input enabled for session"
        if audio_muted is not None:
            payload["audio_muted"] = bool(audio_muted)
            toast_msg = "Muted audio for session" if audio_muted else "Unmuted audio for session"
        self._post_session_api("/api/sessions/options", payload, toast_msg)

    def _on_host_toggle_all_input(self) -> None:
        if not self._active_sessions:
            return
        all_locked = all(bool(s.get("input_locked", False)) for s in self._active_sessions)
        target_locked = not all_locked
        for sess in list(self._active_sessions):
            sid = str(sess.get("session_id") or "")
            if sid:
                self._on_session_option_toggled(sid, input_locked=target_locked)

    def _sync_host_connected_cards(self) -> None:
        if not hasattr(self, "lbl_hc_host_id"):
            return
        self.lbl_hc_host_id.setText(self.current_id)
        if hasattr(self, "lbl_hc_network"):
            net_txt = "Internet tunnel · LAN" if self.active_wan_url else "LAN Direct"
            self.lbl_hc_network.setText(net_txt)
            self.lbl_hc_network.setToolTip(net_txt)
        if hasattr(self, "lbl_hc_priv"):
            priv_txt = "Administrator" if self.is_admin else "Standard User"
            self.lbl_hc_priv.setText(priv_txt)
            self.lbl_hc_priv.setToolTip("Unrestricted UIPI input active" if self.is_admin else "Standard privilege session")
        if hasattr(self, "lbl_hc_sec_sub"):
            self.lbl_hc_sec_sub.setText("Two-way clipboard · Access by Desk ID")
        if hasattr(self, "lbl_hc_sec_pill"):
            self.lbl_hc_sec_pill.setText("PIN set" if self.pin_required else "Approval on" if self.approval_mode else "Approval off")
            self.lbl_hc_sec_pill.setObjectName("pillOnline" if self.pin_required or self.approval_mode else "pillConnecting")
            self.lbl_hc_sec_pill.style().unpolish(self.lbl_hc_sec_pill)
            self.lbl_hc_sec_pill.style().polish(self.lbl_hc_sec_pill)

        sessions = self._active_sessions
        all_locked = bool(sessions) and all(bool(s.get("input_locked", False)) for s in sessions)
        if hasattr(self, "btn_hc_toggle_input"):
            self.btn_hc_toggle_input.setEnabled(bool(sessions))
            self.btn_hc_toggle_input.setText("Unlock All Input" if all_locked else "Lock All View-Only")
        if hasattr(self, "lbl_hc_input_sub"):
            self.lbl_hc_input_sub.setText(
                "All connected viewers are currently restricted to View-Only"
                if all_locked
                else "Keyboard, mouse and touch enabled for active viewers"
            )
        if hasattr(self, "btn_hc_toggle_audio"):
            self.btn_hc_toggle_audio.setText("Unmute Audio" if self.audio_muted else "Mute Host Audio")
        if hasattr(self, "lbl_hc_audio_sub"):
            if self.audio_muted:
                self.lbl_hc_audio_sub.setText("System audio muted for all connected viewers")
            elif self.audio_available:
                self.lbl_hc_audio_sub.setText("WASAPI 48 kHz stereo audio streaming")
            else:
                self.lbl_hc_audio_sub.setText("No WASAPI loopback audio device detected")
        if hasattr(self, "lbl_host_conn_audio"):
            all_muted = bool(sessions) and all(bool(s.get("audio_muted", False)) for s in sessions)
            audio_note = "Muted" if (self.audio_muted or all_muted) else ("WASAPI Live" if self.audio_available else "N/A")
            self.lbl_host_conn_audio.setText(f"{audio_note} · Clip ON")
            self.lbl_host_conn_audio.setToolTip(self.lbl_host_conn_audio.text())

    def _sync_invite_security_controls(self) -> None:
        """Sync Invite links Settings controls without emitting user-change signals."""
        if not hasattr(self, "combo_invite_expiry"):
            return
        self._syncing_invite_config = True
        try:
            self.toggle_invite_single_use.setChecked(self.invite_single_use, emit_signal=False)
            self.toggle_invite_require_approval.setChecked(self.invite_require_approval, emit_signal=False)
            target_secs = int(self.invite_expiry_seconds or 0)
            best_idx = 0
            best_diff = None
            for idx in range(self.combo_invite_expiry.count()):
                val = int(self.combo_invite_expiry.itemData(idx) or 0)
                if val == target_secs:
                    best_idx = idx
                    break
                diff = abs(val - target_secs)
                if best_diff is None or diff < best_diff:
                    best_diff = diff
                    best_idx = idx
            if self.combo_invite_expiry.currentIndex() != best_idx:
                self.combo_invite_expiry.setCurrentIndex(best_idx)
        finally:
            self._syncing_invite_config = False

    def _sync_stream_config_controls(self) -> None:
        """Sync High-FPS stream mode/res/fps/bitrate combos without re-emitting."""
        if not hasattr(self, "combo_stream_mode"):
            return
        self._syncing_stream_config = True
        try:
            idx_m = self.combo_stream_mode.findData(self.stream_mode)
            if idx_m >= 0:
                self.combo_stream_mode.setCurrentIndex(idx_m)
            idx_r = self.combo_stream_res.findData(self.stream_resolution)
            if idx_r >= 0:
                self.combo_stream_res.setCurrentIndex(idx_r)
            idx_f = self.combo_stream_fps.findData(int(self.stream_target_fps))
            if idx_f >= 0:
                self.combo_stream_fps.setCurrentIndex(idx_f)
            idx_b = self.combo_stream_bitrate.findData(int(self.stream_bitrate_mbps))
            if idx_b >= 0:
                self.combo_stream_bitrate.setCurrentIndex(idx_b)
            if hasattr(self, "chk_auto_scale_res"):
                self.chk_auto_scale_res.blockSignals(True)
                try:
                    self.chk_auto_scale_res.setChecked(bool(self.auto_scale_resolution))
                finally:
                    self.chk_auto_scale_res.blockSignals(False)
        finally:
            self._syncing_stream_config = False

    def _on_auto_scale_res_changed(self, _state: int = 0) -> None:
        if self._syncing_stream_config or not hasattr(self, "chk_auto_scale_res"):
            return
        checked = bool(self.chk_auto_scale_res.isChecked())
        self.auto_scale_resolution = checked
        payload = {
            "type": "set_stream_config",
            "auto_scale_resolution": checked,
        }
        toast_msg = (
            "Auto-Scale Resolution enabled (adapts under high latency)"
            if checked
            else "Auto-Scale Resolution disabled (resolution locked)"
        )
        if int(self.port or 0) > 0:
            self._post_session_api("/api/stream/config", payload, toast_msg)
        else:
            BRIDGE.sig_input_event.emit(payload)
            self.toast.show_message(toast_msg, "info")

    def _on_stream_config_changed(self, _index: int = 0) -> None:
        if self._syncing_stream_config or not hasattr(self, "combo_stream_mode"):
            return
        mode = str(self.combo_stream_mode.currentData() or "gaming")
        resolution = str(self.combo_stream_res.currentData() or "native")
        target_fps = int(self.combo_stream_fps.currentData() or 60)
        bitrate = int(self.combo_stream_bitrate.currentData() or 25)
        self.stream_mode = mode
        self.stream_resolution = resolution
        self.stream_target_fps = target_fps
        self.stream_bitrate_mbps = bitrate
        BRIDGE.sig_input_event.emit({
            "type": "set_stream_config",
            "mode": mode,
            "resolution": resolution,
            "target_fps": target_fps,
            "max_bitrate_mbps": bitrate,
        })
        self._refresh_telemetry_views()
        self.toast.show_message(
            f"Stream: {mode.title()} {resolution.upper()} @ {target_fps} FPS ({bitrate} Mbps)",
            "info",
        )

    def _is_shareable_url(self, url: str) -> bool:
        clean = str(url or "").strip()
        if not clean:
            return False
        low = clean.lower()
        if "127.0.0.1" in low or "://localhost" in low or "[::1]" in low:
            return False
        return True

    def _resolve_active_invite_url(self) -> str:
        """Return active invite URL (WAN preferred, LAN fallback), rejecting loopback URLs."""
        if not self.invite_active:
            return ""
        for candidate in (self.invite_url_wan, self.invite_url, self.invite_url_lan):
            if self._is_shareable_url(candidate):
                return candidate.strip()
        return ""

    def _get_invite_badge_info(self) -> Tuple[str, str]:
        """Return (label_text, objectName) for Private Share Link badge."""
        if self.invite_active is None:
            return ("Checking…", "pillNeutral")
        if not self.invite_active:
            if self.invite_expired or self.invite_status_override == "expired":
                return ("Expired", "pillConnecting")
            return ("Revoked", "pillRevoked")
        if self.invite_single_use:
            return ("Single-Use", "pillRecent")
        return ("Active", "pillOnline")

    def _refresh_invite_views(self) -> None:
        active_invite = self._resolve_active_invite_url()
        badge_text, badge_obj = self._get_invite_badge_info()
        sig = (
            self.invite_active,
            self.invite_expires_at,
            bool(self.invite_single_use),
            bool(self.invite_require_approval),
            bool(self.invite_expired),
            self.invite_status_override,
            active_invite,
            badge_text,
            badge_obj,
        )
        if sig == self._last_invite_sig:
            return
        self._last_invite_sig = sig
        if self.invite_active is None:
            hint = "Waiting for the host to start."
        elif not active_invite:
            hint = "Waiting for a network address." if self.invite_active else "Create a new link to invite someone."
        elif self.invite_require_approval:
            hint = "You approve each connection from this link."
        else:
            hint = "Anyone with this link can connect without approval."
        self.invite_access_hint.setText(hint)
        if active_invite and self.invite_expires_at:
            expiry = time.strftime("%d %b, %H:%M", time.localtime(self.invite_expires_at))
            badge_text += f" · Until {expiry}"

        if self.invite_active is None:
            box_text = "Checking invite link…"
        elif not self.invite_active:
            box_text = "Link expired. Choose New link." if badge_text == "Expired" else "Link off. Choose New link."
        elif active_invite:
            box_text = active_invite
        else:
            box_text = "Waiting for an address…"

        for view in self._invite_views:
            badge = view["badge"]
            badge.setText(badge_text)
            badge.setObjectName(badge_obj)
            badge.style().unpolish(badge)
            badge.style().polish(badge)

            url_box = view["url_box"]
            url_box.setText(box_text)
            url_box.setCursorPosition(0)
            view["btn_copy"].setEnabled(bool(active_invite))
            view["btn_regen"].setEnabled(self.invite_active is not None)
            view["btn_revoke"].setEnabled(bool(self.invite_active))

        if hasattr(self, "settings_invite_badge"):
            self.settings_invite_badge.setText(badge_text)
            self.settings_invite_badge.setObjectName(badge_obj)
            self.settings_invite_badge.style().unpolish(self.settings_invite_badge)
            self.settings_invite_badge.style().polish(self.settings_invite_badge)

    def _refresh_telemetry_views(self) -> None:
        fps_cmd = self.server_fps if self.server_fps > 0 else (
            self.session_widget.current_fps if hasattr(self, "session_widget") else 0
        )
        fps_hud = (
            self.session_widget.current_fps
            if hasattr(self, "session_widget") and self.session_widget.current_fps > 0
            else self.server_fps
        )
        rtt_text = f"{self.current_rtt_ms} ms" if self.current_rtt_ms is not None else "-- ms"
        cap_text = f"Capture: {self.capture_backend or '--'}"
        codec_text = f"Codec: {self.video_codec or '--'}"
        res_text = self.output_resolution or "--"
        if res_text == "--":
            res_text = self.stream_resolution.upper()
        enc_val = self.encode_ms if self.encode_ms > 0 else self.capture_ms
        enc_label_prefix = "Enc" if self.encode_ms > 0 else "Cap"
        enc_text = f"{enc_label_prefix}: {enc_val:.1f} ms" if enc_val > 0 else "Enc: -- ms"
        br_val = self.effective_bitrate_mbps if self.effective_bitrate_mbps > 0 else float(self.active_bitrate_mbps or self.stream_bitrate_mbps)
        cong_suffix = " (AIMD)" if self.congestion_state in ("congested", "recovering") else ""
        br_text = f"{br_val:.1f} Mbps{cong_suffix}"
        prof_label = {
            "p2p_lan": "P2P",
            "p2p_wan": "P2P",
            "turn_relay": "RELAY",
            "ws_tunnel": "TUNNEL",
            "ws_lan": "WS",
        }.get(self.transport_mode, "")
        prof_text = f"{self.stream_mode.title()} {self.stream_target_fps}Hz" + (f" · {prof_label}" if prof_label else "")
        game_text, game_obj, game_tip = format_game_category_badge(
            self.foreground_category, self.foreground_game
        )

        sig = (
            cap_text,
            codec_text,
            res_text,
            enc_text,
            br_text,
            prof_text,
            fps_cmd,
            fps_hud,
            rtt_text,
            game_text,
            game_obj,
            game_tip,
            bool(self.audio_muted),
            bool(self.audio_available),
            self.audio_device,
        )
        if sig == self._last_telemetry_sig:
            return
        self._last_telemetry_sig = sig

        if hasattr(self, "btn_host_audio_toggle"):
            if self.audio_muted:
                self.btn_host_audio_toggle.setText("WASAPI Audio: Muted")
            elif self.audio_available:
                self.btn_host_audio_toggle.setText("WASAPI Audio: ON")
            else:
                self.btn_host_audio_toggle.setText("WASAPI Audio: N/A")
            self.btn_host_audio_toggle.setChecked(bool(self.audio_muted))
            if self.audio_device:
                self.btn_host_audio_toggle.setToolTip(f"System Audio Device: {self.audio_device}")

        raw_cap = (self.capture_backend or "DXGI").upper()
        raw_codec = self.video_codec or "H264"

        if hasattr(self, "cmd_capture_chip"):
            self.cmd_capture_chip.setText(raw_cap)
            self.cmd_codec_chip.setText(raw_codec)
            if hasattr(self, "cmd_res_chip"):
                self.cmd_res_chip.setText(f"{res_text} · {fps_cmd} FPS")
            self.cmd_fps_chip.setText(f"{fps_cmd} FPS")
            if hasattr(self, "cmd_encode_chip"):
                self.cmd_encode_chip.setText(enc_text)
            if hasattr(self, "cmd_bitrate_chip"):
                self.cmd_bitrate_chip.setText(br_text)
            self.cmd_rtt_chip.setText(rtt_text)
            if hasattr(self, "cmd_profile_chip"):
                self.cmd_profile_chip.setText(prof_text)
            self.cmd_game_badge.setText(game_text)
            self.cmd_game_badge.setObjectName(game_obj)
            self.cmd_game_badge.setToolTip(game_tip)

        if hasattr(self, "stat_fps_label"):
            self.stat_fps_label.setText(f"{fps_hud} FPS")
            self.stat_rtt_label.setText(rtt_text)
            self.stat_capture_label.setText(cap_text)
            self.stat_codec_label.setText(codec_text)
            if hasattr(self, "stat_res_label"):
                self.stat_res_label.setText(res_text)
            if hasattr(self, "stat_encode_label"):
                self.stat_encode_label.setText(enc_text)
            if hasattr(self, "stat_bitrate_label"):
                self.stat_bitrate_label.setText(br_text)
            self.stat_game_badge.setText(game_text)
            self.stat_game_badge.setObjectName(game_obj)
            self.stat_game_badge.setToolTip(game_tip)
            self.stat_game_badge.style().unpolish(self.stat_game_badge)
            self.stat_game_badge.style().polish(self.stat_game_badge)
            self._reposition_hud()

        if hasattr(self, "lbl_host_conn_stream"):
            stream_val = f"{res_text} · {fps_cmd} FPS"
            engine_val = f"{raw_cap} · {raw_codec}"
            self.lbl_host_conn_stream.setText(stream_val)
            self.lbl_host_conn_stream.setToolTip(stream_val)
            self.lbl_host_conn_engine.setText(engine_val)
            self.lbl_host_conn_engine.setToolTip(engine_val)
            if hasattr(self, "lbl_host_conn_latency"):
                lat_val = f"{rtt_text} · {prof_text}"
                self.lbl_host_conn_latency.setText(lat_val)
                self.lbl_host_conn_latency.setToolTip(lat_val)
        self._sync_host_connected_cards()

    def _on_privilege_chip_clicked(self):
        if self.is_admin:
            self.toast.show_message("Running as Administrator (unrestricted UIPI touch/scancode input active).", "success")
            return
        BRIDGE.sig_request_admin_elevation.emit()

    def _refresh_security_indicators(self):
        sec_sig = (
            bool(self.approval_mode),
            bool(self.pin_required),
            bool(self.is_admin),
            bool(self.input_blocked),
            self.blocked_process,
        )
        if sec_sig == self._last_sec_sig:
            return
        self._last_sec_sig = sec_sig

        if hasattr(self, "privilege_chip"):
            if self.is_admin:
                self.privilege_chip.setText("Admin")
                self.privilege_chip.setToolTip("Running as Administrator — touch & game input unlocked across restricted Windows apps.")
            elif self.input_blocked:
                proc = self.blocked_process or "Elevated App"
                self.privilege_chip.setText(f"Unlock ({proc[:12]})")
                self.privilege_chip.setToolTip(f"Input blocked by {proc}. Click to relaunch Deskline as Administrator.")
            else:
                self.privilege_chip.setText("Run as admin")
                self.privilege_chip.setToolTip("Click to relaunch as Administrator for Task Manager & elevated/restricted Windows apps.")
            self.privilege_chip.setProperty("admin", self.is_admin)
            self.privilege_chip.style().unpolish(self.privilege_chip)
            self.privilege_chip.style().polish(self.privilege_chip)

        chip_text = "Access PIN set" if self.pin_required else (
            "Approval on" if self.approval_mode else "Approval off"
        )
        is_secure = self.approval_mode or self.pin_required

        self.security_chip.setText(chip_text)
        self.security_chip.setProperty("secure", is_secure)
        self.security_chip.style().unpolish(self.security_chip)
        self.security_chip.style().polish(self.security_chip)

        self.settings_sec_badge.setText(chip_text)
        self.settings_sec_badge.setObjectName("pillOnline" if is_secure else "pillConnecting")
        self.settings_sec_badge.style().unpolish(self.settings_sec_badge)
        self.settings_sec_badge.style().polish(self.settings_sec_badge)

        self.lbl_approval_hint.setText(
            "The PIN takes priority until you remove it." if self.pin_required else
            "Ask before allowing connections by Desk ID." if self.approval_mode else
            "Anyone with your Desk ID can connect without asking."
        )
        self.btn_clear_pin.setEnabled(self.pin_required)
        self.lbl_pin_status.setText("PIN set" if self.pin_required else "Not set")
        self.lbl_pin_status.setObjectName("pillOnline" if self.pin_required else "pillNeutral")
        self.lbl_pin_status.style().unpolish(self.lbl_pin_status)
        self.lbl_pin_status.style().polish(self.lbl_pin_status)

    def _refresh_connectivity_views(self):
        active_invite = self._resolve_active_invite_url()
        conn_sig = (
            self.active_wan_url,
            self.wan_state,
            tuple(self.lan_urls),
            self.firewall_allowed,
            self.port,
            active_invite,
            bool(self.invite_active),
        )
        if conn_sig == self._last_conn_sig:
            return
        self._last_conn_sig = conn_sig

        wan_online = bool(self.active_wan_url)
        state_label = "● Online" if wan_online else {
            "disabled": "Local network only",
            "error": "Internet unavailable",
            "reconnecting": "Reconnecting…",
            "retrying": "Reconnecting…",
        }.get(self.wan_state, "Going online…")

        # Top bar status
        self.rail_global_pill.setText(state_label)
        self.rail_global_pill.setProperty("online", wan_online)
        self.rail_global_pill.style().unpolish(self.rail_global_pill)
        self.rail_global_pill.style().polish(self.rail_global_pill)
        self.rail_global_pill.setToolTip(
            self.active_wan_url if wan_online else state_label
        )

        for badge in (self.mobile_wan_pill, self.settings_wan_pill):
            badge.setText(state_label)
            badge.setObjectName("pillOnline" if wan_online else "pillConnecting")
            badge.style().unpolish(badge)
            badge.style().polish(badge)

        for box in (self.mobile_wan_url_box, self.settings_wan_url):
            box.setText(self.active_wan_url or state_label)
            box.setCursorPosition(0)
        self.btn_mobile_copy_wan.setEnabled(wan_online)

        # QR target: Active Private Share Link (WAN preferred, LAN fallback) -> Global HTTPS -> LAN -> ""
        qr_target = active_invite or self.active_wan_url or (self.lan_urls[0] if self.lan_urls else "")
        self.connect_qr.setUrl(qr_target)
        self.mobile_qr.setUrl(qr_target)

        if active_invite:
            qr_label, qr_style = "Invite link", "pillOnline"
        elif self.active_wan_url:
            qr_label, qr_style = "Internet address", "pillOnline"
        elif self.lan_urls:
            qr_label, qr_style = "Local address", "pillRecent"
        else:
            qr_label, qr_style = "Waiting for an address…", "pillConnecting"
        self.lbl_mobile_qr_source.setText(qr_label)
        self.lbl_mobile_qr_source.setObjectName(qr_style)
        self.lbl_mobile_qr_source.style().unpolish(self.lbl_mobile_qr_source)
        self.lbl_mobile_qr_source.style().polish(self.lbl_mobile_qr_source)

        # Populate Local Wi-Fi URL list on Mobile & Web page
        self._render_mobile_lan_list()

        # Windows Firewall Badge
        if self.firewall_allowed is True:
            self.lbl_firewall_badge.setText(f"Status: Allowed (TCP :{self.port} Inbound Open)")
            self.lbl_firewall_badge.setStyleSheet("color: #43d4a4; font-size: 11px; font-weight: 700;")
        elif self.firewall_allowed is False:
            self.lbl_firewall_badge.setText(f"Status: Blocked / Rule Missing for TCP :{self.port}")
            self.lbl_firewall_badge.setStyleSheet("color: #fbbf24; font-size: 11px; font-weight: 700;")
        else:
            self.lbl_firewall_badge.setText(f"Status: Click to ensure TCP :{self.port} is allowed")
            self.lbl_firewall_badge.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: 600;")

        self._sync_host_connected_cards()

    def _render_mobile_lan_list(self):
        current_urls = list(self.lan_urls)
        if current_urls == self._last_rendered_lan_urls:
            return
        self._last_rendered_lan_urls = current_urls

        while self.mobile_lan_list_layout.count():
            item = self.mobile_lan_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        if not current_urls:
            empty_lbl = QLabel("No non-loopback LAN IP detected (127.0.0.1 is hidden).")
            empty_lbl.setStyleSheet("color: #64748b; font-size: 12px;")
            self.mobile_lan_list_layout.addWidget(empty_lbl)
            return

        for url in current_urls:
            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(8)
            box = QLineEdit(url)
            box.setObjectName("monoUrlBox")
            box.setReadOnly(True)
            box.setMinimumWidth(0)
            row_l.addWidget(box, stretch=1)

            btn = QPushButton("Copy")
            btn.setObjectName("btnSecondary")
            btn.setCursor(QCursor(Qt.PointingHandCursor))
            btn.clicked.connect(lambda checked, u=url: self._copy_text(u, f"Copied LAN URL: {u}"))
            row_l.addWidget(btn)
            self.mobile_lan_list_layout.addWidget(row_w)

    @pyqtSlot(list)
    def on_peers_updated(self, peers: list):
        formatted: List[dict] = []
        for peer in peers or []:
            pid = str(peer.get("id", "")).strip()
            if not pid or pid == self.raw_id:
                continue
            fmt_id = str(peer.get("formatted_id") or format_desk_id(pid))
            ip_val = str(peer.get("ip", "")).strip()
            port_val = peer.get("port", 8088)
            host_os = str(peer.get("host_os") or "Desktop")
            addr_str = f"{ip_val}:{port_val}" if is_non_loopback_ip(ip_val) else fmt_id
            default_desk_name = f"Desk {fmt_id}" if len(re.sub(r"\D", "", pid)) in (9, 12) else pid
            formatted.append({
                "id": pid,
                "formatted_id": fmt_id,
                "name": peer.get("name") or default_desk_name,
                "host_os": host_os,
                "ip": addr_str,
                "source": "LAN",
            })

        new_sig = [(p["id"], p["ip"], p["host_os"], p["name"]) for p in formatted]
        old_sig = [(p["id"], p["ip"], p["host_os"], p["name"]) for p in self._live_peers]
        if new_sig != old_sig:
            self._live_peers = formatted
            self.render_peer_cards()
            self.render_quick_connect_strip()

    @pyqtSlot(str, str, str)
    def on_approval_requested(self, req_id: str, client_ip: str, req_time: str):
        if req_id in self._approval_dialogs:
            return
        self.showNormal()
        self.activateWindow()
        box = QMessageBox(self)
        box.setWindowTitle("Deskline - Incoming Connection Authorization")
        box.setIcon(QMessageBox.Question)
        box.setText(f"Remote device ({client_ip}) is requesting desktop control.")
        box.setInformativeText(f"Requested at {req_time}. Accept this session? (Auto-expires in 44s)")
        btn_accept = box.addButton("Accept", QMessageBox.AcceptRole)
        box.addButton("Reject", QMessageBox.RejectRole)
        box.setDefaultButton(btn_accept)
        box.setModal(False)
        box.setAttribute(Qt.WA_DeleteOnClose, True)

        resolved = [False]
        self._approval_dialogs[req_id] = box

        def _finalize(accepted: bool):
            if resolved[0]:
                return
            resolved[0] = True
            self._approval_dialogs.pop(req_id, None)
            BRIDGE.sig_approval_response.emit(req_id, accepted)

        box.finished.connect(lambda _res: _finalize(box.clickedButton() == btn_accept))

        def _auto_timeout():
            if not resolved[0] and req_id in self._approval_dialogs:
                _finalize(False)
                try:
                    box.close()
                except Exception:
                    pass

        QTimer.singleShot(44000, _auto_timeout)
        box.show()
        box.raise_()

    @pyqtSlot(str)
    def on_session_started(self, label: str):
        self.toast.hide()
        self.is_session_active = True
        self.pin_disclosure.setChecked(False)
        self._outgoing_session_started_mono = time.monotonic()
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Connect")
        self.session_widget.reset_stream(f"Connecting to {label}...")
        self.tab_session.setText("Remote desktop")
        self.tab_session.setToolTip(f"Active Session: {label}")
        if hasattr(self, "lbl_session_connected_badge"):
            self.lbl_session_connected_badge.setObjectName("pillConnecting")
            self.lbl_session_connected_badge.style().polish(self.lbl_session_connected_badge)
            self.lbl_session_connected_badge.setText("Connecting…")
            self.lbl_session_connected_badge.setToolTip(f"Connecting to {label}")
        if hasattr(self, "lbl_session_duration"):
            self.lbl_session_duration.setText("00:00")
        if not self.session_tick_timer.isActive():
            self.session_tick_timer.start()
        self.workspace_tabs.setVisible(True)
        self.session_tab_wrap.setVisible(True)
        self.navigate_to(self.PAGE_SESSION)
        self._reposition_hud()

    @pyqtSlot(dict)
    def on_session_connected(self, payload: dict):
        if not isinstance(payload, dict) or not self.is_session_active:
            return
        host_name = str(payload.get("host_name") or "").strip()
        host_id = str(payload.get("host_id") or "").strip()
        target = str(payload.get("target") or "").strip()
        display = host_name or host_id or target or "Remote PC"
        self.session_widget.status_message = f"Connected to {display}"
        self.session_widget.update()
        short_lbl = display if len(display) <= 18 else display[:15] + "..."
        self.tab_session.setText("Remote desktop")
        self.tab_session.setToolTip(f"Connected to {display}" + (f" ({host_id})" if host_id else ""))
        if hasattr(self, "lbl_session_connected_badge"):
            badge_txt = f"● Connected: {short_lbl}" + (f" ({host_id})" if host_id and host_id != short_lbl else "")
            self.lbl_session_connected_badge.setObjectName("pillOnline")
            self.lbl_session_connected_badge.style().polish(self.lbl_session_connected_badge)
            self.lbl_session_connected_badge.setText(badge_txt)
            self.lbl_session_connected_badge.setToolTip(f"Connected to {display}" + (f" • {host_id}" if host_id else ""))
            self._reposition_hud()

    @pyqtSlot(str)
    def on_session_ended(self, reason: str):
        self.is_session_active = False
        self._outgoing_session_started_mono = 0.0
        if not self._active_sessions:
            self.session_tick_timer.stop()
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Connect")
        if hasattr(self, "lbl_session_connected_badge"):
            self.lbl_session_connected_badge.setText("Disconnected")
        if hasattr(self, "lbl_session_duration"):
            self.lbl_session_duration.setText("00:00")
        if self.isFullScreen():
            self.showNormal()
            self.btn_fs.setChecked(False)
            self.nav_rail.setVisible(True)
            self.top_bar.setVisible(True)
        self.session_tab_wrap.setVisible(False)
        self.workspace_tabs.setVisible(bool(self._active_sessions))
        self.navigate_to(self.PAGE_CONNECT)
        if reason and reason != "user_exit":
            self.toast.show_message(f"Session ended: {reason}", "error", 3600)

    # ------------------------------------------------------------------
    # NAVIGATION & SEARCH FILTERING
    # ------------------------------------------------------------------
    def navigate_to(self, page_idx: int):
        self.toast.hide()
        self._active_page = page_idx
        self.stack.setCurrentIndex(page_idx)

        titles = {
            self.PAGE_CONNECT: "Connect",
            self.PAGE_DEVICES: "Devices",
            self.PAGE_MOBILE: "Mobile & Web",
            self.PAGE_SETTINGS: "Settings",
            self.PAGE_SESSION: "Session",
            self.PAGE_HOST_CONNECTED: "Connected Session",
        }
        self.lbl_page_title.setText(titles.get(page_idx, "Deskline"))

        for idx, btn in self.nav_buttons.items():
            is_act = (idx == page_idx)
            btn.setProperty("active", is_act)
            icon_kind = {
                self.PAGE_CONNECT: "connect",
                self.PAGE_DEVICES: "devices",
                self.PAGE_MOBILE: "mobile",
                self.PAGE_SETTINGS: "settings",
            }[idx]
            btn.setIcon(create_nav_icon(icon_kind, "#b3d3ff" if is_act else "#b6c6dc", 20))
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        if hasattr(self, "tab_home"):
            home_act = page_idx in (self.PAGE_CONNECT, self.PAGE_DEVICES, self.PAGE_MOBILE, self.PAGE_SETTINGS)
            self.tab_home.setProperty("active", home_act)
            self.tab_home.style().unpolish(self.tab_home)
            self.tab_home.style().polish(self.tab_home)

        self.tab_session.setProperty("active", page_idx == self.PAGE_SESSION)
        self.tab_session.style().unpolish(self.tab_session)
        self.tab_session.style().polish(self.tab_session)

        if hasattr(self, "tab_host_session"):
            self.tab_host_session.setProperty("active", page_idx == self.PAGE_HOST_CONNECTED)
            self.tab_host_session.style().unpolish(self.tab_host_session)
            self.tab_host_session.style().polish(self.tab_host_session)

        if hasattr(self, "bottom_telem_bar"):
            self.bottom_telem_bar.setVisible(page_idx != self.PAGE_SESSION)

        if page_idx == self.PAGE_SESSION:
            self._reposition_hud()
            self.session_widget.setFocus()

    def _set_device_filter(self, key: str):
        self._device_filter = key
        for k, btn in (("all", self.btn_filter_all), ("lan", self.btn_filter_lan), ("recent", self.btn_filter_recent)):
            btn.setProperty("active", k == key)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.render_peer_cards()

    def _on_clear_history(self):
        self._recent_peers = clear_recent_peers()
        self.render_peer_cards()
        self.render_quick_connect_strip()
        self.toast.show_message("Recent peer history cleared", "info")

    def on_search_changed(self, text: str):
        self._search_query = text.strip().lower()
        self.render_peer_cards()
        self.render_quick_connect_strip()

    def on_search_submit(self):
        q = self.header_search.text().strip()
        if not q:
            return
        filtered = self._get_filtered_peers("all")
        if len(filtered) == 1:
            self._connect_to_target(filtered[0]["id"], self.input_pin.text().strip())
            return
        clean_digits = re.sub(r"\D", "", q)
        if len(clean_digits) in (9, 12) or "http" in q.lower() or ":" in q or "." in q:
            self.navigate_to(self.PAGE_CONNECT)
            self.input_remote_id.setText(q)
            self.handle_connect_click()
        else:
            self.navigate_to(self.PAGE_DEVICES)

    def _get_filtered_peers(self, mode: Optional[str] = None) -> List[dict]:
        mode = mode or self._device_filter
        combined: List[dict] = []
        seen_ids = set()

        if mode in ("all", "lan"):
            for p in self._live_peers:
                pid = str(p.get("id", "")).strip()
                if not pid or pid == self.raw_id:
                    continue
                seen_ids.add(pid)
                combined.append(p)

        if mode in ("all", "recent"):
            for rp in self._recent_peers:
                pid = str(rp.get("id", "")).strip()
                if not pid or pid in seen_ids or pid == self.raw_id:
                    continue
                seen_ids.add(pid)
                combined.append(rp)

        if not self._search_query:
            return combined

        q = self._search_query
        q_digits = re.sub(r"\D", "", q)
        out = []
        for item in combined:
            hay = f"{item.get('name', '')} {item.get('formatted_id', '')} {item.get('ip', '')} {item.get('host_os', '')}".lower()
            if q in hay or (q_digits and q_digits in str(item.get("id", ""))):
                out.append(item)
        return out

    def _clear_grid(self, grid: QGridLayout):
        while grid.count():
            item = grid.takeAt(0)
            old_w = item.widget()
            if old_w is not None:
                old_w.hide()
                old_w.setParent(None)
                old_w.deleteLater()

    def render_quick_connect_strip(self):
        if not hasattr(self, "quick_strip_grid"):
            return
        self._clear_grid(self.quick_strip_grid)

        for c in range(3):
            self.quick_strip_grid.setColumnStretch(c, 1 if c == 0 else 0)

        peers = self._get_filtered_peers("all")
        live_count = len([p for p in peers if p.get("source") != "Recent"])
        self.lbl_quick_count.setText(f"{live_count} LAN • {len(peers)} Total" if peers else "Scanning UDP :8766")

        if not peers:
            empty_lbl = QLabel("No nearby or recent computers yet.")
            empty_lbl.setStyleSheet("color: #98aac6; font-size: 12px; padding: 10px 0;")
            self.quick_strip_grid.addWidget(empty_lbl, 0, 0)
            return

        for idx, dev in enumerate(peers[:3]):
            row = self._create_compact_recent_row(dev)
            self.quick_strip_grid.addWidget(row, idx, 0)
            row.show()

    def render_peer_cards(self):
        """Render responsive grid of discovered LAN + recent peers (never fake peers)."""
        if not hasattr(self, "peers_grid"):
            return
        self._clear_grid(self.peers_grid)

        cols = 2 if self.width() < 1060 else 3
        self._last_grid_cols = cols
        for c in range(3):
            self.peers_grid.setColumnStretch(c, 1 if c < cols else 0)

        peers = self._get_filtered_peers()
        live_count = len([p for p in peers if p.get("source") != "Recent"])
        self.lbl_peer_count.setText(f"{live_count} Online" if not self._search_query else f"{len(peers)} Match")

        if peers:
            for idx, dev in enumerate(peers):
                card = self.create_workstation_card(dev)
                self.peers_grid.addWidget(card, idx // cols, idx % cols)
                card.show()
            self.peers_grid_host.updateGeometry()
            return

        if self._search_query:
            empty_card = self._create_utility_card(
                title=f"No devices match '{self.header_search.text().strip()}'",
                subtitle="Press Enter if you typed a 12-digit / 9-digit Desk ID, IP:Port, or Cloudflare URL to connect directly.",
                btn_text="Clear Filter",
                callback=self.header_search.clear,
                os_hint="desk",
                badge="Search",
            )
            self.peers_grid.addWidget(empty_card, 0, 0, 1, cols)
            empty_card.show()
        else:
            scan_card = self._create_utility_card(
                title="Scanning Local Network (UDP :8766)",
                subtitle="No remote workstations discovered yet. Start Deskline on another PC on this LAN, or connect by 12-digit / 9-digit ID or HTTPS URL.",
                btn_text="Enter Remote ID",
                callback=self.focus_new_connection,
                os_hint="lin",
                badge="UDP Live",
            )
            mobile_card = self._create_utility_card(
                title="Mobile & Browser Access",
                subtitle="Scan the ISO QR code on Mobile & Web to control this desktop from your phone over 4G/5G or Wi-Fi.",
                btn_text="Open Mobile & Web",
                callback=lambda: self.navigate_to(self.PAGE_MOBILE),
                os_hint="mac",
                badge="Web Ready",
            )
            self.peers_grid.addWidget(scan_card, 0, 0)
            self.peers_grid.addWidget(mobile_card, 0, 1)
            scan_card.show()
            mobile_card.show()
        self.peers_grid_host.updateGeometry()

    def _create_utility_card(self, title: str, subtitle: str, btn_text: str, callback, os_hint: str, badge: str) -> QWidget:
        card = QFrame()
        card.setObjectName("workstationCard")
        card.setMinimumWidth(0)
        card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(14, 12, 14, 12)
        c_lay.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(OsIconWidget(os_hint, card), alignment=Qt.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        lbl_t.setWordWrap(True)
        lbl_t.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lbl_s = QLabel(subtitle)
        lbl_s.setStyleSheet("color: #94a3b8; font-size: 11px;")
        lbl_s.setWordWrap(True)
        lbl_s.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        col.addWidget(lbl_t)
        col.addWidget(lbl_s)
        top.addLayout(col, stretch=1)

        pill = QLabel(badge)
        pill.setObjectName("pillRecent")
        top.addWidget(pill, alignment=Qt.AlignTop)
        c_lay.addLayout(top)

        btn = QPushButton(btn_text)
        btn.setObjectName("btnPeerConnect")
        btn.setCursor(QCursor(Qt.PointingHandCursor))
        btn.clicked.connect(callback)
        c_lay.addWidget(btn)
        return card

    def create_workstation_card(self, dev: dict) -> QWidget:
        card = QFrame()
        card.setObjectName("workstationCard")
        card.setMinimumWidth(0)
        card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(14, 12, 14, 12)
        c_lay.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        host_os = str(dev.get("host_os") or "Desktop")
        top_row.addWidget(OsIconWidget(host_os, card), alignment=Qt.AlignVCenter)

        info_col = QVBoxLayout()
        info_col.setSpacing(2)
        lbl_name = QLabel(str(dev.get("name") or "Remote Desk"))
        lbl_name.setStyleSheet("color: #f4f7ff; font-size: 13px; font-weight: 700;")
        info_col.addWidget(lbl_name)

        sub_addr = str(dev.get("ip") or dev.get("formatted_id") or dev.get("id", ""))
        lbl_ip = QLabel(sub_addr)
        lbl_ip.setStyleSheet("color: #94a3b8; font-size: 11px; font-family: Consolas, monospace;")
        info_col.addWidget(lbl_ip)
        top_row.addLayout(info_col, stretch=1)

        is_recent = dev.get("source") == "Recent"
        badge = QLabel("Recent" if is_recent else host_os)
        badge.setObjectName("pillRecent" if is_recent else "pillOnline")
        top_row.addWidget(badge, alignment=Qt.AlignTop)
        c_lay.addLayout(top_row)

        btn_connect = QPushButton("Connect")
        btn_connect.setObjectName("btnPeerConnect")
        btn_connect.setCursor(QCursor(Qt.PointingHandCursor))
        target_id = str(dev.get("id", dev.get("ip", "")))
        btn_connect.clicked.connect(lambda checked, tid=target_id: self._connect_to_target(tid, ""))
        c_lay.addWidget(btn_connect)

        return card

    # ------------------------------------------------------------------
    # USER ACTIONS: CONNECT, COPY, PIN, APPROVAL, FIREWALL, TUNNEL
    # ------------------------------------------------------------------
    def focus_new_connection(self):
        self.navigate_to(self.PAGE_CONNECT)
        self.input_remote_id.setFocus()
        self.input_remote_id.selectAll()

    def format_remote_input(self, text: str):
        stripped = text.strip()
        if any(c.isalpha() for c in stripped) or ":" in stripped or "." in stripped or "/" in stripped:
            return
        clean = re.sub(r"\D", "", stripped)[:12]
        if len(clean) > 3:
            formatted = " ".join(clean[i:i + 3] for i in range(0, len(clean), 3))
            if formatted != text:
                self.input_remote_id.blockSignals(True)
                self.input_remote_id.setText(formatted)
                self.input_remote_id.setCursorPosition(len(formatted))
                self.input_remote_id.blockSignals(False)

    def toggle_pin_visibility(self):
        self._pin_visible = not self._pin_visible
        self.input_pin.setEchoMode(QLineEdit.Normal if self._pin_visible else QLineEdit.Password)
        self.act_toggle_pin.setIcon(create_eye_icon(self._pin_visible))

    def toggle_settings_pin_visibility(self):
        self._settings_pin_visible = not self._settings_pin_visible
        self.input_settings_pin.setEchoMode(QLineEdit.Normal if self._settings_pin_visible else QLineEdit.Password)
        self.act_settings_pin_eye.setIcon(create_eye_icon(self._settings_pin_visible))

    def handle_connect_click(self):
        target = self.input_remote_id.text().strip()
        pin = self.input_pin.text().strip()
        if not target:
            self.input_remote_id.setFocus()
            self.toast.show_message("Enter a Desk ID or a network address.", "error")
            return
        self._connect_to_target(target, pin)

    def _connect_to_target(self, target: str, pin: str):
        self._recent_peers = save_recent_peer(target)
        self.render_peer_cards()
        self.render_quick_connect_strip()
        self.btn_connect.setEnabled(False)
        self.btn_connect.setText("Connecting...")
        BRIDGE.sig_connect_requested.emit(target, pin)

    def _copy_text(self, value: str, toast_msg: str):
        if not value:
            self.toast.show_message("Nothing available to copy yet", "info")
            return
        QApplication.clipboard().setText(value)
        self.toast.show_message(toast_msg, "success")

    def copy_address(self):
        if not self.btn_copy.isEnabled():
            return
        clean_id = self.lbl_address.text().replace(" ", "")
        QApplication.clipboard().setText(clean_id)
        self.btn_copy.setText("Copied")
        self.btn_copy.setStyleSheet(
            "background-color: #14532d; border: 1px solid #43d4a4; color: #f4f7ff; "
            "font-weight: 700; border-radius: 7px;"
        )
        self.toast.show_message("Desk ID copied", "success")
        QTimer.singleShot(1500, self.reset_copy_btn)

    def reset_copy_btn(self):
        self.btn_copy.setText("Copy ID")
        self.btn_copy.setStyleSheet("")

    def copy_wan_url(self):
        if not self.active_wan_url:
            self.toast.show_message("Global Always-On HTTPS URL is still connecting...", "info")
            return
        self._copy_text(self.active_wan_url, "Internet address copied")

    def copy_lan_url(self):
        if not self.lan_urls:
            self.toast.show_message("No non-loopback LAN URL available yet", "info")
            return
        self._copy_text(self.lan_urls[0], f"Copied LAN URL: {self.lan_urls[0]}")

    def copy_invite_url(self):
        active_invite = self._resolve_active_invite_url()
        if not active_invite:
            self.toast.show_message("No active invite link", "info")
            return
        self._copy_text(active_invite, "Invite link copied")

    def _on_invite_regenerate(self):
        BRIDGE.sig_invite_regenerate.emit()
        self.toast.show_message("Creating a new invite link…", "info")

    def _on_invite_revoke(self):
        self.invite_active = False
        self.invite_expired = False
        self.invite_status_override = "revoked"
        self.invite_url = ""
        self.invite_url_wan = ""
        self.invite_url_lan = ""
        self._refresh_invite_views()
        self._refresh_connectivity_views()
        BRIDGE.sig_invite_revoke.emit()
        self.toast.show_message("Invite link turned off", "info")

    def _on_invite_config_changed(self, *_args):
        if self._syncing_invite_config:
            return
        self.invite_single_use = bool(self.toggle_invite_single_use.isChecked())
        self.invite_require_approval = bool(self.toggle_invite_require_approval.isChecked())
        self.invite_expiry_seconds = int(self.combo_invite_expiry.currentData() or 0)
        self._refresh_invite_views()
        BRIDGE.sig_invite_config_updated.emit({
            "single_use": self.invite_single_use,
            "require_approval": self.invite_require_approval,
            "expiry_seconds": self.invite_expiry_seconds,
        })
        self.toast.show_message("Invite links settings updated", "success")

    def show_qr_dialog(self):
        target_url = self._resolve_active_invite_url() or self.active_wan_url or (self.lan_urls[0] if self.lan_urls else "")
        dlg = QrCodeDialog(target_url, self)
        dlg.exec_()

    def _on_request_firewall(self):
        BRIDGE.sig_request_firewall.emit()
        self.toast.show_message(f"Requested Windows Firewall rule for TCP :{self.port}", "info")

    def _on_approval_toggled(self, checked: bool):
        self.approval_mode = bool(checked)
        self._refresh_security_indicators()
        BRIDGE.sig_toggle_approval_mode.emit(self.approval_mode)
        self.toast.show_message(
            "Approval on for Desk ID connections" if checked else "Approval off for Desk ID connections",
            "info",
        )

    def _on_apply_pin(self):
        pin = self.input_settings_pin.text().strip()
        if not pin:
            return
        self._save_pin(pin)

    def _on_clear_pin(self):
        self._save_pin("")

    def _save_pin(self, pin: str):
        self.input_settings_pin.clear()
        if self._settings_pin_visible:
            self.toggle_settings_pin_visibility()
        self.pin_required = bool(pin)
        self._refresh_security_indicators()
        BRIDGE.sig_settings_updated.emit(pin, self.approval_mode)
        self.toast.show_message("Access PIN saved" if pin else "Access PIN removed", "success")

    def _on_settings_quality_changed(self, index: int):
        if self._syncing_quality:
            return
        self._syncing_quality = True
        try:
            if self.combo_quality.currentIndex() != index:
                self.combo_quality.setCurrentIndex(index)
        finally:
            self._syncing_quality = False
        preset = str(
            self.combo_default_quality.itemData(index)
            or QUALITY_PRESET_SPECS[max(0, min(len(QUALITY_PRESET_SPECS) - 1, index))][0]
        )
        BRIDGE.sig_input_event.emit({"type": "set_quality", "preset": preset})
        self.toast.show_message(f"Default stream quality set to {preset.title()}", "info")

    def _on_reconnect_tunnel(self):
        self.wan_state = "reconnecting"
        self.active_wan_url = ""
        self._refresh_connectivity_views()
        BRIDGE.sig_reconnect_tunnel.emit()
        self.toast.show_message("Reconnecting Always-On Internet tunnel...", "info")

    def _refresh_display_views(self) -> None:
        if not hasattr(self, "lbl_idd_badge"):
            return
        badge_text = "IDD Active" if self.idd_installed else "IDD Optional (Stream Scale)"
        badge_obj = "pillOnline" if self.idd_installed else "pillNeutral"
        mode_text = self.active_display_mode or "1920x1080 @ 60Hz"
        ovr_text = "Override Active" if self.display_mode_overridden else "Native"
        ovr_obj = "pillRecent" if self.display_mode_overridden else "pillNeutral"
        sig = (badge_text, badge_obj, mode_text, ovr_text, ovr_obj)
        if sig == self._last_display_sig:
            return
        self._last_display_sig = sig

        self.lbl_idd_badge.setText(badge_text)
        self.lbl_idd_badge.setObjectName(badge_obj)
        self.lbl_idd_badge.style().unpolish(self.lbl_idd_badge)
        self.lbl_idd_badge.style().polish(self.lbl_idd_badge)

        self.lbl_display_mode.setText(mode_text)
        if hasattr(self, "lbl_display_override_pill"):
            self.lbl_display_override_pill.setText(ovr_text)
            self.lbl_display_override_pill.setObjectName(ovr_obj)
            self.lbl_display_override_pill.style().unpolish(self.lbl_display_override_pill)
            self.lbl_display_override_pill.style().polish(self.lbl_display_override_pill)

    def _on_host_audio_toggle_clicked(self) -> None:
        target_muted = not bool(self.audio_muted)
        self.audio_muted = target_muted
        self._last_telemetry_sig = None
        self._refresh_telemetry_views()
        port = int(self.port or 8088)

        def _post_audio() -> None:
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/audio/config",
                    data=json.dumps({"audio_muted": target_muted}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=2.5):
                    pass
            except Exception as exc:
                logger.debug("Host audio toggle request note: %s", exc)

        threading.Thread(target=_post_audio, name="HostAudioToggle", daemon=True).start()
        self.toast.show_message(
            "Host system audio muted for all viewers" if target_muted else "Host system audio unmuted",
            "info",
        )

    def _on_display_mode_preset(self, preset: str) -> None:
        clean_preset = str(preset or "restore").strip().lower()
        BRIDGE.sig_display_mode_requested.emit({"preset": clean_preset})
        label_map = {
            "1080p144": "Switching display mode to 1080p @ 144Hz...",
            "4k120": "Switching display mode to 4K @ 120Hz...",
            "match_client": "Matching display/stream resolution to client...",
            "restore": "Restoring original display mode...",
        }
        self.toast.show_message(
            label_map.get(clean_preset, f"Requested display preset: {clean_preset}"),
            "info",
        )

    # ------------------------------------------------------------------
    # REMOTE SESSION HUD CONTROLS
    # ------------------------------------------------------------------
    def toggle_hud_collapse(self):
        self._hud_collapsed = not self._hud_collapsed
        self.hud_controls_wrap.setVisible(not self._hud_collapsed)
        self.btn_hud_collapse.setText("▼" if self._hud_collapsed else "▲")
        self.btn_hud_collapse.setToolTip("Show session controls" if self._hud_collapsed else "Hide session controls")
        self.btn_hud_stats.setVisible(not self._hud_collapsed)
        self._sync_hud_details()

    def _sync_hud_details(self):
        self.hud_stats_wrap.setVisible(self.btn_hud_stats.isChecked() and not self._hud_collapsed)
        self._reposition_hud()

    def set_view_mode(self, mode: str):
        self.session_widget.view_mode = mode
        if mode == "fit":
            self.session_widget.pan_offset = QPoint(0, 0)
        self.btn_fit.setChecked(mode == "fit")
        self.btn_orig.setChecked(mode == "orig")
        self.session_widget.update()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.nav_rail.setVisible(True)
            self.top_bar.setVisible(True)
            self.showNormal()
            self.btn_fs.setChecked(False)
        else:
            self.nav_rail.setVisible(False)
            self.top_bar.setVisible(False)
            self.showFullScreen()
            self.btn_fs.setChecked(True)
        QTimer.singleShot(20, self._reposition_hud)

    def _apply_input_btn_style(self, enabled: bool):
        if enabled:
            self.btn_input_toggle.setStyleSheet(
                "background-color: rgba(36, 184, 142, 0.16); border: 1px solid rgba(36, 184, 142, 0.45); "
                "color: #43d4a4; border-radius: 6px; padding: 4px 9px; font-weight: 700; font-size: 11px;"
            )
        else:
            self.btn_input_toggle.setStyleSheet(
                "background-color: rgba(245, 158, 11, 0.16); border: 1px solid rgba(245, 158, 11, 0.45); "
                "color: #fbbf24; border-radius: 6px; padding: 4px 9px; font-weight: 700; font-size: 11px;"
            )

    def toggle_input_control(self):
        self.session_widget.is_control_enabled = not self.session_widget.is_control_enabled
        enabled = self.session_widget.is_control_enabled
        self.btn_input_toggle.setText("Input: ON" if enabled else "Input: Locked")
        self._apply_input_btn_style(enabled)

    def change_quality(self, index: int):
        if self._syncing_quality:
            return
        self._syncing_quality = True
        try:
            if self.combo_default_quality.currentIndex() != index:
                self.combo_default_quality.setCurrentIndex(index)
        finally:
            self._syncing_quality = False
        preset = str(
            self.combo_quality.itemData(index)
            or QUALITY_PRESET_SPECS[max(0, min(len(QUALITY_PRESET_SPECS) - 1, index))][0]
        )
        BRIDGE.sig_input_event.emit({"type": "set_quality", "preset": preset})

    def pull_clipboard_sync(self):
        BRIDGE.sig_input_event.emit({"type": "clipboard_get"})
        self.toast.show_message("Fetching remote desktop clipboard...", "info")

    def push_clipboard_sync(self):
        text = QApplication.clipboard().text()
        if not text:
            text, ok = QInputDialog.getText(self, "Clipboard Sync", "Enter text to send to remote clipboard:")
            if not ok or not text:
                return
        BRIDGE.sig_input_event.emit({"type": "clipboard_sync", "text": text})
        self.toast.show_message(f"Synced {len(text)} chars to remote clipboard", "success")

    def _toggle_auto_clipboard(self, checked: bool):
        self.auto_clipboard_sync = bool(checked)
        self.toast.show_message(
            f"Auto-Sync Remote Clipboard: {'ON' if self.auto_clipboard_sync else 'OFF'}",
            "info",
        )

    def show_clipboard_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #182438;
                border: 1px solid #344761;
                border-radius: 8px;
                color: #f4f7ff;
                padding: 6px;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #306be1;
                color: #ffffff;
            }
        """)
        act_pull = menu.addAction("Copy from Remote PC (Pull)")
        act_pull.triggered.connect(self.pull_clipboard_sync)
        act_push = menu.addAction("Send to Remote PC (Push)")
        act_push.triggered.connect(self.push_clipboard_sync)
        menu.addSeparator()
        act_auto = menu.addAction("Auto-Sync Remote Clipboard")
        act_auto.setCheckable(True)
        act_auto.setChecked(self.auto_clipboard_sync)
        act_auto.triggered.connect(self._toggle_auto_clipboard)
        menu.exec_(QCursor.pos())

    def show_special_keys_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #182438;
                border: 1px solid #344761;
                border-radius: 8px;
                color: #f4f7ff;
                padding: 6px;
            }
            QMenu::item {
                padding: 6px 14px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: #306be1;
                color: #ffffff;
            }
        """)
        keys = [
            ("Ctrl + Alt + Del", "ctrl_alt_del"),
            ("Task Manager (Ctrl+Shift+Esc)", "ctrl_shift_esc"),
            ("Switch App (Alt+Tab)", "alttab"),
            ("Windows / Super Key (Win)", "win"),
            ("Show Desktop (Win+D)", "win_d"),
            ("Run Dialog (Win+R)", "win_r"),
            ("File Explorer (Win+E)", "win_e"),
            ("Close Window (Alt+F4)", "alt_f4"),
        ]
        for label, action in keys:
            act = menu.addAction(label)
            act.triggered.connect(lambda checked, a=action: BRIDGE.sig_input_event.emit({
                "type": "special_key",
                "action": a,
            }))
        menu.exec_(QCursor.pos())

    def end_session(self):
        BRIDGE.sig_session_ended.emit("user_exit")

    # ------------------------------------------------------------------
    # WINDOW LIFECYCLE & RESIZE
    # ------------------------------------------------------------------
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reposition_hud()
        if hasattr(self, "_home_layout"):
            self._fit_home_height()
        if hasattr(self, "toast") and self.toast and self.toast.isVisible():
            self.toast.reposition()
        target_cols = 2 if self.width() < 1060 else 3
        if target_cols != self._last_grid_cols:
            self.render_peer_cards()
            self.render_quick_connect_strip()

    def closeEvent(self, event):
        logger.info("DesklineMainWindow closeEvent: initiating graceful teardown.")
        try:
            BRIDGE.sig_app_closing.emit()
        except Exception:
            pass
        if hasattr(self, "session_tick_timer") and self.session_tick_timer:
            try:
                self.session_tick_timer.stop()
            except Exception:
                pass
        if hasattr(self, "sync_timer") and self.sync_timer:
            try:
                self.sync_timer.stop()
            except Exception:
                pass
        if hasattr(self, "tray") and self.tray:
            try:
                self.tray.hide()
            except Exception:
                pass
        event.accept()


# ============================================================================
# RUNTIME ENTRYPOINTS
# ============================================================================
def run_native_gui(server_state: dict = None, peer_registry: dict = None) -> int:
    """Launch Deskline Qt GUI integrated with live backend server and background tasks."""
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)
    app.setStyleSheet(ANYDESK_STYLE)
    app.aboutToQuit.connect(BRIDGE.sig_app_closing.emit)

    window = DesklineMainWindow()

    def sync_state():
        if server_state:
            raw_id = str(server_state.get("numeric_id") or "")
            fmt_id = (
                format_desk_id(str(server_state.get("formatted_id")))
                if server_state.get("formatted_id")
                else format_desk_id(raw_id)
            )
            lan = server_state.get("lan_ip", "")
            lan_ips = server_state.get("lan_ips", [])
            port = server_state.get("port", 8088)
            host_os = server_state.get("host_os") or (
                "Windows" if sys.platform == "win32" else ("macOS" if sys.platform == "darwin" else "Linux")
            )
            wan_url = server_state.get("wan_url", "") or ""
            approval_val = server_state.get("approval_mode", server_state.get("require_approval", True))
            pin_req = server_state.get("pin_required", bool(server_state.get("pin")))

            payload = {
                "formatted_id": fmt_id,
                "raw_id": raw_id,
                "lan_ip": lan,
                "lan_ips": lan_ips,
                "port": port,
                "host_os": host_os,
                "wan_url": wan_url,
                "wan_active": bool(server_state.get("wan_active") or wan_url),
                "wan_state": server_state.get("wan_state", "online" if wan_url else "connecting"),
                "firewall_allowed": server_state.get("firewall_allowed"),
                "pin_required": bool(pin_req),
                "approval_mode": bool(approval_val),
                "quality_preset": server_state.get("quality_preset", ""),
            }
            for opt_key in (
                "invite_url",
                "invite_url_wan",
                "invite_url_lan",
                "invite_active",
                "invite_single_use",
                "invite_require_approval",
                "invite_expiry_seconds",
                "invite_expires_at",
                "invite_expired",
                "invite_status",
                "capture_backend",
                "video_codec",
                "current_fps",
                "current_rtt_ms",
                "rtt_ms",
                "foreground_game",
                "foreground_category",
                "is_admin",
                "input_privilege",
                "input_blocked",
                "blocked_process",
                "transport_mode",
                "congestion_state",
                "active_bitrate_mbps",
                "client_renderer",
                "effective_bitrate_mbps",
                "output_resolution",
                "capture_ms",
                "encode_ms",
                "stream_resolution",
                "idd_installed",
                "display_mode_overridden",
                "active_display_mode",
            ):
                if opt_key in server_state:
                    payload[opt_key] = server_state[opt_key]
            window.update_status(payload)

        if peer_registry is not None:
            self_id = str(server_state.get("numeric_id", "")) if server_state else ""
            peers_list = []
            for pid, pdata in list(peer_registry.items()):
                if str(pid) == self_id:
                    continue
                fmt_pid = format_desk_id(str(pid))
                peers_list.append({
                    "id": str(pid),
                    "formatted_id": fmt_pid,
                    "name": pdata.get("name", ""),
                    "ip": pdata.get("ip", ""),
                    "port": pdata.get("port", 8088),
                    "host_os": pdata.get("os", pdata.get("host_os", "Desktop")),
                })
            window.on_peers_updated(peers_list)

    sync_state()

    sync_timer = QTimer(window)
    sync_timer.timeout.connect(sync_state)
    sync_timer.start(1000)
    window.sync_timer = sync_timer

    window.show()
    return app.exec_()


def run_standalone_gui():
    """Launch Deskline Qt GUI in standalone / preview mode."""
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setStyleSheet(ANYDESK_STYLE)
    window = DesklineMainWindow()
    window.show()
    sys.exit(app.exec_())


# Backward-compatibility alias for external imports / older tests
OpenDeskMainWindow = DesklineMainWindow


if __name__ == "__main__":
    run_standalone_gui()
