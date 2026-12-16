# ==============================================================================
# FILE: bitmask_dual_shift_v4.py
# Standalone Side-Engine for 32-Bit Composite Dual-Shift Strategy (v4.1)
# Shift 1 (09:58 - 10:05 IST): Morning Option Buying (R1, R2, R3, R4 | VIX >= 11.5 | 0-DTE Skip)
# Shift 2 (12:58 - 13:05 IST): Afternoon Bull Put Spread (R5: Sell_Mask 1011 / 0010)
# ==============================================================================
import os
import json
import time
import logging
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("BITMASK_32_V4")

VIX_STRADDLE_MIN = 11.5
S1_TP_INR = 2500.0
S1_SL_INR = -1800.0
S1_EXIT_HHMM = "15:15"

S2_TP_INR = 1800.0
S2_SL_INR = -1800.0
S2_NEXTDAY_EXIT_HHMM = "09:30"

BITMASK_STATE_FILE = "live_journal/bitmask_32_state.json"

BITMASK_SYMBOLS = {
    "NIFTY":     {"spot_key": "NSE_INDEX|Nifty 50",   "step": 50,  "default_lot": 65},
    "SENSEX":    {"spot_key": "BSE_INDEX|SENSEX",     "step": 100, "default_lot": 20},
    "BANKNIFTY": {"spot_key": "NSE_INDEX|Nifty Bank", "step": 100, "default_lot": 30},
}


