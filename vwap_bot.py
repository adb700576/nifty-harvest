# ==============================================================================
# FILE: vwap_bot.py
# Standalone Side-Engine for VWAP Bot (Index 5m + MCX 15m | 100% Dynamic)
# Logic  : Strong Cross (0.45 ATR) -> Pullback (0.45 ATR) -> Reject + (+ve OI)
# Exits  : 1:1 Trail to Exact Brokerage-Covered BE (Upstox Charge API + Live Δ)
#          + AI Stagnation Exit + AI Rally Trail + 2-Candle VWAP + EOD Exit
# Updates: Heartbeat scan logging + restart-safe last_bear_idx/last_bull_idx
#          + live last_net_mtm / unrealized_pnl sync + EOD force-close fallback
#          + SANDBOX auto-take guard + hourly cap/cooldown + TG Dashboard Router
#          + Universal Chop/Consolidation & One-Way Trend Guards
# ==============================================================================
import os
import json
import logging
from datetime import datetime
import numpy as np
import pandas as pd

from telegram_router import format_basket_card, _fmt_signed_inr
from vwap_router_patch import VWAPGuardAndRouter

log = logging.getLogger("VWAP_BOT_SIDECAR")

STATE_FILE = "live_journal/vwap_bot_state.json"

SWING_LOOKBACK = 5
STRONG_BODY_ATR = 0.45
PULLBACK_ATR = 0.45
LOOKBACK_BREAK = 6

DEFAULT_RR = 2.0
WIDE_SL_RR = 1.5
TRAIL_AT_1R = True
EXIT_ON_VWAP_CROSS = True
VWAP_EXIT_CONFIRM = 2

USE_OI_FILTER = True      # +ve OI Buildup Filter
OPTION_DELTA_FB = 0.50    # Fallback only if WS V3 Greek not yet arrived

# Universal Consolidation / One-Way Guard Thresholds
CHOP_VWAP_DIST_ATR_MIN = 0.35
CHOP_RANGE_ATR_MIN = 0.85
ONE_WAY_DROP_PCT_MAX = -4.0
ONE_WAY_RALLY_PCT_IDX = 0.5
ONE_WAY_RALLY_PCT_MCX = 2.0

# Timeframe & Session Windows
INDEX_ENTRY_START = "09:20"
INDEX_ENTRY_END = "14:45"
INDEX_SQUARE_OFF = "15:15"

MCX_ENTRY_START = "09:20"
MCX_ENTRY_END = "22:00"
MCX_SQUARE_OFF = "23:15"

# NIFTY-ONLY VWAP BOT CONFIG (All other indices & MCX disabled for entry)
VWAP_INDEX_CONFIGS = {
    # --- NSE / BSE INDICES (5-Min, Option Buying) ---
    "BANKNIFTY":  {"enabled": False, "type": "INDEX_OPT", "tf_min": 5,  "min_risk": 15.0, "wide_sl": 120.0},
    "NIFTY":      {"enabled": True,  "type": "INDEX_OPT", "tf_min": 5,  "min_risk": 5.0,  "wide_sl": 45.0},
    "FINNIFTY":   {"enabled": False, "type": "INDEX_OPT", "tf_min": 5,  "min_risk": 6.0,  "wide_sl": 50.0},
    "MIDCPNIFTY": {"enabled": False, "type": "INDEX_OPT", "tf_min": 5,  "min_risk": 5.0,  "wide_sl": 35.0},
    "SENSEX":     {"enabled": False, "type": "INDEX_OPT", "tf_min": 5,  "min_risk": 20.0, "wide_sl": 160.0},
    # --- MCX COMMODITIES (15-Min, Futures Trading) ---
    "CRUDEOIL":   {"enabled": False, "type": "MCX_FUT",   "tf_min": 15, "min_risk": 8.0,  "wide_sl": 60.0},
    "NATURALGAS": {"enabled": False, "type": "MCX_FUT",   "tf_min": 15, "min_risk": 0.6,  "wide_sl": 5.0},
    "GOLD":       {"enabled": False, "type": "MCX_FUT",   "tf_min": 15, "min_risk": 40.0, "wide_sl": 300.0},
    "SILVER":     {"enabled": False, "type": "MCX_FUT",   "tf_min": 15, "min_risk": 80.0, "wide_sl": 600.0},
    "COPPER":     {"enabled": False, "type": "MCX_FUT",   "tf_min": 15, "min_risk": 1.0,  "wide_sl": 8.0},
}


