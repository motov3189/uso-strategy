"""Unit tests for pure strategy engine & backtester."""
from datetime import date, datetime
from pathlib import Path
import pytest

from uso_strategy.calendar import ET
from uso_strategy.config import Settings
from uso_strategy.engine import (
    DailyBar, compute_sizing, evaluate_exit, evaluate_signal,
    load_daily_bars_csv, run_backtest, select_contracts,
)


def _mock_put_chain(exp="2026-12-11:2", rows=None):
    if rows is None:
        rows = [
            (131.0, 0.20, 0.24, -0.09, 500),
            (132.0, 0.34, 0.38, -0.14, 600),
            (134.0, 0.66, 0.72, -0.24, 800),
            (135.0, 0.91, 0.98, -0.31, 400),
            (136.0, 1.24, 1.32, -0.39, 700),
            (137.0, 1.66, 1.76, -0.48, 500),
        ]
    exp_date = exp.split(":")[0].replace("-", "")[2:]
    strikes = {}
    for k, bid, ask, delta, oi in rows:
        sym = f"USO   {exp_date}P{int(round(k*1000)):08d}"
        strikes[f"{k:.1f}"] = [{
            "symbol": sym, "strikePrice": k, "bid": bid, "ask": ask,
            "delta": delta, "openInterest": oi, "multiplier": 100.0,
        }]
    return {"symbol": "USO", "putExpDateMap": {exp: strikes}, "callExpDateMap": {}}


def test_evaluate_signal_wed_below_prev_fri():
    bars = [
        DailyBar("2026-12-04", 137.5, 138.8, 136.0, 138.58, 3000000),
        DailyBar("2026-12-07", 139.0, 139.2, 135.4, 135.47, 2300000),
        DailyBar("2026-12-08", 136.0, 137.4, 135.6, 137.17, 1300000),
    ]
    s = Settings()
    sig_yes = evaluate_signal(bars, 137.17, date(2026, 12, 4), s)
    assert sig_yes.triggered is True
    assert sig_yes.prev_fri_close == 138.58
    assert sig_yes.reason == "WED_BELOW_PREV_FRI"

    sig_no = evaluate_signal(bars, 138.60, date(2026, 12, 4), s)
    assert sig_no.triggered is False
    assert sig_no.reason == "SKIPPED_SIGNAL_ABOVE_PREV_FRI"


def test_select_contracts_bull_put_spread_and_width_clamp():
    # Default mode is now Delta 0.35 / 0.15 -> selects $135P (-0.31) / $132P (-0.14)
    s_default = Settings()
    res_d = select_contracts(_mock_put_chain(), 137.0, date(2026, 12, 11), s_default)
    assert res_d.ok is True
    assert res_d.plan.short_strike == 135.0
    assert res_d.plan.long_strike == 132.0
    assert res_d.plan.width_usd == 3.0

    # Explicit pct_offset mode (-1% / -4%) -> selects $136P / $132P
    s = Settings(strike_mode="pct_offset", short_offset_pct=-1.0, long_offset_pct=-4.0, min_spread_width_usd=2.0, max_spread_width_usd=10.0)
    res = select_contracts(_mock_put_chain(), 137.0, date(2026, 12, 11), s)
    assert res.ok is True
    plan = res.plan
    assert plan.short_strike == 136.0
    assert plan.long_strike == 132.0
    assert plan.width_usd == 4.0
    assert plan.combo_mid == pytest.approx(0.92, abs=0.01)

    # Low-price USO ($55) where -1%/-4% is only $1.65 -> width clamps to >= $2.0!
    low_chain = _mock_put_chain("2026-12-11:2", [
        (51.0, 0.15, 0.18, -0.09, 500),
        (52.0, 0.26, 0.30, -0.15, 500),
        (53.0, 0.45, 0.49, -0.24, 500),
        (54.0, 0.78, 0.84, -0.37, 500),
        (55.0, 1.25, 1.32, -0.50, 500),
    ])
    res_low = select_contracts(low_chain, 55.0, date(2026, 12, 11), s)
    assert res_low.ok is True
    assert res_low.plan.short_strike == 54.0
    assert res_low.plan.long_strike == 52.0
    assert res_low.plan.width_usd == 2.0


