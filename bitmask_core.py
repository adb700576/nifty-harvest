import os
import json
import math
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))

# ==============================================================================
# 1. BITMASK SWITCHBOARD (8 INDEPENDENT TRADING AGENT GENES)
# ==============================================================================
BIT_CHOP_FILTER    = 1 << 0   # 1   (0b00000001): Block entry during VWAP whipsaw/flat chop
BIT_1R_C2C_LOCK    = 1 << 1   # 2   (0b00000010): Lock slippage-covered C2C SL once 1.0R is hit
BIT_WAVE2_TURBO    = 1 << 2   # 4   (0b00000100): Expand target to 1:3.5R when Fuel >= 70%
BIT_GR4_TIGHT_SL   = 1 << 3   # 8   (0b00001000): Index Opt only: tighten SL to 0.70R after 180s if stalled
BIT_OPP_ARM_EXIT   = 1 << 4   # 16  (0b00010000): Exit active trade on decisive opposite VWAP ARM
BIT_KALMAN_SMOOTH  = 1 << 5   # 32  (0b00100000): Use 1D Kalman Filter to filter noise & confirm trend
BIT_UNCAPPED_RALLY = 1 << 6   # 64  (0b01000000): Remove 1:3.5R / +65% hard cap in Trending regime (catch 300pt+ rallies)
BIT_REGIME_GUARD   = 1 << 7   # 128 (0b10000000): Auto-block entries when HMM/ATR regime is DEAD_CHOP

# Proven Default Masks (Baseline V3 + Kalman + Regime Guard; Uncapped auto-activates in strong trends)
DEFAULT_INDEX_MASK = (
    BIT_CHOP_FILTER
    | BIT_1R_C2C_LOCK
    | BIT_WAVE2_TURBO
    | BIT_GR4_TIGHT_SL
    | BIT_OPP_ARM_EXIT
    | BIT_KALMAN_SMOOTH
    | BIT_REGIME_GUARD
)  # 191 (0b10111111)

DEFAULT_MCX_MASK = (
    BIT_CHOP_FILTER
    | BIT_1R_C2C_LOCK
    | BIT_WAVE2_TURBO
    | BIT_OPP_ARM_EXIT
    | BIT_KALMAN_SMOOTH
    | BIT_REGIME_GUARD
)  # 183 (0b10110111)

BIT_NAMES = {
    BIT_CHOP_FILTER:    "CHOP_FILTER",
    BIT_1R_C2C_LOCK:    "1R_C2C_LOCK",
    BIT_WAVE2_TURBO:    "WAVE2_TURBO",
    BIT_GR4_TIGHT_SL:   "GR4_TIGHT_SL",
    BIT_OPP_ARM_EXIT:   "OPP_ARM_EXIT",
    BIT_KALMAN_SMOOTH:  "KALMAN_SMOOTH",
    BIT_UNCAPPED_RALLY: "UNCAPPED_RALLY",
    BIT_REGIME_GUARD:   "REGIME_GUARD",
}

PROFILES_FILE = "live_journal/symbol_profiles.json"

# ==============================================================================
# 1B. OPTION CHAIN REVERSAL DNA BITMASKS (MINED FROM 09:20-15:10 IST VAULT DATA)
# ==============================================================================
OPT_BIT_CALL_WRITING   = 1 << 0   # 0x01: Fresh Call Writing (Bearish resistance)
OPT_BIT_PUT_WRITING    = 1 << 1   # 0x02: Fresh Put Writing (Bullish support)
OPT_BIT_CALL_COVERING  = 1 << 2   # 0x04: Call Short Covering (Upward squeeze)
OPT_BIT_PUT_COVERING   = 1 << 3   # 0x08: Put Short Covering (Downward breakdown)
OPT_BIT_PCR_RISING     = 1 << 4   # 0x10: PCR Delta >= +0.004
OPT_BIT_PCR_FALLING    = 1 << 5   # 0x20: PCR Delta <= -0.004
OPT_BIT_PUT_OI_SURGE   = 1 << 6   # 0x40: Put OI step surge > 50k
OPT_BIT_CALL_OI_SURGE  = 1 << 7   # 0x80: Call OI step surge > 50k

