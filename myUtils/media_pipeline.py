"""Media-processing helpers for campaign preparation."""

from __future__ import annotations

import glob
import json
import os
import random
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePath
from typing import Sequence

from utils.conf_defaults import BASE_DIR

FFMPEG_COMMAND = "ffmpeg"
FFPROBE_COMMAND = "ffprobe"
GENERATED_MEDIA_ROOT = Path(os.environ.get("SAU_GENERATED_MEDIA_ROOT", Path(BASE_DIR) / "generated" / "campaigns"))

# Watermark/overlay text needs a font file that actually contains the glyphs.
# The slim runtime image only ships Latin fonts (DejaVu), so CJK watermark text
# such as Teaching's "威威教育" rendered as empty tofu boxes. The image installs
# fonts-noto-cjk and both renderers (ffmpeg drawtext and Pillow) point at a
# CJK-capable font. Override the path with SAU_WATERMARK_FONT.
_CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-VF.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",  # Latin-only last resort
)


def resolve_watermark_font() -> str | None:
    """Return a path to a watermark font, preferring a CJK-capable one.

    Honours ``SAU_WATERMARK_FONT`` when it points at an existing file, then the
    first bundled candidate that exists, then a glob for any Noto CJK / WenQuanYi
    font (the exact filename drifts across Debian versions, e.g. the newer
    variable-font ``.ttc``). Returns ``None`` when nothing is found, in which
    case ffmpeg falls back to its fontconfig default.
    """
    env = os.environ.get("SAU_WATERMARK_FONT", "").strip()
    if env and os.path.exists(env):
        return env
    for candidate in _CJK_FONT_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    for pattern in ("/usr/share/fonts/**/*CJK*", "/usr/share/fonts/**/*wqy*"):
        matches = sorted(glob.glob(pattern, recursive=True))
        if matches:
            return matches[0]
    return None


@dataclass(frozen=True, slots=True)
class OverlayWindow:
    start_seconds: int
    end_seconds: int
    x_expr: str
    y_expr: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class VideoWatermarkPlan:
    output_path: Path
    timeline: list[OverlayWindow]
    command: list[str]

    def to_dict(self) -> dict:
        out = asdict(self)
        out["output_path"] = str(self.output_path)
        return out


