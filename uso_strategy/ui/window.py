"""Main GTK4 desktop window for USO Strategy auto-trading system."""
from __future__ import annotations

from datetime import datetime
import json
import threading
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from ..calendar import ET
from .chart import EquityCurveWidget
from .client import DaemonClient, DaemonClientError, start_systemd_daemon
from .kelly_view import KellyAdvisorPanel
from .settings_view import SettingsPanel

CSS = b"""
window { background-color: #f6f7f9; color: #161b22; }
.card-box {
    background-color: #ffffff;
    border: 1px solid #d8dee4;
    border-radius: 10px;
}
.section-title { font-weight: 700; font-size: 13px; color: #1f2328; }
.hero-title { font-weight: 700; font-size: 15px; color: #111827; }
.mono { font-family: monospace; }
.muted { color: #59636e; font-size: 12px; }
.pill {
    padding: 3px 9px;
    border-radius: 999px;
    font-weight: 600;
    font-size: 11px;
}
.pill-ok { background-color: #dafbe1; color: #116329; }
.pill-warn { background-color: #fff8c5; color: #7d4e00; }
.pill-err { background-color: #ffebe9; color: #cf222e; }
.pill-info { background-color: #ddf4ff; color: #0969da; }
.status-ok { color: #116329; font-weight: 600; }
.status-err { color: #cf222e; font-weight: 600; }
.kpi-card {
    background-color: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    padding: 8px 12px;
}
.kpi-val { font-family: monospace; font-size: 16px; font-weight: 700; }
.step-active { background-color: #0969da; color: #ffffff; border-radius: 6px; padding: 3px 8px; font-weight: 700; font-size: 11px; }
.step-done { background-color: #dafbe1; color: #116329; border-radius: 6px; padding: 3px 8px; font-weight: 600; font-size: 11px; }
.step-idle { background-color: #eef1f5; color: #656d76; border-radius: 6px; padding: 3px 8px; font-size: 11px; }
.banner-warn { background-color: #fff8c5; border: 1px solid #d4a72c; border-radius: 8px; padding: 8px 12px; }
.info-card { background-color: #f0f6fc; border: 1px solid #b6d4fe; border-radius: 10px; }
.info-card-amber { background-color: #fffbeb; border: 1px solid #fcd34d; border-radius: 10px; }
"""

