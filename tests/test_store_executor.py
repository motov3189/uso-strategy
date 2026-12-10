"""Unit tests for SQLite StateStore and OrderExecutor (chasing, fallback, reconciliation)."""
from datetime import datetime
import pytest

from uso_strategy.calendar import ET
from uso_strategy.config import Settings
from uso_strategy.engine import ContractPlan, SizingResult
from uso_strategy.executor import OrderExecutor
from uso_strategy.store import StateStore


def _sample_plan():
    return ContractPlan(
        strategy_type="bull_put_spread",
        expiration="2026-12-11",
        short_symbol="USO   261211P00136000",
        short_strike=136.0,
        long_symbol="USO   261211P00132000",
        long_strike=132.0,
        short_bid=1.24, short_ask=1.32,
        long_bid=0.34, long_ask=0.38,
        combo_bid=0.86, combo_ask=0.98, combo_mid=0.92,
        bid_ask_pct=13.0, width_usd=4.0,
        max_risk_per_contract=308.0,
        expected_credit_or_debit=0.92,
        return_on_risk_pct=29.9,
        plan_hash="abc123",
    )


class FakeBridge:
    def __init__(self, fill_on_attempt=1, quotes=None, broker_positions=None):
        self.placed = []
        self.canceled = []
        self.fill_on_attempt = fill_on_attempt
        self.quotes = quotes or {}
        self.broker_positions = broker_positions or []

    def place_order(self, account_hash, spec):
        oid = f"ORD-{len(self.placed) + 1}"
        self.placed.append((oid, spec))
        return {"order_id": oid}

    def get_order(self, account_hash, order_id):
        idx = int(order_id.split("-")[1])
        spec = self.placed[idx - 1][1]
        if idx >= self.fill_on_attempt:
            return {"orderId": order_id, "status": "FILLED", "price": float(spec["price"])}
        return {"orderId": order_id, "status": "WORKING"}

    def cancel_order(self, account_hash, order_id):
        self.canceled.append(order_id)
        return {"ok": True}

    def fetch_option_quotes(self, symbols):
        return {s: self.quotes[s] for s in symbols if s in self.quotes}

    def positions(self, account_hash):
        return list(self.broker_positions)


def test_store_idempotency_and_history(tmp_path):
    store = StateStore(tmp_path / "test.sqlite3")
    assert store.can_open_in_week(2026, 50, "LIVE") is True
    store.upsert_cycle(iso_year=2026, iso_week=50, mode="LIVE", state="SKIPPED_UNFILLED", strategy_type="bull_put_spread")
    # Skipped week is retryable manually
    assert store.can_open_in_week(2026, 50, "LIVE") is True
    c = store.upsert_cycle(iso_year=2026, iso_week=50, mode="LIVE", state="OPEN", strategy_type="bull_put_spread")
    assert store.can_open_in_week(2026, 50, "LIVE") is False
    # Different mode isolated
    assert store.can_open_in_week(2026, 50, "PAPER") is True
    store.update_cycle(c["id"], state="CLOSED", realized_pnl_usd=180.0, realized_pnl_r=0.30)
    hist = store.history_summary("LIVE")
    assert hist["closed_trades"] == 1
    assert hist["win_rate_pct"] == 100.0
    assert hist["total_r"] == 0.30
    store.close()


def test_dry_run_and_paper_full_lifecycle(tmp_path):
    store = StateStore(tmp_path / "test.sqlite3")
    bridge = FakeBridge()
    ex = OrderExecutor(bridge, store, sleep_fn=lambda _: None)
    plan = _sample_plan()
    sizing = SizingResult(True, 2, 700.0, 616.0, None, "OK")

    # DRY_RUN never sends orders
    c_dry = store.upsert_cycle(iso_year=2026, iso_week=50, mode="DRY_RUN", state="EVALUATING", strategy_type="bull_put_spread")
    r_dry = ex.execute_open(cycle_id=c_dry["id"], plan=plan, sizing=sizing, settings=Settings(mode="DRY_RUN"), account_hash="ACC")
    assert r_dry.state == "SKIPPED_DRY_RUN"
    assert bridge.placed == []

    # PAPER opens & closes cleanly
    c_pap = store.upsert_cycle(iso_year=2026, iso_week=50, mode="PAPER", state="EVALUATING", strategy_type="bull_put_spread")
    r_open = ex.execute_open(cycle_id=c_pap["id"], plan=plan, sizing=sizing, settings=Settings(mode="PAPER"), account_hash="ACC")
    assert r_open.ok and r_open.state == "OPEN"
    assert bridge.placed == []

    opened = store.get_cycle_by_id(c_pap["id"])
    r_close = ex.execute_close(
        cycle=opened, current_mark=0.10, short_ask=0.12, long_bid=0.02,
        reason="PROFIT_TAKE", forced=False, use_single_leg=False,
        settings=Settings(mode="PAPER"), account_hash="ACC",
    )
    assert r_close.ok and r_close.state == "CLOSED"
    closed = store.get_cycle_by_id(c_pap["id"])
    # (0.92 - 0.10) * 100 * 2 = +$164
    assert closed["realized_pnl_usd"] == pytest.approx(164.0, abs=0.01)
    assert closed["realized_pnl_r"] > 0.25
    store.close()


