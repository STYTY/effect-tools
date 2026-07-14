import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "reminder"))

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


def test_reminders_can_be_managed_individually() -> None:
    first = Reminder(datetime(2026, 1, 1, 12, 30), "first", reminder_id="first")
    second = Reminder(datetime(2026, 1, 1, 13, 0), "second", reminder_id="second")

    updated = set_reminder_triggered([first, second], "first", True)

    assert updated[0].triggered is True
    assert updated[1] == second
    assert remove_reminder(updated, "first") == [second]


def test_reminders_round_trip_persistent_data() -> None:
    reminders = [
        Reminder(
            datetime(2026, 1, 1, 12, 30),
            "meeting",
            triggered=True,
            reminder_id="meeting-id",
        )
    ]

    assert reminders_from_data(reminders_to_data(reminders)) == reminders


def test_invalid_persistent_items_are_ignored() -> None:
    assert reminders_from_data({"not": "a list"}) == []
    assert reminders_from_data([{"content": "missing due date"}]) == []
