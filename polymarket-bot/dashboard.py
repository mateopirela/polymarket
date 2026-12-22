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
    log = tail_log(80)
    last_time = markets = room = None
    for line in reversed(log):
        m = re.search(r"(\d\d:\d\d:\d\d)\s+markets (\d+) \| bids open (\d+) \(\$([\d.]+)\) \| net spent \$([\d.-]+) \| room left \$([\d.-]+)", line)
        if m:
            last_time, markets, bids_open, open_usd, net_spent, room = m.groups()
            break
    st = read_json(os.path.join(ROOT, "status.json")) or {}
    # bot process alive? status.json is written every cycle
    alive = False
    try:
        alive = bool(st.get("last_cycle")) and (time.time() - float(st["last_cycle"]) < 120)
    except Exception:
        pass
    errs = [l for l in log if re.search(r"failed|error|not sent|rejected|breaker", l, re.I)][-5:]
    # Bot's own operations only: orders in ledger.json (placed by bot.py). Manual trades on the
    # account are NOT included.
    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "alive": alive,
        "mode": "LIVE" if st.get("live") else ("DRY" if st else "?"),
        "caps": {"total": st.get("max_total"), "daily": st.get("max_daily"), "bid_usd": st.get("bid_usd"), "bid_price": st.get("bid_price")},
        "orders_total": len(orders), "open_orders": len(live), "filled_orders": len(fills),
        "reserved_usd": str(reserved), "spent_usd": str(spent), "received_usd": str(got),
        "profit_usd": str(got - spent),
        "markets": markets, "room_left": room, "last_log_time": last_time,
        "live": [{"side": o.get("side"), "price": o.get("price"), "size": o.get("size"), "matched": o.get("matched"),
                  "token": o.get("token"), "expires": o.get("expires"), "id": o.get("id")}
                 for o in sorted(live, key=lambda o: o.get("created") or 0)],
        "fills": [{"side": o.get("side"), "price": o.get("price"), "size": o.get("size"), "matched": o.get("matched"),
                   "token": o.get("token"), "state": o.get("state")} for o in fills[-50:]],
        "errors": errs,
        "log": [l for l in log if "paused for another" not in l][-12:],
    }


