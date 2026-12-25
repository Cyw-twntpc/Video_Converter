"""Main window UI for the video converter."""

import glob
import os
import re
import sys
import threading
from datetime import datetime

from PyQt5.QtCore import QRegularExpression, QSettings, QThread, QTimer
from PyQt5.QtGui import QRegularExpressionValidator
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.worker import CallableWorker, Worker
from utils.ffmpeg import (
    FFMPEG_PATH,
    build_concat_list_file,
    cleanup_stale_concat_workspaces,
    create_concat_workspace,
    detect_gpu_encoders,
    get_ts_folder_info,
    get_video_info,
    remove_concat_workspace,
)


# Unified 7-level quality selector shown in the UI. The backend maps each level
# to the encoder-native preset so CPU/GPU share one mental model.
QUALITY_LEVELS = ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
CPU_PRESET_MAP = {
    "veryfast": "veryfast",
    "faster": "faster",
    "fast": "fast",
    "medium": "medium",
    "slow": "slow",
    "slower": "slower",
    "veryslow": "veryslow",
}
GPU_PRESET_MAP = {
    "veryfast": "p1",
    "faster": "p2",
    "fast": "p3",
    "medium": "p4",
    "slow": "p5",
    "slower": "p6",
    "veryslow": "p7",
}
DEFAULT_QUALITY_LEVEL = "slow"

# Bitrate text fields accept values such as "4M", "5000k" or "800000".
BITRATE_PATTERN = r"^\d+(?:\.\d+)?[kKmM]?$"
OPTIONAL_BITRATE_PATTERN = r"^(?:\d+(?:\.\d+)?[kKmM]?)?$"

# Audio codecs an MP4/MOV container accepts without re-encoding.
MP4_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3", "alac"}

# Extensions offered by the file picker and accepted by drag & drop.
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".m2ts", ".mts")
VIDEO_FILE_FILTER = (
    "影片檔案 (" + " ".join(f"*{extension}" for extension in VIDEO_EXTENSIONS) + ");;所有檔案 (*)"
)

