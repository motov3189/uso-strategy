"""SQLite persistence layer for weekly idempotent state machine, orders, snapshots, and events."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from . import SYMBOL
from .config import data_dir

TERMINAL_OR_LOCKED_STATES = frozenset({
    "ENTERING",
    "OPEN",
    "CLOSING",
    "CLOSED",
    "CLOSED_EXTERNALLY",
    "SHORT_CLOSED_LONG_EXPIRING",
    "ERROR_PAUSED",
})

ACTIVE_MONITOR_STATES = frozenset({
    "OPEN",
    "CLOSING",
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StateStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path else (data_dir() / "uso_strategy.sqlite3")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS week_cycles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    iso_year INTEGER NOT NULL,
                    iso_week INTEGER NOT NULL,
                    week_key TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    state TEXT NOT NULL,
                    strategy_type TEXT NOT NULL,
                    prev_fri_date TEXT,
                    prev_fri_close REAL,
                    eval_price REAL,
                    signal_triggered INTEGER,
                    skip_reason TEXT,
                    expiration TEXT,
                    short_symbol TEXT,
                    short_strike REAL,
                    long_symbol TEXT,
                    long_strike REAL,
                    contracts INTEGER DEFAULT 0,
                    risk_budget_usd REAL DEFAULT 0,
                    actual_max_risk_usd REAL DEFAULT 0,
                    entry_price REAL,
                    exit_price REAL,
                    exit_reason TEXT,
                    realized_pnl_usd REAL,
                    realized_pnl_r REAL,
                    plan_json TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    opened_at TEXT,
                    closed_at TEXT,
                    UNIQUE(symbol, iso_year, iso_week, mode)
                );

                CREATE TABLE IF NOT EXISTS order_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id INTEGER NOT NULL REFERENCES week_cycles(id) ON DELETE CASCADE,
                    ts TEXT NOT NULL,
                    side TEXT NOT NULL,
                    broker_order_id TEXT,
                    order_type TEXT,
                    limit_price REAL,
                    quantity INTEGER,
                    status TEXT NOT NULL,
                    fill_price REAL,
                    single_leg INTEGER DEFAULT 0,
                    detail TEXT,
                    payload_json TEXT
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id INTEGER REFERENCES week_cycles(id) ON DELETE SET NULL,
                    ts TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    level TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail_json TEXT
                );
            """)
            # Idempotent column migrations for Strategy 2 futures fields
            existing_cols = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(week_cycles)").fetchall()
            }
            for col_name, col_def in (
                ("stop_price", "REAL"),
                ("take_profit_price", "REAL"),
                ("stop_order_id", "TEXT"),
                ("tp_order_id", "TEXT"),
                ("multiplier", "REAL DEFAULT 100.0"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(f"ALTER TABLE week_cycles ADD COLUMN {col_name} {col_def}")
            self._conn.commit()

    def get_cycle(self, iso_year: int, iso_week: int, mode: str, symbol: str = SYMBOL) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM week_cycles WHERE symbol=? AND iso_year=? AND iso_week=? AND mode=?",
                (symbol, iso_year, iso_week, mode.upper()),
            ).fetchone()
            return dict(row) if row else None

    def get_cycle_by_id(self, cycle_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM week_cycles WHERE id=?", (cycle_id,)).fetchone()
            return dict(row) if row else None

    def can_open_in_week(self, iso_year: int, iso_week: int, mode: str, symbol: str = SYMBOL) -> bool:
        existing = self.get_cycle(iso_year, iso_week, mode, symbol=symbol)
        if existing is None:
            return True
        return existing["state"] not in TERMINAL_OR_LOCKED_STATES

    def upsert_cycle(
        self,
        *,
        iso_year: int,
        iso_week: int,
        mode: str,
        state: str,
        strategy_type: str,
        symbol: str = SYMBOL,
        **fields: Any,
    ) -> dict[str, Any]:
        now = _utc_now()
        week_key = f"{iso_year}-W{iso_week:02d}"
        mode_u = mode.upper()
        with self._lock:
            existing = self.get_cycle(iso_year, iso_week, mode_u, symbol=symbol)
            if existing is None:
                cols = ["symbol", "iso_year", "iso_week", "week_key", "mode", "state",
                        "strategy_type", "created_at", "updated_at"]
                vals: list[Any] = [symbol, iso_year, iso_week, week_key, mode_u, state,
                                   strategy_type, now, now]
                for k, v in fields.items():
                    cols.append(k)
                    vals.append(v)
                placeholders = ",".join("?" for _ in cols)
                cur = self._conn.execute(
                    f"INSERT INTO week_cycles ({','.join(cols)}) VALUES ({placeholders})",
                    vals,
                )
                self._conn.commit()
                return self.get_cycle_by_id(int(cur.lastrowid))  # type: ignore[return-value]

            updates = {"state": state, "strategy_type": strategy_type, "updated_at": now}
            updates.update(fields)
            set_clause = ",".join(f"{k}=?" for k in updates.keys())
            params = list(updates.values()) + [existing["id"]]
            self._conn.execute(f"UPDATE week_cycles SET {set_clause} WHERE id=?", params)
            self._conn.commit()
            return self.get_cycle_by_id(existing["id"])  # type: ignore[return-value]

    def update_cycle(self, cycle_id: int, **fields: Any) -> dict[str, Any] | None:
        fields["updated_at"] = _utc_now()
        set_clause = ",".join(f"{k}=?" for k in fields.keys())
        with self._lock:
            self._conn.execute(
                f"UPDATE week_cycles SET {set_clause} WHERE id=?",
                list(fields.values()) + [cycle_id],
            )
            self._conn.commit()
            return self.get_cycle_by_id(cycle_id)

    def find_active_cycles(self, mode: str | None = None) -> list[dict[str, Any]]:
        """Find cycles needing active monitoring (OPEN / CLOSING); if mode is None, returns all modes."""
        placeholders = ",".join("?" for _ in ACTIVE_MONITOR_STATES)
        with self._lock:
            if mode is None:
                rows = self._conn.execute(
                    f"SELECT * FROM week_cycles WHERE state IN ({placeholders}) ORDER BY id ASC",
                    list(ACTIVE_MONITOR_STATES),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT * FROM week_cycles WHERE mode=? AND state IN ({placeholders}) ORDER BY id ASC",
                    [mode.upper(), *ACTIVE_MONITOR_STATES],
                ).fetchall()
            return [dict(r) for r in rows]

    def find_live_reconcilable_cycles(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM week_cycles WHERE mode='LIVE' AND state IN ('ENTERING','OPEN','CLOSING','SHORT_CLOSED_LONG_EXPIRING') ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def record_order_attempt(
        self,
        *,
        cycle_id: int,
        side: str,
        status: str,
        broker_order_id: str | None = None,
        order_type: str | None = None,
        limit_price: float | None = None,
        quantity: int | None = None,
        fill_price: float | None = None,
        single_leg: bool = False,
        detail: str = "",
        payload: dict | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO order_attempts
                   (cycle_id, ts, side, broker_order_id, order_type, limit_price, quantity,
                    status, fill_price, single_leg, detail, payload_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cycle_id, _utc_now(), side, broker_order_id, order_type, limit_price,
                    quantity, status, fill_price, int(single_leg), detail,
                    json.dumps(payload, ensure_ascii=False) if payload else None,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_order_attempts(self, cycle_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM order_attempts WHERE cycle_id=? ORDER BY id DESC",
                (cycle_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_snapshot(self, kind: str, payload: dict, cycle_id: int | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO snapshots (cycle_id, ts, kind, payload_json) VALUES (?,?,?,?)",
                (cycle_id, _utc_now(), kind, json.dumps(payload, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def add_event(self, level: str, kind: str, message: str, detail: dict | None = None) -> dict[str, Any]:
        ts = _utc_now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events (ts, level, kind, message, detail_json) VALUES (?,?,?,?,?)",
                (ts, level.upper(), kind, message,
                 json.dumps(detail, ensure_ascii=False) if detail else None),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid),
                "ts": ts,
                "level": level.upper(),
                "kind": kind,
                "message": message,
                "detail": detail,
            }

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (max(1, min(500, limit)),),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["detail"] = json.loads(d["detail_json"]) if d.get("detail_json") else None
                out.append(d)
            return out

    def consecutive_losses(self, mode: str) -> int:
        with self._lock:
            rows = self._conn.execute(
                """SELECT realized_pnl_r FROM week_cycles
                   WHERE mode=? AND state IN ('CLOSED','CLOSED_EXTERNALLY','SHORT_CLOSED_LONG_EXPIRING')
                         AND realized_pnl_r IS NOT NULL
                   ORDER BY iso_year DESC, iso_week DESC""",
                (mode.upper(),),
            ).fetchall()
        count = 0
        for r in rows:
            if float(r["realized_pnl_r"]) < 0:
                count += 1
            else:
                break
        return count

    def history_summary(self, mode: str, *, strategy_filter: str = "all") -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM week_cycles WHERE mode=? ORDER BY iso_year DESC, iso_week DESC",
                (mode.upper(),),
            ).fetchall()
            cycles = [dict(r) for r in rows]

        sf = (strategy_filter or "all").lower()
        if sf == "s1":
            cycles = [c for c in cycles if c.get("strategy_type") != "futures_long"]
        elif sf == "s2":
            cycles = [c for c in cycles if c.get("strategy_type") == "futures_long"]

        closed = [
            c for c in reversed(cycles)
            if c["state"] in ("CLOSED", "CLOSED_EXTERNALLY", "SHORT_CLOSED_LONG_EXPIRING")
            and c.get("realized_pnl_r") is not None
        ]
        n = len(closed)
        wins = sum(1 for c in closed if float(c["realized_pnl_r"]) > 0)
        gross_w = sum(float(c["realized_pnl_r"]) for c in closed if float(c["realized_pnl_r"]) > 0)
        gross_l = -sum(float(c["realized_pnl_r"]) for c in closed if float(c["realized_pnl_r"]) < 0)
        pf = round(gross_w / gross_l, 2) if gross_l > 0 else (99.99 if gross_w > 0 else 0.0)
        eq = pk = mdd = 0.0
        curve: list[dict[str, Any]] = []
        total_usd = 0.0
        for c in closed:
            r_val = float(c["realized_pnl_r"])
            total_usd += float(c.get("realized_pnl_usd") or 0.0)
            eq += r_val
            if eq > pk:
                pk = eq
            if pk - eq > mdd:
                mdd = pk - eq
            curve.append({"week": c["week_key"], "cum_r": round(eq, 4), "trade_r": round(r_val, 4)})

        # Fetch historical order attempts scoped to the filtered mode & strategy cycles
        cycle_ids = [int(c["id"]) for c in cycles]
        orders: list[dict[str, Any]] = []
        if cycle_ids:
            placeholders = ",".join("?" for _ in cycle_ids)
            with self._lock:
                orows = self._conn.execute(
                    f"""SELECT oa.*, wc.week_key, wc.symbol, wc.strategy_type, wc.mode
                        FROM order_attempts oa
                        JOIN week_cycles wc ON oa.cycle_id = wc.id
                        WHERE oa.cycle_id IN ({placeholders})
                        ORDER BY oa.id DESC LIMIT 120""",
                    tuple(cycle_ids),
                ).fetchall()
                orders = [dict(r) for r in orows]

        return {
            "mode": mode.upper(),
            "total_weeks": len(cycles),
            "closed_trades": n,
            "wins": wins,
            "win_rate_pct": round((wins / n) * 100.0, 1) if n else 0.0,
            "total_r": round(eq, 2),
            "total_usd": round(total_usd, 2),
            "max_drawdown_r": round(mdd, 2),
            "profit_factor": pf,
            "consecutive_losses": self.consecutive_losses(mode),
            "equity_curve": curve,
            "cycles": cycles,
            "orders": orders,
        }
