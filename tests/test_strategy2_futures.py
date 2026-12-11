"""Unit & integration tests for Strategy 2 (Crude Oil Futures /MCL & /CL)."""
from datetime import date, datetime
from pathlib import Path
from aiohttp.test_utils import TestClient, TestServer
import pytest

from uso_strategy.calendar import ET, futures_week_schedule
from uso_strategy.config import DaemonConfig, Settings
from uso_strategy.daemon import UsoStrategyDaemon
from uso_strategy.engine import (
    DailyBar, build_futures_plan, compute_atr14, compute_empirical_kelly,
    compute_kelly_tiers, discover_futures_csv,
    evaluate_futures_exit, load_daily_bars_csv, run_futures_backtest,
)
from uso_strategy.executor import OrderExecutor
from uso_strategy.store import StateStore


def _cl_bars():
    # 16 synthetic daily bars ending Wed 2026-12-09 below Prev Fri 2026-12-04 ($83.07)
    base = [
        ("2026-11-18", 85.0, 87.5, 84.0, 86.0),
        ("2026-11-19", 86.0, 88.0, 85.0, 87.0),
        ("2026-11-20", 87.0, 89.0, 86.0, 88.0),
        ("2026-11-23", 88.0, 88.5, 85.0, 85.5),
        ("2026-11-24", 85.5, 87.0, 84.5, 86.5),
        ("2026-11-25", 86.5, 88.5, 86.0, 87.5),
        ("2026-11-27", 87.5, 88.0, 85.5, 86.0),
        ("2026-11-30", 86.0, 87.0, 84.0, 85.0),
        ("2026-12-01", 85.0, 87.5, 84.5, 87.0),
        ("2026-12-02", 86.35, 88.09, 86.03, 87.44),
        ("2026-12-03", 87.44, 87.54, 84.14, 84.36),
        ("2026-12-04", 84.39, 84.58, 81.65, 83.07),
        ("2026-12-07", 83.37, 84.86, 81.18, 81.23),
        ("2026-12-08", 81.32, 82.65, 80.80, 82.28),
    ]
    return [DailyBar(d, o, h, l, c, 100000) for d, o, h, l, c in base]


def test_futures_schedule_wed_close_vs_thu_open():
    # Default: wed_globex (Wed 18:05 ET) -> thu_close (Thu 16:40 ET), fully inside one Tradovate intraday margin window
    s0 = Settings()
    sch0 = futures_week_schedule(date(2026, 12, 9), s0)
    assert sch0.eval_dt_et.date() == date(2026, 12, 9)
    assert sch0.eval_dt_et.hour == 18 and sch0.eval_dt_et.minute == 5
    assert sch0.exit_dt_et.date() == date(2026, 12, 10)
    assert sch0.exit_dt_et.hour == 16 and sch0.exit_dt_et.minute == 39

    s1 = Settings(s2_entry_timing="wed_close", s2_exit_timing="thu_close")
    sch1 = futures_week_schedule(date(2026, 12, 9), s1)
    assert sch1.eval_dt_et.date() == date(2026, 12, 9)
    assert sch1.eval_dt_et.hour == 15 and sch1.eval_dt_et.minute == 55
    assert sch1.exit_dt_et.date() == date(2026, 12, 10)
    assert sch1.exit_dt_et.hour == 16 and sch1.exit_dt_et.minute == 39

    s2 = Settings(s2_entry_timing="thu_open", s2_exit_timing="thu_close")
    sch2 = futures_week_schedule(date(2026, 12, 9), s2)
    assert sch2.eval_dt_et.date() == date(2026, 12, 10)
    assert sch2.eval_dt_et.hour == 9 and sch2.eval_dt_et.minute == 30


