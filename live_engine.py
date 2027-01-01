import os
import csv
import sys
import json
import time
import signal
import threading
import logging
import requests
import pandas as pd
from datetime import datetime, timedelta, timezone

from telegram_dashboard import render_v7_dashboard, send_tg_message, format_vwap_telemetry_msg
from order_manager import UpstoxOrderManager
from vwap_bot import VwapBotEngine
from upstox_ws_v3 import UpstoxMarketFeedV3

try:
    from telegram_ai_chat import TelegramAIChat, CONTROL_MENU_TEXT
    HAS_TG_AI_CHAT = True
except ImportError:
    TelegramAIChat = None
    CONTROL_MENU_TEXT = "0 Stop | 1 Start | 2 Pause | 3 <n> Exit | 4 Kill | 5 Status"
    HAS_TG_AI_CHAT = False

try:
    import gspread
    HAS_GSPREAD = True
except ImportError:
    HAS_GSPREAD = False

IST = timezone(timedelta(hours=5, minutes=30))
ENGINE_VERSION = "V7.4_VWAP_ONLY_NIFTY"
GIT_COMMIT_SHA = os.getenv("GITHUB_SHA", "LOCAL")[:7]
CODE_BUILD_TAG = f"{ENGINE_VERSION} ({GIT_COMMIT_SHA})"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("VWAP_ONLY_ENGINE")

UPSTOX_ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
GSHEET_ID = os.getenv("GSHEET_ID", "17NC91VerU4oDJK2b78shPE3KML0P-VVR8sj7v4iu0AU").strip()

PAPER_MODE = os.getenv("PAPER_MODE", "true").strip().lower() == "true"
NIFTY_LIVE = os.getenv("NIFTY_LIVE", "false").strip().lower() == "true"
DAILY_LOSS_GUARD_INR = float(os.getenv("DAILY_LOSS_GUARD_INR", "-1500.0"))
MONTHLY_LOSS_GUARD_INR = float(os.getenv("MONTHLY_LOSS_GUARD_INR", "-3500.0"))
DASHBOARD_PULSE_SEC = 10.0

JOURNAL_FILE = "live_journal/trade_journal.csv"
DASHBOARD_STATE_FILE = "live_journal/dashboard_pin1_state.json"
LOCK_FILE = "live_journal/engine.lock"
UNRESOLVED_ORDERS_FILE = "live_journal/unresolved_orders.json"
JOURNAL_FIELDNAMES = [
    "trade_no", "date", "entry_time", "exit_time", "symbol", "contract", "side",
    "qty", "pnl_units", "entry_price", "exit_price", "peak_price", "max_r",
    "points", "sl", "target", "exit_reason",
    "gross_pnl", "brokerage", "taxes_other", "charges", "pnl", "day_pnl", "setup",
    "code_version",
]
INDICES = {"NIFTY": {"type": "INDEX_OPT", "tf_mins": 5, "spot_key": "NSE_INDEX|Nifty 50", "default_delta": 0.50}}

_WS_FEED_INSTANCE = None
_GSHEET_LOCK = threading.Lock()
_GSHEET_BOOK = None


def is_nifty_live() -> bool:
    return (not PAPER_MODE) and NIFTY_LIVE


def upstox_headers() -> dict:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {UPSTOX_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


def round_to_tick(price: float, tick_size: float) -> float:
    ts = tick_size if tick_size and tick_size > 0 else 0.05
    dec = max(0, len(f"{ts:.10f}".rstrip("0").split(".")[1])) if "." in f"{ts:.10f}".rstrip("0") else 0
    return round(round(price / ts) * ts, dec)


def is_overnight_dead_hours(now_ist: datetime) -> bool:
    hhmm = now_ist.strftime("%H:%M")
    return hhmm >= "23:00" or hhmm < "06:00"


def notify(msg: str, silent: bool = False):
    clean = " | ".join(line.strip() for line in msg.splitlines() if line.strip())
    log.info(f"[MIRROR] {clean}")
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        send_tg_message(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, msg, silent=silent)


def _record_unresolved_order(record: dict):
    os.makedirs(os.path.dirname(UNRESOLVED_ORDERS_FILE), exist_ok=True)
    existing = (
        json.load(open(UNRESOLVED_ORDERS_FILE, "r", encoding="utf-8"))
        if os.path.isfile(UNRESOLVED_ORDERS_FILE)
        else []
    )
    existing.append({**record, "ts_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")})
    json.dump(existing[-200:], open(UNRESOLVED_ORDERS_FILE, "w", encoding="utf-8"), indent=2)


