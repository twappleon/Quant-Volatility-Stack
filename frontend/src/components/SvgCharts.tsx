import React from 'react';
import {
  AskCurvePoint,
  CandlePoint,
  EdgePoint,
  PhasePoint,
  VolPoint,
} from '../types';

export const PayoffBowtieChart: React.FC<{
  upShares: number;
  downShares: number;
  upVwap: number;
  downVwap: number;
}> = ({ upShares, downShares, upVwap, downVwap }) => {
  const totalCost = upShares * upVwap + downShares * downVwap;
  const pnlUp = upShares * 1.0 - totalCost;
  const pnlDown = downShares * 1.0 - totalCost;

  const maxAbs = Math.max(25, Math.abs(pnlUp), Math.abs(pnlDown));
  const yUp = 44 - (pnlUp / maxAbs) * 32;
  const yDn = 44 - (pnlDown / maxAbs) * 32;

  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
      <svg viewBox="0 0 150 88" style={{ width: 150, height: 88, flexShrink: 0 }}>
        <line x1="8" y1="44" x2="142" y2="44" stroke="#1d2d44" strokeDasharray="2 2" />
        <line x1="75" y1="8" x2="75" y2="80" stroke="#1d2d44" />
        <polygon
          points={`18,${yDn} 75,44 132,${yUp} 132,44 18,44`}
          fill="rgba(34, 211, 238, 0.14)"
        />
        <polyline
          points={`18,${yDn} 75,44 132,${yUp}`}
          fill="none"
          stroke="#22d3ee"
          strokeWidth="1.6"
        />
        <circle cx="18" cy={yDn} r="3" fill={pnlDown >= 0 ? '#10b981' : '#f43f5e'} />
        <circle cx="132" cy={yUp} r="3" fill={pnlUp >= 0 ? '#10b981' : '#f43f5e'} />
        <text x="12" y="13" fill="#6c829d" fontSize="8">DN</text>
        <text x="126" y="13" fill="#6c829d" fontSize="8">UP</text>
      </svg>
      <div style={{ fontSize: 10, display: 'flex', flexDirection: 'column', gap: 4, flex: 1 }}>
        <div>
          <span style={{ color: '#6c829d' }}>IF UP: </span>
          <span style={{ color: pnlUp >= 0 ? '#10b981' : '#f43f5e', fontWeight: 700 }}>
            {pnlUp >= 0 ? '+' : '-'}${Math.abs(pnlUp).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        </div>
        <div>
          <span style={{ color: '#6c829d' }}>IF DN: </span>
          <span style={{ color: pnlDown >= 0 ? '#10b981' : '#f43f5e', fontWeight: 700 }}>
            {pnlDown >= 0 ? '+' : '-'}${Math.abs(pnlDown).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </span>
        </div>
        <div style={{ color: '#6c829d', fontSize: 9 }}>
          COST ${totalCost.toLocaleString(undefined, { maximumFractionDigits: 1 })}
        </div>
      </div>
    </div>
  );
};

export const ModelBookChart: React.FC<{
  data: EdgePoint[];
  thresholdCents: number;
}> = ({ data, thresholdCents }) => {
  const w = 420;
  const h = 110;
  if (!data.length) {
    return <div style={{ color: '#6c829d', padding: 12 }}>Waiting for edge stream...</div>;
  }

  const maxEdge = Math.max(12, thresholdCents * 2.2, ...data.map((d) => Math.max(Math.abs(d.edge_up), Math.abs(d.edge_dn))));
  const toY = (v: number) => h / 2 - (v / maxEdge) * (h * 0.42);
  const toX = (i: number) => (i / Math.max(1, data.length - 1)) * (w - 16) + 8;

  const upPts = data.map((d, i) => `${toX(i).toFixed(1)},${toY(d.edge_up).toFixed(1)}`).join(' ');
  const dnPts = data.map((d, i) => `${toX(i).toFixed(1)},${toY(d.edge_dn).toFixed(1)}`).join(' ');
  const threshY = toY(thresholdCents);

  return (
    <svg viewBox={`0 0 ${w} ${h}`} style={{ width: '100%', height: 112, display: 'block' }}>
      <line x1="8" y1={h / 2} x2={w - 8} y2={h / 2} stroke="#1d2d44" />
      <line x1="8" y1={threshY} x2={w - 8} y2={threshY} stroke="#10b981" strokeDasharray="3 3" strokeOpacity="0.6" />
      <text x="10" y={threshY - 3} fill="#10b981" fontSize="8">
        +{thresholdCents.toFixed(1)}c ENTRY ZONE
      </text>
      <polyline fill="none" stroke="#22d3ee" strokeWidth="1.6" points={upPts} />
      <polyline fill="none" stroke="#f59e0b" strokeWidth="1.2" strokeOpacity="0.8" points={dnPts} />
    </svg>
  );
};

export const AskCurveChart: React.FC<{
  curve: AskCurvePoint[];
  fairUp: number;
}> = ({ curve, fairUp }) => {
  const w = 420;
  const h = 95;
  if (!curve.length) return null;

  const prices = curve.map((c) => c.ask).concat([fairUp]);
  const minP = Math.max(0.01, Math.min(...prices) - 0.04);
  const maxP = Math.min(0.99, Math.max(...prices) + 0.04);
  const toY = (p: number) => h - 14 - ((p - minP) / Math.max(0.02, maxP - minP)) * (h - 24);
  const toX = (i: number) => 12 + (i / Math.max(1, curve.length - 1)) * (w - 24);

  const pts = curve.map((c, i) => `${toX(i).toFixed(1)},${toY(c.ask).toFixed(1)}`).join(' ');
  const fairY = toY(fairUp);

  return (
    <svg viewBox={`0 0 ${w} ${h}`} style={{ width: '100%', height: 96, display: 'block' }}>
      <line x1="12" y1={fairY} x2={w - 12} y2={fairY} stroke="#22d3ee" strokeDasharray="4 3" />
      <text x={w - 92} y={Math.max(10, fairY - 4)} fill="#22d3ee" fontSize="8">
        FAIR P {(fairUp * 100).toFixed(1)}c
      </text>
      <polyline fill="none" stroke="#f59e0b" strokeWidth="1.8" points={pts} />
      {curve.map((c, i) => (
        <circle
          key={c.shares}
          cx={toX(i)}
          cy={toY(c.ask)}
          r="2.6"
          fill={c.has_edge ? '#10b981' : '#f43f5e'}
        />
      ))}
    </svg>
  );
};

export const PhasePortraitChart: React.FC<{
  points: PhasePoint[];
  selectedId: string;
}> = ({ points, selectedId }) => {
  const w = 240;
  const h = 115;
  const maxInv = Math.max(100, ...points.map((p) => Math.max(p.up, p.down)));

  return (
    <svg viewBox={`0 0 ${w} ${h}`} style={{ width: '100%', height: 112, display: 'block' }}>
      {/* Cone from origin */}
      <polygon points={`18,${h / 2} ${w - 14},14 ${w - 14},${h - 14}`} fill="rgba(245, 158, 11, 0.08)" />
      <line x1="18" y1={h / 2} x2={w - 14} y2={h / 2} stroke="#23364f" strokeDasharray="2 2" />
      <line x1="18" y1={h / 2} x2={w - 14} y2="14" stroke="#22d3ee" strokeOpacity="0.35" />
      <line x1="18" y1={h / 2} x2={w - 14} y2={h - 14} stroke="#f59e0b" strokeOpacity="0.35" />
      <text x="16" y="12" fill="#22d3ee" fontSize="8">LONG UP</text>
      <text x="16" y={h - 4} fill="#f59e0b" fontSize="8">LONG DOWN</text>
      {points.map((pt) => {
        const total = pt.up + pt.down;
        const x = 22 + Math.min(1, total / (maxInv * 1.8)) * (w - 48);
        const skew = total > 0 ? (pt.up - pt.down) / total : 0;
        const y = h / 2 - skew * (h * 0.36);
        const isSel = pt.id === selectedId;
        return (
          <g key={pt.id}>
            <circle
              cx={x}
              cy={y}
              r={isSel ? 4.5 : 3.2}
              fill={isSel ? '#22d3ee' : '#10b981'}
              stroke="#05080d"
              strokeWidth="1"
            />
            <text x={x + 6} y={y + 3} fill={isSel ? '#ffffff' : '#8ba3bf'} fontSize="8">
              {pt.label.split(' ')[0]}
            </text>
          </g>
        );
      })}
    </svg>
  );
};

export const QuantMetricsChart: React.FC<{
  candles: CandlePoint[];
  volHistory: VolPoint[];
}> = ({ candles, volHistory }) => {
  const w = 360;
  const h = 115;

  const prices = candles.flatMap((c) => [c.h, c.l]);
  const minP = prices.length ? Math.min(...prices) : 0;
  const maxP = prices.length ? Math.max(...prices) : 1;
  const rangeP = Math.max(1e-6, maxP - minP);

  const vols = volHistory.flatMap((v) => [v.har_vol, v.book_vol]);
  const minV = vols.length ? Math.min(...vols) * 0.9 : 20;
  const maxV = vols.length ? Math.max(...vols) * 1.1 : 80;
  const rangeV = Math.max(1, maxV - minV);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      {/* Candles */}
      <svg viewBox={`0 0 ${w} 60`} style={{ width: '100%', height: 60, display: 'block' }}>
        {candles.map((c, i) => {
          const x = 8 + (i / Math.max(1, candles.length - 1)) * (w - 16);
          const yH = 4 + (1 - (c.h - minP) / rangeP) * 52;
          const yL = 4 + (1 - (c.l - minP) / rangeP) * 52;
          const yO = 4 + (1 - (c.o - minP) / rangeP) * 52;
          const yC = 4 + (1 - (c.c - minP) / rangeP) * 52;
          const up = c.c >= c.o;
          const color = up ? '#10b981' : '#f43f5e';
          return (
            <g key={i}>
              <line x1={x} y1={yH} x2={x} y2={yL} stroke={color} strokeWidth="1" />
              <rect
                x={x - 2.5}
                y={Math.min(yO, yC)}
                width="5"
                height={Math.max(1.5, Math.abs(yC - yO))}
                fill={color}
              />
            </g>
          );
        })}
      </svg>

      {/* HAR Implied Vol vs Book Implied Vol */}
      <svg viewBox={`0 0 ${w} ${h - 60}`} style={{ width: '100%', height: 52, display: 'block' }}>
        <text x="6" y="10" fill="#22d3ee" fontSize="8">HAR σ (MODEL)</text>
        <text x="86" y="10" fill="#f59e0b" fontSize="8">BOOK σ (IMPLIED)</text>
        {volHistory.length > 1 && (
          <>
            <polyline
              fill="none"
              stroke="#22d3ee"
              strokeWidth="1.4"
              points={volHistory
                .map((v, i) => {
                  const x = 6 + (i / (volHistory.length - 1)) * (w - 12);
                  const y = 50 - ((v.har_vol - minV) / rangeV) * 36;
                  return `${x.toFixed(1)},${y.toFixed(1)}`;
                })
                .join(' ')}
            />
            <polyline
              fill="none"
              stroke="#f59e0b"
              strokeWidth="1.2"
              strokeDasharray="3 2"
              points={volHistory
                .map((v, i) => {
                  const x = 6 + (i / (volHistory.length - 1)) * (w - 12);
                  const y = 50 - ((v.book_vol - minV) / rangeV) * 36;
                  return `${x.toFixed(1)},${y.toFixed(1)}`;
                })
                .join(' ')}
            />
          </>
        )}
      </svg>
    </div>
  );
};

