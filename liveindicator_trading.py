# ==============================================================================
# LIVE INDICATOR TRADING & SHADOW VIRTUAL P&L ENGINE (APEX 16 • SUP/RES + CUM FLOW)
# Logic: Day Cumulative Flow + OI Support/Resistance Location + 5m Candle Confirm
# Risk Engine: Dynamic Structural Spot SL/Target + Anytime OI/Flow Reversal Exit
# Sorting: Prefix-Reversal Pancake Sort for Strike Candidates & Radar Momentum Ranking
# Features: Dedicated 2nd Pinned Telegram Dashboard + Entry/Exit Alerts + Handover Persistence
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
    Time complexity: O(n^2), well-suited for small option-candidate and index radar lists.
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
    "qty", "entry_ltp", "exit_ltp", "peak_ltp", "sl_ltp", "tgt_ltp",
    "spot_entry", "spot_exit", "support_oi", "resistance_oi", "atr_left",
    "cum_flow", "bitmask_hex", "exit_reason", "gross_pnl", "charges", "net_pnl", "cum_shadow_pnl"
]


class LiveIndicatorTradingEngine:
    """
    Read-Only Institutional Microstructure & Shadow P&L Engine (APEX 16):
      1. Accumulates Day-Long Cumulative Flow (Price Tick * Vol + Delta-PCR + OI Wall Shifts)
         from 09:15 IST onwards (resets daily, persisted across session handovers).
      2. Enters CE ONLY when Spot is at/near OI Support Wall AND Cumulative Flow turns Bullish
         with a 5m Bullish Candle Close.
      3. Enters PE ONLY when Spot is at/near OI Resistance Wall AND Cumulative Flow turns Bearish
         with a 5m Bearish Candle Close.
      4. Uses Structural Spot SL/Target (OI Walls + ATR * Delta) and exits immediately at any stage
         via ANYTIME_OI_FLOW_REV whenever Cumulative Flow, OI Wall/PCR, and 5m Candle reverse together.
    """

    def __init__(self, zone_proximity_pct: float = 0.0035):
        self.zone_proximity_pct = zone_proximity_pct  # 0.35% zone around OI Support / Resistance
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

        # Latest live summary per symbol for 2nd Pinned Telegram Dashboard
        self.latest_intel = {}

        # Shadow virtual positions & closed shadow trades
        self.shadow_positions = {}
        self.shadow_closed = []
        self.shadow_counter = 0
        self.shadow_day_pnl = 0.0
        self.shadow_peak_pnl = 0.0
        self.last_shadow_exit_ts = {}
        self.last_shadow_bar_ts = {}

        self.shadow_dash_msg_id = self._load_shadow_dashboard_id()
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

    def _load_shadow_dashboard_id(self):
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        if os.path.isfile(SHADOW_DASHBOARD_FILE):
            try:
                with open(SHADOW_DASHBOARD_FILE, "r", encoding="utf-8") as f:
                    st = json.load(f)
                if st.get("date") == today_str and st.get("message_id"):
                    return int(st["message_id"])
            except Exception:
                pass
        return None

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
        """Identifies strongest OI Support (Max PE OI), OI Resistance (Max CE OI), PCR & ATM/1-OTM strike via Pancake Sort."""
        base_strike = int(round(spot / step) * step)
        out = {
            "pcr": 1.0,
            "sup_strike": base_strike - step,
            "res_strike": base_strike + step,
            "sup_pe_oi": 0.0,
            "res_ce_oi": 0.0,
            "best_ce": None,
            "best_pe": None,
            "avg_iv": 0.0,
        }
        if not chain:
            return out

        tot_pe_oi, tot_ce_oi = 0.0, 0.0
        max_pe_oi, max_ce_oi = -1.0, -1.0
        sup_k, res_k = out["sup_strike"], out["res_strike"]
        ivs = []
        ce_candidates, pe_candidates = [], []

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
                if strike <= spot + (0.5 * step) and pe_oi > max_pe_oi:
                    max_pe_oi = pe_oi
                    sup_k = int(strike)
                if strike >= spot - (0.5 * step) and ce_oi > max_ce_oi:
                    max_ce_oi = ce_oi
                    res_k = int(strike)

            if abs(strike - spot) <= (1.5 * step):
                ce_ltp = float(ce_mkt.get("ltp") or 0.0)
                pe_ltp = float(pe_mkt.get("ltp") or 0.0)
                ce_iv = float(ce_grk.get("iv") or 0.0)
                pe_iv = float(pe_grk.get("iv") or 0.0)
                ce_delta = abs(float(ce_grk.get("delta") or 0.5))
                pe_delta = abs(float(pe_grk.get("delta") or 0.5))
                if ce_iv > 0:
                    ivs.append(ce_iv)
                if pe_iv > 0:
                    ivs.append(pe_iv)

                if ce_ltp >= 30.0 and ce.get("instrument_key"):
                    dist_pen = abs(strike - spot) / max(step, 1)
                    eff_cost = ((ce_iv if ce_iv > 0 else 20.0) / max(ce_delta, 0.35)) + dist_pen
                    ce_candidates.append((eff_cost, {
                        "strike": int(strike), "instrument_key": ce["instrument_key"],
                        "ltp": ce_ltp, "iv": ce_iv, "delta": ce_delta
                    }))
                if pe_ltp >= 30.0 and pe.get("instrument_key"):
                    dist_pen = abs(strike - spot) / max(step, 1)
                    eff_cost = ((pe_iv if pe_iv > 0 else 20.0) / max(pe_delta, 0.35)) + dist_pen
                    pe_candidates.append((eff_cost, {
                        "strike": int(strike), "instrument_key": pe["instrument_key"],
                        "ltp": pe_ltp, "iv": pe_iv, "delta": pe_delta
                    }))

        out["pcr"] = round(tot_pe_oi / tot_ce_oi, 3) if tot_ce_oi > 0 else 1.0
        out["sup_strike"] = sup_k
        out["res_strike"] = res_k
        out["sup_pe_oi"] = max_pe_oi
        out["res_ce_oi"] = max_ce_oi
        out["avg_iv"] = round(float(np.mean(ivs)), 2) if ivs else 0.0
        if ce_candidates:
            ce_candidates = pancake_sort(ce_candidates, key=lambda x: x[0])
            out["best_ce"] = ce_candidates[0][1]
        if pe_candidates:
            pe_candidates = pancake_sort(pe_candidates, key=lambda x: x[0])
            out["best_pe"] = pe_candidates[0][1]
        return out

    def _get_latest_closed_5m_candle(self, df_1m: pd.DataFrame) -> dict:
        if df_1m is None or len(df_1m) < 6:
            return {}
        tmp = df_1m.copy().set_index("timestamp")
        df_5m = tmp.resample("5min").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna().reset_index()
        if len(df_5m) < 2:
            return {}
        bar = df_5m.iloc[-2]
        o_p, h_p, l_p, c_p = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        rng = max(h_p - l_p, 1e-6)
        lower_wick = min(o_p, c_p) - l_p
        upper_wick = h_p - max(o_p, c_p)
        return {
            "bar_ts": str(bar["timestamp"]),
            "open": o_p, "high": h_p, "low": l_p, "close": c_p,
            "is_bull_bar": (c_p > o_p) or ((lower_wick / rng) >= 0.45 and c_p >= (l_p + 0.55 * rng)),
            "is_bear_bar": (c_p < o_p) or ((upper_wick / rng) >= 0.45 and c_p <= (h_p - 0.55 * rng)),
        }

    def _compute_structural_sl_target(
        self,
        side: str,
        spot: float,
        entry_ltp: float,
        delta: float,
        sup_strike: int,
        res_strike: int,
        atr_1m: float,
        bar_5m: dict,
    ) -> dict:
        """
        Computes market-structure Spot SL & Spot Target from OI Walls + 5m Bar Swing + ATR,
        then projects them into Option Premium space using live Option Delta.
        """
        atr_5m = max(atr_1m * 2.2, spot * 0.0012)
        eff_delta = max(min(float(delta), 0.75), 0.35)

        if side == "CE":
            struct_low = min(float(sup_strike), float(bar_5m.get("low", spot)))
            spot_sl = round(struct_low - (0.35 * atr_5m), 2)
            spot_risk = max(spot - spot_sl, 0.8 * atr_5m)
            spot_sl = round(spot - spot_risk, 2)

            raw_tgt = float(res_strike) if res_strike > spot + spot_risk else (spot + 2.2 * spot_risk)
            spot_reward = max(raw_tgt - spot, 2.0 * spot_risk)
            spot_tgt = round(spot + spot_reward, 2)
        else:
            struct_high = max(float(res_strike), float(bar_5m.get("high", spot)))
            spot_sl = round(struct_high + (0.35 * atr_5m), 2)
            spot_risk = max(spot_sl - spot, 0.8 * atr_5m)
            spot_sl = round(spot + spot_risk, 2)

            raw_tgt = float(sup_strike) if sup_strike < spot - spot_risk else (spot - 2.2 * spot_risk)
            spot_reward = max(spot - raw_tgt, 2.0 * spot_risk)
            spot_tgt = round(spot - spot_reward, 2)

        opt_risk_pts = round(spot_risk * eff_delta, 2)
        opt_reward_pts = round(spot_reward * eff_delta, 2)

        sl_ltp = round(max(entry_ltp * 0.35, entry_ltp - opt_risk_pts), 2)
        actual_opt_risk = max(entry_ltp - sl_ltp, 1.0)
        tgt_ltp = round(entry_ltp + max(opt_reward_pts, 2.0 * actual_opt_risk), 2)
        c2c_arm_ltp = round(entry_ltp + (1.0 * actual_opt_risk), 2)
        c2c_lock_ltp = round(entry_ltp + (0.15 * actual_opt_risk), 2)

        return {
            "spot_sl": spot_sl,
            "spot_tgt": spot_tgt,
            "spot_risk": round(spot_risk, 2),
            "spot_reward": round(spot_reward, 2),
            "sl_ltp": sl_ltp,
            "tgt_ltp": tgt_ltp,
            "c2c_arm_ltp": c2c_arm_ltp,
            "c2c_lock_ltp": c2c_lock_ltp,
            "rr_ratio": round((tgt_ltp - entry_ltp) / actual_opt_risk, 1),
        }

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

            # 1. ACCUMULATE DAY-LONG CUMULATIVE FLOW (09:15 -> NOW)
            last_sp = self.prev_spot.get(idx, spot)
            tick_dir = 1 if spot > last_sp else (-1 if spot < last_sp else 0)
            self.prev_spot[idx] = spot

            tick_delta = (
                (tick_dir * max(vol_ratio, 0.5))
                + (pcr_delta * 30.0)
                + (1.5 if ce_wall_chg < 0 else (-0.5 if ce_wall_chg > 0 else 0.0))
                + (1.5 if pe_wall_chg > 0 else (-1.5 if pe_wall_chg < 0 else 0.0))
            )
            new_cum = round(self.cum_flow.get(idx, 0.0) + tick_delta, 2)
            self.cum_flow[idx] = new_cum

            fast_prev = self.cum_flow_ema_fast.get(idx, new_cum)
            slow_prev = self.cum_flow_ema_slow.get(idx, new_cum)
            fast_ema = round((0.18 * new_cum) + (0.82 * fast_prev), 2)
            slow_ema = round((0.04 * new_cum) + (0.96 * slow_prev), 2)
            self.cum_flow_ema_fast[idx] = fast_ema
            self.cum_flow_ema_slow[idx] = slow_ema

            cum_slope_bull = (fast_ema > slow_ema + 0.8) and (pcr_delta >= -0.002)
            cum_slope_bear = (fast_ema < slow_ema - 0.8) and (pcr_delta <= 0.002)

            # 2. CHECK LOCATION PROXIMITY TO OI SUPPORT OR OI RESISTANCE
            sup_strike = cm["sup_strike"]
            res_strike = cm["res_strike"]
            dist_to_sup_pct = abs(spot - sup_strike) / max(spot, 1.0)
            dist_to_res_pct = abs(res_strike - spot) / max(spot, 1.0)

            near_support = (dist_to_sup_pct <= self.zone_proximity_pct) or (spot <= sup_strike + (0.5 * step) and spot >= sup_strike - step)
            near_resistance = (dist_to_res_pct <= self.zone_proximity_pct) or (spot >= res_strike - (0.5 * step) and spot <= res_strike + step)

            is_hollow_spike = (abs(spot - vwap) / max(vwap, 1.0) > 0.0035) and (vol_ratio < 1.0)

            if spot > vwap and cum_slope_bull:
                quadrant = "ACCUM_BULL"
            elif spot < vwap and cum_slope_bull:
                quadrant = "SUP_ACCUM_DIV"
            elif spot < vwap and cum_slope_bear:
                quadrant = "DIST_BEAR"
            elif spot > vwap and cum_slope_bear:
                quadrant = "RES_DIST_DIV"
            else:
                quadrant = "MID_RANGE_WAIT"

            bar_5m = self._get_latest_closed_5m_candle(df_1m)

            bitmask_hex = "0x00"
            if HAS_BITMASK:
                try:
                    bm_val = (
                        (1 if near_support else 0)
                        | ((1 if near_resistance else 0) << 1)
                        | ((1 if cum_slope_bull else 0) << 2)
                        | ((1 if cum_slope_bear else 0) << 3)
                        | ((1 if is_hollow_spike else 0) << 4)
                    )
                    bitmask_hex = hex(bm_val)
                except Exception:
                    pass

            self._manage_shadow_position(
                idx=idx, spot=spot, atr_1m=atr_1m, chain=chain, cm=cm, lot_size=lot_size,
                near_support=near_support, near_resistance=near_resistance,
                cum_slope_bull=cum_slope_bull, cum_slope_bear=cum_slope_bear,
                ce_wall_chg=ce_wall_chg, pe_wall_chg=pe_wall_chg, pcr_delta=pcr_delta,
                is_hollow_spike=is_hollow_spike, bar_5m=bar_5m,
                adr_left=adr_left, cum_flow_val=new_cum, bitmask_hex=bitmask_hex,
                apex_score=apex_score, now_ist=now_ist,
            )

            if is_hollow_spike:
                verdict_lbl = "⚠️ TRAP_SPIKE"
            elif near_support and cum_slope_bull:
                verdict_lbl = f"🟢 BUY_ZONE @Sup {sup_strike}"
            elif near_resistance and cum_slope_bear:
                verdict_lbl = f"🔴 SELL_ZONE @Res {res_strike}"
            elif near_support:
                verdict_lbl = f"🟡 AT_SUP {sup_strike}"
            elif near_resistance:
                verdict_lbl = f"🟡 AT_RES {res_strike}"
            else:
                flow_dir = "↑" if cum_slope_bull else ("↓" if cum_slope_bear else "→")
                verdict_lbl = f"⚪ MID (Flow {new_cum:+.0f}{flow_dir})"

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
        bar_5m: dict,
        adr_left: float,
        cum_flow_val: float,
        bitmask_hex: str,
        apex_score: int,
        now_ist: datetime,
    ):
        hhmm = now_ist.strftime("%H:%M")
        with self.lock:
            spos = self.shadow_positions.get(idx)

        # 1. MONITOR EXISTING SHADOW POSITION
        if spos is not None:
            curr_ltp = self._find_option_ltp_in_chain(chain, spos["instrument_key"])
            if curr_ltp <= 0:
                sp_diff = (spot - spos["last_spot"]) if spos["side"] == "CE" else (spos["last_spot"] - spot)
                curr_ltp = max(1.0, round(spos["last_ltp"] + sp_diff * spos["delta"], 2))
            spos["last_ltp"] = curr_ltp
            spos["last_spot"] = spot
            spos["peak_ltp"] = max(spos["peak_ltp"], curr_ltp)

            entry_px = float(spos["entry_ltp"])
            sl_ltp = float(spos["sl_ltp"])
            tgt_ltp = float(spos["tgt_ltp"])
            spot_sl = float(spos["spot_sl"])
            spot_tgt = float(spos["spot_tgt"])
            c2c_arm_ltp = float(spos["c2c_arm_ltp"])
            c2c_lock_ltp = float(spos["c2c_lock_ltp"])
            is_ce = spos["side"] == "CE"

            # Arm structural 1:1R Cost-to-Cost Lock dynamically
            if spos["peak_ltp"] >= c2c_arm_ltp and not spos.get("c2c_armed"):
                spos["c2c_armed"] = True
                spos["sl_ltp"] = c2c_lock_ltp
                sl_ltp = c2c_lock_ltp

            # Anytime OI + Cumulative Flow + 5m Candle Reversal (after min 3-min hold)
            try:
                ent_dt = datetime.strptime(
                    f"{now_ist.strftime('%Y-%m-%d')} {spos['entry_time']}", "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=IST)
                held_sec = (now_ist - ent_dt).total_seconds()
            except Exception:
                held_sec = 999.0

            oi_bear_shift = (pe_wall_chg < 0) or (ce_wall_chg > 0) or (pcr_delta < 0)
            oi_bull_shift = (ce_wall_chg < 0) or (pe_wall_chg > 0) or (pcr_delta > 0)

            anytime_ce_rev = (
                is_ce
                and held_sec >= 180
                and cum_slope_bear
                and oi_bear_shift
                and bar_5m.get("is_bear_bar", False)
            )
            anytime_pe_rev = (
                (not is_ce)
                and held_sec >= 180
                and cum_slope_bull
                and oi_bull_shift
                and bar_5m.get("is_bull_bar", False)
            )

            exit_reason = None
            if hhmm >= "15:15":
                exit_reason = "SHADOW_EOD_1515"
            elif (is_ce and spot <= spot_sl) or (not is_ce and spot >= spot_sl):
                exit_reason = "STRUCT_SPOT_SL_HIT"
            elif curr_ltp <= sl_ltp:
                exit_reason = "STRUCT_C2C_LOCK_EXIT" if spos.get("c2c_armed") else "STRUCT_OPT_SL_HIT"
            elif (is_ce and spot >= spot_tgt) or (not is_ce and spot <= spot_tgt) or curr_ltp >= tgt_ltp:
                exit_reason = "STRUCT_WALL_TGT_HIT"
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
                    "sl_ltp": sl_ltp,
                    "tgt_ltp": tgt_ltp,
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
                    f"📊 <b>In:</b> ₹{entry_px:.2f} ({spos['entry_time'][:5]}) → <b>Exit:</b> ₹{curr_ltp:.2f} ({hhmm}) | <b>Peak:</b> ₹{spos['peak_ltp']:.2f}\n"
                    f"💰 <b>Net Shadow P&amp;L:</b> <b>₹{net:+,.2f}</b> | <i>{exit_reason}</i> | <b>Day Shadow:</b> <b>₹{self.shadow_day_pnl:+,.2f}</b>"
                )
                self.render_shadow_dashboard(hhmm)
            return

        # 2. NEW SHADOW ENTRY: STRICTLY AT SUPPORT (BULL) OR RESISTANCE (BEAR) + 5M CANDLE CONFIRMATION
        if not ("09:20" <= hhmm <= "14:55") or is_hollow_spike or not bar_5m:
            return
        if (time.time() - self.last_shadow_exit_ts.get(idx, 0.0)) < 900:
            return
        bar_ts = bar_5m.get("bar_ts", "")
        if not bar_ts or self.last_shadow_bar_ts.get(idx) == bar_ts:
            return
        self.last_shadow_bar_ts[idx] = bar_ts

        chosen_opt, side, zone_tag = None, None, ""
        if near_support and cum_slope_bull and bar_5m.get("is_bull_bar") and cm.get("best_ce"):
            chosen_opt = cm["best_ce"]
            side = "CE"
            zone_tag = f"Sup {cm['sup_strike']}"
        elif near_resistance and cum_slope_bear and bar_5m.get("is_bear_bar") and cm.get("best_pe"):
            chosen_opt = cm["best_pe"]
            side = "PE"
            zone_tag = f"Res {cm['res_strike']}"

        if chosen_opt and chosen_opt["ltp"] >= 30.0:
            entry_ltp = round(float(chosen_opt["ltp"]), 2)
            lv = self._compute_structural_sl_target(
                side=side,
                spot=spot,
                entry_ltp=entry_ltp,
                delta=chosen_opt["delta"],
                sup_strike=cm["sup_strike"],
                res_strike=cm["res_strike"],
                atr_1m=atr_1m,
                bar_5m=bar_5m,
            )
            sl_ltp = lv["sl_ltp"]
            tgt_ltp = lv["tgt_ltp"]
            est_ch = self._estimate_opt_charges(entry_ltp, entry_ltp, lot_size)
            est_risk = round(((entry_ltp - sl_ltp) * lot_size) + est_ch, 2)
            est_reward = round(((tgt_ltp - entry_ltp) * lot_size) - est_ch, 2)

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
                    "sl_ltp": sl_ltp,
                    "tgt_ltp": tgt_ltp,
                    "spot_sl": lv["spot_sl"],
                    "spot_tgt": lv["spot_tgt"],
                    "c2c_arm_ltp": lv["c2c_arm_ltp"],
                    "c2c_lock_ltp": lv["c2c_lock_ltp"],
                    "c2c_armed": False,
                    "delta": chosen_opt["delta"],
                    "spot_entry": spot,
                    "last_spot": spot,
                    "zone_tag": zone_tag,
                    "cum_flow_entry": cum_flow_val,
                    "apex_score": apex_score,
                    "entry_time": now_ist.strftime("%H:%M:%S"),
                }
            self._save_persistent_shadow_state()

            self._send_telegram_alert(
                f"\n🧠 <b>[APEX 16 SHADOW ENTRY #{next_no}] {idx} {chosen_opt['strike']} {side}</b>\n"
                f"📌 <b>Trigger:</b> <code>{zone_tag}</code> | <b>CumFlow:</b> <code>{cum_flow_val:+.0f}</code> | <b>Apex:</b> <code>{apex_score}</code> | <b>Mask:</b> <code>{bitmask_hex}</code>\n"
                f"📊 <b>Option Entry:</b> <b>₹{entry_ltp:.2f}</b> (<code>1 Lot = {lot_size}</code> | Δ <code>{chosen_opt['delta']:.2f}</code>) | <b>Spot:</b> <code>{spot:.2f}</code>\n"
                f"📍 <b>Spot SL / Tgt:</b> <code>{lv['spot_sl']:.2f}</code> / <code>{lv['spot_tgt']:.2f}</code> (<code>1:{lv['rr_ratio']}R</code>)\n"
                f"🛑 <b>Opt SL:</b> <code>₹{sl_ltp:.2f}</code> (<code>₹-{est_risk:,.0f}</code>) | 🎯 <b>Opt Tgt:</b> <code>₹{tgt_ltp:.2f}</code> (<code>₹+{est_reward:,.0f}</code>)\n"
                f"🛡️ <b>1:1R C2C Lock:</b> Arms at <code>₹{lv['c2c_arm_ltp']:.2f}</code>"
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
                    slp = float(p["sl_ltp"])
                    tgp = float(p["tgt_ltp"])
                    qty = int(p["qty"])
                    mtm = round(((lp - ep) * qty) - 65.0, 2)
                    p_ic = "🟢" if mtm >= 0 else "🔴"
                    c2c_tag = " | 🛡️<code>C2C-ARMED</code>" if p.get("c2c_armed") else ""
                    lines.extend([
                        f"• <b>#{p.get('shadow_no', '?')} {p['symbol']}</b> <code>{p['strike']} {p['side']}</code> (<code>{qty} Qty</code> | {p.get('zone_tag', '')}){c2c_tag}",
                        f"  In: <b>₹{ep:.2f}</b> ({p['entry_time'][:5]}) → LTP: <b>₹{lp:.2f}</b> | Peak: <b>₹{pk:.2f}</b> | MTM: {p_ic} <b>₹{mtm:+,.2f}</b>",
                        f"  Opt SL: <code>₹{slp:.2f}</code> | Opt Tgt: <code>₹{tgp:.2f}</code> | Spot In/Now: <code>{int(round(p['spot_entry']))}/{int(round(p['last_spot']))}</code>",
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

            lines.extend(["", f"📡 <b>INDEX OI WALLS &amp; CUMULATIVE FLOW RADAR</b>"])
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
        """Compact 2-line summary in 1st Pinned Message (full details are in 2nd Pinned Message)."""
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
