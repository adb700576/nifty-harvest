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
    from bitmask_dual_shift_v4 import Composite32BitDualShiftEngine
    HAS_BITMASK_32 = True
except ImportError:
    HAS_BITMASK_32 = False

try:
    from mcx_12bit_engine import MCX12BitEngine
    HAS_MCX_12BIT = True
except ImportError:
    HAS_MCX_12BIT = False

try:
    from equity_2sell_engine import Equity2SellEngine
    HAS_EQ_2SELL = True
except ImportError:
    HAS_EQ_2SELL = False

# ==============================================================================
# 1. CONFIGURATION, VERSION TRACKING & GOOGLE SHEETS SYNC (32B + MCX 12B + EQ 2S)
# ==============================================================================
IST = timezone(timedelta(hours=5, minutes=30))

ENGINE_VERSION = "V7.1_TRIPLE_BITMASK"
GIT_COMMIT_SHA = os.getenv("GITHUB_SHA", "LOCAL")[:7]
CODE_BUILD_TAG = f"{ENGINE_VERSION} ({GIT_COMMIT_SHA})"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("V7_BITMASK_ENGINE")

UPSTOX_ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
GSHEET_ID = os.getenv("GSHEET_ID", "17NC91VerU4oDJK2b78shPE3KML0P-VVR8sj7v4iu0AU").strip()
PAPER_MODE = os.getenv("PAPER_MODE", "true").strip().lower() == "true"

_GSHEET_LOCK = threading.Lock()
_GSHEET_BOOK = None

# Session Windows
SESSION_MAX_RUNTIME_SEC = 21600  # 6 hours continuous runtime
INDEX_EXIT_TIME = "15:25"
MCX_EXIT_TIME = "23:15"
DASHBOARD_PULSE_SEC = 10.0

DEFAULT_ATM_DELTA = 0.50

JOURNAL_FILE = "live_journal/trade_journal.csv"
ACTIVE_STATE_FILE = "live_journal/active_positions.json"
DASHBOARD_STATE_FILE = "live_journal/dashboard_state_classic.json"
LOCK_FILE = "live_journal/engine.lock"
UNRESOLVED_ORDERS_FILE = "live_journal/unresolved_orders.json"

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
    "COPPER":     "COPPERM",
}

_MCX_BOD_CACHE = None


def round_to_tick(price: float, tick_size: float) -> float:
    ts = tick_size if tick_size and tick_size > 0 else 0.05
    decimals = max(0, len(f"{ts:.10f}".rstrip("0").split(".")[1])) if "." in f"{ts:.10f}".rstrip("0") else 0
    return round(round(price / ts) * ts, decimals)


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
    return ("12:25" <= hhmm <= "12:50") or ("15:25" <= hhmm <= "15:40") or ("16:35" <= hhmm <= "17:05") or ("20:15" <= hhmm <= "20:50")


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


def inspect_special_session_schedule(now_ist: datetime) -> dict:
    d_str = now_ist.strftime("%Y-%m-%d")
    info = {
        "is_holiday": False,
        "description": "",
        "nse_open": True,
        "nse_start": "09:15",
        "nse_end": "15:15",
        "nse_exit": INDEX_EXIT_TIME,
        "mcx_open": True,
        "mcx_start": "09:15",
        "mcx_end": "22:00",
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
            info["mcx_start"] = "09:15"
    return info


# ==============================================================================
# 2. GOOGLE SHEETS + LOCAL JOURNAL SYNC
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
            except Exception as e:
                _GSHEET_BOOK = None
                if attempt == 0:
                    time.sleep(1.0)
                else:
                    log.warning(f"[GSHEET] Sync warning ({action}): {e}")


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
                "trade_no": _safe_int(st.get("trade_no"), 0), "date": d_str, "entry_time": e_time, "exit_time": x_time,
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
            log.info(f"[GSHEET RESTORE] Synced {len(existing_rows)} total trade(s) ({added_count} newly restored).")
    except Exception as e:
        log.warning(f"[GSHEET RESTORE] Sync warning: {e}")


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
            f"{row['contract']} | Net PnL ₹{row['pnl']:+.2f}"
        )
    except Exception as e:
        log.error(f"Journal write error: {e}")
    push_trade_to_google_sheet(row, action="LOG_TRADE")


