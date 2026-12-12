"""High-FPS Windows screen capture with DXGI Desktop Duplication, 1ms timer, resolution scaling, and idle detection."""

from __future__ import annotations

import atexit
import ctypes
import importlib
import logging
import subprocess
import sys
import threading
import time
from types import ModuleType
from typing import Any, Dict, List, Optional, Tuple
import zlib

import cv2
import mss
import numpy as np

logger = logging.getLogger("OpenDesk.Capture")

RESOLUTION_PRESETS: Dict[str, Optional[Tuple[int, int]]] = {
    "native": None,
    "270p": (480, 270),
    "324p": (576, 324),
    "360p": (640, 360),
    "480p": (854, 480),
    "540p": (960, 540),
    "720p": (1280, 720),
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "4k": (3840, 2160),
    "match_client": None,
}

_PROBE_LOCK = threading.RLock()
_DXGI_FACTORY_LOCK = threading.RLock()
_DXGI_CAM_REFS: Dict[int, int] = {}
_PIP_PROBED = False
_DXGI_MODULE: Optional[ModuleType] = None
_DXGI_MODULE_NAME: str = ""
_DXGI_WARMED: bool = False

_TIMER_LOCK = threading.Lock()
_TIMER_REFS: Dict[int, int] = {}
_WINMM = ctypes.windll.winmm if sys.platform == "win32" else None
_OLE32 = ctypes.WinDLL("ole32") if sys.platform == "win32" else None
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = -2147417850


def _coinit_com() -> bool:
    """Initialize COM on the current thread (STA matching comtypes); return True iff CoUninitialize is needed."""
    if sys.platform != "win32" or _OLE32 is None:
        return False
    try:
        hr = int(_OLE32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED))
        if hr in (0, 1):
            return True
        if hr == _RPC_E_CHANGED_MODE or (hr & 0xFFFFFFFF) == 0x80010106:
            return False
    except Exception:
        pass
    return False


def _couninit_com(did_co: bool) -> None:
    """Uninitialize COM on the current thread only when this thread initialized it."""
    if did_co and sys.platform == "win32" and _OLE32 is not None:
        try:
            _OLE32.CoUninitialize()
        except Exception:
            pass


def acquire_high_res_timer(period_ms: int = 1) -> bool:
    """Acquire a refcounted Windows multimedia timer period (default 1ms) for frame pacing."""
    if sys.platform != "win32" or _WINMM is None:
        return False
    p = max(1, min(15, int(period_ms)))
    with _TIMER_LOCK:
        cnt = _TIMER_REFS.get(p, 0)
        if cnt == 0:
            try:
                res = int(_WINMM.timeBeginPeriod(p))
                if res != 0:
                    return False
            except Exception:
                return False
        _TIMER_REFS[p] = cnt + 1
        return True


def release_high_res_timer(period_ms: int = 1) -> None:
    """Release a previously acquired Windows multimedia timer period."""
    if sys.platform != "win32" or _WINMM is None:
        return
    p = max(1, min(15, int(period_ms)))
    with _TIMER_LOCK:
        cnt = _TIMER_REFS.get(p, 0)
        if cnt <= 0:
            return
        if cnt == 1:
            _TIMER_REFS.pop(p, None)
            try:
                _WINMM.timeEndPeriod(p)
            except Exception:
                pass
        else:
            _TIMER_REFS[p] = cnt - 1


@atexit.register
def _cleanup_all_timers() -> None:
    if sys.platform != "win32" or _WINMM is None:
        return
    with _TIMER_LOCK:
        for p in list(_TIMER_REFS.keys()):
            try:
                _WINMM.timeEndPeriod(p)
            except Exception:
                pass
        _TIMER_REFS.clear()


