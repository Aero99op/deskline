"""Low-latency high-FPS WebRTC hardware encoder probing, SIMD I420 conversion, and dynamic bitrate control."""

from __future__ import annotations

from collections import deque
import asyncio
import fractions
import ipaddress
import logging
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple
import weakref

import av
from aiortc import RTCPeerConnection, RTCRtpSender
import aiortc.codecs.h264 as _h264_mod
import aiortc.codecs.vpx as _vpx_mod
import cv2
import numpy as np

logger = logging.getLogger("OpenDesk.WebRTCGaming")

_ENCODER_CANDIDATES: List[Tuple[str, Dict[str, str]]] = [
    (
        "h264_nvenc",
        {
            "preset": "p1",
            "tune": "ull",
            "profile": "high",
            "rc": "vbr",
            "bf": "0",
            "zerolatency": "1",
            "multipass": "disabled",
            "delay": "0",
            "spatial-aq": "0",
            "temporal-aq": "0",
            "rc-lookahead": "0",
            "b_ref_mode": "disabled",
        },
    ),
    ("h264_nvenc", {"preset": "p1", "tune": "ull", "zerolatency": "1", "bf": "0", "delay": "0"}),
    ("h264_qsv", {"bf": "0", "preset": "veryfast", "look_ahead": "0"}),
    ("h264_amf", {"bf": "0", "usage": "ultralowlatency", "rc": "cbr"}),
    ("libx264", {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}),
]

_HEVC_CANDIDATES: List[Tuple[str, Dict[str, str]]] = [
    (
        "hevc_nvenc",
        {
            "preset": "p1",
            "tune": "ull",
            "rc": "cbr",
            "bf": "0",
            "zerolatency": "1",
            "multipass": "disabled",
            "delay": "0",
            "spatial-aq": "0",
            "temporal-aq": "0",
            "rc-lookahead": "0",
            "b_ref_mode": "disabled",
        },
    ),
    ("hevc_nvenc", {"preset": "p1", "tune": "ull", "zerolatency": "1", "bf": "0", "delay": "0"}),
    ("hevc_qsv", {"bf": "0", "preset": "veryfast", "look_ahead": "0"}),
    ("hevc_amf", {"bf": "0", "usage": "ultralowlatency", "rc": "cbr"}),
    ("libx265", {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}),
]

_HARDWARE_CODECS = {"h264_nvenc", "hevc_nvenc", "av1_nvenc", "h264_qsv", "hevc_qsv", "h264_amf", "hevc_amf"}

_STATE_LOCK = threading.RLock()
_ACTIVE_CODEC_INFO: Dict[str, Any] = {
    "codec": "libx264",
    "hardware": False,
    "max_fps": int(getattr(_h264_mod, "MAX_FRAME_RATE", 30)),
    "b_frames": 0,
}
_ACTIVE_OPTIONS: Dict[str, str] = {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}
_STREAM_SETTINGS: Dict[str, Any] = {
    "target_fps": 60,
    "max_bitrate_mbps": 25,
    "codec": "auto",
    "mode": "gaming",
}
_ENCODER_TELEMETRY: Dict[str, Any] = {
    "encode_ms": 0.0,
    "effective_bitrate_mbps": 0.0,
    "encoded_fps": 0,
}
_ENCODE_WINDOW: Deque[Tuple[float, int]] = deque(maxlen=240)
_ACTIVE_ENCODERS: "weakref.WeakSet[Any]" = weakref.WeakSet()
_PATCHED = False
_SCTP_PATCH_LOCK = threading.Lock()
_SCTP_PATCHED = False
_I420_TLS = threading.local()
_AIOICE_PATCH_LOCK = threading.Lock()
_AIOICE_PATCHED = False
_AIOICE_LAN_IP_PROVIDER: Optional[Callable[[], List[str]]] = None


def _get_i420_scratch(even_w: int, even_h: int) -> Tuple[np.ndarray, memoryview, memoryview, memoryview]:
    """Return a thread-local preallocated uint8 I420 buffer and plane memoryviews for ``(even_w, even_h)``."""
    cache = getattr(_I420_TLS, "buffers", None)
    if cache is None:
        cache = {}
        _I420_TLS.buffers = cache
    key = (even_w, even_h)
    entry = cache.get(key)
    if entry is None:
        if len(cache) >= 8:
            cache.clear()
        half_w = even_w // 2
        half_h = even_h // 2
        y_bytes = even_w * even_h
        uv_bytes = half_w * half_h
        buf = np.empty((even_h + half_h, even_w), dtype=np.uint8)
        mv = memoryview(buf.ravel())
        mv_y = mv[:y_bytes]
        mv_u = mv[y_bytes : y_bytes + uv_bytes]
        mv_v = mv[y_bytes + uv_bytes : y_bytes + 2 * uv_bytes]
        entry = (buf, mv_y, mv_u, mv_v)
        cache[key] = entry
    return entry


