"""Public-market data only. Never invokes the exchange order or wallet API."""
import asyncio
from collections import deque
from datetime import datetime, timezone
import json
import math
import time
import uuid
import httpx
from quant_engine import student_t_valuation

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
COIN = "https://api.exchange.coinbase.com/products/BTC-USD"
WINDOWS = (5, 15)

def timestamp(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()

def array(s):
    return json.loads(s) if isinstance(s, str) else s

def take(levels, max_usd, max_px):
    shares = gross = fee_weight = 0.
    for px, qty in levels:
        if px > max_px or max_usd - gross < 1e-8:
            break
        n = min(qty, (max_usd - gross)/px)
        shares += n
        gross += n*px
        fee_weight += n*px*(1-px)
    return shares, gross, fee_weight

def official_winner(row, condition):
    if row.get("conditionId") != condition or row.get("closed") is not True:
        return None
    if row.get("umaResolutionStatus") != "resolved":
        return None
    outcomes, prices = array(row["outcomes"]), list(map(float, array(row["outcomePrices"])))
    if len(outcomes) != 2 or {x.lower() for x in outcomes} != {"up","down"} or sorted(prices) != [0.,1.]:
        return None
    return outcomes[prices.index(1.)].upper()

class Shadow:
    def __init__(self, sim):
        self.sim = sim
        self.session = uuid.uuid4().hex[:12]
        self.started = time.time()
        self.prices = deque(maxlen=420)
        self.latest_price_ts = 0.
        self.meta = {}
        self.active = {}
        self.stale = {}
        self.inventory = {}
        self.pending = {}
        self.settled = []
        self.fills = 0
        self.fee = 0.
        self.last_settle_check = 0.
        self.last_spot = 0.
        self.last_live = 0.
        self.last_error = ""
        self.last_markets = {}
        self.loss_drawdown = self.peak = self.pnl = 0.
        self.sim.mode = "shadow"
        self.sim.execution_mode = "taker"
        self.sim.reset_current_mode()
        self.sim.pnl_history.clear()
        self.sim.decision_log.clear()
        self.sim.fill_grid = [[0]*18 for _ in range(6)]
        for m in sim.markets.values():
            for attr in ("prices","candles","edge_history","vol_history"):
                getattr(m,attr).clear()
            m.last_valuation = None

    async def get(self, c, url, params=None):
        r = await c.get(url, params=params)
        r.raise_for_status()
        return r.json()

    async def market(self, c, minutes, now):
        key = f"BTC-{minutes}M"
        span = minutes*60
        begin = int(now//span)*span
        slug = f"btc-updown-{minutes}m-{begin}"
        data = self.meta.get(slug)
        if data is None:
            row = await self.get(c, f"{GAMMA}/markets/slug/{slug}")
            if row.get("slug") != slug or not row.get("conditionId"):
                raise ValueError("market identity")
            start, end = timestamp(row["eventStartTime"]),timestamp(row["endDate"])
            if start != begin or end != begin+span or row.get("closed") or not row.get("acceptingOrders"):
                raise ValueError("market not active")
            sides = dict(zip((s.upper() for s in array(row["outcomes"])), array(row["clobTokenIds"]), strict=True))
            if set(sides) != {"UP","DOWN"}:
                raise ValueError("outcomes not binary")
            fee = row.get("feeSchedule") or {}
            rate = 0. if row.get("feesEnabled") is False else float(fee["rate"])
            if not 0 <= rate <= 0.25 or (rate and fee.get("exponent") != 1):
                raise ValueError("unknown fee schedule")
            def dt(t): return datetime.fromtimestamp(t,timezone.utc).isoformat()
            candles = await self.get(c,COIN+"/candles",{"granularity":60,"start":dt(begin),"end":dt(begin+60)})
            strike = next(float(k[3]) for k in candles if int(k[0])==begin)
            if not math.isfinite(strike) or strike<=0:
                raise ValueError("spot reference invalid")
            data = self.meta[slug] = dict(slug=slug,begin=begin,end=end,condition=row["conditionId"],sides=sides,strike=strike,rate=rate)
        async def book(token):
            b = await self.get(c,CLOB+"/book",{"token_id":token})
            if str(b.get("asset_id")) != str(token) or b.get("market") != data["condition"]:
                raise ValueError("book identity mismatch")
            book_ts = float(b["timestamp"])/1000
            local = time.time()
            if not 0 <= local-book_ts <= 12:
                raise ValueError("stale exchange book")
            asks = sorted((float(x["price"]),float(x["size"])) for x in b["asks"] if 0<float(x["price"])<1 and 0<float(x["size"])<1e12)
            bids = [float(x["price"]) for x in b["bids"] if 0<float(x["price"])<1 and float(x["size"])>0]
            if not asks or not bids or max(bids)>asks[0][0]:
                raise ValueError("invalid book")
            return asks, max(bids), book_ts
        up, down = await asyncio.gather(book(data["sides"]["UP"]),book(data["sides"]["DOWN"]))
        if abs(up[2]-down[2])>8 or time.time()+8>=data["end"]:
            raise ValueError("book synchronization or expiry")
        return key,data,up,down

    def position(self, slug):
        return self.inventory.setdefault(slug,{"UP":0.,"DOWN":0.,"cost":0.,"fee":0.,"fills":0,"last":0.})

    def update(self, key,d,up,down,now):
        st = self.sim.markets[key]
        st.spot, st.strike, st.epoch_start, st.contract_num = self.last_spot,d["strike"],d["begin"],int(d["begin"])
        st.ask_up,st.bid_up,st.ask_down,st.bid_down = up[0][0][0],up[1],down[0][0][0],down[1]
        st.up_shares=st.down_shares=0.
        pos = self.inventory.get(d["slug"])
        if pos:
            st.up_shares,st.down_shares=pos["UP"],pos["DOWN"]
        mark = dict(source="Polymarket CLOB REST", slug=d["slug"], spot=self.last_spot, spot_timestamp=self.latest_price_ts,
                    strike=d["strike"], strike_source="Coinbase opening candle; model proxy, not settlement", condition=d["condition"],
                    up=st.ask_up,down=st.ask_down,up_depth_shares=up[0][0][1],down_depth_shares=down[0][0][1],
                    book_timestamp=min(up[2],down[2]),valid=True,fee_rate=d["rate"],end=d["end"])
        self.last_markets[key]=mark
        if time.time()-self.latest_price_ts>10 or len(self.prices)<24 or now >= d["end"]-20:
            mark["model_status"]="warming or expiring"
            return
        val=student_t_valuation(spot=st.spot,strike=st.strike,tau_seconds=d["end"]-now,
             horizon_seconds=st.config.horizon_seconds, prices=list(self.prices),har_params=self.sim.har_params,nu=self.sim.nu)
        st.last_valuation=val
        p_up,p_down=val.p_up,val.p_down
        edge_up=p_up-st.ask_up-d["rate"]*st.ask_up*(1-st.ask_up)
        edge_down=p_down-st.ask_down-d["rate"]*st.ask_down*(1-st.ask_down)
        mark.update(model_status="ready", fair_up=p_up,edge_up=edge_up,edge_down=edge_down)
        st.edge_history.append({"t":self.sim.tick_count,"edge_up":round(edge_up*100,2),"edge_dn":round(edge_down*100,2),
             "z":round(val.z_score,3),"fair_up":round(p_up,4),"ask_up":st.ask_up})
        # Fixed small test notional, Taker only. No Maker fill inference.
        # A single entry per market/side avoids consuming unchanged depth twice.
        side = "UP" if edge_up>=edge_down else "DOWN"
        edge, ask, levels, fair = (edge_up,st.ask_up,up[0],p_up) if side=="UP" else (edge_down,st.ask_down,down[0],p_down)
        if not .30<=ask<=.95 or edge<self.sim.edge_threshold:
            return
        if pos and (pos["fills"]>=2 or pos[side]>0 or now-pos["last"]<10):
            return
        shares,gross,w=take(levels,5.,ask)
        if shares<5. or gross<4.95:
            return
        fee=d["rate"]*w
        pos=self.position(d["slug"])
        pos[side]+=shares; pos["cost"]+=gross+fee; pos["fee"]+=fee; pos["fills"]+=1; pos["last"]=now
        self.fills+=1; self.fee+=fee
        self.pending[d["slug"]]=d
        mark["last_fill"]={"side":side,"shares":shares,"cost":gross,"fee":fee,"snapshot":mark["book_timestamp"]}

    async def settle(self,c,now):
        if now-self.last_settle_check<30:
            return
        self.last_settle_check=now
        due=[(s,d) for s,d in self.pending.items() if now>=d["end"]][:16]
        async def one(slug,d):
            try:
                row=await self.get(c,f"{GAMMA}/markets/slug/{slug}")
                winner=official_winner(row,d["condition"])
            except (ValueError,KeyError,TypeError,httpx.HTTPError):
                return
            if winner:
                p=self.inventory.pop(slug)
                self.pending.pop(slug)
                pnl=p[winner]-p["cost"]
                self.pnl+=pnl; self.peak=max(self.peak,self.pnl)
                self.loss_drawdown=max(self.loss_drawdown,self.peak-self.pnl)
                self.settled.append(dict(slug=slug,winner=winner,pnl=round(pnl,4),fee=round(p["fee"],4),time=now))
        await asyncio.gather(*(one(s,d) for s,d in due))

    async def poll(self):
        async with httpx.AsyncClient(timeout=4.,trust_env=True,headers={"Cache-Control":"no-cache"}) as c:
            while True:
                now=time.time()
                self.active={}
                self.last_markets={}
                try:
                    ticker=await self.get(c,COIN+"/ticker")
                    ts=timestamp(ticker["time"])
                    px=float(ticker["price"])
                    if not 0<=time.time()-ts<=10 or not math.isfinite(px) or px<=0:
                        raise ValueError("Coinbase quote stale")
                    if self.latest_price_ts and ts-self.latest_price_ts>12:
                        self.prices.clear()
                    if ts>self.latest_price_ts:
                        self.prices.append(px)
                    self.latest_price_ts,self.last_spot=ts,px
                    self.last_error=""
                    for out in await asyncio.gather(*(self.market(c,m,now) for m in WINDOWS),return_exceptions=True):
                        if isinstance(out,Exception):
                            self.last_error=(self.last_error+" / "+type(out).__name__+": "+str(out))[-280:]
                            continue
                        key,d,up,dn=out
                        if time.time()-self.latest_price_ts>10:
                            self.last_error="spot expired before books were received"
                            continue
                        self.active[key]=d["slug"]
                        self.update(key,d,up,dn,time.time())
                        self.last_live=time.time()
                except Exception as e:
                    self.last_error=type(e).__name__+": "+str(e)[:160]
                await self.settle(c,time.time())
                if len(self.meta)>120:
                    for old in list(self.meta)[:-80]: self.meta.pop(old,None)
                await asyncio.sleep(2.5)

    def audit(self):
        now=time.time()
        live={k:m for k,m in self.last_markets.items() if now-m["book_timestamp"]<=12 and now-m["spot_timestamp"]<=10 and now<m["end"]}
        return dict(session=self.session,started=self.started,checked=now,status="live-paper" if live else "waiting-live-feed",
                    markets=live,error=self.last_error, last_live=self.last_live, observations=len(self.prices), fills=self.fills,
                    open_markets=len(self.pending),settled_markets=len(self.settled),net_pnl_usd=round(self.pnl,4) if self.settled else None,
                    fees_usd=round(self.fee,4),max_realized_drawdown_usd=round(self.loss_drawdown,4),recent_settlements=self.settled[-96:])
