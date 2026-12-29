#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


BT709_BSF = "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1"


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, text=True, capture_output=True)


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def find_manifest(take_dir: Path) -> Path:
    path = take_dir / "manifest.json"
    if not path.exists():
        raise FileNotFoundError(f"manifest not found: {path}")
    return path


def find_cinepi_dir(take_dir: Path) -> Path | None:
    """Subset takes: video leg may be absent (audio-only take) — return None then."""
    matches = [p for p in take_dir.iterdir() if p.is_dir() and p.name.startswith("cinepi_main_")]
    if len(matches) > 1:
        raise RuntimeError(
            f"expected at most one cinepi directory in {take_dir}, found {len(matches)} "
            f"— if these are SSD fragmentation shards, run: vertov_post.py merge_cinepi {take_dir}"
        )
    if not matches:
        return None
    cinepi_dir = matches[0]
    if not any(cinepi_dir.glob("*.dng")):
        nested = [p for p in cinepi_dir.iterdir() if p.is_dir()]
        if len(nested) == 1 and any(nested[0].glob("*.dng")):
            cinepi_dir = nested[0]
    return cinepi_dir


def find_audio_file(take_dir: Path) -> Path | None:
    """Subset takes: audio leg may be absent (video-only take) — return None then."""
    matches = [p for p in take_dir.iterdir() if p.is_file() and p.name.startswith("zynthian_main_") and p.suffix.lower() == ".wav"]
    if len(matches) > 1:
        raise RuntimeError(f"expected at most one zynthian wav in {take_dir}, found {len(matches)}")
    return matches[0] if matches else None


def find_cinepi_audio(cinepi_dir: Path) -> Path | None:
    """Cinemate's own audio recording (e.g. <dirname>.wav / cam0.wav) inside the DNG dir."""
    wavs = sorted(p for p in cinepi_dir.glob("*.wav") if p.is_file())
    if len(wavs) > 1:
        raise RuntimeError(f"expected at most one cinepi-side wav in {cinepi_dir}, found {len(wavs)}")
    return wavs[0] if wavs else None


def find_desktop_leg(take_dir: Path) -> dict[str, Any] | None:
    """Desktop legs are rsynced as desktop_main_<dirname>/ holding webcam.mkv and/or mic.wav."""
    for d in sorted(take_dir.glob("desktop_main_*")):
        if not d.is_dir():
            continue
        webcam = d / "webcam.mkv"
        mic = d / "mic.wav"
        if webcam.exists() or mic.exists():
            return {"dir": d, "webcam": webcam if webcam.exists() else None, "mic": mic if mic.exists() else None}
    return None


def find_enc_leg(take_dir: Path) -> dict[str, Any] | None:
    """Encoded-recorder legs are rsynced as pi_enc_<take_id>_enc/ holding main.mp4 (vertov-rec)."""
    for d in sorted(take_dir.iterdir()):
        if d.is_dir() and d.name.endswith("_enc") and (d / "main.mp4").is_file():
            return {"dir": d, "mp4": d / "main.mp4"}
    return None


def ffprobe_fps(path: Path) -> float | None:
    cp = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ])
    try:
        num, den = cp.stdout.strip().split("/")
        rate = float(num) / float(den)
        return rate if rate > 0 else None
    except (ValueError, TypeError, ZeroDivisionError):
        return None


def detect_fps(manifest: dict[str, Any]) -> float | None:
    fps = None
    for device in manifest.get("devices", []):
        if device.get("device_type") in ("cinepi", "enc"):
            fps = device.get("metadata", {}).get("fps")
            if fps is not None:
                break
    return float(fps) if fps is not None else None


def manifest_span(manifest: dict[str, Any]) -> float | None:
    """Fallback rolling span: stopped_at minus the rewritten started_at (= first kept frame)."""
    try:
        start = manifest.get("started_at")
        stop = manifest.get("stopped_at")
        if not start or not stop:
            return None
        from datetime import datetime
        t0 = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(str(stop).replace("Z", "+00:00"))
        span = (t1 - t0).total_seconds()
        return span if span > 0 else None
    except (ValueError, TypeError):
        return None