def bgr_to_yuv420p_frame(
    bgr: np.ndarray,
    pts: int,
    time_base: fractions.Fraction,
) -> av.VideoFrame:
    """Convert BGR numpy frame to ``yuv420p`` ``av.VideoFrame`` via SIMD OpenCV I420 with zero-copy scratch."""
    h, w = bgr.shape[:2]
    even_w = max(2, w - (w % 2))
    even_h = max(2, h - (h % 2))
    half_w = even_w // 2
    src = bgr if (even_w == w and even_h == h) else bgr[:even_h, :even_w]
    if src.dtype != np.uint8:
        src = np.asarray(src, dtype=np.uint8)

    buf, mv_y, mv_u, mv_v = _get_i420_scratch(even_w, even_h)
    cv2.cvtColor(src, cv2.COLOR_BGR2YUV_I420, dst=buf)

    vf = av.VideoFrame(even_w, even_h, "yuv420p")
    planes = vf.planes
    if planes[0].line_size == even_w and planes[1].line_size == half_w and planes[2].line_size == half_w:
        planes[0].update(mv_y)
        planes[1].update(mv_u)
        planes[2].update(mv_v)
    else:
        vf = av.VideoFrame.from_ndarray(buf, format="yuv420p")
    vf.pts = pts
    vf.time_base = time_base
    return vf


def compute_target_bitrate_bps(
    width: int,
    height: int,
    fps: int,
    max_bitrate_mbps: int,
    mode: str = "gaming",
) -> int:
    """Compute target bitrate in bits/sec scaled smoothly by pixel rate up to ``max_bitrate_mbps``."""
    pixels = max(640 * 360, int(width) * int(height))
    rate_scale = (pixels / float(1920 * 1080)) * (max(15, int(fps)) / 60.0)
    base_mbps = 12.0 if str(mode).lower() == "work" else 22.0
    cap_mbps = max(2.0, float(max_bitrate_mbps))
    est_mbps = min(cap_mbps, max(4.0, base_mbps * (rate_scale ** 0.72)))
    return int(est_mbps * 1_000_000)


def _probe_single_encoder(
    codec_name: str,
    options: Dict[str, str],
    fps: int,
) -> bool:
    """Open ``av.CodecContext`` for ``codec_name`` and verify encoding 1 dummy 640x360 yuv420p frame."""
    ctx = None
    try:
        ctx = av.CodecContext.create(codec_name, "w")
        ctx.width = 640
        ctx.height = 360
        ctx.pix_fmt = "yuv420p"
        ctx.framerate = fractions.Fraction(fps, 1)
        ctx.time_base = fractions.Fraction(1, fps)
        ctx.bit_rate = 4_000_000
        ctx.options = dict(options)
        ctx.open()

        frame = av.VideoFrame(640, 360, "yuv420p")
        frame.pts = 0
        frame.time_base = ctx.time_base

        packets = list(ctx.encode(frame))
        if not packets:
            packets = list(ctx.encode(None))
        total_bytes = sum(len(bytes(pkt)) for pkt in packets)
        return total_bytes > 0
    except Exception as exc:
        logger.debug("Codec probe failed for %s: %s", codec_name, exc)
        return False
    finally:
        if ctx is not None and hasattr(ctx, "close"):
            try:
                ctx.close()
            except Exception:
                pass


def _create_video_codec_context(
    codec_name: str,
    options: Dict[str, str],
    width: int,
    height: int,
    bit_rate: int,
    fps: int,
) -> av.VideoCodecContext:
    ctx = av.CodecContext.create(codec_name, "w")
    ctx.width = max(2, width - (width % 2))
    ctx.height = max(2, height - (height % 2))
    ctx.bit_rate = max(500_000, int(bit_rate))
    ctx.pix_fmt = "yuv420p"
    ctx.framerate = fractions.Fraction(max(1, int(fps)), 1)
    ctx.time_base = fractions.Fraction(1, max(1, int(fps)))
    ctx.options = dict(options)
    if codec_name == "libx264":
        ctx.profile = "High"
    try:
        if ctx.height >= 720:
            ctx.color_primaries = 1  # BT.709
            ctx.color_trc = 1        # BT.709
            ctx.colorspace = 1       # BT.709
    except Exception:
        pass
    ctx.open()
    return ctx


