"""Northstar: paper trading only. No exchange accounts, credentials or orders."""
import base64
import hmac
import json
import math
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen, Request
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
FILE = Path(os.getenv("STATE_FILE", str(ROOT / "northstar_state.json")))
PASSWORD = os.getenv("DEMO_PASSWORD", "")
MARKETS = ("BTC-EUR", "ETH-EUR")
FEE = 0.0025  # illustrative configured fee, charged on both sides
SLIPPAGE = 0.0005  # illustrative price buffer
LOCK = threading.RLock()
SAMPLES = []
QUOTE = None
ERROR = "Wacht op de eerste koers"
STOP = threading.Event()

def today():
    return datetime.now(ZoneInfo("Europe/Amsterdam")).date().isoformat()

def new_state(capital=500):
    return dict(capital=capital, cash=capital, baseline=capital, date=today(),
                running=False, risk=1., target=1., stake=50., tp=1.5, sl=0.8,
                market="BTC-EUR", position=None, trades=[], history=[capital],
                test_pending=False, last_exit=0., message="Klaar om te starten")

def load():
    if not FILE.exists():
        return new_state()
    try:
        s = json.loads(FILE.read_text())
        if set(new_state()) - set(s):
            raise ValueError("onvolledige status")
        return s
    except Exception as exc:
        # Never silently overwrite damaged financial simulation history.
        raise RuntimeError("Demo-status kon niet worden gelezen") from exc

S = load()

def save():
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(S, allow_nan=False))
    os.replace(tmp, FILE)

def equity(q=None):
    p = S["position"]
    if not p:
        return S["cash"]
    q = q or QUOTE
    # last executable estimated exit; no invented quote on a connection failure
    bid = q["bid"] if q and q["market"] == p["market"] else p["last_bid"]
    return S["cash"] + p["qty"] * bid * (1-SLIPPAGE) * (1-FEE)

def fresh():
    return QUOTE and QUOTE["market"] == S["market"] and time.time()-QUOTE["at"] < 15 and not ERROR

def rollover(q=None):
    if S["date"] != today():
        S["date"] = today()
        S["baseline"] = equity(q)
        S["message"] = "Nieuwe handelsdag: daggrenzen opnieuw berekend"

def log(side, p, price, pnl=None):
    S["trades"].append(dict(time=datetime.now(ZoneInfo("Europe/Amsterdam")).isoformat(timespec="seconds"),
      pair=p["market"], side=side, price=price, amount=p["cost"], pnl=pnl,
      balance=equity(), reason=p["reason"]))
    S["trades"] = S["trades"][-200:]

def buy(q, reason, test=False):
    if not S["running"] or S["position"]:
        return
    budget = min(S["stake"], S["cash"])
    # Budget includes fee, so cash never becomes negative.
    price = q["ask"] * (1+SLIPPAGE)
    qty = budget / (price * (1+FEE))
    if budget < 5 or qty > q["ask_size"] or qty > q["bid_size"]:
        S["message"] = "Onvoldoende virtueel saldo of orderboekvolume"
        return
    p = dict(market=S["market"], qty=qty, cost=budget, price=price,
             at=time.time(), last_bid=q["bid"], reason=reason, test=test)
    # Check loss budget including spread and estimated exit fees before entry.
    if equity() - S["baseline"] - budget + qty*q["bid"]*(1-SLIPPAGE)*(1-FEE) <= -S["baseline"]*S["risk"]/100:
        S["running"] = False
        S["message"] = "Dagverliesruimte onvoldoende voor een nieuwe positie"
        return
    S["cash"] -= budget
    S["position"] = p
    S["test_pending"] = False
    log("KOOP", p, price)
    S["message"] = reason + " — virtuele koop uitgevoerd"

def sell(q, reason):
    p = S["position"]
    if not p:
        return
    # Do not simulate a full fill if top-of-book liquidity is insufficient.
    if p["qty"] > q["bid_size"]:
        S["running"] = False
        S["message"] = "Onvoldoende orderboekvolume voor verkoop; positie blijft bewaakt"
        return
    price = q["bid"] * (1-SLIPPAGE)
    proceeds = p["qty"]*price*(1-FEE)
    pnl = proceeds-p["cost"]
    S["cash"] += proceeds
    S["position"] = None
    S["last_exit"] = time.time()
    log("VERKOOP", dict(p, reason=reason), price, pnl)
    S["message"] = reason + " — virtuele verkoop uitgevoerd"