def ffprobe_duration(path: Path) -> float:
    cp = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ])
    return float(cp.stdout.strip())


def inspect_take(take_dir: Path) -> dict[str, Any]:
    manifest = load_json(find_manifest(take_dir))
    cinepi_dir = find_cinepi_dir(take_dir)
    zynthian_wav = find_audio_file(take_dir)
    cinepi_wav = find_cinepi_audio(cinepi_dir) if cinepi_dir is not None else None
    desktop = find_desktop_leg(take_dir)
    desktop_webcam = desktop["webcam"] if desktop else None
    desktop_mic = desktop["mic"] if desktop else None
    enc_leg = find_enc_leg(take_dir)
    enc_mp4 = enc_leg["mp4"] if enc_leg else None
    enc_wav = next(iter(sorted(enc_leg["dir"].glob("*.wav"))), None) if enc_leg else None

    # Audio priority for the cinepi proxy: the camera's own wav, then the zynthian leg.
    # The desktop mic never serves the cinepi proxy — it pairs with the desktop
    # webcam leg (own mux). Exception: audio-only takes, where the desktop mic IS
    # the take (no cinepi video, no webcam).
    warnings: list[str] = []
    if cinepi_wav is not None:
        audio_file, audio_source = cinepi_wav, "cinepi"
    elif enc_wav is not None:
        audio_file, audio_source = enc_wav, "enc"
    elif zynthian_wav is not None:
        audio_file, audio_source = zynthian_wav, "zynthian"
    elif desktop_webcam is None and desktop_mic is not None:
        audio_file, audio_source = desktop_mic, "desktop_mic"
    else:
        audio_file, audio_source = None, None

    entry = next((d for d in manifest.get("devices", []) if d.get("device_type") in ("cinepi", "enc")), None)
    cinepi_audio_intent = bool((entry or {}).get("armed_audio"))
    if entry is not None and entry.get("device_type") == "enc":
        if cinepi_audio_intent and enc_wav is None and enc_leg is not None:
            warnings.append("enc audio armed (intent) but no wav in the enc leg dir — rendering video-only")
    elif cinepi_audio_intent and cinepi_wav is None and cinepi_dir is not None:
        warnings.append(
            "cinepi audio armed (intent) but no cinepi wav in the DNG dir — rendering video-only"
        )
    if cinepi_dir is None and desktop_webcam is None and enc_mp4 is None and audio_file is None:
        raise RuntimeError("take has neither a video nor an audio leg")
    mode = (entry or {}).get("capture_mode", "normal")
    params = (entry or {}).get("mode_params") or {}
    fps = detect_fps(manifest)
    dng_files = sorted(cinepi_dir.glob("*.dng")) if cinepi_dir is not None else []
    frame_count = len(dng_files)
    if cinepi_dir is not None and frame_count == 0:
        raise RuntimeError(f"no dng files found in {cinepi_dir}")
    audio_duration = ffprobe_duration(audio_file) if audio_file is not None else None

    if cinepi_dir is None and enc_mp4 is not None:
        # encoded-recorder take: fixed-fps H.264 mp4 — its own container is the truth
        effective_fps = ffprobe_fps(enc_mp4)
        video_duration = ffprobe_duration(enc_mp4)
        if mode == "timelapse":
            # sparse wallclock frames: sparse-frame r_frame_rate is unreliable, the manifest's
            # capture_fps is the intended pacing (video stays real-time like the cinepi TL path)
            cap = params.get("capture_fps")
            if cap:
                effective_fps = float(cap)
        frame_count = round(video_duration * effective_fps) if (effective_fps and video_duration) else 0
        sync_mode = "tail" if mode == "rolling" else "enc_copy"
    elif cinepi_dir is None and desktop_webcam is not None:
        # desktop-only take: the webcam mkv is the video — container-faithful copy, no fps derivation
        effective_fps = ffprobe_fps(desktop_webcam)
        video_duration = ffprobe_duration(desktop_webcam)
        sync_mode = "desktop_copy"
    elif mode == "timelapse":
        # Interval-clocked video: audio is recorded real-time alongside and is
        # NOT the sync master here — the capture fps comes from the manifest.
        capture_fps = float(params.get("capture_fps") or 0.0) or (1.0 / float(params.get("interval_s") or 1.0))
        effective_fps = capture_fps
        video_duration = frame_count / effective_fps if effective_fps > 0 else 0.0
        sync_mode = "align_start"
    elif mode == "rolling":
        # Video covers only the kept tail; audio covers the whole session.
        span = float(params.get("video_span_s") or 0.0) or manifest_span(manifest) or 0.0
        if span <= 0:
            raise RuntimeError("rolling take: no video_span_s in manifest and no span derivable")
        effective_fps = frame_count / span
        video_duration = span
        sync_mode = "tail"
    else:
        # The audio clock is the sync master: derive the encoded frame rate from
        # frame count and audio duration so the rendered video lasts exactly as
        # long as the recorded audio. Manifest fps metadata can be wrong (e.g.
        # cinemate stamps fps_actual=24 while the sensor captured 25.0) and frame
        # pacing jitters mid-take, so any fixed fps label drifts against the audio.
        effective_fps = frame_count / audio_duration if (audio_duration and audio_duration > 0) else fps
        video_duration = frame_count / effective_fps if effective_fps and effective_fps > 0 else 0.0
        sync_mode = "align_start"

    if cinepi_dir is not None and (not effective_fps or effective_fps <= 0):
        raise RuntimeError("cannot determine frame rate for rendering")

    audio_offset = 0.0
    if mode == "rolling" and audio_duration and video_duration:
        audio_offset = max(0.0, audio_duration - video_duration)

    return {
        "take_id": manifest["take_id"],
        "take_dir": str(take_dir),
        "notes": manifest.get("notes"),
        "cinepi_dir": str(cinepi_dir) if cinepi_dir else None,
        "desktop_webcam": str(desktop_webcam) if desktop_webcam else None,
        "desktop_mic": str(desktop_mic) if desktop_mic else None,
        "enc_leg_dir": str(enc_leg["dir"]) if enc_leg else None,
        "enc_mp4": str(enc_mp4) if enc_mp4 else None,
        "audio_file": str(audio_file) if audio_file else None,
        "audio_source": audio_source,
        "cinepi_audio_intent": cinepi_audio_intent,
        "warnings": warnings,
        "capture_mode": mode,
        "mode_params": params,
        "sync_mode": sync_mode,
        "fps": fps,
        "effective_fps": round(effective_fps, 6) if effective_fps and effective_fps > 0 else None,
        "frame_count": frame_count,
        "video_duration_sec": video_duration,
        "audio_duration_sec": audio_duration,
        "audio_offset_sec": round(audio_offset, 3),
    }


