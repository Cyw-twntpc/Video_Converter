"""Pure functions for validation, output path resolution, and FFmpeg command construction."""

import copy
import os
import re
import sys
from typing import Dict, List, Optional, Tuple

from core.freeze import build_keep_filter_complex, write_filter_script_temp
from core.models import (
    BITRATE_PATTERN,
    HW_DECODER_MAP,
    MP4_AUDIO_CODECS,
    TEXT_SUBTITLE_CODECS,
    ConversionSettings,
    EncodingProfile,
    FileOverride,
)
from core.subtitle_utils import build_subtitles_filter, escape_ffmpeg_filter_path
from utils.ffmpeg import FFMPEG_PATH

CFR_FPS_PATTERN = r"^\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?$"


def compute_effective_duration(
    total_duration: float, override: Optional[FileOverride]
) -> float:
    """Return expected output duration after applying optional single-segment trim."""
    safe_total = max(0.0, float(total_duration))
    if not override or not override.trim_enabled:
        return safe_total
    start = max(0.0, float(override.trim_start or 0.0))
    end = (
        safe_total
        if override.trim_end is None
        else min(safe_total, float(override.trim_end))
    )
    if end <= start:
        return safe_total
    return end - start


def _trim_output_args(
    video_info: Dict, override: Optional[FileOverride]
) -> Tuple[List[str], List[str]]:
    """Build frame-accurate output-side -ss / -to arguments when trimming is enabled."""
    if not override or not override.trim_enabled:
        return [], []

    total = max(0.0, float(video_info.get("duration") or 0.0))
    start = max(0.0, float(override.trim_start or 0.0))
    end = override.trim_end
    args: List[str] = []
    notes: List[str] = []

    if start > 0.0:
        args.extend(["-ss", f"{start:.3f}"])
    if end is not None and (total <= 0 or end < total - 0.05):
        if end > start:
            args.extend(["-to", f"{end:.3f}"])
    if args:
        end_label = f"{end:.2f}s" if end is not None else "結尾"
        notes.append(f"啟用精準裁剪：{start:.2f}s → {end_label}")
    return args, notes


def scaled_bitrate(value: str, factor: float) -> str:
    """Scale an ffmpeg bitrate string such as '4M' or '5000k' by a factor."""
    match = re.match(r"^(\d+(?:\.\d+)?)([kKmM]?)$", (value or "").strip())
    if not match:
        return value
    number = float(match.group(1)) * factor
    suffix = match.group(2)
    if suffix.lower() in ("k", "m"):
        return f"{number:g}{suffix}"
    return str(int(round(number)))


def _parse_bitrate_bps(value: str) -> Optional[float]:
    """Parse an FFmpeg bitrate string like '4M' or '5000k' into bits per second."""
    match = re.match(r"^(\d+(?:\.\d+)?)([kKmM]?)$", (value or "").strip())
    if not match:
        return None
    number = float(match.group(1))
    suffix = match.group(2).lower()
    if suffix == "k":
        return number * 1000.0
    if suffix == "m":
        return number * 1_000_000.0
    return number


def resolve_effective_override_flags(
    settings: ConversionSettings,
    override: Optional[FileOverride],
) -> Tuple[bool, bool, str, bool]:
    """Resolve per-file timeline/CFR/seek flags falling back to global settings."""
    fix_timeline = (
        bool(override.fix_timeline)
        if override and override.fix_timeline is not None
        else bool(settings.fix_timeline)
    )
    force_cfr = (
        bool(override.force_cfr)
        if override and override.force_cfr is not None
        else bool(settings.force_cfr)
    )
    cfr_fps = (
        (override.cfr_fps or "").strip()
        if override and (override.cfr_fps or "").strip()
        else (settings.cfr_fps or "").strip()
    )
    optimize_seek = (
        bool(override.optimize_seek)
        if override and override.optimize_seek is not None
        else bool(settings.optimize_seek)
    )
    return fix_timeline, force_cfr, cfr_fps, optimize_seek


def apply_profile_to_settings(
    base_settings: ConversionSettings,
    profile: Optional[EncodingProfile],
) -> Tuple[ConversionSettings, bool]:
    """Overlay an EncodingProfile onto base settings for one job.

    Returns:
        (effective_settings, is_stream_copy)
    """
    eff = copy.deepcopy(base_settings)
    if profile is None:
        return eff, False
    if profile.extension_override:
        eff.extension = profile.extension_override
    if profile.is_copy:
        return eff, True

    eff.use_gpu = bool(profile.use_gpu)
    eff.gpu_encoder = profile.gpu_encoder
    eff.quality_level = profile.quality_level
    eff.pass_mode = profile.pass_mode
    eff.rate_mode = profile.rate_mode
    eff.crf = int(profile.crf)
    eff.bitrate_2pass = profile.bitrate_2pass
    eff.vbr_target = profile.vbr_target
    eff.vbr_min = profile.vbr_min
    eff.vbr_max = profile.vbr_max
    eff.vbr_buf = profile.vbr_buf
    eff.crf_maxrate = profile.crf_maxrate
    eff.crf_bufsize = profile.crf_bufsize
    eff.keep_res = bool(profile.keep_res)
    eff.target_side = int(profile.target_side)
    eff.gop_seconds = float(profile.gop_seconds or base_settings.gop_seconds or 2.0)
    return eff, False