def test_live_chasing_open_and_worthless_long_leg_single_leg_close(tmp_path):
    store = StateStore(tmp_path / "test.sqlite3")
    bridge = FakeBridge(
        fill_on_attempt=2,  # 1st attempt WORKING -> canceled -> 2nd attempt stepped -$0.01 & FILLED
        quotes={
            "USO   261211P00136000": {"bid": 0.04, "ask": 0.06, "mark": 0.05},
            "USO   261211P00132000": {"bid": 0.00, "ask": 0.01, "mark": 0.005},
        },
    )
    now = datetime(2026, 12, 11, 15, 36, tzinfo=ET)
    ex = OrderExecutor(bridge, store, sleep_fn=lambda _: None, now_fn=lambda: now)
    plan = _sample_plan()
    sizing = SizingResult(True, 1, 500.0, 308.0, None, "OK")
    s = Settings(mode="LIVE", chase_step_usd=0.01, entry_max_chase_usd=0.05)

    c = store.upsert_cycle(iso_year=2026, iso_week=50, mode="LIVE", state="EVALUATING", strategy_type="bull_put_spread")
    r_open = ex.execute_open(cycle_id=c["id"], plan=plan, sizing=sizing, settings=s, account_hash="ACC")
    assert r_open.ok and r_open.state == "OPEN"
    assert len(bridge.placed) == 2
    assert bridge.canceled == ["ORD-1"]
    assert bridge.placed[0][1]["price"] == "0.92"
    assert bridge.placed[1][1]["price"] == "0.91"

    # Now forced close when long put Bid = $0.00 -> single-leg BUY_TO_CLOSE short put!
    bridge.fill_on_attempt = 3
    opened = store.get_cycle_by_id(c["id"])
    r_close = ex.execute_close(
        cycle=opened, current_mark=0.05, short_ask=0.06, long_bid=0.0,
        reason="FORCED_CLOSE", forced=True, use_single_leg=True,
        settings=s, account_hash="ACC",
        session_close_et=datetime(2026, 12, 11, 16, 0, tzinfo=ET),
    )
    assert r_close.ok
    assert r_close.state == "SHORT_CLOSED_LONG_EXPIRING"
    assert r_close.single_leg_closed is True
    close_spec = bridge.placed[-1][1]
    assert close_spec["orderType"] == "LIMIT"
    assert len(close_spec["orderLegCollection"]) == 1
    assert close_spec["orderLegCollection"][0]["instruction"] == "BUY_TO_CLOSE"
    assert close_spec["orderLegCollection"][0]["instrument"]["symbol"] == "USO   261211P00136000"
    store.close()


def test_reconcile_ignores_unrelated_uso_options_and_detects_external_close(tmp_path):
    store = StateStore(tmp_path / "test.sqlite3")
    # Account holds an unrelated discretionary USO call, while tracked spread legs are gone -> CLOSED_EXTERNALLY
    bridge = FakeBridge(broker_positions=[
        {"instrument": {"symbol": "USO   261218C00145000"}, "longQuantity": 5, "shortQuantity": 0},
    ])
    ex = OrderExecutor(bridge, store, sleep_fn=lambda _: None)
    c = store.upsert_cycle(
        iso_year=2026, iso_week=50, mode="LIVE", state="OPEN",
        strategy_type="bull_put_spread",
        short_symbol="USO   261211P00136000", long_symbol="USO   261211P00132000",
        contracts=2, entry_price=0.92, actual_max_risk_usd=616.0,
    )
    notes = ex.reconcile_live_cycles("ACC")
    assert len(notes) == 1
    assert store.get_cycle_by_id(c["id"])["state"] == "CLOSED_EXTERNALLY"

    # Partial mismatch (short leg still open while long leg vanished) -> ERROR_PAUSED
    bridge2 = FakeBridge(broker_positions=[
        {"instrument": {"symbol": "USO   261211P00136000"}, "longQuantity": 0, "shortQuantity": 2},
    ])
    ex2 = OrderExecutor(bridge2, store, sleep_fn=lambda _: None)
    c2 = store.upsert_cycle(
        iso_year=2026, iso_week=51, mode="LIVE", state="OPEN",
        strategy_type="bull_put_spread",
        short_symbol="USO   261211P00136000", long_symbol="USO   261211P00132000",
        contracts=2, entry_price=0.92, actual_max_risk_usd=616.0,
    )
    ex2.reconcile_live_cycles("ACC")
    assert store.get_cycle_by_id(c2["id"])["state"] == "ERROR_PAUSED"
    store.close()


def test_gateway_bridge_positions_unwraps_securities_account_envelope():
    from uso_strategy.executor import GatewayBridge
    bridge = object.__new__(GatewayBridge)
    bridge._call_gw = lambda fn, **_: fn()

    class _FakeTrading:
        def get(self, path, params=None):
            return {
                "securitiesAccount": {
                    "accountNumber": "70885670",
                    "positions": [
                        {"instrument": {"symbol": "USO   261211P00136000"}, "shortQuantity": 1.0, "longQuantity": 0.0},
                        {"instrument": {"symbol": "USO   261211P00134000"}, "shortQuantity": 0.0, "longQuantity": 1.0},
                    ],
                }
            }

    bridge.trading = _FakeTrading()
    pos = bridge.positions("70885670")
    assert len(pos) == 2
    assert pos[0]["instrument"]["symbol"] == "USO   261211P00136000"
