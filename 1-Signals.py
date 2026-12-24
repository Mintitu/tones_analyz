"""
Swing pe portofoliul tau:
  - IESIRE : pozitii citite direct din Google Sheets (tab-ul XTB George, gid=763358405), cu fallback pe USD_*.xlsx.
  - INTRARE: scanare S&P 500 -> companii profitabile + Cash Return pozitiv + Divergenta Bullish RSI sub 30.

Pornire: python 1-Signals.py (MODE din env: scan | backtest | both)
"""
import glob
import html
import json
import os
import re
import sys
import time
from datetime import datetime
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output-signals"

# --- Setari (din workflow, la env:) -----------------------------------------------------------
MODE = os.getenv("MODE", "scan").strip().lower()          # scan | backtest | both
CONTEXT = os.getenv("BACKTEST_CONTEXT", "1") == "1"
EXTRA_TICKERS = [t.strip().upper() for t in os.getenv("EXTRA_TICKERS", "").split(",") if t.strip()]

# Conexiune Google Sheets (tab XTB George)
GSHEET_ID = os.getenv("GSHEET_ID", "1WpPmv7Szk4lmjYq9byvGS216KZTU58eHvMFXqffF2q8").strip()
GSHEET_GID = os.getenv("GSHEET_GID", "763358405").strip()
PORTFOLIO_FILE = os.getenv("PORTFOLIO_FILE", "").strip() or "USD_*.xlsx"

# Lista S&P 500 (CSV public GitHub - fara blocaje 403)
SP500_CSV_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv"

# Praguri tehnice INTRARE (Divergenta Bullish RSI < 30)
RSI_OVERSOLD = float(os.getenv("RSI_OVERSOLD", "30"))     # pragul RSI pentru divergenta
DIV_LOOKBACK = int(os.getenv("DIV_LOOKBACK", "35"))       # cate sedinte in urma cautam minimul anterior
DIV_MIN_GAP = int(os.getenv("DIV_MIN_GAP", "4"))          # distanta minima (sedinte) intre cele doua minime
MIN_CASH_RETURN_PCT = float(os.getenv("MIN_CASH_RETURN_PCT", "0.0"))  # > 0% FCF Yield / Cash Return
REQUIRE_REVERSAL_UP = os.getenv("REQUIRE_REVERSAL_UP", "0") == "1"    # 1 = cere si zi verde + RSI in urcare

# Praguri tehnice IESIRE (portofoliul tau)
RSI_PEAK = float(os.getenv("RSI_PEAK", "58"))
RSI_MIN_NOW = float(os.getenv("RSI_MIN_NOW", "40"))
MIN_POSITION_USD = float(os.getenv("MIN_POSITION_USD", "50"))

# Backtest / general
RSI_DIP = float(os.getenv("RSI_DIP", "42"))
RSI_MAX_NOW = float(os.getenv("RSI_MAX_NOW", "60"))
BACKTEST_YEARS = int(os.getenv("BACKTEST_YEARS", "5"))
MAX_HOLD = int(os.getenv("MAX_HOLD", "20"))
COST_PCT = float(os.getenv("COST_PCT", "0.1"))
HORIZONS = (5, 10, 20)

ONLY_IF_SESSION_TODAY = os.getenv("ONLY_IF_SESSION_TODAY", "1") == "1"
SEND_IF_NONE = os.getenv("SEND_IF_NONE", "0") == "1"
NOTIFY_ERRORS = os.getenv("NOTIFY_ERRORS", "1") == "1"


def now_ny():
    return datetime.now(ZoneInfo("America/New_York"))


def _creds():
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return token, chat


def send_telegram(text):
    token, chat = _creds()
    if not token or not chat:
        print("Lipsesc TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=20,
        )
        if not (r.ok and r.json().get("ok")):
            print(f"Telegram a refuzat mesajul (HTTP {r.status_code}).")
            return False
        return True
    except Exception:
        print("Eroare de conexiune cu Telegram.")
        return False


