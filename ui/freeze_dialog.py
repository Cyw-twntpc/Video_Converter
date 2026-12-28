"""Interactive per-file frozen-frame detection and review dialog."""

import copy
import os
import threading
from typing import Callable, List, Optional

from nicegui import ui

from core.freeze import detect_frozen_segments
from core.models import FileOverride, FreezeSegment
from core.preview import PreviewRegistry, format_timecode


def open_freeze_dialog(
    video_path: str,
    duration: float,
    override: FileOverride,
    preview_registry: PreviewRegistry,
    default_noise: float,
    default_min_duration: float,
    default_keep_margin: float,
    on_apply: Callable[[], None],
) -> None:
    """Open a modal dialog to scan, preview, and select frozen segments to remove."""
    safe_duration = max(0.0, float(duration))
    token = preview_registry.register(video_path)

    existing_segments: Optional[List[FreezeSegment]] = (
        copy.deepcopy(override.freeze_segments)
        if override.freeze_segments is not None
        else None
    )
    state = {
        "segments": existing_segments,  # None = follow global setting
        "scanning": False,
        "scan_progress": 0.0,
        "scan_error": "",
        "cancel_event": threading.Event(),
        "preview_t": 0.0,
        "scan_done": False,
        "scan_result": None,
        "open": True,
    }

    host_container = ui.context.client.layout
    with host_container:
        dialog = ui.dialog()

    with dialog, ui.card().classes("vc-wide-dialog p-5 gap-3"):
        # Header
        with ui.row().classes("w-full items-center justify-between gap-2 shrink-0"):
            with ui.column().classes("gap-0 min-w-0 flex-1"):
                ui.label("凍結畫面偵測與清理").classes("text-base font-semibold text-slate-900")
                ui.label(os.path.basename(video_path)).classes(
                    "text-xs text-slate-500 truncate vc-mono"
                )
            ui.button(icon="close", on_click=dialog.close).props("flat round dense")

        # Parameters bar
        with ui.element("div").classes(
            "w-full rounded-xl bg-slate-50 border border-slate-200 p-3 grid grid-cols-1 sm:grid-cols-12 gap-3 items-end shrink-0"
        ):
            with ui.column().classes("sm:col-span-3 gap-1"):
                ui.label("容許噪點 (noise)").classes("text-xs font-medium text-slate-700")
                noise_input = (
                    ui.number(
                        value=default_noise,
                        min=0.0001,
                        max=0.5,
                        step=0.001,
                        format="%.4f",
                    )
                    .props("outlined dense")
                    .classes("w-full text-xs vc-mono bg-white")
                )
            with ui.column().classes("sm:col-span-3 gap-1"):
                ui.label("最短凍結秒數").classes("text-xs font-medium text-slate-700")
                min_dur_input = (
                    ui.number(
                        value=default_min_duration,
                        min=0.2,
                        max=120.0,
                        step=0.5,
                        format="%.1f",
                    )
                    .props("outlined dense")
                    .classes("w-full text-xs vc-mono bg-white")
                )
            with ui.column().classes("sm:col-span-3 gap-1"):
                ui.label("每段保留緩衝 (秒)").classes("text-xs font-medium text-slate-700")
                ui.label(f"依全域設定：{default_keep_margin:g}s").classes(
                    "text-xs text-slate-500 vc-mono py-2"
                )
            with ui.row().classes("sm:col-span-3 justify-end gap-2"):
                scan_btn = ui.button(
                    "開始掃描", icon="search", on_click=lambda: _start_scan()
                ).props("unelevated dense no-caps color=primary").classes("text-xs px-3.5")
                stop_scan_btn = ui.button(
                    "停止", icon="stop", on_click=lambda: _stop_scan()
                ).props("outline dense no-caps color=negative").classes("text-xs px-3")
                stop_scan_btn.set_visibility(False)

        # Progress bar while scanning
        progress_wrap = ui.column().classes("w-full gap-1 shrink-0")
        with progress_wrap:
            progress_label = ui.label("準備掃描...").classes("text-xs text-slate-500")
            progress_bar = ui.linear_progress(value=0.0, show_value=False).props(
                "rounded size=6px color=primary"
            )
        progress_wrap.set_visibility(False)

        # Main 2-column body: segment list + frame preview (scrolls vertically inside dialog)
        with ui.element("div").classes("vc-dialog-scroll pr-1"):
            with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-12 gap-4 w-full items-start"):
                with ui.column().classes("lg:col-span-7 gap-2 min-w-0 w-full"):
                    with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap shrink-0"):
                        summary_lbl = ui.label("").classes("text-xs font-medium text-slate-700 vc-mono")
                        with ui.row().classes("items-center gap-1.5"):
                            ui.button("全選", on_click=lambda: _set_all_remove(True)).props(
                                "flat dense no-caps size=xs"
                            ).classes("text-xs text-blue-700")
                            ui.button("全不選", on_click=lambda: _set_all_remove(False)).props(
                                "flat dense no-caps size=xs"
                            ).classes("text-xs text-slate-600")
                            ui.button("清除掃描結果", on_click=lambda: _reset_to_global()).props(
                                "flat dense no-caps size=xs"
                            ).classes("text-xs text-slate-500")

                    seg_container = ui.element("div").classes(
                        "vc-dialog-scroll gap-1.5 max-h-[380px] rounded-xl border border-slate-200 bg-slate-50/50 p-2.5"
                    )

                with ui.column().classes("lg:col-span-5 gap-2 min-w-0 w-full"):
                    ui.label("區段畫面預覽").classes("text-xs font-medium text-slate-700")
                    with ui.element("div").classes(
                        "w-full rounded-xl overflow-hidden bg-slate-900 border border-slate-200 min-h-[200px] flex items-center justify-center"
                    ):
                        preview_img = ui.image("").classes("w-full max-h-[260px] object-contain")
                        preview_img.set_visibility(False)
                        preview_placeholder = ui.label("點擊左側「預覽」檢視該區段畫面").classes(
                            "text-xs text-slate-400 p-6 text-center"
                        )
                    preview_caption = ui.label("").classes("text-xs text-slate-500 vc-mono")

        ui.label(
            "提醒：清理凍結畫面會連同音訊同步剪除並強制重新編碼；若保留軟字幕，時間軸可能會有偏移。"
        ).classes("text-[11px] text-amber-700 shrink-0")

        # Footer
        with ui.row().classes("w-full items-center justify-end gap-2 pt-2 border-t border-slate-100 shrink-0"):
            ui.button("取消", on_click=dialog.close).props("outline dense no-caps").classes(
                "text-xs px-4 text-slate-700"
            )
            ui.button("套用設定", on_click=lambda: _apply()).props(
                "unelevated dense no-caps color=primary"
            ).classes("text-xs px-4")

    def _update_summary() -> None:
        segs = state["segments"]
        if segs is None:
            summary_lbl.set_text("尚未執行凍結掃描，請點擊上方「開始掃描」")
            return
        total = len(segs)
        if total == 0:
            summary_lbl.set_text("已完成掃描 · 未偵測到凍結區段")
            return
        removed = [s for s in segs if s.remove]
        saved = sum(max(0.0, s.duration - default_keep_margin) for s in removed)
        summary_lbl.set_text(
            f"共偵測 {total} 段 · 將剪除 {len(removed)} 段（約省 {format_timecode(saved)}）"
        )

    def _preview_segment(seg: FreezeSegment) -> None:
        mid = (seg.start + seg.end) / 2.0
        preview_placeholder.set_visibility(False)
        preview_img.set_visibility(True)
        preview_img.set_source(f"/api/preview/frame/{token}?t={mid:.2f}")
        preview_caption.set_text(
            f"預覽中點：{format_timecode(mid)}（區段 {format_timecode(seg.start)} → {format_timecode(seg.end)}）"
        )

    def _render_segments() -> None:
        _update_summary()
        seg_container.clear()
        segs = state["segments"]
        with seg_container:
            if state["scan_error"]:
                ui.label(f"⚠ {state['scan_error']}").classes("text-xs text-rose-600 p-3")
                return
            if segs is None:
                ui.label("請點擊上方「開始掃描」以分析此影片的凍結畫面。").classes(
                    "text-xs text-slate-400 p-6 text-center w-full"
                )
                return
            if not segs:
                ui.label("未偵測到符合條件的凍結畫面區段。").classes(
                    "text-xs text-emerald-700 p-6 text-center w-full"
                )
                return
            for i, seg in enumerate(segs, start=1):
                with ui.row().classes(
                    "w-full items-center justify-between gap-2 rounded-lg bg-white border border-slate-200 px-2.5 py-1.5"
                ):
                    with ui.row().classes("items-center gap-2 min-w-0 flex-1"):
                        ui.checkbox(
                            value=seg.remove,
                            on_change=lambda ev, s=seg: _toggle_seg(s, bool(ev.value)),
                        ).props("dense")
                        with ui.column().classes("gap-0 min-w-0"):
                            ui.label(
                                f"#{i}  {format_timecode(seg.start)} → {format_timecode(seg.end)}"
                            ).classes("text-xs vc-mono font-medium text-slate-800")
                            ui.label(f"凍結 {seg.duration:.2f} 秒").classes(
                                "text-[11px] text-slate-500 vc-mono"
                            )
                    ui.button(
                        "預覽",
                        icon="image",
                        on_click=lambda s=seg: _preview_segment(s),
                    ).props("outline dense no-caps size=sm").classes(
                        "text-xs px-2.5 text-blue-700 border-slate-300 shrink-0"
                    )

    def _toggle_seg(seg: FreezeSegment, val: bool) -> None:
        seg.remove = val
        _update_summary()

    def _set_all_remove(val: bool) -> None:
        if not state["segments"]:
            return
        for seg in state["segments"]:
            seg.remove = val
        _render_segments()

    def _reset_to_global() -> None:
        state["segments"] = None
        state["scan_error"] = ""
        _render_segments()

    def _poll_scan() -> None:
        if not state["open"]:
            return
        if state["scanning"]:
            pct = float(state["scan_progress"] or 0.0)
            progress_bar.set_value(pct / 100.0)
            progress_label.set_text(f"正在掃描凍結畫面... {pct:.1f}%")
            return

        if state["scan_done"]:
            state["scan_done"] = False
            progress_wrap.set_visibility(False)
            scan_btn.enable()
            stop_scan_btn.set_visibility(False)
            result_segs, err = state["scan_result"] or ([], "掃描未完成")
            if err:
                state["scan_error"] = err
            else:
                state["scan_error"] = ""
                state["segments"] = result_segs
            _render_segments()

    poll_timer = ui.timer(0.15, _poll_scan)

    def _start_scan() -> None:
        if state["scanning"]:
            return
        noise_val = max(0.0001, min(0.5, float(noise_input.value or default_noise)))
        min_dur_val = max(0.2, min(120.0, float(min_dur_input.value or default_min_duration)))
        cancel_ev = threading.Event()
        state["cancel_event"] = cancel_ev
        state["scanning"] = True
        state["scan_done"] = False
        state["scan_progress"] = 0.0
        state["scan_error"] = ""
        scan_btn.disable()
        stop_scan_btn.set_visibility(True)
        progress_wrap.set_visibility(True)
        progress_bar.set_value(0.0)
        progress_label.set_text("正在啟動 FFmpeg freezedetect 掃描...")

        def _worker() -> None:
            def _on_prog(pct: float) -> None:
                state["scan_progress"] = pct

            segs, err = detect_frozen_segments(
                video_path=video_path,
                noise=noise_val,
                min_duration=min_dur_val,
                total_duration=safe_duration,
                on_progress=_on_prog,
                cancel_event=cancel_ev,
            )
            state["scan_result"] = (segs, err)
            state["scanning"] = False
            state["scan_done"] = True

        threading.Thread(target=_worker, daemon=True).start()

    def _stop_scan() -> None:
        state["cancel_event"].set()
        progress_label.set_text("正在停止掃描...")

    def _apply() -> None:
        state["cancel_event"].set()
        override.freeze_segments = (
            copy.deepcopy(state["segments"])
            if state["segments"] is not None
            else None
        )
        dialog.close()
        on_apply()

    def _on_dialog_hide() -> None:
        state["open"] = False
        state["cancel_event"].set()
        poll_timer.cancel()

    dialog.on("hide", _on_dialog_hide)
    _render_segments()
    dialog.open()
