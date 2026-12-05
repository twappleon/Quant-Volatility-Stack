import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

WORKER = r"""
import asyncio,json,os,sys
from types import SimpleNamespace
import httpx
from paper_preview import app,shadow,sim
from strict_shadow import cross_checked_winner
import strict_shadow
f=json.load(open(sys.argv[2]))
def market(x, i):
    g=x['gamma']
    return dict(slug=x['slug'],condition=g['conditionId'],sides=dict(zip(['UP','DOWN'],json.loads(g['clobTokenIds']))),
                strike=50000,rate=.07,begin=0,end=100+i)
fixture_by_slug={x['slug']:x for x in f}
fixture_by_id={x['gamma']['conditionId']:x for x in f}
async def mock_get(_,url,params=None):
    key=url.rsplit('/',1)[-1]
    if '/markets/slug/' in url:return fixture_by_slug.get(key,{}).get('gamma',{})
    if '/markets/' in url:return fixture_by_id.get(key,{}).get('book',{})
    raise AssertionError('unexpected network call')
shadow.get=mock_get
def stats(v):
    return tuple(v[k] for k in ('fills','open_markets','settled_markets','net_pnl_usd','fees_usd'))
async def main():
    t=httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=t,base_url='https://preview.example') as c:
        assert (await c.get('/api/paper-audit')).status_code==401
        assert (await c.post('/api/config')).status_code==404
        assert (await c.post('/api/order')).status_code==404
        c.cookies.set('qvs_paper',os.environ['PAPER_PREVIEW_ACCESS'])
        async def audit(): return (await c.get('/api/paper-audit')).json()
        if sys.argv[1]=='fill':
            assert stats(await audit())==(0,0,0,None,0)
            for i in range(16):
                shadow.record_fill(dict(slug=f'unresolved-{i}',condition=f'unknown-{i}',end=99,sides={}), 'UP',10.,5.,.175,77.,76.)
            shadow.last_spot=50000
            shadow.latest_price_ts=strict_shadow.time.time()
            shadow.prices.extend([50000]*24)
            strict_shadow.student_t_valuation=lambda **kw: SimpleNamespace(p_up=.95,p_down=.05,z_score=1.)
            for i,x in enumerate(f):
                m=market(x,i)
                m['end']=strict_shadow.time.time()+90
                shadow.update('BTC-5M',m, ([(.5,20.)],.49,shadow.latest_price_ts),
                              ([(.5,20.)],.49,shadow.latest_price_ts),80.+i)
                g,b=x['gamma'],x['book']
                assert cross_checked_winner(g,b,m)==x['expected'].upper()
                assert cross_checked_winner(g,b,{**m,'sides':{'UP':'bad','DOWN':'bad'}}) is None
                assert cross_checked_winner(g,{**b,'closed':False},m) is None
                assert cross_checked_winner({**g,'umaResolutionStatus':'disputed'},b,m) is None
            a=await audit()
            assert stats(a)==(18,18,0,None,3.15),a
            print(a['session'])
        else:
            assert (await audit())['session']==sys.argv[3]
            if sys.argv[1]=='settle':
                assert stats(await audit())==(18,18,0,None,3.15)
                now=strict_shadow.time.time()+120
                await shadow.settle(None,now)
                assert (await audit())['settled_markets']==0
                await shadow.settle(None,now+31)
            a=await audit()
            assert stats(a)==(18,16,2,-.35,3.15),a
            by_win={x['winner']:x['pnl'] for x in a['recent_settlements']}
            assert by_win=={'UP':4.825,'DOWN':-5.175},by_win
            assert len({x['slug'] for x in a['recent_settlements']})==2
            await shadow.settle(None,strict_shadow.time.time()+240)
            assert stats(await audit())==(18,16,2,-.35,3.15)
            assert not sim.live_executor.env_enabled
asyncio.run(main())
"""

class TestPreviewReconciliation(unittest.TestCase):
    def test_web_audit_across_three_real_processes(self):
        root=Path(__file__).resolve().parents[1]
        fixtures=root/'tests'/'preview_resolution_fixtures.json'
        with tempfile.TemporaryDirectory() as work:
            env={**os.environ,'PAPER_PREVIEW_ACCESS':'synthetic-test-secret-'+'x'*32,
                 'PAPER_JOURNAL_PATH':str(Path(work)/'ledger.sqlite')}
            def run(mode,*args):
                return subprocess.run([sys.executable,'-c',WORKER,mode,str(fixtures),*args],env=env,cwd=root,
                    capture_output=True,text=True,check=False,timeout=30)
            a=run('fill'); self.assertEqual(a.returncode,0,a.stderr)
            session=a.stdout.strip().splitlines()[-1]
            for mode in ('settle','restart'):
                a=run(mode,session); self.assertEqual(a.returncode,0,a.stderr)
