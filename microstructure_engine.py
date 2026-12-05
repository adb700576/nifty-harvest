import os
import csv
import time
import threading
import requests
import numpy as np
import pandas as pd
from collections import deque
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
MICRO_LOG_FILE = "live_journal/microstructure_telemetry.csv"

# 16-Bit Master Microstructure + Order-Flow + SMC Switchboard (0 - 65535)
BIT_KALMAN_MTF        = 1 << 0    # 1: Tick/1m/3m/5m velocity alignment
BIT_CHOP_SWEEP        = 1 << 1    # 2: Kaufman Chop Filter + OI Liquidity Sweep
BIT_IV_GREEKS_GUARD   = 1 << 2    # 4: India VIX + Individual Option IV & Delta/Gamma guard
BIT_OI_QUADRANT_VWAP  = 1 << 3    # 8: 4-Quadrant OI (Short Covering/Long Build) + VWAP bands
BIT_BID_ASK_CVD       = 1 << 4    # 16: Orderbook Bid/Ask imbalance + Cumulative Volume Delta
BIT_ADAPTIVE_TRAIL    = 1 << 5    # 32: GEX/VIX-aware dynamic SL & Uncapped Rally lock
BIT_OI_WALL_GUARD     = 1 << 6    # 64: OI Support/Resistance Wall clearance
BIT_HH_HL_FRACTAL     = 1 << 7    # 128: Higher-High / Higher-Low structure on 3m/5m
BIT_AUTO_ROCKET_DIP   = 1 << 8    # 256: 30% Micro-Retrace Rocket Momentum entry
BIT_MTF_4LAYER_SYNC   = 1 << 9    # 512: Tick + 1m + 3m + 5m simultaneous trend sync
BIT_GEX_SQUEEZE_LOCK  = 1 << 10   # 1024: Gamma acceleration + Negative GEX rally lock
BIT_IV_SKEW_FILTER    = 1 << 11   # 2048: Put IV vs Call IV skew & VIX regime filter
BIT_SMC_CHOCH         = 1 << 12   # 4096: Change of Character (Trend Reversal Detection)
BIT_SMC_FVG           = 1 << 13   # 8192: Fair Value Gap (Imbalance Tap Confirmation)
BIT_SMC_ORDER_BLOCK   = 1 << 14   # 16384: Institutional Order Block Support/Resistance
BIT_SMC_ABSORPTION    = 1 << 15   # 32768: Volume Absorption / Iceberg + Premium/Discount Zone

DEFAULT_MICRO_MASK = 65535  # All 16 bits active (0b1111111111111111)
MIN_CONFLUENCE_SCORE = 45   # Anti-Paralysis Threshold: 45/100 points required to allow entry