def test_build_futures_plan_atr_stop_and_mcl_sizing():
    bars = _cl_bars()
    atr_usd, atr_pct = compute_atr14(bars)
    assert 2.0 < atr_usd < 4.5
    s = Settings(s2_symbol="/MCL", s2_stop_mode="atr", s2_stop_atr_mult=1.0, s2_risk_fixed_usd=500.0)
    sig, plan, sz = build_futures_plan(
        bars=bars, live_price=82.50, contract_symbol="/MCLF27",
        prev_fri_date=date(2026, 12, 4), settings=s,
    )
    assert sig.triggered is True
    assert plan.multiplier == 100.0
    assert plan.stop_price == pytest.approx(82.50 - plan.stop_distance_usd, abs=0.02)
    assert sz.ok is True
    assert sz.contracts == 1  # ~$280 risk per /MCL under $500 budget

    # Switch to /CL ($1000/pt) under $500 budget -> budget too small, never round up!
    s_cl = Settings(s2_symbol="/CL", s2_stop_mode="atr", s2_stop_atr_mult=1.0, s2_risk_fixed_usd=500.0)
    _, _, sz_cl = build_futures_plan(
        bars=bars, live_price=82.50, contract_symbol="/CLF27",
        prev_fri_date=date(2026, 12, 4), settings=s_cl,
    )
    assert sz_cl.ok is False
    assert sz_cl.contracts == 0


def test_evaluate_futures_exit_stop_and_time():
    thu_exit = datetime(2026, 12, 10, 16, 45, tzinfo=ET)
    d_stop = evaluate_futures_exit(
        entry_price=82.50, stop_price=79.10, take_profit_price=None,
        contracts=1, multiplier=100.0, actual_max_risk_usd=340.0,
        current_price=79.00, now_et=datetime(2026, 12, 10, 11, 0, tzinfo=ET),
        exit_dt_et=thu_exit,
    )
    assert d_stop.should_exit is True and d_stop.reason == "STOP_LOSS"

    d_time = evaluate_futures_exit(
        entry_price=82.50, stop_price=79.10, take_profit_price=None,
        contracts=1, multiplier=100.0, actual_max_risk_usd=340.0,
        current_price=84.20, now_et=datetime(2026, 12, 10, 16, 46, tzinfo=ET),
        exit_dt_et=thu_exit,
    )
    assert d_time.should_exit is True and d_time.reason == "FORCED_CLOSE"
    assert d_time.current_pnl_usd == pytest.approx(170.0, abs=0.01)


def test_run_futures_backtest_on_real_5y_cl_csv():
    csv_file = Path.home() / "market-data" / "bars" / "CL_daily1_2021-12-01_2026-12-08.csv"
    if not csv_file.exists():
        pytest.skip("5Y CL CSV not present")
    bars = load_daily_bars_csv(csv_file)
    rep = run_futures_backtest(bars, Settings(s2_stop_mode="atr", s2_stop_atr_mult=1.0))
    full = rep.windows[0]
    assert full.trades >= 110
    assert full.total_r > 10.0
    assert full.win_rate_pct > 60.0
    assert rep.kelly_summary is not None
    assert 20.0 < rep.kelly_summary["full_kelly_conservative_pct"] < 60.0
    assert rep.kelly_summary["max_consecutive_losses"] <= 5


def test_compute_kelly_tiers_anchored_to_34_2_pct():
    tiers = compute_kelly_tiers(account_equity=50000.0, risk_per_contract_usd=314.0, atr_pct=3.81)
    by_k = {t["key"]: t for t in tiers}
    assert by_k["conservative"]["f_pct"] == pytest.approx(2.14, abs=0.02)
    assert by_k["conservative"]["contracts"] == 3
    assert by_k["recommended"]["f_pct"] == pytest.approx(4.28, abs=0.02)
    assert by_k["recommended"]["contracts"] == 6
    assert by_k["aggressive"]["f_pct"] == pytest.approx(8.55, abs=0.02)
    assert by_k["aggressive"]["contracts"] == 13
    assert by_k["full_kelly"]["f_pct"] == pytest.approx(34.2, abs=0.05)
    assert by_k["full_kelly"]["actionable"] is False


