# ==============================================================================
# FILE: bitmask_dual_shift_v4.py
# Standalone Side-Engine for 32-Bit Composite Dual-Shift Strategy (v4.3 DYN-PCT)
# Includes: Auto Lot Scaling (NIFTY 15k | BN 30k | SENSEX 15k)
#         + Dynamic % SL/TP Scaling (Backtest-Proven: +₹47,005.79 vs Fixed ₹)
#         + Duplicate Exit Protection (Restart-Safe trade_no guard)
#         + Insufficient Balance Telegram Alert + Top-Up Guard
#         + Dedicated Separate Pinned Telegram Dashboard + Router + EOD Reset
#         + Leg-Wise MTM Breakdown + Auto CSV/GSheet Sync
#         + Universal Chop Skip & One-Way Trend Guard
# ==============================================================================
import os
import json
import time
import logging
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone

from auto_lot_manager import evaluate_lots_and_margin, record_bucket_pnl
from telegram_router import format_basket_card, _fmt_signed_inr

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("BITMASK_32_V4")

VIX_STRADDLE_MIN = 11.5

# Universal Chop / One-Way Guard Thresholds
BITMASK_CHOP_VWAP_DIST_ATR_MIN = 0.35
BITMASK_ONE_WAY_MOVE_PCT_MAX   = 2.0

# Dynamic % Risk Management (Spot Move % * Delta * Qty)
OPT_DELTA = 0.50
S1_TP_PCT = 0.0035   # +0.35%
S1_SL_PCT = -0.0025  # -0.25%
S1_EXIT_HHMM = "15:15"

S2_TP_PCT = 0.0025   # +0.25%
S2_SL_PCT = -0.0025  # -0.25%
S2_NEXTDAY_EXIT_HHMM = "09:30"
EOD_CLEAR_HHMM = "15:45"

BITMASK_STATE_FILE = "live_journal/bitmask_32_state.json"
BITMASK_DASHBOARD_STATE_FILE = "live_journal/dashboard_state_32bit.json"

BITMASK_SYMBOLS = {
    "NIFTY":     {"spot_key": "NSE_INDEX|Nifty 50",   "step": 50,  "default_lot": 65},
    "SENSEX":    {"spot_key": "BSE_INDEX|SENSEX",     "step": 100, "default_lot": 20},
    "BANKNIFTY": {"spot_key": "NSE_INDEX|Nifty Bank", "step": 100, "default_lot": 30},
}


