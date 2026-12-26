"""Subtitle styling, encoding, path escaping, and timestamp-shifting utilities."""

import os
import re
import tempfile
from typing import List, Optional, Tuple

from core.models import FileOverride, SubtitleStyle

SUBTITLE_ENCODINGS: List[str] = ["", "UTF-8", "Big5", "GBK", "Shift_JIS"]

_SRT_VTT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})([,.])(\d{3})"
)
_ASS_TIME_RE = re.compile(r"(\d+):(\d{2}):(\d{2})\.(\d{2})")


def escape_ffmpeg_filter_path(path: str) -> str:
    """Escape a filesystem path for use inside an FFmpeg filter argument."""
    escaped = os.path.abspath(path).replace("\\", "/")
    escaped = escaped.replace(":", r"\:")
    # Inside FFmpeg single-quoted filter option strings, a literal single quote
    # requires closing, triple-backslash escaping, and reopening.
    escaped = escaped.replace("'", r"'\\\''")
    escaped = escaped.replace("[", r"\[")
    escaped = escaped.replace("]", r"\]")
    escaped = escaped.replace(",", r"\,")
    escaped = escaped.replace(";", r"\;")
    return escaped


def css_hex_to_ass_color(hex_rgb: str, opacity: float = 1.0) -> str:
    """Convert ``#RRGGBB`` and opacity (0=transparent..1=opaque) to ASS ``&HAABBGGRR``."""
    raw = (hex_rgb or "#FFFFFF").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    if not re.match(r"^[0-9a-fA-F]{6}$", raw):
        raw = "FFFFFF"
    rr, gg, bb = raw[0:2], raw[2:4], raw[4:6]
    clamped = max(0.0, min(1.0, float(opacity)))
    # In ASS, alpha 00 is opaque and FF is fully transparent.
    alpha = int(round((1.0 - clamped) * 255))
    return f"&H{alpha:02X}{bb.upper()}{gg.upper()}{rr.upper()}"


def build_force_style(style: SubtitleStyle) -> str:
    """Build a libass ``force_style`` string for the FFmpeg ``subtitles`` filter."""
    parts: List[str] = []
    font_name = (style.font_name or "").strip().replace(",", " ").replace("'", "")
    if font_name:
        parts.append(f"FontName={font_name}")

    parts.append(f"FontSize={max(8, int(style.font_size))}")
    parts.append(f"PrimaryColour={css_hex_to_ass_color(style.primary_color, 1.0)}")
    parts.append(f"OutlineColour={css_hex_to_ass_color(style.outline_color, 1.0)}")

    if style.box_enabled:
        parts.append("BorderStyle=3")
        parts.append(
            f"BackColour={css_hex_to_ass_color(style.box_color, style.box_opacity)}"
        )
        parts.append(f"Outline={max(0.0, float(style.outline_width)):g}")
        parts.append("Shadow=0")
    else:
        parts.append("BorderStyle=1")
        parts.append(f"BackColour={css_hex_to_ass_color('#000000', 0.5)}")
        parts.append(f"Outline={max(0.0, float(style.outline_width)):g}")
        parts.append(f"Shadow={max(0.0, float(style.shadow_depth)):g}")

    parts.append(f"MarginV={max(0, int(style.margin_v))}")
    return ",".join(parts)


def _format_srt_vtt_ms(total_ms: int, sep: str) -> str:
    clamped = max(0, total_ms)
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{sep}{ms:03d}"


