"""Windows ISO auto-mount manager and unencrypted BDMV structure scanner."""

import os
import subprocess
import sys
import threading
from typing import List, Optional, Set, Tuple

from core.models import BlurayTitle
from utils.ffmpeg import get_video_info

_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def escape_ps_single_quoted(value: str) -> str:
    """Escape a string for safe inclusion inside PowerShell single quotes."""
    return value.replace("'", "''")


def _run_powershell(script: str, timeout: float = 30.0) -> str:
    if sys.platform != "win32":
        raise RuntimeError("自動掛載 ISO 僅支援 Windows 系統。")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )
    if result.returncode != 0:
        err = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(err or f"PowerShell 執行失敗 (exit {result.returncode})")
    return result.stdout.strip()


class IsoMountManager:
    """Thread-safe tracker that mounts ISO images and dismounts only owned ones."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owned_mounts: Set[str] = set()

    def _norm(self, iso_path: str) -> str:
        return os.path.normcase(os.path.abspath(iso_path))

    def get_mounted_drive(self, iso_path: str) -> Optional[str]:
        """Return drive root like ``E:\\`` if ``iso_path`` is already mounted."""
        abs_path = os.path.abspath(iso_path)
        escaped = escape_ps_single_quoted(abs_path)
        script = (
            f"$img = Get-DiskImage -ImagePath '{escaped}' -ErrorAction SilentlyContinue; "
            "if ($img -and $img.Attached) { "
            "  $vol = $img | Get-Volume -ErrorAction SilentlyContinue; "
            "  if ($vol -and $vol.DriveLetter) { Write-Output ($vol.DriveLetter + ':\\') } "
            "}"
        )
        try:
            out = _run_powershell(script, timeout=15.0)
        except Exception:
            return None
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return lines[-1] if lines else None

    def mount(self, iso_path: str) -> str:
        """Mount ``iso_path`` and return its drive root (e.g. ``E:\\``).

        If the ISO was already mounted before this call, it is reused without
        adding it to ``_owned_mounts`` so it will not be dismounted automatically.
        """
        abs_path = os.path.abspath(iso_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"找不到 ISO 檔案：{abs_path}")

        existing = self.get_mounted_drive(abs_path)
        if existing:
            return existing

        escaped = escape_ps_single_quoted(abs_path)
        script = (
            f"$img = Mount-DiskImage -ImagePath '{escaped}' -PassThru -ErrorAction Stop; "
            "$vol = $img | Get-Volume -ErrorAction Stop; "
            "if (-not $vol.DriveLetter) { "
            f"  Dismount-DiskImage -ImagePath '{escaped}' -ErrorAction SilentlyContinue | Out-Null; "
            "  throw '無法取得掛載後的磁碟機代號' "
            "}; "
            "Write-Output ($vol.DriveLetter + ':\\')"
        )
        out = _run_powershell(script, timeout=30.0)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if not lines:
            raise RuntimeError(f"掛載 ISO 後未取得磁碟代號：{abs_path}")
        drive_root = lines[-1]
        with self._lock:
            self._owned_mounts.add(abs_path)
        return drive_root

    def dismount(self, iso_path: str, force: bool = False) -> bool:
        """Dismount an ISO image if owned by this manager (or when ``force=True``)."""
        abs_path = os.path.abspath(iso_path)
        norm = self._norm(abs_path)
        with self._lock:
            matched = next((p for p in self._owned_mounts if self._norm(p) == norm), None)
            if not matched and not force:
                return False
            if matched:
                self._owned_mounts.discard(matched)

        escaped = escape_ps_single_quoted(abs_path)
        script = f"Dismount-DiskImage -ImagePath '{escaped}' -ErrorAction SilentlyContinue | Out-Null"
        try:
            _run_powershell(script, timeout=20.0)
            return True
        except Exception:
            return False

    def dismount_all(self) -> int:
        """Dismount all ISOs mounted by this manager; returns count succeeded."""
        with self._lock:
            targets = list(self._owned_mounts)
        count = 0
        failed: Set[str] = set()
        for path in targets:
            escaped = escape_ps_single_quoted(path)
            script = f"Dismount-DiskImage -ImagePath '{escaped}' -ErrorAction Stop | Out-Null"
            try:
                _run_powershell(script, timeout=20.0)
                count += 1
            except Exception:
                failed.add(path)
        with self._lock:
            for path in targets:
                if path not in failed:
                    self._owned_mounts.discard(path)
        return count


def inspect_bdmv_root(
    root_path: str,
    probe_streams: bool = False,
    min_length: int = 0,
    max_probe: int = 12,
) -> Tuple[List[BlurayTitle], bool]:
    """Scan a mounted ISO root or BDMV folder for `.m2ts` streams.

    Returns ``(titles, has_aacs_folder)``.
    """
    abs_root = os.path.abspath(root_path)
    # Accept either the disc root (containing BDMV/) or the BDMV folder itself.
    if os.path.basename(abs_root).upper() == "BDMV":
        disc_root = os.path.dirname(abs_root)
        bdmv_dir = abs_root
    else:
        disc_root = abs_root
        bdmv_dir = os.path.join(abs_root, "BDMV")

    has_aacs = os.path.isdir(os.path.join(disc_root, "AACS"))
    stream_dir = os.path.join(bdmv_dir, "STREAM")
    if not os.path.isdir(stream_dir):
        return [], has_aacs

    m2ts_entries = []
    try:
        names = os.listdir(stream_dir)
    except OSError:
        return [], has_aacs
    for name in names:
        if not name.lower().endswith(".m2ts"):
            continue
        full_path = os.path.join(stream_dir, name)
        try:
            if os.path.isfile(full_path):
                size = os.path.getsize(full_path)
                m2ts_entries.append((name, full_path, size))
        except OSError:
            continue

    # Show largest streams first (typically main movie / episodes).
    m2ts_entries.sort(key=lambda item: item[2], reverse=True)

    titles: List[BlurayTitle] = []
    for idx, (name, full_path, size) in enumerate(m2ts_entries[:max_probe]):
        duration = 0.0
        if probe_streams:
            info, err = get_video_info(full_path)
            if not err and info:
                duration = float(info.get("duration") or 0.0)
                if min_length > 0 and duration < min_length:
                    continue
        titles.append(
            BlurayTitle(
                title_id=idx,
                name=name,
                duration=duration,
                size_bytes=size,
                source_kind="m2ts",
                source_ref=full_path,
            )
        )
    return titles, has_aacs
