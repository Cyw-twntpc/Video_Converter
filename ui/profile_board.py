"""Step 3 Scratch-style 3-column drag-and-drop encoding profile card board.

Supports:
- Multi-select checkboxes and dragging multiple selected video bars together.
- Reordering video bars above/below any target bar inside or across cards.
- Binding adjacent video bars into a single merged output file (in exact dragged order).
"""

import os
from typing import Callable, Dict, List, Set, Tuple

from nicegui import ui

from core.diagnostics import needs_reencode_reasons
from core.models import (
    GPU_PRESET_MAP,
    OUTPUT_EXTENSIONS,
    QUALITY_LEVELS,
    EncodingProfile,
)
from core.preview import PreviewRegistry, format_timecode

_DND_BIND_JS = """
(() => {
  if (window.__vc_dnd_bound_v2) return;
  window.__vc_dnd_bound_v2 = true;
  let draggedIdx = null;

  function clearDropHints() {
    document.querySelectorAll('.vc-profile-card.vc-drag-over').forEach((el) => {
      el.classList.remove('vc-drag-over');
    });
    document.querySelectorAll('.vc-video-block.vc-drop-before, .vc-video-block.vc-drop-after').forEach((el) => {
      el.classList.remove('vc-drop-before', 'vc-drop-after');
    });
  }

  document.addEventListener('dragstart', (e) => {
    const block = e.target.closest ? e.target.closest('.vc-video-block') : null;
    if (!block) return;
    if (e.target.closest && (e.target.closest('.q-checkbox') || e.target.closest('button'))) {
      e.preventDefault();
      return;
    }
    draggedIdx = block.dataset.entryIdx;
    if (e.dataTransfer) {
      e.dataTransfer.setData('text/plain', String(draggedIdx));
      e.dataTransfer.effectAllowed = 'move';
    }
    block.classList.add('vc-dragging');
  });

  document.addEventListener('dragend', (e) => {
    const block = e.target.closest ? e.target.closest('.vc-video-block') : null;
    if (block) block.classList.remove('vc-dragging');
    clearDropHints();
    draggedIdx = null;
  });

  document.addEventListener('dragover', (e) => {
    const card = e.target.closest ? e.target.closest('.vc-profile-card') : null;
    if (!card || draggedIdx === null) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
    clearDropHints();
    card.classList.add('vc-drag-over');

    const block = e.target.closest ? e.target.closest('.vc-video-block') : null;
    if (block && block.dataset.entryIdx !== String(draggedIdx)) {
      const rect = block.getBoundingClientRect();
      const before = (e.clientY - rect.top) < rect.height / 2;
      block.classList.add(before ? 'vc-drop-before' : 'vc-drop-after');
    }
  });

  document.addEventListener('drop', (e) => {
    const card = e.target.closest ? e.target.closest('.vc-profile-card') : null;
    if (!card) return;
    e.preventDefault();
    const block = e.target.closest ? e.target.closest('.vc-video-block') : null;
    let targetIdx = null;
    let position = 'append';
    if (block && block.dataset.entryIdx !== undefined) {
      targetIdx = Number(block.dataset.entryIdx);
      const rect = block.getBoundingClientRect();
      position = (e.clientY - rect.top) < rect.height / 2 ? 'before' : 'after';
    }
    const idxStr = (e.dataTransfer && e.dataTransfer.getData('text/plain')) || draggedIdx;
    const pid = card.dataset.profileId;
    clearDropHints();
    draggedIdx = null;
    if (idxStr !== null && idxStr !== '' && pid) {
      emitEvent('vc_profile_drop', {
        entry_idx: Number(idxStr),
        profile_id: pid,
        target_idx: targetIdx,
        position: position,
      });
    }
  });
})();
"""


def _format_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return ""
    val = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def format_profile_summary(profile: EncodingProfile, gpu_available: bool, default_ext: str) -> str:
    """Build a compact one-line summary for an encoding profile card header."""
    ext = profile.extension_override or default_ext
    if profile.is_copy:
        return f"Stream Copy · 原畫質 · {ext}"
    use_gpu = bool(profile.use_gpu and gpu_available)
    enc = profile.gpu_encoder if use_gpu else "libx264"
    preset = GPU_PRESET_MAP.get(profile.quality_level, "p5") if use_gpu else profile.quality_level
    if profile.pass_mode == "twopass":
        rate = f"2-Pass {profile.bitrate_2pass}" if not use_gpu else f"VBR {profile.bitrate_2pass}"
    elif profile.rate_mode == "vbr":
        rate = f"VBR {profile.vbr_target}"
    else:
        rate = f"{'CQ' if use_gpu else 'CRF'} {profile.crf}"
    res = "原解析度" if profile.keep_res else f"{profile.target_side}p"
    return f"{enc} · {preset} · {rate} · {res} · {ext}"


