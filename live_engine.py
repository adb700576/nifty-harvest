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

try:
    import gspread
    HAS_GSPREAD = True
except ImportError:
    HAS_GSPREAD = False

try:
    from telegram_dashboard import render_v7_dashboard
    HAS_TG_DASHBOARD = True
except ImportError:
    HAS_TG_DASHBOARD = False

try:
    from order_manager import UpstoxOrderManager, EXIT_ALLOWED_TAGS
    HAS_ORDER_MANAGER = True
except ImportError:
    EXIT_ALLOWED_TAGS = {"EMERGENCY_EXIT", "KILL_SWITCH_EXIT", "SL_EXIT", "TARGET_EXIT", "EOD_EXIT", "EOD_SQ_OFF", "VWAP_EXIT"}
    HAS_ORDER_MANAGER = False

try:
    from vwap_bot import VwapBotEngine
    HAS_VWAP_BOT = True
except ImportError:
    HAS_VWAP_BOT = False

try:
    from upstox_ws_v3 import UpstoxMarketFeedV3
    HAS_WS_V3 = True
except ImportError:
    HAS_WS_V3 = False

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

INDEX_EXIT_TIME = "15:45"
DASHBOARD_PULSE_SEC = 10.0
DEFAULT_ATM_DELTA = 0.50

JOURNAL_FILE = "live_journal/trade_journal.csv"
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

INDICES = {
    "NIFTY": {
        "type": "INDEX_OPT",
        "tf_mins": 5,
        "spot_key": "NSE_INDEX|Nifty 50",
        "default_delta": DEFAULT_ATM_DELTA,
    }
}

_WS_FEED_INSTANCE = None
_GSHEET_LOCK = threading.Lock()
_GSHEET_BOOK = None
_ORDER_MANAGER_INSTANCE = None
_EXIT_RETRY_STATE = {}
_EXIT_RETRY_LOCK = threading.Lock()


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
    decimals = max(0, len(f"{ts:.10f}".rstrip("0").split(".")[1])) if "." in f"{ts:.10f}".rstrip("0") else 0
    return round(round(price / ts) * ts, decimals)


def _sf(v, d=0.0) -> float:
    try:
        return float(v) if v not in (None, "") else d
    except Exception:
        return d


def _si(v, d=0) -> int:
    try:
        return int(float(v)) if v not in (None, "") else d
    except Exception:
        return d


def is_overnight_dead_hours(now_ist: datetime) -> bool:
    hhmm = now_ist.strftime("%H:%M")
    return hhmm >= "23:36" or hhmm < "08:30"


def notify(msg: str, silent: bool = False):
    clean = " | ".join(line.strip() for line in msg.splitlines() if line.strip())
    log.info(f"[MIRROR] {clean}")
    if is_overnight_dead_hours(datetime.now(IST)) or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": msg,
                "parse_mode": "HTML",
                "disable_notification": silent,
            },
            timeout=10,
        )
    except Exception as e:
        log.warning(f"Telegram send error: {e}")


def _record_unresolved_order(record: dict):
    try:
        os.makedirs(os.path.dirname(UNRESOLVED_ORDERS_FILE), exist_ok=True)
        existing = []
        if os.path.isfile(UNRESOLVED_ORDERS_FILE):
            with open(UNRESOLVED_ORDERS_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f) or []
        existing.append({**record, "ts_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")})
        with open(UNRESOLVED_ORDERS_FILE, "w", encoding="utf-8") as f:
            json.dump(existing[-200:], f, indent=2)
    except Exception as e:
        log.warning(f"[UNRESOLVED LOG] Warning: {e}")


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


