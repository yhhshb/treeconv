"""Core logic for treeconv: validation, scanning, probing and ffmpeg conversion.

The target format decides what gets converted: a video codec converts video files,
an audio format converts audio files. Everything else is copied unchanged (so with an
audio target, videos and their soundtracks are left alone).

No UI code lives here, so it can be driven by the TUI or by the headless CLI.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__version__ = "0.2.3"


def _extend_path() -> None:
    """Make ffmpeg findable when launched from a desktop (double-click).

    A packaged app looks in its own folder first, so ffmpeg can be dropped next to it.
    macOS apps started from Finder get a minimal PATH without Homebrew/MacPorts.
    """
    first: List[str] = []
    last: List[str] = []
    if getattr(sys, "frozen", False):
        first.append(str(Path(sys.executable).resolve().parent))
    if sys.platform == "darwin":
        last += ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"]
    current = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    first = [d for d in first if d not in current]
    last = [d for d in last if d not in current and os.path.isdir(d)]
    if first or last:
        os.environ["PATH"] = os.pathsep.join(first + current + last)


_extend_path()

# --------------------------------------------------------------------------- #
# Static tables
# --------------------------------------------------------------------------- #

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".flv", ".webm", ".ts",
    ".m2ts", ".mts", ".mpg", ".mpeg", ".vob", ".3gp", ".ogv", ".divx", ".asf",
}

AUDIO_EXTS = {
    ".flac", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wma", ".aif",
    ".aiff", ".aifc", ".alac", ".ape", ".wv", ".tta", ".mpc", ".mka", ".ac3", ".dts",
    ".dsf", ".dff", ".caf", ".mp2", ".amr",
}

X26X_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast",
                "medium", "slow", "slower", "veryslow")


@dataclass(frozen=True)
class Codec:
    key: str
    label: str
    encoder: str            # ffmpeg encoder name
    codec_name: str         # ffprobe codec_name of streams already in this codec
    default_crf: int        # video only
    presets: Tuple[str, ...]
    default_preset: str
    kind: str = "video"     # "video" or "audio"
    ext: str = ""           # audio: output extension
    # audio: ffmpeg options for each entry of `presets`
    preset_args: Dict[str, Tuple[str, ...]] = field(default_factory=dict, hash=False)

    @property
    def is_audio(self) -> bool:
        return self.kind == "audio"


def _bitrates(*rates: int) -> Dict[str, Tuple[str, ...]]:
    return {f"{r}k": ("-b:a", f"{r}k") for r in rates}


CODECS: Dict[str, Codec] = {
    "x264": Codec("x264", "Video: H.264 / AVC (x264)", "libx264", "h264", 20, X26X_PRESETS, "medium"),
    "x265": Codec("x265", "Video: H.265 / HEVC (x265)", "libx265", "hevc", 22, X26X_PRESETS, "medium"),
    "av1": Codec("av1", "Video: AV1 (SVT-AV1)", "libsvtav1", "av1", 30,
                 tuple(str(i) for i in range(13, -1, -1)), "6"),
}


def _audio(key: str, label: str, encoder: str, codec_name: str, ext: str,
           args: Dict[str, Tuple[str, ...]], default: str) -> Codec:
    return Codec(key, label, encoder, codec_name, 0, tuple(args), default,
                 kind="audio", ext=ext, preset_args=args)


# Audio quality presets: mp3 V0..V4 are LAME VBR levels, the rest are bitrates/levels.
_MP3 = {**{f"V{q}": ("-q:a", str(q)) for q in (0, 2, 4)}, **_bitrates(320, 256, 192, 128)}
for _c in (
    _audio("mp3", "Audio: MP3 (.mp3)", "libmp3lame", "mp3", ".mp3", _MP3, "V0"),
    _audio("aac", "Audio: AAC (.m4a)", "aac", "aac", ".m4a", _bitrates(320, 256, 192, 128, 96), "256k"),
    _audio("opus", "Audio: Opus (.opus)", "libopus", "opus", ".opus",
           _bitrates(256, 192, 160, 128, 96, 64), "160k"),
    _audio("vorbis", "Audio: Ogg Vorbis (.ogg)", "libvorbis", "vorbis", ".ogg",
           {f"q{q}": ("-q:a", str(q)) for q in (10, 8, 7, 6, 5, 4, 3)}, "q6"),
    _audio("flac", "Audio: FLAC, lossless (.flac)", "flac", "flac", ".flac",
           {f"level {n}": ("-compression_level", str(n)) for n in range(13)}, "level 5"),
    _audio("alac", "Audio: ALAC, lossless (.m4a)", "alac", "alac", ".m4a", {"default": ()}, "default"),
):
    CODECS[_c.key] = _c

# Maximum output resolution, measured on the short side so portrait videos work too.
# Videos are only ever downscaled, never upscaled; the aspect ratio is kept.
RESOLUTIONS = {
    "original": "Original resolution",
    "2160p": "2160p (4K UHD)",
    "1440p": "1440p (QHD)",
    "1080p": "1080p (Full HD)",
    "720p": "720p (HD)",
    "480p": "480p (SD)",
}


# Bit depth / HDR handling of re-encoded video.
DEPTHS = {
    "auto": "Auto bit depth",     # x264: 8-bit; x265 and AV1: 10-bit sources stay 10-bit
    "8bit": "Always 8-bit",
    "source": "Same as source",   # pixel format left alone (also keeps 4:2:2 / 4:4:4)
}


def max_lines(resolution: str) -> int:
    """'1080p' -> 1080, 'original' -> 0 (no limit)."""
    return 0 if resolution == "original" else int(resolution.rstrip("p"))


def needs_downscale(stream: dict, resolution: str) -> bool:
    limit = max_lines(resolution)
    w, h = int(stream.get("width") or 0), int(stream.get("height") or 0)
    return bool(limit and w and h and min(w, h) > limit)


CONTAINERS = {
    "same": "Same as source (MKV fallback)",
    ".mkv": "Matroska (.mkv)",
    ".mp4": "MP4 (.mp4)",
}

# Which video codecs each container can hold (by extension).
_VIDEO_OK: Dict[str, set] = {
    ".mkv": {"h264", "hevc", "av1"},
    ".mp4": {"h264", "hevc", "av1"},
    ".m4v": {"h264", "hevc", "av1"},
    ".mov": {"h264", "hevc", "av1"},
    ".webm": {"av1"},
    ".ts": {"h264", "hevc"},
    ".m2ts": {"h264", "hevc"},
    ".mts": {"h264", "hevc"},
}

_MP4_FAMILY = {".mp4", ".m4v", ".mov"}
_TS_FAMILY = {".ts", ".m2ts", ".mts"}

# Subtitle handling per container: codec -> output codec ("copy" or encoder).
_TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
_SUBS_MKV = {**{c: "copy" for c in ("subrip", "ass", "ssa", "webvtt",
                                     "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle")},
             "mov_text": "srt", "text": "srt", "srt": "srt"}
# ASS/SSA are deliberately absent: converting them to mov_text loses styling,
# so such files fall back to MKV instead.
_SUBS_MP4 = {"mov_text": "copy", "dvd_subtitle": "copy",
             **{c: "mov_text" for c in ("subrip", "srt", "webvtt", "text")}}
_SUBS_WEBM = {"webvtt": "copy",
              **{c: "webvtt" for c in ("subrip", "srt", "ass", "ssa", "mov_text", "text")}}
_SUBS_TS = {"dvb_subtitle": "copy", "dvb_teletext": "copy"}

_AUDIO_MP4 = {"aac", "mp3", "ac3", "eac3", "alac", "flac", "opus", "mp2"}
_AUDIO_WEBM = {"opus", "vorbis"}
_AUDIO_TS = {"aac", "mp3", "ac3", "eac3", "mp2", "dts", "truehd", "opus"}


def _sub_table(ext: str) -> Optional[Dict[str, str]]:
    if ext == ".mkv":
        return _SUBS_MKV
    if ext in _MP4_FAMILY:
        return _SUBS_MP4
    if ext == ".webm":
        return _SUBS_WEBM
    if ext in _TS_FAMILY:
        return _SUBS_TS
    return None


def _audio_ok(ext: str, codec: str) -> bool:
    if ext == ".mkv":
        return True
    if ext in _MP4_FAMILY:
        return codec in _AUDIO_MP4 or codec.startswith("pcm_") and ext == ".mov"
    if ext == ".webm":
        return codec in _AUDIO_WEBM
    if ext in _TS_FAMILY:
        return codec in _AUDIO_TS
    return False


# --------------------------------------------------------------------------- #
# Settings / validation
# --------------------------------------------------------------------------- #

@dataclass
class Settings:
    inputs: List[Path]
    output: Path
    codec: str = "x264"              # key of CODECS: a video codec or an audio format
    crf: int = 20                    # video only
    preset: str = "medium"           # video: encoder preset; audio: quality preset
    container: str = "same"          # video only: "same", ".mkv" or ".mp4"
    copy_if_same_codec: bool = True  # copy files already in the target codec/format
    skip_existing: bool = True       # resume: skip outputs that already exist
    depth: str = "auto"              # video only: key of DEPTHS
    resolution: str = "original"     # video only: key of RESOLUTIONS
    lossless_only: bool = False      # audio only: copy lossy sources instead of converting them
    priority: str = "low"            # "normal", "low" or "idle" (see PRIORITIES)


_FFMPEG_HINT = {
    "win32": "winget install ffmpeg, or put ffmpeg.exe and ffprobe.exe next to treeconv",
    "darwin": "brew install ffmpeg",
}.get(sys.platform, "e.g. sudo apt install ffmpeg")


# ffmpeg and ffprobe write UTF-8 on every system. Without this, Windows would decode
# their output with the local code page and fail on e.g. Japanese titles.
_TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}


@lru_cache(maxsize=1)
def _has_console() -> bool:
    import ctypes
    try:
        return ctypes.windll.kernel32.GetConsoleProcessList((ctypes.c_uint32 * 1)(), 1) > 0
    except Exception:
        return False


def _no_window() -> dict:
    """Popen kwargs that keep a console window from flashing up on Windows. With a console of
    our own, ffmpeg shares it instead: no new window, and closing it also stops ffmpeg."""
    if sys.platform != "win32" or _has_console():
        return {}
    return {"creationflags": subprocess.CREATE_NO_WINDOW}


def _query(cmd: List[str], timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                          **_TEXT, **_no_window())


def tool_problems(codec_key: str) -> List[str]:
    """Return a list of problems with the ffmpeg installation (empty = OK)."""
    problems = []
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            problems.append(f"'{tool}' not found. Install ffmpeg first ({_FFMPEG_HINT}).")
    if problems:
        return problems
    enc = CODECS[codec_key].encoder
    try:
        out = _query(["ffmpeg", "-hide_banner", "-encoders"], timeout=30).stdout
        if f" {enc} " not in out:
            problems.append(f"Your ffmpeg build has no '{enc}' encoder.")
    except Exception as exc:  # pragma: no cover
        problems.append(f"Could not query ffmpeg encoders: {exc}")
    return problems


def _within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate(inputs: Sequence[Path], output: Optional[Path]) -> List[str]:
    """Return a list of human readable errors (empty list = valid)."""
    errors: List[str] = []
    if not inputs:
        errors.append("Add at least one input folder.")
    if output is None or str(output).strip() == "":
        errors.append("Choose an output folder.")
        return errors

    out = Path(output).expanduser().resolve()
    if out.exists() and not out.is_dir():
        errors.append(f"Output path exists and is not a folder: {out}")

    seen: Dict[str, Path] = {}
    for raw in inputs:
        inp = Path(raw).expanduser().resolve()
        if not inp.is_dir():
            errors.append(f"Input folder does not exist: {inp}")
            continue
        if not inp.name:
            errors.append(f"Cannot use a filesystem root as input: {inp}")
            continue
        if inp == out:
            errors.append(f"Output folder must be different from input folder: {inp}")
            continue
        if _within(out, inp):
            errors.append(f"Output folder must not be inside input folder {inp}")
            continue
        dest = out / inp.name
        if dest == inp or _within(inp, dest):
            errors.append(f"Destination {dest} would overwrite input folder {inp}")
            continue
        if inp.name in seen:
            errors.append(f"Two input folders share the name '{inp.name}' "
                          f"({seen[inp.name]} and {inp}); they would collide in the output.")
            continue
        seen[inp.name] = inp
    return errors


# --------------------------------------------------------------------------- #
# Scanning
# --------------------------------------------------------------------------- #

@dataclass
class Job:
    kind: str          # "video", "audio" or "other" (by file extension)
    src: Path
    dst: Path          # destination with the *source* extension (final ext decided at run time)
    size: int


@dataclass
class Plan:
    jobs: List[Job] = field(default_factory=list)
    dirs: List[Path] = field(default_factory=list)
    target_kind: str = "video"   # which kind of file gets converted
    # (level, message) for everything the scan could not include. "error": content is
    # missing from the output; "warn": nothing to copy (broken link, link loop).
    issues: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def to_convert(self) -> List[Job]:
        return [j for j in self.jobs if j.kind == self.target_kind]

    @property
    def to_copy(self) -> List[Job]:
        return [j for j in self.jobs if j.kind != self.target_kind]

    @property
    def total_bytes(self) -> int:
        return sum(j.size for j in self.jobs)

    def describe(self) -> str:
        conv = self.to_convert
        text = (f"{len(conv)} {self.target_kind} file(s) to convert ({human_size(sum(j.size for j in conv))}), "
                f"{len(self.to_copy)} other file(s) to copy, {len(self.dirs)} folder(s)")
        return text + (f", {len(self.issues)} item(s) left out" if self.issues else "")


def is_temp_name(name: str) -> bool:
    return ".treeconv-tmp" in name


def remove_leftovers(folders: Sequence[Path], min_age: float = 3600) -> int:
    """Delete temp files of runs that were killed. Recent ones may belong to another treeconv
    that is still running (ffmpeg keeps writing to them), so those are left alone."""
    count = 0
    for folder in folders:
        try:
            with os.scandir(folder) as it:
                for e in it:
                    if e.name.startswith(".") and is_temp_name(e.name) and e.is_file(follow_symlinks=False) \
                            and time.time() - e.stat().st_mtime > min_age:
                        os.unlink(e.path)
                        count += 1
        except OSError:
            continue
    return count


def printable(text: object) -> str:
    """File names on Linux can hold bytes that are not valid text; a UI cannot draw those."""
    return str(text).encode("utf-8", "replace").decode("utf-8")


def file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    return "video" if ext in VIDEO_EXTS else "audio" if ext in AUDIO_EXTS else "other"


def _scan_dir(plan: Plan, folder: Path, dest: Path, out: Path, chain: Tuple[Path, ...]) -> None:
    """Add `folder` to the plan. `chain` holds the real paths of the folders above and
    including it, to stop at links that lead back to one of them."""
    plan.dirs.append(dest)
    try:
        with os.scandir(folder) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        plan.issues.append(("error", f"cannot read folder {folder}: {exc.strerror or exc}"))
        return
    subdirs: List[Tuple[Path, str, Path]] = []
    for e in entries:
        src = folder / e.name
        try:
            link = e.is_symlink()
            if link and not src.exists():
                plan.issues.append(("warn", f"broken link, nothing to copy: {src} -> {os.readlink(src)}"))
                continue
            if e.is_dir():
                # Windows junctions are not reported as links, so resolve everything there
                real = Path(os.path.realpath(src)) if link or sys.platform == "win32" else chain[-1] / e.name
                if any(real == c or _within(c, real) for c in chain):
                    plan.issues.append(("warn", f"link loop, not followed: {src} -> {real}"))
                elif real == out or _within(real, out) or _within(out, real):
                    plan.issues.append(("warn", f"link to the output folder, not followed: {src} -> {real}"))
                else:
                    subdirs.append((src, e.name, real))
            elif not is_temp_name(e.name) and e.name != STATE_NAME:
                plan.jobs.append(Job(file_kind(src), src, dest / e.name, src.stat().st_size))
        except OSError as exc:
            plan.issues.append(("error", f"cannot read {src}: {exc.strerror or exc}"))
    for src, name, real in subdirs:
        _scan_dir(plan, src, dest / name, out, chain + (real,))


def scan(inputs: Sequence[Path], output: Path, codec: str = "x264") -> Plan:
    """List what to do. Links to files and folders are followed: the output gets their content."""
    plan = Plan(target_kind=CODECS[codec].kind)
    out = Path(output).expanduser().resolve()
    for raw in inputs:
        inp = Path(raw).expanduser().resolve()
        _scan_dir(plan, inp, out / inp.name, out, (inp,))
    return plan


def summary_text(s: Dict[str, int]) -> str:
    return (f"{s['converted']} converted, {s['already']} already in target format, "
            f"{s['copied']} other files copied, {s['skipped']} skipped, {s['failed']} failed"
            + (f", {s['incomplete']} INCOMPLETE (shorter than the source, see the log)" if s["incomplete"] else ""))


def has_problems(s: Dict[str, int]) -> bool:
    return bool(s["failed"] or s["incomplete"])


def eta_text(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    minutes = int(seconds / 60 + 0.5)
    if minutes < 1:
        return "ETA under 1 min"
    return f"ETA {minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"ETA {minutes} min"


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# --------------------------------------------------------------------------- #
# Probing and ffmpeg command building
# --------------------------------------------------------------------------- #

def probe(path: Path) -> dict:
    res = _query(["ffprobe", "-v", "error", "-print_format", "json",
                  "-show_streams", "-show_format", str(path)])
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "ffprobe failed")
    info = json.loads(res.stdout or "{}")
    _tell_covers_from_video(path, info)
    return info


_IMAGE_CODECS = {"mjpeg", "png", "bmp", "gif"}


def _tell_covers_from_video(path: Path, info: dict) -> None:
    """Pictures are not always marked as such, and old cameras record real video as Motion JPEG.
    An unmarked image stream counts as video if it is the only one and has several frames."""
    video = [s for s in info.get("streams", []) if s.get("codec_type") == "video"
             and not s.get("disposition", {}).get("attached_pic")]
    images = [s for s in video if s.get("codec_name") in _IMAGE_CODECS]
    if not images or len(images) < len(video):
        return
    for s in images:
        out = _query(["ffprobe", "-v", "error", "-select_streams", str(s["index"]), "-read_intervals", "%+#2",
                      "-show_entries", "packet=stream_index", "-of", "csv", str(path)]).stdout
        s["moving"] = out.count("packet") > 1


def _is_cover(stream: dict) -> bool:
    return bool(stream.get("disposition", {}).get("attached_pic")) or \
        stream.get("codec_name") in _IMAGE_CODECS and not stream.get("moving")


def main_video_streams(info: dict) -> List[dict]:
    return [s for s in info.get("streams", [])
            if s.get("codec_type") == "video" and not _is_cover(s)]


_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}     # PQ (HDR10, Dolby Vision base layer) and HLG


def is_hdr(stream: dict) -> bool:
    return stream.get("color_transfer") in _HDR_TRANSFERS


def is_deep(stream: dict) -> bool:
    """More than 8 bits per component (such pixel formats end in the byte order)."""
    pix = stream.get("pix_fmt") or ""
    return pix.endswith(("le", "be")) and not pix.startswith(("rgb5", "bgr5", "rgb4", "bgr4"))


@lru_cache(maxsize=1)
def can_tonemap() -> bool:
    """HDR -> SDR needs ffmpeg's zscale filter (libzimg), which some builds lack."""
    out = _query(["ffmpeg", "-hide_banner", "-filters"], timeout=30).stdout
    return " zscale " in out and " tonemap " in out


