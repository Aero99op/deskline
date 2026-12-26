"""
build_exe.py
Optimized build script to compile Deskline into a standalone Windows executable (Deskline.exe).
"""

import importlib.util
import os
import sys
import shutil
import PyInstaller.__main__
from build_installer import APP_VERSION, generate_deskline_ico, generate_version_file


def build():
    print("============================================================")
    print("FAST-BUILDING STANDALONE DESKLINE.EXE VIA PYINSTALLER")
    print("============================================================")

    import pycloudflared
    cloudflared_dir = os.path.dirname(os.path.abspath(pycloudflared.__file__))
    cloudflared_exe = os.path.join(cloudflared_dir, "cloudflared-windows-amd64.exe")
    download_toml = os.path.join(cloudflared_dir, "download_url.toml")

    assert os.path.exists(cloudflared_exe), f"Missing {cloudflared_exe}"
    assert os.path.exists(download_toml), f"Missing {download_toml}"

    dist_dir = os.path.abspath("dist")

    # Exclude massive unrelated scientific/browser packages from scanning
    excludes = [
        "torch", "torchvision", "torchaudio",
        "playwright", "notebook", "jupyter", "IPython", "ipykernel", "nbformat",
        "matplotlib", "scipy", "pandas", "sympy", "pytest", "unittest",
        "tkinter", "tcl", "PIL", "sqlalchemy", "pyarrow", "tables"
    ]

    web_dir = os.path.abspath("web")
    sidecar_exe = os.path.abspath(os.path.join("media_engine", "build", "opendesk-media.exe"))
    assert os.path.exists(sidecar_exe), f"Missing Phase 2 native sidecar binary: {sidecar_exe}"
    ico_path = generate_deskline_ico(os.path.abspath(os.path.join("installer", "deskline.ico")))

    args = [
        "open_desk.py",
        "--name=Deskline",
        "--onefile",
        "--windowed",
        "--clean",
        "--noconfirm",
        f"--icon={ico_path}",
        f"--version-file={generate_version_file(APP_VERSION)}",
        f"--add-binary={cloudflared_exe};pycloudflared",
        f"--add-binary={sidecar_exe};media_bin",
        f"--add-data={download_toml};pycloudflared",
        "--hidden-import=pycloudflared",
        "--hidden-import=pycloudflared.try_cloudflare",
        "--hidden-import=pycloudflared.util",
        "--hidden-import=aiohttp",
        "--hidden-import=mss",
        "--hidden-import=cv2",
        "--hidden-import=numpy",
        "--hidden-import=pyautogui",
        "--hidden-import=websockets",
        "--hidden-import=aiortc",
        "--hidden-import=av",
        "--hidden-import=PyQt5",
        "--hidden-import=PyQt5.QtWidgets",
        "--hidden-import=PyQt5.QtCore",
        "--hidden-import=PyQt5.QtGui",
        "--hidden-import=native_gui",
        "--hidden-import=qrcode",
        "--hidden-import=psutil",
        "--hidden-import=game_input",
        "--hidden-import=game_capture",
        "--hidden-import=virtual_display",
        "--hidden-import=webrtc_gaming",
        "--hidden-import=media_sidecar",
        "--hidden-import=wasapi_audio",
        "--hidden-import=win32gui",
        "--hidden-import=win32process",
        "--hidden-import=win32con",
    ]
    for opt_mod in ("dxcam", "bettercam"):
        if importlib.util.find_spec(opt_mod) is not None:
            args.append(f"--hidden-import={opt_mod}")

    if os.path.exists(web_dir):
        args.append(f"--add-data={web_dir};web")

    for exc in excludes:
        args.append(f"--exclude-module={exc}")

    print("Running optimized single-file PyInstaller build...")
    PyInstaller.__main__.run(args)

    output_exe = os.path.join(dist_dir, "Deskline.exe")
    if not os.path.exists(output_exe):
        output_exe = os.path.join(dist_dir, "Deskline", "Deskline.exe")

    if os.path.exists(output_exe):
        # Ensure it is available in dist/Deskline/Deskline.exe as well, cleaning stale --onedir artifacts
        dist_folder = os.path.join(dist_dir, "Deskline")
        os.makedirs(dist_folder, exist_ok=True)
        for stale_dir in ("_internal", "web"):
            stale_path = os.path.join(dist_folder, stale_dir)
            if os.path.exists(stale_path):
                shutil.rmtree(stale_path, ignore_errors=True)
        dist_folder_exe = os.path.join(dist_folder, "Deskline.exe")
        if output_exe != dist_folder_exe:
            shutil.copy2(output_exe, dist_folder_exe)

        # Copy directly to user Downloads folder to keep Deskline.exe synced
        user_downloads = os.path.expanduser(r"~\Downloads")
        dl_target = os.path.join(user_downloads, "Deskline.exe")
        try:
            shutil.copy2(output_exe, dl_target)
            print(f"Copied standalone executable to Downloads: {dl_target}")
        except Exception as e:
            print(f"Note: Could not copy to Downloads: {e}")

        size_mb = os.path.getsize(output_exe) / (1024 * 1024)
        print("\n============================================================")
        print(f"SUCCESS: BUILT PORTABLE STANDALONE {output_exe} ({size_mb:.2f} MB)")
        print("============================================================")
        return output_exe
    else:
        raise RuntimeError("Build finished but Deskline.exe was not found!")

if __name__ == "__main__":
    build()
