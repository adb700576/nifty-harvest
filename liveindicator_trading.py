# ==============================================================================
# LIVE INDICATOR TRADING & SHADOW VIRTUAL P&L ENGINE (APEX 16 • PULLBACK & RETEST)
# Logic: Strict VWAP Trend Alignment + 3-Step Pullback & Retest (ARM -> RETEST -> BREAK)
# Setups: Support/VWAP Bounce Retest (CE) | Support Breakdown Retest (PE) | Huge 50% Retest
# Execution: Pure ATM Strike + Capped Pure Spot SL (<=0.16%) / 1:1R C2C / 1:2R-3R Tgt
# Exit Guard: Confirmed Anytime OI/Flow + 5m Candle Breakdown/Breakout Reversal
# Sorting: Prefix-Reversal Pancake Sort for Radar Momentum Ranking
# ==============================================================================
import os
import csv
import json
import time
import threading
import logging
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

try:
    from bitmask_core import SignalBitmask
    HAS_BITMASK = True
except Exception:
    HAS_BITMASK = False

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("LIVE_INDICATOR_TRADING")


def pancake_sort(items: list, key=lambda x: x, reverse: bool = False) -> list:
    """
    Sorts a list using only prefix reversals (pancake flips).
    Time complexity: O(n^2), well-suited for small index radar lists.
    """
    arr = list(items)
    n = len(arr)
    for curr_size in range(n, 1, -1):
        ext_idx = 0
        ext_val = key(arr[0])
        for i in range(1, curr_size):
            val = key(arr[i])
            if (not reverse and val > ext_val) or (reverse and val < ext_val):
                ext_val = val
                ext_idx = i

        if ext_idx != curr_size - 1:
            if ext_idx > 0:
                arr[: ext_idx + 1] = arr[: ext_idx + 1][::-1]
            arr[:curr_size] = arr[:curr_size][::-1]
    return arr


SHADOW_JOURNAL_FILE = "live_journal/shadow_intel_trades.csv"
SHADOW_STATE_FILE = "live_journal/shadow_state.json"
SHADOW_DASHBOARD_FILE = "live_journal/shadow_dashboard_state.json"

SHADOW_FIELDS = [
    "shadow_no", "date", "entry_time", "exit_time", "symbol", "strike", "side",
    "qty", "entry_ltp", "exit_ltp", "peak_ltp", "spot_sl", "spot_tgt",
    "spot_entry", "spot_exit", "support_oi", "resistance_oi", "atr_left",
    "cum_flow", "bitmask_hex", "exit_reason", "gross_pnl", "charges", "net_pnl", "cum_shadow_pnl"
]


