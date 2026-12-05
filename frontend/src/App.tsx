import React, { useCallback, useEffect, useState } from 'react';
import { Activity, Cpu, Pause, Play, Sliders, RefreshCw } from 'lucide-react';
import { NeuralTorusCanvas } from './components/NeuralTorusCanvas';
import {
  AskCurveChart,
  EdgeSignificanceChart,
  ModelBookChart,
  PayoffBowtieChart,
  PhasePortraitChart,
  QuantMetricsChart,
} from './components/SvgCharts';
import { SnapshotPayload } from './types';

export default function App() {
  const [selectedMarket, setSelectedMarket] = useState('BTC-15M');
  const [snap, setSnap] = useState<SnapshotPayload | null>(null);
  const [wsStatus, setWsStatus] = useState<'connecting' | 'live' | 'offline'>('connecting');
  const [showParams, setShowParams] = useState(false);
  const [calibrating, setCalibrating] = useState(false);

  // Local editable params
  const [nu, setNu] = useState(4.5);
  const [edgeThresh, setEdgeThresh] = useState(3.2);
  const [orderSize, setOrderSize] = useState(5);
  const [maxSideCap, setMaxSideCap] = useState(25);
  const [beta1, setBeta1] = useState(0.42);
  const [beta5, setBeta5] = useState(0.34);
  const [beta15, setBeta15] = useState(0.21);

  const syncLocalParams = useCallback((data: SnapshotPayload) => {
    setNu(data.model_config.nu);
    setEdgeThresh(data.model_config.edge_threshold_cents);
    setOrderSize(data.model_config.base_order_notional);
    setMaxSideCap(data.model_config.max_epoch_notional_per_side ?? 25);
    setBeta1(data.har_params.beta_1);
    setBeta5(data.har_params.beta_5);
    setBeta15(data.har_params.beta_15);
  }, []);

  useEffect(() => {
    let ws: WebSocket | null = null;
    let retryTimer: number | undefined;
    let initialized = false;

    const fetchInitial = async () => {
      try {
        const res = await fetch('/api/snapshot');
        if (res.ok) {
          const data: SnapshotPayload = await res.json();
          setSnap(data);
          if (!initialized) {
            syncLocalParams(data);
            initialized = true;
          }
        }
      } catch {
        // Ignore until WS connects
      }
    };

    const connectWs = () => {
      setWsStatus('connecting');
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(`${proto}//${window.location.host}/ws/stream`);

      ws.onopen = () => setWsStatus('live');
      ws.onmessage = (ev) => {
        try {
          const data: SnapshotPayload = JSON.parse(ev.data);
          setSnap(data);
          if (!initialized) {
            syncLocalParams(data);
            initialized = true;
          }
        } catch {
          // ignore malformed
        }
      };
      ws.onclose = () => {
        setWsStatus('offline');
        retryTimer = window.setTimeout(connectWs, 1500);
      };
      ws.onerror = () => {
        ws?.close();
      };
    };

    fetchInitial();
    connectWs();

    return () => {
      if (retryTimer) clearTimeout(retryTimer);
      ws?.close();
    };
  }, [syncLocalParams]);

  const postConfig = async (body: Record<string, unknown>) => {
    if (typeof body.selected_market === 'string') setSelectedMarket(body.selected_market);
  };

  const handleCalibrate = async () => {
    setCalibrating(true);
    try {
      const res = await fetch('/api/calibrate', { method: 'POST' });
      if (res.ok) {
        const out = await res.json();
        if (out.har_params) {
          setBeta1(out.har_params.beta_1);
          setBeta5(out.har_params.beta_5);
          setBeta15(out.har_params.beta_15);
        }
      }
    } finally {
      setCalibrating(false);
    }
  };

  if (!snap) {
    return (
      <div className="terminal-shell" style={{ alignItems: 'center', justifyContent: 'center' }}>
        <div style={{ color: '#22d3ee', fontSize: 13, letterSpacing: '0.12em' }}>
          INITIALIZING QUANT VOLATILITY STACK // HAR + STUDENT-T ENGINE...
        </div>
      </div>
    );
  }

  const sel = snap.markets[selectedMarket] || Object.values(snap.markets)[0];
  const audit = (snap as SnapshotPayload & {paper_audit?: {
    status: string; observations: number; fills: number; settled_markets: number;
    net_pnl_usd: number | null; error: string; markets: Record<string,{slug:string; up:number; down:number; book_timestamp:number}> }
  }).paper_audit;
  const verifiedMarket = audit?.markets[selectedMarket];
  const btc = snap.markets['BTC-15M'] || sel;
  const marketIds = Object.keys(snap.markets);

  return (
    <div className="terminal-shell">
      <style>{'.terminal-shell header button { display:none!important }'}</style>
      <div style={{padding: '7px 12px', background: '#12314a', color: '#fff', fontSize: 14}}>實盤行情 · 模擬成交 · 不接錢包／不下真單</div>
      {audit && <div style={{padding:'8px 12px',background:'#0d1c2b',color:'#dbe9f6',fontSize:13}}>
        {audit.status === 'live-paper' ? '已核實真實行情' : '等候新鮮盤口 · 已停算'} · 模擬成交 {audit.fills} 筆 · 官方結算 {audit.settled_markets} 場 ·
        扣費後 {audit.net_pnl_usd === null ? '尚無結算樣本' : `US$${audit.net_pnl_usd.toFixed(2)}`}
        <div>{verifiedMarket ? `${verifiedMarket.slug} · UP ${verifiedMarket.up} / DOWN ${verifiedMarket.down} · ${new Date(verifiedMarket.book_timestamp*1000).toISOString()}` : '所選合約沒有可用的新報價'}</div>
      </div>}
      {/* TOP BAR */}
      <header
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '6px 10px',
          borderBottom: '1px solid #152234',
          background: '#060a11',
          flexWrap: 'wrap',
          gap: 10,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <div
            style={{
              background: 'rgba(34, 211, 238, 0.14)',
              border: '1px solid #22d3ee',
              color: '#22d3ee',
              fontWeight: 700,
              padding: '3px 6px',
              borderRadius: 3,
              fontSize: 11,
            }}
          >
            QVS
          </div>
          <div>
            <div style={{ fontWeight: 700, fontSize: 12, letterSpacing: '0.06em', color: '#e2ecf7' }}>
              QUANT VOLATILITY STACK <span style={{ color: '#6c829d' }}>// POLYMARKET HAR+T BOT</span>
            </div>
            <div style={{ fontSize: 9, color: '#6c829d', letterSpacing: '0.08em' }}>
              HFT DIRECTIONAL · DYNAMIC HEDGE · FLIP TO OPPOSITE SIDE · PAPER SIM
            </div>
          </div>
        </div>

        {/* Top Telemetry Strip */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 18, fontSize: 10 }}>
          <div>
            <div style={{ color: '#6c829d', fontSize: 8 }}>BTC SPOT</div>
            <div style={{ fontWeight: 700, color: '#e2ecf7' }}>${btc.spot.toLocaleString()}</div>
          </div>
          <div>
            <div style={{ color: '#6c829d', fontSize: 8 }}>SIDE RATIO</div>
            <div style={{ fontWeight: 700, color: '#22d3ee' }}>{snap.kpis.smaller_larger_pct.toFixed(1)}%</div>
          </div>
          <div>
            <div style={{ color: '#6c829d', fontSize: 8 }}>FAIR UP ({sel.label})</div>
            <div style={{ fontWeight: 700, color: '#10b981' }}>{(sel.p_up * 100).toFixed(1)}c</div>
          </div>
          <div>
            <div style={{ color: '#6c829d', fontSize: 8 }}>DIRECTIONAL</div>
            <div style={{ fontWeight: 700, color: '#f59e0b' }}>{snap.kpis.directional_rem_pct.toFixed(1)}%</div>
          </div>
          <div>
            <div style={{ color: '#6c829d', fontSize: 8 }}>WIN RATE</div>
            <div style={{ fontWeight: 700, color: '#10b981' }}>{snap.kpis.win_rate.toFixed(1)}%</div>
          </div>
          <div>
            <div style={{ color: '#6c829d', fontSize: 8 }}>CLOCK</div>
            <div style={{ fontWeight: 700, color: '#cbd8e6' }}>{snap.utc_time}</div>
          </div>
        </div>

        {/* Action Buttons */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <button
            className={`btn-term ${snap.execution_mode === 'maker' ? 'active' : ''}`}
            onClick={() => postConfig({ execution_mode: snap.execution_mode === 'maker' ? 'taker' : 'maker' })}
            title="Toggle between Maker (0% fee limit bids + inventory skew) and Taker (cross ask)"
          >
            {snap.execution_mode === 'maker' ? 'MAKER (0% FEE)' : 'TAKER'}
          </button>
          <button
            className={`btn-term ${snap.mode === 'shadow' ? 'active' : ''}`}
            onClick={() => postConfig({ mode: snap.mode === 'sim' ? 'shadow' : 'sim' })}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 4,
              borderColor: snap.mode === 'shadow' ? '#10b981' : undefined,
              color: snap.mode === 'shadow' ? '#10b981' : undefined,
            }}
            title="Toggle between Synthetic Sim and Live Binance + Polymarket Shadow Mode"
          >
            {snap.mode === 'shadow' ? 'SHADOW (LIVE)' : 'SIM MODE'}
          </button>
          <button
            className={`btn-term ${snap.running ? 'active' : ''}`}
            onClick={() => postConfig({ running: !snap.running })}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
          >
            {snap.running ? <Pause size={11} /> : <Play size={11} />}
            {snap.running ? 'RUN' : 'PAUSED'}
          </button>
          <button
            className="btn-term"
            onClick={handleCalibrate}
            disabled={calibrating}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
          >
            <RefreshCw size={11} />
            {calibrating ? 'FITTING...' : 'OLS FIT HAR'}
          </button>
          <button
            className={`btn-term ${showParams ? 'active' : ''}`}
            onClick={() => setShowParams((v) => !v)}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
          >
            <Sliders size={11} />
            PARAMS
          </button>
          <button
            className="btn-term"
            onClick={() => fetch('/api/live/kill', { method: 'POST' })}
            style={{
              borderColor: snap.live_guard?.kill_switch_triggered ? '#f43f5e' : '#3a2229',
              color: snap.live_guard?.armed ? '#10b981' : snap.live_guard?.kill_switch_triggered ? '#f43f5e' : '#8ba3bf',
            }}
            title={
              snap.live_guard?.env_enabled
                ? 'Emergency Kill-Switch: Cancel all open orders & disarm live execution'
                : 'Live execution locked (LIVE_TRADING_ENABLED=false in .env). Click to trigger emergency stop.'
            }
          >
            {snap.live_guard?.kill_switch_triggered
              ? 'KILLED'
              : snap.live_guard?.armed
              ? 'LIVE ARMED · KILL'
              : 'LIVE LOCKED'}
          </button>
          <span className="live-badge" style={{ marginLeft: 4 }}>
            <span className="live-dot" style={{ background: wsStatus === 'live' ? '#10b981' : '#f59e0b' }} />
            {wsStatus === 'live' ? 'PAPER WS CONNECTED' : wsStatus === 'offline' ? 'PAPER WS OFFLINE' : 'PAPER WS CONNECTING'}
          </span>
        </div>
      </header>

      {/* COLLAPSIBLE QUANT PARAMETER TUNER */}
      {showParams && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 14,
            padding: '6px 10px',
            background: '#09111c',
            borderBottom: '1px solid #18273b',
            flexWrap: 'wrap',
            fontSize: 10,
          }}
        >
          <span style={{ color: '#22d3ee', fontWeight: 700 }}>HAR + STUDENT-T CONFIG:</span>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>ν (df):</span>
            <input
              type="number"
              step="0.5"
              min="2.2"
              max="30"
              value={nu}
              onChange={(e) => setNu(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>Edge Thresh (c):</span>
            <input
              type="number"
              step="0.5"
              min="0.5"
              max="20"
              value={edgeThresh}
              onChange={(e) => setEdgeThresh(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>Order ($):</span>
            <input
              type="number"
              step="5"
              min="5"
              max="500"
              value={orderSize}
              onChange={(e) => setOrderSize(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>Max/Side ($):</span>
            <input
              type="number"
              step="5"
              min="10"
              max="2000"
              value={maxSideCap}
              onChange={(e) => setMaxSideCap(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>β₁:</span>
            <input
              type="number"
              step="0.05"
              value={beta1}
              onChange={(e) => setBeta1(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>β₅:</span>
            <input
              type="number"
              step="0.05"
              value={beta5}
              onChange={(e) => setBeta5(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <span style={{ color: '#8ba3bf' }}>β₁₅:</span>
            <input
              type="number"
              step="0.05"
              value={beta15}
              onChange={(e) => setBeta15(Number(e.target.value))}
              className="input-term"
            />
          </label>
          <button
            className="btn-term active"
            onClick={() =>
              postConfig({
                nu,
                edge_threshold_cents: edgeThresh,
                base_order_notional: orderSize,
                max_epoch_notional_per_side: maxSideCap,
                beta_1: beta1,
                beta_5: beta5,
                beta_15: beta15,
              })
            }
          >
            APPLY TO ENGINE
          </button>
        </div>
      )}

      {/* LIVE TICKER */}
      <div
        style={{
          overflow: 'hidden',
          borderBottom: '1px solid #121e2e',
          background: '#070c14',
          padding: '3px 0',
          fontSize: 9.5,
          color: '#8ba3bf',
        }}
      >
        <div className="animate-ticker">
          {[0, 1].map((dup) => (
            <span key={dup} style={{ display: 'inline-flex', gap: 20, paddingRight: 40 }}>
              <span style={{ color: '#f43f5e', fontWeight: 700 }}>
                ● {snap.mode === 'shadow' ? 'SHADOW LIVE FEED' : 'SIM FEED'}
              </span>
              {snap.mode === 'shadow' && (
                <>
                  <span style={{ color: snap.feed_status.binance_connected ? '#10b981' : '#f59e0b' }}>
                    SPOT ({(snap.feed_status.spot_source || 'OFFLINE').toUpperCase()}):{' '}
                    {snap.feed_status.binance_connected ? 'CONNECTED' : snap.feed_status.binance_error || 'CONNECTING'}
                  </span>
                  <span style={{ color: snap.feed_status.poly_connected ? '#10b981' : '#f59e0b' }}>
                    POLY CLOB{snap.feed_status.poly_ws_connected ? ' WS' : ''}:{' '}
                    {snap.feed_status.poly_connected ? `${snap.feed_status.poly_active_markets.length} MKTS` : snap.feed_status.poly_error || 'CONNECTING'}
                  </span>
                </>
              )}
              <span>HAR ln(v_τ) = {snap.har_params.beta_0} + {snap.har_params.beta_1}·ln(RV₁) + {snap.har_params.beta_5}·ln(RV₅) + {snap.har_params.beta_15}·ln(RV₁₅)</span>
              <span style={{ color: '#22d3ee' }}>STUDENT-T ν={snap.model_config.nu}</span>
              {snap.trades.slice(0, 4).map((t) => (
                <span key={`${dup}-${t.id}`}>
                  <span style={{ color: t.side === 'UP' ? '#10b981' : '#f43f5e', fontWeight: 700 }}>
                    {t.action}
                  </span>{' '}
                  {t.market_id} #{t.contract_num} @ ${t.price.toFixed(2)} (fair ${t.fair_p.toFixed(2)}, {t.edge_cents >= 0 ? '+' : ''}{t.edge_cents}c)
                </span>
              ))}
            </span>
          ))}
        </div>
      </div>

      {/* MAIN 3-COLUMN HFT GRID */}
      <main className="main-grid">
        {/* LEFT COLUMN */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {/* The hosted preview never shows legacy simulator KPI defaults. */}
          {audit ? (
            <section className="terminal-panel">
              <div className="panel-header">PAPER · OFFICIAL SETTLEMENT</div>
              <div className="panel-body">
                <div style={{fontSize: 9, color: '#6c829d'}}>NET PNL AFTER SIMULATED FEES</div>
                <div style={{fontSize: 22, margin: '2px 0 8px'}}>
                  {audit.net_pnl_usd === null ? '尚無結算樣本' :
                   new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', signDisplay: 'exceptZero'}).format(audit.net_pnl_usd)}
                </div>
                <div style={{fontSize: 10}}>模擬成交 {audit.fills} · 已結算 {audit.settled_markets}</div>
              </div>
            </section>
          ) : (
          <section className="terminal-panel">
            <div className="panel-header">
              <span>PAPER SIM · HAR-T ENGINE</span>
              <span className="live-badge">
                <span className="live-dot" /> ACTIVE
              </span>
            </div>
            <div className="panel-body">
              <div style={{ fontSize: 9, color: '#6c829d' }}>SIMULATED SESSION PNL</div>
              <div
                style={{
                  fontSize: 22,
                  fontWeight: 700,
                  color: snap.kpis.all_time_pnl >= 0 ? '#10b981' : '#f43f5e',
                  margin: '2px 0 8px',
                  fontFamily: "'Space Grotesk', monospace",
                }}
              >
                {snap.kpis.all_time_pnl >= 0 ? '+' : '-'}${Math.abs(snap.kpis.all_time_pnl).toLocaleString(undefined, { minimumFractionDigits: 2 })}
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 6, fontSize: 9.5 }}>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>AVG FILL</div>
                  <div style={{ fontWeight: 700 }}>${snap.kpis.avg_fill.toFixed(2)}</div>
                </div>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>WIN RATE</div>
                  <div style={{ fontWeight: 700, color: '#10b981' }}>{snap.kpis.win_rate.toFixed(1)}%</div>
                </div>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>AVG HOLD</div>
                  <div style={{ fontWeight: 700 }}>
                    {Math.floor(snap.kpis.avg_hold_sec / 60)}M {snap.kpis.avg_hold_sec % 60}S
                  </div>
                </div>
              </div>
            </div>
          </section>
          )}

          {/* PAYOFF BOWTIE */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span>PAYOFF BOWTIE · {sel.label}</span>
              <span style={{ color: '#10b981' }}>HEDGED</span>
            </div>
            <div className="panel-body">
              <PayoffBowtieChart
                upShares={sel.up_shares}
                downShares={sel.down_shares}
                upVwap={sel.up_vwap}
                downVwap={sel.down_vwap}
              />
            </div>
          </section>

          {/* NEURAL SHELL · FAIR-P TORUS */}
          <section className="terminal-panel" style={{ flex: 1, minHeight: 280 }}>
            <div className="panel-header">
              <span>NEURAL SHELL · FAIR-P TORUS</span>
              <span style={{ color: '#22d3ee' }}>FLIPS {snap.kpis.flips_count}</span>
            </div>
            <div style={{ flex: 1, minHeight: 260 }}>
              <NeuralTorusCanvas
                fairUp={sel.p_up}
                askUp={sel.ask_up}
                zScore={sel.z_score}
                marketLabel={sel.label}
                contractNum={sel.contract_num}
                tauSec={sel.tau_sec}
                matchedPairs={sel.matched_pairs}
                upShares={sel.up_shares}
                downShares={sel.down_shares}
              />
            </div>
          </section>

          {/* EDGE SIGNIFICANCE */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span>EDGE SIGNIFICANCE · SEQUENTIAL</span>
              <span style={{ color: '#10b981' }}>SR {snap.kpis.sharpe.toFixed(2)}</span>
            </div>
            <div className="panel-body">
              <EdgeSignificanceChart
                cusum={snap.cusum}
                pnlHistory={snap.pnl_history}
                winRate={snap.kpis.win_rate}
                sharpe={snap.kpis.sharpe}
              />
            </div>
          </section>
        </div>

        {/* CENTER COLUMN */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {/* MARKET SELECTOR + HAR & STUDENT-T READOUT + MODEL-BOOK OPPORTUNITIES */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
                <Cpu size={11} color="#22d3ee" /> MODEL-BOOK OPPORTUNITIES
              </span>
              <div style={{ display: 'flex', gap: 4 }}>
                {marketIds.map((mid) => (
                  <button
                    key={mid}
                    className={`btn-term ${mid === selectedMarket ? 'active' : ''}`}
                    style={{ padding: '1px 6px', fontSize: 9 }}
                    onClick={() => postConfig({ selected_market: mid })}
                  >
                    {snap.markets[mid].label}
                  </button>
                ))}
              </div>
            </div>
            <div className="panel-body">
              {/* Live HAR + Student-t Formula Telemetry */}
              <div
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(5, 1fr)',
                  gap: 6,
                  marginBottom: 8,
                  padding: '5px 7px',
                  background: '#070d16',
                  border: '1px solid #132033',
                  borderRadius: 3,
                  fontSize: 9.5,
                }}
              >
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>SPOT / STRIKE K</div>
                  <div style={{ fontWeight: 700 }}>
                    {sel.spot} / {sel.strike}
                  </div>
                </div>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>HAR σ_ANN (s_τ)</div>
                  <div style={{ fontWeight: 700, color: '#22d3ee' }}>
                    {sel.implied_vol_ann}% ({sel.s_tau.toFixed(4)})
                  </div>
                </div>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>STUDENT-T p_UP</div>
                  <div style={{ fontWeight: 700, color: '#10b981' }}>
                    {(sel.p_up * 100).toFixed(1)}c (Z {sel.z_score.toFixed(2)})
                  </div>
                </div>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>BOOK ASK UP/DN</div>
                  <div style={{ fontWeight: 700, color: '#f59e0b' }}>
                    {(sel.ask_up * 100).toFixed(1)}c / {(sel.ask_down * 100).toFixed(1)}c
                  </div>
                </div>
                <div>
                  <div style={{ color: '#6c829d', fontSize: 8 }}>REMAINING τ</div>
                  <div style={{ fontWeight: 700 }}>{sel.tau_sec}s / {sel.horizon_sec}s</div>
                </div>
              </div>

              <ModelBookChart
                data={sel.edge_history}
                thresholdCents={snap.model_config.edge_threshold_cents}
              />
            </div>
          </section>

          {/* WHERE A BUY LANDS · ASK CURVE */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span>WHERE A BUY LANDS · ASK CURVE</span>
              <span style={{ color: '#f59e0b' }}>
                {sel.label} ASK {(sel.ask_up * 100).toFixed(1)}c
              </span>
            </div>
            <div className="panel-body">
              <AskCurveChart curve={snap.ask_curve} fairUp={sel.p_up} />
            </div>
          </section>

          {/* LIVE TRADES */}
          <section className="terminal-panel" style={{ flex: 1, minHeight: 260 }}>
            <div className="panel-header">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
                <Activity size={11} color="#10b981" /> LIVE TRADES · CRYPTO 5M / 15M · UP / DOWN
              </span>
              <span style={{ color: '#10b981' }}>FLIP INSTEAD OF SELL</span>
            </div>
            <div className="panel-body" style={{ overflowY: 'auto', maxHeight: 310, padding: '4px 8px' }}>
              {snap.trades.map((t) => {
                const isFlip = t.action === 'FLIP' || t.action === 'HEDGE';
                const badgeColor = isFlip
                  ? '#f59e0b'
                  : t.side === 'UP'
                  ? '#10b981'
                  : '#f43f5e';
                return (
                  <div
                    key={t.id}
                    style={{
                      display: 'grid',
                      gridTemplateColumns: '68px 66px 52px 1fr 78px',
                      alignItems: 'center',
                      gap: 6,
                      padding: '5px 4px',
                      borderBottom: '1px solid #101a29',
                      fontSize: 9.5,
                    }}
                  >
                    <span
                      className="tag-pill"
                      style={{
                        background: `${badgeColor}20`,
                        border: `1px solid ${badgeColor}60`,
                        color: badgeColor,
                        textAlign: 'center',
                      }}
                    >
                      {t.action}
                    </span>
                    <span style={{ color: '#dbe5f1', fontWeight: 600 }}>{t.market_id}</span>
                    <span style={{ color: '#6c829d' }}>@{t.price.toFixed(2)}</span>
                    <span style={{ color: '#8ba3bf', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {t.shares.toFixed(0)}sh · ${t.notional.toFixed(0)} · {t.reason}
                    </span>
                    <span style={{ textAlign: 'right', color: t.edge_cents >= 0 ? '#10b981' : '#f43f5e', fontWeight: 700 }}>
                      {t.edge_cents >= 0 ? '+' : ''}{t.edge_cents.toFixed(1)}c
                    </span>
                  </div>
                );
              })}
            </div>
          </section>
        </div>

        {/* RIGHT COLUMN */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {/* INVENTORY PHASE PORTRAIT */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span>INVENTORY PHASE PORTRAIT</span>
              <span className="live-badge">
                <span className="live-dot" /> LIVE
              </span>
            </div>
            <div className="panel-body">
              <PhasePortraitChart points={snap.phase_portrait} selectedId={selectedMarket} />
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 4, marginTop: 6, fontSize: 9 }}>
                {snap.phase_portrait.slice(0, 4).map((p) => (
                  <div
                    key={p.id}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      padding: '2px 5px',
                      background: '#070d16',
                      borderRadius: 2,
                    }}
                  >
                    <span style={{ color: '#8ba3bf' }}>{p.label}</span>
                    <span style={{ color: '#22d3ee' }}>
                      {p.matched.toFixed(0)}m / {p.ratio}%
                    </span>
                  </div>
                ))}
              </div>
            </div>
          </section>

          {/* QUANT METRICS · INVENTORY & HEDGE */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span>QUANT METRICS · INVENTORY & HEDGE</span>
              <span style={{ color: '#22d3ee' }}>{sel.label}</span>
            </div>
            <div className="panel-body">
              <QuantMetricsChart candles={sel.candles} volHistory={sel.vol_history} />
            </div>
          </section>

          {/* DECISION TRACE · FLIP LOG */}
          <section className="terminal-panel" style={{ flex: 1, minHeight: 170 }}>
            <div className="panel-header">
              <span>DECISION TRACE · FLIP LOG</span>
              <span className="live-badge">
                <span className="live-dot" /> LIVE
              </span>
            </div>
            <div className="panel-body" style={{ overflowY: 'auto', maxHeight: 190, padding: '4px 8px' }}>
              {snap.decision_log.map((d, i) => {
                const tagColor =
                  d.tag === 'flip'
                    ? '#f59e0b'
                    : d.tag === 'payout'
                    ? '#10b981'
                    : '#22d3ee';
                return (
                  <div
                    key={i}
                    style={{
                      display: 'flex',
                      gap: 7,
                      padding: '3px 0',
                      borderBottom: '1px solid #0e1826',
                      fontSize: 9.5,
                    }}
                  >
                    <span style={{ color: '#536882', flexShrink: 0 }}>{d.ts}</span>
                    <span style={{ color: tagColor, width: 42, flexShrink: 0, fontWeight: 700 }}>
                      {d.tag}
                    </span>
                    <span style={{ color: '#cbd8e6' }}>{d.message}</span>
                  </div>
                );
              })}
            </div>
          </section>

          {/* FILL ARRIVAL · EDGE BUYS */}
          <section className="terminal-panel">
            <div className="panel-header">
              <span>FILL ARRIVAL · EDGE BUYS</span>
              <span style={{ color: '#8ba3bf' }}>CRYPTO 5M / 15M</span>
            </div>
            <div className="panel-body">
              <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                {snap.fill_grid.slice(0, 5).map((row, rIdx) => (
                  <div key={rIdx} style={{ display: 'flex', alignItems: 'center', gap: 3 }}>
                    <span style={{ width: 46, fontSize: 8.5, color: '#6c829d' }}>
                      {marketIds[rIdx]?.replace('-', ' ') || `MKT ${rIdx}`}
                    </span>
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(18, 1fr)', gap: 2, flex: 1 }}>
                      {row.map((val, cIdx) => (
                        <div
                          key={cIdx}
                          style={{
                            height: 10,
                            borderRadius: 1,
                            background:
                              val > 1
                                ? '#10b981'
                                : val === 1
                                ? '#f59e0b'
                                : '#101a28',
                          }}
                        />
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </section>
        </div>
      </main>
    </div>
  );
}
