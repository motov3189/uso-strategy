"""Two-column side-by-side strategy settings view (Strategy 1 Left | Strategy 2 Right)."""
from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from ..config import Settings


S1_SUMMARY_TEXT = (
    "• 信号：每周三美东 15:45 检查 USO 现价 < 上周五收盘；若周三因任何原因未成交/漏单，周四美东 09:40~10:00 自动复核补单（严格要求周三收盘与周四实时价均 < 上周五收盘）。\n"
    "• 交易：经 Schwab 卖出当周周五到期的 Bull Put Spread（默认 Delta 0.35 / 0.15，买腿硬封顶零穿仓风险）。\n"
    "• 门槛：仅当净收权利金 ≥ $0.30/股 且 回报风险比 RoR ≥ 20% 才下单，权利金太薄直接跳过不硬做。\n"
    "• 离场：默认拿至周五到期前（浮盈达 85% 或残值 ≤ $0.08 提前止盈，否则周五 15:35 ET 强平）。保守全凯利 51.3%，建议实盘 1R = 2.5%~5%。"
)

S2_SUMMARY_TEXT = (
    "• 信号：以 /MCL 微型原油日线判断周三价 < 上周五收盘，吃满周三夜盘 + 周四日盘脉冲反弹。\n"
    "• 交易：经 Tradovate 做多 /MCL（$100/点），下单瞬间原子提交三腿 OSO/OCO：入场 + 止盈(+0.50R) + 止损(-1.00×ATR14)。\n"
    "• 保证金时段：默认周三 18:05 ET 入场 → 周四 16:39 ET 撤 OCO 平仓，全程落在同一 Tradovate 日内时段（仅 $100/手，避开 16:45 隔夜 $873/手与强平罚金，并由 16:40 兜底双保险）。\n"
    "• 仓位：剔除 2026 保守全凯利 34.2%（稳健 2.1% / 推荐 4.3% / 进取 8.55%），详见「凯利仓位参考」页；与策略 1 同向并行时建议合计原油 1R 控制在 4%~6%。"
)


