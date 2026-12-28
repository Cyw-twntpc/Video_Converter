"""Multi-file merge command construction (stream-copy concat and re-encode filter_complex)."""

import os
import sys
from typing import Dict, List, Optional, Tuple

from core.ffmpeg_builder import (
    _parse_fps_float,
    build_seek_optimize_args,
    resolve_effective_override_flags,
    scaled_bitrate,
)
from core.freeze import compute_keep_intervals, write_filter_script_temp
from core.models import HW_DECODER_MAP, MP4_AUDIO_CODECS, ConversionSettings, FileOverride
from utils.ffmpeg import FFMPEG_PATH


def build_merge_stream_copy_command(
    concat_file_path: str,
    output_path: str,
    infos: List[Dict],
    settings: ConversionSettings,
    fix_timeline: bool = False,
) -> Tuple[List[str], List[str]]:
    """Build stream-copy FFmpeg command merging multiple compatible files via concat demuxer."""
    notes: List[str] = []
    container = settings.extension.lower()
    v_codecs = sorted({(i.get("codec") or "").lower() for i in infos if i.get("codec")})
    a_codecs = sorted(
        {(i.get("audio_codec") or "").lower() for i in infos if i.get("has_audio") and i.get("audio_codec")}
    )
    res_set = sorted({(int(i.get("width") or 0), int(i.get("height") or 0)) for i in infos})

    if len(v_codecs) > 1:
        notes.append(
            f"警告：合併片段含多種影像編碼 ({', '.join(v_codecs)})，免重新編碼合併可能失敗或破圖。"
        )
    if len(res_set) > 1:
        notes.append(
            f"警告：合併片段含多種解析度 ({', '.join(f'{w}x{h}' for w, h in res_set)})，建議改用重新編碼合併。"
        )

    fflags = "+genpts+igndts" if fix_timeline else "+genpts"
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
        "-c:v",
        "copy",
    ]
    if container in (".mp4", ".mov") and v_codecs == ["hevc"]:
        cmd.extend(["-tag:v", "hvc1"])

    has_any_audio = any(bool(i.get("has_audio")) for i in infos)
    if has_any_audio:
        if container in (".mp4", ".mov") and (set(a_codecs) - MP4_AUDIO_CODECS):
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            notes.append(
                f"音訊編碼 {', '.join(a_codecs)} 與 {container} 不完全相容，已將音訊轉為 AAC 192k。"
            )
        else:
            cmd.extend(["-c:a", "copy"])
    else:
        cmd.append("-an")

    if fix_timeline:
        cmd.extend(["-avoid_negative_ts", "make_zero"])
        notes.append("已啟用時間軸整理：+genpts+igndts 與負時間戳記歸零。")
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)
    notes.append(f"免重新編碼合併 {len(infos)} 個片段（依拖曳順序）。")
    return cmd, notes


def _compute_merge_target_size(
    infos: List[Dict], settings: ConversionSettings
) -> Tuple[int, int]:
    first = infos[0] if infos else {}
    w = max(2, int(first.get("width") or 1920))
    h = max(2, int(first.get("height") or 1080))
    if not settings.keep_res:
        target_side = int(settings.target_side or 1080)
        if min(w, h) > target_side:
            if w < h:
                w, h = target_side, int(target_side * h / w)
            else:
                h, w = target_side, int(target_side * w / h)
    w = w if w % 2 == 0 else w + 1
    h = h if h % 2 == 0 else h + 1
    return w, h


