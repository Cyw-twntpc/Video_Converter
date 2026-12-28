"""Deterministic FFprobe-based video diagnostics and default profile recommendation."""

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from core.freeze import count_active_freeze_segments
from core.models import (
    MP4_AUDIO_CODECS,
    TEXT_SUBTITLE_CODECS,
    FileOverride,
    FreezeSegment,
)
from utils.ffmpeg import FFPROBE_PATH, get_detailed_video_info

_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_STANDARD_FPS: List[Tuple[float, str]] = [
    (23.976, "23.976"),
    (24.0, "24"),
    (25.0, "25"),
    (29.97, "29.97"),
    (30.0, "30"),
    (50.0, "50"),
    (59.94, "59.94"),
    (60.0, "60"),
]
_MP4_COMPAT_VIDEO_CODECS = {"h264", "hevc", "av1", "mpeg4"}


@dataclass
class DiagnosticFinding:
    """One diagnostic observation produced by quick or deep inspection."""

    code: str
    severity: str  # "ok" | "info" | "fix" | "warn"
    label: str
    detail: str = ""


@dataclass
class DiagnosticReport:
    """Structured diagnostic result for one video file."""

    findings: List[DiagnosticFinding] = field(default_factory=list)
    recommended_fix_timeline: bool = False
    recommended_force_cfr: bool = False
    recommended_cfr_fps: str = ""
    recommended_optimize_seek: bool = False
    max_gop_seconds: float = 0.0
    avg_gop_seconds: float = 0.0
    keyframe_count: int = 0
    packet_pts_issues: int = 0
    scanned_freeze: bool = False
    freeze_count: int = 0
    freeze_total_seconds: float = 0.0
    detail: Optional[Dict] = None


def nearest_standard_fps(fps: float) -> str:
    """Map an arbitrary positive frame rate to the closest standard broadcast value."""
    if fps <= 0:
        return "30"
    best = min(_STANDARD_FPS, key=lambda pair: abs(pair[0] - fps))
    return best[1]


def _run_ffprobe_json(args: List[str], timeout: int = 18) -> Optional[Dict]:
    cmd = [FFPROBE_PATH, "-v", "quiet", "-print_format", "json"] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        if result.returncode != 0 or not result.stdout:
            return None
        return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None


def probe_keyframe_stats(
    video_path: str, sample_seconds: int = 90
) -> Tuple[float, float, int]:
    """Sample keyframes in the first ``sample_seconds`` to measure GOP intervals.

    Returns:
        (max_gop_seconds, avg_gop_seconds, keyframe_count)
    """
    data = _run_ffprobe_json(
        [
            "-select_streams",
            "v:0",
            "-skip_frame",
            "nokey",
            "-read_intervals",
            f"%+{int(sample_seconds)}",
            "-show_entries",
            "frame=pts_time,best_effort_timestamp_time",
            video_path,
        ],
        timeout=18,
    )
    if not data:
        return 0.0, 0.0, 0

    times: List[float] = []
    for frame in data.get("frames") or []:
        raw = frame.get("best_effort_timestamp_time")
        if raw in (None, "", "N/A"):
            raw = frame.get("pts_time")
        if raw in (None, "", "N/A"):
            continue
        try:
            times.append(float(raw))
        except (TypeError, ValueError):
            continue

    if len(times) < 2:
        return 0.0, 0.0, len(times)

    times.sort()
    gaps = [times[i] - times[i - 1] for i in range(1, len(times)) if times[i] > times[i - 1]]
    if not gaps:
        return 0.0, 0.0, len(times)
    return max(gaps), sum(gaps) / len(gaps), len(times)