def _read_journal_rows() -> list:
    if not os.path.isfile(JOURNAL_FILE):
        return []
    rows = []
    try:
        with open(JOURNAL_FILE, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            next(reader, None)
            for r in reader:
                if r and len(r) >= 15:
                    rows.append({
                        JOURNAL_FIELDNAMES[i]: (r[i] if i < len(r) else "")
                        for i in range(len(JOURNAL_FIELDNAMES))
                    })
    except Exception as e:
        log.warning(f"Journal read warning: {e}")
    return rows


def load_monthly_pnl_from_journal(ym_prefix: str) -> float:
    total = 0.0
    for r in _read_journal_rows():
        if str(r.get("date", "")).startswith(ym_prefix):
            total += _sf(r.get("pnl"), 0.0)
    return round(total, 2)


def _get_gsheet_ws():
    global _GSHEET_BOOK
    if not HAS_GSPREAD or not GSHEET_ID:
        return None
    try:
        if _GSHEET_BOOK is None:
            if GOOGLE_CREDENTIALS_JSON:
                gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
            elif os.path.isfile("service_account.json"):
                gc = gspread.service_account(filename="service_account.json")
            else:
                return None
            _GSHEET_BOOK = gc.open_by_key(GSHEET_ID)
        return _GSHEET_BOOK.sheet1
    except Exception:
        _GSHEET_BOOK = None
        return None


def record_trade_journal(row: dict):
    os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)
    rows = _read_journal_rows()
    rows.append(row)
    try:
        with open(JOURNAL_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=JOURNAL_FIELDNAMES)
            writer.writeheader()
            for r in rows:
                writer.writerow({k: r.get(k, "") for k in JOURNAL_FIELDNAMES})
    except Exception as e:
        log.error(f"Journal write error: {e}")

    with _GSHEET_LOCK:
        try:
            ws = _get_gsheet_ws()
            if ws is not None:
                ws.append_row([row.get(k, "") for k in JOURNAL_FIELDNAMES], value_input_option="USER_ENTERED")
        except Exception as e:
            log.warning(f"[GSHEET] Sync warning: {e}")


def fetch_exact_trade_charges(instrument_key: str, buy_price: float, sell_price: float, qty: int, seg_type: str = "INDEX_OPT") -> dict:
    buy_val, sell_val = buy_price * qty, sell_price * qty
    turnover = buy_val + sell_val
    brokerage = 40.0
    stt = sell_val * 0.000625
    txn = turnover * 0.0005
    stamp = buy_val * 0.00003
    sebi = turnover * 0.000001
    gst = (brokerage + txn + sebi) * 0.18
    taxes = round(stt + txn + stamp + sebi + gst, 2)
    return {"brokerage": brokerage, "taxes_other": taxes, "total": round(brokerage + taxes, 2)}


def get_active_nifty_future() -> dict:
    url = "https://api.upstox.com/v2/instruments/search"
    for kw in ("current_month", "next_month"):
        try:
            items = requests.get(
                url,
                headers=upstox_headers(),
                params={"query": "NIFTY", "exchanges": "NSE", "segments": "FUT", "expiry": kw, "page_number": 1, "records": 10},
                timeout=10,
            ).json().get("data", [])
            for it in items:
                if str(it.get("instrument_type", "")).upper() == "FUT":
                    return {
                        "instrument_key": str(it.get("instrument_key", "")),
                        "lot_size": _si(it.get("lot_size"), 65) or 65,
                        "pnl_multiplier": _si(it.get("lot_size"), 65) or 65,
                        "tick_size": _sf(it.get("tick_size"), 0.05) or 0.05,
                        "trading_symbol": str(it.get("trading_symbol", "NIFTY FUT")),
                    }
        except Exception as e:
            log.warning(f"[NIFTY FUT] Search error ({kw}): {e}")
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
        if not contracts:
            return {"expiries": expiries, "lot_size": 65, "tick_size": 0.05, "step": 50}
        sample = contracts[0]
        strikes = sorted({float(c.get("strike_price", 0)) for c in contracts if float(c.get("strike_price", 0)) > 0})
        diffs = [round(strikes[i + 1] - strikes[i], 2) for i in range(len(strikes) - 1) if (strikes[i + 1] - strikes[i]) > 0]
        return {
            "expiries": expiries,
            "lot_size": _si(sample.get("lot_size"), 65) or 65,
            "tick_size": _sf(sample.get("tick_size"), 0.05) or 0.05,
            "step": int(min(diffs)) if diffs else 50,
        }
    except Exception:
        return {"expiries": [], "lot_size": 65, "tick_size": 0.05, "step": 50}


