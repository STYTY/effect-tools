import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "reminder"))

from reminder_tool.core import Reminder, due_reminders, next_reminder, reminder_preview


def test_due_reminders_returns_only_untriggered_due_items() -> None:
    now = datetime(2026, 1, 1, 12, 0)
    due = Reminder(now - timedelta(minutes=1), "stand up")
    future = Reminder(now + timedelta(minutes=1), "drink water")
    done = Reminder(now - timedelta(minutes=2), "done", True)

    assert due_reminders([due, future, done], now) == [due]


def test_next_reminder_ignores_triggered_items() -> None:
    now = datetime(2026, 1, 1, 12, 0)
    soon = Reminder(now + timedelta(minutes=5), "soon")
    later = Reminder(now + timedelta(minutes=10), "later")
    done = Reminder(now + timedelta(minutes=1), "done", True)

    assert next_reminder([later, done, soon], now) == soon


def test_reminder_preview_formats_content() -> None:
    reminder = Reminder(datetime(2026, 1, 1, 12, 30), "meeting")

    assert reminder_preview(reminder) == "2026-01-01 12:30 - meeting"
    assert reminder_preview(None) == "No active reminder"
