"""Pure I/O-free strategy engine and 5-year Black-Scholes backtester for USO Strategy."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
from typing import Sequence

from .calendar import ET, prev_week_last_trading_day, week_schedule
from .config import Settings


@dataclass(frozen=True)
class DailyBar:
    date: str          # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


@dataclass(frozen=True)
class OptionQuote:
    symbol: str
    contract_type: str  # PUT or CALL
    expiration: str     # YYYY-MM-DD
    strike: float
    bid: float
    ask: float
    delta: float | None
    open_interest: int
    multiplier: float = 100.0

    @property
    def mid(self) -> float:
        return round((self.bid + self.ask) / 2.0, 4)


@dataclass(frozen=True)
class SignalDecision:
    triggered: bool
    prev_fri_date: str
    prev_fri_close: float
    eval_price: float
    change_pct: float
    reason: str


@dataclass(frozen=True)
class ContractPlan:
    strategy_type: str          # bull_put_spread | long_call
    expiration: str             # YYYY-MM-DD
    short_symbol: str | None
    short_strike: float | None
    long_symbol: str
    long_strike: float
    short_bid: float | None
    short_ask: float | None
    long_bid: float
    long_ask: float
    combo_bid: float            # natural open price for credit spread / sell price for call
    combo_ask: float            # natural close price for credit spread / buy price for call
    combo_mid: float
    bid_ask_pct: float
    width_usd: float
    max_risk_per_contract: float  # dollars per 1 contract (×100)
    expected_credit_or_debit: float  # positive dollars/share (credit for spread, debit for call)
    return_on_risk_pct: float | None
    plan_hash: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ContractSelectionResult:
    ok: bool
    plan: ContractPlan | None
    skip_reason: str | None
    detail: str


@dataclass(frozen=True)
class SizingResult:
    ok: bool
    contracts: int
    risk_budget_usd: float
    actual_max_risk_usd: float
    skip_reason: str | None
    detail: str


@dataclass(frozen=True)
class ExitDecision:
    should_exit: bool
    reason: str | None          # PROFIT_TAKE | STOP_LOSS | FORCED_CLOSE | None
    forced: bool
    use_single_leg_fallback: bool
    current_mark: float
    current_pnl_usd: float
    current_pnl_r: float
    profit_captured_pct: float | None
    detail: str


def evaluate_signal(
    bars: Sequence[DailyBar],
    live_price: float,
    prev_fri_date: date,
    settings: Settings,
) -> SignalDecision:
    """Evaluate the zero-parameter rule: Wed price < Prev Fri Close."""
    if live_price <= 0 or not math.isfinite(live_price):
        raise ValueError(f"无效的 USO 实时价格：{live_price!r}")
    target_str = prev_fri_date.isoformat()
    by_date = {b.date: b for b in bars}
    ref_bar = by_date.get(target_str)
    if ref_bar is None:
        # Fallback: latest bar strictly on or before prev_fri_date
        candidates = [b for b in bars if b.date <= target_str]
        if not candidates:
            raise ValueError(f"日线历史缺少基准日 {target_str} 及之前的数据。")
        ref_bar = max(candidates, key=lambda b: b.date)
    prev_close = ref_bar.close
    change_pct = (live_price / prev_close - 1.0) * 100.0
    if not settings.require_wed_below_prev_fri:
        return SignalDecision(
            triggered=True,
            prev_fri_date=ref_bar.date,
            prev_fri_close=prev_close,
            eval_price=live_price,
            change_pct=round(change_pct, 4),
            reason="FILTER_DISABLED",
        )
    if live_price < prev_close:
        return SignalDecision(
            triggered=True,
            prev_fri_date=ref_bar.date,
            prev_fri_close=prev_close,
            eval_price=live_price,
            change_pct=round(change_pct, 4),
            reason="WED_BELOW_PREV_FRI",
        )
    return SignalDecision(
        triggered=False,
        prev_fri_date=ref_bar.date,
        prev_fri_close=prev_close,
        eval_price=live_price,
        change_pct=round(change_pct, 4),
        reason="SKIPPED_SIGNAL_ABOVE_PREV_FRI",
    )


def parse_chain_contracts(
    chain_payload: dict,
    contract_type: str,
    target_expiry_date: date,
) -> list[OptionQuote]:
    """Extract OptionQuote items matching ``contract_type`` and ``target_expiry_date``."""
    ctype = contract_type.upper()
    map_key = "putExpDateMap" if ctype == "PUT" else "callExpDateMap"
    exp_map = chain_payload.get(map_key) or {}
    prefix = target_expiry_date.isoformat()
    matched_strikes = None
    for exp_key, strikes_dict in exp_map.items():
        if str(exp_key).split(":")[0] == prefix:
            matched_strikes = strikes_dict
            break
    if not matched_strikes:
        return []
    out: list[OptionQuote] = []
    for strike_key, items in matched_strikes.items():
        if not items:
            continue
        raw = items[0]
        sym = str(raw.get("symbol") or "").strip().upper()
        if not sym:
            continue
        try:
            strike = float(raw.get("strikePrice") if raw.get("strikePrice") is not None else strike_key)
            bid = float(raw.get("bid") or 0.0)
            ask = float(raw.get("ask") or 0.0)
            oi = int(raw.get("openInterest") or 0)
            mult = float(raw.get("multiplier") or 100.0)
            raw_delta = raw.get("delta")
            delta = float(raw_delta) if raw_delta not in (None, "NaN", "") else None
            if delta is not None and not math.isfinite(delta):
                delta = None
        except (TypeError, ValueError):
            continue
        out.append(OptionQuote(
            symbol=sym,
            contract_type=ctype,
            expiration=prefix,
            strike=strike,
            bid=bid,
            ask=ask,
            delta=delta,
            open_interest=oi,
            multiplier=mult,
        ))
    out.sort(key=lambda c: c.strike)
    return out


def _plan_hash(fields_dict: dict) -> str:
    raw = json.dumps(fields_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _pick_by_strike_or_delta(
    contracts: Sequence[OptionQuote],
    *,
    strike_mode: str,
    target_strike: float,
    target_abs_delta: float,
) -> OptionQuote | None:
    if not contracts:
        return None
    if strike_mode == "delta":
        with_delta = [c for c in contracts if c.delta is not None]
        if with_delta:
            return min(with_delta, key=lambda c: (abs(abs(c.delta) - target_abs_delta), abs(c.strike - target_strike)))
    return min(contracts, key=lambda c: abs(c.strike - target_strike))


def select_contracts(
    chain_payload: dict,
    spot: float,
    target_expiry_date: date,
    settings: Settings,
) -> ContractSelectionResult:
    """Select option legs deterministically with width clamping and strict liquidity gates."""
    if spot <= 0:
        return ContractSelectionResult(False, None, "SKIPPED_BAD_SPOT", f"现价无效：{spot}")

    if settings.strategy_type == "bull_put_spread":
        puts = parse_chain_contracts(chain_payload, "PUT", target_expiry_date)
        if not puts:
            return ContractSelectionResult(
                False, None, "SKIPPED_NO_CHAIN",
                f"未找到到期日 {target_expiry_date.isoformat()} 的 Put 期权链。",
            )
        target_short_k = spot * (1.0 + settings.short_offset_pct / 100.0)
        short_leg = _pick_by_strike_or_delta(
            puts,
            strike_mode=settings.strike_mode,
            target_strike=target_short_k,
            target_abs_delta=settings.short_target_delta,
        )
        if short_leg is None:
            return ContractSelectionResult(False, None, "SKIPPED_NO_STRIKE", "无法选出空头 Put 行权价。")

        # Width clamping: choose long leg among strikes strictly inside [min_width, max_width]
        valid_longs = [
            c for c in puts
            if settings.min_spread_width_usd - 1e-9 <= (short_leg.strike - c.strike) <= settings.max_spread_width_usd + 1e-9
        ]
        if not valid_longs:
            return ContractSelectionResult(
                False, None, "SKIPPED_NO_VALID_WIDTH",
                f"短腿 ${short_leg.strike:g} 下方无满足宽度 [{settings.min_spread_width_usd:g}, {settings.max_spread_width_usd:g}] 的长腿。",
            )
        target_long_k = spot * (1.0 + settings.long_offset_pct / 100.0)
        long_leg = _pick_by_strike_or_delta(
            valid_longs,
            strike_mode=settings.strike_mode,
            target_strike=target_long_k,
            target_abs_delta=settings.long_target_delta,
        )
        assert long_leg is not None
        width = round(short_leg.strike - long_leg.strike, 4)

        # Liquidity gates (strict skip)
        if short_leg.bid <= 0 or short_leg.ask <= short_leg.bid or long_leg.ask <= 0:
            return ContractSelectionResult(
                False, None, "SKIPPED_LIQUIDITY",
                f"报价异常：短腿 {short_leg.bid}/{short_leg.ask}，长腿 {long_leg.bid}/{long_leg.ask}",
            )
        if short_leg.open_interest < settings.min_open_interest or long_leg.open_interest < settings.min_open_interest:
            return ContractSelectionResult(
                False, None, "SKIPPED_LIQUIDITY",
                f"未平仓量不足（要求 ≥{settings.min_open_interest}）：短腿 OI={short_leg.open_interest}，长腿 OI={long_leg.open_interest}",
            )
        # Combo quotes for selling vertical credit spread:
        # natural credit = short_bid - long_ask; worst buyback = short_ask - long_bid
        combo_nat_credit = round(short_leg.bid - long_leg.ask, 4)
        combo_worst_debit = round(short_leg.ask - long_leg.bid, 4)
        combo_mid = round(short_leg.mid - long_leg.mid, 4)
        if combo_mid <= 0:
            return ContractSelectionResult(
                False, None, "SKIPPED_LOW_CREDIT",
                f"组合 Mid 权利金 ≤ 0（{combo_mid:.2f}）。",
            )
        spread_width_quote = max(0.0, combo_worst_debit - combo_nat_credit)
        bid_ask_pct = (spread_width_quote / combo_mid) * 100.0
        if bid_ask_pct > settings.max_bid_ask_pct:
            return ContractSelectionResult(
                False, None, "SKIPPED_LIQUIDITY",
                f"组合买卖价差过宽：{bid_ask_pct:.1f}% > {settings.max_bid_ask_pct:.1f}%",
            )
        if combo_mid < settings.min_credit_usd:
            return ContractSelectionResult(
                False, None, "SKIPPED_LOW_CREDIT",
                f"净收权利金 ${combo_mid:.2f} < 最低门槛 ${settings.min_credit_usd:.2f}",
            )
        max_risk_per_share = width - combo_mid
        if max_risk_per_share <= 0:
            return ContractSelectionResult(False, None, "SKIPPED_BAD_QUOTE", "最大风险计算 ≤ 0。")
        ror_pct = (combo_mid / max_risk_per_share) * 100.0
        if ror_pct < settings.min_return_on_risk_pct:
            return ContractSelectionResult(
                False, None, "SKIPPED_LOW_CREDIT",
                f"回报风险比 {ror_pct:.1f}% < 门槛 {settings.min_return_on_risk_pct:.1f}%",
            )
        max_risk_contract = round(max_risk_per_share * short_leg.multiplier, 2)
        h = _plan_hash({
            "t": "bull_put_spread", "exp": short_leg.expiration,
            "s": short_leg.symbol, "l": long_leg.symbol, "mid": round(combo_mid, 2),
        })
        plan = ContractPlan(
            strategy_type="bull_put_spread",
            expiration=short_leg.expiration,
            short_symbol=short_leg.symbol,
            short_strike=short_leg.strike,
            long_symbol=long_leg.symbol,
            long_strike=long_leg.strike,
            short_bid=short_leg.bid,
            short_ask=short_leg.ask,
            long_bid=long_leg.bid,
            long_ask=long_leg.ask,
            combo_bid=combo_nat_credit,
            combo_ask=combo_worst_debit,
            combo_mid=round(combo_mid, 2),
            bid_ask_pct=round(bid_ask_pct, 2),
            width_usd=width,
            max_risk_per_contract=max_risk_contract,
            expected_credit_or_debit=round(combo_mid, 2),
            return_on_risk_pct=round(ror_pct, 2),
            plan_hash=h,
        )
        return ContractSelectionResult(True, plan, None, "OK")

    # Strategy 2: long_call
    calls = parse_chain_contracts(chain_payload, "CALL", target_expiry_date)
    if not calls:
        return ContractSelectionResult(
            False, None, "SKIPPED_NO_CHAIN",
            f"未找到到期日 {target_expiry_date.isoformat()} 的 Call 期权链。",
        )
    target_k = spot * (1.0 + settings.call_offset_pct / 100.0)
    call_leg = _pick_by_strike_or_delta(
        calls,
        strike_mode=settings.strike_mode,
        target_strike=target_k,
        target_abs_delta=settings.call_target_delta,
    )
    if call_leg is None:
        return ContractSelectionResult(False, None, "SKIPPED_NO_STRIKE", "无法选出 Call 行权价。")
    if call_leg.bid <= 0 or call_leg.ask <= call_leg.bid:
        return ContractSelectionResult(
            False, None, "SKIPPED_LIQUIDITY",
            f"Call 报价异常：{call_leg.bid}/{call_leg.ask}",
        )
    if call_leg.open_interest < settings.min_open_interest:
        return ContractSelectionResult(
            False, None, "SKIPPED_LIQUIDITY",
            f"Call 未平仓量不足：OI={call_leg.open_interest} < {settings.min_open_interest}",
        )
    mid = call_leg.mid
    bid_ask_pct = ((call_leg.ask - call_leg.bid) / mid) * 100.0
    if bid_ask_pct > settings.max_bid_ask_pct:
        return ContractSelectionResult(
            False, None, "SKIPPED_LIQUIDITY",
            f"Call 买卖价差过宽：{bid_ask_pct:.1f}% > {settings.max_bid_ask_pct:.1f}%",
        )
    max_risk_contract = round(mid * call_leg.multiplier, 2)
    h = _plan_hash({
        "t": "long_call", "exp": call_leg.expiration,
        "l": call_leg.symbol, "mid": round(mid, 2),
    })
    plan = ContractPlan(
        strategy_type="long_call",
        expiration=call_leg.expiration,
        short_symbol=None,
        short_strike=None,
        long_symbol=call_leg.symbol,
        long_strike=call_leg.strike,
        short_bid=None,
        short_ask=None,
        long_bid=call_leg.bid,
        long_ask=call_leg.ask,
        combo_bid=call_leg.bid,
        combo_ask=call_leg.ask,
        combo_mid=round(mid, 2),
        bid_ask_pct=round(bid_ask_pct, 2),
        width_usd=0.0,
        max_risk_per_contract=max_risk_contract,
        expected_credit_or_debit=round(mid, 2),
        return_on_risk_pct=None,
        plan_hash=h,
    )
    return ContractSelectionResult(True, plan, None, "OK")


def compute_sizing(
    plan: ContractPlan,
    account_nlv: float | None,
    settings: Settings,
) -> SizingResult:
    """Compute contract quantity strictly capped at floor(risk_budget / max_risk_per_contract)."""
    if settings.risk_mode == "pct_equity":
        if account_nlv is None or account_nlv <= 0:
            return SizingResult(False, 0, 0.0, 0.0, "SKIPPED_NO_ACCOUNT_NLV", "无法获取账户净值以计算百分比风险预算。")
        budget = round(account_nlv * (settings.risk_pct_equity / 100.0), 2)
    else:
        budget = round(settings.risk_fixed_usd, 2)

    if plan.max_risk_per_contract <= 0:
        return SizingResult(False, 0, budget, 0.0, "SKIPPED_BAD_RISK", "单手最大风险无效。")
    raw_qty = math.floor(budget / plan.max_risk_per_contract)
    qty = min(settings.max_contracts, raw_qty)
    if qty < 1:
        return SizingResult(
            False, 0, budget, 0.0, "SKIPPED_BUDGET_TOO_SMALL",
            f"预算 ${budget:.2f} 不足以开 1 手（单手最大风险 ${plan.max_risk_per_contract:.2f}），按纪律跳过。",
        )
    actual_risk = round(qty * plan.max_risk_per_contract, 2)
    return SizingResult(True, qty, budget, actual_risk, None, "OK")


def evaluate_exit(
    *,
    strategy_type: str,
    entry_price: float,
    contracts: int,
    actual_max_risk_usd: float,
    current_mark: float,
    long_bid: float | None,
    now_et: datetime,
    exit_dt_et: datetime | None,
    session_close_et: datetime | None,
    settings: Settings,
) -> ExitDecision:
    """Evaluate profit-take, optional stop-loss, and scheduled forced close."""
    dt = now_et.astimezone(ET)
    if strategy_type == "bull_put_spread":
        # entry_price = net credit received per share; current_mark = mid buyback cost per share
        pnl_per_share = entry_price - current_mark
        pnl_usd = round(pnl_per_share * 100.0 * contracts, 2)
        pnl_r = round(pnl_usd / actual_max_risk_usd, 4) if actual_max_risk_usd > 0 else 0.0
        captured_pct = round((pnl_per_share / entry_price) * 100.0, 2) if entry_price > 0 else 0.0

        # Check scheduled forced close first (highest priority)
        if exit_dt_et is not None and dt >= exit_dt_et:
            near_close = (
                session_close_et is not None
                and dt >= (session_close_et - timedelta(minutes=10))
            )
            single_leg = bool((long_bid is not None and long_bid <= 0.0) or near_close)
            return ExitDecision(
                should_exit=True,
                reason="FORCED_CLOSE",
                forced=True,
                use_single_leg_fallback=single_leg,
                current_mark=current_mark,
                current_pnl_usd=pnl_usd,
                current_pnl_r=pnl_r,
                profit_captured_pct=captured_pct,
                detail="到达预定尾盘强平时间（防 Pin Risk）。",
            )

        # Profit take (Mid/Mark)
        hit_pct = settings.profit_take_pct > 0 and captured_pct >= settings.profit_take_pct
        hit_res = settings.profit_take_residual_usd > 0 and current_mark <= settings.profit_take_residual_usd
        if hit_pct or hit_res:
            single_leg = bool(long_bid is not None and long_bid <= 0.0)
            return ExitDecision(
                should_exit=True,
                reason="PROFIT_TAKE",
                forced=False,
                use_single_leg_fallback=single_leg,
                current_mark=current_mark,
                current_pnl_usd=pnl_usd,
                current_pnl_r=pnl_r,
                profit_captured_pct=captured_pct,
                detail=f"触发提前止盈（已收 {captured_pct:.1f}%，当前残值 ${current_mark:.2f}）。",
            )

        # Optional stop loss (actual position 1R)
        if settings.stop_loss_r > 0 and pnl_r <= -settings.stop_loss_r:
            return ExitDecision(
                should_exit=True,
                reason="STOP_LOSS",
                forced=False,
                use_single_leg_fallback=False,
                current_mark=current_mark,
                current_pnl_usd=pnl_usd,
                current_pnl_r=pnl_r,
                profit_captured_pct=captured_pct,
                detail=f"触发止损线（当前 {pnl_r:+.2f}R ≤ -{settings.stop_loss_r:.2f}R）。",
            )

        return ExitDecision(
            should_exit=False,
            reason=None,
            forced=False,
            use_single_leg_fallback=False,
            current_mark=current_mark,
            current_pnl_usd=pnl_usd,
            current_pnl_r=pnl_r,
            profit_captured_pct=captured_pct,
            detail="持有监控中。",
        )

    # Long Call exit logic
    pnl_per_share = current_mark - entry_price
    pnl_usd = round(pnl_per_share * 100.0 * contracts, 2)
    pnl_r = round(pnl_usd / actual_max_risk_usd, 4) if actual_max_risk_usd > 0 else 0.0

    if exit_dt_et is not None and dt >= exit_dt_et:
        return ExitDecision(
            should_exit=True,
            reason="FORCED_CLOSE",
            forced=True,
            use_single_leg_fallback=False,
            current_mark=current_mark,
            current_pnl_usd=pnl_usd,
            current_pnl_r=pnl_r,
            profit_captured_pct=None,
            detail="到达周四尾盘强平时间。",
        )
    if settings.stop_loss_r > 0 and pnl_r <= -settings.stop_loss_r:
        return ExitDecision(
            should_exit=True,
            reason="STOP_LOSS",
            forced=False,
            use_single_leg_fallback=False,
            current_mark=current_mark,
            current_pnl_usd=pnl_usd,
            current_pnl_r=pnl_r,
            profit_captured_pct=None,
            detail=f"触发 Call 止损线（{pnl_r:+.2f}R）。",
        )
    return ExitDecision(
        should_exit=False,
        reason=None,
        forced=False,
        use_single_leg_fallback=False,
        current_mark=current_mark,
        current_pnl_usd=pnl_usd,
        current_pnl_r=pnl_r,
        profit_captured_pct=None,
        detail="持有监控中。",
    )


# ── Local 5Y Daily Black-Scholes Backtest (shares exact signal & 1R definitions) ──

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, t_years: float, sigma: float, opt: str, r: float = 0.045) -> float:
    if t_years <= 1e-9:
        return max(0.0, spot - strike) if opt == "c" else max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * math.sqrt(t_years))
    d2 = d1 - sigma * math.sqrt(t_years)
    if opt == "c":
        return spot * _norm_cdf(d1) - strike * math.exp(-r * t_years) * _norm_cdf(d2)
    return strike * math.exp(-r * t_years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def bs_abs_delta(spot: float, strike: float, t_years: float, sigma: float, opt: str, r: float = 0.045) -> float:
    if t_years <= 1e-9:
        if opt == "c":
            return 1.0 if spot > strike else 0.0
        return 1.0 if strike > spot else 0.0
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * math.sqrt(t_years))
    return _norm_cdf(d1) if opt == "c" else abs(_norm_cdf(d1) - 1.0)


def _strike_for_abs_delta(spot: float, t_years: float, sigma: float, opt: str, target_delta: float) -> int:
    lo = max(1, int(spot * 0.72))
    hi = max(lo + 1, int(spot * 1.15))
    return min(range(lo, hi + 1), key=lambda k: abs(bs_abs_delta(spot, float(k), t_years, sigma, opt) - target_delta))


def discover_uso_csv(market_data_dir: Path | None = None) -> Path | None:
    """Find the longest USO daily CSV archive in ``~/market-data/bars/``."""
    base = (market_data_dir or (Path.home() / "market-data")) / "bars"
    if not base.exists():
        return None
    candidates = sorted(base.glob("USO_daily1_*.csv"), key=lambda p: p.stat().st_size, reverse=True)
    return candidates[0] if candidates else None


def load_daily_bars_csv(path: Path) -> list[DailyBar]:
    bars: list[DailyBar] = []
    with path.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            bars.append(DailyBar(
                date=row["date"],
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=int(float(row.get("volume") or 0)),
            ))
    bars.sort(key=lambda b: b.date)
    return bars


@dataclass(frozen=True)
class BacktestWindowStats:
    label: str
    trades: int
    wins: int
    win_rate_pct: float
    total_r: float
    max_drawdown_r: float
    profit_factor: float
    worst_trade_r: float


@dataclass(frozen=True)
class BacktestReport:
    csv_path: str
    date_range: str
    iv_hv_multiplier: float
    hold_spread_to_expiry: bool
    strategy_type: str
    windows: list[BacktestWindowStats]
    equity_curve: list[tuple[str, float]]  # (date, cumulative R)
    kelly_summary: dict | None = None


KELLY_CONSERVATIVE_BASE: float = 0.342  # /MCL TP=0.50R ex-2026 empirical full Kelly (34.2%)


def _empirical_full_kelly(vals: Sequence[float]) -> float:
    """Numerically maximize E[ln(1 + f * R_i)] over empirical trade returns in R units."""
    if not vals:
        return 0.0
    ev = sum(vals) / len(vals)
    if ev <= 0:
        return 0.0
    worst = min(vals)
    max_f = min(0.95, 0.95 / abs(worst)) if worst < 0 else 0.95
    best_f = 0.0
    best_g = 0.0
    n = len(vals)
    steps = 400
    for s in range(1, steps + 1):
        f = max_f * s / steps
        g = sum(math.log(1.0 + f * r) for r in vals) / n
        if g > best_g:
            best_g = g
            best_f = f
    return round(best_f, 4)


def compute_empirical_kelly(trade_r: Sequence[tuple[str, float]]) -> dict:
    """Compute empirical Full Kelly (all & ex-2026 conservative) and max losing streak stats."""
    vals_all = [r for _, r in trade_r]
    vals_ex26 = [r for d, r in trade_r if not d.startswith("2026-")]
    f_all = _empirical_full_kelly(vals_all)
    f_cons = _empirical_full_kelly(vals_ex26) if len(vals_ex26) >= 20 else f_all

    max_streak = 0
    cur_streak = 0
    cur_r = 0.0
    worst_streak_r = 0.0
    for _, r in trade_r:
        if r < 0:
            cur_streak += 1
            cur_r += r
            if cur_streak > max_streak:
                max_streak = cur_streak
            if cur_r < worst_streak_r:
                worst_streak_r = cur_r
        else:
            cur_streak = 0
            cur_r = 0.0
    return {
        "full_kelly_all_pct": round(f_all * 100.0, 1),
        "full_kelly_conservative_pct": round(f_cons * 100.0, 1),
        "max_consecutive_losses": max_streak,
        "worst_streak_r": round(worst_streak_r, 2),
    }


def compute_kelly_tiers(
    *,
    account_equity: float,
    risk_per_contract_usd: float,
    atr_pct: float = 3.81,
    base_full_kelly: float = KELLY_CONSERVATIVE_BASE,
) -> list[dict]:
    """Compute conservative Kelly position tiers anchored to ex-2026 Full Kelly (default 34.2%)."""
    eq = max(0.0, float(account_equity))
    rpc = max(1.0, float(risk_per_contract_usd))
    atr_frac = max(0.005, float(atr_pct) / 100.0)
    k_base = max(0.01, min(0.95, float(base_full_kelly)))
    scale = k_base / KELLY_CONSERVATIVE_BASE

    specs = [
        ("conservative", "稳健档", "1/16 凯利", k_base / 16.0, True, "半仓名义风险 · 回撤极小最省心", 5.2, 5.6, 7.8, 6.0),
        ("recommended", "推荐档", "1/8 凯利", k_base / 8.0, True, "约 1.1× 近无杠杆 · 风险收益最均衡", 10.4, 11.0, 15.9, 11.7),
        ("aggressive", "进取档", "1/4 凯利", k_base / 4.0, True, "约 2.2× 杠杆 · 收益高但需扛 ~21% 回撤", 20.5, 21.2, 32.9, 22.6),
        ("half_kelly", "激进参考", "半凯利 (1/2)", k_base / 2.0, False, "不建议实战 · 常态回撤近 40%", 38.4, 39.2, 68.8, 41.6),
        ("full_kelly", "理论上限", "保守全凯利 (1×)", k_base, False, "严禁满仓 · 遇隔夜大跳空可能穿仓", 55.8, 66.5, 135.2, 69.7),
    ]
    rows: list[dict] = []
    for key, label, frac_label, f, actionable, note, n_cagr, n_dd, y5_cagr, y5_dd in specs:
        budget = round(eq * f, 2)
        contracts = math.floor(budget / rpc) if eq > 0 else 0
        lev = round(f / atr_frac, 2)
        # Historical worst 3-loss streak (-0.43R, -1.02R, -0.63R) compound impact
        s3 = (1.0 - max(0.0, 1.0 - 0.43 * f) * max(0.0, 1.0 - 1.02 * f) * max(0.0, 1.0 - 0.63 * f)) * 100.0
        rows.append({
            "key": key,
            "label": label,
            "frac_label": frac_label,
            "f_pct": round(f * 100.0, 2),
            "notional_leverage": lev,
            "budget_usd": budget,
            "contracts": contracts,
            "actual_risk_usd": round(contracts * rpc, 2),
            "actionable": actionable,
            "note": note,
            "est_normal_cagr_pct": round(n_cagr * scale, 1),
            "est_normal_dd_pct": round(min(99.0, n_dd * scale), 1),
            "est_5y_cagr_pct": round(y5_cagr * scale, 1),
            "est_5y_dd_pct": round(min(99.0, y5_dd * scale), 1),
            "est_3loss_dd_pct": round(s3, 1),
        })
    return rows


def _summarize_r(label: str, items: list[tuple[str, float]]) -> BacktestWindowStats:
    if not items:
        return BacktestWindowStats(label, 0, 0, 0.0, 0.0, 0.0, 0.0, 0.0)
    vals = [r for _, r in items]
    n = len(vals)
    wins = sum(1 for v in vals if v > 0)
    gross_w = sum(v for v in vals if v > 0)
    gross_l = -sum(v for v in vals if v < 0)
    pf = round(gross_w / gross_l, 2) if gross_l > 0 else (99.99 if gross_w > 0 else 0.0)
    eq = pk = mdd = 0.0
    for v in vals:
        eq += v
        if eq > pk:
            pk = eq
        if pk - eq > mdd:
            mdd = pk - eq
    return BacktestWindowStats(
        label=label,
        trades=n,
        wins=wins,
        win_rate_pct=round(wins / n * 100.0, 1),
        total_r=round(eq, 2),
        max_drawdown_r=round(mdd, 2),
        profit_factor=pf,
        worst_trade_r=round(min(vals), 3),
    )


def run_backtest(
    bars: Sequence[DailyBar],
    settings: Settings,
    *,
    iv_hv_multiplier: float = 1.10,
    hold_spread_to_expiry: bool = True,
    csv_path: str = "",
) -> BacktestReport:
    """Run daily-bar Black-Scholes approximate backtest with identical signal & 1R rules."""
    if len(bars) < 25:
        raise ValueError("历史日线不足 25 根，无法回测。")
    rets: list[float | None] = [None]
    for i in range(1, len(bars)):
        rets.append((bars[i].close - bars[i - 1].close) / bars[i - 1].close)
    ivs: list[float] = []
    for i in range(len(bars)):
        if i >= 20:
            win = [rets[j] for j in range(i - 19, i + 1) if rets[j] is not None]
            m = sum(win) / len(win)
            sd = math.sqrt(sum((x - m) ** 2 for x in win) / max(1, len(win) - 1))
            iv = max(0.20, min(0.95, sd * math.sqrt(252.0) * iv_hv_multiplier))
        else:
            iv = 0.40
        ivs.append(iv)

    slip = 0.0004
    trade_r: list[tuple[str, float]] = []
    by_date = {b.date: idx for idx, b in enumerate(bars)}

    for i in range(5, len(bars)):
        d_thu = date.fromisoformat(bars[i].date)
        if d_thu.weekday() != 3:
            continue
        sched = week_schedule(d_thu, settings)
        if sched.skip_reason is not None:
            continue
        wed_idx = by_date.get(sched.wed_date.isoformat())
        if wed_idx is None:
            continue
        sig = evaluate_signal(bars[: wed_idx + 1], bars[wed_idx].close, sched.prev_fri_date, settings)
        if not sig.triggered:
            continue

        s0 = bars[wed_idx].close
        s_thu = bars[i].close
        iv = ivs[wed_idx]

        if settings.strategy_type == "bull_put_spread":
            dte_open = 2.0 / 252.0 if settings.expiry_choice == "this_friday" else 7.0 / 252.0
            if settings.strike_mode == "delta":
                short_k = _strike_for_abs_delta(s0, dte_open, iv, "p", settings.short_target_delta)
                raw_long_k = _strike_for_abs_delta(s0, dte_open, iv, "p", settings.long_target_delta)
            else:
                short_k = round(s0 * (1.0 + settings.short_offset_pct / 100.0))
                raw_long_k = round(s0 * (1.0 + settings.long_offset_pct / 100.0))
            width = short_k - raw_long_k
            if width < settings.min_spread_width_usd:
                long_k = short_k - int(math.ceil(settings.min_spread_width_usd))
            elif width > settings.max_spread_width_usd:
                long_k = short_k - int(math.floor(settings.max_spread_width_usd))
            else:
                long_k = raw_long_k
            if long_k >= short_k:
                continue
            cr0 = (bs_price(s0, short_k, dte_open, iv, "p") - bs_price(s0, long_k, dte_open, iv, "p")) - 1.5 * s0 * slip
            if cr0 < settings.min_credit_usd:
                continue
            max_risk = (short_k - long_k) - cr0
            if max_risk <= 0 or (cr0 / max_risk) * 100.0 < settings.min_return_on_risk_pct:
                continue
            if hold_spread_to_expiry and settings.expiry_choice == "this_friday":
                fri_idx = by_date.get(sched.fri_date.isoformat())
                if fri_idx is None:
                    continue
                s_fri = bars[fri_idx].close
                intr = max(0.0, short_k - s_fri) - max(0.0, long_k - s_fri)
                pnl_r = (cr0 - intr) / max_risk
                trade_r.append((bars[fri_idx].date, pnl_r))
            else:
                dte_close = max(0.0, dte_open - 1.0 / 252.0)
                b1 = (bs_price(s_thu, short_k, dte_close, iv, "p") - bs_price(s_thu, long_k, dte_close, iv, "p")) + 1.5 * s_thu * slip
                pnl_r = (cr0 - b1) / max_risk
                trade_r.append((bars[i].date, pnl_r))
        else:
            dte_open = 7.0 / 252.0 if settings.expiry_choice == "next_friday" else 2.0 / 252.0
            if settings.strike_mode == "delta":
                k = _strike_for_abs_delta(s0, dte_open, iv, "c", settings.call_target_delta)
            else:
                k = round(s0 * (1.0 + settings.call_offset_pct / 100.0))
            c0 = bs_price(s0, k, dte_open, iv, "c") + s0 * slip
            if c0 <= 0.05:
                continue
            c1 = bs_price(s_thu, k, max(0.0, dte_open - 1.0 / 252.0), iv, "c") - s_thu * slip
            pnl_r = (c1 - c0) / c0
            trade_r.append((bars[i].date, pnl_r))

    end_d = date.fromisoformat(bars[-1].date)
    two_yr_cutoff = (end_d - timedelta(days=730)).isoformat()
    windows = [
        _summarize_r("全区间", trade_r),
        _summarize_r("近 2 年", [(d, r) for d, r in trade_r if d >= two_yr_cutoff]),
        _summarize_r("2025（逆风年）", [(d, r) for d, r in trade_r if d.startswith("2025-")]),
        _summarize_r("2026（顺风年）", [(d, r) for d, r in trade_r if d.startswith("2026-")]),
    ]
    curve: list[tuple[str, float]] = []
    acc = 0.0
    for d, r in trade_r:
        acc += r
        curve.append((d, round(acc, 4)))

    return BacktestReport(
        csv_path=csv_path,
        date_range=f"{bars[0].date} ~ {bars[-1].date}",
        iv_hv_multiplier=iv_hv_multiplier,
        hold_spread_to_expiry=hold_spread_to_expiry,
        strategy_type=settings.strategy_type,
        windows=windows,
        equity_curve=curve,
        kelly_summary=compute_empirical_kelly(trade_r),
    )


# ── Strategy 2: Crude Oil Futures (/MCL or /CL) Pure Engine & 5Y Backtest ──

FUTURES_MULTIPLIERS: dict[str, float] = {
    "/MCL": 100.0,
    "/CL": 1000.0,
}


@dataclass(frozen=True)
class FuturesPlan:
    symbol: str                  # "/MCL" or "/CL"
    contract_symbol: str         # resolved front-month e.g. "/MCLF27" or "MCLF7"
    multiplier: float            # 100.0 for /MCL, 1000.0 for /CL
    entry_price: float
    atr14_usd: float
    atr14_pct: float
    stop_mode: str               # atr | pct | none
    stop_price: float | None
    stop_distance_usd: float     # per-barrel distance used for 1R risk sizing
    take_profit_price: float | None
    max_risk_per_contract: float
    plan_hash: str

    def to_dict(self) -> dict:
        return asdict(self)


def compute_atr14(bars: Sequence[DailyBar]) -> tuple[float, float]:
    """Return (atr14_usd, atr14_pct) computed strictly from completed daily bars."""
    if not bars:
        raise ValueError("缺少期货日线数据，无法计算 ATR(14)。")
    trs: list[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b.high - b.low)
        else:
            pc = bars[i - 1].close
            trs.append(max(b.high - b.low, abs(b.high - pc), abs(b.low - pc)))
    window = trs[-14:] if len(trs) >= 14 else trs
    atr_usd = round(sum(window) / len(window), 4)
    ref_close = bars[-1].close
    atr_pct = round((atr_usd / ref_close) * 100.0, 4) if ref_close > 0 else 0.0
    return atr_usd, atr_pct


def build_futures_plan(
    *,
    bars: Sequence[DailyBar],
    live_price: float,
    contract_symbol: str,
    prev_fri_date: date,
    settings: Settings,
) -> tuple[SignalDecision, FuturesPlan, SizingResult]:
    """Evaluate Strategy 2 signal, ATR/Pct stop, and 1R futures contract sizing."""
    sig_settings = Settings(require_wed_below_prev_fri=settings.s2_require_wed_below_prev_fri)
    sig = evaluate_signal(bars, live_price, prev_fri_date, sig_settings)
    atr_usd, atr_pct = compute_atr14(bars)
    mult = FUTURES_MULTIPLIERS.get(settings.s2_symbol, 100.0)

    if settings.s2_stop_mode == "atr":
        stop_dist = max(0.05, round(atr_usd * settings.s2_stop_atr_mult, 2))
        stop_px = round(live_price - stop_dist, 2)
    elif settings.s2_stop_mode == "pct":
        stop_dist = max(0.05, round(live_price * (settings.s2_stop_pct / 100.0), 2))
        stop_px = round(live_price - stop_dist, 2)
    else:
        # "none": pure time exit; still size using 1.0*ATR14 as conservative 1R risk unit
        stop_dist = max(0.05, round(atr_usd, 2))
        stop_px = None

    tp_px = (
        round(live_price + stop_dist * settings.s2_take_profit_r, 2)
        if settings.s2_take_profit_r > 0 else None
    )
    risk_per_contract = round(stop_dist * mult, 2)
    h = _plan_hash({
        "t": "futures_long", "sym": settings.s2_symbol, "c": contract_symbol,
        "px": round(live_price, 2), "sl": stop_px,
    })
    plan = FuturesPlan(
        symbol=settings.s2_symbol,
        contract_symbol=contract_symbol or settings.s2_symbol,
        multiplier=mult,
        entry_price=round(live_price, 2),
        atr14_usd=round(atr_usd, 2),
        atr14_pct=round(atr_pct, 2),
        stop_mode=settings.s2_stop_mode,
        stop_price=stop_px,
        stop_distance_usd=stop_dist,
        take_profit_price=tp_px,
        max_risk_per_contract=risk_per_contract,
        plan_hash=h,
    )

    budget = round(settings.s2_risk_fixed_usd, 2)
    raw_qty = math.floor(budget / risk_per_contract) if risk_per_contract > 0 else 0
    qty = min(settings.s2_max_contracts, raw_qty)
    if qty < 1:
        sizing = SizingResult(
            False, 0, budget, 0.0, "SKIPPED_BUDGET_TOO_SMALL",
            f"策略 2 预算 ${budget:.2f} 不足以开 1 手 {settings.s2_symbol}（单手 1R 风险 ${risk_per_contract:.2f}）。",
        )
    else:
        sizing = SizingResult(True, qty, budget, round(qty * risk_per_contract, 2), None, "OK")
    return sig, plan, sizing


def evaluate_futures_exit(
    *,
    entry_price: float,
    stop_price: float | None,
    take_profit_price: float | None,
    contracts: int,
    multiplier: float,
    actual_max_risk_usd: float,
    current_price: float,
    now_et: datetime,
    exit_dt_et: datetime | None,
) -> ExitDecision:
    """Evaluate Strategy 2 futures exit: scheduled close, protective stop, or optional take-profit."""
    dt = now_et.astimezone(ET)
    pnl_usd = round((current_price - entry_price) * multiplier * contracts, 2)
    pnl_r = round(pnl_usd / actual_max_risk_usd, 4) if actual_max_risk_usd > 0 else 0.0

    if exit_dt_et is not None and dt >= exit_dt_et:
        return ExitDecision(
            should_exit=True, reason="FORCED_CLOSE", forced=True,
            use_single_leg_fallback=False, current_mark=current_price,
            current_pnl_usd=pnl_usd, current_pnl_r=pnl_r,
            profit_captured_pct=None, detail="到达期货预定收盘平仓时间。",
        )
    if stop_price is not None and current_price <= stop_price:
        return ExitDecision(
            should_exit=True, reason="STOP_LOSS", forced=True,
            use_single_leg_fallback=False, current_mark=current_price,
            current_pnl_usd=pnl_usd, current_pnl_r=pnl_r,
            profit_captured_pct=None, detail=f"触及保护止损价 ${stop_price:.2f}。",
        )
    if take_profit_price is not None and current_price >= take_profit_price:
        return ExitDecision(
            should_exit=True, reason="PROFIT_TAKE", forced=False,
            use_single_leg_fallback=False, current_mark=current_price,
            current_pnl_usd=pnl_usd, current_pnl_r=pnl_r,
            profit_captured_pct=None, detail=f"触及止盈目标价 ${take_profit_price:.2f}。",
        )
    return ExitDecision(
        should_exit=False, reason=None, forced=False,
        use_single_leg_fallback=False, current_mark=current_price,
        current_pnl_usd=pnl_usd, current_pnl_r=pnl_r,
        profit_captured_pct=None, detail="期货持仓监控中。",
    )


def discover_futures_csv(symbol: str = "/MCL", market_data_dir: Path | None = None) -> Path | None:
    """Find the longest daily CSV archive for ``/MCL`` or ``/CL`` in ``~/market-data/bars/``."""
    base = (market_data_dir or (Path.home() / "market-data")) / "bars"
    if not base.exists():
        return None
    root = str(symbol or "/MCL").strip().upper().lstrip("/")
    patterns = [f"{root}_daily1_*.csv"]
    if root != "CL":
        patterns.append("CL_daily1_*.csv")
    for pat in patterns:
        candidates = sorted(base.glob(pat), key=lambda p: p.stat().st_size, reverse=True)
        if candidates:
            return candidates[0]
    return None


def discover_cl_csv(market_data_dir: Path | None = None) -> Path | None:
    """Find the longest CL daily CSV archive in ``~/market-data/bars/``."""
    return discover_futures_csv("/CL", market_data_dir=market_data_dir)


def run_futures_backtest(
    bars: Sequence[DailyBar],
    settings: Settings,
    *,
    csv_path: str = "",
) -> BacktestReport:
    """Run 5Y daily-bar backtest for Strategy 2 (Crude Oil Futures /MCL or /CL)."""
    if len(bars) < 20:
        raise ValueError("原油期货日线不足 20 根，无法回测。")
    slip_pct = 0.05  # conservative 4 ticks round-trip
    by_date = {b.date: idx for idx, b in enumerate(bars)}
    sig_settings = Settings(require_wed_below_prev_fri=settings.s2_require_wed_below_prev_fri)
    trade_r: list[tuple[str, float]] = []

    for i in range(15, len(bars)):
        d_thu = date.fromisoformat(bars[i].date)
        if d_thu.weekday() != 3:
            continue
        iy, iw = d_thu.isocalendar()[:2]
        wk_pre = [
            j for j in range(max(0, i - 4), i)
            if date.fromisoformat(bars[j].date).isocalendar()[:2] == (iy, iw)
            and date.fromisoformat(bars[j].date).weekday() < 3
        ]
        if not wk_pre or wk_pre[0] == 0:
            continue
        wed_idx = wk_pre[-1]
        if date.fromisoformat(bars[wed_idx].date).weekday() != 2:
            continue
        prev_fri_d = date.fromisoformat(bars[wk_pre[0] - 1].date)
        sig = evaluate_signal(bars[: wed_idx + 1], bars[wed_idx].close, prev_fri_d, sig_settings)
        if not sig.triggered:
            continue

        atr_usd, _ = compute_atr14(bars[: wed_idx + 1])
        thu = bars[i]
        entry_px = thu.open
        if settings.s2_stop_mode == "atr":
            stop_dist = max(0.05, atr_usd * settings.s2_stop_atr_mult)
            stop_px = entry_px - stop_dist
        elif settings.s2_stop_mode == "pct":
            stop_dist = max(0.05, entry_px * (settings.s2_stop_pct / 100.0))
            stop_px = entry_px - stop_dist
        else:
            stop_dist = max(0.05, atr_usd)
            stop_px = None

        tp_px = (entry_px + stop_dist * settings.s2_take_profit_r) if settings.s2_take_profit_r > 0 else None
        risk_pct = (stop_dist / entry_px) * 100.0

        # Evaluate Thursday (and optionally Friday)
        exit_bar = thu
        stopped = False
        took_tp = False
        if stop_px is not None and thu.low <= stop_px:
            stopped = True
        elif tp_px is not None and thu.high >= tp_px:
            took_tp = True
        elif settings.s2_exit_timing == "fri_close":
            fri_idx = by_date.get((d_thu + timedelta(days=1)).isoformat())
            if fri_idx is not None:
                fri = bars[fri_idx]
                exit_bar = fri
                if stop_px is not None and fri.low <= stop_px:
                    stopped = True
                elif tp_px is not None and fri.high >= tp_px:
                    took_tp = True

        if stopped:
            ret_pct = -risk_pct - slip_pct
        elif took_tp:
            ret_pct = risk_pct * settings.s2_take_profit_r - slip_pct
        else:
            ret_pct = ((exit_bar.close - entry_px) / entry_px) * 100.0 - slip_pct
        trade_r.append((exit_bar.date, ret_pct / risk_pct))

    end_d = date.fromisoformat(bars[-1].date)
    two_yr_cutoff = (end_d - timedelta(days=730)).isoformat()
    windows = [
        _summarize_r("全区间", trade_r),
        _summarize_r("近 2 年", [(d, r) for d, r in trade_r if d >= two_yr_cutoff]),
        _summarize_r("2025（逆风年）", [(d, r) for d, r in trade_r if d.startswith("2025-")]),
        _summarize_r("2026（顺风年）", [(d, r) for d, r in trade_r if d.startswith("2026-")]),
    ]
    curve: list[tuple[str, float]] = []
    acc = 0.0
    for d, r in trade_r:
        acc += r
        curve.append((d, round(acc, 4)))

    return BacktestReport(
        csv_path=csv_path,
        date_range=f"{bars[0].date} ~ {bars[-1].date}",
        iv_hv_multiplier=1.0,
        hold_spread_to_expiry=(settings.s2_exit_timing == "fri_close"),
        strategy_type=f"futures_{settings.s2_symbol}_{settings.s2_stop_mode}",
        windows=windows,
        equity_curve=curve,
        kelly_summary=compute_empirical_kelly(trade_r),
    )