def _read_journal_rows() -> list:
    if not os.path.isfile(JOURNAL_FILE):
        return []
    with open(JOURNAL_FILE, "r", encoding="utf-8") as f:
        r = csv.reader(f)
        next(r, None)
        return [
            {JOURNAL_FIELDNAMES[i]: (row[i] if i < len(row) else "") for i in range(len(JOURNAL_FIELDNAMES))}
            for row in r if row and len(row) >= 15
        ]


def restore_journal_from_google_sheet():
    global _GSHEET_BOOK
    if not HAS_GSPREAD or not GSHEET_ID:
        return
    with _GSHEET_LOCK:
        try:
            if _GSHEET_BOOK is None:
                gc = (
                    gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
                    if GOOGLE_CREDENTIALS_JSON
                    else gspread.service_account(filename="service_account.json")
                )
                _GSHEET_BOOK = gc.open_by_key(GSHEET_ID)
            ws = _GSHEET_BOOK.sheet1
            vals = ws.get_all_values()
            if len(vals) <= 1:
                return
            headers = [h.strip() for h in vals[0]]
            os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
            rows = []
            for rv in vals[1:]:
                if not any(str(c).strip() for c in rv):
                    continue
                d = {headers[i]: (rv[i] if i < len(rv) else "") for i in range(len(headers))}
                rows.append({k: d.get(k, "") for k in JOURNAL_FIELDNAMES})
            with open(JOURNAL_FILE, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=JOURNAL_FIELDNAMES)
                w.writeheader()
                w.writerows(rows)
            log.info(f"[GSHEET RESTORE] Synced {len(rows)} row(s).")
        except Exception as e:
            _GSHEET_BOOK = None
            log.warning(f"[GSHEET RESTORE] Skipped: {e}")


def record_trade_journal(row: dict):
    os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
    rows = _read_journal_rows() + [row]
    with open(JOURNAL_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=JOURNAL_FIELDNAMES)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in JOURNAL_FIELDNAMES})
    global _GSHEET_BOOK
    with _GSHEET_LOCK:
        if HAS_GSPREAD and GSHEET_ID:
            try:
                if _GSHEET_BOOK is None:
                    gc = (
                        gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
                        if GOOGLE_CREDENTIALS_JSON
                        else gspread.service_account(filename="service_account.json")
                    )
                    _GSHEET_BOOK = gc.open_by_key(GSHEET_ID)
                _GSHEET_BOOK.sheet1.append_row(
                    [row.get(k, "") for k in JOURNAL_FIELDNAMES],
                    value_input_option="USER_ENTERED",
                )
            except Exception:
                _GSHEET_BOOK = None


def fetch_exact_trade_charges(buy_price: float, sell_price: float, qty: int) -> dict:
    buy_val, sell_val = buy_price * qty, sell_price * qty
    turnover = buy_val + sell_val
    brokerage = 40.0
    taxes = round(
        sell_val * 0.000625
        + turnover * 0.0005
        + buy_val * 0.00003
        + turnover * 0.000001
        + (brokerage + turnover * 0.0005 + turnover * 0.000001) * 0.18,
        2,
    )
    return {"brokerage": brokerage, "taxes_other": taxes, "total": round(brokerage + taxes, 2)}


def fetch_broker_positions_map() -> dict:
    if not is_nifty_live() or not UPSTOX_ACCESS_TOKEN:
        return {}
    try:
        resp = requests.get(
            "https://api.upstox.com/v2/portfolio/short-term-positions",
            headers=upstox_headers(),
            timeout=10,
        ).json()
        out = {}
        for row in (resp.get("data") or []):
            ik = str(row.get("instrument_token") or "").replace(":", "|")
            if ik:
                out[ik] = out.get(ik, 0) + int(float(row.get("quantity") or 0))
        return out
    except Exception:
        return {}


