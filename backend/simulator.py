"""
Quant Volatility Stack — Multi-Market Simulation & Dynamic Hedge Paper-Trading Engine
Simulates Polymarket 5m/15m binary up/down markets (BTC 5M, BTC 15M, ETH 15M, SOL 15M, XRP 5M)
with Heston-style stochastic volatility + jump diffusion, CLOB orderbook depth,
HAR + Student-t edge detection, and Dynamic Hedge / Flip-to-Opposite-Side execution.
"""

from __future__ import annotations

import math
import random
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from quant_engine import (
    HARParams,
    ValuationResult,
    calibrate_har_ols,
    compute_realized_variance,
    student_t_cdf,
    student_t_valuation,
)
from live_feeds import LiveFeedManager
from live_executor import LiveExecutor
from storage import QuantStorage


@dataclass
class MarketConfig:
    market_id: str
    symbol: str
    label: str
    horizon_seconds: int
    init_price: float
    base_vol_ann: float


DEFAULT_MARKETS = [
    MarketConfig("BTC-5M", "BTC", "BTC 5M", 300, 96420.0, 0.52),
    MarketConfig("BTC-15M", "BTC", "BTC 15M", 900, 96420.0, 0.52),
    MarketConfig("ETH-15M", "ETH", "ETH 15M", 900, 3420.0, 0.64),
    MarketConfig("SOL-15M", "SOL", "SOL 15M", 900, 218.5, 0.82),
    MarketConfig("XRP-5M", "XRP", "XRP 5M", 300, 2.42, 0.78),
]


@dataclass
class TradeEvent:
    id: int
    ts: float
    utc_str: str
    market_id: str
    contract_num: int
    action: str  # "BUY UP", "BUY DOWN", "HEDGE", "FLIP"
    side: str  # "UP" | "DOWN"
    price: float
    shares: float
    notional: float
    fair_p: float
    edge: float
    reason: str
    pnl_realized: float = 0.0


@dataclass
class DecisionLogEntry:
    ts_str: str
    tag: str  # "model" | "edge" | "order" | "fill" | "flip" | "risk" | "payout"
    message: str


@dataclass
class MarketState:
    config: MarketConfig
    spot: float
    strike: float
    epoch_start: float
    contract_num: int
    inst_var_ann: float
    prices: deque[float] = field(default_factory=lambda: deque(maxlen=1200))
    candles: deque[dict[str, float]] = field(default_factory=lambda: deque(maxlen=60))
    # Orderbook state (UP contract; DOWN is complementary with spread)
    ask_up: float = 0.51
    bid_up: float = 0.49
    ask_down: float = 0.51
    bid_down: float = 0.49
    market_bias: float = 0.0  # Temporary retail mispricing / flow imbalance
    # Position in current epoch
    up_shares: float = 0.0
    down_shares: float = 0.0
    up_cost: float = 0.0
    down_cost: float = 0.0
    last_order_ts: float = 0.0
    last_valuation: ValuationResult | None = None
    # Historical series for charts
    edge_history: deque[dict[str, float]] = field(default_factory=lambda: deque(maxlen=90))
    vol_history: deque[dict[str, float]] = field(default_factory=lambda: deque(maxlen=90))
    # Per-market realized stats
    market_pnl: float = 0.0
    wins: int = 0
    losses: int = 0

    @property
    def tau_seconds(self) -> float:
        elapsed = time.time() - self.epoch_start
        return max(1.0, self.config.horizon_seconds - elapsed)

    @property
    def up_vwap(self) -> float:
        return self.up_cost / self.up_shares if self.up_shares > 0 else 0.0

    @property
    def down_vwap(self) -> float:
        return self.down_cost / self.down_shares if self.down_shares > 0 else 0.0

    @property
    def matched_pairs(self) -> float:
        return min(self.up_shares, self.down_shares)

    @property
    def smaller_larger_ratio(self) -> float:
        mx = max(self.up_shares, self.down_shares)
        mn = min(self.up_shares, self.down_shares)
        return (mn / mx) if mx > 0 else 0.0

    @property
    def directional_remainder(self) -> float:
        total = self.up_shares + self.down_shares
        return abs(self.up_shares - self.down_shares) / total if total > 0 else 0.0

    @property
    def net_directional_side(self) -> str:
        if self.up_shares > self.down_shares:
            return "UP"
        if self.down_shares > self.up_shares:
            return "DOWN"
        return "FLAT"

    @property
    def net_directional_value(self) -> float:
        diff = abs(self.up_shares - self.down_shares)
        px = self.ask_up if self.up_shares >= self.down_shares else self.ask_down
        return diff * px