def bind_profile_dnd_once() -> None:
    """Attach the client-side drag-and-drop bridge once per browser page."""
    ui.run_javascript(_DND_BIND_JS)


def _group_adjacent_runs(members: List[Tuple[int, object]]) -> List[List[Tuple[int, object]]]:
    """Group consecutive members that share the same non-empty merge_group_id."""
    runs: List[List[Tuple[int, object]]] = []
    for item in members:
        _, entry = item
        gid = (entry.override.merge_group_id or "").strip()
        if gid and runs and (runs[-1][0][1].override.merge_group_id or "").strip() == gid:
            runs[-1].append(item)
        else:
            runs.append([item])
    return runs


def render_profile_board(
    container: ui.element,
    profiles: List[EncodingProfile],
    entries: List,
    expanded_ids: Set[str],
    selected_indices: Set[int],
    preview_registry: PreviewRegistry,
    gpu_available: bool,
    usable_gpu_encoders: List[str],
    default_ext: str,
    on_toggle_expand: Callable[[str], None],
    on_profile_changed: Callable[[], None],
    on_profile_value_changed: Callable[[], None],
    on_delete_profile: Callable[[str], None],
    on_toggle_select: Callable[[int, bool], None],
    on_link_adjacent: Callable[[int, int], None],
    on_unmerge_group: Callable[[str], None],
) -> None:
    """Render the Step 3 grid of colored encoding cards with multi-drag and merge links."""
    bind_profile_dnd_once()
    container.clear()

    encoder_options: Dict[str, str] = {}
    if gpu_available:
        for enc in usable_gpu_encoders or ["hevc_nvenc"]:
            encoder_options[enc] = f"{enc} (GPU)"
    encoder_options["libx264"] = "libx264 (CPU)"

    with container:
        for profile in profiles:
            members = [
                (idx, e)
                for idx, e in enumerate(entries)
                if e.selected and not e.error and (e.override.profile_id or "gpu_balanced") == profile.id
            ]
            runs = _group_adjacent_runs(members)
            card = ui.element("div").classes("vc-profile-card flex flex-col w-full min-w-0")
            card._props["data-profile-id"] = profile.id
            card.style(f"border-color: {profile.color};")

            with card:
                header = ui.element("div").classes(
                    "px-3 py-2.5 flex items-start justify-between gap-2 border-b"
                )
                header.style(
                    f"background-color: {profile.color}18; border-color: {profile.color}55;"
                )
                with header:
                    with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                        with ui.row().classes("items-center gap-1.5 flex-wrap"):
                            dot = ui.element("span").classes("w-2.5 h-2.5 rounded-full shrink-0")
                            dot.style(f"background-color: {profile.color};")
                            name_label = ui.label(profile.name).classes(
                                "text-sm font-semibold text-slate-900 truncate"
                            )
                            ui.label(f"{len(members)} 檔").classes(
                                "text-[11px] vc-mono px-1.5 py-0.5 rounded-full bg-white border border-slate-200 text-slate-700"
                            )
                        summary_label = ui.label(
                            format_profile_summary(profile, gpu_available, default_ext)
                        ).classes("text-[11px] vc-mono text-slate-600 truncate w-full")

                    with ui.row().classes("items-center gap-1 shrink-0"):
                        if not profile.is_copy:
                            is_exp = profile.id in expanded_ids
                            ui.button(
                                "收合" if is_exp else "設定",
                                on_click=lambda pid=profile.id: on_toggle_expand(pid),
                            ).props("outline dense no-caps size=sm").classes(
                                "text-xs px-2 bg-white text-slate-700 border-slate-300"
                            )
                        if not profile.is_builtin:
                            ui.button(
                                icon="close",
                                on_click=lambda pid=profile.id: on_delete_profile(pid),
                            ).props("flat round dense size=sm color=slate-6").tooltip("刪除此自訂卡片")

                def _refresh_header(p=profile, nl=name_label, sl=summary_label) -> None:
                    nl.set_text(p.name)
                    sl.set_text(format_profile_summary(p, gpu_available, default_ext))
                    on_profile_value_changed()

                if not profile.is_copy and profile.id in expanded_ids:
                    _render_profile_editor(
                        profile=profile,
                        encoder_options=encoder_options,
                        gpu_available=gpu_available,
                        on_structural_changed=on_profile_changed,
                        on_value_changed=_refresh_header,
                    )

                drop_zone = ui.column().classes("p-2.5 gap-0 flex-1 w-full min-h-[76px]")
                drop_zone.style(f"border-left: 6px solid {profile.color};")
                with drop_zone:
                    if not runs:
                        ui.label("將影片方塊拖曳至此處").classes(
                            "w-full min-h-[56px] flex items-center justify-center rounded-lg "
                            "border border-dashed border-slate-300 px-3 text-center text-xs text-slate-400"
                        )
                    for r_idx, run_items in enumerate(runs):
                        if r_idx > 0:
                            prev_entry_idx = runs[r_idx - 1][-1][0]
                            next_entry_idx = run_items[0][0]
                            with ui.element("div").classes("vc-link-divider w-full"):
                                ui.button(
                                    "結合合併",
                                    icon="link",
                                    on_click=lambda a=prev_entry_idx, b=next_entry_idx: on_link_adjacent(a, b),
                                ).props("flat dense no-caps size=xs").classes(
                                    "text-[11px] px-2 text-blue-600 hover:bg-blue-50 rounded-full"
                                ).tooltip("將上下相鄰的影片綁定合併輸出成同一個檔案")

                        if len(run_items) >= 2:
                            gid = (run_items[0][1].override.merge_group_id or "").strip()
                            with ui.column().classes("vc-merge-group w-full gap-1.5"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 px-1"
                                ):
                                    with ui.row().classes("items-center gap-1 text-[11px] font-semibold text-blue-800"):
                                        ui.icon("link", size="14px")
                                        ui.label(f"合併輸出（{len(run_items)} 段 · 依順序）")
                                    ui.button(
                                        "拆開",
                                        on_click=lambda g=gid: on_unmerge_group(g),
                                    ).props("flat dense no-caps size=xs").classes(
                                        "text-[11px] px-1.5 text-slate-600"
                                    )
                                for pos_i, (e_idx, e_obj) in enumerate(run_items):
                                    _render_video_bar(
                                        entry_idx=e_idx,
                                        entry=e_obj,
                                        is_selected=(e_idx in selected_indices),
                                        order_badge=f"#{pos_i + 1}",
                                        preview_registry=preview_registry,
                                        default_ext=default_ext,
                                        on_toggle_select=on_toggle_select,
                                    )
                        else:
                            e_idx, e_obj = run_items[0]
                            _render_video_bar(
                                entry_idx=e_idx,
                                entry=e_obj,
                                is_selected=(e_idx in selected_indices),
                                order_badge="",
                                preview_registry=preview_registry,
                                default_ext=default_ext,
                                on_toggle_select=on_toggle_select,
                            )


