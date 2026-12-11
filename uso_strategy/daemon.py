"""Background asyncio daemon, scheduler, and local authenticated HTTP/SSE API for uso-strategy."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
from datetime import date, datetime, timedelta
import hmac
import json
import shutil
import subprocess
import time
from typing import Any, Callable

from aiohttp import web

from . import SYMBOL, __version__
from .calendar import ET, WeekSchedule, futures_week_schedule, is_regular_market_open, s1_thu_makeup_window, week_schedule
from .config import DaemonConfig, Settings
from .engine import (
    ContractPlan,
    FuturesPlan,
    SignalDecision,
    SizingResult,
    build_futures_plan,
    compute_sizing,
    discover_cl_csv,
    discover_futures_csv,
    discover_uso_csv,
    evaluate_exit,
    evaluate_futures_exit,
    evaluate_signal,
    load_daily_bars_csv,
    run_backtest,
    run_futures_backtest,
    select_contracts,
)
from .executor import GatewayBridge, OrderExecutor
from .store import StateStore


def send_desktop_notification(title: str, body: str, *, enabled: bool = True, urgent: bool = False) -> None:
    if not enabled or not shutil.which("notify-send"):
        return
    try:
        cmd = ["notify-send", "-a", "USO Strategy", "-u", "critical" if urgent else "normal", title, body]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class UsoStrategyDaemon:
    """Core daemon orchestrating weekly evaluation, active position exits, and local control API."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        daemon_cfg: DaemonConfig | None = None,
        store: StateStore | None = None,
        bridge: Any | None = None,
        now_fn: Callable[[], datetime] = lambda: datetime.now(ET),
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings or Settings.load()
        self.daemon_cfg = daemon_cfg or DaemonConfig.load_or_create()
        self.store = store or StateStore()
        self.bridge = bridge or GatewayBridge()
        self._now = now_fn
        self.executor = OrderExecutor(self.bridge, self.store, sleep_fn=sleep_fn, now_fn=now_fn)
        self._op_lock = asyncio.Lock()
        self._sse_queues: set[asyncio.Queue] = set()
        self._last_eval: dict[str, Any] | None = None
        self._last_eval_ts: float = 0.0
        self._last_eval_plan: ContractPlan | None = None
        self._last_eval_sizing: SizingResult | None = None
        self._last_eval_signal: SignalDecision | None = None
        self._last_eval_s2: dict[str, Any] | None = None
        self._last_eval_s2_ts: float = 0.0
        self._last_eval_s2_plan: FuturesPlan | None = None
        self._last_eval_s2_sizing: SizingResult | None = None
        self._last_eval_s2_signal: SignalDecision | None = None
        self._last_mtm: dict[int, dict[str, Any]] = {}
        self._close_cooldown_until: dict[int, float] = {}
        self._no_retroactive_live_weeks: set[str] = set()
        self._thu_makeup_attempted: set[tuple[str, str]] = set()
        self._last_eval_bars: list[Any] = []
        self._cached_health: dict[str, Any] | None = None
        self._cached_health_ts: float = 0.0
        self._stop_event = asyncio.Event()

    def close(self) -> None:
        self.store.close()
        if hasattr(self.bridge, "close"):
            self.bridge.close()

    def _emit_event(self, level: str, kind: str, message: str, detail: dict | None = None, *, notify: bool = False, urgent: bool = False) -> dict:
        ev = self.store.add_event(level, kind, message, detail)
        self._broadcast({"type": "event", "event": ev})
        if notify:
            send_desktop_notification("USO Strategy", message, enabled=self.settings.desktop_notifications, urgent=urgent)
        return ev

    def _broadcast(self, payload: dict) -> None:
        dead: list[asyncio.Queue] = []
        for q in self._sse_queues:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._sse_queues.discard(q)

    def _get_health(self, *, force: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        if not force and self._cached_health is not None and (now_m - self._cached_health_ts) < 10.0:
            return self._cached_health
        try:
            h = self.bridge.health(
                self.settings.account_hash,
                s2_symbol=self.settings.s2_symbol,
                tv_account=self.settings.s2_tradovate_account,
            )
        except TypeError:
            h = self.bridge.health(self.settings.account_hash)
        self._cached_health = h
        self._cached_health_ts = now_m
        return h

    def _resolve_account_hash(self, health: dict | None = None) -> str:
        if self.settings.account_hash:
            return self.settings.account_hash
        h = health or self._get_health()
        return str(h.get("account_hash") or "")

    def current_schedule(self) -> WeekSchedule:
        return week_schedule(self._now().astimezone(ET).date(), self.settings)

    def evaluate_now_sync(self, *, record_snapshot: bool = True) -> dict[str, Any]:
        """Pull live daily bars, USO spot, and option chain, and run pure engine."""
        now_et = self._now().astimezone(ET)
        sched = week_schedule(now_et.date(), self.settings)
        health = self._get_health(force=True)
        bars = self.bridge.fetch_daily_bars()
        self._last_eval_bars = list(bars)
        spot = self.bridge.fetch_spot_price()
        sig = evaluate_signal(bars, spot, sched.prev_fri_date, self.settings)

        ctype = "PUT" if self.settings.strategy_type == "bull_put_spread" else "CALL"
        chain = self.bridge.fetch_option_chain(
            ctype,
            from_date=sched.target_expiry_date,
            to_date=sched.target_expiry_date + timedelta(days=7),
            strike_count=24,
        )
        sel = select_contracts(chain, spot, sched.target_expiry_date, self.settings)
        sizing: SizingResult | None = None
        if sel.ok and sel.plan is not None:
            sizing = compute_sizing(sel.plan, health.get("account_nlv"), self.settings)

        eval_payload: dict[str, Any] = {
            "evaluated_at": now_et.isoformat(timespec="seconds"),
            "week_key": sched.week_key,
            "schedule_skip_reason": sched.skip_reason,
            "target_expiry": sched.target_expiry_date.isoformat(),
            "spot": spot,
            "signal": asdict(sig),
            "selection_ok": sel.ok,
            "selection_skip_reason": sel.skip_reason,
            "selection_detail": sel.detail,
            "plan": sel.plan.to_dict() if sel.plan else None,
            "sizing": asdict(sizing) if sizing else None,
        }
        self._last_eval = eval_payload
        self._last_eval_ts = time.monotonic()
        self._last_eval_plan = sel.plan
        self._last_eval_sizing = sizing
        self._last_eval_signal = sig

        if record_snapshot:
            self.store.save_snapshot("evaluation", eval_payload)
        self._broadcast({"type": "state_changed"})
        return eval_payload

    def evaluate_s2_sync(self, *, record_snapshot: bool = True) -> dict[str, Any]:
        """Pull live daily bars & live quote for configured s2_symbol (/MCL or /CL) and evaluate Strategy 2."""
        now_et = self._now().astimezone(ET)
        sched = futures_week_schedule(now_et.date(), self.settings)
        self._get_health(force=False)
        bars = self.bridge.fetch_daily_bars(self.settings.s2_symbol)
        resolved_sym, spot, bid, ask = self.bridge.fetch_futures_quote(self.settings.s2_symbol)
        sig, plan, sizing = build_futures_plan(
            bars=bars, live_price=spot, contract_symbol=resolved_sym,
            prev_fri_date=sched.prev_fri_date, settings=self.settings,
        )
        payload: dict[str, Any] = {
            "strategy": "s2",
            "evaluated_at": now_et.isoformat(timespec="seconds"),
            "week_key": sched.week_key,
            "schedule_skip_reason": sched.skip_reason,
            "symbol": self.settings.s2_symbol,
            "contract_symbol": resolved_sym,
            "spot": spot,
            "bid": bid,
            "ask": ask,
            "signal": asdict(sig),
            "plan": plan.to_dict(),
            "sizing": asdict(sizing),
        }
        self._last_eval_s2 = payload
        self._last_eval_s2_ts = time.monotonic()
        self._last_eval_s2_plan = plan
        self._last_eval_s2_sizing = sizing
        self._last_eval_s2_signal = sig
        if record_snapshot:
            self.store.save_snapshot("s2_evaluation", payload)
        self._broadcast({"type": "state_changed"})
        return payload

    def execute_s2_entry_sync(self, *, manual: bool = False, plan_hash: str | None = None) -> dict[str, Any]:
        now_et = self._now().astimezone(ET)
        sched = futures_week_schedule(now_et.date(), self.settings)
        mode = self.settings.mode
        sym = self.settings.s2_symbol

        if not self.store.can_open_in_week(sched.iso_year, sched.iso_week, mode, symbol=sym):
            existing = self.store.get_cycle(sched.iso_year, sched.iso_week, mode, symbol=sym)
            raise ValueError(f"策略 2 本周 {sched.week_key} ({sym}/{mode}) 已处于 {existing['state']}，禁止重复开仓。")

        if not manual:
            if self.settings.paused or not self.settings.s2_enabled:
                return {"ok": False, "detail": "策略 2 未启用或已暂停。"}
            if mode == "LIVE" and sched.week_key in self._no_retroactive_live_weeks:
                return {"ok": False, "detail": "本周窗口启动后才切入 LIVE，按防呆规则不回溯自动开仓。"}
            if sched.skip_reason is not None:
                self.store.upsert_cycle(
                    iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                    state="SKIPPED_HOLIDAY", strategy_type="futures_long", symbol=sym,
                    prev_fri_date=sched.prev_fri_date.isoformat(), skip_reason=sched.skip_reason,
                )
                return {"ok": False, "detail": sched.skip_reason}

        if not (manual and plan_hash and self._last_eval_s2_plan
                and self._last_eval_s2_plan.plan_hash == plan_hash
                and (time.monotonic() - self._last_eval_s2_ts) <= 60.0):
            self.evaluate_s2_sync(record_snapshot=True)

        assert self._last_eval_s2_signal is not None
        assert self._last_eval_s2_plan is not None
        assert self._last_eval_s2_sizing is not None
        sig = self._last_eval_s2_signal
        plan = self._last_eval_s2_plan
        sizing = self._last_eval_s2_sizing

        if not manual and not sig.triggered:
            self.store.upsert_cycle(
                iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                state="SKIPPED_SIGNAL", strategy_type="futures_long", symbol=sym,
                prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                eval_price=sig.eval_price, signal_triggered=0, skip_reason=sig.reason,
            )
            self._emit_event("INFO", "s2_signal_skip", f"[策略2] {sched.week_key} 未满足周三低于上周五，跳过。")
            return {"ok": False, "detail": sig.reason}

        if not sizing.ok:
            if not manual:
                self.store.upsert_cycle(
                    iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                    state=sizing.skip_reason or "SKIPPED_BUDGET_TOO_SMALL",
                    strategy_type="futures_long", symbol=sym,
                    prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                    eval_price=sig.eval_price, signal_triggered=int(sig.triggered),
                    skip_reason=sizing.detail,
                )
                return {"ok": False, "detail": sizing.detail}
            raise ValueError(sizing.detail)

        health = self._get_health(force=True)
        tv_acct = self.settings.s2_tradovate_account or str(health.get("tradovate_account") or "")
        if mode == "LIVE":
            if not health.get("tradovate_authorized"):
                raise ValueError("Tradovate 未授权，禁止实盘/Demo期货下单。")
            if not health.get("trading_enabled"):
                raise ValueError("schwab-gateway 交易总闸关闭，请先开启。")
            if not health.get("s2_whitelisted"):
                raise ValueError(f"schwab-gateway 白名单中缺少 {sym}，请先在网关监控页加入白名单。")

        cycle = self.store.upsert_cycle(
            iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
            state="EVALUATING", strategy_type="futures_long", symbol=sym,
            prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
            eval_price=sig.eval_price, signal_triggered=int(sig.triggered),
        )
        res = self.executor.execute_futures_open(
            cycle_id=cycle["id"], plan=plan, sizing=sizing,
            settings=self.settings, tv_account=tv_acct, mode=mode,
        )
        self._broadcast({"type": "state_changed"})
        if res.ok and res.state == "OPEN":
            send_desktop_notification(
                "USO Strategy · 策略2 期货开仓",
                f"[{mode}] 做多 {plan.symbol} {sizing.contracts}手 @ ${res.fill_price:.2f}",
                enabled=self.settings.desktop_notifications,
            )
        return {"ok": res.ok, "state": res.state, "fill_price": res.fill_price, "detail": res.detail}

    def preview_current_sync(self) -> dict[str, Any]:
        ev = self.evaluate_now_sync(record_snapshot=False)
        if not self._last_eval_plan or not self._last_eval_sizing or not self._last_eval_sizing.ok:
            raise ValueError(ev.get("selection_detail") or (ev.get("sizing") or {}).get("detail") or "当前无有效合约方案可预演。")
        health = self._get_health()
        acct = self._resolve_account_hash(health)
        if not acct:
            raise ValueError("未找到可用的 Schwab 账户 hash，请检查网关授权与账户配置。")
        px = round(self._last_eval_plan.combo_mid + self.settings.initial_price_offset, 2)
        spec = self.executor.build_open_spec(self._last_eval_plan, self._last_eval_sizing.contracts, px)
        preview_resp = self.bridge.preview_order(acct, spec)
        self._emit_event("INFO", "preview", f"Schwab 预演完成：{self._last_eval_plan.strategy_type} {self._last_eval_sizing.contracts} 手 @ ${px:.2f}。")
        return {"spec": spec, "preview": preview_resp, "evaluation": ev}

    def execute_entry_sync(
        self,
        *,
        manual: bool = False,
        plan_hash: str | None = None,
        thu_makeup: bool = False,
    ) -> dict[str, Any]:
        now_et = self._now().astimezone(ET)
        sched = week_schedule(now_et.date(), self.settings)
        mode = self.settings.mode

        # Hard weekly idempotency guard (never double-open same week + mode)
        if not self.store.can_open_in_week(sched.iso_year, sched.iso_week, mode):
            existing = self.store.get_cycle(sched.iso_year, sched.iso_week, mode)
            raise ValueError(f"本周 {sched.week_key} ({mode}) 已处于 {existing['state']}，禁止重复开仓。")

        if not manual:
            if self.settings.paused:
                return {"ok": False, "detail": "系统已暂停自动开仓。"}
            if mode == "LIVE" and sched.week_key in self._no_retroactive_live_weeks:
                return {"ok": False, "detail": "本周窗口启动后才切入 LIVE，按防呆规则不回溯自动开仓。"}
            if sched.skip_reason is not None:
                self.store.upsert_cycle(
                    iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                    state="SKIPPED_HOLIDAY", strategy_type=self.settings.strategy_type,
                    prev_fri_date=sched.prev_fri_date.isoformat(), skip_reason=sched.skip_reason,
                )
                self._emit_event("INFO", "holiday_skip", f"本周 {sched.week_key} 为假日周（{sched.skip_reason}），自动跳过。")
                return {"ok": False, "detail": sched.skip_reason}

        # Re-evaluate live unless manual caller passed a fresh matching plan_hash (<60s)
        if not (manual and plan_hash and self._last_eval_plan
                and self._last_eval_plan.plan_hash == plan_hash
                and (time.monotonic() - self._last_eval_ts) <= 60.0):
            self.evaluate_now_sync(record_snapshot=True)

        assert self._last_eval_signal is not None
        sig = self._last_eval_signal
        plan = self._last_eval_plan
        sizing = self._last_eval_sizing

        # Strict Thursday makeup guard: require BOTH Wed completed close < Prev Fri AND Thu live < Prev Fri
        if thu_makeup and not manual and self.settings.require_wed_below_prev_fri:
            wed_str = sched.wed_date.isoformat()
            wed_bar = next((b for b in self._last_eval_bars if getattr(b, "date", None) == wed_str), None)
            if wed_bar is not None and wed_bar.close >= sig.prev_fri_close:
                msg = (
                    f"[策略1·周四补单跳过] 本周三收盘 ${wed_bar.close:.2f} ≥ 上周五 ${sig.prev_fri_close:.2f}，"
                    f"周三原信号未成立，禁止周四补单。"
                )
                self.store.upsert_cycle(
                    iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                    state="SKIPPED_SIGNAL", strategy_type=self.settings.strategy_type,
                    prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                    eval_price=sig.eval_price, signal_triggered=0,
                    skip_reason="THU_MAKEUP_WED_NOT_BELOW_PREV_FRI",
                )
                self._emit_event("INFO", "thu_makeup_skip", msg)
                return {"ok": False, "detail": "THU_MAKEUP_WED_NOT_BELOW_PREV_FRI"}

        if not manual and not sig.triggered:
            tag = "[策略1·周四补单跳过]" if thu_makeup else f"本周 {sched.week_key}"
            self.store.upsert_cycle(
                iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                state="SKIPPED_SIGNAL", strategy_type=self.settings.strategy_type,
                prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                eval_price=sig.eval_price, signal_triggered=0, skip_reason=sig.reason,
            )
            self._emit_event("INFO", "signal_skip", f"{tag} 当前价 ${sig.eval_price:.2f} ≥ 上周五收盘 ${sig.prev_fri_close:.2f}，跳过。", notify=True)
            return {"ok": False, "detail": sig.reason}

        if thu_makeup and not manual:
            self._emit_event(
                "INFO", "thu_makeup_trigger",
                f"[策略1·周四补单] 周三未成，周四复核满足 USO=${sig.eval_price:.2f} < 上周五 ${sig.prev_fri_close:.2f}，检查选腿与门槛。",
            )

        if plan is None:
            reason = (self._last_eval or {}).get("selection_skip_reason") or "SKIPPED_LIQUIDITY"
            detail = (self._last_eval or {}).get("selection_detail") or reason
            if not manual:
                self.store.upsert_cycle(
                    iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                    state=reason, strategy_type=self.settings.strategy_type,
                    prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                    eval_price=sig.eval_price, signal_triggered=int(sig.triggered), skip_reason=detail,
                )
                self._emit_event("WARN", "liquidity_skip", f"本周 {sched.week_key} 选腿未通过：{detail}", notify=True)
                return {"ok": False, "detail": detail}
            raise ValueError(f"当前无法开仓：{detail}")

        if sizing is None or not sizing.ok:
            reason = sizing.skip_reason if sizing else "SKIPPED_BUDGET_TOO_SMALL"
            detail = sizing.detail if sizing else "预算不足"
            if not manual:
                self.store.upsert_cycle(
                    iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                    state=reason, strategy_type=self.settings.strategy_type,
                    prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                    eval_price=sig.eval_price, signal_triggered=int(sig.triggered), skip_reason=detail,
                )
                self._emit_event("WARN", "sizing_skip", f"本周 {sched.week_key} 仓位跳过：{detail}", notify=True)
                return {"ok": False, "detail": detail}
            raise ValueError(f"仓位校验未通过：{detail}")

        health = self._get_health(force=True)
        acct = self._resolve_account_hash(health)
        if mode == "LIVE":
            if not health.get("authorized"):
                raise ValueError("schwab-gateway 未授权，禁止实盘下单。")
            if not health.get("trading_enabled"):
                raise ValueError("schwab-gateway 交易总闸处于关闭状态，请先在网关监控页开启。")
            if not health.get("uso_whitelisted"):
                raise ValueError("schwab-gateway 白名单中缺少 USO，请先在网关监控页加入白名单。")
            if not acct:
                raise ValueError("未配置 Schwab 账户 hash（多账户时请在策略设置中指定）。")

        cycle = self.store.upsert_cycle(
            iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
            state="EVALUATING", strategy_type=self.settings.strategy_type,
            prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
            eval_price=sig.eval_price, signal_triggered=int(sig.triggered),
        )
        res = self.executor.execute_open(
            cycle_id=cycle["id"], plan=plan, sizing=sizing,
            settings=self.settings, account_hash=acct, mode=mode,
        )
        self._broadcast({"type": "state_changed"})
        if res.ok and res.state == "OPEN":
            send_desktop_notification(
                "USO Strategy 开仓成交",
                f"[{mode}] {plan.strategy_type} {sizing.contracts}手 @ ${res.fill_price:.2f}",
                enabled=self.settings.desktop_notifications,
            )
        return {"ok": res.ok, "state": res.state, "fill_price": res.fill_price, "detail": res.detail}

    def monitor_active_cycles_sync(self) -> list[dict[str, Any]]:
        """Monitor ALL open cycles across all modes (decoupled from current settings.mode!)."""
        now_et = self._now().astimezone(ET)
        results: list[dict[str, Any]] = []
        active = self.store.find_active_cycles(mode=None)
        if not active:
            self._last_mtm.clear()
            return results

        # Reconcile LIVE cycles against broker first (Schwab for S1 options, Tradovate for S2 futures)
        live_opt = [c for c in active if c["mode"] == "LIVE" and c.get("strategy_type") != "futures_long"]
        live_fut = [c for c in active if c["mode"] == "LIVE" and c.get("strategy_type") == "futures_long"]
        acct = self._resolve_account_hash()
        if live_opt and acct:
            try:
                notes = self.executor.reconcile_live_cycles(acct)
                for n in notes:
                    send_desktop_notification("USO Strategy 对账提醒", n, enabled=self.settings.desktop_notifications, urgent=("暂停" in n))
            except Exception as exc:
                self._emit_event("WARN", "reconcile_error", f"期权对账查询失败（稍后重试）：{exc}")
        if live_fut:
            try:
                tv_acct = self.settings.s2_tradovate_account or str((self._get_health() or {}).get("tradovate_account") or "")
                notes = self.executor.reconcile_live_futures(tv_acct)
                for n in notes:
                    send_desktop_notification("USO Strategy 期货对账", n, enabled=self.settings.desktop_notifications, urgent=("暂停" in n))
            except Exception as exc:
                self._emit_event("WARN", "s2_reconcile_error", f"期货对账查询失败：{exc}")

        # Re-read active cycles in case reconciliation closed or paused one, and prune stale MTM entries!
        active = self.store.find_active_cycles(mode=None)
        active_ids = {c["id"] for c in active if c["state"] == "OPEN"}
        for stale_id in [k for k in list(self._last_mtm.keys()) if k not in active_ids]:
            self._last_mtm.pop(stale_id, None)
        for cycle in active:
            cid = cycle["id"]
            if cycle["state"] != "OPEN":
                continue

            # Strategy 2: Futures active monitor
            if cycle.get("strategy_type") == "futures_long":
                try:
                    _, cur_px, _, _ = self.bridge.fetch_futures_quote(cycle["symbol"])
                except Exception as exc:
                    self._emit_event("WARN", "s2_quote_error", f"获取期货报价失败：{exc}")
                    continue
                ref_d = date.fromisoformat(cycle["prev_fri_date"]) + timedelta(days=5) if cycle.get("prev_fri_date") else now_et.date()
                f_sched = futures_week_schedule(ref_d, self.settings)
                # For LIVE futures with resting broker OCO orders, let Tradovate execute TP/SL natively
                # (avoid racing broker OCO and risking a double-sell); daemon still enforces 16:39 ET forced close.
                is_live_fut = str(cycle.get("mode") or "").upper() == "LIVE"
                eff_stop = None if (is_live_fut and cycle.get("stop_order_id")) else (
                    float(cycle["stop_price"]) if cycle.get("stop_price") is not None else None
                )
                eff_tp = None if (is_live_fut and cycle.get("tp_order_id")) else (
                    float(cycle["take_profit_price"]) if cycle.get("take_profit_price") is not None else None
                )
                dec = evaluate_futures_exit(
                    entry_price=float(cycle["entry_price"]),
                    stop_price=eff_stop,
                    take_profit_price=eff_tp,
                    contracts=int(cycle["contracts"]),
                    multiplier=float(cycle.get("multiplier") or 100.0),
                    actual_max_risk_usd=float(cycle["actual_max_risk_usd"]),
                    current_price=cur_px,
                    now_et=now_et,
                    exit_dt_et=f_sched.exit_dt_et,
                )
                self._last_mtm[cid] = {
                    "cycle_id": cid,
                    "strategy": "s2",
                    "updated_at": now_et.isoformat(timespec="seconds"),
                    "current_mark": cur_px,
                    "pnl_usd": dec.current_pnl_usd,
                    "pnl_r": dec.current_pnl_r,
                    "profit_captured_pct": None,
                    "exit_dt_et": f_sched.exit_dt_et.isoformat() if f_sched.exit_dt_et else None,
                }
                if dec.should_exit:
                    tv_acct = self.settings.s2_tradovate_account or str((self._get_health() or {}).get("tradovate_account") or "")
                    res = self.executor.execute_futures_close(
                        cycle=cycle, current_price=cur_px, reason=dec.reason or "EXIT",
                        settings=self.settings, tv_account=tv_acct,
                    )
                    if res.ok:
                        self._last_mtm.pop(cid, None)
                        self._check_consecutive_loss_breaker(cycle["mode"])
                    results.append({"cycle_id": cid, "ok": res.ok, "state": res.state, "detail": res.detail})
                    self._broadcast({"type": "state_changed"})
                continue

            # Strategy 1: Options active monitor (regular NYSE hours only)
            if not is_regular_market_open(now_et):
                continue
            syms = [s for s in (cycle.get("short_symbol"), cycle.get("long_symbol")) if s]
            try:
                qmap = self.bridge.fetch_option_quotes(syms)
            except Exception as exc:
                self._emit_event("WARN", "quote_error", f"获取持仓报价失败：{exc}")
                continue

            is_spread = cycle["strategy_type"] == "bull_put_spread"
            if is_spread:
                sq = qmap.get(cycle["short_symbol"])
                lq = qmap.get(cycle["long_symbol"])
                if not sq or not lq or sq["ask"] <= 0:
                    continue
                current_mark = max(0.01, round(sq["mark"] - lq["mark"], 4))
                short_ask = sq["ask"]
                long_bid = lq["bid"]
            else:
                lq = qmap.get(cycle["long_symbol"])
                if not lq or lq["mark"] <= 0:
                    continue
                current_mark = round(lq["mark"], 4)
                short_ask = None
                long_bid = lq["bid"]

            # Compute exit schedule for the cycle's own week
            ref_d = date.fromisoformat(cycle["expiration"])
            sched = week_schedule(ref_d, Settings(
                strategy_type=cycle["strategy_type"],
                expiry_choice="this_friday",
                spread_exit_minutes_before_close=self.settings.spread_exit_minutes_before_close,
                call_exit_minutes_before_close=self.settings.call_exit_minutes_before_close,
            ))
            dec = evaluate_exit(
                strategy_type=cycle["strategy_type"],
                entry_price=float(cycle["entry_price"]),
                contracts=int(cycle["contracts"]),
                actual_max_risk_usd=float(cycle["actual_max_risk_usd"]),
                current_mark=current_mark,
                long_bid=long_bid,
                now_et=now_et,
                exit_dt_et=sched.exit_dt_et,
                session_close_et=sched.exit_session_close_et,
                settings=self.settings,
            )
            self._last_mtm[cid] = {
                "cycle_id": cid,
                "updated_at": now_et.isoformat(timespec="seconds"),
                "current_mark": current_mark,
                "short_ask": short_ask,
                "long_bid": long_bid,
                "pnl_usd": dec.current_pnl_usd,
                "pnl_r": dec.current_pnl_r,
                "profit_captured_pct": dec.profit_captured_pct,
                "exit_dt_et": sched.exit_dt_et.isoformat() if sched.exit_dt_et else None,
            }

            if dec.should_exit:
                # Apply 60s cooldown on non-forced intraday retries
                if not dec.forced and time.monotonic() < self._close_cooldown_until.get(cid, 0.0):
                    continue
                res = self.executor.execute_close(
                    cycle=cycle,
                    current_mark=current_mark,
                    short_ask=short_ask,
                    long_bid=long_bid,
                    reason=dec.reason or "EXIT",
                    forced=dec.forced,
                    use_single_leg=dec.use_single_leg_fallback,
                    settings=self.settings,
                    account_hash=acct,
                    session_close_et=sched.exit_session_close_et,
                )
                if not res.ok and not dec.forced:
                    self._close_cooldown_until[cid] = time.monotonic() + 60.0
                if res.ok:
                    self._last_mtm.pop(cid, None)
                    self._check_consecutive_loss_breaker(cycle["mode"])
                results.append({"cycle_id": cid, "ok": res.ok, "state": res.state, "detail": res.detail})
                self._broadcast({"type": "state_changed"})
        return results

    def close_now_sync(self, cycle_id: int | None = None, *, strategy: str | None = None) -> dict[str, Any]:
        active = self.store.find_active_cycles(mode=None)
        target = None
        if cycle_id is not None:
            target = next((c for c in active if c["id"] == cycle_id), None)
        elif strategy == "s2":
            target = next((c for c in active if c.get("strategy_type") == "futures_long"), None)
        elif strategy == "s1":
            target = next((c for c in active if c.get("strategy_type") != "futures_long"), None)
        elif active:
            target = active[0]
        if target is None:
            raise ValueError("当前没有活跃持仓可平仓。")

        if target.get("strategy_type") == "futures_long":
            try:
                _, cur_px, _, _ = self.bridge.fetch_futures_quote(target["symbol"])
            except Exception:
                cur_px = float(target["entry_price"])
            tv_acct = self.settings.s2_tradovate_account or str((self._get_health() or {}).get("tradovate_account") or "")
            res = self.executor.execute_futures_close(
                cycle=target, current_price=cur_px, reason="MANUAL_CLOSE",
                settings=self.settings, tv_account=tv_acct,
            )
            if res.ok:
                self._last_mtm.pop(target["id"], None)
                self._check_consecutive_loss_breaker(target["mode"])
            self._broadcast({"type": "state_changed"})
            return {"ok": res.ok, "state": res.state, "fill_price": res.fill_price, "detail": res.detail}

        syms = [s for s in (target.get("short_symbol"), target.get("long_symbol")) if s]
        qmap = self.bridge.fetch_option_quotes(syms)
        is_spread = target["strategy_type"] == "bull_put_spread"
        if is_spread:
            sq = qmap.get(target["short_symbol"], {"mark": float(target["entry_price"]), "ask": float(target["entry_price"])})
            lq = qmap.get(target["long_symbol"], {"mark": 0.0, "bid": 0.0})
            cur_mark = max(0.01, round(sq["mark"] - lq["mark"], 4))
            short_ask = sq["ask"]
            long_bid = lq["bid"]
        else:
            lq = qmap.get(target["long_symbol"], {"mark": float(target["entry_price"]), "bid": float(target["entry_price"])})
            cur_mark = max(0.01, round(lq["mark"], 4))
            short_ask = None
            long_bid = lq["bid"]

        acct = self._resolve_account_hash()
        res = self.executor.execute_close(
            cycle=target,
            current_mark=cur_mark,
            short_ask=short_ask,
            long_bid=long_bid,
            reason="MANUAL_CLOSE",
            forced=True,
            use_single_leg=bool(is_spread and (long_bid is not None and long_bid <= 0.0)),
            settings=self.settings,
            account_hash=acct,
            session_close_et=None,
        )
        if res.ok:
            self._last_mtm.pop(target["id"], None)
            self._check_consecutive_loss_breaker(target["mode"])
        self._broadcast({"type": "state_changed"})
        return {"ok": res.ok, "state": res.state, "fill_price": res.fill_price, "detail": res.detail}

    def _check_consecutive_loss_breaker(self, mode: str) -> None:
        limit = self.settings.max_consecutive_losses
        if limit <= 0:
            return
        streak = self.store.consecutive_losses(mode)
        if streak >= limit and not self.settings.paused:
            self.settings.paused = True
            self.settings.save()
            self._emit_event(
                "WARN", "kill_switch",
                f"[{mode}] 连续亏损达到 {streak} 次（上限 {limit}），已自动暂停后续新开仓！",
                notify=True, urgent=True,
            )

    def update_settings_sync(self, new_data: dict) -> Settings:
        old_mode = self.settings.mode
        merged = self.settings.to_dict()
        merged.update(new_data or {})
        updated = Settings.from_dict(merged)

        # Mid-week post-window switch to LIVE -> never retroactively auto-enter this week
        now_et = self._now().astimezone(ET)
        sched = week_schedule(now_et.date(), updated)
        if old_mode != "LIVE" and updated.mode == "LIVE":
            if sched.eval_dt_et is not None and now_et >= sched.eval_dt_et:
                self._no_retroactive_live_weeks.add(sched.week_key)
                self._emit_event(
                    "INFO", "mode_switch_guard",
                    f"周三评估窗口已开启，切入 LIVE 后本周（{sched.week_key}）不会回溯自动补单（如需入场请点击手动执行）。",
                )
        updated.save()
        self.settings = updated
        self._cached_health_ts = 0.0
        self._emit_event("INFO", "settings_updated", f"策略设置已保存生效（模式={updated.mode}，策略={updated.strategy_type}）。")
        self._broadcast({"type": "state_changed"})
        return updated

    def build_state_payload(self) -> dict[str, Any]:
        now_et = self._now().astimezone(ET)
        sched = week_schedule(now_et.date(), self.settings)
        s2_sched = futures_week_schedule(now_et.date(), self.settings)
        cur_cycle = self.store.get_cycle(sched.iso_year, sched.iso_week, self.settings.mode, symbol=SYMBOL)
        s2_cycle = self.store.get_cycle(s2_sched.iso_year, s2_sched.iso_week, self.settings.mode, symbol=self.settings.s2_symbol)
        active_cycles = self.store.find_active_cycles(mode=None)
        attempts: list[dict] = []
        for cyc in (cur_cycle, s2_cycle):
            if cyc:
                attempts.extend(self.store.list_order_attempts(cyc["id"]))
        attempts.sort(key=lambda a: a.get("id", 0), reverse=True)
        if not attempts and active_cycles:
            attempts = self.store.list_order_attempts(active_cycles[0]["id"])
        return {
            "version": __version__,
            "symbol": SYMBOL,
            "now_et": now_et.isoformat(timespec="seconds"),
            "market_open": is_regular_market_open(now_et),
            "settings": self.settings.to_dict(),
            "gateway": self._get_health(),
            "schedule": {
                "week_key": sched.week_key,
                "prev_fri_date": sched.prev_fri_date.isoformat(),
                "wed_date": sched.wed_date.isoformat(),
                "thu_date": sched.thu_date.isoformat(),
                "fri_date": sched.fri_date.isoformat(),
                "eval_dt_et": sched.eval_dt_et.isoformat() if sched.eval_dt_et else None,
                "exit_dt_et": sched.exit_dt_et.isoformat() if sched.exit_dt_et else None,
                "target_expiry": sched.target_expiry_date.isoformat(),
                "skip_reason": sched.skip_reason,
            },
            "s2_schedule": {
                "week_key": s2_sched.week_key,
                "symbol": self.settings.s2_symbol,
                "prev_fri_date": s2_sched.prev_fri_date.isoformat(),
                "eval_dt_et": s2_sched.eval_dt_et.isoformat() if s2_sched.eval_dt_et else None,
                "exit_dt_et": s2_sched.exit_dt_et.isoformat() if s2_sched.exit_dt_et else None,
                "skip_reason": s2_sched.skip_reason,
            },
            "current_cycle": cur_cycle,
            "s2_current_cycle": s2_cycle,
            "active_cycles": active_cycles,
            "live_mtm": list(self._last_mtm.values()),
            "last_evaluation": self._last_eval,
            "s2_last_evaluation": self._last_eval_s2,
            "order_attempts": attempts[:40],
            "consecutive_losses": self.store.consecutive_losses(self.settings.mode),
        }

    async def tick_once(self) -> None:
        """Single scheduler tick: monitor active S1/S2 positions + check S1 & S2 entry windows."""
        async with self._op_lock:
            now_et = self._now().astimezone(ET)
            # 1. Monitor active cycles (S1 during NYSE hours, S2 during Mon-Fri Globex hours)
            active = self.store.find_active_cycles(mode=None)
            if active:
                has_fut = any(c.get("strategy_type") == "futures_long" for c in active)
                if is_regular_market_open(now_et) or (has_fut and now_et.weekday() < 5):
                    await asyncio.to_thread(self.monitor_active_cycles_sync)

            # 2. Strategy 1 (USO Options) auto-entry window (Wed close + optional Thu 09:40~10:00 ET makeup)
            if self.settings.s1_enabled:
                sched = week_schedule(now_et.date(), self.settings)
                if (sched.eval_dt_et is not None
                        and sched.wed_close_et is not None
                        and sched.eval_dt_et <= now_et < (sched.wed_close_et - timedelta(minutes=2))):
                    if self.store.can_open_in_week(sched.iso_year, sched.iso_week, self.settings.mode, symbol=SYMBOL):
                        existing = self.store.get_cycle(sched.iso_year, sched.iso_week, self.settings.mode, symbol=SYMBOL)
                        if existing is None or existing["state"] == "IDLE":
                            try:
                                await asyncio.to_thread(self.execute_entry_sync, manual=False)
                            except Exception as exc:
                                self._emit_event("ERROR", "auto_entry_error", f"[策略1] 自动评估/开仓异常：{exc}", notify=True, urgent=True)
                elif self.settings.s1_thu_makeup_enabled:
                    mk_start, mk_end = s1_thu_makeup_window(sched)
                    mk_key = (sched.week_key, self.settings.mode)
                    if (mk_start is not None and mk_end is not None
                            and mk_start <= now_et < mk_end
                            and mk_key not in self._thu_makeup_attempted):
                        if self.store.can_open_in_week(sched.iso_year, sched.iso_week, self.settings.mode, symbol=SYMBOL):
                            existing = self.store.get_cycle(sched.iso_year, sched.iso_week, self.settings.mode, symbol=SYMBOL)
                            # Allow makeup for any Wednesday miss EXCEPT already-verified SKIPPED_SIGNAL / SKIPPED_HOLIDAY
                            if existing is None or existing["state"] not in ("SKIPPED_SIGNAL", "SKIPPED_HOLIDAY"):
                                try:
                                    await asyncio.to_thread(self.execute_entry_sync, manual=False, thu_makeup=True)
                                    self._thu_makeup_attempted.add(mk_key)
                                except Exception as exc:
                                    self._emit_event("ERROR", "thu_makeup_error", f"[策略1·周四补单] 自动补单异常（将稍后重试）：{exc}", notify=True, urgent=True)

            # 3. Strategy 2 (Crude Oil Futures) auto-entry window
            if self.settings.s2_enabled:
                s2_sched = futures_week_schedule(now_et.date(), self.settings)
                if (s2_sched.eval_dt_et is not None
                        and s2_sched.wed_close_et is not None
                        and s2_sched.eval_dt_et <= now_et < s2_sched.wed_close_et):
                    sym = self.settings.s2_symbol
                    if self.store.can_open_in_week(s2_sched.iso_year, s2_sched.iso_week, self.settings.mode, symbol=sym):
                        existing = self.store.get_cycle(s2_sched.iso_year, s2_sched.iso_week, self.settings.mode, symbol=sym)
                        if existing is None or existing["state"] == "IDLE":
                            try:
                                await asyncio.to_thread(self.execute_s2_entry_sync, manual=False)
                            except Exception as exc:
                                self._emit_event("ERROR", "s2_auto_entry_error", f"[策略2] 期货自动开仓异常：{exc}", notify=True, urgent=True)

    async def _scheduler_loop(self) -> None:
        # Startup reconciliation for any open LIVE positions
        try:
            acct = self._resolve_account_hash()
            if acct:
                await asyncio.to_thread(self.executor.reconcile_live_cycles, acct)
        except Exception as exc:
            self._emit_event("WARN", "startup_reconcile", f"启动对账暂不可用：{exc}")

        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception as exc:
                self._emit_event("ERROR", "scheduler_tick", f"调度循环异常：{exc}")
            now_et = self._now().astimezone(ET)
            wait_s = self.settings.monitor_interval_sec if is_regular_market_open(now_et) else 60
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

    def make_app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024)

        def authed(request: web.Request) -> bool:
            header = request.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return False
            return hmac.compare_digest(header[7:].strip(), self.daemon_cfg.token)

        def fail(status: int, message: str) -> web.Response:
            return web.json_response({"ok": False, "error": message}, status=status)

        async def health(_request: web.Request) -> web.Response:
            sched = self.current_schedule()
            return web.json_response({
                "ok": True,
                "version": __version__,
                "symbol": SYMBOL,
                "mode": self.settings.mode,
                "paused": self.settings.paused,
                "week_key": sched.week_key,
            })

        async def get_state(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            payload = await asyncio.to_thread(self.build_state_payload)
            return web.json_response({"ok": True, "data": payload})

        async def get_settings(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            return web.json_response({"ok": True, "data": self.settings.to_dict()})

        async def put_settings(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            try:
                body = await request.json()
                updated = await asyncio.to_thread(self.update_settings_sync, body)
                return web.json_response({"ok": True, "data": updated.to_dict()})
            except Exception as exc:
                return fail(400, str(exc))

        async def get_history(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            mode = request.query.get("mode", self.settings.mode).upper()
            strat = request.query.get("strategy", "all").lower()
            data = await asyncio.to_thread(self.store.history_summary, mode, strategy_filter=strat)
            return web.json_response({"ok": True, "data": data})

        async def get_recent_events(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            limit = int(request.query.get("limit", "100"))
            return web.json_response({"ok": True, "data": self.store.recent_events(limit)})

        async def sse_events(request: web.Request) -> web.StreamResponse:
            if not authed(request):
                return fail(401, "未授权。")
            resp = web.StreamResponse(headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            })
            await resp.prepare(request)
            q: asyncio.Queue = asyncio.Queue(maxsize=100)
            self._sse_queues.add(q)
            try:
                await resp.write(f"data: {json.dumps({'type': 'connected'})}\n\n".encode())
                while not self._stop_event.is_set():
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=20.0)
                        await resp.write(f"data: {json.dumps(msg, ensure_ascii=False)}\n\n".encode())
                    except asyncio.TimeoutError:
                        await resp.write(b": keepalive\n\n")
            except (asyncio.CancelledError, ConnectionResetError):
                pass
            finally:
                self._sse_queues.discard(q)
            return resp

        async def action_evaluate(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            body = {}
            try:
                if request.can_read_body:
                    body = await request.json()
            except Exception:
                body = {}
            strat = str(body.get("strategy") or "s1").lower()
            async with self._op_lock:
                try:
                    if strat == "s2":
                        ev = await asyncio.to_thread(self.evaluate_s2_sync, record_snapshot=True)
                    elif strat == "both":
                        ev1 = await asyncio.to_thread(self.evaluate_now_sync, record_snapshot=True)
                        ev2 = await asyncio.to_thread(self.evaluate_s2_sync, record_snapshot=True)
                        ev = {"s1": ev1, "s2": ev2}
                    else:
                        ev = await asyncio.to_thread(self.evaluate_now_sync, record_snapshot=True)
                    return web.json_response({"ok": True, "data": ev})
                except Exception as exc:
                    return fail(502, str(exc))

        async def action_preview(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            async with self._op_lock:
                try:
                    res = await asyncio.to_thread(self.preview_current_sync)
                    return web.json_response({"ok": True, "data": res})
                except ValueError as exc:
                    return fail(400, str(exc))
                except Exception as exc:
                    return fail(502, str(exc))

        async def action_enter(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            body = {}
            try:
                if request.can_read_body:
                    body = await request.json()
            except Exception:
                body = {}
            strat = str(body.get("strategy") or "s1").lower()
            async with self._op_lock:
                try:
                    if strat == "s2":
                        res = await asyncio.to_thread(
                            self.execute_s2_entry_sync,
                            manual=True,
                            plan_hash=body.get("plan_hash"),
                        )
                    else:
                        res = await asyncio.to_thread(
                            self.execute_entry_sync,
                            manual=True,
                            plan_hash=body.get("plan_hash"),
                        )
                    return web.json_response({"ok": True, "data": res})
                except ValueError as exc:
                    return fail(400, str(exc))
                except Exception as exc:
                    return fail(502, str(exc))

        async def action_close(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            body = {}
            try:
                if request.can_read_body:
                    body = await request.json()
            except Exception:
                body = {}
            async with self._op_lock:
                try:
                    res = await asyncio.to_thread(
                        self.close_now_sync,
                        body.get("cycle_id"),
                        strategy=body.get("strategy"),
                    )
                    return web.json_response({"ok": True, "data": res})
                except ValueError as exc:
                    return fail(400, str(exc))
                except Exception as exc:
                    return fail(502, str(exc))

        async def action_pause(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            self.settings.paused = True
            self.settings.save()
            self._emit_event("INFO", "paused", "已暂停自动开仓（已有持仓将继续监控平仓）。")
            self._broadcast({"type": "state_changed"})
            return web.json_response({"ok": True, "paused": True})

        async def action_resume(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            self.settings.paused = False
            self.settings.save()
            self._emit_event("INFO", "resumed", "已恢复自动开仓调度。")
            self._broadcast({"type": "state_changed"})
            return web.json_response({"ok": True, "paused": False})

        async def action_backtest(request: web.Request) -> web.Response:
            if not authed(request):
                return fail(401, "未授权。")
            body = {}
            try:
                if request.can_read_body:
                    body = await request.json()
            except Exception:
                body = {}
            strat = str(body.get("strategy") or "s1").lower()
            try:
                s_dict = self.settings.to_dict()
                if isinstance(body.get("settings"), dict):
                    s_dict.update(body["settings"])
                bt_settings = Settings.from_dict(s_dict)
                if strat == "s2":
                    csv_file = discover_futures_csv(bt_settings.s2_symbol)
                    if csv_file is None:
                        root = bt_settings.s2_symbol.lstrip("/")
                        return fail(404, f"未在 ~/market-data/bars/ 找到 {root}_daily1_*.csv 历史数据文件。")
                    bars = await asyncio.to_thread(load_daily_bars_csv, csv_file)
                    rep = await asyncio.to_thread(run_futures_backtest, bars, bt_settings, csv_path=str(csv_file))
                else:
                    iv_mult = float(body.get("iv_hv_multiplier", 1.10))
                    hold_fri = bool(body.get("hold_spread_to_expiry", True))
                    csv_file = discover_uso_csv()
                    if csv_file is None:
                        return fail(404, "未在 ~/market-data/bars/ 找到 USO_daily1_*.csv 历史数据文件。")
                    bars = await asyncio.to_thread(load_daily_bars_csv, csv_file)
                    rep = await asyncio.to_thread(
                        run_backtest, bars, bt_settings,
                        iv_hv_multiplier=iv_mult, hold_spread_to_expiry=hold_fri, csv_path=str(csv_file),
                    )
                return web.json_response({"ok": True, "data": asdict(rep)})
            except Exception as exc:
                return fail(400, str(exc))

        app.router.add_get("/health", health)
        app.router.add_get("/state", get_state)
        app.router.add_get("/settings", get_settings)
        app.router.add_put("/settings", put_settings)
        app.router.add_get("/history", get_history)
        app.router.add_get("/events", sse_events)
        app.router.add_get("/events/recent", get_recent_events)
        app.router.add_post("/actions/evaluate-now", action_evaluate)
        app.router.add_post("/actions/preview", action_preview)
        app.router.add_post("/actions/enter-now", action_enter)
        app.router.add_post("/actions/close-now", action_close)
        app.router.add_post("/actions/pause", action_pause)
        app.router.add_post("/actions/resume", action_resume)
        app.router.add_post("/actions/backtest", action_backtest)
        return app

    async def run_forever(self) -> None:
        app = self.make_app()
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, self.daemon_cfg.host, self.daemon_cfg.port)
        await site.start()
        self._emit_event("INFO", "daemon_start", f"USO Strategy 后台服务已启动（{self.daemon_cfg.base_url}，模式={self.settings.mode}）。")
        sched_task = asyncio.create_task(self._scheduler_loop())
        try:
            await self._stop_event.wait()
        finally:
            self._stop_event.set()
            sched_task.cancel()
            try:
                await sched_task
            except asyncio.CancelledError:
                pass
            await runner.cleanup()
            self.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="USO Strategy background trading daemon")
    parser.add_argument("--port", type=int, default=None, help="Override listen port")
    args = parser.parse_args(argv)
    dcfg = DaemonConfig.load_or_create()
    if args.port:
        dcfg.port = args.port
    daemon = UsoStrategyDaemon(daemon_cfg=dcfg)
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