def normalize_resolution_name(resolution: str) -> str:
    """Normalize resolution selector strings to canonical keys (``native``, ``720p``, ``1080p``, ``1440p``, ``4k``, ``match_client``)."""
    raw = str(resolution or "native").strip().lower()
    if raw in ("match_client", "match-client", "match client", "match_screen", "matchscreen", "client"):
        return "match_client"
    if raw in ("4k", "2160p", "uhd", "3840x2160"):
        return "4k"
    if raw in ("1440p", "qhd", "2k", "2560x1440"):
        return "1440p"
    if raw in ("1080p", "fhd", "1920x1080"):
        return "1080p"
    if raw in ("720p", "hd", "1280x720"):
        return "720p"
    if raw in ("540p", "960x540"):
        return "540p"
    if raw in ("480p", "sd", "854x480"):
        return "480p"
    if raw in ("360p", "640x360"):
        return "360p"
    if raw in ("324p", "576x324"):
        return "324p"
    if raw in ("270p", "480x270"):
        return "270p"
    return "native"


def resolve_target_dimensions(
    src_w: int,
    src_h: int,
    resolution: str,
    client_size: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int]:
    """Compute even output ``(width, height)`` fitting ``resolution`` preset or ``client_size`` for ``match_client``."""
    w = max(2, int(src_w))
    h = max(2, int(src_h))
    key = normalize_resolution_name(resolution)
    if key == "match_client" and isinstance(client_size, (tuple, list)) and len(client_size) == 2:
        try:
            cw = int(client_size[0])
            ch = int(client_size[1])
        except Exception:
            cw, ch = 0, 0
        if cw > 0 and ch > 0:
            cw = max(320, min(3840, cw))
            ch = max(240, min(2160, ch))
            cw -= cw % 2
            ch -= ch % 2
            return max(320, cw), max(240, ch)

    target = RESOLUTION_PRESETS.get(key)
    if target is None:
        return max(2, w - (w % 2)), max(2, h - (h % 2))

    max_w, max_h = target
    ratio = min(max_w / max(1, w), max_h / max(1, h))
    out_w = max(2, int(round(w * ratio)))
    out_h = max(2, int(round(h * ratio)))
    return out_w - (out_w % 2), out_h - (out_h % 2)


def _fast_frame_digest(frame: np.ndarray) -> int:
    """Compute a fast subsampled CRC32 digest across a 32px grid to detect static desktop frames."""
    try:
        sampled = np.ascontiguousarray(frame[::32, ::32])
        return int(zlib.crc32(sampled.tobytes()))
    except Exception:
        return 0


def probe_dxgi_backend(auto_install: bool = True, pip_timeout_sec: float = 45.0) -> Optional[ModuleType]:
    """Probe whether ``dxcam`` or ``bettercam`` is available, optionally installing ``dxcam``.

    If ``pip install dxcam`` fails or is blocked (for example offline, frozen executable,
    or incompatible wheel), errors are caught cleanly and ``None`` is returned so MSS is used.
    """
    global _PIP_PROBED, _DXGI_MODULE, _DXGI_MODULE_NAME

    if sys.platform != "win32":
        return None

    with _PROBE_LOCK:
        if _DXGI_MODULE is not None:
            return _DXGI_MODULE

        for mod_name in ("dxcam", "bettercam"):
            try:
                mod = importlib.import_module(mod_name)
                _DXGI_MODULE = mod
                _DXGI_MODULE_NAME = mod_name
                return mod
            except Exception:
                continue

        if _PIP_PROBED or not auto_install or getattr(sys, "frozen", False):
            _PIP_PROBED = True
            return None

        _PIP_PROBED = True
        try:
            logger.info("DXGI capture module not found; attempting 'pip install dxcam'...")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    "--disable-pip-version-check",
                    "--quiet",
                    "dxcam",
                ],
                capture_output=True,
                text=True,
                timeout=pip_timeout_sec,
                check=False,
            )
            if proc.returncode == 0:
                importlib.invalidate_caches()
                mod = importlib.import_module("dxcam")
                _DXGI_MODULE = mod
                _DXGI_MODULE_NAME = "dxcam"
                logger.info("Successfully installed and loaded 'dxcam' DXGI backend.")
                return mod
            logger.warning(
                "pip install dxcam exited with code %s; keeping MSS fallback. stderr=%s",
                proc.returncode,
                (proc.stderr or "").strip()[:300],
            )
        except Exception as exc:
            logger.warning("DXGI probe/install failed (%s); keeping MSS fallback.", exc)

        return None