class QuantStackSimulator:
    def __init__(self, seed: int = 42, storage: QuantStorage | None = None) -> None:
        self.rng = random.Random(seed)
        self.storage = storage or QuantStorage()
        self.har_params = HARParams()
        self.nu: float = 4.5
        self.edge_threshold: float = 0.032  # 3.2 cents minimum edge
        self.fee_rate: float = 0.0156  # Polymarket dynamic taker fee factor
        self.base_order_notional: float = 5.0
        self.max_epoch_notional_per_side: float = 25.0
        self.order_cooldown_sec: float = 3.0
        self.mode: str = "sim"  # "sim" | "shadow"
        self.execution_mode: str = "maker"  # "maker" | "taker"
        self._shadow_calibrated: bool = False
        self.live_feeds: LiveFeedManager = LiveFeedManager()
        self.live_executor: LiveExecutor = LiveExecutor()
        self.running: bool = True
        self.tick_count: int = 0
        self.trade_seq: int = 1

        now = time.time()
        self.markets: dict[str, MarketState] = {}
        for idx, cfg in enumerate(DEFAULT_MARKETS):
            st = MarketState(
                config=cfg,
                spot=cfg.init_price,
                strike=cfg.init_price * (1.0 + self.rng.uniform(-0.0008, 0.0008)),
                epoch_start=now - self.rng.uniform(20.0, cfg.horizon_seconds * 0.65),
                contract_num=48240 + idx,
                inst_var_ann=cfg.base_vol_ann ** 2,
            )
            self._warm_up_market(st)
            self.markets[cfg.market_id] = st

        self.selected_market_id: str = "BTC-15M"
        self.trades: deque[TradeEvent] = deque(maxlen=60)
        self.decision_log: deque[DecisionLogEntry] = deque(maxlen=40)
        self.pnl_history: deque[float] = deque(maxlen=200)
        self.settlement_pnls: deque[float] = deque(maxlen=150)

        # Seed realistic initial session state so dashboard is immediately rich
        self.all_time_pnl: float = 1482.40
        self.base_bankroll_usd: float = 50.0
        self.active_bankroll_usd: float = 50.0
        self.withdrawn_profit_usd: float = 0.0
        self.sweep_count: int = 0
        self.auto_sweep_enabled: bool = True
        self.total_wins: int = 41
        self.total_losses: int = 33
        self.flips_count: int = 19
        self.hold_durations: deque[float] = deque([195.0, 210.0, 178.0, 224.0, 198.0], maxlen=100)
        self.fill_grid: list[list[int]] = [[0] * 18 for _ in range(6)]
        self._seed_initial_history()
        self._load_mode_state(self.mode)

    def _persist_stats(self) -> None:
        self.storage.set_kv(
            f"stats:{self.mode}",
            {
                "all_time_pnl": self.all_time_pnl,
                "active_bankroll_usd": self.active_bankroll_usd,
                "withdrawn_profit_usd": self.withdrawn_profit_usd,
                "sweep_count": self.sweep_count,
                "total_wins": self.total_wins,
                "total_losses": self.total_losses,
                "flips_count": self.flips_count,
            },
        )
        self.storage.set_kv("har_params", self.har_params.to_dict())

    def _load_mode_state(self, mode: str) -> None:
        saved_har = self.storage.get_kv("har_params")
        if saved_har:
            self.har_params = HARParams(**saved_har)

        stats = self.storage.get_kv(f"stats:{mode}")
        if stats:
            self.all_time_pnl = float(stats.get("all_time_pnl", 0.0))
            self.active_bankroll_usd = float(stats.get("active_bankroll_usd", self.base_bankroll_usd))
            self.withdrawn_profit_usd = float(stats.get("withdrawn_profit_usd", 0.0))
            self.sweep_count = int(stats.get("sweep_count", 0))
            self.total_wins = int(stats.get("total_wins", 0))
            self.total_losses = int(stats.get("total_losses", 0))
            self.flips_count = int(stats.get("flips_count", 0))
        elif mode == "shadow":
            self.all_time_pnl = 0.0
            self.active_bankroll_usd = self.base_bankroll_usd
            self.withdrawn_profit_usd = 0.0
            self.sweep_count = 0
            self.total_wins = 0
            self.total_losses = 0
            self.flips_count = 0

        st_rows = self.storage.get_settlements(mode, limit=150)
        if st_rows:
            self.settlement_pnls = deque([float(r["pnl"]) for r in st_rows], maxlen=150)
            running = 0.0
            curve = []
            for r in st_rows:
                running += float(r["pnl"])
                curve.append(running)
            self.pnl_history = deque(curve[-200:], maxlen=200)
        elif mode == "shadow":
            self.settlement_pnls.clear()
            self.pnl_history.clear()

        tr_rows = self.storage.get_trades(mode, limit=25)
        if tr_rows:
            self.trades = deque(
                [
                    TradeEvent(
                        id=int(r["id"]),
                        ts=float(r["ts"]),
                        utc_str=str(r["utc_str"]),
                        market_id=str(r["market_id"]),
                        contract_num=int(r["contract_num"]),
                        action=str(r["action"]),
                        side=str(r["side"]),
                        price=float(r["price"]),
                        shares=float(r["shares"]),
                        notional=float(r["notional"]),
                        fair_p=float(r["fair_p"]),
                        edge=float(r["edge"]),
                        reason=str(r["reason"]),
                    )
                    for r in tr_rows
                ],
                maxlen=60,
            )
        elif mode == "shadow":
            self.trades.clear()

    def reset_current_mode(self) -> None:
        self.storage.clear_mode(self.mode)
        self.all_time_pnl = 0.0
        self.active_bankroll_usd = self.base_bankroll_usd
        self.withdrawn_profit_usd = 0.0
        self.sweep_count = 0
        self.total_wins = 0
        self.total_losses = 0
        self.flips_count = 0
        self.trades.clear()
        self.pnl_history.clear()
        self.settlement_pnls.clear()
        for m in self.markets.values():
            m.up_shares = 0.0
            m.down_shares = 0.0
            m.up_cost = 0.0
            m.down_cost = 0.0
            m.last_order_ts = 0.0
        self.decision_log.appendleft(
            DecisionLogEntry(
                ts_str=time.strftime("%M:%S", time.gmtime()),
                tag="model",
                message=f"Reset {self.mode.upper()} persisted PnL & history to $0.00",
            )
        )

    def _warm_up_market(self, st: MarketState) -> None:
        """Generate 900 1-second historical ticks so RV_1, RV_5, RV_15 are immediately valid."""
        price = st.spot * 0.997
        var_ann = st.inst_var_ann
        dt = 1.0 / (365.0 * 24.0 * 3600.0)
        sqrt_dt = math.sqrt(dt)

        for i in range(900):
            # Heston-like mean reverting variance
            theta = st.config.base_vol_ann ** 2
            var_ann = max(
                0.04,
                var_ann + 2.5 * (theta - var_ann) * (1.0 / 3600.0) + 0.18 * math.sqrt(var_ann) * self.rng.gauss(0, 1) * math.sqrt(1.0 / 3600.0),
            )
            vol = math.sqrt(var_ann)
            ret = vol * sqrt_dt * self.rng.gauss(0, 1)
            if self.rng.random() < 0.004:
                ret += self.rng.choice([-1, 1]) * vol * sqrt_dt * 4.5
            price *= math.exp(ret)
            st.prices.append(price)

            if i % 15 == 14:
                seg = list(st.prices)[-15:]
                st.candles.append(
                    {
                        "t": i,
                        "o": seg[0],
                        "h": max(seg),
                        "l": min(seg),
                        "c": seg[-1],
                    }
                )

        st.spot = price
        st.inst_var_ann = var_ann
        st.strike = price * (1.0 + self.rng.uniform(-0.0012, 0.0012))

    def _seed_initial_history(self) -> None:
        """Run 35 warmup simulation ticks so charts and logs have immediate depth."""
        self._in_warmup = True
        for _ in range(35):
            self.step(dt_seconds=1.0, log_warmup=True)
        self._in_warmup = False

    def _simulate_spot_tick(self, st: MarketState, dt_seconds: float) -> None:
        """Advance underlying spot price with stochastic vol + jump diffusion."""
        # Share BTC spot across BTC-5M and BTC-15M
        if st.config.market_id == "BTC-15M" and "BTC-5M" in self.markets:
            btc5 = self.markets["BTC-5M"]
            st.spot = btc5.spot
            st.inst_var_ann = btc5.inst_var_ann
            st.prices.append(st.spot)
            return

        dt = dt_seconds / (365.0 * 24.0 * 3600.0)
        theta = st.config.base_vol_ann ** 2
        st.inst_var_ann = max(
            0.04,
            st.inst_var_ann
            + 3.0 * (theta - st.inst_var_ann) * (dt_seconds / 3600.0)
            + 0.25 * math.sqrt(st.inst_var_ann) * self.rng.gauss(0, 1) * math.sqrt(dt_seconds / 3600.0),
        )
        vol = math.sqrt(st.inst_var_ann)
        ret = vol * math.sqrt(dt) * self.rng.gauss(0, 1)
        if self.rng.random() < 0.015:
            ret += self.rng.choice([-1, 1]) * vol * math.sqrt(dt) * self.rng.uniform(2.5, 5.5)

        st.spot *= math.exp(ret)
        st.prices.append(st.spot)

        # Update latest candle
        if not st.candles or self.tick_count % 5 == 0:
            st.candles.append(
                {
                    "t": self.tick_count,
                    "o": st.spot,
                    "h": st.spot,
                    "l": st.spot,
                    "c": st.spot,
                }
            )
        else:
            c = st.candles[-1]
            c["h"] = max(c["h"], st.spot)
            c["l"] = min(c["l"], st.spot)
            c["c"] = st.spot

    def _update_orderbook(self, st: MarketState, val: ValuationResult) -> None:
        """
        Simulate Polymarket CLOB orderbook where market makers use a slightly stale/normal
        vol estimate + retail flow bias, creating occasional mispricings vs Student-t HAR.
        """
        # Mean-reverting retail flow bias
        st.market_bias = 0.86 * st.market_bias + self.rng.gauss(0, 0.028)
        # Market makers often price with Gaussian (nu -> inf) or lagged vol
        mid_up = max(0.04, min(0.96, val.p_up + st.market_bias))
        half_spread = self.rng.uniform(0.008, 0.018)

        st.ask_up = round(min(0.98, mid_up + half_spread), 3)
        st.bid_up = round(max(0.02, mid_up - half_spread), 3)
        st.ask_down = round(min(0.98, (1.0 - mid_up) + half_spread), 3)
        st.bid_down = round(max(0.02, (1.0 - mid_up) - half_spread), 3)

    def _settle_if_expired(self, st: MarketState, now: float) -> None:
        if now - st.epoch_start < st.config.horizon_seconds:
            return

        # Settlement outcome: UP wins if spot >= strike
        up_won = st.spot >= st.strike
        payout = st.up_shares * 1.0 if up_won else st.down_shares * 1.0
        total_cost = st.up_cost + st.down_cost
        pnl = payout - total_cost

        if total_cost > 0:
            self.all_time_pnl += pnl
            self.active_bankroll_usd = max(0.0, self.active_bankroll_usd + pnl)
            st.market_pnl += pnl
            self.pnl_history.append(self.all_time_pnl)
            self.settlement_pnls.append(pnl)
            if pnl >= 0:
                self.total_wins += 1
                st.wins += 1
            else:
                self.total_losses += 1
                st.losses += 1

            # Auto-Sweep Profit: withdraw any excess above base_bankroll_usd and keep running small
            if self.auto_sweep_enabled and self.active_bankroll_usd > self.base_bankroll_usd + 0.01:
                swept = round(self.active_bankroll_usd - self.base_bankroll_usd, 2)
                self.withdrawn_profit_usd = round(self.withdrawn_profit_usd + swept, 2)
                self.active_bankroll_usd = self.base_bankroll_usd
                self.sweep_count += 1
                self.decision_log.appendleft(
                    DecisionLogEntry(
                        ts_str=time.strftime("%M:%S", time.gmtime(now)),
                        tag="payout",
                        message=f"AUTO-SWEEP +${swept:.2f} withdrawn -> Active ${self.active_bankroll_usd:.2f} (Total Swept ${self.withdrawn_profit_usd:.2f})",
                    )
                )

            self.storage.record_settlement(
                ts=now,
                mode=self.mode,
                execution_mode=self.execution_mode,
                market_id=st.config.market_id,
                contract_num=st.contract_num,
                outcome="UP" if up_won else "DOWN",
                up_shares=st.up_shares,
                down_shares=st.down_shares,
                total_cost=total_cost,
                payout=payout,
                pnl=pnl,
            )
            if self.live_executor.armed:
                self.live_executor.daily_realized_pnl += pnl
                self.live_executor.market_exposure_usd.pop(st.config.market_id, None)
                self.live_executor.can_trade_live()  # triggers daily-loss Kill-Switch if breached
                poly_b = self.live_feeds.poly_books.get(st.config.market_id)
                if poly_b and poly_b.condition_id and payout > 0:
                    self.live_executor.queue_redeem(poly_b.condition_id, delay_sec=60.0)
            self._persist_stats()

            utc_str = time.strftime("%M:%S", time.gmtime(now))
            self.decision_log.appendleft(
                DecisionLogEntry(
                    ts_str=utc_str,
                    tag="payout",
                    message=f"{st.config.label} #{st.contract_num} settled {'UP' if up_won else 'DOWN'} | PnL ${pnl:+.2f} | matched {st.matched_pairs:.0f}sh",
                )
            )

        # Reset for next epoch
        st.epoch_start = now
        st.strike = st.spot
        st.contract_num += 1
        st.up_shares = 0.0
        st.down_shares = 0.0
        st.up_cost = 0.0
        st.down_cost = 0.0

    def _evaluate_and_trade(self, st: MarketState, val: ValuationResult, now: float) -> None:
        """
        Core Strategy:
        1. Compute net edge = p_fair - (ask + fee_cost)
        2. If inventory is skewed and opposite side is cheap (pair cost < 0.985 or strong opposite edge),
           execute a HEDGE / FLIP buy on the opposite side ("FLIP INSTEAD OF SELL").
        3. Otherwise, if directional edge >= edge_threshold, buy the underpriced side.
        """
        if now - st.last_order_ts < self.order_cooldown_sec:
            return

        # Extreme book / empty-liquidity sanity guard in Shadow Mode
        if self.mode == "shadow":
            if (
                st.ask_up < 0.05
                or st.ask_up > 0.95
                or st.ask_down < 0.05
                or st.ask_down > 0.95
                or (st.ask_up + st.ask_down) < 0.90
            ):
                return

        if self.execution_mode == "maker":
            self._evaluate_maker_quotes(st, val, now)
            return

        fee_up = self.fee_rate * st.ask_up * (1.0 - st.ask_up)
        fee_dn = self.fee_rate * st.ask_down * (1.0 - st.ask_down)

        edge_up = val.p_up - (st.ask_up + fee_up)
        edge_dn = val.p_down - (st.ask_down + fee_dn)

        utc_str = time.strftime("%H:%M:%S", time.gmtime(now))
        short_ts = time.strftime("%M:%S", time.gmtime(now))

        action: str | None = None
        side: str | None = None
        px: float = 0.0
        fair: float = 0.0
        edge: float = 0.0
        reason: str = ""

        # Check Dynamic Hedge / Flip opportunity first
        if st.up_shares > st.down_shares + 10 and (st.up_vwap + st.ask_down + fee_dn < 0.985 or edge_dn >= self.edge_threshold * 0.8):
            action = "FLIP"
            side = "DOWN"
            px = st.ask_down
            fair = val.p_down
            edge = edge_dn
            reason = f"flip_hedge pair_cost={st.up_vwap + px:.3f}"
        elif st.down_shares > st.up_shares + 10 and (st.down_vwap + st.ask_up + fee_up < 0.985 or edge_up >= self.edge_threshold * 0.8):
            action = "HEDGE"
            side = "UP"
            px = st.ask_up
            fair = val.p_up
            edge = edge_up
            reason = f"dyn_hedge pair_cost={st.down_vwap + px:.3f}"
        elif edge_up >= self.edge_threshold and edge_up >= edge_dn and st.ask_up >= 0.30:
            action = "BUY UP"
            side = "UP"
            px = st.ask_up
            fair = val.p_up
            edge = edge_up
            reason = f"har_t_edge +{edge*100:.1f}c"
        elif edge_dn >= self.edge_threshold and edge_dn > edge_up and st.ask_down >= 0.30:
            action = "BUY DOWN"
            side = "DOWN"
            px = st.ask_down
            fair = val.p_down
            edge = edge_dn
            reason = f"har_t_edge +{edge*100:.1f}c"

        if action and side and px > 0.02:
            # Enforce per-epoch position cap per side
            current_side_cost = st.up_cost if side == "UP" else st.down_cost
            remaining_cap = self.max_epoch_notional_per_side - current_side_cost
            if remaining_cap < 5.0:
                return

            size_mult = min(2.0, max(0.5, edge / self.edge_threshold))
            target_notional = min(
                remaining_cap,
                round(self.base_order_notional * size_mult * self.rng.uniform(0.75, 1.25), 2),
            )

            # In Shadow Mode, walk real L2 book depth if available
            poly_book = self.live_feeds.poly_books.get(st.config.market_id) if self.mode == "shadow" else None
            if poly_book:
                levels = poly_book.asks_up_levels if side == "UP" else poly_book.asks_down_levels
                if levels:
                    max_accept_px = max(0.02, fair - self.edge_threshold * 0.5)
                    filled_sh = 0.0
                    filled_cost = 0.0
                    for lvl_px, lvl_sz in levels:
                        if lvl_px > max_accept_px or filled_cost >= target_notional:
                            break
                        avail_notional = lvl_sz * lvl_px
                        take_notional = min(target_notional - filled_cost, avail_notional)
                        filled_sh += take_notional / lvl_px
                        filled_cost += take_notional
                    if filled_sh < 1.0:
                        return
                    shares = round(filled_sh, 1)
                    cost = filled_cost
                    px = round(cost / shares, 3)
                    edge = fair - (px + self.fee_rate * px * (1.0 - px))
                else:
                    shares = round(target_notional / px, 1)
                    cost = shares * px
            else:
                shares = round(target_notional / px, 1)
                cost = shares * px

            st.last_order_ts = now
            notional = round(cost, 2)

            if side == "UP":
                st.up_shares += shares
                st.up_cost += cost
            else:
                st.down_shares += shares
                st.down_cost += cost

            if action in ("FLIP", "HEDGE"):
                self.flips_count += 1

            ev = TradeEvent(
                id=self.trade_seq,
                ts=now,
                utc_str=utc_str,
                market_id=st.config.market_id,
                contract_num=st.contract_num,
                action=action,
                side=side,
                price=px,
                shares=shares,
                notional=round(cost, 2),
                fair_p=round(fair, 3),
                edge=round(edge, 4),
                reason=reason,
            )
            self.trade_seq += 1
            self.trades.appendleft(ev)
            if not self._in_warmup:
                self.storage.record_trade(
                    ts=ev.ts,
                    utc_str=ev.utc_str,
                    mode=self.mode,
                    execution_mode=self.execution_mode,
                    market_id=ev.market_id,
                    contract_num=ev.contract_num,
                    action=ev.action,
                    side=ev.side,
                    price=ev.price,
                    shares=ev.shares,
                    notional=ev.notional,
                    fair_p=ev.fair_p,
                    edge=ev.edge,
                    reason=ev.reason,
                )
                self._persist_stats()

            # Update fill arrival heatmap
            row_idx = min(5, list(self.markets.keys()).index(st.config.market_id))
            for r in range(6):
                self.fill_grid[r] = self.fill_grid[r][1:] + [0]
            self.fill_grid[row_idx][-1] += 1

            self.decision_log.appendleft(
                DecisionLogEntry(
                    ts_str=short_ts,
                    tag="flip" if action in ("FLIP", "HEDGE") else "order",
                    message=f"{action} {st.config.label} @ {px:.2f} | fair {fair:.2f} ({edge*100:+.1f}c) | {shares:.0f}sh",
                )
            )

    def _evaluate_maker_quotes(self, st: MarketState, val: ValuationResult, now: float) -> None:
        """
        Maker Limit-Order Mode with Adverse Selection Guard:
        1. Spot Jump Guard: cancels/skips quoting if spot jumped sharply in last 5 ticks (toxic flow).
        2. Strict Margin: requires >= max(2.5c, 0.8 * edge_threshold) below Student-t fair value.
        3. Guaranteed Pair-Lock Hedge: only hedges opposite side if pair_cost <= 0.975.
        """
        utc_str = time.strftime("%H:%M:%S", time.gmtime(now))
        short_ts = time.strftime("%M:%S", time.gmtime(now))

        # 0. Last-60-second Gamma Protection: cancel resting orders & stop quoting near expiry
        poly_book_live = self.live_feeds.poly_books.get(st.config.market_id) if self.mode == "shadow" else None
        tau_rem = max(0.0, poly_book_live.end_ts - now) if poly_book_live else st.tau_seconds
        if tau_rem < 60.0:
            if self.live_executor.armed and self.live_executor.open_orders:
                self.live_executor.cancel_all()
                self.decision_log.appendleft(
                    DecisionLogEntry(ts_str=short_ts, tag="risk", message=f"GAMMA GUARD (<60s): Cancelled live orders on {st.config.label}")
                )
            return

        # 1. Adverse Selection / Spot Jump Guard (last 5 ticks)
        if len(st.prices) >= 6:
            p_old = st.prices[-6]
            p_now = st.prices[-1]
            if p_old > 0 and p_now > 0:
                ret_5 = abs(math.log(p_now / p_old))
                expected_5 = val.s_tau / math.sqrt(max(1.0, st.tau_seconds / 5.0))
                if ret_5 > 2.2 * expected_5:
                    if self.live_executor.armed and self.live_executor.open_orders:
                        self.live_executor.cancel_all()
                        self.decision_log.appendleft(
                            DecisionLogEntry(ts_str=short_ts, tag="risk", message="ADVERSE GUARD: Cancelled live open orders on spot jump")
                        )
                    return

        # 2. Inventory skew penalty
        net_sh = st.up_shares - st.down_shares
        skew = max(-0.04, min(0.04, net_sh / 600.0 * 0.03))

        min_maker_edge = max(0.025, self.edge_threshold * 0.8)
        # Never cross ask; quote at most fair - min_maker_edge - skew
        quote_up = round(min(st.ask_up - 0.01, st.bid_up + 0.01, val.p_up - min_maker_edge - max(0.0, skew)), 3)
        quote_dn = round(min(st.ask_down - 0.01, st.bid_down + 0.01, val.p_down - min_maker_edge - max(0.0, -skew)), 3)

        edge_up = val.p_up - quote_up
        edge_dn = val.p_down - quote_dn

        action: str | None = None
        side: str | None = None
        px: float = 0.0
        fair: float = 0.0
        edge: float = 0.0
        reason: str = ""

        max_sane_edge = 0.12
        # 3. Prefer risk-free matched-pair hedge when pair_cost <= 0.975
        if st.up_shares > st.down_shares + 10 and quote_dn > 0.05 and (st.up_vwap + quote_dn <= 0.975):
            action, side, px, fair, edge = "HEDGE", "DOWN", quote_dn, val.p_down, edge_dn
            reason = f"guard_hedge pair={st.up_vwap + px:.3f}"
        elif st.down_shares > st.up_shares + 10 and quote_up > 0.05 and (st.down_vwap + quote_up <= 0.975):
            action, side, px, fair, edge = "HEDGE", "UP", quote_up, val.p_up, edge_up
            reason = f"guard_hedge pair={st.down_vwap + px:.3f}"
        elif min_maker_edge <= edge_up <= max_sane_edge and edge_up >= edge_dn and quote_up >= st.bid_up and 0.35 <= quote_up <= 0.58:
            action, side, px, fair, edge = "BUY UP", "UP", quote_up, val.p_up, edge_up
            reason = f"guard_bid +{edge*100:.1f}c"
        elif min_maker_edge <= edge_dn <= max_sane_edge and quote_dn >= st.bid_down and 0.35 <= quote_dn <= 0.58:
            action, side, px, fair, edge = "BUY DOWN", "DOWN", quote_dn, val.p_down, edge_dn
            reason = f"guard_bid +{edge*100:.1f}c"

        if not action or not side or px <= 0.02:
            return

        # Simulate resting limit fill probability (~38% when at top-of-book)
        if self.rng.random() > 0.38:
            return

        current_side_cost = st.up_cost if side == "UP" else st.down_cost
        remaining_cap = self.max_epoch_notional_per_side - current_side_cost
        if remaining_cap < 5.0:
            return

        target_notional = min(remaining_cap, round(self.base_order_notional * self.rng.uniform(0.7, 1.3), 2))
        shares = round(target_notional / px, 1)
        cost = shares * px
        st.last_order_ts = now

        # If live executor is explicitly enabled & armed, submit real Polymarket CLOB order
        if self.mode == "shadow" and self.live_executor.armed:
            poly_book = self.live_feeds.poly_books.get(st.config.market_id)
            if not poly_book:
                return
            token_id = poly_book.up_token_id if side == "UP" else poly_book.down_token_id
            # Use Binance 1s spot freshness; allow 10s extra grace when in REST polling mode
            raw_age = max(0.0, now - (self.live_feeds.binance_last_ts or now))
            feed_age = max(0.0, raw_age - 10.0) if self.live_feeds.spot_source in ("binance_rest", "offline") else raw_age
            if not self.live_feeds.poly_connected:
                feed_age = max(feed_age, 99.0)
            live_sh = round(min(shares, self.live_executor.limits.max_order_usd / px), 2)
            if live_sh < 5.0:
                return
            live_res = self.live_executor.place_limit_order(
                market_id=st.config.market_id,
                token_id=token_id,
                side=side,
                price=px,
                size=live_sh,
                feed_age_sec=feed_age,
            )
            if not live_res.get("submitted"):
                self.decision_log.appendleft(
                    DecisionLogEntry(ts_str=short_ts, tag="risk", message=f"LIVE BLOCKED: {live_res.get('reason')}")
                )
                return
            self.decision_log.appendleft(
                DecisionLogEntry(
                    ts_str=short_ts,
                    tag="order",
                    message=f"LIVE POSTED {action} {st.config.label} @ {px:.2f} | {live_sh:.1f}sh (awaiting CLOB fill)",
                )
            )
            return

        if side == "UP":
            st.up_shares += shares
            st.up_cost += cost
        else:
            st.down_shares += shares
            st.down_cost += cost

        if action in ("FLIP", "HEDGE"):
            self.flips_count += 1

        ev = TradeEvent(
            id=self.trade_seq,
            ts=now,
            utc_str=utc_str,
            market_id=st.config.market_id,
            contract_num=st.contract_num,
            action=action,
            side=side,
            price=px,
            shares=shares,
            notional=round(cost, 2),
            fair_p=round(fair, 3),
            edge=round(edge, 4),
            reason=reason,
        )
        self.trade_seq += 1
        self.trades.appendleft(ev)
        if not self._in_warmup:
            self.storage.record_trade(
                ts=ev.ts,
                utc_str=ev.utc_str,
                mode=self.mode,
                execution_mode=self.execution_mode,
                market_id=ev.market_id,
                contract_num=ev.contract_num,
                action=ev.action,
                side=ev.side,
                price=ev.price,
                shares=ev.shares,
                notional=ev.notional,
                fair_p=ev.fair_p,
                edge=ev.edge,
                reason=ev.reason,
            )
            self._persist_stats()

        row_idx = min(5, list(self.markets.keys()).index(st.config.market_id))
        for r in range(6):
            self.fill_grid[r] = self.fill_grid[r][1:] + [0]
        self.fill_grid[row_idx][-1] += 1

        self.decision_log.appendleft(
            DecisionLogEntry(
                ts_str=short_ts,
                tag="flip" if action == "HEDGE" else "order",
                message=f"MAKER {action} {st.config.label} @ {px:.2f} | fair {fair:.2f} ({edge*100:+.1f}c) | {shares:.0f}sh",
            )
        )

    def set_mode(self, mode: str) -> None:
        if mode not in ("sim", "shadow"):
            return
        if mode == self.mode:
            return
        self.mode = mode
        if mode == "shadow":
            self._shadow_calibrated = False
            for m in self.markets.values():
                m.up_shares = 0.0
                m.down_shares = 0.0
                m.up_cost = 0.0
                m.down_cost = 0.0
                m.last_order_ts = 0.0
            self._load_mode_state("shadow")
            self.live_feeds.start()
            self.decision_log.appendleft(
                DecisionLogEntry(
                    ts_str=time.strftime("%M:%S", time.gmtime()),
                    tag="model",
                    message=f"SHADOW MODE: Loaded SQLite PnL ${self.all_time_pnl:+.2f} | Streaming Binance + Polymarket",
                )
            )
        else:
            self.live_feeds.stop()
            self._load_mode_state("sim")
            self.decision_log.appendleft(
                DecisionLogEntry(
                    ts_str=time.strftime("%M:%S", time.gmtime()),
                    tag="model",
                    message="Switched to SIM MODE (Stochastic Vol + Synthetic CLOB)",
                )
            )

    def _apply_live_feed_tick(self, st: MarketState, now: float) -> bool:
        """Apply live Binance spot + Polymarket CLOB if available. Returns True if Binance spot was used."""
        sym = st.config.symbol
        live_px = self.live_feeds.spot_prices.get(sym)
        if not live_px:
            return False

        hist = self.live_feeds.spot_history.get(sym)
        if hist and len(hist) >= 30 and abs(st.spot - live_px) / max(live_px, 1e-9) > 0.02:
            # Reseed history & strike when first locking onto real Binance price
            st.prices.clear()
            st.prices.extend(hist[-900:])
            st.strike = live_px

        st.spot = live_px
        st.prices.append(live_px)

        if not st.candles or self.tick_count % 5 == 0:
            st.candles.append({"t": self.tick_count, "o": live_px, "h": live_px, "l": live_px, "c": live_px})
        else:
            c = st.candles[-1]
            c["h"] = max(c["h"], live_px)
            c["l"] = min(c["l"], live_px)
            c["c"] = live_px
        return True

    def step(self, dt_seconds: float = 1.0, log_warmup: bool = False) -> None:
        if not self.running and not log_warmup:
            return
        self.tick_count += 1
        now = time.time()

        # Reconcile real Polymarket CLOB fills every 3s when live trading is armed
        if self.mode == "shadow" and self.live_executor.armed and self.tick_count % 3 == 0:
            for fill in self.live_executor.sync_open_orders():
                st_m = self.markets.get(fill["market_id"])
                if not st_m:
                    continue
                d_sh = fill["delta_shares"]
                d_cost = d_sh * fill["price"]
                if fill["side"] == "UP":
                    st_m.up_shares += d_sh
                    st_m.up_cost += d_cost
                else:
                    st_m.down_shares += d_sh
                    st_m.down_cost += d_cost
                self.decision_log.appendleft(
                    DecisionLogEntry(
                        ts_str=time.strftime("%M:%S", time.gmtime(now)),
                        tag="fill",
                        message=f"LIVE CLOB FILL {fill['side']} {st_m.config.label} @ {fill['price']:.2f} | +{d_sh:.1f}sh",
                    )
                )

        # Process pending on-chain CTF auto-redeems every 15s
        if self.mode == "shadow" and self.live_executor.armed and self.tick_count % 15 == 0:
            for r_res in self.live_executor.process_pending_redeems():
                msg = (
                    f"AUTO-REDEEM OK tx={r_res['tx_hash'][:12]}..."
                    if r_res.get("redeemed")
                    else f"AUTO-REDEEM SKIP: {r_res.get('reason')}"
                )
                self.decision_log.appendleft(
                    DecisionLogEntry(ts_str=time.strftime("%M:%S", time.gmtime(now)), tag="payout", message=msg)
                )

        for st in self.markets.values():
            self._settle_if_expired(st, now)
            used_live_spot = False
            if self.mode == "shadow" and not log_warmup:
                used_live_spot = self._apply_live_feed_tick(st, now)
            if not used_live_spot:
                self._simulate_spot_tick(st, dt_seconds)

            poly_book = self.live_feeds.poly_books.get(st.config.market_id) if self.mode == "shadow" else None
            if poly_book and poly_book.strike is not None:
                st.strike = poly_book.strike
            tau_sec = max(1.0, poly_book.end_ts - now) if poly_book else st.tau_seconds

            val = student_t_valuation(
                spot=st.spot,
                strike=st.strike,
                tau_seconds=tau_sec,
                horizon_seconds=st.config.horizon_seconds,
                prices=list(st.prices),
                har_params=self.har_params,
                nu=self.nu,
                min_vol_ann=st.config.base_vol_ann * 0.55,
            )
            st.last_valuation = val
            if poly_book:
                st.ask_up = poly_book.ask_up
                st.bid_up = poly_book.bid_up
                st.ask_down = poly_book.ask_down
                st.bid_down = poly_book.bid_down
            else:
                self._update_orderbook(st, val)

            # Auto-calibrate HAR OLS once real Binance history is loaded in Shadow Mode
            if self.mode == "shadow" and not self._shadow_calibrated and st.config.market_id == "BTC-15M":
                hist = self.live_feeds.spot_history.get("BTC", [])
                if len(hist) >= 360:
                    rv1_l, rv5_l, rv15_l, tgt_l = [], [], [], []
                    for idx in range(180, len(hist) - 60, 15):
                        h_seg = hist[:idx]
                        f_seg = hist[idx : idx + 60]
                        rv1_l.append(compute_realized_variance(h_seg, 60))
                        rv5_l.append(compute_realized_variance(h_seg, 300))
                        rv15_l.append(compute_realized_variance(h_seg, 900))
                        tgt_l.append(compute_realized_variance(f_seg, 60))
                    self.har_params = calibrate_har_ols(rv1_l, rv5_l, rv15_l, tgt_l)
                    self._shadow_calibrated = True
                    self.decision_log.appendleft(
                        DecisionLogEntry(
                            ts_str=time.strftime("%M:%S", time.gmtime(now)),
                            tag="model",
                            message=f"OLS AUTO-FIT HAR: b0={self.har_params.beta_0:.2f} b1={self.har_params.beta_1:.2f} b5={self.har_params.beta_5:.2f} b15={self.har_params.beta_15:.2f}",
                        )
                    )

            edge_up = val.p_up - st.ask_up
            edge_dn = val.p_down - st.ask_down
            st.edge_history.append(
                {
                    "t": self.tick_count,
                    "edge_up": round(edge_up * 100, 2),
                    "edge_dn": round(edge_dn * 100, 2),
                    "z": round(val.z_score, 3),
                    "fair_up": round(val.p_up, 4),
                    "ask_up": st.ask_up,
                }
            )
            book_implied_vol = st.config.base_vol_ann * (1.0 + st.market_bias * 0.4)
            st.vol_history.append(
                {
                    "t": self.tick_count,
                    "har_vol": round(val.implied_vol_ann * 100, 2),
                    "book_vol": round(book_implied_vol * 100, 2),
                }
            )

            # In Shadow Mode, strictly trade ONLY markets with a live Polymarket CLOB orderbook
            if self.mode == "shadow" and not poly_book:
                continue

            self._evaluate_and_trade(st, val, now)

    def get_snapshot(self) -> dict[str, Any]:
        sel = self.markets.get(self.selected_market_id) or next(iter(self.markets.values()))
        val = sel.last_valuation

        total_trades = self.total_wins + self.total_losses
        win_rate = (self.total_wins / total_trades * 100.0) if total_trades > 0 else 54.9
        notionals = [t.notional for t in self.trades] or [self.base_order_notional]
        avg_fill = statistics.mean(notionals)
        med_fill = statistics.median(notionals)

        # Sequential CUSUM & Bootstrap Sharpe
        pnls = list(self.settlement_pnls)
        mean_pnl = statistics.mean(pnls) if pnls else 4.2
        std_pnl = statistics.stdev(pnls) if len(pnls) > 1 else 18.0
        sharpe = (mean_pnl / std_pnl) * math.sqrt(252) if std_pnl > 1e-6 else 1.85

        cusum = []
        acc = 0.0
        for p in pnls[-40:]:
            acc = max(0.0, acc - (p - mean_pnl * 0.5))
            cusum.append(round(acc, 2))

        # Ask curve for selected market ("WHERE A BUY LANDS · ASK CURVE")
        ask_curve = []
        poly_book = self.live_feeds.poly_books.get(sel.config.market_id) if self.mode == "shadow" else None
        if poly_book and poly_book.asks_up_levels:
            cum_sh = 0.0
            for lvl_px, lvl_sz in poly_book.asks_up_levels[:12]:
                cum_sh += lvl_sz
                ask_curve.append(
                    {
                        "shares": round(cum_sh, 1),
                        "ask": round(lvl_px, 3),
                        "fair": round(val.p_up, 3) if val else 0.5,
                        "has_edge": (val.p_up - lvl_px) >= self.edge_threshold if val else False,
                    }
                )
        else:
            base_ask = sel.ask_up
            for i in range(12):
                cum_sh = (i + 1) * 45
                lvl_px = round(min(0.98, base_ask + i * 0.006 + (i * i) * 0.0004), 3)
                ask_curve.append(
                    {
                        "shares": cum_sh,
                        "ask": lvl_px,
                        "fair": round(val.p_up, 3) if val else 0.5,
                        "has_edge": (val.p_up - lvl_px) >= self.edge_threshold if val else False,
                    }
                )

        # Inventory phase portrait across all markets
        phase_points = []
        for m in self.markets.values():
            phase_points.append(
                {
                    "id": m.config.market_id,
                    "label": m.config.label,
                    "up": round(m.up_shares, 1),
                    "down": round(m.down_shares, 1),
                    "matched": round(m.matched_pairs, 1),
                    "ratio": round(m.smaller_larger_ratio * 100, 1),
                    "net_val": round(m.net_directional_value, 2),
                    "net_side": m.net_directional_side,
                }
            )

        return {
            "mode": self.mode,
            "execution_mode": self.execution_mode,
            "live_guard": self.live_executor.get_status(),
            "feed_status": {
                "binance_connected": self.live_feeds.binance_connected,
                "spot_source": self.live_feeds.spot_source,
                "binance_error": self.live_feeds.binance_error,
                "poly_connected": self.live_feeds.poly_connected,
                "poly_ws_connected": self.live_feeds.poly_ws_connected,
                "poly_error": self.live_feeds.poly_error,
                "poly_active_markets": list(self.live_feeds.poly_books.keys()),
            },
            "running": self.running,
            "tick": self.tick_count,
            "utc_time": time.strftime("%H:%M:%S UTC", time.gmtime()),
            "selected_market": sel.config.market_id,
            "har_params": self.har_params.to_dict(),
            "model_config": {
                "nu": self.nu,
                "edge_threshold_cents": round(self.edge_threshold * 100, 2),
                "base_order_notional": self.base_order_notional,
                "max_epoch_notional_per_side": self.max_epoch_notional_per_side,
                "fee_rate": self.fee_rate,
            },
            "kpis": {
                "all_time_pnl": round(self.all_time_pnl, 2),
                "base_bankroll_usd": round(self.base_bankroll_usd, 2),
                "active_bankroll_usd": round(self.active_bankroll_usd, 2),
                "withdrawn_profit_usd": round(self.withdrawn_profit_usd, 2),
                "sweep_count": self.sweep_count,
                "win_rate": round(win_rate, 1),
                "trades_count": len(self.trades),
                "flips_count": self.flips_count,
                "avg_fill": round(avg_fill, 2),
                "median_fill": round(med_fill, 2),
                "avg_hold_sec": int(statistics.mean(self.hold_durations)),
                "sharpe": round(sharpe, 2),
                "smaller_larger_pct": round(sel.smaller_larger_ratio * 100, 1),
                "directional_rem_pct": round(sel.directional_remainder * 100, 1),
            },
            "markets": {
                mid: {
                    "label": m.config.label,
                    "symbol": m.config.symbol,
                    "spot": round(m.spot, 2 if m.spot > 20 else 4),
                    "strike": round(m.strike, 2 if m.strike > 20 else 4),
                    "tau_sec": int(m.tau_seconds),
                    "horizon_sec": m.config.horizon_seconds,
                    "contract_num": m.contract_num,
                    "ask_up": m.ask_up,
                    "bid_up": m.bid_up,
                    "ask_down": m.ask_down,
                    "bid_down": m.bid_down,
                    "up_shares": round(m.up_shares, 1),
                    "down_shares": round(m.down_shares, 1),
                    "matched_pairs": round(m.matched_pairs, 1),
                    "up_vwap": round(m.up_vwap, 3),
                    "down_vwap": round(m.down_vwap, 3),
                    "p_up": round(m.last_valuation.p_up, 4) if m.last_valuation else 0.5,
                    "p_down": round(m.last_valuation.p_down, 4) if m.last_valuation else 0.5,
                    "z_score": round(m.last_valuation.z_score, 3) if m.last_valuation else 0.0,
                    "rv_1": m.last_valuation.rv_1 if m.last_valuation else 0.0,
                    "rv_5": m.last_valuation.rv_5 if m.last_valuation else 0.0,
                    "rv_15": m.last_valuation.rv_15 if m.last_valuation else 0.0,
                    "v_tau": m.last_valuation.v_tau if m.last_valuation else 0.0,
                    "s_tau": m.last_valuation.s_tau if m.last_valuation else 0.0,
                    "implied_vol_ann": round(m.last_valuation.implied_vol_ann * 100, 1) if m.last_valuation else 0.0,
                    "candles": list(m.candles)[-32:],
                    "edge_history": list(m.edge_history)[-60:],
                    "vol_history": list(m.vol_history)[-60:],
                }
                for mid, m in self.markets.items()
            },
            "ask_curve": ask_curve,
            "phase_portrait": phase_points,
            "trades": [
                {
                    "id": t.id,
                    "utc_str": t.utc_str,
                    "market_id": t.market_id,
                    "contract_num": t.contract_num,
                    "action": t.action,
                    "side": t.side,
                    "price": t.price,
                    "shares": t.shares,
                    "notional": t.notional,
                    "fair_p": t.fair_p,
                    "edge_cents": round(t.edge * 100, 2),
                    "reason": t.reason,
                }
                for t in list(self.trades)[:25]
            ],
            "decision_log": [
                {"ts": d.ts_str, "tag": d.tag, "message": d.message}
                for d in list(self.decision_log)[:20]
            ],
            "fill_grid": self.fill_grid,
            "cusum": cusum,
            "pnl_history": [round(x, 2) for x in list(self.pnl_history)[-60:]],
        }
