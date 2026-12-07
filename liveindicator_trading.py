# ==============================================================================
# LIVE INDICATOR TRADING & SHADOW VIRTUAL P&L ENGINE (READ-ONLY INTELLIGENCE)
# Combines: BIMAS Bitmask + APEX 16 + Cumulative OI/PCR/IV + ADR/ATR + Anti-Trap
# ==============================================================================
import os
import csv
import json
import time
import threading
import logging
from collections import deque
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
SHADOW_TICK_LOG_FILE = "live_journal/shadow_cum_flow.csv"

SHADOW_FIELDS = [
    "shadow_no", "date", "entry_time", "exit_time", "symbol", "strike", "side",
    "qty", "entry_ltp", "exit_ltp", "peak_ltp", "spot_entry", "spot_exit",
    "support_oi", "resistance_oi", "atr_left", "intel_score", "bitmask_hex",
    "exit_reason", "gross_pnl", "charges", "net_pnl", "cum_shadow_pnl"
]


class LiveIndicatorTradingEngine:
    """
    Independent Read-Only Market Microstructure, Cumulative Flow & Shadow P&L Tracker.
    Evaluates:
      1. Cumulative Price + OI Quadrant (Long Buildup / Short Covering / Unwinding)
      2. Rolling Delta-PCR & OI Support / Resistance Walls
      3. Intraday ADR / ATR Remaining Range (e.g., 24800 -> 25000 headroom)
      4. Discounted IV / Greeks Strike Selector
      5. Anti-Trap Guard (Low-Volume Spike, Option Divergence, Resistance Absorption)
      6. Virtual Shadow Position Manager with Net P&L Calculation
    """

    def __init__(self, entry_score_threshold: int = 72, exit_exhaustion_threshold: int = 42):
        self.entry_threshold = entry_score_threshold
        self.exit_threshold = exit_exhaustion_threshold
        self.lock = threading.Lock()

        # Rolling cumulative buffers per index (last ~25 mins at 8s loop = 180 samples)
        self.flow_history = {}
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
        """Finds OI Support/Resistance walls, Delta-PCR, IV skew & best discounted ATM/ITM strike."""
        out = {
            "pcr": 1.0,
            "sup_strike": round(spot / step) * step,
            "res_strike": round(spot / step) * step,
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

            if strike <= spot + step and pe_oi > max_pe_oi:
                max_pe_oi = pe_oi
                sup_k = int(strike)
            if strike >= spot - step and ce_oi > max_ce_oi:
                max_ce_oi = ce_oi
                res_k = int(strike)

            # Near-ATM strike pool (within 2 strikes) for lowest-IV / discounted premium selection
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

                if ce_ltp >= 25.0 and ce.get("instrument_key"):
                    # Lower IV per unit of Delta = better value / discounted option
                    eff_cost = (ce_iv if ce_iv > 0 else 20.0) / max(ce_delta, 0.30)
                    ce_candidates.append((eff_cost, {
                        "strike": int(strike), "instrument_key": ce["instrument_key"],
                        "ltp": ce_ltp, "iv": ce_iv, "delta": ce_delta
                    }))
                if pe_ltp >= 25.0 and pe.get("instrument_key"):
                    eff_cost = (pe_iv if pe_iv > 0 else 20.0) / max(pe_delta, 0.30)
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

    def _detect_operator_trap(
        self,
        spot: float,
        vwap: float,
        vol_ratio: float,
        pcr_delta: float,
        ce_wall_oi_chg: float,
        pe_wall_oi_chg: float,
        res_strike: int,
        sup_strike: int,
        step: int,
        direction: str,
    ) -> tuple:
        """Returns (is_trap: bool, trap_reason: str)."""
        # 1. Hollow Low-Volume Spike Trap
        dist_vwap_pct = abs(spot - vwap) / max(vwap, 1.0)
        if dist_vwap_pct > 0.0030 and vol_ratio < 1.05:
            return True, "TRAP_HOLLOW_SPIKE"

        # 2. Resistance / Support Wall Absorption Trap (operator selling into breakout)
        if direction == "BULL" and abs(res_strike - spot) <= (0.5 * step) and ce_wall_oi_chg > 0 and pcr_delta < -0.01:
            return True, "TRAP_RES_WALL_SELL"
        if direction == "BEAR" and abs(spot - sup_strike) <= (0.5 * step) and pe_wall_oi_chg > 0 and pcr_delta > 0.01:
            return True, "TRAP_SUP_WALL_BUY"

        return False, ""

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
        """
        Main hook called from live_engine.py on each index cycle.
        Computes cumulative flow, updates shadow positions, and returns live intel summary.
        """
        try:
            if spot <= 0:
                return {}

            today_s = now_ist.strftime("%Y-%m-%d")
            hhmm = now_ist.strftime("%H:%M")

            # Track intraday ADR / Day Range
            if self.day_open_spot.get(idx, (None, 0))[0] != today_s:
                self.day_open_spot[idx] = (today_s, spot)
                self.day_high_spot[idx] = spot
                self.day_low_spot[idx] = spot
            else:
                self.day_high_spot[idx] = max(self.day_high_spot.get(idx, spot), spot)
                self.day_low_spot[idx] = min(self.day_low_spot.get(idx, spot), spot)

            day_range_used = round(self.day_high_spot[idx] - self.day_low_spot[idx], 1)
            # Estimate full-day expected range from 1m ATR (approx 16x 1m ATR for NSE indices)
            est_daily_adr = max(round(atr_1m * 16.0, 1), round(spot * 0.0065, 1))
            adr_left = max(0.0, round(est_daily_adr - day_range_used, 1))

            # Option chain walls, Delta-PCR & discounted strike selection
            cm = self._extract_chain_metrics(spot, chain, step)
            pcr_now = cm["pcr"]
            prev_p = self.prev_pcr.get(idx, pcr_now)
            pcr_delta = round(pcr_now - prev_p, 4)
            self.prev_pcr[idx] = pcr_now

            ce_wall_chg = cm["res_ce_oi"] - self.prev_ce_wall_oi.get(idx, cm["res_ce_oi"])
            pe_wall_chg = cm["sup_pe_oi"] - self.prev_pe_wall_oi.get(idx, cm["sup_pe_oi"])
            self.prev_ce_wall_oi[idx] = cm["res_ce_oi"]
            self.prev_pe_wall_oi[idx] = cm["sup_pe_oi"]

            # Cumulative Tick Smoothing (suppresses single-tick noise)
            last_sp = self.prev_spot.get(idx, spot)
            tick_dir = 1 if spot > last_sp else (-1 if spot < last_sp else 0)
            self.prev_spot[idx] = spot

            hist = self.flow_history.setdefault(idx, deque(maxlen=150))
            # Signed tick pressure combines price tick direction + PCR shift + OI wall shift
            tick_pressure = (tick_dir * vol_ratio) + (pcr_delta * 25.0) + (1.0 if ce_wall_chg < 0 else 0.0) - (1.0 if pe_wall_chg < 0 else 0.0)
            hist.append(tick_pressure)
            cum_flow = round(float(np.sum(hist)), 2)
            ema_flow = round(float(pd.Series(list(hist)).ewm(span=12, adjust=False).mean().iloc[-1]), 2)

            # Quadrant classification (Price vs VWAP + Cumulative Flow)
            above_vwap = spot > vwap
            if above_vwap and cum_flow > 0 and ce_wall_chg <= 0:
                quadrant = "SHORT_COVERING"
            elif above_vwap and cum_flow > 0:
                quadrant = "LONG_BUILDUP"
            elif not above_vwap and cum_flow < 0 and pe_wall_chg <= 0:
                quadrant = "LONG_UNWINDING"
            elif not above_vwap and cum_flow < 0:
                quadrant = "SHORT_BUILDUP"
            else:
                quadrant = "NEUTRAL_CHOP"

            # Gap-Down / Gap-Up Recovery Detection
            open_sp = self.day_open_spot[idx][1]
            recovery_tag = ""
            if spot < open_sp and above_vwap and ema_flow > 0.5 and pcr_delta >= 0:
                recovery_tag = "GAP_DOWN_RECOVERY"
            elif spot > open_sp and not above_vwap and ema_flow < -0.5 and pcr_delta <= 0:
                recovery_tag = "GAP_UP_REVERSAL"

            # Composite Bull / Bear Intelligence Score (0 = Extreme Bear, 50 = Neutral, 100 = Extreme Bull)
            score = 50
            score += 12 if above_vwap else -12
            score += 10 if ema_flow > 0.4 else (-10 if ema_flow < -0.4 else 0)
            score += 8 if pcr_delta > 0.002 else (-8 if pcr_delta < -0.002 else 0)
            score += 7 if ce_wall_chg < 0 else (-5 if ce_wall_chg > 0 and abs(cm["res_strike"] - spot) <= step else 0)
            score += 7 if pe_wall_chg > 0 else (-7 if pe_wall_chg < 0 else 0)
            score += int(round((apex_score - 50) * 0.25))
            score = max(0, min(100, score))

            raw_dir = "BULL" if score >= self.entry_threshold else ("BEAR" if score <= (100 - self.entry_threshold) else "NEUTRAL")
            is_trap, trap_reason = (False, "")
            if raw_dir in ("BULL", "BEAR"):
                is_trap, trap_reason = self._detect_operator_trap(
                    spot, vwap, vol_ratio, pcr_delta, ce_wall_chg, pe_wall_chg,
                    cm["res_strike"], cm["sup_strike"], step, raw_dir
                )

            bitmask_hex = "0x00"
            if HAS_BITMASK:
                try:
                    bm = SignalBitmask()
                    bm_val = (
                        (1 if above_vwap else 0)
                        | ((1 if ema_flow > 0 else 0) << 1)
                        | ((1 if pcr_delta > 0 else 0) << 2)
                        | ((1 if adr_left > (est_daily_adr * 0.25) else 0) << 3)
                        | ((1 if is_trap else 0) << 4)
                    )
                    bitmask_hex = hex(bm_val)
                except Exception:
                    pass

            # Manage existing Shadow Position or open a new Virtual Shadow Trade
            self._manage_shadow_position(
                idx=idx, spot=spot, chain=chain, score=score, is_trap=is_trap,
                trap_reason=trap_reason, cm=cm, lot_size=lot_size,
                adr_left=adr_left, bitmask_hex=bitmask_hex, now_ist=now_ist
            )

            if is_trap:
                verdict_lbl = f"⚠️ {trap_reason}"
            elif recovery_tag:
                verdict_lbl = f"🔄 {recovery_tag} ({score})"
            elif raw_dir == "BULL":
                verdict_lbl = f"🟢 BULL ({score})"
            elif raw_dir == "BEAR":
                verdict_lbl = f"🔴 BEAR ({score})"
            else:
                verdict_lbl = f"⚪ NEUT ({score})"

            intel_summary = {
                "idx": idx,
                "verdict": verdict_lbl,
                "score": score,
                "quadrant": quadrant,
                "sup": cm["sup_strike"],
                "res": cm["res_strike"],
                "adr_left": int(round(adr_left)),
                "pcr": round(pcr_now, 2),
                "pcr_arrow": "↑" if pcr_delta > 0 else ("↓" if pcr_delta < 0 else "→"),
                "iv": cm["avg_iv"],
                "cum_flow": cum_flow,
                "is_trap": is_trap,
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
        score: int,
        is_trap: bool,
        trap_reason: str,
        cm: dict,
        lot_size: int,
        adr_left: float,
        bitmask_hex: str,
        now_ist: datetime,
    ):
        hhmm = now_ist.strftime("%H:%M")
        with self.lock:
            spos = self.shadow_positions.get(idx)

        # 1. Monitor active virtual position
        if spos is not None:
            curr_ltp = self._find_option_ltp_in_chain(chain, spos["instrument_key"])
            if curr_ltp <= 0:
                # Fallback delta approximation if chain tick temporarily missing
                sp_diff = (spot - spos["last_spot"]) if spos["side"] == "CE" else (spos["last_spot"] - spot)
                curr_ltp = max(1.0, round(spos["last_ltp"] + sp_diff * spos["delta"], 2))
            spos["last_ltp"] = curr_ltp
            spos["last_spot"] = spot
            spos["peak_ltp"] = max(spos["peak_ltp"], curr_ltp)

            gain_pct = (curr_ltp - spos["entry_ltp"]) / max(spos["entry_ltp"], 1.0)
            exit_reason = None

            if hhmm >= "15:15":
                exit_reason = "SHADOW_EOD_1515"
            elif gain_pct <= -0.25:
                exit_reason = "SHADOW_SL_-25%"
            elif gain_pct >= 0.50:
                exit_reason = "SHADOW_TGT_+50%"
            elif spos["side"] == "CE" and (score <= self.exit_threshold or spot >= cm["res_strike"]):
                exit_reason = "EXHAUSTION_AT_RES" if spot >= cm["res_strike"] else "BULL_FLOW_REVERSED"
            elif spos["side"] == "PE" and (score >= (100 - self.exit_threshold) or spot <= cm["sup_strike"]):
                exit_reason = "EXHAUSTION_AT_SUP" if spot <= cm["sup_strike"] else "BEAR_FLOW_REVERSED"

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
                    "intel_score": score,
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

        # 2. Check new Virtual Shadow Entry (only during 09:20 - 14:55, non-trap, sufficient ADR headroom)
        if not ("09:20" <= hhmm <= "14:55") or is_trap or adr_left < 35.0:
            return
        if (time.time() - self.last_shadow_exit_ts.get(idx, 0.0)) < 180:
            return

        chosen_opt, side = None, None
        if score >= self.entry_threshold and cm.get("best_ce") and spot < cm["res_strike"]:
            chosen_opt = cm["best_ce"]
            side = "CE"
        elif score <= (100 - self.entry_threshold) and cm.get("best_pe") and spot > cm["sup_strike"]:
            chosen_opt = cm["best_pe"]
            side = "PE"

        if chosen_opt and chosen_opt["ltp"] >= 25.0:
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
        """Formats Shadow Intel & Virtual P&L block for the Telegram pinned dashboard."""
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
            f"🧠 <b>SHADOW INTEL LAB (BIMAS + APEX • READ-ONLY)</b>",
            f"• Shadow Net P&amp;L: {icon} <b>₹{tot_shadow:+,.2f}</b> ({tot_t}T | {wr}% Win | Open: {len(open_snap)})",
        ]
        for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"):
            it = self.latest_intel.get(idx)
            if it:
                lines.append(
                    f"• <b>{idx}:</b> {it['verdict']} | <code>{it['quadrant']}</code> | Sup:<code>{it['sup']}</code> Res:<code>{it['res']}</code> | ADR Left:<code>{it['adr_left']}</code>"
                )
        return lines
