# USO Weekly Auto-Trading System Implementation Plan

> **For agentic workers:** Implementing inline task-by-task with TDD and verification before completion.

**Goal:** Build `~/projects/uso-weekly`, a standalone USO rule-based weekly options auto-trading system consisting of a pure strategy core, an idempotent SQLite weekly state machine + `systemd --user` daemon (HTTP/SSE API on `127.0.0.1:8795`), and a native Python/GTK4 desktop UI, connected exclusively through local `schwab-gateway` (`127.0.0.1:8791`).

**Architecture:** Strict 3-layer separation: pure I/O-free strategy/backtest engine (`config.py`, `calendar.py`, `engine.py`), SQLite persistence + Schwab chasing-limit executor + asyncio daemon (`store.py`, `executor.py`, `daemon.py`), and a thin GTK4 desktop client (`ui/app.py`, `ui/window.py`, `ui/chart.py`, `ui/settings_view.py`).

**Tech Stack:** Python 3.12+ (`--system-site-packages` venv), GTK4 + PyGObject + Cairo, aiohttp, httpx, SQLite (WAL), `schwab-client` (editable), pytest.

**Spec:** `docs/superpowers/specs/2026-12-08-uso-weekly-design.md`

## Global Constraints
- Sole broker path: local `schwab-gateway` (`127.0.0.1:8791`); never store Schwab OAuth credentials in `uso-weekly`.
- Config files in `~/.config/uso-weekly/` (`0700` dir, `0600` files); SQLite DB in `~/.local/share/uso-weekly/uso_weekly.sqlite3`.
- USO-only v1 (`SYMBOL = "USO"`), default mode `DRY_RUN`, never send real orders in `DRY_RUN` or `PAPER`.
- Never place blind market orders; forced close uses chasing limit with single-leg short-put fallback (`SHORT_CLOSED_LONG_EXPIRING`) when long put `bid == 0` or by 15:50 ET (12:50 ET half-day).
- Open `LIVE` positions remain monitored and closed regardless of mid-week `settings.mode` changes.

## Review Focus
- Holiday/half-day weeks (Thanksgiving Thu closed, Black Friday 13:00 ET close, Good Friday closed) shifting or skipping schedules accurately.
- Mid-week mode flip from `LIVE` to `DRY_RUN`/`PAPER` keeping active `LIVE` position under exit supervision, and post-window flip to `LIVE` never retroactively entering.
- Friday 15:50 ET worthless long-leg (`bid == 0.0`) fallback closing only short put via `BUY_TO_CLOSE` and reconciling cleanly.
- External manual close in Schwab/TOS reconciling to `CLOSED_EXTERNALLY` while ignoring unrelated USO option positions in the same account.
- Zero-parameter `Wed Close < Prev Fri Close` signal + width clamping (`[min_spread_width_usd, max_spread_width_usd]`) + strict liquidity skip + `floor(risk_budget / max_risk_per_contract) < 1` never rounding up.

---

### Task 1: `config.py` & `calendar.py`
- Files: `uso_weekly/config.py`, `uso_weekly/calendar.py`, `tests/test_config_calendar.py`
- Interfaces: `Settings`, `DaemonConfig`, `config_dir()`, `data_dir()`, `is_nyse_trading_day(d)`, `session_close_et(d)`, `week_schedule(ref_date, settings)`, `prev_week_last_trading_day(d)`.

### Task 2: Pure Strategy & Backtest Engine (`engine.py`)
- Files: `uso_weekly/engine.py`, `tests/test_engine.py`
- Interfaces: `SignalDecision`, `ContractPlan`, `SizingPlan`, `ExitDecision`, `evaluate_signal(...)`, `select_contracts(...)`, `compute_sizing(...)`, `evaluate_exit(...)`, `run_backtest(...)`, `discover_uso_csv()`.

### Task 3: SQLite Weekly State Machine Store (`store.py`)
- Files: `uso_weekly/store.py`, `tests/test_store.py`
- Interfaces: `StateStore` (`week_cycles`, `order_attempts`, `snapshots`, `events`, mode-isolated history, consecutive loss counter, idempotent transition guards).

### Task 4: Schwab Gateway Adapter & Chasing Limit Executor (`executor.py`)
- Files: `uso_weekly/executor.py`, `tests/test_executor.py`
- Interfaces: `GatewayBridge`, `OrderExecutor` (DRY_RUN / PAPER / LIVE, chasing limit entry, intraday profit-take/stop-loss cooldown, forced close with worthless-long-leg single-leg fallback, OCC-exact broker reconciliation).

### Task 5: Background Daemon & Authenticated Local HTTP/SSE API (`daemon.py`)
- Files: `uso_weekly/daemon.py`, `tests/test_daemon.py`
- Interfaces: `UsoWeeklyDaemon`, aiohttp app on `127.0.0.1:8795` with Bearer token (`GET /health`, `/state`, `/events`, `/settings`, `PUT /settings`, `GET /history`, `POST /actions/*`).

### Task 6: Native GTK4 Desktop UI (`ui/`)
- Files: `uso_weekly/ui/client.py`, `uso_weekly/ui/chart.py`, `uso_weekly/ui/settings_view.py`, `uso_weekly/ui/window.py`, `uso_weekly/ui/app.py`, `tests/test_ui_smoke.py`
- Interfaces: `DaemonClient`, `EquityCurveWidget` (Cairo), `SettingsPanel`, `MainWindow`, `UsoWeeklyApp` (`io.github.usoweekly`).

### Task 7: Install Script, systemd Unit, Desktop Launcher & Live Try-Run
- Files: `scripts/install.sh`, `run.sh`, `README.md`
- Install `.venv`, `uso-weekly-daemon.service`, `~/.local/share/applications/io.github.usoweekly.desktop`, `~/.local/bin/uso-weekly`, run full pytest suite, start daemon, verify real live `DRY_RUN` option-chain evaluation against `schwab-gateway`.
