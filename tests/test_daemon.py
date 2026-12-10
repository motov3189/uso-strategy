"""Async HTTP & scheduler tests for UsoStrategyDaemon."""
from datetime import datetime
from aiohttp.test_utils import TestClient, TestServer
import pytest

from uso_strategy.calendar import ET
from uso_strategy.config import DaemonConfig, Settings
from uso_strategy.daemon import UsoStrategyDaemon
from uso_strategy.engine import DailyBar
from uso_strategy.store import StateStore


class MockGatewayBridge:
    def __init__(self, spot=137.0):
        self.spot = spot
        self.placed = []
        self.option_quotes = {
            "USO   261211P00136000": {"bid": 0.08, "ask": 0.12, "mark": 0.10},
            "USO   261211P00132000": {"bid": 0.01, "ask": 0.03, "mark": 0.02},
        }
        self.broker_positions = []

    def health(self, account_hash=""):
        return {
            "gateway_url": "http://127.0.0.1:8791",
            "connected": True,
            "authorized": True,
            "trading_enabled": True,
            "uso_whitelisted": True,
            "account_hash": account_hash or "HASH123",
            "account_nlv": 100000.0,
            "accounts": [{"account_number": "123", "hash": "HASH123", "nlv": 100000.0}],
            "error": None,
        }

    def fetch_daily_bars(self):
        return [
            DailyBar("2026-12-04", 137.5, 138.8, 136.0, 138.58, 3000000),
            DailyBar("2026-12-07", 139.0, 139.2, 135.4, 135.47, 2300000),
            DailyBar("2026-12-08", 136.0, 137.4, 135.6, 137.17, 1300000),
        ]

    def fetch_spot_price(self):
        return self.spot

    def fetch_option_chain(self, contract_type, from_date, to_date, strike_count=24):
        return {
            "symbol": "USO",
            "putExpDateMap": {
                "2026-12-11:2": {
                    "132.0": [{"symbol": "USO   261211P00132000", "strikePrice": 132.0, "bid": 0.34, "ask": 0.38, "delta": -0.14, "openInterest": 600, "multiplier": 100.0}],
                    "136.0": [{"symbol": "USO   261211P00136000", "strikePrice": 136.0, "bid": 1.24, "ask": 1.32, "delta": -0.39, "openInterest": 700, "multiplier": 100.0}],
                }
            },
            "callExpDateMap": {},
        }

    def fetch_option_quotes(self, symbols):
        return {s: self.option_quotes[s] for s in symbols if s in self.option_quotes}

    def preview_order(self, account_hash, spec):
        return {"ok": True, "estimatedCommission": 1.30}

    def place_order(self, account_hash, spec):
        oid = f"L-{len(self.placed)+1}"
        self.placed.append((oid, spec))
        return {"order_id": oid}

    def get_order(self, account_hash, order_id):
        spec = self.placed[-1][1]
        return {"orderId": order_id, "status": "FILLED", "price": float(spec["price"])}

    def cancel_order(self, account_hash, order_id):
        return {"ok": True}

    def positions(self, account_hash):
        return list(self.broker_positions)


