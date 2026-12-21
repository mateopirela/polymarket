from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N
import pytest
import bot as b

T0 = 1_800_000_000.0

class Pager(list):
    def iter_items(self): return iter(list(self))

class Ex:
    """Fake exchange."""
    wallet = "0xME"
    def __init__(s): s.open, s.trades, s.n, s.fail_after, s.fail_at, s.down, s.lag = {}, [], 0, None, None, False, False
    def _up(s):
        if s.down: raise ConnectionError("down")
    def list_open_orders(s): s._up(); return Pager(s.open.values())
    def list_account_trades(s, asset_id, after): s._up(); return Pager([] if s.lag else [t for t in s.trades if t.asset_id == asset_id])
    def cancel_orders(s, order_ids):
        done = [i for i in order_ids if s.open.pop(i, None)]
        return N(canceled=done, not_canceled={})
    def place_limit_order(s, asset_id, side, price, size, post_only, expiration):
        s.n += 1
        if s.n == s.fail_at: raise TimeoutError("lost before arriving")
        i = f"o{s.n}"
        s.open[i] = N(id=i, asset_id=asset_id, side=side, price=D(price), original_size=D(size), size_matched=D(0), expiration=expiration)
        if s.n == s.fail_after: raise TimeoutError("arrived, answer lost")
        return N(ok=True, order_id=i)
    def fill(s, side="BUY", qty=None):
        cost = D(0)
        for i, o in list(s.open.items()):
            if o.side != side: continue
            q = min(qty or o.original_size, o.original_size - o.size_matched); o.size_matched += q; cost += q * o.price
            s.trades.append(N(asset_id=o.asset_id, status="CONFIRMED", taker_order_id="x", size=q,
                maker_orders=[N(order_id=i, asset_id=o.asset_id, side=side, price=o.price, matched_amount=q, maker_address="0xme")]))
            if o.size_matched >= o.original_size: del s.open[i]
        return cost

def market(i, hours=10):
    return N(condition_id=f"c{i}", slug=f"nfl-m{i}", state=N(active=True, closed=False, accepting_orders=True, enable_order_book=True,
             end_date=datetime.fromtimestamp(T0 + hours * 3600, timezone.utc)), trading=N(minimum_order_size="5", minimum_tick_size="0.01"),
             prices=N(best_ask=None), outcomes=N(yes=N(token_id=f"y{i}"), no=N(token_id=f"n{i}")))

@pytest.fixture
def w(tmp_path):
    c = N(t=T0); ex = Ex(); pub = N(list_markets=lambda **k: Pager(pub.ms), ms=[market(i) for i in range(400)])
    mk = lambda cfg=None: b.Bot(cfg or b.Cfg(bid_usd=D(2)), b.Ledger(tmp_path / "ledger.json"), pub, ex, tmp_path / "STOP", clock=lambda: c.t)
    return N(c=c, ex=ex, pub=pub, mk=mk, bot=mk(), tmp=tmp_path)

def run(w, tick=20):
    try: w.bot.cycle()
    except Exception: pass
    w.c.t += tick

@pytest.mark.parametrize("mode", ["fail_after", "fail_at"])
def test_errors_mid_batch_never_break_cap(w, mode):
    spent = D(0)
    for r in range(300):
        setattr(w.ex, mode, w.ex.n + 4)
        run(w, 600); spent += w.ex.fill()
    assert spent <= 50

def test_all_filled_orders_are_put_up_for_sale_after_lost_answer(w):
    w.ex.fail_after = 3; w.ex.fill; run(w)
    # panic cancelled the ones it knew; the lost one is still resting and fills
    w.ex.fill(); run(w); run(w)
    assert any(o.side == "SELL" for o in w.ex.open.values())

def test_slow_fill_data_never_breaks_cap(w):
    w.ex.lag = True; spent = D(0)
    for r in range(25): run(w); spent += w.ex.fill()
    assert 0 < spent <= 20

def test_daily_then_total_limit_never_resets(w):
    spent = D(0); days = []
    w.pub.ms = [market(i, 24 * 20) for i in range(400)]
    for day in range(10):
        s = D(0)
        for r in range(30): run(w, 700); s += w.ex.fill()
        days.append(s); spent += s
        w.c.t = T0 + (day + 1) * 86400
    assert max(days) <= 20 and spent == 50 and days[-1] == 0

def test_restart_remembers_spending(w):
    spent = D(0)
    for r in range(40):
        run(w); spent += w.ex.fill(); w.bot = w.mk()
    assert spent <= 20

def test_partial_fills_all_get_sold(w):
    w.pub.ms = [market(1)]; run(w)
    w.ex.fill(qty=D(20)); run(w, 61); w.ex.fill(qty=D(80)); run(w, 61); run(w, 61)
    assert sum(o.original_size for o in w.ex.open.values() if o.side == "SELL") == 200

def test_only_own_orders_cancelled_and_stop_works_when_data_is_down(w):
    w.pub.ms = [market(1)]; run(w)
    w.ex.open["MANUAL"] = N(id="MANUAL", asset_id="z", side="BUY", price=D("0.5"), original_size=D(10), size_matched=D(0))
    (w.tmp / "STOP").touch(); w.ex.down = True; run(w)
    assert list(w.ex.open) == ["MANUAL"]

def test_api_failure_pulls_bids(w):
    run(w); assert w.ex.open
    w.ex.down = True; run(w); assert not w.ex.open

def test_bids_expire_by_kickoff_and_are_pulled_when_it_starts(w):
    w.pub.ms = [market(1, 2)]; run(w)
    assert all(o.expiration <= T0 + 7200 for o in w.ex.open.values())
    w.c.t = T0 + 7201; run(w); assert not w.ex.open

def test_sale_frees_room_but_unsold_counts_as_zero(w):
    w.pub.ms = [market(1)]; run(w); w.ex.fill(); run(w)
    assert w.bot.l.net_out() == 4
    w.ex.fill("SELL"); run(w)
    assert w.bot.l.net_out() == 4 - 196
    assert w.bot.l.room(w.bot.cfg, w.bot.l.d["day"]) + w.bot.l.reserved() == 20

def test_dry_run_sends_nothing(w):
    w.bot.secure = None; run(w); assert w.ex.n == 0 and not w.bot.l.d["orders"]

def test_only_the_wallets_kind_of_markets(w):
    m = market(1); m.slug = "idn1-first-half-total"
    w.pub.list_markets = lambda sports_market_types, **k: Pager([m] if "first_half_totals" in sports_market_types else [])
    run(w); assert not w.ex.open
