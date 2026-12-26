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
