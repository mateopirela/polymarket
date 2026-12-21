"""2-cent bid bot: rests its own BUYs at 2c on thin sports markets, sells what fills at 98c.

Dry-run unless started with --live AND CONFIRM_LIVE=yes in .env.

Money rule: a bid's full cost is written to ledger.json BEFORE it is sent, and stays counted
until the exchange shows it ended. An error, crash or slow API can only make the bot spend less.
MAX_TOTAL_LOSS_USD never resets by itself. Unsold shares count as worth zero.
"""
from __future__ import annotations

import argparse, fcntl, json, logging, os, signal, sys, time, urllib.request, uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

from polymarket.errors import RequestRejectedError, UserInputError

HERE = Path(__file__).resolve().parent
# What the copied wallet traded: NFL half/quarter lines, plus soccer goals+assists props.
NFL_TYPES = [
    "second_half_spreads", "first_half_spreads", "q1_spreads", "q3_spreads", "first_half_team_totals",
    "second_half_team_totals", "second_half_totals", "first_half_totals", "exact_margin",
]
PROP_TYPES = ["soccer_player_goals_plus_assists"]
SETTLE = 600        # seconds an order we never got an id for stays counted after it can no longer be resting
MIN_LIFE = 300      # never send a bid that would expire sooner than this (the client refuses under 180)
log = logging.getLogger("bot")
D = lambda x: Decimal(str(x))


def ended(status: Any) -> bool:
    """True only when the exchange says the order was cancelled or thrown out. Anything else may still fill."""
    s = str(status).upper().removeprefix("ORDER_STATUS_")
    return s == "INVALID" or s.startswith(("CANCELED", "CANCELLED"))


@dataclass
class Cfg:
    price: Decimal = D("0.02")
    bid_usd: Decimal = D("0.50")
    exit_price: Decimal = D("0.98")
    max_total: Decimal = D("50")
    max_daily: Decimal = D("20")
    window_h: int = 36
    bid_life_s: int = 6 * 3600
    loop_s: int = 20
    max_new: int = 15
    breaker_n: int = 5          # this many identical refusals of new bids in a row pause bidding...
    breaker_cooldown_s: int = 600  # ...for this long (one probe bid after that; same refusal pauses again)

    @classmethod
    def from_env(cls) -> "Cfg":
        e, c = os.environ.get, cls()
        c.price, c.bid_usd = D(e("BID_PRICE", c.price)), D(e("BID_USD", c.bid_usd))
        c.exit_price = D(e("EXIT_PRICE", c.exit_price))
        c.max_total, c.max_daily = D(e("MAX_TOTAL_LOSS_USD", c.max_total)), D(e("MAX_DAILY_LOSS_USD", c.max_daily))
        c.window_h = int(e("WINDOW_HOURS", c.window_h))
        for name in ("bid_usd", "max_total", "max_daily"):
            v = getattr(c, name)
            if not v.is_finite() or v <= 0:
                raise SystemExit(f"{name} must be a positive number")
        if not D("0.01") <= c.price <= D("0.05"):
            raise SystemExit("BID_PRICE must be between 0.01 and 0.05")
        if not c.price < c.exit_price < 1:
            raise SystemExit("EXIT_PRICE must be above BID_PRICE and below 1")
        return c


