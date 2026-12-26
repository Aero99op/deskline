# Deskline

Enterprise-grade, ultra-low-latency remote desktop, system audio streaming, and mobile touch/game-control platform built with Python, PyQt5, WebRTC, WebCodecs + WebGL2, and an optional Windows Direct3D 11 / NVENC / AMF / QuickSync C++20 sidecar.

## Download Deskline 26.1.2 for Windows x64

Both downloads include Python, the web client and the native media engine. Choose one.

- [**Windows installer**](https://github.com/Aero99op/deskline/releases/download/v26.1.2/Deskline-Setup.exe) installs Deskline and adds Start menu shortcuts.
- [**Portable app**](https://github.com/Aero99op/deskline/releases/download/v26.1.2/Deskline.exe) runs directly from a single executable.

[Release notes](https://github.com/Aero99op/deskline/releases/tag/v26.1.2) · [SHA-256 checksums for both downloads](https://github.com/Aero99op/deskline/releases/download/v26.1.2/SHA256SUMS.txt)

## What's new in 26.1.2

- The Windows and web home screens separate connecting to a computer, sharing yours and managing connected devices.
- The web client adapts to phones, tablets and desktops. It remembers your light or dark theme.
- Invite links show whether guests need approval. Removing an access PIN takes an explicit action.
- The Windows session toolbar keeps Disconnect visible. Select Stats for capture, codec and bitrate details.
- Web session settings group picture controls, input options and stream statistics. The mobile layout editor and touch keyboard remain available during a session.

## What's New in v26.1.1

- **Rebuilt Enterprise Desktop & Web/Mobile Home UI ([`native_gui.py`](native_gui.py), [`web/index.html`](web/index.html)):** Matte obsidian design system (`#090a0d` / `#111319` / `#222632` / `#e11d48`), full-width top bar, slim `84px` left icon rail, zero-scroll `2×2` dashboard (`Connect to Remote Desk`, `This Desk` with bare 12-digit ID + ISO QR + Private Share Link, flat `Recent Devices`, compact `Active Sessions`), docked bottom telemetry bar, and streamlined mobile-first portal with host-gated invite controls.
- **Enterprise Host Connected Session Console ([`native_gui.py`](native_gui.py), [`web/index.html`](web/index.html)):** Replaced green-bordered stacked cards with a neutral matte header bar and asymmetric 2-column console (`Connected Clients` + `Session Controls & Policy` with live `Lock All View-Only` and `Mute Host Audio`; `Live Stream Pipeline` + `Host Identity` with copyable Desk ID) across both PyQt5 and Web.
- **Enterprise Connector Active Session HUD & Dock ([`web/index.html`](web/index.html)):** Matte toolbar with segmented telemetry (`Host | Timer | FPS | RTT`), inline monochrome vector icons replacing raw emojis, compact unclipped bottom dock on landscape mobile (`844×390`), understated floating keyboard chip, matte session options sheet, and top-centered session toasts with left accent indicators (eliminating dock overlap).

## What's New in v2026.1.0

- **AnyDesk-Style Connected UI on Both Sides (Host & Connector):** Whenever a remote viewer connects, both the **Host** screen and the **Connector (Viewer)** screen automatically show dedicated live session views instead of burying active session info inside scrolled home cards.
- **Desktop & Web Host Connected Dashboard ([`native_gui.py`](native_gui.py), [`web/index.html`](web/index.html)):** Added dedicated incoming-session dashboards (`PAGE_HOST_CONNECTED` + emerald `#hostTabBtn` in PyQt5; `#view-host-connected` + `#btn-header-host-connected` pill in Web/Mobile) featuring live peer identity, stream/engine/input/audio telemetry tiles, ticking `00:00` session timer, `← Home Portal` dismiss/re-entry, and 1-click **View-Only**, **Mute**, **Disconnect**, and **Disconnect All** controls — auto-returning cleanly when all sessions end.
- **Instant Server Session Signaling & Connector Identity ([`open_desk.py`](open_desk.py)):** Enriched `auth_ok` payloads (`host_id`, `host_name`, `host_os`), pushed real-time `active_sessions_update` events to local Host control sockets (`HOST_NOTIFY_CLIENTS`), wired `BRIDGE.sig_session_connected` for the desktop viewer HUD badge & live timer, added `#hud-session-timer` on web/mobile clients, and added `pagehide` transport teardown for instant cleanup on tab close.

## What's New in v2026.0.2

- **Two-Way Clipboard Sync (Remote-to-Local & Local-to-Remote):** Copying text (`Ctrl+C` or right-click Copy) on a connected remote desktop automatically syncs straight to your laptop/device clipboard ready to paste (`Ctrl+V`).
- **Hardened 64-Bit Win32 Clipboard Driver:** Sequence-counter change detection (`GetClipboardSequenceNumber()` zero-lock polling), Unicode/emoji preservation, 256 KB safety cap (`MAX_CLIPBOARD_CHARS`), anti-echo snapshot locking, strict authentication gating on `clipboard_get`, and View-Only write protection.
- **Native Windows App Clipboard Menu ([`native_gui.py`](native_gui.py)):** Updated the HUD `Clipboard` button with **Copy from Remote PC (Pull)**, **Send to Remote PC (Push)**, and **Auto-Sync Remote Clipboard** toggle, plus `160ms` `Ctrl+C`/`Ctrl+X` quick-pull.
- **Browser & Mobile Two-Way Clipboard Modal ([`web/index.html`](web/index.html)):** Added **Pull from Remote PC**, **Copy to My Device**, **Auto-Sync** toggle, live status indicator (`#clip-sync-status`), secure-context & preserved-focus HTTP fallback, and `180ms` quick-pull on copy hotkeys.

## What's New in v2026.0.1

- **Separate `RMB` vs `RMB Swipe` Controls:** Added distinct `RMB` (`mouse:right`) and `RMB Swipe` (`mouse:rmb_swipe`, emits `rmb_drag_start` / `rmb_drag_move` / `rmb_drag_end`) controls across both the BlueStacks Keymapper picker and the 1:1 Virtual Laptop Keyboard (`#btn-lkbd-rmb`, `#btn-lkbd-rmb-swipe`), with ref-counted right-mouse protection and guaranteed `pointercancel` / `lostpointercapture` release.
- **Decluttered Session HUD & Options Sheet:** Reordered `#hud-main-pill` with primary actions on the left and subdued diagnostic chips on the right, added `.sheet-sec-label` dividers inside `#session-menu-sheet`, and moved in-session toasts into a single compact centered bottom pill.
- **Compact Mobile Keymapper UI:** Collapsed `#customizer-toolbar` into a single slim scrollable pill bar (`max-height: 44px`), slimmed `#keymapper-banner`, and tightened `#rebind-modal` for landscape mobile viewports (`844x390`).
- **Faster Touch & Button Responsiveness:** Dispatched wire packets before `setPointerCapture` / DOM updates, added `+8px` play-mode touch hit-slop, cached D-Pad bounds, adopted `getCoalescedEvents()` delta batching, throttled async haptics, enabled inline asyncio WS `SendInput` dispatch, and throttled UIA text probing outside desktop mode.

## What's New in v1.2.1

- **Razor-Sharp Text Clarity (H.264 High Profile + BT.709 VUI + WebGL2 CAS):** Upgraded NVENC and `libx264` from Baseline to **High Profile** (CABAC + 8x8 DCT + Spatial AQ) with explicit BT.709 color signaling, added a single-pass GPU **Contrast-Adaptive Sharpening (CAS)** filter (`Auto` / `High` / `Off` in ⚙ Session), matched `#webgl-canvas` 1:1 to physical display pixels, and integer-aligned viewport positioning.
- **Mobile Anti-Overheating Engine:** Prioritized dedicated phone hardware decoding (`prefer-hardware`), switched mobile WebGL2 to `low-power` (cutting GPU fill-rate 2–4x), added VSync `requestAnimationFrame` coalescing, automatic background decode/audio pause on `document.hidden`, a silent-PCM audio gate, and a 1-tap **Cool Mode (Adaptive Idle + VSync)** toggle in ⚙ Session.
- **BlueStacks-Style Tap-to-Place Custom Keymapper:** One-tap `✎` button on the collapsed mobile HUD lets you tap anywhere on screen to drop custom key buttons, bind combos (`+ Shift`, `+ Ctrl`, `+ Alt`), mouse wheel (`Whl↑`/`Whl↓`), arrows, and punctuation, or delete inline with `✕`.
- **Accidental Scope / Right-Click Fix:** Defaulted Roblox & mobile camera swipe to Direct Look (migrating legacy cached `hold_rmb` profiles unless explicitly enabled) and restricted long-press right-click strictly to Desktop preset.

## What's New in v1.2.0

- **144 FPS Zero-Copy GPU Sidecar & PowerMizer Lock:** App-scoped `NvAPI_DRS` low-latency profile + pipelined cross-adapter D3D11/DXGI staging sustains continuous 144 FPS (`1080p@144` / `4K@144` HEVC / `1080p@240` ceiling) without PowerMizer clock drops or B-frame latency.
- **Python 60/120 FPS Fallback & DXGI COM Thread Safety:** Synchronized `DXFactory` creation/release refcounting (`_DXGI_FACTORY_LOCK`) with apartment COM guards plus preallocated TLS I420 conversion for rock-solid `60 FPS` live / `120 FPS` surface fallback.
- **WebRTC / WebCodecs 144 FPS & Congestion Resilience:** Eliminated keepalive encoder stalls, enlarged ICE/UDP socket buffers to `4 MB` with STUN consent retry resilience, added fast dead-peer eviction (~2s) + multi-client congestion isolation, and kept WebCodecs `1080p@144` decode smooth with zero frame-drop lockups.
- **WASAPI STA-COM & Localhost Security Hardening:** Graceful `RPC_E_CHANGED_MODE` MTA fallback keeps 20 ms loopback audio streaming reliably even from STA UI threads, while `GET`/`POST /api/stream/config` enforces strict localhost-only `403` protection against spoofed proxy headers.

## What's New in v1.1.0

- **Locked Resolution & FPS + Auto-Scale Toggle (OFF by default):** User-chosen resolution and target FPS remain strictly locked across transient network dips and preset switches (no silent `270p`/`480p` downgrades unless Auto-Scale is explicitly turned ON).
- **3D Game DXGI Auto-Recovery & Dual FPS HUD:** Automatic DXGI Desktop Duplication recovery for 3D/fullscreen games paired with a live Dual FPS HUD (`render/target FPS` + display refresh cap indicator).
- **Adaptive Mobile Touch-Gaming Builder:** Live modular touch-control builder with multi-touch joystick + Sprint Lock, Hold-RMB Roblox camera look & direct look, Hold/Toggle/Tap/Combo actions, zero-leak Radial Wheel, per-`.exe` game sub-profiles, JSON Export/Import, and Ghost Idle fade.

## Key Capabilities

- **Persistent 12-Digit Pairing & Private Share Links**
  - Persistent 12-digit host ID (`XXX XXX XXX XXX`) with UDP LAN discovery (`:8766`) and global rendezvous lookup.
  - One-click revocable, single-use, or time-expiring invite links (`/?invite=<token>`) with native zero-PIL ISO QR code generation.
  - Always-on Cloudflare Quick Tunnel management (`pycloudflared`) with proxy caching outside temporary bundle extraction folders.
- **High-Refresh Streaming Pipeline (Up to 144+ FPS / 4K)**
  - Python capture engine (`game_capture.py`) via DXGI Desktop Duplication (`dxcam`) with automatic `mss` fallback, 1ms `timeBeginPeriod(1)` pacing, and adaptive idle throttling in Work mode.
  - Hardware-accelerated WebRTC (`webrtc_gaming.py`) and WebCodecs `VideoDecoder` + WebGL2 renderer (`web/index.html`) with AIMD congestion control (`fast`, `balanced`, `crisp`, `game` presets, `720p`–`4K`, `Match Screen`, `60`–`240 FPS`).
  - Optional native C++20 Windows sidecar (`media_engine/src/main.cpp`) for zero-copy D3D11 + NVENC/AMF/QSV hardware H.264/HEVC encoding.
- **Real-Time WASAPI System Audio**
  - Host WASAPI loopback capture (`wasapi_audio.py`) streamed over WebRTC Opus (48 kHz stereo) or low-latency WebSocket PCM with synchronized host, per-session, and viewer mute controls.
- **Active Sessions Management (Windows Host, Web Portal & Mobile)**
  - Live **Active Sessions** view in the Windows PyQt5 UI (`native_gui.py`), Local Host Web Portal, and in-session **Active Session Options Sheet** (`#session-menu-sheet` on Desktop & Mobile).
  - Host can inspect connected device labels, IPs, transport, and live duration (`mm:ss`), enforce per-session **View-Only** (`input_locked`, immediately releasing all held keys) or **Mute**, and terminate single or all sessions (`session_terminated` without auto-reconnect loops).
  - Strictly localhost-guarded (`HTTP 403` for remote/tunnel origins) admin endpoints (`/api/sessions*`, `/api/invite/*`, `/api/settings`, `/api/display/*`, `/api/audio/config`).
- **Windows Input & Mobile Touch / Game Controls**
  - Win32 `SendInput` driver (`game_input.py`) with DirectInput ScanCodes (`KEYEVENTF_SCANCODE`), relative 3D camera mouse deltas, stuck-key failsafe (`release_all()`), text-field auto-detection, and foreground game classification.
  - Multi-touch mobile UI (`web/index.html`) with touch/trackpad modes, 1:1 virtual laptop keyboard, auto soft-keyboard trigger, and customizable game presets (GTA On-Foot/Driving, Racing, FPS, Action D-Pad).

## Architecture Overview

```text
open_desk.py          aiohttp server, WebRTC/WS transport, ACTIVE_SESSIONS, tunnel & rendezvous
native_gui.py         PyQt5 Windows Command Center (Home, Devices, Mobile & Web, Settings, Active Sessions)
web/index.html        Browser & Mobile client (WebCodecs GL2, WebRTC, audio player, touch overlays, session sheet)
web/deskline.css      Shared theme, home screen and connected devices
web/session.css       Session toolbar, settings, touch controls and layout editor
game_capture.py       DXGI Desktop Duplication / MSS screen capture + adaptive idle pacing
game_input.py         Win32 SendInput ScanCode driver, relative mouse, UAC/text-field probes, stuck-key failsafe
webrtc_gaming.py      Hardware encoder configuration (NVENC/QSV/AMF) & high-bitrate WebRTC tuning
media_sidecar.py      IPC watchdog manager for opendesk-media.exe GPU sidecar
wasapi_audio.py       WASAPI loopback capture & per-subscriber ring buffer
virtual_display.py    Windows IDD / display preset switcher with crash-safe state restoration
media_engine/         C++20 D3D11 + NVENC/MFT native sidecar source and MSVC build script
```

## Quick Start

### 1. Install Python Dependencies

```bash
pip install -r requirements.txt
```

### 2. Run Deskline

```bash
# Launch with native PyQt5 Desktop Command Center + Web/Mobile Portal
python open_desk.py

# Or run headless (server + web portal only)
python open_desk.py --no-gui --port 8088
```

Local admin portal opens on `http://127.0.0.1:8088`. Only requests arriving from loopback are permitted to modify security settings, invites, audio state, display modes, or active sessions.

### 3. Build the C++20 media engine (Windows MSVC x64)

```powershell
powershell -ExecutionPolicy Bypass -File media_engine\build_sidecar.ps1
```

This compiles `media_engine\build\opendesk-media.exe` using Visual Studio Build Tools (`vcvars64.bat`). Both Windows packaging scripts require this file.

### 4. Build Standalone Windows Executable (`Deskline.exe`)

```bash
pip install pyinstaller
python build_exe.py
```

Outputs `dist/Deskline.exe` (and syncs to `dist/Deskline/Deskline.exe`).

### 5. Build the Windows installer

Install Inno Setup 7, then run the installer build from the repository root.

```powershell
python build_installer.py
```

This builds a separate application folder and packages it as `dist/Deskline-Setup.exe`. Both build scripts also copy their finished executable to your Downloads folder when it is writable.

## Verification

```bash
python test_web_portal.py
python test_connected_ui_both_sides.py
python test_clipboard_sync.py
python test_text_clarity_and_mobile_thermal.py
python test_gaming_fps_and_res_lock.py
python test_mobile_gaming_builder.py
python test_deskline_sessions.py
python test_open_desk.py
python test_audio_and_pacing.py
python test_game_platform.py
python test_phase3_renderer_p2p.py
python test_phase4_virtual_display.py
python test_anydesk_ui_and_input.py
```

Desktop browser E2E checks use Microsoft Edge via Playwright (`playwright>=1.45` with `channel="msedge"`).

## Security Notes

- Host approval mode is enabled by default (`--approval`), and optional session PIN authentication uses constant-time comparison with per-IP rate limiting (5 attempts/minute).
- Administrative APIs (`/api/sessions*`, `/api/settings`, `/api/security/mode`, `/api/invite/*`, `/api/firewall/allow`, `/api/system/elevate`, `/api/display/*`, `/api/media/probe`) enforce `is_local_host_request` (`HTTP 403` for non-loopback or proxied tunnel headers) and sanitize remote `/api/status` & `/api/info` payloads.
