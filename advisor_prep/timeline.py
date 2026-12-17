"""Hospital day and midnight arithmetic. Arrival date = Day 1 (spec section 6, step 3)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from advisor_prep.models import Encounter


def hospital_day(when: datetime, arrival: datetime) -> int:
    return (when.date() - arrival.date()).days + 1


def midnights_passed(when: datetime, arrival: datetime) -> int:
    return max(0, (when.date() - arrival.date()).days)


def day_date(day: int, arrival: datetime) -> date:
    return arrival.date() + timedelta(days=day - 1)


def last_day(enc: Encounter, now: datetime | None = None) -> int:
    end = enc.discharge or now or datetime.now()
    return max(1, hospital_day(end, enc.arrival))


def reference_time(enc: Encounter, now: datetime | None = None) -> datetime:
    """The moment the brief describes: discharge if discharged, else now."""
    return enc.discharge or now or datetime.now()


def fmt_date(d: date | datetime) -> str:
    return f"{d.month}/{d.day}"


def fmt_dt(d: datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M")


def fmt_time(d: datetime) -> str:
    return d.strftime("%H:%M")
