"""Papirbot: handler memecoins med LEGEPENGE ud fra kurser fra DEX Screener.

Botten har ingen wallet, ingen nøgler og ingen kode til rigtige handler.
Start: python papirbot.py      Stop: Ctrl+C
"""
import html
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------- Regler, du kan ændre ----------
START_USD = 100.0          # legepenge
PER_COIN_USD = 10.0        # beløb pr. køb
MAX_OPEN = 8               # højst så mange coins ad gangen
STOP_PCT = 30.0            # sælg ved dette tab
GOAL_PCT = 100.0           # sælg ved denne gevinst
MAX_DAYS = 7.0             # sælg efter så mange dage
CHAINS = {"solana", "base", "bsc"}
MIN_LIQ = 100_000          # mindste likviditet i USD
MIN_VOL_H1 = 20_000        # mindste volumen den seneste time i USD
MIN_AGE_H = 24             # coinen skal være mindst så gammel
MIN_SELLS_H1 = 30          # så mange skal have solgt den seneste time
RISE_H1 = (3, 60)          # kursstigning den seneste time, min og maks. i %
FEE = 0.01                 # gebyr pr. handel (1 %)
SLIP = 0.01                # dårligere kurs pr. handel (1 %)
NETWORK_USD = 0.05         # netværksgebyr pr. handel
PRICE_EVERY = 60           # sekunder mellem kurstjek
SEARCH_EVERY = 600         # sekunder mellem søgninger
PHONE = True               # vis rapporten på telefonen via dit wifi
PHONE_PORT = 8765
# ------------------------------------------

API = "https://api.dexscreener.com"
HERE = Path(__file__).resolve().parent
STATE, REPORT = HERE / "papirbot_data.json", HERE / "rapport.html"
SKIP = {"SOL", "WSOL", "ETH", "WETH", "BNB", "WBNB", "USDC", "USDT", "USD1", "DAI", "BTC", "WBTC", "CBBTC"}


LAST = {"checked": 0, "why": {}}  # seneste søgning, vises kun i rapporten


def log(text):
    print(f"{datetime.now():%d.%m %H:%M}  {text}", flush=True)