class Composite32BitDualShiftEngine:
    """
    Side-car module invoked from main IntradayV3Engine.
    Reuses main engine's Upstox fetchers, order executor, journal & Telegram alerts.
    """

    def __init__(self, access_token: str):
        self.access_token = access_token
        self.s1_triggered_dates = {}   # {sym: "YYYY-MM-DD"}
        self.s2_triggered_dates = {}   # {sym: "YYYY-MM-DD"}
        self.active_baskets = {}       # {basket_id: dict}
        self.latest_vix = 14.0
        self.last_vix_ts = 0.0
        self.latest_scan_status = {}
        self._load_state()

    def _headers(self) -> dict:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    def _save_state(self):
        os.makedirs("live_journal", exist_ok=True)
        payload = {
            "s1_triggered_dates": self.s1_triggered_dates,
            "s2_triggered_dates": self.s2_triggered_dates,
            "active_baskets": self.active_baskets,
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
        except Exception as e:
            log.warning(f"[32BIT STATE] Load error: {e}")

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

        # Use last completed 15m candle (or latest candle at snapshot time)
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

        # Option Chain Microstructure Bits 10..15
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
    ):
        """
        Called once per main-bot loop cycle:
          1. Monitors active 32-bit baskets for TP / SL / EOD / Next-Day 09:30 exit.
          2. Evaluates Shift 1 snapshot (09:58 - 10:04 IST).
          3. Evaluates Shift 2 snapshot (12:58 - 13:04 IST).
        """
        today_str = now_ist.strftime("%Y-%m-%d")
        hhmm = now_ist.strftime("%H:%M")

        # ------------------------------------------------------------------
        # A. MANAGE ACTIVE 32-BIT BASKETS (TP / SL / TIME EXIT)
        # ------------------------------------------------------------------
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

                exit_reason = None
                if b["shift"] == "SHIFT1_10AM":
                    if net_mtm >= S1_TP_INR:
                        exit_reason = "32BIT_TP_2500"
                    elif net_mtm <= S1_SL_INR:
                        exit_reason = "32BIT_SL_1800"
                    elif hhmm >= S1_EXIT_HHMM:
                        exit_reason = "32BIT_EOD_1515"
                else:
                    if net_mtm >= S2_TP_INR:
                        exit_reason = "32BIT_S2_TP_1800"
                    elif net_mtm <= S2_SL_INR:
                        exit_reason = "32BIT_S2_SL_1800"
                    elif (today_str > b["entry_date"]) and (hhmm >= S2_NEXTDAY_EXIT_HHMM):
                        exit_reason = "32BIT_NEXTDAY_0930"

                if exit_reason:
                    self._close_basket(
                        b_id, exit_reason, now_ist,
                        place_order_fn, fetch_charges_fn, record_journal_fn,
                        notify_fn, get_next_trade_no_fn, add_day_pnl_fn
                    )

        # ------------------------------------------------------------------
        # B. SNAPSHOT ENTRY WINDOWS (SHIFT 1: 09:58-10:04 | SHIFT 2: 12:58-13:04)
        # ------------------------------------------------------------------
        in_s1_window = "09:58" <= hhmm <= "10:04"
        in_s2_window = "12:58" <= hhmm <= "13:04"
        if not (in_s1_window or in_s2_window):
            return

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

            # --- SHIFT 1 (10:00 AM OPTION BUYING) ---
            if in_s1_window and self.s1_triggered_dates.get(sym) != today_str:
                self.s1_triggered_dates[sym] = today_str
                self._save_state()

                if is_0dte:
                    log.info(f"[32BIT S1] {sym} skipped (0-DTE Expiry Today: {nearest_exp})")
                    continue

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

                if leg_specs:
                    mask_32 = f"{(1 << strat_bit) >> 16:016b}_{ind_16_u32:016b}"
                    self._open_basket(
                        sym=sym, shift="SHIFT1_10AM", rule_tag=rule_tag,
                        strat_name=strat_name, mask_32=mask_32, expiry=nearest_exp,
                        chain=chain, leg_specs=leg_specs, tick_sz=tick_sz,
                        now_ist=now_ist, place_order_fn=place_order_fn,
                        notify_fn=notify_fn, get_next_trade_no_fn=get_next_trade_no_fn,
                    )

            # --- SHIFT 2 (13:00 PM BULL PUT SPREAD) ---
            if in_s2_window and self.s2_triggered_dates.get(sym) != today_str:
                self.s2_triggered_dates[sym] = today_str
                self._save_state()

                sm = snap["sell_4"]
                if sm in ("1011", "0010"):
                    # Hedge leg first (BUY), then short leg (SELL) for margin benefit
                    leg_specs = [
                        (atm - 5 * step, "PE", "BUY", lot_qty),
                        (atm - 2 * step, "PE", "SELL", lot_qty),
                    ]
                    mask_32 = f"{(1 << 24) >> 16:016b}_{ind_16_u32:016b}"
                    self._open_basket(
                        sym=sym, shift="SHIFT2_1PM", rule_tag=f"R5_SELL_{sm}",
                        strat_name="Bull Put Spread", mask_32=mask_32, expiry=nearest_exp,
                        chain=chain, leg_specs=leg_specs, tick_sz=tick_sz,
                        now_ist=now_ist, place_order_fn=place_order_fn,
                        notify_fn=notify_fn, get_next_trade_no_fn=get_next_trade_no_fn,
                    )

    def _open_basket(
        self, sym, shift, rule_tag, strat_name, mask_32, expiry,
        chain, leg_specs, tick_sz, now_ist, place_order_fn, notify_fn, get_next_trade_no_fn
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

        t_no = get_next_trade_no_fn()
        self.active_baskets[basket_id] = {
            "trade_no": t_no,
            "symbol": sym,
            "shift": shift,
            "rule_tag": rule_tag,
            "strat_name": strat_name,
            "mask_32": mask_32,
            "expiry": expiry,
            "entry_date": now_ist.strftime("%Y-%m-%d"),
            "entry_time": now_ist.strftime("%H:%M:%S"),
            "tick_size": tick_sz,
            "legs": filled_legs,
            "last_net_mtm": 0.0,
        }
        self._save_state()

        legs_txt = " + ".join(
            f"{l['tx_side']} {l['strike']}{l['opt_type']} @ ₹{l['entry_price']:.2f}"
            for l in filled_legs
        )
        notify_fn(
            f"\n🧬 <b>32-BIT ENGINE ENTRY #{t_no} • {sym} ({shift})</b>\n"
            f"📌 <b>Rule:</b> <code>{rule_tag}</code> → <b>{strat_name}</b>\n"
            f"📊 <b>Legs:</b> <code>{legs_txt}</code>\n"
            f"🔢 <b>32-Bit Mask:</b> <code>{mask_32}</code>"
        )

    def _close_basket(
        self, basket_id, exit_reason, now_ist,
        place_order_fn, fetch_charges_fn, record_journal_fn,
        notify_fn, get_next_trade_no_fn, add_day_pnl_fn
    ):
        b = self.active_baskets.get(basket_id)
        if not b:
            return

        # Close short legs first, then long legs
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

        self.active_baskets.pop(basket_id, None)
        self._save_state()

        journal_row = {
            "trade_no": b["trade_no"],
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
            "sl": S1_SL_INR if b["shift"] == "SHIFT1_10AM" else S2_SL_INR,
            "target": S1_TP_INR if b["shift"] == "SHIFT1_10AM" else S2_TP_INR,
            "exit_reason": exit_reason,
            "gross_pnl": round(tot_gross, 2),
            "brokerage": round(tot_brk, 2),
            "taxes_other": round(tot_tax, 2),
            "charges": round(tot_chg, 2),
            "pnl": net_pnl,
            "day_pnl": day_pnl_after,
            "setup": f"32BIT_{b['rule_tag']}",
            "code_version": "32BIT_V4.1",
        }
        record_journal_fn(journal_row)

        icon = "✅" if net_pnl >= 0 else "❌"
        notify_fn(
            f"\n{icon} <b>32-BIT EXIT #{b['trade_no']} • {b['symbol']}</b> ({b['rule_tag']})\n"
            f"📊 <b>Exit:</b> <code>{' | '.join(leg_summaries)}</code> | <b>Net P&amp;L:</b> <b>₹{net_pnl:+,.2f}</b> | <i>{exit_reason}</i>"
        )