class LiveIndicatorTradingEngine:
    """
    Read-Only Institutional Microstructure & Shadow P&L Engine (APEX 16):
      1. Enforces Strict VWAP Trend Alignment:
         - CE only when Spot > VWAP (never buys falling knives below VWAP).
         - PE only when Spot < VWAP (captures support breakdowns & resistance rejections).
      2. Never enters on a single raw green/red candle — enforces a 3-Step State Machine:
         Step 1 (ARM): Impulse move / wall break establishes directional bias.
         Step 2 (RETEST): Price pulls back to OI Wall, VWAP, or Huge Candle 50% Midpoint
                          and forms a confirmed rejection candle.
         Step 3 (TRIGGER): Live Spot breaks past the Retest Candle High (CE) or Low (PE).
      3. Controls SL (capped at 0.16% spot), 1:1R C2C Lock, and 1:2R-3R Target 100% on Spot.
    """

    def __init__(self, zone_proximity_pct: float = 0.0008, max_spot_risk_pct: float = 0.0016):
        self.zone_proximity_pct = zone_proximity_pct  # 0.08% (~20 pts NIFTY, ~23 pts FINNIFTY, ~50 pts BANKNIFTY)
        self.max_spot_risk_pct = max_spot_risk_pct    # 0.16% hard cap (~41 pts NIFTY, ~46 pts FINNIFTY)
        self.lock = threading.Lock()
        self.dash_lock = threading.Lock()

        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

        # Full-day cumulative state per symbol (reset every morning)
        self.active_date = {}
        self.cum_flow = {}
        self.cum_flow_ema_fast = {}
        self.cum_flow_ema_slow = {}
        self.prev_spot = {}
        self.prev_pcr = {}
        self.prev_ce_wall_oi = {}
        self.prev_pe_wall_oi = {}
        self.day_open_spot = {}
        self.day_high_spot = {}
        self.day_low_spot = {}

        # Huge impulse candle tracker per symbol
        self.huge_candle_state = {}

        # 3-Step Pullback & Retest State Machine per symbol:
        # {idx: {"stage": "ARMED"|"RETEST_READY", "side": "CE"|"PE", "setup_tag": str,
        #        "arm_ts": str, "zone_lvl": float, "trigger_px": float, "retest_anchor": float, "bars": int}}
        self.retest_setup = {}

        # Latest live summary per symbol for 2nd Pinned Telegram Dashboard
        self.latest_intel = {}

        # Shadow virtual positions, closed shadow trades & zone whipsaw tracker
        self.shadow_positions = {}
        self.shadow_closed = []
        self.shadow_counter = 0
        self.shadow_day_pnl = 0.0
        self.shadow_peak_pnl = 0.0
        self.last_shadow_exit_ts = {}
        self.last_shadow_bar_ts = {}
        self.zone_whipsaw_history = {}

        # Always start fresh pin on new session boot so 2nd Pin never gets lost
        self.shadow_dash_msg_id = None
        self.dash_pulse = False
        self.last_dash_render_ts = 0.0

        self._load_today_shadow_journal()
        self._load_persistent_shadow_state()

    def _is_overnight_dead_hours(self, now_ist: datetime) -> bool:
        hhmm = now_ist.strftime("%H:%M")
        return hhmm >= "23:36" or hhmm < "08:30"

    def _send_telegram_alert(self, msg: str, silent: bool = False):
        if self._is_overnight_dead_hours(datetime.now(IST)) or not self.bot_token or not self.chat_id:
            return
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": msg,
            "parse_mode": "HTML",
            "disable_notification": silent,
        }
        try:
            requests.post(url, json=payload, timeout=8)
        except Exception as e:
            log.warning(f"[SHADOW TELEGRAM] Alert error: {e}")

    def _save_shadow_dashboard_id(self, msg_id: int):
        if not msg_id:
            return
        os.makedirs(os.path.dirname(SHADOW_DASHBOARD_FILE), exist_ok=True)
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        try:
            with open(SHADOW_DASHBOARD_FILE, "w", encoding="utf-8") as f:
                json.dump({"date": today_str, "message_id": int(msg_id)}, f)
        except Exception:
            pass

    def _upsert_shadow_dashboard(self, text: str):
        if self._is_overnight_dead_hours(datetime.now(IST)) or not self.bot_token or not self.chat_id:
            return
        safe_text = text[:3950]

        if self.shadow_dash_msg_id:
            edit_url = f"https://api.telegram.org/bot{self.bot_token}/editMessageText"
            payload = {
                "chat_id": self.chat_id,
                "message_id": self.shadow_dash_msg_id,
                "text": safe_text,
                "parse_mode": "HTML",
            }
            try:
                resp = requests.post(edit_url, json=payload, timeout=8).json()
                desc = str(resp.get("description", "")).lower()
                if resp.get("ok") or "message is not modified" in desc:
                    return
            except Exception:
                return

        send_url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": safe_text,
            "parse_mode": "HTML",
            "disable_notification": True,
        }
        try:
            resp = requests.post(send_url, json=payload, timeout=8).json()
            if resp.get("ok"):
                new_id = int(resp["result"]["message_id"])
                self.shadow_dash_msg_id = new_id
                self._save_shadow_dashboard_id(new_id)
                requests.post(
                    f"https://api.telegram.org/bot{self.bot_token}/pinChatMessage",
                    json={"chat_id": self.chat_id, "message_id": new_id, "disable_notification": True},
                    timeout=6,
                )
        except Exception as e:
            log.warning(f"[SHADOW DASHBOARD] Pin/Send error: {e}")

    def _save_persistent_shadow_state(self):
        os.makedirs(os.path.dirname(SHADOW_STATE_FILE), exist_ok=True)
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        with self.lock:
            payload = {
                "date": today_s,
                "shadow_counter": self.shadow_counter,
                "shadow_day_pnl": self.shadow_day_pnl,
                "shadow_peak_pnl": self.shadow_peak_pnl,
                "shadow_positions": dict(self.shadow_positions),
                "shadow_closed": list(self.shadow_closed),
                "active_date": dict(self.active_date),
                "cum_flow": dict(self.cum_flow),
                "cum_flow_ema_fast": dict(self.cum_flow_ema_fast),
                "cum_flow_ema_slow": dict(self.cum_flow_ema_slow),
                "day_open_spot": dict(self.day_open_spot),
                "day_high_spot": dict(self.day_high_spot),
                "day_low_spot": dict(self.day_low_spot),
                "last_shadow_exit_ts": dict(self.last_shadow_exit_ts),
                "last_shadow_bar_ts": dict(self.last_shadow_bar_ts),
                "zone_whipsaw_history": dict(self.zone_whipsaw_history),
                "huge_candle_state": dict(self.huge_candle_state),
                "retest_setup": dict(self.retest_setup),
            }
        try:
            tmp = SHADOW_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, SHADOW_STATE_FILE)
        except Exception as e:
            log.warning(f"[SHADOW STATE] Save warning: {e}")

    def _load_persistent_shadow_state(self):
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(SHADOW_STATE_FILE):
            return
        try:
            with open(SHADOW_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f) or {}
            if st.get("date") != today_s:
                return
            with self.lock:
                self.shadow_counter = max(self.shadow_counter, int(st.get("shadow_counter", 0)))
                if st.get("shadow_closed"):
                    self.shadow_closed = st["shadow_closed"]
                    self.shadow_day_pnl = round(sum(float(x.get("net_pnl") or 0.0) for x in self.shadow_closed), 2)
                self.shadow_peak_pnl = max(float(st.get("shadow_peak_pnl", 0.0)), self.shadow_day_pnl)
                self.shadow_positions = st.get("shadow_positions") or {}
                self.active_date.update(st.get("active_date") or {})
                self.cum_flow.update(st.get("cum_flow") or {})
                self.cum_flow_ema_fast.update(st.get("cum_flow_ema_fast") or {})
                self.cum_flow_ema_slow.update(st.get("cum_flow_ema_slow") or {})
                self.day_open_spot.update(st.get("day_open_spot") or {})
                self.day_high_spot.update(st.get("day_high_spot") or {})
                self.day_low_spot.update(st.get("day_low_spot") or {})
                self.last_shadow_exit_ts.update(st.get("last_shadow_exit_ts") or {})
                self.last_shadow_bar_ts.update(st.get("last_shadow_bar_ts") or {})
                self.zone_whipsaw_history.update(st.get("zone_whipsaw_history") or {})
                self.huge_candle_state.update(st.get("huge_candle_state") or {})
                self.retest_setup.update(st.get("retest_setup") or {})
            log.info(
                f"[SHADOW RESTORED] {len(self.shadow_closed)} closed | {len(self.shadow_positions)} open | Net: ₹{self.shadow_day_pnl:+.2f}"
            )
        except Exception as e:
            log.warning(f"[SHADOW STATE] Load warning: {e}")

    def _load_today_shadow_journal(self):
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(SHADOW_JOURNAL_FILE):
            return
        try:
            with open(SHADOW_JOURNAL_FILE, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    if str(r.get("date", "")).strip() == today_s:
                        self.shadow_closed.append(r)
                        pnl = float(r.get("net_pnl") or 0.0)
                        self.shadow_day_pnl = round(self.shadow_day_pnl + pnl, 2)
                        self.shadow_peak_pnl = max(self.shadow_peak_pnl, self.shadow_day_pnl)
                        self.shadow_counter = max(self.shadow_counter, int(float(r.get("shadow_no") or 0)))
        except Exception as e:
            log.warning(f"[SHADOW INTEL] Journal load warning: {e}")

    def _record_shadow_trade(self, row: dict):
        os.makedirs(os.path.dirname(SHADOW_JOURNAL_FILE), exist_ok=True)
        file_exists = os.path.isfile(SHADOW_JOURNAL_FILE) and os.path.getsize(SHADOW_JOURNAL_FILE) > 0
        try:
            with open(SHADOW_JOURNAL_FILE, "a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=SHADOW_FIELDS)
                if not file_exists:
                    writer.writeheader()
                writer.writerow({k: row.get(k, "") for k in SHADOW_FIELDS})
        except Exception as e:
            log.warning(f"[SHADOW INTEL] Write error: {e}")

    def _estimate_opt_charges(self, buy_px: float, sell_px: float, qty: int) -> float:
        buy_val = buy_px * qty
        sell_val = sell_px * qty
        turnover = buy_val + sell_val
        brokerage = 40.0
        stt = sell_val * 0.000625
        txn = turnover * 0.0005
        stamp = buy_val * 0.00003
        sebi = turnover * 0.000001
        gst = (brokerage + txn + sebi) * 0.18
        return round(brokerage + stt + txn + stamp + sebi + gst, 2)

    def _extract_chain_metrics(self, spot: float, chain: list, step: int) -> dict:
        """Identifies strongest OI Support (Max PE OI), OI Resistance (Max CE OI), PCR & exact ATM CE/PE."""
        atm_strike = int(round(spot / step) * step)
        out = {
            "pcr": 1.0,
            "sup_strike": atm_strike - step,
            "res_strike": atm_strike + step,
            "sup_pe_oi": 0.0,
            "res_ce_oi": 0.0,
            "atm_ce": None,
            "atm_pe": None,
            "avg_iv": 0.0,
        }
        if not chain:
            return out

        tot_pe_oi, tot_ce_oi = 0.0, 0.0
        max_pe_oi, max_ce_oi = -1.0, -1.0
        sup_k, res_k = out["sup_strike"], out["res_strike"]
        ivs = []
        best_ce_dist, best_pe_dist = 999999.0, 999999.0

        for row in chain:
            strike = float(row.get("strike_price") or 0.0)
            if strike <= 0:
                continue
            ce = row.get("call_options") or {}
            pe = row.get("put_options") or {}
            ce_mkt = ce.get("market_data") or {}
            pe_mkt = pe.get("market_data") or {}
            ce_grk = ce.get("option_greeks") or {}
            pe_grk = pe.get("option_greeks") or {}

            ce_oi = float(ce_mkt.get("oi") or 0.0)
            pe_oi = float(pe_mkt.get("oi") or 0.0)
            tot_ce_oi += ce_oi
            tot_pe_oi += pe_oi

            if abs(strike - spot) <= (6 * step):
                if strike <= spot + (0.25 * step) and pe_oi > max_pe_oi:
                    max_pe_oi = pe_oi
                    sup_k = int(strike)
                if strike >= spot - (0.25 * step) and ce_oi > max_ce_oi:
                    max_ce_oi = ce_oi
                    res_k = int(strike)

            dist_from_atm = abs(strike - atm_strike)
            if dist_from_atm <= step:
                ce_ltp = float(ce_mkt.get("ltp") or 0.0)
                pe_ltp = float(pe_mkt.get("ltp") or 0.0)
                ce_iv = float(ce_grk.get("iv") or 0.0)
                pe_iv = float(pe_grk.get("iv") or 0.0)
                if ce_iv > 0:
                    ivs.append(ce_iv)
                if pe_iv > 0:
                    ivs.append(pe_iv)

                if ce_ltp >= 20.0 and ce.get("instrument_key") and dist_from_atm < best_ce_dist:
                    best_ce_dist = dist_from_atm
                    out["atm_ce"] = {
                        "strike": int(strike),
                        "instrument_key": ce["instrument_key"],
                        "ltp": ce_ltp,
                    }
                if pe_ltp >= 20.0 and pe.get("instrument_key") and dist_from_atm < best_pe_dist:
                    best_pe_dist = dist_from_atm
                    out["atm_pe"] = {
                        "strike": int(strike),
                        "instrument_key": pe["instrument_key"],
                        "ltp": pe_ltp,
                    }

        out["pcr"] = round(tot_pe_oi / tot_ce_oi, 3) if tot_ce_oi > 0 else 1.0
        out["sup_strike"] = sup_k
        out["res_strike"] = res_k
        out["sup_pe_oi"] = max_pe_oi
        out["res_ce_oi"] = max_ce_oi
        out["avg_iv"] = round(float(np.mean(ivs)), 2) if ivs else 0.0
        return out

    def _get_5m_candle_context(self, idx: str, df_1m: pd.DataFrame, spot: float, atr_1m: float) -> dict:
        """
        Returns latest closed 5m candle, 3-bar range compression check, AND detects/tracks
        Huge Impulse Candles (>= 2.2x ATR5m with >= 55% body).
        """
        if df_1m is None or len(df_1m) < 6:
            return {}
        tmp = df_1m.copy().set_index("timestamp")
        df_5m = tmp.resample("5min").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna().reset_index()
        if len(df_5m) < 2:
            return {}

        bar = df_5m.iloc[-2]
        bar_ts = str(bar["timestamp"])
        o_p, h_p, l_p, c_p = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        rng = max(h_p - l_p, 1e-6)
        body = abs(c_p - o_p)
        body_ratio = body / rng
        lower_wick = min(o_p, c_p) - l_p
        upper_wick = h_p - max(o_p, c_p)

        atr_5m = max(atr_1m * 2.2, spot * 0.0012)
        is_huge_candle = (rng >= (2.2 * atr_5m)) and (body_ratio >= 0.55)

        hc = self.huge_candle_state.get(idx)
        if is_huge_candle and (not hc or hc.get("bar_ts") != bar_ts):
            hc = {
                "bar_ts": bar_ts,
                "dir": "BULL" if c_p > o_p else "BEAR",
                "high": round(h_p, 2),
                "low": round(l_p, 2),
                "mid": round((h_p + l_p) / 2.0, 2),
                "rng": round(rng, 2),
                "seen_bars": [bar_ts],
            }
            self.huge_candle_state[idx] = hc
        elif hc is not None:
            seen = hc.setdefault("seen_bars", [])
            if bar_ts not in seen:
                seen.append(bar_ts)
            if len(seen) > 7:
                self.huge_candle_state.pop(idx, None)
                hc = None

        is_choppy_box = False
        if len(df_5m) >= 4:
            recent_3 = df_5m.iloc[-4:-1]
            box_span = float(recent_3["high"].max() - recent_3["low"].min())
            min_trending_span = max(atr_1m * 3.5, spot * 0.0018)
            if box_span < min_trending_span:
                is_choppy_box = True

        return {
            "bar_ts": bar_ts,
            "open": o_p, "high": h_p, "low": l_p, "close": c_p,
            "lower_wick_ratio": lower_wick / rng,
            "upper_wick_ratio": upper_wick / rng,
            "is_bull_bar": (c_p > o_p) or ((lower_wick / rng) >= 0.45 and c_p >= (l_p + 0.55 * rng)),
            "is_bear_bar": (c_p < o_p) or ((upper_wick / rng) >= 0.45 and c_p <= (h_p - 0.55 * rng)),
            "is_choppy_box": is_choppy_box,
            "is_huge_candle": is_huge_candle,
            "huge_candle": hc,
        }

    def _is_zone_whipsaw_locked(self, idx: str, spot: float) -> bool:
        """Blocks re-entry for 45 mins if 2 consecutive SL/Reversal exits occurred within ±0.15% of current spot."""
        now_ts = time.time()
        hist = self.zone_whipsaw_history.get(idx) or []
        valid = [x for x in hist if (now_ts - float(x[0])) <= 2700]
        self.zone_whipsaw_history[idx] = valid
        if len(valid) < 2:
            return False
        tol = max(spot * 0.0015, 25.0)
        nearby_losses = [x for x in valid[-3:] if abs(float(x[1]) - spot) <= tol]
        return len(nearby_losses) >= 2

    def _compute_pure_spot_levels(
        self,
        side: str,
        spot: float,
        sup_strike: int,
        res_strike: int,
        atr_1m: float,
        bar_5m: dict,
        custom_anchor: float = None,
    ) -> dict:
        """
        100% Pure Spot SL (capped at 0.16% spot), 1:1R C2C Lock, and realistic 1:2R-3R Target.
        Zero option premium or Delta calculation.
        """
        atr_5m = max(atr_1m * 2.2, spot * 0.0012)
        max_allowed_risk = max(spot * self.max_spot_risk_pct, 0.8 * atr_5m)

        if side == "CE":
            base_anchor = custom_anchor if custom_anchor is not None else min(float(sup_strike), float(bar_5m.get("low", spot)))
            raw_sl = round(base_anchor - (0.30 * atr_5m), 2)
            raw_risk = max(spot - raw_sl, 0.75 * atr_5m)
            spot_risk = min(raw_risk, max_allowed_risk)
            spot_sl = round(spot - spot_risk, 2)

            min_tgt = spot + (2.0 * spot_risk)
            max_tgt = spot + (3.0 * spot_risk)
            raw_tgt = float(res_strike) if res_strike > min_tgt else min_tgt
            spot_tgt = round(min(max(raw_tgt, min_tgt), max_tgt), 2)
            spot_reward = round(spot_tgt - spot, 2)
            spot_1r_arm = round(spot + spot_risk, 2)
            spot_c2c_lock = round(spot + (0.15 * spot_risk), 2)
        else:
            base_anchor = custom_anchor if custom_anchor is not None else max(float(res_strike), float(bar_5m.get("high", spot)))
            raw_sl = round(base_anchor + (0.30 * atr_5m), 2)
            raw_risk = max(raw_sl - spot, 0.75 * atr_5m)
            spot_risk = min(raw_risk, max_allowed_risk)
            spot_sl = round(spot + spot_risk, 2)

            min_tgt = spot - (2.0 * spot_risk)
            max_tgt = spot - (3.0 * spot_risk)
            raw_tgt = float(sup_strike) if sup_strike < min_tgt else min_tgt
            spot_tgt = round(max(min(raw_tgt, min_tgt), max_tgt), 2)
            spot_reward = round(spot - spot_tgt, 2)
            spot_1r_arm = round(spot - spot_risk, 2)
            spot_c2c_lock = round(spot - (0.15 * spot_risk), 2)

        return {
            "spot_sl": spot_sl,
            "spot_tgt": spot_tgt,
            "spot_risk": round(spot_risk, 2),
            "spot_reward": round(spot_reward, 2),
            "spot_1r_arm": spot_1r_arm,
            "spot_c2c_lock": spot_c2c_lock,
            "rr_ratio": round(spot_reward / max(spot_risk, 1.0), 1),
        }

    def _update_pullback_retest_state(
        self,
        idx: str,
        spot: float,
        vwap: float,
        zone_pts: float,
        sup_strike: int,
        res_strike: int,
        cum_slope_bull: bool,
        cum_slope_bear: bool,
        bar_5m: dict,
        is_choppy_box: bool,
    ) -> dict:
        """
        3-Step Pullback & Retest Engine (Never enters on a single raw green/red candle):
          Stage 1 (ARMED): Trend aligned with VWAP + CumFlow + Wall Break/Bounce or Huge Candle.
          Stage 2 (RETEST_READY): Subsequent closed 5m candle pulls back to retest the zone/VWAP/50%-Mid
                                  with a confirmed rejection wick/close, setting exact Trigger High/Low.
          Stage 3 (FIRE_NOW): Live Spot breaks past the Retest Candle's Trigger High (CE) or Low (PE).
        """
        if not bar_5m:
            return {"action": "NONE", "label": ""}

        bar_ts = bar_5m["bar_ts"]
        o_p, h_p, l_p, c_p = bar_5m["open"], bar_5m["high"], bar_5m["low"], bar_5m["close"]
        hc = bar_5m.get("huge_candle")
        st = self.retest_setup.get(idx)

        # Check live tick breakout on an already-confirmed RETEST_READY setup
        if st is not None and st.get("stage") == "RETEST_READY":
            if st["side"] == "CE":
                if spot <= st["retest_anchor"] - (0.5 * zone_pts) or spot < vwap:
                    self.retest_setup.pop(idx, None)
                    st = None
                elif spot >= st["trigger_px"]:
                    fired = dict(st)
                    self.retest_setup.pop(idx, None)
                    return {"action": "FIRE_NOW", **fired}
            elif st["side"] == "PE":
                if spot >= st["retest_anchor"] + (0.5 * zone_pts) or spot > vwap:
                    self.retest_setup.pop(idx, None)
                    st = None
                elif spot <= st["trigger_px"]:
                    fired = dict(st)
                    self.retest_setup.pop(idx, None)
                    return {"action": "FIRE_NOW", **fired}

        # Evaluate state transitions only once per newly closed 5m candle
        if st is not None and st.get("last_bar_ts") == bar_ts:
            return {
                "action": "WAIT",
                "label": f"{'🎯TRIG' if st['stage']=='RETEST_READY' else '⏳RETEST'} {st['side']}@{int(round(st['trigger_px'] if st['stage']=='RETEST_READY' else st['zone_lvl']))}",
            }

        if st is not None:
            st["last_bar_ts"] = bar_ts
            st["bars"] = int(st.get("bars", 0)) + 1
            # Expire setup if not triggered within 5 closed 5m bars (25 mins)
            if st["bars"] > 5:
                self.retest_setup.pop(idx, None)
                st = None
            # Invalidate if spot loses VWAP alignment
            elif st["side"] == "CE" and c_p < vwap:
                self.retest_setup.pop(idx, None)
                st = None
            elif st["side"] == "PE" and c_p > vwap:
                self.retest_setup.pop(idx, None)
                st = None

        # Transition ARMED -> RETEST_READY when a closed 5m candle pulls back to zone & rejects
        if st is not None and st.get("stage") == "ARMED" and st.get("arm_ts") != bar_ts:
            z_lvl = float(st["zone_lvl"])
            if st["side"] == "CE":
                # Pullback candle dipped near Support / VWAP / 50% Midpoint and closed above it
                pulled_back = (l_p <= z_lvl + (0.8 * zone_pts)) and (c_p >= z_lvl - (0.3 * zone_pts))
                rejected_up = (bar_5m["lower_wick_ratio"] >= 0.35) or (c_p > o_p and l_p < o_p)
                if pulled_back and rejected_up and c_p > vwap and cum_slope_bull:
                    st["stage"] = "RETEST_READY"
                    st["trigger_px"] = round(h_p + (0.15 * zone_pts), 2)
                    st["retest_anchor"] = round(min(l_p, z_lvl), 2)
            elif st["side"] == "PE":
                # Pullback candle bounced up near broken Support / Resistance / VWAP / 50% Midpoint and rejected down
                pulled_back = (h_p >= z_lvl - (0.8 * zone_pts)) and (c_p <= z_lvl + (0.3 * zone_pts))
                rejected_down = (bar_5m["upper_wick_ratio"] >= 0.35) or (c_p < o_p and h_p > o_p)
                if pulled_back and rejected_down and c_p < vwap and cum_slope_bear:
                    st["stage"] = "RETEST_READY"
                    st["trigger_px"] = round(l_p - (0.15 * zone_pts), 2)
                    st["retest_anchor"] = round(max(h_p, z_lvl), 2)

        # Look for fresh ARM setup only when no active RETEST_READY setup is waiting
        if st is None:
            # 1. Huge Impulse Candle ARM (waits for subsequent 50% midpoint pullback retest)
            if hc is not None and hc.get("bar_ts") == bar_ts:
                if hc["dir"] == "BULL" and c_p > vwap and cum_slope_bull:
                    st = {
                        "stage": "ARMED", "side": "CE", "setup_tag": f"HUGE_50_RETEST@{int(round(hc['mid']))}",
                        "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": float(hc["mid"]),
                        "trigger_px": float(hc["high"]), "retest_anchor": float(hc["mid"]), "bars": 0,
                    }
                    self.retest_setup[idx] = st
                elif hc["dir"] == "BEAR" and c_p < vwap and cum_slope_bear:
                    st = {
                        "stage": "ARMED", "side": "PE", "setup_tag": f"HUGE_50_RETEST@{int(round(hc['mid']))}",
                        "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": float(hc["mid"]),
                        "trigger_px": float(hc["low"]), "retest_anchor": float(hc["mid"]), "bars": 0,
                    }
                    self.retest_setup[idx] = st

            # 2. Trend-Aligned OI Wall / VWAP Impulse ARM (requires non-choppy 5m range)
            if st is None and not is_choppy_box:
                # Bullish ARM (strictly Spot > VWAP): bounce off OI Support or breakout above Resistance/VWAP
                if c_p > vwap and cum_slope_bull and bar_5m["is_bull_bar"]:
                    if abs(l_p - sup_strike) <= (1.5 * zone_pts) or (o_p <= vwap and c_p > vwap + (0.4 * zone_pts)):
                        ref_lvl = float(sup_strike) if abs(l_p - sup_strike) <= (1.5 * zone_pts) else round(vwap, 2)
                        st = {
                            "stage": "ARMED", "side": "CE", "setup_tag": f"RETEST_CE@{int(round(ref_lvl))}",
                            "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": ref_lvl,
                            "trigger_px": round(h_p, 2), "retest_anchor": round(l_p, 2), "bars": 0,
                        }
                        self.retest_setup[idx] = st

                # Bearish ARM (strictly Spot < VWAP): rejection from OI Resistance OR clean Support Breakdown
                elif c_p < vwap and cum_slope_bear and bar_5m["is_bear_bar"]:
                    if abs(h_p - res_strike) <= (1.5 * zone_pts):
                        st = {
                            "stage": "ARMED", "side": "PE", "setup_tag": f"RES_RETEST@{res_strike}",
                            "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": float(res_strike),
                            "trigger_px": round(l_p, 2), "retest_anchor": round(h_p, 2), "bars": 0,
                        }
                        self.retest_setup[idx] = st
                    elif (o_p >= sup_strike - (0.3 * zone_pts) and c_p < sup_strike - (0.4 * zone_pts)) or (o_p >= vwap and c_p < vwap - (0.4 * zone_pts)):
                        ref_lvl = float(sup_strike) if o_p >= sup_strike - (0.3 * zone_pts) else round(vwap, 2)
                        st = {
                            "stage": "ARMED", "side": "PE", "setup_tag": f"BRK_RETEST@{int(round(ref_lvl))}",
                            "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": ref_lvl,
                            "trigger_px": round(l_p, 2), "retest_anchor": round(h_p, 2), "bars": 0,
                        }
                        self.retest_setup[idx] = st

        if st is not None:
            return {
                "action": "WAIT",
                "label": f"{'🎯TRIG' if st['stage']=='RETEST_READY' else '⏳RETEST'} {st['side']}@{int(round(st['trigger_px'] if st['stage']=='RETEST_READY' else st['zone_lvl']))}",
            }
        return {"action": "NONE", "label": ""}

    def evaluate_and_track(
        self,
        idx: str,
        spot: float,
        vwap: float,
        atr_1m: float,
        vol_ratio: float,
        df_1m: pd.DataFrame,
        chain: list,
        lot_size: int,
        step: int,
        apex_score: int,
        now_ist: datetime,
    ) -> dict:
        try:
            if spot <= 0:
                return {}

            today_s = now_ist.strftime("%Y-%m-%d")
            if self.active_date.get(idx) != today_s:
                self.active_date[idx] = today_s
                self.cum_flow[idx] = 0.0
                self.cum_flow_ema_fast[idx] = 0.0
                self.cum_flow_ema_slow[idx] = 0.0
                self.day_open_spot[idx] = spot
                self.day_high_spot[idx] = spot
                self.day_low_spot[idx] = spot
                self.huge_candle_state.pop(idx, None)
                self.retest_setup.pop(idx, None)
            else:
                self.day_high_spot[idx] = max(self.day_high_spot.get(idx, spot), spot)
                self.day_low_spot[idx] = min(self.day_low_spot.get(idx, spot), spot)

            day_range_used = round(self.day_high_spot[idx] - self.day_low_spot[idx], 1)
            est_daily_adr = max(round(atr_1m * 16.0, 1), round(spot * 0.0065, 1))
            adr_left = max(0.0, round(est_daily_adr - day_range_used, 1))

            cm = self._extract_chain_metrics(spot, chain, step)
            pcr_now = cm["pcr"]
            prev_p = self.prev_pcr.get(idx, pcr_now)
            pcr_delta = round(pcr_now - prev_p, 4)
            self.prev_pcr[idx] = pcr_now

            ce_wall_chg = cm["res_ce_oi"] - self.prev_ce_wall_oi.get(idx, cm["res_ce_oi"])
            pe_wall_chg = cm["sup_pe_oi"] - self.prev_pe_wall_oi.get(idx, cm["sup_pe_oi"])
            self.prev_ce_wall_oi[idx] = cm["res_ce_oi"]
            self.prev_pe_wall_oi[idx] = cm["sup_pe_oi"]

            # 1. ACCUMULATE DAY-LONG CUMULATIVE FLOW (Accurate OI Wall Writing Logic)
            last_sp = self.prev_spot.get(idx, spot)
            tick_dir = 1 if spot > last_sp else (-1 if spot < last_sp else 0)
            self.prev_spot[idx] = spot

            # Note: New Call writing (ce_wall_chg > 0) & Put unwinding (pe_wall_chg < 0) are bearish
            tick_delta = (
                (tick_dir * max(vol_ratio, 0.5))
                + (pcr_delta * 30.0)
                + (-1.5 if ce_wall_chg > 0 else (0.5 if ce_wall_chg < 0 and spot > vwap else 0.0))
                + (1.5 if pe_wall_chg > 0 else (-1.5 if pe_wall_chg < 0 else 0.0))
            )
            new_cum = round(self.cum_flow.get(idx, 0.0) + tick_delta, 2)
            self.cum_flow[idx] = new_cum

            fast_prev = self.cum_flow_ema_fast.get(idx, new_cum)
            slow_prev = self.cum_flow_ema_slow.get(idx, new_cum)
            fast_ema = round((0.20 * new_cum) + (0.80 * fast_prev), 2)
            slow_ema = round((0.05 * new_cum) + (0.95 * slow_prev), 2)
            self.cum_flow_ema_fast[idx] = fast_ema
            self.cum_flow_ema_slow[idx] = slow_ema

            cum_slope_bull = (fast_ema > slow_ema + 1.0) and (pcr_delta >= -0.002)
            cum_slope_bear = (fast_ema < slow_ema - 1.0) and (pcr_delta <= 0.002)

            sup_strike = cm["sup_strike"]
            res_strike = cm["res_strike"]
            zone_pts = max(spot * self.zone_proximity_pct, 0.15 * step)

            near_support = abs(spot - sup_strike) <= zone_pts
            near_resistance = abs(res_strike - spot) <= zone_pts

            is_hollow_spike = (abs(spot - vwap) / max(vwap, 1.0) > 0.0035) and (vol_ratio < 1.0)
            bar_5m = self._get_5m_candle_context(idx, df_1m, spot, atr_1m)
            is_choppy_box = bool(bar_5m.get("is_choppy_box", False))
            is_whipsaw_locked = self._is_zone_whipsaw_locked(idx, spot)

            retest_sig = self._update_pullback_retest_state(
                idx=idx, spot=spot, vwap=vwap, zone_pts=zone_pts,
                sup_strike=sup_strike, res_strike=res_strike,
                cum_slope_bull=cum_slope_bull, cum_slope_bear=cum_slope_bear,
                bar_5m=bar_5m, is_choppy_box=is_choppy_box,
            )

            if spot > vwap and cum_slope_bull:
                quadrant = "ACCUM_BULL"
            elif spot < vwap and cum_slope_bear:
                quadrant = "DIST_BEAR"
            else:
                quadrant = "PULLBACK_SCAN"

            bitmask_hex = "0x00"
            if HAS_BITMASK:
                try:
                    bm_val = (
                        (1 if spot > vwap else 0)
                        | ((1 if spot < vwap else 0) << 1)
                        | ((1 if cum_slope_bull else 0) << 2)
                        | ((1 if cum_slope_bear else 0) << 3)
                        | ((1 if retest_sig["action"] in ("WAIT", "FIRE_NOW") else 0) << 4)
                        | ((1 if (is_choppy_box or is_whipsaw_locked) else 0) << 5)
                    )
                    bitmask_hex = hex(bm_val)
                except Exception:
                    pass

            self._manage_shadow_position(
                idx=idx, spot=spot, vwap=vwap, atr_1m=atr_1m, chain=chain, cm=cm, lot_size=lot_size,
                near_support=near_support, near_resistance=near_resistance,
                cum_slope_bull=cum_slope_bull, cum_slope_bear=cum_slope_bear,
                ce_wall_chg=ce_wall_chg, pe_wall_chg=pe_wall_chg, pcr_delta=pcr_delta,
                is_hollow_spike=is_hollow_spike, is_whipsaw_locked=is_whipsaw_locked,
                bar_5m=bar_5m, retest_sig=retest_sig,
                adr_left=adr_left, cum_flow_val=new_cum, bitmask_hex=bitmask_hex,
                apex_score=apex_score, now_ist=now_ist,
            )

            if is_hollow_spike:
                verdict_lbl = "⚠️ TRAP_SPIKE"
            elif is_whipsaw_locked:
                verdict_lbl = "🔒 WHIPSAW_LOCK"
            elif retest_sig.get("label"):
                verdict_lbl = retest_sig["label"]
            elif is_choppy_box:
                verdict_lbl = "📦 CHOP_BOX"
            else:
                trend_tag = ">VWAP↑" if spot > vwap else "<VWAP↓"
                verdict_lbl = f"⚪ SCAN ({trend_tag} | Flow {new_cum:+.0f})"

            intel_summary = {
                "idx": idx,
                "spot": int(round(spot)),
                "verdict": verdict_lbl,
                "quadrant": quadrant,
                "sup": sup_strike,
                "res": res_strike,
                "adr_left": int(round(adr_left)),
                "pcr": round(pcr_now, 2),
                "cum_flow": new_cum,
                "bitmask": bitmask_hex,
            }
            self.latest_intel[idx] = intel_summary

            if (time.time() - self.last_dash_render_ts) >= 15.0:
                self.last_dash_render_ts = time.time()
                self.render_shadow_dashboard(now_ist.strftime("%H:%M"))

            return intel_summary
        except Exception as e:
            log.warning(f"[SHADOW INTEL] Non-blocking error ({idx}): {e}")
            return {}

    def _find_option_ltp_in_chain(self, chain: list, inst_key: str) -> float:
        for row in chain:
            for fld in ("call_options", "put_options"):
                opt = row.get(fld) or {}
                if opt.get("instrument_key") == inst_key:
                    return float((opt.get("market_data") or {}).get("ltp") or 0.0)
        return 0.0

    def _manage_shadow_position(
        self,
        idx: str,
        spot: float,
        vwap: float,
        atr_1m: float,
        chain: list,
        cm: dict,
        lot_size: int,
        near_support: bool,
        near_resistance: bool,
        cum_slope_bull: bool,
        cum_slope_bear: bool,
        ce_wall_chg: float,
        pe_wall_chg: float,
        pcr_delta: float,
        is_hollow_spike: bool,
        is_whipsaw_locked: bool,
        bar_5m: dict,
        retest_sig: dict,
        adr_left: float,
        cum_flow_val: float,
        bitmask_hex: str,
        apex_score: int,
        now_ist: datetime,
    ):
        hhmm = now_ist.strftime("%H:%M")
        with self.lock:
            spos = self.shadow_positions.get(idx)

        # 1. MONITOR EXISTING SHADOW POSITION (100% SPOT-BASED SL, 1:1R C2C & TARGET)
        if spos is not None:
            curr_ltp = self._find_option_ltp_in_chain(chain, spos["instrument_key"])
            if curr_ltp <= 0:
                curr_ltp = float(spos["last_ltp"])
            spos["last_ltp"] = curr_ltp
            spos["last_spot"] = spot
            spos["peak_ltp"] = max(spos["peak_ltp"], curr_ltp)

            entry_px = float(spos["entry_ltp"])
            spot_sl = float(spos["spot_sl"])
            spot_tgt = float(spos["spot_tgt"])
            spot_1r_arm = float(spos["spot_1r_arm"])
            spot_c2c_lock = float(spos["spot_c2c_lock"])
            is_ce = spos["side"] == "CE"

            if is_ce:
                spos["peak_spot"] = max(float(spos.get("peak_spot", spot)), spot)
                if spos["peak_spot"] >= spot_1r_arm and not spos.get("c2c_armed"):
                    spos["c2c_armed"] = True
                    spos["spot_sl"] = spot_c2c_lock
                    spot_sl = spot_c2c_lock
            else:
                spos["peak_spot"] = min(float(spos.get("peak_spot", spot)), spot)
                if spos["peak_spot"] <= spot_1r_arm and not spos.get("c2c_armed"):
                    spos["c2c_armed"] = True
                    spos["spot_sl"] = spot_c2c_lock
                    spot_sl = spot_c2c_lock

            try:
                ent_dt = datetime.strptime(
                    f"{now_ist.strftime('%Y-%m-%d')} {spos['entry_time']}", "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=IST)
                held_sec = (now_ist - ent_dt).total_seconds()
            except Exception:
                held_sec = 999.0

            oi_bear_shift = (pe_wall_chg < 0) or (ce_wall_chg > 0) or (pcr_delta < 0)
            oi_bull_shift = (ce_wall_chg < 0) or (pe_wall_chg > 0) or (pcr_delta > 0)

            bar_low = float(bar_5m.get("low", 0.0))
            bar_high = float(bar_5m.get("high", 0.0))

            anytime_ce_rev = (
                is_ce
                and held_sec >= 300
                and cum_slope_bear
                and oi_bear_shift
                and bar_5m.get("is_bear_bar", False)
                and (bar_low > 0 and spot < bar_low)
            )
            anytime_pe_rev = (
                (not is_ce)
                and held_sec >= 300
                and cum_slope_bull
                and oi_bull_shift
                and bar_5m.get("is_bull_bar", False)
                and (bar_high > 0 and spot > bar_high)
            )

            exit_reason = None
            if hhmm >= "15:15":
                exit_reason = "SHADOW_EOD_1515"
            elif (is_ce and spot <= spot_sl) or (not is_ce and spot >= spot_sl):
                exit_reason = "SPOT_1R_C2C_SL" if spos.get("c2c_armed") else "SPOT_SL_HIT"
            elif (is_ce and spot >= spot_tgt) or (not is_ce and spot <= spot_tgt):
                exit_reason = "SPOT_WALL_TGT_HIT"
            elif anytime_ce_rev or anytime_pe_rev:
                exit_reason = "ANYTIME_OI_FLOW_REV"
            elif is_ce and near_resistance and cum_slope_bear:
                exit_reason = "REACHED_RES_SELLING_START"
            elif not is_ce and near_support and cum_slope_bull:
                exit_reason = "REACHED_SUP_BUYING_START"

            if exit_reason:
                with self.lock:
                    self.shadow_positions.pop(idx, None)
                self.last_shadow_exit_ts[idx] = time.time()
                qty = int(spos["qty"])
                gross = round((curr_ltp - entry_px) * qty, 2)
                ch = self._estimate_opt_charges(entry_px, curr_ltp, qty)
                net = round(gross - ch, 2)
                self.shadow_day_pnl = round(self.shadow_day_pnl + net, 2)
                self.shadow_peak_pnl = max(self.shadow_peak_pnl, self.shadow_day_pnl)
                self.shadow_counter += 1
                t_no = int(spos.get("shadow_no") or self.shadow_counter)

                if net < 0 and exit_reason in ("SPOT_SL_HIT", "ANYTIME_OI_FLOW_REV"):
                    self.zone_whipsaw_history.setdefault(idx, []).append(
                        (time.time(), float(spos["spot_entry"]), exit_reason)
                    )

                row = {
                    "shadow_no": t_no,
                    "date": now_ist.strftime("%Y-%m-%d"),
                    "entry_time": spos["entry_time"],
                    "exit_time": now_ist.strftime("%H:%M:%S"),
                    "symbol": idx,
                    "strike": f"{spos['strike']} {spos['side']}",
                    "side": spos["side"],
                    "qty": qty,
                    "entry_ltp": entry_px,
                    "exit_ltp": curr_ltp,
                    "peak_ltp": spos["peak_ltp"],
                    "spot_sl": spot_sl,
                    "spot_tgt": spot_tgt,
                    "spot_entry": spos["spot_entry"],
                    "spot_exit": spot,
                    "support_oi": cm["sup_strike"],
                    "resistance_oi": cm["res_strike"],
                    "atr_left": adr_left,
                    "cum_flow": cum_flow_val,
                    "bitmask_hex": bitmask_hex,
                    "exit_reason": exit_reason,
                    "gross_pnl": gross,
                    "charges": ch,
                    "net_pnl": net,
                    "cum_shadow_pnl": self.shadow_day_pnl,
                }
                self.shadow_closed.append(row)
                self._record_shadow_trade(row)
                self._save_persistent_shadow_state()

                icon = "✅" if net >= 0 else "❌"
                self._send_telegram_alert(
                    f"\n{icon} <b>[APEX 16 SHADOW EXIT #{t_no}] {idx} {spos['strike']} {spos['side']}</b>\n"
                    f"📊 <b>ATM Opt:</b> ₹{entry_px:.2f} ({spos['entry_time'][:5]}) → ₹{curr_ltp:.2f} ({hhmm}) | <b>Spot:</b> <code>{int(round(spos['spot_entry']))}→{int(round(spot))}</code>\n"
                    f"💰 <b>Net Shadow P&amp;L:</b> <b>₹{net:+,.2f}</b> | <i>{exit_reason}</i> | <b>Day Shadow:</b> <b>₹{self.shadow_day_pnl:+,.2f}</b>"
                )
                self.render_shadow_dashboard(hhmm)
            return

        # 2. NEW SHADOW ENTRY: FIRES ONLY AFTER COMPLETED 3-STEP PULLBACK & RETEST BREAKOUT
        if not ("09:20" <= hhmm <= "14:55") or is_hollow_spike or is_whipsaw_locked:
            return
        if (time.time() - self.last_shadow_exit_ts.get(idx, 0.0)) < 600:
            return
        if retest_sig.get("action") != "FIRE_NOW":
            return

        side = retest_sig["side"]
        # Strict VWAP Trend Alignment Guard
        if side == "CE" and not (spot > vwap and cum_slope_bull):
            return
        if side == "PE" and not (spot < vwap and cum_slope_bear):
            return

        chosen_opt = cm.get("atm_ce") if side == "CE" else cm.get("atm_pe")
        zone_tag = retest_sig.get("setup_tag", "RETEST")
        custom_anchor = float(retest_sig.get("retest_anchor", spot))

        if chosen_opt and chosen_opt["ltp"] >= 20.0:
            entry_ltp = round(float(chosen_opt["ltp"]), 2)
            lv = self._compute_pure_spot_levels(
                side=side,
                spot=spot,
                sup_strike=cm["sup_strike"],
                res_strike=cm["res_strike"],
                atr_1m=atr_1m,
                bar_5m=bar_5m,
                custom_anchor=custom_anchor,
            )

            with self.lock:
                next_no = self.shadow_counter + len(self.shadow_positions) + 1
                self.shadow_positions[idx] = {
                    "shadow_no": next_no,
                    "symbol": idx,
                    "side": side,
                    "strike": chosen_opt["strike"],
                    "instrument_key": chosen_opt["instrument_key"],
                    "qty": int(lot_size),
                    "entry_ltp": entry_ltp,
                    "last_ltp": entry_ltp,
                    "peak_ltp": entry_ltp,
                    "spot_sl": lv["spot_sl"],
                    "spot_tgt": lv["spot_tgt"],
                    "spot_1r_arm": lv["spot_1r_arm"],
                    "spot_c2c_lock": lv["spot_c2c_lock"],
                    "c2c_armed": False,
                    "spot_entry": spot,
                    "last_spot": spot,
                    "peak_spot": spot,
                    "zone_tag": zone_tag,
                    "cum_flow_entry": cum_flow_val,
                    "apex_score": apex_score,
                    "entry_time": now_ist.strftime("%H:%M:%S"),
                }
            self._save_persistent_shadow_state()

            self._send_telegram_alert(
                f"\n🧠 <b>[APEX 16 SHADOW ENTRY #{next_no}] {idx} {chosen_opt['strike']} {side} (ATM)</b>\n"
                f"📌 <b>Trigger:</b> <code>{zone_tag}</code> | <b>CumFlow:</b> <code>{cum_flow_val:+.0f}</code> | <b>Apex:</b> <code>{apex_score}</code> | <b>Mask:</b> <code>{bitmask_hex}</code>\n"
                f"📊 <b>ATM Option:</b> <b>₹{entry_ltp:.2f}</b> (<code>1 Lot = {lot_size}</code>) | <b>Spot Entry:</b> <code>{spot:.2f}</code>\n"
                f"🛑 <b>Spot SL:</b> <code>{lv['spot_sl']:.2f}</code> (<code>-{lv['spot_risk']:.1f} pt</code>) | 🎯 <b>Spot Tgt (1:{lv['rr_ratio']}R):</b> <code>{lv['spot_tgt']:.2f}</code> (<code>+{lv['spot_reward']:.1f} pt</code>)\n"
                f"🛡️ <b>Spot 1:1R C2C Lock:</b> Arms at Spot <code>{lv['spot_1r_arm']:.2f}</code> → Locks <code>{lv['spot_c2c_lock']:.2f}</code>"
            )
            self.render_shadow_dashboard(hhmm)

    def render_shadow_dashboard(self, hhmm: str):
        """Dedicated 2nd Pinned Telegram Dashboard for APEX 16 / Shadow Intel Lab."""
        if not self.latest_intel:
            return
        with self.dash_lock:
            self.dash_pulse = not self.dash_pulse
            dot = "🟣" if self.dash_pulse else "⚪"

            with self.lock:
                open_snap = sorted(self.shadow_positions.values(), key=lambda x: int(x.get("shadow_no", 0)))
                closed_snap = list(self.shadow_closed)

            live_mtm = 0.0
            for p in open_snap:
                live_mtm += ((float(p["last_ltp"]) - float(p["entry_ltp"])) * int(p["qty"])) - 65.0
            live_mtm = round(live_mtm, 2)
            tot_shadow = round(self.shadow_day_pnl + live_mtm, 2)
            self.shadow_peak_pnl = max(self.shadow_peak_pnl, tot_shadow)

            wins = sum(1 for x in closed_snap if float(x.get("net_pnl") or 0.0) > 0)
            losses = len(closed_snap) - wins
            wr = int(round((wins / len(closed_snap)) * 100.0)) if closed_snap else 0
            pnl_icon = "🟢" if tot_shadow >= 0 else "🔴"

            lines = [
                f"{dot} <b>APEX 16 • SHADOW INTEL LAB (2ND PIN)</b>  |  <code>{hhmm} IST</code>",
                f"────────────────────────────",
                f"💼 <b>Shadow Net P&amp;L:</b> {pnl_icon} <b>₹{tot_shadow:+,.2f}</b> (Peak: <code>₹{self.shadow_peak_pnl:+,.2f}</code>)",
                f"• Realized: <b>₹{self.shadow_day_pnl:+,.2f}</b> | Live MTM: <b>₹{live_mtm:+,.2f}</b>",
                f"• Trades: <b>{len(closed_snap)}</b> ({wins}W / {losses}L) | Win Rate: <b>{wr}%</b>",
            ]

            if open_snap:
                lines.extend(["", f"🔥 <b>OPEN SHADOW POSITIONS ({len(open_snap)})</b>"])
                for p in open_snap:
                    ep = float(p["entry_ltp"])
                    lp = float(p["last_ltp"])
                    pk = float(p["peak_ltp"])
                    qty = int(p["qty"])
                    mtm = round(((lp - ep) * qty) - 65.0, 2)
                    p_ic = "🟢" if mtm >= 0 else "🔴"
                    c2c_tag = " | 🛡️<code>SPOT-C2C</code>" if p.get("c2c_armed") else ""
                    lines.extend([
                        f"• <b>#{p.get('shadow_no', '?')} {p['symbol']}</b> <code>{p['strike']} {p['side']}</code> (<code>{qty} Qty</code> | {p.get('zone_tag', '')}){c2c_tag}",
                        f"  ATM Opt: <b>₹{ep:.2f}</b> ({p['entry_time'][:5]}) → LTP: <b>₹{lp:.2f}</b> | Peak: <b>₹{pk:.2f}</b> | MTM: {p_ic} <b>₹{mtm:+,.2f}</b>",
                        f"  Spot In/Now: <code>{p['spot_entry']:.1f}/{p['last_spot']:.1f}</code> | Spot SL: <code>{p['spot_sl']:.1f}</code> | Spot Tgt: <code>{p['spot_tgt']:.1f}</code>",
                    ])

            lines.extend(["", f"📒 <b>TODAY'S CLOSED SHADOW TRADES</b>"])
            if closed_snap:
                for t in closed_snap[-10:]:
                    net_v = float(t.get("net_pnl") or 0.0)
                    ic = "✅" if net_v >= 0 else "❌"
                    lines.extend([
                        f"• <b>#{t.get('shadow_no')} {t.get('symbol')}</b> <code>{t.get('strike')}</code> {ic} <b>₹{net_v:+,.2f}</b> ({str(t.get('entry_time'))[:5]}→{str(t.get('exit_time'))[:5]})",
                        f"  In: ₹{float(t.get('entry_ltp', 0)):.2f} → Exit: ₹{float(t.get('exit_ltp', 0)):.2f} | Peak: ₹{float(t.get('peak_ltp', 0)):.2f} | <i>{t.get('exit_reason')}</i>",
                    ])
            else:
                lines.append("<i>No closed shadow trades yet today.</i>")

            lines.extend(["", f"📡 <b>INDEX OI WALLS &amp; PULLBACK RETEST RADAR</b>"])
            active_radars = [
                self.latest_intel[i]
                for i in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
                if i in self.latest_intel
            ]
            ranked_radars = pancake_sort(
                active_radars, key=lambda it: abs(float(it.get("cum_flow", 0.0))), reverse=True
            )
            for it in ranked_radars:
                lines.append(
                    f"• <b>{it['idx']}:</b> <code>{it.get('spot', '-')}</code> | {it['verdict']} | Sup:<code>{it['sup']}</code> Res:<code>{it['res']}</code> | ADR:<code>{it['adr_left']}</code>"
                )

            self._upsert_shadow_dashboard("\n".join(lines))

    def get_telegram_dashboard_lines(self) -> list:
        """Compact 2-line summary if ever requested."""
        if not self.latest_intel:
            return []
        with self.lock:
            open_snap = list(self.shadow_positions.values())
        live_shadow_mtm = sum(((float(p["last_ltp"]) - float(p["entry_ltp"])) * int(p["qty"])) - 65.0 for p in open_snap)
        tot_shadow = round(self.shadow_day_pnl + live_shadow_mtm, 2)
        wins = sum(1 for x in self.shadow_closed if float(x.get("net_pnl") or 0.0) > 0)
        tot_t = len(self.shadow_closed)
        wr = int(round((wins / tot_t) * 100.0)) if tot_t > 0 else 0
        icon = "🟢" if tot_shadow >= 0 else "🔴"

        return [
            "",
            f"🧠 <b>APEX 16 • SHADOW INTEL LAB (SEE 2ND PINNED MSG)</b>",
            f"• Shadow Net P&amp;L: {icon} <b>₹{tot_shadow:+,.2f}</b> (Peak: <code>₹{self.shadow_peak_pnl:+,.2f}</code> | {tot_t}T | {wr}% Win | Open: {len(open_snap)})",
        ]