# ==============================================================================
# 3. TELEGRAM NOTIFICATIONS & PINNED DASHBOARD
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
    out, curr_len = [], 0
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


# ==============================================================================
# 4. UPSTOX API HELPERS (CHARGES, CONTRACTS, CANDLES, QUOTES, OPTION CHAIN)
# ==============================================================================
def fetch_exact_trade_charges(instrument_key: str, buy_price: float, sell_price: float, qty: int, seg_type: str) -> dict:
    is_mcx = seg_type == "MCX_FUT"
    is_eq = seg_type == "EQ_INTRADAY"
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

    buy_val, sell_val = buy_price * qty, sell_price * qty
    turnover = buy_val + sell_val
    brokerage = 40.0
    if is_mcx:
        stt_ctt = sell_val * 0.0001
        txn_charges = turnover * 0.000021
        stamp_duty = buy_val * 0.00002
    elif is_eq:
        stt_ctt = sell_val * 0.00025
        txn_charges = turnover * 0.0000322
        stamp_duty = buy_val * 0.00003
    else:
        stt_ctt = sell_val * 0.000625
        txn_charges = turnover * 0.0005
        stamp_duty = buy_val * 0.00003
    sebi_charges = turnover * 0.000001
    gst = (brokerage + txn_charges + sebi_charges) * 0.18
    taxes_other = round(stt_ctt + txn_charges + stamp_duty + sebi_charges + gst, 2)
    return {"brokerage": brokerage, "taxes_other": taxes_other, "total": round(brokerage + taxes_other, 2)}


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
    fallback_syms = [target_sym, idx] if target_sym != idx else [idx]
    safe_min_expiry = (datetime.now(IST).date() + timedelta(days=3)).strftime("%Y-%m-%d")

    all_candidates = []
    for sym_try in fallback_syms:
        if is_mcx:
            for item in load_upstox_mcx_master():
                name_u = str(item.get("name", "")).upper()
                tsym_u = str(item.get("trading_symbol", "")).upper()
                asset_u = str(item.get("asset_symbol", "")).upper()
                if asset_u == sym_try or name_u == sym_try or tsym_u.startswith(f"{sym_try} FUT") or tsym_u.startswith(f"{sym_try}2"):
                    all_candidates.append(item)
        if not all_candidates:
            exchange = "BSE" if idx == "SENSEX" else ("MCX" if is_mcx else "NSE")
            url = "https://api.upstox.com/v2/instruments/search"
            for expiry_kw in ("current_month", "next_month"):
                try:
                    params = {"query": sym_try, "exchanges": exchange, "segments": "FUT", "expiry": expiry_kw, "page_number": 1, "records": 30}
                    items = requests.get(url, headers=upstox_headers(), params=params, timeout=10).json().get("data", [])
                    for it in items:
                        if str(it.get("instrument_type", "")).upper() != "FUT":
                            continue
                        tsym_u = str(it.get("trading_symbol", "")).upper()
                        asset_u = str(it.get("asset_symbol", "")).upper()
                        if asset_u == sym_try or tsym_u.startswith(f"{sym_try} FUT") or tsym_u.startswith(f"{sym_try}2"):
                            all_candidates.append(it)
                except Exception as e:
                    log.warning(f"[{idx}] Instrument search error ({sym_try}/{expiry_kw}): {e}")
        if all_candidates:
            break

    if not all_candidates:
        return {}

    dedup = {str(c.get("instrument_key", "")): c for c in all_candidates if c.get("instrument_key")}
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
# 5. ORDER EXECUTION (FAIL-CLOSED FILL RECONCILIATION)
# ==============================================================================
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


