import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "reminder"))

from reminder_tool.core import Reminder
from reminder_tool.main import ReminderWindow


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_window_manages_and_persists_reminders_individually(tmp_path: Path) -> None:
    _app()
    storage_path = tmp_path / "reminders.json"
    first = Reminder(
        datetime.now() + timedelta(minutes=5), "first", reminder_id="first"
    )
    second = Reminder(
        datetime.now() + timedelta(minutes=10), "second", reminder_id="second"
    )
    window = ReminderWindow(storage_path)
    window.hotkey_timer.stop()
    window.check_timer.stop()
    window.reminders = [first, second]
    window._save_reminders()
    window._refresh_list()

    window.reminder_list.setCurrentRow(0)
    window._set_selected_triggered(True)

    assert window.reminders[0].triggered is True
    assert window.reminders[1].triggered is False

    window.reminder_list.setCurrentRow(1)
    window._delete_selected_reminder()

    restored = ReminderWindow(storage_path)
    restored.hotkey_timer.stop()
    restored.check_timer.stop()
    assert [(item.reminder_id, item.triggered) for item in restored.reminders] == [
        ("first", True)
    ]

    restored._quit_application()
    window._quit_application()


def test_exit_action_stops_the_tray_application(tmp_path: Path) -> None:
    _app()
    window = ReminderWindow(tmp_path / "reminders.json")
    window.hotkey_timer.stop()
    window.check_timer.stop()

    window._quit_application()

    assert window.quitting is True
    assert window.tray.isVisible() is False


def test_closing_window_exits_instead_of_hiding(tmp_path: Path) -> None:
    _app()
    window = ReminderWindow(tmp_path / "reminders.json")
    window.hotkey_timer.stop()
    window.check_timer.stop()

    window.close()

    assert window.quitting is True
    assert window.isVisible() is False