def fetch_intraday_candles(instrument_key: str, interval_min: int = 1) -> pd.DataFrame:
    if not instrument_key:
        return pd.DataFrame()
    enc = requests.utils.quote(instrument_key, safe="")
    url = f"https://api.upstox.com/v3/historical-candle/intraday/{enc}/minutes/{int(interval_min)}"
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


def fetch_ltp_quote(instrument_keys: list) -> dict:
    if not instrument_keys:
        return {}
    out = {}
    missing = list(instrument_keys)
    if _WS_FEED_INSTANCE is not None:
        ws_map = _WS_FEED_INSTANCE.get_quotes_map(instrument_keys)
        missing = []
        for k in instrument_keys:
            nk = k.replace(":", "|")
            if nk in ws_map:
                out[nk] = ws_map[nk]
            else:
                missing.append(k)
    if missing:
        try:
            raw = requests.get(
                "https://api.upstox.com/v2/market-quote/quotes",
                headers=upstox_headers(),
                params={"instrument_key": ",".join(missing[:100])},
                timeout=10,
            ).json().get("data", {})
            for k, v in raw.items():
                out[k] = v
                out[k.replace(":", "|")] = v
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


def place_guarded_order(instrument_key: str, qty: int, side: str, ltp: float, tick_size: float = 0.05, tag: str = "VWAP") -> dict:
    global _ORDER_MANAGER_INSTANCE
    side_u = str(side).upper()
    if int(qty) <= 0 or side_u not in ("BUY", "SELL") or float(ltp) <= 0:
        return {"status": "error", "message": "Invalid order params"}

    if not is_nifty_live():
        log.info(f"[PAPER ORDER] {side_u} {qty} x {instrument_key} @ ₹{ltp:.2f}")
        return {"status": "success", "fill_price": float(ltp), "filled_quantity": int(qty)}

    is_exit = side_u == "SELL"
    order_tag = ("VWAP_EXIT" if is_exit else ENGINE_VERSION)[:40]
    key = f"{instrument_key}:{side_u}:{int(qty)}:{order_tag}"
    now = time.time()
    with _EXIT_RETRY_LOCK:
        st = _EXIT_RETRY_STATE.get(key)
        if (not is_exit) and st and (st.get("exhausted") or now < st.get("cooldown_until", 0.0)):
            return {"status": "throttled", "fill_price": 0.0, "filled_quantity": 0}

    if not HAS_ORDER_MANAGER:
        return {"status": "error", "message": "UpstoxOrderManager missing"}

    if _ORDER_MANAGER_INSTANCE is None:
        _ORDER_MANAGER_INSTANCE = UpstoxOrderManager(
            access_token=UPSTOX_ACCESS_TOKEN,
            paper_mode=False,
            notify_fn=notify,
            enable_v3=True,
            use_sandbox=False,
        )

    buf = 1.015 if side_u == "BUY" else 0.985
    limit_px = round_to_tick(float(ltp) * buf, tick_size)
    ok, oid = _ORDER_MANAGER_INSTANCE.place_limit_order(
        instrument_token=instrument_key,
        side=side_u,
        qty=int(qty),
        price=limit_px,
        tag=order_tag,
        skip_margin_check=is_exit,
        product="I",
        auto_slice=True,
        tick_size=tick_size,
        order_type="LIMIT",
    )
    if not ok:
        res = {"status": "error", "message": str(oid)}
        _record_unresolved_order({"instrument_key": instrument_key, "side": side_u, "qty": qty, "res": res})
    else:
        fill_status, avg_px, reason = _ORDER_MANAGER_INSTANCE.wait_for_fill(oid, timeout_sec=60, poll_interval=1.5, is_exit=is_exit)
        if fill_status == "complete":
            res = {"status": "success", "fill_price": float(avg_px or ltp), "filled_quantity": int(qty), "order_id": oid}
        elif is_exit and datetime.now(IST).strftime("%H:%M") >= "15:15":
            _ORDER_MANAGER_INSTANCE.exit_all_positions_api(segment="NSE_FO")
            res = {"status": "timeout_cancelled", "fill_price": 0.0, "filled_quantity": 0, "order_id": oid, "message": f"{fill_status}: {reason}"}
            _record_unresolved_order({"instrument_key": instrument_key, "side": side_u, "qty": qty, "res": res})
        else:
            res = {"status": fill_status if fill_status in ("rejected", "cancelled", "timeout_cancelled") else "unresolved", "message": f"{fill_status}: {reason}", "order_id": oid}
            _record_unresolved_order({"instrument_key": instrument_key, "side": side_u, "qty": qty, "res": res})

    with _EXIT_RETRY_LOCK:
        if res.get("status") == "success":
            _EXIT_RETRY_STATE.pop(key, None)
        else:
            st = _EXIT_RETRY_STATE.setdefault(key, {"failures": 0, "cooldown_until": 0.0, "exhausted": False})
            st["failures"] += 1
            st["cooldown_until"] = time.time() + 60.0
            if (not is_exit) and st["failures"] >= 2:
                st["exhausted"] = True
    return res