def _parse_fps_float(raw_fps: str, fallback: float = 30.0) -> float:
    text = (raw_fps or "").strip()
    if text:
        try:
            if "/" in text:
                num_s, den_s = text.split("/", 1)
                den = float(den_s)
                if den > 0:
                    val = float(num_s) / den
                    if 1.0 <= val <= 240.0:
                        return val
            else:
                val = float(text)
                if 1.0 <= val <= 240.0:
                    return val
        except (TypeError, ValueError):
            pass
    return fallback if 1.0 <= fallback <= 240.0 else 30.0


def build_seek_optimize_args(
    encoder: str,
    video_info: Dict,
    cfr_fps: str,
    gop_seconds: float = 2.0,
) -> Tuple[List[str], List[str]]:
    """Build encoder-specific short GOP + Closed GOP / forced-IDR arguments."""
    src_fps = float(video_info.get("avg_fps") or 0.0)
    fps = _parse_fps_float(cfr_fps, fallback=src_fps if src_fps > 0 else 30.0)
    safe_sec = max(0.5, min(10.0, float(gop_seconds or 2.0)))
    gop = max(12, int(round(fps * safe_sec)))
    keyint_min = max(1, gop // 2)

    if encoder == "libx264":
        args = ["-g", str(gop), "-keyint_min", str(keyint_min), "-flags", "+cgop"]
        note = f"已啟用拖曳優化 (libx264)：GOP {gop} 格（約 {safe_sec:g}s）+ Closed GOP。"
        return args, [note]
    if encoder in ("hevc_nvenc", "h264_nvenc"):
        args = ["-g", str(gop), "-strict_gop", "1", "-forced-idr", "1"]
        note = f"已啟用拖曳優化 ({encoder})：GOP {gop} 格（約 {safe_sec:g}s）+ strict_gop / forced-idr。"
        return args, [note]
    args = ["-g", str(gop), "-forced-idr", "1"]
    note = f"已啟用拖曳優化 ({encoder})：GOP {gop} 格（約 {safe_sec:g}s）+ forced-idr。"
    return args, [note]


def validate_cfr_fps(cfr_fps: str) -> Optional[str]:
    """Return a Traditional Chinese error message if optional CFR FPS is invalid."""
    raw = (cfr_fps or "").strip()
    if not raw:
        return None
    if not re.match(CFR_FPS_PATTERN, raw):
        return "目標影格率 (FPS) 格式不正確，請輸入例如 24、29.97、30 或 24000/1001。"
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        val = float(num_s) / float(den_s) if float(den_s) > 0 else 0.0
    else:
        val = float(raw)
    if val <= 0.0 or val > 240.0:
        return "目標影格率 (FPS) 必須介於 1 到 240 之間。"
    return None


def validate_bitrate_settings(settings: ConversionSettings) -> Optional[str]:
    """Return a Traditional Chinese error message if bitrate or CFR settings are invalid."""
    if settings.is_ts_stream_copy():
        return None

    if settings.force_cfr:
        fps_err = validate_cfr_fps(settings.cfr_fps)
        if fps_err:
            return fps_err

    if settings.pass_mode == "twopass":
        fields = [("兩階段目標位元率", settings.bitrate_2pass)]
    elif settings.rate_mode == "vbr":
        fields = [
            ("VBR 目標位元率", settings.vbr_target),
            ("VBR 最小位元率", settings.vbr_min),
            ("VBR 最大位元率", settings.vbr_max),
            ("VBR 緩衝區大小", settings.vbr_buf),
        ]
    else:
        maxrate = (settings.crf_maxrate or "").strip()
        bufsize = (settings.crf_bufsize or "").strip()
        maxrate_set = maxrate not in ("", "0", "0M")
        bufsize_set = bufsize not in ("", "0", "0M")
        if maxrate_set != bufsize_set:
            return "「最大位元率」與「緩衝區大小」必須同時填寫，或同時留空。"
        if maxrate_set and (
            not re.match(BITRATE_PATTERN, maxrate)
            or (_parse_bitrate_bps(maxrate) or 0.0) <= 0.0
        ):
            return "CRF 最大位元率格式不正確（需大於 0），請輸入例如 4M、5000k 或 800000。"
        if bufsize_set and (
            not re.match(BITRATE_PATTERN, bufsize)
            or (_parse_bitrate_bps(bufsize) or 0.0) <= 0.0
        ):
            return "CRF 緩衝區大小格式不正確（需大於 0），請輸入例如 8M、10000k 或 1600000。"
        return None

    parsed_values: Dict[str, float] = {}
    for label, value in fields:
        stripped = (value or "").strip()
        bps = _parse_bitrate_bps(stripped) if stripped else None
        if bps is None or bps <= 0.0:
            return f"{label}格式不正確（需大於 0），請輸入例如 4M、5000k 或 800000。"
        parsed_values[label] = bps

    if settings.rate_mode == "vbr" and settings.pass_mode != "twopass":
        vbr_min = parsed_values["VBR 最小位元率"]
        vbr_target = parsed_values["VBR 目標位元率"]
        vbr_max = parsed_values["VBR 最大位元率"]
        if not (vbr_min <= vbr_target <= vbr_max):
            return "VBR 位元率順序錯誤：必須符合「最小 ≤ 目標 ≤ 最大」。"
    return None


def container_compatibility_warning(settings: ConversionSettings) -> Optional[str]:
    """Return a warning message for container/codec combinations with poor support."""
    if settings.extension.lower() != ".avi":
        return None
    if settings.is_ts_stream_copy():
        return (
            "AVI 對直接複製的 TS 串流（HEVC/AV1/AAC）相容性不佳，"
            "建議改用 .mkv 或 .mp4。"
        )
    return (
        "AVI 對 AAC 音訊與 HEVC/AV1 影片的相容性不佳，"
        "部分播放器可能無法正常播放。建議改用 .mkv 或 .mp4。"
    )


def make_unique_output_path(candidate_path: str) -> str:
    """Append ' (n)' until the path does not collide with an existing file."""
    if not os.path.exists(candidate_path):
        return candidate_path
    base, ext = os.path.splitext(candidate_path)
    counter = 1
    while True:
        renamed = f"{base} ({counter}){ext}"
        if not os.path.exists(renamed):
            return renamed
        counter += 1


def resolve_output_path(
    input_path: str,
    settings: ConversionSettings,
    input_base_dir: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """Compute the destination file path and any informational logs."""
    notes: List[str] = []
    manual_output_folder = (settings.output_folder or "").strip()
    basename = os.path.basename(input_path)
    filename, _ = os.path.splitext(basename)
    extension = settings.extension

    if manual_output_folder:
        # Manual output folder never overwrites an existing file.
        output_dir = manual_output_folder
        os.makedirs(output_dir, exist_ok=True)
        candidate_path = os.path.join(output_dir, f"{filename}{extension}")
        output_path = make_unique_output_path(candidate_path)
        if output_path != candidate_path:
            notes.append(f"輸出檔已存在，自動改名為: {os.path.basename(output_path)}")
        return output_path, notes

    # Default: create a resolution subfolder next to the input file/folder
    # (or the provided writable base directory for mounted read-only ISOs).
    input_dir = input_base_dir if input_base_dir else os.path.dirname(input_path)
    res_str = "original" if settings.keep_res else f"{settings.target_side}p"
    output_dir = os.path.join(input_dir, res_str)
    os.makedirs(output_dir, exist_ok=True)
    candidate_path = os.path.join(output_dir, f"{filename}{extension}")
    if settings.no_overwrite:
        unique_path = make_unique_output_path(candidate_path)
        if unique_path != candidate_path:
            notes.append(f"輸出檔已存在，自動改名為: {os.path.basename(unique_path)}")
        return unique_path, notes
    return candidate_path, notes


def subtitle_output_args(
    container: str,
    keep_subtitles: bool,
    subtitle_codecs: List[str],
    subtitle_streams: Optional[List[Dict]] = None,
) -> Tuple[List[str], List[str]]:
    """Return (ffmpeg_args, log_messages) for subtitle handling."""
    notes: List[str] = []
    if not keep_subtitles or not (subtitle_codecs or subtitle_streams):
        return [], notes

    container = container.lower()
    if container == ".mkv":
        return ["-map", "0:s?", "-c:s", "copy"], notes

    if container in (".mp4", ".mov"):
        if subtitle_streams:
            text_streams = [
                stream
                for stream in subtitle_streams
                if (stream.get("codec") or "").lower() in TEXT_SUBTITLE_CODECS
            ]
            skipped = sorted(
                {
                    (stream.get("codec") or "未知").lower()
                    for stream in subtitle_streams
                    if (stream.get("codec") or "").lower() not in TEXT_SUBTITLE_CODECS
                }
            )
            if skipped:
                notes.append(
                    f"字幕編碼 {', '.join(skipped)} 無法放入 {container}，將略過該字幕軌。"
                )
            if not text_streams:
                return [], notes
            args: List[str] = []
            for stream in text_streams:
                args.extend(["-map", f"0:{stream['index']}"])
            args.extend(["-c:s", "mov_text"])
            return args, notes

        codecs = [codec.lower() for codec in subtitle_codecs if codec]
        unsupported = [codec for codec in codecs if codec not in TEXT_SUBTITLE_CODECS]
        if unsupported:
            notes.append(
                f"字幕編碼 {', '.join(unsupported)} 無法放入 {container}，本次略過字幕。"
            )
            return [], notes
        return ["-map", "0:s?", "-c:s", "mov_text"], notes

    # AVI and other containers cannot carry subtitles reliably.
    return [], notes


def build_ts_stream_copy_command(
    concat_file_path: str,
    output_path: str,
    video_info: Dict,
    settings: ConversionSettings,
) -> Tuple[List[str], List[str]]:
    """Build FFmpeg command for TS merge stream-copy mode."""
    notes: List[str] = []
    container = settings.extension.lower()
    has_audio = video_info.get("has_audio", True)
    audio_codec = (video_info.get("audio_codec") or "").lower()

    audio_codecs = {
        codec.lower() for codec in (video_info.get("audio_codecs") or []) if codec
    }
    if not audio_codecs and audio_codec:
        audio_codecs = {audio_codec}

    video_codecs = {
        codec.lower() for codec in (video_info.get("video_codecs") or []) if codec
    }
    if len(video_codecs) > 1:
        notes.append(
            f"警告: 取樣的 TS 片段含多種影片編碼 ({', '.join(sorted(video_codecs))})，"
            "直接合併可能失敗，建議改用重新編碼。"
        )

    fflags = "+genpts+igndts" if settings.fix_timeline else "+genpts"
    cmd = [
        FFMPEG_PATH,
        "-y",
        "-fflags",
        fflags,
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        concat_file_path,
        "-map",
        "0:V:0",
        "-map",
        "0:a?",
        "-c",
        "copy",
    ]
    if container in (".mp4", ".mov") and video_info.get("codec") == "hevc":
        cmd.extend(["-tag:v", "hvc1"])
    if (
        has_audio
        and container in (".mp4", ".mov")
        and bool(audio_codecs - MP4_AUDIO_CODECS)
    ):
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        notes.append(
            f"音訊編碼 {', '.join(sorted(audio_codecs)) or '未知'} 無法直接放入 "
            f"{container}，將只重新編碼音訊為 AAC。"
        )
    if settings.fix_timeline:
        cmd.extend(["-avoid_negative_ts", "make_zero"])
        notes.append("已啟用時間軸整理：+genpts+igndts 與負時間戳記歸零。")
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)
    notes.append("TS 直接合併模式：不重新編碼，忽略解析度與品質設定。")
    return cmd, notes


def _resolve_subtitle_args_for_output(
    container: str,
    video_info: Dict,
    settings: ConversionSettings,
    override: Optional[FileOverride],
    ext_sub_map_args: List[str],
) -> Tuple[List[str], List[str]]:
    """Build combined embedded + external soft-subtitle arguments."""
    sub_streams = video_info.get("subtitle_streams") or []
    if override and override.selected_embedded_indices is not None:
        selected_set = set(override.selected_embedded_indices)
        filtered_streams = [
            s for s in sub_streams if int(s.get("index", -1)) in selected_set
        ]
        filtered_codecs = [s.get("codec") or "" for s in filtered_streams]
        if container == ".mkv" and filtered_streams:
            emb_args: List[str] = []
            for stream in filtered_streams:
                emb_args.extend(["-map", f"0:{stream['index']}"])
            emb_args.extend(["-c:s", "copy"])
            sub_notes: List[str] = []
        else:
            emb_args, sub_notes = subtitle_output_args(
                container,
                bool(filtered_streams),
                filtered_codecs,
                filtered_streams,
            )
        return _merge_subtitle_args(emb_args, ext_sub_map_args), sub_notes

    emb_args, sub_notes = subtitle_output_args(
        container,
        settings.keep_subtitles,
        video_info.get("subtitle_codecs") or [],
        sub_streams,
    )
    return _merge_subtitle_args(emb_args, ext_sub_map_args), sub_notes


def build_stream_copy_command(
    input_path: str,
    output_path: str,
    video_info: Dict,
    settings: ConversionSettings,
    override: Optional[FileOverride] = None,
) -> Tuple[List[str], List[str]]:
    """Build FFmpeg command for per-file stream-copy (no video re-encoding) mode."""
    notes: List[str] = []
    container = settings.extension.lower()
    has_audio = video_info.get("has_audio", True)
    audio_codec = (video_info.get("audio_codec") or "").lower()
    video_codec = (video_info.get("codec") or "").lower()

    fix_timeline, force_cfr, _cfr_fps, optimize_seek = resolve_effective_override_flags(
        settings, override
    )
    cmd = [FFMPEG_PATH, "-y"]
    if fix_timeline:
        cmd.extend(["-fflags", "+genpts+igndts"])
        notes.append("已啟用時間軸整理：+genpts+igndts 與負時間戳記歸零。")

    # Use input-side -ss with output-side -t for fast, unambiguous keyframe trimming.
    trim_duration_args: List[str] = []
    if override and override.trim_enabled:
        total = max(0.0, float(video_info.get("duration") or 0.0))
        start = max(0.0, float(override.trim_start or 0.0))
        end = override.trim_end
        if start > 0.0:
            cmd.extend(["-ss", f"{start:.3f}"])
        if end is not None and end > start and (total <= 0 or end < total - 0.05):
            trim_duration_args.extend(["-t", f"{(end - start):.3f}"])
        if start > 0.0 or trim_duration_args:
            end_label = f"{end:.2f}s" if end is not None else "結尾"
            notes.append(
                f"不重新編碼裁剪：{start:.2f}s → {end_label}（將切齊最近關鍵影格）。"
            )

    ext_sub_path = (override.subtitle_path or "").strip() if override else ""
    has_ext_sub = bool(ext_sub_path and os.path.isfile(ext_sub_path))
    if ext_sub_path and not has_ext_sub:
        notes.append(f"警告：找不到外掛字幕檔，已略過: {ext_sub_path}")

    if override and override.subtitle_mode == "hard" and (
        has_ext_sub or override.burn_embedded_index is not None
    ):
        notes.append("提醒：不重新編碼模式無法燒錄硬字幕，將略過硬字幕設定。")

    if settings.remove_freeze or (
        override and override.freeze_segments and any(s.remove for s in override.freeze_segments)
    ):
        notes.append("提醒：不重新編碼模式無法剪除凍結畫面，已略過凍結清理。")

    if force_cfr:
        notes.append("提醒：不重新編碼模式無法強制固定影格率 (CFR)，已略過 CFR 設定。")

    if optimize_seek:
        notes.append("提醒：不重新編碼模式無法調整短 GOP / Closed GOP，已略過拖曳優化。")

    sub_input_args: List[str] = []
    ext_sub_map_args: List[str] = []
    if has_ext_sub and override and override.subtitle_mode == "soft":
        offset_val = float(override.subtitle_offset or 0.0)
        offset_args = (
            ["-itsoffset", f"{offset_val:.3f}"] if abs(offset_val) > 1e-3 else []
        )
        if container == ".mkv":
            sub_input_args = offset_args + ["-i", ext_sub_path]
            ext_sub_map_args = ["-map", "1:0", "-c:s", "copy"]
            notes.append(f"已封裝外掛軟字幕 ({os.path.basename(ext_sub_path)})。")
        elif container in (".mp4", ".mov"):
            sub_input_args = offset_args + ["-i", ext_sub_path]
            ext_sub_map_args = ["-map", "1:0", "-c:s", "mov_text"]
            notes.append(
                f"已封裝外掛軟字幕並轉為 mov_text ({os.path.basename(ext_sub_path)})。"
            )
        else:
            notes.append(f"容器 {container} 不支援外掛軟字幕封裝，已略過字幕檔。")

    cmd.extend(["-i", input_path])
    cmd.extend(sub_input_args)
    cmd.extend(trim_duration_args)
    cmd.extend(["-map", "0:V:0", "-map", "0:a?"])
    cmd.extend(["-c:v", "copy"])

    if container in (".mp4", ".mov") and video_codec == "hevc":
        cmd.extend(["-tag:v", "hvc1"])

    if has_audio:
        if container in (".mp4", ".mov") and audio_codec and audio_codec not in MP4_AUDIO_CODECS:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            notes.append(
                f"音訊編碼 {audio_codec} 無法直接放入 {container}，將只重新編碼音訊為 AAC。"
            )
        else:
            cmd.extend(["-c:a", "copy"])
    else:
        cmd.append("-an")

    sub_args, sub_notes = _resolve_subtitle_args_for_output(
        container, video_info, settings, override, ext_sub_map_args
    )
    notes.extend(sub_notes)
    cmd.extend(sub_args)

    if fix_timeline:
        cmd.extend(["-avoid_negative_ts", "make_zero"])
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)

    notes.append("不重新編碼模式：直接複製影片串流，忽略解析度、品質與碼率設定。")
    return cmd, notes


