"""Controller & IPC bridge for Deskline's zero-copy native GPU sidecar (`opendesk-media.exe`).

Responsibilities:
1. Resolve & cache `opendesk-media.exe` out of `sys._MEIPASS` into `%LOCALAPPDATA%\\Deskline\\bin`
   (matching the cloudflared rule so PyInstaller `_MEI*` temp folders always clean up).
2. Manage child process lifecycle (`--parent-pid <pid>` watchdog, stdin JSON-RPC, clean shutdown).
3. Stream zero-copy hardware-encoded H.264/HEVC/AV1 Annex-B Access Units over loopback TCP
   (`"ODAU"` 32-byte binary header, `TCP_NODELAY`) with queue depth <= 1 and rolling telemetry.
4. Provide completely silent graceful fallback if the binary or GPU hardware pipeline is unavailable.
"""

from __future__ import annotations

import asyncio
import atexit
from collections import deque
import ctypes
import dataclasses
import hashlib
import json
import logging
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("DesklineSidecar")

# Matches FramePacketHeader (#pragma pack(push, 1)) in media_engine/src/main.cpp (32 bytes LE)
ODAU_HEADER_STRUCT = struct.Struct("<4sBBHHHQIII")
assert ODAU_HEADER_STRUCT.size == 32

CODEC_ID_TO_NAME = {
    1: "h264",
    2: "hevc",
    3: "av1",
}


@dataclasses.dataclass(slots=True)
class SidecarPacket:
    codec: str
    is_keyframe: bool
    width: int
    height: int
    pts_us: int
    capture_ms: float
    encode_ms: float
    data: bytes
    seq: int
    adaptive_idle: bool = False
    received_at: float = 0.0
    gap_detected: bool = False


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _resolve_sidecar_executable(explicit_path: Optional[str] = None) -> Optional[str]:
    """Locate `opendesk-media.exe`, caching out of `_MEIPASS` when packaged via PyInstaller."""
    if explicit_path is not None:
        return explicit_path if (explicit_path and os.path.isfile(explicit_path)) else None

    exe_name = "opendesk-media.exe"
    meipass = getattr(sys, "_MEIPASS", "")
    local_app = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    perm_dir = os.path.join(local_app, "Deskline", "bin")
    cached_exe = os.path.join(perm_dir, exe_name)
    legacy_cached_exe = os.path.join(local_app, "OpenDesk", "bin", exe_name)

    if meipass:
        bundled_candidates = [
            os.path.join(meipass, "media_bin", exe_name),
            os.path.join(meipass, exe_name),
        ]
        src_exe = next((p for p in bundled_candidates if os.path.isfile(p)), None)
        if src_exe:
            try:
                os.makedirs(perm_dir, exist_ok=True)
                needs_copy = not os.path.isfile(cached_exe)
                if not needs_copy:
                    if os.path.getsize(cached_exe) != os.path.getsize(src_exe):
                        needs_copy = True
                    elif _sha256_file(cached_exe) != _sha256_file(src_exe):
                        needs_copy = True
                if needs_copy:
                    try:
                        shutil.copy2(src_exe, cached_exe)
                    except OSError as exc:
                        # Another running Deskline instance may already hold the cached binary
                        if not os.path.isfile(cached_exe):
                            logger.warning("Could not cache opendesk-media.exe: %s", exc)
                            return None
                if os.path.isfile(cached_exe):
                    return cached_exe
            except Exception as exc:
                logger.warning("Failed to prepare cached opendesk-media.exe: %s", exc)
                return cached_exe if os.path.isfile(cached_exe) else None

    # Development / source mode
    here = os.path.dirname(os.path.abspath(__file__))
    dev_candidates = [
        os.path.join(here, "media_engine", "build", exe_name),
        os.path.join(here, exe_name),
        cached_exe,
        legacy_cached_exe,
    ]
    for cand in dev_candidates:
        if os.path.isfile(cand):
            return cand
    return None


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    if n <= 0:
        return b""
    buf = bytearray(n)
    mv = memoryview(buf)
    got = 0
    while got < n:
        try:
            r = sock.recv_into(mv[got:])
        except (OSError, TimeoutError):
            return None
        if r <= 0:
            return None
        got += r
    return bytes(buf)


