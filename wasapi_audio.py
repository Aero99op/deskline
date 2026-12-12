"""Pure ctypes Windows WASAPI Loopback system audio capture with refcounted async pub/sub.

Captures live host render audio in exact 20 ms chunks (48,000 Hz, 2-channel PCM16, 960 frames = 3,840 bytes)
with zero extra pip dependencies or DLLs, automatic default-device hot-swap recovery, silence detection,
and thread-safe host mute control.
"""

from __future__ import annotations

import asyncio
import atexit
from collections import deque
import ctypes
from ctypes import POINTER, byref, c_int32, c_ubyte, c_uint16, c_uint32, c_uint64, c_void_p, c_wchar_p, wintypes
import dataclasses
import logging
import sys
import threading
import time
from typing import Any, Deque, Dict, Optional

import numpy as np

logger = logging.getLogger("Deskline.Audio")

SAMPLE_RATE = 48000
CHANNELS = 2
BITS_PER_SAMPLE = 16
BYTES_PER_FRAME = CHANNELS * (BITS_PER_SAMPLE // 8)  # 4 bytes
CHUNK_MS = 20
FRAMES_PER_CHUNK = (SAMPLE_RATE * CHUNK_MS) // 1000  # 960 stereo frames
CHUNK_BYTES = FRAMES_PER_CHUNK * BYTES_PER_FRAME    # 3,840 bytes
SILENCE_20MS = b"\x00" * CHUNK_BYTES
SILENCE_ABS_THRESHOLD = 12

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
AUDCLNT_E_DEVICE_INVALIDATED = 0x88890004

ERENDER = 0
ECONSOLE = 0
STGM_READ = 0
CLSCTX_ALL = 23
COINIT_MULTITHREADED = 0x0
RPC_E_CHANGED_MODE = -2147417850  # 0x80010106


def _is_rpc_changed_mode(hr: int) -> bool:
    return hr == RPC_E_CHANGED_MODE or (hr & 0xFFFFFFFF) == 0x80010106


@dataclasses.dataclass(slots=True)
class AudioChunk:
    pcm48k: bytes
    seq: int
    is_silent: bool
    timestamp: float
    sample_rate: int = SAMPLE_RATE
    channels: int = CHANNELS


def downsample_48k_to_24k_stereo(pcm48k: bytes) -> bytes:
    """Fast vectorized 2:1 box-filter decimation from 48 kHz stereo PCM16 (3,840 B) to 24 kHz stereo (1,920 B)."""
    if len(pcm48k) != CHUNK_BYTES:
        if len(pcm48k) < 8:
            return b"\x00" * (CHUNK_BYTES // 2)
        arr = np.frombuffer(pcm48k[: len(pcm48k) - (len(pcm48k) % 8)], dtype=np.int16)
    else:
        arr = np.frombuffer(pcm48k, dtype=np.int16)
    stereo = arr.reshape(-1, 2)
    even_n = stereo.shape[0] - (stereo.shape[0] % 2)
    if even_n <= 0:
        return b"\x00" * (CHUNK_BYTES // 2)
    pairs = stereo[:even_n].reshape(-1, 2, 2).astype(np.int32)
    decimated = ((pairs[:, 0, :] + pairs[:, 1, :]) >> 1).astype(np.int16)
    return decimated.tobytes()


if sys.platform == "win32":
    _OLE32 = ctypes.WinDLL("ole32")
    _OLE32.CoInitializeEx.argtypes = [c_void_p, c_uint32]
    _OLE32.CoInitializeEx.restype = c_int32
    _OLE32.CoUninitialize.argtypes = []
    _OLE32.CoUninitialize.restype = None
    _OLE32.CoCreateInstance.argtypes = [c_void_p, c_void_p, c_uint32, c_void_p, POINTER(c_void_p)]
    _OLE32.CoCreateInstance.restype = c_int32
    _OLE32.CLSIDFromString.argtypes = [c_wchar_p, c_void_p]
    _OLE32.CLSIDFromString.restype = c_int32
    _OLE32.CoTaskMemFree.argtypes = [c_void_p]
    _OLE32.CoTaskMemFree.restype = None
    _OLE32.PropVariantClear.argtypes = [c_void_p]
    _OLE32.PropVariantClear.restype = c_int32

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> "_GUID":
            g = cls()
            _OLE32.CLSIDFromString(text, byref(g))
            return g

    class _PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]

    class _PROPVARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", c_uint16),
            ("wReserved1", c_uint16),
            ("wReserved2", c_uint16),
            ("wReserved3", c_uint16),
            ("pVal", c_void_p),
            ("extra", c_uint64),
        ]

    class _WAVEFORMATEX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", c_uint16),
            ("nChannels", c_uint16),
            ("nSamplesPerSec", c_uint32),
            ("nAvgBytesPerSec", c_uint32),
            ("nBlockAlign", c_uint16),
            ("wBitsPerSample", c_uint16),
            ("cbSize", c_uint16),
        ]

    _CLSID_MMDEVICE_ENUMERATOR = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    _IID_IMMDEVICE_ENUMERATOR = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _IID_IAUDIO_CLIENT = _GUID.from_str("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _IID_IAUDIO_CAPTURE_CLIENT = _GUID.from_str("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _PKEY_DEVICE_FRIENDLY_NAME = _PROPERTYKEY(_GUID.from_str("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14)

    def _vcall(obj: c_void_p, idx: int, restype: Any, argtypes: list, *args: Any) -> Any:
        vtbl = ctypes.cast(ctypes.cast(obj, POINTER(c_void_p))[0], POINTER(c_void_p))
        fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[idx])
        return fn(obj, *args)

    def _safe_release(ptr: Optional[c_void_p]) -> None:
        if ptr is not None and ptr.value:
            try:
                _vcall(ptr, 2, c_uint32, [])
            except Exception:
                pass
            ptr.value = None
else:
    _OLE32 = None


class AudioSubscriber:
    """Bounded thread-safe & async-friendly subscription queue for 20 ms AudioChunks."""

    def __init__(self, capturer: "WasapiLoopbackCapturer", loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self._capturer = capturer
        self._loop = loop
        self._lock = threading.Lock()
        self._queue: Deque[AudioChunk] = deque(maxlen=6)
        self._sync_event = threading.Event()
        self._async_event: Optional[asyncio.Event] = None
        if loop is not None:
            self._async_event = asyncio.Event()
        self._closed = False

    def push(self, chunk: AudioChunk) -> None:
        with self._lock:
            if self._closed:
                return
            self._queue.append(chunk)
            sync_ev = self._sync_event
            loop = self._loop
            async_ev = self._async_event
        sync_ev.set()
        if loop is not None and async_ev is not None:
            try:
                loop.call_soon_threadsafe(async_ev.set)
            except Exception:
                pass

    def get_nowait(self) -> Optional[AudioChunk]:
        with self._lock:
            if not self._queue:
                self._sync_event.clear()
                if self._async_event is not None:
                    self._async_event.clear()
                return None
            item = self._queue.popleft()
            if not self._queue:
                self._sync_event.clear()
                if self._async_event is not None:
                    self._async_event.clear()
            return item

    def wait_chunk(self, timeout: float = 0.1) -> Optional[AudioChunk]:
        chunk = self.get_nowait()
        if chunk is not None:
            return chunk
        self._sync_event.wait(timeout=max(0.005, float(timeout)))
        return self.get_nowait()

    async def wait_chunk_async(self, timeout: float = 0.1) -> Optional[AudioChunk]:
        chunk = self.get_nowait()
        if chunk is not None:
            return chunk
        if self._async_event is None:
            self._async_event = asyncio.Event()
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        deadline = time.perf_counter() + max(0.005, float(timeout))
        while True:
            rem = deadline - time.perf_counter()
            if rem <= 0.0:
                return self.get_nowait()
            try:
                await asyncio.wait_for(self._async_event.wait(), timeout=rem)
            except asyncio.TimeoutError:
                return self.get_nowait()
            chunk = self.get_nowait()
            if chunk is not None:
                return chunk
            # Spurious wakeup from a queued call_soon_threadsafe(set) whose chunk was already drained
            with self._lock:
                if not self._queue and self._async_event is not None:
                    self._async_event.clear()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.clear()
            sync_ev = self._sync_event
            loop = self._loop
            async_ev = self._async_event
        sync_ev.set()
        if loop is not None and async_ev is not None:
            try:
                loop.call_soon_threadsafe(async_ev.set)
            except Exception:
                pass
        self._capturer.unsubscribe(self)


class WasapiLoopbackCapturer:
    """Shared lazy Windows WASAPI loopback audio capturer distributing 20 ms 48 kHz stereo PCM16 frames."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[AudioSubscriber] = set()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._host_muted: bool = False
        self._available: bool = False
        self._capturing: bool = False
        self._device_name: str = ""
        self._device_id: str = ""
        self._seq: int = 0
        self._last_error: str = ""

        # Probe once synchronously (without holding a capture stream) so status displays real hardware immediately.
        self._probe_default_device()

    def _probe_default_device(self, allow_mta_fallback: bool = True) -> None:
        if sys.platform != "win32" or _OLE32 is None:
            self._available = False
            self._device_name = "Unavailable (non-Windows)"
            return

        hr_co = _OLE32.CoInitializeEx(None, COINIT_MULTITHREADED)
        did_co = hr_co in (0, 1)
        changed_mode = _is_rpc_changed_mode(hr_co)
        if not did_co and not changed_mode:
            if allow_mta_fallback:
                t = threading.Thread(
                    target=self._probe_default_device,
                    args=(False,),
                    name="WasapiProbeMTA",
                    daemon=True,
                )
                t.start()
                t.join(timeout=2.0)
                return
            with self._lock:
                self._available = False
                self._last_error = f"CoInitializeEx failed: 0x{hr_co & 0xFFFFFFFF:08X}"
            return

        enum_ptr = c_void_p()
        dev_ptr = c_void_p()
        need_mta_fallback = False
        try:
            hr = _OLE32.CoCreateInstance(
                byref(_CLSID_MMDEVICE_ENUMERATOR),
                None,
                CLSCTX_ALL,
                byref(_IID_IMMDEVICE_ENUMERATOR),
                byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                if changed_mode and allow_mta_fallback:
                    need_mta_fallback = True
                else:
                    with self._lock:
                        self._available = False
                        self._last_error = f"CoCreateInstance failed: 0x{hr & 0xFFFFFFFF:08X}"
                return
            hr = _vcall(enum_ptr, 4, c_int32, [c_uint32, c_uint32, POINTER(c_void_p)], ERENDER, ECONSOLE, byref(dev_ptr))
            if hr != 0 or not dev_ptr.value:
                with self._lock:
                    self._available = False
                    self._device_name = "No default audio output"
                return
            dev_id, dev_name = self._read_device_identity(dev_ptr)
            with self._lock:
                self._available = True
                self._device_id = dev_id
                self._device_name = dev_name or "Windows Default Output"
                self._last_error = ""
        except Exception as exc:
            if changed_mode and allow_mta_fallback:
                need_mta_fallback = True
            else:
                self._last_error = str(exc)
                self._available = False
        finally:
            _safe_release(dev_ptr)
            _safe_release(enum_ptr)
            if did_co:
                try:
                    _OLE32.CoUninitialize()
                except Exception:
                    pass

        if need_mta_fallback:
            t = threading.Thread(
                target=self._probe_default_device,
                args=(False,),
                name="WasapiProbeMTA",
                daemon=True,
            )
            t.start()
            t.join(timeout=2.0)

    @staticmethod
    def _read_device_identity(dev_ptr: c_void_p) -> tuple[str, str]:
        dev_id = ""
        friendly = ""
        str_ptr = c_void_p()
        try:
            hr = _vcall(dev_ptr, 5, c_int32, [POINTER(c_void_p)], byref(str_ptr))
            if hr == 0 and str_ptr.value:
                dev_id = ctypes.wstring_at(str_ptr.value)
        except Exception:
            pass
        finally:
            if str_ptr.value:
                _OLE32.CoTaskMemFree(str_ptr)

        prop_ptr = c_void_p()
        try:
            hr = _vcall(dev_ptr, 4, c_int32, [c_uint32, POINTER(c_void_p)], STGM_READ, byref(prop_ptr))
            if hr == 0 and prop_ptr.value:
                pv = _PROPVARIANT()
                hr2 = _vcall(prop_ptr, 5, c_int32, [POINTER(_PROPERTYKEY), POINTER(_PROPVARIANT)], byref(_PKEY_DEVICE_FRIENDLY_NAME), byref(pv))
                if hr2 == 0 and pv.vt == 31 and pv.pVal:
                    friendly = ctypes.wstring_at(pv.pVal)
                _OLE32.PropVariantClear(byref(pv))
        except Exception:
            pass
        finally:
            _safe_release(prop_ptr)

        return dev_id, friendly

    def subscribe(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> AudioSubscriber:
        sub = AudioSubscriber(self, loop=loop)
        start_worker = False
        with self._lock:
            self._subscribers.add(sub)
            if self._thread is None or not self._thread.is_alive():
                self._stop_event.clear()
                self._thread = threading.Thread(target=self._capture_loop, name="WasapiLoopbackAudio", daemon=True)
                start_worker = True
        if start_worker:
            self._thread.start()
        return sub

    def unsubscribe(self, sub: AudioSubscriber) -> None:
        thread_to_join: Optional[threading.Thread] = None
        with self._lock:
            self._subscribers.discard(sub)
            if not self._subscribers and self._thread is not None:
                self._stop_event.set()
                thread_to_join = self._thread
                self._thread = None
                self._capturing = False
        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=1.5)

    def set_host_muted(self, muted: bool) -> bool:
        val = bool(muted)
        with self._lock:
            self._host_muted = val
            return self._host_muted

    def is_host_muted(self) -> bool:
        with self._lock:
            return self._host_muted

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "available": self._available,
                "capturing": self._capturing,
                "host_muted": self._host_muted,
                "device_name": self._device_name,
                "sample_rate": SAMPLE_RATE,
                "channels": CHANNELS,
                "subscribers": len(self._subscribers),
            }

    def stop(self) -> None:
        thread_to_join: Optional[threading.Thread] = None
        with self._lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
            self._stop_event.set()
            thread_to_join = self._thread
            self._thread = None
            self._capturing = False
        for s in subs:
            try:
                with s._lock:
                    s._closed = True
                    s._queue.clear()
            except Exception:
                pass
        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=1.5)

    def _emit_chunk(self, pcm_bytes: bytes) -> None:
        muted = self.is_host_muted()
        if muted:
            out_bytes = SILENCE_20MS
            is_silent = True
        else:
            out_bytes = pcm_bytes if len(pcm_bytes) == CHUNK_BYTES else SILENCE_20MS
            if out_bytes is SILENCE_20MS:
                is_silent = True
            else:
                samples = np.frombuffer(out_bytes, dtype=np.int16)
                is_silent = bool(int(np.max(np.abs(samples))) < SILENCE_ABS_THRESHOLD)

        with self._lock:
            self._seq += 1
            chunk = AudioChunk(
                pcm48k=out_bytes,
                seq=self._seq,
                is_silent=is_silent,
                timestamp=time.perf_counter(),
            )
            subs = list(self._subscribers)

        for s in subs:
            s.push(chunk)

    def _capture_loop(self) -> None:
        if sys.platform != "win32" or _OLE32 is None:
            self._run_fallback_silence_loop()
            return

        hr_co = _OLE32.CoInitializeEx(None, COINIT_MULTITHREADED)
        did_co = hr_co in (0, 1)
        if not did_co and not _is_rpc_changed_mode(hr_co):
            logger.warning("WASAPI CoInitializeEx failed (0x%08X); emitting silence.", hr_co & 0xFFFFFFFF)
            self._run_fallback_silence_loop()
            return

        enum_ptr = c_void_p()
        dev_ptr = c_void_p()
        ac_ptr = c_void_p()
        cap_ptr = c_void_p()
        active_dev_id = ""

        def _close_com_capture() -> None:
            if ac_ptr.value:
                try:
                    _vcall(ac_ptr, 11, c_int32, [])  # IAudioClient::Stop
                except Exception:
                    pass
            _safe_release(cap_ptr)
            _safe_release(ac_ptr)
            _safe_release(dev_ptr)

        def _open_com_capture() -> bool:
            nonlocal active_dev_id
            _close_com_capture()
            if not enum_ptr.value:
                hr = _OLE32.CoCreateInstance(
                    byref(_CLSID_MMDEVICE_ENUMERATOR),
                    None,
                    CLSCTX_ALL,
                    byref(_IID_IMMDEVICE_ENUMERATOR),
                    byref(enum_ptr),
                )
                if hr != 0 or not enum_ptr.value:
                    return False

            hr = _vcall(enum_ptr, 4, c_int32, [c_uint32, c_uint32, POINTER(c_void_p)], ERENDER, ECONSOLE, byref(dev_ptr))
            if hr != 0 or not dev_ptr.value:
                return False

            dev_id, dev_name = self._read_device_identity(dev_ptr)
            hr = _vcall(
                dev_ptr,
                3,
                c_int32,
                [POINTER(_GUID), c_uint32, c_void_p, POINTER(c_void_p)],
                byref(_IID_IAUDIO_CLIENT),
                CLSCTX_ALL,
                None,
                byref(ac_ptr),
            )
            if hr != 0 or not ac_ptr.value:
                _close_com_capture()
                return False

            wfx = _WAVEFORMATEX(1, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * BYTES_PER_FRAME, BYTES_PER_FRAME, BITS_PER_SAMPLE, 0)
            flags = AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
            hr = _vcall(
                ac_ptr,
                3,
                c_int32,
                [c_uint32, c_uint32, c_uint64, c_uint64, POINTER(_WAVEFORMATEX), c_void_p],
                AUDCLNT_SHAREMODE_SHARED,
                flags,
                400_000,  # 40 ms shared buffer
                0,
                byref(wfx),
                None,
            )
            if hr != 0:
                _close_com_capture()
                return False

            hr = _vcall(
                ac_ptr,
                14,
                c_int32,
                [POINTER(_GUID), POINTER(c_void_p)],
                byref(_IID_IAUDIO_CAPTURE_CLIENT),
                byref(cap_ptr),
            )
            if hr != 0 or not cap_ptr.value:
                _close_com_capture()
                return False

            hr = _vcall(ac_ptr, 10, c_int32, [])  # IAudioClient::Start
            if hr != 0:
                _close_com_capture()
                return False

            active_dev_id = dev_id
            with self._lock:
                self._available = True
                self._capturing = True
                self._device_id = dev_id
                self._device_name = dev_name or "Windows Default Output"
            return True

        pcm_buf = bytearray()
        pkt_frames = c_uint32(0)
        data_ptr = c_void_p()
        frames_read = c_uint32(0)
        buf_flags = wintypes.DWORD(0)

        try:
            opened = _open_com_capture()
            if not opened:
                with self._lock:
                    self._available = False
                    self._capturing = False
            else:
                logger.info("WASAPI loopback audio started on '%s' (48kHz stereo).", self._device_name)

            next_tick = time.perf_counter()
            last_device_check = time.monotonic()
            last_retry = 0.0

            while not self._stop_event.is_set():
                now_mono = time.monotonic()
                if not cap_ptr.value:
                    if (now_mono - last_retry) >= 1.5:
                        last_retry = now_mono
                        opened = _open_com_capture()
                elif (now_mono - last_device_check) >= 2.0 and enum_ptr.value:
                    last_device_check = now_mono
                    probe_dev = c_void_p()
                    try:
                        hr_d = _vcall(
                            enum_ptr,
                            4,
                            c_int32,
                            [c_uint32, c_uint32, POINTER(c_void_p)],
                            ERENDER,
                            ECONSOLE,
                            byref(probe_dev),
                        )
                        if hr_d == 0 and probe_dev.value:
                            new_id, _ = self._read_device_identity(probe_dev)
                            if new_id and active_dev_id and new_id != active_dev_id:
                                logger.info("Default audio output changed; rebinding WASAPI loopback...")
                                pcm_buf.clear()
                                _open_com_capture()
                    finally:
                        _safe_release(probe_dev)

                device_failed = False
                if cap_ptr.value:
                    while not self._stop_event.is_set():
                        pkt_frames.value = 0
                        hr_n = _vcall(cap_ptr, 5, c_int32, [POINTER(c_uint32)], byref(pkt_frames))
                        if hr_n != 0:
                            if (hr_n & 0xFFFFFFFF) == AUDCLNT_E_DEVICE_INVALIDATED:
                                device_failed = True
                            break
                        if pkt_frames.value == 0:
                            break
                        data_ptr.value = None
                        frames_read.value = 0
                        buf_flags.value = 0
                        hr_g = _vcall(
                            cap_ptr,
                            3,
                            c_int32,
                            [POINTER(c_void_p), POINTER(c_uint32), POINTER(wintypes.DWORD), c_void_p, c_void_p],
                            byref(data_ptr),
                            byref(frames_read),
                            byref(buf_flags),
                            None,
                            None,
                        )
                        if hr_g != 0:
                            if (hr_g & 0xFFFFFFFF) == AUDCLNT_E_DEVICE_INVALIDATED:
                                device_failed = True
                            break
                        n_fr = int(frames_read.value)
                        if n_fr > 0:
                            n_bytes = n_fr * BYTES_PER_FRAME
                            if (buf_flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                                pcm_buf.extend(b"\x00" * n_bytes)
                            else:
                                pcm_buf.extend(ctypes.string_at(data_ptr.value, n_bytes))
                        _vcall(cap_ptr, 4, c_int32, [c_uint32], frames_read.value)

                if device_failed:
                    logger.warning("WASAPI device invalidated; reconnecting default output.")
                    pcm_buf.clear()
                    if not _open_com_capture():
                        with self._lock:
                            self._capturing = False

                emitted_any = False
                while len(pcm_buf) >= CHUNK_BYTES:
                    chunk_bytes = bytes(pcm_buf[:CHUNK_BYTES])
                    del pcm_buf[:CHUNK_BYTES]
                    self._emit_chunk(chunk_bytes)
                    emitted_any = True

                # When desktop audio engine goes idle (no app playing sound), emit steady 20ms silence
                # so WebRTC Opus keeps a clean monotonic clock without gaps.
                if not emitted_any:
                    self._emit_chunk(SILENCE_20MS)

                next_tick += 0.020
                now_p = time.perf_counter()
                if next_tick < (now_p - 0.060):
                    next_tick = now_p
                rem = next_tick - now_p
                if rem > 0.001:
                    self._stop_event.wait(rem)
        finally:
            with self._lock:
                self._capturing = False
            _close_com_capture()
            _safe_release(enum_ptr)
            if did_co:
                try:
                    _OLE32.CoUninitialize()
                except Exception:
                    pass

    def _run_fallback_silence_loop(self) -> None:
        with self._lock:
            self._available = False
            self._capturing = False
        next_tick = time.perf_counter()
        while not self._stop_event.is_set():
            self._emit_chunk(SILENCE_20MS)
            next_tick += 0.020
            rem = next_tick - time.perf_counter()
            if rem > 0.001:
                self._stop_event.wait(rem)


_GLOBAL_AUDIO: Optional[WasapiLoopbackCapturer] = None
_GLOBAL_AUDIO_LOCK = threading.Lock()


def get_global_audio() -> WasapiLoopbackCapturer:
    global _GLOBAL_AUDIO
    with _GLOBAL_AUDIO_LOCK:
        if _GLOBAL_AUDIO is None:
            _GLOBAL_AUDIO = WasapiLoopbackCapturer()
        return _GLOBAL_AUDIO


def shutdown_global_audio() -> None:
    global _GLOBAL_AUDIO
    with _GLOBAL_AUDIO_LOCK:
        inst = _GLOBAL_AUDIO
    if inst is not None:
        inst.stop()


atexit.register(shutdown_global_audio)