class VwapBotEngine:
    def __init__(self, paper_mode: bool = True, sandbox_mode: bool = False, dashboard_router=None):
        self.paper_mode = bool(paper_mode)
        self.sandbox_mode = bool(sandbox_mode)
        self.tg_ai_chat = None
        self.dashboard_router = dashboard_router

        self.guard = VWAPGuardAndRouter(
            router=dashboard_router,
            sandbox_mode=self.sandbox_mode,
            paper_mode=self.paper_mode,
            max_trades_per_hour=1,
            cooldown_after_timeouts=2,
            cooldown_seconds=3 * 3600,
        )

        self.active_positions = {}   # key: sym -> pos dict
        self.last_eval_bar_ts = {}   # key: sym -> last evaluated bar timestamp
        self.last_bear_idx = {}      # key: sym -> bar count index
        self.last_bull_idx = {}      # key: sym -> bar count index
        self.last_date_str = ""
        self.day_realized_pnl = 0.0
        self.day_trades_count = 0
        self.day_wins_count = 0
        self._load_state()

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            payload = {
                "last_date_str": self.last_date_str,
                "active_positions": self.active_positions,
                "last_eval_bar_ts": self.last_eval_bar_ts,
                "last_bear_idx": self.last_bear_idx,
                "last_bull_idx": self.last_bull_idx,
                "day_realized_pnl": self.day_realized_pnl,
                "day_trades_count": self.day_trades_count,
                "day_wins_count": self.day_wins_count,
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
            self.last_bear_idx = data.get("last_bear_idx", {}) or {}
            self.last_bull_idx = data.get("last_bull_idx", {}) or {}
            self.day_realized_pnl = float(data.get("day_realized_pnl", 0.0) or 0.0)
            self.day_trades_count = int(data.get("day_trades_count", 0) or 0)
            self.day_wins_count = int(data.get("day_wins_count", 0) or 0)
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
            self.day_realized_pnl = 0.0
            self.day_trades_count = 0
            self.day_wins_count = 0
            self._save_state()

    def _push_vwap_dashboard(self, force: bool = False):
        if self.dashboard_router is None:
            return
        unrealized = sum(float(p.get("last_net_mtm", 0.0) or 0.0) for p in self.active_positions.values())
        cards = []
        for pos in self.active_positions.values():
            if pos.get("legs"):
                b = dict(pos)
                b.setdefault("engine_tag", "VWAP")
                cards.append(format_basket_card(b))
            else:
                mtm = float(pos.get("last_net_mtm", 0.0) or 0.0)
                icon = "🟢" if mtm >= 0 else "🔴"
                tag = f"{round(mtm)}+" if mtm >= 0 else f"{abs(round(mtm))}-"
                cards.append(
                    "\n".join([
                        f"#{pos.get('trade_no')} {pos.get('symbol')} (VWAP | {pos.get('entry_time')})",
                        f"  • {pos.get('contract')} ({pos.get('side')} {pos.get('qty')}) @ ₹{float(pos.get('entry_price', 0)):.2f} → LTP ₹{float(pos.get('last_trade_ltp', pos.get('entry_price', 0))):.2f} | MTM: {icon} {_fmt_signed_inr(mtm)} ({tag})",
                        f"  └ Total MTM: {icon} {_fmt_signed_inr(mtm)} ({tag})",
                    ])
                )
        self.dashboard_router.update_strategy(
            engine="VWAP",
            realized=self.day_realized_pnl,
            mtm=unrealized,
            trades=self.day_trades_count,
            wins=self.day_wins_count,
            cards=cards,
            force=force,
        )

    @staticmethod
    def _resample_tf(df_1m: pd.DataFrame, tf_min: int, end_time: str = "15:30") -> pd.DataFrame:
        if df_1m is None or df_1m.empty:
            return pd.DataFrame()
        df = df_1m.copy()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        res = (
            df.set_index("timestamp", drop=True)
            .between_time("09:00", end_time)
            .resample(f"{int(tf_min)}min", origin="start_day", closed="left", label="left")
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

    def _compute_signals(self, fut_1m: pd.DataFrame, spot_1m: pd.DataFrame, tf_min: int, is_mcx: bool):
        end_t = "23:30" if is_mcx else "15:30"
        fut_tf = self._resample_tf(fut_1m, tf_min, end_time=end_t)
        if len(fut_tf) < 8:
            return pd.DataFrame()

        if is_mcx:
            spot_tf = fut_tf[["timestamp", "open", "high", "low", "close"]].copy()
        else:
            spot_tf = self._resample_tf(spot_1m, tf_min, end_time=end_t)
            if len(spot_tf) < 8:
                return pd.DataFrame()

        tp = (fut_tf["high"] + fut_tf["low"] + fut_tf["close"]) / 3.0
        vw = fut_tf["volume"].where(fut_tf["volume"] > 0, 1.0)
        fut_tf["vwap"] = (tp * vw).cumsum() / vw.cumsum()

        tr = pd.concat([
            fut_tf["high"] - fut_tf["low"],
            (fut_tf["high"] - fut_tf["close"].shift(1)).abs(),
            (fut_tf["low"] - fut_tf["close"].shift(1)).abs(),
        ], axis=1).max(axis=1)
        fut_tf["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
        fut_tf["body"] = (fut_tf["close"] - fut_tf["open"]).abs()
        fut_tf["swing_high"] = fut_tf["high"].rolling(SWING_LOOKBACK, min_periods=2).max().shift(1)
        fut_tf["swing_low"] = fut_tf["low"].rolling(SWING_LOOKBACK, min_periods=2).min().shift(1)
        fut_tf["oi_chg"] = fut_tf["oi"].diff().fillna(0.0)

        fut_tf["close_above_vwap_2"] = (fut_tf["close"] > fut_tf["vwap"]).rolling(VWAP_EXIT_CONFIRM).sum() >= VWAP_EXIT_CONFIRM
        fut_tf["close_below_vwap_2"] = (fut_tf["close"] < fut_tf["vwap"]).rolling(VWAP_EXIT_CONFIRM).sum() >= VWAP_EXIT_CONFIRM

        fut_tf["strong_bear_cross"] = (
            (fut_tf["close"] < fut_tf["vwap"])
            & (fut_tf["close"] < fut_tf["open"])
            & (fut_tf["body"] >= STRONG_BODY_ATR * fut_tf["atr"])
        )
        fut_tf["strong_bull_cross"] = (
            (fut_tf["close"] > fut_tf["vwap"])
            & (fut_tf["close"] > fut_tf["open"])
            & (fut_tf["body"] >= STRONG_BODY_ATR * fut_tf["atr"])
        )

        return pd.merge(
            fut_tf,
            spot_tf[["timestamp", "open", "high", "low", "close"]],
            on="timestamp",
            suffixes=("", "_spot"),
        )

    def _manage_positions(
        self, now_ist, b_full_map, b_latest_map, fetch_quotes_fn, place_order_fn,
        fetch_charges_fn, record_journal_fn, notify_fn, add_day_pnl_fn,
        register_closed_trade_fn, ws_feed=None, ai_agent=None
    ):
        if not self.active_positions:
            self._push_vwap_dashboard()
            return
        hhmm = now_ist.strftime("%H:%M")
        query_keys = []
        for pos in self.active_positions.values():
            if pos.get("spot_key"):
                query_keys.append(pos["spot_key"])
            if pos.get("trade_key"):
                query_keys.append(pos["trade_key"])
        quotes = fetch_quotes_fn(list(dict.fromkeys(query_keys))) if query_keys else {}

        state_dirty = False
        for sym, pos in list(self.active_positions.items()):
            is_mcx = pos.get("seg_type") == "MCX_FUT"
            sq_off = MCX_SQUARE_OFF if is_mcx else INDEX_SQUARE_OFF
            force_eod_close = hhmm >= sq_off

            spot_q = quotes.get(pos.get("spot_key", "")) or quotes.get(str(pos.get("spot_key", "")).replace("|", ":")) or {}
            trade_q = quotes.get(pos.get("trade_key", "")) or quotes.get(str(pos.get("trade_key", "")).replace("|", ":")) or {}

            spot_ltp = float(spot_q.get("last_price") or pos.get("last_spot") or pos.get("spot_entry") or 0.0)
            trade_ltp = float(trade_q.get("last_price") or pos.get("last_trade_ltp") or pos.get("entry_price") or 0.0)

            if (spot_ltp <= 0 or trade_ltp <= 0) and not force_eod_close:
                continue

            if spot_ltp > 0:
                pos["last_spot"] = spot_ltp
            if trade_ltp > 0:
                pos["last_trade_ltp"] = trade_ltp
                if trade_ltp > float(pos.get("peak_px", trade_ltp)):
                    pos["peak_px"] = trade_ltp

            side = pos["side"]
            is_short = side in ("PE", "SELL")

            entry_px = float(pos.get("entry_price") or 0.0)
            units = float(pos.get("pnl_units") if is_mcx else (pos.get("qty") or pos.get("pnl_units") or 1))
            if entry_px > 0 and trade_ltp > 0:
                diff = (entry_px - trade_ltp) if (is_mcx and side == "SELL") else (trade_ltp - entry_px)
                mtm_val = round(diff * units, 2)
                pos["last_net_mtm"] = mtm_val
                pos["unrealized_pnl"] = mtm_val
                state_dirty = True

            # 1) 1:1 Trail to Exact Brokerage-Covered BE
            if (not force_eod_close) and TRAIL_AT_1R and not pos.get("trailed", False) and spot_ltp > 0:
                hit_1r = (spot_ltp <= pos["trail_trigger"]) if is_short else (spot_ltp >= pos["trail_trigger"])
                if hit_1r:
                    est_chg = float(pos.get("est_charges", 0.0))
                    if is_mcx:
                        brok_buf = est_chg / max(int(pos["pnl_units"]), 1)
                        delta_lbl = "1.00(FUT)"
                    else:
                        live_delta = ws_feed.get_live_delta(pos["trade_key"], fallback=pos.get("entry_delta", OPTION_DELTA_FB)) if ws_feed is not None else pos.get("entry_delta", OPTION_DELTA_FB)
                        brok_buf = (est_chg / max(int(pos["qty"]), 1)) / max(live_delta, 0.15)
                        delta_lbl = f"{live_delta:.2f}"

                    pos["be_sl_price"] = (pos["spot_entry"] - brok_buf) if is_short else (pos["spot_entry"] + brok_buf)
                    pos["current_sl"] = pos["be_sl_price"]
                    pos["trailed"] = True
                    state_dirty = True
                    self._save_state()
                    notify_fn(
                        f"🛡️ <b>[VWAP BOT] TRAIL TO BE+BROK • {sym}</b>\n"
                        f"SL shifted to <code>{pos['current_sl']:.2f}</code> (covers exact ₹{est_chg:.2f} | Δ={delta_lbl})."
                    )

            # 2) AI Agent Tick-by-Tick Monitor
            exit_reason = None
            ai_side_key = "PE" if is_short else "CE"
            if (not force_eod_close) and ai_agent is not None and spot_ltp > 0:
                ai_pos_view = {**pos, "side": ai_side_key}
                dec = ai_agent.manage_active_trade(
                    sym, ai_pos_view, spot_ltp, pos.get("fut_key", ""), now_ist, b_full_map.get(sym)
                )
                if dec["action"] == "EXIT_STAGNATION":
                    exit_reason = dec["reason"]
                elif dec["action"] == "TRAIL_SL":
                    pos["current_sl"] = dec["new_sl"]
                    state_dirty = True
                    self._save_state()
                    notify_fn(f"📈 <b>[AI AGENT] {sym}</b> → {dec['reason']} | SL: <code>{pos['current_sl']:.2f}</code>")

            # 3) Standard / EOD Exits
            if not exit_reason:
                latest_bar = b_latest_map.get(sym)
                vwap_exit_hit = False
                if EXIT_ON_VWAP_CROSS and pos.get("trailed", False) and latest_bar is not None:
                    if is_short and bool(latest_bar.get("close_above_vwap_2", False)):
                        vwap_exit_hit = True
                    elif (not is_short) and bool(latest_bar.get("close_below_vwap_2", False)):
                        vwap_exit_hit = True

                if force_eod_close:
                    exit_reason = f"VWAP_SQ_OFF_{sq_off.replace(':', '')}"
                elif is_short:
                    if spot_ltp >= pos["current_sl"]:
                        exit_reason = "VWAP_TRAIL_BE_BROK" if pos.get("trailed", False) else "VWAP_SL_HIT"
                    elif (not pos.get("extend_rally")) and spot_ltp <= pos["spot_target"]:
                        exit_reason = f"VWAP_TARGET_1:{pos['rr']}"
                    elif vwap_exit_hit:
                        exit_reason = "VWAP_EXIT_2C"
                else:
                    if spot_ltp <= pos["current_sl"]:
                        exit_reason = "VWAP_TRAIL_BE_BROK" if pos.get("trailed", False) else "VWAP_SL_HIT"
                    elif (not pos.get("extend_rally")) and spot_ltp >= pos["spot_target"]:
                        exit_reason = f"VWAP_TARGET_1:{pos['rr']}"
                    elif vwap_exit_hit:
                        exit_reason = "VWAP_EXIT_2C"

            if not exit_reason:
                continue

            close_action = "BUY" if (is_mcx and side == "SELL") else "SELL"
            fallback_exit_px = trade_ltp if trade_ltp > 0 else float(pos.get("last_trade_ltp") or pos.get("entry_price") or 0.0)
            res = place_order_fn(pos["trade_key"], pos["qty"], close_action, fallback_exit_px, pos["tick_size"])
            status = str((res or {}).get("status", "")).lower()

            if status == "success":
                exit_px = float(res.get("fill_price") or fallback_exit_px)
                final_reason = exit_reason
            elif force_eod_close and status in ("timeout_cancelled", "throttled", "error", "unresolved"):
                exit_px = fallback_exit_px
                final_reason = f"{exit_reason}_FORCE_CLOSE"
                log.warning(f"[VWAP BOT EOD] {sym} exit order {status}; force-closing state at ₹{exit_px:.2f}")
            else:
                self.guard.record_order_outcome(sym, status, notify_fn)
                continue

            self.active_positions.pop(sym, None)
            state_dirty = False
            self._save_state()

            if (not is_mcx) and ws_feed is not None:
                try:
                    ws_feed.unsubscribe([pos["trade_key"]])
                except Exception:
                    pass

            mult = int(pos["pnl_units"])
            if is_mcx and side == "SELL":
                pts = round(pos["entry_price"] - exit_px, 2)
                buy_p, sell_p = exit_px, pos["entry_price"]
            else:
                pts = round(exit_px - pos["entry_price"], 2)
                buy_p, sell_p = pos["entry_price"], exit_px

            gross = round(pts * mult, 2)
            ch = fetch_charges_fn(pos["trade_key"], buy_p, sell_p, mult, pos["seg_type"])
            net_pnl = round(gross - float(ch.get("total", 0.0)), 2)
            day_pnl = add_day_pnl_fn(net_pnl)

            self.day_realized_pnl = round(self.day_realized_pnl + net_pnl, 2)
            self.day_trades_count += 1
            if net_pnl > 0:
                self.day_wins_count += 1
            self._save_state()

            if ai_agent is not None:
                ai_agent.learn_from_trade(sym, net_pnl, final_reason)

            row = {
                "trade_no": pos["trade_no"],
                "date": now_ist.strftime("%Y-%m-%d"),
                "entry_time": pos["entry_time"],
                "exit_time": now_ist.strftime("%H:%M:%S"),
                "symbol": sym,
                "contract": pos["contract"],
                "side": side if is_mcx else f"BUY_{side}",
                "qty": pos["qty"],
                "pnl_units": mult,
                "entry_price": pos["entry_price"],
                "exit_price": exit_px,
                "peak_price": pos.get("peak_px", exit_px),
                "max_r": 0.0,
                "points": pts,
                "sl": round(pos["current_sl"], 2),
                "target": round(pos["spot_target"], 2),
                "exit_reason": final_reason,
                "gross_pnl": gross,
                "brokerage": ch.get("brokerage", 0.0),
                "taxes_other": ch.get("taxes_other", 0.0),
                "charges": ch.get("total", 0.0),
                "pnl": net_pnl,
                "day_pnl": day_pnl,
                "setup": f"VWAP_{'15M_MCX' if is_mcx else '5M_IDX'}_{side}",
                "code_version": "VWAP_BOT_V5_IDX_MCX",
            }
            if register_closed_trade_fn is not None:
                register_closed_trade_fn(row)
            record_journal_fn(row)

            icon = "✅" if net_pnl >= 0 else "❌"
            exit_msg = (
                f"\n{icon} <b>VWAP BOT EXIT #{pos['trade_no']} • {sym}</b>\n"
                f"📌 <code>{pos['contract']}</code> | Exit: ₹{exit_px:.2f} | Net: <b>₹{net_pnl:+,.2f}</b> | <i>{final_reason}</i>"
            )
            notify_fn(exit_msg)
            if self.dashboard_router is not None:
                self.dashboard_router.send_alert("VWAP", exit_msg)

        if state_dirty:
            self._save_state()
        self._push_vwap_dashboard()

    def run_cycle(
        self, now_ist, indices_cfg, fut_contracts, expiries_map,
        fetch_intraday_fn, fetch_chain_fn, fetch_quotes_fn,
        place_order_fn, fetch_charges_fn, record_journal_fn,
        notify_fn, get_next_trade_no_fn, add_day_pnl_fn,
        register_closed_trade_fn=None, ws_feed=None, ai_agent=None,
        tg_ai_chat=None
    ):
        self._reset_if_new_day(now_ist)
        hhmm = now_ist.strftime("%H:%M")
        active_tg_chat = tg_ai_chat if tg_ai_chat is not None else self.tg_ai_chat

        b_latest_map = {}
        b_full_map = {}

        for sym, vcfg in VWAP_INDEX_CONFIGS.items():
            if not vcfg.get("enabled", False):
                continue

            is_mcx = vcfg.get("type") == "MCX_FUT"
            tf_min = int(vcfg.get("tf_min", 15 if is_mcx else 5))
            e_start = MCX_ENTRY_START if is_mcx else INDEX_ENTRY_START
            e_end = MCX_ENTRY_END if is_mcx else INDEX_ENTRY_END

            cfg = indices_cfg.get(sym, {})
            fut_info = fut_contracts.get(sym, {})
            spot_key = cfg.get("spot_key", "")
            fut_key = fut_info.get("instrument_key", "")
            if not spot_key or not fut_key:
                log.info(f"[VWAP SKIP] {sym} missing keys | spot_key={bool(spot_key)} fut_key={bool(fut_key)}")
                continue

            fut_1m = fetch_intraday_fn(fut_key, 1)
            spot_1m = fut_1m if is_mcx else fetch_intraday_fn(spot_key, 1)
            b_tf = self._compute_signals(fut_1m, spot_1m, tf_min=tf_min, is_mcx=is_mcx)
            if b_tf.empty or len(b_tf) < 4:
                log.info(
                    f"[VWAP SKIP] {sym} insufficient candles | "
                    f"fut_1m={0 if fut_1m is None else len(fut_1m)} "
                    f"spot_1m={0 if spot_1m is None else len(spot_1m)} tf_bars={len(b_tf)}"
                )
                continue

            b_full_map[sym] = b_tf
            closed_idx = len(b_tf) - 2
            closed_row = b_tf.iloc[closed_idx]
            b_latest_map[sym] = closed_row

            bar_ts = str(closed_row["timestamp"])
            if self.last_eval_bar_ts.get(sym) == bar_ts:
                continue
            self.last_eval_bar_ts[sym] = bar_ts
            log.info(
                f"[VWAP SCAN] {sym} ({tf_min}m) | Close: {float(closed_row['close']):.2f} | "
                f"VWAP: {float(closed_row['vwap']):.2f} | ATR: {float(closed_row['atr']):.2f} | "
                f"OI_Chg: {float(closed_row['oi_chg']):+.0f}"
            )
            self._save_state()

            if sym in self.active_positions or not (e_start <= hhmm <= e_end):
                if bool(closed_row["strong_bear_cross"]):
                    self.last_bear_idx[sym] = closed_idx
                if bool(closed_row["strong_bull_cross"]):
                    self.last_bull_idx[sym] = closed_idx
                self._save_state()
                continue

            can_enter, _ = self.guard.can_enter_symbol(sym, notify_fn)
            if not can_enter:
                continue

            lb_bear = self.last_bear_idx.get(sym, -999)
            lb_bull = self.last_bull_idx.get(sym, -999)
            was_bear_recent = (0 < (closed_idx - lb_bear) <= LOOKBACK_BREAK)
            was_bull_recent = (0 < (closed_idx - lb_bull) <= LOOKBACK_BREAK)

            oi_ok = (float(closed_row["oi_chg"]) > 0.0) if (USE_OI_FILTER and fut_1m["oi"].sum() > 0) else True
            is_short_sig = (
                was_bear_recent
                and float(closed_row["high"]) >= (float(closed_row["vwap"]) - PULLBACK_ATR * float(closed_row["atr"]))
                and float(closed_row["close"]) < float(closed_row["vwap"])
                and float(closed_row["close"]) < float(closed_row["open"])
                and oi_ok
            )
            is_long_sig = (
                was_bull_recent
                and float(closed_row["low"]) <= (float(closed_row["vwap"]) + PULLBACK_ATR * float(closed_row["atr"]))
                and float(closed_row["close"]) > float(closed_row["vwap"])
                and float(closed_row["close"]) > float(closed_row["open"])
                and oi_ok
            )

            if bool(closed_row["strong_bear_cross"]):
                self.last_bear_idx[sym] = closed_idx
                self._save_state()
            if bool(closed_row["strong_bull_cross"]):
                self.last_bull_idx[sym] = closed_idx
                self._save_state()

            # 1) Universal Consolidation / Chop Guard (सर्व सिंबॉल्ससाठी)
            atr_val = max(float(closed_row["atr"]), 1e-6)
            vwap_val = float(closed_row["vwap"])
            close_val = float(closed_row["close"])
            bar_range = float(closed_row["high"]) - float(closed_row["low"])
            vwap_dist_atr = abs(close_val - vwap_val) / atr_val
            range_atr = bar_range / atr_val

            if vwap_dist_atr < CHOP_VWAP_DIST_ATR_MIN or range_atr < CHOP_RANGE_ATR_MIN:
                log.info(
                    f"[VWAP CHOP SKIP] {sym} compressed | dist_atr={vwap_dist_atr:.2f}, range_atr={range_atr:.2f}"
                )
                continue

            # 2) Universal Day Change % (इंट्राडे सुरुवातीपासून)
            day_open = float(fut_1m["open"].iloc[0]) if (fut_1m is not None and not fut_1m.empty) else close_val
            day_chg_pct = ((close_val - day_open) / max(day_open, 1e-6)) * 100.0
            rally_threshold = ONE_WAY_RALLY_PCT_MCX if is_mcx else ONE_WAY_RALLY_PCT_IDX

            # 3) Universal One-Way Trend Guards
            if day_chg_pct <= ONE_WAY_DROP_PCT_MAX and close_val < vwap_val and is_long_sig:
                log.info(f"[ONE-WAY GUARD] Blocked {sym} BUY during {day_chg_pct:.2f}% drop")
                continue

            if day_chg_pct >= rally_threshold and close_val > vwap_val and is_short_sig:
                log.info(f"[ONE-WAY GUARD] Blocked {sym} SELL/PE during +{day_chg_pct:.2f}% rally")
                continue

            if not (is_short_sig or is_long_sig):
                continue

            spot_entry = float(closed_row["close_spot"])
            if is_short_sig:
                fut_sl = max(float(closed_row["swing_high"]), float(closed_row["high"]))
                fut_risk = fut_sl - float(closed_row["close"])
            else:
                fut_sl = min(float(closed_row["swing_low"]), float(closed_row["low"]))
                fut_risk = float(closed_row["close"]) - fut_sl

            if fut_risk <= vcfg["min_risk"]:
                continue

            ai_side = "PE" if is_short_sig else "CE"
            extend_rally = False
            ai_reason = "NO_AI"
            if ai_agent is not None:
                approved, score, extend_rally, ai_reason = ai_agent.evaluate_entry(
                    sym, ai_side, b_tf, fut_key, float(closed_row["oi_chg"]), now_ist
                )
                if not approved:
                    log.info(f"[VWAP BOT {sym}] Entry blocked by AI Agent: {ai_reason}")
                    continue

            lot_qty = int(cfg.get("lot_size") or 0)
            pnl_units = int(cfg.get("pnl_multiplier") or lot_qty)
            tick_sz = float(cfg.get("tick_size") or 0.05)
            rr = WIDE_SL_RR if fut_risk > vcfg["wide_sl"] else DEFAULT_RR

            if active_tg_chat is not None:
                perm_msg = f"⚡ <b>{sym}</b> मध्ये चांगला <b>{ai_side}</b> सेटअप आला आहे (<code>{ai_reason}</code>). मी ट्रेड घेत आहे!"
                reply = getattr(active_tg_chat, "last_reply", None)
                if self.sandbox_mode or self.paper_mode:
                    allow = self.guard.resolve_timeout_decision(reply)
                else:
                    allow = bool(active_tg_chat.ask_trade_permission_auto(perm_msg, timeout_sec=60))
                if not allow:
                    log.info(f"[VWAP BOT {sym}] Trade skipped (SANDBOX/PAPER auto-take off or user skipped).")
                    continue

            if is_mcx:
                if lot_qty <= 0 or pnl_units <= 0:
                    continue
                side = "SELL" if is_short_sig else "BUY"
                trade_key = fut_key
                order_ltp = spot_entry
                res = place_order_fn(trade_key, lot_qty, side, order_ltp, tick_sz)
                status = str((res or {}).get("status", "")).lower()
                self.guard.record_order_outcome(sym, status, notify_fn)
                if status != "success":
                    continue
                fill_px = float(res["fill_price"])
                t_no = get_next_trade_no_fn()
                est_charges = float(fetch_charges_fn(trade_key, fill_px, fill_px, pnl_units, "MCX_FUT").get("total", 0.0))
                brok_buf = est_charges / max(pnl_units, 1)
                live_delta = 1.0
                contract_label = f"{side} {fut_info.get('trading_symbol', sym + ' FUT')}"
            else:
                step = int(cfg.get("step") or 0)
                valid_exps = expiries_map.get(sym, [])
                today_str = now_ist.strftime("%Y-%m-%d")
                future_exps = [e for e in valid_exps if str(e) >= today_str]
                if step <= 0 or lot_qty <= 0 or not future_exps:
                    log.warning(f"[VWAP BOT {sym}] Invalid option specs/expiry | step={step} lot={lot_qty} exps={valid_exps}")
                    continue
                side = "PE" if is_short_sig else "CE"
                expiry = future_exps[0]
                atm_strike = int(round(spot_entry / step) * step)
                chain = fetch_chain_fn(spot_key, expiry)
                opt = self._find_atm_option(chain, atm_strike, side, lot_qty)
                if not opt:
                    continue
                trade_key = opt["instrument_key"]
                if ws_feed is not None:
                    ws_feed.subscribe([trade_key], mode="full")
                res = place_order_fn(trade_key, lot_qty, "BUY", opt["ltp"], tick_sz)
                status = str((res or {}).get("status", "")).lower()
                self.guard.record_order_outcome(sym, status, notify_fn)
                if status != "success":
                    continue
                fill_px = float(res["fill_price"])
                t_no = get_next_trade_no_fn()
                live_delta = ws_feed.get_live_delta(trade_key, fallback=OPTION_DELTA_FB) if ws_feed is not None else OPTION_DELTA_FB
                est_charges = float(fetch_charges_fn(trade_key, fill_px, fill_px, lot_qty, "INDEX_OPT").get("total", 0.0))
                brok_buf = (est_charges / max(lot_qty, 1)) / max(live_delta, 0.15)
                contract_label = f"BUY {sym} {atm_strike} {side}"

            if is_short_sig:
                spot_sl = spot_entry + fut_risk
                spot_target = spot_entry - (rr * fut_risk)
                trail_trigger = spot_entry - fut_risk
                be_sl_price = spot_entry - brok_buf
                self.last_bear_idx[sym] = -999
            else:
                spot_sl = spot_entry - fut_risk
                spot_target = spot_entry + (rr * fut_risk)
                trail_trigger = spot_entry + fut_risk
                be_sl_price = spot_entry + brok_buf
                self.last_bull_idx[sym] = -999

            self.active_positions[sym] = {
                "trade_no": t_no,
                "symbol": sym,
                "seg_type": "MCX_FUT" if is_mcx else "INDEX_OPT",
                "contract": contract_label,
                "spot_key": spot_key,
                "fut_key": fut_key,
                "trade_key": trade_key,
                "side": side,
                "qty": lot_qty,
                "pnl_units": pnl_units,
                "tick_size": tick_sz,
                "entry_price": fill_px,
                "last_trade_ltp": fill_px,
                "peak_px": fill_px,
                "last_net_mtm": 0.0,
                "unrealized_pnl": 0.0,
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
            self._push_vwap_dashboard(force=True)

            rally_tag = " | <b>RALLY HOLD</b>" if extend_rally else f" | Target (1:{rr}): {spot_target:.2f}"
            entry_msg = (
                f"\n⚡ <b>VWAP BOT ({tf_min}m) ENTRY #{t_no} • {sym}</b>\n"
                f"📌 <b>Contract:</b> <code>{contract_label}</code> x{lot_qty} @ <b>₹{fill_px:.2f}</b>\n"
                f"🎯 <b>Entry:</b> {spot_entry:.2f} | <b>SL:</b> {spot_sl:.2f}{rally_tag}\n"
                f"🧠 <b>AI:</b> <code>{ai_reason}</code>"
            )
            notify_fn(entry_msg)
            if self.dashboard_router is not None:
                self.dashboard_router.send_alert("VWAP", entry_msg)

        self._manage_positions(
            now_ist, b_full_map, b_latest_map, fetch_quotes_fn, place_order_fn,
            fetch_charges_fn, record_journal_fn, notify_fn, add_day_pnl_fn,
            register_closed_trade_fn, ws_feed=ws_feed, ai_agent=ai_agent,
        )