class Ledger:
    """Every order the bot ever sent. The only source of truth for money and shares."""

    def __init__(self, path: Path):
        self.path = path
        self.d = json.loads(path.read_text()) if path.exists() else {"orders": {}, "low": "0", "day": "", "day_low": "0"}

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(self.d, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.path)

    def live(self, side: str | None = None) -> list[dict]:
        return [o for o in self.d["orders"].values() if o["state"] != "done" and side in (None, o["side"])]

    def net_out(self) -> Decimal:
        """Cash paid minus cash received on confirmed fills."""
        t = Decimal(0)
        for o in self.d["orders"].values():
            t += D(o["price"]) * D(o["matched"]) * (1 if o["side"] == "BUY" else -1)
        return t

    def reserved(self) -> Decimal:
        return sum((D(o["price"]) * (D(o["size"]) - D(o["matched"])) for o in self.live("BUY")), Decimal(0))

    def room(self, cfg: Cfg, today: str) -> Decimal:
        """How much more may be bid. Losses are measured from the best point reached."""
        net = self.net_out()
        self.d["low"] = str(min(D(self.d["low"]), net))
        if self.d["day"] != today:
            self.d["day"], self.d["day_low"] = today, str(net)
        self.d["day_low"] = str(min(D(self.d["day_low"]), net))
        used = net + self.reserved()
        return min(cfg.max_total - (used - D(self.d["low"])), cfg.max_daily - (used - D(self.d["day_low"])))

    def unsold(self) -> dict[str, Decimal]:
        """Shares bought and not yet sold or up for sale."""
        q: dict[str, Decimal] = {}
        for o in self.d["orders"].values():
            if o["side"] == "BUY":
                q[o["token"]] = q.get(o["token"], Decimal(0)) + D(o["matched"])
            else:
                q[o["token"]] = q.get(o["token"], Decimal(0)) - D(o["matched"] if o["state"] == "done" else o["size"])
        return q