class FakeDualBridge:
    def __init__(self):
        self.bar_symbols: list[str] = []
        self.placed_orders: list[dict] = []

    def health(self, account_hash="", *, s2_symbol="/MCL", tv_account=""):
        return {
            "gateway_url": "http://127.0.0.1:8791", "connected": True, "authorized": True,
            "trading_enabled": True, "uso_whitelisted": True, "s2_whitelisted": True,
            "futures_broker": "tradovate", "tradovate_authorized": True,
            "tradovate_env": "demo", "tradovate_account": "DEMO1",
            "account_hash": "ACC1", "account_nlv": 20000.0, "accounts": [], "error": None,
        }

    def fetch_daily_bars(self, symbol="USO"):
        self.bar_symbols.append(symbol)
        return _cl_bars()

    def fetch_futures_quote(self, symbol):
        return "/MCLF27", 82.50, 82.49, 82.51

    def tradovate_place_order(self, order, *, account=None):
        self.placed_orders.append(order)
        resp = {"ok": True, "order_id": "9001", "data": {"orderId": 9001}}
        if "bracket1" in order:
            resp["oso1_id"] = "9002"
            resp["data"]["oso1Id"] = 9002
        if "bracket2" in order:
            resp["oso2_id"] = "9003"
            resp["data"]["oso2Id"] = 9003
        return resp

    def tradovate_get_order(self, order_id):
        return {"id": int(order_id), "ordStatus": "Filled", "avgFillPrice": 82.50}

    def tradovate_cancel_order(self, order_id):
        return {"ok": True}

    def tradovate_positions(self, *, account=None):
        return []


def test_live_futures_open_uses_atomic_oso_stop(tmp_path):
    store = StateStore(tmp_path / "db.sqlite3")
    bridge = FakeDualBridge()
    ex = OrderExecutor(bridge, store, now_fn=lambda: datetime(2026, 12, 9, 20, 0, tzinfo=ET), sleep_fn=lambda _: None)
    s = Settings(
        mode="LIVE", s2_symbol="/MCL", s2_stop_mode="atr", s2_stop_atr_mult=1.0,
        s2_take_profit_r=0.0, s2_risk_fixed_usd=500.0,
    )
    _, plan, sizing = build_futures_plan(
        bars=_cl_bars(), live_price=82.50, contract_symbol="/MCLF27",
        prev_fri_date=date(2026, 12, 4), settings=s,
    )
    cycle = store.upsert_cycle(
        iso_year=2026, iso_week=50, mode="LIVE", state="EVALUATING",
        strategy_type="futures_long", symbol="/MCL", prev_fri_date="2026-12-04",
    )
    res = ex.execute_futures_open(cycle_id=cycle["id"], plan=plan, sizing=sizing, settings=s, tv_account="DEMO1", mode="LIVE")
    assert res.ok is True
    assert res.state == "OPEN"
    # Exactly ONE atomic OSO order placed (not 2 separate orders!)
    assert len(bridge.placed_orders) == 1
    oso = bridge.placed_orders[0]
    assert oso["action"] == "Buy"
    assert oso["symbol"] == "/MCL"
    assert oso["bracket1"]["action"] == "Sell"
    assert oso["bracket1"]["orderType"] == "Stop"
    assert oso["bracket1"]["timeInForce"] == "GTC"
    assert oso["bracket1"]["stopPrice"] == pytest.approx(plan.stop_price, abs=0.01)
    updated = store.get_cycle(2026, 50, "LIVE", symbol="/MCL")
    assert updated["stop_order_id"] == "9002"
    assert updated["tp_order_id"] is None


