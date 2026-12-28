"""Frozen-frame detection, interval subtraction, and filter_complex script generation."""

import os
import re
import subprocess
import sys
import tempfile
import threading
from typing import Callable, List, Optional, Tuple

from core.models import FreezeSegment
from utils.ffmpeg import FFMPEG_PATH

FREEZE_START_RE = re.compile(r"lavfi\.freezedetect\.freeze_start:\s*([+-]?\d+(?:\.\d+)?)")
FREEZE_END_RE = re.compile(r"lavfi\.freezedetect\.freeze_end:\s*([+-]?\d+(?:\.\d+)?)")
FREEZE_DUR_RE = re.compile(r"lavfi\.freezedetect\.freeze_duration:\s*([+-]?\d+(?:\.\d+)?)")
TIME_RE = re.compile(r"time=(\d{2}):(\d{2}):(\d{2})\.(\d{2})")

_MIN_SLICE_SEC = 0.04


def parse_freezedetect_output(
    stderr_text: str, total_duration: float = 0.0
) -> List[FreezeSegment]:
    """Parse FFmpeg freezedetect log lines into FreezeSegment instances."""
    segments: List[FreezeSegment] = []
    open_start: Optional[float] = None
    last_dur: Optional[float] = None

    for line in (stderr_text or "").splitlines():
        m_start = FREEZE_START_RE.search(line)
        if m_start:
            # Close an unclosed prior start if FFmpeg emits two starts consecutively.
            new_start = max(0.0, float(m_start.group(1)))
            if open_start is not None and new_start > open_start:
                dur = last_dur if (last_dur and last_dur > 0) else (new_start - open_start)
                segments.append(
                    FreezeSegment(
                        start=open_start,
                        end=new_start,
                        duration=dur,
                        remove=True,
                    )
                )
            open_start = new_start
            last_dur = None
            continue

        m_dur = FREEZE_DUR_RE.search(line)
        if m_dur:
            last_dur = max(0.0, float(m_dur.group(1)))
            continue

        m_end = FREEZE_END_RE.search(line)
        if m_end and open_start is not None:
            end_val = max(open_start, float(m_end.group(1)))
            dur = last_dur if (last_dur and last_dur > 0) else (end_val - open_start)
            if dur >= _MIN_SLICE_SEC:
                segments.append(
                    FreezeSegment(
                        start=open_start,
                        end=end_val,
                        duration=dur,
                        remove=True,
                    )
                )
            open_start = None
            last_dur = None

    # Handle a frozen tail that reaches EOF without a freeze_end event.
    if open_start is not None:
        end_val = (
            max(open_start, float(total_duration))
            if total_duration > open_start
            else (open_start + (last_dur or 0.0))
        )
        dur = end_val - open_start
        if dur >= _MIN_SLICE_SEC:
            segments.append(
                FreezeSegment(
                    start=open_start,
                    end=end_val,
                    duration=dur,
                    remove=True,
                )
            )
    return segments