# High-conviction directional signatures discovered in forensic 1m testing
BULLISH_WINNING_MASKS = {0x24, 0x42, 0x44, 0x51, 0x54, 0x56, 0x96}
BEARISH_WINNING_MASKS = {0x61, 0x12, 0xe0, 0x16, 0x29, 0x90, 0x91, 0xd1}
WEAK_UNWIND_NOISE_MASKS = {0x00, 0x04, 0x08}


def encode_option_chain_bitmask(
    ce_chg_oi: float,
    pe_chg_oi: float,
    pcr_delta: float,
    ce_oi_step: float = 0.0,
    pe_oi_step: float = 0.0,
    ce_px_chg: float = 0.0,
    pe_px_chg: float = 0.0,
) -> dict:
    """
    Encodes live Option Chain OI changes, PCR velocity, and OI step surges into an
    8-bit Hex Bitmask and returns directional confirmation ('BULL_CONFIRMED',
    'BEAR_CONFIRMED', 'NOISE_UNWIND', or 'NEUTRAL').
    """
    bm = 0
    if ce_chg_oi > 0 and ce_px_chg <= 0:
        bm |= OPT_BIT_CALL_WRITING
    if pe_chg_oi > 0 and pe_px_chg <= 0:
        bm |= OPT_BIT_PUT_WRITING
    if ce_chg_oi < 0 and ce_px_chg >= 0:
        bm |= OPT_BIT_CALL_COVERING
    if pe_chg_oi < 0 and pe_px_chg >= 0:
        bm |= OPT_BIT_PUT_COVERING
    if pcr_delta >= 0.004:
        bm |= OPT_BIT_PCR_RISING
    if pcr_delta <= -0.004:
        bm |= OPT_BIT_PCR_FALLING
    if pe_oi_step > 50000:
        bm |= OPT_BIT_PUT_OI_SURGE
    if ce_oi_step > 50000:
        bm |= OPT_BIT_CALL_OI_SURGE

    if bm in BULLISH_WINNING_MASKS:
        bias = "BULL_CONFIRMED"
        score_boost = 15
    elif bm in BEARISH_WINNING_MASKS:
        bias = "BEAR_CONFIRMED"
        score_boost = 15
    elif bm in WEAK_UNWIND_NOISE_MASKS:
        bias = "NOISE_UNWIND"
        score_boost = -10
    else:
        bias = "NEUTRAL"
        score_boost = 0

    return {
        "mask_int": bm,
        "mask_hex": hex(bm),
        "bias": bias,
        "score_boost": score_boost,
    }


def has_bit(mask: int, bit: int) -> bool:
    return (int(mask) & int(bit)) != 0


def decode_bitmask(mask: int) -> str:
    active = [name for bit, name in BIT_NAMES.items() if has_bit(mask, bit)]
    return f"0b{int(mask):08b} ({int(mask)}) -> [{', '.join(active)}]"


# ==============================================================================
# 2. ZERO-LAG 1D KALMAN FILTER (PRICE + VELOCITY RADAR)
# ==============================================================================
class KalmanPriceRadar:
    """
    2-State (Position + Velocity) 1D Kalman Filter.
    Filters out sudden market noise/spikes while tracking true intraday trend velocity
    with near-zero lag compared to EMA/VWAP.
    """

    def __init__(self, process_noise: float = 0.015, measurement_noise: float = 0.35):
        self.q = float(process_noise)
        self.r = float(measurement_noise)
        self.x = None          # [filtered_price, velocity]
        self.P = np.eye(2)     # Covariance matrix

    def update(self, measurement: float) -> tuple:
        z = float(measurement)
        if self.x is None:
            self.x = np.array([z, 0.0], dtype=np.float64)
            self.P = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float64)
            return z, 0.0

        # State transition (dt = 1 step)
        F = np.array([[1.0, 1.0], [0.0, 1.0]], dtype=np.float64)
        H = np.array([[1.0, 0.0]], dtype=np.float64)
        Q = np.array([[self.q, 0.0], [0.0, self.q * 0.5]], dtype=np.float64)
        R = np.array([[self.r]], dtype=np.float64)

        # Predict
        x_pred = F @ self.x
        P_pred = F @ self.P @ F.T + Q

        # Update
        y = z - (H @ x_pred)[0]
        S = (H @ P_pred @ H.T)[0, 0] + R[0, 0]
        K = (P_pred @ H.T)[:, 0] / max(S, 1e-9)

        self.x = x_pred + K * y
        self.P = (np.eye(2) - np.outer(K, H)) @ P_pred
        return float(self.x[0]), float(self.x[1])


