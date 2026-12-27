# ==============================================================================
# FILE: vwap_bot.py
# Standalone Side-Engine for VWAP Bot (100% Dynamic + WS V3 + AI Agent V2)
# Logic  : Strong Cross (0.45 ATR) -> Pullback (0.45 ATR) -> Reject + (+ve OI)
# Exits  : 1:1 Trail to Exact Brokerage-Covered BE (Upstox Charge API + Live Δ)
#          + AI Stagnation Exit + AI Rally Trail till 3:15 PM + 2-Candle VWAP
# ==============================================================================
import os
import json
import logging
from datetime import datetime
import numpy as np
import pandas as pd

log = logging.getLogger("VWAP_BOT_SIDECAR")

STATE_FILE = "live_journal/vwap_bot_state.json"

ENTRY_START        = "09:20"
ENTRY_END          = "14:45"
SQUARE_OFF         = "15:15"
SWING_LOOKBACK     = 5

STRONG_BODY_ATR    = 0.45
PULLBACK_ATR       = 0.45
LOOKBACK_BREAK     = 6

DEFAULT_RR         = 2.0
WIDE_SL_RR         = 1.5
TRAIL_AT_1R        = True
EXIT_ON_VWAP_CROSS = True
VWAP_EXIT_CONFIRM  = 2

USE_OI_FILTER      = True   # +ve OI Buildup Filter
OPTION_DELTA_FB    = 0.50   # Fallback only if WS V3 Greek not yet arrived

# NO hardcoded lot_size or strike_step! All fetched dynamically from Upstox API.
VWAP_INDEX_CONFIGS = {
    "BANKNIFTY":  {"enabled": True,  "min_risk": 15.0, "wide_sl": 120.0},
    "NIFTY":      {"enabled": True,  "min_risk": 5.0,  "wide_sl": 45.0},
    "FINNIFTY":   {"enabled": True,  "min_risk": 6.0,  "wide_sl": 50.0},
    "MIDCPNIFTY": {"enabled": True,  "min_risk": 5.0,  "wide_sl": 35.0},
    "SENSEX":     {"enabled": False, "min_risk": 20.0, "wide_sl": 160.0},
}


