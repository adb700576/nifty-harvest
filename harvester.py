import os
import math
import sqlite3
import datetime
import urllib.parse
import pytz
import requests
import pandas as pd

IST = pytz.timezone("Asia/Kolkata")
DB_PATH = os.getenv("VAULT_DB_PATH", "nifty_vault.db")
BASE_URL = "https://api.upstox.com"

ACCESS_TOKEN = ""
if os.path.exists("ACCESS_TOKEN.txt"):
    with open("ACCESS_TOKEN.txt", "r", encoding="utf-8") as f:
        ACCESS_TOKEN = f.read().strip()
if not ACCESS_TOKEN:
    ACCESS_TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()


def norm_cdf(x: float) -> float:
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def calculate_full_greeks(spot: float, strike: float, t_years: float, opt_price: float, opt_type: str = "CE", r: float = 0.07):
    """Computes IV, Delta, Gamma, Daily Theta, and Vega using Black-Scholes."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or opt_price <= 0.05:
        return 0.0, 0.0, 0.0, 0.0, 0.0

    low_vol, high_vol = 0.01, 3.0
    iv = 0.20
    sqrt_t = math.sqrt(t_years)

    for _ in range(25):
        mid_vol = (low_vol + high_vol) / 2.0
        d1 = (math.log(spot / strike) + (r + 0.5 * mid_vol ** 2) * t_years) / (mid_vol * sqrt_t)
        d2 = d1 - mid_vol * sqrt_t

        if opt_type == "CE":
            theo_p = spot * norm_cdf(d1) - strike * math.exp(-r * t_years) * norm_cdf(d2)
        else:
            theo_p = strike * math.exp(-r * t_years) * norm_cdf(-d2) - spot * norm_cdf(-d1)

        diff = theo_p - opt_price
        if abs(diff) < 0.05:
            iv = mid_vol
            break
        if diff > 0:
            high_vol = mid_vol
        else:
            low_vol = mid_vol
    else:
        iv = (low_vol + high_vol) / 2.0

    d1 = (math.log(spot / strike) + (r + 0.5 * iv ** 2) * t_years) / (iv * sqrt_t)
    d2 = d1 - iv * sqrt_t
    pdf_d1 = norm_pdf(d1)

    delta = norm_cdf(d1) if opt_type == "CE" else (norm_cdf(d1) - 1.0)
    gamma = pdf_d1 / (spot * iv * sqrt_t)
    vega = (spot * pdf_d1 * sqrt_t) / 100.0

    if opt_type == "CE":
        theta_ann = -(spot * pdf_d1 * iv) / (2.0 * sqrt_t) - r * strike * math.exp(-r * t_years) * norm_cdf(d2)
    else:
        theta_ann = -(spot * pdf_d1 * iv) / (2.0 * sqrt_t) + r * strike * math.exp(-r * t_years) * norm_cdf(-d2)
    theta_daily = theta_ann / 365.0

    return (
        round(float(iv), 4),
        round(float(delta), 4),
        round(float(gamma), 6),
        round(float(theta_daily), 4),
        round(float(vega), 4),
    )


def classify_buildup(price_chg: float, oi_chg: float) -> str:
    if oi_chg > 0 and price_chg > 0:
        return "Long Buildup"
    if oi_chg > 0 and price_chg < 0:
        return "Short Buildup"
    if oi_chg < 0 and price_chg > 0:
        return "Short Covering"
    if oi_chg < 0 and price_chg < 0:
        return "Long Unwinding"
    return "Neutral"


def is_clean_trading_minute(ts_str: str) -> bool:
    """Strictly keeps 09:20 to 15:10 IST; excludes pre-open (<09:20) and settlement (>=15:15)."""
    try:
        dt = pd.to_datetime(ts_str)
        if dt.tzinfo is not None:
            dt = dt.tz_convert(IST)
        hhmm = dt.strftime("%H:%M")
        return "09:20" <= hhmm <= "15:10"
    except Exception:
        return False


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS nifty_index_1m (
            timestamp TEXT PRIMARY KEY,
            date TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS nifty_options_1m (
            date TEXT,
            timestamp TEXT,
            symbol TEXT,
            strike REAL,
            option_type TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            oi REAL,
            price_change REAL,
            change_oi REAL,
            buildup TEXT,
            iv REAL,
            delta REAL,
            gamma REAL,
            theta REAL,
            vega REAL,
            PRIMARY KEY (timestamp, symbol)
        )
    """)

    # जुन्या टेबलमध्ये नवीन कॉलम्स नसल्यास सुरक्षितपणे जोडा
    existing_opt_cols = {row[1] for row in cur.execute("PRAGMA table_info(nifty_options_1m);").fetchall()}
    required_opt_cols = {
        "date": "TEXT",
        "price_change": "REAL",
        "change_oi": "REAL",
        "buildup": "TEXT",
        "iv": "REAL",
        "delta": "REAL",
        "gamma": "REAL",
        "theta": "REAL",
        "vega": "REAL",
    }
    for col_name, col_type in required_opt_cols.items():
        if col_name not in existing_opt_cols:
            cur.execute(f"ALTER TABLE nifty_options_1m ADD COLUMN {col_name} {col_type};")

    existing_idx_cols = {row[1] for row in cur.execute("PRAGMA table_info(nifty_index_1m);").fetchall()}
    if "date" not in existing_idx_cols:
        cur.execute("ALTER TABLE nifty_index_1m ADD COLUMN date TEXT;")

    conn.commit()
    conn.close()


