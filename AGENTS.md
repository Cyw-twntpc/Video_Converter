# AGENTS.md

Windows-targeted PyQt5 GUI wrapping `ffmpeg`/`ffprobe` for batch video conversion
(optional NVENC GPU path, optional TS-folder merge). There is no README, git repo,
test suite, CI, linter, or formatter — this file and the source are the source of truth.

## Run / verify

```powershell
python -m pip install -r requirements.txt   # PyQt5
python run.py                               # preferred entry point
python -c "import run"                      # fast, non-GUI import/wiring check
pyinstaller --noconfirm video_converter.spec  # optional one-file exe build
```

- `main.py` is only a compatibility shim that re-exports `run.main`.
- `ffmpeg` + `ffprobe` must be on `PATH`, or bundled at the PyInstaller `_MEIPASS` root
  (`utils/ffmpeg.py` resolves them **once at import**; changing `PATH` needs a restart).
- Run from the repo root: imports are top-level (`from ui.main_window import ...`), so
  executing files inside `ui/`, `core/`, or `utils/` directly fails.
- No automated tests exist; `python -m compileall .` is the only non-interactive check.
  Real verification means launching the GUI and converting a sample file.
- This directory is not a git working tree: there is no undo. Read files before
  overwriting them.

## Layout

- `run.py` — `QApplication` bootstrap (High-DPI attributes, Fusion style, maximized window).
- `ui/main_window.py` — the whole UI **and** all ffmpeg command construction, output-path
  logic, batch queue, 2-pass orchestration, and thread lifecycle (~1,500 lines). Nearly every
  functional change lands here; `utils/ffmpeg.py` only probes metadata, detects NVENC, and
  manages the TS concat list.
- `core/worker.py` — `Worker(QObject)` moved onto a `QThread`; spawns ffmpeg with
  `subprocess.Popen` and emits `progress_update`, `speed_update`, `log_message` /
  `finished(bool, str)`. `CallableWorker` runs a blocking callable (ffprobe/NVENC probe)
  off the GUI thread and emits its return value or exception.
- `utils/ffmpeg.py` — ffprobe JSON parsing, natural sort, TS-family file discovery
  (`.ts`/`.m2ts`/`.mts`), concat list, duration estimate, NVENC probing, plus the per-job
  temp concat workspace. `FFMPEG_PATH` / `FFPROBE_PATH` are module-level constants.

## Gotchas

- **GPU is enabled by default** (`hevc_nvenc`) **only when the startup probe succeeds**.
  The probe runs **asynchronously** after the window is shown (`QTimer.singleShot(0,
  _start_gpu_probe)` + `CallableWorker`), so a slow driver never delays startup; the
  checkbox stays disabled and unchecked until it finishes. `_start_gpu_probe()` calls
  `detect_gpu_encoders()` (in `utils/ffmpeg.py`), which first lists the NVENC encoders
  compiled into ffmpeg and then encodes one `lavfi` frame per encoder with the same
  AQ/lookahead options the real command uses. On failure the checkbox is **disabled** with
  a Chinese tooltip/log reason, and only verified encoders remain in the combo; the
  "重新偵測 GPU" button retries detection without restarting. The saved `gpu`/`gpu_encoder`
  preferences are applied only after a successful probe. The CPU fallback is `libx264` via
  the same checkbox. Hardware decode is chosen from a hardcoded codec->`*_cuvid` map.
- **The stop button is the only in-app way to abort a running batch.** `request_stop()`
  confirms, sets `stop_requested`, and calls `Worker.stop()` (terminate → `wait(3s)` →
  `kill()`); `Worker` guards its process handle with a `threading.Lock` because stop runs on
  the GUI thread. During the **background probe phase** it sets the cancel event instead,
  and `_on_probe_finished` finalizes through `_finish_interrupted_batch()`.
  `on_conversion_finished` does the same for ffmpeg instead of advancing the queue. Closing
  the window uses the same stop path, with `_closing` suppressing batch dialogs.