def probe_hevc_encoder(fps: int = 60) -> Dict[str, Any]:
    """Probe available hardware/software HEVC encoders cleanly without mutating global H.264 patch state."""
    safe_fps = max(1, min(240, int(fps)))
    for codec_name, opts in _HEVC_CANDIDATES:
        if _probe_single_encoder(codec_name, opts, safe_fps):
            return {
                "codec": codec_name,
                "hardware": codec_name in _HARDWARE_CODECS,
                "max_fps": safe_fps,
                "b_frames": 0,
            }
    return {"codec": "unavailable", "hardware": False, "max_fps": safe_fps, "b_frames": 0}


def create_direct_encoder(
    codec_family: str,
    width: int,
    height: int,
    fps: int,
    bit_rate: int,
) -> Tuple[av.VideoCodecContext, str, bool]:
    """Instantiate a standalone zero-latency ``h264`` or ``hevc`` ``VideoCodecContext`` with fallback."""
    fam = str(codec_family or "h264").strip().lower()
    candidates = _HEVC_CANDIDATES if fam == "hevc" else _ENCODER_CANDIDATES
    last_err: Optional[Exception] = None
    for codec_name, opts in candidates:
        try:
            ctx = _create_video_codec_context(codec_name, opts, width, height, bit_rate, fps)
            return ctx, codec_name, (codec_name in _HARDWARE_CODECS)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"No working {fam} encoder available ({last_err})")


def _patched_encode_frame(
    self: _h264_mod.H264Encoder,
    frame: av.VideoFrame,
    force_keyframe: bool,
) -> Iterator[bytes]:
    """Low-latency H.264 encoder method with GPU acceleration, high bitrate, and SIMD I420 conversion."""
    t_enc0 = time.perf_counter()
    with _STATE_LOCK:
        _ACTIVE_ENCODERS.add(self)
        primary_codec = str(_ACTIVE_CODEC_INFO["codec"])
        primary_opts = dict(_ACTIVE_OPTIONS)
        fps = int(_ACTIVE_CODEC_INFO["max_fps"])
        max_mbps = int(_STREAM_SETTINGS.get("max_bitrate_mbps", 25))
        mode = str(_STREAM_SETTINGS.get("mode", "gaming"))

    if primary_codec == "VP8":
        primary_codec = "libx264"
        primary_opts = {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}

    target_w = max(2, frame.width - (frame.width % 2))
    target_h = max(2, frame.height - (frame.height % 2))
    if frame.format.name == "bgr24":
        frame = bgr_to_yuv420p_frame(frame.to_ndarray(format="bgr24"), frame.pts, frame.time_base)
    elif frame.format.name != "yuv420p" or frame.width != target_w or frame.height != target_h:
        orig_pts = frame.pts
        orig_tb = frame.time_base
        frame = frame.reformat(width=target_w, height=target_h, format="yuv420p")
        frame.pts = orig_pts
        frame.time_base = orig_tb

    desired_bitrate = compute_target_bitrate_bps(frame.width, frame.height, fps, max_mbps, mode)
    try:
        self.target_bitrate = max(int(getattr(self, "target_bitrate", 0) or 0), desired_bitrate)
        self.target_bitrate = min(desired_bitrate, int(max_mbps * 1_000_000))
    except Exception:
        pass
    enc_bitrate = max(1_500_000, int(getattr(self, "target_bitrate", desired_bitrate) or desired_bitrate))

    active_override: Optional[str] = getattr(self, "_gaming_codec_override", None)
    codec_name = active_override or primary_codec
    codec_opts = (
        {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}
        if codec_name == "libx264"
        else primary_opts
    )

    if self.codec and (
        frame.width != self.codec.width
        or frame.height != self.codec.height
        or abs(enc_bitrate - self.codec.bit_rate) / max(1, self.codec.bit_rate) > 0.12
    ):
        self.buffer_data = b""
        self.buffer_pts = None
        self.codec = None

    if force_keyframe:
        frame.pict_type = av.video.frame.PictureType.I
    else:
        frame.pict_type = av.video.frame.PictureType.NONE

    def _encode_with(name: str, opts: Dict[str, str]) -> bytes:
        if self.codec is None:
            self.codec = _create_video_codec_context(
                name, opts, frame.width, frame.height, enc_bitrate, fps
            )
        payload = b""
        for packet in self.codec.encode(frame):
            payload += bytes(packet)
        return payload

    try:
        data_to_send = _encode_with(codec_name, codec_opts)
    except Exception as exc:
        if codec_name != "libx264":
            logger.warning(
                "H.264 encoder '%s' failed at runtime (%dx%d: %s); falling back to libx264.",
                codec_name,
                frame.width,
                frame.height,
                exc,
            )
            self.buffer_data = b""
            self.buffer_pts = None
            self.codec = None
            self._gaming_codec_override = "libx264"
            data_to_send = _encode_with(
                "libx264", {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}
            )
        else:
            raise

    enc_ms = (time.perf_counter() - t_enc0) * 1000.0
    now_t = time.perf_counter()
    with _STATE_LOCK:
        prev_ms = float(_ENCODER_TELEMETRY.get("encode_ms", 0.0) or 0.0)
        _ENCODER_TELEMETRY["encode_ms"] = round((enc_ms if prev_ms <= 0.0 else (0.8 * prev_ms + 0.2 * enc_ms)), 2)
        _ENCODE_WINDOW.append((now_t, len(data_to_send)))
        cutoff = now_t - 1.0
        while _ENCODE_WINDOW and _ENCODE_WINDOW[0][0] < cutoff:
            _ENCODE_WINDOW.popleft()
        total_b = sum(item[1] for item in _ENCODE_WINDOW)
        span = max(0.25, (now_t - _ENCODE_WINDOW[0][0]) if len(_ENCODE_WINDOW) > 1 else 1.0)
        _ENCODER_TELEMETRY["effective_bitrate_mbps"] = round((total_b * 8.0) / span / 1_000_000.0, 2)
        _ENCODER_TELEMETRY["encoded_fps"] = len(_ENCODE_WINDOW)

    if data_to_send:
        yield from self._split_bitstream(data_to_send)