def warmup_dxgi_before_nvenc() -> bool:
    """Bind DXGI display adapter via dxcam once BEFORE CUDA/NVENC encoder probes initialize on hybrid GPUs."""
    global _DXGI_WARMED
    if sys.platform != "win32":
        return False
    with _DXGI_FACTORY_LOCK:
        if _DXGI_WARMED or _DXGI_CAM_REFS:
            _DXGI_WARMED = True
            return True
        mod = probe_dxgi_backend(auto_install=False)
        if mod is None:
            return False
        did_co = _coinit_com()
        cam = None
        try:
            cam = mod.create(output_idx=0, output_color="BGR")
            if cam is not None:
                _DXGI_WARMED = True
                return True
        except Exception as exc:
            logger.debug("DXGI warmup skipped (%s).", exc)
        finally:
            if cam is not None:
                try:
                    if hasattr(cam, "release"):
                        cam.release()
                except Exception:
                    pass
                cam = None
            _couninit_com(did_co)
        return False


class GameScreenCapture:
    """Thread-safe high-FPS game & adaptive work screen capture using DXGI with MSS fallback."""

    def __init__(
        self,
        target_fps: int = 60,
        monitor_idx: int = 0,
        auto_install: bool = True,
        dxgi_retry_interval: float = 10.0,
        resolution: str = "native",
        mode: str = "gaming",
    ) -> None:
        self.target_fps: int = max(1, min(240, int(target_fps)))
        self.monitor_idx: int = max(0, int(monitor_idx))
        self.resolution: str = normalize_resolution_name(resolution)
        self.mode: str = "work" if str(mode or "gaming").strip().lower() == "work" else "gaming"
        self.backend_name: str = "MSS"
        self.monitor_size: Tuple[int, int] = (1920, 1080)
        self.last_capture_ms: float = 0.0
        self.last_frame_changed: bool = True

        self._auto_install: bool = bool(auto_install)
        self._dxgi_retry_interval: float = max(1.0, float(dxgi_retry_interval))
        self._last_dxgi_attempt: float = 0.0
        self._dxgi_ever_attempted: bool = False
        self._dxgi_warned: bool = False

        self._lock = threading.RLock()
        self._frame_cond = threading.Condition(self._lock)
        self._closed: bool = False
        self._camera: Any = None
        self._dxgi_thread: Optional[threading.Thread] = None
        self._dxgi_stop_event: Optional[threading.Event] = None
        self._dxgi_worker_gen: int = 0
        self._dxgi_init_ok: bool = False
        self._dxgi_latest_frame: Optional[np.ndarray] = None
        self._dxgi_seq: int = 0
        self._last_consumed_seq: int = 0
        self._last_frame: Optional[np.ndarray] = None
        self._last_scaled_frame: Optional[np.ndarray] = None
        self._last_scaled_res: str = self.resolution
        self._last_frame_digest: Optional[int] = None
        self._timer_acquired: bool = acquire_high_res_timer(1)

        # MSS instances use thread-local GDI handles on Windows; keep one per thread.
        self._mss_local = threading.local()
        self._mss_instances: List[Any] = []

        self._detect_monitor_size_mss()
        self._init_dxgi()

    def __enter__(self) -> "GameScreenCapture":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _get_mss(self) -> Any:
        sct = getattr(self._mss_local, "sct", None)
        if sct is None:
            sct = mss.mss()
            self._mss_local.sct = sct
            with self._lock:
                self._mss_instances.append(sct)
        return sct

    def _resolve_mss_monitor(self, sct: Any) -> dict:
        monitors = sct.monitors
        # mss.monitors[0] is the virtual all-monitors bbox; 1..N are physical outputs.
        idx = self.monitor_idx + 1
        if idx < len(monitors):
            return monitors[idx]
        if len(monitors) > 1:
            return monitors[1]
        return monitors[0]

    def _detect_monitor_size_mss(self) -> None:
        try:
            sct = self._get_mss()
            mon = self._resolve_mss_monitor(sct)
            w = int(mon["width"])
            h = int(mon["height"])
            if w > 0 and h > 0:
                self.monitor_size = (w, h)
        except Exception as exc:
            logger.debug("MSS monitor size detection failed: %s", exc)

    def _release_dxgi_camera(self, cam: Any = None) -> None:
        if cam is None:
            cam = self._camera
            self._camera = None
        elif self._camera is cam:
            self._camera = None
        if cam is None:
            return
        with _DXGI_FACTORY_LOCK:
            cid = id(cam)
            cnt = _DXGI_CAM_REFS.get(cid, 0)
            if cnt > 1:
                _DXGI_CAM_REFS[cid] = cnt - 1
                return
            _DXGI_CAM_REFS.pop(cid, None)
            try:
                if getattr(cam, "is_capturing", False) and hasattr(cam, "stop"):
                    cam.stop()
            except Exception:
                pass
            try:
                if hasattr(cam, "release"):
                    cam.release()
            except Exception:
                pass

    def _stop_dxgi_worker(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._dxgi_worker_gen += 1
            stop_evt = self._dxgi_stop_event
            self._dxgi_stop_event = None
            worker = self._dxgi_thread
            self._dxgi_thread = None
            self._frame_cond.notify_all()
        if stop_evt is not None:
            stop_evt.set()
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=timeout)

    def _dxgi_worker_loop(
        self,
        mod: ModuleType,
        gen: int,
        ready_evt: threading.Event,
        stop_evt: threading.Event,
    ) -> None:
        """Dedicated COM-affine worker thread owning dxcam create, paced grabbing, and release."""
        did_co = _coinit_com()
        cam = None
        try:
            try:
                with _DXGI_FACTORY_LOCK:
                    cam = mod.create(output_idx=self.monitor_idx, output_color="BGR")
                    if cam is not None:
                        cid = id(cam)
                        _DXGI_CAM_REFS[cid] = _DXGI_CAM_REFS.get(cid, 0) + 1
                if cam is None:
                    with self._lock:
                        if not self._closed and self._dxgi_worker_gen == gen:
                            self.backend_name = "MSS"
                            self._dxgi_init_ok = False
                            self._last_dxgi_attempt = time.monotonic()
                    return

                w = int(getattr(cam, "width", 0) or 0)
                h = int(getattr(cam, "height", 0) or 0)
                with self._lock:
                    if self._closed or self._dxgi_worker_gen != gen:
                        return
                    if w > 0 and h > 0:
                        self.monitor_size = (w, h)
                    self._camera = cam
                    self.backend_name = "DXGI"
                    self._dxgi_warned = False
                    self._dxgi_init_ok = True
                    self._last_dxgi_attempt = time.monotonic()
                    fps_snapshot = self.target_fps
                logger.info(
                    "DXGI capture initialized via %s (monitor=%d, size=%dx%d, target_fps=%d).",
                    _DXGI_MODULE_NAME or "dxgi",
                    self.monitor_idx,
                    self.monitor_size[0],
                    self.monitor_size[1],
                    fps_snapshot,
                )
            except Exception as exc:
                err_low = str(exc).lower()
                with self._lock:
                    if "-2005270524" in err_low or "0x887a0004" in err_low or "not supported" in err_low:
                        self._dxgi_retry_interval = max(self._dxgi_retry_interval, 300.0)
                    if not self._dxgi_warned:
                        logger.warning("DXGI init failed (%s); falling back to MSS.", exc)
                        self._dxgi_warned = True
                    else:
                        logger.debug("DXGI retry init failed (%s); keeping MSS.", exc)
                    self._camera = None
                    self.backend_name = "MSS"
                    self._dxgi_init_ok = False
                    self._last_dxgi_attempt = time.monotonic()
                return
            finally:
                ready_evt.set()

            next_due = time.perf_counter()
            while not stop_evt.is_set():
                with self._lock:
                    if (
                        self._closed
                        or self._dxgi_worker_gen != gen
                        or self.backend_name != "DXGI"
                        or self._camera is not cam
                    ):
                        break
                    fps = max(1, min(240, int(self.target_fps)))

                interval = 1.0 / fps
                now = time.perf_counter()
                if now < next_due:
                    rem = next_due - now
                    if rem > 0.0015:
                        stop_evt.wait(min(rem - 0.0005, 0.008))
                        continue

                try:
                    frame = cam.grab()
                except Exception as exc:
                    logger.warning("DXGI grab dropped (%s); switching to MSS fallback.", exc)
                    with self._lock:
                        if self._dxgi_worker_gen == gen:
                            self.backend_name = "MSS"
                            if self._camera is cam:
                                self._camera = None
                            self._last_dxgi_attempt = time.monotonic()
                            self._frame_cond.notify_all()
                    break

                if frame is None:
                    next_due = time.perf_counter() + 0.0015
                    stop_evt.wait(0.0015)
                    continue

                raw_bgr = (
                    frame
                    if (frame.flags["C_CONTIGUOUS"] and frame.dtype == np.uint8)
                    else np.ascontiguousarray(frame, dtype=np.uint8)
                )
                fh, fw = raw_bgr.shape[:2]
                with self._frame_cond:
                    if (
                        self._closed
                        or self._dxgi_worker_gen != gen
                        or self.backend_name != "DXGI"
                        or self._camera is not cam
                    ):
                        break
                    if fw > 0 and fh > 0:
                        self.monitor_size = (fw, fh)
                    self._dxgi_latest_frame = raw_bgr
                    self._dxgi_seq += 1
                    self._frame_cond.notify_all()

                tn = time.perf_counter()
                next_due += interval
                if next_due < tn - interval:
                    next_due = tn
        finally:
            ready_evt.set()
            # Release dxcam COM instance on the exact worker thread that created it before CoUninitialize.
            self._release_dxgi_camera(cam)
            cam = None
            _couninit_com(did_co)
            with self._lock:
                if self._dxgi_worker_gen == gen:
                    self._dxgi_thread = None
                    if self._dxgi_stop_event is stop_evt:
                        self._dxgi_stop_event = None
                self._frame_cond.notify_all()

    def _init_dxgi(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._dxgi_ever_attempted = True
            mod = probe_dxgi_backend(auto_install=self._auto_install)
            if mod is None:
                self.backend_name = "MSS"
                self._last_dxgi_attempt = time.monotonic()
                return False

        self._stop_dxgi_worker()

        with self._lock:
            if self._closed:
                return False
            self._dxgi_worker_gen += 1
            gen = self._dxgi_worker_gen
            ready_evt = threading.Event()
            stop_evt = threading.Event()
            self._dxgi_stop_event = stop_evt
            self._dxgi_init_ok = False
            self._dxgi_latest_frame = None
            self._dxgi_seq = 0
            self._last_consumed_seq = 0
            worker = threading.Thread(
                target=self._dxgi_worker_loop,
                args=(mod, gen, ready_evt, stop_evt),
                name=f"OpenDesk-DXGI-{self.monitor_idx}",
                daemon=True,
            )
            self._dxgi_thread = worker
            worker.start()

        ready_evt.wait(timeout=1.5)
        with self._lock:
            return bool(self._dxgi_init_ok and self.backend_name == "DXGI" and not self._closed)

    def _prepare_scaled_frame(self, bgr: np.ndarray) -> np.ndarray:
        """Scale ``bgr`` to match ``self.resolution`` with even dimensions if needed."""
        src_h, src_w = bgr.shape[:2]
        out_w, out_h = resolve_target_dimensions(src_w, src_h, self.resolution)
        if out_w == src_w and out_h == src_h:
            return bgr
        if out_w <= src_w and out_h <= src_h and (src_w - out_w <= 1 and src_h - out_h <= 1):
            return np.ascontiguousarray(bgr[:out_h, :out_w])
        return np.ascontiguousarray(cv2.resize(bgr, (out_w, out_h), interpolation=cv2.INTER_LINEAR))

    def _grab_mss(self) -> Optional[np.ndarray]:
        try:
            sct = self._get_mss()
            mon = self._resolve_mss_monitor(sct)
            raw = sct.grab(mon)
            arr = np.asarray(raw, dtype=np.uint8)
            if arr.ndim != 3 or arr.shape[2] < 3:
                return None
            # Convert BGRA -> BGR via SIMD OpenCV instead of slower numpy slice copy.
            bgr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
            h, w = bgr.shape[:2]
            if w > 0 and h > 0:
                self.monitor_size = (w, h)
            return bgr
        except Exception as exc:
            logger.debug("MSS grab failed (e.g. UAC/locked desktop): %s", exc)
            return None

    def grab_frame_with_meta(self) -> Tuple[Optional[np.ndarray], Dict[str, Any]]:
        """Capture and return ``(scaled_bgr, meta)`` including ``changed``, ``capture_ms``, and ``backend``."""
        t0 = time.perf_counter()
        with self._lock:
            if self._closed:
                return None, {"changed": False, "capture_ms": 0.0, "backend": self.backend_name, "width": 0, "height": 0}
            cam = self._camera
            backend = self.backend_name
            cur_res = self.resolution

        raw_bgr: Optional[np.ndarray] = None
        changed = True

        if backend == "DXGI" and cam is not None:
            with self._frame_cond:
                if self._dxgi_seq == 0 and self.backend_name == "DXGI" and not self._closed:
                    self._frame_cond.wait_for(
                        lambda: self._closed or self._dxgi_seq > 0 or self.backend_name != "DXGI",
                        timeout=0.1,
                    )
                seq = self._dxgi_seq
                buffered = self._dxgi_latest_frame
                backend = self.backend_name
                if backend == "DXGI" and buffered is not None:
                    if seq == self._last_consumed_seq:
                        if self._last_scaled_frame is not None and self._last_scaled_res == cur_res:
                            elapsed_ms = (time.perf_counter() - t0) * 1000.0
                            self.last_capture_ms = elapsed_ms
                            self.last_frame_changed = False
                            oh, ow = self._last_scaled_frame.shape[:2]
                            return self._last_scaled_frame, {
                                "changed": False,
                                "capture_ms": elapsed_ms,
                                "backend": "DXGI",
                                "width": ow,
                                "height": oh,
                            }
                        raw_bgr = buffered
                        changed = False
                    else:
                        self._last_consumed_seq = seq
                        raw_bgr = buffered
                        changed = True

            if backend == "DXGI" and raw_bgr is None:
                # Seed frame 0 cleanly via MSS if DXGI had zero dirty rects on initial startup.
                raw_bgr = self._grab_mss()
                changed = True

        elif (
            sys.platform == "win32"
            and _DXGI_MODULE is not None
            and (time.monotonic() - self._last_dxgi_attempt) >= self._dxgi_retry_interval
        ):
            # Periodically attempt to recover DXGI after UAC / desktop switch.
            if self._init_dxgi():
                return self.grab_frame_with_meta()

        if raw_bgr is None:
            raw_bgr = self._grab_mss()
            if raw_bgr is None:
                with self._lock:
                    if self._last_scaled_frame is not None and self._last_scaled_res == cur_res:
                        elapsed_ms = (time.perf_counter() - t0) * 1000.0
                        self.last_capture_ms = elapsed_ms
                        self.last_frame_changed = False
                        oh, ow = self._last_scaled_frame.shape[:2]
                        return self._last_scaled_frame, {
                            "changed": False,
                            "capture_ms": elapsed_ms,
                            "backend": self.backend_name,
                            "width": ow,
                            "height": oh,
                        }
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.last_capture_ms = elapsed_ms
                self.last_frame_changed = False
                return None, {"changed": False, "capture_ms": elapsed_ms, "backend": self.backend_name, "width": 0, "height": 0}

        digest: Optional[int] = None
        if self.mode == "work":
            digest = _fast_frame_digest(raw_bgr)
            with self._lock:
                prev_digest = self._last_frame_digest
                if changed and prev_digest is not None and digest == prev_digest and self._last_scaled_frame is not None and self._last_scaled_res == cur_res:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.last_capture_ms = elapsed_ms
                    self.last_frame_changed = False
                    oh, ow = self._last_scaled_frame.shape[:2]
                    return self._last_scaled_frame, {
                        "changed": False,
                        "capture_ms": elapsed_ms,
                        "backend": self.backend_name,
                        "width": ow,
                        "height": oh,
                    }

        scaled = self._prepare_scaled_frame(raw_bgr)
        with self._lock:
            self._last_frame = raw_bgr
            self._last_scaled_frame = scaled
            self._last_scaled_res = cur_res
            self._last_frame_digest = digest

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.last_capture_ms = elapsed_ms
        self.last_frame_changed = bool(changed)
        oh, ow = scaled.shape[:2]
        return scaled, {
            "changed": bool(changed),
            "capture_ms": elapsed_ms,
            "backend": self.backend_name,
            "width": ow,
            "height": oh,
        }

    def grab_frame(self) -> Optional[np.ndarray]:
        """Capture and return a contiguous BGR ``uint8`` numpy array, or ``None`` if unavailable."""
        frame, _meta = self.grab_frame_with_meta()
        return frame

    def set_target_fps(self, fps: int) -> None:
        """Update the target frame rate used by callers and capture state."""
        with self._lock:
            self.target_fps = max(1, min(240, int(fps)))

    def set_resolution(self, resolution: str) -> str:
        """Update the output scaling resolution preset (``native``/``720p``/``1080p``/``1440p``/``4k``)."""
        norm = normalize_resolution_name(resolution)
        with self._lock:
            self.resolution = norm
            if norm != self._last_scaled_res:
                self._last_scaled_frame = None
        return norm

    def set_mode(self, mode: str) -> str:
        """Update capture mode (``gaming`` or ``work``)."""
        norm = "work" if str(mode or "gaming").strip().lower() == "work" else "gaming"
        with self._lock:
            self.mode = norm
        return norm

    def set_stream_params(
        self,
        target_fps: Optional[int] = None,
        resolution: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> None:
        """Atomically update target FPS, resolution preset, and stream mode."""
        with self._lock:
            if target_fps is not None:
                self.set_target_fps(target_fps)
            if resolution is not None:
                self.set_resolution(resolution)
            if mode is not None:
                self.set_mode(mode)

    def close(self) -> None:
        """Release DXGI worker thread, MSS, and multimedia timer resources."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._dxgi_worker_gen += 1
            stop_evt = self._dxgi_stop_event
            self._dxgi_stop_event = None
            worker = self._dxgi_thread
            self._dxgi_thread = None
            self._dxgi_latest_frame = None
            self._last_frame = None
            self._last_scaled_frame = None
            instances = list(self._mss_instances)
            self._mss_instances.clear()
            acquired = self._timer_acquired
            self._timer_acquired = False
            self._frame_cond.notify_all()

        if stop_evt is not None:
            stop_evt.set()
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=2.0)
        elif worker is None and self._camera is not None:
            self._release_dxgi_camera()

        if acquired:
            release_high_res_timer(1)

        for sct in instances:
            try:
                sct.close()
            except Exception:
                pass
