"""Configuration models, validation, and atomic persistence for uso-strategy."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
import os
from pathlib import Path
import secrets
import tempfile

MODES = ("DRY_RUN", "PAPER", "LIVE")
STRATEGY_TYPES = ("bull_put_spread", "long_call")
EXPIRY_CHOICES = ("this_friday", "next_friday")
STRIKE_MODES = ("pct_offset", "delta")
RISK_MODES = ("fixed_usd", "pct_equity")
FUTURES_SYMBOLS = ("/MCL", "/CL")
FUTURES_ENTRY_TIMINGS = ("wed_globex", "thu_open", "wed_close")
FUTURES_EXIT_TIMINGS = ("thu_close", "fri_close")
FUTURES_STOP_MODES = ("atr", "pct", "none")
FUTURES_ORDER_TYPES = ("Limit", "Market")


def config_dir() -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    path = root / "uso-strategy"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def data_dir() -> Path:
    root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    path = root / "uso-strategy"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class DaemonConfig:
    host: str = "127.0.0.1"
    port: int = 8795
    token: str = ""
    gateway_url: str = "http://127.0.0.1:8791"

    @staticmethod
    def path() -> Path:
        return config_dir() / "daemon.json"

    @classmethod
    def load_or_create(cls, path: Path | None = None) -> "DaemonConfig":
        target = Path(path) if path else cls.path()
        cfg = cls()
        loaded = False
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg.host = str(raw.get("host") or cfg.host).strip()
                    cfg.port = int(raw.get("port") or cfg.port)
                    cfg.token = str(raw.get("token") or "").strip()
                    cfg.gateway_url = str(raw.get("gateway_url") or cfg.gateway_url).strip().rstrip("/")
                    loaded = True
            except (OSError, ValueError, TypeError):
                pass
        if not cfg.host.startswith("127.0.0.1") and cfg.host != "localhost":
            cfg.host = "127.0.0.1"
        if not (1024 <= cfg.port <= 65535):
            cfg.port = 8795
        if not cfg.token:
            cfg.token = secrets.token_hex(24)
            loaded = False
        if not loaded:
            _atomic_write_json(target, asdict(cfg))
        return cfg

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass
class Settings:
    # 运行与安全（公共）
    mode: str = "DRY_RUN"
    paused: bool = False
    account_hash: str = ""
    max_consecutive_losses: int = 3
    desktop_notifications: bool = True

    # 策略 1：USO 期权开关与信号
    s1_enabled: bool = True
    require_wed_below_prev_fri: bool = True
    eval_minutes_before_close: int = 15
    skip_friday_holiday_spread: bool = True

    # 策略与选腿
    strategy_type: str = "bull_put_spread"
    expiry_choice: str = "this_friday"
    strike_mode: str = "delta"
    short_offset_pct: float = -1.0
    long_offset_pct: float = -4.0
    call_offset_pct: float = 0.0
    short_target_delta: float = 0.35
    long_target_delta: float = 0.15
    call_target_delta: float = 0.50
    min_spread_width_usd: float = 2.0
    max_spread_width_usd: float = 10.0

    # 流动性与质量过滤
    max_bid_ask_pct: float = 20.0
    min_open_interest: int = 100
    min_credit_usd: float = 0.20
    min_return_on_risk_pct: float = 10.0

    # 仓位（1R 体系）
    risk_mode: str = "fixed_usd"
    risk_fixed_usd: float = 500.0
    risk_pct_equity: float = 1.0
    max_contracts: int = 10

    # 挂单与离场
    initial_price_offset: float = 0.0
    chase_interval_sec: int = 15
    chase_step_usd: float = 0.01
    entry_max_chase_usd: float = 0.05
    entry_timeout_sec: int = 180
    profit_take_pct: float = 85.0
    profit_take_residual_usd: float = 0.08
    stop_loss_r: float = 0.0
    spread_exit_minutes_before_close: int = 25
    call_exit_minutes_before_close: int = 15
    exit_max_chase_usd: float = 0.15
    monitor_interval_sec: int = 30

    # 策略 2：原油期货多头（/MCL 或 /CL，经 Tradovate 执行）
    s2_enabled: bool = False
    s2_symbol: str = "/MCL"
    s2_require_wed_below_prev_fri: bool = True
    s2_entry_timing: str = "wed_globex"        # wed_globex (18:05 ET, 日内保证金) | thu_open (09:30 ET) | wed_close (15:55 ET, 需隔夜保证金)
    s2_exit_timing: str = "thu_close"          # thu_close (16:40 ET) | fri_close (16:40 ET)
    s2_exit_minutes_before_1700: int = 20      # 默认 16:40 ET 收盘前平仓
    s2_stop_mode: str = "atr"                  # atr | pct | none
    s2_stop_atr_mult: float = 1.0              # 默认 -1.0 × ATR14 宽灾难止损
    s2_stop_pct: float = 2.5                   # 固定百分比止损
    s2_take_profit_r: float = 0.5              # 默认 0.5R 止盈（0=关闭，吃到收盘）
    s2_order_type: str = "Limit"               # Limit | Market
    s2_risk_fixed_usd: float = 500.0           # 策略 2 独立 1R 风险预算 ($)
    s2_max_contracts: int = 5                  # 策略 2 单笔手数硬上限
    s2_tradovate_account: str = ""             # 留空自动取网关唯一 Tradovate 账户

    @staticmethod
    def path() -> Path:
        return config_dir() / "settings.json"

    def normalize(self) -> None:
        self.mode = str(self.mode or "DRY_RUN").strip().upper()
        self.paused = bool(self.paused)
        self.account_hash = str(self.account_hash or "").strip()
        self.max_consecutive_losses = int(self.max_consecutive_losses)
        self.desktop_notifications = bool(self.desktop_notifications)

        self.s1_enabled = bool(self.s1_enabled)
        self.require_wed_below_prev_fri = bool(self.require_wed_below_prev_fri)
        self.eval_minutes_before_close = int(self.eval_minutes_before_close)
        self.skip_friday_holiday_spread = bool(self.skip_friday_holiday_spread)

        self.strategy_type = str(self.strategy_type or "bull_put_spread").strip().lower()
        self.expiry_choice = str(self.expiry_choice or "this_friday").strip().lower()
        self.strike_mode = str(self.strike_mode or "pct_offset").strip().lower()
        self.short_offset_pct = float(self.short_offset_pct)
        self.long_offset_pct = float(self.long_offset_pct)
        self.call_offset_pct = float(self.call_offset_pct)
        self.short_target_delta = float(self.short_target_delta)
        self.long_target_delta = float(self.long_target_delta)
        self.call_target_delta = float(self.call_target_delta)
        self.min_spread_width_usd = float(self.min_spread_width_usd)
        self.max_spread_width_usd = float(self.max_spread_width_usd)

        self.max_bid_ask_pct = float(self.max_bid_ask_pct)
        self.min_open_interest = int(self.min_open_interest)
        self.min_credit_usd = float(self.min_credit_usd)
        self.min_return_on_risk_pct = float(self.min_return_on_risk_pct)

        self.risk_mode = str(self.risk_mode or "fixed_usd").strip().lower()
        self.risk_fixed_usd = float(self.risk_fixed_usd)
        self.risk_pct_equity = float(self.risk_pct_equity)
        self.max_contracts = int(self.max_contracts)

        self.initial_price_offset = float(self.initial_price_offset)
        self.chase_interval_sec = int(self.chase_interval_sec)
        self.chase_step_usd = float(self.chase_step_usd)
        self.entry_max_chase_usd = float(self.entry_max_chase_usd)
        self.entry_timeout_sec = int(self.entry_timeout_sec)
        self.profit_take_pct = float(self.profit_take_pct)
        self.profit_take_residual_usd = float(self.profit_take_residual_usd)
        self.stop_loss_r = float(self.stop_loss_r)
        self.spread_exit_minutes_before_close = int(self.spread_exit_minutes_before_close)
        self.call_exit_minutes_before_close = int(self.call_exit_minutes_before_close)
        self.exit_max_chase_usd = float(self.exit_max_chase_usd)
        self.monitor_interval_sec = int(self.monitor_interval_sec)

        self.s2_enabled = bool(self.s2_enabled)
        self.s2_symbol = str(self.s2_symbol or "/MCL").strip().upper()
        if not self.s2_symbol.startswith("/"):
            self.s2_symbol = "/" + self.s2_symbol
        self.s2_require_wed_below_prev_fri = bool(self.s2_require_wed_below_prev_fri)
        self.s2_entry_timing = str(self.s2_entry_timing or "wed_globex").strip().lower()
        self.s2_exit_timing = str(self.s2_exit_timing or "thu_close").strip().lower()
        self.s2_exit_minutes_before_1700 = int(self.s2_exit_minutes_before_1700)
        self.s2_stop_mode = str(self.s2_stop_mode or "atr").strip().lower()
        self.s2_stop_atr_mult = float(self.s2_stop_atr_mult)
        self.s2_stop_pct = float(self.s2_stop_pct)
        self.s2_take_profit_r = float(self.s2_take_profit_r)
        raw_ot = str(self.s2_order_type or "Limit").strip().upper()
        self.s2_order_type = "Market" if raw_ot == "MARKET" else "Limit"
        self.s2_risk_fixed_usd = float(self.s2_risk_fixed_usd)
        self.s2_max_contracts = int(self.s2_max_contracts)
        self.s2_tradovate_account = str(self.s2_tradovate_account or "").strip()

    def validate(self) -> None:
        self.normalize()
        if self.mode not in MODES:
            raise ValueError(f"运行模式仅支持 {' / '.join(MODES)}，收到 {self.mode!r}")
        if self.strategy_type not in STRATEGY_TYPES:
            raise ValueError(f"策略类型仅支持 {' / '.join(STRATEGY_TYPES)}")
        if self.expiry_choice not in EXPIRY_CHOICES:
            raise ValueError(f"到期选择仅支持 {' / '.join(EXPIRY_CHOICES)}")
        if self.strike_mode not in STRIKE_MODES:
            raise ValueError(f"选腿模式仅支持 {' / '.join(STRIKE_MODES)}")
        if self.risk_mode not in RISK_MODES:
            raise ValueError(f"风险预算模式仅支持 {' / '.join(RISK_MODES)}")
        if self.max_consecutive_losses < 0 or self.max_consecutive_losses > 50:
            raise ValueError("连亏熔断次数须在 0–50 之间。")
        if not (5 <= self.eval_minutes_before_close <= 180):
            raise ValueError("评估提前分钟数须在 5–180 之间。")
        if self.long_offset_pct >= self.short_offset_pct:
            raise ValueError("保护长腿偏移（long_offset_pct）必须低于空头短腿偏移（short_offset_pct）。")
        if not (-25.0 <= self.long_offset_pct < self.short_offset_pct <= 5.0):
            raise ValueError("偏移百分比超出合理范围（-25% ~ +5%）。")
        if not (-10.0 <= self.call_offset_pct <= 10.0):
            raise ValueError("Call 偏移百分比须在 -10% ~ +10% 之间。")
        if not (0.02 <= self.long_target_delta < self.short_target_delta <= 0.70):
            raise ValueError("目标 Delta 须满足 0.02 ≤ 长腿 < 短腿 ≤ 0.70。")
        if not (0.10 <= self.call_target_delta <= 0.85):
            raise ValueError("Call 目标 Delta 须在 0.10–0.85 之间。")
        if not (0.5 <= self.min_spread_width_usd <= self.max_spread_width_usd <= 50.0):
            raise ValueError("价差宽度上下限无效（0.5 ≤ min ≤ max ≤ 50）。")
        if not (1.0 <= self.max_bid_ask_pct <= 100.0):
            raise ValueError("最大买卖价差比例须在 1%–100% 之间。")
        if self.min_open_interest < 0:
            raise ValueError("最小未平仓量不能为负。")
        if self.min_credit_usd < 0.01 or self.min_credit_usd > 20.0:
            raise ValueError("最小权利金须在 $0.01–$20.00 之间。")
        if not (0.0 <= self.min_return_on_risk_pct <= 100.0):
            raise ValueError("最小回报风险比须在 0%–100% 之间。")
        if self.risk_fixed_usd < 50.0 or self.risk_fixed_usd > 500_000.0:
            raise ValueError("固定风险预算须在 $50–$500,000 之间。")
        if not (0.1 <= self.risk_pct_equity <= 25.0):
            raise ValueError("净值风险比例须在 0.1%–25% 之间。")
        if not (1 <= self.max_contracts <= 200):
            raise ValueError("单笔手数上限须在 1–200 之间。")
        if not (-0.20 <= self.initial_price_offset <= 0.20):
            raise ValueError("初始挂单偏移须在 -$0.20 ~ +$0.20 之间。")
        if not (5 <= self.chase_interval_sec <= 120):
            raise ValueError("追价间隔须在 5–120 秒之间。")
        if not (0.01 <= self.chase_step_usd <= 0.25):
            raise ValueError("追价步长须在 $0.01–$0.25 之间。")
        if not (0.0 <= self.entry_max_chase_usd <= 1.0):
            raise ValueError("开仓最大追价须在 $0.00–$1.00 之间。")
        if not (30 <= self.entry_timeout_sec <= 600):
            raise ValueError("开仓超时须在 30–600 秒之间。")
        if not (0.0 <= self.profit_take_pct <= 99.0):
            raise ValueError("提前止盈比例须在 0%–99% 之间。")
        if not (0.0 <= self.profit_take_residual_usd <= 1.0):
            raise ValueError("止盈残值阈值须在 $0.00–$1.00 之间。")
        if not (0.0 <= self.stop_loss_r <= 1.0):
            raise ValueError("止损比例（1R）须在 0.0–1.0 之间（0 表示关闭）。")
        if not (10 <= self.spread_exit_minutes_before_close <= 180):
            raise ValueError("价差强平提前分钟数须在 10–180 之间。")
        if not (5 <= self.call_exit_minutes_before_close <= 180):
            raise ValueError("Call 强平提前分钟数须在 5–180 之间。")
        if not (0.01 <= self.exit_max_chase_usd <= 2.0):
            raise ValueError("强平最大追价须在 $0.01–$2.00 之间。")
        if not (10 <= self.monitor_interval_sec <= 300):
            raise ValueError("持仓监控间隔须在 10–300 秒之间。")
        if self.s2_symbol not in FUTURES_SYMBOLS:
            raise ValueError(f"策略 2 期货标的仅支持 {' / '.join(FUTURES_SYMBOLS)}")
        if self.s2_entry_timing not in FUTURES_ENTRY_TIMINGS:
            raise ValueError(f"策略 2 入场时机仅支持 {' / '.join(FUTURES_ENTRY_TIMINGS)}")
        if self.s2_exit_timing not in FUTURES_EXIT_TIMINGS:
            raise ValueError(f"策略 2 离场时机仅支持 {' / '.join(FUTURES_EXIT_TIMINGS)}")
        if not (5 <= self.s2_exit_minutes_before_1700 <= 180):
            raise ValueError("策略 2 收盘提前平仓分钟数须在 5–180 之间。")
        if self.s2_stop_mode not in FUTURES_STOP_MODES:
            raise ValueError(f"策略 2 止损模式仅支持 {' / '.join(FUTURES_STOP_MODES)}")
        if not (0.25 <= self.s2_stop_atr_mult <= 3.0):
            raise ValueError("策略 2 ATR 止损倍数须在 0.25–3.0 之间。")
        if not (0.5 <= self.s2_stop_pct <= 15.0):
            raise ValueError("策略 2 百分比止损须在 0.5%–15% 之间。")
        if not (0.0 <= self.s2_take_profit_r <= 10.0):
            raise ValueError("策略 2 止盈目标 R 须在 0–10 之间。")
        if self.s2_order_type not in FUTURES_ORDER_TYPES:
            raise ValueError(f"策略 2 委托类型仅支持 {' / '.join(FUTURES_ORDER_TYPES)}")
        if not (100.0 <= self.s2_risk_fixed_usd <= 500_000.0):
            raise ValueError("策略 2 固定风险预算须在 $100–$500,000 之间。")
        if not (1 <= self.s2_max_contracts <= 50):
            raise ValueError("策略 2 单笔手数上限须在 1–50 之间。")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        valid_names = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in (data or {}).items() if k in valid_names}
        obj = cls(**kwargs)
        obj.validate()
        return obj

    def save(self, path: Path | None = None) -> Path:
        self.validate()
        target = Path(path) if path else self.path()
        _atomic_write_json(target, self.to_dict())
        return target

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        target = Path(path) if path else cls.path()
        if not target.exists():
            obj = cls()
            obj.validate()
            return obj
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("settings.json 格式无效。")
        return cls.from_dict(raw)