def fetch_true_order_fill_price(order_id: str, fallback_ltp: float = 0.0, expected_qty: int = 0) -> dict:
    if not order_id or str(order_id).startswith("PAPER_"):
        return {
            "status": "complete",
            "fill_price": float(fallback_ltp),
            "filled_quantity": int(expected_qty),
            "pending_quantity": 0,
            "order_id": order_id,
        }
    last_data, last_error = {}, None
    for _ in range(ORDER_POLL_ATTEMPTS):
        time.sleep(ORDER_POLL_INTERVAL_SEC)
        try:
            last_data = _fetch_order_details(str(order_id))
            filled = _safe_int(last_data.get("filled_quantity"), 0)
            pending = _safe_int(last_data.get("pending_quantity"), 0)
            avg_px = _safe_float(last_data.get("average_price"), 0.0)
            broker_status = str(last_data.get("status", "")).strip().lower()
            if expected_qty > 0 and filled >= expected_qty and avg_px > 0:
                return {"status": "complete", "fill_price": avg_px, "filled_quantity": filled, "pending_quantity": pending, "order_id": order_id, "broker_status": broker_status}
            if broker_status in ("rejected", "cancelled", "canceled"):
                return {"status": "rejected" if broker_status == "rejected" else "cancelled", "fill_price": avg_px, "filled_quantity": filled, "pending_quantity": pending, "order_id": order_id, "broker_status": broker_status}
        except Exception as exc:
            last_error = str(exc)
            log.warning("[ORDER] Status poll failed for %s: %s", order_id, exc)
    return {"status": "unresolved", "fill_price": _safe_float(last_data.get("average_price"), 0.0), "filled_quantity": _safe_int(last_data.get("filled_quantity"), 0), "pending_quantity": _safe_int(last_data.get("pending_quantity"), 0), "order_id": order_id, "broker_status": str(last_data.get("status", "unknown")), "error": last_error}


def place_marketable_limit_order(instrument_key: str, qty: int, side: str, ltp: float, tick_size: float = 0.05) -> dict:
    if int(qty) <= 0 or side not in ("BUY", "SELL") or float(ltp) <= 0:
        return {"status": "error", "message": "Invalid order quantity, side, or price"}
    if PAPER_MODE:
        log.info("[PAPER ORDER] %s %s x %s @ ₹%.2f", side, qty, instrument_key, ltp)
        return {"status": "success", "fill_price": float(ltp), "filled_quantity": int(qty), "order_id": f"PAPER_{int(time.time() * 1000)}"}

    unresolved = _load_unresolved_orders()
    if unresolved:
        return {"status": "blocked", "message": "Unresolved broker order(s) exist.", "unresolved_order_ids": list(unresolved.keys())}

    is_mcx = instrument_key.startswith("MCX_FO")
    is_eq = instrument_key.startswith("NSE_EQ")
    if is_mcx:
        buffer = 1.003 if side == "BUY" else 0.997
    elif is_eq:
        buffer = 1.005 if side == "BUY" else 0.995
    else:
        buffer = 1.015 if side == "BUY" else 0.985
    limit_price = round_to_tick(float(ltp) * buffer, tick_size)

    payload = {
        "quantity": int(qty), "product": "I", "validity": "DAY", "price": limit_price,
        "tag": ENGINE_VERSION, "instrument_token": instrument_key,
        "order_type": "LIMIT", "transaction_type": side,
        "disclosed_quantity": 0, "trigger_price": 0, "is_amo": False,
    }
    try:
        response = requests.post("https://api.upstox.com/v2/order/place", headers=upstox_headers(), json=payload, timeout=10)
        response.raise_for_status()
        body = response.json()
        if body.get("status") != "success":
            return {"status": "error", "message": str(body)}
        order_id = str(body.get("data", {}).get("order_id", "")).strip()
        if not order_id:
            return {"status": "unresolved", "message": "Broker response missing order_id"}
        result = fetch_true_order_fill_price(order_id, 0.0, int(qty))
        if result["status"] == "complete":
            log.info("[LIVE ORDER FILLED] %s %s x %s | order=%s | fill=₹%.2f", side, qty, instrument_key, order_id, result["fill_price"])
            return {"status": "success", **result}
        cancel_error = None
        try:
            cancel_response = requests.post("https://api.upstox.com/v2/order/cancel", headers=upstox_headers(), params={"order_id": order_id}, timeout=8)
            cancel_response.raise_for_status()
        except Exception as exc:
            cancel_error = str(exc)
        _save_unresolved_order(order_id, {"instrument_key": instrument_key, "requested_quantity": int(qty), "side": side, "average_price": result.get("fill_price", 0.0), "filled_quantity": result.get("filled_quantity", 0), "pending_quantity": result.get("pending_quantity", 0), "broker_status": result.get("broker_status", "unknown"), "cancel_error": cancel_error})
        return {"status": "unresolved", "message": "Order not fully confirmed.", **result}
    except requests.RequestException as exc:
        _save_unresolved_order(f"UNKNOWN_{int(time.time())}", {"instrument_key": instrument_key, "requested_quantity": int(qty), "side": side, "error": str(exc)})
        return {"status": "unresolved", "message": str(exc)}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


