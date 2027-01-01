# ==============================================================================
# FILE: vwap_bot.py
# Standalone NIFTY-Only 5m VWAP Bot Engine (Pullback + Reject + Sentiment Gate)
# Logic     : True VWAP Cross -> Arm (exact bar HH:MM:SS) -> Pullback + Reject
# Interlock : ATM +/-10 PCR10 Delta + Regime Lock (CE blocks BEARISH, PE blocks BULLISH)
# Exits     : 1:1 Trail to BE+Brok + 15:10 SL Tighten + 1:2 R:R + 15:15 EOD Flat
# ==============================================================================
import json
import logging
import os
import time
from datetime import datetime
import numpy as np
import pandas as pd

log = logging.getLogger("VWAP_BOT_NIFTY")

STATE_FILE = "live_journal/vwap_bot_state.json"

SWING_LOOKBACK = 5
STRONG_BODY_ATR = 0.45
PULLBACK_ATR = 0.45
LOOKBACK_BREAK = 6
ARM_LOOKBACK_BARS = 12

PCR_BAND_STRIKES = 10
REJECTION_BUFFER_ATR = 0.05
USE_PCR_INTERLOCK = True

DEFAULT_RR = 2.0
WIDE_SL_RR = 1.5
TRAIL_AT_1R = True
EXIT_ON_VWAP_CROSS = True
VWAP_EXIT_CONFIRM = 2

USE_OI_FILTER = False
USE_STRICT_PCR_OI_GATE = False
OPTION_DELTA_FB = 0.50

ATR_EXP_RATIO_MIN = 1.05
PCR_DELTA_MIN = 0.02
TG_TELEMETRY_COOLDOWN_SEC = 300

SENTIMENT_CONFIRM_BARS = 3
SENTIMENT_LOCK_COOLDOWN_SEC = 1800

CHOP_VWAP_DIST_ATR_MIN = 0.35
CHOP_RANGE_ATR_MIN = 0.85
ONE_WAY_DROP_PCT_MAX = -4.0
ONE_WAY_RALLY_PCT_IDX = 0.5

INDEX_ENTRY_START = "09:20"
INDEX_ENTRY_END = "14:45"
TIGHTEN_SL_HHMM = "15:10"
INDEX_SQUARE_OFF = "15:15"

DAILY_LOSS_GUARD_INR = -1500.0
MONTHLY_LOSS_GUARD_INR = -3500.0

VWAP_INDEX_CONFIGS = {
    "NIFTY": {"enabled": True, "type": "INDEX_OPT", "tf_min": 5, "min_risk": 5.0, "wide_sl": 45.0, "step": 50},
}