@dataclass(frozen=True)
class Picture:
    """How one video stream is re-encoded."""
    pix_fmt: str      # "" = leave it to ffmpeg (same as source where the encoder can)
    limit: int        # short side limit if the stream has to shrink, else 0
    tonemap: bool     # HDR -> SDR


def plan_picture(stream: dict, s: Settings) -> Picture:
    limit = max_lines(s.resolution) if needs_downscale(stream, s.resolution) else 0
    if s.depth == "source":
        return Picture("", limit, False)
    if s.depth == "8bit" or s.codec == "x264":     # 10-bit H.264 plays almost nowhere
        return Picture("yuv420p", limit, is_hdr(stream) and can_tonemap())
    return Picture("yuv420p10le" if is_deep(stream) else "yuv420p", limit, False)


def _tonemap_filter(stream: dict) -> str:
    # spell out whatever the source leaves untagged, or zscale refuses to convert
    given = ":".join(f"{opt}={default}" for opt, tag, default in (
        ("color_primaries", "color_primaries", "bt2020"), ("colorspace", "color_space", "bt2020nc"),
        ("range", "color_range", "tv")) if stream.get(tag) in (None, "", "unknown", "reserved"))
    return ((f"setparams={given}," if given else "") +
            "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")


# --------------------------------------------------------------------------- #
# Checking the result
# --------------------------------------------------------------------------- #

