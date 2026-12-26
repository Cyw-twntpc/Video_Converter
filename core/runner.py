"""UI-agnostic FFmpeg subprocess runner."""

import os
import re
import subprocess
import sys
import threading
from collections import deque
from typing import Callable, List, Optional, Tuple

PROGRESS_LINE_PATTERN = re.compile(r"^(frame|size|time|bitrate|speed)=.*")
SPEED_PATTERN = re.compile(r"speed=\s*([\d.]+)x")
TIME_PATTERN = re.compile(r"time=(\d{2}):(\d{2}):(\d{2})\.(\d{2})")


class FFmpegRunner:
    """Execute one FFmpeg command and report progress, speed, and logs via callbacks."""

    def __init__(
        self,
        command: List[str],
        duration: float,
        expected_output: Optional[str] = None,
        on_progress: Optional[Callable[[float], None]] = None,
        on_speed: Optional[Callable[[float], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        command_list = list(command)
        if "-nostdin" not in command_list:
            command_list.insert(1, "-nostdin")
        self.command_list = command_list
        self.command_str = " ".join(command_list)
        self.duration = duration
        self.expected_output = expected_output
        self._on_progress = on_progress
        self._on_speed = on_speed
        self._on_log = on_log
        self._process: Optional[subprocess.Popen] = None
        self._stop_requested = False
        self._process_lock = threading.Lock()
        self.stderr_tail: deque = deque(maxlen=40)

    def _emit_log(self, text: str) -> None:
        if self._on_log:
            self._on_log(text)

    def run(self) -> Tuple[bool, str]:
        """Run the FFmpeg subprocess synchronously; returns (success, message)."""
        try:
            if self._stop_requested:
                return False, "使用者手動中止轉檔。"

            self._emit_log("--- FFmpeg 命令 ---")
            self._emit_log(self.command_str)
            self._emit_log("---------------------")

            process = subprocess.Popen(
                self.command_list,
                stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            with self._process_lock:
                self._process = process

            if self._stop_requested:
                process.terminate()

            assert process.stderr is not None
            while True:
                line = process.stderr.readline()
                if not line:
                    break

                stripped = line.strip()
                if PROGRESS_LINE_PATTERN.match(stripped):
                    speed_match = SPEED_PATTERN.search(stripped)
                    if speed_match and self._on_speed:
                        self._on_speed(float(speed_match.group(1)))
                    if self.duration > 0 and self._on_progress:
                        time_match = TIME_PATTERN.search(stripped)
                        if time_match:
                            h, m, s, ms = map(int, time_match.groups())
                            current_time = h * 3600 + m * 60 + s + ms / 100
                            pct = max(0.0, min(100.0, (current_time / self.duration) * 100.0))
                            self._on_progress(pct)
                elif stripped:
                    self.stderr_tail.append(stripped)
                    self._emit_log(stripped)

            process.wait()

            if self._stop_requested:
                return False, "使用者手動中止轉檔。"

            if process.returncode == 0:
                if self.expected_output and not (
                    os.path.isfile(self.expected_output)
                    and os.path.getsize(self.expected_output) > 0
                ):
                    return (
                        False,
                        f"轉檔程序結束但未產生有效輸出檔：{self.expected_output}",
                    )
                if self._on_progress:
                    self._on_progress(100.0)
                return True, "轉檔成功完成！"

            error_msg = f"轉檔失敗 (返回碼: {process.returncode})"
            if self.stderr_tail:
                error_msg += "\n\nFFmpeg 錯誤訊息 (最後幾行):\n" + "\n".join(
                    self.stderr_tail
                )
            error_msg += "\n\n請檢查日誌輸出以了解詳細錯誤。"
            return False, error_msg

        except FileNotFoundError:
            return False, "錯誤：找不到 ffmpeg。請確保 FFmpeg 已安裝並加入系統 PATH。"
        except Exception as exc:
            return False, f"執行過程中發生未預期的錯誤：\n{exc}"

    def stop(self) -> None:
        """Terminate FFmpeg process, escalating to kill if it does not exit."""
        self._stop_requested = True
        with self._process_lock:
            process = self._process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            self._emit_log("使用者手動中止轉檔。")
