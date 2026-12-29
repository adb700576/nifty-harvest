# ==============================================================================
# MCX 12-BIT BALANCED SIDE-CAR ENGINE (DYNAMIC % SCALING + RESTART SAFE)
# Strategy : 1 Best BUY + 1 Best SELL per Commodity (10 Rules Total)
# Logic    : 8-Bit Technicals + PDH/PDL + Futures OI Buildup + Vol Surge + Pivot
# Risk     : Dynamic % on Notional Value (SL -0.20% | C2C +0.15% -> 0 | TP +0.35%)
# Safety   : Persistent JSON State (incl. Trailed SL) + Duplicate Symbol Lock + 60m Cooldown
#            + Universal Chop Skip & One-Way Trend Guard
# ==============================================================================
import os
import json
import math
import logging
from datetime import datetime
import numpy as np
import pandas as pd

log = logging.getLogger("MCX_12BIT_SIDECAR")

MCX_ENTRY_START = "09:15"
MCX_ENTRY_END   = "22:00"
MCX_EOD_EXIT    = "23:15"

STATE_FILE      = "live_journal/mcx_12bit_state.json"
COOLDOWN_SEC    = 3600     # 60 minutes cooldown after closing a trade on same symbol

# Universal Chop / One-Way Guard Thresholds
MCX_CHOP_VWAP_DIST_ATR_MIN = 0.35
MCX_CHOP_RANGE_ATR_MIN     = 0.85
MCX_ONE_WAY_DROP_PCT_MAX   = -4.0
MCX_ONE_WAY_RALLY_PCT_MIN  = 2.0

# Dynamic % Risk Management (Auto-scales for GOLD, CRUDEOIL, SILVER, COPPER, NG)
SL_PCT          = 0.0020   # -0.20% Stop Loss
TP_PCT          = 0.0035   # +0.35% Target Profit
C2C_PCT         = 0.0015   # +0.15% Peak -> Move SL to Cost-to-Cost (₹0)
TRAIL_START_PCT = 0.0025   # +0.25% Peak -> Start Trailing
TRAIL_STEP_PCT  = 0.0005   # +0.05% Trailing Step

# 10 Validated 2026 MCX 12-Bit Dynamic % Rules (Net P&L: ₹+3,23,475 | 166 Trades)
MCX_12BIT_RULES = {
    "COPPER": {
        "rules": [
            {"side": "BUY",  "window": ("12:00", "17:00"), "ind_12": "011111110000", "atr_exp": False},
            {"side": "SELL", "window": ("17:00", "22:00"), "ind_12": "000111110000", "atr_exp": False},
        ],
    },
    "CRUDEOIL": {
        "rules": [
            {"side": "BUY",  "window": ("17:00", "22:00"), "ind_12": "011011110000", "atr_exp": True},
            {"side": "SELL", "window": ("17:00", "22:00"), "ind_12": "100110001111", "atr_exp": True},
        ],
    },
    "GOLD": {
        "rules": [
            {"side": "BUY",  "window": ("17:00", "22:00"), "ind_12": "000011110000", "atr_exp": False},
            {"side": "SELL", "window": ("12:00", "17:00"), "ind_12": "001011110000", "atr_exp": False},
        ],
    },
    "NATURALGAS": {
        "rules": [
            {"side": "BUY",  "window": ("12:00", "17:00"), "ind_12": "000111110000", "atr_exp": True},
            {"side": "SELL", "window": ("12:00", "17:00"), "ind_12": "100010001111", "atr_exp": False},
        ],
    },
    "SILVER": {
        "rules": [
            {"side": "BUY",  "window": ("12:00", "17:00"), "ind_12": "011111110000", "atr_exp": False},
            {"side": "SELL", "window": ("09:15", "12:00"), "ind_12": "001111110000", "atr_exp": True},
        ],
    },
}


