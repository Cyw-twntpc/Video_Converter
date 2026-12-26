"""Integration with the bundled MakeMKV CLI (makemkvcon64.exe).

The CLI runtime files live under ``vendor/makemkv/`` in the source tree and are
packaged next to the app under ``_MEIPASS/makemkv/`` when frozen. The bundled
activation key in ``vendor/makemkv_data/app_key.txt`` is applied to
``HKCU\\Software\\MakeMKV\\app_Key`` only when the user has no existing key.
"""

import csv
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from typing import Callable, Dict, List, Optional, Tuple

from core.models import BlurayTitle

_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_PRGV_RE = re.compile(r"^PRGV:(\d+),(\d+),(\d+)")
_MAKEMKV_TEMP_PREFIX = "video_converter_makemkv_"
_MAKEMKV_REG_PATH = r"Software\MakeMKV"

# MakeMKV MSG codes that are informational and must not be treated as errors.
_MAKEMKV_BENIGN_MSG_CODES = {
    "1005",  # Application started / version banner
    "3007",  # Using direct disc access mode
    "3025",  # Title skipped because it is shorter than --minlength
    "3305",  # AACS directory absent, assuming unencrypted disc
    "3307",  # Title added
    "5011",  # Operation completed successfully
    "5042",  # No usable optical drive found (expected for ISO/file input)
}
_MAKEMKV_MIN_LENGTH_MSG_CODE = "3025"

# Substrings that indicate real MakeMKV failures (English and Chinese output).
# The benign "AACS directory does not exist / 假設為未加密光盤" notice is excluded.
_MAKEMKV_ERROR_KEYWORDS = (
    "error",
    "failed",
    "fail",
    "evaluation period has expired",
    "version is too old",
    "volume key is unknown",
    "corrupt",
    "失败",
    "錯誤",
    "错误",
    "無法",
    "无法",
    "過期",
    "过期",
)

# Standard MakeMKV TINFO attribute IDs (from robot-mode specification).
_TINFO_NAME = 2
_TINFO_CHAPTER_COUNT = 8
_TINFO_DURATION = 9
_TINFO_SIZE_BYTES = 11
_TINFO_OUTPUT_NAME = 27


def _parse_duration_hms(text: str) -> float:
    parts = (text or "").strip().split(":")
    if len(parts) != 3:
        return 0.0
    try:
        h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
        return h * 3600.0 + m * 60.0 + s
    except ValueError:
        return 0.0


def _parse_csv_fields(raw: str) -> List[str]:
    try:
        return next(csv.reader(io.StringIO(raw)))
    except StopIteration:
        return []


def get_bundled_makemkv_dir() -> str:
    """Return the directory that holds the bundled MakeMKV CLI files.

    Frozen builds use ``<_MEIPASS>/makemkv``; source runs use ``vendor/makemkv``
    at the project root.
    """
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
        return os.path.join(base, "makemkv")
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, "vendor", "makemkv")


def find_makemkvcon() -> Optional[str]:
    """Locate the bundled makemkvcon executable (system installs are ignored)."""
    bundled_dir = get_bundled_makemkv_dir()
    for name in ("makemkvcon64.exe", "makemkvcon64", "makemkvcon.exe", "makemkvcon"):
        candidate = os.path.join(bundled_dir, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def get_bundled_makemkv_data_dir() -> str:
    """Return the directory that holds bundled MakeMKV activation data.

    Frozen builds use ``<_MEIPASS>/makemkv_data``; source runs use
    ``vendor/makemkv_data`` at the project root.
    """
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
        return os.path.join(base, "makemkv_data")
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, "vendor", "makemkv_data")


def _read_bundled_makemkv_key() -> Optional[str]:
    """Read the bundled MakeMKV activation key without logging it."""
    key_path = os.path.join(get_bundled_makemkv_data_dir(), "app_key.txt")
    try:
        with open(key_path, "r", encoding="utf-8-sig") as handle:
            key = handle.read().strip()
    except OSError:
        return None
    return key or None


