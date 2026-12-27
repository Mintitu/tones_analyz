"""
Alerta zilnica S&P 500, in sedinte de bursa (nu in zile calendaristice), cu doua parti intr-un singur mesaj Telegram:

1) SCADERI MARI pe un ticker
   - "24h" = inchiderea de azi fata de inchiderea sedintei anterioare.
   - "48h" = inchiderea de azi fata de inchiderea de acum 2 sedinte.
   - "72h" = inchiderea de azi fata de inchiderea de acum 3 sedinte.
   Weekendul si sarbatorile nu sunt sedinte, deci luni "48h" = joi -> luni (vinerea e cuplata cu lunea).

2) OPORTUNITATI PENTRU SWING: companii profitabile care sunt supravandute dar cu intoarcere in sus
   - RSI(14) sub 30 (+ marcaj "divergenta" daca pretul a facut un minim mai jos, dar RSI un minim mai sus)
   - EMA15 > SMA15 (de cumparat)
   - EPS growth anul curent > EPS growth anul viitor (estimarile analistilor, de la Yahoo); regula se poate inversa cu EPS_RULE
   - Profit margin > 0

Trimite mesaj pe Telegram doar daca gaseste ceva.
"""
import html
import io
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

# Setari (se pot schimba din workflow, la env:)
DROP_24H = float(os.getenv("DROP_24H", "7"))        # scadere mai mare de 7% fata de sedinta anterioara
DROP_48H = float(os.getenv("DROP_48H", "14"))       # scadere mai mare de 14% fata de acum 2 sedinte
DROP_72H = float(os.getenv("DROP_72H", "21"))       # scadere mai mare de 21% fata de acum 3 sedinte
WATCH_24H = float(os.getenv("WATCH_24H", "5"))      # semnal suplimentar: scadere mai mare de 5% pe ultima sesiune
ONLY_PROFITABLE = os.getenv("ONLY_PROFITABLE", "1") == "1"   # scaderi: doar companii pe profit (net income > 0 sau P/E > 0)
FIND_OPPORTUNITIES = os.getenv("FIND_OPPORTUNITIES", "1") == "1"   # oportunitati swing (RSI < 30 + EPS + marja)
RSI_OVERSOLD = float(os.getenv("RSI_OVERSOLD", "30"))
# this_gt_next = EPS growth anul curent > anul viitor (cum ai scris); next_gt_this = invers (anul viitor > anul curent)
EPS_RULE = os.getenv("EPS_RULE", "this_gt_next").strip().lower()
SEND_IF_NONE = os.getenv("SEND_IF_NONE", "0") == "1"         # 1 = mesaj scurt si cand nu se gaseste nimic
MAX_INFO_CHECKS = 80                                          # scaderi: peste atatea alerte nu mai verific profitul
MAX_OPP_CHECKS = 60                                           # oportunitati: verific fundamentalele primelor N (cele mai supravandute)
OPP_MAX_LINES = 15                                            # maximum de oportunitati afisate in mesaj
ONLY_IF_SESSION_TODAY = os.getenv("ONLY_IF_SESSION_TODAY", "1") == "1"   # 0 = ruleaza oricand (test manual)
NOTIFY_ERRORS = os.getenv("NOTIFY_ERRORS", "1") == "1"                    # mesaj pe Telegram si la erori

# Acelasi fisier de pe GitHub, pe trei rute (daca prima e blocata/limitata din Actions, merge una din celelalte)
CSV_URLS = [
    "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv",
    "https://github.com/datasets/s-and-p-500-companies/raw/master/data/constituents.csv",
    "https://cdn.jsdelivr.net/gh/datasets/s-and-p-500-companies@master/data/constituents.csv",
]
DAYS_RO = ["Lun", "Mar", "Mie", "Joi", "Vin", "Sâm", "Dum"]
MESSAGE_LIMIT = 3900                                          # Telegram: 4096 de caractere per mesaj


def now_ny():
    return datetime.now(ZoneInfo("America/New_York"))


def send_telegram(text):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("Lipsesc TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=20,
        )
        ok = r.ok and r.json().get("ok", False)
        if not ok:
            print(f"Telegram a refuzat mesajul (HTTP {r.status_code}).")
        return ok
    except Exception:
        print("Eroare de conexiune cu Telegram.")   # fara detalii: URL-ul contine tokenul
        return False


