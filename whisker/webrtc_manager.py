import os
import sys
import time
import json
import math
import struct
import shutil
import subprocess
import asyncio
import threading
import tempfile
import queue
import re
import random
import urllib.request
import urllib.parse
import logging
import select
import collections
from fractions import Fraction
try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
    Image = None
    ImageDraw = None
    ImageFont = None

try:
    import av
    from aiortc import (
        RTCPeerConnection,
        RTCSessionDescription,
        RTCIceCandidate,
        RTCConfiguration,
        RTCIceServer,
        VideoStreamTrack,
        AudioStreamTrack
    )
    from aiortc.contrib.media import MediaPlayer, MediaRecorder
    from aiortc.mediastreams import MediaStreamError
    AIORTC_AVAILABLE = True
except ImportError:
    av = None
    RTCPeerConnection = object
    RTCSessionDescription = object
    RTCIceCandidate = object
    RTCConfiguration = object
    RTCIceServer = object
    VideoStreamTrack = object
    AudioStreamTrack = object
    MediaPlayer = None
    MediaRecorder = None
    MediaStreamError = None
    AIORTC_AVAILABLE = False


def _install_aioice_safe_shutdown_patch():
    """Prevents aioice StunProtocol.send_stun from calling sendto() on an already-closed asyncio DatagramTransport."""
    if not AIORTC_AVAILABLE:
        return
    try:
        import aioice.ice as _aioice_ice
        orig_send_stun = getattr(_aioice_ice.StunProtocol, "send_stun", None)
        if orig_send_stun and not getattr(orig_send_stun, "_whisker_safe_patched", False):
            def _safe_send_stun(self, message, addr):
                transport = getattr(self, "transport", None)
                if (
                    transport is None
                    or transport.is_closing()
                    or getattr(transport, "_sock", True) is None
                    or getattr(transport, "_loop", True) is None
                ):
                    return
                try:
                    return orig_send_stun(self, message, addr)
                except (AttributeError, OSError, RuntimeError):
                    return

            _safe_send_stun._whisker_safe_patched = True
            _aioice_ice.StunProtocol.send_stun = _safe_send_stun
    except Exception:
        pass


_install_aioice_safe_shutdown_patch()

_AIORTC_LOGGING_CONFIGURED = False


def _ensure_aiortc_warning_logging():
    global _AIORTC_LOGGING_CONFIGURED
    if _AIORTC_LOGGING_CONFIGURED:
        return
    _AIORTC_LOGGING_CONFIGURED = True
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter("[%(name)s %(levelname)s] %(message)s"))
    for logger_name in ("aiortc", "aioice"):
        lg = logging.getLogger(logger_name)
        lg.setLevel(logging.WARNING)
        if not any(isinstance(h, logging.StreamHandler) for h in lg.handlers):
            lg.addHandler(handler)
            lg.propagate = False


def _summarize_sdp(sdp: str) -> str:
    if not sdp:
        return "empty"
    sections = []
    current = None
    bundle = ""
    cands = 0
    for raw_line in sdp.splitlines():
        line = raw_line.strip()
        if line.startswith("a=group:BUNDLE"):
            bundle = line[len("a=group:"):]
        elif line.startswith("a=candidate:"):
            cands += 1
        elif line.startswith("m="):
            if current:
                sections.append(current)
            kind = line[2:].split(" ", 1)[0]
            current = {"kind": kind, "mid": "?", "setup": "?", "dir": "?"}
        elif current is not None:
            if line.startswith("a=mid:"):
                current["mid"] = line.split(":", 1)[1]
            elif line.startswith("a=setup:"):
                current["setup"] = line.split(":", 1)[1]
            elif line in ("a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive"):
                current["dir"] = line[2:]
    if current:
        sections.append(current)
    sec_str = ", ".join(f"{s['kind']}(mid={s['mid']},dir={s['dir']},setup={s['setup']})" for s in sections) or "none"
    parts = [sec_str]
    if bundle:
        parts.append(bundle)
    parts.append(f"cands={cands}")
    return " | ".join(parts)


def sanitize_filename_part(name: str) -> str:
    cleaned = re.sub(r'[^\w\-]', '_', (name or '').strip())
    cleaned = re.sub(r'_+', '_', cleaned).strip('_')
    return cleaned or "Whisker"


def generate_call_recording_filename(caller: str, callee: str, epoch: int = None) -> str:
    c_caller = sanitize_filename_part(caller)
    c_callee = sanitize_filename_part(callee)
    epoch_val = int(epoch if epoch is not None else time.time())
    return f"{c_caller}.{c_callee}.{epoch_val}.mp4"


def is_headless_environment() -> bool:
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return True
    return False


class WhiskerStreamRecorder:
    """
    Records incoming and outgoing WebRTC audio & video streams to a single MP4 container on disk.
    File name convention: <caller>.<callee>.<unixepoch>.mp4
    """
    def __init__(self, filename):
        self.filename = filename
        self.recorder = None
        self.is_recording = False
        self.started = False
        self._tracks = set()

    def add_track(self, track):
        if not track or not AIORTC_AVAILABLE:
            return
        if track in self._tracks:
            return
        self._tracks.add(track)
        if self.recorder is None and MediaRecorder is not None:
            try:
                self.recorder = MediaRecorder(self.filename)
            except Exception as e:
                print(f"[Recorder Init Error] {e}")

        if self.recorder is not None:
            try:
                self.recorder.addTrack(track)
            except Exception as e:
                print(f"[Recorder Track Error] {e}")

    async def start(self):
        if self.recorder and not self.started:
            try:
                self.started = True
                await self.recorder.start()
                self.is_recording = True
                print(f"💾 [WebRTC Recorder] Saving live audio+video stream to disk: '{self.filename}'")
            except Exception as e:
                print(f"[Recorder Start Error] {e}")

    async def stop(self):
        if self.recorder and (self.is_recording or self.started):
            try:
                was_recording = self.is_recording
                self.is_recording = False
                self.started = False
                await self.recorder.stop()
                if was_recording:
                    if os.path.exists(self.filename):
                        size_kb = os.path.getsize(self.filename) / 1024.0
                        print(f"💾 [WebRTC Recorder] Stream successfully saved to '{self.filename}' ({size_kb:.1f} KB).")
                    else:
                        print(f"💾 [WebRTC Recorder] Stream recording completed for '{self.filename}'.")
            except Exception as e:
                print(f"[Recorder Stop Error] {e}")


class PlaceholderVideoTrack(VideoStreamTrack):
    """
    Minimal dark fallback video frame generator (unused unless instantiated directly).
    """
    def __init__(self, label="Whisker Stream", width=640, height=480):
        super().__init__()
        self.label = label
        self.width = width
        self.height = height
        self.frame_count = 0
        self.start_time = time.time()

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        self.frame_count += 1

        if PIL_AVAILABLE and Image and av:
            img = Image.new("RGB", (self.width, self.height), color=(9, 13, 22))
            frame = av.VideoFrame.from_image(img)
            frame.pts = pts
            frame.time_base = time_base
            return frame

        if av:
            frame = av.VideoFrame(width=self.width, height=self.height, format="yuv420p")
            for idx, plane in enumerate(frame.planes):
                fill_byte = 16 if idx == 0 else 128
                plane.update(bytes([fill_byte]) * plane.buffer_size)
            frame.pts = pts
            frame.time_base = time_base
            return frame
        return None


SyntheticVideoTrack = PlaceholderVideoTrack


class SilenceAudioTrack(AudioStreamTrack):
    """
    Generates 48kHz 16-bit PCM stereo silence audio frames (20ms per packet).
    Ensures the CLI always provides an audio track when no -a source is specified.
    """
    def __init__(self, sample_rate=48000):
        super().__init__()
        self.sample_rate = sample_rate
        self.samples_per_frame = 960  # 20ms per packet
        self.raw_silence = bytes(bytearray(self.samples_per_frame * 4))

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        if not av:
            return None
        frame = av.AudioFrame(format="s16", layout="stereo", samples=self.samples_per_frame)
        frame.sample_rate = self.sample_rate
        frame.planes[0].update(self.raw_silence)
        frame.pts = pts
        frame.time_base = time_base
        return frame


