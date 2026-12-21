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
    def __init__(s):
        s.open, s.ended, s.trades, s.n, s.fail_after, s.fail_at, s.down, s.lag = {}, {}, [], 0, None, None, False, False
        s.exc, s.stale, s.vague = TimeoutError("lost before arriving"), None, False
        s.refuse = None  # callable(n) -> exception to raise for that BUY attempt, or None
    def _end(s, i, status): s.ended[i] = s.open.pop(i); s.ended[i].status = status
    def get_order(s, order_id):
        """stale: how the answer about an ended order is wrong for a while ("live" = old snapshot, "404", "error")."""
        s._up()
        if s.stale == "error": raise ConnectionError("down")
        o = s.open.get(order_id) or (None if s.stale == "404" else s.ended.get(order_id))
        if o is None: raise b.RequestRejectedError(f"Order {order_id} not found", status=404)
        return N(**{**vars(o), "status": "LIVE", "size_matched": D(0)}) if s.stale == "live" and order_id in s.ended else o
    def _up(s):
        if s.down: raise ConnectionError("down")
    def list_open_orders(s): s._up(); return Pager(s.open.values())
    def list_account_trades(s, asset_id, after): s._up(); return Pager([] if s.lag else [t for t in s.trades if t.asset_id == asset_id])
    def cancel_orders(s, order_ids):
        done = [i for i in order_ids if i in s.open]
        for i in done: s._end(i, "CANCELED")
        return N(canceled=done, not_canceled={})
    def place_limit_order(s, asset_id, side, price, size, post_only, expiration):
        s.n += 1
        if s.refuse and side == "BUY":
            e = s.refuse(s.n)
            if e is not None: raise e
        if s.n == s.fail_at: raise s.exc
        i = f"o{s.n}"
        s.open[i] = N(id=i, asset_id=asset_id, side=side, price=D(price), original_size=D(size), size_matched=D(0), expiration=expiration, status="LIVE")
        if s.n == s.fail_after: raise TimeoutError("arrived, answer lost")
        if s.vague: return N(ok=False, code="unknown", message="?", order_id=None)
        return N(ok=True, order_id=i)
    def fill(s, side="BUY", qty=None):
        cost = D(0)
        for i, o in list(s.open.items()):
            if o.side != side: continue
            q = min(qty or o.original_size, o.original_size - o.size_matched); o.size_matched += q; cost += q * o.price
            s.trades.append(N(asset_id=o.asset_id, status="CONFIRMED", taker_order_id="x", size=q,
                maker_orders=[N(order_id=i, asset_id=o.asset_id, side=side, price=o.price, matched_amount=q, maker_address="0xme")]))
            if o.size_matched >= o.original_size: s._end(i, "MATCHED")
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
    w.ex.fail_after = 3; run(w)
    # panic cancelled the ones it knew; the lost one is still resting and fills
    w.ex.fill(); run(w); run(w)
    assert any(o.side == "SELL" for o in w.ex.open.values())

@pytest.mark.parametrize("stale", [None, "live", "404", "error"])
def test_slow_fill_data_never_breaks_cap(w, stale):
    w.ex.lag, w.ex.stale, spent = True, stale, D(0)
    for r in range(200): run(w); spent += w.ex.fill()  # 4000 s, far past SETTLE
    assert 0 < spent <= 20
    if not stale: assert w.bot.l.net_out() == spent

@pytest.mark.parametrize("stale", ["live", "404", "error"])
def test_fill_seen_only_after_15_minutes_is_still_counted_and_sold(w, stale):
    w.pub.ms = [market(1)]; run(w); w.ex.lag, w.ex.stale = True, stale; cost = w.ex.fill()
    for r in range(50): run(w)  # 1000 s with no sign of the fill
    assert w.bot.l.net_out() == 0 and w.bot.l.reserved() == cost == 4
    w.ex.stale = None; run(w)
    assert w.bot.l.net_out() == cost and sum(o.original_size for o in w.ex.open.values() if o.side == "SELL") == 200

@pytest.mark.parametrize("status,over", [("CANCELED", True), ("canceled", True), ("ORDER_STATUS_CANCELED_MARKET_RESOLVED", True),
    ("INVALID", True), ("LIVE", False), ("DELAYED", False), ("MATCHED", False), ("SOMETHING_NEW", False)])
def test_unfilled_order_ends_only_when_the_exchange_says_it_was_cancelled(w, status, over):
    w.pub.ms = [market(1)]; run(w); ids = list(w.ex.open); w.ex.cancel_orders(ids)
    for i in ids: w.ex.ended[i].status = status
    (w.tmp / "STOP").touch(); run(w)
    assert (w.bot.l.reserved() == 0) == over

@pytest.mark.parametrize("status,freed", [("EXPIRED", True), ("SOMETHING_NEW", True), ("MATCHED", True), ("LIVE", False)])
def test_expired_bid_with_an_unknown_status_word_is_released_only_after_its_expiry(w, status, freed):
    w.pub.ms = [market(1, 24 * 30)]; run(w); (w.tmp / "STOP").touch()
    for i in list(w.ex.open): w.ex._end(i, status)
    w.c.t = T0 + 6 * 3600 + b.SETTLE - 1; run(w)
    assert w.bot.l.reserved() == 4
    w.c.t = T0 + 6 * 3600 + b.SETTLE + 1; run(w)
    assert (w.bot.l.reserved() == 0) == freed

