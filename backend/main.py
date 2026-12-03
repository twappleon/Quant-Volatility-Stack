"""
Quant Volatility Stack — FastAPI + WebSocket Backend Server
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from pydantic import BaseModel

from quant_engine import HARParams, calibrate_har_ols, compute_realized_variance
from simulator import QuantStackSimulator

sim = QuantStackSimulator(seed=42)
connected_clients: set[WebSocket] = set()


async def _simulation_loop() -> None:
    while True:
        await asyncio.sleep(1.0)
        sim.step(dt_seconds=1.0)
        if connected_clients:
            payload = sim.get_snapshot()
            stale: list[WebSocket] = []
            for ws in list(connected_clients):
                try:
                    await ws.send_json(payload)
                except Exception:
                    stale.append(ws)
            for ws in stale:
                connected_clients.discard(ws)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_simulation_loop())
    try:
        yield
    finally:
        sim.live_feeds.stop()
        task.cancel()


app = FastAPI(title="Quant Volatility Stack API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ConfigUpdate(BaseModel):
    mode: str | None = None
    execution_mode: str | None = None
    nu: float | None = None
    edge_threshold_cents: float | None = None
    base_order_notional: float | None = None
    max_epoch_notional_per_side: float | None = None
    beta_0: float | None = None
    beta_1: float | None = None
    beta_5: float | None = None
    beta_15: float | None = None
    selected_market: str | None = None
    running: bool | None = None


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "tick": sim.tick_count, "running": sim.running}


@app.get("/api/snapshot")
def get_snapshot() -> dict[str, Any]:
    return sim.get_snapshot()


@app.post("/api/config")
async def update_config(cfg: ConfigUpdate) -> dict[str, Any]:
    if cfg.mode is not None:
        sim.set_mode(cfg.mode)
    if cfg.execution_mode in ("maker", "taker"):
        sim.execution_mode = cfg.execution_mode
    if cfg.nu is not None:
        sim.nu = max(2.1, min(30.0, cfg.nu))
    if cfg.edge_threshold_cents is not None:
        sim.edge_threshold = max(0.5, min(25.0, cfg.edge_threshold_cents)) / 100.0
    if cfg.base_order_notional is not None:
        sim.base_order_notional = max(5.0, min(1000.0, cfg.base_order_notional))
    if cfg.max_epoch_notional_per_side is not None:
        sim.max_epoch_notional_per_side = max(10.0, min(2000.0, cfg.max_epoch_notional_per_side))
    if cfg.beta_0 is not None:
        sim.har_params.beta_0 = cfg.beta_0
    if cfg.beta_1 is not None:
        sim.har_params.beta_1 = cfg.beta_1
    if cfg.beta_5 is not None:
        sim.har_params.beta_5 = cfg.beta_5
    if cfg.beta_15 is not None:
        sim.har_params.beta_15 = cfg.beta_15
    if cfg.selected_market is not None and cfg.selected_market in sim.markets:
        sim.selected_market_id = cfg.selected_market
    if cfg.running is not None:
        sim.running = cfg.running
    sim._persist_stats()
    return sim.get_snapshot()


@app.get("/api/settlements")
def get_settlements(mode: str | None = None, limit: int = 100) -> dict[str, Any]:
    target_mode = mode or sim.mode
    rows = sim.storage.get_settlements(target_mode, limit=min(500, max(1, limit)))
    return {"mode": target_mode, "count": len(rows), "settlements": rows}


@app.post("/api/reset")
def reset_mode() -> dict[str, Any]:
    sim.reset_current_mode()
    return sim.get_snapshot()


class LiveArmRequest(BaseModel):
    armed: bool
    reset_kill: bool = False


@app.get("/api/live/status")
def live_status() -> dict[str, Any]:
    return sim.live_executor.get_status()


@app.post("/api/live/arm")
def live_arm(req: LiveArmRequest) -> dict[str, Any]:
    if req.reset_kill:
        sim.live_executor.reset_kill_switch()
    ok, msg = sim.live_executor.arm(req.armed)
    return {"ok": ok, "message": msg, "status": sim.live_executor.get_status()}


@app.post("/api/live/kill")
def live_kill() -> dict[str, Any]:
    res = sim.live_executor.trigger_kill_switch("Manual emergency kill-switch via API")
    sim.running = False
    return {"result": res, "status": sim.live_executor.get_status()}


@app.post("/api/calibrate")
def calibrate_har() -> dict[str, Any]:
    """Run Ridge-OLS calibration on the selected market's recent price history."""
    st = sim.markets[sim.selected_market_id]
    prices = list(st.prices)
    if len(prices) < 300:
        return {"calibrated": False, "har_params": sim.har_params.to_dict()}

    rv1_list, rv5_list, rv15_list, target_list = [], [], [], []
    for idx in range(180, len(prices) - 60, 15):
        hist = prices[:idx]
        fut = prices[idx : idx + 60]
        rv1_list.append(compute_realized_variance(hist, 60))
        rv5_list.append(compute_realized_variance(hist, 300))
        rv15_list.append(compute_realized_variance(hist, 900))
        target_list.append(compute_realized_variance(fut, 60))

    sim.har_params = calibrate_har_ols(rv1_list, rv5_list, rv15_list, target_list)
    return {"calibrated": True, "har_params": sim.har_params.to_dict()}


@app.websocket("/ws/stream")
async def ws_stream(websocket: WebSocket) -> None:
    await websocket.accept()
    connected_clients.add(websocket)
    try:
        await websocket.send_json(sim.get_snapshot())
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        connected_clients.discard(websocket)
    except Exception:
        connected_clients.discard(websocket)


_dist_dir = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _dist_dir.exists():
    app.mount("/", StaticFiles(directory=str(_dist_dir), html=True), name="static")
