import os
import json
import time
import logging
import requests
import pandas as pd
import numpy as np
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("VWAP_ONLY_ENGINE")

VWAP_BOT_STATE_FILE = "live_journal/vwap_bot_state.json"

VWAP_ENTRY_START = "09:20"
VWAP_ENTRY_CUTOFF = "14:45"
VWAP_SL_TIGHTEN_TIME = "15:10"
VWAP_EXIT_TIME = "15:15"
VWAP_POST_CLOSE_SKIP_TIME = "15:20"

VWAP_PULLBACK_ATR = 0.45
REJECTION_BUFFER_ATR = 0.05
MIN_FUT_RISK_PTS = 5.0
WIDE_SL_PTS = 45.0
TARGET_RR_NORMAL = 2.0
TARGET_RR_WIDE_SL = 1.5
ATR_EXPAND_RATIO = 1.05
ARM_LOOKBACK_BARS = 12
RECLAIM_RESET_BARS = 2
USE_PCR_INTERLOCK = True
PCR_REGIME_DEADBAND = 0.02
TG_TELEMETRY_COOLDOWN_SEC = 240
MAX_DAILY_LOSS_INR = -1500.0
MAX_MONTHLY_LOSS_INR = -3500.0

BROKERAGE_PER_TRADE_INR = 40.0
EST_TAXES_SLIPPAGE_INR = 110.0
EST_ROUNDTRIP_CHARGES_INR = BROKERAGE_PER_TRADE_INR + EST_TAXES_SLIPPAGE_INR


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


def _hhmm_to_min(hhmm: str) -> int:
    p = str(hhmm).split(":")
    return int(p[0]) * 60 + int(p[1])


def _safe_notify(notify_fn, msg: str, silent: bool = False):
    if not notify_fn:
        return
    try:
        notify_fn(msg, silent=silent)
    except TypeError:
        notify_fn(msg)


def _extract_quote_ltp(q: dict) -> float:
    if not isinstance(q, dict):
        return 0.0
    for k in ("last_price", "ltp", "close_price"):
        v = _sf(q.get(k), 0.0)
        if v > 0:
            return v
    ohlc = q.get("ohlc") or {}
    return _sf(ohlc.get("close") or ohlc.get("open"), 0.0)