def compute_kalman_series(closes: np.ndarray, process_noise: float = 0.015, measurement_noise: float = 0.35) -> tuple:
    n = len(closes)
    k_price = np.zeros(n, dtype=np.float64)
    k_vel = np.zeros(n, dtype=np.float64)
    radar = KalmanPriceRadar(process_noise=process_noise, measurement_noise=measurement_noise)
    for i in range(n):
        p, v = radar.update(closes[i])
        k_price[i] = p
        k_vel[i] = v
    return k_price, k_vel


# ==============================================================================
# 3. MARKET REGIME DETECTOR (TRENDING vs NORMAL vs DEAD_CHOP)
# ==============================================================================
def detect_market_regime(df_tf: pd.DataFrame, is_mcx: bool = False) -> dict:
    """
    Classifies live market weather into:
      - TRENDING  : Strong directional expansion (unlocks BIT_UNCAPPED_RALLY)
      - NORMAL    : Standard balanced intraday movement
      - DEAD_CHOP : Low range + frequent VWAP crosses (blocks new entries if BIT_REGIME_GUARD is ON)
    """
    if df_tf is None or len(df_tf) < 6:
        return {"regime": "NORMAL", "efficiency": 0.50, "atr_ratio": 1.0, "reason": "WARMUP"}

    lookback = 8 if is_mcx else 12
    sub = df_tf.iloc[-lookback:].copy()
    closes = sub["close"].to_numpy(dtype=np.float64)
    highs = sub["high"].to_numpy(dtype=np.float64)
    lows = sub["low"].to_numpy(dtype=np.float64)
    vwaps = sub["vwap"].to_numpy(dtype=np.float64)

    # Kaufman Efficiency Ratio (Net displacement / Total path length)
    net_move = abs(closes[-1] - closes[0])
    step_moves = np.sum(np.abs(np.diff(closes)))
    efficiency = float(net_move / max(step_moves, 1e-6))

    # Volatility expansion ratio (recent range vs rolling ATR)
    atr_now = float(sub["atr14"].iloc[-1]) if "atr14" in sub.columns else float(np.mean(highs - lows))
    atr_base = float(df_tf["atr14"].rolling(20, min_periods=1).mean().iloc[-1]) if "atr14" in df_tf.columns else atr_now
    atr_ratio = float(atr_now / max(atr_base, 1e-6))

    # VWAP flip frequency
    above = (closes > vwaps).astype(int)
    flips = int(np.sum(np.abs(np.diff(above))))

    if efficiency >= 0.45 and atr_ratio >= 1.15 and flips <= 1:
        return {
            "regime": "TRENDING",
            "efficiency": round(efficiency, 3),
            "atr_ratio": round(atr_ratio, 2),
            "reason": f"EFF={efficiency:.2f}|ATR={atr_ratio:.1f}x",
        }

    if efficiency <= 0.16 and flips >= 3:
        return {
            "regime": "DEAD_CHOP",
            "efficiency": round(efficiency, 3),
            "atr_ratio": round(atr_ratio, 2),
            "reason": f"EFF={efficiency:.2f}|FLIPS={flips}",
        }

    return {
        "regime": "NORMAL",
        "efficiency": round(efficiency, 3),
        "atr_ratio": round(atr_ratio, 2),
        "reason": f"EFF={efficiency:.2f}",
    }


