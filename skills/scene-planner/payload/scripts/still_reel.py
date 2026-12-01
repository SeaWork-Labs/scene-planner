#!/usr/bin/env python3
"""Assemble local still images into an MP4. No generation or network access."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


class ReelInputError(ValueError):
    """The request cannot be rendered as supplied."""


class ReelMediaError(RuntimeError):
    """A media process failed or produced an unexpected result."""


def vg_run(vg_argv):
    try:
        vg_process = subprocess.run(
            vg_argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=300, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as vg_problem:
        raise ReelMediaError(str(vg_problem)) from vg_problem
    if vg_process.returncode:
        raise ReelMediaError(vg_process.stderr[-2000:].strip() or "Media command failed")
    return vg_process.stdout


def vg_probe(vg_binary, vg_media):
    return json.loads(vg_run([
        vg_binary, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-count_frames", "-show_entries",
        "stream=codec_type,codec_name,nb_read_frames,width,height,duration,r_frame_rate:format=duration",
        "-of", "json", str(vg_media),
    ]))


def vg_local(vg_value, vg_origin, vg_suffixes):
    if not isinstance(vg_value, str) or not vg_value.strip():
        raise ReelInputError("Expected a nonempty local file path")
    if "://" in vg_value or vg_value.startswith(("\\\\", "//")) or any(
        ord(vg_symbol) < 32 for vg_symbol in vg_value
    ):
        raise ReelInputError("URLs, network shares, device paths and control characters are unsupported")
    vg_path = Path(vg_value).expanduser()
    if ":" in vg_value[len(vg_path.drive):]:
        raise ReelInputError("Protocol and alternate-stream paths are unsupported")
    if not vg_path.is_absolute():
        vg_path = vg_origin / vg_path
    if vg_path.suffix.lower() not in vg_suffixes or not vg_path.is_file():
        raise ReelInputError(f"Missing or unsupported local file: {vg_path}")
    vg_resolved = vg_path.resolve()
    if str(vg_resolved).startswith(("\\\\", "//")):
        raise ReelInputError("Resolved paths must remain on local storage")
    return vg_resolved


def vg_unique(vg_pairs):
    vg_object = {}
    for vg_label, vg_value in vg_pairs:
        if vg_label in vg_object:
            raise ReelInputError(f"Duplicate JSON field: {vg_label}")
        vg_object[vg_label] = vg_value
    return vg_object


def vg_load(vg_plan):
    if vg_plan.stat().st_size > 1024 * 1024:
        raise ReelInputError("Plan exceeds 1 MiB")
    vg_spec = json.loads(vg_plan.read_text(encoding="utf-8-sig"), object_pairs_hook=vg_unique)
    vg_required = {"frame_box", "clock_rate", "fit_policy", "cut_list"}
    if not isinstance(vg_spec, dict) or not vg_required <= vg_spec.keys():
        raise ReelInputError("Missing required plan fields")
    if vg_spec.keys() - vg_required - {"soundtrack_file"}:
        raise ReelInputError("Unknown plan fields")
    vg_box = vg_spec["frame_box"]
    if not isinstance(vg_box, list) or len(vg_box) != 2 or any(
        type(vg_edge) is not int or not 64 <= vg_edge <= 4096 or vg_edge % 2
        for vg_edge in vg_box
    ) or math.prod(vg_box) > 4096 * 2160:
        raise ReelInputError("frame_box needs two even dimensions within the supported limits")
    vg_clock = vg_spec["clock_rate"]
    if type(vg_clock) is not int or not 1 <= vg_clock <= 60:
        raise ReelInputError("clock_rate must be an integer from 1 to 60")
    if vg_spec["fit_policy"] not in ("contain", "cover"):
        raise ReelInputError("fit_policy must be contain or cover")
    if not isinstance(vg_spec["cut_list"], list) or not 1 <= len(vg_spec["cut_list"]) <= 120:
        raise ReelInputError("cut_list must contain 1 to 120 stills")
    vg_cuts = []
    for vg_cut in vg_spec["cut_list"]:
        if not isinstance(vg_cut, dict) or set(vg_cut) != {"visual_file", "screen_time"}:
            raise ReelInputError("Each cut needs exactly visual_file and screen_time")
        vg_hold = vg_cut["screen_time"]
        if type(vg_hold) not in (float, int) or not math.isfinite(vg_hold) or not 0 < vg_hold <= 600:
            raise ReelInputError("screen_time must be finite, positive and at most 600 seconds")
        vg_ticks = math.floor(vg_hold * vg_clock + 0.5)
        if vg_ticks < 1:
            raise ReelInputError("Each cut must occupy at least one rounded frame")
        vg_picture = vg_local(vg_cut["visual_file"], vg_plan.parent, {".png", ".jpg", ".jpeg", ".webp", ".bmp"})
        vg_cuts.append((vg_picture, vg_ticks))
    vg_total = sum(vg_ticks for _, vg_ticks in vg_cuts)
    if vg_total > 600 * vg_clock:
        raise ReelInputError("Rounded runtime exceeds 600 seconds")
    vg_sound = None
    if "soundtrack_file" in vg_spec:
        vg_sound = vg_local(vg_spec["soundtrack_file"], vg_plan.parent, {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"})
    return vg_box, vg_clock, vg_spec["fit_policy"], vg_cuts, vg_total, vg_sound


def vg_render(vg_plan, vg_destination):
    vg_box, vg_clock, vg_fit, vg_cuts, vg_total, vg_sound = vg_load(vg_plan)
    if vg_destination.suffix.lower() != ".mp4" or not vg_destination.parent.is_dir():
        raise ReelInputError("Target must be an .mp4 in an existing directory")
    if os.path.lexists(vg_destination):
        raise ReelInputError("Target already exists; choose a new filename")
    vg_encoder = shutil.which("ffmpeg")
    vg_inspector = shutil.which("ffprobe")
    if not vg_encoder or not vg_inspector:
        raise ReelInputError("ffmpeg and ffprobe must be available on PATH")
    for vg_picture, _ in vg_cuts:
        vg_still_streams = vg_probe(vg_inspector, vg_picture).get("streams", [])
        if len(vg_still_streams) != 1:
            raise ReelInputError(f"Expected one still-image stream: {vg_picture}")
        vg_still = vg_still_streams[0]
        if vg_still.get("codec_name") not in {"png", "mjpeg", "webp", "bmp"} or vg_still.get("nb_read_frames") != "1":
            raise ReelInputError(f"Not a supported single-frame image: {vg_picture}")
        if vg_still.get("width", 0) * vg_still.get("height", 0) > 50_000_000:
            raise ReelInputError("Input image exceeds 50 megapixels")
    vg_seconds = vg_total / vg_clock
    if vg_sound:
        vg_audio_probe = vg_probe(vg_inspector, vg_sound)
        vg_audio_streams = [vg_stream for vg_stream in vg_audio_probe.get("streams", []) if vg_stream.get("codec_type") == "audio"]
        if len(vg_audio_streams) != 1:
            raise ReelInputError("Soundtrack must contain exactly one audio stream")
        vg_audio_length = float(vg_audio_probe.get("format", {}).get("duration", "nan"))
        if not math.isfinite(vg_audio_length) or vg_audio_length <= 0:
            raise ReelInputError("Cannot determine soundtrack duration")
        if vg_audio_length > vg_seconds + 1 / vg_clock:
            raise ReelInputError("Soundtrack is longer than the film; adjust timing before rendering")
    vg_wide, vg_tall = vg_box
    vg_scale_mode = "decrease" if vg_fit == "contain" else "increase"
    vg_filter = (
        "[0:v]scale=w='max(2,trunc(iw*sar/2)*2)':h=ih,setsar=1,"
        f"scale={vg_wide}:{vg_tall}:force_original_aspect_ratio={vg_scale_mode}:force_divisible_by=2,format=rgba"
    )
    if vg_fit == "cover":
        vg_filter += f",crop={vg_wide}:{vg_tall}"
    vg_filter += (
        f"[fg];color=c=black:s={vg_wide}x{vg_tall}:r={vg_clock}[bg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1,setsar=1,format=yuv420p[composed]"
    )
    with tempfile.TemporaryDirectory(prefix="reel-work-", dir=vg_destination.parent) as vg_workdir:
        vg_scratch = Path(vg_workdir)
        vg_playlist = []
        for vg_ordinal, (vg_picture, vg_ticks) in enumerate(vg_cuts):
            vg_segment = vg_scratch / f"piece-{vg_ordinal:04d}.mp4"
            vg_run([
                vg_encoder, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                "-protocol_whitelist", "file,pipe", "-loop", "1", "-framerate", str(vg_clock),
                "-i", str(vg_picture), "-filter_complex", vg_filter, "-map", "[composed]",
                "-frames:v", str(vg_ticks), "-an", "-c:v", "libx264", "-preset", "fast",
                "-crf", "20", "-pix_fmt", "yuv420p", "-r", str(vg_clock),
                "-video_track_timescale", str(vg_clock * 512), str(vg_segment),
            ])
            vg_playlist.append(f"file '{vg_segment.name}'")
        vg_listfile = vg_scratch / "splice-list.txt"
        vg_listfile.write_text("\n".join(vg_playlist) + "\n", encoding="utf-8")
        vg_finished = vg_scratch / "verified-film.mp4"
        vg_mux = [vg_encoder, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                  "-protocol_whitelist", "file,pipe", "-f", "concat", "-safe", "1", "-i", str(vg_listfile)]
        if vg_sound:
            vg_mux += ["-protocol_whitelist", "file,pipe", "-i", str(vg_sound),
                       "-map", "0:v:0", "-map", "1:a:0", "-af", "apad", "-c:a", "aac", "-b:a", "192k"]
        else:
            vg_mux += ["-map", "0:v:0", "-an"]
        vg_mux += ["-c:v", "copy", "-t", f"{vg_seconds:.12f}", "-movflags", "+faststart", str(vg_finished)]
        vg_run(vg_mux)
        vg_check = vg_probe(vg_inspector, vg_finished)
        vg_videos = [vg_stream for vg_stream in vg_check.get("streams", []) if vg_stream.get("codec_type") == "video"]
        vg_has_audio = any(vg_stream.get("codec_type") == "audio" for vg_stream in vg_check.get("streams", []))
        if len(vg_videos) != 1 or vg_has_audio != bool(vg_sound):
            raise ReelMediaError("Rendered stream layout differs from the plan")
        vg_movie = vg_videos[0]
        vg_actual_seconds = float(vg_movie.get("duration", "nan"))
        if ([vg_movie.get("width"), vg_movie.get("height")] != vg_box
                or int(vg_movie.get("nb_read_frames", -1)) != vg_total
                or vg_movie.get("r_frame_rate") != f"{vg_clock}/1"
                or not math.isfinite(vg_actual_seconds)
                or abs(vg_actual_seconds - vg_seconds) > 1 / vg_clock):
            raise ReelMediaError("Rendered dimensions, frames, rate or runtime differ from the plan")
        # Full decode catches errors hidden by metadata or a successful encoder exit.
        vg_run([vg_encoder, "-v", "error", "-xerror", "-nostdin", "-i", str(vg_finished), "-f", "null", "-"])
        # Exclusive creation protects an existing file even if it appeared during rendering.
        with vg_destination.open("xb") as vg_final_handle:
            try:
                with vg_finished.open("rb") as vg_verified_handle:
                    shutil.copyfileobj(vg_verified_handle, vg_final_handle)
            except BaseException:
                vg_final_handle.close()
                vg_destination.unlink(missing_ok=True)
                raise
    return {"rendered_file": str(vg_destination), "rendered_seconds": vg_actual_seconds,
            "rendered_frames": vg_total, "rendered_cuts": len(vg_cuts), "rendered_audio": vg_has_audio}


def vg_entry():
    vg_parser = argparse.ArgumentParser(description=__doc__)
    vg_parser.add_argument("cut_spec", help="Local UTF-8 JSON plan")
    vg_parser.add_argument("movie_target", help="New .mp4 path; parent must exist")
    vg_options = vg_parser.parse_args()
    try:
        vg_planfile = vg_local(vg_options.cut_spec, Path.cwd(), {".json"})
        vg_target = Path(vg_options.movie_target).expanduser().absolute()
        vg_report = vg_render(vg_planfile, vg_target)
    except (ReelInputError, OSError, ValueError, OverflowError) as vg_problem:
        print(f"Input error: {vg_problem}", file=sys.stderr)
        return 2
    except ReelMediaError as vg_problem:
        print(f"Media error: {vg_problem}", file=sys.stderr)
        return 3
    print(json.dumps(vg_report, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(vg_entry())