def test_live_futures_three_leg_oso_oco_and_reconcile(tmp_path):
    store = StateStore(tmp_path / "db.sqlite3")
    bridge = FakeDualBridge()
    ex = OrderExecutor(bridge, store, now_fn=lambda: datetime(2026, 12, 9, 20, 0, tzinfo=ET), sleep_fn=lambda _: None)
    s = Settings(
        mode="LIVE", s2_symbol="/MCL", s2_stop_mode="atr", s2_stop_atr_mult=1.0,
        s2_take_profit_r=0.5, s2_risk_fixed_usd=500.0,
    )
    _, plan, sizing = build_futures_plan(
        bars=_cl_bars(), live_price=82.50, contract_symbol="/MCLF27",
        prev_fri_date=date(2026, 12, 4), settings=s,
    )
    assert plan.take_profit_price == pytest.approx(82.50 + 0.5 * plan.stop_distance_usd, abs=0.02)
    cycle = store.upsert_cycle(
        iso_year=2026, iso_week=50, mode="LIVE", state="EVALUATING",
        strategy_type="futures_long", symbol="/MCL", prev_fri_date="2026-12-04",
    )
    res = ex.execute_futures_open(cycle_id=cycle["id"], plan=plan, sizing=sizing, settings=s, tv_account="DEMO1", mode="LIVE")
    assert res.ok is True and res.state == "OPEN"
    assert len(bridge.placed_orders) == 1
    oso = bridge.placed_orders[0]
    assert oso["bracket1"]["orderType"] == "Limit"
    assert oso["bracket1"]["price"] == pytest.approx(plan.take_profit_price, abs=0.01)
    assert oso["bracket1"]["timeInForce"] == "GTC"
    assert oso["bracket2"]["orderType"] == "Stop"
    assert oso["bracket2"]["stopPrice"] == pytest.approx(plan.stop_price, abs=0.01)
    assert oso["bracket2"]["timeInForce"] == "GTC"
    updated = store.get_cycle(2026, 50, "LIVE", symbol="/MCL")
    assert updated["tp_order_id"] == "9002"
    assert updated["stop_order_id"] == "9003"

    # Simulate TP OCO fill on Tradovate -> reconcile records CLOSED + PROFIT_TAKE_OCO + exact PnL
    tp_fill = plan.take_profit_price
    bridge.tradovate_get_order = lambda oid: (
        {"id": int(oid), "ordStatus": "Filled", "avgFillPrice": tp_fill}
        if str(oid) == "9002"
        else {"id": int(oid), "ordStatus": "Canceled"}
    )
    notes = ex.reconcile_live_futures(tv_account="DEMO1")
    assert any("PROFIT_TAKE_OCO" in n for n in notes)
    closed = store.get_cycle(2026, 50, "LIVE", symbol="/MCL")
    assert closed["state"] == "CLOSED"
    assert closed["exit_reason"] == "PROFIT_TAKE_OCO"
    assert closed["exit_price"] == pytest.approx(tp_fill, abs=0.01)
    assert closed["realized_pnl_r"] == pytest.approx(0.5, abs=0.02)


def test_reconcile_live_futures_backfills_external_close_ignoring_unrelated_symbols(tmp_path):
    store = StateStore(tmp_path / "db.sqlite3")
    bridge = FakeDualBridge()
    ex = OrderExecutor(bridge, store, now_fn=lambda: datetime(2026, 12, 10, 16, 40, 21, tzinfo=ET), sleep_fn=lambda _: None)
    store.upsert_cycle(
        iso_year=2026, iso_week=50, mode="LIVE", state="OPEN",
        strategy_type="futures_long", symbol="/MCL", short_symbol="/MCLF27",
        prev_fri_date="2026-12-04", contracts=1, multiplier=100.0,
        entry_price=81.87, stop_price=78.73, take_profit_price=83.44,
        actual_max_risk_usd=314.0, tp_order_id="743799140141", stop_order_id="743799140142",
        opened_at="2026-12-09T22:40:16-05:00",
    )
    # OCO legs were canceled by external 16:40 flattener; broker has both unrelated MES and our MCLF7 close
    bridge.tradovate_get_order = lambda oid: {"id": int(oid), "ordStatus": "Canceled"}
    bridge.tradovate_orders = lambda account=None: [
        {"id": 999999, "symbol": "MESZ6", "action": "Sell", "ordStatus": "Filled", "avgFillPrice": 7250.0, "fillTimestamp": "2026-12-10T21:40:02Z"},
        {"id": 743799140198, "symbol": "MCLF7", "action": "Sell", "ordStatus": "Filled", "avgFillPrice": 81.43, "fillTimestamp": "2026-12-10T21:40:01Z"},
    ]
    notes = ex.reconcile_live_futures(tv_account="DEMO1")
    assert any("EXTERNAL_CLOSE_SYNCED" in n for n in notes)
    c = store.get_cycle(2026, 50, "LIVE", symbol="/MCL")
    assert c["state"] == "CLOSED"
    assert c["exit_price"] == pytest.approx(81.43, abs=0.01)
    assert c["realized_pnl_usd"] == pytest.approx(-44.0, abs=0.01)
    assert c["realized_pnl_r"] == pytest.approx(-44.0 / 314.0, abs=0.005)
    hist = store.history_summary("LIVE", strategy_filter="s2")
    assert hist["closed_trades"] == 1
    assert hist["total_usd"] == pytest.approx(-44.0, abs=0.01)
    assert any(o["side"] == "CLOSE" and o["broker_order_id"] == "743799140198" for o in hist["orders"])
    assert any(o["side"] == "TP" and o["status"] == "CANCELED" for o in hist["orders"])
    assert any(o["side"] == "STOP" and o["status"] == "CANCELED" for o in hist["orders"])