class VwapBotEngine:
    def __init__(self, paper_mode: bool = True):
        self.paper_mode = paper_mode
        self.active_positions = {}   # key: sym -> pos dict
        self.last_eval_bar_ts = {}   # key: sym -> last evaluated 5m bar timestamp
        self.last_bear_idx = {}      # key: sym -> bar count index
        self.last_bull_idx = {}      # key: sym -> bar count index
        self.last_date_str = ""
        self._load_state()

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            payload = {
                "last_date_str": self.last_date_str,
                "active_positions": self.active_positions,
                "last_eval_bar_ts": self.last_eval_bar_ts,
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
            log.info(
                f"[VWAP BOT STATE LOADED] Active: {len(self.active_positions)} | "
                f"Date: {self.last_date_str}"
            )
        except Exception as e:
            log.warning(f"[VWAP BOT STATE] Load warning: {e}")

    def _reset_if_new_day(self, now_ist: datetime):
        d_str = now_ist.strftime("%Y-%m-%d")
        if d_str != self.last_date_str:
            self.last_date_str = d_str
            self.last_eval_bar_ts.clear()
            self.last_bear_idx.clear()
            self.last_bull_idx.clear()
            self._save_state()

    @staticmethod
    def _to_5m(df_1m: pd.DataFrame) -> pd.DataFrame:
        if df_1m is None or df_1m.empty:
            return pd.DataFrame()
        df = df_1m.copy()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        res = (
            df.set_index("timestamp", drop=True)
            .between_time("09:15", "15:30")
            .resample("5min", origin="start_day", closed="left", label="left")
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
        row = next(
            (r for r in (chain or []) if int(round(float(r.get("strike_price", 0)))) == int(atm_strike)),
            None,
        )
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
        return {
            "instrument_key": ik,
            "strike": int(atm_strike),
            "opt_type": opt_type,
            "qty": int(lot_qty),
            "ltp": round(px, 2),
        }

    def _compute_signals(self, fut_1m: pd.DataFrame, spot_1m: pd.DataFrame):
        fut5 = self._to_5m(fut_1m)
        spot5 = self._to_5m(spot_1m)
        if len(fut5) < 8 or len(spot5) < 8:
            return pd.DataFrame()

        tp = (fut5["high"] + fut5["low"] + fut5["close"]) / 3.0
        vw = fut5["volume"].where(fut5["volume"] > 0, 1.0)
        fut5["vwap"] = (tp * vw).cumsum() / vw.cumsum()

        tr = pd.concat([
            fut5["high"] - fut5["low"],
            (fut5["high"] - fut5["close"].shift(1)).abs(),
            (fut5["low"] - fut5["close"].shift(1)).abs(),
        ], axis=1).max(axis=1)
        fut5["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
        fut5["body"] = (fut5["close"] - fut5["open"]).abs()
        fut5["swing_high"] = fut5["high"].rolling(SWING_LOOKBACK, min_periods=2).max().shift(1)
        fut5["swing_low"] = fut5["low"].rolling(SWING_LOOKBACK, min_periods=2).min().shift(1)
        fut5["oi_chg"] = fut5["oi"].diff().fillna(0.0)

        fut5["close_above_vwap_2"] = (fut5["close"] > fut5["vwap"]).rolling(VWAP_EXIT_CONFIRM).sum() >= VWAP_EXIT_CONFIRM
        fut5["close_below_vwap_2"] = (fut5["close"] < fut5["vwap"]).rolling(VWAP_EXIT_CONFIRM).sum() >= VWAP_EXIT_CONFIRM

        fut5["strong_bear_cross"] = (
            (fut5["close"] < fut5["vwap"]) &
            (fut5["close"] < fut5["open"]) &
            (fut5["body"] >= STRONG_BODY_ATR * fut5["atr"])
        )
        fut5["strong_bull_cross"] = (
            (fut5["close"] > fut5["vwap"]) &
            (fut5["close"] > fut5["open"]) &
            (fut5["body"] >= STRONG_BODY_ATR * fut5["atr"])
        )

        return pd.merge(
            fut5,
            spot5[["timestamp", "open", "high", "low", "close"]],
            on="timestamp",
            suffixes=("", "_spot"),
        )

    def _manage_positions(
        self, now_ist, b5_full_map, b5_latest_map, fetch_quotes_fn, place_order_fn,
        fetch_charges_fn, record_journal_fn, notify_fn, add_day_pnl_fn,
        register_closed_trade_fn, ws_feed=None, ai_agent=None
    ):
        if not self.active_positions:
            return
        hhmm = now_ist.strftime("%H:%M")
        query_keys = []
        for pos in self.active_positions.values():
            query_keys.append(pos["spot_key"])
            query_keys.append(pos["opt_key"])
        quotes = fetch_quotes_fn(list(dict.fromkeys(query_keys)))

        for sym, pos in list(self.active_positions.items()):
            spot_ltp = float(quotes.get(pos["spot_key"], {}).get("last_price") or pos.get("last_spot", pos["spot_entry"]))
            opt_ltp = float(quotes.get(pos["opt_key"], {}).get("last_price") or pos.get("last_opt_ltp", pos["opt_entry"]))
            if spot_ltp <= 0 or opt_ltp <= 0:
                continue

            pos["last_spot"] = spot_ltp
            pos["last_opt_ltp"] = opt_ltp
            if opt_ltp > float(pos.get("peak_opt_px", opt_ltp)):
                pos["peak_opt_px"] = opt_ltp

            side = pos["side"]

            # 1) 1:1 Trail to Exact Brokerage-Covered BE (Live Delta from WS V3)
            if TRAIL_AT_1R and not pos["trailed"]:
                if (side == "PE" and spot_ltp <= pos["trail_trigger"]) or (side == "CE" and spot_ltp >= pos["trail_trigger"]):
                    est_chg = float(pos.get("est_charges", 0.0))
                    live_delta = ws_feed.get_live_delta(pos["opt_key"], fallback=pos.get("entry_delta", OPTION_DELTA_FB)) if ws_feed is not None else pos.get("entry_delta", OPTION_DELTA_FB)
                    brok_spot_buf = (est_chg / max(int(pos["qty"]), 1)) / max(live_delta, 0.15)
                    pos["be_sl_price"] = (pos["spot_entry"] - brok_spot_buf) if side == "PE" else (pos["spot_entry"] + brok_spot_buf)
                    pos["current_sl"] = pos["be_sl_price"]
                    pos["trailed"] = True
                    self._save_state()
                    notify_fn(
                        f"🛡️ <b>[VWAP BOT] TRAIL TO BE+BROK • {sym}</b>\n"
                        f"SL shifted to <code>{pos['current_sl']:.2f}</code> (covers exact ₹{est_chg:.2f} | Δ={live_delta:.2f})."
                    )

            # 2) AI Agent Tick-by-Tick Monitor (Stagnation Exit / Rally Trail)
            exit_reason = None
            if ai_agent is not None:
                dec = ai_agent.manage_active_trade(
                    sym, pos, spot_ltp, pos.get("fut_key", ""), now_ist, b5_full_map.get(sym)
                )
                if dec["action"] == "EXIT_STAGNATION":
                    exit_reason = dec["reason"]
                elif dec["action"] == "TRAIL_SL":
                    pos["current_sl"] = dec["new_sl"]
                    self._save_state()
                    notify_fn(f"📈 <b>[AI AGENT] {sym}</b> → {dec['reason']} | SL: <code>{pos['current_sl']:.2f}</code>")

            # 3) Standard Exits (Square-Off, SL, Target if not rally-extended, 2-Candle VWAP)
            if not exit_reason:
                latest_bar = b5_latest_map.get(sym)
                vwap_exit_hit = False
                if EXIT_ON_VWAP_CROSS and pos["trailed"] and latest_bar is not None:
                    if side == "PE" and bool(latest_bar.get("close_above_vwap_2", False)):
                        vwap_exit_hit = True
                    elif side == "CE" and bool(latest_bar.get("close_below_vwap_2", False)):
                        vwap_exit_hit = True

                if hhmm >= SQUARE_OFF:
                    exit_reason = "VWAP_SQ_OFF_1515"
                elif side == "PE":
                    if spot_ltp >= pos["current_sl"]:
                        exit_reason = "VWAP_TRAIL_BE_BROK" if pos["trailed"] else "VWAP_SL_HIT"
                    elif (not pos.get("extend_rally")) and spot_ltp <= pos["spot_target"]:
                        exit_reason = f"VWAP_TARGET_1:{pos['rr']}"
                    elif vwap_exit_hit:
                        exit_reason = "VWAP_EXIT_2C"
                else:
                    if spot_ltp <= pos["current_sl"]:
                        exit_reason = "VWAP_TRAIL_BE_BROK" if pos["trailed"] else "VWAP_SL_HIT"
                    elif (not pos.get("extend_rally")) and spot_ltp >= pos["spot_target"]:
                        exit_reason = f"VWAP_TARGET_1:{pos['rr']}"
                    elif vwap_exit_hit:
                        exit_reason = "VWAP_EXIT_2C"

            if not exit_reason:
                continue

            res = place_order_fn(pos["opt_key"], pos["qty"], "SELL", opt_ltp, pos["tick_size"])
            if res.get("status") != "success":
                continue

            exit_opt_px = float(res["fill_price"])
            self.active_positions.pop(sym, None)
            self._save_state()

            if ws_feed is not None:
                ws_feed.unsubscribe([pos["opt_key"]])

            pts_opt = round(exit_opt_px - pos["opt_entry"], 2)
            gross = round(pts_opt * pos["qty"], 2)
            ch = fetch_charges_fn(pos["opt_key"], pos["opt_entry"], exit_opt_px, int(pos["qty"]), "INDEX_OPT")
            net_pnl = round(gross - ch["total"], 2)
            day_pnl = add_day_pnl_fn(net_pnl)

            # AI Self-Learning Update
            if ai_agent is not None:
                ai_agent.learn_from_trade(sym, net_pnl, exit_reason)

            row = {
                "trade_no": pos["trade_no"],
                "date": now_ist.strftime("%Y-%m-%d"),
                "entry_time": pos["entry_time"],
                "exit_time": now_ist.strftime("%H:%M:%S"),
                "symbol": sym,
                "contract": pos["contract"],
                "side": f"BUY_{side}",
                "qty": pos["qty"],
                "pnl_units": pos["qty"],
                "entry_price": pos["opt_entry"],
                "exit_price": exit_opt_px,
                "peak_price": pos.get("peak_opt_px", exit_opt_px),
                "max_r": 0.0,
                "points": pts_opt,
                "sl": round(pos["current_sl"], 2),
                "target": round(pos["spot_target"], 2),
                "exit_reason": exit_reason,
                "gross_pnl": gross,
                "brokerage": ch["brokerage"],
                "taxes_other": ch["taxes_other"],
                "charges": ch["total"],
                "pnl": net_pnl,
                "day_pnl": day_pnl,
                "setup": f"VWAP_BOT_{side}",
                "code_version": "VWAP_BOT_V4_AI",
            }
            if register_closed_trade_fn is not None:
                register_closed_trade_fn(row)
            record_journal_fn(row)

            icon = "✅" if net_pnl >= 0 else "❌"
            notify_fn(
                f"\n{icon} <b>VWAP BOT EXIT #{pos['trade_no']} • {sym}</b>\n"
                f"📌 <code>{pos['contract']}</code> | Exit: ₹{exit_opt_px:.2f} | Net: <b>₹{net_pnl:+,.2f}</b> | <i>{exit_reason}</i>"
            )

    def run_cycle(
        self, now_ist, indices_cfg, fut_contracts, expiries_map,
        fetch_intraday_fn, fetch_chain_fn, fetch_quotes_fn,
        place_order_fn, fetch_charges_fn, record_journal_fn,
        notify_fn, get_next_trade_no_fn, add_day_pnl_fn,
        register_closed_trade_fn=None, ws_feed=None, ai_agent=None
    ):
        self._reset_if_new_day(now_ist)
        hhmm = now_ist.strftime("%H:%M")

        b5_latest_map = {}
        b5_full_map = {}

        for sym, vcfg in VWAP_INDEX_CONFIGS.items():
            if not vcfg.get("enabled", True):
                continue

            cfg = indices_cfg.get(sym, {})
            fut_info = fut_contracts.get(sym, {})
            spot_key = cfg.get("spot_key", "")
            fut_key = fut_info.get("instrument_key", "")
            if not spot_key or not fut_key:
                continue

            fut_1m = fetch_intraday_fn(fut_key, 1)
            spot_1m = fetch_intraday_fn(spot_key, 1)
            b5 = self._compute_signals(fut_1m, spot_1m)
            if b5.empty or len(b5) < 4:
                continue

            b5_full_map[sym] = b5
            closed_idx = len(b5) - 2
            closed_row = b5.iloc[closed_idx]
            b5_latest_map[sym] = closed_row

            bar_ts = str(closed_row["timestamp"])
            if self.last_eval_bar_ts.get(sym) == bar_ts:
                continue
            self.last_eval_bar_ts[sym] = bar_ts
            self._save_state()

            if sym in self.active_positions or not (ENTRY_START <= hhmm <= ENTRY_END):
                if bool(closed_row["strong_bear_cross"]):
                    self.last_bear_idx[sym] = closed_idx
                if bool(closed_row["strong_bull_cross"]):
                    self.last_bull_idx[sym] = closed_idx
                continue

            lb_bear = self.last_bear_idx.get(sym, -999)
            lb_bull = self.last_bull_idx.get(sym, -999)
            was_bear_recent = (0 < (closed_idx - lb_bear) <= LOOKBACK_BREAK)
            was_bull_recent = (0 < (closed_idx - lb_bull) <= LOOKBACK_BREAK)

            oi_ok = (float(closed_row["oi_chg"]) > 0.0) if (USE_OI_FILTER and fut_1m["oi"].sum() > 0) else True
            is_pe = (
                was_bear_recent
                and float(closed_row["high"]) >= (float(closed_row["vwap"]) - PULLBACK_ATR * float(closed_row["atr"]))
                and float(closed_row["close"]) < float(closed_row["vwap"])
                and float(closed_row["close"]) < float(closed_row["open"])
                and oi_ok
            )
            is_ce = (
                was_bull_recent
                and float(closed_row["low"]) <= (float(closed_row["vwap"]) + PULLBACK_ATR * float(closed_row["atr"]))
                and float(closed_row["close"]) > float(closed_row["vwap"])
                and float(closed_row["close"]) > float(closed_row["open"])
                and oi_ok
            )

            if bool(closed_row["strong_bear_cross"]):
                self.last_bear_idx[sym] = closed_idx
            if bool(closed_row["strong_bull_cross"]):
                self.last_bull_idx[sym] = closed_idx

            if not (is_pe or is_ce):
                continue

            side = "PE" if is_pe else "CE"
            spot_entry = float(closed_row["close_spot"])
            if side == "PE":
                fut_sl = max(float(closed_row["swing_high"]), float(closed_row["high"]))
                fut_risk = fut_sl - float(closed_row["close"])
            else:
                fut_sl = min(float(closed_row["swing_low"]), float(closed_row["low"]))
                fut_risk = float(closed_row["close"]) - fut_sl

            if fut_risk <= vcfg["min_risk"]:
                continue

            # AI Agent Entry Gate & Rally Extension Decision
            extend_rally = False
            ai_reason = "NO_AI"
            if ai_agent is not None:
                approved, score, extend_rally, ai_reason = ai_agent.evaluate_entry(
                    sym, side, b5, fut_key, float(closed_row["oi_chg"]), now_ist
                )
                if not approved:
                    log.info(f"[VWAP BOT {sym}] Entry blocked by AI Agent: {ai_reason}")
                    continue

            # Strictly fetch lot_size, step, tick_size from Upstox API
            step = int(cfg.get("step") or 0)
            lot_qty = int(cfg.get("lot_size") or 0)
            tick_sz = float(cfg.get("tick_size") or 0.05)
            valid_exps = expiries_map.get(sym, [])
            if step <= 0 or lot_qty <= 0 or not valid_exps:
                log.warning(f"[VWAP BOT {sym}] Dynamic API specs missing (step={step}, lot={lot_qty}). Skipping.")
                continue

            rr = WIDE_SL_RR if fut_risk > vcfg["wide_sl"] else DEFAULT_RR
            expiry = valid_exps[0]
            atm_strike = int(round(spot_entry / step) * step)

            chain = fetch_chain_fn(spot_key, expiry)
            opt = self._find_atm_option(chain, atm_strike, side, lot_qty)
            if not opt:
                log.warning(f"[VWAP BOT {sym}] ATM Option quote missing for {atm_strike} {side}")
                continue

            if ws_feed is not None:
                ws_feed.subscribe([opt["instrument_key"]], mode="full")

            res = place_order_fn(opt["instrument_key"], lot_qty, "BUY", opt["ltp"], tick_sz)
            if res.get("status") != "success":
                continue

            fill_opt = float(res["fill_price"])
            t_no = get_next_trade_no_fn()

            live_delta = ws_feed.get_live_delta(opt["instrument_key"], fallback=OPTION_DELTA_FB) if ws_feed is not None else OPTION_DELTA_FB
            est_charges = float(fetch_charges_fn(opt["instrument_key"], fill_opt, fill_opt, lot_qty, "INDEX_OPT").get("total", 0.0))
            brok_spot_buf = (est_charges / max(lot_qty, 1)) / max(live_delta, 0.15)

            if side == "PE":
                spot_sl = spot_entry + fut_risk
                spot_target = spot_entry - (rr * fut_risk)
                trail_trigger = spot_entry - fut_risk
                be_sl_price = spot_entry - brok_spot_buf
                self.last_bear_idx[sym] = -999
            else:
                spot_sl = spot_entry - fut_risk
                spot_target = spot_entry + (rr * fut_risk)
                trail_trigger = spot_entry + fut_risk
                be_sl_price = spot_entry + brok_spot_buf
                self.last_bull_idx[sym] = -999

            contract_label = f"BUY {sym} {atm_strike} {side}"
            self.active_positions[sym] = {
                "trade_no": t_no,
                "symbol": sym,
                "contract": contract_label,
                "spot_key": spot_key,
                "fut_key": fut_key,
                "opt_key": opt["instrument_key"],
                "side": side,
                "qty": lot_qty,
                "tick_size": tick_sz,
                "opt_entry": fill_opt,
                "last_opt_ltp": fill_opt,
                "peak_opt_px": fill_opt,
                "entry_delta": live_delta,
                "est_charges": est_charges,
                "spot_entry": spot_entry,
                "last_spot": spot_entry,
                "spot_sl": spot_sl,
                "current_sl": spot_sl,
                "spot_target": spot_target,
                "trail_trigger": trail_trigger,
                "be_sl_price": be_sl_price,
                "trailed": False,
                "extend_rally": bool(extend_rally),
                "rr": rr,
                "entry_time": now_ist.strftime("%H:%M:%S"),
            }
            self._save_state()

            rally_tag = " | <b>RALLY HOLD 3:15 PM</b>" if extend_rally else f" | Target (1:{rr}): {spot_target:.2f}"
            notify_fn(
                f"\n⚡ <b>VWAP BOT ENTRY #{t_no} • {sym}</b>\n"
                f"📌 <b>Option:</b> <code>{contract_label}</code> x{lot_qty} @ <b>₹{fill_opt:.2f}</b> (Δ={live_delta:.2f})\n"
                f"🎯 <b>Spot Entry:</b> {spot_entry:.2f} | <b>SL:</b> {spot_sl:.2f}{rally_tag}\n"
                f"🧠 <b>AI:</b> <code>{ai_reason}</code>"
            )

        self._manage_positions(
            now_ist, b5_full_map, b5_latest_map, fetch_quotes_fn, place_order_fn,
            fetch_charges_fn, record_journal_fn, notify_fn, add_day_pnl_fn,
            register_closed_trade_fn, ws_feed=ws_feed, ai_agent=ai_agent,
        )
