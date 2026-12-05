"""Authenticated, simulation-only ASGI entrypoint for hosted preview."""
import asyncio
import hmac
import json
import os
import secrets
from http.cookies import SimpleCookie
os.environ["LIVE_TRADING_ENABLED"] = "false"
os.environ["AUTO_REDEEM_ENABLED"] = "false"
from main import app as internal, sim
from strict_shadow import Shadow
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, JSONResponse

KEY = os.environ.get("PAPER_PREVIEW_ACCESS", "")
assert len(KEY) >= 32, "PAPER_PREVIEW_ACCESS must be a strong token"
assert not sim.live_executor.env_enabled and not sim.live_executor.armed
JOURNAL_PATH = os.environ.get("PAPER_JOURNAL_PATH", "")
assert os.path.isabs(JOURNAL_PATH), "PAPER_JOURNAL_PATH must be an absolute path on persistent storage"
shadow = Shadow(sim, JOURNAL_PATH)
original_snapshot = sim.get_snapshot

def strict_snapshot():
    audit = shadow.audit()
    snap = original_snapshot()
    snap["paper_audit"] = audit
    snap["markets"] = {k:v for k,v in snap["markets"].items() if k in {"BTC-5M","BTC-15M"}}
    snap["phase_portrait"] = [v for v in snap["phase_portrait"] if v["id"] in audit["markets"]]
    for k, m in snap["markets"].items():
        if k not in audit["markets"]:
            for field in ("spot","strike","ask_up","ask_down","bid_up","bid_down","p_up","p_down","tau_sec"):
                m[field] = 0
    snap["ask_curve"] = []
    snap["kpis"].update(all_time_pnl=audit["net_pnl_usd"] or 0.,win_rate=0.,avg_fill=0.,avg_hold_sec=0)
    snap["feed_status"].update(binance_connected=bool(audit["markets"]),poly_connected=bool(audit["markets"]),
                               poly_ws_connected=False,spot_source="coinbase_rest" if audit["markets"] else "offline",
                               poly_active_markets=list(audit["markets"]),binance_error="",poly_error=audit["error"])
    return snap

sim.get_snapshot = strict_snapshot
sim.step = lambda *args, **kw: setattr(sim, "tick_count", sim.tick_count + 1)

LOGIN = """<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer"><title>Quant Volatility Stack | Paper Preview</title><style>body{background:#080f19;color:#fff;font:16px system-ui;margin:2rem}main{max-width:34rem;margin:10vh auto}input,button{font:inherit;padding:.6rem}</style><main><h1>Quant Volatility Stack</h1><p>私人模擬儀表板。請從 Dot 提供的專用連結開啟，或貼上預覽存取碼。</p><form><input type="password" autocomplete="off" aria-label="預覽存取碼" required><button>開啟</button></form><p role="status"></p></main><script>
const form=document.querySelector('form'), status=document.querySelector('[role=status]');
async function enter(token) {status.textContent='驗證中…'; try {const r=await fetch('/preview-access',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token})}); if(r.ok){location.reload();return;}status.textContent='存取碼無效。';}catch {status.textContent='後端未回應，請稍後重試。';}}
form.addEventListener('submit',e=>{e.preventDefault();enter(form.querySelector('input').value.trim());});
const token=location.hash.slice(1);if(token){history.replaceState(null,'',location.pathname);enter(token);}
</script></html>"""

def same_origin(req):
    host = req.headers.get("host", "")
    origin = req.headers.get("origin", "")
    allowed = {"https://" + host}
    if host.split(":")[0] in {"127.0.0.1", "localhost"}:
        allowed.add("http://" + host)
    return origin in allowed

def authorized(req):
    candidate = req.cookies.get("qvs_paper", "")
    return len(candidate) == len(KEY) and hmac.compare_digest(candidate.encode(), KEY.encode())

async def app(scope, receive, send):
    route, ty = scope.get("path"), scope["type"]
    if ty == "lifespan":
        task = asyncio.create_task(shadow.poll())
        try:
            return await internal(scope, receive, send)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    req = Request({**scope, "type": "http"}, receive)
    if ty == "websocket":
        if route == "/ws/stream" and authorized(req) and same_origin(req):
            return await internal(scope, receive, send)
        return await send({"type": "websocket.close", "code": 1008})
    method = scope.get("method")
    response = PlainTextResponse("Not found", status_code=404)
    if route == "/api/health" and method == "GET":
        response = JSONResponse({"status":"ok","mode":"live-market-paper"})
    elif route == "/api/paper-audit" and method == "GET":
        response = JSONResponse(shadow.audit()) if authorized(req) else PlainTextResponse("Unauthorized",status_code=401)
    elif route == "/preview-access" and method == "POST" and same_origin(req):
        try:
            raw = b""
            async for chunk in req.stream():
                raw += chunk
                if len(raw) > 512:
                    break
            candidate = json.loads(raw).get("token") if len(raw) <= 512 else None
        except (ValueError, AttributeError, TypeError):
            candidate = None
        if isinstance(candidate, str) and len(candidate) == len(KEY) and hmac.compare_digest(candidate.encode(), KEY.encode()):
            response = JSONResponse({"ok":True})
            response.set_cookie("qvs_paper", KEY, max_age=86400, secure=True, httponly=True, samesite="strict")
        else:
            response = PlainTextResponse("Unauthorized", status_code=401)
    elif method in {"GET", "HEAD"} and (route in {"/", "/api/snapshot"} or route.startswith("/assets/")):
        if authorized(req):
            return await internal(scope, receive, send)
        if route == "/":
            response = HTMLResponse(LOGIN)
        else:
            response = PlainTextResponse("Unauthorized", status_code=401)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return await response(scope, receive, send)