def _patched_vp8_encode(
    self: _vpx_mod.Vp8Encoder,
    frame: av.VideoFrame,
    force_keyframe: bool = False,
) -> Tuple[List[bytes], int]:
    """Low-latency 60+ FPS VP8 encoder wrapper with realtime cpu-used and SIMD I420 conversion."""
    t_enc0 = time.perf_counter()
    with _STATE_LOCK:
        fps = int(_STREAM_SETTINGS.get("target_fps", 60) or 60)
        max_mbps = int(_STREAM_SETTINGS.get("max_bitrate_mbps", 25) or 25)
        mode = str(_STREAM_SETTINGS.get("mode", "gaming") or "gaming")

    orig_pts = frame.pts
    orig_tb = frame.time_base

    target_w = max(2, frame.width - (frame.width % 2))
    target_h = max(2, frame.height - (frame.height % 2))
    if frame.format.name == "bgr24":
        frame = bgr_to_yuv420p_frame(frame.to_ndarray(format="bgr24"), orig_pts, orig_tb)
    elif frame.format.name != "yuv420p" or frame.width != target_w or frame.height != target_h:
        frame = frame.reformat(width=target_w, height=target_h, format="yuv420p")
        frame.pts = orig_pts
        frame.time_base = orig_tb

    vp8_cap_bps = 1_800_000 if frame.width <= 960 else (3_500_000 if frame.width <= 1280 else 6_000_000)
    desired_bitrate = min(
        vp8_cap_bps,
        compute_target_bitrate_bps(frame.width, frame.height, fps, min(max_mbps, 10), mode),
    )
    try:
        self.target_bitrate = max(1_000_000, desired_bitrate)
    except Exception:
        pass

    if self.codec and (frame.width != self.codec.width or frame.height != self.codec.height):
        self.codec = None

    if force_keyframe or self.codec is None:
        frame.pict_type = av.video.frame.PictureType.I
    else:
        frame.pict_type = av.video.frame.PictureType.NONE

    if self.codec is None:
        self.codec = av.CodecContext.create("libvpx", "w")
        self._vp8_init_at = time.monotonic()
        self._vp8_frame_idx = 0
        self.codec.width = frame.width
        self.codec.height = frame.height
        self.codec.bit_rate = self.target_bitrate
        self.codec.pix_fmt = "yuv420p"
        self.codec.framerate = fractions.Fraction(max(1, fps), 1)
        self.codec.time_base = fractions.Fraction(1, max(1, fps))
        self.codec.gop_size = 3000
        self.codec.qmin = 4
        self.codec.qmax = 56
        self.codec.options = {
            "bufsize": str(self.target_bitrate),
            "cpu-used": "-12",
            "deadline": "realtime",
            "lag-in-frames": "0",
            "minrate": str(self.target_bitrate),
            "maxrate": str(self.target_bitrate),
            "noise-sensitivity": "0",
            "overshoot-pct": "15",
            "partitions": "0",
            "static-thresh": "1",
            "undershoot-pct": "100",
        }
        import multiprocessing
        self.codec.thread_count = 2 if frame.width <= 960 else max(2, min(4, multiprocessing.cpu_count()))

    idx = int(getattr(self, "_vp8_frame_idx", 0))
    self._vp8_frame_idx = idx + 1
    frame.pts = idx
    frame.time_base = fractions.Fraction(1, max(1, fps))

    data_to_send = b""
    for package in self.codec.encode(frame):
        data_to_send += bytes(package)

    payloads = self._packetize(data_to_send, self.picture_id)
    timestamp = _vpx_mod.convert_timebase(orig_pts, orig_tb, _vpx_mod.VIDEO_TIME_BASE)
    self.picture_id = (self.picture_id + 1) % (1 << 15)

    enc_ms = (time.perf_counter() - t_enc0) * 1000.0
    now_t = time.perf_counter()
    with _STATE_LOCK:
        prev_ms = float(_ENCODER_TELEMETRY.get("encode_ms", 0.0) or 0.0)
        _ENCODER_TELEMETRY["encode_ms"] = round((enc_ms if prev_ms <= 0.0 else (0.8 * prev_ms + 0.2 * enc_ms)), 2)
        _ENCODE_WINDOW.append((now_t, len(data_to_send)))
        cutoff = now_t - 1.0
        while _ENCODE_WINDOW and _ENCODE_WINDOW[0][0] < cutoff:
            _ENCODE_WINDOW.popleft()
        total_b = sum(item[1] for item in _ENCODE_WINDOW)
        span = max(0.25, (now_t - _ENCODE_WINDOW[0][0]) if len(_ENCODE_WINDOW) > 1 else 1.0)
        _ENCODER_TELEMETRY["effective_bitrate_mbps"] = round((total_b * 8.0) / span / 1_000_000.0, 2)
        _ENCODER_TELEMETRY["encoded_fps"] = len(_ENCODE_WINDOW)

    return payloads, timestamp