class Composite32BitDualShiftEngine:
    """
    Side-car module invoked from main IntradayV3Engine.
    Maintains its own separate pinned Telegram dashboard for 32-Bit Dual-Shift Engine
    and optionally mirrors summary/cards into TelegramDashboardRouter ("32B" + "MAIN").
    """

    def __init__(
        self,
        access_token: str,
        tg_token: str = "",
        tg_chat_id: str = "",
        paper_mode: bool = True,
        dashboard_router=None,
    ):
        self.access_token = access_token
        self.tg_token = tg_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.tg_chat_id = tg_chat_id or os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.paper_mode = bool(paper_mode)
        self.dashboard_router = dashboard_router

        self.s1_triggered_dates = {}
        self.s2_triggered_dates = {}
        self.active_baskets = {}
        self.closed_today = []
        self.latest_vix = 14.0
        self.last_vix_ts = 0.0
        self.latest_scan_info = {}
        self.dashboard_msg_id = self._load_dashboard_id()
        self.pulse_toggle = False
        self._load_state()

    def _headers(self) -> dict:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    def _load_dashboard_id(self):
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        if os.path.isfile(BITMASK_DASHBOARD_STATE_FILE):
            try:
                with open(BITMASK_DASHBOARD_STATE_FILE, "r", encoding="utf-8") as f:
                    st = json.load(f)
                if st.get("date") == today_str and st.get("message_id"):
                    return int(st["message_id"])
            except Exception:
                pass
        return None

    def _save_dashboard_id(self, msg_id: int):
        if not msg_id:
            return
        os.makedirs("live_journal", exist_ok=True)
        try:
            with open(BITMASK_DASHBOARD_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump({"date": datetime.now(IST).strftime("%Y-%m-%d"), "message_id": int(msg_id)}, f)
        except Exception:
            pass

    def _save_state(self):
        os.makedirs("live_journal", exist_ok=True)
        payload = {
            "date": datetime.now(IST).strftime("%Y-%m-%d"),
            "s1_triggered_dates": self.s1_triggered_dates,
            "s2_triggered_dates": self.s2_triggered_dates,
            "active_baskets": self.active_baskets,
            "closed_today": self.closed_today,
        }
        try:
            tmp = BITMASK_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, BITMASK_STATE_FILE)
        except Exception as e:
            log.warning(f"[32BIT STATE] Save error: {e}")

    def _load_state(self):
        if not os.path.isfile(BITMASK_STATE_FILE):
            return
        try:
            with open(BITMASK_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            self.s1_triggered_dates = data.get("s1_triggered_dates", {})
            self.s2_triggered_dates = data.get("s2_triggered_dates", {})
            self.active_baskets = data.get("active_baskets", {})
            if data.get("date") == datetime.now(IST).strftime("%Y-%m-%d"):
                self.closed_today = data.get("closed_today", [])
            closed_nos = {int(t.get("trade_no", -1)) for t in self.closed_today if t.get("trade_no") is not None}
            for b_id in list(self.active_baskets.keys()):
                if int(self.active_baskets[b_id].get("trade_no", -2)) in closed_nos:
                    self.active_baskets.pop(b_id, None)
        except Exception as e:
            log.warning(f"[32BIT STATE] Load error: {e}")

    def clear_active_baskets_eod(self, now_ist: datetime, force: bool = False) -> bool:
        hhmm = now_ist.strftime("%H:%M")
        if not force and hhmm < EOD_CLEAR_HHMM:
            return False
        if not self.active_baskets:
            return False
        log.info(f"[32BIT EOD] Clearing {len(self.active_baskets)} stale active baskets at {hhmm} IST.")
        self.active_baskets.clear()
        self._save_state()
        return True

    @staticmethod
    def _compute_basket_leg_mtm(basket: dict) -> float:
        legs = basket.get("legs") or []
        if not legs:
            return float(basket.get("last_net_mtm", 0.0) or 0.0)
        total = 0.0
        for lg in legs:
            qty = int(lg.get("qty", 1))
            entry = float(lg.get("entry_price", 0.0))
            ltp = float(lg.get("last_ltp", entry))
            tx = str(lg.get("tx_side", "BUY")).upper()
            total += (ltp - entry) * qty if tx == "BUY" else (entry - ltp) * qty
        return round(total, 2)

    @staticmethod
    def compute_dynamic_levels(shift: str, spot_now: float, lot_qty: int, lots: int):
        """Computes dynamic ₹ TP/SL from spot move % × delta × total quantity."""
        total_qty = int(lot_qty) * max(int(lots), 1)
        if shift == "SHIFT1_10AM":
            tp_inr = round(float(spot_now) * S1_TP_PCT * OPT_DELTA * total_qty, 2)
            sl_inr = round(float(spot_now) * S1_SL_PCT * OPT_DELTA * total_qty, 2)
        else:
            tp_inr = round(float(spot_now) * S2_TP_PCT * OPT_DELTA * total_qty, 2)
            sl_inr = round(float(spot_now) * S2_SL_PCT * OPT_DELTA * total_qty, 2)
        return tp_inr, sl_inr

    def _push_router_dashboard(self, force: bool = False):
        if self.dashboard_router is None:
            return
        live_mtm = round(sum(float(b.get("last_net_mtm", 0.0)) for b in self.active_baskets.values()), 2)
        realized = round(sum(float(t.get("pnl", 0.0)) for t in self.closed_today), 2)
        wins = sum(1 for t in self.closed_today if float(t.get("pnl", 0.0)) > 0)
        tot_c = len(self.closed_today)

        cards = []
        for b in self.active_baskets.values():
            item = dict(b)
            item.setdefault("engine_tag", "32B")
            cards.append(format_basket_card(item))

        self.dashboard_router.update_strategy(
            engine="32B",
            realized=realized,
            mtm=live_mtm,
            trades=tot_c,
            wins=wins,
            cards=cards,
            force=force,
        )

    def upsert_32bit_pinned_dashboard(self, now_ist: datetime):
        self._push_router_dashboard()

        if not self.tg_token or not self.tg_chat_id:
            return
        hhmm = now_ist.strftime("%H:%M")
        if hhmm >= "23:36" or hhmm < "08:30":
            return

        self.pulse_toggle = not self.pulse_toggle
        dot = "🟢" if self.pulse_toggle else "🔵"
        mode_lbl = "PAPER" if self.paper_mode else "LIVE"

        live_mtm = round(sum(float(b.get("last_net_mtm", 0.0)) for b in self.active_baskets.values()), 2)
        realized = round(sum(float(t.get("pnl", 0.0)) for t in self.closed_today), 2)
        day_net = round(realized + live_mtm, 2)
        wins = sum(1 for t in self.closed_today if float(t.get("pnl", 0.0)) > 0)
        tot_c = len(self.closed_today)
        wr = int(round((wins / tot_c) * 100.0)) if tot_c > 0 else 0
        net_icon = "🟢" if day_net >= 0 else "🔴"

        lines = [
            f"{dot} <b>32-BIT DUAL-SHIFT ENGINE (v4.3 DYN-PCT)</b> | <code>{hhmm} IST</code> | <code>{mode_lbl}</code>",
            f"────────────────────────────",
            f"💰 <b>32-Bit Net P&amp;L:</b> {net_icon} <b>{_fmt_signed_inr(day_net)}</b> (VIX: <code>{self.latest_vix:.2f}</code>)",
            f"• Realized: <b>{_fmt_signed_inr(realized)}</b> | Live MTM: <b>{_fmt_signed_inr(live_mtm)}</b> | Trades: <b>{tot_c}</b> ({wins}W/{tot_c - wins}L • {wr}%)",
        ]

        if self.active_baskets:
            lines.extend(["", f"🔥 <b>OPEN 32-BIT BASKETS ({len(self.active_baskets)})</b>"])
            for b in self.active_baskets.values():
                item = dict(b)
                item.setdefault("engine_tag", "32B")
                lines.append(f"<code>{format_basket_card(item)}</code>")

        lines.extend(["", f"📡 <b>32-BIT SNAPSHOT STATUS (S1: 10:00 AM | S2: 13:00 PM)</b>"])
        for sym in ("NIFTY", "SENSEX", "BANKNIFTY"):
            info = self.latest_scan_info.get(sym)
            if info:
                lines.append(
                    f"• <b>{sym}:</b> <code>{info['spot']}</code> | PCR <b>{info['pcr']:.2f}</b> | Mask <code>{info['ind_8']}</code> | <code>{info['status']}</code>"
                )
            else:
                lines.append(f"• <b>{sym}:</b> <code>WAITING SNAPSHOT (09:58 / 12:58)</code>")

        if self.closed_today:
            lines.extend(["", f"📒 <b>TODAY'S 32-BIT CLOSED TRADES</b>"])
            for t in self.closed_today[-6:]:
                ic = "✅" if float(t["pnl"]) >= 0 else "❌"
                lines.append(
                    f"• <b>#{t['trade_no']} {t['symbol']}</b> <code>{t['contract']}</code> {ic} <b>{_fmt_signed_inr(float(t['pnl']))}</b> (<i>{t['exit_reason']}</i>)"
                )

        text = "\n".join(lines)[:3950]

        if self.dashboard_msg_id:
            try:
                resp = requests.post(
                    f"https://api.telegram.org/bot{self.tg_token}/editMessageText",
                    json={"chat_id": self.tg_chat_id, "message_id": self.dashboard_msg_id, "text": text, "parse_mode": "HTML"},
                    timeout=8,
                ).json()
                if resp.get("ok") or "message is not modified" in str(resp.get("description", "")).lower():
                    return
            except Exception:
                return

        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                json={"chat_id": self.tg_chat_id, "text": text, "parse_mode": "HTML", "disable_notification": True},
                timeout=8,
            ).json()
            if resp.get("ok"):
                new_id = int(resp["result"]["message_id"])
                self.dashboard_msg_id = new_id
                self._save_dashboard_id(new_id)
                requests.post(
                    f"https://api.telegram.org/bot{self.tg_token}/pinChatMessage",
                    json={"chat_id": self.tg_chat_id, "message_id": new_id, "disable_notification": True},
                    timeout=6,
                )
        except Exception as e:
            log.warning(f"[32BIT DASHBOARD] Telegram error: {e}")

    def fetch_india_vix(self) -> float:
        if (time.time() - self.last_vix_ts) < 60 and self.latest_vix > 0:
            return self.latest_vix
        try:
            enc = requests.utils.quote("NSE_INDEX|India VIX", safe="")
            r = requests.get(
                f"https://api.upstox.com/v3/historical-candle/intraday/{enc}/minutes/15",
                headers=self._headers(),
                timeout=8,
            ).json()
            candles = (r.get("data") or {}).get("candles") or []
            if candles:
                self.latest_vix = float(candles[0][4])
                self.last_vix_ts = time.time()
        except Exception:
            pass
        return self.latest_vix

    def _fetch_15m_with_warmup(self, spot_key: str, fetch_warmup_fn, fetch_intraday_fn) -> pd.DataFrame:
        df_hist = fetch_warmup_fn(spot_key, 15, days_back=8)
        df_intra = fetch_intraday_fn(spot_key, 15)
        frames = [d for d in (df_hist, df_intra) if d is not None and not d.empty]
        if not frames:
            return pd.DataFrame()
        df = (
            pd.concat(frames, ignore_index=True)
            .drop_duplicates("timestamp")
            .sort_values("timestamp")
            .reset_index(drop=True)
        )
        df["hhmm"] = df["timestamp"].dt.strftime("%H:%M")
        df = df[(df["hhmm"] >= "09:15") & (df["hhmm"] <= "15:15")].reset_index(drop=True)
        return df

    def compute_32bit_snapshot(self, df_15m: pd.DataFrame, cur_vix: float, chain: list, spot_now: float, step: int) -> dict:
        if df_15m.empty or len(df_15m) < 55:
            return {}

        x = df_15m.copy()
        c, h, l = x["close"], x["high"], x["low"]
        x["date"] = x["timestamp"].dt.date

        tp = (h + l + c) / 3.0
        rng = (h - l).clip(lower=1.0)
        x["vwap"] = (tp * rng).groupby(x["date"]).cumsum() / rng.groupby(x["date"]).cumsum()

        x["ema9"]  = c.ewm(span=9, adjust=False).mean()
        x["ema21"] = c.ewm(span=21, adjust=False).mean()
        x["ema50"] = c.ewm(span=50, adjust=False).mean()

        delta = c.diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
        x["rsi"] = 100.0 - (100.0 / (1.0 + (gain / loss.replace(0, np.nan))))

        ema12 = c.ewm(span=12, adjust=False).mean()
        ema26 = c.ewm(span=26, adjust=False).mean()
        x["macd"] = ema12 - ema26
        x["macd_sig"] = x["macd"].ewm(span=9, adjust=False).mean()

        tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        x["atr"] = tr.rolling(14).mean()
        x["atr_pct"] = (x["atr"] / c) * 100.0
        x["atr_sma"] = x["atr_pct"].rolling(20).mean()

        up_m, dn_m = h.diff(), -l.diff()
        p_di = 100.0 * pd.Series(np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0), index=x.index).rolling(14).mean() / x["atr"]
        m_di = 100.0 * pd.Series(np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0), index=x.index).rolling(14).mean() / x["atr"]
        x["adx"] = (100.0 * (p_di - m_di).abs() / (p_di + m_di).replace(0, np.nan)).rolling(14).mean().fillna(15.0)

        atr10 = tr.rolling(10).mean()
        hl2 = (h + l) / 2.0
        ub, lb = hl2 + 3.0 * atr10, hl2 - 3.0 * atr10
        st = np.ones(len(x), dtype=int)
        for i in range(1, len(x)):
            if c.iloc[i] > ub.iloc[i - 1]:
                st[i] = 1
            elif c.iloc[i] < lb.iloc[i - 1]:
                st[i] = -1
            else:
                st[i] = st[i - 1]
        x["st"] = st

        r = x.iloc[-2] if len(x) >= 2 else x.iloc[-1]

        b0 = int((r["ema9"] > r["ema21"]) and (r["ema21"] > r["ema50"])) << 0
        b1 = int(r["close"] > r["vwap"]) << 1
        b2 = int(r["rsi"] > 55.0) << 2
        b3 = int((r["macd"] > r["macd_sig"]) and (r["st"] == 1)) << 3
        b4 = int((r["ema9"] < r["ema21"]) and (r["ema21"] < r["ema50"])) << 4
        b5 = int(r["close"] < r["vwap"]) << 5
        b6 = int(r["rsi"] < 45.0) << 6
        b7 = int(r["adx"] >= 22.0) << 7
        b8 = int(r["atr_pct"] > r["atr_sma"]) << 8
        b9 = int(cur_vix > 14.0) << 9

        tot_ce_oi, tot_pe_oi, tot_ce_chg, tot_pe_chg = 0.0, 0.0, 0.0, 0.0
        atm = int(round(spot_now / step) * step)
        atm_iv, atm_gamma, atm_theta = cur_vix, 0.001, 10.0

        for row in (chain or []):
            k = int(round(float(row.get("strike_price", 0))))
            ce_m = (row.get("call_options") or {}).get("market_data") or {}
            pe_m = (row.get("put_options") or {}).get("market_data") or {}
            ce_g = (row.get("call_options") or {}).get("option_greeks") or {}
            pe_g = (row.get("put_options") or {}).get("option_greeks") or {}

            ce_oi, pe_oi = float(ce_m.get("oi") or 0), float(pe_m.get("oi") or 0)
            ce_prev = float(ce_m.get("prev_oi") or ce_oi)
            pe_prev = float(pe_m.get("prev_oi") or pe_oi)
            tot_ce_oi += ce_oi
            tot_pe_oi += pe_oi
            tot_ce_chg += (ce_oi - ce_prev)
            tot_pe_chg += (pe_oi - pe_prev)

            if k == atm:
                iv_c, iv_p = float(ce_g.get("iv") or 0), float(pe_g.get("iv") or 0)
                if iv_c > 0 or iv_p > 0:
                    atm_iv = round((iv_c + iv_p) / (2.0 if (iv_c > 0 and iv_p > 0) else 1.0), 2)
                atm_gamma = float(ce_g.get("gamma") or pe_g.get("gamma") or atm_gamma)
                atm_theta = abs(float(ce_g.get("theta") or pe_g.get("theta") or atm_theta))

        pcr = round(tot_pe_oi / tot_ce_oi, 2) if tot_ce_oi > 0 else 1.00
        prev_pcr = ((tot_pe_oi - tot_pe_chg) / (tot_ce_oi - tot_ce_chg)) if (tot_ce_oi - tot_ce_chg) > 0 else pcr
        chg_pcr = round(pcr - prev_pcr, 3)

        b10 = int(atm_iv > cur_vix) << 10
        b11 = int((atm_gamma / max(atm_theta, 0.1)) > 0.00015) << 11
        b12 = int(pcr > 1.05) << 12
        b13 = int(chg_pcr > 0.0) << 13
        b14 = int(tot_pe_oi > tot_ce_oi) << 14
        b15 = int(tot_pe_chg > tot_ce_chg) << 15

        ind_8_u32 = b0 | b1 | b2 | b3 | b4 | b5 | b6 | b7
        ind_16_u32 = ind_8_u32 | b8 | b9 | b10 | b11 | b12 | b13 | b14 | b15

        s0 = int(b0 > 0) << 0
        s1 = int(b1 > 0) << 1
        s2 = int(b4 > 0) << 2
        s3 = int(r["adx"] < 18.0) << 3

        return {
            "ind_8": f"{ind_8_u32:08b}",
            "ind_16_u32": ind_16_u32,
            "sell_4": f"{(s0 | s1 | s2 | s3):04b}",
            "atr_exp": bool(b8 > 0),
            "pcr": pcr,
            "pcr_ok": bool(b12 > 0) or (tot_ce_oi == 0),
            "vix": cur_vix,
            "vwap": float(r["vwap"]),
            "adx": float(r["adx"]),
        }

    def _find_chain_leg(self, chain: list, strike: int, opt_type: str, tx_side: str, lot_qty: int) -> dict:
        field = "call_options" if opt_type == "CE" else "put_options"
        row = next((r for r in chain if int(round(float(r.get("strike_price", 0)))) == int(strike)), None)
        if not row:
            return {}
        opt = row.get(field) or {}
        ik = opt.get("instrument_key")
        if not ik:
            return {}
        mkt = opt.get("market_data") or {}
        px = float(mkt.get("ask_price") or mkt.get("ltp") or 0) if tx_side == "BUY" else float(mkt.get("bid_price") or mkt.get("ltp") or 0)
        if px <= 0:
            px = float(mkt.get("ltp") or mkt.get("close_price") or 0)
        if px <= 0:
            return {}
        return {
            "instrument_key": ik,
            "strike": int(strike),
            "opt_type": opt_type,
            "tx_side": tx_side,
            "qty": int(lot_qty),
            "ltp": round(px, 2),
        }

    def run_cycle(
        self,
        now_ist: datetime,
        indices_cfg: dict,
        expiries_map: dict,
        fetch_warmup_fn,
        fetch_intraday_fn,
        fetch_chain_fn,
        fetch_quotes_fn,
        place_order_fn,
        fetch_charges_fn,
        record_journal_fn,
        notify_fn,
        get_next_trade_no_fn,
        add_day_pnl_fn,
        register_closed_trade_fn=None,
    ):
        today_str = now_ist.strftime("%Y-%m-%d")
        hhmm = now_ist.strftime("%H:%M")

        # EOD clean reset for stale baskets
        self.clear_active_baskets_eod(now_ist, force=False)

        # 1. Monitor active 32-bit baskets using Dynamic % SL/TP
        if self.active_baskets:
            all_leg_keys = [
                lg["instrument_key"]
                for b in self.active_baskets.values()
                for lg in b.get("legs", [])
            ]
            quotes = fetch_quotes_fn(list(dict.fromkeys(all_leg_keys)))

            for b_id in list(self.active_baskets.keys()):
                b = self.active_baskets[b_id]
                gross_mtm = 0.0
                est_chg = 0.0
                for lg in b["legs"]:
                    q = quotes.get(lg["instrument_key"], {})
                    cur_px = float(q.get("last_price") or lg.get("last_ltp") or lg["entry_price"])
                    lg["last_ltp"] = cur_px
                    pts = (cur_px - lg["entry_price"]) if lg["tx_side"] == "BUY" else (lg["entry_price"] - cur_px)
                    gross_mtm += pts * lg["qty"]
                    est_chg += 55.0

                net_mtm = round(gross_mtm - est_chg, 2)
                b["last_net_mtm"] = net_mtm

                b_lots = max(int(b.get("lots", 1)), 1)
                tp_inr = float(b.get("tp_inr", 2500.0 * b_lots if b["shift"] == "SHIFT1_10AM" else 1800.0 * b_lots))
                sl_inr = float(b.get("sl_inr", -1800.0 * b_lots))

                exit_reason = None
                if b["shift"] == "SHIFT1_10AM":
                    if net_mtm >= tp_inr:
                        exit_reason = f"32BIT_TP_{int(S1_TP_PCT*10000)}BPS"
                    elif net_mtm <= sl_inr:
                        exit_reason = f"32BIT_SL_{int(abs(S1_SL_PCT)*10000)}BPS"
                    elif hhmm >= S1_EXIT_HHMM:
                        exit_reason = "32BIT_EOD_1515"
                else:
                    if net_mtm >= tp_inr:
                        exit_reason = f"32BIT_S2_TP_{int(S2_TP_PCT*10000)}BPS"
                    elif net_mtm <= sl_inr:
                        exit_reason = f"32BIT_S2_SL_{int(abs(S2_SL_PCT)*10000)}BPS"
                    elif (today_str > b["entry_date"]) and (hhmm >= S2_NEXTDAY_EXIT_HHMM):
                        exit_reason = "32BIT_NEXTDAY_0930"

                if exit_reason:
                    self._close_basket(
                        b_id, exit_reason, now_ist,
                        place_order_fn, fetch_charges_fn, record_journal_fn,
                        notify_fn, add_day_pnl_fn, register_closed_trade_fn
                    )

        # 2. Evaluate Snapshot Windows (09:58-10:04 & 12:58-13:04 IST)
        in_s1_window = "09:58" <= hhmm <= "10:04"
        in_s2_window = "12:58" <= hhmm <= "13:04"
        if in_s1_window or in_s2_window:
            cur_vix = self.fetch_india_vix()

            for sym, meta in BITMASK_SYMBOLS.items():
                cfg = indices_cfg.get(sym, {})
                spot_key = cfg.get("spot_key", meta["spot_key"])
                step = int(cfg.get("step", meta["step"]))
                lot_qty = int(cfg.get("lot_size", meta["default_lot"]))
                tick_sz = float(cfg.get("tick_size", 0.05))

                valid_exps = expiries_map.get(sym, [])
                if not valid_exps:
                    continue
                nearest_exp = valid_exps[0]
                is_0dte = (nearest_exp == today_str)

                df_15m = self._fetch_15m_with_warmup(spot_key, fetch_warmup_fn, fetch_intraday_fn)
                if df_15m.empty:
                    continue
                spot_now = float(df_15m["close"].iloc[-1])
                chain = fetch_chain_fn(spot_key, nearest_exp)
                if not chain:
                    continue

                snap = self.compute_32bit_snapshot(df_15m, cur_vix, chain, spot_now, step)
                if not snap:
                    continue

                atm = int(round(spot_now / step) * step)
                ind_8 = snap["ind_8"]
                ind_16_u32 = snap["ind_16_u32"]
                atr_exp = snap["atr_exp"]
                pcr_ok = snap["pcr_ok"]

                # Universal Consolidation / Chop & One-Way Guards
                r_last = df_15m.iloc[-2] if len(df_15m) >= 2 else df_15m.iloc[-1]
                bar_rng = max(float(r_last["high"]) - float(r_last["low"]), 1.0)
                vwap_val = float(snap.get("vwap", spot_now))
                vwap_dist_atr = abs(spot_now - vwap_val) / bar_rng
                day_open_px = float(df_15m["open"].iloc[0]) if not df_15m.empty else spot_now
                day_chg_pct = ((spot_now - day_open_px) / max(day_open_px, 1e-6)) * 100.0

                is_chop = vwap_dist_atr < BITMASK_CHOP_VWAP_DIST_ATR_MIN
                is_one_way_up = (day_chg_pct >= BITMASK_ONE_WAY_MOVE_PCT_MAX) and (spot_now > vwap_val)
                is_one_way_dn = (day_chg_pct <= -BITMASK_ONE_WAY_MOVE_PCT_MAX) and (spot_now < vwap_val)

                status_txt = f"S1:{ind_8} | S2:{snap['sell_4']}"

                if in_s1_window and self.s1_triggered_dates.get(sym) != today_str:
                    self.s1_triggered_dates[sym] = today_str
                    self._save_state()

                    if is_0dte:
                        status_txt = f"SKIP_0DTE ({nearest_exp})"
                        log.info(f"[32BIT S1] {sym} skipped (0-DTE Expiry Today: {nearest_exp})")
                    else:
                        strat_bit, rule_tag, strat_name, leg_specs = 0, None, None, []
                        if ind_8 == "11110000" and atr_exp:
                            strat_bit, rule_tag, strat_name = 18, "R1_11110000_ATR", "Long Straddle"
                            leg_specs = [(atm, "CE", "BUY", lot_qty), (atm, "PE", "BUY", lot_qty)]
                        elif ind_8 == "11010010" and atr_exp and cur_vix >= VIX_STRADDLE_MIN:
                            strat_bit, rule_tag, strat_name = 18, "R2_11010010_ATR_VIX11.5", "Long Straddle"
                            leg_specs = [(atm, "CE", "BUY", lot_qty), (atm, "PE", "BUY", lot_qty)]
                        elif ind_8 == "10001111" and (atr_exp or pcr_ok):
                            strat_bit, rule_tag, strat_name = 16, "R3_10001111_BULL", "Buy Call"
                            leg_specs = [(atm, "CE", "BUY", lot_qty)]
                        elif ind_8 == "10100001" and cur_vix >= VIX_STRADDLE_MIN:
                            strat_bit, rule_tag, strat_name = 18, "R4_10100001_SPRING_VIX11.5", "Long Straddle"
                            leg_specs = [(atm, "CE", "BUY", lot_qty), (atm, "PE", "BUY", lot_qty)]

                        if leg_specs and is_chop:
                            status_txt = f"SKIP_CHOP ({ind_8})"
                            log.info(f"[32BIT CHOP SKIP] {sym} compressed around VWAP; skipping S1.")
                            leg_specs = []
                        elif strat_name == "Long Straddle" and (is_one_way_up or is_one_way_dn):
                            status_txt = f"SKIP_ONE_WAY ({day_chg_pct:+.2f}%)"
                            log.info(f"[32BIT ONE-WAY GUARD] {sym} straddle skipped ({day_chg_pct:+.2f}%).")
                            leg_specs = []

                        if leg_specs:
                            mask_32 = f"{(1 << strat_bit) >> 16:016b}_{ind_16_u32:016b}"
                            status_txt = f"ACTIVE {rule_tag}"
                            self._open_basket(
                                sym=sym, shift="SHIFT1_10AM", rule_tag=rule_tag,
                                strat_name=strat_name, mask_32=mask_32, expiry=nearest_exp,
                                chain=chain, leg_specs=leg_specs, tick_sz=tick_sz,
                                spot_now=spot_now, base_lot_qty=lot_qty,
                                now_ist=now_ist, place_order_fn=place_order_fn,
                                notify_fn=notify_fn, get_next_trade_no_fn=get_next_trade_no_fn,
                            )
                        elif status_txt.startswith("S1:"):
                            status_txt = f"S1_NO_MATCH ({ind_8})"

                if in_s2_window and self.s2_triggered_dates.get(sym) != today_str:
                    self.s2_triggered_dates[sym] = today_str
                    self._save_state()

                    sm = snap["sell_4"]
                    if sm in ("1011", "0010"):
                        if is_chop or is_one_way_dn:
                            status_txt = f"S2_GUARD_SKIP ({sm})"
                            log.info(f"[32BIT S2 GUARD] {sym} skipped ({sm}, chop={is_chop}, dn={is_one_way_dn}).")
                        else:
                            leg_specs = [
                                (atm - 5 * step, "PE", "BUY", lot_qty),
                                (atm - 2 * step, "PE", "SELL", lot_qty),
                            ]
                            mask_32 = f"{(1 << 24) >> 16:016b}_{ind_16_u32:016b}"
                            status_txt = f"ACTIVE R5_SELL_{sm}"
                            self._open_basket(
                                sym=sym, shift="SHIFT2_1PM", rule_tag=f"R5_SELL_{sm}",
                                strat_name="Bull Put Spread", mask_32=mask_32, expiry=nearest_exp,
                                chain=chain, leg_specs=leg_specs, tick_sz=tick_sz,
                                spot_now=spot_now, base_lot_qty=lot_qty,
                                now_ist=now_ist, place_order_fn=place_order_fn,
                                notify_fn=notify_fn, get_next_trade_no_fn=get_next_trade_no_fn,
                            )
                    else:
                        status_txt = f"S2_NO_MATCH ({sm})"

                self.latest_scan_info[sym] = {
                    "spot": int(round(spot_now)),
                    "pcr": snap["pcr"],
                    "ind_8": ind_8,
                    "status": status_txt,
                }

        # 3. Update Separate Pinned Telegram Dashboard + Router
        self.upsert_32bit_pinned_dashboard(now_ist)

    def _open_basket(
        self, sym, shift, rule_tag, strat_name, mask_32, expiry,
        chain, leg_specs, tick_sz, spot_now, base_lot_qty,
        now_ist, place_order_fn, notify_fn, get_next_trade_no_fn
    ):
        basket_id = f"{sym}__{shift}__{now_ist.strftime('%Y%m%d')}"
        if basket_id in self.active_baskets:
            return

        resolved_legs = []
        for k, otype, tx, qty in leg_specs:
            lg = self._find_chain_leg(chain, k, otype, tx, qty)
            if not lg:
                log.warning(f"[32BIT {sym}] Missing option quote for {k} {otype}; skipping basket.")
                return
            resolved_legs.append(lg)

        cost_1lot = round(sum(lg["ltp"] * lg["qty"] for lg in resolved_legs if lg["tx_side"] == "BUY"), 2)
        can_trade, lots, status_msg = evaluate_lots_and_margin(
            index_name=sym,
            cost_1lot=cost_1lot,
            paper_mode=self.paper_mode,
            access_token=self.access_token,
            tg_send_fn=notify_fn,
        )
        if not can_trade:
            log.warning(f"[32BIT {sym}] Trade skipped due to insufficient margin: {status_msg}")
            return

        for lg in resolved_legs:
            lg["qty"] = int(lg["qty"]) * int(lots)

        filled_legs = []
        for lg in resolved_legs:
            res = place_order_fn(lg["instrument_key"], lg["qty"], lg["tx_side"], lg["ltp"], tick_sz)
            if res.get("status") != "success":
                log.error(f"[32BIT {sym}] Order failed on {lg['strike']} {lg['opt_type']}: {res}")
                return
            filled_legs.append({
                "instrument_key": lg["instrument_key"],
                "strike": lg["strike"],
                "opt_type": lg["opt_type"],
                "tx_side": lg["tx_side"],
                "qty": lg["qty"],
                "entry_price": float(res["fill_price"]),
                "last_ltp": float(res["fill_price"]),
            })

        tp_inr, sl_inr = self.compute_dynamic_levels(shift, spot_now, base_lot_qty, lots)
        t_no = get_next_trade_no_fn()
        basket_obj = {
            "trade_no": t_no,
            "symbol": sym,
            "engine_tag": "32B",
            "shift": shift,
            "rule_tag": rule_tag,
            "strat_name": strat_name,
            "mask_32": mask_32,
            "expiry": expiry,
            "lots": int(lots),
            "spot_entry": round(float(spot_now), 2),
            "tp_inr": tp_inr,
            "sl_inr": sl_inr,
            "entry_date": now_ist.strftime("%Y-%m-%d"),
            "entry_time": now_ist.strftime("%H:%M:%S"),
            "tick_size": tick_sz,
            "legs": filled_legs,
            "last_net_mtm": 0.0,
        }
        self.active_baskets[basket_id] = basket_obj
        self._save_state()
        self._push_router_dashboard(force=True)

        sl_pct_lbl = abs(S1_SL_PCT if shift == "SHIFT1_10AM" else S2_SL_PCT) * 100
        tp_pct_lbl = (S1_TP_PCT if shift == "SHIFT1_10AM" else S2_TP_PCT) * 100
        entry_msg = (
            f"\n🧬 <b>32-BIT ENGINE ENTRY #{t_no} • {sym} ({shift} | {lots} Lot{'s' if lots > 1 else ''})</b>\n"
            f"📌 <b>Rule:</b> <code>{rule_tag}</code> → <b>{strat_name}</b>\n"
            f"<code>{format_basket_card(basket_obj)}</code>\n"
            f"🛡️ <b>SL (-{sl_pct_lbl:.2f}%):</b> ₹{sl_inr:,.0f} | <b>TP (+{tp_pct_lbl:.2f}%):</b> +₹{tp_inr:,.0f}\n"
            f"🔢 <b>32-Bit Mask:</b> <code>{mask_32}</code>"
        )
        notify_fn(entry_msg)
        if self.dashboard_router is not None:
            self.dashboard_router.send_alert("32B", entry_msg)

    def _close_basket(
        self, basket_id, exit_reason, now_ist,
        place_order_fn, fetch_charges_fn, record_journal_fn,
        notify_fn, add_day_pnl_fn, register_closed_trade_fn=None
    ):
        b = self.active_baskets.get(basket_id)
        if not b:
            return

        t_no = b.get("trade_no")
        if any(t.get("trade_no") == t_no for t in self.closed_today):
            log.warning(f"[32BIT STATE] Trade #{t_no} already closed today; clearing stale basket {basket_id}.")
            self.active_baskets.pop(basket_id, None)
            self._save_state()
            return

        self.active_baskets.pop(basket_id, None)
        self._save_state()

        ordered_legs = sorted(b["legs"], key=lambda x: 0 if x["tx_side"] == "SELL" else 1)
        tot_gross, tot_brk, tot_tax, tot_chg = 0.0, 0.0, 0.0, 0.0
        leg_summaries = []

        for lg in ordered_legs:
            close_side = "BUY" if lg["tx_side"] == "SELL" else "SELL"
            cur_ltp = float(lg.get("last_ltp") or lg["entry_price"])
            res = place_order_fn(lg["instrument_key"], lg["qty"], close_side, cur_ltp, b.get("tick_size", 0.05))
            exit_px = float(res["fill_price"]) if res.get("status") == "success" else cur_ltp

            is_short = lg["tx_side"] == "SELL"
            pts = (lg["entry_price"] - exit_px) if is_short else (exit_px - lg["entry_price"])
            gross = round(pts * lg["qty"], 2)
            buy_p = exit_px if is_short else lg["entry_price"]
            sell_p = lg["entry_price"] if is_short else exit_px
            ch = fetch_charges_fn(lg["instrument_key"], buy_p, sell_p, int(lg["qty"]), "INDEX_OPT")

            tot_gross += gross
            tot_brk += ch["brokerage"]
            tot_tax += ch["taxes_other"]
            tot_chg += ch["total"]
            leg_summaries.append(f"{lg['strike']}{lg['opt_type']}:{exit_px:.1f}")

        net_pnl = round(tot_gross - tot_chg, 2)
        day_pnl_after = add_day_pnl_fn(net_pnl)

        record_bucket_pnl(b["symbol"], net_pnl)

        b_lots = max(int(b.get("lots", 1)), 1)
        journal_row = {
            "trade_no": t_no,
            "date": now_ist.strftime("%Y-%m-%d"),
            "entry_time": b["entry_time"],
            "exit_time": now_ist.strftime("%H:%M:%S"),
            "symbol": b["symbol"],
            "contract": "+".join(f"{l['strike']}{l['opt_type']}" for l in b["legs"]),
            "side": b["strat_name"],
            "qty": sum(int(l["qty"]) for l in b["legs"]),
            "pnl_units": sum(int(l["qty"]) for l in b["legs"]),
            "entry_price": round(sum(l["entry_price"] for l in b["legs"]), 2),
            "exit_price": round(sum(float(l.get("last_ltp") or l["entry_price"]) for l in b["legs"]), 2),
            "peak_price": round(sum(float(l.get("last_ltp") or l["entry_price"]) for l in b["legs"]), 2),
            "max_r": 0.0,
            "points": round(tot_gross / max(b["legs"][0]["qty"], 1), 2),
            "sl": float(b.get("sl_inr", -1800.0 * b_lots)),
            "target": float(b.get("tp_inr", 2500.0 * b_lots if b["shift"] == "SHIFT1_10AM" else 1800.0 * b_lots)),
            "exit_reason": exit_reason,
            "gross_pnl": round(tot_gross, 2),
            "brokerage": round(tot_brk, 2),
            "taxes_other": round(tot_tax, 2),
            "charges": round(tot_chg, 2),
            "pnl": net_pnl,
            "day_pnl": day_pnl_after,
            "setup": f"32BIT_{b['rule_tag']}",
            "code_version": "32BIT_V4.3_DYN_PCT",
        }
        self.closed_today.append(journal_row)
        self._save_state()
        self._push_router_dashboard(force=True)

        if register_closed_trade_fn is not None:
            register_closed_trade_fn(journal_row)
        record_journal_fn(journal_row)

        icon = "✅" if net_pnl >= 0 else "❌"
        exit_msg = (
            f"\n{icon} <b>32-BIT EXIT #{t_no} • {b['symbol']} ({b_lots}L)</b> ({b['rule_tag']})\n"
            f"📊 <b>Exit:</b> <code>{' | '.join(leg_summaries)}</code> | <b>Net P&amp;L:</b> <b>{_fmt_signed_inr(net_pnl)}</b> | <i>{exit_reason}</i>"
        )
        notify_fn(exit_msg)
        if self.dashboard_router is not None:
            self.dashboard_router.send_alert("32B", exit_msg)