class SettingsPanel(Gtk.Box):
    """Side-by-side form editing Strategy 1 (Left) and Strategy 2 (Right) independently."""

    def __init__(
        self,
        *,
        on_save: Callable[[dict[str, Any]], None],
        on_backtest: Callable[[dict[str, Any], str, float, bool], None],
    ):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.set_margin_top(10)
        self.set_margin_bottom(12)
        self.set_margin_start(12)
        self.set_margin_end(12)

        self._on_save = on_save
        self._on_backtest = on_backtest
        self._widgets: dict[str, tuple[str, Any]] = {}

        # 1. Top Action Bar
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_lbl = Gtk.Label(label="左栏为策略 1（USO 期权），右栏为策略 2（/MCL 原油期货），各自独立滚动；改完点「保存并热生效」。")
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
        self.append(bar)

        # 2. Compact Full-Width Common Safety & Accounts Strip
        pub_frame = Gtk.Frame()
        pub_frame.add_css_class("card-box")
        pub_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        pub_box.set_margin_top(8)
        pub_box.set_margin_bottom(8)
        pub_box.set_margin_start(12)
        pub_box.set_margin_end(12)

        pub_title = Gtk.Label(label="公共风控与账户")
        pub_title.add_css_class("section-title")
        pub_box.append(pub_title)

        pub_box.append(Gtk.Label(label="连亏熔断(0=关):"))
        w_mcl = Gtk.SpinButton.new_with_range(0, 50, 1)
        w_mcl.set_digits(0)
        w_mcl.set_width_chars(4)
        pub_box.append(w_mcl)
        self._widgets["max_consecutive_losses"] = ("int", w_mcl)

        pub_box.append(Gtk.Label(label="Schwab账户:"))
        w_acc = Gtk.Entry()
        w_acc.set_placeholder_text("留空自动")
        w_acc.set_width_chars(12)
        pub_box.append(w_acc)
        self._widgets["account_hash"] = ("str", w_acc)

        pub_box.append(Gtk.Label(label="Tradovate账户:"))
        w_tv = Gtk.Entry()
        w_tv.set_placeholder_text("留空自动")
        w_tv.set_width_chars(14)
        pub_box.append(w_tv)
        self._widgets["s2_tradovate_account"] = ("str", w_tv)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        pub_box.append(spacer)

        pub_box.append(Gtk.Label(label="桌面通知:"))
        w_ntf = Gtk.Switch()
        pub_box.append(w_ntf)
        self._widgets["desktop_notifications"] = ("bool", w_ntf)

        pub_frame.set_child(pub_box)
        self.append(pub_frame)

        # 3. Independent Two-Column Layout: Left = Strategy 1 (USO Options), Right = Strategy 2 (/MCL Futures)
        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        cols.set_homogeneous(True)
        cols.set_vexpand(True)
        cols.set_hexpand(True)
        self.append(cols)

        # ── LEFT COLUMN: Strategy 1 (USO Options · Schwab) ──
        sc_left = Gtk.ScrolledWindow()
        sc_left.set_vexpand(True)
        sc_left.set_hexpand(True)
        sc_left.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        left_col.set_margin_end(4)
        sc_left.set_child(left_col)
        cols.append(sc_left)

        self._intro_card(
            left_col,
            "策略 1 · USO 期权（Schwab）· 规则速览",
            S1_SUMMARY_TEXT,
            css_class="info-card",
        )

        # Strategy 1 backtest options strip (Spread always holds to Friday expiry by default)
        bt_frame = Gtk.Frame()
        bt_frame.add_css_class("card-box")
        bt_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bt_row.set_margin_top(6)
        bt_row.set_margin_bottom(6)
        bt_row.set_margin_start(10)
        bt_row.set_margin_end(10)
        bt_row.append(Gtk.Label(label="期权回测 IV/HV 倍率:"))
        self._bt_iv_spin = Gtk.SpinButton.new_with_range(0.80, 1.50, 0.05)
        self._bt_iv_spin.set_digits(2)
        self._bt_iv_spin.set_value(1.10)
        self._bt_iv_spin.set_width_chars(6)
        bt_row.append(self._bt_iv_spin)
        bt_note = Gtk.Label(label="Spread 默认拿至周五到期")
        bt_note.add_css_class("muted")
        bt_row.append(bt_note)
        bt_frame.set_child(bt_row)
        left_col.append(bt_frame)

        g1 = self._section(left_col, "1. 启用开关、周三信号与周四补单")
        self._add_switch(g1, 0, "s1_enabled", "启用策略 1 自动调度（USO 期权）")
        self._add_switch(g1, 1, "require_wed_below_prev_fri", "前置过滤（USO 周三价 < 上周五收盘）")
        self._add_switch(g1, 2, "s1_thu_makeup_enabled", "周三未成时周四 09:40~10:00 自动补单（须仍 < 上周五且达门槛）")
        self._add_spin(g1, 3, "eval_minutes_before_close", "周三收盘前评估分钟数", 5, 180, 1, 0)
        self._add_switch(g1, 4, "skip_friday_holiday_spread", "周五休市周自动跳过 Spread")

        g2 = self._section(left_col, "2. 策略类型与选腿（默认 Delta 0.35 / 0.15）")
        self._add_dropdown(g2, 0, "strategy_type", "策略类型", [
            ("bull_put_spread", "Bull Put Spread（卖虚值看跌价差 · 推荐）"),
            ("long_call", "Long Call（买看涨期权 · 不推荐长期用）"),
        ])
        self._add_dropdown(g2, 1, "expiry_choice", "目标到期日", [
            ("this_friday", "当周周五（Spread 推荐）"),
            ("next_friday", "下周周五（Long Call 默认）"),
        ])
        self._add_dropdown(g2, 2, "strike_mode", "行权价定位方式", [
            ("pct_offset", "按现价百分比偏移（%）"),
            ("delta", "按期权链目标 Delta（推荐）"),
        ])
        self._add_spin(g2, 3, "short_offset_pct", "空头 Put 短腿偏移 (%)", -15.0, 5.0, 0.5, 1)
        self._add_spin(g2, 4, "long_offset_pct", "保护 Put 长腿偏移 (%)", -25.0, 4.0, 0.5, 1)
        self._add_spin(g2, 5, "call_offset_pct", "Long Call 行权价偏移 (%)", -10.0, 10.0, 0.5, 1)
        self._add_spin(g2, 6, "short_target_delta", "短腿目标 Delta", 0.05, 0.70, 0.02, 2)
        self._add_spin(g2, 7, "long_target_delta", "长腿目标 Delta", 0.02, 0.50, 0.02, 2)
        self._add_spin(g2, 8, "call_target_delta", "Call 目标 Delta", 0.10, 0.85, 0.05, 2)
        self._add_spin(g2, 9, "min_spread_width_usd", "最小价差宽度 ($)", 0.5, 20.0, 0.5, 1)
        self._add_spin(g2, 10, "max_spread_width_usd", "最大价差宽度 ($)", 1.0, 50.0, 0.5, 1)

        g3 = self._section(left_col, "3. 流动性与权利金质量门槛（不达标直接跳过）")
        self._add_spin(g3, 0, "max_bid_ask_pct", "最大组合买卖价差比例 (%)", 1.0, 100.0, 1.0, 1)
        self._add_spin(g3, 1, "min_open_interest", "单腿最小未平仓量 (OI)", 0, 50000, 10, 0)
        self._add_spin(g3, 2, "min_credit_usd", "Spread 最小净收权利金 ($/股 · 推荐 0.30)", 0.05, 10.0, 0.05, 2)
        self._add_spin(g3, 3, "min_return_on_risk_pct", "Spread 最小回报风险比 (% · 推荐 20%)", 0.0, 80.0, 1.0, 1)

        g4 = self._section(left_col, "4. 策略 1 仓位与 1R 风险预算")
        self._add_dropdown(g4, 0, "risk_mode", "1R 风险预算模式", [
            ("fixed_usd", "固定美元金额 ($)"),
            ("pct_equity", "账户净值百分比 (%)"),
        ])
        self._add_spin(g4, 1, "risk_fixed_usd", "单笔固定风险预算 1R ($)", 50.0, 500000.0, 50.0, 0)
        self._add_spin(g4, 2, "risk_pct_equity", "单笔净值风险比例 (%)", 0.1, 25.0, 0.1, 1)
        self._add_spin(g4, 3, "max_contracts", "单笔手数硬上限", 1, 200, 1, 0)

        g5 = self._section(left_col, "5. 限价追价与止盈/强平离场规则")
        self._add_spin(g5, 0, "initial_price_offset", "初始挂单相对 Mid 偏移 ($)", -0.20, 0.20, 0.01, 2)
        self._add_spin(g5, 1, "chase_interval_sec", "追价轮询间隔 (秒)", 5, 120, 1, 0)
        self._add_spin(g5, 2, "chase_step_usd", "每次追价步长 ($)", 0.01, 0.25, 0.01, 2)
        self._add_spin(g5, 3, "entry_max_chase_usd", "开仓最大追价 ($)", 0.00, 1.00, 0.01, 2)
        self._add_spin(g5, 4, "entry_timeout_sec", "开仓超时撤单 (秒)", 30, 600, 10, 0)
        self._add_spin(g5, 5, "profit_take_pct", "Spread 提前止盈比例 (% · 0=关闭)", 0.0, 99.0, 1.0, 1)
        self._add_spin(g5, 6, "profit_take_residual_usd", "Spread 残值止盈线 ($ · 0=关闭)", 0.00, 1.00, 0.01, 2)
        self._add_spin(g5, 7, "stop_loss_r", "止损线 (占 1R 比例 · 0=关闭)", 0.00, 1.00, 0.05, 2)
        self._add_spin(g5, 8, "spread_exit_minutes_before_close", "Spread 周五强平提前分钟数", 10, 180, 1, 0)
        self._add_spin(g5, 9, "call_exit_minutes_before_close", "Call 周四强平提前分钟数", 5, 180, 1, 0)
        self._add_spin(g5, 10, "exit_max_chase_usd", "强平最大追价 ($)", 0.01, 2.00, 0.01, 2)
        self._add_spin(g5, 11, "monitor_interval_sec", "盘中盯市刷新间隔 (秒)", 10, 300, 5, 0)

        # ── RIGHT COLUMN: Strategy 2 (Crude Oil Futures · Tradovate) ──
        sc_right = Gtk.ScrolledWindow()
        sc_right.set_vexpand(True)
        sc_right.set_hexpand(True)
        sc_right.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        right_col.set_margin_end(4)
        sc_right.set_child(right_col)
        cols.append(sc_right)

        self._intro_card(
            right_col,
            "策略 2 · /MCL 原油期货（Tradovate）· 规则速览",
            S2_SUMMARY_TEXT,
            css_class="info-card-amber",
        )

        g6a = self._section(right_col, "1. 启用开关、合约与 Tradovate 保证金时段")
        self._add_switch(g6a, 0, "s2_enabled", "启用策略 2 自动调度（原油期货多头）")
        self._add_dropdown(g6a, 1, "s2_symbol", "期货合约标的", [
            ("/MCL", "/MCL 微型原油（$100/点 · 日内$100 · 推荐）"),
            ("/CL", "/CL 标准原油（$1000/点 · 日内$1000）"),
        ])
        self._add_switch(g6a, 2, "s2_require_wed_below_prev_fri", "前置过滤（期货周三价 < 上周五收盘）")
        self._add_dropdown(g6a, 3, "s2_entry_timing", "入场时间窗口（匹配 Tradovate 保证金）", [
            ("wed_globex", "周三美东 18:05（推荐 · 免隔夜保证金）"),
            ("thu_open", "周四美东 09:30（仅美股日盘 · 免隔夜保证金）"),
            ("wed_close", "周三美东 15:55（跨16:45 · 需~$873/手隔夜）"),
        ])
        self._add_dropdown(g6a, 4, "s2_exit_timing", "时间离场窗口（16:45 ET 切隔夜保证金）", [
            ("thu_close", "周四收盘前平仓（推荐 · 避开 16:45 红线）"),
            ("fri_close", "周五收盘前平仓（跨周四16:45 · 需隔夜）"),
        ])
        self._add_spin(g6a, 5, "s2_exit_minutes_before_1700", "17:00 ET 前提前平仓分钟数（须 ≥16 · 推荐 21 即 16:39）", 5, 180, 1, 0)

        g6b = self._section(right_col, "2. 止损止盈（固定 ATR 止损 + OCO 自动止盈）")
        self._add_spin(g6b, 0, "s2_stop_atr_mult", "ATR(14) 硬止损倍数（推荐 1.00×）", 0.25, 3.0, 0.05, 2)
        self._add_spin(g6b, 1, "s2_take_profit_r", "止盈目标 R（OCO 自动挂单 · 推荐 0.50R）", 0.0, 10.0, 0.10, 2)
        self._add_dropdown(g6b, 2, "s2_order_type", "开仓委托类型", [
            ("Limit", "Limit 限价单（按实时 Mid 挂单）"),
            ("Market", "Market 市价单（立即成交）"),
        ])

        g6c = self._section(right_col, "3. 策略 2 仓位与 1R 风险预算（可去「凯利仓位参考」一键预填）")
        self._add_spin(g6c, 0, "s2_risk_fixed_usd", "策略 2 单笔 1R 风险预算 ($)", 100.0, 500000.0, 50.0, 0)
        self._add_spin(g6c, 1, "s2_max_contracts", "策略 2 单笔手数硬上限", 1, 50, 1, 0)

    def _intro_card(self, parent: Gtk.Box, title: str, body: str, *, css_class: str) -> None:
        frame = Gtk.Frame()
        frame.add_css_class(css_class)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        lbl_t = Gtk.Label(label=title)
        lbl_t.set_xalign(0)
        lbl_t.add_css_class("section-title")
        lbl_b = Gtk.Label(label=body)
        lbl_b.set_xalign(0)
        lbl_b.set_wrap(True)
        lbl_b.add_css_class("muted")
        box.append(lbl_t)
        box.append(lbl_b)
        frame.set_child(box)
        parent.append(frame)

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
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        box.append(grid)
        frame.set_child(box)
        parent.append(frame)
        return grid

    def _add_label(self, grid: Gtk.Grid, row: int, text: str) -> None:
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.set_hexpand(True)
        lbl.set_wrap(True)
        grid.attach(lbl, 0, row, 1, 1)

    def _add_spin(self, grid: Gtk.Grid, row: int, key: str, label: str, lo: float, hi: float, step: float, digits: int) -> None:
        self._add_label(grid, row, label)
        w = Gtk.SpinButton.new_with_range(lo, hi, step)
        w.set_digits(digits)
        w.set_width_chars(8)
        grid.attach(w, 1, row, 1, 1)
        self._widgets[key] = ("int" if digits == 0 else "float", w)

    def _add_switch(self, grid: Gtk.Grid, row: int, key: str, label: str) -> None:
        self._add_label(grid, row, label)
        w = Gtk.Switch()
        w.set_halign(Gtk.Align.END)
        grid.attach(w, 1, row, 1, 1)
        self._widgets[key] = ("bool", w)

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
        self._on_backtest(vals, strategy, round(self._bt_iv_spin.get_value(), 2), True)