def fail(message):
    print(f"EROARE: {message}")
    if NOTIFY_ERRORS:
        send_telegram(f"⚠️ <b>Verificare S&amp;P 500 eșuată</b>\n{html.escape(message)}")
    sys.exit(1)


def get_constituents():
    """Intoarce {ticker_yahoo: nume}, din fisierul CSV de pe GitHub (3 rute, cate 2 incercari)."""
    token = os.getenv("GITHUB_TOKEN", "").strip()
    reasons = []
    for url in CSV_URLS:
        host = url.split("/")[2]
        for attempt in range(2):
            try:
                headers = {"User-Agent": "sp500-drop-script"}
                if token and "github" in host and "jsdelivr" not in host:
                    headers["Authorization"] = f"Bearer {token}"     # limite mai mari pentru cereri autentificate
                r = requests.get(url, headers=headers, timeout=30)
                r.raise_for_status()
                df = pd.read_csv(io.StringIO(r.text))
                if {"Symbol", "Security"} <= set(df.columns) and len(df) > 400:
                    print(f"Lista S&P 500 preluata de la {host} ({len(df)} companii).")
                    return {str(sym).strip().replace(".", "-"): str(nm).strip()
                            for sym, nm in zip(df["Symbol"], df["Security"])}
                reasons.append(f"{host}: continut neasteptat")
                break
            except requests.HTTPError as e:
                reasons.append(f"{host}: HTTP {e.response.status_code}")
            except Exception as e:
                reasons.append(f"{host}: {e.__class__.__name__}")
            time.sleep(5)
    fail("nu am putut prelua lista S&P 500 de pe GitHub (" + "; ".join(dict.fromkeys(reasons))[:300] + ").")


def download(tickers, batch=100):
    """Descarca inchiderile (ajustate si brute) in loturi; intoarce doua DataFrame-uri (date x ticker).
    6 luni de istoric: suficient pentru RSI(14)."""
    adj_parts, raw_parts = [], []
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        data = None
        for attempt in range(2):
            try:
                data = yf.download(chunk, period="6mo", interval="1d", auto_adjust=False,
                                   progress=False, threads=True)
                if data is not None and not data.empty:
                    break
            except Exception:
                pass
            time.sleep(5)
        if data is None or data.empty:
            continue
        adj, raw = data["Adj Close"], data["Close"]
        if isinstance(adj, pd.Series):          # lot cu un singur ticker
            adj, raw = adj.to_frame(chunk[0]), raw.to_frame(chunk[0])
        adj_parts.append(adj)
        raw_parts.append(raw)
    if not adj_parts:
        fail("Yahoo Finance nu a returnat date.")
    adj = pd.concat(adj_parts, axis=1).dropna(how="all")
    raw = pd.concat(raw_parts, axis=1).reindex(adj.index)
    return adj, raw


def rsi_frame(adj, period=14):
    """RSI Wilder pentru toate tickerele (date x ticker)."""
    delta = adj.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rsi = 100 - 100 / (1 + gain / loss)
    return rsi.where(loss != 0, 100.0).where(gain.notna())


def bullish_divergence(price, rsi):
    """Pretul a facut un minim mai jos in ultimele 10 sedinte decat in cele 10 dinainte, dar RSI un minim mai sus."""
    p, r = price.dropna(), rsi.dropna()
    if len(p) < 25 or len(r) < 25:
        return False
    return bool(p.iloc[-10:].min() < p.iloc[-20:-10].min() and r.iloc[-10:].min() > r.iloc[-20:-10].min())


def num(v):
    try:
        f = float(v)
        return None if pd.isna(f) else f
    except (TypeError, ValueError):
        return None


_INFO = {}


def get_info(ticker):
    """info de la Yahoo, o singura data per ticker (None daca nu se poate)."""
    if ticker not in _INFO:
        try:
            _INFO[ticker] = yf.Ticker(ticker).info or {}
        except Exception:
            _INFO[ticker] = None
    return _INFO[ticker]


