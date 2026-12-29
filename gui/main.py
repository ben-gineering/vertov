#!/usr/bin/env python3
"""vertov control webinterface MVP.

Controls:
  - Cinepi camera via Redis (start/stop recording)
  - Zynthian audio recorder via OSC/CUIA (start/stop recording)
  - Multi-device config, manifest, and per-device state foundations
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
import urllib.request
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

import liblo
import redis
from nicegui import ui, app
from starlette.responses import PlainTextResponse, StreamingResponse

from vertov_models import (
    CaptureMode,
    CommandStatus,
    DeviceConfig,
    DeviceRole,
    DeviceState,
    DeviceStatus,
    DeviceType,
    IngestStatus,
    TakeManifest,
    load_device_config,
    load_device_states,
    save_device_states,
    save_manifest,
    utc_now,
)

log = logging.getLogger("vertov.gui")

CINEMATE_REDIS_HOST = os.environ.get("CINEMATE_REDIS_HOST", "localhost")
CINEMATE_REDIS_PORT = int(os.environ.get("CINEMATE_REDIS_PORT", "6379"))
CINEMATE_MJPEG_URL = os.environ.get("CINEMATE_MJPEG_URL", "http://127.0.0.1:8000/stream")
ZYNTHIAN_HOST = os.environ.get("ZYNTHIAN_HOST", "10.40.0.10")
ZYNTHIAN_OSC_PORT = int(os.environ.get("ZYNTHIAN_OSC_PORT", "1370"))
DEVICE_CONFIG_PATH = Path(os.environ.get("VERTOV_DEVICE_CONFIG", str(Path(__file__).with_name("devices.json"))))
STATE_DIR = Path(os.environ.get("VERTOV_STATE_DIR", str(Path(__file__).with_name("state"))))
TAKES_DIR = STATE_DIR / "takes"
ACTIVE_MANIFEST_PATH = STATE_DIR / "active_take_manifest.json"
DEVICE_STATES_PATH = STATE_DIR / "device_states.json"

ACTIVE_BUTTON_STYLE = "background: #c62828 !important; color: white !important;"
IDLE_BUTTON_STYLE = "background: #757575 !important; color: white !important;"

rdb = redis.Redis(host=CINEMATE_REDIS_HOST, port=CINEMATE_REDIS_PORT, decode_responses=True)

with suppress(Exception):
    device_configs = load_device_config(DEVICE_CONFIG_PATH)
if "device_configs" not in globals():
    device_configs = []

device_configs_by_id: dict[str, DeviceConfig] = {cfg.id: cfg for cfg in device_configs}
device_states: dict[str, DeviceState] = {cfg.id: DeviceState.from_config(cfg) for cfg in device_configs}
# restore armed/mode prefs from the last run (armed set itself is frozen per take at REC start)
for _did, _raw in load_device_states(DEVICE_STATES_PATH).items():
    _st = device_states.get(_did)
    if _st is None:
        continue
    _st.armed_video = bool(_raw.get("armed_video", False))
    _st.armed_audio = bool(_raw.get("armed_audio", False))
    with suppress(ValueError):
        _st.capture_mode = CaptureMode(str(_raw.get("capture_mode", "normal")))
    with suppress(TypeError, ValueError):
        _st.mode_param = float(_raw.get("mode_param", 600.0))
osc_addresses: dict[str, liblo.Address] = {}
button_refs: dict[str, ui.button] = {}
status_refs: dict[str, ui.label] = {}
info_refs: dict[str, ui.label] = {}
param_input_refs: dict[str, ui.number] = {}
param_label_refs: dict[str, ui.label] = {}
sweeper_tasks: dict[str, asyncio.Task] = {}
tl_prev_fps: dict[str, str | None] = {}
rolling_take_meta: dict[str, dict] = {}
# desktop recorder: device_id -> {"procs": {leg: Popen}, "leg_dir": str}
desktop_procs: dict[str, dict] = {}

active_take_manifest: TakeManifest | None = None
note_input = None  # set by the page builder; read at REC start to carry a pre-typed note into the new take
master_rec = False


def _cinepi_redis(cfg: DeviceConfig) -> redis.Redis:
    return redis.Redis(
        host=cfg.redis_host or CINEMATE_REDIS_HOST,
        port=cfg.redis_port or CINEMATE_REDIS_PORT,
        decode_responses=True,
    )


def _iso_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _newest_dng_dir(cfg: DeviceConfig) -> Path | None:
    base = Path(cfg.video_dir or "/media/RAW")
    try:
        dirs = [p for p in base.iterdir() if p.is_dir()]
    except OSError:
        return None
    if not dirs:
        return None
    return max(dirs, key=lambda p: p.stat().st_mtime)


def _param_label(mode: CaptureMode) -> str:
    if mode is CaptureMode.TIMELAPSE:
        return "interval s"
    if mode is CaptureMode.ROLLING:
        return "window s"
    return "n/a"


def _mjpeg_proxy(request):
    """Browser-facing MJPEG proxy.

    The <img> in the device card uses a relative URL, so the browser only ever
    talks to the GUI origin. The GUI fetches the upstream stream (e.g.
    cinemate on 127.0.0.1) server-side and relays the bytes.
    """
    device_id = request.path_params["device_id"]
    cfg = device_configs_by_id.get(device_id)
    upstream_url = (cfg.mjpeg_url if cfg else None) or CINEMATE_MJPEG_URL
    if not upstream_url:
        return PlainTextResponse(f"no stream configured for {device_id}", status_code=404)
    try:
        upstream = urllib.request.urlopen(upstream_url, timeout=10)
    except Exception as exc:
        log.warning("stream proxy upstream error for %s: %s", device_id, exc)
        return PlainTextResponse(f"stream upstream unavailable: {exc}", status_code=502)

    content_type = upstream.headers.get("Content-Type", "multipart/x-mixed-replace; boundary=frame")

    def _relay():
        try:
            while True:
                chunk = upstream.read(4096)
                if not chunk:
                    break
                yield chunk
        finally:
            with suppress(Exception):
                upstream.close()

    return StreamingResponse(_relay(), media_type=content_type)


app.add_route("/media/stream/{device_id}", _mjpeg_proxy, methods=["GET"])


def persist_runtime_state() -> None:
    save_device_states(DEVICE_STATES_PATH, device_states)
    if active_take_manifest is not None:
        save_manifest(ACTIVE_MANIFEST_PATH, active_take_manifest)
        save_manifest(TAKES_DIR / f"{active_take_manifest.take_id}.json", active_take_manifest)


def take_entry(device_id: str):
    if active_take_manifest is None:
        return None
    for entry in active_take_manifest.devices:
        if entry.device_id == device_id:
            return entry
    return None


def update_take_entry_from_state(device_id: str) -> None:
    entry = take_entry(device_id)
    state = device_states.get(device_id)
    if entry is None or state is None:
        return
    entry.command_status = state.command_status
    entry.recording_status = state.status
    entry.started_at = state.started_at
    entry.stopped_at = state.stopped_at
    entry.output_file = state.latest_file
    entry.ingest_status = state.ingest_status
    entry.error = state.last_error
    # merge (not replace): the desktop STOP path stores leg info here and must survive the poll
    entry.metadata = {**entry.metadata, **dict(state.telemetry)}


def set_button_active(btn: ui.button, active: bool) -> None:
    btn.style(ACTIVE_BUTTON_STYLE if active else IDLE_BUTTON_STYLE)


def set_arm(device_id: str, which: str, value: bool) -> None:
    state = device_states.get(device_id)
    if state is None:
        return
    if which == "video":
        state.armed_video = bool(value)
    else:
        state.armed_audio = bool(value)
    persist_runtime_state()
    update_device_model_ui()


def set_mode(device_id: str, mode_value: str) -> None:
    state = device_states.get(device_id)
    if state is None:
        return
    try:
        state.capture_mode = CaptureMode(mode_value)
    except ValueError:
        state.capture_mode = CaptureMode.NORMAL
    pin = param_input_refs.get(device_id)
    if pin is not None:
        (pin.disable if state.capture_mode is CaptureMode.NORMAL else pin.enable)()
    plab = param_label_refs.get(device_id)
    if plab is not None:
        plab.set_text(_param_label(state.capture_mode))
    persist_runtime_state()
    update_device_model_ui()


def set_mode_param(device_id: str, value: float) -> None:
    state = device_states.get(device_id)
    if state is None:
        return
    with suppress(TypeError, ValueError):
        state.mode_param = float(value or 0.0)
    persist_runtime_state()


def update_device_card(device_id: str) -> None:
    state = device_states[device_id]
    cfg = device_configs_by_id[device_id]
    if device_id in button_refs:
        set_button_active(button_refs[device_id], state.actual_recording)
    if device_id in status_refs:
        status_refs[device_id].set_text(state.status.value)
    if device_id in info_refs:
        details = [cfg.type.value, cfg.role.value, cfg.host]
        if state.last_error:
            details.append(f"error: {state.last_error}")
        info_refs[device_id].set_text(" | ".join(details))


def update_master_ui() -> None:
    global master_rec
    master_rec = any(state.actual_recording for state in device_states.values() if state.enabled)
    set_button_active(master_start_btn, master_rec)
    set_button_active(master_stop_btn, False)
    master_status.set_text("RECORDING" if master_rec else "idle")


def update_device_model_ui() -> None:
    if not device_states:
        device_model_status.set_text("No device config loaded")
        return
    lines = []
    for device_id, state in device_states.items():
        lines.append(
            f"{device_id}: status={state.status.value} desired={state.desired_recording} "
            f"actual={state.actual_recording} reachable={state.reachable} command={state.command_status.value} "
            f"armed V={state.armed_video} A={state.armed_audio} mode={state.capture_mode.value}({state.mode_param})"
        )
    device_model_status.set_text("\n".join(lines))


def update_manifest_ui() -> None:
    if active_take_manifest is None:
        manifest_status.set_text("No active take")
        return
    manifest_status.set_text(active_take_manifest.to_json())


def apply_state(device_id: str, *, reachable: bool | None = None, actual_recording: bool | None = None,
                desired_recording: bool | None = None, status: DeviceStatus | None = None,
                command_status: CommandStatus | None = None, error: str | None = None) -> None:
    state = device_states[device_id]
    if reachable is not None:
        state.reachable = reachable
        if reachable:
            state.last_seen_at = utc_now()
    if desired_recording is not None:
        state.desired_recording = desired_recording
    if actual_recording is not None:
        state.actual_recording = actual_recording
        state.status = DeviceStatus.RECORDING if actual_recording else DeviceStatus.IDLE
    if status is not None:
        state.status = status
    if command_status is not None:
        state.command_status = command_status
    if error is not None:
        state.last_error = error
    update_take_entry_from_state(device_id)
    update_device_card(device_id)
    update_master_ui()
    update_device_model_ui()
    update_manifest_ui()
    persist_runtime_state()


def _sweep_once(folder: Path, window_s: float) -> int:
    """Delete DNGs older than the rolling window. Never touches other files (e.g. cam0.wav)."""
    cutoff = time.time() - window_s
    removed = 0
    try:
        for p in folder.iterdir():
            try:
                if p.suffix.lower() == ".dng" and p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


async def _rolling_sweeper(device_id: str, folder: Path, window_s: float) -> None:
    log.info("rolling sweeper %s on %s (window %.0fs)", device_id, folder, window_s)
    try:
        while True:
            removed = await asyncio.to_thread(_sweep_once, folder, window_s)
            if removed:
                log.info("sweeper %s: removed %d DNGs", device_id, removed)
            # cadence must stay well below the window or the kept span overshoots it
            # (observed: 30 s window + 30 s cadence kept 41.9 s)
            await asyncio.sleep(min(30.0, max(2.0, window_s / 6.0)))
    except asyncio.CancelledError:
        raise


async def _resolve_rec_folder(cfg: DeviceConfig, before_newest: str | None, timeout: float = 6.0) -> Path | None:
    """Wait for cinemate to create the new recording folder (name differs from the pre-start newest)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cand = _newest_dng_dir(cfg)
        if cand is not None and (before_newest is None or cand.name != before_newest):
            return cand
        await asyncio.sleep(0.25)
    return _newest_dng_dir(cfg)


