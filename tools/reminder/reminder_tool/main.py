from __future__ import annotations

import ctypes
import json
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDateTime, QStandardPaths, QTimer, Qt
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDateTimeEdit,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from reminder_tool.core import (
    Reminder,
    due_reminders,
    next_reminder,
    reminder_preview,
    reminders_from_data,
    reminders_to_data,
    remove_reminder,
    set_reminder_triggered,
)
from reminder_tool.icons import asset_icon
from reminder_tool.notices import show_about


VK_CONTROL = 0x11

#: 窗口标题与「关于」对话框里显示的程序名。
APP_NAME = "提醒工具"
#: assets/icons 里对应的图标文件名（不含扩展名）。
APP_ICON = "reminder-tool"


class ReminderWindow(QMainWindow):
    def __init__(self, storage_path: Path | None = None) -> None:
        super().__init__()
        self.storage_path = storage_path or self._default_storage_path()
        self.reminders = self._load_reminders()
        self.active_alerts: list[Reminder] = []
        self.flash_on = False
        self.ctrl_down = False
        self.last_ctrl_press_ms = 0.0
        self.quitting = False

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(asset_icon(APP_ICON))
        self.setMinimumSize(640, 460)
        self.normal_icon = self._make_icon("#2f80ed")
        self.alert_icon = self._make_icon("#f59e0b")

        self._build_ui()
        self._build_tray()
        self._apply_theme()

        self.check_timer = QTimer(self)
        self.check_timer.timeout.connect(self._check_reminders)
        self.check_timer.start(1000)

        self.flash_timer = QTimer(self)
        self.flash_timer.timeout.connect(self._flash_tray)

        self.hotkey_timer = QTimer(self)
        self.hotkey_timer.timeout.connect(self._check_double_ctrl)
        self.hotkey_timer.start(60)

        self._refresh_list()
        self._refresh_tray_tooltip()

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)

        title = QLabel("提醒工具")
        title.setObjectName("title")
        subtitle = QLabel("使用「隐藏到托盘」可在后台继续提醒；关闭窗口则直接退出。")
        subtitle.setObjectName("subtitle")

        self.time_input = QDateTimeEdit()
        self.time_input.setCalendarPopup(True)
        self.time_input.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.time_input.setDateTime(QDateTime.currentDateTime().addSecs(300))

        self.content_input = QLineEdit()
        self.content_input.setPlaceholderText("提醒内容")

        add_button = QPushButton("添加提醒")
        add_button.setObjectName("primaryButton")
        add_button.clicked.connect(self._add_reminder)

        stop_button = QPushButton("停止闪烁")
        stop_button.clicked.connect(self._stop_alerting)

        done_button = QPushButton("标记完成")
        done_button.clicked.connect(lambda: self._set_selected_triggered(True))

        reopen_button = QPushButton("重新启用")
        reopen_button.clicked.connect(lambda: self._set_selected_triggered(False))

        delete_button = QPushButton("删除")
        delete_button.setObjectName("dangerButton")
        delete_button.clicked.connect(self._delete_selected_reminder)

        hide_button = QPushButton("隐藏到托盘")
        hide_button.clicked.connect(self.hide)

        exit_button = QPushButton("退出")
        exit_button.clicked.connect(self._quit_application)

        about_button = QPushButton("关于")
        about_button.clicked.connect(self._show_about)

        form_row = QHBoxLayout()
        form_row.addWidget(self.time_input)
        form_row.addWidget(self.content_input, 1)
        form_row.addWidget(add_button)

        action_row = QHBoxLayout()
        action_row.addWidget(done_button)
        action_row.addWidget(reopen_button)
        action_row.addWidget(delete_button)
        action_row.addStretch()
        action_row.addWidget(stop_button)
        action_row.addWidget(hide_button)
        action_row.addWidget(exit_button)
        action_row.addWidget(about_button)

        self.reminder_list = QListWidget()

        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addLayout(form_row)
        layout.addWidget(self.reminder_list, 1)
        layout.addLayout(action_row)
        self.setCentralWidget(root)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.normal_icon, self)
        self.tray.setToolTip("暂无提醒")
        self.tray.activated.connect(self._tray_activated)

        tray_menu = QMenu(self)
        show_action = QAction("显示提醒工具", self)
        show_action.triggered.connect(self._wake)
        stop_action = QAction("停止闪烁", self)
        stop_action.triggered.connect(self._stop_alerting)
        quit_action = QAction("退出", self)
        quit_action.triggered.connect(self._quit_application)
        tray_menu.addAction(show_action)
        tray_menu.addAction(stop_action)
        tray_menu.addSeparator()
        tray_menu.addAction(quit_action)
        self.tray.setContextMenu(tray_menu)
        self.tray.show()

    def _show_about(self) -> None:
        show_about(self, APP_NAME, APP_ICON)

    def _add_reminder(self) -> None:
        content = self.content_input.text().strip()
        if not content:
            return

        self.reminders.append(
            Reminder(
                due_at=self.time_input.dateTime().toPython(),
                content=content,
            )
        )
        self.content_input.clear()
        self._save_reminders()
        self._refresh_list()
        self._refresh_tray_tooltip()

    def _check_reminders(self) -> None:
        due = due_reminders(self.reminders, datetime.now())
        if not due:
            return

        for reminder in due:
            self.reminders = set_reminder_triggered(
                self.reminders, reminder.reminder_id, True
            )
            triggered = next(
                item
                for item in self.reminders
                if item.reminder_id == reminder.reminder_id
            )
            self.active_alerts.append(triggered)

        self._save_reminders()
        self._start_alerting()
        self._refresh_list()
        self._refresh_tray_tooltip()

    def _start_alerting(self) -> None:
        if not self.flash_timer.isActive():
            self.flash_timer.start(450)

    def _stop_alerting(self) -> None:
        self.active_alerts.clear()
        self.flash_timer.stop()
        self.tray.setIcon(self.normal_icon)
        self._refresh_tray_tooltip()

    def _flash_tray(self) -> None:
        self.flash_on = not self.flash_on
        self.tray.setIcon(self.alert_icon if self.flash_on else self.normal_icon)

    def _refresh_list(self) -> None:
        self.reminder_list.clear()
        for reminder in sorted(self.reminders, key=lambda item: item.due_at):
            prefix = "已完成" if reminder.triggered else "待提醒"
            item = QListWidgetItem(f"{prefix} | {reminder_preview(reminder)}")
            item.setData(Qt.ItemDataRole.UserRole, reminder.reminder_id)
            self.reminder_list.addItem(item)

    def _selected_reminder_id(self) -> str | None:
        item = self.reminder_list.currentItem()
        if item is None:
            return None
        reminder_id = item.data(Qt.ItemDataRole.UserRole)
        return str(reminder_id) if reminder_id else None

    def _set_selected_triggered(self, triggered: bool) -> None:
        reminder_id = self._selected_reminder_id()
        if reminder_id is None:
            return
        self.reminders = set_reminder_triggered(
            self.reminders, reminder_id, triggered
        )
        self.active_alerts = [
            reminder
            for reminder in self.active_alerts
            if reminder.reminder_id != reminder_id
        ]
        self._finish_alerting_if_idle()
        self._save_reminders()
        self._refresh_list()
        self._refresh_tray_tooltip()

    def _delete_selected_reminder(self) -> None:
        reminder_id = self._selected_reminder_id()
        if reminder_id is None:
            return
        self.reminders = remove_reminder(self.reminders, reminder_id)
        self.active_alerts = remove_reminder(self.active_alerts, reminder_id)
        self._finish_alerting_if_idle()
        self._save_reminders()
        self._refresh_list()
        self._refresh_tray_tooltip()

    def _finish_alerting_if_idle(self) -> None:
        if not self.active_alerts:
            self.flash_timer.stop()
            self.tray.setIcon(self.normal_icon)

    def _refresh_tray_tooltip(self) -> None:
        if self.active_alerts:
            self.tray.setToolTip("提醒到期：" + self.active_alerts[-1].content)
            return
        self.tray.setToolTip(reminder_preview(next_reminder(self.reminders, datetime.now())))

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in {
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        }:
            self._wake()

    def _check_double_ctrl(self) -> None:
        pressed = bool(ctypes.windll.user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
        if pressed and not self.ctrl_down:
            now_ms = datetime.now().timestamp() * 1000
            if now_ms - self.last_ctrl_press_ms <= 420:
                self._wake()
            self.last_ctrl_press_ms = now_ms
        self.ctrl_down = pressed

    def _wake(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_application(self) -> None:
        self.quitting = True
        self._save_reminders()
        self.tray.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    @staticmethod
    def _default_storage_path() -> Path:
        data_dir = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppDataLocation
        )
        return Path(data_dir) / "reminders.json"

    def _load_reminders(self) -> list[Reminder]:
        if not self.storage_path.exists():
            return []
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        return reminders_from_data(data)

    def _save_reminders(self) -> None:
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = self.storage_path.with_suffix(".tmp")
            temporary_path.write_text(
                json.dumps(reminders_to_data(self.reminders), indent=2),
                encoding="utf-8",
            )
            temporary_path.replace(self.storage_path)
        except OSError:
            return

    def closeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        if not self.quitting:
            self._quit_application()
        event.accept()

    def _make_icon(self, color: str) -> QIcon:
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setBrush(QColor(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(10, 10, 44, 44, 10, 10)
        painter.end()
        return QIcon(pixmap)

    def _apply_theme(self) -> None:
        QApplication.instance().setFont(QFont("Microsoft YaHei UI", 10))
        self.setStyleSheet(
            """
            QMainWindow { background: #f4f6f8; }
            #title { color: #1f2328; font-size: 24px; font-weight: 700; }
            #subtitle { color: #5d6778; }
            QDateTimeEdit, QLineEdit, QListWidget {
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
            #dangerButton {
                color: #b42318;
                border: 1px solid #f0b4ad;
            }
            """
        )


def main() -> int:
    app = QApplication(sys.argv)
    app.setOrganizationName("STYTY")
    app.setApplicationName("effect-tools-reminder")
    app.setWindowIcon(asset_icon(APP_ICON))
    app.setQuitOnLastWindowClosed(False)
    window = ReminderWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