class NiftyVwapOnlyEngine:
    def __init__(self):
        self.expiries = {}
        self.fut_contracts = {}
        self.ws_feed = None
        self.pos_lock = threading.Lock()
        self.dashboard_lock = threading.Lock()
        self.dashboard_msg_id = load_saved_dashboard_id()
        self.dashboard_pulse = False
        self.closed_trades = []
        self.trade_counter = 0
        self.day_pnl = 0.0
        self.month_pnl = 0.0
        self.bot_status_text = "BOT LIVE"
        self.stop_requested = False

        self.vwap_bot = (
            VwapBotEngine(paper_mode=not is_nifty_live(), sandbox_mode=False, dashboard_router=None)
            if HAS_VWAP_BOT else None
        )

    def _next_trade_no(self) -> int:
        with self.pos_lock:
            self.trade_counter = max(self.trade_counter, len(self.closed_trades)) + 1
            return self.trade_counter

    def _add_day_pnl(self, net_pnl: float) -> float:
        self.day_pnl = round(self.day_pnl + float(net_pnl), 2)
        self.month_pnl = round(self.month_pnl + float(net_pnl), 2)
        return self.day_pnl

    def _register_closed_trade(self, row: dict):
        with self.pos_lock:
            self.closed_trades.append(dict(row))

    def acquire_lock(self) -> bool:
        os.makedirs("live_journal", exist_ok=True)
        pid = os.getpid()
        if os.path.isfile(LOCK_FILE):
            try:
                st = json.load(open(LOCK_FILE, "r", encoding="utf-8"))
                old_pid = int(st.get("pid", 0))
                if old_pid and old_pid != pid and (time.time() - float(st.get("ts", 0))) < 21600:
                    os.kill(old_pid, 0)
                    log.warning(f"[OVERLAP GUARD] PID {old_pid} already running.")
                    return False
            except Exception:
                pass
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "ts": time.time()}, f)
        return True

    def release_lock(self):
        try:
            if os.path.isfile(LOCK_FILE):
                os.remove(LOCK_FILE)
        except Exception:
            pass

    def load_state(self):
        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        self.month_pnl = load_monthly_pnl_from_journal(now_ist.strftime("%Y-%m"))
        self.closed_trades = []
        self.day_pnl = 0.0
        for r in _read_journal_rows():
            if str(r.get("date", "")) == today_str and str(r.get("symbol", "")).upper() == "NIFTY":
                pnl = _sf(r.get("pnl"), 0.0)
                t_no = _si(r.get("trade_no"), len(self.closed_trades) + 1)
                self.closed_trades.append({**r, "trade_no": t_no, "pnl": pnl})
                self.day_pnl = round(self.day_pnl + pnl, 2)
                self.trade_counter = max(self.trade_counter, t_no)
        log.info(f"[STATE LOADED] {len(self.closed_trades)} trade(s) today | Day ₹{self.day_pnl:+.2f} | Month ₹{self.month_pnl:+.2f}")

    def init_nifty(self):
        fut = get_active_nifty_future()
        self.fut_contracts["NIFTY"] = fut
        specs = get_dynamic_option_specs(INDICES["NIFTY"]["spot_key"])
        self.expiries["NIFTY"] = specs["expiries"]
        INDICES["NIFTY"]["lot_size"] = specs["lot_size"]
        INDICES["NIFTY"]["pnl_multiplier"] = specs["lot_size"]
        INDICES["NIFTY"]["tick_size"] = specs["tick_size"]
        INDICES["NIFTY"]["step"] = specs["step"]

    def start_ws(self):
        global _WS_FEED_INSTANCE
        if not HAS_WS_V3:
            return
        keys = ["NSE_INDEX|India VIX", INDICES["NIFTY"]["spot_key"]]
        fut_ik = self.fut_contracts.get("NIFTY", {}).get("instrument_key")
        if fut_ik:
            keys.append(fut_ik)
        self.ws_feed = UpstoxMarketFeedV3(UPSTOX_ACCESS_TOKEN, keys, mode="full")
        _WS_FEED_INSTANCE = self.ws_feed
        self.ws_feed.start()

    def render_dashboard(self, hhmm: str):
        if not HAS_TG_DASHBOARD:
            return
        with self.dashboard_lock:
            render_v7_dashboard(
                engine=self,
                hhmm=hhmm,
                fetch_quotes_fn=fetch_ltp_quote,
                tg_token=TELEGRAM_BOT_TOKEN,
                tg_chat_id=TELEGRAM_CHAT_ID,
                engine_version=ENGINE_VERSION,
                paper_mode=not is_nifty_live(),
            )

    def run(self):
        if not UPSTOX_ACCESS_TOKEN:
            log.error("UPSTOX_ACCESS_TOKEN missing!")
            sys.exit(1)
        if not self.acquire_lock():
            return

        now_ist = datetime.now(IST)
        if is_overnight_dead_hours(now_ist) or now_ist.weekday() >= 5:
            self.release_lock()
            return

        signal.signal(signal.SIGTERM, lambda s, f: setattr(self, "stop_requested", True))
        signal.signal(signal.SIGINT, lambda s, f: setattr(self, "stop_requested", True))

        self.load_state()
        self.init_nifty()
        self.start_ws()

        mode_lbl = "LIVE: NIFTY" if is_nifty_live() else "PAPER: NIFTY"
        notify(
            f"🌅 <b>{ENGINE_VERSION} • ONLINE</b>\n"
            f"🏷️ <code>{CODE_BUILD_TAG}</code> | <b>Mode:</b> <code>{mode_lbl}</code>\n"
            f"⚡ <b>VWAP Bot:</b> <code>NIFTY 5m | SL Tight 15:10 | EOD 15:15</code>\n"
            f"🛡️ <b>Guards:</b> <code>Day {DAILY_LOSS_GUARD_INR:,.0f} | Month {MONTHLY_LOSS_GUARD_INR:,.0f}</code>"
        )

        last_dash_ts = 0.0
        while not self.stop_requested:
            now_ist = datetime.now(IST)
            hhmm = now_ist.strftime("%H:%M")

            if self.vwap_bot is not None:
                self.vwap_bot.month_realized_pnl = self.month_pnl
                try:
                    self.vwap_bot.run_cycle(
                        now_ist=now_ist,
                        indices_cfg=INDICES,
                        fut_contracts=self.fut_contracts,
                        expiries_map=self.expiries,
                        fetch_intraday_fn=fetch_intraday_candles,
                        fetch_chain_fn=fetch_option_chain,
                        fetch_quotes_fn=fetch_ltp_quote,
                        place_order_fn=place_guarded_order,
                        fetch_charges_fn=fetch_exact_trade_charges,
                        record_journal_fn=record_trade_journal,
                        notify_fn=notify,
                        get_next_trade_no_fn=self._next_trade_no,
                        add_day_pnl_fn=self._add_day_pnl,
                        register_closed_trade_fn=self._register_closed_trade,
                        ws_feed=self.ws_feed,
                    )
                except Exception as e:
                    log.warning(f"[VWAP BOT] Cycle warning: {e}")

            if (time.time() - last_dash_ts) >= DASHBOARD_PULSE_SEC:
                last_dash_ts = time.time()
                try:
                    self.render_dashboard(hhmm)
                except Exception:
                    pass

            if hhmm >= "15:50":
                break
            time.sleep(8)

        self.bot_status_text = "MARKET CLOSED"
        self.render_dashboard(datetime.now(IST).strftime("%H:%M"))
        self.release_lock()


if __name__ == "__main__":
    NiftyVwapOnlyEngine().run()