def _desktop_leg_dir(cfg: DeviceConfig, take_id: str) -> Path:
    """Desktop legs are recorded locally (on the GUI host) into the take layout."""
    return Path(cfg.video_dir or "/media/RAW") / f"{take_id}_desktop"


def _enc_leg_dir(cfg: DeviceConfig, take_id: str) -> Path:
    """Encoded-recorder legs live on the Pi (vertov-rec) next to the DNG dirs."""
    return Path(cfg.video_dir or "/media/RAW") / f"{take_id}_enc"


async def _enc_wait_ack(rr: redis.Redis, want: str, timeout: float) -> None:
    """Wait for vertov-rec to reach recording state `want`; surface its venc:error."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        err = (rr.get("venc:error") or "").strip()
        if err:
            raise RuntimeError(f"vertov-rec: {err}")
        if (rr.get("venc:is_recording") or "0") == want:
            return
        await asyncio.sleep(0.2)
    raise RuntimeError(
        f"vertov-rec did not confirm recording={want} in {timeout:.0f}s — is vertov-rec.service running?"
    )


recorder_mode_label_ref = None
_recorder_mode_checked = 0.0


def _systemd_active(unit: str) -> str:
    try:
        cp = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=5)
        return (cp.stdout or "").strip() or "unknown"
    except Exception:
        return "unknown"


_cinemate_checked = 0.0
_cinemate_active_cache = True


def _cinemate_service_active() -> bool:
    """Cached (3 s) systemd check: is the RAW stack (cinemate-autostart) running?

    In ENC mode the CinePi Redis keys are stale leftovers (e.g. is_recording=1 from a
    killed cinemate) — callers must not trust them when this is False.
    """
    global _cinemate_checked, _cinemate_active_cache
    now = time.monotonic()
    if now - _cinemate_checked > 3.0:
        _cinemate_active_cache = _systemd_active("cinemate-autostart") == "active"
        _cinemate_checked = now
    return _cinemate_active_cache


def _recorder_mode_now() -> str:
    """Which recorder owns the camera: vertov-rec (ENC) or cinemate-autostart (RAW)."""
    if _systemd_active("vertov-rec") == "active":
        return "ENC"
    if _systemd_active("cinemate-autostart") == "active":
        return "RAW"
    return "none"


def update_recorder_mode_label(*, force: bool = False) -> None:
    global _recorder_mode_checked
    if recorder_mode_label_ref is None:
        return
    now = time.monotonic()
    if not force and now - _recorder_mode_checked < 4.0:
        return
    _recorder_mode_checked = now
    recorder_mode_label_ref.set_text(f"recorder: {_recorder_mode_now()}")


def set_recorder_mode(target: str) -> None:
    """Hand the camera between the RAW stack (cinemate/cinepi-raw) and vertov-rec (ENC)."""
    if any(s.desired_recording or s.actual_recording for s in device_states.values()):
        ui.notify("recording in progress — stop before switching recorder mode", type="warning")
        return
    if target == "enc":
        steps = [["sudo", "-n", "systemctl", "stop", "cinemate-autostart"],
                 ["sudo", "-n", "systemctl", "start", "vertov-rec"]]
    elif target == "raw":
        steps = [["sudo", "-n", "systemctl", "stop", "vertov-rec"],
                 ["sudo", "-n", "systemctl", "start", "cinemate-autostart"]]
    else:
        return
    for cmd in steps:
        try:
            cp = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception as exc:
            ui.notify(f"recorder mode switch failed: {exc}", type="negative")
            return
        if cp.returncode != 0:
            ui.notify(f"{' '.join(cmd)}: {(cp.stderr or cp.stdout).strip()}", type="negative")
            return
    if target == "enc":
        # cinemate is dead: its Redis keys are stale leftovers (is_recording can stay "1"
        # when the unit is killed) — clear the record flag so nothing trusts it
        try:
            r = redis.Redis(host=CINEMATE_REDIS_HOST, port=CINEMATE_REDIS_PORT, decode_responses=True)
            r.set("is_recording", "0")
            r.publish("cp_controls", "is_recording")
        except Exception:
            pass
    ui.notify(f"recorder mode → {target.upper()}")
    update_recorder_mode_label(force=True)


def _spawn_leg(cmd: list[str], log_path: Path) -> subprocess.Popen:
    with open(log_path, "w") as log_f:
        return subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT)


def _desktop_start(cfg: DeviceConfig, leg_dir: Path, want_video: bool, want_audio: bool) -> dict[str, subprocess.Popen]:
    """Webcam via MediaMTX runOnDemand (reader connect = publisher starts), mic via PulseAudio TCP."""
    procs: dict[str, subprocess.Popen] = {}
    try:
        if want_video:
            if not cfg.stream_url:
                raise RuntimeError("desktop device has no stream_url configured")
            procs["webcam"] = _spawn_leg([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-rtsp_transport", "tcp", "-timeout", "20000000",
                "-i", cfg.stream_url,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p", "-g", "30",
                "-f", "matroska", str(leg_dir / "webcam.mkv"),
            ], leg_dir / "webcam.log")
        if want_audio:
            if not cfg.pulse_server or not cfg.pulse_source:
                raise RuntimeError("desktop device has no pulse_server/pulse_source configured")
            procs["mic"] = _spawn_leg([
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "pulse", "-server", cfg.pulse_server, "-i", cfg.pulse_source,
                "-c:a", "pcm_s16le", str(leg_dir / "mic.wav"),
            ], leg_dir / "mic.log")
        return procs
    except Exception:
        for p in procs.values():
            p.terminate()
        raise


def _desktop_stop(device_id: str) -> dict:
    """Terminate the recorder legs, wait for clean trailers, report per-leg results."""
    info = desktop_procs.pop(device_id, None)
    if not info:
        return {"leg_dir": None, "legs": {}}
    for p in info["procs"].values():
        if p.poll() is None:
            p.terminate()
    results: dict = {}
    for name, p in info["procs"].items():
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=5)
        results[name] = {"returncode": p.returncode, "log": str(Path(info["leg_dir"]) / f"{name}.log")}
    return {"leg_dir": info["leg_dir"], "legs": results}


async def start_device(device_id: str, *, want_video: bool | None = None, want_audio: bool | None = None) -> None:
    cfg = device_configs_by_id[device_id]
    state = device_states[device_id]
    if want_video is None or want_audio is None:
        av, aa = _armed_legs(cfg)
        if want_video is None:
            want_video = av
        if want_audio is None:
            want_audio = aa
    try:
        state.command("start_record", True)
        if cfg.type is DeviceType.CINEPI and want_video:
            if not _cinemate_service_active():
                # writing is_recording=1 into the void would leave a phantom 'recording' card
                raise RuntimeError(
                    "cinemate is not running (recorder mode is ENC) — switch the recorder to RAW first"
                )
            rr = _cinepi_redis(cfg)
            mode = state.capture_mode
            if mode is CaptureMode.TIMELAPSE:
                interval = max(0.2, float(state.mode_param or 1.0))
                tl_prev_fps[device_id] = rr.get("fps")
                rr.set("fps", f"{1.0 / interval:.6f}")
                rr.publish("cp_controls", "fps")
            rr.set("is_recording", "1")
            rr.publish("cp_controls", "is_recording")
            state.mark_seen()
            state.set_recording(True)
            if mode is CaptureMode.ROLLING:
                before_newest = _newest_dng_dir(cfg)
                before_newest = before_newest.name if before_newest else None
                folder = await _resolve_rec_folder(cfg, before_newest)
                if folder is None:
                    raise RuntimeError("rolling mode: no DNG folder appeared under video_dir")
                window_s = max(10.0, float(state.mode_param or 600.0))
                rolling_take_meta[device_id] = {"folder": str(folder), "window_s": window_s}
                old = sweeper_tasks.get(device_id)
                if old is not None and not old.done():
                    old.cancel()
                sweeper_tasks[device_id] = asyncio.create_task(
                    _rolling_sweeper(device_id, folder, window_s), name=f"sweeper-{device_id}"
                )
        elif cfg.type is DeviceType.ZYNTHIAN and want_audio:
            addr = osc_addresses.setdefault(device_id, liblo.Address(cfg.host, cfg.osc_port or ZYNTHIAN_OSC_PORT))
            liblo.send(addr, "/CUIA/START_AUDIO_RECORD")
            state.mark_seen()
            state.set_recording(True)
        elif cfg.type is DeviceType.DESKTOP and (want_video or want_audio):
            take = active_take_manifest
            if take is None:
                raise RuntimeError("desktop recording requires an active take")
            leg_dir = _desktop_leg_dir(cfg, take.take_id)
            leg_dir.mkdir(parents=True, exist_ok=True)
            procs = _desktop_start(cfg, leg_dir, want_video, want_audio)
            await asyncio.sleep(1.0)
            dead = [n for n, p in procs.items() if p.poll() is not None]
            if dead:
                raise RuntimeError(f"desktop leg(s) failed to start: {', '.join(dead)} — see logs in {leg_dir}")
            desktop_procs[device_id] = {"procs": procs, "leg_dir": str(leg_dir)}
            state.mark_seen()
            state.set_recording(True)
        elif cfg.type is DeviceType.ENC and want_video:
            take = active_take_manifest
            if take is None:
                raise RuntimeError("enc recording requires an active take")
            leg_dir = _enc_leg_dir(cfg, take.take_id)
            rr = _cinepi_redis(cfg)
            state.latest_file = None  # don't carry the previous take's mp4 into this manifest entry
            mode = state.capture_mode
            if mode is CaptureMode.TIMELAPSE:
                rr.set("venc:mode", "timelapse")
                rr.set("venc:mode_param", f"{max(0.2, float(state.mode_param or 1.0))}")
            elif mode is CaptureMode.ROLLING:
                rr.set("venc:mode", "rolling")
                rr.set("venc:mode_param", f"{max(10.0, float(state.mode_param or 600.0))}")
            else:
                rr.set("venc:mode", "normal")
                rr.set("venc:mode_param", "0")
            rr.set("venc:audio", "1" if want_audio else "0")
            rr.set("venc:out_dir", str(leg_dir))
            rr.set("venc:rec", "1")
            try:
                await _enc_wait_ack(rr, "1", 10.0)
            except Exception:
                rr.set("venc:rec", "0")  # don't leave a stale request that starts recording later
                raise
            state.mark_seen()
            state.set_recording(True)
            entry = take_entry(device_id)
            if entry is not None:
                entry.metadata["enc"] = {"leg_dir": str(leg_dir), "mp4": "main.mp4"}
        update_take_entry_from_state(device_id)
        update_device_card(device_id)
        update_master_ui()
        update_device_model_ui()
        update_manifest_ui()
        persist_runtime_state()
    except Exception as exc:
        state.set_error(str(exc))
        update_take_entry_from_state(device_id)
        update_device_card(device_id)
        update_device_model_ui()
        update_manifest_ui()
        persist_runtime_state()
        log.error("start failed for %s: %s", device_id, exc)
        ui.notify(f"{cfg.name} error: {exc}", type="negative")


async def stop_device(device_id: str, *, want_video: bool | None = None, want_audio: bool | None = None) -> None:
    cfg = device_configs_by_id[device_id]
    state = device_states[device_id]
    if want_video is None:
        want_video = cfg.role in (DeviceRole.VIDEO, DeviceRole.HYBRID)
    if want_audio is None:
        want_audio = cfg.role in (DeviceRole.AUDIO, DeviceRole.HYBRID)
    try:
        # STOP must reach any device the GUI believes busy, even with its arm flags off:
        # the arm set is frozen per take, and a stale recorder state (e.g. cinepi
        # is_recording=1 left behind when cinemate was killed) would otherwise stick
        # the card on 'recording' forever — STOP would be a silent no-op.
        was_busy = state.actual_recording or state.desired_recording
        state.command("stop_record", False)
        if was_busy:
            if cfg.role in (DeviceRole.VIDEO, DeviceRole.HYBRID):
                want_video = True
            if cfg.role in (DeviceRole.AUDIO, DeviceRole.HYBRID):
                want_audio = True
        if cfg.type is not DeviceType.DESKTOP and not (want_video or want_audio):
            # nothing to stop on this device — ack right away instead of sticking on 'stopping'
            state.set_recording(False)
        if cfg.type is DeviceType.CINEPI and want_video:
            rr = _cinepi_redis(cfg)
            rr.set("is_recording", "0")
            rr.publish("cp_controls", "is_recording")
            state.mark_seen()
            state.set_recording(False)
            mode = state.capture_mode
            if mode is CaptureMode.TIMELAPSE and device_id in tl_prev_fps:
                prev = tl_prev_fps.pop(device_id)
                if prev is not None:
                    rr.set("fps", prev)
                    rr.publish("cp_controls", "fps")
            if mode is CaptureMode.ROLLING:
                task = sweeper_tasks.pop(device_id, None)
                if task is not None:
                    task.cancel()
        elif cfg.type is DeviceType.ZYNTHIAN and want_audio:
            addr = osc_addresses.setdefault(device_id, liblo.Address(cfg.host, cfg.osc_port or ZYNTHIAN_OSC_PORT))
            liblo.send(addr, "/CUIA/STOP_AUDIO_RECORD")
            state.mark_seen()
            state.set_recording(False)
        elif cfg.type is DeviceType.DESKTOP:
            state.mark_seen()
            state.set_recording(False)
            stop_info = _desktop_stop(device_id)
            entry = take_entry(device_id)
            if entry is not None and stop_info["leg_dir"]:
                entry.metadata["desktop"] = {
                    "leg_dir": stop_info["leg_dir"],
                    "webcam": "webcam.mkv",
                    "mic": "mic.wav",
                    "legs": stop_info["legs"],
                }
                entry.ingest_status = IngestStatus.PENDING
            failed = [n for n, r in stop_info.get("legs", {}).items() if r.get("returncode") not in (0, None, 255)]
            # 255 = ffmpeg's exit code on SIGTERM — that IS the clean STOP path
            if failed:
                detail = ", ".join(f"{n} (rc={stop_info['legs'][n]['returncode']})" for n in failed)
                ui.notify(f"{cfg.name}: leg(s) ended with error: {detail} — see logs", type="warning")
        elif cfg.type is DeviceType.ENC and want_video:
            rr = _cinepi_redis(cfg)
            was_recording = rr.get("venc:is_recording") == "1"
            if was_recording:
                rr.set("venc:rec", "0")
                await _enc_wait_ack(rr, "0", 25.0)
            state.mark_seen()
            state.set_recording(False)
            if was_recording:
                last_file = rr.get("venc:last_file") or None
                if last_file and Path(last_file).is_file():
                    size = Path(last_file).stat().st_size
                    state.latest_file = last_file
                    state.ingest_status = IngestStatus.PENDING
                    entry = take_entry(device_id)
                    if entry is not None:
                        enc_meta = dict(entry.metadata.get("enc") or {})
                        enc_meta.update({
                            "leg_dir": str(Path(last_file).parent),
                            "mp4": Path(last_file).name,
                            "file": last_file,
                            "size_bytes": size,
                        })
                        entry.metadata["enc"] = enc_meta
                        entry.ingest_status = IngestStatus.PENDING
                    if entry is not None and entry.capture_mode == "rolling":
                        # the recorder kept only the last window: rewrite the start to the kept span.
                        # NB: update_take_entry_from_state (below) copies state.started_at/stopped_at
                        # into the entry, so the rewrite must go through state.started_at.
                        span = float(rr.get("venc:last_span_s") or 0.0)
                        session_started = state.started_at or entry.started_at
                        stopped_at = state.stopped_at or utc_now()
                        if span > 0:
                            try:
                                stopped_ts = datetime.fromisoformat(stopped_at.replace("Z", "+00:00")).timestamp()
                                state.started_at = _iso_from_epoch(stopped_ts - span)
                            except ValueError:
                                pass
                            entry.mode_params["video_span_s"] = round(span, 3)
                            if session_started:
                                entry.mode_params["session_started_at"] = session_started
                else:
                    state.set_error(f"enc take ended without an mp4: {last_file}")
        update_take_entry_from_state(device_id)
        update_device_card(device_id)
        update_master_ui()
        update_device_model_ui()
        update_manifest_ui()
        persist_runtime_state()
    except Exception as exc:
        state.set_error(str(exc))
        update_take_entry_from_state(device_id)
        update_device_card(device_id)
        update_device_model_ui()
        update_manifest_ui()
        persist_runtime_state()
        log.error("stop failed for %s: %s", device_id, exc)
        ui.notify(f"{cfg.name} error: {exc}", type="negative")


def _armed_legs(cfg: DeviceConfig) -> tuple[bool, bool]:
    """Armed A/V legs of a device, intersected with what its role can do."""
    state = device_states[cfg.id]
    av = bool(state.armed_video) and cfg.role in (DeviceRole.VIDEO, DeviceRole.HYBRID)
    aa = bool(state.armed_audio) and cfg.role in (DeviceRole.AUDIO, DeviceRole.HYBRID)
    return av, aa


def _take_legs(device_id: str) -> tuple[bool, bool] | None:
    """The legs this device was started with in the active take (STOP targets these, not current arm state)."""
    entry = take_entry(device_id)
    if entry is not None:
        return bool(entry.armed_video), bool(entry.armed_audio)
    return None


def _armed_snapshot() -> list[tuple[DeviceConfig, bool, bool, CaptureMode, float]]:
    """The armed set, frozen at REC start. Arm/mode changes during a take apply to the next take."""
    armed = []
    for cfg in device_configs:
        if not cfg.enabled:
            continue
        av, aa = _armed_legs(cfg)
        if av or aa:
            state = device_states[cfg.id]
            armed.append((cfg, av, aa, state.capture_mode, state.mode_param))
    return armed


def _finalize_rolling_manifest() -> None:
    """Rolling takes: measure the kept window from surviving DNG mtimes and rewrite started_at."""
    if active_take_manifest is None:
        return
    for entry in active_take_manifest.devices:
        if entry.capture_mode != "rolling":
            continue
        if entry.device_type != "cinepi":
            # enc rolling takes are finalized in the ENC stop path (recorder reports the kept span)
            continue
        meta = rolling_take_meta.get(entry.device_id) or {}
        folder = Path(meta["folder"]) if meta.get("folder") else None
        if folder is None or not folder.is_dir():
            entry.error = "rolling finalize: rec folder not found"
            continue
        try:
            mtimes = sorted(p.stat().st_mtime for p in folder.iterdir() if p.suffix.lower() == ".dng")
        except OSError as exc:
            entry.error = f"rolling finalize: {exc}"
            continue
        if len(mtimes) < 2:
            entry.error = "rolling finalize: fewer than 2 frames kept"
            entry.mode_params["kept_frames"] = len(mtimes)
            continue
        span = mtimes[-1] - mtimes[0]
        entry.mode_params.update({
            "kept_frames": len(mtimes),
            "video_span_s": round(span, 3),
            "first_frame_ts": _iso_from_epoch(mtimes[0]),
            "last_frame_ts": _iso_from_epoch(mtimes[-1]),
            "window_s": meta.get("window_s", entry.mode_params.get("window_s")),
        })
        if active_take_manifest.metadata.get("session_started_at") is None:
            active_take_manifest.metadata["session_started_at"] = active_take_manifest.started_at
        active_take_manifest.started_at = _iso_from_epoch(mtimes[0])
        entry.metadata["rolling"] = {"kept_frames": len(mtimes), "video_span_s": round(span, 3)}


def _maybe_finalize_take() -> None:
    """Finalize the active take once its last device has stopped (per-device or master path)."""
    global active_take_manifest
    m = active_take_manifest
    if m is None or m.status != "recording":
        return
    if any(device_states[e.device_id].desired_recording for e in m.devices):
        return
    m.status = "stopped"
    m.stopped_at = utc_now()
    _finalize_rolling_manifest()
    rolling_take_meta.clear()
    update_master_ui()
    update_manifest_ui()
    persist_runtime_state()


async def start_all() -> None:
    global active_take_manifest
    if active_take_manifest is not None and active_take_manifest.status == "recording":
        ui.notify("a take is already recording — stop it first", type="warning")
        return
    armed = _armed_snapshot()
    if not armed:
        ui.notify("no armed devices — arm A/V on a device card first", type="warning")
        return
    active_take_manifest = TakeManifest.new_armed(None, armed)
    active_take_manifest.status = "recording"
    active_take_manifest.started_at = utc_now()
    active_take_manifest.notes = _note_input_value().strip() or None
    for cfg, av, aa, _mode, _param in armed:
        state = device_states[cfg.id]
        state.current_take_id = active_take_manifest.take_id
        await start_device(cfg.id, want_video=av, want_audio=aa)
    update_manifest_ui()
    persist_runtime_state()


async def stop_all() -> None:
    global active_take_manifest
    for cfg in device_configs:
        if cfg.enabled:
            legs = _take_legs(cfg.id) or _armed_legs(cfg)
            await stop_device(cfg.id, want_video=legs[0], want_audio=legs[1])
    await asyncio.sleep(0.5)
    _maybe_finalize_take()


async def device_rec(device_id: str) -> None:
    """Per-device REC = a single-device take, honoring the device's arm toggles and mode."""
    global active_take_manifest
    cfg = device_configs_by_id[device_id]
    if active_take_manifest is not None and active_take_manifest.status == "recording":
        if take_entry(device_id) is not None:
            ui.notify(f"{cfg.name} is already recording in the active take", type="warning")
        else:
            ui.notify("a take is already recording — stop it first", type="warning")
        return
    av, aa = _armed_legs(cfg)
    if not av and not aa:
        ui.notify(f"{cfg.name}: nothing armed — flip ARM V/ARM A first", type="warning")
        return
    state = device_states[device_id]
    active_take_manifest = TakeManifest.new_armed(None, [(cfg, av, aa, state.capture_mode, state.mode_param)])
    active_take_manifest.status = "recording"
    active_take_manifest.started_at = utc_now()
    active_take_manifest.notes = _note_input_value().strip() or None
    state.current_take_id = active_take_manifest.take_id
    update_manifest_ui()
    persist_runtime_state()
    await start_device(device_id, want_video=av, want_audio=aa)


