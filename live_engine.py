import os
import io
import csv
import sys
import gzip
import json
import time
import signal
import threading
import logging
import requests
import pandas as pd
import numpy as np
from collections import deque
from datetime import datetime, timedelta, timezone

try:
    import upstox_client
    HAS_UPSTOX_SDK = True
except ImportError:
    HAS_UPSTOX_SDK = False

try:
    import gspread
    HAS_GSPREAD = True
except ImportError:
    HAS_GSPREAD = False

try:
    from microstructure_engine import LiveMicrostructureEngine
    HAS_MICRO_ENGINE = True
except ImportError:
    HAS_MICRO_ENGINE = False

try:
    from liveindicator_trading import LiveIndicatorTradingEngine
    HAS_LIVE_INTEL = True
except ImportError:
    HAS_LIVE_INTEL = False

# ==============================================================================
# 1. CONFIGURATION, VERSION TRACKING & GOOGLE SHEETS SYNC (STRICT 1-LOT MODE)
# ==============================================================================
IST = timezone(timedelta(hours=5, minutes=30))

ENGINE_VERSION = "V5.8_V3KING_OI_RETEST"
GIT_COMMIT_SHA = os.getenv("GITHUB_SHA", "LOCAL")[:7]
CODE_BUILD_TAG = f"{ENGINE_VERSION} ({GIT_COMMIT_SHA})"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("V3_KING_1LOT_ENGINE")

UPSTOX_ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GSHEET_WEBHOOK_URL = os.getenv("GSHEET_WEBHOOK_URL", "").strip()
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
GSHEET_ID = os.getenv("GSHEET_ID", "17NC91VerU4oDJK2b78shPE3KML0P-VVR8sj7v4iu0AU").strip()
PAPER_MODE = os.getenv("PAPER_MODE", "true").strip().lower() == "true"

# Strict 1-Lot Execution & No Monetary Risk Cap (Free-Hand)
STRICT_LOTS = 1
ENABLE_CIRCUIT_BREAKERS = os.getenv("ENABLE_CIRCUIT_BREAKERS", "false").strip().lower() == "true"
MAX_SL_PER_SYMBOL_PER_DAY = 1
DAILY_PORTFOLIO_LOSS_CAP = -3500.0

_GSHEET_LOCK = threading.Lock()
_GSHEET_BOOK = None

# Session & Prime Time Slots (IST) - Index Prime (09:15-10:30 & 13:00-15:00) & MCX (09:00-23:00)
SESSION_MAX_RUNTIME_SEC = 20700
INDEX_WINDOWS = (("09:15", "10:30"), ("13:00", "15:00"))
INDEX_EXIT_TIME = "15:15"

MCX_WINDOWS = (("09:00", "23:00"),)
MCX_EXIT_TIME = "23:15"

REENTRY_COOLDOWN_SEC = 60       # Natural re-entry cooldown on fresh valid setups
WHIPSAW_MAX_VWAP_FLIPS = 3      # >= 3 VWAP crosses in lookback window = Chop
WHIPSAW_MIN_VWAP_SLOPE = 0.0006 # Minimum 0.06% VWAP slope over 6 bars to avoid flat chop
DASHBOARD_PULSE_SEC = 10.0

# Strategy 1 (Index Options - 5m Equal-Weight Spot VWAP): Cross ARM -> Rejection -> Breakout
ENTRY_BUFFER_PCT = 0.0003            # 0.03% buffer for Spot Entry & SL
MARU_MAX_ARM_BARS = 24               # 24 x 5m bars (120 mins max lifetime for fresh VWAP cross ARM)
MARU_RRR_TARGET = 2.00               # Initial 1:2 Target on Spot (expands up to 1:3.5R on Turbo Fuel)
TURBO_RRR_TARGET = 3.50              # Hard Max Target Cap when Fuel Score >= 70%
OPTION_PROFIT_LOCK_PCT = 0.65        # Hard safety lock if option rallies +65%
ENTRY_GRACE_SEC = 180                # 3-minute full 1.0R structural breathing room for Index Options

# Strategy 2 (MCX Mini Futures - 15m): Strict VWAP Cross ARM -> Rejection -> Breakout + 1H Sentiment
MCX_MAX_ARM_BARS = 12

DEFAULT_ATM_DELTA = 0.50
MIN_OPTION_PREMIUM = 25.0

JOURNAL_FILE = "live_journal/trade_journal.csv"
ACTIVE_STATE_FILE = "live_journal/active_positions.json"
DASHBOARD_STATE_FILE = "live_journal/dashboard_state_classic.json"
LOCK_FILE = "live_journal/engine.lock"

JOURNAL_FIELDNAMES = [
    "trade_no", "date", "entry_time", "exit_time", "symbol", "contract", "side",
    "qty", "pnl_units", "entry_price", "exit_price", "peak_price", "max_r",
    "points", "sl", "target", "exit_reason",
    "gross_pnl", "brokerage", "taxes_other", "charges", "pnl", "day_pnl", "setup",
    "code_version",
]

LEGACY_24_FIELDNAMES = JOURNAL_FIELDNAMES[:-1]

LEGACY_22_FIELDNAMES = [
    "trade_no", "date", "entry_time", "exit_time", "symbol", "contract", "side",
    "qty", "pnl_units", "entry_price", "exit_price",
    "points", "sl", "target", "exit_reason",
    "gross_pnl", "brokerage", "taxes_other", "charges", "pnl", "day_pnl", "setup",
]

INDICES = {
    "NIFTY":      {"type": "INDEX_OPT", "tf_mins": 5,  "spot_key": "NSE_INDEX|Nifty 50",          "default_delta": DEFAULT_ATM_DELTA},
    "BANKNIFTY":  {"type": "INDEX_OPT", "tf_mins": 5,  "spot_key": "NSE_INDEX|Nifty Bank",        "default_delta": DEFAULT_ATM_DELTA},
    "FINNIFTY":   {"type": "INDEX_OPT", "tf_mins": 5,  "spot_key": "NSE_INDEX|Nifty Fin Service", "default_delta": DEFAULT_ATM_DELTA},
    "MIDCPNIFTY": {"type": "INDEX_OPT", "tf_mins": 5,  "spot_key": "NSE_INDEX|NIFTY MID SELECT",  "default_delta": DEFAULT_ATM_DELTA},
    "SENSEX":     {"type": "INDEX_OPT", "tf_mins": 5,  "spot_key": "BSE_INDEX|SENSEX",            "default_delta": DEFAULT_ATM_DELTA},
    "CRUDEOIL":   {"type": "MCX_FUT",   "tf_mins": 15},
    "NATURALGAS": {"type": "MCX_FUT",   "tf_mins": 15},
    "GOLD":       {"type": "MCX_FUT",   "tf_mins": 15},
    "SILVER":     {"type": "MCX_FUT",   "tf_mins": 15},
    "COPPER":     {"type": "MCX_FUT",   "tf_mins": 15},
}

MCX_MINI_SYMBOLS = {
    "CRUDEOIL":   "CRUDEOILM",
    "NATURALGAS": "NATGASMINI",
    "GOLD":       "GOLDM",
    "SILVER":     "SILVERM",
    "COPPER":     "COPPER",
}

_MCX_BOD_CACHE = None


def round_to_tick(price: float, tick_size: float) -> float:
    ts = tick_size if tick_size and tick_size > 0 else 0.05
    decimals = max(0, len(f"{ts:.10f}".rstrip("0").split(".")[1])) if "." in f"{ts:.10f}".rstrip("0") else 0
    return round(round(price / ts) * ts, decimals)


def calc_pct_buffer(price: float, tick_size: float = 0.05) -> float:
    raw_buf = abs(float(price)) * ENTRY_BUFFER_PCT
    return max(round_to_tick(raw_buf, tick_size), tick_size * 2)


def _safe_float(val, default: float = 0.0) -> float:
    try:
        if val is None or str(val).strip() == "":
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def _safe_int(val, default: int = 0) -> int:
    try:
        if val is None or str(val).strip() == "":
            return default
        return int(float(val))
    except (ValueError, TypeError):
        return default


def is_scheduled_handover_window(now_ist: datetime) -> bool:
    hhmm = now_ist.strftime("%H:%M")
    return ("14:35" <= hhmm <= "15:05") or ("16:35" <= hhmm <= "17:05") or ("20:25" <= hhmm <= "20:50")


def is_overnight_dead_hours(now_ist: datetime) -> bool:
    hhmm = now_ist.strftime("%H:%M")
    return hhmm >= "23:36" or hhmm < "08:30"


def ms_to_ist_hhmm(epoch_ms) -> str:
    try:
        val = int(epoch_ms)
        if val <= 0:
            return ""
        dt = datetime.fromtimestamp(val / 1000.0, tz=timezone.utc).astimezone(IST)
        return dt.strftime("%H:%M")
    except Exception:
        return ""


def map_setup_to_strategy(setup_str: str) -> str:
    s = str(setup_str or "").upper()
    if "15M_MCX" in s:
        return "15M_MCX_VWAP"
    return "5M_VWAP_MARU"


def inspect_special_session_schedule(now_ist: datetime) -> dict:
    d_str = now_ist.strftime("%Y-%m-%d")
    info = {
        "is_holiday": False,
        "description": "",
        "nse_open": True,
        "nse_start": INDEX_WINDOWS[0][0],
        "nse_end": INDEX_WINDOWS[-1][1],
        "nse_exit": INDEX_EXIT_TIME,
        "mcx_open": True,
        "mcx_start": MCX_WINDOWS[0][0],
        "mcx_end": MCX_WINDOWS[-1][1],
        "mcx_exit": MCX_EXIT_TIME,
        "is_muhurat": False,
    }

    try:
        res = requests.get(
            f"https://api.upstox.com/v2/market/holidays/{d_str}",
            headers=upstox_headers(),
            timeout=8,
        ).json()
        data = res.get("data", [])
        if isinstance(data, list) and data:
            item = data[0]
            info["is_holiday"] = True
            info["description"] = str(item.get("description", "EXCHANGE HOLIDAY")).strip()
            closed_ex = {str(x).upper() for x in item.get("closed_exchanges", [])}
            open_ex = item.get("open_exchanges", [])

            if "NSE" in closed_ex or "NFO" in closed_ex:
                info["nse_open"] = False
            if "MCX" in closed_ex:
                info["mcx_open"] = False

            for o in open_ex:
                if not isinstance(o, dict):
                    continue
                ex = str(o.get("exchange", "")).upper()
                st_hhmm = ms_to_ist_hhmm(o.get("start_time"))
                en_hhmm = ms_to_ist_hhmm(o.get("end_time"))

                if ex in ("NSE", "NFO"):
                    info["nse_open"] = True
                    if st_hhmm and en_hhmm:
                        info["nse_start"] = st_hhmm
                        en_dt = datetime.strptime(f"{d_str} {en_hhmm}", "%Y-%m-%d %H:%M")
                        info["nse_end"] = (en_dt - timedelta(minutes=8)).strftime("%H:%M")
                        info["nse_exit"] = (en_dt - timedelta(minutes=3)).strftime("%H:%M")
                        if st_hhmm >= "16:00":
                            info["is_muhurat"] = True
                elif ex == "MCX":
                    info["mcx_open"] = True
                    if st_hhmm and en_hhmm:
                        info["mcx_start"] = st_hhmm
                        en_dt = datetime.strptime(f"{d_str} {en_hhmm}", "%Y-%m-%d %H:%M")
                        info["mcx_end"] = (en_dt - timedelta(minutes=15)).strftime("%H:%M")
                        info["mcx_exit"] = (en_dt - timedelta(minutes=10)).strftime("%H:%M")
                        if st_hhmm >= "16:30" and "MUHURAT" in info["description"].upper():
                            info["is_muhurat"] = True
    except Exception as e:
        log.warning(f"Holiday/Muhurat schedule check warning: {e}")

    if info["is_holiday"] and not info["mcx_open"]:
        mcx_live = check_live_exchange_status("MCX")
        if mcx_live in ("NORMAL_OPEN", "OPEN", "PRE_OPEN"):
            info["mcx_open"] = True
            info["mcx_start"] = MCX_WINDOWS[0][0]

    return info


# ==============================================================================
# ROBUST MULTI-FORMAT GOOGLE SHEETS + LOCAL JOURNAL SYNC (WITH CODE_VERSION)
# ==============================================================================
def _normalize_date_str(val) -> str:
    s = str(val or "").strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-" and "T" not in s:
        return s[:10]
    try:
        dt = pd.to_datetime(s, dayfirst=True, errors="coerce")
        if pd.notna(dt):
            if dt.tzinfo is not None:
                dt = dt.tz_convert(IST)
            return dt.strftime("%Y-%m-%d")
    except Exception:
        pass
    return s[:10]


def _normalize_time_str(val) -> str:
    s = str(val or "").strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return ""
    if "T" in s or "GMT" in s or len(s) > 10:
        try:
            dt = pd.to_datetime(s, errors="coerce")
            if pd.notna(dt):
                if dt.tzinfo is not None:
                    dt = dt.tz_convert(IST)
                return dt.strftime("%H:%M:%S")
        except Exception:
            pass
    if ":" in s:
        parts = s.split(":")
        hh = parts[0].strip().zfill(2)
        mm = (parts[1].strip() if len(parts) > 1 else "00").zfill(2)
        ss = (parts[2].strip() if len(parts) > 2 else "00").zfill(2)
        return f"{hh}:{mm}:{ss}"[:8]
    return s[:8]


def _read_journal_rows_safely(filepath: str) -> list:
    if not os.path.isfile(filepath):
        return []
    out = []
    try:
        with open(filepath, mode="r", encoding="utf-8") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if not header:
                return []
            for raw_row in reader:
                if not raw_row or len(raw_row) < 15:
                    continue
                if len(raw_row) == 22:
                    r = dict(zip(LEGACY_22_FIELDNAMES, raw_row))
                    r["peak_price"] = max(_safe_float(r.get("entry_price")), _safe_float(r.get("exit_price")))
                    r["max_r"] = 0.0
                    r["code_version"] = "LEGACY_V2"
                elif len(raw_row) == 24:
                    r = dict(zip(LEGACY_24_FIELDNAMES, raw_row))
                    r["code_version"] = "LEGACY_V3"
                else:
                    r = {
                        JOURNAL_FIELDNAMES[i]: (raw_row[i] if i < len(raw_row) else "")
                        for i in range(len(JOURNAL_FIELDNAMES))
                    }
                out.append(r)
    except Exception as e:
        log.warning(f"Journal CSV read warning: {e}")
    return out


def _get_gsheet_book():
    global _GSHEET_BOOK
    if not HAS_GSPREAD or not GSHEET_ID:
        return None
    if _GSHEET_BOOK is not None:
        return _GSHEET_BOOK
    try:
        if GOOGLE_CREDENTIALS_JSON:
            creds_dict = json.loads(GOOGLE_CREDENTIALS_JSON)
            gc = gspread.service_account_from_dict(creds_dict)
        elif os.path.isfile("service_account.json"):
            gc = gspread.service_account(filename="service_account.json")
        else:
            return None
        _GSHEET_BOOK = gc.open_by_key(GSHEET_ID)
        return _GSHEET_BOOK
    except Exception as e:
        log.warning(f"[GSHEET AUTH] Connection warning: {e}")
        _GSHEET_BOOK = None
        return None


def _get_trades_worksheet():
    book = _get_gsheet_book()
    if book is None:
        return None
    ws = book.sheet1
    first_row = ws.row_values(1)
    if not first_row:
        ws.append_row(JOURNAL_FIELDNAMES, value_input_option="USER_ENTERED")
    elif "code_version" not in [h.strip() for h in first_row]:
        try:
            ws.update_cell(1, len(first_row) + 1, "code_version")
        except Exception:
            pass
    return ws


def _get_active_worksheet():
    book = _get_gsheet_book()
    if book is None:
        return None
    try:
        return book.worksheet("ActivePositions")
    except gspread.WorksheetNotFound:
        return book.add_worksheet(title="ActivePositions", rows=5, cols=5)


def push_trade_to_google_sheet(trade_row: dict, action: str = "LOG_TRADE"):
    global _GSHEET_BOOK
    with _GSHEET_LOCK:
        for attempt in range(2):
            try:
                ws = _get_trades_worksheet()
                if ws is None:
                    break
                if action == "LOG_TRADE":
                    row_vals = [trade_row.get(k, "") for k in JOURNAL_FIELDNAMES]
                    ws.append_row(row_vals, value_input_option="USER_ENTERED")
                    log.info(
                        f"[GSHEET] Synced Trade #{trade_row['trade_no']} ({trade_row['setup']}) "
                        f"[{trade_row.get('code_version', CODE_BUILD_TAG)}] to BOT_TRADES."
                    )
                    return
                elif action == "UPDATE_PEAK":
                    values = ws.get_all_values()
                    if len(values) > 1:
                        t_date = _normalize_date_str(trade_row.get("date"))
                        t_sym = str(trade_row.get("symbol", "")).strip().upper()
                        t_etime = _normalize_time_str(trade_row.get("entry_time"))[:5]
                        t_contract = str(trade_row.get("contract", "")).strip()
                        peak_col = JOURNAL_FIELDNAMES.index("peak_price") + 1
                        maxr_col = JOURNAL_FIELDNAMES.index("max_r") + 1
                        for r_idx in range(len(values) - 1, 0, -1):
                            rv = values[r_idx]
                            if len(rv) < 6:
                                continue
                            if (
                                _normalize_date_str(rv[1]) == t_date
                                and str(rv[4]).strip().upper() == t_sym
                                and _normalize_time_str(rv[2])[:5] == t_etime
                                and str(rv[5]).strip() == t_contract
                            ):
                                ws.update_cell(r_idx + 1, peak_col, round(_safe_float(trade_row.get("peak_price")), 2))
                                ws.update_cell(r_idx + 1, maxr_col, round(_safe_float(trade_row.get("max_r")), 2))
                                break
                    return
            except Exception as e:
                _GSHEET_BOOK = None
                if attempt == 0:
                    time.sleep(1.0)
                else:
                    log.warning(f"[GSHEET] Sync warning ({action}): {e}")


def sync_active_positions_to_google_sheet(positions_dict: dict):
    global _GSHEET_BOOK
    with _GSHEET_LOCK:
        try:
            ws = _get_active_worksheet()
            if ws is None:
                return
            payload_str = json.dumps(positions_dict)
            ts_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
            ws.update(range_name="A1:C1", values=[[payload_str, ts_str, CODE_BUILD_TAG]])
        except Exception as e:
            _GSHEET_BOOK = None
            log.warning(f"[GSHEET ACTIVE] Sync warning: {e}")


def fetch_active_positions_from_google_sheet() -> dict:
    global _GSHEET_BOOK
    with _GSHEET_LOCK:
        try:
            ws = _get_active_worksheet()
            if ws is None:
                return {}
            val = ws.acell("A1").value
            if val and val.strip():
                data = json.loads(val)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            _GSHEET_BOOK = None
            log.warning(f"[GSHEET ACTIVE] Restore warning: {e}")
    return {}


def update_journal_peak_in_csv(date_str: str, symbol: str, entry_time: str, contract: str, new_peak: float, new_max_r: float):
    if not os.path.isfile(JOURNAL_FILE):
        return
    try:
        rows = _read_journal_rows_safely(JOURNAL_FILE)
        updated = False
        for r in rows:
            if (
                _normalize_date_str(r.get("date")) == date_str
                and str(r.get("symbol", "")).strip().upper() == symbol
                and _normalize_time_str(r.get("entry_time"))[:5] == _normalize_time_str(entry_time)[:5]
                and str(r.get("contract", "")).strip() == str(contract).strip()
            ):
                r["peak_price"] = round(new_peak, 2)
                r["max_r"] = round(new_max_r, 2)
                updated = True
        if updated:
            with open(JOURNAL_FILE, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDNAMES)
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: r.get(k, "") for k in JOURNAL_FIELDNAMES})
    except Exception as e:
        log.warning(f"Journal peak update error: {e}")


