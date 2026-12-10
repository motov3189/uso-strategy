"""NYSE trading calendar with holidays, half-days, and weekly USO schedule calculation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .config import Settings

ET = ZoneInfo("America/New_York")

# One-off unscheduled NYSE closures (national days of mourning, etc.)
SPECIAL_CLOSURES = {
    date(2025, 1, 9),   # National Day of Mourning for President Jimmy Carter
}


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed(d: date) -> date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    delta = (last.weekday() - weekday) % 7
    return last - timedelta(days=delta)


@lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[date]:
    """Return full-day NYSE market holidays for ``year``."""
    hols: set[date] = set()
    # New Year's Day (if Jan 1 of next year is Saturday, observed Dec 31 of this year is NOT closed by NYSE rule,
    # while Jan 1 Sunday -> Jan 2 Monday IS closed)
    jan1 = date(year, 1, 1)
    if jan1.weekday() == 6:
        hols.add(date(year, 1, 2))
    elif jan1.weekday() < 5:
        hols.add(jan1)
    # MLK Day: 3rd Monday in January
    hols.add(_nth_weekday(year, 1, 0, 3))
    # Washington's Birthday / Presidents' Day: 3rd Monday in February
    hols.add(_nth_weekday(year, 2, 0, 3))
    # Good Friday: 2 days before Easter Sunday
    hols.add(_easter_sunday(year) - timedelta(days=2))
    # Memorial Day: last Monday in May
    hols.add(_last_weekday(year, 5, 0))
    # Juneteenth (NYSE observed since 2022)
    if year >= 2022:
        hols.add(_observed(date(year, 6, 19)))
    # Independence Day
    hols.add(_observed(date(year, 7, 4)))
    # Labor Day: 1st Monday in September
    hols.add(_nth_weekday(year, 9, 0, 1))
    # Thanksgiving: 4th Thursday in November
    hols.add(_nth_weekday(year, 11, 3, 4))
    # Christmas Day
    hols.add(_observed(date(year, 12, 25)))
    # Special closures in this year
    for d in SPECIAL_CLOSURES:
        if d.year == year:
            hols.add(d)
    return frozenset(hols)


@lru_cache(maxsize=64)
def nyse_early_closes(year: int) -> frozenset[date]:
    """Return 13:00 ET early-close half-days for ``year``."""
    hols = nyse_holidays(year)
    half: set[date] = set()
    # Day before Independence Day (July 3 if weekday and not a holiday)
    jul3 = date(year, 7, 3)
    if jul3.weekday() < 5 and jul3 not in hols:
        half.add(jul3)
    # Day after Thanksgiving (Black Friday)
    black_fri = _nth_weekday(year, 11, 3, 4) + timedelta(days=1)
    if black_fri not in hols:
        half.add(black_fri)
    # Christmas Eve (Dec 24 if weekday and not a holiday)
    dec24 = date(year, 12, 24)
    if dec24.weekday() < 5 and dec24 not in hols:
        half.add(dec24)
    return frozenset(half)


def is_nyse_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def session_open_et(d: date) -> datetime | None:
    if not is_nyse_trading_day(d):
        return None
    return datetime.combine(d, time(9, 30), tzinfo=ET)


def session_close_et(d: date) -> datetime | None:
    if not is_nyse_trading_day(d):
        return None
    close_t = time(13, 0) if d in nyse_early_closes(d.year) else time(16, 0)
    return datetime.combine(d, close_t, tzinfo=ET)


def is_regular_market_open(now_et: datetime) -> bool:
    dt = now_et.astimezone(ET)
    op = session_open_et(dt.date())
    cl = session_close_et(dt.date())
    return op is not None and cl is not None and op <= dt < cl


def prev_week_last_trading_day(ref_date: date) -> date:
    """Return the last NYSE trading day of the ISO week strictly preceding ``ref_date``."""
    monday = ref_date - timedelta(days=ref_date.weekday())
    cursor = monday - timedelta(days=1)
    while not is_nyse_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


def week_friday(ref_date: date, offset_weeks: int = 0) -> date:
    monday = ref_date - timedelta(days=ref_date.weekday())
    return monday + timedelta(days=4 + 7 * offset_weeks)


@dataclass(frozen=True)
class WeekSchedule:
    iso_year: int
    iso_week: int
    prev_fri_date: date
    mon_date: date
    wed_date: date
    thu_date: date
    fri_date: date
    eval_dt_et: datetime | None
    wed_close_et: datetime | None
    exit_dt_et: datetime | None
    exit_session_close_et: datetime | None
    target_expiry_date: date
    skip_reason: str | None = None

    @property
    def week_key(self) -> str:
        return f"{self.iso_year}-W{self.iso_week:02d}"


def week_schedule(ref_date: date, settings: Settings) -> WeekSchedule:
    """Compute exact ET timestamps and expiry for the ISO week containing ``ref_date``."""
    monday = ref_date - timedelta(days=ref_date.weekday())
    wed = monday + timedelta(days=2)
    thu = monday + timedelta(days=3)
    fri = monday + timedelta(days=4)
    iso_year, iso_week, _ = wed.isocalendar()
    prev_fri = prev_week_last_trading_day(ref_date)

    wed_close = session_close_et(wed)
    thu_close = session_close_et(thu)
    fri_close = session_close_et(fri)

    # Target expiry date
    if settings.expiry_choice == "next_friday":
        target_exp = week_friday(ref_date, offset_weeks=1)
        if not is_nyse_trading_day(target_exp):
            # Good Friday next week -> Thursday expiry
            target_exp = target_exp - timedelta(days=1)
    else:
        target_exp = fri
        if not is_nyse_trading_day(target_exp):
            target_exp = thu

    skip_reason: str | None = None
    if wed_close is None:
        skip_reason = "SKIPPED_HOLIDAY_WED"
    elif thu_close is None:
        skip_reason = "SKIPPED_HOLIDAY_THU"
    elif (settings.strategy_type == "bull_put_spread"
          and fri_close is None
          and settings.skip_friday_holiday_spread):
        skip_reason = "SKIPPED_HOLIDAY_FRI"

    eval_dt = (
        wed_close - timedelta(minutes=settings.eval_minutes_before_close)
        if wed_close is not None else None
    )

    if settings.strategy_type == "long_call":
        exit_close = thu_close
        exit_dt = (
            exit_close - timedelta(minutes=settings.call_exit_minutes_before_close)
            if exit_close is not None else None
        )
    else:
        exit_close = fri_close if fri_close is not None else thu_close
        exit_dt = (
            exit_close - timedelta(minutes=settings.spread_exit_minutes_before_close)
            if exit_close is not None else None
        )

    return WeekSchedule(
        iso_year=iso_year,
        iso_week=iso_week,
        prev_fri_date=prev_fri,
        mon_date=monday,
        wed_date=wed,
        thu_date=thu,
        fri_date=fri,
        eval_dt_et=eval_dt,
        wed_close_et=wed_close,
        exit_dt_et=exit_dt,
        exit_session_close_et=exit_close,
        target_expiry_date=target_exp,
        skip_reason=skip_reason,
    )


def s1_thu_makeup_window(sched: WeekSchedule) -> tuple[datetime | None, datetime | None]:
    """Return Strategy 1 Thursday morning makeup window (09:40~10:00 ET) if Thursday is open."""
    if sched.skip_reason is not None:
        return None, None
    thu_close = session_close_et(sched.thu_date)
    if thu_close is None:
        return None, None
    start = datetime.combine(sched.thu_date, time(9, 40), tzinfo=ET)
    end = datetime.combine(sched.thu_date, time(10, 0), tzinfo=ET)
    return start, end


def futures_week_schedule(ref_date: date, settings: Settings) -> WeekSchedule:
    """Compute exact ET schedule for Strategy 2 (Crude Oil Futures /MCL or /CL)."""
    monday = ref_date - timedelta(days=ref_date.weekday())
    wed = monday + timedelta(days=2)
    thu = monday + timedelta(days=3)
    fri = monday + timedelta(days=4)
    iso_year, iso_week, _ = wed.isocalendar()
    prev_fri = prev_week_last_trading_day(ref_date)

    wed_close = session_close_et(wed)
    thu_close = session_close_et(thu)
    fri_close = session_close_et(fri)

    skip_reason: str | None = None
    if wed_close is None:
        skip_reason = "SKIPPED_HOLIDAY_WED"
    elif thu_close is None:
        skip_reason = "SKIPPED_HOLIDAY_THU"

    # Entry window aligned with Tradovate margin schedule (Intraday: 18:00 ET -> 16:45 ET next day):
    # - wed_globex: Wed 18:05~18:20 ET (new Thu CME session; avoids 16:45~18:00 ET overnight margin!)
    # - thu_open:   Thu 09:30~10:00 ET (intraday margin only; US cash session)
    # - wed_close:  Wed 15:55~16:10 ET (crosses 16:45~18:00 ET -> requires full overnight margin!)
    if settings.s2_entry_timing == "wed_globex":
        eval_dt = datetime.combine(wed, time(18, 5), tzinfo=ET) if wed_close is not None else None
        entry_end = datetime.combine(wed, time(18, 20), tzinfo=ET) if wed_close is not None else None
    elif settings.s2_entry_timing == "thu_open":
        eval_dt = datetime.combine(thu, time(9, 30), tzinfo=ET) if thu_close is not None else None
        entry_end = datetime.combine(thu, time(10, 0), tzinfo=ET) if thu_close is not None else None
    else:
        eval_dt = (wed_close - timedelta(minutes=5)) if wed_close is not None else None
        entry_end = (wed_close + timedelta(minutes=10)) if wed_close is not None else None

    # Exit window: thu_close (Thu 17:00 - N min, half-day 13:00 - N min) or fri_close
    if settings.s2_exit_timing == "fri_close" and fri_close is not None:
        base_close = datetime.combine(fri, time(13, 0) if fri in nyse_early_closes(fri.year) else time(17, 0), tzinfo=ET)
    elif thu_close is not None:
        base_close = datetime.combine(thu, time(13, 0) if thu in nyse_early_closes(thu.year) else time(17, 0), tzinfo=ET)
    else:
        base_close = None

    exit_dt = (
        base_close - timedelta(minutes=settings.s2_exit_minutes_before_1700)
        if base_close is not None else None
    )

    return WeekSchedule(
        iso_year=iso_year,
        iso_week=iso_week,
        prev_fri_date=prev_fri,
        mon_date=monday,
        wed_date=wed,
        thu_date=thu,
        fri_date=fri,
        eval_dt_et=eval_dt,
        wed_close_et=entry_end,
        exit_dt_et=exit_dt,
        exit_session_close_et=base_close,
        target_expiry_date=thu,
        skip_reason=skip_reason,
    )
