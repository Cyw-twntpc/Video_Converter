"""Shared constants and dataclasses for the video converter."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

# Unified 7-level quality selector shared by CPU and GPU encoders.
QUALITY_LEVELS: List[str] = [
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
]

CPU_PRESET_MAP: Dict[str, str] = {level: level for level in QUALITY_LEVELS}
GPU_PRESET_MAP: Dict[str, str] = {
    "veryfast": "p1",
    "faster": "p2",
    "fast": "p3",
    "medium": "p4",
    "slow": "p5",
    "slower": "p6",
    "veryslow": "p7",
}
DEFAULT_QUALITY_LEVEL = "slow"

# Bitrate validation patterns (e.g., "4M", "5000k", or "800000").
BITRATE_PATTERN = r"^\d+(?:\.\d+)?[kKmM]?$"
OPTIONAL_BITRATE_PATTERN = r"^(?:\d+(?:\.\d+)?[kKmM]?)?$"

# Audio codecs supported by MP4/MOV without re-encoding.
MP4_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3", "alac"}

# Text subtitle codecs that can be converted to mov_text in MP4/MOV.
TEXT_SUBTITLE_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}

# Supported input extensions, subtitle extensions, and output containers.
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".m2ts", ".mts")
ISO_EXTENSIONS = (".iso",)
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")
BROWSER_VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov")
OUTPUT_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi")

# CUDA hardware decoder map keyed by ffprobe codec name.
HW_DECODER_MAP: Dict[str, str] = {
    "h264": "h264_cuvid",
    "hevc": "hevc_cuvid",
    "vp9": "vp9_cuvid",
    "av1": "av1_cuvid",
    "mpeg2video": "mpeg2_cuvid",
    "mpeg4": "mpeg4_cuvid",
    "vc1": "vc1_cuvid",
    "vp8": "vp8_cuvid",
}

MAX_LOG_LINES = 5000


@dataclass
class ConversionSettings:
    """User-configurable conversion settings persisted to settings.json."""

    mode: str = "normal"  # "normal" | "ts" | "bluray"
    ts_copy: bool = False
    bluray_engine: str = "auto"  # "auto" | "makemkv" | "direct"
    makemkv_temp_dir: str = ""
    makemkv_min_length: int = 300  # seconds; 0 shows all titles
    makemkv_direct_mkv: bool = False  # MakeMKV output copied straight to .mkv without re-encode
    extension: str = ".mp4"
    keep_res: bool = True
    target_side: int = 1080
    output_folder: str = ""
    keep_subtitles: bool = True
    no_overwrite: bool = True
    use_gpu: bool = True
    gpu_encoder: str = "hevc_nvenc"
    quality_level: str = DEFAULT_QUALITY_LEVEL
    pass_mode: str = "single"  # "single" | "twopass"
    rate_mode: str = "crf"  # "crf" | "vbr"
    crf: int = 18
    bitrate_2pass: str = "4M"
    vbr_target: str = "5M"
    vbr_min: str = "3M"
    vbr_max: str = "7M"
    vbr_buf: str = "14M"
    crf_maxrate: str = "0M"
    crf_bufsize: str = "0M"

    def is_ts_stream_copy(self) -> bool:
        """Return True when TS merge should copy streams without re-encoding."""
        return self.mode == "ts" and self.ts_copy

    def encoder_preset(self, use_gpu: bool) -> str:
        """Map the unified quality level to the encoder-native preset name."""
        level = (
            self.quality_level
            if self.quality_level in QUALITY_LEVELS
            else DEFAULT_QUALITY_LEVEL
        )
        return GPU_PRESET_MAP[level] if use_gpu else CPU_PRESET_MAP[level]


@dataclass
class SubtitleStyle:
    """Visual styling options used when burning subtitles into video (libass force_style)."""

    font_name: str = ""
    font_size: int = 20
    primary_color: str = "#FFFFFF"
    outline_color: str = "#000000"
    outline_width: float = 2.0
    shadow_depth: float = 1.0
    box_enabled: bool = False
    box_color: str = "#000000"
    box_opacity: float = 0.6  # 0.0 (transparent) .. 1.0 (opaque)
    margin_v: int = 24


@dataclass
class FileOverride:
    """Per-file subtitle and single-segment trim settings."""

    subtitle_path: str = ""
    subtitle_mode: str = "soft"  # "soft" (mux/keep) | "hard" (burn-in)
    # None = follow global keep_subtitles; [] = drop all; [idx...] = keep specific streams
    selected_embedded_indices: Optional[List[int]] = None
    # Embedded text subtitle stream index to burn in when subtitle_path is empty
    burn_embedded_index: Optional[int] = None
    subtitle_offset: float = 0.0  # seconds (+ delays subtitle, - advances)
    subtitle_encoding: str = ""  # "" (auto) | "UTF-8" | "Big5" | "GBK" | "Shift_JIS"
    subtitle_style: SubtitleStyle = field(default_factory=SubtitleStyle)
    trim_enabled: bool = False
    trim_start: float = 0.0
    trim_end: Optional[float] = None


@dataclass
class BlurayTitle:
    """Represents one selectable title/stream discovered in a Blu-ray/ISO/disc."""

    title_id: int
    name: str
    duration: float = 0.0
    size_bytes: int = 0
    chapters: int = 0
    source_kind: str = "makemkv"  # "makemkv" | "m2ts"
    source_ref: str = ""  # e.g., "iso:D:\\a.iso", "disc:0", or "E:\\BDMV\\STREAM\\00000.m2ts"
    playlist_index: Optional[int] = None


@dataclass
class JobItem:
    """Represents a single input item in the batch conversion queue."""

    index: int
    path: str
    display_name: str
    status: str = "pending"  # pending | probing | ripping | pass1 | pass2 | running | success | failed | stopped
    output_path: str = ""
    progress: float = 0.0
    message: str = ""
    override: FileOverride = field(default_factory=FileOverride)
    duration: float = 0.0
    effective_duration: float = 0.0
    width: int = 0
    height: int = 0
    codec: str = ""
    subtitle_streams: List[Dict] = field(default_factory=list)
    settings_summary: str = ""
    bluray_source: str = ""  # MakeMKV source string or mounted path
    bluray_engine: str = ""  # "" | "makemkv" | "direct"
    bluray_title_id: Optional[int] = None
    bluray_size_bytes: int = 0


@dataclass
class BatchSnapshot:
    """Thread-safe read-only snapshot polled by the NiceGUI frontend."""

    # GPU probe state
    gpu_probing: bool = False
    gpu_available: bool = False
    usable_gpu_encoders: List[str] = field(default_factory=list)
    gpu_error: Optional[str] = None

    # Bundled MakeMKV CLI probe state
    makemkv_probing: bool = False
    makemkv_available: bool = False
    makemkv_version: str = ""
    makemkv_path: str = ""
    makemkv_error: Optional[str] = None

    # Batch lifecycle state
    running: bool = False
    finished: bool = False
    interrupted: bool = False
    stop_requested: bool = False
    stage_text: str = "待命中"

    # Progress & ETA
    total_files: int = 0
    success_count: int = 0
    failed_count: int = 0
    overall_percent: float = 0.0
    current_file_percent: float = 0.0
    current_file_name: str = ""
    current_pass: int = 0  # 0: single/none, 1: pass1, 2: pass2
    current_speed: float = 0.0
    eta_text: str = "—"

    # Queue items & log version
    jobs: List[JobItem] = field(default_factory=list)
    log_version: int = 0
    summary_text: str = ""