def _fetch_1m_candles(instrument_key: str, target_date: str, headers: dict) -> list:
    encoded_key = urllib.parse.quote(str(instrument_key), safe="")
    urls = [
        f"{BASE_URL}/v3/historical-candle/{encoded_key}/minutes/1/{target_date}/{target_date}",
        f"{BASE_URL}/v2/historical-candle/{encoded_key}/1minute/{target_date}/{target_date}",
        f"{BASE_URL}/v2/historical-candle/{encoded_key}/1minute/{target_date}",
    ]
    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=15)
            if res.status_code == 200:
                candles = res.json().get("data", {}).get("candles", [])
                if candles:
                    return candles
        except Exception:
            continue
    return []


def get_nifty_spot_history(target_date: str):
    print(f"🌾 [Vault Harvester] {target_date} चा डेटा गोळा करण्याचे काम सुरू होत आहे...", flush=True)
    headers = {"Accept": "application/json"}
    if ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {ACCESS_TOKEN}"

    raw_candles = _fetch_1m_candles("NSE_INDEX|Nifty 50", target_date, headers)
    if not raw_candles:
        print(f"[-] {target_date} साठी NIFTY 50 स्पॉट कॅन्डल्स मिळाल्या नाहीत.", flush=True)
        return None, {}

    # कालक्रमानुसार लावा आणि फक्त 09:20 ते 15:10 IST ठेवा
    raw_candles = sorted(raw_candles, key=lambda x: str(x[0]))
    clean_candles = [c for c in raw_candles if is_clean_trading_minute(str(c[0]))]
    if not clean_candles:
        print(f"[-] {target_date} साठी 09:20-15:10 विंडोमध्ये कॅन्डल्स नाहीत.", flush=True)
        return None, {}

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    spot_map = {}

    for c in clean_candles:
        ts = str(c[0])
        cp = float(c[4])
        spot_map[ts] = cp
        cur.execute("""
            INSERT OR REPLACE INTO nifty_index_1m (timestamp, date, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (ts, target_date, float(c[1]), float(c[2]), float(c[3]), cp, float(c[5])))

    conn.commit()
    conn.close()

    spot_mid_or_close = float(clean_candles[-1][4])
    print(f"[+] [Harvester] {target_date} NIFTY 50 स्पॉट (09:20-15:10): {len(clean_candles)} कॅन्डल्स | Close: {spot_mid_or_close}", flush=True)
    return spot_mid_or_close, spot_map


def harvest_options_for_date(target_date: str, spot_price: float, spot_map: dict):
    contracts_url = "https://assets.upstox.com/market-quote/instruments/exchange/complete.csv.gz"
    print("[+] Options Instruments मास्टर डाऊनलोड होत आहे...", flush=True)
    try:
        df_inst = pd.read_csv(contracts_url, compression="gzip", low_memory=False)
    except Exception as e:
        print(f"[-] Instruments लोड करता आले नाहीत: {e}", flush=True)
        return

    df_inst.columns = [str(c).strip().lower() for c in df_inst.columns]
    sym_col = "tradingsymbol" if "tradingsymbol" in df_inst.columns else "trading_symbol"

    df_opt = df_inst[
        (df_inst["exchange"] == "NSE_FO")
        & (df_inst["name"] == "NIFTY")
        & (df_inst["instrument_type"] == "OPTIDX")
    ].copy()

    if df_opt.empty:
        print("[-] NIFTY ऑप्शन्स सापडले नाहीत.", flush=True)
        return

    df_opt["expiry"] = pd.to_datetime(df_opt["expiry"]).dt.strftime("%Y-%m-%d")
    valid_expiries = sorted([x for x in df_opt["expiry"].unique() if x >= target_date])
    if not valid_expiries:
        valid_expiries = sorted(df_opt["expiry"].unique(), reverse=True)

    active_expiry = valid_expiries[0]
    print(f"[+] [Expiry Selector] {target_date} साठी निवडलेली वैध एक्सपायरी: {active_expiry}", flush=True)

    exp_dt = datetime.datetime.strptime(active_expiry, "%Y-%m-%d")
    cur_dt = datetime.datetime.strptime(target_date, "%Y-%m-%d")
    days_to_exp = max((exp_dt - cur_dt).days, 0.5)
    t_years = days_to_exp / 365.0

    exp_strikes = sorted({float(s) for s in df_opt[df_opt["expiry"] == active_expiry]["strike"].dropna() if float(s) > 0})
    diffs = [round(exp_strikes[i + 1] - exp_strikes[i], 2) for i in range(len(exp_strikes) - 1) if (exp_strikes[i + 1] - exp_strikes[i]) > 0]
    strike_step = float(min(diffs)) if diffs else 50.0

    # दिवसाच्या लो ते हाय पर्यंतचे सर्व ±10 स्ट्राइक्स कव्हर करा
    day_min_sp = min(spot_map.values()) if spot_map else spot_price
    day_max_sp = max(spot_map.values()) if spot_map else spot_price
    low_atm = round(day_min_sp / strike_step) * strike_step
    high_atm = round(day_max_sp / strike_step) * strike_step
    strikes_to_track = sorted({
        s for base in (low_atm, high_atm)
        for s in [base + (i * strike_step) for i in range(-10, 11)]
    })
    print(f"[+] [Harvester] ट्रॅक करायचे स्ट्राइक्स (±10 Strikes, Step {strike_step}): {len(strikes_to_track)} strikes", flush=True)

    df_target = df_opt[
        (df_opt["expiry"] == active_expiry)
        & (df_opt["strike"].isin(strikes_to_track))
    ].copy()

    headers = {"Accept": "application/json"}
    if ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {ACCESS_TOKEN}"

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    total_opt_candles = 0

    for _, row in df_target.iterrows():
        raw_key = row["instrument_key"]
        sym = row.get(sym_col, row.get("symbol", str(raw_key)))
        strike = float(row["strike"])
        opt_type = str(row["option_type"]).upper()

        c_list = _fetch_1m_candles(raw_key, target_date, headers)
        if not c_list:
            continue

        # कालक्रमानुसार लावून 09:20-15:10 फिल्टर लावा आणि minute-by-minute price_change / change_oi / buildup काढा
        c_list = sorted(c_list, key=lambda x: str(x[0]))
        clean_c_list = [c for c in c_list if is_clean_trading_minute(str(c[0]))]

        prev_close = None
        prev_oi = None

        for c in clean_c_list:
            ts = str(c[0])
            opt_open = float(c[1])
            opt_high = float(c[2])
            opt_low = float(c[3])
            opt_close = float(c[4])
            opt_vol = float(c[5])
            opt_oi = float(c[6]) if len(c) > 6 else 0.0

            px_chg = round(opt_close - prev_close, 2) if prev_close is not None else round(opt_close - opt_open, 2)
            oi_chg = round(opt_oi - prev_oi, 2) if prev_oi is not None else 0.0
            buildup = classify_buildup(px_chg, oi_chg)

            prev_close = opt_close
            prev_oi = opt_oi

            spot_at_ts = spot_map.get(ts, spot_price)
            iv, delta, gamma, theta, vega = calculate_full_greeks(spot_at_ts, strike, t_years, opt_close, opt_type)

            cur.execute("""
                INSERT OR REPLACE INTO nifty_options_1m
                (date, timestamp, symbol, strike, option_type, open, high, low, close, volume, oi,
                 price_change, change_oi, buildup, iv, delta, gamma, theta, vega)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                target_date, ts, sym, strike, opt_type,
                opt_open, opt_high, opt_low, opt_close, opt_vol, opt_oi,
                px_chg, oi_chg, buildup, iv, delta, gamma, theta, vega,
            ))
            total_opt_candles += 1

    conn.commit()
    cur.execute("SELECT COUNT(*) FROM nifty_index_1m")
    spot_count = cur.fetchone()[0]
    conn.close()

    print(f"✅ [{target_date}] व्हॉल्टमध्ये एकूण {total_opt_candles} स्वच्छ ऑप्शन रेकॉर्ड्स (09:20-15:10) सेव्ह झाले (Total Spot rows: {spot_count}).", flush=True)


def get_target_dates_to_harvest() -> list:
    custom_dates = os.getenv("HARVEST_DATES", "").strip()
    if custom_dates:
        return [d.strip() for d in custom_dates.split(",") if d.strip()]

    now_ist = datetime.datetime.now(IST)
    dates = []
    probe = now_ist
    # चालू ट्रेडिंग दिवस आणि मागील ट्रेडिंग दिवस (जेणेकरून कालचा व आजचा दोन्ही डेटा सिंक राहतील)
    while len(dates) < 2:
        if probe.weekday() < 5:
            dates.append(probe.strftime("%Y-%m-%d"))
        probe -= datetime.timedelta(days=1)
    return sorted(dates)


if __name__ == "__main__":
    init_db()
    for t_date in get_target_dates_to_harvest():
        spot, spot_map = get_nifty_spot_history(t_date)
        if spot:
            harvest_options_for_date(t_date, spot, spot_map)
