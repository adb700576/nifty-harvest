# ==============================================================================
# FILE: equity_2sell_engine.py
# Standalone Side-Car Engine for Nifty 500 5-Year Proven 2-SELL Bitmask Rules
# Rules    : SELL [00000100] (Sniper) | SELL [01000110] (High-Vol)
# Shadow   : 7x 16-Bit Paper/Shadow Candidates (JSONL log only, NO live orders)
# Backtest : 2022-2026 (5/5 Years Green | Net: ₹+1,89,777.35 on ₹1L/trade)
# Risk     : DYNAMIC ADR14% (TP 0.80x ADR | SL 0.40x ADR | C2C 0.40x TP | Trail)
# Safety   : Persistent JSON State (incl. Trailed SL) + Once-Per-Day 09:45 AM Scan + EOD 15:15 Exit
#            + Universal Chop Skip & One-Way Trend Guard + Shadow Clash Guard
# ==============================================================================
import os
import io
import gzip
import json
import math
import logging
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("EQUITY_2SELL_ENGINE")

STATE_FILE = "live_journal/equity_2sell_state.json"
SHADOW_16BIT_LOG = "live_journal/shadow_16bit_candidates.jsonl"

# Locked 5-Year Out-of-Sample Proven Rules (2022-2026)
SELL_BITMASKS = {"00000100", "01000110"}

# Shadow-Only 16-Bit Candidate Rules (Paper/Audit ONLY — NEVER place live orders)
ENABLE_16BIT_SHADOW_LOGGING = os.getenv("EQ_ENABLE_16BIT_SHADOW", "true").lower() == "true"
ALLOW_16BIT_LIVE_ORDERS = False  # Hard-locked: 16-bit rules cannot trigger broker orders
SKIP_ON_OPPOSITE_CLASH = True
SHADOW_16BIT_RULES = {
    ("BUY",  "0001000000110110"): "magic16_buy_top1_n19",
    ("BUY",  "0001000000110010"): "magic16_buy_top2_n15",
    ("SELL", "1001000000010110"): "magic16_sell_dual_sec",
    ("SELL", "1101000000111110"): "magic16_sell_n10",
    ("SELL", "1101000000100111"): "magic16_sell_n6_a",
    ("SELL", "1001001110110111"): "magic16_sell_dual_1m_primary",
    ("SELL", "1101000000110110"): "magic16_sell_high_n29_audit",
}

# Scan & Exit Windows (IST)
SCAN_WINDOW_START = "09:46"
SCAN_WINDOW_END   = "09:58"
EQ_EOD_EXIT       = "15:15"

# Strategy & Risk Parameters
DEFAULT_CAPITAL_PER_TRADE = float(os.getenv("EQUITY_CAPITAL_PER_TRADE", "100000"))
MAX_CONCURRENT_TRADES     = int(os.getenv("EQUITY_MAX_TRADES", "5"))
MIN_TURN_CR               = 5.0      # Minimum turnover till 09:45 AM (₹ Cr)

# Universal Chop / One-Way Guard Thresholds
EQ_CHOP_VWAP_DIST_ATR_MIN = 0.35
EQ_CHOP_RANGE_ATR_MIN     = 0.85
EQ_ONE_WAY_RALLY_PCT_MIN  = 3.5

# Fallback Fixed % (only if ADR14% is missing)
DEFAULT_TP_PCT          = 0.0300
DEFAULT_SL_PCT          = -0.0150
DEFAULT_C2C_PCT         = 0.0120
DEFAULT_TRAIL_START_PCT = 0.0200
DEFAULT_TRAIL_STEP_PCT  = 0.0050


