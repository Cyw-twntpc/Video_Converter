"""Dedicated per-file subtitle configuration dialog with live FFmpeg preview."""

import base64
import copy
import os
from typing import Callable, Dict, List, Optional

from nicegui import run, ui

from core.fonts import list_system_fonts
from core.models import TEXT_SUBTITLE_CODECS, FileOverride, SubtitleStyle
from core.preview import extract_subtitle_preview_jpeg, format_timecode
from core.subtitle_utils import SUBTITLE_ENCODINGS
from ui.native_dialogs import pick_subtitle_file

ENCODING_OPTIONS = {
    "": "自動偵測",
    "UTF-8": "UTF-8",
    "Big5": "Big5 (繁體中文)",
    "GBK": "GBK (簡體中文)",
    "Shift_JIS": "Shift_JIS (日文)",
}


def format_subtitle_stream_label(stream: Dict) -> str:
    """Format an embedded ffprobe subtitle stream dict into a readable label."""
    idx = stream.get("index", "?")
    codec = (stream.get("codec") or "未知").upper()
    lang = (stream.get("language") or "").strip()
    title = (stream.get("title") or "").strip()
    parts = [f"#{idx}"]
    if lang:
        parts.append(lang)
    if title:
        parts.append(title)
    parts.append(codec)
    if stream.get("default"):
        parts.append("[預設]")
    return " · ".join(parts)