class VwapBotEngine:
    def __init__(self, paper_mode: bool = True, sandbox_mode: bool = False, dashboard_router=None):
        self.paper_mode = bool(paper_mode)
        self.sandbox_mode = bool(sandbox_mode)
        self.tg_ai_chat = None
        self.dashboard_router = dashboard_router

        self.active_positions = {}
        self.last_eval_bar_ts = {}
        self.last_bear_idx = {}
        self.last_bull_idx = {}
        self.last_bull_xover_time = {}
        self.last_bear_xover_time = {}
        self.armed_side = {}
        self.armed_time = {}
        self.open_pcr_by_date = {}
        self.day_open_spot_by_date = {}
        self._seeded_date = ""

        self.regime_state = {}
        self.regime_candidate = {}
        self.regime_streak = {}
        self.regime_locked_until = {}
        self.latest_pcr_info = {"tag": "PCR10=N/A | RANGE_REGIME", "sentiment": "RANGE_REGIME"}

        self.last_tg_telemetry_ts = 0.0
        self.last_tg_telemetry_bar = {}
        self.last_date_str = ""
        self.day_realized_pnl = 0.0
        self.month_realized_pnl = 0.0
        self.day_trades_count = 0
        self.day_wins_count = 0
        self._load_state()

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            payload = {
                "last_date_str": self.last_date_str,
                "active_positions": self.active_positions,
                "last_eval_bar_ts": self.last_eval_bar_ts,
                "last_bear_idx": self.last_bear_idx,
                "last_bull_idx": self.last_bull_idx,
                "last_bull_xover_time": self.last_bull_xover_time,
                "last_bear_xover_time": self.last_bear_xover_time,
                "armed_side": self.armed_side,
                "armed_time": self.armed_time,
                "open_pcr_by_date": self.open_pcr_by_date,
                "day_open_spot_by_date": self.day_open_spot_by_date,
                "regime_state": self.regime_state,
                "regime_candidate": self.regime_candidate,
                "regime_streak": self.regime_streak,
                "regime_locked_until": self.regime_locked_until,
                "day_realized_pnl": self.day_realized_pnl,
                "day_trades_count": self.day_trades_count,
                "day_wins_count": self.day_wins_count,
            }
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            log.warning(f"[VWAP BOT STATE] Save warning: {e}")

    def _load_state(self):
        if not os.path.isfile(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            self.last_date_str = str(data.get("last_date_str", ""))
            self.active_positions = data.get("active_positions", {}) or {}
            self.last_eval_bar_ts = data.get("last_eval_bar_ts", {}) or {}
            self.last_bear_idx = data.get("last_bear_idx", {}) or {}
            self.last_bull_idx = data.get("last_bull_idx", {}) or {}
            self.last_bull_xover_time = data.get("last_bull_xover_time", {}) or {}
            self.last_bear_xover_time = data.get("last_bear_xover_time", {}) or {}
            self.armed_side = data.get("armed_side", {}) or {}
            self.armed_time = data.get("armed_time", {}) or {}
            self.open_pcr_by_date = data.get("open_pcr_by_date", {}) or {}
            self.day_open_spot_by_date = data.get("day_open_spot_by_date", {}) or {}
            self.regime_state = data.get("regime_state", {}) or {}
            self.regime_candidate = data.get("regime_candidate", {}) or {}
            self.regime_streak = data.get("regime_streak", {}) or {}
            self.regime_locked_until = data.get("regime_locked_until", {}) or {}
            self.day_realized_pnl = float(data.get("day_realized_pnl", 0.0) or 0.0)
            self.day_trades_count = int(data.get("day_trades_count", 0) or 0)
            self.day_wins_count = int(data.get("day_wins_count", 0) or 0)
            log.info(f"[VWAP BOT STATE LOADED] NIFTY Active: {len(self.active_positions)} | Date: {self.last_date_str}")
        except Exception as e:
            log.warning(f"[VWAP BOT STATE] Load warning: {e}")

    def _reset_if_new_day(self, now_ist: datetime):
        d_str = now_ist.strftime("%Y-%m-%d")
        if d_str != self.last_date_str:
            self.last_date_str = d_str
            self._seeded_date = ""
            self.last_eval_bar_ts.clear()
            self.last_bear_idx.clear()
            self.last_bull_idx.clear()
            self.last_bull_xover_time.clear()
            self.last_bear_xover_time.clear()
            self.armed_side.clear()
            self.armed_time.clear()
            self.regime_state.clear()
            self.regime_candidate.clear()
            self.regime_streak.clear()
            self.regime_locked_until.clear()
            self.day_realized_pnl = 0.0
            self.day_trades_count = 0
            self.day_wins_count = 0
            self._save_state()

    @staticmethod
    def _resample_tf(df_1m: pd.DataFrame, tf_min: int, end_time: str = "15:30") -> pd.DataFrame:
        if df_1m is None or df_1m.empty:
            return pd.DataFrame()
        df = df_1m.copy()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        res = (
            df.set_index("timestamp", drop=True)
            .between_time("09:00", end_time)
            .resample(f"{int(tf_min)}min", origin="start_day", closed="left", label="left")
            .agg(
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                volume=("volume", "sum"),
                oi=("oi", "last"),
            )
            .dropna()
        )
        out = res.reset_index(drop=True)
        out["timestamp"] = pd.to_datetime(res.index)
        out["hhmm"] = out["timestamp"].dt.strftime("%H:%M")
        return out

    @staticmethod
    def _find_atm_option(chain: list, atm_strike: int, opt_type: str, lot_qty: int) -> dict:
        field = "call_options" if opt_type == "CE" else "put_options"
        row = next((r for r in (chain or []) if int(round(float(r.get("strike_price", 0)))) == int(atm_strike)), None)
        if not row:
            return {}
        opt = row.get(field) or {}
        ik = opt.get("instrument_key")
        if not ik:
            return {}
        mkt = opt.get("market_data") or {}
        px = float(mkt.get("ask_price") or mkt.get("ltp") or mkt.get("close_price") or 0.0)
        if px <= 0:
            return {}
        return {"instrument_key": ik, "strike": int(atm_strike), "opt_type": opt_type, "qty": int(lot_qty), "ltp": round(px, 2)}

    def _seed_arms_from_history(self, sym: str, date_str: str, b_tf: pd.DataFrame):
        if b_tf is None or len(b_tf) < 3:
            return
        closed_df = b_tf.iloc[:-1]
        found_side = found_ts = None
        found_idx = -1
        last_bull_i = last_bear_i = -1
        last_bull_t = last_bear_t = ""

        for i in range(len(closed_df)):
            r = closed_df.iloc[i]
            if not str(r["timestamp"]).startswith(date_str):
                continue
            t_str = pd.to_datetime(r["timestamp"]).strftime("%H:%M:%S")
            if bool(r.get("strong_bull_cross", False)):
                found_side, found_idx, found_ts = "CE", i, r["timestamp"]
                last_bull_i, last_bull_t = i, t_str
            elif bool(r.get("strong_bear_cross", False)):
                found_side, found_idx, found_ts = "PE", i, r["timestamp"]
                last_bear_i, last_bear_t = i, t_str

        if last_bull_i >= 0:
            self.last_bull_idx[sym] = last_bull_i
            self.last_bull_xover_time[sym] = last_bull_t
        if last_bear_i >= 0:
            self.last_bear_idx[sym] = last_bear_i
            self.last_bear_xover_time[sym] = last_bear_t

        if found_side is not None and ((len(closed_df) - 1) - found_idx) <= ARM_LOOKBACK_BARS:
            self.armed_side[sym] = found_side
            self.armed_time[sym] = pd.to_datetime(found_ts).strftime("%H:%M:%S")
            self._save_state()
            log.info(f"[ARM SEEDED 09:15+] {sym} {found_side} | Exact XOver @ {self.armed_time[sym]}")
        else:
            self.armed_side[sym] = None
            self.armed_time[sym] = None
            self._save_state()
            log.info(f"[ARM SEEDED 09:15+] {sym} NONE (no crossover within {ARM_LOOKBACK_BARS} bars)")

    def _update_locked_regime(self, sym: str, spot_now: float, vwap_val: float, atr_val: float, cum_pcr: float, pcr_delta: float) -> str:
        now_ts = time.time()
        atr_safe = max(atr_val, 1e-6)
        dist_atr = (spot_now - vwap_val) / atr_safe

        if dist_atr >= 0.45 and (cum_pcr <= 0.0 or cum_pcr >= 0.85 or pcr_delta >= -0.02):
            raw_regime = "BULLISH_REGIME"
        elif dist_atr <= -0.45 and (cum_pcr <= 0.0 or cum_pcr <= 1.15 or pcr_delta <= 0.02):
            raw_regime = "BEARISH_REGIME"
        else:
            raw_regime = "RANGE_REGIME"

        current = self.regime_state.get(sym)
        if current is None:
            self.regime_state[sym] = raw_regime
            self.regime_locked_until[sym] = now_ts + SENTIMENT_LOCK_COOLDOWN_SEC
            self.regime_streak[sym] = 0
            self._save_state()
            return raw_regime

        if raw_regime == current:
            self.regime_candidate[sym] = current
            self.regime_streak[sym] = 0
            return current

        if now_ts < float(self.regime_locked_until.get(sym, 0.0)):
            return current

        if self.regime_candidate.get(sym) == raw_regime:
            self.regime_streak[sym] = int(self.regime_streak.get(sym, 0)) + 1
        else:
            self.regime_candidate[sym] = raw_regime
            self.regime_streak[sym] = 1

        if int(self.regime_streak.get(sym, 0)) >= SENTIMENT_CONFIRM_BARS:
            self.regime_state[sym] = raw_regime
            self.regime_locked_until[sym] = now_ts + SENTIMENT_LOCK_COOLDOWN_SEC
            self.regime_streak[sym] = 0
            self._save_state()
            log.info(f"[REGIME LOCKED] {sym} -> {raw_regime} (30m lock)")

        return self.regime_state[sym]

    def _compute_pcr_telemetry(self, sym: str, date_str: str, spot_now: float, vwap_val: float, atr_val: float, chain: list, step: int = 50) -> dict:
        atm_strike = int(round(spot_now / step) * step) if step > 0 else 0
        band_pts = PCR_BAND_STRIKES * step

        ce_oi = pe_oi = 0.0
        rows_used = 0
        for row in (chain or []):
            strike = int(round(float(row.get("strike_price", 0) or 0)))
            if atm_strike > 0 and abs(strike - atm_strike) > band_pts:
                continue
            cm = (row.get("call_options") or {}).get("market_data") or {}
            pm = (row.get("put_options") or {}).get("market_data") or {}
            ce_oi += float(cm.get("oi") or 0.0)
            pe_oi += float(pm.get("oi") or 0.0)
            rows_used += 1

        key = f"{date_str}_{sym}"
        if ce_oi > 0.0:
            cum_pcr = pe_oi / ce_oi
            if key not in self.open_pcr_by_date:
                self.open_pcr_by_date[key] = cum_pcr
                self.day_open_spot_by_date[key] = spot_now
                self._save_state()
            pcr_delta = cum_pcr - self.open_pcr_by_date[key]
            pcr_txt = f"PCR10={cum_pcr:.2f} (Δ{pcr_delta:+.3f})"
        else:
            cum_pcr = 0.0
            pcr_delta = 0.0
            pcr_txt = "PCR10=N/A"

        price_delta = spot_now - self.day_open_spot_by_date.get(key, spot_now)
        regime = self._update_locked_regime(sym, spot_now, vwap_val, atr_val, cum_pcr, pcr_delta)
        info = {
            "pcr": round(cum_pcr, 3),
            "cum_pcr": round(cum_pcr, 3),
            "pcr_delta": round(pcr_delta, 4),
            "price_delta": round(price_delta, 2),
            "sentiment": regime,
            "strikes_used": rows_used,
            "tag": f"{pcr_txt} | {regime} | dPx={price_delta:+.1f}",
        }
        self.latest_pcr_info = info
        return info

    def _send_vwap_telemetry_tg(self, notify_fn, now_ist: datetime, bar_ts: str, closed_row, pcr_info: dict, status_txt: str):
        if not notify_fn:
            return
        now_ts = time.time()
        same_bar = self.last_tg_telemetry_bar.get("NIFTY") == bar_ts
        if same_bar and (now_ts - self.last_tg_telemetry_ts) < TG_TELEMETRY_COOLDOWN_SEC:
            return
        if (not same_bar) and (now_ts - self.last_tg_telemetry_ts) < 60:
            return
        self.last_tg_telemetry_bar["NIFTY"] = bar_ts
        self.last_tg_telemetry_ts = now_ts
        armed = self.armed_side.get("NIFTY") or "NONE"
        arm_t = self.armed_time.get("NIFTY") or "-"
        xover_t = (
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
        try:
            notify_fn(msg, silent=True)
        except TypeError:
            notify_fn(msg)

    def _compute_signals(self, fut_1m: pd.DataFrame, spot_1m: pd.DataFrame, tf_min: int):
        fut_tf = self._resample_tf(fut_1m, tf_min, end_time="15:30")
        spot_tf = self._resample_tf(spot_1m, tf_min, end_time="15:30")
        if len(fut_tf) < 8 or len(spot_tf) < 8:
            return pd.DataFrame()
        tp = (fut_tf["high"] + fut_tf["low"] + fut_tf["close"]) / 3.0
        vw = fut_tf["volume"].where(fut_tf["volume"] > 0, 1.0)
        fut_tf["vwap"] = (tp * vw).cumsum() / vw.cumsum()
        tr = pd.concat([
            fut_tf["high"] - fut_tf["low"],
            (fut_tf["high"] - fut_tf["close"].shift(1)).abs(),
            (fut_tf["low"] - fut_tf["close"].shift(1)).abs(),
        ], axis=1).max(axis=1)
        fut_tf["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
        fut_tf["atr_sma"] = fut_tf["atr"].rolling(20, min_periods=5).mean()
        fut_tf["atr_ratio"] = (fut_tf["atr"] / fut_tf["atr_sma"].replace(0.0, np.nan)).fillna(1.0)
        fut_tf["atr_expanding"] = (fut_tf["atr"] > fut_tf["atr"].shift(1)) & (fut_tf["atr_ratio"] >= ATR_EXP_RATIO_MIN)
        fut_tf["body"] = (fut_tf["close"] - fut_tf["open"]).abs()
        fut_tf["swing_high"] = fut_tf["high"].rolling(SWING_LOOKBACK, min_periods=2).max().shift(1)
        fut_tf["swing_low"] = fut_tf["low"].rolling(SWING_LOOKBACK, min_periods=2).min().shift(1)
        fut_tf["oi_chg"] = fut_tf["oi"].diff().fillna(0.0)

        rng = (fut_tf["high"] - fut_tf["low"]).clip(lower=1e-6)
        lower_wick = np.minimum(fut_tf["open"], fut_tf["close"]) - fut_tf["low"]
        upper_wick = fut_tf["high"] - np.maximum(fut_tf["open"], fut_tf["close"])
        hammer_ok = (lower_wick >= 2.0 * fut_tf["body"].clip(lower=1e-6)) & (upper_wick <= 0.35 * rng)
        star_ok = (upper_wick >= 2.0 * fut_tf["body"].clip(lower=1e-6)) & (lower_wick <= 0.35 * rng)

        prev_close = fut_tf["close"].shift(1)
        prev_vwap = fut_tf["vwap"].shift(1)
        bull_vwap_xover = (prev_close <= prev_vwap) & (fut_tf["close"] > fut_tf["vwap"])
        bear_vwap_xover = (prev_close >= prev_vwap) & (fut_tf["close"] < fut_tf["vwap"])

        fut_tf["close_above_vwap_2"] = (fut_tf["close"] > fut_tf["vwap"]).rolling(VWAP_EXIT_CONFIRM).sum() >= VWAP_EXIT_CONFIRM
        fut_tf["close_below_vwap_2"] = (fut_tf["close"] < fut_tf["vwap"]).rolling(VWAP_EXIT_CONFIRM).sum() >= VWAP_EXIT_CONFIRM
        fut_tf["strong_bear_cross"] = (
            bear_vwap_xover
            & (((fut_tf["close"] < fut_tf["open"]) & (fut_tf["body"] >= STRONG_BODY_ATR * fut_tf["atr"])) | star_ok)
        )
        fut_tf["strong_bull_cross"] = (
            bull_vwap_xover
            & (((fut_tf["close"] > fut_tf["open"]) & (fut_tf["body"] >= STRONG_BODY_ATR * fut_tf["atr"])) | hammer_ok)
        )
        return pd.merge(fut_tf, spot_tf[["timestamp", "open", "high", "low", "close"]], on="timestamp", suffixes=("", "_spot"))

    def _manage_positions(
        self, now_ist, b_full_map, b_latest_map, fetch_quotes_fn, place_order_fn,
        fetch_charges_fn, record_journal_fn, notify_fn, add_day_pnl_fn,
        register_closed_trade_fn, ws_feed=None, ai_agent=None
    ):
        if not self.active_positions:
            return
        hhmm = now_ist.strftime("%H:%M")
        query_keys = [k for pos in self.active_positions.values() for k in (pos.get("spot_key"), pos.get("trade_key")) if k]
        quotes = fetch_quotes_fn(list(dict.fromkeys(query_keys))) if query_keys else {}
        state_dirty = False

        for sym, pos in list(self.active_positions.items()):
            force_eod_close = hhmm >= INDEX_SQUARE_OFF
            spot_q = quotes.get(pos.get("spot_key", "")) or {}
            trade_q = quotes.get(pos.get("trade_key", "")) or {}
            spot_ltp = float(spot_q.get("last_price") or pos.get("last_spot") or pos.get("spot_entry") or 0.0)
            trade_ltp = float(trade_q.get("last_price") or pos.get("last_trade_ltp") or pos.get("entry_price") or 0.0)
            if (spot_ltp <= 0 or trade_ltp <= 0) and not force_eod_close:
                continue
            if spot_ltp > 0:
                pos["last_spot"] = spot_ltp
            if trade_ltp > 0:
                pos["last_trade_ltp"] = trade_ltp
                pos["peak_px"] = max(float(pos.get("peak_px", trade_ltp)), trade_ltp)

            side = pos["side"]
            is_short = side == "PE"
            entry_px = float(pos.get("entry_price") or 0.0)
            units = float(pos.get("qty") or pos.get("pnl_units") or 1)
            if entry_px > 0 and trade_ltp > 0:
                mtm_val = round((trade_ltp - entry_px) * units, 2)
                pos["last_net_mtm"] = mtm_val
                pos["unrealized_pnl"] = mtm_val
                state_dirty = True

            if (not force_eod_close) and TRAIL_AT_1R and not pos.get("trailed", False) and spot_ltp > 0:
                hit_1r = (spot_ltp <= pos["trail_trigger"]) if is_short else (spot_ltp >= pos["trail_trigger"])
                if hit_1r:
                    est_chg = float(pos.get("est_charges", 0.0))
                    live_delta = ws_feed.get_live_delta(pos["trade_key"], fallback=pos.get("entry_delta", OPTION_DELTA_FB)) if ws_feed is not None else pos.get("entry_delta", OPTION_DELTA_FB)
                    brok_buf = (est_chg / max(int(pos["qty"]), 1)) / max(live_delta, 0.15)
                    pos["current_sl"] = (pos["spot_entry"] - brok_buf) if is_short else (pos["spot_entry"] + brok_buf)
                    pos["trailed"] = True
                    state_dirty = True
                    self._save_state()

            if (not force_eod_close) and hhmm >= TIGHTEN_SL_HHMM and not pos.get("tightened_1510", False):
                risk_dist = abs(float(pos["spot_entry"]) - float(pos["spot_sl"]))
                pos["current_sl"] = min(float(pos["current_sl"]), float(pos["spot_entry"]) + 0.25 * risk_dist) if is_short else max(float(pos["current_sl"]), float(pos["spot_entry"]) - 0.25 * risk_dist)
                pos["tightened_1510"] = True
                state_dirty = True
                self._save_state()

            exit_reason = None
            latest_bar = b_latest_map.get(sym)
            vwap_exit_hit = bool(
                EXIT_ON_VWAP_CROSS and pos.get("trailed", False) and latest_bar is not None and (
                    latest_bar.get("close_above_vwap_2", False) if is_short else latest_bar.get("close_below_vwap_2", False)
                )
            )
            if force_eod_close:
                exit_reason = "VWAP_SQ_OFF_1515"
            elif is_short:
                if spot_ltp >= pos["current_sl"]:
                    exit_reason = "VWAP_TRAIL_BE_BROK" if pos.get("trailed", False) else "VWAP_SL_HIT"
                elif (not pos.get("extend_rally")) and spot_ltp <= pos["spot_target"]:
                    exit_reason = f"VWAP_TARGET_1:{pos['rr']}"
                elif vwap_exit_hit:
                    exit_reason = "VWAP_EXIT_2C"
            else:
                if spot_ltp <= pos["current_sl"]:
                    exit_reason = "VWAP_TRAIL_BE_BROK" if pos.get("trailed", False) else "VWAP_SL_HIT"
                elif (not pos.get("extend_rally")) and spot_ltp >= pos["spot_target"]:
                    exit_reason = f"VWAP_TARGET_1:{pos['rr']}"
                elif vwap_exit_hit:
                    exit_reason = "VWAP_EXIT_2C"
            if not exit_reason:
                continue

            fallback_exit_px = trade_ltp if trade_ltp > 0 else float(pos.get("last_trade_ltp") or pos.get("entry_price") or 0.0)
            res = place_order_fn(pos["trade_key"], pos["qty"], "SELL", fallback_exit_px, pos["tick_size"])
            status = str((res or {}).get("status", "")).lower()
            if status == "success":
                exit_px = float(res.get("fill_price") or fallback_exit_px)
                final_reason = exit_reason
            elif force_eod_close and status in ("timeout_cancelled", "throttled", "error", "unresolved"):
                exit_px = fallback_exit_px
                final_reason = f"{exit_reason}_FORCE_CLOSE"
            else:
                continue

            self.active_positions.pop(sym, None)
            state_dirty = False
            self._save_state()
            mult = int(pos["pnl_units"])
            pts = round(exit_px - pos["entry_price"], 2)
            gross = round(pts * mult, 2)
            ch = fetch_charges_fn(pos["trade_key"], pos["entry_price"], exit_px, mult, "INDEX_OPT")
            net_pnl = round(gross - float(ch.get("total", 0.0)), 2)
            day_pnl = add_day_pnl_fn(net_pnl)
            self.day_realized_pnl = round(self.day_realized_pnl + net_pnl, 2)
            self.day_trades_count += 1
            if net_pnl > 0:
                self.day_wins_count += 1
            self._save_state()
            row = {
                "trade_no": pos["trade_no"], "date": now_ist.strftime("%Y-%m-%d"),
                "entry_time": pos["entry_time"], "exit_time": now_ist.strftime("%H:%M:%S"),
                "symbol": sym, "contract": pos["contract"], "side": f"BUY_{side}",
                "qty": pos["qty"], "pnl_units": mult, "entry_price": pos["entry_price"],
                "exit_price": exit_px, "peak_price": pos.get("peak_px", exit_px), "max_r": 0.0,
                "points": pts, "sl": round(pos["current_sl"], 2), "target": round(pos["spot_target"], 2),
                "exit_reason": final_reason, "gross_pnl": gross,
                "brokerage": ch.get("brokerage", 0.0), "taxes_other": ch.get("taxes_other", 0.0),
                "charges": ch.get("total", 0.0), "pnl": net_pnl, "day_pnl": day_pnl,
                "setup": f"VWAP_5M_IDX_{side}", "code_version": "VWAP_BOT_V5_NIFTY_ONLY",
            }
            if register_closed_trade_fn is not None:
                register_closed_trade_fn(row)
            record_journal_fn(row)
            notify_fn(f"\n{'✅' if net_pnl >= 0 else '❌'} <b>VWAP EXIT #{pos['trade_no']}</b> <code>{pos['contract']}</code> | Net: <b>₹{net_pnl:+,.2f}</b> | <i>{final_reason}</i>")

        if state_dirty:
            self._save_state()

    def run_cycle(
        self, now_ist, indices_cfg, fut_contracts, expiries_map,
        fetch_intraday_fn, fetch_chain_fn, fetch_quotes_fn,
        place_order_fn, fetch_charges_fn, record_journal_fn,
        notify_fn, get_next_trade_no_fn, add_day_pnl_fn,
        register_closed_trade_fn=None, ws_feed=None, ai_agent=None,
        tg_ai_chat=None
    ):
        self._reset_if_new_day(now_ist)
        hhmm = now_ist.strftime("%H:%M")
        date_str = now_ist.strftime("%Y-%m-%d")
        active_tg_chat = tg_ai_chat if tg_ai_chat is not None else self.tg_ai_chat

        b_latest_map, b_full_map = {}, {}
        sym = "NIFTY"
        vcfg = VWAP_INDEX_CONFIGS[sym]
        cfg = indices_cfg.get(sym, {})
        fut_info = fut_contracts.get(sym, {})
        spot_key = cfg.get("spot_key", "NSE_INDEX|Nifty 50")
        fut_key = fut_info.get("instrument_key", "")
        step = int(cfg.get("step") or vcfg.get("step") or 50)

        if fut_key:
            fut_1m = fetch_intraday_fn(fut_key, 1)
            spot_1m = fetch_intraday_fn(spot_key, 1)
            b_tf = self._compute_signals(fut_1m, spot_1m, tf_min=vcfg["tf_min"])
            if not b_tf.empty and len(b_tf) >= 4:
                b_full_map[sym] = b_tf
                closed_idx = len(b_tf) - 2
                prev_row = b_tf.iloc[closed_idx - 1]
                closed_row = b_tf.iloc[closed_idx]
                b_latest_map[sym] = closed_row
                bar_ts = str(closed_row["timestamp"])
                bar_hhmmss = pd.to_datetime(closed_row["timestamp"]).strftime("%H:%M:%S")

                if self._seeded_date != date_str:
                    self._seeded_date = date_str
                    self._seed_arms_from_history(sym, date_str, b_tf)

                armed_now = self.armed_side.get(sym)
                if armed_now == "CE" and (closed_idx - self.last_bull_idx.get(sym, -999)) > ARM_LOOKBACK_BARS:
                    self.armed_side[sym] = None
                    self.armed_time[sym] = None
                    self._save_state()
                elif armed_now == "PE" and (closed_idx - self.last_bear_idx.get(sym, -999)) > ARM_LOOKBACK_BARS:
                    self.armed_side[sym] = None
                    self.armed_time[sym] = None
                    self._save_state()

                if self.last_eval_bar_ts.get(sym) != bar_ts:
                    self.last_eval_bar_ts[sym] = bar_ts
                    if bool(closed_row["strong_bull_cross"]):
                        self.last_bull_idx[sym] = closed_idx
                        self.last_bull_xover_time[sym] = bar_hhmmss
                        self.armed_side[sym] = "CE"
                        self.armed_time[sym] = bar_hhmmss
                    if bool(closed_row["strong_bear_cross"]):
                        self.last_bear_idx[sym] = closed_idx
                        self.last_bear_xover_time[sym] = bar_hhmmss
                        self.armed_side[sym] = "PE"
                        self.armed_time[sym] = bar_hhmmss
                    self._save_state()

                    future_exps = [e for e in expiries_map.get(sym, []) if str(e) >= date_str]
                    chain = fetch_chain_fn(spot_key, future_exps[0]) if future_exps else []
                    spot_entry = float(closed_row["close_spot"])
                    vwap_val = float(closed_row["vwap"])
                    atr_val = max(float(closed_row["atr"]), 1e-6)
                    pcr_info = self._compute_pcr_telemetry(sym, date_str, spot_entry, vwap_val, atr_val, chain, step=step)

                    status_txt = "SCAN_OK"
                    guards_ok = (self.day_realized_pnl > DAILY_LOSS_GUARD_INR) and (self.month_realized_pnl > MONTHLY_LOSS_GUARD_INR)

                    if sym not in self.active_positions and (INDEX_ENTRY_START <= hhmm <= INDEX_ENTRY_END) and guards_ok:
                        lb_bear = self.last_bear_idx.get(sym, -999)
                        lb_bull = self.last_bull_idx.get(sym, -999)
                        was_bear_recent = (0 < (closed_idx - lb_bear) <= LOOKBACK_BREAK)
                        was_bull_recent = (0 < (closed_idx - lb_bull) <= LOOKBACK_BREAK)
                        oi_ok = (float(closed_row["oi_chg"]) > 0.0) if (USE_OI_FILTER and fut_1m["oi"].sum() > 0) else True

                        close_val = float(closed_row["close"])
                        open_val = float(closed_row["open"])
                        high_val = float(closed_row["high"])
                        low_val = float(closed_row["low"])
                        prev_high = float(prev_row["high"])
                        prev_low = float(prev_row["low"])
                        buf_pts = max(float(cfg.get("tick_size") or 0.05), REJECTION_BUFFER_ATR * atr_val)

                        bull_reject_ok = (low_val <= vwap_val + PULLBACK_ATR * atr_val) and (close_val > vwap_val) and (close_val > open_val)
                        bear_reject_ok = (high_val >= vwap_val - PULLBACK_ATR * atr_val) and (close_val < vwap_val) and (close_val < open_val)
                        bull_break_ok = close_val > (prev_high + buf_pts)
                        bear_break_ok = close_val < (prev_low - buf_pts)

                        pcr_delta = float(pcr_info.get("pcr_delta", 0.0))
                        cum_pcr = float(pcr_info.get("cum_pcr", 0.0))
                        locked_regime = self.regime_state.get(sym, "RANGE_REGIME")

                        bull_sentiment_ok = (
                            True if not USE_PCR_INTERLOCK
                            else ((pcr_delta >= 0.0 or (cum_pcr >= 1.0 and pcr_delta >= -0.005)) and locked_regime != "BEARISH_REGIME")
                        )
                        bear_sentiment_ok = (
                            True if not USE_PCR_INTERLOCK
                            else ((pcr_delta <= 0.0 or (0.0 < cum_pcr <= 1.0 and pcr_delta <= 0.005)) and locked_regime != "BULLISH_REGIME")
                        )

                        bull_armed_ok = (self.armed_side.get(sym) == "CE") or was_bull_recent
                        bear_armed_ok = (self.armed_side.get(sym) == "PE") or was_bear_recent

                        is_long_sig = bull_armed_ok and bull_reject_ok and bull_break_ok and bull_sentiment_ok and oi_ok
                        is_short_sig = bear_armed_ok and bear_reject_ok and bear_break_ok and bear_sentiment_ok and oi_ok

                        chop_ok = (abs(close_val - vwap_val) / atr_val >= CHOP_VWAP_DIST_ATR_MIN) and ((high_val - low_val) / atr_val >= CHOP_RANGE_ATR_MIN)
                        day_open = float(fut_1m["open"].iloc[0]) if (fut_1m is not None and not fut_1m.empty) else close_val
                        day_chg_pct = ((close_val - day_open) / max(day_open, 1e-6)) * 100.0
                        one_way_ok = not ((day_chg_pct <= ONE_WAY_DROP_PCT_MAX and close_val < vwap_val and is_long_sig) or (day_chg_pct >= ONE_WAY_RALLY_PCT_IDX and close_val > vwap_val and is_short_sig))
                        atr_exp = bool(closed_row["atr_expanding"])

                        if (is_long_sig or is_short_sig) and atr_exp and chop_ok and one_way_ok:
                            fut_sl = max(float(closed_row["swing_high"]), high_val) if is_short_sig else min(float(closed_row["swing_low"]), low_val)
                            fut_risk = (fut_sl - close_val) if is_short_sig else (close_val - fut_sl)
                            lot_qty = int(cfg.get("lot_size") or 65)
                            pnl_units = int(cfg.get("pnl_multiplier") or lot_qty)
                            tick_sz = float(cfg.get("tick_size") or 0.05)

                            if fut_risk > vcfg["min_risk"] and future_exps:
                                side = "PE" if is_short_sig else "CE"
                                atm_strike = int(round(spot_entry / step) * step)
                                opt = self._find_atm_option(chain, atm_strike, side, lot_qty)
                                allow_tg = True
                                if active_tg_chat is not None and (not self.paper_mode):
                                    allow_tg = bool(active_tg_chat.ask_trade_permission_auto(f"⚡ <b>{sym}</b> {side} ({pcr_info['tag']})", timeout_sec=60))
                                if opt and allow_tg:
                                    trade_key = opt["instrument_key"]
                                    if ws_feed is not None:
                                        ws_feed.subscribe([trade_key], mode="full")
                                    res = place_order_fn(trade_key, lot_qty, "BUY", opt["ltp"], tick_sz)
                                    status = str((res or {}).get("status", "")).lower()
                                    if status == "success":
                                        fill_px = float(res["fill_price"])
                                        t_no = get_next_trade_no_fn()
                                        live_delta = ws_feed.get_live_delta(trade_key, fallback=OPTION_DELTA_FB) if ws_feed is not None else OPTION_DELTA_FB
                                        est_charges = float(fetch_charges_fn(trade_key, fill_px, fill_px, lot_qty, "INDEX_OPT").get("total", 0.0))
                                        rr = WIDE_SL_RR if fut_risk > vcfg["wide_sl"] else DEFAULT_RR
                                        spot_sl = (spot_entry + fut_risk) if is_short_sig else (spot_entry - fut_risk)
                                        spot_target = (spot_entry - rr * fut_risk) if is_short_sig else (spot_entry + rr * fut_risk)
                                        trail_trigger = (spot_entry - fut_risk) if is_short_sig else (spot_entry + fut_risk)
                                        self.armed_side[sym] = None
                                        self.armed_time[sym] = None
                                        self.active_positions[sym] = {
                                            "trade_no": t_no, "symbol": sym, "seg_type": "INDEX_OPT",
                                            "contract": f"BUY {sym} {atm_strike} {side}", "spot_key": spot_key,
                                            "fut_key": fut_key, "trade_key": trade_key, "side": side,
                                            "qty": lot_qty, "pnl_units": pnl_units, "tick_size": tick_sz,
                                            "entry_price": fill_px, "last_trade_ltp": fill_px, "peak_px": fill_px,
                                            "last_net_mtm": 0.0, "unrealized_pnl": 0.0, "entry_delta": live_delta,
                                            "est_charges": est_charges, "spot_entry": spot_entry, "last_spot": spot_entry,
                                            "spot_sl": spot_sl, "current_sl": spot_sl, "spot_target": spot_target,
                                            "trail_trigger": trail_trigger, "trailed": False, "tightened_1510": False,
                                            "extend_rally": False, "rr": rr, "entry_time": now_ist.strftime("%H:%M:%S"),
                                        }
                                        self._save_state()
                                        status_txt = f"ENTERED_{side}"
                                        notify_fn(f"\n⚡ <b>VWAP ENTRY #{t_no}</b> <code>BUY {sym} {atm_strike} {side}</code> @ ₹{fill_px:.2f} | {pcr_info['tag']}")
                        else:
                            status_txt = f"WAIT(bSent={bull_sentiment_ok},sSent={bear_sentiment_ok},brk={bull_break_ok or bear_break_ok},atr={atr_exp})"
                    elif not guards_ok:
                        status_txt = "LOSS_GUARD_LOCK"
                    elif sym in self.active_positions:
                        status_txt = "IN_TRADE"
                    else:
                        status_txt = "OUT_OF_WINDOW"

                    self._send_vwap_telemetry_tg(notify_fn, now_ist, bar_ts, closed_row, pcr_info, status_txt)

        self._manage_positions(
            now_ist, b_full_map, b_latest_map, fetch_quotes_fn, place_order_fn,
            fetch_charges_fn, record_journal_fn, notify_fn, add_day_pnl_fn,
            register_closed_trade_fn, ws_feed=ws_feed, ai_agent=ai_agent,
        )
