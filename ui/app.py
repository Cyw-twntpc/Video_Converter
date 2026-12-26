"""NiceGUI 4-step guided wizard frontend for Video Converter."""

import html
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List

from nicegui import run, ui

from core.batch_manager import BatchManager
from core.ffmpeg_builder import (
    compute_effective_duration,
    container_compatibility_warning,
    validate_bitrate_settings,
)
from core.iso_mount import inspect_bdmv_root
from core.makemkv import (
    format_makemkv_source,
    list_optical_drives,
    scan_makemkv_titles,
)
from core.models import (
    CPU_PRESET_MAP,
    GPU_PRESET_MAP,
    OUTPUT_EXTENSIONS,
    QUALITY_LEVELS,
    ConversionSettings,
    FileOverride,
    JobItem,
)
from core.preview import PreviewRegistry, format_timecode
from core.settings import load_settings, save_settings
from ui.native_dialogs import (
    pick_folder,
    pick_iso_file,
    pick_save_log_path,
    pick_video_files,
)
from ui.subtitle_dialog import open_subtitle_dialog
from ui.theme import apply_light_theme
from ui.trim_dialog import open_trim_dialog
from utils.ffmpeg import get_ts_folder_info, get_video_info

STATUS_BADGE_MAP: Dict[str, tuple] = {
    "pending": ("等待中", "bg-slate-100 text-slate-600"),
    "probing": ("探測中", "bg-amber-50 text-amber-700 border border-amber-200"),
    "ripping": ("解封裝中", "bg-cyan-50 text-cyan-700 border border-cyan-200"),
    "pass1": ("Pass 1/2", "bg-blue-50 text-blue-700 border border-blue-200"),
    "pass2": ("Pass 2/2", "bg-indigo-50 text-indigo-700 border border-indigo-200"),
    "running": ("轉檔中", "bg-blue-50 text-blue-700 border border-blue-200"),
    "success": ("完成", "bg-emerald-50 text-emerald-700 border border-emerald-200"),
    "failed": ("失敗", "bg-rose-50 text-rose-700 border border-rose-200"),
    "stopped": ("已停止", "bg-rose-50 text-rose-700 border border-rose-200"),
}

STEP_LABELS = [
    (1, "選擇來源"),
    (2, "檔案清單"),
    (3, "輸出與編碼"),
    (4, "確認與進度"),
]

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


@dataclass
class DraftEntry:
    """Represents one probed file/folder/Blu-ray title entry during wizard steps 1–3."""

    path: str
    display_name: str
    duration: float = 0.0
    width: int = 0
    height: int = 0
    codec: str = ""
    error: str = ""
    subtitle_streams: List[Dict] = field(default_factory=list)
    override: FileOverride = field(default_factory=FileOverride)
    selected: bool = True
    bluray_engine: str = ""  # "" | "makemkv" | "direct"
    bluray_source: str = ""
    bluray_title_id: int | None = None
    bluray_size_bytes: int = 0
    bluray_chapters: int = 0