# ==============================================================================
# 4. UNCAPPED RALLY RATCHET ENGINE (CATCHES 200-300+ PT JACKPOT MOVES)
# ==============================================================================
def apply_uncapped_rally_ratchet(
    pos: dict,
    spot_ltp: float,
    opt_ltp: float,
    fuel_score: int,
    k_vel: float,
    regime: str,
    round_fn,
) -> bool:
    """
    When BIT_UNCAPPED_RALLY is active (either permanently learned for the symbol
    or dynamically activated by TRENDING regime + high fuel):
      - Removes the 1:3.5R spot target ceiling (pushes target to 1:10R).
      - Trails SL tightly behind peak progress (70% -> 84% profit lock) so big
        one-sided rallies (100 -> 300+) run unhindered until momentum truly breaks.
    """
    is_ce_dir = pos["side"] == "CE"
    tick_sz = float(pos.get("tick_size", 0.05))
    sp_entry = float(pos.get("spot_entry", 0.0))
    sp_risk = max(float(pos.get("spot_risk", 1.0)), tick_sz)
    sp_sl = float(pos.get("spot_sl", 0.0))
    sp_tgt = float(pos.get("spot_target", 0.0))

    sp_gain = (spot_ltp - sp_entry) if is_ce_dir else (sp_entry - spot_ltp)
    sp_r_now = sp_gain / sp_risk

    if sp_r_now < 1.50:
        return False

    # Confirm trend velocity is still aligned (Kalman velocity)
    vel_aligned = (k_vel >= 0) if is_ce_dir else (k_vel <= 0)
    if not vel_aligned and fuel_score < 60:
        return False

    changed = False

    # Expand target ceiling to 1:10R so the agent never exits early on a hard cap
    uncapped_tgt = round_fn(
        (sp_entry + 10.0 * sp_risk) if is_ce_dir else (sp_entry - 10.0 * sp_risk),
        tick_sz,
    )
    if (is_ce_dir and uncapped_tgt > sp_tgt) or (not is_ce_dir and uncapped_tgt < sp_tgt):
        pos["spot_target"] = uncapped_tgt
        pos["uncapped_active"] = True
        changed = True

    # Progressive profit lock: 70% at 1.5R+, 78% at 3.0R+, 84% at 5.0R+
    if sp_r_now >= 5.0:
        lock_ratio = 0.84
    elif sp_r_now >= 3.0:
        lock_ratio = 0.78
    else:
        lock_ratio = 0.70

    ratchet_sl = round_fn(
        (sp_entry + lock_ratio * sp_gain) if is_ce_dir else (sp_entry - lock_ratio * sp_gain),
        tick_sz,
    )
    if (is_ce_dir and ratchet_sl > sp_sl) or (not is_ce_dir and ratchet_sl < sp_sl):
        pos["spot_sl"] = ratchet_sl
        pos["trail_stage"] = f"JACKPOT-TRAIL({int(lock_ratio*100)}%)"
        changed = True

    return changed


# ==============================================================================
# 5. AGENT PERSISTENT MEMORY (SYMBOL BITMASK PROFILES)
# ==============================================================================
def load_symbol_profiles(symbols_cfg: dict) -> dict:
    """
    Loads learned per-symbol Bitmask configurations from local JSON memory
    (which is synced with Google Sheets & auto-updated by eod_self_learner.py).
    """
    profiles = {}
    if os.path.isfile(PROFILES_FILE):
        try:
            with open(PROFILES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                profiles = data
        except Exception:
            profiles = {}

    updated = False
    for sym, cfg in symbols_cfg.items():
        if sym not in profiles:
            is_mcx = cfg.get("type") == "MCX_FUT"
            default_m = DEFAULT_MCX_MASK if is_mcx else DEFAULT_INDEX_MASK
            profiles[sym] = {
                "mask": default_m,
                "reason": "DEFAULT_V4_BASELINE",
                "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M"),
                "confidence_trades": 0,
            }
            updated = True

    if updated:
        save_symbol_profiles(profiles)
    return profiles


def save_symbol_profiles(profiles: dict):
    os.makedirs(os.path.dirname(PROFILES_FILE), exist_ok=True)
    try:
        with open(PROFILES_FILE, "w", encoding="utf-8") as f:
            json.dump(profiles, f, indent=2)
    except Exception:
        pass
