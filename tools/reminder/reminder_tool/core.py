from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from uuid import uuid4


@dataclass(frozen=True)
class Reminder:
    due_at: datetime
    content: str
    triggered: bool = False
    reminder_id: str = field(default_factory=lambda: uuid4().hex)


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


def set_reminder_triggered(
    reminders: list[Reminder], reminder_id: str, triggered: bool
) -> list[Reminder]:
    return [
        replace(reminder, triggered=triggered)
        if reminder.reminder_id == reminder_id
        else reminder
        for reminder in reminders
    ]


def remove_reminder(reminders: list[Reminder], reminder_id: str) -> list[Reminder]:
    return [reminder for reminder in reminders if reminder.reminder_id != reminder_id]


def reminders_to_data(reminders: list[Reminder]) -> list[dict[str, object]]:
    return [
        {
            "id": reminder.reminder_id,
            "due_at": reminder.due_at.isoformat(),
            "content": reminder.content,
            "triggered": reminder.triggered,
        }
        for reminder in reminders
    ]


def reminders_from_data(data: object) -> list[Reminder]:
    if not isinstance(data, list):
        return []

    reminders: list[Reminder] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            due_at = datetime.fromisoformat(str(item["due_at"]))
            content = str(item["content"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not content:
            continue
        reminder_id = str(item.get("id") or uuid4().hex)
        reminders.append(
            Reminder(
                due_at=due_at,
                content=content,
                triggered=bool(item.get("triggered", False)),
                reminder_id=reminder_id,
            )
        )
    return reminders
