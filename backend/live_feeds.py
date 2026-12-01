"""
Quant Volatility Stack — Live Market Data Feeds (Shadow Mode)
1. Binance Public Spot WebSocket + REST klines warmup (BTC, ETH, SOL, XRP)
2. Polymarket Gamma API active 5m/15m market discovery + CLOB REST orderbook poller
Zero API keys required (public read-only endpoints).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import websockets


BINANCE_REST_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_WS_STREAM = (
    "wss://stream.binance.com:9443/stream?streams="
    "btcusdt@trade/ethusdt@trade/solusdt@trade/xrpusdt@trade"
)
POLY_GAMMA_EVENTS = "https://gamma-api.polymarket.com/events"
POLY_CLOB_BOOK = "https://clob.polymarket.com/book"

SYMBOL_TO_BINANCE = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "XRP": "XRPUSDT",
}


@dataclass
class LiveBookSnapshot:
    market_id: str
    question: str
    strike: float | None
    end_ts: float
    up_token_id: str
    down_token_id: str
    ask_up: float
    bid_up: float
    ask_down: float
    bid_down: float
    asks_up_levels: list[tuple[float, float]] = field(default_factory=list)  # (price, size)
    asks_down_levels: list[tuple[float, float]] = field(default_factory=list)
    updated_at: float = 0.0


class LiveFeedManager:
    def __init__(self) -> None:
        self.spot_prices: dict[str, float] = {}
        self.spot_history: dict[str, list[float]] = {s: [] for s in SYMBOL_TO_BINANCE}
        self.poly_books: dict[str, LiveBookSnapshot] = {}

        self.binance_connected: bool = False
        self.binance_last_ts: float = 0.0
        self.binance_error: str = ""

        self.poly_connected: bool = False
        self.poly_last_ts: float = 0.0
        self.poly_error: str = ""

        self._running: bool = False
        self._tasks: list[asyncio.Task[Any]] = []

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._binance_loop()),
            asyncio.create_task(self._polymarket_loop()),
        ]

    def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()

    async def _warmup_binance_klines(self, client: httpx.AsyncClient) -> None:
        """Fetch 1m klines (last 60m) to seed spot_history for RV_1, RV_5, RV_15."""
        for sym, pair in SYMBOL_TO_BINANCE.items():
            try:
                resp = await client.get(
                    BINANCE_REST_KLINES,
                    params={"symbol": pair, "interval": "1m", "limit": 60},
                    timeout=8.0,
                )
                if resp.status_code == 200:
                    rows = resp.json()
                    closes = [float(r[4]) for r in rows]
                    if closes:
                        # Interpolate 15 points per minute so window_samples aligns smoothly
                        expanded: list[float] = []
                        for i in range(len(closes) - 1):
                            c0, c1 = closes[i], closes[i + 1]
                            for k in range(15):
                                expanded.append(c0 + (c1 - c0) * (k / 15.0))
                        expanded.append(closes[-1])
                        self.spot_history[sym] = expanded[-900:]
                        self.spot_prices[sym] = closes[-1]
                        self.binance_last_ts = time.time()
            except Exception as exc:
                self.binance_error = f"warmup {sym}: {exc}"

    async def _binance_loop(self) -> None:
        async with httpx.AsyncClient() as client:
            await self._warmup_binance_klines(client)

        while self._running:
            try:
                async with websockets.connect(BINANCE_WS_STREAM, ping_interval=20) as ws:
                    self.binance_connected = True
                    self.binance_error = ""
                    last_append: dict[str, float] = {}
                    async for raw in ws:
                        if not self._running:
                            break
                        msg = json.loads(raw)
                        data = msg.get("data", {})
                        pair = data.get("s", "")
                        px_str = data.get("p")
                        if not pair or not px_str:
                            continue
                        sym = pair.replace("USDT", "")
                        px = float(px_str)
                        self.spot_prices[sym] = px
                        now = time.time()
                        self.binance_last_ts = now
                        if now - last_append.get(sym, 0.0) >= 1.0:
                            hist = self.spot_history.setdefault(sym, [])
                            hist.append(px)
                            if len(hist) > 1200:
                                del hist[: len(hist) - 1200]
                            last_append[sym] = now
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.binance_connected = False
                self.binance_error = str(exc)[:80]
                await asyncio.sleep(3.0)

    @staticmethod
    def _parse_poly_book(raw_book: dict[str, Any]) -> tuple[float, float, list[tuple[float, float]]]:
        """Return (best_bid, best_ask, ask_levels_sorted)."""
        bids = raw_book.get("bids") or []
        asks = raw_book.get("asks") or []
        parsed_bids = sorted(
            [(float(b["price"]), float(b["size"])) for b in bids],
            key=lambda x: x[0],
            reverse=True,
        )
        parsed_asks = sorted(
            [(float(a["price"]), float(a["size"])) for a in asks],
            key=lambda x: x[0],
        )
        best_bid = parsed_bids[0][0] if parsed_bids else 0.01
        best_ask = parsed_asks[0][0] if parsed_asks else 0.99
        return best_bid, best_ask, parsed_asks[:12]

    @staticmethod
    def _match_market_id(title: str) -> str | None:
        t = title.lower()
        sym = None
        if "bitcoin" in t or "btc" in t:
            sym = "BTC"
        elif "ethereum" in t or "eth" in t:
            sym = "ETH"
        elif "solana" in t or "sol" in t:
            sym = "SOL"
        elif "xrp" in t:
            sym = "XRP"
        if not sym:
            return None
        if "15m" in t or "15 min" in t or "15-minute" in t:
            if sym in ("BTC", "ETH", "SOL"):
                return f"{sym}-15M"
        if "5m" in t or "5 min" in t or "5-minute" in t:
            if sym in ("BTC", "XRP"):
                return f"{sym}-5M"
        return None

    async def _polymarket_loop(self) -> None:
        async with httpx.AsyncClient() as client:
            while self._running:
                try:
                    # Query active crypto up/down events from Polymarket Gamma API
                    resp = await client.get(
                        POLY_GAMMA_EVENTS,
                        params={
                            "active": "true",
                            "closed": "false",
                            "limit": 100,
                            "tag_slug": "crypto",
                        },
                        timeout=8.0,
                    )
                    if resp.status_code != 200:
                        raise RuntimeError(f"Gamma HTTP {resp.status_code}")

                    events = resp.json()
                    found_any = False
                    now = time.time()

                    for ev in events:
                        title = ev.get("title") or ""
                        if "up or down" not in title.lower():
                            continue
                        mkt_id = self._match_market_id(title)
                        if not mkt_id:
                            continue
                        markets = ev.get("markets") or []
                        if not markets:
                            continue
                        mkt = markets[0]
                        clob_ids_raw = mkt.get("clobTokenIds")
                        outcomes_raw = mkt.get("outcomes")
                        if isinstance(clob_ids_raw, str):
                            clob_ids = json.loads(clob_ids_raw)
                        else:
                            clob_ids = clob_ids_raw or []
                        if isinstance(outcomes_raw, str):
                            outcomes = json.loads(outcomes_raw)
                        else:
                            outcomes = outcomes_raw or []

                        if len(clob_ids) < 2 or len(outcomes) < 2:
                            continue

                        up_idx = 0 if "up" in str(outcomes[0]).lower() else 1
                        dn_idx = 1 - up_idx
                        up_tok = str(clob_ids[up_idx])
                        dn_tok = str(clob_ids[dn_idx])

                        # Fetch CLOB books for UP and DOWN tokens
                        r_up, r_dn = await asyncio.gather(
                            client.get(POLY_CLOB_BOOK, params={"token_id": up_tok}, timeout=5.0),
                            client.get(POLY_CLOB_BOOK, params={"token_id": dn_tok}, timeout=5.0),
                        )
                        if r_up.status_code == 200 and r_dn.status_code == 200:
                            b_up, a_up, lvls_up = self._parse_poly_book(r_up.json())
                            b_dn, a_dn, lvls_dn = self._parse_poly_book(r_dn.json())

                            end_iso = mkt.get("endDate") or ev.get("endDate")
                            end_ts = now + 300.0
                            if end_iso:
                                try:
                                    from datetime import datetime
                                    end_ts = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).timestamp()
                                except Exception:
                                    pass

                            # Only keep if still active
                            if end_ts > now:
                                self.poly_books[mkt_id] = LiveBookSnapshot(
                                    market_id=mkt_id,
                                    question=title,
                                    strike=None,
                                    end_ts=end_ts,
                                    up_token_id=up_tok,
                                    down_token_id=dn_tok,
                                    ask_up=a_up,
                                    bid_up=b_up,
                                    ask_down=a_dn,
                                    bid_down=b_dn,
                                    asks_up_levels=lvls_up,
                                    asks_down_levels=lvls_dn,
                                    updated_at=now,
                                )
                                found_any = True

                    self.poly_connected = True
                    self.poly_last_ts = now
                    self.poly_error = "" if found_any else "No active 5m/15m Up/Down events matched"
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.poly_connected = False
                    self.poly_error = str(exc)[:80]

                await asyncio.sleep(2.5)
