# vertov GUI

Control webinterface for Cinemate camera + Zynthian synthesizer.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
sudo apt install python3-liblo
ln -sf /usr/lib/python3/dist-packages/liblo.*-linux-gnu.so .venv/lib/python3.11/site-packages/
.venv/bin/python main.py
```

Open http://<pi-ip>:8080 in a browser.

## Configuration

All config is set via environment variables (with defaults):

| Variable | Default | Description |
|---|---|---|
| `CINEMATE_REDIS_HOST` | `localhost` | Redis host for Cinemate |
| `CINEMATE_REDIS_PORT` | `6379` | Redis port |
| `CINEMATE_MJPEG_URL` | `http://127.0.0.1:8000/stream` | upstream fetched server-side; browser uses /media/stream/<device_id> |
| `ZYNTHIAN_HOST` | `10.40.0.10` | Zynthian IP/hostname |
| `ZYNTHIAN_OSC_PORT` | `1370` | Zynthian CUIA OSC port |
| `VERTOV_DEVICE_CONFIG` | `gui/devices.json` | Multi-device config file |
| `VERTOV_STATE_DIR` | `gui/state` | Runtime manifests and device state |

### Multi-device foundations

The GUI now includes the initial data model for scaling beyond one Cinepi and one Zynthian:

- `gui/devices.json` - device config
- `gui/vertov_models.py` - device config loader, take manifest schema, per-device state model
- `gui/vertov_pull.py` - workstation-side ingest helper
- `gui/ingest/config.json` - workstation ingest config

`main.py` now builds the device cards dynamically from the device config, persists runtime state to `gui/state/`, writes manifests to `gui/state/takes/`, and uses config-driven device lookup instead of hardcoded `cinepi_main` / `zynthian_main` assumptions.

## Systemd service

A service file is included at `gui/vertov-gui.service`. It starts the GUI on boot after Redis is available.

### Install

```bash
sudo ln -s /home/pi/vertov/gui/vertov-gui.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vertov-gui
```

### Manage

```bash
sudo systemctl status vertov-gui
sudo systemctl restart vertov-gui
journalctl -u vertov-gui -f
```

### Override environment

Edit the `Environment=` lines in the service file, or use a systemd override:

```bash
sudo systemctl edit vertov-gui
```

Then add e.g.:

```ini
[Service]
Environment=CINEMATE_MJPEG_URL=http://192.168.1.100:8000/stream
```

## Features

- Camera start/stop recording via Redis
- Zynthian audio start/stop recording via OSC/CUIA
- Live MJPEG camera preview with auto-reconnect
- Real-time status: FPS, buffer, storage, sensor

## Encoded recording (vertov-rec)

`vertov_rec.py` is a vertov-native H.264 recorder for the Pi, independent of cinemate/cinepi-raw.
It owns the camera through picamera2, software-encodes the main YUV420 stream with picamera2's
libav encoder (the Pi 5 has no hardware video encoder) and muxes MP4 through FfmpegOutput.
It appears in the GUI as the `pi_enc` device card (preview proxied via `/media/stream/pi_enc`).

Only one process can acquire a CSI camera at a time. Stop cinemate/cinepi-raw before
recording encoded takes — vertov-rec retries every 3 s and reports "camera unavailable"
on `venc:error` until the camera is free.

Redis contract (`venc:*`, same redis as cinemate):

| Key | Writer | Meaning |
|---|---|---|
| `venc:rec` | GUI | requested recording state, "1"/"0" |
| `venc:out_dir` | GUI | leg dir for the take; `main.mp4` is written inside |
| `venc:is_recording` | recorder | actual recording state |
| `venc:last_file` | recorder | last mp4 written |
| `venc:fps` | recorder | nominal frame rate |
| `venc:error` | recorder | last error, empty when healthy |

Environment: `VERTOV_ENC_WIDTH`/`VERTOV_ENC_HEIGHT` (1920x1080), `VERTOV_ENC_FPS` (25),
`VERTOV_ENC_BITRATE` (20000000), `VERTOV_ENC_PREVIEW` (1), `VERTOV_ENC_PREVIEW_PORT` (8002),
`VERTOV_ENC_PREVIEW_SIZE` (480x270), `VERTOV_ENC_AUDIO_DEVICE` (`plughw:CARD=II,DEV=0`, the RØDE VideoMic GO II).

Capture modes (same semantics as the cinepi stack, set per card in the GUI):
- `normal` — plain H.264 recording to `main.mp4`.
- `timelapse` — FrameRate = 1/interval; the mp4 stays real-time with sparse frames
  (manifest `interval_s`/`capture_fps`; post uses `capture_fps` for pacing).
- `rolling` — records `session.mp4` continuously; at STOP the recorder keeps only the last
  `window` seconds (`ffmpeg -sseof`, stream copy → `main.mp4`, session deleted) and publishes
  `venc:last_span_s`; the GUI rewrites the manifest `started_at`/`video_span_s` and post
  trims the audio tail (`sync_mode: tail`).

Audio: with ARM A armed the recorder captures a parallel 48 kHz mono s16 WAV to
`audio.wav` in the leg dir (ffmpeg ALSA capture; full session length in rolling mode).
Post picks it up in the audio chain (enc wav > zynthian > desktop mic).

Recorder-mode switch (Master card): `→ ENC` stops `cinemate-autostart` and starts
`vertov-rec`; `→ RAW` reverses it (`sudo -n systemctl`, pi has NOPASSWD). The switch refuses
while anything is recording.

### Install as a service

```bash
sudo ln -s /home/pi/vertov/gui/vertov-rec.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vertov-rec
```

The service runs on `/usr/bin/python3` (apt `python3-picamera2` + `python3-redis`), not the
GUI venv. cinemate installs its libcamera fork to `/usr/local`; apt `python3-libcamera` is
built against the distro libcamera 0.5.2 and will not load against the fork — the unit pins
`LD_LIBRARY_PATH=/usr/lib/aarch64-linux-gnu` so this process uses the distro libs while
cinepi-raw/cinemate keep the fork. Takes land in `/media/RAW/<take_id>_enc/main.mp4`;
`vertov_pull.py` fetches the leg dir like the desktop legs and `vertov_post.py full` remuxes
`proxy.mp4` (faststart) + `proxy_with_audio.mp4` without any DNG develop step.
