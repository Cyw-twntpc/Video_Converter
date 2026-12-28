"""Light-theme styling and Quasar palette configuration for NiceGUI."""

from nicegui import ui

LIGHT_THEME_CSS = """
<style>
  body {
    background-color: #f8fafc !important;
    color: #0f172a;
    font-family: "Segoe UI", "Microsoft JhengHei", system-ui, -apple-system, sans-serif;
    user-select: none;
    -webkit-user-select: none;
  }
  /* Re-enable selection only where users need to edit or copy text */
  input,
  textarea,
  [contenteditable="true"],
  .vc-log-box,
  .vc-log-box *,
  .vc-selectable,
  .vc-selectable * {
    user-select: text;
    -webkit-user-select: text;
  }
  button,
  .q-btn,
  .q-tab,
  .q-checkbox,
  .q-radio,
  .q-slider,
  .q-range,
  .q-badge,
  .vc-segmented,
  img,
  svg {
    user-select: none;
    -webkit-user-select: none;
    -webkit-user-drag: none;
  }
  .vc-card {
    background-color: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 12px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  .vc-mono {
    font-family: ui-monospace, "Cascadia Mono", Consolas, monospace;
    font-variant-numeric: tabular-nums;
  }
  .vc-tab-bar .q-tab--active {
    color: #2563eb !important;
    background-color: #eff6ff;
  }
  .vc-tab-bar .q-tab__indicator {
    background-color: #2563eb !important;
    height: 2px;
  }
  .vc-log-box {
    font-family: ui-monospace, "Cascadia Mono", Consolas, monospace;
    font-size: 12px;
    line-height: 1.6;
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 440px;
    overflow-y: auto;
    color: #334155;
    background-color: #ffffff;
  }
  .vc-muted-section {
    opacity: 0.5;
    pointer-events: none;
  }
  /* Modern light-theme pill segmented control for all ui.toggle widgets */
  .vc-segmented {
    display: inline-flex;
    background-color: #f1f5f9 !important;
    border: 1px solid #e2e8f0;
    border-radius: 10px !important;
    padding: 3px !important;
    gap: 2px;
    box-shadow: none !important;
  }
  .vc-segmented .q-btn {
    border-radius: 7px !important;
    padding: 4px 12px !important;
    min-height: 28px !important;
    font-size: 12px !important;
    font-weight: 500 !important;
    color: #475569 !important;
    background-color: transparent !important;
    box-shadow: none !important;
    transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
  }
  .vc-segmented .q-btn::before {
    box-shadow: none !important;
  }
  .vc-segmented .q-btn:hover:not([aria-pressed="true"]) {
    color: #0f172a !important;
    background-color: rgba(255, 255, 255, 0.55) !important;
  }
  .vc-segmented .q-btn[aria-pressed="true"] {
    background-color: #ffffff !important;
    color: #2563eb !important;
    font-weight: 600 !important;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10), 0 1px 1px rgba(15, 23, 42, 0.05) !important;
  }
  /* Smooth ultra-fine progress bar & top-edge overall indicator */
  .vc-overall-topline-track {
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    height: 3px;
    background-color: rgba(226, 232, 240, 0.8);
    overflow: hidden;
  }
  .vc-overall-topline-fill {
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, #3b82f6, #06b6d4);
    box-shadow: 0 0 8px rgba(59, 130, 246, 0.65);
    transition: width 180ms linear;
  }
  .vc-progress-track {
    width: 100%;
    height: 8px;
    border-radius: 9999px;
    background-color: #e2e8f0;
    overflow: hidden;
  }
  .vc-progress-fill {
    height: 100%;
    width: 0%;
    border-radius: 9999px;
    background: linear-gradient(90deg, #2563eb, #3b82f6);
    transition: width 150ms linear;
  }
  /* Scratch-style encoding profile cards & draggable video bars (Step 3) */
  .vc-profile-card {
    border-radius: 14px;
    border-style: solid;
    border-width: 2px;
    background-color: #f8fafc;
    overflow: hidden;
    transition: transform 0.12s ease, box-shadow 0.12s ease;
  }
  .vc-profile-card.vc-drag-over {
    transform: translateY(-2px);
    box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.28);
  }
  .vc-video-block {
    cursor: grab;
    -webkit-user-drag: element;
    border-radius: 10px;
    background-color: #ffffff;
    border: 1px solid #e2e8f0;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.05);
    transition: transform 0.1s ease, opacity 0.1s ease, box-shadow 0.1s ease;
  }
  .vc-video-block:active {
    cursor: grabbing;
  }
  .vc-video-block.vc-dragging {
    opacity: 0.45;
    transform: scale(0.98);
  }
  .vc-video-block img {
    pointer-events: none;
  }
  .vc-video-block.vc-block-selected {
    border-color: #2563eb;
    background-color: #eff6ff;
    box-shadow: 0 0 0 1px #2563eb;
  }
  .vc-video-block.vc-drop-before {
    box-shadow: 0 -3px 0 0 #2563eb;
  }
  .vc-video-block.vc-drop-after {
    box-shadow: 0 3px 0 0 #2563eb;
  }
  .vc-merge-group {
    border-radius: 11px;
    border: 2px solid #93c5fd;
    background-color: #eff6ff;
    padding: 6px;
  }
  .vc-link-divider {
    display: flex;
    align-items: center;
    justify-content: center;
    height: 18px;
    opacity: 0.7;
    transition: opacity 0.12s ease;
  }
  .vc-link-divider:hover {
    opacity: 1;
  }
  /* Allow wide NiceGUI modal cards to exceed Quasar's default 560px clamp
     and prevent Quasar's `.flex` / `.column` flex-wrap:wrap from folding tall
     dialog content into side-by-side columns. */
  .q-dialog__inner > .q-card.vc-wide-dialog {
    width: min(92vw, 1080px) !important;
    max-width: 92vw !important;
    max-height: 90vh !important;
    display: flex !important;
    flex-direction: column !important;
    flex-wrap: nowrap !important;
    align-items: stretch !important;
    overflow: hidden !important;
  }
  .vc-dialog-scroll {
    display: flex !important;
    flex-direction: column !important;
    flex-wrap: nowrap !important;
    align-items: stretch !important;
    flex: 1 1 auto !important;
    min-height: 0 !important;
    overflow-y: auto !important;
    overflow-x: hidden !important;
    width: 100% !important;
  }
</style>
"""


def apply_light_theme() -> None:
    """Register the redesigned light color palette and base CSS."""
    ui.colors(
        primary="#2563eb",
        secondary="#475569",
        accent="#2563eb",
        positive="#059669",
        negative="#e11d48",
        info="#2563eb",
        warning="#d97706",
    )
    ui.add_head_html(LIGHT_THEME_CSS)