def probe_packet_timestamp_issues(
    video_path: str, sample_seconds: int = 60
) -> Tuple[int, int]:
    """Inspect sampled video packets for DTS monotonicity and negative timestamps.

    Returns:
        (non_monotonic_or_jump_count, negative_timestamp_count)
    """
    data = _run_ffprobe_json(
        [
            "-select_streams",
            "v:0",
            "-read_intervals",
            f"%+{int(sample_seconds)}",
            "-show_entries",
            "packet=dts_time,pts_time",
            video_path,
        ],
        timeout=15,
    )
    if not data:
        return 0, 0

    issues = 0
    negatives = 0
    prev_dts: Optional[float] = None
    for pkt in data.get("packets") or []:
        raw_dts = pkt.get("dts_time")
        raw_pts = pkt.get("pts_time")
        dts: Optional[float] = None
        if raw_dts not in (None, "", "N/A"):
            try:
                dts = float(raw_dts)
            except (TypeError, ValueError):
                dts = None
        pts: Optional[float] = None
        if raw_pts not in (None, "", "N/A"):
            try:
                pts = float(raw_pts)
            except (TypeError, ValueError):
                pts = None

        if (dts is not None and dts < -0.05) or (pts is not None and pts < -0.05):
            negatives += 1
        if dts is not None:
            if prev_dts is not None:
                if dts <= prev_dts:
                    issues += 1
                elif dts - prev_dts > 2.0:
                    issues += 1
            prev_dts = dts
    return issues, negatives