def detect_frozen_segments(
    video_path: str,
    noise: float = 0.001,
    min_duration: float = 2.0,
    total_duration: float = 0.0,
    on_progress: Optional[Callable[[float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[List[FreezeSegment], Optional[str]]:
    """Scan a video file with FFmpeg freezedetect and return detected segments."""
    if not video_path or not os.path.isfile(video_path):
        return [], f"找不到影片檔案：{video_path}"

    safe_noise = max(0.0001, min(0.5, float(noise)))
    safe_min_dur = max(0.2, min(120.0, float(min_duration)))
    null_sink = "NUL" if sys.platform == "win32" else "/dev/null"
    filter_expr = f"freezedetect=n={safe_noise:g}:d={safe_min_dur:g}"

    cmd = [
        FFMPEG_PATH,
        "-nostdin",
        "-hide_banner",
        "-i",
        video_path,
        "-vf",
        filter_expr,
        "-map",
        "0:V:0",
        "-an",
        "-f",
        "null",
        null_sink,
    ]

    stderr_lines: List[str] = []
    process: Optional[subprocess.Popen] = None
    try:
        process = subprocess.Popen(
            cmd,
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        assert process.stderr is not None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                return [], "已取消凍結畫面掃描。"

            line = process.stderr.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            if "freezedetect" in stripped:
                stderr_lines.append(stripped)
            elif total_duration > 0 and on_progress is not None:
                m_time = TIME_RE.search(stripped)
                if m_time:
                    h, m, s, cs = map(int, m_time.groups())
                    cur = h * 3600 + m * 60 + s + cs / 100.0
                    pct = max(0.0, min(99.9, (cur / total_duration) * 100.0))
                    on_progress(pct)

        process.wait()
        if cancel_event is not None and cancel_event.is_set():
            return [], "已取消凍結畫面掃描。"
        if process.returncode != 0:
            return [], f"凍結畫面掃描失敗（返回碼：{process.returncode}）。"

        segments = parse_freezedetect_output(
            "\n".join(stderr_lines), total_duration=total_duration
        )
        if on_progress is not None:
            on_progress(100.0)
        return segments, None
    except FileNotFoundError:
        return [], "找不到 ffmpeg。請確保 FFmpeg 已安裝並加入系統 PATH。"
    except Exception as exc:
        if process and process.poll() is None:
            process.kill()
        return [], f"凍結畫面掃描時發生錯誤：{exc}"


def compute_keep_intervals(
    total_duration: float,
    freeze_segments: List[FreezeSegment],
    trim_start: float = 0.0,
    trim_end: Optional[float] = None,
    keep_margin: float = 0.0,
) -> List[Tuple[float, float]]:
    """Subtract removed freeze intervals from the active [trim_start, trim_end] window."""
    safe_total = max(0.0, float(total_duration))
    if safe_total <= 0.0:
        return []

    win_start = max(0.0, min(float(trim_start or 0.0), safe_total))
    win_end = (
        safe_total
        if trim_end is None
        else max(win_start, min(float(trim_end), safe_total))
    )
    if win_end - win_start < _MIN_SLICE_SEC:
        win_start, win_end = 0.0, safe_total

    safe_margin = max(0.0, float(keep_margin or 0.0))
    cuts: List[Tuple[float, float]] = []
    for seg in freeze_segments:
        if not seg.remove:
            continue
        c_start = max(win_start, float(seg.start) + safe_margin)
        c_end = min(win_end, float(seg.end))
        if c_end - c_start >= _MIN_SLICE_SEC:
            cuts.append((c_start, c_end))

    if not cuts:
        return [(win_start, win_end)]

    # Merge overlapping or adjacent cut intervals.
    cuts.sort(key=lambda item: item[0])
    merged: List[Tuple[float, float]] = [cuts[0]]
    for c_start, c_end in cuts[1:]:
        prev_start, prev_end = merged[-1]
        if c_start <= prev_end + 0.02:
            merged[-1] = (prev_start, max(prev_end, c_end))
        else:
            merged.append((c_start, c_end))

    # Build complement keep intervals.
    keeps: List[Tuple[float, float]] = []
    cursor = win_start
    for c_start, c_end in merged:
        if c_start - cursor >= _MIN_SLICE_SEC:
            keeps.append((cursor, c_start))
        cursor = max(cursor, c_end)
    if win_end - cursor >= _MIN_SLICE_SEC:
        keeps.append((cursor, win_end))

    return keeps


def count_active_freeze_segments(
    override,
    total_duration: float = 0.0,
    keep_margin: float = 0.0,
) -> int:
    """Count removed freeze segments that actually intersect the active trim range."""
    segs = getattr(override, "freeze_segments", None)
    if not segs:
        return 0

    trim_enabled = bool(getattr(override, "trim_enabled", False))
    safe_total = max(0.0, float(total_duration or 0.0))
    if trim_enabled:
        win_start = max(0.0, float(getattr(override, "trim_start", 0.0) or 0.0))
        raw_end = getattr(override, "trim_end", None)
        if raw_end is not None:
            win_end = float(raw_end)
            if safe_total > 0.0:
                win_end = min(win_end, safe_total)
        else:
            win_end = safe_total if safe_total > 0.0 else float("inf")
        if win_end <= win_start:
            win_start, win_end = 0.0, (safe_total if safe_total > 0.0 else float("inf"))
    else:
        win_start = 0.0
        win_end = safe_total if safe_total > 0.0 else float("inf")

    safe_margin = max(0.0, float(keep_margin or 0.0))
    count = 0
    for seg in segs:
        if not seg.remove:
            continue
        c_start = max(win_start, float(seg.start) + safe_margin)
        c_end = min(win_end, float(seg.end))
        if c_end - c_start >= _MIN_SLICE_SEC:
            count += 1
    return count


def compute_kept_duration(keep_intervals: List[Tuple[float, float]]) -> float:
    """Return total duration in seconds across all keep intervals."""
    return sum(max(0.0, end - start) for start, end in keep_intervals)


def build_keep_filter_complex(
    keep_intervals: List[Tuple[float, float]],
    has_audio: bool,
    pre_video_filters: Optional[List[str]] = None,
    post_video_filters: Optional[List[str]] = None,
    fix_timeline: bool = False,
    discard_audio: bool = False,
) -> Tuple[str, str, Optional[str]]:
    """Build an FFmpeg filter_complex graph for trim/atrim + concat.

    Subtitle burn-in filters belong in ``pre_video_filters`` so cues stay aligned
    with the source timeline; scaling filters belong in ``post_video_filters``.
    When ``discard_audio`` is True (CPU 2-pass pass 1), audio still flows through
    ``concat`` to keep frame counts identical to pass 2, then ends in ``anullsink``.

    Returns:
        (filter_graph_text, video_output_label, audio_output_label_or_None)
    """
    n = len(keep_intervals)
    if n <= 0:
        raise ValueError("keep_intervals must not be empty")

    pre_vf = [f for f in (pre_video_filters or []) if f]
    post_vf = [f for f in (post_video_filters or []) if f]
    parts: List[str] = []
    video_out_label = "[vout]"
    audio_out_label: Optional[str] = "[aout]" if (has_audio and not discard_audio) else None
    a_term_label = "[aout]"

    v_conc_label = "[vconc]" if post_vf else video_out_label
    a_conc_label = "[aconc]" if (has_audio and fix_timeline) else a_term_label

    if n == 1:
        s, e = keep_intervals[0]
        chain = list(pre_vf)
        chain.append(f"trim=start={s:.4f}:end={e:.4f}")
        chain.append("setpts=PTS-STARTPTS")
        chain.extend(post_vf)
        parts.append(f"[0:V:0]{','.join(chain)}{video_out_label}")

        if has_audio:
            achain = [f"atrim=start={s:.4f}:end={e:.4f}", "asetpts=PTS-STARTPTS"]
            if fix_timeline:
                achain.append("aresample=async=1:first_pts=0")
            if discard_audio:
                achain.append("anullsink")
                parts.append(f"[0:a:0]{','.join(achain)}")
            else:
                parts.append(f"[0:a:0]{','.join(achain)}{a_term_label}")
        return ";\n".join(parts), video_out_label, audio_out_label

    # Video split -> trim -> reset PTS
    split_labels = [f"[vi{i}]" for i in range(n)]
    v_prefix = f"{','.join(pre_vf)}," if pre_vf else ""
    parts.append(f"[0:V:0]{v_prefix}split={n}{''.join(split_labels)}")
    for i, (s, e) in enumerate(keep_intervals):
        parts.append(
            f"[vi{i}]trim=start={s:.4f}:end={e:.4f},setpts=PTS-STARTPTS[vt{i}]"
        )

    # Audio asplit -> atrim -> reset PTS
    if has_audio:
        asplit_labels = [f"[ai{i}]" for i in range(n)]
        parts.append(f"[0:a:0]asplit={n}{''.join(asplit_labels)}")
        for i, (s, e) in enumerate(keep_intervals):
            parts.append(
                f"[ai{i}]atrim=start={s:.4f}:end={e:.4f},asetpts=PTS-STARTPTS[at{i}]"
            )
        concat_inputs = "".join(f"[vt{i}][at{i}]" for i in range(n))
        parts.append(
            f"{concat_inputs}concat=n={n}:v=1:a=1{v_conc_label}{a_conc_label}"
        )
        if fix_timeline:
            if discard_audio:
                parts.append(f"{a_conc_label}aresample=async=1:first_pts=0,anullsink")
            else:
                parts.append(f"{a_conc_label}aresample=async=1:first_pts=0{a_term_label}")
        elif discard_audio:
            parts.append(f"{a_conc_label}anullsink")
    else:
        concat_inputs = "".join(f"[vt{i}]" for i in range(n))
        parts.append(f"{concat_inputs}concat=n={n}:v=1:a=0{v_conc_label}")

    if post_vf:
        parts.append(f"{v_conc_label}{','.join(post_vf)}{video_out_label}")

    return ";\n".join(parts), video_out_label, audio_out_label


def write_filter_script_temp(filter_graph: str) -> str:
    """Persist a filter_complex script to a UTF-8 temp file and return its path."""
    fd, path = tempfile.mkstemp(prefix="vc_filter_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(filter_graph)
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path
