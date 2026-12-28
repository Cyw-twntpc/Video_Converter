"""Background batch conversion orchestrator (zero UI dependencies)."""

import copy
import errno
import glob
import os
import re
import shutil
import threading
from collections import deque
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from core.ffmpeg_builder import (
    apply_profile_to_settings,
    build_encode_commands,
    build_stream_copy_command,
    build_ts_stream_copy_command,
    compute_effective_duration,
    make_unique_output_path,
    resolve_effective_override_flags,
    resolve_output_path,
    validate_bitrate_settings,
)
from core.freeze import (
    compute_keep_intervals,
    compute_kept_duration,
    count_active_freeze_segments,
    detect_frozen_segments,
)
from core.merge import (
    build_merge_encode_commands,
    build_merge_stream_copy_command,
)
from core.iso_mount import IsoMountManager
from core.makemkv import (
    MakeMKVRunner,
    cleanup_stale_makemkv_workspaces,
    create_makemkv_workspace,
    detect_makemkv,
    remove_makemkv_workspace,
)
from core.models import (
    MAX_LOG_LINES,
    BatchSnapshot,
    ConversionSettings,
    EncodingProfile,
    FileOverride,
    JobItem,
)
from core.runner import FFmpegRunner
from utils.ffmpeg import (
    build_concat_list_file,
    build_concat_list_from_paths,
    cleanup_stale_concat_workspaces,
    create_concat_workspace,
    detect_gpu_encoders,
    get_ts_folder_info,
    get_video_info,
    remove_concat_workspace,
)


