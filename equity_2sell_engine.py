# ==============================================================================
# 2026 YTD (01-Jan-2026 to Today): FIXED vs DYNAMIC ADR14% vs DYNAMIC ATR14%
# Rules : SELL [00000100] (Sniper) | SELL [01000110] (High-Vol)
# ==============================================================================
import os, io, gzip, json, math, time, urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
from getpass import getpass
TOKEN = getpass("Paste your UPSTOX_ACCESS_TOKEN: ").strip()
HEADERS = {"Accept": "application/json", "Authorization": f"Bearer {TOKEN}"}

WARMUP_START = "2025-11-20"
START_DATE   = "2026-01-01"
END_DATE     = datetime.now(IST).strftime("%Y-%m-%d")

CAPITAL_PER_TRADE = 100000.0
CHG_PCT           = 0.0005
MIN_TURN_CR       = 5.0
SELL_RULES        = {"00000100", "01000110"}

# Fixed Baseline
FIXED_TP, FIXED_SL, FIXED_C2C, FIXED_TS, FIXED_TSTEP = 0.0300, -0.0150, 0.0120, 0.0200, 0.0050

print("1/3 Loading Nifty 500 symbols...")
nse_gz = requests.get("https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz", timeout=30).content
nse_data = json.loads(gzip.decompress(nse_gz))
sym_to_key = {
    r["trading_symbol"]: r["instrument_key"]
    for r in nse_data
    if r.get("segment") == "NSE_EQ" and r.get("instrument_type") == "EQ"
}
try:
    csv_txt = requests.get(
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
        headers={"User-Agent": "Mozilla/5.0"}, timeout=15
    ).text
    n500_syms = pd.read_csv(io.StringIO(csv_txt))["Symbol"].str.strip().tolist()
except Exception:
    n500_syms = list(sym_to_key.keys())[:500]
valid_pairs = [(s, sym_to_key[s]) for s in n500_syms if s in sym_to_key]
print(f"   Mapped {len(valid_pairs)} stocks.")