def build_5m_vwap_features(df_1m: pd.DataFrame, ws_fut_ltp: float = 0.0, now_ist: datetime = None) -> pd.DataFrame:
    if df_1m is None or df_1m.empty:
        return pd.DataFrame()
    d = df_1m.copy()
    d["timestamp"] = pd.to_datetime(d["timestamp"])
    if getattr(d["timestamp"].dt, "tz", None) is not None:
        d["timestamp"] = d["timestamp"].dt.tz_convert(IST).dt.tz_localize(None)
    d = d.sort_values("timestamp").drop_duplicates("timestamp", keep="last").reset_index(drop=True)

    d = d[d["timestamp"].dt.strftime("%H:%M") >= "09:15"].copy()
    if d.empty:
        return pd.DataFrame()

    if ws_fut_ltp > 0 and now_ist is not None:
        cur_bucket = now_ist.replace(tzinfo=None).replace(second=0, microsecond=0)
        last_ts = d["timestamp"].iloc[-1]
        if cur_bucket > last_ts:
            d = pd.concat([
                d,
                pd.DataFrame([{
                    "timestamp": cur_bucket,
                    "open": ws_fut_ltp,
                    "high": ws_fut_ltp,
                    "low": ws_fut_ltp,
                    "close": ws_fut_ltp,
                    "volume": 0.0,
                    "oi": d["oi"].iloc[-1],
                }])
            ], ignore_index=True)
        else:
            idx = d.index[-1]
            d.loc[idx, "close"] = ws_fut_ltp
            d.loc[idx, "high"] = max(_sf(d.loc[idx, "high"]), ws_fut_ltp)
            d.loc[idx, "low"] = min(_sf(d.loc[idx, "low"]) or ws_fut_ltp, ws_fut_ltp)

    d = d.set_index("timestamp")
    agg = d.resample("5min", label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
        "oi": "last",
    }).dropna(subset=["open", "high", "low", "close"]).reset_index()

    if agg.empty:
        return pd.DataFrame()

    agg["trade_date"] = agg["timestamp"].dt.strftime("%Y-%m-%d")
    tp = (agg["high"] + agg["low"] + agg["close"]) / 3.0
    vol = agg["volume"].clip(lower=0.0)
    pv = tp * vol
    cum_pv = pv.groupby(agg["trade_date"]).cumsum()
    cum_vol = vol.groupby(agg["trade_date"]).cumsum()
    agg["vwap"] = np.where(cum_vol > 0, cum_pv / cum_vol, agg["close"])

    prev_close = agg["close"].shift(1).fillna(agg["close"])
    tr = pd.concat([
        agg["high"] - agg["low"],
        (agg["high"] - prev_close).abs(),
        (agg["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    agg["atr"] = tr.rolling(14, min_periods=1).mean()
    agg["atr_prev"] = agg["atr"].shift(1).bfill()
    agg["atr_med"] = agg["atr"].rolling(20, min_periods=1).median().clip(lower=1.0)
    agg["atr_ratio"] = agg["atr"] / agg["atr_med"]
    agg["atr_expanding"] = (agg["atr"] > agg["atr_prev"]) & (agg["atr_ratio"] >= ATR_EXPAND_RATIO)

    agg["prev_high"] = agg["high"].shift(1).bfill()
    agg["prev_low"] = agg["low"].shift(1).bfill()
    agg["prev_close"] = agg["close"].shift(1).bfill()
    agg["prev_vwap"] = agg["vwap"].shift(1).bfill()

    agg["swing_high_5"] = agg["high"].rolling(5, min_periods=1).max()
    agg["swing_low_5"] = agg["low"].rolling(5, min_periods=1).min()
    agg["range_5"] = agg["swing_high_5"] - agg["swing_low_5"]
    agg["range_med_20"] = agg["range_5"].rolling(20, min_periods=1).median().clip(lower=1.0)
    agg["chop_ok"] = agg["range_5"] >= 0.75 * agg["range_med_20"]

    agg["move_6"] = (agg["close"] - agg["close"].shift(6).bfill()).abs()
    agg["path_6"] = agg["close"].diff().abs().rolling(6, min_periods=1).sum().clip(lower=1.0)
    agg["one_way_ok"] = (agg["move_6"] / agg["path_6"]) >= 0.25

    agg["oi_chg"] = agg["oi"].diff().fillna(0.0)
    agg["hhmm"] = agg["timestamp"].dt.strftime("%H:%M")
    return agg


class VwapBotEngine:
    def __init__(self, paper_mode: bool = True, sandbox_mode: bool = False, dashboard_router=None):
        self.paper_mode = bool(paper_mode)
        self.sandbox_mode = bool(sandbox_mode)
        self.dashboard_router = dashboard_router

        self.state_date = datetime.now(IST).strftime("%Y-%m-%d")
        self.active_positions = {}
        self.traded_signals_today = []
        self.daily_realized_pnl = 0.0
        self.month_realized_pnl = 0.0
        self.daily_trades_count = 0
        self.last_eval_bar_ts = {}
        self.last_signal_bar_ts = {}
        self.armed_side = {}
        self.armed_time = {}
        self.last_bull_xover_time = {}
        self.last_bear_xover_time = {}
        self.last_xover_side = {}
        self.last_xover_time = {}
        self.pe_reclaim_streak = {}
        self.ce_reclaim_streak = {}
        self.last_tg_telemetry_bar = {}
        self.last_tg_telemetry_ts = 0.0
        self.telemetry_msg_id = None
        self.last_telemetry_fingerprint = ""
        self.pcr_history = []
        self.pcr_ref_base = {}
        self.pcr_ref_time = {}
        self.regime_state = "NEUTRAL"
        self.regime_lock_date = ""
        self.last_telemetry = {}
        self.last_status_summary = "IDLE"
        self.last_error = ""
        self.pending_permission = None
        self.tg_offset = 0
        self.tg_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.active_tg_chat = self.tg_chat_id
        self.load_state()

    def load_state(self):
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(VWAP_BOT_STATE_FILE):
            self.state_date = today_str
            return
        try:
            with open(VWAP_BOT_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("date") == today_str:
                self.state_date = today_str
                self.active_positions = st.get("active_positions", {}) or {}
                self.traded_signals_today = st.get("traded_signals_today", []) or []
                self.daily_realized_pnl = _sf(st.get("daily_realized_pnl"), 0.0)
                self.daily_trades_count = _si(st.get("daily_trades_count"), 0)
                self.last_eval_bar_ts = st.get("last_eval_bar_ts", {}) or {}
                self.last_signal_bar_ts = st.get("last_signal_bar_ts", {}) or {}
                self.armed_side = st.get("armed_side", {}) or {}
                self.armed_time = st.get("armed_time", {}) or {}
                self.last_bull_xover_time = st.get("last_bull_xover_time", {}) or {}
                self.last_bear_xover_time = st.get("last_bear_xover_time", {}) or {}
                self.last_xover_side = st.get("last_xover_side", {}) or {}
                self.last_xover_time = st.get("last_xover_time", {}) or {}
                self.pe_reclaim_streak = st.get("pe_reclaim_streak", {}) or {}
                self.ce_reclaim_streak = st.get("ce_reclaim_streak", {}) or {}
                self.pcr_history = st.get("pcr_history", []) or []
                self.pcr_ref_base = st.get("pcr_ref_base", {}) or {}
                self.pcr_ref_time = st.get("pcr_ref_time", {}) or {}
                self.regime_state = st.get("regime_state", "NEUTRAL") or "NEUTRAL"
                self.regime_lock_date = st.get("regime_lock_date", "") or ""
                self.telemetry_msg_id = st.get("telemetry_msg_id")
            else:
                self.state_date = today_str
            log.info(f"[VWAP BOT STATE LOADED] NIFTY Active: {len(self.active_positions)} | Date: {today_str}")
        except Exception as e:
            log.warning(f"[VWAP BOT] State load warning: {e}")

    def save_state(self):
        try:
            os.makedirs(os.path.dirname(VWAP_BOT_STATE_FILE), exist_ok=True)
            with open(VWAP_BOT_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "date": self.state_date,
                    "active_positions": self.active_positions,
                    "traded_signals_today": self.traded_signals_today,
                    "daily_realized_pnl": self.daily_realized_pnl,
                    "daily_trades_count": self.daily_trades_count,
                    "last_eval_bar_ts": self.last_eval_bar_ts,
                    "last_signal_bar_ts": self.last_signal_bar_ts,
                    "armed_side": self.armed_side,
                    "armed_time": self.armed_time,
                    "last_bull_xover_time": self.last_bull_xover_time,
                    "last_bear_xover_time": self.last_bear_xover_time,
                    "last_xover_side": self.last_xover_side,
                    "last_xover_time": self.last_xover_time,
                    "pe_reclaim_streak": self.pe_reclaim_streak,
                    "ce_reclaim_streak": self.ce_reclaim_streak,
                    "pcr_history": self.pcr_history[-120:],
                    "pcr_ref_base": self.pcr_ref_base,
                    "pcr_ref_time": self.pcr_ref_time,
                    "regime_state": self.regime_state,
                    "regime_lock_date": self.regime_lock_date,
                    "telemetry_msg_id": self.telemetry_msg_id,
                }, f, indent=2)
        except Exception as e:
            log.warning(f"[VWAP BOT] State save warning: {e}")

    def _compute_pcr10_sentiment(self, chain_data: list, spot_price: float, step: int = 50, now_ist: datetime = None) -> dict:
        if not chain_data or spot_price <= 0:
            return {"cum_pcr": 1.0, "pcr_delta": 0.0, "pcr_vs_open": 0.0, "sentiment": "NEUTRAL", "tag": "PCR10=N/A"}

        atm = round(spot_price / step) * step
        ce_oi = 0.0
        pe_oi = 0.0
        for row in chain_data:
            strike = _sf(row.get("strike_price"), 0.0)
            if abs(strike - atm) <= step * 10:
                ce_oi += _sf((row.get("call_options") or {}).get("market_data", {}).get("oi"), 0.0)
                pe_oi += _sf((row.get("put_options") or {}).get("market_data", {}).get("oi"), 0.0)

        if (ce_oi + pe_oi) <= 0:
            return {"cum_pcr": 1.0, "pcr_delta": 0.0, "pcr_vs_open": 0.0, "sentiment": "NEUTRAL", "tag": "PCR10=EMPTY"}

        cum_pcr = round(pe_oi / max(ce_oi, 1.0), 4)
        prev_pcr = _sf(self.pcr_history[-1]["pcr"], cum_pcr) if self.pcr_history else cum_pcr
        pcr_delta = round(cum_pcr - prev_pcr, 4)

        now_dt = now_ist or datetime.now(IST)
        today_str = now_dt.strftime("%Y-%m-%d")
        if self.regime_lock_date != today_str:
            self.regime_lock_date = today_str
            self.regime_state = "NEUTRAL"

        if today_str not in self.pcr_ref_base:
            self.pcr_ref_base[today_str] = cum_pcr
            self.pcr_ref_time[today_str] = now_dt.strftime("%H:%M:%S")

        base_pcr = _sf(self.pcr_ref_base[today_str], cum_pcr)
        pcr_vs_open = round(cum_pcr - base_pcr, 4)

        if pcr_vs_open >= PCR_REGIME_DEADBAND:
            self.regime_state = "BULLISH_REGIME"
        elif pcr_vs_open <= -PCR_REGIME_DEADBAND:
            self.regime_state = "BEARISH_REGIME"
        else:
            self.regime_state = "NEUTRAL"

        self.pcr_history.append({"ts": now_dt.strftime("%H:%M:%S"), "pcr": cum_pcr})
        self.pcr_history = self.pcr_history[-120:]

        sentiment = (
            "BULLISH" if self.regime_state == "BULLISH_REGIME"
            else ("BEARISH" if self.regime_state == "BEARISH_REGIME" else "NEUTRAL")
        )
        tag = f"PCR10={cum_pcr:.2f} (ref={base_pcr:.2f}, {pcr_vs_open:+.2f}) | {self.regime_state}"
        return {
            "cum_pcr": cum_pcr,
            "pcr_delta": pcr_delta,
            "pcr_vs_open": pcr_vs_open,
            "sentiment": sentiment,
            "tag": tag,
        }

    def _pick_atm_option(self, chain_data: list, spot_price: float, side: str, step: int = 50):
        if not chain_data or spot_price <= 0:
            return None
        atm = round(spot_price / step) * step
        key_name = "call_options" if side == "CE" else "put_options"
        best = None
        best_diff = 1e9
        for row in chain_data:
            strike = _sf(row.get("strike_price"), 0.0)
            diff = abs(strike - atm)
            leg = row.get(key_name) or {}
            ik = leg.get("instrument_key")
            ltp = _sf((leg.get("market_data") or {}).get("ltp"), 0.0)
            if ik and ltp > 0 and diff <= best_diff:
                best_diff = diff
                best = {
                    "instrument_key": ik,
                    "strike": strike,
                    "ltp": ltp,
                    "trading_symbol": leg.get("trading_symbol") or f"NIFTY {int(strike)} {side}",
                }
        return best

    def _send_vwap_telemetry_tg(
        self,
        notify_fn,
        now_ist: datetime,
        bar_ts: str,
        closed_row,
        pcr_info: dict,
        status_txt: str,
        *,
        edit_or_send_fn=None,
        force_new: bool = False,
    ):
        armed = self.armed_side.get("NIFTY") or "NONE"
        arm_t = self.armed_time.get("NIFTY") or "-"
        xover_t = self.last_xover_time.get("NIFTY") or (
            self.last_bull_xover_time.get("NIFTY") if armed == "CE"
            else (self.last_bear_xover_time.get("NIFTY") if armed == "PE" else "-")
        ) or "-"

        msg = (
            f"📡 <b>NIFTY 5m VWAP TELEMETRY</b> | <code>{now_ist.strftime('%H:%M:%S')} IST</code>\n"
            f"• Close: <code>{float(closed_row['close']):.2f}</code> | VWAP: <code>{float(closed_row['vwap']):.2f}</code>\n"
            f"• ATR: <code>{float(closed_row['atr']):.2f}</code> (EXP={bool(closed_row['atr_expanding'])}, {float(closed_row['atr_ratio']):.2f}x)\n"
            f"• {pcr_info['tag']} | OI Δ: <code>{float(closed_row['oi_chg']):+.0f}</code>\n"
            f"• Arm: <code>{armed}</code> @ <code>{arm_t}</code> (XOver: <code>{xover_t}</code>) | Status: <code>{status_txt}</code>"
        )

        if force_new:
            self.last_tg_telemetry_bar["NIFTY"] = bar_ts
            self.last_tg_telemetry_ts = time.time()
            _safe_notify(notify_fn, msg, silent=False)
            return

        fp = f"{armed}|{arm_t}|{xover_t}|{status_txt}|{pcr_info.get('sentiment')}|{round(float(closed_row['close']), 1)}"
        now_ts = time.time()
        if fp == self.last_telemetry_fingerprint and (now_ts - self.last_tg_telemetry_ts) < TG_TELEMETRY_COOLDOWN_SEC:
            return

        self.last_telemetry_fingerprint = fp
        self.last_tg_telemetry_bar["NIFTY"] = bar_ts
        self.last_tg_telemetry_ts = now_ts

        if edit_or_send_fn is not None:
            new_mid = edit_or_send_fn(msg, self.telemetry_msg_id)
            if new_mid:
                self.telemetry_msg_id = new_mid
                self.save_state()
        elif self.telemetry_msg_id is None:
            _safe_notify(notify_fn, msg, silent=True)

    def _ask_trade_permission_auto(self, text: str, timeout_sec: int = 60) -> bool:
        if self.paper_mode or not self.tg_bot_token or not self.active_tg_chat:
            return True
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{self.tg_bot_token}/sendMessage",
                json={"chat_id": self.active_tg_chat, "text": text, "parse_mode": "HTML"},
                timeout=8,
            ).json()
            if not r.get("ok"):
                return False
        except Exception:
            return False

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            try:
                upd = requests.get(
                    f"https://api.telegram.org/bot{self.tg_bot_token}/getUpdates",
                    params={"offset": self.tg_offset + 1, "timeout": 5},
                    timeout=10,
                ).json()
                for item in upd.get("result", []):
                    self.tg_offset = max(self.tg_offset, int(item.get("update_id", 0)))
                    txt = str(((item.get("message") or {}).get("text") or "")).strip().lower()
                    if txt in ("y", "yes", "ok", "approve", "allow"):
                        return True
                    if txt in ("n", "no", "reject", "stop"):
                        return False
            except Exception:
                time.sleep(2)
        return False

    def _seed_arm_from_history(self, sym: str, df_5m: pd.DataFrame):
        if self.armed_side.get(sym) or df_5m is None or len(df_5m) < 2:
            return
        sub = df_5m.tail(ARM_LOOKBACK_BARS)
        last_row = sub.iloc[-1]
        ts_str = pd.Timestamp(last_row["timestamp"]).strftime("%H:%M:%S")
        if float(last_row["close"]) > float(last_row["vwap"]):
            self.armed_side[sym] = "CE"
            self.armed_time[sym] = ts_str
            self.last_bull_xover_time[sym] = ts_str
        elif float(last_row["close"]) < float(last_row["vwap"]):
            self.armed_side[sym] = "PE"
            self.armed_time[sym] = ts_str
            self.last_bear_xover_time[sym] = ts_str
        for i in range(1, len(sub)):
            prev_r = sub.iloc[i - 1]
            cur_r = sub.iloc[i]
            p_close, p_vwap = float(prev_r["close"]), float(prev_r["vwap"])
            c_close, c_vwap = float(cur_r["close"]), float(cur_r["vwap"])
            c_ts = pd.Timestamp(cur_r["timestamp"]).strftime("%H:%M:%S")
            if p_close <= p_vwap and c_close > c_vwap:
                self.last_xover_side[sym] = "CE"
                self.last_xover_time[sym] = c_ts
            elif p_close >= p_vwap and c_close < c_vwap:
                self.last_xover_side[sym] = "PE"
                self.last_xover_time[sym] = c_ts
        self.save_state()
        log.info(f"[ARM SEEDED 09:15+] {sym} {self.armed_side.get(sym) or 'NONE'}")

    def _update_arm_without_prev_touch(self, sym: str, closed_row):
        prev_armed = self.armed_side.get(sym)
        prev_arm_t = self.armed_time.get(sym)
        prev_xover_t = self.last_xover_time.get(sym)

        close_px = float(closed_row["close"])
        vwap_px = float(closed_row["vwap"])
        prev_close = _sf(closed_row.get("prev_close"), close_px)
        prev_vwap = _sf(closed_row.get("prev_vwap"), vwap_px)
        ts_str = pd.Timestamp(closed_row["timestamp"]).strftime("%H:%M:%S")

        if prev_close <= prev_vwap and close_px > vwap_px:
            self.last_xover_side[sym] = "CE"
            self.last_xover_time[sym] = ts_str
        elif prev_close >= prev_vwap and close_px < vwap_px:
            self.last_xover_side[sym] = "PE"
            self.last_xover_time[sym] = ts_str

        armed = self.armed_side.get(sym)
        if armed == "PE" and close_px > vwap_px:
            self.pe_reclaim_streak[sym] = _si(self.pe_reclaim_streak.get(sym), 0) + 1
            if self.pe_reclaim_streak[sym] >= RECLAIM_RESET_BARS:
                self.armed_side[sym] = None
                self.armed_time[sym] = None
                self.pe_reclaim_streak[sym] = 0
                armed = None
        elif armed == "CE" and close_px < vwap_px:
            self.ce_reclaim_streak[sym] = _si(self.ce_reclaim_streak.get(sym), 0) + 1
            if self.ce_reclaim_streak[sym] >= RECLAIM_RESET_BARS:
                self.armed_side[sym] = None
                self.armed_time[sym] = None
                self.ce_reclaim_streak[sym] = 0
                armed = None
        else:
            self.pe_reclaim_streak[sym] = 0
            self.ce_reclaim_streak[sym] = 0

        if close_px > vwap_px:
            self.last_bull_xover_time[sym] = ts_str
            if armed != "CE":
                self.armed_side[sym] = "CE"
                self.armed_time[sym] = ts_str
                self.ce_reclaim_streak[sym] = 0
        elif close_px < vwap_px:
            self.last_bear_xover_time[sym] = ts_str
            if armed != "PE":
                self.armed_side[sym] = "PE"
                self.armed_time[sym] = ts_str
                self.pe_reclaim_streak[sym] = 0

        if (
            self.armed_side.get(sym) != prev_armed
            or self.armed_time.get(sym) != prev_arm_t
            or self.last_xover_time.get(sym) != prev_xover_t
        ):
            self.save_state()

    def run_cycle(
        self,
        now_ist: datetime,
        indices_cfg: dict,
        fut_contracts: dict,
        expiries_map: dict,
        fetch_intraday_fn,
        fetch_chain_fn,
        fetch_quotes_fn,
        place_order_fn,
        fetch_charges_fn,
        record_journal_fn,
        notify_fn,
        get_next_trade_no_fn,
        add_day_pnl_fn,
        register_closed_trade_fn,
        ws_feed=None,
        edit_or_send_fn=None,
    ):
        today_str = now_ist.strftime("%Y-%m-%d")
        if self.state_date != today_str:
            self.state_date = today_str
            self.active_positions = {}
            self.traded_signals_today = []
            self.daily_realized_pnl = 0.0
            self.daily_trades_count = 0
            self.regime_state = "NEUTRAL"
            self.regime_lock_date = today_str
            self.telemetry_msg_id = None
            self.save_state()

        hhmm = now_ist.strftime("%H:%M")
        if (not self.active_positions) and hhmm > VWAP_POST_CLOSE_SKIP_TIME:
            self.last_status_summary = "POST_CLOSE_IDLE"
            return

        sym = "NIFTY"
        cfg = indices_cfg.get(sym) or {}
        spot_key = cfg.get("spot_key", "NSE_INDEX|Nifty 50")
        fut_ik = (fut_contracts.get(sym) or {}).get("instrument_key", "")
        lot_size = _si(cfg.get("lot_size"), 65) or 65
        tick_sz = _sf(cfg.get("tick_size"), 0.05) or 0.05
        step = _si(cfg.get("step"), 50) or 50
        expiries = expiries_map.get(sym) or []
        expiry_date = expiries[0] if expiries else ""

        ws_fut_ltp = 0.0
        if ws_feed is not None and fut_ik:
            q_map = ws_feed.get_quotes_map([fut_ik])
            ws_fut_ltp = _extract_quote_ltp(q_map.get(fut_ik) or q_map.get(fut_ik.replace(":", "|")) or {})

        df_1m = fetch_intraday_fn(fut_ik or spot_key, 1)
        df_5m = build_5m_vwap_features(df_1m, ws_fut_ltp=ws_fut_ltp, now_ist=now_ist)
        if df_5m.empty or len(df_5m) < 2:
            return

        self._seed_arm_from_history(sym, df_5m)

        closed_row = df_5m.iloc[-2] if len(df_5m) >= 3 else df_5m.iloc[-1]
        bar_ts = pd.Timestamp(closed_row["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
        is_new_bar = self.last_eval_bar_ts.get(sym) != bar_ts
        if is_new_bar:
            self.last_eval_bar_ts[sym] = bar_ts
            self._update_arm_without_prev_touch(sym, closed_row)

        chain_data = fetch_chain_fn(spot_key, expiry_date) if expiry_date else []
        quotes_map = fetch_quotes_fn([spot_key] + ([fut_ik] if fut_ik else []))
        spot_ltp = _extract_quote_ltp(quotes_map.get(spot_key) or quotes_map.get(spot_key.replace(":", "|")) or {}) or _sf(closed_row["close"])
        pcr_info = self._compute_pcr10_sentiment(chain_data, spot_ltp, step=step, now_ist=now_ist)

        self._manage_positions(
            now_ist=now_ist,
            sym=sym,
            closed_row=closed_row,
            spot_ltp=spot_ltp,
            lot_size=lot_size,
            tick_sz=tick_sz,
            fetch_quotes_fn=fetch_quotes_fn,
            place_order_fn=place_order_fn,
            fetch_charges_fn=fetch_charges_fn,
            record_journal_fn=record_journal_fn,
            notify_fn=notify_fn,
            get_next_trade_no_fn=get_next_trade_no_fn,
            add_day_pnl_fn=add_day_pnl_fn,
            register_closed_trade_fn=register_closed_trade_fn,
        )

        now_m = _hhmm_to_min(hhmm)
        in_window = _hhmm_to_min(VWAP_ENTRY_START) <= now_m <= _hhmm_to_min(VWAP_ENTRY_CUTOFF)
        guards_ok = (self.daily_realized_pnl > MAX_DAILY_LOSS_INR) and (self.month_realized_pnl > MAX_MONTHLY_LOSS_INR)

        armed = self.armed_side.get(sym)
        atr_val = _sf(closed_row["atr"])
        atr_ok = bool(closed_row["atr_expanding"])
        buf = max(tick_sz, REJECTION_BUFFER_ATR * atr_val)

        bull_sent_ok = (self.regime_state == "BULLISH_REGIME") and (pcr_info["pcr_vs_open"] > 0.0)
        bear_sent_ok = (self.regime_state == "BEARISH_REGIME") and (pcr_info["pcr_vs_open"] < 0.0)

        bull_brk = (
            armed == "CE"
            and _sf(closed_row["low"]) <= _sf(closed_row["vwap"]) + VWAP_PULLBACK_ATR * atr_val
            and _sf(closed_row["close"]) > _sf(closed_row["vwap"])
            and _sf(closed_row["close"]) > _sf(closed_row["open"])
            and _sf(closed_row["close"]) > _sf(closed_row["prev_high"]) + buf
        )
        bear_brk = (
            armed == "PE"
            and _sf(closed_row["high"]) >= _sf(closed_row["vwap"]) - VWAP_PULLBACK_ATR * atr_val
            and _sf(closed_row["close"]) < _sf(closed_row["vwap"])
            and _sf(closed_row["close"]) < _sf(closed_row["open"])
            and _sf(closed_row["close"]) < _sf(closed_row["prev_low"]) - buf
        )

        entry_entered = False
        if (not self.active_positions) and in_window and guards_ok and is_new_bar:
            chosen_side = "CE" if (bull_brk and (not USE_PCR_INTERLOCK or bull_sent_ok) and atr_ok) else (
                "PE" if (bear_brk and (not USE_PCR_INTERLOCK or bear_sent_ok) and atr_ok) else None
            )
            if chosen_side:
                fut_close = _sf(closed_row["close"])
                fut_sl = _sf(closed_row["swing_low_5"]) if chosen_side == "CE" else _sf(closed_row["swing_high_5"])
                fut_risk = abs(fut_close - fut_sl)
                opt = self._pick_atm_option(chain_data, spot_ltp, chosen_side, step=step)
                if opt and fut_risk > MIN_FUT_RISK_PTS:
                    sig_key = f"{today_str}:{sym}:{chosen_side}:{bar_ts}"
                    if sig_key not in self.traded_signals_today:
                        allow_order = True
                        if not self.paper_mode:
                            allow_order = self._ask_trade_permission_auto(
                                f"⚡ <b>VWAP ENTRY CHECK</b> | NIFTY {chosen_side} {int(opt['strike'])} @ ₹{opt['ltp']:.2f} | Reply <code>Y</code> to buy 1 lot."
                            )
                        if allow_order:
                            order_res = place_order_fn(opt["instrument_key"], lot_size, "BUY", opt["ltp"], tick_sz, f"VWAP_{chosen_side}")
                            if str((order_res or {}).get("status", "")).lower() == "success":
                                fill_px = _sf(order_res.get("fill_price"), opt["ltp"])
                                rr = TARGET_RR_WIDE_SL if fut_risk > WIDE_SL_PTS else TARGET_RR_NORMAL
                                spot_sl = spot_ltp - fut_risk if chosen_side == "CE" else spot_ltp + fut_risk
                                spot_target = spot_ltp + rr * fut_risk if chosen_side == "CE" else spot_ltp - rr * fut_risk
                                trade_key = f"VWAP_{sym}_{int(time.time())}"
                                self.active_positions[trade_key] = {
                                    "symbol": sym,
                                    "side": chosen_side,
                                    "contract": opt["trading_symbol"],
                                    "instrument_key": opt["instrument_key"],
                                    "qty": lot_size,
                                    "entry_time": now_ist.strftime("%H:%M:%S"),
                                    "entry_price": fill_px,
                                    "peak_price": fill_px,
                                    "max_r": 0.0,
                                    "spot_entry": spot_ltp,
                                    "fut_risk": fut_risk,
                                    "sl": spot_sl,
                                    "target": spot_target,
                                    "trailed": False,
                                    "tightened_1510": False,
                                    "vwap_opp_streak": 0,
                                    "setup": f"VWAP_{chosen_side}",
                                }
                                self.traded_signals_today.append(sig_key)
                                self.daily_trades_count += 1
                                self.armed_side[sym] = None
                                self.armed_time[sym] = None
                                entry_entered = True
                                self.save_state()
                                _safe_notify(
                                    notify_fn,
                                    f"🚀 <b>VWAP ENTRY</b> | {opt['trading_symbol']} | BUY {lot_size} @ ₹{fill_px:.2f} | SL {spot_sl:.2f} | TGT {spot_target:.2f}",
                                    silent=False,
                                )

        brk_flag = bool(bull_brk or bear_brk)
        status_txt = f"ENTERED_{self.active_positions[next(iter(self.active_positions))]['side']}" if entry_entered and self.active_positions else (
            f"WAIT(bSent={bull_sent_ok},sSent={bear_sent_ok},brk={brk_flag},atr={atr_ok})"
        )
        self.last_status_summary = status_txt
        self.last_telemetry = {
            "ts": now_ist.strftime("%H:%M:%S"),
            "close": _sf(closed_row["close"]),
            "vwap": _sf(closed_row["vwap"]),
            "atr": atr_val,
            "pcr": pcr_info,
            "armed": armed,
            "status": status_txt,
        }

        if is_new_bar or entry_entered:
            self._send_vwap_telemetry_tg(
                notify_fn=notify_fn,
                now_ist=now_ist,
                bar_ts=bar_ts,
                closed_row=closed_row,
                pcr_info=pcr_info,
                status_txt=status_txt,
                edit_or_send_fn=edit_or_send_fn,
                force_new=entry_entered,
            )

    def _manage_positions(
        self,
        now_ist: datetime,
        sym: str,
        closed_row,
        spot_ltp: float,
        lot_size: int,
        tick_sz: float,
        fetch_quotes_fn,
        place_order_fn,
        fetch_charges_fn,
        record_journal_fn,
        notify_fn,
        get_next_trade_no_fn,
        add_day_pnl_fn,
        register_closed_trade_fn,
    ):
        if not self.active_positions:
            return
        hhmm = now_ist.strftime("%H:%M")
        close_px = _sf(closed_row["close"])
        vwap_px = _sf(closed_row["vwap"])

        for key in list(self.active_positions.keys()):
            pos = self.active_positions[key]
            side = pos["side"]
            qty = _si(pos["qty"], lot_size)
            entry_px = _sf(pos["entry_price"])
            spot_entry = _sf(pos["spot_entry"], spot_ltp)
            risk = max(_sf(pos["fut_risk"], 10.0), 1.0)
            cur_sl = _sf(pos["sl"])
            target = _sf(pos["target"])

            q_map = fetch_quotes_fn([pos["instrument_key"]])
            opt_ltp = _extract_quote_ltp(q_map.get(pos["instrument_key"]) or q_map.get(pos["instrument_key"].replace(":", "|")) or {}) or entry_px
            pos["peak_price"] = max(_sf(pos["peak_price"], entry_px), opt_ltp)

            move_pts = (spot_ltp - spot_entry) if side == "CE" else (spot_entry - spot_ltp)
            pos["max_r"] = max(_sf(pos["max_r"], 0.0), round(move_pts / risk, 2))

            if (not pos.get("trailed")) and move_pts >= risk:
                brok_buf = 1.5
                pos["sl"] = (spot_entry + brok_buf) if side == "CE" else (spot_entry - brok_buf)
                pos["trailed"] = True
                cur_sl = pos["sl"]

            if hhmm >= VWAP_SL_TIGHTEN_TIME and not pos.get("tightened_1510"):
                tight_dist = 0.25 * risk
                pos["sl"] = max(cur_sl, spot_ltp - tight_dist) if side == "CE" else min(cur_sl, spot_ltp + tight_dist)
                pos["tightened_1510"] = True
                cur_sl = pos["sl"]

            opp_bar = (close_px < vwap_px) if side == "CE" else (close_px > vwap_px)
            pos["vwap_opp_streak"] = (_si(pos.get("vwap_opp_streak"), 0) + 1) if opp_bar else 0

            exit_reason = None
            if hhmm >= VWAP_EXIT_TIME:
                exit_reason = "VWAP_SQ_OFF_1515"
            elif (side == "CE" and spot_ltp <= cur_sl) or (side == "PE" and spot_ltp >= cur_sl):
                exit_reason = "VWAP_TRAIL_BE_BROK" if pos.get("trailed") else "VWAP_SL"
            elif (side == "CE" and spot_ltp >= target) or (side == "PE" and spot_ltp <= target):
                exit_reason = "VWAP_TARGET"
            elif pos.get("trailed") and pos["vwap_opp_streak"] >= 2:
                exit_reason = "VWAP_EXIT_2C"

            if exit_reason:
                exit_res = place_order_fn(pos["instrument_key"], qty, "SELL", opt_ltp, tick_sz, "VWAP_EXIT")
                if str((exit_res or {}).get("status", "")).lower() == "success" or hhmm >= VWAP_EXIT_TIME:
                    exit_px = _sf((exit_res or {}).get("fill_price"), opt_ltp)
                    gross = round((exit_px - entry_px) * qty, 2)
                    chg = fetch_charges_fn(pos["instrument_key"], entry_px, exit_px, qty, "INDEX_OPT") if fetch_charges_fn else {"brokerage": 40.0, "taxes_other": 110.0, "total": EST_ROUNDTRIP_CHARGES_INR}
                    charges = _sf(chg.get("total"), EST_ROUNDTRIP_CHARGES_INR)
                    net_pnl = round(gross - charges, 2)
                    day_pnl = add_day_pnl_fn(net_pnl) if add_day_pnl_fn else round(self.daily_realized_pnl + net_pnl, 2)
                    self.daily_realized_pnl = day_pnl

                    row = {
                        "trade_no": get_next_trade_no_fn() if get_next_trade_no_fn else (self.daily_trades_count),
                        "date": now_ist.strftime("%Y-%m-%d"),
                        "entry_time": pos["entry_time"],
                        "exit_time": now_ist.strftime("%H:%M:%S"),
                        "symbol": sym,
                        "contract": pos["contract"],
                        "side": side,
                        "qty": qty,
                        "pnl_units": qty,
                        "entry_price": entry_px,
                        "exit_price": exit_px,
                        "peak_price": pos["peak_price"],
                        "max_r": pos["max_r"],
                        "points": round(exit_px - entry_px, 2),
                        "sl": cur_sl,
                        "target": target,
                        "exit_reason": exit_reason,
                        "gross_pnl": gross,
                        "brokerage": _sf(chg.get("brokerage"), BROKERAGE_PER_TRADE_INR),
                        "taxes_other": _sf(chg.get("taxes_other"), EST_TAXES_SLIPPAGE_INR),
                        "charges": charges,
                        "pnl": net_pnl,
                        "day_pnl": day_pnl,
                        "setup": pos["setup"],
                        "code_version": "V7.4_VWAP_ONLY_NIFTY",
                    }
                    if record_journal_fn:
                        record_journal_fn(row)
                    if register_closed_trade_fn:
                        register_closed_trade_fn(row)
                    del self.active_positions[key]
                    self.save_state()
                    _safe_notify(
                        notify_fn,
                        f"🏁 <b>VWAP EXIT</b> | {pos['contract']} | {exit_reason} @ ₹{exit_px:.2f} | Net ₹{net_pnl:+.2f} | Day ₹{day_pnl:+.2f}",
                        silent=False,
                    )
