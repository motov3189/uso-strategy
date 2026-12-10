"""Configurable strategy settings view with inline validation and 5Y backtest trigger."""
from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from ..config import Settings


class SettingsPanel(Gtk.ScrolledWindow):
    """Form editing all configurable USO Strategy strategy and execution parameters."""

    def __init__(
        self,
        *,
        on_save: Callable[[dict[str, Any]], None],
        on_backtest: Callable[[dict[str, Any], str, float, bool], None],
    ):
        super().__init__()
        self.set_vexpand(True)
        self.set_hexpand(True)
        self._on_save = on_save
        self._on_backtest = on_backtest
        self._widgets: dict[str, tuple[str, Any]] = {}

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(12)
        root.set_margin_bottom(16)
        root.set_margin_start(14)
        root.set_margin_end(14)
        self.set_child(root)

        # Action bar at top
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_lbl = Gtk.Label(label="修改参数后点击「保存并热生效」立即应用到后台服务。")
        self._status_lbl.set_xalign(0)
        self._status_lbl.set_hexpand(True)
        self._status_lbl.add_css_class("muted")

        btn_reset = Gtk.Button(label="恢复默认")
        btn_reset.connect("clicked", lambda *_: self.load_values(Settings().to_dict()))
        btn_bt1 = Gtk.Button(label="回测策略1(期权5年)")
        btn_bt1.connect("clicked", lambda *_: self._handle_backtest("s1"))
        btn_bt2 = Gtk.Button(label="回测策略2(期货5年)")
        btn_bt2.connect("clicked", lambda *_: self._handle_backtest("s2"))
        btn_save = Gtk.Button(label="保存并热生效")
        btn_save.add_css_class("suggested-action")
        btn_save.connect("clicked", self._handle_save)

        bar.append(self._status_lbl)
        bar.append(btn_reset)
        bar.append(btn_bt1)
        bar.append(btn_bt2)
        bar.append(btn_save)
        root.append(bar)

        # Backtest quick options strip (for Strategy 1 options BS)
        bt_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bt_row.append(Gtk.Label(label="策略 1 回测选项：IV/HV 倍率"))
        self._bt_iv_spin = Gtk.SpinButton.new_with_range(0.80, 1.50, 0.05)
        self._bt_iv_spin.set_digits(2)
        self._bt_iv_spin.set_value(1.10)
        bt_row.append(self._bt_iv_spin)
        self._bt_hold_fri = Gtk.CheckButton(label="Bull Put Spread 拿到周五到期归零（推荐）")
        self._bt_hold_fri.set_active(True)
        bt_row.append(self._bt_hold_fri)
        root.append(bt_row)

        # Public safety & accounts
        g0 = self._section(root, "公共安全与账户设置")
        self._add_spin(g0, 0, "max_consecutive_losses", "连亏熔断暂停次数（0 = 关闭）", 0, 50, 1, 0)
        self._add_entry(g0, 1, "account_hash", "Schwab 账户号（留空自动取唯一账户）")
        self._add_entry(g0, 2, "s2_tradovate_account", "Tradovate 账户名（留空自动取网关唯一账户）")
        self._add_switch(g0, 3, "desktop_notifications", "启用系统桌面通知提醒")

        # Strategy 1: USO Options
        g1 = self._section(root, "策略 1（USO 期权）· 启用开关与信号")
        self._add_switch(g1, 0, "s1_enabled", "启用策略 1 自动调度（USO 期权）")
        self._add_switch(g1, 1, "require_wed_below_prev_fri", "启用前置过滤（周三价格 < 上周五收盘）")
        self._add_spin(g1, 2, "eval_minutes_before_close", "周三评估提前分钟数（收盘前）", 5, 180, 1, 0)
        self._add_switch(g1, 3, "skip_friday_holiday_spread", "周五休市周自动跳过 Bull Put Spread")

        g2 = self._section(root, "策略 1（USO 期权）· 类型与选腿（默认 Delta 0.35 / 0.15）")
        self._add_dropdown(g2, 0, "strategy_type", "策略类型", [
            ("bull_put_spread", "Bull Put Spread（卖虚值看跌价差 · 推荐）"),
            ("long_call", "Long Call（买看涨期权 · 周四尾盘平）"),
        ])
        self._add_dropdown(g2, 1, "expiry_choice", "目标到期日", [
            ("this_friday", "当周周五（Spread 默认）"),
            ("next_friday", "下周周五（Long Call 默认）"),
        ])
        self._add_dropdown(g2, 2, "strike_mode", "行权价定位方式", [
            ("pct_offset", "按现价百分比偏移（%）"),
            ("delta", "按期权链目标 Delta"),
        ])
        self._add_spin(g2, 3, "short_offset_pct", "空头 Put 短腿偏移 (%)", -15.0, 5.0, 0.5, 1)
        self._add_spin(g2, 4, "long_offset_pct", "保护 Put 长腿偏移 (%)", -25.0, 4.0, 0.5, 1)
        self._add_spin(g2, 5, "call_offset_pct", "Long Call 行权价偏移 (%)", -10.0, 10.0, 0.5, 1)
        self._add_spin(g2, 6, "short_target_delta", "短腿目标 Delta（Delta 模式）", 0.05, 0.70, 0.02, 2)
        self._add_spin(g2, 7, "long_target_delta", "长腿目标 Delta（Delta 模式）", 0.02, 0.50, 0.02, 2)
        self._add_spin(g2, 8, "call_target_delta", "Call 目标 Delta（Delta 模式）", 0.10, 0.85, 0.05, 2)
        self._add_spin(g2, 9, "min_spread_width_usd", "最小价差宽度 ($)", 0.5, 20.0, 0.5, 1)
        self._add_spin(g2, 10, "max_spread_width_usd", "最大价差宽度 ($)", 1.0, 50.0, 0.5, 1)

        g3 = self._section(root, "3. 流动性与权利金质量门槛（不达标直接跳过本周）")
        self._add_spin(g3, 0, "max_bid_ask_pct", "最大组合买卖价差比例 (%)", 1.0, 100.0, 1.0, 1)
        self._add_spin(g3, 1, "min_open_interest", "单腿最小未平仓量 (OI)", 0, 50000, 10, 0)
        self._add_spin(g3, 2, "min_credit_usd", "Spread 最小净收权利金 ($/股)", 0.05, 10.0, 0.05, 2)
        self._add_spin(g3, 3, "min_return_on_risk_pct", "Spread 最小回报风险比 (%)", 0.0, 80.0, 1.0, 1)

        g4 = self._section(root, "4. 仓位与 1R 风险预算")
        self._add_dropdown(g4, 0, "risk_mode", "1R 风险预算模式", [
            ("fixed_usd", "固定美元金额 ($)"),
            ("pct_equity", "账户净值百分比 (%)"),
        ])
        self._add_spin(g4, 1, "risk_fixed_usd", "单笔固定风险预算 1R ($)", 50.0, 500000.0, 50.0, 0)
        self._add_spin(g4, 2, "risk_pct_equity", "单笔净值风险比例 (%)", 0.1, 25.0, 0.1, 1)
        self._add_spin(g4, 3, "max_contracts", "单笔手数硬上限", 1, 200, 1, 0)

        g5 = self._section(root, "5. 限价追价与止盈/强平离场规则")
        self._add_spin(g5, 0, "initial_price_offset", "初始挂单相对 Mid 偏移 ($)", -0.20, 0.20, 0.01, 2)
        self._add_spin(g5, 1, "chase_interval_sec", "追价轮询间隔 (秒)", 5, 120, 1, 0)
        self._add_spin(g5, 2, "chase_step_usd", "每次追价步长 ($)", 0.01, 0.25, 0.01, 2)
        self._add_spin(g5, 3, "entry_max_chase_usd", "开仓最大追价 ($)", 0.00, 1.00, 0.01, 2)
        self._add_spin(g5, 4, "entry_timeout_sec", "开仓超时撤单 (秒)", 30, 600, 10, 0)
        self._add_spin(g5, 5, "profit_take_pct", "Spread 提前止盈比例 (% · 0=关闭)", 0.0, 99.0, 1.0, 1)
        self._add_spin(g5, 6, "profit_take_residual_usd", "Spread 残值止盈线 ($ · 0=关闭)", 0.00, 1.00, 0.01, 2)
        self._add_spin(g5, 7, "stop_loss_r", "止损线 (占实际 1R 比例 · 0=关闭)", 0.00, 1.00, 0.05, 2)
        self._add_spin(g5, 8, "spread_exit_minutes_before_close", "Spread 周五强平提前分钟数", 10, 180, 1, 0)
        self._add_spin(g5, 9, "call_exit_minutes_before_close", "Call 周四强平提前分钟数", 5, 180, 1, 0)
        self._add_spin(g5, 10, "exit_max_chase_usd", "强平最大追价 ($)", 0.01, 2.00, 0.01, 2)
        self._add_spin(g5, 11, "monitor_interval_sec", "盘中盯市刷新间隔 (秒)", 10, 300, 5, 0)

        # Strategy 2: Crude Oil Futures (/MCL or /CL via Tradovate)
        g6 = self._section(root, "策略 2（原油期货多头 · Tradovate）· 完整可调参数")
        self._add_switch(g6, 0, "s2_enabled", "启用策略 2 自动调度（原油期货多头）")
        self._add_dropdown(g6, 1, "s2_symbol", "期货合约标的", [
            ("/MCL", "/MCL 微型原油（100桶 · $100/点 · 推荐）"),
            ("/CL", "/CL 标准原油（1000桶 · $1000/点）"),
        ])
        self._add_switch(g6, 2, "s2_require_wed_below_prev_fri", "启用前置过滤（期货周三价 < 上周五收盘）")
        self._add_dropdown(g6, 3, "s2_entry_timing", "入场时间窗口（匹配 Tradovate 保证金时段）", [
            ("wed_globex", "周三美东 18:05（推荐 · 免隔夜保证金 · 仅$100/手日内）"),
            ("thu_open", "周四美东 09:30（仅美股日盘 · 免隔夜保证金）"),
            ("wed_close", "周三美东 15:55（跨 16:45 结算窗 · 需 ~$873/手 隔夜保证金）"),
        ])
        self._add_dropdown(g6, 4, "s2_exit_timing", "时间离场窗口（Tradovate 16:45 ET 切隔夜保证金）", [
            ("thu_close", "周四收盘前平仓（推荐 · 16:40 ET 避开 16:45 红线）"),
            ("fri_close", "周五收盘前平仓（跨周四 16:45 · 需隔夜保证金）"),
        ])
        self._add_spin(g6, 5, "s2_exit_minutes_before_1700", "17:00 ET 前提前平仓分钟数（须 ≥16 避开 16:45 红线，推荐 20）", 5, 180, 1, 0)
        self._add_dropdown(g6, 6, "s2_stop_mode", "保护止损模式", [
            ("atr", "宽灾难止损 -k × ATR(14)（推荐 · 防洗盘）"),
            ("pct", "固定百分比止损 (%)"),
            ("none", "无硬止损（纯时间离场，仍按 1×ATR 算仓）"),
        ])
        self._add_spin(g6, 7, "s2_stop_atr_mult", "ATR(14) 止损倍数（推荐 1.0）", 0.25, 3.0, 0.05, 2)
        self._add_spin(g6, 8, "s2_stop_pct", "固定百分比止损 (%)", 0.5, 15.0, 0.25, 2)
        self._add_spin(g6, 9, "s2_take_profit_r", "止盈目标 R（OCO 自动挂单 · 推荐 0.50 · 0=关闭）", 0.0, 10.0, 0.10, 2)
        self._add_dropdown(g6, 10, "s2_order_type", "开仓委托类型", [
            ("Limit", "Limit 限价单"),
            ("Market", "Market 市价单"),
        ])
        self._add_spin(g6, 11, "s2_risk_fixed_usd", "策略 2 单笔 1R 风险预算 ($)", 100.0, 500000.0, 50.0, 0)
        self._add_spin(g6, 12, "s2_max_contracts", "策略 2 单笔手数硬上限", 1, 50, 1, 0)

    def _section(self, parent: Gtk.Box, title: str) -> Gtk.Grid:
        frame = Gtk.Frame()
        frame.add_css_class("card-box")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        lbl = Gtk.Label(label=title)
        lbl.set_xalign(0)
        lbl.add_css_class("section-title")
        box.append(lbl)
        grid = Gtk.Grid(column_spacing=16, row_spacing=6)
        box.append(grid)
        frame.set_child(box)
        parent.append(frame)
        return grid

    def _add_label(self, grid: Gtk.Grid, row: int, text: str) -> None:
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.set_hexpand(True)
        grid.attach(lbl, 0, row, 1, 1)

    def _add_spin(self, grid: Gtk.Grid, row: int, key: str, label: str, lo: float, hi: float, step: float, digits: int) -> None:
        self._add_label(grid, row, label)
        w = Gtk.SpinButton.new_with_range(lo, hi, step)
        w.set_digits(digits)
        w.set_width_chars(10)
        grid.attach(w, 1, row, 1, 1)
        self._widgets[key] = ("int" if digits == 0 else "float", w)

    def _add_switch(self, grid: Gtk.Grid, row: int, key: str, label: str) -> None:
        self._add_label(grid, row, label)
        w = Gtk.Switch()
        w.set_halign(Gtk.Align.END)
        grid.attach(w, 1, row, 1, 1)
        self._widgets[key] = ("bool", w)

    def _add_entry(self, grid: Gtk.Grid, row: int, key: str, label: str) -> None:
        self._add_label(grid, row, label)
        w = Gtk.Entry()
        w.set_width_chars(24)
        grid.attach(w, 1, row, 1, 1)
        self._widgets[key] = ("str", w)

    def _add_dropdown(self, grid: Gtk.Grid, row: int, key: str, label: str, options: list[tuple[str, str]]) -> None:
        self._add_label(grid, row, label)
        keys = [k for k, _ in options]
        labels = [lbl for _, lbl in options]
        w = Gtk.DropDown.new_from_strings(labels)
        grid.attach(w, 1, row, 1, 1)
        self._widgets[key] = ("choice", (w, keys))

    def load_values(self, data: dict[str, Any]) -> None:
        for key, (kind, widget) in self._widgets.items():
            if key not in data:
                continue
            val = data[key]
            if kind == "int":
                widget.set_value(int(val))
            elif kind == "float":
                widget.set_value(float(val))
            elif kind == "bool":
                widget.set_active(bool(val))
            elif kind == "str":
                widget.set_text(str(val or ""))
            elif kind == "choice":
                dd, keys = widget
                if val in keys:
                    dd.set_selected(keys.index(val))

    def collect_values(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, (kind, widget) in self._widgets.items():
            if kind == "int":
                out[key] = int(round(widget.get_value()))
            elif kind == "float":
                out[key] = round(float(widget.get_value()), 4)
            elif kind == "bool":
                out[key] = bool(widget.get_active())
            elif kind == "str":
                out[key] = widget.get_text().strip()
            elif kind == "choice":
                dd, keys = widget
                idx = dd.get_selected()
                out[key] = keys[idx] if 0 <= idx < len(keys) else keys[0]
        return out

    def set_status(self, message: str, *, is_error: bool = False) -> None:
        self._status_lbl.set_text(message)
        self._status_lbl.remove_css_class("status-err")
        self._status_lbl.remove_css_class("status-ok")
        self._status_lbl.add_css_class("status-err" if is_error else "status-ok")

    def _handle_save(self, *_args) -> None:
        vals = self.collect_values()
        self._on_save(vals)

    def _handle_backtest(self, strategy: str = "s1") -> None:
        vals = self.collect_values()
        self._on_backtest(vals, strategy, round(self._bt_iv_spin.get_value(), 2), self._bt_hold_fri.get_active())