def fail(message):
    print(f"EROARE: {message}")
    if NOTIFY_ERRORS:
        send_telegram(f"⚠️ <b>Scanner swing eșuat</b>\n{html.escape(message)}")
    sys.exit(1)


# ============================================================================= portofoliu (Google Sheets -> fallback Excel)
def _parse_ro_number(val):
    """Converteste valori de tip '132,41$', '3.915$', '1.250,50' in float."""
    if pd.isna(val):
        return np.nan
    s = str(val).strip().replace("$", "").replace("€", "").replace(" ", "")
    if not s or s.lower() in ("nan", "none", "#n/a", "#div/0!", "seîncarcă..."):
        return np.nan
    # Format european: punct pentru mii, virgula pentru zecimale
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif "." in s:
        parts = s.split(".")
        # Ex: 3.915 -> 3915 (separator mii)
        if len(parts) == 2 and len(parts[1]) == 3:
            s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return np.nan


def load_positions_gsheet():
    """Citeste pozitiile din Google Sheets (tab XTB George) prin export CSV."""
    if not GSHEET_ID or not GSHEET_GID:
        return None
    url = f"https://docs.google.com/spreadsheets/d/{GSHEET_ID}/export?format=csv&gid={GSHEET_GID}"
    try:
        r = requests.get(url, timeout=20)
        if r.status_code != 200 or "text/html" in r.headers.get("Content-Type", ""):
            print(f"Google Sheets indisponibil sau privat (HTTP {r.status_code}).")
            return None
        df = pd.read_csv(StringIO(r.text))
        # Normalizare nume coloane (eliminam spatii/newline-uri din header)
        df.columns = [re.sub(r"\s+", " ", str(c)).strip() for c in df.columns]
        if not {"Ticker", "Nr. Act", "My Price"}.issubset(df.columns):
            print("Coloanele asteptate (Ticker, Nr. Act, My Price) nu au fost gasite in Google Sheets.")
            return None

        out = []
        for _, row in df.iterrows():
            ticker = str(row["Ticker"]).strip().upper()
            if not ticker or ticker in ("NAN", "TICKER"):
                continue
            shares = _parse_ro_number(row["Nr. Act"])
            avg_cost = _parse_ro_number(row["My Price"])
            if pd.isna(shares) or shares <= 0 or pd.isna(avg_cost) or avg_cost <= 0:
                continue
            sym = ticker.replace(".", "-")
            out.append({"symbol": sym, "shares": shares, "avg_cost": avg_cost})

        print(f"Google Sheets incarcat: {len(out)} pozitii active din XTB George.")
        return pd.DataFrame(out)
    except Exception as e:
        print(f"Eroare la citirea Google Sheets: {e}")
        return None


def yahoo_symbol(xtb_ticker):
    t = str(xtb_ticker).strip()
    if t.upper().endswith(".US"):
        return t[:-3].replace(".", "-").upper()
    return None


def load_positions_excel():
    valid = []
    for p in sorted(glob.glob(str(ROOT / PORTFOLIO_FILE))):
        try:
            raw = pd.read_excel(p, sheet_name="Open Positions", header=None)
            valid.append(p)
        except Exception:
            continue
    if not valid:
        return None
    path = valid[-1]
    print(f"Fallback Excel folosit: {Path(path).name}")
    raw = pd.read_excel(path, sheet_name="Open Positions", header=None)
    header = next((i for i, row in raw.iterrows() if "Ticker" in row.values and "Volume" in row.values), None)
    if header is None:
        return None
    df = pd.read_excel(path, sheet_name="Open Positions", header=header)
    df = df[df.Type.isna() & df.Ticker.notna()].copy()
    out = []
    for _, r in df.iterrows():
        sym = yahoo_symbol(r["Ticker"])
        if sym is not None:
            out.append({"symbol": sym, "shares": float(r["Volume"]), "avg_cost": float(r["Open price"])})
    return pd.DataFrame(out)


