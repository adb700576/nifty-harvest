# ==============================================================================
# LIVE INDICATOR TRADING & SHADOW VIRTUAL P&L ENGINE (APEX 16 • BITMASK GATEKEEPER)
# Logic: Strict VWAP Trend Alignment + 3-Step Pullback & Retest (ARM -> RETEST -> BREAK)
#        + Option Chain Bitmask Gatekeeper (Mask != 0x0 + CumFlow Alignment)
#        + Target Touch Buffer + Triple Persistence (Shadow CSV + Main trade_journal.csv + GSheet)
# Window: Strictly 09:15 - 10:30 IST (Exits by 10:45 IST)
# ==============================================================================
import os
import csv
import json
import time
import threading
import logging
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

try:
    import gspread
    HAS_GSPREAD = True
except ImportError:
    HAS_GSPREAD = False

try:
    from bitmask_core import encode_option_chain_bitmask
    HAS_BITMASK = True
except Exception:
    HAS_BITMASK = False

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("LIVE_INDICATOR_TRADING")


def pancake_sort(items: list, key=lambda x: x, reverse: bool = False) -> list:
    arr = list(items)
    n = len(arr)
    for curr_size in range(n, 1, -1):
        ext_idx = 0
        ext_val = key(arr[0])
        for i in range(1, curr_size):
            val = key(arr[i])
            if (not reverse and val > ext_val) or (reverse and val < ext_val):
                ext_val = val
                ext_idx = i

        if ext_idx != curr_size - 1:
            if ext_idx > 0:
                arr[: ext_idx + 1] = arr[: ext_idx + 1][::-1]
            arr[:curr_size] = arr[:curr_size][::-1]
    return arr


SHADOW_JOURNAL_FILE = "live_journal/shadow_intel_trades.csv"
MAIN_JOURNAL_FILE = "live_journal/trade_journal.csv"
SHADOW_STATE_FILE = "live_journal/shadow_state.json"
SHADOW_DASHBOARD_FILE = "live_journal/shadow_dashboard_state.json"
GSHEET_ID = os.getenv("GSHEET_ID", "17NC91VerU4oDJK2b78shPE3KML0P-VVR8sj7v4iu0AU").strip()
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()

SHADOW_FIELDS = [
    "shadow_no", "date", "entry_time", "exit_time", "symbol", "strike", "side",
    "qty", "entry_ltp", "exit_ltp", "peak_ltp", "spot_sl", "spot_tgt",
    "spot_entry", "spot_exit", "support_oi", "resistance_oi", "atr_left",
    "cum_flow", "bitmask_hex", "exit_reason", "gross_pnl", "charges", "net_pnl", "cum_shadow_pnl"
]

MAIN_JOURNAL_FIELDS = [
    "trade_no", "date", "entry_time", "exit_time", "symbol", "contract", "side",
    "qty", "pnl_units", "entry_price", "exit_price", "peak_price", "max_r",
    "points", "sl", "target", "exit_reason",
    "gross_pnl", "brokerage", "taxes_other", "charges", "pnl", "day_pnl", "setup",
    "code_version",
]