def get(path):
    req = urllib.request.Request(API + path, headers={"User-Agent": "papirbot/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def num(x, default=0.0):
    try:
        v = float(x)
        return v if v == v and abs(v) != float("inf") else default
    except (TypeError, ValueError):
        return default


def sub(d, *keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return num(d)


def new_state():
    return {"start": time.time(), "cash": START_USD, "start_usd": START_USD, "open": {}, "closed": [], "seen": {}}


def load():
    return json.loads(STATE.read_text("utf-8")) if STATE.exists() else new_state()


def write(path, text):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, "utf-8")
    os.replace(tmp, path)


def slip(usd, liq):
    """Fast slippage plus den kurspåvirkning, handlen selv giver."""
    return min(0.99, SLIP + usd / max(liq / 2, 1.0))


def sale_value(units, price, liq):
    gross = units * price
    return max(0.0, gross * (1 - slip(gross, liq)) * (1 - FEE) - NETWORK_USD)


def key(chain, addr):
    return f"{chain}:{addr}"


def same(a, b):
    return a.lower() == b.lower() if a.startswith("0x") else a == b


def fetch_pairs(tokens):
    """Returnerer ({nøgle: [pairs]}, nøgler der blev slået op uden fejl)."""
    found, asked, groups = {}, set(), {}
    for chain, addr in tokens:
        groups.setdefault(chain, []).append(addr)
    for chain, addrs in groups.items():
        for i in range(0, len(addrs), 30):
            part = addrs[i:i + 30]
            try:
                data = get(f"/tokens/v1/{chain}/{','.join(part)}")
            except Exception as e:
                explain(e)
                continue
            if not isinstance(data, list):
                continue
            for a in part:
                asked.add(key(chain, a))
                found[key(chain, a)] = [p for p in data if isinstance(p, dict) and same(str((p.get("baseToken") or {}).get("address", "")), a)]
    return found, asked


def best(pairs):
    pairs = [p for p in pairs if num(p.get("priceUsd")) > 0]
    return max(pairs, key=lambda p: sub(p, "liquidity", "usd"), default=None)


def reject(p, now):
    """Tom tekst betyder, at coinen består. Ellers grunden til at springe over."""
    buys, sells = sub(p, "txns", "h1", "buys"), sub(p, "txns", "h1", "sells")
    rise, created = sub(p, "priceChange", "h1"), num(p.get("pairCreatedAt")) / 1000
    if str(p["baseToken"].get("symbol", "")).upper() in SKIP:
        return "ikke en memecoin"
    if sub(p, "liquidity", "usd") < MIN_LIQ:
        return "lav likviditet"
    if not created or now - created < MIN_AGE_H * 3600:
        return "for ny"
    if sub(p, "volume", "h1") < MIN_VOL_H1:
        return "lav volumen"
    if sells < MIN_SELLS_H1 or sells < buys * 0.3:
        return "for få salg"
    if buys <= sells:
        return "flere salg end køb"
    if not RISE_H1[0] <= rise <= RISE_H1[1]:
        return "kursen passer ikke"
    return ""


def sell(s, k, value, price, why, now):
    o = s["open"].pop(k)
    s["cash"] += value
    s["seen"][k] = now
    s["closed"].append({**o, "closed": now, "exit": price, "value": value, "why": why})
    log(f"SOLGT {o['name']}: {value - o['cost']:+.2f} USD ({why})")


def check_open(s, now):
    if not s["open"]:
        return
    found, asked = fetch_pairs([(o["chain"], o["addr"]) for o in s["open"].values()])
    for k, o in list(s["open"].items()):
        if k not in asked:
            continue  # netværksfejl: behold seneste kurs og prøv igen
        pairs = found.get(k, [])
        p = best([x for x in pairs if x.get("pairAddress") == o["pair"]]) or best(pairs)
        if not p:
            o.setdefault("missing", now)
            if now - o["missing"] > 6 * 3600:
                sell(s, k, 0.0, 0.0, "handlen forsvandt, regnet som tabt", now)
            continue
        o.pop("missing", None)
        o["price"], o["liq"] = num(p["priceUsd"]), sub(p, "liquidity", "usd")
        o["value"] = sale_value(o["units"], o["price"], o["liq"])
        pct = (o["price"] / o["entry"] - 1) * 100
        why = ("likviditeten faldt" if o["liq"] < o["liq0"] * 0.3 else
               "tabsgrænse" if pct <= -STOP_PCT else
               "gevinstmål" if pct >= GOAL_PCT else
               "tiden gik" if now - o["opened"] > MAX_DAYS * 86400 else "")
        if why:
            sell(s, k, o["value"], o["price"], why, now)


def discover():
    """Tokens fra trendtemaer og nye profiler samt betalt omtale (boosts)."""
    tokens = {}

    def add(chain, addr):
        if chain in CHAINS and isinstance(addr, str) and addr.isalnum():
            tokens[key(chain, addr)] = (chain, addr)

    def attempt(path):
        try:
            return get(path)
        except Exception as e:
            explain(e)
            return None

    metas = attempt("/metas/trending/v1")
    for m in (metas if isinstance(metas, list) else [])[:8]:
        slug = str(m.get("slug", ""))
        if slug.replace("-", "").replace("_", "").isalnum():
            detail = attempt(f"/metas/meta/v1/{slug}")
            for p in (detail.get("pairs") or [] if isinstance(detail, dict) else []):
                add(p.get("chainId"), (p.get("baseToken") or {}).get("address"))
    for path in ("/token-boosts/top/v1", "/token-profiles/latest/v1"):
        rows = attempt(path)
        for r in rows if isinstance(rows, list) else []:
            add(r.get("chainId"), r.get("tokenAddress"))
    return list(tokens.values())


def look_for_buys(s, now):
    if len(s["open"]) >= MAX_OPEN or s["cash"] < PER_COIN_USD:
        return
    s["seen"] = {k: t for k, t in s["seen"].items() if now - t < MAX_DAYS * 86400}
    tokens = [t for t in discover() if key(*t) not in s["open"] and key(*t) not in s["seen"]]
    found, _ = fetch_pairs(tokens)
    good, why = [], {}
    for k, pairs in found.items():
        p = best(pairs)
        reason = reject(p, now) if p else "ingen kurs"
        if reason:
            why[reason] = why.get(reason, 0) + 1
        else:
            good.append((sub(p, "volume", "h1") / sub(p, "liquidity", "usd"), k, p))
    good.sort(key=lambda g: g[0], reverse=True)
    LAST.update(checked=len(found), why=why)
    log(f"Søgte: {len(found)} coins tjekket, {len(good)} bestod reglerne")
    log("Sprunget over: " + (", ".join(f"{w} {n}" for w, n in sorted(why.items(), key=lambda x: -x[1])) or "ingen"))
    for _, k, p in good:
        if len(s["open"]) >= MAX_OPEN or s["cash"] < PER_COIN_USD:
            break
        price, liq = num(p["priceUsd"]), sub(p, "liquidity", "usd")
        units = (PER_COIN_USD - NETWORK_USD) * (1 - FEE) / (price * (1 + slip(PER_COIN_USD, liq)))
        chain, addr = k.split(":", 1)
        s["cash"] -= PER_COIN_USD
        s["open"][k] = {"name": str(p["baseToken"].get("symbol") or "?")[:20], "chain": chain, "addr": addr, "pair": p.get("pairAddress"),
                        "cost": PER_COIN_USD, "units": units, "entry": price, "price": price, "liq0": liq, "liq": liq,
                        "value": sale_value(units, price, liq), "opened": now}
        log(f"KØBT (papir) {s['open'][k]['name']} på {chain} for {PER_COIN_USD:.2f} USD")


def total(s):
    return s["cash"] + sum(o["value"] for o in s["open"].values())


def report(s, now):
    e, t = html.escape, total(s)
    diff, wins = t - s["start_usd"], sum(c["value"] > c["cost"] for c in s["closed"])
    color = lambda v: "good" if v >= 0 else "bad"
    day = lambda x: datetime.fromtimestamp(x).strftime("%d.%m %H:%M")
    row = lambda o, last: (f"<tr><td><b>{e(o['name'])}</b><br><small>{e(o['chain'])}: {e(o['addr'])}</small></td>"
                           f"<td class={color(o['value'] - o['cost'])}>{o['value'] - o['cost']:+.2f}</td><td>{last}</td></tr>")
    opened = "".join(row(o, "Købt " + day(o["opened"])) for o in s["open"].values()) or "<tr><td colspan=3>Ingen lige nu</td></tr>"
    closed = "".join(row(c, e(c["why"]) + "<br>" + day(c["closed"])) for c in reversed(s["closed"][-200:])) or "<tr><td colspan=3>Ingen endnu</td></tr>"
    skipped = "".join(f"<tr><td>{e(w)}</td><td>{n}</td></tr>" for w, n in sorted(LAST["why"].items(), key=lambda x: -x[1])) or "<tr><td>Ingen</td></tr>"
    write(REPORT, f"""<!DOCTYPE html><html lang="da"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><meta http-equiv="refresh" content="60">
<title>Papirbot</title><style>:root{{color-scheme:light dark}}body{{font:16px/1.5 system-ui;max-width:850px;margin:auto;padding:20px}}h1{{font-size:44px;margin:0;line-height:1.1}}table{{width:100%;border-collapse:collapse}}td{{padding:10px 6px;border-top:1px solid #8886;vertical-align:top;overflow-wrap:anywhere}}.good{{color:#16905a}}.bad{{color:#e0453e}}small{{opacity:.7}}</style>
<p>Papirbot · kun legepenge</p><h1 class="{color(diff)}">{diff:+.2f} USD</h1>
<p>Værdi {t:.2f} USD · kontant {s['cash']:.2f} USD · {wins} af {len(s['closed'])} lukkede handler gav gevinst<br>Startet {day(s['start'])} · opdateret {day(now)}</p>
<h2>Åbne handler</h2><table>{opened}</table><h2>Lukkede handler</h2><table>{closed}</table>
<h2>Seneste søgning</h2><p>{LAST["checked"]} coins tjekket. Første regel, hver coin faldt på:</p><table>{skipped}</table>
<p><small>Tallene er i USD efter anslåede gebyrer og dårligere salgskurser. Rigtige handler kan gå dårligere.</small></p></html>""")


class Phone(BaseHTTPRequestHandler):
    """Viser kun rapporten. Man kan ikke ændre noget herfra."""
    timeout = 10

    def do_GET(self):
        if self.path != "/" or not REPORT.exists():
            self.send_error(404)
            return
        body = REPORT.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_phone():
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PHONE_PORT), Phone)
    except OSError as e:
        log(f"Telefonvisning kunne ikke starte ({e}). Botten kører videre.")
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # sender intet, finder kun computerens egen adresse
        log(f"Åbn på telefonen (samme wifi): http://{probe.getsockname()[0]}:{PHONE_PORT}")
    except OSError:
        log("Ingen wifi-adresse fundet, så rapporten kan kun ses på computeren.")
    finally:
        probe.close()


