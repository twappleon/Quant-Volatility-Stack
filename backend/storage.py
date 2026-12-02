"""
Quant Volatility Stack — SQLite Persistence Layer
Stores settlements, trades, PnL history, and calibrated HAR parameters
so Shadow Mode and Sim Mode survive server restarts.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "quant_stack.db"


class QuantStorage:
    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settlements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    mode TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    contract_num INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    up_shares REAL NOT NULL,
                    down_shares REAL NOT NULL,
                    total_cost REAL NOT NULL,
                    payout REAL NOT NULL,
                    pnl REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    utc_str TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    contract_num INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    side TEXT NOT NULL,
                    price REAL NOT NULL,
                    shares REAL NOT NULL,
                    notional REAL NOT NULL,
                    fair_p REAL NOT NULL,
                    edge REAL NOT NULL,
                    reason TEXT NOT NULL
                );
                """
            )

    def set_kv(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO kv_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            return json.loads(row["value"])

    def record_trade(
        self,
        *,
        ts: float,
        utc_str: str,
        mode: str,
        execution_mode: str,
        market_id: str,
        contract_num: int,
        action: str,
        side: str,
        price: float,
        shares: float,
        notional: float,
        fair_p: float,
        edge: float,
        reason: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO trades (
                    ts, utc_str, mode, execution_mode, market_id, contract_num,
                    action, side, price, shares, notional, fair_p, edge, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    utc_str,
                    mode,
                    execution_mode,
                    market_id,
                    contract_num,
                    action,
                    side,
                    price,
                    shares,
                    notional,
                    fair_p,
                    edge,
                    reason,
                ),
            )

    def record_settlement(
        self,
        *,
        ts: float,
        mode: str,
        execution_mode: str,
        market_id: str,
        contract_num: int,
        outcome: str,
        up_shares: float,
        down_shares: float,
        total_cost: float,
        payout: float,
        pnl: float,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settlements (
                    ts, mode, execution_mode, market_id, contract_num,
                    outcome, up_shares, down_shares, total_cost, payout, pnl
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    mode,
                    execution_mode,
                    market_id,
                    contract_num,
                    outcome,
                    up_shares,
                    down_shares,
                    total_cost,
                    payout,
                    pnl,
                ),
            )

    def get_settlements(self, mode: str, limit: int = 150) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM settlements WHERE mode = ? ORDER BY id DESC LIMIT ?",
                (mode, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_trades(self, mode: str, limit: int = 25) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE mode = ? ORDER BY id DESC LIMIT ?",
                (mode, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_mode(self, mode: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM settlements WHERE mode = ?", (mode,))
            conn.execute("DELETE FROM trades WHERE mode = ?", (mode,))
            conn.execute("DELETE FROM kv_state WHERE key = ?", (f"stats:{mode}",))
