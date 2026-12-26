"""Media preview token registry, JPEG frame extraction, and timecode helpers."""

import os
import re
import subprocess
import sys
import threading
import uuid
from typing import Dict, List, Optional

from core.models import TEXT_SUBTITLE_CODECS, FileOverride
from core.subtitle_utils import build_subtitles_filter
from utils.ffmpeg import FFMPEG_PATH


class PreviewRegistry:
    """Maps opaque UUID tokens to user-selected local video paths."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: Dict[str, str] = {}
        self._paths: Dict[str, str] = {}

    def register(self, path: str) -> str:
        """Register a local path and return its stable opaque token."""
        norm = os.path.normcase(os.path.abspath(path))
        with self._lock:
            existing = self._paths.get(norm)
            if existing:
                return existing
            token = uuid.uuid4().hex
            self._tokens[token] = os.path.abspath(path)
            self._paths[norm] = token
            return token

    def resolve(self, token: str) -> Optional[str]:
        """Look up the absolute local path for a previously registered token."""
        with self._lock:
            return self._tokens.get(token)

    def clear(self) -> None:
        """Remove all registered preview tokens."""
        with self._lock:
            self._tokens.clear()
            self._paths.clear()


def extract_frame_jpeg(
    video_path: str, timestamp: float, max_width: int = 640
) -> bytes:
    """Extract a single JPEG preview frame at ``timestamp`` seconds via FFmpeg."""
    if not os.path.isfile(video_path):
        raise FileNotFoundError(f"Video file not found: {video_path}")

    safe_ts = max(0.0, float(timestamp))
    cmd = [
        FFMPEG_PATH,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{safe_ts:.3f}",
        "-i",
        video_path,
        "-frames:v",
        "1",
        "-vf",
        f"scale=min(iw\\,{max_width}):-2",
        "-q:v",
        "4",
        "-f",
        "image2",
        "pipe:1",
    ]
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=8,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if result.returncode != 0 or not result.stdout:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(err or "Failed to extract preview frame")
    return result.stdout


def extract_subtitle_preview_jpeg(
    video_path: str,
    timestamp: float,
    override: FileOverride,
    subtitle_streams: Optional[List[Dict]] = None,
    max_width: int = 640,
) -> bytes:
    """Extract a JPEG frame with the configured subtitle & style burned in via FFmpeg."""
    if not os.path.isfile(video_path):
        raise FileNotFoundError(f"Video file not found: {video_path}")

    safe_ts = max(0.0, float(timestamp))
    ext_sub = (override.subtitle_path or "").strip()
    temp_sub: Optional[str] = None
    sub_filter: Optional[str] = None

    try:
        if ext_sub and os.path.isfile(ext_sub):
            sub_filter, temp_sub = build_subtitles_filter(ext_sub, override)
        elif override.burn_embedded_index is not None and subtitle_streams:
            for rel_idx, stream in enumerate(subtitle_streams):
                if int(stream.get("index", -1)) == int(override.burn_embedded_index):
                    if (stream.get("codec") or "").lower() in TEXT_SUBTITLE_CODECS:
                        sub_filter, temp_sub = build_subtitles_filter(
                            video_path, override, stream_rel_index=rel_idx
                        )
                    break

        vf_parts = []
        if sub_filter:
            vf_parts.append(sub_filter)
        vf_parts.append(f"scale=min(iw\\,{max_width}):-2")

        cmd = [FFMPEG_PATH, "-hide_banner", "-loglevel", "error"]
        if sub_filter:
            # Keep original timestamps so libass renders cues matching the true timecode.
            cmd.extend(["-copyts", "-ss", f"{safe_ts:.3f}"])
        else:
            cmd.extend(["-ss", f"{safe_ts:.3f}"])

        cmd.extend(
            [
                "-i",
                video_path,
                "-vf",
                ",".join(vf_parts),
                "-frames:v",
                "1",
                "-q:v",
                "4",
                "-f",
                "image2",
                "pipe:1",
            ]
        )
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if result.returncode != 0 or not result.stdout:
            err = result.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(err or "Failed to render subtitle preview frame")
        return result.stdout
    finally:
        if temp_sub and os.path.isfile(temp_sub):
            try:
                os.remove(temp_sub)
            except OSError:
                pass


def format_timecode(seconds: float) -> str:
    """Format seconds as ``HH:MM:SS`` or ``HH:MM:SS.xx`` when fractional."""
    safe = max(0.0, float(seconds))
    total_int = int(safe)
    frac = safe - total_int
    hours, rem = divmod(total_int, 3600)
    minutes, secs = divmod(rem, 60)
    if frac >= 0.01:
        hundredths = int(round(frac * 100))
        if hundredths >= 100:
            hundredths = 0
            secs += 1
            if secs >= 60:
                secs = 0
                minutes += 1
                if minutes >= 60:
                    minutes = 0
                    hours += 1
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{hundredths:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_timecode(text: str) -> float:
    """Parse ``HH:MM:SS[.xx]``, ``MM:SS[.xx]``, or ``SS[.xx]`` into seconds."""
    raw = (text or "").strip()
    if not raw:
        return 0.0

    # Pure numeric seconds
    if re.match(r"^\d+(?:\.\d+)?$", raw):
        return float(raw)

    parts = raw.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"無效的時間碼格式：{raw}（請使用 HH:MM:SS 或 MM:SS）")

    try:
        values = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"無效的時間碼格式：{raw}") from exc

    if any(v < 0 for v in values):
        raise ValueError(f"時間碼不可為負數：{raw}")

    if len(values) == 2:
        minutes, secs = values
        return minutes * 60.0 + secs
    hours, minutes, secs = values
    return hours * 3600.0 + minutes * 60.0 + secs
