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
    default_output_dir,
    find_cygwin_dll,
    find_fsck_erofs,
    process_environment,
)
from erofs_parser.icons import asset_icon
from erofs_parser.notices import show_about

#: 窗口标题与「关于」对话框里显示的程序名。
APP_NAME = "EROFS 解析器"
#: assets/icons 里对应的图标文件名（不含扩展名）。
APP_ICON = "erofs-parser"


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
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(asset_icon(APP_ICON))
        self.setMinimumSize(760, 520)
        self._build_ui()
        self._apply_theme()
        self._refresh_runtime_status()

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)

        title = QLabel("EROFS IMG 解包")
        title.setObjectName("title")
        subtitle = QLabel("选择 IMG 镜像与输出目录，使用 fsck.erofs 解包。")
        subtitle.setObjectName("subtitle")

        about_button = QPushButton("关于")
        about_button.clicked.connect(self._show_about)

        title_group = QVBoxLayout()
        title_group.setSpacing(4)
        title_group.addWidget(title)
        title_group.addWidget(subtitle)

        header = QHBoxLayout()
        header.addLayout(title_group, 1)
        header.addWidget(about_button)

        self.runtime_status = QLabel()
        self.runtime_status.setObjectName("runtimeStatus")

        form = QFrame()
        form.setObjectName("panel")
        form_layout = QVBoxLayout(form)
        form_layout.setContentsMargins(16, 16, 16, 16)
        form_layout.setSpacing(12)

        self.image_input = QLineEdit()
        self.image_input.setPlaceholderText("选择 EROFS IMG 镜像文件")
        image_button = QPushButton("选择 IMG")
        image_button.clicked.connect(self._choose_image)

        self.output_input = QLineEdit()
        self.output_input.setPlaceholderText("选择输出目录")
        output_button = QPushButton("选择目录")
        output_button.clicked.connect(self._choose_output)

        form_layout.addLayout(self._field_row("IMG 文件", self.image_input, image_button))
        form_layout.addLayout(self._field_row("输出目录", self.output_input, output_button))

        self.extract_button = QPushButton("开始解包")
        self.extract_button.setObjectName("primaryButton")
        self.extract_button.clicked.connect(self._extract)

        self.log_output = QPlainTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setObjectName("logOutput")

        layout.addLayout(header)
        layout.addWidget(self.runtime_status)
        layout.addWidget(form)
        layout.addWidget(self.extract_button)
        layout.addWidget(self.log_output, 1)
        self.setCentralWidget(root)

    def _show_about(self) -> None:
        show_about(self, APP_NAME, APP_ICON)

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
            "选择 EROFS IMG 镜像",
            "",
            "镜像文件 (*.img *.erofs);;所有文件 (*.*)",
        )
        if path:
            self.image_input.setText(path)
            self.output_input.setText(str(default_output_dir(Path(path))))

    def _choose_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if path:
            self.output_input.setText(path)

    def _refresh_runtime_status(self) -> None:
        fsck_path = find_fsck_erofs()
        cygwin_path = find_cygwin_dll()
        fsck_status = str(fsck_path) if fsck_path else "缺少 fsck.erofs"
        cygwin_status = str(cygwin_path) if cygwin_path else "缺少 cygwin.dll"
        self.runtime_status.setText(f"运行环境：{fsck_status} | {cygwin_status}")

    def _extract(self) -> None:
        fsck_path = find_fsck_erofs()
        cygwin_path = find_cygwin_dll()
        image_path = Path(self.image_input.text().strip())
        output_text = self.output_input.text().strip()
        output_dir = Path(output_text) if output_text else default_output_dir(image_path)

        if fsck_path is None:
            QMessageBox.warning(
                self,
                "缺少 fsck.erofs",
                "请把 fsck.erofs.exe 放在本工具所在目录或 bin/ 目录中。",
            )
            return
        if cygwin_path is None:
            QMessageBox.warning(
                self,
                "缺少 Cygwin 运行库",
                "请把 cygwin.dll 或 cygwin1.dll 放在本工具所在目录或 bin/ 目录中。",
            )
            return
        if not image_path.is_file():
            QMessageBox.warning(self, "IMG 文件无效", "请选择一个存在的 IMG 文件。")
            return
        self.output_input.setText(str(output_dir))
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
        self.log_output.appendPlainText(f"进程退出码：{exit_code}。")
        self._refresh_runtime_status()

    def _apply_theme(self) -> None:
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#f4f6f8"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
        self.setPalette(palette)
        QApplication.instance().setFont(QFont("Microsoft YaHei UI", 10))
        self.setStyleSheet(
            """
            #title { font-size: 24px; font-weight: 700; color: #1f2328; }
            #subtitle, #runtimeStatus { color: #5d6778; }
            #panel { background: white; border: 1px solid #d8dee7; border-radius: 8px; }
            QLineEdit, QPlainTextEdit { background: white; border: 1px solid #cbd5e1; border-radius: 6px; padding: 7px 9px; }
            QPushButton { border-radius: 6px; padding: 7px 14px; font-weight: 600; background: #f8fafc; color: #1f2328; border: 1px solid #cbd5e1; }
            #primaryButton { background: #2f80ed; color: white; border: 1px solid #2f80ed; }
            #logOutput { font-family: Consolas, Microsoft YaHei UI; }
            """
        )


def main() -> int:
    app = QApplication(sys.argv)
    app.setWindowIcon(asset_icon(APP_ICON))
    window = ErofsParserWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
