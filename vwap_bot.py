import os
import json
import time
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("VWAP_STRATEGY")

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
MAX_DAILY_LOSS_INR = -1500.0
MAX_MONTHLY_LOSS_INR = -3500.0

BROKERAGE_PER_TRADE_INR = 40.0
EST_TAXES_SLIPPAGE_INR = 110.0
EST_ROUNDTRIP_CHARGES_INR = BROKERAGE_PER_TRADE_INR + EST_TAXES_SLIPPAGE_INR


@dataclass
class StrategyEvent:
    kind: str       # "ENTRY" | "EXIT" | "TELEMETRY"
    payload: dict
    silent: bool = True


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
    cum_pv = (tp * vol).groupby(agg["trade_date"]).cumsum()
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
    agg["oi_chg"] = agg["oi"].diff().fillna(0.0)
    agg["hhmm"] = agg["timestamp"].dt.strftime("%H:%M")
    return agg


class VwapBotEngine:
    """Pure NIFTY 5m VWAP strategy engine (no Telegram I/O, no broker order polling)."""

    def __init__(self, paper_mode: bool = True):
        self.paper_mode = bool(paper_mode)
        self.state_date = datetime.now(IST).strftime("%Y-%m-%d")
        self.active_positions = {}
        self.traded_signals_today = []
        self.daily_realized_pnl = 0.0
        self.month_realized_pnl = 0.0
        self.daily_trades_count = 0
        self.last_eval_bar_ts = {}
        self.armed_side = {}
        self.armed_time = {}
        self.last_bull_xover_time = {}
        self.last_bear_xover_time = {}
        self.last_xover_side = {}
        self.last_xover_time = {}
        self.pe_reclaim_streak = {}
        self.ce_reclaim_streak = {}
        self.pcr_history = []
        self.pcr_ref_base = {}
        self.pcr_ref_time = {}
        self.regime_state = "NEUTRAL"
        self.regime_lock_date = ""
        self.last_telemetry = {}
        self.last_status_summary = "IDLE"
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
            else:
                self.state_date = today_str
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
                }, f, indent=2)
        except Exception as e:
            log.warning(f"[VWAP BOT] State save warning: {e}")

    def reconcile_positions_with_broker(self, broker_positions: dict) -> dict:
        if self.paper_mode or broker_positions is None:
            return {"dropped": [], "untracked_broker": [], "kept": list(self.active_positions.keys())}
        dropped, kept, dirty = [], [], False
        for key, pos in list(self.active_positions.items()):
            ik = str(pos.get("instrument_key") or "").replace(":", "|")
            bqty = _si(broker_positions.get(ik), 0)
            if bqty <= 0:
                self.active_positions.pop(key, None)
                dropped.append((key, ik, bqty))
                dirty = True
            else:
                pos["qty"] = bqty
                kept.append((key, ik, bqty))
        tracked = {str(p.get("instrument_key") or "").replace(":", "|") for p in self.active_positions.values()}
        untracked = [(ik, q) for ik, q in broker_positions.items() if q != 0 and ik not in tracked]
        if dirty:
            self.save_state()
        return {"dropped": dropped, "untracked_broker": untracked, "kept": kept}

    def _compute_pcr10_sentiment(self, chain_data: list, spot_price: float, step: int, now_ist: datetime) -> dict:
        if not chain_data or spot_price <= 0:
            return {"cum_pcr": 1.0, "pcr_delta": 0.0, "pcr_vs_open": 0.0, "sentiment": "NEUTRAL", "tag": "PCR10=N/A"}
        atm = round(spot_price / step) * step
        ce_oi = pe_oi = 0.0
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

        today_str = now_ist.strftime("%Y-%m-%d")
        if self.regime_lock_date != today_str:
            self.regime_lock_date = today_str
            self.regime_state = "NEUTRAL"
        if today_str not in self.pcr_ref_base:
            self.pcr_ref_base[today_str] = cum_pcr
            self.pcr_ref_time[today_str] = now_ist.strftime("%H:%M:%S")

        base_pcr = _sf(self.pcr_ref_base[today_str], cum_pcr)
        pcr_vs_open = round(cum_pcr - base_pcr, 4)
        if pcr_vs_open >= PCR_REGIME_DEADBAND:
            self.regime_state = "BULLISH_REGIME"
        elif pcr_vs_open <= -PCR_REGIME_DEADBAND:
            self.regime_state = "BEARISH_REGIME"
        else:
            self.regime_state = "NEUTRAL"

        self.pcr_history.append({"ts": now_ist.strftime("%H:%M:%S"), "pcr": cum_pcr})
        self.pcr_history = self.pcr_history[-120:]
        sentiment = "BULLISH" if self.regime_state == "BULLISH_REGIME" else ("BEARISH" if self.regime_state == "BEARISH_REGIME" else "NEUTRAL")
        return {
            "cum_pcr": cum_pcr,
            "pcr_delta": pcr_delta,
            "pcr_vs_open": pcr_vs_open,
            "sentiment": sentiment,
            "tag": f"PCR10={cum_pcr:.2f} (ref={base_pcr:.2f}, {pcr_vs_open:+.2f}) | {self.regime_state}",
        }

    def _pick_atm_option(self, chain_data: list, spot_price: float, side: str, step: int):
        if not chain_data or spot_price <= 0:
            return None
        atm = round(spot_price / step) * step
        key_name = "call_options" if side == "CE" else "put_options"
        best, best_diff = None, 1e9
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

    def _seed_arm_from_history(self, sym: str, df_5m: pd.DataFrame):
        if self.armed_side.get(sym) or df_5m is None or len(df_5m) < 2:
            return
        sub = df_5m.tail(ARM_LOOKBACK_BARS)
        last_row = sub.iloc[-1]
        ts_str = pd.Timestamp(last_row["timestamp"]).strftime("%H:%M:%S")
        if float(last_row["close"]) > float(last_row["vwap"]):
            self.armed_side[sym], self.armed_time[sym], self.last_bull_xover_time[sym] = "CE", ts_str, ts_str
        elif float(last_row["close"]) < float(last_row["vwap"]):
            self.armed_side[sym], self.armed_time[sym], self.last_bear_xover_time[sym] = "PE", ts_str, ts_str
        for i in range(1, len(sub)):
            p, c = sub.iloc[i - 1], sub.iloc[i]
            c_ts = pd.Timestamp(c["timestamp"]).strftime("%H:%M:%S")
            if float(p["close"]) <= float(p["vwap"]) and float(c["close"]) > float(c["vwap"]):
                self.last_xover_side[sym], self.last_xover_time[sym] = "CE", c_ts
            elif float(p["close"]) >= float(p["vwap"]) and float(c["close"]) < float(c["vwap"]):
                self.last_xover_side[sym], self.last_xover_time[sym] = "PE", c_ts
        self.save_state()

    def _update_arm_without_prev_touch(self, sym: str, closed_row):
        prev_armed, prev_arm_t, prev_x_t = self.armed_side.get(sym), self.armed_time.get(sym), self.last_xover_time.get(sym)
        close_px, vwap_px = float(closed_row["close"]), float(closed_row["vwap"])
        prev_close, prev_vwap = _sf(closed_row.get("prev_close"), close_px), _sf(closed_row.get("prev_vwap"), vwap_px)
        ts_str = pd.Timestamp(closed_row["timestamp"]).strftime("%H:%M:%S")

        if prev_close <= prev_vwap and close_px > vwap_px:
            self.last_xover_side[sym], self.last_xover_time[sym] = "CE", ts_str
        elif prev_close >= prev_vwap and close_px < vwap_px:
            self.last_xover_side[sym], self.last_xover_time[sym] = "PE", ts_str

        armed = self.armed_side.get(sym)
        if armed == "PE" and close_px > vwap_px:
            self.pe_reclaim_streak[sym] = _si(self.pe_reclaim_streak.get(sym), 0) + 1
            if self.pe_reclaim_streak[sym] >= RECLAIM_RESET_BARS:
                self.armed_side[sym] = self.armed_time[sym] = None
                self.pe_reclaim_streak[sym] = 0
                armed = None
        elif armed == "CE" and close_px < vwap_px:
            self.ce_reclaim_streak[sym] = _si(self.ce_reclaim_streak.get(sym), 0) + 1
            if self.ce_reclaim_streak[sym] >= RECLAIM_RESET_BARS:
                self.armed_side[sym] = self.armed_time[sym] = None
                self.ce_reclaim_streak[sym] = 0
                armed = None
        else:
            self.pe_reclaim_streak[sym] = self.ce_reclaim_streak[sym] = 0

        if close_px > vwap_px:
            self.last_bull_xover_time[sym] = ts_str
            if armed != "CE":
                self.armed_side[sym], self.armed_time[sym], self.ce_reclaim_streak[sym] = "CE", ts_str, 0
        elif close_px < vwap_px:
            self.last_bear_xover_time[sym] = ts_str
            if armed != "PE":
                self.armed_side[sym], self.armed_time[sym], self.pe_reclaim_streak[sym] = "PE", ts_str, 0

        if (self.armed_side.get(sym) != prev_armed) or (self.armed_time.get(sym) != prev_arm_t) or (self.last_xover_time.get(sym) != prev_x_t):
            self.save_state()

    def evaluate_cycle(
        self,
        now_ist: datetime,
        cfg: dict,
        fut_ik: str,
        expiry_date: str,
        df_1m: pd.DataFrame,
        chain_data: list,
        quotes_map: dict,
        ws_fut_ltp: float = 0.0,
        entries_paused: bool = False,
    ) -> list[StrategyEvent]:
        events: list[StrategyEvent] = []
        today_str = now_ist.strftime("%Y-%m-%d")
        if self.state_date != today_str:
            self.state_date = today_str
            self.active_positions = {}
            self.traded_signals_today = []
            self.daily_realized_pnl = 0.0
            self.daily_trades_count = 0
            self.regime_state = "NEUTRAL"
            self.regime_lock_date = today_str
            self.save_state()

        hhmm = now_ist.strftime("%H:%M")
        if (not self.active_positions) and hhmm > VWAP_POST_CLOSE_SKIP_TIME:
            self.last_status_summary = "POST_CLOSE_IDLE"
            return events

        sym = "NIFTY"
        spot_key = cfg.get("spot_key", "NSE_INDEX|Nifty 50")
        lot_size = _si(cfg.get("lot_size"), 65) or 65
        tick_sz = _sf(cfg.get("tick_size"), 0.05) or 0.05
        step = _si(cfg.get("step"), 50) or 50

        df_5m = build_5m_vwap_features(df_1m, ws_fut_ltp=ws_fut_ltp, now_ist=now_ist)
        if df_5m.empty or len(df_5m) < 2:
            return events

        self._seed_arm_from_history(sym, df_5m)
        closed_row = df_5m.iloc[-2] if len(df_5m) >= 3 else df_5m.iloc[-1]
        bar_ts = pd.Timestamp(closed_row["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
        is_new_bar = self.last_eval_bar_ts.get(sym) != bar_ts
        if is_new_bar:
            self.last_eval_bar_ts[sym] = bar_ts
            self._update_arm_without_prev_touch(sym, closed_row)

        spot_ltp = _extract_quote_ltp(quotes_map.get(spot_key) or quotes_map.get(spot_key.replace(":", "|")) or {}) or _sf(closed_row["close"])
        pcr_info = self._compute_pcr10_sentiment(chain_data, spot_ltp, step=step, now_ist=now_ist)

        # 1. Exit / SL / Target / Trail evaluation
        close_px, vwap_px = _sf(closed_row["close"]), _sf(closed_row["vwap"])
        for key, pos in list(self.active_positions.items()):
            side = pos["side"]
            qty = _si(pos["qty"], lot_size)
            entry_px = _sf(pos["entry_price"])
            spot_entry = _sf(pos["spot_entry"], spot_ltp)
            risk = max(_sf(pos["fut_risk"], 10.0), 1.0)
            cur_sl, target = _sf(pos["sl"]), _sf(pos["target"])
            q_opt = quotes_map.get(pos["instrument_key"]) or quotes_map.get(pos["instrument_key"].replace(":", "|")) or {}
            opt_ltp = _extract_quote_ltp(q_opt) or entry_px
            pos["peak_price"] = max(_sf(pos["peak_price"], entry_px), opt_ltp)

            move_pts = (spot_ltp - spot_entry) if side == "CE" else (spot_entry - spot_ltp)
            pos["max_r"] = max(_sf(pos["max_r"], 0.0), round(move_pts / risk, 2))
            if (not pos.get("trailed")) and move_pts >= risk:
                pos["sl"] = (spot_entry + 1.5) if side == "CE" else (spot_entry - 1.5)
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
                events.append(StrategyEvent("EXIT", {
                    "pos_key": key, "pos": dict(pos), "exit_reason": exit_reason,
                    "opt_ltp": opt_ltp, "tick_sz": tick_sz, "qty": qty,
                }, silent=False))

        # 2. Entry signal evaluation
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
            armed == "CE" and _sf(closed_row["low"]) <= vwap_px + VWAP_PULLBACK_ATR * atr_val
            and close_px > vwap_px and close_px > _sf(closed_row["open"]) and close_px > _sf(closed_row["prev_high"]) + buf
        )
        bear_brk = (
            armed == "PE" and _sf(closed_row["high"]) >= vwap_px - VWAP_PULLBACK_ATR * atr_val
            and close_px < vwap_px and close_px < _sf(closed_row["open"]) and close_px < _sf(closed_row["prev_low"]) - buf
        )

        chosen_side = None
        if (not entries_paused) and (not self.active_positions) and in_window and guards_ok and is_new_bar:
            if bull_brk and (not USE_PCR_INTERLOCK or bull_sent_ok) and atr_ok:
                chosen_side = "CE"
            elif bear_brk and (not USE_PCR_INTERLOCK or bear_sent_ok) and atr_ok:
                chosen_side = "PE"

        if chosen_side:
            fut_risk = abs(close_px - (_sf(closed_row["swing_low_5"]) if chosen_side == "CE" else _sf(closed_row["swing_high_5"])))
            opt = self._pick_atm_option(chain_data, spot_ltp, chosen_side, step=step)
            sig_key = f"{today_str}:{sym}:{chosen_side}:{bar_ts}"
            if opt and fut_risk > MIN_FUT_RISK_PTS and sig_key not in self.traded_signals_today:
                rr = TARGET_RR_WIDE_SL if fut_risk > WIDE_SL_PTS else TARGET_RR_NORMAL
                spot_sl = spot_ltp - fut_risk if chosen_side == "CE" else spot_ltp + fut_risk
                spot_target = spot_ltp + rr * fut_risk if chosen_side == "CE" else spot_ltp - rr * fut_risk
                events.append(StrategyEvent("ENTRY", {
                    "sym": sym, "side": chosen_side, "sig_key": sig_key, "bar_ts": bar_ts,
                    "opt": opt, "qty": lot_size, "tick_sz": tick_sz, "spot_ltp": spot_ltp,
                    "fut_risk": fut_risk, "spot_sl": spot_sl, "spot_target": spot_target,
                }, silent=False))

        status_txt = "PAUSED" if entries_paused else f"WAIT(bSent={bull_sent_ok},sSent={bear_sent_ok},brk={bool(bull_brk or bear_brk)},atr={atr_ok})"
        self.last_status_summary = status_txt
        self.last_telemetry = {
            "ts": now_ist.strftime("%H:%M:%S"), "bar_ts": bar_ts, "is_new_bar": is_new_bar,
            "close": close_px, "vwap": vwap_px, "atr": atr_val, "atr_exp": atr_ok,
            "atr_ratio": _sf(closed_row["atr_ratio"]), "oi_chg": _sf(closed_row["oi_chg"]),
            "pcr": pcr_info, "armed": armed, "arm_t": self.armed_time.get(sym) or "-",
            "xover_t": self.last_xover_time.get(sym) or "-", "status": status_txt,
        }
        if is_new_bar:
            events.append(StrategyEvent("TELEMETRY", dict(self.last_telemetry), silent=True))
        return events

    def confirm_entry(self, ev_payload: dict, fill_px: float, now_ist: datetime):
        sym, side = ev_payload["sym"], ev_payload["side"]
        opt = ev_payload["opt"]
        trade_key = f"VWAP_{sym}_{int(time.time())}"
        self.active_positions[trade_key] = {
            "symbol": sym, "side": side, "contract": opt["trading_symbol"],
            "instrument_key": opt["instrument_key"], "qty": ev_payload["qty"],
            "entry_time": now_ist.strftime("%H:%M:%S"), "entry_price": fill_px,
            "peak_price": fill_px, "max_r": 0.0, "spot_entry": ev_payload["spot_ltp"],
            "fut_risk": ev_payload["fut_risk"], "sl": ev_payload["spot_sl"],
            "target": ev_payload["spot_target"], "trailed": False,
            "tightened_1510": False, "vwap_opp_streak": 0, "setup": f"VWAP_{side}",
        }
        self.traded_signals_today.append(ev_payload["sig_key"])
        self.daily_trades_count += 1
        self.armed_side[sym] = self.armed_time[sym] = None
        self.save_state()

    def confirm_exit(self, pos_key: str, net_pnl: float):
        self.active_positions.pop(pos_key, None)
        self.daily_realized_pnl = round(self.daily_realized_pnl + float(net_pnl), 2)
        self.save_state()