class MediaSidecarManager:
    """Thread-safe controller for `opendesk-media.exe` GPU zero-copy streaming."""

    def __init__(self, executable_path: Optional[str] = None) -> None:
        self._explicit_path = executable_path
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._pkt_cond = threading.Condition(self._lock)

        self._proc: Optional[subprocess.Popen] = None
        self._tcp_port: int = 0
        self._tcp_sock: Optional[socket.socket] = None
        self._stdout_thread: Optional[threading.Thread] = None
        self._tcp_thread: Optional[threading.Thread] = None
        self._stop_flag = threading.Event()

        self._rpc_seq = 0
        self._rpc_events: Dict[int, threading.Event] = {}
        self._rpc_results: Dict[int, Dict[str, Any]] = {}

        self._latest_packet: Optional[SidecarPacket] = None
        self._packet_ring: Deque[SidecarPacket] = deque(maxlen=24)
        self._async_waiters: List[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._packet_seq: int = 0
        self._last_delivered_seq: int = 0
        self._config: Dict[str, Any] = {
            "width": 1920,
            "height": 1080,
            "fps": 60,
            "bitrate_mbps": 25,
            "codec": "h264",
            "mode": "gaming",
            "source": "dxgi",
            "monitor_idx": 0,
        }
        self._streaming: bool = False
        self._probe_cache: Optional[Dict[str, Any]] = None
        self._last_error: str = ""
        self._stats: Dict[str, Any] = {
            "available": False,
            "active": False,
            "fps": 0.0,
            "target_fps": 60,
            "capture_ms": 0.0,
            "encode_ms": 0.0,
            "effective_bitrate_mbps": 0.0,
            "encoder": "",
            "adapter": "",
            "capture_backend": "",
            "output_resolution": "",
            "hardware": False,
        }

        # Telemetry rolling accumulators
        self._win_t0: float = time.perf_counter()
        self._win_frames: int = 0
        self._win_bytes: int = 0
        self._win_cap_ms: float = 0.0
        self._win_enc_ms: float = 0.0

    def executable_path(self) -> Optional[str]:
        return _resolve_sidecar_executable(self._explicit_path)

    def is_available(self) -> bool:
        return self.executable_path() is not None

    def is_running(self) -> bool:
        with self._lock:
            return (
                self._proc is not None
                and self._proc.poll() is None
                and self._streaming
            )

    def probe(self, timeout: float = 5.0) -> Dict[str, Any]:
        exe = self.executable_path()
        if not exe:
            return {"available": False, "reason": "binary_missing", "adapters": [], "encoders": []}

        # If already running, issue live RPC probe; otherwise run `--probe` quickly
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
        if running:
            resp = self._send_rpc({"cmd": "probe"}, timeout=timeout)
            if resp and resp.get("ok") and isinstance(resp.get("data"), dict):
                data = dict(resp["data"])
                data["executable"] = exe
                self._probe_cache = data
                return data

        try:
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            out = subprocess.check_output(
                [exe, "--probe"],
                timeout=timeout,
                creationflags=flags,
                stderr=subprocess.DEVNULL,
            )
            data = json.loads(out.decode("utf-8", errors="replace").strip())
            if isinstance(data, dict):
                data["executable"] = exe
                self._probe_cache = data
                return data
        except Exception as exc:
            self._last_error = str(exc)
        return {"available": False, "reason": self._last_error or "probe_failed", "adapters": [], "encoders": []}

    def prewarm(self, timeout: float = 5.0) -> bool:
        """Spawn opendesk-media.exe in idle RPC-ready state so first start() is immediate."""
        with self._lifecycle_lock:
            exe = self.executable_path()
            if not exe:
                with self._lock:
                    self._stats["available"] = False
                return False
            with self._lock:
                already_alive = self._proc is not None and self._proc.poll() is None
                if already_alive:
                    self._stats["available"] = True
                    return True
            return self._spawn_process(exe, timeout=max(1.0, float(timeout)))

    def start(self, config: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> bool:
        with self._lifecycle_lock:
            exe = self.executable_path()
            if not exe:
                with self._lock:
                    self._stats["available"] = False
                    self._stats["active"] = False
                return False

            rpc_timeout = max(5.0, float(timeout))
            merged = dict(self._config)
            if config:
                merged.update({k: v for k, v in config.items() if v is not None})

            with self._lock:
                self._config = merged
                self._stats["target_fps"] = int(merged.get("fps") or 60)
                already_alive = self._proc is not None and self._proc.poll() is None

            if not already_alive:
                if not self._spawn_process(exe, timeout=rpc_timeout):
                    return False

            resp = self._send_rpc({"cmd": "start", **merged}, timeout=rpc_timeout)
            if not resp or not resp.get("ok"):
                self._last_error = str((resp or {}).get("error") or "start failed")
                self.stop()
                return False

            self._apply_remote_stats(resp)

            port = int(resp.get("port") or self._tcp_port or 0)
            if not self._ensure_tcp_connected(port):
                self.stop()
                return False

            # Wait briefly for either first encoded packet or initial stats/error so GPU fallback triggers cleanly
            deadline = time.perf_counter() + min(float(timeout), 5.0)
            while time.perf_counter() < deadline:
                with self._lock:
                    if self._packet_seq > 0:
                        self._streaming = True
                        self._stats["available"] = True
                        self._stats["active"] = True
                        break
                    if self._last_error and self._proc is None:
                        return False
                    if self._proc is not None and self._proc.poll() is not None:
                        self._streaming = False
                        self._stats["active"] = False
                        return False
                time.sleep(0.015)

            if self._packet_seq == 0:
                self._last_error = "Sidecar produced 0 packets"
                logger.warning("Sidecar started but emitted 0 packets; failing over cleanly.")
                self.stop()
                return False

            with self._lock:
                self._streaming = True
                self._stats["available"] = True
                self._stats["active"] = True
            return True

    def configure(self, config: Dict[str, Any], timeout: float = 2.0) -> bool:
        with self._lock:
            self._config.update({k: v for k, v in config.items() if v is not None})
            cfg_copy = dict(self._config)
            running = self._proc is not None and self._proc.poll() is None
        if not running:
            return False
        resp = self._send_rpc({"cmd": "configure", **cfg_copy}, timeout=timeout)
        ok = bool(resp and resp.get("ok"))
        if ok:
            with self._lock:
                self._stats["target_fps"] = int(cfg_copy.get("fps") or self._stats.get("target_fps", 60))
        return ok

    def update_bitrate(self, bitrate_mbps: int, timeout: float = 1.0) -> bool:
        """Adjust target bitrate without restarting the GPU capture/encode pipeline."""
        clamped = max(2, min(120, int(bitrate_mbps)))
        with self._lock:
            self._config["bitrate_mbps"] = clamped
            running = self._proc is not None and self._proc.poll() is None and self._streaming
        if not running:
            return False
        resp = self._send_rpc({"cmd": "update_bitrate", "bitrate_mbps": clamped}, timeout=timeout)
        return bool(resp and resp.get("ok"))

    def force_keyframe(self, timeout: float = 1.0) -> bool:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
        if not running:
            return False
        resp = self._send_rpc({"cmd": "force_keyframe"}, timeout=timeout)
        return bool(resp and resp.get("ok"))

    def get_stats(self, refresh: bool = False) -> Dict[str, Any]:
        if refresh:
            resp = self._send_rpc({"cmd": "get_stats"}, timeout=1.0)
            if resp and resp.get("ok"):
                self._apply_remote_stats(resp)
        with self._lock:
            return dict(self._stats)

    def register_async_waiter(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        """Register an asyncio Event woken via loop.call_soon_threadsafe on new sidecar packets."""
        with self._pkt_cond:
            for existing_loop, existing_ev in self._async_waiters:
                if existing_ev is event and existing_loop is loop:
                    return
            self._async_waiters.append((loop, event))

    def unregister_async_waiter(self, event: asyncio.Event) -> None:
        with self._pkt_cond:
            self._async_waiters = [(lp, ev) for (lp, ev) in self._async_waiters if ev is not event]

    def _pop_sequential_locked(self, last_seq: int) -> Tuple[Optional[SidecarPacket], bool]:
        for pkt in self._packet_ring:
            if pkt.seq > last_seq:
                gap = (last_seq > 0) and (pkt.seq > (last_seq + 1))
                if pkt.seq > self._last_delivered_seq:
                    self._last_delivered_seq = pkt.seq
                return pkt, gap
        return None, False

    def pop_next_packet_nowait(self, last_seq: int = 0) -> Tuple[Optional[SidecarPacket], bool]:
        """Non-blocking sequential fetch from the bounded packet ring with gap detection."""
        with self._pkt_cond:
            return self._pop_sequential_locked(last_seq)

    def wait_next_packet(
        self,
        last_seq: int = 0,
        timeout: float = 0.25,
    ) -> Optional[SidecarPacket]:
        deadline = time.perf_counter() + max(0.005, float(timeout))
        with self._pkt_cond:
            while True:
                pkt, gap = self._pop_sequential_locked(last_seq)
                if pkt is not None:
                    pkt.gap_detected = gap
                    return pkt
                if self._stop_flag.is_set() or not self._streaming:
                    return None
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    return None
                self._pkt_cond.wait(timeout=rem)

    def latest_seq(self) -> int:
        with self._lock:
            return self._packet_seq

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_flag.set()
            proc: Optional[subprocess.Popen] = None
            sock: Optional[socket.socket] = None
            with self._lock:
                self._streaming = False
                self._stats["active"] = False
                proc = self._proc
                sock = self._tcp_sock
                self._pkt_cond.notify_all()

            if proc is not None and proc.poll() is None:
                try:
                    self._send_rpc({"cmd": "shutdown"}, timeout=0.6)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.8)
                except Exception:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.8)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except Exception:
                            pass

            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

            for t in (self._tcp_thread, self._stdout_thread):
                if t is not None and t.is_alive() and t is not threading.current_thread():
                    t.join(timeout=0.8)

            with self._lock:
                self._proc = None
                self._tcp_sock = None
                self._tcp_thread = None
                self._stdout_thread = None
                self._tcp_port = 0
                self._latest_packet = None
                self._packet_ring.clear()
                self._async_waiters.clear()
                self._packet_seq = 0
                self._last_delivered_seq = 0
                self._streaming = False
                self._stats["active"] = False
                self._rpc_events.clear()
                self._rpc_results.clear()

    # ------------------------------------------------------------------
    # INTERNAL HELPERS
    # ------------------------------------------------------------------
    def _spawn_process(self, exe: str, timeout: float = 5.0) -> bool:
        self.stop()
        self._stop_flag.clear()
        self._last_error = ""
        self._packet_seq = 0
        self._last_delivered_seq = 0
        self._latest_packet = None
        with self._pkt_cond:
            self._packet_ring.clear()

        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(
                [exe, "--parent-pid", str(os.getpid())],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                creationflags=flags,
            )
        except Exception as exc:
            self._last_error = f"spawn failed: {exc}"
            logger.warning("Failed to launch opendesk-media.exe: %s", exc)
            return False

        ready_ev = threading.Event()
        ready_data: Dict[str, Any] = {}

        def _stdout_loop() -> None:
            assert proc.stdout is not None
            try:
                while not self._stop_flag.is_set():
                    raw_line = proc.stdout.readline()
                    if not raw_line:
                        break
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        msg = json.loads(text)
                    except Exception:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    msg_type = msg.get("type")
                    if msg_type == "ready":
                        ready_data.update(msg)
                        ready_ev.set()
                        continue
                    if msg_type == "error":
                        self._last_error = str(msg.get("error") or "sidecar error")
                        logger.warning("Sidecar reported error: %s", self._last_error)
                        with self._lock:
                            self._streaming = False
                            self._stats["active"] = False
                            self._pkt_cond.notify_all()
                        continue
                    req_id = msg.get("id")
                    if req_id is not None:
                        with self._lock:
                            self._rpc_results[int(req_id)] = msg
                            ev = self._rpc_events.pop(int(req_id), None)
                        if ev is not None:
                            ev.set()
            finally:
                ready_ev.set()
                with self._lock:
                    self._streaming = False
                    self._stats["active"] = False
                    for ev in self._rpc_events.values():
                        ev.set()
                    self._pkt_cond.notify_all()

        with self._lock:
            self._proc = proc
            self._stdout_thread = threading.Thread(target=_stdout_loop, name="SidecarRpcReader", daemon=True)
            self._stdout_thread.start()

        if not ready_ev.wait(timeout=timeout) or "port" not in ready_data:
            self._last_error = "Sidecar ready handshake timeout"
            self.stop()
            return False

        with self._lock:
            self._tcp_port = int(ready_data["port"])
            self._stats["available"] = True
        return True

    def _ensure_tcp_connected(self, port: int) -> bool:
        with self._lock:
            if self._tcp_sock is not None and self._tcp_thread is not None and self._tcp_thread.is_alive():
                return True

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
        try:
            sock.connect(("127.0.0.1", port))
            sock.settimeout(None)
        except OSError as exc:
            self._last_error = f"TCP connect failed: {exc}"
            sock.close()
            return False

        def _tcp_loop() -> None:
            try:
                while not self._stop_flag.is_set():
                    hdr_bytes = _recv_exact(sock, ODAU_HEADER_STRUCT.size)
                    if hdr_bytes is None:
                        break
                    magic, codec_id, flags, width, height, _res, pts_us, cap_us, enc_us, pay_len = (
                        ODAU_HEADER_STRUCT.unpack(hdr_bytes)
                    )
                    if magic != b"ODAU" or pay_len > 32 * 1024 * 1024:
                        break
                    payload = _recv_exact(sock, pay_len) if pay_len > 0 else b""
                    if payload is None:
                        break
                    is_key = bool(flags & 1)
                    is_idle = bool(flags & 2)
                    cap_ms = cap_us / 1000.0
                    enc_ms = enc_us / 1000.0
                    now = time.perf_counter()

                    waiters_to_notify: List[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
                    with self._pkt_cond:
                        # Bounded 24-packet ring (~166ms at 144 FPS): eliminates silent P-frame overwrites
                        # while flushing stale unread P-frames when a fresh IDR keyframe arrives.
                        self._packet_seq += 1
                        pkt = SidecarPacket(
                            codec=CODEC_ID_TO_NAME.get(codec_id, "h264"),
                            is_keyframe=is_key,
                            width=width,
                            height=height,
                            pts_us=pts_us,
                            capture_ms=cap_ms,
                            encode_ms=enc_ms,
                            data=payload,
                            seq=self._packet_seq,
                            adaptive_idle=is_idle,
                            received_at=now,
                        )
                        if is_key and self._packet_ring:
                            # Retain unread frames only if recent keyframes; purge queued stale deltas before new IDR
                            kept = [p for p in self._packet_ring if p.seq > self._last_delivered_seq and p.is_keyframe]
                            self._packet_ring.clear()
                            self._packet_ring.extend(kept[-2:])
                        self._packet_ring.append(pkt)
                        self._latest_packet = pkt

                        self._win_frames += 1
                        self._win_bytes += len(payload)
                        self._win_cap_ms += cap_ms
                        self._win_enc_ms += enc_ms
                        dt = now - self._win_t0
                        if dt >= 0.45:
                            n = max(1, self._win_frames)
                            self._stats["fps"] = round(self._win_frames / dt, 1)
                            self._stats["capture_ms"] = round(self._win_cap_ms / n, 2)
                            self._stats["encode_ms"] = round(self._win_enc_ms / n, 2)
                            self._stats["effective_bitrate_mbps"] = round(
                                (self._win_bytes * 8.0) / dt / 1_000_000.0, 2
                            )
                            self._stats["output_resolution"] = f"{width}x{height}"
                            self._win_t0 = now
                            self._win_frames = 0
                            self._win_bytes = 0
                            self._win_cap_ms = 0.0
                            self._win_enc_ms = 0.0
                        self._pkt_cond.notify_all()
                        waiters_to_notify = list(self._async_waiters)

                    for w_loop, w_ev in waiters_to_notify:
                        try:
                            w_loop.call_soon_threadsafe(w_ev.set)
                        except Exception:
                            pass
            finally:
                try:
                    sock.close()
                except Exception:
                    pass

        with self._lock:
            self._tcp_sock = sock
            self._tcp_thread = threading.Thread(target=_tcp_loop, name="SidecarTcpReader", daemon=True)
            self._tcp_thread.start()
        return True

    def _send_rpc(self, payload: Dict[str, Any], timeout: float = 2.0) -> Optional[Dict[str, Any]]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return None
            self._rpc_seq += 1
            req_id = self._rpc_seq
            ev = threading.Event()
            self._rpc_events[req_id] = ev

        msg = dict(payload)
        msg["id"] = req_id
        line = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except Exception:
            with self._lock:
                self._rpc_events.pop(req_id, None)
            return None

        ev.wait(timeout=timeout)
        with self._lock:
            self._rpc_events.pop(req_id, None)
            return self._rpc_results.pop(req_id, None)

    def _apply_remote_stats(self, st: Dict[str, Any]) -> None:
        with self._lock:
            if st.get("encoder"):
                self._stats["encoder"] = str(st["encoder"])
            if st.get("adapter"):
                self._stats["adapter"] = str(st["adapter"])
            if st.get("backend"):
                self._stats["capture_backend"] = str(st["backend"])
            if st.get("resolution"):
                self._stats["output_resolution"] = str(st["resolution"])
            if "hardware" in st:
                self._stats["hardware"] = bool(st["hardware"])
            if st.get("target_fps") is not None:
                try:
                    self._stats["target_fps"] = int(st["target_fps"])
                except (TypeError, ValueError):
                    pass


_GLOBAL_SIDECAR: Optional[MediaSidecarManager] = None
_GLOBAL_LOCK = threading.Lock()


def get_global_sidecar() -> MediaSidecarManager:
    global _GLOBAL_SIDECAR
    with _GLOBAL_LOCK:
        if _GLOBAL_SIDECAR is None:
            _GLOBAL_SIDECAR = MediaSidecarManager()
        return _GLOBAL_SIDECAR


def shutdown_global_sidecar() -> None:
    global _GLOBAL_SIDECAR
    with _GLOBAL_LOCK:
        mgr = _GLOBAL_SIDECAR
    if mgr is not None:
        mgr.stop()


atexit.register(shutdown_global_sidecar)