def open_subtitle_dialog(
    video_path: str,
    duration: float,
    subtitle_streams: List[Dict],
    override: FileOverride,
    on_apply: Callable[[], None],
) -> None:
    """Open the standalone subtitle settings & live preview modal."""
    safe_duration = max(0.0, float(duration))
    is_file = os.path.isfile(video_path)
    draft: FileOverride = copy.deepcopy(override)

    # Pre-populate embedded selection with all embedded tracks when None.
    all_emb_indices = [int(s["index"]) for s in subtitle_streams if "index" in s]
    if draft.selected_embedded_indices is None:
        selected_emb = set(all_emb_indices)
    else:
        selected_emb = set(draft.selected_embedded_indices)

    init_time = min(max(0.0, draft.trim_start if draft.trim_enabled else 2.0), safe_duration)
    state = {
        "preview_time": init_time,
        "rendering": False,
        "render_seq": 0,
        "debounce_timer": None,
        "open": True,
    }

    system_fonts = list_system_fonts()
    font_options = list(system_fonts)
    if draft.subtitle_style.font_name and draft.subtitle_style.font_name not in font_options:
        font_options.insert(0, draft.subtitle_style.font_name)

    # Mount the dialog on the client layout so clearing the caller's list
    # container inside on_apply() never deletes the active dialog.
    host_container = ui.context.client.layout
    with host_container:
        dialog = ui.dialog()
    with dialog, ui.card().classes("w-full max-w-5xl p-5 gap-4"):
        # Header
        with ui.row().classes("w-full items-center justify-between gap-2"):
            with ui.column().classes("gap-0 min-w-0"):
                ui.label("字幕設定與即時預覽").classes(
                    "text-base font-semibold text-slate-900"
                )
                ui.label(os.path.basename(video_path)).classes(
                    "text-xs text-slate-500 truncate max-w-lg vc-mono"
                )
            ui.button(icon="close", on_click=dialog.close).props("flat round dense")

        # Main 2-column layout
        with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-12 gap-5 w-full"):
            # LEFT: Live FFmpeg preview + docked bottom scrubber
            with ui.column().classes("lg:col-span-6 gap-2.5"):
                with ui.element("div").classes(
                    "w-full rounded-xl overflow-hidden bg-slate-900 border border-slate-200"
                ):
                    preview_img = ui.html(
                        '<div class="w-full min-h-[260px] flex items-center justify-center '
                        'text-slate-400 text-xs">正在產生字幕預覽...</div>',
                        sanitize=False,
                    ).classes("w-full")

                    with ui.column().classes(
                        "w-full bg-slate-950/95 px-3 py-2 gap-1 border-t border-slate-800"
                    ):
                        scrub_slider = ui.slider(
                            min=0.0,
                            max=max(0.1, safe_duration),
                            value=init_time,
                            step=0.5,
                        ).props("dense dark color=blue-4").classes("w-full px-1")

                        with ui.row().classes("w-full items-center justify-between gap-1"):
                            with ui.row().classes("items-center gap-1"):
                                ui.button("-5s", on_click=lambda: _step_time(-5.0)).props(
                                    "flat dense no-caps color=grey-4 size=sm"
                                ).classes("text-xs vc-mono px-1.5")
                                ui.button("-1s", on_click=lambda: _step_time(-1.0)).props(
                                    "flat dense no-caps color=grey-4 size=sm"
                                ).classes("text-xs vc-mono px-1.5")
                                ui.button("+1s", on_click=lambda: _step_time(1.0)).props(
                                    "flat dense no-caps color=grey-4 size=sm"
                                ).classes("text-xs vc-mono px-1.5")
                                ui.button("+5s", on_click=lambda: _step_time(5.0)).props(
                                    "flat dense no-caps color=grey-4 size=sm"
                                ).classes("text-xs vc-mono px-1.5")
                            time_label = ui.label(
                                f"{format_timecode(init_time)} / {format_timecode(safe_duration)}"
                            ).classes("text-xs vc-mono text-slate-300")

                with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                    auto_refresh_cb = ui.checkbox(
                        "變更樣式時自動更新預覽", value=True
                    ).classes("text-xs text-slate-600")
                    ui.button(
                        "重新預覽", icon="refresh", on_click=lambda: _trigger_preview(immediate=True)
                    ).props("outline dense no-caps").classes("text-xs px-3 text-slate-700")

                preview_status = ui.label("").classes("text-xs text-slate-500")
                if not is_file:
                    preview_status.set_text("提醒：TS 資料夾暫不支援即時單幀預覽，設定仍可套用至轉檔。")

            # RIGHT: Subtitle configuration sections
            with ui.column().classes("lg:col-span-6 gap-3 max-h-[65vh] overflow-y-auto pr-1"):
                # 1. Source & Mode
                with ui.element("div").classes(
                    "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2.5"
                ):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label("字幕來源與模式").classes("text-xs font-semibold text-slate-900")
                        mode_toggle = ui.toggle(
                            {"soft": "軟字幕（封裝/保留）", "hard": "硬字幕（燒錄進畫面）"},
                            value=draft.subtitle_mode,
                            on_change=lambda: _on_ui_change(),
                        ).props("dense no-caps unelevated").classes("vc-segmented")

                    # External subtitle file row
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 bg-white border border-slate-200 rounded-lg px-2.5 py-2"
                    ):
                        ext_label = ui.label("").classes(
                            "text-xs vc-mono text-slate-700 truncate flex-1"
                        )
                        with ui.row().classes("items-center gap-1 shrink-0"):
                            ui.button(
                                "選擇外掛字幕...", on_click=lambda: _pick_ext_sub()
                            ).props("outline dense no-caps").classes("text-xs px-2.5 text-slate-700")
                            ext_clear_btn = ui.button(
                                icon="close", on_click=lambda: _clear_ext_sub()
                            ).props("flat round dense size=xs color=grey-6")

                    # Embedded subtitle tracks list
                    ui.label(
                        f"內建字幕軌（共 {len(subtitle_streams)} 軌）"
                    ).classes("text-xs font-medium text-slate-700 pt-1")
                    emb_container = ui.column().classes("w-full gap-1.5")

                # 2. Timing & Encoding
                with ui.element("div").classes(
                    "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-3.5"
                ):
                    ui.label("時間偏移與字元編碼").classes(
                        "text-xs font-semibold text-slate-900 mb-2"
                    )
                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3"):
                        offset_input = (
                            ui.number(
                                "時間偏移（秒，正數延後 / 負數提前）",
                                value=draft.subtitle_offset,
                                step=0.1,
                                format="%.2f",
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                        encoding_select = (
                            ui.select(
                                options=ENCODING_OPTIONS,
                                value=draft.subtitle_encoding
                                if draft.subtitle_encoding in SUBTITLE_ENCODINGS
                                else "",
                                label="字元編碼（外掛字幕）",
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs bg-white")
                        )

                # 3. Hard-sub Styling
                with ui.element("div").classes(
                    "w-full rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-3"
                ) as style_card:
                    ui.label("硬字幕樣式（僅燒錄模式生效）").classes(
                        "text-xs font-semibold text-slate-900"
                    )
                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3"):
                        font_select = (
                            ui.select(
                                options=font_options,
                                value=draft.subtitle_style.font_name or None,
                                label="字型（可搜尋或自行輸入）",
                                with_input=True,
                                new_value_mode="add-unique",
                                clearable=True,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs bg-white")
                        )
                        font_size_input = (
                            ui.number(
                                "字體大小",
                                value=draft.subtitle_style.font_size,
                                min=8,
                                max=96,
                                step=1,
                                precision=0,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )

                    with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-4 gap-2.5"):
                        primary_color_input = (
                            ui.color_input(
                                "文字顏色",
                                value=draft.subtitle_style.primary_color,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs bg-white")
                        )
                        outline_color_input = (
                            ui.color_input(
                                "描邊顏色",
                                value=draft.subtitle_style.outline_color,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs bg-white")
                        )
                        outline_width_input = (
                            ui.number(
                                "描邊粗細",
                                value=draft.subtitle_style.outline_width,
                                min=0,
                                max=10,
                                step=0.5,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )
                        shadow_depth_input = (
                            ui.number(
                                "陰影深度",
                                value=draft.subtitle_style.shadow_depth,
                                min=0,
                                max=10,
                                step=0.5,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs vc-mono bg-white")
                        )

                    with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-3 gap-3 items-center"):
                        box_enabled_cb = ui.checkbox(
                            "背景底色框",
                            value=draft.subtitle_style.box_enabled,
                            on_change=lambda: _on_ui_change(),
                        ).classes("text-xs text-slate-700")
                        box_color_input = (
                            ui.color_input(
                                "底色",
                                value=draft.subtitle_style.box_color,
                                on_change=lambda: _on_ui_change(),
                            )
                            .props("outlined dense")
                            .classes("w-full text-xs bg-white")
                        )
                        with ui.column().classes("gap-0"):
                            ui.label("底色不透明度").classes("text-xs text-slate-600")
                            box_opacity_slider = ui.slider(
                                min=0.1,
                                max=1.0,
                                value=draft.subtitle_style.box_opacity,
                                step=0.05,
                                on_change=lambda: _on_ui_change(),
                            ).props("dense")

                    margin_v_input = (
                        ui.number(
                            "底部邊距 (MarginV)",
                            value=draft.subtitle_style.margin_v,
                            min=0,
                            max=200,
                            step=2,
                            precision=0,
                            on_change=lambda: _on_ui_change(),
                        )
                        .props("outlined dense")
                        .classes("max-w-[200px] text-xs vc-mono bg-white")
                    )

        # Helpers
        def _sync_draft_from_ui() -> None:
            draft.subtitle_mode = str(mode_toggle.value or "soft")
            draft.subtitle_offset = float(offset_input.value or 0.0)
            draft.subtitle_encoding = str(encoding_select.value or "")
            draft.subtitle_style = SubtitleStyle(
                font_name=str(font_select.value or ""),
                font_size=int(font_size_input.value or 20),
                primary_color=str(primary_color_input.value or "#FFFFFF"),
                outline_color=str(outline_color_input.value or "#000000"),
                outline_width=float(outline_width_input.value or 0.0),
                shadow_depth=float(shadow_depth_input.value or 0.0),
                box_enabled=bool(box_enabled_cb.value),
                box_color=str(box_color_input.value or "#000000"),
                box_opacity=float(box_opacity_slider.value or 0.6),
                margin_v=int(margin_v_input.value or 24),
            )

        def _render_ext_row() -> None:
            if draft.subtitle_path:
                ext_label.set_text(os.path.basename(draft.subtitle_path))
                ext_clear_btn.set_visibility(True)
            else:
                ext_label.set_text("尚未選擇外掛字幕檔（.srt / .ass / .ssa / .vtt）")
                ext_clear_btn.set_visibility(False)

        def _render_embedded_tracks() -> None:
            emb_container.clear()
            with emb_container:
                if not subtitle_streams:
                    ui.label("此影片無內建字幕軌。").classes("text-xs text-slate-400")
                    return
                is_hard = (mode_toggle.value or "soft") == "hard"
                for stream in subtitle_streams:
                    s_idx = int(stream["index"])
                    codec = (stream.get("codec") or "").lower()
                    is_text = codec in TEXT_SUBTITLE_CODECS
                    label = format_subtitle_stream_label(stream)
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 bg-white border border-slate-200 rounded-lg px-2.5 py-1.5"
                    ):
                        if is_hard:
                            selected_burn = (
                                not draft.subtitle_path
                                and draft.burn_embedded_index == s_idx
                            )
                            btn = ui.button(
                                "已選為燒錄來源" if selected_burn else "燒錄此軌",
                                on_click=lambda idx=s_idx: _select_burn_embedded(idx),
                            ).props(
                                f"{'unelevated color=primary' if selected_burn else 'outline'} dense no-caps"
                            ).classes("text-xs px-2")
                            if not is_text:
                                btn.disable()
                                ui.label(f"{label}（影像字幕，無法硬燒）").classes(
                                    "text-xs text-slate-400 flex-1 truncate"
                                )
                            else:
                                ui.label(label).classes(
                                    "text-xs vc-mono text-slate-700 flex-1 truncate"
                                )
                        else:
                            def _toggle_emb(ev, idx=s_idx):
                                if ev.value:
                                    selected_emb.add(idx)
                                else:
                                    selected_emb.discard(idx)

                            ui.checkbox(
                                label,
                                value=(s_idx in selected_emb),
                                on_change=_toggle_emb,
                            ).classes("text-xs vc-mono text-slate-700 flex-1")

        def _select_burn_embedded(s_idx: int) -> None:
            draft.subtitle_path = ""
            draft.burn_embedded_index = s_idx
            _render_ext_row()
            _render_embedded_tracks()
            _trigger_preview(immediate=False)

        async def _pick_ext_sub() -> None:
            path = await run.io_bound(pick_subtitle_file, os.path.dirname(video_path))
            if path:
                draft.subtitle_path = path
                draft.burn_embedded_index = None
                _render_ext_row()
                _render_embedded_tracks()
                _trigger_preview(immediate=True)

        def _clear_ext_sub() -> None:
            draft.subtitle_path = ""
            _render_ext_row()
            _render_embedded_tracks()
            _trigger_preview(immediate=False)

        def _sync_style_card_state() -> None:
            is_hard = (mode_toggle.value or "soft") == "hard"
            if is_hard:
                style_card.classes(remove="vc-muted-section")
            else:
                style_card.classes(add="vc-muted-section")
            # Embedded hard-burn uses libass directly on the container stream,
            # where timestamp shifting is not applied.
            offset_unsupported = is_hard and not draft.subtitle_path
            if offset_unsupported:
                offset_input.disable()
            else:
                offset_input.enable()
            if box_enabled_cb.value:
                box_color_input.enable()
                box_opacity_slider.enable()
            else:
                box_color_input.disable()
                box_opacity_slider.disable()

        async def _do_render_preview(seq: int) -> None:
            if not is_file or not state["open"]:
                return
            _sync_draft_from_ui()
            state["rendering"] = True
            preview_status.set_text("正在透過 ffmpeg 渲染預覽畫面...")
            try:
                jpeg_bytes = await run.io_bound(
                    extract_subtitle_preview_jpeg,
                    video_path,
                    state["preview_time"],
                    copy.deepcopy(draft),
                    subtitle_streams,
                    640,
                )
                if seq != state["render_seq"] or not state["open"]:
                    return
                b64 = base64.b64encode(jpeg_bytes).decode("ascii")
                preview_img.set_content(
                    f'<img src="data:image/jpeg;base64,{b64}" '
                    f'style="width:100%;max-height:360px;object-fit:contain;display:block;background:#0f172a;" />'
                )
                preview_status.set_text(
                    f"已更新預覽（{format_timecode(state['preview_time'])}）"
                )
            except Exception as exc:
                if seq == state["render_seq"] and state["open"]:
                    preview_status.set_text(f"預覽失敗：{exc}")
            finally:
                state["rendering"] = False

        def _trigger_preview(immediate: bool = False) -> None:
            if not is_file:
                return
            if state["debounce_timer"] is not None:
                state["debounce_timer"].cancel()
                state["debounce_timer"] = None
            state["render_seq"] += 1
            seq = state["render_seq"]
            delay = 0.01 if immediate else 0.35
            state["debounce_timer"] = ui.timer(
                delay, lambda: _do_render_preview(seq), once=True
            )

        def _on_ui_change() -> None:
            _sync_draft_from_ui()
            _sync_style_card_state()
            _render_embedded_tracks()
            if auto_refresh_cb.value:
                _trigger_preview(immediate=False)

        def _step_time(delta: float) -> None:
            new_t = max(0.0, min(state["preview_time"] + delta, safe_duration))
            state["preview_time"] = new_t
            scrub_slider.set_value(new_t)
            time_label.set_text(
                f"{format_timecode(new_t)} / {format_timecode(safe_duration)}"
            )
            _trigger_preview(immediate=True)

        def _on_scrub_change(e) -> None:
            val = float(e.value)
            state["preview_time"] = val
            time_label.set_text(
                f"{format_timecode(val)} / {format_timecode(safe_duration)}"
            )
            _trigger_preview(immediate=False)

        scrub_slider.on_value_change(_on_scrub_change)

        def _cleanup_on_close() -> None:
            state["open"] = False
            if state["debounce_timer"] is not None:
                state["debounce_timer"].cancel()

        dialog.on("hide", _cleanup_on_close)

        # Footer buttons
        def _reset_defaults() -> None:
            draft.subtitle_path = ""
            draft.subtitle_mode = "soft"
            draft.burn_embedded_index = None
            draft.subtitle_offset = 0.0
            draft.subtitle_encoding = ""
            draft.subtitle_style = SubtitleStyle()
            override.subtitle_path = ""
            override.subtitle_mode = "soft"
            override.selected_embedded_indices = None
            override.burn_embedded_index = None
            override.subtitle_offset = 0.0
            override.subtitle_encoding = ""
            override.subtitle_style = SubtitleStyle()
            dialog.close()
            on_apply()

        def _apply() -> None:
            _sync_draft_from_ui()
            override.subtitle_path = draft.subtitle_path
            override.subtitle_mode = draft.subtitle_mode
            if set(selected_emb) == set(all_emb_indices):
                override.selected_embedded_indices = None
            else:
                override.selected_embedded_indices = sorted(selected_emb)
            override.burn_embedded_index = draft.burn_embedded_index
            override.subtitle_offset = draft.subtitle_offset
            override.subtitle_encoding = draft.subtitle_encoding
            override.subtitle_style = copy.deepcopy(draft.subtitle_style)
            dialog.close()
            on_apply()

        with ui.row().classes(
            "w-full items-center justify-between pt-2 border-t border-slate-100"
        ):
            ui.button("重設為預設", on_click=_reset_defaults).props(
                "flat no-caps color=negative"
            ).classes("text-xs")
            with ui.row().classes("items-center gap-2"):
                ui.button("取消", on_click=dialog.close).props("outline no-caps").classes(
                    "text-xs"
                )
                ui.button("套用字幕設定", on_click=_apply).props(
                    "unelevated no-caps color=primary"
                ).classes("text-xs px-4")

        # Initial render
        _render_ext_row()
        _render_embedded_tracks()
        _sync_style_card_state()
        if is_file:
            _trigger_preview(immediate=True)

    dialog.open()