def patch_aiortc_h264_encoder(preferred_fps: int = 60, max_bitrate_mbps: int = 25) -> Dict[str, Any]:
    """Probe hardware/software H.264 encoders, raise aiortc bitrate caps, and patch ``H264Encoder``."""
    global _PATCHED

    try:
        import game_capture
        game_capture.warmup_dxgi_before_nvenc()
    except Exception:
        pass

    fps = max(1, min(240, int(preferred_fps)))
    cap_bps = max(100_000_000, int(max_bitrate_mbps) * 1_000_000)
    _h264_mod.MAX_FRAME_RATE = fps
    _h264_mod.MIN_BITRATE = 1_500_000
    _h264_mod.DEFAULT_BITRATE = max(20_000_000, min(cap_bps, int(max_bitrate_mbps) * 1_000_000))
    _h264_mod.MAX_BITRATE = cap_bps
    _vpx_mod.MAX_FRAME_RATE = max(60, fps)
    _vpx_mod.MIN_BITRATE = 1_000_000
    _vpx_mod.DEFAULT_BITRATE = 8_000_000
    _vpx_mod.MAX_BITRATE = max(40_000_000, cap_bps)

    chosen_codec = "VP8"
    chosen_opts: Dict[str, str] = {}
    for codec_name, opts in _ENCODER_CANDIDATES:
        if _probe_single_encoder(codec_name, opts, fps):
            chosen_codec = codec_name
            chosen_opts = dict(opts)
            break

    if chosen_codec == "VP8" and "libx264" in av.codecs_available:
        chosen_codec = "libx264"
        chosen_opts = {"preset": "ultrafast", "tune": "zerolatency", "bf": "0"}

    info: Dict[str, Any] = {
        "codec": chosen_codec,
        "hardware": chosen_codec in _HARDWARE_CODECS,
        "max_fps": fps,
        "b_frames": 0,
        "max_bitrate_bps": cap_bps,
    }

    with _STATE_LOCK:
        _ACTIVE_CODEC_INFO.clear()
        _ACTIVE_CODEC_INFO.update(info)
        _ACTIVE_OPTIONS.clear()
        _ACTIVE_OPTIONS.update(chosen_opts)
        _STREAM_SETTINGS["target_fps"] = fps
        _STREAM_SETTINGS["max_bitrate_mbps"] = max(2, int(max_bitrate_mbps))

        if not _PATCHED:
            _h264_mod.H264Encoder._encode_frame = _patched_encode_frame  # type: ignore[method-assign]
            _vpx_mod.Vp8Encoder.encode = _patched_vp8_encode  # type: ignore[method-assign]
            _PATCHED = True

    patch_aiortc_sctp_low_latency()

    logger.info(
        "WebRTC H.264 encoder configured: codec=%s hardware=%s max_fps=%d max_mbps=%d b_frames=0",
        info["codec"],
        info["hardware"],
        info["max_fps"],
        int(max_bitrate_mbps),
    )
    return dict(info)