# ==============================================================================
# 6. UNIFIED V7.1 ORCHESTRATOR (INDEX 32-BIT + MCX 12-BIT + NIFTY 500 2-SELL)
# ==============================================================================
class IntradayV3Engine:
    def __init__(self):
        self.expiries = {}
        self.fut_contracts = {}
        self.mcx_warmup_15m = {}

        self.bitmask_32 = (
            Composite32BitDualShiftEngine(
                access_token=UPSTOX_ACCESS_TOKEN,
                tg_token=TELEGRAM_BOT_TOKEN,
                tg_chat_id=TELEGRAM_CHAT_ID,
                paper_mode=PAPER_MODE,
            )
            if HAS_BITMASK_32 else None
        )
        self.mcx_12bit = MCX12BitEngine(paper_mode=PAPER_MODE) if HAS_MCX_12BIT else None
        self.eq_2sell = (
            Equity2SellEngine(
                access_token=UPSTOX_ACCESS_TOKEN,
                paper_mode=PAPER_MODE,
            )
            if HAS_EQ_2SELL else None
        )

        self.pos_lock = threading.Lock()
        self.closed_trades = []
        self.trade_counter = 0
        self.day_pnl = 0.0

        self.dashboard_msg_id = load_saved_dashboard_id()
        self.dashboard_pulse = False
        self.dashboard_lock = threading.Lock()

        self.bot_status_text = "BOT LIVE"
        self.stop_requested = False
        self.session_sched = {
            "is_holiday": False, "description": "",
            "nse_open": True, "nse_start": "09:15", "nse_end": "15:15", "nse_exit": INDEX_EXIT_TIME,
            "mcx_open": True, "mcx_start": "09:15", "mcx_end": "22:00", "mcx_exit": MCX_EXIT_TIME,
            "is_muhurat": False,
        }

    def _next_trade_no_for_side_engine(self) -> int:
        with self.pos_lock:
            self.trade_counter = max(self.trade_counter, len(self.closed_trades)) + 1
            return self.trade_counter

    def _add_day_pnl_for_side_engine(self, net_pnl: float) -> float:
        self.day_pnl = round(self.day_pnl + float(net_pnl), 2)
        return self.day_pnl

    def _register_closed_trade_from_side_engine(self, row: dict):
        with self.pos_lock:
            self.closed_trades.append(dict(row))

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
                        log.warning(f"[OVERLAP GUARD] Engine PID {old_pid} already running. Exiting.")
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

    def load_today_state_from_journal(self):
        restore_journal_from_google_sheet()
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(JOURNAL_FILE):
            return
        try:
            self.closed_trades = []
            self.day_pnl = 0.0
            seen_today = set()
            for r in _read_journal_rows_safely(JOURNAL_FILE):
                setup_str = str(r.get("setup", "")).strip().upper()
                tno_str = str(r.get("trade_no", "")).strip().upper()
                if setup_str.startswith("SHADOW_") or tno_str.startswith("SH"):
                    continue
                d_str = _normalize_date_str(r.get("date"))
                if d_str == today_str:
                    sym = str(r.get("symbol", "")).strip().upper()
                    e_time = _normalize_time_str(r.get("entry_time"))
                    contract = str(r.get("contract", "")).strip()
                    dedup_k = (sym, e_time[:5], contract)
                    if dedup_k in seen_today:
                        continue
                    seen_today.add(dedup_k)
                    pnl_val = _safe_float(r.get("pnl"), 0.0)
                    t_no = _safe_int(r.get("trade_no"), len(self.closed_trades) + 1)
                    self.closed_trades.append({
                        **r, "trade_no": t_no, "date": d_str, "entry_time": e_time,
                        "exit_time": _normalize_time_str(r.get("exit_time")), "symbol": sym,
                        "contract": contract, "pnl": pnl_val,
                        "entry_price": _safe_float(r.get("entry_price")),
                        "exit_price": _safe_float(r.get("exit_price")),
                        "points": _safe_float(r.get("points")),
                        "gross_pnl": _safe_float(r.get("gross_pnl")),
                        "qty": _safe_int(r.get("qty")), "pnl_units": _safe_int(r.get("pnl_units")),
                    })
                    self.day_pnl = round(self.day_pnl + pnl_val, 2)
                    self.trade_counter = max(self.trade_counter, t_no)
            if self.closed_trades:
                log.info(f"[STATE LOADED] {len(self.closed_trades)} trade(s) today | Net PnL: ₹{self.day_pnl:+.2f}")
        except Exception as e:
            log.warning(f"Today state load warning: {e}")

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

    def render_live_dashboard(self, hhmm: str):
        with self.dashboard_lock:
            self.dashboard_pulse = not self.dashboard_pulse
            if "CLOSED" in self.bot_status_text or "STOPPED" in self.bot_status_text:
                dot = "🔴"
            else:
                dot = "🟢" if self.dashboard_pulse else "⚪"

            mode_prefix = "PAPER" if PAPER_MODE else "LIVE"
            all_closed = list(self.closed_trades)
            realized = round(sum(float(t["pnl"]) for t in all_closed), 2)
            wins = sum(1 for x in all_closed if float(x["pnl"]) > 0)

            open_lines = []
            running_pnl_total = 0.0

            def _calc_open_lines(engine_obj, tag: str):
                nonlocal running_pnl_total
                if engine_obj is None:
                    return
                pos_dict = getattr(engine_obj, "active_positions", None) or getattr(engine_obj, "active_baskets", {}) or {}
                if not isinstance(pos_dict, dict):
                    return
                keys = [
                    str(p.get("instrument_key") or p.get("token") or "")
                    for p in pos_dict.values()
                    if isinstance(p, dict) and (p.get("instrument_key") or p.get("token"))
                ]
                quotes = fetch_ltp_quote(keys) if keys else {}

                for raw_key, p in pos_dict.items():
                    if not isinstance(p, dict):
                        continue
                    sym = str(p.get("symbol") or raw_key.split("__")[0]).strip()
                    tno = p.get("trade_no", "")

                    # Multi-leg baskets (Index 32-Bit)
                    if "legs" in p and isinstance(p["legs"], list):
                        mtm = _safe_float(p.get("last_net_mtm"), 0.0)
                        running_pnl_total = round(running_pnl_total + mtm, 2)
                        p_icon = "🟢" if mtm >= 0 else "🔴"
                        legs_s = "+".join(f"{l.get('strike')}{l.get('opt_type')}" for l in p["legs"])
                        open_lines.append(
                            f"• <b>#{tno} {sym}</b> <code>{legs_s}</code> | {p_icon} <b>₹{mtm:+,.0f}</b> ({tag})"
                        )
                        continue

                    # Single-leg positions (MCX 12-Bit & Equity 2-SELL)
                    side = str(p.get("side", "")).upper()
                    ep = _safe_float(p.get("entry_price") or p.get("entry_px"), 0.0)
                    units = _safe_float(p.get("pnl_units") or p.get("qty"), 1.0)
                    ik = str(p.get("instrument_key") or p.get("token") or "")

                    q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
                    ltp = _safe_float(q.get("last_price") or q.get("ltp") or p.get("last_ltp") or p.get("current_price"), 0.0)

                    if ltp > 0 and ep > 0:
                        diff = (ltp - ep) if side == "BUY" else (ep - ltp)
                        upnl = round(diff * units, 2)
                        running_pnl_total = round(running_pnl_total + upnl, 2)
                        p_icon = "🟢" if upnl >= 0 else "🔴"
                        open_lines.append(
                            f"• <b>#{tno} {sym}</b> {side} @ <code>{ep:,.0f}</code> → <code>{ltp:,.0f}</code> | {p_icon} <b>₹{upnl:+,.0f}</b> ({tag})"
                        )
                    else:
                        open_lines.append(
                            f"• <b>#{tno} {sym}</b> {side} @ <code>₹{ep:,.2f}</code> ({tag})"
                        )

            _calc_open_lines(self.mcx_12bit, "MCX")
            _calc_open_lines(self.bitmask_32, "32B")
            _calc_open_lines(self.eq_2sell, "EQ")

            net_total = round(realized + running_pnl_total, 2)
            lines = [
                f"{dot} <b>{mode_prefix}</b> | <code>{hhmm} IST</code> | <b>Realized: ₹{realized:+,.2f}</b> ({wins}/{len(all_closed)}W)",
            ]
            if open_lines:
                lines.append(f"📊 <b>Running: ₹{running_pnl_total:+,.0f}</b> | <b>Total Net: ₹{net_total:+,.0f}</b>")
            lines.append("────────────────────────")

            if open_lines:
                lines.append("🟡 <b>RUNNING TRADES</b>")
                lines.extend(open_lines)
            else:
                lines.append("🟡 <b>RUNNING:</b> <i>None</i>")

            if all_closed:
                lines.append("")
                lines.append("📒 <b>CLOSED TODAY</b>")
                for t in sorted(all_closed, key=lambda x: x["trade_no"]):
                    icon = "✅" if float(t["pnl"]) >= 0 else "❌"
                    lines.append(f"• #{t['trade_no']} <b>{t['symbol']}</b> {icon} <b>₹{float(t['pnl']):+,.2f}</b>")

            new_msg_id = upsert_telegram_dashboard("\n".join(lines), self.dashboard_msg_id)
            if new_msg_id and new_msg_id != self.dashboard_msg_id:
                self.dashboard_msg_id = new_msg_id
                save_dashboard_id(new_msg_id)

    def start_heartbeat_thread(self):
        def _pulse():
            while not self.stop_requested:
                time.sleep(DASHBOARD_PULSE_SEC)
                if self.stop_requested or "CLOSED" in self.bot_status_text or "STOPPED" in self.bot_status_text:
                    break
                try:
                    self.render_live_dashboard(datetime.now(IST).strftime("%H:%M"))
                except Exception:
                    pass
        threading.Thread(target=_pulse, daemon=True).start()

    def shutdown_cleanly(self, now_ist: datetime, reason_label: str):
        self.bot_status_text = "MARKET CLOSED"
        self.render_live_dashboard(now_ist.strftime("%H:%M"))
        if self.bitmask_32 is not None:
            self.bitmask_32.upsert_32bit_pinned_dashboard(now_ist)
        if reason_label != "SESSION HANDOVER":
            notify(
                f"\n🔴 <b>SESSION CLOSED ({reason_label})</b>  |  <code>{now_ist.strftime('%H:%M')} IST</code>\n"
                f"💼 <b>Day Net P&amp;L:</b> <b>₹{self.day_pnl:+,.2f}</b>  |  <b>Trades:</b> {len(self.closed_trades)}\n"
                f"🏷️ <b>Build:</b> <code>{CODE_BUILD_TAG}</code>"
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
            log.info(f"Outside market hours ({now_ist.strftime('%H:%M')} IST). Exiting cleanly.")
            self.release_single_instance_lock()
            return
        if now_ist.weekday() >= 5:
            notify(f"🔴 <b>MARKET CLOSED • WEEKEND</b>\n📅 <code>{now_ist.strftime('%d-%b-%Y (%A)')}</code>")
            self.release_single_instance_lock()
            return

        self.session_sched = inspect_special_session_schedule(now_ist)
        signal.signal(signal.SIGTERM, lambda s, f: setattr(self, "stop_requested", True))
        signal.signal(signal.SIGINT, lambda s, f: setattr(self, "stop_requested", True))

        self.load_today_state_from_journal()
        self.init_contracts()
        self.bot_status_text = "BOT LIVE"
        session_start_ts = time.time()

        notify(
            f"🌅 <b>{ENGINE_VERSION} • ONLINE</b>\n"
            f"────────────────────────────\n"
            f"🏷️ <b>Build:</b> <code>{CODE_BUILD_TAG}</code> | <b>Mode:</b> <code>{'PAPER' if PAPER_MODE else 'LIVE'}</code>\n"
            f"🧬 <b>Index 32-Bit Engine:</b> <code>10:00 AM &amp; 13:00 PM IST</code>\n"
            f"🛢️ <b>MCX 12-Bit Engine:</b> <code>09:15-22:00 IST (EOD 23:15)</code>\n"
            f"📉 <b>Equity 2-SELL Engine:</b> <code>09:46-09:58 Scan (EOD 15:15)</code>"
        )
        self.dashboard_msg_id = load_saved_dashboard_id()
        self.start_heartbeat_thread()

        last_snap_log_hhmm = ""

        while True:
            now_ist = datetime.now(IST)
            hhmm = now_ist.strftime("%H:%M")

            # 10:00 AM आणि 13:00 PM स्नॅपशॉट तपासल्याचा स्पष्ट लॉग
            if hhmm in ("09:59", "10:00", "10:01", "12:59", "13:00", "13:01") and hhmm != last_snap_log_hhmm:
                last_snap_log_hhmm = hhmm
                log.info(f"[SNAPSHOT CHECK] {hhmm} IST | Running Index 32-Bit Engine (Closed today: {len(self.closed_trades)})")

            if self.stop_requested:
                self.shutdown_cleanly(now_ist, "SESSION HANDOVER" if is_scheduled_handover_window(now_ist) else "MANUAL STOP")
                break
            if (time.time() - session_start_ts) >= SESSION_MAX_RUNTIME_SEC:
                self.shutdown_cleanly(now_ist, "SESSION HANDOVER")
                break

            # 1. Index 32-Bit Dual-Shift Engine
            if self.bitmask_32 is not None and self.session_sched.get("nse_open", True):
                try:
                    self.bitmask_32.run_cycle(
                        now_ist=now_ist,
                        indices_cfg=INDICES,
                        expiries_map=self.expiries,
                        fetch_warmup_fn=fetch_historical_warmup_candles,
                        fetch_intraday_fn=fetch_intraday_candles,
                        fetch_chain_fn=fetch_option_chain,
                        fetch_quotes_fn=fetch_ltp_quote,
                        place_order_fn=place_marketable_limit_order,
                        fetch_charges_fn=fetch_exact_trade_charges,
                        record_journal_fn=record_trade_journal,
                        notify_fn=notify,
                        get_next_trade_no_fn=self._next_trade_no_for_side_engine,
                        add_day_pnl_fn=self._add_day_pnl_for_side_engine,
                        register_closed_trade_fn=self._register_closed_trade_from_side_engine,
                    )
                except Exception as bm_err:
                    log.warning(f"[32BIT ENGINE] Cycle warning: {bm_err}")

            # 2. MCX 12-Bit Balanced Engine (09:15-22:00 IST | 10 Rules)
            if self.mcx_12bit is not None and self.session_sched.get("mcx_open", True):
                try:
                    self.mcx_12bit.run_cycle(
                        now_ist=now_ist,
                        indices_cfg=INDICES,
                        fut_contracts=self.fut_contracts,
                        warmup_15m_map=self.mcx_warmup_15m,
                        fetch_intraday_fn=fetch_intraday_candles,
                        fetch_quotes_fn=fetch_ltp_quote,
                        place_order_fn=place_marketable_limit_order,
                        fetch_charges_fn=fetch_exact_trade_charges,
                        record_journal_fn=record_trade_journal,
                        notify_fn=notify,
                        get_next_trade_no_fn=self._next_trade_no_for_side_engine,
                        add_day_pnl_fn=self._add_day_pnl_for_side_engine,
                        register_closed_trade_fn=self._register_closed_trade_from_side_engine,
                    )
                except Exception as m12_err:
                    log.warning(f"[MCX 12-BIT ENGINE] Cycle warning: {m12_err}")

            # 3. Nifty 500 2-SELL Equity Side-Car Engine (09:46-09:58 Scan | EOD 15:15)
            if self.eq_2sell is not None and self.session_sched.get("nse_open", True):
                try:
                    self.eq_2sell.run_cycle(
                        now_ist=now_ist,
                        fetch_quotes_fn=fetch_ltp_quote,
                        place_order_fn=place_marketable_limit_order,
                        fetch_charges_fn=fetch_exact_trade_charges,
                        record_journal_fn=record_trade_journal,
                        notify_fn=notify,
                        get_next_trade_no_fn=self._next_trade_no_for_side_engine,
                        add_day_pnl_fn=self._add_day_pnl_for_side_engine,
                        register_closed_trade_fn=self._register_closed_trade_from_side_engine,
                    )
                except Exception as eq_err:
                    log.warning(f"[EQ_2SELL ENGINE] Cycle warning: {eq_err}")

            if hhmm >= "23:20":
                self.shutdown_cleanly(now_ist, "EOD CLOSED")
                break

            time.sleep(8)


if __name__ == "__main__":
    engine = IntradayV3Engine()
    engine.run()
