"""Durations and working calendars. Times are naive UTC, as stored.

``30m``, ``4h`` and ``2d`` are clock time. ``4wh`` is working hours and ``2wd``
working days, counted in the workflow's calendar.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT = {"timezone": "UTC", "workdays": DAYS[:5], "start": "09:00", "end": "17:00", "holidays": []}
_PATTERN = re.compile(r"^\s*(\d{1,4})\s*(m|h|d|wh|wd)\s*$")


def parse_duration(text: str) -> tuple[int, str]:
    match = _PATTERN.match(str(text))
    if not match or not int(match.group(1)):
        raise ValueError(f"Not a duration: {text!r} (use 30m, 4h, 2d, 4wh or 2wd)")
    return int(match.group(1)), match.group(2)


class Calendar:
    def __init__(self, settings: dict | None = None):
        if settings is not None and not isinstance(settings, dict):
            raise ValueError("'calendar' must be a mapping")
        unknown = set(settings or {}) - set(DEFAULT)
        if unknown:
            raise ValueError(f"Unknown calendar settings: {sorted(unknown)}")
        values = {**DEFAULT, **(settings or {})}
        try:
            self.zone = ZoneInfo(values["timezone"])
        except (ZoneInfoNotFoundError, ValueError, TypeError) as e:
            raise ValueError(f"Unknown timezone: {values['timezone']!r}") from e
        self.workdays = {DAYS.index(str(d).lower()[:3]) for d in values["workdays"]}
        self.start = time.fromisoformat(str(values["start"]))
        self.end = time.fromisoformat(str(values["end"]))
        if self.start.tzinfo or self.end.tzinfo:
            raise ValueError("Calendar times take no offset; set 'timezone' instead")
        self.holidays = {date.fromisoformat(str(d)) for d in values["holidays"] or []}
        if not self.workdays or self.start >= self.end:
            raise ValueError("The calendar has no working time")

    def is_workday(self, day: date) -> bool:
        return day.weekday() in self.workdays and day not in self.holidays

    def add(self, moment: datetime, duration: str) -> datetime:
        amount, unit = parse_duration(duration)
        if unit in ("m", "h", "d"):
            key = {"m": "minutes", "h": "hours", "d": "days"}[unit]
            return moment + timedelta(**{key: amount})
        local = moment.replace(tzinfo=timezone.utc).astimezone(self.zone).replace(tzinfo=None)
        result = self._add_days(local, amount) if unit == "wd" else self._add_hours(local, amount)
        return result.replace(tzinfo=self.zone).astimezone(timezone.utc).replace(tzinfo=None)

    def _window(self, day: date) -> tuple[datetime, datetime]:
        return datetime.combine(day, self.start), datetime.combine(day, self.end)

    def _next_working(self, moment: datetime) -> datetime:
        """``moment``, or the start of the next working period."""
        day = moment.date()
        for _ in range(3660):
            start, end = self._window(day)
            if self.is_workday(day) and moment < end:
                return max(moment, start)
            day += timedelta(days=1)
            moment = datetime.combine(day, time.min)
        raise ValueError("The calendar has no working day in ten years")

    def _add_days(self, moment: datetime, days: int) -> datetime:
        moment = self._next_working(moment)
        day = moment.date()
        while days:
            day += timedelta(days=1)
            if self.is_workday(day):
                days -= 1
        return datetime.combine(day, moment.time())

    def _add_hours(self, moment: datetime, hours: int) -> datetime:
        left = timedelta(hours=hours)
        while True:
            moment = self._next_working(moment)
            end = self._window(moment.date())[1]
            if moment + left <= end:
                return moment + left
            left -= end - moment
            moment = end
