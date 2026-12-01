import React, { useEffect, useRef } from 'react';

interface NeuralTorusCanvasProps {
  fairUp: number;
  askUp: number;
  zScore: number;
  marketLabel: string;
  contractNum: number;
  tauSec: number;
  matchedPairs: number;
  upShares: number;
  downShares: number;
}

interface TorusPoint {
  u: number;
  v: number;
  spike: number;
  hue: number;
}

export const NeuralTorusCanvas: React.FC<NeuralTorusCanvasProps> = ({
  fairUp,
  askUp,
  zScore,
  marketLabel,
  contractNum,
  tauSec,
  matchedPairs,
  upShares,
  downShares,
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const pointsRef = useRef<TorusPoint[]>([]);
  const livePropsRef = useRef({ fairUp, askUp, zScore });
  livePropsRef.current = { fairUp, askUp, zScore };

  useEffect(() => {
    const pts: TorusPoint[] = [];
    const uSteps = 44;
    const vSteps = 22;
    for (let i = 0; i < uSteps; i++) {
      for (let j = 0; j < vSteps; j++) {
        const u = (i / uSteps) * Math.PI * 2;
        const v = (j / vSteps) * Math.PI * 2;
        const hasSpike = (i * 7 + j * 13) % 11 === 0;
        pts.push({
          u,
          v,
          spike: hasSpike ? 1.12 + ((i + j) % 5) * 0.045 : 1.0,
          hue: (i / uSteps) * 360,
        });
      }
    }
    pointsRef.current = pts;
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    let animId = 0;
    let angleY = 0.4;
    let angleX = 0.55;

    const render = () => {
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        if (canvas.width !== Math.floor(rect.width * dpr) || canvas.height !== Math.floor(rect.height * dpr)) {
          canvas.width = Math.floor(rect.width * dpr);
          canvas.height = Math.floor(rect.height * dpr);
        }
      }

      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      const cx = w * 0.5;
      const cy = h * 0.48;
      const scale = Math.min(w, h) * 0.25;
      const R = 1.15;
      const r = 0.52;

      const { fairUp: fUp, askUp: aUp } = livePropsRef.current;
      const edge = fUp - aUp;
      angleY += 0.0065;
      angleX = 0.52 + Math.sin(angleY * 0.4) * 0.12;

      const cosY = Math.cos(angleY);
      const sinY = Math.sin(angleY);
      const cosX = Math.cos(angleX);
      const sinX = Math.sin(angleX);

      const projected: { x: number; y: number; z: number; sx: number; sy: number; spike: number; color: string }[] = [];

      for (const p of pointsRef.current) {
        const rr = r * (0.95 + 0.08 * Math.sin(p.u * 3 + angleY * 2));
        const x0 = (R + rr * Math.cos(p.v)) * Math.cos(p.u);
        const y0 = (R + rr * Math.cos(p.v)) * Math.sin(p.u);
        const z0 = rr * Math.sin(p.v);

        // Rotate Y then X
        const x1 = x0 * cosY - z0 * sinY;
        const z1 = x0 * sinY + z0 * cosY;
        const y2 = y0 * cosX - z1 * sinX;
        const z2 = y0 * sinX + z1 * cosX;

        const persp = 3.6 / (3.6 - z2);
        const px = cx + x1 * scale * persp;
        const py = cy + y2 * scale * persp;

        let sx = px;
        let sy = py;
        if (p.spike > 1.0) {
          const sx0 = x0 * p.spike;
          const sy0 = y0 * p.spike;
          const sz0 = z0 * p.spike;
          const sx1 = sx0 * cosY - sz0 * sinY;
          const sz1 = sx0 * sinY + sz0 * cosY;
          const sy2 = sy0 * cosX - sz1 * sinX;
          const sz2 = sy0 * sinX + sz1 * cosX;
          const spersp = 3.6 / (3.6 - sz2);
          sx = cx + sx1 * scale * spersp;
          sy = cy + sy2 * scale * spersp;
        }

        const depthAlpha = Math.max(0.12, Math.min(0.95, (z2 + 1.5) / 3.0));
        let color = `rgba(118, 178, 232, ${depthAlpha * 0.65})`;
        if (p.spike > 1.0) {
          color =
            edge > 0.02
              ? `rgba(16, 185, 129, ${depthAlpha})`
              : edge < -0.02
              ? `rgba(244, 63, 94, ${depthAlpha})`
              : `rgba(34, 211, 238, ${depthAlpha})`;
        }

        projected.push({ x: px, y: py, z: z2, sx, sy, spike: p.spike, color });
      }

      projected.sort((a, b) => a.z - b.z);

      // Draw subtle wireframe mesh & radial spikes
      ctx.lineWidth = 1 * dpr;
      for (let i = 0; i < projected.length; i++) {
        const pt = projected[i];
        if (pt.spike > 1.0) {
          ctx.strokeStyle = pt.color;
          ctx.beginPath();
          ctx.moveTo(pt.x, pt.y);
          ctx.lineTo(pt.sx, pt.sy);
          ctx.stroke();

          ctx.fillStyle = pt.color;
          ctx.fillRect(pt.sx - 1.2 * dpr, pt.sy - 1.2 * dpr, 2.4 * dpr, 2.4 * dpr);
        } else {
          ctx.fillStyle = pt.color;
          ctx.fillRect(pt.x - 0.8 * dpr, pt.y - 0.8 * dpr, 1.6 * dpr, 1.6 * dpr);
        }
      }

      // Draw outer orbit ring
      ctx.strokeStyle = 'rgba(34, 211, 238, 0.14)';
      ctx.lineWidth = 1 * dpr;
      ctx.beginPath();
      ctx.ellipse(cx, cy, scale * 1.72, scale * 1.55, 0.15, 0, Math.PI * 2);
      ctx.stroke();

      animId = requestAnimationFrame(render);
    };

    animId = requestAnimationFrame(render);
    return () => cancelAnimationFrame(animId);
  }, []);

  const edgeCents = ((fairUp - askUp) * 100).toFixed(1);

  return (
    <div style={{ position: 'relative', width: '100%', height: '100%', minHeight: 270 }}>
      <canvas ref={canvasRef} style={{ width: '100%', height: '100%', display: 'block' }} />

      {/* Top-left callout badge */}
      <div
        style={{
          position: 'absolute',
          top: 8,
          left: 8,
          background: 'rgba(6, 11, 18, 0.85)',
          border: '1px solid #1e334d',
          borderRadius: 3,
          padding: '4px 7px',
          fontSize: 9,
          pointerEvents: 'none',
        }}
      >
        <div style={{ color: '#22d3ee', fontWeight: 700 }}>[FAIR-P SCAN · {marketLabel}]</div>
        <div style={{ color: '#dbe5f1', marginTop: 2 }}>
          UP FAIR {(fairUp * 100).toFixed(1)}c vs ASK {(askUp * 100).toFixed(1)}c{' '}
          <span style={{ color: Number(edgeCents) >= 0 ? '#10b981' : '#f43f5e' }}>
            ({Number(edgeCents) >= 0 ? '+' : ''}
            {edgeCents}c)
          </span>
        </div>
      </div>

      {/* Bottom-left signal bar */}
      <div
        style={{
          position: 'absolute',
          bottom: 6,
          left: 8,
          right: 8,
          background: 'rgba(8, 13, 21, 0.9)',
          border: '1px solid #2a2417',
          borderLeft: '2px solid #f59e0b',
          borderRadius: 3,
          padding: '5px 8px',
          fontSize: 9,
          display: 'flex',
          flexDirection: 'column',
          gap: 2,
          pointerEvents: 'none',
        }}
      >
        <div style={{ color: '#f59e0b', fontWeight: 700 }}>
          SIGNAL #{contractNum} | {marketLabel} | Z {zScore >= 0 ? '+' : ''}
          {zScore.toFixed(2)} | T-{tauSec}s
        </div>
        <div style={{ color: '#8ba3bf' }}>
          INVENTORY UP {upShares.toFixed(0)} · DN {downShares.toFixed(0)} SH | MATCHED{' '}
          <span style={{ color: '#10b981', fontWeight: 700 }}>{matchedPairs.toFixed(0)}</span> | HOLD · RE-CHECK
        </div>
      </div>
    </div>
  );
};
