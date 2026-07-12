from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Reminder:
    due_at: datetime
    content: str
    triggered: bool = False


def reminder_preview(reminder: Reminder | None) -> str:
    if reminder is None:
        return "No active reminder"
    due = reminder.due_at.strftime("%Y-%m-%d %H:%M")
    return f"{due} - {reminder.content}"


def due_reminders(reminders: list[Reminder], now: datetime) -> list[Reminder]:
    return [reminder for reminder in reminders if not reminder.triggered and reminder.due_at <= now]


def next_reminder(reminders: list[Reminder], now: datetime) -> Reminder | None:
    upcoming = [reminder for reminder in reminders if not reminder.triggered and reminder.due_at > now]
    return min(upcoming, key=lambda item: item.due_at, default=None)
