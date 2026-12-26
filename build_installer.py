#!/usr/bin/env python3
"""
build_installer.py
Builds a standalone, zero-dependency Windows Setup Installer (Deskline-Setup.exe).

End users simply double-click Deskline-Setup.exe with zero Python install,
zero VC++ runtime prerequisites, and zero command-line steps:
  1. Generates multi-resolution Windows application icon (installer/deskline.ico).
  2. Bundles Deskline via PyInstaller --onedir into dist/installer_payload/Deskline
     (fast cold startup without temp-folder unpack friction) and guarantees
     vcruntime140.dll / vcruntime140_1.dll / msvcp140.dll are included.
  3. Compiles installer/Deskline.iss via Inno Setup (ISCC.exe) -> dist/Deskline-Setup.exe.
  4. Copies the final installer to ~/Downloads/Deskline-Setup.exe when writable.
"""

import argparse
import hashlib
import importlib.util
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

APP_VERSION = "26.1.2"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
RUNTIME_DLLS = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")


def generate_version_file(version: str) -> Path:
    """Share Windows file and product metadata across both PyInstaller builds."""
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable,
        VarFileInfo, VarStruct, VSVersionInfo,
    )

    parts = tuple(int(part) for part in version.split("."))
    if not 1 <= len(parts) <= 4 or any(not 0 <= part <= 65535 for part in parts):
        raise ValueError(f"Invalid Windows version: {version}")
    numbers = parts + (0,) * (4 - len(parts))
    metadata = VSVersionInfo(
        ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("FileDescription", "Deskline Remote Desktop"),
                StringStruct("FileVersion", version),
                StringStruct("OriginalFilename", "Deskline.exe"),
                StringStruct("ProductName", "Deskline"),
                StringStruct("ProductVersion", version),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )
    path = Path(__file__).resolve().parent / "build" / "Deskline-version.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(metadata), encoding="utf-8")
    return path


