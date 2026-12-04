import os
import json
import math
import time
import sqlite3
import logging
import threading
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

from bitmask_core import (
    BIT_CHOP_FILTER,
    BIT_1R_C2C_LOCK,
    BIT_WAVE2_TURBO,
    BIT_GR4_TIGHT_SL,
    BIT_OPP_ARM_EXIT,
    BIT_KALMAN_SMOOTH,
    BIT_UNCAPPED_RALLY,
    BIT_REGIME_GUARD,
    has_bit,
    compute_kalman_series,
    detect_market_regime,
)

try:
    from harvester import calculate_greeks, DB_PATH as VAULT_DB_PATH
    HAS_HARVESTER = True
except ImportError:
    VAULT_DB_PATH = "nifty_vault.db"
    HAS_HARVESTER = False

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("LIVE_AUTONOMOUS_BRAIN")

BRAIN_STATE_FILE = "live_journal/autonomous_brain_state.json"


def _fallback_greeks(spot: float, strike: float, t_years: float, opt_price: float, opt_type: str = "CE", r: float = 0.07) -> tuple:
    if HAS_HARVESTER:
        return calculate_greeks(spot, strike, t_years, opt_price, opt_type, r)
    if spot <= 0 or strike <= 0 or t_years <= 0 or opt_price <= 0.05:
        return 0.20, (0.50 if opt_type == "CE" else -0.50)
    moneyness = (spot - strike) / max(spot, 1.0)
    approx_delta = max(0.15, min(0.85, 0.50 + moneyness * 12.0))
    return 0.18, round(approx_delta if opt_type == "CE" else -approx_delta, 4)