MODE_CHOICES = ["DRY_RUN", "PAPER", "LIVE"]
MODE_LABELS = ["观察模式 (DRY_RUN)", "模拟成交 (PAPER)", "实盘自动 (LIVE)"]


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, client: DaemonClient | None = None):
        super().__init__(application=app, title="USO Strategy · 双策略自动交易系统（期权 + 原油期货）")
        self.set_default_size(1280, 840)
        self.client = client or DaemonClient()
        self._state: dict[str, Any] | None = None
        self._suppress_mode_signal = False
        self._settings_loaded = False
        self._history_mode = "LIVE"
        self._history_mode_synced = False
        self._history_strategy = "all"

        self._build_ui()
        self._refresh_all_async()
        self._poll_id = GLib.timeout_add_seconds(5, self._on_periodic_poll)

    def _build_ui(self) -> None:
        # Header bar
        hb = Gtk.HeaderBar()
        self.set_titlebar(hb)

        title_lbl = Gtk.Label(label="USO Strategy")
        title_lbl.add_css_class("hero-title")
        hb.pack_start(title_lbl)

        self._gw_pill = Gtk.Label(label="Schwab 检测中…")
        self._gw_pill.add_css_class("pill")
        self._gw_pill.add_css_class("pill-warn")
        hb.pack_start(self._gw_pill)

        self._tv_pill = Gtk.Label(label="Tradovate 检测中…")
        self._tv_pill.add_css_class("pill")
        self._tv_pill.add_css_class("pill-info")
        hb.pack_start(self._tv_pill)

        self._mode_dd = Gtk.DropDown.new_from_strings(MODE_LABELS)
        self._mode_dd.connect("notify::selected", self._on_mode_changed)
        hb.pack_end(self._mode_dd)

        self._close_btn = Gtk.Button(label="一键平仓")
        self._close_btn.add_css_class("destructive-action")
        self._close_btn.connect("clicked", self._on_close_now_clicked)
        hb.pack_end(self._close_btn)

        self._pause_btn = Gtk.Button(label="暂停")
        self._pause_btn.connect("clicked", self._on_pause_toggle)
        hb.pack_end(self._pause_btn)

        # Main vertical layout
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(10)
        root.set_margin_bottom(10)
        root.set_margin_start(12)
        root.set_margin_end(12)
        self.set_child(root)

        # Offline daemon banner (hidden when connected)
        self._offline_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._offline_box.add_css_class("banner-warn")
        self._offline_lbl = Gtk.Label(label="后台守护进程未运行。")
        self._offline_lbl.set_hexpand(True)
        self._offline_lbl.set_xalign(0)
        btn_start_svc = Gtk.Button(label="启动后台服务")
        btn_start_svc.add_css_class("suggested-action")
        btn_start_svc.connect("clicked", self._on_start_daemon_clicked)
        self._offline_box.append(self._offline_lbl)
        self._offline_box.append(btn_start_svc)
        self._offline_box.set_visible(False)
        root.append(self._offline_box)

        # Dual Strategy Cards (Strategy 1: USO Options | Strategy 2: Crude Oil Futures)
        cards_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        cards_row.set_homogeneous(True)
        cards_row.append(self._build_weekly_card())
        cards_row.append(self._build_s2_card())
        root.append(cards_row)

        # Bottom Notebook with 5 Tabs
        self._nb = Gtk.Notebook()
        self._nb.set_vexpand(True)
        self._nb.append_page(self._build_positions_tab(), Gtk.Label(label="持仓与委托"))
        self._nb.append_page(self._build_history_tab(), Gtk.Label(label="历史盈亏 & 订单复盘"))
        self._kelly_panel = KellyAdvisorPanel(on_apply_tier=self._on_apply_kelly_tier)
        self._nb.append_page(self._kelly_panel, Gtk.Label(label="凯利仓位参考"))
        self._settings_panel = SettingsPanel(
            on_save=self._on_save_settings,
            on_backtest=self._on_run_backtest,
        )
        self._nb.append_page(self._settings_panel, Gtk.Label(label="策略设置 & 5年回测"))
        self._nb.append_page(self._build_logs_tab(), Gtk.Label(label="日志与诊断"))
        root.append(self._nb)

    def _build_weekly_card(self) -> Gtk.Widget:
        frame = Gtk.Frame()
        frame.add_css_class("card-box")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(14)
        box.set_margin_end(14)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._week_title = Gtk.Label(label="本周状态 · 加载中…")
        self._week_title.add_css_class("hero-title")
        self._week_title.set_xalign(0)
        self._week_title.set_hexpand(True)
        self._trigger_pill = Gtk.Label(label="待试算")
        self._trigger_pill.add_css_class("pill")
        self._trigger_pill.add_css_class("pill-info")
        top.append(self._week_title)
        top.append(self._trigger_pill)
        box.append(top)

        s1_desc = Gtk.Label(
            label="规则速记：周三15:45 USO < 上周五收盘（未成则周四09:40复核补单）→ Schwab 卖当周周五 Bull Put Spread (Delta 0.35/0.15，RoR≥20% & 权利金≥$0.30)，默认拿至周五(85%止盈或15:35强平)。"
        )
        s1_desc.set_xalign(0)
        s1_desc.set_wrap(True)
        s1_desc.add_css_class("muted")
        box.append(s1_desc)

        self._signal_line = Gtk.Label(label="基准（上周五收盘）：—   |   USO 实时价：—   |   下次评估：—")
        self._signal_line.set_xalign(0)
        self._signal_line.add_css_class("mono")
        box.append(self._signal_line)

        self._contract_line = Gtk.Label(label="拟选合约：点击「立即拉链试算」读取实时期权链与 1R 手数")
        self._contract_line.set_xalign(0)
        self._contract_line.set_wrap(True)
        self._contract_line.add_css_class("mono")
        box.append(self._contract_line)

        # 5-step progress strip + action buttons
        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        steps_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        steps_box.set_hexpand(True)
        self._step_labels: list[Gtk.Label] = []
        for nm in ("1.等待", "2.评估", "3.挂单", "4.持仓", "5.平仓"):
            lb = Gtk.Label(label=nm)
            lb.add_css_class("step-idle")
            steps_box.append(lb)
            self._step_labels.append(lb)
        bottom.append(steps_box)

        self._eval_btn = Gtk.Button(label="立即拉链试算")
        self._eval_btn.connect("clicked", self._on_evaluate_clicked)
        self._prev_btn = Gtk.Button(label="Schwab 预演")
        self._prev_btn.connect("clicked", self._on_preview_clicked)
        self._enter_btn = Gtk.Button(label="手动执行")
        self._enter_btn.add_css_class("suggested-action")
        self._enter_btn.connect("clicked", self._on_enter_now_clicked)

        bottom.append(self._eval_btn)
        bottom.append(self._prev_btn)
        bottom.append(self._enter_btn)
        box.append(bottom)

        frame.set_child(box)
        return frame

    def _build_s2_card(self) -> Gtk.Widget:
        frame = Gtk.Frame()
        frame.add_css_class("card-box")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(14)
        box.set_margin_end(14)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._s2_title = Gtk.Label(label="策略 2 · 原油期货 (/MCL)")
        self._s2_title.add_css_class("hero-title")
        self._s2_title.set_xalign(0)
        self._s2_title.set_hexpand(True)
        self._s2_pill = Gtk.Label(label="未启用")
        self._s2_pill.add_css_class("pill")
        self._s2_pill.add_css_class("pill-info")
        top.append(self._s2_title)
        top.append(self._s2_pill)
        box.append(top)

        s2_desc = Gtk.Label(
            label="规则速记：/MCL 周三价 < 上周五收盘 → 周三18:05 ET Tradovate 做多(日内保证金$100/手)，原子挂 OCO 止盈+0.50R / 止损-1.0×ATR，周四16:39 ET 撤单平仓。"
        )
        s2_desc.set_xalign(0)
        s2_desc.set_wrap(True)
        s2_desc.add_css_class("muted")
        box.append(s2_desc)

        self._s2_signal_line = Gtk.Label(label="上周五基准(/MCL)：—  |  实时价：—  |  ATR(14)：—")
        self._s2_signal_line.set_xalign(0)
        self._s2_signal_line.set_wrap(True)
        self._s2_signal_line.add_css_class("mono")
        box.append(self._s2_signal_line)

        self._s2_plan_line = Gtk.Label(label="点击「期货试算」读取实时 /MCL ATR14、保护止损位与 1R 手数")
        self._s2_plan_line.set_xalign(0)
        self._s2_plan_line.set_wrap(True)
        self._s2_plan_line.add_css_class("mono")
        box.append(self._s2_plan_line)

        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._s2_state_lbl = Gtk.Label(label="状态：IDLE")
        self._s2_state_lbl.set_xalign(0)
        self._s2_state_lbl.set_hexpand(True)
        self._s2_state_lbl.add_css_class("muted")
        bottom.append(self._s2_state_lbl)

        self._s2_eval_btn = Gtk.Button(label="期货试算")
        self._s2_eval_btn.connect("clicked", self._on_s2_evaluate_clicked)
        self._s2_enter_btn = Gtk.Button(label="手动做多期货")
        self._s2_enter_btn.add_css_class("suggested-action")
        self._s2_enter_btn.connect("clicked", self._on_s2_enter_clicked)
        bottom.append(self._s2_eval_btn)
        bottom.append(self._s2_enter_btn)
        box.append(bottom)

        frame.set_child(box)
        return frame

    def _build_positions_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        self._pos_summary = Gtk.Label(label="当前无活跃持仓。")
        self._pos_summary.set_xalign(0)
        self._pos_summary.set_wrap(True)
        self._pos_summary.add_css_class("mono")
        box.append(self._pos_summary)

        self._profit_bar = Gtk.ProgressBar()
        self._profit_bar.set_show_text(True)
        self._profit_bar.set_text("盈利进度：—")
        box.append(self._profit_bar)

        lbl = Gtk.Label(label="本周委托与追价记录")
        lbl.set_xalign(0)
        lbl.add_css_class("section-title")
        box.append(lbl)

        sc = Gtk.ScrolledWindow()
        sc.set_vexpand(True)
        self._orders_tv = Gtk.TextView(editable=False, cursor_visible=False)
        self._orders_tv.add_css_class("mono")
        sc.set_child(self._orders_tv)
        box.append(sc)
        return box

    def _build_history_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top.append(Gtk.Label(label="查看账本："))
        self._hist_dd = Gtk.DropDown.new_from_strings(["LIVE（实盘）", "PAPER（模拟盘）", "DRY_RUN（观察）"])
        self._hist_dd.connect("notify::selected", self._on_hist_mode_changed)
        top.append(self._hist_dd)
        top.append(Gtk.Label(label="策略筛选："))
        self._hist_strat_dd = Gtk.DropDown.new_from_strings(["全部策略", "策略 1 (USO期权)", "策略 2 (原油期货)"])
        self._hist_strat_dd.connect("notify::selected", self._on_hist_strat_changed)
        top.append(self._hist_strat_dd)
        btn_ref = Gtk.Button(label="刷新历史")
        btn_ref.connect("clicked", lambda *_: self._refresh_history_async())
        top.append(btn_ref)
        box.append(top)

        kpi_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._kpi_labels: dict[str, Gtk.Label] = {}
        for k, title in [
            ("trades", "已平仓笔数"), ("win_rate", "胜率"), ("total_usd", "累计盈亏 ($)"),
            ("total_r", "累计 R"), ("mdd_r", "最大回撤"), ("pf", "总盈亏比 PF"), ("streak", "当前连亏"),
        ]:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            card.add_css_class("kpi-card")
            card.set_hexpand(True)
            t = Gtk.Label(label=title)
            t.add_css_class("muted")
            t.set_xalign(0)
            v = Gtk.Label(label="—")
            v.add_css_class("kpi-val")
            v.set_xalign(0)
            card.append(t)
            card.append(v)
            kpi_box.append(card)
            self._kpi_labels[k] = v
        box.append(kpi_box)

        self._equity_chart = EquityCurveWidget(height=145)
        box.append(self._equity_chart)

        lbl_pos = Gtk.Label(label="历史持仓与盈亏明细（含已平仓盈亏 $ / R 及当前活跃周）")
        lbl_pos.set_xalign(0)
        lbl_pos.add_css_class("section-title")
        box.append(lbl_pos)

        sc = Gtk.ScrolledWindow()
        sc.set_vexpand(True)
        sc.set_min_content_height(110)
        self._hist_tv = Gtk.TextView(editable=False, cursor_visible=False)
        self._hist_tv.add_css_class("mono")
        sc.set_child(self._hist_tv)
        box.append(sc)

        lbl_ord = Gtk.Label(label="历史订单与成交记录（开仓 / 止盈 / 止损 / 撤单 / 平仓）")
        lbl_ord.set_xalign(0)
        lbl_ord.add_css_class("section-title")
        box.append(lbl_ord)

        sc_ord = Gtk.ScrolledWindow()
        sc_ord.set_vexpand(True)
        sc_ord.set_min_content_height(110)
        self._hist_orders_tv = Gtk.TextView(editable=False, cursor_visible=False)
        self._hist_orders_tv.add_css_class("mono")
        sc_ord.set_child(self._hist_orders_tv)
        box.append(sc_ord)
        return box

    def _build_logs_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._diag_lbl = Gtk.Label(label="网关诊断：加载中…")
        self._diag_lbl.set_xalign(0)
        self._diag_lbl.set_hexpand(True)
        self._diag_lbl.set_wrap(True)
        self._diag_lbl.add_css_class("mono")
        btn_ref = Gtk.Button(label="刷新")
        btn_ref.connect("clicked", lambda *_: self._refresh_all_async())
        top.append(self._diag_lbl)
        top.append(btn_ref)
        box.append(top)

        sc = Gtk.ScrolledWindow()
        sc.set_vexpand(True)
        self._logs_tv = Gtk.TextView(editable=False, cursor_visible=False)
        self._logs_tv.add_css_class("mono")
        sc.set_child(self._logs_tv)
        box.append(sc)
        return box

    # ── Async Helpers ──────────────────────────────────────────────────

    def _run_bg(self, fn, on_ok, on_err=None):
        def worker():
            try:
                res = fn()
                GLib.idle_add(on_ok, res)
            except Exception as exc:
                if on_err:
                    GLib.idle_add(on_err, str(exc))
                else:
                    GLib.idle_add(self._show_error, str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def _on_periodic_poll(self) -> bool:
        self._refresh_state_async()
        return True

    def _refresh_all_async(self) -> None:
        self._refresh_state_async()
        self._refresh_history_async()
        self._refresh_events_async()

    def _refresh_state_async(self) -> None:
        self._run_bg(self.client.state, self._apply_state, self._on_daemon_offline)

    def _refresh_history_async(self) -> None:
        mode = self._history_mode
        strat = self._history_strategy
        self._run_bg(lambda: self.client.history(mode, strategy=strat), self._apply_history, lambda _: None)

    def _refresh_events_async(self) -> None:
        self._run_bg(lambda: self.client.recent_events(120), self._apply_events, lambda _: None)

    def _on_daemon_offline(self, err: str) -> None:
        self._offline_lbl.set_text(f"无法连接后台服务：{err}")
        self._offline_box.set_visible(True)
        self._gw_pill.set_text("后台未连")
        self._set_pill_class(self._gw_pill, "pill-err")

    def _set_pill_class(self, lbl: Gtk.Label, cls: str) -> None:
        for c in ("pill-ok", "pill-warn", "pill-err", "pill-info"):
            lbl.remove_css_class(c)
        lbl.add_css_class(cls)

    def _apply_state(self, st: dict[str, Any]) -> None:
        self._offline_box.set_visible(False)
        self._state = st
        gw = st.get("gateway") or {}
        settings = st.get("settings") or {}
        sched = st.get("schedule") or {}
        cur = st.get("current_cycle")
        active = st.get("active_cycles") or []
        ev = st.get("last_evaluation")
        mtms = st.get("live_mtm") or []

        # Gateway pill (Schwab) + Tradovate pill
        if not gw.get("connected"):
            self._gw_pill.set_text("Schwab离线")
            self._set_pill_class(self._gw_pill, "pill-err")
        elif not gw.get("authorized"):
            self._gw_pill.set_text("Schwab未授权")
            self._set_pill_class(self._gw_pill, "pill-err")
        elif not gw.get("uso_whitelisted") or not gw.get("trading_enabled"):
            self._gw_pill.set_text("Schwab就绪(未开USO闸)")
            self._set_pill_class(self._gw_pill, "pill-warn")
        else:
            self._gw_pill.set_text("Schwab·USO就绪")
            self._set_pill_class(self._gw_pill, "pill-ok")

        tv_env = gw.get("tradovate_env") or "?"
        if gw.get("tradovate_authorized"):
            if gw.get("s2_whitelisted"):
                self._tv_pill.set_text(f"TV({tv_env})·{settings.get('s2_symbol','/MCL')}就绪")
                self._set_pill_class(self._tv_pill, "pill-ok")
            else:
                self._tv_pill.set_text(f"TV({tv_env})·未加{settings.get('s2_symbol','/MCL')}白名单")
                self._set_pill_class(self._tv_pill, "pill-warn")
        else:
            self._tv_pill.set_text("Tradovate未授权")
            self._set_pill_class(self._tv_pill, "pill-err")

        # Sync mode selector
        mode = settings.get("mode", "DRY_RUN")
        if mode in MODE_CHOICES:
            self._suppress_mode_signal = True
            self._mode_dd.set_selected(MODE_CHOICES.index(mode))
            self._suppress_mode_signal = False

        paused = bool(settings.get("paused"))
        self._pause_btn.set_label("恢复自动" if paused else "暂停开仓")
        self._close_btn.set_sensitive(len(active) > 0)

        if not self._settings_loaded:
            self._settings_panel.load_values(settings)
            self._settings_loaded = True
        if not self._history_mode_synced and mode in ("LIVE", "PAPER", "DRY_RUN"):
            self._history_mode_synced = True
            hist_modes = ["LIVE", "PAPER", "DRY_RUN"]
            self._history_mode = mode
            self._hist_dd.set_selected(hist_modes.index(mode))
            self._refresh_history_async()
        self._kelly_panel.sync_from_state(st)

        # Weekly card header & countdown (Strategy 1)
        wk = sched.get("week_key", "—")
        eval_iso = sched.get("eval_dt_et") or "假日休市"
        exit_iso = sched.get("exit_dt_et") or "—"
        s1_tag = "启用" if settings.get("s1_enabled", True) else "已关闭"
        paused_tag = " · [已暂停]" if paused else ""
        self._week_title.set_text(
            f"策略 1 · USO 期权 ({s1_tag}) · {wk}{paused_tag}"
        )

        # Signal line
        if ev and ev.get("signal"):
            sig = ev["signal"]
            self._signal_line.set_text(
                f"上周五基准({sig['prev_fri_date']}): ${sig['prev_fri_close']:.2f}  |  "
                f"USO 实时: ${sig['eval_price']:.2f} ({sig['change_pct']:+.2f}%)  |  "
                f"评估时间: {eval_iso[:16].replace('T', ' ')} ET"
            )
            if sched.get("skip_reason"):
                self._trigger_pill.set_text(f"假日跳过: {sched['skip_reason']}")
                self._set_pill_class(self._trigger_pill, "pill-warn")
            elif sig["triggered"]:
                self._trigger_pill.set_text("✅ 满足做多条件")
                self._set_pill_class(self._trigger_pill, "pill-ok")
            else:
                self._trigger_pill.set_text("⏸ 未满足（高于上周五）")
                self._set_pill_class(self._trigger_pill, "pill-warn")
        else:
            self._signal_line.set_text(
                f"基准日: {sched.get('prev_fri_date', '—')}  |  评估: {eval_iso[:16].replace('T', ' ')} ET  |  强平: {exit_iso[:16].replace('T', ' ')} ET"
            )

        # Contract line
        if cur and cur.get("state") in ("OPEN", "CLOSING", "CLOSED", "SHORT_CLOSED_LONG_EXPIRING"):
            legs_txt = (
                f"{cur.get('short_symbol')} / {cur.get('long_symbol')}"
                if cur.get("short_symbol") else f"{cur.get('long_symbol')}"
            )
            self._contract_line.set_text(
                f"本周持仓/成交：{legs_txt} · {cur.get('contracts')}手 @ ${cur.get('entry_price') or 0:.2f} · "
                f"实际1R=${cur.get('actual_max_risk_usd') or 0:.2f} · 状态={cur.get('state')}"
            )
        elif ev and ev.get("plan"):
            p = ev["plan"]
            sz = ev.get("sizing") or {}
            if p["strategy_type"] == "bull_put_spread":
                self._contract_line.set_text(
                    f"拟选价差：{p['expiration']} ${p['short_strike']:g}P / ${p['long_strike']:g}P (宽${p['width_usd']:g}) · "
                    f"Mid=${p['combo_mid']:.2f} (Bid/Ask {p['combo_bid']:.2f}/{p['combo_ask']:.2f}, 价差{p['bid_ask_pct']:.1f}%) · "
                    f"1R预算=${sz.get('risk_budget_usd', 0):.0f} → {sz.get('contracts', 0)}手 "
                    f"({sz.get('detail', '')})"
                )
            else:
                self._contract_line.set_text(
                    f"拟选 Call：{p['long_symbol']} · Mid=${p['combo_mid']:.2f} · "
                    f"1R预算=${sz.get('risk_budget_usd', 0):.0f} → {sz.get('contracts', 0)}手 ({sz.get('detail', '')})"
                )
        elif ev:
            self._contract_line.set_text(f"选腿结果：{ev.get('selection_detail') or '无可用合约'}")

        # 5-step indicator
        state_name = cur["state"] if cur else "IDLE"
        stage_map = {
            "IDLE": 0, "EVALUATING": 1, "SKIPPED_SIGNAL": 1, "SKIPPED_LIQUIDITY": 1,
            "SKIPPED_LOW_CREDIT": 1, "SKIPPED_BUDGET_TOO_SMALL": 1, "SKIPPED_DRY_RUN": 1,
            "SKIPPED_HOLIDAY": 1, "SKIPPED_UNFILLED": 2, "ENTERING": 2,
            "OPEN": 3, "CLOSING": 4, "CLOSED": 5, "CLOSED_EXTERNALLY": 5,
            "SHORT_CLOSED_LONG_EXPIRING": 5, "ERROR_PAUSED": 3,
        }
        cur_idx = stage_map.get(state_name, 0)
        for i, lb in enumerate(self._step_labels):
            for c in ("step-idle", "step-active", "step-done"):
                lb.remove_css_class(c)
            if i < cur_idx:
                lb.add_css_class("step-done")
            elif i == cur_idx and cur_idx < 5:
                lb.add_css_class("step-active")
            else:
                lb.add_css_class("step-idle")

        # Strategy 2 Card update
        s2_sched = st.get("s2_schedule") or {}
        s2_cur = st.get("s2_current_cycle")
        s2_ev = st.get("s2_last_evaluation")
        s2_en = bool(settings.get("s2_enabled", False))
        s2_sym = settings.get("s2_symbol", "/MCL")
        self._s2_title.set_text(f"策略 2 · 原油期货 {s2_sym} ({'启用' if s2_en else '关闭'}) · {s2_sched.get('week_key', wk)}")
        if not s2_en:
            self._s2_pill.set_text("自动未启用(可手动试算)")
            self._set_pill_class(self._s2_pill, "pill-info")
        elif s2_ev and (s2_ev.get("signal") or {}).get("triggered"):
            self._s2_pill.set_text("✅ 满足做多")
            self._set_pill_class(self._s2_pill, "pill-ok")
        elif s2_ev:
            self._s2_pill.set_text("⏸ 未满足")
            self._set_pill_class(self._s2_pill, "pill-warn")
        else:
            self._s2_pill.set_text("待试算")
            self._set_pill_class(self._s2_pill, "pill-info")

        s2_eval_t = (s2_sched.get("eval_dt_et") or "—")[:16].replace("T", " ")
        s2_exit_t = (s2_sched.get("exit_dt_et") or "—")[:16].replace("T", " ")
        if s2_ev and s2_ev.get("signal") and s2_ev.get("plan"):
            sig2 = s2_ev["signal"]
            p2 = s2_ev["plan"]
            sz2 = s2_ev.get("sizing") or {}
            bar_sym = s2_ev.get("symbol") or s2_sym
            self._s2_signal_line.set_text(
                f"上周五({bar_sym} {sig2['prev_fri_date']}): ${sig2['prev_fri_close']:.2f} | "
                f"{p2['contract_symbol']}: ${s2_ev['spot']:.2f} ({sig2['change_pct']:+.2f}%) | "
                f"ATR14=${p2['atr14_usd']:.2f} ({p2['atr14_pct']:.1f}%)"
            )
            sl_s = f"${p2['stop_price']:.2f} (-${p2['stop_distance_usd']:.2f})" if p2.get("stop_price") else "无硬止损"
            tp_s = f" | 止盈(OCO): ${p2['take_profit_price']:.2f}" if p2.get("take_profit_price") else ""
            self._s2_plan_line.set_text(
                f"止损({p2['stop_mode']}): {sl_s}{tp_s} · 单手1R=${p2['max_risk_per_contract']:.0f} · "
                f"预算${sz2.get('risk_budget_usd',0):.0f} → {sz2.get('contracts',0)}手 ({sz2.get('detail','')})"
            )
        else:
            self._s2_signal_line.set_text(
                f"入场: {s2_eval_t} ET ({settings.get('s2_entry_timing','wed_globex')}) | "
                f"平仓: {s2_exit_t} ET ({settings.get('s2_exit_timing','thu_close')})"
            )
        s2_st_name = s2_cur["state"] if s2_cur else "IDLE"
        tp_r_cfg = float(settings.get("s2_take_profit_r", 0.5) or 0.0)
        tp_lbl = f"+{tp_r_cfg:.2f}R" if tp_r_cfg > 0 else "收盘平"
        self._s2_state_lbl.set_text(
            f"本周状态：{s2_st_name} · 止损 -{float(settings.get('s2_stop_atr_mult', 1.0)):.2f}×ATR / 止盈 {tp_lbl} (OCO)"
        )

        # Active positions tab
        if active:
            lines = []
            top_cap = 0.0
            for c in active:
                m = next((x for x in mtms if x["cycle_id"] == c["id"]), None)
                mtm_s = (
                    f"Mark=${m['current_mark']:.2f}  浮盈=${m['pnl_usd']:+.2f} ({m['pnl_r']:+.2f}R)"
                    if m else "等待下一轮盯市报价…"
                )
                if m and m.get("profit_captured_pct") is not None:
                    top_cap = max(0.0, min(100.0, float(m["profit_captured_pct"])))
                lines.append(
                    f"[{c['mode']}] {c['week_key']} {c['strategy_type']} {c['contracts']}手 | "
                    f"{c.get('short_symbol') or ''} / {c.get('long_symbol')} | 开仓=${c['entry_price']:.2f} | {mtm_s}"
                )
            self._pos_summary.set_text("\n".join(lines))
            self._profit_bar.set_fraction(top_cap / 100.0)
            self._profit_bar.set_text(f"权利金已落袋：{top_cap:.1f}%（止盈线 {settings.get('profit_take_pct', 85)}%）")
        else:
            self._pos_summary.set_text("当前无活跃持仓。")
            self._profit_bar.set_fraction(0.0)
            self._profit_bar.set_text("当前空仓")

        # Orders table text
        attempts = st.get("order_attempts") or []
        if attempts:
            ol = []
            for a in attempts:
                fp = f"${a['fill_price']:.2f}" if a.get("fill_price") else "-"
                sl_tag = "[单腿]" if a.get("single_leg") else ""
                ol.append(
                    f"{a['ts']}  {a['side']:<5}  {a['status']:<10}  {a.get('order_type') or '-':<11}  "
                    f"qty={a.get('quantity') or 0}  lim=${a.get('limit_price') or 0:.2f}  "
                    f"fill={fp}  {sl_tag}  {a.get('detail') or ''}"
                )
            self._orders_tv.get_buffer().set_text("\n".join(ol))
        else:
            self._orders_tv.get_buffer().set_text("本周暂无委托记录。")

        # Diagnostics
        self._diag_lbl.set_text(
            f"Schwab: authorized={gw.get('authorized')} | USO_wl={gw.get('uso_whitelisted')} | acct={gw.get('account_hash') or '未选'} (NLV={gw.get('account_nlv') or '—'})\n"
            f"Tradovate: authorized={gw.get('tradovate_authorized')} | env={gw.get('tradovate_env') or '—'} | acct={gw.get('tradovate_account') or '—'} (NLV={gw.get('tradovate_nlv') or '—'}) | {settings.get('s2_symbol','/MCL')}_wl={gw.get('s2_whitelisted')}\n"
            f"Gateway: {gw.get('gateway_url')} | trading_enabled={gw.get('trading_enabled')} | now_et={st.get('now_et')} | market_open={st.get('market_open')}"
        )

    def _apply_history(self, data: dict[str, Any]) -> None:
        self._kpi_labels["trades"].set_text(str(data.get("closed_trades", 0)))
        self._kpi_labels["win_rate"].set_text(f"{data.get('win_rate_pct', 0):.1f}%")
        tot_usd = float(data.get("total_usd") or 0.0)
        self._kpi_labels["total_usd"].set_text(f"${tot_usd:+,.2f}")
        self._kpi_labels["total_r"].set_text(f"{data.get('total_r', 0):+.2f}R")
        self._kpi_labels["mdd_r"].set_text(f"{data.get('max_drawdown_r', 0):.2f}R")
        self._kpi_labels["pf"].set_text(f"{data.get('profit_factor', 0):.2f}")
        self._kpi_labels["streak"].set_text(str(data.get("consecutive_losses", 0)))

        pts = [(p["week"], float(p["cum_r"])) for p in (data.get("equity_curve") or [])]
        self._equity_chart.set_data(pts, title=f"累计收益曲线 ({data.get('mode', '')} · ${tot_usd:+,.2f})")

        cycles = data.get("cycles") or []
        if not cycles:
            self._hist_tv.get_buffer().set_text("该模式下暂无历史周记录。")
        else:
            header = f"{'周次':<9} {'策略':<10} {'合约':<22} {'状态':<18} {'手':>2} {'开仓':>8} {'平仓':>8} {'盈亏$':>9} {'盈亏R':>7}  平仓时间 / 原因"
            lines = [header, "-" * 124]
            for c in cycles:
                st_lbl = "策略2·期货" if c.get("strategy_type") == "futures_long" else "策略1·期权"
                if c.get("strategy_type") == "futures_long":
                    contract = str(c.get("short_symbol") or c.get("symbol") or "—")
                else:
                    sk = c.get("short_strike")
                    lk = c.get("long_strike")
                    exp = str(c.get("expiration") or "")[5:]
                    contract = f"USO {exp} {sk:g}/{lk:g}P" if (sk and lk) else str(c.get("symbol") or "USO")
                ep = f"${c['entry_price']:.2f}" if c.get("entry_price") is not None else "—"
                xp = f"${c['exit_price']:.2f}" if c.get("exit_price") is not None else "—"
                pu = f"${c['realized_pnl_usd']:+.2f}" if c.get("realized_pnl_usd") is not None else "—"
                pr = f"{c['realized_pnl_r']:+.2f}R" if c.get("realized_pnl_r") is not None else "—"
                ct = str(c.get("closed_at") or "")[:16].replace("T", " ")
                rs = c.get("exit_reason") or c.get("skip_reason") or ("持仓中" if c.get("state") == "OPEN" else "")
                tail = f"{ct} {rs}".strip()
                lines.append(
                    f"{c['week_key']:<9} {st_lbl:<10} {contract:<22} {c['state']:<18} "
                    f"{int(c.get('contracts') or 0):>2} {ep:>8} {xp:>8} {pu:>9} {pr:>7}  {tail}"
                )
            self._hist_tv.get_buffer().set_text("\n".join(lines))

        orders = data.get("orders") or []
        if not orders:
            self._hist_orders_tv.get_buffer().set_text("该模式下暂无历史订单记录。")
        else:
            oh = f"{'时间(UTC)':<20} {'周次':<9} {'标的':<6} {'方向':<5} {'状态':<10} {'类型':<16} {'单号':<15} {'手':>2} {'委托价':>8} {'成交价':>8}  备注"
            ol = [oh, "-" * 124]
            for a in orders:
                ts_s = str(a.get("ts") or "")[:19].replace("T", " ")
                lim = f"${a['limit_price']:.2f}" if a.get("limit_price") is not None else "—"
                fp = f"${a['fill_price']:.2f}" if a.get("fill_price") is not None else "—"
                oid = str(a.get("broker_order_id") or "—")
                ol.append(
                    f"{ts_s:<20} {str(a.get('week_key') or ''):<9} {str(a.get('symbol') or ''):<6} "
                    f"{str(a.get('side') or ''):<5} {str(a.get('status') or ''):<10} "
                    f"{str(a.get('order_type') or '—'):<16} {oid:<15} {int(a.get('quantity') or 0):>2} "
                    f"{lim:>8} {fp:>8}  {a.get('detail') or ''}"
                )
            self._hist_orders_tv.get_buffer().set_text("\n".join(ol))

    def _apply_events(self, events: list[dict[str, Any]]) -> None:
        lines = [f"{e['ts']} [{e['level']:<5}] ({e['kind']}) {e['message']}" for e in events]
        self._logs_tv.get_buffer().set_text("\n".join(lines) if lines else "暂无事件日志。")

    # ── User Actions ───────────────────────────────────────────────────

    def _show_error(self, msg: str) -> None:
        dlg = Gtk.AlertDialog(message="操作失败", detail=msg)
        dlg.show(self)

    def _show_info(self, title: str, detail: str) -> None:
        dlg = Gtk.AlertDialog(message=title, detail=detail)
        dlg.show(self)

    def _confirm(self, title: str, detail: str, on_yes) -> None:
        dlg = Gtk.AlertDialog(message=title, detail=detail, buttons=["取消", "确认"])
        dlg.set_cancel_button(0)
        dlg.set_default_button(1)
        def cb(dialog, result):
            try:
                idx = dialog.choose_finish(result)
            except Exception:
                return
            if idx == 1:
                on_yes()
        dlg.choose(self, None, cb)

    def _on_start_daemon_clicked(self, *_args) -> None:
        def do():
            ok, msg = start_systemd_daemon()
            if not ok:
                raise RuntimeError(msg)
            return msg
        self._run_bg(do, lambda _: GLib.timeout_add(1200, lambda: (self._refresh_all_async(), False)[1]))

    def _on_mode_changed(self, dd: Gtk.DropDown, _pspec) -> None:
        if self._suppress_mode_signal:
            return
        idx = dd.get_selected()
        if not (0 <= idx < len(MODE_CHOICES)):
            return
        new_mode = MODE_CHOICES[idx]
        cur_mode = ((self._state or {}).get("settings") or {}).get("mode", "DRY_RUN")
        if new_mode == cur_mode:
            return
        if new_mode == "LIVE":
            gw = (self._state or {}).get("gateway") or {}
            warn = (
                f"即将切换至【实盘自动模式 (LIVE)】！\n"
                f"网关总闸 trading_enabled = {gw.get('trading_enabled')}\n"
                f"USO 白名单 = {gw.get('uso_whitelisted')}\n"
                f"确认开启实盘自动执行吗？（若周三窗口已过，本周不会回溯补单）"
            )
            def revert():
                self._suppress_mode_signal = True
                self._mode_dd.set_selected(MODE_CHOICES.index(cur_mode))
                self._suppress_mode_signal = False
            dlg = Gtk.AlertDialog(message="确认切入实盘模式", detail=warn, buttons=["取消", "确认切入 LIVE"])
            dlg.set_cancel_button(0)
            def cb(dialog, result):
                try:
                    choice = dialog.choose_finish(result)
                except Exception:
                    revert()
                    return
                if choice == 1:
                    self._run_bg(lambda: self.client.save_settings({"mode": "LIVE"}), lambda _: self._refresh_all_async())
                else:
                    revert()
            dlg.choose(self, None, cb)
        else:
            self._run_bg(lambda: self.client.save_settings({"mode": new_mode}), lambda _: self._refresh_all_async())

    def _on_pause_toggle(self, *_args) -> None:
        paused = bool(((self._state or {}).get("settings") or {}).get("paused"))
        fn = self.client.resume if paused else self.client.pause
        self._run_bg(fn, lambda _: self._refresh_all_async())

    def _on_evaluate_clicked(self, *_args) -> None:
        self._eval_btn.set_sensitive(False)
        def done(_res):
            self._eval_btn.set_sensitive(True)
            self._refresh_all_async()
        def err(msg):
            self._eval_btn.set_sensitive(True)
            self._show_error(msg)
        self._run_bg(lambda: self.client.evaluate_now(strategy="s1"), done, err)

    def _on_s2_evaluate_clicked(self, *_args) -> None:
        self._s2_eval_btn.set_sensitive(False)
        def done(_res):
            self._s2_eval_btn.set_sensitive(True)
            self._refresh_all_async()
        def err(msg):
            self._s2_eval_btn.set_sensitive(True)
            self._show_error(msg)
        self._run_bg(lambda: self.client.evaluate_now(strategy="s2"), done, err)

    def _on_s2_enter_clicked(self, *_args) -> None:
        def after_eval(ev):
            mode = ((self._state or {}).get("settings") or {}).get("mode", "DRY_RUN")
            plan = ev.get("plan")
            sz = ev.get("sizing") or {}
            if not plan or not sz.get("ok"):
                self._show_error(sz.get("detail") or "当前策略 2 仓位校验未通过。")
                return
            sl_txt = f"${plan['stop_price']:.2f}" if plan.get("stop_price") else "无硬止损"
            tp_txt = f"${plan['take_profit_price']:.2f}" if plan.get("take_profit_price") else "无固定止盈（拿到收盘）"
            detail = (
                f"策略 2（原油期货）· 模式：{mode}\n"
                f"合约：{plan['contract_symbol']}（{plan['symbol']}，${plan['multiplier']:.0f}/点）\n"
                f"当前价：${ev['spot']:.2f}（上周五 ${ev['signal']['prev_fri_close']:.2f}）\n"
                f"止盈 (OCO)：{tp_txt}  |  保护止损 (OCO)：{sl_txt}（ATR14=${plan['atr14_usd']:.2f}）\n"
                f"数量：{sz['contracts']} 手 · 实际 1R 风险：${sz['actual_max_risk_usd']:.2f}\n\n"
                f"确认立即执行策略 2 做多吗？"
            )
            p_hash = plan["plan_hash"]
            self._confirm("确认手动执行策略 2（原油期货）", detail, lambda: self._run_bg(
                lambda: self.client.enter_now(p_hash, strategy="s2"),
                lambda r: (self._refresh_all_async(), self._show_info("策略 2 执行结果", json.dumps(r, ensure_ascii=False, indent=2))),
            ))
        self._run_bg(lambda: self.client.evaluate_now(strategy="s2"), after_eval)

    def _on_preview_clicked(self, *_args) -> None:
        self._prev_btn.set_sensitive(False)
        def done(res):
            self._prev_btn.set_sensitive(True)
            self._refresh_all_async()
            self._show_info("Schwab 预演结果 (Preview)", json.dumps(res.get("preview"), ensure_ascii=False, indent=2)[:1800])
        def err(msg):
            self._prev_btn.set_sensitive(True)
            self._show_error(msg)
        self._run_bg(self.client.preview, done, err)

    def _on_enter_now_clicked(self, *_args) -> None:
        # Always pull fresh evaluation first before confirmation popup
        def after_eval(ev):
            mode = ((self._state or {}).get("settings") or {}).get("mode", "DRY_RUN")
            plan = ev.get("plan")
            sz = ev.get("sizing") or {}
            if not plan or not sz.get("ok"):
                self._show_error(ev.get("selection_detail") or sz.get("detail") or "当前无有效合约方案可开仓。")
                return
            detail = (
                f"模式：{mode}\n"
                f"标的现价：${ev['spot']:.2f}（上周五 ${ev['signal']['prev_fri_close']:.2f}）\n"
                f"合约：{plan.get('short_symbol') or ''} / {plan['long_symbol']}\n"
                f"数量：{sz['contracts']} 手 · 拟挂价 Mid=${plan['combo_mid']:.2f}\n"
                f"实际最大风险 1R：${sz['actual_max_risk_usd']:.2f}\n\n"
                f"确认立即执行吗？"
            )
            p_hash = plan["plan_hash"]
            self._confirm("确认手动执行开仓", detail, lambda: self._run_bg(
                lambda: self.client.enter_now(p_hash),
                lambda r: (self._refresh_all_async(), self._show_info("执行结果", json.dumps(r, ensure_ascii=False, indent=2))),
            ))
        self._run_bg(self.client.evaluate_now, after_eval)

    def _on_close_now_clicked(self, *_args) -> None:
        self._confirm(
            "确认一键平仓",
            "将立即对当前活跃持仓发起强平限价追价单（必要时单腿买平空头 Put）。确认执行？",
            lambda: self._run_bg(
                lambda: self.client.close_now(),
                lambda r: (self._refresh_all_async(), self._show_info("平仓结果", json.dumps(r, ensure_ascii=False, indent=2))),
            ),
        )

    def _on_hist_mode_changed(self, dd: Gtk.DropDown, _pspec) -> None:
        modes = ["LIVE", "PAPER", "DRY_RUN"]
        idx = dd.get_selected()
        if 0 <= idx < len(modes):
            self._history_mode = modes[idx]
            self._refresh_history_async()

    def _on_hist_strat_changed(self, dd: Gtk.DropDown, _pspec) -> None:
        strats = ["all", "s1", "s2"]
        idx = dd.get_selected()
        if 0 <= idx < len(strats):
            self._history_strategy = strats[idx]
            self._refresh_history_async()

    def _on_apply_kelly_tier(self, tier: dict[str, Any]) -> None:
        cur = self._settings_panel.collect_values()
        new_budget = max(100.0, min(500000.0, round(float(tier["budget_usd"]), 0)))
        rec_qty = max(1, int(tier["contracts"]))
        new_max_c = min(50, max(int(cur.get("s2_max_contracts") or 5), rec_qty))
        cur["s2_risk_fixed_usd"] = new_budget
        cur["s2_max_contracts"] = new_max_c
        self._settings_panel.load_values(cur)
        self._settings_panel.set_status(
            f"已预填【{tier['label']}（{tier['frac_label']} · {tier['f_pct']:.2f}%）】：预算 ${new_budget:,.0f} / 手数上限 {new_max_c} 手。请核对后点击「保存并热生效」。",
            is_error=False,
        )
        self._nb.set_current_page(3)

    def _on_save_settings(self, vals: dict[str, Any]) -> None:
        def ok(saved):
            self._settings_panel.load_values(saved)
            self._settings_panel.set_status("✅ 设置已保存并热生效。", is_error=False)
            self._refresh_all_async()
        def err(msg):
            self._settings_panel.set_status(f"❌ 保存失败：{msg}", is_error=True)
        self._run_bg(lambda: self.client.save_settings(vals), ok, err)

    def _on_run_backtest(self, vals: dict[str, Any], strategy: str, iv_mult: float, hold_fri: bool) -> None:
        lbl = "策略 1（USO 期权）" if strategy == "s1" else "策略 2（原油期货）"
        self._settings_panel.set_status(f"正在用本地 5 年日线跑 {lbl} 回测…", is_error=False)
        def ok(rep):
            self._settings_panel.set_status(f"✅ {lbl} 回测完成。", is_error=False)
            ks = rep.get("kelly_summary") or {}
            if strategy == "s2" and ks.get("full_kelly_conservative_pct"):
                self._kelly_panel.set_base_kelly_pct(float(ks["full_kelly_conservative_pct"]))
            self._show_backtest_dialog(rep)
        def err(msg):
            self._settings_panel.set_status(f"❌ 回测失败：{msg}", is_error=True)
        self._run_bg(
            lambda: self.client.run_backtest(vals, strategy=strategy, iv_hv_multiplier=iv_mult, hold_spread_to_expiry=hold_fri),
            ok, err,
        )

    def _show_backtest_dialog(self, rep: dict[str, Any]) -> None:
        win = Gtk.Window(transient_for=self, modal=True, title="5 年日线 Black-Scholes 理论近似回测")
        win.set_default_size(680, 440)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        sub = Gtk.Label(
            label=f"区间：{rep['date_range']} · 策略：{rep['strategy_type']} · IV/HV={rep['iv_hv_multiplier']:.2f} · "
                  f"{'持有至周五到期' if rep['hold_spread_to_expiry'] else '周四尾盘平仓'}（日线理论近似）"
        )
        sub.set_xalign(0)
        sub.add_css_class("muted")
        box.append(sub)

        lines = [f"{'统计窗口':<14} {'笔数':>4} {'胜率':>7} {'累计R':>8} {'最大回撤':>8} {'PF':>6} {'单笔最差':>8}", "-" * 66]
        for w in rep.get("windows") or []:
            lines.append(
                f"{w['label']:<14} {w['trades']:>4} {w['win_rate_pct']:>6.1f}% "
                f"{w['total_r']:>+7.2f}R {w['max_drawdown_r']:>7.2f}R {w['profit_factor']:>6.2f} {w['worst_trade_r']:>+7.2f}R"
            )
        ks = rep.get("kelly_summary") or {}
        if ks:
            fk_cons = float(ks.get("full_kelly_conservative_pct") or 0.0)
            fk_all = float(ks.get("full_kelly_all_pct") or 0.0)
            lines.extend([
                "",
                f"凯利体检（保守基准=剔除2026）：全凯利 {fk_cons:.1f}%（含2026: {fk_all:.1f}%） · "
                f"历史最大连亏 {ks.get('max_consecutive_losses', 0)} 笔（最痛 {ks.get('worst_streak_r', 0.0):+.2f}R）",
                f"建议仓位 1R 占比：稳健(1/16) {fk_cons/16:.2f}%  |  推荐(1/8) {fk_cons/8:.2f}%  |  进取(1/4) {fk_cons/4:.2f}%",
            ])
        tv = Gtk.TextView(editable=False, cursor_visible=False)
        tv.add_css_class("mono")
        tv.get_buffer().set_text("\n".join(lines))
        box.append(tv)

        chart = EquityCurveWidget(height=190)
        pts = [(str(d), float(r)) for d, r in (rep.get("equity_curve") or [])]
        chart.set_data(pts, title="回测累计收益曲线 (R)")
        box.append(chart)

        win.set_child(box)
        win.present()