# QSettings organization/application names used to persist UI preferences.
SETTINGS_ORG = "VideoConverter"
SETTINGS_APP = "VideoConverter"


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GPU 影片縮放轉檔工具")
        self.setGeometry(500, 100, 700, 800)

        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)

        self.thread = None
        self.worker = None
        self.second_pass_info = None
        self.current_pass = 0  # 0: none, 1: pass 1, 2: pass 2

        # Batch processing queue state.
        self.file_queue = []
        self.total_files = 0
        self.success_files = []
        self.failed_files = []
        self.last_output_path = None
        self.batch_is_finished = False
        self.stop_requested = False
        self._closing = False

        # Progress/ETA state for the file currently being encoded.
        self.current_duration = 0.0
        self.current_speed = 0.0
        self._current_file_percent = 0
        # Set by the startup NVENC probe; prevents restoring a GPU that is unusable.
        self.gpu_available = False

        # Temporary directory holding the concat list for the current TS job.
        self.concat_workspace = None
        # Background probe state (NVENC detection and per-file ffprobe).
        self.gpu_probe_thread = None
        self.gpu_probe_worker = None
        self.probe_thread = None
        self.probe_worker = None
        self._probe_token = 0
        self._probe_cancel_event = None
        # Unified quality level; the selected GPU/CPU encoder maps it to a native preset.
        self._quality_level = DEFAULT_QUALITY_LEVEL

        self._init_ui()
        self.setAcceptDrops(True)
        # Let drops fall through from the read-only text box to the window handler.
        self.input_path_edit.setAcceptDrops(False)
        self._connect_signals()
        self._load_settings()
        self._cleanup_stale_concat_workspaces()
        self.update_ui_state()
        # Set initial UI display state (hide progress-related widgets).
        self.set_controls_enabled(True)
        # Probe NVENC only after the window is shown so a slow driver cannot
        # delay startup; the checkbox stays disabled until the probe finishes.
        QTimer.singleShot(0, self._start_gpu_probe)

    def _init_ui(self):
        """Initialize all UI widgets."""
        # --- Mode settings ---
        self.mode_group = QGroupBox("任務模式")
        mode_layout = QHBoxLayout()
        self.mode_normal_radio = QRadioButton("一般影片轉檔")
        self.mode_normal_radio.setChecked(True)
        self.mode_ts_merge_radio = QRadioButton("合併資料夾內的 TS 檔")
        self.ts_copy_checkbox = QCheckBox("合併但不重新編碼 (快速、無損)")
        mode_layout.addWidget(self.mode_normal_radio)
        mode_layout.addWidget(self.mode_ts_merge_radio)
        mode_layout.addWidget(self.ts_copy_checkbox)
        self.mode_group.setLayout(mode_layout)
        self.layout.addWidget(self.mode_group)

        # --- File settings ---
        self.file_group = QGroupBox("檔案設定")
        file_layout = QGridLayout()

        # Input files (multi-select supported).
        self.input_label = QLabel("輸入影片 (可多選):")
        file_layout.addWidget(self.input_label, 0, 0)
        self.input_path_edit = QPlainTextEdit()
        self.input_path_edit.setReadOnly(True)
        self.input_path_edit.setFixedHeight(100)
        file_layout.addWidget(self.input_path_edit, 1, 0, 1, 2)
        self.browse_button = QPushButton("瀏覽...")
        file_layout.addWidget(self.browse_button, 1, 2)

        # Output folder.
        file_layout.addWidget(QLabel("輸出資料夾 (可選):"), 2, 0)
        self.output_folder_edit = QLineEdit()
        file_layout.addWidget(self.output_folder_edit, 3, 0, 1, 2)
        self.browse_output_folder_button = QPushButton("選擇資料夾...")
        file_layout.addWidget(self.browse_output_folder_button, 3, 2)

        # Optional non-overwrite behavior for the default output folder.
        self.no_overwrite_checkbox = QCheckBox("輸出檔已存在時自動改名 (不覆寫)")
        self.no_overwrite_checkbox.setChecked(False)
        file_layout.addWidget(self.no_overwrite_checkbox, 4, 0, 1, 3)

        self.file_group.setLayout(file_layout)
        self.layout.addWidget(self.file_group)

        # --- Conversion settings ---
        self.settings_group = QGroupBox("轉檔設定")
        settings_layout = QGridLayout()

        # Resolution settings.
        self.target_side_spinbox = QSpinBox()
        self.target_side_spinbox.setRange(240, 7680)
        self.target_side_spinbox.setValue(1080)
        self.target_side_spinbox.setSuffix(" px")
        self.keep_res_checkbox = QCheckBox("保持原本解析度")
        settings_layout.addWidget(QLabel("目標短邊解析度:"), 0, 0)
        settings_layout.addWidget(self.target_side_spinbox, 0, 1)
        settings_layout.addWidget(self.keep_res_checkbox, 0, 2)

        # Extension settings.
        self.extension_combo = QComboBox()
        self.extension_combo.addItems([".mp4", ".mkv", ".avi", ".mov"])
        self.extension_combo.setCurrentText(".mp4")
        settings_layout.addWidget(QLabel("輸出副檔名:"), 1, 0)
        settings_layout.addWidget(self.extension_combo, 1, 1)

        # Unified quality level; the backend maps it to CPU/GPU-native presets.
        self.preset_combo = QComboBox()
        settings_layout.addWidget(QLabel("編碼品質等級:"), 2, 0)
        settings_layout.addWidget(self.preset_combo, 2, 1, 1, 2)

        # Subtitle retention (default on) only applies when the container supports it.
        self.keep_subtitles_checkbox = QCheckBox("保留字幕 (若容器支援)")
        self.keep_subtitles_checkbox.setChecked(True)
        settings_layout.addWidget(self.keep_subtitles_checkbox, 3, 0, 1, 3)

        self.settings_group.setLayout(settings_layout)
        self.layout.addWidget(self.settings_group)

        # --- Quality and bitrate settings ---
        self.quality_group = QGroupBox("品質與位元率設定")
        quality_layout = QVBoxLayout()

        # GPU settings.
        self.gpu_checkbox = QCheckBox("使用 GPU 加速 (NVIDIA NVENC)")
        self.gpu_checkbox.setChecked(True)
        self.gpu_encoder_label = QLabel("GPU 編碼器:")
        self.gpu_encoder_combo = QComboBox()

        # Add av1_nvenc option and default to hevc_nvenc.
        self.gpu_encoder_combo.addItems(["hevc_nvenc", "av1_nvenc", "h264_nvenc"])
        self.gpu_encoder_combo.setCurrentText("hevc_nvenc")

        gpu_layout = QHBoxLayout()
        gpu_layout.addWidget(self.gpu_encoder_label)
        gpu_layout.addWidget(self.gpu_encoder_combo)
        # Allows retrying detection without restarting the app.
        self.gpu_retry_button = QPushButton("重新偵測 GPU")
        gpu_layout.addWidget(self.gpu_retry_button)
        gpu_layout.addStretch()

        # Encoding mode selection.
        self.twopass_radio = QRadioButton("使用兩階段編碼 (2-Pass)")
        self.singlepass_radio = QRadioButton("使用單階段編碼 (Single-Pass)")
        self.singlepass_radio.setChecked(True)

        # Two-pass settings.
        self.twopass_groupbox = QGroupBox("兩階段編碼設定")
        twopass_layout = QHBoxLayout()
        self.target_bitrate_2pass_label = QLabel("目標位元率:")
        self.target_bitrate_2pass_edit = QLineEdit("4M")
        twopass_layout.addWidget(self.target_bitrate_2pass_label)
        twopass_layout.addWidget(self.target_bitrate_2pass_edit)
        twopass_layout.addStretch()
        self.twopass_groupbox.setLayout(twopass_layout)

        # Single-pass settings.
        self.singlepass_groupbox = QGroupBox("單階段編碼設定")
        singlepass_layout = QVBoxLayout()

        # CRF settings.
        self.crf_radio = QRadioButton("CRF (固定品質)")
        self.crf_radio.setChecked(True)
        self.crf_spinbox = QSpinBox()
        self.crf_spinbox.setRange(0, 51)
        self.crf_spinbox.setValue(18)

        # CRF maxrate/bufsize settings.
        self.crf_maxrate_label = QLabel("最大位元率:")
        self.crf_maxrate_edit = QLineEdit("0M")
        self.crf_bufsize_label = QLabel("緩衝區大小:")
        self.crf_bufsize_edit = QLineEdit("0M")

        crf_layout = QHBoxLayout()
        crf_layout.addWidget(self.crf_radio)
        crf_layout.addWidget(self.crf_spinbox)
        crf_layout.addWidget(self.crf_maxrate_label)
        crf_layout.addWidget(self.crf_maxrate_edit)
        crf_layout.addWidget(self.crf_bufsize_label)
        crf_layout.addWidget(self.crf_bufsize_edit)
        crf_layout.addStretch()

        # VBR radio and detail group.
        self.vbr_radio = QRadioButton("VBR (可變位元率)")

        self.vbr_groupbox = QGroupBox("VBR 詳細設定")
        vbr_details_layout = QGridLayout()

        self.vbr_target_label = QLabel("目標位元率:")
        self.vbr_target_edit = QLineEdit("5M")
        self.vbr_min_label = QLabel("最小位元率:")
        self.vbr_min_edit = QLineEdit("3M")
        self.vbr_max_label = QLabel("最大位元率:")
        self.vbr_max_edit = QLineEdit("7M")
        self.vbr_buf_label = QLabel("緩衝區大小:")
        self.vbr_buf_edit = QLineEdit("14M")

        # Restrict bitrate fields to values ffmpeg understands (empty is allowed
        # for the optional CRF maxrate/bufsize pair).
        required_bitrate_validator = QRegularExpressionValidator(
            QRegularExpression(BITRATE_PATTERN), self
        )
        optional_bitrate_validator = QRegularExpressionValidator(
            QRegularExpression(OPTIONAL_BITRATE_PATTERN), self
        )
        for edit in (
            self.target_bitrate_2pass_edit,
            self.vbr_target_edit,
            self.vbr_min_edit,
            self.vbr_max_edit,
            self.vbr_buf_edit,
        ):
            edit.setValidator(required_bitrate_validator)
        for edit in (self.crf_maxrate_edit, self.crf_bufsize_edit):
            edit.setValidator(optional_bitrate_validator)

        vbr_details_layout.addWidget(self.vbr_target_label, 0, 0)
        vbr_details_layout.addWidget(self.vbr_target_edit, 0, 1)
        vbr_details_layout.addWidget(self.vbr_min_label, 1, 0)
        vbr_details_layout.addWidget(self.vbr_min_edit, 1, 1)
        vbr_details_layout.addWidget(self.vbr_max_label, 2, 0)
        vbr_details_layout.addWidget(self.vbr_max_edit, 2, 1)
        vbr_details_layout.addWidget(self.vbr_buf_label, 3, 0)
        vbr_details_layout.addWidget(self.vbr_buf_edit, 3, 1)
        self.vbr_groupbox.setLayout(vbr_details_layout)

        singlepass_layout.addLayout(crf_layout)
        singlepass_layout.addWidget(self.vbr_radio)
        singlepass_layout.addWidget(self.vbr_groupbox)
        self.singlepass_groupbox.setLayout(singlepass_layout)

        quality_layout.addWidget(self.gpu_checkbox)
        quality_layout.addLayout(gpu_layout)
        quality_layout.addWidget(self.twopass_radio)
        quality_layout.addWidget(self.twopass_groupbox)
        quality_layout.addWidget(self.singlepass_radio)
        quality_layout.addWidget(self.singlepass_groupbox)
        self.quality_group.setLayout(quality_layout)
        self.layout.addWidget(self.quality_group)

        # --- Summary (shown during conversion) ---
        self.summary_group = QGroupBox("轉檔設定摘要")
        summary_layout = QVBoxLayout()
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("font-size: 14px; padding: 5px;")
        summary_layout.addWidget(self.summary_label)
        self.summary_group.setLayout(summary_layout)
        self.layout.addWidget(self.summary_group)

        # Store widgets for state toggling.
        self.vbr_widgets = [
            self.vbr_target_label,
            self.vbr_target_edit,
            self.vbr_min_label,
            self.vbr_min_edit,
            self.vbr_max_label,
            self.vbr_max_edit,
            self.vbr_buf_label,
            self.vbr_buf_edit,
        ]
        self.crf_widgets = [
            self.crf_spinbox,
            self.crf_maxrate_label,
            self.crf_maxrate_edit,
            self.crf_bufsize_label,
            self.crf_bufsize_edit,
        ]
        self.gpu_widgets = [self.gpu_encoder_label, self.gpu_encoder_combo]

        # --- Execution controls ---
        self.start_button = QPushButton("開始轉檔")
        self.start_button.setStyleSheet("font-size: 16px; padding: 10px;")
        self.stop_button = QPushButton("停止轉檔")
        self.stop_button.setStyleSheet("font-size: 16px; padding: 10px;")
        self.stop_button.setVisible(False)

        # Batch progress label.
        self.batch_progress_label = QLabel("")
        self.batch_progress_label.setStyleSheet("font-size: 12px;")

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setValue(0)

        controls_layout = QHBoxLayout()
        controls_layout.addWidget(self.start_button)
        controls_layout.addWidget(self.stop_button)
        self.layout.addLayout(controls_layout)
        self.layout.addWidget(self.batch_progress_label)
        self.layout.addWidget(self.progress_bar)

        # --- Log ---
        self.log_group = QGroupBox("執行日誌")
        log_layout = QVBoxLayout()
        log_header = QHBoxLayout()
        log_header.addStretch()
        self.export_log_button = QPushButton("匯出日誌...")
        log_header.addWidget(self.export_log_button)
        log_layout.addLayout(log_header)
        self.log_output = QPlainTextEdit()
        self.log_output.setReadOnly(True)
        # Cap retained lines so long encodes cannot make the UI crawl.
        self.log_output.setMaximumBlockCount(5000)
        log_layout.addWidget(self.log_output)
        self.log_group.setLayout(log_layout)
        self.layout.addWidget(self.log_group)

    def _connect_signals(self):
        """Connect UI signals to slots."""
        self.browse_button.clicked.connect(self.select_input_files)
        self.browse_output_folder_button.clicked.connect(self.select_output_folder)
        self.start_button.clicked.connect(self.start_conversion)
        self.stop_button.clicked.connect(self.request_stop)
        self.export_log_button.clicked.connect(self.export_log)
        self.gpu_retry_button.clicked.connect(self._start_gpu_probe)

        self.mode_normal_radio.toggled.connect(self.update_ui_state)
        self.mode_ts_merge_radio.toggled.connect(self.update_ui_state)
        self.ts_copy_checkbox.toggled.connect(self.update_ui_state)

        # Connect controls that affect UI state.
        self.keep_res_checkbox.toggled.connect(self.update_ui_state)
        self.gpu_checkbox.toggled.connect(self.update_ui_state)
        self.preset_combo.currentTextChanged.connect(self._remember_preset_selection)
        self.singlepass_radio.toggled.connect(self.update_ui_state)
        self.twopass_radio.toggled.connect(self.update_ui_state)
        self.crf_radio.toggled.connect(self.update_ui_state)
        self.vbr_radio.toggled.connect(self.update_ui_state)

    def select_input_files(self):
        """Open dialog to select input files or folder."""
        if hasattr(self, "mode_ts_merge_radio") and self.mode_ts_merge_radio.isChecked():
            path = QFileDialog.getExistingDirectory(self, "選擇包含 TS 檔的資料夾", "")
            if path:
                self.input_path_edit.clear()
                self.input_path_edit.appendPlainText(path)
                self.log_output.clear()
        else:
            paths, _ = QFileDialog.getOpenFileNames(
                self,
                "選擇影片檔案",
                "",
                VIDEO_FILE_FILTER,
            )
            if paths:
                self.input_path_edit.clear()
                self.input_path_edit.appendPlainText("\n".join(paths))
                self.log_output.clear()

    def select_output_folder(self):
        """Open dialog to select output folder."""
        path = QFileDialog.getExistingDirectory(self, "選擇輸出資料夾", self.output_folder_edit.text())
        if path:
            self.output_folder_edit.setText(path)

    def export_log(self):
        """Save the current log contents to a UTF-8 text file."""
        default_name = datetime.now().strftime("conversion_log_%Y%m%d_%H%M%S.txt")
        base_dir = self.output_folder_edit.text().strip() or os.path.expanduser("~")
        default_path = os.path.join(base_dir, default_name)
        path, _ = QFileDialog.getSaveFileName(
            self, "匯出執行日誌", default_path, "文字檔 (*.txt);;所有檔案 (*)"
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8") as log_file:
                log_file.write(self.log_output.toPlainText())
        except OSError as e:
            QMessageBox.warning(self, "匯出失敗", f"無法寫入日誌檔案:\n{e}")
            return
        QMessageBox.information(self, "匯出完成", f"日誌已儲存至:\n{path}")

    def dragEnterEvent(self, event):
        """Accept file/folder drags anywhere on the window."""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        """Route dropped files/folders to the input list."""
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile()]
        if paths:
            self._apply_dropped_paths(paths)
            event.acceptProposedAction()

    def _apply_dropped_paths(self, paths):
        """Add dropped files (or folder contents) to the input list.

        TS-merge mode expects a single folder, so only the first dropped directory
        is used there. Normal mode scans dropped folders one level deep and filters
        by the supported video extensions.
        """
        if self.mode_ts_merge_radio.isChecked():
            folder = next((path for path in paths if os.path.isdir(path)), None)
            if not folder:
                self.log_output.appendPlainText("TS 合併模式需要拖入包含 TS 檔的資料夾。")
                return
            self.input_path_edit.clear()
            self.input_path_edit.appendPlainText(folder)
            self.log_output.clear()
            return

        existing = {
            os.path.normcase(os.path.abspath(path))
            for path in self.input_path_edit.toPlainText().splitlines()
            if path.strip()
        }
        collected = []
        for path in paths:
            if os.path.isdir(path):
                try:
                    candidates = [
                        os.path.join(path, name) for name in sorted(os.listdir(path))
                    ]
                except OSError as e:
                    self.log_output.appendPlainText(f"無法讀取資料夾 {path}: {e}")
                    continue
            else:
                candidates = [path]

            for candidate in candidates:
                if not os.path.isfile(candidate):
                    continue
                if os.path.splitext(candidate)[1].lower() not in VIDEO_EXTENSIONS:
                    continue
                key = os.path.normcase(os.path.abspath(candidate))
                if key in existing:
                    continue
                existing.add(key)
                collected.append(candidate)

        if collected:
            self.input_path_edit.appendPlainText("\n".join(collected))
            self.log_output.appendPlainText(f"已加入 {len(collected)} 個拖放檔案。")

    def _load_settings(self):
        """Restore persisted UI preferences from QSettings."""
        settings = QSettings(SETTINGS_ORG, SETTINGS_APP)

        saved_level = settings.value("quality_level", DEFAULT_QUALITY_LEVEL)
        if saved_level in QUALITY_LEVELS:
            self._quality_level = saved_level

        if settings.value("mode") == "ts":
            self.mode_ts_merge_radio.setChecked(True)
        self.ts_copy_checkbox.setChecked(settings.value("ts_copy", False, type=bool))

        saved_extension = settings.value("extension", ".mp4")
        if self.extension_combo.findText(saved_extension) >= 0:
            self.extension_combo.setCurrentText(saved_extension)

        self.keep_res_checkbox.setChecked(settings.value("keep_res", False, type=bool))
        self.target_side_spinbox.setValue(settings.value("target_side", 1080, type=int))
        self.output_folder_edit.setText(settings.value("output_folder", ""))
        self.keep_subtitles_checkbox.setChecked(
            settings.value("keep_subtitles", True, type=bool)
        )
        self.no_overwrite_checkbox.setChecked(
            settings.value("no_overwrite", False, type=bool)
        )

        # GPU state is restored later, after the background NVENC probe succeeds.
        self.crf_spinbox.setValue(settings.value("crf", 18, type=int))
        self.target_bitrate_2pass_edit.setText(settings.value("bitrate_2pass", "4M"))
        self.vbr_target_edit.setText(settings.value("vbr_target", "5M"))
        self.vbr_min_edit.setText(settings.value("vbr_min", "3M"))
        self.vbr_max_edit.setText(settings.value("vbr_max", "7M"))
        self.vbr_buf_edit.setText(settings.value("vbr_buf", "14M"))
        self.crf_maxrate_edit.setText(settings.value("crf_maxrate", "0M"))
        self.crf_bufsize_edit.setText(settings.value("crf_bufsize", "0M"))

        if settings.value("twopass", False, type=bool):
            self.twopass_radio.setChecked(True)
        else:
            self.singlepass_radio.setChecked(True)
            if settings.value("vbr", False, type=bool):
                self.vbr_radio.setChecked(True)
            else:
                self.crf_radio.setChecked(True)

        # Signals fired while restoring may have rebuilt the combo; force the level.
        self._refresh_preset_options()

    def _save_settings(self):
        """Persist UI preferences so the next launch starts where the user left off."""
        settings = QSettings(SETTINGS_ORG, SETTINGS_APP)
        settings.setValue(
            "mode", "ts" if self.mode_ts_merge_radio.isChecked() else "normal"
        )
        settings.setValue("ts_copy", self.ts_copy_checkbox.isChecked())
        settings.setValue("extension", self.extension_combo.currentText())
        settings.setValue("quality_level", self._selected_quality_level())
        settings.setValue("keep_res", self.keep_res_checkbox.isChecked())
        settings.setValue("target_side", self.target_side_spinbox.value())
        settings.setValue("output_folder", self.output_folder_edit.text().strip())
        settings.setValue("keep_subtitles", self.keep_subtitles_checkbox.isChecked())
        settings.setValue("no_overwrite", self.no_overwrite_checkbox.isChecked())
        settings.setValue("gpu", self.gpu_checkbox.isChecked())
        settings.setValue("gpu_encoder", self.gpu_encoder_combo.currentText())
        settings.setValue("twopass", self.twopass_radio.isChecked())
        settings.setValue("vbr", self.vbr_radio.isChecked())
        settings.setValue("crf", self.crf_spinbox.value())
        settings.setValue("bitrate_2pass", self.target_bitrate_2pass_edit.text())
        settings.setValue("vbr_target", self.vbr_target_edit.text())
        settings.setValue("vbr_min", self.vbr_min_edit.text())
        settings.setValue("vbr_max", self.vbr_max_edit.text())
        settings.setValue("vbr_buf", self.vbr_buf_edit.text())
        settings.setValue("crf_maxrate", self.crf_maxrate_edit.text())
        settings.setValue("crf_bufsize", self.crf_bufsize_edit.text())
        settings.sync()

    def update_ui_state(self):
        """Update enabled/visible state based on selected options."""
        # Keep the unified quality list in sync (static list, cheap/idempotent).
        self._refresh_preset_options()

        # Update mode-related UI.
        is_ts_merge = self.mode_ts_merge_radio.isChecked()
        self.ts_copy_checkbox.setVisible(is_ts_merge)
        stream_copy = is_ts_merge and self.ts_copy_checkbox.isChecked()
        if is_ts_merge:
            self.input_label.setText("輸入包含 TS 檔的資料夾:")
            self.browse_button.setText("選擇資料夾...")
        else:
            self.input_label.setText("輸入影片 (可多選):")
            self.browse_button.setText("瀏覽...")

        # Resolution and preset are irrelevant when TS streams are copied as-is.
        self.keep_res_checkbox.setEnabled(not stream_copy)
        self.target_side_spinbox.setEnabled(
            not self.keep_res_checkbox.isChecked() and not stream_copy
        )
        self.preset_combo.setEnabled(not stream_copy)
        self.quality_group.setEnabled(not stream_copy)

        # GPU encoder options.
        for widget in self.gpu_widgets:
            widget.setVisible(self.gpu_checkbox.isChecked())

        # Two-pass vs single-pass.
        self.twopass_groupbox.setVisible(self.twopass_radio.isChecked())
        self.singlepass_groupbox.setVisible(self.singlepass_radio.isChecked())

        # CRF vs VBR (only visible in single-pass mode).
        if self.singlepass_radio.isChecked():
            self.crf_spinbox.setEnabled(self.crf_radio.isChecked())
            is_crf_checked = self.crf_radio.isChecked()
            for widget in self.crf_widgets:
                widget.setEnabled(is_crf_checked)
                widget.setVisible(is_crf_checked)

            self.vbr_groupbox.setVisible(self.vbr_radio.isChecked())
        else:
            self.crf_spinbox.setEnabled(False)
            self.vbr_groupbox.setVisible(False)

    def _remember_preset_selection(self, text):
        """Remember the unified quality level selected by the user."""
        if text in QUALITY_LEVELS:
            self._quality_level = text

    def _refresh_preset_options(self):
        """Populate the unified quality list and enforce the remembered level."""
        desired = (
            self._quality_level
            if self._quality_level in QUALITY_LEVELS
            else DEFAULT_QUALITY_LEVEL
        )
        existing = [self.preset_combo.itemText(i) for i in range(self.preset_combo.count())]
        if existing != QUALITY_LEVELS:
            # Block signals so refilling the combo does not look like a user change.
            self.preset_combo.blockSignals(True)
            self.preset_combo.clear()
            self.preset_combo.addItems(QUALITY_LEVELS)
            self.preset_combo.setCurrentText(desired)
            self.preset_combo.blockSignals(False)
        elif self.preset_combo.currentText() != desired:
            # Settings restoration happens after the list exists; apply it here.
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentText(desired)
            self.preset_combo.blockSignals(False)

    def _selected_quality_level(self):
        """Return the current unified quality level, falling back to the default."""
        level = self.preset_combo.currentText()
        if level in QUALITY_LEVELS:
            self._quality_level = level
            return level
        return DEFAULT_QUALITY_LEVEL

    def _selected_encoder_preset(self, use_gpu):
        """Map the unified quality level to the encoder-native preset name."""
        level = self._selected_quality_level()
        return GPU_PRESET_MAP[level] if use_gpu else CPU_PRESET_MAP[level]

    @staticmethod
    def _scaled_bitrate(value, factor):
        """Scale an ffmpeg bitrate string such as '4M' or '5000k' by a factor."""
        match = re.match(r"^(\d+(?:\.\d+)?)([kKmM]?)$", (value or "").strip())
        if not match:
            return value
        number = float(match.group(1)) * factor
        suffix = match.group(2)
        if suffix.lower() in ("k", "m"):
            return f"{number:g}{suffix}"
        return str(int(round(number)))

    def _subtitle_output_args(self, container, subtitle_codecs, subtitle_streams=None):
        """Return ffmpeg args that keep subtitles when the container supports them."""
        if not self.keep_subtitles_checkbox.isChecked() or not (
            subtitle_codecs or subtitle_streams
        ):
            return []

        codecs = [codec.lower() for codec in subtitle_codecs if codec]
        if container == ".mkv":
            # Matroska accepts text and image subtitles as-is.
            return ["-map", "0:s?", "-c:s", "copy"]
        if container in (".mp4", ".mov"):
            # MP4/MOV only carry text subtitles, converted to mov_text.
            text_codecs = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
            if subtitle_streams:
                text_streams = [
                    stream
                    for stream in subtitle_streams
                    if (stream.get("codec") or "").lower() in text_codecs
                ]
                skipped = sorted(
                    {
                        (stream.get("codec") or "未知").lower()
                        for stream in subtitle_streams
                        if (stream.get("codec") or "").lower() not in text_codecs
                    }
                )
                if skipped:
                    self.log_output.appendPlainText(
                        f"字幕編碼 {', '.join(skipped)} 無法放入 {container}，將略過該字幕軌。"
                    )
                if not text_streams:
                    return []
                args = []
                for stream in text_streams:
                    args.extend(["-map", f"0:{stream['index']}"])
                args.extend(["-c:s", "mov_text"])
                return args

            # Fallback when only codec names are available.
            unsupported = [codec for codec in codecs if codec not in text_codecs]
            if unsupported:
                self.log_output.appendPlainText(
                    f"字幕編碼 {', '.join(unsupported)} 無法放入 {container}，本次略過字幕。"
                )
                return []
            return ["-map", "0:s?", "-c:s", "mov_text"]
        # AVI and other containers cannot carry subtitles reliably.
        return []

    def _start_gpu_probe(self):
        """Probe NVENC encoders on a background thread so startup never blocks."""
        if self.gpu_probe_thread and self.gpu_probe_thread.isRunning():
            return

        # Keep the app on the safe CPU path until the probe proves NVENC works.
        self.gpu_checkbox.blockSignals(True)
        self.gpu_checkbox.setChecked(False)
        self.gpu_checkbox.blockSignals(False)
        self.gpu_checkbox.setEnabled(False)
        self.gpu_retry_button.setEnabled(False)
        self.gpu_checkbox.setText("使用 GPU 加速 (NVIDIA NVENC) - 偵測中…")
        self.update_ui_state()

        self.gpu_probe_thread = QThread()
        self.gpu_probe_worker = CallableWorker(detect_gpu_encoders)
        self.gpu_probe_worker.moveToThread(self.gpu_probe_thread)
        self.gpu_probe_thread.started.connect(self.gpu_probe_worker.run)
        self.gpu_probe_worker.finished.connect(self._on_gpu_probe_finished)
        self.gpu_probe_thread.start()

    def _on_gpu_probe_finished(self, result):
        """Apply the background NVENC probe result to the UI."""
        self._stop_gpu_probe_thread()
        if isinstance(result, Exception):
            usable, error = [], f"GPU 偵測發生錯誤：{result}"
        else:
            usable, error = result

        if usable:
            self.gpu_available = True
            current = self.gpu_encoder_combo.currentText()
            self.gpu_encoder_combo.clear()
            self.gpu_encoder_combo.addItems(usable)
            if current in usable:
                self.gpu_encoder_combo.setCurrentText(current)
            self.gpu_checkbox.setEnabled(True)
            self.gpu_checkbox.setText("使用 GPU 加速 (NVIDIA NVENC)")
            self.gpu_checkbox.setToolTip("")
            self.gpu_retry_button.setEnabled(True)
            self.log_output.appendPlainText(
                f"GPU 偵測完成，可用編碼器: {', '.join(usable)}"
            )
            # Restore the persisted preference only now that a probe succeeded,
            # and never switch encoders while a batch is already running.
            if self.start_button.isEnabled():
                settings = QSettings(SETTINGS_ORG, SETTINGS_APP)
                self.gpu_checkbox.setChecked(settings.value("gpu", True, type=bool))
                saved_encoder = settings.value("gpu_encoder", "")
                if saved_encoder and self.gpu_encoder_combo.findText(saved_encoder) >= 0:
                    self.gpu_encoder_combo.setCurrentText(saved_encoder)
            else:
                self.log_output.appendPlainText(
                    "批次進行中，GPU 設定將於下次啟動後套用。"
                )
            self.update_ui_state()
            return

        self.gpu_available = False
        reason = error or "未偵測到可用的 NVENC 編碼器。"
        # Disable instead of leaving a checkbox that is guaranteed to fail.
        self.gpu_checkbox.setChecked(False)
        self.gpu_checkbox.setEnabled(False)
        self.gpu_checkbox.setText("使用 GPU 加速 (NVIDIA NVENC) - 偵測失敗")
        self.gpu_checkbox.setToolTip(reason)
        self.gpu_retry_button.setEnabled(True)
        self.log_output.appendPlainText(f"GPU 加速不可用，已改用 CPU。原因: {reason}")
        self.update_ui_state()

    def _stop_gpu_probe_thread(self):
        """Stop and release the background GPU probe thread."""
        if self.gpu_probe_thread:
            self.gpu_probe_thread.quit()
            if not self.gpu_probe_thread.wait(5000):
                # Closing during a slow driver probe must not leave a running
                # QThread to be destroyed with the window.
                self.log_output.appendPlainText("警告：GPU 偵測執行緒未在期限內結束，強制中止。")
                self.gpu_probe_thread.terminate()
                self.gpu_probe_thread.wait(1000)
        self.gpu_probe_thread = None
        self.gpu_probe_worker = None

    def _cleanup_stale_concat_workspaces(self):
        """Remove temp concat workspaces left behind by previous crashed runs."""
        try:
            removed = cleanup_stale_concat_workspaces()
        except Exception as e:
            self.log_output.appendPlainText(f"清理舊暫存資料夾時發生錯誤: {e}")
            return
        if removed:
            self.log_output.appendPlainText(f"已清理 {removed} 個舊的合併暫存資料夾。")

    def _is_ts_stream_copy(self):
        """Return True when TS merge should copy streams without re-encoding."""
        return self.mode_ts_merge_radio.isChecked() and self.ts_copy_checkbox.isChecked()

    def _validate_bitrate_settings(self):
        """Warn and return False when required bitrate fields are invalid."""
        if self._is_ts_stream_copy():
            return True

        if self.twopass_radio.isChecked():
            fields = [("兩階段目標位元率", self.target_bitrate_2pass_edit)]
        elif self.vbr_radio.isChecked():
            fields = [
                ("VBR 目標位元率", self.vbr_target_edit),
                ("VBR 最小位元率", self.vbr_min_edit),
                ("VBR 最大位元率", self.vbr_max_edit),
                ("VBR 緩衝區大小", self.vbr_buf_edit),
            ]
        else:
            # CRF maxrate/bufsize are optional, but the pair must match.
            maxrate = self.crf_maxrate_edit.text().strip()
            bufsize = self.crf_bufsize_edit.text().strip()
            maxrate_set = maxrate not in ("", "0", "0M")
            bufsize_set = bufsize not in ("", "0", "0M")
            if maxrate_set != bufsize_set:
                QMessageBox.warning(
                    self,
                    "設定錯誤",
                    "「最大位元率」與「緩衝區大小」必須同時填寫，或同時留空。",
                )
                return False
            return True

        for label, edit in fields:
            value = edit.text().strip()
            if not value or not re.match(BITRATE_PATTERN, value):
                QMessageBox.warning(
                    self,
                    "設定錯誤",
                    f"{label}格式不正確，請輸入例如 4M、5000k 或 800000。",
                )
                edit.setFocus()
                return False
        return True

    def _container_compatibility_warning(self):
        """Return a warning for container/codec combinations with poor support."""
        if self.extension_combo.currentText().lower() != ".avi":
            return None
        if self._is_ts_stream_copy():
            return (
                "AVI 對直接複製的 TS 串流（HEVC/AV1/AAC）相容性不佳，"
                "建議改用 .mkv 或 .mp4。"
            )
        return (
            "AVI 對 AAC 音訊與 HEVC/AV1 影片的相容性不佳，"
            "部分播放器可能無法正常播放。建議改用 .mkv 或 .mp4。"
        )

    def _start_ts_stream_copy(self, concat_file_path, output_path, video_info):
        """Merge TS segments with stream copy, ignoring re-encode settings."""
        container = self.extension_combo.currentText().lower()
        has_audio = video_info.get("has_audio", True)
        audio_codec = (video_info.get("audio_codec") or "").lower()
        # Sampled segments may carry different codecs; treat any unsafe one as a
        # reason to re-encode audio, and warn when video codecs are mixed.
        audio_codecs = {
            codec.lower() for codec in (video_info.get("audio_codecs") or []) if codec
        }
        if not audio_codecs and audio_codec:
            audio_codecs = {audio_codec}
        video_codecs = {
            codec.lower() for codec in (video_info.get("video_codecs") or []) if codec
        }
        if len(video_codecs) > 1:
            self.log_output.appendPlainText(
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
        # Tag HEVC in MP4/MOV so Apple players recognise it.
        if container in (".mp4", ".mov") and video_info.get("codec") == "hevc":
            cmd.extend(["-tag:v", "hvc1"])
        # MP4/MOV cannot carry every broadcast audio codec (for example MP2),
        # so keep the video untouched and re-encode only the audio in that case.
        if (
            has_audio
            and container in (".mp4", ".mov")
            and bool(audio_codecs - MP4_AUDIO_CODECS)
        ):
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            self.log_output.appendPlainText(
                f"音訊編碼 {', '.join(sorted(audio_codecs)) or '未知'} 無法直接放入 "
                f"{container}，將只重新編碼音訊為 AAC。"
            )
        if container == ".mp4":
            # Fast-start also works for stream copy (rewrites the moov atom).
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(output_path)
        self.log_output.appendPlainText("TS 直接合併模式：不重新編碼，忽略解析度與品質設定。")
        self.start_thread(cmd, video_info["duration"], expected_output=output_path)

    def reset_ui_for_new_batch(self):
        """Reset UI for a new batch task."""
        self._cleanup_concat_workspace()
        self.stop_requested = False
        self.second_pass_info = None
        self.current_pass = 0
        self.stop_button.setVisible(False)
        self.stop_button.setEnabled(True)
        self.set_controls_enabled(True)
        self.input_path_edit.clear()
        self.log_output.clear()
        self.batch_progress_label.setText("")
        self.progress_bar.setValue(0)
        self.batch_is_finished = False

    def start_conversion(self):
        """Start batch conversion, or reset UI after completion."""
        # If previous batch finished, button acts as reset.
        if self.batch_is_finished:
            self.reset_ui_for_new_batch()
            return

        if not self._validate_bitrate_settings():
            return

        raw_paths = [path.strip() for path in self.input_path_edit.toPlainText().split("\n") if path.strip()]
        missing_paths = [path for path in raw_paths if not os.path.exists(path)]
        missing_set = set(missing_paths)

        input_paths = []
        duplicate_paths = []
        seen_paths = set()
        for path in raw_paths:
            if path in missing_set:
                continue
            key = os.path.normcase(os.path.abspath(path))
            if key in seen_paths:
                duplicate_paths.append(path)
                continue
            seen_paths.add(key)
            input_paths.append(path)

        if not input_paths:
            QMessageBox.warning(self, "錯誤", "請選擇有效的輸入來源！")
            return

        container_warning = self._container_compatibility_warning()
        if container_warning:
            reply = QMessageBox.question(
                self,
                "格式相容性提醒",
                container_warning + "\n\n仍要繼續嗎？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        # Initialize queue and state.
        self.file_queue = input_paths
        self.total_files = len(input_paths)
        self.success_files = []
        self.failed_files = []

        self.log_output.clear()
        self.log_output.appendPlainText(f"準備處理 {self.total_files} 個檔案...")
        for path in missing_paths:
            self.log_output.appendPlainText(f"找不到檔案，已略過: {path}")
        for path in duplicate_paths:
            self.log_output.appendPlainText(f"重複的輸入已略過: {path}")
        self.set_controls_enabled(False)

        # Start queue processing.
        self.process_next_file_in_queue()

    def process_next_file_in_queue(self):
        """Process next file in queue."""
        if not self.file_queue:
            self.finish_batch()
            return

        # Peek current path.
        input_path = self.file_queue[0]
        # A new file always starts in single-pass state; 2-pass sets this later.
        self.current_pass = 0

        # Reset per-file progress and ETA state.
        self.current_speed = 0.0
        self._current_file_percent = 0
        self.progress_bar.setValue(0)
        processed_count = len(self.success_files) + len(self.failed_files)
        overall = int(processed_count / max(self.total_files, 1) * 100)
        self.progress_bar.setFormat(f"整體進度 {overall}%")
        self._refresh_progress_labels()

        # --- Output path logic ---
        manual_output_folder = self.output_folder_edit.text().strip()
        output_path = ""
        try:
            if manual_output_folder:
                # Manual output folder: never overwrite an existing file, rename instead.
                output_dir = manual_output_folder
                os.makedirs(output_dir, exist_ok=True)
                basename = os.path.basename(input_path)
                filename, _ = os.path.splitext(basename)
                extension = self.extension_combo.currentText()
                candidate_path = os.path.join(output_dir, f"{filename}{extension}")
                output_path = self._make_unique_output_path(candidate_path)
                if output_path != candidate_path:
                    self.log_output.appendPlainText(
                        f"輸出檔已存在，自動改名為: {os.path.basename(output_path)}"
                    )
            else:
                # Default: create subfolder under input directory.
                input_dir = os.path.dirname(input_path)
                if self.keep_res_checkbox.isChecked():
                    res_str = "original"
                else:
                    res_str = f"{self.target_side_spinbox.value()}p"

                output_dir_with_subfolder = os.path.join(input_dir, res_str)
                os.makedirs(output_dir_with_subfolder, exist_ok=True)
                basename = os.path.basename(input_path)
                filename, _ = os.path.splitext(basename)
                extension = self.extension_combo.currentText()
                output_path = os.path.join(output_dir_with_subfolder, f"{filename}{extension}")
                if self.no_overwrite_checkbox.isChecked():
                    unique_path = self._make_unique_output_path(output_path)
                    if unique_path != output_path:
                        self.log_output.appendPlainText(
                            f"輸出檔已存在，自動改名為: {os.path.basename(unique_path)}"
                        )
                    output_path = unique_path
        except Exception as e:
            self.log_output.appendPlainText(f"\n錯誤：無法建立輸出路徑。請檢查權限。\n{e}")
            self.failed_files.append((os.path.basename(input_path), str(e)))
            self.file_queue.pop(0)
            QTimer.singleShot(0, self.process_next_file_in_queue)
            return

        # Store path for log cleanup.
        self.last_output_path = output_path

        input_abs = os.path.normcase(os.path.abspath(input_path))
        output_abs = os.path.normcase(os.path.abspath(output_path))
        if input_abs == output_abs:
            self.log_output.appendPlainText(f"\n錯誤：輸入與輸出路徑相同，已跳過檔案: {input_path}")
            self.failed_files.append((os.path.basename(input_path), "輸入與輸出路徑相同"))
            self.file_queue.pop(0)
            QTimer.singleShot(0, self.process_next_file_in_queue)
            return

        self.log_output.appendPlainText(f"\n--- 開始處理: {os.path.basename(input_path)} ---")
        is_ts_merge = self.mode_ts_merge_radio.isChecked()
        self._begin_probe(input_path, is_ts_merge)

    def _begin_probe(self, input_path, is_ts_merge):
        """Probe the input off the GUI thread so ffprobe cannot freeze the window."""
        if self.stop_requested:
            self._finish_interrupted_batch()
            return

        self._probe_token += 1
        token = self._probe_token
        self._probe_cancel_event = threading.Event()
        cancel_event = self._probe_cancel_event
        logs = []

        def _probe():
            # Runs on the worker thread; never touch widgets here.
            if is_ts_merge:
                return get_ts_folder_info(
                    input_path,
                    log_callback=logs.append,
                    cancel_callback=cancel_event.is_set,
                )
            info, error = get_video_info(input_path)
            return info, [], error

        self.probe_thread = QThread()
        self.probe_worker = CallableWorker(_probe)
        self.probe_worker.moveToThread(self.probe_thread)
        self.probe_thread.started.connect(self.probe_worker.run)
        self.probe_worker.finished.connect(
            lambda result: self._on_probe_finished(
                token, input_path, is_ts_merge, logs, result
            )
        )
        self.probe_thread.start()

    def _on_probe_finished(self, token, input_path, is_ts_merge, logs, result):
        """Continue the queue once the background probe returns."""
        self._stop_probe_thread()
        # Ignore results from a superseded probe or a window that is closing.
        if token != self._probe_token or self._closing:
            return

        for message in logs:
            self.log_output.appendPlainText(message)

        if self.stop_requested:
            self._finish_interrupted_batch()
            return

        if isinstance(result, Exception):
            video_info, ts_files, error = None, [], f"探測影片時發生錯誤：{result}"
        else:
            video_info, ts_files, error = result

        if error or not video_info:
            message = error or "無法取得影片資訊"
            self.log_output.appendPlainText(f"錯誤: {message}")
            self.failed_files.append((os.path.basename(input_path), message))
            self.file_queue.pop(0)
            QTimer.singleShot(0, self.process_next_file_in_queue)
            return

        self.log_output.appendPlainText(
            f"影片資訊: {video_info['width']}x{video_info['height']}, "
            f"時長: {video_info['duration']:.2f}秒, "
            f"編碼: {video_info['codec']}"
        )

        concat_file_path = None
        if is_ts_merge:
            # Build the concat list in a temp folder so the source stays untouched.
            try:
                self.concat_workspace = create_concat_workspace()
                concat_file_path = build_concat_list_file(
                    input_path, ts_files, list_dir=self.concat_workspace
                )
            except Exception as e:
                self._cleanup_concat_workspace()
                message = f"建立合併列表失敗: {e}"
                self.log_output.appendPlainText(message)
                self.failed_files.append((os.path.basename(input_path), message))
                self.file_queue.pop(0)
                QTimer.singleShot(0, self.process_next_file_in_queue)
                return

        # TS copy mode bypasses all resolution, preset and bitrate settings.
        if is_ts_merge and self.ts_copy_checkbox.isChecked():
            self._start_ts_stream_copy(
                concat_file_path, self.last_output_path, video_info
            )
            return

        self._start_encode(input_path, is_ts_merge, concat_file_path, video_info)

    def _stop_probe_thread(self):
        """Stop and release the background probe thread."""
        if self.probe_thread:
            self.probe_thread.quit()
            if not self.probe_thread.wait(5000):
                # A hung ffprobe (20s timeout per sample, up to 5 samples) must
                # not be destroyed while running when the window closes.
                self.log_output.appendPlainText("警告：探測執行緒未在期限內結束，強制中止。")
                self.probe_thread.terminate()
                self.probe_thread.wait(1000)
        self.probe_thread = None
        self.probe_worker = None

    def _start_encode(self, input_path, is_ts_merge, concat_file_path, video_info):
        """Build the encode command from probe results and start the worker."""
        # The output path was resolved before probing; reuse it for logs and muxing.
        output_path = self.last_output_path
        cmd = [FFMPEG_PATH, "-y"]

        # --- Step 1: Select hardware decoder dynamically ---
        use_gpu = self.gpu_checkbox.isChecked()
        hw_decoder = None

        if use_gpu:
            supported_decoders = {
                "h264": "h264_cuvid",
                "hevc": "hevc_cuvid",
                "vp9": "vp9_cuvid",
                "av1": "av1_cuvid",
                "mpeg2video": "mpeg2_cuvid",
                "mpeg4": "mpeg4_cuvid",
                "vc1": "vc1_cuvid",
                "vp8": "vp8_cuvid",
            }
            input_codec = video_info.get("codec", "")
            if input_codec in supported_decoders:
                hw_decoder = supported_decoders[input_codec]
                cmd.extend(["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"])
                cmd.extend(["-c:v", hw_decoder])
                self.log_output.appendPlainText(f"偵測到支援的編碼 '{input_codec}'，使用硬體解碼器: {hw_decoder}")
            else:
                self.log_output.appendPlainText(f"警告: 輸入編碼 '{input_codec}' 不在支援的硬解列表中，將使用 CPU 軟解。")

        # Add input file. The same arguments are reused by the 2-pass CPU commands.
        if is_ts_merge:
            input_args = ["-f", "concat", "-safe", "0", "-i", concat_file_path]
        else:
            input_args = ["-i", input_path]
        cmd.extend(input_args)

        # Map the first real video stream (uppercase V excludes cover art) and all
        # audio streams. Without -map ffmpeg only keeps one stream per type.
        cmd.extend(["-map", "0:V:0", "-map", "0:a?"])

        # --- Step 2: Video filter (VF) ---
        vf = []
        if not self.keep_res_checkbox.isChecked():
            target_side = self.target_side_spinbox.value()
            w, h = video_info["width"], video_info["height"]
            if min(w, h) > target_side:
                if w < h:
                    new_w, new_h = target_side, int(target_side * h / w)
                else:
                    new_h, new_w = target_side, int(target_side * w / h)

                new_w = new_w if new_w % 2 == 0 else new_w + 1
                new_h = new_h if new_h % 2 == 0 else new_h + 1

                if hw_decoder:
                    vf.append(f"scale_cuda={new_w}:{new_h}")
                elif use_gpu and not hw_decoder:
                    vf.append(f"hwupload_cuda,scale_cuda={new_w}:{new_h}")
                else:
                    vf.append(f"scale={new_w}:{new_h}")

                self.log_output.appendPlainText(f"將縮放至: {new_w}x{new_h}")
            else:
                self.log_output.appendPlainText("影片解析度不大於目標值，不進行縮放。")

        if vf:
            cmd.extend(["-vf", ",".join(vf)])

        # --- Step 3: Select encoder ---
        encoder = "libx264"
        if use_gpu:
            encoder = self.gpu_encoder_combo.currentText()

        cmd.extend(["-c:v", encoder])
        # Map the unified quality level to the active encoder's native preset.
        cmd.extend(["-preset", self._selected_encoder_preset(use_gpu)])

        # --- Step 4: Quality and bitrate settings ---
        if self.twopass_radio.isChecked() and not use_gpu:
            self.current_pass = 1
            log_file_prefix = os.path.splitext(output_path)[0] + "_ffmpeg2pass"

            # CPU 2-pass intentionally skips hardware decoding; reuse the input args
            # so TS-merge mode sends the concat list instead of the folder path.
            cmd_pass1 = [FFMPEG_PATH, "-y"] + input_args
            if vf:
                cmd_pass1.extend(["-vf", ",".join(vf)])
            cmd_pass1.extend(
                [
                    "-map",
                    "0:V:0",
                    "-c:v",
                    encoder,
                    "-preset",
                    self._selected_encoder_preset(use_gpu),
                    # Fixed 8-bit 4:2:0 keeps the output playable on common devices.
                    "-pix_fmt",
                    "yuv420p",
                    "-b:v",
                    self.target_bitrate_2pass_edit.text(),
                    "-pass",
                    "1",
                    "-passlogfile",
                    log_file_prefix,
                    "-f",
                    "mp4",
                    "-an",
                    "NUL" if sys.platform == "win32" else "/dev/null",
                ]
            )

            cmd_pass2 = [FFMPEG_PATH, "-y"] + input_args
            if vf:
                cmd_pass2.extend(["-vf", ",".join(vf)])
            cmd_pass2.extend(
                [
                    "-map",
                    "0:V:0",
                    "-map",
                    "0:a?",
                    "-c:v",
                    encoder,
                    "-preset",
                    self._selected_encoder_preset(use_gpu),
                    "-pix_fmt",
                    "yuv420p",
                    "-b:v",
                    self.target_bitrate_2pass_edit.text(),
                    "-pass",
                    "2",
                    "-passlogfile",
                    log_file_prefix,
                ]
            )
            if video_info.get("has_audio", True):
                cmd_pass2.extend(["-c:a", "aac", "-b:a", "192k"])
            else:
                # Silent input: -b:a would only emit an "option not used" warning.
                cmd_pass2.append("-an")
            container = self.extension_combo.currentText().lower()
            cmd_pass2.extend(
                self._subtitle_output_args(
                    container,
                    video_info.get("subtitle_codecs") or [],
                    video_info.get("subtitle_streams") or [],
                )
            )
            if container == ".mp4":
                cmd_pass2.extend(["-movflags", "+faststart"])
            cmd_pass2.append(output_path)

            # Pass 1 writes no file, so only pass 2 verifies its output.
            self.second_pass_info = (cmd_pass2, video_info["duration"], output_path)
            self.log_output.appendPlainText("\n--- 開始第一階段編碼 ---")
            self.start_thread(cmd_pass1, video_info["duration"])
            return

        # Single-pass or GPU encoding.
        else:
            if use_gpu:
                cmd.extend(
                    [
                        "-spatial-aq",
                        "1",  # Enable spatial AQ.
                        "-temporal-aq",
                        "1",  # Enable temporal AQ.
                        "-rc-lookahead",
                        "32",  # Enable 32-frame lookahead.
                    ]
                )

            if self.twopass_radio.isChecked() and use_gpu:
                self.log_output.appendPlainText("GPU 模式下，兩階段編碼將以高品質 VBR 模式執行。")
                target_bitrate = self.target_bitrate_2pass_edit.text()
                cmd.extend(
                    [
                        "-b:v",
                        target_bitrate,
                        "-maxrate",
                        target_bitrate,
                        # NVENC VBR needs a buffer; 2x maxrate is a stable default.
                        "-bufsize",
                        self._scaled_bitrate(target_bitrate, 2),
                    ]
                )

            elif self.crf_radio.isChecked():
                if use_gpu:
                    cmd.extend(["-rc", "vbr", "-cq", str(self.crf_spinbox.value())])
                else:
                    cmd.extend(["-crf", str(self.crf_spinbox.value())])

                crf_maxrate = self.crf_maxrate_edit.text().strip()
                crf_bufsize = self.crf_bufsize_edit.text().strip()
                if crf_maxrate in ["", "0", "0M"]:
                    crf_maxrate = None
                if crf_bufsize in ["", "0", "0M"]:
                    crf_bufsize = None
                if crf_maxrate and crf_bufsize:
                    cmd.extend(["-maxrate", crf_maxrate, "-bufsize", crf_bufsize])

            else:  # VBR
                if use_gpu:
                    cmd.extend(["-rc", "vbr"])
                cmd.extend(
                    [
                        "-b:v",
                        self.vbr_target_edit.text(),
                        "-minrate",
                        self.vbr_min_edit.text(),
                        "-maxrate",
                        self.vbr_max_edit.text(),
                        "-bufsize",
                        self.vbr_buf_edit.text(),
                    ]
                )

        # libx264 keeps the source pixel format by default; force 8-bit 4:2:0 so
        # 10-bit/4:4:4 sources still play on common devices. GPU path is left to NVENC.
        if not use_gpu:
            cmd.extend(["-pix_fmt", "yuv420p"])

        # --- Step 5: Audio and output ---
        if video_info.get("has_audio", True):
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            # Silent input: -b:a would only emit an "option not used" warning.
            cmd.append("-an")
        container = self.extension_combo.currentText().lower()
        cmd.extend(
            self._subtitle_output_args(
                container,
                video_info.get("subtitle_codecs") or [],
                video_info.get("subtitle_streams") or [],
            )
        )
        if container == ".mp4":
            # Move the index to the front so the MP4 can start playing while downloading.
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(output_path)

        # --- Start worker thread ---
        self.start_thread(cmd, video_info["duration"], expected_output=output_path)

    def finish_batch(self, interrupted=False):
        """Handle batch completion or a user-requested stop."""
        self._cleanup_concat_workspace()
        self.stop_button.setVisible(False)

        if interrupted:
            self.log_output.appendPlainText("\n--- 批次已由使用者停止 ---")
            self.batch_progress_label.setText(
                f"批次已停止！成功 {len(self.success_files)} 個，失敗 {len(self.failed_files)} 個。"
            )
            title = "批次已停止"
            heading = "批次轉檔已停止！"
        else:
            self.log_output.appendPlainText("\n--- 所有檔案處理完畢 ---")
            self.batch_progress_label.setText(f"批次處理完成！總計 {self.total_files} 個檔案。")
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("整體進度 100%")
            title = "批次完成"
            heading = "批次轉檔完成！"

        # Mark batch as finished.
        self.batch_is_finished = True
        # Re-enable button and change action to reset.
        self.start_button.setEnabled(True)
        self.start_button.setText("完成 (返回設定)")

        summary_message = f"{heading}\n\n成功: {len(self.success_files)} 個\n失敗: {len(self.failed_files)} 個"
        if self.failed_files:
            summary_message += "\n\n失敗的檔案列表 (詳見日誌):\n"
            summary_message += "\n".join([f"- {name}" for name, reason in self.failed_files])

        QMessageBox.information(self, title, summary_message)

    def start_thread(self, command, duration, expected_output=None):
        """Create and start background worker thread."""
        self.current_duration = duration
        self.thread = QThread()
        self.worker = Worker(command, duration, expected_output=expected_output)
        self.worker.moveToThread(self.thread)

        self.thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.on_conversion_finished)
        self.worker.progress_update.connect(self.update_progress_bar)
        self.worker.speed_update.connect(self.update_speed)
        self.worker.log_message.connect(self.append_log)

        self.thread.start()

    def request_stop(self):
        """Confirm and stop the running batch safely."""
        thread_running = bool(self.thread and self.thread.isRunning())
        probe_running = bool(self.probe_thread and self.probe_thread.isRunning())
        if not thread_running and not probe_running:
            return

        reply = QMessageBox.question(
            self,
            "停止轉檔",
            "確定要停止目前的轉檔嗎？\n剩餘的檔案將不會處理。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self.stop_requested = True
        self.stop_button.setEnabled(False)
        self.log_output.appendPlainText("\n正在停止轉檔...")
        # A running probe cannot be interrupted mid-call; the flag makes it abort
        # between TS samples and lets the finished handler finalize the batch.
        if self._probe_cancel_event:
            self._probe_cancel_event.set()
        if self.worker:
            self.worker.stop()

    def on_conversion_finished(self, success, message):
        """Handle a worker finishing: advance 2-pass or finish the current file."""
        # The worker has already returned from run() when this queued signal is
        # delivered, so the thread can be released before deciding the next step.
        self._stop_current_thread()

        # Closing the window must not trigger batch dialogs or queue advances.
        if self._closing:
            return

        if self.stop_requested:
            self._finish_interrupted_batch()
            return

        if not self.file_queue:
            # Defensive: popping an empty queue here used to abort the whole app.
            self.log_output.appendPlainText("警告：收到完成通知時佇列為空，已忽略。")
            return

        finished_file = self.file_queue[0]
        was_2_pass_pass1 = self.current_pass == 1

        # Pass 1 succeeded: keep the file in the queue and run pass 2 next.
        if success and was_2_pass_pass1 and self.second_pass_info:
            self.log_output.appendPlainText("\n--- 第一階段完成，開始第二階段編碼 ---")
            self.current_pass = 2
            cmd, duration, expected_output = self.second_pass_info
            self.second_pass_info = None
            self.start_thread(cmd, duration, expected_output=expected_output)
            return

        # Terminal state: single pass done, pass 1 failed, or pass 2 done.
        self.file_queue.pop(0)
        if success:
            self.success_files.append(os.path.basename(finished_file))
            self.log_output.appendPlainText(f"--- 檔案 {os.path.basename(finished_file)} 轉檔成功 ---")
        else:
            self.failed_files.append((os.path.basename(finished_file), message))
            self.log_output.appendPlainText(f"--- 檔案 {os.path.basename(finished_file)} 轉檔失敗 ---\n{message}")

        was_2_pass = self.current_pass in (1, 2)
        self.second_pass_info = None
        self.current_pass = 0

        # Clean 2-pass logs after pass 2, and also when pass 1 failed midway.
        if was_2_pass:
            self.cleanup_pass_log_files(self.last_output_path)

        self._cleanup_concat_workspace()
        # Defer the next file so the UI can repaint and errors cannot stack up.
        QTimer.singleShot(0, self.process_next_file_in_queue)

    def _finish_interrupted_batch(self):
        """Finalize state after the user stops the running batch."""
        current_file = self.file_queue[0] if self.file_queue else None
        if current_file:
            self.failed_files.append((os.path.basename(current_file), "使用者中止轉檔"))
            self.log_output.appendPlainText(f"--- 已停止: {os.path.basename(current_file)} ---")

        self.file_queue = []
        self.second_pass_info = None
        self.current_pass = 0
        self.stop_requested = False
        # A stopped pass 1 can leave its log files behind.
        self.cleanup_pass_log_files(self.last_output_path)
        self._cleanup_concat_workspace()
        self.finish_batch(interrupted=True)

    def _stop_current_thread(self):
        """Stop and release the finished worker thread."""
        if self.thread:
            self.thread.quit()
            if not self.thread.wait(5000):
                self.log_output.appendPlainText("警告：背景執行緒未在期限內結束。")
        self.thread = None
        self.worker = None

    def _cleanup_concat_workspace(self):
        """Remove the temporary concat workspace for the current job, if any."""
        if self.concat_workspace:
            remove_concat_workspace(self.concat_workspace)
            self.concat_workspace = None

    def _make_unique_output_path(self, path):
        """Return a non-existing path by adding ' (n)' before the extension."""
        if not os.path.exists(path):
            return path

        stem, extension = os.path.splitext(path)
        counter = 1
        while True:
            candidate = f"{stem} ({counter}){extension}"
            if not os.path.exists(candidate):
                return candidate
            counter += 1

    def cleanup_pass_log_files(self, output_path_for_logs):
        """Clean every 2-pass log file sharing the output prefix."""
        if not output_path_for_logs:
            return

        log_file_prefix = os.path.splitext(output_path_for_logs)[0] + "_ffmpeg2pass"
        # Glob the prefix so ffmpeg version-specific suffixes (.mbtree, .temp) go too.
        for log_file in glob.glob(log_file_prefix + "*"):
            try:
                if os.path.isfile(log_file):
                    os.remove(log_file)
                    self.log_output.appendPlainText(f"已刪除暫存日誌檔案: {log_file}")
            except OSError as e:
                self.log_output.appendPlainText(f"刪除日誌檔案 {log_file} 失敗: {e}")

    def update_progress_bar(self, value):
        """Map the current pass progress to the overall batch progress."""
        value = max(0, min(value, 100))
        if self.current_pass == 1:
            # Pass 1: 0-50% of the current file.
            file_percent = value / 2
        elif self.current_pass == 2:
            # Pass 2: 50-100% of the current file.
            file_percent = 50 + value // 2
        else:
            # Single pass.
            file_percent = value

        self._current_file_percent = file_percent
        processed = len(self.success_files) + len(self.failed_files)
        total = max(self.total_files, 1)
        overall = min(int((processed + file_percent / 100.0) / total * 100), 100)
        self.progress_bar.setValue(overall)
        self.progress_bar.setFormat(f"整體進度 {overall}%")
        self._refresh_progress_labels()

    def update_speed(self, speed):
        """Store the latest ffmpeg speed and refresh the ETA label."""
        if speed > 0:
            self.current_speed = speed
            self._refresh_progress_labels()

    def _refresh_progress_labels(self):
        """Show overall progress, current-file percent, speed and remaining time."""
        if not self.total_files:
            return

        processed = len(self.success_files) + len(self.failed_files)
        current_name = os.path.basename(self.file_queue[0]) if self.file_queue else "-"
        parts = [
            f"整體進度: {processed}/{self.total_files} 完成",
            f"目前檔案: {self._current_file_percent}%",
        ]
        if self.current_speed > 0 and self.current_duration > 0:
            remaining = (
                self.current_duration
                * (100 - self._current_file_percent)
                / 100.0
                / self.current_speed
            )
            parts.append(f"速度: {self.current_speed:.2f}x")
            parts.append(f"預估剩餘: {self._format_seconds(remaining)}")
        parts.append(f"檔案: {current_name}")
        self.batch_progress_label.setText(" | ".join(parts))

    @staticmethod
    def _format_seconds(seconds):
        """Format a second count as mm:ss or h:mm:ss."""
        total_seconds = max(0, int(seconds))
        hours, remainder = divmod(total_seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def append_log(self, text):
        self.log_output.appendPlainText(text)
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    def generate_summary(self):
        """Generate summary text for current settings."""
        if self._is_ts_stream_copy():
            self.summary_label.setText(
                f"TS 合併 (不重新編碼) | 輸出格式: {self.extension_combo.currentText()}"
            )
            return

        summary_lines = []

        # GPU
        if self.gpu_checkbox.isChecked():
            summary_lines.append(f"使用 GPU ({self.gpu_encoder_combo.currentText()})")
        else:
            summary_lines.append("使用 CPU (libx264)")

        # Quality level plus the encoder-native preset actually sent to ffmpeg.
        use_gpu = self.gpu_checkbox.isChecked()
        quality_level = self._selected_quality_level()
        summary_lines.append(
            f"編碼品質等級: {quality_level} (實際 preset: {self._selected_encoder_preset(use_gpu)})"
        )

        # Resolution and container.
        if self.keep_res_checkbox.isChecked():
            summary_lines.append("解析度: 保持原始")
        else:
            summary_lines.append(f"解析度: 短邊 {self.target_side_spinbox.value()}px")
        summary_lines.append(f"輸出格式: {self.extension_combo.currentText()}")

        # Encoding mode
        if self.twopass_radio.isChecked():
            if self.gpu_checkbox.isChecked():
                summary_lines.append(
                    f"GPU 高品質 VBR (單階段), 目標位元率: {self.target_bitrate_2pass_edit.text()}"
                )
            else:
                summary_lines.append(
                    f"兩階段編碼, 目標位元率: {self.target_bitrate_2pass_edit.text()}"
                )
        else:
            if self.crf_radio.isChecked():
                summary_lines.append(f"單階段編碼, CRF: {self.crf_spinbox.value()}")
            else:  # VBR
                summary_lines.append(
                    f"單階段編碼, VBR: {self.vbr_target_edit.text()} (Min: {self.vbr_min_edit.text()}, Max: {self.vbr_max_edit.text()})"
                )

        self.summary_label.setText(" | ".join(summary_lines))

    def set_controls_enabled(self, enabled):
        """Enable/disable and show/hide controls to optimize space."""
        # Handle start button separately.
        self.start_button.setEnabled(enabled)
        self.start_button.setText("開始轉檔" if enabled else "正在轉檔...")
        self.stop_button.setVisible(not enabled)
        self.stop_button.setEnabled(not enabled)

        # Show/hide main UI sections.
        self.file_group.setVisible(enabled)
        self.settings_group.setVisible(enabled)
        self.quality_group.setVisible(enabled)

        self.summary_group.setVisible(not enabled)
        self.batch_progress_label.setVisible(not enabled)
        self.progress_bar.setVisible(not enabled)
        self.log_group.setVisible(not enabled)

        if not enabled:
            # Generate and show summary when conversion starts.
            self.generate_summary()

    def closeEvent(self, event):
        """Handle window close event."""
        busy = bool(self.thread and self.thread.isRunning()) or bool(
            self.probe_thread and self.probe_thread.isRunning()
        )
        if busy:
            reply = QMessageBox.question(
                self,
                "警告",
                "轉檔仍在進行中，確定要結束嗎？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )

            if reply == QMessageBox.Yes:
                self._closing = True
                if self.worker:
                    self.worker.stop()
                if self._probe_cancel_event:
                    self._probe_cancel_event.set()
                self._stop_current_thread()
                self._stop_probe_thread()
                self._stop_gpu_probe_thread()
                if self.current_pass in (1, 2):
                    self.cleanup_pass_log_files(self.last_output_path)
                self._cleanup_concat_workspace()
                self._save_settings()
                event.accept()
            else:
                event.ignore()
        else:
            self._closing = True
            self._stop_probe_thread()
            self._stop_gpu_probe_thread()
            self._cleanup_concat_workspace()
            self._save_settings()
            event.accept()
