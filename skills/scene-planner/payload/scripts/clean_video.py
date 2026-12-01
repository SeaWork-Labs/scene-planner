#!/usr/bin/env python3
"""Repair measured stationary watermark regions; always requires visual review."""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile

from still_reel import ReelInputError, ReelMediaError, vg_local, vg_run, vg_unique


def probe(binary, path):
    return json.loads(vg_run([
        binary, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-count_frames", "-show_streams", "-show_format", "-of", "json", str(path),
    ]))


def finite(value, label):
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ReelInputError(f"Invalid {label}") from exc
    if not math.isfinite(result):
        raise ReelInputError(f"Nonfinite {label}")
    return result


def inspect_input(info):
    streams = info.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video"]
    if len(videos) != 1 or any(s.get("codec_type") not in {"video", "audio"} for s in streams):
        raise ReelInputError("Expected one video track and optional audio tracks; use a native editor for other layouts")
    video = videos[0]
    width, height = video.get("width", 0), video.get("height", 0)
    if (min(width, height) < 16 or max(width, height) > 4096
            or width * height > 4096 * 2160 or width % 2 or height % 2):
        raise ReelInputError("Unsupported frame size")
    if (video.get("pix_fmt") != "yuv420p"
            or video.get("color_transfer") in {"smpte2084", "arib-std-b67"}
            or video.get("color_primaries") == "bt2020"
            or video.get("sample_aspect_ratio", "1:1") not in {"1:1", "N/A"}
            or video.get("disposition", {}).get("attached_pic")):
        raise ReelInputError("Expected ordinary SDR yuv420p video with square pixels")
    if any(s.get("rotation", 0) for s in video.get("side_data_list", [])) or finite(video.get("tags", {}).get("rotate", 0), "rotation"):
        raise ReelInputError("Rotation metadata is unsupported; use a native editor")
    try:
        rate = float(Fraction(video["r_frame_rate"]))
        average = float(Fraction(video["avg_frame_rate"]))
        frames = int(video["nb_read_frames"])
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise ReelInputError("Cannot determine video frame rate/count") from exc
    duration = finite(video.get("duration"), "video duration")
    if not 0 < duration <= 600 or not 1 <= rate <= 60 or frames < 1 or abs(rate - average) > 0.001:
        raise ReelInputError("Expected constant frame rate, 1-60 fps, at most 600 seconds")
    if abs(duration - frames / rate) > 1 / rate:
        raise ReelInputError("Inconsistent frame count and duration")
    if any(abs(finite(s.get("start_time", 0), "track start time")) > 1 / rate for s in streams):
        raise ReelInputError("Offset tracks are unsupported; use an editor that preserves their timeline")
    return video, [s for s in streams if s.get("codec_type") == "audio"], rate, duration, frames


def make_filter(plan, width, height, duration):
    if plan.stat().st_size > 65536:
        raise ReelInputError("Region plan exceeds 64 KiB")
    spec = json.loads(plan.read_text(encoding="utf-8-sig"), object_pairs_hook=vg_unique)
    if not isinstance(spec, dict) or set(spec) != {"regions"}:
        raise ReelInputError("Plan must contain only regions")
    regions = spec["regions"]
    if not isinstance(regions, list) or not 1 <= len(regions) <= 32:
        raise ReelInputError("Expected 1-32 measured regions")
    filters = []
    for region in regions:
        required = {"x", "y", "w", "h"}
        if not isinstance(region, dict) or not required <= region.keys() or region.keys() - required - {"start", "end"}:
            raise ReelInputError("Each region needs x, y, w, h and optional start/end")
        x, y, w, h = (region[k] for k in ("x", "y", "w", "h"))
        if any(type(v) is not int for v in (x, y, w, h)):
            raise ReelInputError("Region coordinates must be integers")
        if min(x, y) < 1 or min(w, h) < 2 or x + w >= width or y + h >= height:
            raise ReelInputError("Region needs a surrounding pixel border and must fit the original frame")
        if w * h > width * height / 4:
            raise ReelInputError("Large regions require a video inpainting tool")
        if any(type(region[k]) not in (int, float) for k in ("start", "end") if k in region):
            raise ReelInputError("Time boundaries must be numbers")
        start = finite(region.get("start", 0), "start")
        end = finite(region.get("end", duration), "end")
        if not 0 <= start < end <= duration:
            raise ReelInputError("Time range must satisfy 0 <= start < end <= duration")
        filters.append(f"delogo=x={x}:y={y}:w={w}:h={h}:show=0:enable='gte(t,{start:.9f})*lt(t,{end:.9f})'")
    return ",".join(filters), len(regions)