def diagnose_file_quick(
    video_path: str,
    target_extension: str = ".mp4",
    gop_warn_seconds: float = 4.0,
) -> Tuple[Optional[DiagnosticReport], Optional[str]]:
    """Run fast structural diagnostics (<~1s for most local files)."""
    if not video_path or not os.path.isfile(video_path):
        return None, "找不到指定的檔案。"

    detail, err = get_detailed_video_info(video_path)
    if err or not detail:
        return None, err or "無法讀取影片資訊。"

    report = DiagnosticReport(detail=detail)
    ext = (target_extension or ".mp4").lower()
    v_streams = [s for s in (detail.get("video_streams") or []) if not s.get("attached_pic")]
    main_v = v_streams[0] if v_streams else None
    a_streams = detail.get("audio_streams") or []
    s_streams = detail.get("subtitle_streams") or []

    start_time = float(detail.get("start_time") or 0.0)
    duration = float(detail.get("duration") or 0.0)

    # 1. Container start_time / missing duration
    if abs(start_time) > 0.1:
        report.recommended_fix_timeline = True
        report.findings.append(
            DiagnosticFinding(
                code="timestamp_offset",
                severity="fix",
                label=f"時間戳偏移 {start_time:+.2f}s",
                detail=f"容器 start_time = {start_time:.3f}s，建議整理時間軸歸零。",
            )
        )
    if duration <= 0.0:
        report.recommended_fix_timeline = True
        report.findings.append(
            DiagnosticFinding(
                code="missing_duration",
                severity="fix",
                label="缺少總時長",
                detail="容器未提供總時長，建議整理時間軸重新封裝。",
            )
        )

    # 2. Packet DTS/PTS anomalies
    pts_issues, neg_count = probe_packet_timestamp_issues(video_path)
    report.packet_pts_issues = pts_issues + neg_count
    if pts_issues > 0 or neg_count > 0:
        report.recommended_fix_timeline = True
        report.findings.append(
            DiagnosticFinding(
                code="pts_non_monotonic",
                severity="fix",
                label=f"PTS/DTS 異常 {report.packet_pts_issues} 處",
                detail=(
                    f"取樣前 60 秒發現 {pts_issues} 處非遞增/跳躍、"
                    f"{neg_count} 處負時間戳，建議整理時間軸。"
                ),
            )
        )

    # 3. VFR detection
    if main_v and main_v.get("is_vfr"):
        avg_fps = float(main_v.get("avg_fps") or 0.0)
        r_fps = float(main_v.get("r_fps") or 0.0)
        suggested_fps = nearest_standard_fps(avg_fps if avg_fps > 0 else r_fps)
        report.recommended_fix_timeline = True
        report.recommended_force_cfr = True
        report.recommended_cfr_fps = suggested_fps
        report.findings.append(
            DiagnosticFinding(
                code="vfr",
                severity="fix",
                label=f"疑似 VFR ({avg_fps:.1f}/{r_fps:.1f} fps)",
                detail=f"平均影格率與標稱影格率差異過大，建議強制 CFR {suggested_fps} fps。",
            )
        )

    # 4. Keyframe spacing / GOP check
    max_gop, avg_gop, kf_count = probe_keyframe_stats(video_path)
    report.max_gop_seconds = max_gop
    report.avg_gop_seconds = avg_gop
    report.keyframe_count = kf_count
    safe_warn = max(1.0, float(gop_warn_seconds or 4.0))
    if max_gop > safe_warn:
        report.recommended_optimize_seek = True
        report.findings.append(
            DiagnosticFinding(
                code="long_gop",
                severity="fix",
                label=f"GOP 過長 ({max_gop:.1f}s)",
                detail=(
                    f"前 90 秒最大關鍵影格間距 {max_gop:.2f}s（平均 {avg_gop:.2f}s，"
                    f"門檻 {safe_warn:.1f}s），建議啟用短 GOP + Closed GOP。"
                ),
            )
        )
    elif kf_count >= 2 and max_gop > 0:
        report.findings.append(
            DiagnosticFinding(
                code="healthy_gop",
                severity="ok",
                label=f"GOP 健康 ({max_gop:.1f}s)",
                detail=f"關鍵影格間距平均 {avg_gop:.2f}s、最大 {max_gop:.2f}s。",
            )
        )

    # 5. Container compatibility reminders
    if ext in (".mp4", ".mov") and main_v:
        v_codec = (main_v.get("codec") or "").lower()
        if v_codec and v_codec not in _MP4_COMPAT_VIDEO_CODECS:
            report.findings.append(
                DiagnosticFinding(
                    code="video_incompatible",
                    severity="warn",
                    label=f"影像 {v_codec.upper()} 需轉碼",
                    detail=f"輸出格式 {ext} 對 {v_codec} 相容性不佳，建議重新編碼或改用 .mkv。",
                )
            )
        bad_audio = sorted(
            {
                (a.get("codec") or "").lower()
                for a in a_streams
                if (a.get("codec") or "").lower()
                and (a.get("codec") or "").lower() not in MP4_AUDIO_CODECS
            }
        )
        if bad_audio:
            report.findings.append(
                DiagnosticFinding(
                    code="audio_incompatible",
                    severity="info",
                    label=f"音訊 {'/'.join(bad_audio)} 將轉 AAC",
                    detail=f"{ext} 不支援直接封裝 {', '.join(bad_audio)}，轉檔時會自動將音訊轉為 AAC 192k。",
                )
            )
        img_subs = sorted(
            {
                (s.get("codec") or "").lower()
                for s in s_streams
                if (s.get("codec") or "").lower()
                and (s.get("codec") or "").lower() not in TEXT_SUBTITLE_CODECS
            }
        )
        if img_subs:
            report.findings.append(
                DiagnosticFinding(
                    code="subtitle_incompatible",
                    severity="info",
                    label=f"影像字幕 ({'/'.join(img_subs)})",
                    detail=f"{ext} 無法封裝影像字幕，將自動略過；如需保留請改輸出 .mkv。",
                )
            )

    # 6. High bitrate / 4K / 10-bit info tags
    if main_v:
        w = int(main_v.get("width") or 0)
        h = int(main_v.get("height") or 0)
        pix_fmt = (main_v.get("pix_fmt") or "").lower()
        bit_rate = int(detail.get("bit_rate") or main_v.get("bit_rate") or 0)
        if "10" in pix_fmt or "p010" in pix_fmt:
            report.findings.append(
                DiagnosticFinding(
                    code="bitdepth_10bit",
                    severity="info",
                    label="10-bit 來源",
                    detail="建議搭配 hevc_nvenc / av1_nvenc 以保留位深並支援 GPU 硬解。",
                )
            )
        if min(w, h) >= 2160 or bit_rate >= 30_000_000:
            mbps = bit_rate / 1_000_000 if bit_rate > 0 else 0
            label = f"高畫質來源 ({mbps:.0f} Mbps)" if mbps >= 25 else "4K 高解析度"
            report.findings.append(
                DiagnosticFinding(
                    code="high_quality_source",
                    severity="info",
                    label=label,
                    detail="若需重新編碼，預設會優先歸類至「高畫質壓縮」。",
                )
            )

    if not any(f.severity == "fix" for f in report.findings):
        report.findings.insert(
            0,
            DiagnosticFinding(
                code="structure_ok",
                severity="ok",
                label="結構健康",
                detail="未偵測到時間軸、VFR 或長 GOP 異常。",
            ),
        )

    return report, None


