"""Background asyncio daemon, scheduler, and local authenticated HTTP/SSE API for uso-weekly."""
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
from .calendar import ET, WeekSchedule, is_regular_market_open, week_schedule
from .config import DaemonConfig, Settings
from .engine import (
    ContractPlan,
    SignalDecision,
    SizingResult,
    compute_sizing,
    discover_uso_csv,
    evaluate_exit,
    evaluate_signal,
    load_daily_bars_csv,
    run_backtest,
    select_contracts,
)
from .executor import GatewayBridge, OrderExecutor
from .store import StateStore


def send_desktop_notification(title: str, body: str, *, enabled: bool = True, urgent: bool = False) -> None:
    if not enabled or not shutil.which("notify-send"):
        return
    try:
        cmd = ["notify-send", "-a", "USO Weekly", "-u", "critical" if urgent else "normal", title, body]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class UsoWeeklyDaemon:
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
        self._last_mtm: dict[int, dict[str, Any]] = {}
        self._close_cooldown_until: dict[int, float] = {}
        self._no_retroactive_live_weeks: set[str] = set()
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
            send_desktop_notification("USO Weekly", message, enabled=self.settings.desktop_notifications, urgent=urgent)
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

    def execute_entry_sync(self, *, manual: bool = False, plan_hash: str | None = None) -> dict[str, Any]:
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

        if not manual and not sig.triggered:
            self.store.upsert_cycle(
                iso_year=sched.iso_year, iso_week=sched.iso_week, mode=mode,
                state="SKIPPED_SIGNAL", strategy_type=self.settings.strategy_type,
                prev_fri_date=sig.prev_fri_date, prev_fri_close=sig.prev_fri_close,
                eval_price=sig.eval_price, signal_triggered=0, skip_reason=sig.reason,
            )
            self._emit_event("INFO", "signal_skip", f"本周 {sched.week_key} 未满足周三低于上周五（${sig.eval_price:.2f} vs ${sig.prev_fri_close:.2f}），跳过。", notify=True)
            return {"ok": False, "detail": sig.reason}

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
                "USO Weekly 开仓成交",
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

        # Reconcile LIVE cycles against broker first
        live_active = [c for c in active if c["mode"] == "LIVE"]
        acct = self._resolve_account_hash()
        if live_active and acct:
            try:
                notes = self.executor.reconcile_live_cycles(acct)
                for n in notes:
                    send_desktop_notification("USO Weekly 对账提醒", n, enabled=self.settings.desktop_notifications, urgent=("暂停" in n))
            except Exception as exc:
                self._emit_event("WARN", "reconcile_error", f"对账查询失败（稍后重试）：{exc}")

        # Re-read active cycles in case reconciliation closed or paused one
        active = self.store.find_active_cycles(mode=None)
        for cycle in active:
            cid = cycle["id"]
            if cycle["state"] != "OPEN":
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

    def close_now_sync(self, cycle_id: int | None = None) -> dict[str, Any]:
        active = self.store.find_active_cycles(mode=None)
        target = None
        if cycle_id is not None:
            target = next((c for c in active if c["id"] == cycle_id), None)
        elif active:
            target = active[0]
        if target is None:
            raise ValueError("当前没有活跃持仓可平仓。")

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
        cur_cycle = self.store.get_cycle(sched.iso_year, sched.iso_week, self.settings.mode)
        active_cycles = self.store.find_active_cycles(mode=None)
        attempts = self.store.list_order_attempts(cur_cycle["id"]) if cur_cycle else []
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
            "current_cycle": cur_cycle,
            "active_cycles": active_cycles,
            "live_mtm": list(self._last_mtm.values()),
            "last_evaluation": self._last_eval,
            "order_attempts": attempts[:30],
            "consecutive_losses": self.store.consecutive_losses(self.settings.mode),
        }

    async def tick_once(self) -> None:
        """Single scheduler tick: monitor active positions + check Wednesday auto-entry window."""
        async with self._op_lock:
            now_et = self._now().astimezone(ET)
            # 1. Always monitor active positions during regular market hours (even if paused or mode changed!)
            if is_regular_market_open(now_et) and self.store.find_active_cycles(mode=None):
                await asyncio.to_thread(self.monitor_active_cycles_sync)

            # 2. Check Wednesday auto-entry window
            sched = week_schedule(now_et.date(), self.settings)
            if (sched.eval_dt_et is not None
                    and sched.wed_close_et is not None
                    and sched.eval_dt_et <= now_et < (sched.wed_close_et - timedelta(minutes=2))):
                if self.store.can_open_in_week(sched.iso_year, sched.iso_week, self.settings.mode):
                    # Don't spam re-attempts if already evaluated and skipped this week
                    existing = self.store.get_cycle(sched.iso_year, sched.iso_week, self.settings.mode)
                    if existing is None or existing["state"] == "IDLE":
                        try:
                            await asyncio.to_thread(self.execute_entry_sync, manual=False)
                        except Exception as exc:
                            self._emit_event("ERROR", "auto_entry_error", f"自动评估/开仓异常：{exc}", notify=True, urgent=True)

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
            data = await asyncio.to_thread(self.store.history_summary, mode)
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
            async with self._op_lock:
                try:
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
            async with self._op_lock:
                try:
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
                    res = await asyncio.to_thread(self.close_now_sync, body.get("cycle_id"))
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
            try:
                s_dict = self.settings.to_dict()
                if isinstance(body.get("settings"), dict):
                    s_dict.update(body["settings"])
                bt_settings = Settings.from_dict(s_dict)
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
        self._emit_event("INFO", "daemon_start", f"USO Weekly 后台服务已启动（{self.daemon_cfg.base_url}，模式={self.settings.mode}）。")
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
    parser = argparse.ArgumentParser(description="USO Weekly background trading daemon")
    parser.add_argument("--port", type=int, default=None, help="Override listen port")
    args = parser.parse_args(argv)
    dcfg = DaemonConfig.load_or_create()
    if args.port:
        dcfg.port = args.port
    daemon = UsoWeeklyDaemon(daemon_cfg=dcfg)
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
