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
    fix_timeline: bool = False  # Repair PTS/DTS, zero start offset, avoid negative timestamps
    force_cfr: bool = False  # Enforce constant frame rate when re-encoding
    cfr_fps: str = ""  # Optional target FPS for CFR (e.g. "30", "29.97", "24000/1001")
    optimize_seek: bool = False  # Short GOP + Closed GOP / forced IDR for clean scrubbing
    gop_seconds: float = 2.0  # Max keyframe interval in seconds when optimize_seek is enabled
    gop_warn_seconds: float = 4.0  # Diagnostics threshold for flagging long GOP
    remove_freeze: bool = False  # Auto-detect and remove frozen segments during re-encode
    freeze_noise: float = 0.001  # freezedetect noise tolerance (0..1)
    freeze_duration: float = 2.0  # Minimum frozen duration in seconds
    freeze_keep_margin: float = 0.0  # Seconds to retain at the start of each frozen segment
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
class EncodingProfile:
    """Reusable encoding card used on Step 3 for drag-and-drop batch grouping."""

    id: str
    name: str
    is_copy: bool = False
    color: str = "#2563eb"
    description: str = ""
    is_builtin: bool = False
    use_gpu: bool = True
    gpu_encoder: str = "hevc_nvenc"
    quality_level: str = DEFAULT_QUALITY_LEVEL
    pass_mode: str = "single"  # "single" | "twopass"
    rate_mode: str = "crf"  # "crf" | "vbr"
    crf: int = 20
    bitrate_2pass: str = "5M"
    vbr_target: str = "5M"
    vbr_min: str = "3M"
    vbr_max: str = "7M"
    vbr_buf: str = "14M"
    crf_maxrate: str = "0M"
    crf_bufsize: str = "0M"
    keep_res: bool = True
    target_side: int = 1080
    gop_seconds: float = 2.0
    extension_override: str = ""  # "" = follow global Step 1 extension


def default_encoding_profiles() -> List[EncodingProfile]:
    """Return the built-in encoding cards shown on Step 3."""
    return [
        EncodingProfile(
            id="copy",
            name="免重新編碼（直接複製）",
            is_copy=True,
            color="#059669",
            description="不重編影像、零畫質損失、速度最快",
            is_builtin=True,
            use_gpu=False,
        ),
        EncodingProfile(
            id="gpu_balanced",
            name="GPU 均衡推薦",
            is_copy=False,
            color="#2563eb",
            description="日常轉檔與修復問題的預設組",
            is_builtin=True,
            use_gpu=True,
            gpu_encoder="hevc_nvenc",
            quality_level="slow",
            crf=20,
            keep_res=True,
            gop_seconds=2.0,
        ),
        EncodingProfile(
            id="gpu_hq",
            name="高畫質壓縮",
            is_copy=False,
            color="#7c3aed",
            description="保留 4K 與高碼率細節（檔案較大）",
            is_builtin=True,
            use_gpu=True,
            gpu_encoder="hevc_nvenc",
            quality_level="slow",
            crf=17,
            keep_res=True,
            gop_seconds=2.0,
        ),
    ]


@dataclass
class FreezeSegment:
    """One detected frozen video interval (seconds in source timeline)."""

    start: float
    end: float
    duration: float
    remove: bool = True


@dataclass
class FileOverride:
    """Per-file stream-copy, repair, profile assignment, subtitle, and trim settings."""

    stream_copy: bool = False  # Copy video/compatible streams without re-encoding
    profile_id: str = ""  # Assigned Step 3 EncodingProfile.id ("" = default rules)
    merge_group_id: str = ""  # Shared non-empty id binds adjacent videos into one output file
    fix_timeline: Optional[bool] = None  # None = follow global settings
    force_cfr: Optional[bool] = None
    cfr_fps: str = ""  # Per-file CFR target FPS ("" = follow global / auto)
    optimize_seek: Optional[bool] = None  # Short GOP + Closed GOP / forced IDR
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
    # None = follow global remove_freeze setting; [] = keep all; [FreezeSegment...] = explicit cuts
    freeze_segments: Optional[List[FreezeSegment]] = None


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
    profile_name: str = ""
    profile_color: str = ""
    merge_paths: List[str] = field(default_factory=list)  # Ordered inputs when merging >=2 files
    merge_overrides: List[FileOverride] = field(default_factory=list)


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