def build_chunks(s_str, e_str, days=25):
    cur = datetime.strptime(s_str, "%Y-%m-%d").date()
    end_d = datetime.strptime(e_str, "%Y-%m-%d").date()
    chunks = []
    while cur <= end_d:
        nxt = min(cur + timedelta(days=days), end_d)
        chunks.append((cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
        cur = nxt + timedelta(days=1)
    return chunks

CHUNKS = build_chunks(WARMUP_START, END_DATE, 25)

def fetch_chunk(enc, cs, ce):
    url = f"https://api.upstox.com/v3/historical-candle/{enc}/minutes/15/{ce}/{cs}"
    for attempt in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            if r.status_code == 200:
                return (r.json().get("data") or {}).get("candles") or []
            elif r.status_code == 429:
                time.sleep(2.0 * (attempt + 1))
        except Exception:
            time.sleep(1.0)
    return []

def simulate(grp, i0, entry, tp_pct, sl_pct, c2c_pct, trail_start, trail_step):
    peak_ret, trail_sl = -9.9, sl_pct
    exit_px = float(grp["close"].iloc[-1])
    for j in range(i0 + 1, len(grp)):
        px = float(grp["close"].iloc[j])
        ret = (entry - px) / entry  # SELL
        if ret > peak_ret:
            peak_ret = ret
        if peak_ret >= c2c_pct:
            trail_sl = max(trail_sl, 0.0)
        if peak_ret >= trail_start:
            steps = math.floor((peak_ret - trail_start) / trail_step)
            trail_sl = max(trail_sl, c2c_pct + steps * trail_step)
        if ret >= tp_pct:
            return round((ret - CHG_PCT) * CAPITAL_PER_TRADE, 2), "TP"
        if ret <= trail_sl:
            return round((ret - CHG_PCT) * CAPITAL_PER_TRADE, 2), ("TRAIL" if trail_sl > 0 else ("C2C" if trail_sl == 0 else "SL"))
        if grp["hhmm"].iloc[j] >= "15:15":
            return round((ret - CHG_PCT) * CAPITAL_PER_TRADE, 2), "EOD"
    return round(((entry - exit_px) / entry - CHG_PCT) * CAPITAL_PER_TRADE, 2), "EOD"

def scan_stock(symbol, key):
    enc = urllib.parse.quote(key, safe="")
    rows = []
    try:
        for cs, ce in CHUNKS:
            rows.extend(fetch_chunk(enc, cs, ce))
        if len(rows) < 220:
            return []
        cols = ["ts", "open", "high", "low", "close", "vol", "oi"][:len(rows[0])]
        df = pd.DataFrame(rows, columns=cols)
        df["ts"] = pd.to_datetime(df["ts"])
        df["ts"] = df["ts"].dt.tz_localize(IST) if df["ts"].dt.tz is None else df["ts"].dt.tz_convert(IST)
        df = df.drop_duplicates("ts").sort_values("ts").set_index("ts")
        for c in ["open", "high", "low", "close", "vol"]:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
        df["date"] = df.index.date
        df["hhmm"] = df.index.strftime("%H:%M")
        df = df[(df["hhmm"] >= "09:15") & (df["hhmm"] <= "15:15")].dropna(subset=["close"])
        if len(df) < 220:
            return []

        c, h, l, v = df["close"], df["high"], df["low"], df["vol"]
        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
        df["rsi"] = 100.0 - (100.0 / (1.0 + (gain / loss.replace(0, np.nan))))
        df["macd"] = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
        df["macd_sig"] = df["macd"].ewm(span=9, adjust=False).mean()
        df["vol_sma20"] = v.rolling(20).mean()
        df["ema200"] = c.ewm(span=200, adjust=False).mean()
        tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        df["atr_pct"] = (tr.rolling(14).mean() / c) * 100.0
        df["atr_sma"] = df["atr_pct"].rolling(20).mean()
        df["tp"] = (h + l + c) / 3.0
        df["vwap"] = (df["tp"] * v).groupby(df["date"]).cumsum() / v.groupby(df["date"]).cumsum().replace(0, np.nan)

        # Daily ADR14% and Daily True ATR14% (both shifted by 1 day -> ZERO lookahead)
        daily = df.groupby("date").agg(d_high=("high", "max"), d_low=("low", "min"), d_close=("close", "last"))
        daily["prev_close"] = daily["d_close"].shift(1)
        daily["pdh"] = daily["d_high"].shift(1)
        daily["rng_pct"] = ((daily["d_high"] - daily["d_low"]) / daily["d_close"].replace(0, np.nan)) * 100.0
        daily["adr14_pct"] = daily["rng_pct"].rolling(14).mean().shift(1)
        d_tr = pd.concat([
            daily["d_high"] - daily["d_low"],
            (daily["d_high"] - daily["prev_close"]).abs(),
            (daily["d_low"] - daily["prev_close"]).abs(),
        ], axis=1).max(axis=1)
        daily["atr14_pct"] = ((d_tr.rolling(14).mean() / daily["d_close"].replace(0, np.nan)) * 100.0).shift(1)

        out = []
        for d, grp in df.groupby("date"):
            d_str = str(d)
            if d_str < START_DATE or d_str > END_DATE or d not in daily.index:
                continue
            ds = daily.loc[d]
            prev_c = float(ds["prev_close"]) if pd.notna(ds["prev_close"]) else 0.0
            pdh    = float(ds["pdh"]) if pd.notna(ds["pdh"]) else 0.0
            adr14  = float(ds["adr14_pct"]) if pd.notna(ds["adr14_pct"]) else 0.0
            atr14  = float(ds["atr14_pct"]) if pd.notna(ds["atr14_pct"]) else 0.0
            if prev_c <= 0 or pdh <= 0 or adr14 <= 0 or atr14 <= 0:
                continue

            grp = grp.reset_index()
            idxs = np.where(grp["hhmm"].to_numpy() == "09:45")[0]
            if len(idxs) == 0:
                continue
            i0 = int(idxs[0])
            r0 = grp.iloc[i0]
            entry = float(r0["close"])
            hi_0945 = float(grp["high"].iloc[:i0+1].max())
            if entry <= 0 or float(r0["vol_sma20"]) <= 0:
                continue
            turn_cr = float((grp["close"].iloc[:i0+1] * grp["vol"].iloc[:i0+1]).sum()) / 1e7
            if turn_cr < MIN_TURN_CR:
                continue
            move_pct = abs(((entry - prev_c) / prev_c) * 100.0)
            if not (1.5 <= move_pct <= 4.5):
                continue

            b0 = 1 if entry > prev_c else 0
            b1 = 1 if (pd.notna(r0["vwap"]) and entry > float(r0["vwap"])) else 0
            b2 = 1 if entry > float(r0["ema200"]) else 0
            b3 = 1 if (pd.notna(r0["rsi"]) and float(r0["rsi"]) >= 60.0) else 0
            b4 = 1 if float(r0["macd"]) > float(r0["macd_sig"]) else 0
            b5 = 1 if float(r0["vol"] / r0["vol_sma20"]) >= 2.0 else 0
            b6 = 1 if (pd.notna(r0["atr_pct"]) and pd.notna(r0["atr_sma"]) and float(r0["atr_pct"]) > float(r0["atr_sma"])) else 0
            b7 = 1 if (hi_0945 >= pdh * 0.994 and entry <= pdh * 1.006) else 0
            mask = f"{b0}{b1}{b2}{b3}{b4}{b5}{b6}{b7}"
            if mask not in SELL_RULES:
                continue

            p_fix, r_fix = simulate(grp, i0, entry, FIXED_TP, FIXED_SL, FIXED_C2C, FIXED_TS, FIXED_TSTEP)

            ad = adr14 / 100.0
            a_tp = max(ad * 0.80, 0.010); a_sl = -max(ad * 0.40, 0.005)
            p_adr, r_adr = simulate(grp, i0, entry, a_tp, a_sl, a_tp*0.40, a_tp*0.67, max(a_tp*0.17, 0.002))

            at = atr14 / 100.0
            t_tp = max(at * 0.80, 0.010); t_sl = -max(at * 0.40, 0.005)
            p_atr, r_atr = simulate(grp, i0, entry, t_tp, t_sl, t_tp*0.40, t_tp*0.67, max(t_tp*0.17, 0.002))

            out.append({
                "Date": d_str, "Month": d_str[:7], "Symbol": symbol, "Mask": mask,
                "ADR14_%": round(adr14, 2), "ATR14_%": round(atr14, 2),
                "PnL_Fixed": p_fix, "Rsn_Fixed": r_fix,
                "PnL_ADR14": p_adr, "Rsn_ADR14": r_adr,
                "PnL_ATR14": p_atr, "Rsn_ATR14": r_atr,
            })
        return out
    except Exception:
        return []

print(f"2/3 Scanning 2026 YTD ({START_DATE} to {END_DATE})...")
records, done = [], 0
with ThreadPoolExecutor(max_workers=8) as ex:
    futs = [ex.submit(scan_stock, s, k) for s, k in valid_pairs]
    for fut in as_completed(futs):
        done += 1
        records.extend(fut.result())
        if done % 100 == 0 or done == len(valid_pairs):
            print(f"   Progress: {done}/{len(valid_pairs)} | Trades: {len(records)}")

df = pd.DataFrame(records).sort_values("Date").reset_index(drop=True)

def stats(col, lbl):
    s = df[col]
    w, l = s[s > 0].sum(), abs(s[s < 0].sum())
    eq = s.cumsum()
    return {
        "Mode": lbl, "Trades": len(s), "Win%": round((s > 0).mean()*100, 1),
        "Net_PnL": round(s.sum(), 2), "Max_DD": round((eq - eq.cummax()).min(), 2),
        "PF": round(w / l, 2) if l > 0 else 9.99,
    }

print("\n=== 2026 YTD: FIXED vs ADR14% vs DAILY ATR14% ===")
print(pd.DataFrame([
    stats("PnL_Fixed", "1) FIXED (+3.0% / -1.5%)"),
    stats("PnL_ADR14", "2) DYNAMIC ADR14% (0.8x/0.4x)"),
    stats("PnL_ATR14", "3) DYNAMIC ATR14% (0.8x/0.4x)"),
]).to_string(index=False))

print("\n=== 2026 MONTH-BY-MONTH ===")
m = df.groupby("Month").agg(
    Trades=("Date", "count"),
    Fixed=("PnL_Fixed", "sum"),
    ADR14=("PnL_ADR14", "sum"),
    ATR14=("PnL_ATR14", "sum"),
).round(2).reset_index()
print(m.to_string(index=False))
