"""Modal dialog for inspecting detailed FFprobe metadata of a video file."""

import json
import os
from typing import Dict, List

from nicegui import run, ui

from core.preview import format_timecode
from utils.ffmpeg import get_detailed_video_info


def _format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.2f} TB"


def _format_bitrate(bps: int) -> str:
    if bps <= 0:
        return "—"
    if bps >= 1_000_000:
        return f"{bps / 1_000_000:.2f} Mbps"
    if bps >= 1_000:
        return f"{bps / 1_000:.0f} kbps"
    return f"{bps} bps"


def _kv_grid_item(label: str, value: str) -> None:
    with ui.column().classes("gap-0.5 rounded-lg bg-slate-50 border border-slate-100 px-3 py-2"):
        ui.label(label).classes("text-[11px] text-slate-500")
        ui.label(value or "—").classes("text-xs font-medium text-slate-900 vc-mono vc-selectable break-all")


def open_info_dialog(
    video_path: str,
    display_name: str = "",
    output_path: str = "",
) -> None:
    """Open a modal dialog displaying full FFprobe info for source and optional output."""
    has_source = bool(video_path and os.path.exists(video_path))
    has_output = bool(output_path and os.path.exists(output_path))
    if not has_source and not has_output:
        ui.notify("找不到可檢視的影片檔案。", type="warning")
        return

    initial_target = "source" if has_source else "output"
    state: Dict = {"target": initial_target, "raw_json": "", "cache": {}}

    host_container = ui.context.client.layout
    with host_container:
        dialog = ui.dialog()

    with dialog, ui.card().classes("vc-wide-dialog p-5 gap-3"):
        # Header
        with ui.row().classes("w-full items-center justify-between gap-2 shrink-0"):
            with ui.column().classes("gap-0 min-w-0 flex-1"):
                ui.label("檢視影片資訊").classes("text-base font-semibold text-slate-900")
                path_label = ui.label(display_name or os.path.basename(video_path or output_path)).classes(
                    "text-xs text-slate-500 truncate vc-mono vc-selectable"
                )
            with ui.row().classes("items-center gap-2 shrink-0"):
                if has_source and has_output:
                    target_toggle = ui.toggle(
                        {"source": "來源檔案", "output": "輸出檔案"},
                        value=initial_target,
                        on_change=lambda ev: _switch_target(str(ev.value)),
                    ).props("no-caps dense unelevated").classes("vc-segmented")
                else:
                    target_toggle = None
                ui.button(icon="close", on_click=dialog.close).props("flat round dense")

        # Scrollable content (vertical scroll only; never wraps into side-by-side columns)
        body = ui.element("div").classes("vc-dialog-scroll gap-3 pr-1 min-h-[200px]")

        # Footer
        with ui.row().classes("w-full items-center justify-between pt-2 border-t border-slate-100 shrink-0"):
            copy_btn = ui.button(
                "複製原始 JSON",
                icon="content_copy",
                on_click=lambda: _copy_json(),
            ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700")
            copy_btn.disable()
            ui.button("關閉", on_click=dialog.close).props(
                "unelevated dense no-caps color=primary"
            ).classes("text-xs px-4")

    def _copy_json() -> None:
        raw = state.get("raw_json") or ""
        if not raw:
            return
        ui.run_javascript(
            f"navigator.clipboard.writeText({json.dumps(raw)}).catch(() => {{}});"
        )
        ui.notify("已複製 FFprobe JSON 到剪貼簿。", type="positive")

    def _render_detail(detail: Dict) -> None:
        body.clear()
        state["raw_json"] = detail.get("raw_json") or ""
        copy_btn.enable()

        with body:
            # Diagnostic warnings
            warnings: List[str] = detail.get("warnings") or []
            if warnings:
                with ui.column().classes(
                    "w-full rounded-lg bg-amber-50 border border-amber-200 px-3.5 py-2.5 gap-1"
                ):
                    ui.label("偵測提醒").classes("text-xs font-semibold text-amber-900")
                    for w in warnings:
                        ui.label(f"• {w}").classes("text-xs text-amber-800")

            # Container overview
            with ui.column().classes("w-full gap-1.5"):
                ui.label("容器與檔案總覽").classes("text-xs font-semibold text-slate-700")
                with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2 w-full"):
                    _kv_grid_item("格式", detail.get("format_name") or "—")
                    _kv_grid_item("檔案大小", _format_bytes(int(detail.get("file_size") or 0)))
                    _kv_grid_item(
                        "總時長",
                        format_timecode(float(detail.get("duration") or 0.0)),
                    )
                    _kv_grid_item("總位元率", _format_bitrate(int(detail.get("bit_rate") or 0)))
                    _kv_grid_item(
                        "起始時間",
                        f"{float(detail.get('start_time') or 0.0):.3f} s",
                    )

            # Video streams
            v_streams = detail.get("video_streams") or []
            with ui.column().classes("w-full gap-1.5"):
                ui.label(f"影像串流 ({len(v_streams)})").classes("text-xs font-semibold text-slate-700")
                if not v_streams:
                    ui.label("無影像串流").classes("text-xs text-slate-400")
                for vs in v_streams:
                    badge_parts = []
                    if vs.get("attached_pic"):
                        badge_parts.append("封面圖")
                    if vs.get("is_vfr"):
                        badge_parts.append("疑似 VFR")
                    with ui.column().classes(
                        "w-full rounded-xl border border-slate-200 bg-white p-3 gap-2"
                    ):
                        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                            ui.label(
                                f"#{vs['index']} · {(vs.get('codec') or 'unknown').upper()}"
                                + (f" ({vs['profile']})" if vs.get("profile") else "")
                            ).classes("text-xs font-semibold text-slate-900 vc-mono")
                            for b in badge_parts:
                                cls = (
                                    "bg-amber-50 text-amber-700 border border-amber-200"
                                    if "VFR" in b
                                    else "bg-slate-100 text-slate-600"
                                )
                                ui.label(b).classes(f"text-[11px] px-2 py-0.5 rounded-full {cls}")
                        fps_str = "—"
                        if vs.get("avg_fps"):
                            fps_str = f"{vs['avg_fps']:.3f} fps"
                            if vs.get("r_fps") and abs(vs["r_fps"] - vs["avg_fps"]) > 0.01:
                                fps_str += f" (r={vs['r_fps']:.3f})"
                        color_parts = [
                            p
                            for p in (
                                vs.get("color_space"),
                                vs.get("color_transfer"),
                                vs.get("color_primaries"),
                                vs.get("color_range"),
                            )
                            if p
                        ]
                        with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2 w-full"):
                            _kv_grid_item("解析度", f"{vs.get('width', 0)}×{vs.get('height', 0)}")
                            _kv_grid_item("比例 (DAR / SAR)", f"{vs.get('dar') or '—'} / {vs.get('sar') or '—'}")
                            _kv_grid_item("影格率", fps_str)
                            _kv_grid_item("像素格式", vs.get("pix_fmt") or "—")
                            _kv_grid_item("色彩資訊", " / ".join(color_parts) or "—")
                            _kv_grid_item("串流位元率", _format_bitrate(int(vs.get("bit_rate") or 0)))
                            _kv_grid_item(
                                "起始時間",
                                f"{float(vs.get('start_time') or 0.0):.3f} s",
                            )
                            _kv_grid_item(
                                "總影格數",
                                str(vs["nb_frames"]) if vs.get("nb_frames") else "—",
                            )

            # Audio streams
            a_streams = detail.get("audio_streams") or []
            with ui.column().classes("w-full gap-1.5"):
                ui.label(f"音訊串流 ({len(a_streams)})").classes("text-xs font-semibold text-slate-700")
                if not a_streams:
                    ui.label("無音訊串流").classes("text-xs text-slate-400")
                for aus in a_streams:
                    lang_title = " / ".join(
                        p for p in (aus.get("language"), aus.get("title")) if p
                    )
                    summary = " · ".join(
                        filter(
                            None,
                            [
                                f"#{aus['index']}",
                                (aus.get("codec") or "unknown").upper(),
                                f"{aus['channels']}ch" if aus.get("channels") else "",
                                aus.get("channel_layout") or "",
                                f"{aus['sample_rate']} Hz" if aus.get("sample_rate") else "",
                                _format_bitrate(int(aus.get("bit_rate") or 0)) if aus.get("bit_rate") else "",
                                lang_title,
                                "[預設]" if aus.get("default") else "",
                            ],
                        )
                    )
                    with ui.row().classes(
                        "w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs vc-mono text-slate-800 vc-selectable"
                    ):
                        ui.label(summary)

            # Subtitle streams
            s_streams = detail.get("subtitle_streams") or []
            with ui.column().classes("w-full gap-1.5"):
                ui.label(f"字幕串流 ({len(s_streams)})").classes("text-xs font-semibold text-slate-700")
                if not s_streams:
                    ui.label("無內建字幕串流").classes("text-xs text-slate-400")
                for ss in s_streams:
                    lang_title = " / ".join(
                        p for p in (ss.get("language"), ss.get("title")) if p
                    )
                    summary = " · ".join(
                        filter(
                            None,
                            [
                                f"#{ss['index']}",
                                (ss.get("codec") or "unknown").upper(),
                                lang_title,
                                "[預設]" if ss.get("default") else "",
                                "[強制]" if ss.get("forced") else "",
                            ],
                        )
                    )
                    with ui.row().classes(
                        "w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs vc-mono text-slate-800 vc-selectable"
                    ):
                        ui.label(summary)

            # Chapters
            chapters = detail.get("chapters") or []
            if chapters:
                with ui.column().classes("w-full gap-1.5"):
                    ui.label(f"章節 ({len(chapters)})").classes("text-xs font-semibold text-slate-700")
                    for idx, ch in enumerate(chapters, start=1):
                        title = ch.get("title") or f"章節 {idx}"
                        ui.label(
                            f"{idx}. {format_timecode(ch['start'])} → {format_timecode(ch['end'])} · {title}"
                        ).classes("text-xs vc-mono text-slate-700 px-2")

            # Tags
            tags = detail.get("tags") or {}
            if tags:
                with ui.expansion("容器標籤 (Metadata)", icon="label").classes(
                    "w-full shrink-0 rounded-xl border border-slate-200 bg-white text-xs"
                ):
                    with ui.element("div").classes("w-full space-y-1 p-2"):
                        for k, v in tags.items():
                            ui.label(f"{k}: {v}").classes(
                                "text-xs vc-mono text-slate-700 vc-selectable break-all"
                            )

            # Raw JSON
            with ui.expansion("原始 FFprobe JSON", icon="data_object").classes(
                "w-full shrink-0 rounded-xl border border-slate-200 bg-white text-xs"
            ):
                ui.code(state["raw_json"], language="json").classes(
                    "w-full max-h-[320px] overflow-auto text-[11px]"
                )

    async def _load_target(target_key: str) -> None:
        target_path = video_path if target_key == "source" else output_path
        path_label.set_text(target_path)
        copy_btn.disable()
        state["raw_json"] = ""

        if target_key in state["cache"]:
            _render_detail(state["cache"][target_key])
            return

        body.clear()
        with body:
            with ui.row().classes("w-full items-center justify-center gap-2 py-12 text-slate-500"):
                ui.spinner(size="sm")
                ui.label("正在透過 ffprobe 讀取詳細資訊...").classes("text-xs")

        detail, err = await run.io_bound(get_detailed_video_info, target_path)
        if not dialog.value:
            return
        if err or not detail:
            body.clear()
            with body:
                ui.label(f"⚠ {err or '無法讀取影片詳細資訊。'}").classes(
                    "text-xs text-rose-600 py-8 text-center w-full"
                )
            return
        state["cache"][target_key] = detail
        _render_detail(detail)

    def _switch_target(target_key: str) -> None:
        state["target"] = target_key
        if target_toggle is not None and target_toggle.value != target_key:
            target_toggle.set_value(target_key)
        ui.timer(0.01, lambda: _load_target(target_key), once=True)

    dialog.open()
    ui.timer(0.05, lambda: _load_target(initial_target), once=True)