def test_select_contracts_strict_liquidity_skip():
    s = Settings(min_open_interest=500)
    chain = _mock_put_chain("2026-12-11:2", [
        (132.0, 0.34, 0.38, -0.14, 50),   # OI too low!
        (136.0, 1.24, 1.32, -0.39, 700),
    ])
    res = select_contracts(chain, 137.0, date(2026, 12, 11), s)
    assert res.ok is False
    assert res.skip_reason == "SKIPPED_LIQUIDITY"


def test_sizing_never_rounds_up_above_budget():
    s = Settings(risk_mode="fixed_usd", risk_fixed_usd=200.0, max_contracts=10)
    plan = select_contracts(_mock_put_chain(), 137.0, date(2026, 12, 11), s).plan
    # max_risk_per_contract ~ $241.5 > $200 -> must skip, NOT open 1!
    sz = compute_sizing(plan, account_nlv=50000, settings=s)
    assert sz.ok is False
    assert sz.contracts == 0
    assert sz.skip_reason == "SKIPPED_BUDGET_TOO_SMALL"

    s2 = Settings(risk_mode="fixed_usd", risk_fixed_usd=1000.0, max_contracts=2)
    sz2 = compute_sizing(plan, account_nlv=50000, settings=s2)
    assert sz2.ok is True
    assert sz2.contracts == 2  # capped by max_contracts


def test_evaluate_exit_profit_take_stop_loss_and_single_leg_fallback():
    s = Settings(profit_take_pct=85.0, profit_take_residual_usd=0.08, stop_loss_r=0.75)
    fri_exit = datetime(2026, 12, 11, 15, 35, tzinfo=ET)
    fri_close = datetime(2026, 12, 11, 16, 0, tzinfo=ET)

    # Profit take at 88% captured (mid = 0.12 on 1.00 credit)
    d1 = evaluate_exit(
        strategy_type="bull_put_spread", entry_price=1.00, contracts=1,
        actual_max_risk_usd=300.0, current_mark=0.12, long_bid=0.02,
        now_et=datetime(2026, 12, 11, 11, 0, tzinfo=ET),
        exit_dt_et=fri_exit, session_close_et=fri_close, settings=s,
    )
    assert d1.should_exit is True
    assert d1.reason == "PROFIT_TAKE"
    assert d1.use_single_leg_fallback is False

    # Forced close with worthless long leg (bid=0.0) -> single leg fallback!
    d2 = evaluate_exit(
        strategy_type="bull_put_spread", entry_price=1.00, contracts=1,
        actual_max_risk_usd=300.0, current_mark=0.25, long_bid=0.0,
        now_et=datetime(2026, 12, 11, 15, 36, tzinfo=ET),
        exit_dt_et=fri_exit, session_close_et=fri_close, settings=s,
    )
    assert d2.should_exit is True
    assert d2.reason == "FORCED_CLOSE"
    assert d2.use_single_leg_fallback is True

    # Stop loss triggers on actual 1R ($300 * 0.75 = $225 loss -> mark = 3.25)
    d3 = evaluate_exit(
        strategy_type="bull_put_spread", entry_price=1.00, contracts=1,
        actual_max_risk_usd=300.0, current_mark=3.30, long_bid=0.50,
        now_et=datetime(2026, 12, 10, 14, 0, tzinfo=ET),
        exit_dt_et=fri_exit, session_close_et=fri_close, settings=s,
    )
    assert d3.should_exit is True
    assert d3.reason == "STOP_LOSS"


def test_run_backtest_on_real_5y_csv():
    csv_file = Path.home() / "market-data" / "bars" / "USO_daily1_2021-12-01_2026-12-08.csv"
    if not csv_file.exists():
        pytest.skip("5Y CSV not present")
    bars = load_daily_bars_csv(csv_file)
    report = run_backtest(bars, Settings(), iv_hv_multiplier=1.10, hold_spread_to_expiry=True)
    full = report.windows[0]
    assert full.trades >= 100
    assert full.total_r > 10.0
    assert full.win_rate_pct > 75.0