@pytest.mark.parametrize("exc", [b.UserInputError("expiration too soon"), b.RequestRejectedError("bad order", status=400)])
def test_order_that_was_never_sent_frees_its_money_and_keeps_other_bids(w, exc):
    w.ex.fail_at, w.ex.exc = 3, exc; run(w)
    assert len(w.ex.open) == 10 and w.bot.l.reserved() == 20 and len(w.bot.l.d["orders"]) == 11

@pytest.mark.parametrize("exc", [TimeoutError("lost"), b.RequestRejectedError("bad gateway", status=502), b.RequestRejectedError("timeout", status=408)])
def test_lost_answer_still_counts_the_money_and_pulls_bids(w, exc):
    w.ex.fail_at, w.ex.exc = 3, exc; run(w)
    assert not w.ex.open and w.bot.l.reserved() == 6
    assert [o["state"] for o in w.bot.l.d["orders"].values()] == ["live", "live", "unknown"]

def test_unclear_refusal_of_an_order_that_really_rests_never_breaks_cap(w):
    w.ex.vague = True; spent = D(0)
    for r in range(50): run(w); spent += w.ex.fill()
    assert 0 < spent <= 20

def test_failed_location_check_pulls_bids_and_keeps_selling(w, monkeypatch):
    def no_answer(): raise OSError("network down")
    w.pub.ms = [market(1), market(2)]; run(w); w.ex.fill(qty=D(20))
    monkeypatch.setattr(b, "geoblocked", no_answer)
    assert w.bot.check_location() is False; run(w)
    assert [o.side for o in w.ex.open.values()] == ["SELL"] * 4
    monkeypatch.setattr(b, "geoblocked", lambda: False); w.pub.ms.append(market(3))
    assert w.bot.check_location() is True; run(w)
    assert sum(o.side == "BUY" for o in w.ex.open.values()) == 2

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


# ---- circuit breaker: repeated identical refusals of new bids pause bidding, never selling
SIGNER = "the order signer address has to be the address of the API KEY"
signer_refusal = lambda n: b.RequestRejectedError(SIGNER, status=400)

def test_five_identical_refusals_pause_bidding_and_cost_nothing(w):
    w.ex.refuse = signer_refusal; run(w)
    assert w.ex.n == 5 and len(w.bot.l.d["orders"]) == 5          # the batch stopped at the 5th refusal
    assert all(o["state"] == "done" for o in w.bot.l.d["orders"].values()) and w.bot.l.reserved() == 0
    assert w.bot.paused_until == T0 + 600
    for _ in range(20): run(w)                                      # 400 s of rounds: no new attempts, no ledger growth
    assert w.ex.n == 5 and len(w.bot.l.d["orders"]) == 5

def test_pause_skips_market_listing_too(w):
    w.ex.refuse = signer_refusal; run(w)
    w.pub.list_markets = lambda **k: (_ for _ in ()).throw(AssertionError("must not list markets while paused"))
    w.bot.cycle()

def test_after_cooldown_one_probe_then_pause_again(w):
    w.ex.refuse = signer_refusal; run(w)
    w.c.t = T0 + 601; run(w)
    assert w.ex.n == 6 and w.bot.paused_until == T0 + 601 + 600     # one probe only
    run(w); assert w.ex.n == 6

def test_bidding_resumes_when_the_refusal_goes_away(w):
    w.ex.refuse = signer_refusal; run(w)
    w.ex.refuse = None; w.c.t = T0 + 601; run(w)
    assert len(w.ex.open) > 0 and w.bot.refusal == ("", 0)
    assert w.bot.l.reserved() <= 50                                  # the money cap still holds

def test_different_errors_never_trip_the_breaker(w):
    msgs = iter(range(1000))
    w.ex.refuse = lambda n: b.RequestRejectedError(f"error {next(msgs) % 2}", status=400)
    run(w)
    assert w.bot.paused_until == 0 and w.ex.n > 20

def test_a_success_resets_the_count(w):
    w.ex.refuse = lambda n: signer_refusal(n) if n % 5 else None    # 4 refusals, 1 success, repeat
    run(w)
    assert w.bot.paused_until == 0 and w.ex.n > 20

def test_unclear_outcomes_do_not_count_as_refusals(w):
    w.ex.refuse = lambda n: b.RequestRejectedError("bad gateway", status=502) if n % 2 else signer_refusal(n)
    run(w)
    assert w.bot.paused_until == 0
    w.ex.refuse = lambda n: TimeoutError("lost")
    w.bot.refusal = (SIGNER, 4); run(w)
    assert w.bot.refusal[1] <= 1 and w.bot.paused_until == 0

def test_user_input_errors_with_the_same_text_trip_it_too(w):
    w.ex.refuse = lambda n: b.UserInputError("expiration too soon"); run(w)
    assert w.ex.n == 5 and w.bot.paused_until == T0 + 600

def test_sells_and_cancels_continue_while_bidding_is_paused(w):
    w.bot = w.mk(b.Cfg(bid_usd=D(2), max_total=D(1000), max_daily=D(1000)))
    run(w); w.ex.fill()                                              # some bids fill
    w.ex.refuse = signer_refusal
    w.bot.refusal = (SIGNER, 4); w.c.t += 20; run(w)                 # trips on the next refusal
    assert w.bot.paused_until > w.c.t
    run(w, 20)                                                       # paused round: sells still get placed
    assert any(o.side == "SELL" for o in w.ex.open.values())
    (w.tmp / "STOP").write_text(""); run(w)
    assert not any(o.side == "BUY" for o in w.ex.open.values())      # a stop still pulls every bid

def test_breaker_does_not_change_the_ledger_before_send_rule(w):
    w.ex.refuse = signer_refusal; run(w)
    assert len(b.Ledger(w.tmp / "ledger.json").d["orders"]) == 5    # every attempt was written down
