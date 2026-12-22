#!/usr/bin/env python3
"""Read-only dashboard for the Polymarket bot, served on 127.0.0.1:8787.

Reads ledger.json and bot.log from this directory (or DASH_DIR), plus status.json
written by bot.py. It can also ask the exchange for live open orders and positions
when the client credentials are available (optional; otherwise only the ledger is shown).
"""
import json, os, re, sys, time
from datetime import datetime, timezone
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("DASH_DIR", HERE)
LEDGER = os.path.join(ROOT, "ledger.json")
LOG = os.path.join(ROOT, "bot.log")
PORT = int(os.environ.get("DASH_PORT", "8787"))
ENV = os.path.join(ROOT, ".env")


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def load_env():
    out = {}
    try:
        for line in open(ENV):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except Exception:
        pass
    return out


def tail_log(n=80):
    try:
        with open(LOG, errors="replace") as f:
            return [l.rstrip("\n") for l in f.readlines()[-n:]]
    except Exception:
        return []


def exchange_snapshot():
    """Best-effort live view from the exchange. Returns {} when unavailable."""
    try:
        env = load_env()
        if not env.get("SIGNER_PRIVATE_KEY") or not env.get("POLYMARKET_WALLET_ADDRESS"):
            return {}
        # only do this when the process env already carries the proxy, otherwise the
        # SDK would hang on the blocked network. The launcher (dash.sh) exports .env.
        if not (os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")):
            return {}
        from polymarket import SecureClient, RelayerApiKey
        import httpx, polymarket.clients._transport as t
        if getattr(t.SyncTransport, "_dash_patched", False) is False:
            _orig = t.SyncTransport.__init__
            def _patched(self, **kw):
                if kw.get("options") is None:
                    kw["options"] = t.TransportOptions(http2=False, timeout=httpx.Timeout(connect=15.0, read=45.0, write=15.0, pool=10.0))
                _orig(self, **kw)
            t.SyncTransport.__init__ = _patched
            t.SyncTransport._dash_patched = True
        kw = dict(private_key=env["SIGNER_PRIVATE_KEY"], wallet=env["POLYMARKET_WALLET_ADDRESS"])
        if env.get("POLYMARKET_RELAYER_API_KEY"):
            kw["api_key"] = RelayerApiKey(key=env["POLYMARKET_RELAYER_API_KEY"], address=env["POLYMARKET_RELAYER_API_KEY_ADDRESS"])
        c = SecureClient.create(**kw)
        try:
            orders = list(c.list_open_orders().iter_items())
            live = [{"id": str(o.id), "side": str(o.side), "price": str(o.price), "size": str(o.original_size), "matched": str(o.size_matched)} for o in orders]
            out = {"open_orders": live, "open_orders_n": len(live)}
            try:
                bal = c.get_balance_allowance(asset_type="COLLATERAL")
                out["cash_usd"] = str(D(str(bal.balance)) / D(10**6))
            except Exception:
                pass
            try:
                pages = list(c.list_positions())
                pos = []
                for p in pages:
                    for it in p.items:
                        pos.append({"title": it.title, "outcome": it.outcome, "size": str(it.current_size),
                                    "avg_price": str(it.avg_price), "cost": str(it.total_cost_usdc),
                                    "value": str(it.current_value), "pnl": str(it.total_pnl), "status": str(it.status)})
                out["positions"] = pos
                out["positions_cost"] = str(sum((D(p["cost"]) for p in pos), D(0)))
            except Exception as e:
                out["positions_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            return out
        finally:
            c.close()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:160]}"}


def _autostart():
    """Optional: when DASH_AUTOSTART=1, make sure the supervisor is running (bot.py is
    started by deploy/supervise.sh, the same loop used in production). Called on each
    snapshot request; cheap and idempotent."""
    if os.environ.get("DASH_AUTOSTART") != "1":
        return
    try:
        import subprocess
        out = subprocess.run(["pgrep", "-f", "supervise.sh"], capture_output=True, text=True).stdout.strip()
        if out:
            return
        sup = os.path.join(ROOT, "..", "deploy", "supervise.sh")
        if not os.path.exists(sup):
            return
        logf = open(os.path.join(ROOT, "bot.log"), "a")
        subprocess.Popen(["bash", sup], stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True, cwd=ROOT)
    except Exception:
        pass


