"""Northstar: paper trading only. No exchange accounts, credentials or orders."""
import hashlib
import secrets
from http.cookies import SimpleCookie, CookieError
from urllib.parse import parse_qs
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
SESSION_KEY = secrets.token_bytes(32)
SESSION_NAME = "northstar_session"
SESSION_TTL = 12 * 60 * 60
LOGIN_ATTEMPTS = []
LOGIN_LOCK = threading.Lock()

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

def session_token():
    payload = str(int(time.time()) + SESSION_TTL) + "." + secrets.token_hex(24)
    signature = hmac.new(SESSION_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature

def valid_session(token):
    try:
        expiry, nonce, signature = token.split(".")
        if not int(time.time()) < int(expiry) <= int(time.time())+SESSION_TTL:
            return False
        expected=hmac.new(SESSION_KEY,(expiry+"."+nonce).encode(),hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature.encode(),expected.encode())
    except (ValueError,TypeError):
        return False

def login_page(error=""):
    alert = '<p role="alert" style="color:#ff8292">'+error+'</p>' if error else ""
    return ("""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Northstar AI | Inloggen</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(ellipse at top,#182d50,#0a1020 65%);color:#edf3ff;font:15px system-ui,sans-serif;padding:24px}
main{width:min(100%,400px);background:#111c30;border:1px solid #263650;border-radius:20px;padding:32px;box-shadow:0 20px 70px #0005}
.logo{background:linear-gradient(135deg,#477fff,#43d5a2);color:#071322;width:48px;height:48px;border-radius:14px;display:grid;place-items:center;font-size:23px;font-weight:900}h1{font-size:26px;margin:18px 0 5px}p{color:#91a1bb;line-height:1.55}label{display:block;color:#aab8cf;margin:14px 0 6px}input{width:100%;padding:13px;border:1px solid #344763;background:#0b1425;border-radius:10px;color:#edf3ff;font:inherit}button{width:100%;margin-top:20px;padding:13px;background:#3478f6;border:0;border-radius:10px;color:white;font:inherit;font-weight:700;cursor:pointer}.small{font-size:12px}
</style></head><body><main><div class="logo">N</div><h1>Northstar AI</h1><p>Log in op je persoonlijke demo-dashboard.</p>"""+alert+"""
<form method="post" action="/login"><label for="username">Gebruikersnaam</label><input id="username" name="username" autocomplete="username" value="northstar" required>
<label for="password">Wachtwoord</label><input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Inloggen</button></form><p class="small">Demo-modus · Geen echte orders of echt geld.</p></main></body></html>""").encode()

class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        if not PASSWORD:
            return True
        try:
            cookies=SimpleCookie(self.headers.get("Cookie",""))
            morsel=cookies.get(SESSION_NAME)
            return bool(morsel and valid_session(morsel.value))
        except CookieError:
            return False

    def redirect(self, location, cookie=None):
        self.send_response(303)
        self.send_header("Location",location)
        self.send_header("Cache-Control","no-store")
        if cookie:
            self.send_header("Set-Cookie",cookie)
        self.send_header("Content-Length","0")
        self.end_headers()

    def login(self):
        if self.headers.get("Content-Type","").split(";")[0]!="application/x-www-form-urlencoded":
            return self.send(400,login_page("Ongeldig inlogverzoek."),"text/html; charset=utf-8")
        try:
            n=int(self.headers.get("Content-Length","0"))
            if not 0<n<=4096: raise ValueError()
            data=parse_qs(self.rfile.read(n).decode(),max_num_fields=4)
            username=data.get("username",[""])[0]
            password=data.get("password",[""])[0]
        except (ValueError,UnicodeError):
            return self.send(400,login_page("Ongeldig inlogverzoek."),"text/html; charset=utf-8")
        with LOGIN_LOCK:
            now=time.monotonic()
            LOGIN_ATTEMPTS[:]=[t for t in LOGIN_ATTEMPTS if now-t<60]
            if len(LOGIN_ATTEMPTS)>=20:
                return self.send(429,login_page("Te veel pogingen. Wacht een minuut."),"text/html; charset=utf-8")
            if not hmac.compare_digest(username.encode(),b"northstar") or not hmac.compare_digest(password.encode(),PASSWORD.encode()):
                LOGIN_ATTEMPTS.append(now)
                return self.send(401,login_page("Gebruikersnaam of wachtwoord is onjuist."),"text/html; charset=utf-8")
        secure="; Secure" if os.getenv("RENDER") or self.headers.get("X-Forwarded-Proto")=="https" else ""
        cookie=f"{SESSION_NAME}={session_token()}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"+secure
        return self.redirect("/",cookie)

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
        if self.path == "/login":
            if self.authorized(): return self.redirect("/")
            return self.send(200,login_page(),"text/html; charset=utf-8")
        if not self.authorized():
            if self.path in ("/","/index.html"):
                return self.redirect("/login")
            return self.send(401,{"error":"Log opnieuw in"})
        if self.path in ("/","/index.html"):
            return self.send(200,(ROOT/"index.html").read_bytes(),"text/html; charset=utf-8")
        if self.path=="/api/state":
            with LOCK: return self.send(200,state())
        self.send(404,{"error":"Niet gevonden"})

    def do_POST(self):
        if self.path=="/login":
            return self.login()
        if not self.authorized(): return self.send(401,{"error":"Log opnieuw in"})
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