HTML = r"""<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bot Polymarket</title>
<style>
:root{--bg:#0b0f14;--card:#131a22;--line:#243040;--fg:#e8eef5;--mut:#8fa0b3;--green:#38d39f;--red:#ff6b6b;--amber:#ffb454;--blue:#6cb6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:16px 22px;border-bottom:1px solid var(--line);background:#070a0e;position:sticky;top:0;z-index:5}
header h1{font-size:17px;margin:0;font-weight:650}header .sp{flex:1}header .mut{color:var(--mut);font-size:12px}
.dot{width:10px;height:10px;border-radius:50%;background:var(--red)}.dot.on{background:var(--green);box-shadow:0 0 0 4px rgba(56,211,159,.18)}
main{max-width:960px;margin:0 auto;padding:22px 16px 50px}
.state{font-size:13px;color:var(--mut);margin-bottom:14px}
.state b{color:var(--fg)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:15px 16px}
.card .k{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.05em}
.card .v{font-size:28px;font-weight:700;margin-top:4px;font-variant-numeric:tabular-nums}
.card .s{color:var(--mut);font-size:12px;margin-top:2px}
.green{color:var(--green)}.red{color:var(--red)}.amber{color:var(--amber)}.blue{color:var(--blue)}
h2{font-size:13px;color:var(--mut);text-transform:uppercase;letter-spacing:.06em;margin:22px 0 8px;font-weight:600}
.box{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--mut);font-weight:500;font-size:12px}tr:last-child td{border-bottom:0}
.pill{display:inline-block;padding:1px 9px;border-radius:99px;font-size:12px;font-weight:600}.pill.buy{color:var(--green);background:rgba(56,211,159,.12)}.pill.sell{color:var(--blue);background:rgba(108,182,255,.12)}.pill.live{color:var(--amber);background:rgba(255,180,84,.12)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--mut)}
.empty{color:var(--mut);padding:14px 12px}
details{margin-top:16px;color:var(--mut);font-size:13px}details summary{cursor:pointer}pre{white-space:pre-wrap;background:#0a1017;border:1px solid var(--line);border-radius:10px;padding:10px 12px;max-height:260px;overflow:auto;color:#c3d0dd;font-size:12px}
.note{color:var(--mut);font-size:12px;margin-top:10px}
</style></head><body>
<header><span class="dot" id="dot"></span><h1>Bot Polymarket</h1><span class="sp"></span><span class="mut" id="gen">cargando…</span></header>
<main>
 <div class="state" id="state">—</div>
 <div class="cards">
  <div class="card"><div class="k">Ganancia</div><div class="v" id="profit">—</div><div class="s">ventas − compras llenadas</div></div>
  <div class="card"><div class="k">Órdenes abiertas</div><div class="v" id="open">—</div><div class="s" id="res">—</div></div>
  <div class="card"><div class="k">Gastado</div><div class="v" id="spent">—</div><div class="s">compras llenadas</div></div>
  <div class="card"><div class="k">Vendido</div><div class="v" id="recv">—</div><div class="s">ventas llenadas</div></div>
  <div class="card"><div class="k">Límites</div><div class="v" id="room">—</div><div class="s" id="caps">—</div></div>
 </div>
 <h2>Órdenes abiertas del bot</h2><div class="box" id="live"></div>
 <h2>Operaciones llenadas</h2><div class="box" id="fills"></div>
 <details><summary>Ver últimas líneas del log</summary><pre id="log"></pre></details>
 <div class="note">Solo se muestran las órdenes que puso el bot (su ledger). No incluye operaciones manuales de la cuenta.</div>
</main>
<script>
const $=id=>document.getElementById(id);
const usd=x=>'$'+Number(x||0).toFixed(2);
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const when=t=>t?new Date(t*1000).toLocaleString('es-CO',{hour:'2-digit',minute:'2-digit',day:'2-digit',month:'2-digit'}):'—';
async function tick(){
 try{
  const d=await (await fetch('api/snapshot',{cache:'no-store'})).json();
  $('gen').textContent='actualizado '+new Date().toLocaleTimeString();
  $('dot').className='dot'+(d.alive?' on':'');
  $('state').innerHTML=d.alive
    ? `<b class="green">Bot corriendo</b> · modo <b>${esc(d.mode)}</b> · ${d.orders_total} órdenes en total${d.last_log_time?' · última ronda '+esc(d.last_log_time):''}`
    : `<b class="red">Bot detenido</b> · no está operando ahora mismo`;
  $('profit').textContent=usd(d.profit_usd); $('profit').className='v '+(Number(d.profit_usd)>0?'green':(Number(d.profit_usd)<0?'red':''));
  $('open').textContent=d.open_orders; $('res').textContent=usd(d.reserved_usd)+' reservado';
  $('spent').textContent=usd(d.spent_usd); $('recv').textContent=usd(d.received_usd);
  $('room').textContent=d.room_left!==null&&d.room_left!==undefined?usd(d.room_left):'—';
  $('caps').textContent=d.caps.total?`tope $${d.caps.total} total / $${d.caps.daily} por día`:'—';
  if(d.live.length){
   let h='<table><tr><th>Lado</th><th>Precio</th><th>Acciones</th><th>Llenado</th><th>Expira</th></tr>';
   for(const o of d.live) h+=`<tr><td><span class="pill ${o.side==='BUY'?'buy':'sell'}">${o.side==='BUY'?'COMPRA':'VENTA'}</span></td><td>$${Number(o.price).toFixed(2)}</td><td>${o.size}</td><td>${o.matched}</td><td>${when(o.expires)}</td></tr>`;
   $('live').innerHTML=h+'</table>';
  } else $('live').innerHTML='<div class="empty">No hay órdenes abiertas del bot.</div>';
  if(d.fills.length){
   let h='<table><tr><th>Lado</th><th>Precio</th><th>Acciones</th><th>Llenado</th><th>Estado</th></tr>';
   for(const o of d.fills.slice().reverse()) h+=`<tr><td><span class="pill ${o.side==='BUY'?'buy':'sell'}">${o.side==='BUY'?'COMPRA':'VENTA'}</span></td><td>$${Number(o.price).toFixed(2)}</td><td>${o.size}</td><td>${o.matched}</td><td>${esc(o.state)}</td></tr>`;
   $('fills').innerHTML=h+'</table>';
  } else $('fills').innerHTML='<div class="empty">Todavía no se ha llenado ninguna orden del bot.</div>';
  $('log').textContent=d.log.slice().reverse().join('\n');
 }catch(e){ $('gen').textContent='error: '+e.message; $('dot').className='dot'; }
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