async def device_stop(device_id: str) -> None:
    cfg = device_configs_by_id[device_id]
    legs = _take_legs(device_id) or _armed_legs(cfg)
    await stop_device(device_id, want_video=legs[0], want_audio=legs[1])
    await asyncio.sleep(0.5)
    _maybe_finalize_take()


def poll_status() -> None:
    for cfg in device_configs:
        state = device_states[cfg.id]
        with suppress(Exception):
            if cfg.type is DeviceType.CINEPI:
                redis_host = cfg.redis_host or CINEMATE_REDIS_HOST
                redis_port = cfg.redis_port or CINEMATE_REDIS_PORT
                state.mark_seen()
                if not _cinemate_service_active():
                    # RAW stack stopped (ENC mode owns the camera): CinePi Redis keys are
                    # stale leftovers — never report the CINEPI device as recording
                    state.actual_recording = False
                    state.status = DeviceStatus.UNKNOWN
                    state.last_error = None
                    state.telemetry = {}
                    if cfg.id in info_refs:
                        info_refs[cfg.id].set_text(
                            " | ".join([cfg.type.value, cfg.role.value, cfg.host, "cinemate stopped (ENC mode)"])
                        )
                else:
                    rr = redis.Redis(host=redis_host, port=redis_port, decode_responses=True)
                    is_rec = rr.get("is_recording") == "1"
                    state.actual_recording = is_rec
                    state.status = DeviceStatus.RECORDING if is_rec else DeviceStatus.IDLE
                    if cfg.id in info_refs:
                        fps = rr.get("fps_actual")
                        buf = rr.get("buffer")
                        space = rr.get("space_left")
                        sensor = rr.get("sensor")
                        state.telemetry.update({
                            "sensor": sensor,
                            "fps": fps,
                            "buffer": buf,
                            "space_left_gb": space,
                        })
                        parts = [p for p in [sensor and f"sensor: {sensor}", fps and f"fps: {fps}", buf and f"buffer: {buf}", space and f"space: {space}GB"] if p]
                        info_refs[cfg.id].set_text(" | ".join([cfg.type.value, cfg.role.value, cfg.host] + parts))
            elif cfg.type is DeviceType.ZYNTHIAN:
                state.mark_seen()
            elif cfg.type is DeviceType.ENC:
                rr = redis.Redis(host=cfg.redis_host or CINEMATE_REDIS_HOST, port=cfg.redis_port or CINEMATE_REDIS_PORT, decode_responses=True)
                state.mark_seen()
                is_rec = rr.get("venc:is_recording") == "1"
                err = (rr.get("venc:error") or "").strip() or None
                state.actual_recording = is_rec
                state.status = DeviceStatus.RECORDING if is_rec else (DeviceStatus.ERROR if err else DeviceStatus.IDLE)
                state.last_error = err
                fps = rr.get("venc:fps")
                if fps:
                    state.telemetry["fps"] = fps
                if cfg.id in info_refs:
                    parts = [p for p in [fps and f"fps: {fps}", err and f"err: {err}"] if p]
                    info_refs[cfg.id].set_text(" | ".join([cfg.type.value, cfg.role.value, cfg.host] + parts))
            elif cfg.type is DeviceType.DESKTOP:
                state.mark_seen()
                info = desktop_procs.get(cfg.id)
                recording = bool(info) and any(p.poll() is None for p in info["procs"].values())
                state.actual_recording = recording
                state.status = DeviceStatus.RECORDING if recording else DeviceStatus.IDLE
        update_take_entry_from_state(cfg.id)
        update_device_card(cfg.id)
    update_master_ui()
    update_device_model_ui()
    update_manifest_ui()
    update_recorder_mode_label()
    persist_runtime_state()


