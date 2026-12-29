#!/usr/bin/env python3
"""vertov-rec — vertov-native encoded (H.264) recorder for the Pi.

Owns the camera through picamera2. Only one process can acquire a CSI camera at
a time, so cinemate/cinepi-raw must be stopped first (the service retries every
few seconds and reports "camera unavailable" on venc:error until the camera is
free). The main YUV420 stream is software-encoded to H.264 by picamera2's
libav encoder (the Pi 5 has no hardware video encoder) and muxed to MP4 by
FfmpegOutput. A small MJPEG preview of the lores stream is served on
http://127.0.0.1:8002/stream for the GUI's device card (server-side proxy).

Redis contract (same redis as cinemate; all keys prefixed "venc:"):
  venc:rec            "1"/"0"  requested recording state     (written by GUI)
  venc:out_dir        path     leg dir for the take; main.mp4 is written in it (GUI)
  venc:mode           normal|timelapse|rolling              (GUI)
  venc:mode_param     interval s for timelapse / window s for rolling, else 0 (GUI)
  venc:audio          "1"/"0"  record audio.wav alongside    (GUI)
  venc:is_recording   "1"/"0"  actual recording state        (written here)
  venc:last_file      path     last mp4 written              (written here)
  venc:last_span_s    float    kept span of a rolling take   (written here)
  venc:fps            str      nominal frame rate            (written here)
  venc:error          str      last error, "" when healthy   (written here)

Environment:
  VERTOV_ENC_WIDTH / VERTOV_ENC_HEIGHT  main stream size (1920x1080)
  VERTOV_ENC_FPS                        frame rate (25)
  VERTOV_ENC_BITRATE                    H.264 bitrate, bits/s (20000000)
  VERTOV_ENC_PREVIEW                    "1"/"0" MJPEG preview (1)
  VERTOV_ENC_PREVIEW_PORT               preview HTTP port (8002)
  VERTOV_ENC_PREVIEW_SIZE               preview size (480x270)
  VERTOV_ENC_AUDIO_DEVICE               ALSA capture device for audio.wav
  CINEMATE_REDIS_HOST / CINEMATE_REDIS_PORT (as the GUI)
"""
from __future__ import annotations

import io
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from http import server
from pathlib import Path

import redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vertov.rec")

KEY_REC = "venc:rec"
KEY_IS_REC = "venc:is_recording"
KEY_OUT_DIR = "venc:out_dir"
KEY_LAST_FILE = "venc:last_file"
KEY_LAST_SPAN = "venc:last_span_s"
KEY_MODE = "venc:mode"
KEY_MODE_PARAM = "venc:mode_param"
KEY_AUDIO = "venc:audio"
KEY_FPS = "venc:fps"
KEY_ERROR = "venc:error"

DEFAULT_AUDIO_DEVICE = "plughw:CARD=II,DEV=0"


class _FrameBuffer(io.BufferedIOBase):
    """Latest complete MJPEG frame, from the encoder to any HTTP client."""

    def __init__(self) -> None:
        self.frame: bytes | None = None
        self.condition = threading.Condition()

    def write(self, buf) -> int:
        with self.condition:
            self.frame = bytes(buf)
            self.condition.notify_all()
        return len(buf)


