"""FFmpeg/FFprobe helpers."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time


def get_bundled_or_system_cmd(name: str) -> str:
    """Resolve command path for PyInstaller bundle or system PATH."""
    if getattr(sys, "frozen", False):
        base = sys._MEIPASS  # type: ignore[attr-defined]
        candidates = [name]
        if sys.platform == "win32" and not name.lower().endswith(".exe"):
            candidates.insert(0, f"{name}.exe")
        for candidate_name in candidates:
            candidate = os.path.join(base, candidate_name)
            if os.path.isfile(candidate):
                return candidate
    return name


FFMPEG_PATH = get_bundled_or_system_cmd("ffmpeg")
FFPROBE_PATH = get_bundled_or_system_cmd("ffprobe")

# Console helpers must not flash a window in a windowed PyInstaller build.
_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# NVENC encoders the app can use, in preference order.
GPU_ENCODER_CANDIDATES = ["hevc_nvenc", "av1_nvenc", "h264_nvenc"]

# Broadcast containers accepted as TS-folder merge input.
TS_FILE_EXTENSIONS = (".ts", ".m2ts", ".mts")

# Probe options mirror the real GPU command so GPUs/drivers that reject AQ or
# lookahead are caught at startup instead of failing every job later.
_GPU_PROBE_ARGS = [
    "-preset",
    "p4",
    "-rc",
    "vbr",
    "-cq",
    "18",
    "-spatial-aq",
    "1",
    "-temporal-aq",
    "1",
    "-rc-lookahead",
    "32",
]


def _run_hidden(cmd, timeout, check=False):
    """Run a console helper without a window and with a hard timeout."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        check=check,
        creationflags=_CREATE_NO_WINDOW,
    )


def list_nvenc_encoders():
    """Return (encoders, error) for NVENC encoders compiled into ffmpeg."""
    try:
        result = _run_hidden([FFMPEG_PATH, "-hide_banner", "-encoders"], timeout=15)
    except FileNotFoundError:
        return [], "找不到 ffmpeg。請確保 FFmpeg 已安裝並加入系統 PATH。"
    except subprocess.TimeoutExpired:
        return [], "ffmpeg 回應逾時，無法偵測 GPU 編碼器。"

    if result.returncode != 0:
        detail = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
        return [], detail[-1] if detail else "ffmpeg -encoders 執行失敗。"

    names = set()
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            names.add(parts[1])
    return [name for name in GPU_ENCODER_CANDIDATES if name in names], None


def probe_gpu_encoder(encoder_name: str):
    """Encode one frame to verify a GPU encoder and its options really work."""
    cmd = [
        FFMPEG_PATH,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=256x256:d=0.2",
        "-frames:v",
        "1",
        "-c:v",
        encoder_name,
    ] + _GPU_PROBE_ARGS + ["-f", "null", "-"]

    try:
        result = _run_hidden(cmd, timeout=10)
    except FileNotFoundError:
        return False, "找不到 ffmpeg。"
    except subprocess.TimeoutExpired:
        return False, "GPU 偵測逾時。"

    if result.returncode == 0:
        return True, ""

    lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
    return False, lines[-1] if lines else f"返回碼 {result.returncode}"


def detect_gpu_encoders():
    """Return (usable_encoders, error_message) for the current machine.

    Filters the NVENC encoders compiled into ffmpeg, then tests each one with a
    single null frame using the same options as the real encoding command.
    """
    compiled, error = list_nvenc_encoders()
    if not compiled:
        return [], error or "此 ffmpeg 版本不支援 NVENC。"

    usable = []
    failures = []
    for encoder in compiled:
        ok, reason = probe_gpu_encoder(encoder)
        if ok:
            usable.append(encoder)
        else:
            failures.append(f"{encoder}: {reason}")
            # A hung driver will hang every encoder; stop after the first timeout.
            if reason == "GPU 偵測逾時。":
                break

    if not usable:
        return [], "；".join(failures) if failures else "NVENC 初始化失敗。"
    return usable, None