def ensure_post_dir(take_dir: Path) -> Path:
    post_dir = take_dir / "post"
    post_dir.mkdir(parents=True, exist_ok=True)
    return post_dir


def render_proxy(take_dir: Path) -> Path:
    info = inspect_take(take_dir)
    if not info["cinepi_dir"]:
        raise RuntimeError("no DNG video leg in this take (audio-only, or enc take — use 'mux'/'full')")
    cinepi_dir = Path(info["cinepi_dir"])
    post_dir = ensure_post_dir(take_dir)
    proxy = post_dir / "proxy.mp4"
    first_dng = min(cinepi_dir.glob("*.dng"))
    dng_seq = cinepi_dir / f"{first_dng.stem.rsplit('_', 1)[0]}_%09d.dng"
    run([
        "ffmpeg", "-y",
        "-framerate", f"{info['effective_fps']:.6f}",
        "-start_number", "0",
        "-i", str(dng_seq),
        "-vf", "scale=1920:-2",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        # BT.709 VUI: output flags don't survive this ffmpeg's mp4/x264 path — bsf is proven
        "-bsf:v", BT709_BSF,
        str(proxy),
    ])
    return proxy


def render_lossless(take_dir: Path) -> Path:
    info = inspect_take(take_dir)
    if not info["cinepi_dir"]:
        raise RuntimeError("no DNG video leg in this take (audio-only, or enc take — use 'mux'/'full')")
    cinepi_dir = Path(info["cinepi_dir"])
    post_dir = ensure_post_dir(take_dir)
    lossless = post_dir / "lossless.mkv"
    first_dng = min(cinepi_dir.glob("*.dng"))
    dng_seq = cinepi_dir / f"{first_dng.stem.rsplit('_', 1)[0]}_%09d.dng"
    run([
        "ffmpeg", "-y",
        "-framerate", f"{info['effective_fps']:.6f}",
        "-start_number", "0",
        "-i", str(dng_seq),
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-qp", "0",
        "-pix_fmt", "yuv420p",
        "-bsf:v", BT709_BSF,
        str(lossless),
    ])
    return lossless