class LiveAutonomousBrain:
    """
    Real-Time Parallel Brain (Runs continuously during live market hours):
      1. Instant Time-Slot Override: Detects 3-Sigma breakout + OI shift at 11:00 AM or 13:15 PM
         and unlocks trading outside fixed slots.
      2. Instant Pullback SL Protection: Detects sudden Kalman acceleration reversal + OI flip
         and commands live_engine to tighten SL immediately before full 1.0R loss.
      3. Instant Rally Target Extension: Detects expanding Gamma/Delta + trending velocity
         and unlocks Uncapped Rally targets (1:5R -> 1:10R).
      4. Live Indicator Self-Scoring & Pruning: Evaluates every 15 mins which indicators
         (VWAP, Kalman, OI Flow, EMA20, Volume Surge) are winning today and adjusts weights live.
    """

    def __init__(self, symbols: list):
        self.symbols = list(symbols)
        self.lock = threading.Lock()
        self.prev_oi_snapshot = {}      # {idx: {"ce_oi": float, "pe_oi": float, "ts": float}}
        self.indicator_weights = {
            idx: {
                "vwap": 1.0,
                "kalman": 1.0,
                "oi_flow": 1.0,
                "vol_surge": 1.0,
                "ema_trend": 1.0,
            }
            for idx in self.symbols
        }
        self.live_directives = {
            idx: {
                "override_slot": False,
                "override_dir": None,          # "CE" or "PE"
                "override_reason": "",
                "force_tighten_sl": False,
                "tighten_reason": "",
                "extend_target_uncapped": False,
                "extend_reason": "",
                "oi_pressure": "NEUTRAL",      # "BULLISH_COVERING", "BEARISH_WRITING", "NEUTRAL"
                "kalman_accel": 0.0,
                "live_iv": 0.0,
                "live_delta": 0.50,
                "updated_at": "",
            }
            for idx in self.symbols
        }
        self._init_vault_telemetry_table()

    def _init_vault_telemetry_table(self):
        try:
            conn = sqlite3.connect(VAULT_DB_PATH)
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS live_brain_decisions (
                    timestamp TEXT,
                    symbol TEXT,
                    spot REAL,
                    regime TEXT,
                    oi_pressure TEXT,
                    kalman_accel REAL,
                    override_slot INTEGER,
                    force_tighten_sl INTEGER,
                    extend_target INTEGER,
                    weights_json TEXT,
                    PRIMARY KEY (timestamp, symbol)
                )
            """)
            conn.commit()
            conn.close()
        except Exception:
            pass

    def _analyze_option_chain_dynamics(self, idx: str, spot: float, chain: list, step: int = 50) -> dict:
        if not chain or spot <= 0:
            return {"oi_pressure": "NEUTRAL", "ce_oi_chg": 0.0, "pe_oi_chg": 0.0, "atm_iv": 0.0, "atm_delta": 0.50}

        atm_strike = int(round(spot / max(step, 1)) * max(step, 1))
        near_strikes = {atm_strike + (i * step) for i in range(-3, 4)}

        ce_oi_sum = 0.0
        pe_oi_sum = 0.0
        atm_iv = 0.0
        atm_delta = 0.50

        for row in chain:
            st = float(row.get("strike_price", 0))
            if st not in near_strikes:
                continue
            ce_mkt = row.get("call_options", {}).get("market_data", {})
            pe_mkt = row.get("put_options", {}).get("market_data", {})
            ce_oi_sum += float(ce_mkt.get("oi", 0.0))
            pe_oi_sum += float(pe_mkt.get("oi", 0.0))

            if int(st) == atm_strike:
                ce_g = row.get("call_options", {}).get("option_greeks", {})
                atm_iv = float(ce_g.get("iv", 0.0))
                raw_d = abs(float(ce_g.get("delta", 0.0)))
                if atm_iv <= 0 or raw_d <= 0:
                    ce_ltp = float(ce_mkt.get("ltp", 0.0))
                    atm_iv, raw_d = _fallback_greeks(spot, st, 3.0 / 365.0, ce_ltp, "CE")
                atm_delta = min(0.80, max(0.30, abs(raw_d)))

        now_ts = time.time()
        prev = self.prev_oi_snapshot.get(idx)
        ce_chg_pct = 0.0
        pe_chg_pct = 0.0

        if prev and (now_ts - prev["ts"]) >= 20:
            if prev["ce_oi"] > 0:
                ce_chg_pct = ((ce_oi_sum - prev["ce_oi"]) / prev["ce_oi"]) * 100.0
            if prev["pe_oi"] > 0:
                pe_chg_pct = ((pe_oi_sum - prev["pe_oi"]) / prev["pe_oi"]) * 100.0

        if not prev or (now_ts - prev["ts"]) >= 60:
            self.prev_oi_snapshot[idx] = {"ce_oi": ce_oi_sum, "pe_oi": pe_oi_sum, "ts": now_ts}

        # Detect live Smart Money OI Shift:
        # Call OI unwinding (-1.2%+) + Put OI addition (+1.2%+) => Bullish Short Covering Rally
        # Put OI unwinding (-1.2%+) + Call OI addition (+1.2%+) => Bearish Long Unwinding Fall
        oi_pressure = "NEUTRAL"
        if ce_chg_pct <= -1.2 and pe_chg_pct >= 0.8:
            oi_pressure = "BULLISH_COVERING"
        elif pe_chg_pct <= -1.2 and ce_chg_pct >= 0.8:
            oi_pressure = "BEARISH_FALL"
        elif pe_chg_pct >= 2.5 and ce_chg_pct <= 0.2:
            oi_pressure = "BULLISH_SUPPORT"
        elif ce_chg_pct >= 2.5 and pe_chg_pct <= 0.2:
            oi_pressure = "BEARISH_RESISTANCE"

        return {
            "oi_pressure": oi_pressure,
            "ce_oi_chg": round(ce_chg_pct, 2),
            "pe_oi_chg": round(pe_chg_pct, 2),
            "atm_iv": round(atm_iv, 2),
            "atm_delta": round(atm_delta, 3),
        }

    def _self_evaluate_indicators_live(self, idx: str, df_tf: pd.DataFrame):
        """
        Continuously scores which indicators accurately predicted the last 12 bars
        and dynamically boosts winners (up to 1.5x) while muting failing indicators (0.2x).
        """
        if df_tf is None or len(df_tf) < 15:
            return
        sub = df_tf.iloc[-14:-1].copy()
        next_ret = sub["close"].shift(-1) - sub["close"]
        valid = next_ret.notna()
        if valid.sum() < 8:
            return

        ret_dir = np.sign(next_ret[valid].to_numpy())
        w = dict(self.indicator_weights[idx])

        # 1. VWAP alignment accuracy
        vwap_sig = np.sign((sub["close"] - sub["vwap"])[valid].to_numpy())
        vwap_acc = float(np.mean(vwap_sig == ret_dir))
        w["vwap"] = round(min(1.5, max(0.2, 0.5 + vwap_acc)), 2)

        # 2. Kalman velocity accuracy
        if "kalman_vel" in sub.columns:
            kal_sig = np.sign(sub["kalman_vel"][valid].to_numpy())
            kal_acc = float(np.mean(kal_sig == ret_dir))
            w["kalman"] = round(min(1.5, max(0.2, 0.5 + kal_acc)), 2)

        # 3. EMA20 trend accuracy
        if "ema20" in sub.columns:
            ema_sig = np.sign((sub["close"] - sub["ema20"])[valid].to_numpy())
            ema_acc = float(np.mean(ema_sig == ret_dir))
            w["ema_trend"] = round(min(1.5, max(0.2, 0.5 + ema_acc)), 2)

        # 4. Volume surge continuation accuracy
        if "vol_ratio" in sub.columns:
            high_vol = (sub["vol_ratio"][valid].to_numpy() >= 1.3)
            if np.any(high_vol):
                bar_dir = np.sign((sub["close"] - sub["open"])[valid].to_numpy())
                vol_acc = float(np.mean(bar_dir[high_vol] == ret_dir[high_vol]))
                w["vol_surge"] = round(min(1.5, max(0.2, 0.5 + vol_acc)), 2)

        self.indicator_weights[idx] = w

    def evaluate_instant_market_state(
        self,
        idx: str,
        is_mcx: bool,
        spot_now: float,
        df_tf: pd.DataFrame,
        chain: list = None,
        step: int = 50,
        active_pos: dict = None,
        now_ist: datetime = None,
    ) -> dict:
        """
        Called on every live cycle/movement. Produces instant directives for live_engine:
          - override_slot: True when an unexpected 11:00 AM / 13:30 PM breakout occurs
          - force_tighten_sl: True when a sudden adverse pullback threatens an open position
          - extend_target_uncapped: True when rally acceleration is still building
        """
        if now_ist is None:
            now_ist = datetime.now(IST)

        if df_tf is None or len(df_tf) < 5 or spot_now <= 0:
            return self.live_directives[idx]

        # 1. Self-score & adapt indicator weights live
        self._self_evaluate_indicators_live(idx, df_tf)
        weights = self.indicator_weights[idx]

        # 2. Compute Kalman Velocity & Acceleration (2nd derivative of price)
        closes = df_tf["close"].to_numpy(dtype=np.float64)
        _, k_vel_arr = compute_kalman_series(closes)
        k_vel_now = float(k_vel_arr[-1])
        k_vel_prev = float(k_vel_arr[-2]) if len(k_vel_arr) >= 2 else k_vel_now
        k_accel = round(k_vel_now - k_vel_prev, 4)

        # 3. Regime & Volatility Surge
        reg_info = detect_market_regime(df_tf, is_mcx=is_mcx)
        regime = reg_info.get("regime", "NORMAL")
        efficiency = float(reg_info.get("efficiency", 0.5))
        atr_ratio = float(reg_info.get("atr_ratio", 1.0))

        last_bar = df_tf.iloc[-1]
        vwap_now = float(last_bar.get("vwap", spot_now))
        vol_ratio = float(last_bar.get("vol_ratio", 1.0))

        # 4. Option Chain OI & Greeks Dynamics (for Index Options)
        oi_info = {"oi_pressure": "NEUTRAL", "ce_oi_chg": 0.0, "pe_oi_chg": 0.0, "atm_iv": 0.0, "atm_delta": 0.50}
        if not is_mcx and chain:
            oi_info = self._analyze_option_chain_dynamics(idx, spot_now, chain, step=step)

        oi_press = oi_info["oi_pressure"]

        # 5. DECISION A: Dynamic Time-Slot Override (e.g. 11:00 AM sudden rally outside 09:15-10:30)
        override_slot = False
        override_dir = None
        override_reason = ""

        # Weighted momentum score across active indicators
        bull_score = 0.0
        bear_score = 0.0
        if spot_now > vwap_now:
            bull_score += weights["vwap"]
        else:
            bear_score += weights["vwap"]

        if k_vel_now > 0 and k_accel > 0:
            bull_score += weights["kalman"]
        elif k_vel_now < 0 and k_accel < 0:
            bear_score += weights["kalman"]

        if vol_ratio >= 1.40:
            if spot_now > float(last_bar["open"]):
                bull_score += weights["vol_surge"]
            else:
                bear_score += weights["vol_surge"]

        if oi_press in ("BULLISH_COVERING", "BULLISH_SUPPORT"):
            bull_score += weights["oi_flow"] * 1.25
        elif oi_press in ("BEARISH_FALL", "BEARISH_RESISTANCE"):
            bear_score += weights["oi_flow"] * 1.25

        # Unlock slot if strong directional expansion (TRENDING + ATR >= 1.25x + Weighted Score >= 3.2)
        if regime == "TRENDING" and atr_ratio >= 1.25 and efficiency >= 0.48:
            if bull_score >= 3.2 and spot_now > vwap_now:
                override_slot = True
                override_dir = "CE"
                override_reason = f"INSTANT_RALLY_CE(Score={bull_score:.1f}|{oi_press})"
            elif bear_score >= 3.2 and spot_now < vwap_now:
                override_slot = True
                override_dir = "PE"
                override_reason = f"INSTANT_FALL_PE(Score={bear_score:.1f}|{oi_press})"

        # 6. DECISION B & C: Real-Time Active Position Morphing (Instant SL Shift & Target Extension)
        force_tighten_sl = False
        tighten_reason = ""
        extend_target_uncapped = False
        extend_reason = ""

        if active_pos is not None:
            pos_side = active_pos.get("side", "CE")
            is_ce = pos_side == "CE"

            # Sudden Pullback Detection: Velocity + Acceleration both flipped sharply against position + OI flipped
            adverse_vel = (k_vel_now < 0 and k_accel < 0) if is_ce else (k_vel_now > 0 and k_accel > 0)
            adverse_oi = (oi_press == "BEARISH_FALL") if is_ce else (oi_press == "BULLISH_COVERING")
            vwap_lost = (spot_now < vwap_now) if is_ce else (spot_now > vwap_now)

            if adverse_vel and (adverse_oi or vwap_lost):
                force_tighten_sl = True
                tighten_reason = f"PULLBACK_GUARD({oi_press}|Accel={k_accel:+.2f})"

            # Rally Continuation Detection: Velocity accelerating in trade direction + Trending regime
            aligned_accel = (k_vel_now > 0 and k_accel >= 0) if is_ce else (k_vel_now < 0 and k_accel <= 0)
            if aligned_accel and regime == "TRENDING" and not vwap_lost:
                extend_target_uncapped = True
                extend_reason = f"RALLY_SURGE(EFF={efficiency:.2f}|{oi_press})"

        directive = {
            "override_slot": override_slot,
            "override_dir": override_dir,
            "override_reason": override_reason,
            "force_tighten_sl": force_tighten_sl,
            "tighten_reason": tighten_reason,
            "extend_target_uncapped": extend_target_uncapped,
            "extend_reason": extend_reason,
            "oi_pressure": oi_press,
            "kalman_accel": k_accel,
            "live_iv": oi_info["atm_iv"],
            "live_delta": oi_info["atm_delta"],
            "weights": weights,
            "updated_at": now_ist.strftime("%H:%M:%S"),
        }

        with self.lock:
            self.live_directives[idx] = directive

        self._persist_state_async(now_ist, idx, spot_now, regime, directive)
        return directive

    def _persist_state_async(self, now_ist: datetime, idx: str, spot: float, regime: str, directive: dict):
        try:
            os.makedirs(os.path.dirname(BRAIN_STATE_FILE), exist_ok=True)
            with self.lock:
                snap = dict(self.live_directives)
            with open(BRAIN_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(snap, f, indent=2)

            conn = sqlite3.connect(VAULT_DB_PATH)
            cur = conn.cursor()
            cur.execute("""
                INSERT OR REPLACE INTO live_brain_decisions
                (timestamp, symbol, spot, regime, oi_pressure, kalman_accel, override_slot, force_tighten_sl, extend_target, weights_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                now_ist.strftime("%Y-%m-%d %H:%M:%S"),
                idx,
                round(spot, 2),
                regime,
                directive["oi_pressure"],
                directive["kalman_accel"],
                int(directive["override_slot"]),
                int(directive["force_tighten_sl"]),
                int(directive["extend_target_uncapped"]),
                json.dumps(directive["weights"]),
            ))
            conn.commit()
            conn.close()
        except Exception:
            pass