class LiveIndicatorTradingEngine:
    """
    APEX 16 Microstructure & Bitmask-Gated Shadow Engine:
      1. Enforces Strict VWAP Trend Alignment + 3-Step Pullback & Retest (ARM -> RETEST -> BREAK).
      2. Enforces non-zero Option Chain Bitmask (Mask != 0x0) + Directional CumFlow Confluence.
      3. Applies a 0.015% Target Touch Buffer so 1-point near-misses book full target profit.
      4. Saves every closed shadow trade to live_journal/shadow_intel_trades.csv,
         live_journal/trade_journal.csv (Unified Strategy-wise Journal),
         AND Google Sheets ('SHADOW_TRADES' tab) so no trade is ever lost across restarts.
    """

    def __init__(
        self,
        zone_proximity_pct: float = 0.0008,
        max_spot_risk_pct: float = 0.0016,
        target_touch_buffer_pct: float = 0.00015,
    ):
        self.zone_proximity_pct = zone_proximity_pct
        self.max_spot_risk_pct = max_spot_risk_pct
        self.target_touch_buffer_pct = target_touch_buffer_pct
        self.lock = threading.Lock()
        self.dash_lock = threading.Lock()
        self._gsheet_lock = threading.Lock()
        self._gsheet_ws = None

        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

        self.active_date = {}
        self.cum_flow = {}
        self.cum_flow_ema_fast = {}
        self.cum_flow_ema_slow = {}
        self.prev_spot = {}
        self.prev_pcr = {}
        self.prev_tot_ce_oi = {}
        self.prev_tot_pe_oi = {}
        self.prev_ce_wall_oi = {}
        self.prev_pe_wall_oi = {}
        self.day_open_spot = {}
        self.day_high_spot = {}
        self.day_low_spot = {}

        self.huge_candle_state = {}
        self.retest_setup = {}
        self.latest_intel = {}

        self.shadow_positions = {}
        self.shadow_closed = []
        self.shadow_counter = 0
        self.shadow_day_pnl = 0.0
        self.shadow_peak_pnl = 0.0
        self.last_shadow_exit_ts = {}
        self.last_shadow_bar_ts = {}
        self.zone_whipsaw_history = {}

        self.shadow_dash_msg_id = None
        self.dash_pulse = False
        self.last_dash_render_ts = 0.0

        self._restore_shadow_from_gsheet()
        self._load_today_shadow_journal()
        self._load_persistent_shadow_state()

    def _get_shadow_worksheet(self):
        if not HAS_GSPREAD or not GSHEET_ID:
            return None
        if self._gsheet_ws is not None:
            return self._gsheet_ws
        try:
            if GOOGLE_CREDENTIALS_JSON:
                gc = gspread.service_account_from_dict(json.loads(GOOGLE_CREDENTIALS_JSON))
            elif os.path.isfile("service_account.json"):
                gc = gspread.service_account(filename="service_account.json")
            else:
                return None
            book = gc.open_by_key(GSHEET_ID)
            try:
                ws = book.worksheet("SHADOW_TRADES")
            except gspread.WorksheetNotFound:
                ws = book.add_worksheet(title="SHADOW_TRADES", rows=1000, cols=len(SHADOW_FIELDS))
            first_row = ws.row_values(1)
            if not first_row:
                ws.append_row(SHADOW_FIELDS, value_input_option="USER_ENTERED")
            self._gsheet_ws = ws
            return ws
        except Exception as e:
            log.warning(f"[SHADOW GSHEET] Connection warning: {e}")
            self._gsheet_ws = None
            return None

    def _push_shadow_to_gsheet(self, row: dict):
        with self._gsheet_lock:
            for attempt in range(2):
                try:
                    ws = self._get_shadow_worksheet()
                    if ws is None:
                        return
                    ws.append_row([row.get(k, "") for k in SHADOW_FIELDS], value_input_option="USER_ENTERED")
                    log.info(f"[SHADOW GSHEET] Synced Shadow #{row.get('shadow_no')} ({row.get('symbol')}) to SHADOW_TRADES.")
                    return
                except Exception as e:
                    self._gsheet_ws = None
                    if attempt == 0:
                        time.sleep(1.0)
                    else:
                        log.warning(f"[SHADOW GSHEET] Sync warning: {e}")

    def _restore_shadow_from_gsheet(self):
        with self._gsheet_lock:
            try:
                ws = self._get_shadow_worksheet()
                if ws is None:
                    return
                all_vals = ws.get_all_values()
                if len(all_vals) <= 1:
                    return
                headers = [h.strip() for h in all_vals[0]]
                sheet_rows = []
                for rv in all_vals[1:]:
                    if any(str(c).strip() for c in rv):
                        sheet_rows.append({headers[i]: (rv[i] if i < len(rv) else "") for i in range(len(headers))})
                if not sheet_rows:
                    return

                os.makedirs(os.path.dirname(SHADOW_JOURNAL_FILE), exist_ok=True)
                existing = []
                seen = set()
                if os.path.isfile(SHADOW_JOURNAL_FILE):
                    with open(SHADOW_JOURNAL_FILE, "r", encoding="utf-8") as f:
                        for r in csv.DictReader(f):
                            k = (str(r.get("date", "")).strip(), str(r.get("symbol", "")).strip(), str(r.get("entry_time", ""))[:5])
                            if k not in seen:
                                seen.add(k)
                                existing.append(r)
                added = 0
                for sr in sheet_rows:
                    k = (str(sr.get("date", "")).strip(), str(sr.get("symbol", "")).strip(), str(sr.get("entry_time", ""))[:5])
                    if k not in seen and k[0]:
                        seen.add(k)
                        existing.append(sr)
                        added += 1
                if added > 0 or existing:
                    with open(SHADOW_JOURNAL_FILE, "w", newline="", encoding="utf-8") as f:
                        writer = csv.DictWriter(f, fieldnames=SHADOW_FIELDS)
                        writer.writeheader()
                        for r in existing:
                            writer.writerow({col: r.get(col, "") for col in SHADOW_FIELDS})
                    log.info(f"[SHADOW RESTORE] Restored {added} shadow trade(s) from SHADOW_TRADES sheet.")
            except Exception as e:
                log.warning(f"[SHADOW RESTORE] Warning: {e}")

    def _is_overnight_dead_hours(self, now_ist: datetime) -> bool:
        hhmm = now_ist.strftime("%H:%M")
        return hhmm >= "23:36" or hhmm < "08:30"

    def _send_telegram_alert(self, msg: str, silent: bool = False):
        if self._is_overnight_dead_hours(datetime.now(IST)) or not self.bot_token or not self.chat_id:
            return
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": msg,
            "parse_mode": "HTML",
            "disable_notification": silent,
        }
        try:
            requests.post(url, json=payload, timeout=8)
        except Exception as e:
            log.warning(f"[SHADOW TELEGRAM] Alert error: {e}")

    def _save_shadow_dashboard_id(self, msg_id: int):
        if not msg_id:
            return
        os.makedirs(os.path.dirname(SHADOW_DASHBOARD_FILE), exist_ok=True)
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        try:
            with open(SHADOW_DASHBOARD_FILE, "w", encoding="utf-8") as f:
                json.dump({"date": today_str, "message_id": int(msg_id)}, f)
        except Exception:
            pass

    def _upsert_shadow_dashboard(self, text: str):
        if self._is_overnight_dead_hours(datetime.now(IST)) or not self.bot_token or not self.chat_id:
            return
        safe_text = text[:3950]

        if self.shadow_dash_msg_id:
            edit_url = f"https://api.telegram.org/bot{self.bot_token}/editMessageText"
            payload = {
                "chat_id": self.chat_id,
                "message_id": self.shadow_dash_msg_id,
                "text": safe_text,
                "parse_mode": "HTML",
            }
            try:
                resp = requests.post(edit_url, json=payload, timeout=8).json()
                desc = str(resp.get("description", "")).lower()
                if resp.get("ok") or "message is not modified" in desc:
                    return
            except Exception:
                return

        send_url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": safe_text,
            "parse_mode": "HTML",
            "disable_notification": True,
        }
        try:
            resp = requests.post(send_url, json=payload, timeout=8).json()
            if resp.get("ok"):
                new_id = int(resp["result"]["message_id"])
                self.shadow_dash_msg_id = new_id
                self._save_shadow_dashboard_id(new_id)
                requests.post(
                    f"https://api.telegram.org/bot{self.bot_token}/pinChatMessage",
                    json={"chat_id": self.chat_id, "message_id": new_id, "disable_notification": True},
                    timeout=6,
                )
        except Exception as e:
            log.warning(f"[SHADOW DASHBOARD] Pin/Send error: {e}")

    def _save_persistent_shadow_state(self):
        os.makedirs(os.path.dirname(SHADOW_STATE_FILE), exist_ok=True)
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        with self.lock:
            payload = {
                "date": today_s,
                "shadow_counter": self.shadow_counter,
                "shadow_day_pnl": self.shadow_day_pnl,
                "shadow_peak_pnl": self.shadow_peak_pnl,
                "shadow_positions": dict(self.shadow_positions),
                "shadow_closed": list(self.shadow_closed),
                "active_date": dict(self.active_date),
                "cum_flow": dict(self.cum_flow),
                "cum_flow_ema_fast": dict(self.cum_flow_ema_fast),
                "cum_flow_ema_slow": dict(self.cum_flow_ema_slow),
                "day_open_spot": dict(self.day_open_spot),
                "day_high_spot": dict(self.day_high_spot),
                "day_low_spot": dict(self.day_low_spot),
                "last_shadow_exit_ts": dict(self.last_shadow_exit_ts),
                "last_shadow_bar_ts": dict(self.last_shadow_bar_ts),
                "zone_whipsaw_history": dict(self.zone_whipsaw_history),
                "huge_candle_state": dict(self.huge_candle_state),
                "retest_setup": dict(self.retest_setup),
            }
        try:
            tmp = SHADOW_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, SHADOW_STATE_FILE)
        except Exception as e:
            log.warning(f"[SHADOW STATE] Save warning: {e}")

    def _load_persistent_shadow_state(self):
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(SHADOW_STATE_FILE):
            return
        try:
            with open(SHADOW_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f) or {}
            if st.get("date") != today_s:
                return
            with self.lock:
                self.shadow_counter = max(self.shadow_counter, int(st.get("shadow_counter", 0)))
                if st.get("shadow_closed"):
                    self.shadow_closed = st["shadow_closed"]
                    self.shadow_day_pnl = round(sum(float(x.get("net_pnl") or 0.0) for x in self.shadow_closed), 2)
                self.shadow_peak_pnl = max(float(st.get("shadow_peak_pnl", 0.0)), self.shadow_day_pnl)
                self.shadow_positions = st.get("shadow_positions") or {}
                self.active_date.update(st.get("active_date") or {})
                self.cum_flow.update(st.get("cum_flow") or {})
                self.cum_flow_ema_fast.update(st.get("cum_flow_ema_fast") or {})
                self.cum_flow_ema_slow.update(st.get("cum_flow_ema_slow") or {})
                self.day_open_spot.update(st.get("day_open_spot") or {})
                self.day_high_spot.update(st.get("day_high_spot") or {})
                self.day_low_spot.update(st.get("day_low_spot") or {})
                self.last_shadow_exit_ts.update(st.get("last_shadow_exit_ts") or {})
                self.last_shadow_bar_ts.update(st.get("last_shadow_bar_ts") or {})
                self.zone_whipsaw_history.update(st.get("zone_whipsaw_history") or {})
                self.huge_candle_state.update(st.get("huge_candle_state") or {})
                self.retest_setup.update(st.get("retest_setup") or {})
            log.info(
                f"[SHADOW RESTORED] {len(self.shadow_closed)} closed | {len(self.shadow_positions)} open | Net: ₹{self.shadow_day_pnl:+.2f}"
            )
        except Exception as e:
            log.warning(f"[SHADOW STATE] Load warning: {e}")

    def _load_today_shadow_journal(self):
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        if not os.path.isfile(SHADOW_JOURNAL_FILE):
            return
        try:
            seen = set()
            with open(SHADOW_JOURNAL_FILE, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    if str(r.get("date", "")).strip() == today_s:
                        k = (str(r.get("symbol", "")).strip(), str(r.get("entry_time", ""))[:5])
                        if k in seen:
                            continue
                        seen.add(k)
                        self.shadow_closed.append(r)
                        pnl = float(r.get("net_pnl") or 0.0)
                        self.shadow_day_pnl = round(self.shadow_day_pnl + pnl, 2)
                        self.shadow_peak_pnl = max(self.shadow_peak_pnl, self.shadow_day_pnl)
                        self.shadow_counter = max(self.shadow_counter, int(float(r.get("shadow_no") or 0)))
        except Exception as e:
            log.warning(f"[SHADOW INTEL] Journal load warning: {e}")

    def _record_shadow_trade(self, row: dict):
        os.makedirs(os.path.dirname(SHADOW_JOURNAL_FILE), exist_ok=True)
        file_exists = os.path.isfile(SHADOW_JOURNAL_FILE) and os.path.getsize(SHADOW_JOURNAL_FILE) > 0
        try:
            with open(SHADOW_JOURNAL_FILE, "a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=SHADOW_FIELDS)
                if not file_exists:
                    writer.writeheader()
                writer.writerow({k: row.get(k, "") for k in SHADOW_FIELDS})
            log.info(f"[SHADOW CSV] Saved Shadow #{row.get('shadow_no')} {row.get('symbol')} Net ₹{row.get('net_pnl'):+.2f} -> {SHADOW_JOURNAL_FILE}")
        except Exception as e:
            log.warning(f"[SHADOW INTEL] Write error: {e}")

        # --- SYNC SHADOW TRADE TO MAIN trade_journal.csv (UNIFIED STRATEGY-WISE JOURNAL) ---
        try:
            qty_v = int(row.get("qty", 1) or 1)
            ch_tot = float(row.get("charges", 0.0) or 0.0)
            main_row = {
                "trade_no": f"SH{row.get('shadow_no')}",
                "date": row.get("date", ""),
                "entry_time": row.get("entry_time", ""),
                "exit_time": row.get("exit_time", ""),
                "symbol": row.get("symbol", ""),
                "contract": row.get("strike", ""),
                "side": row.get("side", ""),
                "qty": qty_v,
                "pnl_units": qty_v,
                "entry_price": row.get("entry_ltp", 0.0),
                "exit_price": row.get("exit_ltp", 0.0),
                "peak_price": row.get("peak_ltp", 0.0),
                "max_r": 0.0,
                "points": round(float(row.get("gross_pnl", 0.0) or 0.0) / max(qty_v, 1), 2),
                "sl": row.get("spot_sl", 0.0),
                "target": row.get("spot_tgt", 0.0),
                "exit_reason": row.get("exit_reason", ""),
                "gross_pnl": row.get("gross_pnl", 0.0),
                "brokerage": 40.0,
                "taxes_other": round(max(ch_tot - 40.0, 0.0), 2),
                "charges": ch_tot,
                "pnl": row.get("net_pnl", 0.0),
                "day_pnl": row.get("cum_shadow_pnl", 0.0),
                "setup": f"SHADOW_APEX16_{row.get('bitmask_hex', '0x0')}",
                "code_version": "SHADOW_APEX16",
            }
            m_exists = os.path.isfile(MAIN_JOURNAL_FILE) and os.path.getsize(MAIN_JOURNAL_FILE) > 0
            with open(MAIN_JOURNAL_FILE, "a", newline="", encoding="utf-8") as mf:
                mw = csv.DictWriter(mf, fieldnames=MAIN_JOURNAL_FIELDS)
                if not m_exists:
                    mw.writeheader()
                mw.writerow(main_row)
            log.info(f"[SHADOW -> MAIN CSV] Synced SH{row.get('shadow_no')} to {MAIN_JOURNAL_FILE}")
        except Exception as e:
            log.warning(f"[SHADOW -> MAIN CSV] Sync warning: {e}")

        self._push_shadow_to_gsheet(row)

    def _estimate_opt_charges(self, buy_px: float, sell_px: float, qty: int) -> float:
        buy_val = buy_px * qty
        sell_val = sell_px * qty
        turnover = buy_val + sell_val
        brokerage = 40.0
        stt = sell_val * 0.000625
        txn = turnover * 0.0005
        stamp = buy_val * 0.00003
        sebi = turnover * 0.000001
        gst = (brokerage + txn + sebi) * 0.18
        return round(brokerage + stt + txn + stamp + sebi + gst, 2)

    def _extract_chain_metrics(self, spot: float, chain: list, step: int) -> dict:
        atm_strike = int(round(spot / step) * step)
        out = {
            "pcr": 1.0,
            "tot_ce_oi": 0.0,
            "tot_pe_oi": 0.0,
            "sup_strike": atm_strike - step,
            "res_strike": atm_strike + step,
            "sup_pe_oi": 0.0,
            "res_ce_oi": 0.0,
            "atm_ce": None,
            "atm_pe": None,
            "avg_iv": 0.0,
        }
        if not chain:
            return out

        tot_pe_oi, tot_ce_oi = 0.0, 0.0
        max_pe_oi, max_ce_oi = -1.0, -1.0
        sup_k, res_k = out["sup_strike"], out["res_strike"]
        ivs = []
        best_ce_dist, best_pe_dist = 999999.0, 999999.0

        for row in chain:
            strike = float(row.get("strike_price") or 0.0)
            if strike <= 0:
                continue
            ce = row.get("call_options") or {}
            pe = row.get("put_options") or {}
            ce_mkt = ce.get("market_data") or {}
            pe_mkt = pe.get("market_data") or {}
            ce_grk = ce.get("option_greeks") or {}
            pe_grk = pe.get("option_greeks") or {}

            ce_oi = float(ce_mkt.get("oi") or 0.0)
            pe_oi = float(pe_mkt.get("oi") or 0.0)
            tot_ce_oi += ce_oi
            tot_pe_oi += pe_oi

            if abs(strike - spot) <= (6 * step):
                if strike <= spot + (0.25 * step) and pe_oi > max_pe_oi:
                    max_pe_oi = pe_oi
                    sup_k = int(strike)
                if strike >= spot - (0.25 * step) and ce_oi > max_ce_oi:
                    max_ce_oi = ce_oi
                    res_k = int(strike)

            dist_from_atm = abs(strike - atm_strike)
            if dist_from_atm <= step:
                ce_ltp = float(ce_mkt.get("ltp") or 0.0)
                pe_ltp = float(pe_mkt.get("ltp") or 0.0)
                ce_iv = float(ce_grk.get("iv") or 0.0)
                pe_iv = float(pe_grk.get("iv") or 0.0)
                if ce_iv > 0:
                    ivs.append(ce_iv)
                if pe_iv > 0:
                    ivs.append(pe_iv)

                if ce_ltp >= 20.0 and ce.get("instrument_key") and dist_from_atm < best_ce_dist:
                    best_ce_dist = dist_from_atm
                    out["atm_ce"] = {
                        "strike": int(strike),
                        "instrument_key": ce["instrument_key"],
                        "ltp": ce_ltp,
                    }
                if pe_ltp >= 20.0 and pe.get("instrument_key") and dist_from_atm < best_pe_dist:
                    best_pe_dist = dist_from_atm
                    out["atm_pe"] = {
                        "strike": int(strike),
                        "instrument_key": pe["instrument_key"],
                        "ltp": pe_ltp,
                    }

        out["pcr"] = round(tot_pe_oi / tot_ce_oi, 3) if tot_ce_oi > 0 else 1.0
        out["tot_ce_oi"] = tot_ce_oi
        out["tot_pe_oi"] = tot_pe_oi
        out["sup_strike"] = sup_k
        out["res_strike"] = res_k
        out["sup_pe_oi"] = max_pe_oi
        out["res_ce_oi"] = max_ce_oi
        out["avg_iv"] = round(float(np.mean(ivs)), 2) if ivs else 0.0
        return out

    def _get_5m_candle_context(self, idx: str, df_1m: pd.DataFrame, spot: float, atr_1m: float) -> dict:
        if df_1m is None or len(df_1m) < 6:
            return {}
        tmp = df_1m.copy().set_index("timestamp")
        df_5m = tmp.resample("5min").agg({
            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"
        }).dropna().reset_index()
        if len(df_5m) < 2:
            return {}

        bar = df_5m.iloc[-2]
        bar_ts = str(bar["timestamp"])
        o_p, h_p, l_p, c_p = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        rng = max(h_p - l_p, 1e-6)
        body = abs(c_p - o_p)
        body_ratio = body / rng
        lower_wick = min(o_p, c_p) - l_p
        upper_wick = h_p - max(o_p, c_p)

        atr_5m = max(atr_1m * 2.2, spot * 0.0012)
        is_huge_candle = (rng >= (2.2 * atr_5m)) and (body_ratio >= 0.55)

        hc = self.huge_candle_state.get(idx)
        if is_huge_candle and (not hc or hc.get("bar_ts") != bar_ts):
            hc = {
                "bar_ts": bar_ts,
                "dir": "BULL" if c_p > o_p else "BEAR",
                "high": round(h_p, 2),
                "low": round(l_p, 2),
                "mid": round((h_p + l_p) / 2.0, 2),
                "rng": round(rng, 2),
                "seen_bars": [bar_ts],
            }
            self.huge_candle_state[idx] = hc
        elif hc is not None:
            seen = hc.setdefault("seen_bars", [])
            if bar_ts not in seen:
                seen.append(bar_ts)
            if len(seen) > 7:
                self.huge_candle_state.pop(idx, None)
                hc = None

        is_choppy_box = False
        if len(df_5m) >= 5:
            recent_4 = df_5m.iloc[-5:-1]
            box_span = float(recent_4["high"].max() - recent_4["low"].min())
            if (box_span / max(spot, 1.0)) < 0.0012:
                is_choppy_box = True

        return {
            "bar_ts": bar_ts,
            "open": o_p, "high": h_p, "low": l_p, "close": c_p,
            "lower_wick_ratio": lower_wick / rng,
            "upper_wick_ratio": upper_wick / rng,
            "is_bull_bar": (c_p > o_p) or ((lower_wick / rng) >= 0.40 and c_p >= (l_p + 0.50 * rng)),
            "is_bear_bar": (c_p < o_p) or ((upper_wick / rng) >= 0.40 and c_p <= (h_p - 0.50 * rng)),
            "is_choppy_box": is_choppy_box,
            "is_huge_candle": is_huge_candle,
            "huge_candle": hc,
        }

    def _is_zone_whipsaw_locked(self, idx: str, spot: float) -> bool:
        now_ts = time.time()
        hist = self.zone_whipsaw_history.get(idx) or []
        valid = [x for x in hist if (now_ts - float(x[0])) <= 2700]
        self.zone_whipsaw_history[idx] = valid
        if len(valid) < 2:
            return False
        tol = max(spot * 0.0015, 25.0)
        nearby_losses = [x for x in valid[-3:] if abs(float(x[1]) - spot) <= tol]
        return len(nearby_losses) >= 2

    def _compute_pure_spot_levels(
        self,
        side: str,
        spot: float,
        sup_strike: int,
        res_strike: int,
        atr_1m: float,
        bar_5m: dict,
        custom_anchor: float = None,
    ) -> dict:
        atr_5m = max(atr_1m * 2.2, spot * 0.0012)
        max_allowed_risk = max(spot * self.max_spot_risk_pct, 0.8 * atr_5m)

        if side == "CE":
            base_anchor = custom_anchor if custom_anchor is not None else min(float(sup_strike), float(bar_5m.get("low", spot)))
            raw_sl = round(base_anchor - (0.30 * atr_5m), 2)
            raw_risk = max(spot - raw_sl, 0.75 * atr_5m)
            spot_risk = min(raw_risk, max_allowed_risk)
            spot_sl = round(spot - spot_risk, 2)

            min_tgt = spot + (2.0 * spot_risk)
            max_tgt = spot + (3.0 * spot_risk)
            raw_tgt = float(res_strike) if res_strike > min_tgt else min_tgt
            spot_tgt = round(min(max(raw_tgt, min_tgt), max_tgt), 2)
            spot_reward = round(spot_tgt - spot, 2)
            spot_1r_arm = round(spot + spot_risk, 2)
            spot_c2c_lock = round(spot + (0.15 * spot_risk), 2)
        else:
            base_anchor = custom_anchor if custom_anchor is not None else max(float(res_strike), float(bar_5m.get("high", spot)))
            raw_sl = round(base_anchor + (0.30 * atr_5m), 2)
            raw_risk = max(raw_sl - spot, 0.75 * atr_5m)
            spot_risk = min(raw_risk, max_allowed_risk)
            spot_sl = round(spot + spot_risk, 2)

            min_tgt = spot - (2.0 * spot_risk)
            max_tgt = spot - (3.0 * spot_risk)
            raw_tgt = float(sup_strike) if sup_strike < min_tgt else min_tgt
            spot_tgt = round(max(min(raw_tgt, min_tgt), max_tgt), 2)
            spot_reward = round(spot - spot_tgt, 2)
            spot_1r_arm = round(spot - spot_risk, 2)
            spot_c2c_lock = round(spot - (0.15 * spot_risk), 2)

        return {
            "spot_sl": spot_sl,
            "spot_tgt": spot_tgt,
            "spot_risk": round(spot_risk, 2),
            "spot_reward": round(spot_reward, 2),
            "spot_1r_arm": spot_1r_arm,
            "spot_c2c_lock": spot_c2c_lock,
            "rr_ratio": round(spot_reward / max(spot_risk, 1.0), 1),
        }

    def _update_pullback_retest_state(
        self,
        idx: str,
        spot: float,
        vwap: float,
        zone_pts: float,
        sup_strike: int,
        res_strike: int,
        cum_slope_bull: bool,
        cum_slope_bear: bool,
        bar_5m: dict,
        is_choppy_box: bool,
    ) -> dict:
        if not bar_5m:
            return {"action": "NONE", "label": ""}

        bar_ts = bar_5m["bar_ts"]
        o_p, h_p, l_p, c_p = bar_5m["open"], bar_5m["high"], bar_5m["low"], bar_5m["close"]
        hc = bar_5m.get("huge_candle")
        st = self.retest_setup.get(idx)

        if st is not None and st.get("stage") == "RETEST_READY":
            if st["side"] == "CE":
                if spot <= st["retest_anchor"] - (0.5 * zone_pts) or spot < vwap:
                    self.retest_setup.pop(idx, None)
                    st = None
                elif spot >= st["trigger_px"]:
                    fired = dict(st)
                    self.retest_setup.pop(idx, None)
                    return {"action": "FIRE_NOW", **fired}
            elif st["side"] == "PE":
                if spot >= st["retest_anchor"] + (0.5 * zone_pts) or spot > vwap:
                    self.retest_setup.pop(idx, None)
                    st = None
                elif spot <= st["trigger_px"]:
                    fired = dict(st)
                    self.retest_setup.pop(idx, None)
                    return {"action": "FIRE_NOW", **fired}

        if st is not None and st.get("last_bar_ts") == bar_ts:
            return {
                "action": "WAIT",
                "label": f"{'🎯TRIG' if st['stage']=='RETEST_READY' else '⏳RETEST'} {st['side']}@{int(round(st['trigger_px'] if st['stage']=='RETEST_READY' else st['zone_lvl']))}",
            }

        if st is not None:
            st["last_bar_ts"] = bar_ts
            st["bars"] = int(st.get("bars", 0)) + 1
            if st["bars"] > 6:
                self.retest_setup.pop(idx, None)
                st = None
            elif st["side"] == "CE" and c_p < vwap:
                self.retest_setup.pop(idx, None)
                st = None
            elif st["side"] == "PE" and c_p > vwap:
                self.retest_setup.pop(idx, None)
                st = None

        if st is not None and st.get("stage") == "ARMED" and st.get("arm_ts") != bar_ts:
            z_lvl = float(st["zone_lvl"])
            if st["side"] == "CE":
                pulled_back = (l_p <= z_lvl + (1.2 * zone_pts)) and (c_p >= z_lvl - (0.5 * zone_pts))
                rejected_up = (bar_5m["lower_wick_ratio"] >= 0.30) or (c_p > o_p)
                if pulled_back and rejected_up and c_p > vwap and cum_slope_bull:
                    st["stage"] = "RETEST_READY"
                    st["trigger_px"] = round(h_p + (0.15 * zone_pts), 2)
                    st["retest_anchor"] = round(min(l_p, z_lvl), 2)
            elif st["side"] == "PE":
                pulled_back = (h_p >= z_lvl - (1.2 * zone_pts)) and (c_p <= z_lvl + (0.5 * zone_pts))
                rejected_down = (bar_5m["upper_wick_ratio"] >= 0.30) or (c_p < o_p)
                if pulled_back and rejected_down and c_p < vwap and cum_slope_bear:
                    st["stage"] = "RETEST_READY"
                    st["trigger_px"] = round(l_p - (0.15 * zone_pts), 2)
                    st["retest_anchor"] = round(max(h_p, z_lvl), 2)

        if st is None:
            if hc is not None and hc.get("bar_ts") == bar_ts:
                if hc["dir"] == "BULL" and c_p > vwap and cum_slope_bull:
                    st = {
                        "stage": "ARMED", "side": "CE", "setup_tag": f"HUGE_50_RETEST@{int(round(hc['mid']))}",
                        "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": float(hc["mid"]),
                        "trigger_px": float(hc["high"]), "retest_anchor": float(hc["mid"]), "bars": 0,
                    }
                    self.retest_setup[idx] = st
                elif hc["dir"] == "BEAR" and c_p < vwap and cum_slope_bear:
                    st = {
                        "stage": "ARMED", "side": "PE", "setup_tag": f"HUGE_50_RETEST@{int(round(hc['mid']))}",
                        "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": float(hc["mid"]),
                        "trigger_px": float(hc["low"]), "retest_anchor": float(hc["mid"]), "bars": 0,
                    }
                    self.retest_setup[idx] = st

            if st is None and not is_choppy_box:
                if c_p > vwap and cum_slope_bull and bar_5m["is_bull_bar"]:
                    ref_lvl = float(sup_strike) if abs(l_p - sup_strike) <= (1.5 * zone_pts) else round(vwap, 2)
                    st = {
                        "stage": "ARMED", "side": "CE", "setup_tag": f"VWAP_RETEST_CE@{int(round(ref_lvl))}",
                        "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": ref_lvl,
                        "trigger_px": round(h_p, 2), "retest_anchor": round(l_p, 2), "bars": 0,
                    }
                    self.retest_setup[idx] = st

                elif c_p < vwap and cum_slope_bear and bar_5m["is_bear_bar"]:
                    if abs(h_p - res_strike) <= (1.5 * zone_pts):
                        ref_lvl = float(res_strike)
                    elif o_p >= sup_strike - (0.3 * zone_pts) and c_p < sup_strike - (0.3 * zone_pts):
                        ref_lvl = float(sup_strike)
                    else:
                        ref_lvl = round(vwap, 2)
                    st = {
                        "stage": "ARMED", "side": "PE", "setup_tag": f"VWAP_RETEST_PE@{int(round(ref_lvl))}",
                        "arm_ts": bar_ts, "last_bar_ts": bar_ts, "zone_lvl": ref_lvl,
                        "trigger_px": round(l_p, 2), "retest_anchor": round(h_p, 2), "bars": 0,
                    }
                    self.retest_setup[idx] = st

        if st is not None:
            return {
                "action": "WAIT",
                "label": f"{'🎯TRIG' if st['stage']=='RETEST_READY' else '⏳RETEST'} {st['side']}@{int(round(st['trigger_px'] if st['stage']=='RETEST_READY' else st['zone_lvl']))}",
            }
        return {"action": "NONE", "label": ""}

    def evaluate_and_track(
        self,
        idx: str,
        spot: float,
        vwap: float,
        atr_1m: float,
        vol_ratio: float,
        df_1m: pd.DataFrame,
        chain: list,
        lot_size: int,
        step: int,
        apex_score: int,
        now_ist: datetime,
    ) -> dict:
        try:
            if spot <= 0:
                return {}

            today_s = now_ist.strftime("%Y-%m-%d")
            if self.active_date.get(idx) != today_s:
                self.active_date[idx] = today_s
                self.cum_flow[idx] = 0.0
                self.cum_flow_ema_fast[idx] = 0.0
                self.cum_flow_ema_slow[idx] = 0.0
                self.day_open_spot[idx] = spot
                self.day_high_spot[idx] = spot
                self.day_low_spot[idx] = spot
                self.prev_spot[idx] = spot
                self.huge_candle_state.pop(idx, None)
                self.retest_setup.pop(idx, None)
            else:
                self.day_high_spot[idx] = max(self.day_high_spot.get(idx, spot), spot)
                self.day_low_spot[idx] = min(self.day_low_spot.get(idx, spot), spot)

            day_range_used = round(self.day_high_spot[idx] - self.day_low_spot[idx], 1)
            est_daily_adr = max(round(atr_1m * 16.0, 1), round(spot * 0.0065, 1))
            adr_left = max(0.0, round(est_daily_adr - day_range_used, 1))

            cm = self._extract_chain_metrics(spot, chain, step)
            pcr_now = cm["pcr"]
            prev_p = self.prev_pcr.get(idx, pcr_now)
            pcr_delta = round(pcr_now - prev_p, 4)
            self.prev_pcr[idx] = pcr_now

            tot_ce_chg = cm["tot_ce_oi"] - self.prev_tot_ce_oi.get(idx, cm["tot_ce_oi"])
            tot_pe_chg = cm["tot_pe_oi"] - self.prev_tot_pe_oi.get(idx, cm["tot_pe_oi"])
            self.prev_tot_ce_oi[idx] = cm["tot_ce_oi"]
            self.prev_tot_pe_oi[idx] = cm["tot_pe_oi"]

            ce_wall_chg = cm["res_ce_oi"] - self.prev_ce_wall_oi.get(idx, cm["res_ce_oi"])
            pe_wall_chg = cm["sup_pe_oi"] - self.prev_pe_wall_oi.get(idx, cm["sup_pe_oi"])
            self.prev_ce_wall_oi[idx] = cm["res_ce_oi"]
            self.prev_pe_wall_oi[idx] = cm["sup_pe_oi"]

            last_sp = self.prev_spot.get(idx, spot)
            tick_dir = 1 if spot > last_sp else (-1 if spot < last_sp else 0)
            self.prev_spot[idx] = spot

            tick_delta = (
                (tick_dir * max(vol_ratio, 0.5))
                + (pcr_delta * 30.0)
                + (-1.5 if ce_wall_chg > 0 else (0.5 if ce_wall_chg < 0 and spot > vwap else 0.0))
                + (1.5 if pe_wall_chg > 0 else (-1.5 if pe_wall_chg < 0 else 0.0))
            )
            new_cum = round(self.cum_flow.get(idx, 0.0) + tick_delta, 2)
            self.cum_flow[idx] = new_cum

            fast_prev = self.cum_flow_ema_fast.get(idx, new_cum)
            slow_prev = self.cum_flow_ema_slow.get(idx, new_cum)
            fast_ema = round((0.40 * new_cum) + (0.60 * fast_prev), 2)
            slow_ema = round((0.15 * new_cum) + (0.85 * slow_prev), 2)
            self.cum_flow_ema_fast[idx] = fast_ema
            self.cum_flow_ema_slow[idx] = slow_ema

            cum_slope_bull = (spot > vwap) and ((fast_ema >= slow_ema) or (pcr_delta > 0))
            cum_slope_bear = (spot < vwap) and ((fast_ema <= slow_ema) or (pcr_delta < 0))

            sup_strike = cm["sup_strike"]
            res_strike = cm["res_strike"]
            zone_pts = max(spot * self.zone_proximity_pct, 0.25 * step)

            near_support = abs(spot - sup_strike) <= zone_pts
            near_resistance = abs(res_strike - spot) <= zone_pts

            is_hollow_spike = (abs(spot - vwap) / max(vwap, 1.0) > 0.0045) and (vol_ratio < 0.85)
            bar_5m = self._get_5m_candle_context(idx, df_1m, spot, atr_1m)
            is_choppy_box = bool(bar_5m.get("is_choppy_box", False))
            is_whipsaw_locked = self._is_zone_whipsaw_locked(idx, spot)

            retest_sig = self._update_pullback_retest_state(
                idx=idx, spot=spot, vwap=vwap, zone_pts=zone_pts,
                sup_strike=sup_strike, res_strike=res_strike,
                cum_slope_bull=cum_slope_bull, cum_slope_bear=cum_slope_bear,
                bar_5m=bar_5m, is_choppy_box=is_choppy_box,
            )

            if spot > vwap and cum_slope_bull:
                quadrant = "ACCUM_BULL"
            elif spot < vwap and cum_slope_bear:
                quadrant = "DIST_BEAR"
            else:
                quadrant = "PULLBACK_SCAN"

            bitmask_hex = "0x0"
            bitmask_bias = "NEUTRAL"
            if HAS_BITMASK:
                try:
                    bm_info = encode_option_chain_bitmask(
                        ce_chg_oi=tot_ce_chg,
                        pe_chg_oi=tot_pe_chg,
                        pcr_delta=pcr_delta,
                        ce_oi_step=tot_ce_chg,
                        pe_oi_step=tot_pe_chg,
                        ce_px_chg=-tick_dir,
                        pe_px_chg=tick_dir,
                    )
                    bitmask_hex = bm_info["mask_hex"]
                    bitmask_bias = bm_info["bias"]
                except Exception:
                    pass

            self._manage_shadow_position(
                idx=idx, spot=spot, vwap=vwap, atr_1m=atr_1m, chain=chain, cm=cm, lot_size=lot_size,
                near_support=near_support, near_resistance=near_resistance,
                cum_slope_bull=cum_slope_bull, cum_slope_bear=cum_slope_bear,
                ce_wall_chg=ce_wall_chg, pe_wall_chg=pe_wall_chg, pcr_delta=pcr_delta,
                is_hollow_spike=is_hollow_spike, is_whipsaw_locked=is_whipsaw_locked,
                bar_5m=bar_5m, retest_sig=retest_sig,
                adr_left=adr_left, cum_flow_val=new_cum, bitmask_hex=bitmask_hex,
                bitmask_bias=bitmask_bias, apex_score=apex_score, now_ist=now_ist,
            )

            if is_hollow_spike:
                verdict_lbl = "⚠️ TRAP_SPIKE"
            elif is_whipsaw_locked:
                verdict_lbl = "🔒 WHIPSAW_LOCK"
            elif retest_sig.get("label"):
                verdict_lbl = f"{retest_sig['label']} [{bitmask_hex}]"
            elif bitmask_bias == "NOISE_UNWIND":
                verdict_lbl = f"🚫 NOISE ({bitmask_hex})"
            elif is_choppy_box:
                verdict_lbl = "📦 CHOP_BOX"
            else:
                trend_tag = ">VWAP↑" if spot > vwap else "<VWAP↓"
                verdict_lbl = f"⚪ SCAN ({trend_tag} | {bitmask_hex})"

            intel_summary = {
                "idx": idx,
                "spot": int(round(spot)),
                "verdict": verdict_lbl,
                "quadrant": quadrant,
                "sup": sup_strike,
                "res": res_strike,
                "adr_left": int(round(adr_left)),
                "pcr": round(pcr_now, 2),
                "cum_flow": new_cum,
                "bitmask": bitmask_hex,
                "bitmask_bias": bitmask_bias,
            }
            self.latest_intel[idx] = intel_summary

            if (time.time() - self.last_dash_render_ts) >= 15.0:
                self.last_dash_render_ts = time.time()
                self.render_shadow_dashboard(now_ist.strftime("%H:%M"))

            return intel_summary
        except Exception as e:
            log.warning(f"[SHADOW INTEL] Non-blocking error ({idx}): {e}")
            return {}

    def _find_option_ltp_in_chain(self, chain: list, inst_key: str) -> float:
        for row in chain:
            for fld in ("call_options", "put_options"):
                opt = row.get(fld) or {}
                if opt.get("instrument_key") == inst_key:
                    return float((opt.get("market_data") or {}).get("ltp") or 0.0)
        return 0.0

    def _manage_shadow_position(
        self,
        idx: str,
        spot: float,
        vwap: float,
        atr_1m: float,
        chain: list,
        cm: dict,
        lot_size: int,
        near_support: bool,
        near_resistance: bool,
        cum_slope_bull: bool,
        cum_slope_bear: bool,
        ce_wall_chg: float,
        pe_wall_chg: float,
        pcr_delta: float,
        is_hollow_spike: bool,
        is_whipsaw_locked: bool,
        bar_5m: dict,
        retest_sig: dict,
        adr_left: float,
        cum_flow_val: float,
        bitmask_hex: str,
        bitmask_bias: str,
        apex_score: int,
        now_ist: datetime,
    ):
        hhmm = now_ist.strftime("%H:%M")
        with self.lock:
            spos = self.shadow_positions.get(idx)

        if spos is not None:
            curr_ltp = self._find_option_ltp_in_chain(chain, spos["instrument_key"])
            if curr_ltp <= 0:
                curr_ltp = float(spos["last_ltp"])
            spos["last_ltp"] = curr_ltp
            spos["last_spot"] = spot
            spos["peak_ltp"] = max(spos["peak_ltp"], curr_ltp)

            entry_px = float(spos["entry_ltp"])
            spot_sl = float(spos["spot_sl"])
            spot_tgt = float(spos["spot_tgt"])
            spot_1r_arm = float(spos["spot_1r_arm"])
            spot_c2c_lock = float(spos["spot_c2c_lock"])
            is_ce = spos["side"] == "CE"

            if is_ce:
                spos["peak_spot"] = max(float(spos.get("peak_spot", spot)), spot)
                if spos["peak_spot"] >= spot_1r_arm and not spos.get("c2c_armed"):
                    spos["c2c_armed"] = True
                    spos["spot_sl"] = spot_c2c_lock
                    spot_sl = spot_c2c_lock
            else:
                spos["peak_spot"] = min(float(spos.get("peak_spot", spot)), spot)
                if spos["peak_spot"] <= spot_1r_arm and not spos.get("c2c_armed"):
                    spos["c2c_armed"] = True
                    spos["spot_sl"] = spot_c2c_lock
                    spot_sl = spot_c2c_lock

            try:
                ent_dt = datetime.strptime(
                    f"{now_ist.strftime('%Y-%m-%d')} {spos['entry_time']}", "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=IST)
                held_sec = (now_ist - ent_dt).total_seconds()
            except Exception:
                held_sec = 999.0

            oi_bear_shift = (pe_wall_chg < 0) or (ce_wall_chg > 0) or (pcr_delta < 0)
            oi_bull_shift = (ce_wall_chg < 0) or (pe_wall_chg > 0) or (pcr_delta > 0)

            bar_low = float(bar_5m.get("low", 0.0))
            bar_high = float(bar_5m.get("high", 0.0))

            anytime_ce_rev = (
                is_ce
                and held_sec >= 300
                and cum_slope_bear
                and oi_bear_shift
                and bar_5m.get("is_bear_bar", False)
                and (bar_low > 0 and spot < bar_low)
            )
            anytime_pe_rev = (
                (not is_ce)
                and held_sec >= 300
                and cum_slope_bull
                and oi_bull_shift
                and bar_5m.get("is_bull_bar", False)
                and (bar_high > 0 and spot > bar_high)
            )

            tgt_buf = round(spot * self.target_touch_buffer_pct, 2)

            exit_reason = None
            if hhmm >= "10:45":
                exit_reason = "SHADOW_EOD_1045"
            elif (is_ce and spot <= spot_sl) or (not is_ce and spot >= spot_sl):
                exit_reason = "SPOT_1R_C2C_SL" if spos.get("c2c_armed") else "SPOT_SL_HIT"
            elif (is_ce and spot >= (spot_tgt - tgt_buf)) or (not is_ce and spot <= (spot_tgt + tgt_buf)):
                exit_reason = "SPOT_WALL_TGT_HIT"
            elif anytime_ce_rev or anytime_pe_rev:
                exit_reason = "ANYTIME_OI_FLOW_REV"
            elif is_ce and near_resistance and cum_slope_bear:
                exit_reason = "REACHED_RES_SELLING_START"
            elif not is_ce and near_support and cum_slope_bull:
                exit_reason = "REACHED_SUP_BUYING_START"

            if exit_reason:
                with self.lock:
                    self.shadow_positions.pop(idx, None)
                self.last_shadow_exit_ts[idx] = time.time()
                qty = int(spos["qty"])
                gross = round((curr_ltp - entry_px) * qty, 2)
                ch = self._estimate_opt_charges(entry_px, curr_ltp, qty)
                net = round(gross - ch, 2)
                self.shadow_day_pnl = round(self.shadow_day_pnl + net, 2)
                self.shadow_peak_pnl = max(self.shadow_peak_pnl, self.shadow_day_pnl)
                self.shadow_counter += 1
                t_no = int(spos.get("shadow_no") or self.shadow_counter)

                if net < 0 and exit_reason in ("SPOT_SL_HIT", "ANYTIME_OI_FLOW_REV"):
                    self.zone_whipsaw_history.setdefault(idx, []).append(
                        (time.time(), float(spos["spot_entry"]), exit_reason)
                    )

                row = {
                    "shadow_no": t_no,
                    "date": now_ist.strftime("%Y-%m-%d"),
                    "entry_time": spos["entry_time"],
                    "exit_time": now_ist.strftime("%H:%M:%S"),
                    "symbol": idx,
                    "strike": f"{spos['strike']} {spos['side']}",
                    "side": spos["side"],
                    "qty": qty,
                    "entry_ltp": entry_px,
                    "exit_ltp": curr_ltp,
                    "peak_ltp": spos["peak_ltp"],
                    "spot_sl": spot_sl,
                    "spot_tgt": spot_tgt,
                    "spot_entry": spos["spot_entry"],
                    "spot_exit": spot,
                    "support_oi": cm["sup_strike"],
                    "resistance_oi": cm["res_strike"],
                    "atr_left": adr_left,
                    "cum_flow": cum_flow_val,
                    "bitmask_hex": spos.get("entry_bitmask", bitmask_hex),
                    "exit_reason": exit_reason,
                    "gross_pnl": gross,
                    "charges": ch,
                    "net_pnl": net,
                    "cum_shadow_pnl": self.shadow_day_pnl,
                }
                self.shadow_closed.append(row)
                self._record_shadow_trade(row)
                self._save_persistent_shadow_state()

                icon = "✅" if net >= 0 else "❌"
                self._send_telegram_alert(
                    f"\n{icon} <b>[APEX 16 SHADOW EXIT #{t_no}] {idx} {spos['strike']} {spos['side']}</b>\n"
                    f"📊 <b>ATM Opt:</b> ₹{entry_px:.2f} ({spos['entry_time'][:5]}) → ₹{curr_ltp:.2f} ({hhmm}) | <b>Spot:</b> <code>{int(round(spos['spot_entry']))}→{int(round(spot))}</code>\n"
                    f"💰 <b>Net Shadow P&amp;L:</b> <b>₹{net:+,.2f}</b> | <i>{exit_reason}</i> | <b>Mask:</b> <code>{spos.get('entry_bitmask', bitmask_hex)}</code>\n"
                )
                self.render_shadow_dashboard(hhmm)
            return

        if not ("09:15" <= hhmm <= "10:30") or is_hollow_spike or is_whipsaw_locked:
            return
        if (time.time() - self.last_shadow_exit_ts.get(idx, 0.0)) < 300:
            return
        if retest_sig.get("action") != "FIRE_NOW":
            return

        if HAS_BITMASK and bitmask_hex in ("0x0", "0x00", ""):
            log.info(f"[SHADOW BITMASK BLOCK] {idx} {retest_sig['side']} blocked due to zero-flow Mask 0x0")
            return

        side = retest_sig["side"]
        if side == "CE" and not (spot > vwap and cum_slope_bull and cum_flow_val > 0):
            return
        if side == "PE" and not (spot < vwap and cum_slope_bear and cum_flow_val < 0):
            return

        if side == "CE" and bitmask_bias == "BEAR_CONFIRMED":
            log.info(f"[SHADOW BITMASK BLOCK] {idx} CE blocked due to BEAR_CONFIRMED ({bitmask_hex})")
            return
        if side == "PE" and bitmask_bias == "BULL_CONFIRMED":
            log.info(f"[SHADOW BITMASK BLOCK] {idx} PE blocked due to BULL_CONFIRMED ({bitmask_hex})")
            return

        chosen_opt = cm.get("atm_ce") if side == "CE" else cm.get("atm_pe")
        zone_tag = retest_sig.get("setup_tag", "RETEST")
        custom_anchor = float(retest_sig.get("retest_anchor", spot))

        if chosen_opt and chosen_opt["ltp"] >= 20.0:
            entry_ltp = round(float(chosen_opt["ltp"]), 2)
            lv = self._compute_pure_spot_levels(
                side=side,
                spot=spot,
                sup_strike=cm["sup_strike"],
                res_strike=cm["res_strike"],
                atr_1m=atr_1m,
                bar_5m=bar_5m,
                custom_anchor=custom_anchor,
            )

            with self.lock:
                next_no = self.shadow_counter + len(self.shadow_positions) + 1
                self.shadow_positions[idx] = {
                    "shadow_no": next_no,
                    "symbol": idx,
                    "side": side,
                    "strike": chosen_opt["strike"],
                    "instrument_key": chosen_opt["instrument_key"],
                    "qty": int(lot_size),
                    "entry_ltp": entry_ltp,
                    "last_ltp": entry_ltp,
                    "peak_ltp": entry_ltp,
                    "spot_sl": lv["spot_sl"],
                    "spot_tgt": lv["spot_tgt"],
                    "spot_1r_arm": lv["spot_1r_arm"],
                    "spot_c2c_lock": lv["spot_c2c_lock"],
                    "c2c_armed": False,
                    "spot_entry": spot,
                    "last_spot": spot,
                    "peak_spot": spot,
                    "zone_tag": zone_tag,
                    "cum_flow_entry": cum_flow_val,
                    "entry_bitmask": bitmask_hex,
                    "entry_bitmask_bias": bitmask_bias,
                    "apex_score": apex_score,
                    "entry_time": now_ist.strftime("%H:%M:%S"),
                }
            self._save_persistent_shadow_state()

            self._send_telegram_alert(
                f"\n🧠 <b>[APEX 16 SHADOW ENTRY #{next_no}] {idx} {chosen_opt['strike']} {side} (ATM)</b>\n"
                f"📌 <b>Trigger:</b> <code>{zone_tag}</code> | <b>CumFlow:</b> <code>{cum_flow_val:+.0f}</code> | <b>Mask:</b> <code>{bitmask_hex} ({bitmask_bias})</code>\n"
                f"📊 <b>ATM Option:</b> <b>₹{entry_ltp:.2f}</b> (<code>1 Lot = {lot_size}</code>) | <b>Spot Entry:</b> <code>{spot:.2f}</code>\n"
                f"🛑 <b>Spot SL:</b> <code>{lv['spot_sl']:.2f}</code> (<code>-{lv['spot_risk']:.1f} pt</code>) | 🎯 <b>Spot Tgt (1:{lv['rr_ratio']}R):</b> <code>{lv['spot_tgt']:.2f}</code> (<code>+{lv['spot_reward']:.1f} pt</code>)\n"
                f"🛡️ <b>Spot 1:1R C2C Lock:</b> Arms at Spot <code>{lv['spot_1r_arm']:.2f}</code> → Locks <code>{lv['spot_c2c_lock']:.2f}</code>"
            )
            self.render_shadow_dashboard(hhmm)

    def render_shadow_dashboard(self, hhmm: str):
        if not self.latest_intel:
            return
        with self.dash_lock:
            self.dash_pulse = not self.dash_pulse
            dot = "🟣" if self.dash_pulse else "⚪"

            with self.lock:
                open_snap = sorted(self.shadow_positions.values(), key=lambda x: int(x.get("shadow_no", 0)))
                closed_snap = list(self.shadow_closed)

            live_mtm = 0.0
            for p in open_snap:
                live_mtm += ((float(p["last_ltp"]) - float(p["entry_ltp"])) * int(p["qty"])) - 65.0
            live_mtm = round(live_mtm, 2)
            tot_shadow = round(self.shadow_day_pnl + live_mtm, 2)
            self.shadow_peak_pnl = max(self.shadow_peak_pnl, tot_shadow)

            wins = sum(1 for x in closed_snap if float(x.get("net_pnl") or 0.0) > 0)
            losses = len(closed_snap) - wins
            wr = int(round((wins / len(closed_snap)) * 100.0)) if closed_snap else 0
            pnl_icon = "🟢" if tot_shadow >= 0 else "🔴"

            lines = [
                f"{dot} <b>APEX 16 • SHADOW INTEL LAB (2ND PIN)</b>  |  <code>{hhmm} IST</code>",
                f"────────────────────────────",
                f"💼 <b>Shadow Net P&amp;L:</b> {pnl_icon} <b>₹{tot_shadow:+,.2f}</b> (Peak: <code>₹{self.shadow_peak_pnl:+,.2f}</code>)",
                f"• Realized: <b>₹{self.shadow_day_pnl:+,.2f}</b> | Live MTM: <b>₹{live_mtm:+,.2f}</b>",
                f"• Trades: <b>{len(closed_snap)}</b> ({wins}W / {losses}L) | Win Rate: <b>{wr}%</b>",
            ]

            if open_snap:
                lines.extend(["", f"🔥 <b>OPEN SHADOW POSITIONS ({len(open_snap)})</b>"])
                for p in open_snap:
                    ep = float(p["entry_ltp"])
                    lp = float(p["last_ltp"])
                    pk = float(p["peak_ltp"])
                    qty = int(p["qty"])
                    mtm = round(((lp - ep) * qty) - 65.0, 2)
                    p_ic = "🟢" if mtm >= 0 else "🔴"
                    c2c_tag = " | 🛡️<code>SPOT-C2C</code>" if p.get("c2c_armed") else ""
                    lines.extend([
                        f"• <b>#{p.get('shadow_no', '?')} {p['symbol']}</b> <code>{p['strike']} {p['side']}</code> (<code>{qty} Qty</code> | Mask:<code>{p.get('entry_bitmask', '0x0')}</code>){c2c_tag}",
                        f"  ATM Opt: <b>₹{ep:.2f}</b> ({p['entry_time'][:5]}) → LTP: <b>₹{lp:.2f}</b> | Peak: <b>₹{pk:.2f}</b> | MTM: {p_ic} <b>₹{mtm:+,.2f}</b>",
                        f"  Spot In/Now: <code>{p['spot_entry']:.1f}/{p['last_spot']:.1f}</code> | Spot SL: <code>{p['spot_sl']:.1f}</code> | Spot Tgt: <code>{p['spot_tgt']:.1f}</code>",
                    ])

            lines.extend(["", f"📒 <b>TODAY'S CLOSED SHADOW TRADES</b>"])
            if closed_snap:
                for t in closed_snap[-10:]:
                    net_v = float(t.get("net_pnl") or 0.0)
                    ic = "✅" if net_v >= 0 else "❌"
                    bm_s = str(t.get("bitmask_hex", "0x0"))
                    lines.extend([
                        f"• <b>#{t.get('shadow_no')} {t.get('symbol')}</b> <code>{t.get('strike')}</code> {ic} <b>₹{net_v:+,.2f}</b> ({str(t.get('entry_time'))[:5]}→{str(t.get('exit_time'))[:5]}) [<code>{bm_s}</code>]",
                        f"  In: ₹{float(t.get('entry_ltp', 0)):.2f} → Exit: ₹{float(t.get('exit_ltp', 0)):.2f} | Peak: ₹{float(t.get('peak_ltp', 0)):.2f} | <i>{t.get('exit_reason')}</i>",
                    ])
            else:
                lines.append("<i>No closed shadow trades yet today.</i>")

            lines.extend(["", f"📡 <b>INDEX OI WALLS &amp; BITMASK RADAR (09:15-10:30)</b>"])
            active_radars = [
                self.latest_intel[i]
                for i in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
                if i in self.latest_intel
            ]
            ranked_radars = pancake_sort(
                active_radars, key=lambda it: abs(float(it.get("cum_flow", 0.0))), reverse=True
            )
            for it in ranked_radars:
                lines.append(
                    f"• <b>{it['idx']}:</b> <code>{it.get('spot', '-')}</code> | {it['verdict']} | Sup:<code>{it['sup']}</code> Res:<code>{it['res']}</code> | <code>{it.get('bitmask_bias', 'NEUT')}</code>"
                )

            self._upsert_shadow_dashboard("\n".join(lines))

    def get_telegram_dashboard_lines(self) -> list:
        if not self.latest_intel:
            return []
        with self.lock:
            open_snap = list(self.shadow_positions.values())
        live_shadow_mtm = sum(((float(p["last_ltp"]) - float(p["entry_ltp"])) * int(p["qty"])) - 65.0 for p in open_snap)
        tot_shadow = round(self.shadow_day_pnl + live_shadow_mtm, 2)
        wins = sum(1 for x in self.shadow_closed if float(x.get("net_pnl") or 0.0) > 0)
        tot_t = len(self.shadow_closed)
        wr = int(round((wins / tot_t) * 100.0)) if tot_t > 0 else 0
        icon = "🟢" if tot_shadow >= 0 else "🔴"

        return [
            "",
            f"🧠 <b>APEX 16 • SHADOW INTEL LAB (SEE 2ND PINNED MSG)</b>",
            f"• Shadow Net P&amp;L: {icon} <b>₹{tot_shadow:+,.2f}</b> (Peak: <code>₹{self.shadow_peak_pnl:+,.2f}</code> | {tot_t}T | {wr}% Win | Open: {len(open_snap)})",
        ]
