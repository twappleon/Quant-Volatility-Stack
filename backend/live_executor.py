"""
Quant Volatility Stack — Polymarket Live Execution Framework & Risk Kill-Switch
Uses py-clob-client when installed and explicitly enabled via .env (LIVE_TRADING_ENABLED=true).
Defaults to SAFE / DISARMED mode so zero real orders can ever be sent accidentally.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


@dataclass
class RiskLimits:
    max_order_usd: float = 5.0
    max_market_exposure_usd: float = 25.0
    max_daily_loss_usd: float = 30.0
    max_feed_stale_sec: float = 5.0


@dataclass
class OpenOrder:
    order_id: str
    market_id: str
    token_id: str
    side: str
    price: float
    size: float
    filled_size: float = 0.0
    created_at: float = 0.0


class LiveExecutor:
    def __init__(self, env_path: Path | None = None) -> None:
        _load_dotenv(env_path or (Path(__file__).resolve().parent / ".env"))
        self.env_enabled: bool = os.getenv("LIVE_TRADING_ENABLED", "false").lower() == "true"
        self.limits = RiskLimits(
            max_order_usd=float(os.getenv("RISK_MAX_ORDER_USD", "5.0")),
            max_market_exposure_usd=float(os.getenv("RISK_MAX_MARKET_EXPOSURE_USD", "25.0")),
            max_daily_loss_usd=float(os.getenv("RISK_MAX_DAILY_LOSS_USD", "30.0")),
            max_feed_stale_sec=float(os.getenv("RISK_MAX_FEED_STALE_SEC", "5.0")),
        )
        self.armed: bool = False
        self.kill_switch_triggered: bool = False
        self.kill_reason: str = ""
        self.daily_realized_pnl: float = 0.0
        self.open_orders: dict[str, OpenOrder] = {}
        self.market_exposure_usd: dict[str, float] = {}
        self._client: Any = None
        self._client_error: str = ""

        if self.env_enabled:
            self._init_clob_client()

    def _init_clob_client(self) -> None:
        pk = os.getenv("POLY_PRIVATE_KEY", "")
        if not pk:
            self._client_error = "Missing POLY_PRIVATE_KEY in .env"
            return
        try:
            from py_clob_client.client import ClobClient  # type: ignore
            from py_clob_client.clob_types import ApiCreds  # type: ignore

            creds = ApiCreds(
                api_key=os.getenv("POLY_API_KEY", ""),
                api_secret=os.getenv("POLY_API_SECRET", ""),
                api_passphrase=os.getenv("POLY_API_PASSPHRASE", ""),
            )
            self._client = ClobClient(
                host="https://clob.polymarket.com",
                key=pk,
                chain_id=137,
                creds=creds,
                signature_type=int(os.getenv("POLY_SIGNATURE_TYPE", "0")),
                funder=os.getenv("POLY_FUNDER_ADDRESS") or None,
            )
            self._client_error = ""
        except ImportError:
            self._client_error = "py-clob-client not installed (pip install py-clob-client)"
        except Exception as exc:
            self._client_error = str(exc)[:100]

    def can_trade_live(self) -> tuple[bool, str]:
        if self.kill_switch_triggered:
            return False, f"KILL_SWITCH: {self.kill_reason}"
        if not self.env_enabled:
            return False, "LIVE_TRADING_ENABLED is false in .env"
        if not self.armed:
            return False, "Executor is disarmed"
        if self._client is None:
            return False, self._client_error or "CLOB client not initialized"
        if self.daily_realized_pnl <= -self.limits.max_daily_loss_usd:
            self.trigger_kill_switch(f"Daily loss limit hit (${self.daily_realized_pnl:.2f})")
            return False, self.kill_reason
        return True, "OK"

    def arm(self, state: bool) -> tuple[bool, str]:
        if not state:
            self.armed = False
            return True, "Disarmed"
        if self.kill_switch_triggered:
            return False, f"Cannot arm while kill-switch is active ({self.kill_reason})"
        if not self.env_enabled:
            return False, "Set LIVE_TRADING_ENABLED=true in backend/.env first"
        if self._client is None:
            self._init_clob_client()
        if self._client is None:
            return False, self._client_error or "CLOB client unavailable"
        self.armed = True
        return True, "Armed for live execution"

    def check_risk_before_order(
        self,
        market_id: str,
        notional_usd: float,
        feed_age_sec: float,
    ) -> tuple[bool, str]:
        ok, msg = self.can_trade_live()
        if not ok:
            return False, msg
        if feed_age_sec > self.limits.max_feed_stale_sec:
            self.trigger_kill_switch(f"Feed stale ({feed_age_sec:.1f}s > {self.limits.max_feed_stale_sec}s)")
            return False, self.kill_reason
        if notional_usd > self.limits.max_order_usd:
            return False, f"Order ${notional_usd:.2f} > max_order_usd ${self.limits.max_order_usd:.2f}"
        cur_exp = self.market_exposure_usd.get(market_id, 0.0)
        if cur_exp + notional_usd > self.limits.max_market_exposure_usd:
            return False, f"Exposure ${cur_exp + notional_usd:.2f} > max ${self.limits.max_market_exposure_usd:.2f}"
        return True, "OK"

    def place_limit_order(
        self,
        market_id: str,
        token_id: str,
        side: str,
        price: float,
        size: float,
        feed_age_sec: float = 0.0,
    ) -> dict[str, Any]:
        if size < 5.0:
            return {"submitted": False, "status": "BLOCKED", "reason": f"Order size {size:.2f} < 5.0 min Polymarket shares"}

        notional = price * size
        ok, reason = self.check_risk_before_order(market_id, notional, feed_age_sec)
        if not ok:
            return {"submitted": False, "status": "BLOCKED", "reason": reason}

        try:
            from py_clob_client.clob_types import OrderArgs, OrderType  # type: ignore

            order_args = OrderArgs(
                price=round(price, 2),
                size=round(size, 2),
                side="BUY",
                token_id=token_id,
            )
            signed = self._client.create_order(order_args)
            resp = self._client.post_order(signed, OrderType.GTC)
            oid = str(resp.get("orderID") or resp.get("id") or f"live-{int(time.time()*1000)}")
            self.open_orders[oid] = OpenOrder(
                order_id=oid,
                market_id=market_id,
                token_id=token_id,
                side=side,
                price=price,
                size=size,
                filled_size=0.0,
                created_at=time.time(),
            )
            self.market_exposure_usd[market_id] = self.market_exposure_usd.get(market_id, 0.0) + notional
            return {"submitted": True, "order_id": oid, "response": resp}
        except Exception as exc:
            return {"submitted": False, "status": "ERROR", "reason": str(exc)[:120]}

    def sync_open_orders(self) -> list[dict[str, Any]]:
        """
        Poll Polymarket CLOB for real order fill status so inventory only credits
        confirmed on-chain/CLOB fills (prevents phantom inventory).
        Returns list of newly filled deltas.
        """
        if self._client is None or not self.open_orders:
            return []

        fills: list[dict[str, Any]] = []
        done_ids: list[str] = []

        for oid, ord_obj in list(self.open_orders.items()):
            try:
                info = self._client.get_order(oid)
                if not isinstance(info, dict):
                    continue
                status = str(info.get("status", "")).upper()
                matched = float(info.get("size_matched") or 0.0)
                delta = matched - ord_obj.filled_size
                if delta > 0.01:
                    ord_obj.filled_size = matched
                    fills.append(
                        {
                            "order_id": oid,
                            "market_id": ord_obj.market_id,
                            "side": ord_obj.side,
                            "price": ord_obj.price,
                            "delta_shares": round(delta, 4),
                        }
                    )
                if status in ("MATCHED", "FILLED", "CANCELLED", "CANCELED", "EXPIRED"):
                    done_ids.append(oid)
            except Exception:
                continue

        for oid in done_ids:
            self.open_orders.pop(oid, None)
        return fills

    def cancel_all(self) -> dict[str, Any]:
        cancelled = len(self.open_orders)
        if self._client is not None:
            try:
                self._client.cancel_all()
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:100]}
        self.open_orders.clear()
        return {"ok": True, "cancelled_tracked": cancelled}

    def trigger_kill_switch(self, reason: str = "Manual emergency stop") -> dict[str, Any]:
        self.kill_switch_triggered = True
        self.kill_reason = reason
        self.armed = False
        cancel_res = self.cancel_all()
        return {
            "kill_switch_triggered": True,
            "reason": reason,
            "cancel_result": cancel_res,
        }

    def reset_kill_switch(self) -> None:
        self.kill_switch_triggered = False
        self.kill_reason = ""

    def get_status(self) -> dict[str, Any]:
        return {
            "env_enabled": self.env_enabled,
            "armed": self.armed,
            "client_ready": self._client is not None,
            "client_error": self._client_error,
            "kill_switch_triggered": self.kill_switch_triggered,
            "kill_reason": self.kill_reason,
            "daily_realized_pnl": round(self.daily_realized_pnl, 2),
            "open_orders_count": len(self.open_orders),
            "risk_limits": {
                "max_order_usd": self.limits.max_order_usd,
                "max_market_exposure_usd": self.limits.max_market_exposure_usd,
                "max_daily_loss_usd": self.limits.max_daily_loss_usd,
                "max_feed_stale_sec": self.limits.max_feed_stale_sec,
            },
        }