- **TS merge can copy streams without re-encoding.** `ts_copy_checkbox` adds a separate
  command (`-fflags +genpts`, concat demuxer, `-map 0:V:0 -map 0:a?`, `-c copy`) and
  disables resolution/preset/quality controls. `get_ts_folder_info` samples up to 5 segments
  and records `audio_codecs`/`video_codecs`; it re-encodes audio (AAC 192k) when **any**
  sampled audio codec cannot live in MP4/MOV (`MP4_AUDIO_CODECS`), and logs a warning when
  sampled video codecs differ. It tags HEVC as `hvc1` and adds `-movflags +faststart` for
  MP4. Input discovery accepts `.ts`, `.m2ts` and `.mts` (`TS_FILE_EXTENSIONS`). Duration
  still comes from the 5-file estimate, so the bar is approximate.
- **Probing never runs on the GUI thread.** `process_next_file_in_queue()` resolves the
  output path and calls `_begin_probe()`, which runs `get_video_info` / `get_ts_folder_info`
  on a `CallableWorker` thread; `_on_probe_finished()` (guarded by `_probe_token`) logs the
  result, builds the concat list, and starts encoding. Missing/invalid inputs advance the
  queue without blocking the window. `closeEvent` stops both the probe and GPU-probe threads.
- **Audio is detected per input** (`has_audio` / `audio_codec` from ffprobe); silent inputs
  get `-an` instead of `-c:a aac -b:a 192k` so ffmpeg does not warn about an unused option.
  `get_video_info` also returns `subtitle_codecs` for the subtitle path.
- **Failed jobs surface the real ffmpeg reason.** `Worker` keeps the last 40 stderr lines
  in `stderr_tail` and appends them to the failure message; the batch dialog only lists
  file names because those tails can be long.
- **Quality presets use one unified 7-level list.** `QUALITY_LEVELS` (top of
  `ui/main_window.py`) is shown in the combo for both CPU and GPU:
  `veryfast, faster, fast, medium, slow, slower, veryslow`. `CPU_PRESET_MAP` maps a level
  to the same-named libx264 preset; `GPU_PRESET_MAP` maps it to `p1..p7`
  (`veryfast→p1 … veryslow→p7`). `_selected_encoder_preset()` performs the mapping when
  building the ffmpeg command, so never send `preset_combo.currentText()` directly — NVENC
  rejects x264 names with `Error setting option preset`. Default level is `slow`
  (CPU `slow`, GPU `p5`).
- **"2-Pass" is CPU-only.** With GPU checked it silently becomes single-pass VBR
  (`-b:v` + `-maxrate` + `-bufsize` = 2×maxrate via `_scaled_bitrate`) and logs a note;
  `-pass 1/2` commands are built only when `not use_gpu`. Pass 1 must reuse `input_args`
  (the concat list in TS mode) — never pass the folder path to ffmpeg.
- **Only pop the batch queue in a terminal state.** `on_conversion_finished` keeps the
  current file at `file_queue[0]` through pass 1; popping on every worker signal loses the
  next file and aborts the app on a single-file 2-pass job. The queue is advanced via
  `QTimer.singleShot(0, ...)` so failures cannot grow the call stack.
- **Progress is scraped from ffmpeg stderr**, matching lines starting with
  `frame|size|time|bitrate|speed` and parsing `time=HH:MM:SS.xx` against the ffprobe
  duration. The same line yields `speed=Nx` for the ETA. `update_progress_bar` converts the
  per-pass percent into an **overall batch** percent (pass 1 = 0–50%, pass 2 = 50–100% of
  the current file), and the label shows current-file percent, speed and remaining time.
  Adding `-progress`/`-nostats` or moving stats to stdout freezes the bar.