def explain(e):
    reason = getattr(e, "reason", e)
    if isinstance(reason, ssl.SSLCertVerificationError):
        log("Python mangler certifikater. På Mac: åbn Programmer > Python og kør 'Install Certificates.command'.")
    elif isinstance(e, urllib.error.HTTPError) and e.code == 429:
        log("DEX Screener beder om en pause. Prøver igen senere.")
    else:
        log(f"Kunne ikke hente data ({reason}). Prøver igen senere.")


def once():
    """Ét gennemløb, til fx GitHub Actions: tjek kurser, søg, gem og stop."""
    s, now = load(), time.time()
    check_open(s, now)
    look_for_buys(s, now)
    write(STATE, json.dumps(s, ensure_ascii=False, indent=1))
    report(s, now)
    log(f"Færdig. Værdi: {total(s):.2f} USD.")


def main():
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 48713))
    except OSError:
        sys.exit("Papirbot kører allerede i et andet vindue.")
    try:
        s = load()
    except (ValueError, OSError) as e:
        sys.exit(f"Kan ikke læse papirbot_data.json ({e}). Omdøb filen for at starte forfra.")
    log(f"Papirbot er startet med {total(s):.2f} USD i legepenge. Stop med Ctrl+C.")
    report(s, time.time())
    if PHONE:
        start_phone()
    webbrowser.open(REPORT.as_uri())
    searched = 0.0
    try:
        while True:
            now = time.time()
            try:
                check_open(s, now)
                if now - searched >= SEARCH_EVERY:
                    searched = now
                    look_for_buys(s, now)
            except Exception as e:
                log(f"Uventet fejl: {e!r}. Prøver igen.")
            write(STATE, json.dumps(s, ensure_ascii=False, indent=1))
            report(s, now)
            time.sleep(PRICE_EVERY)
    except KeyboardInterrupt:
        write(STATE, json.dumps(s, ensure_ascii=False, indent=1))
        log(f"Stoppet. Værdi: {total(s):.2f} USD. Dine data er gemt.")


if __name__ == "__main__":
    once() if "--once" in sys.argv else main()