def _merge_subtitle_args(emb_args: List[str], ext_args: List[str]) -> List[str]:
    """Combine embedded and external soft-subtitle mapping args with a single -c:s."""
    if not ext_args:
        return emb_args
    if not emb_args:
        return ext_args
    maps: List[str] = []
    codec_val = ""
    for group in (emb_args, ext_args):
        idx = 0
        while idx < len(group):
            flag = group[idx]
            if flag == "-map" and idx + 1 < len(group):
                maps.extend(["-map", group[idx + 1]])
                idx += 2
            elif flag == "-c:s" and idx + 1 < len(group):
                codec_val = group[idx + 1]
                idx += 2
            else:
                idx += 1
    if codec_val:
        maps.extend(["-c:s", codec_val])
    return maps


def _build_scale_filter(
    video_info: Dict,
    settings: ConversionSettings,
    use_gpu: bool,
    hw_decoder: Optional[str],
) -> Tuple[List[str], List[str]]:
    """Return (vf_filters, log_messages) for optional resolution downscaling."""
    notes: List[str] = []
    if settings.keep_res:
        return [], notes

    target_side = settings.target_side
    w, h = int(video_info.get("width") or 0), int(video_info.get("height") or 0)
    if w <= 0 or h <= 0:
        notes.append("警告：影片寬高資訊無效，已略過縮放。")
        return [], notes
    if min(w, h) <= target_side:
        notes.append("影片解析度不大於目標值，不進行縮放。")
        return [], notes

    if w < h:
        new_w, new_h = target_side, int(target_side * h / w)
    else:
        new_h, new_w = target_side, int(target_side * w / h)

    new_w = new_w if new_w % 2 == 0 else new_w + 1
    new_h = new_h if new_h % 2 == 0 else new_h + 1

    if hw_decoder:
        vf = [f"scale_cuda={new_w}:{new_h}"]
    elif use_gpu:
        vf = [f"hwupload_cuda,scale_cuda={new_w}:{new_h}"]
    else:
        vf = [f"scale={new_w}:{new_h}"]

    notes.append(f"將縮放至: {new_w}x{new_h}")
    return vf, notes


