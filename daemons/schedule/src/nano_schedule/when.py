"""When a task runs next: cron expressions, intervals and single times, in local time."""

from __future__ import annotations

from datetime import datetime, timedelta

from nano_daemon import InvalidInput

_NAMES = {n: i for names, first in (("jan feb mar apr may jun jul aug sep oct nov dec", 1),
                                    ("sun mon tue wed thu fri sat", 0)) for i, n in enumerate(names.split(), first)}
_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
_ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *"}


def _field(text: str, name: str, low: int, high: int) -> set[int]:
    def number(s: str) -> int:
        n = _NAMES.get(s.lower(), int(s) if s.isdigit() else -1)
        if not low <= n <= high:
            raise InvalidInput(f"cron: {s!r} is not a valid {name} ({low}-{high})")
        return n

    out: set[int] = set()
    for part in text.split(","):
        span, _, step = part.partition("/")
        if step and not (step.isdigit() and int(step)):
            raise InvalidInput(f"cron: bad step in {part!r}")
        if span == "*":
            first, last = low, high
        elif "-" in span:
            first, last = (number(x) for x in span.split("-", 1))
        else:
            first = number(span)
            last = high if step else first
        if first > last:
            raise InvalidInput(f"cron: {part!r} runs backwards")
        out.update(range(first, last + 1, int(step or 1)))
    return out


class Cron:
    """Five fields: minute hour day month weekday (0 or 7 = Sunday, or names)."""

    def __init__(self, expression: str) -> None:
        fields = _ALIASES.get(expression.strip().lower(), expression).split()
        if len(fields) != 5:
            raise InvalidInput(f"cron: expected 'minute hour day month weekday', got {expression!r}")
        self.minute, self.hour, self.day, self.month, weekday = (
            _field(f, *spec) for f, spec in zip(fields, _FIELDS, strict=True))
        self.weekday = {d % 7 for d in weekday}
        self.any_day, self.any_weekday = fields[2].startswith("*"), fields[4].startswith("*")

    def _on(self, day: datetime) -> bool:
        if day.month not in self.month:
            return False
        in_month, in_week = day.day in self.day, day.isoweekday() % 7 in self.weekday
        if self.any_day or self.any_weekday:
            return in_month and in_week
        return in_month or in_week  # as cron does when both are given

    def next(self, after: datetime) -> datetime:
        """First matching minute later than ``after`` (naive local time)."""
        start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        day = start.replace(hour=0, minute=0)
        for _ in range(366 * 5):  # 29 February is at most eight years away; past five it is a mistake
            if self._on(day):
                for h in sorted(self.hour):
                    for m in sorted(self.minute):
                        t = day.replace(hour=h, minute=m)
                        if t >= start:
                            return t
            day += timedelta(days=1)
        raise InvalidInput("cron: this never happens")


def parse_at(text: str) -> float:
    try:
        t = datetime.fromisoformat(text.strip())
    except ValueError as e:
        raise InvalidInput(f"at: {text!r} is not a date and time like 2027-01-31 08:30") from e
    return t.timestamp()  # without an offset: local time


def next_run(when: dict, after: float) -> float | None:
    """The next time in ``when`` later than ``after``; None when there is none."""
    if when.get("cron"):
        return Cron(when["cron"]).next(datetime.fromtimestamp(after)).timestamp()
    if when.get("every_minutes"):
        return after + when["every_minutes"] * 60
    at = parse_at(when["at"])
    return at if at > after else None