def run_subprocess(command: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a media command, taking a transcode slot when it is an encode.

    Watermarking (`apply_video_watermark`) drives ffmpeg through here, not
    through ``media_prep._run``. Without this the throttle missed every
    watermarked encode: measured five concurrent ffmpeg processes on a four-core
    box while ``media_prep.encode_concurrency()`` reported 2, so the cap was
    being applied to only part of the work.

    ``ffprobe`` is cheap and is skipped, so a probe never waits behind an
    encode. Every actual ffmpeg invocation is gated.
    """
    from myUtils import media_prep, stage_timing

    exe = PurePath(str(command[0])).name if command else ""

    def _run() -> subprocess.CompletedProcess:
        try:
            return subprocess.run(command, check=True, **kwargs)
        except subprocess.CalledProcessError as exc:
            # ``capture_output=True`` means ffmpeg's own diagnosis never reaches
            # the log — the traceback showed only the argv (truncated) and a bare
            # "returned non-zero exit status 234" for campaign 3005 on
            # 2026-10-29. Re-raise with the tail of stderr attached so the next
            # failure is readable.
            stderr = exc.stderr if isinstance(exc.stderr, str) else (
                exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else ""
            )
            tail = "\n".join(stderr.strip().splitlines()[-12:])
            raise subprocess.CalledProcessError(
                exc.returncode,
                exc.cmd,
                output=exc.output,
                stderr=f"{stderr}\n--- ffmpeg stderr (tail) ---\n{tail}" if tail else stderr,
            ) from None

    if exe.startswith("ffmpeg"):
        with media_prep.encode_slot(), stage_timing.measure("encode"):
            return _run()
    return _run()


def build_campaign_workspace(
    campaign_id: int,
    *,
    base_dir: Path | None = None,
) -> Path:
    root = base_dir or GENERATED_MEDIA_ROOT
    path = Path(root) / f"campaign-{campaign_id}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def prepare_campaign_artifact_path(
    campaign_id: int,
    source_path: str | Path,
    *,
    artifact_kind: str,
    suffix: str | None = None,
    base_dir: Path | None = None,
    generation: str | None = None,
) -> Path:
    source = Path(source_path)
    workspace = build_campaign_workspace(campaign_id, base_dir=base_dir)
    if generation is not None:
        if (not isinstance(generation, str) or len(generation) != 32
                or any(char not in "0123456789abcdef" for char in generation)):
            raise ValueError("Invalid media preparation generation")
        workspace = workspace / "preparation" / generation
    artifact_dir = workspace / artifact_kind
    artifact_dir.mkdir(parents=True, exist_ok=True)
    ext = suffix if suffix is not None else source.suffix
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    if not ext:
        # An upload with no extension (the operator put
        # "...Episode 2: The Overlap Myth__sfw" on the Drive inbox) produced an
        # extensionless *output* path, and ffmpeg then refused to run at all:
        #   Unable to choose an output format for '...-watermarked_video';
        #   use a standard extension for the filename or specify the format manually.
        # That is exit 234, which is how campaign 3005's prep died on 2026-10-29.
        # Give the artifact the extension its own kind implies.
        ext = ".jpg" if "image" in str(artifact_kind) else ".mp4"
    return artifact_dir / f"{source.stem}-{artifact_kind}{ext}"


def probe_video_duration(
    file_path: str | Path,
    *,
    runner=run_subprocess,
) -> float:
    resolved = Path(file_path).expanduser().resolve()
    completed = runner(
        [
            FFPROBE_COMMAND,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(resolved),
        ],
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout or "{}")
    duration = payload.get("format", {}).get("duration")
    if duration is None:
        raise ValueError(f"ffprobe did not return a duration for {resolved}")
    return float(duration)


def concat_videos(
    parts: list[str | Path],
    output_path: str | Path,
    *,
    runner=run_subprocess,
) -> Path:
    """Concatenate video files using ffmpeg concat demuxer. Returns output_path."""
    if not parts:
        raise ValueError("concat_videos requires at least one input file")
    resolved_parts = [str(Path(p).expanduser().resolve()) for p in parts]
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    if len(resolved_parts) == 1:
        import shutil
        shutil.copy2(resolved_parts[0], str(output))
        return output

    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        for p in resolved_parts:
            # Escape single quotes for ffmpeg's concat demuxer format
            escaped = str(p).replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")
        list_path = f.name

    try:
        runner(
            [
                FFMPEG_COMMAND, "-y",
                "-f", "concat", "-safe", "0",
                "-i", list_path,
                "-c", "copy",
                str(output),
            ],
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        runner(
            [
                FFMPEG_COMMAND, "-y",
                "-f", "concat", "-safe", "0",
                "-i", list_path,
                "-c:v", "libx264", "-c:a", "aac",
                "-movflags", "+faststart",
                str(output),
            ],
            capture_output=True,
            text=True,
        )
    finally:
        os.unlink(list_path)

    return output


STITCH_STILL_SECONDS = 3.0
_STITCH_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})


def probe_video_stream(path: str | Path, *, runner=run_subprocess) -> dict:
    """Geometry and audio shape of a video (or a still image).

    Needed before stitching: parts whose streams disagree cannot simply be
    pasted together.
    """
    source = str(Path(path).expanduser())
    result = runner(
        [
            FFPROBE_COMMAND, "-v", "error",
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,pix_fmt,sample_rate,channels",
            "-of", "json", source,
        ],
        capture_output=True,
        text=True,
    )
    payload = json.loads(getattr(result, "stdout", "") or "{}")
    streams = payload.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    try:
        numerator, _, denominator = str(video.get("r_frame_rate") or "30/1").partition("/")
        fps = float(numerator) / float(denominator or 1)
    except (TypeError, ValueError, ZeroDivisionError):
        fps = 30.0
    return {
        "has_video": bool(video),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": fps if fps > 0 else 30.0,
        "pix_fmt": video.get("pix_fmt") or "yuv420p",
        "has_audio": bool(audio),
        "sample_rate": int(audio.get("sample_rate") or 48000),
        "channels": int(audio.get("channels") or 2),
    }


def stitch_videos(
    reference: str | Path,
    output_path: str | Path,
    *,
    lead: Sequence[str | Path] = (),
    tail: Sequence[str | Path] = (),
    still_seconds: float = STITCH_STILL_SECONDS,
    runner=run_subprocess,
) -> Path:
    """Join ``lead`` + ``reference`` + ``tail`` into one file that actually plays.

    ``concat_videos`` streams the demuxer output with ``-c copy``, and the
    concat demuxer adopts the *first* input's stream parameters for everything
    that follows. A warning clip is shot nothing like a post - the NW asset is
    2574x3218 with no audio track, posts are 1080x1906 stereo - so that join
    exits 0, reports no error, and writes a corrupt file: the reference footage
    is reinterpreted in the warning clip's geometry, and the ``-c copy`` failure
    path never fires because ffmpeg considered the command a success.

    Every part is therefore re-encoded to the reference's geometry first, and
    stills are given a duration so they can be joined at all. Concat with
    ``-c copy`` afterwards is then safe, and is fast because all the heavy
    encoding has already happened per part.
    """
    import shutil

    parts = [Path(p).expanduser() for p in [*lead, reference, *tail]]
    if not parts:
        raise ValueError("stitch_videos requires at least one input file")
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if len(parts) == 1:
        shutil.copy2(str(parts[0]), str(output))
        return output

    anchor_part = parts[len(lead)]
    target = probe_video_stream(anchor_part, runner=runner)
    if not target["has_video"] or not target["width"] or not target["height"]:
        raise ValueError(f"cannot read video geometry from {anchor_part}")
    width, height, fps = target["width"], target["height"], target["fps"]
    sample_rate = target["sample_rate"] if target["has_audio"] else 48000
    channels = target["channels"] if target["has_audio"] else 2
    layout = "mono" if channels == 1 else "stereo"

    with tempfile.TemporaryDirectory(prefix="sau-stitch-") as workdir:
        normalised: list[str] = []
        for index, part in enumerate(parts):
            if not part.exists():
                raise FileNotFoundError(str(part))
            still = part.suffix.lower() in _STITCH_IMAGE_SUFFIXES
            has_audio = False if still else probe_video_stream(part, runner=runner)["has_audio"]
            destination = str(Path(workdir) / f"part{index:02d}.mp4")
            command = [FFMPEG_COMMAND, "-y"]
            if still:
                command += ["-loop", "1", "-t", f"{still_seconds:.3f}"]
            command += ["-i", str(part)]
            if not has_audio:
                # The warning clip is silent; a stream-less segment cannot be
                # concatenated with a segment that has one.
                command += ["-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl={layout}"]
            command += [
                "-map", "0:v:0",
                "-map", "0:a:0" if has_audio else "1:a:0",
                "-vf",
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"fps={fps:.6g},format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", str(sample_rate), "-ac", str(channels),
                "-shortest", destination,
            ]
            runner(command, capture_output=True, text=True)
            normalised.append(destination)

        list_path = Path(workdir) / "parts.txt"
        list_path.write_text(
            "".join(f"file '{p.replace(chr(39), chr(39) + chr(92) + chr(92) + chr(39) + chr(39))}'\n"
                    for p in normalised),
            encoding="utf-8",
        )
        runner(
            [
                FFMPEG_COMMAND, "-y",
                "-f", "concat", "-safe", "0",
                "-i", str(list_path),
                "-c", "copy", "-movflags", "+faststart",
                str(output),
            ],
            capture_output=True,
            text=True,
        )
    return output


def _parse_timestamp(value) -> float:
    """Parse a timestamp expressed as float seconds or ``"HH:MM:SS[.fraction]"``."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    if ":" in text:
        parts = text.split(":")
        if len(parts) == 2:
            minutes, seconds = parts
            return int(minutes) * 60 + float(seconds)
        if len(parts) == 3:
            hours, minutes, seconds = parts
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        raise ValueError(f"unsupported timestamp format: {text!r}")
    return float(text)


def extract_video_screenshots(
    source_path: str | Path,
    output_dir: str | Path,
    *,
    count: int | None = None,
    timestamps: list | tuple | None = None,
    seed: int = 0,
    quality: int = 2,
    runner=run_subprocess,
    duration_reader=probe_video_duration,
    date_stamp: str | None = None,
) -> list[Path]:
    """Extract still images from a video at given or random offsets.

    The output filename uses the format
    ``{original_stem}_{YYYYMMDD-HHMMSS}_screenshot{N}.jpg`` where N is the
    1-based index of the screenshot in the resulting list.

    If ``timestamps`` is provided it overrides ``count`` and is taken as
    the explicit offsets (float seconds, or ``"HH:MM:SS"`` strings). Otherwise
    ``count`` evenly-spaced offsets are placed inside the video duration
    with deterministic jitter driven by ``seed`` so repeated extractions
    on the same seed produce identical results.
    """
    source = Path(source_path).expanduser().resolve()
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if timestamps is not None:
        offsets = [_parse_timestamp(item) for item in timestamps]
    else:
        if not count or count < 1:
            raise ValueError("count must be >= 1 when timestamps is not provided")
        duration = duration_reader(source, runner=runner)
        if duration <= 0:
            raise ValueError(f"video has non-positive duration: {duration}")
        rng = random.Random(seed)
        offsets = []
        for index in range(count):
            # Distribute roughly evenly across the timeline, avoiding the
            # very first and last 1% so we don't grab a blank frame.
            segment_start = duration * (index + 0.05) / count
            segment_end = duration * (index + 0.95) / count
            offsets.append(rng.uniform(segment_start, segment_end))

    if not offsets:
        return []

    if date_stamp is None:
        from datetime import datetime as _dt
        date_stamp = _dt.now().strftime("%Y%m%d-%H%M%S")

    stem = source.stem
    results: list[Path] = []
    for index, offset in enumerate(offsets, start=1):
        output_path = out_dir / f"{stem}_{date_stamp}_screenshot{index}.jpg"
        runner(
            [
                FFMPEG_COMMAND,
                "-y",
                "-ss",
                f"{max(0.0, float(offset)):.3f}",
                "-i",
                str(source),
                "-frames:v",
                "1",
                "-q:v",
                str(int(quality)),
                str(output_path),
            ],
            capture_output=True,
            text=True,
        )
        results.append(output_path)
    return results


def extract_video_audio(
    source_path: str | Path,
    output_path: str | Path,
    *,
    runner=run_subprocess,
) -> Path:
    source = Path(source_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    runner(
        [
            FFMPEG_COMMAND,
            "-y",
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(output),
        ],
        capture_output=True,
        text=True,
    )
    return output


def _text_positions(inset: int = 24) -> list[tuple[str, str]]:
    return [
        (str(inset), str(inset)),
        (f"w-text_w-{inset}", str(inset)),
        (str(inset), f"h-text_h-{inset}"),
        (f"w-text_w-{inset}", f"h-text_h-{inset}"),
        ("(w-text_w)/2", str(inset)),
        ("(w-text_w)/2", f"h-text_h-{inset}"),
        (str(inset), "(h-text_h)/2"),
        (f"w-text_w-{inset}", "(h-text_h)/2"),
        ("(w-text_w)/2", "(h-text_h)/2"),
    ]


def _image_positions(inset: int = 24) -> list[tuple[str, str]]:
    return [
        (str(inset), str(inset)),
        (f"main_w-overlay_w-{inset}", str(inset)),
        (str(inset), f"main_h-overlay_h-{inset}"),
        (f"main_w-overlay_w-{inset}", f"main_h-overlay_h-{inset}"),
        ("(main_w-overlay_w)/2", str(inset)),
        ("(main_w-overlay_w)/2", f"main_h-overlay_h-{inset}"),
        (str(inset), "(main_h-overlay_h)/2"),
        (f"main_w-overlay_w-{inset}", "(main_h-overlay_h)/2"),
        ("(main_w-overlay_w)/2", "(main_h-overlay_h)/2"),
    ]


def build_video_overlay_timeline(
    duration_seconds: float,
    *,
    seed: int,
    min_window_seconds: int = 1,
    max_window_seconds: int = 5,
    use_text_positions: bool = True,
) -> list[OverlayWindow]:
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be > 0")
    if min_window_seconds < 1 or max_window_seconds < min_window_seconds:
        raise ValueError("invalid overlay window range")

    rng = random.Random(seed)
    anchor_pool = _text_positions() if use_text_positions else _image_positions()
    current = 0
    windows: list[OverlayWindow] = []
    previous_anchor: tuple[str, str] | None = None
    total_seconds = max(1, int(round(duration_seconds)))

    while current < total_seconds:
        window_length = min(
            rng.randint(min_window_seconds, max_window_seconds),
            total_seconds - current,
        )
        choices = [anchor for anchor in anchor_pool if anchor != previous_anchor]
        anchor = rng.choice(choices or anchor_pool)
        windows.append(
            OverlayWindow(
                start_seconds=current,
                end_seconds=current + window_length,
                x_expr=anchor[0],
                y_expr=anchor[1],
            )
        )
        previous_anchor = anchor
        current += window_length
    return windows


def _escape_drawtext(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


def _drawtext_font_prefix(font_path: str | None) -> str:
    """Return a ``fontfile='...':`` prefix for a drawtext filter, or ''.

    Without it ffmpeg picks a fontconfig default that only covers Latin, so
    CJK watermark text renders as tofu. Wrapped in quotes and escaped so paths
    with special characters do not break the filter parser.
    """
    if not font_path:
        return ""
    return f"fontfile='{_escape_drawtext(font_path)}':"


def _build_text_filter(
    watermark_text: str,
    timeline: Sequence[OverlayWindow],
    *,
    opacity: float,
    fontsize: int,
    color: str = "white",
    angle: float = 0.0,
    font_path: str | None = None,
) -> str:
    escaped = _escape_drawtext(watermark_text)
    font_prefix = _drawtext_font_prefix(font_path)
    parts = []
    for window in timeline:
        angle_part = f":angle={angle:.4f}" if angle else ""
        parts.append(
            "drawtext="
            f"{font_prefix}"
            f"text='{escaped}':"
            f"fontcolor={color}@{opacity:.2f}:"
            f"fontsize={fontsize}:"
            f"x={window.x_expr}:"
            f"y={window.y_expr}:"
            f"enable='between(t,{window.start_seconds},{window.end_seconds})'"
            f"{angle_part}"
        )
    return ",".join(parts)


def _build_moving_text_filter(
    watermark_text: str,
    duration: float,
    *,
    opacity: float,
    fontsize: int,
    color: str = "white",
    seed: int = 0,
    font_path: str | None = None,
) -> str:
    """Build a drawtext filter with continuously moving position."""
    escaped = _escape_drawtext(watermark_text)
    font_prefix = _drawtext_font_prefix(font_path)
    rng = random.Random(seed)
    period = rng.uniform(3.0, 8.0)
    x_speed = rng.uniform(20, 80)
    y_speed = rng.uniform(15, 60)
    x_start = rng.randint(50, 300)
    y_start = rng.randint(50, 200)
    direction_x = rng.choice([-1, 1])
    direction_y = rng.choice([-1, 1])

    x_expr = f"mod({x_start}+{direction_x}*{x_speed:.1f}*t\\,w-text_w)"
    y_expr = f"mod({y_start}+{direction_y}*{y_speed:.1f}*t\\,h-text_h)"

    return (
        "drawtext="
        f"{font_prefix}"
        f"text='{escaped}':"
        f"fontcolor={color}@{opacity:.2f}:"
        f"fontsize={fontsize}:"
        f"x={x_expr}:"
        f"y={y_expr}"
    )


def _build_repeated_text_filter(
    watermark_text: str,
    *,
    opacity: float,
    fontsize: int,
    color: str = "white",
    cols: int = 3,
    rows: int = 3,
    angle: float = -0.52,
    font_path: str | None = None,
) -> str:
    """Build a tiled drawtext filter with fixed grid positions."""
    escaped = _escape_drawtext(watermark_text)
    font_prefix = _drawtext_font_prefix(font_path)
    parts = []
    for r in range(rows):
        for c in range(cols):
            x_expr = f"(w/{cols})*{c}+(w/{cols}-text_w)/2"
            y_expr = f"(h/{rows})*{r}+(h/{rows}-text_h)/2"
            angle_part = f":angle={angle:.4f}" if angle else ""
            parts.append(
                "drawtext="
                f"{font_prefix}"
                f"text='{escaped}':"
                f"fontcolor={color}@{opacity:.2f}:"
                f"fontsize={fontsize}:"
                f"x={x_expr}:"
                f"y={y_expr}"
                f"{angle_part}"
            )
    return ",".join(parts)


def _build_image_filter(timeline: Sequence[OverlayWindow]) -> tuple[str, str]:
    filter_steps: list[str] = []
    current = "[0:v]"
    for index, window in enumerate(timeline):
        next_label = f"[v{index}]"
        filter_steps.append(
            f"{current}[1:v]overlay="
            f"x={window.x_expr}:"
            f"y={window.y_expr}:"
            f"enable='between(t,{window.start_seconds},{window.end_seconds})'"
            f"{next_label}"
        )
        current = next_label
    return ";".join(filter_steps), current


def apply_video_watermark(
    source_path: str | Path,
    output_path: str | Path,
    *,
    watermark_text: str | None = None,
    watermark_image_path: str | Path | None = None,
    seed: int,
    duration_seconds: float | None = None,
    opacity: float = 0.18,
    fontsize: int = 48,
    color: str = "white",
    style: str = "static",
    angle: float = -0.52,
    font_path: str | None = None,
    runner=run_subprocess,
    duration_reader=probe_video_duration,
) -> VideoWatermarkPlan:
    if not watermark_text and not watermark_image_path:
        raise ValueError("watermark_text or watermark_image_path is required")

    if font_path is None:
        font_path = resolve_watermark_font()

    source = Path(source_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    duration = duration_seconds
    if duration is None:
        duration = duration_reader(source, runner=runner)

    use_text_positions = watermark_image_path is None
    timeline = build_video_overlay_timeline(
        duration,
        seed=seed,
        use_text_positions=use_text_positions,
    )

    if watermark_image_path is not None:
        watermark_image = Path(watermark_image_path).expanduser().resolve()
        filter_complex, video_map = _build_image_filter(timeline)
        command = [
            FFMPEG_COMMAND,
            "-y",
            "-i",
            str(source),
            "-loop",
            "1",
            "-i",
            str(watermark_image),
            "-filter_complex",
            filter_complex,
            "-map",
            video_map,
            "-map",
            "0:a?",
            "-c:a",
            "copy",
            "-shortest",
            str(output),
        ]
    else:
        if style == "moving":
            filter_chain = _build_moving_text_filter(
                watermark_text or "",
                duration,
                opacity=opacity,
                fontsize=fontsize,
                color=color,
                seed=seed,
                font_path=font_path,
            )
        elif style == "repeated":
            filter_chain = _build_repeated_text_filter(
                watermark_text or "",
                opacity=opacity,
                fontsize=fontsize,
                color=color,
                angle=angle,
                font_path=font_path,
            )
        else:
            use_angle = angle if style == "slanted" else 0.0
            filter_chain = _build_text_filter(
                watermark_text or "",
                timeline,
                opacity=opacity,
                fontsize=fontsize,
                color=color,
                angle=use_angle,
                font_path=font_path,
            )
        command = [
            FFMPEG_COMMAND,
            "-y",
            "-i",
            str(source),
            "-vf",
            filter_chain,
            "-c:a",
            "copy",
            str(output),
        ]

    argv, filter_script = _run_with_filter_script(command)
    try:
        runner(argv, capture_output=True, text=True)
    finally:
        if filter_script:
            Path(filter_script).unlink(missing_ok=True)
    return VideoWatermarkPlan(output_path=output, timeline=timeline, command=command)


#: Linux caps a single argv element (and the whole argv) at MAX_ARG_STRLEN
#: (128 KiB) / ARG_MAX. A watermark timeline emits one ``drawtext=`` per window,
#: so a 93-minute video produced a filter graph longer than that and ffmpeg died
#: with ``OSError: [Errno 7] Argument list too long`` — campaign 3007's prep
#: failed that way on 2026-10-29 and the campaign went to needs_review.
#:
#: ffmpeg has a first-class answer: keep the graph in a file. Both ``-vf`` and
#: ``-filter_complex`` have a ``*_script`` form that reads the same syntax from a
#: path, which removes the size limit entirely.
_FILTER_SCRIPT_THRESHOLD = 32_000


def _run_with_filter_script(command: list[str]) -> tuple[list[str], str | None]:
    """``(argv, script_path)`` — moves a long filter graph out of argv.

    Returns the command unchanged (and ``None``) when the graph is small, so the
    common case keeps exactly the argv the tests and logs already expect.
    """
    for index, token in enumerate(command):
        if token in {"-vf", "-filter:v", "-filter_complex"}:
            break
    else:
        return command, None
    if index + 1 >= len(command):
        return command, None
    graph = command[index + 1]
    if len(graph) <= _FILTER_SCRIPT_THRESHOLD:
        return command, None

    import tempfile

    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".ffgraph", prefix="sau-filter-", delete=False, encoding="utf-8"
    )
    with handle:
        handle.write(graph)
    script_flag = "-filter_complex_script" if token == "-filter_complex" else "-filter_script:v"
    rewritten = [*command[:index], script_flag, handle.name, *command[index + 2:]]
    return rewritten, handle.name


def apply_image_watermark(
    source_path: str | Path,
    output_path: str | Path,
    *,
    watermark_text: str | None = None,
    watermark_image_path: str | Path | None = None,
    seed: int,
    opacity: int = 72,
    style: str = "static",
    angle: float = -30.0,
    color: str = "white",
    cols: int = 3,
    rows: int = 3,
    font_path: str | None = None,
) -> Path:
    if not watermark_text and not watermark_image_path:
        raise ValueError("watermark_text or watermark_image_path is required")

    if font_path is None:
        font_path = resolve_watermark_font()

    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:  # pragma: no cover - dependency/environment-specific
        raise RuntimeError("Pillow is required for image watermarking") from exc

    source = Path(source_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    def _parse_color(color_str: str, alpha: int) -> tuple:
        named = {
            "white": (255, 255, 255),
            "black": (0, 0, 0),
            "red": (255, 0, 0),
            "green": (0, 255, 0),
            "blue": (0, 0, 255),
            "yellow": (255, 255, 0),
            "gray": (128, 128, 128),
        }
        rgb = named.get(color_str.lower(), (255, 255, 255))
        return (*rgb, alpha)

    with Image.open(source) as base_image:
        base = base_image.convert("RGBA")
        overlay = Image.new("RGBA", base.size, (255, 255, 255, 0))

        if watermark_image_path is not None:
            with Image.open(Path(watermark_image_path).expanduser().resolve()) as wm_file:
                watermark = wm_file.convert("RGBA")
                max_width = max(80, int(base.width * 0.22))
                scale = min(1.0, max_width / max(watermark.width, 1))
                resized = watermark.resize(
                    (
                        max(1, int(watermark.width * scale)),
                        max(1, int(watermark.height * scale)),
                    )
                )
                alpha = resized.getchannel("A").point(
                    lambda value: int(value * (opacity / 255))
                )
                resized.putalpha(alpha)
                if style == "slanted":
                    rotated = resized.rotate(angle, expand=True, resample=Image.BICUBIC)
                    x, y = _random_pixel_position(base.size, rotated.size, rng)
                    overlay.alpha_composite(rotated, (x, y))
                elif style == "repeated":
                    wm_w, wm_h = resized.size
                    for r_i in range(max(1, base.height // (wm_h + 80))):
                        for c_i in range(max(1, base.width // (wm_w + 80))):
                            x = c_i * (wm_w + 80) + 20
                            y = r_i * (wm_h + 80) + 20
                            overlay.alpha_composite(resized, (x, y))
                else:
                    x, y = _random_pixel_position(base.size, resized.size, rng)
                    overlay.alpha_composite(resized, (x, y))
        else:
            font_size = max(18, int(min(base.size) * 0.045))
            font = None
            # Prefer a CJK-capable font so Chinese watermark text (e.g. Teaching's
            # "威威教育") renders as glyphs, not tofu. DejaVu (Latin-only) is the
            # last resort inside resolve_watermark_font(); truetype by bare name is
            # the final fallback for local runs where the resolver found nothing.
            if font_path:
                try:
                    font = ImageFont.truetype(font_path, font_size)
                except OSError:
                    font = None
            if font is None:
                try:
                    font = ImageFont.truetype("DejaVuSans.ttf", font_size)
                except OSError:
                    font = ImageFont.load_default()
            drawer = ImageDraw.Draw(overlay)
            text = watermark_text or ""
            fill_color = _parse_color(color, opacity)

            if style == "repeated":
                bbox = drawer.textbbox((0, 0), text, font=font)
                tw = bbox[2] - bbox[0]
                th = bbox[3] - bbox[1]
                for r_i in range(rows):
                    for c_i in range(cols):
                        x = int(base.width / cols * c_i + (base.width / cols - tw) / 2)
                        y = int(base.height / rows * r_i + (base.height / rows - th) / 2)
                        if angle:
                            txt_layer = Image.new("RGBA", (tw + 40, th + 40), (0, 0, 0, 0))
                            txt_drawer = ImageDraw.Draw(txt_layer)
                            txt_drawer.text((20, 20), text, fill=fill_color, font=font)
                            rotated = txt_layer.rotate(angle, expand=True, resample=Image.BICUBIC)
                            overlay.alpha_composite(rotated, (x - 20, y - 20))
                        else:
                            drawer.text((x, y), text, fill=fill_color, font=font)
            elif style == "slanted":
                bbox = drawer.textbbox((0, 0), text, font=font)
                tw = bbox[2] - bbox[0]
                th = bbox[3] - bbox[1]
                txt_layer = Image.new("RGBA", (tw + 40, th + 40), (0, 0, 0, 0))
                txt_drawer = ImageDraw.Draw(txt_layer)
                txt_drawer.text((20, 20), text, fill=fill_color, font=font)
                rotated = txt_layer.rotate(angle, expand=True, resample=Image.BICUBIC)
                x, y = _random_pixel_position(base.size, rotated.size, rng)
                overlay.alpha_composite(rotated, (x, y))
            else:
                bbox = drawer.textbbox((0, 0), text, font=font)
                text_width = bbox[2] - bbox[0]
                text_height = bbox[3] - bbox[1]
                x, y = _random_pixel_position(base.size, (text_width, text_height), rng)
                drawer.text((x, y), text, fill=fill_color, font=font)

        composited = Image.alpha_composite(base, overlay)
        if output.suffix.lower() in {".jpg", ".jpeg"}:
            composited.convert("RGB").save(output, quality=95)
        else:
            composited.save(output)
    return output


def _random_pixel_position(
    base_size: tuple[int, int],
    overlay_size: tuple[int, int],
    rng: random.Random,
    *,
    inset: int = 24,
) -> tuple[int, int]:
    width = max(inset, base_size[0] - overlay_size[0] - inset)
    height = max(inset, base_size[1] - overlay_size[1] - inset)
    return rng.randint(inset, width), rng.randint(inset, height)