class SyntheticAudioTrack(AudioStreamTrack):
    """
    Generates 48kHz 16-bit PCM stereo audio with subtle pleasant tone.
    """
    def __init__(self, sample_rate=48000, tone_freq=440.0, volume=0.05):
        super().__init__()
        self.sample_rate = sample_rate
        self.tone_freq = tone_freq
        self.volume = volume
        self.samples_per_frame = 960  # 20ms per packet
        self.time_offset = 0.0

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        raw_bytes = bytearray()

        for i in range(self.samples_per_frame):
            t = (self.time_offset + (i / self.sample_rate))
            val = int(math.sin(2.0 * math.pi * self.tone_freq * t) * self.volume * 32767.0) if self.volume > 0 else 0
            raw_bytes.extend(struct.pack("<hh", val, val))

        self.time_offset += (self.samples_per_frame / self.sample_rate)

        if not av:
            return None
        frame = av.AudioFrame(format="s16", layout="stereo", samples=self.samples_per_frame)
        frame.sample_rate = self.sample_rate
        frame.planes[0].update(bytes(raw_bytes))
        frame.pts = pts
        frame.time_base = time_base
        return frame


class LocalPreviewVideoTrack(VideoStreamTrack):
    """Pass-through video track wrapper that forwards throttled frames to a local PiP callback."""
    def __init__(self, source_track, on_frame=None, max_preview_fps=15.0):
        super().__init__()
        self.source_track = source_track
        self.on_frame = on_frame
        self._min_interval = 1.0 / max(1.0, max_preview_fps)
        self._last_preview_ts = 0.0
        self._frame_count = 0
        self._preview_err_logged = False
        self._reformat_err_logged = False
        self._ts_start = None
        self._last_pts = None

    async def recv(self):
        frame = await self.source_track.recv()
        self._frame_count += 1
        orig_fmt = getattr(getattr(frame, "format", None), "name", "unknown")
        if self.on_frame and hasattr(frame, "to_image"):
            now = time.monotonic()
            if (now - self._last_preview_ts) >= self._min_interval:
                self._last_preview_ts = now
                try:
                    self.on_frame(frame.to_image())
                except Exception as e:
                    if not self._preview_err_logged:
                        self._preview_err_logged = True
                        print(f"[WebRTC Local Video Warning] PiP preview failed: {e}")
        # Reformat V4L2 MJPEG full-range frames (e.g. yuvj422p) to standard yuv420p for WebRTC encoders/WebView
        if av and orig_fmt not in ("unknown", "yuv420p") and hasattr(frame, "reformat"):
            try:
                frame = frame.reformat(format="yuv420p")
            except Exception as re_err:
                if not self._reformat_err_logged:
                    self._reformat_err_logged = True
                    print(f"[WebRTC Local Video Warning] Could not reformat {orig_fmt} -> yuv420p ({re_err}).")
        # Normalize timestamps to smooth monotonic 90kHz wall clock so V4L2/MediaPlayer PTS jumps cannot break VP8/WebView pacing
        now_m = time.monotonic()
        if self._ts_start is None:
            self._ts_start = now_m
        pts_90k = max(0, int((now_m - self._ts_start) * 90000))
        if self._last_pts is not None and pts_90k <= self._last_pts:
            pts_90k = self._last_pts + 1
        self._last_pts = pts_90k
        frame.pts = pts_90k
        frame.time_base = Fraction(1, 90000)

        if self._frame_count == 1:
            w = getattr(frame, "width", "?")
            h = getattr(frame, "height", "?")
            print(f"📤 [WebRTC Local Video] First frame captured ({w}x{h})")
        return frame

    def stop(self):
        if hasattr(super(), "stop"):
            super().stop()
        try:
            self.source_track.stop()
        except Exception:
            pass


class SubprocessAudioTrack(AudioStreamTrack):
    """Captures raw 48kHz s16le stereo PCM from a Linux CLI recorder (parec, pw-record, arecord)."""
    def __init__(self, cmd_args, sample_rate=48000, channels=2, env=None):
        super().__init__()
        self.cmd_args = cmd_args
        self.sample_rate = sample_rate
        self.channels = channels
        self.samples_per_frame = 960  # 20ms at 48kHz
        self.frame_align = self.channels * 2  # bytes per stereo/mono sample frame
        self.bytes_per_frame = self.samples_per_frame * self.frame_align
        self._stderr_file = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            cmd_args,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            bufsize=0,
            env=env
        )
        time.sleep(0.08)
        rc = self.proc.poll()
        if rc is not None:
            err_msg = ""
            try:
                self._stderr_file.flush()
                self._stderr_file.seek(0)
                err_msg = self._stderr_file.read().decode("utf-8", errors="replace").strip()[:240]
            except Exception:
                pass
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None
            raise RuntimeError(f"'{cmd_args[0]}' exited immediately (code={rc})" + (f": {err_msg}" if err_msg else ""))
        self._closed = False
        self._start = None
        self._timestamp = 0
        self._leftover = bytearray()
        self._sent_count = 0
        self._eof_logged = False
        # Continuous 2-frame ring buffer (~40ms max) keeps PipeWire/Pulse drained even while a call is ringing
        self._frame_queue = collections.deque(maxlen=2)
        self._q_cond = threading.Condition()
        self._q_eof = False
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()

    def _drain_stale_pipe_bytes(self, max_keep_frames=0):
        """Non-blockingly drains stale buffered PCM so capture starts/stays at the live edge without breaking sample alignment."""
        if not self.proc or not self.proc.stdout or self._closed:
            return
        try:
            fd = self.proc.stdout.fileno()
        except Exception:
            return
        drained = bytearray()
        for _ in range(64):
            try:
                rlist, _, _ = select.select([fd], [], [], 0.0)
            except Exception:
                break
            if not rlist:
                break
            try:
                chunk = os.read(fd, 16384)
            except OSError:
                break
            if not chunk:
                break
            drained.extend(chunk)
        if not drained:
            return
        if self._leftover:
            combined = self._leftover + drained
        else:
            combined = drained
        # Maintain exact sample alignment (e.g. 4 bytes for 16-bit stereo)
        rem = len(combined) % self.frame_align
        if rem:
            combined = combined[:-rem]
        keep_bytes = max(0, max_keep_frames) * self.bytes_per_frame
        if keep_bytes == 0:
            self._leftover.clear()
        elif len(combined) > keep_bytes:
            self._leftover = bytearray(combined[-keep_bytes:])
        else:
            self._leftover = bytearray(combined)

    def _read_raw_frame_from_proc(self):
        if not self.proc or not self.proc.stdout or self._closed:
            return b""
        buf = bytearray()
        if self._leftover:
            take = min(len(self._leftover), self.bytes_per_frame)
            buf.extend(self._leftover[:take])
            del self._leftover[:take]
        while len(buf) < self.bytes_per_frame and not self._closed:
            try:
                chunk = self.proc.stdout.read(self.bytes_per_frame - len(buf))
            except Exception:
                break
            if not chunk:
                break
            buf.extend(chunk)
        if not buf:
            return b""
        if len(buf) < self.bytes_per_frame:
            buf.extend(b"\x00" * (self.bytes_per_frame - len(buf)))
        return bytes(buf)

    def _reader_loop(self):
        while not self._closed:
            chunk = self._read_raw_frame_from_proc()
            if not chunk:
                with self._q_cond:
                    self._q_eof = True
                    self._q_cond.notify_all()
                break
            with self._q_cond:
                self._frame_queue.append(chunk)
                self._q_cond.notify_all()

    def _read_exact_frame(self):
        if getattr(self, "_reader_thread", None) is not None and getattr(self, "_q_cond", None) is not None:
            deadline = time.monotonic() + 0.25
            with self._q_cond:
                while not self._frame_queue and not self._q_eof and not self._closed:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return bytes(self.bytes_per_frame)
                    self._q_cond.wait(timeout=remaining)
                if self._frame_queue:
                    return self._frame_queue.popleft()
                return b""
        return self._read_raw_frame_from_proc()

    async def recv(self):
        if self._closed:
            if MediaStreamError is not None:
                raise MediaStreamError("SubprocessAudioTrack stopped")
            raise RuntimeError("SubprocessAudioTrack stopped")
        if self._start is None:
            if getattr(self, "_q_cond", None) is not None:
                with self._q_cond:
                    self._frame_queue.clear()
            else:
                self._drain_stale_pipe_bytes(max_keep_frames=0)
            self._start = time.time()
            self._timestamp = 0
        else:
            self._timestamp += self.samples_per_frame
            wait = self._start + (self._timestamp / float(self.sample_rate)) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -0.12:
                # We fell behind real time; keep only the freshest live frame while keeping pts monotonic
                if getattr(self, "_q_cond", None) is not None:
                    with self._q_cond:
                        while len(self._frame_queue) > 1:
                            self._frame_queue.popleft()
                else:
                    self._drain_stale_pipe_bytes(max_keep_frames=1)
                self._start = time.time() - (self._timestamp / float(self.sample_rate))
        pts = self._timestamp
        time_base = Fraction(1, self.sample_rate)
        loop = asyncio.get_running_loop()
        raw_bytes = await loop.run_in_executor(None, self._read_exact_frame)
        if not raw_bytes:
            if not getattr(self, "_eof_logged", False) and not self._closed:
                self._eof_logged = True
                src_name = self.cmd_args[0] if getattr(self, "cmd_args", None) else "audio"
                print(f"[WebRTC Local Audio Warning] Capture source '{src_name}' returned EOF.")
            raw_bytes = bytes(self.bytes_per_frame)
        else:
            self._sent_count = getattr(self, "_sent_count", 0) + 1
            if self._sent_count == 1:
                src_name = self.cmd_args[0] if getattr(self, "cmd_args", None) else "audio"
                print(f"📤 [WebRTC Local Audio] First packet captured ({len(raw_bytes)} bytes via '{src_name}')")
        if not av:
            return None
        layout = "stereo" if self.channels == 2 else "mono"
        frame = av.AudioFrame(format="s16", layout=layout, samples=self.samples_per_frame)
        frame.sample_rate = self.sample_rate
        frame.planes[0].update(raw_bytes)
        frame.pts = pts
        frame.time_base = time_base
        return frame

    def stop(self):
        self._closed = True
        cond = getattr(self, "_q_cond", None)
        if cond is not None:
            with cond:
                cond.notify_all()
        if hasattr(super(), "stop"):
            super().stop()
        proc = self.proc
        self.proc = None
        if proc:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=0.6)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        rt = getattr(self, "_reader_thread", None)
        if rt is not None and rt.is_alive() and rt is not threading.current_thread():
            rt.join(timeout=0.2)
        if self._stderr_file:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None