def apply_freeze_result_to_report(
    report: DiagnosticReport,
    segments: List[FreezeSegment],
) -> None:
    """Update a report's freeze-frame status and findings."""
    report.scanned_freeze = True
    report.freeze_count = len(segments)
    report.freeze_total_seconds = sum(max(0.0, s.duration) for s in segments)
    report.findings = [
        f for f in report.findings if f.code not in ("freeze_detected", "freeze_clean")
    ]
    if segments:
        report.findings.append(
            DiagnosticFinding(
                code="freeze_detected",
                severity="fix",
                label=f"凍結 {len(segments)} 段 ({report.freeze_total_seconds:.1f}s)",
                detail="已自動勾選清理凍結畫面，可點「凍結預覽」逐段確認。",
            )
        )
    else:
        report.findings.append(
            DiagnosticFinding(
                code="freeze_clean",
                severity="ok",
                label="無凍結畫面",
                detail="全片未偵測到超過門檻的凍結區段。",
            )
        )


def apply_report_to_override(
    report: DiagnosticReport,
    override: FileOverride,
    freeze_segments: Optional[List[FreezeSegment]] = None,
) -> None:
    """Populate recommended repair flags on a FileOverride from a DiagnosticReport."""
    override.fix_timeline = bool(report.recommended_fix_timeline)
    override.force_cfr = bool(report.recommended_force_cfr)
    override.cfr_fps = report.recommended_cfr_fps if report.recommended_force_cfr else ""
    override.optimize_seek = bool(report.recommended_optimize_seek)
    if freeze_segments is not None:
        override.freeze_segments = freeze_segments


def needs_reencode_reasons(
    override: FileOverride,
    detail: Optional[Dict] = None,
    target_extension: str = ".mp4",
    duration: float = 0.0,
    keep_margin: float = 0.0,
) -> List[str]:
    """Return Traditional Chinese reasons why a file cannot use stream copy."""
    reasons: List[str] = []
    if override.force_cfr:
        fps_tag = f" ({override.cfr_fps} fps)" if override.cfr_fps else ""
        reasons.append(f"強制 CFR{fps_tag}")
    if override.optimize_seek:
        reasons.append("短 GOP 拖曳優化")
    eff_dur = duration if duration > 0 else float((detail or {}).get("duration") or 0.0)
    active_freeze_cnt = count_active_freeze_segments(
        override, total_duration=eff_dur, keep_margin=keep_margin
    )
    if active_freeze_cnt > 0:
        reasons.append(f"清理凍結畫面 ({active_freeze_cnt} 段)")
    if override.subtitle_mode == "hard" and (
        override.subtitle_path or override.burn_embedded_index is not None
    ):
        reasons.append("硬字幕燒錄")

    ext = (target_extension or ".mp4").lower()
    if detail and ext in (".mp4", ".mov"):
        v_streams = [s for s in (detail.get("video_streams") or []) if not s.get("attached_pic")]
        if v_streams:
            v_codec = (v_streams[0].get("codec") or "").lower()
            if v_codec and v_codec not in _MP4_COMPAT_VIDEO_CODECS:
                reasons.append(f"影像編碼 {v_codec.upper()} 與 {ext} 不相容")
    return reasons


def recommend_default_profile_id(
    override: FileOverride,
    detail: Optional[Dict] = None,
    target_extension: str = ".mp4",
) -> Tuple[str, str]:
    """Choose the default Step 3 EncodingProfile id and explanation label."""
    reencode_reasons = needs_reencode_reasons(
        override, detail=detail, target_extension=target_extension
    )
    if not reencode_reasons:
        if override.fix_timeline:
            return "copy", "僅需整理時間軸 → 免重編碼"
        return "copy", "結構健康 → 免重編碼"

    if detail:
        v_streams = [s for s in (detail.get("video_streams") or []) if not s.get("attached_pic")]
        if v_streams:
            w = int(v_streams[0].get("width") or 0)
            h = int(v_streams[0].get("height") or 0)
            short_side = min(w, h)
            bit_rate = int(detail.get("bit_rate") or v_streams[0].get("bit_rate") or 0)
            if short_side >= 2160 or (short_side >= 1080 and bit_rate > 25_000_000) or bit_rate > 50_000_000:
                return "gpu_hq", f"高畫質來源（{'、'.join(reencode_reasons)}）→ 高畫質"

    return "gpu_balanced", f"需{'、'.join(reencode_reasons)} → 均衡推薦"