def build_encode_commands(
    input_path: str,
    output_path: str,
    video_info: Dict,
    settings: ConversionSettings,
    is_ts_merge: bool,
    concat_file_path: Optional[str],
    gpu_available: bool,
    override: Optional[FileOverride] = None,
    temp_files_out: Optional[List[str]] = None,
    keep_intervals: Optional[List[Tuple[float, float]]] = None,
) -> Tuple[List[List[str]], List[str]]:
    """Build 1 command (single-pass/GPU) or 2 commands (CPU 2-pass)."""
    notes: List[str] = []
    use_gpu = bool(settings.use_gpu and gpu_available)
    hw_decoder: Optional[str] = None
    cmd = [FFMPEG_PATH, "-y"]
    has_audio = bool(video_info.get("has_audio", True))
    use_freeze_cut = bool(keep_intervals)
    fix_timeline, force_cfr, cfr_fps, optimize_seek = resolve_effective_override_flags(
        settings, override
    )

    if fix_timeline:
        cmd.extend(["-fflags", "+genpts+igndts"])
        notes.append("已啟用時間軸整理：+genpts+igndts、PTS 歸零與音訊同步對齊。")

    cfr_args: List[str] = []
    if force_cfr:
        cfr_args.extend(["-fps_mode", "cfr"])
        if cfr_fps:
            cfr_args.extend(["-r", cfr_fps])
            notes.append(f"已啟用固定影格率 (CFR)：{cfr_fps} fps。")
        else:
            notes.append("已啟用固定影格率 (CFR)：自動對齊來源影格率。")

    sub_streams = video_info.get("subtitle_streams") or []
    ext_sub_path = (override.subtitle_path or "").strip() if override else ""
    has_ext_sub = bool(ext_sub_path and os.path.isfile(ext_sub_path))
    if ext_sub_path and not has_ext_sub:
        notes.append(f"警告：找不到外掛字幕檔，已略過: {ext_sub_path}")

    burn_ext_sub = bool(has_ext_sub and override and override.subtitle_mode == "hard")
    mux_ext_sub = bool(has_ext_sub and override and override.subtitle_mode == "soft")

    # Determine optional embedded text subtitle burn-in when no external file is chosen.
    burn_emb_rel_idx: Optional[int] = None
    if (
        override
        and override.subtitle_mode == "hard"
        and not burn_ext_sub
        and override.burn_embedded_index is not None
        and not is_ts_merge
    ):
        for rel_idx, stream in enumerate(sub_streams):
            if int(stream.get("index", -1)) == int(override.burn_embedded_index):
                codec_name = (stream.get("codec") or "").lower()
                if codec_name in TEXT_SUBTITLE_CODECS:
                    burn_emb_rel_idx = rel_idx
                else:
                    notes.append(
                        f"內建字幕軌 #{override.burn_embedded_index} ({codec_name}) 為影像字幕，無法套用文字樣式燒錄。"
                    )
                break

    burn_any_sub = burn_ext_sub or (burn_emb_rel_idx is not None)

    # Determine if 10-bit input must be decoded on CPU for h264_nvenc (which is 8-bit only).
    input_pix_fmt = (video_info.get("pix_fmt") or "").lower()
    force_8bit_cpu_decode = bool(
        use_gpu
        and not burn_any_sub
        and not use_freeze_cut
        and not fix_timeline
        and settings.gpu_encoder == "h264_nvenc"
        and ("10" in input_pix_fmt or "p010" in input_pix_fmt)
    )
    use_cpu_filters = bool(
        burn_any_sub or use_freeze_cut or fix_timeline or force_8bit_cpu_decode
    )

    # CPU filters (libass, trim/concat freeze cut, setpts) cannot run on CUDA surfaces;
    # decode on CPU and hand system-memory frames to NVENC/libx264.
    if use_gpu and not use_cpu_filters:
        input_codec = video_info.get("codec", "")
        if input_codec in HW_DECODER_MAP:
            hw_decoder = HW_DECODER_MAP[input_codec]
            cmd.extend(["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"])
            cmd.extend(["-c:v", hw_decoder])
            notes.append(
                f"偵測到支援的編碼 '{input_codec}'，使用硬體解碼器: {hw_decoder}"
            )
        else:
            notes.append(
                f"警告: 輸入編碼 '{input_codec}' 不在支援的硬解列表中，將使用 CPU 軟解。"
            )
    elif use_gpu and force_8bit_cpu_decode:
        notes.append(
            f"偵測到 10-bit 來源 ({input_pix_fmt}) 搭配 h264_nvenc，改用 CPU 解碼並轉為 8-bit (yuv420p)。"
        )
    elif use_gpu and (burn_any_sub or use_freeze_cut or fix_timeline):
        notes.append("CPU 濾鏡模式（硬字幕 / 凍結清理 / 時間軸整理）：改用 CPU 解碼後再由 GPU 編碼。")

    if is_ts_merge and concat_file_path:
        input_args = ["-f", "concat", "-safe", "0", "-i", concat_file_path]
    else:
        input_args = ["-i", input_path]

    container = settings.extension.lower()
    sub_input_args: List[str] = []
    ext_sub_map_args: List[str] = []
    if mux_ext_sub:
        offset_val = float(override.subtitle_offset or 0.0) if override else 0.0
        offset_args = (
            ["-itsoffset", f"{offset_val:.3f}"] if abs(offset_val) > 1e-3 else []
        )
        if container == ".mkv":
            sub_input_args = offset_args + ["-i", ext_sub_path]
            ext_sub_map_args = ["-map", "1:0", "-c:s", "copy"]
            notes.append(f"已封裝外掛軟字幕 ({os.path.basename(ext_sub_path)})。")
        elif container in (".mp4", ".mov"):
            sub_input_args = offset_args + ["-i", ext_sub_path]
            ext_sub_map_args = ["-map", "1:0", "-c:s", "mov_text"]
            notes.append(
                f"已封裝外掛軟字幕並轉為 mov_text ({os.path.basename(ext_sub_path)})。"
            )
        else:
            notes.append(f"容器 {container} 不支援外掛軟字幕封裝，已略過字幕檔。")

    # When freeze removal is active, keep_intervals already includes the trim window.
    if use_freeze_cut:
        trim_args = []
        notes.append(f"已套用凍結畫面剪除，保留 {len(keep_intervals or [])} 個連續區段。")
    else:
        trim_args, trim_notes = _trim_output_args(video_info, override)
        notes.extend(trim_notes)

    cmd.extend(input_args)
    cmd.extend(sub_input_args)

    pre_vf: List[str] = []
    if burn_ext_sub and override:
        sub_filter, tmp_sub = build_subtitles_filter(ext_sub_path, override)
        if tmp_sub and temp_files_out is not None:
            temp_files_out.append(tmp_sub)
        pre_vf.append(sub_filter)
        notes.append(f"啟用外掛硬字幕燒錄 ({os.path.basename(ext_sub_path)})。")
    elif burn_emb_rel_idx is not None and override:
        sub_filter, tmp_sub = build_subtitles_filter(
            input_path, override, stream_rel_index=burn_emb_rel_idx
        )
        if tmp_sub and temp_files_out is not None:
            temp_files_out.append(tmp_sub)
        pre_vf.append(sub_filter)
        notes.append(f"啟用內建字幕軌 #{override.burn_embedded_index} 硬字幕燒錄。")

    scale_vf, vf_notes = _build_scale_filter(
        video_info,
        settings,
        use_gpu=bool(use_gpu and not use_cpu_filters),
        hw_decoder=hw_decoder,
    )
    notes.extend(vf_notes)

    vf: List[str] = []
    fc_script_full: Optional[str] = None
    fc_script_vonly: Optional[str] = None
    audio_out_label: Optional[str] = None

    if use_freeze_cut and keep_intervals:
        fg_full, v_label, audio_out_label = build_keep_filter_complex(
            keep_intervals=keep_intervals,
            has_audio=has_audio,
            pre_video_filters=pre_vf,
            post_video_filters=scale_vf,
            fix_timeline=fix_timeline,
        )
        fc_script_full = write_filter_script_temp(fg_full)
        if temp_files_out is not None:
            temp_files_out.append(fc_script_full)
        cmd.extend(["-/filter_complex", fc_script_full])
        cmd.extend(["-map", v_label])
        if audio_out_label:
            cmd.extend(["-map", audio_out_label])
    else:
        vf.extend(pre_vf)
        if fix_timeline:
            vf.append("setpts=PTS-STARTPTS")
        vf.extend(scale_vf)
        cmd.extend(["-map", "0:V:0", "-map", "0:a?"])
        if vf:
            cmd.extend(["-vf", ",".join(vf)])

    encoder = settings.gpu_encoder if use_gpu else "libx264"
    preset = settings.encoder_preset(use_gpu)
    seek_args: List[str] = []
    if optimize_seek:
        seek_args, seek_notes = build_seek_optimize_args(
            encoder=encoder,
            video_info=video_info,
            cfr_fps=cfr_fps,
            gop_seconds=settings.gop_seconds,
        )
        notes.extend(seek_notes)

    # Determine output subtitle args: keep selected/default embedded tracks
    # alongside any external soft subtitle when the container supports it.
    if burn_any_sub:
        sub_args: List[str] = []
        sub_notes: List[str] = []
    else:
        sub_args, sub_notes = _resolve_subtitle_args_for_output(
            container, video_info, settings, override, ext_sub_map_args
        )
    if use_freeze_cut and sub_args:
        notes.append("提醒：清理凍結畫面會改變影片時間軸，保留的軟字幕可能無法與新畫面完全同步。")

    input_fflags = ["-fflags", "+genpts+igndts"] if fix_timeline else []
    avoid_neg_args = ["-avoid_negative_ts", "make_zero"] if fix_timeline else []
    audio_fix_args = (
        ["-af", "aresample=async=1:first_pts=0"]
        if (fix_timeline and has_audio and not use_freeze_cut)
        else []
    )

    # CPU 2-pass path
    if settings.pass_mode == "twopass" and not use_gpu:
        notes.extend(sub_notes)
        log_file_prefix = os.path.splitext(output_path)[0] + "_ffmpeg2pass"
        null_sink = "NUL" if sys.platform == "win32" else "/dev/null"

        cmd_pass1 = [FFMPEG_PATH, "-y"] + input_fflags + input_args
        if use_freeze_cut and keep_intervals:
            # Keep audio flowing through concat (into anullsink) so pass 1 and
            # pass 2 produce the exact same frame count and timestamps for x264.
            fg_p1, v_label_p1, _ = build_keep_filter_complex(
                keep_intervals=keep_intervals,
                has_audio=has_audio,
                pre_video_filters=pre_vf,
                post_video_filters=scale_vf,
                fix_timeline=fix_timeline,
                discard_audio=True,
            )
            fc_script_vonly = write_filter_script_temp(fg_p1)
            if temp_files_out is not None:
                temp_files_out.append(fc_script_vonly)
            cmd_pass1.extend(["-/filter_complex", fc_script_vonly, "-map", v_label_p1])
        else:
            if vf:
                cmd_pass1.extend(["-vf", ",".join(vf)])
            cmd_pass1.extend(trim_args)
            cmd_pass1.extend(["-map", "0:V:0"])
        cmd_pass1.extend(cfr_args)
        cmd_pass1.extend(seek_args)
        cmd_pass1.extend(
            [
                "-c:v",
                encoder,
                "-preset",
                preset,
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                settings.bitrate_2pass,
                "-pass",
                "1",
                "-passlogfile",
                log_file_prefix,
                "-f",
                "mp4",
                "-an",
                null_sink,
            ]
        )

        cmd_pass2 = [FFMPEG_PATH, "-y"] + input_fflags + input_args + sub_input_args
        if use_freeze_cut and fc_script_full:
            cmd_pass2.extend(["-/filter_complex", fc_script_full, "-map", "[vout]"])
            if audio_out_label:
                cmd_pass2.extend(["-map", audio_out_label])
        else:
            if vf:
                cmd_pass2.extend(["-vf", ",".join(vf)])
            cmd_pass2.extend(trim_args)
            cmd_pass2.extend(["-map", "0:V:0", "-map", "0:a?"])
        cmd_pass2.extend(cfr_args)
        cmd_pass2.extend(seek_args)
        cmd_pass2.extend(
            [
                "-c:v",
                encoder,
                "-preset",
                preset,
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                settings.bitrate_2pass,
                "-pass",
                "2",
                "-passlogfile",
                log_file_prefix,
            ]
        )
        if has_audio:
            cmd_pass2.extend(audio_fix_args)
            cmd_pass2.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            cmd_pass2.append("-an")
        cmd_pass2.extend(sub_args)
        cmd_pass2.extend(avoid_neg_args)
        if container == ".mp4":
            cmd_pass2.extend(["-movflags", "+faststart"])
        cmd_pass2.append(output_path)

        return [cmd_pass1, cmd_pass2], notes

    # Single-pass or GPU path
    if trim_args:
        cmd.extend(trim_args)
    cmd.extend(cfr_args)
    cmd.extend(["-c:v", encoder, "-preset", preset])
    cmd.extend(seek_args)

    if use_gpu:
        cmd.extend(["-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "32"])

    if settings.pass_mode == "twopass" and use_gpu:
        notes.append("GPU 模式下，兩階段編碼將以高品質 VBR 模式執行。")
        target_bitrate = settings.bitrate_2pass
        cmd.extend(
            [
                "-b:v",
                target_bitrate,
                "-maxrate",
                target_bitrate,
                "-bufsize",
                scaled_bitrate(target_bitrate, 2),
            ]
        )
    elif settings.rate_mode == "crf":
        if use_gpu:
            cmd.extend(["-rc", "vbr", "-cq", str(settings.crf)])
        else:
            cmd.extend(["-crf", str(settings.crf)])

        crf_maxrate = (settings.crf_maxrate or "").strip()
        crf_bufsize = (settings.crf_bufsize or "").strip()
        if crf_maxrate in ("", "0", "0M"):
            crf_maxrate = ""
        if crf_bufsize in ("", "0", "0M"):
            crf_bufsize = ""
        if crf_maxrate and crf_bufsize:
            cmd.extend(["-maxrate", crf_maxrate, "-bufsize", crf_bufsize])
    else:
        if use_gpu:
            cmd.extend(["-rc", "vbr"])
        cmd.extend(
            [
                "-b:v",
                settings.vbr_target,
                "-minrate",
                settings.vbr_min,
                "-maxrate",
                settings.vbr_max,
                "-bufsize",
                settings.vbr_buf,
            ]
        )

    if not use_gpu or use_cpu_filters:
        cmd.extend(["-pix_fmt", "yuv420p"])

    if has_audio:
        cmd.extend(audio_fix_args)
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.append("-an")

    notes.extend(sub_notes)
    cmd.extend(sub_args)
    cmd.extend(avoid_neg_args)
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)

    return [cmd], notes
