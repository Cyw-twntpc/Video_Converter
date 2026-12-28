"""JSON-backed user settings persistence."""

import json
import os
import sys
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from core.models import (
    DEFAULT_QUALITY_LEVEL,
    OUTPUT_EXTENSIONS,
    QUALITY_LEVELS,
    ConversionSettings,
    EncodingProfile,
    default_encoding_profiles,
)

# Settings live next to the executable (when frozen) or in the project root.
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")


def _coerce_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _coerce_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _coerce_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _coerce_str(value: Any, default: str) -> str:
    return value.strip() if isinstance(value, str) else default


def load_settings(path: str = SETTINGS_FILE) -> ConversionSettings:
    """Load ConversionSettings from JSON, falling back to defaults on error."""
    defaults = ConversionSettings()
    if not os.path.isfile(path):
        return defaults

    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw: Dict[str, Any] = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return defaults

    if not isinstance(raw, dict):
        return defaults

    mode = raw.get("mode", defaults.mode)
    if mode not in ("normal", "ts", "bluray"):
        mode = defaults.mode

    bluray_engine = raw.get("bluray_engine", defaults.bluray_engine)
    if bluray_engine not in ("auto", "makemkv", "direct"):
        bluray_engine = defaults.bluray_engine

    extension = raw.get("extension", defaults.extension)
    if extension not in OUTPUT_EXTENSIONS:
        extension = defaults.extension

    quality_level = raw.get("quality_level", DEFAULT_QUALITY_LEVEL)
    if quality_level not in QUALITY_LEVELS:
        quality_level = DEFAULT_QUALITY_LEVEL

    pass_mode = raw.get("pass_mode", defaults.pass_mode)
    if pass_mode not in ("single", "twopass"):
        pass_mode = defaults.pass_mode

    rate_mode = raw.get("rate_mode", defaults.rate_mode)
    if rate_mode not in ("crf", "vbr"):
        rate_mode = defaults.rate_mode

    return ConversionSettings(
        mode=mode,
        ts_copy=_coerce_bool(raw.get("ts_copy"), defaults.ts_copy),
        bluray_engine=bluray_engine,
        makemkv_temp_dir=_coerce_str(
            raw.get("makemkv_temp_dir"), defaults.makemkv_temp_dir
        ),
        makemkv_min_length=_coerce_int(
            raw.get("makemkv_min_length"), defaults.makemkv_min_length, 0, 86400
        ),
        makemkv_direct_mkv=_coerce_bool(
            raw.get("makemkv_direct_mkv"), defaults.makemkv_direct_mkv
        ),
        fix_timeline=_coerce_bool(raw.get("fix_timeline"), defaults.fix_timeline),
        force_cfr=_coerce_bool(raw.get("force_cfr"), defaults.force_cfr),
        cfr_fps=_coerce_str(raw.get("cfr_fps"), defaults.cfr_fps),
        optimize_seek=_coerce_bool(raw.get("optimize_seek"), defaults.optimize_seek),
        gop_seconds=_coerce_float(
            raw.get("gop_seconds"), defaults.gop_seconds, 0.5, 10.0
        ),
        gop_warn_seconds=_coerce_float(
            raw.get("gop_warn_seconds"), defaults.gop_warn_seconds, 1.0, 30.0
        ),
        remove_freeze=_coerce_bool(raw.get("remove_freeze"), defaults.remove_freeze),
        freeze_noise=_coerce_float(
            raw.get("freeze_noise"), defaults.freeze_noise, 0.0001, 0.5
        ),
        freeze_duration=_coerce_float(
            raw.get("freeze_duration"), defaults.freeze_duration, 0.2, 120.0
        ),
        freeze_keep_margin=_coerce_float(
            raw.get("freeze_keep_margin"), defaults.freeze_keep_margin, 0.0, 30.0
        ),
        extension=extension,
        keep_res=_coerce_bool(raw.get("keep_res"), defaults.keep_res),
        target_side=_coerce_int(raw.get("target_side"), defaults.target_side, 144, 4320),
        output_folder=_coerce_str(raw.get("output_folder"), defaults.output_folder),
        keep_subtitles=_coerce_bool(raw.get("keep_subtitles"), defaults.keep_subtitles),
        no_overwrite=_coerce_bool(raw.get("no_overwrite"), defaults.no_overwrite),
        use_gpu=_coerce_bool(raw.get("use_gpu"), defaults.use_gpu),
        gpu_encoder=_coerce_str(raw.get("gpu_encoder"), defaults.gpu_encoder),
        quality_level=quality_level,
        pass_mode=pass_mode,
        rate_mode=rate_mode,
        crf=_coerce_int(raw.get("crf"), defaults.crf, 0, 51),
        bitrate_2pass=_coerce_str(raw.get("bitrate_2pass"), defaults.bitrate_2pass),
        vbr_target=_coerce_str(raw.get("vbr_target"), defaults.vbr_target),
        vbr_min=_coerce_str(raw.get("vbr_min"), defaults.vbr_min),
        vbr_max=_coerce_str(raw.get("vbr_max"), defaults.vbr_max),
        vbr_buf=_coerce_str(raw.get("vbr_buf"), defaults.vbr_buf),
        crf_maxrate=_coerce_str(raw.get("crf_maxrate"), defaults.crf_maxrate),
        crf_bufsize=_coerce_str(raw.get("crf_bufsize"), defaults.crf_bufsize),
    )