# Containers without a stored duration: ffprobe's value is an estimate, or is thrown off
# by timestamp jumps. A mismatch is only worth a warning there.
_ROUGH_DURATION = {"mpegts", "mpeg", "mpegvideo", "aac", "mp3", "ac3", "eac3", "dts", "amr", "h264", "hevc"}


def _seconds(value) -> float:
    """'12.5' or '00:00:12.500000000' -> 12.5; anything else -> 0."""
    try:
        total = 0.0
        for part in str(value).split(":"):
            total = total * 60 + float(part)
        return max(total, 0.0) if total < 1e9 else 0.0
    except ValueError:
        return 0.0


def _format_duration(info: dict) -> float:
    fmt = info.get("format", {})
    d = _seconds(fmt.get("duration"))
    if "matroska" in fmt.get("format_name", ""):   # measured from 0, not from the first frame
        d -= _seconds(fmt.get("start_time"))
    return max(d, 0.0)


def _stream_duration(info: dict, stream: dict) -> float:
    d = _seconds(stream.get("duration"))
    if not d:   # Matroska keeps it in a tag, measured from 0
        d = _seconds(stream.get("tags", {}).get("DURATION"))
        if d > _seconds(info.get("format", {}).get("duration")) + 1:
            return 0.0      # stale tag
        d -= _seconds(stream.get("start_time"))
    return max(d, 0.0)