def restore_journal_from_google_sheet():
    global _GSHEET_BOOK
    sheet_trades = []
    with _GSHEET_LOCK:
        for attempt in range(3):
            try:
                ws = _get_trades_worksheet()
                if ws is None:
                    log.info("[GSHEET RESTORE] Google Sheets credentials not configured.")
                    return
                all_vals = ws.get_all_values()
                if len(all_vals) <= 1:
                    log.info("[GSHEET RESTORE] No trade rows in BOT_TRADES sheet yet.")
                    return
                headers = [h.strip() for h in all_vals[0]]
                for rv in all_vals[1:]:
                    if not any(str(c).strip() for c in rv):
                        continue
                    row_dict = {headers[i]: (rv[i] if i < len(rv) else "") for i in range(len(headers))}
                    sheet_trades.append(row_dict)
                break
            except Exception as e:
                _GSHEET_BOOK = None
                if attempt < 2:
                    time.sleep(1.5)
                else:
                    log.warning(f"[GSHEET RESTORE] Read warning after retries: {e}")
                    return

    try:
        os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
        existing_rows = []
        seen_keys = set()

        for r in _read_journal_rows_safely(JOURNAL_FILE):
            d_str = _normalize_date_str(r.get("date"))
            sym = str(r.get("symbol", "")).strip().upper()
            e_time = _normalize_time_str(r.get("entry_time"))
            contract = str(r.get("contract", "")).strip()
            key = (d_str, sym, e_time[:5], contract)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            r["date"] = d_str
            r["entry_time"] = e_time
            r["exit_time"] = _normalize_time_str(r.get("exit_time"))
            if not r.get("code_version"):
                r["code_version"] = "LEGACY"
            existing_rows.append(r)

        added_count = 0
        for st in sheet_trades:
            d_str = _normalize_date_str(st.get("date"))
            if not d_str:
                continue
            t_no = _safe_int(st.get("trade_no"), 0)
            sym = str(st.get("symbol", "")).strip().upper()
            contract = str(st.get("contract", "")).strip()
            e_time = _normalize_time_str(st.get("entry_time"))
            x_time = _normalize_time_str(st.get("exit_time"))
            key = (d_str, sym, e_time[:5], contract)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            qty_v = _safe_int(st.get("qty"), 0)
            units_v = _safe_int(st.get("pnl_units"), qty_v)
            ep_v = _safe_float(st.get("entry_price"), 0.0)
            xp_v = _safe_float(st.get("exit_price"), 0.0)
            clean_row = {
                "trade_no": t_no, "date": d_str, "entry_time": e_time, "exit_time": x_time,
                "symbol": sym, "contract": contract,
                "side": str(st.get("side", "")).strip(), "qty": qty_v, "pnl_units": units_v,
                "entry_price": ep_v, "exit_price": xp_v,
                "peak_price": _safe_float(st.get("peak_price"), max(ep_v, xp_v)),
                "max_r": _safe_float(st.get("max_r"), 0.0),
                "points": _safe_float(st.get("points"), 0.0),
                "sl": _safe_float(st.get("sl"), 0.0), "target": _safe_float(st.get("target"), 0.0),
                "exit_reason": str(st.get("exit_reason", "")).strip(),
                "gross_pnl": _safe_float(st.get("gross_pnl"), 0.0),
                "brokerage": _safe_float(st.get("brokerage"), 0.0),
                "taxes_other": _safe_float(st.get("taxes_other"), 0.0),
                "charges": _safe_float(st.get("charges"), 0.0),
                "pnl": _safe_float(st.get("pnl"), 0.0),
                "day_pnl": _safe_float(st.get("day_pnl"), 0.0),
                "setup": str(st.get("setup", "")).strip(),
                "code_version": str(st.get("code_version", "")).strip() or "LEGACY",
            }
            existing_rows.append(clean_row)
            added_count += 1

        if added_count > 0 or existing_rows:
            existing_rows.sort(key=lambda r: (_normalize_date_str(r.get("date")), _normalize_time_str(r.get("entry_time")), _safe_int(r.get("trade_no"), 0)))
            with open(JOURNAL_FILE, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDNAMES)
                writer.writeheader()
                for r in existing_rows:
                    writer.writerow({k: r.get(k, "") for k in JOURNAL_FIELDNAMES})
            log.info(f"[GSHEET RESTORE] Synced {len(existing_rows)} total trade(s) ({added_count} newly restored from BOT_TRADES) into {JOURNAL_FILE}.")
    except Exception as e:
        log.warning(f"[GSHEET RESTORE] Sync warning: {e}")


# ==============================================================================
# 2. CLASSIC SINGLE PINNED TELEGRAM DASHBOARD
# ==============================================================================
def notify(msg: str, silent: bool = False):
    clean_lines = [line.strip() for line in msg.splitlines() if line.strip()]
    log.info(f"[MIRROR] {' | '.join(clean_lines)}")

    if is_overnight_dead_hours(datetime.now(IST)) or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_notification": silent}
    for attempt in range(2):
        try:
            requests.post(url, json=payload, timeout=10)
            return
        except Exception as e:
            if attempt == 0:
                time.sleep(0.8)
            else:
                log.warning(f"Telegram send error after retry: {e}")


def load_saved_dashboard_id():
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    if os.path.isfile(DASHBOARD_STATE_FILE):
        try:
            with open(DASHBOARD_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("date") == today_str and st.get("message_id"):
                return int(st["message_id"])
        except Exception:
            pass
    return None


def save_dashboard_id(msg_id: int):
    if not msg_id:
        return
    os.makedirs("live_journal", exist_ok=True)
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    try:
        with open(DASHBOARD_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today_str, "message_id": int(msg_id)}, f)
    except Exception:
        pass


def _safe_telegram_html(text: str, max_len: int = 3950) -> str:
    if len(text) <= max_len:
        return text
    lines = text.splitlines()
    out = []
    curr_len = 0
    for ln in lines:
        if curr_len + len(ln) + 1 > max_len - 50:
            out.append("\n<i>... (see full list in CSV / Google Sheet) ...</i>")
            break
        out.append(ln)
        curr_len += len(ln) + 1
    return "\n".join(out)


def upsert_telegram_dashboard(text: str, message_id: int = None) -> int:
    if is_overnight_dead_hours(datetime.now(IST)) or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return message_id

    safe_text = _safe_telegram_html(text)

    if message_id:
        edit_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageText"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "message_id": message_id, "text": safe_text, "parse_mode": "HTML"}
        try:
            resp = requests.post(edit_url, json=payload, timeout=10).json()
            desc = str(resp.get("description", "")).lower()
            if resp.get("ok") or "message is not modified" in desc:
                return message_id
        except Exception:
            return message_id

    send_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": safe_text, "parse_mode": "HTML", "disable_notification": True}
    try:
        resp = requests.post(send_url, json=payload, timeout=10).json()
        if resp.get("ok"):
            new_id = resp["result"]["message_id"]
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/pinChatMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "message_id": new_id, "disable_notification": True},
                timeout=6,
            )
            return new_id
    except Exception as e:
        log.warning(f"Dashboard send error: {e}")
    return message_id


