"""Interactive single-segment timeline trim dialog with docked playback bar."""

import os
from typing import Callable, Optional

from nicegui import ui

from core.models import BROWSER_VIDEO_EXTENSIONS, FileOverride
from core.preview import PreviewRegistry, format_timecode, parse_timecode


def open_trim_dialog(
    video_path: str,
    duration: float,
    override: FileOverride,
    preview_registry: PreviewRegistry,
    on_apply: Callable[[], None],
) -> None:
    """Open a modal dialog to configure start/end trim for a single video."""
    safe_duration = max(0.0, float(duration))
    ext = os.path.splitext(video_path)[1].lower()
    use_video_player = ext in BROWSER_VIDEO_EXTENSIONS
    token = preview_registry.register(video_path)

    init_start = max(0.0, min(float(override.trim_start or 0.0), safe_duration))
    init_end = (
        safe_duration
        if override.trim_end is None
        else max(init_start, min(float(override.trim_end), safe_duration))
    )
    if init_end <= init_start and safe_duration > 0:
        init_end = safe_duration

    state = {
        "preview_time": init_start,
        "using_video": use_video_player,
        "playing": False,
        "prev_min": init_start,
        "prev_max": init_end,
        "syncing_slider": False,
        "open": True,
    }

    # Mount the dialog on the client layout so clearing the caller's list
    # container inside on_apply() never deletes the active dialog.
    host_container = ui.context.client.layout
    with host_container:
        dialog = ui.dialog()
    with dialog, ui.card().classes("w-full max-w-3xl p-5 gap-3"):
        # Header
        with ui.row().classes("w-full items-center justify-between gap-2"):
            with ui.column().classes("gap-0 min-w-0"):
                ui.label("時間軸裁剪設定").classes("text-base font-semibold text-slate-900")
                ui.label(os.path.basename(video_path)).classes(
                    "text-xs text-slate-500 truncate max-w-md vc-mono"
                )
            ui.label(f"總時長: {format_timecode(safe_duration)}").classes(
                "text-xs px-2.5 py-1 rounded-full bg-slate-100 text-slate-700 vc-mono"
            )

        preview_mode_note = ui.label("").classes("text-xs text-slate-500")

        # Unified preview surface + docked bottom playback control bar
        video_el_id = f"vc-trim-video-{token[:10]}"
        video_url = f"/api/preview/video/{token}"
        frame_img: Optional[ui.image] = None
        scrub_slider: Optional[ui.slider] = None
        time_readout: Optional[ui.label] = None
        play_btn: Optional[ui.button] = None
        video_only_controls: list = []
        jpeg_only_controls: list = []

        def _update_time_readout(t: float) -> None:
            if time_readout is not None:
                time_readout.set_text(
                    f"{format_timecode(t)} / {format_timecode(safe_duration)}"
                )

        def _update_frame_preview(t: float) -> None:
            if frame_img is not None:
                frame_img.set_source(f"/api/preview/frame/{token}?t={t:.2f}")

        def _seek_to(target: float, sync_bar: bool = True) -> None:
            clamped = max(0.0, min(float(target), safe_duration))
            state["preview_time"] = clamped
            _update_time_readout(clamped)
            if sync_bar and scrub_slider is not None:
                state["syncing_slider"] = True
                try:
                    scrub_slider.set_value(clamped)
                finally:
                    state["syncing_slider"] = False
            if state["using_video"]:
                ui.run_javascript(
                    f"(() => {{ const v = document.getElementById('{video_el_id}'); if (v) v.currentTime = {clamped:.3f}; }})()"
                )
            else:
                _update_frame_preview(clamped)

        def _refresh_control_visibility() -> None:
            is_vid = state["using_video"]
            for el in video_only_controls:
                el.set_visibility(is_vid)
            for el in jpeg_only_controls:
                el.set_visibility(not is_vid)

        def _show_frame_mode(reason: str) -> None:
            state["using_video"] = False
            state["playing"] = False
            video_box.set_visibility(False)
            frame_box.set_visibility(True)
            preview_mode_note.set_text(reason)
            _refresh_control_visibility()
            _update_frame_preview(state["preview_time"])

        with ui.element("div").classes(
            "w-full rounded-xl overflow-hidden bg-slate-900 border border-slate-200"
        ):
            video_box = ui.element("div").classes(
                "w-full bg-slate-900 flex items-center justify-center"
            )
            with video_box:
                # Native controls omitted because a custom bar is docked below.
                video_html = ui.html(
                    f'<video id="{video_el_id}" src="{video_url}" preload="metadata" '
                    f'style="width:100%;max-height:340px;display:block;background:#0f172a;"></video>',
                    sanitize=False,
                ).classes("w-full")
                video_html.on(
                    "video-error",
                    lambda: _show_frame_mode(
                        "瀏覽器無法直接解碼此影片，已自動切換為 ffmpeg 靜態畫面預覽。"
                    ),
                )

            frame_box = ui.element("div").classes(
                "w-full bg-slate-900 flex items-center justify-center min-h-[240px]"
            )
            with frame_box:
                frame_img = ui.image(
                    f"/api/preview/frame/{token}?t={init_start:.2f}"
                ).classes("w-full max-h-[340px] object-contain")

            # Docked bottom playback control bar (flush against preview bottom edge)
            with ui.column().classes("w-full bg-slate-950/95 px-3 py-2 gap-1 border-t border-slate-800"):
                scrub_slider = ui.slider(
                    min=0.0,
                    max=max(0.1, safe_duration),
                    value=init_start,
                    step=0.1,
                ).props("dense dark color=blue-4").classes("w-full px-1")

                with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                    with ui.row().classes("items-center gap-1"):
                        async def _toggle_play() -> None:
                            if not state["using_video"]:
                                return
                            paused = await ui.run_javascript(
                                f"(() => {{ const v = document.getElementById('{video_el_id}'); "
                                f"if (!v) return true; if (v.paused) {{ "
                                f"const p = v.play(); if (p && typeof p.catch === 'function') p.catch(() => {{}}); "
                                f"return false; }} "
                                f"else {{ v.pause(); return true; }} }})()"
                            )
                            state["playing"] = not bool(paused)
                            if play_btn is not None:
                                play_btn.props(
                                    f"icon={'pause' if state['playing'] else 'play_arrow'}"
                                )

                        play_btn = (
                            ui.button(icon="play_arrow", on_click=_toggle_play)
                            .props("flat round dense color=white size=sm")
                            .tooltip("播放 / 暫停")
                        )
                        video_only_controls.append(play_btn)

                        ui.button(
                            icon="first_page",
                            on_click=lambda: _seek_to(state["prev_min"]),
                        ).props("flat round dense color=white size=sm").tooltip("跳至裁剪起點")

                        ui.button(
                            "-5s",
                            on_click=lambda: _seek_to(state["preview_time"] - 5.0),
                        ).props("flat dense no-caps color=grey-4 size=sm").classes("text-xs vc-mono px-1.5")

                        btn_m1 = (
                            ui.button(
                                "-1s",
                                on_click=lambda: _seek_to(state["preview_time"] - 1.0),
                            )
                            .props("flat dense no-caps color=grey-4 size=sm")
                            .classes("text-xs vc-mono px-1.5")
                        )
                        jpeg_only_controls.append(btn_m1)

                        btn_p1 = (
                            ui.button(
                                "+1s",
                                on_click=lambda: _seek_to(state["preview_time"] + 1.0),
                            )
                            .props("flat dense no-caps color=grey-4 size=sm")
                            .classes("text-xs vc-mono px-1.5")
                        )
                        jpeg_only_controls.append(btn_p1)

                        ui.button(
                            "+5s",
                            on_click=lambda: _seek_to(state["preview_time"] + 5.0),
                        ).props("flat dense no-caps color=grey-4 size=sm").classes("text-xs vc-mono px-1.5")

                        ui.button(
                            icon="last_page",
                            on_click=lambda: _seek_to(state["prev_max"]),
                        ).props("flat round dense color=white size=sm").tooltip("跳至裁剪終點")

                    time_readout = ui.label(
                        f"{format_timecode(init_start)} / {format_timecode(safe_duration)}"
                    ).classes("text-xs vc-mono text-slate-300")

        # Hook HTML5 <video> error event immediately (and catch already-errored loads)
        # so fallback to JPEG frames never misses a fast localhost error.
        ui.run_javascript(
            f"""
            (() => {{
                let attempts = 0;
                const bind = () => {{
                    const v = document.getElementById('{video_el_id}');
                    if (!v) {{
                        if (attempts++ < 20) requestAnimationFrame(bind);
                        return;
                    }}
                    if (v.dataset.vcErrBound) return;
                    v.dataset.vcErrBound = '1';
                    const notify = () => v.dispatchEvent(new CustomEvent('video-error', {{ bubbles: true }}));
                    if (v.error) {{
                        notify();
                        return;
                    }}
                    v.addEventListener('error', notify, {{ once: true }});
                }};
                bind();
            }})();
            """
        )

        if use_video_player:
            video_box.set_visibility(True)
            frame_box.set_visibility(False)
            preview_mode_note.set_text("拖動下方裁剪區間端點時，畫面會自動跳至該端點預覽。")
        else:
            video_box.set_visibility(False)
            frame_box.set_visibility(True)
            preview_mode_note.set_text("此格式使用 ffmpeg 靜態畫面預覽；拖動裁剪端點或時間軸更新畫面。")
        _refresh_control_visibility()

        def _on_scrub_change(e) -> None:
            if state["syncing_slider"]:
                return
            _seek_to(float(e.value), sync_bar=False)

        scrub_slider.on_value_change(_on_scrub_change)

        async def _sync_video_time() -> None:
            if not state["open"] or not state["using_video"] or not state["playing"]:
                return
            res = await ui.run_javascript(
                f"(() => {{ const v = document.getElementById('{video_el_id}'); "
                f"return v ? [v.currentTime, v.paused] : null; }})()"
            )
            if not res:
                return
            cur_t, is_paused = float(res[0]), bool(res[1])
            state["preview_time"] = cur_t
            _update_time_readout(cur_t)
            state["syncing_slider"] = True
            try:
                scrub_slider.set_value(max(0.0, min(cur_t, safe_duration)))
            finally:
                state["syncing_slider"] = False
            if is_paused and state["playing"]:
                state["playing"] = False
                if play_btn is not None:
                    play_btn.props("icon=play_arrow")

        sync_timer = ui.timer(0.25, _sync_video_time)

        def _cleanup_on_close() -> None:
            state["open"] = False
            sync_timer.cancel()

        dialog.on("hide", _cleanup_on_close)

        # Trim range slider & exact timecode inputs
        error_label = ui.label("").classes("text-xs text-rose-600 hidden")
        length_label = ui.label("").classes("text-xs text-blue-700 vc-mono font-medium")

        with ui.column().classes("w-full gap-1"):
            ui.label("裁剪區間拉條（拖動任一端點即時跟隨預覽）").classes(
                "text-xs font-medium text-slate-700"
            )
            range_slider = ui.range(
                min=0.0,
                max=max(0.1, safe_duration),
                value={"min": init_start, "max": init_end},
                step=0.1,
            ).classes("w-full px-1")

        def _nudge_endpoint(which: str, delta: float) -> None:
            error_label.classes(add="hidden")
            cur_s = float(state["prev_min"])
            cur_e = float(state["prev_max"])
            min_gap = 0.1
            if which == "start":
                max_s = max(0.0, cur_e - min_gap) if safe_duration > 0 else cur_e - min_gap
                cur_s = max(0.0, min(cur_s + delta, max_s))
            else:
                upper = safe_duration if safe_duration > 0 else max(cur_e + delta, cur_s + min_gap)
                cur_e = max(cur_s + min_gap, min(cur_e + delta, upper))
            state["prev_min"] = cur_s
            state["prev_max"] = cur_e
            range_slider.set_value({"min": cur_s, "max": cur_e})
            start_input.set_value(format_timecode(cur_s))
            end_input.set_value(format_timecode(cur_e))
            _refresh_length(cur_s, cur_e)
            _seek_to(cur_s if which == "start" else cur_e)

        def _build_time_input(label: str, init_val: float, which: str) -> ui.input:
            inp = (
                ui.input(label, value=format_timecode(init_val))
                .props("outlined dense")
                .classes("flex-1 min-w-[160px] text-xs vc-mono")
            )
            with inp.add_slot("append"):
                # Avoid Quasar `.flex` wrap rules on this tight vertical spinner pair.
                spinner = ui.element("div").style(
                    "display:flex;flex-direction:column;flex-wrap:nowrap;"
                    "align-items:center;justify-content:center;gap:0px;line-height:1;"
                )
                with spinner:
                    up_btn = (
                        ui.button(
                            icon="arrow_drop_up",
                            on_click=lambda w=which: _nudge_endpoint(w, 1.0),
                        )
                        .props("flat dense round size=xs color=grey-7")
                        .style("min-height:14px;height:14px;width:18px;padding:0;")
                        .tooltip(f"{label} +1 秒")
                    )
                    down_btn = (
                        ui.button(
                            icon="arrow_drop_down",
                            on_click=lambda w=which: _nudge_endpoint(w, -1.0),
                        )
                        .props("flat dense round size=xs color=grey-7")
                        .style("min-height:14px;height:14px;width:18px;padding:0;")
                        .tooltip(f"{label} -1 秒")
                    )
                    del up_btn, down_btn
            return inp

        with ui.row().classes("w-full items-center gap-3 flex-wrap"):
            start_input = _build_time_input("開始時間", init_start, "start")
            end_input = _build_time_input("結束時間", init_end, "end")

        def _refresh_length(s_val: float, e_val: float) -> None:
            seg = max(0.0, e_val - s_val)
            length_label.set_text(
                f"裁剪區間：{format_timecode(s_val)} → {format_timecode(e_val)}（共 {format_timecode(seg)}）"
            )

        def _on_range_change(e) -> None:
            val = e.value or {}
            s_val = float(val.get("min", 0.0))
            e_val = float(val.get("max", safe_duration))
            min_changed = abs(s_val - state["prev_min"]) > 1e-4
            max_changed = abs(e_val - state["prev_max"]) > 1e-4
            state["prev_min"] = s_val
            state["prev_max"] = e_val

            start_input.set_value(format_timecode(s_val))
            end_input.set_value(format_timecode(e_val))
            _refresh_length(s_val, e_val)

            # Follow whichever endpoint is actively moving.
            if min_changed:
                _seek_to(s_val)
            elif max_changed:
                _seek_to(e_val)

        def _sync_range_from_inputs(follow: str) -> None:
            error_label.classes(add="hidden")
            try:
                s_val = parse_timecode(start_input.value or "0")
                e_val = parse_timecode(end_input.value or format_timecode(safe_duration))
            except ValueError as exc:
                error_label.set_text(str(exc))
                error_label.classes(remove="hidden")
                return
            if safe_duration > 0:
                s_val = max(0.0, min(s_val, safe_duration))
                e_val = max(0.0, min(e_val, safe_duration))
            if e_val <= s_val:
                error_label.set_text("結束時間必須大於開始時間。")
                error_label.classes(remove="hidden")
                return
            state["prev_min"] = s_val
            state["prev_max"] = e_val
            range_slider.set_value({"min": s_val, "max": e_val})
            _refresh_length(s_val, e_val)
            _seek_to(s_val if follow == "start" else e_val)

        start_input.on("blur", lambda: _sync_range_from_inputs("start"))
        start_input.on("keydown.enter", lambda: _sync_range_from_inputs("start"))
        end_input.on("blur", lambda: _sync_range_from_inputs("end"))
        end_input.on("keydown.enter", lambda: _sync_range_from_inputs("end"))

        range_slider.on_value_change(_on_range_change)
        _refresh_length(init_start, init_end)

        def _clear_trim() -> None:
            override.trim_enabled = False
            override.trim_start = 0.0
            override.trim_end = None
            dialog.close()
            on_apply()

        def _apply_trim() -> None:
            error_label.classes(add="hidden")
            try:
                s_val = parse_timecode(start_input.value or "0")
                e_val = parse_timecode(end_input.value or format_timecode(safe_duration))
            except ValueError as exc:
                error_label.set_text(str(exc))
                error_label.classes(remove="hidden")
                return

            if safe_duration > 0:
                s_val = max(0.0, min(s_val, safe_duration))
                e_val = max(0.0, min(e_val, safe_duration))
            if e_val <= s_val:
                error_label.set_text("結束時間必須大於開始時間。")
                error_label.classes(remove="hidden")
                return

            override.trim_enabled = True
            override.trim_start = s_val
            override.trim_end = e_val
            dialog.close()
            on_apply()

        with ui.row().classes(
            "w-full items-center justify-between pt-2 border-t border-slate-100"
        ):
            ui.button("清除裁剪", on_click=_clear_trim).props(
                "flat no-caps color=negative"
            ).classes("text-xs")
            with ui.row().classes("items-center gap-2"):
                ui.button("取消", on_click=dialog.close).props("outline no-caps").classes(
                    "text-xs"
                )
                ui.button("套用裁剪", on_click=_apply_trim).props(
                    "unelevated no-caps color=primary"
                ).classes("text-xs px-4")

    dialog.open()