def get_video_info(video_path: str):
    """Use ffprobe to get video information.

    Returns:
        (info_dict, None) on success, or (None, error_message) on failure.
    """
    try:
        cmd = [
            FFPROBE_PATH,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            video_path,
        ]
        result = _run_hidden(cmd, timeout=20, check=True)
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        # Prefer actual video streams over embedded cover art (attached_pic).
        video_stream = next(
            (
                s
                for s in streams
                if s.get("codec_type") == "video"
                and not (s.get("disposition") or {}).get("attached_pic", 0)
            ),
            None,
        )
        if not video_stream:
            video_stream = next(
                (s for s in streams if s.get("codec_type") == "video"),
                None,
            )
        if not video_stream:
            return None, "找不到影片串流"

        duration = 0.0
        for raw_dur in (
            data.get("format", {}).get("duration"),
            video_stream.get("duration"),
        ):
            if raw_dur in (None, "", "N/A"):
                continue
            try:
                duration = float(raw_dur)
                break
            except (TypeError, ValueError):
                continue
        audio_stream = next(
            (s for s in data.get("streams", []) if s.get("codec_type") == "audio"),
            None,
        )
        subtitle_streams = [
            {
                "index": int(s["index"]),
                "codec": s.get("codec_name") or "",
                "language": (s.get("tags") or {}).get("language") or "",
                "title": (s.get("tags") or {}).get("title") or "",
                "default": bool((s.get("disposition") or {}).get("default", 0)),
            }
            for s in data.get("streams", [])
            if s.get("codec_type") == "subtitle" and "index" in s
        ]
        subtitle_codecs = sorted(
            {s["codec"] for s in subtitle_streams if s["codec"]}
        )
        info = {
            "width": int(video_stream["width"]),
            "height": int(video_stream["height"]),
            "codec": video_stream["codec_name"],
            "pix_fmt": video_stream.get("pix_fmt") or "",
            "duration": duration,
            # Audio metadata lets the UI avoid -b:a warnings on silent inputs and
            # choose whether TS stream copy needs an audio-only re-encode.
            "has_audio": audio_stream is not None,
            "audio_codec": (audio_stream or {}).get("codec_name"),
            # Subtitle metadata drives which tracks can be kept in the output.
            "subtitle_codecs": subtitle_codecs,
            "subtitle_streams": subtitle_streams,
        }
        return info, None
    except FileNotFoundError:
        return None, "找不到 ffprobe。請確保 FFmpeg 已安裝並加入系統 PATH。"
    except subprocess.TimeoutExpired:
        return None, "ffprobe 讀取逾時，無法取得影片資訊。"
    except subprocess.CalledProcessError as e:
        return None, f"ffprobe 執行失敗：{e.stderr}"
    except Exception as e:
        return None, f"取得影片資訊時發生錯誤：{e}"


def natural_sort_key(value: str):
    """Sort strings containing numbers in natural order."""
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", value)]


def list_ts_files(folder_path: str):
    """Return sorted TS-family file names (.ts/.m2ts/.mts) in a folder."""
    ts_files = [
        f for f in os.listdir(folder_path) if f.lower().endswith(TS_FILE_EXTENSIONS)
    ]
    ts_files.sort(key=natural_sort_key)
    return ts_files


def build_concat_list_file(folder_path: str, ts_files, list_dir: str):
    """Create the ffmpeg concat list inside ``list_dir`` and return its path.

    Entries are absolute forward-slash paths so ffmpeg resolves them regardless of
    where the list lives, and the user's source folder is never written to.
    """
    os.makedirs(list_dir, exist_ok=True)
    concat_file_path = os.path.join(list_dir, "concat_list.txt")
    entries = [
        os.path.abspath(os.path.join(folder_path, ts_name)).replace("\\", "/")
        for ts_name in ts_files
    ]

    with open(concat_file_path, "w", encoding="utf-8") as f:
        for entry in entries:
            # FFmpeg concat requires escaping single quotes.
            safe_entry = entry.replace("'", "'\\''")
            f.write(f"file '{safe_entry}'\n")
    return concat_file_path