class MCX12BitEngine:
    def __init__(self, paper_mode: bool = True):
        self.paper_mode = paper_mode
        self.active_positions = {}      # key: f"{sym}__{side}__{ind_12}"
        self.traded_today = set()       # key: f"{date}_{sym}_{side}_{ind_12}"
        self.last_eval_bar_ts = {}      # key: sym -> last closed 15m bar ts
        self.last_exit_ts = {}          # key: sym -> epoch timestamp of last exit
        self.last_date_str = ""
        self._load_state()

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            payload = {
                "last_date_str": self.last_date_str,
                "active_positions": self.active_positions,
                "traded_today": list(self.traded_today),
                "last_eval_bar_ts": self.last_eval_bar_ts,
                "last_exit_ts": self.last_exit_ts,
            }
            tmp_path = STATE_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            log.warning(f"[MCX 12B STATE] Save warning: {e}")

    def _load_state(self):
        if not os.path.isfile(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            self.last_date_str = str(data.get("last_date_str", ""))
            self.active_positions = data.get("active_positions", {}) or {}
            self.traded_today = set(data.get("traded_today", []) or [])
            self.last_eval_bar_ts = data.get("last_eval_bar_ts", {}) or {}
            self.last_exit_ts = data.get("last_exit_ts", {}) or {}
            log.info(
                f"[MCX 12B STATE LOADED] Active: {len(self.active_positions)} | "
                f"TradedToday: {len(self.traded_today)} | Date: {self.last_date_str}"
            )
        except Exception as e:
            log.warning(f"[MCX 12B STATE] Load warning: {e}")

    def _reset_if_new_day(self, now_ist: datetime):
        d_str = now_ist.strftime("%Y-%m-%d")
        if d_str != self.last_date_str:
            self.last_date_str = d_str
            self.traded_today.clear()
            self.last_eval_bar_ts.clear()
            self.last_exit_ts.clear()
            self._save_state()

    @staticmethod
    def compute_dynamic_levels(entry_price: float, pnl_units: float):
        """Notional Contract Value च्या टक्केवारीनुसार SL, C2C, Trail आणि TP ₹ मोजते."""
        notional = float(entry_price) * float(pnl_units)
        sl_inr          = -round(notional * SL_PCT, 2)
        tp_inr          =  round(notional * TP_PCT, 2)
        c2c_trigger_inr =  round(notional * C2C_PCT, 2)
        trail_start_inr =  round(notional * TRAIL_START_PCT, 2)
        trail_step_inr  =  max(round(notional * TRAIL_STEP_PCT, 2), 100.0)
        return sl_inr, tp_inr, c2c_trigger_inr, trail_start_inr, trail_step_inr

    @staticmethod
    def compute_12bit_features(df_15m: pd.DataFrame) -> pd.DataFrame:
        if df_15m is None or df_15m.empty or len(df_15m) < 35:
            return pd.DataFrame()
        out = df_15m.copy()
        if "timestamp" in out.columns:
            out["ts"] = pd.to_datetime(out["timestamp"])
            out["date"] = out["ts"].dt.date
        else:
            out["date"] = pd.to_datetime(out.index).date

        c = pd.to_numeric(out["close"], errors="coerce")
        h = pd.to_numeric(out["high"], errors="coerce")
        l = pd.to_numeric(out["low"], errors="coerce")
        v = pd.to_numeric(out["volume"] if "volume" in out.columns else 0.0, errors="coerce").fillna(0.0)
        oi = pd.to_numeric(out["oi"] if "oi" in out.columns else 0.0, errors="coerce").fillna(0.0)

        # Daily PDH, PDL & Classic Pivot (shifted by 1 day)
        daily = out.groupby("date").agg(dh=("high", "max"), dl=("low", "min"), dc=("close", "last"))
        daily["pdh"] = daily["dh"].shift(1)
        daily["pdl"] = daily["dl"].shift(1)
        daily["pivot"] = (daily["pdh"] + daily["pdl"] + daily["dc"].shift(1)) / 3.0
        out["pdh"] = out["date"].map(daily["pdh"])
        out["pdl"] = out["date"].map(daily["pdl"])
        out["pivot"] = out["date"].map(daily["pivot"])

        # VWAP
        tp = (h + l + c) / 3.0
        vw = v.clip(lower=1.0)
        out["vwap"] = (tp * vw).groupby(out["date"]).cumsum() / vw.groupby(out["date"]).cumsum()

        # Technicals
        out["ema9"]  = c.ewm(span=9, adjust=False).mean()
        out["ema21"] = c.ewm(span=21, adjust=False).mean()
        out["ema50"] = c.ewm(span=50, adjust=False).mean()

        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
        out["rsi"] = 100.0 - (100.0 / (1.0 + (gain / loss.replace(0, np.nan))))

        ema12 = c.ewm(span=12, adjust=False).mean()
        ema26 = c.ewm(span=26, adjust=False).mean()
        out["macd"] = ema12 - ema26
        out["macd_sig"] = out["macd"].ewm(span=9, adjust=False).mean()

        tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        out["atr"] = tr.rolling(14).mean()
        out["atr_pct"] = (out["atr"] / c) * 100.0
        out["atr_sma"] = out["atr_pct"].rolling(20).mean()

        up_m, dn_m = h.diff(), -l.diff()
        p_di = 100.0 * pd.Series(np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0), index=out.index).rolling(14).mean() / out["atr"]
        m_di = 100.0 * pd.Series(np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0), index=out.index).rolling(14).mean() / out["atr"]
        out["adx"] = (100.0 * (p_di - m_di).abs() / (p_di + m_di).replace(0, np.nan)).rolling(14).mean().fillna(15.0)

        atr10 = tr.rolling(10).mean()
        hl2 = (h + l) / 2.0
        ub, lb = hl2 + 3.0 * atr10, hl2 - 3.0 * atr10
        st = np.ones(len(out), dtype=int)
        for i in range(1, len(out)):
            if c.iloc[i] > ub.iloc[i - 1]: st[i] = 1
            elif c.iloc[i] < lb.iloc[i - 1]: st[i] = -1
            else: st[i] = st[i - 1]
        out["st"] = st

        out["vol_sma20"] = v.rolling(20).mean()

        # 12-Bit Mask
        b0  = ((out["ema9"] > out["ema21"]) & (out["ema21"] > out["ema50"])).to_numpy(np.uint32) << 0
        b1  = (c > out["vwap"]).to_numpy(np.uint32) << 1
        b2  = (out["rsi"] > 55.0).to_numpy(np.uint32) << 2
        b3  = ((out["macd"] > out["macd_sig"]) & (out["st"] == 1)).to_numpy(np.uint32) << 3
        b4  = ((out["ema9"] < out["ema21"]) & (out["ema21"] < out["ema50"])).to_numpy(np.uint32) << 4
        b5  = (c < out["vwap"]).to_numpy(np.uint32) << 5
        b6  = (out["rsi"] < 45.0).to_numpy(np.uint32) << 6
        b7  = (out["adx"] >= 22.0).to_numpy(np.uint32) << 7
        b8  = ((c > out["pdh"]) | (c < out["pdl"])).to_numpy(np.uint32) << 8
        b9  = (oi > oi.shift(1)).to_numpy(np.uint32) << 9
        b10 = (v > (1.5 * out["vol_sma20"])).to_numpy(np.uint32) << 10
        b11 = (c > out["pivot"]).to_numpy(np.uint32) << 11

        out["ind_12"] = [f"{x:012b}" for x in (b0 | b1 | b2 | b3 | b4 | b5 | b6 | b7 | b8 | b9 | b10 | b11)]
        out["atr_exp"] = (out["atr_pct"] > out["atr_sma"])
        return out

    def _manage_positions(
        self, now_ist, fetch_quotes_fn, place_order_fn, fetch_charges_fn,
        record_journal_fn, notify_fn, add_day_pnl_fn, register_closed_trade_fn
    ):
        if not self.active_positions:
            return
        hhmm = now_ist.strftime("%H:%M")
        keys = list({p["instrument_key"] for p in self.active_positions.values()})
        quotes = fetch_quotes_fn(keys)

        for pos_key, pos in list(self.active_positions.items()):
            ik = pos["instrument_key"]
            ltp = float(quotes.get(ik, {}).get("last_price", pos.get("last_ltp", pos["entry_price"])))
            if ltp <= 0:
                continue
            pos["last_ltp"] = ltp
            is_buy = (pos["side"] == "BUY")
            pts = (ltp - pos["entry_price"]) if is_buy else (pos["entry_price"] - ltp)
            mult = float(pos["pnl_units"])
            est_ch = float(pos.get("est_charges", 90.0))
            net_now = round((pts * mult) - est_ch, 2)

            sl_inr = pos["sl_inr"]
            tp_inr = pos["tp_inr"]
            c2c_trigger_inr = pos["c2c_trigger_inr"]
            trail_start_inr = pos["trail_start_inr"]
            trail_step_inr = pos["trail_step_inr"]

            state_dirty = False
            if net_now > pos["peak_pnl"]:
                pos["peak_pnl"] = net_now
                state_dirty = True

            old_trail_sl = pos["trail_sl"]
            if pos["peak_pnl"] >= c2c_trigger_inr:
                pos["trail_sl"] = max(pos["trail_sl"], 0.0)
            if pos["peak_pnl"] >= trail_start_inr:
                steps = math.floor((pos["peak_pnl"] - trail_start_inr) / trail_step_inr)
                base_lock = max(round(trail_start_inr - trail_step_inr, 2), 0.0)
                pos["trail_sl"] = max(pos["trail_sl"], base_lock + steps * trail_step_inr)
            if pos["trail_sl"] != old_trail_sl:
                state_dirty = True

            if state_dirty:
                self._save_state()

            exit_reason = None
            if hhmm >= MCX_EOD_EXIT:
                exit_reason = "MCX_12B_EOD_2315"
            elif net_now >= tp_inr:
                exit_reason = f"MCX_12B_TP_{int(TP_PCT*10000)}BPS"
            elif net_now <= pos["trail_sl"]:
                exit_reason = "MCX_12B_C2C_SL" if pos["trail_sl"] >= 0 else f"MCX_12B_SL_{int(SL_PCT*10000)}BPS"

            if not exit_reason:
                continue

            close_side = "SELL" if is_buy else "BUY"
            res = place_order_fn(ik, pos["qty"], close_side, ltp, pos["tick_size"])
            if res.get("status") != "success":
                continue

            fill_exit = float(res["fill_price"])
            self.active_positions.pop(pos_key, None)
            self.last_exit_ts[pos["symbol"]] = now_ist.timestamp()
            self._save_state()

            pts_f = round((fill_exit - pos["entry_price"]) if is_buy else (pos["entry_price"] - fill_exit), 2)
            gross = round(pts_f * mult, 2)
            buy_px = pos["entry_price"] if is_buy else fill_exit
            sell_px = fill_exit if is_buy else pos["entry_price"]
            ch = fetch_charges_fn(ik, buy_px, sell_px, int(mult), "MCX_FUT")
            net_f = round(gross - ch["total"], 2)
            day_pnl = add_day_pnl_fn(net_f)

            risk_denom = abs(sl_inr) if abs(sl_inr) > 0 else 1800.0
            row = {
                "trade_no": pos["trade_no"], "date": now_ist.strftime("%Y-%m-%d"),
                "entry_time": pos["entry_time"], "exit_time": now_ist.strftime("%H:%M:%S"),
                "symbol": pos["symbol"], "contract": pos["contract"], "side": pos["side"],
                "qty": pos["qty"], "pnl_units": int(mult),
                "entry_price": pos["entry_price"], "exit_price": fill_exit,
                "peak_price": pos["peak_pnl"], "max_r": round(pos["peak_pnl"] / risk_denom, 2),
                "points": pts_f, "sl": pos["trail_sl"], "target": tp_inr,
                "exit_reason": exit_reason, "gross_pnl": gross,
                "brokerage": ch["brokerage"], "taxes_other": ch["taxes_other"],
                "charges": ch["total"], "pnl": net_f, "day_pnl": day_pnl,
                "setup": f"MCX_12B_{pos['ind_12']}", "code_version": "MCX_12BIT_V2_PCT",
            }
            register_closed_trade_fn(row)
            record_journal_fn(row)
            icon = "✅" if net_f >= 0 else "❌"
            notify_fn(
                f"\n{icon} <b>MCX 12-BIT EXIT #{pos['trade_no']} • {pos['symbol']}</b>\n"
                f"📌 <code>{pos['contract']} {pos['side']}</code> | Exit: ₹{fill_exit:.2f} | Net: <b>₹{net_f:+,.2f}</b> | <i>{exit_reason}</i>"
            )

    def run_cycle(
        self, now_ist, indices_cfg, fut_contracts, warmup_15m_map,
        fetch_intraday_fn, fetch_quotes_fn, place_order_fn, fetch_charges_fn,
        record_journal_fn, notify_fn, get_next_trade_no_fn, add_day_pnl_fn,
        register_closed_trade_fn
    ):
        self._reset_if_new_day(now_ist)
        self._manage_positions(
            now_ist, fetch_quotes_fn, place_order_fn, fetch_charges_fn,
            record_journal_fn, notify_fn, add_day_pnl_fn, register_closed_trade_fn
        )

        hhmm = now_ist.strftime("%H:%M")
        if not (MCX_ENTRY_START <= hhmm <= MCX_ENTRY_END):
            return

        today_str = now_ist.strftime("%Y-%m-%d")
        now_ts = now_ist.timestamp()
        active_symbols = {p.get("symbol") for p in self.active_positions.values()}

        for sym, rule_cfg in MCX_12BIT_RULES.items():
            # 1) एकाच सिंबॉलवर आधीच पोझिशन सुरू असेल तर नवीन एन्ट्री ब्लॉक करा
            if sym in active_symbols:
                continue
            # 2) ट्रेड बंद झाल्यावर 60 मिनिटांचा कूलडाऊन
            if (now_ts - float(self.last_exit_ts.get(sym, 0.0))) < COOLDOWN_SEC:
                continue

            cfg = indices_cfg.get(sym)
            if not cfg or not cfg.get("spot_key"):
                continue
            ik = cfg["spot_key"]
            df_int = fetch_intraday_fn(ik, 15)
            if df_int is None or df_int.empty or len(df_int) < 2:
                continue

            warm = warmup_15m_map.get(sym)
            if warm is not None and not warm.empty:
                df_comb = (
                    pd.concat([warm, df_int], ignore_index=True)
                    .drop_duplicates("timestamp")
                    .sort_values("timestamp")
                    .reset_index(drop=True)
                )
            else:
                df_comb = df_int

            df_feat = self.compute_12bit_features(df_comb)
            if df_feat.empty or len(df_feat) < 2:
                continue

            closed_bar = df_feat.iloc[-2]
            bar_ts = str(closed_bar.get("timestamp", ""))
            if self.last_eval_bar_ts.get(sym) == bar_ts:
                continue
            self.last_eval_bar_ts[sym] = bar_ts
            self._save_state()

            ind_12 = str(closed_bar["ind_12"])
            atr_exp = bool(closed_bar["atr_exp"])
            close_px = float(closed_bar["close"])
            vwap_px = float(closed_bar["vwap"])
            atr_px = max(float(closed_bar["atr"]), 1e-6)
            bar_rng = float(closed_bar["high"]) - float(closed_bar["low"])

            # Universal Consolidation / Chop Guard
            if (abs(close_px - vwap_px) / atr_px < MCX_CHOP_VWAP_DIST_ATR_MIN) or (bar_rng / atr_px < MCX_CHOP_RANGE_ATR_MIN):
                log.info(f"[MCX CHOP SKIP] {sym} compressed range, skipping entry")
                continue

            day_open_px = float(df_comb["open"].iloc[0]) if not df_comb.empty else close_px
            day_chg_pct = ((close_px - day_open_px) / max(day_open_px, 1e-6)) * 100.0

            for rule in rule_cfg["rules"]:
                w_start, w_end = rule["window"]
                if not (w_start <= hhmm <= w_end):
                    continue
                if ind_12 != rule["ind_12"] or atr_exp != rule["atr_exp"]:
                    continue

                side = rule["side"]

                # Universal One-Way Trend Guard
                if side == "BUY" and day_chg_pct <= MCX_ONE_WAY_DROP_PCT_MAX and close_px < vwap_px:
                    log.info(f"[MCX ONE-WAY GUARD] Blocked {sym} BUY ({day_chg_pct:.2f}%)")
                    continue
                if side == "SELL" and day_chg_pct >= MCX_ONE_WAY_RALLY_PCT_MIN and close_px > vwap_px:
                    log.info(f"[MCX ONE-WAY GUARD] Blocked {sym} SELL (+{day_chg_pct:.2f}%)")
                    continue

                day_key = f"{today_str}_{sym}_{side}_{ind_12}"
                pos_key = f"{sym}__{side}__{ind_12}"
                if day_key in self.traded_today or pos_key in self.active_positions:
                    continue

                ltp = float(fetch_quotes_fn([ik]).get(ik, {}).get("last_price", close_px))
                qty = int(cfg.get("lot_size", 1))
                pnl_units = int(cfg.get("pnl_multiplier", qty))
                tick_sz = float(cfg.get("tick_size", 0.05))
                res = place_order_fn(ik, qty, side, ltp, tick_sz)
                if res.get("status") != "success":
                    continue

                fill = float(res["fill_price"])
                t_no = get_next_trade_no_fn()
                tsym = fut_contracts.get(sym, {}).get("trading_symbol", f"{sym} FUT")
                est_ch = fetch_charges_fn(ik, fill, fill, pnl_units, "MCX_FUT").get("total", 90.0)

                sl_inr, tp_inr, c2c_trigger_inr, trail_start_inr, trail_step_inr = self.compute_dynamic_levels(fill, pnl_units)

                self.traded_today.add(day_key)
                self.active_positions[pos_key] = {
                    "trade_no": t_no, "symbol": sym, "contract": tsym,
                    "instrument_key": ik, "side": side, "ind_12": ind_12,
                    "qty": qty, "pnl_units": pnl_units, "tick_size": tick_sz,
                    "entry_price": fill, "last_ltp": fill, "est_charges": est_ch,
                    "peak_pnl": 0.0, "trail_sl": sl_inr,
                    "sl_inr": sl_inr, "tp_inr": tp_inr,
                    "c2c_trigger_inr": c2c_trigger_inr,
                    "trail_start_inr": trail_start_inr,
                    "trail_step_inr": trail_step_inr,
                    "entry_time": now_ist.strftime("%H:%M:%S"),
                }
                self._save_state()
                notify_fn(
                    f"\n🛢️ <b>MCX 12-BIT ENTRY #{t_no} • {sym}</b>\n"
                    f"📌 <b>Contract:</b> <code>{tsym} {side}</code> @ <b>₹{fill:.2f}</b> (<code>1 Lot = {qty}</code>)\n"
                    f"🔢 <b>12-Bit:</b> <code>{ind_12}</code> | <b>ATR_Exp:</b> <code>{atr_exp}</code>\n"
                    f"🛡️ <b>SL ({SL_PCT*100:.2f}%):</b> ₹{sl_inr:,.0f} | <b>C2C ({C2C_PCT*100:.2f}%):</b> +₹{c2c_trigger_inr:,.0f} → ₹0 | <b>TP ({TP_PCT*100:.2f}%):</b> +₹{tp_inr:,.0f}"
                )
                break