export const EdgeSignificanceChart: React.FC<{
  cusum: number[];
  pnlHistory: number[];
  winRate: number;
  sharpe: number;
}> = ({ cusum, pnlHistory, winRate, sharpe }) => {
  const w = 260;
  const h = 70;
  const maxC = Math.max(20, ...cusum);
  const minPnl = pnlHistory.length ? Math.min(...pnlHistory) : 0;
  const maxPnl = pnlHistory.length ? Math.max(...pnlHistory) : 100;
  const rangePnl = Math.max(1, maxPnl - minPnl);

  const psr = Math.max(0.1, Math.min(99.9, 50 + sharpe * 18));

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <div style={{ fontSize: 8.5, color: '#8ba3bf', letterSpacing: '0.04em' }}>
        PSR {psr.toFixed(1)}% · WIN {winRate.toFixed(1)}% · SR {sharpe.toFixed(2)}
      </div>
      {/* Equity curve */}
      <svg viewBox={`0 0 ${w} ${h - 10}`} style={{ width: '100%', height: 58, display: 'block' }}>
        {pnlHistory.length > 1 && (
          <polyline
            fill="none"
            stroke="#10b981"
            strokeWidth="1.6"
            points={pnlHistory
              .map((p, i) => {
                const x = 6 + (i / (pnlHistory.length - 1)) * (w - 12);
                const y = (h - 10) - 6 - ((p - minPnl) / rangePnl) * (h - 22);
                return `${x.toFixed(1)},${y.toFixed(1)}`;
              })
              .join(' ')}
          />
        )}
      </svg>

      {/* CUSUM bars */}
      <svg viewBox={`0 0 ${w} 36`} style={{ width: '100%', height: 36, display: 'block' }}>
        <text x="6" y="9" fill="#6c829d" fontSize="7.5">CUSUM EDGE-LOSS DETECTOR</text>
        {cusum.map((c, i) => {
          const x = 6 + (i / Math.max(1, cusum.length)) * (w - 12);
          const barH = (c / maxC) * 22;
          return (
            <rect
              key={i}
              x={x}
              y={34 - barH}
              width="4"
              height={Math.max(1, barH)}
              fill={c > maxC * 0.65 ? '#f43f5e' : '#f59e0b'}
              opacity="0.85"
            />
          );
        })}
      </svg>
    </div>
  );
};