def _render_profile_editor(
    profile: EncodingProfile,
    encoder_options: Dict[str, str],
    gpu_available: bool,
    on_structural_changed: Callable[[], None],
    on_value_changed: Callable[[], None],
) -> None:
    """Render integrated basic + advanced encoding controls inside a profile card."""
    cur_enc = (
        profile.gpu_encoder
        if (profile.use_gpu and gpu_available and profile.gpu_encoder in encoder_options)
        else "libx264"
    )

    def _on_enc_change(ev) -> None:
        val = str(ev.value or "libx264")
        if val == "libx264":
            profile.use_gpu = False
        else:
            profile.use_gpu = True
            profile.gpu_encoder = val
        on_structural_changed()

    def _on_rate_mode(ev) -> None:
        val = str(ev.value or "crf")
        if val == "twopass":
            profile.pass_mode = "twopass"
        else:
            profile.pass_mode = "single"
            profile.rate_mode = val
        on_structural_changed()

    cur_rate = "twopass" if profile.pass_mode == "twopass" else profile.rate_mode
    ext_opts = {"": "跟隨步驟 1"}
    for ext in OUTPUT_EXTENSIONS:
        ext_opts[ext] = ext

    with ui.element("div").classes(
        "px-3 py-3 border-b border-slate-200 bg-white grid grid-cols-2 gap-2 text-xs"
    ):
        if not profile.is_copy:
            with ui.column().classes("col-span-2 gap-1"):
                ui.label("卡片名稱").classes("text-[11px] text-slate-600")
                ui.input(
                    value=profile.name,
                    on_change=lambda ev: (setattr(profile, "name", (ev.value or "").strip() or "未命名編碼組"), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs")

        with ui.column().classes("gap-1"):
            ui.label("加速 / 編碼器").classes("text-[11px] text-slate-600")
            ui.select(options=encoder_options, value=cur_enc, on_change=_on_enc_change).props(
                "outlined dense"
            ).classes("w-full text-xs vc-mono")

        with ui.column().classes("gap-1"):
            ui.label("速度 Preset").classes("text-[11px] text-slate-600")
            ui.select(
                options=QUALITY_LEVELS,
                value=profile.quality_level,
                on_change=lambda ev: (setattr(profile, "quality_level", str(ev.value or "slow")), on_value_changed()),
            ).props("outlined dense").classes("w-full text-xs")

        with ui.column().classes("gap-1"):
            ui.label("覆寫輸出格式").classes("text-[11px] text-slate-600")
            ui.select(
                options=ext_opts,
                value=profile.extension_override if profile.extension_override in ext_opts else "",
                on_change=lambda ev: (setattr(profile, "extension_override", str(ev.value or "")), on_value_changed()),
            ).props("outlined dense").classes("w-full text-xs")

        with ui.column().classes("gap-1"):
            ui.label("碼率模式").classes("text-[11px] text-slate-600")
            ui.select(
                options={"crf": "CRF / CQ", "vbr": "VBR", "twopass": "CPU 2-Pass"},
                value=cur_rate,
                on_change=_on_rate_mode,
            ).props("outlined dense").classes("w-full text-xs")

        if cur_rate == "crf":
            with ui.column().classes("gap-1"):
                ui.label("CQ 值" if profile.use_gpu and gpu_available else "CRF 值").classes("text-[11px] text-slate-600")
                ui.number(
                    value=profile.crf,
                    min=0,
                    max=51,
                    precision=0,
                    on_change=lambda ev: (setattr(profile, "crf", max(0, min(51, int(ev.value or 20)))), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs vc-mono")
            with ui.column().classes("gap-1"):
                ui.label("短 GOP (秒)").classes("text-[11px] text-slate-600")
                ui.number(
                    value=profile.gop_seconds,
                    min=0.5,
                    max=10.0,
                    step=0.5,
                    format="%.1f",
                    on_change=lambda ev: (setattr(profile, "gop_seconds", max(0.5, min(10.0, float(ev.value or 2.0)))), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs vc-mono")
            with ui.column().classes("gap-1"):
                ui.label("maxrate (選填)").classes("text-[11px] text-slate-600")
                ui.input(
                    value=profile.crf_maxrate,
                    placeholder="如 8M",
                    on_change=lambda ev: (setattr(profile, "crf_maxrate", (ev.value or "").strip()), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs vc-mono")
            with ui.column().classes("gap-1"):
                ui.label("bufsize (選填)").classes("text-[11px] text-slate-600")
                ui.input(
                    value=profile.crf_bufsize,
                    placeholder="如 16M",
                    on_change=lambda ev: (setattr(profile, "crf_bufsize", (ev.value or "").strip()), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs vc-mono")
        elif cur_rate == "twopass":
            with ui.column().classes("gap-1"):
                ui.label("目標位元率").classes("text-[11px] text-slate-600")
                ui.input(
                    value=profile.bitrate_2pass,
                    placeholder="如 5M",
                    on_change=lambda ev: (setattr(profile, "bitrate_2pass", (ev.value or "").strip()), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs vc-mono")
            with ui.column().classes("gap-1"):
                ui.label("短 GOP (秒)").classes("text-[11px] text-slate-600")
                ui.number(
                    value=profile.gop_seconds,
                    min=0.5,
                    max=10.0,
                    step=0.5,
                    format="%.1f",
                    on_change=lambda ev: (setattr(profile, "gop_seconds", max(0.5, min(10.0, float(ev.value or 2.0)))), on_value_changed()),
                ).props("outlined dense").classes("w-full text-xs vc-mono")
        else:
            for lbl, attr in [
                ("VBR 目標", "vbr_target"),
                ("VBR 最小", "vbr_min"),
                ("VBR 最大", "vbr_max"),
                ("VBR 緩衝", "vbr_buf"),
            ]:
                with ui.column().classes("gap-1"):
                    ui.label(lbl).classes("text-[11px] text-slate-600")
                    ui.input(
                        value=getattr(profile, attr),
                        on_change=lambda ev, a=attr: (setattr(profile, a, (ev.value or "").strip()), on_value_changed()),
                    ).props("outlined dense").classes("w-full text-xs vc-mono")

        with ui.row().classes("col-span-2 items-center gap-2 pt-1 flex-wrap"):
            ui.checkbox(
                "維持原始解析度",
                value=profile.keep_res,
                on_change=lambda ev: (setattr(profile, "keep_res", bool(ev.value)), on_structural_changed()),
            ).props("dense").classes("text-xs text-slate-700")
            if not profile.keep_res:
                ui.number(
                    value=profile.target_side,
                    min=144,
                    max=4320,
                    step=2,
                    precision=0,
                    on_change=lambda ev: (setattr(profile, "target_side", max(144, min(4320, int(ev.value or 1080)))), on_value_changed()),
                ).props("outlined dense").classes("w-20 text-xs vc-mono")


def _render_video_bar(
    entry_idx: int,
    entry,
    is_selected: bool,
    order_badge: str,
    preview_registry: PreviewRegistry,
    default_ext: str,
    on_toggle_select: Callable[[int, bool], None],
) -> None:
    """Render one draggable horizontal video bar with multi-select checkbox and thumbnail."""
    cls = "vc-video-block w-full min-h-[56px] flex items-center gap-2.5 px-2.5 py-2"
    if is_selected:
        cls += " vc-block-selected"
    bar = ui.element("div").classes(cls)
    bar._props["draggable"] = "true"
    bar._props["data-entry-idx"] = str(entry_idx)
    if entry.auto_profile_reason:
        bar.tooltip(entry.auto_profile_reason)

    is_file = os.path.isfile(entry.path)
    meta_parts = []
    if entry.width and entry.height:
        meta_parts.append(f"{entry.width}×{entry.height}")
    if entry.duration > 0:
        meta_parts.append(format_timecode(entry.duration))
    size_str = _format_size(int(entry.file_size or entry.bluray_size_bytes or 0))
    if size_str:
        meta_parts.append(size_str)

    reencode_reasons = needs_reencode_reasons(
        entry.override,
        detail=(entry.diag_report.detail if entry.diag_report else None),
        target_extension=default_ext,
        duration=entry.duration,
    )

    with bar:
        ui.checkbox(
            value=is_selected,
            on_change=lambda ev, idx=entry_idx: on_toggle_select(idx, bool(ev.value)),
        ).props("dense").classes("shrink-0")
        if is_file:
            token = preview_registry.register(entry.path)
            thumb_t = min(1.0, max(0.0, float(entry.duration or 0.0) * 0.1))
            ui.element("img").props(
                f'src="/api/preview/frame/{token}?t={thumb_t:.2f}" alt=""'
            ).classes("w-16 h-9 rounded object-cover bg-slate-900 border border-slate-200 shrink-0")
        else:
            with ui.element("div").classes(
                "w-16 h-9 rounded bg-slate-100 border border-slate-200 flex items-center justify-center shrink-0"
            ):
                ui.icon("movie", size="16px").classes("text-slate-400")

        with ui.column().classes("gap-0 min-w-0 flex-1"):
            with ui.row().classes("items-center gap-1 min-w-0 no-wrap"):
                if order_badge:
                    ui.label(order_badge).classes("text-[11px] vc-mono text-blue-700 font-semibold shrink-0")
                ui.label(entry.display_name).classes(
                    "text-xs font-semibold text-slate-900 truncate"
                )
            ui.label(" · ".join(meta_parts) or "就緒").classes(
                "text-[11px] vc-mono text-slate-500 truncate w-full"
            )

        with ui.row().classes("items-center gap-1 shrink-0"):
            if entry.override.fix_timeline:
                ui.label("軸").classes(
                    "text-[11px] px-1 py-0.5 rounded bg-blue-50 text-blue-700 border border-blue-200"
                ).tooltip("整理時間軸")
            if reencode_reasons:
                ui.label(f"{len(reencode_reasons)}").classes(
                    "text-[11px] px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200 vc-mono"
                ).tooltip("、".join(reencode_reasons))
            ui.icon("drag_indicator", size="15px").classes("text-slate-400 shrink-0")