class Bot:
    def __init__(self, cfg: Cfg, ledger: Ledger, public: Any, secure: Any | None, stop_file: Path, clock=time.time):
        self.cfg, self.l, self.public, self.secure, self.stop, self.clock = cfg, ledger, public, secure, stop_file, clock
        self.markets: list[Any] = []
        self.sell_retry: dict[str, float] = {}
        self.blocked = False
        self.refusal: tuple[str, int] = ("", 0)  # (error text, how many BUYs in a row got exactly it)
        self.paused_until = 0.0

    # ---- circuit breaker: only about new BUYs. Sells and cancels are never held back.
    def _refused(self, text: str) -> None:
        msg, n = self.refusal
        self.refusal = (text, n + 1 if text == msg else 1)
        if self.refusal[1] >= self.cfg.breaker_n:
            self.paused_until = self.clock() + self.cfg.breaker_cooldown_s
            log.warning("circuit breaker: %d BUY attempts in a row refused with %r; no new bids for %d s",
                        self.refusal[1], text[:120], self.cfg.breaker_cooldown_s)

    def _not_refused(self) -> None:
        self.refusal = ("", 0)

    # ---- orders
    def send(self, token: str, side: str, price: Decimal, size: Decimal, kickoff: float, expires: int | None, why: str) -> bool:
        log.info("%s %s %s @ %s ($%.2f) %s", "LIVE" if self.secure else "DRY ", side, size, price, price * size, why)
        if not self.secure:
            return True
        key = uuid.uuid4().hex
        o = dict(id=None, token=token, side=side, price=str(price), size=str(size), matched="0", state="unknown",
                 created=self.clock(), expires=expires, kickoff=kickoff, gone=None)
        self.l.d["orders"][key] = o
        self.l.save()  # before sending: if anything below fails, the money is already counted
        buy = side == "BUY"
        try:
            r = self.secure.place_limit_order(asset_id=token, side=side, price=str(price), size=str(size),
                                              post_only=side == "BUY", expiration=expires)
        except (UserInputError, RequestRejectedError) as e:
            if isinstance(e, RequestRejectedError) and (not 400 <= e.status < 500 or e.status == 408):
                if buy:
                    self._not_refused()  # unclear outcome, not a refusal: it stays counted either way
                raise  # the exchange may have taken it: stays counted
            log.warning("not sent: %s: %s", type(e).__name__, str(e)[:200])  # proof that no order exists
            o["state"] = "done"
            self.l.save()
            if buy:
                self._refused(f"{type(e).__name__}: {e}")
            return False
        except Exception:
            if buy:
                self._not_refused()
            raise
        if r.ok:
            o["id"], o["state"] = str(r.order_id), "live"
            if buy:
                self._not_refused()
        elif r.code != "unknown":
            log.warning("rejected: %s %s", r.code, r.message)
            o["state"] = "done"
            if buy:
                self._refused(f"{r.code}: {r.message}")
        elif buy:
            self._not_refused()
        self.l.save()
        return bool(r.ok)

    def cancel_bids(self, only: list[dict] | None = None) -> None:
        """Cancels only orders this bot placed."""
        ids = [o["id"] for o in (self.l.live("BUY") if only is None else only) if o["id"]]
        if ids and self.secure:
            r = self.secure.cancel_orders(order_ids=ids)
            log.info("cancelled %d of %d bids", len(r.canceled), len(ids))

    def reconcile(self) -> None:
        if not self.secure or not self.l.live():
            return
        now = self.clock()
        open_ = {str(o.id): o for o in self.secure.list_open_orders().iter_items()}
        known = {o["id"] for o in self.l.d["orders"].values() if o["id"]}
        for o in self.l.live():
            if o["id"] is None:  # we never got an answer: look for it on the exchange
                for x in open_.values():
                    if str(x.id) not in known and (str(x.asset_id), x.side) == (o["token"], o["side"]) \
                            and D(x.price) == D(o["price"]) and D(x.original_size) == D(o["size"]):
                        o["id"], o["state"] = str(x.id), "live"
                        known.add(o["id"])
                        break
            if o["id"] in open_:
                o["matched"] = str(max(D(o["matched"]), D(open_[o["id"]].size_matched)))
                o["gone"] = None
                continue
            if o["id"] is None:  # not resting either: it may have traded already
                for t in self.secure.list_account_trades(asset_id=o["token"], after=str(int(o["created"]) - 60)).iter_items():
                    for m in ([] if t.status == "FAILED" else t.maker_orders):
                        if str(m.order_id) not in known and (str(m.asset_id), m.side) == (o["token"], o["side"]) \
                                and D(m.price) == D(o["price"]) and str(m.maker_address).lower() == str(self.secure.wallet).lower():
                            o["id"] = str(m.order_id)
                            known.add(o["id"])
                            break
                    if o["id"]:
                        break
            if o["id"] is None:  # no trace of it: counted until it can no longer be resting
                o["gone"] = o["gone"] or now
                if now - o["gone"] >= SETTLE and (not o["expires"] or now >= o["expires"] + SETTLE):
                    o["state"] = "done"
                continue
            try:  # known order, not open: ask what became of it. No answer never means "unfilled".
                x = self.secure.get_order(order_id=o["id"])
            except RequestRejectedError as e:
                if e.status != 404:
                    raise
                log.warning("order %s not found on the exchange: still counted", o["id"])
                continue
            o["matched"] = str(min(D(o["size"]), max(D(o["matched"]), D(x.size_matched))))
            # Long past its own expiry a bid cannot fill any more, whatever word the exchange uses for it,
            # unless the answer still calls it resting, which means the answer is old.
            expired = bool(o["expires"]) and now >= o["expires"] + SETTLE
            resting = str(x.status).upper().removeprefix("ORDER_STATUS_") in ("LIVE", "DELAYED")
            if D(o["matched"]) >= D(o["size"]) or ended(x.status) or (expired and not resting):
                o["state"] = "done"
        self.l.save()

    # ---- decisions
    def exits(self) -> None:
        now = self.clock()
        kick = {o["token"]: o["kickoff"] for o in self.l.d["orders"].values()}
        for token, q in self.l.unsold().items():
            q = q.quantize(D("0.01"), rounding=ROUND_DOWN)
            if q < 5 or now < self.sell_retry.get(token, 0) or now > kick[token] + 2 * 86400:
                continue
            self.sell_retry[token] = now + 60
            self.send(token, "SELL", self.cfg.exit_price, q, kick[token], None, "exit")

    def bids(self) -> None:
        now = self.clock()
        today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        room = self.l.room(self.cfg, today)
        busy = {o["token"] for o in self.l.live("BUY")} | {t for t, q in self.l.unsold().items() if q > 0} \
            | {o["token"] for o in self.l.live("SELL")}
        sent = 0
        for m in sorted(self.markets, key=lambda m: m.state.end_date):
            kickoff = m.state.end_date.timestamp()
            expires = int(min(kickoff, now + self.cfg.bid_life_s))
            tick, ask = D(m.trading.minimum_tick_size), m.prices.best_ask
            if expires - now < MIN_LIFE or self.cfg.price % tick or (ask is not None and D(ask) <= self.cfg.price):
                continue
            size = max((self.cfg.bid_usd / self.cfg.price).quantize(D("1"), rounding=ROUND_DOWN), D(m.trading.minimum_order_size))
            for oc in (m.outcomes.yes, m.outcomes.no):
                token = str(oc.token_id)
                if oc.token_id is None or token in busy:
                    continue
                if size * self.cfg.price > room or sent >= self.cfg.max_new:
                    return
                if self.send(token, "BUY", self.cfg.price, size, kickoff, expires, m.slug or ""):
                    sent += 1
                if self.clock() < self.paused_until:
                    return  # circuit breaker tripped mid-round
                # the ledger knows what is reserved even when the answer was unclear; a dry run has no ledger entries
                room = self.l.room(self.cfg, today) if self.secure else room - size * self.cfg.price
                busy.add(token)

    def discover(self) -> None:
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        found = {}
        for types, prefix in ((NFL_TYPES, "nfl-"), (PROP_TYPES, "")):
          for m in self.public.list_markets(closed=False, sports_market_types=types, end_date_min=now,
                                            end_date_max=now + timedelta(hours=self.cfg.window_h), page_size=100).iter_items():
            s = m.state
            if (m.slug or "").startswith(prefix) and s.active and not s.closed and s.accepting_orders and s.enable_order_book and s.end_date and s.end_date > now:
                found[m.condition_id] = m
        self.markets = list(found.values())

    def cycle(self) -> None:
        halted = self.stop.exists() or self.blocked
        try:
            if halted:
                self.cancel_bids()  # first, before any call that might fail
            self.reconcile()
            now = self.clock()
            started = [o for o in self.l.live("BUY") if now >= o["kickoff"]]
            if started:
                self.cancel_bids(started)
            self.exits()
        except Exception:
            self.panic()
            raise
        if halted:
            log.warning("HALTED (%s): no new bids, still selling", "STOP file" if self.stop.exists() else "location blocked")
            return
        if self.clock() < self.paused_until:
            log.warning("circuit breaker: bidding paused for another %d s (sells and cancels continue)", self.paused_until - self.clock())
            self.l.save()
            return
        try:
            self.discover()
        except Exception as e:
            log.warning("could not list markets (%s): no new bids this round", type(e).__name__)
            return
        try:
            self.bids()
        except Exception:
            self.panic()
            raise
        self.l.save()
        log.info("markets %d | bids open %d ($%.2f) | net spent $%.2f | room left $%.2f", len(self.markets), len(self.l.live("BUY")),
                 self.l.reserved(), self.l.net_out(), self.l.room(self.cfg, self.l.d["day"]))

    def check_location(self) -> bool:
        """Blocked unless the check says otherwise. False means the check itself failed: ask again next round."""
        self.blocked = True
        try:
            self.blocked = geoblocked()
        except Exception as e:
            log.warning("location check failed (%s): no new bids until it works", type(e).__name__)
            return False
        return True

    def panic(self) -> None:
        try:
            self.cancel_bids()
        except Exception as e:
            log.error("could not cancel bids (%s); they expire on their own", type(e).__name__)