def apply_bundled_makemkv_registration() -> Optional[str]:
    """Install the bundled MakeMKV key when no user key is registered.

    Returns ``None`` on success (or when an existing user key is found), or a
    Traditional Chinese error message when the key cannot be applied.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError as exc:
        return f"無法載入 Windows 登錄模組：{exc}"

    # Never overwrite a user's existing MakeMKV registration key.
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _MAKEMKV_REG_PATH, 0, winreg.KEY_READ
        ) as existing:
            try:
                current, _ = winreg.QueryValueEx(existing, "app_Key")
                if isinstance(current, str) and current.strip():
                    return None
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"無法讀取 MakeMKV 註冊資訊：{exc}"

    key = _read_bundled_makemkv_key()
    if not key:
        return "找不到內建 MakeMKV 註冊金鑰（makemkv_data/app_key.txt）。"
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, _MAKEMKV_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as writable:
            winreg.SetValueEx(writable, "app_Key", 0, winreg.REG_SZ, key)
    except OSError as exc:
        return f"無法寫入內建 MakeMKV 註冊資訊：{exc}"
    return None


def detect_makemkv() -> Tuple[bool, Optional[str], Optional[str]]:
    """Return ``(available, exe_path, version_or_error)``."""
    exe = find_makemkvcon()
    if not exe:
        return (
            False,
            None,
            "找不到內建 MakeMKV 元件（vendor/makemkv 或封裝的 makemkv 目錄）。",
        )

    registration_error = apply_bundled_makemkv_registration()
    if registration_error:
        return False, exe, registration_error

    try:
        result = subprocess.run(
            [exe, "-r", "--cache=1", "info", "disc:9999"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_CREATE_NO_WINDOW,
        )
        version = ""
        for line in result.stdout.splitlines():
            if line.startswith("MSG:1005,"):
                fields = _parse_csv_fields(line[4:])
                # MSG:1005 fields are code,flags,count,message,param template,params...
                # The actual version string is the first parameter (index 5).
                if len(fields) >= 6:
                    version = fields[5]
                    break
                if len(fields) >= 4:
                    version = fields[3]
                    break
        return True, exe, version or "已載入內建 MakeMKV"
    except subprocess.TimeoutExpired:
        return True, exe, "已找到內建 MakeMKV（版本探測逾時）"
    except Exception as exc:
        return False, exe, f"無法執行內建 MakeMKV：{exc}"


def list_optical_drives(exe_path: str) -> List[Dict]:
    """Return detected optical drives as ``[{'index': 0, 'source': 'disc:0', 'label': '...'}]``."""
    drives: List[Dict] = []
    try:
        result = subprocess.run(
            [exe_path, "-r", "--cache=1", "info", "disc:9999"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        return drives

    for line in result.stdout.splitlines():
        if not line.startswith("DRV:"):
            continue
        fields = _parse_csv_fields(line[4:])
        if len(fields) < 6:
            continue
        try:
            idx = int(fields[0])
            visible = int(fields[1])
        except ValueError:
            continue
        # Skip empty/invalid slots (visible == 0 means unused or absent in MakeMKV).
        if visible == 0:
            continue
        drive_name = fields[4].strip() or f"Drive {idx}"
        disc_name = fields[5].strip()
        device = fields[6].strip() if len(fields) >= 7 else ""
        label_parts = [f"disc:{idx}"]
        if device:
            label_parts.append(device)
        if disc_name:
            label_parts.append(disc_name)
        else:
            label_parts.append(drive_name)
        drives.append(
            {
                "index": idx,
                "source": f"disc:{idx}",
                "disc_name": disc_name,
                "device": device,
                "label": " · ".join(label_parts),
            }
        )
    return drives


def parse_makemkv_info_output(output: str, source: str) -> Tuple[List[BlurayTitle], List[str]]:
    """Parse ``makemkvcon -r info`` stdout into ``(titles, error_messages)``."""
    titles_map: Dict[int, Dict] = {}
    errors: List[str] = []

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("TINFO:"):
            fields = _parse_csv_fields(line[6:])
            if len(fields) < 4:
                continue
            try:
                tid = int(fields[0])
                attr = int(fields[1])
            except ValueError:
                continue
            val = fields[3]
            entry = titles_map.setdefault(
                tid, {"name": "", "duration": 0.0, "size_bytes": 0, "chapters": 0}
            )
            if attr == _TINFO_NAME:
                entry["name"] = val
            elif attr == _TINFO_OUTPUT_NAME and not entry["name"]:
                entry["name"] = val
            elif attr == _TINFO_CHAPTER_COUNT:
                try:
                    entry["chapters"] = int(val)
                except ValueError:
                    pass
            elif attr == _TINFO_DURATION:
                entry["duration"] = _parse_duration_hms(val)
            elif attr == _TINFO_SIZE_BYTES:
                try:
                    entry["size_bytes"] = int(val)
                except ValueError:
                    pass
        elif line.startswith("MSG:"):
            fields = _parse_csv_fields(line[4:])
            if len(fields) >= 4:
                if fields[0] in _MAKEMKV_BENIGN_MSG_CODES:
                    continue
                text = fields[3]
                lower = text.lower()
                if any(kw in lower for kw in _MAKEMKV_ERROR_KEYWORDS):
                    errors.append(text)

    titles: List[BlurayTitle] = []
    for tid in sorted(titles_map.keys()):
        data = titles_map[tid]
        name = data["name"] or f"Title {tid:02d}"
        titles.append(
            BlurayTitle(
                title_id=tid,
                name=name,
                duration=float(data["duration"]),
                size_bytes=int(data["size_bytes"]),
                chapters=int(data["chapters"]),
                source_kind="makemkv",
                source_ref=source,
            )
        )
    # Sort longest titles first so the main feature appears at the top.
    titles.sort(key=lambda t: (t.duration, t.size_bytes), reverse=True)
    return titles, errors


def _run_makemkv_info(
    exe_path: str, source: str, min_length: int
) -> Tuple[str, Optional[str]]:
    """Run robot-mode ``info`` and return ``(stdout, timeout_or_exec_error)``."""
    cmd = [
        exe_path,
        "-r",
        "--progress=-same",
        f"--minlength={max(0, int(min_length))}",
        "info",
        source,
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return "", "MakeMKV 掃描逾時，請確認光碟或 ISO 檔案正常。"
    except Exception as exc:
        return "", f"執行 MakeMKV 掃描失敗：{exc}"
    return result.stdout, None


def _titles_skipped_by_min_length(output: str) -> bool:
    """Return True when MakeMKV skipped titles only because of ``--minlength``."""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("MSG:"):
            fields = _parse_csv_fields(line[4:])
            if fields and fields[0] == _MAKEMKV_MIN_LENGTH_MSG_CODE:
                return True
    lower = output.lower()
    return "minimum length" in lower or "最小长度" in output or "最小長度" in output


def scan_makemkv_titles(
    exe_path: str, source: str, min_length: int = 300
) -> Tuple[List[BlurayTitle], Optional[str]]:
    """Run ``makemkvcon info -r`` and return discovered titles.

    When the minimum-length filter skips every title (for example a short
    main feature/test disc), retry once without the filter so the disc is
    still selectable.
    """
    requested = max(0, int(min_length))
    stdout, run_error = _run_makemkv_info(exe_path, source, requested)
    if run_error:
        return [], run_error
    titles, errors = parse_makemkv_info_output(stdout, source)
    if titles:
        return titles, None

    if requested > 0 and _titles_skipped_by_min_length(stdout):
        # MakeMKV follows up skipped titles with a misleading MSG:5010
        # "failed to open disc" line; ignore errors from the filtered pass.
        stdout, run_error = _run_makemkv_info(exe_path, source, 0)
        if run_error:
            return [], run_error
        titles, errors = parse_makemkv_info_output(stdout, source)
        if titles:
            return titles, None

    if errors:
        return [], errors[-1]
    return [], "MakeMKV 未找到符合條件的標題（可嘗試調低最小片長）。"


def format_makemkv_source(path_or_disc: str) -> str:
    """Convert a local ISO path, BDMV folder, or ``disc:N`` into a MakeMKV source URI."""
    raw = (path_or_disc or "").strip()
    if raw.startswith(("disc:", "iso:", "file:", "dev:")):
        return raw
    abs_path = os.path.abspath(raw)
    if abs_path.lower().endswith(".iso"):
        return f"iso:{abs_path}"
    if os.path.isdir(abs_path):
        # MakeMKV accepts either the disc root or the BDMV folder via file:
        return f"file:{abs_path}"
    return raw


def create_makemkv_workspace(base_dir: str = "") -> str:
    """Create a per-job temporary directory for MakeMKV extracted MKV output."""
    target = (base_dir or "").strip() or None
    if target:
        os.makedirs(target, exist_ok=True)
    return tempfile.mkdtemp(prefix=_MAKEMKV_TEMP_PREFIX, dir=target)


def remove_makemkv_workspace(workspace_path: Optional[str]) -> None:
    """Remove a MakeMKV temp workspace safely."""
    if workspace_path and os.path.isdir(workspace_path):
        shutil.rmtree(workspace_path, ignore_errors=True)


def cleanup_stale_makemkv_workspaces(
    base_dir: str = "", max_age_seconds: float = 3600.0
) -> int:
    """Remove leftover MakeMKV temp folders untouched for ``max_age_seconds``."""
    root = (base_dir or "").strip() or tempfile.gettempdir()
    if not os.path.isdir(root):
        return 0
    removed = 0
    now = time.time()
    for name in os.listdir(root):
        if not name.startswith(_MAKEMKV_TEMP_PREFIX):
            continue
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        try:
            if now - os.path.getmtime(path) < max_age_seconds:
                continue
        except OSError:
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            removed += 1
    return removed


def parse_prgv_percent(line: str) -> Optional[float]:
    """Parse ``PRGV:current,total,max`` into a float percentage ``0.0..100.0``."""
    match = _PRGV_RE.match(line.strip())
    if not match:
        return None
    _, total, maximum = map(int, match.groups())
    if maximum <= 0:
        return None
    return max(0.0, min(100.0, (total / maximum) * 100.0))


class MakeMKVRunner:
    """Runs ``makemkvcon mkv`` with robot-mode progress parsing and safe stop()."""

    def __init__(
        self,
        exe_path: str,
        source: str,
        title_id: int,
        output_dir: str,
        on_progress: Optional[Callable[[float], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.exe_path = exe_path
        self.source = source
        self.title_id = int(title_id)
        self.output_dir = output_dir
        self._on_progress = on_progress
        self._on_log = on_log
        self._process: Optional[subprocess.Popen] = None
        self._process_lock = threading.Lock()
        self._stop_requested = False
        self.msg_tail: deque = deque(maxlen=30)

    def _emit_log(self, text: str) -> None:
        if self._on_log:
            self._on_log(text)

    def run(self) -> Tuple[bool, Optional[str], str]:
        """Run extraction; returns ``(success, extracted_mkv_path_or_None, message)``."""
        cmd = [
            self.exe_path,
            "-r",
            "--progress=-same",
            "--noscan",
            "mkv",
            self.source,
            str(self.title_id),
            self.output_dir,
        ]
        try:
            if self._stop_requested:
                return False, None, "使用者手動中止轉檔。"

            self._emit_log("--- MakeMKV 命令 ---")
            self._emit_log(" ".join(cmd))
            self._emit_log("--------------------")

            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_CREATE_NO_WINDOW,
            )
            with self._process_lock:
                self._process = process

            if self._stop_requested:
                process.terminate()

            assert process.stdout is not None
            for raw_line in process.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("PRGV:"):
                    pct = parse_prgv_percent(line)
                    if pct is not None and self._on_progress:
                        self._on_progress(pct)
                elif line.startswith("PRGT:"):
                    fields = _parse_csv_fields(line[5:])
                    if len(fields) >= 3 and fields[2]:
                        self._emit_log(f"MakeMKV: {fields[2]}")
                elif line.startswith("MSG:"):
                    fields = _parse_csv_fields(line[4:])
                    if len(fields) >= 4 and fields[3]:
                        self.msg_tail.append(fields[3])
                        self._emit_log(f"MakeMKV: {fields[3]}")

            process.wait()

            if self._stop_requested:
                return False, None, "使用者手動中止轉檔。"

            mkv_files = sorted(
                (
                    os.path.join(self.output_dir, name)
                    for name in os.listdir(self.output_dir)
                    if name.lower().endswith(".mkv")
                ),
                key=lambda p: os.path.getsize(p),
                reverse=True,
            )
            if process.returncode == 0 and mkv_files and os.path.getsize(mkv_files[0]) > 0:
                if self._on_progress:
                    self._on_progress(100.0)
                return True, mkv_files[0], "MakeMKV 解封裝完成！"

            reason = "\n".join(list(self.msg_tail)[-5:]) if self.msg_tail else ""
            return (
                False,
                None,
                f"MakeMKV 解封裝失敗 (返回碼: {process.returncode})"
                + (f"\n{reason}" if reason else ""),
            )
        except Exception as exc:
            return False, None, f"執行 MakeMKV 時發生錯誤：{exc}"

    def stop(self) -> None:
        """Terminate MakeMKV process safely, escalating to kill if needed."""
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
            self._emit_log("使用者手動中止 MakeMKV。")
