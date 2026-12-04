# Quant Volatility Stack

Polymarket 5m/15m Crypto Up/Down Quantitative Trading Terminal & Paper/Shadow Simulator.

- Telegram: https://t.me/rockettem

## Dashboard preview

![Quant Volatility Stack dashboard in Shadow Mode](docs/images/shadow-mode-dashboard.png)

Shadow Mode uses live market data with simulated fills. The displayed P&L is simulated, not a live trading result.

## Core Models

1. **HAR Volatility Model** (`backend/quant_engine.py`):
   $$\ln(v_\tau) = \beta_0 + \beta_1 \ln(RV_1) + \beta_5 \ln(RV_5) + \beta_{15} \ln(RV_{15})$$
   Predicts return variance $v_\tau$ over remaining contract time $\tau$ from 1m, 5m, and 15m realized variances, with Ridge-OLS calibration (`/api/calibrate`).

2. **Student-t Valuation Model** (`backend/quant_engine.py`):
   $$p_{\text{Up}} = 1 - T_\nu\left(\frac{\ln(K / S) - \mu_\tau}{s_\tau}\right)$$
   Computes exact Student-t tail probabilities for fat-tailed crypto returns.

3. **Dynamic Hedge / Flip-to-Opposite-Side** (`backend/simulator.py`):
   Monitors orderbook edge vs. model fair value and dynamically hedges/flips opposite-side shares when `pair_cost < 0.985` or edge reverses.

4. **Sim Mode & Shadow Mode** (`backend/live_feeds.py`):
   - **SIM MODE**: Stochastic volatility + jump-diffusion spot & synthetic CLOB orderbook.
   - **SHADOW (LIVE)**: Live Binance spot WebSocket + Polymarket Gamma/CLOB orderbook polling (paper fills, zero real-money execution).

## Quick Start

### Backend
```bash
cd backend
uv venv .venv
uv pip install fastapi uvicorn websockets pytest httpx
.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8765
```

### Frontend
```bash
cd frontend
npm install
npm run build   # served automatically by FastAPI on http://127.0.0.1:8765
```

### Tests
```bash
cd backend
.venv/bin/pytest -v
```
