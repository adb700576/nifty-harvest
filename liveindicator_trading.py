# ==============================================================================
# LIVE INDICATOR TRADING & SHADOW VIRTUAL P&L ENGINE (SUPPORT/RESISTANCE + CUM FLOW)
# Logic: Day Cumulative Flow + OI Support/Resistance Location + 5m Candle Confirm
# ==============================================================================
import os
import csv
import time
import threading
import logging
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

try:
    from bitmask_core import SignalBitmask
    HAS_BITMASK = True
except Exception:
    HAS_BITMASK = False

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("LIVE_INDICATOR_TRADING")

SHADOW_JOURNAL_FILE = "live_journal/shadow_intel_trades.csv"

SHADOW_FIELDS = [
    "shadow_no", "date", "entry_time", "exit_time", "symbol", "strike", "side",
    "qty", "entry_ltp", "exit_ltp", "peak_ltp", "spot_entry", "spot_exit",
    "support_oi", "resistance_oi", "atr_left", "cum_flow", "bitmask_hex",
    "exit_reason", "gross_pnl", "charges", "net_pnl", "cum_shadow_pnl"
]


class LiveIndicatorTradingEngine:
    """
    Read-Only Institutional Microstructure & Shadow P&L Engine:
      1. Accumulates Day-Long Cumulative Flow (Price Tick * Vol + Delta-PCR + OI Wall Shifts)
         from 09:15 IST onwards (resets daily).
      2. Enters CE ONLY when Spot is at/near OI Support Wall AND Cumulative Flow turns Bullish
         with a 5m Bullish Candle Close.
      3. Enters PE ONLY when Spot is at/near OI Resistance Wall AND Cumulative Flow turns Bearish
         with a 5m Bearish Candle Close.
      4. Blocks Mid-Range trades & Operator Hollow-Spike Traps.
    """

    def __init__(self, zone_proximity_pct: float = 0.0035):
        self.zone_proximity_pct = zone_proximity_pct  # 0.35% zone around OI Support / Resistance
        self.lock = threading.Lock()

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

        # Latest live summary per symbol for Telegram Dashboard
        self.latest_intel = {}

        # Shadow virtual positions & closed shadow trades
        self.shadow_positions = {}
        self.shadow_closed = []
        self.shadow_counter = 0
        self.shadow_day_pnl = 0.0
        self.last_shadow_exit_ts = {}
        self.last_shadow_bar_ts = {}
        self._load_today_shadow_journal()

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
        """Identifies strongest OI Support (Max PE OI), OI Resistance (Max CE OI), PCR & discounted ATM/ITM strike."""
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

            # Focus OI walls within practical intraday range (+/- 6 strikes around spot)
            if abs(strike - spot) <= (6 * step):
                if strike <= spot + (0.5 * step) and pe_oi > max_pe_oi:
                    max_pe_oi = pe_oi
                    sup_k = int(strike)
                if strike >= spot - (0.5 * step) and ce_oi > max_ce_oi:
                    max_ce_oi = ce_oi
                    res_k = int(strike)

            if abs(strike - spot) <= (2 * step):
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
                    eff_cost = (ce_iv if ce_iv > 0 else 20.0) / max(ce_delta, 0.35)
                    ce_candidates.append((eff_cost, {
                        "strike": int(strike), "instrument_key": ce["instrument_key"],
                        "ltp": ce_ltp, "iv": ce_iv, "delta": ce_delta
                    }))
                if pe_ltp >= 30.0 and pe.get("instrument_key"):
                    eff_cost = (pe_iv if pe_iv > 0 else 20.0) / max(pe_delta, 0.35)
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
            ce_candidates.sort(key=lambda x: x[0])
            out["best_ce"] = ce_candidates[0][1]
        if pe_candidates:
            pe_candidates.sort(key=lambda x: x[0])
            out["best_pe"] = pe_candidates[0][1]
        return out

    def _get_latest_closed_5m_candle(self, df_1m: pd.DataFrame) -> dict:
        """Builds the most recently completed 5m candle from 1m data for clean confirmation."""
        if df_1m is None or len(df_1m) < 6:
            return {}
        tmp = df_1m.copy().set_index("timestamp")
        df_5m = tmp.resample("5min").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna().reset_index()
        if len(df_5m) < 2:
            return {}
        bar = df_5m.iloc[-2]  # Strictly completed 5m bar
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
            # Daily reset at market open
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

            # Smooth fast (alpha=0.18) vs slow (alpha=0.04) cumulative trend so single-tick noise is ignored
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

            # Operator Trap Guard
            is_hollow_spike = (abs(spot - vwap) / max(vwap, 1.0) > 0.0035) and (vol_ratio < 1.0)

            # Quadrant Label
            if spot > vwap and cum_slope_bull:
                quadrant = "ACCUM_BULL"
            elif spot < vwap and cum_slope_bull:
                quadrant = "SUP_ACCUM_DIV"  # Price low/gap-down, but cumulative flow turning bullish!
            elif spot < vwap and cum_slope_bear:
                quadrant = "DIST_BEAR"
            elif spot > vwap and cum_slope_bear:
                quadrant = "RES_DIST_DIV"   # Price high at resistance, but cumulative selling started!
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

            # Manage Shadow Position strictly on Support-Bull -> CE and Resistance-Bear -> PE
            self._manage_shadow_position(
                idx=idx, spot=spot, chain=chain, cm=cm, lot_size=lot_size,
                near_support=near_support, near_resistance=near_resistance,
                cum_slope_bull=cum_slope_bull, cum_slope_bear=cum_slope_bear,
                is_hollow_spike=is_hollow_spike, bar_5m=bar_5m,
                adr_left=adr_left, cum_flow_val=new_cum, bitmask_hex=bitmask_hex,
                now_ist=now_ist,
            )

            if is_hollow_spike:
                verdict_lbl = "⚠️ TRAP_SPIKE"
            elif near_support and cum_slope_bull:
                verdict_lbl = f"🟢 BUY_ZONE @Sup {sup_strike}"
            elif near_resistance and cum_slope_bear:
                verdict_lbl = f"🔴 SELL_ZONE @Res {res_strike}"
            elif near_support:
                verdict_lbl = f"🟡 AT_SUP {sup_strike} (Wait Flow)"
            elif near_resistance:
                verdict_lbl = f"🟡 AT_RES {res_strike} (Wait Flow)"
            else:
                flow_dir = "↑" if cum_slope_bull else ("↓" if cum_slope_bear else "→")
                verdict_lbl = f"⚪ MID (CumFlow {new_cum:+.0f}{flow_dir})"

            intel_summary = {
                "idx": idx,
                "verdict": verdict_lbl,
                "quadrant": quadrant,
                "sup": sup_strike,
                "res": res_strike,
                "adr_left": int(round(adr_left)),
                "pcr": round(pcr_now, 2),
                "cum_flow": new_cum,
            }
            self.latest_intel[idx] = intel_summary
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
        chain: list,
        cm: dict,
        lot_size: int,
        near_support: bool,
        near_resistance: bool,
        cum_slope_bull: bool,
        cum_slope_bear: bool,
        is_hollow_spike: bool,
        bar_5m: dict,
        adr_left: float,
        cum_flow_val: float,
        bitmask_hex: str,
        now_ist: datetime,
    ):
        hhmm = now_ist.strftime("%H:%M")
        with self.lock:
            spos = self.shadow_positions.get(idx)

        # 1. MONITOR EXISTING SHADOW POSITION (Target at Opposite Wall / +45% Opt / -22% SL / Exhaustion)
        if spos is not None:
            curr_ltp = self._find_option_ltp_in_chain(chain, spos["instrument_key"])
            if curr_ltp <= 0:
                sp_diff = (spot - spos["last_spot"]) if spos["side"] == "CE" else (spos["last_spot"] - spot)
                curr_ltp = max(1.0, round(spos["last_ltp"] + sp_diff * spos["delta"], 2))
            spos["last_ltp"] = curr_ltp
            spos["last_spot"] = spot
            spos["peak_ltp"] = max(spos["peak_ltp"], curr_ltp)

            gain_pct = (curr_ltp - spos["entry_ltp"]) / max(spos["entry_ltp"], 1.0)
            peak_gain_pct = (spos["peak_ltp"] - spos["entry_ltp"]) / max(spos["entry_ltp"], 1.0)
            exit_reason = None

            if hhmm >= "15:15":
                exit_reason = "SHADOW_EOD_1515"
            elif gain_pct <= -0.22:
                exit_reason = "SHADOW_SL_-22%"
            elif peak_gain_pct >= 0.25 and gain_pct <= 0.03:
                exit_reason = "SHADOW_C2C_LOCK"
            elif gain_pct >= 0.45:
                exit_reason = "SHADOW_TGT_+45%"
            elif spos["side"] == "CE" and near_resistance and cum_slope_bear:
                exit_reason = "REACHED_RES_SELLING_START"
            elif spos["side"] == "PE" and near_support and cum_slope_bull:
                exit_reason = "REACHED_SUP_BUYING_START"

            if exit_reason:
                with self.lock:
                    self.shadow_positions.pop(idx, None)
                self.last_shadow_exit_ts[idx] = time.time()
                qty = spos["qty"]
                gross = round((curr_ltp - spos["entry_ltp"]) * qty, 2)
                ch = self._estimate_opt_charges(spos["entry_ltp"], curr_ltp, qty)
                net = round(gross - ch, 2)
                self.shadow_day_pnl = round(self.shadow_day_pnl + net, 2)
                self.shadow_counter += 1
                row = {
                    "shadow_no": self.shadow_counter,
                    "date": now_ist.strftime("%Y-%m-%d"),
                    "entry_time": spos["entry_time"],
                    "exit_time": now_ist.strftime("%H:%M:%S"),
                    "symbol": idx,
                    "strike": f"{spos['strike']} {spos['side']}",
                    "side": spos["side"],
                    "qty": qty,
                    "entry_ltp": spos["entry_ltp"],
                    "exit_ltp": curr_ltp,
                    "peak_ltp": spos["peak_ltp"],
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
            return

        # 2. NEW SHADOW ENTRY: STRICTLY AT SUPPORT (BULL) OR RESISTANCE (BEAR) + 5M CANDLE CONFIRMATION
        if not ("09:20" <= hhmm <= "14:55") or is_hollow_spike or not bar_5m:
            return
        # 15-minute cooldown between shadow trades on the same index to eliminate churn
        if (time.time() - self.last_shadow_exit_ts.get(idx, 0.0)) < 900:
            return
        # Only evaluate once per completed 5m candle
        bar_ts = bar_5m.get("bar_ts", "")
        if not bar_ts or self.last_shadow_bar_ts.get(idx) == bar_ts:
            return
        self.last_shadow_bar_ts[idx] = bar_ts

        chosen_opt, side = None, None
        # BUY CE ONLY near Support + Bullish Cumulative Flow + 5m Bullish Candle Close
        if near_support and cum_slope_bull and bar_5m.get("is_bull_bar") and cm.get("best_ce"):
            chosen_opt = cm["best_ce"]
            side = "CE"
        # BUY PE ONLY near Resistance + Bearish Cumulative Flow + 5m Bearish Candle Close
        elif near_resistance and cum_slope_bear and bar_5m.get("is_bear_bar") and cm.get("best_pe"):
            chosen_opt = cm["best_pe"]
            side = "PE"

        if chosen_opt and chosen_opt["ltp"] >= 30.0:
            with self.lock:
                self.shadow_positions[idx] = {
                    "symbol": idx,
                    "side": side,
                    "strike": chosen_opt["strike"],
                    "instrument_key": chosen_opt["instrument_key"],
                    "qty": lot_size,
                    "entry_ltp": chosen_opt["ltp"],
                    "last_ltp": chosen_opt["ltp"],
                    "peak_ltp": chosen_opt["ltp"],
                    "delta": chosen_opt["delta"],
                    "spot_entry": spot,
                    "last_spot": spot,
                    "entry_time": now_ist.strftime("%H:%M:%S"),
                }

    def get_telegram_dashboard_lines(self) -> list:
        if not self.latest_intel:
            return []
        with self.lock:
            open_snap = list(self.shadow_positions.values())

        live_shadow_mtm = 0.0
        for p in open_snap:
            live_shadow_mtm += ((p["last_ltp"] - p["entry_ltp"]) * p["qty"]) - 65.0
        tot_shadow = round(self.shadow_day_pnl + live_shadow_mtm, 2)
        wins = sum(1 for x in self.shadow_closed if float(x.get("net_pnl") or 0.0) > 0)
        tot_t = len(self.shadow_closed)
        wr = int(round((wins / tot_t) * 100.0)) if tot_t > 0 else 0
        icon = "🟢" if tot_shadow >= 0 else "🔴"

        lines = [
            "",
            f"🧠 <b>SHADOW INTEL LAB (SUP/RES + CUM FLOW • READ-ONLY)</b>",
            f"• Shadow Net P&amp;L: {icon} <b>₹{tot_shadow:+,.2f}</b> ({tot_t}T | {wr}% Win | Open: {len(open_snap)})",
        ]
        for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"):
            it = self.latest_intel.get(idx)
            if it:
                lines.append(
                    f"• <b>{idx}:</b> {it['verdict']} | <code>{it['quadrant']}</code> | Sup:<code>{it['sup']}</code> Res:<code>{it['res']}</code> | ADR Left:<code>{it['adr_left']}</code>"
                )
        return lines
