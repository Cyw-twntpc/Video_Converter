"""NiceGUI 4-step wizard: sources/thresholds -> auto diagnostics -> drag-and-drop encoding cards -> confirm/progress."""

import html
import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Set

from nicegui import run, ui

from core.batch_manager import BatchManager
from core.diagnostics import (
    DiagnosticReport,
    apply_freeze_result_to_report,
    apply_report_to_override,
    diagnose_file_quick,
    needs_reencode_reasons,
    recommend_default_profile_id,
)
from core.ffmpeg_builder import (
    apply_profile_to_settings,
    compute_effective_duration,
    container_compatibility_warning,
    validate_bitrate_settings,
)
from core.freeze import count_active_freeze_segments, detect_frozen_segments
from core.iso_mount import inspect_bdmv_root
from core.makemkv import (
    format_makemkv_source,
    list_optical_drives,
    scan_makemkv_titles,
)
from core.models import (
    OUTPUT_EXTENSIONS,
    ConversionSettings,
    EncodingProfile,
    FileOverride,
    JobItem,
    default_encoding_profiles,
)
from core.preview import PreviewRegistry, format_timecode
from core.settings import load_profiles, load_settings, save_settings
from ui.freeze_dialog import open_freeze_dialog
from ui.info_dialog import open_info_dialog
from ui.native_dialogs import (
    pick_folder,
    pick_iso_file,
    pick_save_log_path,
    pick_video_files,
)
from ui.profile_board import format_profile_summary, render_profile_board
from ui.subtitle_dialog import open_subtitle_dialog
from ui.theme import apply_light_theme
from ui.trim_dialog import open_trim_dialog
from utils.ffmpeg import get_ts_folder_info, get_video_info

STATUS_BADGE_MAP: Dict[str, tuple] = {
    "pending": ("等待中", "bg-slate-100 text-slate-600"),
    "probing": ("探測中", "bg-amber-50 text-amber-700 border border-amber-200"),
    "analyzing": ("分析凍結中", "bg-violet-50 text-violet-700 border border-violet-200"),
    "ripping": ("解封裝中", "bg-cyan-50 text-cyan-700 border border-cyan-200"),
    "pass1": ("Pass 1/2", "bg-blue-50 text-blue-700 border border-blue-200"),
    "pass2": ("Pass 2/2", "bg-indigo-50 text-indigo-700 border border-indigo-200"),
    "running": ("轉檔中", "bg-blue-50 text-blue-700 border border-blue-200"),
    "success": ("完成", "bg-emerald-50 text-emerald-700 border border-emerald-200"),
    "failed": ("失敗", "bg-rose-50 text-rose-700 border border-rose-200"),
    "stopped": ("已停止", "bg-rose-50 text-rose-700 border border-rose-200"),
}

STEP_LABELS = [
    (1, "來源與基礎設定"),
    (2, "診斷與影片細節"),
    (3, "編碼分組（拖曳）"),
    (4, "確認與進度"),
]

CUSTOM_PROFILE_COLORS = ["#0891b2", "#db2777", "#65a30d", "#ea580c", "#4f46e5"]

LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="38" height="38">'
    '<defs><linearGradient id="vcHdrGrad" x1="0%" y1="0%" x2="100%" y2="100%">'
    '<stop offset="0%" stop-color="#3b82f6"/><stop offset="100%" stop-color="#1d4ed8"/>'
    "</linearGradient></defs>"
    '<rect x="2" y="2" width="60" height="60" rx="15" fill="url(#vcHdrGrad)"/>'
    '<rect x="11" y="13" width="42" height="38" rx="7" fill="none" stroke="#ffffff" stroke-opacity="0.35" stroke-width="2.5"/>'
    '<path d="M40 18h6v6M24 46h-6v-6" fill="none" stroke="#bfdbfe" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M26 22l18 10-18 10V22z" fill="#ffffff"/>'
    "</svg>"
)