def format_seconds(seconds: float) -> str:
    """Format a duration in seconds as HH:MM:SS or MM:SS."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class BatchManager:
    """Coordinates GPU probing, batch queue execution, logging, and safe shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._logs: deque = deque(maxlen=MAX_LOG_LINES)
        self._log_version: int = 0

        # GPU probe state
        self._gpu_probing = False
        self._gpu_available = False
        self._usable_gpu_encoders: List[str] = []
        self._gpu_error: Optional[str] = None
        self._gpu_thread: Optional[threading.Thread] = None

        # Bundled MakeMKV CLI state & ISO auto-mount manager
        self.iso_mounts = IsoMountManager()
        self._makemkv_probing = False
        self._makemkv_available = False
        self._makemkv_version = ""
        self._makemkv_path = ""
        self._makemkv_error: Optional[str] = None
        self._makemkv_thread: Optional[threading.Thread] = None

        # Batch execution state
        self._batch_thread: Optional[threading.Thread] = None
        self._runner: Optional[FFmpegRunner] = None
        self._mkv_runner: Optional[MakeMKVRunner] = None
        self._probe_cancel_event = threading.Event()
        self._stop_requested = False
        self._running = False
        self._finished = False
        self._interrupted = False
        self._stage_text = "待命中"

        self._jobs: List[JobItem] = []
        self._current_index = -1
        self._current_pass = 0
        self._current_duration = 0.0
        self._current_speed = 0.0
        self._current_file_percent = 0.0
        self._progress_offset = 0.0
        self._progress_span = 100.0
        self._success_count = 0
        self._failed_count = 0
        self._summary_text = ""
        self._concat_workspace: Optional[str] = None
        self._profiles_by_id: Dict[str, EncodingProfile] = {}

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    def append_log(self, message: str) -> None:
        """Append a timestamped line to the bounded in-memory log buffer."""
        timestamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{timestamp}] {message}"
        with self._lock:
            self._logs.append(line)
            self._log_version += 1

    def clear_logs(self) -> None:
        """Clear all accumulated log lines."""
        with self._lock:
            self._logs.clear()
            self._log_version += 1

    def get_logs(self) -> Tuple[int, List[str]]:
        """Return (log_version, list_of_log_lines)."""
        with self._lock:
            return self._log_version, list(self._logs)

    # ------------------------------------------------------------------
    # Startup / GPU Probe
    # ------------------------------------------------------------------
    def cleanup_stale_workspaces(self, makemkv_temp_dir: str = "") -> None:
        """Remove leftover temp concat and MakeMKV folders from crashed runs."""
        try:
            removed = cleanup_stale_concat_workspaces()
            if removed:
                self.append_log(f"已清理 {removed} 個舊的合併暫存資料夾。")
        except Exception as exc:
            self.append_log(f"清理舊暫存資料夾時發生錯誤: {exc}")
        try:
            removed_mkv = cleanup_stale_makemkv_workspaces()
            custom_dir = (makemkv_temp_dir or "").strip()
            if custom_dir:
                removed_mkv += cleanup_stale_makemkv_workspaces(base_dir=custom_dir)
            if removed_mkv:
                self.append_log(f"已清理 {removed_mkv} 個舊的 MakeMKV 暫存資料夾。")
        except Exception as exc:
            self.append_log(f"清理舊 MakeMKV 暫存資料夾時發生錯誤: {exc}")

    def start_makemkv_probe(self) -> None:
        """Detect the bundled MakeMKV CLI in a background thread."""
        with self._lock:
            if self._makemkv_probing:
                return
            self._makemkv_probing = True
            self._makemkv_error = None

        thread = threading.Thread(target=self._run_makemkv_probe, daemon=True)
        self._makemkv_thread = thread
        thread.start()

    def _run_makemkv_probe(self) -> None:
        try:
            available, exe_path, info = detect_makemkv()
        except Exception as exc:
            available, exe_path, info = False, None, f"偵測 MakeMKV 時發生錯誤：{exc}"

        with self._lock:
            self._makemkv_probing = False
            self._makemkv_available = bool(available)
            self._makemkv_path = exe_path or ""
            if available:
                self._makemkv_version = info or "已安裝"
                self._makemkv_error = None
                log_msg = f"已載入內建 MakeMKV：{self._makemkv_version}"
            else:
                self._makemkv_version = ""
                self._makemkv_error = info or "找不到內建 MakeMKV 元件。"
                log_msg = f"內建 MakeMKV 不可用（僅加密藍光需要）：{self._makemkv_error}"

        self.append_log(log_msg)

    def start_gpu_probe(self) -> None:
        """Probe NVENC encoders in a background thread."""
        with self._lock:
            if self._gpu_probing:
                return
            self._gpu_probing = True
            self._gpu_error = None

        self.append_log("正在偵測 NVIDIA NVENC 編碼器...")
        thread = threading.Thread(target=self._run_gpu_probe, daemon=True)
        self._gpu_thread = thread
        thread.start()

    def _run_gpu_probe(self) -> None:
        try:
            usable, error = detect_gpu_encoders()
        except Exception as exc:
            usable, error = [], f"GPU 偵測發生錯誤：{exc}"

        with self._lock:
            self._gpu_probing = False
            if usable:
                self._gpu_available = True
                self._usable_gpu_encoders = list(usable)
                self._gpu_error = None
            else:
                self._gpu_available = False
                self._usable_gpu_encoders = []
                self._gpu_error = error or "未偵測到可用的 NVENC 編碼器。"

        if usable:
            self.append_log(f"GPU 偵測完成，可用編碼器: {', '.join(usable)}")
        else:
            self.append_log(f"GPU 加速不可用，已改用 CPU。原因: {self._gpu_error}")

    # ------------------------------------------------------------------
    # Batch Execution
    # ------------------------------------------------------------------
    def start_batch(
        self,
        raw_paths: List[str],
        settings: ConversionSettings,
        overrides: Optional[List[FileOverride]] = None,
        bluray_specs: Optional[List[Dict]] = None,
        profiles: Optional[List[EncodingProfile]] = None,
    ) -> Optional[str]:
        """Validate inputs and start a background batch job.

        Returns an error string when startup is rejected, or None on success.
        """
        with self._lock:
            if self._running:
                return "目前已有轉檔任務正在進行中。"

        cleaned_items: List[Tuple[str, FileOverride, Dict]] = []
        for idx, path in enumerate(raw_paths):
            stripped = path.strip()
            if not stripped:
                continue
            ov = (
                copy.deepcopy(overrides[idx])
                if overrides and idx < len(overrides)
                else FileOverride()
            )
            spec = (
                dict(bluray_specs[idx])
                if bluray_specs and idx < len(bluray_specs) and bluray_specs[idx]
                else {}
            )
            cleaned_items.append((stripped, ov, spec))

        missing_paths: List[str] = []
        input_items: List[Tuple[str, FileOverride, Dict]] = []
        duplicate_paths: List[str] = []
        seen = set()
        for path, ov, spec in cleaned_items:
            is_mkv_job = spec.get("bluray_engine") == "makemkv"
            if not is_mkv_job and not os.path.exists(path):
                missing_paths.append(path)
                continue
            if is_mkv_job:
                key = f"mkv:{spec.get('bluray_source', path)}:{spec.get('bluray_title_id', 0)}"
            else:
                key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                duplicate_paths.append(path)
                continue
            seen.add(key)
            input_items.append((path, ov, spec))

        if not input_items:
            return "請選擇至少一個有效的輸入檔案或資料夾！"

        profiles_by_id: Dict[str, EncodingProfile] = {
            p.id: copy.deepcopy(p) for p in (profiles or [])
        }

        def _job_settings_and_copy(ov: FileOverride, spec: Dict) -> Tuple[ConversionSettings, bool, Optional[EncodingProfile]]:
            prof = profiles_by_id.get(ov.profile_id) if ov.profile_id else None
            eff_s, prof_copy = apply_profile_to_settings(settings, prof)
            is_mkv_direct = spec.get("bluray_engine") == "makemkv" and settings.makemkv_direct_mkv
            is_copy = bool(
                is_mkv_direct
                or (
                    spec.get("bluray_engine") != "makemkv"
                    and (ov.stream_copy or prof_copy or settings.is_ts_stream_copy())
                )
            )
            return eff_s, is_copy, prof

        # Validate bitrate/CFR settings for every job that will re-encode.
        for _, ov, spec in input_items:
            eff_s, is_copy, prof = _job_settings_and_copy(ov, spec)
            if not is_copy:
                validation_error = validate_bitrate_settings(eff_s)
                if validation_error:
                    label = f"「{prof.name}」：" if prof else ""
                    return f"{label}{validation_error}"

        jobs: List[JobItem] = []
        for i, (p, ov, spec) in enumerate(input_items):
            engine = str(spec.get("bluray_engine") or "")
            disp = str(spec.get("display_name") or os.path.basename(p) or p)
            eff_s, is_copy, prof = _job_settings_and_copy(ov, spec)
            summary = self._build_job_summary(
                eff_s, ov, bluray_engine=engine, force_stream_copy=is_copy and engine != "makemkv"
            )
            merge_paths = list(spec.get("merge_paths") or [])
            merge_overrides = [
                copy.deepcopy(m_ov) for m_ov in (spec.get("merge_overrides") or [])
            ]
            if len(merge_paths) >= 2:
                summary = f"合併 {len(merge_paths)} 段 · " + summary
            jobs.append(
                JobItem(
                    index=i + 1,
                    path=p,
                    display_name=disp,
                    override=ov,
                    settings_summary=summary,
                    bluray_source=str(spec.get("bluray_source") or ""),
                    bluray_engine=engine,
                    bluray_title_id=spec.get("bluray_title_id"),
                    bluray_size_bytes=int(spec.get("bluray_size_bytes") or 0),
                    profile_name=(prof.name if prof else ""),
                    profile_color=(prof.color if prof else ""),
                    merge_paths=merge_paths,
                    merge_overrides=merge_overrides,
                )
            )

        with self._lock:
            if self._running:
                return "目前已有轉檔任務正在進行中。"
            self._jobs = jobs
            self._profiles_by_id = profiles_by_id
            self._current_index = -1
            self._current_pass = 0
            self._current_duration = 0.0
            self._current_speed = 0.0
            self._current_file_percent = 0.0
            self._progress_offset = 0.0
            self._progress_span = 100.0
            self._success_count = 0
            self._failed_count = 0
            self._summary_text = ""
            self._running = True
            self._finished = False
            self._interrupted = False
            self._stop_requested = False
            self._stage_text = f"準備處理 {len(jobs)} 個項目..."
            self._probe_cancel_event = threading.Event()
            gpu_available = self._gpu_available

        self.append_log(f"準備處理 {len(jobs)} 個檔案...")
        for path in missing_paths:
            self.append_log(f"找不到檔案，已略過: {path}")
        for path in duplicate_paths:
            self.append_log(f"重複的輸入已略過: {path}")

        settings_copy = copy.deepcopy(settings)
        thread = threading.Thread(
            target=self._run_batch,
            args=(settings_copy, gpu_available),
            daemon=True,
        )
        self._batch_thread = thread
        thread.start()
        return None

    def _run_batch(self, settings: ConversionSettings, gpu_available: bool) -> None:
        is_ts_merge = settings.mode == "ts"

        for idx, job in enumerate(self._jobs):
            if self._is_stop_requested():
                break

            with self._lock:
                self._current_index = idx
                self._current_pass = 0
                self._current_speed = 0.0
                self._current_file_percent = 0.0
                self._progress_offset = 0.0
                self._progress_span = 100.0
                job.status = "probing"
                job.progress = 0.0
                self._stage_text = f"正在探測 ({idx + 1}/{len(self._jobs)}): {job.display_name}"

            job_profile = self._profiles_by_id.get(job.override.profile_id) if job.override.profile_id else None
            job_settings, prof_is_copy = apply_profile_to_settings(settings, job_profile)
            job_stream_copy = bool(job.override.stream_copy or prof_is_copy)

            if job.bluray_engine == "makemkv":
                self._run_makemkv_job(idx, job, job_settings, gpu_available)
                continue

            if len(job.merge_paths) >= 2:
                self._run_merge_job(idx, job, job_settings, job_stream_copy, gpu_available)
                continue

            # For mounted read-only ISO direct reads, place default output beside
            # the original ISO/folder instead of inside the mounted optical drive.
            output_base_dir: Optional[str] = None
            if job.bluray_engine == "direct" and job.bluray_source:
                if os.path.isfile(job.bluray_source):
                    output_base_dir = os.path.dirname(job.bluray_source)
                elif os.path.isdir(job.bluray_source):
                    output_base_dir = job.bluray_source

            try:
                output_path, path_notes = resolve_output_path(
                    job.path, job_settings, input_base_dir=output_base_dir
                )
                for note in path_notes:
                    self.append_log(note)
            except Exception as exc:
                msg = f"無法建立輸出路徑: {exc}"
                self.append_log(f"錯誤：{msg}")
                self._mark_job_failed(job, msg)
                continue

            job.output_path = output_path
            if os.path.normcase(os.path.abspath(job.path)) == os.path.normcase(
                os.path.abspath(output_path)
            ):
                msg = "輸入與輸出路徑相同"
                self.append_log(f"錯誤：{msg}，已跳過: {job.path}")
                self._mark_job_failed(job, msg)
                continue

            self.append_log(f"--- 開始處理: {job.display_name} ---")

            probe_logs: List[str] = []
            try:
                if is_ts_merge:
                    video_info, ts_files, error = get_ts_folder_info(
                        job.path,
                        log_callback=probe_logs.append,
                        cancel_callback=self._probe_cancel_event.is_set,
                    )
                else:
                    video_info, error = get_video_info(job.path)
                    ts_files = []
            except Exception as exc:
                video_info, ts_files, error = None, [], f"探測影片時發生錯誤：{exc}"

            for note in probe_logs:
                self.append_log(note)

            if self._is_stop_requested():
                self._mark_job_stopped(job)
                break

            if error or not video_info:
                msg = error or "無法取得影片資訊"
                self.append_log(f"錯誤: {msg}")
                self._mark_job_failed(job, msg)
                continue

            self.append_log(
                f"影片資訊: {video_info['width']}x{video_info['height']}, "
                f"時長: {video_info['duration']:.2f}秒, 編碼: {video_info['codec']}"
            )

            concat_file_path: Optional[str] = None
            if is_ts_merge:
                try:
                    self._concat_workspace = create_concat_workspace()
                    concat_file_path = build_concat_list_file(
                        job.path, ts_files, list_dir=self._concat_workspace
                    )
                except Exception as exc:
                    self._cleanup_concat_workspace()
                    msg = f"建立合併列表失敗: {exc}"
                    self.append_log(msg)
                    self._mark_job_failed(job, msg)
                    continue

            duration = float(video_info["duration"])
            effective_duration = compute_effective_duration(duration, job.override)
            with self._lock:
                job.duration = duration
                job.effective_duration = effective_duration
                job.width = int(video_info.get("width") or 0)
                job.height = int(video_info.get("height") or 0)
                job.codec = str(video_info.get("codec") or "")
                self._current_duration = effective_duration

            commands: List[List[str]] = []
            temp_sub_files: List[str] = []
            try:
                encode_offset = 0.0
                encode_span = 100.0
                if job_settings.is_ts_stream_copy():
                    if job.override.subtitle_path or job.override.trim_enabled:
                        self.append_log(
                            "提醒：TS 直接複製模式不套用外掛硬字幕燒錄與精準重編碼裁剪。"
                        )
                    cmd, notes = build_ts_stream_copy_command(
                        concat_file_path or "", output_path, video_info, job_settings
                    )
                    commands = [cmd]
                elif job_stream_copy and not is_ts_merge:
                    cmd, notes = build_stream_copy_command(
                        input_path=job.path,
                        output_path=output_path,
                        video_info=video_info,
                        settings=job_settings,
                        override=job.override,
                    )
                    commands = [cmd]
                else:
                    keep_intervals = None
                    if not is_ts_merge:
                        freeze_segs = job.override.freeze_segments
                        if freeze_segs is None and job_settings.remove_freeze:
                            with self._lock:
                                job.status = "analyzing"
                                job.progress = 0.0
                                self._stage_text = (
                                    f"分析凍結畫面 ({idx + 1}/{len(self._jobs)}): {job.display_name}"
                                )
                            self.append_log(
                                f"正在掃描凍結畫面 (noise={job_settings.freeze_noise:g}, min={job_settings.freeze_duration:g}s)..."
                            )

                            def _on_scan_progress(pct: float) -> None:
                                with self._lock:
                                    mapped = max(0.0, min(20.0, pct * 0.2))
                                    self._current_file_percent = mapped
                                    job.progress = mapped

                            detected, scan_err = detect_frozen_segments(
                                video_path=job.path,
                                noise=job_settings.freeze_noise,
                                min_duration=job_settings.freeze_duration,
                                total_duration=duration,
                                on_progress=_on_scan_progress,
                                cancel_event=self._probe_cancel_event,
                            )
                            if self._is_stop_requested():
                                self._mark_job_stopped(job)
                                break
                            if scan_err:
                                self.append_log(f"警告：凍結畫面掃描失敗（將正常轉檔）：{scan_err}")
                            else:
                                freeze_segs = detected
                                self.append_log(f"凍結畫面掃描完成，共偵測到 {len(detected)} 個區段。")
                            encode_offset = 20.0
                            encode_span = 80.0

                        if freeze_segs and any(s.remove for s in freeze_segs):
                            win_start = float(job.override.trim_start or 0.0) if job.override.trim_enabled else 0.0
                            win_end = job.override.trim_end if job.override.trim_enabled else None
                            candidate_keeps = compute_keep_intervals(
                                total_duration=duration,
                                freeze_segments=freeze_segs,
                                trim_start=win_start,
                                trim_end=win_end,
                                keep_margin=job_settings.freeze_keep_margin,
                            )
                            kept_dur = compute_kept_duration(candidate_keeps)
                            if not candidate_keeps:
                                self.append_log(
                                    "警告：扣除凍結區段後沒有剩餘畫面，已略過凍結畫面清理。"
                                )
                            elif kept_dur < effective_duration - 0.04:
                                keep_intervals = candidate_keeps
                                effective_duration = kept_dur
                                with self._lock:
                                    job.effective_duration = effective_duration
                                    self._current_duration = effective_duration
                                self.append_log(
                                    f"將剪除凍結畫面，預估輸出時長由 {duration:.2f}s 縮短為 {effective_duration:.2f}s。"
                                )
                            else:
                                self.append_log("未有需要剪除的有效凍結區段，將以正常模式轉檔。")

                    commands, notes = build_encode_commands(
                        input_path=job.path,
                        output_path=output_path,
                        video_info=video_info,
                        settings=job_settings,
                        is_ts_merge=is_ts_merge,
                        concat_file_path=concat_file_path,
                        gpu_available=gpu_available,
                        override=job.override,
                        temp_files_out=temp_sub_files,
                        keep_intervals=keep_intervals,
                    )
                for note in notes:
                    self.append_log(note)

                success, message = self._execute_commands(
                    job,
                    commands,
                    effective_duration,
                    output_path,
                    progress_offset=encode_offset,
                    progress_span=encode_span,
                )
            finally:
                self._cleanup_concat_workspace()
                if len(commands) == 2:
                    self._cleanup_pass_log_files(output_path)
                for tmp_file in temp_sub_files:
                    try:
                        if os.path.isfile(tmp_file):
                            os.remove(tmp_file)
                    except OSError:
                        pass

            if self._is_stop_requested():
                self._mark_job_stopped(job)
                break

            if success:
                with self._lock:
                    job.status = "success"
                    job.progress = 100.0
                    job.message = "完成"
                    self._success_count += 1
                self.append_log(f"--- 檔案 {job.display_name} 轉檔成功 ---")
            else:
                self._mark_job_failed(job, message)
                self.append_log(f"--- 檔案 {job.display_name} 轉檔失敗 ---\n{message}")

        self._finalize_batch()

    def _run_merge_job(
        self,
        idx: int,
        job: JobItem,
        settings: ConversionSettings,
        is_stream_copy: bool,
        gpu_available: bool,
    ) -> None:
        """Probe and merge multiple ordered videos into one output file."""
        input_paths = [p for p in job.merge_paths if p and os.path.isfile(p)]
        if len(input_paths) < 2:
            msg = "合併項目中的有效影片少於 2 個"
            self.append_log(f"錯誤：{msg}")
            self._mark_job_failed(job, msg)
            return

        overrides = (
            list(job.merge_overrides)
            if len(job.merge_overrides) == len(job.merge_paths)
            else [copy.deepcopy(job.override) for _ in input_paths]
        )
        # Re-align overrides to existing input_paths
        aligned_overrides: List[FileOverride] = []
        for raw_p, ov in zip(job.merge_paths, overrides):
            if raw_p and os.path.isfile(raw_p):
                aligned_overrides.append(ov)

        base_first = os.path.splitext(input_paths[0])[0]
        virtual_name = f"{base_first}_merged{settings.extension}"
        try:
            output_path, path_notes = resolve_output_path(
                virtual_name, settings, input_base_dir=os.path.dirname(input_paths[0])
            )
            for note in path_notes:
                self.append_log(note)
        except Exception as exc:
            msg = f"無法建立合併輸出路徑: {exc}"
            self.append_log(f"錯誤：{msg}")
            self._mark_job_failed(job, msg)
            return

        job.output_path = output_path
        self.append_log(f"--- 開始合併 ({len(input_paths)} 段): {job.display_name} ---")

        infos: List[Dict] = []
        total_duration = 0.0
        for p in input_paths:
            if self._is_stop_requested():
                self._mark_job_stopped(job)
                return
            info, err = get_video_info(p)
            if err or not info:
                msg = f"無法讀取合併片段資訊 ({os.path.basename(p)})：{err}"
                self.append_log(f"錯誤：{msg}")
                self._mark_job_failed(job, msg)
                return
            infos.append(info)
            total_duration += float(info.get("duration") or 0.0)

        commands: List[List[str]] = []
        temp_files: List[str] = []
        try:
            if is_stream_copy:
                self._concat_workspace = create_concat_workspace()
                concat_file = build_concat_list_from_paths(
                    input_paths, self._concat_workspace
                )
                fix_tl = any(
                    resolve_effective_override_flags(settings, ov)[0]
                    for ov in aligned_overrides
                )
                cmd, notes = build_merge_stream_copy_command(
                    concat_file, output_path, infos, settings, fix_timeline=fix_tl
                )
                commands = [cmd]
                effective_dur = total_duration
            else:
                commands, notes, effective_dur = build_merge_encode_commands(
                    input_paths=input_paths,
                    output_path=output_path,
                    infos=infos,
                    overrides=aligned_overrides,
                    settings=settings,
                    gpu_available=gpu_available,
                    temp_files_out=temp_files,
                )

            with self._lock:
                job.duration = total_duration
                job.effective_duration = effective_dur
                self._current_duration = effective_dur

            for note in notes:
                self.append_log(note)

            success, message = self._execute_commands(
                job, commands, effective_dur, output_path
            )
        finally:
            self._cleanup_concat_workspace()
            if len(commands) == 2:
                self._cleanup_pass_log_files(output_path)
            for tmp_file in temp_files:
                try:
                    if os.path.isfile(tmp_file):
                        os.remove(tmp_file)
                except OSError:
                    pass

        if self._is_stop_requested():
            self._mark_job_stopped(job)
            return
        if success:
            with self._lock:
                job.status = "success"
                job.progress = 100.0
                job.message = "完成（合併輸出）"
                self._success_count += 1
            self.append_log(f"--- 合併任務 {job.display_name} 成功 ---")
        else:
            self._mark_job_failed(job, message)
            self.append_log(f"--- 合併任務 {job.display_name} 失敗 ---\n{message}")

    def _resolve_makemkv_output_path(
        self, job: JobItem, settings: ConversionSettings
    ) -> Tuple[str, List[str]]:
        notes: List[str] = []
        raw_name = os.path.splitext(job.display_name)[0]
        safe_name = re.sub(r'[<>:"/\\|?*]+', "_", raw_name).strip(" .") or f"title_{job.bluray_title_id or 0}"
        direct_mkv = bool(settings.makemkv_direct_mkv)
        ext = ".mkv" if direct_mkv else settings.extension

        manual_dir = (settings.output_folder or "").strip()
        if manual_dir:
            out_dir = manual_dir
        elif job.bluray_source.startswith("iso:"):
            iso_path = job.bluray_source[4:]
            res_str = (
                "original"
                if settings.keep_res or direct_mkv
                else f"{settings.target_side}p"
            )
            out_dir = os.path.join(os.path.dirname(iso_path), res_str)
        elif job.bluray_source.startswith("file:"):
            src_dir = job.bluray_source[5:]
            res_str = (
                "original"
                if settings.keep_res or direct_mkv
                else f"{settings.target_side}p"
            )
            out_dir = os.path.join(src_dir, res_str)
        else:
            out_dir = os.path.join(os.path.expanduser("~"), "Videos", "VideoConverter")

        os.makedirs(out_dir, exist_ok=True)
        candidate = os.path.join(out_dir, f"{safe_name}{ext}")
        if manual_dir or settings.no_overwrite:
            unique = make_unique_output_path(candidate)
            if unique != candidate:
                notes.append(f"輸出檔已存在，自動改名為: {os.path.basename(unique)}")
            return unique, notes
        return candidate, notes

    def _run_makemkv_job(
        self,
        idx: int,
        job: JobItem,
        settings: ConversionSettings,
        gpu_available: bool,
    ) -> None:
        with self._lock:
            mkv_exe = self._makemkv_path
        if not mkv_exe or not os.path.isfile(mkv_exe):
            msg = "找不到內建 MakeMKV 元件，無法處理加密藍光。"
            self.append_log(f"錯誤：{msg}")
            self._mark_job_failed(job, msg)
            return

        try:
            output_path, path_notes = self._resolve_makemkv_output_path(job, settings)
            for note in path_notes:
                self.append_log(note)
        except Exception as exc:
            msg = f"無法建立輸出路徑: {exc}"
            self.append_log(f"錯誤：{msg}")
            self._mark_job_failed(job, msg)
            return

        direct_mkv = bool(settings.makemkv_direct_mkv)
        job.output_path = output_path
        mode_label = "MakeMKV 直接輸出 MKV" if direct_mkv else "MakeMKV"
        self.append_log(f"--- 開始處理 ({mode_label}): {job.display_name} ---")

        workspace: Optional[str] = None
        temp_sub_files: List[str] = []
        commands: List[List[str]] = []
        try:
            workspace = create_makemkv_workspace(settings.makemkv_temp_dir)
            if job.bluray_size_bytes > 0:
                try:
                    free_bytes = shutil.disk_usage(workspace).free
                    needed = 1.05 if direct_mkv else 1.1
                    if free_bytes < job.bluray_size_bytes * needed:
                        free_gb = free_bytes / (1024 ** 3)
                        need_gb = job.bluray_size_bytes / (1024 ** 3)
                        self.append_log(
                            f"警告：暫存磁碟可用空間偏低（剩餘 {free_gb:.1f} GB，預估需 {need_gb:.1f} GB）。"
                        )
                except OSError:
                    pass

            with self._lock:
                job.status = "ripping"
                job.progress = 0.0
                if direct_mkv:
                    self._stage_text = (
                        f"MakeMKV 解封裝並直接輸出 MKV ({idx + 1}/{len(self._jobs)}): {job.display_name}"
                    )
                else:
                    self._stage_text = (
                        f"階段 1/2 MakeMKV 解封裝 ({idx + 1}/{len(self._jobs)}): {job.display_name}"
                    )

            def _on_rip_progress(pct: float) -> None:
                with self._lock:
                    if direct_mkv:
                        mapped = max(0.0, min(100.0, pct))
                    else:
                        mapped = max(0.0, min(50.0, pct * 0.5))
                    self._current_file_percent = mapped
                    job.progress = mapped

            mkv_runner = MakeMKVRunner(
                exe_path=mkv_exe,
                source=job.bluray_source,
                title_id=int(job.bluray_title_id or 0),
                output_dir=workspace,
                on_progress=_on_rip_progress,
                on_log=self.append_log,
            )
            with self._lock:
                self._mkv_runner = mkv_runner

            ok, extracted_mkv, rip_msg = mkv_runner.run()
            with self._lock:
                self._mkv_runner = None

            if self._is_stop_requested():
                self._mark_job_stopped(job)
                return

            if not ok or not extracted_mkv:
                self._mark_job_failed(job, rip_msg)
                self.append_log(f"--- 檔案 {job.display_name} 解封裝失敗 ---\n{rip_msg}")
                return

            self.append_log(f"MakeMKV 解封裝完成：{os.path.basename(extracted_mkv)}")
            video_info, err = get_video_info(extracted_mkv)
            if err or not video_info:
                msg = err or "無法讀取解封裝後的 MKV 資訊"
                self._mark_job_failed(job, msg)
                self.append_log(f"錯誤: {msg}")
                return

            duration = float(video_info["duration"])
            effective_duration = compute_effective_duration(duration, job.override)
            with self._lock:
                job.duration = duration
                job.effective_duration = effective_duration
                job.width = int(video_info.get("width") or 0)
                job.height = int(video_info.get("height") or 0)
                job.codec = str(video_info.get("codec") or "")
                self._current_duration = effective_duration
                if not direct_mkv:
                    self._stage_text = (
                        f"階段 2/2 FFmpeg 轉檔 ({idx + 1}/{len(self._jobs)}): {job.display_name}"
                    )

            if direct_mkv:
                self._finish_makemkv_direct_output(job, extracted_mkv, output_path)
                return

            commands, notes = build_encode_commands(
                input_path=extracted_mkv,
                output_path=output_path,
                video_info=video_info,
                settings=settings,
                is_ts_merge=False,
                concat_file_path=None,
                gpu_available=gpu_available,
                override=job.override,
                temp_files_out=temp_sub_files,
            )
            for note in notes:
                self.append_log(note)

            success, message = self._execute_commands(
                job,
                commands,
                effective_duration,
                output_path,
                progress_offset=50.0,
                progress_span=50.0,
            )
            if self._is_stop_requested():
                self._mark_job_stopped(job)
                return
            if success:
                with self._lock:
                    job.status = "success"
                    job.progress = 100.0
                    job.message = "完成"
                    self._success_count += 1
                self.append_log(f"--- 檔案 {job.display_name} 轉檔成功 ---")
            else:
                self._mark_job_failed(job, message)
                self.append_log(f"--- 檔案 {job.display_name} 轉檔失敗 ---\n{message}")
        finally:
            if len(commands) == 2:
                self._cleanup_pass_log_files(output_path)
            for tmp_file in temp_sub_files:
                try:
                    if os.path.isfile(tmp_file):
                        os.remove(tmp_file)
                except OSError:
                    pass
            remove_makemkv_workspace(workspace)

    def _finish_makemkv_direct_output(
        self, job: JobItem, extracted_mkv: str, output_path: str
    ) -> None:
        """Move MakeMKV's extracted MKV to the final output without re-encoding."""
        if self._is_stop_requested():
            self._mark_job_stopped(job)
            return
        self.append_log(f"正在輸出 MKV（不二次轉檔）：{output_path}")
        part_path = f"{output_path}.part"
        try:
            # Prefer atomic replace on the same filesystem so an existing target
            # is never deleted before the replacement succeeds.
            try:
                os.replace(extracted_mkv, output_path)
            except OSError as replace_exc:
                if replace_exc.errno != errno.EXDEV:
                    raise
                # Cross-drive fallback: copy in interruptible chunks to a sibling
                # temp file, then atomically replace the destination.
                chunk_size = 4 * 1024 * 1024
                with open(extracted_mkv, "rb") as src, open(part_path, "wb") as dst:
                    while True:
                        if self._is_stop_requested():
                            raise InterruptedError("使用者手動中止轉檔。")
                        chunk = src.read(chunk_size)
                        if not chunk:
                            break
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if self._is_stop_requested():
                    raise InterruptedError("使用者手動中止轉檔。")
                os.replace(part_path, output_path)
        except InterruptedError:
            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except OSError:
                pass
            self._mark_job_stopped(job)
            return
        except OSError as exc:
            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except OSError:
                pass
            msg = f"輸出 MKV 失敗：{exc}"
            self._mark_job_failed(job, msg)
            self.append_log(f"--- 檔案 {job.display_name} 輸出失敗 ---\n{msg}")
            return
        if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
            msg = "輸出 MKV 檔案不存在或為空"
            self._mark_job_failed(job, msg)
            self.append_log(f"--- 檔案 {job.display_name} 輸出失敗 ---\n{msg}")
            return
        with self._lock:
            job.status = "success"
            job.progress = 100.0
            job.message = "完成（直接輸出 MKV）"
            self._current_file_percent = 100.0
            self._success_count += 1
        self.append_log(f"--- 檔案 {job.display_name} 直接輸出 MKV 成功 ---")

    def _execute_commands(
        self,
        job: JobItem,
        commands: List[List[str]],
        duration: float,
        output_path: str,
        progress_offset: float = 0.0,
        progress_span: float = 100.0,
    ) -> Tuple[bool, str]:
        is_twopass = len(commands) == 2
        for pass_idx, cmd in enumerate(commands, start=1):
            if self._is_stop_requested():
                return False, "使用者手動中止轉檔。"

            with self._lock:
                self._current_pass = pass_idx if is_twopass else 0
                self._progress_offset = progress_offset
                self._progress_span = progress_span
                if is_twopass:
                    job.status = "pass1" if pass_idx == 1 else "pass2"
                    self._stage_text = (
                        f"正在執行 Pass {pass_idx}/2 ({self._current_index + 1}/{len(self._jobs)}): {job.display_name}"
                    )
                else:
                    job.status = "running"
                    self._stage_text = (
                        f"正在轉檔 ({self._current_index + 1}/{len(self._jobs)}): {job.display_name}"
                    )

            if is_twopass and pass_idx == 2:
                self.append_log("--- 第一階段完成，開始第二階段編碼 ---")
            elif is_twopass and pass_idx == 1:
                self.append_log("--- 開始第一階段編碼 ---")

            expected = None if (is_twopass and pass_idx == 1) else output_path

            def _on_progress(pct: float, _is_2p: bool = is_twopass, _p: int = pass_idx) -> None:
                with self._lock:
                    if _is_2p:
                        local = (pct / 2.0) if _p == 1 else (50.0 + pct / 2.0)
                    else:
                        local = float(pct)
                    mapped = progress_offset + (local / 100.0) * progress_span
                    self._current_file_percent = max(0.0, min(100.0, mapped))
                    job.progress = self._current_file_percent

            def _on_speed(spd: float) -> None:
                with self._lock:
                    self._current_speed = spd

            runner = FFmpegRunner(
                command=cmd,
                duration=duration,
                expected_output=expected,
                on_progress=_on_progress,
                on_speed=_on_speed,
                on_log=self.append_log,
            )
            with self._lock:
                self._runner = runner

            success, message = runner.run()
            with self._lock:
                self._runner = None

            if not success:
                return False, message

        return True, "轉檔成功完成！"

    def _mark_job_failed(self, job: JobItem, message: str) -> None:
        with self._lock:
            job.status = "failed"
            job.message = message.splitlines()[0] if message else "失敗"
            self._failed_count += 1

    def _mark_job_stopped(self, job: JobItem) -> None:
        with self._lock:
            job.status = "stopped"
            job.message = "使用者手動中止轉檔。"

    def reset_for_new_batch(self) -> None:
        """Reset finished batch state so the wizard can start another batch."""
        with self._lock:
            if self._running:
                return
            self._jobs = []
            self._current_index = -1
            self._current_pass = 0
            self._current_duration = 0.0
            self._current_speed = 0.0
            self._current_file_percent = 0.0
            self._progress_offset = 0.0
            self._progress_span = 100.0
            self._success_count = 0
            self._failed_count = 0
            self._finished = False
            self._interrupted = False
            self._stop_requested = False
            self._summary_text = ""
            self._stage_text = "待命中"

    def _finalize_batch(self) -> None:
        self._cleanup_concat_workspace()
        with self._lock:
            interrupted = self._stop_requested
            self._running = False
            self._finished = True
            self._interrupted = interrupted
            self._current_pass = 0
            self._current_speed = 0.0
            if interrupted:
                self._stage_text = (
                    f"批次已停止！成功 {self._success_count} 個，失敗 {self._failed_count} 個。"
                )
                self._summary_text = (
                    f"批次轉檔已停止！成功 {self._success_count} 個，失敗 {self._failed_count} 個。"
                )
            else:
                self._stage_text = f"批次處理完成！總計 {len(self._jobs)} 個檔案。"
                self._summary_text = (
                    f"批次轉檔完成！成功 {self._success_count} 個，失敗 {self._failed_count} 個。"
                )
        if interrupted:
            self.append_log("--- 批次已由使用者停止 ---")
        else:
            self.append_log("--- 所有檔案處理完畢 ---")

    def request_stop(self) -> None:
        """Signal the active probe, MakeMKV runner, or FFmpeg runner to stop safely."""
        with self._lock:
            if not self._running:
                return
            self._stop_requested = True
            runner = self._runner
            mkv_runner = self._mkv_runner
            cancel_event = self._probe_cancel_event
        self.append_log("正在停止轉檔...")
        cancel_event.set()
        if mkv_runner:
            mkv_runner.stop()
        if runner:
            runner.stop()

    def shutdown(self) -> None:
        """Stop active work, clean up temp folders, and dismount owned ISOs on exit."""
        self.request_stop()
        if self._batch_thread and self._batch_thread.is_alive():
            self._batch_thread.join(timeout=5)
        self._cleanup_concat_workspace()
        self.iso_mounts.dismount_all()

    def _is_stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    def _cleanup_concat_workspace(self) -> None:
        with self._lock:
            workspace = self._concat_workspace
            self._concat_workspace = None
        if workspace:
            try:
                remove_concat_workspace(workspace)
            except Exception as exc:
                self.append_log(f"警告：清理合併暫存資料夾失敗: {exc}")

    def _cleanup_pass_log_files(self, output_path: str) -> None:
        prefix = os.path.splitext(output_path)[0] + "_ffmpeg2pass"
        for log_path in glob.glob(f"{glob.escape(prefix)}*"):
            try:
                os.remove(log_path)
            except OSError:
                pass

    def _build_job_summary(
        self,
        settings: ConversionSettings,
        ov: FileOverride,
        bluray_engine: str = "",
        force_stream_copy: bool = False,
    ) -> str:
        """Build a compact human-readable settings summary for one queue card."""
        fix_timeline, force_cfr, cfr_fps, optimize_seek = resolve_effective_override_flags(
            settings, ov
        )
        if settings.is_ts_stream_copy() and not bluray_engine:
            suffix = " · 整理時間軸" if fix_timeline else ""
            return f"TS 直接複製 · {settings.extension}{suffix}"
        if bluray_engine == "makemkv" and settings.makemkv_direct_mkv:
            return "MakeMKV · 直接輸出 MKV（不二次轉檔）"
        if (ov.stream_copy or force_stream_copy) and bluray_engine != "makemkv":
            parts = []
            if bluray_engine == "direct":
                parts.append("ISO直讀")
            parts.append("免重編碼")
            parts.append(settings.extension)
            if fix_timeline:
                parts.append("整理時間軸")
            if ov.subtitle_path and ov.subtitle_mode == "soft":
                parts.append("外掛軟字幕")
            if ov.trim_enabled:
                end_str = f"{ov.trim_end:.1f}s" if ov.trim_end is not None else "結尾"
                parts.append(f"裁剪 {ov.trim_start:.1f}s→{end_str}")
            return " · ".join(parts)

        parts: List[str] = []
        if bluray_engine == "makemkv":
            parts.append("MakeMKV")
        elif bluray_engine == "direct":
            parts.append("ISO直讀")
        use_gpu = bool(settings.use_gpu and self._gpu_available)
        if use_gpu:
            parts.append(settings.gpu_encoder)
            parts.append(settings.encoder_preset(True))
        else:
            parts.append("libx264")
            parts.append(settings.encoder_preset(False))

        if settings.pass_mode == "twopass":
            parts.append(f"2-Pass {settings.bitrate_2pass}" if not use_gpu else f"VBR {settings.bitrate_2pass}")
        elif settings.rate_mode == "crf":
            label = "CQ" if use_gpu else "CRF"
            parts.append(f"{label} {settings.crf}")
        else:
            parts.append(f"VBR {settings.vbr_target}")

        parts.append("原解析度" if settings.keep_res else f"{settings.target_side}p")
        parts.append(settings.extension)

        if fix_timeline:
            parts.append("整理時間軸")
        if force_cfr:
            fps_tag = f"CFR {cfr_fps}" if cfr_fps else "CFR"
            parts.append(fps_tag)
        if optimize_seek:
            parts.append(f"短GOP {settings.gop_seconds:g}s")
        if ov.freeze_segments is not None:
            rm_count = count_active_freeze_segments(
                ov, keep_margin=settings.freeze_keep_margin
            )
            if rm_count:
                parts.append(f"剪除凍結 {rm_count} 段")
        elif settings.remove_freeze:
            parts.append("自動清理凍結")

        if ov.subtitle_path:
            parts.append("硬字幕" if ov.subtitle_mode == "hard" else "外掛軟字幕")
        elif ov.subtitle_mode == "hard" and ov.burn_embedded_index is not None:
            parts.append(f"硬燒#{ov.burn_embedded_index}")
        elif ov.selected_embedded_indices == []:
            parts.append("無字幕")

        if ov.trim_enabled:
            end_str = f"{ov.trim_end:.1f}s" if ov.trim_end is not None else "結尾"
            parts.append(f"裁剪 {ov.trim_start:.1f}s→{end_str}")

        return " · ".join(parts)

    def get_snapshot(self) -> BatchSnapshot:
        """Return a thread-safe snapshot of current probe, queue, and progress state."""
        with self._lock:
            total = len(self._jobs)
            if total == 0:
                overall = 0.0
            elif self._finished and not self._interrupted:
                overall = 100.0
            else:
                done_sum = sum(
                    100.0 if j.status in ("success", "failed") else float(j.progress)
                    for j in self._jobs
                )
                overall = max(0.0, min(100.0, done_sum / total))

            cur_name = ""
            if 0 <= self._current_index < total:
                cur_name = self._jobs[self._current_index].display_name

            eta_text = "—"
            if (
                self._running
                and self._current_speed > 0.01
                and self._current_duration > 0
            ):
                # Map overall job progress back into the active FFmpeg stage (0..100).
                if self._progress_span > 0:
                    local_pct = max(
                        0.0,
                        min(
                            100.0,
                            ((self._current_file_percent - self._progress_offset) / self._progress_span)
                            * 100.0,
                        ),
                    )
                else:
                    local_pct = self._current_file_percent
                if self._current_pass == 1:
                    remaining_frac = max(0.0, 1.0 - (local_pct / 50.0))
                    eta_sec = (self._current_duration * remaining_frac) / self._current_speed
                    # Rough estimate includes pass 2 as well.
                    eta_sec += self._current_duration / self._current_speed
                elif self._current_pass == 2:
                    remaining_frac = max(0.0, (100.0 - local_pct) / 50.0)
                    eta_sec = (self._current_duration * remaining_frac) / self._current_speed
                else:
                    remaining_frac = max(0.0, 1.0 - (local_pct / 100.0))
                    eta_sec = (self._current_duration * remaining_frac) / self._current_speed
                eta_text = format_seconds(eta_sec)
            elif self._finished and not self._interrupted:
                eta_text = "00:00"

            return BatchSnapshot(
                gpu_probing=self._gpu_probing,
                gpu_available=self._gpu_available,
                usable_gpu_encoders=list(self._usable_gpu_encoders),
                gpu_error=self._gpu_error,
                makemkv_probing=self._makemkv_probing,
                makemkv_available=self._makemkv_available,
                makemkv_version=self._makemkv_version,
                makemkv_path=self._makemkv_path,
                makemkv_error=self._makemkv_error,
                running=self._running,
                finished=self._finished,
                interrupted=self._interrupted,
                stop_requested=self._stop_requested,
                stage_text=self._stage_text,
                total_files=total,
                success_count=self._success_count,
                failed_count=self._failed_count,
                overall_percent=overall,
                current_file_percent=self._current_file_percent,
                current_file_name=cur_name,
                current_pass=self._current_pass,
                current_speed=self._current_speed,
                eta_text=eta_text,
                jobs=[copy.copy(j) for j in self._jobs],
                log_version=self._log_version,
                summary_text=self._summary_text,
            )