def clean(source, plan, destination):
    source = vg_local(str(source), Path.cwd(), {".mp4"})
    plan = vg_local(str(plan), Path.cwd(), {".json"})
    raw = str(destination)
    if ("://" in raw or raw.startswith(("\\\\", "//"))
            or ":" in raw[len(Path(raw).drive):] or any(ord(c) < 32 for c in raw)):
        raise ReelInputError("Output must be a local file path")
    destination = Path(raw).resolve()
    if str(destination).startswith(("\\\\", "//")) or destination.suffix.lower() != ".mp4" or not destination.parent.is_dir():
        raise ReelInputError("Output must be an .mp4 in an existing local directory")
    if os.path.lexists(destination):
        raise ReelInputError("Output already exists; choose a new filename")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ReelInputError("ffmpeg and ffprobe must be available on PATH")
    original = probe(ffprobe, source)
    video, audio, rate, duration, frames = inspect_input(original)
    # Check timestamps, not just nominal rates: VFR can share the same average.
    timing = json.loads(vg_run([
        ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "v:0",
        "-show_frames", "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(source),
    ])).get("frames", [])
    if len(timing) != frames:
        raise ReelInputError("Unable to verify all video frame timestamps")
    origin = finite(timing[0].get("best_effort_timestamp_time"), "first frame time")
    tolerance = max(0.00001, 1 / rate / 100)
    if any(abs(finite(f.get("best_effort_timestamp_time"), "frame time") - origin - i / rate) > tolerance
           for i, f in enumerate(timing)):
        raise ReelInputError("Variable frame rate is unsupported; use a native editor")
    filters, count = make_filter(plan, video["width"], video["height"], duration)
    with tempfile.TemporaryDirectory(prefix="watermark-", dir=destination.parent) as folder:
        scratch = Path(folder) / "checked.mp4"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                   "-protocol_whitelist", "file,pipe", "-i", str(source),
                   "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-vf", filters,
                   "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
                   "-fps_mode", "passthrough", "-c:a", "copy", "-movflags", "+faststart"]
        for key, option in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"), ("color_space", "-colorspace"), ("color_range", "-color_range")):
            if video.get(key) not in (None, "unknown", "unspecified"):
                command += [option, video[key]]
        vg_run(command + [str(scratch)])
        checked = probe(ffprobe, scratch)
        out_video, out_audio, out_rate, out_duration, out_frames = inspect_input(checked)
        audio_fields = ("codec_name", "channels", "sample_rate")
        if (any(out_video[k] != video[k] for k in ("width", "height")) or out_frames != frames
                or abs(out_rate - rate) > 0.001 or abs(out_duration - duration) > 1 / rate
                or len(out_audio) != len(audio)
                or any(any(a.get(k) != b.get(k) for k in audio_fields) for a, b in zip(audio, out_audio))
                or any(abs(finite(a.get("duration"), "audio duration") - finite(b.get("duration"), "audio duration")) > 1 / rate for a, b in zip(audio, out_audio))):
            raise ReelMediaError("Output changed the expected dimensions, timing or audio tracks")
        vg_run([ffmpeg, "-v", "error", "-xerror", "-nostdin", "-protocol_whitelist", "file,pipe",
                "-i", str(scratch), "-map", "0:v", "-map", "0:a?", "-f", "null", "-"])
        created = False
        try:
            with destination.open("xb") as target, scratch.open("rb") as result:
                created = True
                shutil.copyfileobj(result, target)
        except BaseException:
            if created:
                destination.unlink(missing_ok=True)
            raise
    return {"output": str(destination), "watermark_status": "needs_visual_review",
            "method": "ffmpeg_delogo", "regions": count, "frames": frames,
            "duration_seconds": out_duration, "audio_tracks": len(out_audio),
            "frame_size": [video["width"], video["height"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--regions", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(clean(args.input, args.regions, args.output), ensure_ascii=False))
    except (ReelInputError, ReelMediaError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
