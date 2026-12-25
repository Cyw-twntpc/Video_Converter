"""Background FFmpeg worker."""

import os
import re
import subprocess
import sys
import threading
from collections import deque

from PyQt5.QtCore import QObject, pyqtSignal


class Worker(QObject):
    """Run FFmpeg in background to avoid freezing the GUI."""

    progress_update = pyqtSignal(int)
    speed_update = pyqtSignal(float)
    log_message = pyqtSignal(str)
    finished = pyqtSignal(bool, str)  # (is_success, message)

    def __init__(self, command, duration, expected_output=None):
        super().__init__()
        # Store original command list to avoid issues with spaces in paths.
        # -nostdin prevents ffmpeg from blocking on console input in a GUI app.
        command_list = list(command)
        if "-nostdin" not in command_list:
            command_list.insert(1, "-nostdin")
        self.command_list = command_list
        # Keep a string version for log output.
        self.command_str = " ".join(command_list)
        self.duration = duration
        # When set, a successful exit is only accepted if this file was produced.
        self.expected_output = expected_output
        self.process = None
        self._stop_requested = False
        # Guards the process handle against a concurrent stop() from the GUI thread.
        self._process_lock = threading.Lock()
        # Keep the tail of stderr so failures can show the real ffmpeg reason.
        self.stderr_tail = deque(maxlen=40)
        self.progress_line_pattern = re.compile(r"^(frame|size|time|bitrate|speed)=.*")

    def run(self):
        """Execute FFmpeg command and emit progress/log signals."""
        try:
            if self._stop_requested:
                self.finished.emit(False, "使用者手動中止轉檔。")
                return

            self.log_message.emit("--- FFmpeg 命令 ---")
            self.log_message.emit(self.command_str)
            self.log_message.emit("---------------------\n")

            process = subprocess.Popen(
                self.command_list,
                stderr=subprocess.PIPE,
                # FFmpeg writes all progress/logs to stderr; never leave stdout
                # as an unread pipe, otherwise a full buffer can deadlock the worker.
                stdout=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            with self._process_lock:
                self.process = process

            # A stop can arrive between thread start and Popen; honour it here.
            if self._stop_requested:
                process.terminate()

            while True:
                line = process.stderr.readline()
                if not line:
                    break

                # Progress lines are used for progress bar only.
                if self.progress_line_pattern.match(line.strip()):
                    # Speed drives the ETA shown next to the progress bar.
                    speed_match = re.search(r"speed=\s*([\d.]+)x", line)
                    if speed_match:
                        self.speed_update.emit(float(speed_match.group(1)))
                    if self.duration > 0:
                        match = re.search(r"time=(\d{2}):(\d{2}):(\d{2})\.(\d{2})", line)
                        if match:
                            h, m, s, ms = map(int, match.groups())
                            current_time = h * 3600 + m * 60 + s + ms / 100
                            percentage = int((current_time / self.duration) * 100)
                            self.progress_update.emit(percentage)
                else:
                    text = line.strip()
                    if text:
                        self.stderr_tail.append(text)
                    self.log_message.emit(text)

            process.wait()

            if process.returncode == 0:
                # A zero exit code does not guarantee a usable file (aborted mux,
                # no frames written, ...), so verify the expected output exists.
                if self.expected_output and not (
                    os.path.isfile(self.expected_output)
                    and os.path.getsize(self.expected_output) > 0
                ):
                    self.finished.emit(
                        False,
                        f"轉檔程序結束但未產生有效輸出檔：{self.expected_output}",
                    )
                    return
                self.progress_update.emit(100)
                self.finished.emit(True, "轉檔成功完成！")
            else:
                error_msg = f"轉檔失敗 (返回碼: {process.returncode})"
                if self.stderr_tail:
                    error_msg += "\n\nFFmpeg 錯誤訊息 (最後幾行):\n" + "\n".join(self.stderr_tail)
                error_msg += "\n\n請檢查日誌輸出以了解詳細錯誤。"
                self.finished.emit(False, error_msg)

        except FileNotFoundError:
            self.finished.emit(False, "錯誤：找不到 ffmpeg。請確保 FFmpeg 已安裝並加入系統 PATH。")
        except Exception as e:
            self.finished.emit(False, f"執行過程中發生未預期的錯誤：\n{e}")

    def stop(self):
        """Terminate FFmpeg process, escalating to kill if it does not exit."""
        self._stop_requested = True
        with self._process_lock:
            process = self.process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            self.log_message.emit("\n使用者手動中止轉檔。")


class CallableWorker(QObject):
    """Run a blocking callable on a worker thread and emit its result.

    Used for ffprobe/NVENC probing so slow media inspection never freezes the
    window. The callable must not touch Qt widgets; results are delivered by the
    ``finished`` signal on the GUI thread.
    """

    finished = pyqtSignal(object)

    def __init__(self, func):
        super().__init__()
        self._func = func

    def run(self):
        """Execute the callable and emit either its return value or the exception."""
        try:
            result = self._func()
        except Exception as e:  # Defensive: keep the GUI informed instead of dying.
            result = e
        self.finished.emit(result)

