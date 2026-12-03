import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from quant_engine import (
    HARParams,
    calibrate_har_ols,
    compute_realized_variance,
    har_predict_variance,
    student_t_cdf,
    student_t_valuation,
)
from simulator import QuantStackSimulator
from live_feeds import LiveBookSnapshot, LiveFeedManager
from live_executor import LiveExecutor, OpenOrder, encode_redeem_calldata
from storage import QuantStorage


def test_student_t_cdf_symmetry_and_known_values():
    assert abs(student_t_cdf(0.0, 4.0) - 0.5) < 1e-9
    # Symmetry: T(-x) + T(x) = 1
    for x in [0.5, 1.5, 3.0]:
        assert abs(student_t_cdf(-x, 5.0) + student_t_cdf(x, 5.0) - 1.0) < 1e-9
    # Known value for nu=1 (Cauchy): CDF(1) = 0.75
    assert abs(student_t_cdf(1.0, 1.0) - 0.75) < 1e-7
    # High nu approaches standard normal: Phi(1.96) ~= 0.975
    assert abs(student_t_cdf(1.96, 1000.0) - 0.975) < 5e-4


def test_har_and_student_t_valuation():
    prices = [100.0 * math.exp(0.0005 * math.sin(i * 0.3)) for i in range(1000)]
    params = HARParams(beta_0=-0.2, beta_1=0.4, beta_5=0.35, beta_15=0.2)
    val_at_strike = student_t_valuation(
        spot=100.0,
        strike=100.0,
        tau_seconds=300.0,
        horizon_seconds=300.0,
        prices=prices,
        har_params=params,
        nu=4.5,
    )
    assert abs(val_at_strike.p_up - 0.5) < 1e-4
    assert abs(val_at_strike.p_up + val_at_strike.p_down - 1.0) < 1e-9

    val_above = student_t_valuation(
        spot=101.0,
        strike=100.0,
        tau_seconds=300.0,
        horizon_seconds=300.0,
        prices=prices,
        har_params=params,
        nu=4.5,
    )
    assert val_above.p_up > 0.55


def test_ols_calibration():
    rv1 = [0.0001 * (1 + (i % 5)) for i in range(40)]
    rv5 = [0.00012 * (1 + (i % 3)) for i in range(40)]
    rv15 = [0.00015 for _ in range(40)]
    target = [math.exp(-0.3 + 0.5 * math.log(rv1[i]) + 0.3 * math.log(rv5[i]) + 0.2 * math.log(rv15[i])) for i in range(40)]
    fitted = calibrate_har_ols(rv1, rv5, rv15, target, ridge=1e-6)
    assert abs(fitted.beta_1 - 0.5) < 0.05


def test_simulator_step_and_snapshot(tmp_path):
    store = QuantStorage(tmp_path / "test.db")
    sim = QuantStackSimulator(seed=7, storage=store)
    for _ in range(10):
        sim.step(dt_seconds=1.0)
    snap = sim.get_snapshot()
    assert "BTC-15M" in snap["markets"]
    assert "kpis" in snap
    assert len(snap["ask_curve"]) == 12
    assert len(snap["phase_portrait"]) == 5


def test_sqlite_persistence_roundtrip(tmp_path):
    db_file = tmp_path / "persist.db"
    store = QuantStorage(db_file)
    store.set_kv("stats:shadow", {"all_time_pnl": 123.45, "total_wins": 4, "total_losses": 1, "flips_count": 9})
    store.record_settlement(
        ts=1000.0,
        mode="shadow",
        execution_mode="maker",
        market_id="BTC-15M",
        contract_num=48240,
        outcome="UP",
        up_shares=50.0,
        down_shares=30.0,
        total_cost=40.0,
        payout=50.0,
        pnl=10.0,
    )
    sim2 = QuantStackSimulator(seed=7, storage=QuantStorage(db_file))
    sim2._load_mode_state("shadow")
    assert sim2.all_time_pnl == 123.45
    assert sim2.total_wins == 4
    assert len(sim2.settlement_pnls) == 1
    assert sim2.settlement_pnls[0] == 10.0


