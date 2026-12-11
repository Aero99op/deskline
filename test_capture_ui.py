import sys
import os
import tempfile
import time
from PyQt5.QtWidgets import QApplication, QLineEdit
from PyQt5.QtGui import QImage
from PyQt5.QtCore import Qt
from native_gui import OpenDeskMainWindow, ANYDESK_STYLE, BRIDGE

out_dir = os.environ.get("DESKLINE_CAPTURE_DIR") or os.path.join(tempfile.gettempdir(), "deskline_ui_captures")
os.makedirs(out_dir, exist_ok=True)
app = QApplication(sys.argv)
app.setStyleSheet(ANYDESK_STYLE)

# Prevent real recent_peers pollution during visual check
window = OpenDeskMainWindow()
window._recent_peers = []
window.resize(1080, 720)

# 1. Populate with realistic live state + 12-digit & legacy 9-digit LAN peers
window.on_status_updated({
    "formatted_id": "553 164 699 123",
    "raw_id": "553164699123",
    "lan_ip": "192.168.1.42",
    "port": 8088,
    "lan": "192.168.1.42:8088",
    "host_os": "Windows",
    "wan_active": True,
    "wan_url": "https://opendesk-direct-tunnel.trycloudflare.com",
    "approval_mode": False,
    "invite_active": True,
    "invite_url": "https://opendesk-direct-tunnel.trycloudflare.com/?invite=test_invite_token_abc",
    "capture_backend": "DXGI",
    "video_codec": "h264_nvenc",
    "codec_hardware": True,
    "current_fps": 60,
    "current_rtt_ms": 14,
    "foreground_game": "GTA5.exe",
    "foreground_category": "gta",
})

window.on_peers_updated([
    {
        "id": "112233445566",
        "formatted_id": "112 233 445 566",
        "name": "Office-PC",
        "ip": "192.168.1.105",
        "port": 8088,
        "host_os": "Windows"
    },
    {
        "id": "998877665",
        "formatted_id": "998 877 665",
        "name": "MacBook-Pro",
        "ip": "192.168.1.120",
        "port": 8088,
        "host_os": "macOS"
    },
    {
        "id": "443322110099",
        "formatted_id": "443 322 110 099",
        "name": "Build-Server",
        "ip": "192.168.1.200",
        "port": 8088,
        "host_os": "Linux"
    }
])

window.show()
app.processEvents()
time.sleep(0.35)
app.processEvents()

# Verify interactive behaviors cleanly (12-digit + legacy 9-digit auto-formatting)
window.input_remote_id.setText("987654321012")
assert window.input_remote_id.text() == "987 654 321 012", f"Expected 12-digit auto-format, got {window.input_remote_id.text()}"
window.input_remote_id.clear()
window.input_remote_id.setText("987654321")
assert window.input_remote_id.text() == "987 654 321", f"Expected 9-digit fallback auto-format, got {window.input_remote_id.text()}"
window.input_remote_id.clear()

window.toggle_pin_visibility()
assert window.input_pin.echoMode() == QLineEdit.Normal
window.toggle_pin_visibility()
assert window.input_pin.echoMode() == QLineEdit.Password

# Search filter check
window.header_search.setText("MacBook")
assert window.peers_grid.count() == 1, f"Expected 1 filtered peer, got {window.peers_grid.count()}"
window.header_search.clear()
assert window.peers_grid.count() == 3, f"Expected 3 peers after clear, got {window.peers_grid.count()}"
app.processEvents()
time.sleep(0.15)
app.processEvents()

# Capture 1: 1080x720 Home Portal (with peers + WAN active)
pix1 = window.grab()
p1 = os.path.join(out_dir, "opendesk_ui_1080x720.png")
pix1.save(p1, "PNG")
pix1.save(os.path.join(out_dir, "opendesk_rendered_ui_check.png"), "PNG")
print(f"Saved 1080x720 capture: {p1} ({pix1.width()}x{pix1.height()})")

# Capture 2: 900x600 Minimum Responsive Size (Empty LAN scan + Toast + Copy state)
window.on_peers_updated([])
window.on_status_updated({
    "formatted_id": "553 164 699 123",
    "raw_id": "553164699123",
    "lan_ip": "192.168.1.42",
    "port": 8088,
    "host_os": "Windows",
    "wan_active": False,
    "wan_url": "",
    "approval_mode": True,
    "invite_active": True,
    "invite_url": "http://192.168.1.42:8088/?invite=test_invite_token_abc",
})
window.resize(900, 600)
window.copy_address()
app.processEvents()
time.sleep(0.25)
app.processEvents()

pix2 = window.grab()
p2 = os.path.join(out_dir, "opendesk_ui_880x580_min.png")
pix2.save(p2, "PNG")
print(f"Saved 880x580 capture: {p2} ({pix2.width()}x{pix2.height()})")

# Capture 3: Active Remote Session Viewport + Floating Toolbar
window.resize(1080, 720)
window.on_session_started("Office-PC (192.168.1.105)")
window.on_telemetry_update(14)
app.processEvents()
time.sleep(0.25)
app.processEvents()

pix3 = window.grab()
p3 = os.path.join(out_dir, "opendesk_ui_session.png")
pix3.save(p3, "PNG")
print(f"Saved session capture: {p3} ({pix3.width()}x{pix3.height()})")

# Verify clean close / end_session emission
ended_reasons = []
BRIDGE.sig_session_ended.connect(lambda r: ended_reasons.append(r))
window.end_session()
app.processEvents()
assert ended_reasons == ["user_exit"], f"Expected ['user_exit'], got {ended_reasons}"

window.close()
app.quit()
print("ALL UI INTERACTION & VISUAL ASSERTIONS PASSED!")
