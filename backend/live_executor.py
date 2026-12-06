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

import httpx


CTF_EXCHANGE_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
USDCE_POLYGON = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"


def encode_redeem_calldata(condition_id: str) -> str:
    """Encode Polygon CTF redeemPositions(collateral, parentCollectionId, conditionId, [1, 2])."""
    from eth_abi import encode  # type: ignore
    from eth_utils import function_signature_to_4byte_selector  # type: ignore

    selector = function_signature_to_4byte_selector(
        "redeemPositions(address,bytes32,bytes32,uint256[])"
    )
    cid_hex = condition_id.removeprefix("0x").zfill(64)
    cid_bytes = bytes.fromhex(cid_hex)
    args = encode(
        ["address", "bytes32", "bytes32", "uint256[]"],
        [USDCE_POLYGON, b"\x00" * 32, cid_bytes, [1, 2]],
    )
    return "0x" + (selector + args).hex()


def _load_dotenv(env_path: Path, override: bool = False) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if override:
            os.environ[k.strip()] = v.strip()
        else:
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
        _load_dotenv(env_path or (Path(__file__).resolve().parent / ".env"), override=env_path is not None)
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
        self.auto_redeem_enabled: bool = os.getenv("AUTO_REDEEM_ENABLED", "true").lower() == "true"
        self.rpc_url: str = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com")
        self.signature_type: int = int(os.getenv("POLY_SIGNATURE_TYPE", "0"))
        self.pending_redeems: dict[str, tuple[float, int]] = {}  # condition_id -> (ready_at, attempts)
        self.redeemed_txs: list[dict[str, str]] = []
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
            from py_clob_client_v2.client import ClobClient  # type: ignore
            from py_clob_client_v2.clob_types import ApiCreds  # type: ignore

            creds = ApiCreds(
                api_key=os.getenv("POLY_API_KEY", ""),
                api_secret=os.getenv("POLY_API_SECRET", ""),
                api_passphrase=os.getenv("POLY_API_PASSPHRASE", ""),
            )
            self._client = ClobClient(
                host="https://clob.polymarket.com",
                chain_id=137,
                key=pk,
                creds=creds,
                signature_type=int(os.getenv("POLY_SIGNATURE_TYPE", "0")),
                funder=os.getenv("POLY_FUNDER_ADDRESS") or None,
            )
            self._client_error = ""
        except ImportError:
            self._client_error = "py-clob-client-v2 not installed (pip install py-clob-client-v2)"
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
        if notional_usd > self.limits.max_order_usd + 0.01:
            return False, f"Order ${notional_usd:.2f} > max_order_usd ${self.limits.max_order_usd:.2f}"
        cur_exp = self.market_exposure_usd.get(market_id, 0.0)
        if cur_exp + notional_usd > self.limits.max_market_exposure_usd + 0.01:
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
            from py_clob_client_v2.clob_types import OrderArgs, OrderType  # type: ignore

            order_args = OrderArgs(
                price=round(price, 2),
                size=round(size, 2),
                side="BUY",
                token_id=token_id,
            )
            signed = self._client.create_order(order_args)
            resp = self._client.post_order(signed, OrderType.GTC, post_only=True)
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

    def queue_redeem(self, condition_id: str, delay_sec: float = 60.0) -> None:
        if not condition_id or not self.auto_redeem_enabled:
            return
        if condition_id not in self.pending_redeems:
            self.pending_redeems[condition_id] = (time.time() + delay_sec, 0)

    def redeem_condition(self, condition_id: str) -> dict[str, Any]:
        """Broadcast Polygon CTF redeemPositions tx for EOA wallets (SIGNATURE_TYPE=0)."""
        if not self.env_enabled:
            return {"redeemed": False, "reason": "LIVE_TRADING_ENABLED is false"}
        if self.signature_type != 0:
            return {"redeemed": False, "reason": "Auto-redeem requires EOA wallet (POLY_SIGNATURE_TYPE=0)"}
        pk = os.getenv("POLY_PRIVATE_KEY", "")
        if not pk:
            return {"redeemed": False, "reason": "Missing POLY_PRIVATE_KEY"}

        try:
            from eth_account import Account  # type: ignore

            acct = Account.from_key(pk)
            calldata = encode_redeem_calldata(condition_id)
            with httpx.Client(timeout=10.0) as client:
                nonce_r = client.post(
                    self.rpc_url,
                    json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionCount", "params": [acct.address, "pending"]},
                ).json()
                gas_r = client.post(
                    self.rpc_url,
                    json={"jsonrpc": "2.0", "id": 2, "method": "eth_gasPrice", "params": []},
                ).json()
                nonce = int(nonce_r["result"], 16)
                gas_price = int(int(gas_r["result"], 16) * 1.15)

                tx = {
                    "to": CTF_EXCHANGE_CONTRACT,
                    "data": calldata,
                    "value": 0,
                    "gas": 220000,
                    "gasPrice": gas_price,
                    "nonce": nonce,
                    "chainId": 137,
                }
                signed = acct.sign_transaction(tx)
                raw_hex = "0x" + signed.raw_transaction.hex()
                send_r = client.post(
                    self.rpc_url,
                    json={"jsonrpc": "2.0", "id": 3, "method": "eth_sendRawTransaction", "params": [raw_hex]},
                ).json()
                if "error" in send_r:
                    return {"redeemed": False, "reason": str(send_r["error"])[:100]}
                tx_hash = str(send_r["result"])
                self.redeemed_txs.append({"condition_id": condition_id, "tx_hash": tx_hash})
                return {"redeemed": True, "tx_hash": tx_hash}
        except Exception as exc:
            return {"redeemed": False, "reason": str(exc)[:100]}

    def process_pending_redeems(self) -> list[dict[str, Any]]:
        now = time.time()
        results: list[dict[str, Any]] = []
        for cid, (ready_at, attempts) in list(self.pending_redeems.items()):
            if now < ready_at:
                continue
            res = self.redeem_condition(cid)
            results.append({"condition_id": cid, **res})
            if res.get("redeemed") or attempts >= 2 or not self.env_enabled or self.signature_type != 0:
                self.pending_redeems.pop(cid, None)
            else:
                self.pending_redeems[cid] = (now + 60.0, attempts + 1)
        return results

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