def set_take_note(value: str) -> None:
    if active_take_manifest is None:
        ui.notify("no active take — start a recording first", type="warning")
        return
    active_take_manifest.notes = value.strip() or None
    persist_runtime_state()
    update_manifest_ui()
    ui.notify("note saved to take manifest", type="positive")


def _note_input_value() -> str:
    return (note_input.value or "") if note_input is not None else ""


def _save_note_on_blur(e) -> None:
    """Blur saves too — but only while recording: pre-REC typing belongs to the NEXT take (carried over at REC), not the stale active one."""
    m = active_take_manifest
    if m is not None and m.status == "recording":
        set_take_note(e.sender.value)


def build_device_card(cfg: DeviceConfig) -> None:
    state = device_states[cfg.id]
    with ui.card().classes("w-80"):
        ui.label(cfg.name).classes("text-h6")
        if cfg.mjpeg_url:
            ui.html(f'''
            <div style="position:relative;width:100%;border-radius:8px;overflow:hidden;background:#1e1e1e;min-height:180px;">
            <img src="/media/stream/{cfg.id}"
                 style="width:100%;display:block;"
                 onerror="var m=this.parentElement.querySelector('.reconnect-msg');
                   m.style.display='flex';
                   var self=this;
                   setTimeout(function(){{self.src='/media/stream/{cfg.id}?t='+Date.now();m.style.display='none'}},2000)">
              <div class="reconnect-msg"
                   style="position:absolute;inset:0;display:none;align-items:center;justify-content:center;
                          color:#888;font-size:14px;background:rgba(0,0,0,0.5);">Reconnecting…</div>
            </div>''')
        else:
            ui.space().style("height: 200px")
        status_refs[cfg.id] = ui.label("idle").classes("text-caption text-grey")
        info_refs[cfg.id] = ui.label(f"{cfg.type.value} | {cfg.role.value} | {cfg.host}").classes("text-caption text-grey-6")
        ui_links = cfg.ui_links or ([{"label": f"{cfg.name} UI", "url": cfg.ui_url}] if cfg.ui_url else [])
        link_style = "color:#8ab4f8;font-size:13px;"
        for link in ui_links:
            url = str(link.get("url", ""))
            label = str(link.get("label", f"{cfg.name} UI"))
            # sanitize=False: NiceGUI's default sanitizer strips target=_blank AND
            # onclick, which left href="#" links that opened the GUI itself
            if url.startswith("http"):
                ui.html(f'<a href="{url}" target="_blank" rel="noopener" '
                        f'style="{link_style}">{label} ↗</a>', sanitize=False)
            else:
                # bare port: resolve against whatever host serves the GUI (wifi + hotspot mode)
                ui.html(
                    f'<a href="#" target="_blank" rel="noopener" style="{link_style}" '
                    f"onclick=\"this.href='http://'+location.hostname+':{url}'\">{label} ↗</a>",
                    sanitize=False,
                )
        with ui.row().classes("w-full items-center gap-2"):
            ui.switch("ARM V", value=state.armed_video,
                      on_change=lambda e, did=cfg.id: set_arm(did, "video", e.value)).props("dense")
            ui.switch("ARM A", value=state.armed_audio,
                      on_change=lambda e, did=cfg.id: set_arm(did, "audio", e.value)).props("dense")
        if cfg.role in (DeviceRole.VIDEO, DeviceRole.HYBRID):
            with ui.row().classes("w-full items-center gap-2"):
                ui.select(["normal", "timelapse", "rolling"], value=state.capture_mode.value,
                          on_change=lambda e, did=cfg.id: set_mode(did, e.value)).props("dense").classes("w-40")
                param_label_refs[cfg.id] = ui.label(_param_label(state.capture_mode)).classes("text-caption text-grey-5")
                param_input_refs[cfg.id] = ui.number(value=state.mode_param, format="%.0f",
                                                     on_change=lambda e, did=cfg.id: set_mode_param(did, e.value)
                                                     ).props("dense").classes("w-24")
                if state.capture_mode is CaptureMode.NORMAL:
                    param_input_refs[cfg.id].disable()
        with ui.row().classes("w-full gap-2"):
            rec_prefix = {DeviceType.CINEPI: "CAM", DeviceType.ZYNTHIAN: "ZYN", DeviceType.DESKTOP: "DESK", DeviceType.ENC: "ENC"}[cfg.type]
            rec_label = f"{rec_prefix} REC"
            stop_label = f"{rec_prefix} STOP"
            button_refs[cfg.id] = ui.button(rec_label, on_click=lambda did=cfg.id: device_rec(did)).props("unelevated").classes("w-full").style(IDLE_BUTTON_STYLE)
            ui.button(stop_label, on_click=lambda did=cfg.id: device_stop(did)).props("unelevated").classes("w-full").style(IDLE_BUTTON_STYLE)