def _format_bytes_short(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TB"


def _finding_badge_cls(severity: str) -> str:
    if severity == "fix":
        return "bg-amber-50 text-amber-800 border border-amber-200"
    if severity == "ok":
        return "bg-emerald-50 text-emerald-700 border border-emerald-200"
    if severity == "warn":
        return "bg-rose-50 text-rose-700 border border-rose-200"
    return "bg-blue-50 text-blue-700 border border-blue-200"


@dataclass
class DraftEntry:
    """Represents one probed file/folder/Blu-ray title entry during wizard steps 1–3."""

    path: str
    display_name: str
    duration: float = 0.0
    width: int = 0
    height: int = 0
    codec: str = ""
    pix_fmt: str = ""
    avg_fps: float = 0.0
    file_size: int = 0
    audio_summary: str = ""
    error: str = ""
    subtitle_streams: List[Dict] = field(default_factory=list)
    override: FileOverride = field(default_factory=FileOverride)
    selected: bool = True
    bluray_engine: str = ""  # "" | "makemkv" | "direct"
    bluray_source: str = ""
    bluray_title_id: Optional[int] = None
    bluray_size_bytes: int = 0
    bluray_chapters: int = 0
    # Diagnostics state for Step 2 & Step 3 auto-assignment
    diag_phase: str = "idle"  # idle | quick | freeze | done
    diag_report: Optional[DiagnosticReport] = None
    diag_error: str = ""
    freeze_scan_pct: float = 0.0
    auto_profile_reason: str = ""


class VideoConverterApp:
    """Encapsulates the redesigned 4-step wizard UI bound to BatchManager."""

    def __init__(self, manager: BatchManager, preview_registry: PreviewRegistry) -> None:
        self.manager = manager
        self.preview_registry = preview_registry
        self.settings: ConversionSettings = load_settings()
        self.profiles: List[EncodingProfile] = load_profiles()
        self._expanded_profiles: Set[str] = set()
        # Advance custom id counter beyond any persisted custom_<n> cards.
        max_custom = 0
        for _p in self.profiles:
            if _p.id.startswith("custom_"):
                try:
                    max_custom = max(max_custom, int(_p.id.split("_", 1)[1]))
                except ValueError:
                    pass
        self._custom_profile_counter = max_custom + 1
        self._gpu_applied_once = False
        self._gpu_available_ui = False
        self._usable_gpu_encoders_ui: List[str] = []
        self._last_log_version = -1
        self._last_finished_notified = False
        self._cached_logs: List[str] = []
        self._queue_row_refs: Dict[int, dict] = {}
        self._queue_row_keys: List[int] = []
        self._last_title = ""
        self._last_converting_flag = False

        # Wizard & background diagnostics state
        self.current_step = 1
        self.max_unlocked_step = 1
        self.draft_entries: List[DraftEntry] = []
        self._probing_draft = False
        self._diag_lock = threading.Lock()
        self._diag_quick_queue: List[DraftEntry] = []
        self._diag_freeze_queue: List[DraftEntry] = []
        self._diag_running = False
        self._diag_dirty = False
        self._diag_profile_dirty = False
        self._diag_cancel_event = threading.Event()
        self._diag_status_text = ""
        self._step3_selected_indices: Set[int] = set()
        self._merge_group_counter = 1

        # Header & log dialog refs
        self.gpu_badge = None
        self.gpu_badge_dot = None
        self.gpu_badge_text = None
        self.gpu_retry_btn = None
        self.status_pill = None
        self.log_dialog = None
        self.log_filter_input = None
        self.auto_scroll_cb = None
        self.log_pre = None

        # Stepper & step panels
        self.step_buttons: Dict[int, ui.button] = {}
        self.step_panels: Dict[int, ui.element] = {}

        # Step 1 widgets (sources + output + diagnosis thresholds)
        self.mode_toggle = None
        self.ts_copy_row = None
        self.ts_copy_cb = None
        self.bluray_panel = None
        self.makemkv_status_label = None
        self.makemkv_retry_btn = None
        self.bluray_engine_select = None
        self.makemkv_minlen_input = None
        self.makemkv_temp_input = None
        self.browse_iso_btn = None
        self.browse_bdmv_btn = None
        self.scan_disc_btn = None
        self.input_label = None
        self.browse_btn = None
        self.clear_input_btn = None
        self.input_paths_area = None
        self.output_folder_input = None
        self.extension_select = None
        self.no_overwrite_cb = None
        self.keep_subtitles_cb = None
        self.avi_warning_banner = None
        self.gop_warn_input = None
        self.gop_seconds_input = None
        self.freeze_noise_input = None
        self.freeze_duration_input = None
        self.freeze_keep_margin_input = None
        self.step1_next_btn = None

        # Step 2 widgets (details & auto diagnosis; NO thumbnails)
        self.step2_summary_label = None
        self.step2_status_label = None
        self.step2_stop_diag_btn = None
        self.step2_rediag_btn = None
        self.file_list_container = None
        self.step2_next_btn = None

        # Step 3 widgets (Scratch-style drag-and-drop encoding cards)
        self.makemkv_direct_row = None
        self.makemkv_direct_cb = None
        self.step3_selection_bar = None
        self.step3_selection_label = None
        self.profile_board_container = None

        # Step 4 widgets
        self.confirm_card = None
        self.confirm_summary_container = None
        self.start_btn = None
        self.progress_card = None
        self.stage_label = None
        self.speed_label = None
        self.eta_label = None
        self.overall_text_label = None
        self.overall_topline_fill = None
        self.current_pct_label = None
        self.current_progress_fill = None
        self.current_file_label = None
        self.stop_btn = None
        self.new_batch_btn = None
        self.stat_ok_label = None
        self.stat_fail_label = None
        self.queue_header_label = None
        self.queue_container = None

    def build(self) -> None:
        """Render the complete 4-step wizard interface."""
        apply_light_theme()
        self._build_log_dialog()

        # Receive HTML5 drag-and-drop events from Step 3 profile cards
        ui.on("vc_profile_drop", self._on_profile_drop_event)

        with ui.column().classes("w-full max-w-[1440px] mx-auto px-4 sm:px-6 py-5 gap-4"):
            self._build_header()
            self._build_stepper()

            with ui.element("div").classes("vc-card w-full p-5 bg-white"):
                self.step_panels[1] = ui.column().classes("w-full gap-4")
                with self.step_panels[1]:
                    self._build_step1()

                self.step_panels[2] = ui.column().classes("w-full gap-4")
                with self.step_panels[2]:
                    self._build_step2()

                self.step_panels[3] = ui.column().classes("w-full gap-4")
                with self.step_panels[3]:
                    self._build_step3()

                self.step_panels[4] = ui.column().classes("w-full gap-4")
                with self.step_panels[4]:
                    self._build_step4()

        self._sync_step1_state()
        self._show_step(1)
        ui.run_javascript(
            """
            if (!window.__vc_beforeunload_bound) {
                window.__vc_beforeunload_bound = true;
                window.__vc_converting = false;
                window.addEventListener('beforeunload', (e) => {
                    if (window.__vc_converting) {
                        e.preventDefault();
                        e.returnValue = '目前仍有轉檔任務進行中，關閉頁面將會終止背景轉檔程序。';
                        return e.returnValue;
                    }
                });
            }
            """
        )
        ui.timer(0.2, self._refresh_from_manager)

    # ------------------------------------------------------------------
    # Header, Stepper, Log Dialog
    # ------------------------------------------------------------------
    def _build_header(self) -> None:
        with ui.element("div").classes(
            "vc-card w-full px-5 py-3.5 flex flex-wrap items-center justify-between gap-3"
        ):
            with ui.row().classes("items-center gap-3 no-wrap"):
                ui.html(LOGO_SVG, sanitize=False).classes("w-[38px] h-[38px] shrink-0")
                with ui.column().classes("gap-0"):
                    ui.label("GPU 影片縮放轉檔工具").classes(
                        "text-base font-semibold text-slate-900 leading-tight"
                    )
                    ui.label("智慧診斷 · 積木拖曳編碼分組 · 字幕與凍結清理").classes(
                        "text-xs text-slate-500"
                    )

            with ui.row().classes("items-center gap-2 flex-wrap"):
                with ui.element("div").classes(
                    "inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                    "bg-amber-50 text-amber-700 border border-amber-200 font-medium"
                ) as self.gpu_badge:
                    self.gpu_badge_dot = ui.element("span").classes(
                        "w-2 h-2 rounded-full bg-amber-500"
                    )
                    self.gpu_badge_text = ui.label("NVENC 偵測中...")

                self.gpu_retry_btn = ui.button(
                    "重新偵測 GPU", on_click=self._on_retry_gpu
                ).props("outline dense no-caps").classes(
                    "text-xs px-2.5 text-slate-700 border-slate-300"
                )

                self.status_pill = ui.label("待命").classes(
                    "text-xs px-2.5 py-1 rounded-full bg-slate-100 text-slate-600 "
                    "border border-slate-200 font-medium"
                )

                ui.button(
                    "執行日誌", icon="article", on_click=self._open_log_dialog
                ).props("outline dense no-caps").classes(
                    "text-xs px-2.5 text-slate-700 border-slate-300"
                )

    def _build_stepper(self) -> None:
        with ui.element("div").classes(
            "vc-card w-full px-4 py-2.5 flex items-center justify-between gap-2 overflow-x-auto"
        ):
            for idx, (step_num, label) in enumerate(STEP_LABELS):
                if idx > 0:
                    ui.icon("chevron_right", size="18px").classes("text-slate-300 shrink-0")
                btn = ui.button(
                    f"{step_num}. {label}",
                    on_click=lambda s=step_num: self._try_jump_step(s),
                ).props("flat no-caps dense").classes("text-xs px-3 py-1.5 rounded-lg shrink-0")
                self.step_buttons[step_num] = btn

    def _build_log_dialog(self) -> None:
        with ui.dialog() as self.log_dialog, ui.card().classes(
            "w-full max-w-4xl p-5 gap-3"
        ):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("執行日誌").classes("text-base font-semibold text-slate-900")
                ui.button(icon="close", on_click=self.log_dialog.close).props(
                    "flat round dense"
                )

            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                self.log_filter_input = (
                    ui.input(
                        placeholder="搜尋關鍵字（例如 NVENC、錯誤、字幕、凍結）...",
                        on_change=self._render_logs,
                    )
                    .props("outlined dense clearable")
                    .classes("flex-1 min-w-[200px] max-w-md text-xs")
                )
                with ui.row().classes("items-center gap-2"):
                    self.auto_scroll_cb = ui.checkbox("自動捲動", value=True).classes(
                        "text-xs text-slate-600"
                    )
                    ui.button("清空", on_click=self.manager.clear_logs).props(
                        "outline dense no-caps"
                    ).classes("text-xs px-3 text-slate-700")
                    ui.button(
                        "匯出 (.txt)", icon="download", on_click=self._on_export_log
                    ).props("unelevated dense no-caps color=primary").classes("text-xs px-3")

            with ui.element("div").classes("vc-card w-full p-3 bg-white"):
                self.log_pre = ui.html("", sanitize=False).classes("vc-log-box w-full")

            ui.label("保留上限 5,000 行。").classes("text-xs text-slate-400")

    def _open_log_dialog(self) -> None:
        self._render_logs()
        self.log_dialog.open()

    def _try_jump_step(self, target: int) -> None:
        snap = self.manager.get_snapshot()
        if snap.running and target != 4:
            ui.notify("轉檔進行中，請先停止轉檔或等待完成。", type="warning")
            return
        if target <= self.max_unlocked_step:
            self._show_step(target)

    def _show_step(self, step: int) -> None:
        self.current_step = step
        for s_num, panel in self.step_panels.items():
            panel.set_visibility(s_num == step)
        for s_num, btn in self.step_buttons.items():
            if s_num == step:
                btn.classes(
                    replace="text-xs px-3 py-1.5 rounded-lg shrink-0 bg-blue-50 text-blue-700 font-semibold border border-blue-200"
                )
            elif s_num <= self.max_unlocked_step:
                btn.classes(
                    replace="text-xs px-3 py-1.5 rounded-lg shrink-0 text-slate-700 hover:bg-slate-100 font-medium"
                )
            else:
                btn.classes(
                    replace="text-xs px-3 py-1.5 rounded-lg shrink-0 text-slate-300 cursor-not-allowed"
                )
            if s_num <= self.max_unlocked_step:
                btn.enable()
            else:
                btn.disable()

        if step == 2:
            self._render_file_list()
        elif step == 3:
            self._ensure_default_profile_assignments()
            self._render_step3()
        elif step == 4:
            self._ensure_default_profile_assignments()
            self._render_confirm_summary()
            self._sync_step4_visibility()

    # ------------------------------------------------------------------
    # Step 1: Sources + Output Folder + Diagnosis Thresholds
    # ------------------------------------------------------------------
    def _build_step1(self) -> None:
        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("步驟 1：選擇來源、輸出位置與診斷門檻").classes(
                    "text-base font-semibold text-slate-900"
                )
                ui.label("先決定來源、輸出資料夾與分析靈敏度，進入下一步即會自動診斷。").classes(
                    "text-xs text-slate-500"
                )
            self.mode_toggle = ui.toggle(
                {
                    "normal": "一般批次轉檔",
                    "ts": "TS 資料夾合併",
                    "bluray": "藍光 / ISO",
                },
                value=self.settings.mode,
                on_change=self._on_setting_changed,
            ).props("no-caps dense unelevated").classes("vc-segmented")

        with ui.element("div").classes(
            "w-full rounded-lg bg-amber-50 border border-amber-200 px-3.5 py-2 "
            "flex flex-wrap items-center justify-between gap-2"
        ) as self.ts_copy_row:
            self.ts_copy_cb = ui.checkbox(
                "TS 直接合併（不重新編碼，忽略解析度、品質與硬字幕/精準裁剪）",
                value=self.settings.ts_copy,
                on_change=self._on_setting_changed,
            ).classes("text-xs text-amber-900 font-medium")
            ui.label("支援 .ts / .m2ts / .mts").classes("text-xs text-amber-700")

        # Blu-ray / ISO options panel
        with ui.column().classes(
            "w-full rounded-xl bg-slate-50 border border-slate-200 p-3.5 gap-3"
        ) as self.bluray_panel:
            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                self.makemkv_status_label = ui.label("MakeMKV 偵測中...").classes(
                    "text-xs text-slate-600"
                )
                self.makemkv_retry_btn = ui.button(
                    "重新偵測 MakeMKV", on_click=self.manager.start_makemkv_probe
                ).props("outline dense no-caps").classes("text-xs px-2.5 bg-white text-slate-700")

            with ui.element("div").classes("grid grid-cols-1 md:grid-cols-12 gap-3 w-full"):
                with ui.column().classes("md:col-span-4 gap-1"):
                    ui.label("處理引擎").classes("text-xs font-medium text-slate-700")
                    self.bluray_engine_select = (
                        ui.select(
                            options={
                                "auto": "自動偵測（優先直讀，加密轉 MakeMKV）",
                                "makemkv": "強制使用 MakeMKV",
                                "direct": "Windows 掛載 + FFmpeg 直讀",
                            },
                            value=self.settings.bluray_engine,
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs bg-white")
                    )
                with ui.column().classes("md:col-span-3 gap-1"):
                    ui.label("最小片長過濾（秒）").classes("text-xs font-medium text-slate-700")
                    self.makemkv_minlen_input = (
                        ui.number(
                            value=self.settings.makemkv_min_length,
                            min=0,
                            max=86400,
                            step=60,
                            precision=0,
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                with ui.column().classes("md:col-span-5 gap-1"):
                    ui.label("MakeMKV 暫存資料夾（留空使用系統 %TEMP%）").classes(
                        "text-xs font-medium text-slate-700"
                    )
                    with ui.row().classes("w-full gap-2 no-wrap"):
                        self.makemkv_temp_input = (
                            ui.input(
                                value=self.settings.makemkv_temp_dir,
                                placeholder="單片藍光建議預留 30–80 GB",
                                on_change=self._on_setting_changed,
                            )
                            .props("outlined dense")
                            .classes("flex-1 text-xs vc-mono bg-white")
                        )
                        ui.button(
                            "選擇...", on_click=self._on_browse_makemkv_temp
                        ).props("outline dense no-caps").classes(
                            "text-xs px-2.5 whitespace-nowrap bg-white text-slate-700"
                        )

        with ui.column().classes("w-full gap-1.5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                self.input_label = ui.label("輸入影片（每行一個完整路徑）").classes(
                    "text-xs font-medium text-slate-700"
                )
                with ui.row().classes("items-center gap-2 flex-wrap"):
                    self.browse_btn = ui.button(
                        "選擇影片檔案...", on_click=self._on_browse_input
                    ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700")
                    self.browse_iso_btn = ui.button(
                        "選擇 ISO 檔...", on_click=self._on_browse_iso
                    ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700")
                    self.browse_bdmv_btn = ui.button(
                        "選擇 BDMV 資料夾...", on_click=self._on_browse_bdmv
                    ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700")
                    self.scan_disc_btn = ui.button(
                        "掃描光碟機...", on_click=self._on_scan_optical_drives
                    ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700")
                    self.clear_input_btn = ui.button(
                        "清空", on_click=lambda: self.input_paths_area.set_value("")
                    ).props("outline dense no-caps").classes("text-xs px-2.5 text-slate-500")

            self.input_paths_area = (
                ui.textarea(
                    placeholder="D:\\Videos\\clip_01.mp4\nD:\\Videos\\clip_02.mkv"
                )
                .props("outlined dense rows=5")
                .classes("w-full text-xs vc-mono")
            )

        # Output location & default container format (moved to Step 1)
        with ui.element("div").classes(
            "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-3"
        ):
            ui.label("輸出位置與預設格式").classes("text-sm font-semibold text-slate-900")
            with ui.element("div").classes("grid grid-cols-1 md:grid-cols-12 gap-3.5 w-full"):
                with ui.column().classes("md:col-span-6 gap-1"):
                    ui.label("輸出資料夾（留空則於原目錄建立子資料夾）").classes(
                        "text-xs font-medium text-slate-700"
                    )
                    with ui.row().classes("w-full gap-2 no-wrap"):
                        self.output_folder_input = (
                            ui.input(
                                value=self.settings.output_folder,
                                placeholder="留空 → 例如 D:\\Videos\\original\\",
                                on_change=self._on_setting_changed,
                            )
                            .props("outlined dense")
                            .classes("flex-1 text-xs vc-mono bg-white")
                        )
                        ui.button(
                            "選擇...", on_click=self._on_browse_output
                        ).props("outline dense no-caps").classes(
                            "text-xs px-3 whitespace-nowrap text-slate-700 bg-white"
                        )

                with ui.column().classes("md:col-span-2 gap-1"):
                    ui.label("預設格式").classes("text-xs font-medium text-slate-700")
                    self.extension_select = (
                        ui.select(
                            options=list(OUTPUT_EXTENSIONS),
                            value=self.settings.extension,
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs bg-white")
                    )

                with ui.column().classes("md:col-span-4 gap-1 justify-end pb-0.5"):
                    self.no_overwrite_cb = ui.checkbox(
                        "檔案已存在時自動改名",
                        value=self.settings.no_overwrite,
                        on_change=self._on_setting_changed,
                    ).props("dense").classes("text-xs text-slate-700")
                    self.keep_subtitles_cb = ui.checkbox(
                        "保留內建字幕軌",
                        value=self.settings.keep_subtitles,
                        on_change=self._on_setting_changed,
                    ).props("dense").classes("text-xs text-slate-700")

            with ui.element("div").classes(
                "w-full rounded-lg bg-amber-50 border border-amber-200 px-3.5 py-2 text-xs text-amber-800"
            ) as self.avi_warning_banner:
                ui.label("⚠ AVI 對 AAC 音訊與 HEVC/AV1 影片相容性不佳，建議改用 .mp4 或 .mkv。")

        # Diagnosis thresholds (moved to Step 1)
        with ui.expansion(
            "診斷門檻設定（步驟 2 自動結構診斷與凍結掃描會依此執行）",
            icon="tune",
            value=True,
        ).classes("w-full rounded-xl border border-slate-200 bg-slate-50/60 text-sm font-semibold"):
            with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3 w-full pt-2"):
                with ui.column().classes("gap-1"):
                    ui.label("GOP 過長判定 (秒)").classes("text-xs font-medium text-slate-600")
                    self.gop_warn_input = (
                        ui.number(
                            value=self.settings.gop_warn_seconds,
                            min=1.0,
                            max=30.0,
                            step=0.5,
                            format="%.1f",
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                with ui.column().classes("gap-1"):
                    ui.label("短 GOP 目標 (秒)").classes("text-xs font-medium text-slate-600")
                    self.gop_seconds_input = (
                        ui.number(
                            value=self.settings.gop_seconds,
                            min=0.5,
                            max=10.0,
                            step=0.5,
                            format="%.1f",
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                with ui.column().classes("gap-1"):
                    ui.label("凍結噪點 (noise)").classes("text-xs font-medium text-slate-600")
                    self.freeze_noise_input = (
                        ui.number(
                            value=self.settings.freeze_noise,
                            min=0.0001,
                            max=0.5,
                            step=0.001,
                            format="%.4f",
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                with ui.column().classes("gap-1"):
                    ui.label("最短凍結秒數").classes("text-xs font-medium text-slate-600")
                    self.freeze_duration_input = (
                        ui.number(
                            value=self.settings.freeze_duration,
                            min=0.2,
                            max=120.0,
                            step=0.5,
                            format="%.1f",
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                with ui.column().classes("gap-1"):
                    ui.label("凍結保留緩衝 (秒)").classes("text-xs font-medium text-slate-600")
                    self.freeze_keep_margin_input = (
                        ui.number(
                            value=self.settings.freeze_keep_margin,
                            min=0.0,
                            max=30.0,
                            step=0.1,
                            format="%.1f",
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )

        with ui.row().classes("w-full justify-end pt-2 border-t border-slate-100"):
            self.step1_next_btn = ui.button(
                "下一步：自動診斷與影片細節", on_click=self._go_step2
            ).props("no-caps unelevated color=primary icon-right=arrow_forward").classes("px-5 py-2 text-sm font-medium")

    async def _go_step2(self) -> None:
        if self._probing_draft:
            return
        raw_paths = [
            line.strip()
            for line in (self.input_paths_area.value or "").splitlines()
            if line.strip()
        ]
        if not raw_paths:
            ui.notify("請先選擇至少一個輸入檔案或資料夾！", type="warning")
            return

        if self.mode_toggle.value == "bluray":
            await self._probe_bluray_sources(raw_paths)
            return

        unique_paths: List[str] = []
        seen = set()
        for p in raw_paths:
            if not os.path.exists(p):
                self.manager.append_log(f"找不到路徑，已略過: {p}")
                continue
            key = os.path.normcase(os.path.abspath(p))
            if key in seen:
                continue
            seen.add(key)
            unique_paths.append(p)

        if not unique_paths:
            ui.notify("輸入的路徑不存在，請重新選擇。", type="warning")
            return

        existing_map = {
            os.path.normcase(os.path.abspath(e.path)): e
            for e in self.draft_entries
            if not e.bluray_engine
        }
        is_ts = self.mode_toggle.value == "ts"

        self._probing_draft = True
        self.step1_next_btn.disable()
        self.step1_next_btn.set_text("正在讀取影片資訊...")
        try:
            new_entries: List[DraftEntry] = []
            for p in unique_paths:
                key = os.path.normcase(os.path.abspath(p))
                cached = existing_map.get(key)
                if cached is not None and cached.duration > 0 and os.path.isdir(p) == is_ts:
                    new_entries.append(cached)
                    continue

                if is_ts:
                    info, _, err = await run.io_bound(get_ts_folder_info, p)
                else:
                    info, err = await run.io_bound(get_video_info, p)

                entry = DraftEntry(path=p, display_name=os.path.basename(p) or p)
                if not is_ts and os.path.isfile(p):
                    try:
                        entry.file_size = os.path.getsize(p)
                    except OSError:
                        pass
                if err or not info:
                    entry.error = err or "無法取得影片資訊"
                else:
                    entry.duration = float(info.get("duration") or 0.0)
                    entry.width = int(info.get("width") or 0)
                    entry.height = int(info.get("height") or 0)
                    entry.codec = str(info.get("codec") or "")
                    entry.pix_fmt = str(info.get("pix_fmt") or "")
                    entry.avg_fps = float(info.get("avg_fps") or 0.0)
                    entry.subtitle_streams = list(info.get("subtitle_streams") or [])
                    if info.get("has_audio"):
                        entry.audio_summary = str(info.get("audio_codec") or "音訊").upper()
                new_entries.append(entry)

            self.draft_entries = new_entries
            self.max_unlocked_step = max(self.max_unlocked_step, 2)
            self._show_step(2)
            self._start_auto_diagnosis(only_idle=True)
        finally:
            self._probing_draft = False
            self.step1_next_btn.enable()
            self.step1_next_btn.set_text("下一步：自動診斷與影片細節")

    async def _probe_bluray_sources(self, raw_paths: List[str]) -> None:
        """Mount/scan Blu-ray ISO, BDMV folder, or optical disc sources into DraftEntry items."""
        snap = self.manager.get_snapshot()
        engine_pref = str(self.bluray_engine_select.value or "auto")
        min_len = int(self.makemkv_minlen_input.value or 0)

        self._probing_draft = True
        self.step1_next_btn.disable()
        self.step1_next_btn.set_text("正在掃描藍光 / ISO...")
        existing_bd_map = {
            (e.bluray_source, e.bluray_title_id, e.path): e
            for e in self.draft_entries
            if e.bluray_engine
        }
        try:
            new_entries: List[DraftEntry] = []
            for raw in raw_paths:
                is_disc = raw.startswith("disc:")
                if not is_disc and not os.path.exists(raw):
                    new_entries.append(
                        DraftEntry(
                            path=raw,
                            display_name=os.path.basename(raw) or raw,
                            error="找不到指定的 ISO 或資料夾",
                        )
                    )
                    continue

                use_mkv = is_disc or engine_pref == "makemkv"
                used_direct = False
                if not use_mkv:
                    try:
                        if os.path.isfile(raw) and raw.lower().endswith(".iso"):
                            self.manager.append_log(f"正在自動掛載 ISO：{raw}")
                            mount_root = await run.io_bound(self.manager.iso_mounts.mount, raw)
                            self.manager.append_log(f"ISO 已掛載於：{mount_root}")
                        else:
                            mount_root = raw

                        titles, has_aacs = await run.io_bound(
                            inspect_bdmv_root, mount_root, True, min_len, 12
                        )
                        if not titles and min_len > 0:
                            titles, has_aacs = await run.io_bound(
                                inspect_bdmv_root, mount_root, True, 0, 12
                            )
                            if titles:
                                self.manager.append_log(
                                    f"找不到片長至少 {min_len} 秒的標題，已改為顯示全部標題。"
                                )
                        if titles:
                            for t_idx, title in enumerate(titles):
                                cached_bd = existing_bd_map.get((raw, None, title.source_ref))
                                if cached_bd is not None:
                                    new_entries.append(cached_bd)
                                    used_direct = True
                                    continue
                                info, err = await run.io_bound(get_video_info, title.source_ref)
                                if not err and info:
                                    new_entries.append(
                                        DraftEntry(
                                            path=title.source_ref,
                                            display_name=f"{os.path.basename(raw)} · {title.name}",
                                            duration=float(info.get("duration") or title.duration),
                                            width=int(info.get("width") or 0),
                                            height=int(info.get("height") or 0),
                                            codec=str(info.get("codec") or ""),
                                            pix_fmt=str(info.get("pix_fmt") or ""),
                                            avg_fps=float(info.get("avg_fps") or 0.0),
                                            subtitle_streams=list(info.get("subtitle_streams") or []),
                                            selected=(t_idx == 0),
                                            bluray_engine="direct",
                                            bluray_source=raw,
                                            bluray_size_bytes=title.size_bytes,
                                        )
                                    )
                                    used_direct = True
                        if not used_direct and engine_pref == "direct":
                            msg = (
                                "偵測到 AACS 加密資料夾且無法直接讀取，請改用自動/MakeMKV 模式（內建 MakeMKV）。"
                                if has_aacs
                                else "找不到可讀取的 BDMV/STREAM/*.m2ts 串流。"
                            )
                            new_entries.append(
                                DraftEntry(path=raw, display_name=os.path.basename(raw) or raw, error=msg)
                            )
                            continue
                        if not used_direct and engine_pref == "auto":
                            use_mkv = True
                    except Exception as exc:
                        if engine_pref == "direct":
                            new_entries.append(
                                DraftEntry(
                                    path=raw,
                                    display_name=os.path.basename(raw) or raw,
                                    error=f"掛載或讀取 ISO 失敗：{exc}",
                                )
                            )
                            continue
                        self.manager.append_log(f"直讀模式失敗，嘗試改用 MakeMKV：{exc}")
                        use_mkv = True

                if use_mkv:
                    if not snap.makemkv_available or not snap.makemkv_path:
                        new_entries.append(
                            DraftEntry(
                                path=raw,
                                display_name=os.path.basename(raw) or raw,
                                error="此藍光來源需要 MakeMKV，但找不到內建 MakeMKV 元件。",
                            )
                        )
                        continue
                    mkv_src = format_makemkv_source(raw)
                    self.manager.append_log(f"正在以 MakeMKV 掃描標題：{mkv_src}")
                    titles, mkv_err = await run.io_bound(
                        scan_makemkv_titles, snap.makemkv_path, mkv_src, min_len
                    )
                    if mkv_err or not titles:
                        new_entries.append(
                            DraftEntry(
                                path=raw,
                                display_name=os.path.basename(raw) or raw,
                                error=mkv_err or "MakeMKV 未找到符合條件的標題。",
                            )
                        )
                        continue
                    for t_idx, title in enumerate(titles):
                        new_entries.append(
                            DraftEntry(
                                path=mkv_src,
                                display_name=f"{title.name} (Title {title.title_id})",
                                duration=title.duration,
                                selected=(t_idx == 0),
                                bluray_engine="makemkv",
                                bluray_source=mkv_src,
                                bluray_title_id=title.title_id,
                                bluray_size_bytes=title.size_bytes,
                                bluray_chapters=title.chapters,
                            )
                        )

            self.draft_entries = new_entries
            self.max_unlocked_step = max(self.max_unlocked_step, 2)
            self._show_step(2)
            self._start_auto_diagnosis(only_idle=True)
        finally:
            self._probing_draft = False
            self.step1_next_btn.enable()
            self.step1_next_btn.set_text("下一步：自動診斷與影片細節")

    # ------------------------------------------------------------------
    # Step 2: Auto Diagnosis & Video Details (NO thumbnails, NO encoding)
    # ------------------------------------------------------------------
    def _build_step2(self) -> None:
        with ui.row().classes("w-full items-start justify-between gap-2 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("步驟 2：診斷結果與影片細節").classes(
                    "text-base font-semibold text-slate-900"
                )
                ui.label(
                    "自動執行結構診斷與凍結畫面背景掃描並勾選建議修復；編碼分組請至下一步拖曳分配。"
                ).classes("text-xs text-slate-500")
            with ui.row().classes("items-center gap-2 flex-wrap"):
                self.step2_status_label = ui.label("").classes("text-xs text-slate-500")
                self.step2_stop_diag_btn = ui.button(
                    "停止掃描",
                    icon="stop",
                    on_click=self._stop_auto_diagnosis,
                ).props("outline dense no-caps color=negative size=sm").classes("text-xs px-2.5")
                self.step2_stop_diag_btn.set_visibility(False)
                self.step2_rediag_btn = ui.button(
                    "重新診斷",
                    icon="refresh",
                    on_click=lambda: self._start_auto_diagnosis(only_idle=False),
                ).props("outline dense no-caps size=sm").classes(
                    "text-xs px-2.5 text-slate-700 border-slate-300"
                )
                self.step2_summary_label = ui.label("").classes(
                    "text-xs px-2.5 py-1 rounded-full bg-blue-50 text-blue-700 vc-mono font-medium"
                )

        self.file_list_container = ui.column().classes("w-full gap-3")

        with ui.row().classes(
            "w-full items-center justify-between pt-3 border-t border-slate-100"
        ):
            ui.button(
                "上一步", icon="arrow_back", on_click=lambda: self._show_step(1)
            ).props("outline no-caps").classes("text-xs px-4 text-slate-700")
            self.step2_next_btn = ui.button(
                "下一步：編碼分組（拖曳）",
                on_click=self._go_step3,
            ).props("no-caps unelevated color=primary icon-right=arrow_forward").classes("px-5 py-2 text-sm font-medium")

    def _start_auto_diagnosis(self, only_idle: bool = True) -> None:
        """Launch or extend background quick diagnosis followed by automatic freeze scan."""
        is_ts_mode = self.mode_toggle.value == "ts"
        targets = [
            e
            for e in self.draft_entries
            if not e.error
            and e.bluray_engine != "makemkv"
            and not is_ts_mode
            and os.path.isfile(e.path)
            and (e.diag_phase == "idle" if only_idle else True)
        ]

        if only_idle:
            with self._diag_lock:
                if self._diag_running:
                    # Keep the active worker running uninterrupted; simply enqueue newly added files.
                    queued_ids = {id(x) for x in self._diag_quick_queue} | {
                        id(x) for x in self._diag_freeze_queue
                    }
                    added = [e for e in targets if id(e) not in queued_ids]
                    for entry in added:
                        entry.diag_phase = "quick"
                        entry.diag_error = ""
                        entry.freeze_scan_pct = 0.0
                        self._diag_quick_queue.append(entry)
                    if added:
                        self._diag_dirty = True
                    return
                if not targets:
                    return
        elif not targets:
            return

        # Explicit restart (only_idle=False) or starting a fresh worker.
        self._diag_cancel_event.set()
        cancel_ev = threading.Event()
        with self._diag_lock:
            self._diag_cancel_event = cancel_ev
            self._diag_quick_queue = list(targets)
            self._diag_freeze_queue = []
            self._diag_running = True
            self._diag_status_text = "正在自動診斷影片結構…"

        target_ext = str(self.extension_select.value or ".mp4")
        gop_warn = float(self.gop_warn_input.value or 4.0)
        f_noise = float(self.freeze_noise_input.value or 0.001)
        f_dur = float(self.freeze_duration_input.value or 2.0)

        for entry in targets:
            entry.diag_phase = "quick"
            entry.diag_error = ""
            entry.freeze_scan_pct = 0.0
        self._diag_dirty = True

        def _worker() -> None:
            try:
                while not cancel_ev.is_set():
                    with self._diag_lock:
                        if self._diag_quick_queue:
                            entry = self._diag_quick_queue.pop(0)
                            mode = "quick"
                            rem = len(self._diag_quick_queue)
                        elif self._diag_freeze_queue:
                            entry = self._diag_freeze_queue.pop(0)
                            mode = "freeze"
                            rem = len(self._diag_freeze_queue)
                        else:
                            break

                    if mode == "quick":
                        self._diag_status_text = (
                            f"快速診斷：{entry.display_name}"
                            + (f"（剩餘 {rem} 檔）" if rem else "")
                        )
                        entry.diag_phase = "quick"
                        self._diag_dirty = True

                        report, err = diagnose_file_quick(
                            entry.path,
                            target_extension=target_ext,
                            gop_warn_seconds=gop_warn,
                        )
                        if cancel_ev.is_set():
                            return
                        if err or not report:
                            entry.diag_error = err or "診斷失敗"
                            entry.diag_phase = "done"
                        else:
                            entry.diag_report = report
                            if report.detail:
                                entry.file_size = int(
                                    report.detail.get("file_size") or entry.file_size
                                )
                                v_streams = [
                                    s
                                    for s in (report.detail.get("video_streams") or [])
                                    if not s.get("attached_pic")
                                ]
                                if v_streams:
                                    entry.avg_fps = float(
                                        v_streams[0].get("avg_fps") or entry.avg_fps
                                    )
                                    entry.pix_fmt = str(
                                        v_streams[0].get("pix_fmt") or entry.pix_fmt
                                    )
                                a_streams = report.detail.get("audio_streams") or []
                                if a_streams:
                                    entry.audio_summary = ", ".join(
                                        f"{(a.get('codec') or '').upper()} {a.get('channels') or ''}ch".strip()
                                        for a in a_streams[:2]
                                    )
                            apply_report_to_override(report, entry.override)
                            pid, reason = recommend_default_profile_id(
                                entry.override,
                                detail=report.detail,
                                target_extension=target_ext,
                            )
                            entry.override.profile_id = pid
                            entry.auto_profile_reason = reason
                            entry.diag_phase = "freeze"
                            with self._diag_lock:
                                self._diag_freeze_queue.append(entry)
                        self._diag_dirty = True
                        self._diag_profile_dirty = True
                        continue

                    # mode == "freeze"
                    if entry.diag_error or not entry.diag_report:
                        entry.diag_phase = "done"
                        self._diag_dirty = True
                        continue
                    self._diag_status_text = (
                        f"背景凍結掃描：{entry.display_name}"
                        + (f"（剩餘 {rem} 檔）" if rem else "")
                    )
                    entry.diag_phase = "freeze"
                    entry.freeze_scan_pct = 0.0
                    self._diag_dirty = True

                    def _on_prog(pct: float, ent: DraftEntry = entry) -> None:
                        ent.freeze_scan_pct = pct
                        self._diag_dirty = True

                    segs, scan_err = detect_frozen_segments(
                        video_path=entry.path,
                        noise=f_noise,
                        min_duration=f_dur,
                        total_duration=entry.duration,
                        on_progress=_on_prog,
                        cancel_event=cancel_ev,
                    )
                    if cancel_ev.is_set():
                        return
                    if not scan_err:
                        apply_freeze_result_to_report(entry.diag_report, segs)
                        # Always persist the scan result (including []) so the freeze
                        # preview dialog knows scanning has already completed.
                        entry.override.freeze_segments = segs
                        pid, reason = recommend_default_profile_id(
                            entry.override,
                            detail=entry.diag_report.detail,
                            target_extension=target_ext,
                        )
                        if entry.override.profile_id in ("", "copy") and pid != "copy":
                            entry.override.profile_id = pid
                            entry.auto_profile_reason = reason
                            self._diag_profile_dirty = True
                    entry.freeze_scan_pct = 100.0
                    entry.diag_phase = "done"
                    self._diag_dirty = True
                    self._diag_profile_dirty = True

                self._diag_status_text = "✓ 自動診斷與凍結掃描已完成"
            finally:
                with self._diag_lock:
                    if cancel_ev is self._diag_cancel_event:
                        for entry in self.draft_entries:
                            if entry.diag_phase in ("quick", "freeze"):
                                entry.diag_phase = "done"
                        self._diag_quick_queue.clear()
                        self._diag_freeze_queue.clear()
                        self._diag_running = False
                        if cancel_ev.is_set():
                            self._diag_status_text = "已停止剩餘掃描"
                        self._diag_dirty = True

        threading.Thread(target=_worker, daemon=True).start()

    def _stop_auto_diagnosis(self) -> None:
        self._diag_cancel_event.set()
        self._diag_status_text = "正在停止掃描…"
        self._diag_dirty = True

    def _update_step2_summary(self) -> None:
        selected = [e for e in self.draft_entries if e.selected and not e.error]
        margin = float(self.freeze_keep_margin_input.value or 0.0) if self.freeze_keep_margin_input else 0.0
        fix_cnt = sum(
            1
            for e in selected
            if e.override.fix_timeline
            or e.override.force_cfr
            or e.override.optimize_seek
            or count_active_freeze_segments(e.override, e.duration, margin) > 0
        )
        self.step2_summary_label.set_text(
            f"已選 {len(selected)}/{len(self.draft_entries)} 項 · 需修復 {fix_cnt}"
        )
        self.step2_status_label.set_text(self._diag_status_text)
        self.step2_stop_diag_btn.set_visibility(self._diag_running)
        self.step2_rediag_btn.set_visibility(not self._diag_running)

    def _render_file_list(self) -> None:
        """Render Step 2 detail-focused cards (explicitly without thumbnails)."""
        self.file_list_container.clear()
        ts_copy = self.mode_toggle.value == "ts" and bool(self.ts_copy_cb.value)
        is_bluray = self.mode_toggle.value == "bluray"
        is_ts_mode = self.mode_toggle.value == "ts"
        self._update_step2_summary()

        with self.file_list_container:
            if not self.draft_entries:
                ui.label("目前清單為空，請返回上一步新增檔案。").classes(
                    "text-xs text-slate-400 py-8 text-center w-full"
                )
                self.step2_next_btn.disable()
                return

            self.step2_next_btn.enable()
            if ts_copy:
                with ui.element("div").classes(
                    "w-full rounded-lg bg-amber-50 border border-amber-200 px-3.5 py-2 text-xs text-amber-800"
                ):
                    ui.label("提醒：目前為「TS 直接複製」模式，不會套用硬字幕燒錄、凍結清理與精準重編碼裁剪。")

            for idx, entry in enumerate(self.draft_entries):
                is_local_file = os.path.isfile(entry.path)
                with ui.element("div").classes(
                    "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-2.5"
                ):
                    # Top row: file identity + rich metadata (no thumbnail per user request)
                    with ui.row().classes("w-full items-start justify-between gap-2"):
                        with ui.column().classes("gap-0.5 flex-1 min-w-0"):
                            with ui.row().classes("items-center gap-2 flex-wrap"):
                                if is_bluray and not entry.error:
                                    ui.checkbox(
                                        value=entry.selected,
                                        on_change=lambda ev, e=entry: self._toggle_entry_selected(e, bool(ev.value)),
                                    ).props("dense")
                                ui.label(f"#{idx + 1}").classes("text-xs vc-mono text-slate-400")
                                ui.label(entry.display_name).classes(
                                    "text-sm font-semibold text-slate-900 truncate vc-selectable"
                                )
                                if entry.bluray_engine == "makemkv":
                                    ui.label("MakeMKV").classes(
                                        "text-xs px-2 py-0.5 rounded-full bg-cyan-50 text-cyan-700 border border-cyan-200 font-medium"
                                    )
                                elif entry.bluray_engine == "direct":
                                    ui.label("ISO 直讀").classes(
                                        "text-xs px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 font-medium"
                                    )
                            if entry.error:
                                ui.label(f"⚠ {entry.error}").classes("text-xs text-rose-600 vc-selectable")
                            else:
                                meta = []
                                if entry.width and entry.height:
                                    meta.append(f"{entry.width}×{entry.height}")
                                if entry.codec:
                                    meta.append(entry.codec)
                                if entry.pix_fmt:
                                    meta.append(entry.pix_fmt)
                                if entry.avg_fps > 0:
                                    meta.append(f"{entry.avg_fps:.2f} fps")
                                if entry.duration > 0:
                                    meta.append(format_timecode(entry.duration))
                                sz = _format_bytes_short(entry.file_size or entry.bluray_size_bytes)
                                if sz:
                                    meta.append(sz)
                                if entry.audio_summary:
                                    meta.append(f"音訊 {entry.audio_summary}")
                                if entry.subtitle_streams:
                                    meta.append(f"內建字幕 {len(entry.subtitle_streams)} 軌")
                                ui.label(" · ".join(meta) or "就緒").classes(
                                    "text-xs text-slate-500 vc-mono vc-selectable"
                                )

                        with ui.row().classes("items-center gap-1 shrink-0"):
                            if is_local_file:
                                ui.button(
                                    icon="info_outline",
                                    on_click=lambda e=entry: open_info_dialog(
                                        video_path=e.path,
                                        display_name=e.display_name,
                                    ),
                                ).props("flat round dense color=primary").tooltip("檢視完整影片資訊")
                            ui.button(
                                icon="delete_outline",
                                on_click=lambda i=idx: self._remove_draft_entry(i),
                            ).props("flat round dense color=negative").tooltip("移除此檔案")

                    if entry.error or entry.bluray_engine == "makemkv":
                        if not entry.error:
                            ui.label("MakeMKV 標題將於下一步指定直接輸出 MKV 或編碼卡片。").classes(
                                "text-xs text-slate-500"
                            )
                        continue

                    # Diagnosis badges row
                    with ui.row().classes("w-full items-center gap-1.5 flex-wrap"):
                        if entry.diag_phase == "quick":
                            ui.label("正在分析影片結構…").classes(
                                "text-xs px-2 py-0.5 rounded-full bg-blue-50 text-blue-700 border border-blue-200"
                            )
                        elif entry.diag_error:
                            ui.label(f"診斷失敗：{entry.diag_error}").classes(
                                "text-xs px-2 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200"
                            )
                        elif entry.diag_report:
                            for finding in entry.diag_report.findings:
                                lbl = ui.label(finding.label).classes(
                                    f"text-xs px-2 py-0.5 rounded-full {_finding_badge_cls(finding.severity)}"
                                )
                                if finding.detail:
                                    lbl.tooltip(finding.detail)
                        if entry.diag_phase == "freeze":
                            ui.label(f"凍結掃描中 {entry.freeze_scan_pct:.0f}%").classes(
                                "text-xs vc-mono px-2 py-0.5 rounded-full bg-violet-50 text-violet-700 border border-violet-200"
                            )

                    # Auto-checked repair flags + detail tool buttons (NO encoding controls here!)
                    with ui.row().classes(
                        "w-full items-center justify-between gap-3 flex-wrap pt-2 border-t border-slate-200/70"
                    ):
                        with ui.row().classes("items-center gap-3 flex-wrap"):
                            ui.checkbox(
                                "整理時間軸",
                                value=bool(entry.override.fix_timeline),
                                on_change=lambda ev, e=entry: self._set_entry_repair(e, "fix_timeline", bool(ev.value)),
                            ).props("dense").classes("text-xs text-slate-700")

                            if not is_ts_mode:
                                cfr_label = (
                                    f"強制 CFR ({entry.override.cfr_fps})"
                                    if entry.override.cfr_fps
                                    else "強制 CFR"
                                )
                                ui.checkbox(
                                    cfr_label,
                                    value=bool(entry.override.force_cfr),
                                    on_change=lambda ev, e=entry: self._set_entry_repair(e, "force_cfr", bool(ev.value)),
                                ).props("dense").classes("text-xs text-slate-700")

                                ui.checkbox(
                                    "短 GOP 拖曳優化",
                                    value=bool(entry.override.optimize_seek),
                                    on_change=lambda ev, e=entry: self._set_entry_repair(e, "optimize_seek", bool(ev.value)),
                                ).props("dense").classes("text-xs text-slate-700")

                                margin = float(self.freeze_keep_margin_input.value or 0.0)
                                freeze_rm_cnt = count_active_freeze_segments(
                                    entry.override, entry.duration, margin
                                )
                                if entry.override.freeze_segments is not None and freeze_rm_cnt > 0:
                                    ui.checkbox(
                                        f"清理凍結 ({freeze_rm_cnt} 段)",
                                        value=True,
                                        on_change=lambda ev, e=entry: self._toggle_entry_freeze(e, bool(ev.value)),
                                    ).props("dense").classes("text-xs text-violet-700 font-medium")

                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            sub_summary = self._format_entry_subtitle_summary(entry)
                            sub_btn = ui.button(
                                f"字幕設定 · {sub_summary}" if sub_summary else "字幕設定",
                                icon="subtitles",
                                on_click=lambda e=entry: open_subtitle_dialog(
                                    video_path=e.path,
                                    duration=e.duration,
                                    subtitle_streams=e.subtitle_streams,
                                    override=e.override,
                                    on_apply=self._render_file_list,
                                ),
                            ).props("outline dense no-caps size=sm").classes(
                                "text-xs px-2.5 bg-white text-blue-700 border-slate-300"
                            )
                            if ts_copy:
                                sub_btn.disable()

                            trim_label = (
                                "編輯裁剪" if entry.override.trim_enabled else "裁剪時間軸"
                            )
                            trim_btn = ui.button(
                                trim_label,
                                icon="content_cut",
                                on_click=lambda e=entry: open_trim_dialog(
                                    video_path=e.path,
                                    duration=e.duration,
                                    override=e.override,
                                    preview_registry=self.preview_registry,
                                    on_apply=self._on_freeze_dialog_applied,
                                ),
                            ).props("outline dense no-caps size=sm").classes(
                                "text-xs px-2.5 bg-white text-blue-700 border-slate-300"
                            )
                            if ts_copy or entry.duration <= 0 or not is_local_file:
                                trim_btn.disable()

                            freeze_btn = ui.button(
                                "凍結預覽",
                                icon="ac_unit",
                                on_click=lambda e=entry: open_freeze_dialog(
                                    video_path=e.path,
                                    duration=e.duration,
                                    override=e.override,
                                    preview_registry=self.preview_registry,
                                    default_noise=float(self.freeze_noise_input.value or 0.001),
                                    default_min_duration=float(self.freeze_duration_input.value or 2.0),
                                    default_keep_margin=float(self.freeze_keep_margin_input.value or 0.0),
                                    on_apply=self._on_freeze_dialog_applied,
                                ),
                            ).props("outline dense no-caps size=sm").classes(
                                "text-xs px-2.5 bg-white text-violet-700 border-slate-300"
                            )
                            if ts_copy or is_ts_mode or not is_local_file:
                                freeze_btn.disable()

    def _on_freeze_dialog_applied(self) -> None:
        self._ensure_default_profile_assignments(respect_existing=False)
        self._render_file_list()

    def _set_entry_repair(self, entry: DraftEntry, attr: str, value: bool) -> None:
        setattr(entry.override, attr, value)
        if value and attr in ("force_cfr", "optimize_seek") and entry.override.profile_id == "copy":
            entry.override.profile_id = "gpu_balanced"
            entry.auto_profile_reason = "已開啟需重編碼修復，自動移至均衡推薦"
            ui.notify(f"{entry.display_name} 需重新編碼，將於步驟 3 移至「GPU 均衡推薦」。", type="info")
        self._update_step2_summary()

    def _toggle_entry_freeze(self, entry: DraftEntry, enabled: bool) -> None:
        if not entry.override.freeze_segments:
            return
        for seg in entry.override.freeze_segments:
            seg.remove = enabled
        self._update_step2_summary()
        self._render_file_list()

    def _format_entry_subtitle_summary(self, entry: DraftEntry) -> str:
        ov = entry.override
        if ov.subtitle_path:
            mode_label = "硬字幕" if ov.subtitle_mode == "hard" else "外掛軟"
            return f"{mode_label}"
        if ov.subtitle_mode == "hard" and ov.burn_embedded_index is not None:
            return f"硬燒#{ov.burn_embedded_index}"
        if ov.selected_embedded_indices is not None:
            return "無字幕" if not ov.selected_embedded_indices else f"{len(ov.selected_embedded_indices)} 軌"
        if entry.subtitle_streams:
            return f"{len(entry.subtitle_streams)} 軌"
        return ""

    def _toggle_entry_selected(self, entry: DraftEntry, selected: bool) -> None:
        entry.selected = selected
        self._update_step2_summary()

    def _remove_draft_entry(self, index: int) -> None:
        if 0 <= index < len(self.draft_entries):
            self.draft_entries.pop(index)
            self._render_file_list()

    def _go_step3(self) -> None:
        valid = [e for e in self.draft_entries if e.selected and not e.error]
        if not valid:
            ui.notify("請至少勾選一個有效的項目再繼續。", type="warning")
            return
        self._ensure_default_profile_assignments(respect_existing=True)
        self.max_unlocked_step = max(self.max_unlocked_step, 3)
        self._show_step(3)

    # ------------------------------------------------------------------
    # Step 3: Scratch-style Drag-and-Drop Encoding Cards
    # ------------------------------------------------------------------
    def _build_step3(self) -> None:
        with ui.row().classes("w-full items-start justify-between gap-2 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("步驟 3：編碼分組（拖曳影片至對應卡片）").classes(
                    "text-base font-semibold text-slate-900"
                )
                ui.label(
                    "每張卡片整合基礎與進階編碼設定。拖移含縮圖的影片長條即可切換編碼策略（或用右側選單快速移動）。"
                ).classes("text-xs text-slate-500")
            with ui.row().classes("items-center gap-2 flex-wrap"):
                ui.button(
                    "依診斷自動歸類",
                    icon="auto_fix_high",
                    on_click=self._auto_sort_profiles,
                ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700 border-slate-300")
                ui.button(
                    "新增自訂編碼卡",
                    icon="add",
                    on_click=self._add_custom_profile,
                ).props("unelevated dense no-caps color=primary").classes("text-xs px-3")

        with ui.element("div").classes(
            "w-full rounded-lg bg-cyan-50 border border-cyan-200 px-3.5 py-2 "
            "flex flex-wrap items-center justify-between gap-2"
        ) as self.makemkv_direct_row:
            self.makemkv_direct_cb = ui.checkbox(
                "MakeMKV 解封裝後直接輸出 MKV（不二次轉檔）",
                value=self.settings.makemkv_direct_mkv,
                on_change=self._on_setting_changed,
            ).classes("text-xs text-cyan-900 font-medium")
            ui.label("僅套用 MakeMKV 項目").classes("text-xs text-cyan-700")

        with ui.row().classes(
            "w-full rounded-lg bg-blue-50 border border-blue-200 px-3.5 py-2 items-center justify-between gap-2 flex-wrap"
        ) as self.step3_selection_bar:
            self.step3_selection_label = ui.label("").classes(
                "text-xs font-semibold text-blue-800"
            )
            with ui.row().classes("items-center gap-2"):
                ui.button(
                    "結合所選為一檔",
                    icon="link",
                    on_click=self._link_selected_entries,
                ).props("unelevated dense no-caps size=sm color=primary").classes("text-xs px-2.5")
                ui.button(
                    "取消選取",
                    on_click=self._clear_step3_selection,
                ).props("outline dense no-caps size=sm").classes("text-xs px-2.5 bg-white text-slate-700 border-slate-300")
        self.step3_selection_bar.set_visibility(False)

        self.profile_board_container = ui.element("div").classes(
            "grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4 w-full items-start"
        )

        with ui.row().classes(
            "w-full items-center justify-between pt-3 border-t border-slate-100"
        ):
            ui.button(
                "上一步", icon="arrow_back", on_click=lambda: self._show_step(2)
            ).props("outline no-caps").classes("text-xs px-4 text-slate-700")
            ui.button(
                "下一步：確認並開始",
                on_click=self._go_step4,
            ).props("no-caps unelevated color=primary icon-right=arrow_forward").classes("px-5 py-2 text-sm font-medium")

    def _ensure_default_profile_assignments(self, respect_existing: bool = True) -> None:
        valid_ids = {p.id for p in self.profiles}
        default_ext = str(self.extension_select.value or self.settings.extension or ".mp4")
        for entry in self.draft_entries:
            if entry.error:
                continue
            if respect_existing and entry.override.profile_id in valid_ids:
                continue
            if entry.bluray_engine == "makemkv":
                entry.override.profile_id = "copy" if self.settings.makemkv_direct_mkv else "gpu_balanced"
                entry.auto_profile_reason = "MakeMKV 標題預設分組"
                continue
            detail = entry.diag_report.detail if entry.diag_report else None
            pid, reason = recommend_default_profile_id(
                entry.override, detail=detail, target_extension=default_ext
            )
            entry.override.profile_id = pid if pid in valid_ids else "gpu_balanced"
            entry.auto_profile_reason = reason

    def _auto_sort_profiles(self) -> None:
        self._ensure_default_profile_assignments(respect_existing=False)
        self._render_step3()
        ui.notify("已依診斷結果重新自動歸類所有影片。", type="positive")

    def _add_custom_profile(self) -> None:
        idx = self._custom_profile_counter
        self._custom_profile_counter += 1
        color = CUSTOM_PROFILE_COLORS[(idx - 1) % len(CUSTOM_PROFILE_COLORS)]
        new_id = f"custom_{idx}"
        enc = (
            self._usable_gpu_encoders_ui[0]
            if self._gpu_available_ui and self._usable_gpu_encoders_ui
            else "hevc_nvenc"
        )
        self.profiles.append(
            EncodingProfile(
                id=new_id,
                name=f"自訂編碼組 {idx}",
                is_copy=False,
                color=color,
                description="自訂參數",
                is_builtin=False,
                use_gpu=self._gpu_available_ui,
                gpu_encoder=enc,
                quality_level="medium",
                crf=22,
                keep_res=True,
                gop_seconds=float(self.settings.gop_seconds or 2.0),
            )
        )
        self._expanded_profiles.add(new_id)
        self._persist_profiles()
        self._render_step3()

    def _delete_profile(self, profile_id: str) -> None:
        for entry in self.draft_entries:
            if entry.override.profile_id == profile_id:
                entry.override.profile_id = "gpu_balanced"
        self.profiles = [p for p in self.profiles if p.id != profile_id]
        self._expanded_profiles.discard(profile_id)
        self._persist_profiles()
        self._render_step3()

    def _persist_profiles(self) -> None:
        try:
            save_settings(self.settings, profiles=self.profiles)
        except OSError as exc:
            self.manager.append_log(f"警告：無法儲存編碼設定至 settings.json：{exc}")

    def _on_profile_structural_changed(self) -> None:
        self._persist_profiles()
        self._render_step3()

    def _toggle_profile_expand(self, profile_id: str) -> None:
        if profile_id in self._expanded_profiles:
            self._expanded_profiles.discard(profile_id)
        else:
            self._expanded_profiles.add(profile_id)
        self._render_step3()

    def _toggle_step3_select(self, entry_idx: int, selected: bool) -> None:
        if selected:
            self._step3_selected_indices.add(entry_idx)
        else:
            self._step3_selected_indices.discard(entry_idx)
        self._render_step3()

    def _clear_step3_selection(self) -> None:
        self._step3_selected_indices.clear()
        self._render_step3()

    def _cleanup_singleton_merge_groups(self) -> None:
        """Dissolve any merge_group_id that no longer has >=2 adjacent members in the same card."""
        groups: Dict[str, List[int]] = {}
        for idx, entry in enumerate(self.draft_entries):
            gid = (entry.override.merge_group_id or "").strip()
            if gid and entry.selected and not entry.error:
                groups.setdefault(gid, []).append(idx)
        for gid, idxs in groups.items():
            # Verify all belong to the same profile and are contiguous within that profile.
            if len(idxs) < 2:
                for i in idxs:
                    self.draft_entries[i].override.merge_group_id = ""
                continue
            pids = {self.draft_entries[i].override.profile_id for i in idxs}
            if len(pids) != 1:
                for i in idxs:
                    self.draft_entries[i].override.merge_group_id = ""
                continue
            pid = next(iter(pids))
            prof_order = [
                i for i, e in enumerate(self.draft_entries)
                if e.selected and not e.error and (e.override.profile_id or "gpu_balanced") == pid
            ]
            positions = [prof_order.index(i) for i in idxs if i in prof_order]
            if len(positions) < 2 or positions != list(range(min(positions), max(positions) + 1)):
                for i in idxs:
                    self.draft_entries[i].override.merge_group_id = ""

    def _link_adjacent_entries(self, idx_a: int, idx_b: int) -> None:
        if not (0 <= idx_a < len(self.draft_entries) and 0 <= idx_b < len(self.draft_entries)):
            return
        ea = self.draft_entries[idx_a]
        eb = self.draft_entries[idx_b]
        gid_a = (ea.override.merge_group_id or "").strip()
        gid_b = (eb.override.merge_group_id or "").strip()
        if gid_a and gid_b and gid_a != gid_b:
            for e in self.draft_entries:
                if e.override.merge_group_id == gid_b:
                    e.override.merge_group_id = gid_a
        elif gid_a:
            eb.override.merge_group_id = gid_a
        elif gid_b:
            ea.override.merge_group_id = gid_b
        else:
            new_gid = f"merge_{self._merge_group_counter}"
            self._merge_group_counter += 1
            ea.override.merge_group_id = new_gid
            eb.override.merge_group_id = new_gid
        self._cleanup_singleton_merge_groups()
        self._render_step3()

    def _link_selected_entries(self) -> None:
        ordered = sorted(
            i for i in self._step3_selected_indices
            if 0 <= i < len(self.draft_entries) and self.draft_entries[i].selected and not self.draft_entries[i].error
        )
        if len(ordered) < 2:
            ui.notify("請先勾選至少 2 部同一卡片的影片。", type="warning")
            return
        pids = {self.draft_entries[i].override.profile_id or "gpu_balanced" for i in ordered}
        if len(pids) != 1:
            ui.notify("請將要合併的影片先拖移到同一張編碼卡片內。", type="warning")
            return
        # Move selected items together right at the first selected position so they are contiguous.
        first_pos = ordered[0]
        selected_set = set(ordered)
        moving = [self.draft_entries[i] for i in ordered]
        remaining = [e for i, e in enumerate(self.draft_entries) if i not in selected_set]
        insert_at = min(first_pos, len(remaining))
        new_gid = f"merge_{self._merge_group_counter}"
        self._merge_group_counter += 1
        for e in moving:
            e.override.merge_group_id = new_gid
        self.draft_entries = remaining[:insert_at] + moving + remaining[insert_at:]
        self._step3_selected_indices.clear()
        self._cleanup_singleton_merge_groups()
        self._render_step3()
        ui.notify(f"已將 {len(moving)} 部影片結合為單一合併輸出（依排列順序）。", type="positive")

    def _unmerge_group(self, gid: str) -> None:
        for e in self.draft_entries:
            if e.override.merge_group_id == gid:
                e.override.merge_group_id = ""
        self._render_step3()

    def _on_profile_drop_event(self, ev) -> None:
        args = ev.args or {}
        try:
            entry_idx = int(args.get("entry_idx"))
            target_pid = str(args.get("profile_id") or "")
        except (TypeError, ValueError):
            return
        raw_target_idx = args.get("target_idx")
        target_idx: Optional[int] = None
        if raw_target_idx is not None:
            try:
                target_idx = int(raw_target_idx)
            except (TypeError, ValueError):
                target_idx = None
        position = str(args.get("position") or "append")
        self._move_entries_to_profile(entry_idx, target_pid, target_idx, position)

    def _move_entries_to_profile(
        self,
        dragged_idx: int,
        target_pid: str,
        target_idx: Optional[int] = None,
        position: str = "append",
    ) -> None:
        if not (0 <= dragged_idx < len(self.draft_entries)):
            return
        target = next((p for p in self.profiles if p.id == target_pid), None)
        if not target:
            return

        if dragged_idx in self._step3_selected_indices:
            moving_indices = sorted(
                i for i in self._step3_selected_indices if 0 <= i < len(self.draft_entries)
            )
        else:
            moving_indices = [dragged_idx]

        moving_entries = [self.draft_entries[i] for i in moving_indices]

        # Conflict guard when dragging into stream-copy profile
        if target.is_copy:
            default_ext = str(self.extension_select.value or self.settings.extension or ".mp4")
            conflicted = []
            for e in moving_entries:
                reasons = needs_reencode_reasons(
                    e.override,
                    detail=(e.diag_report.detail if e.diag_report else None),
                    target_extension=(target.extension_override or default_ext),
                    duration=e.duration,
                    keep_margin=float(self.freeze_keep_margin_input.value or 0.0),
                )
                if reasons:
                    conflicted.append((e, reasons))
            if conflicted:
                self._confirm_force_copy_multi(
                    moving_indices, target, conflicted, target_idx, position
                )
                return

        self._apply_move_entries(moving_indices, target, target_idx, position)

    def _apply_move_entries(
        self,
        moving_indices: List[int],
        target: EncodingProfile,
        target_idx: Optional[int],
        position: str,
    ) -> None:
        moving_set = set(moving_indices)
        moving_entries = [self.draft_entries[i] for i in moving_indices]
        anchor_entry = (
            self.draft_entries[target_idx]
            if (target_idx is not None and 0 <= target_idx < len(self.draft_entries) and target_idx not in moving_set)
            else None
        )

        # If moving across cards or changing position out of a group, clear stale merge links.
        moving_gids = {e.override.merge_group_id for e in moving_entries if e.override.merge_group_id}
        for e in moving_entries:
            if e.override.profile_id != target.id or anchor_entry is not None:
                e.override.merge_group_id = ""
            e.override.profile_id = target.id
            e.override.stream_copy = target.is_copy
            e.auto_profile_reason = f"手動移至「{target.name}」"

        remaining = [e for i, e in enumerate(self.draft_entries) if i not in moving_set]
        if anchor_entry is not None and anchor_entry in remaining:
            anchor_pos = remaining.index(anchor_entry)
            insert_at = anchor_pos if position == "before" else anchor_pos + 1
            new_list = remaining[:insert_at] + moving_entries + remaining[insert_at:]
        else:
            new_list = remaining + moving_entries

        self.draft_entries = new_list
        if moving_gids:
            self._cleanup_singleton_merge_groups()
        self._step3_selected_indices.clear()
        self._render_step3()

    def _confirm_force_copy_multi(
        self,
        moving_indices: List[int],
        target: EncodingProfile,
        conflicted: List[tuple],
        target_idx: Optional[int],
        position: str,
    ) -> None:
        with ui.context.client.layout:
            dialog = ui.dialog()

        def _force() -> None:
            for entry, _ in conflicted:
                entry.override.force_cfr = False
                entry.override.optimize_seek = False
                if entry.override.freeze_segments:
                    for seg in entry.override.freeze_segments:
                        seg.remove = False
            dialog.close()
            self._apply_move_entries(moving_indices, target, target_idx, position)

        def _cancel() -> None:
            dialog.close()
            self._render_step3()

        with dialog, ui.card().classes("p-5 max-w-md w-full gap-3"):
            ui.label("無法套用免重新編碼的修復項目").classes(
                "text-base font-semibold text-slate-900"
            )
            for entry, reasons in conflicted[:5]:
                ui.label(f"• {entry.display_name}：{'、'.join(reasons)}").classes(
                    "text-xs vc-mono text-amber-800"
                )
            if len(conflicted) > 5:
                ui.label(f"…等共 {len(conflicted)} 部影片").classes("text-xs text-slate-500")
            ui.label("若強制移入「免重新編碼」，上述修復項目將會被取消。").classes(
                "text-xs text-slate-500"
            )
            with ui.row().classes("w-full justify-end gap-2 mt-1"):
                ui.button("取消移動", on_click=_cancel).props("outline dense no-caps")
                ui.button("仍要移入並略過修復", on_click=_force).props(
                    "unelevated dense no-caps color=warning"
                )
        dialog.open()

    def _render_step3(self) -> None:
        selected = [e for e in self.draft_entries if e.selected and not e.error]
        has_makemkv = any(e.bluray_engine == "makemkv" for e in selected)
        self.makemkv_direct_row.set_visibility(has_makemkv)
        self._step3_selected_indices = {
            i for i in self._step3_selected_indices
            if 0 <= i < len(self.draft_entries) and self.draft_entries[i].selected and not self.draft_entries[i].error
        }
        sel_cnt = len(self._step3_selected_indices)
        if sel_cnt > 0:
            self.step3_selection_label.set_text(
                f"已選 {sel_cnt} 部影片（拖曳任一已勾選方塊即可整批移動）"
            )
            self.step3_selection_bar.set_visibility(True)
        else:
            self.step3_selection_bar.set_visibility(False)

        render_profile_board(
            container=self.profile_board_container,
            profiles=self.profiles,
            entries=self.draft_entries,
            expanded_ids=self._expanded_profiles,
            selected_indices=self._step3_selected_indices,
            preview_registry=self.preview_registry,
            gpu_available=self._gpu_available_ui,
            usable_gpu_encoders=self._usable_gpu_encoders_ui,
            default_ext=str(self.extension_select.value or self.settings.extension or ".mp4"),
            on_toggle_expand=self._toggle_profile_expand,
            on_profile_changed=self._on_profile_structural_changed,
            on_profile_value_changed=self._persist_profiles,
            on_delete_profile=self._delete_profile,
            on_toggle_select=self._toggle_step3_select,
            on_link_adjacent=self._link_adjacent_entries,
            on_unmerge_group=self._unmerge_group,
        )

    def _go_step4(self) -> None:
        settings = self._collect_settings()
        valid = [e for e in self.draft_entries if e.selected and not e.error]
        if not valid:
            ui.notify("請至少勾選一個有效的項目再繼續。", type="warning")
            return
        profile_map = {p.id: p for p in self.profiles}
        for e in valid:
            prof = profile_map.get(e.override.profile_id)
            eff_s, is_copy = apply_profile_to_settings(settings, prof)
            if e.bluray_engine == "makemkv" and settings.makemkv_direct_mkv:
                continue
            if not is_copy and not settings.is_ts_stream_copy():
                err = validate_bitrate_settings(eff_s)
                if err:
                    prefix = f"「{prof.name}」：" if prof else ""
                    ui.notify(f"{prefix}{err}", type="warning")
                    return
        self.max_unlocked_step = max(self.max_unlocked_step, 4)
        self._show_step(4)

    # ------------------------------------------------------------------
    # Step 4: Grouped Confirmation & Progress
    # ------------------------------------------------------------------
    def _build_step4(self) -> None:
        with ui.column().classes("w-full gap-4") as self.confirm_card:
            ui.label("步驟 4：確認分組並開始轉檔").classes(
                "text-base font-semibold text-slate-900"
            )
            self.confirm_summary_container = ui.column().classes("w-full gap-3")
            with ui.row().classes(
                "w-full items-center justify-between pt-2 border-t border-slate-100"
            ):
                ui.button(
                    "返回調整分組", icon="arrow_back", on_click=lambda: self._show_step(3)
                ).props("outline no-caps").classes("text-xs px-4 text-slate-700")
                self.start_btn = ui.button(
                    "開始批次轉檔", icon="play_arrow", on_click=self._on_start_clicked
                ).props("no-caps unelevated color=primary").classes("px-6 py-2 text-sm font-medium")

        with ui.column().classes("w-full gap-4") as self.progress_card:
            with ui.element("div").classes(
                "relative overflow-hidden w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 pt-5 space-y-3"
            ):
                with ui.element("div").classes("vc-overall-topline-track"):
                    self.overall_topline_fill = ui.element("div").classes(
                        "vc-overall-topline-fill"
                    )

                with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                    with ui.column().classes("gap-0"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label("目前檔案進度").classes(
                                "text-sm font-semibold text-slate-900"
                            )
                            self.overall_text_label = ui.label(
                                "整體進度 0.0% (0/0)"
                            ).classes("text-xs text-slate-500 vc-mono")
                        self.stage_label = ui.label("待命中").classes("text-xs text-slate-500")
                    with ui.row().classes("items-center gap-4 text-xs vc-mono text-slate-600"):
                        self.speed_label = ui.label("速度: —")
                        self.eta_label = ui.label("預估剩餘: —")
                        self.current_pct_label = ui.label("0.0%").classes(
                            "text-blue-600 font-semibold"
                        )

                with ui.element("div").classes("vc-progress-track"):
                    self.current_progress_fill = ui.element("div").classes(
                        "vc-progress-fill"
                    )

                with ui.row().classes("w-full items-center justify-between gap-2 pt-1 flex-wrap"):
                    self.current_file_label = ui.label("目前檔案：尚未開始").classes(
                        "text-xs text-slate-500"
                    )
                    with ui.row().classes("items-center gap-2"):
                        self.stop_btn = ui.button(
                            "停止轉檔", icon="stop", on_click=self._confirm_stop
                        ).props("no-caps unelevated color=negative dense").classes("text-xs px-3.5")
                        self.new_batch_btn = ui.button(
                            "開始新批次", icon="refresh", on_click=self._reset_for_new_batch
                        ).props("outline no-caps dense").classes("text-xs px-3.5 text-slate-700")

            with ui.element("div").classes(
                "w-full rounded-xl border border-slate-200 overflow-hidden bg-white"
            ):
                with ui.row().classes(
                    "w-full px-4 py-2.5 border-b border-slate-100 items-center justify-between"
                ):
                    self.queue_header_label = ui.label("轉檔佇列 (0 個項目)").classes(
                        "text-sm font-semibold text-slate-900"
                    )
                    with ui.row().classes("items-center gap-3 text-xs"):
                        self.stat_ok_label = ui.label("成功 0").classes("text-emerald-600 vc-mono")
                        self.stat_fail_label = ui.label("失敗 0").classes("text-rose-600 vc-mono")
                self.queue_container = ui.column().classes(
                    "w-full divide-y divide-slate-100 gap-0"
                )

    def _group_profile_runs(self, members: List[DraftEntry]) -> List[List[DraftEntry]]:
        runs: List[List[DraftEntry]] = []
        for entry in members:
            gid = (entry.override.merge_group_id or "").strip()
            if gid and runs and (runs[-1][0].override.merge_group_id or "").strip() == gid:
                runs[-1].append(entry)
            else:
                runs.append([entry])
        return runs

    def _render_confirm_summary(self) -> None:
        settings = self._collect_settings()
        valid = [e for e in self.draft_entries if e.selected and not e.error]
        default_ext = settings.extension
        out_desc = settings.output_folder or "原目錄子資料夾"

        self.confirm_summary_container.clear()
        with self.confirm_summary_container:
            total_jobs = 0
            for profile in self.profiles:
                members = [
                    e for e in valid if (e.override.profile_id or "gpu_balanced") == profile.id
                ]
                total_jobs += len(self._group_profile_runs(members))

            with ui.row().classes(
                "w-full rounded-xl border border-slate-200 bg-slate-50/60 px-4 py-3 text-xs vc-mono gap-x-6 gap-y-1 flex-wrap"
            ):
                ui.label(f"輸入檔案：{len(valid)}")
                ui.label(f"輸出任務：{total_jobs}")
                ui.label(f"預設輸出：{out_desc}")
                ui.label(f"預設格式：{default_ext}")
                ui.label(f"同名處理：{'自動改名' if settings.no_overwrite else '覆寫'}")

            for profile in self.profiles:
                members = [
                    e
                    for e in valid
                    if (e.override.profile_id or "gpu_balanced") == profile.id
                ]
                if not members:
                    continue
                runs = self._group_profile_runs(members)
                with ui.column().classes(
                    "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 gap-2"
                ):
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap text-xs"):
                        with ui.row().classes("items-center gap-2"):
                            dot = ui.element("span").classes("w-2.5 h-2.5 rounded-full shrink-0")
                            dot.style(f"background-color: {profile.color};")
                            ui.label(profile.name).classes("font-semibold text-slate-900")
                            ui.label(
                                format_profile_summary(profile, self._gpu_available_ui, default_ext)
                            ).classes("vc-mono text-slate-500")
                        ui.label(f"{len(runs)} 個輸出").classes("vc-mono text-slate-600")

                    for run_items in runs:
                        if len(run_items) >= 2:
                            chain = " → ".join(e.display_name for e in run_items)
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 px-3 py-1.5 rounded-lg bg-blue-50 border border-blue-200 text-xs"
                            ):
                                ui.label(f"🔗 合併 {len(run_items)} 段：{chain}").classes(
                                    "font-medium text-blue-900 truncate flex-1 vc-selectable"
                                )
                                ui.label("輸出成 1 個檔案").classes("vc-mono text-blue-700 shrink-0")
                            continue

                        entry = run_items[0]
                        tags: List[str] = []
                        if entry.override.fix_timeline:
                            tags.append("整理時間軸")
                        if entry.override.force_cfr:
                            tags.append(
                                f"CFR {entry.override.cfr_fps}" if entry.override.cfr_fps else "CFR"
                            )
                        if entry.override.optimize_seek:
                            tags.append(f"短GOP {profile.gop_seconds:g}s")
                        frz_cnt = count_active_freeze_segments(
                            entry.override,
                            entry.duration,
                            float(settings.freeze_keep_margin or 0.0),
                        )
                        if frz_cnt:
                            tags.append(f"剪除凍結 {frz_cnt} 段")
                        if entry.override.trim_enabled:
                            tags.append("裁剪")
                        if entry.override.subtitle_path:
                            tags.append("硬字幕" if entry.override.subtitle_mode == "hard" else "外掛軟字幕")

                        with ui.row().classes(
                            "w-full items-center justify-between gap-2 px-3 py-1.5 rounded-lg bg-white border border-slate-200 text-xs"
                        ):
                            ui.label(entry.display_name).classes(
                                "font-medium text-slate-800 truncate flex-1 vc-selectable"
                            )
                            ui.label(" · ".join(tags) or "無額外修復").classes(
                                "vc-mono text-slate-500 shrink-0"
                            )

    def _sync_step4_visibility(self) -> None:
        snap = self.manager.get_snapshot()
        show_progress = snap.running or snap.finished
        self.confirm_card.set_visibility(not show_progress)
        self.progress_card.set_visibility(show_progress)

    def _reset_for_new_batch(self) -> None:
        self._diag_cancel_event.set()
        self.manager.reset_for_new_batch()
        self.manager.iso_mounts.dismount_all()
        self.preview_registry.clear()
        self.draft_entries = []
        self._queue_row_keys = []
        self._queue_row_refs = {}
        self._last_finished_notified = False
        self.queue_container.clear()
        self.input_paths_area.set_value("")
        self.max_unlocked_step = 1
        self._show_step(1)
        self.confirm_card.set_visibility(True)
        self.progress_card.set_visibility(False)

    # ------------------------------------------------------------------
    # Settings & Sync
    # ------------------------------------------------------------------
    def _collect_settings(self) -> ConversionSettings:
        minlen_val = self.makemkv_minlen_input.value
        safe_minlen = max(0, min(86400, int(minlen_val))) if minlen_val is not None else 0
        return ConversionSettings(
            mode=str(self.mode_toggle.value or "normal"),
            ts_copy=bool(self.ts_copy_cb.value),
            bluray_engine=str(self.bluray_engine_select.value or "auto"),
            makemkv_temp_dir=(self.makemkv_temp_input.value or "").strip(),
            makemkv_min_length=safe_minlen,
            makemkv_direct_mkv=bool(self.makemkv_direct_cb.value),
            gop_warn_seconds=max(1.0, min(30.0, float(self.gop_warn_input.value or 4.0))),
            gop_seconds=max(0.5, min(10.0, float(self.gop_seconds_input.value or 2.0))),
            freeze_noise=max(0.0001, min(0.5, float(self.freeze_noise_input.value or 0.001))),
            freeze_duration=max(0.2, min(120.0, float(self.freeze_duration_input.value or 2.0))),
            freeze_keep_margin=max(0.0, min(30.0, float(self.freeze_keep_margin_input.value or 0.0))),
            extension=str(self.extension_select.value or ".mp4"),
            output_folder=(self.output_folder_input.value or "").strip(),
            keep_subtitles=bool(self.keep_subtitles_cb.value),
            no_overwrite=bool(self.no_overwrite_cb.value),
            use_gpu=self._gpu_available_ui,
            gpu_encoder=(
                self._usable_gpu_encoders_ui[0]
                if self._usable_gpu_encoders_ui
                else self.settings.gpu_encoder
            ),
        )

    def _on_setting_changed(self) -> None:
        self.settings = self._collect_settings()
        try:
            save_settings(self.settings, profiles=self.profiles)
        except OSError as exc:
            self.manager.append_log(f"警告：無法儲存設定檔 settings.json：{exc}")
        self._sync_step1_state()
        if self.current_step == 3:
            self._render_step3()

    def _sync_step1_state(self) -> None:
        mode = self.mode_toggle.value
        is_ts = mode == "ts"
        is_bluray = mode == "bluray"
        self.ts_copy_row.set_visibility(is_ts)
        self.bluray_panel.set_visibility(is_bluray)
        self.browse_btn.set_visibility(not is_bluray)
        self.browse_iso_btn.set_visibility(is_bluray)
        self.browse_bdmv_btn.set_visibility(is_bluray)
        self.scan_disc_btn.set_visibility(is_bluray)
        if is_ts:
            self.input_label.set_text("輸入包含 TS 檔的資料夾路徑")
            self.browse_btn.set_text("選擇資料夾...")
        elif is_bluray:
            self.input_label.set_text("輸入 ISO 檔、BDMV 資料夾或 disc:0 光碟機（每行一個）")
        else:
            self.input_label.set_text("輸入影片（每行一個完整路徑）")
            self.browse_btn.set_text("選擇影片檔案...")

        is_avi = (self.extension_select.value or "").lower() == ".avi"
        self.avi_warning_banner.set_visibility(is_avi)

    # ------------------------------------------------------------------
    # Event Handlers
    # ------------------------------------------------------------------
    async def _on_browse_input(self) -> None:
        if self.mode_toggle.value == "ts":
            folder = await run.io_bound(pick_folder, "選擇包含 TS 檔案的資料夾")
            if folder:
                self.input_paths_area.set_value(folder)
            return

        files = await run.io_bound(pick_video_files)
        if files:
            existing = [
                line.strip()
                for line in (self.input_paths_area.value or "").splitlines()
                if line.strip()
            ]
            seen = {os.path.normcase(os.path.abspath(p)) for p in existing}
            for f in files:
                key = os.path.normcase(os.path.abspath(f))
                if key not in seen:
                    existing.append(f)
                    seen.add(key)
            self.input_paths_area.set_value("\n".join(existing))

    async def _on_browse_iso(self) -> None:
        path = await run.io_bound(pick_iso_file)
        if path:
            existing = [
                line.strip()
                for line in (self.input_paths_area.value or "").splitlines()
                if line.strip()
            ]
            seen = {
                os.path.normcase(os.path.abspath(p))
                for p in existing
                if not p.startswith("disc:")
            }
            if os.path.normcase(os.path.abspath(path)) not in seen:
                existing.append(path)
            self.input_paths_area.set_value("\n".join(existing))

    async def _on_browse_bdmv(self) -> None:
        folder = await run.io_bound(pick_folder, "選擇藍光根目錄或 BDMV 資料夾")
        if folder:
            existing = [
                line.strip()
                for line in (self.input_paths_area.value or "").splitlines()
                if line.strip()
            ]
            seen = {
                os.path.normcase(os.path.abspath(p))
                for p in existing
                if not p.startswith("disc:")
            }
            if os.path.normcase(os.path.abspath(folder)) not in seen:
                existing.append(folder)
            self.input_paths_area.set_value("\n".join(existing))

    async def _on_browse_makemkv_temp(self) -> None:
        initial = (self.makemkv_temp_input.value or "").strip()
        folder = await run.io_bound(pick_folder, "選擇 MakeMKV 暫存資料夾", initial)
        if folder:
            self.makemkv_temp_input.set_value(folder)
            self._on_setting_changed()

    async def _on_scan_optical_drives(self) -> None:
        snap = self.manager.get_snapshot()
        if not snap.makemkv_available or not snap.makemkv_path:
            ui.notify("找不到內建 MakeMKV 元件，請重新偵測。", type="warning")
            return
        drives = await run.io_bound(list_optical_drives, snap.makemkv_path)
        if not drives:
            ui.notify("未偵測到可用的光碟機。", type="warning")
            return

        def _append_sources(selected_drives: List[Dict]) -> None:
            existing = [
                line.strip()
                for line in (self.input_paths_area.value or "").splitlines()
                if line.strip()
            ]
            added = 0
            for d in selected_drives:
                src = d["source"]
                if src not in existing:
                    existing.append(src)
                    added += 1
            self.input_paths_area.set_value("\n".join(existing))
            if added:
                ui.notify(f"已加入 {added} 台光碟機。", type="positive")

        if len(drives) == 1:
            _append_sources(drives)
            return

        selected_map = {d["source"]: True for d in drives}
        with ui.context.client.layout:
            dialog = ui.dialog()
        with dialog, ui.card().classes("p-5 max-w-md w-full gap-3"):
            ui.label("選擇要加入的光碟機").classes("text-base font-semibold text-slate-900")
            for d in drives:
                src = d["source"]
                ui.checkbox(
                    d["label"],
                    value=True,
                    on_change=lambda ev, s=src: selected_map.__setitem__(s, bool(ev.value)),
                ).classes("text-xs text-slate-700")
            with ui.row().classes("w-full justify-end gap-2 mt-2"):
                ui.button("取消", on_click=dialog.close).props("outline no-caps")
                ui.button(
                    "加入所選",
                    on_click=lambda: (
                        dialog.close(),
                        _append_sources([d for d in drives if selected_map.get(d["source"])]),
                    ),
                ).props("unelevated no-caps color=primary")
        dialog.open()

    async def _on_browse_output(self) -> None:
        initial = (self.output_folder_input.value or "").strip()
        folder = await run.io_bound(pick_folder, "選擇輸出資料夾", initial)
        if folder:
            self.output_folder_input.set_value(folder)
            self._on_setting_changed()

    async def _on_export_log(self) -> None:
        default_name = datetime.now().strftime("conversion_log_%Y%m%d_%H%M%S.txt")
        base_dir = (self.output_folder_input.value or "").strip() or os.path.expanduser("~")
        path = await run.io_bound(pick_save_log_path, base_dir, default_name)
        if not path:
            return
        _, lines = self.manager.get_logs()
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines))
            ui.notify(f"日誌已儲存至：{path}", type="positive")
        except OSError as exc:
            ui.notify(f"無法寫入日誌檔案：{exc}", type="negative")

    def _on_retry_gpu(self) -> None:
        self._gpu_applied_once = False
        self.manager.start_gpu_probe()

    def _on_start_clicked(self) -> None:
        self._diag_cancel_event.set()
        settings = self._collect_settings()
        try:
            save_settings(settings, profiles=self.profiles)
        except OSError:
            pass

        valid = [e for e in self.draft_entries if e.selected and not e.error]
        if not valid:
            ui.notify("沒有可轉檔的有效檔案。", type="warning")
            return

        profile_map = {p.id: p for p in self.profiles}
        avi_warning = None
        for e in valid:
            prof = profile_map.get(e.override.profile_id)
            eff_s, is_copy = apply_profile_to_settings(settings, prof)
            if not (e.bluray_engine == "makemkv" and settings.makemkv_direct_mkv):
                w = container_compatibility_warning(eff_s)
                if w:
                    avi_warning = w
                    break

        if avi_warning:
            with ui.dialog() as dialog, ui.card().classes("p-5 max-w-md"):
                ui.label("格式相容性提醒").classes("text-base font-semibold text-slate-900")
                ui.label(f"{avi_warning}\n\n仍要繼續嗎？").classes(
                    "text-sm text-slate-600 whitespace-pre-line mt-2"
                )
                with ui.row().classes("w-full justify-end gap-2 mt-4"):
                    ui.button("取消", on_click=dialog.close).props("outline no-caps")
                    ui.button(
                        "仍要繼續",
                        on_click=lambda: (dialog.close(), self._launch_batch(valid, settings)),
                    ).props("unelevated no-caps color=warning")
            dialog.open()
            return

        self._launch_batch(valid, settings)

    def _launch_batch(self, valid: List[DraftEntry], settings: ConversionSettings) -> None:
        paths: List[str] = []
        overrides: List[FileOverride] = []
        bluray_specs: List[Dict] = []

        # Emit jobs grouped by profile and consecutive merge_group_id so merged
        # adjacent videos become one output job in the exact dragged order.
        for profile in self.profiles:
            members = [
                e for e in valid if (e.override.profile_id or "gpu_balanced") == profile.id
            ]
            for run_items in self._group_profile_runs(members):
                if len(run_items) >= 2:
                    first = run_items[0]
                    paths.append(first.path)
                    overrides.append(first.override)
                    disp = f"{first.display_name} 等 {len(run_items)} 段合併"
                    bluray_specs.append(
                        {
                            "display_name": disp,
                            "merge_paths": [e.path for e in run_items],
                            "merge_overrides": [e.override for e in run_items],
                        }
                    )
                else:
                    e = run_items[0]
                    paths.append(e.path)
                    overrides.append(e.override)
                    bluray_specs.append(
                        {
                            "bluray_engine": e.bluray_engine,
                            "bluray_source": e.bluray_source,
                            "bluray_title_id": e.bluray_title_id,
                            "bluray_size_bytes": e.bluray_size_bytes,
                            "display_name": e.display_name,
                        }
                    )

        error = self.manager.start_batch(
            paths,
            settings,
            overrides=overrides,
            bluray_specs=bluray_specs,
            profiles=self.profiles,
        )
        if error:
            ui.notify(error, type="warning")
            return
        self._last_finished_notified = False
        self.confirm_card.set_visibility(False)
        self.progress_card.set_visibility(True)

    def _confirm_stop(self) -> None:
        with ui.dialog() as dialog, ui.card().classes("p-5 max-w-sm"):
            ui.label("停止轉檔").classes("text-base font-semibold text-slate-900")
            ui.label("確定要停止目前的轉檔嗎？剩餘的檔案將不會處理。").classes(
                "text-sm text-slate-600 mt-2"
            )
            with ui.row().classes("w-full justify-end gap-2 mt-4"):
                ui.button("取消", on_click=dialog.close).props("outline no-caps")
                ui.button(
                    "確定停止",
                    on_click=lambda: (dialog.close(), self.manager.request_stop()),
                ).props("unelevated no-caps color=negative")
        dialog.open()

    # ------------------------------------------------------------------
    # Periodic Polling (BatchManager + background Step 2 diagnostics)
    # ------------------------------------------------------------------
    def _refresh_from_manager(self) -> None:
        snap = self.manager.get_snapshot()

        if snap.gpu_probing:
            self.gpu_badge.classes(
                replace="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                "bg-amber-50 text-amber-700 border border-amber-200 font-medium"
            )
            self.gpu_badge_dot.classes(replace="w-2 h-2 rounded-full bg-amber-500")
            self.gpu_badge_text.set_text("NVENC 偵測中...")
            self.gpu_retry_btn.disable()
        elif snap.gpu_available:
            self._gpu_available_ui = True
            self._usable_gpu_encoders_ui = list(snap.usable_gpu_encoders)
            self.gpu_badge.classes(
                replace="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                "bg-emerald-50 text-emerald-700 border border-emerald-200 font-medium"
            )
            self.gpu_badge_dot.classes(replace="w-2 h-2 rounded-full bg-emerald-500")
            self.gpu_badge_text.set_text(f"NVENC 可用 ({len(snap.usable_gpu_encoders)})")
            self.gpu_retry_btn.enable()
            if not self._gpu_applied_once:
                self._gpu_applied_once = True
                # Only fall back if a profile requests a GPU encoder that is not usable;
                # preserve persisted CPU (libx264) or valid GPU choices.
                for prof in self.profiles:
                    if not prof.is_copy and prof.use_gpu:
                        if prof.gpu_encoder not in snap.usable_gpu_encoders:
                            prof.gpu_encoder = snap.usable_gpu_encoders[0]
                if self.current_step == 3:
                    self._render_step3()
        else:
            self._gpu_available_ui = False
            self._usable_gpu_encoders_ui = []
            self.gpu_badge.classes(
                replace="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                "bg-rose-50 text-rose-700 border border-rose-200 font-medium"
            )
            self.gpu_badge_dot.classes(replace="w-2 h-2 rounded-full bg-rose-500")
            self.gpu_badge_text.set_text("NVENC 不可用 (CPU)")
            self.gpu_retry_btn.enable()
            if not self._gpu_applied_once:
                self._gpu_applied_once = True
                if self.current_step == 3:
                    self._render_step3()

        if snap.makemkv_probing:
            self.makemkv_status_label.set_text("MakeMKV 偵測中...")
            self.makemkv_retry_btn.disable()
            self.scan_disc_btn.disable()
        elif snap.makemkv_available:
            self.makemkv_status_label.set_text(f"✓ 已載入內建 MakeMKV：{snap.makemkv_version}")
            self.makemkv_status_label.classes(replace="text-xs text-emerald-700 font-medium")
            self.makemkv_retry_btn.enable()
            self.scan_disc_btn.enable()
        else:
            self.makemkv_status_label.set_text(
                "找不到內建 MakeMKV 元件（無加密 ISO 可直接使用；加密藍光需要內建 MakeMKV）"
            )
            self.makemkv_status_label.classes(replace="text-xs text-amber-700")
            self.makemkv_retry_btn.enable()
            self.scan_disc_btn.disable()

        # Refresh Step 2 live; only refresh Step 3 when a phase/assignment actually changes
        # so freeze-scan percentage ticks never cancel an active drag-and-drop operation.
        if self._diag_dirty:
            self._diag_dirty = False
            if self.current_step == 2:
                self._render_file_list()
        if self._diag_profile_dirty:
            self._diag_profile_dirty = False
            if self.current_step == 3:
                self._render_step3()

        # Global status pill
        if snap.running:
            self.status_pill.set_text("停止中..." if snap.stop_requested else "轉檔中")
            self.status_pill.classes(
                replace="text-xs px-2.5 py-1 rounded-full bg-blue-50 text-blue-700 "
                "border border-blue-200 font-medium"
            )
            if snap.stop_requested:
                self.stop_btn.disable()
            else:
                self.stop_btn.enable()
            self.new_batch_btn.disable()
        elif snap.finished and snap.interrupted:
            self.status_pill.set_text("已停止")
            self.status_pill.classes(
                replace="text-xs px-2.5 py-1 rounded-full bg-rose-50 text-rose-700 "
                "border border-rose-200 font-medium"
            )
            self.stop_btn.disable()
            self.new_batch_btn.enable()
        elif snap.finished:
            self.status_pill.set_text("已完成")
            self.status_pill.classes(
                replace="text-xs px-2.5 py-1 rounded-full bg-emerald-50 text-emerald-700 "
                "border border-emerald-200 font-medium"
            )
            self.stop_btn.disable()
            self.new_batch_btn.enable()
        else:
            self.status_pill.set_text("待命")
            self.status_pill.classes(
                replace="text-xs px-2.5 py-1 rounded-full bg-slate-100 text-slate-600 "
                "border border-slate-200 font-medium"
            )
            self.stop_btn.disable()
            self.new_batch_btn.enable()

        done_count = snap.success_count + snap.failed_count
        self.stage_label.set_text(snap.stage_text)
        self.overall_text_label.set_text(
            f"整體進度 {snap.overall_percent:.1f}% ({done_count}/{snap.total_files})"
        )
        self.overall_topline_fill.style(f"width: {snap.overall_percent:.2f}%")
        self.current_progress_fill.style(f"width: {snap.current_file_percent:.2f}%")
        self.current_pct_label.set_text(f"{snap.current_file_percent:.1f}%")
        self.speed_label.set_text(
            f"速度: {snap.current_speed:.2f}x" if snap.current_speed > 0 else "速度: —"
        )
        self.eta_label.set_text(f"預估剩餘: {snap.eta_text}")
        if snap.current_file_name:
            self.current_file_label.set_text(
                f"目前檔案：{snap.current_file_name} ({snap.current_file_percent:.1f}%)"
            )
        else:
            self.current_file_label.set_text("目前檔案：尚未開始")

        if snap.running:
            new_title = f"[{snap.overall_percent:.0f}%] Video Converter"
        elif snap.finished and not snap.interrupted:
            new_title = "[完成] Video Converter"
        else:
            new_title = "Video Converter - GPU 影片縮放轉檔工具"
        if new_title != self._last_title:
            self._last_title = new_title
            ui.run_javascript(f"document.title = {new_title!r};")

        if bool(snap.running) != self._last_converting_flag:
            self._last_converting_flag = bool(snap.running)
            js_flag = "true" if self._last_converting_flag else "false"
            ui.run_javascript(f"window.__vc_converting = {js_flag};")

        self.queue_header_label.set_text(f"轉檔佇列 ({snap.total_files} 個項目)")
        self.stat_ok_label.set_text(f"成功 {snap.success_count}")
        self.stat_fail_label.set_text(f"失敗 {snap.failed_count}")
        if self.current_step == 4:
            self._render_queue(snap.jobs)

        if snap.log_version != self._last_log_version:
            version, lines = self.manager.get_logs()
            self._last_log_version = version
            self._cached_logs = lines
            if self.log_dialog and self.log_dialog.value:
                self._render_logs()

        if snap.finished and not self._last_finished_notified and snap.summary_text:
            self._last_finished_notified = True
            ui.notify(
                snap.summary_text,
                type="warning" if snap.interrupted or snap.failed_count else "positive",
            )

    def _reveal_output_path(self, output_path: str) -> None:
        if not output_path:
            return
        norm_path = os.path.normpath(output_path)
        if sys.platform == "win32":
            if os.path.isfile(norm_path):
                subprocess.Popen(["explorer", "/select,", norm_path])
            else:
                target_dir = os.path.dirname(norm_path)
                if os.path.isdir(target_dir):
                    os.startfile(target_dir)
        else:
            target_dir = os.path.dirname(norm_path)
            if os.path.isdir(target_dir):
                subprocess.Popen(["xdg-open", target_dir])

    def _render_queue(self, jobs: List[JobItem]) -> None:
        keys = [job.index for job in jobs]
        if keys != self._queue_row_keys:
            self.queue_container.clear()
            self._queue_row_refs = {}
            self._queue_row_keys = list(keys)
            with self.queue_container:
                for job in jobs:
                    with ui.row().classes(
                        "w-full px-4 py-3 items-center justify-between gap-3 text-xs"
                    ):
                        with ui.row().classes("items-center gap-3 flex-1 min-w-0 no-wrap"):
                            ui.label(str(job.index)).classes("vc-mono text-slate-400 w-5")
                            with ui.column().classes("gap-0.5 flex-1 min-w-0"):
                                with ui.row().classes("items-center gap-2 min-w-0"):
                                    ui.label(job.display_name).classes(
                                        "font-medium text-slate-800 truncate vc-selectable"
                                    )
                                    if job.profile_name:
                                        p_badge = ui.label(job.profile_name).classes(
                                            "text-[11px] px-1.5 py-0.5 rounded-full border shrink-0"
                                        )
                                        if job.profile_color:
                                            p_badge.style(
                                                f"color: {job.profile_color}; border-color: {job.profile_color}66; background-color: {job.profile_color}14;"
                                            )
                                sub_lbl = ui.label(job.settings_summary).classes(
                                    "vc-mono text-slate-500 truncate w-full vc-selectable"
                                )
                        with ui.row().classes("items-center gap-2.5 shrink-0"):
                            info_btn = (
                                ui.button(
                                    icon="info_outline",
                                    on_click=lambda idx=job.index: self._open_queue_info(idx),
                                )
                                .props("flat round dense color=primary size=sm")
                                .tooltip("檢視影片資訊")
                            )
                            open_btn = (
                                ui.button(
                                    "開啟位置",
                                    icon="folder_open",
                                    on_click=lambda idx=job.index: self._reveal_output_path(
                                        self._queue_row_refs.get(idx, {}).get("output_path", "")
                                    ),
                                )
                                .props("outline dense no-caps size=sm")
                                .classes("text-xs px-2.5 text-slate-700 border-slate-300")
                            )
                            open_btn.set_visibility(False)
                            pct_lbl = ui.label(f"{job.progress:.1f}%").classes(
                                "vc-mono text-slate-600 w-12 text-right"
                            )
                            badge_lbl = ui.label("等待中").classes(
                                "px-2 py-0.5 rounded-full font-medium bg-slate-100 text-slate-600"
                            )
                    self._queue_row_refs[job.index] = {
                        "sub": sub_lbl,
                        "pct": pct_lbl,
                        "badge": badge_lbl,
                        "info_btn": info_btn,
                        "open_btn": open_btn,
                        "source_path": job.path,
                        "display_name": job.display_name,
                        "output_path": job.output_path,
                    }

        for job in jobs:
            ref = self._queue_row_refs.get(job.index)
            if not ref:
                continue
            ref["output_path"] = job.output_path
            ref["source_path"] = job.path
            ref["display_name"] = job.display_name
            label_text, badge_cls = STATUS_BADGE_MAP.get(
                job.status, ("等待中", "bg-slate-100 text-slate-600")
            )
            detail_text = (
                f"失敗：{job.message}"
                if job.status == "failed" and job.message
                else (job.settings_summary or "—")
            )
            ref["sub"].set_text(detail_text)
            ref["pct"].set_text(f"{job.progress:.1f}%")
            ref["badge"].set_text(label_text)
            ref["badge"].classes(replace=f"px-2 py-0.5 rounded-full font-medium {badge_cls}")
            ref["open_btn"].set_visibility(job.status == "success" and bool(job.output_path))
            has_inspectable = os.path.isfile(job.path) or (
                job.status == "success" and bool(job.output_path) and os.path.isfile(job.output_path)
            )
            ref["info_btn"].set_visibility(has_inspectable)

    def _open_queue_info(self, job_index: int) -> None:
        ref = self._queue_row_refs.get(job_index)
        if not ref:
            return
        open_info_dialog(
            video_path=ref.get("source_path", ""),
            display_name=ref.get("display_name", ""),
            output_path=ref.get("output_path", ""),
        )

    def _render_logs(self) -> None:
        keyword = (self.log_filter_input.value or "").strip().lower()
        lines = (
            [line for line in self._cached_logs if keyword in line.lower()]
            if keyword
            else self._cached_logs
        )
        content = "\n".join(lines) if lines else "（無符合條件的日誌）"
        self.log_pre.set_content(html.escape(content))
        if self.auto_scroll_cb.value:
            ui.run_javascript(
                "const el = document.querySelector('.vc-log-box'); if (el) el.scrollTop = el.scrollHeight;"
            )


def create_app(manager: BatchManager, preview_registry: PreviewRegistry) -> None:
    """Register the root NiceGUI wizard page."""

    @ui.page("/")
    def index() -> None:
        VideoConverterApp(manager, preview_registry).build()