def snapshot():
    _autostart()
    led = read_json(LEDGER, {"orders": {}, "low": "0", "day": "", "day_low": "0"})
    orders = list(led.get("orders", {}).values())
    live = [o for o in orders if o.get("state") != "done"]
    buys = [o for o in orders if o.get("side") == "BUY"]
    sells = [o for o in orders if o.get("side") == "SELL"]
    spent = sum((D(str(o.get("price", 0))) * D(str(o.get("matched", 0))) for o in buys), D(0))
    got = sum((D(str(o.get("price", 0))) * D(str(o.get("matched", 0))) for o in sells), D(0))
    reserved = sum((D(str(o.get("price", 0))) * (D(str(o.get("size", 0))) - D(str(o.get("matched", 0)))) for o in live if o.get("side") == "BUY"), D(0))
    fills = [o for o in orders if D(str(o.get("matched", 0))) > 0]
    log = tail_log(60)
    last_time = markets = room = None
    for line in reversed(log):
        m = re.search(r"(\d\d:\d\d:\d\d)\s+markets (\d+) \| bids open (\d+) \(\$([\d.]+)\) \| net spent \$([\d.-]+) \| room left \$([\d.-]+)", line)
        if m:
            last_time, markets, bids_open, open_usd, net_spent, room = m.groups()
            break
    interesting = [l for l in log if "paused for another" not in l][-25:]
    st = read_json(os.path.join(ROOT, "status.json"))
    ex = exchange_snapshot() if os.environ.get("DASH_LIVE", "1") == "1" else {}
    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_orders": len(orders), "live_orders": len(live), "filled_orders": len(fills),
        "reserved_usd": str(reserved), "spent_usd": str(spent), "received_usd": str(got), "net_usd": str(spent - got),
        "day": led.get("day", ""), "day_low": led.get("day_low", "0"), "low": led.get("low", "0"),
        "live": [{"id": o.get("id"), "side": o.get("side"), "price": o.get("price"), "size": o.get("size"),
                  "matched": o.get("matched"), "token": o.get("token"), "kickoff": o.get("kickoff"),
                  "expires": o.get("expires"), "created": o.get("created")}
                 for o in sorted(live, key=lambda o: o.get("created") or 0)],
        "fills": [{"id": o.get("id"), "side": o.get("side"), "price": o.get("price"), "size": o.get("size"),
                   "matched": o.get("matched"), "token": o.get("token"), "state": o.get("state")} for o in fills[-50:]],
        "markets": markets, "room_left": room, "last_log_time": last_time,
        "log": interesting, "status": st, "exchange": ex,
    }


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polymarket bot · dashboard</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--fg:#e6edf3;--mut:#8b949e;--green:#3fb950;--red:#f85149;--amber:#d29922;--blue:#58a6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:14px 22px;border-bottom:1px solid var(--line);background:#010409;position:sticky;top:0;z-index:5}
header h1{font-size:16px;margin:0;font-weight:600}header .dot{width:9px;height:9px;border-radius:50%;background:var(--green);box-shadow:0 0 0 3px rgba(63,185,80,.2)}
header .sp{flex:1}header .mut{color:var(--mut);font-size:12px}
main{max-width:1180px;margin:0 auto;padding:20px 18px 40px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card .k{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.card .v{font-size:26px;font-weight:650;margin-top:4px;font-variant-numeric:tabular-nums}
.card .s{color:var(--mut);font-size:12px;margin-top:2px}
.green{color:var(--green)}.red{color:var(--red)}.amber{color:var(--amber)}.blue{color:var(--blue)}
.grid2{display:grid;grid-template-columns:1.35fr 1fr;gap:14px}@media(max-width:900px){.grid2{grid-template-columns:1fr}}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px;min-width:0;overflow:auto}
section h2{font-size:13px;margin:0 0 10px;color:var(--mut);text-transform:uppercase;letter-spacing:.05em;font-weight:600}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--mut);font-weight:500;font-size:12px}
tr:last-child td{border-bottom:0}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid}.pill.buy{color:var(--green);border-color:rgba(63,185,80,.5);background:rgba(63,185,80,.1)}.pill.sell{color:var(--blue);border-color:rgba(88,166,255,.5);background:rgba(88,166,255,.1)}.pill.live{color:var(--amber);border-color:rgba(210,153,34,.5);background:rgba(210,153,34,.1)}
#log{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;max-height:360px;overflow:auto;white-space:pre-wrap;color:#c9d1d9}
#log .w{color:var(--amber)}#log .e{color:var(--red)}#log .l{color:var(--green)}
.empty{color:var(--mut);padding:10px 0}.foot{color:var(--mut);font-size:12px;margin-top:8px}
</style></head><body>
<header><span class="dot" id="dot"></span><h1>Polymarket bot</h1><span class="pill live" id="mode">—</span><span class="sp"></span><span class="mut" id="gen">loading…</span></header>
<main>
 <div class="cards">
  <div class="card"><div class="k">Cash (pUSD)</div><div class="v" id="cash">—</div><div class="s" id="cash_s">wallet balance</div></div>
  <div class="card"><div class="k">Reserved</div><div class="v" id="res">—</div><div class="s">in open BUY orders (ledger)</div></div>
  <div class="card"><div class="k">Spent / received</div><div class="v" id="spent">—</div><div class="s" id="recv_s">fills</div></div>
  <div class="card"><div class="k">Positions cost</div><div class="v" id="poscost">—</div><div class="s" id="posn">—</div></div>
  <div class="card"><div class="k">Room left today</div><div class="v" id="room">—</div><div class="s" id="limits">caps</div></div>
 </div>
 <div class="grid2">
  <section><h2>Open orders (exchange)</h2><div id="live"></div></section>
  <section><h2>Bot status</h2><div id="status"></div></section>
 </div>
 <section><h2>Positions (exchange)</h2><div id="positions"></div></section>
 <section><h2>Fills (ledger)</h2><div id="fills"></div></section>
 <section><h2>Log (last meaningful lines)</h2><div id="log"></div></section>
 <div class="foot" id="foot"></div>
