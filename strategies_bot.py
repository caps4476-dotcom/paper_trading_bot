"""
Strategie-Bot – zwei zusätzliche Paper-Konten neben dem Signal-Konto:

  1. GRID-BOT („Raster“)          -> grid_state.json
     Kauft BTC, ETH und Gold in Stufen, wenn der Kurs fällt, und verkauft jede
     Stufe wieder, sobald sie eine Stufe im Plus ist. Viele kleine Gewinne,
     aber bei langem Abwärtstrend bleibt Bestand im Minus liegen.

  2. RÜCKKEHR ZUR MITTE           -> mr_state.json
     Kauft, wenn der Kurs stark übertrieben gefallen ist (unter dem unteren
     Bollinger-Band UND RSI unter 30), verkauft (Short), wenn er stark übertrieben
     gestiegen ist (über dem oberen Band UND RSI über 70). Ziel: die Mittellinie.

Läuft im selben 5-Minuten-Takt wie paper_bot.py. Kein echtes Geld.
Alle Kurse: öffentliche Binance-Daten, Prüfung Minute für Minute.
"""

import html
import json
import os
import time
import uuid
from datetime import datetime, timezone

import requests

# ---------------------------------------------------------------------------
# Einstellungen
# ---------------------------------------------------------------------------

START_BALANCE = 10_000.0
FEE_PERCENT = 0.05          # Gebühr pro Seite in % (wie im Signal-Konto)

# --- Grid-Bot -------------------------------------------------------------
# Abstand zwischen zwei Stufen in % und Anzahl Stufen je Markt.
# Das Startkapital wird gleichmäßig auf die Märkte verteilt, jede Stufe bekommt
# denselben Betrag (z. B. 10.000 $ / 3 Märkte / 10 Stufen = 333 $ pro Kauf).
GRID_MARKETS = {
    "BTCUSDT":  {"spacing": 1.0, "levels": 10},   # Stufen bis 10 % unter Start
    "ETHUSDT":  {"spacing": 1.2, "levels": 10},   # ETH schwankt stärker
    "PAXGUSDT": {"spacing": 0.5, "levels": 10},   # Gold schwankt weniger
}

# --- Rückkehr zur Mitte ---------------------------------------------------
MR_MARKETS = ["BTCUSDT", "ETHUSDT", "PAXGUSDT"]
MR_INTERVAL = "15m"
MR_INTERVAL_MS = 15 * 60_000
MR_RSI_LOW = 30             # BUY nur, wenn RSI darunter
MR_RSI_HIGH = 70            # SELL nur, wenn RSI darüber
MR_SL_ATR = 2.0             # Stop Loss = 2 x ATR vom Einstieg (weit -> mehr Treffer)
MR_MAX_CANDLES = 32         # spätestens nach 32 Kerzen (8 Stunden) zum Marktpreis schließen
MR_RISK_PERCENT = 1.0       # Risiko pro Trade in % des Kontos
MR_MAX_LEVERAGE = 3.0       # Positionsgröße höchstens 3 x Kontostand

BOT_TOKEN = os.getenv("PAPER_BOT_TOKEN", "").strip()
OWNER_CHAT_ID = os.getenv("OWNER_CHAT_ID", "").strip()
TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

HERE = os.path.dirname(os.path.abspath(__file__))
GRID_FILE = os.path.join(HERE, "grid_state.json")
MR_FILE = os.path.join(HERE, "mr_state.json")

PRICE_URLS = ["https://data-api.binance.vision/api/v3", "https://api.binance.com/api/v3"]
NAMES = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "PAXGUSDT": "Gold"}


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def now_ms():
    return int(time.time() * 1000)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id():
    return uuid.uuid4().hex[:6]


# ---------------------------------------------------------------------------
# Kursdaten
# ---------------------------------------------------------------------------

