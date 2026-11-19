"""Day grid: one row per hospital day with hospital-only care, times, sources and a strength rating."""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from datetime import date, datetime

from pydantic import BaseModel, Field

from advisor_prep.config import care_items
from advisor_prep.models import Category, Direction, Encounter, Fact, Strength
from advisor_prep.timeline import day_date, fmt_time, hospital_day, last_day, midnights_passed


class GridLine(BaseModel):
    text: str  # "Furosemide 40 mg IV (BID) — 08:00, 20:00"
    fact_ids: list[str]


class GridItem(BaseModel):
    loc_link: str
    label: str
    strength: Strength
    direction: Direction
    lines: list[GridLine]
    challenge: str | None = None
    note: str | None = None


class DayRow(BaseModel):
    day: int
    date: date
    midnights: int
    rating: str  # strong / moderate / weak / discharge (discharge day without hospital-only care)
    inpatient: list[GridItem] = Field(default_factory=list)  # strong + depends
    weak: list[GridItem] = Field(default_factory=list)
    lower: list[GridItem] = Field(default_factory=list)
    markers: list[str] = Field(default_factory=list)
    challenge: str | None = None
    fact_ids: list[str] = Field(default_factory=list)


class Grid(BaseModel):
    rows: list[DayRow]
    discharge_day: int | None = None
    admit_order_day: int | None = None

    def row(self, day: int) -> DayRow | None:
        return next((r for r in self.rows if r.day == day), None)

    @property
    def days(self) -> set[int]:
        return {r.day for r in self.rows}


_RANK = {Strength.STRONG: 3, Strength.DEPENDS: 2, Strength.WEAK: 1, Strength.NONE: 0}


def _lines(facts: list[Fact]) -> list[GridLine]:
    """Collapse repeated statements (e.g. two doses of the same drug) into one line with times."""
    groups: OrderedDict[str, list[Fact]] = OrderedDict()
    for f in sorted(facts, key=lambda x: x.datetime):
        groups.setdefault(f.statement.lower(), []).append(f)
    out = []
    for fs in groups.values():
        times = [fmt_time(f.datetime) for f in fs]
        if len(times) > 4:
            when = f"{times[0]} to {times[-1]} ({len(times)} entries)"
        else:
            when = ", ".join(dict.fromkeys(times))
        out.append(GridLine(text=f"{fs[0].statement} — {when}", fact_ids=[f.fact_id for f in fs]))
    return out


def _item_order() -> dict[str, int]:
    return {it["id"]: i for i, it in enumerate(care_items())}


def _items(facts: list[Fact]) -> list[GridItem]:
    """Group a day's facts by care-list item: strongest first, then in the care list's own order."""
    order = _item_order()
    by_item: OrderedDict[str, list[Fact]] = OrderedDict()
    for f in sorted(facts, key=lambda x: (-_RANK[x.strength], order.get(x.loc_link or "", 999), x.datetime)):
        by_item.setdefault(f.loc_link or "other", []).append(f)
    items = []
    for link, fs in by_item.items():
        best = max(fs, key=lambda x: _RANK[x.strength])
        items.append(
            GridItem(
                loc_link=link,
                label=best.loc_label or link,
                strength=best.strength,
                direction=best.direction,
                lines=_lines(fs),
                challenge=best.challenge,
                note=best.note,
            )
        )
    return items


def build_grid(facts: list[Fact], enc: Encounter, now: datetime | None = None) -> Grid:
    n = last_day(enc, now)
    by_day: dict[int, list[Fact]] = defaultdict(list)
    for f in facts:
        by_day[f.hospital_day].append(f)
    rows = []
    for d in range(1, n + 1):
        fs = by_day.get(d, [])
        inpatient = [
            f for f in fs if f.direction == Direction.INPATIENT and f.strength in (Strength.STRONG, Strength.DEPENDS)
        ]
        weak = [f for f in fs if f.direction == Direction.INPATIENT and f.strength == Strength.WEAK]
        lower = [f for f in fs if f.direction == Direction.LOWER]
        if any(f.strength == Strength.STRONG for f in inpatient):
            rating = "strong"
        elif inpatient:
            rating = "moderate"
        else:
            rating = "weak"
        markers = []
        for f in fs:
            if f.category == Category.ENCOUNTER:
                ev = f.exact_value.get("event")
                label = {
                    "arrival": "Arrival",
                    "admit_order": f"{f.exact_value.get('status', 'Admission')} order".capitalize(),
                    "discharge": "Discharge",
                }.get(str(ev), str(ev))
                markers.append(f"{label} {fmt_time(f.datetime)}")
        is_discharge_day = enc.discharge is not None and d == n
        challenge = None
        if is_discharge_day and rating != "strong":
            rating = "discharge"
        elif rating != "strong":
            generic = f"What was being done on day {d} that required hospital care?"
            pool = inpatient if rating == "moderate" else weak
            specific = next((f.challenge for f in pool if f.challenge), None)
            challenge = f"{generic} {specific}" if specific else generic
        rows.append(
            DayRow(
                day=d,
                date=day_date(d, enc.arrival),
                midnights=midnights_passed(
                    datetime.combine(day_date(d, enc.arrival), datetime.min.time()), enc.arrival
                ),
                rating=rating,
                inpatient=_items(inpatient),
                weak=_items(weak),
                lower=_items(lower),
                markers=markers,
                challenge=challenge,
                fact_ids=[f.fact_id for f in fs],
            )
        )
    return Grid(
        rows=rows,
        discharge_day=hospital_day(enc.discharge, enc.arrival) if enc.discharge else None,
        admit_order_day=hospital_day(enc.admit_order_time, enc.arrival) if enc.admit_order_time else None,
    )
