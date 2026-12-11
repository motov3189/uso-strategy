"""Schwab gateway bridge, chasing-limit order executor, and OCC-exact reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

import httpx
from schwab_client.gateway import GatewayMarketClient, GatewayOptions
from schwab_client.gateway_trading import GatewayTradingClient
from schwab_client.orders import (
    format_futures_price,
    futures_bracket_order,
    futures_single_order,
    option_single_limit_order,
    vertical_put_credit_spread_close,
    vertical_put_credit_spread_open,
)

from . import SYMBOL
from .calendar import ET
from .config import Settings, config_dir
from .engine import ContractPlan, DailyBar, FuturesPlan, SizingResult
from .store import StateStore

FILLED_STATUSES = frozenset({"FILLED"})
DEAD_STATUSES = frozenset({"CANCELED", "CANCELLED", "REJECTED", "EXPIRED"})


def load_gateway_options(explicit_path: Path | None = None) -> GatewayOptions:
    """Load schwab-gateway connection options from uso-strategy config or gateway fallback."""
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    candidates.append(config_dir() / "gateway.json")
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    candidates.append(xdg / "schwab-gateway" / "gateway.json")
    for p in candidates:
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    token = str(raw.get("token") or "").strip()
                    port = raw.get("port")
                    url = str(raw.get("url") or (f"http://127.0.0.1:{port}" if port else "http://127.0.0.1:8791")).rstrip("/")
                    if token:
                        return GatewayOptions(backend="gateway", url=url, token=token)
            except (OSError, ValueError, TypeError):
                continue
    return GatewayOptions.load()


class GatewayBridge:
    """Thin adapter around schwab-gateway HTTP APIs."""

    def __init__(self, options: GatewayOptions | None = None):
        self.options = options or load_gateway_options()
        self.market = GatewayMarketClient(self.options)
        self.trading = GatewayTradingClient(self.options)
        self._http = httpx.Client(timeout=20, trust_env=False)
        self._pace_lock = threading.Lock()
        self._last_gw_end_ts = 0.0

    def _call_gw(self, fn: Callable[[], Any], *, min_interval: float = 0.56) -> Any:
        """Serialize schwab-gateway calls with >=560ms gap AFTER each response completes."""
        with self._pace_lock:
            wait = min_interval - (time.monotonic() - self._last_gw_end_ts)
            if wait > 0:
                time.sleep(wait)
            try:
                return fn()
            finally:
                self._last_gw_end_ts = time.monotonic()

    def close(self) -> None:
        self.market.close()
        self.trading.close()
        self._http.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.options.token}"} if self.options.token else {}

    def health(self, configured_account_hash: str = "", *, s2_symbol: str = "/MCL", tv_account: str = "") -> dict[str, Any]:
        info: dict[str, Any] = {
            "gateway_url": self.options.url,
            "connected": False,
            "authorized": False,
            "trading_enabled": False,
            "uso_whitelisted": False,
            "s2_whitelisted": False,
            "futures_broker": "tradovate",
            "tradovate_authorized": False,
            "tradovate_env": "",
            "tradovate_account": tv_account or "",
            "tradovate_nlv": None,
            "account_hash": configured_account_hash or "",
            "account_nlv": None,
            "accounts": [],
            "error": None,
        }
        try:
            r_st = self._call_gw(lambda: self._http.get(self.options.url + "/status", headers=self._headers()))
            if r_st.status_code != 200:
                info["error"] = f"网关 /status HTTP {r_st.status_code}"
                return info
            st = r_st.json()
            info["connected"] = True
            info["authorized"] = bool(st.get("authorized"))
            r_set = self._call_gw(lambda: self._http.get(self.options.url + "/settings", headers=self._headers()))
            if r_set.status_code == 200:
                sdata = r_set.json().get("settings") or r_set.json().get("data") or r_set.json()
                info["trading_enabled"] = bool(sdata.get("trading_enabled"))
                info["futures_broker"] = str(sdata.get("futures_broker") or "tradovate")
                wl = [str(x).upper() for x in (sdata.get("whitelist") or [])]
                info["uso_whitelisted"] = SYMBOL in wl
                s2_u = s2_symbol.upper()
                info["s2_whitelisted"] = (s2_u in wl) or (s2_u.lstrip("/") in wl)
            try:
                tv_st = self._call_gw(self.trading.tradovate_status)
                info["tradovate_authorized"] = bool(tv_st.get("authorized"))
                info["tradovate_env"] = str(tv_st.get("env") or "")
                if not info["tradovate_account"] and tv_st.get("account_name"):
                    info["tradovate_account"] = str(tv_st["account_name"])
                if info["tradovate_authorized"]:
                    tv_accts = self._call_gw(lambda: self.trading.tradovate_accounts(cash_balance=True))
                    target_tv = info["tradovate_account"]
                    chosen = None
                    for a in tv_accts or []:
                        if isinstance(a, dict) and (not target_tv or str(a.get("name") or "") == target_tv):
                            chosen = a
                            break
                    if chosen is None and tv_accts and isinstance(tv_accts[0], dict):
                        chosen = tv_accts[0]
                    if chosen is not None:
                        cb = chosen.get("cashBalance") if isinstance(chosen.get("cashBalance"), dict) else {}
                        nlv_v = cb.get("netLiq") if cb.get("netLiq") is not None else chosen.get("netLiq")
                        if nlv_v is not None:
                            info["tradovate_nlv"] = round(float(nlv_v), 2)
            except Exception:
                pass
            if info["authorized"]:
                try:
                    accts = self._call_gw(lambda: self.trading.get("/accounts"))
                    parsed_accts = []
                    for a in accts or []:
                        sec = a.get("securitiesAccount") if isinstance(a, dict) else None
                        if isinstance(sec, dict):
                            bal = sec.get("currentBalances") or sec.get("initialBalances") or {}
                            nlv = bal.get("liquidationValue")
                            acct_num = str(sec.get("accountNumber") or "")
                            parsed_accts.append({
                                "account_number": acct_num,
                                "hash": acct_num,
                                "nlv": float(nlv) if nlv is not None else None,
                            })
                        elif isinstance(a, dict):
                            acct_num = str(a.get("accountNumber") or a.get("account_number") or a.get("hashValue") or "")
                            parsed_accts.append({
                                "account_number": acct_num,
                                "hash": acct_num,
                                "nlv": float(a["liquidationValue"]) if a.get("liquidationValue") is not None else None,
                            })
                    info["accounts"] = parsed_accts
                    if not info["account_hash"] and len(parsed_accts) == 1:
                        info["account_hash"] = parsed_accts[0]["account_number"]
                    for a in parsed_accts:
                        if a["hash"] == info["account_hash"] or a["account_number"] == info["account_hash"]:
                            info["account_nlv"] = a["nlv"]
                            break
                except Exception as exc:
                    info["error"] = f"读取账户失败：{exc}"
        except Exception as exc:
            info["error"] = f"无法连接 schwab-gateway：{exc}"
        return info

    def fetch_daily_bars(self, symbol: str = SYMBOL) -> list[DailyBar]:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 60 * 86400 * 1000
        payload = self._call_gw(lambda: self.market.get("/pricehistory", {
            "symbol": symbol,
            "periodType": "year",
            "frequencyType": "daily",
            "frequency": "1",
            "startDate": str(start_ms),
            "endDate": str(now_ms),
        }))
        candles = payload.get("candles") or []
        by_date: dict[str, tuple[int, DailyBar]] = {}
        for c in candles:
            dt_ms = c.get("datetime")
            if dt_ms is None:
                continue
            d_str = datetime.fromtimestamp(dt_ms / 1000.0, tz=ET).date().isoformat()
            bar = DailyBar(
                date=d_str,
                open=float(c["open"]),
                high=float(c["high"]),
                low=float(c["low"]),
                close=float(c["close"]),
                volume=int(c.get("volume") or 0),
            )
            prev = by_date.get(d_str)
            if prev is None or int(dt_ms) >= prev[0]:
                by_date[d_str] = (int(dt_ms), bar)
        return [by_date[k][1] for k in sorted(by_date.keys())]

    def fetch_futures_quote(self, symbol: str) -> tuple[str, float, float, float]:
        """Return (resolved_symbol, mid_or_last, bid, ask) for /MCL or /CL via schwab-gateway."""
        payload = self._call_gw(lambda: self.market.get("/quotes", {"symbols": symbol, "fields": "quote,reference"}))
        resolved_sym = symbol
        entry = payload.get(symbol)
        if not isinstance(entry, dict) and payload:
            resolved_sym, entry = next(iter(payload.items()))
        q = entry.get("quote") if isinstance(entry, dict) else {}
        if not isinstance(q, dict):
            q = {}
        bid = float(q.get("bidPrice") or 0.0)
        ask = float(q.get("askPrice") or 0.0)
        last = float(q.get("lastPrice") or q.get("mark") or q.get("closePrice") or 0.0)
        px = round((bid + ask) / 2.0, 2) if (bid > 0 and ask >= bid) else round(last, 2)
        if px <= 0:
            raise RuntimeError(f"无法解析期货 {symbol} 实时价格：{payload!r}")
        return resolved_sym, px, bid, ask

    def tradovate_place_order(self, order: dict, *, account: str | None = None) -> dict:
        return self._call_gw(lambda: self.trading.tradovate_place_order(order, account=account or None))

    def tradovate_get_order(self, order_id: str | int) -> dict:
        return self._call_gw(lambda: self.trading.tradovate_get_order(order_id))

    def tradovate_cancel_order(self, order_id: str | int) -> dict:
        return self._call_gw(lambda: self.trading.tradovate_cancel_order(order_id))

    def tradovate_positions(self, *, account: str | None = None) -> list[dict]:
        return self._call_gw(lambda: self.trading.tradovate_positions(account=account or None))

    def tradovate_orders(self, *, account: str | None = None) -> list[dict]:
        return self._call_gw(lambda: self.trading.tradovate_orders(account=account or None))

    def fetch_spot_price(self) -> float:
        payload = self._call_gw(lambda: self.market.get("/quotes", {"symbols": SYMBOL, "fields": "quote"}))
        entry = payload.get(SYMBOL) or {}
        q = entry.get("quote") if isinstance(entry, dict) else {}
        if not isinstance(q, dict):
            q = {}
        bid = float(q.get("bidPrice") or 0.0)
        ask = float(q.get("askPrice") or 0.0)
        last = float(q.get("lastPrice") or q.get("mark") or q.get("closePrice") or 0.0)
        if bid > 0 and ask > bid:
            return round((bid + ask) / 2.0, 4)
        if last > 0:
            return last
        raise RuntimeError(f"无法解析 USO 实时价格：{payload!r}")

    def fetch_option_chain(
        self,
        contract_type: str,
        from_date: date,
        to_date: date,
        strike_count: int = 24,
    ) -> dict:
        return self._call_gw(lambda: self.market.get_option_chain(
            SYMBOL,
            contractType=contract_type.upper(),
            strikeCount=strike_count,
            includeUnderlyingQuote="true",
            fromDate=from_date.isoformat(),
            toDate=to_date.isoformat(),
        ))

    def fetch_option_quotes(self, symbols: list[str]) -> dict[str, dict[str, float]]:
        clean = [s for s in symbols if s]
        if not clean:
            return {}
        payload = self._call_gw(lambda: self.market.get("/quotes", {"symbols": ",".join(clean), "fields": "quote"}))
        result: dict[str, dict[str, float]] = {}
        for sym in clean:
            entry = payload.get(sym) or {}
            q = entry.get("quote") if isinstance(entry, dict) else {}
            if not isinstance(q, dict):
                q = {}
            bid = float(q.get("bidPrice") or 0.0)
            ask = float(q.get("askPrice") or 0.0)
            mark = float(q.get("mark") or ((bid + ask) / 2.0 if ask > 0 else 0.0))
            result[sym] = {"bid": bid, "ask": ask, "mark": mark}
        return result

    def preview_order(self, account_hash: str, order_spec: dict) -> dict:
        return self._call_gw(lambda: self.trading.preview_order(account_hash, order_spec))

    def place_order(self, account_hash: str, order_spec: dict) -> dict:
        return self._call_gw(lambda: self.trading.place_order(account_hash, order_spec))

    def get_order(self, account_hash: str, order_id: str) -> dict:
        return self._call_gw(lambda: self.trading.get_order(account_hash, order_id))

    def cancel_order(self, account_hash: str, order_id: str) -> dict:
        return self._call_gw(lambda: self.trading.cancel_order(account_hash, order_id))

    def positions(self, account_hash: str) -> list[dict]:
        data = self._call_gw(lambda: self.trading.get("/positions", {"account": account_hash}))
        if isinstance(data, dict):
            sec = data.get("securitiesAccount")
            if isinstance(sec, dict) and isinstance(sec.get("positions"), list):
                return list(sec["positions"])
            return list(data.get("positions") or [])
        return list(data or [])

    def orders(self, account_hash: str) -> list[dict]:
        data = self._call_gw(lambda: self.trading.get("/orders", {"account": account_hash}))
        if isinstance(data, dict):
            return list(data.get("orders") or [])
        return list(data or [])


def _extract_order_id(resp: dict) -> str:
    for key in ("order_id", "orderId", "id"):
        if resp.get(key):
            return str(resp[key])
    data = resp.get("data")
    if isinstance(data, dict):
        for key in ("order_id", "orderId", "id"):
            if data.get(key):
                return str(data[key])
    return ""


def _extract_fill_price(order_obj: dict, fallback: float) -> float:
    for key in ("avgFillPrice", "averagePrice", "fillPrice", "price"):
        val = order_obj.get(key)
        if val is not None:
            try:
                f = float(val)
                if f > 0:
                    return round(f, 4)
            except (TypeError, ValueError):
                pass
    acts = order_obj.get("orderActivityCollection") or []
    for act in acts:
        legs = act.get("executionLegs") or []
        if len(legs) == 1 and legs[0].get("price"):
            return round(float(legs[0]["price"]), 4)
        if len(legs) == 2 and legs[0].get("price") and legs[1].get("price"):
            return round(abs(float(legs[0]["price"]) - float(legs[1]["price"])), 4)
    return round(fallback, 4)


def _round_penny(price: float) -> float:
    return max(0.01, round(price, 2))


@dataclass
class ExecutionResult:
    ok: bool
    state: str
    fill_price: float | None = None
    single_leg_closed: bool = False
    detail: str = ""


class OrderExecutor:
    """Executes opens, chasing-limit closes (with worthless-long-leg fallback), and OCC reconciliation."""

    def __init__(
        self,
        bridge: Any,
        store: StateStore,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = lambda: datetime.now(ET),
    ):
        self.bridge = bridge
        self.store = store
        self._sleep = sleep_fn
        self._now = now_fn

    @staticmethod
    def build_open_spec(plan: ContractPlan, contracts: int, limit_price: float) -> dict:
        px = _round_penny(limit_price)
        if plan.strategy_type == "bull_put_spread":
            assert plan.short_symbol is not None
            return vertical_put_credit_spread_open(plan.short_symbol, plan.long_symbol, contracts, px)
        return option_single_limit_order(plan.long_symbol, contracts, "BUY_TO_OPEN", px)

    @staticmethod
    def build_close_spec(cycle: dict, limit_price: float, *, single_leg: bool = False) -> dict:
        px = _round_penny(limit_price)
        qty = int(cycle["contracts"])
        if cycle["strategy_type"] == "bull_put_spread":
            if single_leg:
                return option_single_limit_order(cycle["short_symbol"], qty, "BUY_TO_CLOSE", px)
            return vertical_put_credit_spread_close(cycle["short_symbol"], cycle["long_symbol"], qty, px)
        return option_single_limit_order(cycle["long_symbol"], qty, "SELL_TO_CLOSE", px)

    def execute_open(
        self,
        *,
        cycle_id: int,
        plan: ContractPlan,
        sizing: SizingResult,
        settings: Settings,
        account_hash: str,
        mode: str | None = None,
    ) -> ExecutionResult:
        run_mode = (mode or settings.mode).upper()
        base_px = _round_penny(plan.combo_mid + settings.initial_price_offset)

        if run_mode == "DRY_RUN":
            self.store.update_cycle(
                cycle_id,
                state="SKIPPED_DRY_RUN",
                expiration=plan.expiration,
                short_symbol=plan.short_symbol,
                short_strike=plan.short_strike,
                long_symbol=plan.long_symbol,
                long_strike=plan.long_strike,
                contracts=sizing.contracts,
                risk_budget_usd=sizing.risk_budget_usd,
                actual_max_risk_usd=sizing.actual_max_risk_usd,
                plan_json=json.dumps(plan.to_dict(), ensure_ascii=False),
                skip_reason="DRY_RUN_OBSERVE_ONLY",
            )
            self.store.add_event(
                "INFO", "dry_run",
                f"[观察模式] 满足条件，拟开 {plan.strategy_type} {sizing.contracts} 手 @ ${base_px:.2f}（未发单）。",
            )
            return ExecutionResult(True, "SKIPPED_DRY_RUN", base_px, detail="DRY_RUN")

        if run_mode == "PAPER":
            # Actual 1R based on filled credit/debit
            if plan.strategy_type == "bull_put_spread":
                actual_risk = round(((plan.width_usd - base_px) * 100.0) * sizing.contracts, 2)
            else:
                actual_risk = round(base_px * 100.0 * sizing.contracts, 2)
            self.store.record_order_attempt(
                cycle_id=cycle_id, side="OPEN", status="FILLED",
                order_type="PAPER_LIMIT", limit_price=base_px,
                quantity=sizing.contracts, fill_price=base_px,
                detail="模拟盘按真实盘口 Mid 成交",
            )
            self.store.update_cycle(
                cycle_id,
                state="OPEN",
                expiration=plan.expiration,
                short_symbol=plan.short_symbol,
                short_strike=plan.short_strike,
                long_symbol=plan.long_symbol,
                long_strike=plan.long_strike,
                contracts=sizing.contracts,
                risk_budget_usd=sizing.risk_budget_usd,
                actual_max_risk_usd=actual_risk,
                entry_price=base_px,
                opened_at=self._now().isoformat(timespec="seconds"),
                plan_json=json.dumps(plan.to_dict(), ensure_ascii=False),
                skip_reason=None,
            )
            self.store.add_event(
                "INFO", "paper_fill",
                f"[模拟盘] 开仓成交：{plan.strategy_type} {sizing.contracts} 手 @ ${base_px:.2f}（1R=${actual_risk:.2f}）。",
            )
            return ExecutionResult(True, "OPEN", base_px, detail="PAPER_FILLED")

        # LIVE chasing limit execution
        if not account_hash:
            self.store.update_cycle(cycle_id, state="ERROR_PAUSED", last_error="缺少 Schwab account_hash。")
            return ExecutionResult(False, "ERROR_PAUSED", detail="缺少 account_hash")

        self.store.update_cycle(
            cycle_id,
            state="ENTERING",
            expiration=plan.expiration,
            short_symbol=plan.short_symbol,
            short_strike=plan.short_strike,
            long_symbol=plan.long_symbol,
            long_strike=plan.long_strike,
            contracts=sizing.contracts,
            risk_budget_usd=sizing.risk_budget_usd,
            actual_max_risk_usd=sizing.actual_max_risk_usd,
            plan_json=json.dumps(plan.to_dict(), ensure_ascii=False),
            skip_reason=None,
        )

        is_credit = plan.strategy_type == "bull_put_spread"
        deadline = time.monotonic() + settings.entry_timeout_sec
        step_idx = 0
        max_steps = max(0, int(round(settings.entry_max_chase_usd / settings.chase_step_usd)))

        while True:
            delta = min(step_idx, max_steps) * settings.chase_step_usd
            limit_px = _round_penny(base_px - delta if is_credit else base_px + delta)
            if is_credit and limit_px < settings.min_credit_usd:
                self.store.update_cycle(cycle_id, state="SKIPPED_UNFILLED", skip_reason="CHASE_BELOW_MIN_CREDIT")
                self.store.add_event("WARN", "open_unfilled", f"追价后低于最低权利金 ${settings.min_credit_usd:.2f}，放弃开仓。")
                return ExecutionResult(False, "SKIPPED_UNFILLED", detail="低于最低权利金")

            spec = self.build_open_spec(plan, sizing.contracts, limit_px)
            try:
                resp = self.bridge.place_order(account_hash, spec)
                oid = _extract_order_id(resp)
                self.store.record_order_attempt(
                    cycle_id=cycle_id, side="OPEN", broker_order_id=oid,
                    order_type=spec["orderType"], limit_price=limit_px,
                    quantity=sizing.contracts, status="SUBMITTED", payload=spec,
                )
            except Exception as exc:
                self.store.record_order_attempt(
                    cycle_id=cycle_id, side="OPEN", order_type=spec["orderType"],
                    limit_price=limit_px, quantity=sizing.contracts,
                    status="ERROR", detail=str(exc), payload=spec,
                )
                self.store.update_cycle(cycle_id, state="ERROR_PAUSED", last_error=str(exc))
                self.store.add_event("ERROR", "open_error", f"实盘开仓下单失败：{exc}")
                return ExecutionResult(False, "ERROR_PAUSED", detail=str(exc))

            # Wait one chase interval, checking status
            self._sleep(settings.chase_interval_sec)
            try:
                status_obj = self.bridge.get_order(account_hash, oid) if oid else {}
                st = str(status_obj.get("status") or "").upper()
            except Exception as exc:
                st = "UNKNOWN"
                status_obj = {"error": str(exc)}

            if st in FILLED_STATUSES:
                fill_px = _extract_fill_price(status_obj, limit_px)
                actual_risk = (
                    round(((plan.width_usd - fill_px) * 100.0) * sizing.contracts, 2)
                    if is_credit else round(fill_px * 100.0 * sizing.contracts, 2)
                )
                self.store.record_order_attempt(
                    cycle_id=cycle_id, side="OPEN", broker_order_id=oid,
                    order_type=spec["orderType"], limit_price=limit_px,
                    quantity=sizing.contracts, status="FILLED", fill_price=fill_px,
                )
                self.store.update_cycle(
                    cycle_id, state="OPEN", entry_price=fill_px,
                    actual_max_risk_usd=actual_risk,
                    opened_at=self._now().isoformat(timespec="seconds"),
                )
                self.store.add_event(
                    "INFO", "live_open_fill",
                    f"[实盘] 开仓成交：{plan.strategy_type} {sizing.contracts} 手 @ ${fill_px:.2f}（1R=${actual_risk:.2f}）。",
                )
                return ExecutionResult(True, "OPEN", fill_px, detail="LIVE_FILLED")

            # Not filled -> cancel before chasing or timing out
            if oid and st not in DEAD_STATUSES:
                try:
                    self.bridge.cancel_order(account_hash, oid)
                    self.store.record_order_attempt(
                        cycle_id=cycle_id, side="OPEN", broker_order_id=oid,
                        limit_price=limit_px, quantity=sizing.contracts, status="CANCELED",
                    )
                except Exception as exc:
                    # Re-check in case filled right during cancel
                    try:
                        recheck = self.bridge.get_order(account_hash, oid)
                        if str(recheck.get("status") or "").upper() in FILLED_STATUSES:
                            fill_px = _extract_fill_price(recheck, limit_px)
                            self.store.update_cycle(
                                cycle_id, state="OPEN", entry_price=fill_px,
                                opened_at=self._now().isoformat(timespec="seconds"),
                            )
                            return ExecutionResult(True, "OPEN", fill_px, detail="FILLED_DURING_CANCEL")
                    except Exception:
                        pass
                    self.store.update_cycle(cycle_id, state="ERROR_PAUSED", last_error=f"撤单失败：{exc}")
                    return ExecutionResult(False, "ERROR_PAUSED", detail=str(exc))

            step_idx += 1
            if time.monotonic() >= deadline or step_idx > max_steps:
                self.store.update_cycle(cycle_id, state="SKIPPED_UNFILLED", skip_reason="ENTRY_TIMEOUT_UNFILLED")
                self.store.add_event("WARN", "open_unfilled", "实盘开仓限价追价超时未成交，已撤单跳过本周。")
                return ExecutionResult(False, "SKIPPED_UNFILLED", detail="开仓超时未成交")

    def _finalize_close(
        self,
        cycle: dict,
        exit_px: float,
        reason: str,
        *,
        single_leg: bool,
    ) -> ExecutionResult:
        qty = int(cycle["contracts"])
        entry_px = float(cycle["entry_price"])
        max_risk = float(cycle["actual_max_risk_usd"])
        if cycle["strategy_type"] == "bull_put_spread":
            pnl_usd = round((entry_px - exit_px) * 100.0 * qty, 2)
        else:
            pnl_usd = round((exit_px - entry_px) * 100.0 * qty, 2)
        pnl_r = round(pnl_usd / max_risk, 4) if max_risk > 0 else 0.0
        final_state = "SHORT_CLOSED_LONG_EXPIRING" if single_leg else "CLOSED"
        self.store.update_cycle(
            cycle["id"],
            state=final_state,
            exit_price=exit_px,
            exit_reason=reason,
            realized_pnl_usd=pnl_usd,
            realized_pnl_r=pnl_r,
            closed_at=self._now().isoformat(timespec="seconds"),
        )
        self.store.add_event(
            "INFO", "position_closed",
            f"[{cycle['mode']}] 平仓完成（{reason}{' · 单腿买平空头' if single_leg else ''}）：平仓价 ${exit_px:.2f}，盈亏 ${pnl_usd:+.2f}（{pnl_r:+.2f}R）。",
        )
        return ExecutionResult(True, final_state, exit_px, single_leg_closed=single_leg, detail=reason)

    def execute_close(
        self,
        *,
        cycle: dict,
        current_mark: float,
        short_ask: float | None,
        long_bid: float | None,
        reason: str,
        forced: bool,
        use_single_leg: bool,
        settings: Settings,
        account_hash: str,
        session_close_et: datetime | None = None,
    ) -> ExecutionResult:
        mode = str(cycle["mode"]).upper()
        is_spread = cycle["strategy_type"] == "bull_put_spread"

        if mode == "PAPER":
            px = _round_penny(short_ask if (is_spread and use_single_leg and short_ask) else current_mark)
            self.store.record_order_attempt(
                cycle_id=cycle["id"], side="CLOSE", status="FILLED",
                order_type="PAPER_CLOSE", limit_price=px,
                quantity=int(cycle["contracts"]), fill_price=px,
                single_leg=use_single_leg, detail=reason,
            )
            return self._finalize_close(cycle, px, reason, single_leg=use_single_leg)

        if mode != "LIVE":
            return ExecutionResult(False, cycle["state"], detail=f"模式 {mode} 无需平仓")

        if not account_hash:
            self.store.update_cycle(cycle["id"], state="ERROR_PAUSED", last_error="平仓缺少 account_hash")
            return ExecutionResult(False, "ERROR_PAUSED", detail="缺少 account_hash")

        self.store.update_cycle(cycle["id"], state="CLOSING")
        width_cap = (
            abs(float(cycle["short_strike"]) - float(cycle["long_strike"]))
            if is_spread and cycle.get("short_strike") and cycle.get("long_strike")
            else 999.0
        )

        # Single-leg fallback when long put bid == 0 or near close (<=10 min)
        single_leg = bool(is_spread and use_single_leg)
        max_chase = settings.exit_max_chase_usd if (forced or reason == "STOP_LOSS") else settings.entry_max_chase_usd
        max_steps = max(1, int(round(max_chase / settings.chase_step_usd)))
        step_idx = 0

        while True:
            now_et = self._now().astimezone(ET)
            if forced and session_close_et is not None:
                rem_sec = (session_close_et - now_et).total_seconds()
                if rem_sec <= 60:
                    self.store.update_cycle(cycle["id"], state="ERROR_PAUSED", last_error="收盘前 1 分钟强平仍未成交，请立即人工检查！")
                    self.store.add_event("ERROR", "close_urgent", "紧急告警：收盘前 1 分钟强平单仍未成交，已进入 ERROR_PAUSED！")
                    return ExecutionResult(False, "ERROR_PAUSED", detail="收盘前 1 分钟强平未成")
                if is_spread and not single_leg and rem_sec <= 600:
                    single_leg = True
                    self.store.add_event("WARN", "single_leg_fallback", "距收盘 ≤10 分钟组合单未成，自动退化为单腿 BUY_TO_CLOSE 买平空头 Put。")

            # Refresh live quotes if possible for re-pegging
            cur_mark = current_mark
            cur_short_ask = short_ask
            cur_long_bid = long_bid
            try:
                syms = [s for s in (cycle.get("short_symbol"), cycle.get("long_symbol")) if s]
                qmap = self.bridge.fetch_option_quotes(syms)
                if is_spread and cycle["short_symbol"] in qmap and cycle["long_symbol"] in qmap:
                    sq = qmap[cycle["short_symbol"]]
                    lq = qmap[cycle["long_symbol"]]
                    cur_short_ask = sq["ask"] if sq["ask"] > 0 else cur_short_ask
                    cur_long_bid = lq["bid"]
                    cur_mark = max(0.01, sq["mark"] - lq["mark"])
                    if forced and cur_long_bid <= 0.0 and not single_leg:
                        single_leg = True
                        self.store.add_event("WARN", "single_leg_fallback", "保护长腿 Bid=$0.00，自动退化为单腿买平空头 Put。")
                elif not is_spread and cycle["long_symbol"] in qmap:
                    lq = qmap[cycle["long_symbol"]]
                    cur_mark = lq["mark"] if lq["mark"] > 0 else cur_mark
            except Exception:
                pass

            if is_spread:
                if single_leg:
                    base_close = cur_short_ask if (cur_short_ask and cur_short_ask > 0) else cur_mark
                else:
                    base_close = cur_mark
                # Final 5 minutes: peg directly to live natural Ask (capped at spread width)
                in_final_5m = bool(forced and session_close_et and (session_close_et - now_et).total_seconds() <= 300)
                if in_final_5m and cur_short_ask and cur_short_ask > 0:
                    nat = cur_short_ask if single_leg else max(0.01, cur_short_ask - (cur_long_bid or 0.0))
                    limit_px = _round_penny(min(width_cap, nat))
                else:
                    limit_px = _round_penny(min(width_cap, base_close + step_idx * settings.chase_step_usd))
            else:
                # Selling Long Call: step price down toward natural bid
                limit_px = _round_penny(max(0.01, cur_mark - step_idx * settings.chase_step_usd))

            spec = self.build_close_spec(cycle, limit_px, single_leg=single_leg)
            try:
                resp = self.bridge.place_order(account_hash, spec)
                oid = _extract_order_id(resp)
                self.store.record_order_attempt(
                    cycle_id=cycle["id"], side="CLOSE", broker_order_id=oid,
                    order_type=spec["orderType"], limit_price=limit_px,
                    quantity=int(cycle["contracts"]), status="SUBMITTED",
                    single_leg=single_leg, detail=reason, payload=spec,
                )
            except Exception as exc:
                self.store.record_order_attempt(
                    cycle_id=cycle["id"], side="CLOSE", order_type=spec["orderType"],
                    limit_price=limit_px, quantity=int(cycle["contracts"]),
                    status="ERROR", single_leg=single_leg, detail=str(exc),
                )
                if not forced:
                    self.store.update_cycle(cycle["id"], state="OPEN", last_error=str(exc))
                    return ExecutionResult(False, "OPEN", detail=str(exc))
                self.store.update_cycle(cycle["id"], state="ERROR_PAUSED", last_error=str(exc))
                return ExecutionResult(False, "ERROR_PAUSED", detail=str(exc))

            self._sleep(settings.chase_interval_sec)
            try:
                status_obj = self.bridge.get_order(account_hash, oid) if oid else {}
                st = str(status_obj.get("status") or "").upper()
            except Exception:
                st = "UNKNOWN"
                status_obj = {}

            if st in FILLED_STATUSES:
                fill_px = _extract_fill_price(status_obj, limit_px)
                self.store.record_order_attempt(
                    cycle_id=cycle["id"], side="CLOSE", broker_order_id=oid,
                    order_type=spec["orderType"], limit_price=limit_px,
                    quantity=int(cycle["contracts"]), status="FILLED",
                    fill_price=fill_px, single_leg=single_leg, detail=reason,
                )
                return self._finalize_close(cycle, fill_px, reason, single_leg=single_leg)

            if oid and st not in DEAD_STATUSES:
                try:
                    self.bridge.cancel_order(account_hash, oid)
                except Exception:
                    pass

            step_idx += 1
            if not forced and step_idx > max_steps:
                # Non-forced intraday exit timed out -> return to OPEN (daemon applies 60s cooldown)
                self.store.update_cycle(cycle["id"], state="OPEN")
                self.store.add_event("WARN", "close_rearm", f"{reason} 追价未成，已撤单并在冷却后重新评估。")
                return ExecutionResult(False, "OPEN", detail="CLOSE_REARM_COOLDOWN")

    def reconcile_live_cycles(self, account_hash: str) -> list[str]:
        """Reconcile active LIVE cycles strictly by tracked OCC symbols (ignores other USO options)."""
        notes: list[str] = []
        cycles = [
            c for c in self.store.find_live_reconcilable_cycles()
            if c.get("strategy_type") != "futures_long"
        ]
        if not cycles or not account_hash:
            return notes

        positions = self.bridge.positions(account_hash)
        pos_qty: dict[str, int] = {}
        for p in positions:
            inst = p.get("instrument") if isinstance(p, dict) else {}
            if not isinstance(inst, dict):
                continue
            sym = str(inst.get("symbol") or "").strip().upper()
            if not sym:
                continue
            long_q = int(round(float(p.get("longQuantity") or 0)))
            short_q = int(round(float(p.get("shortQuantity") or 0)))
            pos_qty[sym] = long_q - short_q

        for c in cycles:
            if c["state"] == "SHORT_CLOSED_LONG_EXPIRING":
                # Only expecting short leg == 0; long leg may be 0 (expired) or +contracts
                s_q = pos_qty.get(c["short_symbol"] or "", 0)
                if s_q == 0:
                    continue
                msg = f"{c['week_key']} 对账异常：空头腿 {c['short_symbol']} 预期已平但仍有 {s_q} 手。"
                self.store.update_cycle(c["id"], state="ERROR_PAUSED", last_error=msg)
                self.store.add_event("ERROR", "reconcile_mismatch", msg)
                notes.append(msg)
                continue

            qty = int(c["contracts"] or 0)
            if c["strategy_type"] == "bull_put_spread":
                s_sym = c["short_symbol"]
                l_sym = c["long_symbol"]
                s_q = pos_qty.get(s_sym, 0)
                l_q = pos_qty.get(l_sym, 0)
                if s_q == -qty and l_q == qty:
                    continue  # exact match
                if s_q == 0 and l_q == 0:
                    # Clean external manual close in Schwab/TOS
                    self.store.update_cycle(
                        c["id"], state="CLOSED_EXTERNALLY",
                        exit_reason="MANUAL_EXTERNAL_CLOSE",
                        closed_at=self._now().isoformat(timespec="seconds"),
                    )
                    msg = f"{c['week_key']} 追踪合约已在券商端手动平仓，自动记为 CLOSED_EXTERNALLY，下周照常运行。"
                    self.store.add_event("INFO", "reconcile_external_close", msg)
                    notes.append(msg)
                else:
                    msg = (f"{c['week_key']} 持仓不一致（预期空腿 {-qty}/长腿 +{qty}，"
                           f"实际 {s_sym}={s_q}, {l_sym}={l_q}），已暂停并告警。")
                    self.store.update_cycle(c["id"], state="ERROR_PAUSED", last_error=msg)
                    self.store.add_event("ERROR", "reconcile_mismatch", msg)
                    notes.append(msg)
            else:
                l_sym = c["long_symbol"]
                l_q = pos_qty.get(l_sym, 0)
                if l_q == qty:
                    continue
                if l_q == 0:
                    self.store.update_cycle(
                        c["id"], state="CLOSED_EXTERNALLY",
                        exit_reason="MANUAL_EXTERNAL_CLOSE",
                        closed_at=self._now().isoformat(timespec="seconds"),
                    )
                    msg = f"{c['week_key']} Call 合约 {l_sym} 已在券商端手动平仓，记为 CLOSED_EXTERNALLY。"
                    self.store.add_event("INFO", "reconcile_external_close", msg)
                    notes.append(msg)
                else:
                    msg = f"{c['week_key']} Call 持仓数量不一致（预期 {qty}，实际 {l_q}），已暂停。"
                    self.store.update_cycle(c["id"], state="ERROR_PAUSED", last_error=msg)
                    self.store.add_event("ERROR", "reconcile_mismatch", msg)
                    notes.append(msg)
        return notes

    # ── Strategy 2: Crude Oil Futures Execution & Reconciliation (Tradovate) ──

    def execute_futures_open(
        self,
        *,
        cycle_id: int,
        plan: FuturesPlan,
        sizing: SizingResult,
        settings: Settings,
        tv_account: str = "",
        mode: str | None = None,
    ) -> ExecutionResult:
        run_mode = (mode or settings.mode).upper()
        entry_px = round(plan.entry_price, 2)

        if run_mode == "DRY_RUN":
            self.store.update_cycle(
                cycle_id,
                state="SKIPPED_DRY_RUN",
                short_symbol=plan.contract_symbol,
                long_symbol=plan.symbol,
                contracts=sizing.contracts,
                multiplier=plan.multiplier,
                risk_budget_usd=sizing.risk_budget_usd,
                actual_max_risk_usd=sizing.actual_max_risk_usd,
                stop_price=plan.stop_price,
                take_profit_price=plan.take_profit_price,
                plan_json=json.dumps(plan.to_dict(), ensure_ascii=False),
                skip_reason="DRY_RUN_OBSERVE_ONLY",
            )
            self.store.add_event(
                "INFO", "s2_dry_run",
                f"[策略2·观察] 拟做多 {plan.symbol} {sizing.contracts}手 @ ${entry_px:.2f}，止损 {f'${plan.stop_price:.2f}' if plan.stop_price else '无'}（1R=${sizing.actual_max_risk_usd:.2f}）。",
            )
            return ExecutionResult(True, "SKIPPED_DRY_RUN", entry_px, detail="DRY_RUN")

        if run_mode == "PAPER":
            self.store.record_order_attempt(
                cycle_id=cycle_id, side="OPEN", status="FILLED",
                order_type=f"PAPER_{settings.s2_order_type.upper()}", limit_price=entry_px,
                quantity=sizing.contracts, fill_price=entry_px,
                detail=f"策略2模拟开仓 {plan.contract_symbol}",
            )
            self.store.update_cycle(
                cycle_id,
                state="OPEN",
                short_symbol=plan.contract_symbol,
                long_symbol=plan.symbol,
                contracts=sizing.contracts,
                multiplier=plan.multiplier,
                risk_budget_usd=sizing.risk_budget_usd,
                actual_max_risk_usd=sizing.actual_max_risk_usd,
                entry_price=entry_px,
                stop_price=plan.stop_price,
                take_profit_price=plan.take_profit_price,
                opened_at=self._now().isoformat(timespec="seconds"),
                plan_json=json.dumps(plan.to_dict(), ensure_ascii=False),
                skip_reason=None,
            )
            self.store.add_event(
                "INFO", "s2_paper_fill",
                f"[策略2·模拟] 开多 {plan.symbol} {sizing.contracts}手 @ ${entry_px:.2f}，保护止损 {f'${plan.stop_price:.2f}' if plan.stop_price else '无'}。",
            )
            return ExecutionResult(True, "OPEN", entry_px, detail="PAPER_FILLED")

        # LIVE via Tradovate
        self.store.update_cycle(
            cycle_id,
            state="ENTERING",
            short_symbol=plan.contract_symbol,
            long_symbol=plan.symbol,
            contracts=sizing.contracts,
            multiplier=plan.multiplier,
            risk_budget_usd=sizing.risk_budget_usd,
            actual_max_risk_usd=sizing.actual_max_risk_usd,
            stop_price=plan.stop_price,
            take_profit_price=plan.take_profit_price,
            plan_json=json.dumps(plan.to_dict(), ensure_ascii=False),
            skip_reason=None,
        )
        # Attach protective Stop (and optional Limit TP as OCO pair) atomically via Tradovate OSO (/order/placeoso)
        oso_tp_slot: str | None = None
        oso_stop_slot: str | None = None
        if plan.stop_price is not None and plan.take_profit_price is not None:
            spec = futures_bracket_order(
                plan.symbol, "LONG", sizing.contracts,
                take_profit=plan.take_profit_price,
                stop_loss=plan.stop_price,
                entry_type=settings.s2_order_type,
                entry_price=entry_px if settings.s2_order_type == "Limit" else None,
                time_in_force="Day",
                tick=0.01,
            )
            spec["bracket1"]["timeInForce"] = "GTC"
            spec["bracket2"]["timeInForce"] = "GTC"
            oso_tp_slot = "oso1"
            oso_stop_slot = "oso2"
        else:
            spec = futures_single_order(
                plan.symbol, "LONG", sizing.contracts,
                entry_type=settings.s2_order_type,
                entry_price=entry_px if settings.s2_order_type == "Limit" else None,
                time_in_force="Day",
                tick=0.01,
            )
            if plan.stop_price is not None:
                spec["bracket1"] = {
                    "action": "Sell",
                    "orderType": "Stop",
                    "stopPrice": format_futures_price(plan.stop_price, tick=0.01),
                    "timeInForce": "GTC",
                }
                oso_stop_slot = "oso1"
            elif plan.take_profit_price is not None:
                spec["bracket1"] = {
                    "action": "Sell",
                    "orderType": "Limit",
                    "price": format_futures_price(plan.take_profit_price, tick=0.01),
                    "timeInForce": "GTC",
                }
                oso_tp_slot = "oso1"

        tp_oid = ""
        stop_oid = ""
        try:
            resp = self.bridge.tradovate_place_order(spec, account=tv_account or None)
            oid = _extract_order_id(resp)
            data_obj = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            if oso_tp_slot:
                raw_tp = (
                    resp.get(f"{oso_tp_slot}_id")
                    or resp.get(f"{oso_tp_slot}Id")
                    or data_obj.get(f"{oso_tp_slot}Id")
                    or ""
                )
                tp_oid = str(raw_tp).strip()
            if oso_stop_slot:
                raw_stop = (
                    resp.get(f"{oso_stop_slot}_id")
                    or resp.get(f"{oso_stop_slot}Id")
                    or data_obj.get(f"{oso_stop_slot}Id")
                    or ""
                )
                stop_oid = str(raw_stop).strip()
            has_oso = bool(oso_tp_slot or oso_stop_slot)
            self.store.record_order_attempt(
                cycle_id=cycle_id, side="OPEN", broker_order_id=oid,
                order_type=f"{spec['orderType']}+OSO" if has_oso else spec["orderType"],
                limit_price=entry_px,
                quantity=sizing.contracts, status="SUBMITTED", payload=spec,
            )
            if plan.take_profit_price is not None and tp_oid:
                self.store.record_order_attempt(
                    cycle_id=cycle_id, side="TP", broker_order_id=tp_oid,
                    order_type="Limit(OCO)" if stop_oid else "Limit(OSO)",
                    limit_price=plan.take_profit_price,
                    quantity=sizing.contracts, status="WORKING",
                    detail=f"随入场单原子提交 GTC TP @ ${plan.take_profit_price:.2f}",
                )
            if plan.stop_price is not None and stop_oid:
                self.store.record_order_attempt(
                    cycle_id=cycle_id, side="STOP", broker_order_id=stop_oid,
                    order_type="Stop(OCO)" if tp_oid else "Stop(OSO)",
                    limit_price=plan.stop_price,
                    quantity=sizing.contracts, status="WORKING",
                    detail=f"随入场单原子提交 GTC Stop @ ${plan.stop_price:.2f}",
                )
        except Exception as exc:
            self.store.record_order_attempt(
                cycle_id=cycle_id, side="OPEN", order_type=spec["orderType"],
                limit_price=entry_px, quantity=sizing.contracts, status="ERROR", detail=str(exc),
            )
            self.store.update_cycle(cycle_id, state="ERROR_PAUSED", last_error=str(exc))
            self.store.add_event("ERROR", "s2_open_error", f"[策略2·实盘] 期货下单失败：{exc}")
            return ExecutionResult(False, "ERROR_PAUSED", detail=str(exc))

        # Poll for fill
        fill_px = entry_px
        filled = False
        for _ in range(max(1, settings.entry_timeout_sec // max(5, settings.chase_interval_sec))):
            self._sleep(min(5, settings.chase_interval_sec))
            try:
                st_obj = self.bridge.tradovate_get_order(oid) if oid else {}
                st = str(st_obj.get("ordStatus") or st_obj.get("status") or "").upper()
                if st in FILLED_STATUSES:
                    fill_px = _extract_fill_price(st_obj, entry_px)
                    filled = True
                    break
                if st in DEAD_STATUSES:
                    break
            except Exception:
                continue

        if not filled:
            if oid:
                try:
                    self.bridge.tradovate_cancel_order(oid)
                except Exception:
                    pass
            self.store.update_cycle(cycle_id, state="SKIPPED_UNFILLED", skip_reason="FUTURES_OPEN_UNFILLED")
            self.store.add_event("WARN", "s2_unfilled", f"[策略2] {plan.symbol} 开仓未成交已撤单。")
            return ExecutionResult(False, "SKIPPED_UNFILLED", detail="期货开仓未成交")

        # Fallback: only if stop_price is configured and broker did not return an OSO stop order id
        if plan.stop_price is not None and not stop_oid:
            sl_spec = {
                "action": "Sell",
                "symbol": plan.symbol,
                "orderQty": sizing.contracts,
                "orderType": "Stop",
                "stopPrice": format_futures_price(plan.stop_price, tick=0.01),
                "timeInForce": "GTC",
                "isAutomated": True,
            }
            try:
                sl_resp = self.bridge.tradovate_place_order(sl_spec, account=tv_account or None)
                stop_oid = _extract_order_id(sl_resp)
                self.store.record_order_attempt(
                    cycle_id=cycle_id, side="STOP", broker_order_id=stop_oid,
                    order_type="Stop", limit_price=plan.stop_price,
                    quantity=sizing.contracts, status="WORKING", payload=sl_spec,
                )
            except Exception as exc:
                self.store.add_event("ERROR", "s2_stop_error", f"[策略2] 挂保护止损单失败（将由后台盯市兜底）：{exc}")

        self.store.record_order_attempt(
            cycle_id=cycle_id, side="OPEN", broker_order_id=oid,
            order_type=f"{spec['orderType']}+OSO" if (oso_tp_slot or oso_stop_slot) else spec["orderType"],
            limit_price=entry_px,
            quantity=sizing.contracts, status="FILLED", fill_price=fill_px,
        )
        self.store.update_cycle(
            cycle_id, state="OPEN", entry_price=fill_px,
            stop_order_id=stop_oid or None,
            tp_order_id=tp_oid or None,
            opened_at=self._now().isoformat(timespec="seconds"),
        )
        self.store.add_event(
            "INFO", "s2_live_fill",
            f"[策略2·Tradovate] 开多成交 {plan.symbol} {sizing.contracts}手 @ ${fill_px:.2f}，TP={tp_oid or '无'} / SL={stop_oid or '软件盯市'}。",
        )
        return ExecutionResult(True, "OPEN", fill_px, detail="LIVE_FILLED")

    def execute_futures_close(
        self,
        *,
        cycle: dict,
        current_price: float,
        reason: str,
        settings: Settings,
        tv_account: str = "",
    ) -> ExecutionResult:
        mode = str(cycle["mode"]).upper()
        qty = int(cycle["contracts"])
        mult = float(cycle.get("multiplier") or 100.0)
        entry_px = float(cycle["entry_price"])
        max_risk = float(cycle["actual_max_risk_usd"])

        if mode == "PAPER":
            exit_px = round(current_price, 2)
            pnl_usd = round((exit_px - entry_px) * mult * qty, 2)
            pnl_r = round(pnl_usd / max_risk, 4) if max_risk > 0 else 0.0
            self.store.record_order_attempt(
                cycle_id=cycle["id"], side="CLOSE", status="FILLED",
                order_type="PAPER_CLOSE", limit_price=exit_px,
                quantity=qty, fill_price=exit_px, detail=reason,
            )
            self.store.update_cycle(
                cycle["id"], state="CLOSED", exit_price=exit_px, exit_reason=reason,
                realized_pnl_usd=pnl_usd, realized_pnl_r=pnl_r,
                closed_at=self._now().isoformat(timespec="seconds"),
            )
            self.store.add_event(
                "INFO", "s2_paper_close",
                f"[策略2·模拟] 平仓 {cycle['symbol']} ({reason}) @ ${exit_px:.2f}，盈亏 ${pnl_usd:+.2f} ({pnl_r:+.2f}R)。",
            )
            return ExecutionResult(True, "CLOSED", exit_px, detail=reason)

        if mode != "LIVE":
            return ExecutionResult(False, cycle["state"], detail=f"模式 {mode} 无需平仓")

        # Cancel resting OCO legs (TP & SL) before closing, and re-verify live position to prevent double-sell!
        for bracket_oid in (cycle.get("tp_order_id"), cycle.get("stop_order_id")):
            if bracket_oid:
                try:
                    self.bridge.tradovate_cancel_order(bracket_oid)
                except Exception:
                    pass

        # Guard against OCO fill race: if broker position is already 0, reconcile instead of selling into flat!
        try:
            positions = self.bridge.tradovate_positions(account=tv_account or None)
            actual = self._net_futures_position(positions, cycle["symbol"])
            if actual == 0:
                self.reconcile_live_futures(tv_account=tv_account)
                updated = self.store.get_cycle_by_id(cycle["id"]) or cycle
                return ExecutionResult(
                    True, str(updated.get("state") or "CLOSED"),
                    updated.get("exit_price"), detail="ALREADY_CLOSED_BY_OCO",
                )
        except Exception:
            pass

        self.store.update_cycle(cycle["id"], state="CLOSING")
        spec = futures_single_order(
            cycle["symbol"], "SHORT", qty,
            entry_type="Market", time_in_force="Day", tick=0.01,
        )
        try:
            resp = self.bridge.tradovate_place_order(spec, account=tv_account or None)
            oid = _extract_order_id(resp)
            self._sleep(2)
            st_obj = self.bridge.tradovate_get_order(oid) if oid else {}
            exit_px = _extract_fill_price(st_obj, current_price)
        except Exception as exc:
            self.store.update_cycle(cycle["id"], state="ERROR_PAUSED", last_error=str(exc))
            self.store.add_event("ERROR", "s2_close_error", f"[策略2·Tradovate] 平仓失败：{exc}")
            return ExecutionResult(False, "ERROR_PAUSED", detail=str(exc))

        pnl_usd = round((exit_px - entry_px) * mult * qty, 2)
        pnl_r = round(pnl_usd / max_risk, 4) if max_risk > 0 else 0.0
        self.store.record_order_attempt(
            cycle_id=cycle["id"], side="CLOSE", broker_order_id=oid,
            order_type="Market", limit_price=current_price,
            quantity=qty, status="FILLED", fill_price=exit_px, detail=reason,
        )
        self.store.update_cycle(
            cycle["id"], state="CLOSED", exit_price=exit_px, exit_reason=reason,
            realized_pnl_usd=pnl_usd, realized_pnl_r=pnl_r,
            closed_at=self._now().isoformat(timespec="seconds"),
        )
        self.store.add_event(
            "INFO", "s2_live_close",
            f"[策略2·Tradovate] 平仓完成 {cycle['symbol']} ({reason}) @ ${exit_px:.2f}，盈亏 ${pnl_usd:+.2f} ({pnl_r:+.2f}R)。",
        )
        return ExecutionResult(True, "CLOSED", exit_px, detail=reason)

    @staticmethod
    def _net_futures_position(positions: list[dict] | None, target_symbol: str) -> int:
        net_by_root: dict[str, int] = {}
        for p in positions or []:
            sym = str(p.get("symbol") or p.get("contractName") or "").strip().upper().lstrip("/")
            qty = int(round(float(p.get("netPos") or 0)))
            if sym and qty != 0:
                for root in ("MCL", "CL"):
                    if sym.startswith(root):
                        net_by_root["/" + root] = net_by_root.get("/" + root, 0) + qty
                        break
        return net_by_root.get(target_symbol, 0)

    def reconcile_live_futures(self, tv_account: str = "") -> list[str]:
        """Reconcile open LIVE futures cycles against Tradovate positions and OCO TP/SL fills."""
        notes: list[str] = []
        cycles = [
            c for c in self.store.find_live_reconcilable_cycles()
            if c.get("strategy_type") == "futures_long"
        ]
        if not cycles:
            return notes
        positions = self.bridge.tradovate_positions(account=tv_account or None)
        for c in cycles:
            actual = self._net_futures_position(positions, c["symbol"])
            expected = int(c["contracts"] or 0)
            if actual == expected:
                continue
            if actual == 0:
                # Inspect OCO TP / SL legs first; if canceled, inspect Tradovate filled Sell orders for this strategy's symbol
                exit_px: float | None = None
                exit_reason = "STOP_OR_MANUAL_CLOSE"
                filled_oid = ""
                canceled_legs: list[tuple[str, str]] = []
                for leg_kind, oid_key, reason_tag, fallback_key in (
                    ("TP", "tp_order_id", "PROFIT_TAKE_OCO", "take_profit_price"),
                    ("STOP", "stop_order_id", "STOP_LOSS_OCO", "stop_price"),
                ):
                    leg_oid = c.get(oid_key)
                    if not leg_oid:
                        continue
                    try:
                        st_obj = self.bridge.tradovate_get_order(leg_oid)
                        st = str(st_obj.get("ordStatus") or st_obj.get("status") or "").upper()
                        if st in FILLED_STATUSES:
                            fb = float(c.get(fallback_key) or c.get("entry_price") or 0.0)
                            exit_px = _extract_fill_price(st_obj, fb)
                            exit_reason = reason_tag
                            filled_oid = str(leg_oid)
                            break
                        if st in DEAD_STATUSES:
                            canceled_legs.append((leg_kind, str(leg_oid)))
                    except Exception:
                        continue

                # Fallback: query Tradovate orders strictly for this cycle's futures root (/MCL or /CL)
                if exit_px is None and hasattr(self.bridge, "tradovate_orders"):
                    try:
                        root = str(c.get("symbol") or "").strip().upper().lstrip("/")
                        opened_utc: datetime | None = None
                        if c.get("opened_at"):
                            try:
                                opened_utc = datetime.fromisoformat(str(c["opened_at"])).astimezone(ET)
                            except ValueError:
                                opened_utc = None
                        tv_ords = self.bridge.tradovate_orders(account=tv_account or None) or []
                        matched_closes: list[tuple[str, dict]] = []
                        for o in tv_ords:
                            if not isinstance(o, dict):
                                continue
                            o_sym = str(o.get("symbol") or "").strip().upper().lstrip("/")
                            if not root or not o_sym.startswith(root):
                                continue
                            if str(o.get("action") or "").strip().upper() != "SELL":
                                continue
                            o_st = str(o.get("ordStatus") or o.get("status") or "").strip().upper()
                            if o_st not in FILLED_STATUSES:
                                continue
                            ts_s = str(o.get("fillTimestamp") or o.get("timestamp") or "")
                            if opened_utc is not None and ts_s:
                                try:
                                    o_dt = datetime.fromisoformat(ts_s.replace("Z", "+00:00")).astimezone(ET)
                                    if o_dt < opened_utc - timedelta(seconds=5):
                                        continue
                                except ValueError:
                                    pass
                            matched_closes.append((ts_s, o))
                        if matched_closes:
                            matched_closes.sort(key=lambda pair: pair[0], reverse=True)
                            best_o = matched_closes[0][1]
                            px = _extract_fill_price(best_o, 0.0)
                            if px > 0:
                                exit_px = px
                                exit_reason = "EXTERNAL_CLOSE_SYNCED"
                                filled_oid = _extract_order_id(best_o)
                    except Exception:
                        pass

                for leg_kind, leg_oid in canceled_legs:
                    self.store.record_order_attempt(
                        cycle_id=c["id"], side=leg_kind, broker_order_id=leg_oid,
                        order_type=f"{leg_kind}(OCO)", quantity=expected,
                        status="CANCELED", detail="平仓后券商端 OCO 子单已撤销",
                    )

                if exit_px is not None and c.get("entry_price") is not None:
                    mult = float(c.get("multiplier") or 100.0)
                    entry_px = float(c["entry_price"])
                    max_risk = float(c.get("actual_max_risk_usd") or 0.0)
                    pnl_usd = round((exit_px - entry_px) * mult * expected, 2)
                    pnl_r = round(pnl_usd / max_risk, 4) if max_risk > 0 else 0.0
                    self.store.record_order_attempt(
                        cycle_id=c["id"], side="CLOSE", broker_order_id=filled_oid,
                        order_type=exit_reason, limit_price=exit_px,
                        quantity=expected, status="FILLED", fill_price=exit_px, detail=exit_reason,
                    )
                    self.store.update_cycle(
                        c["id"], state="CLOSED", exit_price=exit_px, exit_reason=exit_reason,
                        realized_pnl_usd=pnl_usd, realized_pnl_r=pnl_r,
                        closed_at=self._now().isoformat(timespec="seconds"),
                    )
                    msg = f"[策略2·平仓同步] {c['week_key']} {c['symbol']} 已平仓 ({exit_reason}) @ ${exit_px:.2f}，盈亏 ${pnl_usd:+.2f} ({pnl_r:+.2f}R)。"
                    self.store.add_event("INFO", "s2_reconcile_oco_fill", msg)
                    notes.append(msg)
                else:
                    self.store.update_cycle(
                        c["id"], state="CLOSED_EXTERNALLY",
                        exit_reason=exit_reason,
                        closed_at=self._now().isoformat(timespec="seconds"),
                    )
                    msg = f"[策略2] {c['week_key']} {c['symbol']} 在 Tradovate 端已归零（触发保护止损或手动平仓），已同步状态。"
                    self.store.add_event("INFO", "s2_reconcile_closed", msg)
                    notes.append(msg)
            else:
                msg = f"[策略2] {c['week_key']} {c['symbol']} 持仓不符（预期 {expected}，实际 {actual}），已暂停告警。"
                self.store.update_cycle(c["id"], state="ERROR_PAUSED", last_error=msg)
                self.store.add_event("ERROR", "s2_reconcile_mismatch", msg)
                notes.append(msg)
        return notes