def create_video_source_track(source_path):
    """
    Creates an aiortc VideoStreamTrack from a Linux source (e.g. /dev/video0 or media file).
    Returns None when omitted or unavailable so no fake video stream is transmitted.
    """
    if not source_path:
        return None

    if not AIORTC_AVAILABLE:
        print("[WebRTC] Warning: aiortc library is not installed.")
        return None

    source_str = str(source_path).strip()
    if source_str.startswith("/dev/"):
        v4l2_attempts = [
            {"video_size": "640x480", "framerate": "30", "input_format": "mjpeg"},
            {"video_size": "640x480", "framerate": "30"},
            {},
        ]
        last_err = None
        for opts in v4l2_attempts:
            try:
                print(f"[WebRTC Video] Accessing Linux V4L2 device: {source_str}" + (f" ({opts})" if opts else "") + "...")
                player = MediaPlayer(source_str, format="v4l2", options=opts) if opts else MediaPlayer(source_str, format="v4l2")
                if player.video is not None:
                    return player.video
                last_err = "no video track exposed"
            except Exception as e:
                last_err = e
        print(f"[WebRTC Video] Warning: V4L2 device '{source_str}' could not be opened ({last_err}). Not streaming video.")
        return None
    elif os.path.exists(source_str):
        try:
            print(f"[WebRTC Video] Playing media file: {source_str}")
            player = MediaPlayer(source_str)
            return player.video
        except Exception as e:
            print(f"[WebRTC Video] Warning: Error opening media file '{source_str}': {e}. Not streaming video.")
            return None
    else:
        print(f"[WebRTC Video] Warning: Video source '{source_str}' not found. Not streaming video.")
        return None


def create_audio_source_track(source_path):
    """
    Creates an aiortc AudioStreamTrack from a Linux audio source (e.g. pulse, default, hw:0,0, plughw:0,0, file).
    Returns None when omitted or unavailable so no fake audio stream is transmitted.
    """
    if not source_path:
        return None

    if not AIORTC_AVAILABLE:
        return None

    source_str = str(source_path).strip()
    if source_str == "pulse":
        pulse_env = os.environ.copy()
        pulse_env["PULSE_LATENCY_MSEC"] = "30"
        attempts = []
        if shutil.which("parec"):
            attempts.append(("parec", lambda: SubprocessAudioTrack(
                ["parec", "--raw", "--format=s16le", "--rate=48000", "--channels=2", "--latency-msec=30"],
                env=pulse_env
            )))
        if shutil.which("pw-record"):
            attempts.append(("pw-record", lambda: SubprocessAudioTrack(
                ["pw-record", "--raw", "--format=s16", "--rate=48000", "--channels=2", "--latency=30ms", "-"],
                env=pulse_env
            )))
        if MediaPlayer is not None:
            attempts.append(("MediaPlayer(pulse)", lambda: MediaPlayer("pulse", format="pulse").audio))
            attempts.append(("MediaPlayer(alsa:pulse)", lambda: MediaPlayer("pulse", format="alsa").audio))
            attempts.append(("MediaPlayer(alsa:default)", lambda: MediaPlayer("default", format="alsa").audio))
        last_err = None
        for label, opener in attempts:
            try:
                print(f"[WebRTC Audio] Opening Linux 'pulse' audio source via {label}...")
                track = opener()
                if track is not None:
                    return track
                last_err = "no audio track exposed"
            except Exception as e:
                last_err = e
                print(f"[WebRTC Audio] Backend {label} unavailable ({e}). Trying next...")
        print(f"[WebRTC Audio] Warning: Could not open audio device 'pulse' ({last_err}). Not streaming audio.")
        return None
    elif source_str in ["default", "/dev/dsp"] or source_str.startswith(("hw:", "plughw:")):
        last_err = None
        fmt = "alsa" if (source_str.startswith(("hw:", "plughw:")) or source_str == "default") else None
        if MediaPlayer is not None:
            try:
                print(f"[WebRTC Audio] Opening Linux audio source '{source_str}' (format={fmt})...")
                player = MediaPlayer(source_str, format=fmt)
                if player.audio is not None:
                    return player.audio
                last_err = "no audio track exposed"
            except Exception as e:
                last_err = e
                print(f"[WebRTC Audio] MediaPlayer('{source_str}', format={fmt}) failed ({e}).")
        if fmt == "alsa" and shutil.which("arecord"):
            try:
                print(f"[WebRTC Audio] Opening ALSA source '{source_str}' via arecord...")
                return SubprocessAudioTrack(
                    ["arecord", "-q", "-D", source_str, "-f", "S16_LE", "-r", "48000", "-c", "2", "--buffer-time=40000", "--period-time=10000", "-t", "raw", "-"]
                )
            except Exception as e:
                last_err = e
        print(f"[WebRTC Audio] Warning: Could not open audio device '{source_str}' ({last_err}). Not streaming audio.")
        return None
    elif os.path.exists(source_str):
        try:
            print(f"[WebRTC Audio] Playing audio file: {source_str}")
            player = MediaPlayer(source_str)
            return player.audio
        except Exception as e:
            print(f"[WebRTC Audio] Warning: Error opening audio file '{source_str}': {e}. Not streaming audio.")
            return None
    else:
        print(f"[WebRTC Audio] Warning: Audio source '{source_str}' not found. Not streaming audio.")
        return None