def geoblocked() -> bool:
    req = urllib.request.Request("https://polymarket.com/api/geoblock", headers={"User-Agent": "Mozilla/5.0"})
    return bool(json.load(urllib.request.urlopen(req, timeout=15))["blocked"])


def _setup_proxy() -> None:
    """Force HTTP/1.1 and longer timeouts when routing through a proxy.

    The Colombian ISP blocks Cloudflare IPs used by clob.polymarket.com at the TLS level.
    A free HTTP proxy (e.g. 20.98.234.24:8080) can reach the API. The SDK defaults to
    HTTP/2 with a 10s read timeout, which hangs through the proxy. We patch both.
    """
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    if not proxy:
        return
    import httpx
    import polymarket.clients._transport as t

    _orig = t.SyncTransport.__init__

    def _patched(self, **kwargs):
        opts = kwargs.get("options")
        if opts is None:
            kwargs["options"] = t.TransportOptions(
                http2=False,
                timeout=httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=10.0),
            )
        _orig(self, **kwargs)

    t.SyncTransport.__init__ = _patched


def _public_client():
    """PublicClient for market discovery. GAMMA_DIRECT=1 sends gamma (public market data,
    not geoblocked) straight to the internet, bypassing the proxy; CLOB and everything
    else still use the proxy. Useful when the proxy exits are flaky for gamma."""
    from polymarket import PublicClient
    if os.environ.get("GAMMA_DIRECT") != "1":
        return PublicClient()
    import httpx
    from polymarket.clients._transport import SyncTransport
    from polymarket.clients.public import PublicClient as PC
    from polymarket._internal.context import SyncClientContext
    from polymarket.environments import PRODUCTION
    from polymarket._internal.environment import get_environment_config

    cfg = get_environment_config(PRODUCTION)
    direct = httpx.Client(
        base_url=cfg.gamma_url,
        timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=5.0),
        http2=False,
        trust_env=False,
    )
    ctx = SyncClientContext(
        environment=PRODUCTION,
        _resolved_environment_config=cfg,
        gamma=SyncTransport(base_url=cfg.gamma_url, client=direct),
        data=SyncTransport(base_url=cfg.data_url),
        rfq=SyncTransport(base_url=cfg.rfq_url),
        clob=SyncTransport(base_url=cfg.clob_url),
    )
    pc = PC()
    pc._ctx = ctx
    return pc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="real orders (also needs CONFIRM_LIVE=yes)")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from dotenv import load_dotenv
    load_dotenv(HERE / ".env")
    cfg = Cfg.from_env()
    _setup_proxy()
    from polymarket import PublicClient
    lock = open(HERE / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("Another copy of the bot is already running.")
    secure = None
    if args.live:
        if os.environ.get("CONFIRM_LIVE") != "yes":
            raise SystemExit("Set CONFIRM_LIVE=yes in .env to use real money.")
        if geoblocked():
            raise SystemExit("Polymarket says trading is blocked from this location.")
        from polymarket import RelayerApiKey, SecureClient
        e = os.environ
        kw: dict[str, Any] = dict(private_key=e["SIGNER_PRIVATE_KEY"], wallet=e["POLYMARKET_WALLET_ADDRESS"])
        if e.get("POLYMARKET_RELAYER_API_KEY"):
            kw["api_key"] = RelayerApiKey(key=e["POLYMARKET_RELAYER_API_KEY"], address=e["POLYMARKET_RELAYER_API_KEY_ADDRESS"])
        secure = SecureClient.create(**kw)
        if secure.get_closed_only_mode():
            raise SystemExit("This account is close-only: it cannot open positions.")
    log.info("%s | most it can lose: $%s total, $%s per day", "REAL MONEY" if secure else "DRY RUN", cfg.max_total, cfg.max_daily)
    status_path = HERE / "status.json"

    def _status(**extra):
        try:
            data = {"live": bool(secure), "max_total": str(cfg.max_total), "max_daily": str(cfg.max_daily),
                    "bid_usd": str(cfg.bid_usd), "bid_price": str(cfg.price), "exit_price": str(cfg.exit_price),
                    "started": started_at, "updated": time.time(), "pid": os.getpid()}
            data.update(extra)
            tmp = status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(status_path)
        except Exception:
            pass

    started_at = time.time()
    _status()

    def timeout(*_):
        raise TimeoutError("cycle took too long")
    stopping = []
    signal.signal(signal.SIGALRM, timeout)
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stopping.append(1))
    failures, last_geo = 0, time.time()
    with _public_client() as public:
        bot = Bot(cfg, Ledger(HERE / "ledger.json"), public, secure, HERE / "STOP")
        while not stopping:
            signal.alarm(120)
            try:
                if secure and time.time() - last_geo > 3600 and bot.check_location():
                    last_geo = time.time()
                bot.cycle()  # also when the check failed: it cancels the bids and keeps selling
                failures = 0
                _status(last_cycle=time.time(), failures=0)
            except Exception as e:
                failures += 1
                log.error("round failed (%d/10): %s: %s", failures, type(e).__name__, str(e)[:200])
                _status(failures=failures, last_error=f"{type(e).__name__}: {str(e)[:160]}")
            signal.alarm(0)
            if args.once or failures >= 10:
                break
            for _ in range(cfg.loop_s):
                if stopping:
                    break
                time.sleep(1)
        signal.alarm(60)
        bot.panic()  # leave no bids behind
        signal.alarm(0)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
