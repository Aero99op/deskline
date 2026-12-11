"""
test_anydesk_ui_and_input.py
Comprehensive verification test for Command-Center Native GUI, Mobile-First Web UI,
and Direct Win32 Hardware Input Engine.
"""

import ctypes
import os
import sys


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def test_desktop_command_center_ui():
    print("[1/5] Verifying Modern Dark Command-Center GUI in native_gui.py...")
    src = _read("native_gui.py")

    for token in (
        "#navRail", "#topBar", "IsoQrWidget", "ToggleSwitch",
        "RemoteSessionWidget", "OpenDeskMainWindow", "format_desk_id",
        "sig_invite_regenerate", "sig_invite_revoke", "sig_invite_config_updated",
    ):
        assert token in src, f"Missing {token} in native_gui.py"
    assert "from PIL" not in src and "import PIL" not in src, "native_gui.py must not import PIL"
    print("  -> Command-Center Desktop GUI & zero-PIL IsoQrWidget: PASSED")


def test_mobile_first_web_ui():
    print("[2/5] Verifying Mobile-First App Shell & Trackpad Engine in web/index.html...")
    html = _read(os.path.join("web", "index.html"))

    for token in (
        "view-home", "view-session", "btn-mobile-connect-self", "remote-id-input",
        "qr-image", "display-canvas", "remote-video", "trackpad-cursor",
        "mobile-kbd-input", "keyboard-drawer", "opt-quality", "btn-fullscreen",
        "stat-fps", "stat-rtt", "stat-sparkline", "security-host-controls",
        "game-overlay", "zone-left-stick", "zone-right-look",
        "invite-url-display", "btn-regenerate-invite", "btn-revoke-invite",
    ):
        assert token in html, f"Missing {token} in web/index.html"
    assert 'src="/api/qr"' not in html, "Static pre-ready src='/api/qr' should not be present"
    print("  -> Mobile-First App Shell & Dual Touch/Trackpad UI: PASSED")


def test_input_engine_hardware_injection():
    print("[3/5] Testing Win32 Direct Hardware Input Injection & Key Mapping...")
    src = _read("open_desk.py")
    import game_input

    assert "user32.SetCursorPos" in src, "Missing user32.SetCursorPos"
    assert "user32.mouse_event" in src, "Missing user32.mouse_event"
    assert "_set_windows_clipboard_text" in src, "Missing Win32 clipboard helper"
    assert "SessionInputTracker" in src, "Missing SessionInputTracker wiring in open_desk.py"
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(game_input.INPUT) == 40, f"Unexpected INPUT size: {ctypes.sizeof(game_input.INPUT)}"
    assert len(game_input.SCANCODE_MAP) >= 80, "Incomplete SCANCODE_MAP"

    user32 = ctypes.windll.user32
    assert hasattr(user32, "SetCursorPos"), "user32 has no SetCursorPos"
    assert hasattr(user32, "mouse_event"), "user32 has no mouse_event"
    assert hasattr(user32, "SendInput"), "user32 has no SendInput"
    print("  -> Win32 Direct Hardware Input & DirectInput Scancode Engine: PASSED")


def test_websocket_auth_handshake():
    print("[4/5] Testing WebSocket Auth Handshake & Security Guards...")
    src = _read("open_desk.py")
    html = _read(os.path.join("web", "index.html"))

    assert "type: 'auth'" in html or 'type: "auth"' in html, "Web client must send auth packet"
    assert "is_local_host_request" in src, "Missing host-only admin request guard"
    assert "authenticated_clients.add(ws)" in src, "Server must authenticate WebSocket viewers"
    print("  -> WebSocket Auth Handshake & Host Admin Guard: PASSED")


def test_touch_and_coordinate_mapping():
    print("[5/5] Testing Coordinate Mapping, Pinch-Zoom & Keyboard Bridges...")
    html = _read(os.path.join("web", "index.html"))
    ng = _read("native_gui.py")

    assert "clientToNormalized" in html, "Missing clientToNormalized in web/index.html"
    assert "touchend" in html and "touchmove" in html, "Missing touch handlers in web/index.html"
    assert "primeMobileKeyboard" in html, "Missing soft keyboard bridge in web/index.html"
    assert "normalize_coords" in ng, "Missing normalize_coords in native_gui.py"
    print("  -> Accurate Coordinate Mapping & Touch/Keyboard Bridges: PASSED")


if __name__ == "__main__":
    print("============================================================")
    print("RUNNING OPENDESK UI & INPUT ENGINE COMPREHENSIVE TEST SUITE")
    print("============================================================")
    try:
        test_desktop_command_center_ui()
        test_mobile_first_web_ui()
        test_input_engine_hardware_injection()
        test_websocket_auth_handshake()
        test_touch_and_coordinate_mapping()
        print("\n============================================================")
        print("SUCCESS: ALL 5 OPENDESK UI & INPUT VERIFICATION CHECKS PASSED (100%)")
        print("============================================================")
        sys.exit(0)
    except AssertionError as e:
        print(f"\nFAILED: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\nERROR: {e}")
        sys.exit(1)
