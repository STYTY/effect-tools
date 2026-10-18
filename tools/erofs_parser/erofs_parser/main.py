from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QPalette,
)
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

#: 拖放和「选择 IMG」对话框共同接受的镜像扩展名（对话框的过滤器见 ``_choose_image``）。
SUPPORTED_IMAGE_SUFFIXES = (".img", ".erofs")
#: 拖入文件夹时最多排入多少个镜像，防止误拖一个巨大目录后卡死。
FOLDER_IMAGE_LIMIT = 64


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
        try:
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
        except Exception as exc:  # noqa: BLE001 - 让队列拿到失败码，避免整批卡死
            self.log.emit(f"启动 fsck.erofs 失败：{exc}")
            self.finished_with_code.emit(-1)


class ErofsParserWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.worker: ExtractWorker | None = None
        #: 当前是否有一个 fsck.erofs 进程在跑（拖放/队列共用）。
        self._busy = False
        #: 待解析队列，元素是 (镜像路径, 输出目录)。
        self._queue: list[tuple[Path, Path]] = []
        #: 正在解析的元素；失败摘要里用它来命名。
        self._active: tuple[Path, Path] | None = None
        #: 当前这一批的总数 / 已开始到第几个 / 失败清单。
        self._batch_total = 0
        self._batch_index = 0
        self._batch_failures: list[tuple[Path, str]] = []
        #: 拖拽经过窗口时置真，测试和样式都读它。
        self.drag_highlight = False
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(asset_icon(APP_ICON))
        self.setMinimumSize(760, 520)
        self.setAcceptDrops(True)
        self._build_ui()
        self._apply_theme()
        self._refresh_runtime_status()
        self._set_status("就绪：把 IMG 文件或文件夹拖到窗口即可开始解析。")

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)

        title = QLabel("EROFS IMG 解包")
        title.setObjectName("title")
        subtitle = QLabel("选择或拖入 IMG 镜像与输出目录，使用 fsck.erofs 解包；拖入文件夹会解析其中的镜像。")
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
        # 子控件都不接收拖放，文件拖到窗口任意位置都会冒泡到主窗口。
        self.image_input.setAcceptDrops(False)
        image_button = QPushButton("选择 IMG")
        image_button.clicked.connect(self._choose_image)

        self.output_input = QLineEdit()
        self.output_input.setPlaceholderText("选择输出目录")
        self.output_input.setAcceptDrops(False)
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
        self.log_output.setAcceptDrops(False)

        # 拖拽经过窗口时显示的覆盖提示；进入/离开/放下时切换。
        self.drop_overlay = QLabel("松开鼠标，开始解析拖入的镜像")
        self.drop_overlay.setObjectName("dropOverlay")
        self.drop_overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drop_overlay.setMinimumHeight(54)
        self.drop_overlay.setVisible(False)

        layout.addLayout(header)
        layout.addWidget(self.runtime_status)
        layout.addWidget(form)
        layout.addWidget(self.extract_button)
        layout.addWidget(self.drop_overlay)
        layout.addWidget(self.log_output, 1)
        self.setCentralWidget(root)

        status_bar = self.statusBar()
        status_bar.setSizeGripEnabled(False)
        status_bar.setObjectName("statusBar")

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
        # 菜单/按钮和拖放共用同一条队列：解析进行中再次点击只会排队，不会并发开第二个进程。
        self._enqueue_items([(image_path, output_dir)])

    # ------------------------------------------------------------------ 拖放入口
    def _set_status(self, message: str) -> None:
        """在窗口底部的状态栏显示一行结果/进度。"""
        self.statusBar().showMessage(message)

    def _set_drag_highlight(self, highlighted: bool) -> None:
        """显示/隐藏拖放覆盖提示，并维护可断言的 ``drag_highlight`` 标志。"""
        self.drag_highlight = highlighted
        self.drop_overlay.setVisible(highlighted)

    def _dialog_accepts_drag(self, event: QDragEnterEvent | QDragMoveEvent) -> bool:
        return event.mimeData().hasUrls()

    def handle_drag_enter(self, event: QDragEnterEvent) -> bool:
        """拖拽进入窗口：有文件 URL 就高亮并接受，否则明确忽略。"""
        if not self._dialog_accepts_drag(event):
            self._set_drag_highlight(False)
            event.ignore()
            return False
        self._set_drag_highlight(True)
        event.acceptProposedAction()
        return True

    def handle_drag_move(self, event: QDragMoveEvent) -> bool:
        if not self._dialog_accepts_drag(event):
            event.ignore()
            return False
        event.acceptProposedAction()
        return True

    def handle_drag_leave(self, event: QDragLeaveEvent | None = None) -> None:
        self._set_drag_highlight(False)

    def handle_drop(self, event: QDropEvent) -> None:
        """拖放落下：收集/校验路径后立即解析单个文件，或把多个文件排队。"""
        self._set_drag_highlight(False)
        mime = event.mimeData()
        if not mime.hasUrls():
            self._set_status("拖入的内容不是文件，未开始解析。")
            event.ignore()
            return

        paths: list[Path] = []
        rejections: list[str] = []
        for url in mime.urls():
            if url.isLocalFile():
                paths.append(Path(url.toLocalFile()))
            else:
                rejections.append(f"仅支持本地文件：{url.toString()}")
        images, path_rejections, notices = self._collect_drop_targets(paths)
        rejections.extend(path_rejections)
        event.acceptProposedAction()

        if not images:
            for reason in rejections:
                self.log_output.appendPlainText(reason)
            if rejections:
                self._set_status("；".join(rejections))
            return

        if find_fsck_erofs() is None or find_cygwin_dll() is None:
            reason = "缺少 fsck.erofs 或 cygwin.dll，无法解析拖入的镜像。"
            self.log_output.appendPlainText(reason)
            self._set_status(reason)
            return

        if len(images) == 1:
            self.log_output.appendPlainText(f"拖入镜像：{images[0]}")
        else:
            self.log_output.appendPlainText(f"拖入 {len(images)} 个镜像，依次解析。")
        self._enqueue_items([(image, default_output_dir(image)) for image in images])
        # 新批次会清空日志，所以截断提示和被拒原因放在入队之后再写。
        for notice in notices:
            self.log_output.appendPlainText(notice)
        for reason in rejections:
            self.log_output.appendPlainText(reason)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        self.handle_drag_enter(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        self.handle_drag_move(event)

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.handle_drag_leave(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self.handle_drop(event)

    # ------------------------------------------------------------------ 路径收集
    def _collect_drop_targets(
        self, paths: list[Path]
    ) -> tuple[list[Path], list[str], list[str]]:
        """把拖入的路径展开成镜像列表；无法接受的路径给出显式原因。"""
        images: list[Path] = []
        rejections: list[str] = []
        notices: list[str] = []
        seen: set[str] = set()

        def add(image: Path) -> None:
            key = str(image).lower()
            if key not in seen:
                seen.add(key)
                images.append(image)

        for path in paths:
            if path.is_dir():
                try:
                    found, truncated = self._images_in_folder(path)
                except OSError as exc:
                    rejections.append(f"无法读取文件夹：{path}（{exc}）")
                    continue
                if truncated:
                    notices.append(
                        f"文件夹镜像超过 {FOLDER_IMAGE_LIMIT} 个，只取前 {FOLDER_IMAGE_LIMIT} 个：{path}"
                    )
                if not found:
                    rejections.append(f"文件夹中没有镜像文件：{path}")
                for image in found:
                    add(image)
            elif path.is_file():
                suffix = path.suffix.lower()
                if suffix in SUPPORTED_IMAGE_SUFFIXES:
                    add(path)
                else:
                    rejections.append(f"不支持的文件类型：{suffix or '（无扩展名）'}")
            else:
                rejections.append(f"路径不存在：{path}")
        return images, rejections, notices

    @staticmethod
    def _images_in_folder(folder: Path) -> tuple[list[Path], bool]:
        """有界地枚举文件夹里的镜像：返回 (镜像, 是否因为上限而截断)。"""

        def _raise(error: OSError) -> None:
            raise error

        found: list[Path] = []
        for root, dirs, files in os.walk(folder, onerror=_raise):
            dirs.sort(key=str.lower)
            for name in sorted(files, key=str.lower):
                candidate = Path(root) / name
                if candidate.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
                    continue
                if len(found) >= FOLDER_IMAGE_LIMIT:
                    return found, True
                found.append(candidate)
        return found, False

    # ------------------------------------------------------------------ 队列与进度
    def _enqueue_items(self, items: list[tuple[Path, Path]]) -> None:
        """放入待解析队列；空闲时立刻开始，忙碌时只排队。"""
        if not items:
            return
        if self._busy:
            self._queue.extend(items)
            self._batch_total += len(items)
            active_name = self._active[0].name if self._active else "?"
            self.log_output.appendPlainText(
                f"已排队 {len(items)} 个镜像，当前批次共 {self._batch_total} 个。"
            )
            self._set_status(
                f"正在解析 {self._batch_index}/{self._batch_total}：{active_name}"
                f"（已排队 {len(self._queue)} 个）"
            )
            return

        self._queue = list(items)
        self._batch_total = len(items)
        self._batch_index = 0
        self._batch_failures = []
        self.log_output.clear()
        self._start_next()

    def _start_next(self) -> None:
        if self._busy:
            return
        if not self._queue:
            self._finish_batch()
            return

        image_path, output_dir = self._queue.pop(0)
        self._batch_index += 1
        self._active = (image_path, output_dir)
        self.image_input.setText(str(image_path))
        self.output_input.setText(str(output_dir))

        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            reason = f"无法创建输出目录：{exc}"
            self._batch_failures.append((image_path, reason))
            self._active = None
            self.log_output.appendPlainText(f"{image_path.name} 解析失败：{reason}")
            self._start_next()
            return

        fsck_path = find_fsck_erofs()
        cygwin_path = find_cygwin_dll()
        if fsck_path is None or cygwin_path is None:
            reason = "缺少 fsck.erofs 或 cygwin.dll"
            self._batch_failures.append((image_path, reason))
            self._active = None
            self._queue.clear()
            self._batch_total = self._batch_index
            self._finish_batch()
            return

        self._set_status(
            f"正在解析 {self._batch_index}/{self._batch_total}：{image_path.name}"
        )
        self.log_output.appendPlainText(f"[{self._batch_index}/{self._batch_total}] {image_path}")
        self.extract_button.setEnabled(False)
        self._busy = True
        self.worker = ExtractWorker(fsck_path, image_path, output_dir)
        self.worker.log.connect(self.log_output.appendPlainText)
        self.worker.finished_with_code.connect(self._extract_finished)
        self.worker.start()

    def _extract_finished(self, exit_code: int) -> None:
        active = self._active
        self._busy = False
        self._active = None
        self.extract_button.setEnabled(True)
        self.log_output.appendPlainText(f"进程退出码：{exit_code}。")
        if active is not None:
            image_path = active[0]
            if exit_code == 0:
                self.log_output.appendPlainText(f"{image_path.name} 解析完成。")
            else:
                reason = f"fsck.erofs 退出码 {exit_code}"
                self._batch_failures.append((image_path, reason))
                self.log_output.appendPlainText(f"{image_path.name} 解析失败：{reason}")
        self._refresh_runtime_status()

        if self._queue:
            self._start_next()
        else:
            self._finish_batch()

    def _finish_batch(self) -> None:
        if self._batch_total <= 0:
            return
        total = self._batch_total
        done = self._batch_index
        if self._batch_failures:
            detail = "；".join(
                f"{path.name}（{reason}）" for path, reason in self._batch_failures
            )
            summary = f"解析结束：{done}/{total}，失败 {len(self._batch_failures)} 个：{detail}"
        else:
            summary = f"全部完成：{done}/{total}"
        self._set_status(summary)
        self.log_output.appendPlainText(summary)
        self._batch_total = 0
        self._batch_index = 0
        self._batch_failures = []
        self.extract_button.setEnabled(True)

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
            #dropOverlay { background: #eaf2fe; border: 2px dashed #2f80ed; border-radius: 8px;
                           color: #2f80ed; font-size: 15px; font-weight: 700; }
            QStatusBar { color: #2f4f6f; background: #eef2f7; }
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