class LiveMicrostructureEngine:
    """
    Anti-Paralysis 3-Gate + 100-Point Confluence Microstructure Engine:
    - Hard Gates (3): Block only clear traps (CHoCH reversal, Volume Absorption / Extreme Premium,
      or Direct Counter-OI / Low-Delta option).
    - Confluence Score (0-100): Aggregates 13 live Order-Flow, Greeks/IV, MTF, and SMC signals.
      Any combination scoring >= 45/100 triggers entry; >= 70/100 activates 1.25x wide rally trailing.
    """

    def __init__(self, access_token: str = "", min_score: int = MIN_CONFLUENCE_SCORE):
        self.access_token = access_token.strip()
        self.min_score = int(min_score)
        self.lock = threading.Lock()
        self.ticks = {}          # symbol -> deque of (ts_sec, ltp, vol, oi, bid_qty, ask_qty)
        self.cvd = {}            # symbol -> cumulative volume delta
        self.last_ltp = {}       # symbol -> last traded price
        self.day_high = {}       # symbol -> intraday high
        self.day_low = {}        # symbol -> intraday low
        self.vix_ltp = 14.0
        self.vix_chg_pct = 0.0
        self.greek_cache = {}    # option_key -> {iv, delta, gamma, theta, updated_ts}
        self.oi_walls = {}       # symbol -> {support, resistance, pcr, pcr_diff, oi_quadrant}
        self._last_log_min = {}

    def update_vix(self, ltp: float, chg_pct: float = 0.0):
        if ltp > 0:
            self.vix_ltp = float(ltp)
            self.vix_chg_pct = float(chg_pct)

    def on_tick(self, symbol: str, ltp: float, volume: float = 0.0, oi: float = 0.0,
                bid_qty: float = 0.0, ask_qty: float = 0.0, ts_sec: float = None):
        if ltp <= 0:
            return
        now = ts_sec or time.time()
        px = float(ltp)
        with self.lock:
            prev_px = self.last_ltp.get(symbol, px)
            delta_vol = volume if px > prev_px else (-volume if px < prev_px else 0.0)
            self.cvd[symbol] = self.cvd.get(symbol, 0.0) + delta_vol
            self.last_ltp[symbol] = px
            self.day_high[symbol] = max(self.day_high.get(symbol, px), px)
            self.day_low[symbol] = min(self.day_low.get(symbol, px), px)

            buf = self.ticks.setdefault(symbol, deque(maxlen=6000))
            buf.append((now, px, float(volume), float(oi), float(bid_qty), float(ask_qty)))

    def update_oi_snapshot(self, symbol: str, put_support: float, call_resistance: float,
                           pcr: float, pcr_diff: float, price_chg: float, oi_chg: float):
        if price_chg > 0 and oi_chg > 0:
            quad = "LONG_BUILDUP"
        elif price_chg > 0 and oi_chg < 0:
            quad = "SHORT_COVERING"
        elif price_chg < 0 and oi_chg > 0:
            quad = "SHORT_BUILDUP"
        else:
            quad = "LONG_UNWINDING"

        with self.lock:
            self.oi_walls[symbol] = {
                "support": float(put_support or 0.0),
                "resistance": float(call_resistance or 0.0),
                "pcr": float(pcr or 1.0),
                "pcr_diff": float(pcr_diff or 0.0),
                "oi_quadrant": quad,
            }

    def fetch_individual_option_greeks(self, option_keys: list) -> dict:
        if not self.access_token or not option_keys:
            return self.greek_cache
        now = time.time()
        stale = [k for k in option_keys if (now - self.greek_cache.get(k, {}).get("updated_ts", 0)) > 3.0]
        if not stale:
            return self.greek_cache

        try:
            url = "https://api.upstox.com/v3/market-quote/option-greek"
            headers = {"Accept": "application/json", "Authorization": f"Bearer {self.access_token}"}
            res = requests.get(url, headers=headers, params={"instrument_key": ",".join(stale[:40])}, timeout=5).json()
            for k, val in res.get("data", {}).items():
                self.greek_cache[k] = {
                    "iv": float(val.get("iv", 0.0) or 0.0),
                    "delta": float(val.get("delta", 0.0) or 0.0),
                    "gamma": float(val.get("gamma", 0.0) or 0.0),
                    "theta": float(val.get("theta", 0.0) or 0.0),
                    "updated_ts": now,
                }
        except Exception:
            pass
        return self.greek_cache

    def _build_resampled_bars(self, symbol: str, tf_sec: int) -> pd.DataFrame:
        with self.lock:
            raw = list(self.ticks.get(symbol, []))
        if len(raw) < 10:
            return pd.DataFrame()
        df = pd.DataFrame(raw, columns=["ts", "ltp", "vol", "oi", "bid", "ask"])
        df["bucket"] = (df["ts"] // tf_sec) * tf_sec
        return df.groupby("bucket").agg(
            open=("ltp", "first"),
            high=("ltp", "max"),
            low=("ltp", "min"),
            close=("ltp", "last"),
            volume=("vol", "sum"),
            oi=("oi", "last"),
            bid=("bid", "mean"),
            ask=("ask", "mean"),
        ).reset_index()

    def _detect_smc_features(self, bars: pd.DataFrame, spot_px: float, atr: float) -> dict:
        out = {
            "choch": "NONE",
            "fvg_tap": "NONE",
            "ob_zone": "NONE",
            "absorption": "NONE",
        }
        if len(bars) < 6 or atr <= 0:
            return out

        o = bars["open"].to_numpy()
        h = bars["high"].to_numpy()
        l = bars["low"].to_numpy()
        c = bars["close"].to_numpy()
        v = bars["volume"].to_numpy()

        # 1. CHoCH (Change of Character)
        prior_swing_low = float(np.min(l[-5:-1]))
        prior_swing_high = float(np.max(h[-5:-1]))
        if c[-1] < prior_swing_low and c[-2] >= prior_swing_low:
            out["choch"] = "BEARISH_CHOCH"
        elif c[-1] > prior_swing_high and c[-2] <= prior_swing_high:
            out["choch"] = "BULLISH_CHOCH"

        # 2. Fair Value Gap (FVG)
        for i in range(len(bars) - 3, max(len(bars) - 6, 0) - 1, -1):
            if i < 0:
                break
            if h[i] < l[i + 2] and (l[i + 2] - h[i]) >= (0.15 * atr):
                if h[i] <= spot_px <= l[i + 2] * 1.001:
                    out["fvg_tap"] = "BULL_FVG_TAP"
                    break
            if l[i] > h[i + 2] and (l[i] - h[i + 2]) >= (0.15 * atr):
                if h[i + 2] * 0.999 <= spot_px <= l[i]:
                    out["fvg_tap"] = "BEAR_FVG_TAP"
                    break

        # 3. Order Block (OB)
        for i in range(len(bars) - 2, max(len(bars) - 7, 0) - 1, -1):
            if i < 1:
                break
            if (h[i] - l[i]) >= (1.5 * atr):
                if c[i] > o[i] and c[i - 1] < o[i - 1] and l[i - 1] <= spot_px <= h[i - 1]:
                    out["ob_zone"] = "AT_BULL_OB"
                    break
                if c[i] < o[i] and c[i - 1] > o[i - 1] and l[i - 1] <= spot_px <= h[i - 1]:
                    out["ob_zone"] = "AT_BEAR_OB"
                    break

        # 4. Volume Absorption / Iceberg Wall
        avg_vol = max(float(np.mean(v[-6:-1])), 1.0)
        last_span = max(float(h[-1] - l[-1]), 1e-6)
        last_body_pct = (abs(float(c[-1] - o[-1])) / last_span) * 100.0
        if v[-1] >= (2.0 * avg_vol) and last_body_pct <= 30.0:
            close_pos = (c[-1] - l[-1]) / last_span
            out["absorption"] = "BEARISH_ABSORPTION" if close_pos < 0.45 else "BULLISH_ABSORPTION"

        return out

    def _compute_premium_discount_pct(self, symbol: str, spot_px: float) -> float:
        hi = self.day_high.get(symbol, spot_px)
        lo = self.day_low.get(symbol, spot_px)
        span = hi - lo
        if span <= 0:
            return 50.0
        return round(((spot_px - lo) / span) * 100.0, 1)

    def _check_hh_hl_structure(self, bars: pd.DataFrame, side: str) -> bool:
        if len(bars) < 4:
            return True
        h = bars["high"].to_numpy()
        l = bars["low"].to_numpy()
        if side in ("CE", "BUY"):
            return (h[-1] >= h[-2] or h[-2] >= h[-3]) and (min(l[-1], l[-2]) >= min(l[-3], l[-4]))
        return (l[-1] <= l[-2] or l[-2] <= l[-3]) and (max(h[-1], h[-2]) <= max(h[-3], h[-4]))

    def evaluate_signal(self, symbol: str, side: str, spot_px: float, atr_5m: float,
                        option_key: str = "", bitmask: int = DEFAULT_MICRO_MASK) -> dict:
        """
        Anti-Paralysis Evaluator:
        - Step 1: Check 3 Hard Safety Gates (CHoCH reversal, Volume Absorption/Extreme Zone, Counter-OI/Low-Delta).
        - Step 2: Sum Confluence Score (0-100) across active Bitmask tools.
          Score >= self.min_score (45) -> ALLOW ENTRY.
          Score >= 70 -> HIGH-CONVICTION RALLY (1.25x trailing SL buffer).
        """
        b1m = self._build_resampled_bars(symbol, 60)
        b3m = self._build_resampled_bars(symbol, 180)
        b5m = self._build_resampled_bars(symbol, 300)

        oi_info = self.oi_walls.get(symbol, {})
        quad = oi_info.get("oi_quadrant", "NEUTRAL")
        sup = oi_info.get("support", 0.0)
        res = oi_info.get("resistance", 0.0)
        pcr_diff = oi_info.get("pcr_diff", 0.0)
        greek = self.greek_cache.get(option_key, {})

        smc = self._detect_smc_features(b3m if not b3m.empty else b1m, spot_px, atr_5m)
        prem_disc_pct = self._compute_premium_discount_pct(symbol, spot_px)

        is_bull = side in ("CE", "BUY")
        hard_blocks = []
        boosts = []
        exit_warning = False
        score = 20  # Base score when primary 5m/15m setup already triggered

        # =====================================================================
        # PART A: 3 HARD SAFETY GATES (Only block genuine traps & reversals)
        # =====================================================================
        # Gate 1: SMC Change of Character (CHoCH)
        if bitmask & BIT_SMC_CHOCH:
            if is_bull and smc["choch"] == "BEARISH_CHOCH":
                hard_blocks.append("GATE1_BEARISH_CHOCH")
                exit_warning = True
            elif (not is_bull) and smc["choch"] == "BULLISH_CHOCH":
                hard_blocks.append("GATE1_BULLISH_CHOCH")
                exit_warning = True

        # Gate 2: Volume Absorption Trap & Extreme Chasing Zone
        if bitmask & BIT_SMC_ABSORPTION:
            if is_bull and smc["absorption"] == "BEARISH_ABSORPTION":
                hard_blocks.append("GATE2_BEARISH_ABSORPTION")
            elif (not is_bull) and smc["absorption"] == "BULLISH_ABSORPTION":
                hard_blocks.append("GATE2_BULLISH_ABSORPTION")
            if is_bull and prem_disc_pct >= 92.0 and quad != "SHORT_COVERING":
                hard_blocks.append(f"GATE2_EXTREME_TOP({prem_disc_pct}%)")
            elif (not is_bull) and prem_disc_pct <= 8.0 and quad != "LONG_UNWINDING":
                hard_blocks.append(f"GATE2_EXTREME_BOTTOM({prem_disc_pct}%)")

        # Gate 3: Direct Counter-OI Buildup or Ultra-Low Option Delta
        if bitmask & BIT_OI_QUADRANT_VWAP:
            if is_bull and quad == "SHORT_BUILDUP" and pcr_diff < -0.06:
                hard_blocks.append("GATE3_COUNTER_SHORT_BUILDUP")
            elif (not is_bull) and quad == "LONG_BUILDUP" and pcr_diff > 0.06:
                hard_blocks.append("GATE3_COUNTER_LONG_BUILDUP")

        if (bitmask & BIT_IV_GREEKS_GUARD) and greek:
            delta_abs = abs(greek.get("delta", 0.5))
            if 0 < delta_abs < 0.30:
                hard_blocks.append(f"GATE3_LOW_DELTA({delta_abs:.2f})")

        # =====================================================================
        # PART B: 100-POINT WEIGHTED CONFLUENCE SCORE (Prevents Analysis Paralysis)
        # =====================================================================
        # 1. Liquidity Sweep Detection (+20 pts)
        liquidity_sweep = False
        if (bitmask & BIT_CHOP_SWEEP) and not b1m.empty and len(b1m) >= 3 and sup > 0 and res > 0:
            if is_bull and b1m["low"].iloc[-2] < sup and b1m["close"].iloc[-1] > sup:
                liquidity_sweep = True
                score += 20
                boosts.append("PUT_WALL_LIQ_SWEEP(+20)")
            elif (not is_bull) and b1m["high"].iloc[-2] > res and b1m["close"].iloc[-1] < res:
                liquidity_sweep = True
                score += 20
                boosts.append("CALL_WALL_LIQ_SWEEP(+20)")

        # 2. 4-Quadrant OI & PCR Alignment (+20 pts)
        if bitmask & BIT_OI_QUADRANT_VWAP:
            if is_bull and quad in ("SHORT_COVERING", "LONG_BUILDUP"):
                score += 20
                boosts.append(f"{quad}(+20)")
            elif (not is_bull) and quad in ("SHORT_BUILDUP", "LONG_UNWINDING"):
                score += 20
                boosts.append(f"{quad}(+20)")
            elif quad == "NEUTRAL":
                score += 8  # Neutral OI gives partial credit so MCX/early morning isn't starved

        # 3. 3m HH-HL Fractal Alignment (+15 pts)
        if bitmask & BIT_HH_HL_FRACTAL:
            if b3m.empty or self._check_hh_hl_structure(b3m, side):
                score += 15
                boosts.append("3M_HH_HL(+15)")

        # 4. SMC FVG Tap or Order Block Support (+15 pts)
        if (bitmask & BIT_SMC_FVG) and (
            (is_bull and smc["fvg_tap"] == "BULL_FVG_TAP") or
            ((not is_bull) and smc["fvg_tap"] == "BEAR_FVG_TAP")
        ):
            score += 15
            boosts.append(f"{smc['fvg_tap']}(+15)")
        elif (bitmask & BIT_SMC_ORDER_BLOCK) and (
            (is_bull and smc["ob_zone"] == "AT_BULL_OB") or
            ((not is_bull) and smc["ob_zone"] == "AT_BEAR_OB")
        ):
            score += 15
            boosts.append(f"{smc['ob_zone']}(+15)")

        # 5. Orderbook Bid-Ask Ratio (+15 pts)
        if bitmask & BIT_BID_ASK_CVD:
            if b1m.empty:
                score += 8
            else:
                bid_m = float(b1m["bid"].iloc[-1])
                ask_m = float(b1m["ask"].iloc[-1])
                if bid_m > 0 and ask_m > 0:
                    ratio = bid_m / ask_m
                    if (is_bull and ratio >= 1.15) or ((not is_bull) and ratio <= 0.85):
                        score += 15
                        boosts.append(f"ORDERBOOK_FLOW({ratio:.2f})(+15)")
                else:
                    score += 8

        # 6. OI Wall Clearance & Individual IV/VIX Stability (+15 pts)
        wall_clear = True
        if (bitmask & BIT_OI_WALL_GUARD) and atr_5m > 0:
            if is_bull and res > spot_px and (res - spot_px) < (0.25 * atr_5m) and not liquidity_sweep:
                wall_clear = False
            elif (not is_bull) and sup > 0 and spot_px > sup and (spot_px - sup) < (0.25 * atr_5m) and not liquidity_sweep:
                wall_clear = False
        if wall_clear:
            score += 10
            boosts.append("OI_WALL_CLEAR(+10)")

        if (bitmask & BIT_IV_GREEKS_GUARD):
            ind_iv = greek.get("iv", 0.0)
            if ind_iv == 0.0 or not (ind_iv > 45.0 and self.vix_chg_pct < -3.0):
                score += 5
                boosts.append("IV_STABLE(+5)")

        score = min(score, 100)
        allow = (len(hard_blocks) == 0) and (score >= self.min_score)
        if len(hard_blocks) == 0 and score < self.min_score:
            hard_blocks.append(f"LOW_CONFLUENCE({score}/{self.min_score})")

        # High-conviction score (>= 70) widens trailing SL buffer by 1.25x to survive shakeouts
        sl_mult = 1.25 if score >= 70 else 1.0

        self._log_telemetry_once_per_min(
            symbol, spot_px, quad, pcr_diff, greek, smc, prem_disc_pct, score, allow, hard_blocks, boosts
        )

        return {
            "allow": allow,
            "score": score,
            "min_score": self.min_score,
            "exit_warning": exit_warning,
            "blocks": hard_blocks,
            "boosts": boosts,
            "oi_quadrant": quad,
            "liquidity_sweep": liquidity_sweep,
            "smc": smc,
            "prem_disc_pct": prem_disc_pct,
            "sl_multiplier": sl_mult,
            "vix": self.vix_ltp,
            "individual_iv": greek.get("iv", 0.0),
        }

    def _log_telemetry_once_per_min(self, symbol, spot, quad, pcr_diff, greek, smc,
                                    prem_disc_pct, score, allow, blocks, boosts):
        cur_min = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
        if self._last_log_min.get(symbol) == cur_min:
            return
        self._last_log_min[symbol] = cur_min
        os.makedirs("live_journal", exist_ok=True)
        write_hdr = not os.path.isfile(MICRO_LOG_FILE)
        try:
            with open(MICRO_LOG_FILE, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if write_hdr:
                    w.writerow([
                        "timestamp", "symbol", "spot", "vix", "oi_quadrant", "pcr_diff",
                        "opt_iv", "opt_delta", "choch", "fvg", "ob", "absorption",
                        "prem_disc_pct", "confluence_score", "allow", "blocks", "boosts"
                    ])
                w.writerow([
                    cur_min, symbol, round(spot, 2), round(self.vix_ltp, 2), quad, round(pcr_diff, 4),
                    round(greek.get("iv", 0.0), 2), round(greek.get("delta", 0.0), 3),
                    smc["choch"], smc["fvg_tap"], smc["ob_zone"], smc["absorption"],
                    prem_disc_pct, score, allow, "|".join(blocks), "|".join(boosts)
                ])
        except Exception:
            pass