def generate_deskline_ico(ico_path: str) -> str:
    """Create a multi-resolution PNG-in-ICO file cleanly using Qt QPainter (zero PIL)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtCore import QBuffer, QIODevice
    from PyQt5.QtWidgets import QApplication
    import native_gui

    app = QApplication.instance() or QApplication(["deskline-icon-gen"])
    _ = app

    png_frames: List[bytes] = []
    for sz in ICON_SIZES:
        icon = native_gui.create_anydesk_icon(sz)
        pixmap = icon.pixmap(sz, sz)
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        ok = pixmap.save(buf, "PNG")
        buf.close()
        if not ok:
            raise RuntimeError(f"Failed to serialize {sz}x{sz} icon PNG frame")
        png_frames.append(bytes(buf.data()))

    os.makedirs(os.path.dirname(os.path.abspath(ico_path)), exist_ok=True)
    header = struct.pack("<HHH", 0, 1, len(ICON_SIZES))
    offset = 6 + 16 * len(ICON_SIZES)
    entries = bytearray()
    blob = bytearray()
    for sz, png in zip(ICON_SIZES, png_frames):
        dim_byte = 0 if sz >= 256 else sz
        entries.extend(
            struct.pack(
                "<BBBBHHII",
                dim_byte,
                dim_byte,
                0,
                0,
                1,
                32,
                len(png),
                offset,
            )
        )
        blob.extend(png)
        offset += len(png)

    with open(ico_path, "wb") as f:
        f.write(header)
        f.write(bytes(entries))
        f.write(bytes(blob))
    return ico_path


def find_iscc_executable() -> Optional[str]:
    """Locate Inno Setup command-line compiler (ISCC.exe)."""
    from_path = shutil.which("ISCC.exe") or shutil.which("iscc")
    if from_path and os.path.isfile(from_path):
        return from_path

    candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 7", "ISCC.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 6", "ISCC.exe"),
        r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe",
        r"C:\Program Files\Inno Setup 7\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def ensure_vc_runtime_dlls(internal_dir: str) -> List[str]:
    """Guarantee Microsoft VC++ runtime DLLs sit inside _internal for fresh Windows PCs."""
    copied: List[str] = []
    search_dirs = [
        os.path.dirname(os.path.abspath(sys.executable)),
        r"C:\Windows\System32",
    ]
    for dll in RUNTIME_DLLS:
        dst = os.path.join(internal_dir, dll)
        if os.path.isfile(dst):
            continue
        src = next((os.path.join(d, dll) for d in search_dirs if d and os.path.isfile(os.path.join(d, dll))), None)
        if not src:
            raise RuntimeError(f"Required runtime DLL not found for installer payload: {dll}")
        shutil.copy2(src, dst)
        copied.append(dll)
    return copied


def build_onedir_payload(root_dir: str, ico_path: str, version: str = APP_VERSION) -> str:
    """Compile PyInstaller --onedir payload into dist/installer_payload/Deskline."""
    import PyInstaller.__main__
    import pycloudflared

    cloudflared_dir = os.path.dirname(os.path.abspath(pycloudflared.__file__))
    cloudflared_exe = os.path.join(cloudflared_dir, "cloudflared-windows-amd64.exe")
    download_toml = os.path.join(cloudflared_dir, "download_url.toml")
    web_dir = os.path.join(root_dir, "web")
    sidecar_exe = os.path.join(root_dir, "media_engine", "build", "opendesk-media.exe")

    assert os.path.isfile(cloudflared_exe), f"Missing {cloudflared_exe}"
    assert os.path.isfile(download_toml), f"Missing {download_toml}"
    assert os.path.isdir(web_dir), f"Missing {web_dir}"
    assert os.path.isfile(sidecar_exe), f"Missing Phase 2 native sidecar binary: {sidecar_exe}"

    payload_dist = os.path.join(root_dir, "dist", "installer_payload")
    payload_work = os.path.join(root_dir, "build", "installer_payload")
    spec_dir = os.path.join(root_dir, "build", "installer_spec")
    shutil.rmtree(payload_dist, ignore_errors=True)
    os.makedirs(payload_dist, exist_ok=True)
    os.makedirs(spec_dir, exist_ok=True)

    excludes = [
        "torch", "torchvision", "torchaudio",
        "playwright", "notebook", "jupyter", "IPython", "ipykernel", "nbformat",
        "matplotlib", "scipy", "pandas", "sympy", "pytest", "unittest",
        "tkinter", "tcl", "PIL", "sqlalchemy", "pyarrow", "tables",
    ]
    hidden_imports = [
        "pycloudflared",
        "pycloudflared.try_cloudflare",
        "pycloudflared.util",
        "aiohttp",
        "mss",
        "cv2",
        "numpy",
        "pyautogui",
        "websockets",
        "aiortc",
        "av",
        "PyQt5",
        "PyQt5.QtWidgets",
        "PyQt5.QtCore",
        "PyQt5.QtGui",
        "native_gui",
        "qrcode",
        "psutil",
        "game_input",
        "game_capture",
        "virtual_display",
        "webrtc_gaming",
        "media_sidecar",
        "wasapi_audio",
        "win32gui",
        "win32process",
        "win32con",
    ]
    for opt_mod in ("dxcam", "bettercam"):
        if importlib.util.find_spec(opt_mod) is not None:
            hidden_imports.append(opt_mod)

    args = [
        os.path.join(root_dir, "open_desk.py"),
        "--name=Deskline",
        "--onedir",
        "--windowed",
        "--clean",
        "--noconfirm",
        f"--icon={ico_path}",
        f"--version-file={generate_version_file(version)}",
        f"--distpath={payload_dist}",
        f"--workpath={payload_work}",
        f"--specpath={spec_dir}",
        f"--add-binary={cloudflared_exe};pycloudflared",
        f"--add-binary={sidecar_exe};media_bin",
        f"--add-data={download_toml};pycloudflared",
        f"--add-data={web_dir};web",
    ]
    for hi in hidden_imports:
        args.append(f"--hidden-import={hi}")
    for exc in excludes:
        args.append(f"--exclude-module={exc}")

    print("Building zero-dependency PyInstaller --onedir payload...")
    PyInstaller.__main__.run(args)

    app_dir = os.path.join(payload_dist, "Deskline")
    app_exe = os.path.join(app_dir, "Deskline.exe")
    internal_dir = os.path.join(app_dir, "_internal")
    assert os.path.isfile(app_exe), f"Expected payload executable missing: {app_exe}"
    assert os.path.isdir(internal_dir), f"Expected _internal directory missing: {internal_dir}"

    copied_dlls = ensure_vc_runtime_dlls(internal_dir)
    if copied_dlls:
        print(f"Bundled missing VC++ runtime DLLs into _internal: {copied_dlls}")
    else:
        print("Verified all required VC++ runtime DLLs already present in _internal.")
    return app_dir


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().upper()


def build_installer(version: str = APP_VERSION, skip_pyinstaller: bool = False) -> str:
    root_dir = os.path.dirname(os.path.abspath(__file__))
    installer_dir = os.path.join(root_dir, "installer")
    iss_path = os.path.join(installer_dir, "Deskline.iss")
    ico_path = os.path.join(installer_dir, "deskline.ico")
    out_dir = os.path.join(root_dir, "dist")
    os.makedirs(out_dir, exist_ok=True)

    assert os.path.isfile(iss_path), f"Missing Inno Setup script: {iss_path}"
    iscc = find_iscc_executable()
    if not iscc:
        raise RuntimeError(
            "Inno Setup compiler (ISCC.exe) not found. Install Inno Setup 7 or add ISCC.exe to PATH."
        )

    print(f"Generating app icon: {ico_path}")
    generate_deskline_ico(ico_path)

    payload_dir = os.path.join(root_dir, "dist", "installer_payload", "Deskline")
    if not (skip_pyinstaller and os.path.isfile(os.path.join(payload_dir, "Deskline.exe"))):
        payload_dir = build_onedir_payload(root_dir, ico_path, version)

    print(f"Compiling Windows installer via {iscc}...")
    cmd = [
        iscc,
        f"/DAppVersion={version}",
        f"/DPayloadDir={payload_dir}",
        f"/DOutputDir={out_dir}",
        iss_path,
    ]
    res = subprocess.run(cmd, cwd=installer_dir)
    if res.returncode != 0:
        raise RuntimeError(f"ISCC failed with exit code {res.returncode}")

    setup_exe = os.path.join(out_dir, "Deskline-Setup.exe")
    assert os.path.isfile(setup_exe), f"Installer output missing: {setup_exe}"

    dl_dir = os.path.expanduser(r"~\Downloads")
    if os.path.isdir(dl_dir):
        dl_setup = os.path.join(dl_dir, "Deskline-Setup.exe")
        try:
            shutil.copy2(setup_exe, dl_setup)
            print(f"Synced installer to Downloads: {dl_setup}")
        except Exception as exc:
            print(f"Note: Could not copy installer to Downloads: {exc}")

    size_bytes = os.path.getsize(setup_exe)
    size_mb = size_bytes / (1024 * 1024)
    digest = sha256_file(setup_exe)
    print("\n============================================================")
    print(f"SUCCESS: BUILT WINDOWS INSTALLER {setup_exe}")
    print(f"Size:    {size_mb:.2f} MB ({size_bytes} bytes)")
    print(f"SHA-256: {digest}")
    print("============================================================")
    return setup_exe


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone Deskline-Setup.exe installer")
    parser.add_argument("--version", default=APP_VERSION, help=f"Installer version (default: {APP_VERSION})")
    parser.add_argument(
        "--skip-pyinstaller",
        action="store_true",
        help="Reuse existing dist/installer_payload/Deskline if present",
    )
    args = parser.parse_args()
    build_installer(version=args.version, skip_pyinstaller=args.skip_pyinstaller)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
