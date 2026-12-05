"""Public-market data only. Never invokes the exchange order or wallet API."""
import asyncio
from collections import deque
from datetime import datetime, timezone
import json
import math
import sqlite3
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

def cross_checked_winner(gamma, market, expected):
    """Require agreement across official endpoints for the exact recorded tokens."""
    condition = expected["condition"]
    if (gamma.get("conditionId") != condition or market.get("condition_id") != condition
            or gamma.get("closed") is not True or market.get("closed") is not True):
        return None
    # Do not let an explicit non-final UMA status fall through to the fallback.
    if gamma.get("umaResolutionStatus") not in (None, "", "resolved"):
        return None
    try:
        outcomes = [x.upper() for x in array(gamma["outcomes"])]
        ids = array(gamma["clobTokenIds"])
        prices = [float(x) for x in array(gamma["outcomePrices"])]
        tokens = market["tokens"]
        if (len(outcomes) != 2 or len(ids) != 2 or len(set(ids)) != 2 or set(outcomes) != {"UP", "DOWN"}
                or sorted(prices) != [0., 1.] or len(tokens) != 2):
            return None
        sides = dict(zip(outcomes, ids, strict=True))
        if sides != expected["sides"] or {t["outcome"].upper(): t["token_id"] for t in tokens} != sides:
            return None
        if any(type(t.get("winner")) is not bool for t in tokens):
            return None
        winners = [t["outcome"].upper() for t in tokens if t["winner"]]
        winner = outcomes[prices.index(1.)]
        return winner if winners == [winner] else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None

class Journal:
    """Single writer, crash-safe append before updating volatile state."""
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)")
    def record(self, key, payload):
        with self.db:
            result = self.db.execute("INSERT OR IGNORE INTO journal(event_key,payload) VALUES (?,?)",
                                     (key, json.dumps(payload, allow_nan=False, sort_keys=True)))
            if not result.rowcount:
                stored, = self.db.execute("SELECT payload FROM journal WHERE event_key=?", (key,)).fetchone()
                if json.loads(stored) != payload:
                    raise ValueError("conflicting paper journal event")
        return bool(result.rowcount)
    def restore(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT payload FROM journal ORDER BY id")]


class Shadow:
    def __init__(self, sim, journal_path=None):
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
        self.settlement_errors = 0
        self.journal = Journal(journal_path) if journal_path else None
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
        if self.journal:
            events = self.journal.restore()
            if not events:
                self.journal.record("session", dict(kind="session", session=self.session, started=self.started))
            else:
                first, *events = events
                if first["kind"] != "session":
                    raise ValueError("paper journal missing session header")
                self.session, self.started = first["session"], first["started"]
                for event in events:
                    self.apply(event)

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
        self.record_fill(d,side,shares,gross,fee,now,mark["book_timestamp"])
        mark["last_fill"]={"side":side,"shares":shares,"cost":gross,"fee":fee,"snapshot":mark["book_timestamp"]}

    def append(self, key, event):
        if not self.journal or self.journal.record(key,event):
            self.apply(event)

    def record_fill(self, market, side, shares, cost, fee, now, book_time):
        event=dict(kind="fill",market=market,side=side,shares=shares,cost=cost,fee=fee,at=now,book_time=book_time)
        self.append(f"fill:{market['slug']}:{side}",event)

    def apply(self, event):
        if event["kind"] == "fill":
            data=event["market"]
            slug=data["slug"]
            pos=self.position(slug)
            pos[event["side"]]+=event["shares"]
            pos["cost"]+=event["cost"]+event["fee"]
            pos["fee"]+=event["fee"]
            pos["fills"]+=1
            pos["last"]=event["at"]
            self.fills+=1
            self.fee+=event["fee"]
            self.pending[slug]=data
        elif event["kind"] == "settlement":
            slug,winner=event["slug"],event["winner"]
            p=self.inventory.pop(slug)
            self.pending.pop(slug)
            pnl=p[winner]-p["cost"]
            self.pnl+=pnl
            self.peak=max(self.peak,self.pnl)
            self.loss_drawdown=max(self.loss_drawdown,self.peak-self.pnl)
            self.settled.append(dict(slug=slug,winner=winner,pnl=round(pnl,4),fee=round(p["fee"],4),time=event["at"]))
        else:
            raise ValueError("unknown paper journal event")

    async def settle(self,c,now):
        if now-self.last_settle_check<30:
            return
        self.last_settle_check=now
        due=[(s,d) for s,d in self.pending.items() if now>=d["end"]]
        if not due:
            return
        batch=due[:16]
        async def one(slug,d):
            try:
                row,market=await asyncio.gather(
                    self.get(c,f"{GAMMA}/markets/slug/{slug}"),
                    self.get(c,f"{CLOB}/markets/{d['condition']}"))
                winner=cross_checked_winner(row,market,d)
            except (ValueError,KeyError,TypeError,httpx.HTTPError):
                self.settlement_errors+=1
                return
            if winner and slug in self.pending:
                self.append("settlement:"+slug,dict(kind="settlement",slug=slug,winner=winner,at=now))
        await asyncio.gather(*(one(s,d) for s,d in batch))
        for slug,_ in batch:
            if slug in self.pending:
                self.pending[slug] = self.pending.pop(slug)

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
                    fees_usd=round(self.fee,4),settlement_fetch_errors=self.settlement_errors,journal_enabled=self.journal is not None,max_realized_drawdown_usd=round(self.loss_drawdown,4),recent_settlements=self.settled[-96:])