def get_active_nifty_future() -> dict:
    for kw in ("current_month", "next_month"):
        try:
            items = requests.get(
                "https://api.upstox.com/v2/instruments/search",
                headers=upstox_headers(),
                params={
                    "query": "NIFTY",
                    "exchanges": "NSE",
                    "segments": "FUT",
                    "expiry": kw,
                    "page_number": 1,
                    "records": 10,
                },
                timeout=10,
            ).json().get("data", [])
            for it in items:
                if str(it.get("instrument_type", "")).upper() == "FUT":
                    return {
                        "instrument_key": str(it.get("instrument_key", "")),
                        "lot_size": int(float(it.get("lot_size") or 65)),
                        "tick_size": float(it.get("tick_size") or 0.05),
                    }
        except Exception:
            pass
    return {}


def get_dynamic_option_specs(spot_key: str) -> dict:
    try:
        contracts = requests.get(
            "https://api.upstox.com/v2/option/contract",
            headers=upstox_headers(),
            params={"instrument_key": spot_key},
            timeout=10,
        ).json().get("data", [])
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        expiries = sorted({c.get("expiry") for c in contracts if c.get("expiry") and c.get("expiry") >= today_str})
        sample = contracts[0] if contracts else {}
        return {
            "expiries": expiries,
            "lot_size": int(float(sample.get("lot_size") or 65)),
            "tick_size": float(sample.get("tick_size") or 0.05),
            "step": 50,
        }
    except Exception:
        return {"expiries": [], "lot_size": 65, "tick_size": 0.05, "step": 50}