def _format_ass_cs(total_cs: int) -> str:
    clamped = max(0, total_cs)
    hours, rem = divmod(clamped, 360_000)
    minutes, rem = divmod(rem, 6_000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _read_subtitle_text(src_path: str, encoding: str) -> Tuple[str, str]:
    """Read subtitle text trying the requested encoding first, then common fallbacks."""
    candidates = [encoding] if encoding else []
    for enc in ("utf-8-sig", "utf-8", "cp950", "gbk", "shift_jis", "latin-1"):
        if enc not in candidates:
            candidates.append(enc)
    for enc in candidates:
        try:
            with open(src_path, "r", encoding=enc) as handle:
                return handle.read(), enc
        except (UnicodeDecodeError, LookupError):
            continue
    with open(src_path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read(), "utf-8"


def shift_subtitle_file(
    src_path: str,
    offset_sec: float,
    work_dir: Optional[str] = None,
    encoding: str = "",
) -> str:
    """Write a UTF-8 timestamp-shifted copy of an SRT/VTT/ASS subtitle file."""
    ext = os.path.splitext(src_path)[1].lower() or ".srt"
    content, _ = _read_subtitle_text(src_path, encoding)

    if ext in (".ass", ".ssa"):
        delta_cs = int(round(offset_sec * 100))

        def _shift_ass_line(line: str) -> str:
            cleaned = line.lstrip("\ufeff")
            stripped = cleaned.lstrip()
            if not stripped.startswith(("Dialogue:", "Comment:")):
                return cleaned
            leading_ws = cleaned[: len(cleaned) - len(stripped)]
            parts = stripped.split(",", 9)
            if len(parts) < 3:
                return cleaned
            for idx in (1, 2):
                m = _ASS_TIME_RE.fullmatch(parts[idx].strip())
                if m:
                    h, mn, s, cs = map(int, m.groups())
                    total = ((h * 3600 + mn * 60 + s) * 100 + cs) + delta_cs
                    parts[idx] = _format_ass_cs(total)
            return leading_ws + ",".join(parts)

        shifted = "\n".join(_shift_ass_line(ln) for ln in content.splitlines())
    else:
        delta_ms = int(round(offset_sec * 1000))

        def _shift_match(m: re.Match) -> str:
            h, mn, s, sep, ms = m.groups()
            total = (
                (int(h) * 3600 + int(mn) * 60 + int(s)) * 1000 + int(ms)
            ) + delta_ms
            return _format_srt_vtt_ms(total, sep)

        # Shift only SRT/VTT cue timing lines so dialogue text with timestamps is untouched.
        shifted = "\n".join(
            _SRT_VTT_TIME_RE.sub(_shift_match, ln) if "-->" in ln else ln
            for ln in content.splitlines()
        )
    if content.endswith(("\n", "\r")):
        shifted += "\n"

    if work_dir:
        os.makedirs(work_dir, exist_ok=True)
    fd, out_path = tempfile.mkstemp(prefix="vc_sub_shift_", suffix=ext, dir=work_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(shifted)
    return out_path


def build_subtitles_filter(
    source_path: str,
    override: FileOverride,
    stream_rel_index: Optional[int] = None,
    work_dir: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """Build an FFmpeg ``subtitles=...`` filter string.

    Returns ``(filter_expr, temp_file_to_cleanup_or_None)``.
    """
    temp_file: Optional[str] = None
    target_path = source_path
    encoding = (override.subtitle_encoding or "").strip()

    # Only external files can be timestamp-shifted cleanly via a temp copy.
    if (
        stream_rel_index is None
        and abs(float(override.subtitle_offset or 0.0)) > 1e-3
        and os.path.isfile(source_path)
    ):
        temp_file = shift_subtitle_file(
            source_path,
            float(override.subtitle_offset),
            work_dir=work_dir,
            encoding=encoding,
        )
        target_path = temp_file
        # Shifted temp copies are always saved as UTF-8.
        encoding = "UTF-8"

    escaped_path = escape_ffmpeg_filter_path(target_path)
    options = [f"filename='{escaped_path}'"]

    if stream_rel_index is not None:
        options.append(f"si={int(stream_rel_index)}")
    if encoding:
        options.append(f"charenc={encoding}")

    force_style = build_force_style(override.subtitle_style)
    if force_style:
        escaped_style = force_style.replace("'", r"\'")
        options.append(f"force_style='{escaped_style}'")

    return "subtitles=" + ":".join(options), temp_file