class Equity2SellEngine:
    def __init__(self, access_token: str = "", paper_mode: bool = True, capital_per_trade: float = DEFAULT_CAPITAL_PER_TRADE):
        self.access_token = (access_token or os.getenv("UPSTOX_ACCESS_TOKEN", "")).strip()
        self.paper_mode = bool(paper_mode)
        self.capital_per_trade = float(capital_per_trade)

        self.active_positions = {}   # key: f"{symbol}__SELL__{mask}"
        self.last_scan_date = ""
        self.sym_to_key = {}
        self.n500_pairs = []
        self._shadow_seen = set()
        self._load_state()

    def _headers(self) -> dict:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.access_token}",
        }

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            payload = {
                "last_scan_date": self.last_scan_date,
                "active_positions": self.active_positions,
            }
            tmp_path = STATE_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            log.warning(f"[EQ_2SELL STATE] Save error: {e}")

    def _append_shadow_16bit(self, record: dict):
        if not ENABLE_16BIT_SHADOW_LOGGING or ALLOW_16BIT_LIVE_ORDERS:
            return
        try:
            os.makedirs(os.path.dirname(SHADOW_16BIT_LOG), exist_ok=True)
            with open(SHADOW_16BIT_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            log.warning(f"[EQ_2SELL SHADOW_16BIT] Log error: {e}")

    def _flush_shadow_hits(self, today_str: str, hits: list[dict]):
        """Deduplicates same-day/same-symbol shadow hits and skips BUY+SELL clashes."""
        if not hits or not ENABLE_16BIT_SHADOW_LOGGING or ALLOW_16BIT_LIVE_ORDERS:
            return
        by_sym: dict[str, list[dict]] = {}
        for h in hits:
            by_sym.setdefault(h["symbol"], []).append(h)

        for sym, grp in by_sym.items():
            sides = {x["side"] for x in grp}
            if len(sides) > 1 and SKIP_ON_OPPOSITE_CLASH:
                log.info(f"[EQ_2SELL SHADOW_16BIT] Skipped BUY+SELL clash on {today_str} {sym}")
                continue
            for side in sorted(sides):
                side_hits = sorted(
                    [x for x in grp if x["side"] == side],
                    key=lambda r: float(r.get("turn_cr", 0.0)),
                    reverse=True,
                )
                top = side_hits[0]
                dedup_key = (today_str, sym, side, top["mask16"])
                if dedup_key in self._shadow_seen:
                    continue
                self._shadow_seen.add(dedup_key)
                self._append_shadow_16bit({
                    "ts_ist": datetime.now(IST).isoformat(),
                    "date": today_str,
                    "confirm_candle": "09:15-09:30_ref_0945_scan",
                    "preferred_entry": "09:30",
                    "symbol": sym,
                    "side": side,
                    "mask16": top["mask16"],
                    "rule_tag": top["rule_tag"],
                    "price": top["price"],
                    "adr14_pct": top["adr14_pct"],
                    "turn_cr": top["turn_cr"],
                    "live_order_allowed": ALLOW_16BIT_LIVE_ORDERS,
                })

    def _load_state(self):
        if not os.path.isfile(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            self.last_scan_date = str(data.get("last_scan_date", ""))
            self.active_positions = data.get("active_positions", {}) or {}
            log.info(
                f"[EQ_2SELL STATE LOADED] Active: {len(self.active_positions)} | "
                f"Last Scan: {self.last_scan_date or 'None'}"
            )
        except Exception as e:
            log.warning(f"[EQ_2SELL STATE] Load error: {e}")

    def _load_nifty500_universe(self):
        if self.n500_pairs:
            return
        try:
            nse_gz = requests.get(
                "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
                timeout=25,
            ).content
            nse_data = json.loads(gzip.decompress(nse_gz))
            self.sym_to_key = {
                r["trading_symbol"]: r["instrument_key"]
                for r in nse_data
                if r.get("segment") == "NSE_EQ" and r.get("instrument_type") == "EQ"
            }
            try:
                csv_txt = requests.get(
                    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=12,
                ).text
                n500_syms = pd.read_csv(io.StringIO(csv_txt))["Symbol"].str.strip().tolist()
            except Exception:
                n500_syms = list(self.sym_to_key.keys())[:500]
            self.n500_pairs = [(s, self.sym_to_key[s]) for s in n500_syms if s in self.sym_to_key]
            log.info(f"[EQ_2SELL] Loaded {len(self.n500_pairs)} Nifty 500 equity symbols.")
        except Exception as e:
            log.warning(f"[EQ_2SELL] Universe load error: {e}")

    @staticmethod
    def compute_dynamic_adr_params(adr14_pct: float) -> dict:
        if adr14_pct and adr14_pct > 0:
            adr_dec = float(adr14_pct) / 100.0
            tp_pct = max(adr_dec * 0.80, 0.010)
            sl_pct = -max(adr_dec * 0.40, 0.005)
            c2c_pct = tp_pct * 0.40
            trail_start_pct = tp_pct * 0.67
            trail_step_pct = max(tp_pct * 0.17, 0.002)
            return {
                "adr14_pct": round(float(adr14_pct), 2),
                "tp_pct": round(tp_pct, 5),
                "sl_pct": round(sl_pct, 5),
                "c2c_pct": round(c2c_pct, 5),
                "trail_start_pct": round(trail_start_pct, 5),
                "trail_step_pct": round(trail_step_pct, 5),
            }
        return {
            "adr14_pct": 0.0,
            "tp_pct": DEFAULT_TP_PCT,
            "sl_pct": DEFAULT_SL_PCT,
            "c2c_pct": DEFAULT_C2C_PCT,
            "trail_start_pct": DEFAULT_TRAIL_START_PCT,
            "trail_step_pct": DEFAULT_TRAIL_STEP_PCT,
        }

    @staticmethod
    def _build_16bit_mask(row, grp_slice: pd.DataFrame, prev_c: float, pdh: float) -> str:
        entry = float(row["close"])
        hi_win = float(grp_slice["high"].max())
        lo_win = float(grp_slice["low"].min())
        vol_sma = float(row["vol_sma20"]) if pd.notna(row["vol_sma20"]) and float(row["vol_sma20"]) > 0 else 1.0
        vwap = float(row["vwap"]) if pd.notna(row["vwap"]) else entry
        ema200 = float(row["ema200"]) if pd.notna(row["ema200"]) else entry
        rsi = float(row["rsi"]) if pd.notna(row["rsi"]) else 50.0
        macd = float(row["macd"]) if pd.notna(row["macd"]) else 0.0
        macd_sig = float(row["macd_sig"]) if pd.notna(row["macd_sig"]) else 0.0
        atr_pct = float(row["atr_pct"]) if pd.notna(row["atr_pct"]) else 0.0
        atr_sma = float(row["atr_sma"]) if pd.notna(row["atr_sma"]) else 0.0
        day_rng_pct = ((hi_win - lo_win) / entry * 100.0) if entry > 0 else 0.0

        bits = [
            1 if entry > prev_c else 0,
            1 if entry > vwap else 0,
            1 if entry > ema200 else 0,
            1 if rsi >= 60.0 else 0,
            1 if macd > macd_sig else 0,
            1 if (float(row["vol"]) / vol_sma) >= 2.0 else 0,
            1 if atr_pct > atr_sma else 0,
            1 if (hi_win >= pdh * 0.994 and entry <= pdh * 1.006) else 0,
            1 if ((entry - prev_c) / prev_c * 100.0) >= 1.5 else 0,
            1 if ((entry - prev_c) / prev_c * 100.0) <= -1.5 else 0,
            1 if day_rng_pct >= 1.5 else 0,
            1 if (float(row["close"]) >= float(row["open"])) else 0,
            1 if (float(row["vol"]) >= vol_sma) else 0,
            1 if (abs(entry - vwap) / max(float(row["atr"]) if pd.notna(row["atr"]) else 1.0, 1e-6)) >= EQ_CHOP_VWAP_DIST_ATR_MIN else 0,
            1 if (entry <= hi_win * 0.995) else 0,
            1 if (entry >= lo_win * 1.005) else 0,
        ]
        return "".join(str(b) for b in bits)

    def _scan_single_stock(self, symbol: str, key: str, today_str: str, start_d: str, end_d: str):
        enc = requests.utils.quote(key, safe="")
        try:
            r_hist = requests.get(
                f"https://api.upstox.com/v3/historical-candle/{enc}/minutes/15/{end_d}/{start_d}",
                headers=self._headers(),
                timeout=10,
            ).json()
            c_hist = (r_hist.get("data") or {}).get("candles") or []

            r_intra = requests.get(
                f"https://api.upstox.com/v3/historical-candle/intraday/{enc}/minutes/15",
                headers=self._headers(),
                timeout=10,
            ).json()
            c_intra = (r_intra.get("data") or {}).get("candles") or []

            rows = c_hist + c_intra
            if len(rows) < 220:
                return None

            cols = ["ts", "open", "high", "low", "close", "vol", "oi"][:len(rows[0])]
            df = pd.DataFrame(rows, columns=cols)
            df["ts"] = pd.to_datetime(df["ts"])
            df["ts"] = df["ts"].dt.tz_localize(IST) if df["ts"].dt.tz is None else df["ts"].dt.tz_convert(IST)
            df = df.drop_duplicates("ts").sort_values("ts").set_index("ts")
            for c_col in ["open", "high", "low", "close", "vol"]:
                df[c_col] = pd.to_numeric(df[c_col], errors="coerce").fillna(0.0)
            df["date"] = df.index.date
            df["hhmm"] = df.index.strftime("%H:%M")
            df = df[(df["hhmm"] >= "09:15") & (df["hhmm"] <= "15:15")].dropna(subset=["close"])
            if len(df) < 220:
                return None

            c, h, l, v = df["close"], df["high"], df["low"], df["vol"]
            delta = c.diff()
            gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
            loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
            df["rsi"] = 100.0 - (100.0 / (1.0 + (gain / loss.replace(0, np.nan))))
            df["macd"] = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
            df["macd_sig"] = df["macd"].ewm(span=9, adjust=False).mean()
            df["vol_sma20"] = v.rolling(20).mean()
            df["ema200"] = c.ewm(span=200, adjust=False).mean()

            tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
            df["atr"] = tr.rolling(14).mean()
            df["atr_pct"] = (df["atr"] / c) * 100.0
            df["atr_sma"] = df["atr_pct"].rolling(20).mean()

            df["tp"] = (h + l + c) / 3.0
            df["cum_pv"] = (df["tp"] * v).groupby(df["date"]).cumsum()
            df["cum_v"] = v.groupby(df["date"]).cumsum().replace(0, np.nan)
            df["vwap"] = df["cum_pv"] / df["cum_v"]

            daily_df = df.groupby("date").agg(
                d_high=("high", "max"), d_low=("low", "min"), d_close=("close", "last")
            )
            daily_df["prev_close"] = daily_df["d_close"].shift(1)
            daily_df["pdh"] = daily_df["d_high"].shift(1)
            daily_df["day_rng_pct"] = ((daily_df["d_high"] - daily_df["d_low"]) / daily_df["d_close"].replace(0, np.nan)) * 100.0
            daily_df["adr14_pct"] = daily_df["day_rng_pct"].rolling(14, min_periods=5).mean().shift(1)

            today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
            if today_d not in daily_df.index:
                return None
            ds = daily_df.loc[today_d]
            prev_c = float(ds["prev_close"]) if pd.notna(ds["prev_close"]) else 0.0
            pdh = float(ds["pdh"]) if pd.notna(ds["pdh"]) else 0.0
            adr14_pct = float(ds["adr14_pct"]) if pd.notna(ds["adr14_pct"]) else 0.0
            if prev_c <= 0 or pdh <= 0:
                return None

            grp = df[df["date"] == today_d].reset_index()
            idxs = np.where(grp["hhmm"].to_numpy() == "09:45")[0]
            if len(idxs) == 0:
                return None
            i0 = int(idxs[0])
            r0 = grp.iloc[i0]
            entry = float(r0["close"])
            hi_0945 = float(grp["high"].iloc[:i0 + 1].max())
            if entry <= 0 or float(r0["vol_sma20"]) <= 0:
                return None

            turn_cr = float((grp["close"].iloc[:i0 + 1] * grp["vol"].iloc[:i0 + 1]).sum()) / 1e7
            if turn_cr < MIN_TURN_CR:
                return None

            signed_move_pct = ((entry - prev_c) / prev_c) * 100.0
            move_pct = abs(signed_move_pct)
            if not (1.5 <= move_pct <= 4.5):
                return None

            # Universal Consolidation / Chop Guard
            atr_val = max(float(r0["atr"]) if pd.notna(r0["atr"]) else 0.0, 1e-6)
            vwap_val = float(r0["vwap"]) if pd.notna(r0["vwap"]) else entry
            bar_rng = float(r0["high"]) - float(r0["low"])
            if (abs(entry - vwap_val) / atr_val < EQ_CHOP_VWAP_DIST_ATR_MIN) or (bar_rng / atr_val < EQ_CHOP_RANGE_ATR_MIN):
                return None

            b0 = 1 if entry > prev_c else 0
            b1 = 1 if (pd.notna(r0["vwap"]) and entry > float(r0["vwap"])) else 0
            b2 = 1 if entry > float(r0["ema200"]) else 0
            b3 = 1 if (pd.notna(r0["rsi"]) and float(r0["rsi"]) >= 60.0) else 0
            b4 = 1 if float(r0["macd"]) > float(r0["macd_sig"]) else 0
            b5 = 1 if float(r0["vol"] / r0["vol_sma20"]) >= 2.0 else 0
            b6 = 1 if (pd.notna(r0["atr_pct"]) and pd.notna(r0["atr_sma"]) and float(r0["atr_pct"]) > float(r0["atr_sma"])) else 0
            b7 = 1 if (hi_0945 >= pdh * 0.994 and entry <= pdh * 1.006) else 0

            mask = f"{b0}{b1}{b2}{b3}{b4}{b5}{b6}{b7}"

            # Side-car 7x 16-bit shadow audit (never executes live orders)
            mask16 = self._build_16bit_mask(r0, grp.iloc[:i0 + 1], prev_c, pdh)
            shadow_hits = []
            for side_cand, mask_cand in SHADOW_16BIT_RULES:
                if mask16 == mask_cand:
                    shadow_hits.append({
                        "symbol": symbol,
                        "side": side_cand,
                        "mask16": mask16,
                        "rule_tag": SHADOW_16BIT_RULES[(side_cand, mask_cand)],
                        "price": round(entry, 2),
                        "adr14_pct": round(adr14_pct, 2),
                        "turn_cr": round(turn_cr, 2),
                    })
            if shadow_hits:
                self._flush_shadow_hits(today_str, shadow_hits)

            if mask in SELL_BITMASKS:
                # Universal One-Way Rally Guard (avoid shorting extreme vertical breakouts)
                if signed_move_pct >= EQ_ONE_WAY_RALLY_PCT_MIN and entry > vwap_val:
                    return None
                return {
                    "symbol": symbol,
                    "instrument_key": key,
                    "mask": mask,
                    "price": entry,
                    "adr14_pct": round(adr14_pct, 2),
                    "turn_cr": round(turn_cr, 2),
                    "move_pct": round(signed_move_pct, 2),
                }
            return None
        except Exception:
            return None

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
            q = quotes.get(ik) or quotes.get(ik.replace("|", ":")) or {}
            ltp = float(q.get("last_price") or pos.get("last_ltp") or pos["entry_price"])
            if ltp <= 0:
                continue
            pos["last_ltp"] = ltp

            ep = float(pos["entry_price"])
            qty = int(pos["qty"])
            ret = (ep - ltp) / ep

            tp_pct = float(pos.get("tp_pct", DEFAULT_TP_PCT))
            sl_pct = float(pos.get("sl_pct", DEFAULT_SL_PCT))
            c2c_pct = float(pos.get("c2c_pct", DEFAULT_C2C_PCT))
            trail_start_pct = float(pos.get("trail_start_pct", DEFAULT_TRAIL_START_PCT))
            trail_step_pct = float(pos.get("trail_step_pct", DEFAULT_TRAIL_STEP_PCT))

            state_dirty = False
            if ret > pos["peak_ret"]:
                pos["peak_ret"] = ret
                state_dirty = True

            old_trail_sl_ret = pos["trail_sl_ret"]
            if pos["peak_ret"] >= c2c_pct:
                pos["trail_sl_ret"] = max(pos["trail_sl_ret"], 0.0)
            if pos["peak_ret"] >= trail_start_pct:
                steps = math.floor((pos["peak_ret"] - trail_start_pct) / trail_step_pct)
                pos["trail_sl_ret"] = max(pos["trail_sl_ret"], c2c_pct + steps * trail_step_pct)
            if pos["trail_sl_ret"] != old_trail_sl_ret:
                state_dirty = True

            if state_dirty:
                self._save_state()

            exit_reason = None
            if hhmm >= EQ_EOD_EXIT:
                exit_reason = "EQ_2SELL_EOD_1515"
            elif ret >= tp_pct:
                exit_reason = f"EQ_2SELL_ADR_TP_{tp_pct*100:.1f}%"
            elif ret <= pos["trail_sl_ret"]:
                if pos["trail_sl_ret"] > 0:
                    exit_reason = "EQ_2SELL_TRAIL_LOCK"
                elif pos["trail_sl_ret"] == 0:
                    exit_reason = "EQ_2SELL_C2C_SL"
                else:
                    exit_reason = f"EQ_2SELL_ADR_SL_{abs(sl_pct)*100:.1f}%"

            if not exit_reason:
                continue

            res = place_order_fn(ik, qty, "BUY", ltp, 0.05)
            if res.get("status") != "success":
                continue

            fill_exit = float(res["fill_price"])
            self.active_positions.pop(pos_key, None)
            self._save_state()

            pts = round(ep - fill_exit, 2)
            gross = round(pts * qty, 2)
            ch = fetch_charges_fn(ik, fill_exit, ep, qty, "EQ_INTRADAY")
            net_pnl = round(gross - ch["total"], 2)
            day_pnl = add_day_pnl_fn(net_pnl)

            row = {
                "trade_no": pos["trade_no"],
                "date": now_ist.strftime("%Y-%m-%d"),
                "entry_time": pos["entry_time"],
                "exit_time": now_ist.strftime("%H:%M:%S"),
                "symbol": pos["symbol"],
                "contract": f"{pos['symbol']} EQ",
                "side": "SELL",
                "qty": qty,
                "pnl_units": qty,
                "entry_price": ep,
                "exit_price": fill_exit,
                "peak_price": round(ep * (1.0 - pos["peak_ret"]), 2),
                "max_r": round(pos["peak_ret"] / max(abs(sl_pct), 0.001), 2),
                "points": pts,
                "sl": round(ep * (1.0 - pos["trail_sl_ret"]), 2),
                "target": round(ep * (1.0 - tp_pct), 2),
                "exit_reason": exit_reason,
                "gross_pnl": gross,
                "brokerage": ch["brokerage"],
                "taxes_other": ch["taxes_other"],
                "charges": ch["total"],
                "pnl": net_pnl,
                "day_pnl": day_pnl,
                "setup": f"EQ_2SELL_{pos['mask']}",
                "code_version": "EQ_2SELL_V2_ADR",
            }
            if register_closed_trade_fn:
                register_closed_trade_fn(row)
            record_journal_fn(row)

            icon = "✅" if net_pnl >= 0 else "❌"
            notify_fn(
                f"\n{icon} <b>EQ 2-SELL EXIT #{pos['trade_no']} • {pos['symbol']}</b>\n"
                f"📌 <code>SELL {qty}x</code> | Entry: ₹{ep:.2f} → Exit: ₹{fill_exit:.2f} | "
                f"Net: <b>₹{net_pnl:+,.2f}</b> | <i>{exit_reason}</i>"
            )

    def run_cycle(
        self, now_ist, fetch_quotes_fn, place_order_fn, fetch_charges_fn,
        record_journal_fn, notify_fn, get_next_trade_no_fn, add_day_pnl_fn,
        register_closed_trade_fn=None
    ):
        self._manage_positions(
            now_ist, fetch_quotes_fn, place_order_fn, fetch_charges_fn,
            record_journal_fn, notify_fn, add_day_pnl_fn, register_closed_trade_fn
        )

        today_str = now_ist.strftime("%Y-%m-%d")
        hhmm = now_ist.strftime("%H:%M")

        if not (SCAN_WINDOW_START <= hhmm <= SCAN_WINDOW_END):
            return
        if self.last_scan_date == today_str:
            return

        self.last_scan_date = today_str
        self._save_state()

        self._load_nifty500_universe()
        if not self.n500_pairs:
            return

        start_d = (now_ist - timedelta(days=30)).strftime("%Y-%m-%d")
        end_d = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")

        log.info(f"[EQ_2SELL] Starting 09:45 AM scan across {len(self.n500_pairs)} Nifty 500 stocks...")
        hits = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(self._scan_single_stock, s, k, today_str, start_d, end_d) for s, k in self.n500_pairs]
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    hits.append(res)

        if not hits:
            log.info(
                f"[EQ_2SELL] No stocks matched SELL {sorted(SELL_BITMASKS)} today | "
                f"shadow_16bit_seen={sum(1 for k in self._shadow_seen if k[0] == today_str)}"
            )
            return

        hits.sort(key=lambda x: x["turn_cr"], reverse=True)
        for h in hits[:MAX_CONCURRENT_TRADES]:
            sym = h["symbol"]
            ik = h["instrument_key"]
            mask = h["mask"]
            pos_key = f"{sym}__SELL__{mask}"
            if pos_key in self.active_positions:
                continue

            ltp = float(fetch_quotes_fn([ik]).get(ik, {}).get("last_price", h["price"]))
            if ltp <= 0:
                continue
            qty = max(int(self.capital_per_trade // ltp), 1)

            order_res = place_order_fn(ik, qty, "SELL", ltp, 0.05)
            if order_res.get("status") != "success":
                continue

            fill = float(order_res["fill_price"])
            t_no = get_next_trade_no_fn()
            adr_p = self.compute_dynamic_adr_params(h.get("adr14_pct", 0.0))

            sl_px = round(fill * (1.0 + abs(adr_p["sl_pct"])), 2)
            c2c_px = round(fill * (1.0 - adr_p["c2c_pct"]), 2)
            tp_px = round(fill * (1.0 - adr_p["tp_pct"]), 2)

            self.active_positions[pos_key] = {
                "trade_no": t_no,
                "symbol": sym,
                "instrument_key": ik,
                "side": "SELL",
                "mask": mask,
                "qty": qty,
                "pnl_units": qty,
                "entry_price": fill,
                "last_ltp": fill,
                "sl_price": sl_px,
                "tp_price": tp_px,
                "adr14_pct": adr_p["adr14_pct"],
                "tp_pct": adr_p["tp_pct"],
                "sl_pct": adr_p["sl_pct"],
                "c2c_pct": adr_p["c2c_pct"],
                "trail_start_pct": adr_p["trail_start_pct"],
                "trail_step_pct": adr_p["trail_step_pct"],
                "peak_ret": -9.9,
                "trail_sl_ret": adr_p["sl_pct"],
                "entry_time": now_ist.strftime("%H:%M:%S"),
            }
            self._save_state()

            notify_fn(
                f"\n📉 <b>EQ 2-SELL ENTRY #{t_no} • {sym}</b>\n"
                f"📌 <code>SELL {qty}x</code> @ <b>₹{fill:.2f}</b> | Mask: <code>{mask}</code> | ADR14: <code>{adr_p['adr14_pct']}%</code>\n"
                f"🛡️ <b>SL ({abs(adr_p['sl_pct'])*100:.1f}%):</b> ₹{sl_px:.2f} | "
                f"<b>C2C ({adr_p['c2c_pct']*100:.1f}%):</b> ₹{c2c_px:.2f} | "
                f"<b>TP ({adr_p['tp_pct']*100:.1f}%):</b> ₹{tp_px:.2f}"
            )