def _mux_video_audio(info: dict[str, Any], video_file: Path, post_dir: Path, out_name: str, audio_codec: str) -> Path:
    output = post_dir / out_name
    cmd = ["ffmpeg", "-y", "-i", str(video_file)]
    if info["audio_file"]:
        # rolling/tail sync: trim the audio front so it ends with the kept video tail
        if info["audio_offset_sec"] > 0.05:
            cmd += ["-ss", f"{info['audio_offset_sec']:.3f}", "-i", str(info["audio_file"])]
        else:
            cmd += ["-i", str(info["audio_file"])]
        cmd += ["-c:v", "copy", "-c:a", audio_codec]
        # -shortest must only trim when the AUDIO drives pacing (normal/rolling:
        # audio is the sync master, video fits it). Timelapse video is paced at
        # capture_fps and is LONGER than the audio window by design — -shortest
        # there silently drops frames (verified 2026-12-09: 391/1028 lost).
        video_dur = info.get("video_duration_sec") or 0.0
        audio_dur = info.get("audio_duration_sec") or 0.0
        if not (video_dur > audio_dur > 0):
            cmd.append("-shortest")
    else:
        output = post_dir / out_name.replace("_with_audio", "_video_only")
        cmd += ["-c:v", "copy"]
    cmd += [str(output)]
    run(cmd)
    return output


def _add_desktop_deliverables(info: dict[str, Any], post_dir: Path, metadata: dict[str, Any]) -> None:
    """Mixed takes: carry the desktop legs into post/ so everything ships together."""
    for key, name in (("desktop_webcam", "webcam.mkv"), ("desktop_mic", "mic.wav")):
        src = info.get(key)
        if not src:
            continue
        dst = post_dir / name
        if Path(src).resolve() != dst.resolve():
            run(["cp", src, str(dst)])
        metadata[f"{key}_src"] = src
        metadata[key] = str(dst)
    # the desktop mic pairs with the desktop video, never with the main proxy —
    # give the desktop legs their own deliverable
    webcam_out = None
    if info.get("desktop_webcam") and info.get("desktop_mic"):
        webcam_proxy = post_dir / "webcam.mp4"
        run(["ffmpeg", "-y", "-i", info["desktop_webcam"], "-c", "copy",
             "-movflags", "+faststart", "-f", "mp4", str(webcam_proxy)])
        desktop_info = info | {"audio_file": info["desktop_mic"], "audio_offset_sec": 0.0}
        webcam_out = _mux_video_audio(desktop_info, webcam_proxy, post_dir, "webcam_with_audio.mp4", "aac")
    metadata["webcam_with_audio"] = str(webcam_out) if webcam_out else None