def tick(q):
    global QUOTE, ERROR
    QUOTE, ERROR = q, ""
    rollover(q)
    SAMPLES.append((q["bid"]+q["ask"])/2)
    del SAMPLES[:-20]
    p = S["position"]
    pnl = equity(q)-S["baseline"]
    loss = pnl <= -S["baseline"]*S["risk"]/100
    profit = pnl >= S["baseline"]*S["target"]/100
    if loss or profit:
        S["running"] = False
        S["test_pending"] = False
        reason = "Dagverliesgrens bereikt" if loss else "Dagwinstdoel bereikt"
        if p:
            sell(q, reason)
        else:
            S["message"] = reason
    elif p:
        p["last_bid"] = q["bid"]
        net = p["qty"]*q["bid"]*(1-SLIPPAGE)*(1-FEE)
        ret = (net/p["cost"]-1)*100
        if ret <= -S["sl"]:
            sell(q, "Stop-loss")
        elif ret >= S["tp"]:
            sell(q, "Take-profit")
        elif p["test"] and time.time()-p["at"] >= 60:
            sell(q, "Starttest afgerond (60 sec)")
        elif not S["running"]:
            sell(q, "Handmatig gestopt")
        elif len(SAMPLES)==20 and sum(SAMPLES[-5:])/5 < sum(SAMPLES)/20:
            sell(q, "Korte trend onder lange trend")
        else:
            S["message"] = "Open positie wordt bewaakt"
    elif S["running"]:
        if S["test_pending"]:
            buy(q, "Technische starttest (geen strategiesignaal)", True)
        elif len(SAMPLES)<20:
            S["message"] = f"Koershistorie verzamelen ({len(SAMPLES)}/20)"
        elif time.time()-S["last_exit"] < 60:
            S["message"] = "Wachttijd na vorige verkoop"
        elif sum(SAMPLES[-5:])/5 > sum(SAMPLES)/20 * 1.001:
            buy(q, "Trendregel: korte gemiddelde boven lange gemiddelde")
        else:
            S["message"] = "Geen koopsignaal — wacht op stijgende trend"
    S["history"].append(equity(q))
    S["history"] = S["history"][-300:]
    save()

def fetch_quote(market):
    url = "https://api.bitvavo.com/v2/ticker/book?market="+market
    req = Request(url, headers={"User-Agent":"Northstar-paper-demo/1.0"})
    with urlopen(req, timeout=8) as response:
        data = json.load(response)
    if isinstance(data, list):
        data = next(x for x in data if x["market"]==market)
    if data["market"] != market:
        raise ValueError("verkeerde markt")
    q = dict(market=market, bid=float(data["bid"]), ask=float(data["ask"]),
             bid_size=float(data["bidSize"]), ask_size=float(data["askSize"]), at=time.time())
    if not all(math.isfinite(q[k]) and q[k]>0 for k in ("bid","ask","bid_size","ask_size")) or q["ask"]<q["bid"]:
        raise ValueError("ongeldige koers")
    return q

def engine():
    global ERROR
    while not STOP.is_set():
        with LOCK:
            market = S["market"]
        try:
            q = fetch_quote(market)
            with LOCK:
                if market == S["market"]:
                    tick(q)
        except Exception as exc:
            with LOCK:
                ERROR = "Koers/opslaan mislukt: "+type(exc).__name__+" — geen nieuwe orders zonder actuele koers"
            print("Engine:", repr(exc), flush=True)
        STOP.wait(5)

def number(data, name, lo, hi):
    val = float(data[name])
    if not math.isfinite(val) or not lo<=val<=hi:
        raise ValueError(f"{name}: kies een waarde tussen {lo} en {hi}")
    return val

