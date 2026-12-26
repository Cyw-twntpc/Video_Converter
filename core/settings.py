"""JSON-backed user settings persistence."""

import json
import os
import sys
from dataclasses import asdict
from typing import Any, Dict

from core.models import (
    DEFAULT_QUALITY_LEVEL,
    OUTPUT_EXTENSIONS,
    QUALITY_LEVELS,
    ConversionSettings,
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


def save_settings(settings: ConversionSettings, path: str = SETTINGS_FILE) -> None:
    """Persist ConversionSettings atomically to JSON."""
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(asdict(settings), handle, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