def configure_encoder_stream(
    target_fps: int = 60,
    max_bitrate_mbps: int = 25,
    codec: str = "auto",
    mode: str = "gaming",
) -> Dict[str, Any]:
    """Live-update WebRTC encoder target FPS, bitrate ceiling, mode, and codec preferences."""
    fps = max(1, min(240, int(target_fps)))
    mbps = max(2, min(120, int(max_bitrate_mbps)))
    norm_codec = str(codec or "auto").strip().lower()
    if norm_codec not in ("auto", "h264", "hevc"):
        norm_codec = "auto"
    norm_mode = "work" if str(mode or "gaming").strip().lower() == "work" else "gaming"

    if not _PATCHED:
        patch_aiortc_h264_encoder(preferred_fps=fps, max_bitrate_mbps=mbps)

    cap_bps = max(100_000_000, mbps * 1_000_000)
    _h264_mod.MAX_FRAME_RATE = fps
    _h264_mod.DEFAULT_BITRATE = mbps * 1_000_000
    _h264_mod.MAX_BITRATE = cap_bps
    _vpx_mod.MAX_FRAME_RATE = max(60, fps)
    _vpx_mod.DEFAULT_BITRATE = min(25_000_000, mbps * 1_000_000)
    _vpx_mod.MAX_BITRATE = max(40_000_000, cap_bps)

    with _STATE_LOCK:
        _STREAM_SETTINGS["target_fps"] = fps
        _STREAM_SETTINGS["max_bitrate_mbps"] = mbps
        _STREAM_SETTINGS["codec"] = norm_codec
        _STREAM_SETTINGS["mode"] = norm_mode
        _ACTIVE_CODEC_INFO["max_fps"] = fps
        _ACTIVE_CODEC_INFO["max_bitrate_bps"] = cap_bps
        encoders = list(_ACTIVE_ENCODERS)

    for enc in encoders:
        try:
            enc.target_bitrate = mbps * 1_000_000
        except Exception:
            pass

    return get_active_codec_info()


def get_active_codec_info() -> Dict[str, Any]:
    """Return active WebRTC video encoder metadata."""
    with _STATE_LOCK:
        return dict(_ACTIVE_CODEC_INFO)


def get_encoder_telemetry() -> Dict[str, Any]:
    """Return rolling encode latency (ms), effective Mbps, and encoded FPS."""
    with _STATE_LOCK:
        return dict(_ENCODER_TELEMETRY)


def _reorder_codec_preferences(pc: RTCPeerConnection, preferred_keyword: str) -> None:
    """Reorder video transceiver codec preferences on ``pc`` so codecs matching ``preferred_keyword`` come first."""
    kw = str(preferred_keyword or "").strip().lower()
    if not kw:
        return
    try:
        capabilities = RTCRtpSender.getCapabilities("video")
        codecs = list(getattr(capabilities, "codecs", []) or [])
    except Exception as exc:
        logger.debug("Unable to query video codec capabilities: %s", exc)
        return

    if not codecs:
        return

    primary = [c for c in codecs if kw in str(getattr(c, "mimeType", "")).lower()]
    if not primary:
        return

    others = [c for c in codecs if kw not in str(getattr(c, "mimeType", "")).lower()]
    preferred_order = primary + others

    for transceiver in pc.getTransceivers():
        if getattr(transceiver, "kind", None) != "video":
            continue
        if not hasattr(transceiver, "setCodecPreferences"):
            continue
        try:
            transceiver.setCodecPreferences(preferred_order)
        except Exception as exc:
            logger.debug("setCodecPreferences(%s) failed on video transceiver: %s", kw, exc)


def prefer_h264_on_peer_connection(pc: RTCPeerConnection) -> None:
    """Reorder video transceiver codec preferences on ``pc`` so H.264 is negotiated first."""
    _reorder_codec_preferences(pc, "h264")


def prefer_vp8_on_peer_connection(pc: RTCPeerConnection) -> None:
    """Reorder video transceiver codec preferences on ``pc`` so VP8 is negotiated first."""
    _reorder_codec_preferences(pc, "vp8")


def _is_link_local_address(addr: str) -> bool:
    """Return True if addr is a link-local IPv4 (169.254.*) or IPv6 (fe80:*) address."""
    base = str(addr or "").strip().split("%")[0]
    if not base:
        return True
    if base.startswith("169.254.") or base.lower().startswith("fe80:"):
        return True
    try:
        return bool(ipaddress.ip_address(base).is_link_local)
    except Exception:
        return False


def _filter_ice_addresses(
    addresses: Any,
    lan_ip_provider: Optional[Callable[[], List[str]]],
) -> List[str]:
    """Strip link-local addresses and dead virtual IPv4 NICs when physical LAN IPs are available."""
    raw_list = [str(a).strip() for a in (addresses or []) if str(a or "").strip()]
    non_link_local = [a for a in raw_list if not _is_link_local_address(a)]
    if not non_link_local:
        return []

    if not callable(lan_ip_provider):
        return non_link_local

    try:
        lan_ips = {str(ip).strip().split("%")[0] for ip in (lan_ip_provider() or []) if str(ip or "").strip()}
    except Exception as exc:
        logger.debug("lan_ip_provider failed during ICE candidate filtering: %s", exc)
        lan_ips = set()

    if not lan_ips:
        return non_link_local

    has_known_lan = any(a.split("%")[0] in lan_ips for a in non_link_local)
    if not has_known_lan:
        return non_link_local

    filtered: List[str] = []
    for addr in non_link_local:
        base = addr.split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(base)
            if ip_obj.is_loopback:
                filtered.append(addr)
            elif ip_obj.version == 4:
                if base in lan_ips:
                    filtered.append(addr)
            else:
                filtered.append(addr)
        except Exception:
            if base in lan_ips:
                filtered.append(addr)

    return filtered if filtered else non_link_local


