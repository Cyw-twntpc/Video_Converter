"""Application entry point."""

import sys

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from ui.main_window import MainWindow


def main():
    """Launch the video converter GUI."""
    # High-DPI support for 4K displays; no-op on older Qt5 builds.
    try:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    except AttributeError:
        pass

    app = QApplication(sys.argv)
    # Use Fusion style for consistent look across platforms.
    app.setStyle("Fusion")
    main_window = MainWindow()
    main_window.showMaximized()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
