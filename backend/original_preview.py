"""Hosting-only guard: runs the original ASGI application and engine."""
import hmac, json, os
os.environ["LIVE_TRADING_ENABLED"] = "false"
os.environ["AUTO_REDEEM_ENABLED"] = "false"
from main import app as original, sim
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, JSONResponse

KEY = os.environ.get("PAPER_PREVIEW_ACCESS", "")
if len(KEY) < 32 or sim.live_executor.env_enabled or sim.live_executor.armed:
    raise RuntimeError("Private Paper preview not configured safely")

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
        sim.set_mode("shadow")  # Original configuration method, no strategy changes.
        return await original(scope, receive, send)
    req = Request({**scope, "type": "http"}, receive)
    if ty == "websocket":
        if route == "/ws/stream" and authorized(req) and same_origin(req):
            return await original(scope, receive, send)
        return await send({"type": "websocket.close", "code": 1008})
    method = scope.get("method")
    response = PlainTextResponse("Not found", status_code=404)
    if route == "/api/health" and method == "GET":
        response = JSONResponse({"status":"ok","build":"original-preview","mode":sim.mode,"execution_mode":sim.execution_mode,"real_execution":False})
    elif route == "/preview-access" and method == "POST" and same_origin(req):
        try:
            raw = b""
            async for chunk in req.stream():
                raw += chunk
                if len(raw)>512:
                    break
            token=json.loads(raw).get("token") if len(raw)<=512 else None
        except (ValueError, AttributeError, TypeError):
            token=None
        if isinstance(token,str) and len(token)==len(KEY) and hmac.compare_digest(token.encode(),KEY.encode()):
            response=JSONResponse({"ok":True})
            response.set_cookie("qvs_paper",KEY,max_age=86400,secure=True,httponly=True,samesite="strict")
        else:
            response=PlainTextResponse("Unauthorized",status_code=401)
    elif method in {"GET","HEAD"} and (route in {"/","/api/snapshot","/api/settlements","/api/live/status"} or route.startswith("/assets/")):
        if authorized(req):
            return await original(scope,receive,send)
        response=HTMLResponse(LOGIN) if route=="/" else PlainTextResponse("Unauthorized",status_code=401)
    elif method=="POST" and route in {"/api/config","/api/calibrate","/api/reset"}:
        if authorized(req) and same_origin(req):
            return await original(scope,receive,send)
        response=PlainTextResponse("Unauthorized",status_code=401)
    response.headers["Cache-Control"]="no-store"
    response.headers["Referrer-Policy"]="no-referrer"
    return await response(scope,receive,send)