def mux_audio(take_dir: Path) -> Path:
    info = inspect_take(take_dir)
    post_dir = ensure_post_dir(take_dir)
    if not info["cinepi_dir"] and info.get("enc_mp4"):
        # encoded-recorder take: the mp4 IS the video — container-faithful remux, attach audio
        proxy = post_dir / "proxy.mp4"
        run(["ffmpeg", "-y", "-i", info["enc_mp4"], "-c", "copy",
             "-movflags", "+faststart", "-f", "mp4", str(proxy)])
        output = _mux_video_audio(info, proxy, post_dir, "proxy_with_audio.mp4", "aac")
        metadata = info | {
            "proxy": str(proxy),
            "proxy_with_audio": str(output),
            "sync_mode": info["sync_mode"],
        }
        _add_desktop_deliverables(info, post_dir, metadata)
        for w in info.get("warnings", []):
            print(f"WARNING: {w}")
        (post_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        return output
    if not info["cinepi_dir"] and info["desktop_webcam"]:
        # desktop-only take: the webcam mkv IS the video — container-faithful remux, attach audio
        proxy = post_dir / "proxy.mp4"
        run(["ffmpeg", "-y", "-i", info["desktop_webcam"], "-c", "copy",
             "-movflags", "+faststart", "-f", "mp4", str(proxy)])
        output = _mux_video_audio(info, proxy, post_dir, "proxy_with_audio.mp4", "aac")
        metadata = info | {
            "proxy": str(proxy),
            "proxy_with_audio": str(output),
            "sync_mode": info["sync_mode"],
        }
        (post_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        return output
    if not info["cinepi_dir"]:
        # audio-only take: nothing to mux; carry the wav into post/
        output = post_dir / "audio_only.wav"
        if info["audio_file"]:
            run(["cp", str(info["audio_file"]), str(output)])
        metadata = info | {"audio_only": str(output) if info["audio_file"] else None, "sync_mode": "audio_only"}
        (post_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        return output
    proxy = post_dir / "proxy.mp4"
    if not proxy.exists():
        render_proxy(take_dir)
    output = _mux_video_audio(info, proxy, post_dir, "proxy_with_audio.mp4", "aac")
    metadata = info | {
        "proxy": str(proxy),
        "proxy_with_audio": str(output),
        "sync_mode": info["sync_mode"],
    }
    _add_desktop_deliverables(info, post_dir, metadata)
    for w in info.get("warnings", []):
        print(f"WARNING: {w}")
    (post_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    return output


def mux_audio_lossless(take_dir: Path) -> Path:
    info = inspect_take(take_dir)
    post_dir = ensure_post_dir(take_dir)
    if not info["cinepi_dir"]:
        raise RuntimeError("no DNG video leg in this take (audio-only, or enc take — use 'mux'/'full')")
    lossless = post_dir / "lossless.mkv"
    if not lossless.exists():
        render_lossless(take_dir)
    output = _mux_video_audio(info, lossless, post_dir, "lossless_with_audio.mkv", "flac")
    metadata_path = post_dir / "metadata.json"
    metadata = load_json(metadata_path) if metadata_path.exists() else info
    metadata.update({
        "lossless": str(lossless),
        "lossless_with_audio": str(output),
        "sync_mode": info["sync_mode"],
    })
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n")
    return output


def develop_frames(dng_files: list[Path], develop_dir: Path, jobs: int, im_bin: str) -> list[Path]:
    """Develop DNGs to 16-bit PNGs in parallel (magick/convert via libraw: demosaic + AsShotNeutral WB)."""
    develop_dir.mkdir(parents=True, exist_ok=True)

    def one(item: tuple[int, Path]) -> Path | None:
        i, src = item
        out = develop_dir / f"{i:09d}.png"
        if out.exists() and out.stat().st_size > 0:
            return out  # resume: skip already-developed frames
        try:
            run([im_bin, str(src), "-depth", "16", str(out)])
        except subprocess.CalledProcessError as exc:
            tail = ((exc.stderr or "").strip().splitlines() or ["?"])[-1]
            print(f"WARNING: develop failed for frame {i:09d} ({src.name}): {tail}")
            if out.exists():
                out.unlink()
            return None
        return out

    with ThreadPoolExecutor(max_workers=jobs) as ex:
        results = list(ex.map(one, enumerate(dng_files)))

    failed = [i for i, r in enumerate(results) if r is None]
    if failed:
        developed = {i: r for i, r in enumerate(results) if r is not None}
        filled = 0
        for i in failed:
            prev = max((j for j in developed if j < i), default=None)
            nxt = min((j for j in developed if j > i), default=None)
            src_i = prev if prev is not None else nxt
            if src_i is None:
                continue  # no developed frame at all; encode will fail loudly
            out = develop_dir / f"{i:09d}.png"
            shutil.copyfile(developed[src_i], out)
            developed[i] = out
            filled += 1
        print(f"WARNING: {len(failed)} corrupt/unreadable frame(s); filled {filled} gap(s) by holding nearest good frame")
    return [r for r in results if r is not None]


def render_quality(take_dir: Path, *, jobs: int = 0, develop_dir: Path | None = None,
                   keep_developed: bool = False, vf: str | None = None) -> Path:
    """Full-quality render: ImageMagick/libraw develop -> 16-bit encode -> BT.709."""
    info = inspect_take(take_dir)
    if not info["cinepi_dir"]:
        raise RuntimeError("no DNG video leg in this take (audio-only, or enc take — use 'mux'/'full')")
    im_bin = shutil.which("magick") or shutil.which("convert")
    if im_bin is None:
        raise RuntimeError("quality render needs ImageMagick (magick/convert with DNG support) — install it or use the fast preview")
    dng_files = sorted(Path(info["cinepi_dir"]).glob("*.dng"))
    develop_dir = develop_dir or Path(info["take_dir"]) / "developed"
    print(f"develop: {len(dng_files)} frames -> {develop_dir} (~{len(dng_files) * 14 / 1000:.1f} GB PNGs, {im_bin}, {jobs} jobs)")
    outs = develop_frames(dng_files, develop_dir, jobs or (os.cpu_count() or 4), im_bin)
    post_dir = ensure_post_dir(take_dir)
    quality = post_dir / "quality.mp4"
    filter_chain = (vf or "scale=1920:-2") + ",format=yuv420p"
    run([
        "ffmpeg", "-y",
        "-framerate", f"{info['effective_fps']:.6f}",
        "-start_number", "0",
        "-i", str(develop_dir / "%09d.png"),
        "-vf", filter_chain,
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-bsf:v", BT709_BSF,
        str(quality),
    ])
    if not keep_developed:
        shutil.rmtree(develop_dir, ignore_errors=True)
    return quality


def cmd_quality(args):
    take_dir = Path(args.take_dir)
    info = inspect_take(take_dir)
    quality = render_quality(take_dir, jobs=args.jobs,
                             develop_dir=Path(args.develop_dir) if args.develop_dir else None,
                             keep_developed=args.keep_developed, vf=args.vf)
    post_dir = ensure_post_dir(take_dir)
    output = _mux_video_audio(info, quality, post_dir, "quality_with_audio.mp4", "aac")
    metadata_path = post_dir / "metadata.json"
    metadata = load_json(metadata_path) if metadata_path.exists() else info
    metadata.update({
        "quality": str(quality),
        "quality_with_audio": str(output),
        "renderer": "imagemagick/libraw develop + x264 medium",
        "vf": args.vf or "scale=1920:-2",
        "sync_mode": info["sync_mode"],
    })
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n")
    print(output)


def cmd_inspect(args):
    print(json.dumps(inspect_take(Path(args.take_dir)), indent=2))


def build_vse_project(take_dir: Path) -> Path | None:
    """Blender VSE project (post/edit.blend) via headless blender; None if unavailable."""
    blender = shutil.which("blender")
    if blender is None:
        print("blender not found — skipping VSE project (run 'vse' on a machine with blender)")
        return None
    meta_path = take_dir / "post" / "metadata.json"
    if not meta_path.exists():
        meta_path.write_text(json.dumps(inspect_take(take_dir), indent=2) + "\n")
    builder = Path(__file__).with_name("vertov_vse_build.py")
    try:
        cp = run([blender, "--background", "--python", str(builder), "--", str(take_dir)])
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or "").splitlines()[-5:]
        print("VSE build failed:", *tail, sep="\n  ")
        return None
    for line in cp.stdout.splitlines():
        if "VSE project" in line or "note:" in line or "Error" in line:
            print(line)
    blend = take_dir / "post" / "edit.blend"
    if blend.exists():
        return blend
    tail = (cp.stderr or "").splitlines()[-6:]
    if tail:
        print("VSE build failed (blender stderr):", *tail, sep="\n  ")
    return None


def cmd_vse(args):
    blend = build_vse_project(Path(args.take_dir))
    if blend:
        print(blend)


def cmd_proxy(args):
    print(render_proxy(Path(args.take_dir)))


def cmd_mux(args):
    print(mux_audio(Path(args.take_dir)))


def cmd_full(args):
    take_dir = Path(args.take_dir)
    info = inspect_take(take_dir)
    if info["cinepi_dir"]:
        render_proxy(take_dir)
    print(mux_audio(take_dir))
    build_vse_project(take_dir)


def cmd_lossless(args):
    render_lossless(Path(args.take_dir))
    print(mux_audio_lossless(Path(args.take_dir)))


def cmd_merge_cinepi(args):
    """Merge fragmented cinemate dirs (SSD hiccup fallout) into the largest one.

    A flaky SSD makes cinemate open a fresh folder per failed write, turning one
    take into dozens of 1-frame dirs. Dir names embed the timestamp, so lexical
    order is chronological; all DNGs are renumbered sequentially into the largest
    fragment (which keeps the camera wav) and the emptied fragments are removed.
    """
    take_dir = Path(args.take_dir)
    frags = sorted(d for d in take_dir.glob("cinepi_main_*") if d.is_dir())
    if len(frags) <= 1:
        print(f"nothing to merge ({len(frags)} cinepi dir(s))")
        return

    def dngs(d: Path) -> list[Path]:
        return sorted(d.glob("*.dng"))

    target = max(frags, key=lambda f: len(dngs(f)))
    staging = target / ".merge_staging"
    staging.mkdir(exist_ok=True)
    for x in dngs(target):
        x.rename(staging / x.name)
    ordered: list[Path] = []
    for frag in frags:
        src = staging if frag == target else frag
        ordered.extend(sorted(src.glob("*.dng")))
    for i, x in enumerate(ordered):
        # keep the cinemate naming convention <dirname>_<index>.dng — the image2
        # render pattern is derived from the first file's name (b93afa1)
        x.rename(target / f"{target.name}_{i:09d}.dng")
    for frag in frags:
        if frag != target:
            for stray in list(frag.iterdir()):
                shutil.move(str(stray), target / stray.name)
            frag.rmdir()
    staging.rmdir()
    print(f"merged {len(frags)} fragment dirs into {target.name}: {len(ordered)} dngs renumbered")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    for name, func in (("inspect", cmd_inspect), ("proxy", cmd_proxy), ("mux", cmd_mux), ("full", cmd_full), ("lossless", cmd_lossless), ("vse", cmd_vse), ("merge_cinepi", cmd_merge_cinepi)):
        sp = sub.add_parser(name)
        sp.add_argument("take_dir")
        sp.set_defaults(func=func)

    quality = sub.add_parser("quality", help="full-quality render: ImageMagick/libraw develop -> 16-bit encode -> BT.709 (desktop only, needs magick)")
    quality.add_argument("take_dir")
    quality.add_argument("--jobs", type=int, default=0, help="parallel develop jobs (0 = cpu count)")
    quality.add_argument("--develop-dir", default=None, help="where to write developed PNGs (default: take_dir/developed)")
    quality.add_argument("--keep-developed", action="store_true", help="keep the ~14 MB/frame PNGs after encoding")
    quality.add_argument("--vf", default=None, help="extra video filter chain (runs at 16-bit, before format=yuv420p)")
    quality.set_defaults(func=cmd_quality)
    return p


if __name__ == "__main__":
    args = build_parser().parse_args()
    args.func(args)