def is_profitable(ticker):
    """True / False dupa regula: profit net pozitiv SAU P/E pozitiv. None daca datele nu pot fi aflate."""
    info = get_info(ticker)
    if info is None:
        return None
    net_income = num(info.get("netIncomeToCommon", info.get("netIncome")))
    pe = num(info.get("trailingPE"))
    if net_income is None and pe is None:
        return None
    return bool((net_income is not None and net_income > 0) or (pe is not None and pe > 0))


def eps_growth(ticker):
    """(crestere EPS anul curent %, crestere EPS anul viitor %) din estimarile analistilor; (None, None) daca lipsesc."""
    try:
        obj = yf.Ticker(ticker)
        est = obj.earnings_estimate                       # linii: 0q, +1q, 0y, +1y; coloana 'growth' (fractie)
        if est is not None and not est.empty:
            g0, g1 = num(est.loc["0y", "growth"]), num(est.loc["+1y", "growth"])
            if g0 is not None and g1 is not None:
                return g0 * 100, g1 * 100
        ge = obj.growth_estimates                         # rezerva: coloana are numele tickerului
        if ge is not None and not ge.empty:
            col = ticker if ticker in ge.columns else ge.columns[0]
            g0, g1 = num(ge.loc["0y", col]), num(ge.loc["+1y", col])
            if g0 is not None and g1 is not None:
                return g0 * 100, g1 * 100
    except Exception:
        pass
    return None, None


def fmt_day(ts):
    return f"{DAYS_RO[ts.weekday()]} {ts.date()}"


def fit(header, lines, limit):
    """Header + cate linii incap in 'limit' caractere; restul e doar numarat."""
    text, shown = header, 0
    for line in lines:
        if len(text) + len(line) + 1 > limit:
            break
        text += "\n" + line
        shown += 1
    if shown < len(lines):
        text += f"\n… și încă {len(lines) - shown} (lista completă în logul rulării din GitHub Actions)."
    return text, shown