def _get(path, params):
    err = None
    for base in PRICE_URLS:
        try:
            r = requests.get(f"{base}/{path}", params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            err = e
            log(f"Kursabruf über {base} fehlgeschlagen: {e}")
    raise err


def get_price(symbol):
    return float(_get("ticker/price", {"symbol": symbol})["price"])


def closed_candles(symbol, interval, start_ms, max_total=3000):
    """Alle abgeschlossenen Kerzen ab start_ms: dicts mit t (open), ct (close), o, h, l, c."""
    out, cursor = [], start_ms
    while len(out) < max_total:
        data = _get("klines", {"symbol": symbol, "interval": interval, "startTime": cursor, "limit": 1000})
        if not data:
            break
        for k in data:
            if int(k[6]) >= now_ms():
                return out
            out.append({"t": int(k[0]), "ct": int(k[6]), "o": float(k[1]), "h": float(k[2]),
                        "l": float(k[3]), "c": float(k[4])})
        if len(data) < 1000:
            break
        cursor = int(data[-1][6]) + 1
    return out


def last_closed_candles(symbol, interval, n):
    data = _get("klines", {"symbol": symbol, "interval": interval, "limit": n + 1})
    out = []
    for k in data:
        if int(k[6]) < now_ms():
            out.append({"t": int(k[0]), "ct": int(k[6]), "o": float(k[1]), "h": float(k[2]),
                        "l": float(k[3]), "c": float(k[4])})
    return out


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def tg(text):
    if not (BOT_TOKEN and OWNER_CHAT_ID):
        log("Telegram nicht eingerichtet: " + text.replace("\n", " | ")[:120])
        return
    try:
        r = requests.post(f"{TG_API}/sendMessage", json={"chat_id": OWNER_CHAT_ID, "text": text,
                          "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=15)
        if not r.ok:
            log(f"Telegram-Fehler {r.status_code}: {r.text[:200]}")
    except requests.RequestException as e:
        log(f"Telegram nicht erreichbar: {e}")


def fmt(p):
    d = 5 if p < 10 else 3 if p < 1000 else 2
    s = f"{p:,.{d}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def money(v, sign=False):
    s = f"{abs(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if sign:
        return ("+" if v >= 0 else "−") + s + " $"
    return ("−" if v < 0 else "") + s + " $"


def fee(notional):
    return notional * FEE_PERCENT / 100


# ---------------------------------------------------------------------------
# Speichern / Laden
# ---------------------------------------------------------------------------

def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        base = default()
        base.update(data)
        return base
    except (FileNotFoundError, json.JSONDecodeError):
        return default()


def save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)


# ===========================================================================
# 1) GRID-BOT
# ===========================================================================

def grid_default():
    return {"strategy": "grid", "start_balance": START_BALANCE, "balance": START_BALANCE,
            "created": iso(now_ms()), "markets": {}, "open": [], "closed": []}


def grid_levels(m):
    s = m["spacing"] / 100
    return [m["anchor"] * (1 - s) ** i for i in range(m["levels"] + 1)]   # [0] = Anker


def grid_init_market(state, symbol, cfg):
    price = get_price(symbol)
    lot_usd = state["start_balance"] / len(GRID_MARKETS) / cfg["levels"]
    state["markets"][symbol] = {"spacing": cfg["spacing"], "levels": cfg["levels"], "lot_usd": lot_usd,
                                "anchor": price, "checked_until_ms": (now_ms() // 60_000) * 60_000}
    log(f"Grid {symbol}: Start bei {price}, Stufen alle {cfg['spacing']} %")


def grid_buy(state, symbol, m, level, price, at_ms):
    usd = min(m["lot_usd"], state["balance"])
    if usd < m["lot_usd"] * 0.5:
        return None                                    # kein Geld mehr frei
    qty = (usd - fee(usd)) / price
    lot = {"id": new_id(), "symbol": symbol, "side": "BUY", "level": level, "entry": price,
           "qty": qty, "notional": usd, "fee_open": fee(usd),
           "tp": grid_levels(m)[level - 1], "sl": None,
           "timeframe": "grid", "category": "Grid", "category_key": "GRID",
           "opened_at": iso(at_ms), "opened_ms": at_ms}
    state["balance"] -= usd
    state["open"].append(lot)
    return lot


def grid_sell(state, lot, price, at_ms):
    proceeds = lot["qty"] * price
    f = fee(proceeds)
    state["balance"] += proceeds - f
    pnl = proceeds - f - lot["notional"]
    c = dict(lot)
    c.update({"exit": price, "pnl": pnl, "reason": "TP", "closed_at": iso(at_ms),
              "fees": lot["fee_open"] + f, "r_multiple": None})
    state["open"] = [x for x in state["open"] if x["id"] != lot["id"]]
    state["closed"].append(c)
    return c


def grid_run():
    state = load(GRID_FILE, grid_default)
    events = []
    for symbol, cfg in GRID_MARKETS.items():
        if symbol not in state["markets"]:
            try:
                grid_init_market(state, symbol, cfg)
            except Exception as e:
                log(f"Grid {symbol} Start fehlgeschlagen: {e}")
            continue
        m = state["markets"][symbol]
        try:
            candles = closed_candles(symbol, "1m", m["checked_until_ms"])
        except Exception as e:
            log(f"Grid {symbol}: keine Kerzen ({e})")
            continue
        for k in candles:
            levels = grid_levels(m)
            # a) Verkäufe zuerst – nur Stufen, die schon vor dieser Minute gekauft waren
            sold_now = set()
            for lot in [x for x in state["open"] if x["symbol"] == symbol]:
                if k["h"] >= lot["tp"]:
                    events.append(("sell", grid_sell(state, lot, lot["tp"], k["ct"])))
                    sold_now.add(lot["level"])
            # b) Käufe: jede leere Stufe, die in dieser Minute erreicht wurde
            #    (eine gerade verkaufte Stufe erst in der nächsten Minute wieder – vorsichtig gerechnet)
            held = {x["level"] for x in state["open"] if x["symbol"] == symbol}
            for i in range(1, m["levels"] + 1):
                if i not in held and i not in sold_now and k["l"] <= levels[i]:
                    lot = grid_buy(state, symbol, m, i, levels[i], k["ct"])
                    if lot:
                        events.append(("buy", lot))
                        held.add(i)
            # c) Raster mitziehen, wenn nichts offen ist und der Kurs weiter steigt
            if not held and not sold_now:
                while k["h"] >= m["anchor"] * (1 + m["spacing"] / 100):
                    m["anchor"] *= 1 + m["spacing"] / 100
            m["checked_until_ms"] = k["ct"] + 1
        m["last_price"] = candles[-1]["c"] if candles else m.get("last_price")

    for kind, x in events:
        name = NAMES.get(x["symbol"], x["symbol"])
        held = sum(1 for o in state["open"] if o["symbol"] == x["symbol"])
        lv = state["markets"][x["symbol"]]["levels"]
        if kind == "buy":
            tg(f"🟦 <b>Grid · Kauf</b> {name} – Stufe {x['level']}/{lv}\n"
               f"zu {fmt(x['entry'])} für {money(x['notional'])}\n"
               f"Verkauf geplant bei {fmt(x['tp'])}\n"
               f"Belegte Stufen {name}: {held}/{lv}")
        else:
            tg(f"✅ <b>Grid · Gewinn</b> {name} {money(x['pnl'], True)}\n"
               f"{fmt(x['entry'])} → {fmt(x['exit'])} (Stufe {x['level']})\n"
               f"Gewinne gesamt: {len(state['closed'])} Trades, "
               f"{money(sum(c['pnl'] for c in state['closed']), True)}")
    save(GRID_FILE, state)
    log(f"Grid: {len(events)} Aktionen, Bargeld {state['balance']:.2f}, offene Stufen {len(state['open'])}")


# ===========================================================================
# 2) RÜCKKEHR ZUR MITTE
# ===========================================================================

def mr_default():
    return {"strategy": "meanrev", "start_balance": START_BALANCE, "balance": START_BALANCE,
            "risk_percent": MR_RISK_PERCENT, "created": iso(now_ms()), "markets": {},
            "open": [], "closed": []}


def indicators(c):
    """Bollinger 20/2 (Mitte, oben, unten), RSI 14 (Wilder) und ATR 14 für die letzte Kerze."""
    closes = [x["c"] for x in c]
    w = closes[-20:]
    mid = sum(w) / 20
    sd = (sum((v - mid) ** 2 for v in w) / 20) ** 0.5
    ag = al = None
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, l = max(d, 0), max(-d, 0)
        if ag is None:
            ag, al = g, l
        else:
            ag += (g - ag) / 14
            al += (l - al) / 14
    rsi = 50.0 if not al and not ag else 100.0 if not al else 100 - 100 / (1 + ag / al)
    trs = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"]))
           for i in range(len(c) - 14, len(c))]
    return {"mid": mid, "up": mid + 2 * sd, "lo": mid - 2 * sd, "rsi": rsi, "atr": sum(trs) / 14}


def mr_open(state, symbol, side, price, ind, at_ms):
    dist = MR_SL_ATR * ind["atr"]
    if dist <= 0:
        return None
    risk = state["balance"] * state["risk_percent"] / 100
    qty = min(risk / dist, state["balance"] * MR_MAX_LEVERAGE / price)
    notional = qty * price
    sl = price - dist if side == "BUY" else price + dist
    p = {"id": new_id(), "symbol": symbol, "side": side, "entry": price, "sl": sl, "tp": ind["mid"],
         "qty": qty, "notional": notional, "risk": qty * dist, "fee_open": fee(notional),
         "rsi": round(ind["rsi"], 2), "band": ind["lo"] if side == "BUY" else ind["up"],
         "timeframe": MR_INTERVAL, "category": "Rückkehr zur Mitte", "category_key": "MEANREV",
         "opened_at": iso(at_ms), "opened_ms": at_ms, "checked_until_ms": at_ms + 1}
    state["balance"] -= p["fee_open"]
    state["open"].append(p)
    return p


def mr_close(state, p, price, reason, at_ms):
    d = 1 if p["side"] == "BUY" else -1
    gross = (price - p["entry"]) * p["qty"] * d
    f = fee(price * p["qty"])
    state["balance"] += gross - f
    pnl = gross - f - p["fee_open"]
    c = {k: v for k, v in p.items() if k != "checked_until_ms"}
    c.update({"exit": price, "pnl": pnl, "reason": reason, "closed_at": iso(at_ms),
              "r_multiple": pnl / p["risk"] if p["risk"] else 0, "balance_after": state["balance"]})
    state["open"] = [x for x in state["open"] if x["id"] != p["id"]]
    state["closed"].append(c)
    return c


def mr_run():
    state = load(MR_FILE, mr_default)
    events = []

    # a) Offene Trades Minute für Minute auf SL / Ziel / Zeitlimit prüfen
    for p in list(state["open"]):
        try:
            candles = closed_candles(p["symbol"], "1m", p["checked_until_ms"])
        except Exception as e:
            log(f"MR {p['symbol']}: keine Kerzen ({e})")
            continue
        for k in candles:
            buy = p["side"] == "BUY"
            hit_sl = k["l"] <= p["sl"] if buy else k["h"] >= p["sl"]
            hit_tp = k["h"] >= p["tp"] if buy else k["l"] <= p["tp"]
            done = None
            if hit_sl:                                  # beides in einer Minute -> vorsichtig SL
                done = mr_close(state, p, p["sl"], "SL", k["ct"])
            elif hit_tp:
                done = mr_close(state, p, p["tp"], "TP", k["ct"])
            elif k["ct"] - p["opened_ms"] >= MR_MAX_CANDLES * MR_INTERVAL_MS:
                done = mr_close(state, p, k["c"], "ZEIT", k["ct"])
            if done:
                events.append(("close", done))
                break
            p["checked_until_ms"] = k["ct"] + 1

    # b) Neue Einstiege auf jeder abgeschlossenen 15-Minuten-Kerze
    for symbol in MR_MARKETS:
        try:
            c = last_closed_candles(symbol, MR_INTERVAL, 120)
        except Exception as e:
            log(f"MR {symbol}: keine 15m-Kerzen ({e})")
            continue
        if len(c) < 60:
            continue
        mk = state["markets"].setdefault(symbol, {"last_candle_ms": c[-1]["ct"]})
        new = [i for i in range(40, len(c)) if c[i]["ct"] > mk["last_candle_ms"]]
        for i in new:
            mk["last_candle_ms"] = c[i]["ct"]
            if any(x["symbol"] == symbol for x in state["open"]):
                continue                                  # pro Markt nur ein Trade gleichzeitig
            ind = indicators(c[:i + 1])
            close = c[i]["c"]
            side = None
            if close < ind["lo"] and ind["rsi"] < MR_RSI_LOW:
                side = "BUY"
            elif close > ind["up"] and ind["rsi"] > MR_RSI_HIGH:
                side = "SELL"
            if side:
                p = mr_open(state, symbol, side, close, ind, c[i]["ct"])
                if p:
                    events.append(("open", p))
                    # Kerzen seit dem Einstieg sofort nachprüfen (falls das Signal etwas zurückliegt)
                    if i < len(c) - 1:
                        log(f"MR {symbol}: Einstieg liegt {len(c) - 1 - i} Kerzen zurück")

    for kind, x in events:
        name = NAMES.get(x["symbol"], x["symbol"])
        if kind == "open":
            long = x["side"] == "BUY"
            why = (f"Kurs unter dem unteren Bollinger-Band und RSI {fmt(x['rsi'])} < {MR_RSI_LOW} = stark überverkauft"
                   if long else
                   f"Kurs über dem oberen Bollinger-Band und RSI {fmt(x['rsi'])} > {MR_RSI_HIGH} = stark überkauft")
            tg(f"🟣 <b>Mitte · Trade eröffnet</b> #{x['id']}\n"
               f"{'🟢 LONG' if long else '🔴 SHORT'} <b>{name}</b> · 15M\n\n"
               f"Einstieg: <b>{fmt(x['entry'])}</b>\n"
               f"Ziel (Mittellinie): {fmt(x['tp'])} · SL: {fmt(x['sl'])}\n"
               f"Größe: {money(x['notional'])} · Risiko: {money(x['risk'])}\n\n"
               f"💡 <b>Warum?</b> {html.escape(why)}. Erwartet wird die Rückkehr zur Mitte.")
        else:
            icon = {"TP": "✅", "SL": "❌", "ZEIT": "⏱"}[x["reason"]]
            label = {"TP": "Mitte erreicht", "SL": "Stop Loss", "ZEIT": "Zeitlimit"}[x["reason"]]
            tg(f"{icon} <b>Mitte · {label}</b> #{x['id']} – {name}\n"
               f"{fmt(x['entry'])} → {fmt(x['exit'])}\n"
               f"Ergebnis: <b>{money(x['pnl'], True)}</b> ({x['r_multiple']:+.2f} R)\n"
               f"Kontostand: <b>{money(state['balance'])}</b>")
    save(MR_FILE, state)
    log(f"Mitte: {len(events)} Aktionen, Konto {state['balance']:.2f}, offen {len(state['open'])}")


def main():
    for name, fn in (("Grid", grid_run), ("Rückkehr zur Mitte", mr_run)):
        try:
            fn()
        except Exception as e:                      # eine Strategie darf die andere nicht blockieren
            log(f"{name} fehlgeschlagen: {e}")


if __name__ == "__main__":
    main()
