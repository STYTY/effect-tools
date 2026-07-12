from __future__ import annotations

import ctypes
import sys
from datetime import datetime

from PySide6.QtCore import QDateTime, QTimer, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDateTimeEdit,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from reminder_tool.core import Reminder, due_reminders, next_reminder, reminder_preview


VK_CONTROL = 0x11


class ReminderWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.reminders: list[Reminder] = []
        self.active_alerts: list[Reminder] = []
        self.flash_on = False
        self.ctrl_down = False
        self.last_ctrl_press_ms = 0.0

        self.setWindowTitle("Reminder Tool")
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

        title = QLabel("Reminder Tool")
        title.setObjectName("title")
        subtitle = QLabel("Quiet reminders live in the tray. Double-tap Ctrl to wake this window.")
        subtitle.setObjectName("subtitle")

        self.time_input = QDateTimeEdit()
        self.time_input.setCalendarPopup(True)
        self.time_input.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.time_input.setDateTime(QDateTime.currentDateTime().addSecs(300))

        self.content_input = QLineEdit()
        self.content_input.setPlaceholderText("Reminder content")

        add_button = QPushButton("Add Reminder")
        add_button.setObjectName("primaryButton")
        add_button.clicked.connect(self._add_reminder)

        stop_button = QPushButton("Stop Flash")
        stop_button.clicked.connect(self._stop_alerting)

        hide_button = QPushButton("Hide to Tray")
        hide_button.clicked.connect(self.hide)

        form_row = QHBoxLayout()
        form_row.addWidget(self.time_input)
        form_row.addWidget(self.content_input, 1)
        form_row.addWidget(add_button)

        action_row = QHBoxLayout()
        action_row.addStretch()
        action_row.addWidget(stop_button)
        action_row.addWidget(hide_button)

        self.reminder_list = QListWidget()

        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addLayout(form_row)
        layout.addWidget(self.reminder_list, 1)
        layout.addLayout(action_row)
        self.setCentralWidget(root)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.normal_icon, self)
        self.tray.setToolTip("No active reminder")
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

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
        self._refresh_list()
        self._refresh_tray_tooltip()

    def _check_reminders(self) -> None:
        due = due_reminders(self.reminders, datetime.now())
        if not due:
            return

        for reminder in due:
            index = self.reminders.index(reminder)
            triggered = Reminder(reminder.due_at, reminder.content, True)
            self.reminders[index] = triggered
            self.active_alerts.append(triggered)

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
            prefix = "Done" if reminder.triggered else "Next"
            self.reminder_list.addItem(QListWidgetItem(f"{prefix} | {reminder_preview(reminder)}"))

    def _refresh_tray_tooltip(self) -> None:
        if self.active_alerts:
            self.tray.setToolTip("Reminder due: " + self.active_alerts[-1].content)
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

    def closeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        event.ignore()
        self.hide()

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
            """
        )


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    window = ReminderWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