class CallGui(threading.Thread):
    """
    Tkinter-based Video/Audio call display window.
    Strictly read-only with NO user input or action buttons.
    Call hangup and muting are managed entirely by the mobile app.
    """
    def __init__(self, peer_name="Mobile Contact", is_video=True, on_close=None):
        super().__init__(daemon=True)
        self.peer_name = peer_name
        self.is_video = is_video
        self.on_close = on_close
        self.frame_queue = queue.Queue(maxsize=10)
        self.local_frame_queue = queue.Queue(maxsize=4)
        self.running = True
        self.has_display = False
        self.start_time = time.time()
        self.root = None
        self.canvas = None
        self.status_lbl = None
        self.timer_lbl = None
        self.audio_viz_lbl = None
        self.photo_img = None
        self.local_photo_img = None
        self._has_remote_frame = False
        self.wave_counter = 0

    def run(self):
        if not self.running:
            return
        try:
            import tkinter as tk
            from PIL import ImageTk

            self.root = tk.Tk()
            self.has_display = True
            self.root.title(f"Whisker Call • {self.peer_name}")
            self.root.geometry("480x720")
            self.root.minsize(360, 480)
            self.root.configure(bg="#0b0f19")
            self.root.resizable(True, True)

            # Handle user closing the window
            def handle_window_close():
                if self.on_close:
                    try:
                        self.on_close()
                    except Exception:
                        pass
                self.close()

            self.root.protocol("WM_DELETE_WINDOW", handle_window_close)

            # Header frame
            header = tk.Frame(self.root, bg="#0e1726", height=50)
            header.pack(fill="x", side="top")

            live_dot = tk.Label(header, text="●", fg="#10b981", bg="#0e1726", font=("Helvetica", 14, "bold"))
            live_dot.pack(side="left", padx=(16, 6), pady=12)

            title_text = f"LIVE CALL: {self.peer_name}"
            self.status_lbl = tk.Label(header, text=title_text, fg="#f8fafc", bg="#0e1726", font=("Helvetica", 11, "bold"))
            self.status_lbl.pack(side="left", pady=12)

            self.timer_lbl = tk.Label(header, text="00:00", fg="#06b6d4", bg="#0e1726", font=("Helvetica", 11, "bold"))
            self.timer_lbl.pack(side="right", padx=16, pady=12)

            # Video / Media Canvas
            self.canvas = tk.Canvas(self.root, width=480, height=630, bg="#030712", highlightthickness=0)
            self.canvas.pack(fill="both", expand=True)

            # Draw initial placeholder
            self._draw_placeholder()

            # Footer frame (Explaining mobile remote management, strictly NO buttons)
            footer = tk.Frame(self.root, bg="#0e1726", height=40)
            footer.pack(fill="x", side="bottom")

            footer_lbl = tk.Label(
                footer,
                text="📱 Call controls, muting, and hangup are remotely managed by the Mobile App",
                fg="#64748b",
                bg="#0e1726",
                font=("Helvetica", 9, "italic")
            )
            footer_lbl.pack(pady=10)

            # Schedule queue polling loop
            self.root.after(33, self._gui_update_loop)
            self.root.mainloop()

        except Exception as e:
            self.has_display = False
            print(f"[Whisker Call GUI] Display note: Graphical window could not be initialized ({e}). Running in stream mode.")

    def _draw_placeholder(self):
        if not self.canvas:
            return
        cw = max(self.canvas.winfo_width(), 480)
        ch = max(self.canvas.winfo_height(), 630)
        cx, cy = cw // 2, ch // 2
        self.canvas.delete("all")
        self.canvas.create_rectangle(0, 0, cw, ch, fill="#030712", tags="placeholder")
        self.canvas.create_oval(cx - 50, cy - 80, cx + 50, cy + 20, fill="#1e293b", outline="#06b6d4", width=2, tags="placeholder")
        self.canvas.create_text(cx, cy - 30, text="📹" if self.is_video else "📞", font=("Helvetica", 36), tags="placeholder")
        self.canvas.create_text(cx, cy + 50, text=f"Connected with {self.peer_name}", fill="#f8fafc", font=("Helvetica", 14, "bold"), tags="placeholder")
        self.canvas.create_text(cx, cy + 85, text="WebRTC P2P Media Stream Connected", fill="#06b6d4", font=("Helvetica", 10), tags="placeholder")

    def _gui_update_loop(self):
        if not self.running or not self.root:
            if self.root:
                try:
                    self.root.destroy()
                except Exception:
                    pass
            return

        # Update duration timer
        elapsed = int(time.time() - self.start_time)
        mins = elapsed // 60
        secs = elapsed % 60
        if self.timer_lbl:
            self.timer_lbl.config(text=f"{mins:02d}:{secs:02d}")

        # Check for new incoming video frames
        from PIL import ImageTk
        latest_img = None
        while not self.frame_queue.empty():
            try:
                latest_img = self.frame_queue.get_nowait()
            except queue.Empty:
                break

        # Check for new local PiP video frames
        latest_local_img = None
        while not self.local_frame_queue.empty():
            try:
                latest_local_img = self.local_frame_queue.get_nowait()
            except queue.Empty:
                break

        if latest_img and self.canvas:
            try:
                cw = self.canvas.winfo_width()
                ch = self.canvas.winfo_height()
                if cw < 50 or ch < 50:
                    cw = 480
                    ch = 630

                # Calculate aspect-ratio-preserving dimensions (fit within canvas, never stretch/squash)
                img_w, img_h = latest_img.size
                scale = min(cw / img_w, ch / img_h)
                new_w = max(1, int(img_w * scale))
                new_h = max(1, int(img_h * scale))

                resized = latest_img.resize((new_w, new_h), Image.Resampling.BILINEAR)
                self.photo_img = ImageTk.PhotoImage(resized)

                offset_x = (cw - new_w) // 2
                offset_y = (ch - new_h) // 2

                self.canvas.delete("remote_video")
                self.canvas.delete("placeholder")
                self.canvas.create_image(offset_x, offset_y, image=self.photo_img, anchor="nw", tags="remote_video")
                self.canvas.tag_raise("pip")
                self._has_remote_frame = True
            except Exception:
                pass
        elif not self.is_video and self.canvas:
            # Render animated audio waveform
            cw = max(self.canvas.winfo_width(), 480)
            ch = max(self.canvas.winfo_height(), 630)
            cx, cy = cw // 2, (ch // 2) + 120
            self.wave_counter += 1
            self.canvas.delete("wave")
            for i in range(-10, 11):
                x = cx + (i * 18)
                h = int(abs(math.sin((self.wave_counter * 0.15) + (i * 0.4))) * 35) + 6
                self.canvas.create_line(x, cy - h, x, cy + h, fill="#06b6d4", width=4, tags="wave")

        if latest_local_img and self.canvas:
            try:
                cw = self.canvas.winfo_width()
                ch = self.canvas.winfo_height()
                if cw < 50 or ch < 50:
                    cw = 480
                    ch = 630
                pip_max_w = max(108, min(168, cw // 4))
                pip_max_h = max(84, min(140, ch // 4))
                lw, lh = latest_local_img.size
                scale = min(pip_max_w / lw, pip_max_h / lh)
                pw = max(1, int(lw * scale))
                ph = max(1, int(lh * scale))
                pip_resized = latest_local_img.resize((pw, ph), Image.Resampling.BILINEAR)
                self.local_photo_img = ImageTk.PhotoImage(pip_resized)
                margin = 14
                px = cw - pw - margin
                py = ch - ph - margin
                self.canvas.delete("pip")
                self.canvas.create_rectangle(px - 2, py - 2, px + pw + 2, py + ph + 2, fill="#0f172a", outline="#38bdf8", width=1, tags="pip")
                self.canvas.create_image(px, py, image=self.local_photo_img, anchor="nw", tags="pip")
                self.canvas.tag_raise("pip")
            except Exception:
                pass

        self.root.after(33, self._gui_update_loop)

    def update_frame(self, pil_image):
        if not self.running:
            return
        try:
            if self.frame_queue.full():
                try:
                    self.frame_queue.get_nowait()
                except queue.Empty:
                    pass
            self.frame_queue.put_nowait(pil_image)
        except Exception:
            pass

    def update_local_frame(self, pil_image):
        if not self.running:
            return
        try:
            if self.local_frame_queue.full():
                try:
                    self.local_frame_queue.get_nowait()
                except queue.Empty:
                    pass
            self.local_frame_queue.put_nowait(pil_image)
        except Exception:
            pass

    def close(self):
        self.running = False
        if self.root:
            try:
                self.root.after(0, self.root.destroy)
            except Exception:
                pass


class WhiskerWebRTCSession:
    """
    Unified WebRTC Calling Engine for Outgoing & Incoming Calls.
    A call is always both audio and video.
    If headless or if save_streams is set, audio+video is written to disk as <caller>.<callee>.<unixepoch>.mp4.
    """
    def __init__(self, server_url, client_uuid, client_token, client_name="Whisker CLI", host_uuid=None, host_name="Host", call_id=None, save_streams=False, on_hangup=None):
        self.server_url = server_url.rstrip("/")
        self.client_uuid = client_uuid
        self.client_token = client_token
        self.client_name = client_name
        self.host_uuid = host_uuid or ""
        self.host_name = host_name or "Host"
        self.call_id = call_id or f"call_{int(time.time()*1000)}_{random.randint(1000,9999)}"
        self.save_streams = save_streams
        self.on_hangup = on_hangup
        self.is_headless = is_headless_environment()
        self.should_record = self.save_streams or self.is_headless
        self.recorder = None
        self.recording_filename = None
        self.pc = None
        self.gui = None
        self.is_active = False
        self.loop = None
        self.tasks = []
        self.pending_candidates = []
        self._raw_pending_candidates = []
        self._local_tracks = []
        self.audio_proc = None
        self.audio_resampler = None
        self._audio_player_cmd = None
        self._audio_stderr_file = None
        self._failed_audio_players = set()
        self._audio_no_player_warned = False
        self._audio_write_error_logged = False
        self._remote_tracks_count = 0
        self._ended_remote_tracks_count = 0
        self._disconnected_check_task = None
        self._hangup_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._async_stop_event = None
        self._negotiation_lock = None
        self._cleanup_started = False
        self._cleanup_done = False
        self._using_lifecycle_runner = False
        self._offer_sent = False
        self._offer_sent_at = 0.0

    def _asyncio_exception_handler(self, loop, context):
        exc = context.get("exception")
        msg = str(context.get("message", ""))
        if not self.is_active or self._cleanup_started or self._stop_event.is_set():
            if exc is not None:
                exc_name = type(exc).__name__
                exc_str = str(exc)
                if (
                    exc_name in ("InvalidStateError", "CancelledError", "ConnectionError", "BrokenPipeError", "OSError")
                    or "RTCIceTransport is closed" in exc_str
                    or "NoneType" in exc_str
                ):
                    return
            if "Transaction.__retry" in msg or "Task exception was never retrieved" in msg:
                return
        loop.default_exception_handler(context)

    def _ensure_loop_primitives(self, loop=None):
        target_loop = loop or asyncio.get_running_loop()
        self.loop = target_loop
        try:
            target_loop.set_exception_handler(self._asyncio_exception_handler)
        except Exception:
            pass
        if self._async_stop_event is None:
            self._async_stop_event = asyncio.Event()
        if self._negotiation_lock is None:
            self._negotiation_lock = asyncio.Lock()
        if self._stop_event.is_set():
            self._async_stop_event.set()

    async def wait_until_stopped(self):
        self._ensure_loop_primitives()
        while self.is_active and not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._async_stop_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

    def submit_ice_candidate(self, candidate_data):
        if not candidate_data or self._stop_event.is_set() or self._cleanup_started:
            return
        if self.is_active and self.loop and self.loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    self.handle_remote_ice_candidate(candidate_data),
                    self.loop
                )
                return
            except Exception:
                pass
        self._raw_pending_candidates.append(candidate_data)

    def _build_audio_player_args(self, player_cmd):
        if player_cmd == 'paplay':
            return ['paplay', '--raw', '--format=s16le', '--rate=48000', '--channels=2', '--latency-msec=40']
        if player_cmd == 'pw-play':
            return ['pw-play', '--raw', '--format=s16', '--rate=48000', '--channels=2', '--latency=40ms', '-']
        if player_cmd == 'ffplay':
            return [
                'ffplay', '-nodisp', '-loglevel', 'error', '-nostats',
                '-fflags', 'nobuffer', '-flags', 'low_delay',
                '-analyzeduration', '0', '-probesize', '32',
                '-f', 's16le', '-ar', '48000', '-ac', '2', '-i', 'pipe:0'
            ]
        if player_cmd == 'aplay':
            return ['aplay', '-q', '-f', 'S16_LE', '-r', '48000', '-c', '2', '--buffer-time=60000', '--period-time=15000', '-']
        return None

    def _read_and_close_audio_stderr(self, stderr_file=None):
        f = stderr_file if stderr_file is not None else self._audio_stderr_file
        if stderr_file is None:
            self._audio_stderr_file = None
        if not f:
            return ""
        msg = ""
        try:
            f.flush()
            f.seek(0)
            msg = f.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        try:
            f.close()
        except Exception:
            pass
        return msg[:240]

    def _stop_audio_player(self):
        proc = self.audio_proc
        self.audio_proc = None
        stderr_file = self._audio_stderr_file
        self._audio_stderr_file = None
        self._audio_player_cmd = None
        if proc:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return self._read_and_close_audio_stderr(stderr_file)

    def _start_audio_player(self):
        if self.audio_proc:
            if self.audio_proc.poll() is None:
                return True
            failed_cmd = self._audio_player_cmd
            err_msg = self._stop_audio_player()
            if failed_cmd:
                self._failed_audio_players.add(failed_cmd)
                detail = f" ({err_msg})" if err_msg else ""
                print(f"[WebRTC Audio] Playback backend '{failed_cmd}' exited early{detail}. Trying fallback...")

        candidates = ['paplay', 'pw-play', 'ffplay', 'aplay']
        for cmd in candidates:
            if cmd in self._failed_audio_players or not shutil.which(cmd):
                continue
            args = self._build_audio_player_args(cmd)
            if not args:
                continue
            stderr_file = None
            proc = None
            try:
                stderr_file = tempfile.TemporaryFile()
                player_env = os.environ.copy()
                if cmd in ('paplay', 'pw-play'):
                    player_env['PULSE_LATENCY_MSEC'] = '40'
                proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr_file, bufsize=0, env=player_env)
                time.sleep(0.08)
                rc = proc.poll()
                if rc is not None:
                    err_msg = self._read_and_close_audio_stderr(stderr_file)
                    stderr_file = None
                    detail = f" ({err_msg})" if err_msg else ""
                    print(f"[WebRTC Audio] Playback backend '{cmd}' failed to start (exit={rc}){detail}. Trying next...")
                    self._failed_audio_players.add(cmd)
                    continue
                self.audio_proc = proc
                self._audio_player_cmd = cmd
                self._audio_stderr_file = stderr_file
                self._audio_write_error_logged = False
                if av:
                    try:
                        self.audio_resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)
                    except Exception as re_err:
                        self.audio_resampler = None
                        print(f"[WebRTC Audio] Warning: Could not create audio resampler ({re_err}).")
                print(f"🔊 [WebRTC Audio] Speaker playback initialized via '{cmd}'.")
                return True
            except Exception as e:
                if stderr_file:
                    try:
                        stderr_file.close()
                    except Exception:
                        pass
                if proc:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                print(f"[WebRTC Audio] Could not launch '{cmd}' ({e}). Trying next...")
                self._failed_audio_players.add(cmd)

        if not self._audio_no_player_warned:
            self._audio_no_player_warned = True
            print("[WebRTC Audio] Warning: No working audio playback backend found (tried paplay, pw-play, ffplay, aplay).")
        return False

    def _frame_to_pcm_s16_stereo(self, frame):
        chunks = []
        if self.audio_resampler:
            resampled = self.audio_resampler.resample(frame)
            if resampled is None:
                return chunks
            if not isinstance(resampled, (list, tuple)):
                resampled = [resampled]
            for rf in resampled:
                if hasattr(rf, 'planes') and len(rf.planes) > 0:
                    plane = rf.planes[0]
                    raw = plane.to_bytes() if hasattr(plane, 'to_bytes') else bytes(plane)
                    samples = getattr(rf, 'samples', 0) or 0
                    expected = samples * 4
                    if expected > 0 and len(raw) > expected:
                        raw = raw[:expected]
                    if raw:
                        chunks.append(raw)
        elif hasattr(frame, 'planes') and len(frame.planes) > 0:
            plane = frame.planes[0]
            raw = plane.to_bytes() if hasattr(plane, 'to_bytes') else bytes(plane)
            if raw:
                chunks.append(raw)
        return chunks

    def _write_audio_frame(self, frame):
        if not self.audio_proc or not self.audio_proc.stdin or self.audio_proc.poll() is not None:
            if not self._start_audio_player():
                return
        try:
            chunks = self._frame_to_pcm_s16_stereo(frame)
            if not chunks:
                return
            for chunk in chunks:
                self.audio_proc.stdin.write(chunk)
            self.audio_proc.stdin.flush()
        except Exception as e:
            failed_cmd = self._audio_player_cmd
            err_msg = self._stop_audio_player()
            if failed_cmd:
                self._failed_audio_players.add(failed_cmd)
            if not self._audio_write_error_logged:
                self._audio_write_error_logged = True
                detail = f" | stderr: {err_msg}" if err_msg else ""
                print(f"[WebRTC Audio] Playback write failed on '{failed_cmd}' ({e}){detail}.")
            self._start_audio_player()

    def _post_json(self, endpoint, payload):
        req_data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.server_url}{endpoint}",
            data=req_data,
            headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[WebRTC Signaling Error] {endpoint}: {e}")
            return None

    def send_ice_candidate(self, candidate):
        if not candidate:
            return
        candidate_dict = {
            "candidate": candidate.candidate,
            "sdpMid": candidate.sdpMid,
            "sdpMLineIndex": candidate.sdpMLineIndex
        }
        payload = {
            "action": "signal",
            "event": "signal",
            "type": "webrtc_ice_candidate",
            "uuid": self.client_uuid,
            "token": self.client_token,
            "host_uuid": self.host_uuid,
            "call_id": self.call_id,
            "candidate": candidate_dict
        }
        self._post_json("/api/host", payload)

    async def _check_disconnected_timeout(self):
        try:
            await asyncio.sleep(2.0)
            if self.is_active and self.pc:
                conn_st = getattr(self.pc, "connectionState", "unknown")
                ice_st = getattr(self.pc, "iceConnectionState", "unknown")
                if conn_st in ["disconnected", "failed", "closed"] or ice_st in ["disconnected", "failed", "closed"]:
                    print(f"📴 [WebRTC Peer Disconnected] Remote connection closed.")
                    self.hangup(notify_server=False)
        except Exception:
            pass
        finally:
            self._disconnected_check_task = None

    async def _handle_remote_track(self, track):
        print(f"[WebRTC Media] Remote track connected: {track.kind.upper()}")
        self._remote_tracks_count += 1
        frame_counter = 0
        try:
            while self.is_active:
                frame = await track.recv()
                frame_counter += 1
                if track.kind == "video":
                    # Convert to PIL image and send to GUI
                    if hasattr(frame, 'to_image'):
                        pil_img = frame.to_image()
                        if self.gui:
                            self.gui.update_frame(pil_img)
                    if frame_counter == 1 or frame_counter % 90 == 0:
                        print(f"📹 [WebRTC Video] Frame {frame_counter} received ({frame.width}x{frame.height})")
                elif track.kind == "audio":
                    if frame_counter == 1:
                        # Start playback lazily on the first actual packet so PipeWire/Pulse doesn't accumulate pre-DTLS buffer
                        await asyncio.to_thread(self._start_audio_player)
                    self._write_audio_frame(frame)
                    if frame_counter == 1:
                        fmt_name = getattr(getattr(frame, 'format', None), 'name', 'unknown')
                        layout_name = getattr(getattr(frame, 'layout', None), 'name', 'unknown')
                        rate = getattr(frame, 'sample_rate', 'unknown')
                        print(f"🎙️ [WebRTC Audio] First audio packet received ({fmt_name}, {layout_name}, {rate}Hz, {frame.samples} samples)")
                    elif frame_counter % 150 == 0:
                        print(f"🎙️ [WebRTC Audio] Audio packets active (Samples: {frame.samples})")
        except Exception as e:
            if self.is_active and not self._stop_event.is_set() and type(e).__name__ not in ("MediaStreamError", "CancelledError"):
                print(f"[WebRTC Media Warning] Track '{track.kind}' interrupted: {type(e).__name__}: {e}")
        finally:
            print(f"[WebRTC Media] Remote track '{track.kind}' ended.")
            self._ended_remote_tracks_count += 1
            if self.is_active and self._remote_tracks_count > 0 and self._ended_remote_tracks_count >= self._remote_tracks_count:
                self.hangup(notify_server=False)

    def _setup_peer_connection(self, video_source=None, audio_source=None, is_caller=True):
        _ensure_aiortc_warning_logging()
        config = RTCConfiguration(
            iceServers=[
                RTCIceServer(urls=["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"])
            ]
        )
        self.pc = RTCPeerConnection(configuration=config)

        self._has_local_video = False
        self._has_local_audio = False

        # Video Track: only send when an explicit video source is provided and opens cleanly.
        # Otherwise negotiate recvonly so we still receive remote video without streaming fake frames.
        v_track = create_video_source_track(video_source) if video_source else None
        if v_track:
            self._has_local_video = True
            def _on_local_preview(pil_img):
                if self.gui:
                    self.gui.update_local_frame(pil_img)
            wrapped_v_track = LocalPreviewVideoTrack(v_track, on_frame=_on_local_preview)
            self._local_tracks.append(wrapped_v_track)
            self.pc.addTrack(wrapped_v_track)
            print(f"[WebRTC Video Track] Streaming video from ({video_source}).")
        else:
            if is_caller and hasattr(self.pc, "addTransceiver"):
                self.pc.addTransceiver("video", direction="recvonly")
            print("[WebRTC Video Track] No -v source specified; video set to receive-only.")

        # Audio Track: only send when an explicit audio source is provided and opens cleanly.
        a_track = create_audio_source_track(audio_source) if audio_source else None
        if a_track:
            self._has_local_audio = True
            self._local_tracks.append(a_track)
            self.pc.addTrack(a_track)
            print(f"[WebRTC Audio Track] Streaming audio from ({audio_source}).")
        else:
            if is_caller and hasattr(self.pc, "addTransceiver"):
                self.pc.addTransceiver("audio", direction="recvonly")
            print("[WebRTC Audio Track] No -a source specified; audio set to receive-only.")

        @self.pc.on("icecandidate")
        def on_icecandidate(candidate):
            if candidate and self.is_active:
                self.send_ice_candidate(candidate)

        @self.pc.on("track")
        def on_track(track):
            if not self.is_active:
                return
            if self.should_record and self.recorder:
                self.recorder.add_track(track)
                rec_task = asyncio.create_task(self.recorder.start())
                self.tasks.append(rec_task)
            task = asyncio.create_task(self._handle_remote_track(track))
            self.tasks.append(task)

        @self.pc.on("iceconnectionstatechange")
        def on_iceconnectionstatechange():
            if self.pc and self.is_active:
                state = getattr(self.pc, "iceConnectionState", "unknown")
                print(f"⚡ [WebRTC ICE] ICE Connection state: {state.upper()}")
                if state in ["failed", "closed"]:
                    self.hangup(notify_server=False)
                elif state == "disconnected":
                    if not self._disconnected_check_task and self.loop and self.loop.is_running():
                        self._disconnected_check_task = asyncio.create_task(self._check_disconnected_timeout())

        @self.pc.on("connectionstatechange")
        def on_connectionstatechange():
            if self.pc and self.is_active:
                state = getattr(self.pc, "connectionState", "unknown")
                print(f"⚡ [WebRTC State] Connection state: {state.upper()}")
                if state in ["failed", "closed"]:
                    self.hangup(notify_server=False)
                elif state == "disconnected":
                    if not self._disconnected_check_task and self.loop and self.loop.is_running():
                        self._disconnected_check_task = asyncio.create_task(self._check_disconnected_timeout())

    async def start_outgoing_call(self, video_source=None, audio_source=None):
        """
        Initiates outgoing WebRTC call with SDP offer.
        A call is always both audio and video.
        """
        if not AIORTC_AVAILABLE:
            print("Error: aiortc is required for WebRTC calls. Please install with 'pip install aiortc pillow av'.")
            return False

        self.is_active = True
        self._ensure_loop_primitives()
        if self._stop_event.is_set():
            self.is_active = False
            return False

        # Filename convention: <caller>.<callee>.<unixepoch>.mp4
        self.recording_filename = generate_call_recording_filename(self.client_name, self.host_name)
        if self.should_record:
            self.recorder = WhiskerStreamRecorder(self.recording_filename)
            mode_desc = "Headless environment" if self.is_headless else "--save-streams parameter"
            print(f"💾 [Stream Recording] Target file: '{self.recording_filename}' (Reason: {mode_desc})")

        self._setup_peer_connection(video_source=video_source, audio_source=audio_source, is_caller=True)

        # Start Tkinter GUI window (handles headless environments gracefully)
        self.gui = CallGui(peer_name=self.host_name, is_video=True, on_close=lambda: self.hangup(notify_server=True))
        self.gui.start()

        # Create SDP offer under negotiation lock so teardown doesn't race with signaling
        async with self._negotiation_lock:
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False
            offer = await self.pc.createOffer()
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False
            await self.pc.setLocalDescription(offer)
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False
            local_sdp = self.pc.localDescription.sdp

        # Send call offer to server - video is always True for full A/V negotiation
        payload = {
            "action": "call",
            "event": "call",
            "uuid": self.client_uuid,
            "token": self.client_token,
            "name": self.client_name,
            "call_id": self.call_id,
            "video": True,
            "host_uuid": self.host_uuid,
            "sdp": local_sdp
        }
        print(f"📞 [WebRTC Calling] Initiating Audio+Video call to '{self.host_name}' (Call ID: {self.call_id})...")
        self._offer_sent = True
        self._offer_sent_at = time.monotonic()
        res = self._post_json("/api/host", payload)
        if not res or res.get("error"):
            self._offer_sent = False
            if res and res.get("error"):
                print(f"❌ Call error: {res['error']}")
                self.hangup(notify_server=False)
                return False
        if res and res.get("call_id"):
            self.call_id = res["call_id"]

        return True

    async def accept_incoming_call(self, offer_sdp, peer_name="Mobile Host", is_video=True, video_source=None, audio_source=None, call_id=None):
        """
        Answers an incoming WebRTC call from mobile app with SDP answer.
        A call is always answered with both audio and video.
        """
        if not AIORTC_AVAILABLE:
            print("Error: aiortc is required for WebRTC calls.")
            return False

        self.is_active = True
        self._ensure_loop_primitives()
        if self._stop_event.is_set():
            self.is_active = False
            return False

        self.host_name = peer_name
        if call_id:
            self.call_id = call_id

        # Filename convention for incoming call: <caller>.<callee>.<unixepoch>.mp4
        self.recording_filename = generate_call_recording_filename(self.host_name, self.client_name)
        if self.should_record:
            self.recorder = WhiskerStreamRecorder(self.recording_filename)
            mode_desc = "Headless environment" if self.is_headless else "--save-streams parameter"
            print(f"💾 [Stream Recording] Target file: '{self.recording_filename}' (Reason: {mode_desc})")

        if self._stop_event.is_set() or not self.is_active:
            return False

        self._setup_peer_connection(video_source=video_source, audio_source=audio_source, is_caller=False)
        if self._stop_event.is_set() or not self.is_active:
            return False

        # Start Tkinter GUI window
        self.gui = CallGui(peer_name=self.host_name, is_video=True, on_close=lambda: self.hangup(notify_server=True))
        self.gui.start()

        async with self._negotiation_lock:
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False

            print(f"📞 [WebRTC Offer] Received offer from '{self.host_name}' ({_summarize_sdp(offer_sdp)})")

            # Set remote offer SDP
            remote_desc = RTCSessionDescription(sdp=offer_sdp, type="offer")
            await self.pc.setRemoteDescription(remote_desc)
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False

            # Ensure transceivers without local send tracks are explicitly recvonly
            if hasattr(self.pc, "getTransceivers"):
                for transceiver in self.pc.getTransceivers():
                    if transceiver.kind == "video" and not getattr(self, "_has_local_video", False):
                        transceiver.direction = "recvonly"
                    elif transceiver.kind == "audio" and not getattr(self, "_has_local_audio", False):
                        transceiver.direction = "recvonly"

            # Create and set local answer SDP BEFORE flushing queued trickle ICE candidates
            answer = await self.pc.createAnswer()
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False

            # Prefer DTLS server role (a=setup:passive) when offer allows actpass:
            # Matches CLI->Mobile role split and avoids aiortc DTLS client handshake stalls against Chrome Android.
            force_passive = ("a=setup:actpass" in (offer_sdp or "")) and ("a=setup:active" in (answer.sdp or ""))
            if force_passive:
                answer = RTCSessionDescription(
                    sdp=answer.sdp.replace("a=setup:active", "a=setup:passive"),
                    type="answer"
                )
                if hasattr(self.pc, "getTransceivers"):
                    for tr in self.pc.getTransceivers():
                        d_tr = getattr(getattr(tr, "receiver", None), "transport", None)
                        if d_tr is not None and hasattr(d_tr, "_set_role") and getattr(d_tr, "state", None) == "new":
                            try:
                                d_tr._set_role("server")
                            except Exception:
                                pass

            await self.pc.setLocalDescription(answer)
            if not self.is_active or not self.pc or self._stop_event.is_set():
                return False

            local_sdp = self.pc.localDescription.sdp
            if force_passive and hasattr(self.pc, "getTransceivers"):
                all_server = True
                for tr in self.pc.getTransceivers():
                    d_tr = getattr(getattr(tr, "receiver", None), "transport", None)
                    if d_tr is not None:
                        if getattr(d_tr, "_role", None) != "server" and hasattr(d_tr, "_set_role") and getattr(d_tr, "state", None) == "new":
                            try:
                                d_tr._set_role("server")
                            except Exception:
                                pass
                        if getattr(d_tr, "_role", None) != "server":
                            all_server = False
                if all_server and "a=setup:active" in (local_sdp or ""):
                    local_sdp = local_sdp.replace("a=setup:active", "a=setup:passive")

            # Flush any queued trickle ICE candidates now that both descriptions are set
            flushed_count = 0
            while self._raw_pending_candidates:
                raw_c = self._raw_pending_candidates.pop(0)
                await self.handle_remote_ice_candidate(raw_c)
                flushed_count += 1
            while self.pending_candidates:
                c = self.pending_candidates.pop(0)
                try:
                    await self.pc.addIceCandidate(c)
                    flushed_count += 1
                except Exception as e:
                    print(f"[WebRTC ICE Warning] Failed to flush queued candidate: {e}")
            if flushed_count:
                print(f"⚡ [WebRTC ICE] Flushed {flushed_count} queued remote candidate(s).")

        # Send answer to server via /api/host
        payload = {
            "action": "signal",
            "event": "signal",
            "type": "webrtc_call_answer",
            "uuid": self.client_uuid,
            "token": self.client_token,
            "host_uuid": self.host_uuid,
            "call_id": self.call_id,
            "sdp": local_sdp
        }
        print(f"📞 [WebRTC Answer] Answering Audio+Video call from '{self.host_name}' (Call ID: {self.call_id}, host_uuid: {self.host_uuid or 'auto'}, {_summarize_sdp(local_sdp)})...")
        res = self._post_json("/api/host", payload)
        if res and res.get("error"):
            print(f"❌ [WebRTC Answer Error] Server rejected answer: {res['error']}")
            return False
        return True

    async def run_incoming_call(self, offer_sdp, peer_name="Mobile Host", is_video=True, video_source=None, audio_source=None, call_id=None):
        """Lifecycle runner for an incoming WebRTC call on a dedicated event loop."""
        self._using_lifecycle_runner = True
        self.is_active = True
        self._ensure_loop_primitives()
        try:
            accepted = await self.accept_incoming_call(
                offer_sdp=offer_sdp,
                peer_name=peer_name,
                is_video=is_video,
                video_source=video_source,
                audio_source=audio_source,
                call_id=call_id
            )
            if accepted and self.is_active and not self._stop_event.is_set():
                await self.wait_until_stopped()
        except Exception as e:
            if self.is_active and not self._stop_event.is_set():
                print(f"[WebRTC Call Error] {e}")
        finally:
            await self.async_cleanup()

    async def handle_remote_answer(self, answer_sdp):
        if not self.pc or not self.is_active:
            return
        self._ensure_loop_primitives()
        async with self._negotiation_lock:
            if not self.pc or not self.is_active:
                return
            remote_desc = RTCSessionDescription(sdp=answer_sdp, type="answer")
            await self.pc.setRemoteDescription(remote_desc)
            print(f"✅ [WebRTC Connected] Call established with '{self.host_name}'.")

            # Flush any queued candidates
            while self._raw_pending_candidates:
                raw_c = self._raw_pending_candidates.pop(0)
                await self.handle_remote_ice_candidate(raw_c)
            while self.pending_candidates:
                c = self.pending_candidates.pop(0)
                try:
                    await self.pc.addIceCandidate(c)
                except Exception:
                    pass

    async def handle_remote_ice_candidate(self, candidate_data):
        if not candidate_data or self._stop_event.is_set() or self._cleanup_started:
            return
        try:
            cand = candidate_data
            if isinstance(cand, str):
                cand = json.loads(cand)

            cand_str = (cand.get("candidate") or "").strip()
            sdp_mid = cand.get("sdpMid")
            sdp_mline_index = cand.get("sdpMLineIndex")
            if cand_str.startswith("a="):
                cand_str = cand_str[2:].strip()
            if cand_str.startswith("candidate:"):
                cand_str = cand_str[len("candidate:"):].strip()
            if not cand_str:
                return

            from aiortc.sdp import candidate_from_sdp
            ice_cand = candidate_from_sdp(cand_str)
            ice_cand.sdpMid = sdp_mid
            ice_cand.sdpMLineIndex = sdp_mline_index

            if self.pc and self.pc.remoteDescription:
                await self.pc.addIceCandidate(ice_cand)
            else:
                self.pending_candidates.append(ice_cand)
        except Exception as e:
            if self.is_active and not self._stop_event.is_set():
                print(f"[WebRTC ICE Warning] Failed to process remote candidate: {e}")

    async def async_cleanup(self):
        if self._cleanup_done:
            return
        self._cleanup_started = True
        self.is_active = False
        self._stop_event.set()
        current_loop = asyncio.get_running_loop()

        if self._disconnected_check_task and not self._disconnected_check_task.done():
            self._disconnected_check_task.cancel()
            try:
                await self._disconnected_check_task
            except Exception:
                pass
            self._disconnected_check_task = None

        for task in list(self.tasks):
            if not task.done():
                try:
                    task.cancel()
                except (RecursionError, Exception):
                    pass
        if self.tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*self.tasks, return_exceptions=True), timeout=1.0)
            except (RecursionError, Exception):
                pass
            self.tasks.clear()

        if self.recorder and (self.recorder.is_recording or self.recorder.started):
            rec_to_stop = self.recorder
            self.recorder = None
            try:
                await asyncio.wait_for(rec_to_stop.stop(), timeout=1.5)
            except Exception:
                pass

        for tr in list(self._local_tracks):
            try:
                tr.stop()
            except Exception:
                pass
        self._local_tracks.clear()

        if self.audio_proc or self._audio_stderr_file:
            self._stop_audio_player()

        pc_to_close = self.pc
        self.pc = None
        if pc_to_close is not None:
            lock = self._negotiation_lock
            if lock is not None:
                async with lock:
                    try:
                        await asyncio.wait_for(pc_to_close.close(), timeout=1.5)
                    except (RecursionError, Exception):
                        pass
            else:
                try:
                    await asyncio.wait_for(pc_to_close.close(), timeout=1.5)
                except (RecursionError, Exception):
                    pass

        # Allow any in-flight aiortc/aioice callbacks (e.g., __connect / transport connection_lost)
        # to finish cleanly while this event loop and its exception handler are still alive.
        try:
            await asyncio.sleep(0.05)
        except Exception:
            pass

        cur_task = asyncio.current_task()
        other_tasks = [t for t in asyncio.all_tasks(current_loop) if t is not cur_task]
        for t in other_tasks:
            if not t.done() and (not hasattr(t, "cancelling") or t.cancelling() == 0):
                try:
                    t.cancel()
                except (RecursionError, Exception):
                    pass
        if other_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*other_tasks, return_exceptions=True), timeout=1.0)
            except (RecursionError, Exception):
                pass
            for t in other_tasks:
                if t.done() and not t.cancelled():
                    try:
                        t.exception()
                    except Exception:
                        pass

        self._cleanup_done = True

    def hangup(self, notify_server=False):
        with self._hangup_lock:
            if not self.is_active and self._stop_event.is_set():
                return
            self.is_active = False
            self._stop_event.set()

        print(f"📴 [WebRTC Call Ended] Session with '{self.host_name}' closed.")

        if self.on_hangup:
            try:
                self.on_hangup()
            except Exception:
                pass

        if notify_server and self.server_url and self.client_uuid:
            try:
                payload = {
                    "action": "hangup",
                    "event": "hangup",
                    "type": "webrtc_call_hangup",
                    "uuid": self.client_uuid,
                    "token": self.client_token or "",
                    "host_uuid": self.host_uuid or "",
                    "call_id": self.call_id or "",
                    "status": "ended",
                    "reason": "local_hangup"
                }
                self._post_json("/api/host", payload)
            except Exception:
                pass

        if self.gui:
            self.gui.close()
            self.gui = None

        if self.audio_proc or self._audio_stderr_file:
            self._stop_audio_player()

        if self.loop:
            if self.loop.is_running():
                try:
                    if self._async_stop_event is not None:
                        self.loop.call_soon_threadsafe(self._async_stop_event.set)
                    if not self._using_lifecycle_runner and not self._cleanup_started:
                        asyncio.run_coroutine_threadsafe(self.async_cleanup(), self.loop)
                except Exception:
                    pass
            elif not self.loop.is_closed() and not self._cleanup_started and not self._cleanup_done:
                try:
                    self.loop.run_until_complete(self.async_cleanup())
                except (KeyboardInterrupt, RecursionError, Exception):
                    for tr in list(self._local_tracks):
                        try:
                            tr.stop()
                        except Exception:
                            pass
                    self._local_tracks.clear()