def create_concat_workspace() -> str:
    """Create a per-job temporary directory to hold the concat list."""
    return tempfile.mkdtemp(prefix="video_converter_concat_")


def remove_concat_workspace(workspace_path) -> None:
    """Remove a concat workspace; ignore errors so cleanup never breaks a batch."""
    if workspace_path and os.path.isdir(workspace_path):
        shutil.rmtree(workspace_path, ignore_errors=True)


def cleanup_stale_concat_workspaces(max_age_seconds: float = 3600.0) -> int:
    """Remove leftover concat workspaces from crashed or force-closed runs.

    Only directories created by this app's own temp prefix are touched, and only
    ones untouched for ``max_age_seconds``. The age guard keeps workspaces that a
    concurrently running instance (or the current startup path) is still using.
    Returns the number of directories removed.
    """
    removed = 0
    temp_root = tempfile.gettempdir()
    now = time.time()
    for name in os.listdir(temp_root):
        if not name.startswith("video_converter_concat_"):
            continue
        path = os.path.join(temp_root, name)
        if not os.path.isdir(path):
            continue
        try:
            if now - os.path.getmtime(path) < max_age_seconds:
                continue
        except OSError:
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            removed += 1
    return removed


def get_ts_folder_info(
    folder_path: str,
    log_callback=None,
    process_events_callback=None,
    cancel_callback=None,
):
    """Get total estimated duration and representative video info for TS folder.

    Args:
        folder_path: Folder containing .ts files.
        log_callback: Optional callable(str) for progress logs.
        process_events_callback: Optional callable() to keep UI responsive.
        cancel_callback: Optional callable() -> bool; checked between sampled files.

    Returns:
        (info_dict, ts_files, None) on success, or (None, [], error_message) on failure.
    """
    def _log(msg: str):
        if log_callback:
            log_callback(msg)

    def _tick():
        if process_events_callback:
            process_events_callback()

    try:
        ts_files = list_ts_files(folder_path)
    except Exception as e:
        return None, [], f"無法讀取資料夾: {e}"

    if not ts_files:
        return None, [], "資料夾中找不到 .ts / .m2ts / .mts 檔案"

    _log(f"正在分析 {len(ts_files)} 個 TS 檔案 (這可能需要一點時間)...")
    _tick()

    total_duration = 0.0
    first_video_info = None
    valid_samples = 0
    video_codecs = set()
    audio_codecs = set()
    sample_limit = min(5, len(ts_files))  # Sample a few files to estimate average duration.

    for filename in ts_files:
        if cancel_callback and cancel_callback():
            return None, [], "使用者中止轉檔"
        file_path = os.path.join(folder_path, filename)
        info, error = get_video_info(file_path)

        if not error and info:
            if first_video_info is None:
                # Copy to avoid mutating shared structure unexpectedly.
                first_video_info = dict(info)
            total_duration += info.get("duration", 0)
            valid_samples += 1
            if info.get("codec"):
                video_codecs.add(info["codec"])
            if info.get("has_audio") and info.get("audio_codec"):
                audio_codecs.add(info["audio_codec"])
            if valid_samples >= sample_limit:
                break
        else:
            _log(f"跳過無法解析的檔案: {filename} ({error})")
            _tick()

    if not first_video_info:
        return None, [], "無法從資料夾中解析任何有效的 TS 影片資訊。"

    avg_duration = total_duration / valid_samples if valid_samples > 0 else 0
    estimated_total_duration = avg_duration * len(ts_files)
    first_video_info["duration"] = estimated_total_duration
    # Codec sets let the merge step detect mixed segments before stream copying.
    first_video_info["video_codecs"] = sorted(video_codecs)
    first_video_info["audio_codecs"] = sorted(audio_codecs)
    first_video_info["has_audio"] = bool(audio_codecs)
    if audio_codecs and not first_video_info.get("audio_codec"):
        first_video_info["audio_codec"] = sorted(audio_codecs)[0]
    _log(f"成功解析！估算總時長約為 {estimated_total_duration:.2f} 秒。")

    return first_video_info, ts_files, None