def test_live_feed_parsers():
    assert LiveFeedManager._match_market_id("Bitcoin Up or Down - 15m") == "BTC-15M"
    assert LiveFeedManager._match_market_id("Bitcoin Up or Down - December 19, 11:35AM-11:40AM ET", "5m") == "BTC-5M"
    assert LiveFeedManager._match_market_id("Solana Up or Down - August 5, 10:45AM-11:00AM ET", "15m") == "SOL-15M"
    assert LiveFeedManager._match_market_id("Ethereum Up or Down - 15 min") == "ETH-15M"
    assert LiveFeedManager._match_market_id("Solana Up or Down - 15-minute") == "SOL-15M"
    assert LiveFeedManager._match_market_id("BTC Up or Down - 5m") == "BTC-5M"
    assert LiveFeedManager._match_market_id("XRP Up or Down - 5m") == "XRP-5M"
    assert LiveFeedManager._match_market_id("US Election 2028") is None

    bid, ask, lvls = LiveFeedManager._parse_poly_book(
        {
            "bids": [{"price": "0.48", "size": "120"}, {"price": "0.49", "size": "80"}],
            "asks": [{"price": "0.52", "size": "90"}, {"price": "0.51", "size": "50"}],
        }
    )
    assert bid == 0.49
    assert ask == 0.51
    assert lvls[0] == (0.51, 50.0)


def test_clob_ws_message_updates_book():
    mgr = LiveFeedManager()
    mgr._token_to_market["tok_up"] = ("BTC-15M", "UP")
    mgr.poly_books["BTC-15M"] = LiveBookSnapshot(
        market_id="BTC-15M",
        question="BTC Up or Down - 15m",
        strike=96000.0,
        start_ts=1000.0,
        end_ts=1900.0,
        up_token_id="tok_up",
        down_token_id="tok_dn",
        ask_up=0.52,
        bid_up=0.48,
        ask_down=0.52,
        bid_down=0.48,
    )
    mgr._apply_clob_ws_message(
        {
            "event_type": "book",
            "asset_id": "tok_up",
            "bids": [{"price": "0.55", "size": "100"}],
            "asks": [{"price": "0.57", "size": "250"}],
        }
    )
    assert mgr.poly_books["BTC-15M"].bid_up == 0.55
    assert mgr.poly_books["BTC-15M"].ask_up == 0.57
    assert mgr.poly_books["BTC-15M"].asks_up_levels[0] == (0.57, 250.0)


def test_live_executor_safety_lock_and_kill_switch(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LIVE_TRADING_ENABLED=false\nRISK_MAX_ORDER_USD=5.0\n", encoding="utf-8")
    ex = LiveExecutor(env_path=env_file)
    ok, msg = ex.arm(True)
    assert not ok
    assert "LIVE_TRADING_ENABLED" in msg

    res = ex.place_limit_order("BTC-15M", "tok_up", "UP", 0.5, 4.0)
    assert res["submitted"] is False
    assert res["status"] == "BLOCKED"

    k = ex.trigger_kill_switch("test stop")
    assert k["kill_switch_triggered"] is True
    assert ex.armed is False


def test_live_executor_min_shares_and_fill_sync(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LIVE_TRADING_ENABLED=false\n", encoding="utf-8")
    ex = LiveExecutor(env_path=env_file)
    res_small = ex.place_limit_order("BTC-15M", "tok_up", "UP", 0.5, 4.0)
    assert "5.0 min Polymarket shares" in res_small["reason"]

    # Mock client for sync_open_orders
    class _MockClient:
        def get_order(self, oid):
            return {"status": "MATCHED", "size_matched": "6.5"}

    ex._client = _MockClient()
    ex.open_orders["ord-1"] = OpenOrder("ord-1", "BTC-15M", "tok_up", "UP", 0.52, 6.5)
    fills = ex.sync_open_orders()
    assert len(fills) == 1
    assert fills[0]["delta_shares"] == 6.5
    assert "ord-1" not in ex.open_orders

    calldata = encode_redeem_calldata("0x" + "ab" * 32)
    assert calldata.startswith("0x")
    assert len(calldata) > 100