class VideoConverterApp:
    """Encapsulates the 4-step wizard UI and binds it to BatchManager."""

    def __init__(self, manager: BatchManager, preview_registry: PreviewRegistry) -> None:
        self.manager = manager
        self.preview_registry = preview_registry
        self.settings: ConversionSettings = load_settings()
        self.saved_gpu_preference: bool = self.settings.use_gpu
        self.saved_gpu_encoder: str = self.settings.gpu_encoder
        self._gpu_applied_once = False
        self._suppress_settings_sync = False
        self._last_log_version = -1
        self._last_finished_notified = False
        self._cached_logs: List[str] = []
        self._queue_row_refs: Dict[int, dict] = {}
        self._queue_row_keys: List[int] = []
        self._last_title: str = ""
        self._last_converting_flag: bool = False

        # Wizard state
        self.current_step: int = 1
        self.max_unlocked_step: int = 1
        self.draft_entries: List[DraftEntry] = []
        self._probing_draft = False

        # Header & log drawer refs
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

        # Step 1 widgets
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
        self.step1_next_btn = None

        # Step 2 widgets
        self.file_list_container = None
        self.step2_summary_label = None
        self.step2_next_btn = None

        # Step 3 widgets
        self.output_folder_input = None
        self.extension_select = None
        self.makemkv_direct_row = None
        self.makemkv_direct_cb = None
        self.no_overwrite_cb = None
        self.avi_warning_banner = None
        self.encode_card = None
        self.use_gpu_cb = None
        self.gpu_encoder_wrap = None
        self.gpu_encoder_select = None
        self.preset_select = None
        self.preset_hint = None
        self.target_side_input = None
        self.keep_res_cb = None
        self.keep_subtitles_cb = None
        self.rate_card = None
        self.pass_mode_toggle = None
        self.singlepass_panel = None
        self.rate_mode_toggle = None
        self.crf_fields = None
        self.crf_input = None
        self.crf_maxrate_input = None
        self.crf_bufsize_input = None
        self.vbr_fields = None
        self.vbr_target_input = None
        self.vbr_min_input = None
        self.vbr_max_input = None
        self.vbr_buf_input = None
        self.twopass_panel = None
        self.bitrate_2pass_input = None
        self.twopass_gpu_note = None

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

        with ui.column().classes("w-full max-w-5xl mx-auto px-4 sm:px-6 py-5 gap-4"):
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

        self._sync_ui_state()
        self._show_step(1)
        # Warn before closing the tab while a conversion is actively running.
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
                    ui.label("四步精靈流程 · 外掛字幕與精準時間軸裁剪").classes(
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
                        placeholder="搜尋關鍵字（例如 NVENC、錯誤、字幕、裁剪）...",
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
            self._sync_ui_state()
        elif step == 4:
            self._render_confirm_summary()
            self._sync_step4_visibility()

    # ------------------------------------------------------------------
    # Step 1: Source & Mode
    # ------------------------------------------------------------------
    def _build_step1(self) -> None:
        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("步驟 1：選擇來源與模式").classes("text-base font-semibold text-slate-900")
                ui.label("選擇一般批次影片，或合併整個 TS 資料夾。").classes(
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
                .props("outlined dense rows=6")
                .classes("w-full text-xs vc-mono")
            )

        with ui.row().classes("w-full justify-end pt-2 border-t border-slate-100"):
            self.step1_next_btn = ui.button(
                "下一步：設定檔案清單", on_click=self._go_step2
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
                if (
                    cached is not None
                    and cached.duration > 0
                    and os.path.isdir(p) == is_ts
                ):
                    new_entries.append(cached)
                    continue

                if is_ts:
                    info, _, err = await run.io_bound(get_ts_folder_info, p)
                else:
                    info, err = await run.io_bound(get_video_info, p)

                entry = DraftEntry(path=p, display_name=os.path.basename(p) or p)
                if err or not info:
                    entry.error = err or "無法取得影片資訊"
                else:
                    entry.duration = float(info.get("duration") or 0.0)
                    entry.width = int(info.get("width") or 0)
                    entry.height = int(info.get("height") or 0)
                    entry.codec = str(info.get("codec") or "")
                    entry.subtitle_streams = list(info.get("subtitle_streams") or [])
                new_entries.append(entry)

            self.draft_entries = new_entries
            self.max_unlocked_step = max(self.max_unlocked_step, 2)
            self._show_step(2)
        finally:
            self._probing_draft = False
            self.step1_next_btn.enable()
            self.step1_next_btn.set_text("下一步：設定檔案清單")

    async def _probe_bluray_sources(self, raw_paths: List[str]) -> None:
        """Mount/scan Blu-ray ISO, BDMV folder, or optical disc sources into DraftEntry items."""
        snap = self.manager.get_snapshot()
        engine_pref = str(self.bluray_engine_select.value or "auto")
        min_len = int(self.makemkv_minlen_input.value or 0)

        self._probing_draft = True
        self.step1_next_btn.disable()
        self.step1_next_btn.set_text("正在掃描藍光 / ISO...")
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
                            # A short main feature/test disc can be hidden by the
                            # minimum-length filter; fall back to showing all titles.
                            titles, has_aacs = await run.io_bound(
                                inspect_bdmv_root, mount_root, True, 0, 12
                            )
                            if titles:
                                self.manager.append_log(
                                    f"找不到片長至少 {min_len} 秒的標題，已改為顯示全部標題。"
                                )
                        if titles:
                            for t_idx, title in enumerate(titles):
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
                                DraftEntry(
                                    path=raw,
                                    display_name=os.path.basename(raw) or raw,
                                    error=msg,
                                )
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
                                error="此藍光來源需要 MakeMKV，但找不到內建 MakeMKV 元件，請確認封裝檔案完整後按「重新偵測 MakeMKV」。",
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
                    if min_len > 0 and all(t.duration < min_len for t in titles):
                        self.manager.append_log(
                            f"找不到片長至少 {min_len} 秒的標題，已改為顯示全部標題。"
                        )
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
        finally:
            self._probing_draft = False
            self.step1_next_btn.enable()
            self.step1_next_btn.set_text("下一步：設定檔案清單")

    # ------------------------------------------------------------------
    # Step 2: File List (Per-file Subtitle & Trim)
    # ------------------------------------------------------------------
    def _build_step2(self) -> None:
        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
            with ui.column().classes("gap-0"):
                ui.label("步驟 2：檔案清單（個別設定）").classes(
                    "text-base font-semibold text-slate-900"
                )
                ui.label("可針對每個檔案單獨掛載字幕檔（軟/硬字幕）或裁剪頭尾時間軸。").classes(
                    "text-xs text-slate-500"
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
                "下一步：輸出與編碼設定",
                on_click=self._go_step3,
            ).props("no-caps unelevated color=primary icon-right=arrow_forward").classes("px-5 py-2 text-sm font-medium")

    def _render_file_list(self) -> None:
        self.file_list_container.clear()
        ts_copy = self.mode_toggle.value == "ts" and bool(self.ts_copy_cb.value)
        is_bluray = self.mode_toggle.value == "bluray"
        selected_entries = [e for e in self.draft_entries if e.selected and not e.error]
        sub_count = sum(1 for e in selected_entries if e.override.subtitle_path)
        trim_count = sum(1 for e in selected_entries if e.override.trim_enabled)
        self.step2_summary_label.set_text(
            f"已選 {len(selected_entries)}/{len(self.draft_entries)} 項 · 字幕 {sub_count} · 裁剪 {trim_count}"
        )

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
                    ui.label("提醒：目前為「TS 直接複製」模式，不會套用硬字幕燒錄與精準重編碼裁剪。")

            for idx, entry in enumerate(self.draft_entries):
                with ui.element("div").classes(
                    "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-2.5"
                ):
                    # Top row: file name, probe info, remove button
                    with ui.row().classes("w-full items-start justify-between gap-2"):
                        with ui.column().classes("gap-0.5 flex-1 min-w-0"):
                            with ui.row().classes("items-center gap-2"):
                                if is_bluray and not entry.error:
                                    ui.checkbox(
                                        value=entry.selected,
                                        on_change=lambda ev, e=entry: self._toggle_entry_selected(e, bool(ev.value)),
                                    ).props("dense")
                                ui.label(f"#{idx + 1}").classes(
                                    "text-xs vc-mono text-slate-400"
                                )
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
                                ui.label(f"⚠ {entry.error}").classes(
                                    "text-xs text-rose-600 vc-selectable"
                                )
                            else:
                                meta_parts = []
                                if entry.width and entry.height:
                                    meta_parts.append(f"{entry.width}×{entry.height}")
                                if entry.codec:
                                    meta_parts.append(entry.codec)
                                if entry.duration > 0:
                                    meta_parts.append(f"時長 {format_timecode(entry.duration)}")
                                if entry.bluray_size_bytes > 0:
                                    gb = entry.bluray_size_bytes / (1024 ** 3)
                                    meta_parts.append(f"約 {gb:.1f} GB")
                                if entry.bluray_chapters > 0:
                                    meta_parts.append(f"{entry.bluray_chapters} 章節")
                                ui.label(" · ".join(meta_parts) or "就緒").classes(
                                    "text-xs text-slate-500 vc-mono"
                                )

                        ui.button(
                            icon="delete_outline",
                            on_click=lambda i=idx: self._remove_draft_entry(i),
                        ).props("flat round dense color=negative").tooltip("移除此檔案")

                    # Bottom row: subtitle & trim controls
                    if not entry.error and entry.bluray_engine == "makemkv":
                        ui.label(
                            "提示：MakeMKV 會先解封裝為暫存 MKV；可在下一步選擇直接輸出 MKV（不二次轉檔）或套用全域編碼設定。"
                        ).classes("text-xs text-slate-500")
                    elif not entry.error:
                        with ui.row().classes("w-full items-center gap-3 flex-wrap pt-1"):
                            # Subtitle settings button (tight outline) + optional separate status badge
                            sub_summary = self._format_entry_subtitle_summary(entry)
                            with ui.row().classes("items-center gap-2"):
                                sub_btn = ui.button(
                                    "字幕設定...",
                                    icon="subtitles",
                                    on_click=lambda e=entry: open_subtitle_dialog(
                                        video_path=e.path,
                                        duration=e.duration,
                                        subtitle_streams=e.subtitle_streams,
                                        override=e.override,
                                        on_apply=self._render_file_list,
                                    ),
                                ).props("outline dense no-caps").classes(
                                    "text-xs px-3 bg-white text-blue-700 border-slate-300"
                                )
                                if ts_copy:
                                    sub_btn.disable()
                                if sub_summary:
                                    ui.label(sub_summary).classes(
                                        "text-xs vc-mono px-2 py-0.5 rounded-full bg-blue-50 text-blue-700 "
                                        "border border-blue-200 max-w-[260px] truncate"
                                    )

                            # Timeline trim button (tight outline) + optional separate status badge
                            with ui.row().classes("items-center gap-2"):
                                trim_btn = ui.button(
                                    "裁剪時間軸..." if not entry.override.trim_enabled else "編輯裁剪",
                                    icon="content_cut",
                                    on_click=lambda e=entry: open_trim_dialog(
                                        video_path=e.path,
                                        duration=e.duration,
                                        override=e.override,
                                        preview_registry=self.preview_registry,
                                        on_apply=self._render_file_list,
                                    ),
                                ).props("outline dense no-caps").classes(
                                    "text-xs px-3 bg-white text-blue-700 border-slate-300"
                                )
                                if ts_copy or entry.duration <= 0 or not os.path.isfile(entry.path):
                                    trim_btn.disable()

                                if entry.override.trim_enabled:
                                    end_val = (
                                        entry.duration
                                        if entry.override.trim_end is None
                                        else entry.override.trim_end
                                    )
                                    eff = compute_effective_duration(entry.duration, entry.override)
                                    with ui.row().classes(
                                        "items-center gap-1 px-2 py-0.5 rounded-full bg-blue-50 border border-blue-200"
                                    ):
                                        ui.label(
                                            f"{format_timecode(entry.override.trim_start)} → "
                                            f"{format_timecode(end_val)} ({format_timecode(eff)})"
                                        ).classes("text-xs vc-mono text-blue-700")
                                        ui.button(
                                            icon="close",
                                            on_click=lambda e=entry: self._clear_entry_trim(e),
                                        ).props("flat round dense size=xs color=blue-7")

    def _format_entry_subtitle_summary(self, entry: DraftEntry) -> str:
        ov = entry.override
        offset_applies = bool(ov.subtitle_path) or ov.subtitle_mode == "soft"
        offset_note = (
            f" ({ov.subtitle_offset:+.1f}s)"
            if offset_applies and abs(float(ov.subtitle_offset or 0.0)) > 1e-3
            else ""
        )
        if ov.subtitle_path:
            mode_label = "硬字幕" if ov.subtitle_mode == "hard" else "軟字幕"
            return f"外掛{mode_label}: {os.path.basename(ov.subtitle_path)}{offset_note}"
        if ov.subtitle_mode == "hard" and ov.burn_embedded_index is not None:
            return f"硬燒內建 #{ov.burn_embedded_index}"
        if ov.selected_embedded_indices is not None:
            if not ov.selected_embedded_indices:
                return "已移除內建字幕"
            return f"保留內建 {len(ov.selected_embedded_indices)} 軌"
        if entry.subtitle_streams:
            return f"內建 {len(entry.subtitle_streams)} 軌"
        return ""

    def _toggle_entry_selected(self, entry: DraftEntry, selected: bool) -> None:
        entry.selected = selected
        selected_entries = [e for e in self.draft_entries if e.selected and not e.error]
        sub_count = sum(1 for e in selected_entries if e.override.subtitle_path)
        trim_count = sum(1 for e in selected_entries if e.override.trim_enabled)
        self.step2_summary_label.set_text(
            f"已選 {len(selected_entries)}/{len(self.draft_entries)} 項 · 字幕 {sub_count} · 裁剪 {trim_count}"
        )

    def _remove_draft_entry(self, index: int) -> None:
        if 0 <= index < len(self.draft_entries):
            self.draft_entries.pop(index)
            self._render_file_list()

    def _clear_entry_trim(self, entry: DraftEntry) -> None:
        entry.override.trim_enabled = False
        entry.override.trim_start = 0.0
        entry.override.trim_end = None
        self._render_file_list()

    def _go_step3(self) -> None:
        valid = [e for e in self.draft_entries if e.selected and not e.error]
        if not valid:
            ui.notify("請至少勾選一個有效的項目再繼續。", type="warning")
            return
        self.max_unlocked_step = max(self.max_unlocked_step, 3)
        self._show_step(3)

    # ------------------------------------------------------------------
    # Step 3: Global Output & Encoding Settings
    # ------------------------------------------------------------------
    def _build_step3(self) -> None:
        with ui.column().classes("gap-0"):
            ui.label("步驟 3：全域輸出與編碼設定").classes(
                "text-base font-semibold text-slate-900"
            )
            ui.label("設定將套用至清單中的所有檔案，並自動儲存至 settings.json。").classes(
                "text-xs text-slate-500"
            )

        # Output options card
        with ui.element("div").classes(
            "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-3"
        ):
            ui.label("輸出位置與格式").classes("text-sm font-semibold text-slate-900")
            with ui.element("div").classes("grid grid-cols-1 md:grid-cols-12 gap-3.5 w-full"):
                with ui.column().classes("md:col-span-7 gap-1"):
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
                            "選擇資料夾...", on_click=self._on_browse_output
                        ).props("outline dense no-caps").classes(
                            "text-xs px-3 whitespace-nowrap text-slate-700 bg-white"
                        )

                with ui.column().classes("md:col-span-2 gap-1"):
                    ui.label("輸出格式").classes("text-xs font-medium text-slate-700")
                    self.extension_select = (
                        ui.select(
                            options=list(OUTPUT_EXTENSIONS),
                            value=self.settings.extension,
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs bg-white")
                    )

                with ui.element("div").classes("md:col-span-3 flex items-end pb-1"):
                    self.no_overwrite_cb = ui.checkbox(
                        "檔案已存在時自動改名",
                        value=self.settings.no_overwrite,
                        on_change=self._on_setting_changed,
                    ).classes("text-xs text-slate-700")

            with ui.element("div").classes(
                "w-full rounded-lg bg-cyan-50 border border-cyan-200 px-3.5 py-2 "
                "flex flex-wrap items-center justify-between gap-2"
            ) as self.makemkv_direct_row:
                self.makemkv_direct_cb = ui.checkbox(
                    "MakeMKV 解封裝後直接輸出 MKV（不二次轉檔）",
                    value=self.settings.makemkv_direct_mkv,
                    on_change=self._on_setting_changed,
                ).classes("text-xs text-cyan-900 font-medium")
                ui.label(
                    "僅套用 MakeMKV 項目；略過解析度、編碼與輸出格式設定"
                ).classes("text-xs text-cyan-700")

            with ui.element("div").classes(
                "w-full rounded-lg bg-amber-50 border border-amber-200 px-3.5 py-2 text-xs text-amber-800"
            ) as self.avi_warning_banner:
                ui.label("⚠️ AVI 對 AAC 音訊與 HEVC/AV1 影片相容性不佳，建議改用 .mp4 或 .mkv。")

        # Quality & encoding card
        with ui.element("div").classes(
            "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-3"
        ) as self.encode_card:
            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                ui.label("畫質與編碼").classes("text-sm font-semibold text-slate-900")
                with ui.element("div").classes(
                    "bg-white px-3 py-1 rounded-lg border border-slate-200"
                ):
                    self.use_gpu_cb = ui.checkbox(
                        "使用 GPU 加速 (NVIDIA NVENC)",
                        value=False,
                        on_change=self._on_setting_changed,
                    ).classes("text-xs font-medium text-slate-800")
                    self.use_gpu_cb.disable()

            with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4 w-full"):
                with ui.column().classes("gap-1") as self.gpu_encoder_wrap:
                    ui.label("GPU 編碼器").classes("text-xs font-medium text-slate-700")
                    self.gpu_encoder_select = (
                        ui.select(
                            options=["hevc_nvenc"],
                            value="hevc_nvenc",
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )

                with ui.column().classes("gap-1"):
                    ui.label("品質預設 (Preset)").classes("text-xs font-medium text-slate-700")
                    self.preset_select = (
                        ui.select(
                            options=QUALITY_LEVELS,
                            value=self.settings.quality_level,
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs bg-white")
                    )
                    self.preset_hint = ui.label("").classes("text-xs text-slate-400")

                with ui.column().classes("gap-1"):
                    ui.label("目標短邊解析度 (px)").classes("text-xs font-medium text-slate-700")
                    self.target_side_input = (
                        ui.number(
                            value=self.settings.target_side,
                            min=144,
                            max=4320,
                            step=2,
                            precision=0,
                            on_change=self._on_setting_changed,
                        )
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                    self.keep_res_cb = ui.checkbox(
                        "維持原始解析度",
                        value=self.settings.keep_res,
                        on_change=self._on_setting_changed,
                    ).classes("text-xs text-slate-600")

                with ui.column().classes("gap-1 justify-center"):
                    self.keep_subtitles_cb = ui.checkbox(
                        "保留內建字幕軌",
                        value=self.settings.keep_subtitles,
                        on_change=self._on_setting_changed,
                    ).classes("text-xs text-slate-700")
                    ui.label("未掛載外掛字幕時生效。").classes("text-xs text-slate-400")

        # Rate control card
        with ui.element("div").classes(
            "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-3"
        ) as self.rate_card:
            with ui.row().classes("w-full items-center justify-between gap-2"):
                ui.label("碼率控制").classes("text-sm font-semibold text-slate-900")
                self.pass_mode_toggle = ui.toggle(
                    {"single": "單階段編碼", "twopass": "兩階段編碼"},
                    value=self.settings.pass_mode,
                    on_change=self._on_setting_changed,
                ).props("no-caps dense unelevated").classes("vc-segmented")

            with ui.column().classes("w-full gap-3") as self.singlepass_panel:
                self.rate_mode_toggle = ui.radio(
                    {"crf": "CRF / CQ 恆定品質", "vbr": "VBR 變動位元率"},
                    value=self.settings.rate_mode,
                    on_change=self._on_setting_changed,
                ).props("inline dense").classes("text-xs font-medium text-slate-700")

                with ui.element("div").classes(
                    "grid grid-cols-1 sm:grid-cols-3 gap-4 w-full"
                ) as self.crf_fields:
                    with ui.column().classes("gap-1"):
                        ui.label("品質值 (CRF / CQ，越小越清晰)").classes(
                            "text-xs font-medium text-slate-700"
                        )
                        self.crf_input = (
                            ui.number(
                                value=self.settings.crf,
                                min=0,
                                max=51,
                                step=1,
                                precision=0,
                                on_change=self._on_setting_changed,
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                    with ui.column().classes("gap-1"):
                        ui.label("最大位元率 (選填)").classes("text-xs font-medium text-slate-700")
                        self.crf_maxrate_input = (
                            ui.input(
                                value=self.settings.crf_maxrate,
                                placeholder="例如 8M",
                                on_change=self._on_setting_changed,
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                    with ui.column().classes("gap-1"):
                        ui.label("緩衝區大小 (選填)").classes("text-xs font-medium text-slate-700")
                        self.crf_bufsize_input = (
                            ui.input(
                                value=self.settings.crf_bufsize,
                                placeholder="例如 16M",
                                on_change=self._on_setting_changed,
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )

                with ui.element("div").classes(
                    "grid grid-cols-2 sm:grid-cols-4 gap-3 w-full"
                ) as self.vbr_fields:
                    with ui.column().classes("gap-1"):
                        ui.label("目標位元率").classes("text-xs font-medium text-slate-700")
                        self.vbr_target_input = (
                            ui.input(value=self.settings.vbr_target, on_change=self._on_setting_changed)
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                    with ui.column().classes("gap-1"):
                        ui.label("最小位元率").classes("text-xs font-medium text-slate-700")
                        self.vbr_min_input = (
                            ui.input(value=self.settings.vbr_min, on_change=self._on_setting_changed)
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                    with ui.column().classes("gap-1"):
                        ui.label("最大位元率").classes("text-xs font-medium text-slate-700")
                        self.vbr_max_input = (
                            ui.input(value=self.settings.vbr_max, on_change=self._on_setting_changed)
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                    with ui.column().classes("gap-1"):
                        ui.label("緩衝區大小").classes("text-xs font-medium text-slate-700")
                        self.vbr_buf_input = (
                            ui.input(value=self.settings.vbr_buf, on_change=self._on_setting_changed)
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )

            with ui.column().classes("w-full gap-2") as self.twopass_panel:
                with ui.column().classes("gap-1 max-w-xs w-full"):
                    ui.label("目標位元率").classes("text-xs font-medium text-slate-700")
                    self.bitrate_2pass_input = (
                        ui.input(value=self.settings.bitrate_2pass, on_change=self._on_setting_changed)
                        .props("outlined dense")
                        .classes("w-full text-xs vc-mono bg-white")
                    )
                with ui.element("div").classes(
                    "w-full rounded-lg bg-blue-50 border border-blue-200 px-3 py-2 text-xs text-blue-700"
                ) as self.twopass_gpu_note:
                    ui.label("ℹ️ GPU 模式下兩階段會以高品質單階段 VBR（2× bufsize）執行。")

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

    def _go_step4(self) -> None:
        settings = self._collect_settings()
        valid = [e for e in self.draft_entries if e.selected and not e.error]
        if not valid:
            ui.notify("請至少勾選一個有效的項目再繼續。", type="warning")
            return
        if not self._is_all_makemkv_direct(settings, valid):
            err = validate_bitrate_settings(settings)
            if err:
                ui.notify(err, type="warning")
                return
        self.max_unlocked_step = max(self.max_unlocked_step, 4)
        self._show_step(4)

    # ------------------------------------------------------------------
    # Step 4: Confirm Summary & Progress
    # ------------------------------------------------------------------
    def _build_step4(self) -> None:
        # Pre-run confirmation summary card
        with ui.column().classes("w-full gap-4") as self.confirm_card:
            ui.label("步驟 4：確認設定並開始轉檔").classes(
                "text-base font-semibold text-slate-900"
            )
            self.confirm_summary_container = ui.column().classes(
                "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 gap-2"
            )
            with ui.row().classes(
                "w-full items-center justify-between pt-2 border-t border-slate-100"
            ):
                ui.button(
                    "上一步", icon="arrow_back", on_click=lambda: self._show_step(3)
                ).props("outline no-caps").classes("text-xs px-4 text-slate-700")
                self.start_btn = ui.button(
                    "開始批次轉檔", icon="play_arrow", on_click=self._on_start_clicked
                ).props("no-caps unelevated color=primary").classes("px-6 py-2 text-sm font-medium")

        # Active / Finished progress card
        with ui.column().classes("w-full gap-4") as self.progress_card:
            with ui.element("div").classes(
                "relative overflow-hidden w-full rounded-xl border border-slate-200 bg-slate-50/60 p-4 pt-5 space-y-3"
            ):
                # Ultra-thin glowing line along top edge representing overall batch progress.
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

                # Smooth continuous bar showing current file progress (float width).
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

    def _render_confirm_summary(self) -> None:
        settings = self._collect_settings()
        valid = [e for e in self.draft_entries if e.selected and not e.error]
        sub_count = sum(1 for e in valid if e.override.subtitle_path)
        trim_count = sum(1 for e in valid if e.override.trim_enabled)
        mkv_count = sum(1 for e in valid if e.bluray_engine == "makemkv")
        other_count = len(valid) - mkv_count
        direct_mkv = bool(settings.makemkv_direct_mkv and mkv_count > 0)
        all_direct = self._is_all_makemkv_direct(settings, valid)

        encoder_desc = (
            "TS 直接複製（不重編碼）"
            if settings.is_ts_stream_copy()
            else (
                f"{settings.gpu_encoder} (NVENC)"
                if settings.use_gpu
                else "libx264 (CPU)"
            )
        )
        if direct_mkv:
            if all_direct:
                encoder_desc = (
                    f"MakeMKV 解封裝 ({mkv_count} 項) → 直接輸出 MKV（不二次轉檔）"
                )
            else:
                encoder_desc = (
                    f"MakeMKV 解封裝 ({mkv_count} 項) → 直接輸出 MKV；"
                    f"其餘 {other_count} 項 → {encoder_desc}"
                )
        elif mkv_count:
            encoder_desc = f"MakeMKV 解封裝 ({mkv_count} 項) → {encoder_desc}"

        if all_direct:
            format_desc = ".mkv（MakeMKV 直接輸出）"
        elif direct_mkv:
            format_desc = f"{settings.extension}（MakeMKV 項目直接輸出 .mkv）"
        else:
            format_desc = settings.extension

        if all_direct:
            res_desc = "原始解析度（MakeMKV 直接輸出）"
        else:
            res_desc = "維持原始解析度" if settings.keep_res else f"短邊 {settings.target_side}px"
            if direct_mkv:
                res_desc += "（MakeMKV 項目維持原始解析度）"
        out_desc = settings.output_folder or "原目錄子資料夾"

        self.confirm_summary_container.clear()
        with self.confirm_summary_container:
            for label, val in [
                ("待處理檔案數", f"{len(valid)} 個（外掛字幕 {sub_count}、裁剪 {trim_count}）"),
                ("輸出格式", format_desc),
                ("輸出位置", out_desc),
                ("編碼器", encoder_desc),
                ("解析度", res_desc),
                ("同名處理", "自動改名" if settings.no_overwrite else "覆寫"),
            ]:
                with ui.row().classes("w-full items-center justify-between text-xs py-1"):
                    ui.label(label).classes("text-slate-500")
                    ui.label(val).classes("font-medium text-slate-900 vc-mono vc-selectable")

    def _sync_step4_visibility(self) -> None:
        snap = self.manager.get_snapshot()
        show_progress = snap.running or snap.finished
        self.confirm_card.set_visibility(not show_progress)
        self.progress_card.set_visibility(show_progress)

    def _reset_for_new_batch(self) -> None:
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
    # Settings & UI Sync
    # ------------------------------------------------------------------
    def _collect_settings(self) -> ConversionSettings:
        target_val = self.target_side_input.value
        crf_val = self.crf_input.value
        minlen_val = self.makemkv_minlen_input.value
        use_gpu = bool(self.use_gpu_cb.value)
        encoder = str(self.gpu_encoder_select.value or self.saved_gpu_encoder or "hevc_nvenc")
        safe_target = max(144, min(4320, int(target_val))) if target_val is not None else 1080
        safe_crf = max(0, min(51, int(crf_val))) if crf_val is not None else 18
        safe_minlen = max(0, min(86400, int(minlen_val))) if minlen_val is not None else 0
        return ConversionSettings(
            mode=str(self.mode_toggle.value or "normal"),
            ts_copy=bool(self.ts_copy_cb.value),
            bluray_engine=str(self.bluray_engine_select.value or "auto"),
            makemkv_temp_dir=(self.makemkv_temp_input.value or "").strip(),
            makemkv_min_length=safe_minlen,
            makemkv_direct_mkv=bool(self.makemkv_direct_cb.value),
            extension=str(self.extension_select.value or ".mp4"),
            keep_res=bool(self.keep_res_cb.value),
            target_side=safe_target,
            output_folder=(self.output_folder_input.value or "").strip(),
            keep_subtitles=bool(self.keep_subtitles_cb.value),
            no_overwrite=bool(self.no_overwrite_cb.value),
            use_gpu=use_gpu,
            gpu_encoder=encoder,
            quality_level=str(self.preset_select.value or "slow"),
            pass_mode=str(self.pass_mode_toggle.value or "single"),
            rate_mode=str(self.rate_mode_toggle.value or "crf"),
            crf=safe_crf,
            bitrate_2pass=(self.bitrate_2pass_input.value or "").strip(),
            vbr_target=(self.vbr_target_input.value or "").strip(),
            vbr_min=(self.vbr_min_input.value or "").strip(),
            vbr_max=(self.vbr_max_input.value or "").strip(),
            vbr_buf=(self.vbr_buf_input.value or "").strip(),
            crf_maxrate=(self.crf_maxrate_input.value or "").strip(),
            crf_bufsize=(self.crf_bufsize_input.value or "").strip(),
        )

    def _on_setting_changed(self) -> None:
        if self._suppress_settings_sync:
            return
        self.settings = self._collect_settings()
        if self._gpu_applied_once:
            self.saved_gpu_preference = self.settings.use_gpu
            self.saved_gpu_encoder = self.settings.gpu_encoder
        else:
            self.settings.use_gpu = self.saved_gpu_preference
            self.settings.gpu_encoder = self.saved_gpu_encoder
        try:
            save_settings(self.settings)
        except OSError as exc:
            self.manager.append_log(f"警告：無法儲存設定檔 settings.json：{exc}")
        self._sync_ui_state()

    @staticmethod
    def _is_all_makemkv_direct(
        settings: ConversionSettings, entries: List[DraftEntry]
    ) -> bool:
        """Return True when every selected entry is a direct-output MakeMKV job."""
        return (
            bool(settings.makemkv_direct_mkv)
            and bool(entries)
            and all(e.bluray_engine == "makemkv" for e in entries)
        )

    def _sync_ui_state(self) -> None:
        mode = self.mode_toggle.value
        is_ts = mode == "ts"
        is_bluray = mode == "bluray"
        ts_copy = is_ts and bool(self.ts_copy_cb.value)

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

        selected_valid = [e for e in self.draft_entries if e.selected and not e.error]
        has_makemkv = any(e.bluray_engine == "makemkv" for e in selected_valid)
        if self.makemkv_direct_row is not None:
            self.makemkv_direct_row.set_visibility(has_makemkv)
        direct_mkv = bool(self.makemkv_direct_cb.value) if self.makemkv_direct_cb else False
        all_makemkv_direct = bool(
            has_makemkv
            and direct_mkv
            and all(e.bluray_engine == "makemkv" for e in selected_valid)
        )

        is_avi = (self.extension_select.value or "").lower() == ".avi"
        self.avi_warning_banner.set_visibility(is_avi and not all_makemkv_direct)
        if self.extension_select is not None:
            if all_makemkv_direct:
                self.extension_select.disable()
            else:
                self.extension_select.enable()

        if ts_copy or all_makemkv_direct:
            self.encode_card.classes(add="vc-muted-section")
            self.rate_card.classes(add="vc-muted-section")
        else:
            self.encode_card.classes(remove="vc-muted-section")
            self.rate_card.classes(remove="vc-muted-section")

        use_gpu = bool(self.use_gpu_cb.value)
        self.gpu_encoder_wrap.set_visibility(use_gpu)

        level = self.preset_select.value or "slow"
        if use_gpu:
            self.preset_hint.set_text(f"對應 NVENC: {GPU_PRESET_MAP.get(level, 'p5')}")
        else:
            self.preset_hint.set_text(f"對應 libx264: {CPU_PRESET_MAP.get(level, 'slow')}")

        if self.keep_res_cb.value:
            self.target_side_input.disable()
        else:
            self.target_side_input.enable()

        is_twopass = self.pass_mode_toggle.value == "twopass"
        self.singlepass_panel.set_visibility(not is_twopass)
        self.twopass_panel.set_visibility(is_twopass)
        self.twopass_gpu_note.set_visibility(use_gpu)

        is_crf = self.rate_mode_toggle.value == "crf"
        self.crf_fields.set_visibility(is_crf)
        self.vbr_fields.set_visibility(not is_crf)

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
        settings = self._collect_settings()
        try:
            save_settings(settings)
        except OSError:
            pass

        valid = [e for e in self.draft_entries if e.selected and not e.error]
        if not valid:
            ui.notify("沒有可轉檔的有效檔案。", type="warning")
            return

        warning = (
            None
            if self._is_all_makemkv_direct(settings, valid)
            else container_compatibility_warning(settings)
        )
        if warning:
            with ui.dialog() as dialog, ui.card().classes("p-5 max-w-md"):
                ui.label("格式相容性提醒").classes("text-base font-semibold text-slate-900")
                ui.label(f"{warning}\n\n仍要繼續嗎？").classes(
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
        paths = [e.path for e in valid]
        overrides = [e.override for e in valid]
        bluray_specs = [
            {
                "bluray_engine": e.bluray_engine,
                "bluray_source": e.bluray_source,
                "bluray_title_id": e.bluray_title_id,
                "bluray_size_bytes": e.bluray_size_bytes,
                "display_name": e.display_name,
            }
            for e in valid
        ]
        error = self.manager.start_batch(
            paths, settings, overrides=overrides, bluray_specs=bluray_specs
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
    # Periodic Snapshot Polling
    # ------------------------------------------------------------------
    def _refresh_from_manager(self) -> None:
        snap = self.manager.get_snapshot()

        # GPU probe badge & controls
        if snap.gpu_probing:
            self.gpu_badge.classes(
                replace="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                "bg-amber-50 text-amber-700 border border-amber-200 font-medium"
            )
            self.gpu_badge_dot.classes(replace="w-2 h-2 rounded-full bg-amber-500")
            self.gpu_badge_text.set_text("NVENC 偵測中...")
            self.gpu_retry_btn.disable()
            self.use_gpu_cb.disable()
        elif snap.gpu_available:
            self.gpu_badge.classes(
                replace="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                "bg-emerald-50 text-emerald-700 border border-emerald-200 font-medium"
            )
            self.gpu_badge_dot.classes(replace="w-2 h-2 rounded-full bg-emerald-500")
            self.gpu_badge_text.set_text(f"NVENC 可用 ({len(snap.usable_gpu_encoders)})")
            self.gpu_retry_btn.enable()
            self.use_gpu_cb.enable()
            # Suppress synchronous on_change callbacks during programmatic GPU sync
            # so saved_gpu_preference is never overwritten by the initial False state.
            self._suppress_settings_sync = True
            try:
                if self.gpu_encoder_select.options != snap.usable_gpu_encoders:
                    self.gpu_encoder_select.set_options(snap.usable_gpu_encoders)
                if not self._gpu_applied_once and not snap.running:
                    target_encoder = (
                        self.saved_gpu_encoder
                        if self.saved_gpu_encoder in snap.usable_gpu_encoders
                        else snap.usable_gpu_encoders[0]
                    )
                    self.gpu_encoder_select.set_value(target_encoder)
                    self.use_gpu_cb.set_value(self.saved_gpu_preference)
                    self._gpu_applied_once = True
                    self._sync_ui_state()
            finally:
                self._suppress_settings_sync = False
        else:
            self.gpu_badge.classes(
                replace="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full "
                "bg-rose-50 text-rose-700 border border-rose-200 font-medium"
            )
            self.gpu_badge_dot.classes(replace="w-2 h-2 rounded-full bg-rose-500")
            self.gpu_badge_text.set_text("NVENC 不可用 (CPU)")
            self.gpu_retry_btn.enable()
            self._suppress_settings_sync = True
            try:
                self.use_gpu_cb.set_value(False)
                self.use_gpu_cb.disable()
                if not self._gpu_applied_once:
                    self._gpu_applied_once = True
                    self._sync_ui_state()
            finally:
                self._suppress_settings_sync = False

        # MakeMKV detection status inside Blu-ray / ISO panel
        if snap.makemkv_probing:
            self.makemkv_status_label.set_text("MakeMKV 偵測中...")
            self.makemkv_retry_btn.disable()
            self.scan_disc_btn.disable()
        elif snap.makemkv_available:
            self.makemkv_status_label.set_text(
                f"✓ 已載入內建 MakeMKV：{snap.makemkv_version}"
            )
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

        # Progress & queue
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

        # Keep browser tab title updated so background progress stays visible.
        if snap.running:
            new_title = f"[{snap.overall_percent:.0f}%] Video Converter"
        elif snap.finished and not snap.interrupted:
            new_title = "[完成] Video Converter"
        else:
            new_title = "Video Converter - GPU 影片縮放轉檔工具"
        if new_title != self._last_title:
            self._last_title = new_title
            ui.run_javascript(f"document.title = {new_title!r};")

        # Keep browser close-warning flag in sync with active conversion state.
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
        """Open the destination folder in the OS file manager, selecting the file."""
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
        """Update queue row widgets in place to avoid flicker and keep smooth transitions."""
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
                                ui.label(job.display_name).classes(
                                    "font-medium text-slate-800 truncate w-full vc-selectable"
                                )
                                sub_lbl = ui.label(job.settings_summary).classes(
                                    "vc-mono text-slate-500 truncate w-full vc-selectable"
                                )
                        with ui.row().classes("items-center gap-2.5 shrink-0"):
                            open_btn = (
                                ui.button(
                                    "開啟位置",
                                    icon="folder_open",
                                    on_click=lambda p_ref=None, idx=job.index: self._reveal_output_path(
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
                        "open_btn": open_btn,
                        "output_path": job.output_path,
                    }

        for job in jobs:
            ref = self._queue_row_refs.get(job.index)
            if not ref:
                continue
            ref["output_path"] = job.output_path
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