def patch_aioice_fast_candidates(lan_ip_provider: Optional[Callable[[], List[str]]] = None) -> bool:
    """Idempotently wrap aioice ICE candidate gathering to drop link-local/dead virtual NICs and clamp timeout <= 1.0s."""
    global _AIOICE_PATCHED, _AIOICE_LAN_IP_PROVIDER
    try:
        import aioice.ice
    except Exception as exc:
        logger.debug("aioice unavailable for fast candidate patch: %s", exc)
        return False

    conn_cls = getattr(aioice.ice, "Connection", None)
    if conn_cls is None or not hasattr(conn_cls, "get_component_candidates"):
        return False

    with _AIOICE_PATCH_LOCK:
        if lan_ip_provider is not None:
            _AIOICE_LAN_IP_PROVIDER = lan_ip_provider

        current_fn = conn_cls.get_component_candidates
        if _AIOICE_PATCHED or getattr(current_fn, "_opendesk_fast_patched", False):
            _AIOICE_PATCHED = True
            return True

        orig_get_component_candidates = current_fn

        async def _fast_get_component_candidates(
            self: Any,
            component: int,
            addresses: List[str],
            timeout: float = 5,
        ) -> Any:
            filtered_addrs = _filter_ice_addresses(addresses, _AIOICE_LAN_IP_PROVIDER)
            try:
                safe_timeout = min(float(timeout or 5), 1.0)
            except Exception:
                safe_timeout = 1.0
            return await orig_get_component_candidates(
                self,
                component,
                filtered_addrs,
                timeout=safe_timeout,
            )

        _fast_get_component_candidates._opendesk_fast_patched = True  # type: ignore[attr-defined]
        conn_cls.get_component_candidates = _fast_get_component_candidates  # type: ignore[method-assign]
        _AIOICE_PATCHED = True
        logger.info("aioice ICE candidate gathering patched (link-local excluded, physical LAN filter, timeout<=1.0s).")
        return True


