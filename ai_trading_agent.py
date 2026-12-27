# ==============================================================================
# FILE: ai_trading_agent.py (V2 - TICK-BY-TICK CAPTURE & SELF-LEARNING BRAIN)
# Architecture:
#   1) Captures EVERY WS V3 Tick (LTP, ATP, OI, VTT, TBQ, TSQ, Delta, IV)
#   2) Computes Tick Velocity & Order-Flow Imbalance (Buyers vs Sellers)
#   3) Self-Decision: Approves/Blocks entries, Holds full rally till 3:15 PM,
#      Exits immediately if price stalls & order-flow flips
#   4) Self-Learning: Stores every trade context in ai_memory.json and
#      auto-tunes entry weights & stagnation timers after every trade / EOD
# ==============================================================================
import os
import csv
import json
import time
import threading
import logging
from collections import deque
from datetime import datetime
import numpy as np
import pandas as pd

log = logging.getLogger("AI_TRADING_AGENT_V2")

MEMORY_FILE = "live_journal/ai_memory.json"
TICK_DIR    = "live_journal/ticks"


class AITradingAgent:
    def __init__(self, paper_mode: bool = True):
        self.paper_mode = paper_mode
        self._lock = threading.Lock()

        # Tick-by-tick ring buffer per symbol (last 300 ticks in RAM for instant analysis)
        self.tick_windows = {}       # sym -> deque of tick dicts
        self.csv_buffer = []         # buffered rows flushed to disk every 10s
        self.last_flush_ts = time.time()

        # Active trade timers & metadata for learning
        self.active_meta = {}        # sym -> {"entry_ts", "regime", "flow", "score", "max_r"}
        self.daily_losses = {}       # sym -> consecutive SL hits today
        self.last_date_str = ""

        # Self-Learning Memory (Auto-updated from real trade outcomes)
        self.memory = {
            "total_trades_learned": 0,
            "min_entry_score": 65,
            "stagnation_minutes": 18,
            "regime_weights": {"TRENDING": 20, "PULLBACK": 10, "CONSOLIDATED": -25},
            "regime_stats": {
                "TRENDING": {"wins": 0, "losses": 0, "net_pnl": 0.0},
                "PULLBACK": {"wins": 0, "losses": 0, "net_pnl": 0.0},
                "CONSOLIDATED": {"wins": 0, "losses": 0, "net_pnl": 0.0},
            },
            "trade_history": [],
        }
        self._load_memory()

    # --------------------------------------------------------------------------
    # 1. MEMORY PERSISTENCE (SELF-LEARNING STORAGE)
    # --------------------------------------------------------------------------
    def _load_memory(self):
        if not os.path.isfile(MEMORY_FILE):
            return
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            self.memory.update(data)
            log.info(
                f"[AI MEMORY LOADED] Learned={self.memory.get('total_trades_learned', 0)} trades | "
                f"MinScore={self.memory.get('min_entry_score')} | "
                f"Weights={self.memory.get('regime_weights')}"
            )
        except Exception as e:
            log.warning(f"[AI MEMORY] Load warning: {e}")

    def _save_memory(self):
        try:
            os.makedirs(os.path.dirname(MEMORY_FILE), exist_ok=True)
            tmp = MEMORY_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.memory, f, indent=2)
            os.replace(tmp, MEMORY_FILE)
        except Exception as e:
            log.warning(f"[AI MEMORY] Save warning: {e}")

    def _reset_if_new_day(self, now_ist: datetime):
        d = now_ist.strftime("%Y-%m-%d")
        if d != self.last_date_str:
            self.last_date_str = d
            self.daily_losses.clear()
            self.active_meta.clear()

    # --------------------------------------------------------------------------
    # 2. TICK-BY-TICK CAPTURE & DISK FLUSH
    # --------------------------------------------------------------------------
    def on_tick(self, instrument_key: str, tick: dict):
        """Called directly from upstox_ws_v3.py on EVERY live WebSocket tick."""
        ltp = float(tick.get("ltp") or 0.0)
        if ltp <= 0:
            return
        now_ts = time.time()
        norm_k = instrument_key.replace(":", "|")
        rec = {
            "ts": round(now_ts, 3),
            "key": norm_k,
            "ltp": ltp,
            "atp": float(tick.get("atp") or 0.0),
            "oi": float(tick.get("oi") or 0.0),
            "vtt": float(tick.get("vtt") or 0.0),
            "tbq": float(tick.get("tbq") or 0.0),
            "tsq": float(tick.get("tsq") or 0.0),
            "delta": float(tick.get("delta") or 0.0),
            "iv": float(tick.get("iv") or 0.0),
        }

        with self._lock:
            if norm_k not in self.tick_windows:
                self.tick_windows[norm_k] = deque(maxlen=300)
            self.tick_windows[norm_k].append(rec)
            self.csv_buffer.append(rec)

            # Flush tick buffer to CSV every 10 seconds
            if (now_ts - self.last_flush_ts) >= 10.0 and self.csv_buffer:
                rows = list(self.csv_buffer)
                self.csv_buffer.clear()
                self.last_flush_ts = now_ts
                threading.Thread(target=self._flush_ticks_csv, args=(rows,), daemon=True).start()

    @staticmethod
    def _flush_ticks_csv(rows: list):
        try:
            os.makedirs(TICK_DIR, exist_ok=True)
            fpath = os.path.join(TICK_DIR, f"ticks_{datetime.now().strftime('%Y-%m-%d')}.csv")
            write_hdr = not os.path.isfile(fpath)
            with open(fpath, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["ts", "key", "ltp", "atp", "oi", "vtt", "tbq", "tsq", "delta", "iv"])
                if write_hdr:
                    w.writeheader()
                w.writerows(rows)
        except Exception:
            pass

    # --------------------------------------------------------------------------
    # 3. LIVE TICK VELOCITY & ORDER-FLOW IMBALANCE ANALYSIS
    # --------------------------------------------------------------------------
    def analyze_tick_flow(self, instrument_key: str) -> dict:
        """Analyzes recent tick window for speed (velocity) and Buy/Sell pressure."""
        nk = instrument_key.replace(":", "|")
        with self._lock:
            win = list(self.tick_windows.get(nk, []))
        if len(win) < 5:
            return {"velocity": 0.0, "flow_ratio": 1.0, "oi_trend": 0.0, "state": "INSUFFICIENT"}

        t_old, t_new = win[0], win[-1]
        dt = max(t_new["ts"] - t_old["ts"], 1.0)
        velocity = (t_new["ltp"] - t_old["ltp"]) / dt          # price pts/sec
        tbq = t_new["tbq"]
        tsq = t_new["tsq"]
        flow_ratio = round(tbq / max(tsq, 1.0), 2) if (tbq > 0 or tsq > 0) else 1.0
        oi_trend = t_new["oi"] - t_old["oi"]

        if flow_ratio >= 1.35 and velocity > 0:
            state = "STRONG_BUY_FLOW"
        elif flow_ratio <= 0.70 and velocity < 0:
            state = "STRONG_SELL_FLOW"
        elif abs(velocity) < 0.02:
            state = "STALLED"
        else:
            state = "NEUTRAL"

        return {"velocity": round(velocity, 3), "flow_ratio": flow_ratio, "oi_trend": oi_trend, "state": state}

    # --------------------------------------------------------------------------
    # 4. SELF-DECISION: ENTRY SCORING & REGIME DETECTION
    # --------------------------------------------------------------------------
    def detect_market_regime(self, b5_df: pd.DataFrame) -> dict:
        if b5_df is None or len(b5_df) < 10:
            return {"regime": "PULLBACK", "trend_dir": "FLAT", "adx": 18.0}

        c, h, l = b5_df["close"], b5_df["high"], b5_df["low"]
        tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
        up_m, dn_m = h.diff(), -l.diff()
        p_di = 100.0 * pd.Series(np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0), index=b5_df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr.replace(0, np.nan)
        m_di = 100.0 * pd.Series(np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0), index=b5_df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr.replace(0, np.nan)
        adx = (100.0 * (p_di - m_di).abs() / (p_di + m_di).replace(0, np.nan)).ewm(alpha=1 / 14, adjust=False).mean()
        last_adx = float(adx.iloc[-1]) if pd.notna(adx.iloc[-1]) else 15.0

        cur_atr = float(atr.iloc[-1]) if pd.notna(atr.iloc[-1]) else 1.0
        avg_atr = float(atr.tail(15).mean()) if len(atr) >= 15 else cur_atr
        atr_ratio = cur_atr / max(avg_atr, 0.01)

        vwap_slope = float(b5_df["vwap"].iloc[-1] - b5_df["vwap"].iloc[-4]) if ("vwap" in b5_df.columns and len(b5_df) >= 5) else 0.0
        trend_dir = "BULL" if vwap_slope > 0 else ("BEAR" if vwap_slope < 0 else "FLAT")

        if last_adx >= 24.0 and atr_ratio >= 0.90:
            regime = "TRENDING"
        elif last_adx < 18.0 and atr_ratio < 0.85:
            regime = "CONSOLIDATED"
        else:
            regime = "PULLBACK"

        return {"regime": regime, "trend_dir": trend_dir, "adx": round(last_adx, 1)}

    def evaluate_entry(self, sym: str, side: str, b5_df: pd.DataFrame, fut_key: str, oi_chg: float, now_ist: datetime) -> tuple:
        self._reset_if_new_day(now_ist)
        if int(self.daily_losses.get(sym, 0)) >= 2:
            return False, 0, False, "AI_DAILY_LOSS_LOCK (2 SL hit)"

        reg = self.detect_market_regime(b5_df)
        flow = self.analyze_tick_flow(fut_key)
        rw = self.memory.get("regime_weights", {"TRENDING": 20, "PULLBACK": 10, "CONSOLIDATED": -25})

        score = 50 + int(rw.get(reg["regime"], 0))
        if (side == "CE" and reg["trend_dir"] == "BULL") or (side == "PE" and reg["trend_dir"] == "BEAR"):
            score += 15
        else:
            score -= 10
        if oi_chg > 0:
            score += 15
        if (side == "CE" and flow["state"] == "STRONG_BUY_FLOW") or (side == "PE" and flow["state"] == "STRONG_SELL_FLOW"):
            score += 10
        elif flow["state"] == "STALLED":
            score -= 10

        score = max(0, min(100, score))
        min_req = int(self.memory.get("min_entry_score", 65))
        approved = score >= min_req
        extend_rally = (score >= 75 and reg["regime"] == "TRENDING")

        if approved:
            self.active_meta[sym] = {
                "entry_ts": now_ist.timestamp(),
                "regime": reg["regime"],
                "flow_state": flow["state"],
                "score": score,
                "max_r": 0.0,
            }
        reason = f"Reg={reg['regime']} | ADX={reg['adx']} | Flow={flow['state']}({flow['flow_ratio']}) | Score={score}/{min_req}"
        return approved, score, extend_rally, reason

    # --------------------------------------------------------------------------
    # 5. TICK-BY-TICK ACTIVE TRADE MANAGEMENT (HOLD RALLY / EXIT ON STALL)
    # --------------------------------------------------------------------------
    def manage_active_trade(self, sym: str, pos: dict, spot_ltp: float, fut_key: str, now_ist: datetime, b5_df: pd.DataFrame) -> dict:
        self._reset_if_new_day(now_ist)
        side = pos["side"]
        entry = float(pos["spot_entry"])
        risk = max(abs(entry - float(pos["spot_sl"])), 1.0)
        cur_sl = float(pos["current_sl"])

        meta = self.active_meta.setdefault(sym, {"entry_ts": now_ist.timestamp(), "regime": "PULLBACK", "score": 65, "max_r": 0.0})
        elapsed_min = (now_ist.timestamp() - meta["entry_ts"]) / 60.0
        move_pts = (entry - spot_ltp) if side == "PE" else (spot_ltp - entry)
        cur_r = move_pts / risk
        meta["max_r"] = max(meta.get("max_r", 0.0), cur_r)

        flow = self.analyze_tick_flow(fut_key)
        stag_limit = float(self.memory.get("stagnation_minutes", 18))

        # A) Immediate Exit if price stalls AND order-flow fails to support the trade
        if elapsed_min >= stag_limit and cur_r < 0.25 and not pos.get("trailed"):
            return {
                "action": "EXIT_STAGNATION",
                "new_sl": cur_sl,
                "reason": f"AI_STALL_EXIT ({int(elapsed_min)}m | {cur_r:.2f}R | Flow={flow['state']})",
            }

        # B) Reverse Order-Flow Protection after 1.0R+ profit
        if cur_r >= 1.2 and (
            (side == "CE" and flow["state"] == "STRONG_SELL_FLOW") or
            (side == "PE" and flow["state"] == "STRONG_BUY_FLOW")
        ):
            tight_sl = spot_ltp - (0.3 * risk) if side == "CE" else spot_ltp + (0.3 * risk)
            if (side == "CE" and tight_sl > cur_sl) or (side == "PE" and tight_sl < cur_sl):
                return {"action": "TRAIL_SL", "new_sl": tight_sl, "reason": f"AI_FLOW_FLIP_TIGHT_SL ({flow['state']})"}

        # C) Dynamic Rally Trailing SL (Hold strong trends up to 3:15 PM)
        if cur_r >= 1.5 and b5_df is not None and len(b5_df) >= 3:
            last_low = float(b5_df["low_spot"].iloc[-2]) if "low_spot" in b5_df.columns else float(b5_df["low"].iloc[-2])
            last_high = float(b5_df["high_spot"].iloc[-2]) if "high_spot" in b5_df.columns else float(b5_df["high"].iloc[-2])
            if side == "CE" and last_low > cur_sl:
                return {"action": "TRAIL_SL", "new_sl": last_low, "reason": f"AI_RALLY_TRAIL ({cur_r:.1f}R)"}
            if side == "PE" and last_high < cur_sl:
                return {"action": "TRAIL_SL", "new_sl": last_high, "reason": f"AI_RALLY_TRAIL ({cur_r:.1f}R)"}

        return {"action": "HOLD", "new_sl": cur_sl, "reason": f"HOLD ({cur_r:.2f}R | {flow['state']})"}

    # --------------------------------------------------------------------------
    # 6. TRUE SELF-LEARNING (AUTO-TUNES WEIGHTS AFTER EVERY TRADE)
    # --------------------------------------------------------------------------
    def learn_from_trade(self, sym: str, net_pnl: float, exit_reason: str):
        meta = self.active_meta.pop(sym, {"regime": "PULLBACK", "score": 65, "max_r": 0.0})
        regime = meta.get("regime", "PULLBACK")

        if net_pnl < 0:
            self.daily_losses[sym] = int(self.daily_losses.get(sym, 0)) + 1
        else:
            self.daily_losses[sym] = 0

        # Update regime performance stats
        st = self.memory["regime_stats"].setdefault(regime, {"wins": 0, "losses": 0, "net_pnl": 0.0})
        if net_pnl > 0:
            st["wins"] += 1
        elif net_pnl < 0:
            st["losses"] += 1
        st["net_pnl"] = round(st["net_pnl"] + float(net_pnl), 2)

        # Auto-adjust weight for this regime (clamped safely)
        rw = self.memory["regime_weights"]
        if net_pnl > 0:
            rw[regime] = min(35, rw.get(regime, 0) + 2)
        elif net_pnl < 0:
            rw[regime] = max(-35, rw.get(regime, 0) - 3)

        # Auto-tune stagnation timer if it exits too early or loses on stalls
        if "STALL_EXIT" in str(exit_reason) and meta.get("max_r", 0.0) < 0.15:
            self.memory["stagnation_minutes"] = max(12, self.memory.get("stagnation_minutes", 18) - 1)

        self.memory["total_trades_learned"] = int(self.memory.get("total_trades_learned", 0)) + 1
        self.memory["trade_history"].append({
            "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "symbol": sym,
            "regime": regime,
            "score": meta.get("score", 0),
            "net_pnl": round(float(net_pnl), 2),
            "reason": exit_reason,
        })
        self.memory["trade_history"] = self.memory["trade_history"][-200:]  # keep last 200 trades
        self._save_memory()
        log.info(f"[AI LEARNED] {sym} ({regime}) Net=₹{net_pnl:+.2f} -> New Weight={rw[regime]}")
