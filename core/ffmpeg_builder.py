"""Pure functions for validation, output path resolution, and FFmpeg command construction."""

import os
import re
import sys
from typing import Dict, List, Optional, Tuple

from core.models import (
    BITRATE_PATTERN,
    HW_DECODER_MAP,
    MP4_AUDIO_CODECS,
    TEXT_SUBTITLE_CODECS,
    ConversionSettings,
    FileOverride,
)
from core.subtitle_utils import build_subtitles_filter, escape_ffmpeg_filter_path
from utils.ffmpeg import FFMPEG_PATH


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


def validate_bitrate_settings(settings: ConversionSettings) -> Optional[str]:
    """Return a Traditional Chinese error message if bitrate settings are invalid."""
    if settings.is_ts_stream_copy():
        return None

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
        if maxrate_set and not re.match(BITRATE_PATTERN, maxrate):
            return "CRF 最大位元率格式不正確，請輸入例如 4M、5000k 或 800000。"
        if bufsize_set and not re.match(BITRATE_PATTERN, bufsize):
            return "CRF 緩衝區大小格式不正確，請輸入例如 8M、10000k 或 1600000。"
        return None

    for label, value in fields:
        stripped = (value or "").strip()
        if not stripped or not re.match(BITRATE_PATTERN, stripped):
            return f"{label}格式不正確，請輸入例如 4M、5000k 或 800000。"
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
    input_path: str, settings: ConversionSettings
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

    # Default: create a resolution subfolder next to the input file/folder.
    input_dir = os.path.dirname(input_path)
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

    cmd = [
        FFMPEG_PATH,
        "-y",
        "-fflags",
        "+genpts",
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
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)
    notes.append("TS 直接合併模式：不重新編碼，忽略解析度與品質設定。")
    return cmd, notes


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
    w, h = video_info["width"], video_info["height"]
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
) -> Tuple[List[List[str]], List[str]]:
    """Build 1 command (single-pass/GPU) or 2 commands (CPU 2-pass)."""
    notes: List[str] = []
    use_gpu = bool(settings.use_gpu and gpu_available)
    hw_decoder: Optional[str] = None
    cmd = [FFMPEG_PATH, "-y"]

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

    # CPU subtitles filter cannot operate on CUDA surface memory; decode on CPU
    # and hand system-memory frames to NVENC/libx264 when burning subtitles in.
    if use_gpu and not burn_any_sub:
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
    elif use_gpu and burn_any_sub:
        notes.append("硬字幕燒錄模式：改用 CPU 軟解套用字幕濾鏡後，再由 GPU 編碼。")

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

    trim_args, trim_notes = _trim_output_args(video_info, override)
    notes.extend(trim_notes)

    cmd.extend(input_args)
    cmd.extend(sub_input_args)
    cmd.extend(["-map", "0:V:0", "-map", "0:a?"])

    vf: List[str] = []
    if burn_ext_sub and override:
        sub_filter, tmp_sub = build_subtitles_filter(ext_sub_path, override)
        if tmp_sub and temp_files_out is not None:
            temp_files_out.append(tmp_sub)
        vf.append(sub_filter)
        notes.append(f"啟用外掛硬字幕燒錄 ({os.path.basename(ext_sub_path)})。")
    elif burn_emb_rel_idx is not None and override:
        sub_filter, tmp_sub = build_subtitles_filter(
            input_path, override, stream_rel_index=burn_emb_rel_idx
        )
        if tmp_sub and temp_files_out is not None:
            temp_files_out.append(tmp_sub)
        vf.append(sub_filter)
        notes.append(f"啟用內建字幕軌 #{override.burn_embedded_index} 硬字幕燒錄。")

    # When burning subtitles on CPU for NVENC, keep scaling on CPU so frames stay
    # in one memory space before NVENC encodes them.
    scale_vf, vf_notes = _build_scale_filter(
        video_info,
        settings,
        use_gpu=bool(use_gpu and not burn_any_sub),
        hw_decoder=hw_decoder,
    )
    notes.extend(vf_notes)
    vf.extend(scale_vf)

    if vf:
        cmd.extend(["-vf", ",".join(vf)])

    encoder = settings.gpu_encoder if use_gpu else "libx264"
    preset = settings.encoder_preset(use_gpu)

    # Determine output subtitle args: external soft-sub, selective embedded, or global default.
    if ext_sub_map_args:
        sub_args = ext_sub_map_args
        sub_notes: List[str] = []
    elif burn_any_sub:
        sub_args = []
        sub_notes = []
    elif override and override.selected_embedded_indices is not None:
        selected_set = set(override.selected_embedded_indices)
        filtered_streams = [
            s for s in sub_streams if int(s.get("index", -1)) in selected_set
        ]
        filtered_codecs = [s.get("codec") or "" for s in filtered_streams]
        sub_args, sub_notes = subtitle_output_args(
            container,
            bool(filtered_streams),
            filtered_codecs,
            filtered_streams,
        )
    else:
        sub_args, sub_notes = subtitle_output_args(
            container,
            settings.keep_subtitles,
            video_info.get("subtitle_codecs") or [],
            sub_streams,
        )

    # CPU 2-pass path
    if settings.pass_mode == "twopass" and not use_gpu:
        notes.extend(sub_notes)
        log_file_prefix = os.path.splitext(output_path)[0] + "_ffmpeg2pass"
        null_sink = "NUL" if sys.platform == "win32" else "/dev/null"

        cmd_pass1 = [FFMPEG_PATH, "-y"] + input_args
        if vf:
            cmd_pass1.extend(["-vf", ",".join(vf)])
        cmd_pass1.extend(trim_args)
        cmd_pass1.extend(
            [
                "-map",
                "0:V:0",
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

        cmd_pass2 = [FFMPEG_PATH, "-y"] + input_args + sub_input_args
        if vf:
            cmd_pass2.extend(["-vf", ",".join(vf)])
        cmd_pass2.extend(trim_args)
        cmd_pass2.extend(
            [
                "-map",
                "0:V:0",
                "-map",
                "0:a?",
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
        if video_info.get("has_audio", True):
            cmd_pass2.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            cmd_pass2.append("-an")
        cmd_pass2.extend(sub_args)
        if container == ".mp4":
            cmd_pass2.extend(["-movflags", "+faststart"])
        cmd_pass2.append(output_path)

        return [cmd_pass1, cmd_pass2], notes

    # Single-pass or GPU path
    if trim_args:
        cmd.extend(trim_args)
    cmd.extend(["-c:v", encoder, "-preset", preset])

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

    if not use_gpu or burn_any_sub:
        cmd.extend(["-pix_fmt", "yuv420p"])

    if video_info.get("has_audio", True):
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.append("-an")

    notes.extend(sub_notes)
    cmd.extend(sub_args)
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)

    return [cmd], notes