def upstox_headers():
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {UPSTOX_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


def check_live_exchange_status(exchange: str = "NSE") -> str:
    try:
        res = requests.get(
            f"https://api.upstox.com/v2/market/status/{exchange}",
            headers=upstox_headers(),
            timeout=8,
        ).json()
        return str(res.get("data", {}).get("status", "")).upper()
    except Exception:
        return ""


def fetch_exact_trade_charges(instrument_key: str, buy_price: float, sell_price: float, qty: int, seg_type: str) -> dict:
    is_mcx = seg_type == "MCX_FUT"

    if buy_price > 0 and sell_price > 0 and qty > 0:
        if HAS_UPSTOX_SDK:
            try:
                cfg = upstox_client.Configuration()
                cfg.access_token = UPSTOX_ACCESS_TOKEN
                charge_api = upstox_client.ChargeApi(upstox_client.ApiClient(cfg))
                buy_resp = charge_api.get_brokerage(instrument_key, int(qty), "I", "BUY", round(float(buy_price), 2), "2.0")
                sell_resp = charge_api.get_brokerage(instrument_key, int(qty), "I", "SELL", round(float(sell_price), 2), "2.0")
                b_brk = float(buy_resp.data.charges.brokerage or 0.0)
                s_brk = float(sell_resp.data.charges.brokerage or 0.0)
                b_tot = float(buy_resp.data.charges.total or 0.0)
                s_tot = float(sell_resp.data.charges.total or 0.0)
                if (b_tot + s_tot) > 0:
                    tot = round(b_tot + s_tot, 2)
                    brk = round(b_brk + s_brk, 2)
                    return {"brokerage": brk, "taxes_other": round(tot - brk, 2), "total": tot}
            except Exception:
                pass

        url = "https://api.upstox.com/v2/charges/brokerage"
        tot_sum, brk_sum, api_ok = 0.0, 0.0, True
        for tx_type, price in (("BUY", buy_price), ("SELL", sell_price)):
            params = {
                "instrument_token": instrument_key,
                "quantity": int(qty),
                "product": "I",
                "transaction_type": tx_type,
                "price": round(float(price), 2),
            }
            try:
                res = requests.get(url, headers=upstox_headers(), params=params, timeout=8).json()
                if res.get("status") == "success":
                    ch_obj = res.get("data", {}).get("charges", {})
                    tot_sum += float(ch_obj.get("total", 0.0))
                    brk_sum += float(ch_obj.get("brokerage", 0.0))
                else:
                    api_ok = False
                    break
            except Exception:
                api_ok = False
                break

        if api_ok and tot_sum > 0:
            tot = round(tot_sum, 2)
            brk = round(brk_sum, 2)
            return {"brokerage": brk, "taxes_other": round(tot - brk, 2), "total": tot}

    buy_val = buy_price * qty
    sell_val = sell_price * qty
    turnover = buy_val + sell_val

    if is_mcx:
        brokerage = 40.0
        stt_ctt = sell_val * 0.0001
        txn_charges = turnover * 0.000021
        stamp_duty = buy_val * 0.00002
    else:
        brokerage = 40.0
        stt_ctt = sell_val * 0.000625
        txn_charges = turnover * 0.0005
        stamp_duty = buy_val * 0.00003

    sebi_charges = turnover * 0.000001
    gst = (brokerage + txn_charges + sebi_charges) * 0.18
    taxes_other = round(stt_ctt + txn_charges + stamp_duty + sebi_charges + gst, 2)
    return {"brokerage": brokerage, "taxes_other": taxes_other, "total": round(brokerage + taxes_other, 2)}


def record_trade_journal(row: dict):
    os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
    existing_rows = _read_journal_rows_safely(JOURNAL_FILE)
    existing_rows.append(row)
    try:
        with open(JOURNAL_FILE, mode="w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDNAMES)
            writer.writeheader()
            for r in existing_rows:
                writer.writerow({k: r.get(k, "") for k in JOURNAL_FIELDNAMES})
        log.info(
            f"[JOURNAL] Saved #{row['trade_no']} [{row['setup']} | {row.get('code_version', CODE_BUILD_TAG)}]: "
            f"{row['contract']} Peak ₹{row['peak_price']:.2f} (1:{row['max_r']:.1f}R) | Net PnL ₹{row['pnl']:+.2f}"
        )
    except Exception as e:
        log.error(f"Journal write error: {e}")

    push_trade_to_google_sheet(row, action="LOG_TRADE")


# ==============================================================================
# 3. UPSTOX API HELPERS (MCX MINI MASTER + FUTURES + OPTIONS)
# ==============================================================================
def load_upstox_mcx_master() -> list:
    global _MCX_BOD_CACHE
    if _MCX_BOD_CACHE is not None:
        return _MCX_BOD_CACHE
    url = "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200:
            with gzip.GzipFile(fileobj=io.BytesIO(resp.content)) as gz:
                raw_list = json.loads(gz.read().decode("utf-8"))
            _MCX_BOD_CACHE = [
                item for item in raw_list
                if str(item.get("segment", "")).upper() == "MCX_FO"
                and str(item.get("instrument_type", "")).upper() == "FUT"
            ]
            return _MCX_BOD_CACHE
    except Exception as e:
        log.warning(f"[MCX BOD MASTER] Fallback to Search API ({e})")
    _MCX_BOD_CACHE = []
    return _MCX_BOD_CACHE


def _norm_contract_expiry(exp_val) -> str:
    if isinstance(exp_val, (int, float)) and exp_val > 100000:
        return datetime.fromtimestamp(exp_val / 1000.0, tz=timezone.utc).astimezone(IST).strftime("%Y-%m-%d")
    return str(exp_val or "9999-12-31")[:10]


def get_active_future_contract(idx: str) -> dict:
    is_mcx = INDICES[idx]["type"] == "MCX_FUT"
    target_sym = MCX_MINI_SYMBOLS.get(idx, idx) if is_mcx else idx
    today_date = datetime.now(IST).date()
    safe_min_expiry = (today_date + timedelta(days=3)).strftime("%Y-%m-%d")

    all_candidates = []
    if is_mcx:
        for item in load_upstox_mcx_master():
            name_u = str(item.get("name", "")).upper()
            tsym_u = str(item.get("trading_symbol", "")).upper()
            asset_u = str(item.get("asset_symbol", "")).upper()
            if asset_u == target_sym or name_u == target_sym or tsym_u.startswith(f"{target_sym} FUT") or tsym_u.startswith(f"{target_sym}2"):
                all_candidates.append(item)

    if not all_candidates:
        exchange = "BSE" if idx == "SENSEX" else ("MCX" if is_mcx else "NSE")
        url = "https://api.upstox.com/v2/instruments/search"
        for expiry_kw in ("current_month", "next_month"):
            try:
                params = {
                    "query": target_sym,
                    "exchanges": exchange,
                    "segments": "FUT",
                    "expiry": expiry_kw,
                    "page_number": 1,
                    "records": 30,
                }
                items = requests.get(url, headers=upstox_headers(), params=params, timeout=10).json().get("data", [])
                for it in items:
                    if str(it.get("instrument_type", "")).upper() != "FUT":
                        continue
                    tsym_u = str(it.get("trading_symbol", "")).upper()
                    asset_u = str(it.get("asset_symbol", "")).upper()
                    if asset_u == target_sym or tsym_u.startswith(f"{target_sym} FUT") or tsym_u.startswith(f"{target_sym}2"):
                        all_candidates.append(it)
            except Exception as e:
                log.warning(f"[{idx}] Instrument search error ({expiry_kw}): {e}")

    if not all_candidates:
        return {}

    dedup = {}
    for c in all_candidates:
        ik = str(c.get("instrument_key", ""))
        if ik:
            dedup[ik] = c

    sorted_cands = sorted(dedup.values(), key=lambda x: _norm_contract_expiry(x.get("expiry")))
    liquid_cands = [c for c in sorted_cands if _norm_contract_expiry(c.get("expiry")) >= safe_min_expiry]
    top = liquid_cands[0] if liquid_cands else sorted_cands[0]

    raw_lot = int(top.get("lot_size", 1) or 1)
    min_lot = int(top.get("minimum_lot", 1) or 1)
    order_lot_size = raw_lot if raw_lot > 1 else (min_lot if min_lot > 1 else 1)

    quote_unit = str(top.get("price_quote_unit", "")).upper()
    tsym_top = str(top.get("trading_symbol", "")).upper()
    quote_denom = 1
    if "10 GRM" in quote_unit or "10GM" in quote_unit or "10 G" in quote_unit or (tsym_top.startswith("GOLDM") and order_lot_size == 100):
        quote_denom = 10
    elif "100 GRM" in quote_unit or "100GM" in quote_unit:
        quote_denom = 100
    pnl_per_lot_pt = max(1, order_lot_size // quote_denom)

    raw_tick = float(top.get("tick_size", 0.05) or 0.05)
    tick_size = round(raw_tick / 100.0, 4) if raw_tick >= 5.0 else raw_tick

    return {
        "instrument_key": str(top.get("instrument_key", "")),
        "lot_size": order_lot_size,
        "pnl_multiplier": pnl_per_lot_pt,
        "minimum_lot": min_lot,
        "freeze_quantity": int(top.get("freeze_quantity", 10000) or 10000),
        "tick_size": tick_size if tick_size > 0 else 0.05,
        "trading_symbol": str(top.get("trading_symbol", target_sym)),
        "expiry": _norm_contract_expiry(top.get("expiry")),
    }


def get_dynamic_option_specs(spot_key: str) -> dict:
    try:
        contracts = requests.get(
            "https://api.upstox.com/v2/option/contract",
            headers=upstox_headers(),
            params={"instrument_key": spot_key},
            timeout=10,
        ).json().get("data", [])
        if not contracts:
            return {"expiries": [], "lot_size": 1, "freeze_quantity": 1800, "tick_size": 0.05, "step": 50}

        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        expiries = sorted({c.get("expiry") for c in contracts if c.get("expiry") and c.get("expiry") >= today_str})
        target_exp = expiries[1] if (expiries and expiries[0] == today_str and len(expiries) > 1) else (expiries[0] if expiries else contracts[0].get("expiry"))
        exp_contracts = [c for c in contracts if c.get("expiry") == target_exp] or contracts

        sample = exp_contracts[0]
        lot_size = int(sample.get("lot_size", 1))
        freeze_qty = int(sample.get("freeze_quantity", lot_size * 24))
        raw_tick = float(sample.get("tick_size", 0.05))
        tick_size = round(raw_tick / 100.0, 4) if raw_tick >= 5.0 else raw_tick

        strikes = sorted({float(c.get("strike_price", 0)) for c in exp_contracts if float(c.get("strike_price", 0)) > 0})
        diffs = [round(strikes[i + 1] - strikes[i], 2) for i in range(len(strikes) - 1) if (strikes[i + 1] - strikes[i]) > 0]
        step = int(min(diffs)) if diffs else 50
        return {
            "expiries": expiries,
            "lot_size": lot_size,
            "freeze_quantity": freeze_qty,
            "tick_size": tick_size if tick_size > 0 else 0.05,
            "step": max(step, 1),
        }
    except Exception:
        return {"expiries": [], "lot_size": 1, "freeze_quantity": 1800, "tick_size": 0.05, "step": 50}


def fetch_intraday_candles(instrument_key: str, interval_min: int = 1) -> pd.DataFrame:
    if not instrument_key:
        return pd.DataFrame()
    encoded_key = requests.utils.quote(instrument_key, safe="")
    url = f"https://api.upstox.com/v3/historical-candle/intraday/{encoded_key}/minutes/{int(interval_min)}"
    try:
        candles = requests.get(url, headers=upstox_headers(), timeout=10).json().get("data", {}).get("candles", [])
        if not candles:
            return pd.DataFrame()
        df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df.sort_values("timestamp").reset_index(drop=True)
        for col in ["open", "high", "low", "close", "volume", "oi"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        return df
    except Exception:
        return pd.DataFrame()


def fetch_historical_warmup_candles(instrument_key: str, interval_min: int = 15, days_back: int = 4) -> pd.DataFrame:
    if not instrument_key:
        return pd.DataFrame()
    now_ist = datetime.now(IST)
    end_d = now_ist.strftime("%Y-%m-%d")
    start_d = (now_ist - timedelta(days=days_back)).strftime("%Y-%m-%d")
    encoded_key = requests.utils.quote(instrument_key, safe="")
    url = f"https://api.upstox.com/v3/historical-candle/{encoded_key}/minutes/{int(interval_min)}/{end_d}/{start_d}"
    try:
        candles = requests.get(url, headers=upstox_headers(), timeout=12).json().get("data", {}).get("candles", [])
        if not candles:
            return pd.DataFrame()
        df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df.sort_values("timestamp").reset_index(drop=True)
        for col in ["open", "high", "low", "close", "volume", "oi"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        return df
    except Exception:
        return pd.DataFrame()


def fetch_ltp_quote(instrument_keys: list) -> dict:
    if not instrument_keys:
        return {}
    normalized = {}
    for i in range(0, len(instrument_keys), 100):
        chunk = instrument_keys[i:i + 100]
        try:
            raw_data = requests.get(
                "https://api.upstox.com/v2/market-quote/quotes",
                headers=upstox_headers(),
                params={"instrument_key": ",".join(chunk)},
                timeout=10,
            ).json().get("data", {})
            for k, v in raw_data.items():
                normalized[k] = v
                normalized[k.replace(":", "|")] = v
                if v.get("instrument_token"):
                    normalized[v["instrument_token"]] = v
        except Exception:
            pass
    return normalized


def fetch_option_chain(spot_key: str, expiry_date: str) -> list:
    if not spot_key or not expiry_date:
        return []
    try:
        return requests.get(
            "https://api.upstox.com/v2/option/chain",
            headers=upstox_headers(),
            params={"instrument_key": spot_key, "expiry_date": expiry_date},
            timeout=10,
        ).json().get("data", [])
    except Exception:
        return []


# ==============================================================================
# 4. TECHNICAL INDICATORS (EQUAL-WEIGHT SPOT VWAP) & STRATEGIES
# ==============================================================================
def add_full_indicators(df: pd.DataFrame, with_1h_sentiment: bool = False, fut_vol_df: pd.DataFrame = None) -> pd.DataFrame:
    if df.empty:
        return df
    x = df.copy()

    if fut_vol_df is not None and not fut_vol_df.empty and (x["volume"] <= 0).all():
        vol_map = fut_vol_df.set_index("timestamp")["volume"]
        mapped_vol = x["timestamp"].map(vol_map).fillna(0.0)
        if (mapped_vol > 0).any():
            x["volume"] = mapped_vol

    x["ema20"] = x["close"].ewm(span=20, adjust=False).mean()
    x["ema50"] = x["close"].ewm(span=50, adjust=False).mean()

    prev_close = x["close"].shift(1).fillna(x["open"])
    tr = pd.concat([
        x["high"] - x["low"],
        (x["high"] - prev_close).abs(),
        (x["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    x["tr"] = tr
    x["atr14"] = tr.rolling(14, min_periods=1).mean()

    tp = (x["high"] + x["low"] + x["close"]) / 3.0
    day_ser = x["timestamp"].dt.date
    vol_safe = x["volume"].replace(0, 1.0)
    x["vwap"] = (tp * vol_safe).groupby(day_ser).cumsum() / vol_safe.groupby(day_ser).cumsum()

    vol_sma20 = x["volume"].rolling(20, min_periods=1).mean().replace(0, np.nan)
    x["vol_ratio"] = (x["volume"] / vol_sma20).fillna(1.0)

    c_range = (x["high"] - x["low"]).replace(0, 1e-6)
    x["range"] = c_range
    x["body"] = (x["close"] - x["open"]).abs()
    x["body_ratio"] = x["body"] / c_range
    x["upper_wick"] = x["high"] - x[["open", "close"]].max(axis=1)
    x["lower_wick"] = x[["open", "close"]].min(axis=1) - x["low"]
    x["upper_wick_ratio"] = x["upper_wick"] / c_range
    x["lower_wick_ratio"] = x["lower_wick"] / c_range

    if with_1h_sentiment:
        df_1h = (
            x.set_index("timestamp")
            .resample("1h", origin="start_day")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
            .dropna()
        )
        df_1h["prev_1h_ema20"] = df_1h["close"].ewm(span=20, adjust=False).mean().shift(1)
        x["hour_bucket"] = x["timestamp"].dt.floor("1h")
        x = x.merge(df_1h[["prev_1h_ema20"]], left_on="hour_bucket", right_index=True, how="left")
        x["vwap_slope_1h"] = x["vwap"] - x["vwap"].shift(4)

        bull_cond = (x["close"] > x["vwap"]) & (x["close"] > x["prev_1h_ema20"]) & (x["vwap_slope_1h"] > 0)
        bear_cond = (x["close"] < x["vwap"]) & (x["close"] < x["prev_1h_ema20"]) & (x["vwap_slope_1h"] <= 0)
        x["sentiment"] = np.where(bull_cond, 1, np.where(bear_cond, -1, 0))
        x = x.drop(columns=["hour_bucket"])
    else:
        x["sentiment"] = 0

    return x


def build_resampled_tf_df(df_1m: pd.DataFrame, tf_mins: int = 5, warmup_df: pd.DataFrame = None, with_1h_sentiment: bool = False) -> pd.DataFrame:
    if df_1m.empty:
        return pd.DataFrame()
    tmp = df_1m.copy().set_index("timestamp")
    df_tf = tmp.resample(f"{int(tf_mins)}min").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna().reset_index()
    if df_tf.empty:
        return df_tf

    if warmup_df is not None and not warmup_df.empty:
        combined = (
            pd.concat([warmup_df[["timestamp", "open", "high", "low", "close", "volume"]], df_tf], ignore_index=True)
            .drop_duplicates("timestamp")
            .sort_values("timestamp")
            .reset_index(drop=True)
        )
        combined = add_full_indicators(combined, with_1h_sentiment=with_1h_sentiment)
        today_date = df_tf["timestamp"].iloc[-1].date()
        return combined[combined["timestamp"].dt.date == today_date].reset_index(drop=True)

    return add_full_indicators(df_tf, with_1h_sentiment=with_1h_sentiment)


def is_vwap_whipsaw_chop(df_tf: pd.DataFrame, is_mcx_15m: bool = False) -> tuple:
    min_bars = 6 if is_mcx_15m else 8
    lookback = 6 if is_mcx_15m else 10
    if df_tf.empty or len(df_tf) < min_bars:
        return False, ""
    sub = df_tf.iloc[-(lookback + 1):-1]
    above = (sub["close"] > sub["vwap"]).astype(int)
    flips = int(above.diff().abs().fillna(0).sum())
    if flips >= WHIPSAW_MAX_VWAP_FLIPS:
        return True, f"CHOP({flips}x VWAP)"

    # Require flips >= 2 so a single clean morning reversal (e.g., 09:35) is never wiped as chop
    if not is_mcx_15m and len(sub) >= 6:
        vwap_now = float(sub["vwap"].iloc[-1])
        vwap_prev = float(sub["vwap"].iloc[-6])
        spot_ref = max(float(sub["close"].iloc[-1]), 1.0)
        vwap_move_pct = abs(vwap_now - vwap_prev) / spot_ref
        if vwap_move_pct < WHIPSAW_MIN_VWAP_SLOPE and flips >= 2:
            return True, "FLAT_VWAP_CHOP"

    return False, ""


class FiveMinVwapReversalStrategy:
    """
    5-Minute Index Options Strategy:
      - Normal Candles: Strict VWAP Cross ARM -> Rejection Candle -> Breakout Entry
      - Huge Candles (>= 2.2x ATR) or Long Wicks Crossing Both Sides of VWAP:
        Avoids chasing the extreme spike; requires 50% Midpoint / VWAP Retest hold first.
    """

    def __init__(self):
        self.armed_setup = {}
        self.pending_entry = {}
        self.last_eval_bar_ts = {}

    def _is_huge_or_wick_trap_candle(self, bar: pd.Series, buf: float) -> bool:
        h, l, vwap = float(bar["high"]), float(bar["low"]), float(bar["vwap"])
        rng = float(bar.get("range", h - l))
        atr = max(float(bar.get("atr14", rng * 0.5)), 1e-6)
        is_huge = rng >= (2.2 * atr)
        # Wicks pierced both above and below VWAP simultaneously
        both_wicks_cross_vwap = (h >= vwap + (2.0 * buf)) and (l <= vwap - (2.0 * buf))
        return is_huge or both_wicks_cross_vwap

    def _is_ce_arm_candle(self, bar: pd.Series, buf: float) -> bool:
        o, l, c, vwap = float(bar["open"]), float(bar["low"]), float(bar["close"]), float(bar["vwap"])
        body, uw, lw = float(bar["body"]), float(bar["upper_wick"]), float(bar["lower_wick"])
        strong_body = (body > uw) and (body > lw)
        wick_reject = lw > uw
        crossed_vwap = (min(o, l) <= vwap) and (c >= vwap + buf)
        return (strong_body or wick_reject) and crossed_vwap

    def _is_pe_arm_candle(self, bar: pd.Series, buf: float) -> bool:
        o, h, c, vwap = float(bar["open"]), float(bar["high"]), float(bar["close"]), float(bar["vwap"])
        body, uw, lw = float(bar["body"]), float(bar["upper_wick"]), float(bar["lower_wick"])
        strong_body = (body > uw) and (body > lw)
        wick_reject = uw > lw
        crossed_vwap = (max(o, h) >= vwap) and (c <= vwap - buf)
        return (strong_body or wick_reject) and crossed_vwap

    def _is_ce_rejection_candle(self, bar: pd.Series, buf: float, arm: dict = None) -> bool:
        if not (float(bar["lower_wick"]) > float(bar["upper_wick"])):
            return False
        c, l, vwap = float(bar["close"]), float(bar["low"]), float(bar["vwap"])
        if arm and arm.get("requires_50_retest"):
            mid_px = float(arm.get("huge_mid", vwap))
            tested_zone = (l <= max(mid_px, vwap) + buf) and (c >= min(mid_px, vwap) - buf)
            return tested_zone and (c >= vwap)
        near_vwap = abs(c - vwap) / max(vwap, 1.0) <= 0.0018
        return near_vwap and (c >= vwap - 2.0 * buf)

    def _is_pe_rejection_candle(self, bar: pd.Series, buf: float, arm: dict = None) -> bool:
        if not (float(bar["upper_wick"]) > float(bar["lower_wick"])):
            return False
        c, h, vwap = float(bar["close"]), float(bar["high"]), float(bar["vwap"])
        if arm and arm.get("requires_50_retest"):
            mid_px = float(arm.get("huge_mid", vwap))
            tested_zone = (h >= min(mid_px, vwap) - buf) and (c <= max(mid_px, vwap) + buf)
            return tested_zone and (c <= vwap)
        near_vwap = abs(c - vwap) / max(vwap, 1.0) <= 0.0018
        return near_vwap and (c <= vwap + 2.0 * buf)

    def _process_single_closed_bar(self, idx: str, closed_bar: pd.Series, tick_size: float = 0.05):
        bar_ts = str(closed_bar["timestamp"])
        bar_hhmm = closed_bar["timestamp"].strftime("%H:%M")
        self.last_eval_bar_ts[idx] = bar_ts

        close_px = float(closed_bar["close"])
        high_px = float(closed_bar["high"])
        low_px = float(closed_bar["low"])
        vwap_px = float(closed_bar["vwap"])
        bar_buf = calc_pct_buffer(close_px, tick_size)

        arm = self.armed_setup.get(idx)
        if arm is not None:
            arm["bars_elapsed"] += 1
            if arm["bars_elapsed"] > MARU_MAX_ARM_BARS:
                self.armed_setup[idx] = None
                self.pending_entry[idx] = None
                arm = None
            elif arm["side"] == "CE" and (low_px <= arm["arm_anchor_sl"] or close_px < vwap_px - (2.0 * bar_buf)):
                self.armed_setup[idx] = None
                self.pending_entry[idx] = None
                arm = None
            elif arm["side"] == "PE" and (high_px >= arm["arm_anchor_sl"] or close_px > vwap_px + (2.0 * bar_buf)):
                self.armed_setup[idx] = None
                self.pending_entry[idx] = None
                arm = None

        just_armed = False
        is_huge_or_wick = self._is_huge_or_wick_trap_candle(closed_bar, bar_buf)
        mid_50 = round_to_tick((high_px + low_px) / 2.0, tick_size)

        if self._is_ce_arm_candle(closed_bar, bar_buf) and (arm is None or arm["side"] == "PE"):
            self.pending_entry[idx] = None
            arm = {
                "side": "CE",
                "arm_time": bar_hhmm,
                "arm_bar_ts": bar_ts,
                "arm_anchor_sl": round_to_tick(mid_50 - bar_buf if is_huge_or_wick else low_px - bar_buf, tick_size),
                "requires_50_retest": is_huge_or_wick,
                "huge_mid": mid_50,
                "bars_elapsed": 0,
            }
            self.armed_setup[idx] = arm
            just_armed = True
        elif self._is_pe_arm_candle(closed_bar, bar_buf) and (arm is None or arm["side"] == "CE"):
            self.pending_entry[idx] = None
            arm = {
                "side": "PE",
                "arm_time": bar_hhmm,
                "arm_bar_ts": bar_ts,
                "arm_anchor_sl": round_to_tick(mid_50 + bar_buf if is_huge_or_wick else high_px + bar_buf, tick_size),
                "requires_50_retest": is_huge_or_wick,
                "huge_mid": mid_50,
                "bars_elapsed": 0,
            }
            self.armed_setup[idx] = arm
            just_armed = True

        if arm is not None and not just_armed and arm["arm_bar_ts"] != bar_ts and bar_hhmm >= "09:20":
            if arm["side"] == "CE" and self._is_ce_rejection_candle(closed_bar, bar_buf, arm):
                sp_entry = round_to_tick(high_px + bar_buf, tick_size)
                sp_sl = round_to_tick(low_px - bar_buf, tick_size)
                sp_risk = round(sp_entry - sp_sl, 2)
                if sp_risk > 0:
                    sp_tgt = round_to_tick(sp_entry + (MARU_RRR_TARGET * sp_risk), tick_size)
                    self.pending_entry[idx] = {
                        "side": "CE", "arm_time": arm["arm_time"], "candle_time": bar_hhmm,
                        "spot_entry": sp_entry, "spot_sl": sp_sl, "spot_target": sp_tgt, "spot_risk": sp_risk,
                        "retest_tag": "50%_RETEST" if arm.get("requires_50_retest") else "STD",
                    }
            elif arm["side"] == "PE" and self._is_pe_rejection_candle(closed_bar, bar_buf, arm):
                sp_entry = round_to_tick(low_px - bar_buf, tick_size)
                sp_sl = round_to_tick(high_px + bar_buf, tick_size)
                sp_risk = round(sp_sl - sp_entry, 2)
                if sp_risk > 0:
                    sp_tgt = round_to_tick(sp_entry - (MARU_RRR_TARGET * sp_risk), tick_size)
                    self.pending_entry[idx] = {
                        "side": "PE", "arm_time": arm["arm_time"], "candle_time": bar_hhmm,
                        "spot_entry": sp_entry, "spot_sl": sp_sl, "spot_target": sp_tgt, "spot_risk": sp_risk,
                        "retest_tag": "50%_RETEST" if arm.get("requires_50_retest") else "STD",
                    }

    def replay_today_completed_bars(self, idx: str, df_5m: pd.DataFrame, tick_size: float = 0.05):
        """Reconstructs today's active ARM/PEND state seamlessly across scheduled session handovers."""
        if df_5m.empty or len(df_5m) < 2:
            return
        for b_idx in range(len(df_5m) - 1):
            bar = df_5m.iloc[b_idx]
            self._process_single_closed_bar(idx, bar, tick_size)
            pend = self.pending_entry.get(idx)
            if pend is not None:
                h_px, l_px = float(bar["high"]), float(bar["low"])
                if pend["side"] == "CE" and (l_px <= pend["spot_sl"] or h_px >= pend["spot_entry"]):
                    self.pending_entry[idx] = None
                elif pend["side"] == "PE" and (h_px >= pend["spot_sl"] or l_px <= pend["spot_entry"]):
                    self.pending_entry[idx] = None

    def evaluate_spot_tick_and_5m_bars(
        self,
        idx: str,
        live_spot: float,
        df_5m: pd.DataFrame,
        is_whipsaw: bool,
        whipsaw_lbl: str,
        has_open_position: bool,
        open_pos_side: str = None,
        open_pos_entry_time: str = "",
        tick_size: float = 0.05,
    ) -> dict:
        if df_5m.empty or len(df_5m) < 2:
            return {"action": "NONE", "status": "SCAN 5M SPOT"}

        pend = self.pending_entry.get(idx)
        if pend is not None and not has_open_position:
            if pend["side"] == "CE":
                if live_spot <= pend["spot_sl"]:
                    self.pending_entry[idx] = None
                    pend = None
                elif live_spot >= pend["spot_entry"]:
                    self.pending_entry[idx] = None
                    self.armed_setup[idx] = None
                    return {
                        "action": "ENTER", "side": "CE", "setup": "5M_VWAP_CE",
                        "arm_time": pend["arm_time"], "entry_candle_time": pend["candle_time"],
                        "spot_entry": pend["spot_entry"], "spot_sl": pend["spot_sl"],
                        "spot_target": pend["spot_target"], "spot_risk": pend["spot_risk"],
                        "status": f"ENTER CE@{pend['spot_entry']}",
                    }
            elif pend["side"] == "PE":
                if live_spot >= pend["spot_sl"]:
                    self.pending_entry[idx] = None
                    pend = None
                elif live_spot <= pend["spot_entry"]:
                    self.pending_entry[idx] = None
                    self.armed_setup[idx] = None
                    return {
                        "action": "ENTER", "side": "PE", "setup": "5M_VWAP_PE",
                        "arm_time": pend["arm_time"], "entry_candle_time": pend["candle_time"],
                        "spot_entry": pend["spot_entry"], "spot_sl": pend["spot_sl"],
                        "spot_target": pend["spot_target"], "spot_risk": pend["spot_risk"],
                        "status": f"ENTER PE@{pend['spot_entry']}",
                    }

        closed_bar = df_5m.iloc[-2]
        bar_ts = str(closed_bar["timestamp"])
        bar_hhmm = closed_bar["timestamp"].strftime("%H:%M")

        if is_whipsaw and not has_open_position:
            self.armed_setup[idx] = None
            self.pending_entry[idx] = None
            return {"action": "NONE", "status": whipsaw_lbl or "WHIPSAW_CHOP"}

        if self.last_eval_bar_ts.get(idx) != bar_ts:
            self._process_single_closed_bar(idx, closed_bar, tick_size)
            if has_open_position:
                self.pending_entry[idx] = None

            arm = self.armed_setup.get(idx)
            if has_open_position and open_pos_side and arm is not None and arm["side"] != open_pos_side:
                close_px = float(closed_bar["close"])
                vwap_px = float(closed_bar["vwap"])
                bar_buf = calc_pct_buffer(close_px, tick_size)
                bar_after_entry = True
                if open_pos_entry_time:
                    bar_after_entry = bar_hhmm > _normalize_time_str(open_pos_entry_time)[:5]
                decisive_opp_close = (
                    (open_pos_side == "CE" and close_px <= vwap_px - (1.5 * bar_buf))
                    or (open_pos_side == "PE" and close_px >= vwap_px + (1.5 * bar_buf))
                )
                if bar_after_entry and decisive_opp_close:
                    return {
                        "action": "EXIT_OPP_ARM",
                        "opp_side": arm["side"],
                        "arm_time": bar_hhmm,
                        "status": f"OPP_ARM {arm['side']}@{bar_hhmm}",
                    }

        pend_now = self.pending_entry.get(idx)
        arm_now = self.armed_setup.get(idx)
        if pend_now:
            st = f"PEND {pend_now['side']}@{pend_now['spot_entry']}"
        elif arm_now:
            r50 = "(50%)" if arm_now.get("requires_50_retest") else ""
            st = f"ARMED{r50} {arm_now['side']}@{arm_now['arm_time']}"
        else:
            st = "SCAN 5M SPOT"
        return {"action": "NONE", "status": st}


class FifteenMinMcxVwapSentimentStrategy:
    """
    15-Minute MCX Mini Futures Strategy (Strict VWAP Cross ARM -> Rejection -> Breakout + 1H Sentiment)
    """

    def __init__(self):
        self.armed_setup = {}
        self.pending_entry = {}
        self.last_eval_bar_ts = {}

    def _is_strong_buy_arm(self, bar: pd.Series, buf: float) -> bool:
        o, l, c, vwap = float(bar["open"]), float(bar["low"]), float(bar["close"]), float(bar["vwap"])
        body, uw, lw = float(bar["body"]), float(bar["upper_wick"]), float(bar["lower_wick"])
        strong_body = (body > uw) and (body > lw)
        wick_reject = lw > uw
        crossed_vwap = (min(o, l) <= vwap) and (c >= vwap + buf)
        return (strong_body or wick_reject) and crossed_vwap

    def _is_strong_sell_arm(self, bar: pd.Series, buf: float) -> bool:
        o, h, c, vwap = float(bar["open"]), float(bar["high"]), float(bar["close"]), float(bar["vwap"])
        body, uw, lw = float(bar["body"]), float(bar["upper_wick"]), float(bar["lower_wick"])
        strong_body = (body > uw) and (body > lw)
        wick_reject = uw > lw
        crossed_vwap = (max(o, h) >= vwap) and (c <= vwap - buf)
        return (strong_body or wick_reject) and crossed_vwap

    def _is_buy_rejection_candle(self, bar: pd.Series, buf: float) -> bool:
        if not (float(bar["lower_wick"]) > float(bar["upper_wick"])):
            return False
        c, vwap = float(bar["close"]), float(bar["vwap"])
        near_vwap = abs(c - vwap) / max(vwap, 1.0) <= 0.0020
        return near_vwap and (c >= vwap - 2.0 * buf)

    def _is_sell_rejection_candle(self, bar: pd.Series, buf: float) -> bool:
        if not (float(bar["upper_wick"]) > float(bar["lower_wick"])):
            return False
        c, vwap = float(bar["close"]), float(bar["vwap"])
        near_vwap = abs(c - vwap) / max(vwap, 1.0) <= 0.0020
        return near_vwap and (c <= vwap + 2.0 * buf)

    def _process_single_closed_bar(self, idx: str, closed_bar: pd.Series, tick_size: float = 0.05):
        bar_ts = str(closed_bar["timestamp"])
        bar_hhmm = closed_bar["timestamp"].strftime("%H:%M")
        sent_now = int(closed_bar.get("sentiment", 0))
        self.last_eval_bar_ts[idx] = bar_ts

        close_px = float(closed_bar["close"])
        high_px = float(closed_bar["high"])
        low_px = float(closed_bar["low"])
        vwap_px = float(closed_bar["vwap"])
        bar_buf = calc_pct_buffer(close_px, tick_size)

        arm = self.armed_setup.get(idx)
        if arm is not None:
            arm["bars_elapsed"] += 1
            if arm["bars_elapsed"] > MCX_MAX_ARM_BARS or (arm["side"] == "CE" and close_px < vwap_px - 2.0 * bar_buf) or (arm["side"] == "PE" and close_px > vwap_px + 2.0 * bar_buf):
                self.armed_setup[idx] = None
                self.pending_entry[idx] = None
                arm = None

        just_armed = False
        if self._is_strong_buy_arm(closed_bar, bar_buf) and (arm is None or arm["side"] == "PE"):
            self.pending_entry[idx] = None
            arm = {"side": "CE", "arm_time": bar_hhmm, "arm_bar_ts": bar_ts, "bars_elapsed": 0}
            self.armed_setup[idx] = arm
            just_armed = True
        elif self._is_strong_sell_arm(closed_bar, bar_buf) and (arm is None or arm["side"] == "CE"):
            self.pending_entry[idx] = None
            arm = {"side": "PE", "arm_time": bar_hhmm, "arm_bar_ts": bar_ts, "bars_elapsed": 0}
            self.armed_setup[idx] = arm
            just_armed = True

        if arm is not None and not just_armed and arm["arm_bar_ts"] != bar_ts:
            if arm["side"] == "CE" and self._is_buy_rejection_candle(closed_bar, bar_buf) and sent_now == 1:
                sp_entry = round_to_tick(high_px + bar_buf, tick_size)
                sp_sl = round_to_tick(low_px - bar_buf, tick_size)
                sp_risk = round(sp_entry - sp_sl, 2)
                if sp_risk > 0:
                    sp_tgt = round_to_tick(sp_entry + (MARU_RRR_TARGET * sp_risk), tick_size)
                    self.pending_entry[idx] = {
                        "side": "CE", "arm_time": arm["arm_time"], "candle_time": bar_hhmm,
                        "spot_entry": sp_entry, "spot_sl": sp_sl,
                        "spot_target": sp_tgt, "spot_risk": sp_risk,
                    }
            elif arm["side"] == "PE" and self._is_sell_rejection_candle(closed_bar, bar_buf) and sent_now == -1:
                sp_entry = round_to_tick(low_px - bar_buf, tick_size)
                sp_sl = round_to_tick(high_px + bar_buf, tick_size)
                sp_risk = round(sp_sl - sp_entry, 2)
                if sp_risk > 0:
                    sp_tgt = round_to_tick(sp_entry - (MARU_RRR_TARGET * sp_risk), tick_size)
                    self.pending_entry[idx] = {
                        "side": "PE", "arm_time": arm["arm_time"], "candle_time": bar_hhmm,
                        "spot_entry": sp_entry, "spot_sl": sp_sl,
                        "spot_target": sp_tgt, "spot_risk": sp_risk,
                    }

    def replay_today_completed_bars(self, idx: str, df_15m: pd.DataFrame, tick_size: float = 0.05):
        """Reconstructs today's active MCX ARM/PEND state across scheduled session handovers."""
        if df_15m.empty or len(df_15m) < 2:
            return
        for b_idx in range(len(df_15m) - 1):
            bar = df_15m.iloc[b_idx]
            self._process_single_closed_bar(idx, bar, tick_size)
            pend = self.pending_entry.get(idx)
            if pend is not None:
                h_px, l_px = float(bar["high"]), float(bar["low"])
                if pend["side"] == "CE" and (l_px <= pend["spot_sl"] or h_px >= pend["spot_entry"]):
                    self.pending_entry[idx] = None
                elif pend["side"] == "PE" and (h_px >= pend["spot_sl"] or l_px <= pend["spot_entry"]):
                    self.pending_entry[idx] = None

    def evaluate_fut_tick_and_15m_bars(
        self,
        idx: str,
        live_fut: float,
        df_15m: pd.DataFrame,
        is_whipsaw: bool,
        whipsaw_lbl: str,
        has_open_position: bool,
        open_pos_side: str = None,
        open_pos_entry_time: str = "",
        tick_size: float = 0.05,
        pnl_mult: int = 1,
        now_ist: datetime = None,
    ) -> dict:
        if df_15m.empty or len(df_15m) < 2:
            return {"action": "NONE", "status": "SCAN 15M MCX"}

        pend = self.pending_entry.get(idx)
        if pend is not None and not has_open_position:
            if pend["side"] == "CE":
                if live_fut <= pend["spot_sl"]:
                    self.pending_entry[idx] = None
                    pend = None
                elif live_fut >= pend["spot_entry"]:
                    self.pending_entry[idx] = None
                    self.armed_setup[idx] = None
                    return {
                        "action": "ENTER", "side": "CE", "setup": "15M_MCX_BUY",
                        "arm_time": pend["arm_time"], "entry_candle_time": pend["candle_time"],
                        "spot_entry": pend["spot_entry"], "spot_sl": pend["spot_sl"],
                        "spot_target": pend["spot_target"], "spot_risk": pend["spot_risk"],
                        "status": f"ENTER BUY@{pend['spot_entry']}",
                    }
            elif pend["side"] == "PE":
                if live_fut >= pend["spot_sl"]:
                    self.pending_entry[idx] = None
                    pend = None
                elif live_fut <= pend["spot_entry"]:
                    self.pending_entry[idx] = None
                    self.armed_setup[idx] = None
                    return {
                        "action": "ENTER", "side": "PE", "setup": "15M_MCX_SELL",
                        "arm_time": pend["arm_time"], "entry_candle_time": pend["candle_time"],
                        "spot_entry": pend["spot_entry"], "spot_sl": pend["spot_sl"],
                        "spot_target": pend["spot_target"], "spot_risk": pend["spot_risk"],
                        "status": f"ENTER SELL@{pend['spot_entry']}",
                    }

        closed_bar = df_15m.iloc[-2]
        bar_ts = str(closed_bar["timestamp"])
        bar_hhmm = closed_bar["timestamp"].strftime("%H:%M")
        sent_now = int(closed_bar.get("sentiment", 0))
        sent_tag = "+VE" if sent_now == 1 else ("-VE" if sent_now == -1 else "NEUT")

        if is_whipsaw and not has_open_position:
            self.armed_setup[idx] = None
            self.pending_entry[idx] = None
            return {"action": "NONE", "status": whipsaw_lbl or "CHOP_15M"}

        if self.last_eval_bar_ts.get(idx) != bar_ts:
            self._process_single_closed_bar(idx, closed_bar, tick_size)
            if has_open_position:
                self.pending_entry[idx] = None

            arm = self.armed_setup.get(idx)
            if has_open_position and open_pos_side and arm is not None and arm["side"] != open_pos_side:
                close_px = float(closed_bar["close"])
                vwap_px = float(closed_bar["vwap"])
                bar_buf = calc_pct_buffer(close_px, tick_size)
                bar_after_entry = True
                if open_pos_entry_time:
                    bar_after_entry = bar_hhmm > _normalize_time_str(open_pos_entry_time)[:5]
                decisive_opp_close = (
                    (open_pos_side == "CE" and close_px <= vwap_px - (1.5 * bar_buf) and sent_now == -1)
                    or (open_pos_side == "PE" and close_px >= vwap_px + (1.5 * bar_buf) and sent_now == 1)
                )
                if bar_after_entry and decisive_opp_close:
                    opp_lbl = "BUY" if arm["side"] == "CE" else "SELL"
                    return {
                        "action": "EXIT_OPP_ARM",
                        "opp_side": arm["side"],
                        "arm_time": bar_hhmm,
                        "status": f"OPP_ARM {opp_lbl}@{bar_hhmm}",
                    }

        pend_now = self.pending_entry.get(idx)
        arm_now = self.armed_setup.get(idx)
        if pend_now:
            side_lbl = "BUY" if pend_now["side"] == "CE" else "SELL"
            st = f"PEND {side_lbl}@{pend_now['spot_entry']}"
        elif arm_now:
            side_lbl = "BUY" if arm_now["side"] == "CE" else "SELL"
            st = f"ARM {side_lbl}@{arm_now['arm_time']} [{sent_tag}]"
        else:
            st = f"15M {sent_tag}"
        return {"action": "NONE", "status": st}


# ==============================================================================
# 5. ORDER EXECUTION (FAIL-CLOSED FILL RECONCILIATION)
# ==============================================================================
UNRESOLVED_ORDERS_FILE = "live_journal/unresolved_orders.json"
ORDER_POLL_INTERVAL_SEC = 0.75
ORDER_POLL_ATTEMPTS = 12


def _load_unresolved_orders() -> dict:
    try:
        with open(UNRESOLVED_ORDERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        log.exception("[ORDER SAFETY] Cannot read unresolved order ledger")
        return {"LEDGER_READ_ERROR": {"status": "UNKNOWN"}}


def _save_unresolved_order(order_id: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(UNRESOLVED_ORDERS_FILE), exist_ok=True)
    data = _load_unresolved_orders()
    data[str(order_id)] = {
        **payload,
        "order_id": str(order_id),
        "updated_at": datetime.now(IST).isoformat(),
    }
    tmp_path = UNRESOLVED_ORDERS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, UNRESOLVED_ORDERS_FILE)


def _fetch_order_details(order_id: str) -> dict:
    response = requests.get(
        "https://api.upstox.com/v2/order/details",
        headers=upstox_headers(),
        params={"order_id": order_id},
        timeout=8,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("status") != "success" or not isinstance(body.get("data"), dict):
        raise RuntimeError(f"Invalid order-details response: {body}")
    return body["data"]


def fetch_true_order_fill_price(order_id: str, fallback_ltp: float = 0.0,
                                expected_qty: int = 0) -> dict:
    """Return broker-confirmed fill details. Never substitute LTP for a fill."""
    if not order_id or str(order_id).startswith("PAPER_"):
        return {
            "status": "complete",
            "fill_price": float(fallback_ltp),
            "filled_quantity": int(expected_qty),
            "pending_quantity": 0,
            "order_id": order_id,
        }

    last_data = {}
    last_error = None
    for _ in range(ORDER_POLL_ATTEMPTS):
        time.sleep(ORDER_POLL_INTERVAL_SEC)
        try:
            last_data = _fetch_order_details(str(order_id))
            filled = _safe_int(last_data.get("filled_quantity"), 0)
            pending = _safe_int(last_data.get("pending_quantity"), 0)
            avg_px = _safe_float(last_data.get("average_price"), 0.0)
            broker_status = str(last_data.get("status", "")).strip().lower()

            if expected_qty > 0 and filled >= expected_qty and avg_px > 0:
                return {
                    "status": "complete",
                    "fill_price": avg_px,
                    "filled_quantity": filled,
                    "pending_quantity": pending,
                    "order_id": order_id,
                    "broker_status": broker_status,
                }

            if broker_status in ("rejected", "cancelled", "canceled"):
                return {
                    "status": "rejected" if broker_status == "rejected" else "cancelled",
                    "fill_price": avg_px,
                    "filled_quantity": filled,
                    "pending_quantity": pending,
                    "order_id": order_id,
                    "broker_status": broker_status,
                }
        except Exception as exc:
            last_error = str(exc)
            log.warning("[ORDER] Status poll failed for %s: %s", order_id, exc)

    return {
        "status": "unresolved",
        "fill_price": _safe_float(last_data.get("average_price"), 0.0),
        "filled_quantity": _safe_int(last_data.get("filled_quantity"), 0),
        "pending_quantity": _safe_int(last_data.get("pending_quantity"), 0),
        "order_id": order_id,
        "broker_status": str(last_data.get("status", "unknown")),
        "error": last_error,
    }


def place_marketable_limit_order(instrument_key: str, qty: int, side: str,
                                 ltp: float, tick_size: float = 0.05) -> dict:
    """Place one order and report success only after a full broker-confirmed fill."""
    if int(qty) <= 0 or side not in ("BUY", "SELL") or float(ltp) <= 0:
        return {"status": "error", "message": "Invalid order quantity, side, or price"}

    if PAPER_MODE:
        log.info("[PAPER ORDER] %s %s x %s @ ₹%.2f", side, qty, instrument_key, ltp)
        return {
            "status": "success",
            "fill_price": float(ltp),
            "filled_quantity": int(qty),
            "order_id": f"PAPER_{int(time.time() * 1000)}",
        }

    unresolved = _load_unresolved_orders()
    if unresolved:
        return {
            "status": "blocked",
            "message": (
                "Unresolved broker order(s) exist. Reconcile Upstox positions/orders "
                "and clear live_journal/unresolved_orders.json only after verification."
            ),
            "unresolved_order_ids": list(unresolved.keys()),
        }

    is_mcx = instrument_key.startswith("MCX_FO")
    buffer = (1.003 if side == "BUY" else 0.997) if is_mcx else (1.015 if side == "BUY" else 0.985)
    limit_price = round_to_tick(float(ltp) * buffer, tick_size)

    payload = {
        "quantity": int(qty), "product": "I", "validity": "DAY", "price": limit_price,
        "tag": "V3_KING_1LOT_PURE", "instrument_token": instrument_key,
        "order_type": "LIMIT", "transaction_type": side,
        "disclosed_quantity": 0, "trigger_price": 0, "is_amo": False,
    }

    try:
        response = requests.post(
            "https://api.upstox.com/v2/order/place",
            headers=upstox_headers(),
            json=payload,
            timeout=10,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("status") != "success":
            return {"status": "error", "message": str(body)}

        order_id = str(body.get("data", {}).get("order_id", "")).strip()
        if not order_id:
            return {"status": "unresolved", "message": "Broker response missing order_id"}

        result = fetch_true_order_fill_price(order_id, 0.0, int(qty))
        if result["status"] == "complete":
            log.info(
                "[LIVE ORDER FILLED] %s %s x %s | order=%s | fill=₹%.2f",
                side, qty, instrument_key, order_id, result["fill_price"],
            )
            return {"status": "success", **result}

        cancel_error = None
        try:
            cancel_response = requests.post(
                "https://api.upstox.com/v2/order/cancel",
                headers=upstox_headers(),
                params={"order_id": order_id},
                timeout=8,
            )
            cancel_response.raise_for_status()
        except Exception as exc:
            cancel_error = str(exc)

        _save_unresolved_order(order_id, {
            "instrument_key": instrument_key,
            "requested_quantity": int(qty),
            "side": side,
            "average_price": result.get("fill_price", 0.0),
            "filled_quantity": result.get("filled_quantity", 0),
            "pending_quantity": result.get("pending_quantity", 0),
            "broker_status": result.get("broker_status", "unknown"),
            "cancel_error": cancel_error,
            "reason": "Order not confirmed fully filled; manual broker reconciliation required",
        })
        log.error(
            "[ORDER SAFETY HALT] order=%s status=%s filled=%s requested=%s cancel_error=%s",
            order_id, result.get("status"), result.get("filled_quantity"), qty, cancel_error,
        )
        return {
            "status": "unresolved",
            "message": "Order not fully confirmed. New live orders blocked pending reconciliation.",
            **result,
        }

    except requests.RequestException as exc:
        log.exception("[ORDER SAFETY] Placement request failed; outcome may be unknown")
        _save_unresolved_order(f"UNKNOWN_{int(time.time())}", {
            "instrument_key": instrument_key,
            "requested_quantity": int(qty),
            "side": side,
            "reason": "Order placement HTTP error; broker outcome unknown",
            "error": str(exc),
        })
        return {"status": "unresolved", "message": str(exc)}
    except Exception as exc:
        log.exception("[ORDER SAFETY] Unexpected order placement error")
        return {"status": "error", "message": str(exc)}


# ==============================================================================
# 6. UNIFIED V3 KING 1-LOT ENGINE (ACTIVE OI/PCR/VWAP ENTRY & EXIT GUARDS)
# ==============================================================================
class IntradayV3Engine:
    def __init__(self):
        self.expiries = {}
        self.fut_contracts = {}
        self.mcx_warmup_15m = {}
        self.replayed_today_symbols = set()
        self.vwap_maru_5m = FiveMinVwapReversalStrategy()
        self.vwap_mcx_15m = FifteenMinMcxVwapSentimentStrategy()
        self.open_pcr = {idx: None for idx in INDICES}
        self.pcr_history = {idx: deque(maxlen=6) for idx in INDICES}
        self.prev_chain_oi = {}   # {idx: {"pcr": float, "ce_oi": float, "pe_oi": float}}
        self.latest_oi_delta = {} # {idx: {"pcr_delta": float, "ce_chg": float, "pe_chg": float}}

        self.micro = LiveMicrostructureEngine(access_token=UPSTOX_ACCESS_TOKEN, min_score=0) if HAS_MICRO_ENGINE else None
        self.live_intel = LiveIndicatorTradingEngine() if HAS_LIVE_INTEL else None
        self.daily_sl_counts = {idx: 0 for idx in INDICES}

        self.last_exit_ts = {}
        self.last_exit_candle_ts = {}
        self.active_positions = {}
        self.post_exit_trackers = {}
        self.pos_lock = threading.Lock()

        self.closed_trades = []
        self.trade_counter = 0
        self.day_pnl = 0.0
        self.last_summaries = {}
        self.latest_dfs = {}
        self.latest_tf_dfs = {}
        self.latest_spot_ltp = {}

        self.dashboard_msg_id = load_saved_dashboard_id()
        self.dashboard_pulse = False
        self.dashboard_lock = threading.Lock()

        self.engine_boot_ts = time.time()
        self.streamer = None
        self.ws_connected = False
        self.subscribed_keys = set()
        self.bot_status_text = "BOT LIVE"
        self.stop_requested = False
        self.session_sched = {
            "is_holiday": False,
            "description": "",
            "nse_open": True,
            "nse_start": INDEX_WINDOWS[0][0],
            "nse_end": INDEX_WINDOWS[-1][1],
            "nse_exit": INDEX_EXIT_TIME,
            "mcx_open": True,
            "mcx_start": MCX_WINDOWS[0][0],
            "mcx_end": MCX_WINDOWS[-1][1],
            "mcx_exit": MCX_EXIT_TIME,
            "is_muhurat": False,
        }

    def acquire_single_instance_lock(self) -> bool:
        os.makedirs("live_journal", exist_ok=True)
        curr_run_id = os.getenv("GITHUB_RUN_ID", str(os.getpid()))
        curr_pid = os.getpid()

        if os.path.isfile(LOCK_FILE):
            try:
                with open(LOCK_FILE, "r", encoding="utf-8") as f:
                    st = json.load(f)
                old_pid = int(st.get("pid", 0))
                old_ts = float(st.get("ts", 0))
                if old_pid > 0 and old_pid != curr_pid and (time.time() - old_ts) < 21600:
                    try:
                        os.kill(old_pid, 0)
                        log.warning(f"[OVERLAP GUARD] Another engine instance (PID {old_pid}) is already running. Exiting cleanly.")
                        return False
                    except OSError:
                        pass
            except Exception:
                pass

        try:
            with open(LOCK_FILE, "w", encoding="utf-8") as f:
                json.dump({"pid": curr_pid, "run_id": curr_run_id, "ts": time.time()}, f)
        except Exception:
            pass
        return True

    def release_single_instance_lock(self):
        try:
            if os.path.isfile(LOCK_FILE):
                os.remove(LOCK_FILE)
        except Exception:
            pass

    def _is_circuit_breaker_tripped(self, idx: str) -> tuple:
        if not ENABLE_CIRCUIT_BREAKERS:
            return False, ""
        if self.day_pnl <= DAILY_PORTFOLIO_LOSS_CAP:
            return True, f"CB_DAY_CAP({self.day_pnl:+.0f})"
        if self.daily_sl_counts.get(idx, 0) >= MAX_SL_PER_SYMBOL_PER_DAY:
            return True, "CB_1SL_DONE"
        return False, ""

    def _classify_sl_exit_reason(self, pos: dict) -> str:
        stage = str(pos.get("trail_stage") or "")
        if not stage:
            return "SPOT_SL_HIT"
        if stage.startswith("WAVE2-RATCHET"):
            return "PROFIT_LOCK_SL"
        if stage.startswith("1R+SLIP") or stage.startswith("WAVE1-C2C"):
            return "COST_TO_COST_SL"
        if stage.startswith("TIGHT-SL"):
            return "TIGHT_SL_HIT"
        return "FUEL_DYNAMIC_SL"

    def _compute_fuel_and_dynamic_trail(self, pos: dict, opt_ltp: float, spot_ltp: float = None) -> bool:
        changed = False
        is_short = pos["tx_side"] == "SELL"
        entry = float(pos["entry_price"])
        r_unit = max(float(pos.get("r_unit", 1.0)), 1e-6)

        prev_peak = float(pos.get("peak_price", entry))
        if is_short:
            new_peak = min(prev_peak, opt_ltp)
            max_gain = entry - new_peak
            curr_opt_gain = entry - opt_ltp
        else:
            new_peak = max(prev_peak, opt_ltp)
            max_gain = new_peak - entry
            curr_opt_gain = opt_ltp - entry

        pos["peak_price"] = round(new_peak, 2)
        opt_max_r = round(max(0.0, max_gain / r_unit), 2)
        pos["max_r"] = opt_max_r

        if spot_ltp is None or spot_ltp <= 0:
            spot_ltp = float(pos.get("last_spot", 0.0))
        if spot_ltp <= 0:
            return False

        pos["last_spot"] = spot_ltp
        is_ce_dir = pos["side"] == "CE"
        is_mcx_pos = pos["type"] == "MCX_FUT"
        tick_sz = float(pos.get("tick_size", 0.05))
        sp_entry = float(pos.get("spot_entry", 0.0))
        sp_risk = max(float(pos.get("spot_risk", 1.0)), tick_sz)
        sp_sl = float(pos.get("spot_sl", 0.0))
        sp_tgt = float(pos.get("spot_target", 0.0))
        if sp_entry <= 0:
            return False

        sp_gain = (spot_ltp - sp_entry) if is_ce_dir else (sp_entry - spot_ltp)
        sp_r_now = sp_gain / sp_risk
        sp_max_r = max(float(pos.get("sp_max_r", 0.0)), round(sp_r_now, 2))
        pos["sp_max_r"] = sp_max_r
        retrace_pct = (1.0 - (curr_opt_gain / max_gain)) if max_gain > 0 else 0.0

        elapsed_sec = ENTRY_GRACE_SEC + 1
        try:
            today_s = datetime.now(IST).strftime("%Y-%m-%d")
            e_dt = datetime.strptime(f"{today_s} {str(pos.get('entry_time', ''))[:8]}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            elapsed_sec = max(0.0, (datetime.now(IST) - e_dt).total_seconds())
        except Exception:
            pass

        idx = pos["symbol"]
        df_fuel = self.latest_tf_dfs.get(idx)
        if df_fuel is None or len(df_fuel) < 3:
            df_fuel = self.latest_dfs.get(idx)

        fuel_score = int(pos.get("fuel_score", 50))
        vwap_broken = False
        vol_ratio = 1.0

        if df_fuel is not None and len(df_fuel) >= 3:
            last_bar = df_fuel.iloc[-1]
            prev_bar = df_fuel.iloc[-2]
            vol_ratio = float(last_bar.get("vol_ratio", 1.0))
            ema20_tf = float(last_bar.get("ema20", spot_ltp))
            vwap_tf = float(last_bar.get("vwap", spot_ltp))

            against_ema = (spot_ltp < ema20_tf) if is_ce_dir else (spot_ltp > ema20_tf)
            vwap_broken = (spot_ltp < vwap_tf) if is_ce_dir else (spot_ltp > vwap_tf)
            heavy_counter_wick = (
                (float(prev_bar["upper_wick_ratio"]) > 0.55 and float(prev_bar["close"]) < float(prev_bar["open"]))
                if is_ce_dir else
                (float(prev_bar["lower_wick_ratio"]) > 0.55 and float(prev_bar["close"]) > float(prev_bar["open"]))
            )

            score = 50
            if vol_ratio >= 1.50:
                score += 25
            elif vol_ratio < 0.75:
                score -= 20

            if not vwap_broken and not against_ema:
                score += 20
            elif vwap_broken:
                score -= 30
            else:
                score -= 15

            if heavy_counter_wick:
                score -= 25

            fuel_score = max(0, min(100, score))
            pos["fuel_score"] = fuel_score

        if is_mcx_pos:
            est_ch = float(pos.get("est_charges", 45.0))
            p_units = max(float(pos.get("pnl_units", 1)), 1.0)
            charges_pts = est_ch / p_units
            slippage_pts = max(4.0 * tick_sz, sp_entry * 0.00025)
            c2c_buf = round_to_tick(charges_pts + slippage_pts, tick_sz)
        else:
            est_ch = float(pos.get("est_charges", 65.0))
            q_units = max(float(pos.get("qty", 1)), 1.0)
            req_opt_pts = (est_ch / q_units) + 4.5
            spot_pts_from_opt = req_opt_pts / DEFAULT_ATM_DELTA
            c2c_buf = round_to_tick(max(12.0, sp_entry * 0.00035, spot_pts_from_opt), tick_sz)

        c2c_sl = round_to_tick((sp_entry + c2c_buf) if is_ce_dir else (sp_entry - c2c_buf), tick_sz)
        spot_safely_past_c2c = (
            (spot_ltp > c2c_sl + (2.0 * tick_sz)) if is_ce_dir else (spot_ltp < c2c_sl - (2.0 * tick_sz))
        )

        # RULE 1: True Wave-1 Achieved (>= 1.05R Spot) -> Ratchet SL to Slippage-Covered Cost-to-Cost
        if (sp_r_now >= 1.05 or sp_max_r >= 1.05) and spot_safely_past_c2c:
            better_sl = (sp_sl < c2c_sl) if is_ce_dir else (sp_sl > c2c_sl)
            if better_sl:
                pos["spot_sl"] = c2c_sl
                pos["trail_stage"] = f"1R+SLIP({fuel_score}%)"
                sp_sl = c2c_sl
                changed = True

        # RULE 2: Before 1.05R, NEVER choke runners on a normal pullback candle while Spot is still on
        # the right side of VWAP! Only lock C2C if VWAP actually breaks against the position.
        in_decent_profit = (sp_max_r >= 0.85) or (opt_max_r >= 0.90)
        if in_decent_profit and vwap_broken and spot_safely_past_c2c:
            better_sl = (sp_sl < c2c_sl) if is_ce_dir else (sp_sl > c2c_sl)
            if better_sl:
                pos["spot_sl"] = c2c_sl
                pos["trail_stage"] = f"WAVE1-C2C({fuel_score}%)"
                sp_sl = c2c_sl
                changed = True

        # RULE 3: Wave-2 Turbo Expansion (Fuel >= 70% past 1.25R, capped at 1:3.5R) -> One-Way Profit Ratchet
        if fuel_score >= 70 and sp_r_now >= 1.25:
            expanded_tgt = round_to_tick(
                (sp_entry + TURBO_RRR_TARGET * sp_risk) if is_ce_dir else (sp_entry - TURBO_RRR_TARGET * sp_risk),
                tick_sz,
            )
            profit_lock_ratio = 0.65 if sp_r_now >= 2.0 else 0.50
            lock_sl = round_to_tick(
                max(c2c_sl, sp_entry + profit_lock_ratio * sp_gain)
                if is_ce_dir else
                min(c2c_sl, sp_entry - profit_lock_ratio * sp_gain),
                tick_sz,
            )
            if (is_ce_dir and expanded_tgt > sp_tgt) or (not is_ce_dir and expanded_tgt < sp_tgt):
                pos["spot_target"] = expanded_tgt
                changed = True
            if (is_ce_dir and lock_sl > pos["spot_sl"]) or (not is_ce_dir and lock_sl < pos["spot_sl"]):
                pos["spot_sl"] = lock_sl
                pos["trail_stage"] = f"WAVE2-RATCHET({fuel_score}%)"
                changed = True

        # RULE 4: Index Options Only — Full 1.0R breathing room for first 180s;
        # tighten to 0.70R only after 180s if stalled (sp_max_r < 0.25) with weak fuel (<= 25%).
        if not is_mcx_pos and sp_max_r < 0.25 and not pos.get("trail_stage"):
            if elapsed_sec > ENTRY_GRACE_SEC and fuel_score <= 25:
                tight_sl = round_to_tick(
                    (sp_entry - 0.70 * sp_risk) if is_ce_dir else (sp_entry + 0.70 * sp_risk),
                    tick_sz,
                )
                if (is_ce_dir and tight_sl > sp_sl) or (not is_ce_dir and tight_sl < sp_sl):
                    pos["spot_sl"] = tight_sl
                    pos["trail_stage"] = f"TIGHT-SL({fuel_score}%)"
                    changed = True

        return changed

    def _update_post_exit_peaks(self, quotes: dict):
        if not quotes:
            return
        with self.pos_lock:
            trackers_snap = list(self.post_exit_trackers.items())

        for sym, trk in trackers_snap:
            ik = trk.get("instrument_key")
            if not ik:
                continue
            q = quotes.get(ik) or quotes.get(ik.replace(":", "|")) or {}
            ltp = float(q.get("last_price", 0.0))
            if ltp <= 0:
                continue

            is_short = trk["tx_side"] == "SELL"
            entry = float(trk["entry_price"])
            r_unit = max(float(trk.get("r_unit", 1.0)), 1e-6)
            prev_peak = float(trk["peak_price"])

            improved = (ltp < prev_peak) if is_short else (ltp > prev_peak)
            if improved:
                new_peak = round(ltp, 2)
                max_gain = (entry - new_peak) if is_short else (new_peak - entry)
                new_max_r = round(max(0.0, max_gain / r_unit), 2)
                trk["peak_price"] = new_peak
                trk["max_r"] = new_max_r

                for ct in self.closed_trades:
                    if ct["trade_no"] == trk["trade_no"] and ct["symbol"] == sym:
                        ct["peak_price"] = new_peak
                        ct["max_r"] = new_max_r
                        update_journal_peak_in_csv(
                            ct["date"], sym, ct["entry_time"], ct["contract"], new_peak, new_max_r
                        )
                        push_trade_to_google_sheet(ct, action="UPDATE_PEAK")
                        break

    def save_active_positions_state(self):
        os.makedirs(os.path.dirname(ACTIVE_STATE_FILE), exist_ok=True)
        serializable = {}
        with self.pos_lock:
            for pos_key, pos in self.active_positions.items():
                serializable[pos_key] = dict(pos)
        try:
            with open(ACTIVE_STATE_FILE, mode="w", encoding="utf-8") as f:
                json.dump(serializable, f, indent=2)
        except Exception as e:
            log.warning(f"Active positions save error: {e}")
        sync_active_positions_to_google_sheet(serializable)

    def _check_historical_1m_breach_while_offline(self, pos: dict, today_str: str) -> tuple:
        sp_key = pos.get("spot_key", "")
        entry_t_str = _normalize_time_str(pos.get("entry_time", ""))
        if not sp_key or not entry_t_str:
            return None, None
        try:
            df_1m = fetch_intraday_candles(sp_key, 1)
            if df_1m.empty:
                return None, None
            entry_dt = datetime.strptime(f"{today_str} {entry_t_str[:8]}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            sub = df_1m[df_1m["timestamp"] >= entry_dt]
            if sub.empty:
                return None, None

            is_ce_dir = pos["side"] == "CE"
            sp_entry = float(pos.get("spot_entry", 0.0))
            sp_risk = float(pos.get("spot_risk", 0.0))
            sp_sl = float(pos.get("spot_sl", 0.0))
            sp_tgt = float(pos.get("spot_target", 0.0))
            trailed = bool(pos.get("trail_stage"))

            for _, bar in sub.iterrows():
                bh = float(bar["high"])
                bl = float(bar["low"])
                if not trailed and sp_entry > 0 and sp_risk > 0:
                    if (is_ce_dir and bh >= sp_entry + sp_risk) or (not is_ce_dir and bl <= sp_entry - sp_risk):
                        sp_sl = sp_entry
                        trailed = True
                        pos["spot_sl"] = sp_entry
                        pos["trail_stage"] = "1R+BRK"

                if sp_sl > 0 and ((is_ce_dir and bl <= sp_sl) or (not is_ce_dir and bh >= sp_sl)):
                    return self._classify_sl_exit_reason(pos), sp_sl
                if sp_tgt > 0 and ((is_ce_dir and bh >= sp_tgt) or (not is_ce_dir and bl <= sp_tgt)):
                    return "SPOT_TARGET_HIT", sp_tgt
        except Exception:
            pass
        return None, None

    def load_active_positions_state(self):
        data = {}
        if os.path.isfile(ACTIVE_STATE_FILE):
            try:
                with open(ACTIVE_STATE_FILE, mode="r", encoding="utf-8") as f:
                    data = json.load(f) or {}
            except Exception as e:
                log.warning(f"Local active positions read error: {e}")

        cloud_data = fetch_active_positions_from_google_sheet()
        if cloud_data:
            for k, v in cloud_data.items():
                if k not in data:
                    data[k] = v

        if not data:
            return

        try:
            now_ist = datetime.now(IST)
            today_str = now_ist.strftime("%Y-%m-%d")
            inst_keys = [pos["instrument_key"] for pos in data.values() if pos.get("instrument_key")]
            spot_keys = [pos["spot_key"] for pos in data.values() if pos.get("spot_key")]
            live_quotes = fetch_ltp_quote(list(dict.fromkeys(inst_keys + spot_keys)))
            immediate_exits = []

            with self.pos_lock:
                for pos_key, pos in data.items():
                    if pos.get("type") == "EQUITY_CASH":
                        continue

                    inst_key = pos["instrument_key"]
                    sp_key = pos.get("spot_key", "")
                    entry = float(pos["entry_price"])

                    curr_ltp = float(live_quotes.get(inst_key, {}).get("last_price", pos.get("last_ltp", entry)))
                    curr_spot = float(live_quotes.get(sp_key, {}).get("last_price", pos.get("last_spot", pos.get("spot_entry", 0.0))))
                    pos["last_ltp"] = curr_ltp
                    pos.setdefault("code_version", CODE_BUILD_TAG)
                    self._compute_fuel_and_dynamic_trail(pos, curr_ltp, curr_spot)

                    self.active_positions[pos_key] = pos
                    self.trade_counter = max(self.trade_counter, int(pos.get("trade_no", 0)), len(self.closed_trades))

                    hist_reason, hist_px = self._check_historical_1m_breach_while_offline(pos, today_str)
                    if hist_reason:
                        exit_px = hist_px if pos["type"] == "MCX_FUT" else curr_ltp
                        immediate_exits.append((pos_key, exit_px, hist_reason))
                        continue

                    is_ce_dir = pos["side"] == "CE"
                    sp_sl = float(pos.get("spot_sl", 0.0))
                    sp_tgt = float(pos.get("spot_target", 0.0))
                    if curr_spot > 0 and sp_tgt > 0 and ((is_ce_dir and curr_spot >= sp_tgt) or (not is_ce_dir and curr_spot <= sp_tgt)):
                        immediate_exits.append((pos_key, curr_ltp, "SPOT_TARGET_HIT"))
                    elif pos["type"] == "INDEX_OPT" and curr_ltp >= entry * (1.0 + OPTION_PROFIT_LOCK_PCT):
                        immediate_exits.append((pos_key, curr_ltp, "OPT_+65%_TARGET"))
                    elif curr_spot > 0 and sp_sl > 0 and ((is_ce_dir and curr_spot <= sp_sl) or (not is_ce_dir and curr_spot >= sp_sl)):
                        immediate_exits.append((pos_key, curr_ltp, self._classify_sl_exit_reason(pos)))

            for pos in list(self.active_positions.values()):
                self.subscribe_tick_instrument(pos["instrument_key"])
                if pos.get("spot_key"):
                    self.subscribe_tick_instrument(pos["spot_key"])

            for pos_key, exit_ltp, reason in immediate_exits:
                self.close_position_now(pos_key, exit_ltp, reason, now_ist)

            self.save_active_positions_state()
        except Exception as e:
            log.warning(f"Active positions restore error: {e}")

    def load_today_state_from_journal(self):
        restore_journal_from_google_sheet()
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(JOURNAL_FILE):
            return
        try:
            self.closed_trades = []
            self.day_pnl = 0.0
            self.daily_sl_counts = {idx: 0 for idx in INDICES}
            seen_today = set()
            for r in _read_journal_rows_safely(JOURNAL_FILE):
                d_str = _normalize_date_str(r.get("date"))
                if d_str == today_str:
                    sym = str(r.get("symbol", "")).strip().upper()
                    e_time = _normalize_time_str(r.get("entry_time"))
                    x_time = _normalize_time_str(r.get("exit_time"))
                    contract = str(r.get("contract", "")).strip()
                    dedup_k = (sym, e_time[:5], contract)
                    if dedup_k in seen_today:
                        continue
                    seen_today.add(dedup_k)

                    pnl_val = _safe_float(r.get("pnl"), 0.0)
                    t_no = _safe_int(r.get("trade_no"), len(self.closed_trades) + 1)
                    qty_v = _safe_int(r.get("qty"), 0)
                    units_v = _safe_int(r.get("pnl_units"), qty_v)
                    ep_v = _safe_float(r.get("entry_price"), 0.0)
                    xp_v = _safe_float(r.get("exit_price"), 0.0)
                    ex_reason = str(r.get("exit_reason", "")).strip()
                    self.closed_trades.append({
                        "trade_no": t_no, "date": d_str, "entry_time": e_time,
                        "exit_time": x_time, "symbol": sym,
                        "contract": contract, "side": str(r.get("side", "")).strip(),
                        "qty": qty_v, "pnl_units": units_v,
                        "entry_price": ep_v, "exit_price": xp_v,
                        "peak_price": _safe_float(r.get("peak_price"), max(ep_v, xp_v)),
                        "max_r": _safe_float(r.get("max_r"), 0.0),
                        "points": _safe_float(r.get("points"), 0.0),
                        "sl": _safe_float(r.get("sl"), 0.0), "target": _safe_float(r.get("target"), 0.0),
                        "exit_reason": ex_reason, "gross_pnl": _safe_float(r.get("gross_pnl"), 0.0),
                        "brokerage": _safe_float(r.get("brokerage"), 0.0), "taxes_other": _safe_float(r.get("taxes_other"), 0.0),
                        "charges": _safe_float(r.get("charges"), 0.0), "pnl": pnl_val,
                        "day_pnl": _safe_float(r.get("day_pnl"), 0.0), "setup": r.get("setup", ""),
                        "code_version": str(r.get("code_version", "")).strip() or CODE_BUILD_TAG,
                    })
                    self.day_pnl = round(self.day_pnl + pnl_val, 2)
                    self.trade_counter = max(self.trade_counter, t_no)
                    if sym in self.daily_sl_counts and ex_reason in ("SPOT_SL_HIT", "TIGHT_SL_HIT"):
                        self.daily_sl_counts[sym] += 1

            self.closed_trades.sort(key=lambda x: (_normalize_time_str(x["entry_time"]), x["trade_no"]))
            for idx_n, tr in enumerate(self.closed_trades, start=1):
                tr["trade_no"] = idx_n
            self.trade_counter = max(self.trade_counter, len(self.closed_trades))

            if self.closed_trades:
                for t in self.closed_trades:
                    try:
                        ex_dt = datetime.strptime(f"{today_str} {t['exit_time']}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
                        strat_k = map_setup_to_strategy(t.get("setup", ""))
                        pk = f"{t['symbol']}__{strat_k}"
                        self.last_exit_ts[pk] = max(self.last_exit_ts.get(pk, 0.0), ex_dt.timestamp())
                    except Exception:
                        pass
                log.info(f"[STATE LOADED] {len(self.closed_trades)} today's trade(s) loaded | Net PnL: ₹{self.day_pnl:+.2f}")
        except Exception as e:
            log.warning(f"Today state load warning: {e}")

    def init_websocket_streamer(self):
        if not HAS_UPSTOX_SDK or self.streamer is not None:
            return
        try:
            configuration = upstox_client.Configuration()
            configuration.access_token = UPSTOX_ACCESS_TOKEN
            api_client = upstox_client.ApiClient(configuration)
            self.streamer = upstox_client.MarketDataStreamerV3(api_client)
            self.streamer.auto_reconnect(True, 5, 20)

            def on_open(*args):
                self.ws_connected = True
                with self.pos_lock:
                    opt_keys = [p["instrument_key"] for p in self.active_positions.values()]
                    sp_keys = [p["spot_key"] for p in self.active_positions.values() if p.get("spot_key")]
                    active_keys = list(dict.fromkeys(opt_keys + sp_keys))
                if active_keys:
                    self.streamer.subscribe(active_keys, "ltpc")
                    self.subscribed_keys.update(active_keys)

            def on_message(message):
                try:
                    data = json.loads(message) if isinstance(message, str) else message
                    for inst_key, feed_obj in data.get("feeds", {}).items():
                        full_feed = feed_obj.get("fullFeed", {})
                        ltpc = (
                            feed_obj.get("ltpc")
                            or full_feed.get("marketFF", {}).get("ltpc")
                            or full_feed.get("indexFF", {}).get("ltpc")
                            or feed_obj.get("firstLevelWithGreeks", {}).get("ltpc")
                        )
                        if ltpc and "ltp" in ltpc and float(ltpc["ltp"]) > 0:
                            self.on_tick_price(inst_key, float(ltpc["ltp"]))
                except Exception:
                    pass

            def on_close(*args):
                self.ws_connected = False

            self.streamer.on("open", on_open)
            self.streamer.on("message", on_message)
            self.streamer.on("close", on_close)
            threading.Thread(target=self.streamer.connect, daemon=True).start()
        except Exception:
            pass

    def subscribe_tick_instrument(self, instrument_key: str):
        if not HAS_UPSTOX_SDK or not instrument_key:
            return
        self.subscribed_keys.add(instrument_key)
        if not self.streamer:
            self.init_websocket_streamer()
        elif self.ws_connected:
            try:
                self.streamer.subscribe([instrument_key], "ltpc")
            except Exception:
                pass

    def unsubscribe_tick_instrument_if_unused(self, instrument_key: str):
        if not instrument_key:
            return
        with self.pos_lock:
            still_used = any(
                p["instrument_key"] == instrument_key or p.get("spot_key") == instrument_key
                for p in self.active_positions.values()
            )
            no_active = len(self.active_positions) == 0

        if not still_used:
            self.subscribed_keys.discard(instrument_key)
            if self.streamer and self.ws_connected:
                try:
                    self.streamer.unsubscribe([instrument_key])
                except Exception:
                    pass

        if no_active and self.streamer:
            try:
                self.streamer.disconnect()
            except Exception:
                pass
            self.streamer = None
            self.ws_connected = False

    def on_tick_price(self, instrument_key: str, ltp: float):
        norm_key = instrument_key.replace(":", "|")
        exits_to_run = []
        needs_save = False

        with self.pos_lock:
            for pos_key, pos in self.active_positions.items():
                opt_match = pos["instrument_key"].replace(":", "|") == norm_key
                spot_match = pos.get("spot_key", "").replace(":", "|") == norm_key

                if opt_match:
                    pos["last_ltp"] = ltp
                    if self._compute_fuel_and_dynamic_trail(pos, ltp, None):
                        needs_save = True
                    if pos["type"] == "INDEX_OPT" and ltp >= float(pos["entry_price"]) * (1.0 + OPTION_PROFIT_LOCK_PCT):
                        exits_to_run.append((pos_key, ltp, "OPT_+65%_TARGET"))

                if spot_match:
                    if self._compute_fuel_and_dynamic_trail(pos, pos.get("last_ltp", pos["entry_price"]), ltp):
                        needs_save = True
                    is_ce_dir = pos["side"] == "CE"
                    sp_sl = float(pos.get("spot_sl", 0.0))
                    sp_tgt = float(pos.get("spot_target", 0.0))
                    exit_opt_ltp = float(pos.get("last_ltp", pos["entry_price"]))

                    if sp_tgt > 0 and ((is_ce_dir and ltp >= sp_tgt) or (not is_ce_dir and ltp <= sp_tgt)):
                        exits_to_run.append((pos_key, exit_opt_ltp, "SPOT_TARGET_HIT"))
                    elif sp_sl > 0 and ((is_ce_dir and ltp <= sp_sl) or (not is_ce_dir and ltp >= sp_sl)):
                        exits_to_run.append((pos_key, exit_opt_ltp, self._classify_sl_exit_reason(pos)))

        if needs_save and not exits_to_run:
            self.save_active_positions_state()

        for pos_key, exit_ltp, reason in exits_to_run:
            with self.pos_lock:
                p_ref = self.active_positions.get(pos_key)
            if p_ref:
                q_fresh = fetch_ltp_quote([p_ref["instrument_key"]]).get(p_ref["instrument_key"], {})
                if q_fresh.get("last_price"):
                    exit_ltp = float(q_fresh["last_price"])
            self.close_position_now(pos_key, exit_ltp, reason, datetime.now(IST))

    def init_contracts(self):
        for idx, cfg in INDICES.items():
            fut_info = get_active_future_contract(idx)
            self.fut_contracts[idx] = fut_info
            if cfg["type"] == "MCX_FUT":
                ik = fut_info.get("instrument_key", "")
                cfg["spot_key"] = ik
                cfg["lot_size"] = fut_info.get("lot_size", 1)
                cfg["pnl_multiplier"] = fut_info.get("pnl_multiplier", cfg["lot_size"])
                cfg["freeze_qty"] = fut_info.get("freeze_quantity", 10000)
                cfg["tick_size"] = fut_info.get("tick_size", 0.05)
                cfg["step"] = 0
                if ik:
                    self.mcx_warmup_15m[idx] = fetch_historical_warmup_candles(ik, 15, days_back=4)
            else:
                opt_specs = get_dynamic_option_specs(cfg["spot_key"])
                self.expiries[idx] = opt_specs["expiries"]
                cfg["lot_size"] = opt_specs["lot_size"]
                cfg["pnl_multiplier"] = opt_specs["lot_size"]
                cfg["freeze_qty"] = opt_specs["freeze_quantity"]
                cfg["tick_size"] = opt_specs["tick_size"]
                cfg["step"] = opt_specs["step"]

    def get_smart_expiry(self, idx: str, now_ist: datetime) -> tuple:
        valid_exps = self.expiries.get(idx, [])
        if not valid_exps:
            return "", False
        nearest = valid_exps[0]
        is_today_exp = nearest == now_ist.strftime("%Y-%m-%d")
        if is_today_exp and len(valid_exps) > 1:
            return valid_exps[1], False
        return nearest, is_today_exp

    def is_within_trade_window(self, idx: str, now_ist: datetime) -> bool:
        hhmm = now_ist.strftime("%H:%M")
        if INDICES[idx]["type"] == "MCX_FUT":
            if not self.session_sched.get("mcx_open", True):
                return False
            if self.session_sched.get("is_muhurat"):
                return self.session_sched["mcx_start"] <= hhmm <= self.session_sched["mcx_end"]
            return any(st <= hhmm <= en for st, en in MCX_WINDOWS)

        if not self.session_sched.get("nse_open", True):
            return False
        if self.session_sched.get("is_muhurat"):
            return self.session_sched["nse_start"] <= hhmm <= self.session_sched["nse_end"]
        return any(st <= hhmm <= en for st, en in INDEX_WINDOWS)

    def analyze_pcr_and_oi_walls(self, idx: str, spot: float, chain: list) -> float:
        """Tracks live PCR, Call OI changes, and Put OI changes to detect Bull/Bear Traps & Reversals."""
        if not chain:
            return 1.0
        total_pe_oi = sum(float(r.get("put_options", {}).get("market_data", {}).get("oi", 0)) for r in chain)
        total_ce_oi = sum(float(r.get("call_options", {}).get("market_data", {}).get("oi", 0)) for r in chain)
        pcr = round(total_pe_oi / total_ce_oi, 3) if total_ce_oi > 0 else 1.0
        if self.open_pcr[idx] is None:
            self.open_pcr[idx] = pcr
        hist = self.pcr_history[idx]
        if not hist or hist[-1] != round(pcr, 2):
            hist.append(round(pcr, 2))

        prev = self.prev_chain_oi.get(idx)
        if prev is not None:
            self.latest_oi_delta[idx] = {
                "pcr_delta": round(pcr - prev["pcr"], 4),
                "ce_chg": total_ce_oi - prev["ce_oi"],
                "pe_chg": total_pe_oi - prev["pe_oi"],
            }
        else:
            self.latest_oi_delta[idx] = {"pcr_delta": 0.0, "ce_chg": 0.0, "pe_chg": 0.0}

        self.prev_chain_oi[idx] = {"pcr": pcr, "ce_oi": total_ce_oi, "pe_oi": total_pe_oi}
        return round(pcr, 2)

    def get_performance_summary_lines(self, now_ist: datetime, live_mtm: float) -> list:
        today_str = now_ist.strftime("%Y-%m-%d")
        curr_year, curr_week, _ = now_ist.isocalendar()
        curr_month_prefix = now_ist.strftime("%Y-%m")

        past_rows = []
        for r in _read_journal_rows_safely(JOURNAL_FILE):
            try:
                d_str = _normalize_date_str(r.get("date"))
                if not d_str or d_str == today_str:
                    continue
                d_obj = datetime.strptime(d_str, "%Y-%m-%d")
                y_iso, w_iso, _ = d_obj.isocalendar()
                past_rows.append({"date": d_str, "year": y_iso, "week": w_iso, "pnl": _safe_float(r.get("pnl"), 0.0)})
            except Exception:
                continue

        today_fo = [t for t in self.closed_trades if t.get("symbol") in INDICES]
        d_tot = len(today_fo)
        d_wins = sum(1 for x in today_fo if x["pnl"] > 0)
        d_wr = int(round((d_wins / d_tot) * 100.0)) if d_tot > 0 else 0
        d_net = round(sum(x["pnl"] for x in today_fo), 2)

        def combine_period(sub):
            tot = len(sub) + d_tot
            wins = sum(1 for x in sub if x["pnl"] > 0) + d_wins
            wr = int(round((wins / tot) * 100.0)) if tot > 0 else 0
            net = round(sum(x["pnl"] for x in sub) + d_net + live_mtm, 2)
            return tot, wr, net

        w_tot, w_wr, w_live = combine_period([r for r in past_rows if r["year"] == curr_year and r["week"] == curr_week])
        m_tot, m_wr, m_live = combine_period([r for r in past_rows if r["date"].startswith(curr_month_prefix)])
        y_tot, y_wr, y_live = combine_period([r for r in past_rows if r["year"] == curr_year])
        d_live = round(d_net + live_mtm, 2)

        return [
            f"• <b>Daily:</b> <b>₹{d_live:+,.2f}</b> ({d_tot}T | {d_wr}% Win)",
            f"• <b>Weekly:</b> <b>₹{w_live:+,.2f}</b> ({w_tot}T | {w_wr}% Win)",
            f"• <b>Monthly:</b> <b>₹{m_live:+,.2f}</b> ({m_tot}T | {m_wr}% Win)",
            f"• <b>Yearly:</b> <b>₹{y_live:+,.2f}</b> ({y_tot}T | {y_wr}% Win)",
        ]

    def render_live_dashboard(self, hhmm: str):
        with self.dashboard_lock:
            now_ist = datetime.now(IST)
            self.dashboard_pulse = not self.dashboard_pulse
            if "CLOSED" in self.bot_status_text or "STOPPED" in self.bot_status_text:
                status_header = f"🔴 <b>{self.bot_status_text}</b>"
            elif "STANDBY" in self.bot_status_text:
                status_header = f"🟠 <b>{self.bot_status_text}</b>"
            else:
                pulse_dot = "🟢" if self.dashboard_pulse else "⚪"
                status_header = f"{pulse_dot} <b>BOT LIVE</b>"

            mode_prefix = "PAPER" if PAPER_MODE else "LIVE"
            mode_badge = f"<code>{mode_prefix} • {ENGINE_VERSION}</code>"

            with self.pos_lock:
                active_snap = sorted(self.active_positions.values(), key=lambda x: x["trade_no"])

            live_mtm = 0.0
            idx_live_mtm = 0.0
            mcx_live_mtm = 0.0
            for pos in active_snap:
                ltp = pos.get("last_ltp", pos["entry_price"])
                is_short = pos["tx_side"] == "SELL"
                est_c = float(pos.get("est_charges", 45.0 if pos["type"] == "MCX_FUT" else 65.0))
                eff_u = int(pos.get("pnl_units", pos["qty"]))
                pts = round((pos["entry_price"] - ltp) if is_short else (ltp - pos["entry_price"]), 2)
                pos_mtm = round((pts * eff_u) - est_c, 2)
                live_mtm += pos_mtm
                if pos["type"] == "MCX_FUT":
                    mcx_live_mtm += pos_mtm
                else:
                    idx_live_mtm += pos_mtm
            live_mtm = round(live_mtm, 2)

            fo_closed = [t for t in self.closed_trades if t.get("symbol") in INDICES]
            idx_closed = [t for t in fo_closed if INDICES.get(t.get("symbol"), {}).get("type") == "INDEX_OPT"]
            mcx_closed = [t for t in fo_closed if INDICES.get(t.get("symbol"), {}).get("type") == "MCX_FUT"]

            realized_pnl = round(sum(float(t["pnl"]) for t in fo_closed), 2)
            total_net_pnl = round(realized_pnl + live_mtm, 2)
            wins = sum(1 for x in fo_closed if x["pnl"] > 0)
            losses = sum(1 for x in fo_closed if x["pnl"] <= 0)
            wr_pct = int(round((wins / len(fo_closed)) * 100.0)) if fo_closed else 0
            day_icon = "🟢" if total_net_pnl >= 0 else "🔴"

            idx_net = round(sum(float(t["pnl"]) for t in idx_closed) + idx_live_mtm, 2)
            idx_wins = sum(1 for x in idx_closed if x["pnl"] > 0)
            idx_wr = int(round((idx_wins / len(idx_closed)) * 100.0)) if idx_closed else 0
            idx_icon = "🟢" if idx_net >= 0 else "🔴"

            mcx_net = round(sum(float(t["pnl"]) for t in mcx_closed) + mcx_live_mtm, 2)
            mcx_wins = sum(1 for x in mcx_closed if x["pnl"] > 0)
            mcx_wr = int(round((mcx_wins / len(mcx_closed)) * 100.0)) if mcx_closed else 0
            mcx_icon = "🟢" if mcx_net >= 0 else "🔴"

            lines = [
                f"{status_header}  |  <code>{hhmm} IST</code>  |  {mode_badge}",
                f"────────────────────────────",
                f"💼 <b>Day Net P&amp;L:</b> {day_icon} <b>₹{total_net_pnl:+,.2f}</b>",
                f"• Realized: <b>₹{realized_pnl:+,.2f}</b>  |  Live MTM: <b>₹{live_mtm:+,.2f}</b>",
                f"• Trades: <b>{len(fo_closed)}</b> ({wins}W / {losses}L)  |  Win Rate: <b>{wr_pct}%</b>",
                f"• 📈 <b>Index P&amp;L:</b> {idx_icon} <b>₹{idx_net:+,.2f}</b> ({len(idx_closed)}T | {idx_wr}% Win)",
                f"• 🛢️ <b>MCX P&amp;L:</b> {mcx_icon} <b>₹{mcx_net:+,.2f}</b> ({len(mcx_closed)}T | {mcx_wr}% Win)",
            ]

            if active_snap:
                lines.extend(["", f"🔥 <b>OPEN POSITIONS ({len(active_snap)})</b>"])
                for pos in active_snap:
                    ltp = pos.get("last_ltp", pos["entry_price"])
                    peak_px = float(pos.get("peak_price", ltp))
                    max_r = float(pos.get("max_r", 0.0))
                    is_short = pos["tx_side"] == "SELL"
                    est_c = float(pos.get("est_charges", 45.0 if pos["type"] == "MCX_FUT" else 65.0))
                    eff_u = int(pos.get("pnl_units", pos["qty"]))
                    pts_diff = round((pos["entry_price"] - ltp) if is_short else (ltp - pos["entry_price"]), 2)
                    pnl = round((pts_diff * eff_u) - est_c, 2)
                    trail_tag = f" | 🛡️<code>{pos['trail_stage']}</code>" if pos.get("trail_stage") else ""
                    p_icon = "🟢" if pnl >= 0 else "🔴"
                    sp_now = float(pos.get("last_spot", pos.get("spot_entry", 0.0)))
                    sp_entry = float(pos.get("spot_entry", 0.0))
                    sp_risk = float(pos.get("spot_risk", 0.0))
                    sp_1r = round(sp_entry + sp_risk, 2) if pos["side"] == "CE" else round(sp_entry - sp_risk, 2)
                    sp_sl = float(pos.get("spot_sl", 0.0))
                    sp_tgt = float(pos.get("spot_target", 0.0))
                    fuel_pct = int(pos.get("fuel_score", 50))
                    ap_sc = pos.get("apex_score", "-")
                    lines.extend([
                        f"• <b>#{pos['trade_no']} {pos['symbol']}</b> <code>{pos['strike']} {pos['display_side']}</code> (<code>1 Lot = {pos['qty']} Qty</code> | Apex:<code>{ap_sc}</code>){trail_tag}",
                        f"  In: <b>₹{pos['entry_price']:.2f}</b> ({pos['entry_time'][:5]}) → LTP: <b>₹{ltp:.2f}</b> | Peak: <b>₹{peak_px:.2f}</b> (<code>1:{max_r:.1f}R</code>) | Net: {p_icon} <b>₹{pnl:+,.2f}</b>",
                        f"  Ref: <code>{sp_now:.2f}</code> | SL: <code>{sp_sl:.2f}</code> | 1R: <code>{sp_1r:.2f}</code> | Tgt: <code>{sp_tgt:.2f}</code> | Fuel: <code>{fuel_pct}%</code>",
                    ])

            lines.extend(["", f"📒 <b>TODAY'S CLOSED TRADES</b>"])
            if fo_closed:
                for t in sorted(fo_closed, key=lambda x: x["trade_no"]):
                    icon = "✅" if t["pnl"] >= 0 else "❌"
                    eff_u = int(t.get("pnl_units") or t["qty"])
                    pk_p = float(t.get("peak_price", max(t["entry_price"], t["exit_price"])))
                    mx_r = float(t.get("max_r", 0.0))
                    ver_short = str(t.get("code_version", "")).split(" ")[0]
                    lines.extend([
                        f"• <b>#{t['trade_no']} {t['symbol']}</b> <code>{t['contract']} {t['side']}</code>  {icon} Net <b>₹{t['pnl']:+,.2f}</b>",
                        f"  {t['entry_time'][:5]}→{t['exit_time'][:5]} | In: ₹{t['entry_price']:.2f} → Exit: ₹{t['exit_price']:.2f} | Peak: ₹{pk_p:.2f} (<code>1:{mx_r:.1f}R</code>)",
                        f"  PnL: {t['points']:.2f} pt × {eff_u} = ₹{t['gross_pnl']:+,.0f} | <i>{t['exit_reason']}</i> [<code>{ver_short}</code>]",
                    ])
            else:
                lines.append("<i>No closed trades yet today.</i>")

            lines.extend(["", f"📡 <b>INDICES SPOT LIVE (5m SPOT VWAP • 1 LOT • 09:15-10:30 &amp; 13:00-15:00)</b>"])
            for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"):
                s = self.last_summaries.get(idx)
                if s:
                    lines.append(
                        f"• <b>{s['idx']}:</b> <code>{s['spot']}</code> (VWAP <code>{s['vwap']}</code>) | PCR <b>{s['pcr']:.2f}</b> | <code>{s['short_status']}</code>"
                    )

            lines.extend(["", f"🛢️ <b>MCX MINI LIVE (15m VWAP + 1H SENTIMENT • 1 MINI LOT • 09:00-23:00)</b>"])
            for idx in ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER"):
                s = self.last_summaries.get(idx)
                if s:
                    lines.append(
                        f"• <b>{s['idx']}:</b> <code>{s['spot']}</code> (VWAP <code>{s['vwap']}</code>) | ATR {s['atr']:.1f} | <code>{s['short_status']}</code>"
                    )

            lines.extend(["", f"📊 <b>PERFORMANCE SUMMARY (NET ₹)</b>"])
            lines.extend(self.get_performance_summary_lines(now_ist, live_mtm))

            new_msg_id = upsert_telegram_dashboard("\n".join(lines), self.dashboard_msg_id)
            if new_msg_id and new_msg_id != self.dashboard_msg_id:
                self.dashboard_msg_id = new_msg_id
                save_dashboard_id(new_msg_id)

    def start_heartbeat_thread(self):
        def _pulse_loop():
            while not self.stop_requested:
                time.sleep(DASHBOARD_PULSE_SEC)
                if self.stop_requested or not self.dashboard_msg_id:
                    continue
                if "CLOSED" in self.bot_status_text or "STOPPED" in self.bot_status_text:
                    break
                try:
                    with self.pos_lock:
                        opt_keys = [p["instrument_key"] for p in self.active_positions.values()]
                        trk_keys = [t["instrument_key"] for t in self.post_exit_trackers.values() if t.get("instrument_key")]
                    spot_keys = [cfg["spot_key"] for cfg in INDICES.values() if cfg.get("spot_key")]
                    all_live_keys = list(dict.fromkeys(opt_keys + trk_keys + spot_keys))

                    quotes = fetch_ltp_quote(all_live_keys)
                    needs_save = False
                    if quotes:
                        for idx, cfg in INDICES.items():
                            sk = cfg.get("spot_key")
                            if sk and quotes.get(sk, {}).get("last_price"):
                                ltp_val = float(quotes[sk]["last_price"])
                                self.latest_spot_ltp[idx] = ltp_val
                                if idx in self.last_summaries:
                                    self.last_summaries[idx]["spot"] = round(ltp_val, 2) if ltp_val < 1000 else int(round(ltp_val))

                        with self.pos_lock:
                            for pos in self.active_positions.values():
                                q_opt = quotes.get(pos["instrument_key"], {})
                                if q_opt.get("last_price"):
                                    pos["last_ltp"] = float(q_opt["last_price"])
                                sp_val = self.latest_spot_ltp.get(pos["symbol"])
                                if self._compute_fuel_and_dynamic_trail(pos, pos["last_ltp"], sp_val):
                                    needs_save = True

                        self._update_post_exit_peaks(quotes)

                    if needs_save:
                        self.save_active_positions_state()

                    self.render_live_dashboard(datetime.now(IST).strftime("%H:%M"))
                except Exception:
                    pass

        threading.Thread(target=_pulse_loop, daemon=True).start()

    def close_position_now(self, pos_key: str, ltp: float, exit_reason: str, now_ist: datetime):
        with self.pos_lock:
            pos = self.active_positions.get(pos_key)
            if not pos or pos.get("status") == "EXIT_PENDING":
                return
            pos["status"] = "EXIT_PENDING"
            pos["exit_reason_pending"] = str(exit_reason)
            pos["exit_requested_at"] = now_ist.isoformat()
            pos_snapshot = dict(pos)
        self.save_active_positions_state()

        pos = pos_snapshot
        self._compute_fuel_and_dynamic_trail(pos, ltp, pos.get("last_spot"))
        idx = pos["symbol"]
        self.last_exit_ts[pos_key] = time.time()

        if exit_reason in ("SPOT_SL_HIT", "TIGHT_SL_HIT") and idx in self.daily_sl_counts:
            self.daily_sl_counts[idx] += 1

        if not str(exit_reason).startswith("OPP_ARM_"):
            if pos["type"] == "MCX_FUT":
                self.vwap_mcx_15m.armed_setup[idx] = None
                self.vwap_mcx_15m.pending_entry[idx] = None
            else:
                self.vwap_maru_5m.armed_setup[idx] = None
                self.vwap_maru_5m.pending_entry[idx] = None

        df_curr = self.latest_dfs.get(idx)
        if df_curr is not None and not df_curr.empty:
            self.last_exit_candle_ts[pos_key] = str(df_curr["timestamp"].iloc[-1])

        is_short = pos["tx_side"] == "SELL"
        close_side = "BUY" if is_short else "SELL"
        order_res = place_marketable_limit_order(
            pos["instrument_key"], pos["qty"], close_side, ltp,
            pos.get("tick_size", 0.05),
        )
        if order_res.get("status") != "success":
            with self.pos_lock:
                current = self.active_positions.get(pos_key)
                if current:
                    current["status"] = "EXIT_PENDING"
                    current["exit_order_status"] = order_res.get("status", "unknown")
                    current["exit_order_message"] = str(order_res.get("message", ""))[:500]
            self.save_active_positions_state()
            log.error(
                "[EXIT NOT CONFIRMED] %s remains EXIT_PENDING; reason=%s response=%s",
                pos_key, exit_reason, order_res,
            )
            notify(
                f"\n⚠️ <b>EXIT NOT CONFIRMED • {pos['symbol']}</b>\n"
                f"Position <code>{pos_key}</code> retained as <b>EXIT_PENDING</b>. "
                "Broker reconciliation required; no completed trade recorded."
            )
            return

        fill_exit = float(order_res["fill_price"])
        filled_qty = int(order_res.get("filled_quantity", 0))
        if filled_qty != int(pos["qty"]):
            with self.pos_lock:
                current = self.active_positions.get(pos_key)
                if current:
                    current["status"] = "EXIT_PENDING"
            self.save_active_positions_state()
            log.critical(
                "[EXIT QUANTITY MISMATCH] %s requested=%s filled=%s; manual reconciliation required",
                pos_key, pos["qty"], filled_qty,
            )
            return

        with self.pos_lock:
            current = self.active_positions.get(pos_key)
            if not current or current.get("status") != "EXIT_PENDING":
                log.critical("[EXIT STATE ERROR] %s changed during broker execution", pos_key)
                return
            self.active_positions.pop(pos_key, None)
        self.unsubscribe_tick_instrument_if_unused(pos["instrument_key"])
        if pos.get("spot_key"):
            self.unsubscribe_tick_instrument_if_unused(pos["spot_key"])
        self.save_active_positions_state()

        eff_units = float(pos.get("pnl_units", pos["qty"]))
        pts = round((pos["entry_price"] - fill_exit) if is_short else (fill_exit - pos["entry_price"]), 2)
        gross_pnl = round(pts * eff_units, 2)

        buy_px = fill_exit if is_short else pos["entry_price"]
        sell_px = pos["entry_price"] if is_short else fill_exit
        ch_info = fetch_exact_trade_charges(pos["instrument_key"], buy_px, sell_px, int(eff_units), pos["type"])
        net_pnl = round(gross_pnl - ch_info["total"], 2)

        self.day_pnl = round(self.day_pnl + net_pnl, 2)
        peak_px = float(pos.get("peak_price", max(pos["entry_price"], fill_exit)))
        max_r = float(pos.get("max_r", 0.0))

        with self.pos_lock:
            self.post_exit_trackers[idx] = {
                "trade_no": pos["trade_no"],
                "symbol": idx,
                "instrument_key": pos["instrument_key"],
                "tx_side": pos["tx_side"],
                "entry_price": float(pos["entry_price"]),
                "r_unit": float(pos.get("r_unit", 1.0)),
                "peak_price": peak_px,
                "max_r": max_r,
            }

        trade_ver = pos.get("code_version", CODE_BUILD_TAG)
        exit_time_str = now_ist.strftime("%H:%M:%S")
        journal_entry = {
            "trade_no": pos["trade_no"], "date": now_ist.strftime("%Y-%m-%d"),
            "entry_time": _normalize_time_str(pos.get("entry_time", "")), "exit_time": exit_time_str,
            "symbol": idx, "contract": str(pos["strike"]), "side": pos["display_side"],
            "qty": pos["qty"], "pnl_units": int(eff_units),
            "entry_price": pos["entry_price"], "exit_price": fill_exit,
            "peak_price": peak_px, "max_r": max_r,
            "points": pts, "sl": pos["spot_sl"], "target": pos.get("spot_target", 0.0), "exit_reason": exit_reason,
            "gross_pnl": gross_pnl, "brokerage": ch_info["brokerage"],
            "taxes_other": ch_info["taxes_other"], "charges": ch_info["total"],
            "pnl": net_pnl, "day_pnl": self.day_pnl, "setup": pos["setup_name"],
            "code_version": trade_ver,
        }
        self.closed_trades.append(journal_entry)
        record_trade_journal(journal_entry)
        icon = "✅" if net_pnl >= 0 else "❌"
        notify(
            f"\n{icon} <b>EXIT #{pos['trade_no']} • {idx}</b> ({pos['setup_name']})\n"
            f"📊 <b>Exit:</b> ₹{fill_exit:.2f} | <b>Peak:</b> ₹{peak_px:.2f} (<code>1:{max_r:.1f}R</code>) | <b>Net P&amp;L:</b> <b>₹{net_pnl:+,.2f}</b> | <i>{exit_reason}</i>\n"
            f"🏷️ <b>Build:</b> <code>{trade_ver}</code>\n"
        )
        self.render_live_dashboard(now_ist.strftime("%H:%M"))

    def can_trigger_strategy(self, idx: str, strat_key: str, curr_candle_ts: str) -> bool:
        cb_blocked, _ = self._is_circuit_breaker_tripped(idx)
        if cb_blocked:
            return False
        pos_key = f"{idx}__{strat_key}"
        with self.pos_lock:
            if pos_key in self.active_positions:
                return False
        sec_since = time.time() - self.last_exit_ts.get(pos_key, 0.0)
        if sec_since < REENTRY_COOLDOWN_SEC:
            return False
        if curr_candle_ts and curr_candle_ts == self.last_exit_candle_ts.get(pos_key, ""):
            return False
        return True

    def evaluate_instrument(self, idx: str, cfg: dict, now_ist: datetime):
        is_mcx = cfg["type"] == "MCX_FUT"
        tf_mins = int(cfg.get("tf_mins", 15 if is_mcx else 5))

        base_key = cfg.get("spot_key", "")
        raw_df = fetch_intraday_candles(base_key, 1) if base_key else pd.DataFrame()
        if raw_df.empty:
            return None

        df_1m = add_full_indicators(raw_df, with_1h_sentiment=False, fut_vol_df=None)
        self.latest_dfs[idx] = df_1m

        curr_1m = df_1m.iloc[-1]
        spot_now = float(curr_1m["close"])
        self.latest_spot_ltp[idx] = spot_now
        vwap_1m = float(curr_1m["vwap"])
        atr14_1m = max(float(curr_1m["atr14"]), cfg.get("tick_size", 0.05) * 2)
        vol_ratio_1m = float(curr_1m["vol_ratio"])

        apex_live_score = 50
        if self.micro is not None:
            try:
                self.micro.on_tick(idx, spot_now, volume=float(curr_1m["volume"]), oi=float(curr_1m["oi"]), ts_sec=now_ist.timestamp())
                v_probe = self.micro.evaluate_signal(idx, "CE", spot_now, atr14_1m)
                apex_live_score = int(v_probe.get("score", 50))
            except Exception:
                apex_live_score = 50

        chain, active_expiry, is_today_exp = [], "", False
        pcr = 0.0
        if not is_mcx:
            active_expiry, is_today_exp = self.get_smart_expiry(idx, now_ist)
            chain = fetch_option_chain(cfg["spot_key"], active_expiry)
            pcr = self.analyze_pcr_and_oi_walls(idx, spot_now, chain)
            if self.live_intel is not None:
                self.live_intel.evaluate_and_track(
                    idx=idx,
                    spot=spot_now,
                    vwap=vwap_1m,
                    atr_1m=atr14_1m,
                    vol_ratio=vol_ratio_1m,
                    df_1m=df_1m,
                    chain=chain,
                    lot_size=int(cfg.get("lot_size", 1)),
                    step=int(cfg.get("step", 50)),
                    apex_score=apex_live_score,
                    now_ist=now_ist,
                )

        warmup_df = self.mcx_warmup_15m.get(idx) if is_mcx else None
        df_tf = build_resampled_tf_df(df_1m, tf_mins=tf_mins, warmup_df=warmup_df, with_1h_sentiment=is_mcx)
        self.latest_tf_dfs[idx] = df_tf

        if idx not in self.replayed_today_symbols and not df_tf.empty:
            self.replayed_today_symbols.add(idx)
            if is_mcx:
                self.vwap_mcx_15m.replay_today_completed_bars(idx, df_tf, cfg.get("tick_size", 0.05))
            else:
                self.vwap_maru_5m.replay_today_completed_bars(idx, df_tf, cfg.get("tick_size", 0.05))

        is_whipsaw, whipsaw_lbl = is_vwap_whipsaw_chop(df_tf, is_mcx_15m=is_mcx)

        in_window = self.is_within_trade_window(idx, now_ist)
        if not in_window:
            if is_mcx:
                self.vwap_mcx_15m.armed_setup[idx] = None
                self.vwap_mcx_15m.pending_entry[idx] = None
            else:
                self.vwap_maru_5m.armed_setup[idx] = None
                self.vwap_maru_5m.pending_entry[idx] = None
            with self.pos_lock:
                open_cnt = sum(1 for p in self.active_positions.values() if p["symbol"] == idx)
            slot_txt = "09:00-23:00" if is_mcx else "09:15-10:30|13:00-15:00"
            st_lbl = f"ACTIVE({open_cnt}) | SLOT {slot_txt}" if open_cnt > 0 else f"SLOT {slot_txt}"
            return {
                "idx": idx, "is_mcx": is_mcx,
                "spot": round(spot_now, 2) if spot_now < 1000 else int(round(spot_now)),
                "vwap": round(vwap_1m, 2) if vwap_1m < 1000 else int(round(vwap_1m)),
                "pcr": pcr, "vol_ratio": vol_ratio_1m, "atr": round(atr14_1m, 1),
                "short_status": st_lbl,
            }

        strat_key = "15M_MCX_VWAP" if is_mcx else "5M_VWAP_MARU"
        pos_key = f"{idx}__{strat_key}"
        with self.pos_lock:
            open_pos_ref = self.active_positions.get(pos_key)
            has_open_pos = open_pos_ref is not None
            open_pos_side = open_pos_ref["side"] if open_pos_ref else None
            open_pos_entry_t = open_pos_ref.get("entry_time", "") if open_pos_ref else ""

        if is_mcx:
            sig = self.vwap_mcx_15m.evaluate_fut_tick_and_15m_bars(
                idx=idx,
                live_fut=spot_now,
                df_15m=df_tf,
                is_whipsaw=is_whipsaw,
                whipsaw_lbl=whipsaw_lbl,
                has_open_position=has_open_pos,
                open_pos_side=open_pos_side,
                open_pos_entry_time=open_pos_entry_t,
                tick_size=cfg.get("tick_size", 0.05),
                pnl_mult=int(cfg.get("pnl_multiplier", 1)),
                now_ist=now_ist,
            )
        else:
            sig = self.vwap_maru_5m.evaluate_spot_tick_and_5m_bars(
                idx=idx,
                live_spot=spot_now,
                df_5m=df_tf,
                is_whipsaw=is_whipsaw,
                whipsaw_lbl=whipsaw_lbl,
                has_open_position=has_open_pos,
                open_pos_side=open_pos_side,
                open_pos_entry_time=open_pos_entry_t,
                tick_size=cfg.get("tick_size", 0.05),
            )

        if sig["action"] == "EXIT_OPP_ARM" and has_open_pos:
            with self.pos_lock:
                p_curr = self.active_positions.get(pos_key)
            if p_curr:
                q_fresh = fetch_ltp_quote([p_curr["instrument_key"]]).get(p_curr["instrument_key"], {})
                exit_px = float(q_fresh.get("last_price") or p_curr.get("last_ltp") or p_curr["entry_price"])
                self.close_position_now(pos_key, exit_px, f"OPP_ARM_{sig['opp_side']}_EXIT", now_ist)

        elif sig["action"] == "ENTER":
            bar_ts = str(df_tf.iloc[-2]["timestamp"]) if len(df_tf) >= 2 else ""
            if self.can_trigger_strategy(idx, strat_key, bar_ts):
                self.dispatch_vwap_entry(
                    idx=idx, cfg=cfg, strat_key=strat_key, sig=sig,
                    spot_price=spot_now, chain=chain, now_ist=now_ist, atr_now=atr14_1m,
                )

        with self.pos_lock:
            sym_active = [p["strategy_key"] for p in self.active_positions.values() if p["symbol"] == idx]

        cb_blocked, cb_lbl = self._is_circuit_breaker_tripped(idx)
        if sym_active:
            short_status = f"ACTIVE [{tf_mins}M]"
        elif cb_blocked:
            short_status = cb_lbl
        elif is_whipsaw:
            short_status = whipsaw_lbl
        else:
            short_status = sig.get("status", f"SCAN {tf_mins}M VWAP")

        return {
            "idx": idx, "is_mcx": is_mcx,
            "spot": round(spot_now, 2) if spot_now < 1000 else int(round(spot_now)),
            "vwap": round(vwap_1m, 2) if vwap_1m < 1000 else int(round(vwap_1m)),
            "pcr": pcr, "vol_ratio": vol_ratio_1m, "atr": round(atr14_1m, 1),
            "short_status": short_status,
        }

    def dispatch_vwap_entry(self, idx, cfg, strat_key, sig, spot_price, chain, now_ist, atr_now: float = 10.0):
        pos_key = f"{idx}__{strat_key}"
        with self.pos_lock:
            if pos_key in self.active_positions:
                return

        side = sig["side"]
        spot_entry = float(sig["spot_entry"])
        spot_sl = float(sig["spot_sl"])
        spot_target = float(sig["spot_target"])
        spot_risk = max(float(sig["spot_risk"]), 1.0)
        setup_lbl = sig["setup"]

        # OI Divergence / Trap Guard for Index Options: block Bull Trap CE & Bear Trap PE
        if cfg["type"] == "INDEX_OPT":
            oi_d = self.latest_oi_delta.get(idx, {})
            ce_chg = float(oi_d.get("ce_chg", 0.0))
            pe_chg = float(oi_d.get("pe_chg", 0.0))
            pcr_d = float(oi_d.get("pcr_delta", 0.0))
            if side == "CE" and ce_chg > 0 and pe_chg <= 0 and pcr_d <= -0.005:
                log.info(f"[{idx}] OI_BULL_TRAP_BLOCKED CE (Call OI rising +{ce_chg:.0f}, PCR delta {pcr_d:+.4f})")
                return
            if side == "PE" and pe_chg > 0 and ce_chg <= 0 and pcr_d >= 0.005:
                log.info(f"[{idx}] OI_BEAR_TRAP_BLOCKED PE (Put OI rising +{pe_chg:.0f}, PCR delta {pcr_d:+.4f})")
                return

        apex_score = 50
        if self.micro is not None:
            try:
                verdict = self.micro.evaluate_signal(idx, side, spot_price, atr_now)
                apex_score = int(verdict.get("score", 50))
            except Exception:
                apex_score = 50

        if cfg["type"] == "MCX_FUT":
            tx_side = "BUY" if side == "CE" else "SELL"
            inst_key = cfg["spot_key"]
            mini_lot_size = int(cfg["lot_size"])
            pnl_mult = int(cfg.get("pnl_multiplier", mini_lot_size))
            tick_sz = cfg.get("tick_size", 0.05)

            ltp = float(fetch_ltp_quote([inst_key]).get(inst_key, {}).get("last_price", spot_price))
            qty = min(STRICT_LOTS * mini_lot_size, cfg["freeze_qty"])
            total_est_ch = fetch_exact_trade_charges(inst_key, ltp, ltp, pnl_mult, "MCX_FUT").get("total", 45.0)
            est_max_loss = round((spot_risk * pnl_mult) + total_est_ch, 2)

            order_res = place_marketable_limit_order(inst_key, qty, tx_side, ltp, tick_sz)
            if order_res.get("status") == "success":
                fill = float(order_res["fill_price"])
                sym = self.fut_contracts.get(idx, {}).get("trading_symbol", f"{idx} FUT")
                self.trade_counter = max(self.trade_counter, len(self.closed_trades)) + 1
                t_no = self.trade_counter
                with self.pos_lock:
                    self.post_exit_trackers.pop(idx, None)
                    self.active_positions[pos_key] = {
                        "trade_no": t_no, "symbol": idx, "strategy_key": strat_key,
                        "type": "MCX_FUT", "instrument_key": inst_key, "spot_key": inst_key,
                        "strike": sym, "side": side, "tx_side": tx_side, "display_side": tx_side,
                        "lots": STRICT_LOTS, "lot_size": mini_lot_size, "qty": qty, "pnl_units": pnl_mult,
                        "tick_size": tick_sz, "entry_price": fill, "r_unit": spot_risk,
                        "peak_price": fill, "max_r": 0.0, "sp_max_r": 0.0, "fuel_score": 65,
                        "apex_score": apex_score, "code_version": CODE_BUILD_TAG,
                        "est_charges": total_est_ch, "last_ltp": fill, "last_spot": spot_price,
                        "spot_entry": spot_entry, "spot_sl": spot_sl, "spot_target": spot_target, "spot_risk": spot_risk,
                        "sl": spot_sl, "target": spot_target,
                        "trail_stage": None, "setup_name": setup_lbl,
                        "entry_time": now_ist.strftime("%H:%M:%S"),
                    }
                self.subscribe_tick_instrument(inst_key)
                self.save_active_positions_state()
                est_max_gain = round(((abs(spot_target - fill)) * pnl_mult) - total_est_ch, 2)
                notify(
                    f"\n🎯 <b>NEW 15M MCX MINI ENTRY #{t_no} • {idx}</b>\n"
                    f"📌 <b>Setup:</b> <code>{setup_lbl}</code> (Arm <code>{sig['arm_time']}</code> → Rej <code>{sig['entry_candle_time']}</code>)\n"
                    f"📊 <b>Contract:</b> <code>{sym} {tx_side}</code> (<code>1 Mini Lot = {qty}</code>) @ <b>₹{fill:.2f}</b> | Fut SL: <code>{spot_sl:.2f}</code> | Fut Tgt: <code>{spot_target:.2f}</code>\n"
                    f"🛡️ <b>Est Risk:</b> <b>₹-{est_max_loss:,.2f}</b> | 🎯 <b>Est Target:</b> <b>₹+{est_max_gain:,.2f}</b> | 🏷️ <code>{CODE_BUILD_TAG}</code>\n"
                )
                self.render_live_dashboard(now_ist.strftime("%H:%M"))
        else:
            if not chain:
                return
            step = cfg.get("step", 50)
            tick_sz = cfg.get("tick_size", 0.05)
            opt_field = "call_options" if side == "CE" else "put_options"
            target_strike = int(round(spot_entry / step) * step)
            chosen = next((row.get(opt_field, {}) for row in chain if row.get("strike_price") == target_strike), None)
            if not chosen:
                valid_rows = [row for row in chain if row.get(opt_field, {}).get("instrument_key")]
                if not valid_rows:
                    return
                nearest_row = min(valid_rows, key=lambda r: abs(float(r.get("strike_price", 0)) - spot_entry))
                target_strike = nearest_row.get("strike_price", target_strike)
                chosen = nearest_row.get(opt_field, {})

            inst_key = chosen.get("instrument_key")
            if not inst_key:
                return

            mkt = chosen.get("market_data", {})
            greeks = chosen.get("option_greeks", {})
            ltp = float(mkt.get("ltp", 0))
            if ltp <= 0:
                ltp = float(fetch_ltp_quote([inst_key]).get(inst_key, {}).get("last_price", 0.0))
            if ltp <= 0:
                return

            raw_delta = abs(float(greeks.get("delta", 0.0)))
            delta = min(0.75, max(0.35, raw_delta)) if raw_delta > 0 else DEFAULT_ATM_DELTA
            est_opt_r = max(round_to_tick(spot_risk * delta, tick_sz), tick_sz * 4)

            if ltp < MIN_OPTION_PREMIUM:
                log.info(f"[{idx}] Skipped low option premium ({target_strike} {side} @ ₹{ltp:.2f} < ₹{MIN_OPTION_PREMIUM})")
                return

            base_lot = int(cfg["lot_size"])
            qty = min(STRICT_LOTS * base_lot, cfg["freeze_qty"])
            total_est_ch = fetch_exact_trade_charges(inst_key, ltp, ltp, qty, "INDEX_OPT").get("total", 65.0)
            est_max_loss = round((est_opt_r * qty) + total_est_ch, 2)

            order_res = place_marketable_limit_order(inst_key, qty, "BUY", ltp, tick_sz)
            if order_res.get("status") == "success":
                fill = float(order_res["fill_price"])
                self.trade_counter = max(self.trade_counter, len(self.closed_trades)) + 1
                t_no = self.trade_counter
                with self.pos_lock:
                    self.post_exit_trackers.pop(idx, None)
                    self.active_positions[pos_key] = {
                        "trade_no": t_no, "symbol": idx, "strategy_key": strat_key,
                        "type": "INDEX_OPT", "instrument_key": inst_key, "spot_key": cfg["spot_key"],
                        "strike": target_strike, "side": side, "tx_side": "BUY",
                        "display_side": side, "lots": STRICT_LOTS, "lot_size": base_lot,
                        "qty": qty, "pnl_units": qty, "tick_size": tick_sz,
                        "entry_price": fill, "r_unit": est_opt_r,
                        "peak_price": fill, "max_r": 0.0, "sp_max_r": 0.0, "fuel_score": 65,
                        "apex_score": apex_score, "code_version": CODE_BUILD_TAG,
                        "est_charges": total_est_ch, "last_ltp": fill, "last_spot": spot_price,
                        "spot_entry": spot_entry, "spot_sl": spot_sl, "spot_target": spot_target, "spot_risk": spot_risk,
                        "sl": spot_sl, "target": spot_target,
                        "trail_stage": None, "setup_name": setup_lbl,
                        "entry_time": now_ist.strftime("%H:%M:%S"),
                    }
                self.subscribe_tick_instrument(inst_key)
                self.subscribe_tick_instrument(cfg["spot_key"])
                self.save_active_positions_state()
                est_max_gain = round((est_opt_r * MARU_RRR_TARGET * qty) - total_est_ch, 2)
                notify(
                    f"\n🎯 <b>NEW 5M INDEX ENTRY #{t_no} • {idx}</b>\n"
                    f"📌 <b>Setup:</b> <code>{setup_lbl}</code> (Arm <code>{sig['arm_time']}</code> → Rej <code>{sig['entry_candle_time']}</code>)\n"
                    f"📊 <b>ATM Option:</b> <code>{target_strike} {side}</code> @ <b>₹{fill:.2f}</b> (<code>1 Lot = {qty} Qty</code> | Apex: <code>{apex_score}</code> | +65% Lock: ₹{fill * 1.65:.2f})\n"
                    f"📍 <b>Spot Trigger:</b> <code>{spot_entry:.2f}</code> | <b>Spot SL:</b> <code>{spot_sl:.2f}</code> | <b>Spot Tgt:</b> <code>{spot_target:.2f}</code>\n"
                    f"🛡️ <b>Est Risk:</b> <b>₹-{est_max_loss:,.2f}</b> | 🎯 <b>Est Target (1:2R):</b> <b>₹+{est_max_gain:,.2f}</b> | 🏷️ <code>{CODE_BUILD_TAG}</code>\n"
                )
                self.render_live_dashboard(now_ist.strftime("%H:%M"))

    def manage_open_positions(self, now_ist: datetime):
        with self.pos_lock:
            if not self.active_positions:
                return
            pos_items = list(self.active_positions.items())

        hhmm = now_ist.strftime("%H:%M")
        nse_exit_t = self.session_sched.get("nse_exit", INDEX_EXIT_TIME)
        mcx_exit_t = self.session_sched.get("mcx_exit", MCX_EXIT_TIME)
        opt_keys = [p["instrument_key"] for _, p in pos_items]
        sp_keys = [p["spot_key"] for _, p in pos_items if p.get("spot_key")]
        quotes = fetch_ltp_quote(list(dict.fromkeys(opt_keys + sp_keys)))
        needs_save = False

        for pos_key, pos in pos_items:
            if pos.get("status") == "EXIT_PENDING":
                continue
            ltp = float(quotes.get(pos["instrument_key"], {}).get("last_price", pos.get("last_ltp", pos["entry_price"])))
            sp_key = pos.get("spot_key", "")
            curr_spot = float(quotes.get(sp_key, {}).get("last_price", self.latest_spot_ltp.get(pos["symbol"], pos.get("last_spot", 0.0))))

            working_pos = dict(pos)
            working_pos["last_ltp"] = ltp
            trail_changed = self._compute_fuel_and_dynamic_trail(working_pos, ltp, curr_spot)
            with self.pos_lock:
                live_pos = self.active_positions.get(pos_key)
                if not live_pos or live_pos.get("status") == "EXIT_PENDING":
                    continue
                live_pos.update(working_pos)
                pos = dict(live_pos)
            if trail_changed:
                needs_save = True

            is_ce_dir = pos["side"] == "CE"
            sp_sl = float(pos.get("spot_sl", 0.0))
            sp_tgt = float(pos.get("spot_target", 0.0))

            # Early OI + VWAP Reversal Exit Guard (wakes up APEX/OI monitoring while position is open)
            early_oi_rev = False
            if pos["type"] == "INDEX_OPT":
                try:
                    today_s = now_ist.strftime("%Y-%m-%d")
                    e_dt = datetime.strptime(f"{today_s} {str(pos.get('entry_time', ''))[:8]}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
                    held_sec = (now_ist - e_dt).total_seconds()
                except Exception:
                    held_sec = 0.0

                df_tf = self.latest_tf_dfs.get(pos["symbol"])
                oi_d = self.latest_oi_delta.get(pos["symbol"], {})
                if held_sec >= ENTRY_GRACE_SEC and df_tf is not None and len(df_tf) >= 2 and curr_spot > 0:
                    prev_bar = df_tf.iloc[-2]
                    vwap_tf = float(prev_bar.get("vwap", curr_spot))
                    bar_close = float(prev_bar.get("close", curr_spot))
                    ce_chg = float(oi_d.get("ce_chg", 0.0))
                    pe_chg = float(oi_d.get("pe_chg", 0.0))
                    pcr_d = float(oi_d.get("pcr_delta", 0.0))

                    if is_ce_dir and bar_close < vwap_tf and curr_spot < vwap_tf and (ce_chg > 0 or pcr_d < -0.004):
                        early_oi_rev = True
                    elif (not is_ce_dir) and bar_close > vwap_tf and curr_spot > vwap_tf and (pe_chg > 0 or pcr_d > 0.004):
                        early_oi_rev = True

            exit_reason = None
            if pos["type"] == "INDEX_OPT" and hhmm >= nse_exit_t:
                exit_reason = "MUHURAT_EOD_EXIT" if self.session_sched.get("is_muhurat") else "EOD_EXIT_1515"
            elif pos["type"] == "MCX_FUT" and hhmm >= mcx_exit_t:
                exit_reason = "MCX_EOD_EXIT_2315"
            elif curr_spot > 0 and sp_tgt > 0 and ((is_ce_dir and curr_spot >= sp_tgt) or (not is_ce_dir and curr_spot <= sp_tgt)):
                exit_reason = "SPOT_TARGET_HIT"
            elif pos["type"] == "INDEX_OPT" and ltp >= float(pos["entry_price"]) * (1.0 + OPTION_PROFIT_LOCK_PCT):
                exit_reason = "OPT_+65%_TARGET"
            elif early_oi_rev:
                exit_reason = "EARLY_OI_VWAP_REV"
            elif curr_spot > 0 and sp_sl > 0 and ((is_ce_dir and curr_spot <= sp_sl) or (not is_ce_dir and curr_spot >= sp_sl)):
                exit_reason = self._classify_sl_exit_reason(pos)

            if exit_reason:
                self.close_position_now(pos_key, ltp, exit_reason, now_ist)
                needs_save = False

        if needs_save:
            self.save_active_positions_state()

    def shutdown_cleanly(self, now_ist: datetime, reason_label: str):
        if reason_label == "MANUAL STOP":
            with self.pos_lock:
                open_items = list(self.active_positions.items())
            if open_items:
                quotes = fetch_ltp_quote(list({p["instrument_key"] for _, p in open_items}))
                for pos_key, pos in open_items:
                    exit_ltp = float(quotes.get(pos["instrument_key"], {}).get("last_price", pos.get("last_ltp", pos["entry_price"])))
                    self.close_position_now(pos_key, exit_ltp, "MANUAL_STOP_EXIT", now_ist)

        self.save_active_positions_state()
        self.bot_status_text = "MARKET CLOSED"
        if self.streamer:
            try:
                self.streamer.disconnect()
            except Exception:
                pass
            self.streamer = None
            self.ws_connected = False

        self.render_live_dashboard(now_ist.strftime("%H:%M"))
        if reason_label != "SESSION HANDOVER":
            notify(
                f"\n🔴 <b>SESSION CLOSED ({reason_label})</b>  |  <code>{now_ist.strftime('%H:%M')} IST</code>\n"
                f"────────────────────────────\n"
                f"💼 <b>Day Net P&amp;L:</b> <b>₹{self.day_pnl:+,.2f}</b>  |  <b>Trades:</b> {len(self.closed_trades)}\n"
                f"🏷️ <b>Build:</b> <code>{CODE_BUILD_TAG}</code>\n"
            )
        self.release_single_instance_lock()

    def run(self):
        if not UPSTOX_ACCESS_TOKEN:
            log.error("UPSTOX_ACCESS_TOKEN missing! Exiting.")
            sys.exit(1)

        if not self.acquire_single_instance_lock():
            return

        now_ist = datetime.now(IST)
        if is_overnight_dead_hours(now_ist):
            log.info(f"Outside market hours ({now_ist.strftime('%H:%M')} IST). Standing down cleanly.")
            self.release_single_instance_lock()
            return

        if now_ist.weekday() >= 5:
            wk_label = "SATURDAY (WEEKEND)" if now_ist.weekday() == 5 else "SUNDAY (WEEKEND)"
            self.bot_status_text = f"MARKET CLOSED ({wk_label})"
            notify(
                f"🔴 <b>MARKET CLOSED • {wk_label}</b>\n"
                f"────────────────────────────\n"
                f"📅 <b>Date:</b> <code>{now_ist.strftime('%d-%b-%Y (%A)')}</code>\n"
                f"💤 <i>No live trading session today. Engine standing down cleanly.</i>"
            )
            self.release_single_instance_lock()
            return

        today_clean = now_ist.strftime("%Y-%m-%d")
        self.session_sched = inspect_special_session_schedule(now_ist)
        nifty_live_df = fetch_intraday_candles(INDICES["NIFTY"]["spot_key"], 5)
        nse_has_live_candles = not nifty_live_df.empty and str(nifty_live_df["timestamp"].iloc[-1])[:10] == today_clean

        if self.session_sched["is_holiday"] and not nse_has_live_candles:
            if not self.session_sched["nse_open"] and not self.session_sched["mcx_open"]:
                hol_txt = self.session_sched["description"] or "EXCHANGE HOLIDAY"
                self.bot_status_text = f"MARKET CLOSED ({hol_txt})"
                notify(
                    f"🔴 <b>MARKET CLOSED • {hol_txt}</b>\n"
                    f"────────────────────────────\n"
                    f"📅 <b>Date:</b> <code>{now_ist.strftime('%d-%b-%Y (%A)')}</code>\n"
                    f"💤 <i>Both NSE/BSE and MCX closed today. Standing down cleanly.</i>"
                )
                self.release_single_instance_lock()
                return
        elif nse_has_live_candles:
            self.session_sched["is_holiday"] = False
            self.session_sched["nse_open"] = True
            self.session_sched["mcx_open"] = True
            self.session_sched["mcx_start"] = MCX_WINDOWS[0][0]

        signal.signal(signal.SIGTERM, lambda s, f: setattr(self, "stop_requested", True))
        signal.signal(signal.SIGINT, lambda s, f: setattr(self, "stop_requested", True))

        self.load_today_state_from_journal()
        self.init_contracts()
        self.load_active_positions_state()
        self.bot_status_text = "BOT LIVE"
        session_start_ts = time.time()
        self.engine_boot_ts = session_start_ts
        holiday_checked_0922 = False

        cb_txt = "ON" if ENABLE_CIRCUIT_BREAKERS else "OFF (FREE-HAND)"
        notify(
            f"🌅 <b>{ENGINE_VERSION} • ONLINE (STRICT 1-LOT • PRIME WINDOWS)</b>\n"
            f"────────────────────────────\n"
            f"🏷️ <b>Build:</b> <code>{CODE_BUILD_TAG}</code> | <b>Sizing:</b> <code>1 Lot (Index &amp; MCX Mini)</code> | <b>CB:</b> <code>{cb_txt}</code>\n"
            f"🔑 <b>Token:</b> Active  |  ⚡ <b>Mode:</b> <code>{'PAPER' if PAPER_MODE else 'LIVE'}</code>\n"
            f"⏰ <b>Index Slots (5m):</b> <code>09:15-10:30 &amp; 13:00-15:00 IST</code> (1 Lot | +65% Lock | OI + VWAP Guard)\n"
            f"🛢️ <b>MCX Mini (15m):</b> <code>09:00-23:00 IST</code> (1 Mini Lot | VWAP Cross ARM → Rej → Breakout)"
        )
        self.dashboard_msg_id = load_saved_dashboard_id()
        self.start_heartbeat_thread()

        while True:
            now_ist = datetime.now(IST)
            hhmm = now_ist.strftime("%H:%M")

            if self.stop_requested:
                stop_type = "SESSION HANDOVER" if is_scheduled_handover_window(now_ist) else "MANUAL STOP"
                self.shutdown_cleanly(now_ist, stop_type)
                break

            if (time.time() - session_start_ts) >= SESSION_MAX_RUNTIME_SEC:
                self.shutdown_cleanly(now_ist, "SESSION HANDOVER")
                break

            if not holiday_checked_0922 and self.session_sched["nse_open"] and not self.session_sched["is_muhurat"] and "09:22" <= hhmm <= "09:35":
                holiday_checked_0922 = True
                nifty_check_df = fetch_intraday_candles(INDICES["NIFTY"]["spot_key"], 5)
                today_s = now_ist.strftime("%Y-%m-%d")
                has_today_candle = not nifty_check_df.empty and str(nifty_check_df["timestamp"].iloc[-1])[:10] == today_s
                nse_live_now = check_live_exchange_status("NSE")
                if not has_today_candle and nse_live_now in ("CLOSED", "CLOSING", ""):
                    self.session_sched["is_holiday"] = True
                    self.session_sched["nse_open"] = False
                    self.session_sched["mcx_open"] = True
                    self.session_sched["mcx_start"] = MCX_WINDOWS[0][0]
                    notify(
                        f"🟡 <b>NSE/BSE HOLIDAY ({today_s}) • MCX ARMED</b>\n"
                        f"────────────────────────────\n"
                        f"🛢️ <i>Index disabled; MCX Mini commodity trading active.</i>"
                    )

            self.manage_open_positions(now_ist)

            if hhmm >= "23:35":
                self.shutdown_cleanly(now_ist, "EOD CLOSED")
                break

            if not self.session_sched["nse_open"] and hhmm < self.session_sched.get("mcx_start", "09:00"):
                self.bot_status_text = f"STANDBY (MCX OPENS {self.session_sched.get('mcx_start', '09:00')})"
            elif self.session_sched["is_muhurat"] and hhmm < self.session_sched.get("nse_start", "18:00") and hhmm < self.session_sched.get("mcx_start", "09:00"):
                self.bot_status_text = f"STANDBY (MUHURAT {self.session_sched.get('nse_start', '18:00')})"
            else:
                self.bot_status_text = "BOT LIVE"

            for idx, cfg in INDICES.items():
                is_mcx = cfg["type"] == "MCX_FUT"
                if not is_mcx:
                    nse_closed_now = (not self.session_sched["nse_open"]) or (hhmm > self.session_sched.get("nse_exit", "15:20"))
                    if nse_closed_now:
                        if idx not in self.last_summaries:
                            spot_df = fetch_intraday_candles(cfg["spot_key"], 5)
                            if not spot_df.empty:
                                close_v = int(round(float(spot_df["close"].iloc[-1])))
                                self.last_summaries[idx] = {
                                    "idx": idx, "is_mcx": False, "spot": close_v, "vwap": close_v,
                                    "pcr": 0.0, "vol_ratio": 0.0, "atr": 0.0,
                                    "short_status": "HOLIDAY" if not self.session_sched["nse_open"] else "CLOSED",
                                }
                        continue
                res = self.evaluate_instrument(idx, cfg, now_ist)
                if res:
                    self.last_summaries[idx] = res

            if not self.dashboard_msg_id:
                self.render_live_dashboard(hhmm)

            time.sleep(8)


if __name__ == "__main__":
    engine = IntradayV3Engine()
    engine.run()