</main>
<script>
const $=id=>document.getElementById(id);
const usd=x=>'$'+Number(x||0).toFixed(2);
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
async function tick(){
 try{
  const d=await (await fetch('api/snapshot',{cache:'no-store'})).json();
  $('gen').textContent='updated '+new Date().toLocaleTimeString();
  const ex=d.exchange||{}; const st=d.status||{};
  $('cash').textContent=ex.cash_usd!==undefined?usd(ex.cash_usd):'—';
  $('res').textContent=usd(d.reserved_usd);
  $('spent').textContent=usd(d.spent_usd)+' / '+usd(d.received_usd);
  $('poscost').textContent=ex.positions_cost!==undefined?usd(ex.positions_cost):'—';
  $('posn').textContent=(ex.positions||[]).length+' positions'+(ex.error?' (exchange error)':'');
  $('room').textContent=d.room_left!==null&&d.room_left!==undefined?usd(d.room_left):'—';
  $('limits').textContent=st.max_total?`cap $${st.max_total} total / $${st.max_daily} per day · bid $${st.bid_usd} @ $${st.bid_price}`:'caps: see .env';
  $('mode').textContent=st.live?'LIVE':'DRY/UNKNOWN';
  $('recv_s').textContent='spent / received';
  // open orders from exchange
  const oo=ex.open_orders||[];
  if(oo.length){
   let h='<table><tr><th>Side</th><th>Price</th><th>Shares</th><th>Matched</th><th>ID</th></tr>';
   for(const o of oo) h+=`<tr><td><span class="pill ${o.side==='BUY'?'buy':'sell'}">${o.side}</span></td><td>$${Number(o.price).toFixed(2)}</td><td>${o.size}</td><td>${o.matched}</td><td class="mono">${esc(o.id.slice(0,18))}…</td></tr>`;
   $('live').innerHTML=h+'</table>';
  } else $('live').innerHTML='<div class="empty">'+(ex.error?('exchange error: '+esc(ex.error)):'No open orders on the exchange.')+'</div>';
  const rows=[['Orders total',d.total_orders],['Ledger open',d.live_orders],['Filled',d.filled_orders],['Markets seen',d.markets??'—'],['Last log line',d.last_log_time??'—'],['Ledger day',d.day||'—'],['Day low / total low',`$${Number(d.day_low).toFixed(2)} / $${Number(d.low).toFixed(2)}`],['Bot last cycle',st.last_cycle?new Date(st.last_cycle*1000).toLocaleTimeString():'—'],['Bot failures',st.failures??0]];
  $('status').innerHTML='<table>'+rows.map(([k,v])=>`<tr><td style="color:var(--mut)">${k}</td><td style="text-align:right">${esc(v)}</td></tr>`).join('')+'</table>'+(st.last_error?`<div class="empty red">${esc(st.last_error)}</div>`:'');
  // positions
  const pos=ex.positions||[];
  if(pos.length){
   let h='<table><tr><th>Market</th><th>Outcome</th><th>Size</th><th>Avg</th><th>Cost</th><th>Value</th><th>PnL</th><th>Status</th></tr>';
   for(const p of pos) h+=`<tr><td>${esc(p.title.slice(0,55))}</td><td>${esc(p.outcome)}</td><td>${p.size}</td><td>$${Number(p.avg_price).toFixed(3)}</td><td>$${Number(p.cost).toFixed(2)}</td><td>$${Number(p.value).toFixed(2)}</td><td class="${Number(p.pnl)<0?'red':'green'}">$${Number(p.pnl).toFixed(2)}</td><td>${esc(p.status)}</td></tr>`;
   $('positions').innerHTML=h+'</table>';
  } else $('positions').innerHTML='<div class="empty">'+(ex.positions_error?esc(ex.positions_error):'No positions.')+'</div>';
  // fills
  if(d.fills.length){
   let h='<table><tr><th>Side</th><th>Price</th><th>Size</th><th>Matched</th><th>State</th><th>Token</th></tr>';
   for(const o of d.fills.slice().reverse()) h+=`<tr><td><span class="pill ${o.side==='BUY'?'buy':'sell'}">${o.side}</span></td><td>$${Number(o.price).toFixed(2)}</td><td>${o.size}</td><td>${o.matched}</td><td>${o.state}</td><td class="mono">${esc(String(o.token).slice(0,16))}…</td></tr>`;
   $('fills').innerHTML=h+'</table>';
  } else $('fills').innerHTML='<div class="empty">No fills in the ledger yet.</div>';
  $('log').innerHTML=d.log.slice().reverse().map(l=>{const c=/circuit breaker|paused/.test(l)?'w':/failed|error|not sent|rejected/i.test(l)?'e':/LIVE BUY|REAL MONEY/.test(l)?'l':'';return `<div class="${c}">${esc(l)}</div>`}).join('');
  $('foot').textContent='Generated '+d.generated+' UTC · ledger.json + bot.log + exchange (read-only)';
 }catch(e){ $('gen').textContent='error: '+e.message; $('dot').style.background='var(--red)'; }
}
tick(); setInterval(tick,5000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/snapshot"):
            body = json.dumps(snapshot()).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif self.path in ("/", "/index.html"):
            body = HTML.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"dashboard on http://127.0.0.1:{PORT}  (root={ROOT})")
    srv.serve_forever()