def _deserialize_profile(raw: Any) -> Optional[EncodingProfile]:
    if not isinstance(raw, dict):
        return None
    pid = _coerce_str(raw.get("id"), "")
    if not pid:
        return None
    is_copy = (pid == "copy") or _coerce_bool(raw.get("is_copy"), False)
    quality = _coerce_str(raw.get("quality_level"), DEFAULT_QUALITY_LEVEL)
    if quality not in QUALITY_LEVELS:
        quality = DEFAULT_QUALITY_LEVEL
    pass_mode = _coerce_str(raw.get("pass_mode"), "single")
    if pass_mode not in ("single", "twopass"):
        pass_mode = "single"
    rate_mode = _coerce_str(raw.get("rate_mode"), "crf")
    if rate_mode not in ("crf", "vbr"):
        rate_mode = "crf"
    ext_ov = _coerce_str(raw.get("extension_override"), "")
    if ext_ov and ext_ov not in OUTPUT_EXTENSIONS:
        ext_ov = ""
    return EncodingProfile(
        id=pid,
        name=_coerce_str(raw.get("name"), "未命名編碼組"),
        is_copy=is_copy,
        color=_coerce_str(raw.get("color"), "#2563eb"),
        description=_coerce_str(raw.get("description"), ""),
        is_builtin=_coerce_bool(raw.get("is_builtin"), pid in ("copy", "gpu_balanced", "gpu_hq")),
        use_gpu=False if is_copy else _coerce_bool(raw.get("use_gpu"), True),
        gpu_encoder=_coerce_str(raw.get("gpu_encoder"), "hevc_nvenc"),
        quality_level=quality,
        pass_mode=pass_mode,
        rate_mode=rate_mode,
        crf=_coerce_int(raw.get("crf"), 20, 0, 51),
        bitrate_2pass=_coerce_str(raw.get("bitrate_2pass"), "5M"),
        vbr_target=_coerce_str(raw.get("vbr_target"), "5M"),
        vbr_min=_coerce_str(raw.get("vbr_min"), "3M"),
        vbr_max=_coerce_str(raw.get("vbr_max"), "7M"),
        vbr_buf=_coerce_str(raw.get("vbr_buf"), "14M"),
        crf_maxrate=_coerce_str(raw.get("crf_maxrate"), "0M"),
        crf_bufsize=_coerce_str(raw.get("crf_bufsize"), "0M"),
        keep_res=_coerce_bool(raw.get("keep_res"), True),
        target_side=_coerce_int(raw.get("target_side"), 1080, 144, 4320),
        gop_seconds=_coerce_float(raw.get("gop_seconds"), 2.0, 0.5, 10.0),
        extension_override=ext_ov,
    )


def load_profiles(path: str = SETTINGS_FILE) -> List[EncodingProfile]:
    """Load persisted Step 3 EncodingProfile cards, falling back to defaults."""
    defaults = default_encoding_profiles()
    if not os.path.isfile(path):
        return defaults
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw: Dict[str, Any] = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return defaults
    if not isinstance(raw, dict):
        return defaults
    raw_list = raw.get("encoding_profiles")
    if not isinstance(raw_list, list) or not raw_list:
        return defaults

    loaded: List[EncodingProfile] = []
    seen_ids = set()
    for item in raw_list:
        prof = _deserialize_profile(item)
        if prof and prof.id not in seen_ids:
            loaded.append(prof)
            seen_ids.add(prof.id)
    if not loaded:
        return defaults
    # Always guarantee the stream-copy card exists and remains locked as copy.
    if "copy" not in seen_ids:
        loaded.insert(0, defaults[0])
    return loaded


def save_settings(
    settings: ConversionSettings,
    path: str = SETTINGS_FILE,
    profiles: Optional[List[EncodingProfile]] = None,
) -> None:
    """Persist ConversionSettings (and optional EncodingProfiles) atomically to JSON."""
    payload: Dict[str, Any] = asdict(settings)
    if profiles is not None:
        payload["encoding_profiles"] = [asdict(p) for p in profiles]
    elif os.path.isfile(path):
        # Preserve existing encoding_profiles when only global settings change.
        try:
            with open(path, "r", encoding="utf-8") as handle:
                existing = json.load(handle)
            if isinstance(existing, dict) and isinstance(existing.get("encoding_profiles"), list):
                payload["encoding_profiles"] = existing["encoding_profiles"]
        except (OSError, json.JSONDecodeError):
            pass

    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