def main():
    names = get_constituents()
    tickers = list(names)
    print(f"Se analizeaza {len(tickers)} companii din S&P 500...")
    adj, raw = download(tickers)

    if len(adj) < 4:
        fail("mai putin de 4 sedinte in datele descarcate.")
    d0, d1, d2, d3 = adj.index[-1], adj.index[-2], adj.index[-3], adj.index[-4]

    if ONLY_IF_SESSION_TODAY:
        now = now_ny()
        if d0.date() != now.date():
            print(f"Nu a fost sedinta azi (ultima sedinta: {d0.date()}): weekend sau sarbatoare. Nu verific nimic.")
            return
        if (now.hour, now.minute) < (16, 15):
            print("Piata din SUA e inca deschisa; verificarea se face dupa inchidere. Nu verific nimic.")
            return

    p0, p1, p2, p3 = adj.loc[d0], adj.loc[d1], adj.loc[d2], adj.loc[d3]
    valid = p0.notna() & p1.notna() & p2.notna()
    coverage = valid.sum() / len(tickers)
    print(f"Date valide pentru {valid.sum()}/{len(tickers)} tickere ({coverage:.0%}).")
    if coverage < 0.9:
        fail(f"date incomplete: doar {valid.sum()} din {len(tickers)} tickere au preturi valide.")

    pct24 = (p0 / p1 - 1) * 100
    pct48 = (p0 / p2 - 1) * 100
    pct72 = (p0 / p3 - 1) * 100                                       # NaN daca nu exista pret acum 3 sedinte
    strong = valid & ((pct24 < -DROP_24H) | (pct48 < -DROP_48H) | (pct72 < -DROP_72H))      # semnal mare
    watch = valid & (pct24 < -WATCH_24H) & ~strong                    # semnal suplimentar (5% pe ultima sesiune)
    hit = strong | watch

    # ------------------------------------------------------------------ 1) scaderi mari
    order, excluded, unknown, filter_applied = [], [], set(), False
    if hit.any():
        worst = pd.concat([pct24[hit], pct48[hit], pct72[hit]], axis=1).min(axis=1)
        order = list(worst[strong[hit]].sort_values().index) + list(worst[watch[hit]].sort_values().index)
        if ONLY_PROFITABLE:
            if len(order) > MAX_INFO_CHECKS:
                print(f"{len(order)} alerte: prea multe pentru verificarea profitului; le afisez nefiltrate.")
            else:
                filter_applied = True
                kept = []
                for t in order:
                    prof = is_profitable(t)
                    if prof is False:
                        excluded.append(t)
                        continue
                    if prof is None:
                        unknown.add(t)
                    kept.append(t)
                order = kept
    if excluded:
        print("Excluse (fara profit): " + ", ".join(excluded))

    # ------------------------------------------------------------------ 2) oportunitati swing
    opps, opps_no_eps, opp_rejected = [], [], {"marja": [], "eps": []}
    funnel = ""
    if FIND_OPPORTUNITIES:
        rsi_all = rsi_frame(adj)
        rsi_last = rsi_all.iloc[-1]
        ema15 = adj.ewm(span=15, adjust=False).mean().iloc[-1]
        sma15 = adj.rolling(15).mean().iloc[-1]
        oversold = rsi_last[valid & (rsi_last < RSI_OVERSOLD)].sort_values()       # cele mai supravandute primele
        cand = oversold[(ema15 > sma15)[oversold.index]]                           # EMA15 > SMA15 = intoarcere in sus
        print(f"RSI(14) < {RSI_OVERSOLD:g}: {len(oversold)} companii; din care EMA15 > SMA15: {len(cand)}.")
        if len(cand) > MAX_OPP_CHECKS:
            print(f"Verific fundamentalele primelor {MAX_OPP_CHECKS} (cele mai supravandute).")
        for t in list(cand.index)[:MAX_OPP_CHECKS]:
            info = get_info(t) or {}
            margin = num(info.get("profitMargins"))
            if margin is None or margin <= 0:
                opp_rejected["marja"].append(t)                 # fara marja de profit pozitiva (sau necunoscuta)
                continue
            g0, g1 = eps_growth(t)
            if g0 is None or g1 is None:
                opps_no_eps.append(t)
                continue
            if not ((g0 > g1) if EPS_RULE == "this_gt_next" else (g1 > g0)):
                opp_rejected["eps"].append(t)
                continue
            opps.append({"t": t, "rsi": float(rsi_last[t]), "g0": g0, "g1": g1, "margin": margin,
                         "div": bullish_divergence(adj[t], rsi_all[t])})
        checked = min(len(cand), MAX_OPP_CHECKS)
        funnel = (f"RSI &lt; {RSI_OVERSOLD:g}: {len(oversold)} → EMA15 &gt; SMA15: {len(cand)} → "
                  f"marjă &gt; 0: {checked - len(opp_rejected['marja'])} → EPS ok: {len(opps)}")
        print(f"Oportunitati: {len(opps)}; fara estimari EPS: {len(opps_no_eps)}; "
              f"respinse - marja: {len(opp_rejected['marja'])}, EPS: {len(opp_rejected['eps'])}.")
    opp_set = {o["t"] for o in opps}

    if not order and not opps and not opps_no_eps:
        print("Nicio actiune nu a depasit pragurile." + ("" if SEND_IF_NONE else " Nu trimit nimic."))
        if SEND_IF_NONE and not send_telegram(
                f"✅ S&amp;P 500 ({fmt_day(d0)}): nicio scădere mare (24h &lt; -{WATCH_24H:g}%/-{DROP_24H:g}%, "
                f"48h &lt; -{DROP_48H:g}%, 72h &lt; -{DROP_72H:g}%) și nicio oportunitate swing."
                + (f"\nFiltre oportunități: {funnel}" if funnel else "")):
            fail("trimiterea mesajului pe Telegram a esuat.")
        return

    # ------------------------------------------------------------------ mesajul (un singur mesaj, doua sectiuni)
    opp_text = ""
    if opps or opps_no_eps:
        opp_lines = []
        for o in sorted(opps, key=lambda x: x["rsi"]):
            name = names[o["t"]] if len(names[o["t"]]) <= 22 else names[o["t"]][:21] + "…"
            opp_lines.append(f"🎯 <b>{html.escape(o['t'])}</b> {html.escape(name)} | ${raw.loc[d0, o['t']]:.2f} | "
                             f"RSI {o['rsi']:.0f} | EPS {o['g0']:+.0f}% → {o['g1']:+.0f}% | marjă {o['margin'] * 100:.0f}%"
                             f"{' | 📐 divergență' if o['div'] else ''}")
        eps_txt = "anul curent &gt; anul viitor" if EPS_RULE == "this_gt_next" else "anul viitor &gt; anul curent"
        opp_header = (f"🎯 <b>OPORTUNITĂȚI SWING</b> - {len(opps)} {'companie' if len(opps) == 1 else 'companii'}: "
                      f"RSI(14) &lt; {RSI_OVERSOLD:g}, EMA15 &gt; SMA15, marjă de profit &gt; 0, "
                      f"creștere EPS {eps_txt} (📐 = divergență bullish)")
        opp_text, _ = fit(opp_header, opp_lines[:OPP_MAX_LINES], MESSAGE_LIMIT - 300)
        if len(opp_lines) > OPP_MAX_LINES:
            opp_text += f"\n… și încă {len(opp_lines) - OPP_MAX_LINES}."
        if not opps:
            opp_text = opp_header.split(" - ")[0] + f" - nicio companie nu îndeplinește toate cele 3 criterii azi."
        if opps_no_eps:
            opp_text += (f"\n❔ RSI &lt; {RSI_OVERSOLD:g} și marjă &gt; 0, dar estimări EPS indisponibile: "
                         f"{', '.join(html.escape(t) for t in opps_no_eps[:12])}")

    drop_text = ""
    if order:
        n_strong = sum(1 for t in order if strong[t])
        n_watch = len(order) - n_strong
        drop_header = (f"📉 <b>ALERTĂ S&amp;P 500</b>{' (doar companii pe profit)' if filter_applied else ''} - "
                       f"{len(order)} acțiuni: 🔴 {n_strong} mari, 🟠 {n_watch} la peste {WATCH_24H:g}%\n"
                       f"Sesiune: {fmt_day(d0)}. 24h = față de {fmt_day(d1)}; 48h = față de {fmt_day(d2)}; "
                       f"72h = față de {fmt_day(d3)}.\n"
                       f"🔴 = 24h &lt; -{DROP_24H:g}%, 48h &lt; -{DROP_48H:g}% sau 72h &lt; -{DROP_72H:g}%; "
                       f"🟠 = 24h &lt; -{WATCH_24H:g}% "
                       f"(⚠️ = prag depășit)")
        if excluded:
            drop_header += (f"\n{len(excluded)} {'firmă' if len(excluded) == 1 else 'firme'} fără profit "
                            f"{'exclusă' if len(excluded) == 1 else 'excluse'}.")
        if ONLY_PROFITABLE and not filter_applied:
            drop_header += "\nFiltrul de profit nu s-a aplicat (prea multe alerte)."
        lines = []
        for t in order:
            w24 = "⚠️" if pct24[t] < -min(DROP_24H, WATCH_24H) else ""
            w48 = "⚠️" if pct48[t] < -DROP_48H else ""
            w72 = "⚠️" if pct72[t] < -DROP_72H else ""
            name = names[t] if len(names[t]) <= 22 else names[t][:21] + "…"
            dot = "🔴" if strong[t] else "🟠"
            unk = " ❔profit" if t in unknown else ""
            swing = " 🎯" if t in opp_set else ""
            lines.append(f"{dot} <b>{html.escape(t)}</b> {html.escape(name)} | ${raw.loc[d0, t]:.2f} | "
                         f"24h {pct24[t]:.1f}%{w24} | 48h {pct48[t]:.1f}%{w48} | 72h {pct72[t]:.1f}%{w72}{unk}{swing}")
        print("\n".join(lines))
        budget = MESSAGE_LIMIT - (len(opp_text) + 2 if opp_text else 0) - 120
        drop_text, shown = fit(drop_header, lines, budget)
        if unknown:
            drop_text += "\n❔profit = nu s-a putut verifica profitabilitatea (date indisponibile)."
        if opp_set & set(order):
            drop_text += "\n🎯 = apare și la oportunități swing."
        print(f"Scaderi: {shown} din {len(lines)} afisate in mesaj.")

    message = "\n\n".join(x for x in (drop_text, opp_text) if x)
    print(message)
    if not send_telegram(message):
        fail("alerta a fost găsită, dar trimiterea pe Telegram a eșuat.")
    print("Alerta trimisa pe Telegram: un singur mesaj.")


if __name__ == "__main__":
    main()