class _PreviewHandler(server.BaseHTTPRequestHandler):
    buf: _FrameBuffer | None = None

    def log_message(self, fmt, *args) -> None:  # silence per-request stderr spam
        pass

    def do_GET(self) -> None:
        if self.path not in ("/stream", "/stream.mjpg"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Age", "0")
        self.send_header("Cache-Control", "no-cache, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
        self.end_headers()
        try:
            while True:
                with self.buf.condition:
                    self.buf.condition.wait(timeout=1.0)
                    frame = self.buf.frame
                if frame is None:
                    continue
                self.wfile.write(b"--FRAME\r\n")
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.end_headers()
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def _start_preview_server(port: int, buf: _FrameBuffer) -> server.ThreadingHTTPServer:
    handler = type("PreviewHandler", (_PreviewHandler,), {"buf": buf})
    httpd = server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="preview-http", daemon=True).start()
    return httpd


class Recorder:
    def __init__(self, r: redis.Redis, width: int, height: int, fps: float, bitrate: int,
                 preview: bool, preview_port: int, preview_size: tuple[int, int],
                 audio_device: str = DEFAULT_AUDIO_DEVICE) -> None:
        self.r = r
        self.width = width
        self.height = height
        self.fps = fps
        self.bitrate = bitrate
        self.preview = preview
        self.preview_port = preview_port
        self.preview_size = preview_size
        self.audio_device = audio_device
        self.cam = None
        self.h264 = None
        self.recording = False
        self.out_file: Path | None = None
        self.preview_buf: _FrameBuffer | None = None
        self.preview_started = False
        self.mode = "normal"
        self.window_s = 0.0
        self.audio_proc: subprocess.Popen | None = None

    # -- camera ownership ----------------------------------------------------
    def _acquire(self) -> None:
        from picamera2 import Picamera2
        from picamera2.encoders import MJPEGEncoder
        from picamera2.outputs import FileOutput

        cam = Picamera2()
        config = cam.create_video_configuration(
            main={"size": (self.width, self.height), "format": "YUV420"},
            lores={"size": self.preview_size, "format": "YUV420"},
            controls={"FrameRate": float(self.fps)},
        )
        cam.configure(config)
        cam.start()
        self.cam = cam
        if self.preview:
            if self.preview_buf is None:
                self.preview_buf = _FrameBuffer()
            cam.start_encoder(MJPEGEncoder(bitrate=2_000_000), FileOutput(self.preview_buf), name="lores")
            if not self.preview_started:
                _start_preview_server(self.preview_port, self.preview_buf)
                self.preview_started = True
        log.info("camera acquired: %dx%d@%s main, preview=%s :%d",
                 self.width, self.height, self.fps,
                 self.preview_size if self.preview else "off", self.preview_port)

    def _release(self) -> None:
        if self.cam is not None:
            try:
                self.cam.close()
            except Exception:
                log.exception("camera close failed")
        self.cam = None
        self.h264 = None
        self.recording = False

    # -- recording -----------------------------------------------------------
    def _start_recording(self) -> None:
        from picamera2.encoders import H264Encoder
        from picamera2.outputs import FfmpegOutput

        out_dir_raw = (self.r.get(KEY_OUT_DIR) or "").strip()
        if not out_dir_raw:
            raise RuntimeError("venc:out_dir is not set")
        mode = (self.r.get(KEY_MODE) or "normal").strip() or "normal"
        try:
            param = float(self.r.get(KEY_MODE_PARAM) or 0.0)
        except ValueError:
            param = 0.0
        want_audio = self.r.get(KEY_AUDIO) == "1"
        out_dir = Path(out_dir_raw)
        out_dir.mkdir(parents=True, exist_ok=True)

        self.mode = mode
        self.window_s = 0.0
        if mode == "timelapse":
            interval = max(0.2, param or 1.0)
            self.cam.set_controls({"FrameRate": 1.0 / interval})
            log.info("timelapse: %.2f s interval (%.3f fps)", interval, 1.0 / interval)
        elif mode == "rolling":
            self.window_s = max(10.0, param or 600.0)

        out_file = out_dir / ("session.mp4" if mode == "rolling" else "main.mp4")
        encoder = H264Encoder(bitrate=self.bitrate)
        output = FfmpegOutput(str(out_file))
        self.cam.start_encoder(encoder, output, name="main")
        self.h264 = encoder
        self.out_file = out_file
        self.recording = True
        if want_audio:
            try:
                self._start_audio(out_dir / "audio.wav")
            except Exception:
                # do not leave a video-only take recording when the mic failed
                try:
                    self.cam.stop_encoder(self.h264)
                except Exception:
                    pass
                self.h264 = None
                self.recording = False
                if mode == "timelapse":
                    self._restore_fps()
                raise
        self.r.set(KEY_LAST_SPAN, "0")
        self.r.set(KEY_LAST_FILE, str(out_file))
        self.r.set(KEY_IS_REC, "1")
        log.info("recording [%s] -> %s (audio=%s)", mode, out_file, want_audio)

    def _stop_recording(self) -> None:
        try:
            if self.cam is not None and self.h264 is not None:
                self.cam.stop_encoder(self.h264)  # FfmpegOutput closes stdin -> ffmpeg writes the mp4 trailer
        except Exception:
            log.exception("encoder stop failed")
        self.h264 = None
        self.recording = False
        self._stop_audio()
        if self.mode == "timelapse":
            self._restore_fps()
        p = self.out_file
        if self.mode == "rolling" and p is not None:
            p = self._finalize_rolling(p)
            self.out_file = p
        if p is not None and p.exists():
            size = p.stat().st_size
            log.info("stopped: %s (%d bytes)", p, size)
            if size < 1024:
                self.r.set(KEY_ERROR, f"mp4 too small after stop ({size} bytes): {p}")
        elif p is not None:
            self.r.set(KEY_ERROR, f"mp4 missing after stop: {p}")
        self.r.set(KEY_LAST_FILE, str(p) if p is not None else "")
        self.r.set(KEY_IS_REC, "0")

    def _restore_fps(self) -> None:
        if self.cam is None:
            return
        try:
            self.cam.set_controls({"FrameRate": float(self.fps)})
        except Exception:
            log.exception("frame rate restore failed")

    # -- audio (parallel ALSA wav, like the cinepi cam0.wav) ------------------
    def _start_audio(self, wav_path: Path) -> None:
        log_path = wav_path.with_suffix(".log")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "alsa", "-ac", "1", "-ar", "48000",
               "-i", self.audio_device, "-c:a", "pcm_s16le", str(wav_path)]
        with open(log_path, "wb") as lf:
            self.audio_proc = subprocess.Popen(cmd, stdout=lf, stderr=lf)
        time.sleep(0.2)
        if self.audio_proc.poll() is not None:
            tail = ""
            try:
                tail = log_path.read_text(errors="replace").strip()[-200:]
            except OSError:
                pass
            self.audio_proc = None
            raise RuntimeError(f"audio capture failed ({self.audio_device}): {tail}")

    def _stop_audio(self) -> None:
        proc = self.audio_proc
        self.audio_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        log.info("audio stopped: rc=%s", proc.returncode)

    # -- rolling (reverse capture): keep only the last window_s ---------------
    def _finalize_rolling(self, session: Path) -> Path:
        main = session.with_name("main.mp4")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-sseof", f"-{self.window_s + 1.0:.1f}", "-i", str(session),
               "-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(main)]
        cp = subprocess.run(cmd, capture_output=True, text=True)
        span = 0.0
        if cp.returncode == 0 and main.exists():
            cp2 = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(main)],
                capture_output=True, text=True)
            try:
                span = float(cp2.stdout.strip())
            except ValueError:
                span = 0.0
        if span <= 0:
            self.r.set(KEY_ERROR, f"rolling trim failed ({cp.stderr.strip()[-200:]}) — kept session.mp4")
            return session
        self.r.set(KEY_LAST_SPAN, f"{span:.3f}")
        try:
            session.unlink()
        except OSError:
            pass
        log.info("rolling: kept %.2f s -> %s", span, main)
        return main

    # -- loops ----------------------------------------------------------------
    def _serve(self, stop_evt: threading.Event) -> None:
        while not stop_evt.is_set():
            want = self.r.get(KEY_REC) == "1"
            if want and not self.recording:
                try:
                    self._start_recording()
                    self.r.set(KEY_ERROR, "")
                except Exception as exc:
                    log.exception("record start failed")
                    self.r.set(KEY_ERROR, f"record start failed: {exc}")
                    self.r.set(KEY_REC, "0")  # nack; the GUI start path surfaces venc:error
                    time.sleep(1.0)
            elif not want and self.recording:
                self._stop_recording()
            time.sleep(0.1)
        if self.recording:
            self._stop_recording()

    def run(self, stop_evt: threading.Event) -> int:
        # One acquire attempt per process: a failed Picamera2() init leaves the libcamera
        # Camera object wedged in-process ("Camera in Configured state trying acquire()"),
        # so retrying here never recovers. Exit non-zero instead; systemd restarts us
        # with fresh camera state after RestartSec (5 s) while the camera is busy.
        try:
            self._acquire()
        except Exception as exc:
            log.warning("camera unavailable: %s", exc)
            self.r.set(KEY_IS_REC, "0")
            self.r.set(KEY_ERROR, f"camera unavailable ({exc}) — stop cinemate/cinepi-raw to free the camera")
            return 1
        self.r.set(KEY_ERROR, "")
        # drop any stale request from before we owned the camera (a failed GUI start
        # must not fire a recording as soon as the camera becomes free)
        self.r.set(KEY_REC, "0")
        try:
            self._serve(stop_evt)
            return 0
        except Exception as exc:
            log.exception("recorder loop error")
            self.r.set(KEY_ERROR, str(exc))
            return 1
        finally:
            self._release()
            self.r.set(KEY_IS_REC, "0")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def main() -> int:
    # picamera2 spams INFO per frame-less init; keep our log readable
    logging.getLogger("picamera2").setLevel(logging.WARNING)
    width = _env_int("VERTOV_ENC_WIDTH", 1920)
    height = _env_int("VERTOV_ENC_HEIGHT", 1080)
    try:
        fps = float(os.environ.get("VERTOV_ENC_FPS", "25"))
    except ValueError:
        fps = 25.0
    bitrate = _env_int("VERTOV_ENC_BITRATE", 20_000_000)
    audio_device = os.environ.get("VERTOV_ENC_AUDIO_DEVICE", DEFAULT_AUDIO_DEVICE)
    preview = os.environ.get("VERTOV_ENC_PREVIEW", "1") != "0"
    preview_port = _env_int("VERTOV_ENC_PREVIEW_PORT", 8002)
    size_raw = os.environ.get("VERTOV_ENC_PREVIEW_SIZE", "480x270").lower()
    try:
        pw, ph = (int(v) for v in size_raw.split("x", 1))
    except ValueError:
        pw, ph = 480, 270
    host = os.environ.get("CINEMATE_REDIS_HOST", "localhost")
    port = _env_int("CINEMATE_REDIS_PORT", 6379)

    r = redis.Redis(host=host, port=port, decode_responses=True)
    # clear stale state from a previous process so a restart never resumes into an old leg dir
    r.set(KEY_REC, "0")
    r.set(KEY_IS_REC, "0")
    r.set(KEY_FPS, str(fps))

    stop_evt = threading.Event()

    def _sig(signum, frame):
        log.info("signal %s: shutting down", signum)
        stop_evt.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    return Recorder(r, width, height, fps, bitrate, preview, preview_port, (pw, ph),
                    audio_device=audio_device).run(stop_evt)


if __name__ == "__main__":
    sys.exit(main())
