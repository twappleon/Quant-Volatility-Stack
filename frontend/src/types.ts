export interface CandlePoint {
  t: number;
  o: number;
  h: number;
  l: number;
  c: number;
}

export interface EdgePoint {
  t: number;
  edge_up: number;
  edge_dn: number;
  z: number;
  fair_up: number;
  ask_up: number;
}

export interface VolPoint {
  t: number;
  har_vol: number;
  book_vol: number;
}

export interface MarketSnapshot {
  label: string;
  symbol: string;
  spot: number;
  strike: number;
  tau_sec: number;
  horizon_sec: number;
  contract_num: number;
  ask_up: number;
  bid_up: number;
  ask_down: number;
  bid_down: number;
  up_shares: number;
  down_shares: number;
  matched_pairs: number;
  up_vwap: number;
  down_vwap: number;
  p_up: number;
  p_down: number;
  z_score: number;
  rv_1: number;
  rv_5: number;
  rv_15: number;
  v_tau: number;
  s_tau: number;
  implied_vol_ann: number;
  candles: CandlePoint[];
  edge_history: EdgePoint[];
  vol_history: VolPoint[];
}

export interface TradeEvent {
  id: number;
  utc_str: string;
  market_id: string;
  contract_num: number;
  action: string;
  side: 'UP' | 'DOWN';
  price: number;
  shares: number;
  notional: number;
  fair_p: number;
  edge_cents: number;
  reason: string;
}

export interface DecisionLogEntry {
  ts: string;
  tag: string;
  message: string;
}

export interface AskCurvePoint {
  shares: number;
  ask: number;
  fair: number;
  has_edge: boolean;
}

export interface PhasePoint {
  id: string;
  label: string;
  up: number;
  down: number;
  matched: number;
  ratio: number;
  net_val: number;
  net_side: string;
}

export interface SnapshotPayload {
  mode: 'sim' | 'shadow';
  execution_mode: 'maker' | 'taker';
  live_guard?: {
    env_enabled: boolean;
    armed: boolean;
    client_ready: boolean;
    kill_switch_triggered: boolean;
    kill_reason: string;
    daily_realized_pnl: number;
    open_orders_count: number;
  };
  feed_status: {
    binance_connected: boolean;
    spot_source: string;
    binance_error: string;
    poly_connected: boolean;
    poly_ws_connected: boolean;
    poly_error: string;
    poly_active_markets: string[];
  };
  running: boolean;
  tick: number;
  utc_time: string;
  selected_market: string;
  har_params: {
    beta_0: number;
    beta_1: number;
    beta_5: number;
    beta_15: number;
  };
  model_config: {
    nu: number;
    edge_threshold_cents: number;
    base_order_notional: number;
    max_epoch_notional_per_side?: number;
    fee_rate: number;
  };
  kpis: {
    all_time_pnl: number;
    base_bankroll_usd?: number;
    active_bankroll_usd?: number;
    withdrawn_profit_usd?: number;
    sweep_count?: number;
    win_rate: number;
    trades_count: number;
    flips_count: number;
    avg_fill: number;
    median_fill: number;
    avg_hold_sec: number;
    sharpe: number;
    smaller_larger_pct: number;
    directional_rem_pct: number;
  };
  markets: Record<string, MarketSnapshot>;
  ask_curve: AskCurvePoint[];
  phase_portrait: PhasePoint[];
  trades: TradeEvent[];
  decision_log: DecisionLogEntry[];
  fill_grid: number[][];
  cusum: number[];
  pnl_history: number[];
}