def _build_merge_filter_complex(
    infos: List[Dict],
    overrides: List[FileOverride],
    target_w: int,
    target_h: int,
    target_fps: float,
    has_any_audio: bool,
    fix_timeline: bool,
    keep_margin: float = 0.0,
    discard_audio: bool = False,
) -> Tuple[str, float]:
    """Build normalized filter_complex graph concatenating multiple inputs seamlessly."""
    parts: List[str] = []
    concat_labels: List[str] = []
    seg_idx = 0
    total_dur = 0.0

    for input_i, (info, ov) in enumerate(zip(infos, overrides)):
        dur = max(0.0, float(info.get("duration") or 0.0))
        has_a = bool(info.get("has_audio"))
        win_start = max(0.0, float(ov.trim_start or 0.0)) if ov.trim_enabled else 0.0
        win_end = ov.trim_end if ov.trim_enabled else None

        if ov.freeze_segments and any(s.remove for s in ov.freeze_segments):
            keeps = compute_keep_intervals(
                dur, ov.freeze_segments, win_start, win_end, keep_margin=keep_margin
            )
            if not keeps:
                keeps = [(0.0, dur)] if dur > 0 else []
        elif ov.trim_enabled and dur > 0:
            end_val = dur if win_end is None else min(dur, float(win_end))
            keeps = [(win_start, end_val)] if end_val > win_start else [(0.0, dur)]
        else:
            keeps = [(0.0, dur)] if dur > 0 else [(0.0, 0.0)]

        for s, e in keeps:
            seg_dur = max(0.0, e - s)
            total_dur += seg_dur
            v_lbl = f"[v{seg_idx}]"
            a_lbl = f"[a{seg_idx}]"

            v_chain = []
            if e > s and (s > 0.0 or e < dur - 0.05):
                v_chain.append(f"trim=start={s:.4f}:end={e:.4f}")
            v_chain.append("setpts=PTS-STARTPTS")
            v_chain.append(
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease"
            )
            v_chain.append(f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2")
            v_chain.append("setsar=1")
            v_chain.append(f"fps={target_fps:.3f}")
            v_chain.append("format=yuv420p")
            parts.append(f"[{input_i}:V:0]{','.join(v_chain)}{v_lbl}")

            if has_any_audio:
                if has_a:
                    a_chain = []
                    if e > s and (s > 0.0 or e < dur - 0.05):
                        a_chain.append(f"atrim=start={s:.4f}:end={e:.4f}")
                    a_chain.append("asetpts=PTS-STARTPTS")
                    a_chain.append("aresample=48000:async=1:first_pts=0" if fix_timeline else "aresample=48000")
                    a_chain.append("aformat=sample_fmts=fltp:channel_layouts=stereo")
                    parts.append(f"[{input_i}:a:0]{','.join(a_chain)}{a_lbl}")
                else:
                    # Insert silence matching this segment duration so concat stays aligned.
                    parts.append(
                        f"anullsrc=r=48000:cl=stereo:d={max(0.04, seg_dur):.4f}{a_lbl}"
                    )
                concat_labels.append(f"{v_lbl}{a_lbl}")
            else:
                concat_labels.append(v_lbl)
            seg_idx += 1

    if has_any_audio:
        a_out = "[aout]"
        parts.append(f"{''.join(concat_labels)}concat=n={seg_idx}:v=1:a=1[vout]{a_out}")
        if discard_audio:
            parts.append(f"{a_out}anullsink")
    else:
        parts.append(f"{''.join(concat_labels)}concat=n={seg_idx}:v=1:a=0[vout]")

    return ";\n".join(parts), total_dur


def build_merge_encode_commands(
    input_paths: List[str],
    output_path: str,
    infos: List[Dict],
    overrides: List[FileOverride],
    settings: ConversionSettings,
    gpu_available: bool,
    temp_files_out: Optional[List[str]] = None,
) -> Tuple[List[List[str]], List[str], float]:
    """Build 1 or 2 FFmpeg commands to re-encode and merge ordered inputs into one file."""
    notes: List[str] = []
    use_gpu = bool(settings.use_gpu and gpu_available)
    encoder = settings.gpu_encoder if use_gpu else "libx264"
    preset = settings.encoder_preset(use_gpu)
    container = settings.extension.lower()
    has_any_audio = any(bool(i.get("has_audio")) for i in infos)

    fix_timeline = any(resolve_effective_override_flags(settings, ov)[0] for ov in overrides)
    force_cfr = any(resolve_effective_override_flags(settings, ov)[1] for ov in overrides)
    cfr_fps_str = next(
        (resolve_effective_override_flags(settings, ov)[2] for ov in overrides if resolve_effective_override_flags(settings, ov)[2]),
        "",
    )
    optimize_seek = any(resolve_effective_override_flags(settings, ov)[3] for ov in overrides)

    target_w, target_h = _compute_merge_target_size(infos, settings)
    first_fps = float(infos[0].get("avg_fps") or 0.0) if infos else 30.0
    target_fps = _parse_fps_float(cfr_fps_str, fallback=first_fps if first_fps > 0 else 30.0)

    fg_full, total_dur = _build_merge_filter_complex(
        infos=infos,
        overrides=overrides,
        target_w=target_w,
        target_h=target_h,
        target_fps=target_fps,
        has_any_audio=has_any_audio,
        fix_timeline=fix_timeline,
        keep_margin=settings.freeze_keep_margin,
        discard_audio=False,
    )
    script_full = write_filter_script_temp(fg_full)
    if temp_files_out is not None:
        temp_files_out.append(script_full)

    input_args: List[str] = []
    fflags = ["-fflags", "+genpts+igndts"] if fix_timeline else []
    for p in input_paths:
        input_args.extend(fflags)
        input_args.extend(["-i", p])

    cfr_args = ["-fps_mode", "cfr", "-r", f"{target_fps:.3f}"] if force_cfr else []
    seek_args: List[str] = []
    if optimize_seek:
        seek_args, seek_notes = build_seek_optimize_args(
            encoder=encoder,
            video_info={"avg_fps": target_fps},
            cfr_fps="",
            gop_seconds=settings.gop_seconds,
        )
        notes.extend(seek_notes)

    avoid_neg = ["-avoid_negative_ts", "make_zero"] if fix_timeline else []
    notes.append(
        f"合併輸出 {len(input_paths)} 個片段 → {target_w}x{target_h} @ {target_fps:.2f} fps（依拖曳順序）。"
    )

    if settings.pass_mode == "twopass" and not use_gpu:
        fg_p1, _ = _build_merge_filter_complex(
            infos=infos,
            overrides=overrides,
            target_w=target_w,
            target_h=target_h,
            target_fps=target_fps,
            has_any_audio=has_any_audio,
            fix_timeline=fix_timeline,
            keep_margin=settings.freeze_keep_margin,
            discard_audio=True,
        )
        script_p1 = write_filter_script_temp(fg_p1)
        if temp_files_out is not None:
            temp_files_out.append(script_p1)
        log_prefix = os.path.splitext(output_path)[0] + "_ffmpeg2pass"
        null_sink = "NUL" if sys.platform == "win32" else "/dev/null"

        cmd_p1 = (
            [FFMPEG_PATH, "-y"]
            + input_args
            + ["-/filter_complex", script_p1, "-map", "[vout]"]
            + cfr_args
            + seek_args
            + [
                "-c:v", encoder, "-preset", preset, "-pix_fmt", "yuv420p",
                "-b:v", settings.bitrate_2pass,
                "-pass", "1", "-passlogfile", log_prefix,
                "-f", "mp4", "-an", null_sink,
            ]
        )
        cmd_p2 = (
            [FFMPEG_PATH, "-y"]
            + input_args
            + ["-/filter_complex", script_full, "-map", "[vout]"]
            + (["-map", "[aout]"] if has_any_audio else [])
            + cfr_args
            + seek_args
            + [
                "-c:v", encoder, "-preset", preset, "-pix_fmt", "yuv420p",
                "-b:v", settings.bitrate_2pass,
                "-pass", "2", "-passlogfile", log_prefix,
            ]
            + (["-c:a", "aac", "-b:a", "192k"] if has_any_audio else ["-an"])
            + avoid_neg
            + (["-movflags", "+faststart"] if container == ".mp4" else [])
            + [output_path]
        )
        return [cmd_p1, cmd_p2], notes, total_dur

    cmd = [FFMPEG_PATH, "-y"] + input_args + ["-/filter_complex", script_full, "-map", "[vout]"]
    if has_any_audio:
        cmd.extend(["-map", "[aout]"])
    cmd.extend(cfr_args)
    cmd.extend(["-c:v", encoder, "-preset", preset])
    cmd.extend(seek_args)
    if use_gpu:
        cmd.extend(["-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "32"])

    if settings.pass_mode == "twopass" and use_gpu:
        target_br = settings.bitrate_2pass
        cmd.extend(["-b:v", target_br, "-maxrate", target_br, "-bufsize", scaled_bitrate(target_br, 2)])
    elif settings.rate_mode == "crf":
        cmd.extend(["-rc", "vbr", "-cq", str(settings.crf)] if use_gpu else ["-crf", str(settings.crf)])
        crf_maxrate = (settings.crf_maxrate or "").strip()
        crf_bufsize = (settings.crf_bufsize or "").strip()
        if crf_maxrate not in ("", "0", "0M") and crf_bufsize not in ("", "0", "0M"):
            cmd.extend(["-maxrate", crf_maxrate, "-bufsize", crf_bufsize])
    else:
        if use_gpu:
            cmd.extend(["-rc", "vbr"])
        cmd.extend([
            "-b:v", settings.vbr_target,
            "-minrate", settings.vbr_min,
            "-maxrate", settings.vbr_max,
            "-bufsize", settings.vbr_buf,
        ])

    cmd.extend(["-pix_fmt", "yuv420p"])
    cmd.extend(["-c:a", "aac", "-b:a", "192k"] if has_any_audio else ["-an"])
    cmd.extend(avoid_neg)
    if container == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(output_path)
    return [cmd], notes, total_dur