def fetch_intraday_candles(instrument_key: str, interval_min: int = 1) -> pd.DataFrame:
    if not instrument_key:
        return pd.DataFrame()
    enc = requests.utils.quote(instrument_key, safe="")
    try:
        candles = requests.get(
            f"https://api.upstox.com/v3/historical-candle/intraday/{enc}/minutes/{int(interval_min)}",
            headers=upstox_headers(),
            timeout=10,
        ).json().get("data", {}).get("candles", [])
        if not candles:
            return pd.DataFrame()
        df = pd.DataFrame(
            candles,
            columns=["timestamp", "open", "high", "low", "close", "volume", "oi"],
        ).sort_values("timestamp").reset_index(drop=True)
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        for col in ["open", "high", "low", "close", "volume", "oi"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        return df
    except Exception:
        return pd.DataFrame()


def fetch_ltp_quote(instrument_keys: list) -> dict:
    out, missing = {}, list(instrument_keys or [])
    if _WS_FEED_INSTANCE is not None:
        ws_map = _WS_FEED_INSTANCE.get_quotes_map(missing)
        missing = [
            k for k in missing
            if k.replace(":", "|") not in ws_map or out.update({k.replace(":", "|"): ws_map[k.replace(":", "|")]})
        ]
    if missing:
        try:
            raw = requests.get(
                "https://api.upstox.com/v2/market-quote/quotes",
                headers=upstox_headers(),
                params={"instrument_key": ",".join(missing[:100])},
                timeout=10,
            ).json().get("data", {})
            for k, v in raw.items():
                out[k] = out[k.replace(":", "|")] = v
        except Exception:
            pass
    return out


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


class NiftyVwapOnlyEngine:
    def __init__(self):
        self.expiries, self.fut_contracts = {}, {}
        self.ws_feed = None
        self.pos_lock = threading.Lock()
        self.dashboard_lock = threading.Lock()
        self.dashboard_msg_id = None
        self.dashboard_pin2_id = None
        if os.path.isfile(DASHBOARD_STATE_FILE):
            try:
                st = json.load(open(DASHBOARD_STATE_FILE, "r", encoding="utf-8"))
                if st.get("date") == datetime.now(IST).strftime("%Y-%m-%d"):
                    self.dashboard_msg_id = st.get("message_id")
            except Exception:
                pass
        self.dashboard_pulse = False
        self.closed_trades, self.trade_counter = [], 0
        self.day_pnl = self.month_pnl = 0.0
        self.bot_status_text = "BOT LIVE"
        self.entries_paused = self.kill_locked = self.stop_requested = False
        self.last_telem_fp = ""
        self.last_telem_ts = 0.0

        self.order_manager = UpstoxOrderManager(
            access_token=UPSTOX_ACCESS_TOKEN,
            paper_mode=not is_nifty_live(),
            notify_fn=notify,
            enable_v3=True,
            use_sandbox=False,
        )
        self.vwap_bot = VwapBotEngine(paper_mode=not is_nifty_live())
        self.tg_chat = (
            TelegramAIChat(engine=self, tg_token=TELEGRAM_BOT_TOKEN, tg_chat_id=TELEGRAM_CHAT_ID)
            if HAS_TG_AI_CHAT else None
        )

    def acquire_lock(self) -> bool:
        os.makedirs("live_journal", exist_ok=True)
        pid = os.getpid()
        if os.path.isfile(LOCK_FILE):
            try:
                st = json.load(open(LOCK_FILE, "r", encoding="utf-8"))
                if int(st.get("pid", 0)) not in (0, pid) and (time.time() - float(st.get("ts", 0))) < 21600:
                    os.kill(int(st["pid"]), 0)
                    return False
            except Exception:
                pass
        json.dump({"pid": pid, "ts": time.time()}, open(LOCK_FILE, "w", encoding="utf-8"))
        return True

    def release_lock(self):
        if os.path.isfile(LOCK_FILE):
            os.remove(LOCK_FILE)

    def _execute_events(self, events, now_ist: datetime):
        for ev in events:
            p = ev.payload
            if ev.kind == "TELEMETRY":
                fp = f"{p.get('armed')}|{p.get('arm_t')}|{p.get('status')}|{round(float(p.get('close', 0)), 1)}"
                if fp != self.last_telem_fp or (time.time() - self.last_telem_ts) >= 240:
                    self.last_telem_fp, self.last_telem_ts = fp, time.time()
                    notify(format_vwap_telemetry_msg(p), silent=True)
            elif ev.kind == "ENTRY":
                if self.kill_locked or self.entries_paused or now_ist.strftime("%H:%M") >= "14:45":
                    continue
                opt = p["opt"]
                limit_px = round_to_tick(float(opt["ltp"]) * 1.015, p["tick_sz"])
                ok, oid = self.order_manager.place_limit_order(
                    opt["instrument_key"], "BUY", p["qty"], limit_px, tag=ENGINE_VERSION, tick_size=p["tick_sz"]
                )
                if not ok:
                    _record_unresolved_order({"kind": "ENTRY", "ik": opt["instrument_key"], "oid": oid})
                    continue
                st, avg_px, _ = self.order_manager.wait_for_fill(oid, timeout_sec=60, is_exit=False)
                if st == "complete":
                    fill_px = float(avg_px or opt["ltp"])
                    self.vwap_bot.confirm_entry(p, fill_px, now_ist)
                    notify(f"🚀 <b>VWAP ENTRY</b> | {opt['trading_symbol']} | BUY {p['qty']} @ ₹{fill_px:.2f}", silent=False)
            elif ev.kind == "EXIT":
                pos = p["pos"]
                limit_px = round_to_tick(float(p["opt_ltp"]) * 0.985, p["tick_sz"])
                ok, oid = self.order_manager.place_limit_order(
                    pos["instrument_key"], "SELL", p["qty"], limit_px,
                    tag="VWAP_EXIT", skip_margin_check=True, tick_size=p["tick_sz"]
                )
                st, avg_px, _ = self.order_manager.wait_for_fill(oid, timeout_sec=60, is_exit=True) if ok else ("error", 0.0, "")
                if st == "complete" or now_ist.strftime("%H:%M") >= "15:15":
                    exit_px = float(avg_px or p["opt_ltp"])
                    gross = round((exit_px - float(pos["entry_price"])) * p["qty"], 2)
                    chg = fetch_exact_trade_charges(float(pos["entry_price"]), exit_px, p["qty"])
                    net_pnl = round(gross - chg["total"], 2)
                    self.day_pnl = round(self.day_pnl + net_pnl, 2)
                    self.month_pnl = round(self.month_pnl + net_pnl, 2)
                    self.trade_counter += 1
                    row = {
                        "trade_no": self.trade_counter, "date": now_ist.strftime("%Y-%m-%d"),
                        "entry_time": pos["entry_time"], "exit_time": now_ist.strftime("%H:%M:%S"),
                        "symbol": "NIFTY", "contract": pos["contract"], "side": pos["side"],
                        "qty": p["qty"], "pnl_units": p["qty"], "entry_price": pos["entry_price"],
                        "exit_price": exit_px, "peak_price": pos["peak_price"], "max_r": pos["max_r"],
                        "points": round(exit_px - float(pos["entry_price"]), 2), "sl": pos["sl"], "target": pos["target"],
                        "exit_reason": p["exit_reason"], "gross_pnl": gross, "brokerage": chg["brokerage"],
                        "taxes_other": chg["taxes_other"], "charges": chg["total"], "pnl": net_pnl,
                        "day_pnl": self.day_pnl, "setup": pos["setup"], "code_version": ENGINE_VERSION,
                    }
                    with self.pos_lock:
                        self.closed_trades.append(row)
                    record_trade_journal(row)
                    self.vwap_bot.confirm_exit(p["pos_key"], net_pnl)
                    notify(
                        f"🏁 <b>VWAP EXIT</b> | {pos['contract']} | {p['exit_reason']} @ ₹{exit_px:.2f} | Net ₹{net_pnl:+.2f}",
                        silent=False,
                    )

    def run(self):
        global _WS_FEED_INSTANCE
        now_ist = datetime.now(IST)

        if now_ist.weekday() >= 5:
            wk = "SUNDAY (WEEKEND)" if now_ist.weekday() == 6 else "SATURDAY (WEEKEND)"
            self.bot_status_text = f"MARKET CLOSED ({wk})"
            notify(
                f"🔴 <b>MARKET CLOSED • {wk}</b>\n"
                f"📅 <code>{now_ist.strftime('%d-%b-%Y (%A)')}</code>\n"
                f"💤 <i>आज बाजार बंद आहे.</i>",
                silent=False,
            )
            self.release_lock()
            return

        if is_overnight_dead_hours(now_ist):
            self.bot_status_text = "WINDOW CLOSED (06:00-23:00 IST)"
            notify(
                f"💤 <b>ENGINE STANDBY</b> | <code>{now_ist.strftime('%H:%M IST')}</code> (Window: 06:00–23:00 IST)",
                silent=True,
            )
            self.release_lock()
            return

        if not UPSTOX_ACCESS_TOKEN or not self.acquire_lock():
            return

        signal.signal(signal.SIGTERM, lambda s, f: setattr(self, "stop_requested", True))
        signal.signal(signal.SIGINT, lambda s, f: setattr(self, "stop_requested", True))

        restore_journal_from_google_sheet()
        all_rows = _read_journal_rows()
        today_str = now_ist.strftime("%Y-%m-%d")
        self.month_pnl = round(
            sum(float(r.get("pnl") or 0) for r in all_rows if str(r.get("date", "")).startswith(now_ist.strftime("%Y-%m"))),
            2,
        )
        self.closed_trades = [
            r for r in all_rows
            if str(r.get("date", "")) == today_str and str(r.get("symbol", "")).upper() == "NIFTY"
        ]
        self.day_pnl = round(sum(float(r.get("pnl") or 0) for r in self.closed_trades), 2)
        self.trade_counter = max([int(float(r.get("trade_no") or 0)) for r in self.closed_trades] + [0])

        fut = get_active_nifty_future()
        self.fut_contracts["NIFTY"] = fut
        specs = get_dynamic_option_specs(INDICES["NIFTY"]["spot_key"])
        self.expiries["NIFTY"] = specs["expiries"]
        INDICES["NIFTY"].update({"lot_size": specs["lot_size"], "tick_size": specs["tick_size"], "step": specs["step"]})

        if is_nifty_live():
            self.vwap_bot.reconcile_positions_with_broker(fetch_broker_positions_map())

        keys = ["NSE_INDEX|India VIX", INDICES["NIFTY"]["spot_key"]] + (
            [fut["instrument_key"]] if fut.get("instrument_key") else []
        )
        self.ws_feed = UpstoxMarketFeedV3(UPSTOX_ACCESS_TOKEN, keys, mode="full")
        _WS_FEED_INSTANCE = self.ws_feed
        self.ws_feed.start()
        if self.tg_chat is not None:
            self.tg_chat.start()
            self.tg_chat._send_reply(CONTROL_MENU_TEXT)

        notify(
            f"🌅 <b>{ENGINE_VERSION} • ONLINE</b> | <code>{CODE_BUILD_TAG}</code> | "
            f"Window: 06:00–23:00 IST | Guards: Day {DAILY_LOSS_GUARD_INR:.0f} / Month {MONTHLY_LOSS_GUARD_INR:.0f}",
            silent=False,
        )
        last_dash = 0.0
        try:
            while not self.stop_requested:
                now_ist = datetime.now(IST)
                hhmm = now_ist.strftime("%H:%M")

                if self.day_pnl <= DAILY_LOSS_GUARD_INR or self.month_pnl <= MONTHLY_LOSS_GUARD_INR:
                    self.kill_locked = True
                    self.entries_paused = True

                self.vwap_bot.month_realized_pnl = self.month_pnl
                fut_ik = fut.get("instrument_key", "")
                exp_d = (self.expiries.get("NIFTY") or [""])[0]
                df_1m = fetch_intraday_candles(fut_ik or INDICES["NIFTY"]["spot_key"], 1)
                chain = fetch_option_chain(INDICES["NIFTY"]["spot_key"], exp_d) if exp_d else []
                pos_keys = [p.get("instrument_key") for p in self.vwap_bot.active_positions.values() if p.get("instrument_key")]
                quotes = fetch_ltp_quote([INDICES["NIFTY"]["spot_key"]] + ([fut_ik] if fut_ik else []) + pos_keys)
                ws_fut_ltp = (
                    float((quotes.get(fut_ik.replace(":", "|")) or {}).get("last_price") or 0.0)
                    if fut_ik else 0.0
                )

                events = self.vwap_bot.evaluate_cycle(
                    now_ist,
                    INDICES["NIFTY"],
                    fut_ik,
                    exp_d,
                    df_1m,
                    chain,
                    quotes,
                    ws_fut_ltp=ws_fut_ltp,
                    entries_paused=(self.entries_paused or self.kill_locked or hhmm >= "14:45"),
                )
                self._execute_events(events, now_ist)

                if (time.time() - last_dash) >= DASHBOARD_PULSE_SEC:
                    last_dash = time.time()
                    with self.dashboard_lock:
                        render_v7_dashboard(
                            self, hhmm, fetch_ltp_quote, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
                            ENGINE_VERSION, not is_nifty_live(),
                        )
                if hhmm >= "23:00":
                    self.bot_status_text = "WINDOW CLOSED (23:00 IST)"
                    break
                time.sleep(8)
        finally:
            if "STOPPED" not in self.bot_status_text and "CLOSED" not in self.bot_status_text:
                self.bot_status_text = "MARKET CLOSED"
            with self.dashboard_lock:
                render_v7_dashboard(
                    self, datetime.now(IST).strftime("%H:%M"), fetch_ltp_quote,
                    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ENGINE_VERSION, not is_nifty_live(),
                )
            if self.tg_chat is not None:
                self.tg_chat._send_reply(f"🔴 <b>{self.bot_status_text}</b> — IVR polling stopped.")
                self.tg_chat.stop()
            self.release_lock()


if __name__ == "__main__":
    NiftyVwapOnlyEngine().run()