def find_shortfall(src: dict, out: dict, indexes: Sequence[int]) -> Optional[Tuple[float, float]]:
    """(source seconds, output seconds) if the output is clearly shorter than the source.

    `indexes` are the source streams in the order they were written to the output.
    ffmpeg exits normally when a source is cut off or a disk stops answering, so this is
    the only sign that part of a file is missing."""
    by_index = {x["index"]: x for x in src.get("streams", [])}
    pairs = []
    for idx, o in zip(indexes, out.get("streams", [])):
        i = by_index[idx]
        if i.get("codec_type") in ("video", "audio") and not _is_cover(i):
            pairs.append((_stream_duration(src, i), _stream_duration(out, o)))
    pairs = [p for p in pairs if p[0] and p[1]] or [(_format_duration(src), _format_duration(out))]
    for want, got in pairs:
        if want and want - got > min(2.0, 0.5 + 0.1 * want) + 0.002 * want:
            return want, got
    return None


def clock(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


# --------------------------------------------------------------------------- #
# Record of earlier runs
# --------------------------------------------------------------------------- #

STATE_NAME = ".treeconv-state.jsonl"


class History:
    """What each converted file was made from, and how. Kept in the output folder.

    One JSON object per line, appended as files finish (the last line for an output counts),
    so a crash loses at most the file being written. Paths are relative: the output folder
    and the sources can move."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / STATE_NAME
        self.entries: Dict[str, dict] = {}
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        lines = text.splitlines()
        for line in lines:
            try:
                rec = json.loads(line)
                out = rec.pop("out")
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if rec:
                self.entries[out] = rec
            else:
                self.entries.pop(out, None)
        if (text and not text.endswith("\n")) or len(lines) > 2 * len(self.entries) + 100:
            self._rewrite()

    def _rewrite(self) -> None:
        tmp = self.path.with_name(self.path.name + ".new")
        try:
            tmp.write_text("".join(json.dumps({"out": k, **v}) + "\n" for k, v in self.entries.items()),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def get(self, dst: Path) -> Optional[dict]:
        return self.entries.get(self.rel(dst))

    def put(self, dst: Path, rec: dict) -> None:
        """Store `rec` for an output; an empty one removes the entry."""
        key = self.rel(dst)
        if rec:
            self.entries[key] = rec
        elif self.entries.pop(key, None) is None:
            return
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"out": key, **rec}) + "\n")


def _same_time(a: float, b: float) -> bool:
    return abs(a - b) <= 2      # FAT/exFAT store times in 2 s steps


@dataclass
class StreamPlan:
    ext: str                                  # output extension
    maps: List[Tuple[int, str, str]]          # (input index, kind, action: 'encode'|'copy'|<sub encoder>)
    dropped: List[str]                        # human readable descriptions of dropped streams
    notes: List[str]


def _describe(s: dict) -> str:
    lang = s.get("tags", {}).get("language", "")
    title = s.get("tags", {}).get("title", "")
    extra = ", ".join(x for x in (lang, title) if x)
    return f"#{s.get('index')} {s.get('codec_type')}/{s.get('codec_name')}" + (f" ({extra})" if extra else "")


def _plan_for_ext(info: dict, ext: str, target: str, remux: bool) -> Tuple[List[Tuple[int, str, str]], List[str]]:
    """Return (maps, unsupported) for a given output container extension."""
    maps: List[Tuple[int, str, str]] = []
    unsupported: List[str] = []
    subs = _sub_table(ext)
    for s in info.get("streams", []):
        idx, ctype, cname = s["index"], s.get("codec_type"), s.get("codec_name", "")
        if ctype == "video":
            if _is_cover(s):
                if ext in _MP4_FAMILY or ext == ".mkv":
                    maps.append((idx, "cover", "copy"))
                # covers elsewhere are silently dropped (not a subtitle / not content)
            elif target in _VIDEO_OK.get(ext, set()):
                maps.append((idx, "video", "copy" if remux else "encode"))
            else:
                unsupported.append(_describe(s))
        elif ctype == "audio":
            if _audio_ok(ext, cname):
                maps.append((idx, "audio", "copy"))
            else:
                unsupported.append(_describe(s))
        elif ctype == "subtitle":
            action = subs.get(cname) if subs else None
            if action:
                maps.append((idx, "subtitle", action))
            else:
                unsupported.append(_describe(s))
        elif ctype == "attachment":
            if ext == ".mkv":
                maps.append((idx, "attachment", "copy"))
            else:
                unsupported.append(_describe(s))
        # data streams (timecodes, chapters-as-data, ...) are dropped on purpose
    return maps, unsupported


def plan_streams(info: dict, src_ext: str, container: str, target: str, remux: bool = False) -> StreamPlan:
    """Pick the output container and per-stream actions. `target` is an ffprobe codec name."""
    src_ext = src_ext.lower()
    wanted = src_ext if container == "same" else container
    candidates = [wanted] if wanted == ".mkv" else [wanted, ".mkv"]
    notes: List[str] = []
    best = None
    for ext in candidates:
        maps, unsupported = _plan_for_ext(info, ext, target, remux)
        has_video = any(k == "video" for _, k, _ in maps)
        if has_video and not unsupported:
            if ext != wanted:
                notes.append(f"container switched {wanted} -> {ext} so every stream (incl. subtitles) is kept")
            return StreamPlan(ext, maps, [], notes)
        score = (has_video, -len(unsupported))     # the video matters most
        if best is None or score > best[0]:
            best = (score, ext, maps, unsupported)
    _, ext, maps, unsupported = best  # type: ignore[misc]
    if ext != wanted:
        notes.append(f"container switched {wanted} -> {ext}")
    return StreamPlan(ext, maps, unsupported, notes)


# Encoders use every core by default. Lowering ffmpeg's priority lets the OS hand
# those cores to other programs first, so encoding only takes CPU/disk time that
# would otherwise sit unused and the desktop stays responsive.
PRIORITIES = {
    "normal": "Normal priority",
    "low": "Low priority",
    "idle": "Idle only",
}


def priority_wrap(cmd: List[str], priority: str) -> Tuple[List[str], dict]:
    """Return (cmd, extra Popen kwargs) so the process runs at `priority`."""
    if priority not in ("low", "idle"):
        return cmd, _no_window()
    if sys.platform == "win32":
        flag = (subprocess.IDLE_PRIORITY_CLASS if priority == "idle"
                else subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        return cmd, {"creationflags": flag | _no_window().get("creationflags", 0)}
    prefix: List[str] = []
    if sys.platform.startswith("linux"):
        if priority == "idle" and shutil.which("chrt"):
            prefix += ["chrt", "--idle", "0"]       # SCHED_IDLE: runs only on idle CPUs
        if shutil.which("ionice"):
            prefix += ["ionice", "-c", "3"] if priority == "idle" else ["ionice", "-c", "2", "-n", "7"]
    if shutil.which("nice"):
        prefix += ["nice", "-n", "19" if priority == "idle" else "10"]
    return prefix + cmd, {}


def _needs_custom_tags(info: dict) -> bool:
    """Phones store location, model etc. under names that MP4/MOV files only keep on request.
    Not done for every file: common tags such as the title are then stored in a way that
    fewer players read."""
    tags = {k.lower() for k in info.get("format", {}).get("tags", {})}
    return any(k.startswith("com.") or k in ("make", "model") for k in tags)


def build_ffmpeg_cmd(src: Path, tmp: Path, info: dict, sp: StreamPlan, s: Settings) -> List[str]:
    codec = CODECS[s.codec]
    streams = {x["index"]: x for x in info.get("streams", [])}
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
           "-nostats", "-progress", "pipe:1", "-i", str(src)]
    for idx, _, _ in sp.maps:
        cmd += ["-map", f"0:{idx}"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0"]
    for o, (idx, kind, action) in enumerate(sp.maps):
        if kind == "video" and action == "encode":
            cmd += [f"-c:{o}", codec.encoder, f"-crf:{o}", str(s.crf), f"-preset:{o}", s.preset]
            pic = plan_picture(streams[idx], s)
            filters = []
            if pic.limit:   # shrink the short side to the limit; -2 keeps aspect, even size
                filters.append(f"scale=w='if(gte(iw,ih),-2,min(iw,{pic.limit}))'"
                               f":h='if(gte(iw,ih),min(ih,{pic.limit}),-2)':flags=lanczos")
            elif int(streams[idx].get("width") or 0) % 2 or int(streams[idx].get("height") or 0) % 2:
                filters.append("crop=trunc(iw/2)*2:trunc(ih/2)*2")   # encoders need even sizes
            if pic.tonemap:
                filters.append(_tonemap_filter(streams[idx]))
                cmd += [f"-color_primaries:{o}", "bt709", f"-color_trc:{o}", "bt709",
                        f"-colorspace:{o}", "bt709", f"-color_range:{o}", "tv"]
            if filters:
                cmd += [f"-filter:{o}", ",".join(filters)]
            if pic.pix_fmt:
                cmd += [f"-pix_fmt:{o}", pic.pix_fmt]
            if s.codec == "x265":
                cmd += [f"-x265-params:{o}", "log-level=error"]
                if sp.ext in _MP4_FAMILY:
                    cmd += [f"-tag:{o}", "hvc1"]
        else:
            cmd += [f"-c:{o}", action]
    if sp.ext in _MP4_FAMILY:
        if _needs_custom_tags(info):
            # these three describe the source file itself and would be stored as if they were tags
            cmd += ["-movflags", "+faststart+use_metadata_tags", "-metadata", "major_brand=",
                    "-metadata", "minor_version=", "-metadata", "compatible_brands="]
        else:
            cmd += ["-movflags", "+faststart"]
    cmd += ["-max_muxing_queue_size", "9999", str(tmp)]
    return cmd


# Containers that can carry cover art (as an attached picture) for audio.
_COVER_OK = {".mp3", ".m4a", ".flac"}


_LOSSLESS = {"flac", "alac", "ape", "wavpack", "tta", "tak", "truehd", "mlp", "wmalossless", "shorten", "als",
             "mp4als", "dst", "ralf"}


def is_lossless(stream: dict) -> bool:
    name = stream.get("codec_name") or ""
    if name.startswith("pcm_"):
        return name not in ("pcm_alaw", "pcm_mulaw", "pcm_vidc")
    return name in _LOSSLESS or name.startswith("dsd_") or \
        name == "dts" and "HD MA" in (stream.get("profile") or "")


# Opus knows eight speaker layouts. Others go to the nearest one with room for every channel;
# ffmpeg's own choice can drop some.
_OPUS_LAYOUTS = {"mono", "stereo", "3.0", "quad", "5.0", "5.1", "6.1", "7.1"}
_TO_OPUS = {"5.1(side)": "5.1", "5.0(side)": "5.0", "quad(side)": "quad", "3.0(back)": "quad", "4.0": "5.0",
            "2.1": "5.1", "3.1": "5.1", "4.1": "5.1", "downmix": "stereo"}


def opus_layout(stream: dict) -> str:
    """The layout to convert to, or "" if none is needed."""
    layout = stream.get("channel_layout") or ""
    if not layout or layout in _OPUS_LAYOUTS:
        return ""
    return _TO_OPUS.get(layout, "7.1")


def build_audio_cmd(src: Path, tmp: Path, info: dict, s: Settings) -> List[str]:
    codec = CODECS[s.codec]
    streams = info.get("streams", [])
    audio = next(x for x in streams if x.get("codec_type") == "audio")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
           "-nostats", "-progress", "pipe:1", "-i", str(src), "-map", f"0:{audio['index']}"]
    cover = next((x for x in streams if x.get("codec_type") == "video" and _is_cover(x)
                  and x.get("codec_name") in ("mjpeg", "png")), None)
    if cover is not None and codec.ext in _COVER_OK:
        cmd += ["-map", f"0:{cover['index']}", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    # Tags live in the container (FLAC, MP3, M4A) or on the stream (Ogg, Opus).
    has_format_tags = bool(info.get("format", {}).get("tags"))
    cmd += ["-map_metadata", "0" if has_format_tags else f"0:s:{audio['index']}", "-map_chapters", "-1"]
    cmd += ["-c:a", codec.encoder, *codec.preset_args.get(s.preset, codec.preset_args[codec.default_preset])]
    if codec.key == "opus" and opus_layout(audio):
        cmd += ["-af", f"aformat=channel_layouts={opus_layout(audio)}"]
    if codec.ext == ".mp3":
        cmd += ["-id3v2_version", "3"]     # ID3v2.3: read by every player, incl. Windows Explorer
    if codec.ext == ".m4a":
        cmd += ["-movflags", "+faststart"]
    cmd += [str(tmp)]
    return cmd


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #

class Callbacks:
    """Override any of these; all are called from the worker thread."""

    def log(self, msg: str, level: str = "info") -> None: ...
    def file_start(self, index: int, total: int, job: Job) -> None: ...
    def file_progress(self, fraction: float, speed: str) -> None: ...
    def overall(self, fraction: float, eta: Optional[float]) -> None: ...   # eta: seconds or None
    def finished(self, summary: Dict[str, int], cancelled: bool) -> None: ...


class Progress:
    """Overall progress and time left.

    Converting a byte takes far longer than copying one, and skipped files take no time, so
    each kind of work has its own measured speed. Files still to come that may turn out to be
    skipped are assumed to need the work."""

    COPY_WEIGHT = 0.03          # share of the bar for a copied byte, compared to a converted one
    COPY_SPEED = 100e6          # bytes/s, until measured

    def __init__(self, plan: Plan, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.target = plan.target_kind
        self.left = {True: sum(j.size for j in plan.to_convert), False: sum(j.size for j in plan.to_copy)}
        self.total = self._weigh(self.left)
        self.bytes = {True: 0.0, False: 0.0}     # worked on, by kind (True = to convert)
        self.secs = {True: 0.0, False: 0.0}
        self.start(None)

    def _weigh(self, n: Dict[bool, float]) -> float:
        return n[True] + n[False] * self.COPY_WEIGHT

    def start(self, job: Optional[Job]) -> None:
        self.job, self.since = job, self.clock()

    def now(self, fraction: float) -> Tuple[float, Optional[float]]:
        """(overall fraction, seconds left) with the current file at `fraction`."""
        left, done, secs = dict(self.left), dict(self.bytes), dict(self.secs)
        if self.job:
            kind = self.job.kind == self.target
            left[kind] -= fraction * self.job.size
            done[kind] += fraction * self.job.size
            secs[kind] += self.clock() - self.since
        overall = 1 - self._weigh(left) / self.total if self.total else 1.0
        eta = left[False] * (secs[False] / done[False] if secs[False] > 1 and done[False] else 1 / self.COPY_SPEED)
        if left[True] > 0:
            if secs[True] < 3 or not done[True]:
                return overall, None            # too early to tell
            eta += left[True] * secs[True] / done[True]
        return overall, eta

    def finish(self, skipped: bool) -> Tuple[float, Optional[float]]:
        assert self.job
        kind = self.job.kind == self.target
        self.left[kind] -= self.job.size
        if not skipped:
            self.bytes[kind] += self.job.size
            self.secs[kind] += self.clock() - self.since
        self.start(None)
        return self.now(0)


class Converter:
    def __init__(self, settings: Settings, plan: Plan, cb: Callbacks):
        self.s = settings
        self.plan = plan
        self.cb = cb
        self._cancel = threading.Event()
        self._proc: Optional[subprocess.Popen] = None

    # -- control ------------------------------------------------------------ #
    def cancel(self) -> None:
        self._cancel.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # -- main loop ------------------------------------------------------------ #
    def run(self) -> Dict[str, int]:
        summary = {"converted": 0, "already": 0, "copied": 0, "skipped": 0, "failed": 0, "incomplete": 0}
        for level, msg in self.plan.issues:
            self.cb.log(("NOT INCLUDED: " if level == "error" else "") + msg, level)
            summary["failed"] += level == "error"
        # Who owns each output name. A file that keeps its own name comes first, so a
        # converted file (E01.avi -> E01.mkv) never takes the place of a real E01.mkv.
        self._owner: Dict[str, Path] = {self._key(d): d for d in self.plan.dirs}
        self._stems: Dict[str, List[Job]] = {}
        for job in self.plan.jobs:
            self._owner.setdefault(self._key(job.dst), job.src)
            self._stems.setdefault(self._key(job.dst.with_suffix("")), []).append(job)
        for d in self.plan.dirs:
            d.mkdir(parents=True, exist_ok=True)
        self.history = History(Path(self.s.output).expanduser().resolve())
        stale = remove_leftovers(self.plan.dirs)
        if stale:
            self.cb.log(f"removed {stale} unfinished file(s) of an earlier run")
        self._lossy_warned = False
        progress = Progress(self.plan)
        jobs = self.plan.jobs
        for i, job in enumerate(jobs, 1):
            if self.cancelled:
                break
            self.cb.file_start(i, len(jobs), job)
            progress.start(job)

            def on_progress(frac: float, speed: str = "") -> None:
                self.cb.file_progress(frac, speed)
                self.cb.overall(*progress.now(frac))

            status = "failed"
            try:
                if job.kind != self.plan.target_kind:
                    status = self._do_copy(job)
                elif job.kind == "video":
                    status = self._do_video(job, on_progress)
                else:
                    status = self._do_audio(job, on_progress)
                summary[status] += 1
            except Exception as exc:
                if self.cancelled:
                    break
                summary["failed"] += 1
                self.cb.log(f"FAILED {job.src}: {exc}", "error")
            if self.cancelled:
                break
            self.cb.file_progress(1.0, "")
            self.cb.overall(*progress.finish(skipped=status == "skipped"))
        self.cb.finished(summary, self.cancelled)
        return summary

    @staticmethod
    def _key(path: Path) -> str:
        """Output names that differ only in case are the same file on Windows and macOS."""
        return str(path).casefold() if sys.platform in ("win32", "darwin") else str(path)

    def _claim(self, dst: Path, src: Path, encoding: str) -> Path:
        """Reserve an output name. If another source has it (song.flac and song.wav both
        becoming song.mp3), add the original encoding: song_pcm_s16le.mp3."""
        name, n = dst, 1
        while self._owner.setdefault(self._key(name), src) != src:
            name = dst.with_name(f"{dst.stem}_{encoding}{'' if n == 1 else f'_{n}'}{dst.suffix}")
            n += 1
        if name != dst:
            self.cb.log(f"{src.name}: written as {name.name}, because {dst.name} "
                        f"belongs to {self._owner[self._key(dst)].name}", "warn")
        return name

    # -- resuming --------------------------------------------------------------- #
    def _record(self, job: Job, settings: dict, incomplete: bool) -> dict:
        st = job.src.stat()
        rec = {"src": self.history.rel(job.dst), "size": st.st_size, "mtime": st.st_mtime, "settings": settings}
        return {**rec, "incomplete": True} if incomplete else rec

    def _remember(self, dst: Path, rec: dict) -> None:
        try:
            self.history.put(dst, rec)
        except OSError as exc:
            self.cb.log(f"cannot update {self.history.path}: {exc}", "warn")

    def _up_to_date(self, job: Job, dst: Path, settings: dict, info: dict, indexes: Sequence[int]) -> bool:
        """True if `dst` exists and was made from this source with these settings."""
        if not self.s.skip_existing or not dst.exists():
            return False
        now, rec = self._record(job, settings, False), self.history.get(dst)
        if rec is not None:
            if rec.get("incomplete"):
                why = "it was incomplete"
            elif (rec.get("src"), rec.get("size")) != (now["src"], now["size"]) or \
                    not _same_time(rec.get("mtime", 0), now["mtime"]):
                why = "the source changed"
            elif rec.get("settings") != settings:
                why = "the settings changed"
            else:
                return True
        else:
            # Made by treeconv 0.2.1 or older, or not by treeconv. Outputs get the time of
            # their source, which tells the two apart; the settings used are unknown.
            made = dst.stat().st_mtime
            if not _same_time(made, now["mtime"]):
                others = self._stems[self._key(job.dst.with_suffix(""))]
                if not any(j is not job and _same_time(made, j.src.stat().st_mtime) for j in others):
                    self.cb.log(f"{dst.name} exists but was not made from the current {job.src.name}; kept. "
                                "Turn off skipping of existing files (--overwrite) to replace it", "warn")
                    return True
                why = "it was made from another file of the same name"
            else:
                try:
                    old = probe(dst)
                except (RuntimeError, ValueError):
                    old = {}
                kind = CODECS[self.s.codec].kind
                names = {x.get("codec_name") for x in old.get("streams", [])
                         if x.get("codec_type") == kind and not _is_cover(x)}
                if names != {CODECS[self.s.codec].codec_name}:
                    why = "it is in another format"
                elif find_shortfall(info, old, indexes) and not self._rough(info):
                    why = "it is shorter than the source"
                else:
                    return True
        self.cb.log(f"redoing {dst.name}: {why}")
        return False

    # -- encoding --------------------------------------------------------------- #
    @staticmethod
    def _rough(info: dict) -> bool:
        return bool(_ROUGH_DURATION & set(info.get("format", {}).get("format_name", "").split(",")))

    def _produce(self, job: Job, dst: Path, make_cmd: Callable[[Path], List[str]], info: dict,
                 indexes: Sequence[int], settings: dict, on_progress: Callable[..., None]) -> bool:
        """Run ffmpeg into a temp file, check it, move it into place. False if it is incomplete."""
        duration = _seconds(info.get("format", {}).get("duration")) or \
            max((_seconds(x.get("duration")) for x in info.get("streams", [])), default=0.0)
        tmp = dst.with_name(f".{dst.stem}.treeconv-tmp{dst.suffix}")
        try:
            errors = self._run_ffmpeg(make_cmd(tmp), duration, on_progress)
            if self.cancelled:
                raise RuntimeError("cancelled")
            if errors:
                self.cb.log(f"{job.src.name}: ffmpeg reported problems, check the result:\n    "
                            + "\n    ".join(errors[-5:]), "warn")
            short = find_shortfall(info, probe(tmp), indexes)
            if short:
                msg = f"the source is {clock(short[0])} long but only {clock(short[1])} could be converted"
                if self._rough(info):
                    self.cb.log(f"{job.src.name}: {msg}. This format's duration is only an estimate, "
                                "so the result may be fine", "warn")
                    short = None
                elif dst.exists() and not (self.history.get(dst) or {}).get("incomplete"):
                    raise RuntimeError(f"{msg}; the existing {dst.name} was kept")
                else:
                    self.cb.log(f"INCOMPLETE {job.src}: {msg}. The source is probably damaged", "error")
            os.replace(tmp, dst)
            shutil.copystat(job.src, dst)
            self._remember(dst, self._record(job, settings, bool(short)))
            return not short
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # -- plain copy ----------------------------------------------------------- #
    def _do_copy(self, job: Job, status: str = "copied") -> str:
        dst = self._claim(job.dst, job.src, job.src.suffix[1:].lower() or "copy")
        if self.s.skip_existing and dst.exists() and not self.history.get(dst):
            st_s, st_d = job.src.stat(), dst.stat()
            if st_s.st_size == st_d.st_size and int(st_d.st_mtime) >= int(st_s.st_mtime):
                return "skipped"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(job.src, dst)
        self._remember(dst, {})      # it may have been a converted file before
        self.cb.log(f"copied   {job.src.name}", "dim")
        return status

    # -- video ---------------------------------------------------------------- #
    def _do_video(self, job: Job, on_progress: Callable[..., None]) -> str:
        codec = CODECS[self.s.codec]
        info = probe(job.src)
        vids = main_video_streams(info)
        if not vids:
            self.cb.log(f"no video stream in {job.src.name}; copying as-is", "warn")
            return self._do_copy(job)

        scale = [v for v in vids if needs_downscale(v, self.s.resolution)]
        remux = self.s.copy_if_same_codec and not scale and \
            all(v.get("codec_name") == codec.codec_name for v in vids)
        if remux and self.s.container == "same":
            self.cb.log(f"already {codec.codec_name}: {job.src.name}", "dim")
            return self._do_copy(job, "already")

        sp = plan_streams(info, job.src.suffix, self.s.container, codec.codec_name, remux)
        if not any(k == "video" for _, k, _ in sp.maps):
            raise RuntimeError(f"no container can hold {codec.codec_name} video for this file")
        dst = job.dst if sp.ext == job.src.suffix.lower() else job.dst.with_suffix(sp.ext)
        dst = self._claim(dst, job.src, vids[0].get("codec_name") or "video")
        indexes = [i for i, _, _ in sp.maps]
        pictures = [] if remux else [plan_picture(v, self.s) for v in vids]
        settings = {"codec": "copy"} if remux else {
            "codec": self.s.codec, "crf": self.s.crf, "preset": self.s.preset,
            "video": [[p.pix_fmt, p.limit, p.tonemap] for p in pictures]}
        if self._up_to_date(job, dst, settings, info, indexes):
            self.cb.log(f"up to date, skipped {dst.name}", "dim")
            return "skipped"

        if any(p.pix_fmt == "yuv420p" and is_hdr(v) and not p.tonemap for v, p in zip(vids, pictures)) \
                and (self.s.codec == "x264" or self.s.depth == "8bit"):
            self.cb.log(f"{job.src.name}: HDR, but this ffmpeg has no zscale filter to convert it to SDR; "
                        "colours will look washed out", "warn")
        for n in sp.notes:
            self.cb.log(f"{job.src.name}: {n}", "warn")
        for d in sp.dropped:
            self.cb.log(f"{job.src.name}: stream cannot be kept in {sp.ext}, dropped: {d}", "warn")

        n_subs = sum(1 for _, k, _ in sp.maps if k == "subtitle")
        n_aud = sum(1 for _, k, _ in sp.maps if k == "audio")
        verb = "remuxing" if remux else "encoding"
        size = f", {scale[0]['width']}x{scale[0]['height']} -> {self.s.resolution}" if scale else ""
        if any(p.tonemap for p in pictures):
            size += ", HDR -> SDR"
        self.cb.log(f"{verb} {job.src.name}  [{n_aud} audio, {n_subs} subtitle stream(s){size}]")

        complete = self._produce(job, dst, lambda tmp: build_ffmpeg_cmd(job.src, tmp, info, sp, self.s),
                                 info, indexes, settings, on_progress)
        return "incomplete" if not complete else "already" if remux else "converted"

    # -- audio ---------------------------------------------------------------- #
    def _do_audio(self, job: Job, on_progress: Callable[..., None]) -> str:
        codec = CODECS[self.s.codec]
        info = probe(job.src)
        if main_video_streams(info):
            self.cb.log(f"{job.src.name} contains video; copying as-is", "warn")
            return self._do_copy(job)
        audio = [x for x in info.get("streams", []) if x.get("codec_type") == "audio"]
        if not audio:
            self.cb.log(f"no audio stream in {job.src.name}; copying as-is", "warn")
            return self._do_copy(job)
        if self.s.copy_if_same_codec and audio[0].get("codec_name") == codec.codec_name:
            self.cb.log(f"already {codec.codec_name}: {job.src.name}", "dim")
            return self._do_copy(job, "already")
        if not is_lossless(audio[0]):
            if self.s.lossless_only:
                self.cb.log(f"lossy ({audio[0].get('codec_name')}), copied unchanged: {job.src.name}", "dim")
                return self._do_copy(job)
            if codec.codec_name in _LOSSLESS and not self._lossy_warned:
                self._lossy_warned = True
                self.cb.log(f"{job.src.name} is lossy ({audio[0].get('codec_name')}): as {codec.key.upper()} it gets "
                            "bigger but not better. Use \"Lossless sources only\" (--lossless-only) to copy such "
                            "files instead. Shown once per run", "warn")
        if len(audio) > 1:
            self.cb.log(f"{job.src.name}: {len(audio)} audio streams, converting the first", "warn")

        dst = self._claim(job.dst.with_suffix(codec.ext), job.src, audio[0].get("codec_name") or "audio")
        settings, indexes = {"codec": self.s.codec, "preset": self.s.preset}, [audio[0]["index"]]
        if self._up_to_date(job, dst, settings, info, indexes):
            self.cb.log(f"up to date, skipped {dst.name}", "dim")
            return "skipped"
        self.cb.log(f"encoding {job.src.name} -> {dst.suffix}")
        complete = self._produce(job, dst, lambda tmp: build_audio_cmd(job.src, tmp, info, self.s),
                                 info, indexes, settings, on_progress)
        return "converted" if complete else "incomplete"

    def _run_ffmpeg(self, cmd: List[str], duration: float, on_progress: Callable[..., None]) -> List[str]:
        """Returns what ffmpeg complained about, even though it finished."""
        cmd, extra = priority_wrap(cmd, self.s.priority)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=1, **_TEXT, **extra)
        self._proc = proc
        err_lines: List[str] = []

        def drain() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                err_lines.append(line.rstrip())
                del err_lines[:-30]

        t = threading.Thread(target=drain, daemon=True)
        t.start()
        try:
            speed = ""
            assert proc.stdout is not None
            for line in proc.stdout:
                key, _, val = line.strip().partition("=")
                if key == "speed":
                    speed = val.strip()
                elif key in ("out_time_us", "out_time_ms") and duration > 0:
                    try:
                        secs = int(val) / 1_000_000
                    except ValueError:
                        continue
                    on_progress(min(max(secs / duration, 0.0), 1.0), speed)
            proc.wait()
        except BaseException:       # Ctrl+C: stop ffmpeg before the temp file is removed
            proc.kill()
            proc.wait()
            raise
        finally:
            t.join(timeout=2)
            proc.stdout.close()
            if not t.is_alive():
                proc.stderr.close()
        self._proc = None
        if proc.returncode != 0 and not self.cancelled:
            msg = "\n".join(err_lines[-8:]) or f"ffmpeg exited with code {proc.returncode}"
            raise RuntimeError(msg)
        return err_lines
