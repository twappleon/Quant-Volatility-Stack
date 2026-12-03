"""
Quant Volatility Stack — Live Market Data Feeds (Shadow Mode v2)
1. Multi-Exchange Spot Feed: Binance Vision / Binance.com REST warmup + Binance WS with automatic Coinbase WS failover
2. Exact Strike K Lookup: Fetches the 1m candle open price at Polymarket contract start_ts
3. Polymarket Gamma API active 5m/15m discovery + CLOB WebSocket (wss://ws-subscriptions-clob.polymarket.com/ws/market)
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
import websockets


BINANCE_VISION_KLINES = "https://data-api.binance.vision/api/v3/klines"
BINANCE_REST_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_WS_STREAM = (
    "wss://stream.binance.com:9443/stream?streams="
    "btcusdt@trade/ethusdt@trade/solusdt@trade/xrpusdt@trade"
)

COINBASE_REST_CANDLES = "https://api.exchange.coinbase.com/products/{pair}/candles"
COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"

POLY_GAMMA_EVENTS = "https://gamma-api.polymarket.com/events"
POLY_CLOB_BOOK = "https://clob.polymarket.com/book"
POLY_CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

SYMBOL_TO_BINANCE = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "XRP": "XRPUSDT",
}

SYMBOL_TO_COINBASE = {
    "BTC": "BTC-USD",
    "ETH": "ETH-USD",
    "SOL": "SOL-USD",
    "XRP": "XRP-USD",
}


@dataclass
class LiveBookSnapshot:
    market_id: str
    question: str
    strike: float | None
    start_ts: float
    end_ts: float
    up_token_id: str
    down_token_id: str
    ask_up: float
    bid_up: float
    ask_down: float
    bid_down: float
    condition_id: str = ""
    asks_up_levels: list[tuple[float, float]] = field(default_factory=list)
    asks_down_levels: list[tuple[float, float]] = field(default_factory=list)
    updated_at: float = 0.0


class LiveFeedManager:
    def __init__(self) -> None:
        self.spot_prices: dict[str, float] = {}
        self.spot_history: dict[str, list[float]] = {s: [] for s in SYMBOL_TO_BINANCE}
        self.spot_source: str = "offline"
        self.poly_books: dict[str, LiveBookSnapshot] = {}

        self._strike_cache: dict[tuple[str, int], float] = {}
        self._token_to_market: dict[str, tuple[str, str]] = {}  # token_id -> (market_id, "UP"|"DOWN")
        self._subscribed_tokens: set[str] = set()

        self.binance_connected: bool = False
        self.binance_last_ts: float = 0.0
        self.binance_error: str = ""

        self.poly_connected: bool = False
        self.poly_ws_connected: bool = False
        self.poly_last_ts: float = 0.0
        self.poly_error: str = ""

        self._running: bool = False
        self._tasks: list[asyncio.Task[Any]] = []

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._spot_loop()),
            asyncio.create_task(self._polymarket_discovery_loop()),
            asyncio.create_task(self._polymarket_ws_loop()),
        ]

    def stop(self) -> None:
        self._running = False
        self.binance_connected = False
        self.poly_connected = False
        self.poly_ws_connected = False
        self.spot_source = "offline"
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()

    def _record_spot_tick(self, sym: str, px: float, now: float, last_append: dict[str, float]) -> None:
        self.spot_prices[sym] = px
        self.binance_last_ts = now
        if now - last_append.get(sym, 0.0) >= 1.0:
            hist = self.spot_history.setdefault(sym, [])
            hist.append(px)
            if len(hist) > 1200:
                del hist[: len(hist) - 1200]
            last_append[sym] = now

    async def _warmup_spot_klines(self, client: httpx.AsyncClient) -> None:
        """Fetch 1m klines (last 60m) via Binance Vision -> Binance.com -> Coinbase fallback."""
        for sym, pair in SYMBOL_TO_BINANCE.items():
            closes: list[float] = []
            for url in (BINANCE_VISION_KLINES, BINANCE_REST_KLINES):
                try:
                    resp = await client.get(url, params={"symbol": pair, "interval": "1m", "limit": 60}, timeout=6.0)
                    if resp.status_code == 200:
                        closes = [float(r[4]) for r in resp.json()]
                        if closes:
                            break
                except Exception:
                    continue

            if not closes:
                cb_pair = SYMBOL_TO_COINBASE[sym]
                try:
                    resp = await client.get(
                        COINBASE_REST_CANDLES.format(pair=cb_pair),
                        params={"granularity": 60},
                        timeout=6.0,
                    )
                    if resp.status_code == 200:
                        # Coinbase returns newest first: [time, low, high, open, close, vol]
                        rows = list(reversed(resp.json()[:60]))
                        closes = [float(r[4]) for r in rows]
                except Exception as exc:
                    self.binance_error = f"warmup {sym}: {str(exc)[:40]}"

            if closes:
                expanded: list[float] = []
                for i in range(len(closes) - 1):
                    c0, c1 = closes[i], closes[i + 1]
                    for k in range(15):
                        expanded.append(c0 + (c1 - c0) * (k / 15.0))
                expanded.append(closes[-1])
                self.spot_history[sym] = expanded[-900:]
                self.spot_prices[sym] = closes[-1]
                self.binance_last_ts = time.time()

    async def _fetch_exact_strike(self, client: httpx.AsyncClient, sym: str, start_ts: float) -> float | None:
        """Fetch exact 1m candle open price at contract start_ts for accurate Strike K."""
        minute_ts = int(start_ts // 60) * 60
        cache_key = (sym, minute_ts)
        if cache_key in self._strike_cache:
            return self._strike_cache[cache_key]

        pair = SYMBOL_TO_BINANCE.get(sym)
        if not pair:
            return None

        start_ms = minute_ts * 1000
        for url in (BINANCE_VISION_KLINES, BINANCE_REST_KLINES):
            try:
                resp = await client.get(
                    url,
                    params={"symbol": pair, "interval": "1m", "startTime": start_ms, "limit": 1},
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    rows = resp.json()
                    if rows:
                        open_px = float(rows[0][1])
                        self._strike_cache[cache_key] = open_px
                        return open_px
            except Exception:
                continue

        # Coinbase fallback
        cb_pair = SYMBOL_TO_COINBASE.get(sym)
        if cb_pair:
            try:
                start_iso = datetime.fromtimestamp(minute_ts).isoformat() + "Z"
                end_iso = datetime.fromtimestamp(minute_ts + 60).isoformat() + "Z"
                resp = await client.get(
                    COINBASE_REST_CANDLES.format(pair=cb_pair),
                    params={"granularity": 60, "start": start_iso, "end": end_iso},
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    rows = resp.json()
                    if rows:
                        open_px = float(rows[-1][3])
                        self._strike_cache[cache_key] = open_px
                        return open_px
            except Exception:
                pass
        return None

    async def _run_binance_ws(self, last_append: dict[str, float]) -> None:
        async with websockets.connect(BINANCE_WS_STREAM, ping_interval=20, open_timeout=6) as ws:
            self.binance_connected = True
            self.spot_source = "binance"
            self.binance_error = ""
            async for raw in ws:
                if not self._running:
                    break
                msg = json.loads(raw)
                data = msg.get("data", {})
                pair = data.get("s", "")
                px_str = data.get("p")
                if pair and px_str:
                    sym = pair.replace("USDT", "")
                    self._record_spot_tick(sym, float(px_str), time.time(), last_append)

    async def _run_coinbase_ws(self, last_append: dict[str, float]) -> None:
        async with websockets.connect(COINBASE_WS_URL, ping_interval=20, open_timeout=6) as ws:
            sub = {
                "type": "subscribe",
                "product_ids": list(SYMBOL_TO_COINBASE.values()),
                "channels": ["ticker"],
            }
            await ws.send(json.dumps(sub))
            self.binance_connected = True
            self.spot_source = "coinbase"
            self.binance_error = ""
            async for raw in ws:
                if not self._running:
                    break
                msg = json.loads(raw)
                if msg.get("type") != "ticker":
                    continue
                prod = msg.get("product_id", "")
                px_str = msg.get("price")
                if prod and px_str:
                    sym = prod.split("-")[0]
                    self._record_spot_tick(sym, float(px_str), time.time(), last_append)

    async def _poll_rest_spot_once(self, client: httpx.AsyncClient, last_append: dict[str, float]) -> bool:
        """Fallback 1s REST poller via Binance Vision when WebSocket handshakes are blocked."""
        try:
            resp = await client.get(
                "https://data-api.binance.vision/api/v3/ticker/price",
                params={"symbols": '["BTCUSDT","ETHUSDT","SOLUSDT","XRPUSDT"]'},
                timeout=4.0,
            )
            if resp.status_code == 200:
                now = time.time()
                for item in resp.json():
                    sym = item["symbol"].replace("USDT", "")
                    self._record_spot_tick(sym, float(item["price"]), now, last_append)
                self.binance_connected = True
                self.spot_source = "binance_rest"
                self.binance_error = ""
                return True
        except Exception as exc:
            self.binance_error = str(exc)[:60]
        return False

    async def _spot_loop(self) -> None:
        async with httpx.AsyncClient() as client:
            await self._warmup_spot_klines(client)

            last_append: dict[str, float] = {}
            ws_failures = 0
            use_coinbase = False
            while self._running:
                if ws_failures >= 2:
                    # Use reliable 1s Binance Vision REST polling if WSS is blocked
                    await self._poll_rest_spot_once(client, last_append)
                    await asyncio.sleep(1.0)
                    continue
                try:
                    if not use_coinbase:
                        await self._run_binance_ws(last_append)
                    else:
                        await self._run_coinbase_ws(last_append)
                    ws_failures = 0
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    ws_failures += 1
                    self.binance_connected = False
                    self.spot_source = "offline"
                    self.binance_error = str(exc)[:60]
                    use_coinbase = not use_coinbase
                    await asyncio.sleep(1.0)

    @staticmethod
    def _parse_poly_book(raw_book: dict[str, Any]) -> tuple[float, float, list[tuple[float, float]]]:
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
    def _match_market_id(title: str, horizon_tag: str | None = None) -> str | None:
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
        if horizon_tag == "15m" or "15m" in t or "15 min" in t or "15-minute" in t:
            if sym in ("BTC", "ETH", "SOL"):
                return f"{sym}-15M"
        if horizon_tag == "5m" or "5m" in t or "5 min" in t or "5-minute" in t:
            if sym in ("BTC", "XRP"):
                return f"{sym}-5M"
        return None

    async def _polymarket_discovery_loop(self) -> None:
        """Discover active 5m/15m Polymarket events, resolve exact Strike K, and seed initial CLOB books."""
        async with httpx.AsyncClient() as client:
            while self._running:
                try:
                    # Query both 5m and 15m tags directly from Polymarket Gamma API
                    r_15m, r_5m = await asyncio.gather(
                        client.get(
                            POLY_GAMMA_EVENTS,
                            params={"active": "true", "closed": "false", "limit": 40, "tag_slug": "15m"},
                            timeout=8.0,
                        ),
                        client.get(
                            POLY_GAMMA_EVENTS,
                            params={"active": "true", "closed": "false", "limit": 40, "tag_slug": "5m"},
                            timeout=8.0,
                        ),
                    )
                    if r_15m.status_code != 200 and r_5m.status_code != 200:
                        raise RuntimeError(f"Gamma HTTP {r_15m.status_code}/{r_5m.status_code}")

                    tagged_events: list[tuple[dict[str, Any], str]] = []
                    if r_15m.status_code == 200:
                        tagged_events.extend((ev, "15m") for ev in r_15m.json())
                    if r_5m.status_code == 200:
                        tagged_events.extend((ev, "5m") for ev in r_5m.json())

                    found_any = False
                    now = time.time()
                    new_token_map: dict[str, tuple[str, str]] = {}

                    for ev, h_tag in tagged_events:
                        title = ev.get("title") or ""
                        if "up or down" not in title.lower():
                            continue
                        mkt_id = self._match_market_id(title, horizon_tag=h_tag)
                        if not mkt_id:
                            continue
                        markets = ev.get("markets") or []
                        if not markets:
                            continue
                        mkt = markets[0]
                        clob_ids_raw = mkt.get("clobTokenIds")
                        outcomes_raw = mkt.get("outcomes")
                        clob_ids = json.loads(clob_ids_raw) if isinstance(clob_ids_raw, str) else (clob_ids_raw or [])
                        outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else (outcomes_raw or [])
                        if len(clob_ids) < 2 or len(outcomes) < 2:
                            continue

                        up_idx = 0 if "up" in str(outcomes[0]).lower() else 1
                        dn_idx = 1 - up_idx
                        up_tok = str(clob_ids[up_idx])
                        dn_tok = str(clob_ids[dn_idx])
                        new_token_map[up_tok] = (mkt_id, "UP")
                        new_token_map[dn_tok] = (mkt_id, "DOWN")

                        end_iso = mkt.get("endDate") or ev.get("endDate")
                        end_ts = now + 300.0
                        if end_iso:
                            try:
                                end_ts = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).timestamp()
                            except Exception:
                                pass

                        horizon = 900.0 if "15M" in mkt_id else 300.0
                        if end_ts <= now or (end_ts - now) > horizon + 120.0:
                            continue

                        start_iso = mkt.get("eventStartTime") or ev.get("startDate")
                        start_ts = end_ts - horizon
                        if start_iso:
                            try:
                                start_ts = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).timestamp()
                            except Exception:
                                pass

                        sym = mkt_id.split("-")[0]
                        strike_px = await self._fetch_exact_strike(client, sym, start_ts)

                        # Seed initial book via REST if not yet updated by WS
                        existing = self.poly_books.get(mkt_id)
                        if not existing or existing.up_token_id != up_tok:
                            r_up, r_dn = await asyncio.gather(
                                client.get(POLY_CLOB_BOOK, params={"token_id": up_tok}, timeout=5.0),
                                client.get(POLY_CLOB_BOOK, params={"token_id": dn_tok}, timeout=5.0),
                            )
                            if r_up.status_code == 200 and r_dn.status_code == 200:
                                b_up, a_up, lvls_up = self._parse_poly_book(r_up.json())
                                b_dn, a_dn, lvls_dn = self._parse_poly_book(r_dn.json())
                                self.poly_books[mkt_id] = LiveBookSnapshot(
                                    market_id=mkt_id,
                                    question=title,
                                    strike=strike_px,
                                    start_ts=start_ts,
                                    end_ts=end_ts,
                                    up_token_id=up_tok,
                                    down_token_id=dn_tok,
                                    ask_up=a_up,
                                    bid_up=b_up,
                                    ask_down=a_dn,
                                    bid_down=b_dn,
                                    condition_id=str(mkt.get("conditionId") or ""),
                                    asks_up_levels=lvls_up,
                                    asks_down_levels=lvls_dn,
                                    updated_at=now,
                                )
                        elif strike_px is not None and existing.strike is None:
                            existing.strike = strike_px

                        found_any = True

                    self._token_to_market = new_token_map
                    self.poly_connected = True
                    self.poly_last_ts = now
                    self.poly_error = "" if found_any else "No active 5m/15m Up/Down events matched"
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.poly_connected = False
                    self.poly_error = str(exc)[:60]

                await asyncio.sleep(8.0)

    def _apply_clob_ws_message(self, payload: dict[str, Any]) -> None:
        event_type = payload.get("event_type")
        asset_id = str(payload.get("asset_id") or "")
        if not asset_id or asset_id not in self._token_to_market:
            return
        mkt_id, side = self._token_to_market[asset_id]
        book = self.poly_books.get(mkt_id)
        if not book:
            return

        now = time.time()
        if event_type == "book":
            best_bid, best_ask, ask_lvls = self._parse_poly_book(payload)
            if side == "UP":
                book.bid_up = best_bid
                book.ask_up = best_ask
                book.asks_up_levels = ask_lvls
            else:
                book.bid_down = best_bid
                book.ask_down = best_ask
                book.asks_down_levels = ask_lvls
            book.updated_at = now
        elif event_type == "best_bid_ask":
            if payload.get("best_ask"):
                ask_px = float(payload["best_ask"])
                if side == "UP":
                    book.ask_up = ask_px
                else:
                    book.ask_down = ask_px
            if payload.get("best_bid"):
                bid_px = float(payload["best_bid"])
                if side == "UP":
                    book.bid_up = bid_px
                else:
                    book.bid_down = bid_px
            book.updated_at = now

    async def _polymarket_ws_loop(self) -> None:
        """Real-time CLOB WebSocket for <50ms L2 orderbook updates."""
        while self._running:
            tokens = list(self._token_to_market.keys())
            if not tokens:
                await asyncio.sleep(1.5)
                continue
            try:
                async with websockets.connect(POLY_CLOB_WS, ping_interval=20, open_timeout=8) as ws:
                    await ws.send(json.dumps({"assets_ids": tokens, "type": "market"}))
                    self._subscribed_tokens = set(tokens)
                    self.poly_ws_connected = True

                    async for raw in ws:
                        if not self._running:
                            break
                        current_tokens = set(self._token_to_market.keys())
                        if current_tokens != self._subscribed_tokens and current_tokens:
                            # Resubscribe when 5m/15m epoch rolls over
                            break

                        data = json.loads(raw)
                        if isinstance(data, list):
                            for item in data:
                                if isinstance(item, dict):
                                    self._apply_clob_ws_message(item)
                        elif isinstance(data, dict):
                            self._apply_clob_ws_message(data)
            except asyncio.CancelledError:
                break
            except Exception:
                self.poly_ws_connected = False
                await asyncio.sleep(2.5)