@ui.page("/")
def main_page() -> None:
    ui.add_css("body { background: #121212; color: #e0e0e0; }")

    with ui.header().classes("items-center justify-between").style("background: #1a1a1a;"):
        ui.label("vertov").classes("text-h6 font-bold")
        ui.label("control").classes("text-caption text-grey")

    with ui.row().classes("w-full items-start justify-center gap-8 q-mt-md"):
        for cfg in device_configs:
            build_device_card(cfg)

        with ui.card().classes("w-80"):
            ui.label("Master").classes("text-h6")
            ui.space().style("height: 200px")
            global master_status, master_start_btn, master_stop_btn
            master_status = ui.label("idle").classes("text-caption text-grey")
            ui.label("start/stop all enabled devices").classes("text-caption text-grey-6")
            with ui.row().classes("w-full gap-2"):
                master_start_btn = ui.button("START REC", on_click=start_all).props("unelevated").classes("w-full").style(IDLE_BUTTON_STYLE)
                master_stop_btn = ui.button("STOP REC", on_click=stop_all).props("unelevated").classes("w-full").style(IDLE_BUTTON_STYLE)
            note_input = ui.input("take note",
                                  value=(active_take_manifest.notes or "") if active_take_manifest else "")
            note_input.props("dense").classes("w-full")
            note_input.on("keydown.enter", lambda e: set_take_note(e.sender.value))
            note_input.on("blur", _save_note_on_blur)
            ui.label("Enter saves the note into the take manifest").classes("text-caption text-grey-5")
            with ui.row().classes("w-full items-center gap-2 q-mt-sm"):
                global recorder_mode_label_ref
                recorder_mode_label_ref = ui.label(f"recorder: {_recorder_mode_now()}").classes("text-subtitle2")
                ui.button("→ ENC", on_click=lambda: set_recorder_mode("enc")).props("dense outline")
                ui.button("→ RAW", on_click=lambda: set_recorder_mode("raw")).props("dense outline")
            ui.label("ENV = vertov-rec owns the camera; RAW = cinemate/cinepi-raw").classes("text-caption text-grey-5")

    with ui.row().classes("w-full items-start gap-4 q-mt-md"):
        with ui.card().classes("w-full"):
            ui.label("Device model").classes("text-subtitle2")
            global device_model_status
            device_model_status = ui.label("").classes("text-caption text-grey-5 whitespace-pre-wrap")
        with ui.card().classes("w-full"):
            ui.label("Active manifest").classes("text-subtitle2")
            global manifest_status
            manifest_status = ui.label("").classes("text-caption text-grey-5 whitespace-pre-wrap")

    update_device_model_ui()
    update_manifest_ui()
    ui.timer(0.5, poll_status)


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(host="0.0.0.0", port=8080, title="vertov", favicon="🎬", reload=False)