def command(data):
    global QUOTE, ERROR
    action = data.get("action")
    if action=="stop":
        S["running"] = S["test_pending"] = False
        if S["position"] and fresh():
            sell(QUOTE,"Handmatig gestopt")
        else:
            S["message"] = "Gepauzeerd; eventuele positie wordt gesloten bij actuele koers"
    elif action=="reset":
        if S["running"] or S["position"]:
            raise ValueError("Stop eerst de bot en wacht totdat de positie gesloten is.")
        capital = number(data,"capital",100,100000)
        S.clear(); S.update(new_state(capital))
        SAMPLES.clear(); QUOTE=None; ERROR="Wacht op de eerste koers"
    elif action=="start":
        if S["running"] or S["position"]:
            raise ValueError("Bot draait al of er is een open positie.")
        capital=number(data,"capital",100,100000)
        if capital != S["capital"]:
            if S["trades"]:
                raise ValueError("Gebruik Nieuw saldo om een nieuwe demo te beginnen.")
            S.update(capital=capital,cash=capital,baseline=capital,history=[capital])
        market=data.get("market")
        if market not in MARKETS:
            raise ValueError("Ongeldige markt")
        settings=dict(risk=number(data,"risk",.1,10),target=number(data,"target",.1,20),
                      stake=number(data,"stake",5,capital),tp=number(data,"tp",.1,20),
                      sl=number(data,"sl",.1,20))
        rollover()
        if equity()-S["baseline"] <= -S["baseline"]*settings["risk"]/100 or equity()-S["baseline"] >= S["baseline"]*settings["target"]/100:
            raise ValueError("Daggrens bereikt. Wacht op de volgende handelsdag of pas de demogrens bewust aan.")
        if market != S["market"]:
            QUOTE=None; ERROR="Wacht op eerste koers"; SAMPLES.clear()
        S.update(settings,market=market,running=True,
                 test_pending=bool(data.get("test")),message="Wacht op actuele koers")
    elif action=="test":
        if not S["running"] or S["position"]:
            raise ValueError("Start de bot en wacht totdat er geen positie open is.")
        S["test_pending"]=True
        S["message"]="Technische test aangevraagd"
    else:
        raise ValueError("Onbekende actie")
    save()

def state():
    return dict(S, equity=equity(), pnl=equity()-S["baseline"],
                quote=QUOTE, quote_ok=bool(fresh()), error=ERROR, fee=FEE, samples=len(SAMPLES))

class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        if not PASSWORD:
            return True
        token = base64.b64encode(("northstar:"+PASSWORD).encode()).decode()
        if hmac.compare_digest(self.headers.get("Authorization",""),"Basic "+token):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate",'Basic realm="Northstar demo", charset="UTF-8"')
        self.end_headers()
        return False

    def send(self, code, payload, ctype="application/json"):
        if not isinstance(payload,bytes):
            payload=json.dumps(payload,allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type",ctype)
        self.send_header("Content-Length",str(len(payload)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path=="/health":
            return self.send(200,{"ok":True})
        if not self.authorized(): return
        if self.path in ("/","/index.html"):
            return self.send(200,(ROOT/"index.html").read_bytes(),"text/html; charset=utf-8")
        if self.path=="/api/state":
            with LOCK: return self.send(200,state())
        self.send(404,{"error":"Niet gevonden"})

    def do_POST(self):
        if not self.authorized(): return
        if self.path!="/api/action":
            return self.send(404,{"error":"Niet gevonden"})
        # Non-simple request header prevents cross-origin form submissions.
        if self.headers.get("X-Northstar")!="demo" or self.headers.get("Content-Type","").split(";")[0]!="application/json":
            return self.send(403,{"error":"Ongeldig verzoek"})
        try:
            n=int(self.headers.get("Content-Length","0"))
            if not 0<n<=8192: raise ValueError("Ongeldig verzoek")
            data=json.loads(self.rfile.read(n))
            with LOCK:
                command(data)
                return self.send(200,state())
        except (ValueError,TypeError,KeyError) as exc:
            return self.send(400,{"error":str(exc)})
        except Exception as exc:
            print("Action:",repr(exc),flush=True)
            return self.send(500,{"error":"Serverfout — controleer Render logs"})

if __name__=="__main__":
    if os.getenv("RENDER") and not PASSWORD:
        raise SystemExit("Stel DEMO_PASSWORD in bij Render Environment Variables.")
    threading.Thread(target=engine,daemon=True).start()
    server=ThreadingHTTPServer(("0.0.0.0",int(os.getenv("PORT","10000"))),Handler)
    print("Northstar paper demo gestart",flush=True)
    try: server.serve_forever()
    finally: STOP.set(); server.server_close()
