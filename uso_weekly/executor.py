"""Schwab gateway bridge, chasing-limit order executor, and OCC-exact reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import time
from typing import Any, Callable

import httpx
from schwab_client.gateway import GatewayMarketClient, GatewayOptions
from schwab_client.gateway_trading import GatewayTradingClient
from schwab_client.orders import (
    option_single_limit_order,
    vertical_put_credit_spread_close,
    vertical_put_credit_spread_open,
)

from . import SYMBOL
from .calendar import ET
from .config import Settings, config_dir
from .engine import ContractPlan, DailyBar, SizingResult
from .store import StateStore

FILLED_STATUSES = frozenset({"FILLED"})
DEAD_STATUSES = frozenset({"CANCELED", "CANCELLED", "REJECTED", "EXPIRED"})


def load_gateway_options(explicit_path: Path | None = None) -> GatewayOptions:
    """Load schwab-gateway connection options from uso-weekly config or gateway fallback."""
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

    def close(self) -> None:
        self.market.close()
        self.trading.close()
        self._http.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.options.token}"} if self.options.token else {}

    def health(self, configured_account_hash: str = "") -> dict[str, Any]:
        info: dict[str, Any] = {
            "gateway_url": self.options.url,
            "connected": False,
            "authorized": False,
            "trading_enabled": False,
            "uso_whitelisted": False,
            "account_hash": configured_account_hash or "",
            "account_nlv": None,
            "accounts": [],
            "error": None,
        }
        try:
            r_st = self._http.get(self.options.url + "/status", headers=self._headers())
            if r_st.status_code != 200:
                info["error"] = f"网关 /status HTTP {r_st.status_code}"
                return info
            st = r_st.json()
            info["connected"] = True
            info["authorized"] = bool(st.get("authorized"))
            r_set = self._http.get(self.options.url + "/settings", headers=self._headers())
            if r_set.status_code == 200:
                sdata = r_set.json().get("settings") or r_set.json().get("data") or r_set.json()
                info["trading_enabled"] = bool(sdata.get("trading_enabled"))
                wl = [str(x).upper() for x in (sdata.get("whitelist") or [])]
                info["uso_whitelisted"] = SYMBOL in wl
            if info["authorized"]:
                try:
                    accts = self.trading.get("/accounts")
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

    def fetch_daily_bars(self) -> list[DailyBar]:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 60 * 86400 * 1000
        payload = self.market.get("/pricehistory", {
            "symbol": SYMBOL,
            "periodType": "year",
            "frequencyType": "daily",
            "frequency": "1",
            "startDate": str(start_ms),
            "endDate": str(now_ms),
        })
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

    def fetch_spot_price(self) -> float:
        payload = self.market.get("/quotes", {"symbols": SYMBOL, "fields": "quote"})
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
        return self.market.get_option_chain(
            SYMBOL,
            contractType=contract_type.upper(),
            strikeCount=strike_count,
            includeUnderlyingQuote="true",
            fromDate=from_date.isoformat(),
            toDate=to_date.isoformat(),
        )

    def fetch_option_quotes(self, symbols: list[str]) -> dict[str, dict[str, float]]:
        clean = [s for s in symbols if s]
        if not clean:
            return {}
        payload = self.market.get("/quotes", {"symbols": ",".join(clean), "fields": "quote"})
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
        return self.trading.preview_order(account_hash, order_spec)

    def place_order(self, account_hash: str, order_spec: dict) -> dict:
        return self.trading.place_order(account_hash, order_spec)

    def get_order(self, account_hash: str, order_id: str) -> dict:
        return self.trading.get_order(account_hash, order_id)

    def cancel_order(self, account_hash: str, order_id: str) -> dict:
        return self.trading.cancel_order(account_hash, order_id)

    def positions(self, account_hash: str) -> list[dict]:
        data = self.trading.get("/positions", {"account": account_hash})
        if isinstance(data, dict):
            return list(data.get("positions") or [])
        return list(data or [])

    def orders(self, account_hash: str) -> list[dict]:
        data = self.trading.get("/orders", {"account": account_hash})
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
    for key in ("price", "averagePrice", "fillPrice"):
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
        cycles = self.store.find_live_reconcilable_cycles()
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