def patch_aiortc_sctp_low_latency() -> bool:
    """Idempotently raise aiortc SCTP cwnd/burst limits and prioritize control/input channels ahead of bulk video."""
    global _SCTP_PATCHED
    try:
        import aiortc.rtcsctptransport as _sctp_mod
    except Exception as exc:
        logger.debug("aiortc.rtcsctptransport unavailable for SCTP patch: %s", exc)
        return False

    sctp_cls = getattr(_sctp_mod, "RTCSctpTransport", None)
    if sctp_cls is None:
        return False

    required = ("__init__", "_transmit", "_data_channel_send", "_receive_sack_chunk")
    if not all(hasattr(sctp_cls, attr) for attr in required):
        return False

    with _SCTP_PATCH_LOCK:
        if _SCTP_PATCHED or getattr(sctp_cls.__init__, "_opendesk_sctp_patched", False):
            _SCTP_PATCHED = True
            return True

        userdata_max = int(getattr(_sctp_mod, "USERDATA_MAX_LENGTH", 1160) or 1160)
        initial_cwnd = 262144
        min_non_loss_cwnd = 65536
        burst_chunks = 32
        priority_labels = frozenset(("control", "input_unreliable"))
        invalid_state_err = getattr(_sctp_mod, "InvalidStateError", Exception)

        orig_init = sctp_cls.__init__
        orig_receive_sack = sctp_cls._receive_sack_chunk

        def _patched_sctp_init(self: Any, *args: Any, **kwargs: Any) -> None:
            orig_init(self, *args, **kwargs)
            self._cwnd = max(int(getattr(self, "_cwnd", 0) or 0), initial_cwnd)

        async def _patched_receive_sack_chunk(self: Any, chunk: Any) -> None:
            await orig_receive_sack(self, chunk)
            if getattr(self, "_fast_recovery_exit", None) is None and not getattr(chunk, "gaps", None):
                if int(getattr(self, "_cwnd", 0) or 0) < min_non_loss_cwnd:
                    self._cwnd = min_non_loss_cwnd

        async def _safe_send_chunk(transport_self: Any, chunk: Any) -> bool:
            try:
                await transport_self._send_chunk(chunk)
                return True
            except (ConnectionError, invalid_state_err, OSError) as exc:
                logger.debug("SCTP transmit stopped while transport closing: %s", exc)
                return False

        async def _patched_transmit(self: Any) -> None:
            if getattr(self, "state", None) == "closed" or getattr(self, "_association_state", None) == self.State.CLOSED:
                return

            if self._forward_tsn_chunk is not None:
                if not await _safe_send_chunk(self, self._forward_tsn_chunk):
                    return
                self._forward_tsn_chunk = None
                if not self._t3_handle:
                    self._t3_start()

            if self._fast_recovery_exit is not None:
                burst_size = 2 * userdata_max
            else:
                burst_size = burst_chunks * userdata_max
            cwnd = min(self._flight_size + burst_size, self._cwnd)

            retransmit_earliest = True
            for chunk in self._sent_queue:
                if chunk._retransmit:
                    if self._fast_recovery_transmit:
                        self._fast_recovery_transmit = False
                    elif self._flight_size >= cwnd:
                        return
                    self._flight_size_increase(chunk)

                    chunk._misses = 0
                    chunk._retransmit = False
                    chunk._sent_count += 1
                    if not await _safe_send_chunk(self, chunk):
                        return
                    if retransmit_earliest:
                        self._t3_restart()
                retransmit_earliest = False

            while self._outbound_queue and self._flight_size < cwnd:
                chunk = self._outbound_queue.popleft()
                self._sent_queue.append(chunk)
                self._flight_size_increase(chunk)

                chunk._sent_count += 1
                chunk._sent_time = time.time()

                if not await _safe_send_chunk(self, chunk):
                    return
                if not self._t3_handle:
                    self._t3_start()

        def _patched_data_channel_send(self: Any, channel: Any, data: Any) -> None:
            if data == "":
                pp_id, user_data = _sctp_mod.WEBRTC_STRING_EMPTY, b"\x00"
            elif isinstance(data, str):
                pp_id, user_data = _sctp_mod.WEBRTC_STRING, data.encode("utf8")
            elif data == b"":
                pp_id, user_data = _sctp_mod.WEBRTC_BINARY_EMPTY, b"\x00"
            else:
                pp_id, user_data = _sctp_mod.WEBRTC_BINARY, data

            if self._remote_max_message_size and len(user_data) > self._remote_max_message_size:
                raise ValueError(
                    f"Cannot send message of {len(user_data)} bytes, the remote party "
                    f"only supports messages up to {self._remote_max_message_size} bytes"
                )

            channel._addBufferedAmount(len(user_data))
            item = (channel, pp_id, user_data)
            q = self._data_channel_queue
            label = str(getattr(channel, "label", "") or "")
            if label in priority_labels:
                if not q:
                    q.appendleft(item)
                else:
                    first_ch, first_pp, _ = q[0]
                    if (
                        first_pp != _sctp_mod.WEBRTC_DCEP
                        and str(getattr(first_ch, "label", "") or "") not in priority_labels
                    ):
                        q.appendleft(item)
                    else:
                        # Preserve strict FIFO ordering among priority/DCEP items while jumping ahead of bulk video.
                        insert_idx = len(q)
                        for idx, (q_ch, q_pp, _) in enumerate(q):
                            if (
                                q_pp != _sctp_mod.WEBRTC_DCEP
                                and str(getattr(q_ch, "label", "") or "") not in priority_labels
                            ):
                                insert_idx = idx
                                break
                        if insert_idx >= len(q):
                            q.append(item)
                        else:
                            q.insert(insert_idx, item)
            else:
                q.append(item)
            asyncio.ensure_future(self._data_channel_flush())

        _patched_sctp_init._opendesk_sctp_patched = True  # type: ignore[attr-defined]
        _patched_receive_sack_chunk._opendesk_sctp_patched = True  # type: ignore[attr-defined]
        _patched_transmit._opendesk_sctp_patched = True  # type: ignore[attr-defined]
        _patched_data_channel_send._opendesk_sctp_patched = True  # type: ignore[attr-defined]

        sctp_cls.__init__ = _patched_sctp_init  # type: ignore[method-assign]
        sctp_cls._receive_sack_chunk = _patched_receive_sack_chunk  # type: ignore[method-assign]
        sctp_cls._transmit = _patched_transmit  # type: ignore[method-assign]
        sctp_cls._data_channel_send = _patched_data_channel_send  # type: ignore[method-assign]

        _SCTP_PATCHED = True
        logger.info(
            "aiortc RTCSctpTransport patched (cwnd=%dB, burst=%d*%dB, priority channels=%s).",
            initial_cwnd,
            burst_chunks,
            userdata_max,
            sorted(priority_labels),
        )
        return True