- **TS merge writes its `concat_list.txt` into a per-job temp folder**
  (`create_concat_workspace`), with absolute forward-slash paths so the user's source
  folder is never touched. `build_concat_list_file(folder, files, list_dir)` now requires
  `list_dir`; the legacy in-source-folder mode is gone. Workspace cleanup must run on
  success, failure, and window close; startup also removes leftover
  `video_converter_concat_*` folders via `cleanup_stale_concat_workspaces()` (only its own
  temp prefix is touched, and only dirs untouched for an hour, so a concurrent instance's
  active workspace survives). Total duration is estimated from at most 5 probed files
  (`average * file_count`), so progress is approximate.
- **Outputs**: default `"<input_dir>/<target>p/"` or `"<input_dir>/original/"`, overwritten
  on rerun because ffmpeg runs with `-y`; the "輸出檔已存在時自動改名" checkbox (default off)
  routes that default output through `_make_unique_output_path` instead. A manual output
  folder never overwrites: an existing name becomes `name (1).mp4`, `name (2).mp4`, … Input
  path == output path is compared with `normcase(abspath(...))` and skipped.
- **Stream mapping and subtitles.** Every encode maps `0:V:0` (first real video, excluding
  cover art) and `0:a?` (all audio). The "保留字幕" checkbox (default **on**) adds
  `-map 0:s?` with `-c:s copy` for `.mkv`, converts text subtitles to `mov_text` for
  `.mp4`/`.mov`, skips image subtitles (PGS/DVD/DVB) with a log note, and adds nothing for
  `.avi`.
- **CPU output is forced to `-pix_fmt yuv420p`** (single-pass and both 2-pass commands) so
  10-bit/4:4:4 sources stay playable; the NVENC path is left to the encoder default.
- **A zero exit code is not success by itself.** `start_thread` passes the expected output
  path to `Worker`, which verifies the file exists and is non-empty for single-pass, pass 2,
  and TS-copy jobs; pass 1 has no output file and skips that check.
- `-spatial-aq`, `-temporal-aq`, `-rc-lookahead` are NVENC-only and appended only on the
  GPU single-pass path; audio is re-encoded to AAC 192k when an audio stream exists,
  otherwise `-an` is used.
- **Input and CLI hardening**: bitrate fields use a `QRegularExpressionValidator` plus a
  pre-start check (CRF maxrate/bufsize must be set together); missing and duplicate inputs
  are logged and skipped; `.avi` triggers a compatibility confirmation; ffprobe calls run
  hidden with a 20s timeout on a background thread (no `QApplication.processEvents`); the
  log keeps at most 5000 blocks.
- **Preferences persist via QSettings** (`VideoConverter` / `VideoConverter`): mode,
  TS-copy, extension, quality level, resolution, output folder, GPU/encoder, keep-subtitles,
  no-overwrite, pass/rate controls and bitrate fields are restored on launch and written in
  `closeEvent`. GPU is only restored when the startup probe succeeded. Drag & drop is
  handled by the window (`VIDEO_EXTENSIONS`; dropped folders are scanned one level deep), and
  the log can be exported as UTF-8 text (`export_log`). MP4 encodes and TS-copy merges add
  `-movflags +faststart`.
- Windows specifics are real, not incidental: `CREATE_NO_WINDOW`, `NUL` for the 2-pass
  sink, and 2-pass log cleanup by globbing the `*_ffmpeg2pass*` prefix.
- `video_converter.spec` builds a windowed one-file exe and bundles `ffmpeg`/`ffprobe`
  when they are on PATH at build time (kept at the `_MEIPASS` root). PyInstaller is not in
  `requirements.txt`; install it separately for builds.

## Conventions

- UI text, log output, and message boxes are Traditional Chinese; code comments and
  docstrings are English. Match both when editing.
- Pass ffmpeg arguments as a list (`command_list`, as in `Worker.__init__`), never as a
  shell string — paths contain spaces and CJK characters.
