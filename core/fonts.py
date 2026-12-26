"""System font discovery (Windows registry with safe cross-platform fallback)."""

import re
import sys
from functools import lru_cache
from typing import List

PINNED_FONTS = [
    "Microsoft JhengHei",
    "Microsoft JhengHei UI",
    "Noto Sans TC",
    "Noto Serif TC",
    "PMingLiU",
    "MingLiU",
    "DFKai-SB",
    "SimHei",
    "Microsoft YaHei",
    "Arial",
    "Segoe UI",
    "Consolas",
]

_SUFFIX_RE = re.compile(r"\s*\((?:TrueType|OpenType|All res|\d+.*)\)\s*$", re.IGNORECASE)


def _clean_font_name(raw_name: str) -> List[str]:
    """Strip Windows registry font-type suffixes and split composite entries."""
    cleaned = _SUFFIX_RE.sub("", raw_name).strip()
    parts = [p.strip() for p in cleaned.split("&") if p.strip()]
    return parts


@lru_cache(maxsize=1)
def list_system_fonts() -> List[str]:
    """Return installed font family names with common CJK/Latin fonts pinned first."""
    found = set()
    if sys.platform == "win32":
        try:
            import winreg

            reg_locations = [
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
            ]
            for hive, subkey in reg_locations:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        idx = 0
                        while True:
                            try:
                                value_name, _, _ = winreg.EnumValue(key, idx)
                            except OSError:
                                break
                            idx += 1
                            for family in _clean_font_name(value_name):
                                if family and not family.startswith("@"):
                                    found.add(family)
                except OSError:
                    continue
        except ImportError:
            pass

    if not found:
        return list(PINNED_FONTS)

    lower_map = {name.lower(): name for name in found}
    ordered: List[str] = []
    seen_lower = set()

    for pinned in PINNED_FONTS:
        match = lower_map.get(pinned.lower())
        if match and match.lower() not in seen_lower:
            ordered.append(match)
            seen_lower.add(match.lower())

    remaining = sorted(
        (name for name in found if name.lower() not in seen_lower),
        key=lambda s: s.lower(),
    )
    ordered.extend(remaining)
    return ordered