def test_run_futures_backtest_on_real_5y_mcl_csv():
    csv_file = discover_futures_csv("/MCL")
    if csv_file is None or not csv_file.name.startswith("MCL_"):
        pytest.skip("5Y MCL CSV not present")
    bars = load_daily_bars_csv(csv_file)
    rep = run_futures_backtest(bars, Settings(s2_symbol="/MCL", s2_stop_mode="atr", s2_stop_atr_mult=1.0))
    full = rep.windows[0]
    assert full.trades >= 110
    assert full.total_r > 10.0
    assert full.win_rate_pct > 60.0
    assert rep.kelly_summary is not None
    assert 20.0 < rep.kelly_summary["full_kelly_conservative_pct"] < 60.0
    assert rep.kelly_summary["max_consecutive_losses"] <= 5


def test_compute_kelly_tiers_anchored_to_34_2_pct():
    tiers = compute_kelly_tiers(account_equity=50000.0, risk_per_contract_usd=314.0, atr_pct=3.81)
    by_k = {t["key"]: t for t in tiers}
    assert by_k["conservative"]["f_pct"] == pytest.approx(2.14, abs=0.02)
    assert by_k["conservative"]["contracts"] == 3
    assert by_k["recommended"]["f_pct"] == pytest.approx(4.28, abs=0.02)
    assert by_k["recommended"]["contracts"] == 6
    assert by_k["aggressive"]["f_pct"] == pytest.approx(8.55, abs=0.02)
    assert by_k["aggressive"]["contracts"] == 13
    assert by_k["full_kelly"]["f_pct"] == pytest.approx(34.2, abs=0.05)
    assert by_k["full_kelly"]["actionable"] is False


@pytest.mark.asyncio
async def test_daemon_s2_paper_evaluate_enter_close(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    now = datetime(2026, 12, 9, 15, 56, tzinfo=ET)
    dcfg = DaemonConfig(host="127.0.0.1", port=8795, token="s2tok")
    s = Settings(mode="PAPER", s2_enabled=True, s2_symbol="/MCL", s2_risk_fixed_usd=500.0, desktop_notifications=False)
    s.save()
    bridge = FakeDualBridge()
    daemon = UsoStrategyDaemon(
        settings=s, daemon_cfg=dcfg,
        store=StateStore(tmp_path / "db.sqlite3"),
        bridge=bridge, now_fn=lambda: now, sleep_fn=lambda _: None,
    )
    app = daemon.make_app()
    headers = {"Authorization": "Bearer s2tok"}
    async with TestClient(TestServer(app)) as client:
        r_ev = await client.post("/actions/evaluate-now", headers=headers, json={"strategy": "s2"})
        assert r_ev.status == 200
        assert bridge.bar_symbols == ["/MCL"]
        ev = (await r_ev.json())["data"]
        assert ev["signal"]["triggered"] is True
        assert ev["sizing"]["contracts"] == 1

        r_en = await client.post("/actions/enter-now", headers=headers, json={"strategy": "s2", "plan_hash": ev["plan"]["plan_hash"]})
        assert r_en.status == 200
        assert (await r_en.json())["data"]["state"] == "OPEN"

        r_cl = await client.post("/actions/close-now", headers=headers, json={"strategy": "s2"})
        assert r_cl.status == 200
        assert (await r_cl.json())["data"]["state"] == "CLOSED"

        r_h = await client.get("/history?mode=PAPER&strategy=s2", headers=headers)
        assert (await r_h.json())["data"]["closed_trades"] == 1
    daemon.close()
