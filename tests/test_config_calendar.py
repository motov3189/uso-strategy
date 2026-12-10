"""Unit tests for config.py and calendar.py."""
from datetime import date, time
import pytest

from uso_strategy.calendar import (
    ET, is_nyse_trading_day, prev_week_last_trading_day,
    session_close_et, week_schedule,
)
from uso_strategy.config import DaemonConfig, Settings


def test_settings_roundtrip_and_validation(tmp_path):
    p = tmp_path / "settings.json"
    s = Settings(mode="paper", risk_fixed_usd=800, short_offset_pct=-1.0, long_offset_pct=-4.0)
    s.save(p)
    loaded = Settings.load(p)
    assert loaded.mode == "PAPER"
    assert loaded.risk_fixed_usd == 800.0
    assert (p.stat().st_mode & 0o777) == 0o600

    with pytest.raises(ValueError):
        Settings(mode="BOGUS").validate()
    with pytest.raises(ValueError):
        Settings(short_offset_pct=-4.0, long_offset_pct=-1.0).validate()
    with pytest.raises(ValueError):
        Settings(min_spread_width_usd=5.0, max_spread_width_usd=2.0).validate()


def test_daemon_config_generates_token(tmp_path):
    p = tmp_path / "daemon.json"
    cfg = DaemonConfig.load_or_create(p)
    assert len(cfg.token) == 48
    assert cfg.port == 8795
    again = DaemonConfig.load_or_create(p)
    assert again.token == cfg.token


def test_nyse_holidays_and_half_days():
    # Thanksgiving 2026: Thu Nov 26 (closed), Black Friday Nov 27 (13:00 ET close)
    assert not is_nyse_trading_day(date(2026, 11, 26))
    assert is_nyse_trading_day(date(2026, 11, 27))
    assert session_close_et(date(2026, 11, 27)).time() == time(13, 0)

    # Good Friday 2026: April 3 (Easter is April 5, 2026)
    assert not is_nyse_trading_day(date(2026, 4, 3))
    assert prev_week_last_trading_day(date(2026, 4, 8)) == date(2026, 4, 2)

    # Christmas Eve 2026: Thu Dec 24 (half-day 13:00 ET), Dec 25 closed
    assert session_close_et(date(2026, 12, 24)).time() == time(13, 0)
    assert not is_nyse_trading_day(date(2026, 12, 25))

    # Jimmy Carter National Day of Mourning 2025-01-09
    assert not is_nyse_trading_day(date(2025, 1, 9))


def test_week_schedule_regular_and_holiday_weeks():
    s = Settings()
    # Normal week: Dec 7-11, 2026
    sch = week_schedule(date(2026, 12, 9), s)
    assert sch.skip_reason is None
    assert sch.prev_fri_date == date(2026, 12, 4)
    assert sch.eval_dt_et.hour == 15 and sch.eval_dt_et.minute == 45
    assert sch.exit_dt_et.date() == date(2026, 12, 11)
    assert sch.exit_dt_et.hour == 15 and sch.exit_dt_et.minute == 35
    assert sch.target_expiry_date == date(2026, 12, 11)

    # Thanksgiving week: Thu closed -> skipped
    tg = week_schedule(date(2026, 11, 25), s)
    assert tg.skip_reason == "SKIPPED_HOLIDAY_THU"

    # Good Friday week: Fri closed -> skipped for spread when skip_friday_holiday_spread=True
    gf = week_schedule(date(2026, 4, 1), s)
    assert gf.skip_reason == "SKIPPED_HOLIDAY_FRI"

    # Long Call on Christmas Eve week (Thu Dec 24 half-day -> exit shifted to 12:45 ET!)
    s_call = Settings(strategy_type="long_call", expiry_choice="next_friday")
    xmas = week_schedule(date(2026, 12, 23), s_call)
    assert xmas.skip_reason is None
    assert xmas.exit_dt_et.date() == date(2026, 12, 24)
    assert xmas.exit_dt_et.hour == 12 and xmas.exit_dt_et.minute == 45
