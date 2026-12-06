#!/usr/bin/env python3
"""vertov VSE builder — builds post/edit.blend from post/metadata.json.

Run inside Blender (headless or the Scripting editor):

    blender --background --python vertov_vse_build.py -- <take_dir>

Scene layout:
  ch1  proxy.mp4                    (the fast proxy render — the edit master)
  ch2  take audio (cinepi/zynthian wav; audio-only takes: desktop mic),
       input-offset for rolling takes
  ch3  webcam_with_audio.mp4        (mixed takes: desktop legs as one locked strip)

Scene carries the take context as custom properties (vertov_*) and an
H.264/AAC render preset so Ctrl-F12 renders the cut from this file.
Blender 4.4+ strips API with a <=4.3 fallback.
"""
import json
import sys
from pathlib import Path


def _take_dir_from_argv():
    if "--" in sys.argv:
        return Path(sys.argv[sys.argv.index("--") + 1])
    return None


def _strips(seq):
    s = getattr(seq, "strips", None)
    if s is None:
        s = seq.sequences  # Blender <= 4.3
    return s


def _strip_size(strip):
    """Movie strip dimensions across API variants; sane default if unknown."""
    try:
        el = strip.elements[0]
        w = getattr(el, "orig_width", None) or getattr(el, "width", None)
        h = getattr(el, "orig_height", None) or getattr(el, "height", None)
        if w and h:
            return int(w), int(h)
    except Exception:
        pass
    size = getattr(strip, "size", None)
    if size:
        return int(size[0]), int(size[1])
    return 1920, 1440


def main():
    import bpy

    take_dir = _take_dir_from_argv()
    if take_dir is None:
        raise RuntimeError("usage: blender --background --python vertov_vse_build.py -- <take_dir>")
    take_dir = Path(take_dir).resolve()
    meta = json.loads((take_dir / "post" / "metadata.json").read_text())
    post_dir = take_dir / "post"

    proxy = meta.get("proxy") or str(post_dir / "proxy.mp4")
    if not Path(proxy).exists():
        raise RuntimeError(f"proxy video missing: {proxy}")

    scene = bpy.context.scene
    scene.name = "vertov"
    eff_fps = float(meta.get("effective_fps") or 25.0)
    # rational fps: fps/fps_base with 1000x scale keeps sub-ppm accuracy
    scene.render.fps = max(1, round(eff_fps * 1000))
    scene.render.fps_base = 1000.0
    scene.frame_start = 1

    seq = scene.sequence_editor_create()
    strips = _strips(seq)

    video = strips.new_movie(name="proxy", filepath=str(proxy), channel=1, frame_start=1)
    width, height = _strip_size(video)
    scene.render.resolution_x = width
    scene.render.resolution_y = height
    scene.render.resolution_percentage = 100

    audio_file = meta.get("audio_file")
    if audio_file and Path(audio_file).exists():
        offset_f = round(float(meta.get("audio_offset_sec") or 0.0) * eff_fps)
        sound = strips.new_sound(
            name=f"audio_{meta.get('audio_source') or 'take'}",
            filepath=str(audio_file), channel=2, frame_start=1,
        )
        if offset_f > 0:
            # rolling takes: the audio strip must skip the discarded front
            try:
                sound.frame_offset_start = offset_f
            except (AttributeError, TypeError):
                print(f"note: could not set audio input offset ({offset_f} frames) — "
                      "audio starts untrimmed; align manually in the VSE")

    webcam = meta.get("webcam_with_audio")
    if webcam and Path(webcam).exists():
        strips.new_movie(name="desktop_webcam", filepath=str(webcam), channel=3, frame_start=1)

    scene["vertov_take_id"] = meta.get("take_id") or take_dir.name
    scene["vertov_note"] = meta.get("notes") or ""
    scene["vertov_audio_source"] = meta.get("audio_source") or ""
    scene["vertov_capture_mode"] = meta.get("capture_mode") or "normal"
    scene["vertov_cinepi_audio_intent"] = bool(meta.get("cinepi_audio_intent"))
    scene["vertov_warnings"] = " | ".join(meta.get("warnings") or [])

    r = scene.render
    # Blender 5.x: movie output is enabled via ffmpeg.format ('NO_FILE' = off);
    # image_settings.file_format is stills-only there now (no 'FFMPEG' item)
    r.ffmpeg.format = "MPEG4"
    r.ffmpeg.codec = "H264"
    r.ffmpeg.audio_codec = "AAC"
    r.ffmpeg.constant_rate_factor = "HIGH"
    r.ffmpeg.gopsize = 250

    out = post_dir / "edit.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(out), relative_remap=True)
    print(f"VSE project written: {out} "
          f"({width}x{height} @ {scene.render.fps}/{scene.render.fps_base:.0f} fps, "
          f"audio_source={meta.get('audio_source')})")


main()