def load_positions():
    pos = load_positions_gsheet()
    if pos is not None and not pos.empty:
        return pos
    return load_positions_excel()


def get_sp500_tickers():
    try:
        df = pd.read_csv(SP500_CSV_URL)
        return df["Symbol"].astype(str).str.strip().str.replace(".", "-", regex=False).tolist()
    except Exception as e:
        print(f"Eroare la preluarea listei S&P 500: {e}")
        return []


# ============================================================================= indicatori
def compute_indicators_from_df(df):
    close, high, low, vol = df["Close"], df["High"], df["Low"], df["Volume"]
    ind = pd.DataFrame(index=df.index)
    ind["close"] = close
    ind["low"] = low
    ind["sma200"] = close.rolling(200).mean()

    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    ind["macd"] = macd
    ind["signal"] = macd.ewm(span=9, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rsi = (100 - 100 / (1 + gain / loss)).where(loss != 0, 100.0).where(gain.notna())
    ind["rsi"] = rsi
    ind["rsi_min5"] = rsi.rolling(5).min()
    ind["rsi_max5"] = rsi.rolling(5).max()

    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    ind["atr"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    return ind


def detect_bullish_rsi_divergence(ind, rsi_limit=RSI_OVERSOLD, lookback=DIV_LOOKBACK, min_gap=DIV_MIN_GAP):
    """
    Detecteaza divergenta bullish clasica pe RSI sub 30:
      - Minimul recent (ultimele 3 sedinte) are pretul MAI JOS decat un minim anterior din ultimele `lookback` sedinte.
      - RSI la minimul recent este MAI SUS decat RSI la minimul anterior.
      - Cel putin unul din cele doua puncte (sau RSI curent) este sub `rsi_limit` (30).
    """
    if len(ind) < lookback + 5:
        return None

    lows = ind["low"].to_numpy(dtype=float)
    closes = ind["close"].to_numpy(dtype=float)
    rsis = ind["rsi"].to_numpy(dtype=float)
    if np.isnan(rsis[-1]):
        return None

    # Minimul recent (in ultimele 3 sedinte, inclusiv azi)
    recent_slice = slice(-3, None)
    idx2 = len(ind) - 3 + int(np.nanargmin(lows[recent_slice]))
    p2 = lows[idx2]
    r2 = rsis[idx2]
    r_now = rsis[-1]

    # Trebuie sa fim in zona de supravanzare (RSI < 30 la minimul recent sau acum)
    if min(r2, r_now) >= rsi_limit:
        return None

    # Cautam un minim local anterior in fereastra [idx2 - lookback, idx2 - min_gap]
    start = max(1, idx2 - lookback)
    end = idx2 - min_gap
    if end <= start + 1:
        return None

    best = None
    for i in range(start, end):
        if np.isnan(lows[i]) or np.isnan(rsis[i]):
            continue
        # Minim local simplu (mai mic sau egal decat vecinii)
        if lows[i] <= lows[i - 1] and lows[i] <= lows[i + 1]:
            p1, r1 = lows[i], rsis[i]
            # Conditia de divergenta bullish: Lower Low la pret + Higher Low la RSI
            if p2 < p1 and r2 > r1 and r1 < rsi_limit + 5:
                if best is None or r2 - r1 > best["rsi_diff"]:
                    best = {
                        "idx1": i,
                        "idx2": idx2,
                        "p1": p1,
                        "p2": p2,
                        "r1": r1,
                        "r2": r2,
                        "rsi_diff": r2 - r1,
                    }

    if best is None:
        return None

    # Optional: confirmare de revenire (crestere dupa cadere)
    if REQUIRE_REVERSAL_UP:
        if not (closes[-1] > closes[-2] and rsis[-1] > rsis[-2]):
            return None

    return best


def check_fundamentals_profitable_cash_return(ticker):
    """Verifica profitabilitatea (Net Income > 0 / P/E > 0) si Cash Return % (FCF / Market Cap > MIN_CASH_RETURN_PCT)."""
    try:
        info = yf.Ticker(ticker).info
        net_income = info.get("netIncomeToCommon") or info.get("netIncome") or 0
        pe = info.get("trailingPE")
        is_profitable = (net_income and net_income > 0) or (pe is not None and pe > 0)
        if not is_profitable:
            return None

        fcf = info.get("freeCashflow")
        mcap = info.get("marketCap")
        cash_ret_pct = (fcf / mcap * 100) if (fcf and mcap and mcap > 0) else None
        if cash_ret_pct is None or cash_ret_pct < MIN_CASH_RETURN_PCT:
            return None

        return {
            "name": info.get("shortName", ticker)[:24],
            "cash_return_pct": cash_ret_pct,
            "pe": pe,
            "margin_pct": (info.get("profitMargins") * 100) if info.get("profitMargins") is not None else None,
        }
    except Exception:
        return None


def download_single(ticker, period="1y"):
    for _ in range(2):
        try:
            df = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
            if df is not None and not df.empty:
                return df.dropna(subset=["Close"])
        except Exception:
            pass
        time.sleep(2)
    return None


def exit_flags(ind):
    macd_down = (ind["macd"].shift(1) >= ind["signal"].shift(1)) & (ind["macd"] < ind["signal"])
    momentum = (macd_down & (ind["rsi_max5"] >= RSI_PEAK) & (ind["rsi"] > RSI_MIN_NOW)).fillna(False)
    broke = ((ind["close"] < ind["sma200"]) & (ind["close"].shift(1) >= ind["sma200"].shift(1))).fillna(False)
    return momentum, broke


def exit_reasons(r, momentum, broke):
    reasons = []
    if momentum:
        reasons.append(f"MACD în jos după RSI ridicat (max 5z: {r['rsi_max5']:.0f}, acum {r['rsi']:.0f})")
    if broke:
        reasons.append(f"închidere sub SMA200 (${r['sma200']:.2f})")
    return "; ".join(reasons)


def market_gate():
    df = download_single("SPY", "1mo")
    if df is None:
        fail("nu am putut verifica sesiunea de bursa (SPY indisponibil).")
    last_date = pd.Timestamp(df.index[-1]).date()
    now = now_ny()
    if last_date != now.date():
        print(f"Nu a fost sedinta azi (ultima sedinta: {last_date}). Nu scanez.")
        return False
    if (now.hour, now.minute) < (16, 15):
        print("Piata din SUA e inca deschisa; scanez dupa inchidere.")
        return False
    return True


def main_scan():
    if ONLY_IF_SESSION_TODAY and not market_gate():
        return

    # 1. Portofoliu din Google Sheets (semnale de IESIRE)
    positions = load_positions()
    holdings = {}
    if positions is not None and not positions.empty:
        holdings = {r.symbol: (r.shares, r.avg_cost) for r in positions.itertuples()}

    exits, held_at_loss, errors = [], [], []
    if holdings:
        print(f"Verific iesiri pentru {len(holdings)} pozitii din portofoliu...")
        for t, (shares, avg_cost) in holdings.items():
            try:
                df = download_single(t, "1y")
                if df is None or len(df) < 210:
                    continue
                ind = compute_indicators_from_df(df)
                last = ind.iloc[-1]
                momentum, broke = exit_flags(ind)
                if (momentum.iloc[-1] or broke.iloc[-1]) and shares * last["close"] >= MIN_POSITION_USD:
                    pl = (last["close"] / avg_cost - 1) * 100
                    why = exit_reasons(last, momentum.iloc[-1], broke.iloc[-1])
                    if pl > 0:
                        exits.append(
                            f"🔴 <b>{t}</b> — ${last['close']:.2f} | cost mediu ${avg_cost:.2f} | profit <b>{pl:+.1f}%</b>\n   • {why}"
                        )
                    else:
                        held_at_loss.append(f"⚪ <b>{t}</b> — P/L {pl:+.1f}% | {why}")
            except Exception:
                errors.append(t)

    # 2. Scanare S&P 500 pentru INTRARE (Profit + Cash Return + Divergenta Bullish RSI < 30)
    sp500 = get_sp500_tickers()
    print(f"Scanez {len(sp500)} companii S&P 500 pentru divergenta bullish RSI < {RSI_OVERSOLD:g}...")
    entries = []
    batch = 100
    for i in range(0, len(sp500), batch):
        chunk = sp500[i:i + batch]
        try:
            data = yf.download(chunk, period="6mo", interval="1d", auto_adjust=True, progress=False, threads=True)
            if data is None or data.empty:
                continue
        except Exception:
            continue

        for t in chunk:
            try:
                if isinstance(data.columns, pd.MultiIndex):
                    if t not in data["Close"].columns:
                        continue
                    sub = pd.DataFrame({
                        "Close": data["Close"][t],
                        "High": data["High"][t],
                        "Low": data["Low"][t],
                        "Volume": data["Volume"][t],
                    }).dropna(subset=["Close", "Low"])
                else:
                    sub = data[["Close", "High", "Low", "Volume"]].dropna(subset=["Close", "Low"])

                if len(sub) < 60:
                    continue
                ind = compute_indicators_from_df(sub)
                div = detect_bullish_rsi_divergence(ind)
                if div is None:
                    continue

                # Doar daca are divergenta RSI < 30 verificam fundamental (profit + cash return)
                fund = check_fundamentals_profitable_cash_return(t)
                if fund is None:
                    continue

                last = ind.iloc[-1]
                stop = last["close"] - 2 * last["atr"]
                pe_txt = f" | P/E {fund['pe']:.1f}" if fund["pe"] else ""
                entries.append(
                    f"🟢 <b>{t}</b> ({html.escape(fund['name'])}) — ${last['close']:.2f}\n"
                    f"   • Divergență RSI &lt; {RSI_OVERSOLD:g}: RSI {div['r1']:.1f} → <b>{div['r2']:.1f}</b> (acum {last['rsi']:.1f})\n"
                    f"   • Preț minim: ${div['p1']:.2f} → ${div['p2']:.2f} (lower low)\n"
                    f"   • Cash Return (FCF): <b>{fund['cash_return_pct']:.1f}%</b>{pe_txt}\n"
                    f"   • Stop orientativ (2×ATR): ${stop:.2f} ({(stop / last['close'] - 1) * 100:.1f}%)"
                )
            except Exception:
                continue

    if not (entries or exits or held_at_loss):
        print("Niciun semnal detectat azi.")
        if SEND_IF_NONE and not send_telegram("ℹ️ Scanare S&P 500 + Portofoliu finalizată: niciun semnal azi."):
            fail("trimiterea mesajului pe Telegram a eșuat.")
        return

    parts = []
    if entries:
        parts.append(
            f"📈 <b>Semnale INTRARE S&amp;P 500</b> (Profit + Cash Return &gt; {MIN_CASH_RETURN_PCT:g}% + Divergență RSI &lt; {RSI_OVERSOLD:g})\n\n"
            + "\n\n".join(entries)
        )
    if exits:
        parts.append("📉 <b>Semnale IEȘIRE Portofoliu</b> (poziții pe profit)\n\n" + "\n\n".join(exits))
    if held_at_loss:
        parts.append("⚪ <b>Ieșire tehnică, dar în pierdere</b> (nu vinzi la pierdere)\n\n" + "\n".join(held_at_loss))

    message = "\n\n".join(parts)
    if len(message) > 3900:
        message = message[:3900].rsplit("\n", 1)[0] + "\n… (lista continuă în log)"
    if errors:
        message += f"\n\n⚠️ Date indisponibile pentru: {', '.join(errors)}"
    print(message)
    if not send_telegram(message):
        fail("trimiterea pe Telegram a eșuat.")


if __name__ == "__main__":
    main_scan()