@pytest.mark.asyncio
async def test_daemon_api_auth_evaluate_paper_enter_and_close(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    now = datetime(2026, 12, 9, 15, 45, tzinfo=ET)
    dcfg = DaemonConfig(host="127.0.0.1", port=8795, token="secret-tok")
    s = Settings(mode="PAPER", risk_fixed_usd=500.0, desktop_notifications=False)
    s.save()
    daemon = UsoStrategyDaemon(
        settings=s, daemon_cfg=dcfg,
        store=StateStore(tmp_path / "db.sqlite3"),
        bridge=MockGatewayBridge(),
        now_fn=lambda: now, sleep_fn=lambda _: None,
    )
    app = daemon.make_app()
    headers = {"Authorization": "Bearer secret-tok"}
    async with TestClient(TestServer(app)) as client:
        # /health public; /state requires token
        r_h = await client.get("/health")
        assert r_h.status == 200
        assert (await client.get("/state")).status == 401
        assert (await client.get("/state", headers=headers)).status == 200

        # Evaluate live chain
        r_ev = await client.post("/actions/evaluate-now", headers=headers)
        assert r_ev.status == 200
        ev = (await r_ev.json())["data"]
        assert ev["signal"]["triggered"] is True
        assert ev["plan"]["short_strike"] == 136.0
        assert ev["sizing"]["contracts"] == 1

        # Manual enter in PAPER
        r_en = await client.post("/actions/enter-now", headers=headers, json={"plan_hash": ev["plan"]["plan_hash"]})
        assert r_en.status == 200
        assert (await r_en.json())["data"]["state"] == "OPEN"

        # 2nd manual enter same week must be hard-blocked!
        r_dup = await client.post("/actions/enter-now", headers=headers, json={})
        assert r_dup.status == 400

        # Close now
        r_cl = await client.post("/actions/close-now", headers=headers, json={})
        assert r_cl.status == 200
        assert (await r_cl.json())["data"]["state"] == "CLOSED"

        r_hist = await client.get("/history?mode=PAPER", headers=headers)
        hist = (await r_hist.json())["data"]
        assert hist["closed_trades"] == 1
        assert hist["total_r"] > 0
    daemon.close()


@pytest.mark.asyncio
async def test_midweek_mode_switch_keeps_monitoring_open_live_and_blocks_retroactive_live(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    clock = [datetime(2026, 12, 9, 15, 46, tzinfo=ET)]
    bridge = MockGatewayBridge()
    dcfg = DaemonConfig(host="127.0.0.1", port=8795, token="tok")
    s = Settings(mode="DRY_RUN", desktop_notifications=False)
    s.save()
    store = StateStore(tmp_path / "db.sqlite3")
    daemon = UsoStrategyDaemon(
        settings=s, daemon_cfg=dcfg, store=store, bridge=bridge,
        now_fn=lambda: clock[0], sleep_fn=lambda _: None,
    )

    # 1. Switching DRY_RUN -> LIVE after Wed 15:45 must NOT retroactively auto-enter!
    daemon.update_settings_sync({"mode": "LIVE"})
    await daemon.tick_once()
    assert bridge.placed == []

    # 2. Suppose a LIVE position is already OPEN, and user switches settings.mode to DRY_RUN on Thursday
    bridge.broker_positions = [
        {"instrument": {"symbol": "USO   261211P00136000"}, "longQuantity": 0, "shortQuantity": 1},
        {"instrument": {"symbol": "USO   261211P00132000"}, "longQuantity": 1, "shortQuantity": 0},
    ]
    c = store.upsert_cycle(
        iso_year=2026, iso_week=50, mode="LIVE", state="OPEN",
        strategy_type="bull_put_spread", expiration="2026-12-11",
        short_symbol="USO   261211P00136000", short_strike=136.0,
        long_symbol="USO   261211P00132000", long_strike=132.0,
        contracts=1, entry_price=0.92, actual_max_risk_usd=308.0,
    )
    daemon.update_settings_sync({"mode": "DRY_RUN"})
    # Advance to Friday 11:00 ET where mark=0.08 -> triggers PROFIT_TAKE on the LIVE position even while mode=DRY_RUN!
    clock[0] = datetime(2026, 12, 11, 11, 0, tzinfo=ET)
    await daemon.tick_once()
    assert store.get_cycle_by_id(c["id"])["state"] == "CLOSED"
    assert len(bridge.placed) == 1
    daemon.close()


@pytest.mark.asyncio
async def test_s1_thu_makeup_triggers_when_wed_missed_and_skips_when_thu_gaps_above_prev_fri(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    # Case 1: Thursday 09:45 ET, Wed was SKIPPED_UNFILLED, Thu spot ($137.0) < Prev Fri ($138.58) -> MUST makeup open!
    clock = [datetime(2026, 12, 10, 9, 45, tzinfo=ET)]
    bridge = MockGatewayBridge()
    dcfg = DaemonConfig(host="127.0.0.1", port=8795, token="tok")
    s = Settings(mode="PAPER", s1_enabled=True, s1_thu_makeup_enabled=True, desktop_notifications=False)
    s.save()
    store = StateStore(tmp_path / "db1.sqlite3")
    store.upsert_cycle(
        iso_year=2026, iso_week=50, mode="PAPER", state="SKIPPED_UNFILLED",
        strategy_type="bull_put_spread", prev_fri_date="2026-12-04",
        prev_fri_close=138.58, eval_price=137.22, signal_triggered=1,
    )
    daemon = UsoStrategyDaemon(
        settings=s, daemon_cfg=dcfg, store=store, bridge=bridge,
        now_fn=lambda: clock[0], sleep_fn=lambda _: None,
    )
    await daemon.tick_once()
    c = store.get_cycle(2026, 50, "PAPER")
    assert c is not None and c["state"] == "OPEN"
    daemon.close()

    # Case 2: Thursday 09:45 ET, but Thu spot ($139.50) gapped ABOVE Prev Fri ($138.58) -> MUST SKIP!
    bridge2 = MockGatewayBridge()
    bridge2.fetch_spot_price = lambda: 139.50
    store2 = StateStore(tmp_path / "db2.sqlite3")
    daemon2 = UsoStrategyDaemon(
        settings=s, daemon_cfg=dcfg, store=store2, bridge=bridge2,
        now_fn=lambda: clock[0], sleep_fn=lambda _: None,
    )
    await daemon2.tick_once()
    c2 = store2.get_cycle(2026, 50, "PAPER")
    assert c2 is not None and c2["state"] == "SKIPPED_SIGNAL"
    daemon2.close()
