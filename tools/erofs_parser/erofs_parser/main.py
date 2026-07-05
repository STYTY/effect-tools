from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from erofs_parser.core import (
    build_extract_command,
    find_cygwin_dll,
    find_fsck_erofs,
    process_environment,
)


class ExtractWorker(QThread):
    log = Signal(str)
    finished_with_code = Signal(int)

    def __init__(self, fsck_path: Path, image_path: Path, output_dir: Path) -> None:
        super().__init__()
        self.fsck_path = fsck_path
        self.image_path = image_path
        self.output_dir = output_dir

    def run(self) -> None:
        command = build_extract_command(self.fsck_path, self.image_path, self.output_dir)
        self.log.emit("+ " + " ".join(command))
        process = subprocess.Popen(
            command,
            cwd=self.fsck_path.parent,
            env=process_environment(self.fsck_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert process.stdout is not None
        for line in process.stdout:
            self.log.emit(line.rstrip())
        self.finished_with_code.emit(process.wait())


class ErofsParserWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.worker: ExtractWorker | None = None
        self.setWindowTitle("EROFS Parser")
        self.setMinimumSize(760, 520)
        self._build_ui()
        self._apply_theme()
        self._refresh_runtime_status()

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)

        title = QLabel("EROFS IMG Extractor")
        title.setObjectName("title")
        subtitle = QLabel("Select an IMG file and output folder, then extract with fsck.erofs.")
        subtitle.setObjectName("subtitle")

        self.runtime_status = QLabel()
        self.runtime_status.setObjectName("runtimeStatus")

        form = QFrame()
        form.setObjectName("panel")
        form_layout = QVBoxLayout(form)
        form_layout.setContentsMargins(16, 16, 16, 16)
        form_layout.setSpacing(12)

        self.image_input = QLineEdit()
        self.image_input.setPlaceholderText("Select EROFS IMG file")
        image_button = QPushButton("Browse IMG")
        image_button.clicked.connect(self._choose_image)

        self.output_input = QLineEdit()
        self.output_input.setPlaceholderText("Select output folder")
        output_button = QPushButton("Browse Output")
        output_button.clicked.connect(self._choose_output)

        form_layout.addLayout(self._field_row("IMG file", self.image_input, image_button))
        form_layout.addLayout(self._field_row("Output", self.output_input, output_button))

        self.extract_button = QPushButton("Extract")
        self.extract_button.setObjectName("primaryButton")
        self.extract_button.clicked.connect(self._extract)

        self.log_output = QPlainTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setObjectName("logOutput")

        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addWidget(self.runtime_status)
        layout.addWidget(form)
        layout.addWidget(self.extract_button)
        layout.addWidget(self.log_output, 1)
        self.setCentralWidget(root)

    def _field_row(self, label_text: str, line_edit: QLineEdit, button: QPushButton) -> QHBoxLayout:
        label = QLabel(label_text)
        label.setFixedWidth(74)
        row = QHBoxLayout()
        row.addWidget(label)
        row.addWidget(line_edit, 1)
        row.addWidget(button)
        return row

    def _choose_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select EROFS IMG",
            "",
            "Image files (*.img *.erofs);;All files (*.*)",
        )
        if path:
            self.image_input.setText(path)

    def _choose_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select output folder")
        if path:
            self.output_input.setText(path)

    def _refresh_runtime_status(self) -> None:
        fsck_path = find_fsck_erofs()
        cygwin_path = find_cygwin_dll()
        fsck_status = str(fsck_path) if fsck_path else "missing fsck.erofs"
        cygwin_status = str(cygwin_path) if cygwin_path else "missing cygwin.dll"
        self.runtime_status.setText(f"Runtime: {fsck_status} | {cygwin_status}")

    def _extract(self) -> None:
        fsck_path = find_fsck_erofs()
        cygwin_path = find_cygwin_dll()
        image_path = Path(self.image_input.text().strip())
        output_dir = Path(self.output_input.text().strip())

        if fsck_path is None:
            QMessageBox.warning(self, "Missing fsck.erofs", "Place fsck.erofs.exe next to this tool or in bin/.")
            return
        if cygwin_path is None:
            QMessageBox.warning(self, "Missing Cygwin DLL", "Place cygwin.dll or cygwin1.dll next to this tool or in bin/.")
            return
        if not image_path.is_file():
            QMessageBox.warning(self, "Invalid IMG", "Select an existing IMG file.")
            return
        if not output_dir.exists():
            output_dir.mkdir(parents=True, exist_ok=True)

        self.extract_button.setEnabled(False)
        self.log_output.clear()
        self.worker = ExtractWorker(fsck_path, image_path, output_dir)
        self.worker.log.connect(self.log_output.appendPlainText)
        self.worker.finished_with_code.connect(self._extract_finished)
        self.worker.start()

    def _extract_finished(self, exit_code: int) -> None:
        self.extract_button.setEnabled(True)
        self.log_output.appendPlainText(f"Process exited with code {exit_code}.")
        self._refresh_runtime_status()

    def _apply_theme(self) -> None:
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#f4f6f8"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
        self.setPalette(palette)
        QApplication.instance().setFont(QFont("Microsoft YaHei UI", 10))
        self.setStyleSheet(
            """
            #title {
                font-size: 24px;
                font-weight: 700;
                color: #1f2328;
            }
            #subtitle, #runtimeStatus {
                color: #5d6778;
            }
            #panel {
                background: white;
                border: 1px solid #d8dee7;
                border-radius: 8px;
            }
            QLineEdit, QPlainTextEdit {
                background: white;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 7px 9px;
            }
            QPushButton {
                border-radius: 6px;
                padding: 7px 14px;
                font-weight: 600;
                background: #f8fafc;
                color: #1f2328;
                border: 1px solid #cbd5e1;
            }
            #primaryButton {
                background: #2f80ed;
                color: white;
                border: 1px solid #2f80ed;
            }
            #logOutput {
                font-family: Consolas, Microsoft YaHei UI;
            }
            """
        )


def main() -> int:
    app = QApplication(sys.argv)
    window = ErofsParserWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
