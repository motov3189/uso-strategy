"""Interactive conservative Kelly position-sizing advisor panel for GTK4 UI."""
from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from ..engine import KELLY_CONSERVATIVE_BASE, compute_kelly_tiers


class KellyAdvisorPanel(Gtk.ScrolledWindow):
    """Displays conservative Kelly tiers (anchored to ex-2026 Full Kelly = 34.2%)
    and reminds the trader how much 1R budget & /MCL contracts to set."""

    def __init__(self, *, on_apply_tier: Callable[[dict[str, Any]], None]):
        super().__init__()
        self.set_vexpand(True)
        self.set_hexpand(True)
        self._on_apply_tier = on_apply_tier
        self._suppress = False
        self._user_edited = False
        self._latest_state: dict[str, Any] = {}
        self._last_tiers: list[dict[str, Any]] = []

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(12)
        root.set_margin_bottom(16)
        root.set_margin_start(14)
        root.set_margin_end(14)
        self.set_child(root)

        # 1. Current setting status reminder banner
        banner_frame = Gtk.Frame()
        banner_frame.add_css_class("card-box")
        banner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        banner_box.set_margin_top(10)
        banner_box.set_margin_bottom(10)
        banner_box.set_margin_start(14)
        banner_box.set_margin_end(14)
        self._current_title = Gtk.Label(label="当前仓位体检 · 加载中…")
        self._current_title.set_xalign(0)
        self._current_title.add_css_class("section-title")
        self._current_detail = Gtk.Label(
            label="以剔除 2026 顺风年后的保守全凯利 34.2% 为基准（/MCL · TP=0.50R · SL=1.0×ATR14 · 5年最大连亏 3 笔 / -2.08R）"
        )
        self._current_detail.set_xalign(0)
        self._current_detail.set_wrap(True)
        self._current_detail.add_css_class("muted")
        banner_box.append(self._current_title)
        banner_box.append(self._current_detail)
        banner_frame.set_child(banner_box)
        root.append(banner_frame)

        # 2. Interactive calculator inputs (auto-synced from live account + /MCL ATR14)
        ctrl_frame = Gtk.Frame()
        ctrl_frame.add_css_class("card-box")
        ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        ctrl.set_margin_top(10)
        ctrl.set_margin_bottom(10)
        ctrl.set_margin_start(12)
        ctrl.set_margin_end(12)

        ctrl.append(Gtk.Label(label="账户净值 ($):"))
        self._eq_spin = Gtk.SpinButton.new_with_range(1000.0, 5_000_000.0, 1000.0)
        self._eq_spin.set_digits(0)
        self._eq_spin.set_value(50000.0)
        self._eq_spin.set_width_chars(9)
        self._eq_spin.connect("value-changed", self._on_input_changed)
        ctrl.append(self._eq_spin)

        ctrl.append(Gtk.Label(label="单手 1R ($):"))
        self._rpc_spin = Gtk.SpinButton.new_with_range(20.0, 20000.0, 10.0)
        self._rpc_spin.set_digits(0)
        self._rpc_spin.set_value(314.0)
        self._rpc_spin.set_width_chars(7)
        self._rpc_spin.connect("value-changed", self._on_input_changed)
        ctrl.append(self._rpc_spin)

        ctrl.append(Gtk.Label(label="ATR14 (%):"))
        self._atr_spin = Gtk.SpinButton.new_with_range(0.5, 20.0, 0.1)
        self._atr_spin.set_digits(2)
        self._atr_spin.set_value(3.81)
        self._atr_spin.set_width_chars(6)
        self._atr_spin.connect("value-changed", self._on_input_changed)
        ctrl.append(self._atr_spin)

        ctrl.append(Gtk.Label(label="保守全凯利 (%):"))
        self._kelly_spin = Gtk.SpinButton.new_with_range(5.0, 80.0, 0.5)
        self._kelly_spin.set_digits(1)
        self._kelly_spin.set_value(round(KELLY_CONSERVATIVE_BASE * 100.0, 1))
        self._kelly_spin.set_width_chars(6)
        self._kelly_spin.connect("value-changed", self._on_input_changed)
        ctrl.append(self._kelly_spin)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        ctrl.append(spacer)

        btn_sync = Gtk.Button(label="同步当前账户与最新ATR")
        btn_sync.connect("clicked", self._on_sync_clicked)
        ctrl.append(btn_sync)

        ctrl_frame.set_child(ctrl)
        root.append(ctrl_frame)

        # 3. Three actionable tier cards (稳健档 / 推荐档 / 进取档 1/4 凯利)
        cards_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        cards_row.set_homogeneous(True)
        self._tier_widgets: dict[str, dict[str, Any]] = {}

        tier_meta = [
            ("conservative", "稳健档 · 1/16 凯利", "pill-ok"),
            ("recommended", "推荐档 · 1/8 凯利", "pill-info"),
            ("aggressive", "进取档 · 1/4 凯利", "pill-warn"),
        ]
        for key, heading, pill_cls in tier_meta:
            frame = Gtk.Frame()
            frame.add_css_class("card-box")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            box.set_margin_top(12)
            box.set_margin_bottom(12)
            box.set_margin_start(14)
            box.set_margin_end(14)

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            title = Gtk.Label(label=heading)
            title.set_xalign(0)
            title.set_hexpand(True)
            title.add_css_class("section-title")
            pill = Gtk.Label(label="—")
            pill.add_css_class("pill")
            pill.add_css_class(pill_cls)
            top.append(title)
            top.append(pill)
            box.append(top)

            big = Gtk.Label(label="—")
            big.set_xalign(0)
            big.add_css_class("kpi-val")
            box.append(big)

            meta = Gtk.Label(label="—")
            meta.set_xalign(0)
            meta.set_wrap(True)
            meta.add_css_class("mono")
            box.append(meta)

            note = Gtk.Label(label="—")
            note.set_xalign(0)
            note.set_wrap(True)
            note.add_css_class("muted")
            box.append(note)

            btn = Gtk.Button(label="一键填入策略 2 设置")
            if key == "recommended":
                btn.add_css_class("suggested-action")
            btn.connect("clicked", lambda _b, k=key: self._apply_tier_by_key(k))
            box.append(btn)

            frame.set_child(box)
            cards_row.append(frame)
            self._tier_widgets[key] = {"pill": pill, "big": big, "meta": meta, "note": note}
        root.append(cards_row)

        # 4. Full 5-tier comparison table + risk warnings
        tbl_lbl = Gtk.Label(label="全档位对照表（含半凯利与全凯利警示 · 均基于剔除 2026 后的保守凯利基准）")
        tbl_lbl.set_xalign(0)
        tbl_lbl.add_css_class("section-title")
        root.append(tbl_lbl)

        sc = Gtk.ScrolledWindow()
        sc.set_vexpand(True)
        sc.set_min_content_height(210)
        self._table_tv = Gtk.TextView(editable=False, cursor_visible=False)
        self._table_tv.add_css_class("mono")
        sc.set_child(self._table_tv)
        root.append(sc)

        self._recompute()

    def _on_input_changed(self, *_args) -> None:
        if self._suppress:
            return
        self._user_edited = True
        self._recompute()

    def _on_sync_clicked(self, *_args) -> None:
        self._user_edited = False
        self.sync_from_state(self._latest_state, force=True)

    def set_base_kelly_pct(self, pct: float) -> None:
        if pct <= 0:
            return
        self._suppress = True
        self._kelly_spin.set_value(max(5.0, min(80.0, round(pct, 1))))
        self._suppress = False
        self._recompute()

    def sync_from_state(self, st: dict[str, Any], *, force: bool = False) -> None:
        self._latest_state = st or {}
        gw = self._latest_state.get("gateway") or {}
        s2_ev = self._latest_state.get("s2_last_evaluation") or {}
        s2_cur = self._latest_state.get("s2_current_cycle") or {}
        p2 = s2_ev.get("plan") or {}

        if force or not self._user_edited:
            self._suppress = True
            tv_nlv = gw.get("tradovate_nlv")
            sc_nlv = gw.get("account_nlv")
            if tv_nlv and float(tv_nlv) >= 1000.0:
                self._eq_spin.set_value(round(float(tv_nlv), 0))
            elif sc_nlv and float(sc_nlv) >= 1000.0:
                self._eq_spin.set_value(round(float(sc_nlv), 0))

            rpc = p2.get("max_risk_per_contract")
            if not rpc and s2_cur.get("actual_max_risk_usd") and s2_cur.get("contracts"):
                rpc = float(s2_cur["actual_max_risk_usd"]) / max(1, int(s2_cur["contracts"]))
            if rpc and float(rpc) >= 20.0:
                self._rpc_spin.set_value(round(float(rpc), 0))

            atr_pct = p2.get("atr14_pct")
            if atr_pct and float(atr_pct) >= 0.5:
                self._atr_spin.set_value(round(float(atr_pct), 2))
            self._suppress = False

        self._recompute()

    def _classify_current(self, cur_f_pct: float, base_pct: float) -> str:
        c16 = base_pct / 16.0
        c8 = base_pct / 8.0
        c4 = base_pct / 4.0
        if cur_f_pct <= c16 * 0.75:
            return "超稳健实测仓（低于稳健档）"
        if cur_f_pct <= (c16 + c8) / 2.0:
            return "稳健档区间（~1/16 凯利）"
        if cur_f_pct <= (c8 + c4) / 2.0:
            return "推荐档区间（~1/8 凯利）"
        if cur_f_pct <= c4 * 1.25:
            return "进取档区间（~1/4 凯利）"
        return "⚠️ 高于 1/4 凯利（偏激进，建议下调）"

    def _recompute(self) -> None:
        eq = float(self._eq_spin.get_value())
        rpc = float(self._rpc_spin.get_value())
        atr_pct = float(self._atr_spin.get_value())
        base_pct = float(self._kelly_spin.get_value())

        tiers = compute_kelly_tiers(
            account_equity=eq,
            risk_per_contract_usd=rpc,
            atr_pct=atr_pct,
            base_full_kelly=base_pct / 100.0,
        )
        self._last_tiers = tiers

        # Update current status banner
        settings = (self._latest_state.get("settings") or {})
        cur_budget = float(settings.get("s2_risk_fixed_usd") or 500.0)
        cur_max_c = int(settings.get("s2_max_contracts") or 5)
        cur_sym = str(settings.get("s2_symbol") or "/MCL")
        cur_f_pct = (cur_budget / eq * 100.0) if eq > 0 else 0.0
        cur_qty = min(cur_max_c, int(cur_budget // rpc)) if rpc > 0 else 0
        ratio_txt = f"约 1/{base_pct / cur_f_pct:.1f} 凯利" if cur_f_pct > 0 else "—"
        tier_tag = self._classify_current(cur_f_pct, base_pct)
        self._current_title.set_text(
            f"当前策略 2 ({cur_sym}) 仓位体检：预算 ${cur_budget:,.0f}（占净值 {cur_f_pct:.2f}% · {ratio_txt}）→ {cur_qty} 手（上限 {cur_max_c} 手）· {tier_tag}"
        )
        self._current_detail.set_text(
            f"基准保守全凯利 = {base_pct:.1f}%（剔除 2026 顺风年常态估计） | 单手 1R = ${rpc:,.0f}（ATR14={atr_pct:.2f}%） | "
            f"历史 5 年最大连亏 3 笔（最痛 -2.08R），建议始终控制在 1/4 凯利（{base_pct/4.0:.2f}%）以内。"
        )

        # Update 3 actionable cards
        for row in tiers:
            w = self._tier_widgets.get(row["key"])
            if not w:
                continue
            w["pill"].set_text(f"1R = {row['f_pct']:.2f}%")
            w["big"].set_text(f"${row['budget_usd']:,.0f}  →  {row['contracts']} 手 {cur_sym}")
            w["meta"].set_text(
                f"名义杠杆: {row['notional_leverage']:.2f}×  |  实际 1R: ${row['actual_risk_usd']:,.0f}\n"
                f"常态年化/回撤: +{row['est_normal_cagr_pct']:.1f}% / -{row['est_normal_dd_pct']:.1f}%\n"
                f"全5年年化/回撤: +{row['est_5y_cagr_pct']:.1f}% / -{row['est_5y_dd_pct']:.1f}%\n"
                f"最痛3连亏(-2.08R): -{row['est_3loss_dd_pct']:.1f}%"
            )
            w["note"].set_text(row["note"])

        # Update full 5-tier table
        lines = [
            f"{'档位':<16} {'1R占比':>7} {'名义杠杆':>7} {'建议1R预算':>10} {'建议手数':>7} {'常态年化/回撤':>15} {'全5年年化/回撤':>16} {'最痛3连亏':>9}  说明",
            "-" * 112,
        ]
        for row in tiers:
            tag = f"{row['label']}({row['frac_label']})"
            lines.append(
                f"{tag:<16} {row['f_pct']:>6.2f}% {row['notional_leverage']:>6.2f}x "
                f"${row['budget_usd']:>9,.0f} {row['contracts']:>5d}手  "
                f"+{row['est_normal_cagr_pct']:>4.1f}% / -{row['est_normal_dd_pct']:>4.1f}%   "
                f"+{row['est_5y_cagr_pct']:>5.1f}% / -{row['est_5y_dd_pct']:>4.1f}%   "
                f"-{row['est_3loss_dd_pct']:>5.1f}%   {row['note']}"
            )
        lines.extend([
            "",
            "风控备忘：",
            "  1. 本页仅作仓位提醒与试算；点击卡片上的「一键填入策略 2 设置」只会把建议预算与手数上限预填进设置表单，需你在设置页确认并点击「保存并热生效」。",
            "  2. 期货存在地缘事件隔夜跳空风险（可能跳过止损亏 -2R）：1/16 ~ 1/8 凯利遇 -2R 跳空仅亏 4% ~ 9%，1/4 凯利会亏 ~17%，半凯利以上存在穿仓爆仓风险。",
            "  3. Tradovate 保证金时段规则（实测 /MCL：日内 $100/手 vs 隔夜全额 ~$873/手）：",
            "     • 日内时段：美东 18:00 ET 开盘 → 次日 16:45 ET（仅需 $100/手日内保证金）；",
            "     • 隔夜红线：美东 16:45 ET ~ 18:00 ET 切换全额初始保证金（~$873/手），不足将被自动强平并收罚金。",
            "     • 因此推荐「周三 18:05 ET 入场 → 周四 16:40 ET 平仓」：全程在同一 CME 交易日内，既吃满夜盘+日盘又完全避开隔夜保证金！",
            "  4. 当策略 2 处于「自动未启用（关闭）」状态时，已有手动开仓依然会被后台每 30 秒监控、对账并在 16:40 ET 自动撤 OCO 平仓；仅下一周不会自动新开仓。",
        ])
        self._table_tv.get_buffer().set_text("\n".join(lines))

    def _apply_tier_by_key(self, key: str) -> None:
        row = next((r for r in self._last_tiers if r["key"] == key), None)
        if row is not None:
            self._on_apply_tier(row)
